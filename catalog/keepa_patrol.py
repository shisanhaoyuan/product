"""One durable seven-day price check per marketplace and child ASIN."""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone, timedelta

from fastapi import HTTPException

from . import keepa, keepa_quota
from .keepa_control import policy
from .amazon_markets import market_config, source_market, product_url
from .amazon_pricing import latest_capture
from .database import is_postgres, write_lock
from .source_prices import later_than, valid_price

DAY = 86400
WEEK = 7 * DAY
RECHECK = {'no_quote': DAY, 'nonstandard': WEEK, 'newer': WEEK}
logger = logging.getLogger(__name__)


def enabled():
    return policy().active and bool(os.getenv('KEEPA_API_KEY', '').strip())


def rate():
    try:
        return max(1, min(1000, int(os.getenv('KEEPA_TOKENS_PER_MINUTE', '20'))))
    except ValueError:
        return 20


def _reschedule_legacy(db):
    """Only known old messages can be reclassified; the old generic 409 is ambiguous."""
    reasons = {
        'no_quote': ('Keepa 暂无有效的新品含运费总价，未更新价格',
                     'Keepa 未取得实时在售报价，保留原价',
                     'Offers 未找到可核验的非会员新品含运费报价，保留原价',
                     'Buy Box 为会员专享或会员资格不明，保留原价',
                     'Buy Box 未确认可售或发货方式，保留原价',
                     'Buy Box 价格或运费无效，保留原价'),
        'nonstandard': ('Keepa 未找到可用的标准商品报价',),
        'newer': ('Keepa 报价早于已有有效报价，未覆盖',),
    }
    for outcome, messages in reasons.items():
        matches = ' OR '.join('error LIKE ?' for _ in messages)
        # Old schedule was last attempt + 6h / 12h / 24h. Never restart from deployment time.
        db.execute(f"""UPDATE keepa_checks SET outcome=?,manual_after=due,
            due=due+?-(CASE failures WHEN 1 THEN 21600 WHEN 2 THEN 43200 ELSE 86400 END),failures=0
            WHERE outcome='' AND failures>0 AND priority=2 AND review='' AND lease='' AND due>0
            AND ({matches})""", (outcome, RECHECK[outcome], *(msg+'%' for msg in messages)))


def initialize(db):
    keepa_quota.initialize(db)
    db.execute("""CREATE TABLE IF NOT EXISTS keepa_checks(
        market TEXT NOT NULL, asin TEXT NOT NULL, checked BIGINT NOT NULL DEFAULT 0,
        due BIGINT NOT NULL DEFAULT 0, priority INTEGER NOT NULL DEFAULT 1,
        lease TEXT NOT NULL DEFAULT '', lease_until BIGINT NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
        review TEXT NOT NULL DEFAULT '', basic_cost INTEGER NOT NULL DEFAULT 0,
        receipt TEXT NOT NULL DEFAULT '', PRIMARY KEY(market,asin))""")
    fields = {"outcome": "TEXT NOT NULL DEFAULT ''", "manual_after": "BIGINT NOT NULL DEFAULT 0"}
    if is_postgres(db):
        for name, definition in fields.items():
            db.execute(f'ALTER TABLE keepa_checks ADD COLUMN IF NOT EXISTS {name} {definition}')
    else:
        existing = {r['name'] for r in db.execute('PRAGMA table_info(keepa_checks)')}
        for name, definition in fields.items():
            if name not in existing:
                db.execute(f'ALTER TABLE keepa_checks ADD COLUMN {name} {definition}')
    db.execute("""CREATE TABLE IF NOT EXISTS keepa_daily_outcomes(
        day TEXT NOT NULL, outcome TEXT NOT NULL, attempts INTEGER NOT NULL,
        PRIMARY KEY(day,outcome))""")
    if db.execute('INSERT INTO migrations VALUES(2026122901) ON CONFLICT DO NOTHING').rowcount:
        _reschedule_legacy(db)
    db.execute('CREATE INDEX IF NOT EXISTS keepa_due ON keepa_checks(priority,due,market,asin)')
    db.execute('CREATE INDEX IF NOT EXISTS keepa_market_due ON keepa_checks(market,priority,due,asin)')
    db.execute("""CREATE TABLE IF NOT EXISTS keepa_patrol_spend(
        id TEXT PRIMARY KEY, stamp BIGINT NOT NULL, slot_ms BIGINT NOT NULL, tokens INTEGER NOT NULL)""")
    db.execute('CREATE INDEX IF NOT EXISTS keepa_spend_time ON keepa_patrol_spend(stamp)')
    db.execute("CREATE INDEX IF NOT EXISTS keepa_review ON keepa_checks(due) WHERE review<>''")
    db.execute("""CREATE TABLE IF NOT EXISTS keepa_budget(
        id INTEGER PRIMARY KEY, cursor_id TEXT NOT NULL DEFAULT '', tick BIGINT NOT NULL DEFAULT 0,
        balance REAL NOT NULL, stamp BIGINT NOT NULL, remaining INTEGER, reported BIGINT,
        blocked BIGINT NOT NULL DEFAULT 0, refill INTEGER, turn INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""INSERT INTO keepa_budget(id,balance,stamp) VALUES(1,?,?)
                  ON CONFLICT DO NOTHING""", (max(13, rate()), int(time.time())))
    db.execute("""CREATE TABLE IF NOT EXISTS keepa_usage(
        day TEXT PRIMARY KEY, tokens INTEGER NOT NULL DEFAULT 0, basics INTEGER NOT NULL DEFAULT 0,
        reviews INTEGER NOT NULL DEFAULT 0, successes INTEGER NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0)""")


def enqueue(db, source, asins, *, imported=True):
    if source not in ('Amazon', 'Amazon_CA'):
        return
    rows = [(source_market(source), asin, 0 if imported else 1)
            for asin in sorted(set(asins)) if asin and re.fullmatch('[A-Z0-9]{10}', asin)]
    if rows:
        conflict = ("DO UPDATE SET priority=0,due=0 WHERE keepa_checks.failures=0 AND keepa_checks.outcome=''"
                    if imported else "DO NOTHING")
        db.executemany("""INSERT INTO keepa_checks(market,asin,priority) VALUES(?,?,?)
                          ON CONFLICT(market,asin) """ + conflict, rows)


def _seed(db, cursor):
    # Page through identities, never load the catalog's descriptions or pictures.
    if cursor == '~':
        return
    rows = db.execute("""WITH page AS (
        SELECT l.id,p.source,p.asin FROM listings l JOIN products p ON p.id=l.product_id
        WHERE l.id>? AND p.source IN ('Amazon','Amazon_CA') ORDER BY l.id LIMIT 200)
        SELECT page.id,page.source,COALESCE(v.asin,page.asin) AS asin FROM page
        LEFT JOIN variants v ON v.listing_id=page.id ORDER BY page.id""", (cursor,)).fetchall()
    for source in ('Amazon', 'Amazon_CA'):
        enqueue(db, source, [r['asin'] for r in rows if r['source'] == source], imported=False)
    db.execute('UPDATE keepa_budget SET cursor_id=? WHERE id=1', (rows[-1]['id'] if rows else '~',))


def _usage(db, now, tokens=0, basics=0, reviews=0, successes=0, outcome=None):
    day = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()
    if outcome:
        db.execute("""INSERT INTO keepa_daily_outcomes(day,outcome,attempts) VALUES(?,?,1)
                      ON CONFLICT(day,outcome) DO UPDATE SET attempts=keepa_daily_outcomes.attempts+1""",
                   (day, outcome))
    # Preserve the historical all-unapplied counter for older clients.
    errors = int(bool(outcome))
    db.execute("""INSERT INTO keepa_usage VALUES(?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET
        tokens=keepa_usage.tokens+excluded.tokens, basics=keepa_usage.basics+excluded.basics,
        reviews=keepa_usage.reviews+excluded.reviews, successes=keepa_usage.successes+excluded.successes,
        errors=keepa_usage.errors+excluded.errors""", (day, tokens, basics, reviews, successes, errors))


def _available(state, now, manual):
    speed = min(rate(), state['refill'] or rate())
    reserve = 0 if manual else min(3, speed)
    balance = min(max(16, speed), state['balance'] + max(0, now-state['stamp']) * speed / 60)
    return balance, balance - reserve


def _patrol_window(db, settings, speed, now):
    used = db.execute('SELECT COALESCE(SUM(tokens),0) FROM keepa_patrol_spend WHERE stamp>?',
                      (now-3600,)).fetchone()[0]
    limit = settings.limit(speed)
    slot = now * 1000
    if limit and settings.hourly is not None:
        last = db.execute("""SELECT slot_ms,tokens FROM keepa_patrol_spend WHERE stamp>?
                             ORDER BY stamp DESC,slot_ms DESC LIMIT 1""", (now-3600,)).fetchone()
        if last:
            # Keep fractional intervals across one-second worker ticks, without banking idle time.
            slot = max(slot-999, last[0] + round(last[1]*3600000/limit))
    return limit, used, slot


def _reserve(catalog, cost, manual, market, mode):
    ticket = None
    with catalog.connect() as db:
        write_lock(db, 'keepa')
        now = int(time.time())
        state = db.execute('SELECT * FROM keepa_budget WHERE id=1').fetchone()
        balance, available = _available(state, now, manual)
        if state['blocked'] > now or available < cost:
            raise HTTPException(429, 'Keepa 额度暂不足，稍后再试')
        if not manual:
            settings = policy()
            speed = min(rate(), state['refill'] or rate())
            limit, used, slot = _patrol_window(db, settings, speed, now)
            if (market not in settings.markets or mode != settings.mode or used+cost > limit
                    or slot > now*1000):
                raise HTTPException(429, 'Keepa 巡查额度暂不足，稍后再试')
            ticket = uuid.uuid4().hex
            db.execute('DELETE FROM keepa_patrol_spend WHERE stamp<=?', (now-3600,))
            db.execute('INSERT INTO keepa_patrol_spend VALUES(?,?,?,?)', (ticket, now, slot, cost))
        db.execute('UPDATE keepa_budget SET balance=?,stamp=? WHERE id=1', (balance-cost, now))
    return ticket


def _paid(catalog, key, market, asin, manual, review=False, buybox=False):
    cost = keepa.BUYBOX_BUDGET if buybox else keepa.OFFER_BUDGET if review else 1
    ticket = _reserve(catalog, cost, manual, market, 'buybox' if buybox else 'basic')
    started = int(time.time()*1000)
    now = int(time.time())
    try:
        options = {'buybox': True} if buybox else {'offers': True} if review else {}
        data = keepa._request(key, market, asin, **options)
    except HTTPException as exc:
        if exc.status_code in (429, 502):
            with catalog.connect() as db:
                write_lock(db, 'keepa')
                db.execute('UPDATE keepa_budget SET blocked=? WHERE id=1', (now+60,))
        raise
    info = data if isinstance(data, dict) else {}
    spent, left = info.get('tokensConsumed'), info.get('tokensLeft')
    spent = spent if keepa_quota.valid_count(spent) and spent >= 0 else cost
    now = int(time.time())
    with catalog.connect() as db:
        write_lock(db, 'keepa')
        state = db.execute('SELECT * FROM keepa_budget WHERE id=1').fetchone()
        balance = state['balance'] + cost - spent
        if ticket:
            db.execute('UPDATE keepa_patrol_spend SET tokens=? WHERE id=?', (spent, ticket))
        if keepa_quota.valid_count(left):
            balance = min(left, balance)
        db.execute('UPDATE keepa_budget SET balance=? WHERE id=1', (balance,))
        keepa_quota.observe(db, info, started)
        keepa_quota.record(db, now, manual, market, tokens=spent)
        _usage(db, now, tokens=spent, basics=int(not review), reviews=int(review))
    return data, spent


def _claim(catalog, target=None):
    now = int(time.time())
    with catalog.connect() as db:
        write_lock(db, 'keepa')
        if target:
            db.execute('INSERT INTO keepa_checks(market,asin) VALUES(?,?) ON CONFLICT DO NOTHING', target)
            row = db.execute('SELECT * FROM keepa_checks WHERE market=? AND asin=?', target).fetchone()
            retry_at = row['manual_after'] if row['outcome'] in RECHECK else row['due']
            if row['error'] and retry_at > now and not row['review']:
                raise HTTPException(429, '上次查价未成功，稍后重试：' + row['error'])
            if row['lease_until'] > now:
                raise HTTPException(409, '正在查询该 ASIN，请稍后再试')
        else:
            state = db.execute('SELECT * FROM keepa_budget WHERE id=1').fetchone()
            if state['tick'] > now:
                return
            db.execute('UPDATE keepa_budget SET tick=? WHERE id=1', (now+1,))
            _seed(db, state['cursor_id'])
            _, available = _available(state, now, False)
            if state['blocked'] > now or available < 1:
                return
            settings = policy()
            markets = settings.markets
            allowed = ','.join('?' for _ in markets)
            limit, used, slot = _patrol_window(db, settings, min(rate(), state['refill'] or rate()), now)
            initial = keepa.BUYBOX_BUDGET if settings.mode == 'buybox' else 1
            if used+initial > limit or slot > now*1000 or available < initial:
                return
            # Let the budget rebuild for a pending Offers check before issuing more basics.
            row = None
            if settings.mode == 'basic' and limit >= keepa.OFFER_BUDGET:
                row = db.execute(f"""SELECT * FROM keepa_checks WHERE market IN ({allowed})
                                    AND review<>'' AND lease_until<=? ORDER BY due LIMIT 1""",
                                 (*markets, now)).fetchone()
                if row and (row['due'] > now or available < keepa.OFFER_BUDGET
                            or limit-used < keepa.OFFER_BUDGET):
                    return
            # Leave room for weekly checks and retries even during continuous imports.
            turn = state['turn']
            order = (2, 0, 1) if turn == 9 else (0, 1, 2) if turn % 3 == 0 else (1, 0, 2)
            review_filter = "AND review=''" if settings.mode == 'basic' else ''
            for priority in (() if row else order):
                row = db.execute(f"""SELECT * FROM keepa_checks WHERE market IN ({allowed})
                    AND priority=? AND due<=? AND lease_until<=? {review_filter}
                    ORDER BY due,market,asin LIMIT 1""", (*markets, priority, now, now)).fetchone()
                if row:
                    break
            if not row:
                return
            db.execute('UPDATE keepa_budget SET turn=? WHERE id=1', ((turn+1) % 10,))
        token = uuid.uuid4().hex
        db.execute('UPDATE keepa_checks SET lease=?,lease_until=? WHERE market=? AND asin=?',
                   (token, now+180, row['market'], row['asin']))
        return dict(row) | {'lease': token, 'manual': bool(target), 'mode': 'basic' if target else settings.mode}


def _targets(db, market, asin):
    source = market_config(market)['source']
    return [(r[0], r[1]) for r in db.execute("""SELECT v.listing_id,v.sku FROM variants v
        JOIN listings l ON l.id=v.listing_id JOIN products p ON p.id=l.product_id
        WHERE v.asin=? AND p.source=?
        UNION ALL SELECT l.id,'' FROM products p JOIN listings l ON p.id=l.product_id
        WHERE p.source=? AND p.asin=? AND NOT EXISTS(SELECT 1 FROM variants v WHERE v.listing_id=l.id)
        ORDER BY 1,2""", (asin, source, source, asin))]


def _previous(db, lid, sku, market, asin):
    row = db.execute('SELECT data_json FROM current_listings WHERE id=?', (lid,)).fetchone()
    product = json.loads(row[0]) if row else {}
    variants = product.get('variants') or []
    variant = next((v for v in variants if v['sku'] == sku), {}) if variants or sku else product
    if product.get('source') != market_config(market)['source'] or variant.get('asin') != asin:
        raise HTTPException(409, '商品站点或变体已变更，请刷新后重试')
    last = latest_capture(db, lid, product, variant)
    old = json.loads(last[0]) if last else {}
    facts = variant.get('source_facts') or {}
    fact_time = facts.get('collected_at') or product.get('observed_at')
    if valid_price(facts.get('selected_price')) and (not old.get('selected_price')
            or later_than(fact_time, old.get('captured_at'))):
        return dict(selected_price=facts['selected_price'], captured_at=fact_time)
    return old


def _save(catalog, job, target, quote, cached, actor):
    from .source_capture import save_capture
    lid, sku = target
    market, asin = job['market'], job['asin']
    with catalog.connect() as db:
        write_lock(db, listing_ids=[lid])
        if getattr(db, 'cache_changes', None) is not None:
            db.cache_changes.product_source = market_config(market)['source']
        # Keep the claim stable until the capture commits, even if the lease
        # expired while waiting for another writer on this listing.
        sql = 'SELECT lease FROM keepa_checks WHERE market=? AND asin=?'
        lease = db.execute(sql + (' FOR UPDATE' if catalog.postgres else ''), (market, asin)).fetchone()
        if not lease or lease[0] != job['lease']:
            raise HTTPException(409, '查价任务已被重新领取')
        old = _previous(db, lid, sku, market, asin)
        old_time = (old.get('keepa') or {}).get('updated_at') or old.get('captured_at')
        updated = quote['keepa']['updated_at']
        if old.get('selected_price') and later_than(old_time, updated):
            raise keepa.RetainedPrice('newer', 'Keepa 报价早于已有有效报价，未覆盖', 409)
        receipt = quote | {'keepa': quote['keepa'] | {'cache_hit': cached}}
        if cached:
            receipt['keepa']['tokens_consumed'] = 0
        if (old.get('method') == 'keepa' and old.get('variant_sku') == sku
                and old_time == updated and old.get('offer_scope') == quote['offer_scope']
                and old.get('selected_price') == quote['selected_price']):
            # A new import can have removed the price overlay since this capture.
            # Repair it in the same transaction without a second paid request or capture.
            from .source_sync import sync_capture
            synced = sync_capture(catalog, db, lid, sku, asin, old, actor)
            return old | {'keepa': receipt['keepa'], 'sync': synced}
        return save_capture(catalog, db, lid, sku, asin, receipt, actor, product_url(asin, market), 'keepa')


def _complete(catalog, job, *, quote=None, cached=False, error=None, review='', basic_cost=0, removed=False, distribute=False):
    now = int(time.time())
    identity = job['market'], job['asin'], job['lease']
    with catalog.connect() as db:
        write_lock(db, 'keepa')
        if removed:
            db.execute('DELETE FROM keepa_checks WHERE market=? AND asin=? AND lease=?', identity)
            return
        if error:
            limited = error.status_code == 429
            outcome = getattr(error, 'outcome', 'conflict' if error.status_code == 409 else 'technical')
            if limited:
                # A quota wait is not a lookup outcome. A manual attempt must not
                # shorten an existing automatic cooldown if no request was sent.
                due = max(job['due'], now+5) if job['manual'] and not review else now+5
                db.execute("""UPDATE keepa_checks SET lease='',lease_until=0,due=?,review=?,basic_cost=?
                    WHERE market=? AND asin=? AND lease=?""", (due, review, basic_cost, *identity))
                return
            failures = job['failures'] + 1
            manual_after = 0
            if outcome in RECHECK:
                failures = 0
                delay = RECHECK[outcome]
                # Protect the manual button from repeat charges without locking
                # operators out for the entire automatic patrol interval.
                if job['manual']:
                    manual_after = now + 6*3600
            elif error.status_code in (409, 422):
                delay = min(DAY, 21600 * 2**min(2, failures-1))
            else:
                delay = min(DAY, 900 * 2**min(7, failures-1))
            updated = db.execute("""UPDATE keepa_checks SET lease='',lease_until=0,due=?,priority=2,failures=?,
                error=?,outcome=?,manual_after=?,review='',basic_cost=0 WHERE market=? AND asin=? AND lease=?""",
                (now+delay, failures, str(error.detail)[:200], outcome, manual_after, *identity))
            if updated.rowcount:
                _usage(db, now, outcome=outcome)
            return
        checked = job['checked'] if cached else now
        updated = db.execute("""UPDATE keepa_checks SET lease='',lease_until=0,checked=?,due=?,
            priority=1,failures=0,error='',outcome='',manual_after=0,review='',basic_cost=0,receipt=?
            WHERE market=? AND asin=? AND lease=?""",
            (checked, 0 if distribute else checked+WEEK, json.dumps(quote, ensure_ascii=False), *identity))
        if not cached and updated.rowcount:
            _usage(db, now, successes=1)
            if not job.get('manual'):
                keepa_quota.record(db, now, False, job['market'], successes=1)


def run_one(catalog, *, manual=None, actor=None):
    key = os.getenv('KEEPA_API_KEY', '').strip()
    if not key:
        raise HTTPException(503, '未配置 Keepa，请在服务端设置 KEEPA_API_KEY')
    job = _claim(catalog, manual[:2] if manual else None)
    if not job:
        return
    market, asin = job['market'], job['asin']
    review, basic_cost = job['review'], job['basic_cost']
    buybox = job['mode'] == 'buybox'
    if buybox:
        review, basic_cost = '', 0
    spent = 0
    try:
        with catalog.connect() as db:
            targets = [manual[2:]] if manual else _targets(db, market, asin)
            # Operator actions only read/write the authorized catalog row. Let the
            # background worker distribute the cached result to other stores.
            settings = policy() if manual else None
            distribute = bool(settings and settings.active and settings.mode == 'basic'
                              and market in settings.markets and len(_targets(db, market, asin)) > 1)
            previous = [_previous(db, *target, market, asin) for target in targets]
        if not targets:
            return _complete(catalog, job, removed=True)
        last = json.loads(job['receipt']) if job['receipt'] else {}
        same_mode = (last.get('offer_scope') == 'keepa_buy_box') == buybox
        cached = bool(last and same_mode and job['checked'] + WEEK > int(time.time()))
        if cached:
            quote = last
        elif buybox:
            data, spent = _paid(catalog, key, market, asin, False, buybox=True)
            quote = keepa.parse_buybox(data, market, asin)
        else:
            if not review:
                data, basic_cost = _paid(catalog, key, market, asin, bool(manual))
                spent += basic_cost
                references = [('上次巡查', last.get('selected_price'))]
                references.extend(('已有总价', old.get('selected_price')) for old in previous)
                quote, review = keepa.inspect_basic(data, market, asin, references)
            if review:
                data, cost = _paid(catalog, key, market, asin, bool(manual), review=True)
                spent += cost
                quote = keepa.parse_offers(data, market, asin, review)
                quote['keepa'].update(tokens_consumed=basic_cost+cost, tokens_left=data.get('tokensLeft'))
        result = None
        conflict = None
        for target in targets:
            try:
                saved = _save(catalog, job, target, quote, cached or result is not None, actor)
                if result is None:
                    result = saved
            except HTTPException as exc:
                if exc.status_code != 409 or (manual and result is None):
                    raise
                # A changed target must not be hidden by a different store's newer price.
                if conflict is None or not isinstance(exc, keepa.RetainedPrice):
                    conflict = exc
        if result is None and conflict is not None:
            raise conflict
        _complete(catalog, job, quote=quote, cached=cached, distribute=distribute and (not cached or job['due']==0))
        return result
    except HTTPException as exc:
        if spent:
            exc.detail += f'（本次消耗 {spent} tokens）'
        _complete(catalog, job, error=exc, review=review, basic_cost=basic_cost)
        raise
    except Exception:
        _complete(catalog, job, error=HTTPException(500, '巡查执行失败'))
        raise


async def serve(catalog):
    while True:
        try:
            if enabled():
                await asyncio.to_thread(run_one, catalog)
        except keepa.RetainedPrice as exc:
            logger.info('Keepa patrol retained (%s): %s', exc.outcome, exc.detail)
        except HTTPException as exc:
            if exc.status_code != 429:
                logger.warning('Keepa patrol: %s', exc.detail)
        except Exception as exc:
            logger.warning('Keepa patrol failed: %s', type(exc).__name__)
        await asyncio.sleep(1)


def quota(catalog, refresh=False):
    key = os.getenv('KEEPA_API_KEY', '').strip()
    if key:
        keepa_quota.refresh(catalog, key, refresh)
    settings = policy()
    now = int(time.time())
    with catalog.connect() as db:
        live = dict(db.execute('SELECT * FROM keepa_live WHERE id=1').fetchone())
        budget = db.execute('SELECT * FROM keepa_budget WHERE id=1').fetchone()
        speed = min(rate(), budget['refill'] or rate())
        limit, used, _ = _patrol_window(db, settings, speed, now)
    active = bool(key) and settings.active
    effective = limit if active else 0
    return dict(configured=bool(key), enabled=active, mode=settings.mode, markets=settings.markets,
                hourly_limit=effective, hourly_reserved=speed*60-effective, hourly_used=used,
                hourly_total=speed*60, policy_error=settings.error, blocked_until=budget['blocked'],
                **keepa_quota.public(live, bool(key)))


def status(catalog):
    now = int(time.time())
    settings = policy()
    configured = bool(os.getenv('KEEPA_API_KEY', '').strip())
    allowed = ','.join('?' for _ in settings.markets)
    day = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()
    with catalog.connect() as db:
        budget = db.execute('SELECT * FROM keepa_budget WHERE id=1').fetchone()
        today = dict(db.execute('SELECT * FROM keepa_usage WHERE day=?', (day,)).fetchone() or {})
        outcomes = {r[0]: r[1] for r in db.execute(
            'SELECT outcome,attempts FROM keepa_daily_outcomes WHERE day=?', (day,))}
        if today:
            today['outcomes'] = outcomes
            today['unclassified'] = max(0, today['errors'] - sum(outcomes.values()))
        speed = min(rate(), budget['refill'] or rate())
        limit, used, _ = _patrol_window(db, settings, speed, now)
        active = configured and settings.active
        effective = limit if active else 0
        totals = db.execute(f"""SELECT COUNT(*) AS total,
            COUNT(CASE WHEN checked>? THEN 1 END) AS covered,
            COUNT(CASE WHEN review<>'' THEN 1 END) AS pending_review,
            COUNT(CASE WHEN error<>'' AND review='' THEN 1 END) AS failed,
            COUNT(CASE WHEN outcome IN ('newer','no_quote','nonstandard') AND review='' THEN 1 END) AS retained,
            COUNT(CASE WHEN outcome IN ('newer','no_quote','nonstandard') AND review=''
                       AND checked<=? AND due>? THEN 1 END) AS cooling,
            COUNT(CASE WHEN priority=0 AND checked=0 THEN 1 END) AS imports
            FROM keepa_checks WHERE market IN ({allowed})""", (now-WEEK,now-WEEK,now,*settings.markets)).fetchone()
        issues = db.execute(f"""SELECT market,asin,checked,due,error,review FROM keepa_checks
            WHERE market IN ({allowed}) AND (error<>'' OR review<>'') ORDER BY due LIMIT 30""",
                            settings.markets).fetchall()
        return dict(**keepa_quota.history(db, now, settings.markets),
                    enabled=active, configured=configured, markets=list(settings.markets), mode=settings.mode,
                    policy_error=settings.error, hourly_cap=settings.hourly, hourly_limit=effective,
                    hourly_used=used, hourly_reserved=speed*60-effective, hourly_total=speed*60,
                    seeded=budget['cursor_id']=='~', reported=budget['reported'], remaining=budget['remaining'],
                    rate=speed, deviation=keepa.deviation_percent(),
                    today=today, totals=dict(totals), issues=[dict(r) for r in issues])

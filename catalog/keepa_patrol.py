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

from . import keepa
from .amazon_markets import market_config, source_market, product_url
from .amazon_pricing import latest_capture
from .database import write_lock
from .source_prices import later_than, valid_price

WEEK = 7 * 86400
logger = logging.getLogger(__name__)


def enabled():
    return os.getenv('KEEPA_AUTO_PATROL') == '1' and bool(os.getenv('KEEPA_API_KEY', '').strip())


def rate():
    try:
        return max(1, min(1000, int(os.getenv('KEEPA_TOKENS_PER_MINUTE', '20'))))
    except ValueError:
        return 20


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS keepa_checks(
        market TEXT NOT NULL, asin TEXT NOT NULL, checked BIGINT NOT NULL DEFAULT 0,
        due BIGINT NOT NULL DEFAULT 0, priority INTEGER NOT NULL DEFAULT 1,
        lease TEXT NOT NULL DEFAULT '', lease_until BIGINT NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
        review TEXT NOT NULL DEFAULT '', basic_cost INTEGER NOT NULL DEFAULT 0,
        receipt TEXT NOT NULL DEFAULT '', PRIMARY KEY(market,asin))""")
    db.execute('CREATE INDEX IF NOT EXISTS keepa_due ON keepa_checks(priority,due,market,asin)')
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
        conflict = ("DO UPDATE SET priority=0,due=0 WHERE keepa_checks.failures=0"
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


def _usage(db, now, tokens=0, basics=0, reviews=0, successes=0, errors=0):
    day = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()
    db.execute("""INSERT INTO keepa_usage VALUES(?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET
        tokens=keepa_usage.tokens+excluded.tokens, basics=keepa_usage.basics+excluded.basics,
        reviews=keepa_usage.reviews+excluded.reviews, successes=keepa_usage.successes+excluded.successes,
        errors=keepa_usage.errors+excluded.errors""", (day, tokens, basics, reviews, successes, errors))


def _available(state, now, manual):
    speed = min(rate(), state['refill'] or rate())
    reserve = 0 if manual else min(3, speed)
    balance = min(max(16, speed), state['balance'] + max(0, now-state['stamp']) * speed / 60)
    return balance, balance - reserve


def _reserve(catalog, cost, manual):
    now = int(time.time())
    with catalog.connect() as db:
        write_lock(db, 'keepa')
        state = db.execute('SELECT * FROM keepa_budget WHERE id=1').fetchone()
        balance, available = _available(state, now, manual)
        if state['blocked'] > now or available < cost:
            raise HTTPException(429, 'Keepa 额度暂不足，稍后再试')
        db.execute('UPDATE keepa_budget SET balance=?,stamp=? WHERE id=1', (balance-cost, now))


def _paid(catalog, key, market, asin, manual, review=False):
    cost = keepa.OFFER_BUDGET if review else 1
    _reserve(catalog, cost, manual)
    now = int(time.time())
    try:
        data = (keepa._request(key, market, asin, offers=True) if review
                else keepa._request(key, market, asin))
    except HTTPException as exc:
        if exc.status_code in (429, 502):
            with catalog.connect() as db:
                write_lock(db, 'keepa')
                db.execute('UPDATE keepa_budget SET blocked=? WHERE id=1', (now+60,))
        raise
    info = data if isinstance(data, dict) else {}
    spent, left, refill = (info.get(k) for k in ('tokensConsumed', 'tokensLeft', 'refillRate'))
    spent = spent if type(spent) is int and spent >= 0 else cost
    with catalog.connect() as db:
        write_lock(db, 'keepa')
        state = db.execute('SELECT * FROM keepa_budget WHERE id=1').fetchone()
        balance = state['balance'] + cost - spent
        if type(left) is int:
            balance = min(left, balance)
            db.execute('UPDATE keepa_budget SET remaining=?,reported=? WHERE id=1', (left, now))
        if type(refill) is int and refill > 0:
            db.execute('UPDATE keepa_budget SET refill=? WHERE id=1', (refill,))
        db.execute('UPDATE keepa_budget SET balance=? WHERE id=1', (balance,))
        _usage(db, now, tokens=spent, basics=int(not review), reviews=int(review))
    return data, spent


def _claim(catalog, target=None):
    now = int(time.time())
    with catalog.connect() as db:
        write_lock(db, 'keepa')
        if target:
            db.execute('INSERT INTO keepa_checks(market,asin) VALUES(?,?) ON CONFLICT DO NOTHING', target)
            row = db.execute('SELECT * FROM keepa_checks WHERE market=? AND asin=?', target).fetchone()
            if row['error'] and row['due'] > now and not row['review']:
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
            # Let the budget rebuild for a pending Offers check before issuing more basics.
            row = db.execute("""SELECT * FROM keepa_checks WHERE review<>'' AND lease_until<=?
                                ORDER BY due LIMIT 1""", (now,)).fetchone()
            if row and (row['due'] > now or available < keepa.OFFER_BUDGET):
                return
            # Leave room for weekly checks and retries even during continuous imports.
            turn = state['turn']
            order = (2, 0, 1) if turn == 9 else (0, 1, 2) if turn % 3 == 0 else (1, 0, 2)
            for priority in (() if row else order):
                row = db.execute("""SELECT * FROM keepa_checks WHERE priority=? AND due<=?
                    AND lease_until<=? ORDER BY due,market,asin LIMIT 1""", (priority, now, now)).fetchone()
                if row:
                    break
            if not row:
                return
            db.execute('UPDATE keepa_budget SET turn=? WHERE id=1', ((turn+1) % 10,))
        token = uuid.uuid4().hex
        db.execute('UPDATE keepa_checks SET lease=?,lease_until=? WHERE market=? AND asin=?',
                   (token, now+180, row['market'], row['asin']))
        return dict(row) | {'lease': token}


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
            raise HTTPException(409, 'Keepa 报价早于已有有效报价，未覆盖')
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
            failures = job['failures'] + int(not limited)
            if limited:
                delay = 5
            elif error.status_code in (409, 422):
                delay = min(86400, 21600 * 2**min(2, failures-1))
            else:
                delay = min(86400, 900 * 2**min(7, failures-1))
            db.execute("""UPDATE keepa_checks SET lease='',lease_until=0,due=?,priority=?,failures=?,
                error=?,review=?,basic_cost=? WHERE market=? AND asin=? AND lease=?""",
                (now+delay, job['priority'] if limited else 2, failures,
                 job['error'] if limited else str(error.detail)[:200], review if limited else '',
                 basic_cost if limited else 0, *identity))
            if not limited:
                _usage(db, now, errors=1)
            return
        checked = job['checked'] if cached else now
        updated = db.execute("""UPDATE keepa_checks SET lease='',lease_until=0,checked=?,due=?,
            priority=1,failures=0,error='',review='',basic_cost=0,receipt=?
            WHERE market=? AND asin=? AND lease=?""",
            (checked, 0 if distribute else checked+WEEK, json.dumps(quote, ensure_ascii=False), *identity))
        if not cached and updated.rowcount:
            _usage(db, now, successes=1)


def run_one(catalog, *, manual=None, actor=None):
    key = os.getenv('KEEPA_API_KEY', '').strip()
    if not key:
        raise HTTPException(503, '未配置 Keepa，请在服务端设置 KEEPA_API_KEY')
    job = _claim(catalog, manual[:2] if manual else None)
    if not job:
        return
    market, asin = job['market'], job['asin']
    review, basic_cost = job['review'], job['basic_cost']
    spent = 0
    try:
        with catalog.connect() as db:
            targets = [manual[2:]] if manual else _targets(db, market, asin)
            # Operator actions only read/write the authorized catalog row. Let the
            # background worker distribute the cached result to other stores.
            distribute = bool(manual and enabled() and len(_targets(db, market, asin)) > 1)
            previous = [_previous(db, *target, market, asin) for target in targets]
        if not targets:
            return _complete(catalog, job, removed=True)
        last = json.loads(job['receipt']) if job['receipt'] else {}
        cached = bool(last and job['checked'] + WEEK > int(time.time()))
        if cached:
            quote = last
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
        for target in targets:
            try:
                saved = _save(catalog, job, target, quote, cached or result is not None, actor)
                if result is None:
                    result = saved
            except HTTPException as exc:
                if exc.status_code != 409 or (manual and result is None):
                    raise
        if not result:
            raise HTTPException(409, '无可更新的商品，已有更新报价或变体变更')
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
            await asyncio.to_thread(run_one, catalog)
        except HTTPException as exc:
            if exc.status_code != 429:
                logger.warning('Keepa patrol: %s', exc.detail)
        except Exception as exc:
            logger.warning('Keepa patrol failed: %s', type(exc).__name__)
        await asyncio.sleep(1)


def status(catalog):
    now = int(time.time())
    day = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()
    with catalog.connect() as db:
        budget = db.execute('SELECT * FROM keepa_budget WHERE id=1').fetchone()
        today = db.execute('SELECT * FROM keepa_usage WHERE day=?', (day,)).fetchone()
        totals = db.execute("""SELECT COUNT(*) AS total,
            COUNT(CASE WHEN checked>? THEN 1 END) AS covered,
            COUNT(CASE WHEN review<>'' THEN 1 END) AS pending_review,
            COUNT(CASE WHEN error<>'' THEN 1 END) AS failed,
            COUNT(CASE WHEN priority=0 AND checked=0 THEN 1 END) AS imports
            FROM keepa_checks""", (now-WEEK,)).fetchone()
        issues = db.execute("""SELECT market,asin,checked,due,error,review FROM keepa_checks
            WHERE error<>'' OR review<>'' ORDER BY due LIMIT 30""").fetchall()
        return dict(enabled=enabled(), configured=bool(os.getenv('KEEPA_API_KEY', '').strip()),
                    seeded=budget['cursor_id']=='~', reported=budget['reported'], remaining=budget['remaining'],
                    rate=min(rate(), budget['refill'] or rate()), deviation=keepa.deviation_percent(),
                    today=dict(today) if today else {}, totals=dict(totals), issues=[dict(r) for r in issues])

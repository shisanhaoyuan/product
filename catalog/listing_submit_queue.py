"""持久化沃尔玛刊登小批队列；各店铺独立串行发送、独立计算提交间隔。"""
import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import HTTPException

from . import listing_oss
from .concurrency import background_call, setting
from .credential_vault import VaultError
from .database import is_postgres, write_lock
from .prelisting import encoded, fingerprint
from .walmart_accounts import now
from .walmart_client import WalmartError
from .walmart_markets import session
from .walmart_publishing_client import ListingRateLimited, SubmissionUnknown


def small_feeds(rows, groups, headers, limit):
    """按勾选顺序装箱。需要一起首发的变体组是一个整体，超出上限时独占一批。"""
    selected = {row['platform_sku'] for row in rows}
    families = {sku: group['group_id'] for group in groups if group['submission_mode'] == 'together'
                if (selected.intersection(group['skus']) - set(group['retry_skus']))
                for sku in group['skus']}
    units = {}
    for row in rows:
        sku = row['platform_sku']
        key = ('group', families[sku]) if sku in families else ('sku', sku)
        units.setdefault(key, []).append(row)
    compatible = {}
    for unit in units.values():
        shapes = {encoded(headers[row['platform_sku']]) for row in unit}
        if len(shapes) != 1:
            raise HTTPException(409, '同一首发变体组的规格头不一致，请核对类目')
        compatible.setdefault(shapes.pop(), []).append(unit)
    for units_for_header in compatible.values():
        current = []
        for unit in units_for_header:
            if current and len(current) + len(unit) > limit:
                yield current
                current = []
            current.extend(unit)
        if current:
            yield current


def receipt(db, first):
    """同时返回所有子批的轻量回执，重复点击用同一请求键查到同一组结果。"""
    from .walmart_publishing import public_attempt
    key = first['request_key']
    children = db.execute("""SELECT a.id,a.state,a.message,a.feed_id,a.results_json,a.rows_json
        FROM walmart_listing_attempts a
        LEFT JOIN walmart_submit_queue q ON q.attempt_id=a.id
        WHERE a.request_key LIKE ? ORDER BY q.position,a.created_at,a.id""", (key + '/%',))
    result = public_attempt(first)
    result['parts'] = [{k: result[k] for k in ('id','state','message','feed_id','skus')}]
    for child in children:
        result['parts'].append({k: child[k] for k in ('id','state','message','feed_id')}
                               | {'skus': [row['platform_sku'] for row in json.loads(child['rows_json'])]})
    return result


def submit_lock(db, bid, store_id, request_key):
    """Order: batch, idempotency key, then store FIFO."""
    write_lock(db, batch_id=bid)
    if is_postgres(db):
        write_lock(db, f'walmart-submit-request:{request_key}')
        write_lock(db, store_scope(store_id))
        from .database import resource_locks
        resource_locks(db, ["seller-rules"], shared=True)


def store_scope(store_id):
    return f'walmart-submit-store:{store_id}'


def queue_catalog_lock(db):
    if not is_postgres(db) and not db.in_transaction:
        write_lock(db, 'sqlite-queue')


def poll_lock(db, store_id, aid, *, sku=None, batch_id=None):
    """Lease/stock writes share the store fence; submission owns it exclusively.

    Only a change to visible submission results also needs the draft's batch
    lock. Different attempts in one store may poll in parallel. A binding
    change takes the exclusive store lock.
    """
    if not is_postgres(db):
        write_lock(db, 'sqlite-poll')
        return
    if batch_id is not None:
        write_lock(db, batch_id=batch_id)
    else:
        queue_catalog_lock(db)
    db.execute('SELECT pg_advisory_xact_lock_shared(hashtextextended(?,0))',
               ('jiwu:' + store_scope(store_id),))
    write_lock(db, f'walmart-poll:{aid}')
    if sku is not None:
        write_lock(db, f'walmart-inventory:{store_id}:{sku}')


def initialize_positions(db):
    if is_postgres(db):
        db.execute('CREATE SEQUENCE IF NOT EXISTS walmart_submit_position_seq AS BIGINT')
        # Also catch up after a rollback to a previous release that used MAX(position).
        db.execute('LOCK TABLE walmart_submit_queue IN SHARE ROW EXCLUSIVE MODE')
        db.execute("""SELECT setval('walmart_submit_position_seq',
            GREATEST((SELECT COALESCE(MAX(position),0) FROM walmart_submit_queue),
                     (SELECT last_value FROM walmart_submit_position_seq)), true)""")


def positions(db, count):
    if is_postgres(db):
        # Compatible across writers; excludes a concurrent startup's sequence reseed.
        db.execute('LOCK TABLE walmart_submit_queue IN ROW EXCLUSIVE MODE')
        return [row[0] for row in db.execute(
            "SELECT nextval('walmart_submit_position_seq') FROM generate_series(1,?)", (count,))]
    last = db.execute('SELECT COALESCE(MAX(position),0) FROM walmart_submit_queue').fetchone()[0]
    return range(last + 1, last + count + 1)


def enqueue(db, bid, bound, data, request_hash, chosen, groups, report, request):
    """原子冻结全部子批载荷、授权主体及 SKU 归属；请求幂等键指向首批。"""
    chunks = list(small_feeds(chosen, groups, report['feed_headers'], setting('CATALOG_WALMART_FEED_SIZE', 30, maximum=100)))
    actor = getattr(request.state, 'user', {}).get('id')
    attempts, queue, claims, media, events = [], [], [], [], []
    at = now()
    for index, (rows, position) in enumerate(zip(chunks, positions(db, len(chunks)))):
        aid = uuid.uuid4().hex
        skus = [row['platform_sku'] for row in rows]
        payload = {'MPItemFeedHeader': report['feed_headers'][skus[0]],
                   'MPItem': [report['payloads'][sku] for sku in skus]}
        raw = encoded(payload)
        if len(raw.encode()) > 20 * 1024 * 1024:
            raise HTTPException(413, '沃尔玛提交文件过大，请拆分批次')
        message = f'等待后台提交 · 第 {index + 1}/{len(chunks)} 小批 · {len(skus)} 个 SKU'
        results = {sku: dict(status='queued', message=message, errors=[]) for sku in skus}
        key = str(data.request_key) if index == 0 else f'{data.request_key}/{index}'
        attempts.append((aid, bid, bound['store_id'], bound['partner_id'], bound['revision'], data.revision,
                         key, request_hash, 'queued', '', raw, encoded(rows), encoded(results), message, at, at))
        queue.append((aid, position, actor))
        claims.extend((bound['store_id'], sku, bid, aid) for sku in skus)
        if listing_oss.enabled(bound['store_id'], payload):
            media.append((payload['MPItem'], aid, position))
        events.append((uuid.uuid4().hex, bid, actor, 'submit_queued', at,
                       encoded(dict(attempt_id=aid, skus=skus, payload_digest=fingerprint(payload)))))
    db.executemany('INSERT INTO walmart_listing_attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', attempts)
    db.executemany('INSERT INTO walmart_submit_queue(attempt_id,position,actor_id,blocked_until) VALUES(?,?,?,0)', queue)
    db.executemany('''INSERT INTO walmart_listing_claims VALUES(?,?,?,?)
        ON CONFLICT(store_id,platform_sku) DO UPDATE SET batch_id=excluded.batch_id,attempt_id=excluded.attempt_id''',
        sorted(claims))
    if media:
        listing_oss.stage_many(db, media)
    db.executemany('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)', events)
    return queue[0][0]


def claim(db, expected=None, *, store_locked=False):
    """短事务锁内领取一个可发送小批：店内 FIFO，冷却和发送租约只影响本店。

    expected 用于请求线程立即发送刚入队的小批；不能越过同店旧任务，
    但无需等待其他店铺。后台不传 expected，优先处理最早的可发送小批。
    """
    timestamp = int(time.time())
    if listing_oss.active():
        # A later feed may already be five minutes old at the end of its store's
        # cooldown. Give only outstanding main images a bounded grace period.
        # Both clocks are durable; polling and restarts cannot renew them.
        media_sql = """ AND NOT EXISTS (
            SELECT 1 FROM listing_media_refs r JOIN listing_media_copies c
            ON c.bucket=r.bucket AND c.digest=r.digest WHERE r.attempt_id=a.id
            AND c.bucket=? AND c.state NOT IN ('ready','failed')
            AND (a.created_at>=? OR (COALESCE(r.is_main,1-c.priority % 2)=1 AND EXISTS (
                SELECT 1 FROM walmart_submit_queue prev
                JOIN walmart_listing_attempts sent ON sent.id=prev.attempt_id
                WHERE prev.blocked_until>? AND prev.position<q.position
                AND sent.store_id=a.store_id))))"""
        extra = (listing_oss.bucket(), datetime.fromtimestamp(timestamp-300, timezone.utc).isoformat(),
                 timestamp-120)
    else:
        media_sql, extra = '', ()
    eligible = """SELECT a.*,q.actor_id FROM walmart_submit_queue q
        JOIN walmart_listing_attempts a ON a.id=q.attempt_id
        WHERE a.state='queued'
          AND NOT EXISTS (
            SELECT 1 FROM walmart_submit_queue locked
            JOIN walmart_listing_attempts owner ON owner.id=locked.attempt_id
            WHERE owner.store_id=a.store_id AND locked.blocked_until>?
          )
          AND NOT EXISTS (
            SELECT 1 FROM walmart_submit_queue earlier
            JOIN walmart_listing_attempts older ON older.id=earlier.attempt_id
            WHERE older.store_id=a.store_id AND older.state='queued'
              AND (earlier.position<q.position OR (earlier.position=q.position AND older.id<a.id))
          )""" + media_sql
    order = ' ORDER BY q.position,a.id LIMIT 1'

    def candidate(aid=None, skip=()):
        sql = eligible
        params = (int(time.time()), *extra)
        if aid:
            sql += ' AND a.id=?'
            params += (aid,)
        if skip:
            sql += ' AND a.store_id NOT IN (' + ','.join('?' for _ in skip) + ')'
            params += tuple(skip)
        return db.execute(sql+order, params).fetchone()

    if not store_locked:
        queue_catalog_lock(db)
    entry = candidate(expected)
    if is_postgres(db) and not store_locked:
        skipped = []
        while entry:
            sid = entry['store_id']
            if db.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(?,0))',
                          ('jiwu:' + store_scope(sid),)).fetchone()[0]:
                # Another process may have changed the queue after our first read.
                entry = candidate(entry['id'])
                if entry:
                    break
            if expected:
                return
            skipped.append(sid)
            entry = candidate(skip=skipped)
    if not entry:
        return
    timestamp = int(time.time())
    # 工作进程意外退出时仅释放后续小批；中断的尝试保留 sending，沿用原有人工核对流程。
    db.execute('UPDATE walmart_submit_queue SET blocked_until=? WHERE attempt_id=?', (timestamp + 900, entry['id']))
    message = '正在向沃尔玛提交本小批'
    outcomes = {sku: dict(status='unknown', message=message, errors=[]) for sku in json.loads(entry['results_json'])}
    db.execute("UPDATE walmart_listing_attempts SET state='sending',message=?,results_json=?,updated_at=? WHERE id=?",
               (message, encoded(outcomes), now(), entry['id']))
    entry = dict(entry)
    if listing_oss.active():
        payload = json.loads(entry['payload_json'])
        if listing_oss.direct_payload(db, entry, payload):
            actual = encoded(payload)
            if len(actual.encode()) <= 20 * 1024 * 1024:
                db.execute('UPDATE walmart_listing_attempts SET payload_json=? WHERE id=?', (actual, entry['id']))
                entry['payload_json'] = actual
            else:
                payload = json.loads(entry['payload_json'])
        if listing_oss.enabled(entry['store_id'], payload):
            fallback = [sku for sku, routes in listing_oss.main_routes(payload) if 'origin' in routes]
            if fallback:
                logging.warning('Listing OSS main fallback: attempt=%s count=%d skus=%r',
                                entry['id'], len(fallback), fallback)
    return entry


def check_legacy_prices(db, bid, rows, payload):
    """旧版已排队小批无法原地改价，若仍携带误采的自动价，退回重新校验。"""
    from .amazon_pricing import invalid_reference
    from .source_prices import valid_price
    from decimal import Decimal
    unchecked = {r['platform_sku'] for r in rows if not r.get('amazon_price_checked') and 'patrol_basis' not in r}
    if not unchecked:
        return
    prices = {p['Orderable']['sku']: p['Orderable'].get('price') for p in payload['MPItem']}
    doc = db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?', (bid,)).fetchone()
    if not doc:
        raise HTTPException(409, '旧版排队资料缺失，请重新校验')
    for item in json.loads(doc[0])['items']:
        if item.get('source') not in ('Amazon', 'Amazon_CA'):
            continue
        for variant in item['variants']:
            sku = variant['platform_sku']
            if (sku in unchecked and invalid_reference(variant.get('original'), variant.get('source_price'))
                    and valid_price(prices.get(sku)) and valid_price(variant.get('price'))
                    and Decimal(str(prices[sku])) == Decimal(str(variant['price']))):
                raise HTTPException(409, f'{sku} 来源划线价低于商品售价，本小批未发送，请重新打开批次核价后提交')


def deliver(app, entry, remote=None):
    """只发送已领取的冻结载荷；平台接收不确定时保留原尝试以供对账。"""
    from .walmart_publishing import batch, binding, event
    from .listing_result_worker import authorized, enqueue as poll
    from .blacklist import active_entries, matches
    from contextlib import nullcontext
    catalog = app.state.catalog
    aid, bid = entry['id'], entry['batch_id']
    actor = entry['actor_id']
    feed_id = ''
    result_status = 'rejected'
    state = 'rejected'
    interval = setting('CATALOG_WALMART_FEED_INTERVAL', 400, minimum=0, maximum=3600)
    previous = json.loads(entry['results_json'])
    retry = {}
    try:
        with catalog.connect() as db:
            authorized(db, app, actor)
            batch(db, bid)
            store, bound = binding(db, entry['store_id'], entry['partner_id'])
            if not store['active'] or bound['revision'] != entry['binding_revision']:
                raise HTTPException(409, '排队期间店铺绑定已变化，请核对后重新提交')
            if any(result.get('throttle_count') for result in previous.values()):
                owned = {r[0] for r in db.execute(
                    'SELECT platform_sku FROM walmart_listing_claims WHERE store_id=? AND attempt_id=?',
                    (entry['store_id'], aid))}
                if owned != previous.keys():
                    raise HTTPException(409, '限流等待期间已有其他提交，已停止本小批重试')
            rows = json.loads(entry['rows_json'])
            payload = json.loads(entry['payload_json'])
            check_legacy_prices(db, bid, rows, payload)
            blacklist = active_entries(db)
            if blacklist:
                for lid in {row['listing_id'] for row in rows}:
                    source = db.execute('SELECT data_json FROM current_listings WHERE id=?', (lid,)).fetchone()
                    if source and matches(json.loads(source[0]), blacklist):
                        raise HTTPException(409, '本小批有商品卖家已被拉黑，已阻止提交')
        with (nullcontext(remote) if remote else session(app.state.walmart_publisher, bound, writing=True)) as client:
            feed_id = client.submit(payload, aid)
        state = result_status = 'processing'
        message = '沃尔玛已接收，等待逐项处理'
    except ListingRateLimited as exc:
        # Only an explicit 429 can put the same frozen attempt back into FIFO.
        # Other stores continue; the database deadline survives worker restarts.
        count = max((r.get('throttle_count', 0) for r in previous.values()), default=0) + 1
        stamp = int(time.time())
        interval = max(interval, exc.until - stamp, min(3600, 400 * 2**min(count - 1, 4)))
        limit = setting('CATALOG_WALMART_FEED_RETRIES', 4, minimum=0, maximum=10)
        if count <= limit:
            state = result_status = 'queued'
            retry = dict(throttle_count=count, retry_at=stamp + interval)
            local = datetime.fromtimestamp(stamp + interval, timezone(timedelta(hours=8)))
            message = (f'沃尔玛限流（HTTP 429），北京时间 {local:%m-%d %H:%M:%S} 后自动重试'
                       f'（{count}/{limit}），无需重复提交')
        else:
            message = f'沃尔玛持续限流（HTTP 429），已停止自动重试（{limit} 次），请稍后核对'
    except SubmissionUnknown as exc:
        state = result_status = 'unknown'
        message = str(exc)
    except (WalmartError, VaultError, HTTPException) as exc:
        message = str(exc.detail if isinstance(exc, HTTPException) else exc)
    except Exception:
        logging.exception('Unexpected Walmart feed dispatch error for %s', aid)
        state = result_status = 'unknown'
        message = '提交中断，请核对原批次后关联平台编号'
    request = SimpleNamespace(state=SimpleNamespace(user={'id': actor}))
    outcomes = {sku: dict(status=result_status, message=message, errors=[], **retry) for sku in previous}
    with catalog.connect() as db:
        queue_catalog_lock(db)
        if is_postgres(db):
            write_lock(db, store_scope(entry['store_id']))
        updated = db.execute("""UPDATE walmart_listing_attempts SET state=?,feed_id=?,results_json=?,message=?,updated_at=?
            WHERE id=? AND state='sending' AND feed_id=''""", (state, feed_id, encoded(outcomes), message, now(), aid))
        if updated.rowcount:
            db.execute('UPDATE walmart_submit_queue SET blocked_until=? WHERE attempt_id=?',
                       (retry.get('retry_at', int(time.time()) + interval), aid))
            if feed_id:
                poll(db, aid, actor)
            event(db, bid, request, 'submit_rate_limited' if retry else 'submit_' + state,
                  dict(attempt_id=aid, feed_id=feed_id, **retry))


def tick(app):
    """服务重启后继续领取尚未发送的小批；多个进程争用同一数据库队列。"""
    with app.state.catalog.connect() as db:
        if not db.execute("SELECT 1 FROM walmart_listing_attempts WHERE state='queued' LIMIT 1").fetchone():
            return
        entry = claim(db)
    if entry:
        deliver(app, entry)


async def dispatch_worker(app):
    """单个工作协程领取可发送店铺；慢请求只占用此协程，其他店铺继续调度。"""
    while True:
        try:
            await background_call(tick, app)
        except Exception:
            logging.exception('Walmart submission queue worker')
        await asyncio.sleep(3)


async def serve(app):
    """启动有界工作池；数据库租约防止多个协程/进程同时发送同店小批。

    关服时等待在途发送写回结果，未领取的小批保留在数据库中供重启恢复。
    """
    workers = [asyncio.create_task(dispatch_worker(app)) for _ in range(
        setting('CATALOG_WALMART_SUBMIT_WORKERS', 5, maximum=16))]
    group = asyncio.gather(*workers, return_exceptions=True)
    try:
        # 父任务取消时不要让 gather 先取消工作协程，再在 finally 重复取消，
        # 否则会打断 background_call 等待实际发送线程完成的保护。
        await asyncio.shield(group)
    finally:
        for worker in workers:
            worker.cancel()
        await group

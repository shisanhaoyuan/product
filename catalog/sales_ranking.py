"""Durable calendar-month sales snapshots, grouped by source product across stores.

Only fulfilled quantities and product metadata are persisted, never order/customer data.
HTTP reads use the local snapshot; explicit sync jobs use read-only Marketplace APIs.
"""
import asyncio
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from time import time
from urllib.parse import parse_qsl
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request

from .database import read_snapshot, write_lock
from .store_performance import count_units, records
from .walmart_client import WalmartError

log = logging.getLogger(__name__)
LEASE = 300
ELIGIBLE = "s.active=1 AND a.status='verified' AND a.marketplace IN ('US','CA') AND a.encrypted_credentials<>''"
MATCH = 'j.partner=a.partner_id AND j.revision=a.revision AND j.marketplace=a.marketplace'


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS monthly_sales_jobs(
        store_id INTEGER NOT NULL REFERENCES listing_stores(id),month TEXT NOT NULL,
        partner TEXT NOT NULL,revision INTEGER NOT NULL,marketplace TEXT NOT NULL,
        state TEXT NOT NULL,token TEXT NOT NULL,actor_id INTEGER,updated BIGINT NOT NULL,
        lease_until BIGINT NOT NULL,as_of TEXT NOT NULL,synced_at TEXT NOT NULL,
        data_as_of TEXT NOT NULL,message TEXT NOT NULL,PRIMARY KEY(store_id,month))''')
    db.execute('''CREATE TABLE IF NOT EXISTS monthly_sales_items(
        store_id INTEGER NOT NULL,month TEXT NOT NULL,sku TEXT NOT NULL,
        units BIGINT NOT NULL,spu_key TEXT NOT NULL,mapped INTEGER NOT NULL,
        listing_id TEXT NOT NULL,source TEXT NOT NULL,asin TEXT NOT NULL,
        title TEXT NOT NULL,image TEXT NOT NULL,source_url TEXT NOT NULL,
        PRIMARY KEY(store_id,month,sku))''')
    db.execute('CREATE INDEX IF NOT EXISTS monthly_sales_groups ON monthly_sales_items(month,spu_key,store_id)')
    db.execute('CREATE INDEX IF NOT EXISTS monthly_sales_queue ON monthly_sales_jobs(state,updated)')


def month_bounds(month):
    if not re.fullmatch(r'20[0-9]{2}-(0[1-9]|1[0-2])', month):
        raise HTTPException(422, '月份格式应为 YYYY-MM')
    year, number = map(int, month.split('-'))
    start = datetime(year, number, 1, tzinfo=timezone.utc)
    end = datetime(year + (number == 12), number % 12 + 1, 1, tzinfo=timezone.utc)
    if start > datetime.now(timezone.utc):
        raise HTTPException(422, '不能查询未来月份')
    return start, end


def stamp(value):
    return value.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def stores(db, store_id=0, marketplace=''):
    return [dict(row) for row in db.execute(f'''SELECT s.id,s.name,a.partner_id,a.revision,a.marketplace
        FROM listing_stores s JOIN walmart_accounts a ON a.store_id=s.id
        WHERE {ELIGIBLE} AND (?=0 OR s.id=?) AND (?='' OR a.marketplace=?) ORDER BY s.name''',
        (store_id, store_id, marketplace, marketplace))]


def enqueue(catalog, month, store_id, marketplace, actor):
    month_bounds(month)
    now = datetime.now(timezone.utc)
    with catalog.connect() as db:
        write_lock(db, 'monthly-sales')
        targets = stores(db, store_id, marketplace)
        if not targets:
            raise HTTPException(409, '没有符合条件且已验证授权的店铺')
        for target in targets:
            sid = target['id']
            previous = db.execute('SELECT * FROM monthly_sales_jobs WHERE store_id=? AND month=?', (sid, month)).fetchone()
            same = previous and (previous['partner'], previous['revision'], previous['marketplace']) == (
                target['partner_id'], target['revision'], target['marketplace'])
            if same and (previous['state'] == 'queued' or previous['state'] == 'running' and previous['lease_until'] > time()):
                continue
            if not same:
                db.execute('DELETE FROM monthly_sales_items WHERE store_id=? AND month=?', (sid, month))
            db.execute('''INSERT INTO monthly_sales_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(store_id,month) DO UPDATE SET partner=excluded.partner,revision=excluded.revision,
                marketplace=excluded.marketplace,state=excluded.state,token=excluded.token,actor_id=excluded.actor_id,
                updated=excluded.updated,lease_until=0,as_of=excluded.as_of,synced_at=excluded.synced_at,
                data_as_of=excluded.data_as_of,message=excluded.message''',
                (sid, month, target['partner_id'], target['revision'], target['marketplace'], 'queued', '', actor,
                 int(time()), 0, stamp(now), previous['synced_at'] if same else '',
                 previous['data_as_of'] if same else '', '等待同步'))
    return {'queued': len(targets)}


def order_time(value):
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value / 1000, timezone.utc)
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    raise WalmartError('订单缺少有效创建时间，无法确定所属月份')


def collect(remote, start, end, progress):
    """Deduplicate fulfilled order lines across channels, enforcing a half-open month."""
    totals, metadata, seen = Counter(), {}, {}
    channels = ['SellerFulfilled', 'WFSFulfilled'] + (['3PLFulfilled'] if remote.marketplace == 'US' else [])
    for channel in channels:
        initial = dict(createdStartDate=stamp(start), createdEndDate=stamp(end), shipNodeType=channel,
                       limit=200, productInfo='true')
        params, cursors, page_keys = initial, set(), set()
        for _ in range(10000):
            progress()
            raw = remote.call('GET', '/v3/orders', headers={'WM_GLOBAL_VERSION': '3.1'}, params=params)
            result = raw.get('list') if isinstance(raw, dict) else None
            if not isinstance(result, dict) or not isinstance(result.get('meta'), dict):
                raise WalmartError('沃尔玛未返回完整订单分页信息')
            meta = result['meta']
            rows = records((result.get('elements') or {}).get('order', []))
            if not rows and meta.get('totalCount') not in (0, '0'):
                raise WalmartError('订单分页缺少明细，未保存不完整销量')
            identity = tuple((str(o.get('purchaseOrderId')), str(o.get('orderDate'))) for o in rows)
            if rows and identity in page_keys:
                raise WalmartError('订单分页未前进，请重新同步')
            page_keys.add(identity)
            for order in rows:
                date = order_time(order.get('orderDate'))
                if not start <= date < end:
                    continue
                if not order.get('purchaseOrderId'):
                    raise WalmartError('订单缺少采购订单号')
                for line in records((order.get('orderLines') or {}).get('orderLine')):
                    if line.get('lineNumber') is None:
                        raise WalmartError('订单缺少行号')
                    item = line.get('item') or {}
                    sku = item.get('sku')
                    if not isinstance(sku, str) or not sku.strip():
                        raise WalmartError('订单行缺少 SKU')
                    statuses = records((line.get('orderLineStatuses') or {}).get('orderLineStatus'))
                    if not statuses or any(not isinstance(s.get('status'), str) for s in statuses):
                        raise WalmartError('订单行缺少状态')
                    amount = sum(count_units(s['statusQuantity']['amount']) for s in statuses
                                 if s['status'].upper() in ('SHIPPED', 'DELIVERED'))
                    quantity = count_units(line['orderLineQuantity']['amount'])
                    if amount > quantity:
                        raise WalmartError('订单行已发货件数超过购买件数，请稍后重新同步')
                    key = (str(order['purchaseOrderId']), str(line['lineNumber']))
                    if key in seen:
                        if seen[key] != (sku, amount):
                            raise WalmartError('分页期间订单状态发生变化，请重新同步')
                        continue
                    seen[key] = (sku, amount)
                    if amount:
                        totals[sku] += amount
                        metadata[sku] = {'title': str(item.get('productName') or sku)[:1000],
                                         'image': item.get('imageUrl') or ''}
            cursor = meta.get('nextCursor') or meta.get('nextCursorMark')
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in cursors:
                raise WalmartError('订单分页未前进，请重新同步')
            cursors.add(cursor)
            fields = dict(parse_qsl(cursor.lstrip('?'), keep_blank_values=True))
            # Never follow a remote URL, or let its query replace month/channel filters.
            params = {**(fields or {'cursor': cursor}), **initial}
        else:
            raise WalmartError('订单页数超过本次处理上限，未保存不完整销量')
    return totals, metadata


def chunks(values, size=200):
    values = list(values)
    for offset in range(0, len(values), size):
        yield values[offset:offset + size]


def resolve_products(db, sid, partner, skus, postgres):
    """Exact submitted listing first; permanent source+ASIN reservation as fallback.

    Ambiguous child identities remain separate instead of guessing a parent by title.
    Only selected attempts and selected listing JSON are read.
    """
    resolved, listing_ids = {}, {}
    for chunk in chunks(skus):
        marks = ','.join('?' for _ in chunk)
        claims = list(db.execute(f'''SELECT c.platform_sku,c.attempt_id FROM walmart_listing_claims c
            JOIN walmart_listing_attempts a ON a.id=c.attempt_id
            WHERE c.store_id=? AND a.partner_id=? AND c.platform_sku IN ({marks})''', (sid, partner, *chunk)))
        wanted = {r['platform_sku']: r['attempt_id'] for r in claims}
        aids = set(wanted.values())
        if aids:
            rows = db.execute('SELECT id,rows_json FROM walmart_listing_attempts WHERE id IN (' + ','.join('?' for _ in aids) + ')', tuple(aids))
            for attempt in rows:
                for item in json.loads(attempt['rows_json']):
                    sku = item.get('platform_sku')
                    if wanted.get(sku) == attempt['id'] and item.get('listing_id'):
                        listing_ids[sku] = item['listing_id']
        kind = "ps.identity_key::jsonb->>0" if postgres else "json_extract(ps.identity_key,'$[0]')"
        value = "ps.identity_key::jsonb->>1" if postgres else "json_extract(ps.identity_key,'$[1]')"
        candidates = defaultdict(dict)
        for r in db.execute(f'''WITH reservations AS MATERIALIZED (
            SELECT ps.platform_sku,ps.source_key,{kind} AS kind,{value} AS identity_value
            FROM platform_skus ps WHERE ps.store_id=? AND ps.platform_sku IN ({marks})
            AND NOT EXISTS (SELECT 1 FROM walmart_listing_claims c
                JOIN walmart_listing_attempts a ON a.id=c.attempt_id
                WHERE c.store_id=ps.store_id AND c.platform_sku=ps.platform_sku AND a.partner_id<>?)
        ), identities AS (
            SELECT l.id,l.product_id,p.source,p.asin,l.sku FROM listings l JOIN products p ON p.id=l.product_id
            UNION ALL
            SELECT l.id,l.product_id,p.source,v.asin,v.sku FROM variants v
                JOIN listings l ON l.id=v.listing_id JOIN products p ON p.id=l.product_id
        ) SELECT r.platform_sku,i.id,i.product_id FROM reservations r JOIN identities i
            ON r.source_key=lower(trim(i.source))
            AND r.kind=CASE WHEN coalesce(trim(i.asin),'')='' THEN 'sku' ELSE 'asin' END
            AND r.identity_value=CASE WHEN coalesce(trim(i.asin),'')='' THEN trim(i.sku) ELSE upper(trim(i.asin)) END
            ORDER BY i.id''', (sid, *chunk, partner)):
            candidates[r['platform_sku']][r['product_id']] = r['id']
        for sku, parents in candidates.items():
            if sku not in listing_ids and len(parents) == 1:
                listing_ids[sku] = next(iter(parents.values()))
    by_id = {}
    for chunk in chunks(set(listing_ids.values())):
        for row in db.execute('''SELECT l.id,l.product_id,p.source,p.asin,l.data_json FROM listings l
                JOIN products p ON p.id=l.product_id WHERE l.id IN (''' + ','.join('?' for _ in chunk) + ')', chunk):
            data = json.loads(row['data_json'])
            images = data.get('images') or []
            url = data.get('source_url') or ''
            if row['source'] in ('Amazon', 'Amazon_CA') and re.fullmatch('[A-Z0-9]{10}', row['asin']):
                url = f"https://www.amazon.{'ca' if row['source'] == 'Amazon_CA' else 'com'}/dp/{row['asin']}"
            by_id[row['id']] = dict(spu_key='product:' + row['product_id'], mapped=1, listing_id=row['id'],
                source=row['source'], asin=row['asin'], title=(data.get('copy') or {}).get('title') or row['asin'],
                image=images[0] if images else '', source_url=url)
    for sku, lid in listing_ids.items():
        if lid in by_id:
            resolved[sku] = by_id[lid]
    return resolved


class Superseded(Exception):
    pass


def tick(app):
    from .credential_vault import decrypt, VaultError
    from .listing_result_worker import authorized
    from .walmart_publishing import binding
    from .store_items import image_url

    catalog = app.state.catalog
    now, token = int(time()), uuid4().hex
    with catalog.connect() as db:
        write_lock(db, 'monthly-sales')
        # One job at a time across processes keeps full-month scans off request lanes.
        if db.execute("SELECT 1 FROM monthly_sales_jobs WHERE state='running' AND lease_until>? LIMIT 1", (now,)).fetchone():
            return False
        row = db.execute("""SELECT * FROM monthly_sales_jobs WHERE state='queued'
            OR (state='running' AND lease_until<=?) ORDER BY updated,store_id,month LIMIT 1""", (now,)).fetchone()
        if not row:
            return False
        task = dict(row)
        db.execute("UPDATE monthly_sales_jobs SET state='running',token=?,lease_until=?,message='读取订单' WHERE store_id=? AND month=?",
                   (token, now + LEASE, task['store_id'], task['month']))
    key = (task['store_id'], task['month'], token)
    pages = 0

    def check_binding(db):
        authorized(db, app, task['actor_id'])
        _, current = binding(db, task['store_id'], include_spec=False)
        if (current['partner_id'], current['revision'], current['marketplace']) != (task['partner'], task['revision'], task['marketplace']):
            raise WalmartError('店铺授权已变化，请重新同步')
        return current

    def progress():
        nonlocal pages
        if getattr(app.state, 'sales_ranking_stopping', False):
            raise WalmartError('服务正在重启，请重新同步')
        pages += 1
        with catalog.connect() as db:
            check_binding(db)
            result = db.execute('''UPDATE monthly_sales_jobs SET updated=?,lease_until=?,message=?
                WHERE store_id=? AND month=? AND token=?''', (int(time()), int(time()) + LEASE, f'读取订单 · 第 {pages} 页', *key))
            if result.rowcount != 1:
                raise Superseded()

    try:
        with catalog.connect() as db:
            bound = check_binding(db)
        start, end = month_bounds(task['month'])
        end = min(end, order_time(task['as_of']))
        with app.state.walmart_publisher.session(decrypt(task['store_id'], bound['encrypted_credentials'], bound['marketplace']),
                bound['partner_id'], marketplace=bound['marketplace']) as remote:
            totals, metadata = collect(remote, start, end, progress)
        with catalog.connect() as db:
            mapped = resolve_products(db, task['store_id'], task['partner'], totals, catalog.postgres)
        values = []
        for sku, units in totals.items():
            item = mapped.get(sku, dict(spu_key=f"sku:{task['store_id']}:{sku}", mapped=0, listing_id='', source='', asin='',
                                      title=metadata[sku]['title'], image='', source_url=''))
            values.append((task['store_id'], task['month'], sku, units, item['spu_key'], item['mapped'], item['listing_id'],
                           item['source'], item['asin'], item['title'][:1000], image_url(item['image'] or metadata[sku]['image']), item['source_url']))
        with catalog.connect() as db:
            write_lock(db, 'monthly-sales')
            check_binding(db)
            result = db.execute('''UPDATE monthly_sales_jobs SET state='ready',lease_until=0,updated=?,synced_at=?,
                data_as_of=as_of,message='' WHERE store_id=? AND month=? AND token=?''', (int(time()), stamp(datetime.now(timezone.utc)), *key))
            if result.rowcount != 1:
                raise Superseded()
            db.execute('DELETE FROM monthly_sales_items WHERE store_id=? AND month=?', key[:2])
            if values:
                db.executemany('INSERT INTO monthly_sales_items VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', values)
    except Superseded:
        pass
    except Exception as exc:
        if isinstance(exc, (WalmartError, VaultError, HTTPException)):
            message = str(exc.detail if isinstance(exc, HTTPException) else exc)
        else:
            log.exception('Monthly sales sync failed for store %s', task['store_id'])
            message = '订单数据不完整或连接失败，请重试；未覆盖上次成功结果'
        with catalog.connect() as db:
            db.execute("UPDATE monthly_sales_jobs SET state='failed',lease_until=0,updated=?,message=? WHERE store_id=? AND month=? AND token=?",
                       (int(time()), message[:1000], *key))
    return True


async def serve(app):
    from .concurrency import background_call
    while True:
        try:
            await background_call(tick, app)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('Monthly sales worker will retry its durable queue')
        await asyncio.sleep(2)


def snapshot(catalog, month, store_id, marketplace, page, search='', spu_key=''):
    month_bounds(month)
    with catalog.connect() as db:
        read_snapshot(db)
        available = stores(db)
        targets = [s for s in available if (not store_id or s['id'] == store_id) and (not marketplace or s['marketplace'] == marketplace)]
        statuses = []
        for s in targets:
            row = db.execute('''SELECT state,updated,synced_at,data_as_of,message FROM monthly_sales_jobs
                WHERE store_id=? AND month=? AND partner=? AND revision=? AND marketplace=?''',
                (s['id'], month, s['partner_id'], s['revision'], s['marketplace'])).fetchone()
            statuses.append({k: s[k] for k in ('id', 'name', 'marketplace')} | (dict(row) if row else dict(state='missing', synced_at='', data_as_of='', message='尚未同步')))
        common = f'''FROM monthly_sales_items i JOIN monthly_sales_jobs j ON j.store_id=i.store_id AND j.month=i.month
            JOIN walmart_accounts a ON a.store_id=i.store_id JOIN listing_stores s ON s.id=i.store_id
            WHERE i.month=? AND {MATCH} AND {ELIGIBLE} AND j.synced_at<>''
            AND (?=0 OR i.store_id=?) AND (?='' OR a.marketplace=?)'''
        args = [month, store_id, store_id, marketplace, marketplace]
        if spu_key:
            common += ' AND i.spu_key=?'
            args.append(spu_key)
            total = db.execute('SELECT count(1) ' + common, args).fetchone()[0]
            rows = [dict(r) for r in db.execute('SELECT i.*,s.name AS store_name,a.marketplace ' + common +
                    ' ORDER BY i.units DESC,i.store_id,i.sku LIMIT 50 OFFSET ?', (*args, (page - 1) * 50))]
            return dict(items=rows, total=total, page=page, page_size=50)
        if search:
            # Match a group if any of its SKU/title/ASIN rows match, retaining its full sales total.
            contains = 'strpos' if catalog.postgres else 'instr'
            match = f"({contains}(lower(i.title),?)>0 OR {contains}(lower(i.asin),?)>0 OR {contains}(lower(i.sku),?)>0)"
            having = f' HAVING MAX(CASE WHEN {match} THEN 1 ELSE 0 END)=1'
            args += [search.casefold()] * 3
        else:
            having = ''
        grouped = '''SELECT i.spu_key,MAX(i.mapped) AS mapped,MIN(i.listing_id) AS listing_id,MIN(i.source) AS source,
            MIN(i.asin) AS asin,MIN(i.title) AS title,MAX(i.image) AS image,MAX(i.source_url) AS source_url,
            SUM(i.units) AS units,COUNT(DISTINCT i.store_id) AS store_count,COUNT(1) AS sku_count ''' + common + ' GROUP BY i.spu_key' + having
        summary = dict(db.execute('''SELECT count(1) AS total,COALESCE(sum(units),0) AS units,
            COALESCE(sum(mapped),0) AS spu_count,COALESCE(sum(CASE WHEN mapped=0 THEN 1 ELSE 0 END),0) AS unmapped
            FROM (''' + grouped + ') g', args).fetchone())
        rows = [dict(r) for r in db.execute(grouped + ' ORDER BY units DESC,i.spu_key LIMIT 20 OFFSET ?', (*args, (page - 1) * 20))]
        for index, row in enumerate(rows, (page - 1) * 20 + 1):
            row['rank'] = index
        return dict(items=rows, page=page, page_size=20, month=month, timezone='UTC', **summary,
                    stores=[{k: s[k] for k in ('id', 'name', 'marketplace')} for s in available], coverage=statuses)


def routes(catalog):
    router = APIRouter(prefix='/api/sales-ranking')

    @router.get('')
    def read(month: str, store_id: int = Query(0, ge=0), marketplace: str = Query('', pattern='^(US|CA)?$'),
             page: int = Query(1, ge=1), search: str = Query('', max_length=200)):
        return snapshot(catalog, month, store_id, marketplace, page, search.strip())

    @router.get('/details')
    def details(month: str, spu_key: str = Query(..., min_length=1, max_length=500),
                store_id: int = Query(0, ge=0), marketplace: str = Query('', pattern='^(US|CA)?$'), page: int = Query(1, ge=1)):
        return snapshot(catalog, month, store_id, marketplace, page, spu_key=spu_key)

    @router.post('/sync', status_code=202)
    def sync(request: Request, month: str, store_id: int = Query(0, ge=0), marketplace: str = Query('', pattern='^(US|CA)?$')):
        actor = (getattr(request.state, 'user', None) or {}).get('id')
        return enqueue(catalog, month, store_id, marketplace, actor)

    return router

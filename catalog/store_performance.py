"""绑定店铺近 30 天的销售与退货排行；仅缓存商品摘要和按 SKU 汇总的件数。"""
import json
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from time import time
from urllib.parse import parse_qsl, quote
from uuid import uuid4

from .database import write_lock
from .walmart_client import WalmartError

logger = logging.getLogger(__name__)


def initialize(db):
    """每家店的销量和退货独立刷新；任务标识保护跨进程重试和换绑。"""
    from .sales_ranking import initialize as initialize_monthly_sales
    initialize_monthly_sales(db)
    db.execute("""CREATE TABLE IF NOT EXISTS walmart_store_rankings(
        store_id INTEGER NOT NULL REFERENCES listing_stores(id),metric TEXT NOT NULL,
        partner TEXT NOT NULL,revision INTEGER NOT NULL,job TEXT NOT NULL,state TEXT NOT NULL,
        updated BIGINT NOT NULL,as_of TEXT NOT NULL,message TEXT NOT NULL,
        PRIMARY KEY(store_id,metric))""")
    db.execute("""CREATE TABLE IF NOT EXISTS walmart_store_rank_items(
        store_id INTEGER NOT NULL,metric TEXT NOT NULL,sku TEXT NOT NULL,
        units INTEGER NOT NULL,refunded INTEGER,item_json TEXT NOT NULL,PRIMARY KEY(store_id,metric,sku))""")
    db.execute("""CREATE INDEX IF NOT EXISTS walmart_rank_units ON
        walmart_store_rank_items(store_id,metric,units,sku)""")


def count_units(value):
    """平台使用数字或整数字符串，缺失、负数或小数不能冒充零件。"""
    if type(value) not in (int, str) or not str(value).isascii() or not str(value).isdigit():
        raise WalmartError('沃尔玛返回的商品件数无法核实')
    return int(value)


def records(value):
    """校验一页远端明细的结构，避免权限异常或数据缺失显示成零销量。"""
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise WalmartError('沃尔玛明细响应不完整，请重新查询')
    return value


def pages(remote, path, params, progress):
    """跟随平台查询串分页，始终访问同一个官方端点，不跟随外部 URL。"""
    seen = set()
    initial = params
    while True:
        raw = remote.call('GET', path, headers={'WM_GLOBAL_VERSION': '3.1'}, params=params)
        result = raw.get('list') if path == '/v3/orders' else raw
        if not isinstance(result, dict) or not isinstance(result.get('meta'), dict):
            raise WalmartError('沃尔玛未返回订单或退货的分页信息')
        progress()
        if result['meta'].get('totalCount') in (0, '0'):
            return
        yield result
        meta = result['meta']
        cursor = meta.get('nextCursor') or meta.get('nextCursorMark')
        if not cursor:
            return
        if not isinstance(cursor, str) or cursor in seen:
            raise WalmartError('沃尔玛返回的明细分页游标异常，请重新查询')
        seen.add(cursor)
        fields = dict(parse_qsl(cursor.lstrip('?'), keep_blank_values=True))
        params = {**initial, **fields} if fields else {**initial, 'cursor': cursor}


def sales(remote, start, end, progress):
    """按订单创建时间选取窗口，累加各订单行已发货及已送达状态的件数。"""
    totals, seen = Counter(), set()
    channels = ['SellerFulfilled', 'WFSFulfilled']
    if remote.marketplace == 'US':
        channels.append('3PLFulfilled')
    for channel in channels:
        params = dict(createdStartDate=start, createdEndDate=end, shipNodeType=channel, limit=200)
        for page in pages(remote, '/v3/orders', params, progress):
            for order in records(page['elements']['order']):
                for line in records(order['orderLines']['orderLine']):
                    key = (order['purchaseOrderId'], str(line['lineNumber']))
                    if key in seen:
                        continue
                    seen.add(key)
                    statuses = records(line['orderLineStatuses']['orderLineStatus'])
                    amount = sum(count_units(s['statusQuantity']['amount']) for s in statuses
                                 if s['status'].upper() in ('SHIPPED', 'DELIVERED'))
                    if amount:
                        totals[line['item']['sku']] += amount
    return totals


def returns(remote, start, end, progress):
    """按退货单行去重；缺少 SKU 时按原采购订单行精确匹配。"""
    totals, refunded, unknown_refunds = Counter(), Counter(), set()
    seen, order_skus = set(), {}
    params = dict(returnCreationStartDate=start, returnCreationEndDate=end, limit=100)
    # 加拿大 WFS 退货须单独读取；同一单行可能也出现在默认结果中。
    filters = [params, {**params, 'isWFSEnabled': 'Y'}] if remote.marketplace == 'CA' else [params]
    for query in filters:
        for page in pages(remote, '/v3/returns', query, progress):
            for order in records(page['returnOrders']):
                for line in records(order['returnOrderLines']):
                    key = (order['returnOrderId'], str(line['returnOrderLineNumber']))
                    if key in seen:
                        continue
                    seen.add(key)
                    status = line['status'].upper()
                    if 'CANCEL' in status or any(e.get('eventTag') == 'RETURN_CANCELLED'
                                                 for e in line.get('returnTrackingDetail') or []):
                        continue
                    sku = (line.get('item') or {}).get('sku')
                    if not sku:
                        po = str(line['purchaseOrderId'])
                        if po not in order_skus:
                            raw = remote.call('GET', '/v3/orders/' + quote(po, safe=''),
                                              headers={'WM_GLOBAL_VERSION': '3.1'})
                            original = raw.get('order') or raw
                            if str(original.get('purchaseOrderId')) != po:
                                raise WalmartError('退货单与原采购订单不匹配')
                            order_skus[po] = {str(r['lineNumber']): r['item']['sku']
                                              for r in records(original['orderLines']['orderLine'])}
                            progress()
                        sku = order_skus[po].get(str(line['purchaseOrderLineNumber']))
                    if not sku:
                        raise WalmartError('沃尔玛退货单缺少可核对的商品 SKU')
                    quantity = line['quantity']
                    totals[sku] += count_units(quantity.get('amount', quantity.get('measurementValue')))
                    if line.get('refundedQty') is None:
                        unknown_refunds.add(sku)
                    else:
                        refunded[sku] += count_units(line['refundedQty'])
    return totals, refunded, unknown_refunds


def store_catalog(remote, progress):
    """美站可能用同一游标连续返回不同页；按实际 SKU 判断进展并核对总数。"""
    from .store_items import item_info

    items = {}
    expected = None
    cursor = '*'
    while True:
        raw = remote.items(cursor, limit=200 if remote.marketplace == 'US' else 50)
        reported = raw.get('totalItems')
        if reported is not None:
            total = count_units(reported)
            expected = total if expected is None else max(expected, total)
        rows = records(raw.get('ItemResponse'))
        before = len(items)
        for row in rows:
            item = item_info(row)
            items[item['sku']] = item
        progress()
        if expected is not None and len(items) >= expected:
            return items
        cursor = raw.get('nextCursor')
        if not rows or not cursor:
            if expected is None:
                return items
            raise WalmartError(f'商品分页提前结束，已读取 {len(items)} 个 SKU，平台报告 {expected} 个')
        if not isinstance(cursor, str):
            raise WalmartError('沃尔玛返回的商品分页游标格式异常')
        if len(items) == before:
            total_hint = f'，平台报告 {expected} 个' if expected is not None else ''
            raise WalmartError(f'商品分页未返回新 SKU，已读取 {before} 个{total_hint}')


class Superseded(Exception):
    """其他执行者已经替换此任务。"""


def build(catalog, session, request, sid, metric, job, bound, end):
    """后台分页读取完整数据，再原子替换排行。失败时不会发布部分结果。"""
    key = (sid, metric, job)
    message = {'sales': '读取销售订单', 'catalog': '读取店铺商品'}.get(metric, '读取退货单')
    page_count = 0

    def progress():
        """更新进度和租期；任务被替换时立即停止读取。"""
        nonlocal page_count
        page_count += 1
        with catalog.connect() as db:
            updated = db.execute("""UPDATE walmart_store_rankings SET updated=?,message=?
                WHERE store_id=? AND metric=? AND job=?""",
                (int(time()), f'{message} · 第 {page_count} 页', *key))
            if updated.rowcount != 1:
                raise Superseded()

    try:
        with session(request, sid) as (remote, current):
            if (current['partner_id'], current['revision']) != (bound['partner_id'], bound['revision']):
                raise WalmartError('店铺绑定已变化，请重新查询')
            start = (end - timedelta(days=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
            finish = end.strftime('%Y-%m-%dT%H:%M:%SZ')
            refunded, unknown_refunds = Counter(), set()
            if metric == 'catalog':
                # A price refresh only needs the complete item list, not orders or returns.
                totals = Counter()
            elif metric == 'sales':
                totals = sales(remote, start, finish, progress)
            else:
                totals, refunded, unknown_refunds = returns(remote, start, finish, progress)
            message, page_count = '读取店铺商品', 0
            items = store_catalog(remote, progress)
            from .store_shipping import attach_shipping
            message, page_count = '读取配送模板', 0
            attach_shipping(remote, list(items.values()), progress)
            with catalog.connect() as db:
                write_lock(db, f'store-ranking:{sid}:{metric}')
                updated = db.execute("""UPDATE walmart_store_rankings SET state='ready',updated=?,message=''
                    WHERE store_id=? AND metric=? AND job=?""", (int(time()), *key))
                if updated.rowcount != 1:
                    return
                db.execute('DELETE FROM walmart_store_rank_items WHERE store_id=? AND metric=?', (sid, metric))
                db.executemany('INSERT INTO walmart_store_rank_items VALUES(?,?,?,?,?,?)',
                               [(sid, metric, sku, totals[sku], None if sku in unknown_refunds else refunded[sku],
                                 json.dumps(item, ensure_ascii=False))
                                for sku, item in items.items()])
    except Superseded:
        return
    except Exception as exc:
        from fastapi import HTTPException
        if isinstance(exc, (WalmartError, HTTPException)):
            reason = str(exc.detail if isinstance(exc, HTTPException) else exc)
        else:
            logger.exception('Store ranking failed for %s (%s)', sid, metric)
            reason = '沃尔玛返回的数据无法完整统计'
        with catalog.connect() as db:
            db.execute("""UPDATE walmart_store_rankings SET state='failed',updated=?,message=?
                WHERE store_id=? AND metric=? AND job=?""", (int(time()), f'{message}失败：{reason}', *key))


def ranking(catalog, session, request, background, sid, metric, direction, page, sku, refresh, retry_failed,
            advice='', stock='', warm=False):
    """同店同指标复用一次完整快照，先全店排序再分页，允许查询零销量商品。"""
    from .walmart_publishing import binding
    from .store_items import attach_images, attach_walmart_links

    column = 'refunded' if metric == 'refunds' else 'units'
    metric = 'returns' if metric == 'refunds' else metric
    timestamp = int(time())
    with catalog.connect() as db:
        _, bound = binding(db, sid, include_spec=False)
        row = db.execute('SELECT * FROM walmart_store_rankings WHERE store_id=? AND metric=?',
                         (sid, metric)).fetchone()
        if metric == 'catalog' and not refresh and (not row or row['state'] != 'loading'):
            # Sales/return snapshots also contain the full platform catalog.
            recent = db.execute("""SELECT * FROM walmart_store_rankings WHERE store_id=? AND partner=?
                AND revision=? AND state='ready' AND updated>? ORDER BY updated DESC,metric LIMIT 1""",
                (sid,bound['partner_id'],bound['revision'],timestamp-900)).fetchone()
            if recent:
                row = recent
        same = row and row['partner'] == bound['partner_id'] and row['revision'] == bound['revision']
        running = same and row['state'] == 'loading' and timestamp - row['updated'] < 300
        expired = same and page == 1 and row['state'] == 'ready' and timestamp - row['updated'] >= 900
        retry = same and retry_failed and row['state'] == 'failed'
        if not running and (not same or refresh or retry or expired or row['state'] == 'loading'):
            write_lock(db, f'store-ranking:{sid}:{metric}')
            current_job = db.execute('SELECT job,state FROM walmart_store_rankings WHERE store_id=? AND metric=?',
                                     (sid,metric)).fetchone()
            if current_job and (not row or current_job['job'] != row['job'] or current_job['state'] != row['state']):
                return dict(state='loading',message='正在更新商品列表')
            end = datetime.fromtimestamp(timestamp, timezone.utc)
            job = uuid4().hex
            db.execute("""INSERT INTO walmart_store_rankings VALUES(?,?,?,?,?,'loading',?,?,'准备读取')
                ON CONFLICT(store_id,metric) DO UPDATE SET partner=excluded.partner,revision=excluded.revision,
                job=excluded.job,state=excluded.state,updated=excluded.updated,as_of=excluded.as_of,
                message=excluded.message""", (sid, metric, bound['partner_id'], bound['revision'], job,
                                               timestamp, end.isoformat()))
            background.add_task(build, catalog, session, request, sid, metric, job, bound, end)
            return dict(state='loading', message='准备读取')
        if row['state'] != 'ready':
            return dict(state=row['state'], message=row['message'])
        if warm:
            return dict(state='ready')
        catalog_order = metric == 'catalog'
        metric = row['metric']
        where, args = 'store_id=? AND metric=?', [sid, metric]
        if sku:
            where += ' AND sku=?'
            args.append(sku)
        snapshot = dict(row)
    # Release the ranking lock before comparing with local catalog data.
    from .store_price_watch import compare, add_stock, stock_events, market_config, catalog_actor
    from .database import read_snapshot
    with catalog.connect() as db:
        read_snapshot(db)
        _, current = binding(db, sid, bound['partner_id'], include_spec=False)
        if current['revision'] != bound['revision'] or not db.execute("""SELECT 1 FROM walmart_store_rankings
                WHERE store_id=? AND metric=? AND job=? AND state='ready'""",
                (sid, metric, snapshot['job'])).fetchone():
            return dict(state='loading', message='正在更新商品列表')
        order = 'DESC' if direction == 'desc' else 'ASC'
        filtered = bool(advice or stock)
        limit = '' if filtered else ' LIMIT 50 OFFSET ?'
        ordering = 'sku' if catalog_order else f'{column} {order} NULLS LAST,sku'
        rows = db.execute(f"""SELECT units,refunded,item_json FROM walmart_store_rank_items WHERE {where}
            ORDER BY {ordering}{limit}""", args if filtered else [*args, (page-1)*50])
        items = [dict(json.loads(r['item_json']), units=r['units'], refunded=r['refunded']) for r in rows]
        factor = compare(db, request, sid, bound['partner_id'], bound['marketplace'], items,
                         include_stock=not advice or bool(stock))
        plan = None
        if filtered:
            items = [i for i in items if (not advice or i['comparison']['advice'] == advice)
                     and (not stock or i['comparison']['stock'] == stock)]
            if advice == 'up':
                from .store_raises import preview
                plan = preview(db, sid, bound, items, factor)
            total = len(items)
            items = items[(page-1)*50:page*50]
        else:
            total = db.execute(f'SELECT COUNT(*) FROM walmart_store_rank_items WHERE {where}', args).fetchone()[0]
        if advice and not stock:
            asins = {i['comparison']['asin'] for i in items if i['comparison'].get('asin')}
            config, actor = market_config(bound['marketplace']), catalog_actor(request)
            add_stock(db, items, stock_events(db, asins, config, actor), sid, config, actor)
        attach_images(db, items, sid, bound['partner_id'])
        attach_walmart_links(items, bound['marketplace'])
        return dict(state='ready', as_of=snapshot['as_of'], items=items, total=total,
                    multiplier=factor, raise_plan=plan, snapshot=snapshot['job'],
                    cursor=str(page+1) if page*50 < total else '', partner=bound['partner_id'],
                    revision=bound['revision'], marketplace=bound['marketplace'],
                    currency='CAD' if bound['marketplace']=='CA' else 'USD')

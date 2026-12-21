"""Single-day order checks and versioned purchase URL backfills."""
import asyncio
from collections import defaultdict, deque
from datetime import date, timedelta
import json
import logging
import os
import re
from time import monotonic

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError
from starlette.concurrency import run_in_threadpool

from .amazon_markets import MARKETS, product_url
from .blacklist import seller_key
from .database import is_postgres, stored_jsonb
from .models import safe_url
from . import order_sync as sync
from .concurrency import background_call

router = APIRouter()
log = logging.getLogger(__name__)


def initialize(app):
    sync.initialize(app.state.catalog)
    app.state.order_api_calls = deque()


def _limit(request):
    # Also bound legacy preview calls, e.g. a browser repeatedly evaluating a console expression.
    calls = request.app.state.order_api_calls
    now = monotonic()
    while calls and calls[0] <= now - 60:
        calls.popleft()
    if len(calls) >= 12:
        raise HTTPException(429, '查询过于频繁，请稍后再试', headers={'Retry-After': '60'})
    calls.append(now)


class OrderLine(BaseModel):
    # Retain only fields needed for the check. Missing and unfilled are different.
    orderDate: str
    shopName: str | None
    walmartSku: str | None
    purchaseUrl: str | None


class OrderResult(BaseModel):
    total: int
    rows: list[OrderLine]


class PurchaseLine(OrderLine):
    id: PositiveInt
    version: PositiveInt
    marketplace: str
    manualEditable: bool


class PurchaseOrders(OrderResult):
    rows: list[PurchaseLine]


class Selection(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: PositiveInt
    version: PositiveInt
    url: str = Field(min_length=1, max_length=12000)


class Backfill(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[Selection] = Field(min_length=1, max_length=100)


class Receipt(BaseModel):
    index: int
    id: PositiveInt
    success: bool
    status: int
    version: PositiveInt | None = None


class WriteResult(BaseModel):
    requestId: str
    total: int
    succeeded: int
    failed: int
    results: list[Receipt]


def _settings():
    key = os.getenv('ORDER_API_KEY', '').strip()
    if not (32 <= len(key) <= 256 and key.isascii() and key.isprintable()):
        raise HTTPException(503, '订单接口密钥未配置或格式不正确')
    try:
        base = httpx.URL(os.getenv('ORDER_API_BASE', '').strip())
    except httpx.InvalidURL:
        raise HTTPException(503, '订单接口地址无效') from None
    local = base.scheme == 'http' and base.host in ('127.0.0.1', '::1', 'localhost')
    if (not base.host or (base.scheme != 'https' and not local) or base.userinfo
            or base.raw_path != b'/' or base.fragment):
        raise HTTPException(503, '订单接口需配置 HTTPS 根地址，本机联调可用回环地址')
    return base, key


def _admin(request):
    if not request.state.user['catalog_admin']:
        raise HTTPException(403, '仅商品库管理员可操作订单对接')


def _client():
    url, key = _settings()
    return httpx.AsyncClient(base_url=url, headers={'X-API-Key': key},
                             timeout=httpx.Timeout(15, connect=5),
                             follow_redirects=False, trust_env=False)


async def _orders(client, day, model):
    try:
        response = await client.get('/api/integration/orders',
                                    params={'startDate': day, 'endDate': day})
    except httpx.TimeoutException:
        raise HTTPException(504, '订单接口请求超时') from None
    except httpx.RequestError:
        raise HTTPException(502, '订单接口连接失败，请检查地址和证书') from None
    if response.status_code != 200:
        raise HTTPException(502, f'订单接口返回 HTTP {response.status_code}')
    try:
        result = model.model_validate_json(response.content, strict=True)
    except ValidationError:
        raise HTTPException(502, '订单接口返回格式不符合约定') from None
    if result.total != len(result.rows) or any(row.orderDate != day for row in result.rows):
        raise HTTPException(502, '订单明细数量或出单日期不符')
    return result


@router.get('/api/admin/order-integration/check')
async def check_orders(request: Request, order_date: date):
    _admin(request)
    _limit(request)
    day = order_date.isoformat()
    async with _client() as client:
        result = await _orders(client, day, OrderResult)
    return {
        'order_date': day,
        'total': result.total,
        'shops': len({row.shopName.strip() for row in result.rows if (row.shopName or '').strip()}),
        'rows_with_sku': sum(bool((row.walmartSku or '').strip()) for row in result.rows),
        'rows_with_purchase_url': sum(bool((row.purchaseUrl or '').strip()) for row in result.rows),
    }


def _catalog_links(db, identities):
    # Permanent SKU reservations outlive catalog records. A parent with variants
    # is not a substitute for a missing child.
    asins = sorted({asin for _, asin in identities.values()})
    if not asins:
        return {}
    marks = ','.join('?' for _ in asins)
    existing = {(r['source'], r['asin']) for r in db.execute(f"""
        SELECT p.source,v.asin FROM variants v JOIN listings l ON l.id=v.listing_id
            JOIN products p ON p.id=l.product_id WHERE v.asin IN ({marks})
        UNION ALL
        SELECT p.source,p.asin FROM products p JOIN listings l ON l.product_id=p.id
            WHERE p.asin IN ({marks}) AND NOT EXISTS
            (SELECT 1 FROM variants v WHERE v.listing_id=l.id)""", (*asins, *asins))}
    return {sku: product_url(asin, market) for sku, (market, asin) in identities.items()
            if (MARKETS[market]['source'], asin) in existing}


def _source_link(source, asin, data):
    for market, config in MARKETS.items():
        if source == config['source'] and re.fullmatch('[A-Z0-9]{10}', asin or ''):
            return product_url(asin, market)
    link = json.loads(data).get('source_url') or ''
    if link.startswith(('https://', 'http://')) and len(link) <= 12000:
        try:
            return safe_url(link)
        except ValueError:
            pass
    return None


def _imported_links(db, skus):
    """Match imported SKUs literally; conflicting results never pick an arbitrary store."""
    marks = ','.join('?' for _ in skus)
    if is_postgres(db):
        # Ingest includes every imported platform SKU in the small casefolded
        # search column. Only parse large JSON snapshots for possible matches.
        patterns = ['%' + sku.casefold().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
                    for sku in skus]
        platform = f"""CASE WHEN l.search_text LIKE ANY(?::text[])
                       THEN {stored_jsonb('l.data_json')}->>'platform_sku' END"""
        params = (*skus, patterns, *skus)
    else:
        platform = "json_extract(l.data_json,'$.platform_sku')"
        params = (*skus, *skus)
    candidates = defaultdict(set)
    for row in db.execute(f"""SELECT v.sku,p.source,v.asin,v.data_json FROM variants v
            JOIN listings l ON l.id=v.listing_id JOIN products p ON p.id=l.product_id
            WHERE v.sku IN ({marks})""", tuple(skus)):
        candidates[row['sku']].add(_source_link(row['source'], row['asin'], row['data_json']))
    for row in db.execute(f"""SELECT l.sku,p.source,p.asin,l.data_json FROM listings l
            JOIN products p ON p.id=l.product_id
            WHERE l.sku IN ({marks}) OR {platform} IN ({marks})""", params):
        for sku in (row['sku'], json.loads(row['data_json']).get('platform_sku')):
            if sku in skus:
                candidates[sku].add(_source_link(row['source'], row['asin'], row['data_json']))
    return {sku: next(iter(links)) for sku, links in candidates.items() if len(links) == 1 and None not in links}


def _sku_links(db, skus):
    # platform_sku is globally unique; store names and IDs are not shared across systems.
    markets = {seller_key(config['source']): market for market, config in MARKETS.items()}
    marks = ','.join('?' for _ in skus)
    identities, suppliers = {}, defaultdict(list)
    missing = set(skus)
    for row in db.execute(f"""SELECT platform_sku,source_key,identity_key
            FROM platform_skus WHERE platform_sku IN ({marks})""", tuple(skus)):
        sku = row['platform_sku']
        missing.remove(sku)
        kind, value = json.loads(row['identity_key'])
        source = row['source_key']
        if kind == 'asin' and source in markets and re.fullmatch('[A-Z0-9]{10}', value):
            identities[sku] = (markets[source], value)
        elif kind == 'sku':
            suppliers[source, value].append(sku)
    links = _catalog_links(db, identities)
    if suppliers:
        marks = ','.join('?' for _ in suppliers)
        matches = defaultdict(set)
        for row in db.execute(f"""SELECT l.sku,p.source,l.data_json FROM listings l
                JOIN products p ON p.id=l.product_id WHERE l.sku IN ({marks})""",
                tuple(value for _, value in suppliers)):
            for sku in suppliers.get((seller_key(row['source']), row['sku']), ()):
                matches[sku].add(_source_link(row['source'], '', row['data_json']))
        for sku, urls in matches.items():
            if len(urls) == 1 and None not in urls:
                links[sku] = next(iter(urls))
    if missing:
        links.update(_imported_links(db, missing))
    return links


def _match(catalog, rows):
    eligible = {row.id: row.walmartSku for row in rows
                if row.manualEditable and not (row.purchaseUrl or '').strip() and (row.walmartSku or '').strip()}
    keys = sorted(set(eligible.values()))
    links = {}
    if keys:
        with catalog.connect() as db:
            for start in range(0, len(keys), 400):
                links.update(_sku_links(db, keys[start:start + 400]))
    return {item_id: links[sku] for item_id, sku in eligible.items() if sku in links}


async def _candidates(client, catalog, day, selected=None, sku=None):
    orders = await _orders(client, day, PurchaseOrders)
    if len({row.id for row in orders.rows}) != orders.total:
        raise HTTPException(502, '订单接口返回重复明细')
    rows = [row for row in orders.rows if (selected is None or row.id in selected)
            and (sku is None or row.walmartSku == sku)]
    urls = await run_in_threadpool(_match, catalog, rows)
    return rows, urls


@router.get('/api/admin/order-integration/purchase-links')
async def preview_links(request: Request, order_date: date,
                        walmartSku: str | None = Query(None, min_length=1, max_length=200)):
    _admin(request)
    _limit(request)
    async with _client() as client:
        rows, urls = await _candidates(client, request.app.state.catalog, order_date.isoformat(), sku=walmartSku)
    return dict(order_date=order_date, total=len(rows), ready=len(urls), items=_preview(rows, urls))


def _preview(rows, urls):
    items = []
    for row in rows:
        if (row.purchaseUrl or '').strip():
            status = '已有采购链接'
        elif not row.manualEditable:
            status = '订单不可编辑'
        else:
            status = '待回填' if row.id in urls else '商品库暂无数据'
        items.append(dict(id=row.id, version=row.version, shop=row.shopName, marketplace=row.marketplace,
                          sku=row.walmartSku, status=status, url=urls.get(row.id)))
    return items


async def _write(client, items):
    # Even if the connection fails, earlier entries may already be committed.
    unknown = '写入结果未确认，请重新查询采购链接核对，勿直接重发'
    try:
        response = await client.patch('/api/integration/orders/purchases', json={'items': items},
                                      timeout=httpx.Timeout(60, connect=5))
        if response.status_code != 200:
            raise HTTPException(502, f'订单接口返回 HTTP {response.status_code}，{unknown}')
        receipt = WriteResult.model_validate_json(response.content, strict=True)
    except (httpx.RequestError, ValidationError):
        raise HTTPException(502, unknown) from None
    if (not receipt.requestId or receipt.total != len(items) or len(receipt.results) != len(items)
            or receipt.succeeded != sum(r.success for r in receipt.results)
            or receipt.failed != len(items) - receipt.succeeded):
        raise HTTPException(502, unknown)
    for index, result in enumerate(receipt.results):
        item = items[index]
        if (result.index != index or result.id != item['id']
                or (result.success and (result.status != 200 or result.version != item['version'] + 1))
                or (not result.success and not 400 <= result.status <= 599)):
            raise HTTPException(502, unknown)
    return receipt


def _configured():
    try:
        _settings()
    except HTTPException as exc:
        return exc.detail
    if os.getenv('ORDER_API_WRITE_ENABLED') != '1':
        return '未启用订单采购链接写入'
    return ''


def automatic():
    return os.getenv('ORDER_API_AUTO_SYNC', '1') == '1' and not _configured()


async def _run(catalog, token, day, selected=None):
    report = dict(total=0, existing=0, locked=0, missing=0, ready=0, succeeded=0, failed=0,
                  unknown=0, request_ids=[], message='')
    state = 'interrupted'
    snapshot = None
    result = dict(request_id=None, skipped=[], succeeded=0, failed=0, results=[])
    pending = []
    try:
        async with asyncio.timeout(sync.RUN_TIMEOUT), _client() as client:
            rows, urls = await _candidates(client, catalog, day, selected)
            report.update(total=len(rows), existing=sum(bool((r.purchaseUrl or '').strip()) for r in rows),
                          locked=sum(not r.manualEditable and not (r.purchaseUrl or '').strip() for r in rows))
            report['missing'] = len(rows) - report['existing'] - report['locked'] - len(urls)
            # Only send values resolved by the catalog, with the version just read from the order API.
            items = [dict(id=r.id, version=r.version, fields={'purchaseUrl': urls[r.id]})
                     for r in rows if r.id in urls and (selected is None or
                     (selected[r.id].version == r.version and selected[r.id].url == urls[r.id]))]
            report['ready'] = len(items)
            if selected is not None:
                sent = {item['id'] for item in items}
                result['skipped'] = [i for i in selected if i not in sent]
                report['skipped'] = len(result['skipped'])
            else:
                # Retain no customer data or URL, including signed links.
                snapshot = {'items': [{k: r[k] for k in ('id', 'shop', 'sku', 'status')}
                                      for r in _preview(rows, urls) if r['status'] != '已有采购链接']}
            by_id = {r['id']: r for r in snapshot['items']} if snapshot else {}
            for start in range(0, len(items), 100):
                if start:
                    await asyncio.sleep(1)
                pending = items[start:start + 100]
                receipt = await _write(client, pending)
                pending = []
                report['request_ids'].append(receipt.requestId)
                result['request_id'] = receipt.requestId
                for r in receipt.results:
                    report['succeeded' if r.success else 'failed'] += 1
                    if r.id in by_id:
                        by_id[r.id]['status'] = ('已回填' if r.success else
                            '版本冲突，已跳过' if r.status == 409 else
                            '结果待核对' if r.status >= 500 else f'写入失败（{r.status}）')
                    result['results'].append(dict(id=r.id, version=r.version, status=r.status,
                                                  success=r.success, needs_check=r.status >= 500))
            state = 'partial' if report['failed'] else 'complete'
            result.update(succeeded=report['succeeded'], failed=report['failed'])
            return result
    except Exception as exc:
        state = 'failed'
        report['message'] = (exc.detail if isinstance(exc, HTTPException) else
                             '同步超时' if isinstance(exc, TimeoutError) else '同步异常，请检查服务日志')
        log.warning('Order sync %s failed: %s', token, type(exc).__name__)
        if selected is not None:
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(502, '同步异常，请重新查询核对，不要直接重发') from None
    finally:
        if pending:
            report['unknown'] = len(pending)
            report['message'] = '写入结果待核对，请先查询订单，勿直接重发'
            for item in pending:
                if item['id'] in by_id:
                    by_id[item['id']]['status'] = '结果待核对'
        await background_call(sync.finish, catalog, token, state, report, snapshot)


@router.post('/api/admin/order-integration/purchase-links')
async def backfill_links(request: Request, order_date: date, data: Backfill):
    _admin(request)
    if os.getenv('ORDER_API_WRITE_ENABLED') != '1':
        raise HTTPException(403, '未启用订单采购链接写入')
    selected = {item.id: item for item in data.items}
    if len(selected) != len(data.items):
        raise HTTPException(422, '请勿重复选择同一订单明细')
    _limit(request)
    catalog = request.app.state.catalog
    day = order_date.isoformat()
    token = await background_call(sync.claim, catalog, day, 'selected', request.state.user['username'])
    return await _run(catalog, token, day, selected)


@router.get('/api/admin/order-integration/sync')
def sync_status(request: Request, order_date: date | None = None):
    _admin(request)
    today = sync.today()
    day = (order_date or today).isoformat()
    return dict(today=today, order_date=day, automatic=automatic(), disabled_reason=_configured(),
                **sync.history(request.app.state.catalog, day))


@router.post('/api/admin/order-integration/sync', status_code=202)
async def start_sync(request: Request, order_date: date, background_tasks: BackgroundTasks):
    _admin(request)
    if reason := _configured():
        raise HTTPException(403, reason)
    if order_date > sync.today():
        raise HTTPException(422, '不能同步未来的出单日期')
    catalog = request.app.state.catalog
    day = order_date.isoformat()
    token = await background_call(sync.claim, catalog, day, 'manual', request.state.user['username'])
    background_tasks.add_task(_run, catalog, token, day)
    return dict(id=token, order_date=day)


async def tick(catalog):
    if not automatic():
        return
    today = sync.today()
    for day in (today.isoformat(), (today - timedelta(days=1)).isoformat()):
        token = await background_call(sync.claim, catalog, day, 'auto')
        if token:
            await _run(catalog, token, day)


async def serve(app):
    while True:
        try:
            await tick(app.state.catalog)
        except Exception as exc:
            log.warning('Order sync scheduler: %s', type(exc).__name__)
        await asyncio.sleep(10)

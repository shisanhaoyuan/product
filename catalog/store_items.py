"""Manual management of offers returned by the bound US or Canadian Marketplace account."""
import json
import re
import time
from collections import OrderedDict
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import listing_quality, store_orders, store_page_cache, store_performance
from .credential_vault import decrypt, VaultError
from .database import write_lock
from .giga_presentation import number
from .walmart_accounts import now
from .walmart_client import WalmartError
from .walmart_publishing_client import ItemLookupNotFound
from .walmart_publishing import admin, assert_not_sending, binding, inventory_target, normalize_nodes


class BatchStockRow(BaseModel):
    """按已保存批次、绑定版本和平台 SKU 核对库存；目标数量由服务端读取。"""
    sku: str = Field(min_length=1, max_length=200)
    revision: int = Field(ge=1)
    partner: str = Field(min_length=1, max_length=300)
    binding_revision: int = Field(ge=1)
    request_id: UUID


class Change(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: UUID
    partner: str = Field(min_length=1, max_length=300)
    revision: int = Field(ge=1)
    sku: str = Field(min_length=1, max_length=200)
    kind: Literal['price', 'stock', 'retire']
    expected: str = Field(min_length=1, max_length=100)
    target: str = Field(min_length=1, max_length=100)
    node: str = Field(default='', max_length=100)
    confirm_sku: str = ''

    @model_validator(mode='after')
    def valid(self):
        if self.sku in ('.', '..') or any(ord(c) < 32 for c in self.sku):
            raise ValueError('无效 SKU')
        if self.kind == 'stock':
            if not self.node or not self.target.isascii() or not self.target.isdigit() or int(self.target) > 2147483647:
                raise ValueError('请选择仓库并填写非负整数库存')
        elif self.node:
            raise ValueError('此操作无需仓库')
        if self.kind == 'price':
            val = number(self.target)
            if val is None or not 0 < val <= 99999999 or val.as_tuple().exponent < -2:
                raise ValueError('售价须为有效金额，最多两位小数')
        if self.kind == 'retire' and (self.confirm_sku != self.sku or self.target != 'RETIRED'):
            raise ValueError('请确认永久下架的完整 SKU')
        return self


class PriceSetting(BaseModel):
    version: int | None = Field(default=None, ge=0)
    multiplier: Decimal = Field(gt=0, max_digits=8, decimal_places=4)
    partner: str = Field(min_length=1, max_length=200)


from . import sku_operations


def initialize(db):
    from .stock_patrol import initialize as initialize_stock
    initialize_stock(db)
    from .store_price_watch import platform_field
    db.execute("CREATE INDEX IF NOT EXISTS listing_sku ON listings(sku)")
    db.execute("CREATE INDEX IF NOT EXISTS variant_sku ON variants(sku)")
    db.execute(f"CREATE INDEX IF NOT EXISTS listing_platform_sku ON listings({platform_field(db, 'data_json')})")
    db.execute("""CREATE TABLE IF NOT EXISTS store_price_settings(
        user_id INTEGER NOT NULL, store_id INTEGER NOT NULL, partner TEXT NOT NULL,
        marketplace TEXT NOT NULL, multiplier TEXT NOT NULL,
        PRIMARY KEY(user_id,store_id,partner,marketplace))""")
    db.execute("""CREATE TABLE IF NOT EXISTS store_shared_prices(
        store_id INTEGER NOT NULL, partner TEXT NOT NULL, marketplace TEXT NOT NULL,
        multiplier TEXT NOT NULL, version BIGINT NOT NULL, actor BIGINT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(store_id,partner,marketplace))""")
    from . import store_raises
    store_raises.initialize(db)
    store_performance.initialize(db)
    store_page_cache.initialize(db)
    db.execute("""CREATE TABLE IF NOT EXISTS walmart_offer_changes(
        id TEXT PRIMARY KEY,store_id INTEGER NOT NULL REFERENCES listing_stores(id),
        partner TEXT NOT NULL,sku TEXT NOT NULL,kind TEXT NOT NULL,node TEXT NOT NULL,
        actor INTEGER NOT NULL,at TEXT NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL,
        target TEXT NOT NULL,message TEXT NOT NULL)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS pending_store_price
        ON walmart_offer_changes(store_id,partner,sku) WHERE status='pending' AND kind IN ('price','retire')""")
    db.execute('CREATE INDEX IF NOT EXISTS offer_changes_store ON walmart_offer_changes(store_id,partner,at)')
    sku_operations.initialize(db)


def image_url(value):
    if not isinstance(value, str):
        return ''
    if re.fullmatch(r'/api/products/images/assets/[a-f0-9]{64}', value):
        return value
    try:
        url = urlsplit(value)
        return value if url.scheme in ('http', 'https') and url.hostname and not url.username and not url.password else ''
    except ValueError:
        return ''


def primary_image(row):
    for key in ('mainImageUrl', 'mainImageURL', 'primaryImageUrl', 'thumbnailUrl', 'imageUrl'):
        if url := image_url(row.get(key)):
            return url
    images = row.get('images')
    if isinstance(images, list):
        for image in images:
            if url := image_url(image.get('url') if isinstance(image, dict) else image):
                return url
    return ''


def normalized_gtin(value):
    value = str(value or '').strip()
    return value.zfill(14) if re.fullmatch(r'(?:[0-9]{8}|[0-9]{12,14})', value) and int(value) else ''


def catalog_image(raw, item):
    """Identifier-only search, never use a title match or another variant's image.

    Official DEFAULT response: items[].images[].url; it may omit GTIN.
    https://developer.walmart.com/us-marketplace/reference/getsearchresult
    """
    rows = raw.get('items')
    if not isinstance(rows, list):
        return ''
    matches = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        identifiers = [row[k] for k in ('gtin', 'upc', 'ean') if row.get(k)]
        if identifiers:
            if any(normalized_gtin(v) != normalized_gtin(item['gtin']) for v in identifiers):
                continue
        elif item.get('item_id'):
            if str(row.get('itemId') or '') != item['item_id']:
                continue
        elif len(rows) != 1:
            continue
        matches.append(row)
    return primary_image(matches[0]) if len(matches) == 1 else ''


def attach_images(db, items, store_id, partner):
    """为平台返回的每一行补充商品图片及可核实的亚马逊子变体链接。"""
    from .amazon_markets import MARKETS, product_url
    from .blacklist import seller_key
    by_sku = {}
    for item in items:
        by_sku.setdefault(item['sku'], []).append(item)
    if not by_sku:
        return
    markets = {seller_key(config['source']): market for market, config in MARKETS.items()}
    identities = {}
    marks = ','.join('?' for _ in by_sku)
    # 平台 SKU 是店铺永久预留编号，来源站点取自预留记录，绝不用沃尔玛站点猜域名。
    for record in db.execute(f"""SELECT p.platform_sku,p.source_key,p.identity_key FROM platform_skus p
            LEFT JOIN walmart_listing_claims c ON c.store_id=p.store_id AND c.platform_sku=p.platform_sku
            LEFT JOIN walmart_listing_attempts a ON a.id=c.attempt_id
            WHERE p.store_id=? AND p.platform_sku IN ({marks}) AND (c.attempt_id IS NULL OR a.partner_id=?)""",
            (store_id, *by_sku, partner)):
        market = markets.get(record['source_key'])
        kind, asin = json.loads(record['identity_key'])
        if market and kind == 'asin' and re.fullmatch('[A-Z0-9]{10}', asin):
            identities[record['platform_sku']] = (market, asin)

    attach_submitted_details(db, by_sku, store_id, partner, markets, identities)
    attach_legacy_us_sources(db, by_sku, store_id, partner, identities)
    missing = {}
    for sku, (market, asin) in identities.items():
        for row in by_sku[sku]:
            # 筛选列表先匹配商品库，再加载图片；旧图片来源不能覆盖已核对的子 ASIN。
            row.setdefault('amazon_url', product_url(asin, market))
            if not row.get('image'):
                missing.setdefault((MARKETS[market]['source'], asin), []).append(row)
    attach_source_images(db, missing)


def attach_legacy_us_sources(db, by_sku, store_id, partner, identities):
    """从数字酋长的店铺商品和变体记录恢复旧编码；缺少该商品时只沿用已证实的品牌规则。"""
    from .database import is_postgres, stored_jsonb

    candidates = {}
    for sku in by_sku.keys() - identities.keys():
        match = re.fullmatch(r'(.+)-([A-Z0-9]{8})', sku)
        if match:
            candidates[sku] = (match[1], 'B0' + match[2])
    if not candidates:
        return
    store = db.execute("""SELECT s.name,s.marketplace_name FROM walmart_accounts a
        JOIN listing_stores s ON s.id=a.store_id
        WHERE a.store_id=? AND a.partner_id=? AND a.marketplace='US'""", (store_id, partner)).fetchone()
    if not store:
        return
    # 已有新系统的来源登记或历史提交时，以其归属为准，避免从旧编码推断出另一来源。
    marks = ','.join('?' for _ in candidates)
    for row in db.execute(f"""SELECT platform_sku FROM platform_skus WHERE store_id=? AND platform_sku IN ({marks})
        UNION SELECT platform_sku FROM walmart_listing_claims WHERE store_id=? AND platform_sku IN ({marks})""",
            (store_id, *candidates, store_id, *candidates)):
        candidates.pop(row['platform_sku'], None)
    if not candidates:
        return
    brands = sorted({brand for brand, _ in candidates.values()})
    marks = ','.join('?' for _ in brands)
    parent_sku = (stored_jsonb('l.data_json') + "->>'platform_sku'" if is_postgres(db)
                  else "json_extract(l.data_json,'$.platform_sku')")
    # 先在导入记录中精确匹配平台 SKU。父商品和子变体各自使用其 ASIN，冲突时留空。
    scope = f"""l.store IN (?,?) AND l.namespace='digitemperor' AND p.source='Amazon'
                AND l.brand IN ({marks})"""
    store_names = (store['name'], store['marketplace_name'])
    params = (*store_names, *brands)
    records = db.execute(f"""SELECT l.brand,{parent_sku} AS sku,p.asin
        FROM listings l JOIN products p ON p.id=l.product_id WHERE {scope}
        UNION ALL SELECT l.brand,v.sku,v.asin FROM variants v JOIN listings l ON v.listing_id=l.id
        JOIN products p ON p.id=l.product_id WHERE {scope}""", (*params, *params))
    exact = {}
    verified_brands = set()
    for row in records:
        brand, sku, asin = row['brand'], row['sku'], row['asin']
        if sku in candidates:
            exact.setdefault(sku, set()).add(asin)
        if re.fullmatch(r'B0[A-Z0-9]{8}', asin or '') and sku == f'{brand}-{asin[2:]}':
            verified_brands.add(brand)
    for sku, (brand, decoded) in candidates.items():
        if sku in exact:
            if len(exact[sku]) == 1:
                asin = next(iter(exact[sku]))
                if re.fullmatch(r'[A-Z0-9]{10}', asin or ''):
                    identities[sku] = ('US', asin)
        elif brand in verified_brands:
            identities[sku] = ('US', decoded)
        elif brand == 'Growlume' and 'MYZ-L-21' in store_names:
            # 该美店的旧导出已证实此编码。即使部署未导入旧档，也要求订单商品名与品牌相符。
            if any((row.get('name') or '').startswith(brand + ' ') for row in by_sku[sku]):
                identities[sku] = ('US', decoded)


def attach_submitted_details(db, by_sku, store_id, partner, markets, identities):
    """按该账号的有效提交记录匹配来源子项及商品图，每份批次快照只解析一次。"""
    from .blacklist import seller_key
    marks = ','.join('?' for _ in by_sku)
    claims = {}
    for row in db.execute(f"""SELECT c.platform_sku,c.attempt_id FROM walmart_listing_claims c
                JOIN walmart_listing_attempts a ON a.id=c.attempt_id AND a.store_id=c.store_id
                WHERE c.store_id=? AND a.partner_id=? AND c.platform_sku IN ({marks})""", (store_id, partner, *by_sku)):
        claims.setdefault(row['attempt_id'], set()).add(row['platform_sku'])
    if not claims:
        return
    attempts = ','.join('?' for _ in claims)
    records = db.execute(f"""SELECT a.id,a.rows_json,a.results_json,d.basis_json FROM walmart_listing_attempts a
            LEFT JOIN live_listing_documents d ON d.batch_id=a.batch_id WHERE a.id IN ({attempts})""", tuple(claims))
    for record in records:
        submitted = {r['platform_sku']: r for r in json.loads(record['rows_json']) if r['platform_sku'] in claims[record['id']]}
        results = json.loads(record['results_json'] or '{}')
        basis = json.loads(record['basis_json'] or '{}')
        variants = {(p['listing_id'], v['platform_sku'], v['sku']): (p, v)
                    for p in basis.get('items', []) for v in p['variants'] if v.get('platform_sku') in submitted}
        for sku, row in submitted.items():
            source, variant = variants.get((row['listing_id'], sku, row['source_sku']), ({}, {}))
            market = markets.get(seller_key(source.get('source')))
            asin = variant.get('asin') or ''
            submitted_image = image_url((row.get('visible') or {}).get('mainImageUrl'))
            images = (variant.get('content') or {}).get('images') or []
            source_image = next((url for url in map(image_url, images) if url), '')
            if market and re.fullmatch('[A-Z0-9]{10}', asin):
                identities[sku] = (market, asin)
            for item in by_sku[sku]:
                # Only the current claim from this store and partner can supply a missing Walmart ID.
                if not item.get('item_id') and not item.get('item_page'):
                    item['item_id'] = str((results.get(sku) or {}).get('item_id') or '')
                if not item.get('image') and (submitted_image or source_image):
                    item.update(image=submitted_image or source_image, image_source='submitted' if submitted_image else 'source')

def attach_source_images(db, missing):
    """平台与提交快照都缺图时，按同一来源站和子 ASIN 批量读取变体图库。"""
    if not missing:
        return
    asins = sorted({asin for _, asin in missing})
    marks = ','.join('?' for _ in asins)
    for variant in db.execute(f"""SELECT p.source,v.asin,v.data_json FROM variants v
            JOIN listings l ON l.id=v.listing_id JOIN products p ON p.id=l.product_id
            WHERE v.asin IN ({marks}) ORDER BY l.observed_at DESC,l.id""", asins):
        rows = missing.get((variant['source'], variant['asin']))
        if rows:
            urls = json.loads(variant['data_json']).get('images') or []
            image = next((url for url in map(image_url, urls) if url), '')
            if image:
                for row in rows:
                    if not row.get('image'):
                        row.update(image=image, image_source='source')
                del missing[(variant['source'], variant['asin'])]


def attach_walmart_links(items, market):
    """只为当前一页生成站点匹配的链接；GTIN 搜索不是商品详情。"""
    host, prefix = ('walmart.ca', '/en/ip/') if market == 'CA' else ('walmart.com', '/ip/')
    base = 'https://www.' + host
    for item in items:
        item_id = str(item.get('item_id') or '').strip()
        page = urlsplit(item.get('item_page') or '')
        if page.netloc in {host, 'www.' + host} and (
                not item_id or page.path.rstrip('/').split('/')[-1] == item_id):
            item['walmart_url'] = base + page.path
        elif re.fullmatch(r'[1-9][0-9]{0,19}', item_id):
            item['walmart_url'] = base + prefix + item_id
        elif normalized_gtin(item.get('gtin')):
            item['walmart_search'] = base + ('/en' if market == 'CA' else '') + '/search?q=' + str(item['gtin']).strip()


def walmart_page(row):
    """保留平台返回的商品路径，不将跟踪参数或任意外部网址传给前端。"""
    for key in ('itemPageUrl', 'itemPageURL', 'productPageUrl', 'productUrl', 'itemUrl'):
        value = row.get(key)
        if not isinstance(value, str):
            continue
        try:
            url = urlsplit(value.strip())
        except ValueError:
            continue
        if (url.scheme == 'https' and url.netloc in {'www.walmart.com', 'walmart.com', 'www.walmart.ca', 'walmart.ca'}
                and re.fullmatch(r'/(?:en/|fr/)?ip/(?:[^/\\]+/)?[a-zA-Z0-9]+/?', url.path)):
            return f'https://{url.netloc}{url.path}'
    return ''


# 将平台单商品记录整理为页面所需的价格、状态和身份。
def item_info(row):
    if not isinstance(row, dict) or not isinstance(row.get('sku'), str) or not row['sku']:
        raise WalmartError('沃尔玛返回的商品缺少 SKU')
    price = row.get('price') or {}
    value = number(price.get('amount')) if isinstance(price, dict) else None
    image = primary_image(row)
    return dict(image=image, image_source='walmart' if image else '', sku=row['sku'], name=row.get('productName') or '', gtin=row.get('gtin') or '',
                item_id=str(row.get('itemId') or row.get('itemid') or ''),
                item_page=walmart_page(row),
                lifecycle=row.get('lifecycleStatus') or '', published=row.get('publishedStatus') or '',
                price=str(value) if value is not None else None,
                currency=price.get('currency') if isinstance(price, dict) else '')


def item_rows(raw):
    rows = raw.get('ItemResponse', raw.get('responseRecord'))
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise WalmartError('沃尔玛商品列表响应异常')
    return rows


def exact_item(remote, sku, *, allow_empty=False):
    rows = item_rows(remote.item(sku))
    if allow_empty and not rows:
        return None
    item = item_info(rows[0]) if len(rows) == 1 else None
    if not item or item['sku'] != sku:
        raise WalmartError('沃尔玛商品详情与查询的 SKU 不匹配，请核对店铺和 SKU')
    return item


def lookup_sku(remote, sku):
    """列表可能暂时缺失 SKU。只在当前店铺交叉查询，绝不回退到本地草稿执行操作。"""
    try:
        rows = item_rows(remote.items('*', sku))
    except ItemLookupNotFound:
        rows = []
    matches = [item for item in map(item_info, rows) if item['sku'] == sku]
    if len(matches) > 1:
        raise WalmartError('沃尔玛返回了重复的店铺 SKU')
    if matches:
        return matches
    try:
        item = exact_item(remote, sku, allow_empty=True)
    except ItemLookupNotFound:
        return []
    return [item] if item else []


def stock_value(remote, sku, node):
    raw = remote.inventory(sku, node)
    quantity = raw.get('quantity') or {}
    value = quantity.get('amount') if isinstance(quantity, dict) else None
    if (raw.get('sku') != sku or raw.get('shipNode', node) != node or type(value) is not int
            or value < 0 or quantity.get('unit') != 'EACH'):
        raise WalmartError('该发货仓的库存未能核实，请刷新后重试')
    return str(value)


def observed(remote, item, kind, node):
    if kind == 'stock':
        return stock_value(remote, item['sku'], node)
    if kind == 'retire':
        return item['lifecycle']
    currency = 'CAD' if remote.marketplace == 'CA' else 'USD'
    if item['currency'] != currency or item['price'] is None:
        raise WalmartError(f'沃尔玛未返回可核对的 {currency} 售价')
    return item['price']


def equivalent(kind, a, b):
    if kind == 'retire':
        return a == b
    return number(a) is not None and number(a) == number(b)


def check_node(remote, node):
    if not any(n['id'] == node for n in normalize_nodes(remote.nodes())):
        raise HTTPException(409, '目标发货仓不属于当前店铺或已停用')


def patch_prices(db, sid, partner, revision, prices, *, live=None):
    if not prices:
        return
    from .store_price_watch import values_sql
    rows = db.execute(f"""SELECT i.metric,i.sku,i.item_json FROM walmart_store_rank_items i
        JOIN walmart_store_rankings r ON i.store_id=r.store_id AND i.metric=r.metric
        WHERE i.store_id=? AND r.partner=? AND r.revision=? AND i.sku IN ({values_sql(db)})""",
        (sid, partner, revision, json.dumps(list(prices))))
    updates = []
    for row in rows:
        item = json.loads(row['item_json'])
        item['price'] = prices[row['sku']]
        if live is not None:
            # A skipped raise may have found a new delivery fee or a missing template.
            fresh = live[row['sku']]
            for field in ('shipping_rates', 'shipping_postal', 'shipping_error'):
                item.pop(field, None)
                if field in fresh:
                    item[field] = fresh[field]
        updates.append((json.dumps(item, ensure_ascii=False), sid, row['metric'], row['sku'], row['item_json']))
    db.executemany("""UPDATE walmart_store_rank_items SET item_json=?
        WHERE store_id=? AND metric=? AND sku=? AND item_json=?""", updates)
    db.execute("DELETE FROM walmart_page_refresh WHERE store_id=? AND kind='items'", (sid,))
    db.execute("DELETE FROM walmart_store_pages WHERE store_id=? AND kind='items'", (sid,))


def finish(db, key, status, message):
    sku_operations.release(db, key)
    if not db.execute("UPDATE walmart_offer_changes SET status=?,message=? WHERE id=? AND status='pending'",
                      (status, message, key)).rowcount:
        return dict(db.execute("SELECT status,message FROM walmart_offer_changes WHERE id=?", (key,)).fetchone())
    if status == 'verified':
        row = db.execute('SELECT * FROM walmart_offer_changes WHERE id=?', (key,)).fetchone()
        if row['kind'] == 'price':
            patch_prices(db, row['store_id'], row['partner'], json.loads(row['payload'])['revision'],
                         {row['sku']: row['target']})
            return dict(status=status, message=message)
    if status in ('verified', 'pending'):
        db.execute("DELETE FROM walmart_page_refresh WHERE kind='items' AND store_id=(SELECT store_id FROM walmart_offer_changes WHERE id=?)", (key,))
        db.execute("DELETE FROM walmart_store_pages WHERE kind='items' AND store_id=(SELECT store_id FROM walmart_offer_changes WHERE id=?)", (key,))
    return dict(status=status, message=message)


def store_item_routes(catalog):
    router = APIRouter(prefix='/api/store-items')
    image_cache = OrderedDict()
    image_lock = Lock()

    @contextmanager
    def session(request, sid, *, bound=None):
        if bound is None:
            with catalog.connect() as db:
                _, bound = binding(db, sid)
        try:
            with request.app.state.walmart_publisher.session(
                    decrypt(sid, bound['encrypted_credentials'], bound['marketplace']), bound['partner_id'],
                    marketplace=bound['marketplace']) as remote:
                yield remote, bound
        except (WalmartError, VaultError) as exc:
            raise HTTPException(502, str(exc)) from None

    @router.get('')
    def stores():
        with catalog.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT s.id,s.name,a.partner_id,a.marketplace FROM listing_stores s JOIN walmart_accounts a ON a.store_id=s.id "
                "WHERE s.active=1 AND a.status='verified' AND a.marketplace IN ('US','CA') AND a.encrypted_credentials<>'' ORDER BY s.name")]

    from .stock_patrol import routes as stock_routes
    router.include_router(stock_routes(catalog, session, stores))

    @router.get('/price-settings')
    def settings(request: Request):
        from .store_price_watch import store_setting
        items = stores()
        with catalog.connect() as db:
            for item in items:
                item.update(store_setting(db, item['id'], item['partner_id'], item['marketplace']))
        return items

    @router.post('/{sid}/price-settings')
    def save_setting(sid: int, request: Request, data: PriceSetting):
        from .store_price_watch import operator_id, store_setting
        with catalog.connect() as db:
            _, bound = binding(db, sid, data.partner, include_spec=False)
            key = sid, data.partner, bound['marketplace']
            previous = store_setting(db, *key)
            version = data.version if data.version is not None else previous['version']
            error = '其他运营已调整本店倍率，请刷新后再保存'
            if previous['version'] != version:
                raise HTTPException(409, error)
            result = db.execute("""INSERT INTO store_shared_prices VALUES(?,?,?,?,1,?,?)
                ON CONFLICT(store_id,partner,marketplace) DO UPDATE SET multiplier=excluded.multiplier,
                actor=excluded.actor,updated_at=excluded.updated_at,version=store_shared_prices.version+1
                WHERE store_shared_prices.version=?""", (*key,str(data.multiplier),operator_id(request),now(),version))
            if not result.rowcount:
                raise HTTPException(409, error)
            return store_setting(db, *key)

    @router.get('/{sid}')
    def fetch(sid: int, request: Request, cursor: str = Query('*', min_length=1, max_length=8192),
              sku: str = Query('', max_length=200), refresh: bool = False,
              page_key: str = Query('', max_length=64)):
        sku = sku.strip()
        if sku in ('.', '..') or any(ord(c) < 32 for c in sku):
            raise HTTPException(422, '无效 SKU')

        def read(bound):
            with session(request, sid, bound=bound) as (remote, _):
                return fetch_page(bound, remote)

        def fetch_page(bound, remote):
            if sku:
                items = lookup_sku(remote, sku)
                raw = {'totalItems': len(items)}
            else:
                raw = remote.items(cursor)
                items = [item_info(row) for row in item_rows(raw)]
                if len({i['sku'] for i in items}) != len(items) or not isinstance(raw.get('nextCursor') or '', str):
                    raise WalmartError('沃尔玛分页或 SKU 响应异常')
            from .store_shipping import attach_shipping
            attach_shipping(remote, items)
            page = dict(items=items, next_page_key=uuid4().hex, cursor=raw.get('nextCursor') or '', total=raw.get('totalItems'),
                        partner=bound['partner_id'], revision=bound['revision'],
                        marketplace=bound['marketplace'], currency='CAD' if bound['marketplace']=='CA' else 'USD')
            return page

        def enrich(db, page, bound):
            items = page['items']
            attach_images(db, items, sid, bound['partner_id'])
            if sku and not items:
                claim = db.execute('''SELECT a.results_json FROM walmart_listing_claims c
                    JOIN walmart_listing_attempts a ON a.id=c.attempt_id AND a.store_id=c.store_id
                    WHERE c.store_id=? AND c.platform_sku=? AND a.partner_id=?''',
                    (sid, sku, bound['partner_id'])).fetchone()
                unpublished = claim and json.loads(claim[0]).get(sku, {}).get('status') == 'unpublished'
                hint = ('本店最近一次提交记录为「未发布」，请到审核进度刷新状态。' if unpublished else
                        '请核对店铺和 SKU；如已提交，请到审核进度查看是否已发布。')
                page['lookup_message'] = f'沃尔玛商品列表和详情均未返回 {sku}（店铺 ID {sid}）。{hint}'
            return page

        if sku:
            result = store_page_cache.cached_page(catalog, sid, 'items', ['exact', sku], refresh, read, cache_empty=False, enrich=enrich)
        # 美站滚动游标有时保持相同；每个已读页另发本地键，避免后一页误命中前页。
        elif cursor != '*' and not page_key:
            with session(request, sid) as (remote, bound):
                result = fetch_page(bound, remote)
            with catalog.connect() as db:
                _, live = binding(db, sid, bound['partner_id'], include_spec=False)
                if live['revision'] != bound['revision']:
                    raise HTTPException(409, '店铺绑定已变化，请刷新')
                enrich(db, result, bound)
        else:
            result = store_page_cache.cached_page(catalog, sid, 'items', [sku, cursor, page_key], refresh, read, enrich=enrich)
        # 用户倍率、商品库权限与最新采购信息不能写入共享的沃尔玛页面缓存。
        from .store_price_watch import compare
        from .database import read_snapshot
        with catalog.connect() as db:
            read_snapshot(db)
            result['multiplier'] = compare(db, request, sid, result['partner'], result['marketplace'], result['items'])
        attach_walmart_links(result['items'], result['marketplace'])
        return result

    @router.get('/{sid}/quality')
    def quality(sid: int, request: Request, sku: str = Query('', max_length=200),
                product_type: str = Query('', max_length=200), max_score: int = Query(100, ge=0, le=100),
                cursor: str = Query('', max_length=8192), refresh: bool = False,
                scope: Literal['full', 'summary', 'items'] = 'full'):
        sku, product_type = sku.strip(), product_type.strip()

        def read(bound):
            market = bound['marketplace']
            try:
                credentials = decrypt(sid, bound['encrypted_credentials'], market)
                auth = credentials['client_id'], credentials['client_secret']
                with request.app.state.walmart_publisher.session(
                        credentials, bound['partner_id'], marketplace=market) as remote:
                    if scope == 'summary':
                        return {'summary': listing_quality.summary(remote, auth)}
                    page = listing_quality.query(remote, auth, sku, product_type, max_score, cursor)
                    if scope == 'full' and not cursor:
                        try:
                            page['summary'] = listing_quality.summary(remote, auth)
                        except WalmartError as exc:
                            page['summary_error'] = str(exc)
                    return page
            except (WalmartError, VaultError) as exc:
                raise HTTPException(502, str(exc)) from None

        key = [scope] if scope == 'summary' else [scope, sku, product_type, max_score, cursor]
        return store_page_cache.cached_page(catalog, sid, 'listing-quality', key, refresh, read)

    @router.get('/{sid}/orders')
    def orders(sid: int, request: Request, channel: Literal['SellerFulfilled', 'WFSFulfilled', '3PLFulfilled'],
               days: int = Query(7, ge=1, le=30), sku: str = Query('', max_length=200),
               as_of: datetime | None = None, cursor: str = Query('', max_length=8192), refresh: bool = False):
        """读取当前绑定店铺的订单，不在数据库中保存买家资料；翻页沿用首次查询的截止时间。"""
        if as_of and as_of.tzinfo is None:
            raise HTTPException(422, '订单查询时间须包含时区')
        end = as_of.astimezone(timezone.utc) if as_of else datetime.now(timezone.utc)
        def read(bound):
            with session(request, sid, bound=bound) as (remote, _):
                if remote.marketplace == 'CA' and channel == '3PLFulfilled':
                    raise HTTPException(422, '加拿大站仅支持自发货和 WFS 订单')
                page = store_orders.order_page(remote, bound, channel, days, end, sku.strip(), cursor)
                return page

        def enrich(db, page, bound):
            attach_images(db, [line for order in page['items'] for line in order['lines']], sid, bound['partner_id'])

        return store_page_cache.cached_page(catalog, sid, 'orders',
            [channel, days, sku.strip(), end.isoformat() if as_of else '', cursor], refresh, read, enrich=enrich)

    @router.get('/{sid}/ranking')
    def ranking(sid: int, request: Request, background: BackgroundTasks,
                metric: Literal['sales', 'returns', 'refunds', 'catalog'], direction: Literal['desc', 'asc'] = 'desc',
                page: int = Query(1, ge=1, le=10_000_000), sku: str = Query('', max_length=200),
                refresh: bool = False, retry_failed: bool = False, warm: bool = False,
                advice: Literal['', 'up', 'down', 'same', 'unknown', 'unmatched'] = '',
                stock: Literal['', 'lost', 'restored', 'same', 'unknown'] = ''):
        """读取指定店铺的近 30 天 SKU 排行；首次查询或手动刷新时后台更新。"""
        return store_performance.ranking(catalog, session, request, background, sid, metric,
                                         direction, page, sku, refresh, retry_failed, advice, stock, warm)

    from .store_raises import register
    register(router, catalog)

    @router.get('/{sid}/nodes')
    def nodes(sid: int, request: Request):
        with session(request, sid) as (remote, _):
            return normalize_nodes(remote.nodes())

    @router.get('/{sid}/image')
    def fetch_image(sid: int, request: Request, sku: str = Query(min_length=1, max_length=200),
                    partner: str = Query(min_length=1, max_length=300), revision: int = Query(ge=1)):
        if sku in ('.', '..') or any(ord(c) < 32 for c in sku):
            raise HTTPException(422, '无效 SKU')
        with catalog.connect() as db:
            _, bound = binding(db, sid, partner)
        if bound['revision'] != revision:
            raise HTTPException(409, '店铺绑定已变化，请刷新商品列表')
        key = (sid, partner, revision, sku)
        with image_lock:
            cached = image_cache.get(key)
            if cached and cached[0] > monotonic():
                image_cache.move_to_end(key)
                return cached[1]
        result = dict(sku=sku, image='', image_source='', image_status='missing')
        try:
            with session(request, sid) as (remote, current):
                if current['partner_id'] != partner or current['revision'] != revision:
                    raise HTTPException(409, '店铺绑定已变化，请刷新商品列表')
                # Establish ownership and GTIN from this account, never trust a browser-supplied GTIN.
                item = exact_item(remote, sku)
                with catalog.connect() as db:
                    attach_images(db, [item], sid, partner)
                gtin = normalized_gtin(item['gtin'])
                if not item['image'] and gtin and current['marketplace'] == 'US':
                    item['image'] = catalog_image(remote.catalog_search(gtin), item)
                    item['image_source'] = 'walmart' if item['image'] else ''
                result.update(image=item['image'], image_source=item['image_source'],
                              image_status='ready' if item['image'] else 'missing')
        except HTTPException as exc:
            if exc.status_code != 502:
                raise
            result['image_status'] = 'unavailable'
        with catalog.connect() as db:
            _, current = binding(db, sid, partner)
            if current['revision'] != revision:
                raise HTTPException(409, '店铺绑定已变化，请刷新商品列表')
        with image_lock:
            image_cache[key] = (monotonic() + (1800 if result['image'] else 60), result)
            image_cache.move_to_end(key)
            while len(image_cache) > 1000:
                image_cache.popitem(last=False)
        return result

    @router.get('/{sid}/stock')
    def stock(sid: int, request: Request, sku: str = Query(min_length=1,max_length=200),
              node: str = Query(min_length=1,max_length=100)):
        with session(request, sid) as (remote, _):
            check_node(remote, node)
            return dict(quantity=stock_value(remote, sku, node))

    @router.get('/{sid}/history')
    def history(sid: int, page: int = Query(1,ge=1), pending_only: bool = False):
        with catalog.connect() as db:
            _, bound = binding(db, sid, include_spec=False)
            predicate = " AND status='pending'" if pending_only else ''
            return [dict(row) for row in db.execute(f"""SELECT id,sku,kind,node,at,status,target,message
                FROM walmart_offer_changes WHERE store_id=? AND partner=?{predicate}
                ORDER BY at DESC,id LIMIT 50 OFFSET ?""", (sid,bound['partner_id'],(page-1)*50))]

    @router.post('/{sid}/changes/{key}/check')
    def recheck(sid: int, key: UUID, request: Request):
        with session(request, sid) as (remote, bound):
            with catalog.connect() as db:
                op = db.execute('SELECT state,started FROM walmart_sku_operations WHERE operation_id=?',(str(key),)).fetchone()
                row = db.execute('SELECT * FROM walmart_offer_changes WHERE id=? AND store_id=? AND partner=?',
                                 (str(key),sid,bound['partner_id'])).fetchone()
                if not row:
                    raise HTTPException(404, '操作记录不存在')
                if op and op['started'] > time.time() - 180:
                    return dict(status=row['status'], message=row['message'])
                if op and op['state']=='preparing' and db.execute(
                        "DELETE FROM walmart_sku_operations WHERE operation_id=? AND state='preparing'",(str(key),)).rowcount:
                    return finish(db,str(key),'failed','操作在发送前中断，可重新操作')
                if row['status'] != 'pending' or db.execute("""SELECT 1 FROM store_raise_rows r
                    JOIN store_raise_jobs j ON j.id=r.job WHERE r.change_id=? AND j.state<>'done'
                    AND r.part>=j.part""", (str(key),)).fetchone():
                    return dict(status=row['status'], message=row['message'])
            value = observed(remote, exact_item(remote, row['sku']), row['kind'], row['node'])
            with catalog.connect() as db:
                _, current = binding(db, sid, bound['partner_id'], include_spec=False)
                if current['revision'] != bound['revision']:
                    raise HTTPException(409, '店铺绑定已变化，请刷新后核对')
                if equivalent(row['kind'], value, row['target']):
                    return finish(db, str(key), 'verified', '沃尔玛回读已确认')
            return dict(status=row['status'], message=row['message'])

    @router.post('/{sid}/changes')
    def change(sid: int, data: Change, request: Request):
        with session(request, sid) as (remote, bound):
            return execute_change(sid, data, request, remote, bound)

    def execute_change(sid, data, request, remote, bound, *, before_write=None, lookup=exact_item):
        """共用单 SKU 写入、并发保护、未知回执处理及库存回读。"""
        key, payload = str(data.request_id), data.model_dump_json()
        actor = getattr(request.state, 'user', {}).get('id', 0)
        if data.partner != bound['partner_id'] or data.revision != bound['revision']:
            raise HTTPException(409, '店铺绑定有变化，请重新加载商品')
        with catalog.connect() as db:
            write_lock(db, 'offer-request:' + key)
            sku_operations.lock_skus(db, sid, [data.sku])
            prior = db.execute('SELECT * FROM walmart_offer_changes WHERE id=?', (key,)).fetchone()
            if prior:
                if prior['store_id'] != sid or prior['payload'] != payload:
                    raise HTTPException(409, '操作编号已用于其他请求')
                return dict(status=prior['status'], message=prior['message'])
            _, current = binding(db, sid, data.partner, include_spec=False)
            if current['revision'] != data.revision:
                raise HTTPException(409, '绑定发生变化，请刷新页面')
            assert_not_sending(db, sid, skus=[data.sku])
            automatic = db.execute("SELECT 1 FROM giga_patrol_actions WHERE store_id=? AND platform_sku=? "
                                   "AND status IN ('pending','sending','queued')", (sid, data.sku)).fetchone()
            if automatic:
                raise HTTPException(409, '巡查更新正在执行或待确认，请先核对巡查明细')
            # Record intent before sending so a disconnected browser cannot replay the write.
            pending = db.execute("""SELECT 1 FROM walmart_offer_changes WHERE store_id=? AND partner=?
                AND sku=? AND status='pending'""", (sid, data.partner, data.sku)).fetchone()
            if pending:
                raise HTTPException(409, '已有待确认的修改，请先在操作记录中核对')
            inserted = db.execute('INSERT INTO walmart_offer_changes VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                       (key, sid, data.partner, data.sku, data.kind, data.node, actor, now(), payload,
                        'pending', data.target, '等待沃尔玛结果，请回读核对'))
            if not inserted.rowcount:
                raise HTTPException(409,'该商品已有操作正在提交')
            sku_operations.reserve(db, key, sid, data.sku, data.revision)
        sent = False
        try:
            remote.require_scope({'price':'price','stock':'inventory','retire':'item'}[data.kind])
            if data.kind == 'stock':
                check_node(remote, data.node)
            item = lookup(remote, data.sku)
            current_value = observed(remote, item, data.kind, data.node)
            with catalog.connect() as db:
                sku_operations.lock_skus(db, sid, [data.sku])
                _, current = binding(db, sid, data.partner, include_spec=False)
                if current['revision'] != data.revision:
                    raise HTTPException(409, '绑定发生变化，请刷新页面')
                if before_write:
                    before_write(db)
                if equivalent(data.kind, current_value, data.target):
                    return finish(db, key, 'verified', '沃尔玛当前值已达到目标')
                if item['lifecycle'] == 'RETIRED' or not equivalent(data.kind, current_value, data.expected):
                    raise HTTPException(409, '商品状态或原值已变化，请刷新后重新确认')
                sku_operations.sending(db, key)
            sent = True
            if data.kind == 'price':
                remote.set_price(data.sku, Decimal(data.target))
            elif data.kind == 'stock':
                remote.set_inventory(data.sku, int(data.target), data.node)
            else:
                ack = remote.retire(data.sku)
                if ack.get('sku') != data.sku:
                    raise WalmartError('下架回执 SKU 不匹配')
            value = observed(remote, lookup(remote, data.sku), data.kind, data.node)
            with catalog.connect() as db:
                if equivalent(data.kind, value, data.target):
                    return finish(db, key, 'verified', '沃尔玛回读已确认')
                return finish(db, key, 'pending', '已提交，沃尔玛尚未显示目标值')
        except Exception as exc:
            message = (str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
                       if isinstance(exc, WalmartError) else '操作异常，请刷新并核对沃尔玛结果')
            with catalog.connect() as db:
                if sent:
                    return finish(db, key, 'pending', '请求已发送，结果待核对。' + message)
                finish(db, key, 'failed', message)
            if isinstance(exc, (HTTPException, WalmartError)):
                raise
            raise HTTPException(502, message) from None
    @router.post('/{sid}/batch-stock/{bid}')
    def sync_batch_sku(sid: int, bid: str, data: BatchStockRow, request: Request):
        """显式整批调库存：逐行匹配沃尔玛当前店铺商品，历史 Feed 和核验状态不参与筛选。"""
        admin(request)

        def membership(db):
            record=db.execute("""SELECT b.status,b.settings_json,d.revision,d.rows_json FROM prelisting_batches b
                JOIN live_listing_documents d ON d.batch_id=b.id WHERE b.id=?""",(bid,)).fetchone()
            if not record or record['status']=='cancelled' or record['revision']!=data.revision:
                raise HTTPException(409,'批次已取消、资料已变化或不存在，请刷新批次')
            if json.loads(record['settings_json'])['store_id']!=sid:
                raise HTTPException(409,'批次与目标店铺不一致')
            rows=[row for row in json.loads(record['rows_json']) if row['platform_sku']==data.sku]
            if len(rows)!=1:
                raise HTTPException(409,'批次中没有唯一匹配的平台 SKU')
            claim=db.execute("""SELECT c.batch_id,a.partner_id FROM walmart_listing_claims c
                JOIN walmart_listing_attempts a ON a.id=c.attempt_id
                WHERE c.store_id=? AND c.platform_sku=?""",(sid,data.sku)).fetchone()
            if claim and (claim['batch_id']!=bid or claim['partner_id']!=data.partner):
                raise HTTPException(409,'SKU 已归属其他批次或店铺绑定')
            return rows[0]

        def live_offer(remote, sku):
            raw=remote.items('*',sku)
            rows=raw.get('ItemResponse')
            if not isinstance(rows,list):
                raise WalmartError('沃尔玛商品列表响应异常')
            matches=[item_info(row) for row in rows if isinstance(row,dict) and row.get('sku')==sku]
            if len(matches)>1:
                raise WalmartError('沃尔玛返回重复 SKU')
            return matches[0] if matches else None

        def writable_offer(remote, sku):
            item=live_offer(remote,sku)
            if not item or item['lifecycle'].upper()=='RETIRED':
                raise WalmartError('沃尔玛商品已移除或下架')
            return item

        with session(request,sid) as (remote,bound):
            if bound['partner_id']!=data.partner or bound['revision']!=data.binding_revision:
                raise HTTPException(409,'店铺绑定已变化，请刷新批次')
            with catalog.connect() as db:
                row=membership(db)
            item=live_offer(remote,data.sku)
            if not item or item['lifecycle'].upper()=='RETIRED':
                return dict(status='skipped',message='沃尔玛当前店铺未返回该 SKU' if not item else '沃尔玛商品已下架')
            target=inventory_target(catalog,row)
            node=row['fulfillment_center_id']
            if not node:
                raise HTTPException(409,'该 SKU 未设置库存节点')
            expected=stock_value(remote,data.sku,node)
            if str(target)==expected:
                return dict(status='unchanged',message=f'平台库存与目标一致：{target}')
            change=Change(request_id=data.request_id,partner=data.partner,revision=data.binding_revision,sku=data.sku,
                          kind='stock',node=node,target=str(target),expected=expected)

            def guard(db):
                """写入前复核归属与并行任务，避免使用已失效的目标库存。"""
                latest=membership(db)
                assert_not_sending(db,sid,skus=[data.sku])
                if inventory_target(catalog,latest,db=db)!=target:
                    raise HTTPException(409,'该 SKU 目标库存已变化，请重新同步')

            return execute_change(sid,change,request,remote,bound,before_write=guard,lookup=writable_offer)

    return router

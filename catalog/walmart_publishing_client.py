"""Market-scoped item feeds. POST requests are deliberately never retried here."""
import hashlib
import hmac
import json
import logging
import re
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from .walmart_client import BASE_URL, WalmartError


class SubmissionUnknown(WalmartError):
    """Walmart may have accepted the feed; a second POST is unsafe."""


class PriceFeedRateLimited(WalmartError):
    """A rejected price feed may be submitted again after Retry-After."""
    def __init__(self, header):
        super().__init__(rate_limit_message(header))
        self.delay = 370
        if header:
            try:
                from time import time
                seconds = int(header) if header.isdigit() else int(parsedate_to_datetime(header).timestamp()-time())+1
                self.delay = max(self.delay, seconds)
            except (ValueError, TypeError, OverflowError):
                pass


class ListingRateLimited(WalmartError):
    """Explicit rejection of a listing feed or a pre-submit session request."""
    def __init__(self, headers):
        from time import time
        header = headers.get('Retry-After')
        super().__init__(rate_limit_message(header))
        self.until = 0
        stamp = int(time())
        for key in ('Retry-After', 'X-Next-Replenishment-Time', 'X-Next-Replenish-Time'):
            value = (headers.get(key) or '').strip()
            if not value or len(value) > 128:
                continue
            try:
                if re.fullmatch(r'[0-9]{1,13}', value):
                    target = int(value)
                    if key == 'Retry-After':
                        target += stamp
                    elif target >= 10**12:
                        target = (target + 999) // 1000
                else:
                    try:
                        date = datetime.fromisoformat(value)
                    except ValueError:
                        date = parsedate_to_datetime(value)
                    if date.tzinfo is None:
                        continue
                    target = int(date.timestamp()) + 1
                if stamp < target <= stamp + 86400:
                    self.until = max(self.until, target)
            except (ValueError, TypeError, OverflowError, OSError):
                continue


class InventoryWriteRateLimited(WalmartError):
    """库存 PUT 被平台明确限流，可以按后台退避策略重试。"""


class ItemLookupNotFound(WalmartError):
    """A store-scoped item or filtered list lookup returned HTTP 404."""


def rate_limit_message(header):
    """把平台 Retry-After 转成回执文字，缺少有效期限时不猜测等待时间。"""
    prefix = '沃尔玛请求频率受限（HTTP 429）'
    value = (header or '').strip()
    if re.fullmatch(r'[0-9]{1,10}', value):
        return f'{prefix}，平台建议在本次请求 {int(value)} 秒后重试'
    if value and len(value) <= 128:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is not None:
                return f'{prefix}，平台建议在 {date.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} UTC 后重试'
        except (ValueError, TypeError, OverflowError):
            pass
    return f'{prefix}，请稍后重试'


# 从商品查询的 HTTP 响应提取可识别的查无商品异常，供发布核对分支使用。
def item_not_found(response, *, listing=False):
    message = '商品列表查询返回 HTTP 404' if listing else '商品详情查询返回 HTTP 404'
    # Retain structured API codes, never a raw error body or request credentials.
    raw = bytearray()
    for chunk in response.iter_bytes():
        raw.extend(chunk)
        if len(raw) > 65536:
            return ItemLookupNotFound(message)
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return ItemLookupNotFound(message)
    entries = body.get('error', body.get('errors', body)) if isinstance(body, dict) else body
    if isinstance(entries, dict):
        entries = entries.get('error', entries)
    entries = entries if isinstance(entries, list) else [entries]
    codes = [entry['code'] for entry in entries if isinstance(entry, dict) and
             isinstance(entry.get('code'), str) and re.fullmatch(r'[A-Z0-9_.-]{1,150}', entry['code'])]
    if codes:
        message += '（' + '、'.join(dict.fromkeys(codes)) + '）'
    return ItemLookupNotFound(message)


# 这些请求只用于建立店铺会话或读取商品；获取令牌是 POST，但连接失败时尚未发送请求。
STORE_READ_STEPS = {
    ('POST', '/v3/token'): '获取店铺令牌',
    ('GET', '/v3/settings/partnerprofile'): '核对美国店铺身份',
    ('GET', '/v3/token/detail'): '核对店铺权限',
    ('GET', '/v3/items'): '读取店铺商品列表',
}


@contextmanager
def marketplace_response(client, method, path, **kwargs):
    """仅在连接尚未建立时补试一次，读取已发送的游标请求不能重放。"""
    step = STORE_READ_STEPS.get((method, path))
    if not step:
        with client.stream(method, path, **kwargs) as response:
            yield response
        return
    try:
        with ExitStack() as stack:
            try:
                response = stack.enter_context(client.stream(method, path, **kwargs))
            except (httpx.ConnectTimeout, httpx.ConnectError):
                response = stack.enter_context(client.stream(method, path, **kwargs))
            yield response
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, httpx.ConnectTimeout):
            reason = '连接沃尔玛超时（已尝试两次）'
        elif isinstance(exc, httpx.ConnectError):
            reason = '无法建立到沃尔玛的连接（已尝试两次）'
        elif isinstance(exc, httpx.ReadTimeout):
            reason = '等待读取沃尔玛响应超时'
        elif isinstance(exc, (ValueError, httpx.DecodingError)):
            reason = '沃尔玛响应格式或大小异常'
        else:
            reason = '与沃尔玛传输数据时发生异常'
        logging.getLogger(__name__).warning('Walmart %s %s failed: %s (correlation_id=%s)',
                                            method, path, type(exc).__name__,
                                            kwargs['headers']['WM_QOS.CORRELATION_ID'])
        raise WalmartError(f'{step}失败：{reason}') from None


class WalmartPublishingClient:
    def __init__(self, transport=None):
        self.transport = transport

    @contextmanager
    def session(self, credentials, partner_id, *, writing=False, marketplace='US', specifications=None):
        if marketplace not in ('US', 'CA'):
            raise WalmartError('不支持的沃尔玛站点')
        market_headers = {'WM_MARKET': marketplace.lower()}
        if marketplace == 'CA':
            market_headers['WM_GLOBAL_VERSION'] = '3.1'
            identity = 'oauth:' + hashlib.sha256(credentials['client_id'].encode()).hexdigest()
            if not hmac.compare_digest(identity, partner_id):
                raise WalmartError('加拿大店铺 OAuth 身份与批次绑定不一致，已阻止操作')
        with httpx.Client(base_url=BASE_URL, timeout=httpx.Timeout(60, connect=10),
                          headers=market_headers, transport=self.transport, follow_redirects=False, trust_env=False) as client:
            result = self.call(client, 'POST', '/v3/token', auth=(credentials['client_id'], credentials['client_secret']),
                               data={'grant_type': 'client_credentials'})
            token = result.get('access_token')
            if not isinstance(token, str) or not token or len(token) > 20000 or not token.isascii() or any(c.isspace() for c in token):
                raise WalmartError('沃尔玛访问令牌异常')
            client.headers['WM_SEC.ACCESS_TOKEN'] = token
            if marketplace == 'US':
                profile = self.call(client, 'GET', '/v3/settings/partnerprofile')
                partner = profile.get('partner')
                if not isinstance(partner, dict) or str(partner.get('partnerId') or '') != partner_id:
                    raise WalmartError('沃尔玛返回的店铺身份与批次不一致，已阻止操作')
            if writing or marketplace == 'CA':
                details = self.call(client, 'GET', '/v3/token/detail')
                scopes = details.get('scopes', {})
                if details.get('is_valid') is not True or details.get('is_channel_match') is False:
                    raise WalmartError('沃尔玛令牌无效或渠道不匹配，请重新验证该店铺')
                if writing and (not isinstance(scopes, dict) or scopes.get('item') != 'full_access' or scopes.get('inventory') != 'full_access'):
                    raise WalmartError('正式上架需要商品（item）及库存（inventory）的完整写入权限，请更新店铺授权')
            yield WalmartSession(self, client, marketplace, specifications)

    @staticmethod
    def call(client, method, path, *, feed_post=False, allow_list=False, **kwargs):
        headers = {'Accept': 'application/json', 'WM_SVC.NAME': 'Walmart Marketplace',
                   'WM_QOS.CORRELATION_ID': str(uuid.uuid4()), **kwargs.pop('headers', {})}
        try:
            with marketplace_response(client, method, path, headers=headers, **kwargs) as response:
                code = response.status_code
                if code not in (200, 201, 202):
                    if feed_post and (code >= 500 or code in (408, 409) or 300 <= code < 400):
                        raise SubmissionUnknown('提交响应异常，沃尔玛可能已接收；禁止直接重提，请核对并关联原批次编号')
                    params = kwargs.get('params') or {}
                    if code == 404 and method == 'GET' and (
                            (path.startswith('/v3/items/') and params.get('productIdType') == 'SKU')
                            or (path == '/v3/items' and params.get('sku'))):
                        raise item_not_found(response, listing=path == '/v3/items')
                    if code in (401, 403):
                        if (kwargs.get('params') or {}).get('feedType') == 'lagtime':
                            raise WalmartError('请检查店铺授权及备货时间（lagtime）写入权限')
                        raise WalmartError('沃尔玛授权失效或权限不足，请检查该店铺的绑定')
                    if code == 429:
                        if feed_post and params.get('feedType') == 'PRICE_AND_PROMOTION':
                            raise PriceFeedRateLimited(response.headers.get('Retry-After'))
                        if (feed_post and params.get('feedType') in ('MP_ITEM', 'MP_ITEM_INTL')
                                or path in ('/v3/token', '/v3/token/detail', '/v3/settings/partnerprofile')):
                            raise ListingRateLimited(response.headers)
                        message = rate_limit_message(response.headers.get('Retry-After'))
                        if method == 'PUT' and path == '/v3/inventory':
                            raise InventoryWriteRateLimited(message)
                        raise WalmartError(message)
                    raise WalmartError(f'沃尔玛请求被拒绝（HTTP {code}），请检查资料及授权后重试')
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 20 * 1024 * 1024:
                        raise ValueError()
                result = json.loads(raw)
                if not isinstance(result, dict) and not (allow_list and isinstance(result,list)):
                    raise ValueError()
                return result
        except (SubmissionUnknown, WalmartError):
            raise
        except (httpx.HTTPError, ValueError):
            if feed_post:
                raise SubmissionUnknown('提交连接中断或响应无法解析，结果未知；请关联原沃尔玛批次，不能直接重提') from None
            raise WalmartError('连接沃尔玛失败或响应异常，请稍后查询') from None


class WalmartSession:
    def __init__(self, gateway, client, marketplace='US', specifications=None):
        self.gateway, self.client = gateway, client
        self.marketplace, self.specifications = marketplace, specifications
        self.feed_type = 'MP_ITEM_INTL' if marketplace == 'CA' else 'MP_ITEM'
        self.feed_page_size = 50 if marketplace == 'CA' else 1000

    def call(self, method, path, **kwargs):
        return self.gateway.call(self.client, method, path, **kwargs)

    def taxonomy(self):
        if self.marketplace == 'CA':
            from .walmart_canada import taxonomy
            return taxonomy(self.specifications)
        return self.call('GET', '/v3/items/taxonomy', params={'version': '5.0', 'feedType': 'MP_ITEM'})

    def spec(self, product_type, version):
        if self.marketplace == 'CA':
            schema = (self.specifications or {}).get('specs', {}).get(product_type)
            if not schema or version != self.specifications['version']:
                raise WalmartError('尚未导入该加拿大商品类型或版本的官方规格，请先导入正确规格')
            return schema
        return self.call('POST', '/v3/items/spec', json={
            'feedType': 'MP_ITEM', 'version': version, 'productTypes': [product_type]})

    def exemptions(self, product_type, brand, submission_id):
        if self.marketplace == 'CA':
            raise WalmartError('加拿大暂不支持自动核验 GTIN 豁免，请使用真实 EAN／UPC／GTIN 编码')
        # Filters support partial matches; callers must check every identity exactly.
        return self.call('GET', '/v3/items/gtin-exemption/status', params={
            'productType': product_type, 'brand': brand, 'submissionId': submission_id,
            'exemptionStatus': 'APPROVED', 'limit': 1000})

    def nodes(self):
        if self.marketplace == 'CA':
            from .walmart_canada import default_nodes
            return default_nodes()
        return self.call('GET', '/v3/settings/shipping/shipnodes', allow_list=True)

    def submit(self, payload, attempt_id):
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        result = self.call('POST', '/v3/feeds', feed_post=True, params={'feedType': self.feed_type},
                           files={'file': (f'jiwu-{attempt_id}.json', raw, 'application/json')})
        return self._feed_id(result)

    def submit_prices(self, prices):
        # The CA spec and US pricing guide define distinct MPItem objects.
        if self.marketplace == 'CA':
            field = 'Price'
            header = dict(mart='WALMART_CA', tenant='WALMART_CA', feedType='PRICE_AND_PROMOTION',
                          processMode='REPLACE', subset='EXTERNAL', subCategory='price-mp',
                          locale=['en', 'fr'], version='5.0.20250801-18_47_55')
        else:
            field = 'Promo&Discount'
            header = dict(businessUnit='WALMART_US', locale='en', version='2.0.20240126-12_25_52-api')
        payload = dict(MPItemFeedHeader=header,
                       MPItem=[{field: {'sku': sku, 'price': float(value)}} for sku, value in prices.items()])
        return self._feed_id(self.call('POST', '/v3/feeds', feed_post=True,
                                       params={'feedType': 'PRICE_AND_PROMOTION'}, json=payload))

    def submit_ca_lag(self, days):
        if self.marketplace != 'CA' or not days or any(type(v) is not int or not 0 <= v <= 99 for v in days.values()):
            raise WalmartError('加拿大备货天数须为 0 至 99 的整数')
        payload = {'lagTimeHeader': {'version': '1.0'}, 'lagTime': [
            {'sku': sku, 'fulfillmentLagTime': value} for sku, value in days.items()]}
        return self._feed_id(self.call('POST', '/v3/feeds', feed_post=True, params={'feedType': 'lagtime'}, json=payload))

    def lag_days(self, sku):
        result = self.call('GET', '/v3/lagtime', params={'sku': sku})
        days = result.get('fulfillmentLagTime')
        if result.get('sku') != sku or type(days) is not int or days < 0:
            raise WalmartError('沃尔玛回读的 SKU 或备货天数无效')
        return days

    @staticmethod
    def _feed_id(result):
        feed_id = result.get('feedId')
        if not isinstance(feed_id, str) or not 1 <= len(feed_id) <= 300 or any(ord(c) < 33 or ord(c) > 126 for c in feed_id):
            raise SubmissionUnknown('沃尔玛未返回有效批次编号，结果未知；请在卖家中心核对后关联，不能直接重提')
        return feed_id

    def feed(self, feed_id, offset=0):
        return self.call('GET', '/v3/feeds/' + quote(feed_id, safe=''),
                         params={'includeDetails': 'true', 'offset': offset, 'limit': self.feed_page_size})

    def feed_owner(self, feed_id):
        return self.call('GET', '/v3/feeds', params={'feedId': feed_id, 'limit': 50})

    def items(self, cursor, sku='', *, limit=50):
        params = {'sku': sku} if sku else {'nextCursor': cursor, 'limit': limit}
        return self.call('GET', '/v3/items', params=params)

    def retire(self, sku):
        return self.call('DELETE', '/v3/items/' + quote(sku, safe=''))

    def item(self, sku):
        return self.call('GET', '/v3/items/' + quote(sku, safe=''), params={'productIdType': 'SKU'})

    def catalog_search(self, gtin):
        return self.call('GET', '/v3/items/walmart/search',
                         params={'gtin': gtin, 'responseFormat': 'DEFAULT'}, timeout=15)

    def require_scope(self, scope):
        details = self.call('GET', '/v3/token/detail')
        scopes = details.get('scopes')
        if details.get('is_valid') is not True or not isinstance(scopes, dict) or scopes.get(scope) != 'full_access':
            label = {'price': '价格', 'inventory': '库存', 'item': '商品'}[scope]
            raise WalmartError(f'店铺缺少{label}（{scope}）完整写入权限，请更新授权')

    def set_price(self, sku, value):
        if self.marketplace == 'CA':
            # Global single-item price API differs from the US PUT contract.
            # https://developer.walmart.com/global-marketplace/reference/updateprice
            result = self.call('POST', '/v3/price', json={
                'MPItemFeedHeader': {'mart': 'WALMART_CA', 'locale': ['en', 'fr'],
                    'version': '5.0.20250801-18_47_55-api',
                    'businessUnit': 'WALMART_CA', 'tenant': 'WALMART_CA'},
                'MPItem': [{'Price': {'sku': sku, 'price': float(value)}}]})
            details = result.get('itemDetails') or {}
            rows = details.get('itemIngestionStatus', []) if isinstance(details, dict) else []
            failures = [row for row in rows if isinstance(row, dict) and row.get('sku') == sku
                        and row.get('ingestionStatus') in ('DATA_ERROR', 'SYSTEM_ERROR', 'ERROR')]
            if failures:
                errors = failures[0].get('ingestionErrors') or {}
                messages = [str(e.get('description') or e.get('code') or '')
                            for e in errors.get('ingestionError', []) if isinstance(e, dict)]
                raise WalmartError('加拿大价格更新被拒绝：' + ('；'.join(messages)[:1000] or '请核对商品及价格'))
            return result
        # Official single-item price API; no promotions, new feed or SKU changes.
        return self.call('PUT', '/v3/price', json={'sku': sku, 'pricing': [{
            'currentPriceType': 'BASE', 'currentPrice': {'currency': 'CAD' if self.marketplace == 'CA' else 'USD', 'amount': float(value)}}]})

    def set_inventory(self, sku, quantity, node):
        return self.call('PUT', '/v3/inventory', params=self.inventory_params(sku, node),
                         json={'sku': sku, 'quantity': {'unit': 'EACH', 'amount': quantity}})

    def inventory(self, sku, node):
        return self.call('GET', '/v3/inventory', params=self.inventory_params(sku, node))

    def inventory_params(self, sku, node):
        from .walmart_canada import DEFAULT_NODE
        if self.marketplace == 'CA':
            if node != DEFAULT_NODE:
                raise WalmartError('加拿大刊登当前仅支持默认库存，请重新选择加拿大站默认库存')
            return {'sku': sku}
        return {'sku': sku, 'shipNode': node}

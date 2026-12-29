"""Keepa NEW with anomaly checks, or explicit non-exclusive Buy Box lookup."""
import gzip
import http.client
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlencode

from fastapi import HTTPException

from .amazon_markets import market_config
from .source_prices import valid_price

DOMAINS = {'US': 1, 'CA': 6}
KEEPA_EPOCH = 1293840000  # 2011-01-01 UTC
LANDED_FROM = (datetime(2026, 2, 23, tzinfo=timezone.utc).timestamp() - KEEPA_EPOCH) // 60
NEW, COUNT_NEW, PRIME_EXCL = 1, 11, 33
OFFER_BUDGET = 12
BUYBOX_BUDGET = 3


class RetainedPrice(HTTPException):
    """A completed lookup without a usable replacement; keep HTTP errors for manual callers."""
    def __init__(self, outcome, detail, status_code=422):
        super().__init__(status_code, detail)
        self.outcome = outcome


def _request(key, market, asin, *, offers=False, buybox=False):
    # The key is part of Keepa's URL. Do not follow redirects or log any request URL.
    params = urlencode(dict(key=key, domain=DOMAINS[market], asin=asin, stats=1, history=0))
    if offers:
        params += '&offers=20&only-live-offers=1'
    elif buybox:
        params += '&buybox=1'
    return _get('/product?' + params, 12)


def token_status(key):
    return _get('/token?' + urlencode({'key': key}), 5)


def _get(path, timeout):
    conn = http.client.HTTPSConnection('api.keepa.com', timeout=timeout)
    try:
        conn.request('GET', path, headers={'Accept-Encoding': 'gzip'})
        response = conn.getresponse()
        if response.status == 429:
            raise HTTPException(429, 'Keepa 额度不足，请稍后再试')
        if response.status in (401, 403):
            raise HTTPException(502, 'Keepa 鉴权失败，请检查服务端密钥及订阅')
        if response.status != 200:
            raise HTTPException(502, f'Keepa 查价失败（HTTP {response.status}）')
        body = response.read()
        if response.getheader('Content-Encoding', '').lower() == 'gzip':
            body = gzip.decompress(body)
        return json.loads(body)
    except (http.client.HTTPException, OSError, EOFError, ValueError):
        raise HTTPException(502, 'Keepa 连接或响应异常，未更改报价') from None
    finally:
        conn.close()


def _product(data, market, asin):
    if not isinstance(data, dict) or data.get('error'):
        raise HTTPException(502, 'Keepa 未成功返回报价，请检查订阅和额度')
    products = data.get('products')
    if products == []:
        raise RetainedPrice('no_quote', 'Keepa 未找到该 ASIN 的商品，保留原价')
    if not isinstance(products, list) or len(products) != 1 or not isinstance(products[0], dict):
        raise HTTPException(422, 'Keepa 未找到该 ASIN 的唯一商品')
    product = products[0]
    if product.get('asin') != asin or product.get('domainId') != DOMAINS[market]:
        raise HTTPException(502, 'Keepa 返回的站点或 ASIN 不匹配')
    if type(product.get('productType')) is not int:
        raise HTTPException(502, 'Keepa 商品类型数据异常，保留原价')
    if product['productType'] != 0 or product.get('isBusinessExclusive'):
        raise RetainedPrice('nonstandard', 'Keepa 未找到可用的标准商品报价')
    return product


def parse(data, market, asin):
    product = _product(data, market, asin)
    stats = product.get('stats')
    current = stats.get('current') if isinstance(stats, dict) else None
    cents = current[NEW] if isinstance(current, list) and len(current) > NEW else None
    if isinstance(current, list) and len(current) > COUNT_NEW and current[COUNT_NEW] == 0:
        raise RetainedPrice('no_quote', 'Keepa 新品报价数量为零，保留原价')
    if type(cents) is int and cents == -1:
        raise RetainedPrice('no_quote', 'Keepa 暂无有效的新品含运费总价，未更新价格')
    if type(cents) is not int or not valid_price(Decimal(cents) / 100):
        raise HTTPException(422, 'Keepa 新品价格字段缺失或异常，保留原价')
    # PRIME_EXCL is normally absent without offers. Never use it as a fallback
    # or treat its absence as evidence of non-member eligibility.
    if len(current) > PRIME_EXCL and current[PRIME_EXCL] == cents:
        raise HTTPException(422, '新品总价与 Prime 专享价相同，无法区分，未更新价格')
    updated = product.get('lastUpdate')
    changed = product.get('lastPriceChange')
    if (type(updated) is not int or not LANDED_FROM <= updated <= (time.time() - KEEPA_EPOCH) / 60 + 1
            or type(changed) is int and 0 < changed < LANDED_FROM):
        raise HTTPException(422, 'Keepa 商品更新时间无效或早于含运费计价规则，未更新价格')
    quote_at = datetime.fromtimestamp(KEEPA_EPOCH + updated * 60, timezone.utc).isoformat()
    total = Decimal(cents) / 100
    return dict(status='captured', asin=asin, currency=market_config(market)['currency'],
                price=f'{total:.2f}', shipping=None, original_price=None, offer_scope='keepa_new',
                basis_price=f'{total:.2f}', selected_price=float(total), price_source='KEEPA_NEW',
                price_reason='新品最低总价已含运费；基础查询未核验会员资格及指定邮编', issues=[],
                keepa=dict(domain=DOMAINS[market], new_cents=cents, updated_at=quote_at,
                           tokens_consumed=data.get('tokensConsumed'), tokens_left=data.get('tokensLeft')))


def parse_buybox(data, market, asin):
    from .source_prices import select_fulfillment_offer
    product = _product(data, market, asin)
    stats = product.get('stats')
    if not isinstance(stats, dict) or stats.get('buyBoxIsPrimeExclusive') is not False:
        raise RetainedPrice('no_quote', 'Buy Box 为会员专享或会员资格不明，保留原价')
    if (stats.get('buyBoxIsShippable') is not True or type(stats.get('buyBoxIsFBA')) is not bool
            or any(stats.get('buyBoxIs' + flag) for flag in
                   ('Unqualified', 'Preorder', 'Backorder', 'MAP'))):
        raise RetainedPrice('no_quote', 'Buy Box 未确认可售或发货方式，保留原价')
    cents, shipping = stats.get('buyBoxPrice'), stats.get('buyBoxShipping')
    if (type(cents) is not int or cents <= 0 or type(shipping) is not int or shipping < 0
            or not valid_price(Decimal(cents + shipping) / 100)):
        raise RetainedPrice('no_quote', 'Buy Box 价格或运费无效，保留原价')
    updated = stats.get('lastBuyBoxUpdate')
    if updated is None:
        updated = product.get('lastUpdate')
    if type(updated) is not int or not LANDED_FROM <= updated <= (time.time()-KEEPA_EPOCH)/60 + 1:
        raise HTTPException(422, 'Buy Box 更新时间无效，保留原价')
    price, fee = f'{Decimal(cents)/100:.2f}', f'{Decimal(shipping)/100:.2f}'
    selection, _, _ = select_fulfillment_offer([dict(
        fulfillment='FBA' if stats['buyBoxIsFBA'] else 'FBM', price=price, shipping=fee,
        sellable=True, offer_scope='keepa_buy_box')])
    selection['price_reason'] = 'Keepa 普通 Buy Box 商品价加运费，未核验指定邮编'
    return dict(status='captured', asin=asin, currency=market_config(market)['currency'],
                price=price, shipping=fee, original_price=None, offer_scope='keepa_buy_box',
                basis_price=f'{Decimal(cents+shipping)/100:.2f}', issues=[], **selection,
                keepa=dict(domain=DOMAINS[market], prime_exclusive=False,
                           updated_at=datetime.fromtimestamp(KEEPA_EPOCH + updated*60, timezone.utc).isoformat(),
                           tokens_consumed=data.get('tokensConsumed'), tokens_left=data.get('tokensLeft')))


def matches(quote, market):
    evidence = quote.get('keepa') or {}
    if (quote.get('method') != 'keepa' or not isinstance(evidence, dict)
            or evidence.get('domain') != DOMAINS[market]
            or quote.get('currency') != market_config(market)['currency']):
        return False
    if quote.get('offer_scope') in ('keepa_buy_box', 'keepa_offers'):
        return evidence.get('prime_exclusive') is False and quote.get('price_source') in ('FBA', 'FBM')
    cents = evidence.get('new_cents')
    return (quote.get('offer_scope') == 'keepa_new' and quote.get('price_source') == 'KEEPA_NEW'
            and type(cents) is int and valid_price(quote.get('selected_price'))
            and Decimal(str(quote['selected_price'])) == Decimal(cents) / 100
            and quote.get('price') == quote.get('basis_price') == f'{Decimal(cents) / 100:.2f}'
            and quote.get('shipping') is None)


def deviation_percent():
    try:
        value = int(os.getenv('KEEPA_DEVIATION_PERCENT', '30'))
    except ValueError:
        value = 30
    return value if 1 <= value <= 100 else 30


def inspect_basic(data, market, asin, previous):
    """No paid escalation for unrelated ASINs, malformed envelopes or explicit stockouts."""
    product = _product(data, market, asin)
    stats = product.get('stats') or {}
    current = stats.get('current') if isinstance(stats, dict) else None
    try:
        quote = parse(data, market, asin)
    except HTTPException:
        if not isinstance(current, list) or len(current) <= NEW:
            raise
        if len(current) > COUNT_NEW and current[COUNT_NEW] == 0:
            raise
        if current[NEW] == -1 and not (len(current) > PRIME_EXCL and valid_price(current[PRIME_EXCL])):
            raise
        return None, '价格缺失、过期或疑似 Prime 专享'
    if stats.get('buyBoxIsPrimeExclusive') is True:
        return None, '购物车提示 Prime 专享'
    avg = stats.get('avg30')
    refs = [(name, Decimal(str(value))) for name, value in previous if valid_price(value)]
    if isinstance(avg, list) and len(avg) > NEW and type(avg[NEW]) is int and avg[NEW] > 0:
        refs.append(('30 天均价', Decimal(avg[NEW]) / 100))
    amount = Decimal(quote['price'])
    for name, ref in refs:
        if abs(amount - ref) * 100 >= ref * deviation_percent():
            return None, f'新品总价相对{name}偏离至少 {deviation_percent()}%'
    return quote, ''


def parse_offers(data, market, asin, reason):
    from .source_prices import select_fulfillment_offer
    product = _product(data, market, asin)
    offers, live = product.get('offers'), product.get('liveOffersOrder')
    if (product.get('offersSuccessful') is not True or not isinstance(offers, list)
            or not isinstance(live, list)):
        raise RetainedPrice('no_quote', 'Keepa 未取得实时在售报价，保留原价')
    best = None
    now = (time.time() - KEEPA_EPOCH) / 60
    for i in live:
        if type(i) is not int or not 0 <= i < len(offers):
            continue
        offer = offers[i]
        if (not isinstance(offer, dict) or offer.get('condition') != 1
                or offer.get('isShippable') is not True or offer.get('isPrimeExcl') is not False
                or offer.get('isPreorder') or offer.get('isBackorder')
                or offer.get('isWarehouseDeal') or offer.get('isScam')
                or type(offer.get('isFBA')) is not bool):
            continue
        exclusive = offer.get('primeExclCSV')
        if exclusive and (not isinstance(exclusive, list) or exclusive[-1] != -1):
            continue
        history, seen = offer.get('offerCSV'), offer.get('lastSeen')
        if (not isinstance(history, list) or not history or len(history) % 3
                or type(seen) is not int or not now - 60 <= seen <= now + 1):
            continue
        price, fee = history[-2:]
        if (type(price) is not int or type(fee) is not int or price <= 0 or fee < 0
                or not valid_price(Decimal(price + fee) / 100)):
            continue
        if best is None or price + fee < best[0]:
            best = price + fee, price, fee, seen, offer['isFBA']
    if best is None:
        raise RetainedPrice('no_quote', 'Offers 未找到可核验的非会员新品含运费报价，保留原价')
    total, price, fee, seen, fba = best
    item, shipping = f'{Decimal(price)/100:.2f}', f'{Decimal(fee)/100:.2f}'
    selection, _, _ = select_fulfillment_offer([dict(fulfillment='FBA' if fba else 'FBM',
        price=item, shipping=shipping, sellable=True, offer_scope='keepa_offers')])
    selection['price_reason'] = f'{reason}；Offers 复核，采用返回的普通新品中含运费最低价，未核验指定邮编'
    return dict(status='captured', asin=asin, currency=market_config(market)['currency'],
                price=item, shipping=shipping, original_price=None, offer_scope='keepa_offers',
                basis_price=f'{Decimal(total)/100:.2f}', issues=[], **selection,
                keepa=dict(domain=DOMAINS[market], prime_exclusive=False, review_reason=reason,
                           updated_at=datetime.fromtimestamp(KEEPA_EPOCH + seen * 60, timezone.utc).isoformat()))

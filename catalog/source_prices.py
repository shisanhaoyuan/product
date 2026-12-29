"""采集来源价的覆盖规则；与可编辑的沃尔玛上架价格分开处理。"""
from datetime import datetime
from decimal import Decimal, InvalidOperation

PRICE_KEYS = {'price', 'original_price', 'basis_price', 'currency'}
PRICE_ALIASES = {
    'source_price': 'price', 'amazon_price': 'price', '来源价格': 'price',
    'source_original_price': 'original_price', '来源原价': 'original_price',
}


def valid_price(value):
    """只接受有限的正数报价，采集失败、空值和零不能抹掉有效价格。"""
    try:
        number = Decimal(str(value))
        return number.is_finite() and 0 < number <= 10000000
    except (InvalidOperation, ValueError, TypeError):
        return False


def later_than(left, right):
    """按实际时间比较采集先后；兼容不同 UTC 偏移，缺时间时不猜测先后。"""
    try:
        return datetime.fromisoformat(left) > datetime.fromisoformat(right)
    except (ValueError, TypeError):
        return False


def newer_import_price(item, product, change):
    """重新导入有效报价后，旧采集覆盖层不能再遮住新来源价。"""
    facts = item.get('source_facts') or {}
    observed = facts.get('collected_at') or product.get('observed_at')
    return (product.get('source') in ('Amazon', 'Amazon_CA')
            and (facts.get('price_source') in {'FBA', 'FBM', 'WEB', 'NONE'} or valid_price(facts.get('price')))
            and later_than(observed, change.get('captured_at')))


FULFILLMENT_PRICE_KEYS = ('fba_price', 'fbm_price', 'fbm_shipping', 'selected_price',
                          'price_source', 'price_reason')
FULFILLMENT_QUOTE_KEYS = (*FULFILLMENT_PRICE_KEYS, 'fba_shipping', 'web_adjustment')
PRICE_KEYS.update(FULFILLMENT_QUOTE_KEYS)


def web_adjustment(kind):
    return 7 if kind == 'FBA' else 0


def homepage_quote(offer, currency, location_ok):
    """Only a regular, direct Buy Box offer. Keep actual shipping as evidence, not a fee."""
    kind = offer.get('fulfillment')
    if not location_ok:
        reason = '配送地区未核验，未采用报价'
    elif not valid_price(offer.get('price')):
        reason = '首页未取得有效商品价格（无普通报价）'
    elif offer.get('unavailable'):
        reason = '首页普通报价明确不可售'
    else:
        item = Decimal(str(offer['price']))
        if kind not in ('FBA', 'FBM'):
            kind = 'WEB'
        adjustment = web_adjustment(kind)
        reason = {'FBA': f'FBA 固定加 {adjustment:.2f} {currency}', 'FBM': 'FBM 不加价',
                  'WEB': '发货方未识别，不加价'}[kind]
        fee = offer.get('shipping')
        return dict(fba_price=float(item) if kind == 'FBA' else None,
                    fbm_price=float(item) if kind == 'FBM' else None,
                    fba_shipping=float(fee) if kind == 'FBA' and fee else None,
                    fbm_shipping=float(fee) if kind == 'FBM' and fee else None,
                    web_adjustment=adjustment, selected_price=float(item + adjustment),
                    price_source=kind, price_reason='首页普通价 · ' + reason)
    return dict.fromkeys(FULFILLMENT_QUOTE_KEYS) | dict(price_source='NONE', price_reason=reason)


def select_fulfillment_offer(offers):
    """Select minimum available landed cost within each class, then prefer FBM."""
    best, issues = {}, []
    has_price = unknown_fulfillment = False
    for quote in offers:
        if not valid_price(quote.get('price')):
            continue
        has_price = True
        kind = quote.get('fulfillment')
        if kind not in ('FBM', 'FBA'):
            unknown_fulfillment = True
            continue
        if not quote.get('sellable'):
            continue
        try:
            fee = Decimal(str(quote.get('shipping')))
            if not fee.is_finite() or fee < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            issues.append(f"{kind} 报价运费缺失或无法核验（{quote['offer_scope']}）")
            continue
        item = Decimal(str(quote['price']))
        total = item + fee
        if kind not in best or total < best[kind][0]:
            best[kind] = total, item, fee, quote
    fba, fbm = best.get('FBA'), best.get('FBM')
    chosen = fbm or fba
    kind = 'FBM' if fbm else 'FBA' if fba else 'NONE'
    if chosen:
        reason = '双价存在，优先 FBM' if fbm and fba else f'仅 {kind} 有效'
    elif issues:
        reason = '已取得商品价格，运费无法核验'
    elif unknown_fulfillment:
        reason = '已取得商品价格，无法识别发货方（FBA/FBM）'
    elif has_price:
        reason = '已取得商品价格，未确认可售'
    else:
        reason = '未取得有效商品价格'
    snapshot = dict(fba_price=float(fba[1]) if fba else None, fbm_price=float(fbm[1]) if fbm else None,
                    fba_shipping=float(fba[2]) if fba else None, fbm_shipping=float(fbm[2]) if fbm else None,
                    selected_price=float(chosen[0]) if chosen else None, price_source=kind,
                    price_reason=reason)
    return snapshot, chosen[3] if chosen else None, issues

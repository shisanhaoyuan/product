# 先确定该商品可用的参考价或普通售价，再据此计算预上架价格。
# 来源价格和目标售价分别保存。
"""Amazon prelisting prices the reference price or ordinary offer plus known shipping."""
from .amazon_markets import source_market, market_config, location_matches
from .source_prices import valid_price
import json
import re
from decimal import ROUND_FLOOR, Decimal, InvalidOperation

PRICE_RULE = 'amazon_captured_original_v2'
ORDINARY_PRICE_RULE = 'amazon_regular_no_reference_v2'


# 将来源计价基数乘倍率，向下取整后加 0.99 作为自动售价。
def selling_price(basis, multiplier):
    """Automatic Amazon prices keep the multiplied dollar part and end in .99."""
    return (basis * multiplier).to_integral_value(rounding=ROUND_FLOOR) + Decimal('.99')


def invalid_reference(reference, sale):
    """Old browser captures could mark the per-unit amount as a verified list price."""
    return (valid_price(reference) and valid_price(sale)
            and Decimal(str(reference)) < Decimal(str(sale)))


def usable_quote(facts):
    """历史回执保留原文，读取、同步和计价时剔除误采的低原价。"""
    if not invalid_reference(facts.get('original_price'), facts.get('price')):
        return facts
    return facts | dict(original_price=None, original_price_state='not_displayed',
                        basis_price=facts['price'], reference_scope=None)


def repair_draft_prices(basis, rows, latest, editable, skus=None):
    """Reprice only affected editable Amazon rows from their own frozen offer."""
    from .prelisting import money
    from .listing_prices import suggested_msrp
    by_sku = {row['platform_sku']: row for row in rows}
    changes = []
    for item in basis['items']:
        if item.get('source') not in ('Amazon', 'Amazon_CA'):
            continue
        for variant in item['variants']:
            sku = variant['platform_sku']
            if (sku not in by_sku or (skus is not None and sku not in skus)
                    or latest.get(sku, {}).get('status', 'unsubmitted') not in editable
                    or not invalid_reference(variant.get('original'), variant.get('source_price'))):
                continue
            orderable = by_sku[sku]['orderable']
            before = orderable.get('price')
            try:
                old = money(variant.get('price'))
                fee = variant.get('shipping_fee')
                sale = money(variant['source_price'])
                if fee is None and variant.get('landed') is not None:
                    fee = money(variant['landed']) - sale
                if fee is None and variant.get('base') is not None:
                    fee = money(variant['base']) - money(variant['original'])
                base = sale + (money(fee, zero=True) if fee is not None else 0)
                corrected = money(selling_price(base, money(basis['multiplier'])))
            except (ValueError, InvalidOperation):
                continue
            # Do not overwrite a manual price or MSRP with a calculated suggestion.
            if valid_price(before) and Decimal(str(before)) == old:
                orderable['price'] = float(corrected)
                msrp = orderable.get('msrp')
                if valid_price(msrp) and Decimal(str(msrp)) == suggested_msrp(old):
                    orderable['msrp'] = float(suggested_msrp(corrected))
            changes.append(dict(platform_sku=sku, original=variant['original'], sale=variant['source_price'],
                                before=before, after=orderable.get('price')))
            variant.update(original=None, base=f'{base:.2f}', price=f'{corrected:.2f}',
                           price_basis=ORDINARY_PRICE_RULE)
    return changes


# 没有可用划线价时，检查观察到的普通售价是否来自可确定的商品报价。
def regular_price_basis(facts):
    """No usable reference: retain the uniquely captured ordinary item price."""
    return (facts.get('original_price') in (None, '') and facts.get('currency') in ('USD','CAD')
            and not facts.get('offer_ambiguous')
            and (facts.get('original_price_state') in ('not_displayed', 'ambiguous')
                 or (not facts.get('original_price_state') and facts.get('status') == 'captured'))
            and facts.get('offer_scope', '').startswith(('main_offer', 'sellers_on_amazon_list:')))


# 定价和资料生成使用相同的 ASIN/子 SKU 范围。仅唯一对应父 ASIN 的子项能复用父级回执。
def latest_capture(db, listing_id, product, variant):
    asin = variant.get('asin')
    children = product.get('variants') or []
    scopes = [variant['sku'] if children else '']
    if children and product.get('asin') == asin and sum(v.get('asin') == asin for v in children) == 1:
        scopes.append('')
    marks = ','.join('?' for _ in scopes)
    return db.execute(f"""SELECT data_json FROM source_captures WHERE listing_id=? AND asin=?
        AND variant_sku IN ({marks}) ORDER BY captured_at DESC,id DESC LIMIT 1""",
        (listing_id, asin, *scopes)).fetchone()


def display_shipping(db, basis):
    """为旧批次补充只读运费展示，按同商品、同 ASIN、同子 SKU 的最新回执匹配，不改售价或数据库。"""
    from .prelisting import money
    items = [item for item in basis['items'] if item.get('source') in ('Amazon', 'Amazon_CA')
             and any('shipping_fee' not in variant for variant in item['variants'])]
    ids = list(dict.fromkeys(item['listing_id'] for item in items))
    if not ids:
        return
    marks = ','.join('?' for _ in ids)
    captures = {}
    for row in db.execute(f'''SELECT listing_id,variant_sku,asin,data_json FROM (
        SELECT listing_id,variant_sku,asin,data_json,
            ROW_NUMBER() OVER (PARTITION BY listing_id,variant_sku,asin ORDER BY captured_at DESC,id DESC) AS position
        FROM source_captures WHERE listing_id IN ({marks})
    ) recent WHERE position=1''', ids):
        captures[(row['listing_id'], row['variant_sku'], row['asin'])] = json.loads(row['data_json'])
    for item in items:
        market = source_market(item['source'])
        currency = market_config(market)['currency']
        for variant in item['variants']:
            if 'shipping_fee' in variant:
                continue
            variant['shipping_fee'] = None
            facts = captures.get((item['listing_id'], variant['sku'], variant.get('asin')))
            if facts is None and item.get('asin') == variant.get('asin') and sum(v.get('asin') == variant.get('asin') for v in item['variants']) == 1:
                facts = captures.get((item['listing_id'], '', variant.get('asin')))
            if not facts or facts.get('currency') != currency or facts.get('offer_ambiguous') or not location_matches(facts.get('delivery_location'), market):
                continue
            try:
                variant['shipping_fee'] = f"{money(facts.get('shipping'), zero=True):.2f}"
                variant['currency'] = currency
            except (ValueError, InvalidOperation):
                pass


# 按变体身份读取最近报价，返回计价依据、目标售价及缺价或需补采的原因。
def price_plan(db, listing_id, product, variant, multiplier):
    from .prelisting import money
    market=source_market(product['source'])
    config=market_config(market)
    asin = variant.get('asin')
    child = bool(product.get('variants'))
    sku = variant['sku'] if child else ''
    result = dict(base=None, landed=None, original=None, price=None, source_price=None, shipping_fee=None,
                  currency=config['currency'], error='',
                  price_basis=PRICE_RULE, capture_required=False,
                  capture_sku=sku)
    try:
        if not asin or not re.fullmatch('[A-Z0-9]{10}', asin):
            raise ValueError('缺少明确的 Amazon ASIN，无法采集原价')
        capture = latest_capture(db, listing_id, product, variant)
        facts = usable_quote(json.loads(capture[0]) if capture else variant.get('source_facts') or {})
        if facts.get('asin') and facts['asin'] != asin:
            raise ValueError('来源 ASIN 与当前商品不一致，请重新采集')
        if capture and not location_matches(facts.get('delivery_location'),market):
            raise ValueError(f'来源配送地区尚未核验为 {config["postal_code"]}，请重新采集')
        if facts.get('currency') not in (None, '', config['currency']) or facts.get('offer_ambiguous'):
            raise ValueError('来源报价币种或报价归属异常，请重新采集')
        try:
            result['source_price'] = f"{money(facts.get('price')):.2f}"
        except (ValueError, InvalidOperation):
            pass
        # 运费是独立来源事实，零运费也必须有明确证据；缺失不能显示为免运费。
        shipping = None
        try:
            shipping = money(facts.get('shipping'), zero=True)
            result['shipping_fee'] = f'{shipping:.2f}'
        except (ValueError, InvalidOperation):
            pass
        # 使用现价作为依据时保留独立的价格来源标识，以便运营区分确有划线价与仅取得当前售价。
        ordinary = regular_price_basis(facts)
        if facts.get('original_price') in (None, '') and not ordinary:
            raise ValueError('缺少来源采集原价，请采集卖家与报价后重新计算')
        original = money(facts.get('price') if ordinary else facts['original_price'])
        base = original + (shipping or Decimal(0))
        final = selling_price(base, multiplier)
        money(final)
        result.update(base=f'{base:.2f}', original=f'{original:.2f}', price=f'{final:.2f}')
        if ordinary:
            result.update(original=None, price_basis=ORDINARY_PRICE_RULE)
        # 展示普通售价的到手价，和按参考价计算的基准分别保留。
        if shipping is not None and result['source_price'] is not None:
            landed = money(facts['price']) + shipping
            result['landed'] = f'{landed:.2f}'
    except (ValueError, InvalidOperation) as exc:
        result.update(error=str(exc), capture_required=bool(asin and re.fullmatch('[A-Z0-9]{10}', asin)))
    return result

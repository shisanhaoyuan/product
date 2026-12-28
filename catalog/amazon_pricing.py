# 按独立 SKU 当前已核验的履约报价计算预上架价格。
# 来源价格和目标售价分别保存。
"""Amazon prelisting uses the current verified fulfillment quote."""
from .amazon_markets import source_market, market_config, location_matches
from .source_prices import FULFILLMENT_QUOTE_KEYS, valid_price
import json
import re
from decimal import ROUND_FLOOR, Decimal, InvalidOperation

PRICE_RULE = 'amazon_captured_original_v2'
ORDINARY_PRICE_RULE = 'amazon_regular_no_reference_v2'
FULFILLMENT_PRICE_RULE = 'amazon_fulfillment_offer_v1'
LEGACY_OFFER_ERROR = '旧记录未区分 FBA/FBM，需重新采集；不采用历史价或划线价'
LEGACY_OFFER_WARNING = '旧记录未区分 FBA/FBM，请核对当前上架价；如需自动计价可重新采集'


def unknown_shipper(message):
    return bool(re.fullmatch(r'(?:已取得商品价格，)?无法识别发货方(?:（FBA/FBM）)?(?:，请重新采集)?', message or ''))


def legacy_offer(variant):
    # Frozen drafts predate the explicit flag. Match only the old classification error.
    return variant.get('legacy_offer') is True or variant.get('error') == LEGACY_OFFER_ERROR


def display_legacy_offers(item):
    """Move the old per-SKU classification error to warnings on the display copy only."""
    if item.get('source') not in ('Amazon', 'Amazon_CA'):
        return
    old = set()
    for variant in item['variants']:
        if unknown_shipper(variant.get('error')):
            old.add(f"{variant['sku']}：{variant['error']}")
            variant.update(error='', capture_required=False, price_reason='发货方未知，请核对上架价')
            item.setdefault('warnings', []).append(f"{variant['sku']}：{variant['price_reason']}")
        elif variant.get('error') == LEGACY_OFFER_ERROR:
            old.add(f"{variant['sku']}：{LEGACY_OFFER_ERROR}")
            variant.update(legacy_offer=True, error='', price_reason=LEGACY_OFFER_WARNING, capture_required=False)
            item.setdefault('warnings', []).append(f"{variant['sku']}：{LEGACY_OFFER_WARNING}")
    if old:
        item['errors'] = [error for error in item['errors'] if error not in old]
        if not item['errors']:
            item['status'] = 'ready'


# 将来源计价基数乘倍率，向下取整后加 0.99 作为自动售价。
def selling_price(basis, multiplier):
    """Automatic Amazon prices keep the multiplied dollar part and end in .99."""
    return (basis * multiplier).to_integral_value(rounding=ROUND_FLOOR) + Decimal('.99')


def purchase_cost(facts, market, asin):
    """Read a single current catalog quote, never the editable Walmart price."""
    from .giga_presentation import money, number
    if (not asin or facts.get('asin') not in (None, '', asin) or facts.get('offer_ambiguous')
            or facts.get('currency') != market_config(market)['currency']
            or facts.get('status') in ('verification_required', 'browser_required')):
        return None
    kind = facts.get('price_source')
    if kind == 'KEEPA_NEW':
        total = facts.get('selected_price')
        if valid_price(total):
            return Decimal(str(total)), 'Keepa 含运费'
        return None
    if kind not in ('FBA', 'FBM') or facts.get('unavailable'):
        return None
    item = facts.get(kind.lower() + '_price')
    fee = number(facts.get(kind.lower() + '_shipping'))
    if fee is None:
        fee = number(facts.get('shipping'))
    label = '运费'
    if fee is None and kind == 'FBA' and facts.get('web_adjustment') == 7:
        fee, label = Decimal(7), '固定加价'
    if not valid_price(item) or fee is None or fee > 10000000:
        return None
    item = Decimal(str(item))
    return item + fee, f'{kind} {money(item)} + {label} {money(fee)}'


def purchase_price(item, source):
    if source in ('Amazon', 'Amazon_CA'):
        cost = purchase_cost(item.get('source_facts') or {}, source_market(source), item.get('asin'))
        if cost:
            return f'{cost[0]:.2f}'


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
def latest_capture(db, listing_id, product, variant, *, web_only=False):
    asin = variant.get('asin')
    children = product.get('variants') or []
    scopes = [variant['sku'] if children else '']
    if children and product.get('asin') == asin and sum(v.get('asin') == asin for v in children) == 1:
        scopes.append('')
    marks = ','.join('?' for _ in scopes)
    # 只查图文时跳过 Keepa 巡价回执，定价仍严格取最新记录。
    condition = ''
    if web_only:
        from .database import is_postgres, stored_jsonb
        method = f"{stored_jsonb('data_json')}->>'method'" if is_postgres(db) else "json_extract(data_json,'$.method')"
        condition = f"AND COALESCE({method},'') <> 'keepa'"
    return db.execute(f"""SELECT data_json FROM source_captures WHERE listing_id=? AND asin=?
        AND variant_sku IN ({marks}) {condition} ORDER BY captured_at DESC,id DESC LIMIT 1""",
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
        if capture and facts.get('method') == 'keepa':
            from .keepa import matches
            if not matches(facts, market) or facts.get('asin') != asin:
                raise ValueError('Keepa 站点或报价依据未核实')
            result['keepa'] = facts['keepa']
        elif capture and not location_matches(facts.get('delivery_location'),market):
            raise ValueError(f'来源配送地区尚未核验为 {config["postal_code"]}，请重新采集')
        if facts.get('currency') not in (None, '', config['currency']) or facts.get('offer_ambiguous'):
            raise ValueError('来源报价币种或报价归属异常，请重新采集')
        if facts.get('stock') in ('0', '10') and facts.get('method') != 'keepa':
            result['web_stock'] = facts['stock']
        if facts.get('offers_need_browser'):
            raise ValueError('报价列表尚未加载完整，请重新采集')
        if facts.get('price_source') in (None, ''):
            if not valid_price(facts.get('price')):
                from .listing_price_review import MISSING
                raise ValueError(MISSING)
            # The ordinary quote identifies an old record, never a price to copy or multiply.
            result.update(legacy_offer=True, price_source='NONE', selected_price=None,
                          price_reason=LEGACY_OFFER_WARNING)
            return result
        result.update({key: facts.get(key) for key in FULFILLMENT_QUOTE_KEYS})
        kind = result['price_source']
        if kind == 'KEEPA_NEW' and 'keepa' in result:
            # NEW is already landed. No separate item, carrier fee or fulfillment class.
            base = money(result['selected_price'])
            final = money(selling_price(base, multiplier))
            result.update(base=f'{base:.2f}', landed=f'{base:.2f}', price=f'{final:.2f}',
                          price_basis='amazon_keepa_new_landed')
            return result
        if kind not in ('FBM', 'FBA') or not valid_price(result['selected_price']):
            result.update(price_source='NONE', selected_price=None,
                          price_reason=facts.get('price_reason') or '无已核验的履约报价')
            raise ValueError(result['price_reason'] + '，请重新采集')
        base = money(result['selected_price'])
        item = money(result['fbm_price'] if kind == 'FBM' else result['fba_price'])
        if result.get('web_adjustment') is not None:
            fee = money(result['web_adjustment'], zero=True)
            if fee != (7 if kind == 'FBA' else 0) or base != item + fee:
                raise ValueError('首页普通价与固定加价不一致，请重新采集')
        else:
            # Keepa Offers and captures predating the homepage policy use actual shipping.
            fee = money(result['fbm_shipping'] if kind == 'FBM' else result['fba_shipping'], zero=True)
            if base != item + fee:
                raise ValueError('选用报价与商品价及运费不一致，请重新采集')
        final = money(selling_price(base, multiplier))
        result.update(base=f'{base:.2f}', landed=f'{base:.2f}', price=f'{final:.2f}',
                      source_price=f'{item:.2f}', shipping_fee=f'{fee:.2f}', price_basis=FULFILLMENT_PRICE_RULE)
    except (ValueError, InvalidOperation) as exc:
        result.update(selected_price=None, price_source='NONE', price_reason=str(exc),
                      error=str(exc), capture_required=bool(asin and re.fullmatch('[A-Z0-9]{10}', asin)))
    return result

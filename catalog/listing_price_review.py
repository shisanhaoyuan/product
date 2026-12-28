"""Human acknowledgement of missing Amazon source price, scoped to one listing price."""
import json
from decimal import Decimal, InvalidOperation

from .prelisting import fingerprint

ACTION = 'verify_source_price'
MISSING = '缺少来源采集原价，请采集卖家与报价后重新计算'


def eligible(item, variant):
    return item.get('source') in ('Amazon', 'Amazon_CA') and variant.get('price') is None and variant.get('error') == MISSING


def review_key(basis, item, variant, row):
    try:
        price = Decimal(str(row.get('orderable', {}).get('price')))
        if not price.is_finite() or price <= 0:
            return ''
    except (ValueError, InvalidOperation):
        return ''
    return fingerprint(dict(store_id=basis['store']['id'], brand=basis['brand'],
        listing_id=row['listing_id'], source_sku=row['source_sku'], platform_sku=row['platform_sku'],
        # A Keepa fill on a sibling advances the product digest only. A full
        # source refresh discards this anchor; the variant and price always bind the review.
        source_digest=item.get('price_review_digest', item['source_digest']),
        variant=variant, price=str(price.normalize())))


def reviews(db, doc):
    basis=json.loads(doc['basis_json'])
    entries={v['platform_sku']:(i,v) for i in basis['items'] for v in i['variants']}
    rows={r['platform_sku']:r for r in json.loads(doc['rows_json'])}
    result={}
    for event in db.execute('SELECT actor_id,at,details_json FROM walmart_listing_events WHERE batch_id=? AND action=? ORDER BY at DESC,id DESC',
                            (doc['batch_id'],ACTION)):
        data=json.loads(event['details_json']);sku=data.get('platform_sku')
        if sku in result or sku not in rows or sku not in entries:
            continue
        item,variant=entries[sku]
        manual_cost = data.get('method') == 'manual_cost' and item.get('source') in ('Amazon','Amazon_CA')
        if (manual_cost or eligible(item,variant)) and data.get('key') == review_key(basis,item,variant,rows[sku]):
            result[sku]=dict(at=event['at'],actor_id=event['actor_id'],price=data['price'],
                **{k:data[k] for k in ('original_price','shipping_fee','multiplier','method') if k in data})
    return result


def apply_costs(basis, rows, previous, latest, costs):
    """仅在本批草稿计价；采集原文与商品库报价保持可追溯。"""
    from fastapi import HTTPException
    from .amazon_pricing import selling_price
    from .prelisting import money
    from .listing_prices import fill_msrp, suggested_msrp
    from .walmart_publishing import DRAFT_EDITABLE

    variants = {v['platform_sku']: (item, v) for item in basis['items']
                if item.get('source') in ('Amazon', 'Amazon_CA') for v in item['variants']}
    if not costs.keys() <= variants.keys() or not costs.keys() <= previous.keys():
        raise HTTPException(422, '请仅修改本批次亚马逊商品的来源价格')
    multiplier = money(basis['multiplier'])
    for row in rows:
        sku = row['platform_sku']
        if sku not in costs:
            continue
        if latest.get(sku, {}).get('status', 'unsubmitted') not in DRAFT_EDITABLE:
            raise HTTPException(409, '已发布商品不能通过预上架草稿改价')
        item, variant = variants[sku]
        cost = costs[sku]
        try:
            price = money(selling_price(cost.original_price + cost.shipping_fee, multiplier))
        except ValueError as exc:
            raise HTTPException(422, f'{sku} 计算售价无效：{exc}') from None
        orderable = row['orderable']
        old = previous[sku]['orderable']
        orderable['price'] = float(price)
        if (orderable.get('msrp') == old.get('msrp') and old.get('msrp') is not None
                and str(old['msrp']) == str(suggested_msrp(old.get('price')))):
            orderable.pop('msrp', None)
        fill_msrp(orderable)
        yield dict(key=review_key(basis,item,variant,row), platform_sku=sku, source_sku=row['source_sku'],
                   store_id=basis['store']['id'], price=orderable['price'], method='manual_cost',
                   original_price=str(cost.original_price), shipping_fee=str(cost.shipping_fee),
                   multiplier=str(multiplier))

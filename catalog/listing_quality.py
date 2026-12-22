"""Read-only Walmart US/CA Listing Quality. The bound store session selects the market."""
import re

from .walmart_client import WalmartError

BASE = '/v3/insights/items/listingQuality'
LIMIT = 200
SCORE_TYPES = {
    'contentdiscoverability': 'content', 'contentanddiscoverability': 'content',
    'offer': 'offer', 'ratingreviews': 'reviews', 'ratingandreviews': 'reviews',
    'pricecompetitiveness': 'price', 'publishedandinstock': 'stock', 'shippingspeed': 'shipping',
}
OFFER_FIELDS = {
    'price': '价格竞争力', 'shippingSpeed': '配送时效', 'publishAndTransactable': '发布与库存',
    'fastShippingSpeed': '快速配送', 'freeShippingSpeed': '免费配送',
}


def text(value):
    return value.strip()[:1000] if isinstance(value, str) else ''


def score(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if 0 <= number <= 100 else None
    except (TypeError, ValueError, OverflowError):
        return None


def records(value):
    return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def obj(value):
    return value if isinstance(value, dict) else {}


def issues(details):
    content = obj(details.get('contentAndDiscoverability'))
    for attr in records(content.get('issues')):
        field = text(attr.get('attributeName')) or '商品内容'
        reasons = list(records(attr.get('issues')))
        if not reasons and re.fullmatch('[1-9][0-9]*', str(attr.get('issueCount', ''))):
            reasons = [{}]
        for reason in reasons:
            yield dict(field=field, code=text(reason.get('title')) or '内容问题',
                       message=text(reason.get('value')), editable=attr.get('isEditable') is True)
    offer = obj(details.get('offer'))
    for key, label in OFFER_FIELDS.items():
        detail = obj(offer.get(key))
        if str(detail.get('totalIssue')) == '0':
            continue
        title = text(detail.get('issueTitle'))
        message = text(detail.get('issueDesc')) or text(detail.get('additionalDes'))
        if title or message or detail.get('totalIssue'):
            yield dict(field=label, code=title or '报价问题', message=message, editable=False)


def item(row):
    sku = text(row.get('sku'))
    if not sku:
        raise WalmartError('沃尔玛评分明细缺少 SKU，请稍后重新查询')
    # Walmart's example and schema use different keys.
    quality = obj(row.get('qualityScoreData')) or obj(row.get('qualityScore'))
    scores = {'overall': score(quality.get('score'))}
    for part in records(quality.get('values')):
        key = SCORE_TYPES.get(re.sub('[^a-z]', '', text(part.get('scoreType')).lower()))
        if key:
            scores[key] = score(part.get('scoreValue'))
    return dict(sku=sku, name=text(row.get('productName')), product_type=text(row.get('productType')),
                updated=text(row.get('updatedTimestamp')), scores=scores,
                issues=list(issues(obj(row.get('scoreDetails')))))


def payload(response):
    if response.get('status') not in (None, 'OK', 'SUCCESS') or response.get('errors'):
        raise WalmartError('沃尔玛未返回评分，请核对店铺 Insights 权限后重试')
    return response.get('payload')


def summary(remote, auth):
    data = payload(remote.call('GET', BASE + '/score', auth=auth))
    if not isinstance(data, dict):
        raise WalmartError('沃尔玛未返回店铺评分')
    parts = obj(data.get('score'))
    return dict(overall=score(data.get('listingQuality')), content=score(parts.get('contentScore')),
                offer=score(parts.get('offerScore')), reviews=score(parts.get('ratingReviewScore')),
                price=score(parts.get('competitivePriceScore')), shipping=score(parts.get('shippingScore')),
                stock=score(parts.get('transactibilityScore')))


def query(remote, auth, sku, product_type, max_score, cursor):
    body = {}
    if sku:
        body['query'] = {'field': 'sku', 'value': sku}
    filters = []
    if product_type:
        filters.append(dict(field='productType', op='equals', values=[product_type]))
    if max_score < 100:
        filters.append(dict(field='qualityScorePercentage', op='between', values=[0, max_score]))
    if filters:
        body['filters'] = filters
    params = {'limit': LIMIT}
    if cursor:
        params['nextCursor'] = cursor
    result = remote.call('POST', BASE + '/items', auth=auth, params=params, json=body)
    rows = payload(result)
    following = result.get('nextCursor') or ''
    if (not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows)
            or not isinstance(following, str) or len(following) > 8192):
        raise WalmartError('沃尔玛评分分页格式异常，请稍后重试')
    total = str(result.get('totalItems', ''))
    total = int(total) if re.fullmatch('[0-9]{1,12}', total) else None
    items = [item(r) for r in rows]
    if sku and any(i['sku'] != sku for i in items):
        raise WalmartError('沃尔玛返回的 SKU 与查询不一致，请核对大小写')
    if not rows or (not cursor and total is not None and total <= len(items)):
        following = ''
    elif following and following == cursor:
        raise WalmartError('沃尔玛重复返回同一分页，已停止读取')
    return dict(items=items, total=total, cursor=following)

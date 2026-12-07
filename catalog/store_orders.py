"""按店铺授权查询沃尔玛采购订单，仅将运营页面使用的订单字段返回给客户端。"""
import hmac
import json
from datetime import timedelta
from urllib.parse import parse_qsl

from fastapi import HTTPException

from .store_performance import count_units, records
from .walmart_client import WalmartError


def order_page(remote, binding, channel, days, end, sku, cursor):
    """按固定时间窗口读取一个履约渠道的一页，翻页仅使用平台游标中的分页参数。"""
    params = dict(shipNodeType=channel, limit=25, createdStartDate=(end - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ'),
                  createdEndDate=end.strftime('%Y-%m-%dT%H:%M:%SZ'))
    if remote.marketplace == 'CA':
        params.update(sortBy='orderDate', sortOrder='desc')
    else:
        params['replacementInfo'] = 'true'
    if sku:
        params['sku'] = sku
    params_for_signature = params.copy()
    cursor_key = binding['encrypted_credentials']
    if isinstance(cursor_key, str):
        cursor_key = cursor_key.encode()

    def signature(token):
        """将平台游标与店铺绑定版本和筛选条件关联，防止翻页时串店。"""
        data = json.dumps([binding['store_id'], binding['revision'], params_for_signature, token],
                          ensure_ascii=False).encode()
        return hmac.digest(cursor_key, data, 'sha256').hex()

    token = ''
    if cursor:
        digest, _, token = cursor.partition('.')
        if not token or not digest.isascii() or not hmac.compare_digest(digest, signature(token)):
            raise HTTPException(422, '订单分页已失效，请重新查询该店铺')
        fields = dict(parse_qsl(token.lstrip('?'), keep_blank_values=True))
        if token.startswith('?') or 'cursor' in fields or 'offset' in fields:
            params = {**fields, **params}
        else:
            params['cursor'] = token
    params['productInfo'] = 'true'
    raw = remote.call('GET', '/v3/orders', headers={'WM_GLOBAL_VERSION': '3.1'}, params=params)
    try:
        page = raw['list']
        meta = page['meta']
        total = count_units(meta['totalCount']) if meta.get('totalCount') is not None else None
        orders = [] if total == 0 else records(page['elements']['order'])
        items = [order_summary(order) for order in orders]
        next_cursor = meta.get('nextCursor') or ''
        if not isinstance(next_cursor, str) or (token and next_cursor == token):
            raise WalmartError('沃尔玛返回重复或无效的订单分页游标')
    except (KeyError, TypeError, AttributeError):
        raise WalmartError('沃尔玛返回的订单明细不完整，请刷新重试') from None
    return dict(items=items, total=total, cursor=(signature(next_cursor) + '.' + next_cursor) if next_cursor else '', as_of=params['createdEndDate'])


def order_summary(order):
    """保留同一采购订单下各 SKU 及每种履约状态的件数，包括待发货和取消的部分。"""
    from .store_items import primary_image
    lines = []
    for line in records(order['orderLines']['orderLine']):
        statuses = [dict(name=s['status'], quantity=count_units(s['statusQuantity']['amount']))
                    for s in records(line['orderLineStatuses']['orderLineStatus'])]
        image = primary_image(line['item'])
        lines.append(dict(image=image, image_source='walmart' if image else '', number=str(line['lineNumber']), sku=line['item']['sku'], name=line['item'].get('productName') or '',
                          quantity=count_units(line['orderLineQuantity']['amount']), statuses=statuses))
    if not lines or not order.get('purchaseOrderId'):
        raise WalmartError('沃尔玛返回的订单缺少采购单号或商品明细')
    return dict(id=str(order['purchaseOrderId']), date=order['orderDate'], lines=lines)

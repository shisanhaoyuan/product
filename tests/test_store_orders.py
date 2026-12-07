"""真实页面路由配合模拟平台，验证店铺、游标归属及明细口径。"""
import httpx
import pytest
from catalog.walmart_publishing_client import WalmartPublishingClient
from test_store_items import ca_offers, offers, vault


@pytest.mark.parametrize(('fixture', 'market'), [('offers', 'us'), ('ca_offers', 'ca')])
def test_orders_include_unshipped_and_split_lines_and_scope_paging(request, fixture, market):
    client, remote, sid, _ = request.getfixturevalue(fixture)
    url = f'/api/store-items/{sid}/orders'
    queries = []

    def transport(req):
        if req.url.path != '/v3/orders':
            return remote.handler(req)
        assert req.method == 'GET' and req.headers['WM_MARKET'] == market
        params = dict(req.url.params)
        queries.append(params)
        if 'cursor' in params:
            assert params['cursor'] == 'next' and params['poIndex'] == '25'
            return httpx.Response(200, json={'list': {'meta': {'totalCount': 0}}})
        assert params['productInfo'] == 'true'
        lines = [dict(lineNumber='1', item=dict(sku='MY12ABC', productName='Chair', imageUrl='https://example.com/chair.jpg'),
                      orderLineQuantity={'amount': '3'}, orderLineStatuses={'orderLineStatus': [
                          dict(status='Created', statusQuantity={'amount': '2'}),
                          dict(status='Shipped', statusQuantity={'amount': '1'})]})]
        data = dict(purchaseOrderId='PO-100', orderDate=1767239226518, customerEmailId='private@example.com',
                    shippingInfo={'phone': 'private'}, orderLines=dict(orderLine=lines))
        return httpx.Response(200, json={'list': {'meta': {'nextCursor': '?poIndex=25&cursor=next', 'totalCount': 26},
                                                   'elements': {'order': [data]}}})

    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(transport))
    query = dict(channel='WFSFulfilled', sku='MY12ABC')
    response = client.get(url, params=query)
    assert response.status_code == 200, response.text
    first = response.json()
    assert first['total'] == 26 and 'private' not in response.text
    assert first['items'][0]['lines'][0] == dict(number='1', sku='MY12ABC', name='Chair', quantity=3, image='https://example.com/chair.jpg', image_source='walmart',
        statuses=[dict(name='Created', quantity=2), dict(name='Shipped', quantity=1)])
    assert client.get(url, params=query).json() == first
    assert len(queries) == 1
    assert client.get(url, params=query | {'refresh': True}).status_code == 200
    query.update(as_of=first['as_of'], cursor=first['cursor'])
    assert client.get(url, params=query).json()['items'] == []
    assert queries[-1]['createdStartDate'] == queries[0]['createdStartDate']
    assert queries[0]['sku'] == 'MY12ABC' and queries[1]['shipNodeType'] == 'WFSFulfilled'
    assert client.get(url, params=query | {'channel': 'SellerFulfilled'}).status_code == 422
    assert client.get(url, params=query | {'cursor': 'other'}).status_code == 422
    if market == 'ca':
        assert client.get(url, params={'channel': '3PLFulfilled'}).status_code == 422
    assert len(queries) == 3


def test_order_and_item_use_same_exact_source_image_and_link(ca_offers):
    """同一 SKU 出现在两笔订单和商品库时，按来源站及子 ASIN 匹配，缓存中保留链接。"""
    from catalog.models import ImportBundle
    from test_prelisting import product

    client, remote, sid, _ = ca_offers
    catalog = client.app.state.catalog
    sku = 'MY129S9BKW'
    asin = 'B123456789'
    image = 'https://example.com/variant.jpg'
    listing = product(source='Amazon_CA')
    listing.variants[0].asin = asin
    listing.variants[0].images = [image]
    catalog.ingest(ImportBundle(namespace='ca-test', label='sample', listings=[listing]))
    with catalog.connect() as db:
        db.execute('INSERT INTO platform_skus VALUES(?,?,?,?,?,?)',
                   (sid, 'amazon_ca', '["asin","B123456789"]', '9S9BKW', sku, '2026-12-07'))
    calls = []

    def transport(request):
        if request.url.path == '/v3/items':
            calls.append('items')
            return httpx.Response(200, json={'ItemResponse': [remote.item() | {'sku': sku}], 'totalItems': 1})
        if request.url.path == '/v3/orders':
            calls.append('orders')
            line = dict(lineNumber='1', item=dict(sku=sku), orderLineQuantity={'amount': '1'},
                        orderLineStatuses={'orderLineStatus': []})
            orders = [dict(purchaseOrderId=po, orderDate=0, orderLines={'orderLine': [line]}) for po in ('01', '02')]
            return httpx.Response(200, json={'list': {'meta': {'totalCount': 2}, 'elements': {'order': orders}}})
        return remote.handler(request)

    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(transport))
    base = f'/api/store-items/{sid}'
    for _ in range(2):
        item = client.get(base, params={'sku': sku}).json()['items'][0]
        orders = client.get(base+'/orders?channel=SellerFulfilled').json()['items']
        for row in [item, *(order['lines'][0] for order in orders)]:
            assert row['amazon_url'] == f'https://www.amazon.ca/dp/{asin}?th=1&psc=1'
            assert row['image'] == image and row['image_source'] == 'source'
    assert calls == ['items', 'orders']
    with catalog.connect() as db:
        db.execute('UPDATE walmart_accounts SET revision=revision+1 WHERE store_id=?', (sid,))
    assert client.get(base, params={'sku': sku}).status_code == 200 and calls == ['items', 'orders', 'items']
    with catalog.connect() as db:
        db.execute("UPDATE walmart_accounts SET status='unverified' WHERE store_id=?", (sid,))
    assert client.get(base).status_code == 409


def test_expired_page_and_repeated_platform_scroll_cursor(offers):
    """美站同一个远端滚动游标仍可前进，回到已读取的页只查数据库。"""
    client, remote, sid, _ = offers
    seen = []

    def transport(request):
        if request.url.path == '/v3/items':
            seen.append(request.url.params['nextCursor'])
            item = remote.item() | {'sku': str(len(seen))}
            return httpx.Response(200, json={'ItemResponse': [item], 'nextCursor': 'same'})
        return remote.handler(request)

    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(transport))
    url = f'/api/store-items/{sid}'
    first = client.get(url).json()
    query = {'cursor': 'same', 'page_key': first['next_page_key']}
    second = client.get(url, params=query).json()
    third = client.get(url, params=query | {'page_key': second['next_page_key']}).json()
    assert second['items'][0]['sku'] == '2' and third['items'][0]['sku'] == '3'
    assert client.get(url, params=query).json() == second
    assert seen == ['*', 'same', 'same']
    with client.app.state.catalog.connect() as db:
        db.execute('UPDATE walmart_store_pages SET saved=0')
    assert client.get(url).json()['items'][0]['sku'] == '4'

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


@pytest.mark.parametrize(('fixture', 'expected'), [('offers', True), ('ca_offers', False)])
def test_legacy_growlume_links_in_order_and_item_pages(request, fixture, expected):
    """未导入旧档时，美店已知历史编码在订单重复行及商品页均能还原；加拿大店保持独立。"""
    client, remote, sid, _ = request.getfixturevalue(fixture)
    with client.app.state.catalog.connect() as db:
        db.execute("UPDATE listing_stores SET marketplace_name='MYZ-L-21' WHERE id=?", (sid,))
    suffixes = ['HR5846TH', 'HPN4J5FS', 'F9VBPHTX', 'FRXGFCJG']
    skus = ['Growlume-' + suffix for suffix in suffixes]
    products = [dict(sku=sku, productName='Growlume Sample') for sku in skus]

    def transport(req):
        """模拟平台两种列表和同一变体的第二笔订单。"""
        if req.url.path == '/v3/items':
            return httpx.Response(200, json={'ItemResponse': products})
        if req.url.path == '/v3/orders':
            orders = [dict(purchaseOrderId=str(i), orderDate=0, orderLines={'orderLine': [
                dict(lineNumber='1', item=item, orderLineQuantity={'amount': '1'}, orderLineStatuses={'orderLineStatus': []})]})
                for i, item in enumerate([*products, products[2]])]
            return httpx.Response(200, json={'list': {'meta': {'totalCount': 5}, 'elements': {'order': orders}}})
        return remote.handler(req)

    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(transport))
    base = f'/api/store-items/{sid}'
    items = client.get(base, params={'refresh': True}).json()['items']
    orders = client.get(base + '/orders?channel=SellerFulfilled').json()['items']
    assert len(items) == 4 and len(orders) == 5
    for row in items + [order['lines'][0] for order in orders]:
        url = 'https://www.amazon.com/dp/B0' + row['sku'].split('-')[1] + '?th=1&psc=1'
        assert row.get('amazon_url') == (url if expected else None)


def test_imported_erp_source_prefers_exact_and_skips_ambiguous_rows(offers):
    """验证店铺历史规则、父子精确匹配、冲突留空及其他店铺隔离。"""
    from catalog.models import ImportBundle
    from catalog.store_items import attach_images
    from test_prelisting import product

    client, _, sid, bound = offers
    catalog = client.app.state.catalog
    with catalog.connect() as db:
        store = db.execute('SELECT name FROM listing_stores WHERE id=?', (sid,)).fetchone()[0]
    listings = []
    for i, (brand, shop, suffix, asin) in enumerate([
        ('Old', store, '12345678', 'B012345678'), ('Old', store, '87654321', 'B011111111'),
        ('Old', store, '87654321', 'B022222222'), ('Else', 'Other shop', '12345678', 'B012345678')]):
        row = product(i, store=shop, brand=brand, platform_sku=f'{brand}-PARENT{i:02}')
        row.variants[0].sku = f'{brand}-{suffix}'
        row.variants[0].asin = asin
        listings.append(row)
    catalog.ingest(ImportBundle(namespace='digitemperor', label='Legacy', listings=listings))
    skus = ['Old-12345678', 'Old-87654321', 'Old-PARENT00', 'Old-ABCD1234', 'Else-12345678', 'MY21ABC123']
    items = [dict(sku=sku) for sku in skus]
    with catalog.connect() as db:
        attach_images(db, items, sid, bound['profile']['partnerId'])
    assert [row.get('amazon_url', '').split('/dp/')[-1].split('?')[0] for row in items] == [
        'B012345678', '', listings[0].asin, 'B0ABCD1234', '', '']

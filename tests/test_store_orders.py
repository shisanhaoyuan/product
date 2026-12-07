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
        lines = [dict(lineNumber='1', item=dict(sku='MY12ABC', productName='Chair'),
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
    assert first['items'][0]['lines'][0] == dict(number='1', sku='MY12ABC', name='Chair', quantity=3,
        statuses=[dict(name='Created', quantity=2), dict(name='Shipped', quantity=1)])
    query.update(as_of=first['as_of'], cursor=first['cursor'])
    assert client.get(url, params=query).json()['items'] == []
    assert queries[1]['createdStartDate'] == queries[0]['createdStartDate']
    assert queries[0]['sku'] == 'MY12ABC' and queries[1]['shipNodeType'] == 'WFSFulfilled'
    assert client.get(url, params=query | {'channel': 'SellerFulfilled'}).status_code == 422
    assert client.get(url, params=query | {'cursor': 'other'}).status_code == 422
    if market == 'ca':
        assert client.get(url, params={'channel': '3PLFulfilled'}).status_code == 422
    assert len(queries) == 2

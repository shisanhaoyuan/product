"""从管理页面使用的真实路由核对跨页排序、市场隔离及后台任务重试。"""
import httpx
import pytest

from catalog.walmart_publishing_client import WalmartPublishingClient
from test_store_items import ca_offers, offers, vault


def shipped_line(sku, shipped):
    """一行订单买了多件，只有其中一部分已发货。"""
    return dict(lineNumber='1', item=dict(sku=sku), orderLineStatuses=dict(orderLineStatus=[
        dict(status='Shipped', statusQuantity=dict(amount=str(shipped))),
        dict(status='Cancelled', statusQuantity=dict(amount='2'))]))


@pytest.fixture
def ranking_store(ca_offers):
    client, remote, sid, _ = ca_offers
    calls = []
    fault = {'deny': False}
    def transport(request):
        path = request.url.path
        params = request.url.params
        assert request.headers['WM_MARKET'] == 'ca'
        assert request.headers['WM_GLOBAL_VERSION'] == '3.1'
        if path == '/v3/items':
            more = params['nextCursor'] == '*'
            skus = [f'MY{i:03d}' for i in range(50)] if more else ['MY999']
            return httpx.Response(200, json=dict(ItemResponse=[remote.item() | {'sku': s} for s in skus],
                                                 nextCursor='next' if more else None, totalItems=51))
        if path == '/v3/orders':
            calls.append(path)
            if fault['deny']:
                return httpx.Response(403)
            cursor = None
            if params['shipNodeType'] == 'WFSFulfilled':
                sku, po, count = 'MY999', 'wfs', 5
            elif params.get('cursor') == 'next':
                sku, po, count = 'MY999', 'po2', 2
            else:
                sku, po, count, cursor = 'MY001', 'po1', 4, '?cursor=next'
            order = dict(purchaseOrderId=po, orderLines=dict(orderLine=[shipped_line(sku, count)]))
            return httpx.Response(200, json={'list': dict(meta=dict(nextCursor=cursor), elements=dict(order=[order]))})
        if path == '/v3/orders/po9':
            return httpx.Response(200, json={'order': dict(purchaseOrderId='po9',
                                  orderLines=dict(orderLine=[shipped_line('MY999', 4)]))})
        if path == '/v3/returns':
            calls.append(path)
            rows = [dict(returnOrderLineNumber='1', item={}, purchaseOrderId='po9', purchaseOrderLineNumber=1,
                         status='COMPLETED', quantity=dict(measurementValue=4), refundedQty=2),
                    dict(returnOrderLineNumber='2', item=dict(sku='MY001'), status='CANCELLED',
                         quantity=dict(amount='10'), refundedQty=0)]
            if params.get('isWFSEnabled'):
                rows.append(dict(returnOrderLineNumber='3', item=dict(sku='MY002'), status='RETURN_INVOICED',
                                 quantity=dict(amount='1')))
            return httpx.Response(200, json=dict(meta={}, returnOrders=[dict(returnOrderId='r1',returnOrderLines=rows)]))
        return remote.handler(request)
    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(transport))
    return client, f'/api/store-items/{sid}/ranking', calls, fault


def test_entire_store_sorted_before_paging_and_exact_sku_filter(ranking_store):
    client, url, calls, _ = ranking_store
    params = {'metric': 'sales'}
    assert client.get(url, params=params).json()['state'] == 'loading'
    first = client.get(url, params=params).json()
    assert first['state'] == 'ready' and first['total'] == 51 and first['cursor'] == '2'
    assert [(i['sku'], i['units']) for i in first['items'][:2]] == [('MY999', 7), ('MY001', 4)]
    low = client.get(url, params=dict(metric='sales', direction='asc', page=2)).json()
    assert low['items'][0]['sku'] == 'MY999' and not low['cursor']
    exact = client.get(url, params=dict(metric='sales', sku='MY000')).json()
    assert exact['total'] == 1 and exact['items'][0]['units'] == 0
    assert calls == ['/v3/orders'] * 3


def test_returns_distinguish_requests_cancellations_and_unknown_refunds(ranking_store):
    client, url, calls, _ = ranking_store
    assert client.get(url, params={'metric':'returns'}).json()['state'] == 'loading'
    first = client.get(url, params={'metric':'returns'}).json()['items']
    assert [(r['sku'], r['units'], r['refunded']) for r in first[:2]] == [('MY999',4,2), ('MY002',1,None)]
    low = client.get(url, params=dict(metric='refunds',direction='asc',page=2)).json()
    assert low['items'][0]['sku'] == 'MY002'
    assert calls == ['/v3/returns'] * 2


def test_failure_visible_and_refresh_retries_without_partial_zeroes(ranking_store):
    client, url, _, fault = ranking_store
    fault['deny'] = True
    client.get(url, params={'metric':'sales'})
    result = client.get(url, params={'metric':'sales'}).json()
    assert result['state'] == 'failed' and '授权' in result['message'] and 'items' not in result
    fault['deny'] = False
    assert client.get(url, params=dict(metric='sales', refresh=True)).json()['state'] == 'loading'
    assert client.get(url, params={'metric':'sales'}).json()['total'] == 51


@pytest.mark.parametrize('reported', [4, None])
def test_us_ranking_accepts_same_cursor_across_distinct_pages(offers, reported):
    """美站服务端滚动游标可以不变；验证第 3 页商品也参加全店销量排序。"""
    client, remote, sid, _ = offers
    cursors = []
    pages = [['A', 'B'], ['B', 'C'], ['D'], []]

    def transport(request):
        if request.url.path == '/v3/items':
            assert request.headers['WM_MARKET'] == 'us'
            assert request.url.params['limit'] == '200'
            skus = pages[len(cursors)]
            cursors.append(request.url.params['nextCursor'])
            result = {'ItemResponse': [remote.item() | {'sku': sku} for sku in skus], 'nextCursor': 'scroll'}
            if reported is not None:
                result['totalItems'] = reported
            return httpx.Response(200, json=result)
        if request.url.path == '/v3/orders':
            order = dict(purchaseOrderId='po-d', orderLines={'orderLine': [shipped_line('D', 9)]})
            return httpx.Response(200, json={'list': {'meta': {}, 'elements': {'order': [order]}}})
        return remote.handler(request)

    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(transport))
    url = f'/api/store-items/{sid}/ranking?metric=sales'
    assert client.get(url).json()['state'] == 'loading'
    result = client.get(url).json()
    assert result['state'] == 'ready' and result['total'] == 4
    assert [(row['sku'], row['units']) for row in result['items']] == [('D', 9), ('A', 0), ('B', 0), ('C', 0)]
    assert cursors == ['*', 'scroll', 'scroll'] + ([] if reported else ['scroll'])


@pytest.mark.parametrize('last_skus, cursor', [(['A'], 'same'), ([], 'same'), (['B'], None)])
def test_incomplete_catalog_rejected(last_skus, cursor):
    """原地重复、空页或提前终止时不能把残缺快照发布为完整排行。"""
    from types import SimpleNamespace
    from catalog.store_performance import store_catalog
    from catalog.walmart_client import WalmartError

    pages = iter([{'ItemResponse': [{'sku': 'A'}], 'nextCursor': 'same', 'totalItems': '3'},
                  {'ItemResponse': [{'sku': s} for s in last_skus], 'nextCursor': cursor}])
    with pytest.raises(WalmartError, match='平台报告 3 个'):
        store_catalog(SimpleNamespace(marketplace='US', items=lambda _, limit: next(pages)), lambda: None)


@pytest.mark.parametrize('metric', ['sales', 'returns', 'refunds'])
def test_open_sort_restarts_cached_failure_and_reuses_ready_result(ranking_store, metric):
    """带上旧版失败记录进入排行时重算一次，成功后切换排序继续使用同一快照。"""
    client, url, calls, _ = ranking_store
    params = dict(metric=metric)
    client.get(url, params=params)
    with client.app.state.catalog.connect() as db:
        db.execute("UPDATE walmart_store_rankings SET state='failed', message=?",
                   ('读取店铺商品失败：沃尔玛返回重复的商品分页游标，请重新查询',))
    calls.clear()
    assert client.get(url, params=params).json()['state'] == 'failed'
    assert not calls
    assert client.get(url, params={**params, 'retry_failed': True}).json()['state'] == 'loading'
    assert calls
    calls.clear()
    assert client.get(url, params=params).json()['total'] == 51
    assert client.get(url, params={**params, 'retry_failed': True, 'direction': 'asc'}).json()['state'] == 'ready'
    assert not calls

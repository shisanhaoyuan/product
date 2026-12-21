import json

import httpx
import pytest
from fastapi.testclient import TestClient

from catalog.models import ImportBundle
from test_auth import ORIGIN, PASSWORD, login, team
from test_prelisting import product


DAY = '2026-11-01'
CHECK = '/api/admin/order-integration/check?order_date=' + DAY
KEY = 'local-test-only-' * 3


def test_order_check_is_private_and_read_only(team, monkeypatch):
    monkeypatch.setenv('ORDER_API_BASE', 'https://orders.example.test/')
    monkeypatch.setenv('ORDER_API_KEY', KEY)
    calls = []

    async def send(client, request, **kwargs):
        calls.append(request)
        assert request.method == 'GET'
        assert str(request.url) == f'https://orders.example.test/api/integration/orders?startDate={DAY}&endDate={DAY}'
        assert request.headers['X-API-Key'] == KEY
        assert 'cookie' not in request.headers
        assert not client.follow_redirects
        row = dict(orderDate=DAY, shopName='Test shop', walmartSku='SKU1',
                   purchaseUrl=None, recipientName='Private name')
        return httpx.Response(200, json={'total': 2, 'rows': [
            row, dict(row, walmartSku=' ', purchaseUrl='https://example.test/product')]})

    monkeypatch.setattr(httpx.AsyncClient, 'send', send)
    assert TestClient(team, base_url=ORIGIN).get(CHECK).status_code == 401
    assert login(team)[0].get(CHECK).status_code == 403
    assert not calls
    team.state.auth.create_user('manager', PASSWORD, temporary=False, catalog_admin=True)
    client, _ = login(team, 'manager')
    response = client.get(CHECK)
    assert len(calls) == 1
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == dict(order_date=DAY, total=2, shops=1, rows_with_sku=1,
                                   rows_with_purchase_url=1)


def test_order_check_rejects_unsafe_target_and_bad_responses(team, monkeypatch):
    team.state.auth.create_user('manager', PASSWORD, temporary=False, catalog_admin=True)
    client, _ = login(team, 'manager')
    monkeypatch.setenv('ORDER_API_KEY', KEY)
    monkeypatch.setenv('ORDER_API_BASE', 'http://orders.example.test')

    async def send(client, request, **kwargs):
        return upstream

    monkeypatch.setattr(httpx.AsyncClient, 'send', send)
    assert client.get(CHECK).status_code == 503
    monkeypatch.setenv('ORDER_API_BASE', 'http://127.0.0.1:3000')
    for upstream in [
        httpx.Response(401, text='private error'),
        httpx.Response(302, headers={'Location': 'https://other.example.test'}),
        httpx.Response(200, json={'total': 1, 'rows': []}),
        httpx.Response(200, json={'total': 1, 'rows': [{'orderDate': DAY, 'recipientName': 'private'}]}),
    ]:
        response = client.get(CHECK)
        assert response.status_code == 502
        assert 'private' not in response.text


LINKS = '/api/admin/order-integration/purchase-links?order_date=' + DAY
URL = 'https://www.amazon.ca/dp/B099999999?th=1&psc=1'


@pytest.fixture
def purchase(team, monkeypatch):
    monkeypatch.setenv('ORDER_API_BASE', 'https://orders.example.test')
    monkeypatch.setenv('ORDER_API_KEY', KEY)
    monkeypatch.setenv('ORDER_API_WRITE_ENABLED', '1')
    team.state.auth.create_user('manager', PASSWORD, temporary=False, catalog_admin=True)
    client, _ = login(team, 'manager')
    catalog = team.state.catalog
    listing = product(1, source='Amazon_CA')
    listing.variants[0].asin = 'B099999999'
    catalog.ingest(ImportBundle(namespace='ca-test', label='test', listings=[listing]))
    with catalog.connect() as db:
        sid = db.execute("SELECT id FROM listing_stores WHERE name='MYZ-L-17'").fetchone()[0]
        for sku, asin in [('MY12V2BH66', 'B099999999'), ('MY17A12BC4', 'B088888888')]:
            db.execute('INSERT INTO platform_skus VALUES(?,?,?,?,?,?)',
                       (sid, 'amazon_ca', json.dumps(['asin', asin]), sku[4:], sku, DAY))
    line = dict(id=1, version=3, shopName='Shop A', marketplace='CA', walmartSku='MY12V2BH66',
                purchaseUrl=None, orderDate=DAY, manualEditable=True, recipientName='private')
    rows = [line, dict(line, id=2, shopName=None, marketplace='US')]
    writes = []

    async def send(client, request, **kwargs):
        assert request.headers['X-API-Key'] == KEY
        if request.method == 'GET':
            return httpx.Response(200, json=dict(rows=rows, total=len(rows)))
        assert request.method == 'PATCH' and request.url.path == '/api/integration/orders/purchases'
        writes.append(json.loads(request.content))
        if len(writes[-1]['items']) == 1:
            raise httpx.ReadTimeout('unknown')
        return httpx.Response(200, json=dict(requestId='test', total=2, succeeded=1, failed=1, results=[
            dict(id=1, index=0, status=200, success=True, version=4),
            dict(id=2, index=1, status=409, success=False, message='private')]))

    monkeypatch.setattr(httpx.AsyncClient, 'send', send)
    return client, rows, writes


def test_purchase_links_require_exact_child_and_preserve_manual_data(purchase):
    client, rows, writes = purchase
    rows.extend(dict(rows[0], id=i, **changes) for i, changes in enumerate([
        dict(purchaseUrl='https://example.test/manual'), dict(manualEditable=False),
        dict(walmartSku='V2BH66'), dict(walmartSku='MY12V2BH67'), dict(walmartSku='MY17A12BC4'),
        dict(walmartSku='MY12V2BH66 '), dict(walmartSku=None)], 3))
    preview = client.get(LINKS)
    assert preview.json()['ready'] == 2 and 'private' not in preview.text
    by_sku = client.get(LINKS + '&walmartSku=MY12V2BH66').json()
    assert [r['id'] for r in by_sku['items']] == [1, 2, 3, 4]
    assert by_sku['ready'] == 2 and not writes
    assert [r['url'] for r in preview.json()['items']] == [URL, URL] + [None] * 7
    assert preview.json()['items'][4]['status'] == '商品库暂无数据'
    body = dict(items=[dict(id=r['id'], version=3, url=URL) for r in rows])
    result = client.post(LINKS, json=body)
    assert result.json()['skipped'] == list(range(3, 10))
    assert result.json()['succeeded'] == result.json()['failed'] == 1
    assert result.json()['results'][1]['status'] == 409 and 'private' not in result.text
    assert writes == [dict(items=[dict(id=i, version=3, fields={'purchaseUrl': URL}) for i in (1, 2)])]


def test_purchase_links_recheck_before_writing_and_do_not_retry(purchase, monkeypatch):
    client, rows, writes = purchase
    body = dict(items=[dict(id=i, version=3, url=URL) for i in (1, 2)])
    assert login(client.app)[0].post(LINKS, json=body).status_code == 403
    monkeypatch.delenv('ORDER_API_WRITE_ENABLED')
    assert client.post(LINKS, json=body).status_code == 403
    monkeypatch.setenv('ORDER_API_WRITE_ENABLED', '1')
    assert client.post(LINKS, json=dict(items=body['items'] * 2)).status_code == 422
    assert client.post(LINKS, json=dict(items=body['items'] * 51)).status_code == 422
    rows[0]['version'] += 1
    rows[1]['purchaseUrl'] = 'https://example.test/manual'
    assert client.post(LINKS, json=body).json()['skipped'] == [1, 2]
    body['items'][0].update(version=4, url='https://example.test/unexpected')
    assert client.post(LINKS, json=body).json()['skipped'] == [1, 2]
    assert not writes
    body['items'][0]['url'] = URL
    result = client.post(LINKS, json=body)
    assert result.status_code == 502 and '核对' in result.text and len(writes) == 1


def test_supplier_sku_maps_to_stored_url_for_each_reservation(purchase):
    client, rows, writes = purchase
    catalog = client.app.state.catalog
    url = 'https://www.saleyee.com/item/sample'
    listing = product(8, source='Saleyee', sku='supplier-8', asin='', variants=[], source_url=url)
    catalog.ingest(ImportBundle(namespace='test', label='sample', listings=[listing]))
    with catalog.connect() as db:
        stores = db.execute('SELECT id FROM listing_stores ORDER BY id LIMIT 2').fetchall()
        for i, store in enumerate(stores):
            sku = f'SALEA12BC{i}'
            db.execute('INSERT INTO platform_skus VALUES(?,?,?,?,?,?)',
                       (store['id'], 'saleyee', '["sku","supplier-8"]', sku[4:], sku, DAY))
            rows[i]['walmartSku'] = sku
    assert [r['url'] for r in client.get(LINKS).json()['items']] == [url, url]
    assert not writes


def test_imported_sku_exact_links_and_ambiguity(purchase):
    client, rows, writes = purchase
    first = product(2, platform_sku='legacy-original')
    first.variants[0].sku = 'legacy-child'
    first.variants[0].asin = 'B011111111'
    second = product(3, platform_sku='legacy-duplicate')
    third = product(4, platform_sku='legacy-duplicate')
    client.app.state.catalog.ingest(ImportBundle(namespace='legacy', label='test',
                                                listings=[first, second, third]))
    rows[:] = [dict(rows[0], id=i, walmartSku=sku) for i, sku in enumerate(
        ['legacy-original', 'legacy-child', 'legacy-duplicate', 'parent-3', 'legacy'], 1)]
    items = client.get(LINKS).json()['items']
    assert [r['url'] for r in items] == [
        'https://www.amazon.com/dp/B000000002?th=1&psc=1',
        'https://www.amazon.com/dp/B011111111?th=1&psc=1',
        None, 'https://www.amazon.com/dp/B000000003?th=1&psc=1', None]
    assert not writes

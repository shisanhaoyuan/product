import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from catalog.models import ImportBundle
from catalog import order_integration as orders, order_sync as sync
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


SYNC = '/api/admin/order-integration/sync?order_date=' + DAY


def test_manual_sync_history_permissions_and_rate_limit(purchase, monkeypatch):
    client, rows, writes = purchase
    rows.extend([dict(rows[0], id=3, purchaseUrl='https://example.test/operator'),
                 dict(rows[0], id=4, manualEditable=False), dict(rows[0], id=5, walmartSku='NO-SUCH-SKU')])
    member = login(client.app)[0]
    assert member.post(SYNC).status_code == member.get(SYNC).status_code == 403
    assert client.post(SYNC, headers={'X-CSRF-Token': 'expired'}).status_code == 403
    monkeypatch.setenv('ORDER_API_WRITE_ENABLED', '0')
    assert client.post(SYNC).status_code == 403
    assert not writes
    monkeypatch.setenv('ORDER_API_WRITE_ENABLED', '1')
    monkeypatch.setenv('ORDER_API_AUTO_SYNC', '0')
    response = client.post(SYNC)
    assert response.status_code == 202
    assert client.post(SYNC).status_code == 429
    assert len(writes) == 1
    info = client.get(SYNC)
    assert 'private' not in info.text and 'example.test/operator' not in info.text
    data = info.json()
    assert not data['automatic'] and not data['running']
    run = data['runs'][0]
    assert run['id'] == response.json()['id'] and run['actor'] == 'manager'
    assert run['state'] == 'partial' and run['request_ids'] == ['test']
    assert [run[k] for k in ('total','existing','locked','missing','succeeded','failed')] == [5,1,1,1,1,1]
    assert [r['status'] for r in data['snapshot']['items']] == [
        '已回填', '版本冲突，已跳过', '订单不可编辑', '商品库暂无数据']
    for _ in range(12):
        assert client.get(LINKS).status_code == 200
    assert client.get(LINKS).status_code == 429
    assert client.get(SYNC).status_code == 200


def test_scheduler_five_minutes_two_days_and_versioned_batches(purchase, monkeypatch):
    client, rows, _ = purchase
    catalog = client.app.state.catalog
    now = [1800000000]
    monkeypatch.setattr(sync, 'time', lambda: now[0])
    monkeypatch.setattr(sync, 'today', lambda: date.fromisoformat(DAY))
    rows[:] = [dict(rows[0], id=i) for i in range(1, 102)]
    reads, writes = [], []

    async def send(client, request, **kwargs):
        if request.method == 'GET':
            day = request.url.params['startDate']
            reads.append(day)
            result = rows if day == DAY else []
            return httpx.Response(200, json=dict(rows=result, total=len(result)))
        items = json.loads(request.content)['items']
        writes.append(len(items))
        results = []
        for index, item in enumerate(items):
            r = rows[item['id'] - 1]
            assert item['fields'] == {'purchaseUrl': URL}
            assert not r['purchaseUrl'] and item['version'] == r['version']
            r.update(purchaseUrl=URL, version=r['version']+1)
            results.append(dict(index=index, id=r['id'], version=r['version'], success=True, status=200))
        return httpx.Response(200, json=dict(requestId='ok', total=len(items), results=results,
                                              succeeded=len(items), failed=0))

    monkeypatch.setattr(httpx.AsyncClient, 'send', send)
    monkeypatch.setenv('ORDER_API_AUTO_SYNC', '0')
    asyncio.run(orders.tick(catalog))
    assert not reads
    monkeypatch.setenv('ORDER_API_AUTO_SYNC', '1')
    asyncio.run(orders.tick(catalog))
    assert writes == [100, 1] and reads == [DAY, '2026-10-31']
    rows[0].update(purchaseUrl='https://example.test/from-operator', version=5)
    now[0] += 299
    asyncio.run(orders.tick(catalog))
    assert len(reads) == 2
    now[0] += 1
    asyncio.run(orders.tick(catalog))
    assert len(reads) == 4 and writes == [100, 1]
    assert client.get(SYNC).json()['snapshot']['items'] == []


def test_unknown_write_requeries_before_next_run(purchase, monkeypatch):
    client, rows, writes = purchase
    rows.pop()
    now = [1800000000]
    monkeypatch.setattr(sync, 'time', lambda: now[0])
    assert client.post(SYNC).status_code == 202
    data = client.get(SYNC).json()
    assert data['runs'][0]['unknown'] == 1 and data['runs'][0]['state'] == 'failed'
    assert data['snapshot']['items'][0]['status'] == '结果待核对'
    rows[0].update(purchaseUrl=URL, version=4)
    now[0] += 31
    assert client.post(SYNC).status_code == 202
    assert client.get(SYNC).json()['runs'][0]['existing'] == 1
    assert len(writes) == 1


def test_sync_claim_across_workers_and_recovery(purchase, monkeypatch):
    client, _, writes = purchase
    catalog = client.app.state.catalog
    now = [1800000000]
    monkeypatch.setattr(sync, 'time', lambda: now[0])
    with ThreadPoolExecutor(max_workers=6) as pool:
        tokens = list(pool.map(lambda _: sync.claim(catalog, DAY, 'auto'), range(6)))
    assert sum(bool(t) for t in tokens) == 1
    assert client.post(SYNC).status_code == 409
    assert client.post(LINKS, json={'items':[dict(id=1, version=3, url=URL)]}).status_code == 409
    assert not writes
    now[0] += 301
    assert sync.claim(catalog, DAY, 'auto')
    assert [r['state'] for r in client.get(SYNC).json()['runs']] == ['running','interrupted']

"""Regression checks for independent writers, delta snapshots and remote write recovery."""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from catalog import incremental
from catalog.models import ImportBundle
from catalog.walmart_publishing_client import WalmartPublishingClient
from test_editing import detail, local
from test_prelisting import product
from test_store_items import change, offers
from test_walmart_accounts import vault
from test_walmart_publishing import publishing, warehouse, settings, ready


def test_single_revision_has_one_winner(local):
    client, _ = local
    row = detail(client)
    barrier = threading.Barrier(10)

    def save(n):
        barrier.wait(timeout=10)
        response = client.patch(f"/api/products/{row['id']}/edits", json={
            'expected_revision': row['local_edit']['revision'], 'field': 'copy.title', 'value': f'Chair {n}'})
        return response.status_code

    with client, ThreadPoolExecutor(10) as pool:
        codes = list(pool.map(save, range(10)))
    assert codes.count(200) == 1 and codes.count(409) == 9
    assert detail(client)['copy']['title'] == f'Chair {codes.index(200)}'


def test_network_gap_holds_no_connection_or_global_lock(offers):
    client, remote, sid, bound = offers
    catalog = client.app.state.catalog
    catalog.ingest(ImportBundle(namespace='test', label='test', listings=[product()]))
    item = detail(client)
    entered, proceed = threading.Event(), threading.Event()
    delay = float(os.getenv('JIWU_TEST_REMOTE_SECONDS', '0'))
    pool = catalog.pool() if catalog.postgres else None
    checkouts = []

    def handler(req):
        if pool:
            stats = pool.get_stats()
            checkouts.append(stats['pool_size'] - stats['pool_available'])
        if req.method == 'PUT':
            entered.set()
            assert proceed.wait(timeout=10)
            time.sleep(delay)
        return remote.handler(req)

    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
    body = change(bound) | dict(kind='stock', target='5', expected='7', node='node-a')
    path = f'/api/store-items/{sid}/changes'
    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(client.post, path, json=body)
        try:
            assert entered.wait(timeout=5)
            start = time.monotonic()
            response = client.patch(f"/api/products/{item['id']}/edits", json={
                'expected_revision': item['local_edit']['revision'], 'field': 'copy.title', 'value': 'Updated chair'})
            print('stock-delay', delay, 'independent-write-ms', round(1000*(time.monotonic()-start), 2))
            assert response.status_code == 200 and not future.done()
            assert client.post(path, json=body).json()['status'] == 'pending'
            assert client.post(path, json=change(bound)).status_code == 409
        finally:
            proceed.set()
        assert future.result().json()['status'] == 'verified'
    assert len(remote.writes) == 1
    assert not any(checkouts)


def test_partial_edit_revision_identity_and_rollback(publishing):
    client, catalog, _, _, batch, path, _ = publishing
    doc = ready(publishing)
    first, second = doc['rows']
    body = dict(revision=doc['revision'], version=doc['version'], partial=True, rows=[first])
    first['orderable']['price'] = 91
    result = client.patch(path, json=body)
    assert result.status_code == 200, result.text
    assert client.patch(path, json=body).status_code == 409
    body['revision'] = result.json()['revision']
    bad = first | {'source_sku': 'wrong'}
    assert client.patch(path, json=body | {'rows': [bad]}).status_code == 409
    first['orderable']['price'] = 92
    assert client.patch(path, json=body).status_code == 200
    current = client.get(path).json()
    assert current['rows'][1] == second
    assert current['rows'][0]['orderable']['price'] == 92
    assert not current['validation'].get('id')
    if not catalog.postgres:
        return
    with catalog.connect() as db:
        versions = dict((r[0],r[1]) for r in db.execute('SELECT platform_sku,row_version FROM walmart_listing_rows'))
        assert versions[first['platform_sku']] > versions[second['platform_sku']]
        db.execute("""INSERT INTO listing_generation_jobs VALUES
          ('job',?,'interrupted',1,1,'',1,'',NULL,'{"rows":{}}','',0,0)""", (batch['id'],))
        incremental.checkpoint(db, 'job', {'A': {'state':'complete'}, '': {'usage':[1]}})
        incremental.checkpoint(db, 'job', {'B': {'state':'review'}})
    with pytest.raises(RuntimeError), catalog.connect() as db:
        incremental.checkpoint(db, 'job', {'A': {'state':'lost'}})
        raise RuntimeError('rollback')
    with catalog.connect() as db:
        incremental.rollback_offline(db)
        assert not db.execute('SELECT 1 FROM walmart_listing_rows').fetchone()
        assert not db.execute('SELECT 1 FROM listing_generation_sku_state').fetchone()
        report = json.loads(db.execute("SELECT report_json FROM listing_generation_jobs WHERE id='job'").fetchone()[0])
        assert report == {'rows': {'A': {'state':'complete'}, 'B': {'state':'review'}}, 'usage':[1]}
    assert client.get(path).json()['rows'] == current['rows']


def test_parallel_claims_use_only_imported_codes(local, monkeypatch):
    from test_identifier_spreadsheets import ean, upload, xlsx
    from catalog.listing_prerequisites import pool_assignment
    client, catalog = local
    if not catalog.postgres:
        pytest.skip('Concurrent PostgreSQL pool claims')
    imported = [ean(i) for i in range(30)]
    assert upload(client, xlsx([['EAN'], *[[v] for v in imported]])).status_code == 200
    monkeypatch.setattr('catalog.listing_prerequisites.secrets.randbelow', lambda n: n-1)
    def claim(sku):
        with catalog.connect() as db:
            return pool_assignment(db, 'Amazon', sku, 'Brand')['value']
    with ThreadPoolExecutor(10) as pool:
        values = list(pool.map(claim, ['same'] * 10 + [f'child{i}' for i in range(15)]))
    assert set(values) <= set(imported)
    assert len(set(values[:10])) == 1 and len(set(values)) == 16


def test_delayed_stock_receipt_is_read_back_before_any_retry(publishing):
    from test_walmart_publishing import send
    client, catalog, _, _, _, path, remote = publishing
    doc = ready(publishing)
    sku = doc['rows'][0]['platform_sku']
    attempt = send(publishing, doc)
    writes = []

    def handler(req):
        if req.url.path == '/v3/inventory' and req.method == 'PUT' and req.url.params['sku'] == sku:
            writes.append(sku)
            raise httpx.ReadTimeout('no receipt', request=req)
        return remote.handler(req)

    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
    refresh = path + '/attempts/' + attempt['id'] + '/refresh'
    for _ in range(2):
        result = client.post(refresh)
        assert result.status_code == 200, result.text
        assert not result.json()['results'][sku]['stock_verified']
    assert writes == [sku]
    remote.stock[sku] = 10
    assert client.post(refresh).json()['results'][sku]['stock_verified']
    assert writes == [sku]
    with catalog.connect() as db:
        assert db.execute('SELECT state FROM walmart_initial_inventory WHERE platform_sku=?', (sku,)).fetchone()[0] == 'verified'


def test_deadlock_replays_only_rolled_back_transaction(local, monkeypatch):
    import psycopg
    from catalog.database import retry_transaction
    _, catalog = local
    attempts = []
    monkeypatch.setattr('catalog.database.time.sleep', lambda _: None)

    @retry_transaction
    def write():
        with catalog.connect() as db:
            attempts.append(1)
            db.execute('INSERT INTO migrations VALUES(98765432)')
            if len(attempts) == 1:
                raise psycopg.errors.DeadlockDetected()

    write()
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM migrations WHERE version=98765432').fetchone()[0] == 1
    assert len(attempts) == 2

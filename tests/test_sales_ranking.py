"""Monthly snapshots use mocked APIs; no live orders or platform writes."""
from types import SimpleNamespace

import httpx
import pytest

from catalog.models import ImportBundle
from catalog.sales_ranking import collect, month_bounds, tick
from catalog.walmart_client import WalmartError
from catalog.walmart_publishing_client import WalmartPublishingClient
from test_prelisting import product
from test_store_items import offers, ca_offers, vault
from test_walmart_accounts import bind

MONTH = '2026-01'


def order(po='PO-1', sku='SKU-1', amount=3, created='2026-01-15T00:00:00Z'):
    return dict(purchaseOrderId=po, orderDate=created, customerEmailId='PRIVATE-CUSTOMER',
        orderLines={'orderLine': [dict(lineNumber='1', item={'sku': sku, 'productName': 'Chair'},
            orderLineQuantity={'amount': str(amount + 2)}, orderLineStatuses={'orderLineStatus': [
                {'status': 'Shipped', 'statusQuantity': {'amount': str(amount)}},
                {'status': 'Cancelled', 'statusQuantity': {'amount': '2'}}]})]})


def payload(rows, cursor=''):
    return {'list': {'meta': {'totalCount': len(rows), 'nextCursor': cursor}, 'elements': {'order': rows}}}


def install(client, remote, rows):
    calls = []
    def transport(req):
        if req.url.path != '/v3/orders':
            return remote.handler(req)
        calls.append(req)
        return httpx.Response(200, json=payload(rows))
    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(transport))
    return calls


def sync(client, sid=0):
    response = client.post('/api/sales-ranking/sync', params={'month': MONTH, 'store_id': sid})
    assert response.status_code == 202, response.text


def read(client, **params):
    response = client.get('/api/sales-ranking', params={'month': MONTH, **params})
    assert response.status_code == 200, response.text
    return response.json()


def reserve(catalog, sid, sku, asin, source='amazon'):
    import json
    from hashlib import sha256
    with catalog.connect() as db:
        db.execute('INSERT INTO platform_skus VALUES(?,?,?,?,?,?)',
                   (sid, source, json.dumps(['asin', asin], separators=(',', ':')), sha256(sku.encode()).hexdigest()[:6].upper(), sku, '2026-01-01'))


def test_spu_merges_variants_and_stores_cached_reads_and_details(offers):
    client, remote, sid, _ = offers
    catalog = client.app.state.catalog
    other = next(s['id'] for s in client.get('/api/listing-stores').json() if s['id'] != sid)
    remote.partner = "100010"
    bind(client, other)
    remote.partner = "100009"
    parent = product(1)
    parent.variants.append(parent.variants[0].model_copy(update={'sku': 'child-2', 'asin': 'B000000002'}))
    catalog.ingest(ImportBundle(namespace='ranking', label='ranking', listings=[parent]))
    for store in (sid, other):
        reserve(catalog, store, f'MY{store:02d}FIRST1', 'B000000001')
        reserve(catalog, store, f'MY{store:02d}SECOND', 'B000000002')
    # Each store contains both SKU sets; only its own reservations may resolve.
    calls = install(client, remote, [order('one', f'MY{sid:02d}FIRST1', 4), order('two', f'MY{sid:02d}SECOND', 6)])
    assert read(client)['total'] == 0
    sync(client, sid)
    sync(client, sid)  # idempotent while queued
    assert tick(client.app)
    assert not tick(client.app)
    remote.partner = '100010'
    install(client, remote, [order('one', f'MY{other:02d}FIRST1', 2)])
    sync(client, other)
    assert tick(client.app)
    board = read(client)
    assert board['total'] == board['spu_count'] == 1
    assert board['units'] == 12
    item = board['items'][0]
    assert (item['units'], item['store_count'], item['sku_count'], item['rank']) == (12, 2, 3, 1)
    assert item['asin'] == 'B000000001' and item['mapped'] == 1
    assert item['source_url'] == 'https://www.amazon.com/dp/B000000001'
    assert len(calls) == 3  # fulfillment-channel duplicate orders counted once
    assert read(client, search=f'MY{sid:02d}SECOND')['units'] == 12  # preserve complete SPU total
    assert read(client, store_id=sid)['units'] == 10
    assert read(client, marketplace='CA')['total'] == 0
    result = client.get('/api/sales-ranking/details', params={'month': MONTH, 'spu_key': item['spu_key']}).json()
    assert result['total'] == 3 and sum(r['units'] for r in result['items']) == 12
    assert 'PRIVATE-CUSTOMER' not in str(board) + str(result)
    # GET never contacts Walmart, even if stale or cache is absent.
    client.app.state.walmart_publisher = None
    assert read(client)['units'] == 12
    with catalog.connect() as db:
        assert all('PRIVATE-CUSTOMER' not in str(dict(r)) for r in db.execute('SELECT * FROM monthly_sales_items'))


@pytest.mark.parametrize('fixture,channel_count', [('offers', 3), ('ca_offers', 2)])
def test_unlinked_skus_included_no_catalog_read_and_empty_month(request, fixture, channel_count):
    client, remote, sid, _ = request.getfixturevalue(fixture)
    calls = install(client, remote, [order()])
    sync(client)
    tick(client.app)
    result = read(client)
    assert result['unmapped'] == 1 and result['units'] == 3 and result['spu_count'] == 0
    assert result['items'][0]['title'] == 'Chair' and len(calls) == channel_count
    calls = install(client, remote, [])
    sync(client)
    tick(client.app)
    result = read(client)
    assert result['units'] == result['total'] == 0 and result['coverage'][0]['state'] == 'ready'
    assert result['coverage'][0]['synced_at']


def test_paging_month_boundaries_and_partial_line_statuses():
    start, end = month_bounds(MONTH)
    calls = []
    first = order('boundary-start', created='2026-01-01T00:00:00Z', amount=2)
    last = order('boundary-end', created='2026-02-01T00:00:00Z', amount=99)
    prior = order('prior', created='2025-12-31T23:59:59Z', amount=99)
    second = order('second', amount=4)
    def call(method, path, headers, params):
        assert method == 'GET' and path == '/v3/orders'
        assert params['createdStartDate'] == '2026-01-01T00:00:00.000Z'
        assert params['shipNodeType'] in ('SellerFulfilled', 'WFSFulfilled')
        calls.append(params)
        return payload([second]) if params.get('cursor') else payload([first, last, prior], '?cursor=next&createdStartDate=bad&shipNodeType=bad')
    totals, _ = collect(SimpleNamespace(marketplace='CA', call=call), start, end, lambda: None)
    assert totals == {'SKU-1': 6} and len(calls) == 4


@pytest.mark.parametrize('bad', ['time', 'amount', 'statuses', 'page', 'cursor'])
def test_malformed_orders_never_persist_fake_zero(bad):
    data = order()
    if bad == 'time': data['orderDate'] = ''
    if bad == 'amount': data['orderLines']['orderLine'][0]['orderLineStatuses']['orderLineStatus'][0]['statusQuantity']['amount'] = '-1'
    if bad == 'statuses': data['orderLines']['orderLine'][0]['orderLineStatuses'] = {}
    def call(*args, **kwargs):
        if bad == 'page': return {'list': {'meta': {'totalCount': 5}}}
        return payload([data], '?cursor=repeat' if bad == 'cursor' else '')
    with pytest.raises(WalmartError):
        collect(SimpleNamespace(marketplace='CA', call=call), *month_bounds(MONTH), lambda: None)


def test_failed_refresh_retains_snapshot_rebind_hides_it_and_jobs_recover(offers):
    client, remote, sid, _ = offers
    install(client, remote, [order()])
    sync(client)
    # Simulate a process restart after acquiring a job.
    with client.app.state.catalog.connect() as db:
        db.execute("UPDATE monthly_sales_jobs SET state='running',token='dead',lease_until=0")
    assert tick(client.app)
    assert read(client)['units'] == 3
    def fail(req):
        if req.url.path == '/v3/orders': return httpx.Response(403, json={'error': 'SECRET-CREDENTIAL'})
        return remote.handler(req)
    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(fail))
    sync(client)
    tick(client.app)
    result = read(client)
    assert result['units'] == 3 and result['coverage'][0]['state'] == 'failed'
    assert '权限' in result['coverage'][0]['message'] and 'SECRET' not in str(result)
    with client.app.state.catalog.connect() as db:
        db.execute('UPDATE walmart_accounts SET revision=revision+1 WHERE store_id=?', (sid,))
    result = read(client)
    assert result['total'] == 0 and result['coverage'][0]['state'] == 'missing'


def test_mid_sync_rebind_cannot_publish(offers):
    client, remote, sid, _ = offers
    def transport(req):
        if req.url.path != '/v3/orders': return remote.handler(req)
        with client.app.state.catalog.connect() as db:
            db.execute('UPDATE walmart_accounts SET revision=revision+1 WHERE store_id=?', (sid,))
        return httpx.Response(200, json=payload([order()]))
    client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(transport))
    sync(client)
    tick(client.app)
    assert read(client)['total'] == 0
    with client.app.state.catalog.connect() as db:
        assert db.execute('SELECT count(1) FROM monthly_sales_items').fetchone()[0] == 0


def test_ambiguous_parent_not_guessed_and_distinct_source_markets(offers):
    client, remote, sid, _ = offers
    catalog = client.app.state.catalog
    first, second = product(1), product(2)
    second.variants[0].asin = first.variants[0].asin
    catalog.ingest(ImportBundle(namespace='ambiguous', label='sample', listings=[first, second]))
    reserve(catalog, sid, 'MY01ABCDEF', first.asin)
    install(client, remote, [order(sku='MY01ABCDEF')])
    sync(client)
    tick(client.app)
    assert read(client)['unmapped'] == 1


def test_server_pagination_search_and_details(offers):
    client, remote, sid, _ = offers
    install(client, remote, [order(f'PO-{i}', f'SKU-{i}', i + 1) for i in range(25)])
    sync(client)
    tick(client.app)
    board = read(client)
    assert board['total'] == 25 and len(board['items']) == 20
    assert board['items'][0]['units'] == 25
    second = read(client, page=2)
    assert len(second['items']) == 5 and second['items'][0]['rank'] == 21
    assert read(client, search='SKU-24')['units'] == 25
    assert read(client, search='%')['total'] == 0
    assert client.get('/api/sales-ranking?month=bad').status_code == 422
    assert client.get('/api/sales-ranking?month=2099-12').status_code == 422
    assert client.post('/api/sales-ranking/sync?month=2026-01&store_id=99999').status_code == 409


def test_one_failed_store_does_not_block_the_next_store(offers):
    client, remote, sid, _ = offers
    other = next(s['id'] for s in client.get('/api/listing-stores').json() if s['id'] != sid)
    remote.partner = '100010'
    bind(client, other)
    install(client, remote, [order()])
    sync(client)
    assert tick(client.app)  # first store fails identity check
    assert tick(client.app)  # second store still runs
    board = read(client)
    assert board['units'] == 3
    assert {s['id']: s['state'] for s in board['coverage']} == {sid: 'failed', other: 'ready'}


def test_submitted_claim_overrides_ambiguous_reservation(offers):
    import json
    client, remote, sid, bound = offers
    catalog = client.app.state.catalog
    first, second = product(1), product(2)
    second.variants[0].asin = first.asin
    catalog.ingest(ImportBundle(namespace='claimed', label='sample', listings=[first, second]))
    reserve(catalog, sid, 'MY01ABCDEF', first.asin)
    with catalog.connect() as db:
        lid = db.execute("SELECT id FROM listings WHERE external_id='item-1'").fetchone()[0]
        db.execute('INSERT INTO prelisting_batches VALUES(?,?,?,?,?,?,?,?,?)',
                   ('batch', 'request', 'hash', 'ready', '2026-01-01', '2026-01-01', None, '{}', '{}'))
        db.execute('''INSERT INTO walmart_listing_attempts
            (id,batch_id,store_id,partner_id,binding_revision,document_revision,request_key,request_hash,state,feed_id,
             payload_json,rows_json,results_json,message,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            ('attempt', 'batch', sid, '100009', bound['revision'], 1, 'attempt-key', 'hash', 'complete', 'feed', '{}',
             json.dumps([{'platform_sku': 'MY01ABCDEF', 'listing_id': lid}]), '{}', '', '2026-01-01', '2026-01-01'))
        db.execute('INSERT INTO walmart_listing_claims VALUES(?,?,?,?)', (sid, 'MY01ABCDEF', 'batch', 'attempt'))
    install(client, remote, [order(sku='MY01ABCDEF')])
    sync(client)
    tick(client.app)
    board = read(client)
    assert board['unmapped'] == 0 and board['items'][0]['listing_id'] == lid
    # Old account claims cannot attach a different account's orders to a product.
    with catalog.connect() as db:
        db.execute("UPDATE walmart_listing_attempts SET partner_id='old-account'")
    sync(client)
    tick(client.app)
    assert read(client)['unmapped'] == 1


def test_running_lease_prevents_duplicate_workers(offers):
    from time import time
    client, remote, sid, _ = offers
    calls = install(client, remote, [order()])
    sync(client)
    with client.app.state.catalog.connect() as db:
        db.execute("UPDATE monthly_sales_jobs SET state='running',lease_until=?", (int(time()) + 300,))
    sync(client)
    assert not tick(client.app)
    assert not calls
    with client.app.state.catalog.connect() as db:
        db.execute('UPDATE monthly_sales_jobs SET lease_until=0')
    assert tick(client.app)
    assert len(calls) == 3

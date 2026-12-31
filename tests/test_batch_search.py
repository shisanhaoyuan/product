import csv
import io

import pytest
from fastapi.testclient import TestClient

from catalog.app import create_app
from catalog.models import ImportBundle
from catalog.product_search import parse_identifiers
from test_prelisting import product, inputs


@pytest.fixture
def library(tmp_path):
    app = create_app(tmp_path / 'batch-search.db')
    catalog = app.state.catalog
    items = [product(i, platform_sku=f'MY21ABC00{i}') for i in range(4)]
    items[0].variants[0].asin = 'B900000000'
    items[2].copy.title = 'child-0 B000000001 MY21ABC000'  # Text is not an identifier.
    items[3].variants[0].sku = 'child-01'  # Prefix is not an exact match.
    catalog.ingest(ImportBundle(namespace='batch', label='batch', listings=items))
    return TestClient(app), catalog


def test_exact_parent_variant_platform_and_case_insensitive_search(library):
    client, catalog = library
    before = catalog.export()
    for identifier in ['B000000000', 'B900000000', 'parent-0', 'child-0', 'my21abc000']:
        result = client.get('/api/products', params={'identifiers': identifier}).json()
        assert result['total'] == 1 and result['items'][0]['sku'] == 'parent-0'
    mixed = client.get('/api/products', params={
        'identifiers': 'CHILD-0， b000000001\nchild-0; UNKNOWN', 'deduplicate': True}).json()
    assert mixed['total'] == 2
    assert {item['sku'] for item in mixed['items']} == {'parent-0', 'parent-1'}
    assert client.get('/api/products', params={'identifiers': 'child-'}).json()['total'] == 0
    assert client.get('/api/products', params={'identifiers': "' OR 1=1 --"}).json()['total'] == 0
    assert catalog.export() == before


def test_search_previews_only_matching_children_without_changing_the_family(library):
    client, catalog = library
    children = [product(i).variants[0] for i in range(10, 18)]
    children[-1].attributes = {'Color': 'Grey', 'Size': '24"'}
    children[-1].images = ['https://example.com/grey.jpg']
    family = product(90, variants=children, platform_sku='OLD-CHAIR-PARENT')
    catalog.ingest(ImportBundle(namespace='search', label='family', listings=[family]))
    def result(**params):
        response = client.get('/api/products', params=params)
        return next(r for r in response.json()['items'] if r['sku'] == family.sku)
    for q in ('CHILD-17', 'b000000017'):
        item = result(q=q)
        assert item['variant_count'] == 8 and 'matching_variant_skus' not in item
        assert item['variant_search']['matches'] == {'child-17': []}
        preview, = item['variant_search']['preview']
        assert preview['sku'] == 'child-17' and preview['asin'] == 'B000000017'
        assert preview['attributes'] == children[-1].attributes and preview['images'] == children[-1].images
        assert preview['stock'] == '10' and 'source_facts' not in preview
    assert 'variant_search' not in result(q='Old chair')
    assert 'variant_search' not in result()
    assert len(result(q='child-1')['variant_search']['preview']) == 5
    assert not result(q='OLD-CHAIR-PARENT')['variant_search']['matches']
    batch = result(identifiers='child-11,CHILD-11,B000000017')['variant_search']
    assert [v['sku'] for v in batch['preview']] == ['child-11', 'child-17']


def test_batch_filters_pagination_export_and_existing_text_search(library):
    client, catalog = library
    query = {'identifiers': 'child-0 child-1 child-2', 'page_size': 1, 'source': 'Amazon'}
    first = client.get('/api/products', params=query).json()
    second = client.get('/api/products', params=query | {'page': 2}).json()
    assert first['total'] == second['total'] == 3
    assert first['items'][0]['id'] != second['items'][0]['id']
    assert not client.get('/api/products', params=query | {'page': 4}).json()['items']
    assert client.get('/api/products', params=query | {'brand': 'missing'}).json()['total'] == 0
    assert client.get('/api/products', params=query | {'source': 'GigaB2B'}).json()['total'] == 0
    # Existing multi-word queries remain substring searches.
    assert client.get('/api/products', params={'q': 'Old chair'}).json()['total'] == 3
    exported = client.get('/api/export.csv', params=query)
    assert exported.status_code == 200
    rows = list(csv.reader(io.StringIO(exported.content.decode('utf-8-sig'))))
    assert {row[1] for row in rows[1:]} == {'parent-0', 'parent-1', 'parent-2'}
    assert catalog.find(identifiers='\n ;， ')['total'] == 4


def test_deduplication_and_all_filtered_prelisting_use_same_match_set(library):
    client, catalog = library
    duplicate = product(0, external_id='second-template', template='second', store='MYZ-L-22')
    catalog.ingest(ImportBundle(namespace='batch', label='duplicate', listings=[duplicate]))
    query = {'identifiers': 'child-0;child-1', 'deduplicate': True, 'source': 'Amazon'}
    result = client.get('/api/products', params=query).json()
    assert result['total'] == 2
    plan = client.post('/api/prelisting/preview', json=inputs(client, filters=query))
    assert plan.status_code == 200, plan.text
    assert {item['listing_id'] for item in plan.json()['items']} == {item['id'] for item in result['items']}
    assert {v['sku'] for item in plan.json()['items'] for v in item['variants']} == {'child-0', 'child-1'}
    assert client.get('/api/products', params=query | {'store': 'MYZ-L-22'}).json()['total'] == 1


def test_giga_supplier_skus_and_empty_asins(library):
    client, catalog = library
    items = [product(i + 10, asin='', sku=f'W-SUPPLIER-{i}', source='GigaB2B') for i in range(2)]
    catalog.ingest(ImportBundle(namespace='giga-batch', label='giga', listings=items))
    result = client.get('/api/products', params={
        'identifiers': 'w-supplier-0\nW-SUPPLIER-1', 'source': 'GigaB2B', 'deduplicate': True}).json()
    assert result['total'] == 2
    assert {item['sku'] for item in result['items']} == {'W-SUPPLIER-0', 'W-SUPPLIER-1'}


@pytest.mark.parametrize('identifiers', [','.join(f'SKU-{i}' for i in range(101)), 'x' * 201, 'x' * 6001])
def test_limits_consistent_for_list_export_and_prelisting(library, identifiers):
    client, catalog = library
    for path in ['/api/products', '/api/export.csv']:
        assert client.get(path, params={'identifiers': identifiers}).status_code == 422
    response = client.post('/api/prelisting/preview', json=inputs(client, filters={'identifiers': identifiers}))
    assert response.status_code == 422
    assert catalog.find()['total'] == 4


def test_one_hundred_identifiers_and_duplicate_normalization(library):
    client, _ = library
    query = 'parent-0\nPARENT-0；' + '、'.join(f'SKU-{i}' for i in range(99))
    assert len(parse_identifiers(query)) == 100
    response = client.get('/api/products', params={'identifiers': query})
    assert response.status_code == 200 and response.json()['total'] == 1


def test_allocated_store_sku_searches_children_exports_and_cancelled_reservations(library):
    from test_prelisting import create
    client, catalog = library
    before = catalog.export()
    batch, _ = create(client, inputs(client, filters={'identifiers': 'parent-0'}))
    sku = batch['preview']['items'][0]['variants'][0]['platform_sku']
    other = next(s for s in client.get('/api/listing-stores').json() if s['name'] == 'MYZ-L-18')
    second, _ = create(client, inputs(client, store_id=other['id'], filters={'identifiers': 'parent-0'}))
    other_sku = second['preview']['items'][0]['variants'][0]['platform_sku']
    for value in (sku, other_sku):
        for key in ('q', 'identifiers'):
            params = {key: value.lower(), 'source': 'Amazon', 'deduplicate': True}
            found = client.get('/api/products', params=params).json()
            assert found['total'] == 1 and found['items'][0]['sku'] == 'parent-0'
            assert found['items'][0]['variant_search']['matches'] == {'child-0': [value]}
            assert client.get('/api/products', params=params | {'brand': 'missing'}).json()['total'] == 0
            exported = client.get('/api/export.csv', params=params)
            assert exported.status_code == 200
            assert len(list(csv.reader(io.StringIO(exported.content.decode('utf-8-sig'))))) == 2
        result = client.get('/api/prelisting/batches', params={'q': value.lower()}).json()
        assert result['total'] == 1
    combined = client.get('/api/products', params={'identifiers': sku + ',' + other_sku}).json()
    assert combined['total'] == 1
    assert combined['items'][0]['variant_search']['matches'] == {'child-0': sorted([sku, other_sku])}
    partial = client.get('/api/products', params={'q': sku[:8]}).json()
    assert partial['total'] == 1 and partial['items'][0]['variant_search']['matches'] == {'child-0': [sku]}
    client.post(f"/api/prelisting/batches/{batch['id']}/action", json={'action': 'cancel'})
    assert client.get('/api/products', params={'q': sku}).json()['total'] == 1
    assert catalog.export() == before
    plan = client.post('/api/prelisting/preview', json=inputs(client, filters={'q': sku}))
    assert plan.status_code == 200 and plan.json()['total'] == 1
    assert client.post('/api/prelisting/batches/bulk-action', json={'ids': [batch['id']], 'action': 'delete'}).status_code == 200
    assert client.get('/api/prelisting/batches', params={'q': sku}).json()['total'] == 0
    assert client.get('/api/prelisting/batches', params={'q': sku, 'trash': True}).json()['total'] == 1
    assert client.get('/api/products', params={'q': sku}).json()['total'] == 1


@pytest.mark.parametrize('source', ['Amazon', 'Amazon_CA', 'GigaB2B', 'GigaB2B_CA', 'Saleyee'])
def test_generated_sku_source_isolation_and_asin_first_identity(library, source):
    from catalog.platform_sku import allocate
    client, catalog = library
    # Same child identifiers across markets must never link unrelated products.
    records = []
    for index, market in enumerate(['Amazon', 'Amazon_CA', 'GigaB2B', 'GigaB2B_CA', 'Saleyee']):
        item = product(100 + index, source=market, asin='', sku=f'root-{market}')
        item.variants[0].asin = ''
        item.variants[0].sku = 'shared-child'
        records.append(item)
    unrelated = product(200, source=source, sku='different', asin='B000000200')
    unrelated.variants[0].sku = 'shared-child'  # ASIN takes precedence over this SKU.
    records.append(unrelated)
    catalog.ingest(ImportBundle(namespace='markets', label='markets', listings=records))
    with catalog.connect() as db:
        store = dict(db.execute('SELECT * FROM listing_stores WHERE sku_code=?', ('17',)).fetchone())
        sku = allocate(db, store, source, {'sku': 'shared-child', 'asin': ''}, '2026-11-30')
    for key in ('q', 'identifiers'):
        result = client.get('/api/products', params={key: sku}).json()
        assert result['total'] == 1 and result['items'][0]['sku'] == f'root-{source}'
        assert result['items'][0]['variant_search']['matches'] == {'shared-child': [sku]}


def test_prelisting_search_before_document_and_literal_keywords(library):
    from test_prelisting import create
    client, _ = library
    batch, _ = create(client, inputs(client, filters={'identifiers': 'parent-0'}))
    for value in ('parent-0', 'child-0', 'B900000000', 'Old chair'):
        response = client.get('/api/prelisting/batches', params={'q': value})
        assert response.status_code == 200, response.text
        assert [b['id'] for b in response.json()['items']] == [batch['id']]
    for value in ('%', '_', "' OR 1=1 --"):
        assert client.get('/api/prelisting/batches', params={'q': value}).json()['total'] == 0


def test_generated_sku_parent_without_variants(library):
    from catalog.platform_sku import allocate
    client, catalog = library
    item = product(300, source='GigaB2B', asin='', sku='supplier-root-only', variants=[])
    catalog.ingest(ImportBundle(namespace='root', label='root', listings=[item]))
    with catalog.connect() as db:
        store = dict(db.execute('SELECT * FROM listing_stores WHERE sku_code=?', ('17',)).fetchone())
        sku = allocate(db, store, item.source, item.model_dump(), '2026-11-30')
    for key in ('q', 'identifiers'):
        result = client.get('/api/products', params={key: sku}).json()
        assert result['total'] == 1 and result['items'][0]['sku'] == item.sku

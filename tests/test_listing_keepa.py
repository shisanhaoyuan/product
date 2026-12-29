"""Exercise the real catalog, draft and Keepa paths with an offline transport."""
import pytest

from catalog import keepa
from test_amazon_import import import_market, A, B
from test_giga import settings
from test_giga_canada import canada
from test_giga_prelisting import warehouse
from test_keepa import response
from test_listing_generation import AI, generation_image_downloads
from test_listing_price_review import amazon
from test_prelisting import inputs, create
from test_walmart_accounts import vault
from test_walmart_canada_publishing import ca_publishing
from test_walmart_publishing import publishing


@pytest.fixture
def lookups(monkeypatch):
    calls = []
    monkeypatch.setenv('KEEPA_API_KEY', 'offline')
    def lookup(key, market, asin):
        calls.append((market, asin))
        return response(asin, domain=keepa.DOMAINS[market])
    monkeypatch.setattr(keepa, '_request', lookup)
    return calls


def save(client, base, doc):
    result = client.patch(base, json={k: doc[k] for k in ('revision', 'version', 'rows')})
    assert result.status_code == 200, result.text
    return result.json()


def fill(client, base, doc, skus=None):
    return client.post(base+'/fill-keepa-prices', json=dict(revision=doc['revision'],
        skus=skus or [r['platform_sku'] for r in doc['rows']]))


def test_missing_price_generates_before_manual_keepa_and_never_reopens_browser(amazon, lookups, monkeypatch):
    from catalog.listing_generation_jobs import start_job, run_job
    c, catalog, _, _, batch, base, _ = amazon
    doc = c.get(base).json()
    first, second = doc['rows']
    first['orderable'].pop('price')
    save(c, base, doc)
    publisher = c.app.state.walmart_publisher
    ai = AI()
    monkeypatch.setattr('catalog.source_images.recover_imported_images', lambda *a: pytest.fail('意外重抓'))
    for mode in ('collect', 'shared'):
        job = start_job(catalog, publisher, batch['id'], ai=ai, schedule=False, source_mode=mode)
        assert not job['report']['source_targets']
        assert job['state'] == ('complete' if mode == 'collect' else 'queued')
    run_job(catalog, publisher, job['id'], ai)
    done = c.get(base + '/generation').json()['job']
    assert done['state'] == 'complete' and not lookups
    generated = c.get(base).json()
    assert not generated['rows'][0]['orderable'].get('price')
    assert generated['rows'][1]['orderable']['price'] == 102.05
    assert not generated['validation']['rows'][first['platform_sku']]['valid']
    assert not any(row['state'] == 'skipped' for row in done['report']['rows'].values())
    outcome = fill(c, base, generated).json()
    # Both lack Amazon quotes, but only the first is missing a selling price.
    assert list(outcome['prices']) == [first['platform_sku'], second['platform_sku']]
    assert outcome['prices'][second['platform_sku']]['price'] == '102.05'
    assert len(lookups) == 2
    updated = c.get(base).json()
    assert updated['rows'][0]['orderable']['price'] == 41.99
    assert updated['rows'][0]['visible'] == generated['rows'][0]['visible']
    assert updated['rows'][1] == generated['rows'][1]
    assert fill(c, base, updated).json()['prices'] == {}
    assert len(lookups) == 2


@pytest.mark.parametrize('market', ['US', 'CA'])
def test_fill_only_missing_amazon_cost_preserves_manual_selling_and_stock(market, request, lookups):
    client, catalog, *_ = request.getfixturevalue('publishing' if market == 'US' else 'ca_publishing')
    lid = import_market(client, market, '0.00', [A, B])
    source = 'Amazon_CA' if market == 'CA' else 'Amazon'
    batch, _ = create(client, inputs(client, filters={'source': source}))
    base = f"/api/prelisting/batches/{batch['id']}/walmart"
    doc = client.post(base+'/prepare').json()
    first, second = doc['rows']
    first['orderable'].update(price=91.25, msrp=199)
    first['target_stock'] = 6
    second['orderable']['price'] = 64.75
    doc = save(client, base, doc)
    sku = first['platform_sku']
    result = fill(client, base, doc, [sku, sku]).json()
    assert result['prices'][sku]['price'] == '91.25'
    updated = client.get(base).json()
    assert updated['rows'] == doc['rows']
    variants = {v['platform_sku']: v for v in updated['basis']['items'][0]['variants']}
    assert variants[sku]['landed'] == '34.99' and variants[sku]['price_source'] == 'KEEPA_NEW'
    assert not variants[second['platform_sku']]['landed']
    assert catalog.get(lid)['variants'][0]['price'] == '34.99'
    assert fill(client, base, updated, [sku]).json()['prices'] == {}
    assert lookups == [(market, first['source_sku'])]


@pytest.mark.parametrize('market', ['US', 'CA'])
def test_failed_web_capture_recovered_without_touching_stock_or_other_sku(market, request, lookups):
    client, catalog, *_ = request.getfixturevalue('publishing' if market == 'US' else 'ca_publishing')
    lid = import_market(client, market, '0.00', [A, B])
    source = 'Amazon_CA' if market == 'CA' else 'Amazon'
    batch, _ = create(client, inputs(client, filters={'source':source}))
    base = f"/api/prelisting/batches/{batch['id']}/walmart"
    doc = client.post(base+'/prepare').json()
    first, second = doc['rows']
    assert not first['orderable'].get('price') and first['target_stock'] == 10
    first['orderable']['msrp'] = 184
    second['orderable']['price'] = 73.25
    second['target_stock'] = 17
    sku, sibling = [row['platform_sku'] for row in doc['rows']]
    payload = {k: doc[k] for k in ('revision', 'version', 'rows')}
    payload['amazon_costs'] = {sibling: {'original_price': '60', 'shipping_fee': '1'}}
    doc = client.patch(base, json=payload).json()
    assert doc['rows'][1]['orderable']['price'] == 73.99
    # 编辑商品库文案不影响这个批次的补价，也不把新文案带进草稿。
    edit = client.patch(f'/api/products/{lid}/edits', json={
        'expected_revision':catalog.get(lid)['local_edit']['revision'],
        'field':'copy.title','value':'Updated catalog title'})
    assert edit.status_code==200, edit.text
    result = fill(client, base, doc, [sku, sibling, sku])
    assert result.status_code == 200, result.text
    outcome = result.json()
    assert list(outcome['prices']) == [sku], outcome
    assert outcome['prices'][sku]['currency'] == ('CAD' if market == 'CA' else 'USD')
    assert lookups == [(market, first['source_sku'])]
    updated = client.get(base).json()
    assert updated['revision'] == doc['revision'] + 1
    assert updated['rows'][0]['orderable']['price'] == 41.99
    assert updated['rows'][0]['orderable']['msrp'] == 184
    assert updated['rows'][0]['target_stock'] == 10
    assert updated['rows'][1] == doc['rows'][1]
    assert updated['source_price_reviews'][sibling] == doc['source_price_reviews'][sibling]
    item = updated['basis']['items'][0]
    variant = next(v for v in item['variants'] if v['platform_sku'] == sku)
    assert variant['price_source'] == 'KEEPA_NEW' and variant['selected_price'] == 34.99
    assert variant['error'] == '' and not variant['capture_required']
    assert not any(e.startswith(first['source_sku']+'：') for e in item['errors'])
    variants = {v['sku']:v for v in catalog.get(lid)['variants']}
    assert variants[first['source_sku']]['price'] == '34.99'
    assert variants[first['source_sku']]['stock'] == '10'
    assert not variants[second['source_sku']]['price']
    assert fill(client, base, updated).json()['prices'] == {}
    assert fill(client, base, doc).status_code == 409
    assert len(lookups) == 1


def test_budget_pause_commits_first_child_and_resumes_only_missing_sibling(publishing, lookups):
    c, catalog, *_ = publishing
    lid = import_market(c, 'US', '0.00', [A, B])
    batch, _ = create(c, inputs(c, filters={'source': 'Amazon'}))
    base = f"/api/prelisting/batches/{batch['id']}/walmart"
    doc = c.post(base+'/prepare').json()
    first, second = [row['platform_sku'] for row in doc['rows']]
    with catalog.connect() as db:
        db.execute('UPDATE keepa_budget SET balance=1, refill=1')
    partial = fill(c, base, doc).json()
    assert partial['retry_after'] == 5 and not partial['issues'], partial
    assert list(partial['prices']) == [first] and len(lookups) == 1
    saved = c.get(base).json()
    assert saved['revision'] == partial['revision']
    assert saved['rows'][0]['orderable']['price'] == 41.99
    assert not saved['rows'][1]['orderable'].get('price')
    with catalog.connect() as db:
        db.execute('UPDATE keepa_budget SET balance=5')
    resumed = fill(c, base, saved, [second]).json()
    assert list(resumed['prices']) == [second] and not resumed['pause'], resumed
    assert len(lookups) == 2 and lookups[0] != lookups[1]
    assert [r['orderable']['price'] for r in c.get(base).json()['rows']] == [41.99, 41.99]
    assert [v['price'] for v in catalog.get(lid)['variants']] == ['34.99', '34.99']


def test_unpriced_sku_does_not_block_others_and_can_validate(amazon, lookups, monkeypatch):
    c, catalog, _, _, _, base, _ = amazon
    doc = c.get(base).json()
    for row in doc['rows']:
        row['orderable'].pop('price')
    doc = save(c, base, doc)
    first, second = [row['platform_sku'] for row in doc['rows']]
    def lookup(key, market, asin):
        lookups.append(asin)
        if len(lookups) == 1:
            return response(asin, stats={'current': [-1, -1]})
        return response(asin)
    monkeypatch.setattr(keepa, '_request', lookup)
    result = fill(c, base, doc).json()
    assert first in result['issues'] and second in result['prices'], result
    updated = c.get(base).json()
    assert 'price' not in updated['rows'][0]['orderable']
    assert updated['rows'][1]['orderable']['price'] == 41.99
    checked = c.post(base+'/validate',json={'revision': updated['revision']})
    assert checked.status_code == 200, checked.text
    assert checked.json()['validation']['rows'][second]['valid'], checked.text


def test_simultaneous_manual_change_preserved_and_resume_reuses_catalog(amazon, lookups, monkeypatch):
    c, catalog, _, _, _, base, _ = amazon
    doc = c.get(base).json()
    doc['rows'][0]['orderable'].pop('price')
    doc = save(c, base, doc)
    def lookup(key, market, asin):
        lookups.append(asin)
        doc['rows'][0]['orderable']['price'] = 98.76
        save(c, base, doc)
        return response(asin)
    monkeypatch.setattr(keepa, '_request', lookup)
    skus = [doc['rows'][0]['platform_sku']]
    assert fill(c, base, doc, skus).status_code == 409
    updated = c.get(base).json()
    assert updated['rows'][0]['orderable']['price'] == 98.76
    updated['rows'][0]['orderable'].pop('price')
    saved = save(c, base, updated)
    result = fill(c, base, saved, skus).json()
    assert result['prices'][saved['rows'][0]['platform_sku']]['cached'], result
    assert len(lookups) == 1

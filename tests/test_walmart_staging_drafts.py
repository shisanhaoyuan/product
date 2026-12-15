import json
import pytest
from types import SimpleNamespace

from catalog.listing_generation_jobs import run_job, start_job
from catalog.walmart_test_drafts import PRODUCT_TYPE
from test_giga import settings
from test_giga_prelisting import plan, warehouse
from test_images import picture
from test_prelisting import create
from test_walmart_publishing import submission, publishing
from test_walmart_accounts import vault


class DraftModel:
    settings = SimpleNamespace(model='gemini-4-neon')

    def __init__(self):
        self.calls = []

    def query(self, purpose, payload):
        self.calls.append(purpose)
        if purpose == 'product_type':
            return dict(source_sku=payload['source_sku'], product_type=PRODUCT_TYPE,
                        refs=['content.copy.title'], reason='测试类目', confidence=.99)
        return dict(source_sku=payload['source_sku'], actions=[], missing=[])


def test_staging_unbound_store_can_generate_and_validate_but_cannot_submit(warehouse, monkeypatch):
    client, catalog, _, _ = warehouse
    monkeypatch.delenv('CATALOG_ENVIRONMENT', raising=False)
    batch, _ = create(client, plan(client))
    endpoint = f"/api/prelisting/batches/{batch['id']}/walmart"
    assert client.post(endpoint+'/prepare').status_code == 200
    assert client.post(endpoint+'/taxonomy').status_code == 409
    assert client.post(endpoint+'/validate', json={'revision': 1}).status_code == 409

    class NoWalmart:
        def session(self, *args, **kwargs):
            raise AssertionError('Test drafts cannot open a Walmart session')

    monkeypatch.setenv('CATALOG_ENVIRONMENT', 'staging')
    monkeypatch.setenv('CATALOG_PUBLIC_ORIGIN', 'https://catalog.example.test:8443')
    monkeypatch.setattr('catalog.listing_vision.fetch_image', lambda url: picture())
    publisher = NoWalmart()
    client.app.state.walmart_publisher = publisher
    draft = client.get(endpoint).json()
    assert draft['test_only'] and draft['stock_binding'] is None
    assert client.post(endpoint+'/taxonomy').json()['items'][0]['name'] == PRODUCT_TYPE
    assert client.post(endpoint+'/nodes').json()['items'][0]['name'] == '测试仓'

    model = DraftModel()
    job = start_job(catalog, publisher, batch['id'], ai=model, schedule=False)
    run_job(catalog, publisher, job['id'], model)
    status = client.get(endpoint+'/generation').json()['job']
    assert status['state'] == 'complete', status
    assert status['report']['readiness_current']
    assert 'product_type' in model.calls
    draft = client.get(endpoint).json()
    assert all(row['product_type'] == PRODUCT_TYPE for row in draft['rows'])
    assert draft['validation']['test_only'] and draft['validation']['current']
    assert draft['validation']['valid_count'] == len(draft['rows']), draft['validation']
    assert client.post(endpoint+'/spec', json=draft['rows'][0]).status_code == 200
    draft['rows'][0]['visible']['shortDescription'] = 'Updated staging description'
    changed = client.patch(endpoint, json={key: draft[key] for key in ('revision', 'version', 'rows')})
    assert changed.status_code == 200, changed.text
    checked = client.post(endpoint+'/validate', json={'revision': changed.json()['revision']})
    assert checked.status_code == 200, checked.text
    assert checked.json()['validation']['current']
    assert client.post(endpoint+'/submit', json=submission(checked.json())).status_code == 409
    with catalog.connect() as db:
        assert not db.execute('SELECT 1 FROM walmart_accounts').fetchone()
        assert not db.execute('SELECT 1 FROM walmart_listing_attempts').fetchone()
        report = json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents').fetchone()[0])
        assert report['test_only'] and not report['payloads']


@pytest.mark.parametrize('market', ['US', 'CA'])
def test_unbound_amazon_preview_keeps_source_market_and_currency(warehouse, monkeypatch, market):
    from catalog.models import ImportBundle
    from test_prelisting import product, inputs
    client, catalog, _, _ = warehouse
    source = 'Amazon_CA' if market == 'CA' else 'Amazon'
    catalog.ingest(ImportBundle(namespace='staging-amazon', label='sample', listings=[
        product(source=source, variants=[], copy={'title':'Old chair', 'description':'A chair for indoor seating',
                                    'features':['Wooden construction']},
                images=['https://example.com/chair.jpg'], price='50.00', stock='10',
                source_facts={'asin': 'B000000000', 'currency': 'CAD' if market == 'CA' else 'USD', 'original_price': '50.00'}),
    ]))
    monkeypatch.setenv('CATALOG_ENVIRONMENT', 'staging')
    plan = inputs(client, filters={'source': source})
    batch, _ = create(client, plan)
    endpoint = f"/api/prelisting/batches/{batch['id']}/walmart"
    result = client.post(endpoint+'/prepare')
    assert result.status_code == 200, result.text
    draft = result.json()
    assert draft['marketplace'] == market
    assert draft['currency'] == ('CAD' if market == 'CA' else 'USD')
    assert draft['canada_specs_ready'] and draft['test_only']
    draft['rows'][0]['product_type'] = PRODUCT_TYPE
    saved = client.patch(endpoint, json={key: draft[key] for key in ('revision', 'version', 'rows')})
    assert saved.status_code == 200, saved.text
    checked = client.post(endpoint+'/validate', json={'revision': saved.json()['revision']})
    assert checked.status_code == 200, checked.text
    assert checked.json()['validation']['test_only']
    monkeypatch.setattr('catalog.listing_vision.fetch_image', lambda url: picture())
    model = DraftModel()
    publisher = client.app.state.walmart_publisher
    monkeypatch.setattr(publisher, 'session', lambda *a, **k: pytest.fail('Unexpected Walmart call'))
    job = start_job(catalog, publisher, batch['id'], ai=model, schedule=False)
    assert job['state'] == 'queued', job
    run_job(catalog, publisher, job['id'], model)
    status = client.get(endpoint+'/generation').json()['job']
    assert status['state'] == 'complete', status
    assert status['report']['readiness_current']


def test_real_binding_on_staging_uses_official_specs_and_rejects_test_reports(publishing, monkeypatch):
    from catalog.listing_prerequisites import validation_problem
    from catalog.walmart_publishing import binding, document
    from test_walmart_publishing import PT, ready
    client, catalog, _, _, batch, endpoint, remote = publishing
    monkeypatch.setenv('CATALOG_ENVIRONMENT', 'staging')
    assert not client.get(endpoint).json()['test_only']
    assert client.post(endpoint+'/taxonomy').json()['items'][0]['name'] == PT
    draft = ready(publishing)
    assert not draft['validation']['test_only']
    with catalog.connect() as db:
        report = json.loads(document(db, batch['id'])['validation_json'])
        report['test_only'] = True
        _, bound = binding(db, draft['store']['id'])
        assert '测试校验' in validation_problem(db, document(db, batch['id']), bound, report)
        assert '测试校验' in validation_problem(db, document(db, batch['id']), bound, report, allow_test=True)

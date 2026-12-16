import copy
import json

import pytest

from catalog.canada_tax_codes import (library, search, fill_tax_code, errors, unavailable,
                                      synchronize_tax_codes, FamilyTaxCodes)
from catalog.listing_ai_client import ListingAIError
from catalog.listing_generation import fill_row, source_facts
from catalog.walmart_canada import official_bundle
from test_listing_generation import listing, AI
from test_walmart_canada_publishing import ca_publishing, canada, vault, settings


class TaxAI(AI):
    def __init__(self, code=2040175):
        super().__init__()
        self.code = code

    def query(self, purpose, payload):
        if purpose == 'canada_tax_group':
            self.calls.append((purpose, payload))
            path = library()['entries'][self.code]['path']
            gid = next(g['id'] for g in payload['groups'] if g['path'] == path)
            return dict(source_sku=payload['source_sku'], group_id=gid)
        if purpose == 'canada_tax_code':
            self.calls.append((purpose, payload))
            return dict(source_sku=payload['source_sku'], code=self.code,
                        refs=['content.copy.title'], confidence=.96, reason='商品为家具，匹配表中的 Furniture')
        return super().query(purpose, payload)


def ca_row():
    row = listing()
    row['product_type'] = 'Furniture'
    return row


@pytest.fixture
def ca_family(ca_publishing):
    from test_amazon_import import import_market, A, B
    from test_prelisting import create, inputs
    c, catalog, _, _, _ = ca_publishing
    import_market(c, 'CA', '57.99', [A, B])
    batch, _ = create(c, inputs(c, filters={'source': 'Amazon_CA'}))
    base = f"/api/prelisting/batches/{batch['id']}/walmart"
    doc = c.post(base + '/prepare').json()
    assert len(doc['rows']) == 2
    return c, catalog, batch['id'], base, doc


def test_manual_change_on_either_child_persists_for_family(ca_family):
    c, _, _, base, doc = ca_family
    for row in doc['rows']:
        row['product_type'] = 'Furniture'
    for index, code in [(0, 2040175), (1, 2038710), (0, None)]:
        orderable = doc['rows'][index]['orderable']
        if code:
            orderable['productTaxCode'] = code
        else:
            orderable.pop('productTaxCode')
        result = c.patch(base, json={k: doc[k] for k in ('revision', 'version', 'rows')})
        assert result.status_code == 200, result.text
        doc = c.get(base).json()
        assert [r['orderable'].get('productTaxCode') for r in doc['rows']] == [code, code]


def test_reused_legacy_template_shares_code_before_generation(ca_family):
    from test_prelisting import create, inputs
    c, catalog, bid, base, doc = ca_family
    for row in doc['rows']:
        row['product_type'] = 'Furniture'
    doc['rows'][1]['orderable']['productTaxCode'] = 2040175
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?',
                   (json.dumps(doc['rows']), bid))
    lid = doc['rows'][0]['listing_id']
    clone, _ = create(c, inputs(c, filters={'source': 'Amazon_CA'}, brand='AnotherBrand',
                                template_batches={lid: bid}))
    saved = c.get(f"/api/prelisting/batches/{clone['id']}/walmart").json()
    assert [r['orderable'].get('productTaxCode') for r in saved['rows']] == [2040175, 2040175]
    assert 'productTaxCode' not in c.get(base).json()['rows'][0]['orderable']


def test_family_sync_preserves_locked_invalid_and_unrelated_rows():
    rows = [dict(ca_row(), platform_sku=str(i)) for i in range(6)]
    rows[0]['orderable']['productTaxCode'] = 2040175
    rows[1]['orderable']['productTaxCode'] = 2038710
    rows[2]['orderable']['productTaxCode'] = 9999999
    rows[3]['listing_id'] = 'another'
    latest = {'1': {'status': 'published'}, '4': {'status': 'processing'}, '5': {'status': 'failed'}}
    synchronize_tax_codes(rows, latest, official_bundle()['specs'])
    assert [r['orderable'].get('productTaxCode') for r in rows] == [
        2040175, 2038710, 9999999, None, None, 2040175]


def test_family_tax_reuses_saved_codes_and_does_not_cache_failure():
    schema = official_bundle()['specs']['Furniture']
    rows = [dict(ca_row(), platform_sku=str(i), source_sku=str(i)) for i in range(3)]
    rows[2]['listing_id'] = 'another'
    rows[2]['orderable']['productTaxCode'] = 2038710
    shared = FamilyTaxCodes(rows)
    ai = TaxAI()
    assert shared.fill(rows[0], schema, {}, ai, {})  # No usable evidence on the first child.
    assert not shared.fill(rows[1], schema, {'content.copy': {'title': 'Wood chair'}}, ai, {})
    ai.calls.clear()
    assert not shared.fill(rows[0], schema, {}, ai, {})
    assert rows[0]['orderable']['productTaxCode'] == 2040175
    resumed = FamilyTaxCodes(rows)
    child = dict(ca_row(), listing_id='another', platform_sku='new')
    assert not resumed.fill(child, schema, {}, ai, {})
    assert child['orderable']['productTaxCode'] == 2038710
    assert not ai.calls


@pytest.mark.parametrize('fail_second', [False, True])
def test_generation_classifies_once_and_persists_to_all_children(ca_family, monkeypatch, fail_second):
    from catalog.listing_generation_jobs import start_job, run_job
    from catalog.walmart_publishing import document
    from test_images import picture
    c, catalog, bid, base, doc = ca_family

    def collected(catalog, job, report, progress, checked):
        with catalog.connect() as db:
            return document(db, job['batch_id'])

    def facts(catalog, source, item, variant, ai):
        if fail_second and variant['platform_sku'] == doc['rows'][1]['platform_sku']:
            raise ListingAIError('模拟子体采集失败')
        return source_facts(source, item, variant), {'state': 'complete'}

    monkeypatch.setattr('catalog.listing_preparation_source.collect_before_generation', collected)
    monkeypatch.setattr('catalog.listing_generation_jobs.choose_type',
                        lambda *args: ('Furniture', dict(kind='ai_source', refs=['category'], reason='家具')))
    monkeypatch.setattr('catalog.listing_generation_jobs.supplement_facts', facts)
    monkeypatch.setattr('catalog.listing_vision.fetch_image', lambda url: picture())
    monkeypatch.setenv('CATALOG_PUBLIC_ORIGIN', 'https://catalog.example.test')
    ai = TaxAI()
    publisher = c.app.state.walmart_publisher
    job = start_job(catalog, publisher, bid, ai=ai, schedule=False, source_mode='server')
    run_job(catalog, publisher, job['id'], ai)
    final = c.get(base + '/generation').json()['job']
    assert final['state'] == 'complete', final
    assert [p for p, _ in ai.calls if p.startswith('canada_tax')] == ['canada_tax_group', 'canada_tax_code']
    assert [r['orderable'].get('productTaxCode') for r in c.get(base).json()['rows']] == [2040175, 2040175]


def test_imported_codes_complete_and_traceable():
    data = library()
    assert len(data['entries']) == data['source']['count'] == 8227
    assert data['source']['version'] == '2026-05'
    entry = data['entries'][2040175]
    assert entry['description'] == 'Furniture' and entry['source_row'] == 1236
    assert search(code='2040175')['items'][0]['code'] == 2040175
    assert search('furniture')['total'] > 0
    assert search('nonsense keyword')['items'] == []
    assert search(offset=50)['items'][0]['code'] != search()['items'][0]['code']
    assert not unavailable(dict(description='(Reserved for Canada) Food'))
    assert unavailable(dict(description='Reserved – Previously applied to goods'))


@pytest.mark.parametrize('source', ['Amazon_CA', 'GigaB2B_CA'])
def test_all_canadian_sources_classify_from_same_code_library(source):
    row = ca_row(); schema = official_bundle()['specs']['Furniture']; original = copy.deepcopy(schema)
    variant = dict(sku=row['source_sku'], asin='B000000001', content={'copy': {'title': 'Wooden bed frame'}})
    product = dict(source=source, sku=row['source_sku'], variants=[dict(sku=row['source_sku'], asin='B000000001')],
                   source_facts={'giga': {'detail': {'sku': row['source_sku'], 'productName': 'Wooden bed frame'}}})
    facts = source_facts(product, {'category': 'Beds'}, variant)
    ai = TaxAI(); audit = {}
    filled, issues = fill_row(row, schema, facts, ai, audit)
    assert filled['orderable']['productTaxCode'] == 2040175
    assert not any(i['path'] == 'orderable.productTaxCode' for i in issues)
    assert 'productTaxCode' not in row['orderable']  # No mutation of caller/shared schema.
    assert schema == original
    evidence = audit['orderable.productTaxCode']
    assert evidence['matrix_version'] == '2026-05' and evidence['source_row'] == 1236
    assert evidence['kind'] == 'ai_source' and evidence['description'] == 'Furniture'
    assert [purpose for purpose, _ in ai.calls if purpose.startswith('canada_tax')] == ['canada_tax_group', 'canada_tax_code']
    for purpose, payload in ai.calls:
        if purpose == 'required_attributes':
            assert 'orderable.productTaxCode' not in payload['fields']


def test_manual_and_source_codes_preserved_without_ai():
    row = ca_row(); schema = official_bundle()['specs']['Furniture']
    class NoAI:
        def query(self, *args):
            raise AssertionError('No AI needed')
    row['orderable']['productTaxCode'] = 2038710
    assert not fill_tax_code(row, schema, {}, NoAI(), {})
    assert row['orderable']['productTaxCode'] == 2038710
    row['orderable'].pop('productTaxCode')
    audit = {}
    assert not fill_tax_code(row, schema, {'content.attributes': {'productTaxCode': 2040175}}, NoAI(), audit)
    assert row['orderable']['productTaxCode'] == 2040175
    assert audit['orderable.productTaxCode']['kind'] == 'source'


@pytest.mark.parametrize('fault', ['sku', 'code', 'other_group', 'refs', 'confidence', 'group', 'unavailable'])
def test_ai_cannot_invent_codes_or_cross_sku_or_group(fault):
    class Bad(TaxAI):
        def query(self, purpose, payload):
            if fault == 'unavailable':
                raise ListingAIError('测试 AI 不可用')
            result = super().query(purpose, payload)
            if purpose == 'canada_tax_group' and fault == 'group':
                result['group_id'] = []
            if purpose == 'canada_tax_code':
                if fault == 'sku': result['source_sku'] = 'another-sku'
                if fault == 'code': result['code'] = 9999999
                if fault == 'other_group': result['code'] = 2051871
                if fault == 'refs': result['refs'] = ['content.copy.invented']
                if fault == 'confidence': result['confidence'] = True
            return result
    row = ca_row(); audit = {}
    issues = fill_tax_code(row, official_bundle()['specs']['Furniture'],
                           {'content.copy': {'title': 'Wood chair'}}, Bad(), audit)
    assert issues and issues[0]['path'] == 'orderable.productTaxCode'
    assert 'productTaxCode' not in row['orderable'] and not audit


def test_invalid_manual_code_blocks_validation_without_replacement():
    row = ca_row(); row['orderable']['productTaxCode'] = 9999999
    schema = official_bundle()['specs']['Furniture']
    assert errors(row, schema)
    assert fill_tax_code(row, schema, {}, TaxAI(), {})
    assert row['orderable']['productTaxCode'] == 9999999
    assert errors(row, {k: v for k, v in schema.items() if k != '_ca'}) == []


def test_canadian_tax_search_endpoint_and_submission_validation(ca_publishing):
    c, _, _, base, _ = ca_publishing
    result = c.get(base + '/canada/tax-codes', params={'q': 'furniture'})
    assert result.status_code == 200, result.text
    assert any(e['code'] == 2040175 for e in result.json()['items'])
    assert c.get(base + '/canada/tax-codes', params={'code': '2040175'}).json()['items'][0]['source_row'] == 1236
    assert c.get(base + '/canada/tax-codes', params={'offset': -1}).status_code == 422
    assert c.get(base + '/canada/tax-codes', params={'limit': 101}).status_code == 422
    doc = c.get(base).json()
    c.post(base + '/nodes')
    for row in doc['rows']:
        row['product_type'] = 'Furniture'
        c.post(base + '/spec', json=row)
        row['orderable']['productTaxCode'] = 9999999
    saved = c.patch(base, json={k: doc[k] for k in ('revision', 'version', 'rows')}).json()
    checked = c.post(base + '/validate', json={'revision': saved['revision']}).json()
    for result in checked['validation']['rows'].values():
        assert any(i['path'] == 'orderable.productTaxCode' and '税码表' in i['message'] for i in result['errors'])


def test_us_does_not_use_canadian_tax_codes():
    from test_walmart_publishing import spec
    row = listing(); row['orderable']['productTaxCode'] = 9999999
    assert fill_tax_code(row, spec(), {}, TaxAI(), {}) == []
    assert errors(row, spec()) == []


def test_tax_code_reference_wrapper_and_numeric_group_id_are_normalized():
    class Wrapped(TaxAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if purpose == 'canada_tax_group': result['group_id'] = int(result['group_id'])
            if purpose == 'canada_tax_code': result['refs'] = ['facts.content.copy.title']
            return result
    row=ca_row(); audit={}
    assert not fill_tax_code(row, official_bundle()['specs']['Furniture'],
                            {'content.copy':{'title':'Wood chair'}}, Wrapped(), audit)
    assert audit['orderable.productTaxCode']['refs'] == ['content.copy.title']


def test_tax_code_invalid_response_retries_with_specific_feedback():
    class Retry(TaxAI):
        attempts = 0
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if purpose == 'canada_tax_code':
                self.attempts += 1
                assert payload['valid_fact_refs'] == ['content.copy']
                if self.attempts == 1:
                    result['refs'] = ['invented.title']
                else:
                    assert '来源引用' in payload['retry_feedback']
            return result
    row=ca_row(); ai=Retry()
    assert not fill_tax_code(row, official_bundle()['specs']['Furniture'],
                            {'content.copy':{'title':'Wood chair'}}, ai, {})
    assert ai.attempts == 2 and row['orderable']['productTaxCode'] == 2040175


def test_tax_code_repeated_failure_keeps_specific_diagnostic():
    class Bad(TaxAI):
        def query(self,purpose,payload):
            result=super().query(purpose,payload)
            if purpose=='canada_tax_code': result['refs']=['missing.path']
            return result
    row=ca_row(); ai=Bad()
    issues=fill_tax_code(row,official_bundle()['specs']['Furniture'],
                         {'content.copy':{'title':'Wood chair'}},ai,{})
    assert '来源引用' in issues[0]['message']
    assert len([p for p,_ in ai.calls if p=='canada_tax_code']) == 2
    assert 'productTaxCode' not in row['orderable']
    assert unavailable(dict(description='(Reserved for China) Taxable items'))


def test_specific_pet_code_is_visible_before_selecting_generic_group():
    class Inspect(TaxAI):
        def query(self, purpose, payload):
            if purpose == 'canada_tax_group':
                hint = next(h for h in payload['matching_description_hints'] if h['code'] == 2052096)
                group = next(g for g in payload['groups'] if g['id'] == hint['group_id'])
                assert group['path'] == library()['entries'][2052096]['path']
            return super().query(purpose,payload)
    row=ca_row()
    assert not fill_tax_code(row, official_bundle()['specs']['Furniture'],
        {'content.copy':{'title':'Detachable Metal Wire Kennel, Cat Crate & Pet Playpen'}}, Inspect(), {})

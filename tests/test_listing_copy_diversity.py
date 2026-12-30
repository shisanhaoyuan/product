"""Cross-store history, exact identity, retry boundaries and atomic acceptance."""
import copy
import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from catalog import listing_copy_registry as registry
from catalog.database import write_lock
from catalog.db import Catalog
from catalog.listing_ai_client import AIRequestTimeout
from catalog.listing_copy_diversity import differentiate
from test_listing_generation import AI, generation_image_downloads, listing, publishing, settings, spec, vault, warehouse
from test_listing_generation_parallel import generate
from test_listing_templates import create, target
from test_walmart_publishing import ready


def test_exact_threshold_brand_noise_and_permutation():
    visible = dict(brand='New Brand', productName='ＮＥＷ Brand <b>Solid</b> Oak—Chair!',
                   keyFeatures=['Wood frame', 'Red fabric'])
    other = dict(brand='Other', productName='Other Solid Oak Chair', keyFeatures=['red fabric!', 'Wood FRAME'])
    assert set(registry.conflicts(visible, {registry.signature(other)})) == set(registry.FIELDS)
    prefix = 'abcdefghijklmnopqrstuv'
    history = {(prefix+'wxy', ())}
    assert not registry.title_similarity({'productName':prefix+'123'}, history)  # exactly 88%
    assert not registry.conflicts({'productName':prefix+'w23'}, history)
    assert registry.title_similarity({'productName':prefix+'w23'}, history) == .92


def pair():
    row = listing()
    row['visible'].update(productName='NewBrand Red Oak Dining Chair, 24 Inch',
                          keyFeatures=['Solid wood frame.', 'Red fabric seat.'])
    facts = {'content.copy': {'title':'Red Oak Dining Chair, 24 Inch',
                              'features':['Solid wood frame with oak legs.', 'Red fabric seat with a cushion.']},
             'content.attributes': {'Color':'Red'}}
    return row, facts


class Writer(AI):
    def query(self, purpose, payload):
        assert purpose == 'listing_copy_diversity'
        self.calls.append((purpose, payload))
        return dict(source_sku=payload['source_sku'],
            productName=dict(text='24 Inch Dining Chair with Oak Legs, Red Fabric Seat',
                             refs=['content.copy.title', 'content.copy.features.0', 'content.copy.features.1']),
            keyFeatures=[dict(text='Oak legs and a solid wood frame.', refs=['content.copy.features.0']),
                         dict(text='A cushion for the red fabric seat.', refs=['content.copy.features.1'])])


def test_differentiates_only_the_two_fields_and_only_once():
    row,facts = pair()
    before, ai, audit = copy.deepcopy(row), Writer(), {}
    past = {registry.signature(row['visible'])}
    result = differentiate(row, spec(), facts, ai, ['NewBrand'], audit, past)
    assert result['status'] == 'rewritten', result
    assert row['visible']['productName'].startswith('NewBrand 24 Inch')
    assert len(audit['visible.keyFeatures']['item_refs']) == 2
    assert 'solid wood frame' in result['phrases']
    assert differentiate(row, spec(), facts, ai, ['NewBrand'], audit, past)['status'] == 'checked'
    assert len(ai.calls) == 1 and ai.calls[0][1]['feature_count'] == 2
    for field in registry.FIELDS:
        before['visible'][field] = row['visible'][field]
    assert before == row


@pytest.mark.parametrize('outcome', ['locked', 'invalid', 'no_evidence', 'better', 'unchanged'])
def test_near_title_is_optional_and_does_not_change_features(outcome):
    row, facts = pair()
    before = copy.deepcopy(row)
    past = {(registry.signature(row['visible'])[0] + 's', ())}
    class TitleOnly(Writer):
        def query(self, purpose, payload):
            assert list(payload['fields']) == ['productName']
            proposal = super().query(purpose, payload)
            proposal.pop('keyFeatures')
            if outcome == 'invalid':
                proposal['productName']['text'] += ' 97'
            if outcome == 'unchanged':
                proposal['productName']['text'] = facts['content.copy']['title']
            return proposal
    ai = TitleOnly()
    provenance = {'visible.productName': {'manual_locked': outcome == 'locked'}}
    result = differentiate(row, spec(), {} if outcome == 'no_evidence' else facts,
                           ai, ['NewBrand'], provenance, past)
    assert result['status'] == ('rewritten' if outcome == 'better' else 'checked')
    assert len(ai.calls) == (0 if outcome in ('locked','no_evidence') else 1)
    if outcome == 'better':
        assert not registry.title_similarity(row['visible'], past)
        before['visible']['productName'] = row['visible']['productName']
    assert row == before


def test_history_rewrite_cleans_original_brand_and_uses_only_supported_equivalents():
    row, facts = pair()
    facts['content.copy']['title'] = 'NorthBay Red Oak Folding Dining Chair, 24 Inch'
    past = {(registry.signature(row['visible'])[0], ())}
    class Rewrite(AI):
        def query(self, purpose, payload):
            assert payload['equivalents']['folding'] == 'foldable'
            assert 'NorthBay' not in payload['evidence']['content.copy.title']
            return dict(source_sku=payload['source_sku'], productName=dict(
                text='Ｎｏｒｔｈ\u200bＢａｙ 24 Inch Foldable Dining Chair, Red Oak', refs=['content.copy.title']))
    audit = differentiate(row, spec(), facts, Rewrite(), ['NewBrand', 'NorthBay'], {}, past)
    assert audit['status'] == 'rewritten'
    assert row['visible']['productName'] == 'NewBrand 24 Inch Foldable Dining Chair, Red Oak'


def test_history_retry_cannot_replace_compact_title_with_long_supplier_list():
    row, facts = pair()
    facts['content.copy']['title'] = ('Red Record Player Stand with Adjustable Guitar Stand, '
                                      'Vinyl Storage Up to 150 Albums, End Table for Music Room')
    row['visible']['productName'] = 'NewBrand Red Record Player Stand with Adjustable Guitar Stand'
    past = {(registry.signature(row['visible'])[0], ())}
    class Retry(AI):
        def query(self, purpose, payload):
            assert payload['max_title_body'] == 66
            self.calls.append(purpose)
            body = 'Record Player Stand with Adjustable Guitar Stand, Red'
            if 'rejected' not in payload:
                body += ', Vinyl Storage Up to 150 Albums, End Table for Music Room'
            return dict(source_sku=payload['source_sku'], productName=dict(text=body, refs=['content.copy.title']))
    ai = Retry()
    audit = differentiate(row, spec(), facts, ai, ['NewBrand'], {}, past)
    assert audit['status'] == 'rewritten' and len(ai.calls) == 2
    assert row['visible']['productName'] == 'NewBrand Record Player Stand with Adjustable Guitar Stand, Red'


@pytest.mark.parametrize('size', ['140 x 152 cm', '55-Inch L-Shaped', '55 x 60 Inches'])
def test_history_rewrite_keeps_one_verified_dimension_group(size):
    row, facts = pair()
    original = 'Mission 55 x 60 Inch L-Shape Home Office Computer Desk, Oak 140 x 152 cm, Reversible Desktop Design'
    facts['content.copy']['title'] = original
    facts['content.attributes'] = {'Color': 'Oak', 'Size': size}
    row['visible']['productName'] = 'NewBrand ' + original
    past = {(registry.signature(row['visible'])[0], ())}
    body = 'Oak L-Shape Computer Desk for Home Office, 55 x 60 Inch'
    class Desk(AI):
        def query(self, purpose, payload):
            assert '59.84' not in str(payload['evidence'])
            return dict(source_sku=payload['source_sku'], productName=dict(text=body, refs=['content.copy.title']))
    audit = differentiate(row, spec(), facts, Desk(), ['NewBrand'], {}, past)
    assert audit['status'] == 'rewritten' and audit['attempts'] == 1, audit
    assert row['visible']['productName'] == 'NewBrand ' + body


def test_failed_proposal_is_not_a_saved_title_error():
    row, facts = pair()
    past = {registry.signature(row['visible'])}
    class MissingColor(Writer):
        def query(self, purpose, payload):
            proposal = super().query(purpose, payload)
            proposal['productName']['text'] = '24 Inch Oak Dining Chair'
            return proposal
    audit = differentiate(row, spec(), facts, MissingColor(), ['NewBrand'], {}, past)
    assert '标题缺少' in audit['proposal_error']
    row['visible']['productName'] = 'NewBrand 24 Inch Dining Chair, Red Oak'
    registry.review_saved(audit, row['visible'], past)
    audit.update(identity='id', snapshot=registry.snapshot_hash(row))
    mapping = {row['platform_sku']: (row['listing_id'], row['source_sku'], 'id')}
    errors = []
    registry.readback(row, mapping, {'copy_audit': audit}, errors)
    assert errors == [{'path': 'visible.keyFeatures', 'message': '文案待复核：卖点整组重复，仅调整顺序无效'}]
    legacy = dict(status='review', reason=audit['proposal_error'], identity='id', snapshot=audit['snapshot'])
    entry = dict(copy_audit=legacy, state='review')
    assert not registry.recheck_saved([row], {row['platform_sku']: entry}, mapping, {'id': past}, preserve=True)
    resumed_errors = []
    registry.readback(row, mapping, entry, resumed_errors)
    assert resumed_errors == errors
    row['visible']['keyFeatures'] = ['Other verified features.']
    registry.review_saved(audit, row['visible'], past)
    assert audit['status'] == 'checked'


def test_near_title_does_not_interfere_with_exact_feature_rewrite():
    row, facts = pair()
    title, group = registry.signature(row['visible'])
    class FeaturesOnly(Writer):
        def query(self, purpose, payload):
            assert list(payload['fields']) == ['keyFeatures']
            proposal = super().query(purpose, payload)
            proposal.pop('productName')
            return proposal
    past = {(title + 's', group)}
    audit = differentiate(row, spec(), facts, FeaturesOnly(), ['NewBrand'],
                          {'visible.productName': {'manual_locked':True}}, past)
    assert audit['status'] == 'rewritten'
    assert registry.title_similarity(row['visible'], past) and not registry.conflicts(row['visible'], past)


def test_exact_title_rewrite_can_still_be_similar_to_another_title():
    row, facts = pair()
    past = {(registry.signature(row['visible'])[0], ()),
            (registry.normalize('24 Inch Dining Chair with Oak Legs, Red Fabric Seats'), ())}
    class TitleOnly(Writer):
        def query(self, purpose, payload):
            proposal = super().query(purpose, payload)
            proposal.pop('keyFeatures')
            return proposal
    audit = differentiate(row, spec(), facts, TitleOnly(), ['NewBrand'], {}, past)
    assert audit['status'] == 'rewritten' and audit['attempts'] == 1
    assert registry.title_similarity(row['visible'], past) and not registry.conflicts(row['visible'], past)


@pytest.mark.parametrize('problem', ['other', 'number', 'unit', 'refs', 'color', 'count', 'reorder', 'extra', 'locked'])
def test_rejected_proposals_cannot_replace_copy(problem):
    row,facts = pair()
    before = copy.deepcopy(row)
    audit = {'visible.keyFeatures': {'manual_locked':True}} if problem=='locked' else {}
    class Bad(Writer):
        def query(self, purpose, payload):
            out = super().query(purpose, payload)
            if problem == 'other':
                out['source_sku'] = 'W2'
            if problem == 'number':
                out['keyFeatures'][0]['text'] += ' 12'
            if problem == 'unit':
                out['productName']['text'] = 'Red Dining Chair with Oak Legs, 24 lb'
            if problem == 'refs':
                out['keyFeatures'][0]['refs'] = ['content.copy.features.7']
            if problem == 'color':
                out['productName']['text'] = '24 Inch Oak Dining Chair'
            if problem == 'count':
                out['keyFeatures'].pop()
            if problem == 'reorder':
                for point, previous in zip(out['keyFeatures'], before['visible']['keyFeatures']):
                    point['text'] = previous
                out['keyFeatures'].reverse()
            if problem == 'extra':
                out['price'] = 12
            return out
    ai = Bad()
    result = differentiate(row, spec(), facts, ai, ['NewBrand'], audit, {registry.signature(row['visible'])})
    assert result['status'] == 'review' and row == before
    assert len(ai.calls) == (0 if problem=='locked' else 2)
    if ai.calls:
        assert ai.calls[-1][1]['feedback'] and 'rejected' in ai.calls[-1][1]


def test_template_history_uses_source_identity_not_row_or_store_sku(publishing):
    client, catalog, _, _, batch, base, _ = publishing
    doc = ready(publishing)
    dest,_ = create(client,target(publishing))
    with catalog.connect() as db:
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (dest['id'],)).fetchone()[0])
        mapping, past, incomplete = registry.history(db,dest['id'],basis)
        assert not incomplete
        clone = client.get(f"/api/prelisting/batches/{dest['id']}/walmart").json()['rows']
        for row in reversed(clone):
            key = registry.matched(row,mapping)
            original = next(r for r in doc['rows'] if r['source_sku']==row['source_sku'])
            assert key and past[key] == {registry.signature(original['visible'])}
            assert row['platform_sku'] != original['platform_sku']
        assert not registry.reusable(db,dest['id'],basis,clone,None)
        clone[0]['source_sku'] = clone[1]['source_sku']
        with pytest.raises(ValueError):
            registry.matched(clone[0],mapping)


def test_unverifiable_legacy_row_does_not_affect_other_selected_skus(publishing):
    client, catalog, _, _, batch, _, _ = publishing
    rows = ready(publishing)['rows']
    dest, _ = create(client,target(publishing))
    clone = client.get(f"/api/prelisting/batches/{dest['id']}/walmart").json()['rows']
    rows[0]['platform_sku'] = 'unmapped'
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?',
                   (json.dumps(rows),batch['id']))
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (dest['id'],)).fetchone()[0])
        mapping, past, incomplete = registry.history(db,dest['id'],basis)
        assert incomplete == {registry.matched(clone[0], mapping)}
        assert registry.matched(clone[1], mapping) in past
        _, selected, incomplete = registry.history(db,dest['id'],basis,{clone[1]['platform_sku']})
        assert not incomplete and set(selected) == {registry.matched(clone[1],mapping)}


def test_job_preserves_duplicate_for_review_and_does_not_register_failed_proposal(publishing):
    client, catalog, _, _, batch, base, remote = publishing
    rows = ready(publishing)['rows']
    with catalog.connect() as db:
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])
        key = registry.matched(rows[0],registry.identities(basis))
        registry.register(db, {'batch_id':'old','store_id':1}, rows[0],key,'source')
    doc, job = generate(publishing, AI())
    assert job['state']=='complete', job
    failed, other = [job['report']['rows'][r['platform_sku']] for r in rows]
    assert failed['state']=='review' and '文案待复核' in str(failed['issues'])
    assert other['state']=='complete'
    assert not remote.posts
    with catalog.connect() as db:
        records = db.execute('SELECT platform_sku FROM listing_copy_registry WHERE batch_id=?',(batch['id'],)).fetchall()
        assert [record[0] for record in records] == [rows[1]['platform_sku']]


def test_job_rewrites_and_reopens_and_preserves_unrelated_progress(publishing):
    client, catalog, _, _, batch, base, remote = publishing
    rows = ready(publishing)['rows']
    with catalog.connect() as db:
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])
        ids = registry.identities(basis)
        key = registry.matched(rows[0],ids)
        registry.register(db, {'batch_id':'other','store_id':2}, rows[0], key, 'old')
        mapping, past, _ = registry.history(db,batch['id'],basis)
        entries = {r['platform_sku']: {'state':'complete'} for r in rows}
        conflicts = registry.recheck_saved(rows,entries,mapping,past,preserve=True)
        assert all(entry['state'] == 'complete' for entry in entries.values())
        assert list(conflicts) == [rows[0]['platform_sku']]
        assert any(issue['path'] == 'visible.productName' for issue in conflicts[rows[0]['platform_sku']])
        registry.recheck_saved(rows,entries,mapping,past)
        assert [entries[r['platform_sku']]['state'] for r in rows] == ['pending','complete']

    class Retry(AI):
        def query(self, purpose, payload):
            if purpose != 'listing_copy_diversity':
                return super().query(purpose,payload)
            refs = ['content.copy.title','content.copy.features.0']
            return dict(source_sku=payload['source_sku'] if 'rejected' in payload else 'wrong',
                        productName=dict(text='Solid Wood Chair',refs=refs),
                        keyFeatures=[dict(text='Chair made of solid wood.',refs=refs)])

    doc, job = generate(publishing, Retry())
    entry = job['report']['rows'][rows[0]['platform_sku']]
    assert entry['state']=='complete' and entry['copy_audit']['attempts']==2, entry['issues']
    assert entry['copy_audit']['status']=='rewritten'
    with catalog.connect() as db:
        saved = json.loads(db.execute('SELECT rows_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])[0]
        assert saved['visible']['productName']=='NewBrand Solid Wood Chair'
        assert saved['visible']['keyFeatures']==['Chair made of solid wood.']
        assert saved['orderable']==rows[0]['orderable'] and not remote.posts
        assert registry.reusable(db,batch['id'],basis,doc['rows'],None)
    errors = []
    saved['visible']['keyFeatures'] = ['Different after saving']
    registry.readback(saved,mapping,entry,errors)
    assert errors and entry['copy_audit']['status']=='review'


def test_optional_timeout_does_not_lower_valid_count_or_reset_progress(publishing):
    client, catalog, _, _, batch, base, remote = publishing
    rows = ready(publishing)['rows']
    sku = rows[0]['platform_sku']
    old = copy.deepcopy(rows[0])
    old['visible']['productName'] += 's'
    old['visible']['keyFeatures'] = ['Another fact']
    with catalog.connect() as db:
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])
        key = registry.matched(old,registry.identities(basis))
        registry.register(db, {'batch_id':'old','store_id':1}, old,key,'source')
    class Timeout(AI):
        def query(self, purpose, payload):
            if purpose == 'listing_copy_diversity':
                raise AIRequestTimeout()
            return super().query(purpose, payload)
    doc, job = generate(publishing, Timeout())
    entry = job['report']['rows'][sku]
    assert job['state'] == entry['state'] == 'complete' and not entry['issues']
    assert entry['copy_audit']['attempts'] == 1 and '不影响审核' in entry['copy_warning']
    assert doc['validation']['valid_count'] == len(rows)
    assert doc['rows'][0]['visible']['productName'] == rows[0]['visible']['productName']
    light = client.get(base+'/generation', params={'detail_sku':rows[1]['platform_sku']}).json()['job']
    assert light['report']['rows'][sku]['copy_warning'] == entry['copy_warning']
    with catalog.connect() as db:
        assert registry.reusable(db,batch['id'],basis,doc['rows'],None)
        mapping, past, _ = registry.history(db,batch['id'],basis)
        registry.recheck_saved(doc['rows'],job['report']['rows'],mapping,past)
        assert entry['state']=='complete' and not remote.posts


@pytest.mark.parametrize('backend', ['sqlite','postgres'])
@pytest.mark.parametrize('same_title', [True, False])
def test_concurrent_only_exact_matches_excluded(tmp_path,backend,same_title):
    if backend == 'postgres' and not os.getenv('JIWU_TEST_COPY_DB'):
        pytest.skip('requires an isolated local PostgreSQL database')
    catalog = Catalog(os.environ['JIWU_TEST_COPY_DB'] if backend == 'postgres' else tmp_path/'catalog.db')
    barrier = threading.Barrier(6)
    key = uuid.uuid4().hex
    def compete(i):
        row,_ = pair()
        if not same_title:
            row['visible']['productName'] += ' ' + str(i)
        row['visible']['keyFeatures'] = [f'Different point {i}']
        job = dict(batch_id=str(i),store_id=i)
        barrier.wait(timeout=10)
        try:
            with catalog.connect() as db:
                write_lock(db,batch_id=str(i))
                registry.register(db,job,row,key,'source')
            return True
        except registry.ConcurrentCopy:
            return False
    expected = 1 if same_title else 6
    with ThreadPoolExecutor(6) as executor:
        assert sum(executor.map(compete,range(6))) == expected
    with catalog.connect() as db:
        assert len(list(registry.registered(db,'other',[key]))) == expected
    catalog.close()

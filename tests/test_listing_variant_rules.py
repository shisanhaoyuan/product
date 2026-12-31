import copy
import json

import pytest

from catalog.listing_variant_rules import mapped_source
from catalog.listing_variants import plan, variant_value
from catalog.walmart_listing_schema import sections
from test_listing_variants import family, variant_publishing
from test_walmart_publishing import ready, PT, submission
from test_walmart_accounts import vault


def setup_rules(columns, fields):
    rows, basis, schemas = family()
    shape = sections(schemas[PT], PT)['visible']['properties']
    shape.update(fields)
    shape['variantAttributeNames']['items']['enum'] = list(fields)
    for row, attrs in zip(basis['items'][0]['variants'], columns):
        row['content']['attributes'] = attrs
    return rows, basis, schemas


def test_duplicate_count_repaired_from_raw_size_without_touching_business_fields():
    rows, basis, schemas = setup_rules([{'Size': '5-Tier (2 Pack)'}, {'Size': '5-Tier (1 Pack)'}],
                                      {'color': {'type': 'string', 'maxLength': 100}, 'count': {'type': 'integer'}})
    for n, row in enumerate(rows):
        row.update(orderable={'price': 50+n}, identification={'value': str(n)}, target_stock=10+n)
        row['visible'].update(count=1, color='Brown', shortDescription='Keep text', variantAttributeNames=['count'])
    before = copy.deepcopy(rows)
    group = plan(rows, basis, schemas, apply=True)[0]
    assert not group['errors'] and group['axes'] == ['color']
    assert [r['visible']['color'] for r in rows] == ['Brown', 'Brown']
    assert [variant_value(r, 'color') for r in rows] == ['Brown', 'Brown*5-Tier (1 Pack)']
    assert group['rule_mappings'][0]['method'] == 'combined_into_existing'
    assert group['rule_mappings'][0]['source'] == 'Size'
    for old, row in zip(before, rows):
        for field in ('orderable', 'identification', 'target_stock', 'listing_id', 'platform_sku', 'source_sku'):
            assert row[field] == old[field]
        for field in ('shortDescription', 'mainImageUrl', 'count'):
            assert row['visible'][field] == old['visible'][field]
    saved = copy.deepcopy(rows)
    assert not plan(rows, basis, schemas, apply=True)[0]['errors'] and rows == saved
    assert plan(rows, basis, schemas)[0]['rule_mappings'][0]['source_values']['SKU-0'] == '5-Tier (2 Pack)'


def test_all_exact_names_reserved_before_semantic_substitution():
    rows, basis, schemas = setup_rules([{'Colour': 'Brown', 'Size': '2 Pack'}, {'Colour': 'Black', 'Size': '1 Pack'}],
                                      {'color': {'type': 'string'}, 'finish': {'type': 'string'}})
    content = {v['platform_sku']: v['content'] for v in basis['items'][0]['variants']}
    props = sections(schemas[PT], PT)['visible']['properties']
    # Empty rankings after an attempted request trigger the Skill's local fallback.
    proposed, mappings = mapped_source(rows, content, ['finish', 'color'], props, preferences={})
    assert {m['source']: m['target'] for m in mappings} == {'Colour': 'color', 'Size': 'finish'}
    assert proposed[0]['visible']['color'] == 'Brown' and proposed[0]['visible']['finish'] == '2 Pack'
    # Result does not depend on source column/menu/SKU ordering.
    repeated, _ = mapped_source(list(reversed(rows)), content, ['color', 'finish'], props, preferences={})
    assert {r['platform_sku']: r['visible'] for r in repeated} == {r['platform_sku']: r['visible'] for r in proposed}


def test_overflow_merges_own_values_and_never_doubles_separator_or_loses_units():
    rows, basis, schemas = setup_rules([{'Color': 'Black', 'Size': '24 Inch', 'Weight': '55 lbs'},
                                      {'Color': 'Black', 'Size': '32 Inch', 'Weight': '65 lbs'}],
                                      {'color': {'type': 'string', 'maxLength': 100}})
    group = plan(rows, basis, schemas, apply=True)[0]
    assert not group['errors'] and group['axes'] == ['color']
    assert [r['visible']['color'] for r in rows] == ['Black', 'Black']
    assert [variant_value(r, 'color') for r in rows] == ['Black', 'Black*32 Inch']
    assert {m['method'] for m in group['rule_mappings']} == {'same_color_size'}
    snapshot = copy.deepcopy(rows)
    plan(rows, basis, schemas, apply=True)
    assert rows == snapshot


def test_explicit_primary_color_is_not_changed_by_child_overflow():
    rows, basis, schemas = setup_rules([{'Color': 'Black', 'Size': '24 Inch', 'Weight': '55 lbs'},
                                      {'Color': 'Black', 'Size': '32 Inch', 'Weight': '65 lbs'}],
                                      {'color': {'type': 'string', 'maxLength': 100}})
    rows[1]['visible']['isPrimaryVariant'] = 'Yes'
    group = plan(rows, basis, schemas, apply=True)[0]
    assert not group['errors'] and group['primary_sku'] == rows[1]['platform_sku']
    assert rows[1]['visible']['color'] == 'Black'
    assert rows[0]['visible']['color'] == 'Black'
    assert variant_value(rows[0], 'color') == 'Black*24 Inch'


def test_restricted_api_fields_and_missing_or_identical_sources_never_fabricate_difference():
    for color_shape in ({'type': 'string', 'enum': ['Red', 'Blue']}, {'type': 'string', 'maxLength': 3}):
        rows, basis, schemas = setup_rules([{'Size': '24 Inch'}, {'Size': '32 Inch'}], {'color': color_shape})
        result = plan(rows, basis, schemas, apply=True)[0]
        assert result['errors'] and not result['axes']
        assert all('color' not in row['visible'] for row in rows)
    for values in ([{'Size': '24 Inch'}, {}],
                   [{'ASIN': 'B000000001'}, {'ASIN': 'B000000002'}]):
        rows, basis, schemas = setup_rules(values, {'color': {'type': 'string'}})
        assert plan(rows, basis, schemas, apply=True)[0]['errors']


def test_multipack_not_selected_but_valid_independent_quantity_preserved():
    rows, basis, schemas = setup_rules([{'Color': 'Brown', 'Multipack Quantity': '2 Pack'}, {'Color': 'Brown', 'Multipack Quantity': '1 Pack'}],
                                      {'color': {'type': 'string'}, 'multipackQuantity': {'type': 'integer'}})
    for row in rows:
        row['visible']['multipackQuantity'] = 7
    group = plan(rows, basis, schemas, apply=True)[0]
    assert not group['errors'] and group['allowed_axes'] == ['color'] and group['axes'] == ['color']
    assert [r['visible']['color'] for r in rows] == ['Brown', 'Brown']
    assert [variant_value(r, 'color') for r in rows] == ['Brown*2 Pack', 'Brown']
    assert all(r['visible']['multipackQuantity'] == 7 for r in rows)


def test_manual_valid_group_and_submitted_family_are_not_overwritten():
    rows, basis, schemas = setup_rules([{'Size': '2 Pack'}, {'Size': '1 Pack'}], {'color': {'type': 'string'}})
    for n, row in enumerate(rows):
        row['visible'].update(color=['Manual Red', 'Manual Blue'][n], variantAttributeNames=['color'])
    group = plan(rows, basis, schemas, apply=True)[0]
    assert not group['errors'] and [r['visible']['color'] for r in rows] == ['Manual Red', 'Manual Blue']
    history = {r['platform_sku']: {'row': copy.deepcopy(r), 'status': 'success'} for r in rows}
    latest = {s: {'status': 'success'} for s in history}
    before = copy.deepcopy(rows)
    plan(rows, basis, schemas, history=history, latest=latest, apply=True)
    assert rows == before


def test_refresh_preserves_draft_price_only_for_legacy_quote(variant_publishing):
    from test_amazon_pricing import capture
    from catalog.listing_shared_collection import plan_amazon_sources
    from catalog.walmart_publishing import document
    from catalog.listing_preparation_source import refresh_amazon
    c, catalog, _, _, batch, base, _ = variant_publishing
    doc = ready(variant_publishing)
    item, = doc['basis']['items']
    first, other = item['variants']
    sku = first['platform_sku']
    for row in doc['rows']:
        row['orderable']['price'] = 76.99
    saved = c.patch(base, json={k:doc[k] for k in ('revision','version','rows')}).json()
    with catalog.connect() as db:
        capture(db, item['listing_id'], first['sku'], first['asin'], price='52.00', original='109.00')
    updated = c.post(base+'/refresh-source', json={'revision': saved['revision']}).json()
    by_sku = {r['platform_sku']: r['orderable']['price'] for r in updated['rows']}
    assert by_sku[sku] == 76.99 and by_sku[other['platform_sku']] == float(other['price'])
    variant = updated['basis']['items'][0]['variants'][0]
    assert not variant['error'] and variant['legacy_offer'] and variant['selected_price'] is None
    with catalog.connect() as db:
        targets, _ = plan_amazon_sources(db, updated['basis'], {}, {})
        assert not targets
        fresh = refresh_amazon(catalog, db, document(db, batch['id']), refreshed_skus=[sku])
        assert next(r for r in json.loads(fresh['rows_json']) if r['platform_sku'] == sku)['orderable']['price'] == 76.99


def test_old_manual_family_revalidates_color_and_submits_existing_price(variant_publishing):
    from catalog.amazon_pricing import LEGACY_OFFER_ERROR
    from test_walmart_publishing import send
    c, catalog, _, _, batch, base, remote = variant_publishing
    doc = ready(variant_publishing)
    with catalog.connect() as db:
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])
        item, = basis['items']
        for variant in item['variants']:
            variant['content']['variant_evidence'] = {}
            variant.update(price=None, price_source='NONE', selected_price=None, error=LEGACY_OFFER_ERROR,
                           price_reason=LEGACY_OFFER_ERROR, capture_required=True)
            item['errors'].append(f"{variant['sku']}：{LEGACY_OFFER_ERROR}")
        for row in doc['rows']:
            row['variant_manual'] = True
            row['visible']['variantAttributeNames'] = []
            row['orderable']['price'] = 76.99
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,basis_json=?,validation_json=? WHERE batch_id=?',
                   (json.dumps(doc['rows']), json.dumps(basis), '{}', batch['id']))
    checked = c.post(base+'/validate', json={'revision': doc['revision']}).json()
    assert checked['validation']['valid_count'] == 2, checked['validation']
    reopened = c.get(base).json()
    assert all(row['visible']['variantAttributeNames'] == ['color'] for row in reopened['rows'])
    assert any('未区分 FBA/FBM' in w for w in reopened['basis']['items'][0]['warnings'])
    submitted = send(variant_publishing, checked)
    wire = remote.feeds[submitted['feed_id']]['MPItem']
    assert len(wire) == 2 and all(r['Orderable']['price'] == 76.99 for r in wire)
    assert all(r['Visible'][PT]['variantAttributeNames'] == ['color'] for r in wire)


def test_api_repairs_legacy_duplicate_selection_and_records_skill_provenance(variant_publishing):
    c, catalog, _, _, b, base, remote = variant_publishing
    doc = ready(variant_publishing)
    with catalog.connect() as db:
        stored = db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?', (b['id'],)).fetchone()
        basis = json.loads(stored[0])
        for n, variant in enumerate(basis['items'][0]['variants']):
            variant['content']['attributes'] = {'Color': 'Brown', 'Product Dimensions': f'{25.4*(n+1)}L x 50.8W x 76.2H cm'}
            variant['content']['variant_evidence']['values'] = {'color': 'Brown'}
        for row in doc['rows']:
            row.pop('variant_values', None)
            row['visible'].update(color='Brown', variantAttributeNames=['color'])
            for field in ('variantGroupId', 'isPrimaryVariant'):
                row['visible'].pop(field, None)
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,basis_json=?,validation_json=? WHERE batch_id=?',
                   (json.dumps(doc['rows']), json.dumps(basis), '{}', b['id']))
    checked = c.post(base+'/validate', json={'revision': doc['revision']})
    assert checked.status_code == 200, checked.text
    checked = checked.json()
    assert checked['validation']['valid_count'] == 2, checked['validation']
    assert {r['visible']['color'] for r in checked['rows']} == {'Brown'}
    checked_colors = {r['platform_sku']: variant_value(r, 'color') for r in checked['rows']}
    for n, variant in enumerate(basis['items'][0]['variants']):
        sku = variant['platform_sku']
        assert checked_colors[sku] == f'Brown ({10*(n+1)})'
    assert not checked['variant_groups'][0]['errors']
    with catalog.connect() as db:
        events = db.execute("SELECT details_json FROM walmart_listing_events WHERE batch_id=? AND action='variant_group_rule'", (b['id'],)).fetchall()
    assert any('duplicate_axis_size' in e[0] and 'variant_rules' in e[0] for e in events)
    response = c.post(base+'/submit', json=submission(checked))
    assert response.status_code == 200, response.text
    wire = remote.feeds[response.json()['feed_id']]['MPItem']
    assert {r['Orderable']['sku']: r['Visible'][PT]['color'] for r in wire} == checked_colors


def test_previously_submitted_multipack_group_needs_review_without_rewriting_history():
    from catalog.listing_variants import group_id
    rows, basis, schemas = family()
    for n, row in enumerate(rows):
        row['visible'].update(variantGroupId=group_id(1, 'parent'), variantAttributeNames=['multipackQuantity'],
                              multipackQuantity=n+1, isPrimaryVariant='Yes' if n==0 else 'No', color=['Red','Blue'][n])
    history = {r['platform_sku']: {'row': copy.deepcopy(r), 'status': 'failed'} for r in rows}
    latest = {s: {'status': 'failed'} for s in history}
    before = copy.deepcopy(rows)
    group = plan(rows, basis, schemas, history=history, latest=latest, apply=True)[0]
    assert not group['locked'] and group['axes'] == ['multipackQuantity']
    assert 'multipackQuantity' not in group['allowed_axes']
    assert any('Multipack Quantity' in e['message'] for e in group['errors'])
    assert rows == before
    for row in rows:
        row['variant_manual'] = True
        row['visible']['variantAttributeNames'] = ['color']
    corrected, = plan(rows, basis, schemas, history=history, latest=latest, apply=True)
    assert corrected['axes'] == ['color'] and not corrected['errors']
    assert all(item['row']['visible']['variantAttributeNames'] == ['multipackQuantity']
               for item in history.values())
    # Only the first child has been retried. The sibling's old failed payload
    # must not lock the group back onto Multipack Quantity.
    sku = rows[0]['platform_sku']
    history[sku] = dict(row=copy.deepcopy(rows[0]), status='processing')
    latest[sku] = {'status': 'processing'}
    retry, = plan(rows, basis, schemas, history=history, latest=latest)
    assert retry['locked'] and not retry['errors'] and retry['axes'] == ['color']


def test_manual_group_change_is_not_publishable_if_it_replaces_supported_amazon_axis(variant_publishing):
    from test_walmart_publishing import send
    client, catalog, _, _, _, base, remote = variant_publishing
    props = sections(remote.schema, PT)['visible']['properties']
    props['canopyColor'] = {'type': 'string'}
    props['variantAttributeNames']['items']['enum'].append('canopyColor')
    doc = ready(variant_publishing)
    original, = doc['variant_groups']
    assert original['axes'] == ['color'] and 'canopyColor' in original['allowed_axes']
    attempt = send(variant_publishing, doc)
    assert client.get(base).json()['variant_groups'][0]['locked']
    results = {r['platform_sku']: dict(status=status, errors=[], message='测试回执')
               for r, status in zip(doc['rows'], ('rejected', 'unpublished'))}
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_attempts SET results_json=? WHERE id=?',
                   (json.dumps(results), attempt['id']))
    draft = client.get(base).json()
    assert not draft['variant_groups'][0]['locked']
    for row in draft['rows']:
        row.update(variant_manual=True, target_stock=0)
        row['visible'].update(variantAttributeNames=['canopyColor'], canopyColor=row['visible']['color'],
                              isPrimaryVariant='No' if row['platform_sku'] == original['primary_sku'] else 'Yes')
    response = client.patch(base, json={k: draft[k] for k in ('revision', 'version', 'rows')})
    assert response.status_code == 200, response.text
    saved = client.get(base).json()
    group, = saved['variant_groups']
    assert group['manual'] and group['axes'] == ['canopyColor']
    assert any('请沿用亚马逊原变体维度' in e['message'] for e in group['errors'])
    assert group['group_id'] == original['group_id'] and group['primary_sku'] != original['primary_sku']
    assert set(group['retry_skus']) == set(results)
    assert all(row['target_stock'] == 0 for row in saved['rows'])


@pytest.mark.parametrize('status', ['published', 'processing'])
def test_edit_axes_beside_read_only_model_sibling(variant_publishing, status):
    from test_walmart_publishing import send
    client, catalog, _, _, batch, base, remote = variant_publishing
    props = sections(remote.schema, PT)['visible']['properties']
    props['modelNumber'] = {'type': 'string'}
    props['variantAttributeNames']['items']['enum'].append('modelNumber')
    doc = ready(variant_publishing)
    attempt = send(variant_publishing, doc)
    assert client.get(base).json()['variant_groups'][0]['axis_editable_skus'] == []
    original, = doc['variant_groups']
    results = {}
    for row in doc['rows']:
        sku = row['platform_sku']
        row['visible'].update(variantAttributeNames=['modelNumber'], modelNumber=sku)
        results[sku] = dict(status=status if sku == original['primary_sku'] else 'failed', errors=[], message='测试回执')
    snapshot = json.dumps(doc['rows'])
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_attempts SET rows_json=?, results_json=? WHERE id=?',
                   (snapshot, json.dumps(results), attempt['id']))
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?', (snapshot, batch['id']))
    draft = client.get(base).json()
    group, = draft['variant_groups']
    failed, = group['axis_editable_skus']
    assert group['locked'] and group['errors'] and 'modelNumber' not in group['allowed_axes']
    assert results[failed]['status'] == 'failed'
    child = next(r for r in draft['rows'] if r['platform_sku'] == failed)
    child.update(variant_manual=True, variant_reviewed_fields=['variantAttributeNames'])
    child['visible']['variantAttributeNames'] = ['color']
    response = client.patch(base, json={k: draft[k] for k in ('revision', 'version', 'rows')})
    assert response.status_code == 200, response.text
    saved = client.get(base).json()
    response = client.post(base+'/validate', json={'revision': saved['revision'], 'skus': [failed]})
    assert response.status_code == 200, response.text
    validated = response.json()
    assert validated['validation']['rows'][failed]['valid'], validated['validation']
    for state in (saved, validated):
        group, = state['variant_groups']
        assert group['axes'] == ['color'] and not group['errors']
        assert group['primary_sku'] == original['primary_sku'] and group['group_id'] == original['group_id']
        for before, after in zip(doc['rows'], state['rows']):
            if before['platform_sku'] == failed:
                assert after['visible']['variantAttributeNames'] == ['color']
                assert after['visible']['modelNumber'] == failed
            else:
                assert before == after
    with catalog.connect() as db:
        assert db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?', (attempt['id'],)).fetchone()[0] == snapshot


def test_explicit_axis_edit_checks_available_values_from_other_batches():
    rows, basis, schemas = family()
    plan(rows, basis, schemas, apply=True)
    old = rows.pop(0)
    basis['items'][0]['variants'].pop(0)
    old['visible']['variantAttributeNames'] = ['modelNumber']
    history = {'SKU-0': dict(row=old, status='published')}
    child, = rows
    child.update(variant_manual=True, variant_reviewed_fields=['variantAttributeNames'])
    child['visible']['variantAttributeNames'] = ['color']
    old['visible'].pop('color', None)
    old.pop('variant_values', None)
    group, = plan(rows, basis, schemas, history=history, apply=True)
    assert group['locked'] and group['axis_editable_skus'] == ['SKU-1'] and not group['errors']
    old['visible']['color'] = variant_value(child, 'color')
    group, = plan(rows, basis, schemas, history=history, apply=True)
    assert any('组合重复' in e['message'] for e in group['errors'])
    rows[0]['visible']['variantAttributeNames'] = []
    group, = plan(rows, basis, schemas, history=history, apply=True)
    assert group['errors'] and group['axes'] == []


def test_manual_review_blocks_auto_replacement_and_keeps_explicit_blank_values():
    rows, basis, schemas = setup_rules([{'Size': '2 Pack'}, {'Size': '1 Pack'}], {'color': {'type': 'string'}})
    plan(rows, basis, schemas, apply=True)
    for row in rows:
        row['variant_manual'] = True
        row['variant_reviewed_fields'] = ['color']
        row['visible']['variantAttributeNames'] = ['color']
        row['visible']['color'] = 'Same manual value'
    snapshot = copy.deepcopy(rows)
    report = plan(rows, basis, schemas, apply=True)[0]
    assert report['manual'] and report['errors'] and rows == snapshot
    assert any('人工编辑值会保留' in e['message'] for e in report['errors'])
    rows[0]['visible'].pop('color')
    plan(rows, basis, schemas, apply=True)
    assert 'color' not in rows[0]['visible']
    for row in rows:
        row['visible']['variantAttributeNames'] = []
    assert plan(rows, basis, schemas, apply=True)[0]['errors']
    assert all(row['visible']['variantAttributeNames'] == [] for row in rows)


def test_manual_fields_preserved_during_generation_including_unselected_attributes():
    from catalog.listing_variants import preserve_manual
    from catalog.listing_generation import fill_row
    from test_listing_generation import listing, AI
    from test_walmart_publishing import spec
    row = listing()
    row['variant_manual'] = True
    row['variant_reviewed_fields'] = ['finish', 'size']
    row['visible'].update(variantAttributeNames=['color'], color='User Color', finish='User Finish')
    schema = spec()
    props = sections(schema, PT)['visible']['properties']
    props.update(color={'type': 'string'}, finish={'type': 'string'}, size={'type': 'string'})
    updated = copy.deepcopy(row)
    updated['visible'].update(color='AI color', finish='AI finish', size='AI size')
    preserve_manual(updated, row)
    assert updated['visible']['color'] == 'User Color' and updated['visible']['finish'] == 'User Finish'
    assert 'size' not in updated['visible']
    generated, _ = fill_row(row, schema, {'content.copy': {'title': 'Own chair'}}, AI(), {})
    assert generated['visible']['finish'] == 'User Finish' and generated['visible']['color'] == 'User Color'
    assert 'size' not in generated['visible']


def test_api_saves_multirow_manual_values_and_revalidates_without_overwriting(variant_publishing):
    c, catalog, _, _, _, base, _ = variant_publishing
    doc = ready(variant_publishing)
    for row in doc['rows']:
        row['variant_manual'] = True
        row['variant_reviewed_fields'] = ['color']
        row['visible']['color'] = 'Same manual value'
    response = c.patch(base, json={k: doc[k] for k in ('revision','version','rows')})
    assert response.status_code == 200, response.text
    doc = response.json()
    assert doc['variant_groups'][0]['manual'] and doc['variant_groups'][0]['errors']
    response = c.post(base+'/validate', json={'revision': doc['revision']})
    doc = response.json()
    assert doc['validation']['valid_count'] == 0
    assert all(row['visible']['color'] == 'Same manual value' for row in doc['rows'])
    doc['rows'][1]['visible']['color'] = 'Different manual value'
    response = c.patch(base, json={k: doc[k] for k in ('revision','version','rows')})
    doc = response.json()
    response = c.post(base+'/validate', json={'revision': doc['revision']})
    checked = response.json()
    assert checked['validation']['valid_count'] == 2, checked['validation']
    assert [row['visible']['color'] for row in c.get(base).json()['rows']] == ['Same manual value','Different manual value']
    with catalog.connect() as db:
        db.execute("UPDATE walmart_listing_metadata SET fetched_at=0 WHERE kind='spec'")
    saved = c.get(base).json()
    assert saved['variant_groups'][0]['spec_ready'] and saved['validation']['current']
    assert 'color' in saved['variant_groups'][0]['allowed_axes']


def test_shared_child_attributes_survive_save_reopen_and_validation(variant_publishing):
    c, _, _, _, _, base, _ = variant_publishing
    doc = ready(variant_publishing)
    first, second = doc['rows']
    for row in doc['rows']:
        row['variant_manual'] = True
    first['visible']['color'] = 'User Brown'
    first['variant_reviewed_fields'] = ['color']
    second['visible'].pop('color')
    response = c.patch(base, json={k: doc[k] for k in ('revision', 'version', 'rows')})
    assert response.status_code == 200, response.text
    saved = response.json()
    for document in (saved, c.get(base).json(),
                     c.post(base+'/validate', json={'revision': saved['revision']}).json()):
        values = {row['platform_sku']: row['visible']['color'] for row in document['rows']}
        assert values == {first['platform_sku']: 'User Brown', second['platform_sku']: 'Blue'}
        assert {m['platform_sku']: m['values']['color']
                for m in document['variant_groups'][0]['members']} == values


def test_real_size_label_is_not_overwritten_by_physical_dimensions():
    """尺码标签与实物长宽高是不同的资料；保留已有同 SKU 真实标签。"""
    from catalog.listing_generation import mapped_value
    rows, basis, schemas = setup_rules([{'Size': 'Large(Cover Only)'}, {'Size': 'Medium(Cover Only)'}],
                                        {'size': {'type': 'string', 'maxLength': 100}})
    for row, variant in zip(rows, basis['items'][0]['variants']):
        row['visible'].update(size=variant['content']['attributes']['Size'], variantAttributeNames=['size'])
    sources = {'parent': {'variants': [
        {'sku': 'child-1', 'source_facts': {'raw_attributes': {'Product Dimensions': '60D × 60W × 75H cm'}}},
        {'sku': 'child-0', 'attributes': {'Product Dimensions': '73.7D x 73.7W x 81.3H centimetres'}}]}}
    group = plan(rows, basis, schemas, sources=sources, apply=True)[0]
    assert not group['errors'] and group['axes'] == ['size']
    assert [r['visible']['size'] for r in rows] == ['Large(Cover Only)', 'Medium(Cover Only)']
    assert mapped_value('size', {'type': 'string'}, {'content.attributes': sources['parent']['variants'][1]['attributes']}) == (
        '29.02 x 29.02 x 32.01 in', ['content.attributes'])
    before = copy.deepcopy(rows)
    assert not plan(rows, basis, schemas, sources=sources, apply=True)[0]['errors'] and rows == before
    rows[1]['variant_manual'] = True
    rows[1]['variant_reviewed_fields'] = ['size']
    rows[1]['visible']['size'] = 'Reviewed'
    plan(rows, basis, schemas, sources=sources, apply=True)
    assert rows[1]['visible']['size'] == 'Reviewed'


def test_dimensions_do_not_supply_packaging_sibling_or_invalid_size():
    """缺失或规格不接受实测数值时保留本行合法的尺码，重复尺寸仍需其他真实差异。"""
    from catalog.listing_variants import source_value
    from catalog.listing_source_attributes import product_dimension
    attrs = {'Product Dimensions': '10 x 20 x 30 inches', 'Size': 'Large'}
    assert source_value({'attributes': attrs}, 'size', {'type': 'string', 'enum': ['Large']}) == 'Large'
    assert product_dimension({'Package Dimensions': '10 x 20 x 30 inches'}) is None
    assert product_dimension({'Product Dimensions': '10 cm x 20 inches'}) is None
    rows, basis, schemas = setup_rules([attrs, dict(attrs, Size='Medium')], {'size': {'type': 'string'}})
    group = plan(rows, basis, schemas, apply=True)[0]
    assert not group['errors'] and group['axes'] == ['size']
    assert [r['visible']['size'] for r in rows] == ['Large', 'Medium']
    before = copy.deepcopy(rows)
    plan(rows, basis, schemas, apply=True)
    assert rows == before


def test_conflicting_combinations_do_not_receive_serial_numbers():
    rows, basis, schemas = family(('Black', 'Black', 'Black', 'Black', 'Black'))
    rows[3]['variant_values'] = {'color': 'Black**V02'}
    props = sections(schemas[PT], PT)['visible']['properties']
    props['shape'] = {'type': 'array', 'items': {'type': 'string'}}
    props['variantAttributeNames']['items']['enum'].append('shape')
    for n, row in enumerate(rows):
        row['visible'].update(variantAttributeNames=['color', 'shape'], shape=['Long' if n == 4 else 'Short'])
    before = copy.deepcopy(rows)
    group = plan(rows, basis, schemas, apply=True)[0]
    assert group['errors'] and group['axes'] == ['color', 'shape']
    assert [variant_value(r, 'color') for r in rows] == ['Black'] * 5
    assert rows[4]['visible']['shape'] == ['Long']
    expected = copy.deepcopy(rows)
    plan(rows, basis, schemas, apply=True)
    assert rows == expected
    before.reverse()
    plan(before, basis, schemas, apply=True)
    assert before[::-1] == expected


def test_suffix_respects_locked_member_and_restricted_fields():
    rows, basis, schemas = family(('Blue', 'Blue'))
    from catalog.listing_variants import group_id
    locked = rows.pop()
    locked['visible'].update(color='Blue', variantGroupId=group_id(1, 'parent'),
                             variantAttributeNames=['color'], isPrimaryVariant='Yes')
    history = {locked['platform_sku']: dict(row=locked, status='published')}
    before = copy.deepcopy(history)
    group = plan(rows, basis, schemas, history=history, apply=True)[0]
    assert group['errors'] and history == before
    assert rows[0]['visible']['color'] == 'Blue'
    assert variant_value(rows[0], 'color') == 'Blue'
    for shape in ({'type': 'string', 'enum': ['Blue']}, {'type': 'string', 'maxLength': 5}):
        rows, basis, schemas = setup_rules([{'Color': 'Blue'}] * 2, {'color': shape})
        assert plan(rows, basis, schemas, apply=True)[0]['errors']
        assert [r['visible']['color'] for r in rows] == ['Blue'] * 2


def test_validate_recovers_cleared_chair_axes_before_reopening_and_submitting(variant_publishing):
    client, catalog, _, _, batch, base, remote = variant_publishing
    props = sections(remote.schema, PT)['visible']['properties']
    props['variantAttributeNames']['items']['enum'].append('count')
    props['count'] = dict(type='integer', minimum=0, title='Total Count')
    doc = ready(variant_publishing)
    with catalog.connect() as db:
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])
        for child, n in zip(basis['items'][0]['variants'], [4, 8], strict=True):
            selected = dict(color='Brown', size='21.3"W', number_of_items=str(n))
            child['content'].update(attributes=selected, variant_evidence=dict(dimensions=list(selected), values=selected))
        for row in doc['rows']:
            row.update(variant_manual=True, variant_reviewed_fields=['variantAttributeNames'],
                       variant_values={'color': 'Brown (25.8)'})
            row['visible'].update(color='Brown', variantAttributeNames=[], count=1)
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,basis_json=?,validation_json=? WHERE batch_id=?',
                   (json.dumps(doc['rows']), json.dumps(basis), '{}', batch['id']))
    group, = client.get(base).json()['variant_groups']
    assert group['can_auto_match'] and group['axes'] == []
    checked = client.post(base+'/validate', json={'revision': doc['revision']}).json()
    assert checked['validation']['valid_count'] == 2, checked['validation']
    reopened = client.get(base).json()
    assert reopened['variant_groups'][0]['axes'] == ['color', 'count']
    assert not reopened['variant_groups'][0]['manual']
    assert {variant_value(r, 'color') for r in reopened['rows']} == {'Brown * 21.3"W'}
    feed_id = client.post(base+'/submit', json=submission(checked)).json()['feed_id']
    sent = [item['Visible'][PT] for item in remote.feeds[feed_id]['MPItem']]
    assert {(v['color'], v['count']) for v in sent} == {('Brown * 21.3"W', 4), ('Brown * 21.3"W', 8)}


def test_validation_and_feed_use_the_same_disambiguated_values(variant_publishing):
    """旧草稿在本地校验时修复，重开页面和模拟平台收到的值应逐 SKU 一致。"""
    client, catalog, _, _, batch, base, remote = variant_publishing
    doc = ready(variant_publishing)
    with catalog.connect() as db:
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])
        for i, variant in enumerate(basis['items'][0]['variants']):
            size = ('S', 'M')[i]
            variant['content']['attributes'] = {'Color': 'Black', 'Size': size}
            variant['content']['variant_evidence']['values'] = {'color': 'Black', 'size': size}
        for row in doc['rows']:
            row['visible']['color'] = 'Black'
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,basis_json=?,validation_json=? WHERE batch_id=?',
                   (json.dumps(doc['rows']), json.dumps(basis), '{}', batch['id']))
    response = client.post(base+'/validate', json={'revision': doc['revision']})
    assert response.status_code == 200, response.text
    checked = response.json()
    assert checked['validation']['valid_count'] == 2
    reopened = client.get(base).json()['rows']
    assert {r['visible']['color'] for r in reopened} == {'Black'}
    saved = {row['platform_sku']: variant_value(row, 'color') for row in reopened}
    assert set(saved.values()) == {'Black (S)', 'Black (M)'}
    response = client.post(base+'/submit', json=submission(checked))
    assert response.status_code == 200, response.text
    feed = remote.feeds[response.json()['feed_id']]['MPItem']
    assert {item['Orderable']['sku']: item['Visible'][PT]['color'] for item in feed} == saved


def test_identical_dimensions_do_not_invent_shape_or_append_weight():
    rows, basis, schemas = setup_rules([{'Size': '24 in', 'Weight': '55 lbs'}] * 2,
                                       {'shape': {'type': 'array', 'items': {'type': 'string'}}})
    group = plan(rows, basis, schemas, apply=True)[0]
    assert not group['axes'] and group['errors']
    assert all('shape' not in row['visible'] for row in rows)
    snapshot = copy.deepcopy(rows)
    plan(rows, basis, schemas, apply=True)
    assert rows == snapshot


def test_explicit_quantity_unit_survives_removal_of_legacy_weight():
    rows, basis, schemas = setup_rules([{'Color': 'Brown', 'Item Package Quantity': v}
                                       for v in ('1 Piece', '2 Pcs')], {'color': {'type':'string'}})
    rows[1]['variant_values'] = {'color':'Brown**2**13 lbs'}
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors']
    assert [variant_value(r, 'color') for r in rows] == ['Brown', 'Brown*2 Pcs']


def test_weight_alone_or_in_size_never_becomes_a_variant_suffix():
    for label in ('Weight', 'Item Weight', 'Size'):
        rows, basis, schemas = setup_rules([{'Color': 'Red', label: w} for w in ('10 lbs', '6kg')],
                                           {'color': {'type': 'string'}, 'shape': {'type':'string'}})
        rows[1]['variant_values'] = {'color': 'Red**6kg**V02'}
        assert plan(rows, basis, schemas, apply=True)[0]['errors']
        assert [variant_value(r, 'color') for r in rows] == ['Red', 'Red']
        assert all('shape' not in row['visible'] for row in rows)


def test_combined_supplier_size_strips_only_the_trailing_weight():
    rows, basis, schemas = setup_rules([{'Color':'Black', 'Size': s}
                                       for s in ('24 Inch / 55 lbs', '32 Inch (Weight: 6 kg)')],
                                       {'color': {'type':'string'}})
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors']
    assert [variant_value(r, 'color') for r in rows] == ['Black','Black*32 Inch']
    assert all('kg' not in str(m['values']) for m in group['rule_mappings'])


def test_primary_with_identical_size_cannot_hide_a_real_collision():
    rows, basis, schemas = family(('Red',) * 3)
    for v, size in zip(basis['items'][0]['variants'], ('24 Inch', '24 Inch', '36 Inch')):
        v['content']['attributes']['Size'] = size
    props = sections(schemas[PT], PT)['visible']['properties']
    props['variantAttributeNames']['items']['enum'] = ['color']
    assert plan(rows, basis, schemas, apply=True)[0]['errors']
    assert all(variant_value(r, 'color') == 'Red' for r in rows)


def test_semantic_choice_is_limited_to_free_axes_and_cannot_change_values():
    from catalog.listing_variant_rules import semantic_preferences
    rows, basis, schemas = setup_rules([{'Colour': 'Brown', 'Material': m} for m in ('Wood','Steel')],
        {k: {'type': 'string'} for k in ('color','cabinetColor','cabinetMaterial','multipackQuantity')})
    content = {v['platform_sku']: v['content'] for v in basis['items'][0]['variants']}
    class AI:
        def query(self, purpose, payload):
            assert purpose == 'variant_axis_selection'
            assert set(payload['fields']) == {'material'}
            assert set(payload['fields']['material']['candidates']) == {'cabinetMaterial', 'cabinetColor'}
            return dict(listing_id='parent', rankings=[
                dict(source='material', target='color', score=1, reason='occupied'),
                dict(source='material', target='cabinetColor', score=.2, reason='非颜色'),
                dict(source='material', target='cabinetMaterial', score=.6, reason='柜体材质', value='Fake')])
    prefs = semantic_preferences(rows, content, schemas[PT], PT, AI())
    assert [r['target'] for r in prefs['material']['rankings']] == ['cabinetMaterial', 'cabinetColor']
    group, = plan(rows, basis, schemas, apply=True, variant_preferences={'parent':prefs})
    assert group['axes'] == ['cabinetMaterial'] and not group['errors']
    assert [r['visible']['cabinetMaterial'] for r in rows] == ['Wood','Steel']
    assert any(m['method']=='ai_semantic' for m in group['rule_mappings'])


def test_stale_model_selection_is_repaired_without_changing_product_fields():
    fields = {k: {'type': 'string'} for k in ('model', 'modelName', 'modelNumber', 'mpn',
              'manufacturerPartNumber', 'multipackQuantity', 'sku', 'color', 'size')}
    fields['itemModel'] = {'type': 'string', 'title': 'Color'}
    fields['other'] = {'type': 'string', 'title': '型号'}
    rows, basis, schemas = setup_rules(
        [{'Colour': 'Red', 'Size': 'Large', 'Model': 'A'},
         {'COLOR': 'Blue', 'Size': 'Small', 'Model': 'B'}], fields)
    for row, model in zip(rows, ('A', 'B')):
        row['visible'].update(model=model, variantAttributeNames=['model', 'modelNumber'])
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors'] and group['allowed_axes'] == ['color', 'size']
    assert group['axes'] == ['color', 'size']
    assert all(r['visible']['variantAttributeNames'] == group['axes'] for r in rows)
    assert [r['visible']['model'] for r in rows] == ['A', 'B']
    original = copy.deepcopy(rows)
    plan(rows, basis, schemas, apply=True)
    assert original == rows


@pytest.mark.parametrize('fields', [
    ('barcode', 'bar_code_number', 'EAN-8', 'ean13', 'itemEANCode', 'EAN 编码', 'UPC-A', 'upcean编码', 'EANUPC',
     'gtin_14', 'ISBN-10', 'isbn13', 'JAN Code', 'Universal Product Code',
     'European Article Number', 'Global Trade Item Number', 'International Standard Book Number',
     '条形码', '商品条码', '产品编码', '编码类型', '商品编码', '编码', 'ＩＳＢＮ－１３'),
    ('productId', 'product_id_type', 'externalProductId', 'externalProductIdType', 'identification',
     'productIdentifiers', 'sellerSKU', 'platform_sku', 'FNSKU', 'parentAsin', 'childASIN',
     'manufacturer', 'manufacturerName', 'manufacturerPartNumber', 'Mfr Part No.', 'part_no',
     'MPN', 'itemMPN', 'serialNumber', 'model', 'modelName', 'model_number', 'itemModel',
     '型号', '制造商名称', '零件编号', '货号', '外部产品标识'),
    ('stock', 'target_stock', 'inventory', 'availableQty', 'quantity', 'multipackQuantity',
     'countPerPack', 'pieceCount', 'unitCount', 'numberOfItems', 'numberOfPieces', 'numberOfUnits', 'packCount',
     'price', 'salePrice', 'msrp', '库存', '可用库存', '每包数量', '件数', '售价', '价格'),
])
def test_business_aliases_are_never_axes_even_with_distinct_matching_source_values(fields):
    # Official schemas can carry the business name on the key or just on the label.
    props = {key: {'type': 'string'} for key in fields}
    props.update({f'field{i}': {'type': 'string', 'title': key} for i, key in enumerate(fields)})
    rows, basis, schemas = setup_rules([dict.fromkeys(fields, v) for v in ('A', 'B')], props)
    for row, value in zip(rows, ('A', 'B')):
        row['visible'].update(dict.fromkeys(fields, value), variantAttributeNames=[fields[0]])
    group, = plan(rows, basis, schemas, apply=True)
    assert group['allowed_axes'] == []
    assert group['errors'] and not group['axes'] and not group['rule_mappings']
    for row, value in zip(rows, ('A', 'B')):
        assert not row['visible']['variantAttributeNames']
        assert all(row['visible'][key] == value for key in fields)


def test_business_aliases_cannot_be_semantic_targets_or_manual_group_axes():
    from catalog.listing_variant_rules import semantic_preferences
    rows, basis, schemas = setup_rules([{'Style': v} for v in ('Striped', 'Dotted')], {
        'pattern': {'type': 'string'}, 'barcode': {'type': 'string', 'title': 'Color'},
        'theme': {'type': 'string', 'title': '商品条形码'},
        'externalProductId': {'type': 'string', 'title': 'Size'}})
    content = {v['platform_sku']: v['content'] for v in basis['items'][0]['variants']}
    class AI:
        def query(self, purpose, payload):
            assert set(payload['fields']['style']['candidates']) == {'pattern'}
            return dict(listing_id='parent', rankings=[
                dict(source='style', target='barcode', score=1, reason='invalid'),
                dict(source='style', target='pattern', score=.8, reason='图案')])
    preferences = semantic_preferences(rows, content, schemas[PT], PT, AI())
    assert preferences['style']['target'] == 'pattern'
    local, = plan(copy.deepcopy(rows), basis, schemas, apply=True, variant_preferences={'parent': {}})
    assert local['axes'] == ['pattern']
    assert local['rule_mappings'][0]['method'] == 'user_authorized_custom_fallback'
    assert [item['target'] for item in local['rule_mappings'][0]['local_evidence']] == ['pattern']
    for row, code in zip(rows, ('123', '456')):
        row['variant_manual'] = True
        row['visible'].update(barcode=code, variantAttributeNames=['barcode'])
    group, = plan(rows, basis, schemas, apply=True)
    assert group['allowed_axes'] == ['pattern']
    assert any('允许范围' in error['message'] for error in group['errors'])
    assert [r['visible']['barcode'] for r in rows] == ['123', '456']


def test_identifier_substrings_do_not_hide_legitimate_category_attributes():
    fields = ('basinColor', 'casingMaterial', 'jeansSize', 'threadCount')
    for key in fields:
        rows, basis, schemas = setup_rules([{key: value} for value in ('A', 'B')],
                                          {key: {'type': 'string'}})
        group, = plan(rows, basis, schemas, apply=True)
        assert group['axes'] == [key] and not group['errors']


def test_blank_or_unconfirmed_axes_do_not_replace_model_without_a_source():
    for blank in (' ', 'N/A', 'Unknown', '[null]', '请选择', '—'):
        rows, basis, schemas = setup_rules([{'Model': 'A'}, {'Model': 'B'}], {
            'model': {'type': 'string'}, 'finish': {'type': 'string'},
            'canopyColor': {'type': 'string'}, 'size': {'type': 'string', 'readOnly': True}})
        for i, row in enumerate(rows):
            row['visible'].update(variantAttributeNames=['model'], finish=blank if i else 'Matte',
                                  canopyColor=['Red', 'Blue'][i], size=['Small', 'Large'][i])
        group, = plan(rows, basis, schemas, apply=True)
        assert not group['axes'] and group['errors']
        assert all(not r['visible']['variantAttributeNames'] for r in rows)
        assert rows[1]['visible']['finish'] == blank


def test_category_specific_exact_match_is_reserved_and_not_a_custom_substitute():
    from catalog.listing_variant_rules import semantic_preferences
    rows, basis, schemas = setup_rules([{'Canopy Color': c} for c in ('Red', 'Blue')],
                                      {'canopyColor': {'type': 'string'}, 'finish': {'type': 'string'}})
    content = {v['platform_sku']: v['content'] for v in basis['items'][0]['variants']}
    assert not semantic_preferences(rows, content, schemas[PT], PT, None)
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors'] and group['axes'] == ['canopyColor']
    assert [r['visible']['canopyColor'] for r in rows] == ['Red', 'Blue']


def test_opening_draft_does_not_preempt_semantic_match_or_use_unconfirmed_options():
    from catalog.listing_variant_rules import semantic_preferences
    rows, basis, schemas = setup_rules([{'Style': s} for s in ('Dotted', 'Striped')],
        {'pattern': {'type': 'string'}, 'modelName': {'type': 'string'},
         'theme': {'type': 'string', 'disabled': True}, 'canopyColor': {'type': 'string'},
         'finish': {'type': 'string', 'enum': ['Dotted', 'Striped']}})
    content = {v['platform_sku']: v['content'] for v in basis['items'][0]['variants']}
    assert not plan(rows, basis, schemas, apply=True)[0]['axes']
    class AI:
        def query(self, purpose, payload):
            assert list(payload['fields']['style']['candidates']) == ['pattern']
            return dict(listing_id='parent', rankings=[
                dict(source='style', target='pattern', score=.55, reason='图案差异')])
    prefs = semantic_preferences(rows, content, schemas[PT], PT, AI())
    group, = plan(rows, basis, schemas, apply=True, variant_preferences={'parent': prefs})
    assert not group['errors'] and group['axes'] == ['pattern']
    assert [r['visible']['pattern'] for r in rows] == ['Dotted', 'Striped']
    assert group['rule_mappings'][0]['method'] == 'ai_semantic'

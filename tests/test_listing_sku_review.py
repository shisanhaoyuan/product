"""Full editor to mock Walmart feed checks, including existing frozen drafts."""
import json

from test_listing_variants import variant_publishing, variant_publishing_fixture, vault
from test_walmart_publishing import PT, ready, send, submission


def test_partial_amazon_color_data_only_flags_the_missing_child():
    from test_listing_variants import family, plan
    rows, basis, schemas = family(('Red','Blue',''))
    item = basis['items'][0]
    item['source'] = 'Amazon'
    for variant in item['variants']:
        variant['content']['variant_evidence'] = {'dimensions':['color']}
    group = plan(rows, basis, schemas, apply=True)[0]
    assert group['axes'] == ['color'] and group['errors']
    assert {e.get('platform_sku') for e in group['errors']} == {'SKU-2'}
    assert [r['visible']['color'] for r in rows[:2]] == ['Red','Blue']


def test_bad_primary_does_not_block_its_siblings(tmp_path, vault):
    env = variant_publishing_fixture(tmp_path, vault, count=3)
    c, _, _, _, _, base, remote = env
    doc = ready(env)
    group = doc['variant_groups'][0]
    primary = next(r for r in doc['rows'] if r['platform_sku'] == group['primary_sku'])
    primary['visible']['mainImageUrl'] = ''
    primary['variant_manual'] = True
    primary['variant_reviewed_fields'] = ['color']
    primary['visible'].pop('color', None)
    primary.pop('variant_values', None)
    doc = c.patch(base, json={k: doc[k] for k in ('revision','version','rows')}).json()
    checked = c.post(base+'/validate', json={'revision':doc['revision'], 'skus':group['skus']}).json()
    report = checked['validation']
    assert report['valid_count'] == 2, report
    good = [sku for sku in group['skus'] if sku != group['primary_sku']]
    assert all(report['rows'][sku]['valid'] for sku in good)
    response = c.post(base+'/submit', json=submission(checked))
    assert response.status_code == 409 and not remote.posts
    receipt = send(env, checked, skus=good)
    items = remote.feeds[receipt['feed_id']]['MPItem']
    assert [i['Orderable']['sku'] for i in items] == good
    assert {i['Visible'][PT]['variantGroupId'] for i in items} == {group['group_id']}
    assert sorted(i['Visible'][PT]['isPrimaryVariant'] for i in items) == ['No','Yes']
    assert c.get(base).json()['variant_groups'][0]['primary_sku'] in good


def test_only_checked_sku_with_unknown_shipper_and_old_metadata_can_submit(variant_publishing):
    c, catalog, _, _, batch, base, remote = variant_publishing
    doc = ready(variant_publishing)
    first, second = doc['rows']
    second['identification'] = first['identification']
    for row in doc['rows']:
        row['variant_manual'] = True
        row['variant_reviewed_fields'] = ['color']
        row['visible']['color'] = 'Blue'
    doc = c.patch(base, json={k: doc[k] for k in ('revision','version','rows')}).json()
    sku = second['platform_sku']
    with catalog.connect() as db:
        basis = json.loads(db.execute('SELECT basis_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])
        item = basis['items'][0]
        item['observed_at'] = 'invalid'
        v = next(v for v in item['variants'] if v['platform_sku']==sku)
        v.update(price=None, error='已取得商品价格，无法识别发货方（FBA/FBM），请重新采集')
        item['errors'].append(v['sku']+'：'+v['error'])
        db.execute('UPDATE walmart_listing_documents SET basis_json=? WHERE batch_id=?', (json.dumps(basis), batch['id']))
        db.execute('UPDATE walmart_listing_metadata SET fetched_at=0')
    result = c.post(base+'/validate', json={'revision':doc['revision'],'skus':[sku]})
    assert result.status_code == 200, result.text
    checked = result.json()
    assert checked['validation']['rows'][sku]['valid'], checked['validation']
    assert not checked['basis']['items'][0]['errors']
    receipt = send(variant_publishing, checked, skus=[sku])
    items = remote.feeds[receipt['feed_id']]['MPItem']
    assert len(items)==1 and items[0]['Orderable']['sku']==sku
    assert items[0]['Visible'][PT]['isPrimaryVariant']=='Yes'
    assert items[0]['Orderable']['price'] == second['orderable']['price']
    assert c.post(base+'/remove-sku', json={'revision':c.get(base).json()['revision'],'platform_sku':sku}).status_code==409


def test_changed_sibling_identity_does_not_block_verified_child(variant_publishing):
    from catalog.models import ImportBundle, Listing
    c, catalog, _, _, _, base, remote = variant_publishing
    doc = ready(variant_publishing)
    first, second = doc['rows']
    lid = first['listing_id']
    with catalog.connect() as db:
        product = json.loads(db.execute('SELECT data_json FROM listings WHERE id=?',(lid,)).fetchone()[0])
    product['observed_at'] = '2026-11-05T00:00:00+00:00'
    child = next(v for v in product['variants'] if v['sku']==second['source_sku'])
    child['sku'] = child['price_check']['sku'] = 'replacement-child'
    child['asin'] = child['source_facts']['asin'] = 'B000000099'
    catalog.ingest(ImportBundle(namespace='test',label='changed',listings=[Listing.model_validate(product)]))
    blocked = c.post(base+'/submit',json=submission(doc,skus=[second['platform_sku']]))
    assert blocked.status_code == 409 and 'ASIN' in blocked.json()['detail']
    result = send(variant_publishing,doc,skus=[first['platform_sku']])
    item, = remote.feeds[result['feed_id']]['MPItem']
    assert item['Orderable']['sku']==first['platform_sku']


def test_promoting_selected_child_only_resets_changed_primary_flags(tmp_path, vault):
    env = variant_publishing_fixture(tmp_path, vault, count=3)
    c, _, _, _, _, base, _ = env
    doc = ready(env)
    group = doc['variant_groups'][0]
    first, other = [sku for sku in group['skus'] if sku != group['primary_sku']]
    send(env, doc, skus=[first])
    current = c.get(base).json()
    assert current['variant_groups'][0]['primary_sku'] == first
    assert current['validation']['current'] and current['validation']['rows'][other]['valid']
    assert c.post(base+'/submit', json=submission(current, skus=[group['primary_sku']])).status_code == 409
    assert send(env, current, skus=[other])['skus'] == [other]


def test_primary_receipt_preserves_sibling_validation(variant_publishing):
    c, _, _, _, _, base, remote = variant_publishing
    doc = ready(variant_publishing)
    group = doc['variant_groups'][0]
    primary = group['primary_sku']
    sibling, = [sku for sku in group['skus'] if sku != primary]
    receipt = send(variant_publishing, doc, skus=[primary])
    checked = c.post(base+'/validate', json={'revision': doc['revision'], 'skus': [primary]})
    assert checked.status_code == 200, checked.text
    assert checked.json()['validation']['rows'][sibling]['valid']
    refresh = c.post(base+f"/attempts/{receipt['id']}/refresh")
    assert refresh.json()['results'][primary]['status'] == 'published'
    current = c.get(base).json()
    assert current['validation']['current'] and current['validation']['rows'][sibling]['valid']
    assert not current['validation']['rows'][primary]['valid']
    second = send(variant_publishing, current, skus=[sibling])
    assert second['skus'] == [sibling] and second['state'] in ('queued', 'processing')
    if second['feed_id']:
        item, = remote.feeds[second['feed_id']]['MPItem']
        assert item['Visible'][PT]['isPrimaryVariant'] == 'No'
        assert item['Visible'][PT]['variantGroupId'] == group['group_id']


def test_delete_persists_after_reopen_and_refresh(variant_publishing):
    c, catalog, _, _, batch, base, remote = variant_publishing
    doc = ready(variant_publishing)
    before = catalog.export()
    sku = doc['variant_groups'][0]['primary_sku']
    body = dict(revision=doc['revision'], platform_sku=sku)
    assert c.post(base+'/remove-sku', json=body | {'platform_sku':'another'}).status_code==404
    response = c.post(base+'/remove-sku', json=body)
    assert response.status_code==200, response.text
    deleted = response.json()
    assert c.post(base+'/remove-sku', json=body).status_code==409
    assert deleted['basis']['variant_count']==1 and len(deleted['rows'])==1
    assert not deleted['validation']['current'] and deleted['rows'][0]['platform_sku'] != sku
    assert c.get(base.split('/walmart')[0]).json()['preview']['variant_count']==1
    assert c.post(base+'/remove-sku', json=dict(revision=deleted['revision'],
                  platform_sku=deleted['rows'][0]['platform_sku'])).status_code==409
    refreshed = c.post(base+'/refresh-source', json={'revision':deleted['revision']})
    assert refreshed.status_code==200, refreshed.text
    assert refreshed.json()['basis']['variant_count']==1 and catalog.export()==before
    checked = c.post(base+'/validate', json={'revision':refreshed.json()['revision']}).json()
    assert sku not in checked['validation']['rows']
    receipt = send(variant_publishing, checked)
    assert [r['Orderable']['sku'] for r in remote.feeds[receipt['feed_id']]['MPItem']] == [deleted['rows'][0]['platform_sku']]


def test_bulk_delete_updates_primary_and_rejects_invalid_selection_atomically(tmp_path, vault):
    env = variant_publishing_fixture(tmp_path, vault, count=4)
    c, catalog, _, _, _, base, remote = env
    doc = ready(env)
    original = catalog.export()
    primary = doc['variant_groups'][0]['primary_sku']
    other, *kept = [r['platform_sku'] for r in doc['rows'] if r['platform_sku'] != primary]
    def delete(skus):
        return c.post(base+'/remove-sku', json=dict(revision=doc['revision'], skus=skus))
    assert delete([]).status_code == 422
    assert delete([primary, primary]).status_code == 422
    assert delete([primary, 'missing']).status_code == 404
    assert delete([primary, other, *kept]).status_code == 409
    assert c.get(base).json()['rows'] == doc['rows']
    response = delete([primary, other])
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated['revision'] == doc['revision'] + 1 and not updated['validation']['current']
    assert delete(kept[:1]).status_code == 409
    assert [r['platform_sku'] for r in updated['rows']] == kept
    assert [r['platform_sku'] for r in updated['rows'] if r['visible']['isPrimaryVariant'] == 'Yes'] == [
        updated['variant_groups'][0]['primary_sku']]
    refreshed = c.post(base+'/refresh-source', json={'revision':updated['revision']}).json()
    assert {r['platform_sku'] for r in refreshed['rows']} == set(kept)
    assert catalog.export() == original and not remote.posts


def test_bulk_delete_refuses_mixed_submitted_and_editable_skus(tmp_path, vault):
    env = variant_publishing_fixture(tmp_path, vault, count=3)
    c, _, _, _, _, base, _ = env
    doc = ready(env)
    skus = [r['platform_sku'] for r in doc['rows']]
    send(env, doc, skus=skus[:1])
    before = c.get(base).json()
    assert c.post(base+'/remove-sku', json=dict(revision=before['revision'], skus=skus[:2])).status_code == 409
    assert c.get(base).json()['rows'] == before['rows']


def test_delete_refuses_running_job_and_keeps_other_checkpoints(variant_publishing):
    c, catalog, _, _, batch, base, _ = variant_publishing
    doc = ready(variant_publishing)
    first, second = [r['platform_sku'] for r in doc['rows']]
    report = dict(selected_skus=[first,second], total=2, rows={first:{'state':'pending'},second:{'state':'complete'}})
    with catalog.connect() as db:
        db.execute('INSERT INTO listing_generation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('job',batch['id'],'running',doc['revision'],doc['store']['id'],'',1,'',None,json.dumps(report),'',10,10))
    body = dict(revision=doc['revision'],platform_sku=first)
    assert c.post(base+'/remove-sku',json=body).status_code==409
    with catalog.connect() as db:
        db.execute("UPDATE listing_generation_jobs SET state='interrupted' WHERE id='job'")
    assert c.post(base+'/remove-sku',json=body).status_code==200
    current = c.get(base+'/generation').json()['job']['report']
    assert current['selected_skus']==[second] and current['total']==1
    assert list(current['rows'])==[second] and current['rows'][second]['state']=='complete'
    counts = c.get('/api/prelisting/generation-progress',params={'ids':batch['id'],'include_checks':'true'}).json()[batch['id']]
    assert counts['skus']==counts['generation']['total']==counts['generation']['filled']==1

import uuid

import pytest

from catalog.models import ImportBundle
from catalog.prelisting import preview_fingerprint
from test_prelisting import local, inputs, product


@pytest.mark.parametrize('legacy', [False, True])
def test_changed_product_uses_latest_data_and_persists_notice(local, legacy):
    client, catalog = local
    settings = inputs(client)
    preview = client.post('/api/prelisting/preview', json=settings).json()
    changed = product(0, copy={'title': 'Updated chair'}, observed_at='2026-12-16T09:00:00Z')
    changed.variants[0].source_facts.update(original_price='99.99', shipping='9.99')
    catalog.ingest(ImportBundle(namespace='test', label='updated', listings=[changed]))
    payload = settings | dict(preview_hash=preview['preview_hash'], request_key=str(uuid.uuid4()))
    if not legacy:
        payload['preview_baseline'] = preview['preview_baseline']
    response = client.post('/api/prelisting/batches', json=payload)
    assert response.status_code == 201, response.text
    batch = response.json()
    updated = batch['preview']
    item = next(i for i in updated['items'] if i['sku'] == 'parent-0')
    assert item['title'] == 'Updated chair'
    assert item['variants'][0]['price'] == '131.99'
    assert updated['creation_changes']['details_available'] is (not legacy)
    if not legacy:
        assert updated['creation_changes']['changed_listing_ids'] == [item['listing_id']]
        assert [i['listing_id'] for i in updated['items'] if i.get('creation_changed')] == [item['listing_id']]
    assert preview_fingerprint(updated) == updated['preview_hash']
    repeated = client.post('/api/prelisting/batches', json=payload)
    assert repeated.json()['id'] == batch['id']
    assert client.get('/api/prelisting/batches/'+batch['id']).json()['preview'] == updated
    base = f"/api/prelisting/batches/{batch['id']}/walmart"
    assert client.post(base+'/prepare').status_code == 200
    document = client.get(base).json()
    assert document['creation_changes'] == updated['creation_changes']
    if not legacy:
        assert document['creation_changed_ids'] == [item['listing_id']]
    refreshed = client.post(base+'/refresh-source', json={'revision': document['revision']})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()['creation_changes'] == document['creation_changes']
    assert refreshed.json()['creation_changed_ids'] == document['creation_changed_ids']


def test_store_rename_marks_all_and_unchanged_preview_has_no_notice(local):
    client, catalog = local
    settings = inputs(client)
    preview = client.post('/api/prelisting/preview', json=settings).json()
    payload = settings | dict(preview_hash=preview['preview_hash'], preview_baseline=preview['preview_baseline'], request_key=str(uuid.uuid4()))
    unchanged = client.post('/api/prelisting/batches', json=payload)
    assert unchanged.status_code == 201
    assert 'creation_changes' not in unchanged.json()['preview']
    with catalog.connect() as db:
        db.execute('UPDATE listing_stores SET name=? WHERE id=?', ('Renamed shop', settings['store_id']))
    response = client.post('/api/prelisting/batches', json=payload | {'request_key': str(uuid.uuid4())})
    assert response.status_code == 201, response.text
    result = response.json()['preview']
    assert result['store']['name'] == 'Renamed shop'
    assert result['creation_changes']['context_changed']
    assert not result['creation_changes']['changed_listing_ids']
    assert all(i['creation_changed'] for i in result['items'])

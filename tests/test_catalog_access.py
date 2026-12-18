"""Catalog visibility depends on actual collector receipts, not legacy roles."""
import json
import pytest

from catalog.db import Catalog
from catalog.auth import AuthStore
from test_auth import team, login, PASSWORD
from test_amazon_import import A, action, new, save
from test_prelisting import product, inputs, create


def collect(client, monkeypatch):
    monkeypatch.setattr('catalog.source_images.collect_amazon_images',
                        lambda *a: dict(state='complete',images=[],saved=[],message=''))
    jid = new(client, 'https://www.amazon.com/dp/' + A)
    save(client, jid, action(client, jid, 'claim')['task'])
    return action(client, jid, 'finish')['result']['listing_ids'][0]


def test_catalog_isolation_and_shared_json(team, monkeypatch):
    owner, _ = login(team, 'editor')
    other, old_login = login(team, 'admin')
    assert not old_login.json()['user']['catalog_admin']
    lid = collect(owner, monkeypatch)
    body = dict(namespace='digitemperor', label='public', listings=[
        product(0).model_dump(), product(1, source='Amazon_CA').model_dump(),
        product(2, source='GigaB2B').model_dump(), product(3, source='Saleyee').model_dump()])
    assert owner.post('/api/imports', json=body).status_code == 200
    assert owner.get('/api/products').json()['total'] == 5
    assert other.get('/api/products?actor_id=2&catalog_admin=true').json()['total'] == 4
    stats = other.get('/api/stats?source=Amazon').json()
    assert stats['listings'] == stats['variants'] == 1
    assert stats['stores'] == [{'store':'MYZ-L-21','count':1}]
    query = '/api/products?source=Amazon&deduplicate=true&sort=template_stores_desc&listing_count_max=1'
    row, = other.get(query).json()['items']
    assert row['listing_count'] == row['ranked_store_count'] == 1
    assert row['id'] != lid
    assert other.get(query + '&page=2').json()['total'] == 1
    assert other.get('/api/products?store=Amazon%20US%20直接采集&importer=editor').json()['total'] == 0
    assert other.get('/api/export.json?namespace=amazon-browser-us').json()['listings'] == []
    assert '直接采集' not in other.get('/api/export.csv').text
    assert owner.get('/api/export.json?namespace=amazon-browser-us').json()['listings'][0]['asin'] == A
    url = '/api/products/' + lid
    snapshot = owner.get(url).json()['history'][0]['id']
    for suffix in ('', f'/snapshots/{snapshot}', '/source-capture', '/source-capture/context',
                   '/images/cached?url=x'):
        assert other.get(url + suffix, headers={'X-Generation-Job':'fake'}).status_code == 404
    assert other.patch(url+'/edits',json=dict(expected_revision=0,field='copy.title',value='x')).status_code == 404
    assert other.post(url+'/images/upload',content=b'test').status_code == 404
    # A JSON import, even one restoring a collector export, must not grant access to the private row.
    restored = owner.get('/api/export.json?namespace=amazon-browser-us').json()
    assert other.post('/api/imports',json=restored).json()['created'] == 1
    assert other.get(url).status_code == 404
    assert other.get('/api/products?source=Amazon').json()['total'] == 2
    assert collect(other, monkeypatch) == lid
    assert other.get(url).status_code == owner.get(url).status_code == 200


def test_prelisting_selects_visible_rows_but_existing_batch_is_shared(team, monkeypatch):
    owner, _ = login(team, 'viewer')
    other, _ = login(team)
    lid = collect(owner, monkeypatch)
    assert owner.post('/api/imports',json=dict(namespace='test',label='x',listings=[product(7).model_dump()])).is_success
    assert other.post('/api/prelisting/selection',json={'filters':{}}).json()['total'] == 1
    plan = inputs(owner)
    plan.pop('filters')
    plan['listing_ids'] = [lid]
    for endpoint in ('preview','templates','selection'):
        data = plan if endpoint != 'selection' else {'listing_ids':[lid]}
        assert other.post('/api/prelisting/'+endpoint,json=data).status_code == 409
    batch, _ = create(owner,plan)
    endpoint = '/api/prelisting/batches/' + batch['id'] + '/products/'
    assert other.get(endpoint+lid).json()['catalog_visible'] is False
    assert other.get(endpoint+'wrong').status_code == 404
    with team.state.catalog.connect() as db:
        db.execute('INSERT INTO listing_generation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('pending',batch['id'],'awaiting_sources',0,plan['store_id'],'',0,'',1,'{}','',0,0))
    url = '/api/products/'+lid+'/source-capture'
    job = {'X-Generation-Job':'pending'}
    assert other.get(url+'/context',headers=job).is_success
    assert other.get(url,headers=job).status_code == 404
    assert other.post(url+'/sync',headers=job,json={}).status_code == 404
    assert other.post(url,headers=job,json={}).status_code == 409
    assert other.get('/api/products/'+lid).status_code == 404
    made, _ = create(other,inputs(other))
    assert made['preview']['total'] == 1 and made['preview']['items'][0]['listing_id'] != lid
    assert other.get('/api/prelisting/batches').json()['total'] == 2


def test_only_new_admin_can_administer_catalog(team, monkeypatch):
    legacy, _ = login(team)
    lid = collect(legacy, monkeypatch)
    store = team.state.auth
    with pytest.raises(ValueError,match='已经存在'):
        store.create_user('admin',PASSWORD,catalog_admin=True)
    manager = store.create_user('catalog_admin', PASSWORD, catalog_admin=True, temporary=False)
    admin, response = login(team,'catalog_admin')
    assert response.json()['user']['catalog_admin']
    assert admin.get('/api/products/'+lid).is_success
    assert admin.get('/api/products').json()['total'] == 1
    assert admin.get('/api/stats').json()['listings'] == 1
    assert legacy.post('/api/admin/users',json=dict(username='newbie',password=PASSWORD,
                       role='admin',catalog_admin=True)).json()['catalog_admin'] is False
    path = '/api/admin/users/' + str(manager['id'])
    assert legacy.patch(path,json=dict(role='admin',active=False)).status_code == 403
    assert legacy.post(path+'/password',json=dict(new_password=PASSWORD)).status_code == 403
    assert legacy.post('/api/admin/users/2/password',json=dict(new_password=PASSWORD)).status_code == 403
    assert admin.get('/api/products/'+lid).is_success


def test_backfill_only_successful_collector_receipts(team):
    from catalog.models import ImportBundle
    catalog = team.state.catalog
    catalog.ingest(ImportBundle(namespace='amazon-browser-ca', label='CA',
                               listings=[product(i,source='Amazon_CA') for i in range(2)]))
    visible, skipped = [row['id'] for row in catalog.export()]
    with catalog.connect() as db:
        db.execute('DELETE FROM migrations WHERE version=30')
        db.execute('DELETE FROM listing_import_attribution')
        for uid,state,lid in [(1,'complete',visible),(2,'complete',visible),(3,'cancelled',skipped)]:
            db.execute('INSERT INTO amazon_import_jobs VALUES(?,?,?,?,?,?)',
                       (str(uid),uid,'now',1,state,json.dumps({'listing_ids':[lid]})))
    upgraded = Catalog(catalog.path)
    AuthStore(upgraded)
    for uid in (1,2):
        assert [x['id'] for x in upgraded.find(actor_id=uid)['items']] == [visible]
    assert upgraded.stats(source='Amazon_CA',actor_id=3)['listings'] == 0
    assert upgraded.stats(source='Amazon_CA')['listings'] == 2

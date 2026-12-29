"""Run unchanged against real Redis by setting CATALOG_TEST_REDIS_URL to a test instance."""
import json
import os
import uuid
from contextlib import nullcontext

import pytest

from catalog.database import write_lock
from catalog.models import ImportBundle
from catalog.redis_cache import Changes, RedisCache
from test_auth import team, login, PASSWORD
from test_catalog_access import collect
from test_prelisting import local, inputs, create, product
from test_giga import settings
from test_giga_prelisting import warehouse
from test_walmart_accounts import vault
from test_walmart_publishing import publishing


class MemoryClient(dict):
    def mget(self, keys):
        return [self.get(key) for key in keys]

    def pipeline(self, transaction):
        return nullcontext(self)

    def set(self, key, value, ex, nx=False):
        assert ex > 0
        if not nx or key not in self:
            self[key] = value.encode() if isinstance(value, str) else value

    def execute(self):
        pass

    def ping(self):
        return True

    def close(self):
        pass


@pytest.fixture(autouse=True)
def cache_backend(monkeypatch):
    monkeypatch.setenv('CATALOG_REDIS_NAMESPACE', uuid.uuid4().hex)
    url = os.getenv('CATALOG_TEST_REDIS_URL')
    if url:
        monkeypatch.setenv('CATALOG_REDIS_URL', url)
        assert RedisCache('probe').stats()['connected']
    else:
        monkeypatch.delenv('CATALOG_REDIS_URL', raising=False)
        client = MemoryClient()
        init = RedisCache.__init__
        def fake(self, database):
            init(self, database)
            self.configured = True
            self.client = client
        monkeypatch.setattr(RedisCache, '__init__', fake)


def test_page_hits_avoid_queries_and_commit_invalidates(local, monkeypatch):
    client, catalog = local
    cache = catalog.cache
    urls = ['/api/products?price_min=1', '/api/stats', '/api/prelisting/batches']
    before = [client.get(url).json() for url in urls]
    assert before[0]['total'] == before[1]['listings'] == 3 and before[2]['total'] == 0
    with pytest.raises(RuntimeError), catalog.connect() as db:
        db.execute("UPDATE listings SET store='wrong'")
        raise RuntimeError()
    with monkeypatch.context() as patch:
        patch.setattr(catalog, 'connect', lambda: pytest.fail('warm request used SQL'))
        assert [client.get(url).json() for url in urls] == before
    assert client.get('/api/products?price_min=9999').json()['total'] == 0
    assert client.get('/api/products?price_min=-1').status_code == 422
    assert client.get('/api/products?source=Amazon_CA').json()['total'] == 0
    assert len(client.get('/api/products?page_size=1').json()['items']) == 1
    catalog.ingest(ImportBundle(namespace='test', label='added', listings=[product(99)]))
    assert client.get(urls[0]).json()['total'] == client.get(urls[1]).json()['listings'] == 4
    create(client, inputs(client))
    assert client.get(urls[2]).json()['total'] == 1
    assert cache.stats()['hits'] >= 3 and cache.stats()['errors'] == 0


def test_visibility_and_admin_status_are_not_shared(team, monkeypatch):
    owner, _ = login(team, 'editor')
    other, _ = login(team, 'viewer')
    collect(owner, monkeypatch)
    for path, count in [('/api/products', 'total'), ('/api/stats', 'listings')]:
        assert owner.get(path).json()[count] == 1
        assert other.get(path).json()[count] == 0
        assert owner.get(path).json()[count] == 1
    team.state.auth.create_user('monitor', PASSWORD, temporary=False, catalog_admin=True)
    admin, _ = login(team, 'monitor')
    data = admin.get('/api/admin/runtime').json()['database']['redis']
    assert data['connected'] and data['hits'] >= 2 and data['hit_rate'] > 0
    assert 'redis' not in other.get('/api/admin/runtime').json().get('database', {})
    owner.post('/api/auth/logout')
    assert owner.get('/api/products').status_code == 401


def test_only_changed_batch_is_reloaded_and_checks_have_separate_keys(local, monkeypatch):
    from catalog import prelisting
    client, catalog = local
    a, _ = create(client, inputs(client))
    store = next(s for s in client.get('/api/listing-stores').json() if s['name'] == 'MYZ-L-18')
    b, _ = create(client, inputs(client, store_id=store['id']))
    ids = [a['id'], b['id']]
    path = '/api/prelisting/generation-progress'
    calls = []
    original = prelisting.batch_sku_checks
    def checked(db, selected, pg):
        calls.append(list(selected))
        return original(db, selected, pg)
    monkeypatch.setattr(prelisting, 'batch_sku_checks', checked)
    def progress():
        return client.get(path, params={'ids':ids, 'include_checks':'true'}).json()
    assert progress()[ids[0]]['generation'] is None
    assert client.get(path, params={'ids':ids}).json() == {}
    with catalog.connect() as db:
        write_lock(db, batch_id=ids[0])
        report = json.dumps({'total':3, 'rows':{'sku':{'state':'complete'}}})
        db.execute('INSERT INTO listing_generation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('new', ids[0], 'running', 1, 1, '', 1, '', None, report, '', 10, 10))
    after = progress()
    assert after[ids[0]]['generation']['filled'] == 1
    assert after[ids[1]]['generation'] is None
    assert progress() == after and calls == [ids, ids[:1]]


def test_compact_poll_matches_sku_and_stop_invalidates(publishing, monkeypatch):
    from catalog import listing_generation_jobs as jobs
    from test_listing_generation import AI
    client, catalog, _, _, batch, base, _ = publishing
    job = jobs.start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=AI(), schedule=False)
    path = base + '/generation'
    skus = [r['platform_sku'] for r in client.get(base).json()['rows']]
    original = jobs.latest
    calls = []
    def read(db, bid):
        calls.append(bid)
        return original(db, bid)
    monkeypatch.setattr(jobs, 'latest', read)
    def compact(sku):
        return client.get(path, params={'detail_sku':sku}).json()['job']
    assert compact(skus[0]) == compact(skus[0])
    assert compact(skus[1])['id'] == job['id']
    assert client.get(path).json()['job']['id'] == job['id']
    assert len(calls) == 3
    assert client.post(path + '/' + job['id'] + '/cancel').is_success
    assert compact(skus[0])['state'] == 'interrupted'


def test_late_reader_cannot_overwrite_newer_data(local):
    _, catalog = local
    cache = catalog.cache
    other = RedisCache(catalog.path if catalog.postgres else catalog.path.resolve())
    def slow():
        changes = Changes()
        changes.table('listings')
        other.invalidate(changes)
        assert other.read('products', 'page', lambda: {'price':2}) == {'price':2}
        return {'price':1}
    assert cache.read('products', 'page', slow) == {'price':1}
    assert cache.read('products', 'page', lambda: pytest.fail('expected hit')) == {'price':2}
    other.close()


def test_redis_failure_does_not_undo_commit_or_replay_loader(local, monkeypatch, caplog):
    client, catalog = local
    cache = catalog.cache
    assert client.get('/api/stats').json()['listings'] == 3
    def fail(*args, **kwargs):
        raise ConnectionError('private-redis-credential')
    monkeypatch.setattr(cache.client, 'pipeline', fail)
    catalog.ingest(ImportBundle(namespace='test', label='added', listings=[product(99)]))
    assert client.get('/api/stats').json()['listings'] == 4
    assert not cache.stats()['connected'] and cache.stats()['errors'] == 1
    assert 'private-redis-credential' not in caplog.text
    monkeypatch.setattr(cache, '_retry_at', 0)
    monkeypatch.setattr(cache.client, 'mget', fail)
    calls = []
    def broken_loader():
        calls.append(1)
        raise RuntimeError('business failure')
    with pytest.raises(RuntimeError, match='business failure'):
        cache.read('products', 'other', broken_loader)
    assert calls == [1]


def test_edit_invalidates_only_affected_product_source(local, monkeypatch):
    from test_editing import edit
    client, catalog = local
    us = '/api/products?source=Amazon'
    ca = '/api/products?source=Amazon_CA'
    before = client.get(ca).json()
    assert client.get(us).json()['total'] > 0
    assert edit(client, {'field':'copy.title'}, 'Updated product').status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(catalog, 'connect', lambda: pytest.fail('unrelated source cache was invalidated'))
        assert client.get(ca).json() == before
    assert any(row['title'] == 'Updated product' for row in client.get(us).json()['items'])

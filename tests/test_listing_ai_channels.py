import json

import pytest

from catalog.listing_ai_client import ListingAISettings, ListingAIError, public_channels, client_for_report
from test_giga import settings
from test_giga_prelisting import warehouse, plan
from test_prelisting import create
from test_listing_shared_collection import amazon
from test_walmart_publishing import publishing
from test_walmart_accounts import vault


@pytest.fixture
def channels(monkeypatch, tmp_path):
    monkeypatch.setenv('CATALOG_ENVIRONMENT', 'production')
    monkeypatch.setenv('CATALOG_LISTING_AI_ENV_FILE', str(tmp_path/'absent.env'))
    monkeypatch.setenv('CATALOG_LISTING_AI_CHANNEL', 'gpt')
    for channel, model in [('GPT', 'gpt-6-astra'), ('GEMINI', 'gemini-4-neon')]:
        for name, value in dict(ENABLED='1', MODEL=model, KEY=channel.lower()+'-private-key',
                                BASE_URL='https://ai.example.test/v1').items():
            monkeypatch.setenv('CATALOG_LISTING_AI_'+channel+'_'+name, value)


def test_channel_selection_keeps_keys_separate_and_private(channels, monkeypatch):
    gpt, gemini = ListingAISettings(), ListingAISettings('gemini')
    assert gpt.channel == 'gpt' and gpt.key == 'gpt-private-key'
    assert gemini.model == 'gemini-4-neon' and gemini.key == 'gemini-private-key'
    assert all(p['configured'] for p in public_channels())
    assert 'private-key' not in json.dumps(public_channels())
    monkeypatch.delenv('CATALOG_LISTING_AI_GEMINI_KEY')
    monkeypatch.setenv('CATALOG_LISTING_AI_KEY', 'default-private-key')
    assert not ListingAISettings('gemini').configured
    assert ListingAISettings('gemini').keys == []
    assert ListingAISettings('gpt').configured
    assert len(public_channels()) == 2
    with pytest.raises(ListingAIError):
        ListingAISettings('unknown')


def test_recovered_job_uses_saved_channel_and_detects_changed_model(channels, monkeypatch):
    report = dict(ai_channel='gemini', model='gemini-4-neon')
    assert client_for_report(report).settings.key == 'gemini-private-key'
    assert client_for_report({'model': 'gemini-4-neon'}).settings.channel == 'gemini'
    monkeypatch.setenv('CATALOG_LISTING_AI_GEMINI_MODEL', 'some-new-model')
    with pytest.raises(ListingAIError):
        client_for_report(report)


@pytest.mark.parametrize('missing_price', [False, True])
def test_create_batch_prepares_catalog_draft_and_waits_for_model(publishing, channels, monkeypatch, missing_price):
    from catalog.models import ImportBundle
    from test_prelisting import inputs, product
    import catalog.listing_generation_jobs as jobs

    client, catalog, _, _, _, _, _ = publishing
    goods = [product(70), product(71)]
    for item in goods:
        child = item.variants[0]
        child.copy.title = 'Wood chair'
        child.copy.features = ['Solid wood frame']
        child.images = ['https://example.com/chair.jpg']
    if missing_price:
        goods[1].variants[0].source_facts = {'price_source': 'NONE', 'price_reason': '无法识别发货方'}
    catalog.ingest(ImportBundle(namespace='auto-prepare', label='test', listings=goods))
    scheduled = []
    monkeypatch.setattr(jobs, 'schedule_job', lambda c, p, jid, ai: scheduled.append(ai.settings.channel) or True)

    batch, payload = create(client, inputs(client, filters={'source': 'Amazon'}))
    path = f"/api/prelisting/batches/{batch['id']}/walmart"
    doc = client.get(path).json()
    assert doc is not None and len(doc['rows']) == 2
    assert all(row['visible']['mainImageUrl'] == 'https://example.com/chair.jpg' for row in doc['rows'])
    assert client.get(path+'/generation').json()['job'] is None
    assert client.post(path+'/generation', json={}).status_code == 409
    assert not scheduled
    config = client.get('/api/prelisting/ai-models')
    assert config.status_code == 200
    assert [option['channel'] for option in config.json()['channels']] == ['gpt', 'gemini']
    assert 'private-key' not in config.text

    result = client.post(path+'/generation', json={'channel': 'gemini'})
    assert result.status_code == 200, result.text
    job = result.json()
    assert job['report']['ai_channel'] == 'gemini'
    assert job['report']['model'] == 'gemini-4-neon'
    by_source = {row['source_sku']: row['platform_sku'] for row in doc['rows']}
    targets = job['report']['source_targets']
    assert not targets
    child = next(r for r in doc['rows'] if r['source_sku'] == 'child-71')
    assert (not child['orderable'].get('price')) == missing_price
    reused = job['report']['rows']
    assert set(reused) == set(by_source.values()) - {target['platform_sku'] for target in targets}
    assert all(row['source_collection']['method'] == 'catalog' for row in reused.values())
    assert job['state'] == 'queued'
    assert scheduled == ['gemini']

    retry = client.post('/api/prelisting/batches', json=payload)
    assert retry.json()['id'] == batch['id']
    assert client.get(path+'/generation').json()['job']['id'] == job['id']
    assert scheduled == ['gemini']


def test_api_and_queued_dispatch_keep_selected_channel(publishing, channels, monkeypatch):
    import catalog.listing_generation_jobs as jobs
    client, catalog, _, _, batch, _, _ = publishing
    scheduled = []
    monkeypatch.setattr(jobs, 'schedule_job', lambda c, p, jid, ai: scheduled.append(ai.settings) or True)
    endpoint = f"/api/prelisting/batches/{batch['id']}/walmart/generation"
    summary = client.get(endpoint).json()
    assert summary['ai']['channel'] == 'gpt'
    assert len(summary['channels']) == 2
    assert 'private-key' not in json.dumps(summary)
    assert client.post(endpoint, json={'channel':'unknown'}).status_code == 422
    result = client.post(endpoint, json={'channel':'gemini'})
    assert result.status_code == 200, result.text
    assert result.json()['report']['ai_channel'] == 'gemini'
    assert result.json()['report']['model'] == 'gemini-4-neon'
    assert scheduled[-1].key == 'gemini-private-key'
    assert client.post(endpoint, json={'channel':'gpt'}).status_code == 409
    scheduled.clear()
    jobs.dispatch_queued(catalog, client.app.state.walmart_publisher)
    assert [s.channel for s in scheduled] == ['gemini']
    assert scheduled[0].model == 'gemini-4-neon'


def test_source_resume_keeps_gemini_after_default_switch(amazon, channels, monkeypatch):
    import catalog.listing_generation_jobs as jobs
    from catalog.listing_shared_collection import resume_sources
    from test_listing_shared_collection import capture_all
    client, catalog, _, _, batch, endpoint, _ = amazon
    scheduled = []
    monkeypatch.setattr(jobs, 'schedule_job', lambda c, p, jid, ai: scheduled.append(ai.settings) or True)
    result = client.post(endpoint+'/generation', json={'channel':'gemini'})
    assert result.status_code == 200, result.text
    job = result.json()
    assert job['state'] == 'awaiting_sources'
    receipts = capture_all(amazon, job)
    resumed = resume_sources(catalog, client.app.state.walmart_publisher, batch['id'],
                             job['id'], receipts)
    assert resumed['state'] == 'queued'
    assert [item.channel for item in scheduled] == ['gemini']
    assert scheduled[0].key == 'gemini-private-key'


def test_legacy_config_still_works_without_channel_selection(monkeypatch, tmp_path):
    monkeypatch.setenv('CATALOG_LISTING_AI_ENV_FILE', str(tmp_path/'absent'))
    monkeypatch.delenv('CATALOG_LISTING_AI_CHANNEL', raising=False)
    monkeypatch.setenv('CATALOG_LISTING_AI_ENABLED', '1')
    monkeypatch.setenv('CATALOG_LISTING_AI_KEY', 'legacy-gpt-key')
    monkeypatch.setenv('CATALOG_LISTING_AI_BASE_URL', 'https://ai.example.test/v1')
    monkeypatch.setenv('CATALOG_LISTING_AI_MODEL', 'gpt-6-astra')
    assert not public_channels()
    old = ListingAISettings()
    assert old.configured and old.channel == '' and old.total_parallel == 10


@pytest.mark.parametrize('channel,number_keys', [('gpt', 1), ('gpt', 5), ('gemini', 1), ('gemini', 4)])
def test_each_key_allows_ten_requests_shared_across_clients(channels, monkeypatch, channel, number_keys):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import httpx
    from catalog.ai_dispatch import key_pool
    from catalog.listing_ai_client import ListingAIClient
    from test_ai_dispatch import completion
    monkeypatch.setenv(f'CATALOG_LISTING_AI_{channel.upper()}_KEYS',
                       json.dumps([f'{channel}-extra-{i}' for i in range(number_keys-1)]))
    monkeypatch.setenv('CATALOG_AI_KEY_PARALLEL', '2')  # Obsolete cap cannot suppress the new rule.
    ai = ListingAISettings(channel)
    capacity = number_keys * 10
    assert ai.key_parallel == 10 and ai.total_parallel == capacity
    pool = key_pool(ai.base_url, ai.keys, ai.key_parallel, ai.total_parallel)
    full, release = threading.Event(), threading.Event()
    lock = threading.Lock()
    active, peak = 0, 0

    def remote(request):
        nonlocal active, peak
        body = json.loads(request.content)
        assert body['model'] == ai.model
        with lock:
            active += 1
            peak = max(peak, active)
            if active == capacity:
                full.set()
        try:
            assert release.wait(5)
            return completion()
        finally:
            with lock:
                active -= 1

    ai.stream = False
    from catalog.operator_dispatch import current_operator
    def request(n):
        token = current_operator.set(f'employee-{n % 6}')
        try:
            return ListingAIClient(ai, httpx.MockTransport(remote)).query('test', {})
        finally:
            current_operator.reset(token)
    with ThreadPoolExecutor(capacity+5) as executor:
        futures = [executor.submit(request, n) for n in range(capacity+5)]
        try:
            assert full.wait(3)
            assert pool.stats()['active'] == capacity
            assert [key['active'] for key in pool.stats()['per_key']] == [10]*number_keys
        finally:
            release.set()
        assert [f.result(5) for f in futures] == [{'ok': True}]*(capacity+5)
    assert peak == capacity and pool.stats()['active'] == 0


def test_timeout_tries_another_key_before_switching_provider(channels, monkeypatch):
    import httpx
    from catalog.ai_dispatch import _pools, key_pool
    from catalog.listing_ai_client import ListingAIClient
    from test_ai_dispatch import completion

    _pools.clear()
    monkeypatch.setenv('CATALOG_LISTING_AI_GEMINI_KEYS', '["gemini-backup-key"]')
    calls = []

    def remote(request):
        key = request.headers['Authorization']
        calls.append(key)
        if key == 'Bearer gemini-private-key':
            raise httpx.ReadTimeout('provider stalled')
        return completion()

    settings = ListingAISettings('gemini')
    settings.stream = False
    result = ListingAIClient(settings, httpx.MockTransport(remote)).query('test', {})
    assert result == {'ok': True}
    assert calls == ['Bearer gemini-private-key', 'Bearer gemini-backup-key']
    usage = key_pool(settings.base_url, settings.keys, 10, 20).stats()
    assert usage['per_key'][0]['timeout_streak'] == 1 and usage['cooling'] == 0
    assert usage['per_key'][1]['cooling'] is False


def test_all_preferred_keys_timeout_falls_back_then_returns_after_cooldown(channels, monkeypatch):
    from types import SimpleNamespace
    import httpx
    from catalog.ai_dispatch import _pools, key_pool
    from catalog.listing_ai_client import ListingAIClient
    from test_ai_dispatch import completion

    _pools.clear()
    now = 100
    monkeypatch.setattr('catalog.ai_dispatch.time', SimpleNamespace(monotonic=lambda: now))
    calls = []

    def remote(request):
        body = json.loads(request.content)
        model = body['model']
        calls.append(model)
        if model == 'gemini-4-neon' and calls.count(model) <= 3:
            raise httpx.ReadTimeout('provider stalled')
        return completion()

    settings = ListingAISettings('gemini')
    settings.stream = False
    monkeypatch.setenv('CATALOG_LISTING_AI_GPT_STREAM', '0')
    client = ListingAIClient(settings, httpx.MockTransport(remote))
    assert client.query('test', {}) == {'ok': True}
    assert calls == ['gemini-4-neon', 'gpt-6-astra']
    assert client.usage_history[-1]['channel'] == 'gpt'
    assert client.usage_history[-1]['fallback_from'] == 'gemini'

    pool = key_pool(settings.base_url, settings.keys, 10, 10)
    assert pool.stats()['cooling'] == 0
    for _ in range(3):
        assert client.query('test', {}) == {'ok': True}
    assert calls == ['gemini-4-neon', 'gpt-6-astra'] * 3 + ['gpt-6-astra']
    assert pool.stats()['per_key'][0]['cooldown_seconds'] == 30
    now += 30
    assert client.query('test', {}) == {'ok': True}
    assert calls[-1] == 'gemini-4-neon'
    assert pool.stats()['available'] == 10
    assert pool.stats()['per_key'][0]['timeout_streak'] == 0


def test_production_still_requires_verified_store(warehouse, channels):
    client, _, _, _ = warehouse
    batch, _ = create(client, plan(client))
    endpoint = f"/api/prelisting/batches/{batch['id']}/walmart"
    assert client.post(endpoint+'/taxonomy').status_code == 409
    result = client.post(endpoint+'/generation', json={'channel': 'gemini'})
    assert result.status_code == 409
    assert '绑定' in result.json()['detail']

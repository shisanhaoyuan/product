"""Saturate the actual provider workers and request gates without external calls."""
import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx

from catalog.ai_dispatch import _pools, key_pool
from catalog.generation_dispatch import GenerationExecutor, sku_pool, row_capacity
from catalog.listing_ai_client import ListingAIClient, ListingAISettings, public_configuration
from catalog import listing_generation_jobs as jobs
from test_listing_ai_channels import channels
from test_listing_generation import AI, generation_image_downloads
from test_walmart_publishing import publishing
from test_walmart_accounts import vault
from test_giga_prelisting import warehouse
from test_giga import settings


def test_both_providers_fill_each_key_and_complete_each_sku_once(channels, monkeypatch):
    _pools.clear()
    monkeypatch.setenv('CATALOG_LISTING_AI_GPT_KEYS', json.dumps([f'gpt-{n}' for n in range(4)]))
    monkeypatch.setenv('CATALOG_LISTING_AI_GEMINI_KEYS', json.dumps([f'gemini-{n}' for n in range(3)]))
    ready = {channel: threading.Event() for channel in ('gpt', 'gemini')}
    release = threading.Event()
    lock = threading.Lock()
    active, peak, visited = Counter(), Counter(), Counter()
    clients = {}

    for channel in ready:
        settings = ListingAISettings(channel)
        settings.stream = False

        def remote(request, channel=channel, settings=settings):
            payload = json.loads(json.loads(request.content)['messages'][1]['content'])
            task = (channel, payload['source_sku'])
            key = request.headers['Authorization']
            with lock:
                visited[task] += 1
                active[channel] += 1
                active[key] += 1
                peak[key] = max(peak[key], active[key])
                if active[channel] == settings.total_parallel:
                    ready[channel].set()
            try:
                assert release.wait(15)
                return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {
                    'content': json.dumps({'sku': payload['source_sku'], 'channel': channel})}}]})
            finally:
                with lock:
                    active[channel] -= 1
                    active[key] -= 1

        clients[channel] = ListingAIClient(settings, httpx.MockTransport(remote))

    futures = []
    try:
        for channel, client in clients.items():
            assert row_capacity(client.settings) >= client.settings.total_parallel * 2
            # Six operators share both providers, each limited to 15 live requests.
            for n in range(client.settings.total_parallel * 2):
                future = sku_pool(client).submit(f'employee-{n % 6}', client.query, 'test', {'source_sku': str(n)})
                futures.append((channel, str(n), future))
        assert all(event.wait(10) for event in ready.values())
        from catalog.ai_dispatch import _ADMISSION, _OPERATOR_ACTIVE
        with _ADMISSION:
            assert len(_OPERATOR_ACTIVE) == 6
            assert set(_OPERATOR_ACTIVE.values()) == {15}
        config = public_configuration()
        for channel in config['channels']:
            limit = 50 if channel['channel'] == 'gpt' else 40
            assert channel['usage']['active'] == channel['total_parallel'] == limit
            assert [key['active'] for key in channel['usage']['per_key']] == [10] * (limit // 10)
        assert 'private-key' not in json.dumps(config)
    finally:
        release.set()
    for channel, sku, future in futures:
        assert future.result(10) == {'sku': sku, 'channel': channel}
    assert len(visited) == len(futures) and set(visited.values()) == {1}
    assert set(peak.values()) == {10}
    assert not any(active.values())


def test_full_gpt_coordinators_do_not_block_gemini_or_duplicate_job(tmp_path, monkeypatch):
    monkeypatch.setenv('CATALOG_GENERATION_WORKERS', '1')
    pool = GenerationExecutor()
    monkeypatch.setattr(jobs, 'POOL', pool)
    catalog = SimpleNamespace(path=str(tmp_path/'db'))
    started = {channel: threading.Event() for channel in ('gpt', 'gemini')}
    release = threading.Event()
    calls = Counter()
    lock = threading.Lock()

    def run(catalog, publisher, jid, ai):
        with lock:
            calls[jid] += 1
        started[ai.settings.channel].set()
        assert release.wait(8)

    monkeypatch.setattr(jobs, 'run_job', run)
    gpt = SimpleNamespace(settings=SimpleNamespace(channel='gpt'))
    gemini = SimpleNamespace(settings=SimpleNamespace(channel='gemini'))
    try:
        with ThreadPoolExecutor(10) as submitters:
            assert all(submitters.map(lambda _: jobs.schedule_job(catalog, None, 'gpt-job', gpt), range(20)))
        assert started['gpt'].wait(3)
        assert not jobs.schedule_job(catalog, None, 'second-gpt-job', gpt)
        assert jobs.schedule_job(catalog, None, 'gemini-job', gemini)
        assert started['gemini'].wait(3)
        assert calls == {'gpt-job': 1, 'gemini-job': 1}
    finally:
        release.set()
        pool.shutdown()
    assert not any(key[0] == str(catalog.path) for key in jobs._INFLIGHT)


def test_duplicate_keys_do_not_add_capacity_and_cooldown_is_local(channels, monkeypatch):
    _pools.clear()
    monkeypatch.setenv('CATALOG_LISTING_AI_GEMINI_KEYS', '["gemini-private-key","extra","extra"]')
    settings = ListingAISettings('gemini')
    assert settings.total_parallel == 20
    pool = key_pool(settings.base_url, settings.keys, 10, settings.total_parallel)
    pool.cooldown(0, 30)
    with pool.acquire() as (index, _):
        assert index == 1
        stats = {p['channel']: p['usage'] for p in public_configuration()['channels']}
        assert stats['gemini']['active'] == 1 and stats['gemini']['available'] == 9
        assert stats['gemini']['cooling'] == 1
        assert stats['gpt']['available'] == 10 and stats['gpt']['cooling'] == 0


def test_queued_gemini_passes_same_users_full_gpt_lane(publishing, channels, monkeypatch):
    client, catalog, _, _, batch, _, _ = publishing
    ai = AI()
    ai.settings = SimpleNamespace(channel='gpt', model='gpt-6-astra')
    seed = jobs.start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=ai, schedule=False)
    with catalog.connect() as db:
        db.execute("UPDATE listing_generation_jobs SET state='running' WHERE id=?", (seed['id'],))
        for n in range(4):  # Fill the new five-batch per-user GPT allowance.
            report = dict(seed['report'], ai_channel='gpt', model='gpt-6-astra')
            db.execute('''INSERT INTO listing_generation_jobs
                SELECT ?,batch_id,'running',revision,store_id,partner_id,binding_revision,input_hash,
                actor_id,?,message,started_at+?,updated_at FROM listing_generation_jobs WHERE id=?''',
                (f'gpt-running-{n}', json.dumps(report), n+1, seed['id']))
        for jid, channel in [('gpt-queued', 'gpt'), ('gemini-queued', 'gemini')]:
            report = dict(seed['report'], ai_channel=channel,
                          model='gpt-6-astra' if channel == 'gpt' else 'gemini-4-neon')
            db.execute('''INSERT INTO listing_generation_jobs
                SELECT ?,batch_id,'queued',revision,store_id,partner_id,binding_revision,input_hash,
                actor_id,?,message,started_at+10,updated_at FROM listing_generation_jobs WHERE id=?''',
                (jid, json.dumps(report), seed['id']))
    dispatched = []
    def schedule(catalog, publisher, jid, ai):
        dispatched.append(jid)
        return ai.settings.channel != 'gpt'
    monkeypatch.setattr(jobs, 'schedule_job', schedule)
    jobs.dispatch_queued(catalog, client.app.state.walmart_publisher)
    assert dispatched == ['gemini-queued']
    with catalog.connect() as db:
        db.execute("UPDATE listing_generation_jobs SET state='complete' WHERE state='running'")
        db.execute("UPDATE listing_generation_jobs SET started_at=started_at-1 WHERE id='gpt-queued'")
    dispatched.clear()
    jobs.dispatch_queued(catalog, client.app.state.walmart_publisher)
    assert dispatched == ['gpt-queued', 'gemini-queued']  # Refusal cannot stop the loop.


def test_default_per_user_model_batch_limit_is_five(monkeypatch):
    from catalog.concurrency import setting
    monkeypatch.delenv('CATALOG_GENERATION_PER_USER', raising=False)
    assert setting('CATALOG_GENERATION_PER_USER', 5, maximum=5) == 5

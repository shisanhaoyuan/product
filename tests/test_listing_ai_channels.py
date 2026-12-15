import importlib.util
import json
from pathlib import Path

import pytest

from catalog.listing_ai_client import ListingAISettings, ListingAIError, public_channels, client_for_report
from test_giga import settings
from test_giga_prelisting import warehouse, plan
from test_prelisting import create
from test_listing_price_review import amazon
from test_walmart_publishing import publishing
from test_walmart_accounts import vault


@pytest.fixture
def channels(monkeypatch, tmp_path):
    monkeypatch.setenv('CATALOG_ENVIRONMENT', 'staging')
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
    monkeypatch.setenv('CATALOG_ENVIRONMENT', 'production')
    assert not public_channels()
    assert ListingAISettings().channel == ''
    with pytest.raises(ListingAIError):
        ListingAISettings('gpt')


def test_recovered_job_uses_saved_channel_and_detects_changed_model(channels, monkeypatch):
    report = dict(ai_channel='gemini', model='gemini-4-neon')
    assert client_for_report(report).settings.key == 'gemini-private-key'
    assert client_for_report({'model': 'gemini-4-neon'}).settings.channel == 'gemini'
    monkeypatch.setenv('CATALOG_LISTING_AI_GEMINI_MODEL', 'some-new-model')
    with pytest.raises(ListingAIError):
        client_for_report(report)


def test_api_and_queued_dispatch_keep_selected_channel(warehouse, channels, monkeypatch):
    import catalog.listing_generation_jobs as jobs
    client, catalog, _, _ = warehouse
    scheduled = []
    monkeypatch.setattr(jobs, 'schedule_job', lambda c, p, jid, ai: scheduled.append(ai.settings) or True)
    batch, _ = create(client, plan(client))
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


def migration():
    path = Path(__file__).resolve().parents[1]/'deploy/staging/restore-ai-channels.py'
    spec = importlib.util.spec_from_file_location('restore_ai_channels', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_restore_preserves_gemini_and_production_and_is_idempotent(tmp_path):
    module = migration()
    stage, prod = tmp_path/'stage.env', tmp_path/'prod.env'
    stage.write_text('CATALOG_ENVIRONMENT=staging\nCATALOG_DATABASE_URL=stage-db\n'
                     'CATALOG_LISTING_AI_ENABLED=1\nCATALOG_LISTING_AI_MODEL=gemini-4-neon\n'
                     'CATALOG_LISTING_AI_KEY=gemini-key\nCATALOG_LISTING_AI_BASE_URL=https://ai.example.test/v1\n')
    prod.write_text('CATALOG_LISTING_AI_ENABLED=1\nCATALOG_LISTING_AI_MODEL=gpt-6-astra\n'
                    'CATALOG_LISTING_AI_KEY=gpt-key\nCATALOG_LISTING_AI_BASE_URL=https://ai.example.test/v1\n'
                    'CATALOG_DATABASE_URL=production-db\n')
    before, original = prod.read_bytes(), stage.read_bytes()
    module.restore(stage, prod, tmp_path, tmp_path)
    values = module.read(stage)
    assert values['CHANNEL'] == 'gpt'
    assert values['MODEL'] == values['GEMINI_MODEL'] == 'gemini-4-neon'
    assert values['KEY'] == values['GEMINI_KEY'] == 'gemini-key'
    assert values['GPT_KEY'] == 'gpt-key'
    assert b'production-db' not in stage.read_bytes()
    assert prod.read_bytes() == before
    assert stage.stat().st_mode & 0o077 == 0
    backup = next(tmp_path.glob('stage.env.ai-backup-*'))
    assert backup.read_bytes() == original and backup.stat().st_mode & 0o077 == 0
    saved = stage.read_bytes()
    module.restore(stage, prod, tmp_path, tmp_path)
    assert stage.read_bytes() == saved
    assert len(list(tmp_path.glob('stage.env.ai-backup-*'))) == 1


def test_restore_missing_gpt_does_not_mutate_gemini(tmp_path):
    module = migration()
    stage, prod = tmp_path/'stage.env', tmp_path/'prod.env'
    stage.write_text('CATALOG_ENVIRONMENT=staging\nCATALOG_LISTING_AI_MODEL=gemini-4-neon\n')
    prod.write_text('')
    before = stage.read_bytes()
    with pytest.raises(ValueError):
        module.restore(stage, prod, tmp_path, tmp_path)
    assert stage.read_bytes() == before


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

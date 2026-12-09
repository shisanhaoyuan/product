"""Idle automatic repair takeover cannot interrupt a worker or revive stale writes."""
import json
import time

import pytest
from fastapi import HTTPException
from catalog.listing_ai_client import ListingAIError
from catalog.listing_generation_jobs import checked_context
from catalog.listing_shared_collection import resume_sources
from test_walmart_publishing import publishing, ready, send, submission
from test_walmart_review import outcome
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault


def waiting(env, *, state='awaiting_sources', automatic=True, lease=False):
    """模拟已有失败回执及等待一个来源的自动修复任务。"""
    c, catalog, _, _, batch, base, _ = env
    attempt = send(env, ready(env))
    outcome(catalog, attempt['id'], 'failed', ingestion_status='DATA_ERROR')
    doc = c.get(base).json()
    report = {'source_policy': 'catalog_first', 'source_targets': [{'platform_sku': attempt['skus'][1]}]}
    if lease:
        report['source_lease'] = {'token': 'browser', 'until': time.time() + 120}
    with catalog.connect() as db:
        db.execute('INSERT INTO listing_generation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('repair', batch['id'], state, doc['revision'], attempt['store_id'], attempt['partner_id'],
                    attempt['binding_revision'], 'hash', None, json.dumps(report), '等待补采', 1, int(time.time())))
        if automatic:
            db.execute("UPDATE listing_result_tasks SET repair_job_id='repair',state='repair_pending' WHERE attempt_id=?", (attempt['id'],))
    return attempt, doc


@pytest.mark.parametrize('state,lease', [('awaiting_sources', False), ('awaiting_sources', True), ('queued', False), ('running', False)])
def test_retry_takes_over_idle_repair_then_validates_and_submits(publishing, state, lease):
    c, catalog, _, _, batch, base, _ = publishing
    original, doc = waiting(publishing, state=state, lease=lease)
    sku = original['skus'][0]
    response = c.post(base + '/validate', json={'revision': doc['revision'], 'skus': [sku], 'take_over_waiting_repair': True})
    assert response.status_code == 200, response.text
    checked = response.json()
    assert checked['validation']['rows'][sku]['valid']
    with catalog.connect() as db:
        job = dict(db.execute("SELECT * FROM listing_generation_jobs WHERE id='repair'").fetchone())
        assert job['state'] == 'interrupted'
        assert json.loads(job['report_json'])['source_targets']
        assert db.execute('SELECT state FROM listing_result_tasks WHERE attempt_id=?', (original['id'],)).fetchone()[0] == 'pending'
        with pytest.raises(ListingAIError, match='生成任务已停止'):
            checked_context(db, job)
    with pytest.raises(HTTPException) as exc:
        resume_sources(catalog, c.app.state.walmart_publisher, batch['id'], 'repair', {}, schedule=False)
    assert exc.value.status_code == 409
    result = c.post(base + '/submit', json=submission(checked, skus=[sku], retry_attempt_id=original['id']))
    assert result.status_code == 200, result.text
    other = original['skus'][1]
    current = c.get(base).json()
    response = c.post(base + '/validate', json={'revision': current['revision'], 'skus': [other], 'take_over_waiting_repair': True})
    assert response.status_code == 200, response.text
    response = c.post(base + '/submit', json=submission(response.json(), skus=[other], retry_attempt_id=original['id']))
    assert response.status_code == 200, response.text
    with catalog.connect() as db:
        assert db.execute("SELECT count(*) FROM listing_generation_jobs WHERE state IN ('queued','running','awaiting_sources')").fetchone()[0] == 0


@pytest.mark.parametrize('options,explicit', [
    ({}, False), ({'automatic': False}, True),
    ({'automatic': False, 'state': 'running'}, True), ({'automatic': False, 'state': 'queued'}, True),
])
def test_retry_keeps_active_and_manual_generation_protected(publishing, options, explicit):
    c, catalog, _, _, _, base, _ = publishing
    original, doc = waiting(publishing, **options)
    response = c.post(base + '/validate', json={'revision': doc['revision'], 'skus': [original['skus'][0]],
                                              'take_over_waiting_repair': explicit})
    assert response.status_code == 409, response.text
    with catalog.connect() as db:
        assert db.execute("SELECT state FROM listing_generation_jobs WHERE id='repair'").fetchone()[0] == options.get('state', 'awaiting_sources')


def test_invalid_selection_does_not_cancel_waiting_job(publishing):
    c, catalog, _, _, _, base, _ = publishing
    _, doc = waiting(publishing)
    response = c.post(base + '/validate', json={'revision': doc['revision'], 'skus': ['wrong-sku'], 'take_over_waiting_repair': True})
    assert response.status_code == 422
    with catalog.connect() as db:
        assert db.execute("SELECT state FROM listing_generation_jobs WHERE id='repair'").fetchone()[0] == 'awaiting_sources'


def test_takeover_does_not_bypass_per_sku_validation(publishing):
    """接管等待不等于校验通过，缺失价格的商品仍单独失败。"""
    c, catalog, _, _, batch, base, _ = publishing
    original, doc = waiting(publishing)
    broken = original['skus'][1]
    rows = doc['rows']
    next(row for row in rows if row['platform_sku'] == broken)['orderable'].pop('price', None)
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,validation_json=? WHERE batch_id=?',
                   (json.dumps(rows), '{}', batch['id']))
    response = c.post(base + '/validate', json={'revision': doc['revision'], 'skus': original['skus'],
                                              'take_over_waiting_repair': True})
    assert response.status_code == 200, response.text
    validation = response.json()['validation']['rows']
    assert validation[original['skus'][0]]['valid']
    assert not validation[broken]['valid']


@pytest.mark.parametrize('worker', ['poll', 'dispatch'])
def test_background_retires_legacy_repair_without_ai_or_draft_changes(publishing, monkeypatch, worker):
    from catalog.listing_result_worker import tick
    from catalog.listing_generation_jobs import dispatch_queued
    c, catalog, _, _, _, base, _ = publishing
    _, doc = waiting(publishing, state='queued')
    def forbidden(*args, **kwargs):
        raise AssertionError('Result polling must not launch AI')
    monkeypatch.setattr('catalog.listing_generation_jobs.start_job', forbidden)
    monkeypatch.setattr('catalog.listing_generation_jobs.schedule_job', forbidden)
    if worker == 'poll':
        assert tick(c.app)
    else:
        dispatch_queued(catalog, c.app.state.walmart_publisher)
    after = c.get(base).json()
    assert after['rows'] == doc['rows'] and after['revision'] == doc['revision']
    with catalog.connect() as db:
        assert db.execute("SELECT state FROM listing_generation_jobs WHERE id='repair'").fetchone()[0] == 'interrupted'

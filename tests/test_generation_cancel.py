"""Generation stop/resume keeps durable SKU checkpoints."""
import json
import threading

import pytest

from catalog import listing_generation_jobs as jobs
from test_listing_generation import AI, generation_image_downloads
from test_listing_shared_collection import amazon, begin, capture_all, resume_sources
from test_walmart_publishing import publishing
from test_giga import settings
from test_giga_prelisting import warehouse
from test_walmart_accounts import vault


def test_cancel_marks_queued_job_interrupted_and_resume_carries_saved_rows(publishing):
    client, catalog, _, _, batch, base, _ = publishing
    ai = AI()
    first = jobs.start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=ai, schedule=False)
    sku = client.get(base).json()['rows'][0]['platform_sku']
    checkpoint = {sku: {'state': 'complete', 'preparation_state': 'ready', 'issues': [],
                         'fields': {'visible.color': {'value': 'Red'}}}}
    with catalog.connect() as db:
        db.execute("UPDATE listing_generation_jobs SET report_json=?,state='interrupted' WHERE id=?",
                   (json.dumps(first['report'] | {'rows': checkpoint}), first['id']))
    with catalog.connect() as db:
        report = json.loads(db.execute(
            'SELECT report_json FROM listing_generation_jobs WHERE id=?', (first['id'],)).fetchone()[0])
    assert report['rows'][sku]['preparation_state'] == 'ready'

    second = jobs.start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=ai, schedule=False)
    assert second['id'] != first['id']
    with catalog.connect() as db:
        resumed = json.loads(db.execute('SELECT report_json FROM listing_generation_jobs WHERE id=?',
                                         (second['id'],)).fetchone()[0])
    assert resumed['report_rows'] == checkpoint


def test_stop_endpoint_interrupts_running_task_and_signals_worker(publishing):
    client, catalog, _, _, batch, _, _ = publishing
    job = jobs.start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=AI(), schedule=False)
    signal = threading.Event()
    with catalog.connect() as db:
        db.execute("UPDATE listing_generation_jobs SET state='running' WHERE id=?", (job['id'],))
    with jobs._JOB_STOP_LOCK:
        jobs._JOB_STOP_EVENTS[job['id']] = signal
    response = client.post(f"/api/prelisting/batches/{batch['id']}/walmart/generation/{job['id']}/cancel")
    assert response.status_code == 200, response.text
    assert response.json()['state'] == 'interrupted'
    assert '已完成 SKU' in response.json()['message']
    assert signal.is_set()
    with jobs._JOB_STOP_LOCK:
        jobs._JOB_STOP_EVENTS.pop(job['id'], None)


def test_continue_keeps_counts_and_skips_rows_waiting_only_for_final_validation(publishing, monkeypatch):
    from test_images import picture
    client, catalog, _, _, batch, base, _ = publishing
    monkeypatch.setattr('catalog.listing_vision.fetch_image', lambda _: picture())
    publisher = client.app.state.walmart_publisher
    first = jobs.start_job(catalog, publisher, batch['id'], ai=AI(), schedule=False)
    jobs.run_job(catalog, publisher, first['id'], AI())
    old = client.get(base + '/generation').json()['job']
    assert old['state'] == 'complete'
    document = client.get(base).json()
    checkpoint = old['report']['rows']
    assert checkpoint
    for entry in checkpoint.values():
        entry.update(state='complete', preparation_state='awaiting_validation', issues=[])
    with catalog.connect() as db:
        db.execute("UPDATE listing_generation_jobs SET state='failed',report_json=? WHERE id=?",
                   (json.dumps(old['report'] | {'rows': checkpoint}), first['id']))
    resumed = jobs.start_job(catalog, publisher, batch['id'], ai=AI(), schedule=False)
    # The response immediately includes completed work, before the worker starts.
    assert resumed['report']['rows'] == checkpoint
    def forbidden(*args, **kwargs):
        raise AssertionError('saved rows must go straight to final validation')
    monkeypatch.setattr(jobs, 'fill_row', forbidden)
    monkeypatch.setattr('catalog.source_images.collect_images', forbidden)
    jobs.run_job(catalog, publisher, resumed['id'], AI())
    done = client.get(base + '/generation').json()['job']
    assert done['state'] == 'complete', done
    assert client.get(base).json()['rows'] == document['rows']


@pytest.mark.parametrize('review', [True, False])
def test_amazon_stop_continue_twice_only_runs_unfinished_sku(amazon, monkeypatch, review):
    client, catalog, _, _, batch, base, _ = amazon
    publisher = client.app.state.walmart_publisher
    monkeypatch.setenv('CATALOG_GENERATION_SKU_PARALLEL', '1')
    first = begin(amazon)
    receipts = capture_all(amazon, first)
    job = resume_sources(catalog, publisher, batch['id'], first['id'], receipts, ai=AI(), schedule=False)
    saved, unfinished = [r['platform_sku'] for r in client.get(base).json()['rows']]
    calls = []
    snapshots = []
    counts = []
    fill, check = jobs.fill_row, jobs.check_rows

    def check_one(*args, **kwargs):
        result = check(*args, **kwargs)
        if kwargs.get('skus') == {saved}:
            result['rows'][saved]['errors'] = [{'path': '', 'message': '需人工核对'}] if review else []
        return result

    def stop_during_second_row(row, *args, **kwargs):
        sku = row['platform_sku']
        calls.append(sku)
        progress = client.get('/api/prelisting/generation-progress', params={'ids': batch['id']}).json()
        counts.append(progress[batch['id']]['filled'])
        if sku == unfinished and len(snapshots) < 2:
            response = client.post(base + f"/generation/{job['id']}/cancel")
            response.raise_for_status()
            snapshots.append(response.json())
        return fill(row, *args, **kwargs)

    monkeypatch.setattr(jobs, 'check_rows', check_one)
    monkeypatch.setattr(jobs, 'fill_row', stop_during_second_row)
    for attempt in range(2):
        jobs.run_job(catalog, publisher, job['id'], AI())
        assert len(snapshots) == attempt + 1
        assert snapshots[-1]['state'] == 'interrupted'
        assert counts == [0] + [1] * (len(counts) - 1)
        checkpoint = snapshots[0]['report']['rows'][saved]
        assert checkpoint['state'] == ('review' if review else 'complete')
        assert snapshots[-1]['report']['rows'][saved] == checkpoint
        job = jobs.start_job(catalog, publisher, batch['id'], ai=AI(), schedule=False)
        assert job['state'] == 'queued'
        assert job['report']['rows'][saved] == checkpoint
        assert job['report']['rows'][unfinished]['state'] == 'pending'
        progress = client.get('/api/prelisting/generation-progress', params={'ids': batch['id']}).json()
        assert progress[batch['id']]['filled'] == 1
        assert progress[batch['id']]['sources'] == 2
    jobs.run_job(catalog, publisher, job['id'], AI())
    assert client.get(base + '/generation').json()['job']['state'] == 'complete'
    assert calls == [saved, unfinished, unfinished, unfinished]


def test_old_requeued_review_recovers_before_source_planning(amazon):
    client, catalog, _, _, batch, base, _ = amazon
    publisher = client.app.state.walmart_publisher
    old = begin(amazon)
    first, second = old['report']['source_targets']
    saved, unfinished = first['platform_sku'], second['platform_sku']
    # The old worker had started collecting the first SKU a second time.
    # The second SKU only reached its first validation and never finished it.
    rows = {
        saved: dict(state='running', preparation_state='collecting', estimated=0,
                    issues=[dict(path='orderable.price', message='需核对售价')],
                    fields={}, rounds=[], generation_issues=[], source_collection={'state': 'partial'}),
        unfinished: dict(state='running', preparation_state='validating', issues=[], fields={},
                         rounds=[], generation_issues=[]),
    }
    with catalog.connect() as db:
        report = old['report'] | dict(rows=rows, collected_sources={saved: 'previous-receipt'})
        db.execute("UPDATE listing_generation_jobs SET state='interrupted',report_json=? WHERE id=?",
                   (json.dumps(report), old['id']))
    for _ in range(2):
        job = jobs.start_job(catalog, publisher, batch['id'], ai=AI(), schedule=False)
        assert job['state'] == 'awaiting_sources'
        assert job['report']['source_targets'] == [second]
        assert job['report']['collected_sources'] == {}
        recovered = job['report']['rows'][saved]
        assert recovered['state'] == 'review'
        assert recovered['preparation_state'] == 'needs_prerequisite'
        assert recovered['issues'][0]['details'] == rows[saved]['issues']
        assert job['report']['rows'][unfinished]['state'] == 'pending'
        client.post(base + f"/generation/{job['id']}/cancel-sources").raise_for_status()

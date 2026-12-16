"""Generation stop/resume keeps durable SKU checkpoints."""
import json
import threading

from catalog import listing_generation_jobs as jobs
from test_listing_generation import AI
from test_walmart_publishing import publishing
from test_giga import settings
from test_giga_prelisting import warehouse
from test_walmart_accounts import vault


def test_cancel_marks_queued_job_interrupted_and_resume_carries_saved_rows(publishing):
    client, catalog, _, _, batch, _, _ = publishing
    ai = AI()
    first = jobs.start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=ai, schedule=False)
    checkpoint = {'W1': {'state': 'complete', 'preparation_state': 'ready', 'issues': [],
                         'fields': {'visible.color': {'value': 'Red'}}}}
    with catalog.connect() as db:
        db.execute("UPDATE listing_generation_jobs SET report_json=?,state='interrupted' WHERE id=?",
                   (json.dumps(first['report'] | {'rows': checkpoint}), first['id']))
    with catalog.connect() as db:
        report = json.loads(db.execute(
            'SELECT report_json FROM listing_generation_jobs WHERE id=?', (first['id'],)).fetchone()[0])
    assert report['rows']['W1']['preparation_state'] == 'ready'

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

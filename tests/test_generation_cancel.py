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

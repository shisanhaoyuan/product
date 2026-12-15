"""Batch searches summarize local receipts without expanding feed payloads."""
import json

import pytest

from test_giga import settings
from test_giga_prelisting import warehouse
from test_walmart_accounts import vault
from test_walmart_publishing import publishing, ready, send


@pytest.mark.parametrize(('result', 'state', 'category', 'counter'), [
    ({'status': 'ingested', 'published_status': 'SYSTEM_PROBLEM'}, 'complete', 'review_failed', 'review_failed_count'),
    ({'status': 'future_platform_status'}, 'complete', 'unknown', 'unknown_count'),
    (None, 'rejected', 'review_failed', 'review_failed_count'),
    (None, 'complete', 'unknown', 'unknown_count'),
])
def test_batch_summary_uses_local_results_without_feed_payload(publishing, result, state, category, counter):
    client, catalog, *_, batch, base, remote = publishing
    attempt = send(publishing, ready(publishing))
    sku = 'sku.with."quotes"[brackets]'
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_attempts SET state=?,payload_json=?,rows_json=?,results_json=? WHERE id=?',
                   (state, 'legacy payload unavailable', json.dumps([{'platform_sku': sku}]),
                    json.dumps({sku: result} if result is not None else {}), attempt['id']))
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?',
                   (json.dumps([{'platform_sku': sku}]), batch['id']))
    calls = len(remote.calls)
    response = client.get('/api/prelisting/batches', params={'status': category, 'q': batch['id']})
    assert response.status_code == 200, response.text
    page = response.json()
    assert page['total'] == 1
    assert page['items'][0][counter] == 1
    assert page['items'][0]['unsubmitted_count'] == 0
    assert len(remote.calls) == calls


def test_same_sku_keeps_each_batch_latest_receipt_and_metadata_scope(publishing):
    client, catalog, *_, batch, base, remote = publishing
    attempt = send(publishing, ready(publishing))
    with catalog.connect() as db:
        original = dict(db.execute('SELECT * FROM prelisting_batches WHERE id=?', (batch['id'],)).fetchone())
        original.update(id='another-batch', request_key='another-request')
        db.execute('INSERT INTO prelisting_batches (' + ','.join(original) + ') VALUES (' +
                   ','.join('?' for _ in original) + ')', tuple(original.values()))
        saved = dict(db.execute('SELECT * FROM walmart_listing_attempts WHERE id=?', (attempt['id'],)).fetchone())
        skus = [row['platform_sku'] for row in json.loads(saved['rows_json'])]
        # A newer receipt in another batch must not overwrite this batch's counters.
        saved.update(id='another-attempt', batch_id='another-batch', request_key='another-submit',
                     feed_id='another-feed', created_at='2099-01-01T00:00:00+00:00',
                     results_json=json.dumps({sku: {'status': 'failed'} for sku in skus}))
        db.execute('INSERT INTO walmart_listing_attempts (' + ','.join(saved) + ') VALUES (' +
                   ','.join('?' for _ in saved) + ')', tuple(saved.values()))
    processing = client.get('/api/prelisting/batches', params={'status': 'processing'}).json()
    failed = client.get('/api/prelisting/batches', params={'status': 'review_failed'}).json()
    assert [row['id'] for row in processing['items']] == [batch['id']]
    assert processing['items'][0]['processing_count'] == len(skus)
    assert [row['id'] for row in failed['items']] == ['another-batch']
    assert failed['items'][0]['review_failed_count'] == len(skus)
    assert client.get('/api/prelisting/batches', params={'status': 'review_failed', 'q': batch['id']}).json()['total'] == 0


def test_empty_document_is_not_counted_as_unsubmitted_preview(publishing):
    client, catalog, *_, batch, base, remote = publishing
    with catalog.connect() as db:
        db.execute("UPDATE walmart_listing_documents SET rows_json='[]' WHERE batch_id=?", (batch['id'],))
    page = client.get('/api/prelisting/batches').json()
    assert page['items'][0]['unsubmitted_count'] == 0
    assert client.get('/api/prelisting/batches?status=unsubmitted').json()['total'] == 0

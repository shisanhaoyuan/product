import json

import pytest

from test_prelisting import local


@pytest.fixture
def activity(local):
    client, catalog = local
    stores = client.get('/api/listing-stores').json()

    def upload(attempt, time, outcomes, actor=1, store=0, parent='parent'):
        rows = [dict(listing_id=parent, platform_sku=sku) for sku in outcomes]
        results = {sku: dict(status=value) if isinstance(value, str) else value
                   for sku, value in outcomes.items()}
        with catalog.connect() as db:
            db.execute("INSERT INTO prelisting_batches VALUES(?,?,'','draft','','',NULL,'{}','{}')",
                       (attempt, attempt))
            db.execute('INSERT INTO walmart_listing_attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (attempt, attempt, stores[store]['id'], 'partner', 1, 1, attempt, '', 'complete',
                        '', '{}', json.dumps(rows), json.dumps(results), '', time, time))
            if actor:
                db.execute('INSERT INTO walmart_submit_queue VALUES(?,?,?,0)', (attempt, int(attempt), actor))

    def stats(end=23, actor=0):
        response = client.get('/api/account-activity-stats', params=dict(
            start_date='2026-12-22', end_date=f'2026-12-{end}', actor_id=actor))
        assert response.status_code == 200, response.text
        return response.json()

    return upload, stats


def test_retries_change_status_without_counting_attempts(activity):
    upload, stats = activity
    upload('1', '2026-12-22T01:00:00Z', {'A': 'rejected', 'B': 'published'})
    upload('2', '2026-12-22T02:00:00Z', {'A': 'failed'})
    first = stats()['totals']
    assert (first['uploaded_spu'], first['uploaded_sku'], first['upload_failed_sku']) == (1, 2, 1)
    upload('3', '2026-12-22T03:00:00Z', {'A': 'queued'})
    pending = stats()['totals']
    assert pending['upload_processing_spu'] == pending['upload_processing_sku'] == 1
    assert pending['upload_failed'] == pending['upload_failed_spu'] == 0
    upload('4', '2026-12-22T16:01:00Z', {'A': 'published'})
    actual = stats()
    for scope in (actual['totals'], actual['accounts'][0], stats(end=22)['totals']):
        assert scope['uploaded_sku'] == scope['upload_success_sku'] == 2
        assert scope['uploaded_spu'] == scope['upload_success_spu'] == 1
        assert scope['upload_failed_spu'] == scope['upload_failed_sku'] == 0
    assert [(d['date'], d['upload_success_sku']) for d in actual['daily']] == [
        ('2026-12-22', 1), ('2026-12-23', 1)]


def test_retries_across_operators_and_independent_stores(activity):
    upload, stats = activity
    upload('1', '2026-12-22T01:00:00Z', {'A': 'unpublished', 'B': 'ingested'})
    upload('2', '2026-12-22T02:00:00Z', {'A': 'published'}, actor=2)
    upload('3', '2026-12-22T02:00:00Z', {'A': dict(status='ingested', published_status='SYSTEM_PROBLEM')},
           actor=None, store=1)
    upload('4', '2026-12-24T02:00:00Z', {'C': 'failed'})
    totals = stats()['totals']
    assert (totals['uploaded_spu'], totals['upload_success_spu'], totals['upload_failed_spu']) == (2, 1, 1)
    assert (totals['uploaded_sku'], totals['upload_success_sku'], totals['upload_failed_sku']) == (3, 2, 1)
    assert stats(actor=-1)['totals']['upload_failed_sku'] == 1
    for actor in (1, 2):
        scope = stats(actor=actor)['totals']
        assert scope['uploaded_sku'] == scope['upload_success_sku'] == 1
        assert not scope['upload_failed_sku']

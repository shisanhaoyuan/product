"""Paging and submitter lookup preserve review ownership and summary semantics."""
import json

from test_giga import settings
from test_giga_prelisting import warehouse
from test_walmart_accounts import vault
from test_walmart_publishing import publishing, ready, send
from test_walmart_review import queue


def test_summary_survives_empty_status_and_out_of_range_page(publishing):
    client, catalog, *_, batch, base, remote = publishing
    attempt = send(publishing, ready(publishing))
    with catalog.connect() as db:
        record = db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?', (attempt['id'],)).fetchone()
        rows = json.loads(record[0])
        rows[0].pop('listing_id', None)
        rows[1]['listing_id'] = ''
        db.execute('UPDATE walmart_listing_attempts SET rows_json=? WHERE id=?', (json.dumps(rows), attempt['id']))
    original = queue(client)
    assert original['spu_count'] == 2  # Missing parent IDs fall back to distinct SKUs.
    for filters in ({'status': 'failed'}, {'page': 100}):
        result = queue(client, **filters)
        assert result['items'] == []
        assert result['counts'] == original['counts']
        assert result['spu_count'] == original['spu_count']
        assert result['total'] == (0 if 'status' in filters else 2)


def test_submitter_queue_wins_over_legacy_events_and_earliest_event_wins(publishing):
    client, catalog, *_, batch, base, remote = publishing
    attempt = send(publishing, ready(publishing))
    with catalog.connect() as db:
        db.execute('DELETE FROM walmart_listing_events WHERE batch_id=?', (batch['id'],))
        for event_id, actor, at in [('earliest', 101, '2000'), ('later', 202, '2001')]:
            db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
                       (event_id, batch['id'], actor, 'submit', at, json.dumps({'attempt_id': attempt['id']})))
        db.execute('UPDATE walmart_submit_queue SET actor_id=? WHERE attempt_id=?', (303, attempt['id']))
    assert queue(client, submitter_id=303)['total'] == 2
    assert queue(client, submitter_id=101)['total'] == 0
    with catalog.connect() as db:
        db.execute('UPDATE walmart_submit_queue SET actor_id=NULL WHERE attempt_id=?', (attempt['id'],))
    assert queue(client, submitter_id=101)['total'] == 2
    assert queue(client, submitter_id=202)['total'] == 0


def test_only_visible_page_reads_feed_payload_and_canadian_binding(publishing):
    client, catalog, *_, batch, base, remote = publishing
    attempt = send(publishing, ready(publishing))
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_attempts SET payload_json=? WHERE id=?',
                   ('legacy payload unavailable', attempt['id']))
    # Totals and unselected statuses must not decode every full feed just to count.
    result = queue(client, status='failed')
    assert result['items'] == [] and result['counts']['processing'] == 2
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_attempts SET payload_json=? WHERE id=?',
                   (json.dumps({'MPItemFeedHeader': {'mart': 'WALMART_CA'}}), attempt['id']))
        db.execute("UPDATE walmart_accounts SET marketplace='CA' WHERE store_id=?", (attempt['store_id'],))
    result = queue(client, page_size=1)
    assert result['items'][0]['marketplace'] == 'CA'
    assert result['items'][0]['binding_matches'] is True

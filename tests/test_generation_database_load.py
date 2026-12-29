"""Batch-sized source checks and empty identifier pools must not amplify DB work."""
import json

import pytest

from catalog.listing_prerequisites import pool_assignment
from catalog.database import write_lock
from test_walmart_publishing import publishing
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault


def test_job_checkpoint_does_not_scan_catalog_after_start(publishing):
    from catalog.listing_generation_jobs import checked_context, start_job
    from test_listing_generation import AI
    client, catalog, _, _, batch, _, _ = publishing
    job = start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=AI(), schedule=False)
    with catalog.connect() as db:
        class Tracked:
            def execute(self, query, args=()):
                assert 'current_listings' not in query
                return db.execute(query, args)
            def __getattr__(self, key):
                return getattr(db, key)
        current = dict(db.execute('SELECT * FROM listing_generation_jobs WHERE id=?',(job['id'],)).fetchone())
        stored, _ = checked_context(Tracked(), current)
        assert stored['revision'] == current['revision']


def test_empty_and_unrelated_identifier_pools_skip_history_reads(publishing):
    client, catalog, *_ = publishing
    class Tracked:
        def __init__(self, db):
            self.db, self.queries = db, []
        def execute(self, query, args=()):
            self.queries.append(query)
            return self.db.execute(query, args)
    with catalog.connect() as db:
        write_lock(db)
        tracked = Tracked(db)
        assert pool_assignment(tracked, 'GigaB2B', 'W1', 'NewBrand') is None
        assert not any('walmart_listing_documents' in q for q in tracked.queries)
    from test_listing_preparation import code
    assert client.post('/api/walmart/identifiers', json={'items': [code(brand='Other')]}).status_code == 200
    with catalog.connect() as db:
        write_lock(db)
        tracked = Tracked(db)
        assert pool_assignment(tracked, 'GigaB2B', 'W1', 'NewBrand') is None
        assert not any('walmart_listing_documents' in q for q in tracked.queries)


@pytest.mark.parametrize('kind,reason', [
    ('pool', 'pool_timeout'), ('queue', 'pool_queue_full'),
    ('lock', 'lock_timeout'), ('query', 'query_canceled'),
])
def test_database_diagnostics_distinguish_waits_without_logging_driver_details(kind, reason, caplog):
    from contextlib import contextmanager
    from types import SimpleNamespace
    import psycopg
    from psycopg_pool import PoolTimeout, TooManyRequests
    from catalog.db import Catalog
    from catalog.database import DatabaseBusy
    errors = {'pool': PoolTimeout, 'queue': TooManyRequests,
              'lock': psycopg.errors.LockNotAvailable, 'query': psycopg.errors.QueryCanceled}
    @contextmanager
    def connection():
        raise errors[kind]('private-dsn-and-sql')
        yield
    catalog = Catalog.__new__(Catalog)
    catalog.postgres = True
    catalog.pool = lambda: SimpleNamespace(connection=connection)
    with pytest.raises(DatabaseBusy) as caught:
        with catalog.connect():
            pytest.fail('must not enter a failed connection')
    assert caught.value.reason == reason
    if kind == 'lock':
        assert caught.value.sqlstate == '55P03'
    assert f'reason={reason}' in caplog.text
    assert 'private-dsn-and-sql' not in caplog.text


def test_sku_helpers_retry_queue_full_without_replaying_work():
    import threading
    from contextlib import contextmanager
    from types import SimpleNamespace
    from psycopg_pool import TooManyRequests
    from catalog.db import Catalog
    from catalog.generation_dispatch import sku_database_work
    events = []
    @contextmanager
    def connect(timeout):
        events.append('checkout')
        if len(events) < 3:
            raise TooManyRequests()
        yield 'ok'
    db = Catalog.__new__(Catalog)
    db._sku_slots = threading.BoundedSemaphore(1)
    db.pool = lambda: SimpleNamespace(connection=connect, timeout=30)
    signal = SimpleNamespace(is_set=lambda: False, wait=lambda delay: False)
    with sku_database_work(signal):
        with pytest.raises(TooManyRequests), db._checkout() as connection:
            assert connection == 'ok'
            events.append('body')
            raise TooManyRequests()
    assert events == ['checkout']*3 + ['body']
    assert db._sku_slots.acquire(blocking=False)


def test_generation_retries_pool_admission_without_repeating_transaction():
    from contextlib import contextmanager
    from types import SimpleNamespace
    from catalog.database import DatabaseBusy
    from catalog.listing_generation_jobs import generation_connection
    attempts = []
    waits = []
    @contextmanager
    def connect():
        attempts.append(1)
        if len(attempts) < 3:
            raise DatabaseBusy()
        yield 'connection'
    signal = SimpleNamespace(wait=lambda delay: waits.append(delay) or False)
    with generation_connection(SimpleNamespace(connect=connect), signal) as db:
        assert db == 'connection'
    assert len(attempts) == 3 and waits == [1, 2]
    # A transaction failure must not replay its body or persist stale revisions.
    with pytest.raises(DatabaseBusy):
        with generation_connection(SimpleNamespace(connect=connect), signal):
            raise DatabaseBusy()
    assert len(attempts) == 4


def test_initial_lock_timeout_rolls_back_before_retry_and_does_not_replay_work(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from catalog import listing_generation_jobs as jobs
    from catalog.database import DatabaseBusy
    events = []

    @contextmanager
    def connect():
        events.append('open')
        try:
            yield object()
        except DatabaseBusy:
            events.append('rollback')
            raise

    def lock(db, scope):
        assert scope == 'generation-admission'
        if events.count('open') == 1:
            raise DatabaseBusy(reason='lock_timeout', sqlstate='55P03')

    monkeypatch.setattr(jobs.random, 'uniform', lambda lo, hi: 0.15)
    monkeypatch.setattr(jobs, 'write_lock', lock)
    signal = SimpleNamespace(wait=lambda delay: events.append(delay))
    with pytest.raises(DatabaseBusy):
        with jobs.generation_connection(SimpleNamespace(connect=connect), signal, locked=True):
            events.append('actual write')
            raise DatabaseBusy()
    assert events == ['open', 'rollback', 0.35, 'open', 'actual write', 'rollback']


def test_database_admission_wait_is_cancellable():
    from contextlib import contextmanager
    from types import SimpleNamespace
    from catalog.database import DatabaseBusy
    from catalog.listing_generation_jobs import generation_connection
    from catalog.listing_ai_client import ListingAIError
    @contextmanager
    def connect():
        raise DatabaseBusy()
        yield
    with pytest.raises(ListingAIError, match='已停止'):
        with generation_connection(SimpleNamespace(connect=connect), SimpleNamespace(wait=lambda _: True)):
            pytest.fail('cancelled generation must not continue')


def test_progress_writes_do_not_lock_catalog_or_reload_source_payloads(publishing, monkeypatch):
    from contextlib import contextmanager
    from catalog import listing_generation_jobs as jobs
    from test_listing_generation import AI
    from test_images import picture
    client, catalog, _, _, batch, base, _ = publishing
    monkeypatch.setattr('catalog.listing_vision.fetch_image', lambda _: picture())
    ai = AI()
    job = jobs.start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=ai, schedule=False)
    connect = catalog.connect
    transactions = []
    class Tracked:
        def __init__(self, db, queries):
            self.db, self.queries = db, queries
        def execute(self, query, args=()):
            self.queries.append(' '.join(query.split()))
            return self.db.execute(query, args)
        def __getattr__(self, key):
            return getattr(self.db, key)
    @contextmanager
    def traced():
        with connect() as db:
            queries = []
            transactions.append(queries)
            yield Tracked(db, queries)
    monkeypatch.setattr(catalog, 'connect', traced)
    jobs.run_job(catalog, client.app.state.walmart_publisher, job['id'], ai)
    assert client.get(base + '/generation').json()['job']['state'] == 'complete'
    progress = [queries for queries in transactions if any(
        q.startswith('UPDATE listing_generation_jobs SET ') and 'AND EXISTS' in q for q in queries)]
    assert progress
    for queries in progress:
        if catalog.postgres:
            assert 'report_json' not in queries[0]
            assert len(queries) <= 2 and all(q.startswith('INSERT INTO listing_generation_sku_state') for q in queries[1:])
        else:
            assert len(queries) == 1
    assert all('BEGIN IMMEDIATE' not in queries for queries in progress)
    assert not any('SELECT id,digest FROM current_listings' in q for queries in transactions for q in queries)


def test_backfill_preserves_attempt_codes_when_draft_changes(tmp_path):
    from catalog.db import Catalog
    from catalog.listing_identifier_usage import initialize
    from catalog.database import is_postgres
    catalog = Catalog(tmp_path/'old-db')
    code = '012345678905'
    saved = json.dumps([dict(identification=dict(mode='identifier',value=code), note=chr(0))]*2)
    with catalog.connect() as db:
        # Simulate pre-migration history, including duplicate and escaped null data.
        for kind,table in [('draft','walmart_listing_documents'),('attempt','walmart_listing_attempts')]:
            if is_postgres(db):
                db.execute(f'DROP TRIGGER sync_{kind}_codes ON {table}')
            else:
                for suffix in ('ins','upd','del'):
                    db.execute(f'DROP TRIGGER sync_{kind}_codes_{suffix}')
        db.execute('DELETE FROM migrations WHERE version=29')
        db.execute('DROP TABLE listing_identifier_usage')
        store = db.execute('SELECT id FROM listing_stores LIMIT 1').fetchone()[0]
        db.execute("INSERT INTO prelisting_batches VALUES('batch','key','','draft','','',NULL,'{}','{}')")
        db.execute("INSERT INTO walmart_listing_documents VALUES('batch',1,'',?,'{}','{}','')",(saved,))
        db.execute("""INSERT INTO walmart_listing_attempts VALUES
                   ('attempt','batch',?,'partner',1,1,'request','','failed','','{}',?,'{}','','','')""",(store,saved))
        initialize(db)
        initialize(db)
        assert db.execute('SELECT count(1) FROM listing_identifier_usage').fetchone()[0] == 2
        db.execute("UPDATE walmart_listing_documents SET rows_json='[]' WHERE batch_id='batch'")
        remaining = db.execute('SELECT kind,code_key FROM listing_identifier_usage').fetchall()
        assert [(r[0],r[1]) for r in remaining] == [('attempt',code.zfill(14))]
        db.execute("DELETE FROM walmart_listing_attempts WHERE id='attempt'")
        assert not db.execute('SELECT 1 FROM listing_identifier_usage').fetchone()

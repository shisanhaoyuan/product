"""Run with --postgres-dsn against the disposable schema in conftest.py."""
import json
import multiprocessing
import time
from concurrent.futures import ProcessPoolExecutor

import psycopg
import pytest

from catalog.database import PostgresConnection, write_lock
from catalog.db import Catalog
from catalog.listing_shared_collection import upsert_blockers


def _checkpoint_worker(dsn, index, rounds):
    bid = f'batch-{index}'
    skus = [f'SKU-{i:04}' for i in range(index, index+298)]
    if index % 2:
        skus.reverse()
    rows = [dict(platform_sku=sku, identification=dict(mode='identifier', value=sku[4:].zfill(13)),
                 visible=dict(productName=sku, description='item description ' * 12)) for sku in skus]
    timings = []
    with psycopg.connect(dsn) as conn:
        conn.execute("SET lock_timeout='2s'")
        conn.commit()
        for step in range(rounds):
            rows[step]['visible']['productName'] += ' updated'
            payload = json.dumps(rows)
            blockers = {sku: json.dumps([step]) for sku in skus}
            with conn.transaction():
                db = PostgresConnection(conn)
                write_lock(db, batch_id=bid)
                start = time.monotonic()
                if step == 0:
                    # All processes must be inside different batch locks simultaneously.
                    _barrier.wait(timeout=20)
                    start = time.monotonic()
                upsert_blockers(db, bid, blockers)
                result = db.execute("""UPDATE walmart_listing_documents
                    SET revision=revision+1,rows_json=? WHERE batch_id=? AND revision=? RETURNING rows_json""",
                    (payload,bid,step))
                assert result.fetchone()[0] == payload
            timings.append((time.monotonic()-start)*1000)
    return timings


def _init_worker(barrier):
    global _barrier
    _barrier = barrier


@pytest.fixture
def pg_catalog(request, tmp_path):
    if not request.config.getoption('--postgres-dsn'):
        pytest.skip('requires disposable PostgreSQL')
    return Catalog(tmp_path/'db')


def test_batch_writes_are_independent_of_legacy_global_lock(pg_catalog):
    with pg_catalog.connect() as first, pg_catalog.connect() as second:
        write_lock(first, batch_id='a')
        lock = "SELECT pg_try_advisory_xact_lock(hashtextextended(?,0))"
        assert second.execute(lock, ('jiwu:catalog',)).fetchone()[0]
        assert not second.execute(lock, ('jiwu:listing-batch:a',)).fetchone()[0]
        write_lock(second, batch_id='b')
    with pg_catalog.connect() as first, pg_catalog.connect() as second:
        write_lock(first)
        assert not second.execute("SELECT pg_try_advisory_xact_lock_shared(hashtextextended(?,0))",
                                  ('jiwu:catalog',)).fetchone()[0]


def test_amazon_ingest_and_price_save_only_wait_for_related_batches(pg_catalog, monkeypatch):
    from contextlib import contextmanager
    from catalog import amazon_import, keepa, keepa_patrol
    from catalog.database import DatabaseBusy
    from catalog.listing_submit_queue import submit_lock
    from test_catalog import bundle
    from test_keepa import response
    from test_prelisting import product

    connect = pg_catalog.connect

    @contextmanager
    def bounded():
        with connect() as db:
            db.execute("SET LOCAL lock_timeout='150ms'")
            yield db

    monkeypatch.setattr(pg_catalog, 'connect', bounded)
    monkeypatch.setattr('catalog.amazon_browser.configured', lambda: True)
    item = product()
    data = bundle([item])
    with connect() as busy:
        submit_lock(busy, 'other', 1, 'in-flight')
        assert not amazon_import.run_fallback(pg_catalog)
        assert pg_catalog.ingest(data)['created'] == 1
        with connect() as db:
            lid = db.execute('SELECT id FROM listings').fetchone()[0]
            db.execute("INSERT INTO prelisting_batches VALUES('B','B','','draft','','',NULL,'{}','{}')")
            db.execute("INSERT INTO prelisting_items VALUES('B',?,'','{}')", (lid,))
            db.execute("UPDATE keepa_checks SET lease='job' WHERE asin=?", (item.asin,))
        job = dict(market='US', asin=item.asin, lease='job')
        quote = keepa.parse(response(item.asin), 'US', item.asin)

        def save():
            return keepa_patrol._save(pg_catalog, job, (lid, 'child-0'), quote, False, None)

        with connect() as related:
            submit_lock(related, 'B', 2, 'related')
            for operation in (lambda: pg_catalog.ingest(data), save):
                with pytest.raises(DatabaseBusy) as exc:
                    operation()
                assert exc.value.reason == 'lock_timeout'
        with connect() as same:
            write_lock(same, listing_ids=[lid])
            with pytest.raises(DatabaseBusy):
                pg_catalog.ingest(data)
            assert pg_catalog.ingest(bundle([product(1)]))['created'] == 1
        assert pg_catalog.ingest(data)['unchanged'] == 1
        assert save()['selected_price'] == 34.99
        assert save()['selected_price'] == 34.99
    with connect() as db:
        assert db.execute('SELECT count(*) FROM source_captures').fetchone()[0] == 1


def test_poll_isolated_by_attempt_and_store_sku(pg_catalog):
    from catalog.listing_submit_queue import poll_lock, store_scope, submit_lock
    take = "SELECT pg_try_advisory_xact_lock(hashtextextended(?,0))"
    with pg_catalog.connect() as busy, pg_catalog.connect() as first, pg_catalog.connect() as other:
        submit_lock(busy, 'busy', 1, 'submission')
        first.execute("SET LOCAL lock_timeout='250ms'")
        other.execute("SET LOCAL lock_timeout='250ms'")
        poll_lock(first, 2, 'a', sku='same')
        poll_lock(other, 2, 'b', sku='different', batch_id='other')
        # Binding changes, the same SKU, and replacing the feed lease must wait.
        assert other.execute(take, ('jiwu:catalog',)).fetchone()[0]
        for name in (store_scope(2), 'walmart-inventory:2:same', 'walmart-poll:a'):
            assert not other.execute(take, ('jiwu:'+name,)).fetchone()[0]
        poll_lock(other, 3, 'c', sku='same')
        with pg_catalog.connect() as check:
            assert not check.execute(take, ('jiwu:listing-batch:other',)).fetchone()[0]


def test_overlapping_batches_save_in_parallel(pg_catalog):
    count, rounds = 8, 12
    with pg_catalog.connect() as db:
        for index in range(count):
            bid = f'batch-{index}'
            db.execute("INSERT INTO prelisting_batches VALUES(?,?,'','draft','','',NULL,'{}','{}')",(bid,bid))
            db.execute("INSERT INTO walmart_listing_documents VALUES(?,0,'','[]','{}','{}','')",(bid,))
    ctx = multiprocessing.get_context('spawn')
    with ProcessPoolExecutor(count, mp_context=ctx, initializer=_init_worker,
                             initargs=(ctx.Barrier(count),)) as pool:
        futures = [pool.submit(_checkpoint_worker, pg_catalog.path, i, rounds) for i in range(count)]
        times = sorted(t for future in futures for t in future.result(timeout=60))
    with pg_catalog.connect() as db:
        assert db.execute("SELECT count(1) FROM walmart_listing_documents WHERE revision=?",(rounds,)).fetchone()[0] == count
        assert db.execute("SELECT count(1) FROM listing_identifier_usage").fetchone()[0] == count*298
        assert db.execute("SELECT count(1) FROM listing_preparation_blockers WHERE data_json=?",
                          (json.dumps([rounds-1]),)).fetchone()[0] == count*298
    print(f'{len(times)} saves, lock to commit (excluding barrier): p50={times[len(times)//2]:.2f}ms '
          f'p95={times[int(len(times)*.95)]:.2f}ms max={max(times):.2f}ms')


def test_lock_timeout_retries_only_after_rollback(pg_catalog, monkeypatch, caplog):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from catalog.listing_generation_jobs import generation_connection

    connect = pg_catalog.connect
    events = []

    @contextmanager
    def bounded():
        with connect() as db:
            db.execute("SET LOCAL lock_timeout='100ms'")
            yield db

    with connect() as blocker:
        write_lock(blocker, batch_id='held')
        def release(delay):
            assert 0.2 <= delay <= 0.5
            blocker.raw.rollback()
            events.append('released')

        monkeypatch.setattr(pg_catalog, 'connect', bounded)
        with generation_connection(pg_catalog, SimpleNamespace(wait=release), batch_id='held') as db:
            events.append('write')
            db.execute("INSERT INTO listing_preparation_blockers VALUES ('held','sku','[]')")
    assert events == ['released','write']
    assert 'reason=lock_timeout sqlstate=55P03' in caplog.text
    assert 'scope=batch' in caplog.text and 'acquired=False' in caplog.text
    with connect() as db:
        assert db.execute("SELECT count(1) FROM listing_preparation_blockers").fetchone()[0] == 1


def test_two_batches_cannot_exceed_last_queue_slot(pg_catalog, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import HTTPException
    from catalog.listing_generation_jobs import start_transaction, check_queue_limits
    with pg_catalog.connect() as db:
        for bid in ('A','B'):
            db.execute("INSERT INTO prelisting_batches VALUES(?,?,'','draft','','',NULL,'{}','{}')",(bid,bid))
    monkeypatch.setenv('CATALOG_GENERATION_QUEUE_LIMIT','1')
    barrier = threading.Barrier(2)

    def enqueue(bid):
        try:
            with start_transaction(pg_catalog,bid) as db:
                check_queue_limits(db, None)
                barrier.wait(timeout=5)
                write_lock(db,'generation-admission')
                check_queue_limits(db, None)
                db.execute("""INSERT INTO listing_generation_jobs VALUES
                    (?,?,'queued',1,1,'',1,'',NULL,'{}','',0,0)""",(bid,bid))
            return 201
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(enqueue,['A','B'])) == [201,429]


def test_submit_chunks_parallel_by_store_with_fifo_and_atomic_rollback(pg_catalog, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from types import SimpleNamespace
    from catalog.listing_submit_queue import claim, enqueue, submit_lock
    monkeypatch.setenv('CATALOG_WALMART_FEED_SIZE', '5')
    monkeypatch.setattr('catalog.listing_oss.active', lambda: False)
    monkeypatch.setattr('catalog.listing_oss.enabled', lambda *_: False)
    stores = range(1001, 1009)
    count = len(stores)
    with pg_catalog.connect() as db:
        for sid in stores:
            name = str(sid)
            db.execute("INSERT INTO listing_stores VALUES(?,?,?,'US',1,'')", (sid,name,name))
            db.execute("INSERT INTO prelisting_batches VALUES(?,?,'','draft','','',NULL,'{}','{}')", (name,name))
    barrier = Barrier(count)
    rows = [{'platform_sku': f'SKU{i}'} for i in range(12)]
    skus = [r['platform_sku'] for r in rows]
    report = dict(feed_headers=dict.fromkeys(skus, {'businessUnit':'WALMART_US'}),
                  payloads={sku:{'Orderable':{'sku':sku}} for sku in skus})

    def put(db, sid, key, synchronize=False):
        bid = str(sid)
        db.execute("SET LOCAL lock_timeout='2s'")
        submit_lock(db, bid, sid, key)
        if synchronize:
            barrier.wait(timeout=5)
        return enqueue(db, bid, dict(store_id=sid, partner_id='partner', revision=1),
                       SimpleNamespace(revision=1,request_key=key), 'hash', rows, [], report,
                       SimpleNamespace(state=SimpleNamespace()))

    def worker(sid):
        with pg_catalog.connect() as db:
            return put(db, sid, f'request-{sid}', synchronize=True)

    with ThreadPoolExecutor(count) as pool:
        heads = set(pool.map(worker, stores))
        with pg_catalog.connect() as db:
            # Prevent the first store in the global queue from being claimed.
            first_store = db.execute("""SELECT a.store_id FROM walmart_submit_queue q
                JOIN walmart_listing_attempts a ON a.id=q.attempt_id ORDER BY q.position LIMIT 1""").fetchone()[0]
            submit_lock(db, str(first_store), first_store, 'in-flight')
            with pg_catalog.connect() as contender:
                assert not contender.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(?,0))",
                    ('jiwu:walmart-submit-request:in-flight',)).fetchone()[0]

            def pick(_):
                with pg_catalog.connect() as contender:
                    return claim(contender)

            picked = [entry for entry in pool.map(pick, range(count)) if entry]
            assert all(entry['id'] in heads and entry['store_id'] != first_store for entry in picked)
            assert len({entry['store_id'] for entry in picked}) == len(picked)
        # Racing claimers are allowed to skip leased stores; drain any remaining
        # immediately eligible heads, without allowing a store's second feed.
        with pg_catalog.connect() as db:
            while entry := claim(db):
                picked.append(entry)
            assert {entry['id'] for entry in picked} == heads
            assert db.execute('SELECT count(*) FROM walmart_submit_queue').fetchone()[0] == count*3
            assert db.execute("SELECT count(*) FROM walmart_listing_attempts WHERE state='queued'").fetchone()[0] == count*2

    with pytest.raises(RuntimeError, match='rollback'):
        with pg_catalog.connect() as db:
            put(db, stores[0], 'rollback')
            raise RuntimeError('rollback')
    with pg_catalog.connect() as db:
        assert db.execute('SELECT count(*) FROM walmart_submit_queue').fetchone()[0] == count*3
        assert db.execute('SELECT count(*) FROM walmart_listing_claims').fetchone()[0] == count*len(rows)
        assert db.execute("SELECT count(*) FROM walmart_listing_attempts WHERE request_key LIKE 'rollback%'").fetchone()[0] == 0

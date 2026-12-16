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


def test_batch_and_global_lock_compatibility(pg_catalog):
    with pg_catalog.connect() as first, pg_catalog.connect() as second:
        write_lock(first, batch_id='a')
        lock = "SELECT pg_try_advisory_xact_lock(hashtextextended(?,0))"
        assert not second.execute(lock, ('jiwu:catalog',)).fetchone()[0]
        assert not second.execute(lock, ('jiwu:listing-batch:a',)).fetchone()[0]
        write_lock(second, batch_id='b')
    with pg_catalog.connect() as first, pg_catalog.connect() as second:
        write_lock(first)
        assert not second.execute("SELECT pg_try_advisory_xact_lock_shared(hashtextextended(?,0))",
                                  ('jiwu:catalog',)).fetchone()[0]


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

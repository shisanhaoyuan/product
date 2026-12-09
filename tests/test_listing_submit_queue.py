import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from catalog.database import write_lock
from catalog import listing_submit_queue as queue


from catalog.listing_submit_queue import small_feeds


def test_small_feeds_limits_products_and_keeps_first_submission_variant_groups_together():
    rows = [{'platform_sku': f'sku-{index}'} for index in range(11)]
    rows[0]['platform_sku'] = 'parent'
    rows[1]['platform_sku'] = 'child'
    groups = [{'group_id': 'variant-family', 'submission_mode': 'together',
               'retry_skus': [], 'skus': ['parent', 'child']}]
    headers = {row['platform_sku']: {'locale': 'en'} for row in rows}

    batches = list(small_feeds(rows, groups, headers, 5))

    assert [[row['platform_sku'] for row in batch] for batch in batches] == [
        ['parent', 'child', 'sku-2', 'sku-3', 'sku-4'],
        ['sku-5', 'sku-6', 'sku-7', 'sku-8', 'sku-9'],
        ['sku-10'],
    ]


def test_first_listing_variant_family_larger_than_limit_stays_intact():
    rows = [{'platform_sku': f'sku-{index}'} for index in range(7)]
    groups = [{'group_id': 'large-variant-family', 'submission_mode': 'together',
               'retry_skus': [], 'skus': [row['platform_sku'] for row in rows[:6]]}]
    headers = {row['platform_sku']: {'locale': 'en'} for row in rows}

    batches = list(small_feeds(rows, groups, headers, 5))

    assert [len(batch) for batch in batches] == [6, 1]
    assert [row['platform_sku'] for row in batches[0]] == [f'sku-{index}' for index in range(6)]


def test_feed_header_partitions_keep_original_order_within_each_feed():
    rows = [{'platform_sku': sku} for sku in ['a-us', 'b-ca', 'c-us', 'd-ca']]
    groups = []
    headers = {row['platform_sku']: {'mart': 'US' if row['platform_sku'].endswith('us') else 'CA'}
               for row in rows}

    batches = list(small_feeds(rows, groups, headers, 3))

    assert [[row['platform_sku'] for row in batch] for batch in batches] == [
        ['a-us', 'c-us'], ['b-ca', 'd-ca']]


@pytest.fixture
def queued_catalog(tmp_path):
    """用独立连接模拟多个服务进程争用同一持久化队列。"""
    path = tmp_path / 'queue.db'

    @contextmanager
    def connect():
        db = sqlite3.connect(path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    with connect() as db:
        db.execute('''CREATE TABLE walmart_listing_attempts(
            id TEXT PRIMARY KEY, store_id INTEGER, state TEXT, message TEXT,
            results_json TEXT, updated_at TEXT)''')
        db.execute('''CREATE TABLE walmart_submit_queue(
            attempt_id TEXT PRIMARY KEY, position INTEGER, actor_id INTEGER, blocked_until INTEGER)''')
    return SimpleNamespace(connect=connect)


def add_queued(catalog, aid, store, position, *, state='queued', blocked_until=0):
    """保存具有独立店铺和入队顺序的小批。"""
    with catalog.connect() as db:
        db.execute('INSERT INTO walmart_listing_attempts VALUES(?,?,?,?,?,?)',
                   (aid, store, state, '', '{"sku":{"status":"queued"}}', ''))
        db.execute('INSERT INTO walmart_submit_queue VALUES(?,?,?,?)',
                   (aid, position, 1, blocked_until))


def take(catalog, expected=None):
    """与服务相同，在领取前取得数据库事务锁。"""
    with catalog.connect() as db:
        write_lock(db)
        return queue.claim(db, expected)


@pytest.mark.parametrize("previous_state", ["sending", "rejected", "processing"])
def test_store_cooldown_and_expired_sending_do_not_block_other_stores(queued_catalog, monkeypatch, previous_state):
    monkeypatch.setattr(queue.time, 'time', lambda: 1000)
    add_queued(queued_catalog, 'a-sending', 13, 1, state=previous_state, blocked_until=1100)
    add_queued(queued_catalog, 'a-next', 13, 2)
    add_queued(queued_catalog, 'b-first', 21, 3)
    assert take(queued_catalog)['id'] == 'b-first'
    assert take(queued_catalog) is None
    monkeypatch.setattr(queue.time, 'time', lambda: 1101)
    assert take(queued_catalog)['id'] == 'a-next'
    # 过期 sending 仍不自动重发，避免平台实际已接收时重复上架。
    with queued_catalog.connect() as db:
        assert db.execute("SELECT state FROM walmart_listing_attempts WHERE id='a-sending'").fetchone()[0] == previous_state


def test_immediate_send_obeys_own_store_fifo_without_waiting_for_other_store(queued_catalog, monkeypatch):
    monkeypatch.setattr(queue.time, 'time', lambda: 1000)
    add_queued(queued_catalog, 'a-first', 13, 1)
    add_queued(queued_catalog, 'a-second', 13, 2)
    add_queued(queued_catalog, 'b-first', 21, 3)
    assert take(queued_catalog, 'a-second') is None
    assert take(queued_catalog, 'b-first')['id'] == 'b-first'
    assert take(queued_catalog)['id'] == 'a-first'
    assert take(queued_catalog, 'a-second') is None


def test_concurrent_claims_take_one_batch_per_store(queued_catalog, monkeypatch):
    monkeypatch.setattr(queue.time, 'time', lambda: 1000)
    for store in range(5):
        for index in range(2):
            add_queued(queued_catalog, f'{store}-{index}', store, store * 2 + index)
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: take(queued_catalog), range(8)))
    claimed = [row for row in results if row]
    assert {row['id'] for row in claimed} == {f'{store}-0' for store in range(5)}
    assert len(claimed) == 5


def test_slow_store_does_not_stall_workers_and_shutdown_waits_for_delivery(queued_catalog, monkeypatch):
    monkeypatch.setenv('CATALOG_WALMART_SUBMIT_WORKERS', '2')
    add_queued(queued_catalog, 'slow', 13, 1)
    add_queued(queued_catalog, 'other', 21, 2)
    started, release, other_done = threading.Event(), threading.Event(), threading.Event()

    def deliver(app, entry):
        if entry['store_id'] == 13:
            started.set()
            assert release.wait(5)
        else:
            other_done.set()

    monkeypatch.setattr(queue, 'deliver', deliver)

    async def scenario():
        task = asyncio.create_task(queue.serve(SimpleNamespace(state=SimpleNamespace(catalog=queued_catalog))))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            assert await asyncio.to_thread(other_done.wait, 3)
            task.cancel()
            await asyncio.sleep(0.03)
            assert not task.done()
        finally:
            release.set()
            if not task.cancelling():
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

"""Run real SKU workers and key admission without contacting an AI provider."""
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

import pytest

from catalog.ai_dispatch import AIKeyPool
from catalog.operator_dispatch import OperatorExecutor, OperatorQueue, current_operator


@pytest.mark.parametrize('users,shares', [
    (1,[10]), (2,[5,5]), (3,[3,3,4]), (4,[2,2,3,3]), (5,[2,2,2,2,2]),
])
def test_backlogged_operators_share_ten_slots(users,shares):
    queue=OperatorQueue()
    for operator in range(users):
        for batch in (1,2):
            for row in range(10):
                queue.add(operator,(batch,row))
    for _ in range(10):
        queue.admit(queue.next_ticket())
    assert sorted(queue.active.values())==shares


def test_new_operator_receives_released_workers_and_returns_unused_share():
    executor=OperatorExecutor(10)
    keys=AIKeyPool(tuple(range(5)),parallel=2)
    starts=[threading.Event() for _ in range(25)]
    releases=[threading.Event() for _ in starts]
    active=Counter()
    by_key=Counter()
    lock=threading.Lock()

    def work(index):
        operator=current_operator.get()
        with keys.acquire() as (_,key):
            with lock:
                active[operator]+=1
                by_key[key]+=1
                starts[index].set()
            try:
                assert releases[index].wait(10)
            finally:
                with lock:
                    active[operator]-=1
                    by_key[key]-=1

    futures=[]
    try:
        # First operator fills all workers, then queues a second batch.
        for i in range(20):
            futures.append(executor.submit('A',work,i))
        assert all(event.wait(3) for event in starts[:10])
        assert active=={'A':10} and sorted(by_key.values())==[2]*5
        for i in range(20,25):
            futures.append(executor.submit('B',work,i))
        for i in range(5):
            releases[i].set()
            assert starts[20+i].wait(3)
        assert active=={'A':5,'B':5}
        assert not any(event.is_set() for event in starts[10:20])
        for i in range(5):
            releases[20+i].set()
            assert starts[10+i].wait(3)
        assert active['A']==10 and active['B']==0
    finally:
        for event in releases:
            event.set()
        executor.executor.shutdown(wait=True)
    for future in futures:
        future.result()


def test_ai_admission_favors_new_operator_over_older_requests_from_busy_operator():
    pool=AIKeyPool(['a','b','c','d','e'],parallel=2)
    entered=threading.Event()
    release=threading.Event()
    def request(operator):
        token=current_operator.set(operator)
        try:
            with pool.acquire(timeout=3):
                if operator=='B':
                    entered.set()
                    assert release.wait(3)
                else:
                    assert release.is_set(), 'A took a slot owed to the waiting operator'
        finally:
            current_operator.reset(token)

    token=current_operator.set('A')
    try:
        with ThreadPoolExecutor(2) as threads, ExitStack() as held:
            for _ in range(9):
                held.enter_context(pool.acquire())
            with pool.acquire():
                futures=[]
                for n,operator in enumerate(('A','B'),1):
                    futures.append(threads.submit(request,operator))
                    deadline=time.monotonic()+2
                    while pool.stats()['waiting']!=n and time.monotonic()<deadline:
                        time.sleep(.001)
                    assert pool.stats()['waiting']==n
            try:
                assert entered.wait(2)
            finally:
                release.set()
            for future in futures:
                future.result(3)
    finally:
        current_operator.reset(token)


def test_cancelled_and_failed_skus_release_capacity_for_other_operators():
    executor=OperatorExecutor(1)
    started,release=threading.Event(),threading.Event()
    def failing():
        started.set()
        assert release.wait(3)
        raise ValueError('fixture failure')
    try:
        first=executor.submit('A',failing)
        assert started.wait(2)
        cancelled=executor.submit('B',lambda: pytest.fail('cancelled SKU ran'))
        assert cancelled.cancel()
        next_work=executor.submit('C',current_operator.get)
        release.set()
        with pytest.raises(ValueError,match='fixture failure'):
            first.result(2)
        assert next_work.result(2)=='C'
    finally:
        release.set()
        executor.executor.shutdown(wait=True)
    assert not executor.queue.waiting and not executor.queue.active

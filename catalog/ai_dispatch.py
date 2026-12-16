"""Process-wide, per-key admission for AI requests. Never expose credentials."""
import threading
import time
from collections import Counter
from contextlib import contextmanager

from .operator_dispatch import OperatorQueue, current_operator


class AIChannelsBusy(RuntimeError):
    pass


# One admission lock makes account and key reservations atomic across providers.
# No key slot is occupied while waiting for an account's quota.
OPERATOR_REQUEST_LIMIT = 15
_ADMISSION = threading.Condition()
_OPERATOR_ACTIVE = Counter()


class AIKeyPool:
    def __init__(self, keys, parallel=1, total_parallel=None):
        self.keys = tuple(keys)
        self.parallel = parallel
        self.total_parallel = total_parallel
        self.active = [0] * len(keys)
        self.until = [0.0] * len(keys)
        self.cooldown_reason = [''] * len(keys)
        self.next = 0
        self.operators = OperatorQueue()
        self.condition = _ADMISSION

    @contextmanager
    def acquire(self, excluded=(), timeout=180):
        deadline = time.monotonic() + timeout
        operator = current_operator.get()
        with self.condition:
            ticket = self.operators.add(operator, tuple(excluded))
            admitted = False
            try:
                while True:
                    now = time.monotonic()
                    available = [i for i in range(len(self.keys)) if self.until[i] <= now]
                    if not any(i not in ticket.work for i in available):
                        raise AIChannelsBusy('AI 通道暂时不可用，请稍后重新生成未完成项')
                    free = [i for step in range(len(self.keys))
                            if (i := (self.next + step) % len(self.keys)) in available
                            and self.active[i] < self.parallel]
                    if self.total_parallel is not None and sum(self.active) >= self.total_parallel:
                        free = []
                    if free and self.operators.next_ticket(
                            lambda t: _OPERATOR_ACTIVE[t.operator] < OPERATOR_REQUEST_LIMIT
                            and any(i not in t.work for i in free)) is ticket:
                        index = next(i for i in free if i not in ticket.work)
                        self.operators.admit(ticket)
                        admitted = True
                        self.active[index] += 1
                        _OPERATOR_ACTIVE[operator] += 1
                        self.next = (index + 1) % len(self.keys)
                        break
                    remaining = deadline - now
                    if remaining <= 0:
                        raise AIChannelsBusy('AI 通道繁忙，请稍后重新生成未完成项')
                    self.condition.wait(remaining)
            finally:
                if not admitted:
                    self.operators.waiting.remove(ticket)
                self.condition.notify_all()
        try:
            yield index, self.keys[index]
        finally:
            with self.condition:
                self.operators.release(operator)
                self.active[index] -= 1
                _OPERATOR_ACTIVE[operator] -= 1
                if not _OPERATOR_ACTIVE[operator]:
                    del _OPERATOR_ACTIVE[operator]
                self.condition.notify_all()

    def cooldown(self, index, seconds, reason='provider'):
        with self.condition:
            self.until[index] = max(self.until[index], time.monotonic() + seconds)
            self.cooldown_reason[index] = reason
            self.condition.notify_all()

    def stats(self):
        with self.condition:
            now = time.monotonic()
            active = sum(self.active)
            capacity = self.total_parallel if self.total_parallel is not None else len(self.keys) * self.parallel
            free = sum(max(0, self.parallel - count) for count, deadline
                       in zip(self.active, self.until) if deadline <= now)
            return dict(keys=len(self.keys), active=active, per_key_parallel=self.parallel,
                        waiting=len(self.operators.waiting), total_parallel=self.total_parallel,
                        cooling=sum(deadline > now for deadline in self.until),
                        available=min(free, max(0, capacity - active)),
                        per_key=[dict(number=i+1, active=count, capacity=self.parallel, cooling=deadline > now,
                                      cooldown_reason=self.cooldown_reason[i] if deadline > now else '')
                                 for i, (count, deadline) in enumerate(zip(self.active, self.until))])


_lock = threading.Lock()
_pools = {}


def key_pool(base_url, keys, parallel, total_parallel=None):
    # Private in-memory identity only; neither keys nor hashes appear in API/logs.
    identity = (base_url, tuple(keys), parallel, total_parallel)
    with _lock:
        if identity not in _pools:
            _pools[identity] = AIKeyPool(keys, parallel, total_parallel)
        return _pools[identity]

"""Process-wide, per-key admission for AI requests. Never expose credentials."""
import math
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass

from .operator_dispatch import OperatorQueue, current_operator


class AIChannelsBusy(RuntimeError):
    pass


class AIQueueTimeout(AIChannelsBusy):
    pass


TIMEOUT_THRESHOLD = 3
TIMEOUT_DELAYS = (30, 60, 120, 300)


@dataclass(frozen=True)
class KeyAttempt:
    index: int
    epoch: int
    probe: bool


@dataclass
class KeyHealth:
    epoch: int = 0
    streak: int = 0
    until: float = 0
    reason: str = ''
    probing: bool = False

    def slots(self, now, free):
        if self.until > now or self.probing:
            return 0
        return min(1, free) if self.reason == 'timeout' else free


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
        self.health = [KeyHealth() for _ in keys]
        self.next = 0
        self.operators = OperatorQueue()
        self.condition = _ADMISSION

    @contextmanager
    def acquire(self, excluded=(), timeout=180):
        with self.acquire_attempt(excluded, timeout) as attempt:
            yield attempt.index, self.keys[attempt.index]

    @contextmanager
    def acquire_attempt(self, excluded=(), timeout=180):
        deadline = time.monotonic() + timeout
        operator = current_operator.get()
        with self.condition:
            ticket = self.operators.add(operator, tuple(excluded))
            admitted = False
            try:
                while True:
                    now = time.monotonic()
                    available = [i for i, h in enumerate(self.health) if h.until <= now]
                    if not any(i not in ticket.work for i in available):
                        raise AIChannelsBusy('AI 通道暂时不可用，请稍后重新生成未完成项')
                    free = [i for step in range(len(self.keys))
                            if (i := (self.next + step) % len(self.keys)) in available
                            and self.health[i].slots(now, self.parallel - self.active[i]) > 0]
                    if self.total_parallel is not None and sum(self.active) >= self.total_parallel:
                        free = []
                    if free and self.operators.next_ticket(
                            lambda t: _OPERATOR_ACTIVE[t.operator] < OPERATOR_REQUEST_LIMIT
                            and any(i not in t.work for i in free)) is ticket:
                        index = next(i for i in free if i not in ticket.work)
                        self.operators.admit(ticket)
                        admitted = True
                        health = self.health[index]
                        attempt = KeyAttempt(index, health.epoch, health.reason == 'timeout')
                        health.probing = attempt.probe
                        self.active[index] += 1
                        _OPERATOR_ACTIVE[operator] += 1
                        self.next = (index + 1) % len(self.keys)
                        break
                    remaining = deadline - now
                    if remaining <= 0:
                        raise AIQueueTimeout('AI 通道繁忙，请稍后重新生成未完成项')
                    wake = min((h.until for h in self.health if h.until > now), default=deadline)
                    self.condition.wait(min(remaining, wake - now))
            finally:
                if not admitted:
                    self.operators.waiting.remove(ticket)
                self.condition.notify_all()
        try:
            yield attempt
        finally:
            with self.condition:
                if attempt.probe and health.epoch == attempt.epoch:
                    health.probing = False
                self.operators.release(operator)
                self.active[index] -= 1
                _OPERATOR_ACTIVE[operator] -= 1
                if not _OPERATOR_ACTIVE[operator]:
                    del _OPERATOR_ACTIVE[operator]
                self.condition.notify_all()

    def cooldown(self, index, seconds, reason='provider'):
        with self.condition:
            health = self.health[index]
            health.streak = 0
            self._cool(health, seconds, reason)

    def _cool(self, health, seconds, reason):
        # Outcomes from requests already in flight cannot renew or clear this timeout.
        health.epoch += 1
        health.probing = False
        health.until = max(health.until, time.monotonic() + seconds)
        health.reason = reason
        self.condition.notify_all()

    def record_timeout(self, attempt):
        with self.condition:
            health = self.health[attempt.index]
            if health.epoch != attempt.epoch:
                return 'stale', health.streak, 0
            health.streak += 1
            if health.streak < TIMEOUT_THRESHOLD:
                return 'observe', health.streak, 0
            seconds = TIMEOUT_DELAYS[min(health.streak - TIMEOUT_THRESHOLD, len(TIMEOUT_DELAYS) - 1)]
            self._cool(health, seconds, 'timeout')
            return 'cooldown', health.streak, seconds

    def record_result(self, attempt, *, success):
        with self.condition:
            health = self.health[attempt.index]
            if health.epoch != attempt.epoch:
                return False
            # A malformed response must not reopen all slots after a timeout.
            if not attempt.probe or success:
                health.streak = 0
                health.reason = ''
            return attempt.probe and success

    def stats(self):
        with self.condition:
            now = time.monotonic()
            active = sum(self.active)
            capacity = self.total_parallel if self.total_parallel is not None else len(self.keys) * self.parallel
            free = sum(h.slots(now, self.parallel - count) for h, count in zip(self.health, self.active))
            return dict(keys=len(self.keys), active=active, per_key_parallel=self.parallel,
                        waiting=len(self.operators.waiting), total_parallel=self.total_parallel,
                        cooling=sum(h.until > now for h in self.health),
                        available=min(free, max(0, capacity - active)),
                        per_key=[dict(number=i+1, active=count, capacity=self.parallel, cooling=h.until > now,
                                      cooldown_reason=h.reason if h.until > now else '',
                                      cooldown_seconds=max(0, math.ceil(h.until - now)),
                                      timeout_streak=h.streak,
                                      recovery=('probing' if h.probing else 'pending')
                                      if h.reason == 'timeout' and h.until <= now else '')
                                 for i, (count, h) in enumerate(zip(self.active, self.health))])


_lock = threading.Lock()
_pools = {}


def key_pool(base_url, keys, parallel, total_parallel=None):
    # Private in-memory identity only; neither keys nor hashes appear in API/logs.
    identity = (base_url, tuple(keys), parallel, total_parallel)
    with _lock:
        if identity not in _pools:
            _pools[identity] = AIKeyPool(keys, parallel, total_parallel)
        return _pools[identity]

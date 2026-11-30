"""Work-conserving admission by operator, shared by SKU workers and AI requests."""
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock


current_operator = ContextVar('listing_generation_operator', default=None)


@dataclass(eq=False)
class Ticket:
    operator: object
    work: object


class OperatorQueue:
    """The caller holds its lock across selection and admission."""
    def __init__(self):
        self.waiting = deque()
        self.active = Counter()

    def add(self, operator, work):
        ticket = Ticket(operator, work)
        self.waiting.append(ticket)
        return ticket

    def next_ticket(self, eligible=None):
        candidates = self.waiting if eligible is None else (
            ticket for ticket in self.waiting if eligible(ticket))
        return min(candidates, key=lambda t: self.active[t.operator], default=None)

    def admit(self, ticket):
        self.waiting.remove(ticket)
        # Rotate equal-share ties between operators, retaining FIFO within each.
        others = [t for t in self.waiting if t.operator != ticket.operator]
        others.extend(t for t in self.waiting if t.operator == ticket.operator)
        self.waiting = deque(others)
        self.active[ticket.operator] += 1

    def release(self, operator):
        self.active[operator] -= 1
        if not self.active[operator]:
            del self.active[operator]


class OperatorExecutor:
    """Choose the next SKU when a worker is free, including newly arrived operators."""
    def __init__(self, max_workers):
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='listing-sku')
        self.queue = OperatorQueue()
        self.lock = Lock()

    def submit(self, operator, fn, *args):
        result = Future()
        with self.lock:
            ticket = self.queue.add(operator, (result, fn, args))
            try:
                self.executor.submit(self._run_next)
            except RuntimeError:
                self.queue.waiting.remove(ticket)
                raise
        return result

    def _run_next(self):
        with self.lock:
            ticket = self.queue.next_ticket()
            result, fn, args = ticket.work
            if not result.set_running_or_notify_cancel():
                self.queue.waiting.remove(ticket)
                return
            self.queue.admit(ticket)
        token = current_operator.set(ticket.operator)
        try:
            result.set_result(fn(*args))
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            current_operator.reset(token)
            with self.lock:
                self.queue.release(ticket.operator)

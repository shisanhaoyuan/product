"""Independent, bounded generation workers for each selected AI provider."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

from .concurrency import BoundedExecutor, setting
from .operator_dispatch import OperatorExecutor


# This tag follows only the worker, not requests from other operators or the
# coordinator. SQL helpers inside source/image preparation use the same gate.
sku_database_stop = ContextVar('sku_database_stop', default=None)


@contextmanager
def sku_database_work(stopped):
    token = sku_database_stop.set(stopped)
    try:
        yield
    finally:
        sku_database_stop.reset(token)


def channel_of(ai):
    return getattr(getattr(ai, 'settings', None), 'channel', '') or 'legacy'


def row_capacity(settings):
    keys = len(getattr(settings, 'keys', ()))
    slots = getattr(settings, 'total_parallel', None) or (
        keys * getattr(settings, 'key_parallel', 10) if keys else 10)
    # Overlap source/image work and persistence with AI requests. The key pool
    # still enforces the real request limit; lookahead cannot multiply it.
    return min(320, slots * 2)


class GenerationExecutor:
    def __init__(self):
        self.lock = Lock()
        self.providers = {}

    def submit(self, fn, catalog, publisher, jid, ai):
        channel = channel_of(ai)
        with self.lock:
            if channel not in self.providers:
                self.providers[channel] = BoundedExecutor(
                    max_workers=setting('CATALOG_GENERATION_WORKERS', 20, maximum=50),
                    max_pending=0, thread_name_prefix='listing-preparation-'+channel)
            pool = self.providers[channel]
        return pool.submit(fn, catalog, publisher, jid, ai)

    def stats(self):
        with self.lock:
            providers = {channel: pool.stats() for channel, pool in self.providers.items()}
        return dict(providers=providers, **{
            field: sum(pool[field] for pool in providers.values())
            for field in ('capacity', 'outstanding', 'workers')})

    def shutdown(self):
        with self.lock:
            pools = list(self.providers.values())
        for pool in pools:
            pool.shutdown(wait=True)


_lock = Lock()
_sku_pools = {}


def sku_pool(ai):
    # Configuration changes require a service restart, as with API credentials.
    identity = (channel_of(ai), row_capacity(ai.settings))
    with _lock:
        if identity not in _sku_pools:
            _sku_pools[identity] = OperatorExecutor(max_workers=identity[1])
        return _sku_pools[identity]

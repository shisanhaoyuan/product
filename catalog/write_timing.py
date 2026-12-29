"""Request-local timing for write APIs. Never record raw URLs, bodies or SQL."""
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass

from starlette.datastructures import MutableHeaders


logger = logging.getLogger('uvicorn.error')
current = ContextVar('write_timing', default=None)


@dataclass
class Timing:
    queue: float = 0
    pool: float = 0
    advisory: float = 0
    sql: float = 0
    release: float = 0
    invalidate: float = 0
    calls: int = 0

    def metrics(self, elapsed):
        return dict(app=elapsed, queue=self.queue, pool=self.pool, advisory=self.advisory,
                    sql=self.sql, release=self.release, invalidate=self.invalidate)

    def report(self, method, route, status, elapsed, size):
        fields = ' '.join(f'{key}={value*1000:.2f}' for key, value in self.metrics(elapsed).items())
        logger.info('WriteTiming %s %s status=%s %s calls=%d bytes=%d',
                    method, route, status, fields, self.calls, size)


class WriteTimingMiddleware:
    """Time through response headers, including admission, auth and worker dispatch."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope['type'] != 'http' or scope['method'] not in ('POST', 'PUT', 'PATCH', 'DELETE')
                or not scope['path'].startswith('/api/')):
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        timing = Timing()
        token = current.set(timing)
        reported = False

        def report(status, size):
            nonlocal reported
            reported = True
            elapsed = time.perf_counter() - started
            route = getattr(scope.get('route'), 'path', 'unmatched')
            timing.report(scope['method'], route, status, elapsed, size)
            return elapsed

        async def timed_send(message):
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                size = headers.get('content-length', '')
                elapsed = report(message['status'], int(size) if size.isdecimal() and len(size) < 16 else -1)
                metrics = ', '.join(f'{key};dur={value*1000:.2f}'
                                    for key, value in timing.metrics(elapsed).items())
                headers.append('Server-Timing', metrics)
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        except Exception:
            if not reported:
                report(500, -1)
            raise
        finally:
            current.reset(token)

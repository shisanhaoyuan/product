# 分别限制正在执行和等待的工作量。
# 过载时返回繁忙结果，由调用方决定后续操作，避免重复执行平台写入。
"""Bounded request lanes and executors; overload never retries platform writes."""
import asyncio
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from starlette.responses import JSONResponse
from .write_timing import current


# 读取并限制并发环境配置，使异常值不会产生无界的执行器。
def setting(name, default, minimum=1, maximum=10000):
    value = int(os.environ.get(name, default))
    if not minimum <= value <= maximum:
        raise ValueError(f'{name} 必须在 {minimum}–{maximum} 之间')
    return value


class WorkQueueFull(RuntimeError):
    pass


# 将阻塞工作送入后台执行，取消时仍顾及实际使用资源的线程。
async def background_call(fn, *args):
    """Finish the current DB-using worker before shutdown closes its pool."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            pass  # Preserve cancellation; the durable job owns failure reporting.
        raise


class BoundedExecutor(ThreadPoolExecutor):
    # 建立限制等待数和工作线程数的执行器。
    def __init__(self, max_workers, max_pending, **kwargs):
        super().__init__(max_workers=max_workers, **kwargs)
        self.capacity = max_workers + max_pending
        self.slots = threading.BoundedSemaphore(self.capacity)
        self.lock = threading.Lock()
        self.outstanding = 0

    # 先预留容量再提交任务，队列已满时立即报告繁忙。
    def submit(self, fn, /, *args, **kwargs):
        if not self.slots.acquire(blocking=False):
            raise WorkQueueFull('后台任务队列已满')
        with self.lock:
            self.outstanding += 1
        try:
            future = super().submit(fn, *args, **kwargs)
        except BaseException:
            self._release()
            raise
        # 无论 Future 成功、失败或取消，都归还已预留槽位。
        future.add_done_callback(lambda _: self._release())
        return future

    # 任务结束或取消时归还容量，使等待中的工作可继续。
    def _release(self):
        with self.lock:
            self.outstanding -= 1
        self.slots.release()

    # 以计数摘要报告线程池负载和可用容量。
    def stats(self):
        with self.lock:
            return dict(capacity=self.capacity, outstanding=self.outstanding,
                        workers=self._max_workers)


class AdmissionBusy(Exception):
    pass


# 根据方法和路径为请求选取工作、图片或普通通道。
def request_lane(scope):
    path, method = scope['path'], scope['method']
    # 五名运营并行抓网页时，短小的采集会话续期、领取和释放仍可进入服务端。
    if method == 'POST' and re.fullmatch(r'/api/prelisting/batches/[^/]+/walmart/generation/[^/]+/source-session/(claim|renew|release)', path):
        return 'source_session'
    if method == 'POST' and re.fullmatch(r'/api/integrations/amazon-collector/jobs/[^/]+/(claim|heartbeat|progress|pause|cancel)', path):
        return 'source_session'
    if '/images/' in path or path.startswith('/api/listing-media/'):
        return 'images'
    if (method not in ('GET', 'HEAD', 'OPTIONS') or path.startswith('/api/store-items')
            or path in ('/api/export.csv', '/api/export.json')):
        return 'work'
    return 'read'


class RequestGate:
    # 配置全局、分通道及等待队列上限。
    def __init__(self, active=48, waiting=64, work=8, images=8, timeout=2):
        self.limit, self.wait_limit, self.timeout = active, waiting, timeout
        self.limits = {'work': work, 'images': images, 'source_session': min(5, active)}
        self.active = Counter()
        self.waiting = self.rejected = self.peak = 0
        self.condition = asyncio.Condition()

    # 检查指定通道是否同时满足全局及局部可用条件。
    def available(self, lane):
        return (self.active.total() < self.limit
                and self.active[lane] < self.limits.get(lane, self.limit))

    # 在限定时间内领取请求容量，退出后释放并唤醒等待方。
    @asynccontextmanager
    async def enter(self, lane):
        async with self.condition:
            if not self.available(lane):
                if self.waiting >= self.wait_limit:
                    self.rejected += 1
                    raise AdmissionBusy()
                self.waiting += 1
                try:
                    # 被唤醒后重新检查当前通道及全局准入条件。
                    await asyncio.wait_for(self.condition.wait_for(lambda: self.available(lane)),
                                           timeout=self.timeout)
                except TimeoutError:
                    self.rejected += 1
                    raise AdmissionBusy() from None
                finally:
                    self.waiting -= 1
            self.active[lane] += 1
            self.peak = max(self.peak, self.active.total())
        try:
            yield
        finally:
            async with self.condition:
                self.active[lane] -= 1
                self.condition.notify_all()

    # 返回各通道当前占用及等待数，供运行状态页面读取。
    def stats(self):
        return dict(active=dict(self.active), waiting=self.waiting, rejected=self.rejected,
                    peak=self.peak, limit=self.limit, waiting_limit=self.wait_limit,
                    lane_limits=self.limits)


# 构造统一的繁忙响应，让客户端知道当前请求未获准执行。
def busy_response(reason='admission', *, not_started=False):
    detail = ('数据库当前繁忙，连接或查询等待超时，请稍后核对处理结果'
              if reason == 'database' else '系统当前请求较多，请稍后重试；上架或改价操作请先核对处理记录，避免重复提交')
    headers = {'Retry-After': '3', 'Cache-Control': 'no-store'}
    if not_started:
        headers['X-Request-Not-Started'] = '1'
    return JSONResponse({'detail': detail, 'code': f'{reason}_busy'}, status_code=503, headers=headers)


class AdmissionMiddleware:
    # 保存 ASGI 应用及共享请求容量控制器。
    def __init__(self, app, gate):
        self.app, self.gate = app, gate

    # 仅对需要控制的请求执行准入，再交给下游 ASGI 应用。
    async def __call__(self, scope, receive, send):
        if (scope['type'] != 'http' or not scope['path'].startswith('/api/')
                or scope['path'] == '/api/health'):
            return await self.app(scope, receive, send)
        # Only admission failures are converted. Never hide an application error
        # after a response has started, or replay a request that may have written.
        async with self._admit(scope, receive, send) as accepted:
            if accepted:
                await self.app(scope, receive, send)

    # 取得通道名额后调用下游，过载时直接返回繁忙响应。
    @asynccontextmanager
    async def _admit(self, scope, receive, send):
        context = self.gate.enter(request_lane(scope))
        timing = current.get()
        started = time.perf_counter()
        try:
            await context.__aenter__()
        except AdmissionBusy:
            if timing:
                timing.queue = time.perf_counter() - started
            await busy_response(not_started=True)(scope, receive, send)
            yield False
        else:
            try:
                if timing:
                    timing.queue = time.perf_counter() - started
                yield True
            finally:
                await context.__aexit__(None, None, None)

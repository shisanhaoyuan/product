import { afterEach, expect, it, vi } from 'vitest';
import { ApiError, request } from '../api/client';
import { retryCollectorRequest } from './collectorRetry';

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it('retains the server guarantee and retry delay', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: 'busy' }), {
    status: 503, headers: { 'X-Request-Not-Started': '1', 'Retry-After': '4' },
  })));
  await expect(request('/api/test')).rejects.toMatchObject({ status: 503, notStarted: true, retryAfter: 4 });
});

it('waits and retries rejected collection requests without restarting collection', async () => {
  vi.useFakeTimers();
  const send = vi.fn().mockRejectedValueOnce(new ApiError('busy', 503, true)).mockResolvedValue({ done: true });
  const notice = vi.fn();
  const pending = retryCollectorRequest(send, { notice });
  await vi.advanceTimersByTimeAsync(2999);
  expect(send).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1);
  expect(await pending).toEqual({ done: true });
  expect(send).toHaveBeenCalledTimes(2);
  expect(notice).toHaveBeenCalledWith(expect.stringContaining('自动重试'));
});

it.each([503, 504, 409, 403])('does not replay ambiguous or permanent HTTP %s failures', async (status) => {
  const send = vi.fn().mockRejectedValue(new ApiError('uncertain', status));
  await expect(retryCollectorRequest(send)).rejects.toThrow('uncertain');
  expect(send).toHaveBeenCalledTimes(1);
});

it('cancels waiting promptly without sending again', async () => {
  vi.useFakeTimers();
  const controller = new AbortController();
  const send = vi.fn().mockRejectedValue(new ApiError('busy', 503, true));
  const pending = expect(retryCollectorRequest(send, { signal: controller.signal })).rejects.toThrow('采集已暂停');
  await vi.advanceTimersByTimeAsync(1);
  controller.abort();
  await pending;
  await vi.advanceTimersByTimeAsync(10000);
  expect(send).toHaveBeenCalledTimes(1);
});

it('stops after five retries when overload persists', async () => {
  vi.useFakeTimers();
  const send = vi.fn().mockRejectedValue(new ApiError('busy', 503, true));
  const pending = expect(retryCollectorRequest(send)).rejects.toThrow('busy');
  await vi.runAllTimersAsync();
  await pending;
  expect(send).toHaveBeenCalledTimes(6);
});

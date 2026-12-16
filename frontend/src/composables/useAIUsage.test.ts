import { afterEach, expect, it, vi } from 'vitest';
import { publishingApi } from '../api/publishing';
import { subscribeAIUsage } from './useAIUsage';

afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); });

it('shares polling, aborts on last close, and ignores an old request after reopening', async () => {
  vi.useFakeTimers();
  const send = vi.spyOn(publishingApi, 'aiModels').mockImplementation(() => new Promise(() => {}));
  const first = subscribeAIUsage();
  const second = subscribeAIUsage();
  expect(send).toHaveBeenCalledTimes(1);
  const signal = send.mock.calls[0]![0]!;
  first();
  expect(signal.aborted).toBe(false);
  second();
  expect(signal.aborted).toBe(true);
  await vi.advanceTimersByTimeAsync(20000);
  expect(send).toHaveBeenCalledTimes(1);
  send.mockResolvedValue({ ai: { configured: true, model: '', host: '' }, channels: [] });
  const reopened = subscribeAIUsage();
  await vi.advanceTimersByTimeAsync(0);
  expect(send).toHaveBeenCalledTimes(2);
  await vi.advanceTimersByTimeAsync(5000);
  expect(send).toHaveBeenCalledTimes(3);
  reopened();
  reopened(); // Cleanup is idempotent.
  await vi.advanceTimersByTimeAsync(20000);
  expect(send).toHaveBeenCalledTimes(3);
});

it('retries a failed read without overlapping requests', async () => {
  vi.useFakeTimers();
  const send = vi.spyOn(publishingApi, 'aiModels').mockRejectedValue(new Error('offline'));
  const close = subscribeAIUsage();
  await vi.advanceTimersByTimeAsync(5000);
  expect(send).toHaveBeenCalledTimes(2);
  close();
  await vi.advanceTimersByTimeAsync(10000);
  expect(send).toHaveBeenCalledTimes(2);
});

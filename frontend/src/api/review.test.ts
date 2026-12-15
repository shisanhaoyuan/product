import { afterEach, beforeEach, expect, it, vi } from 'vitest';
const mocks = vi.hoisted(() => ({ request: vi.fn(), auth: { enabled: true, user: { id: 1 }, csrf: 'session-a' } }));
vi.mock('./client', () => ({ request: mocks.request }));
vi.mock('../composables/useAuth', () => ({ useAuth: () => ({ auth: mocks.auth }) }));
import { reviewApi, type ReviewPage } from './review';

const sample = (): ReviewPage => ({ items: [], total: 2, page: 1, page_size: 20, spu_count: 1, counts: { queued: 2 }, stores: [] });
beforeEach(() => {
  reviewApi.invalidate();
  mocks.auth.user.id = 1;
  mocks.auth.csrf = 'session-a';
  mocks.request.mockReset().mockImplementation(async () => sample());
  vi.useFakeTimers();
});
afterEach(() => { reviewApi.invalidate(); vi.useRealTimers(); });

it('reuses matching pages for one minute and isolates returned objects', async () => {
  const query = new URLSearchParams({ page: '1', status: 'queued' });
  const first = await reviewApi.list(query);
  first.counts.queued = 100;
  vi.advanceTimersByTime(15_000);
  expect((await reviewApi.list(query)).counts.queued).toBe(2);
  expect(mocks.request).toHaveBeenCalledTimes(1);
  vi.advanceTimersByTime(45_000);
  await reviewApi.list(query);
  expect(mocks.request).toHaveBeenCalledTimes(2);
});

it('separates filters, logged-in accounts and login sessions', async () => {
  const query = new URLSearchParams({ page: '1' });
  await reviewApi.list(query);
  await reviewApi.list(new URLSearchParams({ page: '2' }));
  mocks.auth.user.id = 2;
  await reviewApi.list(query);
  mocks.auth.csrf = 'session-b';
  await reviewApi.list(query);
  expect(mocks.request).toHaveBeenCalledTimes(4);
});

it('bypasses cache on explicit refresh and invalidates other pages after changes', async () => {
  const query = new URLSearchParams({ page: '1' });
  await reviewApi.list(query);
  await reviewApi.list(query, undefined, true);
  reviewApi.invalidate();
  await reviewApi.list(query);
  expect(mocks.request).toHaveBeenCalledTimes(3);
});

it('does not cache failures or cancelled requests', async () => {
  const query = new URLSearchParams();
  mocks.request.mockRejectedValueOnce(new Error('offline'));
  await expect(reviewApi.list(query)).rejects.toThrow('offline');
  const controller = new AbortController();
  mocks.request.mockImplementationOnce(async () => { controller.abort(); return sample(); });
  await reviewApi.list(query, controller.signal);
  await reviewApi.list(query);
  expect(mocks.request).toHaveBeenCalledTimes(3);
});

it('prevents an old in-flight read from repopulating invalidated pages', async () => {
  const query = new URLSearchParams();
  let complete!: (value: ReviewPage) => void;
  mocks.request.mockImplementationOnce(() => new Promise<ReviewPage>(resolve => { complete = resolve; }));
  const pending = reviewApi.list(query);
  reviewApi.invalidate();
  complete(sample());
  await pending;
  await reviewApi.list(query);
  expect(mocks.request).toHaveBeenCalledTimes(2);
});

it('evicts old pages by total payload size and skips oversized individual pages', async () => {
  const large = () => ({ ...sample(), items: [{ message: 'x'.repeat(700_000) }] }) as unknown as ReviewPage;
  mocks.request.mockImplementation(async () => large());
  for (let page = 1; page <= 8; page++) await reviewApi.list(new URLSearchParams({ page: String(page) }));
  await reviewApi.list(new URLSearchParams({ page: '8' }));
  expect(mocks.request).toHaveBeenCalledTimes(8);
  await reviewApi.list(new URLSearchParams({ page: '1' }));
  expect(mocks.request).toHaveBeenCalledTimes(9);
  mocks.request.mockImplementation(async () => ({ ...sample(), items: [{ message: 'x'.repeat(1_100_000) }] }));
  const huge = new URLSearchParams({ q: 'huge' });
  await reviewApi.list(huge);
  await reviewApi.list(huge);
  expect(mocks.request).toHaveBeenCalledTimes(11);
});

it('expires idle cache entries without waiting for another page request', async () => {
  await reviewApi.list(new URLSearchParams());
  expect(vi.getTimerCount()).toBe(1);
  vi.advanceTimersByTime(60_000);
  expect(vi.getTimerCount()).toBe(0);
  await reviewApi.list(new URLSearchParams());
  expect(mocks.request).toHaveBeenCalledTimes(2);
});

it('keeps recently read pages while limiting cache entry count', async () => {
  const params = (page: number) => new URLSearchParams({ page: String(page) });
  for (let i = 1; i <= 12; i++) await reviewApi.list(params(i));
  await reviewApi.list(params(1));
  await reviewApi.list(params(13));
  await reviewApi.list(params(1));
  expect(mocks.request).toHaveBeenCalledTimes(13);
  await reviewApi.list(params(2));
  expect(mocks.request).toHaveBeenCalledTimes(14);
});

import { afterEach, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { useStockPatrol } from './useStockPatrol';
import { StockItemError, StockHelperError } from '../utils/browserCapture';

const { send, read, open } = vi.hoisted(() => ({ send: vi.fn(), read: vi.fn(), open: vi.fn() }));
vi.mock('../api/client', () => ({
  request: send,
  ApiError: class extends Error {
    constructor(
      message: string,
      readonly status: number,
    ) {
      super(message);
    }
  },
}));
vi.mock('./useAuth', () => ({ useAuth: () => ({ auth: { user: { id: 1 } } }) }));
vi.mock('../utils/browserCapture', async (original) => ({
  ...(await original<typeof import('../utils/browserCapture')>()),
  openStockWindow: open,
  captureInBrowser: read,
}));

afterEach(() => {
  useStockPatrol().US.stop();
  useStockPatrol().CA.stop();
  vi.useRealTimers();
  vi.resetAllMocks();
});

function start(slots: number, reject?: (path: string, options: RequestInit) => void) {
  vi.useFakeTimers();
  open.mockResolvedValue(4);
  const claims: URLSearchParams[] = [];
  const receipts: Record<string, unknown>[] = [];
  send.mockImplementation(async (path: string, options: RequestInit) => {
    reject?.(path, options);
    if (path.includes('/claim?')) {
      const params = new URLSearchParams(path.split('?')[1]);
      claims.push(params);
      const review = params.get('review_first') === 'true';
      return Array.from({ length: Number(params.get('count')) }, (_, i) => ({
        asin: 'B' + String(claims.length * 10 + i).padStart(9, '0'),
        lease: 'lease-' + claims.length + '-' + i,
        review: review && i === 0,
      }));
    }
    if (path.endsWith('/result')) receipts.push(JSON.parse(String(options.body)));
    return {};
  });
  const patrol = useStockPatrol().US;
  patrol.parallel = slots;
  patrol.start();
  return { claims, receipts, patrol };
}

it('interleaves review and normal work with a single tab, including after item failures', async () => {
  read.mockRejectedValue(new StockItemError('读取异常', { failure: 'reader' }));
  const { claims, receipts, patrol } = start(1);
  await vi.advanceTimersByTimeAsync(4100);
  expect(claims.map((p) => p.get('review_first'))).toEqual([
    'false',
    'false',
    'false',
    'true',
    'false',
  ]);
  expect(receipts[3]).toEqual({ asin: 'B000000040', lease: 'lease-4-0', failure: 'reader' });
  expect(patrol.active).toBe(true);
});

it('keeps serving normal work during a slow review and refills its slot on completion', async () => {
  let release!: () => void;
  const page = {
    availability: 'In Stock',
    postal: '10001',
    source_url: 'https://www.amazon.com/dp/B000000010',
  };
  read
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          release = () => resolve(page);
        }),
    )
    .mockResolvedValue(page);
  const { claims } = start(4);
  await vi.advanceTimersByTimeAsync(1100);
  expect(claims[1]?.get('count')).toBe('3');
  expect(claims[1]?.get('review_first')).toBe('false');
  release();
  await vi.advanceTimersByTimeAsync(1000);
  expect(claims[2]?.get('review_first')).toBe('true');
});

function pulses() {
  return send.mock.calls
    .filter(([url]) => url.endsWith('/US/heartbeat'))
    .map(([, opts]) => JSON.parse(opts.body));
}

it('blocks claims on a lost handshake but allows a sibling page to finish and resumes after a successful probe', async () => {
  let complete!: () => void;
  open
    .mockResolvedValueOnce(4)
    .mockRejectedValueOnce(new StockHelperError('window_full', '窗口已满'));
  read
    .mockRejectedValueOnce(new StockHelperError('helper_timeout', '助手无响应'))
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          complete = () => resolve({ availability: 'In Stock' });
        }),
    )
    .mockResolvedValue({ availability: 'In Stock' });
  const { claims, receipts, patrol } = start(2);
  await vi.advanceTimersByTimeAsync(0);
  expect(pulses().at(-1)).toMatchObject({ phase: 'retry', busy: 2 });
  // The next pulse coalesces changes in the number of tabs for 1.2 seconds.
  await vi.advanceTimersByTimeAsync(1200);
  expect(patrol.active).toBe(true);
  expect(pulses().at(-1)).toMatchObject({
    phase: 'retry',
    detail: 'helper_timeout',
    stage: 'capture',
    fault: 'plugin',
    asin: 'B000000010',
    busy: 1,
  });
  expect(receipts).toEqual([{ asin: 'B000000010', lease: 'lease-1-0', failure: 'cancel' }]);
  expect(read.mock.calls[1][1].aborted).toBe(false);
  complete();
  await vi.advanceTimersByTimeAsync(28799);
  expect(receipts[1]).toMatchObject({ asin: 'B000000011', availability: 'In Stock' });
  expect(open).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(30000);
  expect(pulses().at(-1)).toMatchObject({
    phase: 'retry',
    detail: 'window_full',
    stage: 'probe',
    asin: 'B000000010',
  });
  expect(open).toHaveBeenCalledTimes(2);
  expect(claims).toHaveLength(1);
  await vi.advanceTimersByTimeAsync(1);
  expect(open).toHaveBeenCalledTimes(3);
  expect(claims).toHaveLength(2);
  expect(patrol.warning).toBe('');
  expect(patrol.active).toBe(true);
});

it('does not auto-resume a paused station even if its helper comes back', async () => {
  open.mockRejectedValueOnce(new StockHelperError('helper_disconnected', '连接异常'));
  const { claims, patrol } = start(1);
  await vi.advanceTimersByTimeAsync(5000);
  expect(patrol.active).toBe(true);
  patrol.stop();
  await vi.advanceTimersByTimeAsync(60000);
  expect(open).toHaveBeenCalledTimes(1);
  expect(claims).toHaveLength(0);
  expect(pulses().at(-1).phase).toBe('paused');
});

it.each(['helper_version', 'helper_permission'])('requires user action for %s', async (code) => {
  read.mockRejectedValueOnce(new StockHelperError(code, '请重新连接'));
  const { claims, patrol } = start(1);
  await vi.advanceTimersByTimeAsync(61000);
  expect(patrol.active).toBe(false);
  expect(patrol.warning).toBe('请重新连接');
  expect(pulses().at(-1)).toMatchObject({ phase: 'failed', detail: code, asin: 'B000000010' });
  expect(claims).toHaveLength(1);
});

it('attributes a rejected result to its own tab and keeps server messages out of heartbeats', async () => {
  read
    .mockImplementationOnce(() => new Promise(() => {}))
    .mockResolvedValue({ availability: 'In Stock' });
  const { patrol } = start(2, (path) => {
    if (path.endsWith('/result')) throw new ApiError('secret response body', 403);
  });
  await vi.advanceTimersByTimeAsync(1);
  expect(patrol.active).toBe(false);
  expect(pulses().at(-1)).toMatchObject({
    phase: 'failed',
    detail: 'report',
    stage: 'result',
    http_status: 403,
    fault: 'http',
    attempt: 1,
    asin: 'B000000011',
  });
  expect(JSON.stringify(pulses())).not.toContain('secret');
});

it.each(['sync', 'claim'])(
  'identifies %s timeouts without borrowing an active ASIN',
  async (stage) => {
    start(1, (path) => {
      if (path.includes('/' + stage + '?')) throw new DOMException('private URL', 'TimeoutError');
    });
    await vi.advanceTimersByTimeAsync(1);
    expect(pulses().at(-1)).toMatchObject({
      phase: 'retry',
      detail: 'request',
      stage,
      fault: 'TimeoutError',
      asin: '',
    });
  },
);

it('preserves a safe local diagnosis if the terminal heartbeat itself cannot reach the server', async () => {
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  try {
    open.mockRejectedValueOnce(new StockHelperError('helper_permission', 'private message'));
    start(1, (path, opts) => {
      if (path.endsWith('/heartbeat') && opts.keepalive) throw new TypeError('Failed to fetch');
    });
    await vi.advanceTimersByTimeAsync(1);
    expect(warn).toHaveBeenCalledWith(
      'Stock patrol heartbeat failed',
      expect.objectContaining({
        market: 'US',
        phase: 'failed',
        detail: 'helper_permission',
        delivery: expect.objectContaining({ fault: 'network' }),
      }),
    );
    expect(JSON.stringify(warn.mock.calls)).not.toContain('private');
  } finally {
    warn.mockRestore();
  }
});

it('claims only usable tabs and waits for a running item without pausing the station', async () => {
  let complete!: () => void;
  open
    .mockResolvedValueOnce(1)
    .mockRejectedValueOnce(new StockHelperError('window_full', '窗口已满'))
    .mockResolvedValueOnce(2);
  read
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          complete = () => resolve({ availability: 'In Stock' });
        }),
    )
    .mockResolvedValue({ availability: 'In Stock' });
  const { claims, patrol } = start(4);
  await vi.advanceTimersByTimeAsync(1100);
  expect(claims.map((p) => p.get('count'))).toEqual(['1']);
  expect(patrol.work).toHaveLength(1);
  expect(patrol.warning).toBe('');
  complete();
  await vi.advanceTimersByTimeAsync(1000);
  expect(claims.map((p) => p.get('count'))).toEqual(['1', '2']);
  expect(pulses().some((p) => p.phase === 'retry')).toBe(false);
});

it.each(['window_full', 'slots_full'])(
  'returns only the raced lease on %s and checks capacity before refilling',
  async (code) => {
    open.mockResolvedValueOnce(2).mockResolvedValueOnce(1);
    read
      .mockRejectedValueOnce(new StockHelperError(code, '窗口已满'))
      .mockResolvedValue({ availability: 'In Stock' });
    const { claims, receipts, patrol } = start(4);
    await vi.advanceTimersByTimeAsync(1100);
    expect(claims.map((p) => p.get('count'))).toEqual(['2', '1']);
    expect(receipts.filter((r) => r.failure)).toEqual([
      { asin: 'B000000010', lease: 'lease-1-0', failure: 'cancel' },
    ]);
    expect(receipts[1]).toMatchObject({ asin: 'B000000011', availability: 'In Stock' });
    expect(patrol.warning).toBe('');
    expect(pulses().some((p) => p.phase === 'retry')).toBe(false);
  },
);

it('reports a truly blocked window and probes again after 30 seconds without claiming', async () => {
  open
    .mockRejectedValueOnce(new StockHelperError('window_full', '窗口已满'))
    .mockResolvedValueOnce(1);
  read.mockResolvedValue({ availability: 'In Stock' });
  const { claims } = start(4);
  await vi.advanceTimersByTimeAsync(29999);
  expect(claims).toHaveLength(0);
  expect(pulses().at(-1)).toMatchObject({ phase: 'retry', detail: 'window_full' });
  await vi.advanceTimersByTimeAsync(1);
  expect(claims.map((p) => p.get('count'))).toEqual(['1']);
});

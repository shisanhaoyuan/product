import { afterEach, expect, it, vi } from 'vitest';
import { captureInBrowser, openStockWindow, stockPluginVersion } from './browserCapture';
import { collectorPluginVersion } from './collectorPlugin';
const capabilities = {
  version: collectorPluginVersion,
  modes: ['images', 'source', 'import'],
  backgroundSource: true,
  currentProductImages: true,
};

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function browser() {
  vi.useFakeTimers();
  const listeners = new Set<(event: unknown) => void>();
  const origin = 'https://catalog.test';
  const window = {
    setTimeout,
    postMessage: vi.fn(),
    addEventListener: (_: string, callback: (event: unknown) => void) => listeners.add(callback),
    removeEventListener: (_: string, callback: (event: unknown) => void) =>
      listeners.delete(callback),
  };
  vi.stubGlobal('window', window);
  vi.stubGlobal('location', { origin });
  function deliver(data: object, eventOrigin = origin) {
    const request = window.postMessage.mock.calls[0][0];
    for (const listener of listeners)
      listener({
        source: window,
        origin: eventOrigin,
        data: {
          channel: 'catalog-capture-v1',
          requestId: request.requestId,
          ...capabilities,
          ...data,
        },
      });
  }
  return { window, listeners, deliver };
}

it('waits for manual-page result, ignores other origins, and cleans up', async () => {
  const b = browser();
  const promise = captureInBrowser('B012345678', new AbortController().signal);
  b.deliver({ action: 'reply', ready: true, ...capabilities }, 'https://evil.test');
  expect(b.window.postMessage).toHaveBeenCalledTimes(1);
  b.deliver({ action: 'reply', ready: true, ...capabilities });
  expect(b.window.postMessage.mock.calls[1][0].action).toBe('start');
  b.deliver({ action: 'result', asin: 'B999999999', html: 'wrong', source_url: 'wrong' });
  expect(b.listeners.size).toBe(1);
  b.deliver({
    action: 'result',
    asin: 'B012345678',
    html: 'gallery',
    source_url: 'https://www.amazon.com/dp/B012345678',
  });
  expect(await promise).toMatchObject({ asin: 'B012345678', html: 'gallery' });
  expect(b.listeners.size).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
});

it('shows installation error when no helper replies', async () => {
  browser();
  const check = expect(
    captureInBrowser('B012345678', new AbortController().signal),
  ).rejects.toThrow('安装');
  await vi.advanceTimersByTimeAsync(1800);
  await check;
});

it('requires source support and passes the requested capture mode', async () => {
  const b = browser();
  const old = expect(
    captureInBrowser('B012345678', new AbortController().signal, 'source'),
  ).rejects.toThrow(collectorPluginVersion);
  b.deliver({ action: 'reply', ready: true, modes: ['images'] });
  await old;
  const promise = captureInBrowser('B012345678', new AbortController().signal, 'source');
  const probe = b.window.postMessage.mock.calls.at(-1)![0];
  for (const listener of b.listeners)
    listener({
      source: b.window,
      origin: 'https://catalog.test',
      data: {
        ...capabilities,
        ...probe,
        action: 'reply',
        ready: true,
        modes: ['images', 'source'],
        backgroundSource: true,
      },
    });
  expect(b.window.postMessage.mock.calls.at(-1)![0]).toMatchObject({
    action: 'start',
    mode: 'source',
  });
  for (const listener of b.listeners)
    listener({
      source: b.window,
      origin: 'https://catalog.test',
      data: {
        ...capabilities,
        ...probe,
        action: 'result',
        html: 'source facts',
        source_url: 'https://www.amazon.com/dp/B012345678',
      },
    });
  expect((await promise).html).toBe('source facts');
});

it('cancels pending verification and releases listeners', async () => {
  const b = browser(),
    controller = new AbortController();
  const check = expect(captureInBrowser('B012345678', controller.signal)).rejects.toThrow('取消');
  b.deliver({ action: 'reply', ready: true, ...capabilities });
  controller.abort();
  await check;
  expect(b.listeners.size).toBe(0);
  expect(b.window.postMessage.mock.calls.at(-1)?.[0].action).toBe('cancel');
});

it('does not treat closing a verification page or a timeout as success', async () => {
  const b = browser();
  const check = expect(
    captureInBrowser('B012345678', new AbortController().signal),
  ).rejects.toThrow('关闭');
  b.deliver({ action: 'reply', ready: true, ...capabilities });
  b.deliver({ action: 'result', error: '验证页面已关闭' });
  await check;
  const timeout = expect(
    captureInBrowser('B012345678', new AbortController().signal),
  ).rejects.toThrow('超时');
  const lastProbe = b.window.postMessage.mock.calls.at(-1)![0];
  for (const listener of b.listeners)
    listener({
      source: b.window,
      origin: 'https://catalog.test',
      data: { ...capabilities, ...lastProbe, action: 'reply', ready: true },
    });
  await vi.advanceTimersByTimeAsync(600000);
  await timeout;
});

it('rejects source-capable old helpers that cannot guarantee background collection', async () => {
  const b = browser();
  const failure = expect(
    captureInBrowser('B012345678', new AbortController().signal, 'source'),
  ).rejects.toThrow(collectorPluginVersion);
  b.deliver({ action: 'reply', ready: true, modes: ['source'], backgroundSource: false });
  await failure;
  expect(b.window.postMessage.mock.calls.some(([data]) => data.action === 'start')).toBe(false);
});

it.each(['images', 'source', 'import'] as const)(
  'blocks an old plugin and a plugin missing gallery support in %s mode',
  async (mode) => {
    for (const incompatible of [
      { version: '2.0.0' },
      { version: undefined },
      { version: 'invalid' },
      { currentProductImages: undefined },
    ]) {
      const b = browser();
      const failure = expect(
        captureInBrowser('B012345678', new AbortController().signal, mode),
      ).rejects.toThrow(collectorPluginVersion);
      b.deliver({ action: 'reply', ready: true, ...incompatible });
      await failure;
      expect(b.window.postMessage.mock.calls.some(([data]) => data.action === 'start')).toBe(false);
      expect(b.listeners.size).toBe(0);
    }
  },
);

it('gives a slow import handshake time to respond and starts the same item only once', async () => {
  const b = browser();
  const result = captureInBrowser('B012345678', new AbortController().signal, 'import');
  await vi.advanceTimersByTimeAsync(7000);
  const probes = b.window.postMessage.mock.calls.map(([message]) => message);
  expect(probes.map((p) => p.action)).toEqual(['probe', 'probe']);
  expect(probes[1].requestId).toBe(probes[0].requestId);
  b.deliver({ action: 'reply', ready: true });
  b.deliver({ action: 'reply', ready: true });
  expect(b.window.postMessage.mock.calls.filter(([m]) => m.action === 'start')).toHaveLength(1);
  b.deliver({ action: 'result', asin: 'B012345678', html: 'page', source_url: 'url' });
  await result;
  expect(vi.getTimerCount()).toBe(0);
});

it('reports an unresponsive import connection after the bounded retry', async () => {
  const b = browser();
  const check = expect(
    captureInBrowser('B012345678', new AbortController().signal, 'import'),
  ).rejects.toThrow('未收到集物采集插件响应');
  await vi.advanceTimersByTimeAsync(10000);
  await check;
  expect(b.window.postMessage.mock.calls.map(([m]) => m.action)).toEqual([
    'probe',
    'probe',
    'cancel',
  ]);
  expect(vi.getTimerCount()).toBe(0);
});

// 超时保留目标与实际子商品，插件清理任务与前端定时器到期给出一致的提示。
it.each(['extension', 'timer'])(
  'reports the last observed variant on %s expiry',
  async (source) => {
    const b = browser();
    const result = expect(
      captureInBrowser('B0H4GLVB5T', new AbortController().signal, 'source'),
    ).rejects.toThrow(/B0H4GLVB5T.*超时.*B0CDKN9FH1/);
    b.deliver({ action: 'reply', ready: true });
    b.deliver({ action: 'result', stage: 'variant', observed: 'B0CDKN9FH1' });
    if (source === 'extension') b.deliver({ action: 'result', expired: true });
    else await vi.advanceTimersByTimeAsync(600000);
    await result;
    expect(b.listeners.size).toBe(0);
  },
);

it.each([
  [{ stage: 'verification' }, 'verification_timeout'],
  [{ attention: 'location' }, 'postal_timeout'],
  [{ stage: 'offer' }, 'offer_timeout'],
  [{ itemFailure: true, failure: 'reader', error: '页面异常' }, 'reader'],
  [
    { itemFailure: true, failure: 'redirect', error: '页面异常', observed: 'B0B6VRYHSM' },
    'redirect',
  ],
] as const)('preserves the stock failure stage %s', async (details, failure) => {
  const b = browser();
  const channel = 'catalog-stock-v1';
  const result = captureInBrowser(
    'B07RVJMV9B',
    new AbortController().signal,
    'stock',
    false,
    vi.fn(),
    'US',
  );
  b.deliver({
    channel,
    action: 'reply',
    ready: true,
    modes: ['stock'],
    version: stockPluginVersion,
    stockWindows: true,
  });
  b.deliver({ channel, action: 'result', stage: 'variant', observed: 'B012345678' });
  b.deliver({ channel, action: 'result', ...details });
  b.deliver({ channel, action: 'result', expired: true });
  await expect(result).rejects.toMatchObject({
    name: 'SourceItemError',
    receipt: { failure, observed: failure === 'redirect' ? 'B0B6VRYHSM' : '' },
  });
  expect(b.listeners.size).toBe(0);
});

it('distinguishes a 10s stock handshake timeout from an Amazon page timeout', async () => {
  browser();
  const result = captureInBrowser(
    'B07RVJMV9B',
    new AbortController().signal,
    'stock',
    false,
    vi.fn(),
    'US',
  );
  const failure = expect(result).rejects.toMatchObject({ code: 'helper_timeout', retryable: true });
  await vi.advanceTimersByTimeAsync(10000);
  await failure;
});

it('requires a stock plugin upgrade on version mismatch', async () => {
  const b = browser();
  const result = captureInBrowser(
    'B07RVJMV9B',
    new AbortController().signal,
    'stock',
    false,
    vi.fn(),
    'US',
  );
  b.deliver({
    channel: 'catalog-stock-v1',
    action: 'reply',
    ready: true,
    modes: ['stock'],
    version: '0.1.0',
    stockWindows: true,
  });
  await expect(result).rejects.toMatchObject({ code: 'helper_version', retryable: false });
});

it.each([1, 4, 0, -1, 1.5, 5, undefined])(
  'checks reported stock window capacity %s',
  async (available) => {
    const b = browser();
    const channel = 'catalog-stock-v1';
    const result = openStockWindow('CA', new AbortController().signal);
    b.deliver({
      channel,
      action: 'reply',
      ready: true,
      modes: ['stock'],
      version: stockPluginVersion,
      stockWindows: true,
    });
    expect(b.window.postMessage.mock.calls.at(-1)?.[0]).toMatchObject({
      action: 'stock-window',
      marketplace: 'CA',
    });
    b.deliver({ channel, action: 'reply', windowReady: true, available });
    if (available === 1 || available === 4) await expect(result).resolves.toBe(available);
    else await expect(result).rejects.toMatchObject({ code: 'window' });
    expect(b.listeners.size).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
  },
);

it('gives window creation its own ten seconds after a slow handshake', async () => {
  const b = browser();
  const channel = 'catalog-stock-v1';
  const result = openStockWindow('US', new AbortController().signal);
  const failure = expect(result).rejects.toMatchObject({ code: 'window_timeout' });
  await vi.advanceTimersByTimeAsync(9000);
  b.deliver({
    channel,
    action: 'reply',
    ready: true,
    modes: ['stock'],
    version: stockPluginVersion,
    stockWindows: true,
  });
  await vi.advanceTimersByTimeAsync(9999);
  expect(b.listeners.size).toBe(1);
  await vi.advanceTimersByTimeAsync(1);
  await failure;
  expect(b.listeners.size).toBe(0);
});

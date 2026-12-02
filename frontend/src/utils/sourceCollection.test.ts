import { beforeEach, expect, it, vi } from 'vitest';
import type { PrelistingPreview } from '../api/types';
const mock = vi.hoisted(() => ({
  context: vi.fn(async () => ({ marketplace: 'US', postal_code: '10001' })),
  capture: vi.fn(),
  browser: vi.fn(),
  page: vi.fn(),
  read: vi.fn(),
}));
vi.mock('../api/client', () => ({
  catalogApi: {
    sourceContext: mock.context,
    sourceCapture: mock.read,
    captureSource: mock.capture,
    browserCaptureSource: mock.browser,
  },
}));
vi.mock('./browserCapture', () => ({ captureInBrowser: mock.page }));
vi.mock('./automaticCollection', () => ({ claimAutomaticCollection: () => true }));
import { collectSource, collectMissingPrices, collectProductSources } from './sourceCollection';

function preview(): PrelistingPreview {
  return {
    items: [
      {
        listing_id: 'one',
        source: 'Amazon',
        variants: [
          { sku: 'child', asin: 'B000000001', capture_sku: 'child', capture_required: true },
          { sku: 'duplicate', asin: 'B000000001', capture_sku: 'child', capture_required: true },
          { sku: 'ready', asin: 'B000000002', capture_required: false },
        ],
      },
      {
        listing_id: 'two',
        source: 'Saleyee',
        variants: [{ sku: 'vendor', capture_required: true }],
      },
    ],
  } as unknown as PrelistingPreview;
}
beforeEach(() => {
  vi.resetAllMocks();
  // Legacy server-path tests explicitly select that mode. Production defaults local.
  vi.stubGlobal('localStorage', { getItem: () => 'no', setItem: vi.fn() });
  mock.capture.mockResolvedValue({
    status: 'captured',
    asin: 'B000000001',
    original_price: '72.89',
  });
});
it('uses the employee’s local browser by default and never falls back to server collection when the helper is missing', async () => {
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn() });
  mock.page.mockResolvedValue({ asin: 'B000000001', html: 'local page' });
  mock.browser.mockResolvedValue({
    asin: 'B000000001',
    status: 'captured',
    delivery_location: '10001',
  });
  await collectSource('one', 'child', new AbortController().signal, vi.fn(), 'B000000001');
  expect(mock.capture).not.toHaveBeenCalled();
  expect(mock.browser).toHaveBeenCalledTimes(1);
  mock.page.mockRejectedValueOnce(new Error('请先安装验证助手'));
  await expect(
    collectSource('one', 'child', new AbortController().signal, vi.fn(), 'B000000001'),
  ).rejects.toThrow('验证助手');
  expect(mock.capture).not.toHaveBeenCalled();
});
it('automatically captures each missing Amazon target once, skipping existing prices and suppliers', async () => {
  const signal = new AbortController().signal;
  const result = await collectMissingPrices(preview(), signal, vi.fn());
  expect(result).toEqual({ attempted: 1, errors: [] });
  expect(mock.capture).toHaveBeenCalledExactlyOnceWith('one', 'child', signal, undefined);
});
it('reports captcha without opening a browser or calling browser capture', async () => {
  mock.capture.mockResolvedValue({ status: 'verification_required', asin: 'B000000001' });
  await expect(collectSource('one', 'child', new AbortController().signal)).rejects.toThrow(
    '未打开新网页',
  );
  expect(mock.page).not.toHaveBeenCalled();
  expect(mock.browser).not.toHaveBeenCalled();
});
it('shows the server diagnosis for a blocked background attempt', async () => {
  mock.capture.mockResolvedValue({
    status: 'verification_required',
    issues: ['后台浏览器正在处理其他商品'],
  });
  await expect(collectSource('one', 'child', new AbortController().signal)).rejects.toThrow(
    '后台浏览器正在处理其他商品',
  );
});
it('reports failures without looping and continues to other targets', async () => {
  const data = preview();
  data.items[0]!.variants[2]!.capture_required = true;
  mock.capture.mockRejectedValueOnce(new Error('无法读取来源'));
  const result = await collectMissingPrices(data, new AbortController().signal, vi.fn());
  expect(mock.capture).toHaveBeenCalledTimes(2);
  expect(result.errors).toEqual(['child：无法读取来源']);
});
it('stops all remaining collection on cancellation', async () => {
  const controller = new AbortController();
  controller.abort();
  await expect(collectMissingPrices(preview(), controller.signal, vi.fn())).rejects.toThrow();
  expect(mock.capture).not.toHaveBeenCalled();
});

it('collects every child independently even when another child is blocked', async () => {
  mock.read.mockResolvedValue(null);
  mock.capture.mockImplementation(async (_id, sku) =>
    sku === 'red'
      ? { status: 'verification_required', asin: 'B000000002' }
      : {
          status: 'captured',
          asin: sku === 'blue' ? 'B000000003' : 'B000000001',
          price: '10',
          original_price: '20',
          currency: 'USD',
          delivery_location: '10001',
        },
  );
  const results = vi.fn();
  const signal = new AbortController().signal;
  const outcome = await collectProductSources(
    'one',
    [
      { asin: 'B000000001' },
      { sku: 'red', asin: 'B000000002' },
      { sku: 'blue', asin: 'B000000003' },
    ],
    signal,
    true,
    vi.fn(),
    results,
  );
  expect(mock.capture.mock.calls.map((c) => c[1])).toEqual([undefined, 'red', 'blue']);
  expect(outcome.collected).toBe(2);
  expect(outcome.verifiedPrices).toBe(2);
  expect(outcome.errors[0]).toContain('red');
  expect(mock.page).not.toHaveBeenCalled();
  expect(results.mock.calls.map((c) => c[0])).toEqual([undefined, 'blue']);
});
it('skips already captured children and stops remaining child requests when cancelled', async () => {
  mock.read.mockResolvedValue({
    asin: 'B000000001',
    original_price: '20',
    price: '10',
    currency: 'USD',
    delivery_location: '10001',
    image_collection: { images: ['/api/products/images/assets/' + 'a'.repeat(64)] },
  });
  const controller = new AbortController();
  const result = await collectProductSources(
    'one',
    [{ sku: 'red', asin: 'B000000001' }],
    controller.signal,
    true,
    vi.fn(),
    vi.fn(),
  );
  expect(result.collected).toBe(0);
  expect(mock.capture).not.toHaveBeenCalled();
  controller.abort();
  await expect(
    collectProductSources(
      'one',
      [{ sku: 'blue', asin: 'B000000002' }],
      controller.signal,
      false,
      vi.fn(),
      vi.fn(),
    ),
  ).rejects.toThrow();
});

it('does not automatically recollect an existing record just because images are missing', async () => {
  mock.read.mockResolvedValue({
    asin: 'B000000001',
    original_price: '20',
    price: '10',
    currency: 'USD',
    delivery_location: '10001',
  });
  await collectProductSources(
    'one',
    [{ sku: 'red', asin: 'B000000001' }],
    new AbortController().signal,
    true,
    vi.fn(),
    vi.fn(),
  );
  expect(mock.capture).not.toHaveBeenCalled();
});

it.each([502, 503, 504])(
  'pauses remaining child captures when the previous result is unknown (%s)',
  async (status) => {
    mock.capture.mockRejectedValueOnce(Object.assign(new Error('网关请求失败'), { status }));
    const result = await collectProductSources(
      'one',
      [
        { sku: 'red', asin: 'B000000001' },
        { sku: 'blue', asin: 'B000000002' },
      ],
      new AbortController().signal,
      false,
      vi.fn(),
      vi.fn(),
    );
    expect(mock.capture).toHaveBeenCalledTimes(1);
    expect(result.collected).toBe(0);
    expect(result.errors.join('；')).toContain('后续采集已暂停');
  },
);

it('pauses missing-price collection across products after a network interruption', async () => {
  const data = preview();
  data.items.push({ ...data.items[0]!, listing_id: 'next-product' });
  mock.capture.mockRejectedValueOnce(new TypeError('Failed to fetch'));
  const result = await collectMissingPrices(data, new AbortController().signal, vi.fn());
  expect(mock.capture).toHaveBeenCalledTimes(1);
  expect(result.attempted).toBe(1);
  expect(result.errors.join('；')).toContain('后续采集已暂停');
});

it('hands a location failure to the local browser and submits only its matching product', async () => {
  const signal = new AbortController().signal;
  mock.capture.mockResolvedValue({
    status: 'verification_required',
    asin: 'B000000001',
    wraith_test: { status: 'location_unverified' },
  });
  const page = {
    asin: 'B000000001',
    source_url: 'https://www.amazon.com/dp/B000000001',
    html: 'verified',
  };
  mock.page.mockResolvedValue(page);
  mock.browser.mockResolvedValue({
    status: 'captured',
    asin: page.asin,
    delivery_location: 'New York 10001',
  });
  const result = await collectSource('one', 'child', signal);
  expect(result.status).toBe('captured');
  expect(mock.page).toHaveBeenCalledWith(page.asin, signal, 'source', false, undefined, 'US');
  expect(mock.browser).toHaveBeenCalledWith('one', 'child', page, signal, undefined);
});

it('does not treat the old helper returning another delivery ZIP as a successful handoff', async () => {
  mock.capture.mockResolvedValue({
    status: 'partial',
    asin: 'B000000001',
    issues: ['配送地区未核验为 10001'],
  });
  mock.page.mockResolvedValue({ asin: 'B000000001', html: 'old helper' });
  mock.browser.mockResolvedValue({
    status: 'partial',
    asin: 'B000000001',
    delivery_location: '90001',
  });
  await expect(collectSource('one', 'child', new AbortController().signal)).rejects.toThrow(
    '配送地区仍未设为 10001',
  );
});

it('reuses the selected local browser on subsequent products and can switch back', async () => {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => values.get(k),
    setItem: (k: string, v: string) => values.set(k, v),
  });
  try {
    const { preferLocalSourceBrowser } = await import('./sourceCollection');
    preferLocalSourceBrowser(true);
    mock.page.mockResolvedValue({ asin: 'B000000002', html: 'page' });
    mock.browser.mockResolvedValue({
      asin: 'B000000002',
      status: 'captured',
      delivery_location: '10001',
    });
    await collectSource('two', undefined, new AbortController().signal, vi.fn(), 'B000000002');
    expect(mock.capture).not.toHaveBeenCalled();
    preferLocalSourceBrowser(false);
    await collectSource('one', undefined, new AbortController().signal, vi.fn(), 'B000000001');
    expect(mock.capture).toHaveBeenCalledTimes(1);
  } finally {
    vi.unstubAllGlobals();
  }
});

it('counts a verified original as the pricing basis even when current discounts conflict', async () => {
  const { hasCapturedPrice } = await import('./sourceCollection');
  const record = {
    asin: 'B000000001',
    status: 'partial',
    source_url: '',
    original_price: '89.99',
    price: null,
    currency: 'USD',
    delivery_location: 'New York 10001',
  } as const;
  expect(hasCapturedPrice(record, record.asin)).toBe(true);
  expect(hasCapturedPrice({ ...record, original_price: null }, record.asin)).toBe(false);
  expect(hasCapturedPrice({ ...record, currency: 'CAD' }, record.asin)).toBe(false);
  expect(hasCapturedPrice(record, 'B000000002')).toBe(false);
});

it('accepts ordinary pricing only with a verified offer and absent reference price', async () => {
  const { hasCapturedPrice } = await import('./sourceCollection');
  const record = {
    asin: 'B000000001',
    status: 'captured',
    source_url: '',
    original_price: null,
    price: '143.99',
    currency: 'USD',
    delivery_location: 'New York 10001',
    offer_scope: 'main_offer',
    original_price_state: 'not_displayed',
  } as const;
  expect(hasCapturedPrice(record, record.asin)).toBe(true);
  expect(hasCapturedPrice({ ...record, original_price_state: 'ambiguous' }, record.asin)).toBe(
    false,
  );
  expect(hasCapturedPrice({ ...record, offer_scope: '' }, record.asin)).toBe(false);
  expect(hasCapturedPrice({ ...record, delivery_location: 'Seattle 98101' }, record.asin)).toBe(
    false,
  );
});

it('filling uses the catalog browser preference for every child and returns fresh receipts', async () => {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => values.get(k),
    setItem: (k: string, v: string) => values.set(k, v),
  });
  try {
    const { preferLocalSourceBrowser, collectListingSources } = await import('./sourceCollection');
    preferLocalSourceBrowser(true);
    mock.page.mockImplementation(async (asin) => ({
      asin,
      html: 'page',
      source_url: `https://www.amazon.com/dp/${asin}`,
    }));
    mock.browser.mockImplementation(async (_lid, _sku, page) => ({
      asin: page.asin,
      status: 'captured',
      delivery_location: '10001',
      capture_id: page.asin,
    }));
    const targets = [
      { platform_sku: 'one', listing_id: 'a', sku: 'red', asin: 'B000000001' },
      { platform_sku: 'two', listing_id: 'a', sku: 'blue', asin: 'B000000002' },
    ];
    const onCollected = vi.fn();
    const signal = new AbortController().signal;
    const receipts = await collectListingSources(targets, signal, vi.fn(), false, 'batch-job', onCollected);
    expect(onCollected.mock.calls).toEqual([['one'], ['two']]);
    expect(mock.browser).toHaveBeenCalledWith('a', 'blue', expect.anything(), signal, {
      jobId: 'batch-job', platformSku: 'two',
    });
    expect(receipts).toEqual({ one: 'B000000001', two: 'B000000002' });
    expect(mock.capture).not.toHaveBeenCalled();
    expect(mock.read).not.toHaveBeenCalled();
    expect(mock.page).toHaveBeenCalledTimes(2);
  } finally {
    vi.unstubAllGlobals();
  }
});

it('filling stops for manual ZIP setup instead of continuing with another backend', async () => {
  const { collectListingSources } = await import('./sourceCollection');
  mock.capture.mockResolvedValue({
    asin: 'B000000001',
    status: 'partial',
    issues: ['配送地区未核验为 10001'],
  });
  mock.page.mockRejectedValue(new Error('请先安装并连接浏览器验证助手。'));
  await expect(
    collectListingSources(
      [
        { platform_sku: 'one', listing_id: 'a', sku: 'red', asin: 'B000000001' },
        { platform_sku: 'two', listing_id: 'a', sku: 'blue', asin: 'B000000002' },
      ],
      new AbortController().signal,
      vi.fn(),
    ),
  ).rejects.toThrow('验证助手');
  expect(mock.capture).toHaveBeenCalledTimes(1);
  expect(mock.browser).not.toHaveBeenCalled();
});

it('manual listing ZIP setup is foreground for the first child only', async () => {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => values.get(k),
    setItem: (k: string, v: string) => values.set(k, v),
  });
  try {
    const { collectListingSources } = await import('./sourceCollection');
    mock.page.mockImplementation(async (asin) => ({ asin, html: 'page' }));
    mock.browser.mockImplementation(async (_lid, _sku, page) => ({
      asin: page.asin,
      status: 'captured',
      delivery_location: '10001',
      capture_id: page.asin,
    }));
    const signal = new AbortController().signal;
    await collectListingSources(
      [
        { platform_sku: 'one', listing_id: 'a', sku: 'red', asin: 'B000000001' },
        { platform_sku: 'two', listing_id: 'a', sku: 'blue', asin: 'B000000002' },
      ],
      signal,
      vi.fn(),
      true,
    );
    expect(mock.page.mock.calls[0]).toEqual([
      'B000000001',
      signal,
      'source',
      true,
      undefined,
      'US',
    ]);
    expect(mock.page.mock.calls[1]).toEqual([
      'B000000002',
      signal,
      'source',
      false,
      undefined,
      'US',
    ]);
    expect(mock.capture).not.toHaveBeenCalled();
  } finally {
    vi.unstubAllGlobals();
  }
});

it('uses the persisted Canadian source context for browser capture', async () => {
  const { collectSourceInBrowser } = await import('./sourceCollection');
  mock.context.mockResolvedValueOnce({ marketplace: 'CA', postal_code: 'M5V 3L9' });
  const signal = new AbortController().signal;
  const asin = 'B000000001';
  mock.page.mockResolvedValue({ asin, source_url: `https://www.amazon.ca/dp/${asin}`, html: 'CA' });
  mock.browser.mockResolvedValue({
    asin,
    status: 'captured',
    currency: 'CAD',
    delivery_location: 'Toronto M5V3L9',
  });
  expect((await collectSourceInBrowser('canada', 'child', asin, signal)).currency).toBe('CAD');
  expect(mock.context).toHaveBeenCalledWith('canada', signal);
  expect(mock.page).toHaveBeenCalledWith(asin, signal, 'source', false, undefined, 'CA');
  mock.context.mockResolvedValueOnce({ marketplace: 'CA', postal_code: 'M5V 3L9' });
  mock.browser.mockResolvedValue({ asin, status: 'captured', delivery_location: 'New York 10001' });
  await expect(collectSourceInBrowser('canada', 'child', asin, signal)).rejects.toThrow('M5V 3L9');
});

it.each([null, undefined])('accepts a verified Canadian ZIP during filling when price currency is %s', async (currency) => {
  const { collectListingSources } = await import('./sourceCollection');
  mock.context.mockResolvedValue({ marketplace: 'CA', postal_code: 'M5V 3L9' });
  mock.page.mockResolvedValue({ asin: 'B000000001', source_url: 'https://www.amazon.ca/dp/B000000001', html: 'CA' });
  mock.browser.mockResolvedValue({
    asin: 'B000000001', capture_id: 'ca-capture', status: 'partial',
    price: null, original_price: null, currency, delivery_location: 'Deliver to M5V 3L9',
    issues: ['卖家报价列表尚未加载完整，价格暂缺'],
  });
  const receipts = await collectListingSources(
    [{ platform_sku: 'MY12ABC', listing_id: 'canada', sku: 'child', asin: 'B000000001' }],
    new AbortController().signal, vi.fn(), true,
  );
  expect(receipts).toEqual({ MY12ABC: 'ca-capture' });
  expect(mock.capture).not.toHaveBeenCalled();
  const { hasCapturedPrice } = await import('./sourceCollection');
  expect(hasCapturedPrice(await mock.browser(), 'B000000001')).toBe(false);
});

it('does not use quote currency to override the Canadian storefront ZIP check', async () => {
  const { collectListingSources } = await import('./sourceCollection');
  mock.context.mockResolvedValue({ marketplace: 'CA', postal_code: 'M5V 3L9' });
  mock.capture.mockResolvedValue({ asin: 'B000000001', capture_id: 'wrong-location',
    status: 'partial', currency: 'USD', delivery_location: '10001' });
  await expect(collectListingSources(
    [{ platform_sku: 'MY12ABC', listing_id: 'canada', sku: 'child', asin: 'B000000001' }],
    new AbortController().signal, vi.fn(),
  )).rejects.toThrow('M5V 3L9');
});

// 恢复中断的采集时保留已收到的回执，仅向商品库请求余下的子项。
it('resumes with saved receipts and only collects the remaining SKU', async () => {
  const { collectListingSources } = await import('./sourceCollection');
  const targets = [
    { platform_sku: 'one', listing_id: 'a', sku: 'red', asin: 'B000000001' },
    { platform_sku: 'two', listing_id: 'b', sku: 'blue', asin: 'B000000002' },
  ];
  mock.capture.mockResolvedValue({ asin: 'B000000002', capture_id: 'new',
    status: 'captured', delivery_location: '10001' });
  const signal = new AbortController().signal;
  const receipts = await collectListingSources(targets, signal, vi.fn(), false, 'job', undefined, { one: 'saved' });
  expect(receipts).toEqual({ one: 'saved', two: 'new' });
  expect(mock.capture).toHaveBeenCalledExactlyOnceWith('b', 'blue', signal, { jobId: 'job', platformSku: 'two' });
  expect(mock.context).not.toHaveBeenCalledWith('a', signal);
});

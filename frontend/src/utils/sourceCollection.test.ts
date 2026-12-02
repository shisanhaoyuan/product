// 以缺价、已采集和供应商商品构造采集目标，检查本地采集优先级及重复尝试控制。
import { beforeEach, expect, it, vi } from 'vitest';
import type { PrelistingPreview } from '../api/types';
const mock = vi.hoisted(/* 预先准备按商品读取上下文、采集及保存的替身。 */ () => ({
  context: vi.fn(/* 默认测试上下文使用美国站配送信息。 */ async () => ({ marketplace: 'US', postal_code: '10001' })),
  capture: vi.fn(),
  browser: vi.fn(),
  replace: vi.fn(),
  page: vi.fn(),
  read: vi.fn(),
}));
vi.mock('../api/client', /* 将商品库来源接口替换为可观测的测试方法。 */ () => ({
  catalogApi: {
    sourceContext: mock.context,
    replaceSourceVariant: mock.replace,
    sourceCapture: mock.read,
    captureSource: mock.capture,
    browserCaptureSource: mock.browser,
  },
}));
vi.mock('./browserCapture', /* 模拟员工本地浏览器的采集回报。 */ () => ({ captureInBrowser: mock.page }));
vi.mock('./automaticCollection', /* 在用例内允许领取一次自动采集。 */ () => ({ /* 模拟成功取得当前商品自动采集权。 */ claimAutomaticCollection: () => true }));
import { collectSource, collectMissingPrices, collectProductSources } from './sourceCollection';

// 构造包含商品身份及采集目标的预上架预览。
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
// 每例清除调用历史并恢复预期采集偏好。
beforeEach(() => {
  vi.resetAllMocks();
  // Legacy server-path tests explicitly select that mode. Production defaults local.
  vi.stubGlobal('localStorage', { /* 模拟本地存储明确关闭对应配置。 */ getItem: () => 'no', setItem: vi.fn() });
  mock.capture.mockResolvedValue({
    status: 'captured',
    asin: 'B000000001',
    original_price: '72.89',
  });
});
// 默认使用员工本地浏览器，插件缺失时不擅自切换后端。
it('uses the employee’s local browser by default and never falls back to server collection when the helper is missing', async () => {
  vi.stubGlobal('localStorage', { /* 模拟尚未设置来源采集偏好。 */ getItem: () => null, setItem: vi.fn() });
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
// 按缺价目标各采集一次并跳过已有价格和供应商项。
it('automatically captures each missing Amazon target once, skipping existing prices and suppliers', async () => {
  const signal = new AbortController().signal;
  const result = await collectMissingPrices(preview(), signal, vi.fn());
  expect(result).toEqual({ attempted: 1, errors: [] });
  expect(mock.capture).toHaveBeenCalledExactlyOnceWith('one', 'child', signal, undefined);
});
// 需要人工验证时报告，不重复启动浏览器采集。
it('reports captcha without opening a browser or calling browser capture', async () => {
  mock.capture.mockResolvedValue({ status: 'verification_required', asin: 'B000000001' });
  await expect(collectSource('one', 'child', new AbortController().signal)).rejects.toThrow(
    '未打开新网页',
  );
  expect(mock.page).not.toHaveBeenCalled();
  expect(mock.browser).not.toHaveBeenCalled();
});
// 后台受阻时展示服务端诊断。
it('shows the server diagnosis for a blocked background attempt', async () => {
  mock.capture.mockResolvedValue({
    status: 'verification_required',
    issues: ['后台浏览器正在处理其他商品'],
  });
  await expect(collectSource('one', 'child', new AbortController().signal)).rejects.toThrow(
    '后台浏览器正在处理其他商品',
  );
});
// 单项目标失败后继续其他目标且避免循环。
it('reports failures without looping and continues to other targets', async () => {
  const data = preview();
  data.items[0]!.variants[2]!.capture_required = true;
  mock.capture.mockRejectedValueOnce(new Error('无法读取来源')).mockResolvedValueOnce({asin:'B000000002', status:'captured'});
  const result = await collectMissingPrices(data, new AbortController().signal, vi.fn());
  expect(mock.capture).toHaveBeenCalledTimes(2);
  expect(result.errors).toEqual(['child：无法读取来源']);
});
// 取消后停止剩余商品采集。
it('stops all remaining collection on cancellation', async () => {
  const controller = new AbortController();
  controller.abort();
  await expect(collectMissingPrices(preview(), controller.signal, vi.fn())).rejects.toThrow();
  expect(mock.capture).not.toHaveBeenCalled();
});

// 一个子项受阻时其余子项仍按自身身份采集。
it('collects every child independently even when another child is blocked', async () => {
  mock.read.mockResolvedValue(null);
  mock.capture.mockImplementation(/* 仅让指定变体需要人工处理以检验其他变体独立进行。 */ async (_id, sku) =>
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
  expect(mock.capture.mock.calls.map(/* 读取各请求的变体身份。 */ (c) => c[1])).toEqual([undefined, 'red', 'blue']);
  expect(outcome.collected).toBe(2);
  expect(outcome.verifiedPrices).toBe(2);
  expect(outcome.errors[0]).toContain('red');
  expect(mock.page).not.toHaveBeenCalled();
  expect(results.mock.calls.map(/* 核对各请求实际发送到的商品。 */ (c) => c[0])).toEqual([undefined, 'blue']);
});
// 跳过已采集子项，取消后终止剩余请求。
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

// 已有记录仅缺图片时不重复自动采集。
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

// 网关故障后暂停后续未知结果的采集请求。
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

// 网络中断时停止跨商品缺价采集。
it('pauses missing-price collection across products after a network interruption', async () => {
  const data = preview();
  data.items.push({ ...data.items[0]!, listing_id: 'next-product' });
  mock.capture.mockRejectedValueOnce(new TypeError('Failed to fetch'));
  const result = await collectMissingPrices(data, new AbortController().signal, vi.fn());
  expect(mock.capture).toHaveBeenCalledTimes(1);
  expect(result.attempted).toBe(1);
  expect(result.errors.join('；')).toContain('后续采集已暂停');
});

// 位置失败转给本地浏览器且只提交对应商品。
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

// 旧插件回传错误邮编不能算成功。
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

// 后续商品复用已选浏览器并支持切换。
it('reuses the selected local browser on subsequent products and can switch back', async () => {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    // 从隔离的内存存储读取偏好。
    getItem: (k: string) => values.get(k),
    // 记录本用例的偏好写入。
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

// 现价有冲突但原价已核准时仍可定价。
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

// 普通售价须有核准报价且没有参考价才采纳。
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

// 各变体按商品库浏览器偏好采集并返回新回执。
it('filling uses the catalog browser preference for every child and returns fresh receipts', async () => {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    // 读取后续采集应复用的本地选择。
    getItem: (k: string) => values.get(k),
    // 保存员工选择的本地执行方式。
    setItem: (k: string, v: string) => values.set(k, v),
  });
  try {
    const { preferLocalSourceBrowser, collectListingSources } = await import('./sourceCollection');
    preferLocalSourceBrowser(true);
    mock.page.mockImplementation(/* 返回与所请求 ASIN 对应的本地浏览器页面。 */ async (asin) => ({
      asin,
      html: 'page',
      source_url: `https://www.amazon.com/dp/${asin}`,
    }));
    mock.browser.mockImplementation(/* 保存时使用浏览器回执自带的商品身份。 */ async (_lid, _sku, page) => ({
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

// 需设置邮编时暂停填充并交给人工。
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

// 手动设邮编只让首个子项切到前台。
it('manual listing ZIP setup is foreground for the first child only', async () => {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    // 读取本次测试中的采集偏好。
    getItem: (k: string) => values.get(k),
    // 保存本次测试更新的采集偏好。
    setItem: (k: string, v: string) => values.set(k, v),
  });
  try {
    const { collectListingSources } = await import('./sourceCollection');
    mock.page.mockImplementation(/* 模拟按指定 ASIN 完成的页面读取。 */ async (asin) => ({ asin, html: 'page' }));
    mock.browser.mockImplementation(/* 构造与实际采集页身份一致的成功回执。 */ async (_lid, _sku, page) => ({
      asin: page.asin,
      status: 'captured',
      delivery_location: '10001',
      capture_id: page.asin,
    }));
    const signal = new AbortController().signal;
    const progress = vi.fn();
    await collectListingSources(
      [
        { platform_sku: 'one', listing_id: 'a', sku: 'red', asin: 'B000000001' },
        { platform_sku: 'two', listing_id: 'a', sku: 'blue', asin: 'B000000002' },
      ],
      signal,
      progress,
      true,
    );
    expect(mock.page.mock.calls[0]).toEqual([
      'B000000001',
      signal,
      'source',
      true,
      expect.any(Function),
      'US',
    ]);
    expect(mock.page.mock.calls[1]).toEqual([
      'B000000002',
      signal,
      'source',
      false,
      expect.any(Function),
      'US',
    ]);
    expect(mock.context).toHaveBeenCalledTimes(2);
    mock.page.mock.calls[0]![4]('verification');
    mock.page.mock.calls[1]![4]('location');
    expect(progress).toHaveBeenCalledWith(expect.stringContaining('B000000001 · Amazon 采集页正在等待人工验证'));
    expect(progress).toHaveBeenCalledWith(expect.stringContaining('B000000002 · 请在 Amazon 采集页确认配送邮编 10001'));
    expect(mock.capture).not.toHaveBeenCalled();
  } finally {
    vi.unstubAllGlobals();
  }
});

// 加拿大浏览器采集复用已存市场上下文。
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

// 缺少可选来源信息时检查默认行为。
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

// 报价币种不能覆盖加拿大站邮编判断。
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

// 商品页实际改到其他子项时，先独立核对新页，再通知调用方按服务端的去重清单继续。
it('verifies the replacement page and reloads the batch plan after Amazon switches ASIN', async () => {
  const { collectListingSources } = await import('./sourceCollection');
  vi.stubGlobal('localStorage', {getItem: () => null});
  const old = 'B0H4GLVB5T', actual = 'B0CDKN9FH1';
  const page = {asin:actual, source_url:'https://www.amazon.ca/dp/' + actual, html:'new variant'};
  mock.context.mockResolvedValue({marketplace:'CA',postal_code:'M5V 3L9'});
  mock.page.mockRejectedValueOnce(Object.assign(new Error('changed'), {name:'SourceItemError', replacementAsin:actual})).mockResolvedValueOnce(page);
  const signal = new AbortController().signal;
  await expect(collectListingSources([{platform_sku:'MYOLD',listing_id:'one',sku:old,asin:old}],
    signal, vi.fn(), false, 'job', undefined, {}, 'token', vi.fn())).rejects.toMatchObject({name:'SourcePlanChanged'});
  expect(mock.page.mock.calls.map(([asin]) => asin)).toEqual([old, actual]);
  expect(mock.replace).toHaveBeenCalledWith('one',old,actual,page,signal,{jobId:'job',platformSku:'MYOLD',token:'token'});
  expect(mock.browser).not.toHaveBeenCalled();
});

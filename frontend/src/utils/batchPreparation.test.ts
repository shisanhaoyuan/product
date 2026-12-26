// 多批次在本地采集前入队，分别返回采集回执；检查并发限制、已有任务复用及批次归属。
import { beforeEach, expect, it, vi } from 'vitest';
import type { GenerationJob, ListingDocument } from '../api/publishing';
import { generationResult, resumeBatchSources, runBatchPreparation, validationResult } from './batchPreparation';
import type { BatchPreparationResult } from './batchPreparation';

const mock = vi.hoisted(/* 预先创建各批次接口与采集函数替身。 */ () => ({
  generation: vi.fn(),
  generate: vi.fn(),
  read: vi.fn(),
  validate: vi.fn(),
  resumeSources: vi.fn(),
  sourceSession: vi.fn(),
  collect: vi.fn(),
  submit: vi.fn(),
}));
vi.mock('../api/publishing', /* 将发布 API 指向可控的模拟方法。 */ () => ({ publishingApi: mock }));
vi.mock('./sourceCollection', /* 将本地来源采集指向可观测的测试函数。 */ () => ({ collectListingSources: mock.collect }));

// 按批次 ID 构造独立的生成任务和初始状态。
function job(id: string, state: GenerationJob['state'] = 'queued'): GenerationJob {
  return {
    id: 'job-' + id,
    batch_id: id,
    revision: 3,
    state,
    message: state,
    report: {
      rows: {},
      source_targets: [{ listing_id: id, platform_sku: 'sku-' + id, sku: id, asin: 'B000000001' }],
    },
  };
}
// 构造带版本和对应 SKU 的批次文档。
function doc(): ListingDocument {
  return {
    revision: 7,
    rows: [{ platform_sku: 'sku-a' }, { platform_sku: 'sku-b' }],
    labels: { color: '颜色' },
    validation: {
      current: true,
      rows: {
        'sku-a': { valid: true, errors: [] },
        'sku-b': { valid: true, errors: [] },
      },
    },
  } as unknown as ListingDocument;
}
// 按批次 ID 记录回调结果以供断言。
function record() {
  const results = new Map<string, BatchPreparationResult>();
  return { results, /* 将本次进度写入所属批次的结果映射。 */ update: (result: BatchPreparationResult) => results.set(result.id, result) };
}
// 逐例重置模型配置、草稿及任务的初始响应。
beforeEach(() => {
  vi.resetAllMocks();
  mock.generation.mockResolvedValue({ ai: { configured: true }, job: null });
  mock.generate.mockImplementation(/* 以请求的批次身份返回新任务。 */ async (id: string) => job(id));
  mock.read.mockResolvedValue(doc());
  mock.validate.mockResolvedValue(doc());
  mock.sourceSession.mockResolvedValue({ completed: {} });
  mock.collect.mockResolvedValue({ 'sku-a': 'capture-a' });
  mock.resumeSources.mockImplementation(/* 恢复来源后返回相同批次对应的任务。 */ async (id: string) => job(id));
});

// 各批先入队，复用活动任务并按批次回传采集结果。
it('queues all batches before local capture, reuses an active job, and hands receipts to the correct batch', async () => {
  mock.generation.mockImplementation(/* 仅为指定批次提供可复用的活跃任务。 */ async (id: string) => ({
    ai: { configured: true },
    job: id === 'b' ? job('b', 'running') : null,
  }));
  mock.generate.mockImplementation(/* 令不同批次分别处于待采集和排队状态。 */ async (id: string) =>
    job(id, id === 'a' ? 'awaiting_sources' : 'queued'),
  );
  mock.collect.mockImplementation(/* 在本地采集前确认应创建的批次已经入队。 */ async () => {
    expect(mock.generate.mock.calls.map(/* 提取生成请求按序对应的批次 ID。 */ (call) => call[0])).toEqual(['a', 'c']);
    return { 'sku-a': 'capture-a' };
  });
  const { results, update } = record();
  await runBatchPreparation(['a', 'b', 'c', 'a'], 'generate', new AbortController().signal, update);
  expect(results.get('a')?.state).toBe('queued');
  expect(results.get('b')?.state).toBe('running');
  expect(results.get('c')?.state).toBe('queued');
  expect(mock.collect.mock.calls[0]![0]).toEqual(job('a').report.source_targets);
  expect(mock.resumeSources).toHaveBeenCalledWith('a', 'job-a', { 'sku-a': 'capture-a' }, expect.any(String), {});
  expect(mock.submit).not.toHaveBeenCalled();
});

it('only hands off the waiting job after the ready rows have finished', async () => {
  const { results, update } = record();
  const signal = new AbortController().signal;
  const busy = job('b', 'awaiting_sources');
  busy.report.source_busy = true;
  await resumeBatchSources([{ id: 'a', job: job('a', 'running') }, { id: 'b', job: busy }], signal, update);
  expect(mock.collect).not.toHaveBeenCalled();
  await resumeBatchSources([{ id: 'a', job: job('a', 'awaiting_sources') }], signal, update);
  expect(mock.collect).toHaveBeenCalledTimes(1);
  expect(results.get('a')?.state).toBe('queued');
});

it('starts selected batches with Gemini and skips a batch already running GPT', async () => {
  const running = job('b', 'running');
  running.report.ai_channel = 'gpt';
  mock.generation.mockImplementation(async (id: string) => ({
    ai: { configured: true },
    channels: [{ channel: 'gemini', configured: true, model: 'gemini-4-neon' }],
    job: id === 'b' ? running : null,
  }));
  const { results, update } = record();
  await runBatchPreparation(['a', 'b', 'c'], 'generate', new AbortController().signal, update, 'gemini');
  expect(mock.generate.mock.calls).toEqual([['a', 'gemini'], ['c', 'gemini']]);
  expect(results.get('b')?.state).toBe('skipped');
});

// 两个批次并行，其余等待调度。
it('limits concurrent batch requests to two while enqueuing the rest', async () => {
  let active = 0,
    peak = 0;
  const pending: (/* 声明测试保存的通知函数签名，供用例控制异步推进。 */ () => void)[] = [];
  mock.generation.mockImplementation(
    // 暂停返回以观察同时运行的批次数。
    () =>
      new Promise(/* 增加在途计数并记录峰值。 */ (resolve) => {
        active++;
        peak = Math.max(peak, active);
        pending.push(/* 由测试主动恢复一个请求并释放其在途计数。 */ () => {
          active--;
          resolve({ ai: { configured: true }, job: null });
        });
      }),
  );
  const running = runBatchPreparation(
    ['a', 'b', 'c', 'd', 'e'],
    'generate',
    new AbortController().signal,
    vi.fn(),
  );
  await vi.waitFor(/* 等两个并行请求都占用槽位。 */ () => expect(pending).toHaveLength(2));
  for (let i = 0; i < 5; i++) {
    await vi.waitFor(/* 等待下一项确实获得可调用的完成回调。 */ () => expect(pending[i]).toBeTypeOf('function'));
    pending[i]!();
  }
  await running;
  expect(peak).toBe(2);
  expect(mock.generate).toHaveBeenCalledTimes(5);
});

// 校验错误归回所属 SKU，中文说明缺失字段。
it('keeps validation failures attached to their SKU and explains missing fields in Chinese', async () => {
  const invalid = doc();
  invalid.validation.rows!['sku-b'] = {
    valid: false,
    errors: [{ path: 'visible.color', message: '请填写颜色' }],
  };
  mock.validate.mockImplementation(/* 给两个批次分别返回通过和失败的草稿报告。 */ async (id: string) => (id === 'a' ? doc() : invalid));
  const { results, update } = record();
  await runBatchPreparation(['a', 'b'], 'validate', new AbortController().signal, update);
  expect(results.get('a')?.state).toBe('complete');
  expect(results.get('b')).toMatchObject({
    state: 'review',
    message: '审核未通过：1 / 2 个 SKU 通过',
    errors: ['sku-b · 颜色：请填写颜色'],
  });
  expect(mock.validate).toHaveBeenCalledWith('a', 7);
  expect(mock.generate).not.toHaveBeenCalled();
  expect(mock.submit).not.toHaveBeenCalled();
});

// 加拿大官方字段有时出现在 Orderable 中。两个来源的同一字段错误共用一个编辑入口。
it('groups Canadian description errors and links to the exact child on its source marketplace', () => {
  const draft = doc();
  draft.marketplace = 'CA';
  draft.labels.shortDescription = '商品描述';
  draft.rows[1]!.listing_id = 'family';
  draft.basis = { items: [{ listing_id: 'family', source: 'Amazon_CA', variants: [
    { platform_sku: 'sku-a', asin: 'B000000001' }, { platform_sku: 'sku-b', asin: 'B000000002' },
  ] }] } as ListingDocument['basis'];
  draft.validation.rows!['sku-b'] = {valid:false, errors:[
    {path:'MPItem.0.Orderable.shortDescription', message:'商品描述不能为空'},
    {path:'visible.shortDescription', message:'商品描述不能为空'},
    {path:'visible.shortDescription', message:'请填写英文内容'},
  ]};
  const problem = validationResult('batch', draft).problems![0]!;
  expect(problem.sourceUrl).toBe('https://www.amazon.ca/dp/B000000002');
  expect(problem.catalogPath).toBe('/amazon-canada-product/family');
  expect(problem.fields).toEqual([{path:'visible.shortDescription', label:'商品描述',
    messages:['商品描述不能为空', '请填写英文内容']}]);
  draft.basis.items[0]!.variants.push({...draft.basis.items[0]!.variants[1]!, asin:'B000000003'});
  expect(validationResult('batch', draft).problems![0]!.sourceUrl).toBe('');
});

// 生成中跳过校验，未准备的批次各自报错。
it('skips generating batches during validation and reports unprepared batches individually', async () => {
  mock.generation.mockImplementation(/* 模拟模型未配置且部分批次仍在生成。 */ async (id: string) => ({
    ai: { configured: false },
    job: id === 'a' ? job('a', 'running') : null,
  }));
  mock.read.mockImplementation(/* 让一个批次尚无可校验草稿。 */ async (id: string) => (id === 'b' ? null : doc()));
  const { results, update } = record();
  await runBatchPreparation(['a', 'b', 'c'], 'validate', new AbortController().signal, update);
  expect(results.get('a')?.state).toBe('skipped');
  expect(results.get('b')?.message).toContain('尚未填写');
  expect(results.get('c')?.state).toBe('complete');
  expect(mock.validate).toHaveBeenCalledTimes(1);
});

// 网关结果未知时停止后续操作且不重放写请求。
it('stops later requests after an unknown gateway outcome and never replays a write', async () => {
  mock.generate.mockRejectedValue(Object.assign(new Error('结果未知'), { status: 504 }));
  const { results, update } = record();
  await runBatchPreparation(['a', 'b', 'c', 'd'], 'generate', new AbortController().signal, update);
  expect(mock.generate.mock.calls.map(/* 核对实际进入校验的批次 ID。 */ (call) => call[0])).toEqual(['a', 'b']);
  expect(results.get('c')?.state).toBe('skipped');
  expect(results.get('d')?.state).toBe('skipped');
});

// 取消采集后保留等待任务，不提交旧回执。
it('preserves source-waiting jobs when collection is cancelled and does not send stale receipts', async () => {
  const controller = new AbortController();
  mock.generate.mockImplementation(/* 让已受理的任务等待来源回执。 */ async (id: string) => job(id, 'awaiting_sources'));
  mock.collect.mockImplementation(/* 在采集返回前触发取消以检验旧回执不会提交。 */ async () => {
    controller.abort();
    return {};
  });
  const { results, update } = record();
  await runBatchPreparation(['a', 'b'], 'generate', controller.signal, update);
  expect(mock.generate).toHaveBeenCalledTimes(2);
  expect(mock.collect).toHaveBeenCalledTimes(1);
  expect(mock.resumeSources).not.toHaveBeenCalled();
  expect(results.get('a')?.state).toBe('awaiting_sources');
  expect(results.get('b')?.message).toContain('打开批次继续');
});

// 队列满时已接纳任务仍可继续采集。
it('continues collection for accepted jobs when the remaining queue is full', async () => {
  mock.generate.mockImplementation(/* 保留已受理批次，令后续批次收到队列满反馈。 */ async (id: string) => {
    if (id === 'a') return job(id, 'awaiting_sources');
    throw Object.assign(new Error('队列已满'), { status: 429 });
  });
  const { results, update } = record();
  await runBatchPreparation(['a', 'b', 'c'], 'generate', new AbortController().signal, update);
  expect(results.get('c')?.state).toBe('skipped');
  expect(mock.collect).toHaveBeenCalledTimes(1);
  expect(mock.resumeSources).toHaveBeenCalledWith('a', 'job-a', { 'sku-a': 'capture-a' }, expect.any(String), {});
  expect(results.get('a')?.state).toBe('queued');
});

// 展示 AI 完成后的问题并阻止未配置的生成。
it('shows AI completion issues and refuses to start unconfigured generation', async () => {
  const complete = job('a', 'complete');
  complete.report.rows = {
    SKU: { state: 'review', issues: [{ path: 'color', message: '缺少颜色' }], fields: {} },
  };
  expect(generationResult('a', complete)).toMatchObject({
    state: 'review',
    errors: ['SKU：缺少颜色'],
  });
  mock.generation.mockResolvedValue({ ai: { configured: false }, job: null });
  const { results, update } = record();
  await runBatchPreparation(['a'], 'generate', new AbortController().signal, update);
  expect(results.get('a')?.message).toContain('尚未配置 AI');
  expect(mock.generate).not.toHaveBeenCalled();
});

// 其他页面持有该任务时，本页只显示服务端提示，不发商品采集或恢复请求。
it('does not start the browser when another device owns collection', async () => {
  mock.generate.mockResolvedValue(job('a', 'awaiting_sources'));
  mock.sourceSession.mockRejectedValue(new Error('另一页面正在采集'));
  const { results, update } = record();
  await runBatchPreparation(['a'], 'generate', new AbortController().signal, update);
  expect(results.get('a')?.message).toContain('另一页面正在采集');
  expect(mock.collect).not.toHaveBeenCalled();
  expect(mock.resumeSources).not.toHaveBeenCalled();
});

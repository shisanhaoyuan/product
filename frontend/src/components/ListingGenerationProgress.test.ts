import { createSSRApp } from 'vue';
import { renderToString } from '@vue/server-renderer';
import { expect, it } from 'vitest';
import type { GenerationJob } from '../api/publishing';
import ListingGenerationProgress from './ListingGenerationProgress.vue';

// 同一 SKU 同时出现于本地和服务端进度时只能计一次。
// 中断的旧任务需区分已有计数与未知进度。
function render(report: object, state = 'running', localSources = new Set<string>()) {
  const job = { state, report } as GenerationJob;
  return renderToString(
    createSSRApp(ListingGenerationProgress, { job, rowCount: 4, localSources }),
  );
}

it('counts each source once and keeps unfinished concurrent fills separate', async () => {
  const html = await render(
    {
      collected_sources: { a: 'receipt' },
      rows: { a: { state: 'review', collection: {} }, b: { state: 'running', collection: {} } },
    },
    'running',
    new Set(['a', 'c']),
  );
  expect(html).toContain('已处理 3 / 4 个 SKU · 75%');
  expect(html).toContain('已处理 1 / 4 个 SKU · 25%');
});

it('retains stopped progress and identifies historical missing counts', async () => {
  const partial = await render({ collected_sources: { a: 'receipt' } }, 'interrupted');
  expect(partial).toContain('已处理 1 / 4 个 SKU · 25%');
  expect(partial).toContain('已处理 0 / 4 个 SKU · 0%');
  expect(await render({ source_targets: [{}] }, 'interrupted')).toContain('历史进度未记录');
});

it('counts reused catalog data before AI filling starts', async () => {
  const html = await render({ total: 1, rows: { a: { state: 'pending', source_collection: { method: 'catalog' } } } }, 'queued');
  expect(html).toContain('已处理 1 / 1 个 SKU · 100%');
  expect(html).toContain('已处理 0 / 1 个 SKU · 0%');
});

it('shows the temporary fallback provider and clears the notice after returning', async () => {
  const job = {
    id: 'job', batch_id: 'batch', revision: 1, state: 'running', message: '',
    report: { total: 2, rows: {}, usage: [{ channel: 'gpt', model: 'gpt-6-astra', fallback_from: 'gemini' }] },
  } as unknown as GenerationJob;
  const html = () => renderToString(createSSRApp(ListingGenerationProgress, {
    job, rowCount: 2, localSources: new Set<string>(),
  }));
  expect(await html()).toContain('首选 Gemini 密钥超时，当前临时使用 GPT');
  job.report.usage = [{ channel: 'gemini', model: 'gemini-4-neon', fallback_from: '' }];
  expect(await html()).not.toContain('首选 Gemini 密钥超时');
});

it('shows active validation separately without counting it as finished', async () => {
  const report = { rows: {
    a: { state: 'running', preparation_state: 'validating' },
    b: { state: 'running', preparation_state: 'collecting' },
    c: { state: 'complete', preparation_state: 'ready' },
  } };
  const html = await render(report);
  expect(html).toContain('校验中 1 个');
  expect(html).toContain('资料准备中 1 个');
  expect(html).toContain('已处理 1 / 4 个 SKU · 25%');
  expect(await render(report, 'interrupted')).not.toContain('校验中 1 个');
});

it('keeps finished validation rows in completed progress and out of active workers', async () => {
  const rows: Record<string, object> = {};
  for (let i = 0; i < 105; i++) rows[`done-${i}`] = { state: 'complete', preparation_state: 'validating' };
  for (let i = 0; i < 79; i++) rows[`live-${i}`] = { state: 'running', preparation_state: 'generating' };
  rows.pending = { state: 'pending', preparation_state: 'generating' };
  const html = await render({ total: 544, rows });
  expect(html).toContain('生成中 79 个');
  expect(html).not.toContain('校验中 105 个');
  expect(html).toContain('已处理 105 / 544 个 SKU');
  expect(html).toContain('已处理 105 个，等待批次最终校验（不占工作位）');
});


it('counts recovered SKU checkpoints once and separates the remaining workload', async () => {
  const rows = Object.fromEntries(Array.from({ length: 155 }, (_, i) =>
    [String(i), { state: i < 35 ? 'complete' : i < 136 ? 'review' : 'pending' }]));
  const html = await render({ total: 155, retained: 136, recovered: 127, rows }, 'queued');
  expect(html).toContain('续传时保留 136 个 SKU（含历史恢复 127 个），本轮仅处理 19 个');
  expect(html).toContain('已处理 136 / 155 个 SKU · 87%');
});

it('shows only the source bar after collecting without AI', async () => {
  const html = await render({ source_mode: 'collect', total: 1, rows: { sku: { state: 'pending', source_collection: {} } } }, 'complete');
  expect(html).toContain('已处理 1 / 1 个 SKU');
  expect(html).not.toContain('AI 填充');
});

// 同一 SKU 同时出现于本地和服务端进度时只能计一次。
// 中断的旧任务需区分已有计数与未知进度。
import { renderToString } from '@vue/server-renderer';
import { createSSRApp } from 'vue';
import { expect, it } from 'vitest';
import type { GenerationJob } from '../api/publishing';
import ListingGenerationProgress from './ListingGenerationProgress.vue';

// 以指定任务状态及报告渲染采集和填充进度。
function render(report: object, state = 'running', localSources = new Set<string>()) {
  const job = { state, report } as GenerationJob;
  return renderToString(
    createSSRApp(ListingGenerationProgress, { job, rowCount: 4, localSources }),
  );
}

// 来源只计一次，多个未完成的填充各自统计。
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

// 保留已停止任务的进度并标出旧记录缺失的计数。
it('retains stopped progress and identifies historical missing counts', async () => {
  const partial = await render({ collected_sources: { a: 'receipt' } }, 'interrupted');
  expect(partial).toContain('已处理 1 / 4 个 SKU · 25%');
  expect(partial).toContain('已处理 0 / 4 个 SKU · 0%');
  expect(await render({ source_targets: [{}] }, 'interrupted')).toContain('历史进度未记录');
});

// 库内资料全部就绪时来源进度已满，等待生成的行不增加 AI 进度。
it('counts reused catalog data before AI filling starts', async () => {
  const html = await render({ total: 1, rows: { a: { state: 'pending', source_collection: { method: 'catalog' } } } }, 'queued');
  expect(html).toContain('已处理 1 / 1 个 SKU · 100%');
  expect(html).toContain('已处理 0 / 1 个 SKU · 0%');
});

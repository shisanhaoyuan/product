import { renderToString } from '@vue/server-renderer';
import { createSSRApp } from 'vue';
import { expect, it } from 'vitest';
import type { GenerationJob } from '../api/publishing';
import ListingGenerationProgress from './ListingGenerationProgress.vue';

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

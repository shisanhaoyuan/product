import { createSSRApp, ref } from 'vue';
import { renderToString } from '@vue/server-renderer';
import { expect, it, vi } from 'vitest';
import ListingModelPicker from './ListingModelPicker.vue';
import type { AIModelOption } from '../api/publishing';

const fixture = vi.hoisted(() => ({ state: 'ready', channels: [] as AIModelOption[] }));
vi.mock('../composables/useAIUsage', () => ({
  useAIUsage: () => ({ state: ref(fixture.state), channels: ref(fixture.channels) }),
}));

it('shows live per-key and aggregate usage in both selectable model cards', async () => {
  fixture.channels = [{
    channel: 'gemini', label: 'Gemini', model: 'gemini-4-neon', configured: true,
    key_count: 4, key_parallel: 10, total_parallel: 40,
    usage: { active: 7, available: 23, waiting: 2, cooling: 1, per_key: [
      { number: 1, active: 7, capacity: 10, cooling: false },
      { number: 2, active: 0, capacity: 10, cooling: true, cooldown_reason: 'timeout' },
    ] },
  }];
  const render = () => renderToString(createSSRApp(ListingModelPicker, { channels: fixture.channels }));
  let html = await render();
  expect(html).toContain('每个登录账号最多同时使用 15 个 AI 请求');
  expect(html).toContain('GPT 与 Gemini、所有批次合并计算');
  for (const text of ['使用中 7/40', '空闲 23', '等待 2', '冷却 1', '通道 1：7/10', '通道 2：0/10（超时冷却）'])
    expect(html).toContain(text);
  const keys = fixture.channels[0].usage!.per_key;
  keys[0].timeout_streak = 2;
  keys[1].cooldown_seconds = 24;
  html = await render();
  expect(html).toContain('通道 1：7/10（连续超时 2 次）');
  expect(html).toContain('通道 2：0/10（超时冷却 24 秒）');
  Object.assign(keys[1], { cooling: false, recovery: 'pending' });
  expect(await render()).toContain('等待试探');
  keys[1].recovery = 'probing';
  expect(await render()).toContain('恢复试探中');
  fixture.state = 'error';
  html = await render();
  expect(html).toContain('占用暂不可用');
  expect(html).not.toContain('使用中 7/40');
});

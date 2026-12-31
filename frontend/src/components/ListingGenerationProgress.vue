<script setup lang="ts">
// 两条进度均以 SKU 为单位。
// 采集看回执，填充看行是否结束，失败与待复核也属于已处理。
import { computed } from 'vue';
import type { GenerationJob } from '../api/publishing';

const props = defineProps<{
  job: GenerationJob | null;
  rowCount: number;
  localSources: Set<string>;
}>();
const fallbackNotice = computed(() => {
  const usage = props.job?.report.usage || [];
  const latest = usage.at(-1);
  if (!latest?.fallback_from || !latest.channel) return '';
  const labels: Record<string, string> = { gpt: 'GPT', gemini: 'Gemini' };
  return `首选 ${labels[latest.fallback_from] || latest.fallback_from} 密钥超时，当前临时使用 ${labels[latest.channel] || latest.channel}；下次请求会优先使用可用的首选通道。`;
});
const activeStages = computed(() => {
  if (props.job?.state !== 'running') return [];
  const rows = Object.values(props.job.report.rows || {});
  return [ ['collecting', '资料准备'], ['generating', '生成'], ['validating', '校验'], ['repairing', '修复'] ]
    .map(([stage, label]) => ({ label, count: rows.filter(row => row.state === 'running' && row.preparation_state === stage).length }))
    .filter(stage => stage.count > 0);
});
const awaitingValidation = computed(() => Object.values(props.job?.report.rows || {}).filter(row =>
  row.state === 'complete' && ['awaiting_validation', 'validating'].includes(row.preparation_state || ''),
).length);
const continuation = computed(() => {
  const job = props.job;
  if (!job || job.state === 'complete' || job.report.source_mode === 'collect') return '';
  const retained = job.report.retained ?? 0;
  const recovered = job.report.recovered ?? 0;
  if (!retained) return '';
  const remaining = Math.max(0, (job.report.total ?? props.rowCount) - retained);
  return '续传时保留 ' + retained + ' 个 SKU' + (recovered ? '（含历史恢复 ' + recovered + ' 个）' : '') +
    (remaining ? '，本轮仅处理 ' + remaining + ' 个' : '，仅执行最终校验');
});
// 按任务回报分别计算采集和填充进度，并兼容缺少计数的历史任务。
const bars = computed(() => {
  const report = props.job?.report;
  const total = report?.total ?? props.rowCount;
  const rows = Object.entries(report?.rows ?? {});
  // 浏览器和服务器可能同时报告同一 SKU，先取并集再计数，刷新页面也能恢复已记录的进度。
  const targets = report?.source_targets && new Set(report.source_targets.map(target => target.platform_sku));
  const sources = new Set([
    ...[...props.localSources].filter(sku => !targets || targets.has(sku)),
    ...Object.keys(report?.collected_sources ?? {}),
    ...Object.keys(report?.source_capture_ids ?? {}),
  ]);
  for (const [sku, row] of rows) {
    if (row.source_collection || row.collection || row.state === 'skipped') sources.add(sku);
  }
  const terminal = rows.filter(/* 完成、待复核、失败和跳过都算已结束填充。 */ ([, row]) =>
    ['complete', 'review', 'failed', 'skipped'].includes(row.state),
  );
  // 旧任务中断时可能只记了目标清单，缺少回执的情况下无法还原当时的完成数。
  const unknown =
    !!report?.source_targets?.length &&
    !report.collected_sources &&
    !report.source_capture_ids &&
    !sources.size &&
    ['interrupted', 'failed'].includes(props.job?.state ?? '');
  return [
    { label: '来源资料', done: Math.min(sources.size, total), total, unknown },
    ...(report?.source_mode === 'collect' ? [] : [{ label: 'AI 填充', done: Math.min(terminal.length, total), total, unknown: false }]),
  ];
});
</script>

<template>
  <div class="generation-progress">
    <p v-if="continuation" class="retained">{{ continuation }}</p>
    <div v-if="activeStages.length" class="counts" aria-label="当前处理阶段">
      <span v-for="stage in activeStages" :key="stage.label">{{ stage.label }}中 {{ stage.count }} 个</span>
    </div>
    <p v-if="awaitingValidation" class="validation-wait">已处理 {{ awaitingValidation }} 个，等待批次最终校验（不占工作位）</p>
    <p v-if="fallbackNotice" class="fallback-notice" role="status">{{ fallbackNotice }}</p>
    <div v-for="bar in bars" :key="bar.label" class="stage">
      <div class="counts">
        <strong>{{ bar.label }}</strong>
        <span v-if="bar.unknown">历史进度未记录</span>
        <span v-else
          >已处理 {{ bar.done }} / {{ bar.total }} 个 SKU ·
          {{ bar.total ? Math.floor((100 * bar.done) / bar.total) : 0 }}%</span
        >
      </div>
      <div v-if="bar.unknown" class="track" aria-hidden="true"></div>
      <progress v-else :aria-label="bar.label" :value="bar.done" :max="bar.total || 1"></progress>
    </div>
  </div>
</template>

<style scoped>
.generation-progress {
  display: grid;
  gap: 12px;
  margin: 14px 0;
}
.retained { margin: 0; color: #127057; font-weight: 500; }
.counts {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 4px 12px;
  font-size: 13px;
}
.counts span {
  font-variant-numeric: tabular-nums;
}
.fallback-notice { margin: 0; padding: 8px 10px; border-radius: 7px; background: #fff5df; color: #805b15; font-size: 12px; }
progress,
.track {
  display: block;
  appearance: none;
  width: 100%;
  height: 8px;
  margin-top: 5px;
  border: 0;
  border-radius: 8px;
  overflow: hidden;
  background: #e2eee7;
  color: #26935c;
}
progress::-webkit-progress-bar {
  background: #e2eee7;
}
progress::-webkit-progress-value {
  background: #26935c;
}
progress::-moz-progress-bar {
  background: #26935c;
}
</style>

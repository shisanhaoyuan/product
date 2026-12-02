<script setup lang="ts">
import { computed } from 'vue';
import type { GenerationJob } from '../api/publishing';

const props = defineProps<{
  job: GenerationJob | null;
  rowCount: number;
  localSources: Set<string>;
}>();
const bars = computed(() => {
  const report = props.job?.report;
  const total = report?.total ?? props.rowCount;
  const rows = Object.entries(report?.rows ?? {});
  const sources = new Set([
    ...props.localSources,
    ...Object.keys(report?.collected_sources ?? {}),
    ...Object.keys(report?.source_capture_ids ?? {}),
  ]);
  for (const [sku, row] of rows) {
    if (row.source_collection || row.collection || row.state === 'skipped') sources.add(sku);
  }
  const terminal = rows.filter(([, row]) =>
    ['complete', 'review', 'failed', 'skipped'].includes(row.state),
  );
  const unknown =
    !!report?.source_targets?.length &&
    !report.collected_sources &&
    !report.source_capture_ids &&
    !sources.size &&
    ['interrupted', 'failed'].includes(props.job?.state ?? '');
  return [
    { label: '来源资料', done: Math.min(sources.size, total), total, unknown },
    { label: 'AI 填充', done: Math.min(terminal.length, total), total, unknown: false },
  ];
});
</script>

<template>
  <div class="generation-progress">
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

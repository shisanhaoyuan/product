<script setup lang="ts">
import type { BatchGenerationProgress } from '../api/prelisting';

defineProps<{
  progress?: BatchGenerationProgress;
  count: number;
  loaded: boolean;
  unavailable: boolean;
}>();
const labels = { awaiting_sources: '等待或正在补采', queued: '已排队', running: '生成中',
  complete: '生成结束', failed: '生成失败', interrupted: '已中断' };
const stages = [{ key: 'sources', label: '来源资料' }, { key: 'filled', label: 'AI 填充' }] as const;
</script>

<template>
  <template v-if="progress">
    <small>{{ progress.collect_only && progress.state === 'complete' ? '采集结束' : labels[progress.state] }}</small>
    <label v-for="stage in progress.collect_only ? stages.slice(0, 1) : stages" :key="stage.key">
      {{ stage.label }}
      <progress :max="progress.total || count || 1" :value="progress[stage.key] ?? undefined"></progress>
      <span>{{ progress[stage.key] === null ? '历史计数缺失' : (progress[stage.key] + ' / ' + (progress.total ?? count)) }}</span>
    </label>
    <small v-if="unavailable">进度更新中断，正在重试</small>
  </template>
  <small v-else>{{ unavailable ? '进度暂不可用' : loaded ? '尚未生成' : '读取中…' }}</small>
</template>

<style scoped>
label { display: grid; grid-template-columns: 4em minmax(48px, 1fr) auto; gap: 6px; align-items: center; font-size: 12px; white-space: nowrap; }
progress { width: 100%; height: 7px; accent-color: #238250; }
</style>

<script setup lang="ts">
import { ref, watch } from 'vue';
import { publishingApi, type ImageDiagnostics } from '../api/publishing';
import { errorMessage } from '../utils/display';

const props = defineProps<{ bid: string; sku: string; revision: number; disabled: boolean; previewUrl: string }>();
const report = ref<ImageDiagnostics>();
const busy = ref(false);
const error = ref('');
let requestId = 0;
watch(() => [props.bid, props.sku, props.revision, props.previewUrl], () => {
  requestId++;
  report.value = undefined;
  error.value = '';
  busy.value = false;
});
async function check() {
  const id = ++requestId;
  busy.value = true;
  error.value = '';
  report.value = undefined;
  try {
    const result = await publishingApi.imageDiagnostics(props.bid, props.sku);
    if (id === requestId) {
      if (result.revision !== props.revision) error.value = '资料已变化，请刷新后重新检查图片。';
      else report.value = result;
    }
  } catch (e) {
    if (id === requestId) error.value = errorMessage(e);
  } finally {
    if (id === requestId) busy.value = false;
  }
}
</script>

<template>
  <div class="listing-image-diagnostics">
    <div class="actions">
      <button class="btn" :disabled="disabled || busy" @click="check">
        {{ busy ? '正在检查公网图片…' : '检查刊登图片' }}
      </button>
      <small class="muted">检查最近一次实际提交的主图、附图和色板图。下载检查通过不代表沃尔玛审核通过。</small>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="report" aria-live="polite">
      <p v-if="report.submission" class="image-check-note">
        提交时间：{{ new Date(report.submission.submitted_at).toLocaleString() }} ·
        Feed ID：{{ report.submission.feed_id || '尚未取得' }}<br />
        本次下载检查：{{ report.submitted_summary.passed }} / {{ report.submitted_summary.total }} 张通过 ·
        检查时间：{{ new Date(report.checked_at).toLocaleString() }}<br />
        本次检查不会修改平台审核结果。全部通过仍被退回时，需核对提交时的图片访问日志。
      </p>
      <p v-if="report.error" role="alert">{{ report.error }}</p>
      <p v-if="report.changed_since_submission" class="image-check-note">
        当前主图与最近一次提交的主图链接不同；页面预览不能代表旧提交使用的图片。
      </p>
      <article v-for="check in report.checks" :key="check.label" :class="['image-check', { passed: check.ok }]">
        <strong>{{ check.label }} · {{ check.ok ? '下载检查通过（非平台审核）' : check.pending ? '尚未启用' : '检查异常' }}</strong>
        <p>{{ check.message }}</p>
        <small v-if="check.head_status || check.get_status">HEAD：{{ check.head_status ?? '未返回' }} · GET：{{ check.get_status ?? '未返回' }} · </small>
        <small v-if="check.width">{{ check.width }} × {{ check.height }} · {{ check.format }} {{ check.mode }} · {{ Math.ceil((check.bytes || 0) / 1024) }} KB</small>
        <small v-if="check.download_ms != null"> · {{ check.content_type }} · 本机下载 {{ (check.download_ms / 1000).toFixed(2) }} 秒</small>
        <a v-if="check.url.startsWith('https://')" :href="check.url" target="_blank" rel="noopener noreferrer">{{ check.url }}</a>
      </article>
    </div>
  </div>
</template>

<style scoped>
.listing-image-diagnostics { margin: 12px 0; }
.image-check { margin-top: 10px; padding: 14px 16px; border: 1px solid #ecd8c0; background: #fffaf3; border-radius: 12px; }
.image-check.passed { border-color: #c6e2d5; background: #f0f8f4; }
.image-check p, .image-check-note { margin: 8px 0; }
.image-check a { display: block; margin-top: 8px; overflow-wrap: anywhere; font-size: 12px; }
</style>

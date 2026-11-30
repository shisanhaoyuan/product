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
      if (result.revision !== props.revision) error.value = '资料已变化，请刷新后重新检查主图。';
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
        {{ busy ? '正在检查公网图片…' : '检查刊登主图' }}
      </button>
      <small class="muted">检查实际提交链接的无登录访问情况。页面预览可见不代表沃尔玛可以下载。</small>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="report" aria-live="polite">
      <p v-if="report.error" role="alert">{{ report.error }}</p>
      <p v-if="report.changed_since_submission" class="image-check-note">
        当前主图与最近一次提交的主图链接不同；页面预览不能代表旧提交使用的图片。
      </p>
      <article v-for="check in report.checks" :key="check.label" :class="['image-check', { passed: check.ok }]">
        <strong>{{ check.label }} · {{ check.ok ? '本次检查通过' : check.pending ? '尚未启用' : '检查异常' }}</strong>
        <p>{{ check.message }}</p>
        <small v-if="check.width">{{ check.width }} × {{ check.height }} · {{ check.format }} · {{ Math.ceil((check.bytes || 0) / 1024) }} KB</small>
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

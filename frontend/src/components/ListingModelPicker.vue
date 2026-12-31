<script setup lang="ts">
import { computed, ref, useId } from 'vue';
import type { AIChannel, AIModelOption } from '../api/publishing';
import { useAIUsage } from '../composables/useAIUsage';

const props = defineProps<{ channels: AIModelOption[]; disabled?: boolean; compact?: boolean }>();
const model = defineModel<AIChannel>();
type KeyUsage = NonNullable<AIModelOption['usage']>['per_key'][number];
function keyStatus(key: KeyUsage) {
  if (key.cooling) {
    const reason = key.cooldown_reason === 'timeout' ? '超时冷却' : '冷却中';
    return `（${reason}${key.cooldown_seconds ? ' ' + key.cooldown_seconds + ' 秒' : ''}）`;
  }
  if (key.recovery === 'probing') return '（恢复试探中）';
  if (key.recovery === 'pending') return '（等待试探）';
  return key.timeout_streak ? `（连续超时 ${key.timeout_streak} 次）` : '';
}
const name = useId();
const expanded = ref(false);
const usage = useAIUsage();
const options = computed(() => props.channels.map(option =>
  usage.channels.value.find(current => current.channel === option.channel) || option));
</script>

<template>
  <fieldset class="model-picker" :class="{ compact: compact && !expanded }">
    <legend>填充模型</legend>
    <div class="model-options">
      <label v-for="option in options" :key="option.channel" class="model-option">
        <input v-model="model" type="radio" :name="name" :value="option.channel" :disabled="disabled || !option.configured" />
        <span class="model-card">
          <strong>{{ option.label }}</strong>
          <small v-if="!compact || expanded">{{ option.model }}</small>
          <small v-if="!option.configured">未配置</small>
          <template v-else>
            <small v-if="!compact || expanded">{{ option.key_count }} 个密钥 · 每个 {{ option.key_parallel }} 并发</small>
            <span v-if="usage.state.value === 'ready' && option.usage" class="usage">
              <b :class="{ full: !option.usage.available }">使用中 {{ option.usage.active }}/{{ option.total_parallel }}</b>
              <small v-if="compact && !expanded && (option.usage.waiting || option.usage.cooling)">排队 {{ option.usage.waiting }} · 冷却 {{ option.usage.cooling }}</small>
              <small v-else-if="!compact || expanded">空闲 {{ option.usage.available }} · 等待 {{ option.usage.waiting }} · 冷却 {{ option.usage.cooling }} 个密钥</small>
              <span v-if="!compact || expanded" class="key-usage">
                <small v-for="key in option.usage.per_key" :key="key.number">
                  通道 {{ key.number }}：{{ key.active }}/{{ key.capacity }}{{ keyStatus(key) }}
                </small>
              </span>
            </span>
            <small v-else>{{ usage.state.value === 'error' ? '占用暂不可用，稍后自动刷新' : '正在获取占用…' }}</small>
          </template>
        </span>
      </label>
      <button v-if="compact" class="usage-toggle" type="button" :aria-expanded="expanded" @click="expanded = !expanded">
        {{ expanded ? '收起通道' : '通道详情' }}
      </button>
    </div>
    <p v-if="!compact || expanded" class="usage-hint">每个登录账号最多同时使用 15 个 AI 请求，GPT 与 Gemini、所有批次合并计算，超出后排队。占用为全员请求数，每 5 秒刷新；采集、校验和保存不占 AI 通道。</p>
  </fieldset>
</template>

<style scoped>
.model-picker {
  border: 0;
  min-width: 0;
  margin: 0;
  padding: 0;
}
.model-picker legend {
  color: #405c74;
  font-size: 12px;
  font-weight: 600;
  margin-bottom: 5px;
  padding: 0;
}
.model-options {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.model-option {
  position: relative;
  display: block;
  cursor: pointer;
}
.model-option input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
}
.model-card {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 3px 6px;
  padding: 6px 9px;
  background: #fff;
  border: 1px solid #c9d8e5;
  border-radius: 7px;
  color: #29455e;
  font-size: 13px;
}
.model-card small {
  color: #526c83;
  font-size: 11px;
  overflow-wrap: anywhere;
}
.usage { display: flex; flex-direction: column; gap: 4px; flex-basis: 100%; }
.compact legend { position: absolute; clip-path: inset(50%); }
.compact .usage { flex-basis: auto; flex-direction: row; align-items: baseline; }
.compact .model-card { padding: 8px 10px; }
.usage-toggle { border: 0; cursor: pointer; color: #426783; background: transparent; font-size: 13px; }
.usage-toggle:hover { text-decoration: underline; }
.usage b { color: #23724a; font-size: 13px; }
.usage b.full { color: #99601b; }
.key-usage { display: flex; flex-wrap: wrap; gap: 3px 10px; }
.usage-hint { margin: 5px 0 0; color: #526c83; font-size: 11px; }
input:not(:disabled) + .model-card:hover,
input:checked + .model-card {
  background: #eaf3ff;
  border-color: #4375ad;
}
input:checked + .model-card {
  box-shadow: inset 0 0 0 1px #4375ad;
}
input:focus-visible + .model-card {
  outline: 2px solid #4375ad;
  outline-offset: 2px;
}
input:disabled:not(:checked) + .model-card {
  opacity: .65;
  cursor: default;
}
</style>

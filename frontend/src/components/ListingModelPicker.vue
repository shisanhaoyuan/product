<script setup lang="ts">
import { computed, useId } from 'vue';
import type { AIChannel, AIModelOption } from '../api/publishing';
import { useAIUsage } from '../composables/useAIUsage';

const props = defineProps<{ channels: AIModelOption[]; disabled?: boolean }>();
const model = defineModel<AIChannel>();
const name = useId();
const usage = useAIUsage();
const options = computed(() => props.channels.map(option =>
  usage.channels.value.find(current => current.channel === option.channel) || option));
</script>

<template>
  <fieldset class="model-picker" :disabled="disabled">
    <legend>填充模型</legend>
    <div class="model-options">
      <label v-for="option in options" :key="option.channel" class="model-option">
        <input v-model="model" type="radio" :name="name" :value="option.channel" :disabled="!option.configured" />
        <span class="model-card">
          <strong>{{ option.label }}</strong>
          <small>{{ option.model }}</small>
          <small v-if="!option.configured">未配置</small>
          <template v-else>
            <small>{{ option.key_count }} 个密钥 · 每个 {{ option.key_parallel }} 并发</small>
            <span v-if="usage.state.value === 'ready' && option.usage" class="usage">
              <b :class="{ full: !option.usage.available }">使用中 {{ option.usage.active }}/{{ option.total_parallel }}</b>
              <small>空闲 {{ option.usage.available }} · 等待 {{ option.usage.waiting }} · 冷却 {{ option.usage.cooling }} 个密钥</small>
              <span class="key-usage">
                <small v-for="key in option.usage.per_key" :key="key.number">
                  通道 {{ key.number }}：{{ key.active }}/{{ key.capacity }}{{ key.cooling ? (key.cooldown_reason === 'timeout' ? '（超时冷却）' : '（冷却中）') : '' }}
                </small>
              </span>
            </span>
            <small v-else>{{ usage.state.value === 'error' ? '占用暂不可用，稍后自动刷新' : '正在获取占用…' }}</small>
          </template>
        </span>
      </label>
    </div>
    <p class="usage-hint">每个登录账号最多同时使用 15 个 AI 请求，GPT 与 Gemini、所有批次合并计算，超出后排队。占用为全员请求数，每 5 秒刷新；采集、校验和保存不占 AI 通道。</p>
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

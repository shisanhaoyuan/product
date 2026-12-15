<script setup lang="ts">
import { useId } from 'vue';
import type { AIChannel, AIModelOption } from '../api/publishing';

defineProps<{ channels: AIModelOption[]; disabled?: boolean }>();
const model = defineModel<AIChannel>();
const name = useId();
</script>

<template>
  <fieldset class="model-picker" :disabled="disabled">
    <legend>填充模型</legend>
    <div class="model-options">
      <label v-for="option in channels" :key="option.channel" class="model-option">
        <input v-model="model" type="radio" :name="name" :value="option.channel" :disabled="!option.configured" />
        <span class="model-card">
          <strong>{{ option.label }}</strong>
          <small>{{ option.model }}</small>
          <small v-if="!option.configured">未配置</small>
          <small v-else-if="option.total_parallel">最多 {{ option.total_parallel }} 并发</small>
        </span>
      </label>
    </div>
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

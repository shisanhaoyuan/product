<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue';
import { useRoute } from 'vue-router';
import { ArrowUpRight, ChevronDown, RefreshCw, Zap } from '@lucide/vue';
import { useAuth } from '../composables/useAuth';
import {
  balance,
  countdown,
  fmt,
  modeName,
  patrolState,
  pct,
  quota,
  quotaBusy,
  quotaOld,
  readingTime,
  refreshQuota,
  severity,
  useQuotaPolling,
} from '../composables/useKeepaQuota';

const { auth } = useAuth();
const route = useRoute();
const open = ref(false);
const root = ref<HTMLElement>();
const button = ref<HTMLButtonElement>();
useQuotaPolling();
function close() {
  open.value = false;
  button.value?.focus();
}
function outside(event: Event) {
  if (!root.value?.contains(event.target as Node)) open.value = false;
}
function toggle() {
  open.value = !open.value;
  if (open.value) void refreshQuota();
}
watch(
  () => route.path,
  () => {
    open.value = false;
  },
);
onMounted(() => {
  document.addEventListener('pointerdown', outside);
  document.addEventListener('focusin', outside);
});
onUnmounted(() => {
  document.removeEventListener('pointerdown', outside);
  document.removeEventListener('focusin', outside);
});
</script>
<template>
  <div class="quota" ref="root" :data-level="severity" @keydown.esc.stop="close">
    <button
      ref="button"
      class="trigger"
      type="button"
      :aria-expanded="open"
      aria-controls="keepa-pop"
      :title="quotaOld ? '余额暂未更新，点击查看' : '查看 Keepa 实时额度'"
      @click="toggle"
    >
      <Zap :size="14" fill="currentColor" stroke-width="1.4" />
      <span>Keepa</span><b>{{ balance }}</b
      ><i v-if="quotaOld && quota?.observed">上次</i><ChevronDown :size="13" />
    </button>
    <section v-if="open" id="keepa-pop" aria-label="Keepa 额度">
      <div class="line title">
        <strong>Keepa 额度</strong>
        <button
          type="button"
          class="reload"
          :disabled="quotaBusy"
          @click="refreshQuota(true)"
          aria-label="刷新额度"
        >
          <RefreshCw :size="15" />
        </button>
      </div>
      <div class="amount">{{ balance }} <small v-if="quota?.remaining != null">tokens</small></div>
      <p v-if="quotaOld">
        无法取得实时余额{{ quota?.observed ? '，显示上次读数' : '，请稍后刷新' }}
      </p>
      <p v-else-if="quota?.refreshing && !quota.observed">正在读取账户额度…</p>
      <template v-if="quota?.configured">
        <div class="line rate">
          <span
            >每分钟补充 <b>{{ quota.rate ?? '—' }}</b></span
          ><span
            >下次补充 <b>{{ countdown }}</b></span
          >
        </div>
        <div class="line">
          <strong>{{ quota.markets.join(' / ') }} 巡查 · {{ modeName }}</strong
          ><span>{{ patrolState }}</span>
        </div>
        <div class="line usage">
          <span>近 60 分钟用量</span
          ><b>{{ fmt(quota.hourly_used) }} / {{ fmt(quota.hourly_limit) }}</b>
        </div>
        <div class="meter"><div :style="{ width: pct + '%' }"></div></div>
        <div class="line">
          <span>运营预留</span><b>{{ fmt(quota.hourly_reserved) }} tokens / 小时</b>
        </div>
      </template>
      <div class="line foot">
        <span>{{ quota?.observed ? readingTime + ' 更新' : '暂无回执' }}</span>
        <RouterLink v-if="auth.user?.catalog_admin" to="/keepa-patrol" @click="open = false"
          >巡查详情 <ArrowUpRight :size="14"
        /></RouterLink>
      </div>
    </section>
  </div>
</template>
<style scoped>
.quota {
  --tone: #0c776b;
  --wash: #ecfaf5;
  position: relative;
  font-variant-numeric: tabular-nums;
}
[data-level='empty'] {
  --tone: #b73143;
  --wash: #fff2f3;
}
[data-level='low'] {
  --tone: #a95e09;
  --wash: #fff7e7;
}
[data-level='muted'] {
  --tone: #627589;
  --wash: #f8fafc;
}
button,
a {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.trigger {
  gap: 6px;
  height: 32px;
  background: var(--wash);
  border: 1px solid color-mix(in srgb, var(--tone) 21%, white);
  border-radius: 18px;
  color: var(--tone);
  padding: 0 10px;
  font-size: 12px;
  white-space: nowrap;
}
.trigger b {
  font-size: 14px;
}
.trigger i {
  font-size: 10px;
  font-style: normal;
}
.trigger:hover,
.trigger[aria-expanded='true'] {
  border-color: var(--tone);
}
section {
  position: absolute;
  top: calc(100% + 12px);
  right: 0;
  width: 316px;
  background: white;
  border: 1px solid #dfe7ef;
  border-radius: 16px;
  padding: 16px 19px;
  box-shadow: 0 14px 45px #152c4924;
  color: #60738a;
  font-size: 13px;
  z-index: 50;
  max-height: calc(100dvh - 80px);
  overflow: auto;
}
.line {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
b,
strong {
  font-weight: 600;
}
.line b,
strong {
  color: #213751;
}
.title {
  font-size: 15px;
}
.reload {
  border: 0;
  border-radius: 7px;
  background: #f1f5fa;
  color: #4e6d92;
  width: 29px;
  height: 29px;
}
.reload:hover {
  background: #e2ecf7;
}
.amount {
  color: var(--tone);
  font-size: 34px;
  font-weight: 650;
  margin: 10px 0;
}
small {
  font-size: 13px;
  font-weight: 500;
}
.rate,
.foot {
  font-size: 12px;
}
.rate {
  padding-bottom: 17px;
  border-bottom: 1px solid #edf0f4;
  margin-bottom: 16px;
}
.usage {
  margin-top: 14px;
}
.meter {
  background: #e6edf5;
  height: 6px;
  border-radius: 5px;
  margin: 8px 0 14px;
  overflow: hidden;
}
.meter div {
  background: #5285d2;
  height: 100%;
}
.foot {
  padding-top: 14px;
  margin-top: 16px;
  border-top: 1px solid #edf0f4;
}
.foot a {
  color: #305ea4;
  gap: 3px;
}
@media (max-width: 800px) {
  section {
    position: fixed;
    top: 62px;
    right: 12px;
    max-width: calc(100vw - 24px);
  }
}
@media (max-width: 510px) {
  .trigger {
    gap: 4px;
    padding: 0 7px;
  }
  .trigger svg {
    display: none;
  }
}
</style>

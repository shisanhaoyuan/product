<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRoute } from 'vue-router';
import { refreshMonitor, useStockMonitor } from '../composables/useStockMonitor';
import StockMonitor from './StockMonitor.vue';
import { Activity, ArrowUpRight, ChevronDown, RefreshCw, Zap } from '@lucide/vue';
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
const sites = useStockMonitor();
const canMonitor = computed(() => !!auth.user?.catalog_admin);
const choices = { both: '全部', keepa: 'Keepa', stock: '库存' };
type Choice = keyof typeof choices;
const saved = localStorage.getItem('patrol-summary');
const chosen = ref<Choice>(saved === 'stock' || saved === 'keepa' ? saved : 'both');
const mode = computed(() => (canMonitor.value ? chosen.value : 'keepa'));
const alert = computed(() => canMonitor.value && Object.values(sites.value).some((s) => s.alert));
const summary = computed(() => {
  const list = Object.values(sites.value);
  if (list.some((s) => s.label === '读取中')) return '—';
  if (alert.value)
    return (
      list
        .filter((s) => s.alert)
        .map((s) => s.market)
        .join('/') + ' 异常'
    );
  const online = list.filter((s) => s.online).length;
  return online ? online + '/2 在线' : '未运行';
});
function choose(choice: Choice) {
  chosen.value = choice;
  localStorage.setItem('patrol-summary', choice);
}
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
  if (open.value) {
    void refreshQuota();
    if (canMonitor.value) void refreshMonitor();
  }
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
  <div
    class="quota"
    ref="root"
    :data-level="alert ? 'low' : mode === 'stock' ? 'ok' : severity"
    @keydown.esc.stop="close"
  >
    <button
      ref="button"
      class="trigger"
      type="button"
      :aria-expanded="open"
      aria-controls="keepa-pop"
      :title="
        canMonitor
          ? '查看 Keepa 额度和库存巡检状态'
          : quotaOld
            ? '余额暂未更新，点击查看'
            : '查看 Keepa 实时额度'
      "
      @click="toggle"
    >
      <template v-if="mode !== 'stock'">
        <Zap :size="14" fill="currentColor" stroke-width="1.4" />
        <span>Keepa</span><b>{{ balance }}</b
        ><i v-if="quotaOld && quota?.observed">上次</i>
      </template>
      <span v-if="mode === 'both'" class="divider"></span>
      <template v-if="mode !== 'keepa'"
        ><Activity :size="14" /><span class="stock-name">库存</span><b>{{ summary }}</b></template
      >
      <i v-else-if="alert" class="alarm" aria-label="库存巡检异常"></i>
      <ChevronDown :size="13" />
    </button>
    <section v-if="open" id="keepa-pop" :aria-label="canMonitor ? '巡检监控' : 'Keepa 额度'">
      <div class="modes" v-if="canMonitor" aria-label="选择监控内容">
        <button
          v-for="(label, key) in choices"
          type="button"
          :key="key"
          :aria-pressed="mode === key"
          @click="choose(key)"
        >
          {{ label }}<i v-if="key === 'stock' && alert" class="alarm"></i>
        </button>
      </div>
      <template v-if="mode !== 'keepa'">
        <div class="line title">
          <strong>库存巡检</strong>
          <RouterLink to="/stock-patrol" @click="open = false"
            >巡检详情 <ArrowUpRight :size="14"
          /></RouterLink>
        </div>
        <StockMonitor compact />
        <div class="split" v-if="mode === 'both'"></div>
      </template>
      <template v-if="mode !== 'stock'">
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
        <div class="amount">
          {{ balance }} <small v-if="quota?.remaining != null">tokens</small>
        </div>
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
      </template>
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
  width: 344px;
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
.modes {
  display: flex;
  padding: 3px;
  background: #eff4fa;
  border-radius: 10px;
  margin-bottom: 16px;
  gap: 3px;
}
.modes button {
  flex: 1;
  background: transparent;
  color: #60738a;
  border: 0;
  border-radius: 8px;
  padding: 7px;
  gap: 6px;
  cursor: pointer;
  font-size: 13px;
  font-weight: 600;
}
.modes button[aria-pressed='true'] {
  color: #145c80;
  background: white;
  box-shadow: 0 1px 4px #1d39531c;
}
.alarm {
  height: 7px;
  width: 7px;
  border-radius: 50%;
  background: #df7832;
}
.divider {
  height: 13px;
  width: 1px;
  background: currentColor;
  opacity: 0.3;
  margin: 0 2px;
}
.split {
  height: 1px;
  background: #e3eaf3;
  margin: 16px 0;
}
.title a {
  font-size: 12px;
  color: #305ea4;
  gap: 3px;
}
@media (max-width: 1150px) {
  .stock-name,
  .divider + svg {
    display: none;
  }
}
@media (max-width: 630px) {
  .trigger b {
    font-size: 12px;
  }
  .trigger svg {
    display: none;
  }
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

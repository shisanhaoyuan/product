<script lang="ts">
const stockLabels = { in: '有货', low: '不足 5 件', out: '缺货', unknown: '未知' };
export const stockChanges = { lost: '转为不可售', restored: '恢复可售', same: '可售状态未变', unknown: '暂无可比记录' };
export interface SourceStock {
  asin?: string;
  stock: keyof typeof stockChanges;
  current_stock?: keyof typeof stockLabels;
  previous_stock?: keyof typeof stockLabels;
  stock_at?: string;
  stock_source?: 'patrol' | 'capture';
  stock_patrol?: 'pending' | 'review' | 'checked' | 'unlinked';
  stock_issue?: string;
  stock_attempted_at?: string;
}
const stockTime = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
});
function formatTime(stamp?: string) {
  return stamp && Number.isFinite(Date.parse(stamp)) ? stockTime.format(Date.parse(stamp)) : '';
}
</script>

<script setup lang="ts">
import { computed } from 'vue';
const props = defineProps<{ info: SourceStock }>();
const confirmed = computed(() => {
  const state = props.info.current_stock;
  return state && state !== 'unknown' ? state : undefined;
});
const status = computed(() => {
  const info = props.info;
  if (confirmed.value) {
    const lastKnown = info.stock_patrol === 'review' && info.stock_attempted_at && info.stock_at &&
      Date.parse(info.stock_attempted_at) >= Date.parse(info.stock_at);
    return (lastKnown ? '上次' : '') + stockLabels[confirmed.value];
  }
  if (!info.asin) return '未匹配商品';
  if (info.stock_patrol === 'review') return '待复核';
  if (info.stock_patrol === 'pending') return '待巡检';
  return info.current_stock ? '库存未核实' : '暂无库存记录';
});
const detail = computed(() => {
  const { stock, previous_stock, current_stock } = props.info;
  if (!confirmed.value) return '';
  if (stock === 'unknown') return previous_stock === 'unknown' ? '上次库存未核实' : stockChanges.unknown;
  if (previous_stock && previous_stock !== 'unknown' && previous_stock !== current_stock)
    return stockChanges[stock] + ' · 原' + stockLabels[previous_stock];
  return stockChanges[stock];
});
</script>

<template>
  <strong class="stock-badge" :class="confirmed || 'unknown'">{{ status }}</strong>
  <span v-if="detail" class="stock-detail">{{ detail }}</span>
  <time v-if="formatTime(info.stock_at)" :datetime="info.stock_at">
    {{ info.stock_source === 'patrol' ? '巡检' : info.stock_source === 'capture' ? '采集' : '' }}
    {{ formatTime(info.stock_at) }}
  </time>
  <span v-if="info.stock_patrol === 'review'" class="review" :title="info.stock_issue">
    {{ confirmed ? '巡检待复核' : '巡检未核实' }} {{ formatTime(info.stock_attempted_at) }}
  </span>
  <span v-else-if="info.stock_patrol === 'pending' && confirmed">待巡检</span>
  <span v-else-if="info.stock_patrol === 'unlinked'">未关联巡检</span>
</template>

<style scoped>
span, time { display: block; color: var(--muted); }
.stock-detail { color: #354c6c; }
.stock-badge { font-size: 17px; font-weight: 650; }
.stock-badge.in { color: #096448; }
.stock-badge.out { color: #ac3025; }
.stock-badge.low, .review { color: #a4510c; }
.stock-badge.unknown { color: var(--muted); }
</style>

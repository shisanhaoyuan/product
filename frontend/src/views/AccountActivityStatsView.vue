<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { catalogApi } from '../api/client';
import type { AccountActivityStats } from '../api/types';
import { errorMessage } from '../utils/display';

function localDate(value = new Date()) {
  const offset = value.getTimezoneOffset() * 60000;
  return new Date(value.getTime() - offset).toISOString().slice(0, 10);
}

const endDate = ref(localDate());
const start = new Date();
start.setDate(start.getDate() - 6);
const startDate = ref(localDate(start));
const actor = ref('0');
const data = ref<AccountActivityStats>();
const loading = ref(false);
const error = ref('');
let controller: AbortController | undefined;

const number = (value: number | undefined) => (value ?? 0).toLocaleString('zh-CN');
const pair = (spu: number | undefined, sku: number | undefined) => `${number(spu)} / ${number(sku)}`;
const successRate = (row: { upload_success_spu: number; upload_failed_spu: number }) => {
  const total = row.upload_success_spu + row.upload_failed_spu;
  return total ? `${((row.upload_success_spu / total) * 100).toFixed(1)}%` : '—';
};
const periodLabel = computed(() => `${data.value?.start_date || startDate.value} 至 ${data.value?.end_date || endDate.value}`);

async function load() {
  controller?.abort();
  const request = new AbortController();
  controller = request;
  loading.value = true;
  error.value = '';
  const query = new URLSearchParams({ start_date: startDate.value, end_date: endDate.value, actor_id: actor.value });
  try {
    data.value = await catalogApi.accountActivityStats(query.toString(), request.signal);
  } catch (reason) {
    if (!request.signal.aborted) error.value = errorMessage(reason);
  } finally {
    if (!request.signal.aborted) loading.value = false;
  }
}

function submit() {
  if (startDate.value > endDate.value) {
    error.value = '开始日期不能晚于结束日期';
    return;
  }
  void load();
}

onMounted(load);
onBeforeUnmount(() => controller?.abort());
</script>

<template>
  <section class="activity-page">
    <header class="activity-heading">
      <div>
        <p class="eyebrow">ACCOUNT ACTIVITY</p>
        <h1>账号采集与上传统计</h1>
        <p class="subtitle">同店同一 SKU 只计一次，按所选期间最后一次上传的账号和日期归属，状态取最新平台回执。</p>
      </div>
      <span class="period">统计周期：{{ periodLabel }}</span>
    </header>

    <form class="activity-filters" @submit.prevent="submit">
      <label>开始日期 <input v-model="startDate" type="date" required /></label>
      <label>结束日期 <input v-model="endDate" type="date" required /></label>
      <label>账号
        <select v-model="actor">
          <option value="0">全部账号</option>
          <option v-for="account in data?.account_options || []" :key="account.id" :value="String(account.id)">
            {{ account.username }}{{ account.active ? '' : ' · 已停用' }}
          </option>
        </select>
      </label>
      <button class="btn primary" type="submit" :disabled="loading">{{ loading ? '读取中…' : '查询' }}</button>
      <button class="btn" type="button" :disabled="loading" @click="load">刷新</button>
    </form>

    <p v-if="error" class="error-box" role="alert">{{ error }} <button class="btn small" @click="load">重试</button></p>

    <div class="activity-metrics" :aria-busy="loading">
      <article><span>采集商品数</span><strong>{{ pair(data?.totals.collected_spu, data?.totals.collected_sku) }}</strong><small>SPU / SKU，按账号和日期去重</small></article>
      <article><span>上传商品数</span><strong>{{ pair(data?.totals.uploaded_spu, data?.totals.uploaded_sku) }}</strong><small>SPU / SKU，同店去重，重试不累加</small></article>
      <article class="success"><span>当前上传成功</span><strong>{{ pair(data?.totals.upload_success_spu, data?.totals.upload_success_sku) }}</strong><small>SPU / SKU，平台已发布或接收</small></article>
      <article class="failed"><span>当前上传失败</span><strong>{{ pair(data?.totals.upload_failed_spu, data?.totals.upload_failed_sku) }}</strong><small>SPU / SKU，重试成功后移出失败数</small></article>
    </div>

    <section class="activity-section">
      <div class="section-title"><h2>按账号汇总</h2><span>当前筛选周期内</span></div>
      <div class="table-scroll">
        <table class="data-table activity-table">
          <thead><tr><th>账号</th><th>采集 SPU / SKU</th><th>上传 SPU / SKU</th><th>成功 SPU / SKU</th><th>失败 SPU / SKU</th><th>处理中 SPU / SKU</th><th>成功率</th></tr></thead>
          <tbody>
            <tr v-for="row in data?.accounts || []" :key="row.id">
              <td><strong>{{ row.username }}</strong><small v-if="!row.active" class="muted">已停用</small></td>
              <td>{{ pair(row.collected_spu, row.collected_sku) }}</td><td>{{ pair(row.uploaded_spu, row.uploaded_sku) }}</td>
              <td class="positive">{{ pair(row.upload_success_spu, row.upload_success_sku) }}</td><td class="negative">{{ pair(row.upload_failed_spu, row.upload_failed_sku) }}</td>
              <td>{{ pair(row.upload_processing_spu, row.upload_processing_sku) }}</td><td>{{ successRate(row) }}</td>
            </tr>
            <tr v-if="!loading && !data?.accounts.length"><td colspan="7" class="empty">没有账号记录</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="activity-section">
      <div class="section-title"><h2>按日期明细</h2><span>日期按北京时间计算</span></div>
      <div class="table-scroll">
        <table class="data-table activity-table">
          <thead><tr><th>日期</th><th>账号</th><th>采集 SPU / SKU</th><th>上传 SPU / SKU</th><th>成功 SPU / SKU</th><th>失败 SPU / SKU</th><th>处理中 SPU / SKU</th></tr></thead>
          <tbody>
            <tr v-for="row in data?.daily || []" :key="`${row.date}-${row.actor_id}`">
              <td>{{ row.date }}</td><td>{{ row.username }}</td><td>{{ pair(row.collected_spu, row.collected_sku) }}</td><td>{{ pair(row.uploaded_spu, row.uploaded_sku) }}</td>
              <td class="positive">{{ pair(row.upload_success_spu, row.upload_success_sku) }}</td><td class="negative">{{ pair(row.upload_failed_spu, row.upload_failed_sku) }}</td><td>{{ pair(row.upload_processing_spu, row.upload_processing_sku) }}</td>
            </tr>
            <tr v-if="!loading && !data?.daily.length"><td colspan="7" class="empty">该时间段暂无统计记录</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <p class="activity-note">同店 SPU 在各统计范围内只计一次：所含 SKU 全部成功才算成功，任一失败则算失败，其余为处理中。成功率按已出结果的 SPU 计算。跨日或跨账号处理同一 SPU 时，汇总数可能小于各行之和。</p>
  </section>
</template>

<style scoped>
.activity-page { display: grid; gap: 18px; padding-bottom: 32px; color: #243247; }
.activity-heading { display: flex; justify-content: space-between; align-items: end; gap: 20px; flex-wrap: wrap; }
.activity-heading h1 { margin: 4px 0 8px; font-size: 28px; letter-spacing: -.6px; }
.subtitle, .period, .activity-note, .section-title span { color: #718096; font-size: 13px; }
.subtitle { margin: 0; }.eyebrow { color: #54836e; font-size: 11px; letter-spacing: 2px; font-weight: 700; margin: 0; }
.period { background: #f1f6f3; border: 1px solid #dce7df; padding: 9px 12px; border-radius: 8px; }
.activity-filters { display: flex; align-items: end; gap: 12px; flex-wrap: wrap; background: white; border: 1px solid #e2e8ee; padding: 18px; border-radius: 12px; }
.activity-filters label { display: grid; gap: 7px; color: #64748b; font-size: 12px; }
input, select { border: 1px solid #dce4e9; border-radius: 7px; padding: 9px 10px; color: #243247; background: white; font: inherit; font-size: 13px; min-height: 36px; }
.btn { border: 1px solid #dce4e9; background: white; border-radius: 8px; padding: 9px 13px; cursor: pointer; color: #334155; font: inherit; font-size: 13px; white-space: nowrap; }.btn:hover { background: #f0f6f3; border-color: #a4c3b4; }.btn:disabled { opacity: .5; cursor: default; }.btn.primary { background: #25654d; color: white; border-color: #25654d; }
.error-box { margin: 0; }.btn.small { padding: 5px 9px; margin-left: 8px; }
.activity-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; }.activity-metrics article { border: 1px solid #e2e8ee; background: white; border-radius: 12px; padding: 20px; }.activity-metrics span { color: #718096; font-size: 12px; }.activity-metrics strong { display: block; font-size: 30px; margin: 10px 0 4px; font-variant-numeric: tabular-nums; }.activity-metrics small { color: #94a3b8; font-size: 11px; }.activity-metrics .success strong, .positive { color: #25654d; }.activity-metrics .failed strong, .negative { color: #b34b40; }
.activity-section { background: white; border: 1px solid #e2e8ee; border-radius: 12px; overflow: hidden; }.section-title { display: flex; align-items: baseline; justify-content: space-between; padding: 18px 20px 10px; }.section-title h2 { margin: 0; font-size: 17px; }.table-scroll { overflow-x: auto; }.data-table { width: 100%; border-collapse: collapse; min-width: 760px; font-size: 13px; }.data-table th, .data-table td { padding: 14px 18px; border-bottom: 1px solid #edf1f4; text-align: left; }.data-table th { font-weight: 500; color: #718096; background: #f8fafb; }.data-table tbody tr:last-child td { border-bottom: 0; }.data-table td small { display: block; margin-top: 3px; }.muted { color: #94a3b8; }.empty { text-align: center; color: #94a3b8; padding: 45px 20px !important; }.activity-note { margin: 0; line-height: 1.7; }
@media (max-width: 800px) { .activity-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }.activity-heading h1 { font-size: 24px; }.activity-filters label { flex: 1; min-width: 145px; } }
</style>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { request } from '../api/client';
import { errorMessage } from '../utils/display';

type Status = {
  enabled: boolean; configured: boolean; seeded: boolean;
  rate: number; deviation: number; remaining: number | null; reported: number | null;
  today: Partial<Record<'basics' | 'reviews' | 'tokens' | 'successes' | 'errors', number>>;
  totals: { total: number; covered: number; pending_review: number; failed: number; imports: number };
  issues: { market: string; asin: string; checked: number; due: number; error: string; review: string }[];
};
const data = ref<Status>();
const busy = ref(false);
const error = ref('');
const coverage = computed(() => {
  const t = data.value?.totals;
  return t?.total ? (100 * t.covered / t.total).toFixed(1) + '%' : '—';
});
const clock = (time: number | null) => time
  ? new Date(time * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '—';
async function refresh() {
  busy.value = true;
  error.value = '';
  try {
    data.value = await request<Status>('/api/admin/keepa');
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
onMounted(refresh);
</script>

<template>
  <div class="page-heading">
    <div>
      <p class="eyebrow">AMAZON · US / CA</p>
      <h1>Keepa 价格巡查</h1>
      <p class="subtitle">同站点按子 ASIN 去重，成功查价后 7 天内复用。仅更新商品库来源价格。</p>
    </div>
    <div class="actions">
      <RouterLink class="btn" to="/integrations">数据接入</RouterLink>
      <button class="btn primary" :disabled="busy" @click="refresh">{{ busy ? '读取中…' : '刷新统计' }}</button>
    </div>
  </div>
  <p v-if="error" role="alert" class="notice">{{ error }}</p>
  <template v-if="data">
    <p v-if="!data.enabled" class="notice">{{ data.configured ? '仅手动查价，自动巡查未开启。' : '尚未配置 Keepa 密钥。' }}</p>
    <p v-else-if="!data.seeded" class="notice">正在分批登记历史商品，覆盖率按已登记商品计算。</p>
    <div class="integration-grid">
      <section class="section">
        <div class="section-head"><h2>近 7 天覆盖率</h2><strong>{{ coverage }}</strong></div>
        <div class="section-body">
          <progress :value="data.totals.covered" :max="data.totals.total || 1" aria-label="近七天覆盖率" />
          <dl>
            <dt>已查 / 已登记</dt><dd>{{ data.totals.covered }} / {{ data.totals.total }}</dd>
            <dt>待巡查（含异常）</dt><dd>{{ data.totals.total - data.totals.covered }}</dd>
            <dt>新导入待查</dt><dd>{{ data.totals.imports }}</dd>
            <dt>待复核 / 失败</dt><dd>{{ data.totals.pending_review }} / {{ data.totals.failed }}</dd>
          </dl>
        </div>
      </section>
      <section class="section">
        <div class="section-head"><h2>今日查询 · 北京时间</h2><strong>{{ data.today.tokens ?? 0 }} tokens</strong></div>
        <div class="section-body">
          <dl>
            <dt>基础查询 / Offers 复核</dt><dd>{{ data.today.basics ?? 0 }} / {{ data.today.reviews ?? 0 }}</dd>
            <dt>成功 / 失败次数</dt><dd>{{ data.today.successes ?? 0 }} / {{ data.today.errors ?? 0 }}</dd>
            <dt>每分钟额度上限</dt><dd>{{ data.rate }}</dd>
            <dt>上次返回的余额</dt><dd>{{ data.remaining ?? '—' }}</dd>
            <dt>余额记录时间</dt><dd>{{ clock(data.reported) }}</dd>
          </dl>
        </div>
      </section>
    </div>
    <section class="section">
      <div class="section-head"><h2>异常与待复核</h2><small>按计划时间展示前 30 条 · 北京时间</small></div>
      <div class="section-body">
        <p class="subtitle">基础查询含运费，不逐笔核验会员资格。价格偏离达到 {{ data.deviation }}% 或疑似会员价时追加复核，未确认则保留原价。</p>
        <table v-if="data.issues.length">
          <thead><tr><th>站点</th><th>ASIN</th><th>原因</th><th>上次成功</th><th>计划重试</th></tr></thead>
          <tbody><tr v-for="row in data.issues" :key="row.market + row.asin">
            <td>{{ row.market }}</td><td>{{ row.asin }}</td><td>{{ row.review || row.error }}</td>
            <td>{{ clock(row.checked) }}</td><td>{{ data.enabled ? clock(row.due) : '手动查询' }}</td>
          </tr></tbody>
        </table>
        <p v-else class="empty">暂无异常或待复核的商品</p>
      </div>
    </section>
  </template>
</template>

<style scoped>
progress, table { width: 100%; }
progress { accent-color: #167763; }
dl { display: grid; grid-template-columns: 1fr auto; gap: 12px; margin: 12px 0; }
dd { margin: 0; text-align: right; font-weight: 600; }
.section { margin-bottom: 16px; }
.section-body { overflow-x: auto; }
th, td { text-align: left; padding: 10px 8px; }
</style>

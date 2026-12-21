<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { request } from '../api/client';
import StatusBadge from '../components/StatusBadge.vue';
import { errorMessage } from '../utils/display';

type Row = { id: number; shop: string | null; sku: string | null; status: string };
const labels = {
  running: '同步中',
  complete: '已完成',
  partial: '部分失败',
  failed: '失败',
  interrupted: '已中断',
};
type Run = {
  id: string;
  day: string;
  mode: 'auto' | 'manual' | 'selected';
  actor: string;
  started: number;
  state: keyof typeof labels;
  total?: number;
  succeeded?: number;
  failed?: number;
  missing?: number;
  existing?: number;
  locked?: number;
  unknown?: number;
  message?: string;
};
type History = {
  today: string;
  order_date: string;
  running: boolean;
  automatic: boolean;
  disabled_reason: string;
  cooldown: number;
  runs: Run[];
  snapshot: { items: Row[] } | null;
  snapshot_at: number | null;
};
const endpoint = '/api/admin/order-integration/sync';
const data = ref<History>();
const day = ref('');
const busy = ref(false);
const error = ref('');
const keyword = ref('');
const cooldown = ref(0);
const filter = ref('');
const rows = computed(() => data.value?.snapshot?.items ?? []);
const statuses = computed(() => [...new Set(rows.value.map((row) => row.status))]);
const page = ref(1);
const pageSize = 100;
watch([filter, keyword, day], () => (page.value = 1));
const shown = computed(() => {
  const q = keyword.value.trim().toLowerCase();
  return rows.value.filter(
    (row) =>
      (!filter.value || filter.value === row.status) &&
      [row.id, row.shop, row.sku].some((v) =>
        String(v ?? '')
          .toLowerCase()
          .includes(q),
      ),
  );
});
const stamp = (ts: number) => new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false });
let timer: number | undefined;
let countdown: number | undefined;
let disposed = false;
async function load(start = false) {
  if (busy.value || disposed) return;
  busy.value = true;
  error.value = '';
  window.clearTimeout(timer);
  const url = endpoint + (day.value ? '?order_date=' + encodeURIComponent(day.value) : '');
  try {
    if (start) await request(url, { method: 'POST' });
    const next = await request<History>(url, { cache: 'no-store' });
    if (disposed) return;
    data.value = next;
    day.value = next.order_date;
    cooldown.value = next.cooldown;
    if (!rows.value.some((r) => r.status === filter.value)) filter.value = '';
    if (page.value > Math.ceil(shown.value.length / pageSize)) page.value = 1;
    // Read local history only while a job is active. Never resubmit on a timeout.
    if (next.running) timer = window.setTimeout(() => load(), 3000);
  } catch (e) {
    error.value = errorMessage(e);
    if (start) error.value += ' 请刷新日志核对结果。';
  } finally {
    busy.value = false;
  }
}
function startSync() {
  if (
    !busy.value &&
    day.value &&
    window.confirm('同步 ' + day.value + ' 全部店铺的空白采购链接？已有链接将保留。')
  )
    void load(true);
}
onMounted(() => {
  void load();
  countdown = window.setInterval(() => {
    if (cooldown.value > 0) cooldown.value--;
  }, 1000);
});
onUnmounted(() => {
  disposed = true;
  window.clearTimeout(timer);
  window.clearInterval(countdown);
});
</script>

<template>
  <div class="page-heading">
    <div>
      <RouterLink to="/integrations" class="detail-link">‹ 数据接入</RouterLink>
      <h1>订单采购链接同步</h1>
    </div>
    <StatusBadge v-if="data" :type="data.automatic ? 'good' : 'neutral'">
      {{ data.automatic ? '每 5 分钟自动同步' : '自动同步已关闭' }}
    </StatusBadge>
  </div>
  <p class="subtitle">
    按完整 Walmart SKU
    匹配，只补可编辑订单的空白采购链接。自动同步涵盖美西固定时间（UTC−8）的今天和昨天。
  </p>
  <div class="actions sync-controls">
    <label
      >出单日期
      <input
        v-model="day"
        type="date"
        :max="data?.today"
        :disabled="busy"
        @change="
          filter = '';
          keyword = '';
          load();
        "
    /></label>
    <button class="btn" :disabled="busy" @click="load()">刷新日志</button>
    <button
      class="btn primary"
      :disabled="
        !data ||
        !!data.disabled_reason ||
        data.running ||
        busy ||
        cooldown > 0 ||
        !day ||
        day !== data.order_date ||
        day > data.today ||
        !!error
      "
      @click="startSync"
    >
      {{
        data?.running ? '同步中…' : cooldown ? '可再次同步（' + cooldown + ' 秒）' : '同步所选日期'
      }}
    </button>
  </div>
  <p v-if="error || data?.disabled_reason" class="error-box" role="alert">
    {{ error || data?.disabled_reason }}
  </p>
  <template v-if="data">
    <section class="section">
      <div class="section-head">
        <div>
          <h2>{{ data.order_date }} · 采购链接明细</h2>
          <p v-if="data.snapshot_at">
            最近一次按日查询：{{ stamp(data.snapshot_at) }} · 不含原本就有链接的明细
          </p>
        </div>
        <div v-if="rows.length" class="actions">
          <select v-model="filter" aria-label="同步状态">
            <option value="">全部状态</option>
            <option v-for="status in statuses" :key="status">
              {{ status }}
            </option>
          </select>
          <input
            v-model="keyword"
            type="search"
            placeholder="搜索 SKU、店铺或明细 ID"
            aria-label="搜索明细"
          />
        </div>
      </div>
      <p v-if="!data.snapshot" class="subtitle">所选日期暂无按日同步明细。</p>
      <p v-else-if="!shown.length" class="subtitle">
        {{ rows.length ? '没有符合条件的明细。' : '该次查询没有空白采购链接。' }}
      </p>
      <div v-else class="sync-table">
        <table class="data-table">
          <thead>
            <tr>
              <th>明细 ID</th>
              <th>店铺</th>
              <th>Walmart SKU</th>
              <th>同步状态（{{ shown.length }}）</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in shown.slice((page - 1) * pageSize, page * pageSize)" :key="row.id">
              <td>{{ row.id }}</td>
              <td>{{ row.shop || '—' }}</td>
              <td>{{ row.sku || '—' }}</td>
              <td>
                <StatusBadge :type="row.status === '已回填' ? 'good' : 'neutral'">{{
                  row.status
                }}</StatusBadge>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="shown.length > pageSize" class="actions">
        <button class="btn small" :disabled="page <= 1" @click="page--">上一页</button>
        <span>{{ page }} / {{ Math.ceil(shown.length / pageSize) }}</span>
        <button class="btn small" :disabled="page * pageSize >= shown.length" @click="page++">下一页</button>
      </div>
    </section>
    <section class="section">
      <div class="section-head">
        <h2>同步日志</h2>
        <p>全部日期 · 最近 30 次 · 时间按本机显示</p>
      </div>
      <div class="sync-table" v-if="data.runs.length">
        <table class="data-table">
          <thead>
            <tr>
              <th>开始时间</th>
              <th>出单日期</th>
              <th>触发方式</th>
              <th>查询</th>
              <th>已有链接</th>
              <th>不可编辑</th>
              <th>未匹配</th>
              <th>已回填</th>
              <th>失败</th>
              <th>结果</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="run in data.runs" :key="run.id">
              <td>{{ stamp(run.started) }}</td>
              <td>
                <button
                  class="detail-link"
                  :disabled="busy"
                  @click="
                    day = run.day;
                    filter = '';
                    keyword = '';
                    load();
                  "
                >
                  {{ run.day }}
                </button>
              </td>
              <td>
                {{
                  run.mode === 'auto'
                    ? '自动'
                    : (run.mode === 'manual' ? '手动 · ' : '选中 · ') + run.actor
                }}
              </td>
              <td>{{ run.total ?? '—' }}</td>
              <td>{{ run.existing ?? '—' }}</td>
              <td>{{ run.locked ?? '—' }}</td>
              <td>{{ run.missing ?? '—' }}</td>
              <td>{{ run.succeeded ?? '—' }}</td>
              <td>{{ run.failed ?? '—' }}</td>
              <td>
                <StatusBadge :type="run.state === 'complete' ? 'good' : 'neutral'">{{
                  labels[run.state]
                }}</StatusBadge>
                <span v-if="run.unknown"> {{ run.unknown }} 条待核对</span
                ><span v-if="run.message"> {{ run.message }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="subtitle">暂无同步日志。</p>
    </section>
  </template>
</template>

<style scoped>
.sync-controls,
.section-head,
.actions {
  flex-wrap: wrap;
  gap: 12px;
}
.sync-controls,
.sync-table,
.subtitle {
  margin: 16px 0 24px;
}
.sync-table {
  max-height: 380px;
  overflow: auto;
}
.sync-table table {
  width: 100%;
  white-space: nowrap;
}
.sync-table th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: #f5f8fc;
}
.sync-table td:last-child {
  white-space: normal;
  min-width: 165px;
}
button.detail-link {
  border: 0;
  background: none;
  cursor: pointer;
  padding: 0;
}
</style>

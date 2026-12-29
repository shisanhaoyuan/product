<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { Activity, Gauge, RefreshCw, Zap } from '@lucide/vue';
import { request } from '../api/client';
import { errorMessage } from '../utils/display';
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
} from '../composables/useKeepaQuota';

type Status = {
  enabled: boolean;
  configured: boolean;
  seeded: boolean;
  markets: string[];
  deviation: number;
  trend: { start: number; manual: number; patrol: number }[];
  manual_today: number;
  patrol_today: number;
  patrol_speed: number;
  today: Partial<
    Record<'basics' | 'reviews' | 'tokens' | 'successes' | 'errors' | 'unclassified', number>
  > & {
    outcomes?: Partial<
      Record<'no_quote' | 'newer' | 'nonstandard' | 'conflict' | 'technical', number>
    >;
  };
  totals: {
    total: number;
    covered: number;
    pending_review: number;
    failed: number;
    retained: number;
    cooling: number;
    imports: number;
  };
  issues: {
    market: string;
    asin: string;
    checked: number;
    due: number;
    error: string;
    review: string;
  }[];
};
const data = ref<Status>();
const busy = ref(false);
const error = ref('');
const coverage = computed(() => {
  const t = data.value?.totals;
  return t?.total ? ((100 * t.covered) / t.total).toFixed(1) + '%' : '—';
});
const eta = computed(() => {
  const d = data.value;
  if (!d || !d.seeded || !d.totals.total) return '—';
  if (d.totals.total === d.totals.covered) return '已覆盖';
  const left = d.totals.total - d.totals.covered - (d.totals.cooling ?? 0);
  if (!left) return '等待复查';
  if (!d.patrol_speed || patrolState.value !== '已开启') return '—';
  const minutes = Math.ceil((60 * left) / d.patrol_speed);
  return minutes < 60 ? '约 ' + minutes + ' 分钟' : '约 ' + (minutes / 60).toFixed(1) + ' 小时';
});
const max = computed(() =>
  Math.max(1, ...(data.value?.trend.map((b) => b.manual + b.patrol) || [])),
);
const clock = (time: number) =>
  time
    ? new Date(time * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
    : '—';
const hour = (time: number) =>
  new Date(time * 1000).toLocaleTimeString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
  });
const hovered = ref<number>();
const selected = computed(() => data.value?.trend[hovered.value ?? 23]);
async function refresh(force = false) {
  if (busy.value || document.hidden) return;
  busy.value = true;
  error.value = '';
  try {
    if (force) void refreshQuota(true);
    data.value = await request<Status>('/api/admin/keepa');
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
let timer: ReturnType<typeof setInterval>;
function visible() {
  clearInterval(timer);
  if (document.hidden) return;
  void refresh();
  timer = setInterval(refresh, 30000);
}
onMounted(() => {
  visible();
  document.addEventListener('visibilitychange', visible);
});
onUnmounted(() => {
  clearInterval(timer);
  document.removeEventListener('visibilitychange', visible);
});
</script>

<template>
  <div class="page-heading">
    <div>
      <h1>Keepa 价格巡查</h1>
      <p class="subtitle">同站点按子 ASIN 去重，成功后 7 天内复用，仅更新商品库来源价格。</p>
    </div>
    <div class="actions">
      <RouterLink class="btn" to="/integrations">数据接入</RouterLink>
      <button class="btn primary" :disabled="busy || quotaBusy" @click="refresh(true)">
        <RefreshCw :size="14" />刷新统计
      </button>
    </div>
  </div>
  <p v-if="error" role="alert" class="notice">{{ error }}</p>
  <p v-if="!quota && quotaOld" class="notice">暂时无法读取 Keepa 额度，请稍后刷新。</p>
  <template v-if="data">
    <p v-if="quota?.policy_error" class="notice">{{ quota.policy_error }}</p>
    <p v-else-if="!data.configured" class="notice">尚未配置 Keepa 密钥。</p>
    <p v-else-if="data.enabled && !data.seeded" class="notice">
      正在分批登记历史商品，覆盖率按已登记商品计算。
    </p>
    <div class="overview" v-if="quota">
      <section class="card account">
        <div class="row">
          <h2><Zap :size="17" />{{ quotaOld && quota.observed ? '上次余额' : '可用额度' }}</h2>
          <span>{{
            quota.observed
              ? readingTime + (quotaOld ? ' · 已过期' : ' 更新')
              : quota.refreshing
                ? '读取中'
                : '暂无回执'
          }}</span>
        </div>
        <div class="value">{{ balance }} <small v-if="quota.remaining != null">tokens</small></div>
        <div class="row">
          <span
            >每分钟补充 <b>{{ quota.rate ?? '—' }}</b></span
          ><span
            >下次补充 <b>{{ countdown }}</b></span
          >
        </div>
      </section>
      <section class="card">
        <div class="row">
          <h2><Gauge :size="17" />近 60 分钟巡查用量</h2>
          <span>全站共享</span>
        </div>
        <div class="value">
          {{ fmt(quota.hourly_used) }} <small>/ {{ fmt(quota.hourly_limit) }} tokens</small>
        </div>
        <div class="row">
          <progress :value="pct" max="100" aria-label="已用巡查额度" /><span
            >运营预留 <b>{{ fmt(quota.hourly_reserved) }}</b> / 小时</span
          >
        </div>
      </section>
      <section class="card">
        <div class="row">
          <h2><Activity :size="17" />自动巡查</h2>
          <span class="state" :class="{ active: patrolState === '已开启' }">{{ patrolState }}</span>
        </div>
        <div class="value scope">
          {{ quota.markets.join(' / ') }} <small>{{ modeName }} · 含运费</small>
        </div>
        <div class="row">
          <span
            >近 1 小时成功 <b>{{ fmt(data.patrol_speed) }}</b> 个</span
          ><span title="按近一小时成功数量估算，不含保留原价且尚未到复查时间的商品"
            >预计剩余 <b>{{ eta }}</b></span
          >
        </div>
      </section>
    </div>
    <div class="details">
      <section class="card">
        <div class="row">
          <h2>全站用量趋势</h2>
          <span>近 24 小时 · 北京时间</span>
        </div>
        <div class="legend" v-if="selected">
          <span>{{ hour(selected.start) }} – {{ hour(selected.start + 3600) }}</span>
          <span
            ><i class="auto-bar"></i>自动巡查 <b>{{ fmt(selected.patrol) }}</b></span
          >
          <span
            ><i class="manual-bar"></i>运营查询 <b>{{ fmt(selected.manual) }}</b></span
          >
        </div>
        <div class="plot" @mouseleave="hovered = undefined">
          <button
            v-for="(bin, i) in data.trend"
            :key="bin.start"
            type="button"
            :class="{ selected: i === (hovered ?? 23) }"
            :aria-label="hour(bin.start) + '起，巡查 ' + bin.patrol + '，运营查询 ' + bin.manual"
            @focus="hovered = i"
            @blur="hovered = undefined"
            @mouseenter="hovered = i"
            @click="hovered = i"
          >
            <span class="auto-bar" :style="{ height: (100 * bin.patrol) / max + '%' }"></span>
            <span class="manual-bar" :style="{ height: (100 * bin.manual) / max + '%' }"></span>
          </button>
        </div>
        <div class="row axis">
          <span v-for="i in [0, 6, 12, 18]" :key="i">{{ hour(data.trend[i].start) }}</span
          ><span>现在</span>
        </div>
      </section>
      <section class="card">
        <div class="row">
          <h2>今日全站用量</h2>
          <span>北京时间</span>
        </div>
        <div class="value">{{ fmt(data.today.tokens ?? 0) }} <small>tokens</small></div>
        <dl>
          <dt>自动巡查 / 运营查询</dt>
          <dd>{{ fmt(data.patrol_today) }} / {{ fmt(data.manual_today) }}</dd>
          <dt v-if="(data.today.tokens ?? 0) > data.patrol_today + data.manual_today">
            历史未分类
          </dt>
          <dd v-if="(data.today.tokens ?? 0) > data.patrol_today + data.manual_today">
            {{ fmt((data.today.tokens ?? 0) - data.patrol_today - data.manual_today) }}
          </dd>
          <dt>主查询 / Offers 复核</dt>
          <dd>{{ fmt(data.today.basics ?? 0) }} / {{ fmt(data.today.reviews ?? 0) }}</dd>
          <dt>有效报价 / 无可用报价</dt>
          <dd>
            {{ fmt(data.today.successes ?? 0) }} / {{ fmt(data.today.outcomes?.no_quote ?? 0) }}
          </dd>
          <dt>已有新价 / 非标准商品</dt>
          <dd>
            {{ fmt(data.today.outcomes?.newer ?? 0) }} /
            {{ fmt(data.today.outcomes?.nonstandard ?? 0) }}
          </dd>
          <dt>写入冲突 / 系统异常</dt>
          <dd>
            {{ fmt(data.today.outcomes?.conflict ?? 0) }} /
            {{ fmt(data.today.outcomes?.technical ?? 0) }}
          </dd>
          <template v-if="data.today.unclassified ?? data.today.errors">
            <dt title="旧版未区分无报价、保留原价和技术异常">旧版未分类（次）</dt>
            <dd>{{ fmt(data.today.unclassified ?? data.today.errors ?? 0) }}</dd>
          </template>
        </dl>
      </section>
      <section class="card">
        <div class="row">
          <h2>近 7 天覆盖率</h2>
          <span>{{ data.markets.join(' / ') }}</span>
        </div>
        <div class="value">
          {{ coverage
          }}<progress
            :value="data.totals.covered"
            :max="data.totals.total || 1"
            aria-label="七天覆盖率"
          />
        </div>
        <dl>
          <dt>有效报价 / 已登记</dt>
          <dd>{{ fmt(data.totals.covered) }} / {{ fmt(data.totals.total) }}</dd>
          <dt>未覆盖 / 新导入待查</dt>
          <dd>
            {{ fmt(data.totals.total - data.totals.covered) }} / {{ fmt(data.totals.imports) }}
          </dd>
          <dt>保留原价 / 待复核</dt>
          <dd>{{ fmt(data.totals.retained ?? 0) }} / {{ fmt(data.totals.pending_review) }}</dd>
          <dt>异常或旧版未分类</dt>
          <dd>{{ fmt(data.totals.failed - (data.totals.retained ?? 0)) }}</dd>
        </dl>
      </section>
    </div>
    <section class="card">
      <div class="row">
        <h2>保留原价、异常与待复核</h2>
        <small>按计划时间展示前 30 条 · 北京时间</small>
      </div>
      <div class="section-body">
        <p v-if="quota?.mode === 'buybox'" class="subtitle">
          普通 Buy Box 商品价加运费。会员专享、运费不明或无有效报价时保留原价。
        </p>
        <p v-else class="subtitle">
          基础查询含运费，不逐笔核验会员资格。价格偏离达到 {{ data.deviation }}%
          或疑似会员价时追加复核，未确认则保留原价。
        </p>
        <p class="subtitle">
          无可用报价 24 小时后复查，已有更新价格或非标准商品 7 天后复查。无报价不代表缺货。
        </p>
        <table v-if="data.issues.length">
          <thead>
            <tr>
              <th>站点</th>
              <th>ASIN</th>
              <th>原因</th>
              <th>上次成功</th>
              <th>计划复查</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in data.issues" :key="row.market + row.asin">
              <td>{{ row.market }}</td>
              <td>{{ row.asin }}</td>
              <td>{{ row.review || row.error }}</td>
              <td data-label="上次成功">{{ clock(row.checked) }}</td>
              <td data-label="计划复查">{{ data.enabled ? clock(row.due) : '手动查询' }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="empty">暂无保留原价、异常或待复核的商品</p>
      </div>
    </section>
  </template>
</template>

<style scoped>
.overview,
.details {
  display: grid;
  gap: 16px;
  margin-bottom: 16px;
  grid-template-columns: repeat(3, minmax(0, 1fr));
}
.details {
  grid-template-columns: 1.7fr 1fr 1fr;
}
.card {
  border: 1px solid #e0e6ee;
  border-radius: 15px;
  padding: 21px;
  background: white;
  min-width: 0;
  color: #617289;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
  box-shadow: 0 2px 4px #1d395305;
}
.row,
.legend,
h2,
.value {
  display: flex;
  align-items: center;
  gap: 10px;
}
.row {
  justify-content: space-between;
  flex-wrap: wrap;
  font-size: 12px;
}
h2,
b,
dd {
  color: #223a55;
  font-weight: 600;
}
h2 {
  font-size: 15px;
  gap: 7px;
}
h2 svg {
  color: #5786ba;
}
.value {
  font-size: 30px;
  color: #1d354f;
  font-weight: 650;
  margin: 19px 0;
  gap: 10px;
  align-items: baseline;
}
.value small {
  font-size: 13px;
  font-weight: 500;
  color: #647991;
}
.account {
  background: linear-gradient(117deg, #163753, #18536b);
  border-color: transparent;
  color: #c3dce9;
}
.account :is(b, h2, .value) {
  color: white;
}
.account :is(small, svg) {
  color: #90e7d9;
}
.state {
  border-radius: 24px;
  padding: 3px 9px;
  color: #68798e;
  background: #f0f4f9;
}
.active {
  color: #08786c;
  background: #e4f7f2;
}
progress {
  appearance: none;
  height: 7px;
  flex: 1;
  min-width: 50px;
  align-self: center;
  max-width: 100%;
  width: 0;
  border: none;
  border-radius: 8px;
  background: #e9eff5;
  overflow: hidden;
}
progress::-webkit-progress-bar {
  background: #e9eff5;
}
progress::-webkit-progress-value {
  background: #5687d3;
  border-radius: 8px;
}
.value progress::-webkit-progress-value {
  background: #1ba697;
}
dl {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 13px 8px;
  margin: 0;
}
dd {
  margin: 0;
}
.legend {
  margin: 16px 0;
  gap: 14px;
  font-size: 12px;
  flex-wrap: wrap;
}
.legend i {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 3px;
  margin-right: 5px;
}
.auto-bar {
  background: #5486d3;
}
.manual-bar {
  background: #33b9a7;
}
.plot {
  height: 110px;
  display: flex;
  border-bottom: 1px solid #d5dfea;
  background: repeating-linear-gradient(
    to top,
    transparent,
    transparent calc(25% - 1px),
    #eef2f6 calc(25% - 1px),
    #eef2f6 25%
  );
}
.plot button {
  padding: 0 0.55%;
  border: 0;
  background: none;
  flex: 1;
  display: flex;
  flex-direction: column-reverse;
  cursor: pointer;
}
.plot button.selected {
  background: #edf4fc;
}
.plot span {
  width: 100%;
}
.plot .manual-bar {
  border-radius: 3px 3px 0 0;
}
.axis {
  margin-top: 7px;
  color: #77869a;
  font-size: 11px;
}
.section-body {
  overflow: auto;
  padding: 0;
}
.section-body p {
  font-size: 13px;
  margin: 10px 0 16px;
}
table {
  width: 100%;
  border-collapse: collapse;
}
th,
td {
  text-align: left;
  padding: 12px 10px;
  border-bottom: 1px solid #edf1f5;
}
th {
  background: #f5f8fb;
  white-space: nowrap;
  font-weight: 500;
}
td:nth-child(3) {
  color: #384c63;
  min-width: 200px;
}
td:not(:nth-child(3)) {
  white-space: nowrap;
}
@media (max-width: 1120px) {
  .details {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .details .card:first-child {
    grid-column: 1/-1;
  }
  .card {
    padding: 16px;
  }
}
@media (max-width: 840px) {
  .overview,
  .details {
    grid-template-columns: 1fr;
    gap: 12px;
  }
  .value {
    margin: 14px 0;
  }
  .legend {
    gap: 8px;
  }
  .page-heading {
    flex-direction: column;
    align-items: stretch;
    gap: 12px;
  }
  .page-heading > .actions {
    margin: 0;
    justify-content: flex-start;
  }
  table,
  tbody {
    display: block;
  }
  thead {
    display: none;
  }
  tr {
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 7px 10px;
    border-top: 1px solid #edf1f5;
    padding: 12px 0;
  }
  td {
    padding: 0;
    border: none;
  }
  td:nth-child(2) {
    font-weight: 600;
    color: #223a55;
  }
  td:nth-child(n + 3) {
    grid-column: 1/-1;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  td[data-label] {
    display: flex;
    justify-content: space-between;
    font-size: 12px;
  }
  td[data-label]::before {
    content: attr(data-label);
  }
}
</style>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { Activity, Boxes, Gauge, RefreshCw, Play, Pause } from '@lucide/vue';
import StockMonitor from '../components/StockMonitor.vue';
import { refreshMonitor } from '../composables/useStockMonitor';
import { useAuth } from '../composables/useAuth';
import { request } from '../api/client';
import { stockPath, syncList, useStockPatrol, type Market } from '../composables/useStockPatrol';
import { stockPluginDownload, stockPluginVersion } from '../utils/browserCapture';
import { errorMessage } from '../utils/display';

const { auth } = useAuth();
const labels = { in: '有货', low: '不足 5 件', out: '缺货', unknown: '待复核' };
const changes = { lost: '转为不可售', restored: '恢复可售', same: '未变化', unknown: '—' };
type Status = {
  market: Market;
  now: number;
  skus: number;
  stores: number;
  sync: { finished: number; updated: number; message: string } | null;
  totals: Record<
    | 'total'
    | 'covered'
    | 'running'
    | 'issues'
    | 'available'
    | 'low'
    | 'unavailable'
    | 'pending'
    | 'priority',
    number
  >;
  today: Record<'lost' | 'restored' | 'success' | 'speed', number>;
  trend: { start: number; success: number; unknown: number }[];
  review: {
    code: string;
    ready: number;
    running: number;
    total: number;
    page: number;
    pages: number;
    reasons: { code: string; label: string; total: number }[];
    items: {
      asin: string;
      attempted: number;
      due: number;
      until_at: number;
      issue: string;
      rechecks: number;
    }[];
  };
  recent: {
    asin: string;
    at: number;
    state: keyof typeof labels;
    change_kind: keyof typeof changes;
    issue: string;
    evidence: string;
  }[];
};
const patrols = useStockPatrol();
const markets: Market[] = ['US', 'CA'];
const market = ref<Market>(localStorage.getItem('stock-market') === 'CA' ? 'CA' : 'US');
const patrol = computed(() => patrols[market.value]);
const active = computed(() => patrol.value.active);
const busy = ref(false);
const error = ref('');
const data = ref<Status>();
const syncing = computed(
  () =>
    data.value?.sync && !data.value.sync.finished && data.value.now - data.value.sync.updated < 600,
);
const fmt = (n: number) => n.toLocaleString('zh-CN');
const clock = (t: number) =>
  new Date(t * 1000).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
const hour = (t: number) => clock(t).slice(-8, -3);
const coverage = computed(() =>
  data.value?.totals.total ? (100 * data.value.totals.covered) / data.value.totals.total : 0,
);
const maximum = computed(() =>
  Math.max(1, ...(data.value?.trend.map((t) => t.success + t.unknown) ?? [])),
);
const hover = ref<number>();
const selected = computed(() => data.value?.trend[hover.value ?? 23]);
const filter = ref('');
const reviewCode = ref('');
const reviewPage = ref(1);
function showReviews(code: string, page = 1) {
  if (busy.value) return;
  reviewCode.value = code;
  reviewPage.value = page;
  void refresh();
}
const recent = computed(() =>
  data.value?.recent.filter(
    (r) => !filter.value || r.state === filter.value || r.change_kind === filter.value,
  ),
);
let timer: ReturnType<typeof setTimeout>;
let disposed = false;
async function refresh(force = false) {
  if (busy.value || disposed) return;
  const site = market.value;
  clearTimeout(timer);
  busy.value = true;
  error.value = '';
  try {
    if (force) await syncList(site, true);
    const query = new URLSearchParams({
      review_code: reviewCode.value,
      review_page: String(reviewPage.value),
    });
    data.value = await request<Status>(stockPath(site) + '?' + query);
    reviewPage.value = data.value.review.page;
  } catch (e) {
    error.value = errorMessage(e);
    if (data.value) {
      reviewCode.value = data.value.review.code;
      reviewPage.value = data.value.review.page;
    }
  } finally {
    busy.value = false;
    if (!disposed && !document.hidden)
      timer = setTimeout(() => refresh(), syncing.value ? 5000 : active.value ? 10000 : 20000);
  }
}
function visible() {
  clearTimeout(timer);
  if (!document.hidden) void refresh();
}
watch(market, (v) => {
  localStorage.setItem('stock-market', v);
  data.value = undefined;
  filter.value = '';
  reviewCode.value = '';
  reviewPage.value = 1;
  void refresh();
});
watch(active, () => void refresh());
onMounted(() => {
  void refresh();
  document.addEventListener('visibilitychange', visible);
});
onUnmounted(() => {
  disposed = true;
  clearTimeout(timer);
  document.removeEventListener('visibilitychange', visible);
});
</script>
<template>
  <div class="page-heading">
    <div>
      <h1>亚马逊库存巡检</h1>
      <p class="subtitle">
        同站点子 ASIN 只查一次，优先巡检 Keepa 已查商品。仅同步货源状态，不改沃尔玛库存。
      </p>
    </div>
    <div class="actions">
      <RouterLink v-if="auth.user?.catalog_admin" class="btn" to="/integrations"
        >数据接入</RouterLink
      >
      <button
        class="btn"
        :disabled="busy"
        @click="
          refreshMonitor();
          refresh();
        "
      >
        <RefreshCw :size="14" />刷新统计
      </button>
    </div>
  </div>
  <StockMonitor />
  <section class="card controls">
    <div class="row">
      <div class="switch" aria-label="巡检站点">
        <button
          v-for="m in markets"
          :key="m"
          :aria-pressed="market === m"
          :disabled="busy"
          @click="market = m"
        >
          {{ m === 'US' ? '美国 US' : '加拿大 CA' }}
          <span v-if="patrols[m].active" class="in">
            · 本机 {{ patrols[m].work.length }}/{{ patrols[m].parallel }}</span
          >
          <span v-else-if="patrols[m].warning" class="low"> · 请检查</span>
        </button>
      </div>
      <span
        >配送邮编 <b>{{ market === 'CA' ? 'M5V 3L9' : '10001' }}</b></span
      >
      <div class="row tasks">
        <a :href="stockPluginDownload" download>下载库存巡检助手 {{ stockPluginVersion }}</a>
        <label
          >并发
          <select v-model.number="patrol.parallel" :disabled="!!active">
            <option v-for="n in 4" :key="n" :value="n">{{ n }}</option>
          </select></label
        >
        <button class="btn" :disabled="busy || !!syncing" @click="refresh(true)">
          {{ syncing ? '同步中…' : '同步店铺清单' }}
        </button>
        <button v-if="active" class="btn" @click="patrol.stop()">
          <Pause :size="14" />暂停 {{ market }} 巡检
        </button>
        <button v-else class="btn primary" :disabled="!data || busy" @click="patrol.start()">
          <Play :size="14" />开始 {{ market }} 巡检
        </button>
      </div>
    </div>
    <div class="row hint">
      <span
        >{{ data?.sync?.message || '启动时自动读取已绑定店铺的已发布商品'
        }}<template v-if="data?.sync?.finished"> · {{ clock(data.sync.finished) }}</template></span
      >
      <span
        ><template v-if="auth.user?.role === 'stock_patrol'">巡检专用账号 · 长期登录。</template
        >保持本页打开，可切换站点分别启动。每站一个窗口，最多 4 页。</span
      >
    </div>
    <details class="hint">
      <summary>首次安装巡检助手</summary>
      解压到独立文件夹，在浏览器扩展管理中启用开发者模式，选择“加载已解压的扩展程序”。
      回到本页，点击“集物 ·
      库存巡检助手”中的“连接当前商品库网站”，授权后刷新。请勿覆盖商品采集助手。
    </details>
  </section>
  <p v-if="error" class="notice" role="alert">{{ error }}</p>
  <template v-for="site in markets" :key="site">
    <p v-if="patrols[site].warning" class="notice" role="alert">
      {{ site }} · {{ patrols[site].warning }}
    </p>
    <template v-for="w in patrols[site].work" :key="w.asin">
      <p v-if="w.hint" class="notice">
        {{ site }} · {{ w.asin }} · 等待{{ w.hint }}
        <button class="btn small" @click="w.reveal?.()">打开网页处理</button>
      </p>
    </template>
  </template>
  <template v-if="data">
    <div class="overview">
      <section class="card account">
        <div class="row">
          <h2><Boxes :size="17" />巡检范围</h2>
          <span>{{ data.market }} · {{ fmt(data.stores) }} 家店铺</span>
        </div>
        <div class="value">{{ fmt(data.totals.total) }} <small>个独立 ASIN</small></div>
        <div class="row">
          <span
            >关联 <b>{{ fmt(data.skus) }}</b> 个 SKU</span
          ><span
            >每轮减少 <b>{{ fmt(data.skus - data.totals.total) }}</b> 次重复访问</span
          >
        </div>
      </section>
      <section class="card">
        <div class="row">
          <h2><Gauge :size="17" />近 24 小时核实率</h2>
          <span>{{ fmt(data.totals.covered) }} / {{ fmt(data.totals.total) }}</span>
        </div>
        <div class="value">
          {{ data.totals.total ? coverage.toFixed(1) + '%' : '—'
          }}<progress :value="coverage" max="100" aria-label="核实率" />
        </div>
        <div class="row">
          <span
            >到期待查 <b>{{ fmt(data.totals.pending) }}</b></span
          ><span
            >其中 Keepa 优先 <b>{{ fmt(data.totals.priority) }}</b></span
          >
        </div>
      </section>
      <section class="card">
        <div class="row">
          <h2><Activity :size="17" />近 1 小时已核实</h2>
          <span v-if="active" class="state active">本机 · {{ patrol.message }}</span>
        </div>
        <div class="value">{{ fmt(data.today.speed) }} <small>次</small></div>
        <div class="row">
          <span
            >已领取未归还 <b>{{ data.totals.running }}</b></span
          ><span
            >待复核 <b>{{ fmt(data.totals.issues) }}</b></span
          >
        </div>
      </section>
    </div>
    <div class="details">
      <section class="card">
        <div class="row">
          <h2>巡检趋势</h2>
          <span>近 24 个小时段 · 北京时间</span>
        </div>
        <div v-if="selected" class="legend">
          <span>{{ hour(selected.start) }} – {{ hour(selected.start + 3600) }}</span>
          <span
            ><i class="manual-bar"></i>已核实 <b>{{ fmt(selected.success) }}</b></span
          >
          <span
            ><i class="auto-bar"></i>未核实 <b>{{ fmt(selected.unknown) }}</b></span
          >
        </div>
        <div class="plot" @mouseleave="hover = undefined">
          <button
            v-for="(t, i) in data.trend"
            :key="t.start"
            :class="{ selected: i === (hover ?? 23) }"
            :aria-label="hour(t.start) + ' 核实 ' + t.success + '，未核实 ' + t.unknown"
            @mouseenter="hover = i"
            @focus="hover = i"
            @blur="hover = undefined"
            @click="hover = i"
          >
            <span class="manual-bar" :style="{ height: (100 * t.success) / maximum + '%' }"></span>
            <span class="auto-bar" :style="{ height: (100 * t.unknown) / maximum + '%' }"></span>
          </button>
        </div>
        <div class="row axis">
          <span v-for="i in [0, 6, 12, 18]" :key="i">{{ hour(data.trend[i].start) }}</span
          ><span>现在</span>
        </div>
      </section>
      <section class="card">
        <div class="row">
          <h2>今日核实</h2>
          <span>北京时间</span>
        </div>
        <div class="value">{{ fmt(data.today.success) }} <small>次</small></div>
        <dl>
          <dt>转为不可售</dt>
          <dd class="out">{{ fmt(data.today.lost) }}</dd>
          <dt>恢复可售</dt>
          <dd class="in">{{ fmt(data.today.restored) }}</dd>
        </dl>
        <RouterLink class="jump" to="/store-items">查看店铺商品 →</RouterLink>
      </section>
      <section class="card">
        <div class="row">
          <h2>最近有效库存</h2>
          <span>按 ASIN</span>
        </div>
        <dl class="distribution">
          <dt>有货</dt>
          <dd class="in">{{ fmt(data.totals.available) }}</dd>
          <dt>不足 5 件</dt>
          <dd class="low">{{ fmt(data.totals.low) }}</dd>
          <dt>缺货 / 暂不可售</dt>
          <dd class="out">{{ fmt(data.totals.unavailable) }}</dd>
          <dt>尚未核实</dt>
          <dd>
            {{
              fmt(
                data.totals.total -
                  data.totals.available -
                  data.totals.low -
                  data.totals.unavailable,
              )
            }}
          </dd>
        </dl>
      </section>
    </div>
    <section class="card reviews">
      <div class="row">
        <h2>异常复查队列 · {{ market }}</h2>
        <span
          >已到期 <b>{{ fmt(data.review.ready) }}</b
          >　复查中 <b>{{ fmt(data.review.running) }}</b
          >　等待到期
          <b>{{
            fmt(Math.max(0, data.totals.issues - data.review.ready - data.review.running))
          }}</b></span
        >
      </div>
      <div
        class="reasons"
        v-if="data.totals.issues || reviewCode"
        role="group"
        aria-label="按复查原因筛选"
      >
        <button :disabled="busy" :aria-pressed="!reviewCode" @click="showReviews('')">
          全部 {{ fmt(data.totals.issues) }}
        </button>
        <button
          v-for="r in data.review.reasons"
          :key="r.code"
          :aria-pressed="reviewCode === r.code"
          :disabled="busy"
          @click="showReviews(r.code)"
        >
          {{ r.label }} {{ fmt(r.total) }}
        </button>
      </div>
      <div class="section-body">
        <p class="subtitle">
          未核实保留上次有效库存，15 分钟后可自动复查。巡检运行时按到期顺序领取，核实后移出队列。
        </p>
        <table v-if="data.review.items.length">
          <thead>
            <tr>
              <th>上次尝试（北京）</th>
              <th>子 ASIN</th>
              <th>待复核原因</th>
              <th>已复查</th>
              <th>下次复查（北京）</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in data.review.items" :key="r.asin">
              <td>{{ clock(r.attempted) }}</td>
              <td>
                <a
                  :href="
                    'https://www.amazon.' +
                    (market === 'US' ? 'com' : 'ca') +
                    '/dp/' +
                    r.asin +
                    '?th=1&psc=1'
                  "
                  target="_blank"
                  rel="noopener"
                  >{{ r.asin }} ↗</a
                >
              </td>
              <td>{{ r.issue }}</td>
              <td data-label="已复查">{{ r.rechecks }} 次</td>
              <td data-label="下次复查">
                <strong v-if="r.until_at > data.now" class="in">复查中</strong>
                <span v-else-if="r.due <= data.now" class="low">已到期 · 等待领取</span>
                <span v-else>{{ clock(r.due) }}</span>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-else class="empty">{{ reviewCode ? '当前原因已无待复核商品' : '暂无待复核商品' }}</p>
      </div>
      <div v-if="data.review.pages > 1" class="row pager">
        <span
          >共 {{ fmt(data.review.total) }} 件 · 第 {{ data.review.page }} /
          {{ data.review.pages }} 页</span
        >
        <div class="row">
          <button
            class="btn small"
            :disabled="busy || data.review.page === 1"
            @click="showReviews(reviewCode, data.review.page - 1)"
          >
            上一页
          </button>
          <button
            class="btn small"
            :disabled="busy || data.review.page >= data.review.pages"
            @click="showReviews(reviewCode, data.review.page + 1)"
          >
            下一页
          </button>
        </div>
      </div>
    </section>
    <section class="card">
      <div class="row">
        <h2>最近 30 条巡检记录</h2>
        <select v-model="filter" aria-label="筛选最近记录">
          <option value="">全部记录</option>
          <option value="lost">转为不可售</option>
          <option value="restored">恢复可售</option>
          <option v-for="(name, k) in labels" :key="k" :value="k">{{ name }}</option>
        </select>
      </div>
      <div class="section-body">
        <p class="subtitle">剩余不足 5 件按不可售处理。历史记录保留每次巡检和复查的结果。</p>
        <table v-if="recent?.length">
          <thead>
            <tr>
              <th>时间（北京）</th>
              <th>子 ASIN</th>
              <th>库存原文 / 原因</th>
              <th>状态</th>
              <th>变化</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(r, i) in recent" :key="i">
              <td>{{ clock(r.at) }}</td>
              <td>
                <a
                  :href="'https://www.amazon.' + (market === 'US' ? 'com' : 'ca') + '/dp/' + r.asin"
                  target="_blank"
                  rel="noopener"
                  >{{ r.asin }} ↗</a
                >
              </td>
              <td>{{ [r.issue, r.evidence].filter(Boolean).join(' · ') }}</td>
              <td data-label="状态" :class="r.state">{{ labels[r.state] }}</td>
              <td data-label="变化">{{ changes[r.change_kind] }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="empty">{{ filter ? '最近 30 条中没有匹配记录' : '暂无巡检记录' }}</p>
      </div>
    </section>
  </template>
</template>
<style scoped src="./patrol.css"></style>
<style scoped>
.reviews {
  margin-bottom: 16px;
}
.reasons {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 16px 0;
}
.reasons button {
  cursor: pointer;
  padding: 6px 10px;
  border-radius: 7px;
  background: #f5f8fb;
  border: 1px solid #e0e6ee;
  color: #475e79;
  font-size: 12px;
}
.reasons button[aria-pressed='true'] {
  color: #195ea1;
  background: #e9f3ff;
  border-color: #a8caee;
}
.pager {
  margin-top: 12px;
}
.controls {
  margin-bottom: 16px;
  padding: 15px 20px;
}
.switch {
  display: flex;
  padding: 3px;
  background: #edf3f9;
  border-radius: 10px;
}
.switch button {
  background: transparent;
  border: 0;
  padding: 8px 14px;
  color: #627790;
  cursor: pointer;
  border-radius: 8px;
  font-weight: 600;
}
.switch button[aria-pressed='true'] {
  background: white;
  color: #205d9a;
  box-shadow: 0 1px 4px #1d39531c;
}
.switch button:disabled {
  cursor: default;
}
.tasks {
  margin-left: auto;
}
.hint {
  margin-top: 12px;
  line-height: 1.6;
}
select {
  border: 1px solid #dae3ee;
  background: white;
  color: #294561;
  border-radius: 8px;
  padding: 7px;
  font-size: 13px;
}
a {
  color: #2267aa;
}
.jump {
  display: inline-block;
  margin-top: 24px;
}
.in {
  color: #08786c;
}
.out {
  color: #bb4646;
}
.low {
  color: #996612;
}
.distribution {
  margin-top: 26px;
  gap: 18px;
}
.auto-bar {
  background: #eaa858;
}
@media (max-width: 840px) {
  .tasks {
    margin: 0;
  }
  .controls {
    padding: 14px;
  }
  .switch {
    flex-wrap: wrap;
  }
}
</style>

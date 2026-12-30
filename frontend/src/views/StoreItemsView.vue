<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount, computed, nextTick } from 'vue';
import { useRoute } from 'vue-router';
import { loadStoreItemImages, type StoreItemImage } from '../utils/storeItemImages';
import { request } from '../api/client';
import { errorMessage } from '../utils/display';
import ProductImage from '../components/ProductImage.vue';
import { safeUrl } from '../utils/display';


interface Store {
  id: number;
  name: string;
  partner_id: string;
  marketplace: 'US' | 'CA';
}
const stockLabels = { in: '有货', low: '不足 5 件', out: '缺货', unknown: '未知' };
const stockTime = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
});
interface Item extends StoreItemImage {
  comparison: {
    advice: 'up' | 'down' | 'same' | 'unmatched' | 'unknown';
    multiplier: string;
    asin?: string;
    reason?: string;
    cost?: string;
    basis?: string;
    at?: string;
    shipping?: string;
    shipping_error?: string;
    total?: string;
    target_total?: string;
    suggested?: string;
    difference?: string;
    stock: 'lost' | 'restored' | 'same' | 'unknown';
    current_stock?: keyof typeof stockLabels;
    previous_stock?: keyof typeof stockLabels;
    stock_at?: string;
  };
  amazon_url?: string;
  walmart_url?: string;
  walmart_search?: string;
  units?: number;
  refunded?: number | null;
  name: string;
  gtin: string;
  published: string;
  lifecycle: string;
  shipping_rates?: [number, number, number][];
  price: string | null;
  currency: string;
}
interface RaiseProgress {
  id: string;
  state: string;
  message: string;
  total: number;
  part: number;
  parts: number;
  counts: Record<string, number>;
  visible: { id: string; sku: string; target: string; status: string }[];
}
interface Page {
  multiplier: string;
  snapshot?: string;
  raise_plan?: { count: number; fingerprint: string; size: number; interval: number } | null;
  lookup_message?: string;
  as_of?: string;
  cached_at?: number;
  next_page_key?: string;
  items: Item[];
  cursor: string;
  total: number | null;
  partner: string;
  revision: number;
  marketplace: 'US' | 'CA';
  currency: 'USD' | 'CAD';
}
interface Node {
  id: string;
  name: string;
}
interface History {
  id: string;
  sku: string;
  kind: string;
  node: string;
  at: string;
  status: string;
  target: string;
  message: string;
}

const route = useRoute();
// 所有已登录成员都可以修改店铺商品。
const editable = computed(() => true);
const stores = ref<Store[]>([]),
  sid = ref(''),
  search = ref(''),
  data = ref<Page>();
const currency = computed(() =>
  stores.value.find((s) => String(s.id) === sid.value)?.marketplace === 'CA' ? 'CAD' : 'USD',
);
const historyPage = ref(1);
const pendingOnly = ref(false);
const histories = ref<History[]>([]),
  nodes = ref<Node[]>([]);
const busy = ref(false),
  error = ref(''),
  notice = ref('');
const pageKey = ref('');
const cursor = ref('*'),
  pages = ref<string[]>([]);
const dialog = ref<HTMLDialogElement>();
const selection = ref<Item>(),
  kind = ref<'price' | 'stock' | 'retire'>('price');
const node = ref(''),
  expected = ref(''),
  target = ref(''),
  confirmSku = ref('');
const pendingRequest = ref<string>();
const labels: Record<string, string> = {
  price: '修改售价',
  stock: '调整库存',
  retire: '永久下架',
  skipped: '已跳过',
  pending: '结果待确认',
  verified: '平台已确认',
  failed: '未完成',
  PUBLISHED: '已发布',
  UNPUBLISHED: '未发布',
  SYSTEM_PROBLEM: '平台异常',
  READY_TO_PUBLISH: '等待发布',
  IN_PROGRESS: '处理中',
  STAGE: '暂存',
  ACTIVE: '有效',
  RETIRED: '已下架',
};
const post = (data: unknown) => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(data),
});
const base = () => `/api/store-items/${sid.value}`;
const sort = ref('default');
const advice = ref('');
const stock = ref('');
const recommendations = { up: '售价偏低，建议上调', down: '售价偏高，建议下调', same: '价格一致' };
const changes = { lost: '转为不可售', restored: '恢复可售', same: '可售状态未变', unknown: '变化未知' };
const metric = computed(() => sort.value.split('-')[0]!);
const rankProgress = ref('');
let listRequest: AbortController | undefined;
let imageRequest: AbortController | undefined;
const lifetime = new AbortController();
const progress = ref<RaiseProgress | null>(null);
const running = computed(() => !!progress.value && progress.value.state !== 'done');
let progressTimer: ReturnType<typeof setTimeout> | undefined;
let progressRequest: AbortController | undefined;
let loadedSku = '';

function applyPrice(sku: string, value: string) {
  const item = data.value?.items.find(row => row.sku === sku);
  if (!item) return;
  item.price = value;
  const info = item.comparison;
  const price = Math.round(Number(value) * 100);
  const rate = item.shipping_rates?.find(([low, high]) => price >= low && (high < 0 || price <= high));
  const previousFee = info.shipping;
  if (rate && !info.shipping_error && info.shipping != null) {
    info.shipping = (rate[2] / 100).toFixed(2);
    info.total = ((price + rate[2]) / 100).toFixed(2);
  }
  if (previousFee !== info.shipping && info.target_total) {
    info.suggested = undefined;
    info.advice = 'unknown';
    info.reason = '运费分档已变化，请刷新核价';
    return;
  }
  if (!info.suggested || info.reason) return;
  const delta = Math.round(Number(info.suggested) * 100) - price;
  info.advice = delta > 0 ? 'up' : delta < 0 ? 'down' : 'same';
  info.difference = (Math.abs(delta) / 100).toFixed(2);
}

async function readProgress(afterStart = false) {
  clearTimeout(progressTimer);
  progressRequest?.abort();
  const ctrl = progressRequest = new AbortController();
  const params = new URLSearchParams();
  if (running.value || afterStart) data.value?.items.forEach(item => params.append('sku', item.sku));
  try {
    const result = await request<RaiseProgress | null>(base() + '/raises?' + params, { signal: ctrl.signal });
    if (ctrl.signal.aborted || lifetime.signal.aborted) return;
    const wasRunning = running.value || afterStart;
    progress.value = result;
    if (wasRunning && result) {
      if (data.value) data.value.raise_plan = null;
      for (const row of result.visible) {
        if (row.status === 'verified') applyPrice(row.sku, row.target);
      }
      if (!running.value) void history().catch(() => {});
    }
  } catch {
    if (afterStart) notice.value = '已提交任务，正在重试读取进度';
  }
  if (!ctrl.signal.aborted && !lifetime.signal.aborted && (running.value || (afterStart && !progress.value))) {
    progressTimer = setTimeout(() => void readProgress(true), 10000);
  }
}

async function raisePrices() {
  if (busy.value || running.value) return;
  if (!data.value?.raise_plan || loadedSku !== search.value.trim()) {
    advice.value = 'up';
    await load(true);
  }
  const page = data.value;
  const plan = page?.raise_plan;
  if (!plan || !page.snapshot || advice.value !== 'up' || busy.value) return;
  if (!plan.count) {
    notice.value = '当前范围没有可跟涨的商品。';
    return;
  }
  const name = stores.value.find(s => String(s.id) === sid.value)?.name;
  const scope = [loadedSku && 'SKU ' + loadedSku, stock.value && changes[stock.value as keyof typeof changes]].filter(Boolean).join(' · ') || '全店';
  if (!window.confirm(name + ' · ' + currency.value + ' · 倍率 × ' + page.multiplier + '\n' +
      scope + '，跨页共 ' + plan.count + ' 件含运费总价偏低的商品将上调至建议零售价，分 ' +
      Math.ceil(plan.count / plan.size) + ' 批提交。确认提交到沃尔玛？')) return;
  busy.value = true;
  error.value = '';
  try {
    const result = await request<{ total: number }>(base() + '/raises', post({
      snapshot: page.snapshot, fingerprint: plan.fingerprint, sku: loadedSku, stock: stock.value,
    }));
    notice.value = result.total + ' 件商品已加入跟涨队列，可离开页面。';
    page.raise_plan = null;
    await readProgress(true);
    void history().catch(() => {});
  } catch (e) {
    page.raise_plan = null;
    error.value = errorMessage(e);
    void readProgress();
  } finally {
    busy.value = false;
  }
}
onBeforeUnmount(() => {
  lifetime.abort();
  clearTimeout(progressTimer);
  progressRequest?.abort();
  listRequest?.abort();
  imageRequest?.abort();
});
let historySerial = 0;
async function history(page = 1) {
  const serial = ++historySerial;
  const store = sid.value;
  const params = new URLSearchParams({ page: String(page), pending_only: String(pendingOnly.value) });
  const list = await request<History[]>(base() + '/history?' + params, { signal: lifetime.signal });
  if (sid.value === store && serial === historySerial) {
    histories.value = list;
    historyPage.value = page;
  }
}
async function load(reset = false, refresh = false) {
  if (!sid.value || lifetime.signal.aborted) return;
  listRequest?.abort();
  const controller = new AbortController();
  listRequest = controller;
  const signal = controller.signal;
  rankProgress.value = '';
  imageRequest?.abort();
  busy.value = true;
  error.value = '';
  selection.value = undefined;
  if (reset) {
    cursor.value = '*';
    pageKey.value = '';
    pages.value = [];
  }
  try {
    const requestedSku = search.value.trim();
    const params = new URLSearchParams({ cursor: cursor.value, sku: requestedSku });
    if (sort.value === 'default' && !advice.value && !stock.value) {
      if (refresh) params.set('refresh', 'true');
      if (pageKey.value) params.set('page_key', pageKey.value);
      const page = await request<Page>(base() + '?' + params, { signal });
      if (signal.aborted) return;
      data.value = page;
      if (reset && !requestedSku && !refresh) {
        void request(base() + '/ranking?metric=catalog&warm=true', {signal: lifetime.signal}).catch(() => {});
      }
    } else {
      data.value = undefined;
      rankProgress.value = '正在读取店铺统计…';
      const query = new URLSearchParams({
        metric: sort.value === 'default' ? 'catalog' : metric.value,
        direction: sort.value.split('-')[1] || 'asc', advice: advice.value, stock: stock.value,
        page: cursor.value === '*' ? '1' : cursor.value, sku: search.value.trim() });
      if (refresh) query.set('refresh', 'true');
      else if (reset) query.set('retry_failed', 'true');
      type Ranking = (Page & { state: 'ready' }) | { state: 'loading' | 'failed'; message: string };
      while (!signal.aborted) {
        const result = await request<Ranking>(base() + '/ranking?' + query, { signal });
        if (signal.aborted) return;
        if (result.state === 'failed') throw new Error(result.message);
        if (result.state === 'ready') {
          data.value = result;
          break;
        }
        rankProgress.value = result.message;
        // 只有用户发起的查询可以重试旧失败，轮询应展示本轮任务的真实结果。
        query.delete('refresh');
        query.delete('retry_failed');
        await new Promise(resolve => setTimeout(resolve, 1500));
      }
    }
    if (signal.aborted || !data.value) return;
    imageRequest = new AbortController();
    void loadStoreItemImages(sid.value, data.value, imageRequest.signal);
    loadedSku = requestedSku;
    if (reset) {
      void history().catch(() => {});
      void readProgress();
    }
  } catch (e) {
    if (signal.aborted) return;
    data.value = undefined;
    error.value = errorMessage(e);
  } finally {
    if (!signal.aborted) {
      busy.value = false;
      rankProgress.value = '';
    }
  }
}
async function changeStore() {
  clearTimeout(progressTimer);
  progressRequest?.abort();
  progress.value = null;
  data.value = undefined;
  histories.value = [];
  pendingOnly.value = false;
  historyPage.value = 1;
  nodes.value = [];
  search.value = '';
  notice.value = '';
  await load(true);
}
async function next() {
  if (!data.value?.cursor) return;
  pages.value.push(cursor.value);
  pageKey.value = data.value.next_page_key || '';
  cursor.value = data.value.cursor;
  await load();
}
async function edit(item: Item, action: typeof kind.value) {
  selection.value = item;
  kind.value = action;
  node.value = '';
  expected.value = '';
  target.value = '';
  confirmSku.value = '';
  pendingRequest.value = undefined;
  error.value = '';
  notice.value = '';
  await nextTick();
  dialog.value?.showModal();
  if (action === 'price') {
    expected.value = item.price || '';
    target.value = expected.value;
  } else if (action === 'retire') {
    expected.value = item.lifecycle;
    target.value = 'RETIRED';
  } else {
    busy.value = true;
    try {
      nodes.value = await request<Node[]>(base() + '/nodes');
      if (currency.value === 'CAD' && nodes.value.length === 1) {
        node.value = nodes.value[0]!.id;
        await readStock();
      }
    } catch (e) {
      error.value = errorMessage(e);
    } finally {
      busy.value = false;
    }
  }
}
async function readStock() {
  expected.value = '';
  target.value = '';
  pendingRequest.value = undefined;
  if (!node.value || !selection.value) return;
  busy.value = true;
  error.value = '';
  try {
    const value = await request<{ quantity: string }>(
      base() + '/stock?' + new URLSearchParams({ sku: selection.value.sku, node: node.value }),
    );
    expected.value = value.quantity;
    target.value = value.quantity;
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
async function save() {
  if (!selection.value || !data.value || busy.value) return;
  busy.value = true;
  error.value = '';
  pendingRequest.value ||= crypto.randomUUID();
  try {
    const result = await request<{ status: string; message: string }>(
      base() + '/changes',
      post({
        request_id: pendingRequest.value,
        partner: data.value.partner,
        revision: data.value.revision,
        sku: selection.value.sku,
        kind: kind.value,
        expected: expected.value,
        target: String(target.value),
        node: node.value,
        confirm_sku: confirmSku.value,
      }),
    );
    notice.value = result.message;
    if (kind.value === 'price') {
      if (result.status === 'verified') applyPrice(selection.value.sku, String(target.value));
      data.value.raise_plan = null;
    } else if (kind.value === 'retire' && result.status === 'verified') {
      selection.value.lifecycle = 'RETIRED';
      data.value.raise_plan = null;
    }
    selection.value = undefined;
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
  void history().catch(() => {});
}
async function check(h: History) {
  busy.value = true;
  error.value = '';
  try {
    const result = await request<{ status: string; message: string }>(base() + `/changes/${h.id}/check`, post({}));
    notice.value = result.message;
    if (h.kind === 'price' && result.status === 'verified') {
      applyPrice(h.sku, h.target);
      if (data.value) data.value.raise_plan = null;
    }
    await history(historyPage.value);
    void readProgress();
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
onMounted(async () => {
  try {
    stores.value = await request<Store[]>('/api/store-items', { signal: lifetime.signal });
    if (lifetime.signal.aborted) return;
    const initial = route.query.store
      ? stores.value.find(s => String(s.id) === route.query.store)
      : stores.value[0];
    if (initial) {
      sid.value = String(initial.id);
      await load(true);
    } else if (route.query.store) {
      error.value = '该店铺已不可用，请重新选择店铺。';
    }
  } catch (e) {
    if (lifetime.signal.aborted) return;
    error.value = errorMessage(e);
  }
});
</script>
<template>
  <header class="page-heading">
    <div>
      <p class="eyebrow">WALMART / LIVE CATALOG</p>
      <h1>店铺商品管理</h1>
      <p class="subtitle">查看绑定店铺的沃尔玛商品，人工调整售价、分仓库存及下架状态。</p>
    </div>
    <div class="actions">
      <RouterLink :to="{ path: '/store-price-settings', query: { store: sid || undefined } }" class="btn">
        寻店价格设置<span v-if="data?.multiplier"> · 本店 × {{ data.multiplier }}</span>
      </RouterLink>
      <RouterLink to="/listing-stores" class="btn">店铺管理</RouterLink>
    </div>
  </header>
  <form class="live-filters" @submit.prevent="load(true)">
    <label
      >选择店铺<select v-model="sid" :disabled="busy && !rankProgress" @change="changeStore">
        <option value="" disabled>请选择已绑定店铺</option>
        <option v-for="s in stores" :key="s.id" :value="String(s.id)">
          {{ s.name }}（ID {{ s.id }}） · {{ s.marketplace === 'CA' ? '加拿大 CA · CAD' : '美国 US · USD' }}
        </option>
      </select></label
    >
    <label>排序方式
      <select v-model="sort" :disabled="busy && !rankProgress" @change="load(true)">
        <option value="default">平台默认顺序</option>
        <option value="sales-desc">近 30 天销量 · 从高到低</option>
        <option value="sales-asc">近 30 天销量 · 从低到高</option>
        <option value="returns-desc">近 30 天退货 · 从高到低</option>
        <option value="returns-asc">近 30 天退货 · 从低到高</option>
        <option value="refunds-desc">近 30 天已退款件数 · 从高到低</option>
        <option value="refunds-asc">近 30 天已退款件数 · 从低到高</option>
      </select>
    </label>
    <label>调价建议
      <select v-model="advice" :disabled="busy && !rankProgress" @change="load(true)">
        <option value="">全部建议</option>
        <option v-for="(label, key) in recommendations" :key="key" :value="key">{{ label }}</option>
        <option value="unknown">报价或运费待核实</option>
        <option value="unmatched">SKU 未匹配或冲突</option>
      </select>
    </label>
    <label>货源库存变化
      <select v-model="stock" :disabled="busy && !rankProgress" @change="load(true)">
        <option value="">全部变化</option>
        <option v-for="(label, key) in changes" :key="key" :value="key">{{ label }}</option>
      </select>
    </label>
    <label class="sku-search"
      >商品 SKU<input v-model="search" placeholder="输入完整店铺 SKU 精确查询" :disabled="busy"
    /></label>
    <button class="btn primary" :disabled="busy || !sid">
      {{ busy ? '正在查询…' : '查询' }}
    </button>
    <button type="button" class="btn" :disabled="busy || !sid" @click="load(true, true)">刷新平台数据</button>
    <button type="button" class="btn primary" :disabled="busy || !data || running || !data.multiplier"
      @click="raisePrices">{{ running ? '跟涨处理中' : '一键跟涨' }}{{ !running && data?.raise_plan ? '（' + data.raise_plan.count + '）' : '' }}</button>
  </form>
  <p v-if="data && !data.multiplier" class="notice">本店存在多个历史倍率，请到「寻店价格设置」确认共用倍率。</p>
  <div v-if="progress" class="notice raise-status" role="status">
    <strong>{{ running ? '跟涨中' : '最近一次跟涨' }} · 第 {{ progress.part }} / {{ progress.parts }} 批</strong>
    <span>共 {{ progress.total }} 件 · 已确认 {{ progress.counts.verified || 0 }} · 排队或待确认 {{ progress.counts.pending || 0 }}
      · 跳过 {{ progress.counts.skipped || 0 }} · 失败 {{ progress.counts.failed || 0 }}</span>
    <span>{{ progress.message }}</span>
  </div>
  <p v-if="!stores.length && !busy" class="notice">
    暂无已绑定并验证的店铺，请先到店铺管理完成绑定。
  </p>
  <p v-if="sort === 'default' && data?.cached_at" class="muted">更新于 {{ new Date(data.cached_at * 1000).toLocaleString('zh-CN') }}</p>
  <p v-if="rankProgress" class="notice" role="status">{{ rankProgress }}…</p>
  <p v-if="sort === 'default' && data?.as_of" class="muted">
    全店商品更新于 {{ new Date(data.as_of).toLocaleString('zh-CN') }} · 按商品库最新采购价对比
  </p>
  <p v-if="sort !== 'default' && data?.as_of" class="muted">
    截至 {{ new Date(data.as_of).toLocaleString('zh-CN') }} 的近 30 天 ·
    {{ metric === 'sales' ? '按下单时间，统计已发货及已送达件数' : '按申请时间，统计退货申请件数，剔除已取消的退货' }}
  </p>
  <p v-if="error" class="error-box" role="alert">{{ error }}</p>
  <p v-if="notice" class="notice" role="status">{{ notice }}</p>
  <section v-if="data" class="section">
    <div class="section-head">
      <h2>沃尔玛商品</h2>
      <span>本页 {{ data.items.length }} 件 · {{ data.total ?? '—' }} 件总记录</span>
    </div>
    <div class="table-scroll">
      <table class="data-table">
        <thead>
          <tr>
            <th class="image-column">图片</th>
            <th>商品 / SKU</th>
            <th v-if="sort !== 'default'">{{ metric === 'sales' ? '销量（件）' : '申请退货（件）' }}</th>
            <th v-if="metric === 'returns' || metric === 'refunds'">已退款（件）</th>
            <th>库存变化</th>
            <th>沃尔玛售价</th>
            <th>沃尔玛运费</th>
            <th>调价建议 / {{ currency }}</th>
            <th>平台状态</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in data.items" :key="item.sku">
            <td class="image-column">
              <a
                v-if="safeUrl(item.image)"
                :href="safeUrl(item.image)"
                target="_blank"
                rel="noopener noreferrer"
                class="offer-thumbnail"
                :aria-label="'查看商品图片：' + (item.name || item.sku)"
              >
                <ProductImage thumbnail :src="item.image" :alt="item.name || item.sku" />
              </a>
              <div v-else class="offer-thumbnail">
                <ProductImage
                  :alt="item.name || item.sku"
                  :placeholder="
                    item.image_status === 'loading'
                      ? '正在获取图片…'
                      : item.image_status === 'unavailable'
                        ? '图片查询暂不可用'
                        : '平台暂未提供图片'
                  "
                />
              </div>
              <small v-if="item.image_source === 'submitted'" class="image-origin"
                >上架提交图</small
              >
            </td>
            <td class="live-product">
              <strong>{{ item.name || '平台未返回名称' }}</strong
              ><code>{{ item.sku }}</code
              ><small v-if="item.gtin">GTIN {{ item.gtin }}</small>
              <div class="product-links">
                <a
                  v-if="safeUrl(item.walmart_url || item.walmart_search)"
                  :href="safeUrl(item.walmart_url || item.walmart_search)"
                  target="_blank"
                  rel="noopener noreferrer"
                >{{ item.walmart_url ? '沃尔玛商品' : '沃尔玛按 GTIN 搜索' }} ↗</a>
                <span v-else class="muted">暂无沃尔玛商品链接</span>
                <a
                  v-if="safeUrl(item.amazon_url)"
                  :href="safeUrl(item.amazon_url)"
                  target="_blank"
                  rel="noopener noreferrer"
                >亚马逊原商品<template v-if="item.comparison.asin"> · {{ item.comparison.asin }}</template> ↗</a>
              </div>
            </td>
            <td v-if="sort !== 'default'">{{ item.units }}</td>
            <td v-if="metric === 'returns' || metric === 'refunds'">{{ item.refunded ?? '未提供' }}</td>
            <td class="live-price stock-change">
              <strong class="stock-badge" :class="item.comparison.stock">{{ changes[item.comparison.stock] }}</strong>
              <span v-if="item.comparison.current_stock" class="stock-detail">
                <template v-if="item.comparison.previous_stock && item.comparison.previous_stock !== item.comparison.current_stock">
                  {{ stockLabels[item.comparison.previous_stock] }} →
                </template>
                {{ stockLabels[item.comparison.current_stock] }}
              </span>
              <span v-else>{{ item.comparison.asin ? '暂无库存记录' : '未匹配商品' }}</span>
              <time v-if="item.comparison.stock_at && Number.isFinite(Date.parse(item.comparison.stock_at))"
                :datetime="item.comparison.stock_at" title="最近一次货源库存记录">{{ stockTime.format(Date.parse(item.comparison.stock_at)) }}</time>
            </td>
            <td class="live-price"><strong>{{ item.currency }} {{ item.price ?? '未知' }}</strong></td>
            <td class="live-price" :title="item.comparison.shipping_error || '沃尔玛店铺配送模板 · 单件买家运费'">
              <strong v-if="item.comparison.shipping != null">
                {{ item.currency }} {{ item.comparison.shipping }}{{ item.comparison.shipping === '0.00' ? '（包邮）' : '' }}
              </strong>
              <small v-else class="muted">{{ item.comparison.shipping_error || '运费待核实' }}</small>
              <div v-if="item.comparison.total">含运费总价 {{ item.comparison.total }}</div>
            </td>
            <td class="price-watch">
              <strong v-if="item.comparison.reason" class="muted">{{ item.comparison.reason }}</strong>
              <strong v-else-if="item.comparison.advice !== 'unknown' && item.comparison.advice !== 'unmatched'" :class="item.comparison.advice">
                {{ recommendations[item.comparison.advice] }}
                {{ item.comparison.advice === 'same' ? '' : item.comparison.difference }}
              </strong>
              <template v-if="item.comparison.cost">
                <div :title="item.comparison.basis">
                  成本 {{ item.comparison.cost }} × {{ item.comparison.multiplier }}
                  → 目标总价 <b>{{ item.comparison.target_total }}</b>
                </div>
                <div v-if="item.comparison.suggested">
                  减运费 {{ item.comparison.shipping }} → 建议零售价 <b>{{ item.comparison.suggested }}</b>
                </div>
                <small class="muted">{{ item.comparison.basis }}
                  <template v-if="item.comparison.at"> · 入库 {{ new Date(item.comparison.at).toLocaleString('zh-CN') }}</template>
                </small>
              </template>
            </td>
            <td>
              <span class="live-status" :class="{ retired: item.lifecycle === 'RETIRED' }">{{
                labels[item.published] || item.published || '未知'
              }}</span>
              <p class="muted">{{ labels[item.lifecycle] || item.lifecycle }}</p>
            </td>
            <td>
              <div class="live-actions">
                <button
                  class="btn small"
                  :disabled="
                    busy ||
                    !editable ||
                    item.lifecycle === 'RETIRED' ||
                    item.currency !== currency ||
                    item.price === null
                  "
                  @click="edit(item, 'price')"
                >
                  修改售价
                </button>
                <button class="btn small" :disabled="busy" @click="edit(item, 'stock')">
                  {{ editable ? '库存 / 调整' : '查看库存' }}
                </button>
                <button
                  class="btn small retire"
                  :disabled="busy || !editable || item.lifecycle === 'RETIRED'"
                  @click="edit(item, 'retire')"
                >
                  下架
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-if="!data.items.length" class="empty">{{ data.lookup_message || '沃尔玛未返回匹配商品。' }}</p>
    <div class="section-body actions">
      <button class="btn" :disabled="busy || !pages.length" @click="load(true)">返回首页</button>
      <span>第 {{ pages.length + 1 }} 页</span>
      <button class="btn" :disabled="busy || !data.cursor || !!search.trim()" @click="next">
        下一页
      </button>
    </div>
  </section>
  <dialog
    v-if="selection"
    ref="dialog"
    class="section edit-offer"
    aria-labelledby="edit-title"
    @cancel.prevent="!busy && (selection = undefined)"
  >
    <div class="section-head">
      <h2 id="edit-title">{{ labels[kind] }} · {{ selection.sku }}</h2>
      <button
        class="btn small"
        aria-label="关闭编辑"
        :disabled="busy"
        @click="selection = undefined"
      >
        ×
      </button>
    </div>
    <div class="section-body">
      <p v-if="error" class="error-box" role="alert">{{ error }}</p>
      <p>
        <strong>{{ stores.find((s) => String(s.id) === sid)?.name }}</strong> · {{ selection.name }}
      </p>
      <p v-if="kind === 'retire'" class="notice">
        下架会停用此 SKU，沃尔玛可能需要最多 48 小时处理。若只是暂时停售，可将对应仓库库存设为 0。
      </p>
      <div class="offer-fields">
        <label v-if="kind === 'stock'"
          >发货仓<select v-model="node" :disabled="busy" @change="readStock">
            <option value="">请选择仓库</option>
            <option v-for="n in nodes" :key="n.id" :value="n.id">
              {{ n.name }}{{ currency === 'CAD' ? '' : ' · ' + n.id }}
            </option>
          </select></label
        >
        <p>
          沃尔玛当前值：<strong>{{ labels[expected] || expected || '请先读取' }}</strong>
        </p>
        <p v-if="kind === 'price' && selection.comparison.total">
          当前总价 {{ selection.comparison.total }}（含买家运费 {{ selection.comparison.shipping }}）
          <template v-if="selection.comparison.target_total"> · 目标总价 {{ selection.comparison.target_total }}</template>
        </p>
        <button v-if="kind === 'price' && selection.comparison.suggested && !selection.comparison.reason"
          type="button" class="btn small" :disabled="busy"
          @click="target = selection.comparison.suggested; pendingRequest = undefined">
          填入建议零售价 {{ selection.comparison.suggested }}
        </button>
        <label v-if="kind !== 'retire'"
          >{{ kind === 'price' ? `新售价（${currency}）` : '新库存数量'
          }}<input
            :value="target"
            type="number"
            :min="kind === 'price' ? 0.01 : 0"
            :step="kind === 'price' ? 0.01 : 1"
            :disabled="busy || !editable"
            @input="
              target = ($event.target as HTMLInputElement).value;
              pendingRequest = undefined;
            "
        /></label>
        <label v-else>输入完整 SKU 确认下架<input v-model="confirmSku" :disabled="busy" /></label>
        <button
          v-if="editable"
          class="btn primary"
          :disabled="
            busy ||
            !expected ||
            !target ||
            selection.lifecycle === 'RETIRED' ||
            (kind === 'retire' && confirmSku !== selection.sku)
          "
          @click="save"
        >
          {{ busy ? '处理中…' : '确认提交到沃尔玛' }}
        </button>
      </div>
    </div>
  </dialog>
  <section v-if="histories.length || pendingOnly || historyPage > 1" class="section offer-history">
    <div class="section-head">
      <h2>最近操作记录</h2>
      <div class="actions">
        <label><input type="checkbox" v-model="pendingOnly" @change="history()" /> 只看待确认</label>
        <button class="btn small" :disabled="historyPage === 1" @click="history(historyPage-1)">上一页</button>
        <span>第 {{ historyPage }} 页</span>
        <button class="btn small" :disabled="histories.length < 50" @click="history(historyPage+1)">下一页</button>
      </div>
    </div>
    <div class="table-scroll">
      <table class="data-table">
        <thead>
          <tr>
            <th>时间 / SKU</th>
            <th>操作与目标</th>
            <th>处理结果</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="h in histories" :key="h.id">
            <td>
              {{ new Date(h.at).toLocaleString('zh-CN') }}
              <p>
                <code>{{ h.sku }}</code>
              </p>
            </td>
            <td>
              {{ labels[h.kind] }} → {{ labels[h.target] || h.target }}
              <p class="muted">{{ h.node }}</p>
            </td>
            <td>
              {{ labels[h.status] || h.status }}
              <p class="history-message">{{ h.message }}</p>
            </td>
            <td>
              <button
                v-if="h.status === 'pending' && editable"
                class="btn small"
                :disabled="busy"
                @click="check(h)"
              >
                回读核对
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
<style scoped>
.raise-status { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
.live-filters {
  display: flex;
  gap: 16px;
  align-items: end;
  flex-wrap: wrap;
  background: #eaf0f6;
  border: 1px solid #d8e2ed;
  border-radius: 14px;
  padding: 20px;
  margin-bottom: 24px;
}
.live-filters label,
.offer-fields label {
  display: grid;
  gap: 8px;
  color: #526a83;
  font-weight: 600;
}
.live-filters select,
.live-filters input,
.offer-fields select,
.offer-fields input {
  padding: 11px 14px;
  background: white;
  border: 1px solid #cbd8e5;
  border-radius: 9px;
  min-width: 200px;
}
.sku-search {
  flex: 1;
}
.live-product {
  min-width: 240px;
  max-width: 440px;
  white-space: normal;
}
.live-product strong,
.live-product code,
.live-product small {
  display: block;
  margin-bottom: 7px;
  overflow-wrap: anywhere;
}
.live-product code,
.live-product small {
  color: var(--muted);
}
.stock-change span,
.stock-change time {
  display: block;
  color: var(--muted);
}
.stock-change .stock-detail { color: #354c6c; }
.stock-badge.lost { color: #ac3025; }
.stock-badge.restored { color: #096448; }
.stock-badge.unknown { color: var(--muted); }
.product-links {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 18px;
}
.product-links a[href] {
  display: inline-block;
  color: #155ea8;
  font-weight: 600;
  text-decoration: underline;
  text-underline-offset: 3px;
}
.product-links a[href]:hover,
.product-links a[href]:focus-visible {
  color: #0a4078;
}
.price-watch {
  white-space: nowrap;
  line-height: 1.8;
  font-variant-numeric: tabular-nums;
}
.price-watch .up { color: #b33525; }
.price-watch .down { color: #155ea8; }
.price-watch .same { color: #127052; }
.price-watch .unknown { color: var(--muted); }
.price-watch strong.muted { display: block; max-width: 22em; white-space: normal; }
.live-price {
  white-space: nowrap;
  line-height: 1.8;
  font-variant-numeric: tabular-nums;
}
.live-price strong { font-size: 17px; font-weight: 650; }
.live-status {
  padding: 5px 10px;
  border-radius: 20px;
  background: #eaf1fa;
  color: #426488;
}
.live-status.retired {
  background: #f9e8e8;
  color: #9b4040;
}
.live-actions {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}
.retire {
  color: #a74a4a;
  background: #fcf1f0;
}
.offer-history {
  margin-top: 24px;
}
.edit-offer {
  width: min(760px, calc(100vw - 32px));
  max-height: 85vh;
  overflow: auto;
  border: 1px solid #d8e2ed;
  border-radius: 16px;
  padding: 0;
  color: var(--ink);
}
.edit-offer::backdrop {
  background: #283a4d55;
}
.offer-fields {
  display: flex;
  align-items: end;
  flex-wrap: wrap;
  gap: 20px;
}
.history-message {
  white-space: normal;
  max-width: 420px;
  color: var(--muted);
}
@media (max-width: 700px) {
  .live-filters label,
  .live-filters button,
  .offer-fields label {
    width: 100%;
  }
}
</style>

<style scoped>
.raise-status { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
.edit-offer .section-head {
  padding: 20px 24px;
  margin: 0;
}
.edit-offer .section-body {
  padding: 20px 24px 28px;
}
</style>

<style scoped>
.raise-status { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
.image-column {
  width: 112px;
  min-width: 112px;
}
.offer-thumbnail {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 80px;
  height: 80px;
  border: 1px solid #dce4ec;
  border-radius: 10px;
  background: #fff;
  overflow: hidden;
}
a.offer-thumbnail:hover {
  border-color: #819fbd;
  box-shadow: 0 3px 12px #526c851a;
}
.offer-thumbnail :deep(img) {
  width: 100%;
  height: 100%;
  object-fit: contain;
}
.offer-thumbnail :deep(.image-placeholder) {
  width: 100%;
  height: 100%;
  font-size: 10px;
}
.image-origin {
  display: block;
  margin-top: 6px;
  color: var(--muted);
  font-size: 11px;
}
</style>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { request } from '../api/client';
import { errorMessage, safeUrl } from '../utils/display';
import ProductImage from '../components/ProductImage.vue';

interface Store { id: number; name: string; marketplace: string }
interface Coverage extends Store { state: string; synced_at: string; data_as_of: string; message: string }
interface Item {
  spu_key: string; mapped: number; listing_id: string; source: string; asin: string;
  title: string; image: string; source_url: string; units: number; store_count: number; sku_count: number; rank: number;
}
interface Ranking {
  items: Item[]; total: number; units: number; spu_count: number; unmapped: number;
  stores: Store[]; coverage: Coverage[]; page: number; page_size: number;
}
interface Detail { sku: string; store_name: string; marketplace: string; units: number; title: string }
const month = ref(new Date().toISOString().slice(0, 7));
const maxMonth = month.value;
const store = ref('0');
const market = ref('');
const input = ref('');
const search = ref('');
const page = ref(1);
const data = ref<Ranking>();
const stores = ref<Store[]>([]);
const loading = ref(false);
const syncing = ref(false);
const error = ref('');
const expanded = ref('');
const detail = ref<{ items: Detail[]; total: number }>();
const detailPage = ref(1);
const detailLoading = ref(false);
const detailError = ref('');
let alive = true;
let controller: AbortController | undefined;
let detailController: AbortController | undefined;
const syncController = new AbortController();
let timer: ReturnType<typeof setTimeout> | undefined;
const active = computed(() => data.value?.coverage.some(s => ['queued', 'running'].includes(s.state)) ?? false);
const covered = computed(() => data.value?.coverage.filter(s => s.synced_at).length ?? 0);
const stale = computed(() => data.value?.coverage.some(s => s.state !== 'ready') ?? true);
const pageCount = computed(() => Math.max(1, Math.ceil((data.value?.total ?? 0) / 20)));
const filteredStores = computed(() => stores.value.filter(s => !market.value || s.marketplace === market.value));
const states: Record<string, string> = { missing: '未同步', queued: '等待同步', running: '同步中', ready: '已同步', failed: '同步失败' };
const number = (value: number | undefined) => (value ?? 0).toLocaleString('zh-CN');
const date = (value: string) => value ? new Date(value).toLocaleString('zh-CN') : '—';
function params() {
  return new URLSearchParams({ month: month.value, store_id: store.value, marketplace: market.value });
}
function closeDetail() {
  detailController?.abort();
  expanded.value = '';
  detail.value = undefined;
  detailError.value = '';
  detailLoading.value = false;
}
function schedule() {
  clearTimeout(timer);
  if (alive && active.value && !document.hidden) timer = setTimeout(() => load(true), 5000);
}
async function load(quiet = false) {
  controller?.abort();
  const own = new AbortController();
  controller = own;
  if (!quiet) loading.value = true;
  error.value = '';
  const query = params();
  query.set('page', String(page.value));
  query.set('search', search.value);
  try {
    const next = await request<Ranking>('/api/sales-ranking?' + query, { signal: own.signal });
    if (!alive || own.signal.aborted) return;
    if (expanded.value && JSON.stringify(next.coverage.map(s => s.synced_at)) !== JSON.stringify(data.value?.coverage.map(s => s.synced_at))) closeDetail();
    data.value = next;
    stores.value = next.stores;
    if (page.value > pageCount.value) { page.value = pageCount.value; await load(); return; }
  } catch (e) {
    if (alive && !own.signal.aborted) error.value = errorMessage(e);
  } finally {
    if (alive && !own.signal.aborted) { loading.value = false; schedule(); }
  }
}
function query(reset = true) {
  clearTimeout(timer);
  closeDetail();
  if (reset) page.value = 1;
  data.value = undefined;
  void load();
}
function changeMarket() { store.value = '0'; query(); }
function find() { search.value = input.value.trim(); query(); }
async function sync(sid = store.value) {
  syncing.value = true;
  error.value = '';
  const query = params();
  query.set('store_id', sid);
  try {
    await request('/api/sales-ranking/sync?' + query, { method: 'POST', signal: syncController.signal });
    if (alive) { closeDetail(); await load(true); }
  } catch (e) {
    if (alive) error.value = errorMessage(e);
  } finally { if (alive) syncing.value = false; }
}
async function openDetail(key: string, targetPage = 1) {
  if (key === expanded.value && targetPage === detailPage.value) { closeDetail(); return; }
  detailController?.abort();
  const own = new AbortController();
  detailController = own;
  expanded.value = key;
  detailPage.value = targetPage;
  detail.value = undefined;
  detailLoading.value = true;
  detailError.value = '';
  const query = params();
  query.set('spu_key', key);
  query.set('page', String(targetPage));
  try {
    const next = await request<{ items: Detail[]; total: number }>('/api/sales-ranking/details?' + query, { signal: own.signal });
    if (alive && !own.signal.aborted) detail.value = next;
  } catch (e) {
    if (alive && !own.signal.aborted) detailError.value = errorMessage(e);
  } finally { if (alive && !own.signal.aborted) detailLoading.value = false; }
}
function visibility() {
  clearTimeout(timer);
  if (!document.hidden && active.value) void load(true);
}
onMounted(() => { void load(); document.addEventListener('visibilitychange', visibility); });
onBeforeUnmount(() => {
  alive = false;
  clearTimeout(timer);
  controller?.abort();
  detailController?.abort();
  syncController.abort();
  document.removeEventListener('visibilitychange', visibility);
});
</script>

<template>
  <section class="sales-page">
    <header class="sales-heading">
      <div><p class="eyebrow">MONTHLY BESTSELLERS</p><h1>商品销量总榜</h1><p>合并各店铺与全部变体，按主商品 SPU 查看每月畅销排名。</p></div>
      <button class="btn primary" :disabled="syncing || !data?.coverage.length" @click="sync()">{{ syncing ? '正在加入队列…' : '同步所选店铺月销量' }}</button>
    </header>
    <form class="sales-filters" @submit.prevent="find">
      <label>统计月份 <input aria-label="统计月份" v-model="month" type="month" min="2020-01" :max="maxMonth" required @change="query()" /></label>
      <label>站点 <select aria-label="站点" v-model="market" @change="changeMarket"><option value="">全部站点</option><option value="US">美国</option><option value="CA">加拿大</option></select></label>
      <label>店铺 <select aria-label="店铺" v-model="store" @change="query()"><option value="0">全部店铺</option><option v-for="s in filteredStores" :key="s.id" :value="String(s.id)">{{ s.name }} · {{ s.marketplace }}</option></select></label>
      <label class="search">商品检索 <input v-model="input" placeholder="商品标题 / ASIN / 店铺 SKU" maxlength="200" /></label>
      <button class="btn" type="submit" :disabled="loading">查询</button>
      <button class="btn" type="button" :disabled="loading" @click="closeDetail(); load()">刷新缓存结果</button>
    </form>
    <p class="sales-note">统计口径：UTC 自然月内创建订单中，当前已发货 / 已送达的件数；不含待发货、取消数量，不扣退货。历史月份受沃尔玛接口可查询范围限制，跨月发货可重新同步补齐。</p>
    <p v-if="error" class="sales-error" role="alert">{{ error }} <button class="btn" @click="load()">重试读取</button></p>
    <div class="sales-metrics" :aria-busy="loading">
      <article><span>已缓存销售件数</span><strong>{{ number(data?.units) }}</strong></article>
      <article><span>有销量的主商品</span><strong>{{ number(data?.spu_count) }} <small>SPU</small></strong></article>
      <article><span>已有数据的店铺</span><strong>{{ covered }} <small>/ {{ data?.coverage.length ?? 0 }}</small></strong></article>
      <article><span>待关联商品</span><strong>{{ number(data?.unmapped) }} <small>店铺 SKU</small></strong></article>
    </div>
    <details v-if="data?.coverage.length" class="sales-coverage" :open="stale">
      <summary>{{ active ? '正在后台同步，完成后自动更新' : stale ? '部分店铺未同步或同步失败，当前榜单可能不完整' : '店铺数据已就绪' }} · 查看各店铺同步状态</summary>
      <div v-for="s in data.coverage" :key="s.id" class="coverage-row">
        <strong>{{ s.name }} <small>{{ s.marketplace }}</small></strong>
        <span :class="{ 'sales-error': s.state === 'failed' }">{{ states[s.state] || s.state }}{{ s.message ? ' · ' + s.message : '' }}</span>
        <small>{{ s.synced_at ? '数据读取截止 ' + date(s.data_as_of) + '；同步完成 ' + date(s.synced_at) : '暂无缓存' }}</small>
        <button v-if="['missing', 'failed'].includes(s.state)" class="btn" :disabled="syncing" @click="sync(String(s.id))">{{ s.state === 'failed' ? '重试' : '同步' }}</button>
      </div>
    </details>
    <p v-if="data?.unmapped" class="sales-note">“待关联”按店铺 SKU 独立列出，计入销售件数；未猜测其主商品归属。补齐商品关联后重新同步可合并。</p>
    <div class="sales-table-wrap">
      <table class="sales-table">
        <thead><tr><th>排名</th><th>主商品 / SPU</th><th>销售件数</th><th>出单店铺</th><th>店铺 SKU 数</th><th>明细</th></tr></thead>
        <tbody>
          <template v-for="item in data?.items ?? []" :key="item.spu_key">
            <tr>
              <td><span class="rank" :class="{ top: item.rank <= 3 }">{{ item.rank }}</span></td>
              <td><div class="sales-product"><ProductImage thumbnail :src="item.image" :listing-id="item.listing_id" /><div><strong>{{ item.title }}</strong><p>{{ item.source }} {{ item.asin }} <span v-if="!item.mapped" class="unmapped">待关联</span></p><a v-if="safeUrl(item.source_url)" :href="safeUrl(item.source_url)" target="_blank" rel="noopener noreferrer">查看原商品 ↗</a></div></div></td>
              <td class="units">{{ number(item.units) }}</td><td>{{ item.store_count }}</td><td>{{ item.sku_count }}</td>
              <td><button class="btn" :aria-expanded="expanded === item.spu_key" @click="openDetail(item.spu_key)">{{ expanded === item.spu_key ? '收起' : '展开' }}</button></td>
            </tr>
            <tr v-if="expanded === item.spu_key" class="detail-row"><td colspan="6">
              <p v-if="detailLoading">正在读取缓存明细…</p><p v-if="detailError" class="sales-error">{{ detailError }}</p>
              <table v-if="detail" class="detail-table"><thead><tr><th>店铺</th><th>站点</th><th>SKU</th><th>销量</th></tr></thead><tbody><tr v-for="(d, i) in detail.items" :key="i"><td>{{ d.store_name }}</td><td>{{ d.marketplace }}</td><td>{{ d.sku }}</td><td>{{ number(d.units) }}</td></tr></tbody></table>
              <div v-if="detail && detail.total > 50" class="pager"><button class="btn" :disabled="detailPage <= 1" @click="openDetail(item.spu_key, detailPage - 1)">上一页</button><span>{{ detailPage }} / {{ Math.ceil(detail.total / 50) }}</span><button class="btn" :disabled="detailPage * 50 >= detail.total" @click="openDetail(item.spu_key, detailPage + 1)">下一页</button></div>
            </td></tr>
          </template>
          <tr v-if="!data?.items.length"><td colspan="6" class="empty">{{ loading ? '正在读取月度缓存…' : !data?.coverage.length ? '请先在店铺管理绑定并验证沃尔玛店铺' : !covered ? '暂无月度缓存，点击“同步所选店铺月销量”开始统计' : search ? '没有匹配的商品' : '已同步店铺在此月份暂无符合口径的销量' }}</td></tr>
        </tbody>
      </table>
    </div>
    <footer class="pager"><span>共 {{ number(data?.total) }} 项 · 按销量从高到低</span><button class="btn" :disabled="page <= 1 || loading" @click="page--; query(false)">上一页</button><label>第 <input aria-label="跳转页码" v-model.number="page" type="number" min="1" :max="pageCount" @change="page = Math.max(1, Math.min(pageCount, Math.trunc(Number(page) || 1))); query(false)" /> / {{ pageCount }} 页</label><button class="btn" :disabled="page >= pageCount || loading" @click="page++; query(false)">下一页</button></footer>
  </section>
</template>

<style scoped>
.sales-page { display: grid; gap: 18px; padding-bottom: 30px; color: #243247; }
.sales-heading { display: flex; justify-content: space-between; align-items: center; gap: 20px; flex-wrap: wrap; }
.sales-heading h1 { margin: 4px 0 8px; font-size: 28px; letter-spacing: -.6px; }
.sales-heading p { margin: 0; color: #64748b; }
.sales-heading .eyebrow { color: #54836e; font-size: 11px; letter-spacing: 2px; font-weight: 700; }
.btn { border: 1px solid #dce4e9; background: white; border-radius: 8px; padding: 9px 13px; cursor: pointer; color: #334155; font: inherit; font-size: 13px; white-space: nowrap; }
.btn:hover { background: #f0f6f3; border-color: #a4c3b4; }
.btn:disabled { opacity: .5; cursor: default; }
.btn.primary { background: #25654d; color: white; border-color: #25654d; padding: 12px 18px; }
.sales-filters { display: flex; align-items: end; gap: 12px; flex-wrap: wrap; background: white; border: 1px solid #e2e8ee; padding: 18px; border-radius: 12px; }
.sales-filters label { display: grid; gap: 7px; color: #64748b; font-size: 12px; }
.sales-filters .search { flex: 1; min-width: 220px; }
input, select { border: 1px solid #dce4e9; border-radius: 7px; padding: 9px 10px; color: #243247; background: white; font: inherit; font-size: 13px; min-height: 36px; }
.sales-note { margin: 0; font-size: 12px; line-height: 1.8; color: #718096; }
.sales-error { color: #ae3d32; margin: 0; }
.sales-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; }
.sales-metrics article { border: 1px solid #e2e8ee; background: white; border-radius: 12px; padding: 20px; }
.sales-metrics span { color: #718096; font-size: 12px; }.sales-metrics strong { display: block; font-size: 30px; margin-top: 12px; font-variant-numeric: tabular-nums; }.sales-metrics small { color: #94a3b8; font-size: 13px; font-weight: 400; }
.sales-coverage { background: #f1f6f3; border: 1px solid #dce7df; padding: 15px 18px; border-radius: 10px; font-size: 13px; }
.sales-coverage summary { cursor: pointer; }.coverage-row { display: flex; align-items: center; gap: 16px; flex-wrap: wrap; padding-top: 14px; }.coverage-row small { color: #718096; }.coverage-row > span { flex: 1; min-width: 140px; }
.sales-table-wrap { overflow-x: auto; border: 1px solid #e2e8ee; background: white; border-radius: 12px; }
.sales-table { width: 100%; border-collapse: collapse; min-width: 780px; font-size: 13px; }
th { font-weight: 500; color: #718096; background: #f8fafb; text-align: left; }th, td { padding: 17px 18px; border-bottom: 1px solid #edf1f4; }.sales-table tbody tr:last-child td { border-bottom: 0; }
.rank { display: inline-grid; place-items: center; width: 30px; height: 30px; background: #f3f5f7; border-radius: 8px; font-weight: 700; }.rank.top { background: #e6f2e9; color: #25654d; }
.sales-product { display: flex; gap: 14px; align-items: center; max-width: 560px; }.sales-product :deep(img), .sales-product :deep(.image-placeholder) { width: 64px; height: 64px; object-fit: contain; flex-shrink: 0; border-radius: 8px; }.sales-product strong { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; line-height: 1.6; }.sales-product p { margin: 5px 0; color: #94a3b8; font-size: 12px; }.sales-product a { color: #387f64; font-size: 12px; }.units { font-size: 20px; font-weight: 700; color: #25654d; font-variant-numeric: tabular-nums; }.unmapped { color: #9c6b28; background: #fff4df; padding: 2px 6px; border-radius: 4px; }
.detail-row { background: #f8fafb; }.detail-table { width: 100%; border-collapse: collapse; }.detail-table td, .detail-table th { padding: 10px; }.empty { text-align: center; color: #94a3b8; padding: 60px 20px; }
.pager { display: flex; justify-content: flex-end; align-items: center; gap: 12px; flex-wrap: wrap; font-size: 13px; color: #718096; }.pager > span:first-child { margin-right: auto; }.pager input { width: 65px; }
@media (max-width: 800px) { .sales-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }.sales-heading h1 { font-size: 24px; }.sales-filters label { flex: 1; }.coverage-row > small { width: 100%; } }
</style>

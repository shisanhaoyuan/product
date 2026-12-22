<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { request } from '../api/client';
import { explainIssue } from '../utils/listingQuality';
import { errorMessage } from '../utils/display';

const labels = {
  overall: '综合',
  content: '内容与可发现性',
  offer: '报价',
  reviews: '评分与评论',
};
const usLabels = {
  ...labels,
  price: '价格竞争力',
  shipping: '配送时效',
  stock: '发布与库存',
};
type Scores = Partial<Record<keyof typeof usLabels, number | null>>;
interface Issue {
  field: string;
  code: string;
  message: string;
  editable: boolean;
}
interface Item {
  sku: string;
  name: string;
  product_type: string;
  updated: string;
  scores: Scores;
  issues: Issue[];
}
interface Page {
  items: Item[];
  total: number | null;
  cursor: string;
  cached_at: number;
}
interface Summary {
  summary: Scores;
  cached_at: number;
}
const markets = { US: '美国站', CA: '加拿大站' };
interface Store {
  id: number;
  name: string;
  marketplace: keyof typeof markets;
}

const route = useRoute(),
  router = useRouter();
const stores = ref<Store[]>([]),
  market = ref<Store['marketplace']>('US'),
  marketStores = computed(() => stores.value.filter((s) => s.marketplace === market.value)),
  sid = ref(''),
  sku = ref(String(route.query.sku || '')),
  product = ref(String(route.query.product_type || ''));
const showFilters = ref(false);
const scoreLabels = computed(() => (market.value === 'CA' ? labels : usLabels));
const maxScore = ref(Number(route.query.max_score || 100));
const data = shallowRef<Page>(),
  error = ref('');
const storeError = ref('');
const summaries = ref<Record<number, Summary>>({});
const failures = ref<Record<number, string>>({});
const loading = ref(false);
let overview: AbortController | undefined;
const busy = ref(false),
  scanning = ref(false),
  ready = ref(false);
const current = ref(0),
  cursors = ref<string[]>(['']);
const filters = ref(''),
  expanded = ref('');
type Reason = { key: string; title: string; tip: string; count: number };
const seen = new Set<string>(),
  counts = new Map<string, Reason>();
const top = ref<Reason[]>([]),
  covered = ref(0),
  matchedTotal = ref<number | null>(null),
  complete = ref(false),
  exhausted = ref(false);
let refreshPages = false;
let active: AbortController | undefined;
function stop() {
  active?.abort();
  active = undefined;
  busy.value = false;
  scanning.value = false;
}
function reset() {
  stop();
  data.value = undefined;
  error.value = '';
  cursors.value = [''];
  current.value = 0;
  expanded.value = '';
  seen.clear();
  counts.clear();
  top.value = [];
  covered.value = 0;
  matchedTotal.value = null;
  complete.value = false;
  exhausted.value = false;
}
function params() {
  return new URLSearchParams({
    sku: sku.value.trim(),
    product_type: product.value.trim(),
    max_score: String(maxScore.value),
  });
}
const dirty = computed(() => params().toString() !== filters.value);
function collect(page: Page, index: number) {
  const previous = seen.size;
  for (const item of page.items) {
    if (seen.has(item.sku)) continue;
    seen.add(item.sku);
    const keys = new Set<string>();
    for (const issue of item.issues) {
      const info = explainIssue(issue);
      const key = info.title + (info.title.endsWith('平台提示需核对') ? issue.code : '');
      if (keys.has(key)) continue;
      keys.add(key);
      const entry = counts.get(key) ?? { ...info, key, count: 0 };
      entry.count++;
      counts.set(key, entry);
    }
  }
  covered.value = seen.size;
  top.value = [...counts.values()].sort((a, b) => b.count - a.count).slice(0, 8);
  if (index === cursors.value.length - 1) {
    if (exhausted.value) return;
    if (page.total !== null) matchedTotal.value = page.total;
    if (index > 0 && !page.items.length) cursors.value.pop();
    if (index > 0 && page.items.length && previous === seen.size) {
      exhausted.value = true;
      error.value = '平台返回重复商品，已停止读取，仅统计已读取的 SKU。';
    } else if (!page.cursor || (market.value === 'US' && matchedTotal.value === seen.size)) {
      exhausted.value = true;
      complete.value = matchedTotal.value === null || seen.size === matchedTotal.value;
      if (!complete.value)
        error.value = '平台分页已结束，但返回数量与总数不一致，仅统计已读取的 SKU。';
    } else if (cursors.value.includes(page.cursor) || index >= 249) {
      exhausted.value = true;
      error.value = '分页重复或已达单次读取上限，请缩小筛选范围。';
    } else cursors.value.push(page.cursor);
  }
}
async function load(index: number, all = false) {
  if (!sid.value || busy.value) return;
  const own = new AbortController();
  active = own;
  busy.value = true;
  scanning.value = all;
  error.value = '';
  try {
    do {
      const query = new URLSearchParams(filters.value);
      query.set('scope', 'items');
      query.set('cursor', cursors.value[index]);
      if (refreshPages && index === cursors.value.length - 1 && !exhausted.value)
        query.set('refresh', 'true');
      const page = await request<Page>('/api/store-items/' + sid.value + '/quality?' + query, {
        signal: own.signal,
      });
      if (own.signal.aborted) return;
      collect(page, index);
      if (!all && index < cursors.value.length) {
        current.value = index;
        data.value = page;
        expanded.value = '';
      }
      index++;
      if (!all || index >= cursors.value.length || error.value) break;
      await new Promise((resolve) => setTimeout(resolve, 1500));
    } while (!own.signal.aborted);
  } catch (e) {
    if (!own.signal.aborted) error.value = errorMessage(e);
  } finally {
    if (active === own) stop();
  }
}
function find(refresh = false) {
  reset();
  refreshPages = refresh;
  filters.value = params().toString();
  void router.replace({
    query: { market: market.value, sid: sid.value, ...Object.fromEntries(params()) },
  });
  void load(0);
}
function toggle(store: Store) {
  showFilters.value = false;
  if (sid.value === String(store.id)) {
    reset();
    sid.value = '';
    void router.replace({ query: { market: market.value } });
    return;
  }
  sid.value = String(store.id);
  sku.value = '';
  product.value = '';
  maxScore.value = 100;
  find();
}
async function loadOverview(refresh = false) {
  overview?.abort();
  const own = new AbortController();
  overview = own;
  failures.value = {};
  summaries.value = {};
  loading.value = true;
  const queue = [...marketStores.value];
  async function worker() {
    while (!own.signal.aborted) {
      const store = queue.shift();
      if (!store) return;
      try {
        const result = await request<Summary>(
          '/api/store-items/' + store.id + '/quality?scope=summary&refresh=' + refresh,
          { signal: own.signal },
        );
        if (!own.signal.aborted) summaries.value[store.id] = result;
      } catch (e) {
        if (!own.signal.aborted) failures.value[store.id] = errorMessage(e);
      }
    }
  }
  await Promise.all([worker(), worker()]);
  if (!own.signal.aborted) loading.value = false;
}
function switchMarket() {
  reset();
  sid.value = '';
  void router.replace({ query: { market: market.value } });
  void loadOverview();
}
onMounted(async () => {
  const own = new AbortController();
  overview = own;
  try {
    const list = await request<Store[]>('/api/store-items', { signal: own.signal });
    if (own.signal.aborted) return;
    stores.value = list.filter((s) => s.marketplace === 'US' || s.marketplace === 'CA');
    const linked = stores.value.find((s) => String(s.id) === route.query.sid);
    const initial =
      linked ??
      stores.value.find((s) => s.marketplace === route.query.market) ??
      marketStores.value[0] ??
      stores.value[0];
    ready.value = true;
    if (!initial) return;
    market.value = initial.marketplace;
    void loadOverview();
    if (linked) {
      sid.value = String(linked.id);
      showFilters.value = Boolean(sku.value || product.value || maxScore.value < 100);
      find();
    }
  } catch (e) {
    if (!own.signal.aborted) storeError.value = errorMessage(e);
  }
});
onBeforeUnmount(() => {
  overview?.abort();
  stop();
});
</script>
<template>
  <section class="quality">
    <header>
      <p>WALMART {{ stores.length ? market : '' }}</p>
      <h1>Listing 质量</h1>
      <span>沃尔玛官方评分 · 只读查询，结果缓存 15 分钟</span>
    </header>
    <p v-if="storeError" role="alert">{{ storeError }}</p>
    <p v-if="ready && !stores.length">暂无已验证的美国站或加拿大站店铺，请先在店铺管理中绑定。</p>
    <template v-if="stores.length">
      <div class="heading overview">
        <label
          >站点<select v-model="market" @change="switchMarket">
            <option
              v-for="(label, code) in markets"
              :key="code"
              :value="code"
              :disabled="!stores.some((s) => s.marketplace === code)"
            >
              {{ label }}
            </option>
          </select></label
        >
        <span
          >{{ marketStores.length }} 家店铺 · 已读取 {{ Object.keys(summaries).length }} 家
          <template v-if="Object.keys(failures).length">
            · {{ Object.keys(failures).length }} 家读取失败</template
          >
        </span>
        <button :disabled="loading" @click="loadOverview(true)">
          {{ loading ? '正在读取评分…' : '刷新站点评分' }}
        </button>
      </div>
      <article class="shop" v-for="store in marketStores" :key="store.id">
        <div class="heading">
          <h2>
            {{ store.name }} · 全店评分
            <small v-if="summaries[store.id]"
              >读取于 {{ new Date(summaries[store.id].cached_at * 1000).toLocaleString() }}</small
            >
          </h2>
          <div class="pager">
            <template v-if="sid === String(store.id)">
              <button :aria-expanded="showFilters" @click="showFilters = !showFilters">
                店内精确查询
              </button>
              <button type="button" :disabled="busy || dirty" @click="find(true)">
                刷新商品明细
              </button>
              <button v-if="busy" type="button" @click="stop">停止读取</button>
            </template>
            <button :aria-expanded="sid === String(store.id)" @click="toggle(store)">
              {{ sid === String(store.id) ? '收起明细' : '查看商品明细' }}
            </button>
          </div>
        </div>
        <p v-if="failures[store.id]" role="alert">{{ failures[store.id] }}</p>
        <div class="metrics" v-else-if="summaries[store.id]">
          <div v-for="(label, key) in scoreLabels" :key="key">
            {{ label }}<strong>{{ summaries[store.id].summary[key] ?? '—' }}</strong>
          </div>
        </div>
        <span v-else role="status">正在读取店铺评分…</span>
        <template v-if="sid === String(store.id)">
          <form v-show="showFilters" @submit.prevent="find()">
            <label>店铺 SKU<input v-model="sku" maxlength="200" placeholder="精确查询" /></label>
            <label
              >商品类型<input v-model="product" maxlength="200" placeholder="Product Type 全称"
            /></label>
            <label
              >综合分上限<input v-model.number="maxScore" type="number" required min="0" max="100"
            /></label>
            <button class="primary" :disabled="busy">查询</button>
          </form>
          <span v-if="dirty">筛选条件已修改，请点击查询更新结果。</span>
        </template>
        <template v-if="sid === String(store.id)">
          <p v-if="error" role="alert">{{ error }}</p>
          <span v-if="busy" role="status">{{
            scanning ? '正在逐页统计扣分原因…' : '正在读取沃尔玛评分…'
          }}</span>
          <template v-if="data">
            <div class="heading">
              <h2>
                常见扣分原因与改进建议
                <small
                  >{{ complete ? '全部匹配结果' : '已读取部分' }} · {{ covered }} /
                  {{ matchedTotal ?? '未知' }} SKU</small
                >
              </h2>
              <button
                v-if="!exhausted && cursors.length > 1"
                :disabled="busy || dirty"
                @click="load(cursors.length - 1, true)"
              >
                统计全部匹配项
              </button>
            </div>
            <div v-if="top.length" class="tags">
              <div v-for="entry in top" :key="entry.key">
                <b>{{ entry.title }} · {{ entry.count }} 个 SKU</b>
                <p>{{ entry.tip }}</p>
              </div>
            </div>
            <span v-else>已读取的商品暂无具体扣分明细。</span>
            <div class="heading">
              <h2>
                商品明细
                <small
                  >读取于 {{ new Date(data.cached_at * 1000).toLocaleString() }} · —
                  表示暂无评分</small
                >
              </h2>
              <div class="pager">
                <button :disabled="busy || dirty || current === 0" @click="load(current - 1)">
                  上一页
                </button>
                第 {{ current + 1 }} 页
                <button
                  :disabled="busy || dirty || current + 1 >= cursors.length"
                  @click="load(current + 1)"
                >
                  下一页
                </button>
              </div>
            </div>
            <div class="results">
              <table>
                <thead>
                  <tr>
                    <th>商品 / SKU</th>
                    <th>商品类型</th>
                    <th>综合</th>
                    <th>内容</th>
                    <th>报价</th>
                    <th>评分与评论</th>
                    <th>问题明细</th>
                  </tr>
                </thead>
                <tbody>
                  <template v-for="row in data.items" :key="row.sku">
                    <tr>
                      <td>
                        <b>{{ row.sku }}</b>
                        <div>{{ row.name }}</div>
                      </td>
                      <td>{{ row.product_type || '—' }}</td>
                      <td>
                        <b>{{ row.scores.overall ?? '—' }}</b>
                      </td>
                      <td>{{ row.scores.content ?? '—' }}</td>
                      <td>{{ row.scores.offer ?? '—' }}</td>
                      <td>{{ row.scores.reviews ?? '—' }}</td>
                      <td>
                        <button
                          :aria-expanded="expanded === row.sku"
                          @click="expanded = expanded === row.sku ? '' : row.sku"
                        >
                          {{ expanded === row.sku ? '收起' : '查看' }} · {{ row.issues.length }}
                        </button>
                      </td>
                    </tr>
                    <tr v-if="expanded === row.sku" class="details">
                      <td colspan="7">
                        <span
                          v-if="
                            row.scores.price != null ||
                            row.scores.shipping != null ||
                            row.scores.stock != null
                          "
                        >
                          价格竞争力 {{ row.scores.price ?? '—' }}　配送时效
                          {{ row.scores.shipping ?? '—' }}　发布与库存 {{ row.scores.stock ?? '—' }}
                        </span>
                        <small v-if="row.updated">平台更新时间 {{ row.updated }}</small>
                        <p v-if="!row.issues.length">平台未返回具体问题。</p>
                        <div v-for="(issue, i) in row.issues" :key="i">
                          <b>{{ explainIssue(issue).title }}</b>
                          <small v-if="issue.editable">可编辑</small> ·
                          {{ explainIssue(issue).tip }}
                          <details>
                            <summary>平台原文</summary>
                            {{ issue.field }} · {{ issue.code }} {{ issue.message }}
                          </details>
                        </div>
                      </td>
                    </tr>
                  </template>
                  <tr v-if="!data.items.length">
                    <td colspan="7">沃尔玛未返回匹配的评分记录。</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
        </template>
      </article>
    </template>
  </section>
</template>
<style scoped>
.quality {
  display: grid;
  gap: 16px;
  grid-template-columns: minmax(0, 1fr);
  color: #253746;
  font-size: 13px;
  padding: 22px;
}
header p {
  color: #287456;
  font-weight: 700;
  letter-spacing: 2px;
  font-size: 11px;
  margin: 0;
}
h1 {
  margin: 5px 0;
  font-size: 27px;
}
h2 {
  font-size: 16px;
  margin: 0;
}
small,
.quality > span,
header span {
  color: #64748b;
  font-size: 12px;
  font-weight: 400;
}
small {
  margin-left: 8px;
}
form,
.metrics,
.heading,
.pager {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.heading {
  justify-content: space-between;
}
form,
.overview,
.shop,
.results {
  border-radius: 12px;
  background: white;
  border: 1px solid #dde5eb;
}
form {
  padding: 16px;
  align-items: end;
}
label {
  display: grid;
  gap: 6px;
  color: #596a79;
}
input,
select,
button {
  border: 1px solid #d7e1e6;
  border-radius: 7px;
  background: white;
  padding: 9px 12px;
  font: inherit;
  color: inherit;
  max-width: 100%;
}
button {
  cursor: pointer;
  white-space: nowrap;
}
button:hover {
  border-color: #287456;
}
button:disabled {
  opacity: 0.5;
  cursor: default;
}
.primary {
  background: #25654d;
  color: white;
}
.shop {
  padding: 16px;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
}
.overview {
  padding: 16px;
  justify-content: flex-start;
}
.overview label {
  display: flex;
  align-items: center;
}
.overview button {
  margin-left: auto;
}
summary {
  color: #25654d;
  cursor: pointer;
}
.metrics {
  padding: 12px 0;
}
.metrics > div {
  flex: 1;
  min-width: 100px;
  color: #64748b;
}
strong {
  display: block;
  font-size: 24px;
  color: #253746;
  margin-top: 6px;
}
.metrics > div:first-child strong,
.details b {
  color: #25654d;
}
.tags {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(270px, 100%), 1fr));
  gap: 10px;
}
.tags > div {
  background: #eaf3ee;
  color: #295940;
  border-radius: 8px;
  padding: 12px;
  overflow-wrap: anywhere;
}
.tags p {
  margin: 6px 0 0;
  color: #475569;
  line-height: 1.55;
}
.results {
  overflow-x: auto;
}
table {
  border-collapse: collapse;
  min-width: 850px;
  width: 100%;
  text-align: left;
  font-variant-numeric: tabular-nums;
}
th,
td {
  padding: 13px;
  border-bottom: 1px solid #e9eef2;
  overflow-wrap: anywhere;
}
th,
.details {
  background: #f6f9fa;
}
td:first-child {
  max-width: 360px;
}
td div {
  color: #64748b;
  margin-top: 6px;
  line-height: 1.5;
}
td:nth-child(2) {
  max-width: 180px;
}
[role='alert'] {
  color: #a13a29;
}
@media (max-width: 760px) {
  .quality {
    padding: 10px;
  }
  label {
    width: 100%;
  }
  .metrics > div {
    min-width: 120px;
  }
}
</style>

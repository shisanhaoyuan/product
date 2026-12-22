<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { request } from '../api/client';
import { errorMessage } from '../utils/display';

const labels = {
  overall: '综合',
  content: '内容与可发现性',
  offer: '报价',
  reviews: '评分与评论',
  price: '价格竞争力',
  shipping: '配送时效',
  stock: '发布与库存',
};
type Scores = Partial<Record<keyof typeof labels, number | null>>;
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
  summary?: Scores;
  summary_error?: string;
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
const maxScore = ref(Number(route.query.max_score || 100));
const data = shallowRef<Page>(),
  summary = ref<Scores>(),
  summaryError = ref(''),
  error = ref('');
const busy = ref(false),
  scanning = ref(false),
  ready = ref(false);
const current = ref(0),
  cursors = ref<string[]>(['']);
const filters = ref(''),
  expanded = ref('');
const seen = new Set<string>(),
  counts = new Map<string, number>();
const top = ref<[string, number][]>([]),
  covered = ref(0),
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
  summary.value = undefined;
  summaryError.value = '';
  error.value = '';
  cursors.value = [''];
  current.value = 0;
  expanded.value = '';
  seen.clear();
  counts.clear();
  top.value = [];
  covered.value = 0;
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
  for (const item of page.items) {
    if (seen.has(item.sku)) continue;
    seen.add(item.sku);
    for (const key of new Set(item.issues.map((i) => i.field + ' · ' + i.code))) {
      counts.set(key, (counts.get(key) || 0) + 1);
    }
  }
  covered.value = seen.size;
  top.value = [...counts].sort((a, b) => b[1] - a[1]).slice(0, 8);
  if (index === cursors.value.length - 1) {
    if (!page.cursor || (page.total !== null && seen.size >= page.total)) {
      exhausted.value = true;
      complete.value = page.total === null || seen.size === page.total;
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
      query.set('cursor', cursors.value[index]);
      if (refreshPages && index === cursors.value.length - 1 && !exhausted.value)
        query.set('refresh', 'true');
      const page = await request<Page>('/api/store-items/' + sid.value + '/quality?' + query, {
        signal: own.signal,
      });
      if (own.signal.aborted) return;
      collect(page, index);
      if (!all) {
        current.value = index;
        data.value = page;
        expanded.value = '';
        if (!index) {
          summary.value = page.summary;
          summaryError.value = page.summary_error || '';
        }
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
  void router.replace({ query: { sid: sid.value, ...Object.fromEntries(params()) } });
  void load(0);
}
function switchStore() {
  sku.value = '';
  product.value = '';
  maxScore.value = 100;
  find();
}
function switchMarket() {
  sid.value = String(marketStores.value[0].id);
  switchStore();
}
onMounted(async () => {
  const own = new AbortController();
  active = own;
  try {
    const list = await request<Store[]>('/api/store-items', { signal: own.signal });
    if (own.signal.aborted) return;
    stores.value = list.filter((s) => s.marketplace === 'US' || s.marketplace === 'CA');
    const initial =
      stores.value.find((s) => String(s.id) === route.query.sid) ??
      marketStores.value[0] ??
      stores.value[0];
    if (initial) {
      market.value = initial.marketplace;
      sid.value = String(initial.id);
    }
    ready.value = true;
    if (sid.value) find();
  } catch (e) {
    if (!own.signal.aborted) error.value = errorMessage(e);
  }
});
onBeforeUnmount(stop);
</script>
<template>
  <section class="quality">
    <header>
      <p>WALMART {{ sid ? market : '' }}</p>
      <h1>Listing 质量</h1>
      <span>沃尔玛官方评分 · 只读查询，结果缓存 15 分钟</span>
    </header>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="ready && !stores.length">暂无已验证的美国站或加拿大站店铺，请先在店铺管理中绑定。</p>
    <template v-if="sid">
      <form @submit.prevent="find()">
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
        <label
          >店铺<select v-model="sid" @change="switchStore">
            <option v-for="s in marketStores" :key="s.id" :value="String(s.id)">
              {{ s.name }}
            </option>
          </select></label
        >
        <label>店铺 SKU<input v-model="sku" maxlength="200" placeholder="精确查询" /></label>
        <label
          >商品类型<input v-model="product" maxlength="200" placeholder="Product Type 全称"
        /></label>
        <label
          >综合分上限<input v-model.number="maxScore" type="number" required min="0" max="100"
        /></label>
        <button class="primary" :disabled="busy">查询</button>
        <button type="button" :disabled="busy || dirty" @click="find(true)">刷新评分</button>
        <button v-if="busy" type="button" @click="stop">停止读取</button>
      </form>
      <span v-if="dirty">筛选条件已修改，请点击查询更新结果。</span>
      <h2>全店评分 <small>不随商品筛选变化</small></h2>
      <p v-if="summaryError" role="alert">全店评分读取失败：{{ summaryError }}</p>
      <div class="metrics">
        <article v-for="(label, key) in labels" :key="key">
          {{ label }}<strong>{{ summary?.[key] ?? '—' }}</strong>
        </article>
      </div>
      <span v-if="busy" role="status">{{
        scanning ? '正在逐页统计扣分原因…' : '正在读取沃尔玛评分…'
      }}</span>
      <template v-if="data">
        <div class="heading">
          <h2>
            常见扣分原因
            <small
              >{{ complete ? '全部匹配结果' : '已读取部分' }} · {{ covered }} /
              {{ data.total ?? '未知' }} SKU</small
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
          <span v-for="[reason, count] in top" :key="reason"
            >{{ reason }} <b>{{ count }} 个 SKU</b></span
          >
        </div>
        <span v-else>已读取的商品暂无具体扣分明细。</span>
        <div class="heading">
          <h2>
            商品明细
            <small
              >读取于 {{ new Date(data.cached_at * 1000).toLocaleString() }} · — 表示暂无评分</small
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
                    价格竞争力 {{ row.scores.price ?? '—' }}　配送时效
                    {{ row.scores.shipping ?? '—' }}　发布与库存 {{ row.scores.stock ?? '—' }}
                    <small v-if="row.updated">平台更新时间 {{ row.updated }}</small>
                    <p v-if="!row.issues.length">平台未返回具体问题。</p>
                    <p v-for="(issue, i) in row.issues" :key="i">
                      <b>{{ issue.field }}</b> · {{ issue.code }}
                      <small v-if="issue.editable">可编辑</small> {{ issue.message }}
                    </p>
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
.tags,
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
.metrics,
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
.metrics {
  padding: 16px;
}
article {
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
article:first-child strong,
.details b {
  color: #25654d;
}
.tags span {
  background: #eaf3ee;
  color: #295940;
  border-radius: 6px;
  padding: 8px;
  overflow-wrap: anywhere;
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
  article {
    min-width: 120px;
  }
}
</style>

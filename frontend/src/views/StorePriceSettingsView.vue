<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { onBeforeRouteLeave, useRoute } from 'vue-router';
import { request } from '../api/client';
import { errorMessage, money } from '../utils/display';
import { amazonSellingPrice } from '../utils/listingVariantPrices';

interface Setting {
  id: number;
  name: string;
  marketplace: 'US' | 'CA';
  partner_id: string;
  multiplier: string;
  version: number;
  conflicts?: string[];
}
interface Row extends Setting {
  draft: string;
  saving: boolean;
  saved?: boolean;
  error?: string;
}
const rows = ref<Row[]>([]);
const route = useRoute();
const search = ref('');
const site = ref('');
const selected = computed(() => rows.value.find((row) => String(row.id) === route.query.store));
const visible = computed(() => {
  const term = search.value.trim().toLowerCase();
  return rows.value.filter(
    (row) =>
      (!site.value || row.marketplace === site.value) &&
      (row.name.toLowerCase().includes(term) || String(row.id) === term),
  );
});
const changed = (row: Row) => row.draft !== row.multiplier && (!valid(row) || Number(row.draft) !== Number(row.multiplier));
const pending = computed(() => rows.value.filter(changed));
const saving = computed(() => rows.value.some((row) => row.saving));
const sample = { original_price: '20.50', shipping_fee: '0' };
function valid(row: Row) {
  return (
    /^\d+(?:\.\d{1,4})?$/.test(row.draft) && Number(row.draft) > 0 && Number(row.draft) < 10000
  );
}
function edit(row: Row, value: string) {
  row.draft = value;
  row.saved = false;
  row.error = '';
}
function storeLink(row?: Row) {
  return { path: '/store-items', query: { store: row?.id } };
}
onBeforeRouteLeave(
  () =>
    !saving.value &&
    (!pending.value.length || window.confirm('还有店铺倍率未保存，放弃修改并离开？')),
);
const error = ref('');
const loading = ref(true);
onMounted(async () => {
  try {
    const settings = await request<Setting[]>('/api/store-items/price-settings');
    rows.value = settings.map((s) => ({ ...s, draft: s.multiplier, saving: false }));
    const current = selected.value;
    if (current) rows.value = [current, ...rows.value.filter((row) => row !== current)];
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    loading.value = false;
  }
});

async function saveChanges(targets: Row[]) {
  if (saving.value || targets.some((row) => !valid(row))) return;
  for (const row of targets) {
    await save(row);
  }
}

async function save(row: Row) {
  row.saving = true;
  row.error = '';
  try {
    const saved = await request<{ multiplier: string; version: number }>(
      '/api/store-items/' + row.id + '/price-settings',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ partner: row.partner_id, version: row.version, multiplier: row.draft }),
      },
    );
    row.draft = row.multiplier = saved.multiplier;
    row.version = saved.version;
    row.conflicts = undefined;
    row.saved = true;
  } catch (e) {
    row.error = errorMessage(e);
  } finally {
    row.saving = false;
  }
}
</script>
<template>
  <header class="page-heading">
    <div>
      <p class="eyebrow">WALMART / PRICING</p>
      <h1>寻店价格设置</h1>
      <p class="subtitle">同一家店的所有运营共用倍率。保存后用于调价建议和一键跟涨，保存本身不会修改沃尔玛售价。</p>
    </div>
    <RouterLink :to="storeLink(selected)" class="btn">{{
      selected ? '返回 ' + selected.name : '查看店铺商品'
    }}</RouterLink>
  </header>
  <section class="section">
    <div class="section-head">
      <div>
        <h2>各店铺对比倍率</h2>
        <p>未设置时使用 1.1。亚马逊含运费成本 × 本店倍率，向下取整后加 0.99，得到目标总价。减去本店对应 SKU 的买家运费后，与沃尔玛零售价比较。</p>
      </div>
      <button
        v-if="rows.length"
        class="btn primary"
        :disabled="saving || !pending.length || pending.some((row) => !valid(row))"
        @click="saveChanges(pending)"
      >
        {{ saving ? '保存中…' : '保存全部修改（' + pending.length + ' 家）' }}
      </button>
    </div>
    <p v-if="error" class="error-box" role="alert">{{ error }}</p>
    <p v-else-if="loading || !rows.length" class="notice">
      {{ loading ? '正在读取店铺…' : '暂无已验证的店铺' }}
    </p>
    <template v-else>
      <div class="actions filters">
        <input
          v-model="search"
          type="search"
          aria-label="搜索店铺"
          placeholder="搜索店铺名称或 ID"
        />
        <select v-model="site" aria-label="筛选站点">
          <option value="">全部站点</option>
          <option value="US">美国</option>
          <option value="CA">加拿大</option>
        </select>
        <span class="muted">显示 {{ visible.length }} / {{ rows.length }} 家</span>
        <button v-if="search || site" class="btn small" @click="search = site = ''">
          清除筛选
        </button>
        <span v-if="pending.some((row) => !visible.includes(row))" class="pending"
          >全部保存包含筛选外的修改</span
        >
      </div>
      <p v-if="!visible.length" class="empty">没有符合条件的店铺</p>
      <div v-else class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>店铺</th>
              <th>站点</th>
              <th>生效倍率</th>
              <th>设置本店倍率</th>
              <th>目标总价（成本 20.50）</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in visible" :key="row.id" :class="{ current: row === selected }">
              <td>
                <strong>{{ row.name }}</strong> · ID {{ row.id }}
                <small v-if="row === selected">当前店铺</small>
              </td>
              <td>{{ row.marketplace === 'CA' ? '加拿大 · CAD' : '美国 · USD' }}</td>
              <td>
                <span v-if="row.conflicts" class="pending">历史倍率 {{ row.conflicts.join('、') }}，请确认并保存</span>
                <span v-else>× {{ row.multiplier }}</span>
              </td>
              <td>
                <form class="actions" @submit.prevent="saveChanges([row])">
                  <input
                    :aria-label="row.name + ' 对比倍率'"
                    required
                    type="number"
                    min="0.0001"
                    max="9999.9999"
                    step="0.0001"
                    :value="row.draft"
                    :disabled="saving"
                    :aria-invalid="!valid(row)"
                    @input="edit(row, ($event.target as HTMLInputElement).value)"
                  />
                  <button class="btn small" :disabled="saving || !valid(row) || !changed(row)">
                    {{ row.saving ? '保存中…' : '保存' }}
                  </button>
                  <button
                    v-if="changed(row)"
                    type="button"
                    class="btn small"
                    :disabled="saving"
                    @click="edit(row, row.multiplier)"
                  >
                    撤销
                  </button>
                  <span v-else-if="row.saved" role="status">已保存</span>
                </form>
                <span v-if="!valid(row) && (!row.conflicts || row.draft)" role="alert"
                  >请输入 0.0001 至 9999.9999，最多四位小数</span
                >
                <span v-else-if="row.error" role="alert">{{ row.error }}</span>
              </td>
              <td>
                {{
                  valid(row)
                    ? money(
                        amazonSellingPrice(sample, row.draft),
                        row.marketplace === 'CA' ? 'CAD' : 'USD',
                      )
                    : '—'
                }}
                <span v-if="changed(row) && !row.saving" class="pending">未保存</span>
              </td>
              <td><RouterLink class="detail-link" :to="storeLink(row)">查看商品</RouterLink></td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </section>
</template>
<style scoped>
.filters,
.section-head {
  flex-wrap: wrap;
}
.filters {
  padding: 14px 0;
}
input,
select {
  border: 1px solid #cbd8e5;
  border-radius: 6px;
  padding: 8px 12px;
}
input[type='number'] {
  width: 110px;
}
input[aria-invalid='true'] {
  border-color: #b33525;
}
.current td {
  background: #eef6ff;
}
small {
  color: #205380;
  margin-left: 6px;
}
.pending {
  color: #98520a;
  margin-left: 6px;
}
[role='alert'] {
  color: #b33525;
}
[role='status'] {
  color: #127052;
}
</style>

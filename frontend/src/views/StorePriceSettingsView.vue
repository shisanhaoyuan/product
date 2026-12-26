<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { request } from '../api/client';
import { errorMessage } from '../utils/display';

interface Setting {
  id: number;
  name: string;
  marketplace: 'US' | 'CA';
  partner_id: string;
  multiplier: string;
}
interface Row extends Setting {
  draft: string;
  saving: boolean;
  saved?: boolean;
  error?: string;
}
const rows = ref<Row[]>([]);
const error = ref('');
const loading = ref(true);
onMounted(async () => {
  try {
    const settings = await request<Setting[]>('/api/store-items/price-settings');
    rows.value = settings.map(s => ({ ...s, draft: s.multiplier, saving: false }));
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    loading.value = false;
  }
});

async function save(row: Row) {
  if (row.saving) return;
  row.saving = true;
  row.error = '';
  try {
    const saved = await request<{ multiplier: string }>('/api/store-items/' + row.id + '/price-settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ partner: row.partner_id, multiplier: row.draft }),
    });
    row.draft = row.multiplier = saved.multiplier;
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
      <p class="subtitle">按店铺设置你的对比倍率，仅用于计算建议，不会修改沃尔玛售价。</p>
    </div>
    <RouterLink to="/store-items" class="btn">查看店铺商品</RouterLink>
  </header>
  <section class="section">
    <div class="section-head"><h2>建议售价</h2><span>默认倍率 1.1</span></div>
    <div class="section-body">
      （商品采购价 + 运费）× 倍率，向下取整后加 0.99。Keepa 报价已含运费，只计算一次。
      <p class="muted">例如：含运费成本 20.50 × 1.1 = 22.55，建议售价 22.99。</p>
    </div>
    <p v-if="error" class="error-box" role="alert">{{ error }}</p>
    <p v-else-if="loading || !rows.length" class="notice">{{ loading ? '正在读取店铺…' : '暂无已验证的店铺' }}</p>
    <div v-else class="table-scroll">
      <table class="data-table">
        <thead><tr><th>店铺</th><th>站点</th><th>当前倍率</th><th>设置倍率</th></tr></thead>
        <tbody>
          <tr v-for="row in rows" :key="row.id">
            <td><strong>{{ row.name }}</strong></td>
            <td>{{ row.marketplace === 'CA' ? '加拿大 · CAD' : '美国 · USD' }}</td>
            <td>× {{ row.multiplier }}</td>
            <td>
              <form class="actions" @submit.prevent="save(row)">
                <input :aria-label="row.name + ' 对比倍率'" required type="number" min="0.0001" max="9999.9999"
                  step="0.0001" :value="row.draft" :disabled="row.saving"
                  @input="row.draft = ($event.target as HTMLInputElement).value; row.saved = false; row.error = ''" />
                <button class="btn small primary" :disabled="row.saving || row.draft === row.multiplier">
                  {{ row.saving ? '保存中…' : '保存' }}
                </button>
                <span v-if="row.error" role="alert">{{ row.error }}</span>
                <span v-else-if="row.saved" role="status">已保存</span>
              </form>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
<style scoped>
input { width: 120px; border: 1px solid #cbd8e5; border-radius: 8px; padding: 8px 12px; }
[role='alert'] { color: #b33525; }
[role='status'] { color: #127052; }
</style>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { request } from '../api/client';
import { errorMessage } from '../utils/display';
import StoreOrderList from '../components/StoreOrderList.vue';

interface Store {
  id: number;
  name: string;
  marketplace: 'US' | 'CA';
}
const stores = ref<Store[]>([]);
const selected = ref<number>();
const store = computed(() => stores.value.find((s) => s.id === selected.value));
const days = ref(7);
const input = ref('');
const sku = ref('');
const revision = ref(0);
const forceRefresh = ref(false);
const loading = ref(true);
const error = ref('');
const controller = new AbortController();

/** 读取已绑定店铺，并直接展示第一家店铺的订单。 */
async function loadStores() {
  loading.value = true;
  error.value = '';
  try {
    stores.value = await request<Store[]>('/api/store-items', { signal: controller.signal });
    selected.value = stores.value[0]?.id;
  } catch (e) {
    if (!controller.signal.aborted) error.value = errorMessage(e);
  } finally {
    loading.value = false;
  }
}
/** 查询或刷新时重新从首页读取各渠道。 */
function refresh(force = false) {
  forceRefresh.value = force;
  sku.value = input.value.trim();
  revision.value++;
}
/** 切店时清除上一店铺的 SKU 筛选，并取消旧列表的请求。 */
function changeStore() {
  input.value = '';
  refresh();
}
onMounted(loadStores);
onBeforeUnmount(() => controller.abort());
</script>

<template>
  <header class="page-heading"><h1>店铺订单</h1></header>
  <form class="order-filters" @submit.prevent="refresh()">
    <label
      >店铺<select aria-label="店铺" v-model="selected" :disabled="!stores.length" @change="changeStore">
        <option v-for="s in stores" :key="s.id" :value="s.id">
          {{ s.name }} · {{ s.marketplace === 'US' ? '美国' : '加拿大' }}
        </option>
      </select></label
    >
    <label
      >下单时间<select aria-label="下单时间" v-model="days" @change="refresh()">
        <option :value="1">近 24 小时</option>
        <option :value="7">近 7 天</option>
        <option :value="30">近 30 天</option>
      </select></label
    >
    <label>商品 SKU<input v-model="input" maxlength="200" placeholder="输入完整店铺 SKU" /></label>
    <button class="btn primary" :disabled="!store">查询</button>
    <button type="button" class="btn" :disabled="!store" @click="refresh(true)">刷新平台数据</button>
  </form>
  <p v-if="loading" role="status">正在读取店铺…</p>
  <p v-else-if="error" class="error-box" role="alert">
    {{ error }} <button class="btn small" @click="loadStores">重试</button>
  </p>
  <p v-else-if="!store" class="notice">
    暂无已绑定店铺，请前往<RouterLink to="/listing-stores">店铺管理</RouterLink>。
  </p>
  <template v-else>
    <StoreOrderList
      v-for="channel in store.marketplace === 'US'
        ? ['SellerFulfilled', 'WFSFulfilled', '3PLFulfilled']
        : ['SellerFulfilled', 'WFSFulfilled']"
      :key="[store.id, channel, days, revision].join('-')"
      :store-id="store.id"
      :channel="channel"
      :days="days"
      :force-refresh="forceRefresh"
      :sku="sku"
    />
  </template>
</template>

<style scoped>
.order-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: end;
  padding: 16px;
  margin-bottom: 20px;
  background: white;
  border: 1px solid var(--line);
  border-radius: 12px;
}
label {
  display: grid;
  gap: 5px;
  color: var(--muted);
}
input,
select {
  padding: 9px 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: white;
  font: inherit;
}
</style>

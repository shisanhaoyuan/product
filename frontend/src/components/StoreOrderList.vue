<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue';
import { request } from '../api/client';
import ProductImage from './ProductImage.vue';
import { errorMessage, safeUrl } from '../utils/display';

interface OrderLine {
  number: string;
  image?: string;
  amazon_url?: string;
  sku: string;
  name: string;
  quantity: number;
  statuses: { name: string; quantity: number }[];
}
interface OrderPage {
  items: { id: string; date: number | string; lines: OrderLine[] }[];
  cursor: string;
  total: number | null;
  as_of: string;
  cached_at?: number;
}
const props = defineProps<{ storeId: number; channel: string; days: number; sku: string; forceRefresh: boolean }>();
const channels: Record<string, string> = {
  SellerFulfilled: '卖家自发货',
  WFSFulfilled: '沃尔玛配送（WFS）',
  '3PLFulfilled': '第三方履约',
};
const statuses: Record<string, string> = {
  CREATED: '新订单',
  ACKNOWLEDGED: '已确认',
  SHIPPED: '已发货',
  DELIVERED: '已送达',
  CANCELLED: '已取消',
  PICKUPREADY: '待取货',
  DISPENSED: '已交付',
  REFUND: '退款',
  SERVICE_COMPLETED: '服务已完成',
  SENT_FOR_FULFILLMENT: '已送交履约',
};
const data = ref<OrderPage>();
const busy = ref(true);
const error = ref('');
const controller = new AbortController();
const cursors = ref(['']);
const page = ref(0);
let requested = 0;
let firstPage: OrderPage | undefined;

/** 保留当前成功页，翻页失败可重试原请求；切店或刷新时组件卸载并中止读取。 */
async function load(index: number) {
  requested = index;
  busy.value = true;
  error.value = '';
  if (index === 0 && firstPage) {
    data.value = firstPage;
    page.value = 0;
    busy.value = false;
    return;
  }
  const params = new URLSearchParams({
    channel: props.channel,
    days: String(props.days),
    sku: props.sku,
  });
  const cursor = cursors.value[index] ?? data.value?.cursor;
  if (props.forceRefresh && !data.value) params.set('refresh', 'true');
  if (cursor) params.set('cursor', cursor);
  if (data.value) params.set('as_of', data.value.as_of);
  try {
    const result = await request<OrderPage>(`/api/store-items/${props.storeId}/orders?${params}`, {
      signal: controller.signal,
    });
    if (controller.signal.aborted) return;
    cursors.value = [...cursors.value.slice(0, index), cursor || ''];
    if (index === 0) firstPage = result;
    data.value = result;
    page.value = index;
  } catch (e) {
    if (!controller.signal.aborted) error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
/** 平台可能返回毫秒时间戳或 ISO 时间，均按浏览器本地时间显示。 */
function orderTime(value: number | string) {
  const date = new Date(typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : value);
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString('zh-CN', { hour12: false });
}
onMounted(() => load(0));
onBeforeUnmount(() => controller.abort());
</script>

<template>
  <section class="section orders" :aria-label="channels[channel]" :aria-busy="busy">
    <div class="section-head">
      <h2>{{ channels[channel] }}</h2>
      <span v-if="data"><template v-if="data.cached_at">更新于 {{ orderTime(data.cached_at * 1000) }} · </template><template v-if="data.total != null">共 {{ data.total }} 单</template></span>
    </div>
    <p v-if="busy" class="muted" role="status">正在读取订单…</p>
    <p v-if="error" class="error-box" role="alert">
      {{ error }} <button class="btn small" @click="load(requested)">重试</button>
    </p>
    <template v-if="data">
      <p v-if="!data.items.length" class="muted">当前条件下暂无订单</p>
      <div v-else class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>采购单号 / 下单时间</th>
              <th>图片</th>
              <th>商品 / SKU</th>
              <th>下单件数</th>
              <th>订单行状态</th>
            </tr>
          </thead>
          <tbody v-for="order in data.items" :key="order.id">
            <tr v-for="(line, i) in order.lines" :key="line.number">
              <td v-if="i === 0" :rowspan="order.lines.length">
                <strong>{{ order.id }}</strong
                ><small>{{ orderTime(order.date) }}</small>
              </td>
              <td class="photo-cell">
                <a v-if="safeUrl(line.image)" :href="safeUrl(line.image)" target="_blank" rel="noopener noreferrer" :aria-label="'查看商品图片：' + line.sku">
                  <ProductImage thumbnail :src="line.image" :alt="line.name || line.sku" />
                </a><span v-else class="muted">暂无图片</span>
              </td>
              <td>
                {{ line.name }}<small>{{ line.sku }}</small>
                <a v-if="line.amazon_url" :href="line.amazon_url" target="_blank" rel="noopener noreferrer">亚马逊原商品 ↗</a>
              </td>
              <td>{{ line.quantity }}</td>
              <td>
                <span v-for="(s, n) in line.statuses" :key="n" class="order-status"
                  >{{ statuses[s.name.toUpperCase()] || s.name }} · {{ s.quantity }} 件</span
                ><span v-if="!line.statuses.length">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="page || data.cursor" class="pagination">
        <button class="btn small" :disabled="busy || !page" @click="load(page - 1)">上一页</button>
        <span>第 {{ page + 1 }} 页</span>
        <button class="btn small" :disabled="busy || !data.cursor" @click="load(page + 1)">
          下一页
        </button>
      </div>
    </template>
  </section>
</template>

<style scoped>
.orders {
  margin-bottom: 16px;
}
.orders p {
  margin: 12px 16px;
}
.orders td {
  vertical-align: top;
  overflow-wrap: anywhere;
}
.photo-cell { width: 88px; }
.photo-cell :deep(img) { width: 64px; height: 64px; object-fit: contain; }
.orders small {
  display: block;
  margin-top: 4px;
  color: var(--muted);
}
.order-status {
  display: inline-block;
  padding: 3px 8px;
  margin: 0 4px 4px 0;
  background: #edf2f6;
  border-radius: 6px;
  white-space: nowrap;
}
</style>

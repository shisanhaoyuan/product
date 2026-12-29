<script setup lang="ts">
import { refreshQuota } from '../composables/useKeepaQuota';
import { amazonStockLabel } from '../utils/listingStock';
import CollectorPluginLinks from './CollectorPluginLinks.vue';
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import type { SourceCapture } from '../api/types';
import { catalogApi } from '../api/client';
import {
  collectProductSources,
  hasCapturedPrice,
  collectSourceInBrowser,
  prefersLocalSourceBrowser,
  preferLocalSourceBrowser,
} from '../utils/sourceCollection';
import { errorMessage, money, safeUrl } from '../utils/display';
import { useProductEditing } from '../composables/useProductEditing';
import AppIcon from './AppIcon.vue';

const props = defineProps<{
  listingId: string;
  source?: string;
  asin: string;
  sku?: string;
  variants?: { sku: string; asin: string }[];
  refreshKey?: object | string;
}>();
const editing = useProductEditing();
const record = ref<SourceCapture | null>(null);
const localBrowser = ref(prefersLocalSourceBrowser());
watch(localBrowser, preferLocalSourceBrowser);
const busy = ref(false),
  loading = ref(false),
  error = ref(''),
  progress = ref('');
let controller: AbortController | undefined;
/** 切换档案或离开页面时，释放本面板手动采集持有的编辑锁。 */
function stopCurrentRequest() {
  controller?.abort();
  controller = undefined;
  if (busy.value && editing) editing.busy.value = false;
  busy.value = false;
}
const disabled = computed(
  () => busy.value || loading.value || !!editing?.busy.value || !!editing?.active.value,
);
const keepaActive = ref(false);
const keepaUnavailable = computed(() => {
  if (!/^[A-Z0-9]{10}$/.test(props.asin || ''))
    return props.sku ? '当前子 SKU 缺少有效 ASIN，请切换子 SKU 或补齐来源资料。' : '缺少有效 ASIN，请补齐商品来源资料。';
  if (editing?.active.value) return '请先保存或取消当前编辑。';
  if (loading.value) return '正在读取报价…';
  if (busy.value && keepaActive.value) return '正在查询新品最低含运费总价…';
  if (disabled.value) return '正在处理商品，请稍候。';
  return '';
});
const currency = computed(
  () => record.value?.currency || (props.source === 'Amazon_CA' ? 'CAD' : 'USD'),
);
const postal = computed(() => (props.source === 'Amazon_CA' ? 'M5V 3L9' : '10001'));
const facts = computed(() => [
  ...(record.value?.keepa ? [
    ['来源', record.value.price_source === 'KEEPA_NEW' ? 'Keepa · 新品最低价' : record.value.keepa.review_reason ? 'Keepa · Offers 复核' : 'Keepa · 普通 Buy Box'],
    ['Keepa 更新时间', new Date(record.value.keepa.updated_at).toLocaleString('zh-CN', { hour12: false })],
    ['查询额度', (record.value.keepa.cache_hit ? '缓存命中 · ' : '') +
      `消耗 ${record.value.keepa.tokens_consumed ?? '—'} · 查询时剩余 ${record.value.keepa.tokens_left ?? '—'} tokens`],
  ] : []),
  ...(record.value?.wraith_test ? [['验证测试', record.value.wraith_test.message]] : []),
  ...(record.value?.method === 'wraith_background' ? [['采集方式', 'Wraith 后台浏览器']] : []),
  ...(record.value?.price_source === 'KEEPA_NEW' ? [
    ['含运费总价', money(record.value.selected_price, currency.value)],
    ['选价说明', record.value.price_reason || '—'],
  ] : [
    ...(record.value?.price_source ? [
      ...(record.value.price_source === 'WEB' ? [] : [
        ['FBA 商品价', money(record.value.fba_price ?? null, currency.value)],
        ['FBM 商品价', money(record.value.fbm_price ?? null, currency.value)],
      ]),
      ...(record.value.stock != null
        ? [['固定加价', money(record.value.web_adjustment, currency.value)],
           ['网页库存', [amazonStockLabel(record.value.stock_state), record.value.availability].filter(Boolean).join(' · ')]]
        : [['FBM 运费', money(record.value.fbm_shipping ?? null, currency.value)]]),
      ['采用报价', money(record.value.selected_price ?? null, currency.value) + ' · ' +
        (record.value.price_source === 'NONE' ? '未采用' : record.value.price_source === 'WEB' ? '网页普通价' : record.value.price_source)],
      ['选价说明', record.value.price_reason || '—'],
    ] : []),
    ['来源卖家', record.value?.seller || '未核验'],
    [
      `来源售价 · ${currency.value}`,
      record.value?.price ? money(record.value.price, currency.value) : '未核验',
    ],
    [
      record.value?.stock != null ? '页面运费（不计入）' : `运费 · ${currency.value}`,
      record.value?.shipping != null ? money(record.value.shipping, currency.value) : '未核验',
    ],
    ['配送时间', record.value?.delivery || '未核验'],
  ]),
  ...(record.value?.original_price && !record.value.price_source
    ? [[`划线原价 · ${currency.value}`, money(record.value.original_price, currency.value)]]
    : []),
  ...(!record.value?.price_source && !record.value?.original_price && hasCapturedPrice(record.value, props.asin)
    ? [['计价基数 · 无划线原价', money(record.value!.price, currency.value)]]
    : []),
  ...(record.value?.delivery_location ? [['配送地区', record.value.delivery_location]] : []),
]);
watch(
  () => [props.listingId, props.sku, props.asin, props.refreshKey],
  async () => {
    stopCurrentRequest();
    keepaActive.value = false;
    const request = new AbortController();
    controller = request;
    record.value = null;
    progress.value = '';
    error.value = '';
    loading.value = true;
    try {
      const result = await catalogApi.sourceCapture(props.listingId, props.sku, request.signal);
      if (!request.signal.aborted) record.value = result;
    } catch (e) {
      if (!request.signal.aborted) error.value = errorMessage(e);
    } finally {
      if (!request.signal.aborted) loading.value = false;
    }
  },
  { immediate: true },
);

async function capture(action: 'collect' | 'sync' | 'browser' | 'keepa') {
  if (disabled.value) return;
  keepaActive.value = action === 'keepa';
  const request = new AbortController();
  controller = request;
  busy.value = true;
  if (editing) editing.busy.value = true;
  error.value = '';
  progress.value = '';
  try {
    if (action === 'keepa') {
      progress.value = '正在查询该 ASIN 的新品最低含运费总价…';
      const result = await catalogApi.keepaPrice(props.listingId, props.sku, request.signal);
      if (request.signal.aborted) return;
      record.value = result;
      progress.value = result.keepa?.cache_hit ? '已复用缓存，本次未消耗额度。' : '已更新当前 ASIN 的含运费报价。';
    } else if (action === 'browser') {
      progress.value = `请在打开的 Amazon 页面设置配送邮编 ${postal.value}，完成后自动采集报价与图片…`;
      record.value = await collectSourceInBrowser(
        props.listingId,
        props.sku,
        props.asin,
        request.signal,
        true,
      );
      progress.value = '本机浏览器采集完成，地区设置保留在当前浏览器中。';
    } else if (action === 'sync') {
      const result = await catalogApi.syncSource(props.listingId, props.sku, request.signal);
      if (!request.signal.aborted) record.value = result;
    } else {
      const result = await collectProductSources(
        props.listingId,
        [{ sku: props.sku, asin: props.asin }, ...(props.sku ? [] : props.variants || [])],
        request.signal,
        false,
        (text) => {
          progress.value = text;
        },
        (sku, result) => {
          if (sku === props.sku) record.value = result;
        },
      );
      if (request.signal.aborted) return;
      if (result.errors.length) error.value = result.errors.join('；');
      progress.value = `本次取得 ${result.collected} 条商品／子 SKU 记录，其中 ${result.verifiedPrices} 条已核验计价基数`;
    }
    if (request.signal.aborted) return;
    try {
      await editing?.refresh?.();
    } catch {
      error.value = '采集结果已保存，但页面刷新失败，请刷新后查看同步信息。';
    }
  } catch (e) {
    if (controller === request) {
      progress.value = '';
      error.value = errorMessage(e);
    }
  } finally {
    if (action === 'keepa') void refreshQuota();
    if (controller === request) {
      localBrowser.value = prefersLocalSourceBrowser();
      busy.value = false;
      if (editing) editing.busy.value = false;
    }
  }
}
onBeforeUnmount(stopCurrentRequest);
</script>

<template>
  <!-- 单品用主商品面板，多变体只用当前子 SKU 面板，沿用同一请求和编辑锁。 -->
  <Teleport
    v-if="editing?.enabled.value && (sku || !variants?.length) && (source === 'Amazon' || source === 'Amazon_CA')"
    defer
    to="#product-keepa-actions"
  >
    <button
      type="button"
      class="btn primary keepa-query"
      :disabled="!!keepaUnavailable"
      :title="keepaUnavailable || '1 token 起，7 天内复用查价；异常时自动用 Offers 复核，最多另耗 12 tokens。基础价不逐笔核验会员资格。'"
      @click="capture('keepa')"
    >
      <AppIcon name="Search" />{{ busy && keepaActive ? 'Keepa 查询中…' : 'Keepa 查价' }}
    </button>
    <span v-if="keepaUnavailable" role="status">{{ keepaUnavailable }}</span>
    <span v-else-if="keepaActive && error" class="inline-error" role="alert">{{ error }}</span>
    <span v-else-if="record?.keepa" role="status">
      最近报价（含运费）<strong>{{ money(record.selected_price, currency) }}</strong> ·
      {{ new Date(record.keepa.updated_at).toLocaleString('zh-CN', { hour12: false }) }}
    </span>
    <span v-else>仅查当前{{ sku ? '子 SKU' : '商品' }}含运费价 · 1 token 起</span>
  </Teleport>
  <div class="source-capture">
    <div class="source-capture-head">
      <h3>来源采集</h3>
      <button
        v-if="editing?.enabled.value && record"
        class="btn small"
        :disabled="disabled"
        @click="capture('sync')"
      >
        补齐到商品档案
      </button>
      <button
        v-if="editing?.enabled.value"
        class="btn small"
        :disabled="disabled || !asin"
        @click="capture('collect')"
      >
        <AppIcon name="RotateCcw" />{{
          busy ? '正在采集…' : record ? '重新采集' : '采集报价与图片'
        }}
      </button>
    </div>
    <div v-if="editing?.enabled.value" class="source-capture-meta">
      <button class="btn small" :disabled="disabled || !asin" @click="capture('browser')">
        打开浏览器设置地区并采集
      </button>
      <label
        ><input
          v-model="localBrowser"
          type="checkbox"
          :disabled="disabled"
        />后续使用同一浏览器后台采集（保留地区）</label
      >
      <CollectorPluginLinks />
    </div>
    <p v-if="editing?.enabled.value" class="muted">
      商品库、图片补采、数据接入和预上架共用同一个集物采集插件。地区不是 {{ postal }}
      时会暂停等待设置；请使用同一 Chrome / Edge 普通窗口。 默认在当前员工电脑的浏览器中采集，地区与
      Cookie 保存在本机；清除 Cookie 后可能需要重新设置。
    </p>
    <p v-if="record?.original_price && !record?.price_source" class="muted">
      预上架售价按计价原价 × 倍率后将小数调整为
      .99；优先采用高于现价的划线原价，没有可用划线原价时采用已核验的普通售价。
    </p>
    <p v-if="busy" class="muted" role="status">
      {{ progress || '正在后台采集卖家、原价和图片…' }}
    </p>
    <p v-if="!busy && progress" class="muted" role="status">{{ progress }}</p>
    <p v-if="loading" class="muted" role="status">正在读取采集记录…</p>
    <template v-else-if="record">
      <dl class="source-capture-grid">
        <div v-for="[label, value] in facts" :key="label">
          <dt>{{ label }}</dt>
          <dd :class="{ 'quote-alert': (label === '网页库存' && record.stock === '0') ||
            (label === '采用报价' && record.price_source === 'NONE') }">{{ value }}</dd>
        </div>
      </dl>
      <p v-if="record.image_collection" class="source-capture-meta" role="status">
        图片采集：{{ record.image_collection.message }}
      </p>
      <details v-if="record.image_collection?.failures.length">
        <summary>查看图片采集失败原因</summary>
        <p v-for="failure in record.image_collection.failures" :key="failure.index">
          第 {{ failure.index }} 张：{{ failure.reason }}
        </p>
      </details>
      <p v-if="record.sync?.filled.length" class="source-capture-meta" role="status">
        已同步补齐商品档案 {{ record.sync.filled.length }} 处信息。
      </p>
      <p v-if="record.sync?.preserved.length" class="source-capture-meta">
        已有填写值已保留，请对照本次来源信息核对。
      </p>
      <p class="source-capture-meta">
        <a
          v-if="safeUrl(record.source_url)"
          :href="safeUrl(record.source_url)"
          target="_blank"
          rel="noopener noreferrer"
          >{{ record.asin }} ↗</a
        >
        <span>{{
          record.captured_at
            ? new Date(record.captured_at).toLocaleString('zh-CN', { hour12: false })
            : ''
        }}</span>
      </p>
      <ul v-if="record.issues?.length" class="source-capture-issues">
        <li v-for="issue in record.issues" :key="issue">{{ issue }}</li>
      </ul>
    </template>
    <p v-else class="muted">{{ sku ? '该子 SKU 暂无来源采集记录' : '主商品暂无来源采集记录' }}</p>
    <button v-if="busy" class="btn small" @click="controller?.abort()">
      <AppIcon name="X" />取消采集
    </button>
    <p v-if="error" role="alert" class="inline-error">{{ error }}</p>
  </div>
</template>

<style scoped>
.source-capture-grid dd.quote-alert { color: #b42318; font-weight: 700; }
.btn.keepa-query {
  min-height: 38px;
  padding: 9px 18px;
  font-size: 14px;
  font-weight: 600;
  background: #185bbb;
  border-color: #185bbb;
}
.btn.keepa-query:enabled:hover { background: #10458f; }
.btn.keepa-query:disabled {
  opacity: 1;
  background: #dceafb;
  color: #365e8e;
  border-color: #b2cae7;
  cursor: not-allowed;
}
</style>

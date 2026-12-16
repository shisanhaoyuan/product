<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue';
import { prelistingApi } from '../api/prelisting';
import type {
  ListingStore,
  PlanInput,
  PrelistingPreview as Preview,
  PrelistingSelection,
  PrelistingSelectionItem,
  TemplateOptions,
} from '../api/types';
import { errorMessage, money } from '../utils/display';
import { collectMissingPrices } from '../utils/sourceCollection';
import { previewVariantAttributes } from '../utils/variantPreview';
import PrelistingPreview from './PrelistingPreview.vue';
import AppIcon from './AppIcon.vue';
import FilterSelect from './FilterSelect.vue';
function selectionPrice(item: PrelistingSelectionItem, price: string | null) {
  const currency = item.currency || (['Amazon_CA', 'GigaB2B_CA'].includes(item.source) ? 'CAD' : 'USD');
  const formatted = money(price, currency);
  return formatted === '—' ? '未获取' : formatted;
}
const props = defineProps<{ selection: PrelistingSelection; count: number; source?: string }>();
const emit = defineEmits<{ close: []; created: [id: string] }>();
const dialog = ref<HTMLDialogElement>();
const stores = ref<ListingStore[]>([]),
  storeId = ref(''),
  brand = ref(''),
  multiplier = ref('');
const collectionProgress = ref('');
const busy = ref(false),
  error = ref(''),
  preview = ref<Preview>();
const templates = ref<TemplateOptions['items']>([]);
const selectedTemplates = ref<Record<string, string>>({});
const templatesLoading = ref(false);
const reusableTemplates = computed(() => templates.value.filter(item => item.options.length));
const selectedTemplateCount = computed(() => reusableTemplates.value.filter(item =>
  item.options.some(option => option.batch_id === selectedTemplates.value[item.listing_id]),
).length);
function reuseAllTemplates() {
  if (busy.value || templatesLoading.value) return;
  selectedTemplates.value = Object.fromEntries(reusableTemplates.value.map(item => [
    item.listing_id,
    item.options.find(option => option.batch_id === selectedTemplates.value[item.listing_id])?.batch_id
      || item.options[0]!.batch_id,
  ]));
}

const selectionItems = ref<PrelistingSelectionItem[]>([]);
const selectedVariants = ref<Record<string, string[]>>({});
const selectionLoading = ref(false);
const storeOptions = computed(() =>
  stores.value
    .filter(
      (store) =>
        store.active &&
        (store.marketplace || 'US') ===
          (['GigaB2B_CA', 'Amazon_CA'].includes(props.source || '') ? 'CA' : 'US'),
    )
    .map((store) => ({
      value: String(store.id),
      label:
        store.name + (store.marketplace_name !== store.name ? ' · ' + store.marketplace_name : ''),
    })),
);
let templateController: AbortController | undefined;
let submitted: PlanInput | undefined;
let requestKey = '';
let controller: AbortController | undefined;
const selectedCount = computed(() =>
  Object.values(selectedVariants.value).reduce((sum, values) => sum + values.length, 0),
);
const totalVariantCount = computed(() =>
  selectionItems.value.reduce((sum, item) => sum + item.variants.length, 0),
);
const allVariantsSelected = computed(
  () => totalVariantCount.value > 0 && selectedCount.value === totalVariantCount.value,
);
const effectiveSelection = computed<PrelistingSelection>(() => ({
  listing_ids: selectionItems.value.map((item) => item.listing_id),
  variant_skus: selectedVariants.value,
}));
const valid = computed(
  () =>
    !!storeId.value &&
    selectedCount.value > 0 &&
    !templatesLoading.value &&
    !!brand.value.trim() &&
    Number(multiplier.value) > 0 &&
    Number(multiplier.value) <= 100,
);
watch(
  storeId,
  (value) => {
    brand.value = stores.value.find((store) => String(store.id) === value)?.default_brand || '';
    void loadTemplates();
  },
  { flush: 'sync' },
);
watch(
  [storeId, brand, multiplier],
  () => {
    preview.value = undefined;
    submitted = undefined;
    requestKey = '';
  },
  { flush: 'sync' },
);
watch(
  selectedVariants,
  () => {
    preview.value = undefined;
    submitted = undefined;
    requestKey = '';
    if (storeId.value) void loadTemplates();
  },
  { deep: true },
);
function setVariant(item: PrelistingSelectionItem, sku: string, checked: boolean) {
  const selected = new Set(selectedVariants.value[item.listing_id] || []);
  if (checked) selected.add(sku);
  else selected.delete(sku);
  selectedVariants.value[item.listing_id] = item.variants
    .map((variant) => variant.sku)
    .filter((value) => selected.has(value));
}
function selectAllVariants() {
  selectedVariants.value = Object.fromEntries(
    selectionItems.value.map((item) => [
      item.listing_id,
      item.variants.map((variant) => variant.sku),
    ]),
  );
}
function clearVariants() {
  selectedVariants.value = Object.fromEntries(
    selectionItems.value.map((item) => [item.listing_id, []]),
  );
}
function selectItemVariants(item: PrelistingSelectionItem, checked: boolean) {
  selectedVariants.value[item.listing_id] = checked
    ? item.variants.map((variant) => variant.sku)
    : [];
}
watch(
  selectedTemplates,
  () => {
    if (!multiplier.value) {
      const chosen = templates.value.flatMap((item) =>
        item.options.filter(
          (option) => option.batch_id === selectedTemplates.value[item.listing_id],
        ),
      );
      if (chosen[0]) multiplier.value = chosen[0].multiplier;
    }
    preview.value = undefined;
    submitted = undefined;
    requestKey = '';
  },
  { deep: true },
);
async function loadTemplates() {
  templateController?.abort();
  templates.value = [];
  selectedTemplates.value = {};
  if (!storeId.value) return;
  const current = new AbortController();
  templateController = current;
  templatesLoading.value = true;
  error.value = '';
  try {
    const result = await prelistingApi.templates(
      {
        ...effectiveSelection.value,
        store_id: Number(storeId.value),
        brand: brand.value || '待设置',
        multiplier: '1',
      },
      current.signal,
    );
    if (!current.signal.aborted) templates.value = result.items;
  } catch (e) {
    if (!current.signal.aborted) error.value = errorMessage(e);
  } finally {
    if (!current.signal.aborted) templatesLoading.value = false;
  }
}
onMounted(async () => {
  dialog.value?.showModal();
  selectionLoading.value = true;
  try {
    const [availableStores, selected] = await Promise.all([
      prelistingApi.stores(),
      prelistingApi.selection(
        props.selection.filters
          ? { filters: props.selection.filters }
          : { listing_ids: props.selection.listing_ids, variant_filters: props.selection.variant_filters },
      ),
    ]);
    stores.value = availableStores;
    selectionItems.value = selected.items;
    const choices: Record<string, string[]> = {};
    for (const item of selected.items) {
      const available = item.variants.map((variant) => variant.sku);
      const initial = props.selection.variant_skus?.[item.listing_id];
      choices[item.listing_id] = initial
        ? available.filter((sku) => initial.includes(sku))
        : available;
    }
    selectedVariants.value = choices;
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    selectionLoading.value = false;
  }
});
onBeforeUnmount(() => {
  controller?.abort();
  templateController?.abort();
});
async function calculate(collectPrices = false) {
  if (busy.value) return;
  busy.value = true;
  error.value = '';
  preview.value = undefined;
  controller?.abort();
  controller = new AbortController();
  const input: PlanInput = {
    ...effectiveSelection.value,
    store_id: Number(storeId.value),
    brand: brand.value.trim(),
    multiplier: multiplier.value,
    template_batches: Object.fromEntries(
      Object.entries(selectedTemplates.value).filter(([, value]) => !!value),
    ),
  };
  try {
    const signal = controller.signal;
    let result = await prelistingApi.preview(input, signal);
    const collected = collectPrices ? await collectMissingPrices(result, signal, /* 展示预上架前补采价格的当前进度。 */ (message) => {
      collectionProgress.value = message;
    }) : { attempted: 0, errors: [] };
    if (collected.attempted) result = await prelistingApi.preview(input, signal);
    signal.throwIfAborted();
    preview.value = result;
    if (collected.errors.length) error.value = collected.errors.join('；');
    submitted = input;
    requestKey = crypto.randomUUID();
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
    collectionProgress.value = '';
  }
}
async function create() {
  if (!preview.value || !submitted || busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    const batch = await prelistingApi.create(submitted, preview.value.preview_hash, requestKey, preview.value.preview_baseline);
    emit('created', batch.id);
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <dialog
    ref="dialog"
    class="prelisting-dialog"
    :class="{ 'has-preview': !!preview }"
    aria-labelledby="plan-dialog-title"
    @cancel.prevent="!busy && emit('close')"
  >
    <div class="composer-header">
      <div>
        <h2 id="plan-dialog-title">批量预上架</h2>
        <p>
          {{
            selection.variant_skus
              ? '所选子变体'
              : selection.filters
                ? '当前筛选的全部结果（跨页）'
                : '手动勾选商品'
          }}
          · {{ selectionLoading ? count : selectedCount }}
          {{ selection.variant_skus || selectionLoading ? '个 SKU' : '件' }}
        </p>
      </div>
      <button
        type="button"
        class="composer-close"
        aria-label="关闭预上架弹窗"
        title="关闭"
        :disabled="busy"
        @click="emit('close')"
      >
        <AppIcon name="X" />
      </button>
    </div>
    <div class="composer-body">
      <section class="variant-selection" aria-label="选择上架子变体">
        <div class="variant-selection-head">
          <div>
            <strong>选择要上架的商品 / 子变体</strong
            ><span
              >{{ selectedCount }} /
              {{ totalVariantCount }} 个 SKU 已选择</span
            >
          </div>
          <div class="variant-selection-actions">
            <button
              type="button"
              class="btn small"
              :disabled="busy || selectionLoading"
              @click="allVariantsSelected ? clearVariants() : selectAllVariants()"
            >
              {{ allVariantsSelected ? '取消全选' : '全选' }}
            </button>
            <button
              type="button"
              class="btn small"
              :disabled="busy || selectionLoading || selectedCount === 0"
              @click="clearVariants"
            >
              清空
            </button>
          </div>
        </div>
        <p v-if="selectionLoading" class="muted" role="status">正在读取商品子变体…</p>
        <p v-else-if="!selectionItems.length" class="muted">
          没有可选商品或商品已发生变化，请关闭后重新选择。
        </p>
        <div v-else class="variant-selection-list">
          <article
            v-for="item in selectionItems"
            :key="item.listing_id"
            class="variant-selection-product"
          >
            <div class="variant-selection-product-head">
              <img v-if="item.image" :src="item.image" :alt="item.title" />
              <div>
                <strong>{{ item.title || item.asin || item.listing_id }}</strong
                ><small
                  >{{ item.asin || item.source }} ·
                  {{ selectedVariants[item.listing_id]?.length || 0 }} /
                  {{ item.variants.length }} 个</small
                >
              </div>
              <button
                type="button"
                class="btn small"
                :disabled="busy"
                @click="
                  selectItemVariants(
                    item,
                    (selectedVariants[item.listing_id]?.length || 0) !== item.variants.length,
                  )
                "
              >
                {{
                  (selectedVariants[item.listing_id]?.length || 0) === item.variants.length
                    ? '取消全选'
                    : '全选本商品'
                }}
              </button>
            </div>
            <div class="variant-selection-skus">
              <label
                v-for="variant in item.variants"
                :key="variant.sku"
                class="variant-selection-sku"
              >
                <input
                  type="checkbox"
                  :checked="selectedVariants[item.listing_id]?.includes(variant.sku)"
                  :disabled="busy || selectionLoading"
                  @change="
                    setVariant(item, variant.sku, ($event.target as HTMLInputElement).checked)
                  "
                />
                <img
                  v-if="variant.image"
                  :src="variant.image"
                  :alt="`${variant.asin || variant.sku} 商品图片`"
                  loading="lazy"
                />
                <span
                  ><b>{{ variant.asin || variant.sku }}</b>
                  <small class="variant-selection-price">
                    商品库价格 · {{ selectionPrice(item, variant.price) }}
                  </small>
                  <small v-if="variant.sku === '__parent__'">单体商品</small>
                  <small v-else-if="previewVariantAttributes(variant.attributes).length">
                    <template
                      v-for="attribute in previewVariantAttributes(variant.attributes).slice(0, 2)"
                      :key="attribute.label"
                    >{{ attribute.label }}：{{ attribute.value }}<br /></template>
                  </small></span
                >
              </label>
            </div>
          </article>
        </div>
        <p v-if="selectedCount === 0" class="seller-risk-label">请至少选择一个 SKU 上架。</p>
      </section>
      <div v-if="preview?.items.some(item => item.variants.some(variant => variant.capture_required))" class="notice">
        部分商品缺少可用原价，已保留预览。可先核对商品库资料，再手动补采缺价商品。
        <button class="btn small" :disabled="busy || !valid" @click="calculate(true)">补采缺失原价并重新预览</button>
      </div>
      <p v-if="collectionProgress" class="notice" role="status">{{ collectionProgress }}</p>
      <button v-if="collectionProgress" class="btn small" @click="controller?.abort()">
        取消采集
      </button>
      <form id="prelisting-settings" class="plan-form composer-form" @submit.prevent="calculate(false)">
        <div class="composer-store-field">
          <span>上架店铺</span>
          <FilterSelect
            v-model="storeId"
            class="composer-store-select"
            label="选择目标店铺"
            :options="storeOptions"
            :disabled="busy"
            searchable
            search-placeholder="搜索店铺名称，例如 MYZ、21"
          />
        </div>
        <label
          >品牌<input
            v-model="brand"
            required
            maxlength="100"
            placeholder="选择店铺后自动带入，也可手动填写"
            :disabled="busy"
        /></label>
        <label
          >价格倍率<input
            v-model="multiplier"
            type="number"
            required
            min="0.0001"
            max="100"
            step="0.0001"
            placeholder="例如 1.15"
            :disabled="busy"
        /></label>
      </form>
      <p v-if="storeId" class="muted">同一商品可再次创建上架批次；同店铺沿用原平台 SKU，提交后更新该 SKU 的商品资料，按店铺队列依次发送。</p>
      <section v-if="storeId" class="template-reuse" aria-label="复用已填写模板">
        <div class="template-reuse-heading">
          <div>
            <h3>复用已填写模板</h3>
            <span v-if="!templatesLoading" class="muted">已选择 {{ selectedTemplateCount }} / {{ reusableTemplates.length }} 件可复用商品</span>
          </div>
          <div class="template-reuse-actions">
            <button type="button" class="btn small" :disabled="busy || templatesLoading || !reusableTemplates.length || selectedTemplateCount === reusableTemplates.length" @click="reuseAllTemplates">
              一键复用模板
            </button>
            <button v-if="selectedTemplateCount" type="button" class="btn ghost small" :disabled="busy || templatesLoading" @click="selectedTemplates = {}">取消全部复用</button>
          </div>
        </div>
        <p v-if="reusableTemplates.length" class="muted">一键为未选择的商品选用最近更新的可用模板，保留已手动选择的模板；没有模板的商品按原流程新建。</p>
        <p class="muted">
          保留类目、属性、图片和文案，自动替换本店品牌。倍率为空时沿用所选模板；售价按本次倍率计算，平台
          SKU、编码与发货仓按目标店铺处理，提交前需重新校验。
        </p>
        <p v-if="templatesLoading" role="status">正在查找该商品的历史模板…</p>
        <p v-else-if="!templates.some((item) => item.options.length)" class="muted">
          所选商品暂无覆盖对应子 SKU 的已填写模板，可按原流程新建。
        </p>
        <label
          v-for="item in reusableTemplates"
          :key="item.listing_id"
          class="template-reuse-item"
        >
          <span :title="item.title">{{ item.title }}</span>
          <select
            v-model="selectedTemplates[item.listing_id]"
            :disabled="busy"
            :aria-label="item.title + '的刊登模板'"
          >
            <option :value="undefined">不复用，重新填写</option>
            <option v-for="option in item.options" :key="option.batch_id" :value="option.batch_id">
              {{ option.store_name }} · {{ option.brand }} · {{ option.sku_count }} 个 SKU ·
              {{ option.updated_at.slice(0, 10) }} · {{ option.batch_id.slice(0, 8) }}
            </option>
          </select>
        </label>
      </section>
      <div class="composer-actions">
        <p class="composer-hint">
          {{
            source === 'Saleyee'
              ? '赛盈采购价（不另加运费）'
              : ['GigaB2B', 'GigaB2B_CA'].includes(source || '')
                ? '来源普通单价＋物流费（含打包）'
                : '来源采集原价'
          }}
          × 本次倍率<br />
          <span>{{
            ['GigaB2B', 'GigaB2B_CA'].includes(source || '') || source === 'Saleyee'
              ? '供应商按供应商 SKU 独立计价 · 保留两位小数'
              : '按当前 SKU／ASIN 使用库内原价计价 · 缺价时手动补采'
          }}</span>
        </p>
        <button
          form="prelisting-settings"
          class="btn primary composer-preview"
          :disabled="busy || !valid"
        >
          {{ busy ? '正在处理…' : preview ? '重新生成预览' : '生成预览'
          }}<AppIcon name="ArrowRight" />
        </button>
      </div>
      <div v-if="error" role="alert" class="error-box">{{ error }}</div>
      <template v-if="preview"
        ><PrelistingPreview :preview="preview" />
        <div class="plan-footer">
          <span class="muted">保存为待确认批次，尚未提交到平台。</span
          ><button class="btn primary" :disabled="busy || !preview.can_create" @click="create">
            {{ busy ? '正在保存…' : '创建待上架批次' }}
          </button>
        </div></template
      >
    </div>
  </dialog>
</template>
<style scoped>
.template-reuse-heading,
.template-reuse-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}
.template-reuse-heading .muted { font-size: 12px; }

.variant-selection-price {
  color: var(--accent, #2563eb);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.composer-form {
  align-items: start;
}
.composer-store-field {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
  color: #506078;
  font-size: 12px;
  font-weight: 550;
}
.composer-store-select {
  width: 100%;
}
/* Keep the menu inside the modal's layout so its scroll boundary cannot clip it. */
.composer-store-select :deep(.filter-select-options) {
  position: relative;
  top: auto;
  margin-top: 6px;
  box-sizing: border-box;
  max-height: min(280px, 40vh);
  overscroll-behavior: contain;
}
.composer-store-select :deep(summary) {
  box-sizing: border-box;
  height: 44px;
  font-size: 13px;
  font-weight: 400;
  color: var(--ink);
}
.composer-store-select :deep(.filter-select-options button) {
  font-size: 14px;
  min-height: 40px;
}
@media (max-width: 600px) {
  .composer-store-field {
    grid-column: 1 / -1;
  }
}
</style>

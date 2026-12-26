<script setup lang="ts">
import { sourceInfo, sourceFromPath, isSupplier } from '../utils/productSources';
import SaleyeeSourceFacts from '../components/SaleyeeSourceFacts.vue';
import ProductStoreHistory from '../components/ProductStoreHistory.vue';
import { computed, nextTick, onBeforeUnmount, provide, ref, watch } from 'vue';
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router';
import { catalogApi } from '../api/client';
import type { ProductDetail } from '../api/types';
import { useCatalog } from '../composables/useCatalog';
import {
  errorMessage,
  evidenceLabels,
  money,
  priceRange,
  productStatus,
  safeUrl,
  text,
} from '../utils/display';
import AppIcon from '../components/AppIcon.vue';
import CopyContent from '../components/CopyContent.vue';
import VariantImages from '../components/VariantImages.vue';
import StatusBadge from '../components/StatusBadge.vue';
import VariantPanel from '../components/VariantPanel.vue';
import PrelistingComposer from '../components/PrelistingComposer.vue';
import SellerRiskPanel from '../components/SellerRiskPanel.vue';
import InlineEdit from '../components/InlineEdit.vue';
import ProductAttributes from '../components/ProductAttributes.vue';
import ReviewIssueList from '../components/ReviewIssueList.vue';
import { reviewIssues, type ReviewIssue } from '../utils/reviewIssues';
import GigaSourceFacts from '../components/GigaSourceFacts.vue';
import SourceCapturePanel from '../components/SourceCapturePanel.vue';
import { productEditingKey, type EditTarget } from '../composables/useProductEditing';
const route = useRoute();
const router = useRouter();
const listingSkus = ref<string[]>();
const wholeProductPlan = ref(false);
function openVariantPlan(skus: string[]) {
  if (editActive.value || editBusy.value || !skus.length) return;
  listingSkus.value = skus;
}
function variantPlanCreated(id: string) {
  listingSkus.value = undefined;
  wholeProductPlan.value = false;
  void router.push('/prelisting/' + id);
}
const { stats, refreshStats } = useCatalog(
  () => product.value?.source || sourceFromPath(route.path).source,
);
const product = ref<ProductDetail>(),
  loading = ref(true),
  error = ref('');
const attributeSearch = ref(''),
  activeSection = ref('copy'),
  message = ref('');
const editActive = ref(''),
  editBusy = ref(false),
  editMessage = ref(''),
  resetConfirm = ref(false);
const variantPanel = ref<InstanceType<typeof VariantPanel>>();
const reviewConfirm = ref(false),
  reviewNote = ref(''),
  reviewError = ref(''),
  locateMessage = ref('');
const readableIssues = computed(() => (product.value ? reviewIssues(product.value) : []));
const reviewed = computed(
  () => !!product.value?.manual_review?.valid && product.value.manual_review.complete,
);
let highlighted: HTMLElement | undefined;
let highlightTimer: ReturnType<typeof setTimeout> | undefined;
async function locateIssue(issue: ReviewIssue) {
  if (editActive.value || editBusy.value) return;
  locateMessage.value = '';
  if (issue.sku) variantPanel.value?.selectVariant(issue.sku);
  // Review identifiers can describe checks, not actual fields. Never use them as filters.
  attributeSearch.value = '';
  await nextTick();
  let node: HTMLElement | undefined;
  if (issue.field && issue.section !== 'attributes') {
    const scope =
      issue.sku && issue.field.startsWith('copy.')
        ? document.getElementById('variant-detail')
        : document;
    node = Array.from(scope?.querySelectorAll<HTMLElement>('[data-edit-field]') || []).find(
      (el) => el.dataset.editField === issue.field && el.dataset.editSku === issue.sku,
    );
  }
  if (issue.section === 'attributes') {
    const normalize = (value: string) => value.replace(/::(?:measure|unit)$/i, '').toLowerCase();
    const base = normalize(issue.field);
    const candidates = Array.from(
      document.querySelectorAll<HTMLElement>('#section-attributes [data-field-key]'),
    );
    node = candidates.find((el) => normalize(el.dataset.fieldKey || '') === base);
    node ||= candidates.find((el) => normalize(el.dataset.fieldKey || '').endsWith(' / ' + base));
  }
  if (!node && issue.sku)
    node = Array.from(document.querySelectorAll<HTMLElement>('[data-variant]')).find(
      (el) => el.dataset.variant === issue.sku,
    );
  const exact = !!node;
  node ||= document.getElementById('section-' + issue.section) || undefined;
  if (!node) return;
  let parent = node.parentElement;
  while (parent) {
    if (parent instanceof HTMLDetailsElement) parent.open = true;
    parent = parent.parentElement;
  }
  activeSection.value = issue.section;
  highlighted?.classList.remove('review-location-highlight');
  clearTimeout(highlightTimer);
  highlighted = node;
  node.classList.add('review-location-highlight');
  node.scrollIntoView({ behavior: 'smooth', block: exact ? 'center' : 'start', inline: 'center' });
  node.setAttribute('tabindex', node.getAttribute('tabindex') || '-1');
  node.focus({ preventScroll: true });
  highlightTimer = setTimeout(() => node?.classList.remove('review-location-highlight'), 3500);
  locateMessage.value = exact
    ? `已定位：${issue.location} · ${issue.title}`
    : `已打开${issue.location}；原记录未提供可对应的具体字段，请核对该区域。`;
}
async function saveReview(complete: boolean) {
  if (!product.value?.local_edit || editBusy.value || editActive.value) return;
  editBusy.value = true;
  reviewError.value = '';
  try {
    product.value = await catalogApi.reviewProduct(
      product.value.id,
      product.value.local_edit.revision,
      complete,
      reviewNote.value,
    );
    reviewConfirm.value = false;
    reviewNote.value = '';
    editMessage.value = complete ? '已标记为已核验完整 · 人工确认' : '已恢复为待复核';
    try {
      await refreshStats();
    } catch {
      reviewError.value = '确认已保存，但统计刷新失败，请刷新页面查看。';
    }
  } catch (error) {
    reviewError.value = errorMessage(error);
  } finally {
    editBusy.value = false;
  }
}
// 按登录角色决定编辑权限。
const canEdit = computed(() => true);
/** 带上字段身份和版本保存更改，更新商品及问题列表。 */
async function saveField(target: EditTarget, value: unknown) {
  if (!product.value?.local_edit || editBusy.value) return;
  editBusy.value = true;
  editMessage.value = '';
  try {
    product.value = await catalogApi.editProduct(
      product.value.id,
      product.value.local_edit.revision,
      target,
      value,
    );
    editMessage.value = '已保存到商品库 · 未同步 ERP';
    refreshStats().catch(() => {});
  } finally {
    editBusy.value = false;
  }
}
provide(productEditingKey, {
  listingId: computed(() => product.value?.id || ''),
  enabled: canEdit,
  active: editActive,
  busy: editBusy,
  save: saveField,
  refresh: async () => {
    if (!product.value) return;
    const id = product.value.id;
    const updated = await catalogApi.product(id);
    if (product.value?.id !== id) return;
    product.value = updated;
    await refreshStats();
  },
});
async function resetEdits() {
  if (!product.value?.local_edit || editBusy.value || editActive.value) return;
  editBusy.value = true;
  try {
    product.value = await catalogApi.resetProduct(
      product.value.id,
      product.value.local_edit.revision,
    );
    editMessage.value = '已恢复来源记录';
    resetConfirm.value = false;
    refreshStats().catch(() => {});
  } catch (e) {
    editMessage.value = errorMessage(e);
  } finally {
    editBusy.value = false;
  }
}
function canLeave() {
  if (editBusy.value) return false;
  return !editActive.value || window.confirm('当前内容尚未保存，离开将放弃这次输入。继续离开？');
}
onBeforeRouteLeave(canLeave);
onBeforeRouteUpdate(canLeave);
function beforeUnload(event: BeforeUnloadEvent) {
  if (editActive.value || editBusy.value) {
    event.preventDefault();
    event.returnValue = '';
  }
}
window.addEventListener('beforeunload', beforeUnload);
let controller: AbortController | undefined;
const sections = computed(() => [
  { id: 'copy', label: '主商品文案' },
  { id: 'variants', label: `子变体 ${product.value?.variants.length || 0}` },
  { id: 'attributes', label: '填写属性' },
  { id: 'checks', label: '核验与待复核' },
  { id: 'evidence', label: '来源证据' },
]);
const identity = computed(() => {
  const p = product.value;
  if (!p) return [];
  return [
    [
      isSupplier(p.source)
        ? sourceInfo(p.source).label + '来源类目'
        : '商品类目（已记录 Product Type）',
      p.category || '未记录类目',
    ],
    ['商品 SKU', p.sku],
    ['平台 SKU', p.platform_sku || (p.variants.length ? '见子变体表' : '未记录')],
    ['商品卖家', p.seller || '未采集 · 不以品牌替代'],
    ['上传账号 / 创建人', p.creator],
    ['上传时间', p.uploaded_at],
    ['快照时间', new Date(p.observed_at).toLocaleString('zh-CN', { hour12: false })],
  ];
});
const provenance = computed(() => {
  const p = product.value;
  if (!p) return [];
  return [
    ['数据类型', evidenceLabels[p.evidence_kind]],
    ['来源文件', p.evidence.relative_file || p.evidence.file || 'API 导入'],
    ['文件 SHA-256', p.evidence.sha256 || '未提供'],
    ['准确模板', p.template],
    ['原商品记录 ID', p.record_id],
    ['时间依据', p.evidence.timestamp_basis || '上游 observed_at'],
    ['导入说明', p.evidence.note || ''],
  ];
});
async function load() {
  controller?.abort();
  const request = new AbortController();
  controller = request;
  loading.value = true;
  product.value = undefined;
  error.value = '';
  attributeSearch.value = '';
  activeSection.value = 'copy';
  message.value = '';
  editActive.value = '';
  editMessage.value = '';
  resetConfirm.value = false;
  reviewConfirm.value = false;
  reviewNote.value = '';
  reviewError.value = '';
  locateMessage.value = '';
  try {
    const result = await catalogApi.product(String(route.params.id), request.signal);
    if (request.signal.aborted) return;
    product.value = result;
    const expectedPath = sourceInfo(result.source).detail + result.id;
    if (route.path !== expectedPath) await router.replace(expectedPath);
    if (!stats.value) await refreshStats();
  } catch (reason) {
    if (!request.signal.aborted) error.value = errorMessage(reason);
  } finally {
    if (!request.signal.aborted) loading.value = false;
  }
}
function goSection(id: string) {
  activeSection.value = id;
  document.getElementById('section-' + id)?.scrollIntoView({ behavior: 'smooth' });
}
async function copyAsin() {
  try {
    await navigator.clipboard.writeText(product.value?.asin || '');
    message.value = '已复制 ASIN';
  } catch {
    message.value = '无法访问剪贴板，请手动复制';
  }
}
watch(() => route.params.id, load, { immediate: true });
onBeforeUnmount(() => {
  clearTimeout(highlightTimer);
  controller?.abort();
  window.removeEventListener('beforeunload', beforeUnload);
});
</script>
<template>
  <RouterLink
    class="back-link"
    :to="sourceInfo(product?.source || sourceFromPath(route.path).source).path"
    ><AppIcon name="ArrowLeft" />返回{{
      sourceInfo(product?.source || sourceFromPath(route.path).source).name
    }}</RouterLink
  >
  <div v-if="loading" class="loading">正在读取商品详情…</div>
  <div v-else-if="error" class="error-box">
    {{ error }} <button class="btn small" @click="load">重试</button>
  </div>
  <template v-else-if="product">
    <section
      v-if="canEdit && (product.source === 'Amazon' || product.source === 'Amazon_CA')"
      class="keepa-bar"
      aria-label="Keepa 查价"
    >
      <label v-if="product.variants.length">
        当前子 SKU
        <select
          :value="variantPanel?.selectedSku"
          :disabled="!!editActive || editBusy"
          @change="variantPanel?.selectVariant(($event.target as HTMLSelectElement).value)"
        >
          <option v-for="row in product.variants" :key="row.sku" :value="row.sku">
            {{ row.sku }} · {{ row.asin || '缺少 ASIN' }}
          </option>
        </select>
      </label>
      <strong v-else>ASIN：{{ product.asin || '未记录' }}</strong>
      <div id="product-keepa-actions"></div>
    </section>
    <ProductStoreHistory :entries="product.store_history" />
    <div class="page-heading detail-heading">
      <div>
        <p class="eyebrow">PRODUCT / {{ product.asin }}</p>
        <InlineEdit :value="product.copy.title" :target="{ field: 'copy.title' }" label="主商品标题"
          ><h1>{{ product.copy.title || product.sku }}</h1></InlineEdit
        >
        <p class="subtitle">
          {{ product.store }} <span class="dot-separator">/</span> {{ product.brand }}
          <span class="dot-separator">/</span> {{ product.template }}
        </p>
        <button
          v-if="isSupplier(product.source) && canEdit"
          class="btn primary"
          :disabled="product.source === 'GigaB2B_CA' || !!editActive || editBusy"
          :title="product.source === 'GigaB2B_CA' ? '等待 Walmart 加拿大站接入后开放' : undefined"
          @click="wholeProductPlan = true"
        >
          预上架此商品
        </button>
        <div class="detail-status">
          <StatusBadge :type="productStatus(product).type">{{
            productStatus(product).label
          }}</StatusBadge
          ><StatusBadge :type="product.evidence_kind === 'persisted_readback' ? 'blue' : 'warn'">{{
            evidenceLabels[product.evidence_kind]
          }}</StatusBadge
          ><StatusBadge :type="product.save_succeeded ? 'good' : 'warn'">{{
            product.local_edit?.changed
              ? '手工修改 · 未同步 ERP'
              : product.save_succeeded
                ? '双保存已确认'
                : '保存未确认'
          }}</StatusBadge>
        </div>
      </div>
      <a class="btn small" :href="'/api/products/' + product.id" target="_blank" rel="noopener"
        >查看 JSON ↗</a
      >
    </div>
    <div class="product-edit-status">
      <span v-if="editMessage" role="status">{{ editMessage }}</span>
      <span v-else-if="product.local_edit?.changed"
        >本地修改 {{ product.local_edit.changes.length }} 项 ·
        {{ new Date(product.local_edit.updated_at).toLocaleString('zh-CN') }} · 来源快照已保留</span
      >
      <button
        v-if="canEdit && product.local_edit?.changed && !resetConfirm"
        class="btn small"
        :disabled="editBusy || !!editActive"
        @click="resetConfirm = true"
      >
        <AppIcon name="RotateCcw" />恢复来源记录
      </button>
      <template v-if="resetConfirm"
        ><span>放弃此商品全部本地修改？</span
        ><button class="btn small" :disabled="editBusy || !!editActive" @click="resetEdits">
          确认恢复</button
        ><button class="btn small" @click="resetConfirm = false">取消</button></template
      >
    </div>
    <div
      v-if="product.local_edit?.source_changed || product.local_edit?.conflicts.length"
      class="notice warning notice-space"
    >
      来源记录在本地编辑后有更新，请对照来源快照重新核对。{{
        product.local_edit.conflicts.length
          ? '部分已编辑子 SKU 在新来源中不存在，未将其内容应用到其他变体。'
          : ''
      }}
    </div>
    <div v-if="product.evidence_kind !== 'persisted_readback'" class="notice warning notice-space">
      {{
        isSupplier(product.source)
          ? '本商品为供应商 API 来源资料，尚未完成目标店铺的填写与上架核验。'
          : '本商品没有可用的独立产品库回读。下方为历史编辑快照，不能视为已保存的 ERP 内容。'
      }}
    </div>
    <div class="detail-top">
      <section class="section">
        <VariantImages :key="product.id" :images="product.images" :asin="product.asin" hero />
      </section>
      <section class="section" id="section-identity">
        <div class="section-head">
          <h2>商品档案</h2>
          <StatusBadge>{{
            product.variants.length ? product.variants.length + ' 个子变体' : '未记录子变体'
          }}</StatusBadge>
        </div>
        <div class="section-body">
          <div class="identity-grid">
            <div class="identity-item">
              <label>ASIN</label>
              <div class="value mono">
                {{ product.asin || '不适用'
                }}<button
                  v-if="product.asin"
                  class="copy-button"
                  title="复制 ASIN"
                  aria-label="复制 ASIN"
                  @click="copyAsin"
                >
                  <AppIcon name="Copy" /></button
                ><span role="status">{{ message }}</span>
              </div>
            </div>
            <div v-for="[label, value] in identity" :key="label" class="identity-item">
              <label>{{ label }}</label>
              <InlineEdit
                v-if="label === '商品卖家'"
                :value="product.seller"
                :target="{ field: 'seller' }"
                label="商品卖家"
                ><div class="value">{{ product.seller || '未采集' }}</div></InlineEdit
              >
              <div v-else class="value">{{ value || '未记录' }}</div>
            </div>
            <div class="identity-item">
              <label>品牌</label
              ><InlineEdit :value="product.brand" :target="{ field: 'brand' }" label="品牌" />
            </div>
            <div class="identity-item">
              <label>EAN</label
              ><InlineEdit :value="product.ean" :target="{ field: 'ean' }" label="主商品 EAN" />
            </div>
            <div class="identity-item">
              <label>商品来源</label>
              <div class="value">
                <a
                  v-if="safeUrl(product.source_url)"
                  :href="safeUrl(product.source_url)"
                  target="_blank"
                  rel="noopener noreferrer"
                  >{{ product.source }} · 打开来源页面 ↗</a
                ><template v-else>{{ product.source }}</template>
              </div>
            </div>
          </div>
          <div class="detail-facts">
            <div v-if="product.source.startsWith('Amazon')" class="detail-fact">
              <label>采购价 · {{ product.source === 'Amazon_CA' ? 'CAD' : 'USD' }}</label>
              <strong>{{ priceRange((product.variants.length ? product.variants : [product])
                .map(item => item.purchase_price ?? null), product.source === 'Amazon_CA' ? 'CAD' : 'USD') }}</strong>
            </div>
            <div class="detail-fact">
              <label
                >{{
                  isSupplier(product.source)
                    ? '商品库编辑单价'
                    : product.variants.length
                      ? '子变体售价范围'
                      : '售价'
                }}
                ·
                {{
                  isSupplier(product.source)
                    ? product.source_facts.currency || '币种未返回'
                    : product.source === 'Amazon_CA'
                      ? 'CAD'
                      : 'USD'
                }}</label
              ><InlineEdit
                :value="product.price"
                :target="{ field: 'price' }"
                label="主商品售价"
                kind="money"
                :readonly="!!product.variants.length"
                ><strong :class="{ 'quote-alert': !product.variants.length && product.source_facts.price_source === 'NONE' }">{{
                  priceRange(
                    product.variants.length
                      ? product.variants.map((variant) => variant.price)
                      : [product.price],
                    isSupplier(product.source)
                      ? String(product.source_facts.currency || '')
                      : product.source === 'Amazon_CA'
                        ? 'CAD'
                        : 'USD',
                  )
                }}</strong></InlineEdit
              >
            </div>
            <div class="detail-fact">
              <label
                >MSRP ·
                {{
                  isSupplier(product.source)
                    ? product.source_facts.currency || '—'
                    : product.source === 'Amazon_CA'
                      ? 'CAD'
                      : 'USD'
                }}</label
              ><InlineEdit
                :value="product.msrp"
                :target="{ field: 'msrp' }"
                label="MSRP"
                kind="money"
                ><strong>{{
                  money(
                    product.msrp,
                    isSupplier(product.source)
                      ? String(product.source_facts.currency || '')
                      : product.source === 'Amazon_CA'
                        ? 'CAD'
                        : 'USD',
                  )
                }}</strong></InlineEdit
              >
            </div>
            <div class="detail-fact">
              <label>本轮价格倍率</label
              ><strong class="text-value">× {{ product.multiplier || '—' }}</strong>
            </div>
            <div v-if="!product.variants.length" class="detail-fact">
              <label>库存</label
              ><InlineEdit
                :value="product.stock"
                :target="{ field: 'stock' }"
                label="主商品库存"
                kind="stock"
                ><strong :class="{ 'quote-alert': !isSupplier(product.source) && product.stock === '0' }">{{ product.stock ?? '—' }}</strong></InlineEdit
              >
            </div>
          </div>
          <SourceCapturePanel
            :source="product.source"
            v-if="!isSupplier(product.source)"
            :listing-id="product.id"
            :asin="product.asin"
            :variants="product.variants"
          />
        </div>
      </section>
    </div>
    <GigaSourceFacts
      v-if="['GigaB2B', 'GigaB2B_CA'].includes(product.source || '')"
      :facts="product.source_facts"
      :summary="product.giga_summary"
    />
    <SaleyeeSourceFacts v-if="product.source === 'Saleyee'" :product="product" @updated="load" />
    <SellerRiskPanel :product="product" />
    <div class="detail-tabs">
      <a
        v-for="section in sections"
        :key="section.id"
        :href="'#section-' + section.id"
        :data-section="section.id"
        :class="{ active: activeSection === section.id }"
        @click.prevent="goSection(section.id)"
        >{{ section.label }}</a
      >
    </div>
    <p v-if="locateMessage" class="review-location-message" role="status">{{ locateMessage }}</p>
    <div class="detail-content">
      <section class="section" id="section-copy">
        <div class="section-head">
          <div>
            <h2>主商品文案</h2>
            <p>
              {{
                product.evidence_kind === 'persisted_readback'
                  ? product.local_edit?.changed
                    ? '商品库本地编辑内容 · 未同步 ERP'
                    : '产品库重新打开后读取的原始内容'
                  : isSupplier(product.source)
                    ? '供应商文案'
                    : '历史编辑框快照'
              }}
              · 仅以安全文本呈现 HTML
            </p>
          </div>
        </div>
        <div class="section-body"><CopyContent :copy="product.copy" /></div>
      </section>
      <section class="section" id="section-variants">
        <div class="section-head">
          <div>
            <h2>子变体</h2>
            <p>按平台 SKU 独立对应。点击一行查看该子 SKU 的文案及来源证据。</p>
          </div>
          <StatusBadge>{{ product.variants.length }} 个 SKU</StatusBadge>
        </div>
        <VariantPanel
          :source="product.source"
          ref="variantPanel"
          :key="product.id"
          :variants="product.variants"
          @prelist="openVariantPlan"
        />
      </section>
      <section class="section" id="section-attributes">
        <div class="section-head">
          <div>
            <h2>填写属性</h2>
            <p>按来源分开展示。展开区块查看详情，搜索可定位到具体字段。</p>
          </div>
          <input
            class="attributes-search"
            id="attribute-search"
            v-model="attributeSearch"
            placeholder="搜索字段名或值"
            aria-label="搜索属性"
          />
        </div>
        <div class="section-body">
          <ProductAttributes :fields="product.fields" :query="attributeSearch" />
          <details v-if="product.management.length" class="details">
            <summary>管理多属性组合</summary>
            <pre class="json-block">{{ text(product.management) }}</pre>
          </details>
        </div>
      </section>
      <section class="section" id="section-checks">
        <div class="section-head">
          <div>
            <h2>核验与待复核</h2>
            <p>保存状态、独立回读与填写完整性分别记录。</p>
          </div>
          <button
            v-if="canEdit && !product.fill_complete"
            class="btn primary"
            :disabled="editBusy || !!editActive"
            @click="reviewConfirm = true"
          >
            标记为已核验完整
          </button>
          <button
            v-else-if="canEdit && reviewed"
            class="btn small"
            :disabled="editBusy || !!editActive"
            @click="saveReview(false)"
          >
            恢复待复核
          </button>
        </div>
        <div class="section-body">
          <div v-if="reviewConfirm" class="review-confirm-box">
            <strong>确认当前商品已检查完整</strong>
            <p>
              请核对主商品和子商品。确认只更新商品库人工核验状态，保留原始异常记录，不代表已同步或保存到
              ERP。后续修改或导入新内容需重新核验。
            </p>
            <label for="review-note">核验备注（选填）</label>
            <textarea
              id="review-note"
              v-model="reviewNote"
              maxlength="1000"
              rows="2"
              placeholder="例如：已逐项核对售价、库存和文案"
              :disabled="editBusy"
            />
            <div class="actions">
              <button
                class="btn primary"
                :disabled="editBusy || !!editActive"
                @click="saveReview(true)"
              >
                {{ editBusy ? '正在保存…' : '确认已核验完整' }}</button
              ><button class="btn" :disabled="editBusy" @click="reviewConfirm = false">取消</button>
            </div>
          </div>
          <p v-if="reviewError" class="error-box" role="alert">{{ reviewError }}</p>
          <p v-if="product.manual_review?.valid" class="notice">
            人工核验：{{ product.manual_review.actor }} ·
            {{ new Date(product.manual_review.at).toLocaleString('zh-CN')
            }}{{ product.manual_review.note ? ' · ' + product.manual_review.note : '' }}
          </p>
          <p v-else-if="product.manual_review" class="subtitle">
            来源内容已更新，原人工确认已失效，请重新核对。
          </p>
          <div class="summary-box">
            <div class="check-box">
              <label>保存状态</label
              ><StatusBadge :type="product.save_succeeded ? 'good' : 'warn'">{{
                product.save_succeeded ? '双保存已确认' : '未确认'
              }}</StatusBadge>
            </div>
            <div class="check-box">
              <label>独立回读</label
              ><StatusBadge :type="product.readback_verified ? 'good' : 'warn'">{{
                product.readback_verified
                  ? '检查通过'
                  : product.evidence_kind === 'persisted_readback'
                    ? '已重开 · 仍有异常'
                    : '缺少回读'
              }}</StatusBadge>
            </div>
            <div class="check-box">
              <label>填写完整性</label
              ><StatusBadge :type="product.fill_complete ? 'good' : 'warn'">{{
                product.fill_complete ? '已核验完整' : '仍需复核'
              }}</StatusBadge>
            </div>
          </div>
          <ReviewIssueList
            v-if="!reviewed"
            :issues="readableIssues"
            :disabled="editBusy || !!editActive"
            @locate="locateIssue"
          />
          <details v-else-if="readableIssues.length" class="details">
            <summary>查看人工确认前的异常记录（{{ readableIssues.length }} 项）</summary>
            <ReviewIssueList
              :issues="readableIssues"
              :disabled="editBusy || !!editActive"
              @locate="locateIssue"
            />
          </details>
          <p v-if="!product.issues.length && product.fill_complete && !reviewed" class="subtitle">
            {{
              product.fill_complete
                ? '历史核验未记录未完成项。'
                : '整体状态仍需复核，请展开原始检查结果。'
            }}
          </p>
          <details class="details">
            <summary>展开历史逐项检查</summary>
            <pre class="json-block">{{ text(product.checks) }}</pre>
          </details>
          <details v-if="product.resolved_issues?.length" class="details">
            <summary>已补齐的缺项（{{ product.resolved_issues.length }} 项）</summary>
            <p class="subtitle">当前商品库内容已补齐，原始检查记录保留如下；不代表已同步 ERP。</p>
            <pre class="json-block">{{ text(product.resolved_issues) }}</pre>
          </details>
        </div>
      </section>
      <section class="section" id="section-evidence">
        <div class="section-head">
          <div>
            <h2>来源证据</h2>
            <p>
              {{
                isSupplier(product.source)
                  ? sourceInfo(product.source).label + ' API 同步记录'
                  : '本地历史记录'
              }}
            </p>
          </div>
        </div>
        <div class="section-body">
          <div v-for="[label, value] in provenance" :key="text(label)" class="provenance-row">
            <span>{{ label }}</span
            ><span class="mono">{{ text(value) }}</span>
          </div>
          <details class="details">
            <summary>{{ product.source }} 来源资料</summary>
            <pre class="json-block">{{ text(product.source_facts) }}</pre>
          </details>
          <details class="details">
            <summary>本系统快照历史 · {{ product.history.length }} 条</summary>
            <div class="table-scroll">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>时间</th>
                    <th>类型</th>
                    <th>快照</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="snapshot in product.history" :key="snapshot.id">
                    <td>{{ snapshot.observed_at }}</td>
                    <td>{{ evidenceLabels[snapshot.evidence_kind] }}</td>
                    <td>
                      <a
                        class="detail-link"
                        :href="'/api/products/' + product.id + '/snapshots/' + snapshot.id"
                        target="_blank"
                        rel="noopener"
                        >查看原始快照 ↗</a
                      >
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </details>
        </div>
      </section>
    </div>
    <PrelistingComposer
      v-if="listingSkus?.length || wholeProductPlan"
      :selection="
        listingSkus?.length
          ? { listing_ids: [product.id], variant_skus: { [product.id]: listingSkus } }
          : { listing_ids: [product.id] }
      "
      :count="listingSkus?.length || 1"
      :source="product.source"
      @close="
        listingSkus = undefined;
        wholeProductPlan = false;
      "
      @created="variantPlanCreated"
    />
  </template>
</template>

<style scoped>
.detail-fact strong.quote-alert { color: #b42318; background: #fff1f0; }
.keepa-bar,
.keepa-bar label,
#product-keepa-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  min-width: 0;
}
.keepa-bar {
  padding: 12px 16px;
  margin-bottom: 18px;
  border: 1px solid #c8ddf9;
  border-radius: 8px;
  background: #eef6ff;
  color: #23466f;
  font-size: 13px;
}
.keepa-bar label { font-weight: 600; }
.keepa-bar select {
  max-width: min(100%, 360px);
  min-width: 0;
  height: 38px;
  padding: 0 10px;
  border: 1px solid #b2cae7;
  border-radius: 5px;
  background: white;
  color: inherit;
  font-weight: 400;
}
</style>

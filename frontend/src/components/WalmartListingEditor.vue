<script setup lang="ts">
// 编辑器以批次草稿为单位加载资料，以平台 SKU 追踪每一行的生成、校验和提交结果。
import ListingGenerationProgress from './ListingGenerationProgress.vue';
import { balance, quota, quotaOld, refreshQuota, severity } from '../composables/useKeepaQuota';
import ListingModelPicker from './ListingModelPicker.vue';
import PrelistingChangeNotice from './PrelistingChangeNotice.vue';
import CollectorPluginLinks from './CollectorPluginLinks.vue';
import { sourceInfo } from '../utils/productSources';
import { collectAndResume, localSourceSession } from '../utils/listingSourceSession';
import { computed, nextTick, onMounted, ref, watch, onBeforeUnmount, type ComputedRef } from 'vue';
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute } from 'vue-router';
import {
  publishingApi,
  type AmazonCost,
  type ListingDocument,
  type ListingSpec,
  type ProductType,
  type ShipNode,
  type ListingRow,
  type JsonSchema,
  type Issue,
  type Attempt,
  type GenerationJob,
  type AIChannel,
  type AIModelOption,
} from '../api/publishing';
import { ApiError, catalogApi as api } from '../api/client';
import { reviewApi } from '../api/review';
import { errorMessage, plain, money as formatMoney } from '../utils/display';
import { listingSourceImages } from '../utils/listingSourceImages';
import { listingAsins, listingIdentityLabel } from '../utils/listingIdentity';
import { listingProductGroups } from '../utils/listingProductGroups';
import { canEditDraft, canSubmitStatus, validatedSubmissionSkus, listingFilters, listingRowFlags, missingRequired, type ListingFilter } from '../utils/listingPreparation';
import { filterProductTypes } from '../utils/productTypes';
import { axisTargets, displayedAxes, restoreVariantAxes, toggleVariantSelection, reviewVariantValue, reviewedVariantAttributes } from '../utils/listingVariants';
import { collectMissingPrices, preferLocalSourceBrowser } from '../utils/sourceCollection';
import { applyBatchLag, applyListingDefaults, setFamilyProductType, setFamilyTaxCode } from '../utils/listingDefaults';
import { listingIssuePath } from '../utils/reviewIssues';
import ListingSchemaField from './ListingSchemaField.vue';
import ListingVariantGroup from './ListingVariantGroup.vue';
import ListingAttributeDialog from './ListingAttributeDialog.vue';
import { basic, copyKeys, groupFields, hiddenOrderable, compareOptional } from '../utils/listingOptionalComparison';
import ListingPriceRecovery from './ListingPriceRecovery.vue';
import CanadaTaxCodeField from './CanadaTaxCodeField.vue';
import ListingStatusNotices from './ListingStatusNotices.vue';
import ProductImage from './ProductImage.vue';
import ListingProductDetails from './ListingProductDetails.vue';
import ListingCardSource from './ListingCardSource.vue';
import { listingCardSource } from '../utils/listingCardSource';
import { amazonSellingPrice, listingVariantPrices, missingKeepaSkus, priceOnlyGroup, suggestedMsrp } from '../utils/listingVariantPrices';
import { assertTargetStockPreserved } from '../utils/listingStock';
import ProductStoreHistory from './ProductStoreHistory.vue';
import ListingVariantDialog, { type VariantEditorField } from './ListingVariantDialog.vue';
import ListingImageDiagnostics from './ListingImageDiagnostics.vue';
import WalmartResultReasons from './WalmartResultReasons.vue';
/** 按字段名与规格标题识别需套用固定原产国规则的字段。 */
function fixedOrigin(key: string, schema?: JsonSchema) {
  /** 统一字段键的大小写和标点以便识别规格别名。 */
  const normalize = (value: string) => value.toLowerCase().replace(/[^a-z0-9]/g, '');
  return [key, schema?.title || ''].some(
    // 识别规格中不同写法的原产地字段。
    (value) => normalize(value) === 'countryoforiginsubstantialtransformation',
  );
}
const detailRow = ref<ListingRow>();
import AppIcon from './AppIcon.vue';
import ListingPreparationSettings from './ListingPreparationSettings.vue';
import { preparationApi } from '../api/preparation';
const props = defineProps<{ bid: string; reviewTarget?: {sku: string; path: string; message: string} }>();
/** 将刊登行的金额格式化为界面可读值。 */
function money(value: string | number | null | undefined) {
  return formatMoney(value, doc.value?.currency || 'USD');
}
const emit = defineEmits<{ reviewed: [doc: ListingDocument]; dismiss: [changed: boolean] }>();
let openedRevision: number | undefined;
/** 取消本次未保存的输入，已单独保存的类目等操作要求列表重新核验。 */
function dismissReview() {
  if (!busy.value && !saving.value) emit('dismiss', openedRevision !== undefined && openedRevision !== doc.value?.revision);
}
defineExpose({ dismissReview });

/** 保存当前编辑，并以完整批次复核结果更新外层统计与同组变体问题。 */
async function saveReview() {
  await run(async () => {
    if (!doc.value || locked.value) return;
    await save();
    const checked = await publishingApi.validate(props.bid, doc.value.revision);
    install(checked);
    emit('reviewed', checked);
  });
}
const canadaSpecFile = ref<HTMLInputElement>();
/** 上传加拿大规格并重新加载该店铺的可选类型与字段。 */
async function importCanadaSpecs(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  await run(/* 导入加拿大规格前检查文件上限并保存未提交的编辑。 */ async () => {
    if (file.size > 15 * 1024 * 1024) throw new Error('规格文件不能超过 15 MB');
    if (dirty.value) await save();
    install(await publishingApi.importCanadaSpecs(props.bid, JSON.parse(await file.text())));
    specs.value = { ...doc.value?.specs };
    await loadMetadata();
    message.value = '加拿大官方规格已导入，可开始 AI 填充并检查结果。';
  });
  input.value = '';
}
const route = useRoute();
// 所有已登录成员都拥有完整草稿编辑权限。
const canEdit = computed(() => true);
const canSubmit = computed(() => true);
const doc = ref<ListingDocument | null>(null),
  busy = ref(false),
  saving = ref(false),
  error = ref(''),
  message = ref('');
const saved = ref(''),
  activeSku = ref(''),
  tab = ref('basic'),
  statusFilters = ref<ListingFilter[]>([]);
const filterActive = computed(() => !!statusFilters.value.length);
const showFamily = ref(false);
const taxonomy = ref<ProductType[]>([]),
  nodes = ref<ShipNode[]>([]),
  typeQuery = ref('');
const specs = ref<Record<string, ListingSpec>>({});
const reviewSelection = ref<string[]>([]);
const validationStage = ref('');
// 批量校验只报告失败项，不擅自切换当前正在编辑的 SKU。
const validationFailureSku = ref('');
const canShowValidationFailure = computed(() => !!validationFailureSku.value &&
  !busy.value && !dirty.value && validationFailureSku.value !== activeSku.value &&
  doc.value?.validation.rows?.[validationFailureSku.value]?.valid === false);
/** 仅在用户明确点击后定位未通过商品，避免把另一 SKU 的空库存误认为当前值被清空。 */
function showValidationFailure() {
  if (canShowValidationFailure.value) {
    tab.value = 'basic';
    statusFilters.value = [];
    activeSku.value = validationFailureSku.value;
  }
}
const selected = ref<string[]>([]),
  confirmDialog = ref<HTMLDialogElement>();
const optionalQuery = ref('');
const sharedOpen = ref(false);

const zoomDialog = ref<HTMLDialogElement>();
const zoomUrl = ref('');
const variantEditor = ref<{ sku: string; field: VariantEditorField }>();
const editorRow = computed(() => doc.value?.rows.find(row => row.platform_sku === variantEditor.value?.sku));
// 定位当前 SKU 的图片集合。
const photos = computed(() =>
  [
    current.value?.visible.mainImageUrl,
    ...((current.value?.visible.productSecondaryImageURL as string[]) || []),
  ].filter(/* 排除空值及非字符串图片地址。 */ (url): url is string => typeof url === 'string' && !!url),
);
const draggingPhotoIndex = ref<number | null>(null);
/** 把有序图片列表拆成当前行主图和附图。 */
function setPhotos(urls: string[], row = current.value) {
  if (!row) return;
  const [main, ...secondary] = new Set(urls);
  if (main) row.visible.mainImageUrl = main;
  else delete row.visible.mainImageUrl;
  row.visible.productSecondaryImageURL = secondary;
}
/** 在本行图库中把图片移动到目标位置并同步主附图。 */
function reorderPhoto(from: number, to: number) {
  if (from === to || from < 0 || to < 0 || from >= photos.value.length || to >= photos.value.length)
    return;
  const reordered = [...photos.value];
  const [photo] = reordered.splice(from, 1);
  reordered.splice(to, 0, photo);
  setPhotos(reordered);
}
/** 记录正在拖动的图片索引和拖放数据。 */
function startPhotoDrag(event: DragEvent, index: number) {
  if (locked.value) return;
  draggingPhotoIndex.value = index;
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', String(index));
  }
}
/** 在放置位置完成图片重排并清除拖动状态。 */
function finishPhotoDrag() {
  draggingPhotoIndex.value = null;
}
/** 打开选中图片的大图预览。 */
function enlarge(url: string) {
  zoomUrl.value = url;
  zoomDialog.value?.showModal();
}
// 对照当前正式规格找出草稿中已经不受支持的可见属性。
const unsupported = computed(() =>
  !currentSpec.value || !current.value
    ? []
    : Object.keys(current.value.visible).filter(/* 找出当前可见字段中正式规格已不支持的键。 */ (key) => !visibleProperties.value[key]),
);
const submitKey = ref(''),
  reconcileIds = ref<Record<string, string>>({});
const root = ref<HTMLElement>();
const draftConflict = ref('');
/** 暂停使用冲突草稿的后台请求，保留本页输入供员工核对。 */
function pauseOnConflict(cause: unknown) {
  if (!live || !(cause instanceof ApiError) || cause.status !== 409) return;
  draftConflict.value = cause.message;
  clearTimeout(saveTimer);
  clearTimeout(generationTimer);
  clearTimeout(resultTimer);
}
let saveTimer: ReturnType<typeof setTimeout> | undefined, saveFlight: Promise<void> | undefined;
let live = true;
const readLifetime = new AbortController();
let sourceCollection: AbortController | undefined;
/** 序列化编辑状态用于比较是否有待保存变更。 */
const costEdits = ref<Record<string, AmazonCost>>({});
const initialSelling = new Map<string, { price: unknown; msrp: unknown }>();
// Cache each reactive row separately so typing in one field only traverses that SKU.
const rowSnapshots = new WeakMap<ListingRow, ComputedRef<string>>();
function serializeRow(row: ListingRow) {
  let snapshot = rowSnapshots.get(row);
  if (!snapshot) {
    snapshot = computed(() => JSON.stringify(row));
    rowSnapshots.set(row, snapshot);
  }
  return snapshot.value;
}
const serialized = computed(() => {
  if (!doc.value) return '';
  const rows = doc.value.rows.map(serializeRow).join(',');
  return '{"version":' + JSON.stringify(doc.value.version) + ',"rows":[' + rows +
    '],"amazon_costs":' + JSON.stringify(costEdits.value) + '}';
});
// 判断草稿是否有未保存编辑。
const dirty = computed(() => !!doc.value && serialized.value !== saved.value);
// 用平台 SKU 选取当前草稿行。
const current = computed(() => doc.value?.rows.find(/* 按活动平台 SKU 取得编辑行。 */ (r) => r.platform_sku === activeSku.value));
// 建立来源商品及变体身份的 ASIN 对照。
const asins = computed(() => doc.value ? listingAsins(doc.value.rows, doc.value.basis) : {});
// 来源档案按 ID 建索引，切换分页或编辑价格时为每张卡片关联自己的子商品。
const parentItems = computed(() => new Map(doc.value?.basis.items.map(item => [item.listing_id, item])));
const sourceCards = computed(() => {
  const items = parentItems.value;
  return Object.fromEntries((doc.value?.rows || []).map(row => [row.platform_sku,
    listingCardSource(row, items.get(row.listing_id), doc.value?.currency || 'USD',
      costEdits.value[row.platform_sku]?.original_price ?? doc.value?.source_price_reviews?.[row.platform_sku]?.original_price,
      costEdits.value[row.platform_sku]?.shipping_fee ?? doc.value?.source_price_reviews?.[row.platform_sku]?.shipping_fee),
  ]));
});
/** 用当前行的平台 SKU 和可确认 ASIN 生成身份标签。 */
const identityLabel = (row: ListingRow) => listingIdentityLabel(row.platform_sku, asins.value);
const generation = ref<GenerationJob | null>(null);
const aiReady = ref(false);
const aiChannels = ref<AIModelOption[]>([]);
const aiChannel = ref<AIChannel>();
const collectionOnly = computed(() => generation.value?.report.source_mode === 'collect');
const resumingGeneration = computed(() => !collectionOnly.value && generation.value?.report.selected_skus?.length !== 0 &&
  ['failed', 'interrupted'].includes(generation.value?.state || ''));
const resumeSelection = computed(() => resumingGeneration.value && generation.value?.report.selected_skus);
const selectedAIChannel = computed(() => {
  const previous = generation.value?.report.ai_channel;
  return aiChannel.value || (resumingGeneration.value && (previous === 'gpt' || previous === 'gemini') ? previous : undefined);
});
const canStartAI = computed(() => aiChannels.value.length
  ? aiChannels.value.some(option => option.channel === selectedAIChannel.value && option.configured)
  : aiReady.value);
const codePoolOpen = ref(false);
const allocatingCodes = ref(false);
let importedCodes = 0;
/** 请求为本批缺少编码的可编辑行分配真实编码。 */
async function assignCodes(showMessage = true) {
  allocatingCodes.value = true;
  try {
    await save();
    if (!doc.value || generating.value) return;
    const result = await preparationApi.allocate(props.bid, doc.value.revision);
    if (!live) return;
    install(result.document);
    if (showMessage || result.assigned) {
      message.value = result.missing.length
        ? `已补齐 ${result.assigned} 个编码，仍有 ${result.missing.length} 个 SKU 缺码。当前服务器编码池可用于此品牌的编码不足，请导入编码表格。`
        : `已补齐 ${result.assigned} 个编码；已有编码保持原样，无需等待 AI。修改后请重新校验。`;
    }
  } finally {
    allocatingCodes.value = false;
  }
}
/** 关闭编码池配置并同步与本批相关的状态。 */
async function closeCodePool() {
  codePoolOpen.value = false;
  if (importedCodes > 0) {
    importedCodes = 0;
    await run(/* 在统一的忙碌和错误处理中领取标识码。 */ () => assignCodes());
  } else
    await run(/* 先持久化已有编辑再取得最新草稿。 */ async () => {
      await save();
      await load();
    });
}
const collectingSources = ref(false);
const collectionMessage = ref('');
// 判断生成任务是否正在等待来源采集。
const otherSourceSession = computed(() => generation.value?.report.source_busy && !collectingSources.value && !localSourceSession(generation.value.id));
const awaitingSources = computed(() => generation.value?.state === 'awaiting_sources');
// 判断任务是否处于执行状态。
const generating = computed(() => ['awaiting_sources', 'queued', 'running'].includes(generation.value?.state || ''));
const pickerChannel = computed({
  get() {
    const channel = generation.value?.report.ai_channel;
    return generating.value && !awaitingSources.value ? (channel === 'gpt' || channel === 'gemini' ? channel : undefined) : selectedAIChannel.value;
  },
  set(value: AIChannel | undefined) { aiChannel.value = value; },
});
const activeSourceJob = ref('');
const localSources = ref(new Set<string>());
// 统计正在生成、校验或修复的 SKU 数量。
const fillingCount = computed(() =>
  Object.values(generation.value?.report.rows || {}).filter(/* 只计入正在生成、校验或修复的运行项。 */ row =>
    row.state === 'running' && ['generating', 'validating', 'repairing'].includes(row.preparation_state || ''),
  ).length,
);
// 取本 SKU 的生成报告。
const generationRow = computed(() => generation.value?.report.rows[activeSku.value]);
// 检查生成结果是否已落后于当前草稿。
const generationStale = computed(
  () => !generating.value && generation.value && generation.value.revision !== doc.value?.revision,
);
// 核对校验结果对应的草稿版本。
const validationCurrent = computed(
  () =>
    !!doc.value?.validation.current &&
    !dirty.value &&
    doc.value.validation.revision === doc.value.revision,
);
// 识别复用模板生成的草稿。
const reusedTemplate = computed(() => doc.value?.basis.items.some(/* 检查批次是否复用了已有模板。 */ (item) => item.reuse_template));
const preparationLabels: Record<string, string> = {
  collecting: '补全来源',
  generating: '生成资料',
  validating: '实际店铺校验',
  awaiting_validation: '本项已处理 · 等待批次最终校验',
  repairing: '定向修复',
  ready: '可提交',
  needs_prerequisite: '前提待补足',
  needs_review: '异常待处理',
  needs_validation: '需重新校验',
  skipped: '已有提交 · 已跳过',
};
/** 将生成准备阶段转成员工可读的进度文字。 */
function preparationLabel(sku: string) {
  const entry = generation.value?.report.rows[sku];
  if (entry?.preparation_state === 'ready') {
    const status = doc.value?.results[sku]?.status;
    if (status && !canSubmitStatus(status)) return statusLabels[status] || '已有提交记录';
    if (!validSkus.value.includes(sku)) return '需重新校验';
  }
  return preparationLabels[entry?.preparation_state || ''] || '等待处理';
}
const issueCount = computed(() => counts.value.issues);
let resultTimer: ReturnType<typeof setTimeout> | undefined;
/** 定时查询平台处理尝试并更新结果页。 */
async function pollResults() {
  clearTimeout(resultTimer);
  if (!live || draftConflict.value) return;
  try {
    if (!dirty.value && !generating.value && !busy.value && !saving.value) {
      await load(true);
      if (doc.value?.attempts.some(/* 检查提交结果是否正等待修复。 */ (a) => a.polling?.state === 'repair_pending'))
        await pollGeneration();
    }
  } finally {
    if (
      live && !draftConflict.value &&
      doc.value?.attempts.some(
        // 判断是否仍有待执行、处理中或待修复的查询。
        (a) => a.polling && ['pending', 'running', 'repair_pending'].includes(a.polling.state),
      )
    )
      resultTimer = setTimeout(/* 到间隔后重新查询提交处理结果。 */ () => {
        void pollResults().catch(/* 把查询结果失败的原因交给编辑器显示。 */ (e) => {
          error.value = errorMessage(e);
        });
      }, 15000);
  }
}
let generationTimer: ReturnType<typeof setTimeout> | undefined;

let generationRequest = 0;
/** 仅最新一次读取能更新本页状态。暂时断网时保留上次进度并继续轮询。 */
async function pollGeneration(initial?: Awaited<ReturnType<typeof publishingApi.generation>>) {
  clearTimeout(generationTimer);
  if (!live || draftConflict.value) return;
  const sequence = ++generationRequest;
  try {
    const status = initial ?? await publishingApi.generation(props.bid, readLifetime.signal, activeSku.value);
    if (!live || sequence !== generationRequest) return;
    const wasRunning = generating.value;
    generation.value = status.job;
    aiChannels.value = status.channels || [];
    aiReady.value = status.ai.configured || aiChannels.value.some(option => option.configured);
    // 生成期间只轮询报告；逐 SKU 保存会持续递增版本，不应每次下载整份草稿。
    if (!initial && !dirty.value && status.job &&
        (!doc.value || (!generating.value &&
          (status.job.revision > doc.value.revision || wasRunning)))) await load(true);
    if (wasRunning && !generating.value && canEdit.value && !draftConflict.value && !dirty.value &&
        !status.job?.report.selected_skus && status.job?.report.source_mode !== 'collect') await loadMetadata();
  } catch (cause) {
    pauseOnConflict(cause);
    throw cause;
  } finally {
    if (live && !draftConflict.value && sequence === generationRequest)
      generationTimer = setTimeout(() => {
        pollGeneration().catch(e => { if (live) error.value = errorMessage(e); });
      }, generating.value ? 2500 : 12000);
  }
}
/** 采集与 AI 填充分开启动。即使接手旧版等待中的采集，也只交回回执。 */
async function collectSources(foreground = false) {
  if (otherSourceSession.value || (generating.value && !awaitingSources.value)) return;
  await run(async () => {
    if (!awaitingSources.value) {
      await save();
      if (!live || generating.value) return;
      generation.value = await publishingApi.generate(props.bid, undefined, 'collect');
    }
    const job = generation.value;
    if (job?.state === 'awaiting_sources') {
      if (activeSourceJob.value !== job.id) {
        activeSourceJob.value = job.id;
        localSources.value = new Set();
      }
      collectingSources.value = true;
      const controller = sourceCollection = new AbortController();
      void pollGeneration().catch(e => { if (live) error.value = errorMessage(e); });
      try {
        generation.value = await collectAndResume(props.bid, job, controller.signal,
          text => { collectionMessage.value = text; }, foreground, sku => localSources.value.add(sku), false, true);
      } catch (e) {
        if (!controller.signal.aborted) throw e;
        return;
      } finally {
        collectionMessage.value = '';
        collectingSources.value = false;
      }
    }
    await pollGeneration();
  });
}
async function fillAI(skus?: string[], resume = false) {
  if (!canStartAI.value || generating.value || (skus && !skus.length)) return;
  const targets = skus ? [...skus] :
    !resume && eligible.value.some(row => !canSubmitStatus(doc.value?.results[row.platform_sku]?.status))
      ? [...eligibleSkus.value] : undefined;
  const previous = generation.value;
  if (resume && (!previous || !resumingGeneration.value)) return;
  const action = resume && previous ? { resume_job_id: previous.id } :
    targets ? { restart: true as const } : undefined;
  await run(async () => {
    await save();
    if (!live || generating.value) return;
    generation.value = await publishingApi.generate(props.bid, selectedAIChannel.value, 'fill', targets, action);
    await pollGeneration();
  });
}
/** 取消当前来源采集等待并同步服务端任务状态。 */
async function cancelSourceCollection() {
  const job = generation.value;
  if (job?.state !== 'awaiting_sources') return;
  sourceCollection?.abort();
  try {
    generation.value = await publishingApi.cancelSources(props.bid, job.id, localSourceSession(job.id));
    collectionMessage.value = '';
    await pollGeneration();
  } catch (e) { error.value = errorMessage(e); }
}
/** Stop AI work while keeping the completed SKU progress available to resume. */
async function cancelGeneration() {
  const job = generation.value;
  if (!job || !generating.value) return;
  sourceCollection?.abort();
  try {
    generation.value = await publishingApi.cancelGeneration(props.bid, job.id);
    collectingSources.value = false;
    collectionMessage.value = '';
    await pollGeneration();
    message.value = '已停止生成；已完成的 SKU 和保存资料已保留，可继续未完成项';
  } catch (e) { error.value = errorMessage(e); }
}
/** 打开当前采集需要的配送地区设置流程。 */
async function setSourceLocation() {
  preferLocalSourceBrowser(true);
  await collectSources(true);
}
// 按当前商品类型取得正式规格。
const currentSpec = computed(() =>
  current.value ? specs.value[current.value.product_type] : undefined,
);
// 定位当前行的来源商品。
const source = computed(() => parentItems.value.get(current.value?.listing_id || ''));
// 定位本 SKU 所在的变体组。
const variantGroup = computed(() => doc.value?.variant_groups?.find(/* 按父商品定位本行所属变体组。 */ (g) => g.listing_id === current.value?.listing_id));
// 价格展示独立于分组是否生成及属性是否勾选；未生成分组时也展示当前商品的所有 SKU。
const displayedVariantGroup = computed(() => variantGroup.value || priceOnlyGroup(doc.value?.rows || [], current.value?.listing_id || ''));
const comparison = computed(() => {
  if (!doc.value || !current.value || props.reviewTarget) return [];
  const group = displayedVariantGroup.value;
  const members = new Set(group.members.filter(m => m.in_batch).map(m => m.platform_sku));
  const axes = variantGroup.value ? displayedAxes(group, doc.value.rows, activeSku.value) : [];
  return compareOptional(doc.value.rows.filter(row => members.has(row.platform_sku)), doc.value, specs.value,
    generationStale.value ? null : generation.value, axes);
});
const sharedAttributes = computed(() => {
  const query = optionalQuery.value.trim().toLowerCase();
  return comparison.value.flatMap(field => {
    const cell = field.cells.get(activeSku.value);
    if (!cell || field.different || (query &&
      ![field.label, field.key, field.schema.title, cell.text].some(s => s?.toLowerCase().includes(query)))) return [];
    return [{ field, cell }];
  }).sort((a, b) => +b.field.flagged - +a.field.flagged || +!!b.cell.text - +!!a.cell.text ||
    +b.field.recommended - +a.field.recommended);
});
watch(() => current.value?.listing_id, () => { optionalQuery.value = ''; sharedOpen.value = false; });
const attributeEditor = ref<{ sku: string; path: string; variant?: boolean }>();
const attributeRow = computed(() => doc.value?.rows.find(row => row.platform_sku === attributeEditor.value?.sku));
const attributeField = computed(() => {
  const row = attributeRow.value, editor = attributeEditor.value;
  if (!row || !editor) return;
  const { path, variant } = editor;
  const [section, key] = path.split('.');
  if ((section !== 'visible' && section !== 'orderable') || !key) return;
  const spec = specs.value[row.product_type]?.sections[section];
  const schema = spec?.properties?.[key];
  if (!schema) return;
  const optional = comparison.value.find(item => item.path === path && item.cells.has(row.platform_sku));
  const required = !!(variant || spec.required?.includes(key) || doc.value?.requirements?.[row.platform_sku]?.[section]?.includes(key));
  return { section, key, schema, path, optional, required, variant } as const;
});
const attributeReadOnly = computed(() => {
  const row = attributeRow.value, field = attributeField.value;
  return !row || !field || groupEditorProps.value.disabled || !!draftConflict.value ||
    !eligibleSkus.value.has(row.platform_sku) || field.key === 'brand' || fixedOrigin(field.key, field.schema);
});
function applyAttribute(value: unknown) {
  const row = attributeRow.value, field = attributeField.value;
  if (!row || !field || attributeReadOnly.value) return;
  if (field.variant) setVariantValue(row.platform_sku, field.key, value);
  else update(field.section, field.key, value, row);
  attributeEditor.value = undefined;
  void save().catch(cause => { error.value = errorMessage(cause); });
}
const variantPrices = computed(() => doc.value ? listingVariantPrices(doc.value, costEdits.value) : {});
// 问题侧栏与完整表单共用组级编辑和逐行版本保存逻辑。
// Compare errors against their saved field, so editing one SKU never hides a sibling's error.
const savedRows = computed(() => {
  const rows: ListingRow[] = saved.value ? JSON.parse(saved.value).rows : [];
  return new Map(rows.map(row => [row.platform_sku, row]));
});
const sheetIssues = computed(() => {
  const draft = doc.value;
  const bySku = new Map<string, Map<string, string>>();
  if (!draft) return bySku;
  const group = displayedVariantGroup.value;
  const family = new Set(group.skus);
  const axes = displayedAxes(group, draft.rows, activeSku.value);
  function value(row: ListingRow, section: string, key: string) {
    if (section === 'visible' && axes.includes(key) && Object.hasOwn(row.variant_values || {}, key))
      return row.variant_values?.[key];
    if (section === 'visible' || section === 'orderable' || section === 'extra') return row[section][key];
    return row[section as keyof ListingRow];
  }
  for (const row of draft.rows) {
    const sku = row.platform_sku;
    if (!family.has(sku)) continue;
    const report = draft.validation.revision === draft.revision ? draft.validation.rows?.[sku] : undefined;
    const generated = !generationStale.value && !report?.valid ? generation.value?.report.rows[sku] : undefined;
    const problems = [...(generated?.issues || []), ...(report?.errors || [])];
    for (const issue of problems.filter(item => item.code !== 'variant_group')
      .flatMap(item => item.details?.length ? item.details : [item])) {
      if (!issue.path) continue;
      const [section, key] = listingIssuePath(issue.path, draft.marketplace).split(/[.\[]/);
      if (dirty.value) {
        const savedRow = savedRows.value.get(sku);
        if (!savedRow || savedRow.product_type !== row.product_type ||
            JSON.stringify(value(savedRow, section, key)) !== JSON.stringify(value(row, section, key))) continue;
      }
      const fields = bySku.get(sku) ?? new Map<string, string>();
      fields.set([section, key].filter(Boolean).join('.').toLowerCase(), issue.message);
      bySku.set(sku, fields);
    }
  }
  return bySku;
});
const sharedErrorCount = computed(() => sharedAttributes.value.filter(({ field }) =>
  sheetIssues.value.get(activeSku.value)?.has(field.path.toLowerCase())).length);
const groupEditorProps = computed(() => ({
  canRestoreAxes: !props.reviewTarget,
  fieldErrors: sheetIssues.value,
  rows: doc.value!.rows, activeSku: activeSku.value, specs: specs.value, asins: asins.value,
  labels: doc.value!.labels, disabled: busy.value || generating.value || allocatingCodes.value || !!draftConflict.value || !canEdit.value,
  axesLoading: !!current.value?.product_type && (loadingSpec.value === current.value.product_type ||
    (optionsLoading.value && variantGroup.value?.spec_ready === false)),
  requiredGaps: requiredGaps.value,
  editableSkus: eligible.value.map(row => row.platform_sku),
  prices: variantPrices.value,
  fallbackStock: Object.fromEntries((source.value?.variants || []).map(v => [v.platform_sku, v.stock])),
}));
function changeCost(sku: string, key: keyof AmazonCost, value: string) {
  const row = doc.value?.rows.find(r => r.platform_sku === sku);
  const price = variantPrices.value[sku];
  if (!row || !doc.value || !eligibleSkus.value.has(sku) || !price?.amazon) return;
  if (!initialSelling.has(sku)) initialSelling.set(sku, { price: row.orderable.price, msrp: row.orderable.msrp });
  // Keepa 已含运费。普通报价缺运费时按运营输入的含运费总价计算，可再单填运费。
  const fee = price.shippingIncluded ? '0' : price.shipping || (costEdits.value[sku] ? '' : '0');
  const cost = { original_price: price.amount, shipping_fee: fee, [key]: value.trim() };
  costEdits.value[sku] = cost;
  const calculated = amazonSellingPrice(cost, doc.value.basis.multiplier);
  if (calculated != null) {
    row.orderable.price = calculated;
    row.orderable.msrp = suggestedMsrp(calculated);
  } else restoreSelling(row);
}
function restoreSelling(row: ListingRow) {
  const original = initialSelling.get(row.platform_sku);
  if (!original) return;
  for (const key of ['price', 'msrp'] as const) {
    if (original[key] == null) delete row.orderable[key];
    else row.orderable[key] = original[key];
  }
}
function resetCost(sku: string) {
  const row = doc.value?.rows.find(r => r.platform_sku === sku);
  if (row && initialSelling.has(sku)) restoreSelling(row);
  delete costEdits.value[sku];
  initialSelling.delete(sku);
}
function changeSelling(sku: string, input: HTMLInputElement) {
  const value = input.value;
  const row = doc.value?.rows.find(r => r.platform_sku === sku);
  if (!row || !eligibleSkus.value.has(sku)) return;
  if (!/^\d+(?:\.\d{1,2})?$/.test(value) || Number(value) <= 0 || Number(value) > 10000000) {
    input.value = String(row.orderable.price ?? '');
    error.value = '上架价须为正数，最多两位小数';
    return;
  }
  if (Number(value) === Number(row.orderable.price)) return;
  // 手动指定上架价时，以最后一次编辑为准，不让待保存的倍率计算覆盖它。
  if (costEdits.value[sku]) resetCost(sku);
  row.orderable.price = Number(value);
}
function changeVariantStock(sku: string, input: HTMLInputElement) {
  const row = doc.value?.rows.find(r => r.platform_sku === sku);
  if (!row || groupEditorProps.value.disabled || !eligibleSkus.value.has(sku)) return;
  if (!input.validity.valid || (input.value && !Number.isInteger(input.valueAsNumber))) {
    input.value = String(row.target_stock ?? groupEditorProps.value.fallbackStock[sku] ?? '');
    error.value = '目标库存须为 0 至 999999999 的整数';
    return;
  }
  row.target_stock = input.value === '' ? null : input.valueAsNumber;
}
async function inspectVariant(sku: string, path: string) {
  if (busy.value || props.reviewTarget) return;
  const row = doc.value?.rows.find(item => item.platform_sku === sku);
  const [section, key] = path.split('.');
  if (row && (section === 'visible' || section === 'orderable') && key &&
      specs.value[row.product_type]?.sections[section]?.properties?.[key]) {
    attributeEditor.value = { sku, path };
    return;
  }
  await locateSku(sku);
  if (current.value?.platform_sku === sku) await jump({ path, message: '' });
}
const editorReadOnly = computed(() => groupEditorProps.value.disabled || !!draftConflict.value ||
  !eligibleSkus.value.has(variantEditor.value?.sku || ''));
function openVariantEditor(sku: string, field: VariantEditorField) {
  if (busy.value || (props.reviewTarget && sku !== activeSku.value)) return;
  variantEditor.value = { sku, field };
}
function applyVariantEdit(value: string | string[]) {
  const row = editorRow.value;
  const field = variantEditor.value?.field;
  if (!row || !field || editorReadOnly.value) return;
  if (field === 'images') {
    if (!Array.isArray(value)) return;
    setPhotos(value, row);
  } else if (value === '') delete row.visible[field];
  else row.visible[field] = value;
  variantEditor.value = undefined;
  if (!props.reviewTarget) void save().catch(e => { error.value = errorMessage(e); });
}
const groupEvents = { edit: openVariantEditor, refresh: refreshVariantFields, select: locateSku, cost: changeCost, resetCost, selling: changeSelling,
  zoom: enlarge, inspect: inspectVariant, stock: changeVariantStock, groupStock: fillGroupStock,
  axes: setVariantAxes, restoreAxes: restoreAutomaticAxes, primary: setPrimaryVariant, value: setVariantValue };

async function restoreAutomaticAxes() {
  const group = variantGroup.value;
  if (!doc.value || !group || groupEditorProps.value.disabled || draftConflict.value || props.reviewTarget) return;
  await run(async () => {
    if (saveFlight) await saveFlight;
    if (!live || !doc.value || draftConflict.value) return;
    const current = doc.value.variant_groups?.find(g => g.listing_id === group.listing_id);
    if (current && restoreVariantAxes(current, doc.value.rows, groupEditorProps.value.editableSkus)) await save();
  });
}
/** 更新变体组的实际维度集合，按组维护相关行。 */
function setVariantAxes(axes: string[]) {
  if (!doc.value || !variantGroup.value || groupEditorProps.value.disabled || draftConflict.value) return;
  const targets = new Set(axisTargets(variantGroup.value, groupEditorProps.value.editableSkus));
  for (const row of doc.value.rows) {
    if (!targets.has(row.platform_sku)) continue;
    row.variant_manual = true;
    row.variant_reviewed_fields = [...new Set([...(row.variant_reviewed_fields || []), 'variantAttributeNames'])];
    row.visible.variantAttributeNames = [...axes];
  }
}
/** 把指定成员设为组内主变体并同步可编辑成员。 */
function setPrimaryVariant(sku: string) {
  if (!doc.value || !variantGroup.value || groupEditorProps.value.disabled || locked.value || variantGroup.value.locked) return;
  for (const row of doc.value.rows.filter(/* 只更新当前家族受该操作影响的草稿行。 */ (r) => variantGroup.value!.skus.includes(r.platform_sku))) {
    row.variant_manual = true;
    row.visible.isPrimaryVariant = row.platform_sku === sku ? 'Yes' : 'No';
  }
}
/** 以平台 SKU 定位行并保存人工复核的维度值。 */
function setVariantValue(sku: string, key: string, value: unknown) {
  if (!doc.value || !variantGroup.value || busy.value || generating.value || !canEdit.value) return;
  reviewVariantValue(doc.value.rows, variantGroup.value.skus, eligible.value.map(/* 提取更新所需的平台 SKU。 */ (r) => r.platform_sku), sku, key, value);
}
/** 重新读取当前类目与变体上下文，更新编辑表格。 */
async function refreshVariantFields() {
  await run(/* 先保存再刷新正式规格，重载当前草稿。 */ async () => {
    await save();
    await loadMetadata();
    await getSpec();
    await load();
    message.value = '类目属性已刷新，可以在规格表中逐项复验修改';
  });
}
const batchLagDays = ref<number | string>(1);
const lagNotice = ref('');
async function fillBatchLag() {
  if (!doc.value || busy.value || saving.value || generating.value || allocatingCodes.value || !canEdit.value || props.reviewTarget) return;
  lagNotice.value = '';
  await run(async () => {
    const days = batchLagDays.value === '' ? NaN : Number(batchLagDays.value);
    const { changed, locked, unsupported } = applyBatchLag(doc.value!, specs.value, days);
    await save();
    lagNotice.value = '备货 ' + days + ' 天：已修改 ' + changed + ' 个 SKU，跳过已锁定 ' + locked + ' 个' +
      (unsupported ? '，规格未加载或不支持 ' + unsupported + ' 个' : '') + '。';
  });
}
const batchStockQuantity = ref<number | string>(10);
const selectedStockRows = computed(() => eligible.value.filter(row => reviewSkuSet.value.has(row.platform_sku)));
const missingSelectedStock = computed(() => selectedStockRows.value.filter(row => row.target_stock == null));
const stockEditDisabled = computed(() => busy.value || saving.value || generating.value || allocatingCodes.value ||
  !!draftConflict.value || !canEdit.value || !selectedStockRows.value.length);
/** 只修改已勾选的可编辑草稿。补空值时，手填的 0 也要保留。 */
async function fillSelectedStock(scope: 'all' | 'missing') {
  if (stockEditDisabled.value) return;
  const rows = scope === 'missing' ? missingSelectedStock.value : selectedStockRows.value;
  await applyStockQuantity(rows, batchStockQuantity.value);
}
async function fillGroupStock(quantity: number) {
  if (!doc.value || groupEditorProps.value.disabled || draftConflict.value) return;
  const group = displayedVariantGroup.value;
  const skus = new Set(group.members.filter(m => m.in_batch).map(m => m.platform_sku));
  const rows = eligible.value.filter(row => row.listing_id === group.listing_id && skus.has(row.platform_sku));
  await applyStockQuantity(rows, quantity);
}
async function applyStockQuantity(rows: ListingRow[], value: number | string) {
  if (!rows.length) return;
  const quantity = Number(value);
  if (value === '' || !Number.isInteger(quantity) || quantity < 0 || quantity > 999999999) {
    error.value = '请输入 0 到 999999999 之间的整数库存';
    return;
  }
  await run(async () => {
    if (props.reviewTarget) {
      for (const row of rows) row.target_stock = quantity;
      return;
    }
    const skus = rows.map(row => row.platform_sku);
    // A pending autosave may replace every row. Resolve the targets by SKU after it finishes.
    if (saveFlight || dirty.value) await save();
    const draft = doc.value;
    if (!live || !draft || draftConflict.value) return;
    const selected = new Set(skus);
    saving.value = true;
    saveFlight = (async () => {
      try {
        const result = await publishingApi.saveDraftStock(props.bid, draft.revision, skus, quantity);
        if (!live || draft !== doc.value) return;
        const baseline = JSON.parse(saved.value) as Pick<ListingDocument, 'rows'>;
        for (const row of baseline.rows) if (selected.has(row.platform_sku)) row.target_stock = quantity;
        for (const row of draft.rows) if (selected.has(row.platform_sku)) row.target_stock = quantity;
        draft.revision = result.revision;
        draft.updated_at = result.updated_at;
        if (result.changed.length) {
          const hints = draft.validation.rows || {};
          for (const sku of result.changed) {
            const hint = hints[sku];
            if (hint) hints[sku] = { valid: false, diagnostic_only: true,
              errors: hint.errors.filter(issue => issue.path !== 'target_stock') };
          }
          draft.validation = { current: false, advisory: true, revision: result.revision,
            rows: hints, image_rechecks: draft.validation.image_rechecks };
        }
        saved.value = JSON.stringify(baseline);
      } catch (cause) {
        pauseOnConflict(cause);
        throw cause;
      } finally {
        saving.value = false;
        saveFlight = undefined;
      }
    })();
    await saveFlight;
    message.value = `已保存 ${rows.length} 个 SKU 的草稿库存，每个 ${quantity} 件。请再点击“校验选中”。`;
  });
}
// 匹配当前行的来源子商品。
const sourceVariant = computed(() =>
  source.value?.variants.find(/* 按平台 SKU 匹配当前子商品。 */ (v) => v.platform_sku === activeSku.value),
);
// Source evidence is only needed when this disclosure is open.
const evidencePanel = ref<HTMLDetailsElement>();
const evidenceOpen = ref(false);
const sourceDetail = ref<Awaited<ReturnType<typeof publishingApi.sourceDetail>>>();
const detailError = ref('');
watch([evidencePanel, evidenceOpen, activeSku, () => doc.value?.revision, () => doc.value?.source_details_deferred],
  async ([panel, open, sku, revision, deferred], _, onCleanup) => {
    sourceDetail.value = undefined;
    detailError.value = '';
    if (!panel?.open || !open || !sku || !revision || !deferred) return;
    const request = new AbortController();
    onCleanup(() => request.abort());
    try {
      const detail = await publishingApi.sourceDetail(props.bid, revision, sku, request.signal);
      if (!request.signal.aborted) sourceDetail.value = detail;
    } catch (cause) {
      if (!request.signal.aborted) detailError.value = errorMessage(cause);
    }
  });
const latestSourceImages = ref<string[]>([]);
const sourceImagesLoading = ref(false);
const syncingImages = ref(false);
let sourceImageSequence = 0;
watch(
  // 来源图片按父商品、来源 SKU 及 ASIN 跟踪。
  [() => current.value?.listing_id, () => current.value?.source_sku, () => sourceVariant.value?.asin],
  // 切换来源时清除旧图，阻止较慢旧请求覆盖新图。
  async (_next, _previous, onCleanup) => {
    const seq = ++sourceImageSequence;
    latestSourceImages.value = [];
    const row = current.value;
    if (!row || (props.reviewTarget && !/image/i.test(props.reviewTarget.path))) {
      sourceImagesLoading.value = false;
      return;
    }
    const request = new AbortController();
    onCleanup(() => request.abort());
    sourceImagesLoading.value = true;
    try {
      const product = await api.product(row.listing_id, request.signal);
      if (!live || seq !== sourceImageSequence) return;
      latestSourceImages.value = listingSourceImages(
        product,
        row.source_sku,
        sourceVariant.value?.asin || '',
      );
    } catch {
      // Keep the historical selection visible, but never pass stale images off as current.
    } finally {
      if (seq === sourceImageSequence) sourceImagesLoading.value = false;
    }
  },
  { immediate: true },
);
/** 从当前商品档案同步该 SKU 可用的图片。 */
async function syncCurrentImages() {
  if (locked.value || !current.value || syncingImages.value) return;
  const row = current.value;
  const before = JSON.stringify(photos.value);
  syncingImages.value = true;
  try {
    const product = await api.product(row.listing_id);
    if (row !== current.value || locked.value) return;
    if (JSON.stringify(photos.value) !== before)
      throw new Error('读取期间图片选择已改变，请重新点击同步');
    const images = listingSourceImages(product, row.source_sku, sourceVariant.value?.asin || '');
    if (!images.length) throw new Error('当前 SKU／ASIN 没有可用图片，请先在对应商品档案补充图片');
    latestSourceImages.value = images;
    setPhotos(images.slice(0, 8));
    await save();
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    syncingImages.value = false;
  }
}
// 取得当前 SKU 的最近处理结果。
const result = computed(() => doc.value?.results[activeSku.value]);
// 综合处理中状态和写操作决定编辑锁定。
const locked = computed(
  () =>
    generating.value ||
    allocatingCodes.value ||
    !canEdit.value ||
    !canEditDraft(result.value?.status),
);
// 取得当前 SKU 的本地校验错误。
const validationIssues = computed(() => (doc.value?.validation.rows?.[activeSku.value]?.errors || []).map(/* 在本轮结果有效时补充税码错误的详细原因。 */ issue => {
  if (generationStale.value || !issue.path.toLowerCase().includes('producttaxcode')) return issue;
  const reasons = generationRow.value?.issues?.filter(/* 排除其他字段及已重复展示的税码提示。 */ detail =>
    detail.path.toLowerCase().includes('producttaxcode') && detail.message !== issue.message &&
    !detail.message.includes('缺少必填项')).map(/* 只展示各诊断的可读原因。 */ detail => detail.message) || [];
  return reasons.length ? { ...issue, message: [issue.message, ...new Set(reasons)].join('；') } : issue;
}));
// 合并同字段的校验和生成提示，税码的详细原因已并入校验提示。
const issues = computed(() => {
  const merged: Issue[] = [...validationIssues.value];
  if (generationStale.value) return merged;
  const path = (issue: Issue) => listingIssuePath(issue.path, doc.value?.marketplace).toLowerCase();
  for (const issue of generationRow.value?.issues || []) {
    if (!merged.some(item => path(item) === path(issue) &&
      (item.message === issue.message || (path(issue).includes('producttaxcode') && item.message.split('；').includes(issue.message)))))
      merged.push(issue);
  }
  return merged;
});
// 取得当前 SKU 的价格复核记录。
const priceReview = computed(() => {
  const verified = doc.value?.source_price_reviews?.[activeSku.value];
  return !costEdits.value[activeSku.value] && verified && Number(current.value?.orderable.price) === Number(verified.price)
    ? verified : undefined;
});
const priceRecovery = ref<InstanceType<typeof ListingPriceRecovery>>();
// 检查当前行是否已有可用售价。
const hasSellingPrice = computed(() => Number.isFinite(Number(current.value?.orderable.price)) && Number(current.value?.orderable.price) > 0);
// 判断亚马逊来源行是否需要补价。
const needsSourcePrice = computed(() => ['Amazon', 'Amazon_CA'].includes(source.value?.source || '') &&
  sourceVariant.value?.error === '缺少来源采集原价，请采集卖家与报价后重新计算' && !priceReview.value);
/** 切换到缺价 SKU 的人工核价控件并聚焦。 */
async function openPriceRecovery() {
  tab.value = 'basic';
  await nextTick();
  priceRecovery.value?.focus();
}

/** 判断当前提示是否对应可由运营确认的来源价问题。 */
function canVerifySourceIssue(issue: Issue) {
  const missing = '缺少来源采集原价，请采集卖家与报价后重新计算';
  return issue.code === 'source_price_review' || (['Amazon', 'Amazon_CA'].includes(source.value?.source || '') &&
    sourceVariant.value?.error === missing && [
      `${sourceVariant.value.sku}：${missing}`, '缺少已核验的来源售价，不能提交',
    ].includes(issue.message));
}
/** 提交当前 SKU 的人工来源价及草稿版本，刷新复核结果。 */
async function verifySourcePrice(originalPrice?: string) {
  if (locked.value || !current.value) return;
  if (!originalPrice && !hasSellingPrice.value) {
    await openPriceRecovery();
    return;
  }
  const sku = current.value.platform_sku;
  await run(/* 先保存再按当前修订确认当前 SKU 的来源价格。 */ async () => {
    await save();
    if (!doc.value) return;
    install(await publishingApi.verifySourcePrice(props.bid, doc.value.revision, sku, originalPrice));
    install(await publishingApi.validate(props.bid, doc.value.revision, [sku]));
    message.value = '当前售价已人工验证，已解除来源原价缺失限制；其他要求仍按校验结果显示';
  });
}
// 取得当前类目的可见属性定义。
const visibleProperties = computed(() => currentSpec.value?.sections.visible?.properties || {});
// 合并当前可见属性的必填要求。
const required = computed(() => [
  ...new Set([
    ...(currentSpec.value?.sections.visible?.required || []),
    ...(doc.value?.requirements?.[activeSku.value]?.visible || []),
  ]),
]);
// 合并可订购部分的必填要求。
const requiredOrderable = computed(() => [
  ...new Set([
    ...(currentSpec.value?.sections.orderable.required || []),
    ...(doc.value?.requirements?.[activeSku.value]?.orderable || []),
  ]),
]);
// 从规格中取必填可见字段。
const mandatoryKeys = computed(() =>
  Object.keys(visibleProperties.value).filter(
    // 保留未进入专用编辑区的必填可见字段。
    (k) => required.value.includes(k) && !basic.includes(k) && !copyKeys.includes(k) && !groupFields.includes(k),
  ),
);
// 筛出须展示的可订购字段。
const orderableKeys = computed(() =>
  Object.keys(currentSpec.value?.sections.orderable.properties || {}).filter(
    // 选填建议价与其他选填属性一起展示。
    (k) =>
      k !== 'price' && !hiddenOrderable.includes(k) &&
      (requiredOrderable.value.includes(k) || (props.reviewTarget && k === 'msrp')),
  ),
);
// 按输入关键词筛选官方商品类型。
const typeOptions = computed(() => filterProductTypes(taxonomy.value, typeQuery.value));
const visibleTypeOptions = computed(() => typeOptions.value.slice(0, 50));
// 按各行处理及校验状态筛出可复核商品。
const eligible = computed(
  () =>
    doc.value?.rows.filter(r => canEditDraft(doc.value?.results[r.platform_sku]?.status)) || [],
);
const eligibleSkus = computed(() => new Set(eligible.value.map(row => row.platform_sku)));
// 从勾选中保留仍有资格复核的 SKU。
const reviewSkus = computed(() => reviewSelection.value.filter(/* 从勾选中剔除当前不再可审核的 SKU。 */ sku => eligibleSkus.value.has(sku) && matchingSkus.value.has(sku)));
const reviewSkuSet = computed(() => new Set(reviewSkus.value));
// 取当前可见且可复核的 SKU。
const visibleReviewSkus = computed(() => rowsToShow.value.filter(/* 仅保留当前可见且可审核的草稿行。 */ r => eligibleSkus.value.has(r.platform_sku)).map(/* 提取当前页可审核的平台 SKU。 */ r => r.platform_sku));
/** 更新本次准备校验的 SKU 选择。 */
function selectReview(skus: string[], event: Event) {
  const allowed = skus.filter(/* 只联动具备审核资格的成员。 */ sku => eligibleSkus.value.has(sku) && matchingSkus.value.has(sku));
  const checked = (event.target as HTMLInputElement).checked;
  if (!checked) selected.value = selected.value.filter(sku => !allowed.includes(sku));
  reviewSelection.value = checked
    ? [...new Set([...reviewSkus.value, ...allowed])]
    : reviewSkus.value.filter(/* 取消勾选时仅移除本次操作涉及的行。 */ sku => !allowed.includes(sku));
}
// 首发、补发和重试都只提交手动选中的合格行。
const validSkus = computed(() => doc.value && validationCurrent.value ? validatedSubmissionSkus(doc.value) : []);
function toggleSubmission(sku: string, event: Event) {
  selected.value = toggleVariantSelection(selected.value, sku, (event.target as HTMLInputElement).checked, validSkus.value);
}

const groupReviewSkus = computed(() => displayedVariantGroup.value.members
  .filter(m => m.in_batch && eligibleSkus.value.has(m.platform_sku) && matchingSkus.value.has(m.platform_sku))
  .map(m => m.platform_sku));
const groupSelected = computed(() => groupReviewSkus.value.filter(sku => reviewSkuSet.value.has(sku)));
const removalDialog = ref<HTMLDialogElement>();
const removal = ref<{ revision: number; skus: string[] }>();
const removalBusy = computed(() => !canEdit.value || busy.value || saving.value || generating.value ||
  allocatingCodes.value || !!keepaProgress.value?.running || !!draftConflict.value);
const removalProblem = computed(() => {
  const plan = removal.value, draft = doc.value;
  if (!plan || !draft || draft.revision !== plan.revision) return '草稿已变化，请返回重新核对。';
  if (plan.skus.length >= draft.rows.length) return '本批至少保留一个 SKU。请取消勾选部分商品，或在预上架队列删除整批。';
  if (plan.skus.some(s => !canSubmitStatus(draft.results[s]?.status)))
    return '选中了正在处理、结果未知或已上架的 SKU，请取消对应勾选。';
  return '';
});
async function previewRemoval(skus: string[]) {
  if (!doc.value || removalBusy.value || !skus.length) return;
  removal.value = { revision: doc.value.revision, skus: [...skus] };
  await nextTick();
  removalDialog.value?.showModal();
}
async function removeSkus() {
  if (!removal.value || removalBusy.value || removalProblem.value) return;
  const { skus } = removal.value;
  const removing = new Set(skus);
  const activeListing = current.value?.listing_id;
  removalDialog.value?.close();
  await run(async () => {
    await save();
    if (!doc.value) return;
    const removedActive = removing.has(activeSku.value);
    const fresh = await publishingApi.removeSkus(props.bid, doc.value.revision, skus);
    install(fresh);
    const sibling = fresh.rows.find(r => r.listing_id === activeListing);
    if (removedActive && sibling) activeSku.value = sibling.platform_sku;
    reviewSelection.value = reviewSelection.value.filter(s => !removing.has(s));
    selected.value = [];
    validationFailureSku.value = '';
    message.value = `已从本批删除 ${skus.length} 个 SKU，剩余 ${fresh.rows.length} 个。请重新校验要提交的商品。`;
    if (generation.value) await pollGeneration();
  });
}
// 勾选范围仅保留当前可提交项。
const selectedValid = computed(() => selected.value.filter(/* 取已勾选与当前可提交集合的交集。 */ (s) => validSkus.value.includes(s)));
const sourceStock = computed(() => new Map(doc.value?.basis.items.flatMap(item =>
  item.variants.map(v => [v.platform_sku, v.stock] as const))));
// Cache each SKU independently: typing in one row must not reparse all descriptions in a large batch.
const gapChecks = computed(() => {
  const draft = doc.value;
  const gaps = new Map<string, ComputedRef<ReturnType<typeof missingRequired>>>();
  if (!draft) return gaps;
  const rows = new Map(draft.rows.map(row => [row.platform_sku, row]));
  const axes = new Map<string, string[]>();
  for (const group of draft.variant_groups || []) {
    const members = group.skus.flatMap(sku => rows.get(sku) || []);
    axes.set(group.listing_id, displayedAxes(group, members, group.primary_sku));
  }
  for (const row of draft.rows) {
    const sku = row.platform_sku;
    if (!eligibleSkus.value.has(sku)) continue;
    const fields = computed(() => missingRequired(draft, row, specs.value[row.product_type],
      sourceStock.value.get(sku), axes.get(row.listing_id)));
    gaps.set(sku, fields);
  }
  return gaps;
});
const requiredGaps = computed(() => new Map([...gapChecks.value].map(([sku, fields]) => [sku, fields.value])));
const currentGaps = computed(() => requiredGaps.value.get(activeSku.value) || []);
async function showMissing(sku: string, path?: string) {
  if (busy.value) return;
  await locateSku(sku);
  const target = path || requiredGaps.value.get(sku)?.[0]?.path;
  if (target && activeSku.value === sku) await jump({ path: target, message: '' });
}
// Keep the last saved classification while typing; a cell must not disappear mid-edit.
type RowFlags = ReturnType<typeof listingRowFlags>;
const flags = computed<Map<string, RowFlags>>(previous => {
  const draft = doc.value;
  if (!draft) return new Map();
  if (dirty.value && previous?.size) return previous;
  return new Map(draft.rows.map(row => [row.platform_sku, listingRowFlags(draft, generation.value, row,
    sourceStock.value.get(row.platform_sku), !!requiredGaps.value.get(row.platform_sku)?.length)]));
});
const counts = computed(() => {
  const keys = Object.keys(listingFilters) as ListingFilter[];
  const totals = Object.fromEntries(keys.map(key => [key, 0])) as Record<ListingFilter, number>;
  for (const state of flags.value.values())
    for (const key of keys) if (state[key]) totals[key]++;
  return totals;
});
const rowsToShow = computed(() => (doc.value?.rows || []).filter(row =>
  !filterActive.value || statusFilters.value.some(key => flags.value.get(row.platform_sku)?.[key])));
// 把可见行归回各自来源父商品。
const productGroups = computed(() => listingProductGroups(doc.value?.rows || [], rowsToShow.value));
// 每页仅挂载当前的卡片和结果行；筛选、整组勾选仍使用完整集合。
const pageSize = 50;
const skuPage = ref(1);
const resultPage = ref(1);
const skuPages = computed(() => Math.max(1, Math.ceil(productGroups.value.length / pageSize)));
const resultPages = computed(() => Math.max(1, Math.ceil(rowsToShow.value.length / pageSize)));
// 封面与主体标识不随状态筛选或当前编辑的 SKU 变化。
const covers = computed(() => {
  const primary = new Set(doc.value?.variant_groups?.map(group => group.primary_sku));
  const result = new Map<string, ListingRow>();
  for (const row of doc.value?.rows || []) {
    const previous = result.get(row.listing_id);
    if (!previous || row.visible.isPrimaryVariant === 'Yes' ||
        (previous.visible.isPrimaryVariant !== 'Yes' && primary.has(row.platform_sku))) {
      result.set(row.listing_id, row);
    }
  }
  return result;
});
const matchingSkus = computed(() => new Set(rowsToShow.value.map(row => row.platform_sku)));
const visibleGroups = computed(() => {
  const start = (skuPage.value - 1) * pageSize;
  return productGroups.value.slice(start, start + pageSize).map(group => {
    const item = parentItems.value.get(group.listingId);
    const cover = covers.value.get(group.listingId);
    const skus = group.rows.map(row => row.platform_sku).filter(sku => eligibleSkus.value.has(sku));
    const selectedCount = skus.filter(sku => reviewSkuSet.value.has(sku)).length;
    const destination = group.rows.find(row => row.platform_sku === activeSku.value)
      || group.rows.find(row => row === cover) || group.rows[0]!;
    return {
      ...group, skus, selectedCount, destination,
      missing: skus.filter(sku => requiredGaps.value.get(sku)?.length),
      image: String(cover?.visible.mainImageUrl || ''),
      identity: item?.asin ? 'ASIN ' + item.asin : item?.sku,
      title: plain(cover?.visible.productName) || (item?.title ? '来源标题：' + plain(item.title) : ''),
      issues: group.rows.filter(row => {
        const state = flags.value.get(row.platform_sku);
        return state?.issues || state?.failed || state?.review;
      }).length,
      pending: group.rows.filter(row => flags.value.get(row.platform_sku)?.pending_validation).length,
    };
  });
});
const resultRows = computed(() => rowsToShow.value.slice((resultPage.value - 1) * pageSize, resultPage.value * pageSize));
watch(statusFilters, () => {
  showFamily.value = false;
  skuPage.value = 1;
  resultPage.value = 1;
  if (matchingSkus.value.has(activeSku.value)) showSkuPage(activeSku.value);
});
watch(matchingSkus, matches => {
  reviewSelection.value = reviewSelection.value.filter(sku => matches.has(sku));
  if (!filterActive.value || props.reviewTarget || matches.has(activeSku.value) || showFamily.value) return;
  const first = rowsToShow.value[0];
  if (first) activeSku.value = first.platform_sku;
});
watch(showFamily, whole => {
  if (!whole && filterActive.value && !matchingSkus.value.has(activeSku.value) && rowsToShow.value.length) {
    const target = rowsToShow.value.find(row => row.listing_id === current.value?.listing_id) || rowsToShow.value[0]!;
    activeSku.value = target.platform_sku;
  }
});
const sheetMatches = computed(() => filterActive.value && !showFamily.value ? matchingSkus.value : undefined);
watch(skuPages, pages => { skuPage.value = Math.min(skuPage.value, pages); });
watch(resultPages, pages => { resultPage.value = Math.min(resultPage.value, pages); });
async function locateSku(sku: string) {
  if (busy.value || props.reviewTarget || !doc.value?.rows.some(row => row.platform_sku === sku)) return;
  activeSku.value = sku;
  await nextTick();
}
async function openProduct(row: ListingRow) {
  tab.value = 'basic';
  await locateSku(row.platform_sku);
  root.value?.querySelector('.variant-group tr.active')?.scrollIntoView({ block: 'center', inline: 'nearest' });
}
watch(activeSku, showSkuPage);
function showSkuPage(sku: string) {
  const index = productGroups.value.findIndex(group => group.listingId === current.value?.listing_id);
  if (index >= 0) skuPage.value = Math.floor(index / pageSize) + 1;
  const resultIndex = rowsToShow.value.findIndex(row => row.platform_sku === sku);
  if (resultIndex >= 0) resultPage.value = Math.floor(resultIndex / pageSize) + 1;
}
// 按来源商品 ID 去重计数。
const productCount = computed(() => new Set(doc.value?.rows.map(/* 按来源父商品 ID 进行去重。 */ (row) => row.listing_id)).size);
function rowStatus(sku: string) {
  const result = doc.value?.results[sku];
  const state = flags.value.get(sku);
  const labels: string[] = [];
  if (result) labels.push(statusLabels[result.status] || '待确认');
  if (state?.generationFailed) labels.push('生成或采集异常');
  if (state?.issues) labels.push('资料待补齐');
  if (!requiredGaps.value.get(sku)?.length) {
    if (state?.pending_validation) labels.push('填写完整待校验');
    if (state?.passed) labels.push('校验通过');
  }
  if (state?.review) labels.push('AI 待核对');
  if (state?.processing && !result) labels.push('处理中');
  return labels.join(' · ') || '未校验';
}
const statusLabels: Record<string, string> = {
  queued: '排队中',
  sending: '提交中',
  processing: '处理中',
  unknown: '结果待确认',
  failed: '失败 · 可修正',
  rejected: '请求被拒绝',
  ingested: '处理成功 · 待发布',
  published: '已发布',
  unpublished: '未发布',
  stock_pending: '库存待核验',
};
// 按本地保存的平台结果统计已经发布的 SKU 数。
const completed = computed(
  () => Object.values(doc.value?.results || {}).filter(/* 仅将平台明确发布的行计为已上架。 */ (r) => r.status === 'published').length,
);
/** 以服务器返回草稿更新编辑状态、版本及行级结果。 */
function install(value: ListingDocument) {
  specs.value = { ...(doc.value?.version === value.version ? specs.value : {}), ...value.specs };
  costEdits.value = {};
  initialSelling.clear();
  saved.value = JSON.stringify({ version: value.version, rows: value.rows, amazon_costs: {} });
  doc.value = value;
  if (!activeSku.value || !value.rows.some(/* 草稿更新后检查原活动 SKU 是否仍存在。 */ (r) => r.platform_sku === activeSku.value))
    activeSku.value = value.rows[0]?.platform_sku || '';
}
/** 统一运行编辑器异步操作的忙碌与错误反馈。 */
async function run(work: /* 由 run 托管的异步操作签名。 */ () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  error.value = '';
  message.value = '';
  try {
    await work();
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
/** 读取本批草稿、规格和生成状态，恢复当前编辑视图。 */
async function load(background = false) {
  if (!live) return;
  const original = doc.value;
  const revision = original?.revision;
  try {
    const value = await publishingApi.readEditor(props.bid, readLifetime.signal);
    if (background && (draftConflict.value || dirty.value || busy.value || saving.value || original !== doc.value || revision !== doc.value?.revision)) return;
    if (live && value) install(value);
  } catch (cause) {
    pauseOnConflict(cause);
    throw cause;
  }
}
/** 用户明确放弃旧输入后才读取服务端版本；请求失败时仍保留本地内容。 */
async function recoverDraft() {
  if (busy.value || saving.value || !draftConflict.value) return;
  if (dirty.value && !window.confirm('读取服务器版本会放弃本页未保存的修改。确认继续？')) return;
  await run(async () => {
    const fresh = await publishingApi.readEditor(props.bid);
    if (!live) return;
    if (!fresh) throw new Error('服务器上没有可读取的刊登草稿');
    if (props.reviewTarget && !fresh.rows.some(r => r.platform_sku === props.reviewTarget!.sku)) {
      emit('dismiss', true);
      return;
    }
    install(fresh);
    draftConflict.value = '';
    await pollGeneration();
    if (fresh.attempts.some(a => a.polling && ['pending', 'running', 'repair_pending'].includes(a.polling.state)))
      void pollResults().catch(e => { if (live) error.value = errorMessage(e); });
    message.value = '已读取服务器版本，请核对后继续编辑';
  });
}
/** 请求按冻结来源准备当前刊登稿，并载入结果。 */
async function prepare() {
  await run(/* 准备或恢复草稿并读取当前生成任务。 */ async () => {
    const prepared = await publishingApi.prepare(props.bid, readLifetime.signal);
    if (!live) return;
    install(prepared);
    await pollGeneration();
  });
  if (live && !error.value && doc.value && !generating.value) void loadEditorOptions();
}
/** 取得店铺类目、发货节点等编辑元数据。 */
let metadataRequest = 0;
const optionsLoading = ref(false);
async function loadEditorOptions() {
  optionsLoading.value = true;
  try {
    await loadMetadata(true);
  } catch (cause) {
    if (live && !generating.value && !busy.value) error.value = errorMessage(cause);
  } finally {
    optionsLoading.value = false;
  }
}
async function loadMetadata(background = false) {
  if (!live) return;
  const sequence = ++metadataRequest;
  const original = doc.value;
  const values = await Promise.allSettled([
    publishingApi.taxonomy(props.bid, readLifetime.signal),
    original?.marketplace === 'CA' ? { items: [] as ShipNode[] } : publishingApi.nodes(props.bid, readLifetime.signal),
  ]);
  if (!live || sequence !== metadataRequest) return;
  const [types, warehouses] = values;
  if (types.status === 'fulfilled') taxonomy.value = types.value.items;
  if (warehouses.status === 'fulfilled') nodes.value = warehouses.value.items;
  // Never turn a late metadata response into a write during editing or generation.
  if (background && (original !== doc.value || dirty.value || busy.value || saving.value ||
      generating.value || draftConflict.value)) return;
  if (
    canEdit.value &&
    doc.value &&
    !props.reviewTarget && applyListingDefaults(
      doc.value,
      types.status === 'fulfilled' ? types.value.items : [],
      warehouses.status === 'fulfilled' ? warehouses.value.items : [],
    )
  ) {
    await save();
  }
  const errors = values.filter(/* 提取异步操作中被拒绝的结果。 */ (v): v is PromiseRejectedResult => v.status === 'rejected');
  if (errors.length) error.value = errors.map(/* 将各失败原因转换为界面错误文字。 */ (e) => errorMessage(e.reason)).join('；');
}
/** 提交当前草稿版本及可编辑行，采用服务器保存结果。 */
async function save() {
  if (root.value?.querySelector('[data-invalid-json="true"]:not(.attribute-dialog *)'))
    throw new Error('有属性结构格式错误，请先修正标红字段');
  clearTimeout(saveTimer);
  if (draftConflict.value) throw new Error(draftConflict.value);
  if (saveFlight) {
    await saveFlight;
    return save();
  }
  if (!dirty.value || !doc.value || !canEdit.value || generating.value) return;
  const invalid = Object.keys(costEdits.value).find(sku => variantPrices.value[sku]?.invalidCost);
  if (invalid) {
    throw new Error(invalid + ' 请补齐有效商品价和运费，包邮填 0，或撤销改价');
  }
  saving.value = true;
  const before = serialized.value;
  const input = { revision: doc.value.revision, ...JSON.parse(before) as Pick<ListingDocument, 'version' | 'rows'> & { amazon_costs: Record<string, AmazonCost> } };
  saveFlight = (/* 按发送时的版本保存，忽略已离开页面的旧响应。 */ async () => {
    try {
      const baseline = JSON.parse(saved.value) as Pick<ListingDocument, 'version' | 'rows'>;
      const previous = new Map(baseline.rows.map(row => [row.platform_sku, JSON.stringify(row)]));
      const changed = input.rows.filter(row => input.amazon_costs[row.platform_sku] ||
        previous.get(row.platform_sku) !== JSON.stringify(row));
      const partial = baseline.version === input.version && changed.length > 0 &&
        changed.length < input.rows.length && input.rows.length === previous.size;
      const value = await publishingApi.save(props.bid, partial ? { ...input, partial, rows: changed } : input);
      if (!live || !doc.value) return;
      if (value.row_order) {
        // Merge into the snapshot that was sent, never into edits made while saving.
        const rows = new Map(input.rows.map(row => [row.platform_sku, row]));
        for (const row of value.rows) rows.set(row.platform_sku, row);
        const order = value.row_order;
        if (order.length !== input.rows.length || rows.size !== order.length ||
            new Set(order).size !== order.length || order.some(sku => !rows.has(sku)))
          throw new Error('保存后批次商品已变化，请刷新核对');
        value.rows = order.map(sku => rows.get(sku)!);
        delete value.row_order;
      }
      assertTargetStockPreserved(input.rows, value.rows);
      if (serialized.value === before) install(value);
      else {
        const localRows = doc.value.rows, localVersion = doc.value.version;
        const pending = costEdits.value;
        install(value);
        costEdits.value = pending;
        for (const row of value.rows) {
          const sku = row.platform_sku;
          if (!pending[sku]) continue;
          if (JSON.stringify(input.amazon_costs[sku]) === JSON.stringify(pending[sku])) delete pending[sku];
          else initialSelling.set(sku, { price: row.orderable.price, msrp: row.orderable.msrp });
        }
        doc.value.rows = localRows;
        doc.value.version = localVersion;
      }
      message.value = '资料已保存';
    } catch (cause) {
      pauseOnConflict(cause);
      throw cause;
    } finally {
      saving.value = false;
      saveFlight = undefined;
    }
  })();
  await saveFlight;
  if (dirty.value) await save();
}
/** 延迟合并连续编辑的保存工作，减少重复请求。 */
function queueSave() {
  clearTimeout(saveTimer);
  if (Object.keys(costEdits.value).some(sku => variantPrices.value[sku]?.invalidCost)) return;
  if (!draftConflict.value && !props.reviewTarget && dirty.value && !busy.value && canEdit.value)
    saveTimer = setTimeout(/* 合并连续编辑后再自动保存。 */ () => {
      save().catch(/* 把自动保存失败反馈给当前页面。 */ (e) => {
        error.value = errorMessage(e);
      });
    }, 600);
}
watch(/* 监听可持久化草稿内容发生的实际变化。 */ () => serialized.value, queueSave);
/** 按当前行与字段路径筛出对应校验错误。 */
function fieldIssues(key: string, section = 'Visible') {
  return issues.value
    .filter(
      // 按字段路径及所属区段选取相关错误。
      (i) =>
        i.path.toLowerCase().includes(`.${key}`.toLowerCase()) &&
        (section !== 'Orderable' || i.path.toLowerCase().includes('orderable')),
    )
    .map(/* 提取字段错误的可读原因。 */ (i) => i.message);
}
/** 将单字段修改写入草稿并触发后续保存或校验反馈。 */
function update(section: 'visible' | 'orderable', key: string, value: unknown, row = current.value) {
  if (!row) return;
  if (section === 'orderable' && key === 'price' && costEdits.value[row.platform_sku]) resetCost(row.platform_sku);
  if (section === 'orderable' && key === 'productTaxCode' && doc.value?.marketplace === 'CA') {
    if (value === undefined || typeof value === 'number')
      setFamilyTaxCode(doc.value, row.platform_sku, value);
    return;
  }
  if (section === 'visible' && key !== 'color' && variantGroup.value && (reviewedVariantAttributes.includes(key) || variantGroup.value.axes.includes(key) || (row.visible.variantAttributeNames as string[] || []).includes(key))) {
    setVariantValue(row.platform_sku,key,value);
    return;
  }
  if (section === 'visible' && key === 'productSecondaryImageURL' && Array.isArray(value)) {
    value = [...new Set(value)].filter(/* 附图列表排除当前主图。 */ (u) => u !== row?.visible.mainImageUrl);
  }
  if (value === undefined || value === '') delete row[section][key];
  else row[section][key] = value;
}
/** 缺少正式字段定义时为现有值构造编辑用的展示结构。 */
function fallbackSchema(key: string): JsonSchema {
  return (
    visibleProperties.value[key] || {
      type: ['keyFeatures', 'productSecondaryImageURL'].includes(key) ? 'array' : 'string',
      items: { type: 'string' },
    }
  );
}
/** 按当前规格复用正式字段输入。类目、图片、价格和变体等保留专用编辑流程。 */
const reviewField = computed(() => {
  if (!props.reviewTarget || !currentSpec.value) return;
  const [section, key] = listingIssuePath(props.reviewTarget.path).split('.');
  if ((section !== 'visible' && section !== 'orderable') || !key) return;
  const schema = currentSpec.value.sections[section]?.properties?.[key];
  if (!schema || [...groupFields, ...hiddenOrderable, 'mainImageUrl', 'productSecondaryImageURL', 'price', 'msrp', 'brand'].includes(key)) return;
  return {section, key, schema, required: (section === 'visible' ? required.value : requiredOrderable.value).includes(key)} as const;
});
const reviewGroup = computed(() => !!variantGroup.value && !!props.reviewTarget &&
  groupFields.includes(listingIssuePath(props.reviewTarget.path).split('.')[1] || ''));

/** 为当前行选中的商品类型加载正式规格。 */
const specFlights = new Map<string, Promise<ListingSpec>>();
async function getSpec() {
  if (!live || !current.value?.product_type) return;
  const pt = current.value.product_type;
  const version = doc.value?.version, bid = props.bid;
  const key = JSON.stringify([bid, version, pt]);
  let request = specFlights.get(key);
  if (!request) {
    request = publishingApi.spec(bid, JSON.parse(JSON.stringify(current.value)), readLifetime.signal)
      .finally(() => specFlights.delete(key));
    specFlights.set(key, request);
  }
  const value = await request;
  if (live && bid === props.bid && version === doc.value?.version) specs.value[pt] = value;
}

// /spec 缓存正式规格；只有草稿响应才包含过滤后的候选、可编辑成员和条件必填项。
const loadingSpec = ref('');
const openingEditor = ref(!props.reviewTarget);
const pendingSpec = computed(() => {
  const type = current.value?.product_type;
  if (!type || !doc.value || openingEditor.value || !canEdit.value || busy.value || saving.value || dirty.value ||
      draftConflict.value || generating.value || optionsLoading.value || loadingSpec.value) return '';
  if (currentSpec.value && variantGroup.value?.spec_ready !== false) return '';
  return JSON.stringify([props.bid, doc.value.version, type]);
});
let attemptedSpec = '';
watch(pendingSpec, async key => {
  if (!live || !key || key === attemptedSpec || !doc.value || !current.value) return;
  const original = doc.value, type = current.value.product_type, bid = props.bid;
  const stale = () => !live || bid !== props.bid || original !== doc.value || dirty.value ||
    saving.value || busy.value || generating.value || draftConflict.value;
  loadingSpec.value = type;
  attemptedSpec = key;
  try {
    await getSpec();
    if (stale()) {
      attemptedSpec = '';
      return;
    }
    const fresh = await publishingApi.readEditor(bid, readLifetime.signal);
    if (stale()) {
      attemptedSpec = '';
      return;
    }
    if (!fresh || fresh.revision !== original.revision || fresh.version !== original.version) return;
    original.variant_groups = fresh.variant_groups;
    original.requirements = fresh.requirements;
    specs.value = { ...specs.value, ...fresh.specs };
    if (currentSpec.value && variantGroup.value?.spec_ready !== false) attemptedSpec = '';
  } catch (cause) {
    if (live && current.value?.product_type === type) error.value = errorMessage(cause);
  } finally {
    loadingSpec.value = '';
  }
});
/** 切换组内商品类型并刷新依赖类目的字段。 */
async function changeType(event: Event) {
  const type = (event.target as HTMLSelectElement).value;
  await selectProductType(type);
}
/** Apply a filtered type suggestion using the same family save and schema refresh as the select. */
async function selectProductType(type: string) {
  typeQuery.value = '';
  await run(/* 将选定商品类型同步给同家族可编辑行。 */ async () => {
    if (!doc.value || !current.value) return;
    setFamilyProductType(doc.value, current.value.platform_sku, type);
    await save();
    await getSpec();
    if (!dirty.value) await load();
  });
}
watch(activeSku, /* 切换子项时关闭旧图片窗口并重置编辑视图。 */ () => {
  variantEditor.value = undefined;
  attributeEditor.value = undefined;
  typeQuery.value = '';
  if (openingEditor.value) return;
  if (generation.value) void pollGeneration().catch(e => { if (live) error.value = errorMessage(e); });
});
// 先按当前选择读取类目规格，再校验目标 SKU。
// 首发组和重试成员按组规则决定哪些行能进入提交集合。
/** 针对本次勾选取得最新规格并校验，逐行更新可提交集合。 */
async function validate() {
  if (!reviewSkus.value.length) { message.value = '请先勾选需要校验的商品'; return; }
  const targets = [...reviewSkus.value];
  await run(/* 先保存并读取选中行对应的规格，再按草稿版本校验。 */ async () => {
    validationFailureSku.value = '';
    selected.value = [];
    validationStage.value = '正在保存并加载店铺规格…';
    await save();
    if (!doc.value) return;
    await loadMetadata();
    // 只为选中的商品类型各取一次规格，子变体共享同类目时可减少重复平台请求。
    const types = [...new Set(doc.value.rows.filter(/* 限定在本次勾选的校验范围内。 */ r => targets.includes(r.platform_sku)).map(/* 按商品类型汇集需要加载的规格。 */ (r) => r.product_type).filter(Boolean))];
    // Server caches specs across SKUs. Do not burst a 3/minute API with duplicate PT requests.
    for (const type of types) {
      const row = doc.value.rows.find(r => r.product_type === type && targets.includes(r.platform_sku))!;
      try {
        specs.value[type] = await publishingApi.spec(props.bid, JSON.parse(JSON.stringify(row)));
      } catch (cause) {
        // Missing/invalid product types get a row-level issue in the validation response.
        if (!(cause instanceof ApiError) || ![400, 422].includes(cause.status)) throw cause;
        error.value = [error.value, type + '：' + errorMessage(cause)].filter(Boolean).join('；');
      }
    }
    validationStage.value = '正在校验选中商品并复查相关图片…';
    const stockSnapshot = doc.value.rows.map(row => ({ ...row }));
    const checked = await publishingApi.validate(props.bid, doc.value.revision, targets);
    assertTargetStockPreserved(stockSnapshot, checked.rows);
    install(checked);
    selected.value = validSkus.value.filter(sku => targets.includes(sku));
    const failed = targets.filter(/* 列出当前版本仍未通过的选中 SKU。 */ sku => !doc.value?.validation.rows?.[sku]?.valid);
    const passed = targets.length - failed.length;
    message.value = `本次校验 ${targets.length} 个 SKU，通过 ${passed} 个。`;
    if (failed.length) {
      const first = failed[0]!;
      validationFailureSku.value = first;
      const issue = doc.value.validation.rows?.[first]?.errors[0];
      message.value += ` ${first}：${issue?.message || '请查看该商品的校验明细'}。`;
      if (first !== activeSku.value) message.value += ' 当前仍显示原商品，可点击“查看未通过商品”定位。';
    }
    const waiting = targets.filter(sku => checked.validation.rows?.[sku]?.valid && !canSubmitStatus(checked.results[sku]?.status));
    if (waiting.length) message.value += ` 其中 ${waiting.length} 个已有提交记录，本次只校验草稿。`;
    if (selected.value.length) message.value += ` 已选中 ${selected.value.length} 个 SKU 可提交。`;
    const recovered = targets.filter(/* 统计本轮图片复查已通过的子项。 */ sku => doc.value?.validation.image_rechecks?.[sku]?.ok).length;
    if (recovered) message.value += `；${recovered} 个商品的图片下载复查通过，旧下载错误不再阻断重试，历史退回记录保留`;
  });
  validationStage.value = '';
}
const keepaTargets = computed(() => doc.value ? missingKeepaSkus(doc.value, variantPrices.value) : []);
const keepaProgress = ref<{ total: number; done: number; filled: number; cached: number; running: boolean;
  stop: boolean; note: string; issues: Record<string, string> }>();
async function fillKeepaPrices() {
  if (props.reviewTarget || generating.value || allocatingCodes.value || !canEdit.value) return;
  await run(async () => {
    await save();
    if (!doc.value || dirty.value || !live || !keepaTargets.value.length) return;
    const bid = props.bid, snapshot = doc.value;
    const pending = new Set(keepaTargets.value);
    let revision = snapshot.revision, waits = 0;
    keepaProgress.value = { total: pending.size, done: 0, filled: 0, cached: 0, running: true, stop: false, note: '', issues: {} };
    const report = keepaProgress.value;
    try {
      while (pending.size && live && !report.stop && bid === props.bid) {
        const skus = Array.from(pending).slice(0, 5);
        const result = await publishingApi.fillKeepaPrices(bid, revision, skus)
          .finally(() => { void refreshQuota(); });
        revision = result.revision;
        const done = [...Object.keys(result.prices), ...Object.keys(result.issues)];
        done.forEach(sku => pending.delete(sku));
        report.done = report.total - pending.size;
        report.filled += Object.keys(result.prices).length;
        report.cached += Object.values(result.prices).filter(p => p.cached).length;
        Object.assign(report.issues, result.issues);
        report.note = result.pause;
        message.value = 'Keepa 已处理 ' + report.done + '/' + report.total + ' · 已补价 ' + report.filled;
        if (done.length) waits = 0;
        if (result.pause) {
          if (!result.retry_after || ++waits > 12 || !live || report.stop) break;
          report.note = '等待 Keepa 额度恢复…';
          await new Promise(resolve => setTimeout(resolve, result.retry_after * 1000));
        } else if (!done.length) throw new Error('未取得补价进度，请稍后重试');
      }
    } finally {
      report.running = false;
      if (live && bid === props.bid) {
        // A fresh read does not recalculate the other rows as refresh-source would.
        const updated = await publishingApi.readEditor(bid);
        if (live && bid === props.bid && updated) {
          if (dirty.value || snapshot !== doc.value) {
            draftConflict.value = '补价期间资料已变化，请核对本地编辑并读取服务器版本。';
          } else install(updated);
        }
        message.value = 'Keepa 已补价并回写商品库 ' + report.filled + ' 个 SKU，未填 ' +
          (report.total - report.filled) + ' 个。' + (report.stop ? '已停止。' : report.note);
      }
    }
  });
}

/** 先保存编辑再重新读取来源和计算价格，展示仍待处理的问题。 */
async function refreshSource() {
  await run(/* 保存草稿再刷新来源，使用服务端返回的当前版本。 */ async () => {
    await save();
    if (doc.value) {
      install(await publishingApi.refreshSource(props.bid, doc.value.revision));
      sourceCollection = new AbortController();
      const result = await collectMissingPrices(doc.value.basis, sourceCollection.signal,
        // 展示最新缺价补采进度。
        text => { message.value = text; });
      if (!live) return;
      if (result.attempted) install(await publishingApi.refreshSource(props.bid, doc.value.revision));
      if (result.errors.length) error.value = result.errors.join('；');
    }
    await loadMetadata();
    if (current.value?.product_type) await getSpec();
    message.value = '已读取商品库最新来源，并重新计算售价；文案和属性保留';
  });
}
// 打开确认框时生成一次请求标识，实际提交沿用它，服务端可据此识别同一次操作。
/** 检查校验版本与选择后生成本次请求标识，打开提交确认。 */
async function openSubmit() {
  await run(/* 发送前保存并核对当前校验凭据及选中范围。 */ async () => {
    await save();
    if (!doc.value?.validation.id || !validationCurrent.value || !selectedValid.value.length)
      throw new Error('请先校验资料并选择校验通过的商品');
    submitKey.value = crypto.randomUUID();
    confirmDialog.value?.showModal();
  });
}
/** 使已校验的所选行以同一请求身份提交，返回后转入结果查询。 */
async function submit() {
  await run(/* 校验过期或无可提交项时终止当前提交路径。 */ async () => {
    if (!doc.value || !validationCurrent.value || !selectedValid.value.length) return;
    await publishingApi.submit(props.bid, doc.value, selectedValid.value, submitKey.value);
    confirmDialog.value?.close();
    await load();
    tab.value = 'results';
    void pollResults();
    message.value = '已记录提交请求，请查看沃尔玛逐项处理结果';
  });
}
const stockSync = ref<{ total: number; done: number; verified: number; unchanged: number; skipped: number; pending: number; failed: number;
  issues: { label: string; reason: string }[] }>();

/** 将本次平台回执并入当前页面，仅更新该次提交拥有的 SKU，保留编辑中的草稿。 */
function applyReceipt(receipt: Attempt) {
  if (!live || !doc.value) return;
  const attempt = doc.value.attempts.find(item => item.id === receipt.id);
  if (attempt) Object.assign(attempt, receipt);
  for (const [sku, result] of Object.entries(receipt.results)) {
    if (doc.value.results[sku]?.attempt_id === receipt.id)
      doc.value.results[sku] = { ...result, attempt_id: receipt.id };
  }
}

/** 每个本批平台 SKU 都查实时商品和库存；逐项展示结果并允许部分失败。 */
async function syncBatchStock() {
  await run(async () => {
    if (dirty.value) await save();
    const snapshot = doc.value;
    if (!snapshot?.stock_binding || dirty.value) throw new Error('请先保存库存目标并确认店铺绑定');
    const skus = [...new Set(snapshot.rows.map(row => row.platform_sku))];
    stockSync.value = { total: skus.length, done: 0, verified: 0, unchanged: 0, skipped: 0, pending: 0, failed: 0, issues: [] };
    const report = stockSync.value;
    for (const sku of skus) {
      if (!live) return;
      try {
        const result = await publishingApi.syncStock(props.bid, snapshot, sku);
        report[result.status]++;
        if (result.status === 'pending' || result.status === 'skipped')
          report.issues.push({ label: sku, reason: result.message });
      } catch (cause) {
        report.failed++;
        report.issues.push({ label: sku, reason: errorMessage(cause) });
      }
      report.done++;
    }
  });
}

/** 整批查看结果使用只读接口，单个 Feed 的“查询并同步库存”保留显式写入。 */
async function refreshResults(a?: Attempt) {
  await run(async () => {
    if (!doc.value) return;
    const targets = a ? [a] : doc.value.attempts.filter(item => item.feed_id);
    const errors: string[] = [];
    for (const attempt of targets) {
      if (!live) return;
      try {
        applyReceipt(a ? await publishingApi.refresh(props.bid, attempt.id) : await reviewApi.refresh(attempt.id));
      } catch (cause) {
        errors.push(errorMessage(cause));
      }
    }
    await load(true);
    tab.value = 'results';
    if (errors.length) throw new Error(errors.join('；'));
    void pollResults();
    message.value = targets.length ? '处理结果已更新' : '还没有可查询的沃尔玛批次编号';
  });
}
/** 将运营核实的远端 feed 与本地结果未知的原尝试关联。 */
async function reconcile(a: Attempt) {
  await run(/* 将人工提供的 feed ID 与原尝试关联后重载。 */ async () => {
    await publishingApi.reconcile(props.bid, a.id, reconcileIds.value[a.id] || '');
    await load();
    message.value = '已关联并查询原沃尔玛批次';
  });
}
async function goSection(section: string) {
  tab.value = section === 'results' ? section : 'basic';
  if (section === 'optional') sharedOpen.value = true;
  await nextTick();
  const target = section === 'results' ? '.listing-results' : '#listing-' + section;
  root.value?.querySelector(target)?.scrollIntoView({ block: 'start' });
}

/** 从校验或诊断提示跳到所属 SKU 与目标字段。 */
async function jump(issue: Issue) {
  if (needsSourcePrice.value && !hasSellingPrice.value && (canVerifySourceIssue(issue) || issue.path === "orderable.price")) {
    await openPriceRecovery();
    return;
  }
  tab.value = 'basic';
  await nextTick();
  const normalizedPath = listingIssuePath(issue.path, doc.value?.marketplace).toLowerCase();
  const field = comparison.value.find(f => f.cells.has(activeSku.value) &&
    (normalizedPath === f.path.toLowerCase() || normalizedPath.startsWith(f.path.toLowerCase() + '.')));
  if (field) {
    attributeEditor.value = { sku: activeSku.value, path: field.path };
    return;
  }
  const controls = [...(root.value?.querySelectorAll<HTMLElement>('[data-listing-path]') || [])]
    .filter(el => el.getClientRects().length);
  const pathOf = (el: HTMLElement) => el.dataset.listingPath!.toLowerCase();
  const match = controls.find(el => pathOf(el) === normalizedPath)
    || controls.filter(el => normalizedPath.startsWith(pathOf(el) + '.')).sort((a, b) => pathOf(b).length - pathOf(a).length)[0]
    || controls.find(el => pathOf(el).endsWith('.' + normalizedPath.split('.').at(-1)));
  (match || root.value)?.scrollIntoView({ behavior: props.reviewTarget ? 'instant' : 'smooth', block: 'center' });
  const editable = 'input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[contenteditable="true"]';
  const control = match?.querySelector<HTMLElement>('.listing-field-missing :is(' + editable + ')')
    || (match?.matches(editable) ? match : match?.querySelector<HTMLElement>(editable));
  control?.focus({preventScroll:true});
}
/** 上传本行使用的图片文件并更新图库候选。 */
async function upload(e: Event) {
  const input = e.target as HTMLInputElement;
  const files = [...(input.files || [])];
  await run(/* 逐个处理本次为当前子项选中的图片文件。 */ async () => {
    const target = current.value;
    if (!target) return;
    for (const file of files) {
      const { url } = await api.uploadImage(target.listing_id, undefined, file);
      if (!target.visible.mainImageUrl) target.visible.mainImageUrl = url;
      else
        target.visible.productSecondaryImageURL = [
          ...((target.visible.productSecondaryImageURL as string[]) || []),
          url,
        ];
    }
    await save();
  });
  input.value = '';
}
// 打开编辑器时加载草稿并恢复对应的任务状态。
onMounted(async () => {
  const target = props.reviewTarget;
  if (target) {
    await run(async () => {
      const fresh = await publishingApi.readEditor(props.bid, readLifetime.signal);
      if (!live) return;
      if (!fresh?.rows.some(row => row.platform_sku === target.sku)) throw new Error('该 SKU 已移出批次，请重新审核。');
      activeSku.value = target.sku;
      install(fresh);
      openedRevision = fresh.revision;
      await pollGeneration();
      if (!live) return;
      if (!generating.value && canEdit.value) {
        if (current.value?.product_type && !specs.value[current.value.product_type]) await getSpec();
        if (!reviewField.value && !reviewGroup.value) await loadMetadata();
      }
    });
    await nextTick();
    if (live && doc.value) await jump(target);
    return;
  }
  await run(async () => {
    const targetSku = typeof route.query.sku === 'string' ? route.query.sku : '';
    try {
      const entry = await publishingApi.openEditor(props.bid, readLifetime.signal, targetSku);
      if (!live) return;
      if (entry.document) {
        activeSku.value = targetSku;
        install(entry.document);
      }
      await pollGeneration(entry);
    } catch (cause) {
      // A stale source may prevent preparation. Keep the saved document accessible for refresh.
      if (live && !doc.value) {
        await load();
        if (doc.value) await pollGeneration();
      }
      throw cause;
    }
    await nextTick();
    if (targetSku && activeSku.value === targetSku && route.query.view === 'results') tab.value = 'results';
  });
  openingEditor.value = false;
  if (!live || !doc.value) return;
  if (doc.value.attempts.some(a => a.polling && ['pending', 'running', 'repair_pending'].includes(a.polling.state))) {
    resultTimer = setTimeout(() => {
      void pollResults().catch(e => { if (live) error.value = errorMessage(e); });
    }, 15000);
  }
  if (!error.value && canEdit.value && !generating.value) {
    void loadEditorOptions();
  }
});
/** 在离开编辑页前处理尚未保存的草稿，避免页面切换丢失输入。 */
async function saveBeforeNavigation() {
  try {
    await save();
    return true;
  } catch (e) {
    error.value = errorMessage(e);
    return false;
  }
}
onBeforeRouteLeave(saveBeforeNavigation);
onBeforeRouteUpdate(saveBeforeNavigation);
// 离开时取消来源采集并清理保存、生成和结果轮询。
onBeforeUnmount(() => {
  live = false;
  readLifetime.abort();
  sourceCollection?.abort();
  clearTimeout(saveTimer);
  clearTimeout(generationTimer);
  clearTimeout(resultTimer);
});
</script>

<template>
  <div ref="root" class="walmart-listing" :class="{'review-editing': reviewTarget}">
    <section v-if="!reviewTarget && stockSync" class="notice notice-space" aria-label="批次库存同步结果">
      <p role="status">{{ stockSync.done === stockSync.total ? '本轮库存同步结束' : '正在同步库存' }} · 已处理
        {{ stockSync.done }} / {{ stockSync.total }} 个 SKU · 调整已核验 {{ stockSync.verified }} · 库存已一致 {{ stockSync.unchanged }}
        · 已跳过 {{ stockSync.skipped }} · 待确认 {{ stockSync.pending }} · 失败 {{ stockSync.failed }}</p>
      <progress aria-label="库存同步进度" style="accent-color: #18834f" :value="stockSync.done" :max="stockSync.total" />
      <details v-if="stockSync.issues.length">
        <summary>查看 {{ stockSync.issues.length }} 条待处理记录</summary>
        <ul><li v-for="issue in stockSync.issues" :key="issue.label">{{ issue.label }} · {{ issue.reason }}</li></ul>
      </details>
    </section>
    <details v-if="!reviewTarget && doc?.marketplace === 'CA'" class="listing-tools" :open="!doc.canada_specs_ready">
      <summary>加拿大官方规格{{ doc.canada_specs_ready ? '' : ' · 读取失败' }}</summary>
      <p v-if="doc.canada_specification">
        {{ doc.canada_specification.source.kind === 'bundled_official' ? '已自动加载官方内置规格' : '使用店铺导入规格' }}：
        {{ doc.canada_specification.version }} · {{ doc.canada_specification.product_types }} 个商品类型
      </p>
      <p v-else-if="!doc.canada_specs_ready">加拿大官方规格读取失败，请重新部署或导入完整官方规格。</p>
      <template v-if="canSubmit">
        <input
          ref="canadaSpecFile"
          type="file"
          accept=".json,application/json"
          hidden
          @change="importCanadaSpecs"
        />
        <button class="btn" :disabled="busy || generating" @click="canadaSpecFile?.click()">
          替换加拿大官方规格
        </button>
      </template>
    </details>
    <div v-if="draftConflict" class="error-box" role="alert">
      <strong>刊登草稿有冲突</strong>
      <p>{{ draftConflict }}</p>
      <p>{{ dirty ? '本页修改尚未保存，已暂停自动保存。请先保留需要的内容，再读取服务器版本。' : '已暂停自动刷新，请读取服务器版本。' }}</p>
      <p v-if="error && error !== draftConflict">{{ error }}</p>
      <button class="btn small" :disabled="busy || saving" @click="recoverDraft">读取服务器版本</button>
    </div>
    <p v-else-if="error && !doc" class="error-box" role="alert">
      {{ error }} <button v-if="dirty" class="btn small" @click="run(save)">重试保存</button>
    </p>
    <p v-if="message && (!doc || reviewTarget)" class="notice notice-space" role="status">{{ message }}
      <button v-if="canShowValidationFailure" type="button" class="btn small" @click="showValidationFailure">查看未通过商品</button>
    </p>
    <p v-if="reviewTarget && !doc" role="status">{{ busy ? '读取商品资料…' : '商品资料暂不可用' }}</p>
    <p v-else-if="!doc && busy" role="status">正在读取刊登资料和生成进度…</p>
    <div v-else-if="!doc" class="listing-start">
      <h3>补齐沃尔玛要求的信息，再正式上架</h3>
      <p>自动带入本批次商品、价格和库存；类目、商品编码及必填属性可在这里继续填写。</p>
      <button v-if="canEdit" class="btn primary" :disabled="busy" @click="prepare">
        填写上架资料
      </button>
    </div>
    <template v-else>
      <PrelistingChangeNotice :changes="doc.creation_changes" />
      <header v-if="!reviewTarget" class="listing-context-bar">
        <strong>Walmart {{ doc.marketplace || 'US' }} · {{ doc.currency || 'USD' }}</strong>
        <span>店铺 <strong>{{ doc.store.name }}</strong></span>
        <span>品牌 <strong>{{ doc.brand }}</strong></span>
        <span>可提交 <strong>{{ validSkus.length }} / {{ doc.rows.length }}</strong></span>
        <span>已发布 <strong>{{ completed }}</strong></span>
        <details v-if="canEdit || canSubmit" class="listing-tools">
          <summary>批量设置与同步</summary>
          <div class="batch-tools">
            <form v-if="canEdit" class="batch-lag" @submit.prevent="fillBatchLag">
              <label>整批备货天数 <input v-model.number="batchLagDays" type="number" min="0" max="99" step="1" required
                :disabled="busy || generating || allocatingCodes" @input="lagNotice = ''" /> 天</label>
              <button class="btn small" :disabled="busy || saving || generating || allocatingCodes || !eligible.length || !!draftConflict">
              应用到整批（{{ eligible.length }} 个可编辑 SKU）
              </button>
              <small class="muted">包含全部子变体，覆盖已有天数。2 天及以上需先获沃尔玛批准。</small>
              <span v-if="lagNotice" role="status">{{ lagNotice }}</span>
            </form>
            <form v-if="canEdit" class="batch-lag" aria-label="批量设置目标库存" @submit.prevent="fillSelectedStock('all')">
              <p v-if="!eligibleSkus.size" class="muted">本批没有可编辑的 SKU。已发布商品请使用“一键同步本批次库存”。</p>
              <p v-else-if="!reviewSkus.length" class="muted">请先在商品分组或表格中勾选 SKU。</p>
              <p v-else class="muted">统一设置会覆盖选中 SKU 的草稿库存，不会直接修改店铺库存。</p>
              <label>选中 SKU 库存 <input v-model="batchStockQuantity" type="number" min="0" max="999999999" step="1" required :disabled="stockEditDisabled" /></label>
              <button type="submit" class="btn small" :disabled="stockEditDisabled">统一设置并保存（{{ selectedStockRows.length }}）</button>
              <button v-if="missingSelectedStock.length && missingSelectedStock.length < selectedStockRows.length"
                type="button" class="btn small" :disabled="stockEditDisabled" @click="fillSelectedStock('missing')">仅补空值并保存（{{ missingSelectedStock.length }}）</button>
            </form>
            <div class="batch-lag">
              <button v-if="canEdit" type="button" class="btn small" :disabled="busy || saving || generating" @click="refreshSource">
                刷新来源价格库存
              </button>
              <button v-if="canSubmit" type="button" class="btn small"
                :disabled="busy || saving || generating || !doc.stock_binding || !doc.rows.length" @click="syncBatchStock"
                title="逐个核对本批全部 SKU，将沃尔玛实际库存调整到已保存的目标数量">
                一键同步本批次库存
              </button>
            </div>
          </div>
        </details>
      </header>
      <p v-if="!reviewTarget && reusedTemplate" class="notice">已复用模板并替换品牌，请核对发货仓与编码后重新校验。</p>
      <section v-if="!reviewTarget" class="listing-generation" aria-label="自动生成状态">
        <div v-if="canEdit" class="listing-model-actions" id="listing-models">
          <ListingModelPicker compact v-if="aiChannels.length" v-model="pickerChannel" :channels="aiChannels" :disabled="busy || generating" />
          <button type="button" class="btn"
            :disabled="busy || (generating && !awaitingSources) || otherSourceSession" @click="collectSources()">
            {{ collectingSources ? '正在采集…' : awaitingSources ? '继续补采' : '采集缺失资料' }}
          </button>
          <button type="button" class="btn primary" :disabled="busy || generating || !canStartAI || !eligibleSkus.size" @click="fillAI(undefined, resumingGeneration && !resumeSelection)">
            {{ resumingGeneration && !resumeSelection ? '继续整批生成' : '整批 AI 填充' }}
          </button>
          <button v-if="resumeSelection" type="button" class="btn" :disabled="busy || generating || !canStartAI" @click="fillAI(resumeSelection, true)">
            继续上次选中（{{ resumeSelection.length }}）
          </button>
          <button v-if="generating && !awaitingSources" class="btn danger" type="button"
            :disabled="busy && generation?.state !== 'running'" @click="cancelGeneration">
            停止 AI 生成
          </button>
        </div>
        <div v-if="keepaProgress" class="keepa-feedback">
          <span role="status">Keepa · 已处理 {{ keepaProgress.done }}/{{ keepaProgress.total }} 个 SKU ·
            已补价并回写 {{ keepaProgress.filled }} 个（复用缓存 {{ keepaProgress.cached }} 个）
            {{ keepaProgress.stop ? (keepaProgress.running ? '· 正在停止' : '· 已停止') : keepaProgress.note }}</span>
          <details v-if="Object.keys(keepaProgress.issues).length">
            <summary>查看未填原因（{{ Object.keys(keepaProgress.issues).length }}）</summary>
            <p v-for="(reason, sku) in keepaProgress.issues" :key="sku">{{ sku }} · {{ asins[sku] }} · {{ reason }}</p>
          </details>
        </div>
        <div v-if="generation || collectionMessage || optionsLoading || !aiReady || awaitingSources" class="generation-status" role="status">
          <span v-if="collectionMessage || awaitingSources || generation">{{ collectionMessage ||
            (awaitingSources && !otherSourceSession && !collectingSources ? '等待继续补采，已处理的资料会保留。' :
              generation?.state === 'complete' && !collectionOnly ? '生成已完成 · 当前可提交 ' + validSkus.length + ' 个 SKU' : generation?.message) }}</span>
          <span v-if="generation && !collectionOnly">
            {{ generation.report.model }} · {{ generation.report.selected_skus ? '选中 ' + generation.report.total + ' 个 SKU' : '整批' }}
            <template v-if="generation.state === 'running' && generation.report.sku_parallel">
              · 生成或校验中 {{ fillingCount }} 个 · 本批并发上限 {{ generation.report.sku_parallel }}
            </template>
          </span>
          <span v-if="optionsLoading && !generating">正在加载类目、发货仓和规格…</span>
          <span v-if="!aiReady && !generating">AI 未配置，可手动编辑。</span>
        </div>
        <p v-if="resumingGeneration" class="muted">继续生成只处理未完成的 SKU。已完成和待复核的商品保留现有资料，统一参加最终校验。</p>
        <p v-for="change in generation?.report.source_replacements" :key="change.old_sku">
          {{ change.old_asin }} → {{ change.asin }} · {{ change.merged ? '已合并到批次已有行' : '已按新变体替换' }} · {{ change.platform_sku }}
        </p>
        <ListingGenerationProgress
          v-if="generation"
          :job="generation"
          :row-count="doc.rows.length"
          :local-sources="activeSourceJob === generation?.id ? localSources : new Set<string>()"
        />
        <div v-if="awaitingSources" class="notice">
          <p v-if="otherSourceSession">另一页面正在采集，本页会自动更新进度。</p>
          <p v-else>正在沿用商品库的采集方式。若邮编失效，可打开同一浏览器设置；浏览器会保留 Cookie，后续子商品继续使用。</p>
          <button class="btn" :disabled="busy || collectingSources || otherSourceSession" @click="setSourceLocation">打开网页设置当前站点配送邮编 并继续</button>
          <button class="btn" :disabled="otherSourceSession" @click="cancelSourceCollection">停止本轮采集</button>
          <CollectorPluginLinks />
        </div>
        <button v-if="issueCount" class="btn small" @click="tab = 'basic'; statusFilters = ['issues']">查看待补齐商品（{{ issueCount }}）</button>
      </section>
      <section v-if="reviewField && current" class="focused-field" aria-label="修改审核字段">
        <CanadaTaxCodeField v-if="doc.marketplace === 'CA' && reviewField.key === 'productTaxCode'"
          :bid="bid" :model-value="current.orderable.productTaxCode" :required="reviewField.required"
          :disabled="locked || busy" @update:model-value="update('orderable', 'productTaxCode', $event)" />
        <ListingSchemaField v-else :name="reviewField.key" :schema="reviewField.schema" :labels="doc.labels"
          :model-value="current[reviewField.section][reviewField.key]" :required="reviewField.required"
          :disabled="locked || busy || fixedOrigin(reviewField.key, reviewField.schema)"
          :path="reviewField.section + '.' + reviewField.key"
          @update:model-value="update(reviewField.section, reviewField.key, $event)" />
      </section>
      <section v-else-if="reviewGroup && variantGroup" class="focused-field" aria-label="修改变体分组">
        <ListingVariantGroup v-bind="groupEditorProps" :group="variantGroup" :selectable="false" v-on="groupEvents" />
      </section>
      <div v-else class="listing-workspace">
        <aside v-if="!reviewTarget" class="listing-sku-sidebar">
          <div class="listing-sku-heading">
            <strong>商品分组</strong><span>{{ productCount }} 件 · {{ doc.rows.length }} 个 SKU</span>
          </div>
          <details class="sku-filters">
            <summary aria-label="筛选批次商品">
              {{ filterActive ? '已选 ' + statusFilters.length + ' 个条件' : '全部商品' }} · {{ rowsToShow.length }} 个 SKU
            </summary>
            <div class="filter-header">
              <small>满足任一条件</small>
              <button type="button" :disabled="!filterActive" @click="statusFilters = []">清空筛选</button>
            </div>
            <div class="filter-options">
              <label v-for="(label, key) in listingFilters" :key="key">
                <input v-model="statusFilters" :value="key" type="checkbox" :aria-label="label" />
                {{ label }} <span>{{ counts[key] }}</span>
              </label>
            </div>
          </details>
          <div v-if="filterActive" class="active-filters">
            <button v-for="key in statusFilters" :key="key" type="button"
              :aria-label="'移除筛选 ' + listingFilters[key]" @click="statusFilters = statusFilters.filter(k => k !== key)">
              {{ listingFilters[key] }} ×
            </button>
          </div>
          <label class="listing-review-selection"><input type="checkbox" aria-label="全选当前筛选商品进行校验或批量操作"
            :checked="visibleReviewSkus.length > 0 && visibleReviewSkus.every(/* 可见范围非空且全部可复核项已选中时显示全选。 */ s => reviewSkuSet.has(s))"
            :indeterminate="visibleReviewSkus.some(/* 可见范围内既有已选又有未选项时显示半选。 */ s => reviewSkuSet.has(s)) && !visibleReviewSkus.every(s => reviewSkuSet.has(s))"
            :disabled="busy || generating || !canEdit || !visibleReviewSkus.length" @change="selectReview(visibleReviewSkus, $event)" />
            全选当前筛选 · 已选 {{ reviewSkus.length }} 个
          </label>
          <button v-if="canEdit && doc.rows.length > 1" type="button" class="remove-variant remove-batch"
            aria-haspopup="dialog" :disabled="removalBusy || !reviewSkus.length" @click="previewRemoval(reviewSkus)">
            批量删除所选（{{ reviewSkus.length }}）
          </button>
          <p class="listing-group-hint">{{ filterActive ? '仅操作筛选命中的勾选项。' : '可跨组勾选，或在表格中单选 SKU。' }}</p>
          <nav v-if="skuPages > 1" class="actions" aria-label="商品分组分页">
              <button type="button" class="btn small" :disabled="skuPage <= 1" @click="skuPage--">上一页</button>
              <span>{{ skuPage }} / {{ skuPages }}</span>
              <button type="button" class="btn small" :disabled="skuPage >= skuPages" @click="skuPage++">下一页</button>
            </nav>
          <section v-for="group in visibleGroups" :key="group.listingId" class="listing-sku-card"
            :class="{ active: group.listingId === current?.listing_id }">
            <label class="listing-review-selection">
              <input type="checkbox" :aria-label="'选择商品 ' + group.index + ' 进行校验'"
                :checked="group.skus.length > 0 && group.selectedCount === group.skus.length"
                :indeterminate="group.selectedCount > 0 && group.selectedCount < group.skus.length"
                :disabled="busy || generating || !canEdit || !group.skus.length"
                @change="selectReview(group.skus, $event)" />
              <strong>商品 {{ group.index }}</strong>
              <span>{{ group.total > 1 ? group.total + ' 个子变体' : '单规格商品' }}</span>
            </label>
            <button type="button" class="listing-sku-select" :disabled="busy"
              :aria-current="group.listingId === current?.listing_id ? 'true' : undefined"
              @click="openProduct(group.destination)">
              <ProductImage thumbnail :src="group.image" image-class="listing-sku-image" />
              <span>
                <strong v-if="group.identity">{{ group.identity }}</strong>
                <span class="listing-sku-title" :title="group.title">{{ group.title || '商品 ' + group.index }}</span>
                <span v-if="doc.creation_changed_ids?.includes(group.listingId)" class="preview-change-badge">预览后有变化</span>
                <small v-if="group.rows.length !== group.total">筛选命中 {{ group.rows.length }} / {{ group.total }}</small>
                <small v-if="group.selectedCount">已选 {{ group.selectedCount }} 个 SKU</small>
                <small v-if="group.issues" class="group-warning">{{ group.issues }} 个待处理</small>
                <small v-if="group.pending">{{ group.pending }} 个填写完整待校验</small>
              </span>
            </button>
            <button v-if="group.missing.length" type="button" class="required-tag" :disabled="busy"
              @click="showMissing(group.missing[0]!)">{{ group.missing.length }} 个 SKU 缺必填项 ›</button>
          </section>
          <p v-if="!rowsToShow.length" class="muted">没有符合条件的商品</p>
        </aside>
        <div v-if="filterActive && !rowsToShow.length" class="listing-start">
          <p>没有符合条件的 SKU</p>
          <button type="button" class="btn" @click="statusFilters = []">查看全部商品</button>
        </div>
        <main v-else-if="current" class="listing-form-main">
          <div class="listing-product-heading">
            <span>{{ sourceInfo(source?.source || 'Amazon').label }} · {{ identityLabel(current) }}</span>
            <strong>SKU {{ current.platform_sku }}</strong>
            <h3 :title="plain(String(current.visible.productName || ''))">{{ plain(String(current.visible.productName || '请填写商品标题')) }}</h3>
            <ProductStoreHistory v-if="source?.store_history?.length" :entries="source.store_history" />
            <span v-if="doc.creation_changed_ids?.includes(current.listing_id)" class="preview-change-badge">预览后有变化</span>
          </div>
          <template v-if="!reviewTarget && generationRow">
            <p v-if="!generationStale && generationRow?.brand_warning" class="notice" role="status">
              {{ generationRow.brand_warning }}
            </p>
            <p v-if="!generationStale && generationRow?.title_warning" class="notice" role="status">
              {{ generationRow.title_warning }}
            </p>
            <p v-if="!generationStale && generationRow?.copy_warning" class="notice" role="status">
              {{ generationRow.copy_warning }}
            </p>
            <details class="generation-record" :key="activeSku">
              <summary>生成记录与依据 · {{ preparationLabel(activeSku) }}
                <template v-if="generationStale">（修改前）</template>
                <template v-else-if="generationRow.estimated"> · {{ generationRow.estimated }} 项估算</template>
              </summary>
              <p v-if="generationRow?.collection?.message" class="muted">
                来源补全：{{ generationRow.collection.message }}
                <RouterLink
                  v-if="generationRow.collection.listing_id"
                  :to="
                    sourceInfo(source?.source).detail +
                    generationRow.collection.listing_id
                  "
                  >前往商品档案处理来源</RouterLink
                >
              </p>
              <p v-if="generationRow?.image_collection" class="notice" role="status">
                图片采集：{{ generationRow.image_collection.message }}
              </p>
              <details v-if="generationRow?.image_collection?.failures?.length">
                <summary>查看图片采集失败原因</summary>
                <p
                  v-for="failure in generationRow.image_collection.failures"
                  :key="failure.index"
                  class="muted"
                >
                  第 {{ failure.index }} 张：{{ failure.reason }}
                </p>
              </details>
              <p
                v-if="
                  generationRow?.vision && !['disabled', 'complete'].includes(generationRow.vision.state)
                "
                class="muted"
              >
                图片理解：{{ generationRow.vision.message || '未取得可用图片证据' }}
              </p>
              <p v-for="(warning, index) in generationRow?.vision?.warnings" :key="index" class="muted">
                {{ warning }}
              </p>
              <details v-if="generationRow?.rounds?.length">
                <summary>查看定向修复记录</summary>
                <article v-for="(round, index) in generationRow.rounds" :key="index" class="notice">
                  <strong
                    >第 {{ index + 1 }} 轮 ·
                    {{
                      round.state === 'changed'
                        ? '已保存修改'
                        : round.state === 'no_progress'
                          ? '无进展，停止重复请求'
                          : '未能安全修复'
                    }}</strong
                  >
                  <p v-if="round.message">{{ round.message }}</p>
                  <p v-for="change in round.changes" :key="change.path">
                    {{ doc.labels[change.path.split('.').at(-1)!] || change.path }}：{{
                      JSON.stringify(change.before)
                    }}
                    → {{ JSON.stringify(change.after) }}
                  </p>
                </article>
              </details>
              <p v-if="generationRow?.estimated" class="notice">
                当前 SKU 有 {{ generationRow.estimated }} 项 AI 估算，具体依据见下方生成记录。
              </p>
              <p v-if="generationStale" class="muted">
                资料已修改，生成记录为修改前的结果。请重新校验；仍有缺项时可重新生成。
              </p>
              <details
                v-if="
                  !generationStale &&
                  generationRow?.issues?.some(/* 多条字段诊断时才提供展开入口。 */ (issue) => (issue.details?.length || 0) > 1)
                "
              >
                <summary>查看原始校验详情</summary>
                <dl class="listing-generation-fields">
                  <template v-for="(issue, index) in generationRow.issues" :key="index">
                    <dt>{{ doc.labels[issue.path.split('.').at(-1)!] || issue.path || '生成异常' }}</dt>
                    <dd v-for="(detail, detailIndex) in issue.details" :key="detailIndex">
                      {{ detail.message }}
                    </dd>
                  </template>
                </dl>
              </details>
              <details v-if="generationRow && Object.keys(generationRow.fields || {}).length">
                <summary>查看当前 SKU 的生成依据</summary>
                <dl class="listing-generation-fields">
                  <template v-for="(field, path) in generationRow.fields" :key="path"
                    ><dt>
                      {{ doc.labels[String(path).split('.').at(-1)!] || path }} ·
                      {{
                        field.kind === 'visual_inference'
                          ? '视觉推断'
                          : field.kind === 'verified_prerequisite'
                            ? '已核验前提'
                            : field.kind === 'estimate'
                              ? 'AI 估算'
                              : field.kind === 'user_rule'
                                ? '用户规则'
                                : field.kind === 'schema_cleanup'
                                  ? '旧类目字段已移除'
                                  : field.kind === 'ai_composed'
                                    ? 'AI 根据商品基础信息编写'
                                    : '来源映射'
                      }}
                    </dt>
                    <dd>
                      {{ field.reason
                      }}<span v-if="field.refs?.length"> · {{ field.refs.join('、') }}</span>
                      <details v-if="field.kind === 'schema_cleanup'">
                        <summary>查看保留的原值</summary>
                        <pre>{{ JSON.stringify(field.previous_value, null, 2) }}</pre>
                      </details>
                    </dd></template
                  >
                </dl>
              </details>
            </details>
          </template>
          <p v-if="doc.validation.refresh_error" class="error-box" role="alert">缺项检查暂未更新，已保留原提示：{{ doc.validation.refresh_error }}</p>
          <div v-if="!reviewTarget && issues.length" class="listing-issue-list">
            <strong>此 SKU 有 {{ issues.length }} 项需要处理 <small v-if="dirty || saving" role="status">· 正在更新缺项…</small></strong>
            <div v-for="(issue, index) in issues.slice(0, 3)" :key="index" class="listing-issue-row">
              <button v-if="issue.path" @click="jump(issue)">{{ issue.message }} <span>定位 →</span></button>
              <a v-else-if="source" :href="'#' + sourceInfo(source.source).detail + source.listing_id" target="_blank" rel="noopener">{{ issue.message }} <span>查看商品库记录 ↗</span></a>
              <span v-else>{{ issue.message }}（来源状态提示，无对应填写字段）</span>
              <button v-if="canVerifySourceIssue(issue) && !locked" class="source-price-verify" :disabled="busy || saving" @click="verifySourcePrice()">{{ hasSellingPrice ? '已验证' : '填写价格' }}</button>
            </div>
            <details v-if="issues.length > 3">
              <summary>展开其余 {{ issues.length - 3 }} 项</summary>
              <div v-for="(issue, index) in issues.slice(3)" :key="index" class="listing-issue-row">
                <button v-if="issue.path" @click="jump(issue)">{{ issue.message }} <span>定位 →</span></button>
              <a v-else-if="source" :href="'#' + sourceInfo(source.source).detail + source.listing_id" target="_blank" rel="noopener">{{ issue.message }} <span>查看商品库记录 ↗</span></a>
              <span v-else>{{ issue.message }}（来源状态提示，无对应填写字段）</span>
                <button v-if="canVerifySourceIssue(issue) && !locked" class="source-price-verify" :disabled="busy || saving" @click="verifySourcePrice()">{{ hasSellingPrice ? '已验证' : '填写价格' }}</button>
              </div>
            </details>
          </div>
          <p v-else-if="doc.validation.advisory && !doc.validation.refresh_error && !dirty && !saving" class="notice" role="status">当前 SKU 的缺项已补齐，请在提交前进行最终校验。</p>
          <ListingStatusNotices :currency="doc.currency" :source-currency="sourceCards[activeSku]?.sourceCurrency" :review="priceReview" :result="result && !canSubmitStatus(result.status) ? result : undefined" />
          <div v-if="unsupported.length" class="notice notice-space">
            <p>有 {{ unsupported.length }} 项旧类目属性不在当前规格中，请核对后移除。</p>
            <details>
              <summary>查看旧属性</summary>
              <pre>{{ Object.fromEntries(unsupported.map(/* 逐项展示旧类目属性及其原始值。 */ (k) => [k, current!.visible[k]])) }}</pre>
            </details>
            <button
              v-if="!locked"
              class="btn small"
              @click="unsupported.forEach(/* 仅清除当前规格不支持的可见字段。 */ (k) => update('visible', k, undefined))"
            >
              移除这些旧类目属性
            </button>
          </div>
          <nav class="listing-tabs" aria-label="刊登资料分组">
            <button v-if="currentGaps.length" class="required-tag" type="button" :disabled="busy"
              @click="showMissing(activeSku)">必填未填 {{ currentGaps.length }} 项 ›</button>
            <button :class="{ active: tab === 'basic' }" @click="goSection('basic')">商品刊登资料</button>
            <button @click="goSection('fulfillment')">发货与编码</button>
            <button @click="goSection('content')">图片与文案</button>
            <button @click="goSection('required')">必填属性 <span>{{ mandatoryKeys.length }}</span></button>
            <button v-if="optionalQuery || sharedAttributes.length" @click="goSection('optional')">选填属性</button>
            <button v-if="!reviewTarget" :class="{ active: tab === 'results' }" @click="goSection('results')">处理结果</button>
          </nav>
          <section v-if="tab === 'basic'" id="listing-basic" class="listing-form-section">
            <div v-if="currentGaps.length" class="listing-gaps" aria-label="当前 SKU 缺失的必填项">
              <strong>待补齐</strong>
              <button v-for="gap in currentGaps" :key="gap.path" type="button" :disabled="busy"
                @click="showMissing(activeSku, gap.path)">{{ gap.label }}</button>
            </div>
            <div class="listing-field" data-listing-path="product_type">
              <label class="listing-field-label"
                ><span><i class="listing-required">*</i>沃尔玛商品类型</span
                ><small>Product Type</small></label
              >
              <div class="listing-field-control">
                <div class="listing-inline-controls category-controls">
                  <input
                    v-model="typeQuery"
                    placeholder="搜索类目或商品类型"
                    :disabled="locked || busy"
                    aria-label="搜索沃尔玛商品类型"
                    aria-autocomplete="list"
                    :aria-expanded="!!typeQuery.trim()"
                    @keydown.enter.prevent="visibleTypeOptions[0] && selectProductType(visibleTypeOptions[0].name)"
                    @keydown.esc="typeQuery = ''"
                  />
                  <select
                    :value="current.product_type"
                    :disabled="locked || busy"
                    aria-label="沃尔玛商品类型"
                    @change="changeType"
                  >
                    <option value="">请选择真实商品类型</option>
                    <option
                      v-if="
                        current.product_type &&
                        !typeOptions.some(/* 保留当前已填但不在筛选候选中的商品类型。 */ (t) => t.name === current!.product_type)
                      "
                      :value="current.product_type"
                    >
                      {{ current.product_type }}
                    </option>
                    <option v-for="type in typeOptions" :key="type.name" :value="type.name">
                      {{ type.category }} / {{ type.group }} / {{ type.name }}
                    </option></select
                  ><button
                    class="btn small"
                    :disabled="busy || saving || generating || !!draftConflict"
                    @click="refreshVariantFields"
                  >
                    刷新类目属性
                  </button>
                </div>
                <div v-if="typeQuery.trim()" class="product-type-matches" role="listbox" aria-label="筛选后的商品类型">
                  <button v-for="type in visibleTypeOptions" :key="type.name" type="button" role="option"
                    :aria-selected="type.name === current.product_type" :disabled="busy || generating"
                    @click="selectProductType(type.name)">
                    <strong>{{ type.name }}</strong>
                    <small>{{ type.category }} / {{ type.group }}</small>
                  </button>
                  <p v-if="!typeOptions.length">没有匹配的商品类型</p>
                  <p v-else-if="typeOptions.length > visibleTypeOptions.length">匹配 {{ typeOptions.length }} 项，仅显示前 50 项；继续输入缩小结果</p>
                </div>
                <small v-if="source?.category" class="muted">来源类目：{{ source.category }}</small>
                <small v-if="variantGroup" class="muted">变更类目将同步整组。</small>
              </div>
            </div>
            <ListingVariantGroup v-bind="groupEditorProps" :group="displayedVariantGroup" :prices-only="!variantGroup"
              :comparison="comparison" :matching="sheetMatches" @attribute="(sku, path, variant) => attributeEditor = { sku, path, variant }" v-on="groupEvents">
              <template #keepa v-if="canEdit && !reviewTarget && (variantPrices[activeSku]?.amazon || keepaProgress?.running)">
                <button v-if="keepaProgress?.running" type="button" class="keepa-fill" :disabled="keepaProgress.stop"
                  @click.stop="keepaProgress.stop = true">
                  {{ keepaProgress.stop ? '正在停止' : '停止补价' }} {{ keepaProgress.done }}/{{ keepaProgress.total }}
                </button>
                <button v-else type="button" class="keepa-fill"
                  :disabled="!keepaTargets.length || busy || saving || generating || allocatingCodes || !!draftConflict"
                  :title="keepaTargets.length ? '补齐本批缺少亚马逊价格或上架价的 SKU，含筛选外商品。回写商品库，保留已有上架价、建议零售价和库存。' : '本批没有可补价的亚马逊 SKU'"
                  @click.stop="fillKeepaPrices">Keepa 补价 · {{ keepaTargets.length }} SKU</button>
                <small class="keepa-balance" :data-level="severity"
                  title="全站共享余额。复用缓存不扣费，异常报价可能额外复核。">{{ quotaOld && quota?.observed ? '上次' : '余额' }} {{ balance }}{{ quota?.remaining != null ? ' tokens' : '' }}</small>
              </template>
              <template #scope v-if="filterActive">
                <button type="button" class="btn small" @click="showFamily = !showFamily">
                  {{ showFamily ? '只看命中' : '对照整组' }}
                </button>
              </template>
              <template #select-group v-if="!reviewTarget && groupReviewSkus.length > 1">
                <input type="checkbox" class="group-select" aria-label="全选本组符合筛选条件的 SKU"
                  title="全选本组符合筛选条件的 SKU" :checked="groupSelected.length === groupReviewSkus.length"
                  :indeterminate="groupSelected.length > 0 && groupSelected.length < groupReviewSkus.length"
                  :disabled="busy || generating || !canEdit" @change="selectReview(groupReviewSkus, $event)" />
              </template>
              <template #remove-group v-if="!reviewTarget && canEdit && doc.rows.length > 1 && displayedVariantGroup.skus.length > 1">
                <button type="button" class="remove-variant" aria-haspopup="dialog"
                  :disabled="removalBusy || !groupSelected.length" @click="previewRemoval(groupSelected)">
                  删除本组所选（{{ groupSelected.length }}）
                </button>
              </template>
              <template #selection="{ row }">
                <input type="checkbox" class="variant-select" :aria-label="'勾选 SKU ' + identityLabel(row)"
                  :checked="reviewSkuSet.has(row.platform_sku)"
                  :disabled="busy || generating || !canEdit || !eligibleSkus.has(row.platform_sku) || !matchingSkus.has(row.platform_sku)"
                  @change="selectReview([row.platform_sku], $event)" />
              </template>
              <template #status="{ row }">
                <button v-if="canEdit && doc.rows.length > 1 && canSubmitStatus(doc.results[row.platform_sku]?.status)"
                  type="button" class="remove-variant" :aria-label="'删除子变体 ' + identityLabel(row)"
                  aria-haspopup="dialog" :disabled="removalBusy" @click.stop="previewRemoval([row.platform_sku])">删除</button>
                <button v-if="requiredGaps.get(row.platform_sku)?.length" type="button" class="required-tag"
                  :disabled="busy" :title="requiredGaps.get(row.platform_sku)?.map(g => g.label).join('、')"
                  @click.stop="showMissing(row.platform_sku)">必填未填 {{ requiredGaps.get(row.platform_sku)?.length }} 项 ›</button>
                <small v-if="filterActive && matchingSkus.has(row.platform_sku)" class="variant-match">筛选命中</small>
                <small :class="{ 'seller-risk-label': flags.get(row.platform_sku)?.issues || flags.get(row.platform_sku)?.failed }">
                  {{ rowStatus(row.platform_sku) }}
                </small>
                <small v-if="!generationStale && generation?.report.rows[row.platform_sku]?.brand_warning" class="seller-risk-label">疑似原品牌，请核对</small>
                <small v-if="!generationStale && generation?.report.rows[row.platform_sku]?.title_warning" class="seller-risk-label">标题待改写</small>
                <small v-if="!generationStale && generation?.report.rows[row.platform_sku]?.copy_warning" class="muted">标题相似 · 仅提醒</small>
              </template>
              <template #source="{ row }">
                <button type="button" class="listing-sku-detail-link" :disabled="busy" aria-haspopup="dialog"
                  :aria-label="'查看商品档案 ' + identityLabel(row)" @click="detailRow = row">查看商品档案</button>
                <ListingCardSource v-if="sourceCards[row.platform_sku]" :details="sourceCards[row.platform_sku]!" :listing-id="row.listing_id" />
              </template>
            </ListingVariantGroup>
            <div id="listing-fulfillment" class="listing-field" data-listing-path="fulfillment_center_id">
              <label class="listing-field-label"
                ><span><i class="listing-required">*</i>沃尔玛发货仓</span
                ><small>Fulfillment Center</small></label
              >
              <div v-if="doc.marketplace === 'CA'" class="listing-field-control">
                <strong>加拿大站默认库存</strong>
                <small class="muted">系统自动使用该店铺的默认发货仓，无需手动选择。</small>
              </div>
              <div v-else class="listing-field-control">
                <select
                  v-model="current.fulfillment_center_id"
                  :disabled="locked || busy"
                  aria-label="沃尔玛发货仓"
                >
                  <option value="">请选择目标店铺启用的发货仓</option>
                  <option v-for="node in nodes" :key="node.id" :value="node.id">
                    {{ node.name }} · {{ node.id }}
                  </option></select
                ><small class="muted">此处为沃尔玛店铺发货仓，与供应商分仓不同。</small>
              </div>
            </div>
            <ListingSchemaField v-if="doc.marketplace === 'CA' && (!locked || current.ca_lag_days != null)"
              name="fulfillmentLagTime" path="ca_lag_days" :labels="doc.labels"
              :schema="{ title: 'Fulfillment Lag Time', type: 'integer', minimum: 0, maximum: 99,
                description: '默认 1 天，0 表示当天备好，留空则不修改平台设置。商品接收后单独同步，2 天及以上需先获沃尔玛批准。' }"
              :model-value="current.ca_lag_days" :disabled="busy || locked"
              @update:model-value="current!.ca_lag_days = typeof $event === 'number' ? $event : null" />
            <div class="listing-field" data-listing-path="identification">
              <label class="listing-field-label"
                ><span><i class="listing-required">*</i>商品编码 / 豁免</span
                ><small>EAN / GTIN / UPC</small></label
              >
              <div class="listing-field-control">
                <div class="listing-inline-controls">
                  <select
                    v-model="current.identification.mode"
                    :data-listing-path="current.identification.mode === 'exemption' ? 'identification.type' : undefined"
                    :disabled="locked"
                    aria-label="商品编码方式"
                  >
                    <option value="identifier">填写商品真实编码</option>
                    <option value="exemption">使用已获批的 GTIN 豁免</option></select
                  ><select
                    v-if="current.identification.mode === 'identifier'"
                    v-model="current.identification.type"
                    data-listing-path="identification.type"
                    :disabled="locked"
                    aria-label="商品编码类型"
                  >
                    <option>UPC</option>
                    <option>GTIN</option>
                    <option>EAN</option>
                    <option>ISBN</option>
                  </select>
                </div>
                <input
                  v-if="current.identification.mode === 'identifier'"
                  v-model="current.identification.value"
                  data-listing-path="identification.value"
                  :disabled="locked"
                  placeholder="真实编码，保留前导零"
                  aria-label="商品编码"
                /><template v-else
                  ><input
                    v-model="current.identification.submission_id"
                    data-listing-path="identification.value"
                    :disabled="locked"
                    placeholder="沃尔玛已批准的豁免申请编号"
                    aria-label="豁免申请编号"
                  /><small class="muted"
                    >校验时会查询此店铺、品牌和商品类型是否已获批，不能仅填写“已豁免”。</small
                  ></template
                >
                <div
                  v-if="current.identification.mode === 'identifier'"
                  class="identifier-pool-tools"
                >
                  <small
                    :class="doc.identifier_pool?.available ? 'muted' : 'identifier-pool-empty'"
                  >
                    编码池：共 {{ doc.identifier_pool?.total ?? 0 }} 个，本品牌可分配
                    {{ doc.identifier_pool?.available ?? 0 }} 个。
                    <template v-if="!doc.identifier_pool?.total"
                      >请先在当前服务器导入表格，本机编码池不会随 Git 同步。</template
                    >
                  </small>
                  <div class="actions">
                    <button
                      v-if="canEdit"
                      class="btn small"
                      :disabled="locked || busy"
                      @click="run(/* 在编辑器的忙碌与错误处理流程中领取编码。 */ () => assignCodes())"
                    >
                      从编码池补齐空白 EAN
                    </button>
                    <button
                      v-if="canSubmit"
                      class="btn small"
                      :disabled="locked || busy"
                      @click="codePoolOpen = true"
                    >
                      导入 EAN 编码表格
                    </button>
                  </div>
                </div>
              </div>
            </div>
            <ListingSchemaField
              v-for="key in basic.filter(
                /* 仅渲染类目支持的基础字段和固定身份字段。 */ (k) => k === 'brand' || (visibleProperties[k] && (required.includes(k) || reviewTarget)),
              )"
              :key="key"
              :name="key"
              :schema="fallbackSchema(key)"
              :labels="doc.labels"
              :model-value="current.visible[key]"
              :disabled="locked || key === 'brand'"
              :required="required.includes(key) || key === 'brand'"
              :path="'visible.' + key"
              :issues="fieldIssues(key)"
              @update:model-value="update('visible', key, $event)"
            />
            <p v-if="!priceReview && !costEdits[activeSku] && sourceVariant?.price_basis?.endsWith('_v1') && sourceVariant.price != null" class="seller-risk-label">
              当前为历史计价，可在“批量设置与同步”中按需刷新来源价格库存。
            </p>
            <p v-if="!costEdits[activeSku] && (priceReview ? priceReview.shipping_fee === null : sourceVariant && sourceVariant.price_source !== 'KEEPA_NEW' && sourceVariant.shipping_fee == null)" class="seller-risk-label">
              运费未单列，请核对来源价格及库存依据。
            </p>
            <p v-if="!priceReview && !costEdits[activeSku] && sourceVariant?.price != null && current.orderable.price != null &&
              Number(sourceVariant.price) !== Number(current.orderable.price)" class="seller-risk-label">
              当前上架价与计算售价 {{ money(sourceVariant.price) }} 不同，请核对。
            </p>
            <ListingPriceRecovery
              v-if="needsSourcePrice"
              :key="activeSku"
              ref="priceRecovery"
              :asin="sourceVariant?.asin"
              :source="source?.source"
              :multiplier="doc.basis.multiplier"
              :collection="generationRow?.source_collection || generationRow?.collection"
              :disabled="locked || busy || saving"
              @confirm="verifySourcePrice"
            />
            <template v-if="currentSpec">
              <template v-for="key in orderableKeys" :key="key">
                <CanadaTaxCodeField
                  v-if="doc.marketplace === 'CA' && key === 'productTaxCode'"
                  :key="current.platform_sku"
                  :bid="bid"
                  :model-value="current.orderable[key]"
                  :disabled="locked || busy"
                  :required="requiredOrderable.includes(key)"
                  :issues="fieldIssues(key, 'Orderable')"
                  :reason="generationRow?.fields?.['orderable.productTaxCode']?.value === current.orderable[key] ? generationRow?.fields?.['orderable.productTaxCode']?.reason : undefined"
                  @update:model-value="update('orderable', key, $event)"
                />
                <ListingSchemaField v-else
                :name="key"
                :schema="currentSpec.sections.orderable.properties![key]"
                :labels="doc.labels"
                :model-value="current.orderable[key]"
                :disabled="
                  locked || fixedOrigin(key, currentSpec.sections.orderable.properties![key])
                "
                :required="requiredOrderable.includes(key)"
                :path="'orderable.' + key"
                :issues="fieldIssues(key, 'Orderable')"
                @update:model-value="update('orderable', key, $event)"
                />
              </template>
            </template>
            <p v-else class="notice">先选择商品类型，加载该类目的价格、运输重量和原产国等要求。</p>
            <details ref="evidencePanel" class="listing-raw" @toggle="evidenceOpen = ($event.target as HTMLDetailsElement).open">
              <summary>来源价格及库存依据 · 倍率 ×{{ doc.basis.multiplier }}</summary>
              <p>商品价 {{ variantPrices[activeSku]?.sourcePrice }} ＋ {{ variantPrices[activeSku]?.feeLabel }} {{ variantPrices[activeSku]?.shippingPrice }}
                · 计算售价 {{ variantPrices[activeSku]?.calculatedPrice }}</p>
              <template v-if="evidenceOpen">
                <p v-if="detailError" role="alert">{{ detailError }}</p>
                <p v-else-if="doc.source_details_deferred && !sourceDetail" role="status">正在读取当前 SKU 的来源明细…</p>
                <pre v-else>{{ sourceDetail || sourceVariant }}</pre>
              </template>
            </details>
          </section>
          <section v-if="tab === 'basic'" id="listing-content" class="listing-form-section">
            <div class="listing-subheading image-heading">
              <h4>商品图片（{{ photos.length }}）</h4>
              <small class="muted">首张为主图，可拖动排序。</small>
              <div v-if="!locked" class="listing-image-actions">
                <label class="btn listing-image-action upload-action" :class="{ disabled: busy }">
                  <AppIcon name="Upload" />本地添加图片
                  <input
                    type="file"
                    accept="image/*"
                    multiple
                    hidden
                    :disabled="busy"
                    @change="upload"
                  />
                </label>
                <button
                  class="btn listing-image-action edit-action"
                  :disabled="busy || syncingImages"
                  @click="openVariantEditor(current.platform_sku, 'images')"
                >
                  <AppIcon name="LayoutGrid" />编辑图片
                </button>
                <button class="btn" :disabled="busy || sourceImagesLoading || syncingImages" @click="syncCurrentImages">
                  {{ syncingImages ? '正在同步图片…' : '从商品库同步图片' }}
                </button>
              </div>
              <small v-if="!locked && !photos.length && latestSourceImages.length" class="notice" role="status">
                商品库有 {{ latestSourceImages.length }} 张可用图片，可同步或手动勾选。
              </small>
              <small v-else-if="!locked" class="muted">同步将用当前 SKU 图库的前 8 张替换已选图片。</small>
            </div>
            <ListingImageDiagnostics
              :bid="bid" :sku="current.platform_sku" :revision="doc.revision"
              :preview-url="String(current.visible.mainImageUrl || '')" :disabled="busy || dirty || saving"
            />
            <div class="listing-photo-gallery" data-listing-path="visible.mainImageUrl">
              <figure
                v-for="(url, i) in photos"
                :key="url + i"
                class="listing-photo-card"
                :class="{ 'is-dragging': draggingPhotoIndex === i, 'is-drop-target': draggingPhotoIndex !== null && draggingPhotoIndex !== i }"
                :draggable="!locked"
                @dragstart="startPhotoDrag($event, i)"
                @dragover.prevent
                @drop.prevent="draggingPhotoIndex !== null && reorderPhoto(draggingPhotoIndex, i); finishPhotoDrag()"
                @dragend="finishPhotoDrag"
              >
                <button
                  class="listing-photo-zoom"
                  :aria-label="'放大图片 ' + (i + 1)"
                  @click="enlarge(url)"
                >
                  <ProductImage thumbnail :src="url" image-class="listing-product-image" />
                </button>
                <figcaption>
                  <span>{{ i === 0 ? '主图' : '附图 ' + i }}</span>
                  <template v-if="!locked">
                    <button
                      v-if="i > 0"
                      class="btn small listing-photo-make-main"
                      @click="setPhotos([url, ...photos.filter(/* 将指定图片移到首位并从原位置删除。 */ (_, j) => j !== i)])"
                    >
                      设主图
                    </button>
                    <button
                      class="icon-btn listing-photo-remove"
                      :aria-label="'删除图片 ' + (i + 1)"
                      @click="setPhotos(photos.filter(/* 只移除本次选定下标的图片。 */ (_, j) => j !== i))"
                    >
                      <AppIcon name="X" />
                    </button>
                  </template>
                </figcaption>
              </figure>
            </div>
            <div data-listing-path="visible.productSecondaryImageURL">
              <p
                v-for="issue in [
                  ...fieldIssues('mainImageUrl'),
                  ...fieldIssues('productSecondaryImageURL'),
                ]"
                :key="issue"
                class="seller-risk-label"
              >
                {{ issue }}
              </p>
            </div>
            <ListingSchemaField
              v-for="key in ['productName', 'shortDescription', 'longDescription', 'keyFeatures'].filter(
                /* 按当前类目可用性展示文案字段。 */ (k) =>
                  visibleProperties[k] ||
                  ['productName', 'shortDescription', 'keyFeatures'].includes(k),
              )"
              :key="key"
              :name="key"
              :schema="fallbackSchema(key)"
              :labels="doc.labels"
              :model-value="current.visible[key]"
              :disabled="locked"
              :required="key === 'productName' || required.includes(key)"
              :path="'visible.' + key"
              :issues="fieldIssues(key)"
              @update:model-value="update('visible', key, $event)"
            />
          </section>
          <section
            v-if="tab === 'basic'"
            id="listing-required"
            class="listing-form-section"
          >
            <p v-if="!currentSpec" class="notice">
              请先在“商品刊登资料”中选择沃尔玛商品类型并刷新类目属性。
            </p>
            <template v-else
              ><div class="listing-subheading">
                <h3>该类目必填属性</h3>
                <p>
                  单位、数值及选项均以沃尔玛当前规格为准。原产国（实质性转变）按用户规则固定为
                  China（中国），保存时自动应用，不由 AI 改写。
                </p>
              </div>
              <ListingSchemaField
                v-for="key in mandatoryKeys"
                :key="key"
                :name="key"
                :schema="visibleProperties[key]"
                :labels="doc.labels"
                :model-value="current.visible[key]"
                :disabled="busy || locked || fixedOrigin(key, visibleProperties[key])"
                :required="required.includes(key)"
                :path="'visible.' + key"
                :issues="fieldIssues(key)"
                @update:model-value="update('visible', key, $event)" />
              <template v-for="(schema, key) in currentSpec.sections" :key="key"
                ><ListingSchemaField
                  v-if="!['visible', 'orderable'].includes(String(key))"
                  :name="String(key)"
                  :schema="schema"
                  :labels="doc.labels"
                  :model-value="current.extra[key]"
                  :disabled="locked"
                  :path="'extra.' + key"
                  @update:model-value="current!.extra[key] = $event" /></template
            ></template>
          </section>
          <section v-if="tab === 'basic' && (optionalQuery || sharedAttributes.length)"
            id="listing-optional" class="listing-form-section shared-attributes" aria-label="商品选填属性">
            <header>
              <button type="button" class="shared-toggle" :aria-expanded="sharedOpen" @click="sharedOpen = !sharedOpen; optionalQuery = ''">
                {{ sharedOpen ? '收起选填项' : '查看选填项' }}（{{ sharedAttributes.length }}）
                <span v-if="sharedErrorCount" class="seller-risk-label">{{ sharedErrorCount }} 项异常</span>
              </button>
              <small v-if="displayedVariantGroup.skus.length > 1">同组共用属性，差异项可在子商品表中展开</small>
              <input v-if="sharedOpen" v-model="optionalQuery" type="search" placeholder="搜索名称或属性值" aria-label="搜索选填属性" />
            </header>
            <div v-if="sharedOpen" class="shared-values">
              <button v-for="{ field, cell } in sharedAttributes" type="button" :key="field.path"
                :data-attribute="field.path" :title="cell.text ? field.label + ' · ' + cell.text : field.label"
                :class="{ flagged: field.flagged, invalid: sheetIssues.get(activeSku)?.has(field.path.toLowerCase()) }" aria-haspopup="dialog"
                @click="attributeEditor = { sku: activeSku, path: field.path }">
                <span>{{ field.label }}</span>
                <b v-if="cell.text">{{ cell.text }}</b>
                <small v-if="field.flagged">待核对</small>
              </button>
              <span v-if="!sharedAttributes.length" class="muted">没有匹配的选填属性</span>
            </div>
          </section>
          <section v-if="tab === 'results'" class="listing-form-section listing-results">
            <div class="listing-subheading">
              <h4>沃尔玛处理结果</h4>
              <p>收到批次编号代表已接收；以逐项处理和发布状态为准。</p>
              <button v-if="canSubmit" class="btn small" :disabled="busy" @click="refreshResults()">
                刷新处理结果
              </button>
            </div>
            <table class="data-table">
              <thead>
                <tr>
                  <th>ASIN / 店铺 SKU</th>
                  <th>状态</th>
                  <th>中文原因</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in resultRows" :key="row.platform_sku">
                  <td>
                    <template v-if="asins[row.platform_sku]">ASIN {{ asins[row.platform_sku] }}<br /></template><strong>{{ row.platform_sku }}</strong>
                  </td>
                  <td :class="{ 'seller-risk-label': flags.get(row.platform_sku)?.platformFailed }">
                    {{ statusLabels[doc.results[row.platform_sku]?.status] || '尚未提交' }}
                  </td>
                  <td>
                    {{ doc.results[row.platform_sku]?.message || '填写资料并校验后可提交' }}
                    <WalmartResultReasons
                      v-if="doc.results[row.platform_sku]?.errors?.length"
                      :errors="doc.results[row.platform_sku].errors"
                    />
                    <button
                      v-if="
                        ['failed', 'rejected', 'unpublished'].includes(
                          doc.results[row.platform_sku]?.status || '',
                        )
                      "
                      class="btn small"
                      @click="
                        activeSku = row.platform_sku;
                        tab = 'basic';
                      "
                    >
                      修改此商品后重试
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
            <nav v-if="resultPages > 1" class="actions" aria-label="处理结果分页">
              <button type="button" class="btn small" :disabled="resultPage <= 1" @click="resultPage--">上一页</button>
              <span>{{ resultPage }} / {{ resultPages }}</span>
              <button type="button" class="btn small" :disabled="resultPage >= resultPages" @click="resultPage++">下一页</button>
            </nav>
            <article v-for="a in doc.attempts" :key="a.id" class="listing-attempt">
              <div>
                <strong>{{ a.feed_id ? '沃尔玛批次 ' + a.feed_id : a.state === 'queued' ? '排队待提交' : '待确认提交 ' + a.id }}</strong>
                <p>
                  {{ new Date(a.created_at).toLocaleString('zh-CN') }} · {{ a.skus.length }} 个 SKU
                  · 店铺 {{ doc.store.name }} · {{ doc.marketplace === 'CA' ? '加拿大站 · OAuth 授权' : 'Partner ' + a.partner_id }}
                </p>
                <p>{{ a.message }}</p>
                <p v-if="a.polling">
                  后台查询：{{
                    a.polling.state === 'complete'
                      ? '已结束'
                      : a.polling.state === 'repair_pending'
                        ? '正在生成修复草稿（不会自动重提）'
                        : a.polling.state === 'paused'
                          ? '已暂停，需管理员处理'
                          : '持续查询原批次'
                  }}
                  · 已查询 {{ a.polling.tries }} 次<span v-if="a.polling.state === 'pending'">
                    · 下次
                    {{ new Date(a.polling.next_at * 1000).toLocaleTimeString('zh-CN') }}</span
                  >
                </p>
                <p v-if="a.polling?.last_error" class="seller-risk-label">
                  {{ a.polling.last_error }}
                </p>
              </div>
              <button
                v-if="a.feed_id && canSubmit"
                class="btn small"
                :disabled="busy"
                @click="refreshResults(a)"
              >
                查询并同步库存
              </button>
              <div
                v-if="!a.feed_id && ['sending', 'unknown'].includes(a.state)"
                class="listing-reconcile"
              >
                <p class="seller-risk-label">
                  结果未知，不能直接重提。请在沃尔玛卖家中心核对本次 SKU 清单，并关联原批次编号。
                </p>
                <input
                  v-model="reconcileIds[a.id]"
                  placeholder="原沃尔玛 Feed ID"
                  :aria-label="'关联批次 ' + a.id"
                /><button
                  v-if="canSubmit"
                  class="btn small"
                  :disabled="busy || !reconcileIds[a.id]"
                  @click="reconcile(a)"
                >
                  核验并关联原批次
                </button>
              </div>
            </article>
            <p v-if="!doc.attempts.length" class="muted">尚未向沃尔玛提交任何商品。</p>
          </section>
          <details class="listing-raw">
            <summary>查看本 SKU 完整资料 JSON</summary>
            <pre>{{ current }}</pre>
          </details>
        </main>
      </div>
      <footer v-if="reviewTarget" class="review-actions">
        <span role="status">{{ error || (busy ? '处理中…' : dirty ? '有未保存的修改' : '') }}</span>
        <button class="btn" :disabled="busy || saving" @click="dismissReview">{{ dirty ? '放弃未保存修改' : '返回结果' }}</button>
        <button class="btn primary" :disabled="busy || saving || locked" @click="saveReview">保存并复核</button>
      </footer>
      <footer v-else class="listing-action-bar">
        <div v-if="validationStage || (error && !draftConflict) || (message && message !== '资料已保存') || canShowValidationFailure" class="listing-action-feedback" role="status">
          <span v-if="validationStage">{{ validationStage }}</span>
          <template v-else>
            <span v-if="error && !draftConflict" class="seller-risk-label">{{ error }}
              <button v-if="dirty" class="btn small" :disabled="saving || busy" @click="run(save)">重试保存</button>
            </span>
            <span v-if="message && message !== '资料已保存'">{{ message }}</span>
            <button v-if="canShowValidationFailure" type="button" class="btn small" @click="showValidationFailure">查看未通过商品</button>
          </template>
        </div>
        <span class="listing-save-state" role="status">{{ saving ? '正在保存…' : dirty ? '有未保存修改' : '资料已保存' }}</span>
        <div v-if="canSubmit && validSkus.length" class="listing-selection">
          <label
            ><input
              type="checkbox"
              :checked="validSkus.length > 0 && selectedValid.length === validSkus.length"
              :disabled="dirty || !validSkus.length"
              @change="selected = ($event.target as HTMLInputElement).checked ? [...validSkus] : []"
            />全选可提交的 {{ validSkus.length }} 个 SKU</label
          >
          <details v-if="validSkus.length">
            <summary>调整提交范围</summary>
            <label
              v-for="row in eligible.filter(/* 按当前完整校验过滤可用于提交选择的商品。 */ (r) => validSkus.includes(r.platform_sku))"
              :key="row.platform_sku"
              ><input type="checkbox" :checked="selected.includes(row.platform_sku)" @change="toggleSubmission(row.platform_sku, $event)" />{{
                identityLabel(row)
              }}
              <template v-if="asins[row.platform_sku]"> · {{ row.platform_sku }}</template></label
            >
          </details>
        </div>
        <div class="actions">
          <button
            v-if="canEdit"
            class="btn"
            :disabled="busy || saving || generating || !dirty"
            @click="run(save)"
          >
            保存资料
          </button>
          <button v-if="canEdit && reviewSkus.length && aiReady && !generating && !canStartAI" class="btn"
            @click="root?.querySelector('#listing-models')?.scrollIntoView({ block: 'center' })">先选择填充模型</button>
          <button v-else-if="canEdit" type="button" class="btn" :disabled="busy || generating || !canStartAI || !reviewSkus.length"
            @click="fillAI(reviewSkus)">AI 填充选中（{{ reviewSkus.length }}）</button>
          <button
            v-if="canEdit"
            class="btn"
            :disabled="busy || saving || generating || !reviewSkus.length"
            @click="validate"
          >
            {{ validationStage ? '正在校验…' : `校验选中（${reviewSkus.length}）` }}</button
          ><button
            v-if="canSubmit"
            class="btn primary"
            :disabled="
              busy || saving || generating || dirty || !selectedValid.length || !doc.validation.id
            "
            @click="openSubmit"
          >
            提交沃尔玛（{{ selectedValid.length }}）
          </button>
        </div>
      </footer>
      <dialog
        ref="zoomDialog"
        class="listing-image-dialog"
        @click="$event.target === zoomDialog && zoomDialog?.close()"
      >
        <button class="icon-btn" aria-label="关闭大图" @click="zoomDialog?.close()">
          <AppIcon name="X" />
        </button>
        <ProductImage :src="zoomUrl" image-class="listing-full-image" />
      </dialog>
      <ListingAttributeDialog v-if="attributeEditor && attributeRow && attributeField" :bid="bid"
        :key="attributeEditor.sku + ':' + attributeEditor.path" :row="attributeRow" :field="attributeField"
        :asin="asins[attributeRow.platform_sku]" :canada="doc.marketplace === 'CA'" :labels="doc.labels"
        :readonly="attributeReadOnly" @close="attributeEditor = undefined" @apply="applyAttribute" />
      <ListingVariantDialog
        v-if="variantEditor && editorRow"
        :key="variantEditor.sku + ':' + variantEditor.field"
        :bid="props.bid"
        :row="editorRow"
        :field="variantEditor.field"
        :schema="specs[editorRow.product_type]?.sections.visible?.properties?.[variantEditor.field]"
        :asin="asins[editorRow.platform_sku] || ''"
        :source-images="editorRow === current ? latestSourceImages : []"
        :readonly="editorReadOnly"
        @zoom="enlarge"
        @close="variantEditor = undefined"
        @apply="applyVariantEdit"
      />
      <dialog ref="removalDialog" class="listing-confirm-dialog removal-dialog" aria-labelledby="remove-title"
        @close="removal = undefined">
        <template v-if="removal">
          <h3 id="remove-title">从本批次删除 {{ removal.skus.length }} 个 SKU？</h3>
          <p>{{ doc.store.name }} · 只移出当前预上架批次，商品库原商品保留。删除后需重新校验。</p>
          <div class="removal-list">
            <table>
              <thead><tr><th>平台 SKU</th><th>ASIN</th><th>状态</th></tr></thead>
              <tbody>
                <tr v-for="sku in removal.skus" :key="sku">
                  <td>{{ sku }}</td><td>{{ asins[sku] || '—' }}</td>
                  <td v-if="!canSubmitStatus(doc.results[sku]?.status)" class="seller-risk-label">不可删除 · {{ rowStatus(sku) }}</td>
                  <td v-else>待删除</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="removalProblem" role="alert" class="seller-risk-label">{{ removalProblem }}</p>
          <div class="actions">
            <button type="button" class="btn" autofocus @click="removalDialog?.close()">取消</button>
            <button type="button" class="btn danger" :disabled="removalBusy || !!removalProblem" @click="removeSkus">
              确认删除 {{ removal.skus.length }} 个 SKU
            </button>
          </div>
        </template>
      </dialog>
      <dialog
        ref="confirmDialog"
        class="listing-confirm-dialog"
        @cancel="busy ? $event.preventDefault() : undefined"
      >
        <div class="listing-confirm-header">
          <h3>确认正式提交沃尔玛</h3>
          <button
            class="icon-btn"
            aria-label="关闭"
            :disabled="busy"
            @click="confirmDialog?.close()"
          >
            <AppIcon name="X" />
          </button>
        </div>
        <p>
          以下商品将提交至 <strong>{{ doc.store.name }}</strong
          >，<strong>{{ doc.marketplace === 'CA' ? '加拿大站 · CAD' : 'Partner ID ' + doc.validation.partner_id }}</strong>。
        </p>
        <table class="data-table">
          <thead>
            <tr>
              <th>店铺 SKU</th>
              <th>商品</th>
              <th>售价</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in doc.rows.filter(/* 仅展示本次准备实际提交的草稿行。 */ (r) => selectedValid.includes(r.platform_sku))"
              :key="row.platform_sku"
            >
              <td>{{ row.platform_sku }}</td>
              <td>{{ plain(String(row.visible.productName || '')) }}</td>
              <td>{{ money(String(row.orderable.price || '')) }}</td>
            </tr>
          </tbody>
        </table>
        <p class="subtitle">提交后请查询逐项结果。处理中的商品不能再次提交。</p>
        <div class="actions">
          <button class="btn" :disabled="busy" @click="confirmDialog?.close()">返回检查</button
          ><button
            class="btn primary"
            :disabled="busy || !validationCurrent || !selectedValid.length"
            @click="submit"
          >
            {{ busy ? '正在提交…' : `正式提交 ${selectedValid.length} 个 SKU` }}
          </button>
        </div>
      </dialog>
    </template>
    <ListingProductDetails
      :bid="props.bid"
      v-if="detailRow"
      :listing-id="detailRow.listing_id"
      :row="doc?.rows.find(/* 按最新草稿刷新商品档案窗口对应的 SKU。 */ (row) => row.platform_sku === detailRow?.platform_sku) || detailRow"
      :asin="asins[detailRow.platform_sku] || ''"
      @close="detailRow = undefined"
    />
    <ListingPreparationSettings
      v-if="codePoolOpen"
      @imported="importedCodes += $event"
      @close="closeCodePool"
    />
  </div>
</template>

<style scoped>
.preview-change-badge {
  display: inline-block;
  padding: 3px 7px;
  border-radius: 5px;
  background: #fff3d6;
  color: #81540a;
  font-size: 12px;
}
.sku-filters { margin-bottom: 8px; background: #fff; border: 1px solid #d2deea; border-radius: 7px; font-size: 13px; }
.sku-filters summary { padding: 10px; color: #294c69; cursor: pointer; font-weight: 600; }
.filter-header, .filter-options label { display: flex; align-items: center; padding: 6px 9px; gap: 6px; }
.filter-header { border-block: 1px solid #e7eef4; color: #65788d; justify-content: space-between; }
.filter-options { max-height: min(44vh, 340px); overflow-y: auto; }
.filter-options label { cursor: pointer; }
.filter-options label:hover, .filter-options label:has(:checked) { background: #edf5fc; }
.remove-variant { display:block; margin:4px 0; padding:2px 7px; font-size:12px; color:#b42318;
  border:1px solid #f6c7c3; background:#fff; border-radius:5px; cursor:pointer; }
.remove-variant:hover:not(:disabled) { background:#fef3f2; border-color:#d92d20; }
.remove-variant:disabled { opacity:.5; cursor:default; }
.remove-batch { width:100%; padding:6px; font-size:13px; }
.group-select { display:block; width:17px; height:17px; margin:8px auto 0; accent-color:#2b9060; }
.removal-dialog { width:min(540px, 92vw); }
.removal-list { max-height:40vh; overflow:auto; margin-bottom:18px; border:1px solid #e1e6eb; border-radius:6px; }
.removal-list table { width:100%; border-spacing:0; font-size:13px; text-align:left; }
.removal-list :is(th, td) { padding:8px; overflow-wrap:anywhere; }
.removal-list th { position:sticky; top:0; background:#f5f7fa; }
.removal-list td { border-top:1px solid #e1e6eb; }
.filter-options span { margin-left: auto; font-variant-numeric: tabular-nums; }
.active-filters { display: flex; flex-wrap: wrap; gap: 4px; margin: 6px 0; }
.active-filters button, .filter-header button { background: #e4eef9; color: #315c89; font-size: 12px; border-radius: 4px; border: 0; padding: 4px 6px; }
.listing-product-heading .store-history { margin: 0; padding: 0; border: 0; background: none; min-height: 0; }
.listing-product-heading .store-history:has(details[open]) { flex-basis: 100%; }
.image-heading { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 14px; }
.image-heading h4 { margin: 0; }
.listing-model-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
}
.listing-model-actions :deep(.model-picker) { margin-right: auto; }
.category-controls input { flex: 1 1 180px; }
.category-controls select { flex: 2 1 280px; }
.product-type-matches {
  display: grid;
  gap: 2px;
  max-height: 280px;
  overflow: auto;
  padding: 4px;
  border: 1px solid #d4dee6;
  border-radius: 8px;
  background: #fff;
}
.product-type-matches button {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 12px;
  width: 100%;
  padding: 8px 10px;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: #294051;
  text-align: left;
  cursor: pointer;
}
.product-type-matches button:hover,
.product-type-matches button[aria-selected='true'] { background: #edf4f9; }
.product-type-matches button:disabled { color: #7d8b99; cursor: default; }
.product-type-matches small { color: #718194; }
.product-type-matches p { margin: 6px 10px; color: #718194; font-size: 13px; }
.keepa-fill {
  display: block;
  margin-top: 4px;
  border: 1px solid #a5c6ed;
  border-radius: 6px;
  padding: 4px 6px;
  font-size: 12px;
  color: #174b91;
  background: #eaf3ff;
  cursor: pointer;
}
.keepa-fill:enabled:hover { background: #d4e7ff; }
.keepa-balance { display:block; margin-top:4px; color:#64748b; font-size:11px; font-weight:500; font-variant-numeric:tabular-nums; }
.keepa-balance[data-level="ok"] { color:#0b7669; }
.keepa-balance[data-level="low"] { color:#a8620a; }
.keepa-balance[data-level="empty"] { color:#b8333f; }
.keepa-fill:disabled { opacity: .6; cursor: default; }
.keepa-feedback { margin: 8px 0; font-size: 13px; color: #23466f; }
.keepa-feedback details { max-height: 180px; overflow: auto; color: #9c3d14; }
.keepa-feedback summary { cursor: pointer; }
.batch-lag { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 16px; margin: 12px 0; font-size: 13px; }
.batch-lag label { display: flex; align-items: center; gap: 8px; font-weight: 600; }
.batch-lag input { width: 76px; padding: 7px 10px; border: 1px solid #cbdbe7; border-radius: 8px; }
.batch-lag [role=status] { color: #16624f; }
.batch-lag p { margin: 0; order: 1; font-size: 12px; }
.batch-tools .batch-lag input[type="number"] { width: 95px; padding: 6px 8px; }
.focused-field { padding: 18px; }
.review-editing .listing-workspace { display: block; border: 0; border-radius: 0; }
.review-actions { position: sticky; bottom: 0; z-index: 3; background: white; padding: 12px 16px; border-top: 1px solid var(--line); display: flex; gap: 10px; align-items: center; justify-content: flex-end; }
.review-actions span { margin-right: auto; color: var(--muted); font-size: 13px; }

.identifier-pool-tools {
  display: grid;
  gap: 8px;
  margin-top: 10px;
}
.identifier-pool-empty {
  color: #ab5b36;
}
</style>

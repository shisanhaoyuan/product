<script setup lang="ts">
// 按条件查询批次并维护勾选集合，批量生成、校验等操作须从当前选择取得目标。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute } from 'vue-router';
import { prelistingApi, type BatchSkuProgress, type BatchSummary } from '../api/prelisting';
import type { BatchPage, PrelistingPreview as PreviewData, ListingStore } from '../api/types';
import { errorMessage } from '../utils/display';
import PrelistingPreview from '../components/PrelistingPreview.vue';
import BatchReviewIssues from '../components/BatchReviewIssues.vue';
import WalmartListingEditor from '../components/WalmartListingEditor.vue';
import ListingModelPicker from '../components/ListingModelPicker.vue';
import FilterSelect from '../components/FilterSelect.vue';
import BatchGenerationProgressCell from '../components/BatchGenerationProgressCell.vue';
import AppIcon from '../components/AppIcon.vue';
import DateTimeRangeFilter from '../components/DateTimeRangeFilter.vue';
import { dateTimeRangeQuery } from '../utils/dateTimeRange';
import { publishingApi, type AIChannel, type AIConfiguration } from '../api/publishing';
import {
  activeGeneration,
  forEachBatch,
  generationResult,
  resumeBatchSources,
  runBatchPreparation,
  validationResult,
} from '../utils/batchPreparation';
import type { BatchPreparationResult } from '../utils/batchPreparation';
const route = useRoute();
// 所有已登录成员都拥有完整操作权限。
const canEdit = computed(() => true);
const data = ref<BatchPage>(),
  batch = ref<BatchSummary>(),
  loading = ref(false),
  busy = ref(false),
  error = ref(''),
  message = ref(''),
  page = ref(1);
const labels = { draft: '上架准备中', confirmed: '已确认', cancelled: '已取消' };
const status = ref(''),
  storeId = ref(''),
  query = ref(''),
  createdStart = ref(''),
  createdEnd = ref(''),
  trash = ref(false);
const stores = ref<ListingStore[]>([]),
  selected = ref<string[]>([]);
const bulkDialog = ref<HTMLDialogElement>();
const bulkMode = ref<'delete' | 'restore'>('delete');
const bulkIds = ref<string[]>([]);
const aiConfig = ref<AIConfiguration>();
const bulkChannel = ref<AIChannel>();
const aiModelsError = ref(false);
const canBulkGenerate = computed(() => aiConfig.value?.channels?.length
  ? aiConfig.value.channels.some(option => option.channel === bulkChannel.value && option.configured)
  : !!aiConfig.value?.ai.configured);

async function loadAIModels(signal?: AbortSignal) {
  aiModelsError.value = false;
  try {
    const configuration = await publishingApi.aiModels(signal);
    if (live && !signal?.aborted) aiConfig.value = configuration;
  } catch {
    if (live && !signal?.aborted) aiModelsError.value = true;
  }
}
// 从本页结果提取可选批次 ID。
const selectable = computed(() => data.value?.items.map(/* 提取本页可选择的批次 ID。 */ (row) => row.id) || []);
// 核对本页批次是否全部选中。
const allSelected = computed(
  () => !!selectable.value.length && selectable.value.every(/* 所有本页 ID 都已选中时标记全选。 */ (id) => selected.value.includes(id)),
);
// 区分部分勾选与全选。
const partlySelected = computed(() => !!selected.value.length && !allSelected.value);
const bulkRunning = ref(false),
  preparationMode = ref<'generate' | 'validate'>('generate'),
  preparationResults = ref<BatchPreparationResult[]>([]);
const preparationNames = ref<Record<string, string>>({});
const preparationLabels: Record<BatchPreparationResult['state'], string> = {
  waiting: '等待开始',
  starting: '处理中',
  awaiting_sources: '等待采集',
  queued: '已排队',
  running: 'AI 生成中',
  complete: '已完成',
  review: '需要修正',
  failed: '未完成',
  skipped: '未执行',
};
let preparationController: AbortController | undefined;
let preparationTimer: ReturnType<typeof setTimeout> | undefined;
let pollingPreparation = false;
let live = true;
const viewReads = new AbortController();
/** 将单批次的异步准备结果合入当前列表。 */
function updatePreparation(result: BatchPreparationResult) {
  if (!live) return;
  preparationResults.value = preparationResults.value.map(/* 只替换同 ID 批次的准备状态。 */ (row) =>
    row.id === result.id ? result : row,
  );
  if (activeGeneration(result.state) && !preparationTimer && !pollingPreparation)
    preparationTimer = setTimeout(/* 安排下一次批次准备轮询。 */ () => void pollPreparation(), 2500);
}
/** 定时获取所关注批次的准备状态并更新对应行。 */
async function pollPreparation() {
  if (pollingPreparation || !live) return;
  pollingPreparation = true;
  clearTimeout(preparationTimer);
  preparationTimer = undefined;
  const controller = preparationController;
  const sources: Parameters<typeof resumeBatchSources>[0] = [];
  try {
    await forEachBatch(
      preparationResults.value.filter(/* 筛出生成状态仍活跃的批次。 */ (row) => activeGeneration(row.state)),
      // 按并发额度逐批获取服务端最新生成记录。
      async (row) => {
        try {
          if (!live) return;
          const value = await publishingApi.generation(row.id, viewReads.signal, '');
          if (
            !live ||
            !preparationResults.value.some(
              // 确认回报仍匹配当前批次和任务 ID。
              (current) => current.id === row.id && current.jobId === row.jobId,
            )
          )
            return;
          if (value.job && value.job.id === row.jobId) {
            if (value.job.state === 'awaiting_sources' && value.job.report.source_mode === 'shared' &&
                !value.job.report.source_busy && controller && !controller.signal.aborted) {
              // 原来的串行采集仍在使用本机浏览器，留到下轮接手。
              if (bulkRunning.value) return;
              sources.push({ id: row.id, job: value.job });
            }
            updatePreparation(generationResult(row.id, value.job));
          } else
            updatePreparation({
              ...row,
              state: 'failed',
              message: '生成任务已变化，请打开批次查看最新结果',
            });
        } catch (error) {
          if (
            live &&
            preparationResults.value.some(
              // 错误反馈同样须属于原任务。
              (current) => current.id === row.id && current.jobId === row.jobId,
            )
          )
            updatePreparation({
              ...row,
              state: 'failed',
              message: `进度查询未完成：${errorMessage(error)}；可打开批次查看`,
            });
        }
      },
    );
    if (sources.length && live && controller && controller === preparationController && !controller.signal.aborted) {
      bulkRunning.value = true;
      try {
        await resumeBatchSources(sources, controller.signal, updatePreparation);
      } finally {
        bulkRunning.value = false;
      }
    }
  } finally {
    pollingPreparation = false;
  }
  if (live && preparationResults.value.some(/* 判断是否还有生成任务需要继续轮询。 */ (row) => activeGeneration(row.state)))
    preparationTimer = setTimeout(/* 活跃任务在下一间隔继续查询。 */ () => void pollPreparation(), 2500);
}
// 批量生成与批量审核从同一勾选集合取数，再按操作模式选择接口。
/** 将当前勾选批次交给生成或审核流程，保留分批进度。 */
async function prepareSelected(mode: 'generate' | 'validate') {
  if (busy.value || bulkRunning.value || !selected.value.length || (mode === 'generate' && !canBulkGenerate.value)) return;
  clearTimeout(preparationTimer);
  preparationTimer = undefined;
  preparationController?.abort();
  const current = new AbortController();
  preparationController = current;
  const ids = [...selected.value];
  preparationMode.value = mode;
  preparationNames.value = Object.fromEntries(
    (data.value?.items || []).map(/* 按批次关联店铺及品牌以供进度展示。 */ (row) => [row.id, `${row.store} / ${row.brand}`]),
  );
  preparationResults.value = ids.map(/* 为所选批次建立等待中的初始进度。 */ (id) => ({ id, state: 'waiting', message: '等待开始' }));
  bulkRunning.value = true;
  error.value = '';
  message.value = '';
  try {
    await runBatchPreparation(ids, mode, current.signal, updatePreparation, mode === 'generate' ? bulkChannel.value : undefined);
  } finally {
    if (live) {
      bulkRunning.value = false;
      if (mode === 'generate') void pollPreparation();
    }
  }
}
const fillingStock = ref(false);
const stockQuantities = ref<Record<string, string | number>>({});

/** 保存本批自定义库存后按新修订重新审核，单独反馈已保存但复核未完成的情况。 */
async function fillMissingStock(result: BatchPreparationResult) {
  const scope = result.stockFill;
  const value = stockQuantities.value[result.id];
  const quantity = Number(value);
  if (!scope || bulkRunning.value || busy.value || value == null || value === '' ||
      !Number.isInteger(quantity) || quantity < 0 || quantity > 999999999) return;
  bulkRunning.value = true;
  fillingStock.value = true;
  let updated: number | undefined;
  updatePreparation({ id: result.id, state: 'starting', message: '正在保存上架库存…' });
  try {
    const saved = await publishingApi.fillMissingStock(result.id, scope.revision, scope.validationId, quantity);
    updated = saved.updated;
    updatePreparation({ id: result.id, state: 'starting', message: '库存已保存，正在重新审核…' });
    const doc = await publishingApi.validate(result.id, saved.revision);
    const checked = validationResult(result.id, doc);
    updatePreparation({ ...checked, message: `已为 ${updated} 个 SKU 填写库存 ${quantity}。${checked.message}` });
  } catch (e) {
    const message = updated === undefined ? '请重新审核本批次以确认当前库存。' : `已保存 ${updated} 个 SKU 的库存，请重新审核。`;
    updatePreparation({ id: result.id, state: 'failed', message: message + errorMessage(e) });
  } finally {
    bulkRunning.value = false;
    fillingStock.value = false;
  }
}
/** 切换指定批次是否在本次操作集合内。 */
function toggle(id: string) {
  selected.value = selected.value.includes(id)
    ? selected.value.filter(/* 取消某批勾选时保留其余 ID。 */ (value) => value !== id)
    : [...selected.value, id];
}
/** 切换当前页可操作批次的选中状态。 */
function togglePage() {
  selected.value = allSelected.value ? [] : [...selectable.value];
}
/** 记录待批量处理的批次并打开确认弹窗。 */
function confirmBulk(ids = selected.value) {
  if (busy.value || bulkRunning.value || !ids.length) return;
  bulkIds.value = [...ids];
  bulkMode.value = trash.value ? 'restore' : 'delete';
  bulkDialog.value?.showModal();
}
/** 对已确认的批次集合办理删除或恢复并刷新列表。 */
async function bulkAction() {
  if (busy.value || !bulkIds.value.length) return;
  busy.value = true;
  error.value = '';
  try {
    const result = await prelistingApi.bulkAction([...bulkIds.value], bulkMode.value);
    bulkDialog.value?.close();
    if (bulkMode.value === 'delete')
      preparationResults.value = preparationResults.value.filter(
        // 排除本次批量清理已处理的记录。
        (row) => !bulkIds.value.includes(row.id),
      );
    await load();
    message.value =
      bulkMode.value === 'delete'
        ? `已删除 ${result.changed} 条记录，可在回收站恢复。`
        : `已恢复 ${result.changed} 条记录，批次仍为已取消，不会重新上架。`;
  } catch (e) {
    error.value = errorMessage(e);
    bulkDialog.value?.close();
  } finally {
    busy.value = false;
  }
}
// 识别需要兼容处理的旧版 SKU 批次。
const legacySkuBatch = computed(
  () =>
    !!batch.value &&
    !['my_store_random6_v1', 'my_store_random6_v2'].includes(batch.value.preview.sku_rule || ''),
);
// 判断当前草稿是否需要升级旧 SKU 格式。
const needsMixedSku = computed(
  () => batch.value?.status === 'draft' && batch.value.preview.sku_rule === 'my_store_random6_v1',
);
let controller: AbortController | undefined;
const previewOpen = ref(false);
const originalPreview = ref<PreviewData>();
const previewError = ref('');
const previewLoading = ref(false);
async function showPreview(open: boolean) {
  previewOpen.value = open;
  const current = batch.value;
  const signal = controller?.signal;
  if (!open || !current || !signal || originalPreview.value || previewLoading.value) return;
  previewLoading.value = true;
  previewError.value = '';
  try {
    const result = await prelistingApi.batch(current.id, signal);
    if (current === batch.value && !signal.aborted) originalPreview.value = result.preview;
  } catch (cause) {
    if (current === batch.value && !signal.aborted) previewError.value = errorMessage(cause);
  } finally {
    if (!signal.aborted) previewLoading.value = false;
  }
}
const pageProgress = ref<Record<string, BatchSkuProgress>>();
const progressUnavailable = ref(false);
let progressTimer: ReturnType<typeof setTimeout> | undefined;
let progressRequest: AbortSignal | undefined;

/** 仅轮询当前可见批次的计数；沿用列表请求的取消信号，翻页后丢弃旧响应。 */
async function pollPageProgress(ids: string[], signal: AbortSignal) {
  if (!ids.length || signal.aborted || trash.value || document.hidden || progressRequest === signal) return;
  progressRequest = signal;
  try {
    const result = await prelistingApi.generationProgress(ids, signal);
    if (signal.aborted) return;
    pageProgress.value = result;
    progressUnavailable.value = false;
  } catch {
    if (!signal.aborted) progressUnavailable.value = true;
  } finally {
    if (progressRequest === signal) progressRequest = undefined;
    if (!signal.aborted && !trash.value && !document.hidden) {
      // 活跃任务及时更新；空闲列表降低频率，后台标签不持续占用数据库。
      const active = bulkRunning.value || Object.values(pageProgress.value || {}).some(
        row => row.generation && ['awaiting_sources', 'queued', 'running'].includes(row.generation.state),
      );
      const delay = (progressUnavailable.value ? 15000 : active ? 4500 : 30000) + Math.random() * 1000;
      progressTimer = setTimeout(() => void pollPageProgress(ids, signal), delay);
    }
  }
}
function resumePageProgress() {
  clearTimeout(progressTimer);
  if (!document.hidden && !loading.value && !route.params.id && controller) {
    void pollPageProgress(data.value?.items.map(item => item.id) || [], controller.signal);
  }
}
/** 按当前筛选、时间范围及页码读取预上架列表。 */
async function load() {
  if (!live) return;
  controller?.abort();
  clearTimeout(progressTimer);
  pageProgress.value = undefined;
  progressUnavailable.value = false;
  const current = new AbortController();
  controller = current;
  loading.value = true;
  error.value = '';
  previewOpen.value = false;
  originalPreview.value = undefined;
  previewError.value = '';
  previewLoading.value = false;
  batch.value = undefined;
  message.value = '';
  selected.value = [];
  try {
    if (typeof route.params.id === 'string') {
      const result = await prelistingApi.summary(route.params.id, current.signal);
      if (!current.signal.aborted) batch.value = result;
    } else {
      if (!trash.value && !aiConfig.value) void loadAIModels(current.signal);
      const result = await prelistingApi.batches(page.value, current.signal, {
        status: status.value,
        store_id: storeId.value || '0',
        q: query.value.trim(),
        trash: String(trash.value),
        ...dateTimeRangeQuery(createdStart.value, createdEnd.value),
      });
      const lastPage = Math.max(1, Math.ceil(result.total / result.page_size));
      if (!current.signal.aborted && page.value > lastPage) {
        page.value = lastPage;
        await load();
        return;
      }
      if (!current.signal.aborted) {
        data.value = result;
        void pollPageProgress(result.items.map(item => item.id), current.signal);
      }
    }
  } catch (e) {
    if (!current.signal.aborted) error.value = errorMessage(e);
  } finally {
    if (!current.signal.aborted) loading.value = false;
  }
}
/** 对当前批次执行确认或升级 SKU 等动作，显示服务端结果。 */
async function act(action: 'confirm' | 'upgrade_skus') {
  if (!batch.value || busy.value) return;
  busy.value = true;
  error.value = '';
  message.value = '';
  try {
    const updated = await prelistingApi.action(batch.value.id, action);
    if (batch.value?.id !== updated.id) return;
    batch.value = updated;
    originalPreview.value = updated.preview;
    message.value =
      action === 'upgrade_skus'
        ? '目标 SKU 已升级为字母和数字混合尾码。'
        : '批次已确认。请在商品刊登资料中校验并提交沃尔玛。';
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
/** 在当前筛选条件下切换页码并重读列表。 */
function next(offset: number) {
  page.value += offset;
  void load();
}
watch(
  // 同时监听预上架路径和查询参数。
  () => route.fullPath,
  // 从列表进入本批详情仍在同一视图内，保留已经启动的批量采集。
  () => {
    page.value = 1;
    void load();
  },
  { immediate: true },
);
watch([status, storeId, trash, createdStart, createdEnd], /* 筛选变化后从第一页重取。 */ () => {
  page.value = 1;
  void load();
});
let searchTimer: ReturnType<typeof setTimeout> | undefined;
watch(query, /* 合并连续输入的搜索请求。 */ () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(/* 搜索文字稳定后回到第一页加载。 */ () => {
    page.value = 1;
    void load();
  }, 250);
});
// 打开页面后获取目标店铺列表。
onMounted(async () => {
  document.addEventListener('visibilitychange', resumePageProgress);
  try {
    stores.value = await prelistingApi.stores(viewReads.signal);
  } catch (e) {
    if (live) error.value = errorMessage(e);
  }
});
// 离开时取消批量准备、轮询及列表请求。
onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', resumePageProgress);
  live = false;
  viewReads.abort();
  preparationController?.abort();
  clearTimeout(preparationTimer);
  controller?.abort();
  clearTimeout(progressTimer);
  clearTimeout(searchTimer);
});
</script>
<template>
  <div v-if="!route.params.id" class="page-heading">
    <div>
      <p class="eyebrow">LISTING / 上架准备</p>
      <h1>预上架批次</h1>
    </div>
    <div class="actions">
      <RouterLink class="btn" to="/walmart-review">沃尔玛审核进度</RouterLink>
      <RouterLink class="btn" to="/giga-products">选择云仓商品</RouterLink>
      <RouterLink class="btn primary" to="/products">选择亚马逊商品</RouterLink>
    </div>
  </div>
  <p v-if="!route.params.id" class="notice notice-space">
    打开批次后填写刊登资料，按“校验上架资料 → 提交沃尔玛 →
    查看处理结果”完成上架。提交后移至审核进度，失败时返回并标记“审核失败”。正式提交仅限管理员。
  </p>
  <div v-if="!route.params.id" class="batch-filters">
    <FilterSelect
      v-model="status"
      label="批次状态"
      :options="[
        { value: '', label: '全部状态' },
        { value: 'unsubmitted', label: '尚有未提交商品' },
        { value: 'processing', label: '排队 / 平台处理中' },
        { value: 'awaiting_publication', label: '已接收待发布 / 库存待核验' },
        { value: 'unknown', label: '结果待确认' },
        { value: 'published', label: '全部已发布' },
        { value: 'draft', label: '上架准备中' },
        { value: 'confirmed', label: '已确认' },
        { value: 'cancelled', label: '已取消' },
        { value: 'review_failed', label: '审核失败' },
      ]"
    />
    <FilterSelect
      v-model="storeId"
      label="目标店铺"
      :options="[
        { value: '', label: '全部店铺' },
        ...stores.map(/* 将可管理店铺转换为按 ID 筛选的选项。 */ (store) => ({ value: String(store.id), label: store.name })),
      ]"
    />
    <div class="batch-search">
      <AppIcon name="Search" />
      <input
        v-model="query"
        type="search"
        aria-label="搜索 SKU、ASIN、商品、批次、店铺或品牌"
        placeholder="搜索 SKU、ASIN、商品、批次、店铺或品牌"
      />
      <button
        v-if="query"
        type="button"
        class="batch-search-clear"
        aria-label="清空批次搜索"
        @click="query = ''"
      >
        <AppIcon name="X" />
      </button>
    </div>
    <DateTimeRangeFilter
      class="batch-time-filter"
      :start="createdStart"
      :end="createdEnd"
      @apply="
        /* 一次应用创建时间的两个边界。 */ (start, end) => {
          createdStart = start;
          createdEnd = end;
        }
      "
    />
    <button class="btn" :disabled="busy" @click="trash = !trash">
      {{ trash ? '返回批次列表' : '回收站' }}
    </button>
  </div>
  <p v-if="message" role="status" class="notice notice-space">{{ message }}</p>
  <div v-if="error" role="alert" class="error-box">
    {{ error }}<button class="btn small" @click="load">刷新</button>
  </div>
  <div v-if="loading" class="loading">正在加载批次…</div>
  <section v-else-if="batch" class="section">
    <div class="prelisting-detail-meta">
      <div>
        <h1>商品刊登资料</h1>
        <p>
          {{ batch.deleted_at ? '已移入回收站 · ' : ''
          }}{{ batch.status === 'cancelled' ? '已取消 · ' : '' }}批次 {{ batch.id }} ·
          {{ new Date(batch.created_at).toLocaleString('zh-CN') }}
        </p>
      </div>
      <RouterLink class="btn small" to="/prelisting">返回批次列表</RouterLink>
    </div>
    <div class="section-body">
      <p v-if="legacySkuBatch" class="notice notice-space" role="status">
        此批次未按新规则分配目标店铺 SKU。请先在店铺管理中设置目标店铺唯一的两位编码，
        再删除此批次并重新创建。新 SKU 由四位店铺前缀和六位随机字母数字组成。
        <RouterLink to="/listing-stores">前往店铺管理</RouterLink>
      </p>
      <p v-if="needsMixedSku" class="notice notice-space" role="status">
        此批次使用旧版数字尾码，可升级为六位大写字母和数字混合尾码。
        <button v-if="canEdit" class="btn small" :disabled="busy" @click="act('upgrade_skus')">
          升级 SKU
        </button>
      </p>
      <WalmartListingEditor
        v-if="batch.status !== 'cancelled' && !legacySkuBatch && !needsMixedSku"
        :key="batch.id"
        :bid="batch.id"
      />
      <details class="listing-original-preview" @toggle="showPreview(($event.currentTarget as HTMLDetailsElement).open)">
        <summary>查看创建批次时的来源预览</summary>
        <PrelistingPreview v-if="previewOpen && originalPreview" :preview="originalPreview" :bid="batch.id" />
        <p v-else-if="previewError" role="alert">{{ previewError }} <button class="btn small" @click="showPreview(true)">重试</button></p>
        <p v-else-if="previewLoading" role="status">正在读取来源预览…</p>
      </details>
      <div v-if="canEdit && !batch.deleted_at" class="batch-delete">
        <button class="btn small" :disabled="busy || bulkRunning" @click="confirmBulk([batch.id])">
          删除记录
        </button>
      </div>
    </div>
  </section>
  <section v-else-if="data" class="section">
    <div v-if="canEdit" class="batch-actions">
      <label class="btn small"
        ><input
          type="checkbox"
          :checked="allSelected"
          :indeterminate="partlySelected"
          :disabled="busy || bulkRunning || !selectable.length"
          @change="togglePage"
        />全选本页记录</label
      >
      <span class="muted"
        >已选 {{ selected.length }} 条{{
          trash ? ' · 恢复后仍为已取消' : ' · 填充、审核和删除共用所选记录'
        }}</span
      >
      <div v-if="!trash" class="batch-model-actions">
        <ListingModelPicker v-if="aiConfig?.channels?.length" v-model="bulkChannel" :channels="aiConfig.channels" :disabled="busy || bulkRunning" />
        <button v-else-if="aiModelsError" type="button" class="btn small" @click="loadAIModels(controller?.signal)">重试加载模型</button>
        <button
          type="button"
          class="btn batch-generate"
          :disabled="busy || bulkRunning || !selected.length || !canBulkGenerate"
          @click="prepareSelected('generate')"
        >AI 批量填充</button>
      </div>
      <button
        v-if="!trash"
        class="btn batch-validate"
        :disabled="busy || bulkRunning || !selected.length"
        @click="prepareSelected('validate')"
      >
        批量审核
      </button>
      <button
        class="btn small"
        :disabled="busy || bulkRunning || !selected.length"
        @click="confirmBulk()"
      >
        {{ trash ? '批量恢复记录' : '批量删除记录' }}
      </button>
    </div>
    <section
      v-if="preparationResults.length && !trash"
      class="batch-preparation"
      aria-label="批量处理结果"
      aria-live="polite"
    >
      <div class="batch-preparation-heading">
        <strong>{{
          preparationMode === 'generate' ? 'AI 批量填充进度' : '批量资料审核结果'
        }}</strong>
        <span
          >{{ preparationResults.length }} 个批次 ·
          {{
            preparationResults.filter(/* 只显示与当前准备状态相符的批次。 */ (row) =>
              ['complete', 'review', 'failed', 'skipped'].includes(row.state),
            ).length
          }}
          个已结束</span
        >
        <button v-if="bulkRunning && !fillingStock" class="btn small" @click="preparationController?.abort()">
          停止后续操作
        </button>
      </div>
      <article v-for="result in preparationResults" :key="result.id" class="batch-preparation-row">
        <div>
          <RouterLink :to="'/prelisting/' + result.id"
            >{{ preparationNames[result.id] || result.id }} ↗</RouterLink
          >
          <small>批次 {{ result.id }}</small>
        </div>
        <span class="batch-preparation-state" :class="result.state">{{
          preparationLabels[result.state]
        }}</span>
        <div class="review-progress" v-if="result.review">
          <progress :max="result.review.total || 1" :value="result.review.passed" aria-label="SKU 审核通过比例"></progress>
          <p>{{ result.message }}</p>
        </div>
        <p v-else>{{ result.message }}</p>
        <form v-if="canEdit && result.stockFill" class="stock-fill" @submit.prevent="fillMissingStock(result)">
          <div class="stock-context"><AppIcon name="Package" /><span><strong>批量补填库存</strong><small>{{ result.stockFill.count }} 个 SKU 缺少上架库存</small></span></div>
          <label>每个 SKU 的上架库存
            <input v-model="stockQuantities[result.id]" type="number" min="0" max="999999999" step="1" required
              :disabled="bulkRunning || busy" placeholder="输入数量" />
          </label>
          <button type="submit" class="btn small" :disabled="bulkRunning || busy">一键补填库存（{{ result.stockFill.count }} 个 SKU）</button>
        </form>
        <BatchReviewIssues v-if="result.problems?.length" :bid="result.id" :problems="result.problems"
          :disabled="busy || bulkRunning" :can-edit="canEdit"
          @reviewed="doc => updatePreparation(validationResult(result.id, doc))"
          @changed="updatePreparation({id:result.id, state:'review', message:'草稿已更新，请重新审核本批次。'})" />
        <details v-else-if="result.errors?.length">
          <summary>查看 {{ result.errors.length }} 项具体原因</summary>
          <ul>
            <li v-for="issue in result.errors" :key="issue">{{ issue }}</li>
          </ul>
        </details>
      </article>
    </section>
    <div class="table-scroll">
      <table class="data-table">
        <thead>
          <tr>
            <th v-if="canEdit">选择</th>
            <th>创建时间</th>
            <th>目标店铺 / 品牌</th>
            <th>倍率</th>
            <th>批次商品数量</th>
            <th>SKU 本地校验</th>
            <th>提交 / 平台处理状态</th>
            <th v-if="!trash">生成进度</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in data.items" :key="row.id">
            <td v-if="canEdit">
              <input
                type="checkbox"
                :aria-label="`选择批次 ${row.id}`"
                :checked="selected.includes(row.id)"
                :disabled="busy || bulkRunning"
                @change="toggle(row.id)"
              />
            </td>
            <td>{{ new Date(row.created_at).toLocaleString('zh-CN') }}</td>
            <td>{{ row.store }}<br />{{ row.brand }}</td>
            <td>× {{ row.multiplier }}</td>
            <td>{{ pageProgress?.[row.id]?.products ?? row.total }} 件商品 · {{ pageProgress?.[row.id]?.skus ?? row.variant_count }} 个 SKU</td>
            <td>
              <template v-if="pageProgress?.[row.id]">
                <template v-if="pageProgress[row.id].validation === 'current'">
                  通过 {{ pageProgress[row.id].passed }} / {{ pageProgress[row.id].skus }} 个 SKU
                  <small class="sku-check-status">已校验 {{ pageProgress[row.id].checked }} 个 · 待校验 {{ pageProgress[row.id].skus - pageProgress[row.id].checked }} 个</small>
                </template>
                <template v-else>{{ pageProgress[row.id].validation === 'stale' ? '需重新校验' : '待校验' }} · {{ pageProgress[row.id].skus }} 个 SKU</template>
              </template>
              <span v-else-if="!progressUnavailable">读取中…</span>
              <small v-if="progressUnavailable" class="sku-check-status">校验进度暂未更新</small>
            </td>
            <td>
              <div class="batch-platform-status">
                <span v-if="row.status === 'cancelled'">已取消</span>
                <strong v-if="row.review_failed_count" style="color: #b84a49">审核失败 · {{ row.review_failed_count }} 个 SKU</strong>
                <span v-if="row.processing_count">排队 / 平台处理中 · {{ row.processing_count }} 个 SKU</span>
                <span v-if="row.awaiting_publication_count">待发布 / 库存待核验 · {{ row.awaiting_publication_count }} 个 SKU</span>
                <span v-if="row.unknown_count">结果待确认 · {{ row.unknown_count }} 个 SKU</span>
                <span v-if="row.published_count" style="color: #287954">已发布 · {{ row.published_count }} 个 SKU</span>
                <span v-if="row.unsubmitted_count">尚未提交 · {{ row.unsubmitted_count }} 个 SKU</span>
                <span v-if="row.status !== 'cancelled' && !row.review_failed_count && !row.processing_count && !row.awaiting_publication_count && !row.unknown_count && !row.published_count && !row.unsubmitted_count">{{ labels[row.status] }}</span>
              </div>
            </td>
            <td v-if="!trash" class="batch-progress">
              <BatchGenerationProgressCell :progress="pageProgress?.[row.id]?.generation ?? undefined" :count="row.variant_count"
                :loaded="!!pageProgress" :unavailable="progressUnavailable" />
            </td>
            <td>
              <RouterLink class="detail-link" :to="'/prelisting/' + row.id">检查批次 ↗</RouterLink>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="!data.items.length" class="empty">
      {{ trash ? '回收站没有匹配记录' : '没有符合当前条件的批次' }}
      <p>
        {{
          trash
            ? '已删除的记录会显示在这里，可批量恢复。'
            : '可调整筛选条件，或前往商品库创建预上架批次。'
        }}
      </p>
    </div>
    <div class="pagination">
      <span>共 {{ data.total }} 批 · 第 {{ page }} 页</span>
      <div class="actions">
        <button class="btn small" :disabled="page <= 1" @click="next(-1)">上一页</button
        ><button class="btn small" :disabled="page * data.page_size >= data.total" @click="next(1)">
          下一页
        </button>
      </div>
    </div>
  </section>
  <dialog ref="bulkDialog" class="batch-confirm" @cancel.prevent="!busy && bulkDialog?.close()">
    <h3>{{ bulkMode === 'delete' ? '删除记录' : '恢复记录' }}</h3>
    <p>
      {{
        bulkMode === 'delete'
          ? `将所选 ${bulkIds.length} 条记录移到回收站，并停止对应的本地生成任务，无需先取消批次。商品资料和已分配编码会保留。包含已有沃尔玛提交记录的批次时，本次不会删除任何记录。`
          : `恢复所选 ${bulkIds.length} 条记录的列表显示；不会恢复上架任务。`
      }}
    </p>
    <div class="actions">
      <button class="btn" :disabled="busy" @click="bulkDialog?.close()">返回</button
      ><button class="btn primary" :disabled="busy" @click="bulkAction">
        {{ busy ? '正在处理…' : '确认' }}
      </button>
    </div>
  </dialog>
</template>
<style scoped>
.batch-model-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 8px;
}
.batch-platform-status { display: grid; gap: 5px; line-height: 1.5; }
.review-progress { grid-column: 1 / -1; display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; color: #486071; font-size: 14px; }
.review-progress progress { width: 96px; height: 6px; accent-color: #26836b; }
.stock-fill { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; grid-column: 1 / -1; padding: 14px; background: #f0f6f6; border: 1px solid #d4e5e3; border-radius: 9px; }
.stock-context { display:flex; align-items:center; gap:10px; flex:1 1 180px; color:#285952; }
.stock-context svg { width:22px; height:22px; }
.stock-context strong {font-size:14px;}
.stock-fill label { font-size:12px; color:#415863; }
.stock-fill input { display:block; width:9em; margin-top:4px; padding:7px 9px; border:1px solid #b5c9ca; border-radius:6px; background:white; }
.stock-fill .btn { background:#246757; color:white; border:0; padding:9px 13px; }

.sku-check-status { display: block; }
@media (max-width: 800px) {
  .page-heading {
    flex-direction: column;
    align-items: stretch;
  }
  .page-heading > .actions {
    flex-wrap: wrap;
  }
}
.batch-filters {
  display: grid;
  grid-template-columns:
    minmax(130px, 170px) minmax(130px, 170px) minmax(200px, 1fr) minmax(180px, 260px)
    auto;
  align-items: center;
  gap: 12px;
  margin: 20px 0;
  padding: 16px;
  border: 1px solid #dce5ee;
  border-radius: 14px;
  background: #f8fafc;
}
.batch-filters > * {
  min-width: 0;
}
.batch-filters :deep(.filter-select summary) {
  height: 42px;
  border-radius: 10px;
}
.batch-filters > .btn {
  min-height: 42px;
  padding-inline: 18px;
  border-radius: 10px;
}
.batch-search {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 42px;
  padding: 0 12px;
  border: 1px solid #d6e2ed;
  border-radius: 10px;
  background: #fff;
  color: #7b91a6;
  transition:
    border-color 160ms ease,
    box-shadow 160ms ease;
}
.batch-search:focus-within {
  border-color: #89a6c2;
  box-shadow: 0 0 0 3px #6e94ba1a;
}
.batch-search input {
  flex: 1;
  width: 100%;
  min-width: 0;
  min-height: 40px;
  padding: 8px 0;
  border: 0;
  outline: none;
  box-shadow: none;
  background: transparent;
  color: #344b61;
  font-size: 14px;
  appearance: none;
}
.batch-search input::placeholder {
  color: #8a9aac;
}
.batch-search input::-webkit-search-cancel-button {
  appearance: none;
}
.batch-search-clear {
  display: grid;
  place-items: center;
  flex: 0 0 26px;
  width: 26px;
  height: 26px;
  padding: 0;
  border: 0;
  border-radius: 7px;
  background: #edf3f8;
  color: #6b839a;
}
.batch-search-clear:hover {
  background: #dfeaf4;
  color: #345b80;
}
@media (max-width: 1000px) {
  .batch-filters {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 540px) {
  .batch-filters {
    padding: 12px;
    gap: 10px;
  }
  .batch-search {
    grid-column: 1 / -1;
    grid-row: 1;
  }
  .batch-time-filter {
    grid-column: 1 / -1;
  }
}
.batch-delete { padding-top: 12px; border-top: 1px solid var(--line); }
.batch-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  padding: 16px;
  border-bottom: 1px solid var(--line);
}
.batch-actions label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.batch-generate {
  background: #e7effa;
  border-color: #c2d4eb;
  color: #345b88;
}
.batch-validate {
  background: #e7f3ef;
  border-color: #c4dfd4;
  color: #2f6b59;
}
.batch-preparation {
  margin: 16px;
  padding: 18px;
  border: 1px solid #d7e3ee;
  border-radius: 12px;
  background: #f5f8fc;
}
.batch-preparation-heading {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
}
.batch-preparation-heading strong {
  font-size: 16px;
}
.batch-preparation-row {
  display: grid;
  grid-template-columns: minmax(180px, 1fr) auto;
  gap: 8px 16px;
  margin-top: 12px;
  padding: 14px;
  border: 1px solid #e0e8f0;
  border-radius: 10px;
  background: #fff;
  overflow-wrap: anywhere;
}
.batch-preparation-row small {
  display: block;
  margin-top: 4px;
  color: var(--muted);
}
.batch-preparation-row p,
.batch-preparation-row details {
  grid-column: 1 / -1;
  margin: 0;
}
.batch-preparation-row summary {
  cursor: pointer;
  color: #466f96;
}
.batch-preparation-row ul {
  padding-left: 20px;
}
.batch-preparation-state {
  align-self: start;
  border-radius: 6px;
  padding: 4px 8px;
  background: #edf2f7;
  color: #4c6d8d;
  font-size: 13px;
}
.batch-preparation-state.complete {
  background: #e7f3ec;
  color: #347252;
}
.batch-preparation-state.failed,
.batch-preparation-state.review {
  background: #fceceb;
  color: #a64442;
}
@media (max-width: 540px) {
  .batch-preparation {
    margin: 10px;
    padding: 12px;
  }
  .batch-preparation-row {
    grid-template-columns: minmax(0, 1fr) auto;
  }
}
.batch-confirm {
  max-width: 480px;
  border: 1px solid var(--line);
  border-radius: 16px;
  padding: 28px;
  color: var(--text);
}
.batch-confirm::backdrop {
  background: #25364855;
}
</style>

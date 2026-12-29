<script setup lang="ts">
// 按平台提交尝试展示审核队列，轮询进度与商品最终发布状态分别显示，便于跟进失败原因。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { reviewApi, type ReviewPage, type ReviewRow } from '../api/review';
import { publishingApi, type ListingRow } from '../api/publishing';
import { ApiError, request } from '../api/client';
import { useAuth, type User } from '../composables/useAuth';
import { errorMessage } from '../utils/display';
import FilterSelect from '../components/FilterSelect.vue';
import AppIcon from '../components/AppIcon.vue';
import ProductImage from '../components/ProductImage.vue';
import WalmartResultReasons from '../components/WalmartResultReasons.vue';
// 仅允许具备权限的用户刷新远端状态。
const canPoll = computed(() => true);
const canEdit = computed(() => true);
const { auth } = useAuth();
const submitterId = ref(auth.user ? String(auth.user.id) : '');
const members = ref<User[]>([]);
const memberReads = new AbortController();
const membersError = ref('');
const submitterOptions = computed(() => {
  const choices = members.value.slice();
  if (auth.user && !choices.some(user => user.id === auth.user?.id)) choices.unshift(auth.user);
  return [{ value: '', label: '全部账号' }, ...choices.map(user => ({
    value: String(user.id),
    label: user.username + (user.id === auth.user?.id ? '（当前账号）' : '') + (!user.active ? '（已停用）' : ''),
  })), ...(!choices.some(user => String(user.id) === submitterId.value) && submitterId.value
    ? [{ value: submitterId.value, label: '历史账号 #' + submitterId.value }] : [])];
});
/** 复用团队成员接口；回到页面时刷新，成员调整后无需重新登录。 */
async function loadMembers() {
  if (!auth.enabled) return;
  try {
    const result = await request<User[]>('/api/admin/users', { signal: memberReads.signal });
    if (live) { members.value = result; membersError.value = ''; }
  } catch (cause) {
    if (live) membersError.value = '账号列表加载失败：' + errorMessage(cause);
  }
}
const data = ref<ReviewPage>();
const pageInput = ref<number | string>(1);
const pageError = ref('');
const totalPages = computed(() => Math.max(1, Math.ceil((data.value?.total || 0) / (data.value?.page_size || 20))));
const page = ref(1),
  storeId = ref(''),
  status = ref(''),
  query = ref(''),
  history = ref(false);
const loading = ref(false),
  busy = ref(false),
  error = ref(''),
  pollError = ref(''),
  message = ref('');
const selected = ref<ReviewRow>(),
  detailDialog = ref<HTMLDialogElement>();
const retryDialog = ref<HTMLDialogElement>();
const retryTarget = ref<ReviewRow>();
const retryStage = ref('');
const retryError = ref('');
const batchRetrying = ref(false);
const retryTotal = ref(0);
type RetryOutcome = { state: 'queued' | 'accepted' | 'failed' | 'unknown'; detail: string };
const singleReceipt = ref<RetryOutcome>();
const receiptLabels = { queued: '已排队待提交', accepted: '沃尔玛已接收', failed: '本次重试未完成', unknown: '本次提交结果待确认' };
const retryResults = ref<(RetryOutcome & { sku: string; store: string })[]>([]);
const retryCounts = computed(() => ({
  queued: retryResults.value.filter(item => item.state === 'queued').length,
  accepted: retryResults.value.filter(item => item.state === 'accepted').length,
  failed: retryResults.value.filter(item => item.state === 'failed').length,
  unknown: retryResults.value.filter(item => item.state === 'unknown').length,
}));
const listParams = computed(() => new URLSearchParams({
  page: String(page.value), store_id: storeId.value || '0', status: status.value,
  q: query.value.trim(), history: String(history.value), submitter_id: submitterId.value || '0',
}).toString());
const loadedParams = ref('');
// 搜索防抖及翻页期间仍可能显示上一页数据，只有筛选条件一致时才允许批量操作。
const retryRows = computed(() => loadedParams.value === listParams.value && !error.value
  ? data.value?.items.filter(row => row.is_latest && row.can_retry) || [] : []);
// 后台轮询可能使弹窗里的旧记录失效，以当前列表中的同一条提交为准。
const retryAvailable = computed(() => data.value?.items.some(
  row => row.attempt_id === retryTarget.value?.attempt_id &&
    row.platform_sku === retryTarget.value?.platform_sku && row.can_retry,
));
const labels: Record<string, string> = {
  queued: '排队待提交',
  processing: '平台处理中',
  published: '已发布',
  failed: '审核失败',
  ingested: '资料已接收，待发布',
  unpublished: '未发布',
  stock_pending: '库存待核验',
  unknown: '结果待确认',
  rejected: '提交被拒绝',
};
const pollingLabels: Record<string, string> = {
  pending: '后台持续查询中',
  running: '后台查询中',
  paused: '后台查询已暂停',
  complete: '后台任务已结束',
  repair_pending: '正在准备修复草稿',
};
// 汇总各审核状态的记录数。
const totalCount = computed(() =>
  Object.values(data.value?.counts || {}).reduce(/* 累计各状态下的审核条数。 */ (a, b) => a + b, 0),
);
/** 格式化提交或查询时间，供审核列表显示。 */
const date = (v: string) => (v ? new Date(v).toLocaleString('zh-CN') : '—');
/** 按平台处理状态选用对应的提示样式。 */
const tone = (v: string) =>
  v === 'published'
    ? 'success'
    : ['failed', 'rejected', 'unpublished'].includes(v)
      ? 'danger'
      : ['stock_pending', 'unknown'].includes(v)
        ? 'warning'
        : 'pending';
let controller: AbortController | undefined,
  timer: ReturnType<typeof setInterval> | undefined,
  searchTimer: ReturnType<typeof setTimeout> | undefined;
let live = true;
/** 按筛选条件取得审核队列，静默刷新时保留当前上下文。 */
async function load(quiet = false, force = false) {
  controller?.abort();
  const pending = new AbortController();
  controller = pending;
  if (!quiet) loading.value = true;
  error.value = '';
  try {
    const params = listParams.value;
    const result = await reviewApi.list(new URLSearchParams(params), pending.signal, force);
    if (!live || pending.signal.aborted) return;
    const last = Math.max(1, Math.ceil(result.total / result.page_size));
    if (page.value > last) {
      page.value = last;
      await load(quiet, force);
      return;
    }
    data.value = result;
    loadedParams.value = params;
    const updated = result.items.find(
      // 按提交尝试和平台 SKU 恢复选中的审核行。
      (r) =>
        r.attempt_id === selected.value?.attempt_id &&
        r.platform_sku === selected.value?.platform_sku,
    );
    if (updated) selected.value = updated;
  } catch (e) {
    if (live && !pending.signal.aborted) error.value = errorMessage(e);
  } finally {
    if (controller === pending) {
      controller = undefined;
      if (live) loading.value = false;
    }
  }
}
/** 切换审核列表页码并重新加载。 */
function changePage(offset: number) {
  page.value = Math.min(totalPages.value, Math.max(1, page.value + offset));
  void load();
}
/** 校验整数页码后跳转，复用筛选条件与在途请求取消逻辑。 */
function jumpPage() {
  const target = Number(pageInput.value);
  if (!Number.isInteger(target) || target < 1 || target > totalPages.value) {
    pageError.value = `请输入 1 到 ${totalPages.value} 之间的整数页码`;
    return;
  }
  pageError.value = '';
  page.value = target;
  void load();
}
watch(page, value => { pageInput.value = value; pageError.value = ''; });
/** 按行的店铺、批次和 SKU 打开对应资料或结果。 */
async function open(row: ReviewRow) {
  selected.value = row;
  await nextTick();
  detailDialog.value?.showModal();
}
/** 在失败行打开操作面板，保留本次目标店铺、SKU 和原提交编号。 */
async function openRetry(row: ReviewRow) {
  retryTarget.value = row;
  retryError.value = '';
  singleReceipt.value = undefined;
  await nextTick();
  retryDialog.value?.showModal();
}

/** 同一原批次只校验一次；逐项保留错误，通过的 SKU 交给服务端按规格和数量分批。 */
async function retryGroup(targets: ReviewRow[], recovery = 0, expectedRevision?: number): Promise<Map<string, RetryOutcome>> {
  const bid = targets[0].batch_id;
  const outcomes = new Map<string, RetryOutcome>();
  const active = new Map<string, string>();
  const specs = new Map<string, ListingRow>();
  retryStage.value = `正在校验 ${targets.length} 个 SKU`;
  const draft = await publishingApi.read(bid);
  if (expectedRevision !== undefined && draft?.revision !== expectedRevision)
    throw new Error('商品资料已在重试期间修改，请查看最新资料后重新操作');
  for (const target of targets) {
    const sku = target.platform_sku;
    const row = draft?.rows.find(item => item.platform_sku === sku);
    if (!row || draft?.results[sku]?.attempt_id !== target.attempt_id) {
      outcomes.set(sku, { state: 'failed', detail: '商品或提交记录已变化，请刷新审核进度。' });
      continue;
    }
    active.set(sku, target.attempt_id);
    if (row.product_type) specs.set(row.product_type, row);
  }
  if (!draft || !active.size) return outcomes;
  try {
    await Promise.all([publishingApi.taxonomy(bid), publishingApi.nodes(bid)]);
    for (const row of specs.values()) await publishingApi.spec(bid, row);
    // 原资料可直接重试：停止旧自动重填，并跳过历史退回原因和图片复查门槛。
    const checked = await publishingApi.validate(bid, draft.revision, [...active.keys()], true, true);
    for (const sku of [...active.keys()]) {
      const result = checked.validation.rows?.[sku];
      if (result?.valid) continue;
      outcomes.set(sku, { state: 'failed', detail: result?.errors.map(issue =>
        [issue.path, issue.message].filter(Boolean).join('：')).join('\n') || '商品校验未通过，请编辑后重试。' });
      active.delete(sku);
    }
    if (!active.size) return outcomes;
    if (!checked.validation.current || !checked.validation.id) throw new Error('商品资料或店铺配置发生变化，请重新校验。');
    if (!live || !canPoll.value) throw new Error('本次提交已停止');
    retryStage.value = `正在安排 ${active.size} 个 SKU 分批提交`;
    try {
      const attempt = await publishingApi.submit(bid, checked, [...active.keys()], crypto.randomUUID(),
        targets.length === 1 ? targets[0].attempt_id : Object.fromEntries(active));
      for (const part of attempt.parts || [attempt]) {
        const state = part.state === 'queued' ? 'queued' : part.state === 'rejected' ? 'failed' : part.feed_id ? 'accepted' : 'unknown';
        const detail = part.message + (part.feed_id ? ' · Feed ID：' + part.feed_id : '');
        for (const sku of part.skus) outcomes.set(sku, { state, detail });
      }
    } catch (e) {
      // 仅服务端明确确认未提交的校验竞态允许重新校验一次。网络超时、429、5xx 不自动重发。
      if (recovery === 0 && live && e instanceof ApiError && e.status === 409 &&
          ['审核反馈已更新，未提交，请重新校验', '校验凭据已被另一轮校验替换，未提交，请重新校验'].includes(e.message)) {
        retryStage.value = '审核记录已更新，正在重新校验一次';
        const refreshed = await retryGroup(targets.filter(row => active.has(row.platform_sku)), 1, checked.revision);
        for (const [sku, outcome] of refreshed) outcomes.set(sku, outcome);
        return outcomes;
      }
      if (e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408) throw e;
      for (const sku of active.keys()) outcomes.set(sku, { state: 'unknown', detail: '提交结果待确认。' + errorMessage(e) });
    }
  } catch (e) {
    for (const sku of active.keys()) outcomes.set(sku, { state: 'failed', detail: errorMessage(e) });
  }
  return outcomes;
}

/** 使用单行操作面板重试，并在原位置保留校验错误。 */
async function retrySubmission() {
  const target = retryTarget.value;
  if (!target || singleReceipt.value || !canPoll.value || !retryAvailable.value || retryStage.value || batchRetrying.value) return;
  retryError.value = '';
  message.value = '';
  try {
    singleReceipt.value = (await retryGroup([target])).get(target.platform_sku);
  } catch (e) {
    retryError.value = errorMessage(e);
  } finally {
    reviewApi.invalidate();
    if (live) await load(true, true);
    retryStage.value = '';
  }
}

/** 固定点击时的目标，按原批次提交，防止跨店铺或跨草稿合并。 */
async function retryPage() {
  if (!canPoll.value || busy.value || loading.value || batchRetrying.value || retryStage.value) return;
  const targets = retryRows.value.slice();
  if (!targets.length) return;
  retryTotal.value = targets.length;
  batchRetrying.value = true;
  retryResults.value = [];
  message.value = pollError.value = '';
  try {
    const batches = new Map<string, ReviewRow[]>();
    for (const row of targets) {
      if (!batches.has(row.batch_id)) batches.set(row.batch_id, []);
      batches.get(row.batch_id)!.push(row);
    }
    for (const rows of batches.values()) {
      if (!live || !canPoll.value) break;
      let outcomes: Map<string, RetryOutcome>;
      try {
        outcomes = await retryGroup(rows);
      } catch (e) {
        outcomes = new Map(rows.map(row => [row.platform_sku, { state: 'failed', detail: errorMessage(e) }]));
      }
      for (const row of rows) {
        const result = outcomes.get(row.platform_sku) || { state: 'unknown' as const, detail: '请查看最新审核记录' };
        retryResults.value.push({ ...result, sku: row.platform_sku, store: row.store_name });
      }
    }
  } finally {
    retryStage.value = '';
    reviewApi.invalidate();
    if (live) await load(true, true);
    batchRetrying.value = false;
  }
}

// 同一 feed 可覆盖多件商品。
// 刷新前按提交尝试归并，避免每一行都重复请求平台。
/** 按实际提交尝试归并选中行并查询平台结果，记录每次成功或失败。 */
async function poll(rows: ReviewRow[]) {
  if (busy.value || batchRetrying.value) return;
  const ids = [...new Set(rows.filter(/* 仅允许查询标有可刷新的平台记录。 */ (r) => r.can_refresh).map(/* 从可刷新记录提取提交尝试 ID。 */ (r) => r.attempt_id))];
  if (!ids.length) return;
  busy.value = true;
  pollError.value = '';
  message.value = '';
  let done = 0;
  const failures: string[] = [];
  for (const id of ids) {
    if (!live) break;
    try {
      const result = await reviewApi.refresh(id);
      done++;
      if (selected.value?.attempt_id === id) {
        const outcome = result.results[selected.value.platform_sku];
        if (outcome)
          selected.value = {
            ...selected.value,
            ...outcome,
            status_label: labels[outcome.status] || '结果待确认',
            updated_at: result.updated_at,
            stock_verified: outcome.stock_verified === true,
            published_status: outcome.published_status || '',
            stock_message: outcome.stock_message || '',
          };
      }
    } catch (e) {
      const row = rows.find(/* 按尝试 ID 查找本次实际查询目标。 */ (r) => r.attempt_id === id)!;
      failures.push(`${row.store_name} / ${row.feed_id}：${errorMessage(e)}`);
    }
  }
  if (live) {
    reviewApi.invalidate();
    await load(true, true);
    pollError.value = failures.join('\n');
    message.value = `已查询 ${done} 个提交批次${failures.length ? `，${failures.length} 个查询失败，原结果保留` : ''}。`;
    busy.value = false;
  }
}
watch([storeId, status, history, submitterId], /* 店铺或状态变化后回到首页。 */ () => {
  page.value = 1;
  void load();
});
watch(query, /* 搜索连续输入期间仅保留最后一次请求。 */ () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(/* 搜索稳定后从首页加载。 */ () => {
    page.value = 1;
    void load();
  }, 300);
});
// 首次加载审核列表后启动周期刷新。
onMounted(() => {
  void loadMembers();
  window.addEventListener('focus', loadMembers);
  void load();
  timer = setInterval(/* 仅页面可见且无其他操作时静默刷新。 */ () => {
    if (!document.hidden && !busy.value && !batchRetrying.value && !retryStage.value && !controller) void load(true);
  }, 15000);
});
// 关闭时取消在途请求并清理刷新和搜索定时器。
onBeforeUnmount(() => {
  live = false;
  memberReads.abort();
  window.removeEventListener('focus', loadMembers);
  controller?.abort();
  clearInterval(timer);
  clearTimeout(searchTimer);
});
</script>
<template>
  <div class="page-heading">
    <div>
      <p class="eyebrow">WALMART / SUBMISSION TRACKING</p>
      <h1>沃尔玛审核进度</h1>
      <p class="subtitle">提交后在此追踪进度，失败商品自动回到预上架处理。</p>
    </div>
    <RouterLink class="btn" to="/prelisting">预上架批次 <AppIcon name="ArrowRight" /></RouterLink>
  </div>
  <div class="review-counters" aria-label="提交状态统计">
    <button class="review-counter" :class="{ chosen: !status }" @click="status = ''">
      <span>{{ history ? '全部提交记录' : '已提交 SKU' }}</span
      ><strong>{{ totalCount }}</strong>
    </button>
    <div class="review-counter" title="同一店铺账号下，一个主商品及其全部变体合计 1 个 SPU">
      <span>已提交 SPU</span><strong>{{ data?.spu_count ?? '—' }}</strong>
    </div>
    <button
      v-for="(label, key) in labels"
      :key="key"
      class="review-counter"
      :class="[tone(key), { chosen: status === key }]"
      @click="status = status === key ? '' : key"
    >
      <span>{{ label }}</span
      ><strong>{{ data?.counts[key] || 0 }}</strong>
    </button>
  </div>
  <section class="review-panel">
    <div class="review-toolbar">
      <FilterSelect v-if="auth.enabled" v-model="submitterId" label="提交账号" :options="submitterOptions" />
      <FilterSelect
        v-model="storeId"
        label="审核店铺"
        :options="[
          { value: '', label: '全部店铺' },
          ...(data?.stores || []).map(/* 仅提供审核队列实际包含的店铺。 */ (s) => ({ value: String(s.id), label: s.name })),
        ]"
      />
      <FilterSelect
        v-model="status"
        label="审核状态"
        :options="[
          { value: '', label: '全部状态' },
          ...Object.entries(labels).map(/* 将平台状态映射为可选择的筛选项。 */ ([value, label]) => ({ value, label })),
        ]"
      />
      <input
        v-model="query"
        class="review-search"
        type="search"
        maxlength="200"
        aria-label="搜索审核记录"
        placeholder="店铺 SKU、来源 SKU、商品名、Feed ID"
      />
      <label class="review-history"><input v-model="history" type="checkbox" />包含历史重试</label>
    </div>
    <div class="review-actions">
      <span
        >{{ history ? '每次提交分别展示' : '同店铺、同账号、同 SKU 仅显示最新提交' }} · 共
        {{ data?.total || 0 }} 条</span
      >
      <div class="actions">
        <button class="btn small" :disabled="loading || busy || batchRetrying" @click="reviewApi.invalidate(); load(false, true)">刷新记录</button
        ><button
          v-if="canPoll"
          class="btn primary small"
          :disabled="busy || loading || batchRetrying || !data?.items.some(/* 没有可刷新的记录时禁用本页平台查询。 */ (r) => r.can_refresh)"
          @click="poll(data?.items || [])"
        >
          {{ busy ? '正在查询平台…' : '查询本页平台进度' }}
        </button>
        <button v-if="canPoll" class="btn small" :disabled="busy || loading || batchRetrying || !!retryStage || !retryRows.length"
          @click="retryPage"><AppIcon name="RotateCcw" />
          {{ batchRetrying ? '正在重试' : '一键重试本页' }}（{{ batchRetrying ? retryTotal : retryRows.length }}）</button>
      </div>
    </div>
    <p class="review-note">
      列表缓存 1 分钟，每 15 秒检查更新；“刷新记录”立即获取最新记录。后台任务负责查询平台，也可手动查询。Feed ID
      仅表示平台接收，只有“已发布”代表发布成功。
    </p>
    <p v-if="membersError" class="error-box" role="alert">{{ membersError }}</p>
    <p v-if="message" class="notice" role="status">{{ message }}</p>
    <p v-if="batchRetrying" class="notice" role="status">
      已处理 {{ retryResults.length }} / {{ retryTotal }} 件 · {{ retryStage || '正在刷新审核记录' }}
    </p>
    <section v-if="retryResults.length" class="retry-report" aria-label="本次重试结果">
      <header class="retry-report-heading">
        <div>
          <span class="retry-report-kicker">RETRY SUMMARY</span>
          <h2>本次重试</h2>
          <p>{{ retryResults.length }} / {{ retryTotal }} 件已处理</p>
        </div>
        <span class="retry-report-total">{{ retryResults.length }}<small>件</small></span>
      </header>
      <div class="retry-stat-grid" aria-label="重试结果统计">
        <div class="retry-stat queued"><span class="retry-stat-mark"></span><span>已排队</span><strong>{{ retryCounts.queued }}</strong><small>等待后台提交</small></div>
        <div class="retry-stat accepted"><span class="retry-stat-mark"></span><span>平台已接收</span><strong>{{ retryCounts.accepted }}</strong><small>等待平台处理</small></div>
        <div class="retry-stat failed"><span class="retry-stat-mark"></span><span>失败</span><strong>{{ retryCounts.failed }}</strong><small>需要检查原因</small></div>
        <div class="retry-stat unknown"><span class="retry-stat-mark"></span><span>待确认</span><strong>{{ retryCounts.unknown }}</strong><small>请刷新审核记录</small></div>
      </div>
      <details class="retry-details" :open="retryCounts.failed + retryCounts.unknown > 0">
        <summary><span>查看商品结果</span><span class="retry-details-count">{{ retryResults.length }} 件 <span aria-hidden="true">⌄</span></span></summary>
        <ul class="retry-result-list">
          <li v-for="item in retryResults" :key="item.store + ':' + item.sku" class="retry-result" :class="item.state">
            <div class="retry-result-main">
              <div class="retry-result-identity"><strong>{{ item.sku }}</strong><span>{{ item.store }}</span></div>
              <span class="retry-result-state" :class="item.state">{{ { queued: '已排队', accepted: '平台已接收', failed: '失败', unknown: '待确认' }[item.state] }}</span>
            </div>
            <p>{{ item.detail }}</p>
          </li>
        </ul>
      </details>
      <p class="retry-report-footnote">平台已接收表示取得 Feed ID，最终是否上架成功请以审核状态为准。</p>
    </section>
    <p v-if="error || pollError" class="error-box review-error" role="alert">
      {{ [error, pollError].filter(Boolean).join('\n') }}
    </p>
    <div v-if="loading && !data" class="loading">正在加载提交记录…</div>
    <div class="review-table-wrap" :aria-busy="loading">
      <table class="review-table">
        <thead>
          <tr>
            <th>商品 / SKU</th>
            <th>目标店铺</th>
            <th>审核进度</th>
            <th>提交与更新时间</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in data?.items" :key="`${row.attempt_id}:${row.platform_sku}`">
            <td class="review-product">
              <div class="review-product-summary">
                <button
                  class="review-product-photo"
                  :aria-label="'查看商品审核详情 ' + row.source_sku"
                  @click="open(row)"
                >
                  <ProductImage thumbnail :src="row.image_url" :alt="row.title || row.source_sku" />
                </button>
                <div class="review-product-copy">
                  <strong>{{ row.title || row.source_sku }}</strong
                  ><code>{{ row.platform_sku }}</code
                  ><small>来源 SKU：{{ row.source_sku }}</small
                  ><small v-if="!row.is_latest">历史提交，已有较新结果</small>
                </div>
              </div>
            </td>
            <td>
              <strong>{{ row.store_name }}</strong
              ><small>{{ row.brand || '未记录品牌' }}</small
              ><small>{{
                row.marketplace === 'CA'
                  ? '加拿大站 · CAD · OAuth 授权'
                  : '美国站 · Partner：' + row.partner_id
              }}</small>
            </td>
            <td class="review-outcome">
              <span class="review-status" :class="tone(row.status)">{{ row.status_label }}</span>
              <p>{{ row.message }}</p>
              <small v-if="row.media_note">{{ row.media_note }}</small>
              <small v-if="row.published_status">平台原始状态：{{ row.published_status }}</small>
              <div
                v-if="row.stock_message"
                class="review-stock-note"
                :class="{ pending: !row.stock_verified }"
              >
                <strong>{{ row.stock_verified ? '库存已核验' : /待同步|请点击查询并同步库存/.test(row.stock_message) ? '库存待同步' : '库存待处理' }}</strong>
                <span>{{ row.stock_message }}</span>
              </div>
              <div v-if="row.lag_time" class="review-stock-note" :class="{ pending: row.lag_time.state !== 'verified' }">
                <strong>备货天数</strong><span>{{ row.lag_time.message }}</span>
              </div>
              <WalmartResultReasons :errors="row.errors" />
              <small v-if="!row.binding_matches" class="warning">店铺绑定已变化，查询已保护</small
              ><small v-else-if="row.last_error" class="warning"
                >后台查询提示：{{ row.last_error }}</small
              >
            </td>
            <td class="review-time">
              <span>{{ date(row.created_at) }}</span
              ><small>结果更新 {{ date(row.updated_at) }}</small
              ><code class="review-feed">Feed：{{ row.feed_id || '尚未取得编号' }}</code>
            </td>
            <td>
              <div class="review-row-actions">
                <button v-if="canEdit && row.can_retry" class="btn primary small" :disabled="batchRetrying || busy" @click="openRetry(row)">重试</button>
                <button class="btn small" @click="open(row)">查看详情</button
                ><button
                  v-if="canPoll"
                  class="btn small"
                  :disabled="busy || batchRetrying || !row.can_refresh"
                  @click="poll([row])"
                >
                  查询进度</button
                ><RouterLink
                  class="detail-link"
                  :to="{
                    path: `/prelisting/${row.batch_id}`,
                    query: { sku: row.platform_sku, view: 'results' },
                  }"
                  >查看批次 ↗</RouterLink
                >
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-if="data && !data.total" class="review-empty">
        <AppIcon name="ScanLine" />
        <h2>
          {{ query || status || storeId ? '没有符合条件的提交记录' : '还没有提交到沃尔玛的商品' }}
        </h2>
        <p>预上架草稿不会出现在这里。完成资料校验并提交沃尔玛后，即可在此追踪进度。</p>
      </div>
    </div>
    <div class="review-pagination">
      <span
        >第 {{ page }} /
        {{ totalPages }} 页</span
      ><button class="btn small" :disabled="page <= 1 || loading || busy" @click="changePage(-1)">
        上一页</button
      ><button
        class="btn small"
        :disabled="!data || page * data.page_size >= data.total || loading || busy"
        @click="changePage(1)"
      >
        下一页
      </button>
      <form class="review-page-jump" @submit.prevent="jumpPage">
        <label>跳至 <input v-model="pageInput" type="number" min="1" :max="totalPages" step="1" required aria-label="跳转页码" :disabled="loading || busy" /> 页</label>
        <button class="btn small" type="submit" :disabled="!data || loading || busy">跳转</button>
      </form>
    </div>
    <p v-if="pageError" class="error-box" role="alert">{{ pageError }}</p>
  </section>
  <dialog ref="retryDialog" class="review-dialog review-retry-dialog" aria-labelledby="review-retry-title"
    @cancel="retryStage && $event.preventDefault()">
    <template v-if="retryTarget">
      <div class="review-dialog-heading">
        <h2 id="review-retry-title">重试上架</h2>
        <button class="btn small" aria-label="关闭重试" :disabled="!!retryStage" @click="retryDialog?.close()"><AppIcon name="X" /></button>
      </div>
      <strong>{{ retryTarget.title || retryTarget.source_sku }}</strong>
      <p>{{ retryTarget.store_name }} · <code>{{ retryTarget.platform_sku }}</code></p>
      <p class="muted">可直接使用当前资料重新提交，无需先修改商品。最终结果以沃尔玛返回为准。</p>
      <p v-if="retryError" class="error-box review-error" role="alert">{{ retryError }}</p>
      <div v-if="singleReceipt" :class="singleReceipt.state === 'failed' ? 'error-box review-error' : 'notice'" role="status">
        <strong>{{ receiptLabels[singleReceipt.state] }}</strong>
        <p>{{ singleReceipt.detail }}</p>
      </div>
      <p v-else-if="retryStage" role="status">{{ retryStage }}</p>
      <p v-else-if="!retryAvailable" class="notice" role="status">此记录已更新，请关闭后查看最新审核进度。</p>
      <div class="review-dialog-footer">
        <button v-if="singleReceipt" class="btn small primary" @click="retryDialog?.close()">返回审核列表</button>
        <RouterLink v-if="!singleReceipt && !retryStage && retryAvailable" class="btn small"
          :to="{ path: `/prelisting/${retryTarget.batch_id}`, query: { sku: retryTarget.platform_sku } }">编辑商品资料</RouterLink>
        <button v-if="canPoll && !singleReceipt" class="btn small primary" :disabled="!!retryStage || !retryAvailable" @click="retrySubmission">重新提交沃尔玛</button>
      </div>
    </template>
  </dialog>
  <dialog
    ref="detailDialog"
    class="review-dialog"
    aria-labelledby="review-detail-title"
    @click="$event.target === detailDialog && detailDialog?.close()"
  >
    <template v-if="selected">
      <div class="review-dialog-heading">
        <div>
          <p class="eyebrow">SUBMISSION DETAIL</p>
          <h2 id="review-detail-title">商品审核详情</h2>
        </div>
        <button class="btn small" aria-label="关闭审核详情" @click="detailDialog?.close()">
          <AppIcon name="X" />
        </button>
      </div>
      <div class="review-product-summary review-detail-product">
        <div class="review-product-photo">
          <ProductImage :src="selected.image_url" :alt="selected.title || selected.source_sku" />
        </div>
        <h3>{{ selected.title || selected.source_sku }}</h3>
      </div>
      <span class="review-status" :class="tone(selected.status)">{{ selected.status_label }}</span>
      <p>{{ selected.message }}</p>
      <dl class="review-facts">
        <dt>平台原始发布状态</dt>
        <dd>{{ selected.published_status || '未返回' }}</dd>
        <dt>目标店铺</dt>
        <dd>
          {{ selected.store_name }} · {{ selected.brand }} ·
          {{
            selected.marketplace === 'CA'
              ? '加拿大站 · CAD · OAuth 授权'
              : '美国站 · Partner ' + selected.partner_id
          }}
        </dd>
        <dt>平台 SKU</dt>
        <dd>{{ selected.platform_sku }}</dd>
        <dt>来源 SKU</dt>
        <dd>{{ selected.source_sku }}</dd>
        <dt>Feed ID</dt>
        <dd>{{ selected.feed_id || '未取得，请在原批次中核对并关联' }}</dd>
        <template v-if="selected.media_note">
          <dt>刊登图片</dt>
          <dd>{{ selected.media_note }}</dd>
        </template>
        <dt>本地批次</dt>
        <dd>{{ selected.batch_id }}</dd>
        <dt>提交时间</dt>
        <dd>{{ date(selected.created_at) }}</dd>
        <dt>结果更新时间</dt>
        <dd>{{ date(selected.updated_at) }}</dd>
        <dt>库存核验</dt>
        <dd>
          {{
            selected.stock_message ||
            (selected.stock_verified ? '已通过' : '尚未核验，进度查询不会修改库存')
          }}
        </dd>
        <template v-if="selected.lag_time">
          <dt>备货天数</dt>
          <dd>{{ selected.lag_time.message }}<small v-if="selected.lag_time.feed_id">备货 Feed ID：{{ selected.lag_time.feed_id }}</small></dd>
        </template>
        <dt>后台任务</dt>
        <dd>
          {{ pollingLabels[selected.polling_state || ''] || '未安排后台查询，可手动查询进度' }}
        </dd>
      </dl>
      <p v-if="selected.last_error" class="error-box">{{ selected.last_error }}</p>
      <p v-if="!selected.binding_matches" class="error-box">
        当前店铺绑定与提交账号不一致或不可用，请先在店铺管理核对绑定。
      </p>
      <div v-if="selected.errors.length" class="review-reasons">
        <h3>需要处理的问题</h3>
        <WalmartResultReasons :errors="selected.errors" />
      </div>
      <section v-if="selected.status === 'unpublished' || selected.publication_checks?.length" class="publication-evidence">
        <h3>平台原因核对</h3>
        <p v-if="!selected.errors.some(reason => reason.original)">当前没有取得具体原因说明。可点击下方“查询平台进度”补查；若接口仍未提供，请在卖家中心查看该 SKU 的错误状态。</p>
        <p v-if="!selected.publication_checks?.length">旧记录未保存接口核对明细，查询后将在这里显示。</p>
        <article v-for="(check, index) in selected.publication_checks" :key="index">
          <strong>{{ check.endpoint === 'item' ? '商品详情接口' : '按 SKU 查询商品列表' }}</strong>
          <small>{{ date(check.checked_at) }}</small>
          <p v-if="check.error">本次查询未成功：{{ check.error }}</p>
          <template v-else>
            <p>{{ check.sku }} · 发布状态：{{ check.published_status || '未返回' }}</p>
            <details v-if="check.reason_present && check.reasons != null">
              <summary>查看接口返回的原始原因</summary>
              <pre>{{ JSON.stringify(check.reasons, null, 2) }}</pre>
            </details>
            <p v-else>接口未提供未发布原因字段内容。</p>
          </template>
        </article>
      </section>
      <p v-if="pollError" class="error-box review-error">{{ pollError }}</p>
      <div class="review-dialog-footer">
        <RouterLink
          class="btn"
          :to="{ path: `/prelisting/${selected.batch_id}`, query: { sku: selected.platform_sku } }"
          >进入批次查看 / 修改资料</RouterLink
        ><button
          v-if="canPoll"
          class="btn primary"
          :disabled="busy || batchRetrying || !selected.can_refresh"
          @click="poll([selected])"
        >
          {{ busy ? '查询中…' : '查询平台进度' }}
        </button>
      </div>
    </template>
  </dialog>
</template>
<style scoped>
.review-stock-note {
  display: grid;
  gap: 4px;
  margin: 10px 0;
  padding: 10px 12px;
  border-radius: 9px;
  background: #edf3f8;
  color: #526d83;
  font-size: 13px;
  line-height: 1.6;
}
.review-stock-note.pending {
  background: #fff5e6;
  color: #946526;
}

.review-counters {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 12px;
  margin: 24px 0;
}
.review-counter {
  text-align: left;
  border: 1px solid #dce3eb;
  border-radius: 14px;
  background: #fff;
  padding: 18px;
  color: #53657a;
}
button.review-counter {
  cursor: pointer;
}
.review-counter span {
  display: block;
  font-size: 14px;
}
.review-counter strong {
  display: block;
  font-size: 30px;
  line-height: 1.2;
  margin-top: 12px;
  font-variant-numeric: tabular-nums;
}
.review-counter.chosen {
  border-color: #7593b7;
  box-shadow: 0 0 0 2px #7593b71a;
  background: #f3f7fc;
}
.review-panel {
  background: #fff;
  border: 1px solid #dce3eb;
  border-radius: 16px;
  overflow: hidden;
}
.review-toolbar {
  display: flex;
  gap: 12px;
  align-items: center;
  flex-wrap: wrap;
  padding: 20px 20px 12px;
}
.review-search {
  flex: 1;
  min-width: 220px;
  padding: 10px 12px;
  border: 1px solid #dce3eb;
  border-radius: 9px;
  background: #fafbfd;
  color: #34485e;
}
.review-history {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  white-space: nowrap;
}
.review-history input {
  width: 16px;
  height: 16px;
}
.review-actions {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: center;
  padding: 0 20px 12px;
  font-size: 13px;
  color: #63758a;
}
.review-note {
  font-size: 13px;
  color: #63758a;
  margin: 0;
  padding: 12px 20px;
  background: #f6f8fb;
  border-block: 1px solid #e5eaf0;
}
.retry-report {
  margin: 16px 20px;
  padding: 22px;
  border: 1px solid #e1e8f0;
  border-radius: 18px;
  background: linear-gradient(145deg, #fff 0%, #f8faff 100%);
  box-shadow: 0 10px 28px #243b530c;
}
.retry-report-heading { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.retry-report-heading h2 { margin: 4px 0 2px; color: #21344a; font-size: 19px; letter-spacing: -.02em; }
.retry-report-heading p { margin: 0; color: #718198; font-size: 13px; }
.retry-report-kicker { color: #8091a7; font-size: 10px; font-weight: 750; letter-spacing: .14em; }
.retry-report-total { display: grid; width: 54px; height: 54px; place-content: center; border-radius: 16px; background: #edf3ff; color: #3867b2; font-size: 20px; font-weight: 750; text-align: center; }
.retry-report-total small { display: inline; margin-left: 2px; font-size: 11px; font-weight: 600; }
.retry-stat-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin: 18px 0; }
.retry-stat { position: relative; display: grid; grid-template-columns: 10px 1fr auto; align-items: center; gap: 6px 9px; min-height: 74px; padding: 12px; border: 1px solid #e5ebf2; border-radius: 13px; background: #fff; color: #52647a; font-size: 12px; }
.retry-stat strong { color: #263a52; font-size: 21px; line-height: 1; }
.retry-stat small { grid-column: 2 / 4; color: #8694a6; font-size: 11px; }
.retry-stat-mark { width: 8px; height: 8px; border-radius: 50%; background: #8293a9; }
.retry-stat.queued .retry-stat-mark { background: #5883c5; }
.retry-stat.accepted .retry-stat-mark { background: #36a57c; }
.retry-stat.failed .retry-stat-mark { background: #dd6864; }
.retry-stat.unknown .retry-stat-mark { background: #d69b3d; }
.retry-details { overflow: hidden; border: 1px solid #e5ebf2; border-radius: 12px; background: #fff; }
.retry-details summary { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 13px 15px; color: #33475e; cursor: pointer; font-size: 13px; font-weight: 650; list-style: none; }
.retry-details summary::-webkit-details-marker { display: none; }
.retry-details-count { color: #8090a3; font-size: 12px; font-weight: 500; }
.retry-details[open] .retry-details-count span { display: inline-block; transform: rotate(180deg); }
.retry-result-list { display: grid; gap: 8px; max-height: 360px; overflow: auto; margin: 0; padding: 0 10px 10px; list-style: none; }
.retry-result { padding: 11px 12px; border: 1px solid #e9eef4; border-radius: 10px; background: #fbfcfe; }
.retry-result-main { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.retry-result-identity { display: flex; flex-wrap: wrap; align-items: baseline; gap: 5px 10px; min-width: 0; }
.retry-result-identity strong { color: #30445d; font-size: 13px; overflow-wrap: anywhere; }
.retry-result-identity span { color: #8290a2; font-size: 12px; }
.retry-result-state { flex: 0 0 auto; padding: 3px 8px; border-radius: 999px; background: #edf2f8; color: #61758f; font-size: 11px; font-weight: 650; }
.retry-result-state.queued { background: #edf3ff; color: #426eaf; }
.retry-result-state.accepted { background: #e8f7f1; color: #24815f; }
.retry-result-state.failed { background: #fff0ef; color: #b34e4a; }
.retry-result-state.unknown { background: #fff6e7; color: #9d6d1d; }
.retry-result p { margin: 7px 0 0; color: #697b91; font-size: 12px; line-height: 1.6; white-space: pre-line; overflow-wrap: anywhere; }
.retry-report-footnote { margin: 12px 2px 0; color: #8290a2; font-size: 11px; }
.review-actions .actions { flex-wrap: wrap; }
.review-table-wrap {
  overflow: auto;
}
.review-table {
  width: 100%;
  border-collapse: collapse;
  text-align: left;
}
.review-table th {
  background: #fafbfd;
  font-size: 13px;
  color: #6a7c91;
  padding: 14px 18px;
  white-space: nowrap;
}
.review-table td {
  padding: 20px 18px;
  border-top: 1px solid #e7ecf2;
  vertical-align: top;
  font-size: 14px;
}
.review-table td strong,
.review-table td small,
.review-product code {
  display: block;
}
.review-table td small {
  font-size: 12px;
  line-height: 1.6;
  margin-top: 6px;
  color: #6a7c91;
}
.review-product {
  min-width: 310px;
  max-width: 450px;
  overflow-wrap: anywhere;
}
.review-product-summary {
  display: flex;
  align-items: flex-start;
  gap: 14px;
}
.review-product-photo {
  flex: 0 0 84px;
  width: 84px;
  height: 84px;
  padding: 5px;
  overflow: hidden;
  border: 1px solid #dce5ee;
  border-radius: 12px;
  background: #f7f9fc;
}
button.review-product-photo:hover {
  border-color: #8da9c5;
  background: #edf3f9;
}
.review-product-photo :deep(img) {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: contain;
  border-radius: 7px;
}
.review-product-photo :deep(.image-placeholder) {
  width: 100%;
  height: 100%;
  min-height: 0;
  padding: 4px;
  font-size: 10px;
  text-align: center;
}
.review-product-copy {
  min-width: 0;
  flex: 1;
}
.review-detail-product {
  margin: 20px 0;
  align-items: center;
}
.review-detail-product h3 {
  margin: 0;
  overflow-wrap: anywhere;
}
.review-product strong {
  line-height: 1.6;
  margin-bottom: 8px;
}
.review-product code {
  color: #456281;
  font-size: 13px;
}
.review-outcome {
  min-width: 220px;
  max-width: 340px;
}
.review-outcome p {
  margin: 9px 0 0;
  color: #53657a;
  font-size: 13px;
  line-height: 1.7;
}
.review-status {
  display: inline-flex;
  align-items: center;
  padding: 5px 10px;
  border-radius: 7px;
  background: #edf3fa;
  font-size: 13px;
  font-weight: 600;
  color: #49698e;
}
.success {
  color: #237154 !important;
}
.danger {
  color: #b84a49 !important;
}
.warning {
  color: #9b6a20 !important;
}
.review-status.success {
  background: #eaf6ef;
}
.review-status.danger {
  background: #fcefee;
}
.review-status.warning {
  background: #fff5e4;
}
.review-time {
  min-width: 190px;
}
.review-feed {
  display: block;
  font-size: 11px;
  color: #6a7c91;
  margin-top: 9px;
  max-width: 220px;
  overflow-wrap: anywhere;
}
.review-row-actions {
  display: grid;
  gap: 8px;
  min-width: 88px;
}
.review-row-actions .detail-link {
  text-align: center;
  font-size: 12px;
}
.review-page-jump { display: flex; align-items: center; gap: 8px; }
.review-page-jump input { width: 72px; padding: 7px 8px; border: 1px solid #cbd5e1; border-radius: 6px; }
.review-pagination {
  flex-wrap: wrap;
  display: flex;
  gap: 10px;
  justify-content: flex-end;
  align-items: center;
  border-top: 1px solid #e7ecf2;
  padding: 16px 20px;
  font-size: 13px;
}
.review-pagination span {
  margin-right: auto;
  color: #6a7c91;
}
.review-empty {
  text-align: center;
  color: #6a7c91;
  padding: 60px 24px;
}
.review-empty h2 {
  font-size: 18px;
  color: #42586e;
}
.review-empty .icon {
  width: 32px;
  height: 32px;
}
.review-error {
  white-space: pre-line;
}
.review-panel > .error-box,
.review-panel > .notice {
  margin: 12px 20px;
}
.review-dialog {
  width: min(760px, calc(100vw - 32px));
  max-height: 90vh;
  border: 1px solid #dce3eb;
  border-radius: 18px;
  padding: 28px;
  color: #34485e;
  box-sizing: border-box;
}
.review-retry-dialog {
  width: min(480px, calc(100vw - 32px));
}
.review-dialog::backdrop {
  background: #20344a66;
  backdrop-filter: blur(4px);
}
.review-dialog-heading {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
}
.review-dialog-heading h2 {
  margin: 4px 0 20px;
}
.review-dialog h3 {
  font-size: 16px;
  line-height: 1.6;
}
.review-dialog p {
  line-height: 1.7;
}
.review-facts {
  display: grid;
  grid-template-columns: 110px 1fr;
  font-size: 14px;
  gap: 12px;
  margin: 24px 0;
}
.review-facts dt {
  color: #718298;
}
.review-facts dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.review-reasons {
  border: 1px solid #ecd5d4;
  background: #fff8f7;
  border-radius: 12px;
  padding: 16px;
}
.review-reasons ul {
  padding-left: 20px;
  line-height: 1.8;
}
.review-reasons pre {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: 12px;
}
.publication-evidence { margin-top: 20px; padding: 16px; border: 1px solid #dce3eb; border-radius: 12px; background: #f8faff; }
.publication-evidence article { border-top: 1px solid #e1e8ef; padding-top: 12px; margin-top: 12px; }
.publication-evidence small { display: block; color: #718298; margin-top: 4px; }
.publication-evidence p { font-size: 13px; overflow-wrap: anywhere; }
.publication-evidence summary { cursor: pointer; font-size: 13px; }
.publication-evidence pre { max-height: 240px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 12px; }
.review-dialog-footer {
  display: flex;
  gap: 12px;
  justify-content: flex-end;
  margin-top: 24px;
}
@media (max-width: 1100px) {
  .review-counters {
    grid-template-columns: repeat(3, 1fr);
  }
}
@media (max-width: 640px) {
  .review-counters {
    grid-template-columns: repeat(2, 1fr);
    gap: 8px;
  }
  .review-toolbar,
  .review-actions {
    align-items: stretch;
    flex-direction: column;
  }
  .review-dialog {
    padding: 20px;
  }
  .review-dialog-footer {
    flex-direction: column;
  }
  .retry-report { margin: 12px; padding: 16px; border-radius: 14px; }
  .retry-stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  .retry-stat { min-height: 68px; padding: 10px; }
}
</style>

// 批量准备同时管理后端生成任务和本地来源采集。
// 回执须送回原批次，避免并行批次串用结果。
import { publishingApi } from '../api/publishing';
import type { AIChannel, GenerationJob, ListingDocument } from '../api/publishing';
import { collectAndResume } from './listingSourceSession';
import { listingIssuePath } from './reviewIssues';
import { sourceInfo } from './productSources';
import { errorMessage, plain, safeUrl } from './display';

/** 一个批次在生成或核验中的进度、错误和任务关联。 */
export interface BatchPreparationResult {
  id: string;
  state:
    | 'waiting'
    | 'starting'
    | 'awaiting_sources'
    | 'queued'
    | 'running'
    | 'complete'
    | 'review'
    | 'failed'
    | 'skipped';
  message: string;
  jobId?: string;
  problems?: BatchSkuProblem[];
  review?: { passed: number; total: number };
  stockFill?: { count: number; revision: number; validationId: string };
  errors?: string[];
}
/** 同一 SKU 的修正入口保留正式字段路径，以及本变体对应的来源链接。 */
export interface BatchSkuProblem {
  sku: string;
  title: string;
  catalogPath: string;
  sourceUrl: string;
  fields: { path: string; label: string; messages: string[] }[];
}
type Update = /* 回传单个批次更新的回调约定。 */ (result: BatchPreparationResult) => void;
/** 判定批次是否仍在采集、排队或生成阶段。 */
export const activeGeneration = (state: string) => ['queued', 'running'].includes(state);

// Limit HTTP fan-out too; the server owns the durable generation queue and quotas.
/** 以有限并发处理勾选的多个批次，逐项传给上层操作。 */
export async function forEachBatch<T>(items: T[], work: /* 接收待处理批次 ID 的异步工作约定。 */ (item: T) => Promise<void>) {
  let next = 0;
  await Promise.all(
    Array.from({ length: Math.min(2, items.length) }, /* 每个并行执行者从同一游标取下一批，防止重复派发。 */ async () => {
      while (next < items.length) await work(items[next++]!);
    }),
  );
}

/** 识别应停止继续派发其他批次的错误。 */
function stopAfter(error: unknown) {
  const status = error instanceof Error && 'status' in error ? Number(error.status) : 0;
  return error instanceof TypeError || [401, 403, 429, 502, 503, 504].includes(status);
}

/** 统计一份刊登文档逐行校验的通过数及原因。 */
export function validationResult(id: string, doc: ListingDocument): BatchPreparationResult {
  const entries = Object.entries(doc.validation.rows || {});
  const valid = entries.filter(/* 仅统计通过校验的结果。 */ ([, result]) => result.valid).length;
  const problems: BatchSkuProblem[] = [];
  const errors: string[] = [];
  for (const [sku, result] of entries) {
    if (!result.errors.length) continue;
    const row = doc.rows.find(r => r.platform_sku === sku);
    const item = doc.basis?.items.find(i => i.listing_id === row?.listing_id);
    const matches = item?.variants.filter(v => v.platform_sku === sku) || [];
    const variant = matches.length === 1 ? matches[0] : undefined;
    const asin = variant?.asin?.trim().toUpperCase();
    const supplierUrl = safeUrl(variant?.content?.source_url);
    const amazon = item?.source === 'Amazon_CA' || item?.source === 'Amazon';
    const sourceUrl = amazon
      ? (asin && /^[A-Z0-9]{10}$/.test(asin)
          ? `https://www.amazon.${item.source === 'Amazon_CA' ? 'ca' : 'com'}/dp/${asin}` : '')
      : (supplierUrl.startsWith('http') ? supplierUrl : '');
    const fields: BatchSkuProblem['fields'] = [];
    for (const issue of result.errors) {
      for (const detail of issue.details?.length ? issue.details : [issue]) {
        const raw = detail.path || issue.path;
        const path = listingIssuePath(raw, doc.marketplace);
        const key = path.replace(/^(visible|orderable|extra)\./i, '').split(/[.\[]/)[0] || '';
        const label = doc.labels[raw] || doc.labels[path] || doc.labels[key] || (key === 'target_stock' ? '目标库存' : key) || '资料';
        let field = fields.find(f => f.path === path);
        if (!field) { field = {path, label, messages: []}; fields.push(field); }
        if (!field.messages.includes(detail.message)) field.messages.push(detail.message);
        errors.push(`${sku} · ${label}：${detail.message}`);
      }
    }
    problems.push({sku, fields, sourceUrl, title:plain(typeof row?.visible?.productName === 'string' ? row.visible.productName : item?.title || ''),
      catalogPath: row?.listing_id ? sourceInfo(item?.source).detail + encodeURIComponent(row.listing_id) : ''});
  }
  const complete =
    doc.rows.length > 0 &&
    entries.length === doc.rows.length &&
    valid === doc.rows.length &&
    doc.validation.current !== false;
  return {
    id,
    problems, review: {passed:valid, total:doc.rows.length},
    state: complete ? 'complete' : 'review',
    message: `审核${complete ? '通过' : '未通过'}：${valid} / ${doc.rows.length} 个 SKU 通过`,
    ...(doc.validation.current && doc.validation.id && doc.validation.missing_stock_count
      ? {stockFill: {count: doc.validation.missing_stock_count, revision: doc.revision, validationId: doc.validation.id}}
      : {}),
    errors: [...new Set(errors)],
  };
}

/** 从后端生成报告提取可展示的批次状态与逐 SKU 错误。 */
export function generationResult(id: string, job: GenerationJob): BatchPreparationResult {
  const rows = Object.entries(job.report.rows);
  const issues = rows.flatMap(/* 为每行生成可追溯到 SKU 的问题摘要。 */ ([sku, row]) =>
    row.issues.map(/* 将所属 SKU 与问题文字一起显示。 */ (issue) => `${sku}：${issue.message}`),
  );
  return {
    id,
    jobId: job.id,
    state:
      job.state === 'interrupted'
        ? 'failed'
        : job.state === 'complete' && issues.length
          ? 'review'
          : job.state,
    message: job.message,
    errors: [...new Set(issues)],
  };
}

/** 先为勾选批次入队，再按批次交接本机采集回执，避免跨任务混用。 */
export async function runBatchPreparation(
  ids: string[],
  mode: 'generate' | 'validate',
  signal: AbortSignal,
  update: Update,
  channel?: AIChannel,
) {
  let stopped = false;
  let sourcesStopped = false;
  const sources: { id: string; job: GenerationJob }[] = [];
  await forEachBatch([...new Set(ids)], /* 停止、取消或未知结果时跳过后续请求，其他批次按队列处理。 */ async (id) => {
    if (stopped || signal.aborted) {
      update({ id, state: 'skipped', message: '未开始，请确认前面任务的结果后再操作' });
      return;
    }
    update({
      id,
      state: 'starting',
      message: mode === 'generate' ? '正在加入 AI 生成队列…' : '正在审核刊登资料…',
    });
    try {
      const status = await publishingApi.generation(id, signal);
      signal.throwIfAborted();
      if (mode === 'generate') {
        const option = status.channels?.find(item => item.channel === channel);
        if (status.channels?.length && !channel) throw new Error('请先选择填充模型');
        if (channel && !option?.configured) throw new Error('所选 AI 模型尚未配置');
        if (!channel && !status.ai.configured) throw new Error('尚未配置 AI，请联系管理员');
        const active = status.job && ['awaiting_sources', 'queued', 'running'].includes(status.job.state) ? status.job : null;
        if (active && channel && (active.report.ai_channel ? active.report.ai_channel !== channel : active.report.model !== option?.model)) {
          update({ id, state: 'skipped', message: '该批次已有其他模型的任务，结束后可重新填充' });
          return;
        }
        const job = active ?? await publishingApi.generate(id, channel);
        update(generationResult(id, job));
        if (job.state === 'awaiting_sources') sources.push({ id, job });
      } else {
        if (status.job && ['awaiting_sources', 'queued', 'running'].includes(status.job.state)) {
          update({ id, state: 'skipped', message: '该批次正在采集或生成，请完成后再批量审核' });
          return;
        }
        const doc = await publishingApi.read(id);
        signal.throwIfAborted();
        if (!doc) throw new Error('尚未填写刊登资料，请先执行 AI 批量填充');
        update(validationResult(id, await publishingApi.validate(id, doc.revision)));
      }
    } catch (error) {
      stopped ||= stopAfter(error) || signal.aborted;
      // A rejected enqueue must not strand already accepted source-waiting jobs.
      const quota = error instanceof Error && 'status' in error && Number(error.status) === 429;
      sourcesStopped ||= (stopAfter(error) && !quota) || signal.aborted;
      update({ id, state: 'failed', message: errorMessage(error) });
    }
  });
  await resumeBatchSources(sources, signal, update, sourcesStopped);
}

// 全部缺资料的批次直接采集；混合批次先生成，轮询到同一任务等待图文时再串行采集。
export async function resumeBatchSources(
  sources: { id: string; job: GenerationJob }[], signal: AbortSignal, update: Update, sourcesStopped = false,
) {
  for (const { id, job } of sources) {
    if (job.state !== 'awaiting_sources' || job.batch_id !== id || job.report.source_busy) continue;
    if (sourcesStopped || signal.aborted) {
      update({
        ...generationResult(id, job),
        message: '等待本机采集，可打开批次继续；未重复创建任务',
      });
      continue;
    }
    try {
      const resumed = await collectAndResume(id, job, signal,
        message => update({ id, jobId: job.id, state: 'awaiting_sources', message }));
      update(generationResult(id, resumed));
    } catch (error) {
      sourcesStopped ||= stopAfter(error) || signal.aborted;
      update({
        id,
        jobId: job.id,
        state: 'awaiting_sources',
        message: `${errorMessage(error)}；可打开批次继续采集`,
      });
    }
  }
}

// 约定草稿行、任务进度和平台尝试的返回结构。
// 后续操作同时携带批次和相应版本或 SKU 选择。
import { request } from './client';
import type { PricePlan, PrelistingPreview, PrelistingChanges, ListingStore } from './types';

/** 表示编辑器需要的 JSON 规格片段，包括嵌套属性、枚举及条件约束。 */
export interface JsonSchema {
  type?: string;
  title?: string;
  description?: string;
  comments?: string;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  enum?: (string | number | boolean)[];
  items?: JsonSchema;
  minLength?: number;
  maxLength?: number;
  minItems?: number;
  maxItems?: number;
  minimum?: number;
  maximum?: number;
  multipleOf?: number;
  format?: string;
  /** 保留官方规格新出现的关键字，读取扩展字段时由调用方先判断值的类型。 */
  [key: string]: unknown;
}
/** 一条平台 SKU 的可编辑草稿，区分身份、商品类型和可发布字段。 */
export type AmazonCost = { original_price: string; shipping_fee: string };

export interface ListingRow {
  platform_sku: string;
  listing_id: string;
  source_sku: string;
  product_type: string;
  fulfillment_center_id: string;
  target_stock?: number | null;
  ca_lag_days?: number | null;
  variant_manual?: boolean;
  variant_reviewed_fields?: string[];
  variant_values?: Record<string, unknown>;
  identification: {
    mode: 'identifier' | 'exemption';
    type: 'GTIN' | 'UPC' | 'EAN' | 'ISBN';
    value: string;
    submission_id: string;
  };
  visible: Record<string, unknown>;
  orderable: Record<string, unknown>;
  extra: Record<string, unknown>;
}
/** 定位刊登或校验问题的字段路径及原因。 */
export interface Issue {
  platform_sku?: string;
  path: string;
  message: string;
  code?: string;
  details?: { path: string; message: string }[];
}
/** 按 SKU 返回公网图片的实际检查结果及草稿版本。 */
export interface ImageDiagnostics {
  checked_at: string;
  submission: { attempt_id: string; submitted_at: string; feed_id: string; state: string; result_status: string } | null;
  submitted_summary: { total: number; passed: number };
  platform_sku: string;
  revision: number;
  preview_url: string;
  current_url: string;
  changed_since_submission: boolean;
  error: string;
  checks: {
    label: string; url: string; ok: boolean; pending?: boolean; message: string;
    content_type?: string; mode?: string; download_ms?: number; head_status?: number | null; get_status?: number | null;
    width?: number; height?: number; format?: string; bytes?: number;
  }[];
}
/** 加拿大税务矩阵中的一条可检索编码及说明。 */
export interface CanadaTaxCode {
  code: number;
  description: string;
  path: string[];
  genre_name: string;
  source_row: number;
  available: boolean;
}
/** 税务矩阵分页查询结果，保留来源与可用条目。 */
export interface CanadaTaxCodes {
  source: { version: string; count: number; sheet: string; filename: string };
  items: CanadaTaxCode[];
  total: number;
  offset: number;
}
/** 记录单 SKU 的接收、发布及相关操作结果。 */
export interface ListingResult {
  status: string;
  message: string;
  stock_message?: string;
  stock_verified?: boolean;
  lag_time?: { days: number; state: string; message: string; feed_id?: string };
  published_status?: string;
  publication_checks?: {
    endpoint: 'item' | 'items'; checked_at: string; sku?: string;
    published_status?: string | null; reason_present?: boolean; reasons?: unknown; error?: string;
  }[];
  errors: { code: string; message: string; original: string }[];
  attempt_id?: string;
}
/** 一次平台提交的本地回执，关联 feed、处理状态与逐行结果。 */
export interface Attempt {
  id: string;
  state: string;
  feed_id: string;
  store_id: number;
  partner_id: string;
  message: string;
  created_at: string;
  updated_at: string;
  skus: string[];
  results: Record<string, ListingResult>;
  parts?: Pick<Attempt, 'id' | 'state' | 'message' | 'feed_id' | 'skus'>[];
  polling?: { state: string; next_at: number; tries: number; last_error: string } | null;
}
/** 描述变体维度如何映射到已选类目的正式字段。 */
export interface ListingVariantRule {
  source: string;
  target: string;
  method: string;
  reason: string;
  source_values: Record<string, string>;
  values: Record<string, unknown>;
}
/** 同一来源父商品在目标店铺的变体集合、维度和重试范围。 */
export interface ListingVariantGroup {
  can_auto_match?: boolean;
  axis_editable_skus?: string[];
  retry_skus?: string[];
  submission_mode?: 'together' | 'individual' | 'pending';
  listing_id: string;
  group_id: string;
  axes: string[];
  allowed_axes: string[];
  primary_sku: string;
  rule_mappings?: ListingVariantRule[];
  manual?: boolean;
  spec_ready?: boolean;
  skus: string[];
  members: {
    platform_sku: string;
    source_sku: string;
    values: Record<string, unknown>;
    primary: boolean;
    in_batch: boolean;
  }[];
  errors: Issue[];
  warnings?: string[];
  locked: boolean;
}
/** 单个批次的完整草稿与版本，汇集来源、逐行校验及提交历史。 */
export interface ListingDocument {
  source_details_deferred?: boolean;
  creation_changes?: PrelistingChanges | null;
  creation_changed_ids?: string[];
  stock_binding?: { partner: string; revision: number } | null;
  marketplace?: 'US' | 'CA';
  currency?: 'USD' | 'CAD';
  canada_specs_ready?: boolean;
  canada_specification?: { version: string; product_types: number; source: { kind: string; verified_at?: string } } | null;
  variant_groups?: ListingVariantGroup[];
  source_price_reviews?: Record<
    string,
    {
      at: string;
      actor_id: number | null;
      price: number;
      original_price?: string;
      shipping_fee?: string | null;
      multiplier?: string;
      method?: string;
    }
  >;
  identifier_pool?: { total: number; available: number };
  requirements?: Record<string, { visible?: string[]; orderable?: string[] }>;
  specs?: Record<string, ListingSpec>;
  revision: number;
  version: string;
  rows: ListingRow[];
  labels: Record<string, string>;
  store: ListingStore;
  brand: string;
  basis: PrelistingPreview;
  validation: {
    image_rechecks?: Record<string, { ok: boolean }>;
    advisory?: boolean;
    refresh_error?: string;
    id?: string;
    revision?: number;
    at?: number;
    partner_id?: string;
    binding_revision?: number;
    valid_count?: number;
    missing_stock_count?: number;
    current?: boolean;
    rows?: Record<string, { valid: boolean; errors: Issue[]; diagnostic_only?: boolean }>;
  };
  results: Record<string, ListingResult>;
  attempts: Attempt[];
  updated_at: string;
}
/** 平台商品类型目录中的选项，供共享类目选择使用。 */
export interface ProductType {
  name: string;
  category: string;
  group: string;
  description: string;
}
/** 店铺可用于履约与库存的发货节点。 */
export interface ShipNode {
  id: string;
  name: string;
  type: string;
}
/** 当前市场及商品类型的完整规格和版本。 */
export interface ListingSpec {
  sections: Record<string, JsonSchema>;
  digest: string;
  labels?: Record<string, string>;
}
/** 持久化生成任务的状态与逐 SKU 的采集、填充及诊断报告。 */
export type AIChannel = 'gpt' | 'gemini';

export interface AIModelOption {
  channel: AIChannel;
  label: string;
  model: string;
  configured: boolean;
  key_count?: number;
  key_parallel?: number;
  total_parallel?: number | null;
  usage?: {
    active: number;
    waiting: number;
    cooling: number;
    available: number;
    per_key: {
      number: number; active: number; capacity: number; cooling: boolean;
      cooldown_reason?: string; cooldown_seconds?: number; timeout_streak?: number;
      recovery?: '' | 'pending' | 'probing';
    }[];
  };
}

export interface AIConfiguration {
  ai: { configured: boolean; model: string; host: string; channel?: string };
  channels?: AIModelOption[];
}

export interface GenerationJob {
  id: string;
  revision: number;
  batch_id: string;
  state: 'awaiting_sources' | 'queued' | 'running' | 'complete' | 'failed' | 'interrupted';
  message: string;
  report: {
    source_mode?: 'shared' | 'collect' | 'fill' | 'server';
    selected_skus?: string[] | null;
    source_busy?: boolean;
    source_replacements?: { old_sku: string; old_asin: string; asin: string; platform_sku: string; merged: boolean }[];
    collected_sources?: Record<string, string>;
    source_capture_ids?: Record<string, string>;
    sku_parallel?: number;
    retained?: number;
    recovered?: number;
    source_targets?: { platform_sku: string; listing_id: string; sku: string; asin: string }[];
    model?: string;
    ai_channel?: string;
    usage?: { purpose?: string; channel?: string; model?: string; fallback_from?: string }[];
    total?: number;
    validated_at?: number;
    rows: Record<
      string,
      {
        state: string;
        preparation_state?: string;
        brand_warning?: string;
        copy_warning?: string;
        title_warning?: string;
        collection?: { state: string; message?: string; listing_id?: string };
        source_collection?: { state: string; message?: string } & import('./types').FulfillmentPricing;
        image_collection?: import('./types').ImageCollection;
        vision?: { state: string; message?: string; warnings?: string[]; images?: string[] };
        rounds?: {
          state: string;
          message?: string;
          changes?: { path: string; before: unknown; after: unknown }[];
          rejected?: Issue[];
        }[];
        issues: Issue[];
        estimated?: number;
        review_fields?: Record<string, 'estimate' | 'visual_inference'>;
        fields: Record<
          string,
          {
            kind: string;
            value?: unknown;
            previous_value?: unknown;
            reason?: string;
            refs?: string[];
          }
        >;
      }
    >;
  };
}
/** 以 JSON 编码刊登写请求的参数。 */
const body = (method: string, data: unknown = {}) => ({
  method,
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(data),
});
/** 根据批次 ID 构造该批次的沃尔玛刊登接口前缀。 */
const path = (bid: string) => `/api/prelisting/batches/${encodeURIComponent(bid)}/walmart`;
export const publishingApi = {
  /** 查询指定平台 SKU 对应的主图及附图诊断。GET 请求，返回 ImageDiagnostics。 */
  imageDiagnostics: (bid: string, sku: string) =>
    request<ImageDiagnostics>(`/api/prelisting/batches/${bid}/walmart/image-diagnostics?sku=${encodeURIComponent(sku)}`),
  /** 检索本批对应加拿大市场的正式税码库。 */
  canadaTaxCodes: (bid: string, filters: { q?: string; offset?: number; code?: string }, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(filters)) if (value !== undefined) params.set(key, String(value));
    return request<CanadaTaxCodes>(path(bid) + '/canada/tax-codes?' + params, { signal });
  },
  fillKeepaPrices: (bid: string, revision: number, skus: string[]) =>
    request<{
      revision: number;
      prices: Record<string, { asin: string; base: string; price: string; currency: string; cached: boolean }>;
      issues: Record<string, string>;
      pause: string;
      retry_after: number;
    }>(path(bid) + '/fill-keepa-prices', body('POST', { revision, skus })),
  /** 按草稿版本确认指定 SKU 的来源价格。POST 请求，返回 ListingDocument。 */
  verifySourcePrice: (
    bid: string,
    revision: number,
    platform_sku: string,
    original_price?: string,
  ) =>
    request<ListingDocument>(
      path(bid) + '/verify-source-price',
      body('POST', { revision, platform_sku, ...(original_price ? { original_price } : {}) }),
    ),
  aiModels: (signal?: AbortSignal) => request<AIConfiguration>('/api/prelisting/ai-models', { signal }),
  /** 读取本批最近的生成任务及 AI 配置状态。GET 请求。 */
  generation: (bid: string, signal?: AbortSignal, detailSku?: string) =>
    request<AIConfiguration & { job: GenerationJob | null }>(path(bid) + '/generation' +
      (detailSku === undefined ? '' : `?detail_sku=${encodeURIComponent(detailSku)}`), { signal }),
  /** 启动本批资料生成并取得任务记录。POST 请求，返回 GenerationJob。 */
  generate: (bid: string, channel?: AIChannel, mode: 'shared' | 'collect' | 'fill' = 'shared', skus?: string[],
    action?: { resume_job_id: string } | { restart: true }) =>
    request<GenerationJob>(path(bid) + '/generation', body('POST', { channel, mode, skus, ...action })),
  /** 领取、续期或释放本页的补采执行权；首次领取返回已保存的回执。 */
  sourceSession: (bid: string, jid: string, action: 'claim' | 'renew' | 'release', token: string) =>
    request<{ completed?: Record<string, string>; targets?: GenerationJob['report']['source_targets'] }>(`${path(bid)}/generation/${encodeURIComponent(jid)}/source-session/${action}`,
      { method: 'POST', headers: { 'X-Generation-Session': token }, signal: AbortSignal.timeout(15000) }),
  /** 只允许当前采集会话交回全套回执，随后服务端继续生成。 */
  resumeSources: (bid: string, jid: string, captures: Record<string, string>, token: string, deferred: Record<string, string> = {}, collect_only = false) =>
    request<GenerationJob>(
      `${path(bid)}/generation/${encodeURIComponent(jid)}/sources`,
      { ...body('POST', { captures, deferred, collect_only }), headers: { 'Content-Type': 'application/json', 'X-Generation-Session': token } },
    ),
  /** 停止指定任务等待采集的阶段。POST 请求，返回 GenerationJob。 */
  cancelSources: (bid: string, jid: string, token = '') =>
    request<GenerationJob>(
      `${path(bid)}/generation/${encodeURIComponent(jid)}/cancel-sources`,
      { method: 'POST', headers: { 'X-Generation-Session': token } },
    ),
  /** Cooperatively stop AI generation, keeping all saved SKU progress for resume. */
  cancelGeneration: (bid: string, jid: string) =>
    request<GenerationJob>(`${path(bid)}/generation/${encodeURIComponent(jid)}/cancel`, { method: 'POST' }),
  /** 取得当前批次已有草稿，无可用文档时依接口契约处理。GET 请求，返回 ListingDocument | null。 */
  read: (bid: string, signal?: AbortSignal) => request<ListingDocument | null>(path(bid), { signal }),
  readEditor: (bid: string, signal?: AbortSignal) =>
    request<ListingDocument | null>(path(bid) + '?compact=true', { signal }),
  sourceDetail: (bid: string, revision: number, sku: string, signal: AbortSignal) =>
    request<PricePlan>(path(bid) + '/source-detail?revision=' + revision + '&sku=' + encodeURIComponent(sku), { signal }),
  openEditor: (bid: string, signal: AbortSignal, sku: string) =>
    request<AIConfiguration & { document: ListingDocument | null; job: GenerationJob | null }>(
      path(bid) + '/prepare?editor=true&compact=true&detail_sku=' + encodeURIComponent(sku), { ...body('POST'), signal },
    ),
  /** 依据预上架计划准备刊登草稿。POST 请求，返回 ListingDocument。 */
  prepare: (bid: string, signal?: AbortSignal) => request<ListingDocument>(path(bid) + '/prepare', { ...body('POST'), signal }),
  /** 上传目标店铺使用的加拿大官方规格文件。POST 请求，返回 ListingDocument。 */
  importCanadaSpecs: (bid: string, specifications: unknown) =>
    request<ListingDocument>(path(bid) + '/canada/specifications', body('POST', specifications)),
  /** 携带草稿版本保存人工修改后的行。PATCH 请求，返回 ListingDocument。 */
  save: (bid: string, doc: Pick<ListingDocument, 'revision' | 'version' | 'rows'> & { partial?: boolean; amazon_costs?: Record<string, AmazonCost> }) =>
    request<ListingDocument & { row_order?: string[] }>(
      path(bid) + (doc.partial ? '?compact=true&row_delta=true' : '?compact=true'),
      body('PATCH', { revision: doc.revision, version: doc.version, rows: doc.rows, partial: doc.partial, amazon_costs: doc.amazon_costs }),
    ),
  saveDraftStock: (bid: string, revision: number, skus: string[], quantity: number) =>
    request<{ revision: number; updated_at: string; changed: string[] }>(
      path(bid) + '/draft-stock', body('PATCH', { revision, skus, quantity }),
    ),
  removeSku: (bid: string, revision: number, platform_sku: string) =>
    request<ListingDocument>(path(bid) + '/remove-sku', body('POST', { revision, platform_sku })),
  refreshSource: (bid: string, revision: number) =>
    request<ListingDocument>(path(bid) + '/refresh-source', body('POST', { revision })),
  /** 读取与目标店铺市场相符的类目目录。POST 请求。 */
  taxonomy: (bid: string, signal?: AbortSignal) =>
    request<{ items: ProductType[] }>(path(bid) + '/taxonomy', { ...body('POST'), signal }),
  /** 获取店铺可用的发货节点。POST 请求。 */
  nodes: (bid: string, signal?: AbortSignal) => request<{ items: ShipNode[] }>(path(bid) + '/nodes', { ...body('POST'), signal }),
  /** 按当前商品行与类型请求正式字段规格。POST 请求，返回 ListingSpec。 */
  spec: (bid: string, row: ListingRow, signal?: AbortSignal) =>
    request<ListingSpec>(path(bid) + '/spec', { ...body('POST', row), signal }),
  /** 按草稿版本校验当前选择的 SKU，返回更新后的文档和逐行结论。POST 请求，返回 ListingDocument。 */
  validate: (bid: string, revision: number, skus?: string[], takeOverWaitingRepair = false, retryUnchanged = false) =>
    request<ListingDocument>(path(bid) + '/validate?compact=true', body('POST', { revision, ...(skus ? { skus } : {}),
      ...(takeOverWaitingRepair ? { take_over_waiting_repair: true } : {}),
      ...(retryUnchanged ? { retry_unchanged: true } : {}) })),
  /** 按本次正式校验定位缺失库存，服务端按版本更新可编辑行。 */
  fillMissingStock: (bid: string, revision: number, validationId: string, quantity: number) =>
    request<{ updated: number; revision: number }>(path(bid) + '/fill-missing-stock',
      body('POST', { revision, validation_id: validationId, quantity })),
  /** 提交本次选择及请求标识，返回可追踪的平台提交尝试。POST 请求，返回 Attempt。 */
  submit: (bid: string, doc: ListingDocument, skus: string[], key: string, retryAttemptId?: string | Record<string, string>) =>
    request<Attempt>(
      path(bid) + '/submit',
      body('POST', {
        revision: doc.revision,
        validation_id: doc.validation.id,
        request_key: key,
        ...(typeof retryAttemptId === 'string' ? { retry_attempt_id: retryAttemptId }
          : retryAttemptId ? { retry_attempts: retryAttemptId } : {}),
        skus,
        confirm_store_id: doc.store.id,
        confirm_partner_id: doc.validation.partner_id,
      }),
    ),
  /** 按本批当前保存的目标数量核对平台实际商品并回读库存。 */
  syncStock: (bid: string, doc: ListingDocument, sku: string) =>
    request<{ status: 'verified' | 'unchanged' | 'pending' | 'skipped'; message: string }>(
      `/api/store-items/${doc.store.id}/batch-stock/${encodeURIComponent(bid)}`,
      body('POST', { sku, revision: doc.revision, partner: doc.stock_binding?.partner,
        binding_revision: doc.stock_binding?.revision, request_id: crypto.randomUUID() })),
  /** 刷新单个提交尝试对应的 feed 与商品结果。POST 请求，返回 Attempt。 */
  refresh: (bid: string, aid: string) =>
    request<Attempt>(`${path(bid)}/attempts/${encodeURIComponent(aid)}/refresh`, body('POST')),
  /** 人工核对后，把已知 feed 与结果不确定的原尝试关联。POST 请求，返回 Attempt。 */
  reconcile: (bid: string, aid: string, feed_id: string) =>
    request<Attempt>(
      `${path(bid)}/attempts/${encodeURIComponent(aid)}/reconcile`,
      body('POST', { feed_id }),
    ),
};

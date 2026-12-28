// 将商品选择、店铺及草稿操作转换为预上架 API 请求，批次标识贯穿预览后的后续操作。
import { request } from './client';
import type {
  ListingStore,
  PlanInput,
  PrelistingPreview,
  PrelistingBatch,
  BatchPage,
  TemplateOptions,
  PrelistingSelection,
  PrelistingSelectionItem,
  PreviewBaseline,
} from './types';
/** 把对象编码为指定写入方法使用的 JSON 请求选项。 */
const json = (method: string, data: unknown) => ({
  method,
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(data),
});
/** 最新一轮任务的 SKU 计数；旧任务可能缺少可还原的来源进度。 */
export interface BatchGenerationProgress {
  collect_only?: boolean;
  state: 'awaiting_sources' | 'queued' | 'running' | 'complete' | 'interrupted' | 'failed';
  total: number | null;
  sources: number | null;
  filled: number;
}

export interface BatchSkuProgress {
  products: number;
  skus: number;
  checked: number;
  passed: number;
  validation: 'pending' | 'stale' | 'current';
  generation: BatchGenerationProgress | null;
}

export type BatchSummary = Omit<PrelistingBatch, 'preview'> & {
  preview: Pick<PrelistingPreview, 'sku_rule'>;
};

export const prelistingApi = {
  /** 一次读取当前页批次的采集与填充进度，不触发任务调度。 */
  generationProgress: (ids: string[], signal: AbortSignal) =>
    request<Record<string, BatchSkuProgress>>('/api/prelisting/generation-progress?include_checks=true&' +
      new URLSearchParams(ids.map(id => ['ids', id])).toString(), { signal }),
  /** 读取运营可选择的本地刊登店铺列表。GET 请求，返回 ListingStore[]。 */
  stores: (signal?: AbortSignal) => request<ListingStore[]>('/api/listing-stores', { signal }),
  /** 登记店铺及平台名称，并可指定店铺编码。 */
  addStore: (name: string, marketplace_name: string, sku_code?: string) =>
    request<ListingStore>(
      '/api/listing-stores',
      json('POST', { name, marketplace_name, sku_code }),
    ),
  /** 按店铺 ID 更新是否参与预上架选择。 */
  setStoreActive: (id: number, active: boolean) =>
    request(`/api/listing-stores/${id}`, json('PATCH', { active })),
  /** 保存本店用于分配平台 SKU 的店铺代码。 */
  setStoreCode: (id: number, sku_code: string) =>
    request(`/api/listing-stores/${id}`, json('PATCH', { sku_code })),
  /** 把勾选或跨页筛选解析为实际商品和子项列表。 */
  selection: (input: PrelistingSelection, signal?: AbortSignal) =>
    request<{ items: PrelistingSelectionItem[]; total: number }>('/api/prelisting/selection', {
      ...json('POST', input),
      signal,
    }),
  /** 按店铺、选品和价格设置生成建批前预览。 */
  preview: (input: PlanInput, signal?: AbortSignal) =>
    request<PrelistingPreview>('/api/prelisting/preview', { ...json('POST', input), signal }),
  /** 查询所选商品可复用的已保存模板。 */
  templates: (input: PlanInput, signal?: AbortSignal) =>
    request<TemplateOptions>('/api/prelisting/templates', { ...json('POST', input), signal }),
  /** 携带请求键及预览摘要建批，使服务端能检查重传与预览过期。 */
  create: (input: PlanInput, preview_hash: string, request_key: string, preview_baseline?: PreviewBaseline) =>
    request<PrelistingBatch>(
      '/api/prelisting/batches',
      json('POST', { ...input, preview_hash, request_key, preview_baseline }),
    ),
  /** 按筛选与页码获取批次列表。 */
  batches: (
    page = 1,
    signal?: AbortSignal,
    filters: {
      status?: string;
      store_id?: string;
      q?: string;
      trash?: string;
      created_from?: string;
      created_to?: string;
    } = {},
  ) =>
    request<BatchPage>(
      '/api/prelisting/batches?' + new URLSearchParams({ page: String(page), ...filters }),
      { signal },
    ),
  /** 针对所选批次执行同一删除或恢复动作。 */
  bulkAction: (ids: string[], action: 'delete' | 'restore') =>
    request<{ changed: number }>(
      '/api/prelisting/batches/bulk-action',
      json('POST', { ids, action }),
    ),
  summary: (id: string, signal: AbortSignal) =>
    request<BatchSummary>(`/api/prelisting/batches/${encodeURIComponent(id)}?summary=true`, { signal }),
  /** 按 ID 读取批次详情及冻结的商品范围。 */
  batch: (id: string, signal?: AbortSignal) =>
    request<PrelistingBatch>(`/api/prelisting/batches/${encodeURIComponent(id)}`, { signal }),
  /** 对单一批次执行确认、升级等指定操作。 */
  action: (id: string, action: 'confirm' | 'cancel' | 'upgrade_skus') =>
    request<PrelistingBatch>(
      `/api/prelisting/batches/${encodeURIComponent(id)}/action`,
      json('POST', { action }),
    ),
};

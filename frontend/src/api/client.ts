// 封装商品库请求、会话信息和结构化错误。
// 保留 HTTP 状态与字段详情，界面才能区分重试、登录及人工修改。
import type {
  ImageCollection,
  SourceCapture,
  ImportRecord,
  ImportContext,
  ImportResult,
  ProductDetail,
  ProductPage,
  Stats,
  SellerBlock,
  SellerBlockPage,
} from './types';
import { clearSession, csrfToken, useAuth } from '../composables/useAuth';

export class ApiError extends Error {
  /** 保存 HTTP 状态及可读原因，供界面按错误类型决定登录、重试或修正。 */
  constructor(
    message: string,
    public readonly status: number,
    public readonly notStarted = false,
    public readonly retryAfter = 3,
  ) {
    super(message);
  }
}

/** 发送同源 API 请求，写操作附上当前 CSRF 令牌，失败时解析状态与服务端错误。 */
export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  let config = options;
  if (options?.method && !['GET', 'HEAD'].includes(options.method) && csrfToken()) {
    // 复制调用方提供的请求头再附上当前会话的 CSRF 令牌，避免覆写原有的内容类型等信息。
    const headers = new Headers(options.headers);
    headers.set('X-CSRF-Token', csrfToken());
    config = { ...options, headers };
  }
  const response = await fetch(path, config);
  if (!response.ok) {
    if (
      response.status === 401 &&
      path !== '/api/auth/login' &&
      typeof window !== 'undefined' &&
      useAuth().auth.enabled
    ) {
      await useAuth()
        .refreshAuth()
        .catch(/* 读取可选的错误内容失败时沿用后备错误处理。 */ () => {});
      if (!useAuth().auth.user) {
        clearSession();
        // A full reload also clears data cached by a previous user.
        window.location.replace('/#/login');
        window.location.reload();
      }
    }
    const raw = await response.text();
    const gatewayMessage: Record<number, string> = {
      502: '网关暂时无法取得服务响应（502），本次处理结果未知，请稍后查看结果。',
      503: '服务暂时不可用（503），请稍后查看结果，避免连续重试。',
      504: '服务器等待处理结果超时（504），后台任务可能仍在运行，请稍后查看结果，避免连续重试。',
    };
    let message = gatewayMessage[response.status] || `请求失败（HTTP ${response.status}）`;
    try {
      const data = JSON.parse(raw);
      if (typeof data.detail === 'string' && data.detail.trim()) message = data.detail;
      else if (data.detail != null) message = JSON.stringify(data.detail);
    } catch {
      // Reverse proxies may return whole HTML error pages; never show their markup.
      if (!gatewayMessage[response.status] && raw.length <= 1200 && !/<[^>]+>/.test(raw)) {
        message = raw.trim() || message;
      }
    }
    const retryAfter = Number(response.headers.get('Retry-After') || 3);
    throw new ApiError(message || `请求失败 ${response.status}`, response.status,
      response.headers.get('X-Request-Not-Started') === '1',
      Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : 3);
  }
  return response.json() as Promise<T>;
}

/** 将一次采集关联到生成任务及平台 SKU，服务端据此登记该行的进度。 */
export interface GenerationCapture { jobId: string; platformSku: string; token?: string }
/** 只在有关联任务时生成采集上下文请求头，避免普通采集误入生成进度。 */
function captureHeaders(job?: GenerationCapture): Record<string, string> {
  return job
    ? { 'Content-Type': 'application/json', 'X-Generation-Job': job.jobId, 'X-Generation-SKU': encodeURIComponent(job.platformSku), ...(job.token ? { 'X-Generation-Session': job.token } : {}) }
    : { 'Content-Type': 'application/json' };
}
export const catalogApi = {
  keepaPrice: (id: string, sku?: string, signal?: AbortSignal) =>
    request<SourceCapture>(`/api/products/${encodeURIComponent(id)}/source-capture/keepa`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ variant_sku: sku }),
      signal,
    }),
  /** 用已存的同一商品采集回执补齐本地字段。POST 请求，返回 SourceCapture。 */
  syncSource: (id: string, sku?: string, signal?: AbortSignal) =>
    request<SourceCapture>(`/api/products/${encodeURIComponent(id)}/source-capture/sync`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ variant_sku: sku }),
      signal,
    }),
  /** 读取指定商品的采集目标、站点与已有来源信息。 */
  sourceContext: (id: string, signal?: AbortSignal, jobId?: string) =>
    request<{ marketplace: 'US' | 'CA'; currency: string; postal_code: string; host: string }>(
      `/api/products/${encodeURIComponent(id)}/source-capture/context`,
      { signal, ...(jobId ? { headers: { 'X-Generation-Job': jobId } } : {}) },
    ),
  /** 读取某个档案或子变体的当前来源观察。 */
  sourceCapture: (id: string, sku?: string, signal?: AbortSignal) =>
    request<SourceCapture | null>(
      `/api/products/${encodeURIComponent(id)}/source-capture${sku ? '?variant_sku=' + encodeURIComponent(sku) : ''}`,
      { signal },
    ),
  /** 发起指定商品的来源采集，可携带本轮生成上下文。POST 请求，返回 SourceCapture。 */
  captureSource: (id: string, sku?: string, signal?: AbortSignal, job?: GenerationCapture) =>
    request<SourceCapture>(`/api/products/${encodeURIComponent(id)}/source-capture`, {
      method: 'POST',
      headers: captureHeaders(job),
      body: JSON.stringify({ variant_sku: sku, background: true }),
      signal,
    }),
  /** 用核验过的新 ASIN 页面替换当前生成目标，合并同批重复行。 */
  replaceSourceVariant: (id: string, sku: string | undefined, asin: string, page: { source_url: string; html: string }, signal: AbortSignal, job: GenerationCapture) =>
    request<{platform_sku: string; merged: boolean}>(`/api/products/${encodeURIComponent(id)}/source-capture/replacement/${encodeURIComponent(asin)}`,
      { method: 'POST', headers: captureHeaders(job), body: JSON.stringify({variant_sku: sku, source_url: page.source_url, html: page.html}), signal }),
  /** 把员工浏览器采集的页面交回服务器，按目标商品解析报价。POST 请求，返回 SourceCapture。 */
  browserCaptureSource: (
    id: string,
    sku: string | undefined,
    page: { source_url: string; html: string },
    signal?: AbortSignal,
    job?: GenerationCapture,
  ) =>
    request<SourceCapture>(`/api/products/${encodeURIComponent(id)}/source-capture/browser`, {
      method: 'POST',
      headers: captureHeaders(job),
      body: JSON.stringify({ variant_sku: sku, source_url: page.source_url, html: page.html }),
      signal,
    }),
  /** 将插件取得的页面送回图片采集接口，按子身份整理图库。POST 请求。 */
  browserCaptureImages: (
    id: string,
    sku: string | undefined,
    page: { source_url: string; html: string },
  ) =>
    request<{
      asin: string;
      source_url: string;
      fetched_at: string;
      images: string[];
      image_collection?: ImageCollection;
    }>(`/api/products/${encodeURIComponent(id)}/images/capture/browser`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ variant_sku: sku, source_url: page.source_url, html: page.html }),
    }),
  /** 上传选定图片，返回可保存到当前商品的资源引用。POST 请求。 */
  uploadImage: (id: string, sku: string | undefined, file: File) =>
    request<{ url: string }>(
      `/api/products/${encodeURIComponent(id)}/images/upload${sku === undefined ? '' : '?variant_sku=' + encodeURIComponent(sku)}`,
      {
        method: 'POST',
        headers: { 'Content-Type': file.type || 'application/octet-stream' },
        body: file,
      },
    ),
  /** 为指定父商品或子 SKU 发起图库采集。POST 请求。 */
  captureImages: (id: string, sku?: string) =>
    request<{
      status?: 'verification_required' | 'browser_required';
      reason?: string;
      asin: string;
      source_url: string;
      fetched_at?: string;
      images?: string[];
      image_collection?: ImageCollection;
    }>(`/api/products/${encodeURIComponent(id)}/images/capture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ variant_sku: sku }),
    }),
  /** 带上商品版本和具体字段目标提交编辑，返回保存后的资料。PATCH 请求，返回 ProductDetail。 */
  editProduct: (
    id: string,
    expected_revision: string,
    target: { field: string; variant_sku?: string; key?: string },
    value: unknown,
  ) =>
    request<ProductDetail>(`/api/products/${encodeURIComponent(id)}/edits`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expected_revision, ...target, value }),
    }),
  /** 按原版本清除商品本地编辑，避免重置并发写入。POST 请求，返回 ProductDetail。 */
  resetProduct: (id: string, expected_revision: string) =>
    request<ProductDetail>(`/api/products/${encodeURIComponent(id)}/edits/reset`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expected_revision }),
    }),
  /** 对当前版本的商品保存人工审核决定。POST 请求，返回 ProductDetail。 */
  reviewProduct: (id: string, expected_revision: string, complete: boolean, note: string) =>
    request<ProductDetail>(`/api/products/${encodeURIComponent(id)}/review`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expected_revision, complete, note }),
    }),
  /** 按条件查询卖家黑名单及其分页信息。 */
  blacklist: (query: string, signal?: AbortSignal) =>
    request<SellerBlockPage>(`/api/seller-blacklist?${query}`, { signal }),
  /** 新增来源与卖家组合的黑名单决定，记录操作原因。POST 请求，返回 SellerBlock。 */
  blockSeller: (data: { source: string; seller: string; reason: string }) =>
    request<SellerBlock>('/api/seller-blacklist', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }),
  /** 修改指定卖家的黑名单状态与原因。PATCH 请求，返回 SellerBlock。 */
  updateSellerBlock: (id: number, data: { reason: string; active: boolean }) =>
    request<SellerBlock>(`/api/seller-blacklist/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }),
  /** 读取指定来源的商品数量及可用筛选统计。GET 请求，返回 Stats。 */
  stats: (source = '') => request<Stats>('/api/stats?' + new URLSearchParams({ source })),
  /** 用拼好的查询条件请求商品列表，支持取消过期查询。 */
  products: (query: string, signal?: AbortSignal) =>
    request<ProductPage>(`/api/products?${query}`, { signal }),
  /** 按内部档案 ID 加载含变体与来源证据的完整商品。 */
  product: (id: string, signal?: AbortSignal) =>
    request<ProductDetail>(`/api/products/${encodeURIComponent(id)}`, { signal }),
  /** 已有批次仍可按批次成员关系读取商品。 */
  batchProduct: (bid: string, id: string, signal?: AbortSignal) =>
    request<ProductDetail>(`/api/prelisting/batches/${encodeURIComponent(bid)}/products/${encodeURIComponent(id)}`, { signal }),
  /** 读取文件导入分组及各文件回执。 */
  imports: (signal?: AbortSignal) => request<ImportRecord[]>('/api/imports', { signal }),
  /** 按中国时区自然日及操作者读取采集、上传和平台结果统计。 */
  accountActivityStats: (query: string, signal?: AbortSignal) =>
    request<import('./types').AccountActivityStats>(`/api/account-activity-stats?${query}`, { signal }),
  /** 提交导入包及可选文件上下文，保留后端返回的入库统计。POST 请求，返回 ImportResult。 */
  importJson: (body: string, token: string, context?: ImportContext) =>
    request<ImportResult>('/api/imports', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Import-Token': token },
      body: context ? JSON.stringify({ ...JSON.parse(body), import_context: context }) : body,
    }),
};

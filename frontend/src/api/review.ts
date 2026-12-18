import { request } from './client';
import type { Attempt, ListingResult } from './publishing';
import { useAuth } from '../composables/useAuth';

// 按登录会话和完整筛选条件复用分页结果，返回副本以隔离详情编辑。
const pages = new Map<string, { at: number; json: string }>();
let cacheSession = '';
let cacheRevision = 0;
const cacheTtl = 60_000;
const cacheByteLimit = 8 * 1024 * 1024;
const pageByteLimit = 2 * 1024 * 1024;
let cacheBytes = 0;
let expiryTimer: ReturnType<typeof setTimeout> | undefined;

function removePage(key: string) {
  const page = pages.get(key);
  if (page) cacheBytes -= page.json.length * 2;
  pages.delete(key);
}
function expirePages() {
  clearTimeout(expiryTimer);
  for (const [key, page] of pages) if (Date.now() - page.at >= cacheTtl) removePage(key);
  if (pages.size) {
    const expires = Math.min(...Array.from(pages.values(), page => page.at + cacheTtl));
    expiryTimer = setTimeout(expirePages, Math.max(1, expires - Date.now()));
  }
}

/** 刷新或提交操作后使全部筛选页失效，避免回到旧页继续显示旧状态。 */
function invalidate() {
  clearTimeout(expiryTimer);
  pages.clear();
  cacheBytes = 0;
  cacheRevision++;
}

/** 一分钟内重复进入或切换页面优先读缓存，显式刷新始终访问服务端。 */
async function list(params: URLSearchParams, signal?: AbortSignal, force = false) {
  const { auth } = useAuth();
  const session = `${auth.enabled}:${auth.user?.id ?? 'local'}:${auth.csrf}`;
  if (session !== cacheSession) { invalidate(); cacheSession = session; }
  const revision = cacheRevision;
  const key = params.toString();
  expirePages();
  const cached = pages.get(key);
  signal?.throwIfAborted();
  if (!force && cached) {
    pages.delete(key);
    pages.set(key, cached);
    return JSON.parse(cached.json) as ReviewPage;
  }
  const result = await request<ReviewPage>(`/api/walmart-review?${params}`, { signal });
  // 已取消或已切换账号的旧请求不得回填缓存。
  if (!signal?.aborted && cacheSession === session && cacheRevision === revision) {
    removePage(key);
    const json = JSON.stringify(result);
    const bytes = json.length * 2;
    if (bytes <= pageByteLimit) {
      while (pages.size && (pages.size >= 12 || cacheBytes + bytes > cacheByteLimit))
        removePage(pages.keys().next().value!);
      pages.set(key, { at: Date.now(), json });
      cacheBytes += bytes;
    }
    expirePages();
  }
  return result;
}
export interface ReviewRow {
  attempt_id: string;
  batch_id: string;
  store_id: number;
  store_name: string;
  partner_id: string;
  marketplace?: 'US' | 'CA';
  feed_id: string;
  platform_sku: string;
  source_sku: string;
  listing_id: string;
  title: string;
  image_url?: string;
  media_note?: string;
  brand: string;
  status: string;
  status_label: string;
  message: string;
  errors: ListingResult['errors'];
  stock_message?: string;
  stock_verified: boolean;
  lag_time?: ListingResult['lag_time'];
  published_status: string;
  publication_checks?: ListingResult['publication_checks'];
  created_at: string;
  updated_at: string;
  is_latest: boolean;
  can_refresh: boolean;
  can_retry: boolean;
  binding_matches: boolean;
  polling_state: string | null;
  next_at: number | null;
  last_error: string | null;
}
export interface ReviewPage {
  items: ReviewRow[];
  total: number;
  page: number;
  page_size: number;
  spu_count: number;
  counts: Record<string, number>;
  stores: { id: number; name: string }[];
}
export const reviewApi = {
  list,
  invalidate,
  refresh: (aid: string) =>
    request<Attempt>(`/api/walmart-review/attempts/${encodeURIComponent(aid)}/refresh`, {
      method: 'POST',
    }),
};

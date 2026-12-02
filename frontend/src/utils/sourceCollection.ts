import { catalogApi, type GenerationCapture } from '../api/client';
import type { PrelistingPreview } from '../api/types';
import { errorMessage } from './display';
import { captureInBrowser } from './browserCapture';
import { claimAutomaticCollection } from './automaticCollection';

const browserPreferenceKey = 'jiwu-source-browser-v2';
export function prefersLocalSourceBrowser() {
  try {
    return localStorage.getItem(browserPreferenceKey) !== 'no';
  } catch {
    return true;
  }
}
export function preferLocalSourceBrowser(value: boolean) {
  try {
    localStorage.setItem(browserPreferenceKey, value ? 'yes' : 'no');
  } catch {
    /* Optional preference. */
  }
}
export async function collectSourceInBrowser(
  listingId: string,
  sku: string | undefined,
  asin: string,
  signal: AbortSignal,
  foreground = false,
  job?: GenerationCapture,
) {
  const context = await catalogApi.sourceContext(listingId, signal);
  signal.throwIfAborted();
  const page = await captureInBrowser(
    asin,
    signal,
    'source',
    foreground,
    undefined,
    context.marketplace,
  );
  signal.throwIfAborted();
  const result = await catalogApi.browserCaptureSource(listingId, sku, page, signal, job);
  signal.throwIfAborted();
  if (result.asin !== asin) throw new Error('采集期间 ASIN 已变化，请刷新商品');
  if (
    !(context.marketplace === 'CA' ? /\bM5V\s*3L9\b/i : /\b10001\b/).test(
      result.delivery_location || '',
    )
  )
    throw new Error(`配送地区仍未设为 ${context.postal_code}，请重新设置地区后采集。`);
  preferLocalSourceBrowser(true);
  return result;
}

function captureOutcomeUnknown(error: unknown) {
  return (
    error instanceof TypeError ||
    (error instanceof Error && 'status' in error && [502, 503, 504].includes(Number(error.status)))
  );
}
const interruptedMessage =
  '本轮后续采集已暂停：上一条请求结果未知，后台可能仍在处理。请稍后查看记录，避免连续重试。';

export async function collectSource(
  listingId: string,
  sku: string | undefined,
  signal: AbortSignal,
  onVerification: () => void = () => {},
  asin?: string,
  job?: GenerationCapture,
) {
  signal.throwIfAborted();
  if (asin && prefersLocalSourceBrowser()) {
    return collectSourceInBrowser(listingId, sku, asin, signal, false, job);
  }
  const result = await catalogApi.captureSource(listingId, sku, signal, job);
  signal.throwIfAborted();
  if (
    result.asin &&
    (result.wraith_test?.status === 'location_unverified' ||
      result.wraith_test?.location_verified === false ||
      result.issues?.some((issue) => issue.includes('配送地区')))
  ) {
    onVerification();
    return collectSourceInBrowser(listingId, sku, result.asin, signal, false, job);
  }
  if (['verification_required', 'browser_required'].includes(result.status)) {
    onVerification();
    throw new Error(
      [result.method === 'wraith_background' ? 'Wraith 后台采集' : '', ...(result.issues || [])]
        .filter(Boolean)
        .join(' · ') || '后台采集遇到人机验证或报价无法读取，未打开新网页',
    );
  }
  return result;
}

export async function collectMissingPrices(
  preview: PrelistingPreview,
  signal: AbortSignal,
  progress: (message: string) => void,
) {
  const errors: string[] = [];
  const seen = new Set<string>();
  targets: for (const item of preview.items) {
    if (!['Amazon', 'Amazon_CA'].includes(item.source || '')) continue;
    for (const variant of item.variants) {
      if (!variant.capture_required) continue;
      const key = JSON.stringify([item.listing_id, variant.capture_sku, variant.asin]);
      if (seen.has(key)) continue;
      seen.add(key);
      signal.throwIfAborted();
      progress(`正在自动采集 ${variant.sku} 的卖家与原价…`);
      try {
        await collectSource(
          item.listing_id,
          variant.capture_sku || undefined,
          signal,
          () => progress(`${variant.sku} 需要浏览器协助；如已打开 Amazon，请设置当前站点配送邮编…`),
          variant.asin,
        );
      } catch (e) {
        signal.throwIfAborted();
        errors.push(`${variant.sku}：${errorMessage(e)}`);
        if (captureOutcomeUnknown(e)) {
          errors.push(interruptedMessage);
          break targets;
        }
      }
    }
  }
  return { attempted: seen.size, errors };
}

export function hasCapturedPrice(
  record: import('../api/types').SourceCapture | null,
  asin: string,
) {
  return (
    !!record &&
    record.asin === asin &&
    (Number(record.original_price) > 0 ||
      (!record.original_price &&
        Number(record.price) > 0 &&
        /^(main_offer|sellers_on_amazon_list:)/.test(record.offer_scope || '') &&
        (record.original_price_state === 'not_displayed' ||
          (!record.original_price_state && record.status === 'captured')))) &&
    ['USD', 'CAD'].includes(record.currency || '') &&
    (record.currency === 'CAD' ? /\bM5V\s*3L9\b/i : /\b10001\b/).test(
      record.delivery_location || '',
    )
  );
}

export function hasCollectedImages(record: import('../api/types').SourceCapture | null) {
  return !!record?.image_collection?.images.length;
}

export async function collectProductSources(
  listingId: string,
  targets: { sku?: string; asin: string }[],
  signal: AbortSignal,
  missingOnly: boolean,
  progress: (message: string) => void,
  onRecord: (sku: string | undefined, record: import('../api/types').SourceCapture) => void,
) {
  const errors: string[] = [];
  const seen = new Set<string>();
  let collected = 0;
  let verifiedPrices = 0;
  for (const target of targets) {
    signal.throwIfAborted();
    const key = JSON.stringify([target.sku, target.asin]);
    if (seen.has(key)) continue;
    seen.add(key);
    const label = target.sku || '主商品';
    if (!/^[A-Z0-9]{10}$/.test(target.asin)) {
      errors.push(`${label}：缺少有效 ASIN`);
      continue;
    }
    progress(`后台采集 ${label} · ${seen.size}/${targets.length}`);
    try {
      const old = missingOnly
        ? await catalogApi.sourceCapture(listingId, target.sku, signal)
        : null;
      signal.throwIfAborted();
      if (old) {
        onRecord(target.sku, old);
        continue;
      }
      if (
        missingOnly &&
        !claimAutomaticCollection('product-target', [listingId, target.sku || '', target.asin])
      )
        continue;
      const result = await collectSource(
        listingId,
        target.sku,
        signal,
        () =>
          progress(`${label} 等待浏览器协助：请在 Amazon 设置当前站点配送邮编，完成后自动继续…`),
        target.asin,
      );
      if (result.asin !== target.asin) throw new Error('采集期间 ASIN 已变化，请刷新商品');
      onRecord(target.sku, result);
      collected++;
      if (hasCapturedPrice(result, target.asin)) verifiedPrices++;
      else
        errors.push(
          `${label}：${result.issues?.join('；') || '来源价格信息不完整，可人工核对售价'}`,
        );
    } catch (e) {
      signal.throwIfAborted();
      errors.push(`${label}：${errorMessage(e)}`);
      if (captureOutcomeUnknown(e)) {
        errors.push(interruptedMessage);
        break;
      }
    }
  }
  return { collected, verifiedPrices, errors };
}

// Both catalog and filling use collectSource, including its remembered browser and manual handoff.
export async function collectListingSources(
  targets: { platform_sku: string; listing_id: string; sku: string; asin: string }[],
  signal: AbortSignal,
  progress: (message: string) => void,
  foregroundFirst = false,
  jobId?: string,
  onCollected?: /* 通知界面某目标已取得回执，供去重后的采集进度同步。 */ (sku: string) => void,
  completed: Record<string, string> = {},
) {
  const receipts: Record<string, string> = {};
  const remaining = targets.filter(target => {
    const receipt = completed[target.platform_sku];
    if (receipt) receipts[target.platform_sku] = receipt;
    return !receipt;
  });
  for (const [index, target] of remaining.entries()) {
    signal.throwIfAborted();
    // Storefront identity is persisted independently of whether a price was found.
    // A valid Canadian page may have currency=null when its offer is unavailable.
    const context = await catalogApi.sourceContext(target.listing_id, signal);
    signal.throwIfAborted();
    progress(`正在补采 ${target.sku || target.asin} · ${index + 1}/${remaining.length}`);
    const job = jobId ? { jobId, platformSku: target.platform_sku } : undefined;
    const record =
      foregroundFirst && index === 0
        ? await collectSourceInBrowser(
            target.listing_id,
            target.sku || undefined,
            target.asin,
            signal,
            true,
            job,
          )
        : await collectSource(
            target.listing_id,
            target.sku || undefined,
            signal,
            () =>
              progress(
                '等待浏览器设置：请在打开的 Amazon 网页设置当前站点配送邮编，完成后自动继续',
              ),
            target.asin,
            job,
          );
    if (record.asin !== target.asin || !record.capture_id)
      throw new Error('未取得本轮商品采集记录，请刷新后重试');
    if (
      !(context.marketplace === 'CA' ? /\bM5V\s*3L9\b/i : /\b10001\b/).test(
        record.delivery_location || '',
      )
    )
      throw new Error(`配送地区尚未核验为 ${context.postal_code}，请打开网页设置当前站点配送邮编后继续`);
    receipts[target.platform_sku] = record.capture_id;
    if (['partial', 'captured'].includes(record.status)) onCollected?.(target.platform_sku);
  }
  return receipts;
}

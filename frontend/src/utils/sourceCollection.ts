// 按来源、商品和变体组织采集目标，已取得报价或图库的项目可跳过。
// 异常须区分失败和结果未确定。
import { catalogApi, type GenerationCapture } from '../api/client';
import type { PrelistingPreview } from '../api/types';
import { errorMessage } from './display';
import { captureInBrowser } from './browserCapture';
import { claimAutomaticCollection } from './automaticCollection';

type SourceContext = Awaited<ReturnType<typeof catalogApi.sourceContext>>;
type BrowserOptions = {
  context?: SourceContext;
  onAttention?: (message: string) => void;
};

const browserPreferenceKey = 'jiwu-source-browser-v2';
/** 读取员工对本机采集的偏好，以供选择采集执行方式。 */
export function prefersLocalSourceBrowser() {
  try {
    return localStorage.getItem(browserPreferenceKey) !== 'no';
  } catch {
    return true;
  }
}
/** 保存本次对本机采集方式所作的选择。 */
export function preferLocalSourceBrowser(value: boolean) {
  try {
    localStorage.setItem(browserPreferenceKey, value ? 'yes' : 'no');
  } catch {
    /* Optional preference. */
  }
}
/** 在员工浏览器中抓取指定商品来源，并将结果交给当前档案接口。 */
export async function collectSourceInBrowser(
  listingId: string,
  sku: string | undefined,
  asin: string,
  signal: AbortSignal,
  foreground = false,
  job?: GenerationCapture,
  options: BrowserOptions = {},
) {
  const context = options.context ?? (job
    ? await catalogApi.sourceContext(listingId, signal, job.jobId)
    : await catalogApi.sourceContext(listingId, signal));
  signal.throwIfAborted();
  const page = await captureInBrowser(
    asin,
    signal,
    'source',
    foreground,
    options.onAttention && ((reason, _reveal, stageText) => {
      // 告知正在等待的员工对应页面的实际状态，避免把人工验证误报为邮编问题。
      options.onAttention?.(stageText || (reason === 'location'
        ? `请在 Amazon 采集页确认配送邮编 ${context.postal_code}，完成后自动继续`
        : 'Amazon 采集页正在等待人工验证，完成后自动继续'));
    }),
    context.marketplace,
    ...(job ? [true] as const : []),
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

// 网络异常可能发生在后端已经保存采集结果之后。
// 标记这种情况可让调用方先核对，避免重复采集。
/** 识别响应丢失或网关错误等结果不确定情况，防止重复采集已保存页面。 */
function captureOutcomeUnknown(error: unknown) {
  return (
    error instanceof TypeError ||
    (error instanceof Error && 'status' in error && [502, 503, 504].includes(Number(error.status)))
  );
}
const interruptedMessage =
  '本轮后续采集已暂停：上一条请求结果未知，后台可能仍在处理。请稍后查看记录，避免连续重试。';

/** 按当前模式为指定商品或子 SKU 采集来源，接受取消及人工处理通知。 */
export async function collectSource(
  listingId: string,
  sku: string | undefined,
  signal: AbortSignal,
  onVerification: /* 等待人工处理时向上层界面发出状态通知。 */ () => void = /* 调用方未提供时忽略进度通知。 */ () => {},
  asin?: string,
  job?: GenerationCapture,
  options: BrowserOptions = {},
) {
  signal.throwIfAborted();
  if (asin && prefersLocalSourceBrowser()) {
    return collectSourceInBrowser(listingId, sku, asin, signal, false, job, options);
  }
  const result = await catalogApi.captureSource(listingId, sku, signal, job);
  signal.throwIfAborted();
  if (asin && result.asin && result.asin !== asin)
    throw Object.assign(new Error(`补采目标 ${asin} 与来源返回的 ${result.asin} 不一致`), {name: 'SourceItemError'});
  if (
    result.asin &&
    (result.wraith_test?.status === 'location_unverified' ||
      result.wraith_test?.location_verified === false ||
      result.issues?.some(/* 识别报告中配送地区不符的提示。 */ (issue) => issue.includes('配送地区')))
  ) {
    onVerification();
    return collectSourceInBrowser(listingId, sku, result.asin, signal, false, job, options);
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

/** 仅为符合条件且缺少价格的来源项执行补采，汇总成功与具体错误。 */
export async function collectMissingPrices(
  preview: PrelistingPreview,
  signal: AbortSignal,
  progress: /* 向列表或编辑器反馈补采当前进行到的项目。 */ (message: string) => void,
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
          // 反馈本子项设置配送邮编的人工操作。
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

/** 检查来源记录是否已有本轮可用的报价信息。 */
export function hasCapturedPrice(
  record: import('../api/types').SourceCapture | null,
  asin: string,
) {
  return (
    !!record &&
    record.asin === asin &&
    (record.price_source
      ? !record.offers_need_browser && record.price_source !== 'NONE' && Number(record.selected_price) > 0
      : (Number(record.original_price) > 0 ||
        (!record.original_price &&
          Number(record.price) > 0 &&
          /^(main_offer|sellers_on_amazon_list:)/.test(record.offer_scope || '') &&
          (record.original_price_state === 'not_displayed' ||
            (!record.original_price_state && record.status === 'captured'))))) &&
    ['USD', 'CAD'].includes(record.currency || '') &&
    (record.currency === 'CAD' ? /\bM5V\s*3L9\b/i : /\b10001\b/).test(
      record.delivery_location || '',
    )
  );
}

/** 核对当前记录是否已有可复用的采集图片结果。 */
export function hasCollectedImages(record: import('../api/types').SourceCapture | null) {
  return !!record?.image_collection?.images.length;
}

/** 对一件商品的采集目标逐项处理并回传最新记录。 */
export async function collectProductSources(
  listingId: string,
  targets: { sku?: string; asin: string }[],
  signal: AbortSignal,
  missingOnly: boolean,
  progress: /* 向调用方更新当前商品的来源采集阶段。 */ (message: string) => void,
  onRecord: /* 让调用方采用刚保存的来源记录并更新档案。 */ (sku: string | undefined, record: import('../api/types').SourceCapture) => void,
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
        // 等待浏览器时展示商品身份及站点邮编说明。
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
/** 按刊登任务目标逐个采集来源，按平台 SKU 返回回执 ID 供恢复生成。 */
export async function collectListingSources(
  targets: { platform_sku: string; listing_id: string; sku: string; asin: string; missing?: string[] }[],
  signal: AbortSignal,
  progress: /* 将逐 SKU 的当前采集情况反馈给任务界面。 */ (message: string) => void,
  foregroundFirst = false,
  jobId?: string,
  onCollected?: /* 通知界面某目标已取得回执，供去重后的采集进度同步。 */ (sku: string) => void,
  completed: Record<string, string> = {},
  token?: string,
  onDeferred?: (sku: string, reason: string) => void,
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
    const context = await catalogApi.sourceContext(target.listing_id, signal, jobId);
    signal.throwIfAborted();
    progress(`正在补采${target.missing?.join('、') || ''} ${target.sku || target.asin} · ${index + 1}/${remaining.length}`);
    const job = jobId ? { jobId, platformSku: target.platform_sku, ...(token ? { token } : {}) } : undefined;
    // 同一目标复用刚读取的站点；提示带上子项身份，便于多商品并行时定位。
    const options: BrowserOptions = { context, onAttention: message => progress(`${target.asin} · ${message}`) };
    try {
      const record =
        foregroundFirst && index === 0
          ? await collectSourceInBrowser(
              target.listing_id,
              target.sku || undefined,
              target.asin,
              signal,
              true,
              job,
              options,
            )
          : await collectSource(
              target.listing_id,
              target.sku || undefined,
              signal,
              // 向生成流程反馈暂停等待本地邮编设置。
              () =>
                progress(
                  '等待浏览器设置：请在打开的 Amazon 网页设置当前站点配送邮编，完成后自动继续',
                ),
              target.asin,
              job,
              options,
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
    } catch (error) {
      signal.throwIfAborted();
      if (!onDeferred || !(error instanceof Error) || error.name !== 'SourceItemError') throw error;
      if (job && 'replacementAsin' in error && typeof error.replacementAsin === 'string') {
        const replacement = error.replacementAsin;
        progress(`${target.asin} 已变为 ${replacement}，正在核对新变体并合并重复行`);
        try {
          const page = await captureInBrowser(replacement, signal, 'source', false, undefined, context.marketplace);
          await catalogApi.replaceSourceVariant(target.listing_id, target.sku || undefined, replacement, page, signal, job);
        } catch (retryError) {
          signal.throwIfAborted();
          if (!(retryError instanceof Error) || (retryError.name !== 'SourceItemError' &&
              !('status' in retryError && retryError.status === 422))) throw retryError;
          onDeferred(target.platform_sku, retryError.message.slice(0, 500));
          continue;
        }
        // 服务端已原子替换草稿及目标清单，继续前须重新领取最新回执，不能沿用旧列表。
        throw Object.assign(new Error('来源变体已更新'), {name: 'SourcePlanChanged'});
      }
      onDeferred(target.platform_sku, error.message.slice(0, 500));
      progress(`${target.asin} 来源待核实，继续处理其余商品`);
    }
  }
  return receipts;
}

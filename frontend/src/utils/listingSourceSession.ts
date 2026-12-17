// 单件生成与批量填充共用同一领取流程，只有持有服务端执行权的页面才启动浏览器。
import { publishingApi, type GenerationJob } from '../api/publishing';
import { collectListingSources } from './sourceCollection';

const sessions = new Map<string, string>();

/** 返回本页持有的凭据，用于操作员显式停止自己的采集任务。 */
export function localSourceSession(jobId: string) {
  return sessions.get(jobId);
}

/** 从服务端恢复回执，在等待商品页或人工设置邮编时续期，完成后交给原任务生成。 */
export async function collectAndResume(bid: string, job: GenerationJob, signal: AbortSignal,
  progress: (message: string) => void, foreground = false, onCollected?: (sku: string) => void, readyOnly = false, collectOnly = false) {
  signal.throwIfAborted();
  if (sessions.has(job.id)) throw new Error('本页已在执行该采集任务');
  const token = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
  sessions.set(job.id, token);
  const controller = new AbortController();
  const abort = () => controller.abort(signal.reason);
  signal.addEventListener('abort', abort, { once: true });
  let timer: ReturnType<typeof setTimeout> | undefined;
  let held = false;
  let resumed = false;
  let lastRenewal = 0;
  /** 串行续期；失去执行权后停止本页的后续请求。 */
  async function renew() {
    try {
      await publishingApi.sourceSession(bid, job.id, 'renew', token);
      lastRenewal = Date.now();
      if (!controller.signal.aborted) timer = setTimeout(renew, 30000);
    } catch (error) {
      if (controller.signal.aborted) return;
      const status = error instanceof Error && 'status' in error ? Number(error.status) : 0;
      if ([401, 403, 409].includes(status) || Date.now() - lastRenewal >= 110000)
        controller.abort(error);
      else timer = setTimeout(renew, 5000);
    }
  }
  try {
    const claim = await publishingApi.sourceSession(bid, job.id, 'claim', token);
    held = true;
    lastRenewal = Date.now();
    controller.signal.throwIfAborted();
    timer = setTimeout(renew, 30000);
    let targets = claim.targets ?? job.report.source_targets ?? [];
    const deferred: Record<string, string> = {};
    let receipts = claim.completed || {};
    if (readyOnly) {
      // 明确只生成已就绪的行，复用服务端回执，未取得回执的目标逐项保留原因。
      for (const target of targets) if (!receipts[target.platform_sku])
        deferred[target.platform_sku] = '已选择先生成资料就绪的商品，本次暂缓补采';
    } else {
      while (true) {
        try {
          receipts = await collectListingSources(targets.filter(target => !deferred[target.platform_sku]), controller.signal, progress,
            foreground, job.id, onCollected, receipts, token, (sku, reason) => { deferred[sku] = reason; });
          break;
        } catch (e) {
          if (!(e instanceof Error) || e.name !== 'SourcePlanChanged') throw e;
          const latest = (await publishingApi.generation(bid)).job;
          if (latest?.id !== job.id || latest.state !== 'awaiting_sources') throw new Error('批次任务已变化，请刷新进度');
          targets = latest.report.source_targets || [];
          receipts = latest.report.collected_sources || {};
          for (const sku of Object.keys(deferred)) if (receipts[sku] || !targets.some(t => t.platform_sku === sku)) delete deferred[sku];
        }
      }
    }
    controller.signal.throwIfAborted();
    const result = collectOnly
      ? await publishingApi.resumeSources(bid, job.id, receipts, token, deferred, true)
      : await publishingApi.resumeSources(bid, job.id, receipts, token, deferred);
    resumed = true;
    return result;
  } finally {
    clearTimeout(timer);
    controller.abort();
    signal.removeEventListener('abort', abort);
    if (held && !resumed) await publishingApi.sourceSession(bid, job.id, 'release', token).catch(() => {});
    sessions.delete(job.id);
  }
}

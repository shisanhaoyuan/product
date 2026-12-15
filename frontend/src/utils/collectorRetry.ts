import { ApiError } from '../api/client';

export interface CollectorRetryOptions {
  signal?: AbortSignal;
  notice?: (message: string) => void;
}

function wait(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const abort = () => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
      reject(new Error('采集已暂停'));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', abort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', abort, { once: true });
    if (signal?.aborted) abort();
  });
}

/** Only replay a request explicitly rejected before its handler started. */
export async function retryCollectorRequest<T>(send: () => Promise<T>, options: CollectorRetryOptions = {}): Promise<T> {
  for (let retry = 0; ; retry++) {
    if (options.signal?.aborted) throw new Error('采集已暂停');
    try {
      return await send();
    } catch (error) {
      if (!(error instanceof ApiError) || error.status !== 503 || !error.notStarted || retry >= 5) throw error;
      const seconds = Math.min(10, Math.max(error.retryAfter, 3 + retry));
      options.notice?.(`服务器暂时繁忙，${seconds} 秒后自动重试（${retry + 1}/5）；已采集页面保留，无需重新抓取。`);
      await wait(seconds * 1000, options.signal);
    }
  }
}

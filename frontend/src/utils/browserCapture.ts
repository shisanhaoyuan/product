import { compatibleCollectorPlugin, collectorPluginUpgrade } from './collectorPlugin';

export type BrowserPage = { asin: string; source_url: string; html: string };
const channel = 'catalog-capture-v1';

export function captureInBrowser(
  asin: string,
  signal: AbortSignal,
  mode: 'images' | 'source' | 'import' = 'images',
  foreground = false,
  onAttention?: (reason: string, reveal: () => void) => void,
  marketplace: 'US' | 'CA' = 'US',
): Promise<BrowserPage> {
  return new Promise((resolve, reject) => {
    const requestId = crypto.randomUUID();
    let started = false;
    const send = (action: string) =>
      window.postMessage(
        { channel, action, requestId, asin, mode, foreground, marketplace },
        location.origin,
      );
    // A background tab or a waking extension can miss the first handshake.
    // Only repeat discovery. The same request can start collection once.
    const retryProbe = mode === 'import' ? window.setTimeout(() => send('probe'), 1800) : undefined;
    const probeTimer = window.setTimeout(
      () =>
        finish(new Error('未收到集物采集插件响应，请检查插件是否已安装并已连接当前商品库网站。')),
      mode === 'import' ? 10000 : 1800,
    );
    const expiry = window.setTimeout(
      () => finish(new Error('验证等待已超时，请重新抓取。')),
      600000,
    );
    function finish(error?: Error, page?: BrowserPage) {
      clearTimeout(retryProbe);
      clearTimeout(probeTimer);
      clearTimeout(expiry);
      window.removeEventListener('message', receive);
      signal.removeEventListener('abort', cancel);
      send('cancel');
      if (error) reject(error);
      else resolve(page!);
    }
    function cancel() {
      finish(new Error('已取消本次抓取。'));
    }
    function receive(event: MessageEvent) {
      const data = event.data;
      if (
        event.source !== window ||
        event.origin !== location.origin ||
        data?.channel !== channel ||
        data.requestId !== requestId ||
        !['reply', 'result'].includes(data.action)
      )
        return;
      if (data.attention) {
        onAttention?.(String(data.attention), () => send('reveal'));
        return;
      }
      if (data.error) {
        finish(new Error(String(data.error)));
        return;
      }
      if (data.ready && !started) {
        if (!compatibleCollectorPlugin(data, mode)) {
          finish(new Error(collectorPluginUpgrade));
          return;
        }
        started = true;
        clearTimeout(retryProbe);
        clearTimeout(probeTimer);
        send('start');
      } else if (
        data.action === 'result' &&
        data.asin === asin &&
        typeof data.html === 'string' &&
        typeof data.source_url === 'string'
      ) {
        finish(undefined, { asin, source_url: data.source_url, html: data.html });
      }
    }
    window.addEventListener('message', receive);
    signal.addEventListener('abort', cancel, { once: true });
    if (signal.aborted) cancel();
    else send('probe');
  });
}

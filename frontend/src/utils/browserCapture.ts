import stockManifest from '../../../browser-helper/stock/manifest.json';
import { compatibleCollectorPlugin, collectorPluginUpgrade } from './collectorPlugin';

export type BrowserPage = { asin: string; source_url: string; html: string };

export const stockPluginVersion = stockManifest.version;
export const stockPluginDownload = '/api/store-items/stock-patrol/helper.zip';
const stockChannel = 'catalog-stock-v1';
const stockUpgrade = '请单独安装或更新库存巡检助手 ' + stockPluginVersion + '，连接当前商品库并刷新页面。无需更换入库插件。';
function supportsStock(data: { version?: string; modes?: unknown; stockWindows?: boolean }) {
  return data.version === stockPluginVersion && data.stockWindows === true &&
    Array.isArray(data.modes) && data.modes.includes('stock');
}
/** Amazon 页实际报告的阶段，既用于等待期间的进度，也用于超时后定位最后一步。 */
const sourceStages: Record<string, string> = {
  variant: '当前页面与目标子变体不一致',
  identity: '正在核对商品页面与目标 ASIN',
  postal: '正在读取配送地区',
  offer: '正在读取普通报价',
  gallery: '正在整理商品详情与图片',
};

type Attention = (reason: string, reveal: () => void, stageText?: string) => void;
export type StockPage = { asin: string; source_url: string; postal: string; availability: string; reason?: string };
// Open the site's window before syncing, even when no ASIN is due yet.
export function openStockWindow(marketplace: 'US' | 'CA', signal: AbortSignal): Promise<void> {
  const channel = stockChannel;
  return new Promise((resolve, reject) => {
    const requestId = crypto.randomUUID();
    let opening = false;
    const send = (action: string) =>
      window.postMessage({ channel, action, requestId, marketplace, mode: 'stock' }, location.origin);
    const retry = setTimeout(() => { if (!opening) send('probe'); }, 1800);
    const timeout = setTimeout(() => finish(stockUpgrade), 10000);
    function finish(error?: string) {
      clearTimeout(retry);
      clearTimeout(timeout);
      window.removeEventListener('message', receive);
      signal.removeEventListener('abort', abort);
      if (error) reject(new Error(error));
      else resolve();
    }
    function abort() { finish('已取消打开巡检窗口'); }
    function receive(event: MessageEvent) {
      const data = event.data;
      if (event.source !== window || event.origin !== location.origin ||
          data?.channel !== channel || data.requestId !== requestId || data.action !== 'reply') return;
      if (data.error) return finish(String(data.error));
      if (data.ready && !opening) {
        if (!supportsStock(data)) return finish(stockUpgrade);
        opening = true;
        send('stock-window');
      } else if (opening && data.windowReady === true) finish();
    }
    window.addEventListener('message', receive);
    signal.addEventListener('abort', abort, { once: true });
    if (signal.aborted) abort();
    else send('probe');
  });
}

export function captureInBrowser(
  asin: string, signal: AbortSignal, mode: 'stock', foreground: false, onAttention: Attention,
  marketplace: 'US' | 'CA',
): Promise<StockPage>;
export function captureInBrowser(
  asin: string, signal: AbortSignal, mode?: 'images' | 'source' | 'import', foreground?: boolean,
  onAttention?: Attention, marketplace?: 'US' | 'CA', followVariant?: boolean,
): Promise<BrowserPage>;
export function captureInBrowser(
  asin: string,
  signal: AbortSignal,
  mode: 'images' | 'source' | 'import' | 'stock' = 'images',
  foreground = false,
  onAttention?: /* 需要人工处理时通知界面原因并交付展示页面动作。 */ (reason: string, reveal: /* 将员工正在等待的采集页切到可见位置。 */ () => void, stageText?: string) => void,
  marketplace: 'US' | 'CA' = 'US',
  followVariant = false,
): Promise<BrowserPage | StockPage> {
  const channel = mode === 'stock' ? stockChannel : 'catalog-capture-v1';
  return new Promise((resolve, reject) => {
    const requestId = crypto.randomUUID();
    let started = false;
    let lastStage = '尚未收到 Amazon 采集页的阶段回报';
    /** 前端计时器和插件过期通知共用这一原因，显示最后一次实际收到的状态。 */
    const expired = () => finish(Object.assign(new Error(`${asin} 采集超时（10 分钟）。${lastStage}。`), {name: 'SourceItemError'}));
    /** 向同源扩展桥发送带本轮 requestId 的动作。 */
    const send = (action: string) =>
      window.postMessage(
        { channel, action, requestId, asin, mode, foreground, marketplace, followVariant },
        location.origin,
      );
    // A background tab or a waking extension can miss the first handshake.
    // Only repeat discovery. The same request can start collection once.
    const retryProbe = mode === 'import' || mode === 'stock' ? window.setTimeout(() => send('probe'), 1800) : undefined;
    const probeTimer = window.setTimeout(
      () =>
        finish(new Error(mode === 'stock' ? stockUpgrade : '未收到集物采集插件响应，请检查插件是否已安装并已连接当前商品库网站。')),
      mode === 'import' || mode === 'stock' ? 10000 : 1800,
    );
    const expiry = window.setTimeout(
      // 达到人工处理期限后结束本次等待。
      expired,
      600000,
    );
    function finish(error?: Error, page?: BrowserPage | StockPage) {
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
      if (data.expired === true) { expired(); return; }
      if (mode === 'stock' && ['identity', 'postal', 'variant', 'offer', 'verification'].includes(data.stage)) {
        onAttention?.(data.stage, () => send('reveal'), '巡检中');
        return;
      }
      if (mode === 'source' && Object.hasOwn(sourceStages, data.stage)) {
        lastStage = sourceStages[data.stage]!;
        if (data.stage === 'variant' && /^[A-Z0-9]{10}$/.test(data.observed)) lastStage += `（页面 ${data.observed}）`;
        onAttention?.(data.stage, () => send('reveal'), lastStage);
        return;
      }
      if (data.attention) {
        lastStage = data.attention === 'location' ? '等待员工确认配送邮编' : '等待员工完成人机验证';
        onAttention?.(String(data.attention), /* 用户要求查看时通知插件显示关联页面。 */ () => send('reveal'));
        return;
      }
      if (data.error) {
        const error = new Error(String(data.error));
        if (data.itemFailure === true) {
          error.name = 'SourceItemError';
          if (followVariant && typeof data.replacementAsin === 'string' && /^[A-Z0-9]{10}$/.test(data.replacementAsin))
            Object.assign(error, { replacementAsin: data.replacementAsin });
        }
        finish(error);
        return;
      }
      if (data.ready && !started) {
        if (mode === 'stock' ? !supportsStock(data) : !compatibleCollectorPlugin(data, mode)) {
          finish(new Error(mode === 'stock' ? stockUpgrade : collectorPluginUpgrade));
          return;
        }
        started = true;
        clearTimeout(retryProbe);
        clearTimeout(probeTimer);
        send('start');
      } else if (mode === 'stock') {
        if (data.action === 'result' && data.asin === asin && typeof data.source_url === 'string' &&
          typeof data.availability === 'string' && typeof data.postal === 'string') {
          finish(undefined, { asin, source_url: data.source_url, postal: data.postal, availability: data.availability, reason: data.reason });
        }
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

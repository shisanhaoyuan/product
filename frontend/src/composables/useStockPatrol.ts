import { computed, reactive, ref, watch } from 'vue';
import { ApiError, request } from '../api/client';
import { openStockWindow, captureInBrowser, type StockPage } from '../utils/browserCapture';
import { errorMessage } from '../utils/display';
import { useAuth } from './useAuth';

export type Market = 'US' | 'CA';
type Task = { asin: string; lease: string };
type Work = { asin: string; hint?: string; reveal?: () => void };
export const stockPath = (market: Market) => '/api/store-items/stock-patrol/' + market;
export function syncList(market: Market, force = false) {
  return request<{ state: string }>(stockPath(market) + '/sync?force=' + force, { method: 'POST' });
}

// The site tab owns plugin callbacks. Switching views must not silently stop the patrol.
function createPatrol(market: Market) {
  const active = ref(false);
  const parallel = ref(4);
  const work = reactive(new Map<string, Work>());
  const message = ref('');
  const warning = ref('');
  let run: AbortController | undefined;
  let wake: ReturnType<typeof setTimeout> | undefined;
  const { auth } = useAuth();
  watch(
    () => auth.user?.id,
    () => stop(),
  );

  function stop() {
    clearTimeout(wake);
    run?.abort();
    run = undefined;
    active.value = false;
    work.clear();
    message.value = '';
  }

  async function inspect(task: Task, signal: AbortSignal) {
    const report = (receipt: StockPage | { failure: string }) =>
      request(stockPath(market) + '/result', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...task, ...receipt }),
      });
    if (signal.aborted) return report({ failure: 'cancel' });
    work.set(task.lease, { asin: task.asin });
    try {
      let result: StockPage;
      try {
        result = await captureInBrowser(
          task.asin,
          signal,
          'stock',
          false,
          (reason, reveal) => {
            if (!signal.aborted)
              work.set(task.lease, {
                asin: task.asin,
                reveal,
                hint: reason === 'location' ? '确认配送邮编' : '完成页面验证',
              });
          },
          market,
        );
      } catch (e) {
        if (signal.aborted) return await report({ failure: 'cancel' });
        if (e instanceof Error && e.name === 'SourceItemError') {
          return await report({ failure: e.message.includes('超时') ? 'timeout' : 'page' });
        }
        // A missing/outdated helper is a device issue, not a stock failure for every item.
        await report({ failure: 'cancel' });
        throw e;
      }
      await report(result);
    } finally {
      work.delete(task.lease);
    }
  }

  function start() {
    if (run) return;
    run = new AbortController();
    const signal = run.signal;
    active.value = true;
    warning.value = '';
    let syncAfter = 0;
    const path = stockPath(market);
    function fail(e: unknown) {
      if (signal.aborted) return;
      warning.value = errorMessage(e);
      if (e instanceof ApiError && (e.status === 409 || e.status >= 500)) return;
      stop();
    }
    async function tick() {
      if (signal.aborted) return;
      let delay = 1000;
      try {
        if (Date.now() >= syncAfter) {
          message.value = '正在同步店铺清单';
          const sync = await syncList(market);
          if (signal.aborted) return;
          if (sync.state === 'loading') {
            delay = 5000;
            return;
          }
          syncAfter = Date.now() + 3600000;
        }
        const slots = parallel.value - work.size;
        if (slots > 0) {
          const tasks = await request<Task[]>(path + '/claim?count=' + slots, { method: 'POST' });
          for (const task of tasks) void inspect(task, signal).catch(fail);
          if (signal.aborted) return;
          if (!tasks.length) delay = 30000;
        }
        message.value = work.size ? '巡检中' : '等待到期商品';
      } catch (e) {
        if (signal.aborted) return;
        if (e instanceof ApiError && e.status < 500) {
          fail(e);
          return;
        }
        message.value = '连接异常，30 秒后重试';
        delay = 30000;
      } finally {
        if (!signal.aborted) wake = setTimeout(tick, delay);
      }
    }
    message.value = '正在打开巡检窗口';
    void openStockWindow(market, signal).then(tick).catch(fail);
  }
  return reactive({
    active,
    parallel,
    work: computed(() => Array.from(work.values())),
    message,
    warning,
    start,
    stop,
  });
}

const patrols = { US: createPatrol('US'), CA: createPatrol('CA') };
export function useStockPatrol() {
  return patrols;
}

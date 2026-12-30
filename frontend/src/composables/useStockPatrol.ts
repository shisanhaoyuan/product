import { computed, reactive, ref, watch } from 'vue';
import { ApiError, request } from '../api/client';
import { openStockWindow, captureInBrowser, type StockPage } from '../utils/browserCapture';
import { errorMessage } from '../utils/display';
import { useAuth } from './useAuth';
import { refreshMonitor } from './useStockMonitor';

export type Market = 'US' | 'CA';
type Task = { asin: string; lease: string };
type Work = { asin: string; stage?: string; hint?: string; reveal?: () => void };
export const stockPath = (market: Market) => '/api/store-items/stock-patrol/' + market;
export function syncList(market: Market, force = false) {
  return request<{ state: string }>(stockPath(market) + '/sync?force=' + force, {
    method: 'POST',
    signal: AbortSignal.timeout(20000),
  });
}
function temporary(e: unknown) {
  return !(e instanceof ApiError) || e.status >= 500 || e.status === 429 || e.status === 408;
}

// The site tab owns plugin callbacks. Switching views must not silently stop the patrol.
function createPatrol(market: Market) {
  const active = ref(false);
  const parallel = ref(4);
  const work = reactive(new Map<string, Work>());
  const message = ref('');
  const warning = ref('');
  const { auth } = useAuth();
  const path = stockPath(market);
  let stopRun: ((phase: 'failed' | 'paused', detail?: string) => void) | undefined;
  function stop() {
    stopRun?.('paused');
  }
  watch(
    () => auth.user?.id,
    () => {
      stop();
      warning.value = '';
    },
  );

  function start() {
    if (active.value) return;
    const run = new AbortController();
    const signal = run.signal;
    const actor = auth.user?.id;
    const run_id = crypto.randomUUID().replaceAll('-', '');
    let seq = 0,
      completed = 0,
      syncAfter = 0;
    let phase = 'starting',
      detail = '';
    let wake: ReturnType<typeof setTimeout>;
    let beat: ReturnType<typeof setInterval>;
    let lastPhase = '';
    let changed: ReturnType<typeof setTimeout> | undefined;
    let lastBusy = 0;
    active.value = true;
    warning.value = '';

    // Independent of claims: all four tabs may be waiting for human intervention.
    function heartbeat(force = false) {
      if (actor !== auth.user?.id || signal.aborted) return;
      const pages = Array.from(work.values());
      const waiting = pages.find((w) => w.hint);
      const current = waiting ?? pages[0];
      const terminal = phase === 'paused' || phase === 'failed';
      const state = terminal || phase === 'retry' ? phase : (waiting?.stage ?? phase);
      const signature = [state, detail, waiting?.asin].join(':');
      if (!force && signature === lastPhase) {
        // Coalesce short gaps between claims, without postponing a real change on every tick.
        if (lastBusy !== pages.length && changed === undefined) {
          changed = setTimeout(() => {
            changed = undefined;
            if (lastBusy !== work.size) heartbeat(true);
          }, 1200);
        }
        return;
      }
      clearTimeout(changed);
      changed = undefined;
      const notify = signature !== lastPhase || lastBusy !== pages.length || terminal;
      lastBusy = pages.length;
      lastPhase = signature;
      void request(path + '/heartbeat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          run_id,
          seq: ++seq,
          completed,
          phase: state,
          detail: detail || (terminal || waiting ? '' : (current?.stage ?? '')),
          asin: terminal ? '' : (current?.asin ?? ''),
          busy: terminal ? 0 : pages.length,
          slots: parallel.value,
        }),
        signal: AbortSignal.timeout(12000),
        keepalive: terminal,
      })
        .then(() => {
          if (notify && actor === auth.user?.id && !document.hidden) void refreshMonitor();
        })
        .catch(() => {
          if (!signal.aborted) lastPhase = '';
        });
    }
    function finish(state: 'failed' | 'paused', cause = '') {
      if (signal.aborted) return;
      clearTimeout(wake);
      clearInterval(beat);
      clearTimeout(changed);
      phase = state;
      detail = cause;
      heartbeat(true);
      run.abort();
      active.value = false;
      stopRun = undefined;
      work.clear();
      message.value = '';
    }
    stopRun = finish;
    function fail(e: unknown, cause: string) {
      if (signal.aborted) return;
      warning.value = errorMessage(e);
      finish('failed', cause);
    }

    async function inspect(task: Task) {
      async function report(receipt: StockPage | { failure: string }): Promise<void> {
        if (actor !== auth.user?.id) return;
        for (let attempt = 0; ; attempt++) {
          try {
            await request(path + '/result', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ ...task, ...receipt }),
              signal: AbortSignal.timeout(15000),
            });
            if (!('failure' in receipt && receipt.failure === 'cancel')) completed++;
            return;
          } catch (e) {
            if (signal.aborted || (e instanceof ApiError && e.status === 409)) return;
            if (e instanceof ApiError && e.status === 422 && !('failure' in receipt)) {
              return await report({ failure: 'page' });
            }
            if (!temporary(e)) {
              fail(e, 'report');
              return;
            }
            warning.value = '库存回传异常：' + errorMessage(e);
            phase = 'retry';
            detail = 'report';
            heartbeat();
            if (attempt >= 2) return;
            await new Promise((resolve) => setTimeout(resolve, 3000 * (attempt + 1)));
            if (signal.aborted || actor !== auth.user?.id) return;
          }
        }
      }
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
            (reason, reveal, stageText) => {
              if (signal.aborted) return;
              const stage = stageText
                ? reason
                : reason === 'location'
                  ? 'location'
                  : 'verification';
              work.set(task.lease, {
                asin: task.asin,
                stage,
                reveal,
                hint: stageText
                  ? undefined
                  : stage === 'location'
                    ? '确认配送邮编'
                    : '完成页面验证',
              });
              heartbeat();
            },
            market,
          );
        } catch (e) {
          if (signal.aborted) return await report({ failure: 'cancel' });
          if (e instanceof Error && e.name === 'SourceItemError')
            return await report({
              failure: e.message.includes('超时')
                ? 'timeout'
                : e.message.includes('已关闭')
                  ? 'closed'
                  : 'page',
            });
          fail(e, errorMessage(e).includes('窗口') ? 'window' : 'helper');
          return await report({ failure: 'cancel' });
        }
        await report(result);
      } finally {
        work.delete(task.lease);
        if (!signal.aborted && !work.size && phase === 'running') {
          phase = 'idle';
          message.value = '等待领取任务';
        }
        heartbeat();
      }
    }

    async function tick() {
      if (signal.aborted) return;
      let delay = 1000;
      try {
        if (Date.now() >= syncAfter) {
          phase = 'syncing';
          detail = '';
          message.value = '正在同步店铺清单';
          heartbeat();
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
          const tasks = await request<Task[]>(path + '/claim?count=' + slots, {
            method: 'POST',
            signal: AbortSignal.timeout(20000),
          });
          for (const task of tasks) void inspect(task).catch((e) => fail(e, 'report'));
          if (signal.aborted) return;
          if (!tasks.length) delay = 30000;
          if (detail !== 'report') warning.value = '';
        }
        if (detail === 'report' && !slots) return;
        phase = work.size ? 'running' : 'idle';
        detail = '';
        message.value = work.size ? '巡检中' : '等待到期商品';
      } catch (e) {
        if (signal.aborted) return;
        if (!temporary(e) && !(e instanceof ApiError && e.status === 409))
          return fail(e, 'request');
        phase = 'retry';
        detail = 'request';
        message.value = '连接异常，30 秒后重试';
        delay = 30000;
      } finally {
        if (!signal.aborted) {
          heartbeat();
          wake = setTimeout(tick, delay);
        }
      }
    }
    message.value = '正在打开巡检窗口';
    heartbeat();
    beat = setInterval(() => heartbeat(true), 20000);
    void openStockWindow(market, signal)
      .then(tick)
      .catch((e) => fail(e, 'helper'));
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

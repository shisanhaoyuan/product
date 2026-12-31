import { computed, reactive, ref, watch } from 'vue';
import { ApiError, request } from '../api/client';
import {
  openStockWindow,
  captureInBrowser,
  StockItemError,
  StockHelperError,
  type StockFailure,
  type StockPage,
} from '../utils/browserCapture';
import { errorMessage } from '../utils/display';
import { useAuth } from './useAuth';
import { refreshMonitor } from './useStockMonitor';

export type Market = 'US' | 'CA';
type Task = { asin: string; lease: string; review?: boolean };
type Work = { asin: string; stage?: string; hint?: string; reveal?: () => void };
export const stockPath = (market: Market) => '/api/store-items/stock-patrol/' + market;
export function syncList(market: Market, force = false) {
  return request<{ state: string }>(stockPath(market) + '/sync?force=' + force, {
    method: 'POST',
    signal: AbortSignal.timeout(20000),
  });
}
function capacityFull(e: unknown) {
  return e instanceof StockHelperError && (e.code === 'window_full' || e.code === 'slots_full');
}
function temporary(e: unknown) {
  return !(e instanceof ApiError) || e.status >= 500 || e.status === 429 || e.status === 408;
}

type Stage = 'startup' | 'probe' | 'capture' | 'sync' | 'claim' | 'result' | 'heartbeat';
// Never send browser exception messages, URLs or API response bodies to the log.
function diagnostic(e: unknown, stage: Stage, asin = '', attempt = 0) {
  let fault = 'other';
  if (e instanceof ApiError) fault = 'http';
  else if (e instanceof StockHelperError) {
    fault = 'plugin';
    if (/无法创建 .*巡检专用窗口|No window with id/i.test(e.message)) fault = 'window_unavailable';
    else if (/No tab with id|Tabs cannot be edited/i.test(e.message)) fault = 'tab_unavailable';
    else if (/quota|storage.*limit/i.test(e.message)) fault = 'storage_limit';
  } else if (e instanceof Error || e instanceof DOMException) {
    if (
      [
        'TimeoutError',
        'AbortError',
        'SyntaxError',
        'TypeError',
        'SecurityError',
        'ReferenceError',
      ].includes(e.name)
    )
      fault = e.name;
    if (e instanceof TypeError && /failed to fetch|networkerror|load failed/i.test(e.message))
      fault = 'network';
  }
  return { stage, fault, asin, http_status: e instanceof ApiError ? e.status : undefined, attempt };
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
    const reviewing = new Set<string>();
    let claimed = 0;
    let seq = 0,
      completed = 0,
      syncAfter = 0;
    let recovery:
      | { after: number; code: string; diagnostic: ReturnType<typeof diagnostic>; message: string }
      | undefined;
    let problem: ReturnType<typeof diagnostic> | undefined;
    let lostHeartbeat = '';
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
      const blocked = terminal ? undefined : recovery;
      const state = blocked
        ? 'retry'
        : terminal || phase === 'retry'
          ? phase
          : (waiting?.stage ?? phase);
      const cause = blocked?.code || detail || (terminal || waiting ? '' : (current?.stage ?? ''));
      const info =
        blocked?.diagnostic ?? (state === 'failed' || state === 'retry' ? problem : undefined);
      const asin = info?.asin ?? (terminal ? '' : (current?.asin ?? ''));
      const signature = [
        state,
        cause,
        info?.asin ?? waiting?.asin,
        info?.stage,
        info?.fault,
        info?.http_status,
        info?.attempt,
      ].join(':');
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
          detail: cause,
          ...info,
          asin,
          busy: terminal ? 0 : pages.length,
          slots: parallel.value,
        }),
        signal: AbortSignal.timeout(12000),
        keepalive: terminal,
      })
        .then(() => {
          lostHeartbeat = '';
          if (
            notify &&
            actor === auth.user?.id &&
            typeof document !== 'undefined' &&
            !document.hidden
          )
            void refreshMonitor();
        })
        .catch((e) => {
          if (lostHeartbeat !== signature) {
            console.warn('Stock patrol heartbeat failed', {
              market,
              run_id,
              phase: state,
              detail: cause,
              asin,
              problem: info,
              delivery: diagnostic(e, 'heartbeat'),
            });
          }
          lostHeartbeat = signature;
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
    function fail(e: unknown, cause: string, stage: Stage, asin = '', attempt = 0) {
      if (signal.aborted) return;
      problem = diagnostic(e, stage, asin, attempt);
      warning.value = errorMessage(e);
      finish('failed', cause);
    }

    // A failed helper handshake is not evidence about the product. Only suspend
    // new claims for this market; other captures keep their original signals.
    function helperFailure(e: unknown, stage: Stage, asin = '') {
      if (signal.aborted) return;
      if (!(e instanceof StockHelperError) || !e.retryable) {
        return fail(e, e instanceof StockHelperError ? e.code : 'helper', stage, asin);
      }
      recovery = {
        after: Date.now() + 30000,
        code: e.code,
        diagnostic: diagnostic(e, stage, asin),
        message: e.message,
      };
      warning.value = e.message + ' 暂停领取新任务，30 秒后自动检测。';
      message.value = '等待巡检助手恢复';
      heartbeat();
    }

    async function inspect(task: Task) {
      async function report(receipt: StockPage | StockFailure): Promise<void> {
        if (actor !== auth.user?.id) return;
        for (let attempt = 0; ; attempt++) {
          try {
            await request(path + '/result', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ asin: task.asin, lease: task.lease, ...receipt }),
              signal: AbortSignal.timeout(15000),
            });
            if (!('failure' in receipt && receipt.failure === 'cancel')) completed++;
            return;
          } catch (e) {
            if (signal.aborted || (e instanceof ApiError && e.status === 409)) return;
            if (e instanceof ApiError && e.status === 422 && !('failure' in receipt)) {
              return await report({ failure: 'invalid_receipt' });
            }
            if (!temporary(e)) {
              fail(e, 'report', 'result', task.asin, attempt + 1);
              return;
            }
            warning.value = '库存回传异常：' + errorMessage(e);
            phase = 'retry';
            detail = 'report';
            problem = diagnostic(e, 'result', task.asin, attempt + 1);
            heartbeat();
            if (attempt >= 2) return;
            await new Promise((resolve) => setTimeout(resolve, 3000 * (attempt + 1)));
            if (signal.aborted || actor !== auth.user?.id) return;
          }
        }
      }
      if (signal.aborted || recovery) return report({ failure: 'cancel' });
      if (task.review) reviewing.add(task.lease);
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
          if (e instanceof StockItemError) return await report(e.receipt);
          // 探测后窗口可能又被占用。只退回这份租约，下轮按真实空位补领。
          if (!capacityFull(e)) helperFailure(e, 'capture', task.asin);
          return await report({ failure: 'cancel' });
        }
        await report(result);
      } finally {
        reviewing.delete(task.lease);
        work.delete(task.lease);
        if (!signal.aborted && !recovery && !work.size && phase === 'running') {
          phase = 'idle';
          message.value = '等待领取任务';
        }
        heartbeat();
      }
    }

    async function tick() {
      if (signal.aborted) return;
      let delay = 1000;
      let stage: Stage = 'startup';
      let available: number | undefined;
      try {
        if (phase === 'starting' || recovery) {
          if (recovery && Date.now() < recovery.after) return;
          const previous = recovery;
          try {
            available = await openStockWindow(market, signal);
          } catch (e) {
            if (signal.aborted || recovery !== previous) return;
            if (capacityFull(e) && work.size) available = 0;
            else {
              helperFailure(e, previous ? 'probe' : 'startup', previous?.diagnostic.asin);
              return;
            }
          }
          if (signal.aborted || recovery !== previous) return;
          recovery = undefined;
          phase = 'idle';
          detail = '';
          warning.value = '';
          heartbeat();
        }
        if (Date.now() >= syncAfter) {
          stage = 'sync';
          phase = 'syncing';
          detail = '';
          message.value = '正在同步店铺清单';
          heartbeat();
          const syncStarted = Date.now();
          const sync = await syncList(market);
          if (signal.aborted || recovery) return;
          if (Date.now() - syncStarted >= 1000) available = undefined;
          if (sync.state === 'loading') {
            delay = 5000;
            return;
          }
          syncAfter = Date.now() + 3600000;
        }
        // 操作员打开的页面、另一控制页的任务都不在本地 work 里。
        if (available === undefined && work.size < parallel.value) {
          try {
            available = await openStockWindow(market, signal);
          } catch (e) {
            if (signal.aborted || recovery) return;
            if (!capacityFull(e) || !work.size) {
              helperFailure(e, 'probe');
              return;
            }
            // 仍有商品正在巡检，等它释放标签页即可。
            available = 0;
          }
          if (signal.aborted || recovery) return;
        }
        const slots = Math.min(parallel.value - work.size, available ?? 0);
        if (slots > 0) {
          // Most refills request just one slot. Reserve by active work, not batch size.
          const reviewFirst = parallel.value === 1 ? claimed % 4 === 3 : !reviewing.size;
          stage = 'claim';
          const tasks = await request<Task[]>(
            path + '/claim?count=' + slots + '&review_first=' + reviewFirst,
            {
              method: 'POST',
              signal: AbortSignal.timeout(20000),
            },
          );
          if (!recovery) claimed += tasks.length;
          for (const task of tasks)
            void inspect(task).catch((e) => fail(e, 'report', 'result', task.asin));
          if (signal.aborted || recovery) return;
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
          return fail(e, 'request', stage);
        problem = diagnostic(e, stage);
        phase = 'retry';
        detail = 'request';
        message.value = '连接异常，30 秒后重试';
        delay = 30000;
      } finally {
        if (!signal.aborted) {
          heartbeat();
          if (recovery) {
            delay = Math.max(0, recovery.after - Date.now());
            warning.value = recovery.message + ' 暂停领取新任务，每 30 秒自动检测。';
            message.value = '等待巡检助手恢复';
          }
          wake = setTimeout(tick, delay);
        }
      }
    }
    message.value = '正在打开巡检窗口';
    heartbeat();
    beat = setInterval(() => heartbeat(true), 20000);
    void tick();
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

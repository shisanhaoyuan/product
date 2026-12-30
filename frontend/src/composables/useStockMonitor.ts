import { computed, onUnmounted, ref, watch } from 'vue';
import { request } from '../api/client';
import type { Market } from './useStockPatrol';
import { useAuth } from './useAuth';

const names = {
  starting: '启动中',
  syncing: '同步清单',
  running: '执行中',
  idle: '等待任务',
  verification: '等待验证',
  location: '等待邮编',
  retry: '正在重试',
  paused: '已暂停',
  failed: '异常停止',
  offline: '心跳中断',
  stalled: '回传停滞',
};
const details: Record<string, string> = {
  helper: '巡检助手异常',
  helper_timeout: '巡检助手 10 秒未响应',
  helper_disconnected: '巡检助手连接断开',
  helper_version: '请更新库存巡检助手并刷新商品库',
  helper_permission: '请在库存巡检助手中重新连接当前商品库',
  slots_full: '已有 4 个巡检任务，请检查是否重复启动',
  window_full: '巡检窗口已满，没有可复用标签页',
  window_timeout: '巡检窗口 10 秒未响应',
  window: '请检查专用窗口和标签页',
  request: '同步或领取任务异常',
  report: '库存回传异常',
  identity: '核对商品身份',
  postal: '读取配送地区',
  offer: '读取普通购买区库存',
  variant: '核对子变体',
  verification: '页面验证中',
};
type Runner = {
  phase: keyof typeof names;
  detail: string;
  diagnostic?: string;
  busy: number;
  slots: number;
  asin: string;
  seen: number;
  progress: number;
};
type Monitor = {
  now: number;
  sites: Record<
    Market,
    {
      runners: Runner[];
      last: number;
      pending: number;
      previous: Runner | null;
      last_helper_event?: { at: number; detail: string; asin: string } | null;
    }
  >;
};
const data = ref<Monitor>();
const failed = ref(false);
let users = 0;
let timer: ReturnType<typeof setInterval>;
let flight: Promise<void> | undefined;
let controller: AbortController | undefined;
export function refreshMonitor() {
  if (!users || flight) return flight;
  const abort = (controller = new AbortController());
  const timeout = setTimeout(() => abort.abort(), 12000);
  flight = request<Monitor>('/api/store-items/stock-patrol/monitor', {
    cache: 'no-store',
    signal: abort.signal,
  })
    .then((d) => {
      if (abort === controller) {
        data.value = d;
        failed.value = false;
      }
    })
    .catch(() => {
      if (abort === controller) failed.value = true;
    })
    .finally(() => {
      clearTimeout(timeout);
      if (abort === controller) flight = undefined;
    });
  return flight;
}
function visible() {
  clearInterval(timer);
  if (!document.hidden) {
    void refreshMonitor();
    timer = setInterval(refreshMonitor, 15000);
  }
}
function time(t: number, now: number) {
  if (!t) return '暂无';
  const date = new Date(t * 1000).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
  return now - t < 86400 ? date.slice(-8) : date;
}
function describe(market: Market) {
  const d = data.value,
    site = d?.sites[market];
  const runners = site?.runners ?? [];
  const alerts = runners.filter((r) =>
    ['failed', 'retry', 'offline', 'stalled', 'verification', 'location'].includes(r.phase),
  );
  const lead = alerts[0] ?? runners.find((r) => r.phase === 'running') ?? runners[0];
  const label = failed.value
    ? '监控连接异常'
    : !site
      ? '读取中'
      : lead
        ? names[lead.phase]
        : site.pending
          ? '终端状态未知'
          : '未启动';
  const alert = failed.value || !!alerts.length || (!lead && !!site?.pending);
  const online = runners.filter((r) => !['paused', 'failed', 'offline'].includes(r.phase));
  const busy = online.reduce((v, r) => v + r.busy, 0),
    slots = online.reduce((v, r) => v + r.slots, 0);
  const now = d?.now ?? 0;
  const notes = runners
    .map((r) => {
      const cause =
        r.phase === 'offline'
          ? '超过 150 秒未收到心跳'
          : r.phase === 'stalled'
            ? '执行中超过 3 分钟无回传'
            : r.phase === 'verification'
              ? '请在巡检端完成验证'
              : r.phase === 'location'
                ? '请在巡检端确认配送邮编'
                : '';
      return [
        runners.length > 1
          ? names[r.phase] + ' ' + r.busy + '/' + r.slots + ' · ' + time(r.seen, now)
          : '',
        cause,
        r.diagnostic || details[r.detail],
        r.asin,
      ]
        .filter(Boolean)
        .join(' · ');
    })
    .filter(Boolean);
  const incident = site?.last_helper_event;
  if (
    incident &&
    !runners.some((r) => ['retry', 'failed'].includes(r.phase) && r.detail === incident.detail)
  ) {
    notes.push(
      ['上次助手异常 ' + time(incident.at, now), details[incident.detail], incident.asin]
        .filter(Boolean)
        .join(' · '),
    );
  }
  if (lead?.phase === 'retry' && !['request', 'report'].includes(lead.detail))
    notes.push('暂停领取新任务，每 30 秒自动检测');
  if (site?.pending) notes.push(site.pending + ' 个任务尚未归还');
  return {
    market,
    label,
    alert,
    online: !!online.length && !failed.value,
    load:
      slots && !failed.value
        ? online.length > 1
          ? online.length + ' 个巡检会话'
          : busy + '/' + slots
        : '',
    previous:
      site?.previous && !failed.value
        ? [
            time(site.previous.seen, now),
            names[site.previous.phase],
            site.previous.diagnostic || details[site.previous.detail],
            site.previous.asin,
          ]
            .filter(Boolean)
            .join(' · ')
        : '',
    seen: time(lead?.seen ?? 0, now),
    last: time(site?.last ?? 0, now),
    notes: failed.value ? ['无法获取实时状态，正在重试'] : notes,
  };
}
export function useStockMonitor() {
  const { auth } = useAuth();
  const release = watch(
    () =>
      auth.user?.catalog_admin || auth.user?.role === 'stock_patrol' ? auth.user?.id : undefined,
    (id, _, cleanup) => {
      if (!id) return;
      if (++users === 1) {
        document.addEventListener('visibilitychange', visible);
        visible();
      }
      cleanup(() => {
        if (--users) return;
        document.removeEventListener('visibilitychange', visible);
        clearInterval(timer);
        controller?.abort();
        controller = undefined;
        flight = undefined;
        data.value = undefined;
        failed.value = false;
      });
    },
    { immediate: true },
  );
  onUnmounted(release);
  return computed(() => ({ US: describe('US'), CA: describe('CA') }));
}

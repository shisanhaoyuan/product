import { computed, onMounted, onUnmounted, ref } from 'vue';
import { request } from '../api/client';

interface Quota {
  configured: boolean;
  enabled: boolean;
  mode: 'basic' | 'buybox';
  markets: string[];
  hourly_limit: number;
  hourly_used: number;
  hourly_reserved: number;
  hourly_total: number;
  remaining: number | null;
  rate: number | null;
  observed: number | null;
  server_time: number;
  refill_at: number | null;
  stale: boolean;
  refreshing: boolean;
  blocked_until: number;
  policy_error: string;
}

export const quota = ref<Quota>();
export const quotaBusy = ref(false);
const failed = ref(false);
const clock = ref(Date.now());
let offset = 0;
let flight: Promise<void> | undefined;
let retry: ReturnType<typeof setTimeout> | undefined;

export function refreshQuota(force = false): Promise<void> {
  if (flight) return flight;
  clearTimeout(retry);
  quotaBusy.value = true;
  flight = request<Quota>('/api/keepa/quota' + (force ? '?refresh=true' : ''), {
    cache: 'no-store',
  })
    .then((data) => {
      offset = data.server_time - Date.now();
      clock.value = data.server_time;
      quota.value = data;
      failed.value = false;
      if (data.refreshing && !document.hidden) retry = setTimeout(refreshQuota, 2000);
    })
    .catch(() => {
      failed.value = true;
    })
    .finally(() => {
      quotaBusy.value = false;
      flight = undefined;
    });
  return flight;
}

// The header owns the single timer. The editor and dashboard share the same reading.
export function useQuotaPolling() {
  let tick: ReturnType<typeof setInterval>;
  let poll: ReturnType<typeof setInterval>;
  function visible() {
    clearInterval(poll);
    clearInterval(tick);
    clearTimeout(retry);
    if (document.hidden) return;
    clock.value = Date.now() + offset;
    void refreshQuota();
    poll = setInterval(refreshQuota, 30000);
    tick = setInterval(() => {
      clock.value = Date.now() + offset;
    }, 1000);
  }
  onMounted(() => {
    visible();
    document.addEventListener('visibilitychange', visible);
  });
  onUnmounted(() => {
    clearInterval(poll);
    clearInterval(tick);
    clearTimeout(retry);
    document.removeEventListener('visibilitychange', visible);
  });
}

export const fmt = (n: number) => n.toLocaleString('zh-CN');
export const quotaOld = computed(
  () =>
    failed.value ||
    !!quota.value?.stale ||
    (!!quota.value?.observed && clock.value - quota.value.observed > 60000),
);
export const balance = computed(() => {
  const q = quota.value;
  if (q && !q.configured) return '未配置';
  return q?.remaining == null ? (quotaOld.value ? '暂不可用' : '—') : fmt(q.remaining);
});
export const severity = computed(() => {
  const q = quota.value;
  if (quotaOld.value || q?.remaining == null) return 'muted';
  if (q.remaining <= 0) return 'empty';
  return q.remaining < (q.rate || 1) ? 'low' : 'ok';
});
export const readingTime = computed(() =>
  quota.value?.observed
    ? new Date(quota.value.observed).toLocaleTimeString('zh-CN', {
        hour12: false,
        timeZone: 'Asia/Shanghai',
      })
    : '—',
);
export const countdown = computed(() => {
  const q = quota.value;
  if (quotaOld.value || !q?.refill_at) return '—';
  const seconds = Math.ceil((q.refill_at - clock.value) / 1000);
  return seconds > 0 ? seconds + ' 秒' : '等待回执';
});
export const patrolState = computed(() => {
  const q = quota.value;
  if (!q) return '读取中';
  if (!q.configured) return '未配置';
  if (q.policy_error) return '配置异常';
  if (!q.enabled) return '已暂停';
  if (
    q.blocked_until * 1000 > clock.value ||
    q.hourly_used >= q.hourly_limit ||
    (!quotaOld.value && q.remaining != null && q.remaining <= 0)
  )
    return '等待额度';
  return '已开启';
});
export const modeName = computed(() => (quota.value?.mode === 'buybox' ? 'Buy Box' : '基础新品'));
export const pct = computed(() => {
  const q = quota.value;
  return q?.hourly_limit ? Math.min(100, (100 * q.hourly_used) / q.hourly_limit) : 0;
});

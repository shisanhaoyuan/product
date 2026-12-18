import { computed, ref, toValue, type MaybeRefOrGetter } from 'vue';
import { useAuth } from './useAuth';
import { catalogApi } from '../api/client';
import type { Stats } from '../api/types';

const bySource = ref<Record<string, Stats>>({});
const pending = new Map<string, Promise<void>>();
export function useCatalog(source: MaybeRefOrGetter<string> = 'Amazon') {
  const { auth } = useAuth();
  const cacheKey = computed(() => `${auth.user?.id ?? 'local'}:${toValue(source)}`);
  const stats = computed(() => bySource.value[cacheKey.value]);
  function refreshStats(): Promise<void> {
    const key = cacheKey.value;
    const existing = pending.get(key);
    if (existing) return existing;
    const task = catalogApi
      .stats(toValue(source))
      .then((value) => {
        bySource.value[key] = value;
      })
      .finally(() => {
        pending.delete(key);
      });
    pending.set(key, task);
    return task;
  }
  return { stats, refreshStats };
}

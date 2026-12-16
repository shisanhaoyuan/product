import { onMounted, onUnmounted, onActivated, onDeactivated, ref } from 'vue';
import { publishingApi, type AIModelOption } from '../api/publishing';

const channels = ref<AIModelOption[]>([]);
const state = ref<'loading' | 'ready' | 'error'>('loading');
let subscribers = 0;
let timer: ReturnType<typeof setTimeout> | undefined;
let controller: AbortController | undefined;
let epoch = 0;

async function refresh(generation: number) {
  if (generation !== epoch || !subscribers) return;
  if (typeof document !== 'undefined' && document.hidden) {
    timer = setTimeout(() => void refresh(generation), 5000);
    return;
  }
  const request = new AbortController();
  controller = request;
  const timeout = setTimeout(() => request.abort(), 8000);
  try {
    const result = await publishingApi.aiModels(request.signal);
    if (generation === epoch) {
      channels.value = result.channels || [];
      state.value = 'ready';
    }
  } catch {
    if (generation === epoch) state.value = 'error';
  } finally {
    clearTimeout(timeout);
    if (generation === epoch) {
      controller = undefined;
      if (subscribers) timer = setTimeout(() => void refresh(generation), 5000);
    }
  }
}

// List and editor share one poll, including when both model pickers are visible.
export function subscribeAIUsage() {
  if (++subscribers === 1) {
    state.value = 'loading';
    void refresh(++epoch);
  }
  let active = true;
  return () => {
    if (!active) return;
    active = false;
    if (--subscribers === 0) {
      ++epoch;
      clearTimeout(timer);
      controller?.abort();
      controller = undefined;
      channels.value = [];
      state.value = 'loading';
    }
  };
}

export function useAIUsage() {
  let stop: (() => void) | undefined;
  const start = () => { stop ||= subscribeAIUsage(); };
  const finish = () => { stop?.(); stop = undefined; };
  onMounted(start);
  onActivated(start);
  onDeactivated(finish);
  onUnmounted(finish);
  return { channels, state };
}

import { onScopeDispose, reactive } from 'vue';
import { catalogApi } from '../api/client';
import type { ProductSummary, Variant } from '../api/types';
import { errorMessage } from '../utils/display';

export interface VariantPreviewState {
  expanded: boolean;
  hasPreview?: boolean;
  loading: boolean;
  error: string;
  variants?: Variant[];
}

export function useVariantPreview() {
  const states = reactive(new Map<string, VariantPreviewState>());
  const controllers = new Map<string, AbortController>();
  const closed: VariantPreviewState = { expanded: false, loading: false, error: '' };
  let disposed = false;
  function clear() {
    controllers.forEach(controller => controller.abort());
    controllers.clear();
    states.clear();
  }
  const state = (id: string) => states.get(id) ?? closed;
  function openMatches(products: ProductSummary[]) {
    for (const product of products) {
      if (product.variant_search?.preview.length)
        states.set(product.id, { ...closed, expanded: true, hasPreview: true });
    }
  }

  async function load(id: string) {
    const current = states.get(id);
    if (!current || current.loading || current.variants !== undefined) return;
    const controller = new AbortController();
    controllers.set(id, controller);
    current.loading = true;
    current.error = '';
    try {
      const detail = await catalogApi.product(id, controller.signal);
      if (!controller.signal.aborted) current.variants = detail.variants;
    } catch (error) {
      if (!controller.signal.aborted) current.error = errorMessage(error);
    } finally {
      current.loading = false;
      if (controllers.get(id) === controller) controllers.delete(id);
    }
  }

  async function toggle(id: string) {
    if (disposed) return;
    if (!states.has(id)) states.set(id, { ...closed });
    const current = states.get(id)!;
    current.expanded = !current.expanded;
    if (current.expanded && !current.hasPreview) await load(id);
  }

  onScopeDispose(() => {
    disposed = true;
    clear();
  });

  return { state, toggle, openMatches, load, clear };
}

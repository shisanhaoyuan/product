import { effectScope } from 'vue';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { catalogApi } from '../api/client';
import type { ProductDetail, ProductSummary, Variant } from '../api/types';
import { useVariantPreview } from './useVariantPreview';

const detail = (sku: string) => ({ variants: [{ sku } as Variant] }) as ProductDetail;
const scopes: ReturnType<typeof effectScope>[] = [];
function preview() {
  const scope = effectScope();
  scopes.push(scope);
  return scope.run(useVariantPreview)!;
}
afterEach(() => {
  scopes.splice(0).forEach((scope) => scope.stop());
  vi.restoreAllMocks();
});

describe('product search variant previews', () => {
  it('shows search matches without fetching sibling details until explicitly requested', async () => {
    const fetch = vi.spyOn(catalogApi, 'product').mockResolvedValue(detail('child'));
    const variants = preview();
    variants.openMatches([{ id: 'parent', variant_search: { preview: [{ sku: 'child' }] } }, { id: 'other' }] as ProductSummary[]);
    expect(variants.state('parent').expanded).toBe(true);
    expect(variants.state('other').expanded).toBe(false);
    await variants.toggle('parent');
    await variants.toggle('parent');
    expect(fetch).not.toHaveBeenCalled();
    await variants.load('parent');
    expect(fetch).toHaveBeenCalledTimes(1);
    variants.clear();
    expect(variants.state('parent').expanded).toBe(false);
  });

  it('releases previous-page data and cannot restore it from a late response', async () => {
    const pending: { resolve: (value: ProductDetail) => void; signal: AbortSignal }[] = [];
    vi.spyOn(catalogApi, 'product').mockImplementation((_id, signal) => new Promise(resolve => {
      pending.push({ resolve, signal: signal! });
    }));
    const variants = preview();
    const old = variants.toggle('parent');
    variants.clear();
    expect(pending[0]!.signal.aborted).toBe(true);
    expect(variants.state('parent').expanded).toBe(false);
    const current = variants.toggle('parent');
    pending[0]!.resolve(detail('old'));
    await old;
    expect(variants.state('parent').loading).toBe(true);
    expect(variants.state('parent').variants).toBeUndefined();
    // Finishing the old request must not remove the newer request's controller.
    variants.clear();
    expect(pending[1]!.signal.aborted).toBe(true);
    pending[1]!.resolve(detail('new'));
    await current;
    expect(variants.state('parent').variants).toBeUndefined();
  });

  it('releases completed previews on page changes and scope disposal', async () => {
    vi.spyOn(catalogApi, 'product').mockResolvedValue(detail('child'));
    const variants = preview();
    await variants.toggle('parent');
    variants.clear();
    expect(variants.state('parent').variants).toBeUndefined();
    await variants.toggle('parent');
    expect(catalogApi.product).toHaveBeenCalledTimes(2);
    scopes[0]!.stop();
    expect(variants.state('parent').variants).toBeUndefined();
    await variants.toggle('after-disposal');
    expect(catalogApi.product).toHaveBeenCalledTimes(2);
  });
  it('loads only on expansion and reuses children after collapse and reopening', async () => {
    const fetch = vi.spyOn(catalogApi, 'product').mockResolvedValue(detail('child'));
    const variants = preview();
    expect(variants.state('parent').expanded).toBe(false);
    expect(fetch).not.toHaveBeenCalled();
    await variants.toggle('parent');
    expect(variants.state('parent').variants?.[0]?.sku).toBe('child');
    await variants.toggle('parent');
    expect(variants.state('parent').expanded).toBe(false);
    await variants.toggle('parent');
    expect(variants.state('parent').expanded).toBe(true);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it('keeps products independent even when responses arrive out of order', async () => {
    let resolveFirst!: (value: ProductDetail) => void;
    const fetch = vi.spyOn(catalogApi, 'product').mockImplementation(async (id) => {
      if (id === 'first')
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      return detail('second-child');
    });
    const variants = preview();
    const first = variants.toggle('first');
    await variants.toggle('second');
    expect(variants.state('first').loading).toBe(true);
    expect(variants.state('second').variants?.[0]?.sku).toBe('second-child');
    await variants.toggle('first');
    await variants.toggle('first');
    expect(fetch).toHaveBeenCalledTimes(2);
    resolveFirst(detail('first-child'));
    await first;
    expect(variants.state('first').variants?.[0]?.sku).toBe('first-child');
    expect(variants.state('second').variants?.[0]?.sku).toBe('second-child');
  });

  it('allows retry after failure without closing the panel', async () => {
    vi.spyOn(catalogApi, 'product')
      .mockRejectedValueOnce(new Error('网络错误'))
      .mockResolvedValueOnce(detail('child'));
    const variants = preview();
    await variants.toggle('parent');
    expect(variants.state('parent').error).toBe('网络错误');
    expect(variants.state('parent').expanded).toBe(true);
    await variants.load('parent');
    expect(variants.state('parent').error).toBe('');
    expect(variants.state('parent').variants?.[0]?.sku).toBe('child');
  });

  it('caches empty results and aborts pending work when leaving the page', async () => {
    let signal: AbortSignal | undefined;
    vi.spyOn(catalogApi, 'product').mockImplementation(async (_id, requestSignal) => {
      signal = requestSignal;
      return { variants: [] } as unknown as ProductDetail;
    });
    const variants = preview();
    await variants.toggle('empty');
    await variants.toggle('empty');
    await variants.toggle('empty');
    expect(catalogApi.product).toHaveBeenCalledTimes(1);
    vi.mocked(catalogApi.product).mockImplementation(async (_id, requestSignal) => {
      signal = requestSignal;
      return new Promise(() => {});
    });
    void variants.toggle('pending');
    expect(signal?.aborted).toBe(false);
    scopes[0]!.stop();
    expect(signal?.aborted).toBe(true);
  });
});

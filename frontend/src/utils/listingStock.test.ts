import { expect, it } from 'vitest';
import type { ListingRow } from '../api/publishing';
import { assertTargetStockPreserved } from './listingStock';

it('rejects a save or validation response that drops or changes manually entered stock including zero', () => {
  for (const quantity of [0, 10, 23]) {
    const before = [{ platform_sku: 'MY12CIMI7U', target_stock: quantity }] as ListingRow[];
    expect(() => assertTargetStockPreserved(before, [{ platform_sku: 'MY12CIMI7U' }] as ListingRow[])).toThrow('已保留本页输入');
    expect(() => assertTargetStockPreserved(before, [{ ...before[0]!, target_stock: quantity + 1 }])).toThrow();
    expect(() => assertTargetStockPreserved(before, before)).not.toThrow();
  }
});

it('matches by SKU rather than response order and accepts system defaults for blank rows', () => {
  const before = [{ platform_sku: 'A', target_stock: 10 }, { platform_sku: 'B', target_stock: 0 }, { platform_sku: 'C' }] as ListingRow[];
  expect(() => assertTargetStockPreserved(before, [
    { ...before[2]!, target_stock: 10 }, before[1]!, before[0]!,
  ])).not.toThrow();
});

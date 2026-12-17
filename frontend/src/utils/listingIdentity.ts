import type { ListingRow } from '../api/publishing';
import type { PrelistingPreview, ProductDetail } from '../api/types';

const normalizedAsin = (value: string) => (value || '').trim().toUpperCase();

// Older stores and frozen previews only saved the two characters following MY.
export function skuPrefix(code?: string | null) {
  return code?.length === 2 ? 'MY' + code : code || '';
}

// Resolve inside this store's document: platform SKU -> its own source child ASIN.
// A source SKU label is never needed to join the two editor surfaces.
export function listingAsins(rows: ListingRow[], basis: PrelistingPreview) {
  const result: Record<string, string> = {};
  const byListing = new Map<string, Map<string, string>>();
  for (const item of basis.items) {
    if (!['Amazon', 'Amazon_CA'].includes(item.source || '')) continue;
    const bySku = byListing.get(item.listing_id) ?? new Map<string, string>();
    byListing.set(item.listing_id, bySku);
    for (const variant of item.variants) {
      const sku = variant.platform_sku;
      if (sku) bySku.set(sku, bySku.has(sku) ? '' : normalizedAsin(variant.asin));
    }
  }
  for (const row of rows) {
    const asin = byListing.get(row.listing_id)?.get(row.platform_sku);
    if (asin) result[row.platform_sku] = asin;
  }
  return result;
}

export function listingIdentityLabel(platformSku: string, asins: Record<string, string>) {
  return asins[platformSku] ? `ASIN ${asins[platformSku]}` : platformSku;
}

export function listingSourceRecord(product: ProductDetail, sourceSku: string, asin: string) {
  const candidates = product.variants.length ? product.variants : [product];
  // Amazon joins by ASIN. Suppliers without ASIN retain their own product identity.
  const matches = ['Amazon', 'Amazon_CA'].includes(product.source || '')
    ? candidates.filter(
        (candidate) => !!asin.trim() && normalizedAsin(candidate.asin) === normalizedAsin(asin),
      )
    : candidates.filter((candidate) => candidate.sku === sourceSku);
  return matches.length === 1 ? matches[0] : undefined;
}

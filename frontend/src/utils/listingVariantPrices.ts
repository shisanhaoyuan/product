import type { ListingDocument, ListingRow, ListingVariantGroup } from '../api/publishing';
import { money } from './display';
import { listingCardSource } from './listingCardSource';

/** 按来源商品和平台 SKU 精确关联价格；倍率价沿用后端计价结果，实际售价读取最新草稿。 */
export function listingVariantPrices(doc: ListingDocument) {
  const items = new Map(doc.basis.items.map(item => [item.listing_id, item]));
  const currency = doc.currency || doc.store.currency || (doc.marketplace === 'CA' ? 'CAD' : 'USD');
  return Object.fromEntries(doc.rows.map(row => {
    const item = items.get(row.listing_id);
    const matches = item?.variants.filter(variant => variant.platform_sku === row.platform_sku) || [];
    const variant = matches.length === 1 ? matches[0] : undefined;
    const review = doc.source_price_reviews?.[row.platform_sku];
    const source = listingCardSource(row, item, currency, review?.original_price);
    return [row.platform_sku, {
      sourcePrice: source.sourcePrice,
      shippingPrice: source.shippingPrice,
      shippingKnown: source.shippingKnown,
      sourceLabel: source.sourceLabel,
      sourceHeading: source.amazon ? '亚马逊价格' : '来源价格',
      calculatedPrice: money(review?.price ?? variant?.price, currency),
      listingPrice: source.listingPrice,
      multiplier: review?.multiplier ?? doc.basis.multiplier,
    }];
  }));
}

export type VariantPriceDisplay = ReturnType<typeof listingVariantPrices>[string];

/** 没有平台变体组时仍列出同一来源商品的全部草稿行，仅作为价格展示，不写入分组字段。 */
export function priceOnlyGroup(rows: ListingRow[], listingId: string): ListingVariantGroup {
  const family = rows.filter(row => row.listing_id === listingId);
  return {
    listing_id: listingId, group_id: '', axes: [], allowed_axes: [], primary_sku: '',
    skus: family.map(row => row.platform_sku), errors: [], locked: false,
    members: family.map(row => ({
      platform_sku: row.platform_sku, source_sku: row.source_sku,
      values: row.visible, primary: false, in_batch: true,
    })),
  };
}

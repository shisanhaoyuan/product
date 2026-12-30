import type { AmazonCost, ListingDocument, ListingRow, ListingVariantGroup } from '../api/publishing';
import { money } from './display';
import { listingCardSource } from './listingCardSource';
import { amazonStockLabel } from './listingStock';

/** 按来源商品和平台 SKU 精确关联价格；倍率价沿用后端计价结果，实际售价读取最新草稿。 */
export function listingVariantPrices(doc: ListingDocument, edits: Record<string, AmazonCost> = {}) {
  const items = new Map(doc.basis.items.map(item => [item.listing_id, item]));
  const currency = doc.currency || doc.store.currency || (doc.marketplace === 'CA' ? 'CAD' : 'USD');
  return Object.fromEntries(doc.rows.map(row => {
    const item = items.get(row.listing_id);
    const matches = item?.variants.filter(variant => variant.platform_sku === row.platform_sku) || [];
    const variant = matches.length === 1 ? matches[0] : undefined;
    const review = doc.source_price_reviews?.[row.platform_sku];
    const edit = edits[row.platform_sku];
    const source = listingCardSource(row, item, currency, edit?.original_price ?? review?.original_price,
      edit?.shipping_fee ?? review?.shipping_fee);
    const calculated = edit ? amazonSellingPrice(edit, doc.basis.multiplier) : review?.price ?? variant?.price;
    return [row.platform_sku, {
      amazon: source.amazon, currency, sourceCurrency: source.sourceCurrency,
      stockLabel: amazonStockLabel(variant?.stock_state),
      availability: variant?.availability,
      amount: source.sourceAmount, shipping: edit?.shipping_fee ?? source.shippingAmount,
      invalidCost: !!edit && calculated == null,
      selling: String(row.orderable.price ?? ''),
      sourcePrice: source.sourcePrice,
      feeLabel: source.feeLabel, shippingPrice: source.shippingPrice,
      shippingKnown: source.shippingKnown,
      shippingIncluded: source.shippingIncluded,
      sourceLabel: source.sourceLabel,
      fulfillment: source.fulfillment,
      sourceHeading: source.amazon ? '亚马逊价格' : '来源价格',
      calculatedPrice: money(calculated, currency),
      listingPrice: source.listingPrice,
      multiplier: review?.multiplier ?? doc.basis.multiplier,
    }];
  }));
}

// 与后端 suggested_msrp 一致：取两倍售价的整数部分，再加 0.99。
export function suggestedMsrp(price: number) {
  return Math.floor(price * 2) + 0.99;
}

// 与后端 Decimal 一致，用整数分和十进制倍率计算，避免浮点误差少算一元。
export function amazonSellingPrice(cost: AmazonCost, multiplier: string) {
  const cents = (value: string) => {
    if (!/^\d{1,8}(?:\.\d{1,2})?$/.test(value) || Number(value) > 10000000) return null;
    const [whole, fraction = ''] = value.split('.');
    return BigInt(whole + fraction.padEnd(2, '0'));
  };
  const price = cents(cost.original_price), fee = cents(cost.shipping_fee);
  if (!price || fee == null || !/^\d+(?:\.\d+)?$/.test(multiplier) || Number(multiplier) <= 0) return null;
  const [whole, fraction = ''] = String(multiplier).split('.');
  const dollars = (price + fee) * BigInt(whole + fraction) / (100n * 10n ** BigInt(fraction.length));
  return dollars < 10000000n ? Number(dollars) + 0.99 : null;
}

// The price column acts on the entire batch, independent of table filters and selection.
export function missingKeepaSkus(doc: ListingDocument, prices = listingVariantPrices(doc)) {
  return doc.rows.filter(({ platform_sku: sku }) => {
    const price = prices[sku];
    if (!price?.amazon || !['unsubmitted', 'failed', 'rejected', 'unpublished'].includes(
      doc.results[sku]?.status || 'unsubmitted')) return false;
    // 与亚马逊价格列共用同一份金额，包含手填成本和 Keepa 含运费价。
    const amount = Number(price.amount);
    return !(amount > 0 && amount <= 10000000) || ['', '0', '0.0', '0.00'].includes(price.selling.trim());
  }).map(row => row.platform_sku);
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

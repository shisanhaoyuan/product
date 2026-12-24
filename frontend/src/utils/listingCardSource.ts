import type { ListingRow } from '../api/publishing';
import type { PrelistingPreview } from '../api/types';
import { money, plain, safeUrl } from './display';

type SourceItem = PrelistingPreview['items'][number];

/** 只在当前来源商品中按平台 SKU 找变体，分别保留来源币种和刊登币种。 */
export function listingCardSource(row: ListingRow, item: SourceItem | undefined, currency: string, reviewedPrice?: string, reviewedShipping?: string | null) {
  const matches = item?.variants.filter(variant => variant.platform_sku === row.platform_sku) || [];
  const variant = matches.length === 1 ? matches[0] : undefined;
  const amazon = item?.source === 'Amazon' || item?.source === 'Amazon_CA';
  const sourceCurrency = variant?.currency || (item?.source?.endsWith('_CA') ? 'CAD' : 'USD');
  const original = reviewedPrice ?? (amazon ? variant?.original : variant?.unit_price);
  const sourcePrice = original ?? variant?.source_price;
  const shipping = reviewedShipping ?? variant?.shipping_fee;
  const shippingKnown = shipping != null && String(shipping).trim() !== '' && Number.isFinite(Number(shipping)) && Number(shipping) >= 0;
  const asin = variant?.asin?.trim().toUpperCase() || '';
  let url = safeUrl(variant?.content?.source_url);
  if (amazon) {
    const host = item?.source === 'Amazon_CA' ? 'www.amazon.ca' : 'www.amazon.com';
    // 原采集链接可能已跳到父商品，用当前变体 ASIN 生成对应站点的商品直链。
    url = /^[A-Z0-9]{10}$/.test(asin) ? `https://${host}/dp/${asin}` : '';
  }
  return {
    url,
    amazon,
    fulfillment: variant?.price_source ? {
      kind: variant.price_source, reason: variant.price_reason,
      fba: money(variant.fba_price, sourceCurrency), fbm: money(variant.fbm_price, sourceCurrency),
      selected: money(variant.selected_price, sourceCurrency),
    } : undefined,
    asin,
    sourceCurrency, sourceAmount: String(sourcePrice ?? ''), shippingAmount: shippingKnown ? String(shipping) : '',
    sourceLabel: reviewedPrice != null ? '核对原价' : variant?.price_source === 'FBA' || variant?.price_source === 'FBM'
      ? `来源售价（${variant.price_source}）` : original != null ? '来源原价' : '来源售价',
    sourcePrice: sourcePrice != null ? money(sourcePrice, sourceCurrency) : '未采集',
    shippingPrice: shippingKnown ? money(shipping, sourceCurrency) : '须人工核实',
    shippingKnown,
    listingPrice: money(typeof row.orderable.price === 'number' || typeof row.orderable.price === 'string' ? row.orderable.price : null, currency),
    title: plain(variant?.content?.copy?.title || item?.title || '来源商品'),
    image: variant?.content?.images?.[0] || '',
    seller: variant?.content?.seller || '',
    observedAt: item?.observed_at || '',
  };
}

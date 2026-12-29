import { describe, expect, it } from 'vitest';
import type { ListingRow } from '../api/publishing';
import type { PrelistingPreview } from '../api/types';
import { listingCardSource } from './listingCardSource';

/** 构造同一商品的两条变体，故意把目标放在第二条以检查身份匹配。 */
function sample() {
  const row: ListingRow = {
    listing_id: 'parent', platform_sku: 'MY12TARGET', source_sku: 'B000000002',
    product_type: '', fulfillment_center_id: '', visible: {}, extra: {},
    identification: { mode: 'identifier', type: 'GTIN', value: '', submission_id: '' },
    orderable: { price: '42.50' },
  };
  const item = {
    listing_id: 'parent', source: 'Amazon_CA', title: 'Source title',
    variants: [
      { platform_sku: 'MY12OTHER', asin: 'B000000001', original: '999' },
      { platform_sku: 'MY12TARGET', asin: ' b000000002 ', original: '25', source_price: '20',
        current_price: '42.50', currency: 'CAD', content: { source_url: 'https://www.amazon.com/dp/B000000001' } },
    ],
  } as PrelistingPreview['items'][number];
  return { row, item };
}

describe('listing card source details', () => {
  it('shows a regular price without assigning an unknown shipper to FBA or FBM', () => {
    const { row, item } = sample();
    Object.assign(item.variants[1]!, { price_source: 'WEB', original: null, selected_price: 20,
      web_adjustment: 0, shipping_fee: '0.00' });
    expect(listingCardSource(row, item, 'CAD')).toMatchObject({
      sourceAmount: '20', sourceLabel: '网页普通价 · 不加价', shippingKnown: true,
      shippingAmount: '0.00', fulfillment: undefined,
    });
  });
  it('shows Keepa landed total without guessing fulfillment or a zero shipping fee', () => {
    const { row, item } = sample();
    Object.assign(item.variants[1]!, { price_source: 'KEEPA_NEW', landed: '34.99', shipping_fee: null });
    expect(listingCardSource(row, item, 'CAD')).toMatchObject({
      sourceAmount: '34.99', shippingIncluded: true, shippingAmount: '', shippingPrice: '已含运费',
      fulfillment: undefined,
    });
    expect(listingCardSource(row, item, 'CAD', '25', '5')).toMatchObject({
      sourceAmount: '25', shippingIncluded: false, shippingAmount: '5',
    });
  });
  it('labels the website adjustment separately from a manual shipping fee', () => {
    const { row, item } = sample();
    Object.assign(item.variants[1]!, { price_source: 'FBA', original: null, selected_price: 27,
      web_adjustment: 7, fba_shipping: 4.99, shipping_fee: '7.00' });
    expect(listingCardSource(row, item, 'CAD')).toMatchObject({
      sourceAmount: '20', feeLabel: '固定加价', shippingAmount: '7.00', fulfillment: { selected: 'CAD 27.00' },
    });
    expect(listingCardSource(row, item, 'CAD', '22', '1.99')).toMatchObject({
      feeLabel: '来源运费', shippingAmount: '1.99',
    });
  });
  it('shows captured shipping including zero and flags missing or invalid amounts', () => {
    const { row, item } = sample();
    for (const [fee, expected, known] of [['9.99', 'CAD 9.99', true], ['0.00', 'CAD 0.00', true],
      [null, '须人工核实', false], ['', '须人工核实', false], ['-1', '须人工核实', false]] as const) {
      item.variants[1]!.shipping_fee = fee;
      expect(listingCardSource(row, item, 'CAD')).toMatchObject({ shippingPrice: expected, shippingKnown: known });
    }
  });
  it('matches the exact variant and keeps source and listing currencies separate', () => {
    const { row, item } = sample();
    expect(listingCardSource(row, item, 'USD')).toMatchObject({
      url: 'https://www.amazon.ca/dp/B000000002', sourcePrice: 'CAD 25.00', listingPrice: '$42.50',
    });
    item.source = 'Amazon';
    expect(listingCardSource(row, item, 'CAD').url).toBe('https://www.amazon.com/dp/B000000002');
  });

  it('uses reviewed original prices and reflects unsaved listing price edits', () => {
    const { row, item } = sample();
    row.orderable.price = '51';
    expect(listingCardSource(row, item, 'CAD', '30')).toMatchObject({
      sourceLabel: '核对原价', sourcePrice: 'CAD 30.00', listingPrice: 'CAD 51.00',
    });
  });

  it('labels a source selling-price fallback without using the marked-up current price', () => {
    const { row, item } = sample();
    item.variants[1]!.original = null;
    expect(listingCardSource(row, item, 'CAD')).toMatchObject({ sourceLabel: '来源售价', sourcePrice: 'CAD 20.00' });
    item.variants[1]!.source_price = null;
    expect(listingCardSource(row, item, 'CAD').sourcePrice).toBe('未采集');
  });

  it('does not borrow links or prices from another or ambiguously matched variant', () => {
    const { row, item } = sample();
    item.variants.push({ ...item.variants[1]! });
    expect(listingCardSource(row, item, 'CAD')).toMatchObject({ url: '', sourcePrice: '未采集' });
    expect(listingCardSource(row, undefined, 'CAD')).toMatchObject({ url: '', sourcePrice: '未采集' });
  });
});

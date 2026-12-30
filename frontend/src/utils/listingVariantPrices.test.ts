import { expect, it } from 'vitest';
import type { ListingDocument } from '../api/publishing';
import { amazonSellingPrice, listingVariantPrices, missingKeepaSkus, suggestedMsrp } from './listingVariantPrices';

it('finds missing Amazon costs even when every selling price is filled, without re-querying known costs', () => {
  const variants = [
    { platform_sku: 'missing', price_source: 'NONE', current_price: '55' },
    { platform_sku: 'manual' },
    { platform_sku: 'keepa', price_source: 'KEEPA_NEW', landed: '34.99' },
    { platform_sku: 'web', source_price: '29.99' },
    { platform_sku: 'published' },
  ];
  const doc = {
    currency: 'CAD', basis: { multiplier: '1.2', items: [
      { listing_id: 'ca', source: 'Amazon_CA', variants },
      { listing_id: 'other', source: 'Giga', variants: [{ platform_sku: 'other' }] },
    ] },
    rows: [...variants, { platform_sku: 'other' }].map(({ platform_sku }) => ({
      listing_id: platform_sku === 'other' ? 'other' : 'ca', platform_sku, orderable: { price: 80 },
    })),
    results: { published: { status: 'published' } },
    source_price_reviews: { manual: { original_price: '28.00' } },
  } as unknown as ListingDocument;
  expect(missingKeepaSkus(doc)).toEqual(['missing']);
  const prices = listingVariantPrices(doc, { missing: { original_price: '40', shipping_fee: '0' } });
  expect(missingKeepaSkus(doc, prices)).toEqual([]);
});

it('keeps both automatic prices at .99 without carrying a dollar', () => {
  const price = amazonSellingPrice({ original_price: '18.18', shipping_fee: '0' }, '1.1');
  expect(price).toBe(19.99);
  expect(suggestedMsrp(price!)).toBe(39.99);
  expect(suggestedMsrp(87.99)).toBe(175.99);
});

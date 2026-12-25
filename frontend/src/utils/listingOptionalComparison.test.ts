import { expect, it } from 'vitest';
import type { GenerationJob, ListingDocument, ListingSpec } from '../api/publishing';
import { attributeText, compareOptional } from './listingOptionalComparison';

const specs: Record<string, ListingSpec> = {
  chair: { digest: '', labels: {}, sections: { visible: {
    properties: { color: {}, size: {}, finish: {}, material: {}, note: { comments: '@group=Recommended' } },
  } } },
};

it('keeps common and wholly blank attributes separate, compares only applicable siblings', () => {
  const doc = {
    revision: 4, validation: { revision: 3, rows: { A: { errors: [{ path: 'visible.size', message: 'old' }] } } },
    labels: {}, requirements: { C: { visible: ['size'] } },
    variant_groups: [{ listing_id: 'one', axes: ['color'] }],
    rows: ['A', 'B', 'C', 'D'].map((sku, index) => ({
      listing_id: sku === 'D' ? 'two' : 'one', platform_sku: sku, product_type: 'chair',
      visible: { color: sku, size: index ? '' : '18 in', material: 'Wood', finish: index ? false : true },
    })),
  } as unknown as ListingDocument;
  const job = { report: { rows: { A: { review_fields: { 'visible.size': 'estimate' } },
    B: { review_fields: { 'visible.size': 'estimate' }, fields: { 'visible.finish': { kind: 'visual_inference' } } } } } } as unknown as GenerationJob;
  const fields = compareOptional(doc.rows.slice(0, 3), doc, specs, job, ['color']);
  expect(fields.filter(f => f.different).map(f => f.key)).toEqual(['size', 'finish']);
  expect(fields.filter(f => !f.different).map(f => f.key).sort()).toEqual(['material', 'note']);
  const size = fields.find(f => f.key === 'size')!;
  expect(size.cells.get('B')).toEqual({ text: '', warnings: [] });
  expect(size.cells.has('C')).toBe(false);
  expect(size.cells.get('A')?.warnings).toEqual(['AI 估算']);
  expect(fields.find(f => f.key === 'finish')?.cells.get('B')).toEqual({ text: 'false', warnings: ['图片推断'] });
});

it('distinguishes zero measures from empty object and array values', () => {
  expect(attributeText({ measure: 0, unit: 'in' }, {})).toBe('0 in');
  expect(attributeText([{ unit: 'in' }, null, {}, '  '], {})).toBe('');
});

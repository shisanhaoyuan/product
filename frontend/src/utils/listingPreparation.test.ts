import { describe, expect, it } from 'vitest';
import type { GenerationJob, ListingDocument } from '../api/publishing';
import { canEditDraft, validatedSubmissionSkus, listingRowFlags, missingRequired, pendingFilledReview, shouldPrepareOnEntry } from './listingPreparation';

function document(): ListingDocument {
  return {
    rows: [{ listing_id: 'a', platform_sku: 'sku', orderable: { price: 0 }, product_type: 'Chair',
      identification: { mode: 'identifier', value: '123' }, target_stock: 0,
      visible: { mainImageUrl: '/photo', productName: 'Chair', shortDescription: 'Wood', keyFeatures: ['Light'] } }],
    revision: 4, validation: { rows: {} },
    results: {},
    basis: {
      items: [
        {
          listing_id: 'a',
          source: 'Amazon',
          variants: [{ platform_sku: 'sku', capture_required: true }],
        },
      ],
    },
  } as unknown as ListingDocument;
}
const completed = { state: 'complete' } as GenerationJob;

it('allows working on pending drafts without adding them to a new submission', () => {
  const doc = document();
  doc.rows.push({...doc.rows[0]!, platform_sku: 'second'});
  doc.validation = {current: true, revision: 4, rows: {
    sku: {valid: true, errors: []}, second: {valid: true, errors: []},
  }};
  for (const status of ['queued', 'sending', 'processing', 'ingested', 'unknown', 'stock_pending']) {
    doc.results.sku = {status} as ListingDocument['results'][string];
    expect(canEditDraft(status)).toBe(true);
    expect(validatedSubmissionSkus(doc)).toEqual(['second']);
  }
  expect(canEditDraft('published')).toBe(false);
  doc.results.sku!.status = 'failed';
  expect(validatedSubmissionSkus(doc)).toEqual(['sku', 'second']);
  doc.validation.rows!.sku!.diagnostic_only = true;
  expect(validatedSubmissionSkus(doc)).toEqual(['second']);
});

it('locates required and conditional gaps without warning on blank optional fields, false or zero', () => {
  const doc = document(), row = doc.rows[0]!;
  doc.labels = {};
  doc.marketplace = 'CA';
  doc.requirements = { sku: { visible: ['material', 'enabled'] } };
  row.visible = { ...row.visible, brand: 'Brand', material: ' ', enabled: false, weight: { unit: 'lb' },
    productName: '<p>&nbsp;</p>', optional: {}, color: 'Red' };
  row.orderable.price = 2;
  row.variant_values = { color: '' };
  const spec = { digest: 'v', labels: {}, sections: {
    visible: { required: ['weight', 'variantGroupId'], properties: {
      weight: { required: ['unit', 'measure'] }, optional: { required: ['measure'] },
    } }, orderable: { required: ['sku', 'productIdentifiers', 'inventory'] },
  } };
  const gaps = () => missingRequired(doc, row, spec, null, ['color']).map(entry => entry.path);
  expect(gaps()).toEqual(['visible.weight', 'visible.material', 'visible.productName', 'visible.color']);
  Object.assign(row.visible, { weight: { measure: 2, unit: 'lb' }, material: 'Steel', productName: 'Chair' });
  row.variant_values.color = 'Blue';
  expect(gaps()).toEqual([]);
  doc.validation = { revision: 4, current: false, rows: { sku: { valid: true, errors: [] } } };
  expect(listingRowFlags(doc, null, row, null, true)).toMatchObject({ issues: true, pending_validation: false });
});

describe('automatic preparation on editor entry', () => {
  it('does not repeat collection after an earlier generation attempt', () => {
    const doc = document();
    expect(shouldPrepareOnEntry(doc, completed)).toBe(false);
    doc.rows[0]!.orderable.price = 102.05;
    expect(shouldPrepareOnEntry(doc, completed)).toBe(false);
    doc.basis.items[0]!.variants[0]!.capture_required = false;
    expect(shouldPrepareOnEntry(doc, completed)).toBe(false);
  });
  it('does not duplicate active jobs or touch submitted rows', () => {
    const doc = document();
    for (const state of ['awaiting_sources', 'queued', 'running'] as const)
      expect(shouldPrepareOnEntry(doc, { state } as GenerationJob)).toBe(false);
    for (const status of ['processing', 'published', 'unknown', 'stock_pending']) {
      doc.results.sku = { status } as ListingDocument['results'][string];
      expect(shouldPrepareOnEntry(doc, completed)).toBe(false);
    }
  });
  it('preserves completed work and reused templates on entry', () => {
    const doc = document();
    doc.rows[0]!.orderable.price = 102.05;
    doc.source_price_reviews = { sku: { price: 102.05, actor_id: null, at: '' } };
    expect(shouldPrepareOnEntry(doc, completed)).toBe(false);
    doc.rows[0]!.orderable.price = 0;
    expect(shouldPrepareOnEntry(doc, completed)).toBe(false);
    doc.rows[0]!.orderable.price = 102.05;
    doc.basis.items[0]!.reuse_template = {} as NonNullable<
      (typeof doc.basis.items)[0]['reuse_template']
    >;
    expect(shouldPrepareOnEntry(doc, null)).toBe(false);
    delete doc.source_price_reviews;
    expect(shouldPrepareOnEntry(doc, null)).toBe(false);
  });
  it('does not retrigger finished supplier content, and starts fresh documents', () => {
    const doc = document();
    doc.basis.items[0]!.source = 'GigaB2B';
    expect(shouldPrepareOnEntry(doc, completed)).toBe(false);
    expect(shouldPrepareOnEntry(doc, null)).toBe(true);
    expect(shouldPrepareOnEntry(null, null)).toBe(false);
  });
});

it('filters only editable complete rows still awaiting formal validation', () => {
  const doc = document();
  doc.revision = 4;
  const check = { valid: true, errors: [] };
  doc.validation = {revision:4, current:false, advisory:true, rows:{sku:check}};
  expect(pendingFilledReview(doc, null, 'sku')).toBe(true);
  doc.validation.current = true;
  expect(pendingFilledReview(doc, null, 'sku')).toBe(false);
  doc.validation.rows!.sku = {valid:false, diagnostic_only:true, errors:[]};
  expect(pendingFilledReview(doc, null, 'sku')).toBe(true);
  doc.validation.rows!.sku!.errors.push({path:'visible.size', message:'缺少尺寸'});
  expect(pendingFilledReview(doc, null, 'sku')).toBe(false);
  doc.validation.rows = {};
  const job: GenerationJob = { id:'job', batch_id:'batch', state:'complete', message:'', revision:4,
    report:{rows:{sku:{state:'complete', preparation_state:'needs_validation', issues:[], fields:{}}}} };
  expect(pendingFilledReview(doc, job, 'sku')).toBe(true);
  doc.revision++;
  expect(pendingFilledReview(doc, job, 'sku')).toBe(false);
  expect(pendingFilledReview(doc, null, 'sku')).toBe(false);
  doc.results.sku = {status:'processing'} as ListingDocument['results'][string];
  doc.validation = {revision:5, current:false, rows:{sku:check}};
  expect(pendingFilledReview(doc, null, 'sku')).toBe(false);
});

it('handles compact reports missing issues while a completed batch is reopened', () => {
  const doc = document();
  doc.revision = 8;
  doc.validation = { rows: {} };
  const job = { revision: 8, report: { rows: {
    sku: { state: 'complete', preparation_state: 'validating' },
  } } } as unknown as GenerationJob;
  expect(() => pendingFilledReview(doc, job, 'sku')).not.toThrow();
  expect(pendingFilledReview(doc, job, 'sku')).toBe(true);
  job.report.rows.sku!.issues = [{path:'visible.color', message:'缺少颜色'}];
  expect(pendingFilledReview(doc, job, 'sku')).toBe(false);
});

describe('batch anomaly filters', () => {
  it('distinguishes zero stock, zero price, empty HTML, and a missing exemption', () => {
    const doc = document(), row = doc.rows[0]!;
    row.identification.mode = 'exemption';
    row.visible.shortDescription = '<p><br/></p>';
    expect(listingRowFlags(doc, null, row)).toMatchObject({
      missingStock: false, missingPrice: true, missingCopy: true, missingCode: true, issues: true,
    });
    row.target_stock = null;
    expect(listingRowFlags(doc, null, row, '0').missingStock).toBe(false);
    expect(listingRowFlags(doc, null, row).missingStock).toBe(true);
  });
  it('preserves a failed receipt alongside a corrected draft, but never counts old validation', () => {
    const doc = document(), row = doc.rows[0]!;
    row.orderable.price = 28;
    doc.results.sku = {status: 'unpublished', message: '', errors: []};
    doc.validation = { revision: 4, current: true, rows: {
      sku: { valid: false, diagnostic_only: true, errors: [] },
    }};
    expect(listingRowFlags(doc, null, row)).toMatchObject({
      platformFailed: true, failed: true, pending_validation: true, issues: false, passed: false,
    });
    doc.revision++;
    expect(listingRowFlags(doc, null, row)).toMatchObject({ pending_validation: false, unchecked: true });
    doc.results.sku.status = 'unknown';
    expect(listingRowFlags(doc, null, row)).toMatchObject({ failed: true, unchecked: false });
  });
  it('includes interrupted work and compact AI warnings only for the matching revision', () => {
    const doc = document(), row = doc.rows[0]!;
    const job = { state: 'interrupted', revision: 4, report: { rows: {
      sku: { state: 'running', review_fields: { 'visible.finish': 'estimate' } },
    } } } as unknown as GenerationJob;
    expect(listingRowFlags(doc, job, row)).toMatchObject({ failed: true, generationFailed: true, review: true });
    job.report.rows.sku!.state = 'review';
    expect(listingRowFlags(doc, job, row)).toMatchObject({ issues: true, failed: true });
    doc.revision++;
    expect(listingRowFlags(doc, job, row)).toMatchObject({ failed: false, review: false });
  });
});

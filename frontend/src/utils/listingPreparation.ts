import type { GenerationJob, JsonSchema, ListingDocument, ListingRow, ListingSpec } from '../api/publishing';
import { attributeLabel } from './listingAttributeLabel';
import { groupFields, hiddenOrderable } from './listingOptionalComparison';

import { plain } from './display';

export function requiredValueMissing(value: unknown, schema?: JsonSchema): boolean {
  if (value == null) return true;
  if (typeof value === 'string') return !(value.includes('<') || value.includes('&') ? plain(value) : value.trim());
  if (Array.isArray(value)) return !value.length || value.some(item => requiredValueMissing(item, schema?.items));
  if (typeof value !== 'object') return false;
  const fields = value as Record<string, unknown>;
  return Object.values(fields).every(item => requiredValueMissing(item)) ||
    !!schema?.required?.some(key => requiredValueMissing(fields[key], schema.properties?.[key]));
}

// Only editor-owned fields: generated group IDs, inventory payloads and identifiers have separate controls.
export function missingRequired(doc: ListingDocument, row: ListingRow, spec: ListingSpec | undefined,
  stock?: string | null, axes: string[] = []) {
  const result = new Map<string, string>();
  if (!row.product_type) result.set('product_type', '商品类型');
  if (!(Number(row.orderable.price) > 0)) result.set('orderable.price', '售价');
  if (requiredValueMissing(row.target_stock ?? stock)) result.set('target_stock', '目标库存');
  if (doc.marketplace !== 'CA' && !row.fulfillment_center_id) result.set('fulfillment_center_id', '发货仓');
  if (requiredValueMissing(row.identification.mode === 'exemption' ? row.identification.submission_id : row.identification.value))
    result.set('identification.value', '商品编码');
  const requirements = doc.requirements?.[row.platform_sku];
  for (const section of ['visible', 'orderable'] as const) {
    const definition = spec?.sections[section];
    const keys = new Set([...(definition?.required || []), ...(requirements?.[section] || []),
      ...(section === 'visible' ? ['productName', 'brand', 'mainImageUrl', ...axes] : [])]);
    for (const key of keys) {
      if (section === 'visible' ? groupFields.includes(key) : hiddenOrderable.includes(key) || key === 'price') continue;
      const schema = definition?.properties?.[key];
      const value = section === 'visible' && axes.includes(key) && Object.hasOwn(row.variant_values || {}, key)
        ? row.variant_values![key] : row[section][key];
      if (requiredValueMissing(value, schema))
        result.set(section + '.' + key, attributeLabel(key, doc.labels, schema?.title));
    }
  }
  return [...result].map(([path, label]) => ({ path, label }));
}

// Working on a draft never resends an existing Walmart feed.
export function canSubmitStatus(status = 'unsubmitted') {
  return ['unsubmitted', 'failed', 'rejected', 'unpublished'].includes(status);
}

export function canEditDraft(status?: string) {
  return canSubmitStatus(status) ||
    ['queued', 'sending', 'processing', 'unknown', 'ingested', 'stock_pending'].includes(status || '');
}

export function validatedSubmissionSkus(doc: ListingDocument) {
  if (!doc.validation.current || doc.validation.revision !== doc.revision || doc.validation.refresh_error) return [];
  return doc.rows.filter(({ platform_sku: sku }) => {
    const check = doc.validation.rows?.[sku];
    return canSubmitStatus(doc.results[sku]?.status) && check?.valid && !check.diagnostic_only && !check.errors.length;
  }).map(row => row.platform_sku);
}

// Called once on entry/prepare, never from the status polling loop.
export function shouldPrepareOnEntry(doc: ListingDocument | null, job: GenerationJob | null) {
  if (!doc || (job && ['awaiting_sources', 'queued', 'running'].includes(job.state))) return false;
  const editable = doc.rows.filter((row) =>
    ['unsubmitted', 'failed', 'rejected', 'unpublished'].includes(
      doc.results[row.platform_sku]?.status || 'unsubmitted',
    ),
  );
  if (!editable.length) return false;
  // A completed/failed/interrupted attempt is resumed only by an explicit user action.
  return !job && !doc.basis.items.some((item) => item.reuse_template);
}

/** 优先采用本版草稿的逐行检查，仅将已有完整性证据且尚待正式校验的 SKU 放入筛选。 */
export function pendingFilledReview(doc: ListingDocument, job: GenerationJob | null, sku: string) {
  const status = doc.results[sku]?.status || 'unsubmitted';
  if (!['unsubmitted', 'failed', 'rejected', 'unpublished'].includes(status)) return false;
  const report = doc.validation;
  if (report.refresh_error) return false;
  const row = report.revision === doc.revision ? report.rows?.[sku] : undefined;
  if (row) {
    if (row.errors.length) return false;
    if (row.diagnostic_only) return true;
    return row.valid && !report.current;
  }
  const generated = job?.report.rows[sku];
  return job?.revision === doc.revision && job.report.source_mode !== 'collect' && generated?.state === 'complete' &&
    !(generated.issues?.length) && ['ready', 'needs_validation', 'validating', 'awaiting_validation'].includes(generated.preparation_state || '');
}

export const listingFilters = {
  pending_validation: '填写完整待校验', issues: '资料待补齐', failed: '处理异常',
  missingImage: '缺主图', missingPrice: '缺价格', missingStock: '缺库存', missingCode: '缺商品编码',
  missingCopy: '缺标题 / 描述 / 卖点', review: 'AI 待核对', generationFailed: '生成或采集异常',
  platformFailed: '平台处理异常', unchecked: '未校验 / 待复查', passed: '校验通过', processing: '处理中 / 待发布', published: '已发布',
};
export type ListingFilter = keyof typeof listingFilters;

// A retry can have a previous platform failure and a newly corrected draft at the same time.
export function listingRowFlags(doc: ListingDocument, job: GenerationJob | null, row: ListingRow, stock?: string | null, requiredMissing = false) {
  const sku = row.platform_sku;
  const result = doc.results[sku];
  const status = result?.status || 'unsubmitted';
  const editable = canEditDraft(status);
  const check = doc.validation.revision === doc.revision ? doc.validation.rows?.[sku] : undefined;
  const live = job && ['running', 'queued', 'awaiting_sources'].includes(job.state);
  const generated = live || job?.revision === doc.revision ? job?.report.rows[sku] : undefined;
  const passed = editable && !!(doc.validation.current && !doc.validation.refresh_error &&
    check?.valid && !check.diagnostic_only && !check.errors.length);
  const generationProblem = !!generated?.issues?.length ||
    ['needs_review', 'needs_prerequisite'].includes(generated?.preparation_state || '') || generated?.state === 'review';
  const missing = (value: unknown) => value == null || String(value).trim() === '';
  const missingImage = missing(row.visible.mainImageUrl);
  const missingPrice = !(Number(row.orderable.price) > 0);
  const missingStock = missing(row.target_stock ?? stock);
  const missingCode = missing(row.identification.mode === 'exemption' ? row.identification.submission_id : row.identification.value);
  const hasText = (v: unknown) => typeof v === 'string' && !!(v.includes('<') || v.includes('&') ? plain(v) : v.trim());
  const missingCopy = !hasText(row.visible.productName) || !hasText(row.visible.shortDescription || row.visible.longDescription) ||
    !Array.isArray(row.visible.keyFeatures) || !row.visible.keyFeatures.some(hasText);
  const noBasics = !row.product_type || missingImage || missingPrice || missingStock || missingCode || missingCopy;
  const pending = !requiredMissing && !passed && (!!check || !generationProblem) && pendingFilledReview(doc, job, sku);
  const issues = editable && !passed && !pending && (requiredMissing || generationProblem || !!check?.errors.length ||
    (!check && noBasics) || (!!check && !check.valid && !check.diagnostic_only && !doc.validation.refresh_error));
  const platformFailed = ['failed', 'rejected', 'unknown', 'unpublished', 'stock_pending', 'error'].includes(status) ||
    !!result?.errors?.length || ['unknown', 'unconfirmed', 'failed'].includes(result?.lag_time?.state || '') ||
    (status === 'published' && result?.stock_verified === false);
  const generationFailed = (!passed && !pending && generated?.state !== 'skipped' && generationProblem) ||
    ['failed', 'error', 'interrupted'].includes(generated?.state || '') ||
    (['failed', 'interrupted'].includes(job?.state || '') && ['running', 'queued', 'pending'].includes(generated?.state || '')) ||
    [generated?.collection, generated?.source_collection, generated?.image_collection].some(item =>
      ['failed', 'error', 'missing', 'partial'].includes(item?.state || ''));
  const failed = platformFailed || generationFailed;
  const review = !!(generated?.brand_warning || generated?.title_warning || generated?.copy_warning ||
    generated?.estimated || Object.keys(generated?.review_fields || {}).length ||
    Object.values(generated?.fields || {}).some(field => ['estimate', 'visual_inference'].includes(field.kind)));
  const processing = ['processing', 'queued', 'sending', 'ingested'].includes(status) ||
    (!!live && ['running', 'queued', 'pending'].includes(generated?.state || ''));
  return { pending_validation: pending, issues, failed, review, platformFailed, generationFailed,
    missingImage, missingPrice, missingStock, missingCode, missingCopy,
    unchecked: canSubmitStatus(status) && !passed && !pending && !issues && !processing, passed, processing, published: status === 'published' };
}

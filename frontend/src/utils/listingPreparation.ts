import type { GenerationJob, ListingDocument } from '../api/publishing';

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
  const row = report.rows?.[sku];
  if (row) {
    if (row.errors.length || report.revision !== doc.revision) return false;
    if (row.diagnostic_only) return true;
    return row.valid && !report.current;
  }
  const generated = job?.report.rows[sku];
  return job?.revision === doc.revision && generated?.state === 'complete' &&
    !(generated.issues?.length) && ['ready', 'needs_validation', 'validating', 'awaiting_validation'].includes(generated.preparation_state || '');
}

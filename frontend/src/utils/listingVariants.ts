import type { ListingVariantGroup, ListingRow } from '../api/publishing';

export function axisTargets(group: ListingVariantGroup, editable: string[]) {
  const permitted = group.axis_editable_skus ?? (group.locked ? [] : group.skus);
  const eligible = new Set(editable);
  return permitted.filter(sku => eligible.has(sku));
}

// A read-only primary may still carry the old axes after a sibling was corrected.
export function displayedAxes(group: ListingVariantGroup, rows: ListingRow[], _activeSku: string) {
  const targets = new Set(group.axis_editable_skus ?? group.skus);
  const reviewed = rows.find(row => targets.has(row.platform_sku) &&
    row.variant_manual && row.variant_reviewed_fields?.includes('variantAttributeNames'));
  // A selection belongs to the family. Only an explicit edit (including clearing it) overrides the server.
  const value = reviewed?.visible.variantAttributeNames;
  const fallback = !group.locked && !group.axes.length && rows.find(row =>
    targets.has(row.platform_sku) && Array.isArray(row.visible.variantAttributeNames) &&
    row.visible.variantAttributeNames.length);
  const saved = fallback && fallback.visible.variantAttributeNames;
  return (Array.isArray(value) ? value : Array.isArray(saved) ? saved : group.axes).filter(
    (key): key is string => typeof key === 'string' && group.allowed_axes.includes(key),
  );
}

export function completeGroupCandidates(
  valid: string[],
  editable: string[],
  groups: Pick<ListingVariantGroup, 'skus' | 'submission_mode' | 'retry_skus'>[],
) {
  return valid.filter((sku) => {
    const group = groups.find((g) => g.skus.includes(sku));
    if (!group || group.submission_mode === 'individual' || group.retry_skus?.includes(sku)) return true;
    if (group.submission_mode === 'pending') return false;
    return group.skus.filter((s) => editable.includes(s)).every((s) => valid.includes(s));
  });
}

export function toggleVariantSelection(
  selected: string[],
  sku: string,
  checked: boolean,
  valid: string[],
  groups: Pick<ListingVariantGroup, 'skus' | 'submission_mode' | 'retry_skus'>[],
) {
  const group = groups.find((g) => g.skus.includes(sku));
  if (!valid.includes(sku)) return selected;
  const retry = group?.retry_skus?.includes(sku);
  if (group?.submission_mode === 'pending' && !retry) return selected;
  const hasNewSelection = group && selected.some(s => group.skus.includes(s) && !group.retry_skus?.includes(s));
  const together = group && (group.submission_mode || 'together') === 'together';
  const selectGroup = together && (!retry || (!checked && hasNewSelection));
  const members = selectGroup ? group.skus.filter(s => valid.includes(s)) : [sku];
  return checked
    ? [...new Set([...selected, ...members])]
    : selected.filter((s) => !members.includes(s));
}

export const reviewedVariantAttributes = [
  'color',
  'finish',
  'size',
  'sizeDescriptor',
  'pattern',
  'shape',
  'material',
  'frameColor',
  'bedSize',
];

export function variantEditorColumns(axes: string[]) {
  return [...new Set(axes)];
}

const attributeOrder = new Intl.Collator('en', { sensitivity: 'base' });

// 分段比较规格里的数字，避免把 2.25 in 排在 2.5 in 后面。
function compareAttribute(a: string, b: string) {
  const number = /(\d+(?:\.\d+)?)/;
  const left = a.split(number), right = b.split(number);
  for (let i = 0; i < Math.min(left.length, right.length); i++) {
    const diff = i % 2 ? Number(left[i]) - Number(right[i]) : attributeOrder.compare(left[i], right[i]);
    if (diff) return diff;
  }
  return left.length - right.length;
}

// 只重排展示行。空属性和无效售价在两个方向都排最后，同值沿用原顺序。
export function sortVariantRows<T>(
  rows: T[],
  direction: 'ascending' | 'descending',
  value: (row: T) => string | number,
) {
  const sign = direction === 'ascending' ? 1 : -1;
  return rows.map(row => {
    const raw = value(row);
    const key = typeof raw === 'string' ? raw.trim() : Number.isFinite(raw) && raw > 0 ? raw : null;
    return { row, key };
  }).sort(({ key: a }, { key: b }) => {
    if (!a || !b) return Number(!a) - Number(!b);
    return sign * (typeof a === 'number' && typeof b === 'number'
      ? a - b : compareAttribute(String(a), String(b)));
  }).map(({ row }) => row);
}

export function reviewVariantValue(
  rows: ListingRow[],
  skus: string[],
  editable: string[],
  sku: string,
  key: string,
  value: unknown,
) {
  if (!skus.includes(sku) || !editable.includes(sku)) return false;
  const row = rows.find((r) => r.platform_sku === sku);
  if (!row) return false;
  for (const member of rows.filter(
    (r) => skus.includes(r.platform_sku) && editable.includes(r.platform_sku),
  ))
    member.variant_manual = true;
  row.variant_reviewed_fields = [...new Set([...(row.variant_reviewed_fields || []), key])];
  if (key === 'color') {
    row.variant_values ||= {};
    // A reviewed blank must not silently fall back to the base product color.
    row.variant_values[key] = value ?? '';
  } else if (value === undefined || value === '') delete row.visible[key];
  else row.visible[key] = value;
  return true;
}

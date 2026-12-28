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

export function toggleVariantSelection(selected: string[], sku: string, checked: boolean, valid: string[]) {
  if (!valid.includes(sku)) return selected;
  return checked ? [...new Set([...selected, sku])] : selected.filter(s => s !== sku);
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

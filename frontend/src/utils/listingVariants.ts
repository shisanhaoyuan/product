import type { ListingVariantGroup, ListingRow } from '../api/publishing';

export function completeGroupCandidates(
  valid: string[],
  editable: string[],
  groups: Pick<ListingVariantGroup, 'skus' | 'submission_mode'>[],
) {
  return valid.filter((sku) => {
    const group = groups.find((g) => g.skus.includes(sku));
    if (!group || group.submission_mode === 'individual') return true;
    if (group.submission_mode === 'pending') return false;
    return group.skus.filter((s) => editable.includes(s)).every((s) => valid.includes(s));
  });
}

export function toggleVariantSelection(
  selected: string[],
  sku: string,
  checked: boolean,
  valid: string[],
  groups: Pick<ListingVariantGroup, 'skus' | 'submission_mode'>[],
) {
  const group = groups.find((g) => g.skus.includes(sku));
  if (group?.submission_mode === 'pending') return selected;
  const siblings = group && group.submission_mode !== 'individual' ? group.skus : [sku];
  const members = siblings.filter((s) => valid.includes(s));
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
  if (value === undefined || value === '') delete row.visible[key];
  else row.visible[key] = value;
  return true;
}

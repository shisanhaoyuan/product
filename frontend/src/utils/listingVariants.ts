import { requiredValueMissing } from './listingPreparation';
import type { JsonSchema, ListingVariantGroup, ListingRow } from '../api/publishing';

export function axisTargets(group: ListingVariantGroup, editable: string[]) {
  const permitted = group.axis_editable_skus ?? (group.locked ? [] : group.skus);
  const eligible = new Set(editable);
  return permitted.filter(sku => eligible.has(sku));
}

// Release the column selection only. Reviewed cells and the chosen primary stay with their SKU.
export function restoreVariantAxes(group: ListingVariantGroup, rows: ListingRow[], editable: string[]) {
  if (!group.can_auto_match || group.locked) return false;
  const targets = new Set(axisTargets(group, editable));
  if (!group.skus.every(sku => targets.has(sku))) return false;
  let changed = false;
  for (const row of rows) {
    if (!targets.has(row.platform_sku) || !row.variant_reviewed_fields?.includes('variantAttributeNames')) continue;
    row.variant_reviewed_fields = row.variant_reviewed_fields.filter(key => key !== 'variantAttributeNames');
    if (!row.variant_reviewed_fields.length) {
      delete row.variant_reviewed_fields;
      delete row.variant_manual;
    }
    changed = true;
  }
  return changed;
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

// Match the family comparison in listing_variants.value_key, not the translated display text.
function axisIdentity(value: unknown): string {
  if (Array.isArray(value)) return JSON.stringify(value.map(axisIdentity).sort());
  if (value && typeof value === 'object') {
    const fields = value as Record<string, unknown>;
    return JSON.stringify(Object.keys(fields).sort().map(k => [k, axisIdentity(fields[k])]));
  }
  return String(value).trim().replace(/\s+/g, ' ').toLowerCase().replaceAll('ß', 'ss').replaceAll('ς', 'σ');
}

function axisProblem(value: unknown, schema?: JsonSchema): string {
  if (requiredValueMissing(value, schema)) return '规格未填完整';
  const type = Array.isArray(value) ? 'array' : typeof value;
  if (schema?.type && (schema.type === 'integer' ? 'number' : schema.type) !== type) return '规格格式不符';
  if (schema?.enum && !schema.enum.some(option => option === value)) return '不在类目可选值内';
  if (Array.isArray(value)) {
    if (value.length < (schema?.minItems ?? 0) || value.length > (schema?.maxItems ?? Infinity)) return '选项数量不符';
    for (const item of value) {
      const error = axisProblem(item, schema?.items);
      if (error) return error;
    }
  } else if (typeof value === 'string') {
    const key = value.toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
    if (/^(?:na|unknown|none|null|undefined|未采集|未知|待核验|请选择|请输入|select|pleaseselect|notapplicable|notavailable)?$/.test(key))
      return '请填写有效规格';
    const length = Array.from(value).length;
    if (length < (schema?.minLength ?? 0) || length > (schema?.maxLength ?? Infinity)) return '规格长度不符';
  } else if (typeof value === 'number') {
    if (schema?.type === 'integer' && !Number.isInteger(value)) return '请填写整数';
    if (!Number.isFinite(value) || value < (schema?.minimum ?? -Infinity) || value > (schema?.maximum ?? Infinity))
      return '数值超出范围';
  }
  return '';
}

// Use every member, including filtered siblings and historical values. Never edit the draft.
export function variantFeedback(
  members: ListingVariantGroup['members'],
  axes: string[],
  schema: (sku: string, key: string) => JsonSchema | undefined,
  reported: (sku: string, key: string) => string,
) {
  const errors = new Map<string, Map<string, string>>();
  const duplicates = new Set<string>();
  const groups = new Map<string, string[]>();
  if (!axes.length) return { errors, duplicates };
  for (const member of members) {
    const sku = member.platform_sku;
    const fields = new Map<string, string>();
    const values: string[] = [];
    for (const key of axes) {
      const value = member.values[key];
      const message = axisProblem(value, schema(sku, key)) || reported(sku, key);
      if (message) fields.set(key, message);
      values.push(axisIdentity(value));
    }
    if (fields.size) {
      if (member.in_batch) errors.set(sku, fields);
      continue;
    }
    const signature = JSON.stringify(values);
    const siblings = groups.get(signature) ?? [];
    siblings.push(sku);
    groups.set(signature, siblings);
  }
  for (const skus of groups.values()) {
    if (skus.length < 2) continue;
    for (const sku of skus) {
      duplicates.add(sku);
      const other = skus[0] === sku ? skus[1] : skus[0];
      const message = '与 ' + other + (skus.length > 2 ? ' 等' : '') + ' 组合重复';
      errors.set(sku, new Map(axes.map(key => [key, message])));
    }
  }
  return { errors, duplicates };
}

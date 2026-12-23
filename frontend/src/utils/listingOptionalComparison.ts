import type { GenerationJob, JsonSchema, ListingDocument, ListingRow, ListingSpec } from '../api/publishing';
import { listingIssuePath } from './reviewIssues';
import { attributeLabel } from './listingAttributeLabel';

export const basic = ['brand', 'condition', 'condition_notes'];
export const copyKeys = ['productName', 'shortDescription', 'longDescription', 'keyFeatures', 'mainImageUrl', 'productSecondaryImageURL'];
export const groupFields = ['variantGroupId', 'variantAttributeNames', 'isPrimaryVariant'];
export const hiddenOrderable = ['sku', 'productIdentifiers', 'inventory', 'SkuUpdate', 'ProductIdUpdate'];

export type OptionalAttribute = {
  section: 'visible' | 'orderable';
  key: string;
  schema: JsonSchema;
  recommended: boolean;
};
export type ComparisonField = OptionalAttribute & {
  path: string;
  label: string;
  cells: Map<string, { text: string; warnings: string[] }>;
  different: boolean;
  flagged: boolean;
  missing: number;
};

// Shared by the form and the comparison table, including SKU-specific conditional requirements.
export function optionalFields(spec: ListingSpec | undefined, required: string[], orderable: string[]) {
  const fields: OptionalAttribute[] = [];
  for (const section of ['visible', 'orderable'] as const) {
    const excluded = new Set(section === 'visible'
      ? [...basic, ...copyKeys, ...groupFields, ...required]
      : [...hiddenOrderable, 'price', 'msrp', ...orderable]);
    for (const [key, schema] of Object.entries(spec?.sections[section]?.properties || {})) {
      if (!excluded.has(key))
        fields.push({ section, key, schema, recommended: /@group=Recommended/i.test(schema.comments || '') });
    }
  }
  return fields;
}

export function attributeText(value: unknown, labels: Record<string, string>): string {
  if (value == null) return '';
  if (Array.isArray(value)) return value.map(v => attributeText(v, labels)).filter(Boolean).join(' / ');
  if (typeof value !== 'object') return String(value).trim();
  const fields = value as Record<string, unknown>;
  if ('unit' in fields && Object.keys(fields).every(key => key === 'unit' || key === 'measure'))
    return String(fields.measure ?? '').trim() ? [fields.measure, fields.unit].join(' ').trim() : '';
  return Object.keys(fields).sort().flatMap(key => {
    const text = attributeText(fields[key], labels);
    return text ? [attributeLabel(key, labels) + ': ' + text] : [];
  }).join('；');
}

function optionalForRow(doc: ListingDocument, specs: Record<string, ListingSpec>) {
  const cache = new Map<string, OptionalAttribute[]>();
  return (row: ListingRow) => {
    const spec = specs[row.product_type];
    if (!spec) return [];
    const requirements = doc.requirements?.[row.platform_sku];
    const signature = JSON.stringify([row.product_type, requirements?.visible, requirements?.orderable]);
    if (!cache.has(signature)) cache.set(signature, optionalFields(spec,
      [...(spec.sections.visible?.required || []), ...(requirements?.visible || [])],
      [...(spec.sections.orderable?.required || []), ...(requirements?.orderable || [])]));
    return cache.get(signature)!;
  };
}

// Index only populated paths. Entirely empty columns and unrelated families
// must never contribute to the batch's missing-attribute filter.
export function optionalGaps(doc: ListingDocument, specs: Record<string, ListingSpec>) {
  const fieldsFor = optionalForRow(doc, specs);
  const groups = new Map(doc.variant_groups?.map(group => [group.listing_id, group]));
  const filled = new Map<string, Set<string>>();
  const gaps = new Set<string>();
  for (const row of doc.rows) {
    if (!filled.has(row.listing_id)) filled.set(row.listing_id, new Set());
    const siblings = filled.get(row.listing_id)!;
    for (const { section, key } of fieldsFor(row)) {
      if (attributeText(row[section][key], doc.labels)) siblings.add(section + '.' + key);
    }
  }
  for (const row of doc.rows) {
    const group = groups.get(row.listing_id);
    const axes = group && (Array.isArray(row.visible.variantAttributeNames) ? row.visible.variantAttributeNames : group.axes);
    const siblings = filled.get(row.listing_id)!;
    if (fieldsFor(row).some(({ section, key }) =>
      !(section === 'visible' && axes?.includes(key)) && siblings.has(section + '.' + key) &&
      !attributeText(row[section][key], doc.labels))) gaps.add(row.platform_sku);
  }
  return gaps;
}

export function compareOptional(rows: ListingRow[], doc: ListingDocument, specs: Record<string, ListingSpec>,
  generation: GenerationJob | null, axes: string[]) {
  const columns = new Map<string, ComparisonField>();
  const fieldsFor = optionalForRow(doc, specs);
  for (const row of rows) {
    const sku = row.platform_sku;
    const result = generation?.report.rows[sku];
    const warnings = new Map<string, Set<string>>();
    function warn(path: string, message: string) {
      const key = listingIssuePath(path, doc.marketplace).split('.').slice(0, 2).join('.').toLowerCase();
      if (!warnings.has(key)) warnings.set(key, new Set());
      warnings.get(key)!.add(message);
    }
    const check = doc.validation.revision === doc.revision ? doc.validation.rows?.[sku] : undefined;
    for (const issue of [...(check?.errors || []), ...(result?.issues || [])])
      if (issue.path) warn(issue.path, issue.message);
    const kinds: Record<string, string> = { ...result?.review_fields };
    for (const [path, field] of Object.entries(result?.fields || {})) kinds[path] = field.kind;
    for (const [path, kind] of Object.entries(kinds)) {
      if (kind === 'estimate') warn(path, 'AI 估算');
      if (kind === 'visual_inference') warn(path, '图片推断');
    }
    for (const item of fieldsFor(row)) {
      const { section, key, schema } = item;
      if (section === 'visible' && axes.includes(key)) continue;
      const path = section + '.' + key;
      if (!columns.has(path)) columns.set(path, { ...item, path, label: attributeLabel(key, doc.labels, schema.title),
        cells: new Map(), different: false, flagged: false, missing: 0 });
      const field = columns.get(path)!;
      const text = attributeText(row[section][key], doc.labels);
      const flags = [...(warnings.get(path.toLowerCase()) || [])];
      field.cells.set(sku, { text, warnings: flags });
      field.flagged ||= !!flags.length;
      if (!text) field.missing++;
    }
  }
  const priority = (f: ComparisonField) => +f.flagged * 4 + +(f.missing > 0) * 2 + +f.recommended;
  for (const field of columns.values())
    field.different = new Set([...field.cells.values()].map(cell => cell.text)).size > 1;
  return [...columns.values()].sort((a, b) => priority(b) - priority(a));
}

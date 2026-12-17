import type { ListingDocument, ListingSpec, ProductType, ShipNode } from '../api/publishing';

const normalized = (value: string) =>
  value.normalize('NFKC').trim().toLowerCase().replace(/&/g, ' and ').replace(/\s+/g, ' ');

// Explicit equivalents; title fallback must resolve to one official option.
const equivalentTypes: string[][] = [
  [
    'Cat Trees',
    'Cat Tree',
    'Cat Trees & Condos',
    'Cat Trees and Condos',
    'Cat Towers',
    'Cat Tree Towers',
    '猫爬架',
    '猫树',
  ],

  [
    'Sofas & Couches',
    'Sofas',
    'Sofa',
    'Couches',
    'Couch',
    'Sectional Sofas',
    'Sectionals',
    '沙发',
    '组合沙发',
  ],
];

// Keep duplicate official matches ambiguous. Build this index only once per batch.
function indexTypes(types: ProductType[]) {
  const index = new Map<string, string[]>();
  for (const { name } of types) {
    const key = normalized(name);
    const names = index.get(key);
    if (names) names.push(name);
    else index.set(key, [name]);
  }
  return index;
}

// A source category is a hint, never an option to append to Walmart's taxonomy.
export function matchProductType(
  category: string,
  types: ProductType[],
  categories: string[] = [],
  title = '',
  index = indexTypes(types),
): string {
  const hints = new Set(
    [category, ...categories]
      .flatMap((value) => {
        const leaf = value.split(/\s*(?:>|\/|→|\||::)\s*/).at(-1) || '';
        return [normalized(value), normalized(leaf)];
      })
      .filter(Boolean),
  );
  const candidates = new Set(hints);
  for (const aliases of equivalentTypes) {
    if (aliases.some((alias) => hints.has(normalized(alias))))
      aliases.forEach((alias) => candidates.add(normalized(alias)));
  }
  const matches = [...candidates].flatMap(key => index.get(key) || []);
  if (matches.length) return matches.length === 1 ? matches[0]! : '';
  // Title fallback uses an explicit product family, never arbitrary substring matches.
  const text = normalized(title);
  const context = [...hints, text].join(' ');
  if (
    /\b(?:replacement|cover|covers|accessory|accessories|spare|outdoor|patio)\b|sofa beds?|sofa tables?/i.test(
      context,
    )
  )
    return '';
  const families = equivalentTypes.filter((aliases) =>
    aliases.some((alias) => {
      const value = normalized(alias);
      return (
        value.includes(' ') &&
        (' ' + text.replace(/[^a-z0-9]+/g, ' ') + ' ').includes(' ' + value + ' ')
      );
    }),
  );
  const inferred = [...new Set(families.flat().map(normalized))].flatMap(key => index.get(key) || []);
  return inferred.length === 1 ? inferred[0]! : '';
}

function canEdit(doc: ListingDocument, sku: string) {
  return ['unsubmitted', 'failed', 'rejected', 'unpublished'].includes(
    doc.results[sku]?.status || 'unsubmitted',
  );
}

export function applyBatchLag(doc: ListingDocument, specs: Record<string, ListingSpec>, days: number) {
  if (!Number.isInteger(days) || days < 0 || days > 99) throw new Error('备货天数须为 0 至 99 的整数');
  let changed = 0, locked = 0, unsupported = 0;
  for (const row of doc.rows) {
    if (!canEdit(doc, row.platform_sku)) { locked++; continue; }
    if (doc.marketplace === 'CA') {
      if (row.ca_lag_days === days) continue;
      row.ca_lag_days = days;
    } else {
      const shape = specs[row.product_type]?.sections.orderable?.properties?.fulfillmentLagTime;
      if (!shape || days < (shape.minimum ?? 0) || days > (shape.maximum ?? 99) ||
          (shape.enum && !shape.enum.includes(days))) { unsupported++; continue; }
      if (row.orderable.fulfillmentLagTime === days) continue;
      row.orderable.fulfillmentLagTime = days;
    }
    changed++;
  }
  return { changed, locked, unsupported };
}

export function applyListingDefaults(
  doc: ListingDocument,
  types: ProductType[],
  nodes: ShipNode[],
): boolean {
  let changed = false;
  const editable = (row: ListingDocument['rows'][number]) => canEdit(doc, row.platform_sku);
  const index = indexTypes(types);
  const valid = new Set(types.map((type) => type.name));
  const items = new Map(doc.basis.items.map(item => [item.listing_id, item]));
  const families = new Map<string, ListingDocument['rows']>();
  for (const row of doc.rows) {
    const family = families.get(row.listing_id);
    if (family) family.push(row);
    else families.set(row.listing_id, [row]);
  }
  for (const [lid, family] of families) {
    const fixed = new Set(
      family
        .filter((row) => !editable(row))
        .map((row) => row.product_type)
        .filter(Boolean),
    );
    if (fixed.size > 1) continue;
    const counts = new Map<string, number>();
    for (const row of family) {
      const type = row.product_type.trim();
      if (type) counts.set(type, (counts.get(type) || 0) + 1);
    }
    if ([...counts.keys()].some((type) => valid.has(type)))
      for (const type of counts.keys()) if (!valid.has(type)) counts.delete(type);
    const maximum = Math.max(0, ...counts.values());
    const preferred = [...family]
      .sort(
        (a, b) =>
          Number(b.visible.isPrimaryVariant === 'Yes') -
          Number(a.visible.isPrimaryVariant === 'Yes'),
      )
      .find((row) => counts.get(row.product_type.trim()) === maximum)
      ?.product_type.trim();
    const item = items.get(lid);
    const variants = new Map(item?.variants?.map(v => [v.platform_sku, v]));
    const choices = fixed.size ? fixed : preferred ? new Set([preferred]) : new Set(
      family
        .map((row) => {
          const variant = variants.get(row.platform_sku);
          return matchProductType(
            item?.category || '',
            types,
            item?.category_hints || [],
            variant?.content?.copy?.title || String(row.visible.productName || ''),
            index,
          );
        })
        .filter(Boolean),
    );
    if (choices.size !== 1) continue;
    const type = [...choices][0]!;
    for (const row of family) {
      if (row.product_type !== type && editable(row)) {
        row.product_type = type;
        changed = true;
      }
    }
  }
  for (const row of doc.rows) {
    const status = doc.results[row.platform_sku]?.status;
    if (status && !['failed', 'rejected', 'unpublished'].includes(status)) continue;
    if (!row.fulfillment_center_id && nodes.length === 1) {
      row.fulfillment_center_id = nodes[0]!.id;
      changed = true;
    }
    if (
      row.identification.mode === 'identifier' &&
      !row.identification.value.trim() &&
      !row.identification.type
    ) {
      row.identification.type = 'EAN';
      changed = true;
    }
  }
  return changed;
}

export function setFamilyProductType(doc: ListingDocument, sku: string, type: string) {
  const current = doc.rows.find((row) => row.platform_sku === sku);
  if (!current) return;
  const family = doc.rows.filter((row) => row.listing_id === current.listing_id);
  const editable = (row: typeof current) => canEdit(doc, row.platform_sku);
  if (!editable(current)) throw new Error('当前商品已提交，不能修改类目');
  if (family.some((row) => !editable(row) && row.product_type !== type))
    throw new Error('同组已有提交商品，类目必须沿用已提交的商品类型');
  for (const row of family) if (editable(row)) row.product_type = type;
}

export function setFamilyTaxCode(doc: ListingDocument, sku: string, code: number | undefined) {
  const current = doc.rows.find((row) => row.platform_sku === sku);
  if (doc.marketplace !== 'CA' || !current || !canEdit(doc, sku)) return;
  for (const row of doc.rows) {
    if (row.listing_id !== current.listing_id || !canEdit(doc, row.platform_sku)) continue;
    if (code === undefined) delete row.orderable.productTaxCode;
    else row.orderable.productTaxCode = code;
  }
}

import type { ProductType } from '../api/publishing';

/** Filter official Walmart product types as the user types, including category/group labels. */
export function filterProductTypes(types: ProductType[], query: string) {
  const needle = query.trim().toLocaleLowerCase();
  if (!needle) return types;
  return types.filter(type =>
    `${type.category} ${type.group} ${type.name} ${type.description}`.toLocaleLowerCase().includes(needle),
  );
}

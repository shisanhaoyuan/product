"""Shared product identity search for lists, exports and selections."""
import re

from .database import stored_jsonb

def parse_identifiers(value):
    if len(value) > 6000:
        raise ValueError('批量搜索内容不能超过 6000 个字符')
    values = list(dict.fromkeys(s.lower() for s in re.split(r'[\s,，;；、]+', value.strip()) if s))
    if len(values) > 100:
        raise ValueError('批量搜索一次最多支持 100 个不同的 SKU 或 ASIN')
    if any(len(s) > 200 for s in values):
        raise ValueError('单个 SKU 或 ASIN 不能超过 200 个字符')
    return values


def normalize_identifiers(value):
    return '\n'.join(parse_identifiers(value))


def allocation_matches(predicate, postgres, page_size=0):
    """Resolve permanent store SKUs without modifying imported product records.

    Match the same ASIN-first identity used by platform_sku.identity, scoped to
    the source market. Child identities resolve to their parent listing.
    """
    if postgres:
        kind = "(ps.identity_key::jsonb->>0)"
        value = "(ps.identity_key::jsonb->>1)"
    else:
        kind = "json_extract(ps.identity_key,'$[0]')"
        value = "json_extract(ps.identity_key,'$[1]')"

    # 先按搜索词选出预留号，再一次性关联主商品和子 SKU。外层列表只对命中 ID 作集合匹配。
    parents = '' if page_size else """
            SELECT l.id, p.source, p.asin, l.sku FROM listings l JOIN products p ON p.id=l.product_id
            UNION ALL"""
    scope = "WHERE v.listing_id IN (" + ','.join('?' for _ in range(page_size)) + ")" if page_size else ''
    return f"""
        WITH reservations AS MATERIALIZED (
            SELECT ps.platform_sku, ps.source_key, {kind} AS kind, {value} AS identity_value
            FROM platform_skus ps WHERE {predicate}
        ), identities(id,source,asin,sku) AS ({parents}
            SELECT v.listing_id, p.source, v.asin, v.sku FROM variants v
            JOIN listings l ON l.id=v.listing_id JOIN products p ON p.id=l.product_id {scope}
        )
        SELECT {'i.id,i.sku,r.platform_sku' if page_size else 'i.id'} FROM reservations r JOIN identities i ON r.source_key=lower(trim(i.source))
            AND r.kind=CASE WHEN coalesce(trim(i.asin),'')='' THEN 'sku' ELSE 'asin' END
            AND r.identity_value=CASE WHEN coalesce(trim(i.asin),'')='' THEN trim(i.sku)
                                      ELSE upper(trim(i.asin)) END"""


def allocated_sku_sql(predicate, postgres):
    return f"listings.id IN ({allocation_matches(predicate, postgres)})"


def reservation_keyword(query, postgres):
    if re.fullmatch(r'[a-z0-9]{10}', query):
        return 'ps.platform_sku=?', query.upper()
    contains = 'strpos' if postgres else 'instr'
    return f"{contains}(lower(ps.platform_sku),?)>0", query


def keyword_sql(value, postgres):
    contains = 'strpos' if postgres else 'instr'
    query = value.strip().casefold()
    # Allocated SKUs are canonical uppercase. Use the unique index for the
    # usual full-SKU lookup instead of scanning every reservation per listing.
    predicate, argument = reservation_keyword(query, postgres)
    allocated = allocated_sku_sql(predicate, postgres)
    return f"({contains}(search_text,?)>0 OR {allocated})", [query, argument]


def page_store_skus(db, postgres, ids, query, identifiers):
    """Only return searched store codes for children of already visible results."""
    if not ids or not (query or identifiers):
        return {}
    conditions, args = [], []
    if query:
        predicate, argument = reservation_keyword(query, postgres)
        conditions.append(predicate)
        args.append(argument)
    if identifiers:
        conditions.append('ps.platform_sku IN (' + ','.join('?' for _ in identifiers) + ')')
        args.extend(value.upper() for value in identifiers)
    matches = {}
    sql = allocation_matches(' OR '.join(conditions), postgres, len(ids))
    for row in db.execute(sql + ' ORDER BY platform_sku', [*args, *ids]):
        matches.setdefault((row['id'], row['sku']), []).append(row['platform_sku'])
    return matches


def variant_preview(lid, product, children, query, identifiers, store_skus):
    """Keep search hits separate from the batch selection and price filter."""
    if not children or not (query or identifiers):
        return {}
    from .amazon_pricing import purchase_price
    exact, partial = [], []
    matches = {}
    for child in children:
        sku = child['sku']
        codes = store_skus.get((lid, sku), [])
        keys = {v.casefold() for v in (sku, child['asin'], *codes) if v}
        if (query and query in keys) or identifiers.intersection(keys):
            exact.append(child)
        elif query and any(query in key for key in keys):
            partial.append(child)
        else:
            continue
        matches[sku] = codes
    hits = exact + partial
    if not hits:
        parents = {v.casefold() for v in (product['sku'], product.get('platform_sku')) if v}
        if not ((query and query in parents) or identifiers.intersection(parents)):
            return {}
        hits = children
    # Short partial searches can match thousands of siblings. Load the full group on demand.
    preview = [dict(sku=v['sku'], asin=v['asin'], attributes=v.get('attributes') or {},
                    images=v['images'][:2], price=v.get('price'), stock=v.get('stock'),
                    purchase_price=purchase_price(v, product['source']))
               for v in hits[:max(5, len(identifiers))]]
    return dict(variant_search=dict(matches=matches, preview=preview))


def batch_keyword_sql(postgres):
    """Search saved previews before preparation and edited listing documents."""
    from .product_filters import json_text
    def field(column, *path):
        return json_text(column, *path, postgres=postgres)
    def array(column, path, alias):
        if postgres:
            root = column if column.endswith(".value") else stored_jsonb(column)
            value = f"({root}->'{path}')" if path else root
            return f'jsonb_array_elements({value}) AS {alias}(value)'
        return f"json_each({column},'$.{path}') AS {alias}" if path else f'json_each({column}) AS {alias}'
    def matches(fields):
        return ' OR '.join(f"lower({f}) LIKE ? ESCAPE '!'" for f in fields)
    item_fields = [field('search_item.value', k) for k in ('asin', 'sku', 'title')]
    variant_fields = [field('search_variant.value', k) for k in ('asin', 'sku', 'platform_sku')]
    doc_fields = [field('search_row.value', k) for k in ('platform_sku', 'source_sku')]
    doc_fields.append(field('search_row.value', 'visible', 'productName'))
    clause = f"""(EXISTS (SELECT 1 FROM {array('b.preview_json', 'items', 'search_item')}
        WHERE {matches(item_fields)} OR EXISTS (
            SELECT 1 FROM {array('search_item.value', 'variants', 'search_variant')}
            WHERE {matches(variant_fields)})) OR EXISTS (
        SELECT 1 FROM live_listing_documents search_doc
        CROSS JOIN {array('search_doc.rows_json', '', 'search_row')}
        WHERE search_doc.batch_id=b.id AND ({matches(doc_fields)})))"""
    return clause, len(item_fields) + len(variant_fields) + len(doc_fields)


def identifier_sql(value, postgres):
    values = parse_identifiers(value)
    if not values:
        return '', []
    placeholders = ','.join('?' for _ in values)
    if postgres:
        root = 'listings.data_json::jsonb'
        fields = [f"lower({root}->>'{key}') IN ({placeholders})" for key in ('asin', 'sku', 'platform_sku')]
        variants = f"jsonb_array_elements({root}->'variants') AS batch_variant(value)"
        child = [f"lower(batch_variant.value->>'{key}') IN ({placeholders})" for key in ('asin', 'sku')]
    else:
        fields = [f"lower(json_extract(listings.data_json,'$.{key}')) IN ({placeholders})" for key in ('asin', 'sku', 'platform_sku')]
        variants = "json_each(listings.data_json,'$.variants') AS batch_variant"
        child = [f"lower(json_extract(batch_variant.value,'$.{key}')) IN ({placeholders})" for key in ('asin', 'sku')]
    fields.append(f"EXISTS (SELECT 1 FROM {variants} WHERE {' OR '.join(child)})")
    fields.append(allocated_sku_sql(f'ps.platform_sku IN ({placeholders})', postgres))
    return '(' + ' OR '.join(fields) + ')', values * 5 + [v.upper() for v in values]

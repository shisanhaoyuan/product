"""Store-scoped Walmart variant families, derived only from source parent identity."""
import copy
import hashlib
import itertools
import json
import logging
import re
from collections import Counter
from decimal import Decimal

from referencing import Registry
from referencing.exceptions import NoSuchResource

from .walmart_listing_schema import LABELS, sections, precise_validator
from .walmart_publication import RETRYABLE_STATUSES, normalize_saved_result

POLICY = 'source_parent_variants_sku_review_v16'
SYSTEM_FIELDS = ('variantGroupId', 'variantAttributeNames', 'isPrimaryVariant')
EDITABLE = {'unsubmitted', 'failed', 'rejected', 'unpublished'}
ALIASES = {
    'color': ('color', 'color_name', 'colour', '颜色'),
    'size': ('size', 'size_name', '尺寸'),
    'sizeDescriptor': ('sizeDescriptor', 'size', 'size_name', '尺寸'),
    'bedSize': ('bedSize', 'bed size', '床尺寸'),
    'multipackQuantity': ('multipackQuantity', 'multipack quantity', 'number of items', 'item package quantity', '多件装数量'),
    'countPerPack': ('countPerPack', 'count per pack', '每包数量'),
    'pattern': ('pattern', '图案'),
    'material': ('material', '材质'),
    'style': ('style', '款式'),
    'finish': ('finish', '饰面'),
    'shape': ('shape', '形状'),
    'frameColor': ('frameColor', 'frame color', '框架颜色'),
}
SHARED_ATTRIBUTES = ('color', 'finish', 'size', 'sizeDescriptor', 'pattern', 'shape',
                     'material', 'frameColor', 'cabinetColor', 'cabinetMaterial', 'bedSize')


def synchronize_types(rows, latest=None, history=None, preferred=None, product_types=None):
    """A source parent has one store-specific product type, not one per child.

    Repair legacy independent choices as well as blanks. Prefer the most common
    saved choice, then the primary variant and stable document order on a tie.
    Explicit edits update the family; submitted siblings retain their type.
    """
    latest, history, preferred = latest or {}, history or {}, preferred or {}
    grouped = {}
    for row in rows:
        grouped.setdefault(row['listing_id'], []).append(row)
    for lid, members in grouped.items():
        locked = [r for r in members if latest.get(r['platform_sku'], {}).get('status', 'unsubmitted') not in EDITABLE]
        locked += [h['row'] for h in history.values() if h['row']['listing_id'] == lid and h['status'] not in EDITABLE]
        fixed = {r['product_type'] for r in locked if r['product_type']}
        counts = Counter(r['product_type'].strip() for r in members if r['product_type'].strip())
        valid = {pt: count for pt, count in counts.items() if pt in (product_types or ())}
        if valid:
            counts = Counter(valid)
        if lid in preferred:
            chosen = preferred[lid]
            if fixed and fixed != {chosen}:
                raise ValueError('同组已有提交商品，类目必须沿用已提交的商品类型')
        elif len(fixed) == 1:
            chosen = next(iter(fixed))
        elif not fixed and counts:
            candidates = {pt for pt, count in counts.items() if count == max(counts.values())}
            ordered = sorted(members, key=lambda r: r['visible'].get('isPrimaryVariant') != 'Yes')
            chosen = next(r['product_type'].strip() for r in ordered if r['product_type'].strip() in candidates)
        else:
            continue
        for row in members:
            if latest.get(row['platform_sku'], {}).get('status', 'unsubmitted') in EDITABLE:
                row['product_type'] = chosen


def group_id(store_id, listing_id):
    return 'JW-' + hashlib.sha256(f'{store_id}:{listing_id}'.encode()).hexdigest()[:32]


def token(value):
    return re.sub(r'[\W_]+', '', str(value).casefold())


def value_key(value):
    if isinstance(value, str):
        return ' '.join(value.split()).casefold()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return format(Decimal(str(value)).normalize(), 'f')
    if isinstance(value, list):
        return json.dumps(sorted(value_key(v) for v in value), ensure_ascii=False)
    if isinstance(value, dict):
        return json.dumps({k: value_key(v) for k, v in value.items()}, sort_keys=True, ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False)


def variant_value(row, key):
    if key == 'color' and key in (row.get('variant_values') or {}):
        return row['variant_values'][key]
    return row['visible'].get(key)


def set_variant_value(row, key, value):
    if key == 'color':
        if value == row['visible'].get(key) and key not in row.get('variant_reviewed_fields', []):
            # A redundant copy would mask later edits to the base color.
            if 'variant_values' in row:
                row['variant_values'].pop(key, None)
                if not row['variant_values']:
                    row.pop('variant_values')
            return
        row.setdefault('variant_values', {})[key] = copy.deepcopy(value)
    else:
        row['visible'][key] = copy.deepcopy(value)


def variant_view(row):
    result = copy.deepcopy(row)
    if 'color' in (row.get('variant_values') or {}):
        result['visible']['color'] = copy.deepcopy(row['variant_values']['color'])
    return result


def valid_attribute(shape, value):
    def refuse(uri):
        raise NoSuchResource(ref=uri)
    try:
        return precise_validator(shape, registry=Registry(retrieve=refuse)).is_valid(value)
    except Exception:
        # A fragment with unresolved refs cannot establish a valid discriminator.
        return False


def allowed_axes(schema, product_type):
    if not schema:
        return [], {}
    props = sections(schema, product_type)['visible'].get('properties', {})
    names = props.get('variantAttributeNames', {}).get('items', {}).get('enum', [])
    from .listing_variant_rules import available
    return [k for k in names if isinstance(k, str) and k in props and k not in SYSTEM_FIELDS
            and available(k, props[k])], props


def source_value(content, axis, shape):
    attrs = content.get('attributes') or {}
    if not isinstance(attrs, dict):
        return None
    from .listing_variant_rules import adapt, color_text, color_value, name, size_text, title_color
    from .listing_source_attributes import product_dimension, unwrap
    names = {name(k) for k in (*ALIASES.get(axis, (axis,)), shape.get('title', axis))}
    values = []
    for key,value in attrs.items():
        if name(key) not in names:
            continue
        value = unwrap(value)
        if axis == 'color':
            value = color_text(value)
        elif axis == 'size' and isinstance(value, str):
            normalized = size_text(value)
            if normalized and adapt(normalized, shape) is not None:
                value = normalized
        if isinstance(value, list) and len(value) == 1:
            value = unwrap(value[0])
        if value not in (None, '', [], {}):
            values.append(value)
    if not values and axis == 'color':
        copy_data = content.get('copy') or {}
        value = title_color(copy_data.get('subtitle')) or title_color(copy_data.get('title'))
        if value:
            values.append(value)
    if not values and axis == 'size':
        physical = product_dimension(attrs)
        if physical:
            return adapt(physical, shape)
    if len({value_key(v) for v in values}) != 1:
        return None
    value = values[0]
    if axis == 'color':
        return color_value(value, shape)
    if isinstance(value,list) and len(value)==1 and shape.get('type')!='array':
        value=value[0]
    if isinstance(value, str):
        value = value.strip()
        if shape.get('type') == 'integer' and re.fullmatch(r'\d+', value):
            value = int(value)
        elif shape.get('type') == 'number':
            try:
                value = float(value)
            except ValueError:
                pass
        elif shape.get('type') == 'array':
            value = [value]
    # Validate scalar inputs at listing precision. Measures must be converted first.
    if isinstance(value, float):
        from .listing_numbers import numeric_value
        try:
            value = numeric_value(axis, value, shape)
        except ValueError:
            return None
    if valid_attribute(shape, value):
        return value
    return adapt(value, shape) if isinstance(value, str) else None


def fill_shared_attributes(rows, basis, schemas, latest, content=None, history=None):
    """One canonical visible value per store SKU, shared by both editors.

    Fill gaps from this child's own source attributes, even if another family
    member was reviewed. Measured size also corrects older automatic labels.
    Keep reviewed and submitted values and do not borrow sibling facts.
    """
    from .listing_variant_rules import separate_shape_size
    content = content if content is not None else {v['platform_sku']: v.get('content') or {}
               for item in basis['items'] for v in item['variants']}
    for row in rows:
        if latest.get(row['platform_sku'], {}).get('status', 'unsubmitted') not in EDITABLE:
            continue
        axes, props = allowed_axes(schemas.get(row['product_type']), row['product_type'])
        reviewed = set(row.get('variant_reviewed_fields') or [])
        own = content.get(row['platform_sku'], {})
        for key in dict.fromkeys((*SHARED_ATTRIBUTES, *axes)):
            if key not in props or key in reviewed:
                continue
            if row['visible'].get(key) not in (None, '', [], {}):
                continue
            value = source_value(own, key, props[key])
            if value is not None:
                row['visible'][key] = copy.deepcopy(value)
        if ('shape' not in reviewed and row['platform_sku'] not in (history or {})
                and latest.get(row['platform_sku'], {}).get('status', 'unsubmitted') == 'unsubmitted'):
            separate_shape_size(row['visible'], props)



def declared_themes(evidence):
    from .listing_variant_rules import name
    return [tuple(dict.fromkeys(name(k) for k in entry['dimensions'] if isinstance(k, str)))
            for entry in evidence if isinstance(entry.get('dimensions'), list) and entry['dimensions']]


def amazon_theme(members, content, props, allowed, family_theme=None):
    """Resolve exact source axes in Amazon's order, without inventing dimensions."""
    from .listing_variant_rules import adapt, color_value, name, separate_shape_size, usable_axis_value
    by_sku = {row['platform_sku']: content.get(row['platform_sku'], {}).get('variant_evidence') or {}
              for row in members}
    themes = declared_themes(by_sku.values())
    if not themes and family_theme:
        themes = [family_theme]
    if not themes:
        return None, {}, '未取得亚马逊 Variation Theme'
    theme = themes[0]
    if any(set(t) != set(theme) for t in themes[1:]):
        return None, {}, '亚马逊子商品返回不同的 Variation Theme'
    axes = []
    values = {sku: {} for sku in by_sku}
    for dimension in theme:
        candidates = [k for k in allowed if dimension in (name(k), name(props[k].get('title', '')))]
        if len(candidates) != 1:
            return theme, {}, f'ERP 类目无法对应亚马逊变体维度 {dimension}'
        key = candidates[0]
        axes.append(key)
        for sku, evidence in by_sku.items():
            own = content.get(sku, {})
            observed = evidence.get('values') or {}
            label = next((v for k, v in observed.items() if name(k) == dimension and usable_axis_value(v)), None)
            value = (color_value(label, props[key]) if key == 'color' else adapt(str(label), props[key])) if label else source_value(own, key, props[key])
            values[sku][key] = value
        if not any(own[key] is not None for own in values.values()):
            return theme, {}, f'ERP 类目无法匹配亚马逊 {dimension} 的实际规格'
    if not valid_attribute(props.get('variantAttributeNames', {}), axes):
        return theme, {}, 'ERP 类目无法容纳完整的亚马逊 Variation Theme'
    for own in values.values():
        separate_shape_size(own, props)
    return theme, values, ''


def duplicate_axis_suffixes(members, axes, props, content, can_edit, *, supplier_sizes=False):
    """Resolve a whole combination with one shared physical axis, never a serial number."""
    from .listing_source_attributes import physical_measurement
    from .listing_variant_rules import DIMENSION_SERIES, custom_field, name, size_suffix, size_text, usable_axis_value

    if 'color' not in axes or not custom_field('color', props['color']):
        return []
    buckets = {}
    for row in members:
        values = [variant_value(row, key) for key in axes]
        if all(usable_axis_value(v) and valid_attribute(props[k], v) for k, v in zip(axes, values)):
            buckets.setdefault(tuple(map(value_key, values)), []).append(row)
    occupied = set(buckets)
    index = axes.index('color')
    changes = []
    for combo, siblings in buckets.items():
        if len(siblings) < 2:
            continue
        writable = {r['platform_sku'] for r in siblings if can_edit(r)}
        if not writable or len(writable) < len(siblings) - 1:
            continue
        attrs = [(content.get(r['platform_sku']) or {}).get('attributes') or {} for r in siblings]

        def options():
            for field, label in (('Length', '长'), ('Width', '宽'), ('Height', '高')):
                measures = [physical_measurement(a, 'assembledProduct' + field, ['in'], step='.01', allow_pair=True)
                            for a in attrs]
                if all(measures):
                    yield label, [f"{m['measure']:.2f}".rstrip('0').rstrip('.') for m in measures]
            # A Color-only category can still use real, distinct supplier sizes (e.g. S/M).
            if supplier_sizes and axes == ['color']:
                sizes = []
                for row, own in zip(siblings, attrs):
                    evidence = (content.get(row['platform_sku'], {}).get('variant_evidence') or {}).get('values') or {}
                    choices = {size_suffix(size_text(v)) for k, v in own.items() if name(k) == 'size'}
                    size = next((size_suffix(size_text(v)) for k, v in evidence.items() if name(k) == 'size'), None)
                    sizes.append(size or (choices.pop() if len(choices) == 1 else None))
                if all(sizes) and not any(DIMENSION_SERIES.search(s) for s in sizes):
                    yield 'Size', sizes

        for label, numbers in options():
            if len(set(map(value_key, numbers))) != len(siblings):
                continue
            proposed = {}
            for row, number in zip(siblings, numbers):
                if row['platform_sku'] not in writable:
                    continue
                original = variant_value(row, 'color')
                text = original[-1] if isinstance(original, list) else original
                if not isinstance(text, str) or re.search(r' \(\d+(?:\.\d+)?\)$', text):
                    break
                extended = f'{text.strip()} ({number})'
                value = [*original[:-1], extended] if isinstance(original, list) else extended
                candidate = combo[:index] + (value_key(value),) + combo[index+1:]
                if candidate in occupied or candidate in proposed or not valid_attribute(props['color'], value):
                    break
                proposed[candidate] = (row, value, label)
            else:
                occupied.update(proposed)
                changes.extend(proposed.values())
                break
    return changes


def plan_selection(rows, basis, skus, **options):
    """Only selected drafts participate. Store history still fixes existing group routing."""
    # Final normalization (AI fill / validation), never checkbox autosave or readback.
    if options.get('apply'):
        options['recover_empty_selection'] = True
    if skus is None:
        return plan(rows, basis, **options)
    selected = set(skus)
    targets = [r for r in rows if r['platform_sku'] in selected]
    items, primaries, family_themes = [], {}, {}
    for item in basis['items']:
        variants = [v for v in item['variants'] if v['platform_sku'] in selected]
        if not variants:
            continue
        items.append({**item, 'variants': variants})
        if len(variants) < len(item['variants']):
            primaries[item['listing_id']] = min(v['platform_sku'] for v in item['variants'])
            # A detail-only child still belongs to the same family when checked alone.
            # Share only agreed axis names; never copy another child's selected values.
            if item.get('source') in ('Amazon', 'Amazon_CA'):
                evidence = [(v.get('content') or {}).get('variant_evidence') or {} for v in item['variants']]
                themes = declared_themes(evidence)
                parents = {p for e in evidence for p in e.get('parent_asins', [])}
                if themes and len(parents) <= 1 and all(set(t) == set(themes[0]) for t in themes):
                    family_themes[item['listing_id']] = themes[0]
    for row in rows:
        if row['listing_id'] in primaries and row['visible'].get('isPrimaryVariant') == 'Yes':
            primaries[row['listing_id']] = row['platform_sku']
    groups = plan(targets, {**basis, 'items': items}, draft_primaries=primaries,
                  family_themes=family_themes, **options)
    if options.get('apply'):
        updated = {r['platform_sku']: r for r in targets}
        rows[:] = [updated.get(r['platform_sku'], r) for r in rows]
    return groups


def plan(rows, basis, schemas, *, sources=None, history=None, latest=None, product_types=None, apply=False,
         previous=None, variant_preferences=None, draft_primaries=None, family_themes=None,
         recover_empty_selection=False):
    """Pure planner. Apply only to editable rows; validate locked/history members too.

    History is latest attempted row per store SKU, scoped to these source parents.
    No invented axis values or grouping by similar titles/ASIN prefixes.
    """
    sources, history, latest = sources or {}, history or {}, latest or {}
    original = rows
    rows = copy.deepcopy(rows)
    from .listing_variant_rules import (CUSTOM, legacy_label, custom_field, usable_axis_value,
                                        distinguish_combinations, mapped_source, name as rule_name)
    if len({r['platform_sku'] for r in rows}) != len(rows):
        raise ValueError('同批次平台 SKU 重复，无法安全匹配变体')
    from .listing_source_attributes import contents
    source_content = contents(basis, sources)
    by_sku = {r['platform_sku']: r for r in rows}
    for item in basis['items']:
        for variant in item['variants']:
            row = by_sku.get(variant['platform_sku'])
            if not row or row['listing_id'] != item['listing_id']:
                continue
            sku = row['platform_sku']
            if latest.get(sku, history.get(sku, {})).get('status', 'unsubmitted') not in EDITABLE:
                continue
            if (apply and not row.get('variant_manual') and sku not in history
                    and ('*' in str(row.get('variant_values', {})) or
                         any('*' in str(v) for k, v in row['visible'].items() if k in SHARED_ATTRIBUTES))):
                attrs = source_content.get(sku, {}).get('attributes') or {}
                allowed, props = allowed_axes(schemas.get(row['product_type']), row['product_type'])
                for key in allowed:
                    if key in row.get('variant_reviewed_fields', []) or not custom_field(key, props[key]):
                        continue
                    value = variant_value(row, key)
                    cleaned = legacy_label(value, attrs)
                    if cleaned != value and valid_attribute(props[key], cleaned):
                        if key == 'color' and key not in (row.get('variant_values') or {}):
                            row['visible'][key] = cleaned
                        else:
                            set_variant_value(row, key, cleaned)
            if 'color' in (row.get('variant_values') or {}):
                continue
            saved = row['visible'].get('color')
            if (apply and isinstance(saved, str) and '*' in saved and not row.get('variant_manual')
                    and 'color' not in row.get('variant_reviewed_fields', []) and sku not in history):
                own_color = source_value(source_content.get(row['platform_sku'], {}), 'color', {'type': 'string'})
                if own_color is not None:
                    row['visible']['color'] = own_color
    if apply:
        synchronize_types(rows, latest, history, product_types=product_types)
        if basis['store'].get('marketplace') == 'CA':
            from .canada_tax_codes import synchronize_tax_codes
            synchronize_tax_codes(rows, latest, schemas, previous)
        fill_shared_attributes(rows, basis, schemas, latest, source_content, history)
        for row in rows:
            if (not row.get('variant_manual') and row['platform_sku'] not in history
                    and latest.get(row['platform_sku'], {}).get('status', 'unsubmitted') in EDITABLE
                    and 'color' not in row.get('variant_reviewed_fields', [])
                    and 'color' in (row.get('variant_values') or {})
                    and row['variant_values']['color'] == row['visible'].get('color')):
                set_variant_value(row, 'color', row['visible']['color'])
    groups = []
    parents_by_lid = {item['listing_id']: {parent for v in item['variants']
        for parent in (source_content.get(v['platform_sku'], {}).get('variant_evidence') or {}).get('parent_asins', [])}
        for item in basis['items'] if item.get('source') in ('Amazon', 'Amazon_CA')}
    parent_usage = Counter(parent for parents in parents_by_lid.values() for parent in parents)
    families = {}
    for row in rows:
        families.setdefault(row['listing_id'], []).append(row)
    for item in basis['items']:
        lid = item['listing_id']
        current = families.get(lid, [])
        if not current:
            continue
        old = {sku: h for sku, h in history.items() if h['row']['listing_id'] == lid}
        current_skus = {r['platform_sku'] for r in current}
        historical = [h['row'] for h in old.values() if h['row']['visible'].get('variantGroupId')]
        amazon = item.get('source') in ('Amazon', 'Amazon_CA')
        content = {v['platform_sku']: source_content.get(v['platform_sku'], {}) for v in item['variants']}
        family_evidence = [own.get('variant_evidence') or {} for own in content.values()]
        parent_map = parents_by_lid.get(lid, set())
        proven_family = amazon and len(parent_map) == 1 and any(
            len(ev.get('family_asins', [])) > 1 for ev in family_evidence)

        # 未选入批次的来源规格不参与组建。沿用当前 SKU 的历史分组及同店已接收的组。
        draft_primary = (draft_primaries or {}).get(lid)
        if len(current_skus) == 1 and not draft_primary and not proven_family and not any(parent_usage[parent] > 1 for parent in parent_map) and not any(
                (h['row']['visible'].get('variantGroupId') and sku in current_skus)
                or (sku not in current_skus and h['status'] not in {'failed', 'rejected'})
                for sku, h in old.items()):
            row = current[0]
            if apply and latest.get(row['platform_sku'], {}).get('status', 'unsubmitted') in EDITABLE:
                for key in (*SYSTEM_FIELDS, 'swatchImages'):
                    row['visible'].pop(key, None)
                row.pop('variant_values', None)
                row.pop('variant_manual', None)
            continue
        others = [h['row'] for sku, h in old.items() if sku not in current_skus and h['status'] not in {'failed', 'rejected'}]
        members = current + others
        manual = any(r.get('variant_manual',False) for r in current)
        errors, warnings = [], []
        def issue(message, path='visible.variantAttributeNames', *, sku=None):
            problem = dict(path=path, message=message, code='variant_group')
            if sku:
                problem['platform_sku'] = sku
            errors.append(problem)
        pt = current[0]['product_type']
        menu_axes, props = allowed_axes(schemas.get(pt), pt)
        if amazon:
            from .listing_variant_rules import amazon_options, amazon_option_fields, count_axes
            # The menu describes the category. Only the source can select Count automatically.
            menu_axes.extend(count_axes(props))
        allowed = menu_axes
        gid = group_id(basis['store']['id'], lid)
        if len({r['product_type'] for r in members}) != 1:
            issue('同组子 SKU 的沃尔玛商品类型不一致，请统一真实类目', 'product_type')
        if len({r['visible'].get('brand', '') for r in members}) != 1:
            issue('同组子 SKU 的品牌不一致，请核对店铺品牌', 'visible.brand')
        if not schemas.get(pt):
            issue('当前类目规格未加载或缓存已过期，请点击“刷新类目属性”重新获取', 'product_type')
        elif not all(k in props for k in SYSTEM_FIELDS) or not allowed:
            issue('当前类目未提供可用的变体属性，请核对商品类型', 'product_type')
        legacy = [h for h in old.values() if not h['row']['visible'].get('variantGroupId') and h['status'] not in {'failed', 'rejected'}]
        if legacy:
            issue('该商品已有按单品提交的记录，需先核对沃尔玛现有商品关系；本次不会自动重复上架或迁移旧商品')
        fixed_ids = {r['visible']['variantGroupId'] for r in historical}
        if fixed_ids and fixed_ids != {gid}:
            issue('历史变体组编号与当前店铺／来源商品不符，请核对历史记录', 'visible.variantGroupId')
        # Group identity and primary are fixed independently of draft edits.
        writable_skus = {sku for sku in current_skus
                         if latest.get(sku, {}).get('status', 'unsubmitted') in EDITABLE}
        fixed_skus = {sku for sku, h in old.items() if h['status'] not in EDITABLE}
        fixed_skus.update(current_skus - writable_skus)
        fixed_skus.update(r['platform_sku'] for r in others)
        locked = bool(legacy or fixed_skus)
        # When only one corrected SKU has been resubmitted, its new routing
        # takes precedence over the siblings' earlier rejected attempts.
        fixed_rows = [r for r in historical if not manual or r['platform_sku'] in fixed_skus]
        # Only an explicit axis edit overrides historical axes. Editing a value
        # or the stock must not silently change the group's selection.
        reviewed = [r for r in current if r.get('variant_manual')
                    and 'variantAttributeNames' in r.get('variant_reviewed_fields', [])
                    and (not writable_skus or r['platform_sku'] in writable_skus)]
        missing_theme = False
        options = None
        if amazon:
            theme, exact_values, warning = amazon_theme(current, content, props, allowed, (family_themes or {}).get(lid))
            missing_theme = not theme and warning == '未取得亚马逊 Variation Theme'
            if theme or missing_theme:
                options = amazon_options(current, content, theme)
        can_match = bool(options) and not historical and not locked
        auto_options = can_match and not reviewed
        prior_axes = [] if reviewed else [r['visible'].get('variantAttributeNames', []) for r in fixed_rows]
        choices = ([r['visible'].get('variantAttributeNames', []) for r in reviewed] if reviewed else
                   [r['visible']['variantAttributeNames'] for r in current if r['visible'].get('variantAttributeNames')])
        if apply and auto_options:
            # Imported templates and previous automatic picks can differ across siblings.
            # Rebuild these before checking consistency, never touching reviewed selections.
            choices = []
        axes = (prior_axes or choices or [[]])[0]
        if not isinstance(axes, list) or not all(isinstance(k, str) for k in axes):
            axes = []
            issue('变体属性格式不正确，请重新选择')
        if prior_axes and any(v != axes for v in prior_axes + choices):
            issue('已提交变体组的差异属性不能更换，请保留原分组属性')
        elif choices and any(v != axes for v in choices):
            issue('同组子 SKU 选择的差异属性不一致，请统一')
        if any(parent_usage[parent] > 1 for parent in parent_map):
            issue('当前批次有多个档案指向同一个亚马逊父 ASIN，请从同一个来源档案选择子商品')
        if amazon and len(parent_map) > 1:
            issue('亚马逊来源包含不同父 ASIN，无法确认原分组，未重新拆组或合并')
        # Editing a primary or a cell does not mean the operator cleared the axes.
        infer_empty = (amazon and manual and not axes and not reviewed and not errors
                       and not historical and not locked and len(current) > 1)
        def valid_value(row, key):
            value = variant_value(row, key)
            if manual and isinstance(value, (dict, bool)):
                return value != {} and valid_attribute(props[key], value)
            return usable_axis_value(value) and valid_attribute(props[key], value)
        def combinations(keys):
            return [tuple(value_key(variant_value(r, k)) for k in keys) for r in members]
        def choose_axes(candidate_rows, candidates_allowed):
            candidates = [k for k in candidates_allowed if all(valid_value(r, k) for r in candidate_rows)
                          and len({value_key(variant_value(r, k)) for r in candidate_rows}) > 1]
            def combinations(keys):
                return [tuple(value_key(variant_value(r, k)) for k in keys) for r in candidate_rows]
            selected = []
            # Bound search by the actual spec's attribute limit; never manufacture a discriminator.
            limit = min(len(candidates), props['variantAttributeNames'].get('maxItems', len(candidates)))
            if len(set(combinations(candidates))) == len(candidate_rows):
                choices = itertools.chain.from_iterable(itertools.combinations(candidates, size)
                                                        for size in range(1, limit + 1))
                selected = next((list(keys) for keys in itertools.islice(choices, 2048)
                             if len(set(combinations(keys))) == len(candidate_rows)), [])
                if not selected:
                    # Avoid exponential work for unusually large official enums.
                    reduced = list(candidates)
                    for key in reversed(candidates):
                        remaining = [k for k in reduced if k != key]
                        if len(set(combinations(remaining))) == len(candidate_rows):
                            reduced = remaining
                    if len(reduced) <= limit:
                        selected = reduced
            return selected
        suffix_mappings = []
        def can_extend(row):
            sku = row['platform_sku']
            return (sku in writable_skus and sku not in fixed_skus
                    and 'color' not in row.get('variant_reviewed_fields', [])
                    and not (row.get('variant_manual') and 'color' in (row.get('variant_values') or {})))

        def repair_dimensions(keys, *, supplier_sizes=False):
            if (not apply or errors or legacy or 'color' not in keys or len(set(keys)) != len(keys)
                    or not all(k in allowed for k in keys) or len(set(combinations(keys))) == len(members)):
                return False
            changes = duplicate_axis_suffixes(members, keys, props, content, can_extend, supplier_sizes=supplier_sizes)
            for row, value, label in changes:
                sku = row['platform_sku']
                before = variant_value(row, 'color')
                set_variant_value(row, 'color', value)
                suffix_mappings.append(dict(source='Size' if label == 'Size' else 'Product Dimensions',
                    target='color', method='duplicate_axis_size',
                    reason='同色追加本 SKU 尺码' if label == 'Size' else f'组合重复，追加本 SKU 商品{label}度的英寸数值',
                    source_values={sku: before}, values={sku: value}))
            return bool(changes)

        if amazon:
            if (infer_empty and not exact_values and (missing_theme or theme == ('color',))
                    and 'color' in allowed and valid_attribute(props['variantAttributeNames'], ['color'])):
                # Older drafts may only have the individual colors in the editable table.
                colors = {value_key(variant_value(r, 'color')) for r in current if valid_value(r, 'color')}
                if len(colors) > 1:
                    axes = ['color']
            if missing_theme:
                warnings.append(warning + '；按现有来源档案和已采集的差异属性分组')
                if apply:
                    logging.getLogger(__name__).warning('Amazon variation fallback listing=%s: %s', lid, warning)
        # Selecting columns does not confirm their cell values. For a manual subset
        # use only those columns, folding unmatched options into the selected text.
        # Keep the legacy validation of a fully supported, explicitly changed theme.
        option_plan = None
        if can_match and reviewed and not errors:
            if (apply and recover_empty_selection and not draft_primary and len(reviewed) == len(current)
                    and all(r['visible'].get('variantAttributeNames') == [] and
                            r['variant_reviewed_fields'] == ['variantAttributeNames'] for r in reviewed)):
                layout, values = amazon_option_fields(options, content, allowed, props)
                if layout and all(None not in own.values() for own in values.values()):
                    for row in reviewed:
                        row.pop('variant_reviewed_fields')
                        row.pop('variant_manual')
                    reviewed, manual, auto_options = [], False, True
                    option_plan = layout, values
            elif (axes and len(set(axes)) == len(axes) and all(key in allowed for key in axes)
                    and (not exact_values or set(axes) == set(next(iter(exact_values.values()))))):
                layout, values = amazon_option_fields(options, content, axes, props)
                if layout.keys() == set(axes):
                    option_plan = layout, values

        rug = None
        if (amazon and apply and not errors and not historical and not locked
                and (reviewed or (theme == ('color',) and 'color' in allowed))
                and (missing_theme or theme and set(theme) <= {'color', 'size'})):
            from .listing_variant_rules import rug_axes
            rug = rug_axes(current, content, allowed, props, fixed_axes=axes if reviewed else ['color'])
        if rug:
            if not reviewed:
                axes = list(rug)
            mappings = []
            proposed_by_sku = {r['platform_sku']: r for r in current}
            for key, values in rug.items():
                applied = {}
                for row in current:
                    sku = row['platform_sku']
                    row['visible']['variantAttributeNames'] = list(axes)
                    if key in row.get('variant_reviewed_fields', []):
                        continue
                    if sku in values:
                        set_variant_value(row, key, values[sku])
                        applied[sku] = values[sku]
                    elif key == 'color':
                        # Mark only the variant label missing, preserving the product colour.
                        set_variant_value(row, key, '')
                    else:
                        # A previous automatic Finish may contain just the colour.
                        # Do not let this bare label masquerade as a unique size.
                        row['visible'].pop(key, None)
                suffix_mappings.append(dict(source='Colour Name / Size', target=key, method='amazon_rug_size',
                    reason='按本 SKU 配色和地毯规格区分，英尺换算为英寸，保留款式',
                    source_values={}, values=applied))
        elif (auto_options or option_plan) and not errors:
            mappings = []
            proposed_by_sku = {r['platform_sku']: r for r in current}
            if apply:
                layout, option_values = option_plan or amazon_option_fields(options, content, allowed, props)
                if not reviewed:
                    axes = list(layout)
                for row in current:
                    row['visible']['variantAttributeNames'] = list(axes)
                if not layout:
                    issue('当前类目的变体字段无法完整容纳亚马逊规格，请核对字段、枚举或长度限制')
                for key, parts in layout.items():
                    applied = {}
                    for row in current:
                        sku = row['platform_sku']
                        if key in row.get('variant_reviewed_fields', []):
                            continue
                        if (not reviewed and row.get('variant_manual') and parts == ('color',) and key == 'color'
                                and valid_value(row, key) and '*' not in str(variant_value(row, key))):
                            continue
                        value = option_values[sku][key]
                        if value is None:
                            if key == 'color':
                                set_variant_value(row, key, '')
                            else:
                                row['visible'].pop(key, None)
                            issue(f"{row['source_sku']}：缺少可核实的亚马逊变体选项，请核对原商品",
                                  'visible.' + key, sku=sku)
                            continue
                        set_variant_value(row, key, value)
                        applied[sku] = value
                    suffix_mappings.append(dict(source=' * '.join(parts), target=key, method='amazon_options',
                        reason='按类目拆分当前子商品选项，合并时按颜色、尺寸、件数用 * 连接',
                        source_values={sku: [options[sku][p] for p in parts] for sku in applied}, values=applied))
                repair_dimensions(axes, supplier_sizes=theme == ('color',))
        elif amazon and not missing_theme:
            mappings = []
            proposals = current
            if warning == '亚马逊子商品返回不同的 Variation Theme':
                issue(warning + '，请重新采集核对，未拆组或合并')
            if theme and warning:
                warnings.append(warning + '；按原父体保留分组，使用可核实的替代属性')
                if apply:
                    logging.getLogger(__name__).warning('Amazon variation fallback listing=%s: %s', lid, warning)
                fallback_content = content
                if theme:
                    fallback_content = {sku: own | {'attributes': {
                        label: value for label, value in (own.get('attributes') or {}).items()
                        if rule_name(label) in theme} | {
                        key: value for key, value in (own.get('variant_evidence') or {}).get('values', {}).items()
                        if rule_name(key) in theme}} for sku, own in content.items()}
                proposals, mappings = mapped_source(current, fallback_content, allowed, props,
                                                   preferences=(variant_preferences or {}).get(lid), append_suffix=False)
            proposed_by_sku = {r['platform_sku']: r for r in proposals}
            automatic = apply and not errors and not legacy and not manual and not fixed_rows
            if exact_values:
                source_axes = list(next(iter(exact_values.values())).keys())
                if (fixed_rows or manual) and not infer_empty and set(axes) != set(source_axes):
                    warnings.append('已提交或人工确认的维度与亚马逊原维度不同，请复核；保留已确认资料')
                    if manual and not fixed_rows:
                        issue('请沿用亚马逊原变体维度，当前类目支持这些属性')
                elif automatic or not axes:
                    axes = source_axes
                    if automatic or (apply and infer_empty):
                        for row in current:
                            for key, value in exact_values[row['platform_sku']].items():
                                if value is not None and key not in row.get('variant_reviewed_fields', []) and (automatic or not valid_value(row, key)):
                                    set_variant_value(row, key, value)
            elif automatic and theme:
                candidates = list(dict.fromkeys(m['target'] for m in mappings))
                # A previously mapped Shape is no longer a free semantic target.
                # Keep it alongside Size on subsequent fills and validations.
                if ('size' in candidates and 'shape' in axes and 'shape' in allowed
                        and 'shape' not in candidates):
                    candidates.append('shape')
                if not (set(axes) == {'shape', 'size'} and set(axes) <= set(candidates)
                        and valid_attribute(props['variantAttributeNames'], axes)
                        and all(valid_value(r, k) for r in proposals for k in axes)):
                    axes = choose_axes(proposals, candidates) or ([candidates[0]] if candidates else [])
                for row in current:
                    for key in axes:
                        if key not in row.get('variant_reviewed_fields', []):
                            set_variant_value(row, key, proposed_by_sku[row['platform_sku']]['visible'][key])
            repair_dimensions(axes, supplier_sizes=True)
        else:
            preferences = (variant_preferences or {}).get(lid)
            proposals, mappings = mapped_source(current, content, allowed, props, preferences=preferences)
            # Only exact source matches and confirmed custom dimensions may be
            # chosen automatically, including in the later combination repair.
            exact = {m['target'] for m in mappings if m['method'] == 'exact'}
            if not historical and not manual:
                allowed = [k for k in allowed if k in exact or rule_name(k) in CUSTOM
                           or rule_name(props[k].get('title', '')) in CUSTOM]
            auto = (apply and not manual and not historical and not legacy and schemas.get(pt)
                    and all(latest.get(r['platform_sku'], {}).get('status', 'unsubmitted') in EDITABLE
                            for r in current))
            proposed_by_sku = {r['platform_sku']: r for r in proposals}
            if set(proposed_by_sku) != current_skus:
                raise ValueError('多属性方案与当前子 SKU 不一致')
            quantity_mapping = next((m for m in mappings if m['method'] == 'user_rule_color_pack_quantity'), None)
            if (apply and quantity_mapping and not historical and not legacy and
                    all(latest.get(r['platform_sku'], {}).get('status', 'unsubmitted') in EDITABLE for r in current) and
                    all('color' not in r.get('variant_reviewed_fields', []) for r in current)):
                # Choosing axes or reviewing a sibling must not suppress this explicit
                # same-child rule, but a custom manual color remains untouched.
                if all(r['visible'].get('color') in (None, '', quantity_mapping['values'][r['platform_sku']],
                        source_value(content[r['platform_sku']], 'color', props['color'])) for r in current):
                    for row in current:
                        set_variant_value(row, 'color', quantity_mapping['values'][row['platform_sku']])
            infer_color = (not axes and auto and not errors and 'color' in allowed
                           and not choose_axes(members, allowed))
            if infer_color and ('size' in allowed and all(valid_value(r, 'size') and valid_value(r, 'color')
                                                          for r in members)
                                and valid_attribute(props['variantAttributeNames'], ['color', 'size'])):
                axes = ['color', 'size']
            if repair_dimensions(axes or (['color'] if infer_color else [])) and not axes:
                axes = ['color']
            if (apply and not errors and not legacy and 'color' in allowed and not reviewed
                    and (axes == ['color'] or not axes and infer_color)
                    and len(set(combinations(['color']))) < len(members)):
                from .listing_variant_rules import dimension_colors
                sizes = dimension_colors(members, content, props['color'], can_extend)
                if sizes:
                    before = {r['platform_sku']: variant_value(r, 'color') for r in current}
                    proposed_colors = [value_key(sizes.get(r['platform_sku'], variant_value(r, 'color'))) for r in members]
                    if len(set(proposed_colors)) == len(members):
                        axes = ['color']
                        for row in current:
                            if row['platform_sku'] in sizes:
                                set_variant_value(row, 'color', sizes[row['platform_sku']])
                        suffix_mappings.append(dict(source='Product Dimensions / Size', target='color',
                            method='same_color_size', reason='同色子变体追加本 SKU 的商品尺寸，商品颜色单独保留',
                            source_values=before, values=sizes))
            axes_valid = (bool(axes) and len(set(axes)) == len(axes) and all(k in allowed for k in axes)
                          and all(valid_value(r,k) for r in members for k in axes)
                          and len(set(combinations(axes))) == len(members))
            if auto and not errors and not axes_valid and len(members) > 1:
                mapped_keys = list(dict.fromkeys(m['target'] for m in mappings))
                exact_keys = [k for k in mapped_keys if k in exact
                              and len({value_key(variant_value(r, k)) for r in proposals}) > 1]
                # Retain all matching source dimensions when the category accepts the set.
                if (exact_keys and valid_attribute(props['variantAttributeNames'], exact_keys)
                        and all(valid_value(r, k) for k in exact_keys for r in proposals)
                        and len({tuple(value_key(variant_value(r, k)) for k in exact_keys)
                                 for r in proposals}) == len(proposals)):
                    replacement_axes = exact_keys
                else:
                    replacement_axes = choose_axes(proposals, mapped_keys)
                if replacement_axes and not any(k in r.get('variant_reviewed_fields', [])
                                                for r in current for k in replacement_axes):
                    for row in current:
                        proposed = proposed_by_sku[row['platform_sku']]
                        for key in replacement_axes:
                            set_variant_value(row, key, proposed['visible'][key])
                    axes = replacement_axes
            if auto:
                # Drop stale auto-selections even if no replacement is possible.
                # Never clear the underlying values or a manually reviewed group.
                axes = [k for k in axes if k in allowed and all(valid_value(r, k) for r in members)]
                for row in current:
                    if 'variantAttributeNames' in row['visible']:
                        row['visible']['variantAttributeNames'] = list(axes)
            if not manual and not axes and allowed:
                axes = choose_axes(members, allowed)
            if apply and not errors and not legacy and len(members) > 1 and (not axes or len(set(combinations(axes))) < len(members)):
                # Existing families keep their axes. For a new group, prefer mapped facts
                # and add another axis only when it distinguishes more children.
                candidates = [variant_view(row) for row in members]
                keys = list(axes)
                if not keys and not historical and not manual:
                    candidates = [variant_view(row) for row in proposals]
                    available = [k for k in dict.fromkeys([m['target'] for m in mappings] + allowed)
                                 if all(valid_value(r, k) for r in candidates)]
                    free = [k for k in available if custom_field(k, props[k])]
                    limit = props.get('variantAttributeNames', {}).get('maxItems', len(available))
                    if free and limit:
                        def distinct(keys):
                            return len({tuple(value_key(variant_value(r, k)) for k in keys) for r in candidates})
                        keys = [max(free, key=lambda k: (distinct([k]), rule_name(k) == 'color'))]
                        for _ in range(1, min(limit, len(available))):
                            key = max((k for k in available if k not in keys), key=lambda k: distinct(keys + [k]))
                            if distinct(keys + [key]) == distinct(keys):
                                break
                            keys.append(key)
                if (keys and valid_attribute(props['variantAttributeNames'], keys) and len(set(keys)) == len(keys)
                        and all(k in allowed and all(valid_value(r, k) for r in candidates) for k in keys)):
                    def writable(row, key):
                        sku = row['platform_sku']
                        return (sku in current_skus and latest.get(sku, old.get(sku, {})).get('status', 'unsubmitted') in EDITABLE
                                and not row.get('variant_manual') and key not in row.get('variant_reviewed_fields', []))
                    changes = distinguish_combinations(candidates, keys, props, content, writable)
                    if changes and all(writable(r, k) for r in current for k in keys):
                        axes = keys
                        for target in dict.fromkeys(key for key, _ in changes.values()):
                            suffix_mappings.append(dict(source='同组变体标签', target=target, method='unique_variant_fact',
                                reason='仅用 * 追加本 SKU 的真实尺寸或带单位的数量，不追加重量或编号',
                                source_values={r['platform_sku']: r['visible'][target] for r in candidates},
                                values={sku: value for sku, (key, value) in changes.items() if key == target}))
                        candidates_by_sku = {r['platform_sku']: r for r in candidates}
                        for row in current:
                            sku = row['platform_sku']
                            candidate = candidates_by_sku.get(sku)
                            if candidate is None:
                                continue
                            for key in axes:
                                set_variant_value(row, key, candidate['visible'][key])
                            if sku in changes:
                                key, value = changes[sku]
                                set_variant_value(row, key, value)
        # Show only provenance for values actually retained, never a proposal
        # that failed official type/enum/length checks or a later manual edit.
        applied_targets = {k for k in axes if all(variant_value(r, k) == proposed_by_sku[r['platform_sku']]['visible'].get(k)
                           for r in current) and any(m['target']==k for m in mappings)}
        overridden = {m['target'] for m in suffix_mappings}
        rule_mappings = [m for m in mappings if m['target'] in applied_targets - overridden] + suffix_mappings
        if not axes:
            issue('无法用当前类目允许的属性区分子 SKU；请补齐真实颜色、尺寸或包装数量等差异，不能直接作为独立商品提交')
        elif any(rule_name(k) == 'multipackquantity' for k in axes):
            issue('Multipack Quantity 只能单独填写，不能作为变体属性；请复核原分组')
        elif any(k not in allowed for k in axes) or len(set(axes)) != len(axes):
            issue('所选差异属性不在该类目允许范围内，或重复选择')
        else:
            combos = {}
            for row in members:
                # Older read-only submissions may have no data for a newly
                # chosen axis. Still check collisions whenever values exist.
                if (reviewed and row['platform_sku'] not in writable_skus
                        and row['visible'].get('variantAttributeNames') != axes
                        and not all(valid_value(row, key) for key in axes)):
                    continue
                missing = [key for key in axes if not valid_value(row, key)]
                for key in missing:
                    issue(f"{row['source_sku']}：请填写有效的{LABELS.get(key, key)}以区分变体", 'visible.' + key,
                          sku=row['platform_sku'])
                if not missing:
                    combo = tuple(value_key(variant_value(row, key)) for key in axes)
                    combos.setdefault(combo, []).append(row['platform_sku'])
            for duplicates in combos.values():
                if len(duplicates) > 1:
                    for sku in duplicates:
                        issue('同组子 SKU 的差异属性组合重复，请核对真实规格或只勾选其中一项' +
                              ('；人工编辑值会保留' if manual else ''), sku=sku)
        previous_primary = {r['platform_sku'] for r in fixed_rows if r['visible'].get('isPrimaryVariant') == 'Yes'}
        chosen_primary = [r['platform_sku'] for r in members if r['visible'].get('isPrimaryVariant') == 'Yes']
        primary = next(iter(previous_primary)) if len(previous_primary) == 1 else (chosen_primary[0] if len(chosen_primary) == 1 else draft_primary or min(current_skus))
        if len(previous_primary) > 1 or len(chosen_primary) > 1:
            issue('同组只能有一个主变体，请重新选择', 'visible.isPrimaryVariant')
        if previous_primary and any(s != primary for s in chosen_primary):
            issue('已提交变体组的主变体不能更换', 'visible.isPrimaryVariant')
        if primary != draft_primary and not any(r['platform_sku'] == primary for r in members):
            issue('原主变体尚未成功，须将原主变体加入本批次重试', 'visible.isPrimaryVariant')
        common_error = any('platform_sku' not in e for e in errors)
        invalid_skus = {e.get('platform_sku') for e in errors}
        for row in current:
            expected = dict(variantGroupId=gid, variantAttributeNames=axes, isPrimaryVariant='Yes' if row['platform_sku'] == primary else 'No')
            editable = row['platform_sku'] in writable_skus
            if reviewed and not editable:
                expected.pop('variantAttributeNames')
            if apply and editable and infer_empty and axes and errors:
                # Keep the inferred selection visible while individual values are corrected.
                row['visible']['variantAttributeNames'] = list(axes)
            if row['platform_sku'] in invalid_skus:
                continue
            if apply and editable and not common_error:
                row['visible'].update(expected)
                # A real image of this SKU is a valid visual swatch; never copy a sibling's image.
                if 'color' in axes and 'swatchImages' in props and not row['visible'].get('swatchImages'):
                    url = content.get(row['platform_sku'], {}).get('swatch_image') or row['visible'].get('mainImageUrl')
                    if url:
                        row['visible']['swatchImages'] = [dict(swatchVariantAttribute='color', swatchImageUrl=url)]
            elif not common_error and any(row['visible'].get(k) != v for k, v in expected.items()):
                issue(f"{row['source_sku']}：变体组字段不完整或不一致，请保存后重新校验", 'visible.variantGroupId',
                      sku=row['platform_sku'])
        # Only a published member of this same Walmart group establishes its routing.
        published = any(h['status'] == 'published' and h['row']['visible'].get('variantGroupId') == gid
                        for h in old.values())
        submission_mode = 'individual' if published else 'together'
        if any(latest.get(r['platform_sku'], {} if r['platform_sku'] in current_skus else old.get(r['platform_sku'], {})).get('status')
               in {'queued', 'processing', 'unknown'} for r in members):
            submission_mode = 'pending'
        # A terminal rejection belongs to one SKU. Its original group routing
        # stays fixed even when Walmart has yet to finish its siblings.
        retry_skus = [sku for sku in current_skus if sku in old
                      and old[sku]['row']['visible'].get('variantGroupId') == gid
                      and old[sku]['status'] in RETRYABLE_STATUSES
                      and latest.get(sku, old[sku]).get('status') in RETRYABLE_STATUSES]
        groups.append(dict(can_auto_match=can_match and bool(allowed) and len(parent_map) <= 1,
                           submission_mode=submission_mode, retry_skus=sorted(retry_skus), listing_id=lid, group_id=gid, axes=axes, allowed_axes=menu_axes, primary_sku=primary,
                           skus=[r['platform_sku'] for r in current], axis_editable_skus=sorted(writable_skus),
                           members=[dict(platform_sku=r['platform_sku'], source_sku=r['source_sku'],
                                         values={k:variant_value(r, k) for k in axes},
                                         primary=r['platform_sku']==primary, in_batch=r['platform_sku'] in current_skus)
                                    for r in members], errors=errors, warnings=warnings, manual=manual, spec_ready=bool(schemas.get(pt)), rule_mappings=rule_mappings, locked=locked))
    if apply:
        protected = ('platform_sku', 'source_sku', 'listing_id', 'identification', 'target_stock',
                     'extra', 'fulfillment_center_id', 'ca_lag_days')
        for before, after in zip(original, rows, strict=True):
            if (any(before.get(k) != after.get(k) for k in protected)
                    or any(before['visible'].get(k) != after['visible'].get(k) for k in
                           ('productName', 'brand', 'keyFeatures', 'shortDescription', 'longDescription',
                            'mainImageUrl', 'productSecondaryImageURL'))
                    or any(before.get('orderable', {}).get(k) != after.get('orderable', {}).get(k)
                           for k in set(before.get('orderable', {})) | set(after.get('orderable', {}))
                           if k != 'productTaxCode' or basis['store'].get('marketplace') != 'CA')):
                raise ValueError('多属性处理改变了子 SKU 身份、文案、图片、编码、价格或库存，未采用')
        original[:] = rows
    return groups


def context(db, rows, basis, version, *, account=None):
    from .walmart_publishing import cache_value, spec_account
    bound = account or spec_account(db, basis['store']['id'])
    schemas = {pt: cache_value(db, bound, 'spec', version, pt) if bound else None
               for pt in {r['product_type'] for r in rows}}
    ids = list(dict.fromkeys(item['listing_id'] for item in basis['items']))
    sources, history = {lid:{} for lid in ids}, {}
    for start in range(0,len(ids),400):
        chunk = ids[start:start+400]
        marks = ','.join('?' for _ in chunk)
        sources.update((r[0],json.loads(r[1])) for r in db.execute(
            f'SELECT id,data_json FROM current_listings WHERE id IN ({marks})', chunk))
        # Fetch each feed once, even when many requested families shared that feed.
        members = {}
        for item in db.execute(f'SELECT batch_id,listing_id FROM prelisting_items WHERE listing_id IN ({marks})',chunk):
            members.setdefault(item['batch_id'],set()).add(item['listing_id'])
        if not members:
            continue
        records = db.execute(f"""SELECT a.batch_id,a.rows_json,a.results_json FROM walmart_listing_attempts a
            WHERE a.store_id=? AND a.partner_id=? AND EXISTS (
                SELECT 1 FROM prelisting_items p WHERE p.batch_id=a.batch_id AND p.listing_id IN ({marks}))
            ORDER BY a.created_at,a.id""", (basis['store']['id'],bound['partner_id'] if bound else '',*chunk))
        for record in records:
            results = json.loads(record['results_json'])
            for row in json.loads(record['rows_json']):
                if row['listing_id'] in members.get(record['batch_id'], ()):
                    result = normalize_saved_result(results.get(row['platform_sku'], {}))
                    history[row['platform_sku']] = dict(row=row, status=result.get('status', 'unknown'))
    if bound:
        for pt in {h['row']['product_type'] for h in history.values()} - set(schemas):
            if pt:
                schemas[pt]=cache_value(db,bound,'spec',version,pt)
    taxonomy = cache_value(db, bound, 'taxonomy') if bound else None
    return dict(schemas=schemas, sources=sources, history=history,
                product_types={t['name'] for t in taxonomy} if taxonomy else None)


def synchronize(db, rows, basis, version, latest, *, apply=False, prepared=None):
    return plan(rows, basis, latest=latest, apply=apply, **(prepared or context(db, rows, basis, version)))


def submission_errors(groups, selected, latest, history):
    """Only shared routing conflicts and errors of selected SKUs block this feed."""
    chosen = set(selected)
    return list(dict.fromkeys(
        issue['message'] for group in groups if chosen.intersection(group['skus'])
        for issue in group['errors']
        if 'platform_sku' not in issue or issue['platform_sku'] in chosen))


def preserve_manual(updated, original):
    """Keep reviewed variation routing and values through AI generation."""
    from .listing_generation import PARENT_DIMENSIONS
    from .listing_source_attributes import blank_dimension
    refilled = {key for key in PARENT_DIMENSIONS if blank_dimension(original['visible'].get(key))
                and not blank_dimension(updated['visible'].get(key))}
    reviewed = [key for key in original.get('variant_reviewed_fields', []) if key not in refilled]
    if original.get('variant_reviewed_fields'):
        updated['variant_reviewed_fields'] = reviewed
    if not original.get('variant_manual'):
        return
    updated['variant_manual'] = True
    if 'color' in (original.get('variant_reviewed_fields') or []):
        if 'color' in (original.get('variant_values') or {}):
            updated.setdefault('variant_values', {})['color'] = copy.deepcopy(original['variant_values']['color'])
        else:
            updated.setdefault('variant_values', {}).pop('color', None)
    axes = original['visible'].get('variantAttributeNames') or []
    saved_axes = [k for k in axes if original['visible'].get(k) not in (None, '', [], {})] if isinstance(axes, list) else []
    for key in (*SYSTEM_FIELDS, *saved_axes, *reviewed):
        if key in refilled:
            continue
        if key in original['visible']:
            updated['visible'][key] = copy.deepcopy(original['visible'][key])
        else:
            updated['visible'].pop(key,None)

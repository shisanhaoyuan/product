"""Port digit-emperor-listing's managed-dimension rules to actual API schemas.

Only source attribute text is remapped; it is never a newly inferred product fact.
Local semantic ranking is the Skill's authorized non-AI fallback. No model call
or network operation runs inside a document save transaction.
"""
import copy
import re
from difflib import SequenceMatcher
from itertools import chain

CUSTOM = {'color', 'size', 'pattern', 'finish', 'theme', 'shape',
          'snaredrumsize', 'drumshellcolor', 'framecolor'}
FORBIDDEN = {'multipackquantity'}
DESCRIPTIVE_FIELDS = CUSTOM | {'weight', 'itemweight', 'style', 'material'}
COUNT_NAMES = {'numberofitems','numberofpacks','itempackagequantity','packagequantity',
               'multipackquantity','countperpack','packcount','packquantity','数量','包装数量','件数'}
SIGNALS = {
    'color': r'colour|color|black|white|red|blue|green|pink|grey|gray|brown|beige|gold',
    'size': r'size|height|width|length|diameter|small|medium|large|inch|feet|\bft\b|\bcm\b|\bmm\b|[0-9][.0-9]*["″]',
    'pattern': r'pattern|strip|floral|print|dot|check|plaid',
    'finish': r'finish|matte|gloss|polish|brushed|satin|texture',
    'theme': r'theme|christmas|halloween|holiday|animal|character',
    'shape': r'shape|round|square|rectang|oval|triangle|hexagon',
}
# Identity, commerce and prose are not variant dimensions.
EXCLUDED = {'sku', 'asin', 'ean', 'upc', 'gtin', 'brand', 'seller', 'sellername',
            'price', 'stock', 'quantity', 'inventory', 'description', 'title',
            'productname', 'manufacturer', 'modelnumber', 'partnumber', 'mpn', 'url', 'sourceurl',
            'category', 'categories', 'categorypath', 'breadcrumb', 'breadcrumbs', 'bestsellersrank',
            'customerreviews', 'customerrating', 'unspsccode', 'datefirstavailable'}


def name(value):
    from .listing_variants import token
    key = token(value)
    return {'colour': 'color', 'basecolor': 'color', 'colorname': 'color', 'colourname': 'color',
            'maincolor': 'color', 'maincolour': 'color', '颜色名称': 'color', '颜色分类': 'color', 'mainmaterial': 'material', '颜色': 'color',
            'sizename': 'size', '尺寸': 'size', '图案': 'pattern', '形状': 'shape',
            'finishtype': 'finish', '饰面': 'finish'}.get(key, key)


def text_value(value):
    from .listing_source_attributes import unwrap
    value = unwrap(value)
    if isinstance(value, list) and len(value) == 1:
        value = unwrap(value[0])
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value).strip()
        return text if text and text.casefold() not in {'n/a', 'unknown', 'none', 'null', '未采集', '未知', '待核验'} else None
    return None


_COLORS = re.compile(
    r'(?<!\w)(?:(?:light|dark|navy|sky|royal|forest|sage|wine|rose|matte)\s+)?'
    r'(?:black|white|red|blue|green|pink|yellow|purple|gray|grey|brown|beige|gold|silver|navy|'
    r'orange|walnut|oak|natural|cream|ivory|teal|tan|bronze|clear|espresso|charcoal|burgundy|off[- ]white|multi[- ]?color)(?!\w)', re.I)
_SEPARATOR = re.compile(r'\s*(?:[/+&、／,，-]|\band\b)\s*', re.I)
_ZH_COLORS = dict(zip('红白蓝黑绿黄橙紫粉灰棕金银', 'Red White Blue Black Green Yellow Orange Purple Pink Gray Brown Gold Silver'.split()))


def color_text(raw):
    """Read all components of a single child's explicit color attribute."""
    from .listing_source_attributes import unwrap
    raw = unwrap(raw)
    if isinstance(raw, list):
        values = [text_value(v) for v in raw]
        if not all(values):
            return None
        raw = ' / '.join(dict.fromkeys(values))
    text = text_value(raw)
    if not text:
        return None
    if re.fullmatch(r'[红白蓝黑绿黄橙紫粉灰棕金银]色?(?:\s*[/+&、／,，和拼-]?\s*[红白蓝黑绿黄橙紫粉灰棕金银]色?){0,3}', text):
        return ' / '.join(dict.fromkeys(_ZH_COLORS[c] for c in text if c in _ZH_COLORS))
    parts = _SEPARATOR.split(text)
    if len(parts) > 1 and all(_COLORS.fullmatch(part) for part in parts):
        return ' / '.join(dict.fromkeys(parts))
    return text


def title_color(title):
    if isinstance(title, str) and any(c in _ZH_COLORS for c in title):
        translated = color_text(title)
        if translated and translated != title and _COLORS.search(translated):
            return translated
    matches = list(_COLORS.finditer(str(title or '')))
    if not matches:
        return None
    # Explicit pairs are meaningful. "Black frame with White shade" is ambiguous.
    if len({m[0].casefold() for m in matches}) > 1 and not all(
            _SEPARATOR.fullmatch(m.string[m.end():n.start()]) for m,n in zip(matches, matches[1:])):
        return None
    return ' / '.join(dict.fromkeys(m[0].title() for m in matches))


def color_value(raw, shape):
    from .listing_variants import valid_attribute
    text = color_text(raw)
    if not text:
        return None
    parts = [part for part in _SEPARATOR.split(text) if part]
    if len(parts) > 1 and all(_COLORS.fullmatch(part) for part in parts):
        if shape.get('type') == 'array':
            values = [adapt(part, shape.get('items', {})) for part in parts]
            if None not in values and valid_attribute(shape, values):
                return values
        result = adapt(text, shape)
        if result is not None:
            return result
        enum = shape.get('items', shape).get('enum', [])
        if not enum:
            return None
        for label in enum:
            if isinstance(label, str) and color_text(label) and color_text(label).casefold() == text.casefold():
                return adapt(label, shape)
        for label in ('Multicolor', 'Multi-Color', 'Multi Color', 'Multi-coloured', 'Multicolour'):
            if (result := adapt(label, shape)) is not None:
                return result
        return None
    return adapt(text, shape)


def size_text(value):
    from .listing_generation import inch_copy
    return inch_copy(text_value(value))


def pack_count(attrs):
    """Use explicit pack counts, never stock, shelf counts, model numbers or titles."""
    found = set()
    for label, value in attrs.items():
        if name(label) not in COUNT_NAMES and name(label) != 'size':
            continue
        text = text_value(value)
        if not text:
            continue
        if name(label) in COUNT_NAMES:
            match = re.fullmatch(r'(?:pack\s+of\s*|set\s+of\s*)?(\d+)(?:\s*[- ]?\s*(?:packs?|pieces?|pcs|件套|件))?', text, re.I)
            matches = [match] if match else []
        else:
            # A size such as "5-Tier (2 Pack)" explicitly identifies a pack of
            # two; the shelf count or a dimension alone must never supply it.
            matches = re.finditer(r'(?<![\w.])(?:pack\s+of\s*|set\s+of\s*)(\d+)(?![\d.])|(?<![\w.])(\d+)\s*[- ]?\s*(?:packs?|pieces?|pcs|件套|件)(?!\w)', text, re.I)
        for match in matches:
            count = int(next(v for v in match.groups() if v is not None))
            if count > 0:
                found.add(count)
    return next(iter(found)) if len(found) == 1 else None


def quantity_colors(rows, content, shape):
    """Disambiguate equal observed colors: Brown / Brown**2, with explicit counts."""
    from .listing_variants import source_value, value_key
    if not custom_field('color', shape):
        return {}, {}
    colors = {r['platform_sku']: source_value(content.get(r['platform_sku'], {}), 'color', shape) for r in rows}
    counts = {r['platform_sku']: pack_count(content.get(r['platform_sku'], {}).get('attributes') or {}) for r in rows}
    result = copy.deepcopy(colors)
    used = {}
    for value in {value_key(c) for c in colors.values() if isinstance(c, str)}:
        skus = [sku for sku, color in colors.items() if isinstance(color, str) and value_key(color) == value]
        if len(skus) < 2 or any(counts[s] is None for s in skus) or len({counts[s] for s in skus}) < 2:
            continue
        for sku in skus:
            result[sku] = colors[sku] if counts[sku] == 1 else merge(colors[sku], str(counts[sku]))
            if adapt(result[sku], shape) is None:
                return {}, {}
            used[sku] = counts[sku]
    return (result, used) if used and all(isinstance(v, str) for v in result.values()) else ({}, {})


def custom_field(key, shape):
    # ERP free-text options do not imply that the API field accepts free text.
    if name(key) not in CUSTOM and name(shape.get('title', '')) not in CUSTOM:
        return False
    scalar = shape.get('items', {}) if shape.get('type') == 'array' else shape
    restricted = {'enum', 'const', '$ref', 'oneOf', 'anyOf', 'allOf', 'not', 'if', 'pattern'}
    return scalar.get('type') == 'string' and not restricted.intersection(shape) and not restricted.intersection(scalar)


def adapt(text, shape):
    from .listing_variants import valid_attribute
    value = text
    if shape.get('type') == 'array':
        converted = adapt(text, shape.get('items', {}))
        value = [converted] if converted is not None else None
    elif shape.get('type') in ('integer', 'number'):
        # Preserve descriptive units: never coerce "2 Pack" or "24 Inch" to a count.
        if not re.fullmatch(r'\d+(?:\.\d+)?', text):
            return None
        number = float(text)
        if shape['type'] == 'integer' and not number.is_integer():
            return None
        value = int(number) if shape['type'] == 'integer' else number
    elif 'enum' in shape:
        value = next((v for v in shape['enum'] if str(v).casefold() == text.casefold()), None)
    return value if value is not None and valid_attribute(shape, value) else None


def merge(base, extra):
    parts = [p for p in base.split('**') if p]
    for part in extra.split('**'):
        if part and part not in parts:
            parts.append(part)
    return '**'.join(parts)


def dimension_colors(rows, content, shape, editable):
    """Keep the primary or locked label; resolve actual collisions with that child's size."""
    from .listing_generation import inch_copy
    from .listing_source_attributes import product_dimension, physical_measurement
    from .listing_variants import value_key, variant_value
    if not custom_field('color', shape):
        return {}
    buckets, sizes = {}, {}
    for row in rows:
        sku = row['platform_sku']
        color = color_text(variant_value(row, 'color'))
        if not color:
            return {}
        buckets.setdefault(value_key(color), []).append(row)
        attrs = content.get(sku, {}).get('attributes') or {}
        size = product_dimension(attrs)
        if not size:
            measurements = [physical_measurement(attrs, 'assembledProduct' + field, ['in'])
                            for field in ('Length', 'Width', 'Height')]
            if all(measurements):
                size = ' x '.join(f"{m['measure']:.2f}".rstrip('0').rstrip('.') for m in measurements) + ' in'
        if not size:
            options = {text_value(v) for k, v in attrs.items() if name(k) == 'size' and text_value(v)}
            size = next(iter(options)) if len(options) == 1 else text_value(row['visible'].get('size'))
            if size and re.fullmatch(r'(?:pack of )?\d+\s*[- ]?(?:packs?|pcs|pieces?)', size, re.I):
                size = None
        if size:
            sizes[sku] = inch_copy(size)
    occupied, changes = set(buckets), {}
    for siblings in buckets.values():
        if len(siblings) < 2:
            continue
        ordered = sorted(siblings, key=lambda r: (editable(r), r['visible'].get('isPrimaryVariant') != 'Yes',
                                                   r['platform_sku'] in sizes, r['platform_sku']))
        observed = {value_key(sizes.get(r['platform_sku'])) for r in ordered}
        if len(observed) < 2:
            continue
        for row in ordered[1:]:
            sku = row['platform_sku']
            if not editable(row) or sku not in sizes:
                continue
            original = variant_value(row, 'color')
            base = color_text(original)
            candidate = adapt(merge(base, sizes[sku]), shape)
            if isinstance(original, list) and len(original) > 1:
                from .listing_variants import valid_attribute
                if not isinstance(original[-1], str):
                    continue
                extended = [*original[:-1], merge(original[-1], sizes[sku])]
                candidate = extended if valid_attribute(shape, extended) else None
            if candidate is not None and value_key(color_text(candidate)) not in occupied:
                changes[sku] = candidate
                occupied.add(value_key(color_text(candidate)))
    return changes


def distinguish_combinations(rows, axes, props, content, editable):
    """Plan suffixes for duplicate whole tuples; reserve original tuples before allocating any labels."""
    from .listing_variants import value_key

    buckets = {}
    for row in rows:
        combination = tuple(value_key(row['visible'][key]) for key in axes)
        buckets.setdefault(combination, []).append(row)
    occupied = set(buckets)
    changes = {}
    fields = sorted((k for k in axes if custom_field(k, props[k])), key=lambda k: name(k) != 'color')
    for combination, siblings in sorted(buckets.items()):
        if len(siblings) == 1:
            continue
        # Keep the locked member's label, then the primary's, then the first stable store SKU.
        def writable(row):
            return [key for key in fields if editable(row, key)]
        ordered = sorted(siblings, key=lambda r: (bool(writable(r)), r['visible'].get('isPrimaryVariant') != 'Yes', r['platform_sku']))
        # Use a distinguishing fact from this child before allocating a neutral variant label.
        facts = {}
        observed = {}
        for row in ordered:
            sku = row['platform_sku']
            attrs = content.get(sku, {}).get('attributes') or {}
            facts[sku] = {name(k): text_value(v) for k, v in attrs.items()
                          if name(k) in DESCRIPTIVE_FIELDS}
            for key, value in facts[sku].items():
                if value:
                    observed.setdefault(key, set()).add(value_key(value))
        for index, row in enumerate(ordered[1:], 2):
            sku = row['platform_sku']
            extra = [v for k, v in sorted(facts[sku].items()) if v and
                     len(observed[k]) > 1]
            for key in writable(row):
                base = text_value(row['visible'][key])
                if not base:
                    continue
                axis = axes.index(key)
                # At most one candidate per occupied tuple can collide, including natural labels like V02.
                labels = (f'V{n:02d}' for n in range(index, index + len(occupied) + 1))
                existing = {value_key(part) for part in base.split('**')}
                for suffix in chain(extra, labels):
                    parts = [part for part in suffix.split('**') if part and value_key(part) not in existing]
                    if not parts:
                        continue
                    candidate = adapt(merge(base, '**'.join(parts)), props[key])
                    if candidate is None:
                        # Later neutral labels have equal or greater length.
                        if suffix not in extra:
                            break
                        continue
                    result = combination[:axis] + (value_key(candidate),) + combination[axis + 1:]
                    if result not in occupied:
                        occupied.add(result)
                        changes[sku] = (key, candidate)
                        break
                if sku in changes:
                    break
            if sku not in changes:
                return {}
    return changes


def rank(source, values, candidates, props):
    text = ' '.join([source, *values]).casefold()
    evidence = []
    for key in candidates:
        label = name(key) if name(key) in CUSTOM else name(props[key].get('title', key))
        family = 'color' if label.endswith('color') else 'size' if label.endswith('size') else label
        hits = sorted(set(re.findall(SIGNALS.get(family, r'(?!)'), text)))
        overlap = SequenceMatcher(None, name(source), label).ratio()
        evidence.append(dict(target=key, signals=hits, name_similarity=overlap))
    evidence.sort(key=lambda e: (-len(e['signals']), -e['name_similarity'], e['target']))
    return evidence


def mapped_source(rows, content, allowed, props):
    """Propose complete group values, returning explicit user-rule provenance.

    Reserve all exact names before substituting any unsupported column. Map by
    platform SKU, never row order, and merge overflow into a selected custom field.
    Empty/missing/ambiguous columns cannot manufacture differences.
    """
    from .listing_variants import value_key
    from .listing_source_attributes import PRODUCT_DIMENSIONS, product_dimension
    by_sku = {}
    measured = {}
    for row in rows:
        attrs = content.get(row['platform_sku'], {}).get('attributes') or {}
        columns = {}
        physical = product_dimension(attrs) if 'size' in allowed else None
        if physical and adapt(physical, props['size']) is not None:
            measured[row['platform_sku']] = physical
        for label, value in attrs.items() if isinstance(attrs, dict) else []:
            key = name(label)
            text = color_text(value) if key == 'color' else size_text(value) if key == 'size' else text_value(value)
            if key in PRODUCT_DIMENSIONS:
                continue
            if not key or not text or key in EXCLUDED or re.search(r'sku|asin|ean|upc|gtin|identifier|url|price|inventory|stock|brand|seller', key):
                continue
            # 常规详情不能因数值不同就被当成变体轴，例如排名、安装说明或抽屉数量。
            exact = any(name(a) == key or name(props[a].get('title', '')) == key for a in allowed)
            if not exact and key not in DESCRIPTIVE_FIELDS | COUNT_NAMES:
                continue
            if key in columns and columns[key]['value'] != text:
                columns[key] = dict(label=label, value=None)
            else:
                columns[key] = dict(label=label, value=text)
        if row['platform_sku'] in measured:
            columns['size'] = dict(label='Product Dimensions', value=physical)
        by_sku[row['platform_sku']] = columns
    common = set.intersection(*(set(v) for v in by_sku.values())) if by_sku else set()
    columns = {}
    for key in sorted(common):
        values = {sku: cols[key]['value'] for sku, cols in by_sku.items()}
        if all(v is not None for v in values.values()):
            columns[key] = dict(label=next(iter(by_sku.values()))[key]['label'], values=values,
                                varying=len({value_key(v) for v in values.values()}) > 1)
    eligible = [k for k in allowed if name(k) not in FORBIDDEN]
    mappings, targets, pending = [], {}, []

    def assign(source, target, method, evidence=None):
        column = columns[source]
        mapper = color_value if target == 'color' and source == 'color' else adapt
        values = {sku: mapper(v, props[target]) for sku, v in column['values'].items()}
        if any(v is None for v in values.values()):
            return False
        targets[target] = values
        measured_size = target == 'size' and source == 'size' and bool(measured)
        mappings.append(dict(source=('Product Dimensions / Size' if len(measured) < len(rows) else 'Product Dimensions')
                             if measured_size else column['label'], target=target, method=method,
                             source_values=column['values'], values=values,
                             reason='同一子 SKU 有明确单位的商品尺寸换算为英寸；缺少实测尺寸时沿用该子项规格' if measured_size else '来源同名属性' if method == 'exact' else '按 Skill 使用本地语义近似匹配；保留来源原值，非 AI 评分',
                             local_evidence=evidence or []))
        return True

    # Same-name fields win, including a constant Color used by the merge fallback.
    for key, column in columns.items():
        exact = [a for a in eligible if name(a) == key or name(props[a].get('title', '')) == key]
        if len(exact) == 1 and exact[0] not in targets and assign(key, exact[0], 'exact'):
            continue
        if column['varying']:
            pending.append(key)
    if 'color' in eligible and 'color' not in targets:
        existing_colors = {row['platform_sku']: row.get('visible', {}).get('color') for row in rows}
        if all(isinstance(value, str) and adapt(value, props['color']) is not None
               for value in existing_colors.values()):
            targets['color'] = existing_colors
    if not targets and not pending:
        # Identical size/weight can still supply a factual base for an allowed
        # custom label when the category exposes neither source column by name.
        pending = [key for key in columns if key in DESCRIPTIVE_FIELDS]
    # The user explicitly wants pack differences in Color even if another custom
    # field could hold them. Keep the single pack's observed color unchanged.
    colors, counts = quantity_colors(rows, content, props.get('color', {})) if 'color' in eligible else ({}, {})
    if colors:
        targets['color'] = colors
        mappings.append(dict(source='Color + pack quantity', target='color', method='user_rule_color_pack_quantity',
            source_values={sku: content.get(sku, {}).get('attributes') or {} for sku in colors}, values=colors,
            reason='用户规则：同色不同件数，单件保留原颜色，多件以 **件数 区分；数量来自同一子商品', local_evidence=[]))
        if len({value_key(v) for v in colors.values()}) == len(rows):
            pending = []  # Already distinct: don't append unrelated dimensions.
    overflow = []
    for source in pending:
        candidates = [k for k in eligible if k not in targets and custom_field(k, props[k])
                      and (name(k) != 'color' or name(source) == 'color')
                      and all(adapt(v, props[k]) is not None for v in columns[source]['values'].values())]
        ranking = rank(columns[source]['label'], list(columns[source]['values'].values()), candidates, props)
        if ranking:
            assign(source, ranking[0]['target'], 'user_authorized_custom_fallback', ranking)
        else:
            overflow.append(source)
    distinct_colors = 'color' in targets and len({value_key(v) for v in targets['color'].values()}) == len(rows)
    # Keep the selected primary's color as the group's pure base value. When no
    # primary is marked yet, mirror the planner's stable lowest-SKU fallback.
    # Child variants may extend that base with facts from their own source row.
    primary_rows = [row for row in rows if row.get('visible', {}).get('isPrimaryVariant') == 'Yes']
    primary_sku = primary_rows[0].get('platform_sku') if primary_rows else None
    if primary_sku is None and rows:
        primary_sku = min(rows, key=lambda row: row.get('platform_sku', '') or '').get('platform_sku')
    for source in overflow:
        # 已有真实颜色且可独立区分整组时，无需再往颜色拼接重量等非颜色事实。
        if source in {'weight', 'itemweight'} and distinct_colors:
            continue
        candidates = sorted((k for k in targets if custom_field(k, props[k]) and not (k == 'size' and measured)), key=lambda k: (name(k) != 'color', k))
        for target in candidates:
            combined = {}
            for sku, base in targets[target].items():
                if isinstance(base, list):
                    base = base[0] if len(base) == 1 else None
                if target == 'color' and sku == primary_sku:
                    # The main product contributes its color as the shared
                    # starting point; do not copy a child's size/weight rules
                    # back onto the parent color.
                    combined[sku] = base if isinstance(base, str) else None
                else:
                    combined[sku] = adapt(merge(base, columns[source]['values'][sku]), props[target]) if isinstance(base, str) else None
            if all(v is not None for v in combined.values()):
                targets[target] = combined
                mappings.append(dict(source=columns[source]['label'], target=target, method='combined_into_existing',
                                     reason='按 Skill 使用 ** 合并同一子 SKU 的来源属性，优先 Color',
                                     source_values=columns[source]['values'], values=combined, local_evidence=[]))
                break
    proposed = copy.deepcopy(rows)
    for row in proposed:
        for key, values in targets.items():
            row['visible'][key] = values[row['platform_sku']]
    return proposed, mappings

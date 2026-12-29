"""Read a child's retained source dimensions without inheriting sibling facts."""
import copy
import re
from html import unescape


# 商品实物尺寸的来源标签；包装和发货尺寸不能作为变体尺寸。
_PRODUCT_LABELS = {'itemdimensions', 'productdimensions', 'overallproductdimensions',
                   'overallproductdimension', 'assembleddimensions', '商品尺寸', '产品尺寸'}
_DIMENSION_ORDER = {prefix + suffix: order
                    for prefix in _PRODUCT_LABELS
                    for suffix, order in (('lxwxh', 'lwh'), ('dxwxh', 'dwh'),
                                          ('lengthwidthheight', 'lwh'), ('depthwidthheight', 'dwh'))}
PRODUCT_DIMENSIONS = _PRODUCT_LABELS | _DIMENSION_ORDER.keys()

_LENGTH_UNITS = {
    'cm': ('cm', 'centimetre', 'centimeter', 'centimetres', 'centimeters', '厘米'),
    'mm': ('mm', 'millimetre', 'millimeter', 'millimetres', 'millimeters', '毫米'),
    'm': ('m', 'metre', 'meter', 'metres', 'meters', '米'),
    'in': ('in', 'in.', 'inch', 'inches', '"', '″', '英寸'),
    'ft': ('ft', 'feet', 'foot', '英尺'),
}
_UNIT = {alias: unit for unit, aliases in _LENGTH_UNITS.items() for alias in aliases}


def length_unit(value):
    return _UNIT.get(str(value).strip().casefold())


_UNIT_PATTERN = '|'.join(re.escape(u) for u in sorted(_UNIT, key=len, reverse=True))
_MEASURE = re.compile(rf'(\d+(?:\.\d+)?)\s*([dlwh])?\s*({_UNIT_PATTERN})?\s*([dlwh])?', re.I)
_PRODUCT_WEIGHT = {'itemweight', 'productweight', '商品重量', '产品重量'}
_WEIGHT_LABELS = _PRODUCT_WEIGHT | {'netweight', '净重', 'assembledproductweight'}
_DIMENSION_AXES = {prefix + axis: axis[0] for prefix in ('item', 'product', 'assembledproduct')
                   for axis in ('length', 'width', 'height', 'depth')}


def blank_dimension(value):
    if isinstance(value, dict):
        value = value.get('measure', value.get('value'))
    return value in (None, '', [], {}, 0) or (isinstance(value, str) and
            value.strip().casefold() in ('', '0', '0.0', 'n/a', 'unknown', 'none', 'null', '未采集', '未知'))


def weight_sources(facts):
    """Prefer the SKU's explicit product weight over net and legacy assembled values."""
    from .listing_content import description_sections
    from .listing_variant_rules import name
    fallback = []
    for ref in ('content.attributes', 'detail.attributes'):
        attrs = facts.get(ref)
        if not isinstance(attrs, dict):
            continue
        yield ref, {k: v for k, v in attrs.items() if name(k) in _PRODUCT_WEIGHT}
        fallback.append((ref, attrs))
    source = facts.get('content.copy') or {}
    for ref, raw in (('content.copy.description', source.get('description')),
                     ('content.copy.features', source.get('features')),
                     ('detail.description', facts.get('detail.description'))):
        if isinstance(raw, list):
            raw = '\n'.join(s for s in raw if isinstance(s, str))
        if not isinstance(raw, str) or not raw:
            continue
        for lines in description_sections(raw).values():
            for line in lines:
                label, sep, value = line.replace('：', ':').partition(':')
                if sep and name(label) in _WEIGHT_LABELS:
                    record = (ref, {label: value.strip().rstrip('.。')})
                    if name(label) in _PRODUCT_WEIGHT:
                        yield record
                    else:
                        fallback.append(record)
    yield from fallback


def physical_measurement(attrs, key, units, *, step=None, allow_pair=False):
    """完整三维规格优先于单轴；不取包装尺寸，不猜测单位。"""
    from .listing_variant_rules import name, text_value
    from .listing_generation import converted
    axes = {'assembledProductLength': 'l', 'assembledProductDepth': 'd',
            'assembledProductWidth': 'w', 'assembledProductHeight': 'h', 'assembledProductWeight': 'weight'}
    axis = axes.get(key)
    if not axis or not isinstance(attrs, dict):
        return None
    candidates = []
    direct = {**_DIMENSION_AXES, **dict.fromkeys(_WEIGHT_LABELS, 'weight')}
    alternate = {'l': 'd', 'd': 'l'}.get(axis)
    for label, raw in attrs.items():
        label = name(label)
        if label in direct:
            raw = unwrap(raw)
            if isinstance(raw, list) and len(raw) == 1:
                raw = unwrap(raw[0])
            if isinstance(raw, dict):
                raw = f"{raw.get('measure', raw.get('value'))} {raw.get('unit', '')}".strip()
        text = text_value(raw)
        if not text:
            continue
        text = unescape(text).strip()
        if label in PRODUCT_DIMENSIONS and ';' in text:
            dimensions, _, weight = text.partition(';')
            if axis == 'weight' and product_dimension({label: dimensions}):
                label, text = 'netweight', weight.strip()
            elif axis != 'weight' and re.fullmatch(
                    r'\s*\d+(?:\.\d+)?\s*(?:pounds?|lbs?|kilograms?|kg|grams?|g|ounces?|oz)\s*', weight, re.I):
                text = dimensions.strip()
        if label in direct and direct[label] in (axis, alternate):
            if axis == 'weight':
                match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(pounds?|lbs?|kilograms?|kg|grams?|g|ounces?|oz|磅|公斤|千克|克)', text, re.I)
                if match:
                    unit = match[2].lower()
                    unit = ('lb' if unit.startswith(('pound', 'lb', '磅')) else
                            'kg' if unit.startswith(('kilo', 'kg', '公斤', '千克')) else
                            'oz' if unit.startswith(('ounce', 'oz')) else 'g')
                    priority = 0 if label in _PRODUCT_WEIGHT else 2 if label == 'assembledproductweight' else 1
                    candidates.append((priority, match[1], unit))
            else:
                match = _MEASURE.fullmatch(text)
                if match and match[3]:
                    labels = {v.casefold() for v in (match[2], match[4]) if v}
                    if not labels or labels == {direct[label]}:
                        candidates.append((4 if direct[label] == axis else 7, match[1], _UNIT[match[3].lower()]))
        is_size = label == 'size'
        if axis == 'weight' or (label not in PRODUCT_DIMENSIONS and not is_size):
            continue
        parts = re.split(r'\s*[x×✕]\s*', text.casefold())
        matches = [_MEASURE.fullmatch(part) for part in parts]
        pair = allow_pair and len(parts) == 2 and not is_size
        if (len(parts) != 3 and not pair) or not all(matches):
            continue
        explicit_units = {_UNIT[m[3]] for m in matches if m[3]}
        if len(explicit_units) != 1:
            continue
        unit = next(iter(explicit_units))
        if any(m[2] and m[4] and m[2] != m[4] for m in matches):
            continue
        stated = [(m[2] or m[4] or '') for m in matches]
        order = _DIMENSION_ORDER.get(label)
        # Amazon often supplies only "75 x 25 x 15 inches". Keep source order,
        # including when a separate Item Depth happens to equal the height.
        implicit = not order and not all(stated)
        if pair and implicit:
            order = 'dw' if 'd' in stated else 'lw'
        elif implicit:
            order = 'dwh' if 'd' in stated else 'lwh'
        labels = stated if all(stated) else list(order or '')
        if pair:
            if len(set(labels)) != 2 or not set(labels) <= set('ldwh') or {'l', 'd'} <= set(labels):
                continue
        elif set(labels) not in ({'l', 'w', 'h'}, {'d', 'w', 'h'}):
            continue
        if any(stated[i] and stated[i] != v for i, v in enumerate(labels)):
            continue
        priority = 5 if is_size else (2 if implicit else 0)
        if axis in labels:
            candidates.append((priority, matches[labels.index(axis)][1], unit))
        elif alternate in labels:
            candidates.append((priority + 1, matches[labels.index(alternate)][1], unit))
    priority = min((rank for rank, _, _ in candidates), default=None)
    for unit in units:
        values = {converted(number, source_unit, unit, axis == 'weight', step)
                  for rank, number, source_unit in candidates if rank == priority}
        values.discard(None)
        if len(values) == 1:
            return dict(measure=next(iter(values)), unit=unit)
    return None


def dimension_sources(facts, key):
    """Use product data first, then Size, then a single Length/Depth alias."""
    from .listing_variant_rules import name
    sizes, aliases = [], []
    alternate = {'assembledProductLength': {'itemdepth', 'productdepth'},
                 'assembledProductDepth': {'itemlength', 'productlength'}}.get(key, set())
    verified = facts.get('verified_source') or {}
    for ref, attrs in (('content.attributes', facts.get('content.attributes')),
                       ('detail.attributes', facts.get('detail.attributes')),
                       ('verified_source.raw_attributes', verified.get('raw_attributes'))):
        if not isinstance(attrs, dict):
            continue
        primary = {}
        for label, value in attrs.items():
            token = name(label)
            if token == 'size':
                sizes.append((ref, {label: value}))
            elif token in alternate:
                aliases.append((ref, {label: value}))
            else:
                primary[label] = value
        yield ref, primary
    source = facts.get('content.copy') or {}
    for ref, raw in (('content.copy.description', source.get('description')),
                     ('detail.description', facts.get('detail.description')),
                     ('content.copy.features', source.get('features'))):
        if isinstance(raw, list):
            raw = '\n'.join(s for s in raw if isinstance(s, str))
        if not isinstance(raw, str) or not raw:
            continue
        for label, spec in described_dimensions(raw):
            if label == 'size':
                sizes.append((ref, {label: spec}))
            else:
                yield ref, {label: spec}
    yield from sizes
    yield from aliases


def described_dimensions(description):
    """Allow explicitly labelled product dimensions in the original source copy."""
    from .listing_content import description_sections
    from .listing_variant_rules import name
    for lines in description_sections(description or '').values():
        for line in lines:
            label, sep, value = line.replace('：', ':').partition(':')
            label = name(label)
            if sep and (label in PRODUCT_DIMENSIONS or label in _DIMENSION_AXES or label == 'size') and value.strip():
                yield label, value.strip().rstrip('.。')


def product_dimension(attrs):
    """只解析完整的两维或三维商品尺寸，保留来源顺序和小数，排除混合单位和矛盾记录。"""
    from .listing_variant_rules import name, text_value
    if not isinstance(attrs, dict):
        return None
    found = set()
    for label, raw in attrs.items():
        if name(label) not in PRODUCT_DIMENSIONS:
            continue
        text = text_value(raw)
        if not text:
            continue
        parts = re.split(r'\s*[x×✕]\s*', text.casefold())
        matches = [_MEASURE.fullmatch(part) for part in parts]
        if len(parts) not in (2, 3) or not all(matches):
            return None
        units = {_UNIT[m[3]] for m in matches if m[3]}
        if len(units) > 1 or any(m[2] and m[4] for m in matches):
            return None
        found.add((' x '.join(m[1] for m in matches), next(iter(units), '')))
    if len(found) != 1:
        return None
    dimensions, unit = next(iter(found))
    if not unit:
        return dimensions
    from .listing_generation import converted
    values = [converted(v, unit, 'in', step='.01') for v in dimensions.split(' x ')]
    if None in values:
        return None
    return ' x '.join(f'{v:.2f}'.rstrip('0').rstrip('.') for v in values) + ' in'


def unwrap(value):
    while isinstance(value, dict) and len(value) == 1 and next(iter(value)) in {'variant_value', 'val', 'value'}:
        value = next(iter(value.values()))
    return value


def attributes(child):
    from .listing_variant_rules import name, COUNT_NAMES
    result, seen = {}, set()
    facts = child.get('source_facts') or {}
    sources = [child.get('attributes') or {}, facts.get('raw_attributes') or {},
               (facts.get('copy') or {}).get('raw_attributes') or {}]
    dimensions = _DIMENSION_AXES.keys() | {'color','size','pattern','finish','theme','shape','material','style',
                  'framecolor','bedsize','sizedescriptor','snaredrumsize','drumshellcolor',
                  'cabinetcolor','cabinetmaterial'} | COUNT_NAMES | PRODUCT_DIMENSIONS | _WEIGHT_LABELS
    for index, source in enumerate(sources):
        layer_keys = set()
        for label, value in source.items() if isinstance(source, dict) else []:
            key = name(label)
            value = unwrap(value)
            if key in seen or index and key not in dimensions:
                continue
            if value in (None, '', [], {}) or (key in _DIMENSION_AXES and blank_dimension(value)):
                continue
            result[label] = copy.deepcopy(value)
            layer_keys.add(key)
        seen.update(layer_keys)
    return result


def contents(basis, sources):
    """Frozen content wins; fill gaps only from the uniquely matched current child."""
    result = {}
    for item in basis['items']:
        source = sources.get(item['listing_id']) or {}
        for variant in item['variants']:
            content = copy.deepcopy(variant.get('content') or {})
            candidates = [v for v in source.get('variants') or [source]
                          if isinstance(v, dict) and v.get('sku') == variant.get('sku')]
            own = candidates[0] if len(candidates) == 1 else {}
            if variant.get('asin') and own.get('asin') != variant['asin']:
                own = {}
            frozen = attributes({'attributes': content.get('attributes') or {}})
            # Reuse the same canonical-key priority rules for current raw evidence.
            content['attributes'] = attributes({'attributes': frozen, 'source_facts': {'raw_attributes': attributes(own)}})
            if not content.get('variant_evidence') and own:
                content['variant_evidence'] = (own.get('source_facts') or {}).get('variant_evidence') or {}
            result[variant['platform_sku']] = content
    return result

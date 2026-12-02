"""Read a child's retained source dimensions without inheriting sibling facts."""
import copy
import re


# 商品实物尺寸的来源标签；包装和发货尺寸不能作为变体尺寸。
PRODUCT_DIMENSIONS = {'productdimensions', 'itemdimensions', 'overallproductdimensions',
                      '商品尺寸', '产品尺寸', 'itemdimensionslxwxh', 'productdimensionslxwxh'}

_LENGTH_UNITS = {
    'cm': ('cm', 'centimetre', 'centimeter', 'centimetres', 'centimeters', '厘米'),
    'mm': ('mm', 'millimetre', 'millimeter', 'millimetres', 'millimeters', '毫米'),
    'm': ('m', 'metre', 'meter', 'metres', 'meters', '米'),
    'in': ('in', 'in.', 'inch', 'inches', '"', '″', '英寸'),
    'ft': ('ft', 'feet', 'foot', '英尺'),
}
_UNIT = {alias: unit for unit, aliases in _LENGTH_UNITS.items() for alias in aliases}
_UNIT_PATTERN = '|'.join(re.escape(u) for u in sorted(_UNIT, key=len, reverse=True))
_MEASURE = re.compile(rf'(\d+(?:\.\d+)?)\s*([dlwh])?\s*({_UNIT_PATTERN})?\s*([dlwh])?', re.I)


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
    return next(iter(found))[0] if len(found) == 1 else None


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
    dimensions = {'color','size','pattern','finish','theme','shape','material','style',
                  'framecolor','bedsize','sizedescriptor','snaredrumsize','drumshellcolor'} | COUNT_NAMES | PRODUCT_DIMENSIONS
    for index, source in enumerate(sources):
        layer_keys = set()
        for label, value in source.items() if isinstance(source, dict) else []:
            key = name(label)
            value = unwrap(value)
            if key in seen or index and key not in dimensions:
                continue
            if value in (None, '', [], {}):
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
            result[variant['platform_sku']] = content
    return result

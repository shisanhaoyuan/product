"""Match explicit facts for this SKU to the selected product type's optional fields."""
import re
from collections import defaultdict
from decimal import Decimal

from .listing_content import FORBIDDEN
from .listing_copy_safety import PROMOTION, copy_text, unsafe_copy
from .listing_source_attributes import length_unit, unwrap
from .listing_titles import brand_pattern, replace_brand
from .listing_variant_rules import adapt, name
from .listing_variants import token, valid_attribute, value_key
from .walmart_listing_schema import LABELS

# Different spellings of the same fact, not a list of allowed category fields.
ALIASES = {
    'material': ('Material Type', 'Materials', '材质', '材料'),
    'frameMaterial': ('Frame Material Type',),
    'style': ('Style Name', '款式'),
    'homeDecorStyle': ('Decor Style',),
    'bedPillowSize': ('Pillow Size',),
    'fillMaterial': ('Filling Material', 'Fill Material Type'),
    'fabricContent': ('Fabric Composition', 'Fiber Content', 'Fabric Type'),
    'fabricCareInstructions': ('Care Instructions', 'Product Care Instructions'),
    'cleaningCareAndMaintenance': ('Product Care Instructions',),
    'features': ('Special Feature', 'Special Features', 'Additional Features'),
    'items_included': ('Included Components',),
    'recommendedRooms': ('Room Type',),
    'pieceCount': ('Number of Pieces',),
    'count': ('Total Count',),
}
PLACEHOLDER = re.compile(
    r'[-–—/?]+|n/?a|none|null|unknown|unspecified|not (?:specified|provided|available|applicable)|'
    r'请选择|未提供|未采集|未知|暂无|待核验|不适用', re.I)
# These are controlled by dedicated editors, business rules or compliance checks.
RESERVED = re.compile(
    r'identifier|brand|manufacturer|price|pricing|inventory|shipping|fulfillment|warranty|'
    r'license|certificate|certification|warning|disclosure|battery|chemical|pesticide|aerosol|'
    r'image|url|variant|taxcode|condition|keywords|^model|^productid|^hscode|^sku|^netcontent|'
    r'prop65|nrtl|exempt|gtin|^upc|^ean|partnumber|^mpn|^asin|^origin|^safety|^hazard|'
    r'documentreference|accreditation|externalproductid|^msrp|^stock|^staterestrictions|^ispreorder|'
    r'^multipackquantity|^additionalproductattributes|^specproducttype|^countryoforigin')


def attribute_name(label):
    # Variant matching treats these as base colors; here the category is a separate field.
    if token(label) in ('颜色分类', 'colourcategory'):
        return 'colorcategory'
    return name(label)


def source_pairs(facts):
    verified = facts.get('verified_source')
    verified = verified if isinstance(verified, dict) else {}
    saved_copy = verified.get('copy')
    if facts.get('detail.mainMaterial'):
        yield 'Material', facts['detail.mainMaterial'], 'detail.mainMaterial'
    for root, attrs in (
        ('content.attributes', facts.get('content.attributes')),
        ('detail.attributes', facts.get('detail.attributes')),
        ('verified_source.raw_attributes', verified.get('raw_attributes')),
        ('verified_source.copy.raw_attributes', saved_copy.get('raw_attributes') if isinstance(saved_copy, dict) else None),
    ):
        if isinstance(attrs, dict):
            for label, value in attrs.items():
                yield label, value, f'{root}.{label}'
    attributes = facts.get('detail.ProductAttributeList')
    for i, attr in enumerate(attributes if isinstance(attributes, list) else []):
        if isinstance(attr, dict):
            yield (attr.get('AttributeNameEn') or attr.get('AttributeName'),
                   attr.get('AttributeValue'), f'detail.ProductAttributeList.{i}.AttributeValue')
    # Manufacturer Name follows a dedicated rule, never a narrative mention.
    original = facts.get('content.copy')
    original = original if isinstance(original, dict) else {}
    for root, raw in (('content.copy.description', original.get('description')),
                      ('content.copy.features', original.get('features')),
                      ('detail.description', facts.get('detail.description')),
                      ('detail.characteristics', facts.get('detail.characteristics'))):
        for i, part in enumerate(raw if isinstance(raw, list) else [raw]):
            if not isinstance(part, str):
                continue
            ref = root + (f'.{i}' if isinstance(raw, list) else '')
            for line in copy_text(part).splitlines():
                match = re.fullmatch(r'([^:：]{1,70})[:：]\s*([^:：]{1,250})', line)
                if match and not manufacturer_field(match[1], {}):
                    yield match[1], match[2].strip(), ref


def source_index(facts):
    index = defaultdict(list)
    for label, raw, ref in source_pairs(facts):
        raw = unwrap(raw)
        if isinstance(label, str) and attribute_name(label) and raw not in (None, '', [], {}):
            index[attribute_name(label)].append((raw, ref))
    return index


def fabric_content(raw):
    """A fiber percentage must be explicit; 'Cotton' alone is not 100% cotton."""
    result = []
    total = Decimal(0)
    for item in raw if isinstance(raw, list) else [raw]:
        if isinstance(item, dict):
            if set(item) != {'materialPercentage', 'materialName'}:
                return None
            item = f"{item['materialPercentage']}% {item['materialName']}"
        for part in re.split(r'[,;/]', str(item)):
            match = re.fullmatch(r'\s*(\d{1,3}(?:\.\d{1,3})?)\s*%\s*([A-Za-z][A-Za-z -]*)', part)
            if not match or Decimal(match[1]) <= 0:
                return None
            total += Decimal(match[1])
            result.append(dict(materialName=match[2].strip(), materialPercentage=float(match[1])))
    return result if total == 100 else None


def converted_attribute(key, raw, shape):
    from .listing_generation import inch_copy, inch_value
    from .listing_numbers import numeric_value

    def checked(value):
        try:
            value = numeric_value(key, value, shape)
        except ValueError:
            return None
        return value if valid_attribute(shape, value) else None

    if key == 'fabricContent' and isinstance(shape.get('items'), dict) and shape['items'].get('type') == 'object':
        value = fabric_content(raw)
        return checked(value) if value else None
    if shape.get('type') == 'array':
        if not isinstance(shape.get('items'), dict):
            return None
        items = raw if isinstance(raw, list) else [raw]
        values = [converted_attribute(key, unwrap(v), shape['items']) for v in items]
        return values if None not in values and valid_attribute(shape, values) else None
    if isinstance(raw, list):
        return converted_attribute(key, unwrap(raw[0]), shape) if len(raw) == 1 else None
    props = shape.get('properties', {})
    if isinstance(raw, str) and 'measure' in props and 'unit' in props:
        match = re.fullmatch(r'\s*(\d{1,12}(?:\.\d{1,8})?)\s*([^\d\s]+)\s*', raw)
        if not match:
            return None
        unit = match[2]
        for option in props['unit'].get('enum', []):
            if isinstance(option, str) and (option.casefold() == unit.casefold() or
                    length_unit(unit) and length_unit(unit) == length_unit(option)):
                unit = option
                break
        raw = dict(measure=float(match[1]), unit=unit)
    if isinstance(raw, dict):
        if set(raw) != {'measure', 'unit'} or not raw.keys() <= props.keys():
            return None
        return checked(inch_value(shape, raw))
    if not isinstance(raw, (str, int, float, bool)):
        return None
    text = ' '.join(str(raw).split())
    if not text or PLACEHOLDER.fullmatch(text) or len(text) > 500:
        return None
    if shape.get('type') in ('integer', 'number'):
        if not re.fullmatch(r'-?\d{1,15}(?:\.\d{1,12})?', text):
            return None
        number = Decimal(text)
        value = int(number) if number == int(number) else float(number)
        return checked(value) if Decimal(str(value)) == number else None
    if shape.get('type') == 'boolean':
        return {'yes': True, 'true': True, 'no': False, 'false': False}.get(text.casefold())
    if isinstance(raw, bool):
        text = 'Yes' if raw else 'No'
    return adapt(inch_copy(text), shape)


def optional_value(key, shape, index, brands):
    labels = (key, shape.get('title'), LABELS.get(key), *ALIASES.get(key, ()))
    matches = []
    for label in dict.fromkeys(attribute_name(label) for label in labels if label):
        for raw, ref in index.get(label, ()):
            text = str(raw)
            if (unsafe_copy(raw) or PROMOTION.search(text) or FORBIDDEN.search(text)
                    or '<' in text or '>' in text or any(
                        re.search(brand_pattern(b), text, re.I) for b in brands if b)):
                return None, []
            value = converted_attribute(key, raw, shape)
            if value is None:
                return None, []
            matches.append((value, ref))
    if len({value_key(value) for value, _ in matches}) != 1:
        return None, []
    return matches[0][0], [ref for _, ref in matches]


def descriptive_field(section, key, shape):
    # CA keeps Additional Features alongside commercial fields, outside Visible.
    if section == 'orderable':
        return token(key) in ('features', 'additionalfeatures')
    return not (manufacturer_field(key, shape) or RESERVED.search(token(key)) or RESERVED.search(token(shape.get('title', ''))))


MATERIALS = {
    '不锈钢': 'Stainless Steel', '实木': 'Solid Wood', '人造木': 'Engineered Wood',
    '木质': 'Wood', '木制': 'Wood', '木材': 'Wood', '金属': 'Metal', '铝合金': 'Aluminum Alloy',
    '铝制': 'Aluminum', '钢制': 'Steel', '塑料': 'Plastic', '聚酯纤维': 'Polyester',
    '涤纶': 'Polyester', '棉质': 'Cotton', '纯棉': 'Cotton', '亚麻': 'Linen', '竹制': 'Bamboo',
    '玻璃': 'Glass', '皮革': 'Leather', '人造革': 'Faux Leather', '亚克力': 'Acrylic',
    'wooden': 'Wood', 'aluminium': 'Aluminum', 'mdf': 'MDF', 'pvc': 'PVC', 'abs': 'ABS',
    'pu leather': 'PU Leather', 'polyethylene terephthalate': 'PET',
}
MATERIAL_PATTERN = re.compile(
    '|'.join(k for k in MATERIALS if not k.isascii()) +
    r'|(?<![a-z0-9])(?:stainless steel|carbon steel|alloy steel|powder[ -]coated steel|solid wood|'
    r'engineered wood|rubberwood|hardwood|plywood|particle ?board|bamboo|rattan|wicker|wooden|wood|'
    r'alumin[i]?um alloy|alumin[i]?um|steel|iron|copper|brass|metal|tempered glass|glass|ceramic|'
    r'porcelain|silicone|rubber|polyester|cotton|linen|velvet|canvas|nylon|wool|fabric|microfiber|'
    r'polypropylene|polyethylene terephthalate|polyethylene|polycarbonate|polyurethane|plastic|'
    r'mdf|pvc|abs|acrylic|faux leather|pu leather|genuine leather|leather|memory foam|foam|resin)'
    r'(?![a-z0-9])', re.I)


def manufacturer_field(key, shape):
    return any(token(label) in {'manufacturer', 'manufacturername', '制造商', '制造商名称'}
               for label in (key, shape.get('title', '')))


def manufacturer_values(row, spec, brands):
    """Only use the selected Walmart product type, never supplier or generated copy."""
    excluded = [*brands, row['visible'].get('brand')]
    for section in ('visible', 'orderable'):
        for key, shape in spec[section].get('properties', {}).items():
            if not manufacturer_field(key, shape):
                continue
            text = replace_brand(row['product_type'], excluded, '')
            text = ' '.join(text.split()).strip(' -/&,')
            value = None
            if (text and not PLACEHOLDER.fullmatch(text) and re.search(r'[^\W\d_]', text)
                    and replace_brand(text, excluded, '') == text):
                value = adapt(text, shape)
            yield section, key, value


def fill_manufacturer(row, spec, brands, audit):
    for section, key, value in manufacturer_values(row, spec, brands):
        previous = row[section].get(key)
        if value is None:
            row[section].pop(key, None)
        else:
            row[section][key] = value
        audit[section + '.' + key] = dict(kind='user_rule', value=value, previous_value=previous,
            refs=[], product_type=row['product_type'],
            reason='按用户规则使用当前商品类型关键词，排除来源及店铺品牌；不代表实际生产厂家'
                   if value is not None else '无符合规格的无品牌商品关键词，清空制造商字段')


def manufacturer_payload_matches(row, schema, payload, brands):
    from .walmart_listing_schema import sections
    pt = row['product_type']
    for section, key, expected in manufacturer_values(row, sections(schema, pt), brands):
        if key in schema.get('_ca', {}).get('moved', ()):
            section = 'orderable'
        fields = payload['Orderable'] if section == 'orderable' else payload['Visible'][pt]
        if key not in fields:
            continue
        if '_ca' in schema:
            from .walmart_canada import encode
            original = sections(schema['_ca']['original'], pt)
            expected = encode(expected, original[section]['properties'][key])
        if fields[key] != expected:
            return False
    return True


def material_lines(row, facts):
    source = facts.get('content.copy') or {}
    brands = [row['visible'].get('brand'), facts.get('source_brand'), *(facts.get('source_brands') or [])]
    for root, data in [('content.copy.', source), ('detail.', {k[7:]: v for k, v in facts.items()
                        if k.startswith('detail.')}), ('visible.', row['visible'])]:
        for key in ('title', 'subtitle', 'features', 'description', 'productName', 'shortDescription',
                    'longDescription', 'keyFeatures', 'characteristics', 'EnName', 'CnName'):
            raw = data.get(key)
            for n, value in enumerate(raw if isinstance(raw, list) else [raw]):
                if isinstance(value, str) and value:
                    yield root + key + (f'.{n}' if isinstance(raw, list) else ''), replace_brand(copy_text(value), brands, '')


def material_from_text(shape, lines):
    matches = {}
    scalar = shape.get('items', shape)
    if scalar.get('type', 'string') != 'string':
        return None, []
    extras = [re.escape(v) for v in scalar.get('enum', []) if isinstance(v, str) and len(v) > 2
              and not PLACEHOLDER.fullmatch(v) and v.casefold() not in ('other','mixed','multi','various')]
    pattern = MATERIAL_PATTERN
    if extras:
        pattern = re.compile(r'(?<!\w)(?:' + '|'.join(sorted(extras, key=len, reverse=True))
                             + r')(?!\w)|' + MATERIAL_PATTERN.pattern, re.I)
    for ref, text in lines:
        if unsafe_copy(text):
            continue
        for match in pattern.finditer(text):
            before, after = text[:match.start()], text[match.end():]
            if (re.search(r'(?:\b(?:not|no|without|for|unlike|imitation|fits|on|non)[ -]+|非|不含)$', before, re.I)
                    or re.match(r'[- ]?(?:look|style|like|finish|effect|grain|free|print|color|pattern|tone|'
                                r'compatible|floors?|surfaces?)\b|纹|色', after, re.I)):
                continue
            label = MATERIALS.get(match[0].lower(), match[0].title())
            if 'Aluminium' in label:
                label = label.replace('Aluminium', 'Aluminum')
            if label == 'ABS' and match[0] != 'ABS':
                continue
            options = [label]
            if label.endswith((' Steel', ' Wood', ' Glass')):
                options.append(label.split()[-1])
            for option in options:
                candidate = adapt(option, scalar)
                if candidate is not None:
                    matches.setdefault(value_key(candidate), (candidate, ref))
                    break
    if not matches:
        return None, []
    pairs = list(matches.values())
    if shape.get('type') == 'array':
        pairs = pairs[:shape.get('maxItems', len(pairs))]
        result = [v for v, _ in pairs]
    else:
        result = ' / '.join(v for v, _ in pairs)
        if not valid_attribute(shape, result):
            pairs, result = pairs[:1], pairs[0][0]
    return (result, list(dict.fromkeys(ref for _, ref in pairs))) if valid_attribute(shape, result) else (None, [])


def fill_copy_material(row, definition, facts, audit, index):
    from .listing_generation import empty
    for key, shape in definition.get('properties', {}).items():
        path = 'visible.' + key
        if (token(key) not in ('material', 'materials', 'materialtype') and token(shape.get('title', '')) != 'material'
                or not empty(row['visible'].get(key)) or key in row.get('variant_reviewed_fields', [])
                or audit.get(path, {}).get('manual_locked') or audit.get(path, {}).get('kind') == 'manual'):
            continue
        value, refs = optional_value('material', shape, index, facts.get('source_brands') or [])
        if value is None:
            explicit = [(ref, part) for label in ('material', 'materials', 'materialtype')
                        for raw, ref in index.get(label, ())
                        for part in (raw if isinstance(raw, list) else [raw]) if isinstance(part, str)]
            value, refs = material_from_text(shape, explicit)
        if value is None:
            lines = list(material_lines(row, facts))
            value, refs = material_from_text(shape, ((r, s) for r, s in lines if not r.startswith('visible.')))
            if value is None:
                value, refs = material_from_text(shape, ((r, s) for r, s in lines if r.startswith('visible.')))
        if value:
            row['visible'][key] = value
            audit[path] = dict(kind='source' if not any(r.startswith('visible.') for r in refs) else 'user_rule',
                               value=value, refs=refs, reason='按本 SKU 明确材质属性或标题、卖点和描述中的材质填写')


def enrich_attributes(row, spec, facts, ai, audit, index):
    """One optional semantic pass before required fields are resolved. Never run inside a DB lock."""
    from .listing_generation import (BLOCKED, PROTECTED, CONTENT_FIELDS, empty, required_keys,
                                     fill_discovery_attributes, ranked_action, candidate_value, semantic_patch_error, RULES)
    from .listing_ai_client import ListingAIError
    from .listing_repair import valid_evidence
    from .listing_skill_defaults import has_default, fixed_origin
    fill_copy_material(row, spec['visible'], facts, audit, index)
    fields = {}
    for section in ('visible', 'orderable'):
        definition = spec[section]
        fill_discovery_attributes(row, definition, facts, audit, section=section, index=index)
        required = required_keys(definition, row[section])
        for key, shape in definition.get('properties', {}).items():
            path = section + '.' + key
            if (not empty(row[section].get(key)) or key in row.get('variant_reviewed_fields', [])
                    or audit.get(path, {}).get('manual_locked') or audit.get(path, {}).get('kind') == 'manual'
                    or key in PROTECTED | CONTENT_FIELDS or key == 'longDescription'):
                continue
            material = token(key) in ('material','materials','materialtype')
            if (not material and not re.search(r'@group\s*=\s*Recommended\b', str(shape.get('comments', '')), re.I)
                    or key in required or not descriptive_field(section, key, shape)
                    or BLOCKED.search(key) or fixed_origin(key, shape) or has_default(key, shape)):
                continue
            fields[path] = shape
    if not fields:
        return
    try:
        reply = ai.query('recommended_attributes', dict(source_sku=row['source_sku'], product_type=row['product_type'],
            facts=facts, fields=fields, rules=RULES,
            instructions='Use only this SKU. Extract materials from title, features and description. '
            'Match evidenced features to category options by meaning. Cite exact factual leaf paths. '
            'For ordinary style or use only, mark defensible inferences as estimate. Omit unsupported facts.',
            output_contract={'source_sku':row['source_sku'], 'actions':[dict(field='exact path', value='schema value',
                kind='source or estimate', refs=['actual leaf path'], confidence='0..1', reason='中文依据')]}))
    except ListingAIError:
        return
    if not isinstance(reply, dict) or reply.get('source_sku') != row['source_sku'] or not isinstance(reply.get('actions'), list):
        return
    for action in reply['actions']:
        path = action.get('field') if isinstance(action, dict) else None
        if not isinstance(path, str) or path not in fields:
            continue
        section, key = path.split('.', 1)
        shape = fields[path]
        action = ranked_action(action, shape, facts)
        if not valid_evidence(action, facts) or not action.get('refs') or not empty(row[section].get(key)):
            continue
        if action['kind'] == 'estimate' and not re.search(r'style|theme|recommended|occasion|room|usage', key, re.I):
            continue
        value = candidate_value(shape, action.get('value'), key)
        if (empty(value) or unsafe_copy(value) or PROMOTION.search(str(value)) or FORBIDDEN.search(str(value))
                or semantic_patch_error(path, value, facts, estimated=action['kind'] == 'estimate')):
            continue
        if token(key) in ('material', 'materials', 'materialtype'):
            lines = dict(material_lines(row, facts))
            cited = ' '.join(lines.get(ref, '') for ref in action['refs']).casefold()
            parts = value if isinstance(value, list) else [value]
            if any(not isinstance(part, str) or not re.search(r'(?<!\w)' + re.escape(part.casefold()) + r'(?!\w)', cited)
                   or MATERIAL_PATTERN.fullmatch(part) for part in parts):
                continue
        if any(PLACEHOLDER.fullmatch(str(v).strip()) for v in (value if isinstance(value, list) else [value])):
            continue
        row[section][key] = value
        audit[path] = {**action, 'value':value, 'selection_policy':'sku_recommended_semantic'}

"""Match explicit facts for this SKU to the selected product type's optional fields."""
import re
from collections import defaultdict
from decimal import Decimal

from .listing_content import FORBIDDEN
from .listing_copy_safety import PROMOTION, copy_text, unsafe_copy
from .listing_source_attributes import length_unit, unwrap
from .listing_titles import brand_pattern
from .listing_variant_rules import adapt, name
from .listing_variants import token, valid_attribute, value_key
from .walmart_listing_schema import LABELS

# Different spellings of the same fact, not a list of allowed category fields.
ALIASES = {
    'material': ('Material Type',),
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
    # Accept only explicit label/value lines, not guesses from narrative or generated copy.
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
                if match:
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
    if key == 'fabricContent' and isinstance(shape.get('items'), dict) and shape['items'].get('type') == 'object':
        value = fabric_content(raw)
        return value if value and valid_attribute(shape, value) else None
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
        value = inch_value(shape, raw)
        return value if valid_attribute(shape, value) else None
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
        return value if Decimal(str(value)) == number and valid_attribute(shape, value) else None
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
    return not (RESERVED.search(token(key)) or RESERVED.search(token(shape.get('title', ''))))

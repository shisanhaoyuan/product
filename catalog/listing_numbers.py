"""Numeric policies for Walmart drafts, independent of the source catalog."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fractions import Fraction
from math import gcd, lcm

from .listing_prices import ending_99

WEIGHT_FIELDS = ('ShippingWeight', 'assembledProductWeight', 'productWeight', 'itemWeight')
_COUNT_FIELDS = {
    'piececount', 'numberofpieces', 'numberofitems', 'itemcount', 'countperpack',
    'multipackquantity', 'packquantity', 'itempackagequantity', 'packagequantity',
    'unitsperpack', 'itemsperpack', 'piecesperpack', 'numberofpacks', 'quantity',
    'stock', 'inventoryquantity', 'unitcount', 'packcount', 'numberofunits', 'count',
}


def count_field(key):
    return key.replace('_', '').casefold() in _COUNT_FIELDS


def number_step(*shapes):
    """Smallest multiple of 0.01 accepted by every field. Avoid rounding twice."""
    steps = [Fraction(1, 100)]
    for shape in shapes:
        shape = shape.get('properties', {}).get('measure', shape)
        if shape.get('type') == 'integer':
            steps.append(Fraction(1))
        if shape.get('multipleOf'):
            steps.append(Fraction(str(shape['multipleOf'])))
    return float(Fraction(lcm(*(v.numerator for v in steps)), gcd(*(v.denominator for v in steps))))


def rounded_number(number, step, *, positive=False):
    unit = Decimal(str(step))
    ticks = (number / unit).to_integral_value(rounding=ROUND_HALF_UP)
    # Do not turn a real, very small positive measurement into a missing value.
    if positive and number > 0:
        ticks = max(1, ticks)
    return ticks * unit


def numeric_value(key, raw, shape, *, count=False, weight=False):
    """Normalize a listing attribute without mutating source records or audit evidence."""
    if not isinstance(shape, dict):
        shape = {}
    count = count or count_field(key)
    weight = weight or key in WEIGHT_FIELDS
    if isinstance(raw, list):
        return [numeric_value(key, v, shape.get('items', {}), count=count, weight=weight) for v in raw]
    if isinstance(raw, dict):
        props = shape.get('properties', {})
        if key == 'netContent':
            unit = raw.get('productNetContentUnit', raw.get('unit', ''))
            count = str(unit).casefold() in ('each', 'case', 'count', 'piece', 'pieces')
        result = {}
        for name, value in raw.items():
            measure = name in ('measure', 'productNetContentMeasure')
            result[name] = numeric_value(name, value, props.get(name, {}),
                                         count=count and measure, weight=weight and measure)
        return result
    if raw is None or raw == '':
        return raw
    kind = shape.get('type')
    if not (count or weight):
        if kind == 'integer':
            return int(raw) if isinstance(raw, float) and raw.is_integer() else raw
        if not isinstance(raw, float) and not (kind == 'number' and isinstance(raw, str)):
            return raw
    try:
        number = Decimal(str(raw))
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite() or number.copy_abs() >= 10**20:
        if count:
            raise ValueError('invalid count')
        return raw
    if count:
        if number < 0 or number != number.to_integral_value():
            raise ValueError('fractional or negative count')
        return str(int(number)) if kind == 'string' else int(number)
    if key in ('price', 'msrp'):
        # Preserve valid manual prices. Excess precision must not carry into the next dollar.
        if number > 0 and number != number.quantize(Decimal('.01')):
            return float(ending_99(number))
        return raw
    if weight and number <= 0:
        return raw
    if weight or number.as_tuple().exponent < -2:
        step = number_step(shape)
        positive = weight or key == 'measure' or (shape.get('minimum') or 0) > 0
        number = rounded_number(number, step, positive=positive)
    return float(number)


def normalize_numbers(values, properties):
    """Return invalid count fields; never guess a whole item from a fraction."""
    invalid = []
    for key, raw in values.items():
        try:
            values[key] = numeric_value(key, raw, properties.get(key, {}))
        except ValueError:
            invalid.append(key)
    return invalid

import json
from decimal import Decimal

import pytest

from catalog.amazon_pricing import price_plan
from catalog.listing_generation import apply_actual_measurements, parent_dimension_sources
from catalog.listing_variants import plan, variant_value
from catalog.source_capture import amazon_source, save_capture
from catalog.walmart_listing_schema import feed_item, precise_validator, sections
from test_prelisting import local
from test_listing_variants import family, PT


def measure(unit):
    return {'type': 'object', 'required': ['measure', 'unit'], 'properties': {
        'measure': {'type': 'number', 'exclusiveMinimum': 0}, 'unit': {'enum': [unit]}}}


@pytest.mark.parametrize('actual,expected', [(True, 4.25), (False, 22)])
def test_only_product_measurements(actual, expected):
    schema = {'orderable': {'properties': {'ShippingWeight': {'type': 'number'}}},
              'visible': {'properties': {'assembledProductWeight': measure('lb'),
                  **{f'assembledProduct{name}': measure('in') for name in ('Length', 'Width', 'Height')}}}}
    row = {'orderable': {'ShippingWeight': 19}, 'visible': {'assembledProductLength': {'measure': 22, 'unit': 'in'}}}
    facts = {'content.shipping_weight': 19, 'content.attributes': {
        'Package Weight': '19 pounds', 'Package Dimensions': '23 L x 22 W x 21 H inches',
        **({'Item Weight': '4.25 pounds', 'Product Dimensions': '12 L x 8 W x 6 H inches'} if actual else {})}}
    audit = {'visible.assembledProductLength': {'kind': 'user_rule', 'value': row['visible']['assembledProductLength']}}
    apply_actual_measurements(row, schema, facts, audit)
    assert row['orderable'].get('ShippingWeight') == expected
    assert row['visible'].get('assembledProductWeight') == measure_value(expected, 'lb')
    if not actual:
        assert audit['orderable.ShippingWeight']['kind'] == 'user_rule'
        assert not audit['visible.assembledProductWeight']['refs']
    for axis, n in [('Length', 12), ('Width', 8), ('Height', 6)]:
        assert row['visible'].get('assembledProduct' + axis) == (measure_value(n, 'in') if actual else None)


def measure_value(amount, unit):
    return {'measure': amount, 'unit': unit}


@pytest.mark.parametrize('blank', [None, '', {}, {'unit': 'in'}, {'measure': '', 'unit': 'in'}, 0])
def test_refill_cleared_dimensions_survives_both_manual_merges(blank):
    from catalog.listing_generation import fill_row, source_facts
    from catalog.listing_variants import preserve_manual
    from test_listing_generation import AI, listing
    from test_walmart_publishing import spec
    schema, row = spec(), listing()
    length, width, height = keys = ['assembledProduct' + axis for axis in ('Length', 'Width', 'Height')]
    visible = sections(schema, PT)['visible']
    visible['properties'].update({key: measure('in') for key in keys})
    visible['required'].extend(keys[:2])
    row.update(variant_manual=True, variant_reviewed_fields=keys)
    row['visible'].update({length: blank, height: measure_value(7, 'in')})
    audit = {'visible.' + k: dict(kind='manual', manual_locked=True, value=row['visible'].get(k)) for k in keys}
    variant = dict(sku='W1', content={'attributes': {'Item Length': {'unit': 'in'}}})
    facts = source_facts(dict(sku='W1', fields={'Item Length': {'value': 50.8, 'unit': 'cm'},
                         'Product Width': [measure_value(12, 'in')], 'Item Height': '99 in'}), {}, variant)
    filled, issues = fill_row(row, schema, facts, AI(), audit)
    preserve_manual(filled, row)
    assert [filled['visible'][k] for k in keys] == [measure_value(n, 'in') for n in (20, 12, 7)]
    assert filled['variant_reviewed_fields'] == [height]
    assert [audit['visible.' + k]['kind'] for k in keys] == ['source', 'source', 'manual']
    assert not any(p['path'].split('.')[-1] in keys for p in issues)


def test_empty_child_uses_own_item_axis_then_unfilled_primary_source():
    rows, basis, _ = family()
    target, primary = rows
    item = basis['items'][0]
    primary['visible']['isPrimaryVariant'] = 'Yes'
    target['orderable'] = {}
    target['visible']['itemWidth'] = measure_value(25.4, 'cm')
    item['variants'][1]['content']['attributes']['Item Height'] = '13 in'
    source = dict(variants=[dict(sku='child-1', attributes={'Product Width': '90 in', 'Item Length': '14 in'})])
    keys = ['assembledProduct' + k for k in ('Length', 'Width', 'Height')]
    spec = {'visible': {'properties': {k: measure('in') for k in keys}}, 'orderable': {}}
    apply_actual_measurements(target, spec, {}, {}, parent_sources=parent_dimension_sources(source, item, rows))
    assert [target['visible'][k] for k in keys] == [measure_value(n, 'in') for n in (14, 10, 13)]


def test_primary_variant_can_fill_and_repair_missing_dimensions_from_listing_only():
    from catalog.listing_generation import fill_row
    from catalog.listing_repair import repair_row
    from test_listing_generation import AI, listing
    from test_walmart_publishing import spec

    schema = spec()
    visible = sections(schema, PT)['visible']
    keys = ['assembledProduct' + k for k in ('Length', 'Width', 'Height')]
    visible['properties'].update({key: measure('in') for key in keys + ['assembledProductDepth']})
    visible['properties']['assembledProductWeight'] = measure('lb')
    visible['required'].extend(keys[:2])
    row, audit = listing(), {}
    row['visible']['isPrimaryVariant'] = 'Yes'
    source = dict(asin='B000000001', variants=[dict(sku='W1'), dict(sku='W2')],
                  fields={'Product Dimensions': '76.2 x 50.8 x 25.4 cm', 'Item Weight': '99 lb'})
    parents = parent_dimension_sources(source, {'listing_id': row['listing_id']}, [row])
    facts = {'content.attributes': {'Item Weight': '11 lb'}}
    filled, issues = fill_row(row, schema, facts, AI(), audit, parent_sources=parents)
    assert [filled['visible'][k] for k in keys] == [measure_value(n, 'in') for n in (30, 20, 10)]
    assert filled['orderable']['ShippingWeight'] == 11
    assert filled['visible']['assembledProductWeight'] == measure_value(11, 'lb')
    assert 'assembledProductDepth' not in filled['visible']
    assert not any(issue['path'].split('.')[-1] in keys for issue in issues)
    for key in keys:
        assert audit['visible.' + key]['kind'] == 'family'
        assert audit['visible.' + key]['refs'] == ['listing.content.attributes']
    filled['visible'].pop(keys[1])
    repaired, report = repair_row(filled, schema, [{'path': 'visible.' + keys[1], 'message': '缺少宽度'}],
                                  facts, AI(), audit, 1, parent_sources=parents)
    assert report['state'] == 'changed'
    assert repaired['visible'][keys[1]] == measure_value(20, 'in')


def test_dimensions_preserve_child_and_ignore_other_families_packaging_and_arbitrary_siblings():
    rows, basis, _ = family(('Red', 'Green', 'Blue'))
    item = basis['items'][0]
    target, root, sibling = rows
    target['orderable'] = {}
    length, width, height = ['assembledProduct' + k for k in ('Length', 'Width', 'Height')]
    spec = {'visible': {'properties': {k: measure('in') for k in (length, width, height)}}, 'orderable': {}}
    source = dict(sku='child-1', variants=item['variants'], fields={'Package Dimensions': '91 x 92 x 93 in'})
    sibling['visible'][width] = measure_value(77, 'in')
    rows.append(dict(sibling, listing_id='unrelated', visible={width: measure_value(88, 'in'), 'isPrimaryVariant': 'Yes'}))
    target['visible'][height] = measure_value(6, 'in')
    audit = {'visible.' + height: {'kind': 'manual', 'manual_locked': True}}
    facts = {'content.attributes': {'Item Length': '12 inches'}}
    parents = parent_dimension_sources(source, item, rows)
    apply_actual_measurements(target, spec, facts, audit, parent_sources=parents)
    assert width not in target['visible']
    root['visible'].update({key: measure_value(25.4, 'cm') for key in (length, width, height)})
    parents = parent_dimension_sources(source, item, rows)
    apply_actual_measurements(target, spec, facts, audit, parent_sources=parents)
    assert [target['visible'][k] for k in (length, width, height)] == [measure_value(n, 'in') for n in (12, 10, 6)]
    assert audit['visible.' + width]['refs'] == ['draft.SKU-1.' + width]
    assert not apply_actual_measurements(target, spec, {}, audit, parent_sources=parents)


def test_only_identified_root_or_primary_can_supply_missing_axes_without_weight():
    rows, basis, _ = family(('Red', 'Green', 'Blue'))
    target, root, primary = rows
    item = basis['items'][0]
    target['orderable'] = {}
    length, width, height = ['assembledProduct' + k for k in ('Length', 'Width', 'Height')]
    spec = {'visible': {'properties': {k: measure('in') for k in (length, width, height)}},
            'orderable': {'properties': {'ShippingWeight': {'type': 'number'}}}}
    item['asin'] = 'B000000001'
    source = dict(variants=[{'sku': root['source_sku'], 'asin': item['asin'],
                             'attributes': {'Item Length': '12 inches', 'Item Weight': '99 pounds'}}])
    primary['visible'].update(isPrimaryVariant='Yes', assembledProductWidth=measure_value(9, 'in'))
    parents = parent_dimension_sources(source, item, rows)
    apply_actual_measurements(target, spec, {}, {}, parent_sources=parents)
    assert target['visible'][length] == measure_value(12, 'in')
    assert target['visible'][width] == measure_value(9, 'in')
    assert height not in target['visible']
    assert target['orderable']['ShippingWeight'] == 22


@pytest.mark.parametrize('manual', [False, True])
def test_cot_generation_and_repair_use_same_sku_dimensions(manual):
    from catalog.listing_generation import fill_row
    from catalog.listing_repair import repair_row
    from test_listing_generation import AI, listing
    from test_walmart_publishing import spec

    schema = spec()
    visible = sections(schema, PT)['visible']
    keys = ['assembledProduct' + k for k in ('Length', 'Width', 'Height')]
    visible['properties'].update({key: measure('in') for key in keys})
    visible['required'].extend(keys[:2])
    row, audit = listing(), {}
    row['source_sku'] = 'B0GVN2521B'
    facts = {'content.attributes': {'Item Depth': '15 inches', 'Size': '75"x25"x15"',
                                   'Item Dimensions': '75 x 25 x 15 inches'}}
    if manual:
        row['visible'][keys[0]] = measure_value(75, 'in')
        audit['visible.'+keys[0]] = dict(kind='manual', manual_locked=True, value=row['visible'][keys[0]])
    filled, issues = fill_row(row, schema, facts, AI(), audit)
    expected = {key: measure_value(n, 'in') for key, n in zip(keys, [75, 25, 15])}
    assert {k: filled['visible'][k] for k in keys} == expected
    assert not any('assembledProduct' in issue['path'] for issue in issues)
    assert audit['visible.'+keys[0]]['kind'] == ('manual' if manual else 'source')
    assert not apply_actual_measurements(filled, sections(schema, PT), facts, audit)
    filled['visible'].pop(keys[1])
    repaired, report = repair_row(filled, schema, [{'path':'visible.'+keys[1], 'message':'缺少宽度'}],
                                  facts, AI(), audit, 1)
    assert report['state'] == 'changed'
    assert {k: repaired['visible'][k] for k in keys} == expected


@pytest.mark.parametrize('facts', [
    {'content.attributes': {'Size': '75"x25"x15"'}},
    {'content.attributes': {'Product Dimensions': '190.5 × 63.5 × 38.1 cm'}},
    {'content.attributes': {'Product Dimensions': '75 x 25 x 15 inches; 16 kg'}},
    {'content.attributes': {'Item Dimensions': 'not recorded'},
     'verified_source': {'raw_attributes': {'Item Dimensions': '75 x 25 x 15 inches'}}},
    {'content.copy': {'features': ['Item Dimensions: 75 x 25 x 15 inches.']}},
    {'content.copy': {'description': '<p>1. Item Dimensions: 75 x 25 x 15 inches</p>'},
     'content.attributes': {'Item Depth': '15 inches'}},
    {'content.attributes': {'Item Dimensions': '15"H x 75"L x 25"W', 'Size': '10 x 20 x 30 in'}},
])
def test_same_dimensions_across_sources_and_saved_values_survive_missing_source(facts):
    keys = ['assembledProduct' + k for k in ('Length', 'Width', 'Height')]
    spec = {'visible': {'properties': {k: measure('in') for k in keys}}, 'orderable': {}}
    row, audit = {'visible': {}, 'orderable': {}}, {}
    apply_actual_measurements(row, spec, facts, audit)
    expected = {key: measure_value(n, 'in') for key, n in zip(keys, [75, 25, 15])}
    assert row['visible'] == expected
    assert not apply_actual_measurements(row, spec, {}, audit)
    assert row['visible'] == expected


@pytest.mark.parametrize('source', ['attributes', 'description', 'no_actual_specs'])
def test_fill_record_stand_depth_width_and_height_from_current_source(source):
    from catalog.listing_generation import fill_row
    from test_listing_generation import AI, listing
    from test_walmart_publishing import spec as publishing_spec

    dimensions = '13.38&quot;D x 23.62&quot;W x 26.22&quot;H'
    schema = publishing_spec()
    props = sections(schema, PT)['visible']['properties']
    props.update({f'assembledProduct{axis}': measure('in') for axis in ('Depth', 'Width', 'Height')})
    facts = {'content.copy': {'title': 'Record Player Stand'},
             'content.attributes': {'Package Dimensions': dimensions, 'Size': 'Large' if source == 'no_actual_specs'
                                    else '23.62 x 13.38 x 26.22 inches'}}
    if source == 'attributes':
        facts['content.attributes'].update({'Product Dimensions': dimensions, 'Item Length': '23.62 inches',
                                            'Item Width': '13.38 inches', 'Item Height': '26.22 inches'})
    if source == 'description':
        facts['content.copy']['description'] = f'<p>Product Information:</p><p>1. Product Dimensions: {dimensions}</p>'
    row = listing()
    row['visible']['shortDescription'] = f'<p>Product Information:</p><p>1. Product Dimensions: {dimensions}</p>'
    audit = {}
    filled, _ = fill_row(row, schema, facts, AI(), audit)
    for axis, amount in [('Depth', 13.38), ('Width', 23.62), ('Height', 26.22)]:
        field = f'assembledProduct{axis}'
        if source == 'no_actual_specs':
            assert field not in filled['visible']
        else:
            assert filled['visible'][field] == measure_value(amount, 'in')
            assert audit['visible.'+field]['refs'] == [
                'content.attributes' if source == 'attributes' else 'content.copy.description']


@pytest.mark.parametrize('market,expected', [('US', 35.27), ('CA', 35.27)])
def test_actual_weight_uses_same_pounds_in_draft_and_feed(market, expected):
    if market == 'CA':
        from catalog.walmart_canada import official_bundle
        bundle = official_bundle()
        pt, version = 'Furniture', bundle['version']
        schema = bundle['specs'][pt]
    else:
        from test_walmart_publishing import PT as pt, spec as publishing_spec
        from catalog.walmart_listing_schema import DEFAULT_VERSION as version
        schema = publishing_spec()
        props = sections(schema, pt)
        props['orderable']['properties']['ShippingWeight']['multipleOf'] = .001
        props['visible']['properties']['assembledProductWeight'] = measure('lb')
        props['visible']['properties']['assembledProductWeight']['properties']['measure']['multipleOf'] = .01
    spec = sections(schema, pt)
    for facts in (
        {'content.attributes': {'Item Weight': '16 kilograms', 'Package Weight': '20 kg'}},
        {'content.attributes': {'Item Weight': {'value': 16, 'unit': 'kg'}, 'Assembled Product Weight': '18 lb'}},
        {'content.attributes': {'商品重量': {'measure': 16000, 'unit': 'g'}}},
        {'content.attributes': {'Product Dimensions': '12 x 13 x 14 inches; 16 kg'}},
        {'content.copy': {'description': '<p>Package Weight: 22 kg</p><p>Item Weight: 16 kilograms</p>'}},
        {'content.copy': {'features': ['Product Weight: 16 kg.']}, 'detail.assembledWeight': 18, 'detail.assembledWeightUnit': 'lb'},
        {'detail.assembledWeight': '16', 'detail.assembledWeightUnit': 'kg'},
    ):
        row = dict(product_type=pt, platform_sku='TEST-16KG', extra={},
                   identification={'mode': 'identifier', 'type': 'UPC', 'value': '012345678912'},
                   orderable={'ShippingWeight': 35.274},
                   visible={'assembledProductWeight': measure_value(35.27, 'lb')})
        audit = {}
        apply_actual_measurements(row, spec, facts, audit)
        weight = measure_value(expected, 'lb')
        shipping = weight if market == 'CA' else expected
        assert row['orderable']['ShippingWeight'] == shipping
        assert row['visible']['assembledProductWeight'] == weight
        assert apply_actual_measurements(row, spec, facts, audit) == []
        payload, _ = feed_item(row, schema, version, 'https://catalog.example.test')
        assert payload['Orderable']['ShippingWeight'] == shipping
        assert payload['Visible'][pt]['assembledProductWeight'] == weight
        assert precise_validator(spec['orderable']['properties']['ShippingWeight']).is_valid(shipping)
        assert precise_validator(spec['visible']['properties']['assembledProductWeight']).is_valid(weight)


def test_draft_and_generation_use_own_weight_and_preserve_manual_edits():
    from catalog.walmart_publishing import default_rows
    from catalog.listing_generation import source_facts
    variants = [dict(sku=sku, platform_sku=sku, content={'attributes': attrs}) for sku, attrs in (
        ('A', {'Item Weight': '48 oz', 'Package Weight': '15 lb'}),
        ('B', {'Item Weight': '4 lb'}), ('C', {'Package Weight': '12 lb'}))]
    item = dict(listing_id='chair', variants=variants)
    first, second, third = default_rows(dict(items=[item], brand='Test'))
    for row, amount in [(first, 3), (second, 4)]:
        assert row['orderable']['ShippingWeight'] == amount
        assert row['visible']['assembledProductWeight'] == measure_value(amount, 'lb')
    assert third['orderable']['ShippingWeight'] == 22
    assert third['visible']['assembledProductWeight'] == measure_value(22, 'lb')
    spec = {'orderable': {'properties': {'ShippingWeight': {'type': 'number'}}},
            'visible': {'properties': {'assembledProductWeight': measure('lb'), 'productWeight': measure('lb')}}}
    source = dict(sku='C', source='Amazon', source_facts={'raw_attributes': {'Item Weight': '5 lb'}})
    facts = source_facts(source, item, variants[2])
    third['orderable']['ShippingWeight'] = 7
    apply_actual_measurements(third, spec, facts, {'orderable.ShippingWeight': {'kind': 'manual'}})
    assert third['orderable']['ShippingWeight'] == 7
    assert third['visible']['assembledProductWeight'] == third['visible']['productWeight'] == measure_value(5, 'lb')


@pytest.mark.parametrize('market', ['US', 'CA'])
def test_default_pounds_are_replaced_when_product_weight_becomes_available(market):
    from catalog.walmart_publishing import default_rows
    [row] = default_rows(dict(store={'marketplace': market}, brand='Store',
        items=[dict(listing_id='id', variants=[dict(sku='A', platform_sku='STORE-A')])]))
    keys = ('productWeight', 'itemWeight', 'assembledProductWeight')
    spec = {'visible': {'properties': {k: measure('lb') for k in keys}},
            'orderable': {'properties': {'ShippingWeight': measure('lb') if market == 'CA' else {'type': 'number'}}}}
    audit = {}
    for facts, pounds, kind in [({}, 22, 'user_rule'), ({'content.attributes': {'Item Weight': '48 oz'}}, 3, 'source')]:
        apply_actual_measurements(row, spec, facts, audit)
        assert row['orderable']['ShippingWeight'] == (measure_value(pounds, 'lb') if market == 'CA' else pounds)
        assert all(row['visible'][k] == measure_value(pounds, 'lb') for k in keys)
        assert all(audit[path]['kind'] == kind for path in ['orderable.ShippingWeight', *('visible.'+k for k in keys)])
        assert not apply_actual_measurements(row, spec, facts, audit)


@pytest.mark.parametrize('axis,values,expected', [
    ('color', ('Red', 'Green', 'Blue'), ('Red', 'Green', 'Blue')),
    ('color', ('Red', 'red ', 'Blue'), ('Red', 'red', 'Blue')),
    ('style', ('Classic', 'classic ', 'Modern'), ('Classic', 'classic ', 'Modern')),
])
def test_amazon_theme_and_duplicate_labels(axis, values, expected):
    rows, basis, schemas = family(values)
    basis['items'][0]['source'] = 'Amazon'
    props = sections(schemas[PT], PT)['visible']['properties']
    props.update(size={'type': 'string'}, style={'type': 'string'})
    source_axes = [axis, 'size']
    props['variantAttributeNames']['items']['enum'] = source_axes
    for variant, value, size in zip(basis['items'][0]['variants'], values, ('L', 'M', 'S'), strict=True):
        variant['content'].update(attributes={axis: value, 'Size': size}, variant_evidence={
            'parent_asins': ['B000000009'], 'dimensions': source_axes, 'values': {axis: value, 'size': size}})
    group = plan(rows, basis, schemas, apply=True)[0]
    assert not group['errors'] and group['axes'] == source_axes
    assert [variant_value(row, axis) for row in rows] == list(expected)
    assert [variant_value(row, 'size') for row in rows] == ['L', 'M', 'S']
    assert not plan(rows, basis, schemas, apply=True)[0]['errors']
    assert [variant_value(row, axis) for row in rows] == list(expected)


def offer_html(kind, price, shipping='FREE delivery', *, listed='99.90', available=True):
    merchant = {'FBA': 'Amazon.com', 'FBM': 'Garden Store'}[kind]
    return f"""<div id="desktop_buybox">
      <div tabular-attribute-name="Ships from">Ships from {merchant}</div>
      <span class="a-price"><span class="a-offscreen">${price}</span></span>
      <span class="a-text-price"><span class="a-offscreen">${listed}</span></span>
      <div id="deliveryBlockMessage">{shipping}</div>
      <div id="availability">{'In Stock' if available else 'Out of stock'}</div></div>"""


def quote(asin, markup):
    return amazon_source(f'<input id="ASIN" value="{asin}"><span id="glow-ingress-line2">10001</span>'
                         + markup, asin)


@pytest.mark.parametrize('kind,price,shipping,expected', [
    ('FBA', '18.50', '$6.50 delivery', (18.50, None, 6.50, None, 25.50, 'FBA')),
    ('FBM', '15.00', '$4.50 delivery', (None, 15.00, None, 4.50, 15.00, 'FBM')),
    ('FBA', '17.00', '', (17.00, None, None, None, 24.00, 'FBA')),
    ('FBM', '17.00', '', (None, 17.00, None, None, 17.00, 'FBM')),
    ('FBM', '0.00', 'FREE delivery', (None, None, None, None, None, 'NONE')),
    ('FBA', 'unknown', 'FREE delivery', (None, None, None, None, None, 'NONE')),
])
def test_fulfillment_quotes(kind, price, shipping, expected):
    result = quote('B000000000', offer_html(kind, price, shipping))
    assert tuple(result[key] for key in ('fba_price', 'fbm_price', 'fba_shipping', 'fbm_shipping',
        'selected_price', 'price_source')) == expected


def test_offer_is_not_valid_if_unavailable():
    assert quote('B000000000', offer_html('FBM', '1.00', available=False))['price_source'] == 'NONE'


def test_refresh_clears_disappeared_fbm_from_capture_and_catalog(local):
    _, catalog = local
    with catalog.connect() as db:
        listing = db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        lid, stored = listing
        product = json.loads(stored)
        child = product['variants'][0]
        asin, sku = child['asin'], child['sku']
        first = quote(asin, offer_html('FBM', '16.00', '$5.00 delivery'))
        second = quote(asin, offer_html('FBA', '29.00'))
        for i, result in enumerate((first, second), 1):
            saved = save_capture(catalog, db, lid, sku, asin, result, None, f'https://www.amazon.com/dp/{asin}',
                                 'browser', observed_at=f'2027-01-0{i}T00:00:00+00:00')
            assert saved['price_source'] == ('FBM' if i == 1 else 'FBA')
        latest = price_plan(db, lid, product, child, Decimal('1.4'))
        assert (latest['fbm_price'], latest['fbm_shipping'], latest['price_source'],
                latest['selected_price'], latest['price']) == (None, None, 'FBA', 36.0, '50.99')
    current = catalog.get(lid)
    facts = next(v for v in current['variants'] if v['sku'] == sku)['source_facts']
    assert facts['fbm_price'] is facts['fbm_shipping'] is None
    assert facts['price_source'] == 'FBA' and facts['selected_price'] == 36.0



def test_labeled_list_price_without_strikethrough_is_never_a_sale():
    markup = offer_html('FBM', '7.00').replace(
        '<span class="a-price"><span class="a-offscreen">$7.00</span></span>',
        '<span>List Price: <span class="a-price"><span class="a-offscreen">$7.00</span></span></span>')
    result = quote('B000000000', markup)
    assert result['selected_price'] is None and result['price_source'] == 'NONE'


def test_main_offer_is_selected_without_opening_the_drawer():
    asin = 'B000000000'
    markup = (f'<input id="ASIN" value="{asin}"><span id="glow-ingress-line2">10001</span>'
              '<div id="desktop_buybox"><div tabular-attribute-name="Ships from">Amazon.com</div>'
              '<span class="a-price"><span class="a-offscreen">$17.00</span></span>'
              '<div id="availability">In Stock</div><div id="deliveryBlockMessage">FREE delivery</div></div>'
              '<a id="aod-ingress-link">See All Buying Options</a>')
    result = amazon_source(markup, asin)
    assert result['offers_need_browser'] is False
    assert result['selected_price'] == 24 and result['price_source'] == 'FBA'


@pytest.mark.parametrize('values,axes', [(('Oak', 'White', 'Brown', 'Black'), ['color']),
                                        (('Red', 'Red'), [])])
def test_missing_amazon_theme_uses_existing_variant_rules(values, axes, caplog):
    rows, basis, schemas = family(values)
    basis['items'][0]['source'] = 'Amazon'
    group, = plan(rows, basis, schemas, apply=True)
    assert group['axes'] == axes
    assert 'Amazon variation fallback' in caplog.text
    if axes:
        assert not group['errors']
        assert [variant_value(row, 'color') for row in rows] == list(values)
    else:
        assert group['errors']
        assert all('Variation Theme' not in e['message'] for e in group['errors'])


@pytest.mark.parametrize('with_theme', [False, True, 'dimensions_only'])
def test_amazon_primary_edit_does_not_freeze_empty_axes(with_theme):
    colors = ('Oak', 'White', 'Brown', 'Black')
    rows, basis, schemas = family(colors)
    item = basis['items'][0]
    item['source'] = 'Amazon'
    for n, (row, variant) in enumerate(zip(rows, item['variants'])):
        row['variant_manual'] = True
        row['visible'].update(color=colors[n], variantAttributeNames=[], isPrimaryVariant='Yes' if n == 3 else 'No')
        if with_theme:
            variant['content']['variant_evidence'] = {'dimensions': ['color'], 'values': {'color': colors[n]}}
        if with_theme == 'dimensions_only':
            variant['content'] = {'variant_evidence': {'dimensions': ['color']}}
    rows[0].update(variant_reviewed_fields=['color'], variant_values={'color': 'Natural Oak'})
    group, = plan(rows, basis, schemas, apply=True)
    assert group['axes'] == ['color'] and not group['errors']
    assert group['primary_sku'] == 'SKU-3' and variant_value(rows[0], 'color') == 'Natural Oak'
    assert all(row['visible']['variantAttributeNames'] == ['color'] for row in rows)
    assert not plan(rows, basis, schemas)[0]['errors']
    for row in rows:
        row['visible']['variantAttributeNames'] = []
        row.setdefault('variant_reviewed_fields', []).append('variantAttributeNames')
    assert not plan(rows, basis, schemas, apply=True)[0]['axes']


def test_partial_manual_color_difference_keeps_selection_and_identifies_blank_sku():
    rows, basis, schemas = family(('Oak', 'White', 'Brown'))
    basis['items'][0]['source'] = 'Amazon'
    for row in rows:
        row.update(variant_manual=True)
    rows[2].update(variant_reviewed_fields=['color'], variant_values={'color': ''})
    group, = plan(rows, basis, schemas, apply=True)
    assert all(r['visible']['variantAttributeNames'] == ['color'] for r in rows)
    assert variant_value(rows[2], 'color') == ''
    assert any('child-2' in e['message'] and e['path'] == 'visible.color' for e in group['errors'])


def test_source_theme_conflict_never_remaps_axes(caplog):
    rows, basis, schemas = family()
    basis['items'][0]['source'] = 'Amazon'
    for variant, theme in zip(basis['items'][0]['variants'], ['color', 'style'], strict=True):
        variant['content']['variant_evidence'] = {'dimensions': [theme]}
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['axes']
    assert any('不同的 Variation Theme' in e['message'] for e in group['errors'])


def test_legacy_draft_numeric_policy_rounds_feed_without_altering_original():
    from test_walmart_publishing import PT as pt, spec
    from test_listing_generation import listing
    from catalog.walmart_listing_schema import DEFAULT_VERSION, schema_errors
    row = listing()
    schema = spec()
    props = sections(schema, pt)['visible']['properties']
    props.update(pieceCount={'type': 'number'}, multipackQuantity={'type': 'number'},
                 netContent={'type': 'object'}, itemWidth=measure('in'))
    row['visible'].update(pieceCount=3.0, multipackQuantity=2.5, itemWidth=measure_value(1.2345, 'in'),
                          netContent={'productNetContentMeasure': 2.555, 'productNetContentUnit': 'oz'},
                          ratings=[1.23495, -1.235, 0, True], modelNumber='0012.3456')
    row['extra']['Other'] = {'details': [{'capacity': 8.77777}]}
    row['orderable']['ShippingWeight'] = 1.005
    payload, _ = feed_item(row, schema, DEFAULT_VERSION, '', stock=0)
    visible = payload['Visible'][pt]
    assert payload['Orderable']['ShippingWeight'] == 1.01
    assert payload['Orderable']['inventory'][0]['quantity'] == 0
    assert type(visible['pieceCount']) is int and visible['pieceCount'] == 3
    assert visible['itemWidth']['measure'] == 1.23
    assert visible['netContent']['productNetContentMeasure'] == 2.56
    assert visible['ratings'] == [1.23, -1.24, 0, True] and visible['ratings'][-1] is True
    assert visible['modelNumber'] == '0012.3456'
    assert payload['Other']['details'] == [{'capacity': 8.78}]
    assert row['visible']['itemWidth']['measure'] == 1.2345
    assert row['extra']['Other']['details'][0]['capacity'] == 8.77777
    assert row['orderable']['ShippingWeight'] == 1.005
    errors = schema_errors(schema, payload, DEFAULT_VERSION)
    assert any(e['path'].endswith('.multipackQuantity') and '整数' in e['message'] for e in errors)


def test_round_weight_once_and_keep_fractions_out_of_generated_piece_counts():
    from catalog.listing_generation import mapped_value, fill_row
    from test_walmart_publishing import PT as pt, spec
    from test_listing_generation import listing, AI
    for raw, expected in [('1.23495 lb', 1.23), ('1 g', 0.01), ('1.005 lb', 1.01)]:
        amount, _ = mapped_value('ShippingWeight', {'type':'number', 'multipleOf':0.0001},
                                 {'content.attributes':{'Item Weight':raw}})
        assert amount == expected
    schema = spec()
    visible = sections(schema, pt)['visible']
    visible['properties']['pieceCount'] = {'type':'number'}
    visible['required'].append('pieceCount')
    row, _ = fill_row(listing(), schema, {'content.attributes':{'pieceCount':'2.5'}}, AI(), {})
    assert 'pieceCount' not in row['visible']


def test_dimension_conversion_and_ai_nested_attributes_round_before_schema_validation():
    from catalog.listing_generation import mapped_value, candidate_value
    from catalog.listing_optional_attributes import converted_attribute
    shape = measure('in')
    shape['properties']['measure']['multipleOf'] = .001
    for raw, expected in [(1.23495, 1.23), (1.235, 1.24)]:
        result, _ = mapped_value('assembledProductWidth', shape, {
            'detail.assembledWidth':raw, 'detail.assembledLengthUnit':'in'})
        assert result == {'measure':expected, 'unit':'in'}
    shape['properties']['measure']['multipleOf'] = .01
    value = [{'measure': 2.555, 'unit': 'in'}, {'measure': 1.23495, 'unit': 'cm'}]
    assert candidate_value({'type':'array','items':shape}, value) == [
        {'measure': 2.56, 'unit':'in'}, {'measure': 0.49, 'unit':'in'}]
    assert value[0]['measure'] == 2.555
    assert converted_attribute('seatDepth', '12.555 in', shape) == {'measure':12.56, 'unit':'in'}
    assert converted_attribute('capacity', '5.5555', {'type':'number', 'multipleOf':.01}) == 5.56
    assert mapped_value('capacity', {'type':'number', 'multipleOf':.01},
                        {'content.attributes': {'capacity':'0.065'}})[0] == .07
    assert candidate_value({'type':'number'}, 2.0001, 'pieceCount') is None
    assert candidate_value({'type':'object'}, {'productNetContentMeasure': 2.0001,
                           'productNetContentUnit':'Each'}, 'netContent') is None

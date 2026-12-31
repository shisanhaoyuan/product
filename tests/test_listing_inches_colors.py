"""End-to-end dimension and compound color policy, with no network access."""
import copy

import pytest

from catalog.listing_generation import fill_row, inch_copy, mapped_value
from catalog.listing_repair import repair_row
from catalog.listing_variants import plan, plan_selection, source_value, variant_value
from catalog.walmart_listing_schema import sections, DEFAULT_VERSION, feed_item
from test_listing_generation import AI, listing
from test_listing_variants import family
from test_walmart_publishing import spec, PT


def height(schema):
    props = sections(schema, PT)['visible']['properties']['assembledProductHeight']['properties']
    props['unit']['enum'] = ['cm','ft','in']
    props['measure']['multipleOf'] = .01
    return props


@pytest.mark.parametrize('n,unit,expected', [(60,'cm',23.62),(254,'mm',10),(1,'m',39.37),(3,'ft',36),(8,'in',8)])
def test_inches_override_enum_order_and_follow_precision(n,unit,expected):
    schema=spec()
    props=height(schema)
    facts={'detail.assembledHeight':n,'detail.assembledLengthUnit':unit}
    shape={'type':'object','properties':props}
    assert mapped_value('assembledProductHeight',shape,facts)[0]==dict(unit='in',measure=expected)
    assert mapped_value('assembledProductHeight',shape,{'content.attributes':{'Item Height':f'{n} {unit}'}})[0]==dict(unit='in',measure=expected)
    props['unit']['enum']=['cm']
    assert mapped_value('assembledProductHeight',shape,facts)[0]['unit']=='cm'


def test_generated_and_repaired_inches_match_audit_but_preserve_manual():
    class Metric(AI):
        def query(self,purpose,payload):
            result=super().query(purpose,payload)
            for action in result['actions']:
                if action['field']=='visible.assembledProductHeight':
                    action['value']=dict(measure=60,unit='cm')
            return result
    schema=spec()
    height(schema)
    original=listing()
    facts={'content.copy':{'title':'Chair'}}
    audit={}
    path='visible.assembledProductHeight'
    result,_=fill_row(original,schema,facts,Metric(),audit)
    assert result['visible']['assembledProductHeight']==audit[path]['value']==dict(measure=23.62,unit='in')
    assert audit[path]['proposed_value']==dict(measure=60,unit='cm')
    repaired,_=repair_row(original,schema,[dict(path=path,message='missing')],facts,Metric(),{},1)
    assert repaired['visible']['assembledProductHeight']==dict(measure=23.62,unit='in')
    original['visible']['assembledProductHeight']=dict(measure=120,unit='cm')
    manual,_=fill_row(original,schema,facts,Metric(),audit)
    assert manual['visible']['assembledProductHeight']==dict(measure=120,unit='cm')
    assert inch_copy('25.4 x 50.8 cm, 3 ft, 5 lb, 2 oz, 20 sq ft, model ABC12mm')=='10 x 20 in, 36 in, 5 lb, 2 oz, 20 sq ft, model ABC12mm'
    assert inch_copy('25.4D x 50.8W x 76.2H cm')=='10D x 20W x 30H in'
    assert source_value({'attributes':{'Size':'50.8厘米'}},'size',{'type':'string'})=='20 in'


def test_selected_composite_colors_and_schema_variations():
    shape={'type':'string'}
    colors={'attributes':{'Color Name':[{'value':'Red'},'White']}}
    assert source_value(colors,'color',shape)=='Red / White'
    for pair in ('红白', '红色和白色', '红/白', 'Red & White', 'Red/White'):
        assert source_value({'attributes':{'颜色':pair}},'color',shape)=='Red / White'
    assert source_value(colors,'color',dict(type='array',items={'enum':['Red','White']}))==['Red','White']
    assert source_value(colors,'color',dict(type='string',enum=['Red','White','Multicolor']))=='Multicolor'
    assert source_value(colors,'color',dict(type='string',enum=['Red/White','Multicolor']))=='Red/White'
    assert source_value(colors,'color',dict(type='string',enum=['Red','White'])) is None
    for pair in ('Red & White', 'Red/White', 'Red and White', 'Red + White'):
        facts={'content.copy':{'title':'Table, '+pair}}
        assert mapped_value('color',shape,facts)==('Red / White',['content.copy'])
    assert source_value({'copy':{'title':'Red or White'}},'color',shape) is None
    schema=spec()
    sections(schema,PT)['visible']['properties']['color']=shape
    row,_=fill_row(listing(),schema,{'content.copy':{'title':'Chair','subtitle':'Red / White'}},AI(),{})
    assert row['visible']['color']=='Red / White'


def test_duplicate_manual_axis_gets_child_size_in_wire_but_product_color_is_pure():
    rows,basis,schemas=family((['Red','White'],['Red','White'],'Black'))
    for row,v,d in zip(rows,basis['items'][0]['variants'],[25.4,50.8,31.5]):
        v['content']['attributes']['Product Dimensions']=f'{d}L x 25.4W x 76.2H cm'
        row['visible']['variantAttributeNames']=['color']
        row['variant_manual']=True
    rows[0]['variant_reviewed_fields']=['color']
    rows[0]['visible']['color']='Red / White'
    group=plan(rows,basis,schemas,apply=True)[0]
    assert not group['errors'] and group['axes']==['color']
    assert [r['visible']['color'] for r in rows]==['Red / White','Red / White','Black']
    labels=[variant_value(r,'color') for r in rows]
    assert labels==['Red / White','Red / White (20)','Black']
    saved=copy.deepcopy(rows)
    assert not plan(rows,basis,schemas,apply=True)[0]['errors'] and rows==saved
    for row,label in zip(rows,labels):
        data=listing()|row
        entry,_=feed_item(data,schemas[PT],DEFAULT_VERSION,'')
        assert entry['Visible'][PT]['color']==label


@pytest.mark.parametrize('mode', ['theme', 'attributes', 'style'])
def test_shape_and_size_stay_separate_through_group_planning_and_feed(mode):
    pairs = [('3 INCH', 'Queen'), ('2 ICNH', 'King'), ('2 ICNH', 'Queen'), ('3 INCH', 'Twin')]
    rows, basis, schemas = family(range(len(pairs)))
    item = basis['items'][0]
    item['source'] = 'Amazon_CA'
    props = sections(schemas[PT], PT)['visible']['properties']
    props.update(shape={'type': 'array', 'items': {'type': 'string'}}, size={'type': 'string'})
    props['variantAttributeNames']['items']['enum'] = ['shape', 'size']
    field = 'style' if mode == 'style' else 'shape'
    for variant, (depth, size) in zip(item['variants'], pairs):
        attrs = {field: f'{depth} ({size})', 'size': size}
        variant['content'] = {'attributes': attrs}
        if mode != 'attributes':
            variant['content']['variant_evidence'] = dict(dimensions=[field, 'size'], values=attrs)
    preferences = {'parent': {'style': {'target': 'shape', 'reason': '厚度'}}}
    group, = plan(rows, basis, schemas, apply=True, variant_preferences=preferences)
    # A source Style is not a Shape. With only Size in common, merge the thickness there.
    expected_axes = {'size'} if mode == 'style' else {'shape', 'size'}
    assert not group['errors'] and set(group['axes']) == expected_axes
    for row, (depth, size) in zip(rows, pairs):
        wire, _ = feed_item(listing() | row, schemas[PT], DEFAULT_VERSION, '')
        visible = wire['Visible'][PT]
        if mode == 'style':
            assert visible['size'] == depth.replace('ICNH', 'INCH') + ' * ' + size
            assert 'shape' not in visible['variantAttributeNames']
        else:
            assert visible['shape'] == [depth.replace('ICNH', 'INCH')] and visible['size'] == size
    saved = copy.deepcopy(rows)
    repeated, = plan(rows, basis, schemas, apply=True)
    assert not repeated['errors'] and rows == saved


def test_existing_shape_labels_do_not_hide_real_duplicates_or_change_reviewed_rows():
    rows, basis, schemas = family(range(5))
    props = sections(schemas[PT], PT)['visible']['properties']
    props.update(shape={'type': 'string'}, size={'type': 'string'})
    props['variantAttributeNames']['items']['enum'] = ['shape', 'size']
    for row, shape in zip(rows, ['2 INCH (Queen)', '2 INCH', '3 INCH (Queen)', '4 INCH (Queen)', '5 INCH (Queen)']):
        row['visible'].update(shape=shape, size='Queen', variantAttributeNames=['shape', 'size'])
    rows[3].update(variant_manual=True, variant_reviewed_fields=['shape'])
    latest = {'SKU-4': {'status': 'published'}}
    group, = plan(rows, basis, schemas, latest=latest, apply=True)
    assert [r['visible']['shape'] for r in rows] == ['2 INCH', '2 INCH', '3 INCH', '4 INCH (Queen)', '5 INCH (Queen)']
    assert {e['platform_sku'] for e in group['errors'] if '组合重复' in e['message']} == {'SKU-0', 'SKU-1'}


def test_fill_removes_only_matching_size_and_preserves_reviewed_shape():
    schema = spec()
    props = sections(schema, PT)['visible']['properties']
    props.update(shape={'type': 'string'}, size={'type': 'string'})
    row = listing()
    row['visible'].update(shape='3 INCH ( queen )', size='Queen')
    audit = {}
    filled, _ = fill_row(row, schema, {}, AI(), audit)
    assert filled['visible']['shape'] == audit['visible.shape']['value'] == '3 INCH'
    for size, reviewed in [('California King', False), ('', False), ('King', True)]:
        row = listing()
        row['visible'].update(shape='2 INCH (King)', size=size)
        if reviewed:
            row.update(variant_manual=True, variant_reviewed_fields=['shape'])
        filled, _ = fill_row(row, schema, {}, AI(), {})
        assert filled['visible']['shape'] == '2 INCH (King)'


def rugs(pairs, axes, *, theme=True):
    rows, basis, schemas = family([c for c, _ in pairs])
    item = basis['items'][0]
    item['source'] = 'Amazon_CA'
    props = sections(schemas[PT], PT)['visible']['properties']
    props.update(finish={'type': 'string', 'maxLength': 50}, size={'type': 'string'},
                 sizeDescriptor={'type': 'string'})
    props['variantAttributeNames']['items']['enum'] = axes
    for row, variant, (color, size) in zip(rows, item['variants'], pairs):
        row['visible'].update(variantAttributeNames=['finish'], finish=color)
        content = variant['content']
        content['attributes'] = {'Colour Name': color, 'Size': size}
        if theme:
            content['variant_evidence'] = dict(dimensions=['color_name', 'size_name'],
                values={'color': color, 'size': size})
    return rows, basis, schemas


@pytest.mark.parametrize('theme', [True, False])
def test_rug_finish_only_reopens_and_submits_each_selected_size_and_cut(theme):
    # Same number of children as the reported batch, synthetic combinations.
    colors = ['Beige/Navy/Blue/Orange/Colorful', 'Pink', 'Teal', 'Black/Neutral']
    sizes = ["2'6\" x 4' (Runner)", "4' (Round)", "4' x 4' (Square)"] + [
        f"3' x {n}' ({cut})" for n in range(5, 29) for cut in ('Rectangular', 'Runner')]
    pairs = [(c, s) for c in colors for s in sizes]
    rows, basis, schemas = rugs(pairs, ['finish'], theme=theme)
    rows.reverse()
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors'] and group['axes'] == ['finish']
    labels = {}
    for row in rows:
        wire, _ = feed_item(listing() | row, schemas[PT], DEFAULT_VERSION, '')
        labels[row['platform_sku']] = wire['Visible'][PT]['finish']
    assert len(set(labels.values())) == 204
    assert labels['SKU-0'] == colors[0] + ' * 30x48in Runner'
    assert '48 in (Round)' in labels['SKU-1']
    assert '48x48in Square' in labels['SKU-2']
    snapshot = copy.deepcopy(rows)
    assert not plan(rows, basis, schemas)[0]['errors']
    assert not plan(rows, basis, schemas, apply=True)[0]['errors'] and rows == snapshot


@pytest.mark.parametrize('size_axis', ['size', 'sizeDescriptor'])
def test_rugs_use_available_size_and_do_not_hide_genuine_duplicates(size_axis):
    pairs = [('Teal', "2'6\" x 10' (Runner)"), ('Teal', "2'6'' x 10' (Rectangular)"),
             ('Teal', "2′6″ × 10′ (Runner)"), ('Pink', "2'6\" x 10' (Runner)")]
    rows, basis, schemas = rugs(pairs, ['finish', size_axis])
    group, = plan(rows, basis, schemas, apply=True)
    assert group['axes'] == [size_axis]
    assert {e['platform_sku'] for e in group['errors']} == {'SKU-0', 'SKU-2'}
    assert rows[1]['visible'][size_axis] == 'Teal * 30 x 120 in (Rectangular)'
    assert [r['visible']['finish'] for r in rows] == [c for c, _ in pairs]


def test_rug_preserves_reviewed_finish_and_does_not_use_packaging_or_identifiers():
    rows, basis, schemas = rugs([('Pink', "4' (Round)"), ('Pink', "5' (Round)"), ('Pink', '')], ['finish'])
    basis['items'][0]['variants'][2]['content']['attributes']['Package Dimensions'] = '12 x 10 x 8 inch'
    group, = plan(rows, basis, schemas, apply=True)
    assert {e['platform_sku'] for e in group['errors']} == {'SKU-2'}
    assert not rows[2]['visible'].get('finish')
    rows[0].update(variant_manual=True, variant_reviewed_fields=['finish'])
    rows[0]['visible']['finish'] = 'Operator finish'
    rows[1]['visible']['finish'] = 'Pink'
    plan(rows, basis, schemas, apply=True)
    assert rows[0]['visible']['finish'] == 'Operator finish'
    assert rows[1]['visible']['finish'] == 'Pink * 60 in (Round)'


def test_rug_only_color_axis_preserves_base_color_and_misses_only_the_incomplete_child():
    rows, basis, schemas = rugs([('Pink', "4' (Round)"), ('Pink', "4' x 4' (Square)"), ('Pink', '')], ['color'])
    for variant in basis['items'][0]['variants']:
        variant['content']['variant_evidence']['dimensions'] = ['color']
    group, = plan(rows, basis, schemas, apply=True)
    assert group['axes'] == ['color']
    assert {e['platform_sku'] for e in group['errors']} == {'SKU-2'}
    assert [r['visible']['color'] for r in rows] == ['Pink'] * 3
    assert [variant_value(r, 'color') for r in rows] == ['Pink * 48 in (Round)', 'Pink * 48 x 48 in (Square)', '']
    assert {e['platform_sku'] for e in plan(rows, basis, schemas)[0]['errors']} == {'SKU-2'}


def test_rug_does_not_overwrite_a_real_finish_or_a_submitted_label():
    pairs = [('Teal', "4' (Round)"), ('Teal', "5' (Round)")]
    rows, basis, schemas = rugs(pairs, ['finish'])
    for row, variant in zip(rows, basis['items'][0]['variants']):
        variant['content']['attributes']['Finish'] = 'Matte'
        row['visible']['finish'] = 'Matte'
    plan(rows, basis, schemas, apply=True)
    assert all(r['visible']['finish'] == 'Matte' for r in rows)
    rows, basis, schemas = rugs(pairs, ['finish'])
    before = copy.deepcopy(rows[0])
    plan(rows, basis, schemas, apply=True, latest={'SKU-0': {'status': 'published'}})
    assert rows[0] == before


@pytest.mark.parametrize('count', [False, True])
@pytest.mark.parametrize('fields,limit,expected', [
    (['count', 'size', 'color'], 3, ['color', 'size', 'count']),
    (['numberOfItems', 'color', 'size'], 3, ['color', 'size', 'numberOfItems']),
    (['numberOfItems', 'color', 'size'], 2, ['color', 'size']),
    (['color', 'size', 'multipackQuantity', 'countPerPack'], 3, ['color', 'size']),
    (['finish', 'color'], 2, ['color']),
    (['size'], 2, ['size']),
    (['shape', 'finish'], 3, ['finish']),
])
def test_amazon_options_match_selected_child_in_draft_and_feed(count, fields, limit, expected):
    rows, basis, schemas = family()
    item = basis['items'][0]
    item['source'] = 'Amazon'
    props = sections(schemas[PT], PT)['visible']['properties']
    props.update(size={'type': 'string'}, finish={'type': 'string'}, shape={'type': 'string'},
                 count={'type': 'integer'}, numberOfItems={'type': 'integer', 'title': 'Number of Items'},
                 countPerPack={'type': 'integer'})
    props['variantAttributeNames'].update(maxItems=limit, items={'enum': fields})
    axes = expected if count else [k for k in expected if k not in ('count', 'numberOfItems')]
    examples = [('Grey', '22.4"W', 8), ('Grey', '22.4"W', 2)] if count else [
        ('Red', '24"', None), ('Red', '30"', None)]
    for variant, (color, size, number) in zip(item['variants'], examples):
        selected = {'size_name': size, 'color_name': color}
        if number:
            selected['number_of_items'] = str(number)
        variant['content'] = dict(variant_evidence=dict(dimensions=list(selected), values=selected),
                                  attributes={'Color': color, 'Size': size, 'Number of Items': '4'})
    # An old template may have selected *all* fields, even when the source has no Count.
    rows[0]['visible']['variantAttributeNames'] = list(fields)
    rows[1]['visible']['variantAttributeNames'] = fields[:1]
    rows.reverse()
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors'] and group['axes'] == axes
    assert all(row['visible']['variantAttributeNames'] == axes for row in rows)
    if not count:
        assert {'count', 'numberOfItems'}.isdisjoint(group['axes'])
    for row, (color, size, number) in zip(reversed(rows), examples):
        wire, _ = feed_item(listing() | row, schemas[PT], DEFAULT_VERSION, '')
        visible = wire['Visible'][PT]
        assert visible['variantAttributeNames'] == axes
        suffix = f' * {number} Pack' if number else ''
        if len(axes) == 1:
            assert visible[axes[0]] == f'{color} * {size}{suffix}'
        else:
            assert visible['color'] == color
            assert visible['size'] == (size if len(axes) == 3 else size + suffix)
        if len(axes) == 3:
            assert visible[axes[2]] == number and type(visible[axes[2]]) is int
        else:
            assert not {'count', 'numberOfItems'} & visible.keys()
        assert row['visible']['color'] == color
    saved = copy.deepcopy(rows)
    assert not plan(rows, basis, schemas)[0]['errors']
    assert not plan(rows, basis, schemas, apply=True)[0]['errors'] and rows == saved


def test_amazon_options_avoid_restricted_fields_and_protect_reviewed_values():
    rows, basis, schemas = rugs([('Grey', '22.4"W'), ('Red', '24"')], ['finish', 'pattern', 'shape'])
    props = sections(schemas[PT], PT)['visible']['properties']
    props.update(pattern={'type': 'string', 'enum': ['Solid']}, shape={'type': 'array', 'items': {'type': 'string'}})
    for child, row in zip(basis['items'][0]['variants'], rows):
        child['content']['attributes']['Finish'] = 'Matte'
        row['visible']['finish'] = 'Matte'
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors'] and group['axes'] == ['shape']
    assert rows[0]['visible']['shape'] == ['Grey * 22.4"W']
    assert all(r['visible']['finish'] == 'Matte' for r in rows)
    rows[0].update(variant_manual=True, variant_reviewed_fields=['shape'])
    rows[0]['visible']['shape'] = ['Operator label']
    plan(rows, basis, schemas, apply=True)
    assert rows[0]['visible']['shape'] == ['Operator label']


def test_amazon_options_reject_fractional_count_without_using_stock_or_another_child():
    rows, basis, schemas = rugs([('Grey', '22.4"W'), ('Grey', '22.4"W')], ['color', 'size', 'count'])
    props = sections(schemas[PT], PT)['visible']['properties']
    props['count'] = {'type': 'integer'}
    props['variantAttributeNames']['maxItems'] = 3
    for variant, row, number in zip(basis['items'][0]['variants'], rows, [8, '2.5']):
        row.update(target_stock=10)
        row['visible'].update(count=7, variantAttributeNames=[])
        evidence = variant['content']['variant_evidence']
        evidence['dimensions'].append('number_of_items')
        evidence['values']['number_of_items'] = number
    group, = plan(rows, basis, schemas, apply=True)
    assert group['axes'] == ['color', 'size', 'count']
    assert rows[0]['visible']['count'] == 8 and 'count' not in rows[1]['visible']
    assert {e['platform_sku'] for e in group['errors']} == {'SKU-1'}
    assert all(r['target_stock'] == 10 for r in rows)


@pytest.mark.parametrize('source,menu,expected', [
    (['color'], ['color', 'size', 'numberOfItems'], {'color': 'Grey'}),
    (['size'], ['color', 'size', 'numberOfItems'], {'size': '22.4"W'}),
    (['number_of_items'], ['color', 'size', 'numberOfItems'], {'numberOfItems': 8}),
    (['number_of_items'], ['numberOfItems'], {'numberOfItems': 8}),
    (['color', 'number_of_items'], ['color', 'size'], {'color': 'Grey * 8 Pack'}),
    (['color', 'number_of_items'], ['color', 'size', 'numberOfItems'], {'color': 'Grey', 'numberOfItems': 8}),
    (['size', 'number_of_items'], ['color', 'size'], {'size': '22.4"W * 8 Pack'}),
    (['color', 'size', 'number_of_items'], ['size', 'numberOfItems'], {'size': 'Grey * 22.4"W', 'numberOfItems': 8}),
    (['color', 'size', 'number_of_items'], ['color', 'numberOfItems'], {'color': 'Grey * 22.4"W', 'numberOfItems': 8}),
    (['size'], ['color', 'finish'], {'finish': '22.4"W'}),
    (['color'], ['size', 'finish'], {'finish': 'Grey'}),
    (['size'], ['color'], {}),
])
def test_amazon_intersection_removes_template_axes_and_matches_feed(source, menu, expected):
    rows, basis, schemas = family()
    item = basis['items'][0]
    item['source'] = 'Amazon_CA'
    props = sections(schemas[PT], PT)['visible']['properties']
    props.update(size={'type': 'string'}, finish={'type': 'string'}, numberOfItems={'type': 'integer'})
    props['variantAttributeNames'].update(maxItems=3, items={'enum': menu})
    for row, variant, color, size, n in zip(rows, item['variants'], ['Grey', 'Red'], ['22.4"W', '24"'], [8, 2]):
        # All details exist, but only actual options are dimensions.
        attrs = dict(color=color, size=size, number_of_items=n)
        variant['content'] = dict(attributes=attrs, variant_evidence=dict(
            dimensions=source, values={k: attrs[k] for k in source}))
        row['visible']['variantAttributeNames'] = menu.copy()
    rows[0].update(variant_manual=True)  # A primary edit is not an axis confirmation.
    group, = plan(rows, basis, schemas, apply=True)
    assert group['axes'] == list(expected)
    assert all(r['visible']['variantAttributeNames'] == list(expected) for r in rows)
    if not expected:
        assert group['errors']  # No custom field: never repurpose Color to hold a Size.
        return
    assert not group['errors']
    wire, _ = feed_item(listing() | rows[0], schemas[PT], DEFAULT_VERSION, '')
    visible = wire['Visible'][PT]
    assert visible['variantAttributeNames'] == list(expected)
    assert {k: visible[k] for k in expected} == expected
    assert plan(rows, basis, schemas)[0]['axes'] == list(expected)


def test_reviewed_axes_preserved_but_legacy_detail_counts_do_not_create_an_axis():
    rows, basis, schemas = rugs([('Grey', '22.4"W'), ('Red', '24"')], ['color', 'size', 'count'], theme=False)
    props = sections(schemas[PT], PT)['visible']['properties']
    props.update(count={'type': 'integer'})
    props['variantAttributeNames']['maxItems'] = 3
    for n, child in enumerate(basis['items'][0]['variants'], 1):
        child['content']['attributes']['Number of Items'] = n
    assert plan(rows, basis, schemas, apply=True)[0]['axes'] == ['color', 'size']
    for n, row in enumerate(rows, 1):
        row.update(variant_manual=True, variant_reviewed_fields=['variantAttributeNames', 'count'])
        row['visible'].update(variantAttributeNames=['color', 'size', 'count'], count=n)
    group, = plan(rows, basis, schemas, apply=True)
    assert group['axes'] == ['color', 'size', 'count']
    assert [r['visible']['count'] for r in rows] == [1, 2]


def beds(pairs, *, theme=True):
    rows, basis, schemas = family([color for color, _, _ in pairs])
    item = basis['items'][0]
    item['source'] = 'Amazon_CA'
    props = sections(schemas[PT], PT)['visible']['properties']
    props['color'] = {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1}
    props['size'] = {'type': 'string', 'enum': ['Full', 'Queen', 'Twin']}
    props['variantAttributeNames']['items']['enum'] = ['size', 'color']
    for variant, (color, size, dimensions) in zip(item['variants'], pairs):
        content = variant['content']
        content['attributes'].update({'Size': size, 'Product Dimensions': dimensions})
        if theme:
            content['variant_evidence'] = dict(dimensions=['size', 'color'],
                values={'size': size, 'color': color}, parent_asins=['B000000009'])
    return rows, basis, schemas


@pytest.mark.parametrize('theme', [True, False])
def test_only_colliding_pairs_get_one_common_measurement_in_the_feed(theme):
    rows, basis, schemas = beds([
        ('Black', 'Full', '75 x 54 x 12 inches'),
        ('Black', 'Queen', '80 x 60 x 10 inches'),
        ('Blue', 'Full', '75 x 54 x 12 inches'),
        ('Black', 'Full', '10"H x 75"L x 56.5"W'),
        ('Black', 'Full', '75 x 55 x 12 inches'),
    ], theme=theme)
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors'] and set(group['axes']) == {'size', 'color'}
    expected = ['Black (54)', 'Black', 'Blue', 'Black (56.5)', 'Black (55)']
    for row, label in zip(rows, expected):
        assert row['visible']['color'] == [label.split()[0]]
        wire, _ = feed_item(listing() | row, schemas[PT], DEFAULT_VERSION, '')
        visible = wire['Visible'][PT]
        assert visible['color'] == [label] and visible['size'] == row['visible']['size']
        assert visible['variantAttributeNames'] == group['axes']
    saved = copy.deepcopy(rows)
    assert not plan(rows, basis, schemas, apply=True)[0]['errors'] and rows == saved


@pytest.mark.parametrize('theme', [True, False])
def test_same_dimensions_and_packaging_do_not_hide_collisions_or_block_other_pairs(theme):
    rows, basis, schemas = beds([
        ('Black', 'Full', '75 x 54 x 12 inches'), ('Black', 'Full', '190.5 x 137.16 x 30.48 cm'),
        ('Blue', 'Full', '75 x 54 x 12 inches'), ('Blue', 'Full', '75 x 54 x 16 inches'),
        ('Black', 'Twin', ''), ('Black', 'Twin', ''),
    ], theme=theme)
    for n, variant in enumerate(basis['items'][0]['variants']):
        variant['content']['attributes']['Package Dimensions'] = f'{90+n} x 10 x 20 inches'
    group, = plan(rows, basis, schemas, apply=True)
    assert {e['platform_sku'] for e in group['errors']} == {'SKU-0', 'SKU-1', 'SKU-4', 'SKU-5'}
    assert [variant_value(r, 'color') for r in rows] == [
        ['Black'], ['Black'], ['Blue (12)'], ['Blue (16)'], ['Black'], ['Black']]


def test_manual_color_reserved_and_existing_label_collision_uses_next_dimension():
    rows, basis, schemas = beds([
        ('Black', 'Full', '75 x 54 x 12 inches'), ('Black', 'Full', '76 x 55 x 12 inches'),
        ('Black (76)', 'Full', '80 x 60 x 12 inches')])
    for row in rows:
        row.update(variant_manual=True)
        row['visible'].update(variantAttributeNames=['color', 'size'])
    rows[0].update(variant_reviewed_fields=['color'], variant_values={'color': ['Black']})
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors']
    assert [variant_value(r, 'color') for r in rows] == [['Black'], ['Black (55)'], ['Black (76)']]


def test_two_dimensions_and_individual_attributes_share_the_same_axis():
    rows, basis, schemas = beds([('Black', 'Full', '54"W x 75"L'), ('Black', 'Full', '')])
    basis['items'][0]['variants'][1]['content']['attributes'].update(
        {'Item Width': {'measure': 139.7, 'unit': 'cm'}, 'Item Length': '75 in'})
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors']
    assert [variant_value(r, 'color') for r in rows] == [['Black (54)'], ['Black (55)']]


def outdoor_chairs(axes):
    # Reproduce the 30 actual option combinations, including the one detail-only child.
    pairs = [(color, width, n) for color, widths in [
        ('Brown', (21.3, 22.4)), ('Grey', (21.3, 22.4)), ('Sandshell', (21.3, 22.4)),
        ('Dark Blue', (22.4,)), ('Black', (21.3,))]
        for width in widths for n in (2, 4, 6, 8) if not (width == 21.3 and color in ('Brown', 'Black') and n == 2)]
    rows, basis, schemas = family([c for c, _, _ in pairs])
    item = basis['items'][0]
    item['source'] = 'Amazon'
    props = sections(schemas[PT], PT)['visible']['properties']
    props['color'] = dict(type='string', title='Color', minLength=1, maxLength=600)
    props['count'] = dict(type='integer', title='Total Count', minimum=0, maximum=99999999999999)
    props['variantAttributeNames'] = dict(type='array', minItems=1, items=dict(type='string',
        enum=['collection', 'color', 'count', 'cushionColor', 'frameMaterial', 'multipackQuantity',
              'pattern', 'recommendedLocations']))
    for row, child, (color, width, n) in zip(rows, item['variants'], pairs, strict=True):
        size = f'{width}"W'
        depth = 25.8 if width == 21.3 else 24
        options = {'color': color, 'size': size, 'number_of_items': str(n)}
        evidence = dict(dimensions=list(options), values=options)
        if (color, width, n) == ('Sandshell', 21.3, 8):
            evidence = dict(dimensions=[], values={})
        child['content'] = dict(variant_evidence=evidence, attributes={
            'Color': color, 'Size': size, 'Number of Items': str(n),
            'Product Dimensions': f'{depth}"D x {size} x 36"H'})
        row.update(variant_manual=True, variant_reviewed_fields=['variantAttributeNames'],
                   variant_values={'color': f'{color} ({depth})'}, target_stock=10)
        row['visible'].update(color=color, variantAttributeNames=list(axes))
    return rows, basis, schemas, pairs


@pytest.mark.parametrize('axes', [[], ['color', 'count'], ['color']])
def test_chair_group_recovers_empty_selection_and_fills_unreviewed_cells(axes):
    rows, basis, schemas, pairs = outdoor_chairs(axes)
    expected = axes or ['color', 'count']
    if not axes:
        # During checkbox editing an empty selection is valid transient state.
        plan(rows, basis, schemas, apply=True, previous=copy.deepcopy({r['platform_sku']: r for r in rows}))
        assert all(r['visible']['variantAttributeNames'] == [] for r in rows)
    group, = plan_selection(rows, basis, None, schemas=schemas, apply=True)
    assert group['axes'] == expected and not group['errors']
    assert len(rows) == 30
    combinations = set()
    for row, (color, width, n) in zip(rows, pairs, strict=True):
        assert row['visible']['color'] == color and row['target_stock'] == 10
        wire, _ = feed_item(listing() | row, schemas[PT], DEFAULT_VERSION, '')
        visible = wire['Visible'][PT]
        assert visible['variantAttributeNames'] == expected
        label = f'{color} * {width}"W'
        if 'count' in expected:
            assert visible['count'] == n and type(visible['count']) is int
        else:
            label += f' * {n} Pack'
        assert visible['color'] == label
        combinations.add(tuple(visible[k] for k in expected))
    assert len(combinations) == 30
    saved = copy.deepcopy(rows)
    assert not plan(rows, basis, schemas)[0]['errors']
    assert not plan_selection(rows, basis, None, schemas=schemas, apply=True)[0]['errors']
    assert rows == saved


def test_chair_detail_only_child_keeps_group_axes_when_checked_alone():
    rows, basis, schemas, pairs = outdoor_chairs([])
    plan_selection(rows, basis, None, schemas=schemas, apply=True)
    index = pairs.index(('Sandshell', 21.3, 8))
    sku = rows[index]['platform_sku']
    saved = copy.deepcopy(rows)
    before = copy.deepcopy(basis)
    group, = plan_selection(rows, basis, [sku], schemas=schemas, apply=True)
    assert group['axes'] == ['color', 'count'] and not group['errors']
    assert rows == saved and basis == before
    # A missing value cannot be borrowed from the other 29 children.
    del basis['items'][0]['variants'][index]['content']['attributes']['Number of Items']
    group, = plan_selection(rows, basis, [sku], schemas=schemas, apply=True)
    assert any(e.get('platform_sku') == sku and e['path'] == 'visible.count' for e in group['errors'])
    assert 'count' not in rows[index]['visible']


def test_chair_group_respects_manual_cells_and_does_not_unlock_partial_selection():
    rows, basis, schemas, _ = outdoor_chairs([])
    saved = copy.deepcopy(rows)
    plan_selection(rows, basis, ['SKU-0', 'SKU-1'], schemas=schemas, apply=True)
    assert rows == saved
    for row in rows:
        row['visible']['variantAttributeNames'] = ['color', 'count']
    rows[0]['variant_reviewed_fields'].extend(['color', 'count'])
    rows[0]['variant_values']['color'] = 'Custom brown'
    rows[0]['visible']['count'] = 9
    group, = plan(rows, basis, schemas, apply=True)
    assert not group['errors']
    assert variant_value(rows[0], 'color') == 'Custom brown' and rows[0]['visible']['count'] == 9
    assert variant_value(rows[1], 'color') == 'Brown * 21.3"W' and rows[1]['visible']['count'] == 6

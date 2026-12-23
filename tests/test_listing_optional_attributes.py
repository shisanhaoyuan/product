"""Category-driven enrichment using local SKU evidence and offline Walmart schemas."""
import copy

from catalog.listing_generation import (fact_reference_exists, fill_discovery_attributes,
                                        fill_row, source_facts)
from catalog.walmart_canada import official_bundle
from catalog.walmart_listing_schema import feed_item, sections
from test_listing_generation import AI, PT, listing, spec


def test_material_from_sku_copy_and_confirmed_manufacturer_only():
    schema = spec()
    props = sections(schema, PT)['visible']['properties']
    props.update(material={'type':'array', 'items':{'type':'string','enum':['Steel','Cotton','Wood']}},
                 maker={'type':'string','title':'Manufacturer Name'})
    facts = {'content.copy': {'title': 'Wood-look Chair', 'features': ['Stainless steel frame'],
                             'description':'Cotton upholstery. For wooden floors.'},
             'content.attributes': {'Brand':'NewBrand', 'Manufacturer':'Actual Factory'}}
    audit = {}
    row, _ = fill_row(listing(), schema, facts, AI(), audit)
    assert row['visible']['material'] == ['Steel','Cotton']
    assert audit['visible.material']['refs'] == ['content.copy.features.0','content.copy.description']
    assert row['visible']['maker'] == 'Actual Factory'
    facts['detail.attributes'] = {'Manufacturer Name':'Conflicting Factory'}
    assert 'maker' not in fill_row(listing(), schema, facts, AI(), {})[0]['visible']
    facts.pop('detail.attributes')
    facts['content.attributes'].pop('Manufacturer')
    facts['content.copy']['description'] = 'Manufacturer: Seller'
    assert 'maker' not in fill_row(listing(), schema, facts, AI(), {})[0]['visible']


def test_semantic_recommendation_activates_followup_required_field():
    schema = spec()
    visible = sections(schema, PT)['visible']
    visible['properties'].update(style={'type':'string','enum':['Modern'], 'comments':'@group=Recommended'},
                                 frameType={'type':'string','enum':['Solid']})
    visible['dependencies'] = {'style':['frameType']}
    class Model(AI):
        def query(self, purpose, payload):
            self.calls.append(purpose)
            key, value = ('visible.style','Modern') if purpose == 'recommended_attributes' else ('visible.frameType','Solid')
            assert key in payload['fields']
            return dict(source_sku='W1', actions=[dict(field=key, value=value, kind='source',
                refs=['content.copy.features.0'], reason='本行卖点', confidence=.98)])
    ai = Model()
    row = listing()
    row['visible']['assembledProductHeight'] = {'measure':32, 'unit':'in'}
    result, _ = fill_row(row, schema, {'content.shipping_weight':'4.5',
        'content.copy':{'features':['Modern design with solid frame']}}, ai, {})
    assert result['visible']['style'] == 'Modern' and result['visible']['frameType'] == 'Solid'
    assert result['orderable']['ShippingWeight'] == 4.5
    assert ai.calls == ['recommended_attributes','required_attributes']


def test_bedding_uses_official_ca_fields_and_preserves_localization_on_export():
    bundle = official_bundle()
    schema = bundle['specs']['Bedding']
    row = listing()
    row['product_type'] = 'Bedding'
    row['visible']['color'] = ['Blue']
    facts = {
        'content.attributes': {'Colour': 'Blue', 'Pillow Size': 'Queen',
                               'Material Type': 'Cotton', 'Is Set': False,
                               'Fabric Type': '60% Cotton, 40% Polyester',
                               'Thread Count': '400', 'Fill Material': 'Down',
                               'Special Features': ['Removable Cover', 'Zipper']},
        'content.copy': {'description': '<p>Theme: Floral</p><p>Bed Style: Platform Bed</p>',
                         'features': ['Care Instructions: Machine Wash']},
        'verified_source': {'copy': {'raw_attributes': {'Occasion': {'value':'Wedding'}}}}}
    audit = {}
    for section, shape in sections(schema, 'Bedding').items():
        fill_discovery_attributes(row, shape, facts, audit, section=section)
    v = row['visible']
    assert v['threadCount'] == 400 and v['isSet'] == 'No'
    assert v['bedPillowSize'] == ['Queen'] and 'bedSize' not in v
    assert v['material'] == ['Cotton'] and v['fillMaterial'] == ['Down']
    assert v['theme'] == ['Floral'] and v['occasion'] == ['Wedding']
    assert v['fabricCareInstructions'] == ['Machine Wash']
    assert v['colorCategory'] == ['Blue']
    assert all(fact_reference_exists(facts, ref) for field in audit.values() for ref in field['refs'])
    item, _ = feed_item(row, schema, bundle['version'], '')
    assert item['Orderable']['features'] == [{'en':'Removable Cover'}, {'en':'Zipper'}]
    assert item['Visible']['Bedding']['fabricContent'] == [
        {'materialName': {'en': 'Cotton'}, 'materialPercentage': 60},
        {'materialName': {'en': 'Polyester'}, 'materialPercentage': 40}]


def test_new_category_fields_match_by_key_or_label_only_for_this_child():
    source = {'source': 'Amazon', 'variants': [
        {'sku':'W1', 'source_facts': {'raw_attributes': {'Weave Type': 'satin', 'Closure Type':'Zipper'}}},
        {'sku':'W2', 'source_facts': {'raw_attributes': {'Weave Type': 'Twill', 'Pocket Depth':'22 in'}}}]}
    facts = source_facts(source, {}, {'sku':'W1', 'content':{'attributes':{'Loops':'4'}}})
    schema = spec()
    props = sections(schema, PT)['visible']['properties']
    props.update(weave_type={'type':'string', 'enum':['Satin','Twill']},
                 fastening={'title':'Closure Type', 'type':'array','items':{'type':'string'}},
                 loops={'type':'integer'}, pocketDepth={'type':'string'})
    row, audit, ai = listing(), {}, AI()
    row['orderable']['ShippingWeight'] = 2
    row['visible']['assembledProductHeight'] = {'measure': 32, 'unit':'in'}
    result, errors = fill_row(row, schema, facts, ai, audit)
    assert not errors and not ai.calls
    assert result['visible']['weave_type'] == 'Satin'
    assert result['visible']['fastening'] == ['Zipper']
    assert result['visible']['loops'] == 4 and 'pocketDepth' not in result['visible']
    assert audit['visible.weave_type']['refs'] == ['verified_source.raw_attributes.Weave Type']
    assert fill_row(result, schema, facts, ai, audit)[0] == result


def test_ambiguous_unsupported_manual_and_business_fields_are_not_opted_in():
    row = listing()
    row['visible']['theme'] = 'Operator choice'
    row['variant_reviewed_fields'] = ['pattern']
    audit = {'visible.collection': {'manual_locked': True}}
    before = copy.deepcopy(row)
    attrs = {'Theme':'Coastal', 'Pattern':'Striped', 'Collection':'Summer',
             'Finish':'Matte', 'Thread Count':'400', 'Material':'Silk', 'Price':'100',
             'Fabric Content':'40% Silk', 'Shape':'Unknown', 'Frame Style':'Best Seller',
             'Disclosure':'No', 'Warranty Text':'Two years', 'Features':'OldBrand Cushion',
             'Closure Type':'Zipper', 'Pocket Depth':'Unknown', 'Bed Size':'Queen'}
    facts = {'content.attributes': attrs, 'source_brands':['OldBrand'],
             'detail.attributes': {'Thread Count':'200'}}
    props = {k:{'type':'string'} for k in ('theme','pattern','collection','finish','shape',
             'frameStyle','disclosure','warrantyText','features','closureType','pocketDepth','price')}
    props.update(material={'enum':['Linen']}, threadCount={'type':'integer'},
                 fabricContent={'type':'array','items':{'type':'object'}})
    shape = {'properties': props, 'dependencies': {'finish':['missingFinishDetails'],
                                                  'closureType':['missingClosureDetails']}}
    fill_discovery_attributes(row, shape, facts, audit)
    assert row == before
    assert list(audit) == ['visible.collection']


def test_dimensions_require_units_and_conflicting_source_details_are_skipped():
    row, audit = listing(), {}
    measurement = {'type':'object', 'properties': {
        'measure': {'type':'number'}, 'unit': {'enum':['in']}}}
    props = {'pocketDepth': measurement, 'seatHeight': measurement, 'seatWidth': measurement,
             'adjustments': {'type':'array', 'items':{'type':'boolean'}},
             'frameStyle': {'type':'string'}, 'countPerPack': {'type':'integer'}}
    facts = {'detail.description': '<p>Pocket Depth: 25.4 cm</p><p>Seat Height: 32</p>',
             'detail.characteristics': ['Seat Width: 12 inches', 'Frame Style: Modern'],
             'detail.ProductAttributeList': [
                 {'AttributeNameEn':'Frame Style', 'AttributeValue':'Classic'},
                 {'AttributeNameEn':'Units per Pack', 'AttributeValue':'4'}],
             'verified_source': {'raw_attributes': {'Adjustments': [False]}}}
    fill_discovery_attributes(row, {'properties':props}, facts, audit)
    assert row['visible']['pocketDepth'] == {'measure':10, 'unit':'in'}
    assert row['visible']['seatWidth'] == {'measure':12, 'unit':'in'}
    assert row['visible']['adjustments'] == [False]
    assert row['visible']['countPerPack'] == 4
    assert 'seatHeight' not in row['visible'] and 'frameStyle' not in row['visible']
    assert all(fact_reference_exists(facts, ref) for field in audit.values() for ref in field['refs'])

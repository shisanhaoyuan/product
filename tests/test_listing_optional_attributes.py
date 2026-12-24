"""Category-driven enrichment using local SKU evidence and offline Walmart schemas."""
import copy
import json

from catalog.listing_generation import (fact_reference_exists, fill_discovery_attributes,
                                        fill_row, source_facts)
from catalog.walmart_canada import official_bundle
from catalog.walmart_listing_schema import feed_item, sections
from test_listing_generation import AI, PT, listing, spec
from test_giga import settings
from test_giga_prelisting import warehouse
from test_walmart_accounts import vault
from test_walmart_publishing import publishing, ready, submission


def test_material_from_sku_copy_and_manufacturer_from_unbranded_product_type():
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
    assert row['visible']['maker'] == 'Chairs'
    assert audit['visible.maker']['kind'] == 'user_rule'
    assert audit['visible.maker']['product_type'] == PT


def test_manufacturer_overrides_legacy_review_and_supplier_without_changing_mpn():
    schema = spec()
    shape = sections(schema, PT)
    shape['visible']['properties'].update(manufacturerName={'type':'string'}, manufacturerPartNumber={'type':'string'})
    shape['visible']['required'].append('manufacturerName')
    shape['orderable']['properties']['manufacturer'] = {'type':'string'}
    row = listing()
    row.update(variant_manual=True, variant_reviewed_fields=['manufacturerName'])
    row['visible'].update(manufacturerName='OldBrand', manufacturerPartNumber='Keep-123')
    row['orderable']['manufacturer'] = 'NewBrand'
    facts = {'source_brand':'OldBrand', 'detail.manufacturerName':'OldBrand',
             'content.copy':{'title':'OldBrand Chair'}, 'content.attributes':{'Manufacturer':'OldBrand'}}
    audit = {'visible.manufacturerName': {'kind':'manual', 'manual_locked': True}}
    result, issues = fill_row(row, schema, facts, AI(), audit)
    assert not any('manufacturer' in i['path'] for i in issues)
    assert result['visible']['manufacturerName'] == result['orderable']['manufacturer'] == 'Chairs'
    assert result['visible']['manufacturerPartNumber'] == 'Keep-123'
    assert audit['visible.manufacturerName']['previous_value'] == 'OldBrand'
    assert audit['visible.manufacturerName']['kind'] == 'user_rule'


def test_no_brand_fallback_when_product_type_is_a_brand_or_field_is_too_short():
    schema = spec()
    shape = sections(schema, PT)['visible']
    shape['properties']['manufacturer_name'] = {'type':'string'}
    row = listing()
    row['visible']['manufacturer_name'] = 'OldBrand'
    result, issues = fill_row(row, schema, {'source_brand':PT}, AI(), {})
    assert 'manufacturer_name' not in result['visible']
    assert not any('manufacturer_name' in i['path'] for i in issues)
    shape['required'].append('manufacturer_name')
    shape['properties']['manufacturer_name']['maxLength'] = 2
    result, issues = fill_row(row, schema, {}, AI(), {})
    assert 'manufacturer_name' not in result['visible']
    assert any(i['path'] == 'visible.manufacturer_name' and '无品牌' in i['message'] for i in issues)


def test_manufacturer_save_reopen_and_pre_upgrade_submission(publishing):
    client, catalog, _, _, batch, base, remote = publishing
    props = sections(remote.schema, PT)['visible']['properties']
    props.update(manufacturerName={'type':'string'}, manufacturerPartNumber={'type':'string'})
    doc = ready(publishing)
    for row in doc['rows']:
        row['visible'].update(manufacturerName=row['visible']['brand'], manufacturerPartNumber='Part-12')
    result = client.patch(base, json={key:doc[key] for key in ('revision','version','rows')})
    assert result.status_code == 200, result.text
    saved = client.get(base).json()
    for row in saved['rows']:
        assert row['visible']['manufacturerName'] == PT
        assert row['visible']['manufacturerPartNumber'] == 'Part-12'
    checked = client.post(base+'/validate', json={'revision':saved['revision']}).json()
    sku = checked['rows'][0]['platform_sku']
    with catalog.connect() as db:
        report = json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents WHERE batch_id=?',
                                      (batch['id'],)).fetchone()[0])
        visible = report['payloads'][sku]['Visible'][PT]
        assert visible['manufacturerName'] == PT
        visible['manufacturerName'] = 'OldBrand'
        db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',
                   (json.dumps(report), batch['id']))
    response = client.post(base+'/submit', json=submission(checked))
    assert response.status_code == 409 and '制造商' in response.text
    assert not remote.posts


def test_ca_manufacturer_keywords_survive_localized_export_without_brand():
    from catalog.listing_optional_attributes import fill_manufacturer, manufacturer_payload_matches
    bundle = official_bundle()
    pt = 'Animal Accessories'
    schema = bundle['specs'][pt]
    row = listing()
    row['product_type'] = pt
    row['visible']['brand'] = 'Animal'
    row['orderable']['manufacturer'] = 'Original Brand'
    fill_manufacturer(row, sections(schema, pt), ['Original Brand'], {})
    item, _ = feed_item(row, schema, bundle['version'], '')
    assert item['Orderable']['manufacturer'] == {'en':'Accessories'}
    assert manufacturer_payload_matches(row, schema, item, ['Original Brand'])
    item['Orderable']['manufacturer']['en'] = 'Animal'
    assert not manufacturer_payload_matches(row, schema, item, ['Original Brand'])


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

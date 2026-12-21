"""End-to-end dimension and compound color policy, with no network access."""
import copy

import pytest

from catalog.listing_generation import fill_row, inch_copy, mapped_value
from catalog.listing_repair import repair_row
from catalog.listing_variants import plan, source_value, variant_value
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
    assert labels==['Red / White','Red / White**20 x 10 x 30 in','Black']
    saved=copy.deepcopy(rows)
    assert not plan(rows,basis,schemas,apply=True)[0]['errors'] and rows==saved
    for row,label in zip(rows,labels):
        data=listing()|row
        entry,_=feed_item(data,schemas[PT],DEFAULT_VERSION,'')
        assert entry['Visible'][PT]['color']==label

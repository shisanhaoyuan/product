"""新版 Amazon 折叠表格、字段映射及运费缺失回归。"""
from pathlib import Path
from decimal import Decimal
import pytest
from catalog.listing_source_evidence import amazon_details
from catalog.listing_generation import mapped_value
from catalog.amazon_pricing import price_plan, display_shipping
from test_amazon_pricing import capture
from test_prelisting import local
from test_listing_variant_rules import setup_rules
from catalog.listing_variants import plan
import json

FIXTURE = Path(__file__).parent/'fixtures/amazon/b0bm9kghbd-collapsed-details.html'


def test_collapsed_facts_supply_dimensions_instead_of_default_22():
    facts = amazon_details(FIXTURE.read_text(), 'B0BM9KGHBD')
    attrs = facts['content.attributes']
    assert attrs['Color'] == 'Grey'
    assert attrs['Number of Drawers'] == '3'
    assert attrs['Item Length'] == '13.8 inches'
    for key, value, unit in [('assembledProductDepth',13.8,'in'),('assembledProductLength',13.8,'in'),
                             ('assembledProductWidth',17.7,'in'),('assembledProductHeight',26.8,'in'),
                             ('assembledProductWeight',28.7,'lb')]:
        schema={'type':'object','properties':{'unit':{'enum':[unit]},'measure':{'type':'number'}},'required':['unit','measure']}
        assert mapped_value(key,schema,facts)[0] == dict(unit=unit,measure=value)


def test_conflicting_measurements_and_package_dimensions_are_not_guessed():
    schema={'type':'object','properties':{'unit':{'enum':['in']},'measure':{'type':'number'}}}
    for attrs in [{'Package Dimensions':'13 x 17 x 26 inches'},
                  {'Item Dimensions':'13 x 17 x 26'},
                  {'Item Height':'22 inches','Product Height':'26 inches'}]:
        assert mapped_value('assembledProductHeight',schema,{'content.attributes':attrs})[0] is None
    attrs = {'Item Height':'22 inches','Product Dimensions':'13"D x 17"W x 26"H'}
    assert mapped_value('assembledProductHeight',schema,{'content.attributes':attrs})[0] == dict(unit='in',measure=26)


def test_selected_color_replaces_default_color_alias():
    html=FIXTURE.read_text()+'<div id="jiwu-attributes">{"color_name":"Black"}</div>'
    facts=amazon_details(html,'B0BM9KGHBD')
    assert mapped_value('color',{'type':'string'},facts)[0]=='Black'


# 插件回传空占位时仍继续读取页面原始副标题节点。
def test_empty_plugin_subtitle_falls_back_to_amazon_subtitle_node():
    html='''<input id="ASIN" value="B0B659R165">
    <span id="productTitle">Nightstand</span>
    <div id="jiwu-subtitle">""</div>
    <div id="productSubtitle">Night Stand with 3 Storage Drawers</div>'''
    facts=amazon_details(html,'B0B659R165')
    assert facts['content.copy']['subtitle']=='Night Stand with 3 Storage Drawers'


# Amazon's current title differentiator block is the actual subtitle source.
def test_amazon_title_differentiator_is_captured():
    html='''<input id="ASIN" value="B0B659R165">
    <div id="titleSection"><span id="productTitle">ADORNEVE Black Nightstand</span>
    <div class="dp-title-differentiators"><span>Night Stand with 3 Storage Drawers</span></div></div>
    <input id="productTitle" value="Amazon hidden share title">'''
    facts=amazon_details(html,'B0B659R165')
    assert facts['content.copy']['title']=='ADORNEVE Black Nightstand'
    assert facts['content.copy']['subtitle']=='Night Stand with 3 Storage Drawers'


def test_category_and_weight_do_not_pollute_distinct_observed_colors():
    attrs=[{'Color':'Grey','category':'Home & Kitchen > Furniture','Item Weight':'28.7 pounds'},
           {'Color':'Black','category':'Home & Kitchen > Bedroom','Item Weight':'30 pounds'}]
    rows,basis,schemas=setup_rules(attrs,{'color':{'type':'string'}})
    result=plan(rows,basis,schemas,apply=True)[0]
    assert not result['errors']
    assert [r['visible']['color'] for r in rows]==['Grey','Black']


@pytest.mark.parametrize('shipping,expected,price', [('9.99','9.99','116.99'),('0.00','0.00','102.99'),
    (None,None,'102.99'),('',None,'102.99'),('-1',None,'102.99')])
def test_new_prices_include_known_shipping_and_old_snapshots_keep_their_price(local,shipping,expected,price):
    _,catalog=local
    with catalog.connect() as db:
        record=db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        product=json.loads(record['data_json']);variant=product['variants'][0]
        capture(db,record['id'],variant['sku'],variant['asin'],shipping=shipping)
        result=price_plan(db,record['id'],product,variant,Decimal('1.4'))
        assert result['shipping_fee']==expected
        assert result['price']==price
        basis={'items':[{'listing_id':record['id'],'source':'Amazon','asin':product.get('asin'),
                         'variants':[{'sku':variant['sku'],'asin':variant['asin'],'price':'123.45'},
                                     {'sku':'unmatched','asin':'B000000099','price':'54.32'}]}]}
        display_shipping(db,basis)
        assert basis['items'][0]['variants'][0]['shipping_fee']==expected
        assert basis['items'][0]['variants'][0]['price']=='123.45'
        assert basis['items'][0]['variants'][1]['shipping_fee'] is None


# 当前 ASIN 页面主标题下的副标题也要完整进入来源文案。
def test_amazon_subtitle_is_captured_as_separate_copy_fact():
    html='''<input id="ASIN" value="B0B659R165">
    <span id="productTitle">ADORNEVE Black Nightstand with Charging Station &amp; Drawers</span>
    <div id="productSubtitle">Night Stand for Bedroom, End Table with Hutch &amp; 3 Storage Drawers</div>'''
    facts=amazon_details(html,'B0B659R165')
    assert facts['content.copy']['title']=='ADORNEVE Black Nightstand with Charging Station & Drawers'
    assert facts['content.copy']['subtitle']=='Night Stand for Bedroom, End Table with Hutch & 3 Storage Drawers'

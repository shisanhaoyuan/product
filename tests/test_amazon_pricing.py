import json
from decimal import Decimal
from pathlib import Path

import pytest
from catalog.amazon_pricing import price_plan
from test_prelisting import local, inputs, product, create


@pytest.mark.parametrize('basis,multiplier,expected', [
    ('95.99', '1.4', '134.99'), ('80.99', '1.4', '113.99'),
    ('10', '1.4', '14.99'), ('9.99', '1', '9.99'),
    ('9.99', '1.0005', '9.99'),
])
def test_automatic_selling_price_ends_in_99_without_rounding_up_dollar(basis, multiplier, expected):
    from catalog.amazon_pricing import selling_price
    assert str(selling_price(Decimal(basis), Decimal(multiplier))) == expected


@pytest.mark.parametrize('references,original,expected', [
    ('', None, '113.99'), ('70.99', None, '113.99'), ('80.99', None, '113.99'),
    ('70.99 95.99', '95.99', '113.99'), ('95.99 105.99', None, '113.99'),
])
def test_fulfillment_prices_use_current_price_regardless_of_reference(local, references, original, expected):
    from catalog.source_capture import amazon_source
    from test_source_capture import page, verified_offer as offer
    _, catalog = local
    with catalog.connect() as db:
        row = db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        p = json.loads(row['data_json']); v = p['variants'][0]
        markup = offer(price='80.99', original='95.99').replace(
            '$95.99', ' '.join('$' + value for value in references.split()))
        quote = amazon_source(page(v['asin'], markup), v['asin'])
        assert quote['price'] == '80.99'
        assert quote['original_price'] == original
        capture(db, row['id'], v['sku'], **quote)
        result = price_plan(db, row['id'], p, v, Decimal('1.4'))
        assert result['price'] == expected
        assert not result['capture_required']


@pytest.mark.parametrize('extra_prices', [
    '',
    '<span class="a-price"><span class="a-offscreen">$70.99</span></span>'
    '<span class="a-text-price"><span class="a-offscreen">$90.99</span></span>',
])
def test_canadian_struck_price_does_not_replace_current_fulfillment_price(local, extra_prices):
    from catalog.source_capture import amazon_source
    _, catalog = local
    with catalog.connect() as db:
        row = db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        p = json.loads(row['data_json']); v = p['variants'][0]
        p['source'] = 'Amazon_CA'
        html = Path(__file__).with_name('fixtures').joinpath('amazon_ca_unit_price.html').read_text()
        html = html.replace('B0FRG4YN3M', v['asin']).replace(
            '<div id="corePriceDisplay_desktop_feature_div">',
            '<div id="corePriceDisplay_desktop_feature_div">' + extra_prices)
        html = html.replace('<div id="corePriceDisplay_desktop_feature_div">',
            '<div tabular-attribute-name="Ships from">Amazon.ca</div><div id="availability">In Stock</div>'
            '<div id="corePriceDisplay_desktop_feature_div">')
        quote = amazon_source(html, v['asin'], 'CA')
        assert quote['original_price'] == '95.99'
        assert quote['price'] == (None if extra_prices else '80.99')
        capture(db, row['id'], v['sku'], **quote)
        result = price_plan(db, row['id'], p, v, Decimal('1.4'))
        assert result['original'] is None
        assert result['price'] == (None if extra_prices else '113.99')
        assert result['capture_required'] == bool(extra_prices)


def capture(db, lid, sku, asin, original='72.89', **extra):
    data = dict(asin=asin, currency='USD', original_price=original, price='63.99',
                shipping='8.00', delivery_location='New York 10001') | extra
    db.execute('INSERT INTO source_captures VALUES(?,?,?,?,?,?,?)',
               ('test-capture', lid, sku, asin, '2026-11-20T10:00:00Z', None, json.dumps(data)))


@pytest.mark.parametrize('sale,unit,shipping,multiplier,expected', [
    ('29.99', '5.00', None, '1', None),
    ('28.99', '4.83', None, '1', None),
    ('29.99', '5.00', '5.50', '1.4', None),
])
def test_canadian_legacy_unit_reference_is_ignored_without_rewriting_receipt(
        local, sale, unit, shipping, multiplier, expected):
    client, catalog = local
    with catalog.connect() as db:
        row = db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        product = json.loads(row['data_json'])
        product['source'] = 'Amazon_CA'
        variant = product['variants'][0]
        capture(db, row['id'], variant['sku'], variant['asin'], original=unit, price=sale,
                currency='CAD', delivery_location='M5V 3L9', original_price_state='verified',
                offer_scope='main_offer', reference_scope='main_offer_reference', shipping=shipping)
        plan = price_plan(db, row['id'], product, variant, Decimal(multiplier))
        assert plan['original'] is None and plan['price'] == expected
        assert plan['legacy_offer'] and plan['price_source'] == 'NONE' and not plan['error']
        assert plan['shipping_fee'] is None
    quote = client.get(f"/api/products/{row['id']}/source-capture", params={'variant_sku': variant['sku']}).json()
    assert quote['original_price'] is None and quote['basis_price'] == sale
    with catalog.connect() as db:
        assert json.loads(db.execute("SELECT data_json FROM source_captures WHERE id='test-capture'").fetchone()[0])['original_price'] == unit


def test_only_selected_editable_auto_prices_are_repaired():
    from catalog.amazon_pricing import repair_draft_prices
    from catalog.walmart_publishing import EDITABLE
    variants = [dict(platform_sku=sku, original='5.00', base='7.00', source_price='29.99', price='9.99')
                for sku in ('auto', 'manual', 'published', 'other')]
    basis = dict(multiplier='1.4', items=[dict(source='Amazon_CA', variants=variants)])
    rows = [dict(platform_sku=v['platform_sku'], orderable=dict(price=9.99, msrp=19.99)) for v in variants]
    rows[1]['orderable'] = dict(price=55, msrp=99)
    changes = repair_draft_prices(basis, rows, {'published': {'status': 'published'}}, EDITABLE,
                                  {'auto', 'manual', 'published'})
    assert [x['platform_sku'] for x in changes] == ['auto', 'manual']
    assert rows[0]['orderable'] == dict(price=44.99, msrp=89.99)
    assert rows[1]['orderable'] == dict(price=55, msrp=99)
    assert [v['original'] for v in variants] == [None, None, '5.00', '5.00']
    assert [r['orderable']['price'] for r in rows[2:]] == [9.99, 9.99]


def test_latest_verified_capture_overrides_erp_and_old_facts(local):
    client, catalog = local
    with catalog.connect() as db:
        row = db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        p=json.loads(row['data_json']);v=p['variants'][0]
        capture(db,row['id'],v['sku'],v['asin'], fba_price=63.99, fba_shipping=8,
                price_source='FBA', selected_price=71.99)
        result=price_plan(db,row['id'],p,v,Decimal('1.4'))
        assert result['original'] is None and result['base']=='71.99'
        assert result['price']=='100.99' and result['landed']=='71.99'
        assert not result['capture_required']
    preview=client.post('/api/prelisting/preview',json=inputs(client,multiplier='1.4')).json()
    item=next(i for i in preview['items'] if i['sku']=='parent-0')
    assert item['variants'][0]['price']=='100.99'


@pytest.mark.parametrize('changes', [dict(price=None),dict(price='0'),dict(price='NaN'),
    dict(currency='EUR'),dict(delivery_location='Seattle 98101'),dict(offer_ambiguous=True),
    dict(price_source='NONE'),dict(offers_need_browser=True)])
def test_bad_capture_never_falls_back_to_erp_or_older_facts(local,changes):
    _,catalog=local
    with catalog.connect() as db:
        row=db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        p=json.loads(row['data_json']);v=p['variants'][0]
        capture(db,row['id'],v['sku'],v['asin'],**changes)
        result=price_plan(db,row['id'],p,v,Decimal('1.4'))
        assert result['price'] is None and result['capture_required'] and result['error']


def test_parent_capture_is_shared_only_with_unique_same_asin_child(local):
    _,catalog=local
    with catalog.connect() as db:
        row=db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        p=json.loads(row['data_json']);v=p['variants'][0];v['source_facts']={}
        capture(db,row['id'],'',p['asin'], fba_price=63.99, fba_shipping=8,
                price_source='FBA', selected_price=71.99)
        assert price_plan(db,row['id'],p,v,Decimal('1.4'))['price']=='100.99'
        other=v | {'sku':'other','asin':'B999999999'}
        assert price_plan(db,row['id'],p,other,Decimal('1.4'))['price'] is None
        p['variants'].append(v | {'sku':'duplicate'})
        assert price_plan(db,row['id'],p,v,Decimal('1.4'))['price'] is None


def test_missing_price_requests_capture_and_single_uses_parent_scope(local):
    _,catalog=local
    with catalog.connect() as db:
        row=db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        p=json.loads(row['data_json']);p['variants']=[];p['source_facts']={}
        result=price_plan(db,row['id'],p,p,Decimal('1.4'))
        assert result['capture_required'] and result['capture_sku']=='' and result['price'] is None


def test_auto_capture_overlay_does_not_invalidate_previously_complete_listing(local):
    from catalog.source_sync import sync_capture
    client,catalog=local
    with catalog.connect() as db:
        row=db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        p=json.loads(row['data_json']);v=p['variants'][0]
        result=dict(asin=v['asin'],seller='Seller A',original_price='72.89',price='63.99',shipping='0.00',
                    currency='USD',delivery_location='New York 10001',delivery='Delivery tomorrow',captured_at='2026-11-20T10:00:00Z')
        capture(db,row['id'],v['sku'],v['asin'], fba_price=63.99, fba_shipping=8,
                price_source='FBA', selected_price=71.99)
        sync_capture(catalog,db,row['id'],v['sku'],v['asin'],result,None)
    preview=client.post('/api/prelisting/preview',json=inputs(client,multiplier='1.4')).json()
    item=next(i for i in preview['items'] if i['sku']=='parent-0')
    assert item['status']=='ready', item['errors']
    assert item['variants'][0]['price']=='100.99'


@pytest.mark.parametrize('legacy', [True, False])
def test_legacy_warning_never_substitutes_for_target_price_or_other_evidence(legacy):
    from catalog.amazon_pricing import LEGACY_OFFER_ERROR
    from catalog.walmart_publishing import source_issues
    variant = dict(sku='child', stock='10', price=None, price_source='NONE',
                   error=LEGACY_OFFER_ERROR if legacy else '无有效报价')
    item = dict(source='Amazon', variants=[variant], errors=['child：' + variant['error']])
    for price in (None, '', 0, 'NaN', -5):
        assert source_issues(item, variant, target_price=price)
    assert bool(source_issues(item, variant, target_price=76.99)) == (not legacy)
    item['errors'].append('来源 ASIN 与当前商品不一致，请重新采集')
    assert item['errors'][-1] in source_issues(item, variant, target_price=76.99)


@pytest.mark.parametrize('current', ['85.49', None])
def test_old_quote_warns_only_for_ordinary_sale_and_never_prices_from_reference(local, current):
    _, catalog = local
    with catalog.connect() as db:
        row = db.execute("SELECT id,data_json FROM listings WHERE external_id='item-0'").fetchone()
        p = json.loads(row['data_json']); v = p['variants'][0]
        capture(db, row['id'], v['sku'], v['asin'], original='89.99', price=current, shipping='0.00')
        result = price_plan(db, row['id'], p, v, Decimal('1.4'))
        assert result['price'] is result['selected_price'] is None
        assert result['price_source'] == 'NONE'
        if current:
            assert result['legacy_offer'] and not result['capture_required'] and not result['error']
            assert '未区分 FBA/FBM' in result['price_reason']
        else:
            assert result['capture_required'] and result['error'] and not result.get('legacy_offer')

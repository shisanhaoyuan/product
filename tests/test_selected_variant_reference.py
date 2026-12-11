"""当前变体的划线价独立于会员现价，并严格隔离 ASIN 和币种。"""
import json
import pytest
from catalog.source_capture import amazon_source

ASIN = 'B0G1MZYCV5'


def page(reference, main=''):
    return f'<input id="ASIN" value="{ASIN}"><span id="glow-ingress-line2">10001</span><section id="catalog-main-offer">{main}</section>{reference}'


def reference(value='119.99', asin=ASIN, section='catalog-selected-variant-reference'):
    return f'<section id="{section}" data-asin="{asin}"><s><span class="a-offscreen">${value}</span></s></section>'


@pytest.mark.parametrize('section', ['catalog-selected-variant-reference', 'catalog-main-reference'])
def test_reference_alone_can_price_without_inventing_current_offer(section):
    result = amazon_source(page(reference(section=section)), ASIN)
    assert result['original_price'] == result['basis_price'] == '119.99'
    assert result['currency'] == 'USD'
    assert result.get('price') is None and result.get('seller') is None


@pytest.mark.parametrize('fragment', [reference(asin='B0G1MZDQTZ'), reference() + reference('139.99'), reference().replace('$119.99', 'CA$119.99')])
@pytest.mark.parametrize('section', ['catalog-selected-variant-reference', 'catalog-main-reference'])
def test_wrong_asin_conflicting_or_foreign_reference_not_used(fragment, section):
    fragment = fragment.replace('catalog-selected-variant-reference', section)
    assert not amazon_source(page(fragment), ASIN).get('original_price')


def test_prime_current_price_is_not_used_but_reference_survives():
    main = 'Prime exclusive price <span class="a-price"><span class="a-offscreen">$99.99</span></span><s><span class="a-offscreen">$119.99</span></s>'
    result = amazon_source(page('', main), ASIN)
    assert result['original_price'] == '119.99'
    assert result.get('price') is None


from test_amazon_import import local_import, new, action


@pytest.mark.parametrize('section', ['catalog-selected-variant-reference', 'catalog-main-reference'])
def test_reference_survives_import_and_drives_prelisting_price(local_import, section):
    from decimal import Decimal
    from catalog.amazon_pricing import price_plan
    client, catalog = local_import
    jid = new(client, ASIN)
    task = action(client, jid, 'claim')['task']
    markup = page(reference(section=section)) + '<h1 id="productTitle">Desk 55 Inch Vintage</h1>'
    action(client, jid, 'page', dict(**task, html=markup, source_url='https://www.amazon.com/dp/' + ASIN))
    lid = action(client, jid, 'finish')['result']['listing_ids'][0]
    item = catalog.get(lid)
    assert item['source_facts']['original_price'] == '119.99'
    variant = item['variants'][0]
    assert variant['source_facts']['original_price'] == '119.99'
    with catalog.connect() as db:
        result = price_plan(db, lid, item, variant, Decimal('1.4'))
    assert not result['error'], result
    assert result['original'] == '119.99' and result['price'] == '167.99'
    from catalog.listing_shared_collection import plan_amazon_sources
    basis = {'items': [{'listing_id': lid, 'source': 'Amazon', 'variants': [{
        **result, 'platform_sku': 'MYTEST01', 'asin': ASIN, 'sku': ASIN,
        'content': {'copy': {'title': 'Desk 55 Inch Vintage'},
                    'attributes': {'size': '55 Inch'}, 'images': ['saved-image.jpg']},
    }]}]}
    with catalog.connect() as db:
        targets, rows = plan_amazon_sources(db, basis, {}, {})
    assert targets == []  # 有原价和商品资料时，AI 生成直接复用，不再进入采集队列。
    assert rows['MYTEST01']['source_collection']['state'] == 'catalog'



# 旧采集快照没有记录是否检查过副标题时，触发一次来源采集以升级快照。
def test_legacy_complete_amazon_snapshot_is_recaptured_once_for_subtitle(local_import):
    from decimal import Decimal
    from catalog.amazon_pricing import price_plan
    from catalog.listing_shared_collection import plan_amazon_sources
    client, catalog = local_import
    jid = new(client, ASIN)
    task = action(client, jid, 'claim')['task']
    markup = page(reference(section='catalog-main-reference')) + '<h1 id="productTitle">Desk 55 Inch Vintage</h1>'
    action(client, jid, 'page', dict(**task, html=markup, source_url='https://www.amazon.com/dp/' + ASIN))
    lid = action(client, jid, 'finish')['result']['listing_ids'][0]
    item = catalog.get(lid)
    variant = item['variants'][0]
    with catalog.connect() as db:
        priced = price_plan(db, lid, item, variant, Decimal('1.4'))
        row = db.execute('SELECT id,data_json FROM source_captures WHERE listing_id=?', (lid,)).fetchone()
        capture = json.loads(row['data_json'])
        capture['listing_facts'].pop('capture_checks', None)
        db.execute('UPDATE source_captures SET data_json=? WHERE id=?', (json.dumps(capture), row['id']))
        basis = {'items': [{'listing_id': lid, 'source': 'Amazon', 'asin': ASIN, 'variants': [{
            **priced, 'platform_sku': 'MYTEST01', 'asin': ASIN, 'sku': ASIN,
            'content': {'copy': {'title': 'Desk 55 Inch Vintage', 'description': 'Desk'},
                        'attributes': {'Size': '55 Inch'}, 'images': ['saved-image.jpg']},
        }]}]}
        targets, _ = plan_amazon_sources(db, basis, {}, {})
        capture['listing_facts']['capture_checks'] = {'subtitle': True}
        db.execute('UPDATE source_captures SET data_json=? WHERE id=?', (json.dumps(capture), row['id']))
        targets_after_check, _ = plan_amazon_sources(db, basis, {}, {})
    assert [target['platform_sku'] for target in targets] == ['MYTEST01']
    assert targets_after_check == []

def test_live_regular_offer_is_not_erased_by_prime_signup_ad():
    """真实页面的普通价旁存在会员推广，不能因此清空普通价。"""
    from pathlib import Path
    markup = (Path(__file__).parent / 'fixtures/amazon/b0g1mzycv5-price.html').read_text()
    result = amazon_source(markup.replace('id="apex_desktop"', 'id="catalog-main-offer"'), ASIN)
    assert result['price'] == '119.99', result
    assert result.get('original_price') is None  # 变体卡片未经插件归一化，不从任意全页金额猜价。

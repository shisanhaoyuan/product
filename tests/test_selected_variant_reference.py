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
@pytest.mark.parametrize('amount', ['5.00', '29.99', '39.99'])
def test_old_plugin_reference_fragments_are_ignored(section, amount):
    main = '<span class="a-price"><span class="a-offscreen">$29.99</span></span>'
    result = amazon_source(page(reference(amount, section=section), main), ASIN)
    assert result['price'] == '29.99' and result.get('original_price') is None
    assert result['basis_price'] == '29.99' and result['web_adjustment'] == 0


@pytest.mark.parametrize('section', ['catalog-selected-variant-reference', 'catalog-main-reference'])
def test_reference_alone_cannot_price(section):
    result = amazon_source(page(reference(section=section)), ASIN)
    assert result['original_price'] is result['basis_price'] is None
    assert result['selected_price'] is None and result['stock'] == '0'
    assert result.get('price') is None and result.get('seller') is None


@pytest.mark.parametrize('fragment', [reference(asin='B0G1MZDQTZ'), reference() + reference('139.99'), reference().replace('$119.99', 'CA$119.99')])
@pytest.mark.parametrize('section', ['catalog-selected-variant-reference', 'catalog-main-reference'])
def test_wrong_asin_conflicting_or_foreign_reference_not_used(fragment, section):
    fragment = fragment.replace('catalog-selected-variant-reference', section)
    assert not amazon_source(page(fragment), ASIN).get('original_price')


def test_prime_current_price_and_struck_reference_are_not_used():
    main = 'Prime exclusive price <span class="a-price"><span class="a-offscreen">$99.99</span></span><s><span class="a-offscreen">$119.99</span></s>'
    result = amazon_source(page('', main), ASIN)
    assert result['selected_price'] is None and result['stock'] == '0'
    assert result.get('price') is None


from test_amazon_import import local_import, new, action


@pytest.mark.parametrize('section', ['catalog-selected-variant-reference', 'catalog-main-reference'])
def test_reference_cannot_drive_prelisting_price(local_import, section):
    from decimal import Decimal
    from catalog.amazon_pricing import price_plan
    client, catalog = local_import
    jid = new(client, ASIN)
    task = action(client, jid, 'claim')['task']
    markup = page(reference(section=section)) + '<h1 id="productTitle">Desk 55 Inch Vintage</h1>'
    action(client, jid, 'page', dict(**task, html=markup, source_url='https://www.amazon.com/dp/' + ASIN))
    lid = action(client, jid, 'finish')['result']['listing_ids'][0]
    item = catalog.get(lid)
    assert item['price'] is None and item['stock'] == '0'
    variant = item['variants'][0]
    assert variant['price'] is None and variant['stock'] == '0'
    with catalog.connect() as db:
        result = price_plan(db, lid, item, variant, Decimal('1.4'))
    assert result['error'] and result['capture_required']
    assert result['original'] is result['price'] is None
    from catalog.listing_shared_collection import plan_amazon_sources
    basis = {'items': [{'listing_id': lid, 'source': 'Amazon', 'variants': [{
        **result, 'platform_sku': 'MYTEST01', 'asin': ASIN, 'sku': ASIN,
        'content': {'copy': {'title': 'Desk 55 Inch Vintage'},
                    'attributes': {'size': '55 Inch'}, 'images': ['saved-image.jpg']},
    }]}]}
    with catalog.connect() as db:
        targets, rows = plan_amazon_sources(db, basis, {}, {})
    assert not targets
    assert 'Keepa' in rows['MYTEST01']['source_collection']['message']



# 副标题是可选补充；旧快照缺少副标题时也不应单独触发补采队列。
def test_legacy_complete_amazon_snapshot_does_not_recapture_only_for_subtitle(local_import):
    from decimal import Decimal
    from catalog.amazon_pricing import price_plan
    from catalog.listing_shared_collection import plan_amazon_sources
    client, catalog = local_import
    jid = new(client, ASIN)
    task = action(client, jid, 'claim')['task']
    from test_source_capture import verified_offer
    markup = page(reference(section='catalog-main-reference'), verified_offer()) + '<h1 id="productTitle">Desk 55 Inch Vintage</h1>'
    action(client, jid, 'page', dict(**task, html=markup, source_url='https://www.amazon.com/dp/' + ASIN))
    lid = action(client, jid, 'finish')['result']['listing_ids'][0]
    item = catalog.get(lid)
    variant = item['variants'][0]
    with catalog.connect() as db:
        priced = price_plan(db, lid, item, variant, Decimal('1.4'))
        basis = {'items': [{'listing_id': lid, 'source': 'Amazon', 'asin': ASIN, 'variants': [{
            **priced, 'platform_sku': 'MYTEST01', 'asin': ASIN, 'sku': ASIN,
            'content': {'copy': {'title': 'Desk 55 Inch Vintage', 'description': 'Desk'},
                        'attributes': {'Size': '55 Inch'}, 'images': ['saved-image.jpg']},
        }]}]}
        targets, _ = plan_amazon_sources(db, basis, {}, {})
    assert targets == []

def test_prime_price_label_and_unrelated_signup_ad_are_distinct():
    """明确标为会员专享时不取价；普通会员推广不影响普通报价。"""
    from pathlib import Path
    markup = (Path(__file__).parent / 'fixtures/amazon/b0g1mzycv5-price.html').read_text()
    main = markup.replace('id="apex_desktop"', 'id="catalog-main-offer"')
    result = amazon_source(main, ASIN)
    assert result['price'] is result['selected_price'] is None
    result = amazon_source(main.replace('Exclusive Prime price', 'Join Prime for free delivery'), ASIN)
    assert result['price'] == '119.99', result
    assert result.get('original_price') is None  # 变体卡片未经插件归一化，不从任意全页金额猜价。

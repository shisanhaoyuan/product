"""重复采集的最新报价覆盖旧价格，并隔离其他变体、旧任务及刊登售价。"""
from decimal import Decimal
from datetime import datetime, timezone
import pytest

from catalog.amazon_pricing import price_plan, purchase_cost, usable_quote
from catalog.models import ImportBundle, Listing
from catalog.source_capture import amazon_source, save_capture
from test_editing import local, detail
from test_source_capture import page, verified_offer as offer
from test_source_sync import seed
from test_amazon_import import local_import, import_market


def record(catalog, product, price, original, at, **overrides):
    """保存指定观察时间的本地模拟报价，不访问亚马逊或刊登接口。"""
    variant = product['variants'][0]
    markup = offer(price=price, original=original)
    if original is None:
        markup = markup.replace('<span class="a-price a-text-price"><span class="a-offscreen">$None</span></span>', '')
    market = 'CA' if product['source'] == 'Amazon_CA' else 'US'
    html = page(variant['asin'], markup)
    if market == 'CA':
        html = html.replace('10001', 'M5V 3L9')
    quote = amazon_source(html, variant['asin'], market) | overrides
    with catalog.connect() as db:
        return save_capture(catalog, db, product['id'], variant['sku'], variant['asin'], quote,
                            None, f"https://www.amazon.{'ca' if market == 'CA' else 'com'}/dp/{variant['asin']}", 'browser', observed_at=at)


def test_repeated_capture_updates_prices_aliases_and_pricing_basis(local):
    client, catalog = local
    seed(catalog)
    before = detail(client)
    record(catalog, before, '37.99', '43.99', '2027-01-01T00:00:00+00:00')
    record(catalog, before, '51.99', '60.99', '2027-01-02T00:00:00+00:00')
    current = detail(client)
    child = current['variants'][0]
    assert child['source_facts']['price'] == child['attributes']['source_price'] == '51.99'
    assert child['source_facts']['original_price'] is None and child['source_facts']['basis_price'] == 58.99
    assert current['source_facts']['price'] == '51.99'
    assert current['variants'][1]['source_facts'] == before['variants'][1]['source_facts']
    assert child['price'] == before['variants'][0]['price']
    with catalog.connect() as db:
        plan = price_plan(db, current['id'], current, child, Decimal('1.4'))
    assert plan['source_price'] == '51.99'
    assert plan['price'] == '82.99'


@pytest.mark.parametrize('shippers,kind,base,price', [
    (['Amazon.com'], 'FBA', '30.00', '42.99'),
    (['Garden Store'], 'FBM', '23.00', '32.99'),
    ([], 'WEB', '23.00', '32.99'),
    (['Garden Store', 'Amazon.com'], 'WEB', '23.00', '32.99'),
])
def test_web_price_only_adds_seven_for_confirmed_fba(local_import, shippers, kind, base, price):
    from test_source_capture import offer as ordinary_offer
    client, catalog = local_import
    lid = import_market(client, 'US', '37.99')
    child = catalog.get(lid)['variants'][0]
    assert child['source_facts']['price_source'] == 'FBA'
    asin = child['asin']
    markup = ordinary_offer(seller='Amazon.com', price='23.00', delivery='$5.99 delivery')
    markup += ''.join(f'<div tabular-attribute-name="Ships from">{s}</div>' for s in shippers)
    response = client.post(f'/api/products/{lid}/source-capture/browser', json={
        'variant_sku': child['sku'], 'source_url': 'https://www.amazon.com/dp/' + asin,
        'html': page(asin, markup + '<div id="availability">In Stock</div>')})
    response.raise_for_status()
    product = catalog.get(lid)
    child = product['variants'][0]
    facts = child['source_facts']
    assert child['stock'] == '10' and facts['price_source'] == kind
    assert facts['shipping'] == '5.99'
    if kind == 'WEB':
        assert facts['fba_price'] is facts['fbm_price'] is None
    assert purchase_cost(facts, 'US', asin)[0] == Decimal(base)
    with catalog.connect() as db:
        plan = price_plan(db, lid, product, child, Decimal('1.4'))
    assert not plan['capture_required'] and not plan['error']
    assert (plan['source_price'], plan['base'], plan['price']) == ('23.00', base, price)
    assert plan['shipping_fee'] == ('7.00' if kind == 'FBA' else '0.00')


def test_old_unknown_shipper_receipt_can_reuse_only_a_valid_regular_price(local_import):
    client, catalog = local_import
    lid = import_market(client, 'US', '37.99')
    product = catalog.get(lid)
    child = product['variants'][0]
    reason = '已取得商品价格，无法识别发货方（FBA/FBM）'
    receipt = record(catalog, product, '23.00', '43.99', '2030-01-01T00:00:00+00:00',
                     price_source='NONE', price_reason=reason, selected_price=None, web_adjustment=None,
                     fulfillment=None, fba_price=None, fba_shipping=None, basis_price=None,
                     status='partial', issues=[reason])
    for invalid in [dict(unavailable=True), dict(delivery_location=None), dict(currency='CAD'),
                    dict(price=None), dict(method='keepa'), dict(offer_ambiguous=True)]:
        assert usable_quote(receipt | dict(price='23.00') | invalid, 'US')['selected_price'] is None
    with catalog.connect() as db:
        plan = price_plan(db, lid, product, child, Decimal('1.4'))
    assert (plan['base'], plan['price'], plan['capture_required']) == ('23.00', '32.99', False)
    url = f'/api/products/{lid}/source-capture'
    for response in (client.get(url, params={'variant_sku': child['sku']}),
                     client.post(url + '/sync', json={'variant_sku': child['sku']})):
        response.raise_for_status()
        quote = response.json()
        assert (quote['price_source'], quote['selected_price'], quote['issues']) == ('WEB', 23, [])


def test_keepa_after_homepage_capture_does_not_inherit_the_adjustment(local_import):
    from catalog import keepa
    from test_keepa import response
    client, catalog = local_import
    lid = import_market(client, 'US', '27.99')
    product = catalog.get(lid)
    child = product['variants'][0]
    assert child['source_facts']['web_adjustment'] == 7
    asin = child['asin']
    basic = keepa.parse(response(asin), 'US', asin)
    with catalog.connect() as db:
        save_capture(catalog, db, lid, child['sku'], asin, basic, None,
                     f'https://www.amazon.com/dp/{asin}', 'keepa')
        plan = price_plan(db, lid, product, child, Decimal('1.2'))
    updated = catalog.get(lid)['variants'][0]
    assert updated['source_facts']['web_adjustment'] is None
    assert updated['stock'] == child['stock']
    assert (plan['price_source'], plan['base'], plan['price']) == ('KEEPA_NEW', '34.99', '41.99')
    assert plan['shipping_fee'] is None and 'web_stock' not in plan


def test_old_task_cannot_overwrite_fresh_price_and_missing_homepage_quote_clears_it(local):
    client, catalog = local
    seed(catalog)
    p = detail(client)
    record(catalog, p, '51.99', '60.99', '2027-01-02T00:00:00+00:00')
    record(catalog, p, '37.99', '43.99', '2027-01-01T00:00:00+00:00')
    assert detail(client)['variants'][0]['source_facts']['price'] == '51.99'
    record(catalog, p, '0', '0', '2027-01-03T00:00:00+00:00')
    record(catalog, p, '70', '80', '2027-01-04T00:00:00+00:00', delivery_location=None)
    assert detail(client)['variants'][0]['source_facts']['price'] is None
    assert detail(client)['variants'][0]['attributes']['source_price'] == ''


def test_new_ordinary_offer_clears_obsolete_reference_price(local):
    client, catalog = local
    seed(catalog)
    p = detail(client)
    record(catalog, p, '37.99', '43.99', '2027-01-01T00:00:00+00:00')
    record(catalog, p, '29.99', None, '2027-01-02T00:00:00+00:00')
    current = detail(client)
    assert current['variants'][0]['source_facts']['original_price'] is None
    assert current['variants'][0]['source_facts']['basis_price'] == 36.99


def test_reimported_price_is_not_hidden_by_older_capture_overlay(local):
    client, catalog = local
    seed(catalog)
    p = detail(client)
    record(catalog, p, '37.99', '43.99', '2027-01-01T00:00:00+00:00')
    raw = catalog.export()[0]
    raw['observed_at'] = '2027-01-02T00:00:00+00:00'
    raw['variants'][0]['source_facts'] = dict(price='19.99', original_price='25.99', basis_price='25.99', currency='USD')
    raw['variants'][0]['attributes']['source_price'] = '19.99'
    catalog.ingest(ImportBundle(namespace='test', label='new quote', listings=[Listing.model_validate(raw)]))
    current = detail(client)['variants'][0]
    assert current['source_facts']['price'] == current['attributes']['source_price'] == '19.99'
    assert current['source_facts']['original_price'] == '25.99'
    assert current['seller'] == 'Garden Store'


@pytest.mark.parametrize('market', ['US', 'CA'])
def test_direct_collector_prices_follow_recapture_then_reimport(local_import, market):
    """自有插件再次入库须越过旧补采覆盖层，美加两站均显示最新来源价格。"""
    client, catalog = local_import
    lid = import_market(client, market, '37.99')
    p = catalog.get(lid)
    record(catalog, p, '45.99', '55.99', datetime.now(timezone.utc).isoformat())
    p = catalog.get(lid)
    assert p['price'] == p['variants'][0]['price'] == '45.99'
    assert import_market(client, market, '70.99') == lid
    p = catalog.get(lid)
    assert p['price'] == p['variants'][0]['price'] == p['variants'][0]['source_facts']['price'] == '70.99'
    with catalog.connect() as db:
        plan = price_plan(db, lid, p, p['variants'][0], Decimal('1.4'))
    assert plan['source_price'] == '70.99'
    assert not plan['capture_required']


def test_recapture_clears_only_affected_inventory_and_new_import_restores_it(local_import):
    client, catalog = local_import
    lid = import_market(client, 'US', '37.99', ['B000000000', 'B000000001'])
    child = catalog.get(lid)['variants'][0]
    asin = child['asin']
    response = client.post(f'/api/products/{lid}/source-capture/browser', json={
        'variant_sku': child['sku'], 'source_url': 'https://www.amazon.com/dp/' + asin,
        'html': page(asin, offer(price='23.00').replace('In Stock', 'Only 3 left'))})
    assert response.status_code == 200, response.text
    result = catalog.get(lid)
    assert {v['asin']:v['stock'] for v in result['variants']} == {asin:'0', 'B000000001':'10'}
    assert result['stock'] == '0' and result['source_facts']['selected_price'] == 30
    assert import_market(client, 'US', '39.00') == lid
    assert catalog.get(lid)['variants'][0]['stock'] == '10'


def test_old_low_stock_receipt_uses_current_threshold_for_display_and_sync(local_import):
    client, catalog = local_import
    lid = import_market(client, 'US', '37.99')
    product = catalog.get(lid)
    sku = product['variants'][0]['sku']
    record(catalog, product, '37.99', '43.99', '2030-01-01T00:00:00+00:00',
           availability='Only 5 left in stock', stock_state='low', stock='0',
           issues=['首页普通购买区剩余不足 10 件，目标库存按 0 处理'])
    url = f'/api/products/{lid}/source-capture'
    for result in (client.get(url, params={'variant_sku': sku}),
                   client.post(url + '/sync', json={'variant_sku': sku})):
        result.raise_for_status()
        quote = result.json()
        assert (quote['stock_state'], quote['stock'], quote['issues']) == ('in', '10', [])


def test_stock_changes_independently_of_price_and_unknown_or_stale_captures(local_import):
    client, catalog = local_import
    lid = import_market(client, 'US', '37.99')
    child = catalog.get(lid)['variants'][0]
    asin = child['asin']
    def observe(text, when):
        quote = amazon_source(page(asin, f'<div id="availability">{text}</div>'), asin)
        with catalog.connect() as db:
            save_capture(catalog, db, lid, child['sku'], asin, quote, None,
                         'https://www.amazon.com/dp/' + asin, 'browser', observed_at=when)
        return catalog.get(lid)['variants'][0]['stock']
    assert observe('Only 4 left in stock', '2030-01-01T00:00:00+00:00') == '0'
    assert observe('Only 5 left in stock', '2030-01-03T00:00:00+00:00') == '10'
    assert observe('Out of stock', '2030-01-02T00:00:00+00:00') == '10'
    assert observe('See all buying options', '2030-01-04T00:00:00+00:00') == '10'

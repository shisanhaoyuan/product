"""重复采集的最新报价覆盖旧价格，并隔离其他变体、旧任务及刊登售价。"""
from decimal import Decimal
from datetime import datetime, timezone
import pytest

from catalog.amazon_pricing import price_plan
from catalog.models import ImportBundle, Listing
from catalog.source_capture import amazon_source, save_capture
from test_editing import local, detail
from test_source_capture import page, offer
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
    assert child['source_facts']['original_price'] == child['source_facts']['basis_price'] == '60.99'
    assert current['source_facts']['price'] == '51.99'
    assert current['variants'][1]['source_facts'] == before['variants'][1]['source_facts']
    assert child['price'] == before['variants'][0]['price']
    with catalog.connect() as db:
        plan = price_plan(db, current['id'], current, child, Decimal('1.4'))
    assert plan['source_price'] == '51.99'
    assert plan['price'] == '85.99'


def test_old_task_and_failed_quote_cannot_overwrite_latest_valid_price(local):
    client, catalog = local
    seed(catalog)
    p = detail(client)
    record(catalog, p, '51.99', '60.99', '2027-01-02T00:00:00+00:00')
    record(catalog, p, '37.99', '43.99', '2027-01-01T00:00:00+00:00')
    record(catalog, p, '0', '0', '2027-01-03T00:00:00+00:00')
    record(catalog, p, '70', '80', '2027-01-04T00:00:00+00:00', delivery_location=None)
    assert detail(client)['variants'][0]['source_facts']['price'] == '51.99'
    assert detail(client)['variants'][0]['attributes']['source_price'] == '51.99'


def test_new_ordinary_offer_clears_obsolete_reference_price(local):
    client, catalog = local
    seed(catalog)
    p = detail(client)
    record(catalog, p, '37.99', '43.99', '2027-01-01T00:00:00+00:00')
    record(catalog, p, '29.99', None, '2027-01-02T00:00:00+00:00')
    current = detail(client)
    assert current['variants'][0]['source_facts']['original_price'] is None
    assert current['variants'][0]['source_facts']['basis_price'] == '29.99'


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

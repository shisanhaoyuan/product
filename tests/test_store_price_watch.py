"""Run through real local APIs with mocked marketplace responses."""
from catalog import keepa, keepa_patrol
from catalog.models import ImportBundle
from catalog.source_capture import save_capture
from test_keepa import response
from test_prelisting import product
from test_store_items import offers, ca_offers, vault
from test_store_performance import ranking_store
from test_auth import login, team
from test_store_items import ItemsRemote, bind


def myz(sku, store, asin='B888888888', sale='81.00'):
    return product(external_id=f'myz-us-20261225:{store}:{sku}', store=store,
                   sku=sku, platform_sku=sku, asin=asin, price=sale, evidence_kind='editor_snapshot',
                   fill_complete=False, save_succeeded=False, readback_verified=False,
                   variants=[dict(sku=sku, asin=asin, price=sale)])


def test_weekly_update_multiple_skus_and_cached_shop(offers, monkeypatch):
    client, remote, sid, bound = offers
    catalog = client.app.state.catalog
    api = f'/api/store-items/{sid}'
    a, b = myz('REMOTE-ONLY', 'other shop'), myz('SECOND', 'shop two', sale='35.00')
    catalog.ingest(ImportBundle(namespace='digitemperor', label='test', listings=[a,b]))
    calls = []
    def lookup(key, market, asin):
        calls.append((market, asin))
        return response(asin, stats={'current': [-1, 2050 if len(calls)==1 else 2350]})
    monkeypatch.setenv('KEEPA_API_KEY', 'test-only')
    monkeypatch.setattr(keepa, '_request', lookup)
    def live():
        item = client.get(api).json()['items'][0]
        assert item['amazon_url'] == f'https://www.amazon.com/dp/{a.asin}?th=1&psc=1'
        return item['comparison']
    assert live()['advice'] == 'unknown'
    requests = len(remote.calls)
    keepa_patrol.run_one(catalog)
    before = live()
    assert (before['cost'],before['suggested'],before['advice'],before['difference']) == ('20.50','22.99','down','2.01')
    assert before['stock'] == 'unknown'
    with catalog.connect() as db:
        db.execute('UPDATE keepa_checks SET checked=1,due=2')
        db.execute('UPDATE keepa_budget SET tick=0')
    keepa_patrol.run_one(catalog)
    after = live()
    assert (after['cost'], after['suggested'], after['advice'], after['difference']) == ('23.50','25.99','up','0.99')
    assert calls == [('US',a.asin)]*2
    items = client.get('/api/products?keepa_status=checked&import_method=keepa').json()['items']
    assert {i['sku'] for i in items} == {'REMOTE-ONLY','SECOND'}
    for i in items:
        detail = client.get('/api/products/'+i['id']).json()
        assert i['purchase_prices'] == ['23.50']
        assert detail['purchase_price'] == detail['variants'][0]['purchase_price'] == '23.50'
        assert detail['variants'][0]['source_facts']['selected_price'] == 23.5
        assert detail['variants'][0]['price'] == ('81.00' if i['sku']==a.sku else '35.00')
    partner = bound['profile']['partnerId']
    assert client.get('/api/store-items/price-settings').json()[0]['multiplier'] == '1.1'
    for value in ('0','-1','1.11111'):
        assert client.post(api+'/price-settings',json=dict(partner=partner,multiplier=value)).status_code == 422
    assert client.post(api+'/price-settings',json=dict(partner='other',multiplier=2)).status_code == 409
    assert client.post(api+'/price-settings',json=dict(partner=partner,multiplier='1.2')).status_code == 200
    assert live()['suggested'] == '28.99'
    assert len(remote.calls) == requests and not remote.writes


def test_same_sku_has_independent_store_multipliers(offers):
    client, remote, first, bound = offers
    second = client.get('/api/listing-stores').json()[1]['id']
    remote.partner = '100010'
    partners = {first: bound['profile']['partnerId'], second: bind(client, second)['profile']['partnerId']}
    listing = product(sku='REMOTE-ONLY', variants=[], source_facts={
        'price_source': 'KEEPA_NEW', 'selected_price': 20.50, 'currency': 'USD'})
    client.app.state.catalog.ingest(ImportBundle(namespace='test', label='stores', listings=[listing]))

    def set_factor(sid, value):
        result = client.post(f'/api/store-items/{sid}/price-settings',
                             json=dict(partner=partners[sid], multiplier=value))
        assert result.status_code == 200

    def compare(sid):
        remote.partner = partners[sid]
        response = client.get(f'/api/store-items/{sid}')
        assert response.status_code == 200, response.text
        item = response.json()['items'][0]
        info = item['comparison']
        return info['multiplier'], info['suggested'], info['advice']

    set_factor(second, '1.3')
    assert compare(first) == ('1.1', '22.99', 'down')
    assert compare(second) == ('1.3', '26.99', 'up')
    set_factor(first, '1.15')
    assert compare(first) == ('1.15', '23.99', 'down')
    assert compare(second) == ('1.3', '26.99', 'up')
    settings = client.get('/api/store-items/price-settings').json()
    assert {s['id']: s['multiplier'] for s in settings} == {first: '1.15', second: '1.3'}
    assert not remote.writes


def test_catalog_filter_across_pages_and_web_stock(ranking_store):
    client, api, calls, _ = ranking_store
    catalog = client.app.state.catalog
    entry = product(source='Amazon_CA', sku='MY999', variants=[], price='90.00')
    catalog.ingest(ImportBundle(namespace='test',label='store',listings=[entry]))
    lid = catalog.find()['items'][0]['id']
    def capture(day, available):
        with catalog.connect() as db:
            save_capture(catalog, db, lid, '', entry.asin, dict(asin=entry.asin, status='captured',
                price='22.00', shipping='0.80', currency='CAD', delivery_location='Toronto M5V 3L9',
                price_source='FBM', fbm_price=22, fbm_shipping=0.8, selected_price=22,
                in_stock=available, unavailable=not available), None, '', 'browser',
                observed_at=f'2026-11-{day}T12:00:00+00:00')
    capture(10,True)
    capture(11,False)
    path = api+'?metric=catalog&stock=lost'
    assert client.get(path).json()['state']=='loading'
    page = client.get(path).json()
    assert page['total']==1 and page['items'][0]['sku']=='MY999'
    assert page['items'][0]['amazon_url'] == f'https://www.amazon.ca/dp/{entry.asin}?th=1&psc=1'
    capture(12,True)
    page = client.get(api+'?metric=catalog&stock=restored&advice=up').json()
    assert page['total']==1
    assert page['items'][0]['comparison']['previous_stock'] == 'out'
    assert page['items'][0]['comparison']['current_stock'] == 'in'
    assert page['items'][0]['comparison']['cost']=='22.80'
    assert page['items'][0]['comparison']['suggested']=='25.99'
    # Re-evaluate the same cached ranking when this operator changes the store multiplier.
    setting = client.get('/api/store-items/price-settings').json()[0]
    assert client.post(f"/api/store-items/{setting['id']}/price-settings",
                       json=dict(partner=setting['partner_id'], multiplier='1.05')).status_code == 200
    assert client.get(api+'?metric=catalog&stock=restored&advice=up').json()['total'] == 0
    down = client.get(api+'?metric=catalog&stock=restored&advice=down').json()
    assert down['total'] == 1 and down['items'][0]['comparison']['suggested'] == '23.99'
    assert client.get(api+'?metric=catalog&advice=unmatched').json()['total']==50
    capture(13, True)
    unchanged = client.get(api+'?metric=catalog&stock=same').json()
    assert [i['sku'] for i in unchanged['items']] == ['MY999']
    assert client.get(api+'?metric=catalog&stock=unknown').json()['total'] == 50
    assert not calls


def test_myz_filters_sort_export_and_dedup(offers):
    client, _, _, _ = offers
    catalog = client.app.state.catalog
    catalog.ingest(ImportBundle(namespace='digitemperor', label='test', listings=[
        myz('A','one'), myz('B','two'), myz('C','two','B111111111'), product()]))
    with catalog.connect() as db:
        db.execute("UPDATE keepa_checks SET error='无有效报价' WHERE asin='B111111111'")
        db.execute("UPDATE listing_import_attribution SET imported_at='2020-01-01' WHERE listing_id IN (SELECT id FROM listings WHERE sku='B')")
    path = '/api/products?source=Amazon&import_batch=myz-us-20261225'
    assert client.get(path+'&deduplicate=true').json()['total']==2
    assert client.get(path+'&keepa_status=missing').json()['items'][0]['sku']=='C'
    assert client.get(path+'&keepa_status=pending&sort=import_asc').json()['items'][0]['sku']=='B'
    assert client.get(path+'&sort=import_desc').json()['items'][-1]['sku']=='B'
    assert client.get('/api/products?import_method=json').json()['total']==1
    assert len(client.get('/api/export.csv?import_method=keepa&deduplicate=true').text.splitlines())==3


def test_cached_receipt_restores_missing_cost_but_not_a_different_market(offers, monkeypatch):
    client, _, _, _ = offers
    catalog = client.app.state.catalog
    entry = myz('XYZ', 'one')
    catalog.ingest(ImportBundle(namespace='digitemperor', label='test', listings=[entry]))
    lid = catalog.find()['items'][0]['id']
    ca = product(asin=entry.asin, source='Amazon_CA', variants=[], price='80.00')
    catalog.ingest(ImportBundle(namespace='ca', label='test', listings=[ca]))
    monkeypatch.setenv('KEEPA_API_KEY', 'test-only')
    calls = []
    def lookup(key, market, asin):
        calls.append(market)
        return response(asin)
    monkeypatch.setattr(keepa, '_request', lookup)
    target = ('US', entry.asin, lid, entry.sku)
    keepa_patrol.run_one(catalog, manual=target)
    with catalog.connect() as db:
        # Catalog overlay lost, but original Keepa receipt is still available.
        db.execute('DELETE FROM product_edits WHERE listing_id=?', (lid,))
        catalog.refresh(db, lid)
    assert catalog.find(source='Amazon')['items'][0]['purchase_prices'] == []
    result = keepa_patrol.run_one(catalog, manual=target)
    assert result['keepa']['tokens_consumed'] == 0 and calls == ['US']
    assert catalog.find(source='Amazon')['items'][0]['purchase_prices'] == ['34.99']
    assert catalog.find(source='Amazon_CA')['items'][0]['purchase_prices'] == []
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0] == 1


def test_operator_multiplier_is_shared_and_ambiguous_sku_never_suggests(team, vault):
    from catalog.walmart_publishing_client import WalmartPublishingClient
    import httpx
    admin, _ = login(team, 'admin')
    editor, _ = login(team, 'editor')
    remote = ItemsRemote()
    remote.install(team)
    sid = admin.get('/api/listing-stores').json()[0]['id']
    partner = bind(admin, sid)['profile']['partnerId']
    team.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(remote.handler))
    api = f'/api/store-items/{sid}'
    assert editor.post(api+'/price-settings', json=dict(partner=partner, multiplier='1.25')).status_code == 200
    def compare(client):
        return client.get(api).json()['items'][0]['comparison']
    team.state.catalog.ingest(ImportBundle(namespace='test', label='test', listings=[
        product(platform_sku='REMOTE-ONLY'), product(1, sku='REMOTE-ONLY')]))
    assert compare(editor)['multiplier'] == '1.25'
    assert compare(admin)['multiplier'] == '1.25'
    assert compare(admin)['advice'] == 'unmatched' and 'suggested' not in compare(admin)
    assert not admin.get(api).json()['items'][0].get('amazon_url')
    assert not remote.writes


def test_ca_deducts_seller_shipping_after_rounding_and_never_assumes_free(ca_offers):
    c, remote, sid, page = ca_offers
    api = f'/api/store-items/{sid}'
    remote.price = 30.99
    remote.shipping = 5.25
    entry = product(source='Amazon_CA', sku='REMOTE-ONLY', variants=[],
                    source_facts=dict(price_source='KEEPA_NEW', selected_price=30.67, currency='CAD'))
    c.app.state.catalog.ingest(ImportBundle(namespace='test', label='shipping', listings=[entry]))
    assert c.post(api+'/price-settings', json=dict(partner=page['partner'], multiplier='1.0')).status_code == 200

    def read():
        return c.get(api+'?refresh=true').json()['items'][0]['comparison']

    result = read()
    assert 'postal_code' not in result
    assert (result['shipping'], result['total'], result['target_total']) == ('5.25', '36.24', '30.99')
    assert (result['suggested'], result['advice'], result['difference']) == ('25.74', 'down', '5.25')
    remote.shipping = 0
    assert read()['advice'] == 'same'
    remote.shipping = 31
    assert 'suggested' not in read()
    remote.shipping = None
    missing = read()
    assert missing['advice'] == 'unknown' and 'suggested' not in missing and 'shipping' not in missing
    assert '权限不足' in missing['reason'] and not remote.writes


def test_shipping_regions_charges_and_threshold():
    import pytest
    from decimal import Decimal
    from catalog.amazon_markets import market_config
    from catalog.store_shipping import quote, recommend, schedule

    def fee(amount):
        return dict(currency='USD', amount=amount)

    config = market_config('US')
    ny = dict(stateCode='NY', stateSubregions=[dict(stateSubregionCode='NY1')])
    def rule(state, base):
        return dict(regions=[dict(regionCode='C', subRegions=[dict(subRegionCode='NE', states=[state])])],
                    addressTypes=['STREET'], perShippingCharge=dict(shippingAndHandling=fee(base), chargePerItem=fee(1.25)))
    local = rule(ny, 4.5)
    template = dict(rateModelType='PER_SHIPMENT_PRICING', status='ACTIVE',
                    shippingMethods=[dict(shipMethod='STANDARD', status='ACTIVE',
                                          configurations=[rule(dict(stateCode='PA'), 4.5), local])])
    rules = template['shippingMethods'][0]['configurations']
    assert schedule(template, config) == [[0, -1, 575]]
    rules[0] = rule(dict(stateCode='PA'), 1)
    with pytest.raises(ValueError, match='运费不一致'):
        schedule(template, config)
    rules[:] = [local]
    local.pop('regions')
    local.pop('addressTypes')
    assert schedule(template, config) == [[0, -1, 575]]
    local['perShippingCharge']['chargePerItem']['currency'] = 'CAD'
    with pytest.raises(ValueError):
        schedule(template, config)
    local['tieredShippingCharges'] = [dict(minLimit=30, maxLimit=-1, shipCharge=fee(0)),
                                     dict(minLimit=0, maxLimit=29.99, shipCharge=fee(3))]
    rates = schedule(template | dict(rateModelType='TIERED_PRICING'), config)
    item = dict(shipping_rates=rates, price='29.99', currency='USD')
    stale = {}
    quote(item | dict(shipping_postal='10001'), config, stale)
    assert 'shipping' not in stale and '刷新' in stale['shipping_error']
    info = {}
    quote(item, config, info)
    assert info['total'] == '32.99'
    recommend(item, info, Decimal('33.99'))
    assert 'suggested' not in info and '运费' in info['reason']
    quote(item | dict(price='30.00'), config, info)
    assert info['shipping'] == '0.00'


def test_fixed_template_merges_identical_fees_without_a_collection_region():
    from catalog.store_shipping import schedule, quote

    def tier(low, high):
        return dict(minLimit=low, maxLimit=high, shipCharge=dict(currency='CAD', amount=5.25))

    rules = [dict(regions=[dict(regionCode='other')], tieredShippingCharges=[tier(0, -1)]),
             dict(tieredShippingCharges=[tier(0, 10), tier(10.01, -1)])]
    template = dict(status='ACTIVE', rateModelType='TIERED_PRICING', shippingMethods=[
        dict(shipMethod='STANDARD', status='ACTIVE', configurations=rules),
        dict(shipMethod='EXPEDITED', status='ACTIVE', configurations=[{}])])
    config = dict(currency='CAD')
    rates = schedule(template, config)
    info = {}
    quote(dict(shipping_rates=rates, currency='CAD'), config, info)
    assert info == {'shipping': '5.25'}


def test_economy_only_fixed_fee_and_no_express_substitution():
    import pytest
    from catalog.store_shipping import schedule

    def method(code, amount):
        return dict(shipMethod=code, status='ACTIVE', configurations=[dict(
            perShippingCharge=dict(shippingAndHandling=dict(currency='USD', amount=amount)))])

    methods = [method('ONE_DAY', 25)]
    template = dict(status='ACTIVE', rateModelType='PER_SHIPMENT_PRICING', shippingMethods=methods)
    with pytest.raises(ValueError, match='模板未提供'):
        schedule(template, dict(currency='USD'))
    methods.append(method('VALUE', 0))
    assert schedule(template, dict(currency='USD')) == [[0, -1, 0]]
    methods.append(method('STANDARD', 7))
    assert schedule(template, dict(currency='USD')) == [[0, -1, 700]]

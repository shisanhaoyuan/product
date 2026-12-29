import gzip
import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

from catalog import keepa
from test_editing import detail, local
from test_auth import team, login, PASSWORD
from test_prelisting import inputs


def response(asin, domain=1, **changes):
    product = dict(asin=asin, domainId=domain, productType=0,
                   stats=dict(current=[1999, 3499] + [-1] * 31 + [1499]),
                   lastUpdate=int((time.time() - keepa.KEEPA_EPOCH) / 60)) | changes
    return dict(products=[product], tokensConsumed=1, tokensLeft=99)


def test_lookup_one_child_then_preview_uses_ordinary_total_once(local, monkeypatch):
    client, catalog = local
    before = detail(client)
    path = f"/api/products/{before['id']}/source-capture/keepa"
    calls = []

    # 34.99 vs existing 50.00 is a 30.02% drop. Test the normal branch here.
    monkeypatch.setenv('KEEPA_DEVIATION_PERCENT', '35')

    class Connection:
        def __init__(self, host, timeout):
            assert host == 'api.keepa.com' and timeout
        def request(self, method, url, headers):
            params = parse_qs(urlsplit(url).query)
            assert method == 'GET' and params['domain'] == ['1']
            assert set(params) == {'key', 'asin', 'domain', 'stats', 'history'}
            assert params['stats'] == ['1'] and params['history'] == ['0']
            assert params['key'] == ['test-secret']
            calls.append(params['asin'][0])
        def getresponse(self):
            return self
        status = 200
        def getheader(self, name, default):
            return 'gzip'
        def read(self):
            return gzip.compress(json.dumps(response(calls[-1])).encode())
        def close(self):
            pass

    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setattr(keepa.http.client, 'HTTPSConnection', Connection)
    assert client.post(path, json={}).status_code == 422
    assert client.post(path, json={'variant_sku': 'unknown'}).status_code == 409
    target = {'variant_sku': 'child-0'}
    r = client.post(path, json=target)
    assert r.status_code == 200, r.text
    quote = r.json()
    assert quote['keepa']['tokens_consumed'] == 1 and quote['keepa']['tokens_left'] == 99
    assert quote['selected_price'] == 34.99 and 'test-secret' not in r.text
    assert not quote.get('delivery_location')
    assert client.post(path, json=target).json()['keepa']['tokens_consumed'] == 0
    assert calls == ['B000000000']
    with catalog.connect() as db:
        assert db.execute('SELECT count(*) FROM source_captures').fetchone()[0] == 1
    updated = detail(client)
    facts = updated['variants'][0]['source_facts']
    assert facts['selected_price'] == 34.99 and facts['price_source'] == 'KEEPA_NEW'
    assert all(facts.get(k) is None for k in ('shipping','fba_price','fbm_price','fbm_shipping','fba_shipping'))
    assert updated['variants'][1] == before['variants'][1]
    result = client.post('/api/prelisting/preview', json=inputs(client, multiplier='1.2')).json()
    first, other = result['items'][0]['variants']
    assert first['keepa']['domain'] == 1 and first['price_source'] == 'KEEPA_NEW'
    assert first['source_price'] is None and first['shipping_fee'] is None
    assert (first['landed'], first['base'], first['price']) == ('34.99','34.99','41.99')
    assert 'keepa' not in other


@pytest.mark.parametrize('bad', [
    {'stats': None}, {'stats': {}}, {'stats': {'current': [2999]}},
    {'stats': {'current': [1999] * 34}},
    {'stats': {'current': [1999] * 11 + [0]}},
    {'lastPriceChange': int(keepa.LANDED_FROM) - 1},
    {'lastUpdate': -1}, {'lastUpdate': int(keepa.LANDED_FROM) - 1},
    {'productType': 5}, {'productType': 3}, {'isBusinessExclusive': True},
    *[{'stats': {'current': [1999, value] + [1299] * 32, 'buyBoxPrice': 1299}}
      for value in (None, 0, -1, True, 12.5, '3499', 1000000001)],
])
def test_bad_quote_never_falls_back_to_other_prices(bad):
    payload = response('B000000000', **bad)
    with pytest.raises(HTTPException):
        keepa.parse(payload, 'US', 'B000000000')


def test_canadian_total_without_prime_data_and_market_binding():
    payload = response('B000000000', 6, stats={'current': [-1, 2999]})
    quote = keepa.parse(payload, 'CA', 'B000000000')
    assert (quote['price_source'], quote['currency'], quote['selected_price']) == ('KEEPA_NEW', 'CAD', 29.99)
    assert quote['shipping'] is None and 'prime_exclusive' not in quote['keepa']
    for market, asin in [('US','B000000000'), ('CA','B000000001')]:
        with pytest.raises(HTTPException):
            keepa.parse(payload, market, asin)


def buybox_data(asin, **changes):
    stats = dict(buyBoxPrice=4000, buyBoxShipping=599, buyBoxIsPrimeExclusive=False,
                 buyBoxIsFBA=True, buyBoxIsShippable=True, buyBoxIsPrimeEligible=True,
                 current=[-1, 2999]) | changes
    return response(asin, 6, stats=stats) | {'tokensConsumed': 2}


def test_buybox_request_uses_ca_and_no_offers(monkeypatch):
    asin = 'B000000000'
    class Connection:
        status = 200
        def __init__(self, host, timeout):
            assert host == 'api.keepa.com'
        def request(self, method, url, headers):
            params = parse_qs(urlsplit(url).query)
            assert params['domain'] == ['6'] and params['buybox'] == ['1']
            assert 'offers' not in params and params['stats'] == ['1']
        def getresponse(self):
            return self
        def getheader(self, name, default):
            return default
        def read(self):
            return json.dumps(buybox_data(asin, buyBoxIsFBA=False, buyBoxShipping=0)).encode()
        def close(self):
            pass
    monkeypatch.setattr(keepa.http.client, 'HTTPSConnection', Connection)
    result = keepa.parse_buybox(keepa._request('test', 'CA', asin, buybox=True), 'CA', asin)
    assert (result['price_source'], result['selected_price'], result['currency']) == ('FBM', 40, 'CAD')


@pytest.mark.parametrize('change', [
    dict(buyBoxIsPrimeExclusive=True), dict(buyBoxIsPrimeExclusive=None),
    dict(buyBoxPrice=-1), dict(buyBoxShipping=None), dict(buyBoxShipping=-1),
    dict(buyBoxIsUnqualified=True), dict(buyBoxIsShippable=False), dict(buyBoxIsFBA=None),
    dict(buyBoxIsBackorder=True), dict(lastBuyBoxUpdate=-1),
])
def test_buybox_never_substitutes_new_or_prime(change):
    with pytest.raises(HTTPException):
        keepa.parse_buybox(buybox_data('B000000000', **change), 'CA', 'B000000000')


def test_patrol_reserve_and_rolling_limit_dont_charge_manual(local, monkeypatch, tmp_path):
    from catalog import keepa_control as control, keepa_patrol as patrol
    _, catalog = local
    monkeypatch.setenv('KEEPA_PATROL_CONFIG', str(tmp_path/'control'))
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setenv('KEEPA_TOKENS_PER_MINUTE', '20')
    control.main(['CA', '900', '500', 'buybox'])
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    with catalog.connect() as db:
        db.execute("INSERT INTO keepa_patrol_spend VALUES('previous',?,?,698)", (now-3599,(now-3599)*1000))
    assert patrol.status(catalog)['hourly_limit'] == 700
    with pytest.raises(HTTPException) as blocked:
        patrol._reserve(catalog, 3, False, 'CA', 'buybox')
    assert blocked.value.status_code == 429
    assert not patrol._reserve(catalog, 1, True, 'US', 'basic')
    assert patrol.status(catalog)['hourly_used'] == 698
    now += 1
    assert patrol._reserve(catalog, 3, False, 'CA', 'buybox')
    assert patrol.status(catalog)['hourly_used'] == 3
    control.main(['US', '15', 'basic'])
    now += 800
    monkeypatch.setattr(keepa, '_request', lambda *args, **kw: dict(tokensConsumed=6))
    patrol._paid(catalog, 'test', 'US', 'B000000000', False, review=True)
    assert patrol.status(catalog)['hourly_used'] == 9
    with pytest.raises(SystemExit):
        control.main(['BAD', '600'])
    assert control.policy().markets == ('US',)


def test_live_canada_buybox_and_mode_change(local, monkeypatch, tmp_path):
    from catalog import keepa_patrol as patrol, keepa_control as control
    from catalog.models import ImportBundle
    from test_prelisting import product
    _, catalog = local
    monkeypatch.setenv('KEEPA_PATROL_CONFIG', str(tmp_path/'patrol.conf'))
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setenv('KEEPA_TOKENS_PER_MINUTE', '20')
    monkeypatch.setenv('KEEPA_AUTO_PATROL', '0')
    catalog.ingest(ImportBundle(namespace='canada', label='test', listings=[
        product(external_id='ca', source='Amazon_CA')]))
    control.main(['CA','700','500','buybox'])
    calls = []
    def lookup(key, market, asin, **options):
        calls.append((market, asin, options))
        return buybox_data(asin) if options else response(asin, 6, stats=dict(current=[-1, 4799]))
    monkeypatch.setattr(keepa, '_request', lookup)
    with catalog.connect() as db:
        db.execute("UPDATE keepa_checks SET review='pending' WHERE market='US'")
    result = patrol.run_one(catalog)
    assert calls == [('CA', 'B000000000', {'buybox': True})]
    assert result['price_source'] == 'FBA' and result['selected_price'] == 45.99
    assert result['shipping'] == '5.99' and result['basis_price'] == '45.99'
    status = patrol.status(catalog)
    assert status['enabled'] and status['mode'] == 'buybox' and status['markets'] == ['CA']
    assert status['hourly_used'] == 2 and status['hourly_limit'] == 700 and status['hourly_reserved'] == 500
    assert status['totals']['covered'] == 1 and not status['issues']
    with catalog.connect() as db:
        db.execute("UPDATE keepa_checks SET due=0 WHERE market='CA'")
        db.execute("UPDATE keepa_budget SET tick=0")
    control.main(['CA','600','500','basic'])
    assert patrol.run_one(catalog) is None  # pace uses the prior request's actual cost
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now+20)
    assert patrol.run_one(catalog)['selected_price'] == 47.99
    assert calls[-1] == ('CA', 'B000000000', {})
    control.main(['pause'])
    assert not patrol.enabled()
    assert control.policy().markets == ('CA',)
    assert patrol.status(catalog)['hourly_used'] == 3


def test_basic_quote_clears_previous_split_offer(local, monkeypatch):
    from catalog.source_capture import save_capture
    client, catalog = local
    lid = detail(client)['id']
    asin = 'B000000000'
    with catalog.connect() as db:
        save_capture(catalog, db, lid, 'child-0', asin, dict(
            status='captured', asin=asin, price='29.99', shipping='8.00', currency='USD',
            delivery_location='New York 10001', price_source='FBM', selected_price=37.99,
            fbm_price=29.99, fbm_shipping=8, fba_price=39.99, fba_shipping=0),
            None, 'https://www.amazon.com/dp/' + asin, 'browser', observed_at='2026-11-05T10:00:00+00:00')
    assert detail(client)['variants'][0]['source_facts']['fbm_shipping'] == 8
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setattr(keepa, '_request', lambda key, market, asin: response(asin))
    result = client.post(f'/api/products/{lid}/source-capture/keepa', json={'variant_sku': 'child-0'})
    assert result.status_code == 200, result.text
    facts = detail(client)['variants'][0]['source_facts']
    assert facts['selected_price'] == 34.99
    assert all(facts[k] is None for k in ('shipping', 'fbm_price', 'fbm_shipping', 'fba_price', 'fba_shipping'))


def test_failed_lookup_preserves_existing_price_and_does_not_retry(local, monkeypatch):
    client, catalog = local
    before = detail(client)
    path = f"/api/products/{before['id']}/source-capture/keepa"
    calls = []
    def lookup(key, market, asin):
        calls.append(asin)
        return response(asin, stats={'current': [-1] * 11 + [0]})
    monkeypatch.setattr(keepa, '_request', lookup)
    monkeypatch.delenv('KEEPA_API_KEY', raising=False)
    assert client.post(path, json={'variant_sku':'child-0'}).status_code == 503
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    result = client.post(path, json={'variant_sku':'child-0'})
    assert result.status_code == 422 and '1 token' in result.json()['detail']
    assert calls == ['B000000000']
    assert detail(client)['variants'] == before['variants']
    with catalog.connect() as db:
        assert db.execute('SELECT count(*) FROM source_captures').fetchone()[0] == 0


def live(asin, domain=1, **changes):
    seen = int((time.time() - keepa.KEEPA_EPOCH) / 60)
    base = dict(condition=1, isShippable=True, isFBA=False, isPrimeExcl=False,
                isPrime=True, lastSeen=seen, offerCSV=[seen-1, 1000, 0, seen, 3999, 500])
    offers = [base | dict(isPrimeExcl=True, offerCSV=[seen, 500, 0]),
              base | dict(offerCSV=[seen, 100, 0]),  # historical, not live
              base | dict(offerCSV=[seen, 3099, 1700]),
              base | dict(offerCSV=[seen, 100, -1]), base | dict(condition=2),
              base | dict(isFBA=True, offerCSV=[seen, 4599, 0]), base]
    data = response(asin, domain, offers=offers, offersSuccessful=True, liveOffersOrder=[0,2,3,4,5,6])
    data['products'][0].update(changes)
    data.update(tokensConsumed=6, tokensLeft=93)
    return data


def test_basic_detects_prime_and_exact_deviation():
    asin = 'B000000000'
    data = response(asin, stats={'current': [-1, 3500], 'avg30': [-1, 5000]})
    assert '30 天均价' in keepa.inspect_basic(data, 'US', asin, [])[1]
    data['products'][0]['stats']['current'][1] += 1
    assert keepa.inspect_basic(data, 'US', asin, [])[1] == ''
    data['products'][0]['stats']['buyBoxIsPrimeExclusive'] = True
    assert 'Prime' in keepa.inspect_basic(data, 'US', asin, [])[1]


def test_escalation_saves_only_lowest_eligible_total(local, monkeypatch):
    from catalog import keepa_patrol
    client, catalog = local
    calls = []
    def lookup(key, market, asin, offers=False):
        calls.append(offers)
        return live(asin) if offers else response(asin)
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setattr(keepa, '_request', lookup)
    path = f"/api/products/{detail(client)['id']}/source-capture/keepa"
    r = client.post(path, json={'variant_sku': 'child-0'})
    assert r.status_code == 200, r.text
    quote = r.json()
    assert calls == [False, True]
    assert quote['keepa']['tokens_consumed'] == 7 and quote['keepa']['tokens_left'] == 93
    assert quote['price_source'] == 'FBM' and quote['selected_price'] == 44.99
    assert quote['fbm_shipping'] == 5 and quote['fbm_price'] == 39.99
    first = client.post('/api/prelisting/preview', json=inputs(client, multiplier='1.2')).json()['items'][0]['variants'][0]
    assert (first['base'], first['price']) == ('44.99', '53.99')
    stats = keepa_patrol.status(catalog)
    assert stats['today']['tokens'] == 7 and stats['totals']['covered'] == 1
    assert stats['today']['reviews'] == 1 and stats['today']['basics'] == 1


@pytest.mark.parametrize('change', [
    dict(isPrimeExcl=True), dict(isPrimeExcl=None), dict(isShippable=False), dict(isPreorder=True),
    dict(primeExclCSV=[200, 1999]), dict(offerCSV=[200, 999, -2]), dict(lastSeen=1), dict(condition=2)])
def test_review_rejects_unverified_offers(change):
    asin = 'B000000000'
    data = live(asin, liveOffersOrder=[6])
    data['products'][0]['offers'][6].update(change)
    with pytest.raises(HTTPException):
        keepa.parse_offers(data, 'US', asin, '异常')


def test_weekly_dedupe_same_asin_two_stores_and_market_isolation(local, monkeypatch):
    from catalog import keepa_patrol as patrol
    from catalog.models import ImportBundle
    from test_prelisting import product
    client, catalog = local
    calls = []
    def lookup(key, market, asin):
        calls.append((market, asin))
        return response(asin, keepa.DOMAINS[market], stats={'current': [-1, 4799]})
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setattr(keepa, '_request', lookup)
    catalog.ingest(ImportBundle(namespace='test2', label='test', listings=[
        product(external_id='other', store='other'), product(external_id='ca', source='Amazon_CA')]))
    with catalog.connect() as db:
        db.execute('DELETE FROM keepa_checks')
    for _ in range(3):
        with catalog.connect() as db:
            db.execute('UPDATE keepa_budget SET tick=0')
        patrol.run_one(catalog)
    assert sorted(calls) == [('CA','B000000000'), ('US','B000000000'), ('US','B999999999')]
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0] == 4
        assert db.execute('SELECT COUNT(*) FROM keepa_checks WHERE due-checked=?', (patrol.WEEK,)).fetchone()[0] == 3
        db.execute('UPDATE keepa_budget SET tick=0')
    assert patrol.run_one(catalog) is None
    assert len(calls) == 3
    with catalog.connect() as db:
        db.execute("UPDATE keepa_checks SET checked=1,due=2 WHERE asin='B999999999'")
        db.execute('UPDATE keepa_budget SET tick=0')
    patrol.run_one(catalog)
    assert len(calls) == 4 and calls[-1] == ('US', 'B999999999')


def test_budget_defers_only_review_then_rejects_member_price(local, monkeypatch):
    from catalog import keepa_patrol as patrol
    client, catalog = local
    original = detail(client)
    calls = []
    def lookup(key, market, asin, offers=False):
        calls.append(offers)
        return live(asin, liveOffersOrder=[0]) if offers else response(asin, stats={'current': [-1]*33+[999]})
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setattr(keepa, '_request', lookup)
    with catalog.connect() as db:
        db.execute('UPDATE keepa_budget SET balance=5')
    path = f"/api/products/{original['id']}/source-capture/keepa"
    assert client.post(path, json={'variant_sku':'child-0'}).status_code == 429
    assert calls == [False] and patrol.status(catalog)['totals']['pending_review'] == 1
    with catalog.connect() as db:
        db.execute('UPDATE keepa_budget SET balance=20')
        db.execute('UPDATE keepa_checks SET due=0')
    with pytest.raises(HTTPException, match='非会员'):
        patrol.run_one(catalog)
    assert calls == [False, True]
    assert detail(client)['variants'] == original['variants']
    assert patrol.status(catalog)['totals']['covered'] == 0
    assert patrol.status(catalog)['totals']['failed'] == 1


def test_concurrent_manual_lookup_and_patrol_pay_once(local, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from catalog import keepa_patrol as patrol
    client, catalog = local
    target = ('US', 'B000000000', detail(client)['id'], 'child-0')
    entered, release = Event(), Event()
    calls = []
    def lookup(key, market, asin):
        calls.append(asin)
        entered.set()
        assert release.wait(5)
        return response(asin, stats={'current': [-1, 4799]})
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setattr(keepa, '_request', lookup)
    with ThreadPoolExecutor(2) as pool:
        job = pool.submit(patrol.run_one, catalog, manual=target)
        try:
            assert entered.wait(5)
            with pytest.raises(HTTPException) as conflict:
                patrol.run_one(catalog, manual=target)
            assert conflict.value.status_code == 409
        finally:
            release.set()
        assert job.result()['selected_price'] == 47.99
    assert patrol.run_one(catalog, manual=target)['keepa']['tokens_consumed'] == 0
    assert calls == ['B000000000']
    with catalog.connect() as db:
        from catalog.account_activity_stats import _capture_rows
        from datetime import date
        assert not _capture_rows(db, date(2026, 1, 1), date(2035, 1, 1), 0)


def test_postgres_queue_at_catalog_scale(local):
    from catalog import keepa_patrol as patrol
    _, catalog = local
    if not catalog.postgres:
        pytest.skip('PostgreSQL queue scale check')
    with catalog.connect() as db:
        db.execute("UPDATE keepa_budget SET cursor_id='~'")
        db.execute('DELETE FROM keepa_checks')
        db.execute("""INSERT INTO keepa_checks(market,asin,due)
                      SELECT 'US','A'||lpad(n::text,9,'0'),?
                      FROM generate_series(1,100000) n""", (int(time.time()) + 600,))
        db.execute("UPDATE keepa_checks SET due=1 WHERE asin='A000090000'")
        db.execute("UPDATE keepa_checks SET due=0,lease_until=? WHERE asin='A000080000'", (int(time.time()) + 120,))
        db.execute('ANALYZE keepa_checks')
    started = time.monotonic()
    assert patrol._claim(catalog)['asin'] == 'A000090000'
    print(f'PostgreSQL 100k queue claim: {(time.monotonic()-started)*1000:.1f} ms')
    assert patrol.status(catalog)['totals']['total'] == 100000


def test_live_quota_shared_refresh_and_stale_fallback(team, monkeypatch, tmp_path):
    from catalog import keepa_quota
    from fastapi.testclient import TestClient
    from test_auth import ORIGIN
    from threading import Event
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setenv('KEEPA_API_KEY','private-test-value')
    monkeypatch.setenv('KEEPA_PATROL_CONFIG', str(tmp_path/'control'))
    url = '/api/keepa/quota'
    assert TestClient(team,base_url=ORIGIN).get(url).status_code == 401
    a, _ = login(team, 'editor')
    b, _ = login(team, 'viewer')
    entered, release = Event(), Event()
    calls = []
    def tokens(key):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return dict(tokensLeft=380,refillRate=20,refillIn=25000,key=key)
    monkeypatch.setattr(keepa,'token_status',tokens)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(a.get,url)
        try:
            assert entered.wait(5)
            assert b.get(url).json()['refreshing']
        finally:
            release.set()
        result = job.result()
    assert 'private-test-value' not in result.text and 'issues' not in result.json()
    reading = b.get(url).json()
    assert reading['remaining'] == 380 and reading['rate'] == 20 and calls == [1]
    assert reading['refill_at'] - reading['observed'] == 25000
    with team.state.catalog.connect() as db:
        keepa_quota.observe(db, dict(tokensLeft=379), reading['observed']+1)
        keepa_quota.observe(db, dict(tokensLeft=450), reading['observed']-1)
        db.execute('UPDATE keepa_live SET attempted=0, observed=observed-31000, started=started-31000')
    monkeypatch.setattr(keepa,'token_status',lambda key: {'error': key})
    stale = a.get(url).json()
    assert stale['remaining'] == 379 and stale['stale']
    monkeypatch.delenv('KEEPA_API_KEY')
    assert a.get(url).json()['remaining'] is None


def test_quota_receipt_and_patrol_share_effective_limit(local, monkeypatch, tmp_path):
    from catalog import keepa_patrol as patrol
    _, catalog = local
    path = tmp_path / 'patrol'
    path.write_text('CA 700 500 basic')
    monkeypatch.setenv('KEEPA_PATROL_CONFIG', str(path))
    monkeypatch.setenv('KEEPA_API_KEY', 'test')
    monkeypatch.setenv('KEEPA_TOKENS_PER_MINUTE', '20')
    def mock_get(path, timeout):
        assert path == '/token?key=test' and timeout == 5
        return dict(tokensLeft=0, refillRate=10, refillIn=20000)
    monkeypatch.setattr(keepa, '_get', mock_get)
    q = patrol.quota(catalog)
    assert q['remaining'] == 0 and not q['stale']
    assert q['hourly_limit'] == patrol.status(catalog)['hourly_limit'] == 100
    with catalog.connect() as db:
        assert db.execute('SELECT refill FROM keepa_budget').fetchone()[0] == 10


def test_quota_history_counts_only_paid_calls_and_successful_patrol(local, monkeypatch):
    from catalog import keepa_patrol as patrol
    client, catalog = local
    monkeypatch.setenv('KEEPA_API_KEY', 'test')
    monkeypatch.setattr(keepa, '_request', lambda key, market, asin: response(asin, stats={'current': [-1, 4799]}))
    target = ('US','B000000000',detail(client)['id'],'child-0')
    patrol.run_one(catalog, manual=target)
    patrol.run_one(catalog, manual=target)
    patrol.run_one(catalog)
    result = patrol.status(catalog)
    assert result['manual_today'] == result['patrol_today'] == result['patrol_speed'] == 1
    assert len(result['trend']) == 24
    assert sum(b['manual']+b['patrol'] for b in result['trend']) == 2
    assert patrol.quota(catalog)['remaining'] == 99


def test_dashboard_only_catalog_admin(team, monkeypatch):
    monkeypatch.setenv('KEEPA_API_KEY', 'private-test-value')
    monkeypatch.setenv('KEEPA_AUTO_PATROL', '0')
    team.state.auth.create_user('manager', PASSWORD, temporary=False, catalog_admin=True)
    client, _ = login(team, 'editor')
    assert client.get('/api/admin/keepa').status_code == 403
    manager, _ = login(team, 'manager')
    result = manager.get('/api/admin/keepa')
    assert result.status_code == 200
    assert result.json()['configured'] and not result.json()['enabled']
    assert 'private-test-value' not in result.text


def test_operator_capture_is_scoped_then_worker_shares_without_another_request(local, monkeypatch):
    from catalog import keepa_patrol as patrol
    from catalog.models import ImportBundle
    from test_prelisting import product
    client, catalog = local
    lid = detail(client)['id']
    catalog.ingest(ImportBundle(namespace='other', label='other', listings=[product(store='other')]))
    monkeypatch.setenv('KEEPA_API_KEY', 'test-secret')
    monkeypatch.setenv('KEEPA_AUTO_PATROL', '1')
    calls = []
    def lookup(key, market, asin):
        calls.append(asin)
        return response(asin, stats={'current': [-1, 4500]})
    monkeypatch.setattr(keepa, '_request', lookup)
    manual = ('US', 'B000000000', lid, 'child-0')
    assert patrol.run_one(catalog, manual=manual)['selected_price'] == 45
    with catalog.connect() as db:
        assert [r[0] for r in db.execute('SELECT listing_id FROM source_captures')] == [lid]
        db.execute("UPDATE keepa_checks SET due=? WHERE asin<>'B000000000'", (int(time.time())+600,))
    patrol.run_one(catalog)
    with catalog.connect() as db:
        assert db.execute('SELECT count(DISTINCT listing_id) FROM source_captures').fetchone()[0] == 2
    assert calls == ['B000000000']


@pytest.mark.parametrize('changes,kind,delay', [
    ({'stats': {'current': [-1, -1]}}, 'no_quote', 86400),
    ({'stats': {'current': [-1, 4799] + [-1]*9 + [0]}}, 'no_quote', 86400),
    ({'productType': 3}, 'nonstandard', 604800),
    ({'stats': {'current': [-1, 4799]},
      'lastUpdate': int(keepa.LANDED_FROM)+1}, 'newer', 604800),
    ({'stats': None}, 'technical', 21600),
    ({'domainId': 6, 'productType': 3}, 'technical', 900),
])
def test_patrol_outcomes_preserve_prices_and_recheck_when_due(local, monkeypatch, changes, kind, delay):
    from catalog import keepa_patrol as patrol
    client, catalog = local
    monkeypatch.setenv('KEEPA_API_KEY', 'test')
    original = detail(client)
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    calls = []
    def lookup(key, market, asin):
        calls.append(asin)
        return response(asin, **changes) if len(calls) == 1 else response(asin, stats={'current': [-1, 4799]})
    monkeypatch.setattr(keepa, '_request', lookup)
    with catalog.connect() as db:
        db.execute("UPDATE keepa_checks SET due=? WHERE asin<>'B000000000'", (now+2*patrol.WEEK,))
    with pytest.raises(HTTPException):
        patrol.run_one(catalog)
    state = patrol.status(catalog)
    assert state['today']['outcomes'] == {kind: 1}
    assert state['today']['unclassified'] == 0 and state['today']['tokens'] == 1
    assert state['totals']['covered'] == 0 and state['totals']['retained'] == int(kind!='technical')
    assert state['issues'][0]['due'] == now + delay
    assert detail(client)['variants'] == original['variants']
    with catalog.connect() as db:
        patrol.enqueue(db, 'Amazon', ['B000000000'])
    now += delay-1
    assert patrol.run_one(catalog) is None
    assert calls == ['B000000000']
    now += 1
    assert patrol.run_one(catalog)['selected_price'] == 47.99
    assert calls == ['B000000000']*2
    assert not patrol.status(catalog)['issues']


def test_patrol_cooldown_does_not_block_operator_or_count_lost_leases(local, monkeypatch):
    from catalog import keepa_patrol as patrol
    client, catalog = local
    monkeypatch.setenv('KEEPA_API_KEY', 'test')
    monkeypatch.setattr(keepa, '_request', lambda key, market, asin: response(asin, stats={'current': [-1, -1]}))
    target = ('US', 'B000000000', detail(client)['id'], 'child-0')
    with pytest.raises(keepa.RetainedPrice):
        patrol.run_one(catalog)
    with catalog.connect() as db:
        db.execute('UPDATE keepa_usage SET errors=errors+616')
    with pytest.raises(keepa.RetainedPrice):
        patrol.run_one(catalog, manual=target)
    with pytest.raises(HTTPException) as paused:
        patrol.run_one(catalog, manual=target)
    assert paused.value.status_code == 429
    patrol._complete(catalog, dict(market='US', asin=target[1], lease='expired', failures=0),
                     error=HTTPException(409, 'changed'))
    today = patrol.status(catalog)['today']
    assert today['outcomes'] == {'no_quote': 2} and today['unclassified'] == 616
    assert today['tokens'] == 2


def test_price_retained_is_distinct_from_target_change(local, monkeypatch):
    from catalog import keepa_patrol as patrol
    _, catalog = local
    monkeypatch.setenv('KEEPA_API_KEY', 'test')
    monkeypatch.setattr(keepa, '_request', lambda key, market, asin: response(asin, stats={'current': [-1, 4799]}))
    def changed(*args):
        raise HTTPException(409, '商品站点或变体已变更')
    monkeypatch.setattr(patrol, '_save', changed)
    with pytest.raises(HTTPException, match='变体已变更'):
        patrol.run_one(catalog)
    state = patrol.status(catalog)
    assert state['today']['outcomes'] == {'conflict': 1}
    assert state['totals']['retained'] == 0


def test_existing_patrol_queue_rescheduled_once_from_last_attempt(local):
    from catalog import keepa_patrol as patrol
    _, catalog = local
    stamp = int(time.time()) - 60
    cases = [
        ('Keepa 暂无有效的新品含运费总价，未更新价格（本次消耗 1 tokens）', 1, 6, 24, 'no_quote'),
        ('Keepa 未找到可用的标准商品报价', 2, 12, 168, 'nonstandard'),
        ('Keepa 报价早于已有有效报价，未覆盖', 4, 24, 168, 'newer'),
        ('无可更新的商品，已有更新报价或变体变更', 1, 6, 6, ''),
    ]
    with catalog.connect() as db:
        db.execute('DELETE FROM migrations WHERE version=2026122901')
        for i, (reason, fails, before, *_rest) in enumerate(cases):
            db.execute("""INSERT INTO keepa_checks(market,asin,priority,error,failures,due)
                          VALUES('CA',?,2,?,?,?)""", (f'A{i:09}', reason, fails, stamp + before*3600))
        patrol.initialize(db)
        patrol.initialize(db)
        rows = db.execute("SELECT * FROM keepa_checks WHERE market='CA' ORDER BY asin").fetchall()
        for row, (_, fails, before, after, kind) in zip(rows, cases, strict=True):
            assert row['outcome'] == kind and row['due'] == stamp + after*3600
            assert row['failures'] == (0 if kind else fails)
            assert row['manual_after'] == (stamp + before*3600 if kind else 0)
    state = patrol.status(catalog)
    assert not state['today'] and state['totals']['cooling'] == 3

"""Exercise the actual store list, binding, market and lease checks with an offline Marketplace."""
import httpx
import pytest

from catalog import stock_patrol
from catalog.models import ImportBundle
from catalog.walmart_publishing_client import WalmartPublishingClient
from test_auth import PASSWORD, login, team
from test_store_items import ItemsRemote, bind, vault
from test_store_price_watch import myz

API = '/api/store-items/stock-patrol/'
US = API+'US'
ASIN = 'B0BBM7QJPH'
SKU = 'GXG1N654EG'


@pytest.fixture
def patrol(team, vault, monkeypatch):
    team.state.auth.create_user('owner', PASSWORD, temporary=False, catalog_admin=True)
    client, _ = login(team, 'owner')
    catalog = team.state.catalog
    remote = ItemsRemote().install(team)
    stores = [s['id'] for s in client.get('/api/listing-stores').json()[:2]]
    for i, sid in enumerate(stores):
        remote.partner = str(100009+i)
        bind(client, sid)
    catalog.ingest(ImportBundle(namespace='digitemperor', label='demo', listings=[
        myz(SKU, 'one', ASIN), myz('OTHER', 'two', ASIN), myz('NEXT', 'one', 'B000000001'),
        myz('RETIRED', 'one', 'B000000002')]))
    state = {'fail':False}

    def handle(r):
        if r.url.path != '/v3/items':
            return remote.handler(r)
        assert r.method == 'GET'
        if state['fail']:
            return httpx.Response(500)
        skus = [SKU, 'NEXT', 'NOT-IN-LIBRARY'] if remote.partner == '100009' else ['OTHER']
        rows = [remote.item() | {'sku':sku} for sku in skus]
        rows.append(remote.item() | {'sku':'RETIRED', 'lifecycleStatus':'RETIRED'})
        return httpx.Response(200,json=dict(ItemResponse=rows,totalItems=len(rows)))
    team.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handle))
    session = team.state.walmart_publisher.session
    def shop(credentials, partner_id, **kwargs):
        remote.partner = partner_id
        return session(credentials, partner_id, **kwargs)
    monkeypatch.setattr(team.state.walmart_publisher, 'session', shop)
    now = [1800000000]
    monkeypatch.setattr(stock_patrol, 'time', lambda: now[0])
    with catalog.connect() as db:
        db.execute("UPDATE keepa_checks SET outcome='no_quote' WHERE market='US' AND asin=?", (ASIN,))
    return client, catalog, stores, now, state


def receipt(task, text):
    return dict(**task, availability=text, postal='10001', source_url='https://www.amazon.com/dp/'+task['asin'])


def test_patrol_isolation_and_cross_store_filter(patrol):
    client, catalog, stores, now, state = patrol
    other, _ = login(client.app, 'viewer')
    assert other.get(US).status_code == other.post(US+'/sync').status_code == 403
    assert client.post(US+'/sync').status_code == 200
    report = client.get(US).json()
    assert (report['stores'],report['skus'],report['totals']['total']) == (2,3,2), report
    assert report['totals']['priority'] == 1
    assert client.post(API+'CA/claim').json() == []
    a, b = client.post(US+'/claim?count=4').json()
    assert a['asin'] == ASIN
    assert b['asin'] == 'B000000001'
    assert client.post(US+'/claim').json() == []
    body = receipt(a,'Only 5 left in stock')
    for bad in [{'postal':'M5V 3L9'}, {'source_url':'https://www.amazon.ca/dp/'+ASIN},
                {'price':123}, {'source_url':'https://www.amazon.com/dp/B000000001'}]:
        assert client.post(US+'/result',json=body|bad).status_code == 422
    assert client.post(US+'/result',json=body).json()['state']=='in'
    assert client.post(US+'/result',json=body).status_code==409
    assert client.post(US+'/result',json=b|{'failure':'cancel'}).status_code==200
    now[0]+=86401
    again = client.post(US+'/claim').json()[0]
    assert again['asin']==ASIN
    assert client.post(US+'/result',json=receipt(again,'Only 4 left in stock')).json() == dict(state='low',change='lost')
    status = client.get(US).json()
    assert status['today']['lost']==status['totals']['low']==status['trend'][-1]['success']==1
    for sid, sku in zip(stores,[SKU,'OTHER']):
        url = f'/api/store-items/{sid}/ranking?metric=catalog&stock=lost'
        assert client.get(url).json()['state']=='loading'
        item, = client.get(url).json()['items']
        comparison = item['comparison']
        assert item['sku'] == sku
        assert comparison['previous_stock'] == 'in' and comparison['current_stock'] == 'low'
        assert comparison['stock'] == 'lost' and comparison['stock_at']
        assert client.get(url.replace('stock=lost', 'stock=restored')).json()['total'] == 0
    with catalog.connect() as db:
        assert not db.execute('SELECT 1 FROM source_captures').fetchone()
        assert db.execute("SELECT outcome FROM keepa_checks WHERE asin=?",(ASIN,)).fetchone()[0]=='no_quote'
    state['fail']=True
    client.post(US+'/sync?force=true')
    status = client.get(US).json()
    assert '失败' in status['sync']['message'] and status['skus']==3


def test_store_inventory_tracks_pending_first_check_and_review_on_cached_pages(patrol):
    client, catalog, stores, now, _ = patrol
    api = f'/api/store-items/{stores[0]}'

    def info():
        return next(i['comparison'] for i in client.get(api).json()['items'] if i['sku'] == SKU)

    assert info()['stock_patrol'] == 'unlinked'
    client.post(US+'/sync')
    assert info()['stock_patrol'] == 'pending'
    with catalog.connect() as db:
        lid = db.execute('SELECT listing_id FROM variants WHERE sku=?', (SKU,)).fetchone()[0]
        db.execute('INSERT INTO source_captures VALUES(?,?,?,?,?,?,?)',
                   ('old', lid, SKU, ASIN, '2026-11-28T08:15:00+00:00', None, '{"method":"browser"}'))
    before = info()
    assert before['current_stock'] == 'unknown' and before['stock_source'] == 'capture'
    task = client.post(US+'/claim').json()[0]
    assert task['asin'] == ASIN
    assert client.post(US+'/result', json=receipt(task, '')).status_code == 200
    failed = info()
    assert failed['stock_patrol'] == 'review' and failed['stock_issue']
    assert failed['stock_at'] == before['stock_at'] and failed['stock_attempted_at'] != failed['stock_at']
    now[0] += 901
    task = client.post(US+'/claim?count=4').json()
    retry = next(t for t in task if t['asin'] == ASIN)
    assert client.post(US+'/result', json=receipt(retry, 'In Stock')).status_code == 200
    for sid, sku in zip(stores, [SKU, 'OTHER']):
        page = client.get(f'/api/store-items/{sid}').json()
        result = next(i['comparison'] for i in page['items'] if i['sku'] == sku)
        assert (result['previous_stock'], result['current_stock'], result['stock']) == ('unknown', 'in', 'unknown')
        assert result['stock_source'] == 'patrol' and result['stock_patrol'] == 'checked'
        assert 'stock_issue' not in result


def test_unknown_does_not_replace_stock_or_accept_expired_lease(patrol):
    client,catalog,stores,now,_=patrol
    client.post(US+'/sync')
    first = client.post(US+'/claim').json()[0]
    now[0]+=700
    new = client.post(US+'/claim').json()[0]
    assert new['asin']==first['asin'] and new['lease']!=first['lease']
    assert client.post(US+'/result',json=receipt(first,'In Stock')).status_code==409
    client.post(US+'/result',json=receipt(new,'In Stock'))
    now[0]+=86401
    task = client.post(US+'/claim').json()[0]
    assert client.post(US+'/result',json=receipt(task,'')).json()['state']=='unknown'
    totals=client.get(US).json()['totals']
    assert totals['available']==totals['issues']==1
    items = client.get(f'/api/store-items/{stores[0]}').json()['items']
    last = next(i['comparison'] for i in items if i['sku'] == SKU)
    assert last['current_stock'] == 'in' and last['stock_patrol'] == 'review'
    assert last['stock_attempted_at'] > last['stock_at']
    with catalog.connect() as db:
        db.execute('UPDATE walmart_accounts SET revision=revision+1')
    assert client.get(US).json()['totals']['total']==0


def test_recent_volume_is_a_statistic_not_a_claim_limit(patrol):
    client, catalog, _, now, _ = patrol
    client.post(US+'/sync')
    with catalog.connect() as db:
        db.executemany("""INSERT INTO amazon_stock_history
            (id,market,asin,at,state,evidence,change_kind,issue)
            VALUES(?,'US',?,?,'in','In Stock','same','')""",
            [(str(i), f'B{i:09d}', now[0]-60) for i in range(1200)])
    assert client.get(US).json()['today']['speed'] == 1200
    task = client.post(US+'/claim').json()[0]
    assert client.post(US+'/result', json=receipt(task, 'In Stock')).status_code == 200
    assert client.get(US).json()['today']['speed'] == 1201
    assert client.post(US+'/claim').json()[0]['asin'] != task['asin']


def test_patrol_monitor_is_cross_account_scoped_and_ordered(patrol):
    admin, _, _, now, _ = patrol
    admin.app.state.auth.create_user('station', PASSWORD, 'stock_patrol', temporary=False)
    station, _ = login(admin.app, 'station')
    viewer, _ = login(admin.app, 'viewer')
    url = US+'/heartbeat'
    pulse = dict(run_id='f'*32, seq=1, phase='running', slots=4, busy=4, completed=0)
    assert viewer.post(url, json=pulse).status_code == viewer.get(API+'monitor').status_code == 403
    assert station.post(url, headers={'X-CSRF-Token':''}, json=pulse).status_code == 403
    assert station.post(url, json=dict(pulse, slots=3)).status_code == 422
    assert station.post(url, json=pulse).status_code == 200
    assert station.post(API+'CA/heartbeat', json=dict(pulse, phase='verification', asin=ASIN)).status_code == 200
    assert station.get(API+'monitor').status_code == 200

    def phase(site='US'):
        return admin.get(API+'monitor').json()['sites'][site]['runners'][0]['phase']

    assert phase() == 'running' and phase('CA') == 'verification'
    now[0] += 150
    assert phase() == 'offline'
    now[0] += 31
    station.post(url, json=dict(pulse, seq=2))
    assert phase() == 'stalled'
    station.post(url, json=dict(pulse, seq=3, completed=1))
    assert phase() == 'running'
    station.post(url, json=dict(pulse, seq=5, phase='idle', busy=0))
    station.post(url, json=dict(pulse, seq=4))
    assert phase() == 'idle'
    station.post(url, json=dict(pulse, seq=6, phase='paused', busy=0))
    station.post(url, json=dict(pulse, seq=7))
    assert phase() == 'paused'
    station.post(url, json=dict(pulse, run_id='a'*32))
    assert phase() == 'running' and phase('CA') == 'offline'
    assert admin.get(API+'monitor').json()['sites']['US']['previous']['phase'] == 'paused'


def test_unknown_diagnostic_and_independent_tab_close(patrol):
    client, _, _, now, _ = patrol
    client.post(US+'/sync')
    a,b = client.post(US+'/claim?count=2').json()
    assert client.get(API+'monitor').json()['sites']['US']['pending'] == 2
    assert client.post(US+'/result',json=dict(**a, failure='closed')).json()['state']=='unknown'
    assert client.post(US+'/result',json=dict(receipt(b,''),reason='conflict')).json()['state']=='unknown'
    assert {r['issue'] for r in client.get(US).json()['recent']} == {'巡检标签页已关闭','购买区库存提示不一致'}
    assert client.get(API+'monitor').json()['sites']['US']['last'] == now[0]


def test_review_queue_cooldown_retry_success_and_legacy_rows(patrol):
    client, catalog, _, now, _ = patrol
    client.post(US+'/sync')
    a, b = client.post(US+'/claim?count=2').json()
    assert client.post(US+'/result', json=dict(a, failure='redirect', observed='B0B6VRYHSM')).status_code == 200
    client.post(US+'/result', json=dict(b, failure='cancel'))
    claim = US+'/claim?review_first=true'
    q = client.get(US+'?review_code=redirect').json()['review']
    assert q['total'] == 1 and q['ready'] == q['running'] == 0
    assert q['items'][0]['due'] == now[0]+900 and q['items'][0]['rechecks'] == 0
    assert ASIN+' → B0B6VRYHSM' in q['items'][0]['issue']
    assert not client.get(API+'CA').json()['review']['items']
    now[0] += 899
    first, = client.post(claim).json()
    assert not first.pop('review') and first['asin'] == b['asin']
    client.post(US+'/result', json=dict(first, failure='cancel'))
    now[0] += 1
    retry, = client.post(claim).json()
    assert retry.pop('review') and retry['asin'] == a['asin']
    assert client.get(US).json()['review']['running'] == 1
    assert client.post(US+'/result', json=dict(retry, failure='verification_timeout')).status_code == 200
    q = client.get(US+'?review_code=verification_timeout').json()['review']
    assert q['items'][0]['rechecks'] == 1 and q['ready'] == 0
    assert client.get(US+'?review_code=redirect').json()['review']['total'] == 0
    with catalog.connect() as db:
        db.execute("UPDATE amazon_stock_checks SET issue='商品页未核实',due=? WHERE asin=?", (now[0],b['asin']))
    assert client.get(US+'?review_code=legacy').json()['review']['items'][0]['asin'] == b['asin']
    now[0] += 900
    old, retry = client.post(claim+'&count=4').json()
    assert old.pop('review') and retry.pop('review') and old['asin'] == b['asin']
    assert not client.post(claim).json()
    for task in (old, retry):
        assert client.post(US+'/result', json=receipt(task,'In Stock')).json()['state'] == 'in'
    data = client.get(US).json()
    assert not data['review']['items'] and data['totals']['available'] == 2
    assert {r['issue_code'] for r in data['recent']} == {'', 'redirect', 'verification_timeout'}
    assert not client.post(claim).json()


def test_review_mixed_claim_and_released_lease(patrol):
    client, catalog, _, now, _ = patrol
    client.post(US+'/sync')
    with catalog.connect() as db:
        db.execute("UPDATE amazon_stock_checks SET issue='商品页未核实' WHERE asin=?", (ASIN,))
    normal, = client.post(US+'/claim?review_first=false').json()
    assert not normal.pop('review') and normal['asin'] != ASIN
    client.post(US+'/result', json=dict(normal, failure='cancel'))
    review, normal = client.post(US+'/claim?review_first=true&count=2').json()
    assert review.pop('review') and not normal.pop('review')
    assert client.post(US+'/result', json=dict(review, failure='redirect', observed='not an ASIN')).status_code == 422
    assert client.post(US+'/result', json=dict(review, failure='cancel')).status_code == 200
    q = client.get(US).json()['review']
    assert q['ready'] == 1 and q['items'][0]['rechecks'] == 0
    again, = client.post(US+'/claim?review_first=false').json()
    assert again.pop('review') and again['asin'] == review['asin']
    assert client.post(US+'/result', json=dict(review, failure='reader')).status_code == 409
    client.post(US+'/result', json=dict(again, failure='identity', observed='B0B6VRYHSM'))
    assert client.get(US).json()['review']['reasons'][0]['code'] == 'identity'


def test_helper_diagnostics_survive_recovery_and_ignore_stale_heartbeats(patrol, caplog):
    client, catalog, _, now, _ = patrol
    pulse = dict(run_id='b'*32, seq=1, phase='retry', detail='helper_timeout',
                 slots=4, busy=3, completed=42, asin=ASIN)
    url = US+'/heartbeat'
    assert client.post(url, json=pulse).status_code == 200
    now[0] += 20
    client.post(url, json=dict(pulse, seq=2))
    client.post(url, json=dict(pulse, seq=4, phase='running', detail='offer', completed=43, asin='B000000002'))
    client.post(url, json=dict(pulse, seq=3, phase='failed', detail='helper_permission'))
    events = [r.message for r in caplog.records if r.message.startswith('Stock patrol market=')]
    assert len(events) == 2
    assert 'market=US event=retry' in events[0] and '握手超过10秒' in events[0]
    assert 'busy=3/4' in events[0] and '每30秒检测' in events[0]
    assert 'event=recovered' in events[1] and 'asin='+ASIN in events[1]
    sites = client.get(API+'monitor').json()['sites']
    assert sites['US']['runners'][0]['phase'] == 'running'
    assert sites['US']['last_helper_event'] == dict(at=now[0]-20, phase='retry', detail='helper_timeout', asin=ASIN)
    assert sites['CA']['last_helper_event'] is None
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM amazon_stock_helper_events').fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM amazon_stock_history').fetchone()[0] == 0
    now[0] += 7*86400
    assert client.get(API+'monitor').json()['sites']['US']['last_helper_event'] is None


def test_stop_log_has_actionable_diagnosis_without_untrusted_text(patrol, caplog):
    client, _, _, _, _ = patrol
    url = API+'CA/heartbeat'
    pulse = dict(run_id='c'*32, seq=1, phase='retry', detail='request', stage='claim',
                 slots=4, busy=0, completed=42, fault='http', http_status=503)
    assert client.post(url, json=dict(pulse, fault='secret\nforged')).status_code == 422
    assert client.post(url, json=pulse).status_code == 200
    assert client.post(url, json=dict(pulse, seq=2, http_status=504)).status_code == 200
    stop = dict(pulse, seq=3, phase='failed', detail='report', stage='result', http_status=403, asin=ASIN, attempt=1)
    assert client.post(url, json=stop).status_code == 200
    client.post(url, json=dict(pulse, seq=4))
    runner = client.get(API+'monitor').json()['sites']['CA']['runners'][0]
    assert runner['phase'] == 'failed' and '回传库存失败 HTTP 403' in runner['diagnostic']
    client.post(url, json=dict(run_id='d'*32, seq=1, phase='paused', slots=2, busy=0, completed=0))
    events = [r.message for r in caplog.records if r.message.startswith('Stock patrol market=')]
    assert len(events) == 4 and 'secret' not in str(events)
    assert '领取任务失败 HTTP 503' in events[0] and '网关超时' in events[1]
    assert 'market=CA event=failed' in events[2] and 'asin='+ASIN in events[2]
    assert 'stage=result fault=http http=403 completed=42' in events[2]
    assert 'event=paused' in events[3] and '主动暂停' in events[3]

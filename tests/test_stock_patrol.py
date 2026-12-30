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

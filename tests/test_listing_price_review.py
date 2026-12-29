import json
import pytest

from catalog.models import ImportBundle
from catalog.listing_price_review import MISSING
from catalog.walmart_publishing import source_issues
from test_walmart_publishing import publishing, ready, submission
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault
from test_prelisting import product, inputs, create
from test_auth import team, login


@pytest.fixture
def amazon(publishing):
    return amazon_batch(publishing)


def amazon_batch(publishing, *, missing_title=False):
    c,catalog,fake,settings,_,_,remote=publishing
    goods=[]
    for index in (70,71):
        p=product(index,brand='NewBrand')
        v=p.variants[0];v.source_facts={'asin':v.asin,'currency':'USD'}
        v.ean='012345678905' if index==70 else '012345678912'
        v.copy.title='' if missing_title else 'Wood chair'
        v.copy.description='Wooden chair for home';v.copy.features=['Wood frame']
        v.images=['https://example.com/chair.jpg']
        goods.append(p)
    catalog.ingest(ImportBundle(namespace='test-amazon',label='test',listings=goods))
    b,_=create(c,inputs(c,filters={'source':'Amazon'}))
    base=f"/api/prelisting/batches/{b['id']}/walmart"
    assert c.post(base+'/prepare').status_code==200
    env=(c,catalog,fake,settings,b,base,remote)
    doc=c.get(base).json()
    if not missing_title:
        for row in doc['rows']: row['orderable']['price']=102.05
        assert c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).status_code==200
    ready(env)
    return env


def confirm(c,base,doc,sku):
    return c.post(base+'/verify-source-price',json={'revision':doc['revision'],'platform_sku':sku})


def test_confirmation_clears_only_missing_price_and_allows_actual_submit(amazon):
    c,catalog,_,_,b,base,remote=amazon
    doc=c.get(base).json();sku=doc['rows'][0]['platform_sku'];other=doc['rows'][1]['platform_sku']
    assert any(e.get('code')=='source_price_review' for e in doc['validation']['rows'][sku]['errors'])
    response=confirm(c,base,doc,sku);assert response.status_code==200,response.text
    verified=response.json()
    assert verified['source_price_reviews'][sku]['price']==102.05
    assert other not in verified['source_price_reviews']
    assert not verified['validation']['current']
    assert confirm(c,base,verified,sku).json()['revision']==verified['revision']
    checked=c.post(base+'/validate',json={'revision':verified['revision']}).json()
    assert checked['validation']['rows'][sku]['valid'],checked['validation']
    assert not checked['validation']['rows'][other]['valid']
    response=c.post(base+'/submit',json=submission(checked,skus=[sku]))
    assert response.status_code==200,response.text
    assert len(remote.posts)==1
    assert confirm(c,base,c.get(base).json(),sku).status_code==200
    with catalog.connect() as db:
        records=db.execute("SELECT details_json FROM walmart_listing_events WHERE batch_id=? AND action='verify_source_price'",(b['id'],)).fetchall()
        assert len(records)==1 and json.loads(records[0][0])['source_sku']==doc['rows'][0]['source_sku']


def test_stale_invalid_price_and_other_errors_are_not_bypassed(amazon):
    c,_,_,_,_,base,_=amazon
    doc=c.get(base).json();sku=doc['rows'][0]['platform_sku']
    assert confirm(c,base,doc | {'revision':doc['revision']-1},sku).status_code==409
    assert confirm(c,base,doc,'other-store-sku').status_code==404
    doc['rows'][0]['orderable'].pop('price')
    doc=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    assert confirm(c,base,doc,sku).status_code==422
    doc['rows'][0]['orderable']['price']=102.05
    doc['rows'][0]['fulfillment_center_id']='wrong-node'
    doc=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    doc=confirm(c,base,doc,sku).json()
    checked=c.post(base+'/validate',json={'revision':doc['revision']}).json()
    assert not checked['validation']['rows'][sku]['valid']
    assert any('发货仓' in e['message'] for e in checked['validation']['rows'][sku]['errors'])


def test_price_changes_source_refresh_and_other_batches_need_new_confirmation(amazon):
    c,catalog,_,_,b,base,_=amazon
    doc=c.get(base).json();sku=doc['rows'][0]['platform_sku']
    doc=confirm(c,base,doc,sku).json()
    doc['rows'][0]['orderable']['price']=105
    changed=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    assert not changed['source_price_reviews']
    changed=confirm(c,base,changed,sku).json()
    refreshed=c.post(base+'/refresh-source',json={'revision':changed['revision']}).json()
    assert not refreshed['source_price_reviews']
    assert 'price' not in refreshed['rows'][0]['orderable']


def test_only_missing_price_is_waived_not_stock_or_identity():
    variant=dict(sku='one',platform_sku='A',price=None,error=MISSING,stock='0')
    other=variant | {'sku':'two','platform_sku':'B'}
    item=dict(source='Amazon',variants=[variant,other],observed_at='2026-11-01T00:00:00Z',
              errors=[f'one：{MISSING}',f'two：{MISSING}','来源 ASIN 与价格证据不一致'])
    errors=source_issues(item,variant,True)
    assert len(errors)==2 and any('库存' in e for e in errors) and any('ASIN' in e for e in errors)


def test_viewer_cannot_confirm(team):
    client,_=login(team,'viewer')
    assert client.post('/api/prelisting/batches/any/walmart/verify-source-price',json={'revision':1,'platform_sku':'one'}).status_code==403


def test_manual_original_calculates_and_confirms_only_current_sku(amazon):
    c,catalog,_,_,b,base,remote=amazon
    doc=c.get(base).json();sku=doc['rows'][0]['platform_sku']
    before_other=doc['rows'][1]
    doc['rows'][0]['orderable'].pop('price')
    doc['rows'][0]['orderable'].pop('msrp',None)
    doc=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    basis=doc['basis']
    payload=dict(revision=doc['revision'],platform_sku=sku,original_price='72.89')
    response=c.post(base+'/verify-source-price',json=payload)
    assert response.status_code==200,response.text
    result=response.json();row=result['rows'][0]
    assert row['orderable']['price']==87.99  # fixture multiplier 1.2, dollar part + .99
    assert row['orderable']['msrp']==175.98
    assert result['rows'][1]==before_other and result['basis']==basis
    review=result['source_price_reviews'][sku]
    assert review['original_price']=='72.89' and review['multiplier']=='1.2'
    assert review['method']=='manual_original'
    again=c.post(base+'/verify-source-price',json=payload | {'revision':result['revision']}).json()
    assert again['revision']==result['revision']
    checked=c.post(base+'/validate',json={'revision':result['revision']}).json()
    assert checked['validation']['rows'][sku]['valid'],checked['validation']
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0]==0
        events=db.execute("SELECT details_json FROM walmart_listing_events WHERE batch_id=? AND action='verify_source_price'",(b['id'],)).fetchall()
        assert len(events)==1 and json.loads(events[0][0])['original_price']=='72.89'
    assert not remote.posts and not remote.stock


@pytest.mark.parametrize('original',['0','-1','NaN','Infinity','10000001','0.001','10000000'])
def test_invalid_manual_original_never_writes(amazon,original):
    c,_,_,_,_,base,_=amazon
    before=c.get(base).json();sku=before['rows'][0]['platform_sku']
    response=c.post(base+'/verify-source-price',json=dict(revision=before['revision'],platform_sku=sku,original_price=original))
    assert response.status_code==422,response.text
    after=c.get(base).json()
    assert after['revision']==before['revision'] and after['rows']==before['rows']
    assert not after['source_price_reviews']


def test_manual_original_resyncs_custom_msrp_and_checks_revision(amazon):
    c,_,_,_,_,base,_=amazon
    doc=c.get(base).json();sku=doc['rows'][0]['platform_sku']
    doc['rows'][0]['orderable']['msrp']=111
    doc=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    payload=dict(revision=doc['revision'],platform_sku=sku,original_price='70')
    assert c.post(base+'/verify-source-price',json=payload | {'revision':doc['revision']-1}).status_code==409
    assert c.post(base+'/verify-source-price',json=payload | {'platform_sku':'other-store'}).status_code==404
    result=c.post(base+'/verify-source-price',json=payload).json()
    assert result['rows'][0]['orderable']['price']==84.99
    assert result['rows'][0]['orderable']['msrp']==169.98


def test_inline_costs_use_batch_multiplier_persist_and_leave_evidence_untouched(amazon):
    c,_,_,_,_,base,_=amazon
    doc=c.get(base).json()
    first,second=doc['rows']
    sku=first['platform_sku']
    data={k:doc[k] for k in ('revision','version','rows')}
    def change(key, fee):
        return c.patch(base,json={**data,'amazon_costs':{key:{'original_price':'72.89','shipping_fee':fee}}})
    for fee in ('', '-1', '0.003', 'NaN'):
        assert change(sku,fee).status_code==422
    assert change('unknown','0').status_code==422
    result=change(sku,'2.11')
    assert result.status_code==200,result.text
    saved=c.get(base).json()
    assert saved['rows'][0]['orderable']['price']==90.99
    assert saved['rows'][0]['orderable']['msrp']==181.98
    assert saved['basis']==doc['basis'] and saved['rows'][1]==second
    assert saved['source_price_reviews'][sku]['shipping_fee']=='2.11'
    assert not saved['validation']['current']
    assert change(sku,'0').status_code==409
    data.update(revision=saved['revision'],rows=saved['rows'])
    free=change(sku,'0').json()
    assert free['rows'][0]['orderable']['price']==87.99
    assert free['source_price_reviews'][sku]['shipping_fee']=='0'
    checked=c.post(base+'/validate',json={'revision':free['revision']}).json()
    assert checked['validation']['rows'][sku]['valid']
    assert not checked['validation']['rows'][second['platform_sku']]['valid']

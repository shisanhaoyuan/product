"""Offline CA Global API contract tests; never contact or publish to real stores.

Localized Orderable content and Header follow the official MP_ITEM_INTL sample:
https://developer.walmart.com/file/mp/ca/bulk-item-setup.zip
This deliberately small test schema is not a production category specification.
"""
import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from catalog.app import create_app
from catalog.giga import GigaSettings, sync_page
from catalog.walmart_canada import DEFAULT_NODE, import_specs
from catalog.walmart_client import WalmartError
from catalog.walmart_publishing import read_feed
from catalog.walmart_publishing_client import WalmartPublishingClient, SubmissionUnknown
from catalog.listing_generation_jobs import start_job, run_job
from test_giga import FakeClient, settings
from test_giga_canada import canada
from test_prelisting import inputs, create
from test_walmart_accounts import vault, Remote, INPUT, CLIENT
from test_walmart_publishing import PublisherRemote, spec, PT, submission

VERSION = '3.15'


def canadian_spec():
    shape=spec()
    header={'subCategory':'furniture','sellingChannel':'marketplace','processMode':'REPLACE',
            'mart':'WALMART_CA','locale':['en','fr'],'version':VERSION,'subset':'EXTERNAL'}
    shape['properties']['MPItemFeedHeader']={'type':'object','properties':{
        k:{'enum':[v]} for k,v in header.items()},'required':list(header),'additionalProperties':False}
    item=shape['properties']['MPItem']['items']['properties']
    visible=item['Visible']['properties'][PT]
    visible.pop('allOf')
    for key in ('assembledProductHeight','isProp65WarningRequired','prop65WarningText'):
        visible['properties'].pop(key)
        if key in visible['required']:visible['required'].remove(key)
    for key in ('productName','brand','shortDescription','keyFeatures','mainImageUrl'):
        field=visible['properties'].pop(key)
        if key in ('productName','brand','shortDescription'):
            field={'type':'object','properties':{'en':field},'required':['en'],'additionalProperties':False}
        elif key=='keyFeatures':
            field['items']={'type':'object','properties':{'en':field['items']},'required':['en'],'additionalProperties':False}
        item['Orderable']['properties'][key]=field
        visible['required'].remove(key)
        item['Orderable']['required'].append(key)
    visible['properties']['color']={'type':'array','items':{'type':'object','properties':{
        'en':{'type':'string','enum':['Brown','White']}},'required':['en'],'additionalProperties':False}}
    visible['required'].append('color')
    return shape


class CanadaRemote(PublisherRemote):
    def __init__(self):
        super().__init__();self.node=DEFAULT_NODE
        self.lag_posts=[];self.lag_days={}

    def handler(self,request):
        assert request.headers['WM_MARKET']=='ca'
        assert request.headers['WM_GLOBAL_VERSION']=='3.1'
        assert request.url.path not in ('/v3/settings/partnerprofile','/v3/items/taxonomy','/v3/items/spec',
                                        '/v3/settings/shipping/shipnodes')
        if request.url.path=='/v3/feeds' and request.method=='POST':
            if request.url.params['feedType']=='lagtime':
                data=json.loads(request.content)
                assert data['lagTimeHeader']=={'version':'1.0'}
                self.lag_posts.append(data['lagTime'])
                self.lag_days.update({r['sku']:r['fulfillmentLagTime'] for r in data['lagTime']})
                return httpx.Response(200,json={'feedId':'ca-lag-1'})
            assert request.url.params['feedType']=='MP_ITEM_INTL'
        if request.url.path=='/v3/feeds/ca-lag-1':
            return httpx.Response(200,json={'feedId':'ca-lag-1','feedStatus':'PROCESSED'})
        if request.url.path=='/v3/lagtime':
            sku=request.url.params['sku']
            return httpx.Response(200,json={'sku':sku,'fulfillmentLagTime':self.lag_days[sku]})
        if request.url.path=='/v3/inventory':
            assert 'shipNode' not in request.url.params
            self.calls.append(request)
            sku=request.url.params['sku']
            if request.method=='PUT':
                data=json.loads(request.content);assert data['sku']==sku
                self.stock[sku]=data['quantity']['amount']
            return httpx.Response(200,json={'sku':sku,'quantity':{'unit':'EACH','amount':self.stock.get(sku,0)}})
        response=super().handler(request)
        if request.url.path=='/v3/feeds' and request.method=='GET':
            body=response.json()
            for feed in body['results']['feed']:
                feed['feedType']='MP_ITEM_INTL';feed.pop('partnerId')
            return httpx.Response(200,json=body)
        return response


@pytest.fixture
def ca_publishing(tmp_path, canada, vault):
    app=create_app(tmp_path/'ca-publish.db');c=TestClient(app)
    fake=FakeClient(currency='CAD')
    for s in fake.stock:s['sellerInventoryInfo']['sellerAvailableInventory']=25
    for d,upc in zip(fake.detail,['012345678905','012345678912']):d['upc']=upc
    sync_page(app.state.catalog,canada,1,client=fake)
    sid=inputs(c)['store_id']
    Remote().install(app)
    r=c.post('/api/walmart/accounts/preview',json={'store_id':sid,'marketplace':'CA',**INPUT})
    assert r.status_code==200,r.text
    assert c.post(f'/api/walmart/accounts/{sid}/bind',json={'verification_id':r.json()['verification_id']}).status_code==200
    b,_=create(c,inputs(c,filters={'source':'GigaB2B_CA'}))
    remote=CanadaRemote()
    app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(remote.handler))
    base=f"/api/prelisting/batches/{b['id']}/walmart"
    assert c.post(base+'/prepare').status_code==200
    return c,app.state.catalog,b,base,remote


def ready_ca(env):
    c,_,_,base,_=env
    r=c.post(base+'/canada/specifications',json=canadian_spec())
    assert r.status_code==200,r.text
    doc=r.json()
    assert doc['canada_specs_ready'] and doc['version']==VERSION
    assert c.post(base+'/taxonomy').json()['items'][0]['name']==PT
    assert c.post(base+'/nodes').json()['items'][0]['id']==DEFAULT_NODE
    for row in doc['rows']:
        row['product_type']=PT;row['visible']['color']=['Brown']
        row['orderable']['ShippingWeight']=10
        assert c.post(base+'/spec',json=row).status_code==200
    r=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
    assert r.status_code==200,r.text
    r=c.post(base+'/validate',json={'revision':r.json()['revision']})
    assert r.status_code==200,r.text
    doc=r.json()
    assert doc['validation']['valid_count']==len(doc['rows']),doc['validation']
    return doc


def test_ca_node_survives_template_reuse_missing_cache_and_legacy_draft(ca_publishing):
    c,catalog,b,base,remote=ca_publishing
    draft=ready_ca(ca_publishing)
    with catalog.connect() as db:
        db.execute("DELETE FROM walmart_listing_metadata WHERE kind='nodes'")
        rows=draft['rows']
        rows[0]['fulfillment_center_id']=''
        rows[1]['fulfillment_center_id']='stale-node'
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?',
                   (json.dumps(rows),b['id']))
    restored=c.post(base+'/prepare').json()
    assert all(r['fulfillment_center_id']==DEFAULT_NODE for r in restored['rows'])
    restored['rows'][0]['fulfillment_center_id']=''
    saved=c.patch(base,json={k:restored[k] for k in ('revision','version','rows')}).json()
    assert saved['rows'][0]['fulfillment_center_id']==DEFAULT_NODE
    checked=c.post(base+'/validate',json={'revision':saved['revision']}).json()
    assert checked['validation']['valid_count']==2,checked['validation']
    ids=[i['listing_id'] for i in b['preview']['items']]
    settings=inputs(c,listing_ids=ids,template_batches={lid:b['id'] for lid in ids})
    del settings['filters']
    cloned,_=create(c,settings)
    clone=c.get(f"/api/prelisting/batches/{cloned['id']}/walmart").json()
    assert len(clone['rows'])==2 and all(r['fulfillment_center_id']==DEFAULT_NODE for r in clone['rows'])
    assert not remote.posts and not remote.stock


def test_ca_generation_repairs_missing_node_before_first_worker(ca_publishing,monkeypatch):
    from test_listing_generation import AI
    from test_images import picture
    c,catalog,b,base,remote=ca_publishing
    assert c.post(base+'/canada/specifications',json=canadian_spec()).status_code==200
    monkeypatch.setattr('catalog.listing_vision.fetch_image',lambda url:picture())
    rows=c.get(base).json()['rows']
    for row in rows:
        row['fulfillment_center_id']=''
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?',
                   (json.dumps(rows),b['id']))
    publisher=c.app.state.walmart_publisher
    ai=AI()
    job=start_job(catalog,publisher,b['id'],ai=ai,schedule=False)
    assert all(row['fulfillment_center_id']==DEFAULT_NODE for row in c.get(base).json()['rows'])
    run_job(catalog,publisher,job['id'],ai)
    assert c.get(base+'/generation').json()['job']['state']=='complete'
    draft=c.get(base).json()
    assert all(row['fulfillment_center_id']==DEFAULT_NODE for row in draft['rows'])
    assert len(draft['validation']['rows'])==len(rows)
    for result in draft['validation']['rows'].values():
        assert not any(error.get('path')=='fulfillment_center_id' for error in result['errors'])
    assert not remote.posts and not remote.stock


def test_ca_legacy_draft_save_preserves_lag_and_validates_range(ca_publishing):
    c,_,_,base,_=ca_publishing
    draft=c.get(base).json()
    payload={k:draft[k] for k in ('revision','version','rows')}
    for value in (-1,100,1.5,True):
        payload['rows'][0]['ca_lag_days']=value
        assert c.patch(base,json=payload).status_code==422
    payload['rows'][0]['ca_lag_days']=0
    saved=c.patch(base,json=payload).json()
    payload['revision']=saved['revision']
    del payload['rows'][0]['ca_lag_days']
    assert c.patch(base,json=payload).json()['rows'][0]['ca_lag_days']==0


@pytest.mark.parametrize('scenario', ['normal','timeout','partial','blank','historical','superseded','wrong_sku','denied'])
def test_ca_lag_feed_and_readback(ca_publishing,scenario):
    from catalog.listing_result_worker import tick
    c,catalog,_,base,remote=ca_publishing
    doc=ready_ca(ca_publishing)
    assert [row['ca_lag_days'] for row in doc['rows']]==[1,1]
    for i,row in enumerate(doc['rows']):
        row['ca_lag_days']=None if i and scenario=='blank' else i*2
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    doc=c.post(base+'/validate',json={'revision':saved['revision']}).json()
    assert [row['ca_lag_days'] for row in doc['rows']]==[0,None if scenario=='blank' else 2]
    a=c.post(base+'/submit',json=submission(doc)).json()
    aid=a['id'];first,second=a['skus']
    assert all('fulfillmentLagTime' not in i['Orderable'] for i in remote.feeds[a['feed_id']]['MPItem'])
    if scenario=='partial':remote.item_status[second]='DATA_ERROR'
    if scenario=='historical':
        with catalog.connect() as db:
            rows=json.loads(db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?',(aid,)).fetchone()[0])
            for row in rows:del row['ca_lag_days']
            db.execute('UPDATE walmart_listing_attempts SET rows_json=? WHERE id=?',(json.dumps(rows),aid))
    if scenario=='superseded':
        with catalog.connect() as db:
            db.execute('DELETE FROM walmart_listing_claims WHERE attempt_id=? AND platform_sku=?',(aid,second))
    def handler(request):
        if scenario=='denied' and request.url.params.get('feedType')=='lagtime':
            return httpx.Response(403)
        if scenario=='wrong_sku' and request.url.path=='/v3/lagtime':
            return httpx.Response(200,json={'sku':'another','fulfillmentLagTime':0})
        response=remote.handler(request)
        if scenario=='timeout' and request.url.params.get('feedType')=='lagtime':
            raise httpx.ReadTimeout('timeout',request=request)
        return response
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(handler))
    url=f'/api/walmart-review/attempts/{aid}/refresh'
    assert c.post(url).status_code==200 and not remote.lag_posts
    for _ in range(2):
        with catalog.connect() as db:
            db.execute('UPDATE listing_result_tasks SET next_at=0 WHERE attempt_id=?',(aid,))
        tick(c.app)
    if scenario=='historical':
        assert not remote.lag_posts
        return
    if scenario=='denied':
        row=c.post(url).json()['results'][first]
        assert row['status']=='published' and row['lag_time']['state']=='failed'
        assert 'lagtime' in row['lag_time']['message']
        return
    expected=[{'sku':first,'fulfillmentLagTime':0}]
    if scenario not in ('partial','blank','superseded'):expected.append({'sku':second,'fulfillmentLagTime':2})
    assert remote.lag_posts==[expected]
    result=c.get('/api/walmart-review',params={'q':first}).json()['items'][0]
    assert result['lag_time']['state']==('pending' if scenario=='wrong_sku' else 'verified')
    assert c.post(url).status_code==200 and len(remote.lag_posts)==1


def test_ca_system_problem_is_unpublished_and_keeps_quality_reason(ca_publishing):
    from test_walmart_publication import REASON
    c,_,_,base,remote=ca_publishing
    doc=ready_ca(ca_publishing)
    response=c.post(base+'/submit',json=submission(doc))
    assert response.status_code==200,response.text
    a=response.json()
    target=doc['rows'][0]['platform_sku']
    original=remote.handler
    def handler(request):
        if request.url.path=='/v3/items/'+target:
            return httpx.Response(200,json={'ItemResponse':[{'sku':target,
                'publishedStatus':'SYSTEM_PROBLEM',
                'unpublishedReasons':{'reason':{'code':'CONTENT_QUALITY','description':REASON}}}]})
        return original(request)
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(handler))
    result=c.post(f"/api/walmart-review/attempts/{a['id']}/refresh")
    assert result.status_code==200,result.text
    row=result.json()['results'][target]
    assert row['status']=='unpublished' and row['published_status']=='SYSTEM_PROBLEM'
    assert row['errors'][0]['original']==REASON
    assert row['errors'][0]['code']=='CONTENT_QUALITY'
    saved = c.get('/api/walmart-review', params={'q': target}).json()['items'][0]
    assert saved['publication_checks'][0]['reasons']['reason']['description'] == REASON
    assert saved['errors'][0]['original'] == REASON
    assert len(remote.posts)==1 and not any(r.method=='PUT' for r in remote.calls)
    assert c.get('/api/prelisting/batches?status=review_failed').json()['total']==1
    # A temporary read error must not turn a known rejection back into waiting.
    def unavailable(request):
        if request.url.path=='/v3/items/'+target:
            return httpx.Response(503)
        return original(request)
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(unavailable))
    result=c.post(f"/api/walmart-review/attempts/{a['id']}/refresh")
    assert result.status_code==200,result.text
    assert result.json()['results'][target]['status']=='unpublished'
    assert result.json()['results'][target]['errors']==row['errors']


def test_ca_prelisting_cad_validation_submit_review_and_retry(ca_publishing):
    c,catalog,b,base,remote=ca_publishing
    assert b['preview']['store']['marketplace']=='CA' and b['preview']['store']['currency']=='CAD'
    before=catalog.export()
    doc=ready_ca(ca_publishing)
    assert doc['marketplace']=='CA' and doc['currency']=='CAD'
    assert not any(r.url.path=='/v3/settings/partnerprofile' for r in remote.calls)
    request=submission(doc)
    r=c.post(base+'/submit',json=request);assert r.status_code==200,r.text
    attempt=r.json()
    payload=remote.feeds[attempt['feed_id']]
    assert payload['MPItemFeedHeader']['mart']=='WALMART_CA'
    assert payload['MPItemFeedHeader']['subCategory']=='furniture'
    assert payload['MPItem'][0]['Orderable']['productName']['en'].startswith('NewBrand')
    assert payload['MPItem'][0]['Visible'][PT]['color']==[{'en':'Brown'}]
    assert payload['MPItem'][0]['Orderable']['price']==float(b['preview']['items'][0]['variants'][0]['price'])
    assert c.post(base+'/submit',json=request).status_code==200
    assert len(remote.posts)==1
    failed=doc['rows'][0]['platform_sku'];remote.item_status[failed]='DATA_ERROR'
    r=c.post(base+f"/attempts/{attempt['id']}/refresh");assert r.status_code==200,r.text
    results=r.json()['results']
    assert results[failed]['status']=='failed' and results[failed]['errors'][0]['original']=='Missing required color'
    good=doc['rows'][1]['platform_sku']
    assert results[good]['status']=='published' and results[good]['stock_verified']
    doc=c.get(base).json();doc['rows'][0]['visible']['color']=['White']
    r=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')});assert r.status_code==200,r.text
    doc=c.post(base+'/validate',json={'revision':r.json()['revision']}).json()
    r=c.post(base+'/submit',json=submission(doc,skus=[failed]));assert r.status_code==200,r.text
    assert len(remote.posts)==2
    assert len(remote.feeds[r.json()['feed_id']]['MPItem'])==1
    assert catalog.export()==before


def test_ca_requires_real_spec_and_checks_canonical_localized_fields(ca_publishing):
    c,_,b,base,remote=ca_publishing
    taxonomy=c.post(base+'/taxonomy')
    assert taxonomy.status_code==200 and len(taxonomy.json()['items'])==80
    doc=c.get(base).json();assert doc['canada_specs_ready'] and doc['version']=='3.16'
    assert doc['canada_specification']['source']['kind']=='bundled_official'
    for raw in ({'MPItem':[]},spec()):
        assert c.post(base+'/canada/specifications',json=raw).status_code==422
    doc=ready_ca(ca_publishing)
    # Field-level validation must retain the Canadian nested language/enum rules.
    doc['rows'][0]['visible']['color']=['Invalid color']
    r=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')});assert r.status_code==200
    report=c.post(base+'/validate',json={'revision':r.json()['revision']}).json()['validation']
    assert not report['rows'][doc['rows'][0]['platform_sku']]['valid']
    assert not remote.posts
    sync_page(c.app.state.catalog,GigaSettings(),1,client=FakeClient())
    # Bound Canadian stores cannot accept US-priced sources, even with matching SKU.
    assert c.post('/api/prelisting/preview',json=inputs(c,filters={'source':'GigaB2B'})).status_code==409


def test_ca_spec_import_rejects_external_refs_and_wrong_protocol():
    shape=canadian_spec();shape['properties']['MPItem']['items']['$ref']='https://untrusted.test/schema'
    with pytest.raises(WalmartError,match='外部'):import_specs(shape)
    shape=canadian_spec();shape['properties']['MPItemFeedHeader']['properties']['feedType']={'enum':['MP_ITEM']}
    with pytest.raises(WalmartError,match='MP_ITEM_INTL'):import_specs(shape)


def test_ca_identity_guard_scope_headers_and_unknown_submit():
    remote=CanadaRemote();client=WalmartPublishingClient(httpx.MockTransport(remote.handler))
    identity='oauth:'+hashlib.sha256(CLIENT.encode()).hexdigest()
    with pytest.raises(WalmartError,match='身份'):
        with client.session(INPUT,'oauth:wrong',marketplace='CA'):pass
    assert remote.calls==[]
    with client.session(INPUT,identity,marketplace='CA',writing=True) as session:
        remote.fail='timeout'
        with pytest.raises(SubmissionUnknown):session.submit({'MPItem':[]},'test')
    assert len(remote.posts)==1


def test_ca_feed_details_pagination_above_fifty():
    calls=[]
    class Pages:
        feed_page_size=50
        def feed(self,fid,offset):
            calls.append(offset)
            return {'feedId':fid,'itemsReceived':121,'itemDetails':{'itemIngestionStatus':[
                {'sku':str(i),'ingestionStatus':'SUCCESS'} for i in range(offset,min(offset+50,121))]}}
    summary,details=read_feed(Pages(),'ca-feed')
    assert calls==[0,50,100] and len(details)==121


@pytest.mark.parametrize('failure', ['queue', 'timeout'])
def test_generation_preserves_seven_selected_images_on_transient_failure(ca_publishing, monkeypatch, failure):
    from catalog.concurrency import WorkQueueFull
    from catalog.listing_content import image_urls
    from test_listing_generation import AI
    c,catalog,batch,base,_=ca_publishing
    shape=canadian_spec()
    orderable=shape['properties']['MPItem']['items']['properties']['Orderable']
    orderable['properties']['productSecondaryImageURL']={'type':'array','items':{'type':'string','format':'uri'}}
    assert c.post(base+'/canada/specifications',json=shape).status_code==200
    doc=c.get(base).json()
    urls=[f'https://m.media-amazon.com/images/I/{i}.jpg' for i in (5,3,1,4,6,7,2)]
    first=doc['rows'][0]
    first['visible'].update(mainImageUrl=urls[0],productSecondaryImageURL=urls[1:])
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
    assert saved.status_code==200,saved.text
    def fail(*args):
        if failure=='queue':
            raise WorkQueueFull()
        raise httpx.ReadTimeout('image read')
    monkeypatch.setattr('catalog.source_images.IMAGE_POOL.submit' if failure=='queue'
                        else 'catalog.listing_vision.fetch_image',fail)
    ai=AI()
    publisher=c.app.state.walmart_publisher
    job=start_job(catalog,publisher,batch['id'],ai=ai,schedule=False)
    run_job(catalog,publisher,job['id'],ai)
    status=c.get(base+'/generation').json()['job']
    assert status['state']=='complete'
    entry=status['report']['rows'][first['platform_sku']]
    assert entry['vision']['state']=='failed'
    assert '保留 7 张' in entry['image_collection']['message']
    assert image_urls(c.get(base).json()['rows'][0]['visible'])==urls


def test_ca_generation_uses_shared_engine_and_persists_isolated_cad_data(ca_publishing,monkeypatch):
    from test_listing_generation import AI
    from test_images import picture
    c,catalog,b,base,remote=ca_publishing
    assert c.post(base+'/canada/specifications',json=canadian_spec()).status_code==200
    monkeypatch.setenv('CATALOG_PUBLIC_ORIGIN','https://catalog.example.test')
    monkeypatch.setattr('catalog.listing_vision.fetch_image',lambda url:picture())
    class CanadaAI(AI):
        def query(self,purpose,payload):
            result=super().query(purpose,payload)
            if purpose=='required_attributes' and 'visible.color' in payload['fields']:
                result['actions'].append(dict(field='visible.color',value=['Brown'],kind='estimate',
                    confidence=.7,refs=['content.copy'],reason='根据同 SKU 商品资料选择颜色'))
            return result
    before=c.get(base).json();ai=CanadaAI();publisher=c.app.state.walmart_publisher
    job=start_job(catalog,publisher,b['id'],ai=ai,schedule=False)
    run_job(catalog,publisher,job['id'],ai)
    status=c.get(base+'/generation').json()['job'];after=c.get(base).json()
    assert status['state']=='complete',status
    for old,new in zip(before['rows'],after['rows']):
        assert new['product_type']==PT and new['visible']['color']==['Brown']
        assert new['fulfillment_center_id']==DEFAULT_NODE
        assert new['identification']==old['identification']
        assert new['orderable']['price']==old['orderable']['price']
        assert new['orderable']['msrp']==old['orderable']['msrp']
    assert after['validation']['valid_count']==2,after['validation']
    assert not remote.posts and not remote.stock


def test_ca_pending_draft_edit_keeps_other_sku_ready(ca_publishing):
    c, _, _, base, remote = ca_publishing
    doc = ready_ca(ca_publishing)
    first, other = [row['platform_sku'] for row in doc['rows']]
    sent = c.post(base+'/submit', json=submission(doc, skus=[first])).json()
    doc['rows'][0]['visible']['color'] = ['White']
    response = c.patch(base, json={k: doc[k] for k in ('revision', 'version', 'rows')})
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved['validation']['current'] and saved['validation']['rows'][other]['valid']
    assert not saved['validation']['rows'][first]['valid']
    assert saved['rows'][0]['visible']['color'] == ['White']
    assert remote.feeds[sent['feed_id']]['MPItem'][0]['Visible'][PT]['color'] == [{'en':'Brown'}]
    checked = c.post(base+'/validate', json={'revision': saved['revision'], 'skus': [first, other]}).json()
    assert checked['validation']['valid_count'] == 2
    assert c.post(base+'/submit', json=submission(checked, skus=[first])).status_code == 409
    assert c.post(base+'/submit', json=submission(checked, skus=[other])).status_code == 200


def test_ca_unknown_submit_blocks_repost_and_recovers_original_feed(ca_publishing):
    c,_,_,base,remote=ca_publishing
    doc=ready_ca(ca_publishing);remote.fail='timeout'
    r=c.post(base+'/submit',json=submission(doc));assert r.status_code==200,r.text
    attempt=r.json();assert attempt['state']=='unknown'
    assert c.post(base+'/submit',json=submission(c.get(base).json())).status_code==409
    assert len(remote.posts)==1
    remote.fail=''
    r=c.post(base+f"/attempts/{attempt['id']}/reconcile",json={'feed_id':'feed-1'})
    assert r.status_code==200,r.text
    assert all(v['status']=='published' for v in r.json()['results'].values())
    assert len(remote.posts)==1


def test_ca_import_is_persistent_and_invalidates_validation(ca_publishing):
    from catalog.walmart_publishing import binding,cache_value
    c,catalog,b,base,_=ca_publishing
    doc=ready_ca(ca_publishing)
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_metadata SET fetched_at=0')
        _,bound=binding(db,b['preview']['store']['id'])
        assert cache_value(db,bound,'ca_bundle')
        assert cache_value(db,bound,'spec',VERSION,PT)
    assert c.get(base).json()['canada_specs_ready']
    shape=canadian_spec()
    shape['properties']['MPItem']['items']['properties']['Visible']['properties'][PT]['properties']['color']['minItems']=2
    r=c.post(base+'/canada/specifications',json=shape);assert r.status_code==200,r.text
    assert not r.json()['validation']['current']
    assert c.post(base+'/submit',json=submission(doc)).status_code==409


def test_official_canadian_snapshot_and_source_mapping():
    import copy
    import gzip
    from importlib.resources import files
    from catalog.walmart_canada import official_bundle
    from catalog.walmart_listing_schema import feed_item, schema_errors, sections
    from catalog.listing_generation import fill_row, mapped_value
    from test_listing_generation import AI, listing
    bundle=official_bundle()
    assert bundle['version']=='3.16' and len(bundle['specs'])==80
    root=files('catalog').joinpath('specifications')
    manifest=json.loads(root.joinpath('walmart-ca-mp-item-intl.json').read_text())
    raw=gzip.decompress(root.joinpath(manifest['file']).read_bytes())
    assert hashlib.sha256(raw).hexdigest()==manifest['sha256']
    schema=bundle['specs']['Furniture'];before=copy.deepcopy(schema)
    shapes=sections(schema,'Furniture')
    assert 'productTaxCode' in shapes['orderable']['required']
    assert 'subCategory' not in schema['_ca']['header']  # Optional; no guessed mapping.
    weight_shape=shapes['orderable']['properties']['ShippingWeight']
    value,refs=mapped_value('ShippingWeight',weight_shape,{'content.attributes':{'Item Weight':'10 kg'}})
    assert value=={'measure':22.05,'unit':'lb'} and refs
    row=listing();row['product_type']='Furniture';row['fulfillment_center_id']=DEFAULT_NODE
    row['orderable']['ShippingWeight']=10
    row['orderable']['productTaxCode']=2038710  # Explicit test fixture, never an application default.
    ai=AI();audit={}
    filled,issues=fill_row(row,schema,{'content.attributes':{'Item Weight':'10 lb'},'content.copy':{'title':'Wood chair','description':'Wood chair'}},ai,audit)
    assert filled['orderable']['ShippingWeight']=={'measure':10,'unit':'lb'}
    assert filled['orderable']['countryOfOriginAssembly']==['CN - China']
    entry,canonical=feed_item(filled,schema,'3.16','https://catalog.example.test',stock=10)
    assert entry['Orderable']['productName']=={'en':filled['visible']['productName']}
    assert schema_errors(canonical,entry,'3.16')==[]
    entry['Orderable']['ShippingWeight']['measure']=10.0001
    assert any('ShippingWeight.measure' in i['path'] for i in schema_errors(canonical,entry,'3.16'))
    entry['Orderable']['productName']={'en':''}
    assert any(i['path']=='MPItem.0.Visible.Furniture.productName' for i in schema_errors(canonical,entry,'3.16'))
    assert schema==before  # Shared cached schema must remain immutable.
    row['orderable'].pop('productTaxCode')
    from test_canada_tax_codes import TaxAI
    filled,issues=fill_row(row,schema,{'content.copy':{'title':'Wood chair','description':'Wood chair'}},TaxAI(),{})
    assert filled['orderable']['productTaxCode'] == 2040175
    assert not any(i['path']=='orderable.productTaxCode' for i in issues)


def test_builtin_canadian_schema_end_to_end_submission(ca_publishing):
    from catalog.listing_generation import fill_row
    from catalog.walmart_canada import official_bundle
    from test_canada_tax_codes import TaxAI
    c,_,_,base,remote=ca_publishing
    doc=c.get(base).json()
    assert doc['version']=='3.16'
    c.post(base+'/nodes')
    for i,row in enumerate(doc['rows']):
        row['product_type']='Furniture'
        row['visible']['color']=['Brown' if i==0 else 'White']
        schema=official_bundle()['specs']['Furniture']
        filled,_=fill_row(row,schema,{'content.copy':{'title':'Wood chair','description':'Wood chair'}},TaxAI(),{})
        filled['orderable']['ShippingWeight']={'measure':12.345,'unit':'lb'}  # manual edit after generation
        doc['rows'][i]=filled
        assert c.post(base+'/spec',json=filled).status_code==200
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
    assert saved.status_code==200,saved.text
    checked=c.post(base+'/validate',json={'revision':saved.json()['revision']})
    assert checked.status_code==200,checked.text
    doc=checked.json();assert doc['validation']['valid_count']==2,doc['validation']
    result=c.post(base+'/submit',json=submission(doc))
    assert result.status_code==200,result.text
    attempt=result.json();payload=remote.feeds[attempt['feed_id']]
    assert payload['MPItemFeedHeader']['version']=='3.16'
    assert payload['MPItemFeedHeader']['mart']=='WALMART_CA'
    assert payload['MPItem'][0]['Orderable']['ShippingWeight']=={'measure':12.35,'unit':'lb'}
    assert payload['MPItem'][0]['Orderable']['productTaxCode'] == 2040175
    assert 'en' in payload['MPItem'][0]['Orderable']['productName']
    refreshed=c.post(base+f"/attempts/{attempt['id']}/refresh")
    assert refreshed.status_code==200,refreshed.text
    assert all(r['status']=='published' for r in refreshed.json()['results'].values())


def test_canadian_builtin_integrity_failure_is_closed(monkeypatch):
    from catalog import walmart_canada
    from pathlib import Path
    walmart_canada.official_bundle.cache_clear()
    class Package:
        def joinpath(self,name):
            if name=='specifications':return self
            if name.endswith('.json'):return self
            return Path(__file__).parent.parent/'catalog/specifications'/name
        def read_text(self):
            manifest=json.loads((Path(__file__).parent.parent/'catalog/specifications/walmart-ca-mp-item-intl.json').read_text())
            manifest['sha256']='0'*64
            return json.dumps(manifest)
    with monkeypatch.context() as patch:
        patch.setattr(walmart_canada,'files',lambda name:Package())
        with pytest.raises(WalmartError,match='完整性'):walmart_canada.official_bundle()
    walmart_canada.official_bundle.cache_clear()
    assert walmart_canada.official_bundle()['version']=='3.16'


def test_annotation_cleanup_preserves_properties_and_literals():
    from catalog.walmart_canada import clean_annotations
    schema={'type':'object','examples':'bad annotation','properties':{
        'examples':{'type':'string','enum':['a'],'examples':'bad field annotation'}},
        'enum':[{'examples':'a'}]}
    cleaned=clean_annotations(schema)
    assert 'examples' not in cleaned
    assert cleaned['properties']['examples']=={'type':'string','enum':['a']}
    assert cleaned['enum']==[{'examples':'a'}]


def test_amazon_canada_import_prelisting_uses_cad_and_canadian_schema(ca_publishing):
    from test_amazon_import import import_market, A
    c,catalog,_,_,_=ca_publishing
    lid=import_market(c,'CA','57.99')
    settings=inputs(c,filters={'source':'Amazon_CA'})
    preview=c.post('/api/prelisting/preview',json=settings)
    assert preview.status_code==200,preview.text
    plan=preview.json()
    assert plan['store']['marketplace']=='CA' and plan['store']['currency']=='CAD'
    assert len(plan['items'])==1 and plan['items'][0]['listing_id']==lid
    assert plan['items'][0]['variants'][0]['price']=='100.99'  # captured CAD 83.99 reference x 1.2, .99 ending
    batch,_=create(c,settings)
    base=f'/api/prelisting/batches/{batch["id"]}/walmart'
    result=c.post(base+'/prepare')
    assert result.status_code==200,result.text
    doc=result.json()
    assert doc['marketplace']=='CA' and doc['currency']=='CAD'
    assert doc['basis']['items'][0]['source']=='Amazon_CA'
    assert doc['rows'][0]['source_sku']==A
    assert c.post(base+'/taxonomy').status_code==200


def test_reopen_corrects_old_canadian_unit_price_once_and_invalidates_validation(ca_publishing):
    from test_amazon_import import import_market
    from catalog.prelisting import encoded
    c, catalog, *_ = ca_publishing
    import_market(c, 'CA', '29.99')
    batch, _ = create(c, inputs(c, filters={'source': 'Amazon_CA'}, multiplier='1'))
    bid = batch['id']
    path = f'/api/prelisting/batches/{bid}/walmart/prepare'
    draft = c.post(path).json()
    with catalog.connect() as db:
        row = db.execute('SELECT * FROM walmart_listing_documents WHERE batch_id=?', (bid,)).fetchone()
        basis, rows = json.loads(row['basis_json']), json.loads(row['rows_json'])
        variant = basis['items'][0]['variants'][0]
        variant.update(original='5.00', base='5.00', price='5.99', source_price='29.99', shipping_fee=None, landed=None)
        rows[0]['orderable'].update(price=5.99, msrp=11.99)
        db.execute('UPDATE walmart_listing_documents SET basis_json=?,rows_json=?,validation_json=? WHERE batch_id=?',
                   (encoded(basis), encoded(rows), '{"id":"stale"}', bid))
    fixed = c.post(path).json()
    assert fixed['revision'] == draft['revision'] + 1
    assert not fixed['validation'].get('id')
    assert fixed['rows'][0]['orderable']['price'] == 29.99
    assert fixed['rows'][0]['orderable']['msrp'] == 59.99
    assert fixed['basis']['items'][0]['variants'][0]['original'] is None
    assert c.post(path).json()['revision'] == fixed['revision']
    with catalog.connect() as db:
        events = db.execute("SELECT details_json FROM walmart_listing_events WHERE batch_id=? AND action='amazon_reference_correction'", (bid,)).fetchall()
        assert len(events) == 1 and json.loads(events[0][0])['changes'][0]['before'] == 5.99


def test_legacy_queued_unit_price_is_not_sent_and_lookup_distinguishes_unpublished(ca_publishing):
    from test_amazon_import import import_market
    from catalog.listing_submit_queue import tick
    from catalog.prelisting import encoded
    c, catalog, _, _, remote = ca_publishing
    import_market(c, 'CA', '28.99')
    batch, _ = create(c, inputs(c, filters={'source': 'Amazon_CA'}, multiplier='1'))
    bid = batch['id']
    doc = c.post(f'/api/prelisting/batches/{bid}/walmart/prepare').json()
    sid = doc['store']['id']
    row = doc['rows'][0]
    sku = row['platform_sku']
    row['orderable']['price'] = 4.99
    payload = {'MPItem': [{'Orderable': {'sku': sku, 'price': 4.99}}]}
    with catalog.connect() as db:
        basis = doc['basis']
        basis['items'][0]['variants'][0].update(original='4.83', price='4.99', source_price='28.99')
        db.execute('UPDATE walmart_listing_documents SET basis_json=? WHERE batch_id=?', (encoded(basis), bid))
        account = db.execute('SELECT * FROM walmart_accounts WHERE store_id=?', (sid,)).fetchone()
        db.execute('INSERT INTO walmart_listing_attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('legacy', bid, sid, account['partner_id'], account['revision'], doc['revision'], 'req', 'hash',
                    'queued', '', encoded(payload), encoded([row]), encoded({sku: {'status': 'queued'}}), '', '1', '1'))
        db.execute("INSERT INTO walmart_submit_queue(attempt_id,position,actor_id,blocked_until) VALUES('legacy',1,NULL,0)")
        db.execute("INSERT INTO walmart_listing_claims VALUES(?,?,?,'legacy')", (sid, sku, bid))
    tick(c.app)
    with catalog.connect() as db:
        attempt = db.execute("SELECT * FROM walmart_listing_attempts WHERE id='legacy'").fetchone()
        assert attempt['state'] == 'rejected' and '划线价' in attempt['message'] and not remote.posts
        db.execute("UPDATE walmart_listing_attempts SET state='complete',results_json=? WHERE id='legacy'",
                   (encoded({sku: {'status': 'unpublished'}}),))
    def handler(request):
        if request.url.path.startswith('/v3/items'):
            return httpx.Response(404)
        return remote.handler(request)
    c.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
    result = c.get(f'/api/store-items/{sid}', params={'sku': sku}).json()
    assert not result['items'] and '最近一次提交记录为「未发布」' in result['lookup_message']


def test_ca_store_preparation_brand_inventory_and_scope(ca_publishing):
    c,catalog,b,base,remote=ca_publishing
    sid=b['preview']['store']['id']
    path=f'/api/walmart/accounts/{sid}/preparation'
    initial=c.get(path).json()
    assert initial['default_brand']==''
    options=c.post(path+'/options')
    assert options.status_code==200,options.text
    assert [n['id'] for n in options.json()['nodes']]==[DEFAULT_NODE]
    assert options.json()['types']
    settings=dict(revision=initial['revision'],default_brand='Myxchome',fulfillment_center_id=DEFAULT_NODE,exemptions=[])
    saved=c.put(path,json=settings)
    assert saved.status_code==200,saved.text
    assert c.get(path).json()==saved.json()
    cards=c.get('/api/walmart/accounts').json()['stores']
    assert next(s for s in cards if s['store_id']==sid)['default_brand']=='Myxchome'
    assert all(s.get('default_brand','')=='' for s in cards if s['store_id']!=sid)
    assert c.get(base).json()['basis']['brand']=='NewBrand'  # Existing draft stays frozen.
    assert c.put(path,json=settings).status_code==409
    settings=saved.json()
    assert c.put(path,json=settings|{'fulfillment_center_id':'US-WAREHOUSE'}).status_code==422
    exemption=dict(brand='Myxchome',product_type=PT,category='furniture',submission_id='approved')
    invalid=c.put(path,json=settings|{'exemptions':[exemption]})
    assert invalid.status_code==422 and '加拿大' in invalid.text
    assert c.get(path).json()==settings
    assert not any(r.url.path in ('/v3/items/taxonomy','/v3/settings/shipping/shipnodes',
        '/v3/items/gtin-exemption/status','/v3/settings/partnerprofile') for r in remote.calls)
    assert not remote.posts


@pytest.mark.parametrize('with_reason', [False, True])
def test_ca_unpublished_image_recovery_with_changed_gallery_can_resubmit(ca_publishing, monkeypatch, with_reason):
    c, catalog, _, base, remote = ca_publishing
    doc = ready_ca(ca_publishing)
    first = c.post(base + '/submit', json=submission(doc)).json()
    sku = doc['rows'][0]['platform_sku']
    from catalog.walmart_listing_schema import upstream_reason
    reasons = upstream_reason([{'description': "This item is missing a primary image. Add a 'Main Image URL' and resubmit the item."}]) if with_reason else []
    with catalog.connect() as db:
        results = json.loads(db.execute('SELECT results_json FROM walmart_listing_attempts WHERE id=?', (first['id'],)).fetchone()[0])
        results[sku] = dict(status='unpublished', published_status='UNPUBLISHED', errors=reasons, stock_verified=True)
        old = json.loads(db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?', (first['id'],)).fetchone()[0])
        old[0]['visible']['swatchImages'] = [{'swatchImageUrl': old[0]['visible']['mainImageUrl']}]
        db.execute('UPDATE walmart_listing_attempts SET results_json=?,rows_json=? WHERE id=?', (json.dumps(results), json.dumps(old), first['id']))
    calls = []
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe', lambda url: calls.append(url) or dict(url=url, ok=True, message='passed'))
    doc = c.post(base + '/validate', json={'revision': doc['revision'], 'skus': [sku]}).json()
    assert doc['validation']['rows'][sku]['valid'], doc['validation']
    assert doc['results'][sku]['status'] == 'unpublished'
    assert bool(calls) == with_reason  # Do not invent an image error absent from the API.
    retry = c.post(base + '/submit', json=submission(doc, skus=[sku]))
    assert retry.status_code == 200, retry.text
    assert retry.json()['id'] != first['id'] and len(remote.posts) == 2


@pytest.mark.parametrize('detail_status,listed,expected', [
    (404, True, 'unpublished'), (200, True, 'unpublished'), (404, False, 'unknown')
])
def test_ca_review_queries_exact_list_sku_for_missing_detail_or_reason(ca_publishing, detail_status, listed, expected):
    c, _, _, base, remote = ca_publishing
    doc = ready_ca(ca_publishing)
    sku = doc['rows'][0]['platform_sku']
    attempt = c.post(base+'/submit', json=submission(doc, skus=[sku])).json()
    reason = "This item is missing a primary image. Add a 'Main Image URL' and resubmit the item."
    original = remote.handler
    lookups = []
    def handler(request):
        if request.url.path == '/v3/items/'+sku:
            if detail_status == 404:
                return httpx.Response(404, json={'code':'CONTENT_NOT_FOUND.GMP_ITEM_QUERY_API'})
            return httpx.Response(200, json={'ItemResponse':[{'sku':sku,'publishedStatus':'UNPUBLISHED'}]})
        if request.url.path == '/v3/items':
            lookups.append(request.url.params['sku'])
            assert request.headers['WM_MARKET'] == 'ca'
            rows = [{'sku':'other', 'publishedStatus':'PUBLISHED'}]
            if listed:
                rows.append({'sku':sku,'publishedStatus':'UNPUBLISHED','unpublishedReasons':{'reason':[reason]}})
            return httpx.Response(200, json={'ItemResponse':rows})
        return original(request)
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(handler))
    response = c.post(f"/api/walmart-review/attempts/{attempt['id']}/refresh")
    assert response.status_code == 200, response.text
    row = response.json()['results'][sku]
    assert lookups == [sku] and row['status'] == expected
    if listed:
        assert row['errors'][0]['original'] == reason and '主图' in row['errors'][0]['message']
        assert '未提供具体原因' not in row['message']
    else:
        assert 'HTTP 404' in row['message'] and 'CONTENT_NOT_FOUND.GMP_ITEM_QUERY_API' in row['message']
        assert not row['errors']
    assert len(remote.posts)==1 and not any(r.method=='PUT' for r in remote.calls)


# 线上加拿大回执的错误码尾随制表符。重试时必须兼容旧库中的原值，且只发送所选 SKU。
def test_ca_retry_saved_system_error_with_trailing_tab(ca_publishing):
    from catalog.walmart_publication import publication_errors
    c, catalog, _, base, remote = ca_publishing
    draft = ready_ca(ca_publishing)
    original = c.post(base + '/submit', json=submission(draft)).json()
    sku = original['skus'][0]
    code = 'EXT_SYSTEM_ERROR_67495100555860'
    description = ('There was an unexpected error that occurred while setting up this product. '
                   'Please try to resubmit this item again.')
    saved_error = dict(code=code + '\t', message='沃尔玛系统处理异常，确认失败后可重试', original=description)
    results = original['results']
    results[sku] = dict(status='failed', ingestion_status='DATA_ERROR', errors=[saved_error])
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_attempts SET results_json=? WHERE id=?',
                   (json.dumps(results), original['id']))
    response = c.post(base + '/validate', json={'revision': draft['revision'], 'skus': [sku]})
    assert response.status_code == 200, response.text
    checked = response.json()
    assert checked['validation']['rows'][sku]['valid'], checked['validation']['rows'][sku]['errors']
    assert len(remote.posts) == 1
    retry = c.post(base + '/submit', json=submission(checked, skus=[sku], retry_attempt_id=original['id']))
    assert retry.status_code == 200, retry.text
    assert retry.json()['id'] != original['id'] and retry.json()['skus'] == [sku]
    assert len(remote.posts) == 2
    # 新收到的同类回执在解析时清理边缘空白，保留沃尔玛原始说明。
    assert publication_errors({'code': code + '\t', 'description': description}) == [saved_error | {'code': code}]


@pytest.mark.parametrize('scenario', ['published', 'temporary_404', 'put_rate_limited', 'lost_put_response', 'historical'])
def test_ca_first_inventory_after_feed_without_quantity(ca_publishing, monkeypatch, scenario):
    """复现已发布仍为零、库存暂不可查和写入回执丢失，验证售出后不自动补货。"""
    from catalog.listing_result_worker import tick
    c, catalog, _, base, remote = ca_publishing
    original_spec = canadian_spec

    def spec_without_inventory():
        schema = original_spec()
        del schema['properties']['MPItem']['items']['properties']['Orderable']['properties']['inventory']
        return schema

    monkeypatch.setitem(globals(), 'canadian_spec', spec_without_inventory)
    doc = ready_ca(ca_publishing)
    for row in doc['rows']:
        row['target_stock'] = 10
    saved = c.patch(base, json={k: doc[k] for k in ('rows', 'revision', 'version')})
    doc = c.post(base + '/validate', json={'revision': saved.json()['revision']}).json()
    attempt = c.post(base + '/submit', json=submission(doc)).json()
    aid = attempt['id']
    first, second = attempt['skus']
    assert all('inventory' not in i['Orderable'] for i in remote.feeds[attempt['feed_id']]['MPItem'])

    if scenario == 'historical':
        with catalog.connect() as db:
            rows = json.loads(db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?', (aid,)).fetchone()[0])
            for row in rows:
                del row['initialize_inventory']
            db.execute('UPDATE walmart_listing_attempts SET rows_json=? WHERE id=?', (json.dumps(rows), aid))

    def poll():
        with catalog.connect() as db:
            db.execute('UPDATE listing_result_tasks SET next_at=0 WHERE attempt_id=?', (aid,))
        assert tick(c.app)
        with catalog.connect() as db:
            return json.loads(db.execute('SELECT results_json FROM walmart_listing_attempts WHERE id=?', (aid,)).fetchone()[0])

    review_url = f'/api/walmart-review/attempts/{aid}/refresh'
    results = c.post(review_url).json()['results']
    assert results[first]['status'] == 'published' and not results[first]['stock_verified']
    assert not any(r.method == 'PUT' for r in remote.calls)

    faults = []
    def handler(request):
        """模拟一个 SKU 的短暂读取错误，或平台收货后丢失 PUT 回执。"""
        if request.url.path == '/v3/inventory' and request.url.params['sku'] == first and not faults:
            if scenario == 'temporary_404' and request.method == 'GET':
                faults.append('404')
                return httpx.Response(404)
            if scenario == 'put_rate_limited' and request.method == 'PUT':
                faults.append('429')
                return httpx.Response(429)
            if scenario == 'lost_put_response' and request.method == 'PUT':
                remote.handler(request)
                faults.append('timeout')
                raise httpx.ReadTimeout('timeout')
        return remote.handler(request)

    c.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
    results = poll()
    if scenario == 'historical':
        assert not remote.stock
        return
    assert results[second]['stock_verified'] and remote.stock[second] == 10
    if faults:
        assert results[first]['stock_sync_pending'] and not results[first]['stock_verified']
        if scenario == 'lost_put_response':
            remote.stock[first] = 9
        results = poll()
    if scenario == 'lost_put_response':
        assert not results[first]['stock_verified'] and '待确认' in results[first]['stock_message']
    else:
        assert results[first]['stock_verified'] and remote.stock[first] == 10
    remote.stock[second] = 8
    assert c.post(review_url).status_code == 200
    assert remote.stock[second] == 8
    assert len([r for r in remote.calls if r.method == 'PUT' and r.url.path == '/v3/inventory']) == 2


def test_explicit_batch_stock_uses_live_offers_even_without_feed(ca_publishing):
    """整批人工同步按实时商品精确匹配，覆盖已核验 SKU 及缺少本地回执的 SKU。"""
    from uuid import uuid4
    c, catalog, batch, base, remote = ca_publishing
    doc = ready_ca(ca_publishing)
    first, second = [row['platform_sku'] for row in doc['rows']]
    for row in doc['rows']:
        row['target_stock'] = 10
    saved = c.patch(base, json={k: doc[k] for k in ('rows','revision','version')}).json()
    doc = c.post(base+'/validate', json={'revision': saved['revision']}).json()
    submitted = c.post(base+'/submit', json=submission(doc, skus=[first])).json()
    verified = c.post(base+f"/attempts/{submitted['id']}/refresh").json()
    assert verified['results'][first]['stock_verified']
    remote.stock[first] = 0
    live = {first, second}
    def handler(req):
        if req.url.path == '/v3/items':
            sku = req.url.params['sku']
            rows = [{'sku':'other-store-item'}]
            if sku in live:
                rows.append({'sku':sku, 'lifecycleStatus':'ACTIVE'})
            return httpx.Response(200, json={'ItemResponse':rows})
        return remote.handler(req)
    c.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
    doc = c.get(base).json()
    def sync(sku, **changes):
        return c.post(f"/api/store-items/{doc['store']['id']}/batch-stock/{batch['id']}", json=dict(
            sku=sku, revision=doc['revision'], partner=doc['stock_binding']['partner'],
            binding_revision=doc['stock_binding']['revision'], request_id=str(uuid4())) | changes)
    for sku in (first, second):
        resp = sync(sku)
        assert resp.status_code == 200, resp.text
        assert resp.json()['status'] == 'verified' and remote.stock[sku] == 10
        assert sync(sku).json()['status'] == 'unchanged'
    live.remove(second)
    assert sync(second).json()['status'] == 'skipped'
    assert sync('other-store-item').status_code == 409
    assert sync(first, binding_revision=999).status_code == 409
    assert sync(first, revision=999).status_code == 409


def test_ca_same_sku_new_batch_can_inherit_initial_inventory_without_cross_batch_404(ca_publishing, monkeypatch):
    c, catalog, first_batch, base, remote = ca_publishing
    original_spec = canadian_spec
    def no_inventory():
        schema = original_spec()
        del schema['properties']['MPItem']['items']['properties']['Orderable']['properties']['inventory']
        return schema
    monkeypatch.setitem(globals(), 'canadian_spec', no_inventory)
    first_doc = ready_ca(ca_publishing)
    first = c.post(base+'/submit', json=submission(first_doc))
    assert first.status_code == 200, first.text
    second_batch, _ = create(c, inputs(c, filters={'source':'GigaB2B_CA'}))
    second_base = f"/api/prelisting/batches/{second_batch['id']}/walmart"
    assert c.post(second_base+'/prepare').status_code == 200
    doc = ready_ca((c, catalog, second_batch, second_base, remote))
    second = c.post(second_base+'/submit', json=submission(doc))
    assert second.status_code == 200, second.text
    assert second.json()['skus'] == first.json()['skus']
    with catalog.connect() as db:
        saved = db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?', (second.json()['id'],)).fetchone()
        assert all(row['initialize_inventory'] for row in json.loads(saved[0]))
        claim = db.execute('SELECT batch_id,attempt_id FROM walmart_listing_claims LIMIT 1').fetchone()
        assert claim['batch_id'] == second_batch['id'] and claim['attempt_id'] == second.json()['id']

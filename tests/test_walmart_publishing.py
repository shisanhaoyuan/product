import copy
from datetime import datetime, timezone
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from email.parser import BytesParser
from email.policy import default
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from catalog.app import create_app
from catalog.giga import sync_page
from catalog.prelisting import encoded
from catalog.walmart_listing_schema import DEFAULT_VERSION, LABELS, identifier_errors, normalize_spec, schema_errors, sections
from catalog.walmart_publishing_client import WalmartPublishingClient
from test_giga import settings
from test_giga_prelisting import warehouse, plan
from test_prelisting import create
from test_walmart_accounts import vault, Remote, bind, CLIENT, SECRET, TOKEN
from test_auth import team, login, ORIGIN

PT = 'Chairs'


def spec():
    scalar = lambda **x: dict(type='string', **x)
    dimensions = dict(type='object', properties={'unit': scalar(enum=['in']), 'measure': {'type':'number','minimum':0}},
                      required=['unit','measure'],additionalProperties=False)
    return {'$schema':'http://json-schema.org/draft-07/schema#','type':'object','additionalProperties':False,
        'properties':{
            'MPItemFeedHeader':{'type':'object','properties':{'businessUnit':scalar(enum=['WALMART_US']),
                'locale':scalar(enum=['en']),'version':scalar(enum=[DEFAULT_VERSION])},'required':['businessUnit','locale','version'],'additionalProperties':False},
            'MPItem':{'type':'array','minItems':1,'items':{'type':'object','properties':{
                'Orderable':{'type':'object','properties':{'sku':scalar(minLength=1),
                    'productIdentifiers':{'type':'object','properties':{'productIdType':scalar(enum=['UPC','GTIN','EAN','ISBN']),
                        'productId':scalar()},'required':['productIdType','productId'],'additionalProperties':False},
                    'price':{'type':'number','minimum':0.01,'multipleOf':0.01},'msrp':{'type':'number','multipleOf':0.01},
                    'ShippingWeight':{'type':'number','minimum':0.001},
                    'inventory':{'type':'array','items':{'type':'object','properties':{'quantity':{'type':'integer'},'fulfillmentCenterID':scalar()},'required':['quantity','fulfillmentCenterID']}}},
                    'required':['sku','productIdentifiers','price','ShippingWeight'],'additionalProperties':False},
                'Visible':{'type':'object','properties':{PT:{'type':'object','properties':{
                    'productName':scalar(minLength=1),'brand':scalar(minLength=1),'shortDescription':scalar(minLength=1),
                    'keyFeatures':{'type':'array','items':scalar(minLength=1),'minItems':1},'mainImageUrl':scalar(format='uri'),
                    'assembledProductHeight':dimensions,'isProp65WarningRequired':scalar(enum=['Yes','No']),
                    'prop65WarningText':scalar(minLength=1)},'required':['productName','brand','shortDescription','keyFeatures','mainImageUrl','assembledProductHeight','isProp65WarningRequired'],
                    'allOf':[{'if':{'properties':{'isProp65WarningRequired':{'const':'Yes'}},'required':['isProp65WarningRequired']},'then':{'required':['prop65WarningText']}}],
                    'additionalProperties':False}},'required':[PT],'additionalProperties':False}},
                'required':['Orderable','Visible'],'additionalProperties':False}}},'required':['MPItemFeedHeader','MPItem']}


class PublisherRemote:
    def __init__(self):
        self.partner='100009';self.calls=[];self.feeds={};self.item_status={};self.stock={};self.fail='';self.hook=None
        self.approved=True;self.owner_override='';self.node='node-17';self.schema=spec();self.item_override='';self.missing_sku='';self.filenames={}

    @property
    def posts(self):
        return [r for r in self.calls if r.method=='POST' and r.url.path=='/v3/feeds']

    def handler(self,request):
        self.calls.append(request)
        assert request.url.host=='marketplace.walmartapis.com' and request.url.scheme=='https'
        if request.url.path=='/v3/token':
            return httpx.Response(200,json={'access_token':TOKEN,'expires_in':900})
        assert request.headers['WM_SEC.ACCESS_TOKEN']==TOKEN
        path=request.url.path
        if path=='/v3/settings/partnerprofile':
            return httpx.Response(200,json={'partner':{'partnerId':self.partner}})
        if path=='/v3/token/detail':
            return httpx.Response(200,json={'is_valid':True,'scopes':{'item':'full_access','inventory':'full_access'}})
        if path=='/v3/items/taxonomy':
            return httpx.Response(200,json={'itemTaxonomy':[{'category':'Furniture','productTypeGroup':[
                {'productTypeGroupName':'Seating','productType':[{'productTypeName':PT}]}]}]})
        if path=='/v3/settings/shipping/shipnodes':
            return httpx.Response(200,json=[{'shipNode':self.node,'shipNodeName':'Test US Warehouse','status':'ACTIVE','nodeType':'PHYSICAL'},
                {'shipNode':'disabled','shipNodeName':'Disabled','status':'INACTIVE'}])
        if path=='/v3/items/spec':
            assert json.loads(request.content)=={'feedType':'MP_ITEM','version':DEFAULT_VERSION,'productTypes':[PT]}
            return httpx.Response(200,json={'schema':self.schema})
        if path=='/v3/items/gtin-exemption/status':
            return httpx.Response(200,json={'totalExemptions':1,'gtinExemptions':[{
                'productType':PT,'category':'Furniture','brand':'NewBrand','submissionId':'approved-123',
                'exemptionStatus':'APPROVED' if self.approved else 'PROCESSING'}]})
        if path=='/v3/feeds' and request.method=='POST':
            if self.hook:
                hook,self.hook=self.hook,None;hook()
            if self.fail=='400': return httpx.Response(400,text=SECRET)
            if self.fail=='429': return httpx.Response(429,headers={'Retry-After':'60'},text=SECRET)
            msg=BytesParser(policy=default).parsebytes(b'Content-Type: '+request.headers['content-type'].encode()+b'\r\n\r\n'+request.content)
            part=next(msg.iter_parts());payload=json.loads(part.get_payload(decode=True))
            fid='feed-'+str(len(self.feeds)+1)
            self.feeds[fid]=payload
            self.filenames[fid]=part.get_filename()
            if self.fail=='timeout': raise httpx.ReadTimeout(SECRET,request=request)
            return httpx.Response(200,json={'feedId':fid})
        if path=='/v3/feeds':
            fid=request.url.params['feedId']
            return httpx.Response(200,json={'results':{'feed':[{'feedId':fid,'feedType':'MP_ITEM','partnerId':self.owner_override or self.partner,'fileName':self.filenames[fid]}]}})
        if path.startswith('/v3/feeds/'):
            fid=path.split('/')[-1];payload=self.feeds[fid]
            details=[]
            for row in payload['MPItem']:
                sku=row['Orderable']['sku']
                if sku==self.missing_sku:continue
                status=self.item_status.get(sku,'SUCCESS')
                details.append({'sku':sku,'ingestionStatus':status,'itemid':'123','wpid':'test-wpid',
                    'ingestionErrors':{'ingestionError':[] if status=='SUCCESS' else [{'code':'ERR_MISSING_ATTRIBUTE','description':'Missing required color'}]}})
            return httpx.Response(200,json={'feedId':fid,'feedStatus':'PROCESSED','itemsReceived':len(payload['MPItem']),
                'itemDetails':{'itemIngestionStatus':details}})
        if path=='/v3/inventory':
            sku=request.url.params['sku'];assert request.url.params['shipNode']==self.node
            if request.method=='PUT':
                data=json.loads(request.content);assert data['sku']==sku
                self.stock[sku]=data['quantity']['amount']
            return httpx.Response(200,json={'sku':sku,'quantity':{'unit':'EACH','amount':self.stock.get(sku,0)}})
        if path.startswith('/v3/items/'):
            sku=path.split('/')[-1]
            return httpx.Response(200,json={'ItemResponse':[{'sku':self.item_override or sku,'publishedStatus':'PUBLISHED'}]})
        raise AssertionError((request.method,str(request.url)))


@pytest.fixture
def publishing(warehouse,vault):
    c,catalog,fake,settings=warehouse
    fake.detail[1]['upc']='012345678912'
    for detail in fake.detail:
        detail.update(assembledWeight='10', assembledWeightUnit='lb',
                      assembledHeight='32.5', assembledLengthUnit='in')
    sync_page(catalog,settings,1,client=fake)
    b,_=create(c,plan(c))
    app=c.app
    binding_remote=Remote().install(app)
    bind(c,b['preview']['store']['id'])
    remote=PublisherRemote()
    app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(remote.handler))
    base=f"/api/prelisting/batches/{b['id']}/walmart"
    response=c.post(base+'/prepare');assert response.status_code==200,response.text
    return c,catalog,fake,settings,b,base,remote


def ready(env,**changes):
    c,_,_,_,_,base,remote=env
    doc=c.get(base).json()
    assert c.post(base+'/taxonomy').status_code==200
    assert c.post(base+'/nodes').status_code==200
    for row in doc['rows']:
        row['product_type']=PT;row['fulfillment_center_id']=remote.node
        row['visible'].update(assembledProductHeight={'unit':'in','measure':32.5},isProp65WarningRequired='No')
        row['orderable']['ShippingWeight']=10
        row.update(changes)
        r=c.post(base+'/spec',json=row);assert r.status_code==200,r.text
    r=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')});assert r.status_code==200,r.text
    doc=r.json()
    r=c.post(base+'/validate',json={'revision':doc['revision']});assert r.status_code==200,r.text
    return r.json()


def submission(doc,**changes):
    return dict(revision=doc['revision'],validation_id=doc['validation']['id'],request_key=str(uuid.uuid4()),
                skus=[r['platform_sku'] for r in doc['rows']],confirm_store_id=doc['store']['id'],
                confirm_partner_id=doc['validation']['partner_id']) | changes


def send(env,doc,**changes):
    c,*_,base,remote=env
    r=c.post(base+'/submit',json=submission(doc,**changes));assert r.status_code==200,r.text
    return r.json()


def test_document_isolation_price_stock_identity_reopen_and_idempotent_save(publishing):
    c,catalog,_,_,b,base,remote=publishing
    before=catalog.export();doc=ready(publishing)
    assert doc['validation']['valid_count']==2,doc['validation']
    assert all(r['orderable']['price']==79.73 for r in doc['rows'])
    assert all(v['stock']=='10' for i in doc['basis']['items'] for v in i['variants'])
    assert catalog.export()==before
    revision=doc['revision']
    assert c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()['revision']==revision
    assert c.post(base+'/prepare').json()['revision']==revision
    reopened=TestClient(create_app(catalog.path))
    assert reopened.get(base).json()['rows']==doc['rows']
    bad=copy.deepcopy(doc);bad['rows'][0]['source_sku']='W-other'
    assert c.patch(base,json={k:bad[k] for k in ('revision','version','rows')}).status_code==409
    bad=copy.deepcopy(doc);bad['rows'][0]['orderable']['sku']='evil'
    assert c.patch(base,json={k:bad[k] for k in ('revision','version','rows')}).status_code==422


@pytest.mark.parametrize('warehouse', [('W1', 'W2', 'W3')], indirect=True)
def test_bulk_delete_whole_families_preserves_other_products(publishing):
    client, catalog, _, _, batch, base, _ = publishing
    doc = client.get(base).json()
    before = catalog.export()
    first, second, kept = [r['platform_sku'] for r in doc['rows']]
    result = client.post(base + '/remove-sku', json=dict(revision=doc['revision'], skus=[first, second]))
    assert result.status_code == 200, result.text
    assert result.json()['basis']['total'] == 1
    preview = client.get(base.removesuffix('/walmart')).json()['preview']
    assert preview['total'] == preview['variant_count'] == 1
    assert preview['items'][0]['variants'][0]['platform_sku'] == kept
    with catalog.connect() as db:
        for table in ('prelisting_items','prelisting_claims'):
            assert db.execute(f'SELECT count(*) FROM {table} WHERE batch_id=?', (batch['id'],)).fetchone()[0] == 1
    assert catalog.export() == before


@pytest.mark.parametrize('warehouse', [tuple(f'W{i}' for i in range(1, 31))], indirect=True)
def test_editor_entry_keeps_preview_lazy_and_returns_one_compressed_draft(publishing):
    client, _, _, _, batch, base, remote = publishing
    path = base.removesuffix('/walmart')
    summary = client.get(path, params={'summary': True}).json()
    assert summary['preview'] == {'sku_rule': batch['preview']['sku_rule']}
    assert client.get(path).json()['preview'] == batch['preview']
    response = client.post(base+'/prepare?editor=true', headers={'accept-encoding': 'gzip'})
    assert response.headers['content-encoding'] == 'gzip'
    entry = response.json()
    assert entry['document'] == client.get(base).json()
    assert entry['job'] is None and not remote.posts
    plain = client.post(base+'/prepare?editor=true', headers={'accept-encoding': 'gzip;q=0'})
    assert 'content-encoding' not in plain.headers
    assert plain.json() == entry and len(response.content) == len(plain.content)


@pytest.mark.parametrize('warehouse', [tuple(f'W{i}' for i in range(1, 101))], indirect=True)
def test_compact_editor_defers_only_source_evidence_and_preserves_edits(publishing):
    client, _, _, _, _, base, _ = publishing
    full = client.post(base+'/prepare?editor=true', headers={'accept-encoding': 'gzip'})
    light = client.post(base+'/prepare?editor=true&compact=true', headers={'accept-encoding': 'gzip'})
    assert full.headers['content-encoding'] == light.headers['content-encoding'] == 'gzip'
    assert int(light.headers['content-length']) < int(full.headers['content-length'])
    original = full.json()['document']
    doc = light.json()['document']
    assert doc['source_details_deferred']
    for key in ('rows', 'variant_groups', 'validation', 'requirements', 'results', 'revision'):
        assert doc[key] == original[key]
    assert client.get(base+'?compact=true').json() == doc
    expected = original['basis']['items'][-1]['variants'][0]
    variant = doc['basis']['items'][-1]['variants'][0]
    assert 'source_facts' not in variant and 'attributes' not in variant['content']
    assert variant['content']['copy'] == {'title': expected['content']['copy']['title']}
    assert variant['content']['images'] == expected['content']['images'][:1]
    for key in ('sku', 'price', 'stock', 'shipping_fee', 'platform_sku'):
        assert variant[key] == expected[key]
    params = dict(sku=variant['platform_sku'], revision=doc['revision'])
    assert client.get(base+'/source-detail', params=params).json() == expected
    assert client.get(base+'/source-detail', params=params | {'sku': 'foreign'}).status_code == 404
    doc['rows'][-1]['orderable']['price'] = 123.45
    response = client.patch(base+'?compact=true', json={k:doc[k] for k in ('revision','version','rows')})
    assert response.json()['source_details_deferred']
    assert client.get(base+'/source-detail', params=params).status_code == 409
    assert client.get(base).json()['basis'] == original['basis']
    assert client.get(base).json()['rows'][-1]['orderable']['price'] == 123.45


@pytest.mark.parametrize('warehouse', [tuple(f'W{i}' for i in range(1, 101))], indirect=True)
def test_partial_editor_save_delta_matches_full_read(publishing):
    client, _, _, _, _, base, _ = publishing
    doc = client.get(base + '?compact=true').json()
    row = doc['rows'][0]
    row['orderable']['price'] = 177.99
    response = client.patch(base + '?compact=true&row_delta=true', json={
        'revision': doc['revision'], 'version': doc['version'], 'partial': True, 'rows':[row]})
    assert response.status_code == 200, response.text
    update = response.json()
    assert len(update['rows']) < len(doc['rows'])
    rows = {r['platform_sku']: r for r in doc['rows'] + update['rows']}
    update['rows'] = [rows[sku] for sku in update.pop('row_order')]
    full = client.get(base + '?compact=true')
    assert update == full.json()
    assert int(response.headers['content-length']) < int(full.headers['content-length'])


def test_existing_editor_and_stock_skip_full_preparation(publishing, monkeypatch):
    client, catalog, _, _, batch, base, remote = publishing
    before = ready(publishing)
    def unexpected(*args, **kwargs):
        pytest.fail('reopening or changing stock must not rerun preparation or full validation')
    monkeypatch.setattr('catalog.listing_generation_jobs.start_transaction', unexpected)
    monkeypatch.setattr('catalog.walmart_publishing.check_rows', unexpected)
    reopened = client.post(base+'/prepare?editor=true')
    assert reopened.json()['document'] == before
    sku = before['rows'][0]['platform_sku']
    data = dict(skus=[sku], revision=before['revision'], quantity=0)
    def change(**overrides):
        return client.patch(base+'/draft-stock', json=data | overrides)
    for params in [dict(skus=[sku,sku]), dict(skus=[sku,'unknown']), dict(quantity=-1),
                   dict(quantity=1.5), dict(quantity=True), dict(quantity=1000000000)]:
        assert change(**params).status_code == 422
    with monkeypatch.context() as blocked:
        blocked.setattr('catalog.walmart_publishing.latest_results',
                        lambda *args: {sku: {'status': 'published'}})
        assert change().status_code == 409
    with monkeypatch.context() as light:
        light.setattr('catalog.walmart_publishing.public_document', unexpected)
        result = change()
        assert result.status_code == 200 and result.json()['changed'] == [sku]
        assert result.json()['revision'] == data['revision']+1
        assert change(quantity=9).status_code == 409
        assert change(revision=result.json()['revision']).json() == result.json() | {'changed': []}
    saved = client.get(base).json()
    assert saved['rows'] == [before['rows'][0] | {'target_stock': 0}, before['rows'][1]]
    assert not saved['validation']['current'] and not saved['validation'].get('id')
    assert not remote.posts and not remote.stock
    with catalog.connect() as db:
        records = db.execute("SELECT details_json FROM walmart_listing_events WHERE batch_id=? AND action='draft_stock'",
                             (batch['id'],)).fetchall()
        assert len(records) == 1 and json.loads(records[0][0])['quantity'] == 0


def test_opening_active_generation_keeps_revision_and_selected_sku_detail(publishing, monkeypatch):
    from catalog.listing_generation_jobs import start_job
    from test_listing_generation import AI
    client, catalog, _, _, batch, base, _ = publishing
    job = start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=AI(), schedule=False)
    doc = client.get(base).json()
    sku = doc['rows'][-1]['platform_sku']
    def unexpected(*args, **kwargs):
        pytest.fail('opening an active job must not rewrite the draft')
    monkeypatch.setattr('catalog.walmart_publishing.normalize_document_titles', unexpected)
    monkeypatch.setattr('catalog.listing_prerequisites.allocate_document_identifiers', unexpected)
    monkeypatch.setattr('catalog.listing_generation_jobs.start_transaction', unexpected)
    entry = client.post(base+'/prepare', params={'editor': True, 'detail_sku': sku}).json()
    assert entry['document'] == doc
    assert entry['job']['id'] == job['id']
    assert entry['job'] == client.get(base+'/generation', params={'detail_sku': sku}).json()['job']


def test_ean_default_preserves_existing_source_identifiers():
    from catalog.walmart_publishing import Identification, default_rows
    assert Identification().type == 'EAN'
    def row(code='', kind=''):
        preview = {'brand': 'Test', 'items': [{'listing_id': 'item', 'variants': [
            {'platform_sku': 'store-sku', 'sku': 'source-sku',
             'content': {'ean': code, 'product_id_type': kind}}]}]}
        return default_rows(preview)[0]['identification']
    assert row('', 'GTIN')['type'] == 'EAN'
    assert row()['value'] == ''
    for code, kind in [('012345678905', 'UPC'), ('9780306406157', 'EAN'), ('00012345678905', 'GTIN')]:
        assert row(code, kind)['type'] == kind
        assert row(code, kind)['value'] == code


def test_document_category_hint_available_to_existing_documents(publishing):
    c, catalog, _, _, _, base, _ = publishing
    doc = c.get(base).json()
    assert all('category' in item for item in doc['basis']['items'])
    with catalog.connect() as db:
        stored = db.execute('SELECT batch_id,basis_json FROM walmart_listing_documents').fetchone()
        basis = json.loads(stored['basis_json'])
        for item in basis['items']:
            item.pop('category', None)
        db.execute('UPDATE walmart_listing_documents SET basis_json=? WHERE batch_id=?',
                   (encoded(basis), stored['batch_id']))
    reopened = c.get(base).json()
    assert reopened['rows'] == doc['rows']
    assert [i['category'] for i in reopened['basis']['items']] == [i['category'] for i in doc['basis']['items']]
    assert all('category_hints' in item for item in reopened['basis']['items'])


def test_category_hints_preserve_actual_source_labels_and_old_document_backfill(publishing):
    from catalog.walmart_publishing import source_category_hints
    source = {'source': 'GigaB2B', 'fields': {'GIGA category': 'Furniture > Sofas'},
              'source_facts': {'giga': {'detail': {'category': 'Sofas', 'categoryPath': 'Furniture > Sofas',
                                                   'categoryCode': 10015}}}}
    assert source_category_hints(source) == ['Furniture > Sofas', 'Sofas']
    assert source_category_hints({'fields': {'dc_productType': 'Chairs'}}) == ['Chairs']
    assert source_category_hints({}) == []
    c, catalog, _, _, _, base, _ = publishing
    doc = c.get(base).json()
    with catalog.connect() as db:
        stored = db.execute('SELECT batch_id,basis_json FROM walmart_listing_documents').fetchone()
        basis = json.loads(stored['basis_json'])
        for item in basis['items']:
            item.pop('category_hints', None)
        db.execute('UPDATE walmart_listing_documents SET basis_json=? WHERE batch_id=?',
                   (encoded(basis), stored['batch_id']))
    reopened = c.get(base).json()
    assert reopened['rows'] == doc['rows']
    assert all('category_hints' in item for item in reopened['basis']['items'])
    assert c.get(base).json() == reopened


def test_schema_required_nested_conditional_enum_and_unsafe_images(publishing):
    c,_,_,_,_,base,_=publishing
    doc=ready(publishing)
    for r in doc['rows']:
        r['visible']['assembledProductHeight']={'unit':'cm'}
        r['visible']['isProp65WarningRequired']='Yes'
        r['visible']['mainImageUrl']='http://127.0.0.1/a.jpg'
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    report=c.post(base+'/validate',json={'revision':saved['revision']}).json()['validation']
    assert report['valid_count']==0
    # Fix images to ensure complete official schema validation is actually reached.
    for r in saved['rows']:r['visible']['mainImageUrl']='https://example.com/a.jpg'
    saved=c.patch(base,json={k:saved[k] for k in ('revision','version','rows')}).json()
    report=c.post(base+'/validate',json={'revision':saved['revision']}).json()['validation']
    messages=' '.join(e['message'] for r in report['rows'].values() for e in r['errors'])
    assert '数值' in messages and '请选择' in messages and '加州 65 号警告内容' in messages
    assert any(e['path'].endswith('.prop65WarningText') for r in report['rows'].values() for e in r['errors'])
    saved['validation']=report
    assert c.post(base+'/submit',json=submission(saved)).status_code==409


def test_official_feed_payload_submit_once_results_and_only_failed_retry(publishing):
    c,_,_,_,b,base,remote=publishing;doc=ready(publishing)
    payload=submission(doc);r=c.post(base+'/submit',json=payload);assert r.status_code==200,r.text
    a=r.json();assert a['feed_id']=='feed-1' and a['state']=='processing'
    assert len(remote.posts)==1
    assert c.post(base+'/submit',json=payload).json()['id']==a['id'] and len(remote.posts)==1
    assert c.post(base+'/submit',json=payload|{'skus':payload['skus'][:1]}).status_code==409
    assert c.post(base+'/submit',json=submission(doc)).status_code==409
    assert c.post(f"/api/prelisting/batches/{b['id']}/action",json={'action':'cancel'}).status_code==409
    wire=remote.feeds['feed-1']
    assert wire['MPItemFeedHeader']['version']==DEFAULT_VERSION
    assert {r['Orderable']['sku'] for r in wire['MPItem']}==set(payload['skus'])
    assert all(r['Orderable']['inventory']==[{'quantity':10,'fulfillmentCenterID':remote.node}] for r in wire['MPItem'])
    failed=doc['rows'][0]['platform_sku'];remote.item_status[failed]='DATA_ERROR'
    response=c.post(base+f"/attempts/{a['id']}/refresh");assert response.status_code==200,response.text
    statuses=response.json()['results'];assert statuses[failed]['status']=='failed'
    assert '必填' in statuses[failed]['errors'][0]['message']
    assert statuses[doc['rows'][1]['platform_sku']]['status']=='published'
    doc=c.get(base).json();doc['rows'][0]['visible']['shortDescription']='Corrected chair description'
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')});assert saved.status_code==200,saved.text
    checked=c.post(base+'/validate',json={'revision':saved.json()['revision']}).json()
    assert c.post(base+'/submit',json=submission(checked)).status_code==409 # Successful SKU cannot be resent.
    remote.item_status[failed]='SUCCESS'
    second=send(publishing,checked,skus=[failed]);assert second['feed_id']=='feed-2'
    assert len(remote.feeds['feed-2']['MPItem'])==1
    assert remote.feeds['feed-2']['MPItem'][0]['Orderable']['sku']==failed
    assert c.post(base+f"/attempts/{second['id']}/refresh").json()['results'][failed]['status']=='published'


def test_unknown_submission_requires_exact_owner_and_sku_reconciliation(publishing):
    c,_,_,_,_,base,remote=publishing;doc=ready(publishing);remote.fail='timeout'
    a=send(publishing,doc);assert a['state']=='unknown' and not a['feed_id']
    assert c.post(base+'/submit',json=submission(doc)).status_code==409
    assert len(remote.posts)==1
    remote.owner_override='other-partner'
    assert c.post(base+f"/attempts/{a['id']}/reconcile",json={'feed_id':'feed-1'}).status_code==400
    remote.owner_override='';remote.missing_sku=doc['rows'][0]['platform_sku']
    assert c.post(base+f"/attempts/{a['id']}/reconcile",json={'feed_id':'feed-1'}).status_code==409
    remote.missing_sku=''
    response=c.post(base+f"/attempts/{a['id']}/reconcile",json={'feed_id':'feed-1'})
    assert response.status_code==200,response.text
    assert response.json()['feed_id']=='feed-1' and len(remote.posts)==1


@pytest.mark.parametrize('revalidate', [False, True])
def test_catalog_updates_do_not_invalidate_or_reprice_saved_draft(publishing, revalidate):
    c,catalog,fake,settings,_,base,remote=publishing
    doc = ready(publishing)
    row = next(r for r in doc['rows'] if r['source_sku']=='W1')
    sku = row['platform_sku']
    fake.prices[0]['price']='70'
    fake.stock[0]['sellerInventoryInfo']['sellerAvailableInventory']=0
    fake.detail[0]['description']='New supplier description'
    sync_page(catalog,settings,1,client=fake)
    saved = c.post(base+'/prepare').json()
    assert saved['revision']==doc['revision'] and saved['validation']['current']
    assert saved['rows']==doc['rows']
    if revalidate:
        response = c.post(base+'/validate',json={'revision':doc['revision'],'skus':[sku]})
        assert response.status_code==200, response.text
        doc=response.json()
        assert doc['validation']['rows'][sku]['valid'], doc['validation']
    result=send(publishing,doc,skus=[sku])
    item, = remote.feeds[result['feed_id']]['MPItem']
    assert item['Orderable']['price']==79.73
    assert item['Orderable']['inventory'][0]['quantity']==10
    assert item['Visible'][PT]['shortDescription']==row['visible']['shortDescription']
    assert catalog.get(row['listing_id'])['price']=='70'


def test_source_refresh_no_double_markup_binding_and_stale_validation_guards(publishing):
    c,catalog,fake,settings,_,base,remote=publishing;doc=ready(publishing)
    assert c.post(base+'/submit',json=submission(doc,confirm_store_id=999)).status_code==409
    remote.partner='other-partner'
    assert c.post(base+'/submit',json=submission(doc)).status_code==400
    remote.partner='100009'
    fake.prices[0]['price']='70';sync_page(catalog,settings,1,client=fake)
    assert c.get(base).json()['validation']['current']
    for _ in range(2):
        response=c.post(base+'/refresh-source',json={'revision':doc['revision']});assert response.status_code==200,response.text
        doc=response.json()
        row=next(r for r in doc['rows'] if r['source_sku']=='W1')
        assert row['orderable']['price']==83.18 # (70+2.33)*1.15, never already marked-up price.
        assert row['orderable']['msrp']==159.99 # Preserve the existing suggestion; no forced repricing.
        assert row['visible']['assembledProductHeight']['measure']==32.5
    checked=c.post(base+'/validate',json={'revision':doc['revision']}).json()
    assert checked['validation']['valid_count']==2,checked['validation']
    with catalog.connect() as db:
        report=json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents WHERE batch_id=?',(publishing[4]['id'],)).fetchone()[0]);report['at']=0
        db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',(encoded(report),publishing[4]['id']))
    assert c.get(base).json()['validation']['current'] is True
    assert c.post(base+'/submit',json=submission(checked)).status_code==200
    assert len(remote.posts)==1


def test_exact_store_brand_type_gtin_exemption_and_invalid_check_digit(publishing):
    c,catalog,_,_,b,base,remote=publishing
    identity={'mode':'exemption','type':'UPC','value':'','submission_id':'approved-123'}
    doc=ready(publishing,identification=identity)
    assert doc['validation']['valid_count']==2,doc['validation']
    with catalog.connect() as db:
        report=json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents WHERE batch_id=?',(b['id'],)).fetchone()[0])
    assert all('productIdentifiers' not in e['Orderable'] for e in report['payloads'].values())
    remote.approved=False
    report=c.post(base+'/validate',json={'revision':doc['revision']}).json()['validation']
    assert report['valid_count']==0
    for value,kind,valid in [('012345678905','UPC',True),('012345678904','UPC',False),('00012345678905','GTIN',True),('9780306406157','EAN',True),('0306406152','ISBN',True),('1234','UPC',False)]:
        assert bool(identifier_errors({'mode':'identifier','type':kind,'value':value})) is not valid


@pytest.mark.parametrize('change', ['revision', 'source', 'validation', 'same_request'])
def test_pg_slow_submission_planning_allows_writes_then_rechecks(publishing, monkeypatch, change):
    from catalog import walmart_publishing as publishing_api
    from catalog.database import write_lock
    c,catalog,_,_,batch,base,remote=publishing
    if not catalog.postgres:
        pytest.skip('PostgreSQL read-only submission snapshot')
    doc=ready(publishing)
    body=submission(doc)
    started,release=threading.Event(),threading.Event()
    prepare=publishing_api.prepare_submission
    def delayed(*args):
        result=prepare(*args)
        if not started.is_set():
            started.set()
            assert release.wait(10)
        return result
    monkeypatch.setattr(publishing_api,'prepare_submission',delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first=pool.submit(c.post,base+'/submit',json=body)
        try:
            assert started.wait(5)
            with catalog.connect() as db:
                db.execute("SET LOCAL lock_timeout='300ms'")
                write_lock(db)
                if change=='revision':
                    db.execute('UPDATE walmart_listing_documents SET revision=revision+1 WHERE batch_id=?',(batch['id'],))
                if change=='validation':
                    db.execute("UPDATE walmart_listing_documents SET validation_json='{}' WHERE batch_id=?",(batch['id'],))
                if change=='source':
                    db.execute("UPDATE current_listings SET digest='new' WHERE id=?",(doc['rows'][0]['listing_id'],))
            if change=='same_request':
                other=c.post(base+'/submit',json=body)
                assert other.status_code==200,other.text
        finally:
            release.set()
        response=first.result(timeout=10)
    if change=='same_request':
        assert response.json()['id']==other.json()['id'] and len(remote.posts)==1
    elif change=='source':
        assert response.status_code==200 and len(remote.posts)==1, response.text
    else:
        assert response.status_code==409 and not remote.posts
        with catalog.connect() as db:
            assert not db.execute('SELECT 1 FROM walmart_submit_queue').fetchone()


def test_duplicate_double_click_concurrent_submission(publishing):
    c,_,_,_,_,base,remote=publishing;doc=ready(publishing)
    started=threading.Event();release=threading.Event()
    def hook(): started.set();assert release.wait(10)
    remote.hook=hook
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(c.post,base+'/submit',json=submission(doc))
        assert started.wait(5)
        second=c.post(base+'/submit',json=submission(doc))
        assert second.status_code==409
        release.set();assert first.result().status_code==200
    assert len(remote.posts)==1


def test_real_official_sofa_schema_nested_units_precision_and_required_fields():
    schema=json.loads((Path(__file__).parent/'fixtures/walmart/sofas-mp-item-20260829.json').read_text())
    normalized=normalize_spec({'schema':schema},'Sofas & Couches',DEFAULT_VERSION)
    props=sections(normalized,'Sofas & Couches')
    assert 'assembledProductHeight' in props['visible']['required']
    assert {'unit','measure'}==set(props['visible']['properties']['assembledProductHeight']['required'])
    item={'Orderable':{'sku':'MY17ABC123','price':79.73},'Visible':{'Sofas & Couches':{'productName':'Test sofa','brand':'TestBrand','shortDescription':'A sofa'}}}
    errors=schema_errors(schema,item,DEFAULT_VERSION)
    assert any('运输重量' in e['message'] for e in errors)
    assert not any(e['path'].endswith('.price') for e in errors) # Exact decimal validation, not floating-point modulo.


def test_empty_optional_fields_are_omitted_but_required_blanks_still_fail():
    schema = json.loads((Path(__file__).parent/'fixtures/walmart/sofas-mp-item-20260829.json').read_text())
    normalized = normalize_spec({'schema': schema}, 'Sofas & Couches', DEFAULT_VERSION)
    shape = sections(normalized, 'Sofas & Couches')
    optional = next(key for key in shape['visible']['properties'] if key not in shape['visible'].get('required', []))
    item = {
        'Orderable': {'sku': 'MY17ABC123', 'price': 79.99, 'ShippingWeight': 10,
                      'productIdentifiers': {'productIdType': 'UPC', 'productId': '012345678905'}},
        'Visible': {'Sofas & Couches': {
            'productName': 'Test sofa', 'brand': 'TestBrand', 'shortDescription': 'A sofa',
            optional: '',
        }},
    }
    errors = schema_errors(normalized, item, DEFAULT_VERSION)
    assert not any(error['path'].endswith('.' + optional) for error in errors)
    item['Visible']['Sofas & Couches']['productName'] = ''
    assert any('商品标题' in error['message'] for error in schema_errors(normalized, item, DEFAULT_VERSION))


def test_optional_listing_attributes_have_employee_friendly_chinese_labels():
    assert LABELS['arm_height'] == '扶手高度'
    assert LABELS['maximumLoadWeight'] == '最大承重'
    assert LABELS['product_package_dimensions_and_weight'] == '产品包装尺寸和重量'
    assert LABELS['externalProductIdentifier'] == '外部产品标识'
    assert LABELS['MustShipAlone'] == '是否必须单独运输'


def test_submission_rejection_is_retryable_and_never_exposes_secrets(publishing):
    c,_,_,_,_,base,remote=publishing;doc=ready(publishing);remote.fail='400'
    a=send(publishing,doc);assert a['state']=='rejected' and 'HTTP 400' in a['message']
    assert all(s not in json.dumps(a) for s in (SECRET,CLIENT,TOKEN))
    remote.fail=''
    doc=c.post(base+'/validate',json={'revision':doc['revision']}).json()
    second=send(publishing,doc);assert second['state']=='processing'
    assert len(remote.posts)==2


@pytest.mark.parametrize("exhausted", [False, True])
def test_feed_rate_limit_waits_and_reuses_one_attempt(publishing, monkeypatch, exhausted):
    from catalog import listing_submit_queue
    client, catalog, _, _, _, _, remote = publishing
    monkeypatch.setenv('CATALOG_WALMART_FEED_RETRIES', '1')
    draft = ready(publishing)
    sku = draft['rows'][0]['platform_sku']
    remote.fail = '429'
    attempt = send(publishing, draft, skus=[sku])
    row = client.get('/api/walmart-review', params={'q': sku}).json()['items'][0]
    assert attempt['state'] == row['status'] == 'queued'
    assert row['status_label'] == '平台限流等待' and not row['can_retry']
    assert row['attempt_id'] == attempt['id'] and row['message'] == attempt['message']
    assert 'HTTP 429' in row['message'] and SECRET not in row['message']
    assert not row['feed_id'] and not row['can_refresh'] and len(remote.posts) == 1
    listing_submit_queue.tick(client.app)
    assert len(remote.posts) == 1
    with catalog.connect() as db:
        assert db.execute("SELECT blocked_until FROM walmart_submit_queue").fetchone()[0] == attempt['results'][sku]['retry_at']
        db.execute("UPDATE walmart_submit_queue SET blocked_until=0")
    if not exhausted:
        remote.fail = ''
    listing_submit_queue.tick(client.app)
    listing_submit_queue.tick(client.app)
    assert len(remote.posts) == 2
    with catalog.connect() as db:
        records = db.execute("SELECT id, state, feed_id FROM walmart_listing_attempts").fetchall()
        assert len(records) == 1 and records[0]['id'] == attempt['id']
        assert records[0]['state'] == ('rejected' if exhausted else 'processing')
        assert bool(records[0]['feed_id']) != exhausted


def test_listing_retry_does_not_send_when_sku_is_no_longer_owned(publishing):
    from catalog import listing_submit_queue
    client, catalog, _, _, _, _, remote = publishing
    draft = ready(publishing)
    remote.fail = '429'
    attempt = send(publishing, draft)
    with catalog.connect() as db:
        db.execute("UPDATE walmart_submit_queue SET blocked_until=0")
        db.execute("DELETE FROM walmart_listing_claims WHERE platform_sku=?", (attempt['skus'][0],))
    remote.fail = ''
    listing_submit_queue.tick(client.app)
    assert len(remote.posts) == 1
    with catalog.connect() as db:
        assert db.execute('SELECT state FROM walmart_listing_attempts').fetchone()[0] == 'rejected'


def test_listing_retry_respects_platform_deadline():
    from catalog.walmart_publishing_client import ListingRateLimited
    from time import time
    target = int(time()) + 1234
    exc = ListingRateLimited(httpx.Headers({'Retry-After':'60','x-next-replenishment-time':str(target * 1000)}))
    assert exc.until == target


# 归属或 SKU 不符及结果不完整时都不能写库存。
def test_wrong_owner_wrong_sku_and_incomplete_results_do_not_write_stock(publishing):
    c,_,_,_,_,base,remote=publishing;doc=ready(publishing);a=send(publishing,doc)
    url=base+f"/attempts/{a['id']}/refresh"
    remote.owner_override='other'
    assert c.post(url).status_code==400 and not remote.stock
    remote.owner_override='';remote.missing_sku=doc['rows'][0]['platform_sku']
    r=c.post(url);assert r.status_code==200,r.text
    assert r.json()['results'][remote.missing_sku]['status']=='processing'
    assert remote.missing_sku not in remote.stock
    remote.missing_sku='';remote.item_override='wrong-sku'
    r=c.post(url);assert r.status_code==200
    assert all(v['status']!='published' for v in r.json()['results'].values())


def test_current_source_stock_is_used_for_exact_sku_after_ingestion(publishing):
    c,catalog,fake,settings,_,base,remote=publishing;doc=ready(publishing);a=send(publishing,doc)
    fake.stock[0]['sellerInventoryInfo']['sellerAvailableInventory']=3
    sync_page(catalog,settings,1,client=fake)
    r=c.post(base+f"/attempts/{a['id']}/refresh");assert r.status_code==200,r.text
    first=next(r['platform_sku'] for r in doc['rows'] if r['source_sku']=='W1')
    second=next(r['platform_sku'] for r in doc['rows'] if r['source_sku']=='W2')
    # Initial request contained 10, but changed source stock must never be blindly reset to 10.
    assert remote.stock.get(first,0)==0 and remote.stock[second]==10


def test_store_binding_and_feed_stay_frozen_while_draft_can_change(publishing):
    c,_,_,_,_,base,remote=publishing;doc=ready(publishing)
    def hook():
        response=c.post(f"/api/walmart/accounts/{doc['store']['id']}/unbind",json={'revision':1})
        assert response.status_code==409
        changed=copy.deepcopy(doc);changed['rows'][0]['visible']['shortDescription']='New draft description while sending'
        assert c.patch(base,json={k:changed[k] for k in ('revision','version','rows')}).status_code==200
    remote.hook=hook
    receipt=send(publishing,doc)
    assert receipt['state']=='processing'
    assert 'New draft description' not in json.dumps(remote.feeds[receipt['feed_id']])
    assert 'New draft description' in c.get(base).json()['rows'][0]['visible']['shortDescription']


def test_editor_can_prepare_but_only_admin_can_publish_and_query(team,vault):
    admin,_=login(team);editor,_=login(team,'editor');viewer,_=login(team,'viewer')
    # Permission failures happen before looking up batch IDs or making any external call.
    prefix='/api/prelisting/batches/not-a-batch/walmart'
    payload={'revision':1,'validation_id':'a'*32,'request_key':str(uuid.uuid4()),'skus':['SKU'],
        'confirm_store_id':1,'confirm_partner_id':'100009'}
    for client in (editor,viewer):
        assert client.post(prefix+'/submit',json=payload).status_code==403
        assert client.post(prefix+'/attempts/no-attempt/refresh').status_code==403
    assert viewer.post(prefix+'/prepare').status_code==403
    assert editor.post(prefix+'/prepare').status_code==404
    assert admin.post(prefix+'/submit',json=payload,headers={'X-CSRF-Token':''}).status_code==403
    assert admin.post(prefix+'/submit',json=payload,headers={'Origin':'https://evil.example'}).status_code==403


def test_signed_local_images_only_public_after_explicit_submission(publishing,monkeypatch):
    import io
    from PIL import Image
    c,catalog,_,_,_,base,remote=publishing
    monkeypatch.setenv('CATALOG_PUBLIC_ORIGIN','https://catalog.example.test')
    doc=ready(publishing);row=doc['rows'][0]
    buffer=io.BytesIO();Image.new('RGB',(20,20),'blue').save(buffer,format='PNG')
    uploaded=c.post('/api/products/'+row['listing_id']+'/images/upload',content=buffer.getvalue(),headers={'Content-Type':'image/png'})
    assert uploaded.status_code==200,uploaded.text
    row['visible']['mainImageUrl']=uploaded.json()['url']
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    doc=c.post(base+'/validate',json={'revision':saved['revision']}).json()
    with catalog.connect() as db:
        report=json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents').fetchone()[0])
    from urllib.parse import urlparse
    url=report['payloads'][row['platform_sku']]['Visible'][PT]['mainImageUrl'];path=urlparse(url).path
    monkeypatch.setenv('CATALOG_LISTING_MEDIA_ORIGIN','https://images.example.test')
    assert not c.get(base).json()['validation']['current']
    doc=c.post(base+'/validate',json={'revision':saved['revision']}).json()
    with catalog.connect() as db:
        report=json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents').fetchone()[0])
    assert report['payloads'][row['platform_sku']]['Visible'][PT]['mainImageUrl']=='https://images.example.test'+path
    assert path.startswith('/api/listing-media/') and path.endswith('.jpg') and c.get(path).status_code==404
    assert c.head(path).status_code==404
    send(publishing,doc)
    image=c.get(path)
    assert image.status_code==200
    assert c.get(path[:-4]).content == image.content
    assert c.get(path[:-4]+'.png').status_code == 404
    head=c.head(path)
    assert head.status_code==200 and head.content==b''
    for key in ('content-type','content-length','etag','cache-control'):
        assert head.headers[key]==image.headers[key]
    assert image.headers['cache-control']=='public, max-age=86400'
    assert int(head.headers['content-length'])==len(image.content)
    assert c.get(path,headers={'If-None-Match':image.headers['etag']}).status_code==304
    assert c.get(path[:-1]+('a' if path[-1]!='a' else 'b')).status_code==404
    # The public link must work for marketplace robots with no team session.
    monkeypatch.setenv('CATALOG_AUTH_ENABLED','1')
    anonymous=TestClient(create_app(catalog.path),base_url='https://catalog.example.test')
    assert anonymous.get(row['visible']['mainImageUrl']).status_code==401
    assert anonymous.head(path).status_code==200
    assert anonymous.get(path).content==image.content
    bad=path[:-1]+('a' if path[-1]!='a' else 'b')
    assert anonymous.head(bad).status_code==404
    assert anonymous.get(bad).headers['cache-control']=='no-store'


def test_invalid_numbers_and_sku_changes_never_enter_payload(publishing):
    c,_,_,_,_,base,remote=publishing;doc=ready(publishing)
    doc['rows'][0]['orderable']['price']=float('inf')
    # Send explicitly so httpx's standards-compliant JSON encoder doesn't reject first.
    response=c.patch(base,content=json.dumps({k:doc[k] for k in ('revision','version','rows')}),headers={'Content-Type':'application/json'})
    assert response.status_code==422 and not remote.posts


def test_old_feed_with_same_skus_cannot_resolve_unknown_request(publishing):
    c,_,_,_,_,base,remote=publishing;doc=ready(publishing);remote.fail='timeout';a=send(publishing,doc)
    remote.filenames['feed-1']='old-same-skus.json'
    assert c.post(base+f"/attempts/{a['id']}/reconcile",json={'feed_id':'feed-1'}).status_code==409


def test_required_errors_identify_each_missing_field_once():
    from jsonschema import Draft7Validator
    from catalog.walmart_listing_schema import chinese_schema_error
    errors=list(Draft7Validator({'required':['color','material','size']}).iter_errors({}))
    messages=[chinese_schema_error(e) for e in errors]
    assert [e['path'] for e in messages]==['.color','.material','.size']
    assert [e['message'] for e in messages]==['缺少必填项：颜色','缺少必填项：材质','缺少必填项：尺寸']


def test_old_attempt_cannot_write_inventory_after_new_retry_claims_sku(publishing):
    c,_,_,_,_,base,remote=publishing
    doc=ready(publishing);first=send(publishing,doc)
    target=doc['rows'][0]['platform_sku']
    remote.item_status[target]='SYSTEM_ERROR'  # A transport/system terminal failure needs no data patch.
    assert c.post(base+f"/attempts/{first['id']}/refresh").status_code==200
    current=c.get(base).json()
    checked=c.post(base+'/validate',json={'revision':current['revision']}).json()
    second=send(publishing,checked,skus=[target])
    remote.item_status[target]='SUCCESS';remote.stock[target]=0
    writes=len([r for r in remote.calls if r.method=='PUT'])
    response=c.post(base+f"/attempts/{first['id']}/refresh")
    assert response.status_code==200,response.text
    assert remote.stock[target]==0
    assert len([r for r in remote.calls if r.method=='PUT'])==writes
    assert '较新提交' in response.json()['results'][target]['stock_message']
    assert c.post(base+f"/attempts/{second['id']}/refresh").json()['results'][target]['status']=='published'
    assert remote.stock[target]==10


def test_required_upstream_reason_names_recognized_field_in_chinese():
    from catalog.walmart_listing_schema import upstream_reason
    reasons=upstream_reason([{'code':'ERR_MISSING_ATTRIBUTE','description':'Missing required color'}])
    assert reasons[0]['message']=='缺少必填资料：颜色'
    assert reasons[0]['original']=='Missing required color'


def test_missing_primary_image_is_not_translated_as_missing_attributes():
    from catalog.walmart_listing_schema import upstream_reason
    original = "This item is missing a primary image. Add a 'Main Image URL' and resubmit the item."
    reason = upstream_reason([{'description': original}])[0]
    assert '主图' in reason['message'] and '必填资料' not in reason['message']
    assert reason['original'] == original


def test_unpublished_main_image_feedback_blocks_unchanged_image_and_unrelated_edits(publishing, monkeypatch):
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe', lambda url: dict(
        url=url, ok=url.endswith('/repaired-image.jpg'), message='Test image retrieval'))
    c,_,_,_,_,base,remote=publishing
    doc=ready(publishing);a=send(publishing,doc);target=doc['rows'][0]['platform_sku']
    original_handler=remote.handler
    def handler(request):
        if request.url.path=='/v3/items/'+target:
            return httpx.Response(200,json={'ItemResponse':[{'sku':target,'publishedStatus':'UNPUBLISHED',
                'unpublishedReasons':{'reason':["This item is missing a primary image. Add a 'Main Image URL' and resubmit the item."]}}]})
        return original_handler(request)
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(handler))
    result=c.post(base+f"/attempts/{a['id']}/refresh")
    assert result.status_code==200,result.text
    assert result.json()['results'][target]['status']=='unpublished'
    current=c.get(base).json()
    assert not current['validation']['current']
    checked=c.post(base+'/validate',json={'revision':current['revision']}).json()
    errors=checked['validation']['rows'][target]['errors']
    assert any(e['path']=='visible.mainImageUrl' and '主图' in e['message'] for e in errors)
    assert c.post(base+'/submit',json=submission(checked,skus=[target])).status_code==409
    checked['rows'][0]['orderable']['price']+=1
    saved=c.patch(base,json={k:checked[k] for k in ('revision','version','rows')}).json()
    checked=c.post(base+'/validate',json={'revision':saved['revision']}).json()
    assert not checked['validation']['rows'][target]['valid']
    checked['rows'][0]['visible']['mainImageUrl']='https://example.com/repaired-image.jpg'
    saved=c.patch(base,json={k:checked[k] for k in ('revision','version','rows')}).json()
    checked=c.post(base+'/validate',json={'revision':saved['revision']}).json()
    assert checked['validation']['rows'][target]['valid'],checked['validation']
    assert len(remote.posts)==1  # Repair and validation must never resubmit automatically.


def test_validation_before_publication_feedback_fix_requires_recheck(publishing):
    c,catalog,_,_,b,base,_=publishing
    doc=ready(publishing)
    with catalog.connect() as db:
        report=json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents WHERE batch_id=?',(b['id'],)).fetchone()[0])
        report.pop('feedback_policy')
        db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',(encoded(report),b['id']))
    assert not c.get(base).json()['validation']['current']
    assert c.post(base+'/submit',json=submission(doc)).status_code==409


def test_unknown_local_image_digest_cannot_be_submitted(publishing):
    c,_,_,_,_,base,_=publishing;doc=ready(publishing)
    doc['rows'][0]['visible']['mainImageUrl']='/api/products/images/assets/'+'a'*64
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    checked=c.post(base+'/validate',json={'revision':saved['revision']}).json()
    errors=checked['validation']['rows'][doc['rows'][0]['platform_sku']]['errors']
    assert any(e['message']=='本地图片不存在，请重新上传真实图片' for e in errors)
    assert c.post(base+'/submit',json=submission(checked)).status_code==409


def test_stock_changed_during_remote_get_is_rechecked_before_put(publishing):
    c,catalog,fake,settings,_,base,remote=publishing
    doc=ready(publishing);a=send(publishing,doc)
    first=next(r['platform_sku'] for r in doc['rows'] if r['source_sku']=='W1')
    original=remote.handler;changed=False
    def handler(request):
        nonlocal changed
        if not changed and request.url.path=='/v3/inventory' and request.method=='GET' and request.url.params['sku']==first:
            changed=True
            fake.stock[0]['sellerInventoryInfo']['sellerAvailableInventory']=3
            sync_page(catalog,settings,1,client=fake)
        return original(request)
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(handler))
    response=c.post(base+f"/attempts/{a['id']}/refresh")
    assert response.status_code==200,response.text
    assert changed and remote.stock.get(first,0)==0
    assert not any(r.method=='PUT' and r.url.params['sku']==first for r in remote.calls)


def test_removed_product_type_returns_validation_issue_even_with_exemption(publishing):
    c,catalog,_,_,_,base,_=publishing
    doc=ready(publishing,identification={'mode':'exemption','type':'UPC','value':'','submission_id':'approved-123'})
    with catalog.connect() as db:
        db.execute("UPDATE walmart_listing_metadata SET data_json='[]' WHERE kind='taxonomy'")
    response=c.post(base+'/validate',json={'revision':doc['revision']})
    assert response.status_code==200,response.text
    checked=response.json()
    assert checked['validation']['valid_count']==0
    assert all(any(e['path']=='product_type' for e in r['errors']) for r in checked['validation']['rows'].values())
    assert c.post(base+'/submit',json=submission(checked)).status_code==409


@pytest.mark.parametrize('quantity',[0,7,25])
def test_manual_target_stock_is_saved_submitted_and_used_after_ingestion(publishing,quantity):
    c,catalog,_,_,_,base,remote=publishing
    doc=ready(publishing,target_stock=quantity)
    assert doc['validation']['valid_count']==2,doc['validation']
    assert all(r['target_stock']==quantity for r in c.get(base).json()['rows'])
    assert all(v['stock']=='10' for i in doc['basis']['items'] for v in i['variants'])
    attempt=send(publishing,doc)
    wire=remote.feeds[attempt['feed_id']]
    assert all(r['Orderable']['inventory'][0]['quantity']==quantity for r in wire['MPItem'])
    result=c.post(base+f"/attempts/{attempt['id']}/refresh")
    assert result.status_code==200,result.text
    assert all(r['stock_verified'] for r in result.json()['results'].values())
    assert all(remote.stock.get(r['platform_sku'],0)==quantity for r in doc['rows'])
    locked=c.get(base).json();locked['rows'][0]['target_stock']=12
    assert c.patch(base,json={k:locked[k] for k in ('revision','version','rows')}).status_code==409


@pytest.mark.parametrize('quantity',[-1,1.5,True,'10',1000000000])
def test_invalid_manual_stock_is_rejected(publishing,quantity):
    c,_,_,_,_,base,_=publishing
    doc=c.get(base).json();doc['rows'][0]['target_stock']=quantity
    assert c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).status_code==422


def test_partial_draft_rejects_new_fractional_counts_without_changing_other_rows(publishing):
    client, _, _, _, _, base, _ = publishing
    doc = ready(publishing)
    first, other = doc['rows']
    data = dict(revision=doc['revision'], version=doc['version'], partial=True, rows=[first])
    first['visible']['pieceCount'] = 2.5
    response = client.patch(base, json=data)
    assert response.status_code == 422 and 'pieceCount' in response.text
    first['visible']['pieceCount'] = 2
    first['visible']['assembledProductHeight'] = {'measure': 12.345, 'unit':'in'}
    first['orderable'].update(price=19.999, msrp=39.9999)
    response = client.patch(base, json=data)
    assert response.status_code == 200, response.text
    saved = client.get(base).json()['rows']
    assert saved[0]['visible']['pieceCount'] == 2 and saved[1] == other
    assert saved[0]['visible']['assembledProductHeight']['measure'] == 12.35
    assert saved[0]['orderable']['price'] == 19.99
    assert saved[0]['orderable']['msrp'] == 39.99


def test_manual_stock_can_override_source_zero_without_masking_identity_or_price_errors():
    from catalog.walmart_publishing import source_issues
    item=dict(source='Amazon',errors=['child：库存缺失或不符合 0 / 10 规则，执行前需核验'],observed_at=datetime.now(timezone.utc).isoformat())
    variant=dict(sku='child',stock='0',price='20')
    assert source_issues(item,variant)
    assert source_issues(item,variant,target_stock=6)==[]
    assert source_issues(item,variant,target_stock=0)==[]
    item['errors'].append('供应商 SKU 与价格、库存或详情来源不一致，请重新同步')
    errors=source_issues(item,variant | {'price':None},target_stock=6)
    assert any('SKU' in e for e in errors) and any('售价' in e for e in errors)



def test_refresh_source_preserves_manual_stock_and_clearing_restores_default(publishing):
    c,_,_,_,_,base,_=publishing
    doc=ready(publishing,target_stock=23)
    refreshed=c.post(base+'/refresh-source',json={'revision':doc['revision']})
    assert refreshed.status_code==200,refreshed.text
    doc=refreshed.json()
    assert all(row['target_stock']==23 for row in doc['rows'])
    for row in doc['rows']:row['target_stock']=None
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
    assert saved.status_code==200,saved.text
    assert all('target_stock' not in row for row in saved.json()['rows'])


def test_editing_updates_missing_fields_without_remote_calls_or_submission_authority(publishing):
    c,_,_,_,_,base,remote=publishing
    doc=ready(publishing)
    official=copy.deepcopy(doc)
    sku,other=[r['platform_sku'] for r in doc['rows']]
    def save(doc):
        count=len(remote.calls)
        response=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
        assert response.status_code==200,response.text
        assert len(remote.calls)==count
        return response.json()
    doc['rows'][0]['orderable'].pop('ShippingWeight',None)
    doc['rows'][0]['visible'].pop('assembledProductHeight',None)
    doc=save(doc)
    errors=doc['validation']['rows'][sku]['errors']
    assert any('ShippingWeight' in e['path'] for e in errors)
    assert any('assembledProductHeight' in e['path'] for e in errors)
    assert doc['validation']['advisory'] and not doc['validation']['current']
    assert not doc['validation'].get('id')
    assert not doc['validation']['rows'][other]['errors']
    doc['rows'][0]['orderable']['ShippingWeight']=5
    doc=save(doc)
    errors=doc['validation']['rows'][sku]['errors']
    assert not any('ShippingWeight' in e['path'] for e in errors)
    assert any('assembledProductHeight' in e['path'] for e in errors)
    assert c.get(base).json()['validation']['rows']==doc['validation']['rows']
    # A nonempty but invalid nested value must retain its error.
    doc['rows'][0]['visible']['assembledProductHeight']={'measure':-1,'unit':'in'}
    doc=save(doc)
    assert any('assembledProductHeight' in e['path'] for e in doc['validation']['rows'][sku]['errors'])
    doc['rows'][0]['visible']['assembledProductHeight']={'measure':20,'unit':'in'}
    doc=save(doc)
    assert doc['validation']['rows'][sku]['errors']==[]
    assert not doc['validation']['current']
    assert c.post(base+'/submit',json=submission(official,revision=doc['revision'])).status_code==409
    # Clearing a field adds its warning again, without manual Validate.
    doc['rows'][0]['orderable'].pop('ShippingWeight')
    doc=save(doc)
    assert any('ShippingWeight' in e['path'] for e in doc['validation']['rows'][sku]['errors'])


def test_one_sku_edit_logs_only_changed_pair_and_checks_codes_across_batch(publishing, monkeypatch):
    import catalog.walmart_listing_schema as schema_module
    c,catalog,_,_,batch,base,_ = publishing
    doc = ready(publishing)
    first, second = doc['rows']
    before = copy.deepcopy(first)
    first['identification'] = second['identification'].copy()
    first['visible']['shortDescription'] = 'Solid wood chair. ' * 1100
    compiled = []
    original = schema_module.precise_validator
    def count(schema, **kwargs):
        if 'MPItem' in schema.get('properties', {}):
            compiled.append(schema)
        return original(schema, **kwargs)
    monkeypatch.setattr(schema_module, 'precise_validator', count)
    response=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')},headers={'Accept-Encoding':'gzip'})
    assert response.status_code == 200, response.text
    assert response.headers.get('content-encoding') == 'gzip'
    saved = response.json()
    assert len(compiled) == 1
    for row in saved['rows']:
        assert any('同一真实编码' in issue['message']
                   for issue in saved['validation']['rows'][row['platform_sku']]['errors'])
    with catalog.connect() as db:
        events = db.execute("SELECT details_json FROM walmart_listing_events WHERE batch_id=? AND action='edit'",
                            (batch['id'],)).fetchall()
    change = next(e for e in map(lambda r: json.loads(r[0]), events) if e['revision'] == saved['revision'])
    assert change['before'] == [before]
    assert change['after'] == [saved['rows'][0]]


def test_saved_draft_can_be_reviewed_after_catalog_refresh(publishing):
    c,catalog,fake,settings,_,base,remote=publishing
    doc=ready(publishing)
    fake.prices[0]['price']='71'
    sync_page(catalog,settings,1,client=fake)
    doc['rows'][0]['orderable']['ShippingWeight']=5
    response=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
    assert response.status_code==200,response.text
    value=response.json()['validation']
    assert value['rows']==doc['validation']['rows']
    assert 'refresh_error' not in value and not value['current']
    checked=c.post(base+'/validate',json={'revision':response.json()['revision']}).json()
    assert checked['validation']['current'] and checked['validation']['valid_count']==2
    assert checked['rows'][0]['orderable']['price']==doc['rows'][0]['orderable']['price']


def test_source_stock_errors_belong_to_own_variant():
    from catalog.walmart_publishing import source_issues
    item={'source':'Amazon_CA','observed_at':datetime.now(timezone.utc).isoformat(),
          'errors':['A：库存缺失或不符合 0 / 10 规则，执行前需核验','B：库存缺失或不符合 0 / 10 规则，执行前需核验'],
          'variants':[{'sku':'A'},{'sku':'B'}]}
    errors=source_issues(item,{'sku':'A','price':'10','stock':None})
    assert any(e.startswith('A：') for e in errors)
    assert not any(e.startswith('B：') for e in errors)
    assert source_issues(item,{'sku':'A','price':'10','stock':None},target_stock=5)==[]


def test_edit_feedback_checks_conditional_fields_and_defers_exemption_lookup(publishing):
    c,_,_,_,_,base,remote=publishing
    doc=ready(publishing)
    sku=doc['rows'][0]['platform_sku']
    doc['rows'][0]['visible']['isProp65WarningRequired']='Yes'
    doc['rows'][0]['identification']={'mode':'exemption','type':'UPC','value':'','submission_id':'approved-1'}
    calls=len(remote.calls)
    response=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
    assert response.status_code==200,response.text
    assert len(remote.calls)==calls
    issues=response.json()['validation']['rows'][sku]['errors']
    assert any('prop65WarningText' in i['path'] for i in issues)
    assert any('豁免授权需在最终校验' in i['message'] for i in issues)
    assert not response.json()['validation'].get('id')


def test_selected_validation_does_not_check_unselected_sku_or_lose_its_hints(publishing):
    c,_,_,_,_,base,remote=publishing
    doc=ready(publishing)
    selected,other=[r['platform_sku'] for r in doc['rows']]
    doc['rows'][1]['orderable'].pop('ShippingWeight')
    doc['rows'][1]['identification']={'mode':'exemption','type':'UPC','value':'','submission_id':'not-approved'}
    response=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
    doc=response.json();unchosen=copy.deepcopy(doc['rows'][1])
    before=len(remote.calls)
    response=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[selected]})
    assert response.status_code==200,response.text
    result=response.json();report=result['validation']
    assert report['checked_skus']==[selected] and report['valid_count']==1
    assert report['rows'][selected]['valid'] and report['current']
    assert not report['rows'][other]['valid'] and report['rows'][other]['diagnostic_only']
    assert report['rows'][other]['errors']
    assert result['rows'][1]==unchosen
    assert not any('/gtin-exemption' in r.url.path for r in remote.calls[before:])
    # The unselected SKU cannot borrow the selected SKU's validation pass.
    response=c.post(base+'/submit',json=submission(result,skus=[other]))
    assert response.status_code==409 and not remote.posts


def test_selected_validation_accumulates_only_current_revision_results(publishing):
    c,_,_,_,_,base,_=publishing
    doc=ready(publishing)
    first,second=[r['platform_sku'] for r in doc['rows']]
    doc['rows'][0]['orderable']['ShippingWeight']=12
    doc=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    one=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[first]}).json()
    assert one['validation']['valid_count']==1
    two=c.post(base+'/validate',json={'revision':one['revision'],'skus':[second]}).json()
    assert two['validation']['valid_count']==2
    assert all(r['valid'] for r in two['validation']['rows'].values())
    two['rows'][1]['orderable']['ShippingWeight']=13
    changed=c.patch(base,json={k:two[k] for k in ('revision','version','rows')}).json()
    three=c.post(base+'/validate',json={'revision':changed['revision'],'skus':[second]}).json()
    assert three['validation']['valid_count']==1 and not three['validation']['rows'][first]['valid']


def test_batch_progress_uses_current_draft_and_checked_skus(publishing):
    """同一批次列表随正式校验、局部复核和店铺变更更新，不计入编辑提示。"""
    client, catalog, _, _, batch, base, _ = publishing
    bid = batch['id']

    def progress():
        response = client.get('/api/prelisting/generation-progress', params={'ids':bid, 'include_checks':'true'})
        assert response.status_code == 200, response.text
        return response.json()[bid]

    doc = ready(publishing)
    initial = progress()
    assert initial == dict(products=len({r['listing_id'] for r in doc['rows']}), skus=2,
                           checked=2, passed=2, validation='current', generation=None)
    doc['rows'][0]['orderable'].pop('ShippingWeight')
    doc = client.patch(base, json={k:doc[k] for k in ('revision','version','rows')}).json()
    assert progress() == initial | dict(checked=0, passed=0, validation='pending')
    for index, passed in ((1,1),(0,1)):
        response = client.post(base+'/validate', json={'revision':doc['revision'], 'skus':[doc['rows'][index]['platform_sku']]})
        assert response.status_code == 200
        assert progress() == initial | dict(checked=2-index, passed=passed)
    with catalog.connect() as db:
        db.execute('UPDATE walmart_accounts SET revision=revision+1 WHERE store_id=?', (batch['preview']['store']['id'],))
    assert progress() == initial | dict(checked=0, passed=0, validation='stale')


# 校验选择须拒绝空集、非本批或重复 SKU。
@pytest.mark.parametrize('selection',[[],['NOT-IN-BATCH'],'duplicate'])
def test_selected_validation_rejects_empty_foreign_or_duplicate_skus(publishing,selection):
    c,_,_,_,_,base,remote=publishing
    doc=ready(publishing)
    skus=[doc['rows'][0]['platform_sku']]*2 if selection=='duplicate' else selection
    response=c.post(base+'/validate',json={'revision':doc['revision'],'skus':skus})
    assert response.status_code==422,response.text
    assert not remote.posts


def test_processing_sku_allows_local_validation_but_not_duplicate_feed(publishing):
    doc=ready(publishing)
    send(publishing,doc)
    c,_,_,_,_,base,_=publishing
    response=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[doc['rows'][0]['platform_sku']]})
    assert response.status_code==200, response.text
    checked=response.json()
    sku=doc['rows'][0]['platform_sku']
    assert checked['validation']['current'] and checked['validation']['rows'][sku]['valid']
    assert c.post(base+'/submit',json=submission(checked,skus=[sku])).status_code==409
    assert len(publishing[-1].posts)==1


@pytest.mark.parametrize('legacy', [False, True])
def test_first_feed_does_not_cancel_remaining_validated_sku(publishing, legacy):
    c,catalog,_,_,batch,base,remote=publishing
    doc=ready(publishing)
    first,second=[r['platform_sku'] for r in doc['rows']]
    if legacy:
        with catalog.connect() as db:
            report=json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents WHERE batch_id=?',
                                         (batch['id'],)).fetchone()[0])
            report.pop('feedback_by_sku')
            db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',
                       (json.dumps(report),batch['id']))
    send(publishing,doc,skus=[first])
    current=c.get(base).json()
    assert current['validation']['current'] and current['validation']['valid_count']==1
    assert current['validation']['rows'][second]['valid']
    assert not current['validation']['rows'][first]['valid']
    assert c.post(base+'/submit',json=submission(doc,skus=[first])).status_code==409
    receipt=send(publishing,doc,skus=[second])
    assert receipt['skus']==[second] and receipt['state'] in ('queued','processing')


def test_batch_list_reads_saved_json_with_nul_in_product_copy(publishing):
    """正文含空字符的旧批次仍可列出、搜索和读取 SKU 进度；读取不改写已保存的文案。"""
    c, catalog, _, _, batch, base, _ = publishing
    bid = batch['id']
    message = 'addition to your living space.' + chr(0) * 2 + r'literal \u0000'
    with catalog.connect() as db:
        rows = json.loads(db.execute('SELECT rows_json FROM walmart_listing_documents WHERE batch_id=?', (bid,)).fetchone()[0])
        rows[0]['visible']['shortDescription'] = message
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?', (encoded(rows), bid))
        preview = json.loads(db.execute('SELECT preview_json FROM prelisting_batches WHERE id=?', (bid,)).fetchone()[0])
        preview['items'][0]['title'] = message
        db.execute('UPDATE prelisting_batches SET preview_json=? WHERE id=?', (encoded(preview), bid))
    for filters in ({}, {'store_id':preview['store']['id']}, {'q':rows[0]['platform_sku']}, {'q':'living space'}):
        result = c.get('/api/prelisting/batches', params=filters)
        assert result.status_code == 200, result.text
        item = next(item for item in result.json()['items'] if item['id'] == bid)
        assert item['unsubmitted_count'] == len(rows)
    summary = c.get('/api/prelisting/generation-progress', params={'ids':bid,'include_checks':'true'})
    assert summary.status_code == 200 and summary.json()[bid]['skus'] == len(rows)
    assert c.get(base).json()['rows'][0]['visible']['shortDescription'] == message
    if catalog.postgres:
        from catalog.database import stored_jsonb
        # 正文的 NUL、连续 NUL 与普通文字反斜杠按 JSON 转义边界区分。
        texts = [message, chr(92) + chr(0), r'\u0000', r'\\u0000', '']
        with catalog.connect() as db:
            result = db.execute(f"SELECT ({stored_jsonb('body')})->>'text' FROM (SELECT ?::text AS body) s",
                                (encoded({'text': '|'.join(texts)}),)).fetchone()
            assert result[0] == '|'.join(texts).replace(chr(0), '�')


@pytest.mark.parametrize('existing,quantity', [(None, 27), (0, 7), (12, 0)])
def test_fill_missing_stock_from_review(publishing, existing, quantity):
    """历史批次补库存后可复核，保留手填值及其他错误，旧审核不能重放。"""
    c, catalog, _, _, b, base, remote = publishing
    doc = ready(publishing)
    bid = b['id']
    with catalog.connect() as db:
        basis = doc['basis']
        for item in basis['items']:
            for variant in item['variants']:
                variant['stock'] = None
        rows = doc['rows']
        if existing is not None:
            rows[1]['target_stock'] = existing
        rows[0]['orderable'].pop('ShippingWeight')
        db.execute("UPDATE walmart_listing_documents SET basis_json=?,rows_json=?,validation_json='{}',revision=revision+1 WHERE batch_id=?",
                   (encoded(basis), encoded(rows), bid))
    checked = c.post(base+'/validate', json={'revision':doc['revision']+1}).json()
    n = 2 if existing is None else 1
    assert checked['validation']['missing_stock_count'] == n
    payload = dict(revision=checked['revision'], validation_id=checked['validation']['id'], quantity=quantity)
    endpoint = base+'/fill-missing-stock'
    for invalid in (-1, 0.5, True, 1000000000):
        assert c.post(endpoint, json=payload | {'quantity':invalid}).status_code == 422
    assert c.post(endpoint, json=payload | {'validation_id':'0'*32}).status_code == 409
    saved = c.post(endpoint, json=payload)
    assert saved.status_code == 200 and saved.json()['updated'] == n
    assert c.post(endpoint, json=payload).status_code == 409
    final = c.post(base+'/validate', json={'revision':saved.json()['revision']}).json()
    assert [r['target_stock'] for r in final['rows']] == [quantity, quantity if existing is None else existing]
    assert final['validation']['missing_stock_count'] == 0
    diagnostics = final['validation']['rows']
    assert all(e['path'] != 'target_stock' for r in diagnostics.values() for e in r['errors'])
    assert not diagnostics[rows[0]['platform_sku']]['valid'] and not remote.posts


@pytest.mark.parametrize('previous_state', ['queued', 'sending', 'processing', 'published'])
def test_new_batch_updates_same_store_skus_and_latest_claim(publishing, previous_state):
    from catalog.listing_submit_queue import tick
    import time
    c, catalog, fake, settings, first_batch, base, remote = publishing
    first_doc = ready(publishing)
    first = send(publishing, first_doc)
    skus = [r['platform_sku'] for r in first_doc['rows']]
    with catalog.connect() as db:
        outcomes = {sku: dict(status=previous_state, errors=[]) for sku in skus}
        db.execute('UPDATE walmart_listing_attempts SET state=?,results_json=? WHERE id=?',
                   (previous_state, encoded(outcomes), first['id']))
        db.execute('UPDATE walmart_submit_queue SET blocked_until=?', (int(time.time()) + 900,))
    second_batch, _ = create(c, plan(c) | {'multiplier': '1.3'})
    second_base = f"/api/prelisting/batches/{second_batch['id']}/walmart"
    assert c.post(second_base+'/prepare').status_code == 200
    env = c, catalog, fake, settings, second_batch, second_base, remote
    second_doc = ready(env)
    assert [r['platform_sku'] for r in second_doc['rows']] == skus
    request = submission(second_doc)
    response = c.post(second_base+'/submit', json=request)
    assert response.status_code == 200, response.text
    second = response.json()
    assert second['state'] == 'queued'
    assert c.post(second_base+'/submit', json=request).json()['id'] == second['id']
    with catalog.connect() as db:
        claims = db.execute('SELECT batch_id,attempt_id FROM walmart_listing_claims').fetchall()
        assert all(r['batch_id']==second_batch['id'] and r['attempt_id']==second['id'] for r in claims)
        # Complete the preceding send and expire the normal store cooldown.
        db.execute("UPDATE walmart_listing_attempts SET state='processing' WHERE id=?", (first['id'],))
        db.execute('UPDATE walmart_submit_queue SET blocked_until=0')
    tick(c.app)
    assert len(remote.posts) == 2
    new_rows = remote.feeds['feed-2']['MPItem']
    assert [row['Orderable']['sku'] for row in new_rows] == skus
    assert new_rows[0]['Orderable']['price'] != remote.feeds['feed-1']['MPItem'][0]['Orderable']['price']
    remote.stock.clear()
    response = c.post(base+f"/attempts/{first['id']}/refresh")
    assert response.status_code == 200, response.text
    assert not remote.stock  # Old batch result cannot reapply its inventory.


@pytest.mark.parametrize('concurrent_action', ['edit', 'validate'])
def test_edit_feedback_does_not_block_or_replace_newer_state(publishing, monkeypatch, concurrent_action):
    from catalog import walmart_publishing as wp
    from catalog.database import write_lock

    c,catalog,_,_,b,base,_=publishing
    if not catalog.postgres:
        pytest.skip('requires PostgreSQL MVCC while the preview snapshot is open')
    doc=ready(publishing)
    revision=doc['revision']+1
    doc['rows'][0]['target_stock']=0
    doc['rows'][0]['orderable']['ShippingWeight']=5
    entered, release=threading.Event(), threading.Event()
    original=wp.check_rows

    def slow_preview(db, draft, *args, **kwargs):
        if kwargs.get('preview') and draft['revision']==revision:
            entered.set()
            assert release.wait(10)
        return original(db, draft, *args, **kwargs)

    monkeypatch.setattr(wp,'check_rows',slow_preview)
    with ThreadPoolExecutor(2) as pool:
        save=pool.submit(c.patch,base,json={k:doc[k] for k in ('revision','version','rows')})
        try:
            assert entered.wait(5), 'save did not reach post-commit preview'
            # The preview still reads from an open snapshot, but holds no catalog
            # or batch write lock. Even legacy global writers can enter.
            with catalog.connect() as db:
                db.execute("SET LOCAL lock_timeout='500ms'")
                write_lock(db)
                committed=wp.document(db,b['id'])
                assert committed['revision']==revision
                assert json.loads(committed['rows_json'])[0]['target_stock']==0
            if concurrent_action=='validate':
                latest=pool.submit(c.post,base+'/validate',json={'revision':revision}).result(5)
                assert latest.status_code==200,latest.text
                assert latest.json()['validation']['current']
            else:
                update=c.get(base).json()
                update['rows'][0]['target_stock']=24
                latest=pool.submit(c.patch,base,json={k:update[k] for k in ('revision','version','rows')}).result(5)
                assert latest.status_code==200,latest.text
                assert latest.json()['validation']['revision']==revision+1
        finally:
            release.set()
        response=save.result(5)
    current=c.get(base).json()
    assert current['validation']==latest.json()['validation']
    if concurrent_action=='validate':
        assert response.status_code==200,response.text
        assert response.json()['validation']['id']==current['validation']['id']
    else:
        assert response.status_code==409,response.text
        assert current['rows'][0]['target_stock']==24

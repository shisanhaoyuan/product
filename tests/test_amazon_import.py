import io
import json
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from catalog.app import create_app
from catalog.amazon_import import parse_inputs, run_fallback
from catalog.amazon_import_sheet import parse_sheet
from test_auth import team, login
from test_source_capture import page, verified_offer as offer

BASE='/api/integrations/amazon-collector'
A='B000000000'
B='B000000001'


@pytest.fixture
def local_import(tmp_path,monkeypatch):
    monkeypatch.delenv('CATALOG_AUTH_ENABLED',raising=False)
    monkeypatch.setattr('catalog.source_images.collect_amazon_images',lambda *a:dict(state='complete',images=[],saved=[],message='无图片'))
    app=create_app(tmp_path/'collector.db')
    return TestClient(app),app.state.catalog


def new(client,text=A):
    result=client.post(BASE+'/jobs',json=dict(text=text,include_variants=True,request_id=str(uuid.uuid4())))
    assert result.status_code==200,result.text
    return result.json()['id']


def action(client,jid,name,body=None):
    result=client.post(f'{BASE}/jobs/{jid}/{name}',json=body)
    assert result.status_code==200,result.text
    return result.json()


def html(asin=A,children=None,price='37.99',color='Brown'):
    return page(asin,offer(price=price)) + '<h1 id="productTitle">Bed '+asin+'</h1>' + '<div id="jiwu-attributes">'+json.dumps({'color name':color})+'</div>'+ '<div id="jiwu-variants">'+json.dumps(children or [])+'</div>'


def save(client,jid,task,children=None,price='37.99'):
    return action(client,jid,'page',dict(**task,source_url='https://www.amazon.com/dp/'+task['asin'],html=html(task['asin'],children,price)))


def test_input_domains_and_dedup():
    assert parse_inputs(A+'\nhttps://www.amazon.com/title/dp/'+A+'?th=1\nhttps://amazon.com/gp/product/'+B)==[A,B]
    for url in ['https://evil.test/dp/'+A,'https://www.amazon.com@evil.test/dp/'+A,'file:///dp/'+A,'https://www.amazon.ca/dp/'+A]:
        with pytest.raises(HTTPException):parse_inputs(url)


def test_variants_atomic_import_idempotence_and_independent_prices(local_import):
    client,catalog=local_import
    jid=new(client,A+'\n'+B)
    task=action(client,jid,'claim')['task']
    job=save(client,jid,task,[A,B])
    assert len(job['items'])==2  # child input rehomed into this family
    child=action(client,jid,'claim')['task']
    assert child['root_asin']==A and child['asin']==B
    save(client,jid,child,price='41.99')
    assert action(client,jid,'claim')['task'] is None
    result=action(client,jid,'finish')['result']
    assert result['created']==1
    stored=catalog.get(result['listing_ids'][0])
    assert {v['asin']:v['price'] for v in stored['variants']}=={A:'37.99',B:'41.99'}
    assert stored['variants'][0]['attributes']['color name']=='Brown'
    assert stored['stock'] == '10' and stored['source_facts']['selected_price'] == 44.99
    assert action(client,jid,'finish')['result']==result
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0]==2
        assert db.execute('SELECT COUNT(*) FROM listings').fetchone()[0]==1
    next_job=new(client,B)
    assert action(client,next_job,'claim')['task']['asin']==A


def test_cancelled_token_and_wrong_asin_never_save(local_import):
    client,_=local_import;jid=new(client);task=action(client,jid,'claim')['task']
    wrong=dict(**task,source_url='https://www.amazon.com/dp/'+B,html=html(B))
    assert client.post(f'{BASE}/jobs/{jid}/page',json=wrong).status_code==422
    action(client,jid,'pause')
    assert client.post(f'{BASE}/jobs/{jid}/page',json=dict(**task,source_url='https://www.amazon.com/dp/'+A,html=html())).status_code==409
    assert action(client,jid,'claim')['task']['token']!=task['token']


def test_stale_capture_does_not_overwrite_newer_job(local_import):
    client,catalog=local_import
    old=new(client);save(client,old,action(client,old,'claim')['task'],price='30.00')
    newer=new(client);save(client,newer,action(client,newer,'claim')['task'],price='40.00')
    result=action(client,newer,'finish')['result'];lid=result['listing_ids'][0]
    stale=action(client,old,'finish')['result']
    assert stale['stale_roots']==[A] and not stale['listing_ids']
    assert catalog.get(lid)['price']=='40.00'
    with catalog.connect() as db:assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0]==1


def test_import_preserves_manual_edits_and_missing_child(local_import):
    client,catalog=local_import
    jid=new(client);save(client,jid,action(client,jid,'claim')['task'],[A,B]);save(client,jid,action(client,jid,'claim')['task'])
    lid=action(client,jid,'finish')['result']['listing_ids'][0]
    current=catalog.get(lid)
    response=client.patch(f'/api/products/{lid}/edits',json=dict(expected_revision=current['local_edit']['revision'],field='copy.title',value='Human title'))
    assert response.status_code==200,response.text
    jid=new(client);save(client,jid,action(client,jid,'claim')['task'],[A,B],price='40.00')
    action(client,jid,'finish')
    current=catalog.get(lid)
    assert current['copy']['title']=='Human title' and len(current['variants'])==2
    assert current['variants'][1]['price']=='37.99'


def test_transaction_rolls_back_if_capture_save_fails(local_import,monkeypatch):
    client,catalog=local_import;jid=new(client);save(client,jid,action(client,jid,'claim')['task'])
    def fail(*a,**k):raise RuntimeError('simulated save failure')
    monkeypatch.setattr('catalog.amazon_import.save_capture',fail)
    with pytest.raises(RuntimeError):action(client,jid,'finish')
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM listings').fetchone()[0]==0
        assert db.execute('SELECT state FROM amazon_import_jobs WHERE id=?',(jid,)).fetchone()[0]=='collecting'


def test_server_fallback_race_with_success_and_pause(local_import,monkeypatch):
    client,catalog=local_import
    monkeypatch.setattr('catalog.amazon_browser.configured',lambda:True)
    jid=new(client);task=action(client,jid,'claim')['task']
    action(client,jid,'fallback',task)
    monkeypatch.setattr('catalog.amazon_browser.fetch_page',lambda asin:html(asin))
    assert run_fallback(catalog)
    assert save(client,jid,task)['items'][0]['state']=='done'
    assert not run_fallback(catalog)
    second=new(client);task=action(client,second,'claim')['task'];action(client,second,'fallback',task)
    def during(asin):
        action(client,second,'pause')
        return html(asin)
    monkeypatch.setattr('catalog.amazon_browser.fetch_page',during)
    assert run_fallback(catalog)
    job=client.get(f'{BASE}/jobs/{second}').json()
    assert job['state']=='paused' and job['items'][0]['state']=='pending'


def test_owner_viewer_and_csrf(team):
    editor,_=login(team,'editor');admin,_=login(team);viewer,_=login(team,'viewer')
    jid=new(editor)
    assert admin.get(f'{BASE}/jobs/{jid}').status_code==404
    assert admin.post(f'{BASE}/jobs/{jid}/claim').status_code==404
    assert viewer.post(BASE+'/jobs',json=dict(text=A,include_variants=True,request_id=str(uuid.uuid4()))).status_code==403
    assert editor.post(f'{BASE}/jobs/{jid}/claim',headers={'X-CSRF-Token':''}).status_code==403


def test_csv_and_excel_no_formula_execution():
    data=parse_sheet(('商品链接,备注\nhttps://www.amazon.com/dp/'+A+',a\n'+A+',duplicate\nhttps://evil.test/,bad\n').encode(),'links.csv')
    assert data['asins']==[A] and data['duplicate']==1 and data['invalid']==1
    from openpyxl import Workbook
    wb=Workbook();ws=wb.active;ws.append(['ASIN']);ws.append([A]);ws.append(['=HYPERLINK("https://example.com")']);ws.append([B]);buf=io.BytesIO();wb.save(buf)
    data=parse_sheet(buf.getvalue(),'links.xlsx')
    assert data['asins']==[A,B] and data['invalid']==1
    with pytest.raises(HTTPException):parse_sheet(buf.getvalue(),'links.xls')


def test_wrong_zip_and_identity_not_imported(local_import):
    client,_=local_import;jid=new(client);task=action(client,jid,'claim')['task']
    for value in [html().replace('10001','90001'), html(B), html().replace('id="productTitle"','id="otherTitle"')]:
        response=client.post(f'{BASE}/jobs/{jid}/page',json=dict(**task,source_url='https://www.amazon.com/dp/'+A,html=value))
        assert response.status_code==422,response.text


def test_child_discovers_extra_combination_and_rejects_wrong_family(local_import):
    client,_=local_import;jid=new(client)
    task=action(client,jid,'claim')['task']
    markup=html(A,[A,B])+'<div id="jiwu-variant-evidence">'+json.dumps(dict(current_asin=A,parent_asins=['B111111111']))+'</div>'
    action(client,jid,'page',dict(**task,source_url='https://www.amazon.com/dp/'+A,html=markup))
    task=action(client,jid,'claim')['task']
    wrong=html(B)+'<div id="jiwu-variant-evidence">'+json.dumps(dict(current_asin=B,parent_asins=['B222222222']))+'</div>'
    response=client.post(f'{BASE}/jobs/{jid}/page',json=dict(**task,source_url='https://www.amazon.com/dp/'+B,html=wrong))
    assert response.status_code==422
    job=save(client,jid,task,[A,B,'B000000002'])
    assert len(job['items'])==3


def test_create_request_id_and_single_active_browser(local_import):
    client,_=local_import
    body=dict(text=A,include_variants=True,request_id=str(uuid.uuid4()))
    first=client.post(BASE+'/jobs',json=body).json()
    assert client.post(BASE+'/jobs',json=body).json()==first
    assert client.post(BASE+'/jobs',json=body|{'text':B}).status_code==409
    action(client,first['id'],'claim')
    second=new(client,B)
    assert client.post(f'{BASE}/jobs/{second}/claim').status_code==409


def test_large_spreadsheet_upload_over_old_limit_and_150mb_boundary(local_import,tmp_path):
    import zipfile
    from openpyxl import Workbook
    from catalog.amazon_import_sheet import MAX_FILE
    wb=Workbook();wb.active.append(['ASIN']);wb.active.append([A]);buf=io.BytesIO();wb.save(buf)
    # A normal workbook with a large non-worksheet attachment must pass the old 8 MB boundary.
    with zipfile.ZipFile(buf,'a',compression=zipfile.ZIP_STORED) as archive:
        archive.writestr('attachment.bin',b'0'*(21*1024*1024))
    client,_=local_import
    response=client.post(BASE+'/spreadsheet?filename=large.xlsx',content=buf.getvalue(),headers={'Content-Type':'application/octet-stream'})
    assert response.status_code==200,response.text
    assert response.json()['asins']==[A]
    assert MAX_FILE==150*1024*1024
    assert client.post(BASE+'/spreadsheet?filename=large.xlsx',content=b'x',headers={'Content-Length':str(MAX_FILE+1)}).status_code==413
    assert client.post('/api/imports',content=b'x',headers={'Content-Length':str(21*1024*1024)}).status_code==413
    # Sparse file checks the upper boundary without allocating 150 MB in memory.
    with (tmp_path/'oversize.xlsx').open('w+b') as stream:
        stream.truncate(MAX_FILE+1)
        with pytest.raises(HTTPException,match='150MB'):
            parse_sheet(stream,'oversize.xlsx')


def test_partial_image_cache_preserves_remaining_gallery(local_import,monkeypatch):
    client,catalog=local_import
    from catalog.amazon_import import verified_page
    first='https://m.media-amazon.com/images/I/first.jpg';second='https://m.media-amazon.com/images/I/second.jpg'
    cached='/api/products/images/assets/'+'a'*64
    monkeypatch.setattr('catalog.amazon_import.amazon_images',lambda *a:[first,second])
    monkeypatch.setattr('catalog.source_images.collect_amazon_images',lambda *a:dict(state='partial',images=[cached],saved=[{'source_url':first,'url':cached}],message='一张图片下载失败'))
    data=verified_page(catalog,A,A,html(),'https://www.amazon.com/dp/'+A,'browser')
    assert data['images']==[cached,second]
    assert '一张图片下载失败' in data['warnings']


@pytest.mark.parametrize('state',['pending','running','fallback_queued','paused','done'])
def test_cancel_discards_results_and_revokes_task(local_import,monkeypatch,state):
    client,catalog=local_import;jid=new(client);task=None
    if state!='pending':
        task=action(client,jid,'claim')['task']
        if state=='done':save(client,jid,task)
        elif state=='paused':action(client,jid,'pause')
        elif state=='fallback_queued':
            monkeypatch.setattr('catalog.amazon_browser.configured',lambda:True)
            action(client,jid,'fallback',task)
    cancelled=action(client,jid,'cancel')
    assert cancelled['state']=='cancelled'
    assert all(item['state']=='cancelled' for item in cancelled['items'])
    assert action(client,jid,'cancel')==cancelled
    assert action(client,jid,'claim')['task'] is None
    assert client.post(f'{BASE}/jobs/{jid}/finish').status_code==409
    action(client,jid,'pause')
    if task:
        late=dict(**task,source_url='https://www.amazon.com/dp/'+A,html=html())
        assert client.post(f'{BASE}/jobs/{jid}/page',json=late).status_code==409
    with catalog.connect() as db:
        row=db.execute('SELECT * FROM amazon_import_items WHERE job_id=?',(jid,)).fetchone()
        assert not row['token'] and row['lease_until']==0 and row['data_json']=='{}'
        assert db.execute('SELECT COUNT(*) FROM listings').fetchone()[0]==0
    new_id=new(client)
    assert action(client,new_id,'claim')['task']


def test_cancel_during_wraith_skips_parsing_and_late_save(local_import,monkeypatch):
    client,catalog=local_import
    monkeypatch.setattr('catalog.amazon_browser.configured',lambda:True)
    jid=new(client);task=action(client,jid,'claim')['task'];action(client,jid,'fallback',task)
    def fetching(asin):
        action(client,jid,'cancel')
        return html(asin)
    monkeypatch.setattr('catalog.amazon_browser.fetch_page',fetching)
    monkeypatch.setattr('catalog.amazon_import.verified_page',lambda *a:pytest.fail('Cancelled fallback must not parse/download'))
    assert run_fallback(catalog)
    job=client.get(f'{BASE}/jobs/{jid}').json()
    assert job['state']=='cancelled' and job['items'][0]['state']=='cancelled'


def test_cancel_completed_job_does_not_change_saved_product(local_import):
    client,catalog=local_import;jid=new(client);save(client,jid,action(client,jid,'claim')['task'])
    completed=action(client,jid,'finish');before=catalog.export()
    assert client.post(f'{BASE}/jobs/{jid}/cancel').status_code==409
    assert client.get(f'{BASE}/jobs/{jid}').json()==completed
    assert catalog.export()==before


def test_cancel_requires_owner_and_write_permission(team):
    editor,_=login(team,'editor');admin,_=login(team);viewer,_=login(team,'viewer')
    jid=new(editor)
    assert admin.post(f'{BASE}/jobs/{jid}/cancel').status_code==404
    assert viewer.post(f'{BASE}/jobs/{jid}/cancel').status_code==403
    assert editor.post(f'{BASE}/jobs/{jid}/cancel',headers={'X-CSRF-Token':''}).status_code==403
    assert action(editor,jid,'cancel')['state']=='cancelled'


def test_cancel_frees_unfinished_job_quota(local_import):
    client,_=local_import
    ids=[new(client) for _ in range(5)]
    body=dict(text=A,include_variants=True,request_id=str(uuid.uuid4()))
    assert client.post(BASE+'/jobs',json=body).status_code==429
    action(client,ids[0],'cancel')
    assert client.post(BASE+'/jobs',json=body).status_code==200


def ca_html(asin=A, children=None, price='57.99'):
    return html(asin, children, price).replace('10001', 'M5V 3L9').replace('$43.99', '$83.99').replace('$', 'CA$')


def import_market(client, market, price, children=None):
    response=client.post(BASE+'/jobs',json=dict(text=A,marketplace=market,include_variants=True,request_id=str(uuid.uuid4())))
    assert response.status_code==200,response.text
    jid=response.json()['id']
    for asin in (children or [A]):
        task=action(client,jid,'claim')['task']
        assert task['marketplace']==market and task['asin']==asin
        markup=ca_html(asin,children,price) if market=='CA' else html(asin,children,price)
        action(client,jid,'page',dict(**task,html=markup,source_url=f'https://www.amazon.{"ca" if market=="CA" else "com"}/dp/'+asin))
    return action(client,jid,'finish')['result']['listing_ids'][0]


def test_canada_same_asin_isolated_prices_families_context_and_filters(local_import):
    from decimal import Decimal
    from catalog.amazon_pricing import price_plan
    from catalog.walmart_markets import require_sources
    client,catalog=local_import
    us=import_market(client,'US','37.99',[A,B])
    ca=import_market(client,'CA','57.99',[A,B])
    assert us!=ca
    for lid,source,currency,price,postal in [(us,'Amazon','USD','37.99','10001'),(ca,'Amazon_CA','CAD','57.99','M5V 3L9')]:
        p=catalog.get(lid)
        assert p['source']==source and p['source_facts']['currency']==currency
        assert len(p['variants'])==2 and all(v['price']==price for v in p['variants'])
        context=client.get(f'/api/products/{lid}/source-capture/context').json()
        assert context['currency']==currency and context['postal_code']==postal
        result=client.get('/api/products',params={'source':source}).json()
        assert len(result['items'])==1 and result['items'][0]['id']==lid
        assert result['items'][0]['currency']==currency
        assert result['items'][0]['listing_count']==1
        assert len(result['items'][0]['listing_stores'])==1
        assert client.get('/api/products',params={'source':source,'listing_count_min':2}).json()['total']==0
        assert client.get('/api/stats',params={'source':source}).status_code==200
        with catalog.connect() as db:
            planned=price_plan(db,lid,p,p['variants'][0],Decimal('1.4'))
        assert not planned['error'],planned
        assert planned['price']==('90.99' if source=='Amazon_CA' else '62.99')
    assert client.get('/api/products',params={'deduplicate':True}).json()['total']==2
    assert client.get('/api/stats').json()['unique_counts']['all_products']==2
    require_sources([{'source':'Amazon_CA'}],'CA')
    with pytest.raises(HTTPException):require_sources([{'source':'Amazon_CA'}],'US')
    with pytest.raises(HTTPException):require_sources([{'source':'Amazon'}],'CA')
    # Refreshing CA changes neither the US prices nor its family identity.
    assert import_market(client,'CA','61.99',[A,B])==ca
    assert catalog.get(us)['price']=='37.99'


def test_canada_durable_market_rejects_forgery_wrong_host_and_zip(local_import):
    client,_=local_import
    body=dict(text=A,marketplace='CA',request_id=str(uuid.uuid4()))
    job=client.post(BASE+'/jobs',json=body).json()
    assert client.post(BASE+'/jobs',json=body|{'marketplace':'US'}).status_code==409
    task=action(client,job['id'],'claim')['task']
    base=dict(**task,html=ca_html(),source_url='https://www.amazon.ca/dp/'+A)
    for invalid in [base|{'marketplace':'US','source_url':'https://www.amazon.com/dp/'+A,'html':html()},base|{'html':html()}]:
        assert client.post(f'{BASE}/jobs/{job["id"]}/page',json=invalid).status_code==422
    action(client,job['id'],'page',base)


def test_canadian_currency_prefixes_and_foreign_quotes():
    from catalog.source_capture import amazon_source
    for prefix in ['CA$', 'C$', 'CDN$', '$', 'CAD $']:
        quote=amazon_source(ca_html().replace('CA$',prefix),A,'CA')
        assert quote['price']=='57.99' and quote['currency']=='CAD',quote
    for prefix in ['US$', 'USD $', 'AU$', 'EUR €']:
        quote=amazon_source(ca_html().replace('CA$',prefix),A,'CA')
        assert quote['price'] is None,quote


def test_canadian_sheet_links_are_market_scoped():
    assert parse_inputs('https://amazon.ca/dp/'+A,'CA')==[A]
    with pytest.raises(HTTPException):parse_inputs('https://amazon.com/dp/'+A,'CA')
    data=parse_sheet(('URL\nhttps://www.amazon.ca/dp/'+A+'\nhttps://www.amazon.com/dp/'+B).encode(),'links.csv','CA')
    assert data['asins']==[A] and data['invalid']==1


def test_canada_capture_and_fallback_use_ca_market(local_import,monkeypatch):
    client,catalog=local_import
    lid=import_market(client,'CA','57.99')
    calls=[]
    def fetch(asin,market):
        calls.append((asin,market))
        return ca_html(asin,price='60.99')
    monkeypatch.setattr('catalog.source_capture.fetch_amazon_page',fetch)
    monkeypatch.setattr('catalog.amazon_browser.configured',lambda:False)
    result=client.post(f'/api/products/{lid}/source-capture',json={'variant_sku':A,'background':True})
    assert result.status_code==200,result.text
    assert calls==[(A,'CA')] and result.json()['currency']=='CAD'
    wrong=client.post(f'/api/products/{lid}/source-capture/browser',json=dict(variant_sku=A,html=html(),source_url='https://www.amazon.com/dp/'+A))
    assert wrong.status_code==422,wrong.text
    monkeypatch.setattr('catalog.amazon_browser.configured',lambda:True)
    monkeypatch.setattr('catalog.amazon_browser.fetch_page',fetch)
    job=client.post(BASE+'/jobs',json=dict(text=A,marketplace='CA',request_id=str(uuid.uuid4()))).json()
    task=action(client,job['id'],'claim')['task'];action(client,job['id'],'fallback',task)
    assert run_fallback(catalog)
    assert calls==[(A,'CA'),(A,'CA')]
    assert action(client,job['id'],'finish')['result']['listing_ids']==[lid]


def test_two_devices_cannot_pause_or_finish_the_active_runner(local_import):
    client,catalog=local_import; jid=new(client,A+'\n'+B)
    one={'X-Collector-Runner':str(uuid.uuid4())}; two={'X-Collector-Runner':str(uuid.uuid4())}
    first=client.post(f'{BASE}/jobs/{jid}/claim',headers=one).json()
    assert first['task'] and first['job']['execution']['active']
    revision=first['job']['revision']
    for name in ('claim','pause','finish','heartbeat'):
        assert client.post(f'{BASE}/jobs/{jid}/{name}',headers=two).status_code==409
    # Legacy tabs had a catch-and-pause bug; they cannot interrupt a new runner.
    assert client.post(f'{BASE}/jobs/{jid}/pause').status_code==409
    viewed=client.get(f'{BASE}/jobs/{jid}').json()
    assert viewed['revision']==revision and viewed['items'][0]['state']=='running'
    heartbeat=client.post(f'{BASE}/jobs/{jid}/heartbeat',headers=one).json()
    assert heartbeat['revision']>revision
    assert client.post(f'{BASE}/jobs/{jid}/progress',json=first['task']|{'stage':'location'}).status_code==200
    assert '邮编' in client.get(f'{BASE}/jobs/{jid}').json()['items'][0]['message']
    save(client,jid,first['task'])
    # The gap between SKUs is still owned by the original device.
    assert client.post(f'{BASE}/jobs/{jid}/claim',headers=two).status_code==409
    assert client.post(f'{BASE}/jobs/{jid}/claim',headers=one).json()['task']['asin']==B
    assert client.post(f'{BASE}/jobs/{jid}/pause',headers=one).status_code==200
    assert client.post(f'{BASE}/jobs/{jid}/claim',headers=two).json()['task']['asin']==B


def test_runner_disconnect_reclaims_only_unfinished_items_and_rejects_late_results(local_import):
    client,catalog=local_import; jid=new(client,A+'\n'+B)
    one={'X-Collector-Runner':str(uuid.uuid4())}; two={'X-Collector-Runner':str(uuid.uuid4())}
    task=client.post(f'{BASE}/jobs/{jid}/claim',headers=one).json()['task'];save(client,jid,task)
    old=client.post(f'{BASE}/jobs/{jid}/claim',headers=one).json()['task']
    with catalog.connect() as db:db.execute('UPDATE amazon_import_execution SET lease_until=0 WHERE job_id=?',(jid,))
    assert not client.get(f'{BASE}/jobs/{jid}').json()['execution']['active']
    current=client.post(f'{BASE}/jobs/{jid}/claim',headers=two).json()
    assert current['task']['asin']==B and current['task']['token']!=old['token']
    assert current['job']['progress']['done']==1
    assert client.post(f'{BASE}/jobs/{jid}/page',json=old|{'html':html(B),'source_url':'https://www.amazon.com/dp/'+B}).status_code==409
    save(client,jid,current['task'])
    result=client.post(f'{BASE}/jobs/{jid}/finish',headers=two)
    assert result.status_code==200 and result.json()['state']=='complete'


def test_claim_is_atomic_across_devices(local_import):
    from concurrent.futures import ThreadPoolExecutor
    client,_=local_import;jid=new(client)
    def claim(_):
        return client.post(f'{BASE}/jobs/{jid}/claim',headers={'X-Collector-Runner':str(uuid.uuid4())}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim,range(2)))==[200,409]


def test_partial_quotes_still_import_and_keep_specific_warnings(local_import):
    client,catalog=local_import;jid=new(client);task=action(client,jid,'claim')['task']
    markup=html().replace('$37.99','').replace('$43.99','').replace('Garden Store','')
    job=action(client,jid,'page',task|{'html':markup,'source_url':'https://www.amazon.com/dp/'+A})
    assert job['progress']['done']==1 and job['progress']['needs_review']==1
    assert 'price' in job['items'][0]['missing_fields']
    finished=action(client,jid,'finish')
    stored=catalog.get(finished['result']['listing_ids'][0])
    assert stored['price'] is None
    assert any('商品价格' in i['message'] for i in stored['issues'])
    assert finished['state']=='complete'


def test_canada_unread_offer_list_keeps_location_and_continues_batch(local_import):
    client,catalog=local_import
    job=client.post(BASE+'/jobs',json=dict(text=A+'\n'+B,marketplace='CA',request_id=uuid.uuid4().hex)).json()
    jid=job['id']
    first=action(client,jid,'claim')['task']
    markup=page(A,'<a id="aod-ingress-link">See All Buying Options</a>')+'<h1 id="productTitle">Desk</h1>'
    body=first|dict(html=markup,source_url='https://www.amazon.ca/dp/'+A)
    wrong=client.post(f'{BASE}/jobs/{jid}/page',json=body)
    assert wrong.status_code==422 and '邮编' in wrong.json()['detail']
    saved=action(client,jid,'page',body|dict(html=markup.replace('New York 10001','Toronto M5V 3L9')))
    assert saved['state']=='collecting' and saved['items'][0]['needs_review']
    second=action(client,jid,'claim')['task']
    assert second['asin']==B
    action(client,jid,'page',second|dict(html=ca_html(B),source_url='https://www.amazon.ca/dp/'+B))
    finished=action(client,jid,'finish')
    assert finished['result']['created']==2
    listings=[catalog.get(lid) for lid in finished['result']['listing_ids']]
    desk=next(item for item in listings if item['asin']==A)
    assert desk['copy']['title']=='Desk' and desk['price'] is None
    assert desk['stock'] == desk['variants'][0]['stock'] == '0'


def test_unverified_reimport_keeps_previous_stock_and_reports_missing_evidence(local_import):
    client, catalog = local_import
    lid = import_market(client, 'US', '26.00')
    jid = new(client)
    task = action(client, jid, 'claim')['task']
    job = action(client, jid, 'page', task | dict(html=html().replace('In Stock', 'See all buying options'),
                                                 source_url='https://www.amazon.com/dp/'+A))
    assert 'stock' in job['items'][0]['missing_fields']
    action(client, jid, 'finish')
    product = catalog.get(lid)
    assert product['stock'] == product['variants'][0]['stock'] == '10'


def test_pause_reason_survives_reload_and_tracks_current_pause(local_import):
    client,catalog=local_import
    jid=new(client)
    headers={'X-Collector-Runner':uuid.uuid4().hex}
    url=f'{BASE}/jobs/{jid}'
    client.post(url+'/claim',headers=headers).raise_for_status()
    reason=A+' · 请更新集物采集插件'
    client.post(url+'/pause',headers=headers,json={'reason':reason}).raise_for_status()
    assert client.get(BASE).json()['jobs'][0]['pause_reason']==reason
    resumed=client.post(url+'/claim',headers=headers).json()
    assert resumed['task']['asin']==A and resumed['job']['pause_reason'] is None
    with catalog.connect() as db:
        db.execute('UPDATE amazon_import_execution SET lease_until=0 WHERE job_id=?',(jid,))
    expired=client.post(url+'/pause',headers=headers,json={'reason':'手动暂停'}).json()
    assert '未续约' in expired['pause_reason']
    assert expired['items'][0]['state']=='pending' and not expired['execution']['active']

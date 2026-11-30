import hashlib
import io
import json

import httpx
import pytest
from PIL import Image

from catalog.listing_media_diagnostics import probe
from test_walmart_publishing import publishing, ready, send, warehouse, settings, vault


def picture(color='red'):
    output=io.BytesIO()
    Image.new('RGB',(800,1000),color).save(output,format='PNG')
    return output.getvalue()


@pytest.fixture
def public_host(monkeypatch):
    monkeypatch.setenv('CATALOG_PUBLIC_ORIGIN','https://catalog.example.test')
    monkeypatch.setattr('catalog.listing_media_diagnostics.socket.getaddrinfo',
                        lambda *a,**k:[(2,1,6,'',('8.8.8.8',443))])


def public_url(data):
    return 'https://catalog.example.test/api/listing-media/'+hashlib.sha256(data).hexdigest()+'/'+('a'*64)


@pytest.mark.parametrize('head,get,mime,message',[
    (405,200,'image/png','HEAD 探测失败'),
    (200,404,'image/png','404'),
    (200,403,'image/png','403'),
    (200,503,'image/png','503'),
    (200,200,'text/html','不是图片'),
    (302,302,'text/html','302'),
])
def test_probe_distinguishes_public_download_failure(public_host,head,get,mime,message):
    data=picture();calls=[]
    def handler(request):
        calls.append(request)
        assert 'cookie' not in request.headers and 'authorization' not in request.headers
        return httpx.Response(head if request.method=='HEAD' else get, content=data,
                              headers={'Content-Type':mime,'Location':'http://127.0.0.1/private'})
    result=probe(public_url(data),httpx.MockTransport(handler))
    assert not result['ok'] and message in result['message']
    assert len(calls)==2  # Never follow a redirect to login or a private target.


def test_probe_checks_downloaded_bytes_and_certificate(public_host):
    data=picture();url=public_url(data)
    valid=httpx.MockTransport(lambda req:httpx.Response(200,content=data,headers={'Content-Type':'image/png'}))
    result=probe(url,valid)
    assert result['ok'] and result['width']==800 and result['height']==1000
    assert result['bytes']==len(data) and result['format']=='PNG'
    invalid=httpx.MockTransport(lambda req:httpx.Response(200,content=picture('blue'),headers={'Content-Type':'image/png'}))
    result=probe(url,invalid)
    assert not result['ok'] and '摘要不一致' in result['message']
    broken=httpx.MockTransport(lambda req:httpx.Response(200,content=b'not an image',headers={'Content-Type':'image/png'}))
    assert '不是完整可解析的图片' in probe(url,broken)['message']
    def certificate(req):
        raise httpx.ConnectError('CERTIFICATE_VERIFY_FAILED',request=req)
    assert '证书校验失败' in probe(url,httpx.MockTransport(certificate))['message']


@pytest.mark.parametrize('url',[
    'http://catalog.example.test/image.jpg','https://127.0.0.1/image.jpg',
    'https://evil.example/image.jpg','https://catalog.example.test:444/api/listing-media/'+'a'*64+'/'+'b'*64,
])
def test_probe_rejects_untrusted_targets(public_host,url):
    calls=[]
    result=probe(url,httpx.MockTransport(lambda req:calls.append(req)))
    assert not result['ok'] and not calls


@pytest.mark.parametrize('canadian',[False,True])
def test_diagnostics_use_actual_submission_not_current_preview(publishing,monkeypatch,public_host,canadian):
    c,catalog,_,_,_,base,remote=publishing
    doc=ready(publishing);row=doc['rows'][0]
    def save_hero(doc,color):
        row=doc['rows'][0]
        response=c.post('/api/products/'+row['listing_id']+'/images/upload',content=picture(color),headers={'Content-Type':'image/png'})
        assert response.status_code==200
        row['visible']['mainImageUrl']=response.json()['url']
        return c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    doc=save_hero(doc,'red')
    calls=[]
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url: calls.append(url) or dict(url=url,ok=True,message='checked'))
    response=c.get(base+'/image-diagnostics',params={'sku':row['platform_sku']})
    assert response.status_code==200 and response.json()['checks'][0]['pending']
    assert not calls and not remote.posts  # No image publication just to run a diagnostic.
    doc=c.post(base+'/validate',json={'revision':doc['revision']}).json()
    sent=send(publishing,doc)
    with catalog.connect() as db:
        payload=json.loads(db.execute('SELECT payload_json FROM walmart_listing_attempts WHERE id=?',(sent['id'],)).fetchone()[0])
    old=payload['MPItem'][0]['Visible']['Chairs']['mainImageUrl']
    if canadian:
        for item in payload['MPItem']:
            item['Orderable']['mainImageUrl']=item['Visible']['Chairs'].pop('mainImageUrl')
        with catalog.connect() as db:
            db.execute('UPDATE walmart_listing_attempts SET payload_json=? WHERE id=?',(json.dumps(payload),sent['id']))
    # Mark the mocked attempt failed so its draft can be edited.
    with catalog.connect() as db:
        results={r['platform_sku']:dict(status='failed',message='image failed',errors=[]) for r in doc['rows']}
        db.execute("UPDATE walmart_listing_attempts SET state='complete',results_json=? WHERE id=?",(json.dumps(results),sent['id']))
    doc=save_hero(c.get(base).json(),'blue')
    result=c.get(base+'/image-diagnostics',params={'sku':row['platform_sku']}).json()
    assert result['changed_since_submission']
    assert calls==[old] and result['checks'][0]['url']==old
    assert result['checks'][1]['pending'] and result['current_url']!=old
    assert result['revision']==doc['revision'] and len(remote.posts)==1
    assert c.get(base+'/image-diagnostics',params={'sku':'foreign-sku'}).status_code==404


def test_diagnostics_concurrency_is_bounded(publishing):
    from catalog.listing_media_diagnostics import _SLOTS
    c,*_,base,remote=publishing
    doc=c.get(base).json()
    _SLOTS.acquire();_SLOTS.acquire()
    try:
        result=c.get(base+'/image-diagnostics',params={'sku':doc['rows'][0]['platform_sku']})
        assert result.status_code==429 and not remote.posts
    finally:
        _SLOTS.release();_SLOTS.release()


def failed_images(env, *, extra_errors=None, secondary=False):
    from catalog.walmart_listing_schema import upstream_reason
    c,catalog,_,_,_,base,remote=env
    if secondary:
        remote.schema['properties']['MPItem']['items']['properties']['Visible']['properties']['Chairs']['properties']['productSecondaryImageURL']={
            'type':'array','items':{'type':'string'}}
    doc=ready(env)
    if secondary:
        doc['rows'][0]['visible']['productSecondaryImageURL']=['https://example.com/secondary.jpg']
        doc=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
        doc=c.post(base+'/validate',json={'revision':doc['revision']}).json()
    sent=send(env,doc);sku=doc['rows'][0]['platform_sku']
    errors=[{'code':'ERR_EXT_DATA_0101149','description':'Main image URL setup failed.'}]
    if secondary:
        errors.append({'code':'ERR_EXT_DATA_0101178','description':'There was an issue when we tried to download the image.'})
    errors.extend(extra_errors or [])
    result=dict(status='failed',ingestion_status='DATA_ERROR',message='failed',errors=upstream_reason(errors))
    with catalog.connect() as db:
        results=json.loads(db.execute('SELECT results_json FROM walmart_listing_attempts WHERE id=?',(sent['id'],)).fetchone()[0])
        results[sku]=result
        db.execute('UPDATE walmart_listing_attempts SET results_json=? WHERE id=?',(json.dumps(results),sent['id']))
    return c.get(base).json(),sku,sent


def test_same_url_recovered_images_can_validate_and_retry_without_rewriting_history(publishing,monkeypatch):
    c,catalog,_,_,_,base,remote=publishing
    doc,sku,sent=failed_images(publishing,secondary=True)
    calls=[]
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url:calls.append(url) or dict(url=url,ok=True,message='passed'))
    checked=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[sku]}).json()
    assert checked['validation']['rows'][sku]['valid'],checked
    assert len(calls)==2 and any('secondary' in url for url in calls)
    assert len(remote.posts)==1  # Validation never publishes.
    assert checked['results'][sku]['status']=='failed'  # History is not a false success.
    again=send(publishing,checked,skus=[sku])
    assert again['id']!=sent['id'] and again['state']=='processing' and len(remote.posts)==2
    item=remote.feeds[again['feed_id']]['MPItem'][0]
    assert calls==[item['Visible']['Chairs']['mainImageUrl'],*item['Visible']['Chairs']['productSecondaryImageURL']]
    with catalog.connect() as db:
        old=json.loads(db.execute('SELECT results_json FROM walmart_listing_attempts WHERE id=?',(sent['id'],)).fetchone()[0])
    assert old[sku]['errors'][0]['code']=='ERR_EXT_DATA_0101149'


def test_failed_secondary_still_blocks_with_specific_field(publishing,monkeypatch):
    c,_,_,_,_,base,remote=publishing
    doc,sku,_=failed_images(publishing,secondary=True)
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url:dict(url=url,ok='secondary' not in url,message='GET HTTP 403'))
    checked=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[sku]}).json()
    errors=checked['validation']['rows'][sku]['errors']
    assert not checked['validation']['rows'][sku]['valid']
    assert any(e['path']=='visible.productSecondaryImageURL.0' and '403' in e['message'] for e in errors)
    assert len(remote.posts)==1


def test_image_recovery_does_not_clear_non_download_rejections(publishing,monkeypatch):
    c,_,_,_,_,base,remote=publishing
    doc,sku,_=failed_images(publishing,extra_errors=[{'code':'CONTENT_QUALITY','description':'mainImageUrl has an unacceptable watermark'}])
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url:dict(url=url,ok=True,message='passed'))
    checked=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[sku]}).json()
    errors=checked['validation']['rows'][sku]['errors']
    assert any('watermark' in e['message'] for e in errors)
    assert not any('setup failed' in e['message'] for e in errors)


def test_recovery_feedback_survives_edit_but_new_platform_failure_requires_recheck(publishing,monkeypatch):
    c,catalog,_,_,_,base,remote=publishing
    doc,sku,sent=failed_images(publishing)
    calls=[]
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url:calls.append(url) or dict(url=url,ok=True,message='passed'))
    checked=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[sku]}).json()
    assert checked['validation']['rows'][sku]['valid']
    checked['rows'][0]['orderable']['price']+=1
    saved=c.patch(base,json={k:checked[k] for k in ('revision','version','rows')}).json()
    assert saved['validation']['rows'][sku]['valid'] and len(calls)==1
    assert saved['validation']['advisory'] and not saved['validation']['current']
    with catalog.connect() as db:
        results=json.loads(db.execute('SELECT results_json FROM walmart_listing_attempts WHERE id=?',(sent['id'],)).fetchone()[0])
        results[sku]['errors'][0]['original']+=' Please try again.'
        db.execute('UPDATE walmart_listing_attempts SET results_json=? WHERE id=?',(json.dumps(results),sent['id']))
    saved['rows'][0]['orderable']['price']+=1
    saved=c.patch(base,json={k:saved[k] for k in ('revision','version','rows')}).json()
    assert not saved['validation']['rows'][sku]['valid'] and len(calls)==1
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url:dict(url=url,ok=False,message='GET HTTP 404'))
    checked=c.post(base+'/validate',json={'revision':saved['revision'],'skus':[sku]}).json()
    assert not checked['validation']['rows'][sku]['valid']
    assert any('404' in e['message'] for e in checked['validation']['rows'][sku]['errors'])


def test_unselected_sku_never_runs_recovery_probes(publishing,monkeypatch):
    c,_,_,_,_,base,remote=publishing
    doc,sku,_=failed_images(publishing)
    # Exercise the shared recovery function directly: selected SKU filtering occurs before I/O.
    from catalog.listing_media_diagnostics import recheck_failed_images
    from catalog.walmart_publishing import document
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url:pytest.fail('unselected SKU probed'))
    with publishing[1].connect() as db:
        snapshot=document(db,publishing[4]['id'])
    assert recheck_failed_images(publishing[1],snapshot,[])=={}


@pytest.mark.parametrize('canadian',[False,True])
def test_checked_urls_match_actual_market_payload_exactly(canadian):
    from catalog.listing_media_diagnostics import checked_payload_matches
    hero='https://catalog.example.test/exact.jpg?version=2'
    side='https://catalog.example.test/side.jpg'
    values=dict(mainImageUrl=hero,productSecondaryImageURL=[side],swatchImages=[dict(swatchImageUrl=side)])
    payload={'Orderable':{},'Visible':{'Furniture':values}}
    if canadian:
        payload={'Orderable':{'mainImageUrl':hero,'productSecondaryImageURL':{'en':[side]}},
                 'Visible':{'Furniture':{'swatchImages':values['swatchImages']}}}
    proof={'checks':[dict(path='visible.mainImageUrl',url=hero),
                     dict(path='visible.productSecondaryImageURL.0',url=side),
                     dict(path='visible.swatchImages.0.swatchImageUrl',url=side)]}
    assert checked_payload_matches(proof,payload,'Furniture')
    (payload['Orderable'] if canadian else payload['Visible']['Furniture'])['mainImageUrl']=hero+'&changed=1'
    assert not checked_payload_matches(proof,payload,'Furniture')


def test_submission_stops_if_payload_url_differs_from_checked_url(publishing,monkeypatch):
    from test_walmart_publishing import submission
    c,catalog,_,_,b,base,remote=publishing
    doc,sku,_=failed_images(publishing)
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url:dict(url=url,ok=True,message='passed'))
    doc=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[sku]}).json()
    with catalog.connect() as db:
        report=json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents WHERE batch_id=?',(b['id'],)).fetchone()[0])
        report['payloads'][sku]['Visible']['Chairs']['mainImageUrl']='https://example.com/different.jpg'
        db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',(json.dumps(report),b['id']))
    response=c.post(base+'/submit',json=submission(doc,skus=[sku]))
    assert response.status_code==409 and '地址不一致' in response.json()['detail']
    assert len(remote.posts)==1


def test_replacing_hero_drops_previous_recovery_proof(publishing,monkeypatch):
    c,_,_,_,_,base,remote=publishing
    doc,sku,_=failed_images(publishing)
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe',lambda url:dict(url=url,ok=True,message='passed'))
    doc=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[sku]}).json()
    assert doc['validation']['image_rechecks'][sku]['ok']
    doc['rows'][0]['visible']['mainImageUrl']='https://example.com/replacement.jpg'
    doc=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    doc=c.post(base+'/validate',json={'revision':doc['revision'],'skus':[sku]}).json()
    assert doc['validation']['rows'][sku]['valid']
    proof = doc['validation']['image_rechecks'][sku]
    assert [check['url'] for check in proof['checks']] == ['https://example.com/replacement.jpg']
    sent=send(publishing,doc,skus=[sku])
    assert remote.feeds[sent['feed_id']]['MPItem'][0]['Visible']['Chairs']['mainImageUrl']=='https://example.com/replacement.jpg'


@pytest.mark.parametrize('canadian', [False, True])
def test_diagnostics_check_all_actual_images_and_expose_failed_secondary(publishing, monkeypatch, canadian):
    c, catalog, _, _, _, base, remote = publishing
    doc, sku, sent = failed_images(publishing, secondary=True)
    with catalog.connect() as db:
        stored = db.execute('SELECT payload_json,results_json FROM walmart_listing_attempts WHERE id=?', (sent['id'],)).fetchone()
        original_results = stored['results_json']
        payload = json.loads(stored['payload_json'])
        item = next(i for i in payload['MPItem'] if i['Orderable']['sku'] == sku)
        visible = item['Visible']['Chairs']
        hero = visible['mainImageUrl']
        secondary = visible['productSecondaryImageURL'][0]
        # Duplicate use of a URL must not duplicate network work.
        visible['swatchImages'] = [{'swatchImageUrl': secondary}]
        if canadian:
            item['Orderable']['mainImageUrl'] = {'en': visible.pop('mainImageUrl')}
            item['Orderable']['productSecondaryImageURL'] = {'en': visible.pop('productSecondaryImageURL')}
        db.execute('UPDATE walmart_listing_attempts SET payload_json=? WHERE id=?', (json.dumps(payload), sent['id']))
    calls = []
    def check(url):
        calls.append(url)
        return dict(url=url, ok=url == hero, message='passed' if url == hero else 'GET HTTP 404')
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe', check)
    result = c.get(base + '/image-diagnostics', params={'sku': sku}).json()
    assert sorted(calls) == sorted([hero, secondary])
    assert result['submitted_summary'] == {'total': 3, 'passed': 1}
    assert result['submission']['attempt_id'] == sent['id']
    assert result['submission']['feed_id'] == sent['feed_id']
    assert result['submission']['result_status'] == 'failed'
    assert result['checked_at'] and result['submission']['submitted_at']
    assert not result['changed_since_submission']
    assert any('附图' in check['label'] and not check['ok'] for check in result['checks'])
    with catalog.connect() as db:
        assert db.execute('SELECT results_json FROM walmart_listing_attempts WHERE id=?', (sent['id'],)).fetchone()[0] == original_results
    assert len(remote.posts) == 1


def test_missing_main_in_latest_submission_is_reported(publishing, monkeypatch):
    c, catalog, _, _, _, base, _ = publishing
    doc, sku, sent = failed_images(publishing)
    with catalog.connect() as db:
        payload = json.loads(db.execute('SELECT payload_json FROM walmart_listing_attempts WHERE id=?', (sent['id'],)).fetchone()[0])
        for item in payload['MPItem']:
            if item['Orderable']['sku'] == sku:
                del item['Visible']['Chairs']['mainImageUrl']
        db.execute('UPDATE walmart_listing_attempts SET payload_json=? WHERE id=?', (json.dumps(payload), sent['id']))
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe', lambda url: dict(url=url,ok=True,message='passed'))
    report = c.get(base + '/image-diagnostics', params={'sku': sku}).json()
    assert report['submission']['attempt_id'] == sent['id']
    assert report['submitted_summary'] == {'total': 1, 'passed': 0}
    assert not report['checks'][0]['ok'] and '缺少主图' in report['checks'][0]['label']


def test_jpeg_headers_alone_do_not_pass_pixel_decode(public_host):
    output = io.BytesIO()
    Image.new('RGB', (800, 1000), 'red').save(output, format='JPEG')
    data = output.getvalue()[:-100]
    # PIL verify() accepts this incomplete JPEG, but a downstream decoder fails.
    with Image.open(io.BytesIO(data)) as image:
        image.verify()
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=data, headers={'Content-Type': 'image/jpeg'}))
    assert not probe(public_url(data), transport)['ok']


@pytest.mark.parametrize('change', ['secondary', 'swatch', 'remove_secondary'])
def test_editing_gallery_does_not_skip_recovery_of_unchanged_failed_hero(publishing, monkeypatch, change):
    c, _, _, _, _, base, remote = publishing
    doc, sku, sent = failed_images(publishing, secondary=True)
    hero = doc['rows'][0]['visible']['mainImageUrl']
    if change == 'secondary':
        doc['rows'][0]['visible']['productSecondaryImageURL'].append('https://example.com/new-secondary.jpg')
    elif change == 'swatch':
        # Optional swatches are not part of this fixture's schema: imitate a
        # previously submitted swatch removed during current schema cleanup.
        with publishing[1].connect() as db:
            old = json.loads(db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?', (sent['id'],)).fetchone()[0])
            old[0]['visible']['swatchImages'] = [{'swatchImageUrl': hero}]
            db.execute('UPDATE walmart_listing_attempts SET rows_json=? WHERE id=?', (json.dumps(old), sent['id']))
    else:
        doc['rows'][0]['visible']['productSecondaryImageURL'] = []
    doc = c.patch(base, json={k: doc[k] for k in ('revision', 'version', 'rows')}).json()
    calls = []
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe', lambda url: calls.append(url) or dict(url=url, ok=True, message='passed'))
    result = c.post(base + '/validate', json={'revision': doc['revision'], 'skus': [sku]})
    assert result.status_code == 200, result.text
    checked = result.json()
    assert hero in calls, 'The unchanged failed hero must still be checked after a gallery edit'
    assert checked['validation']['rows'][sku]['valid'], checked['validation']['rows'][sku]['errors']
    assert checked['results'][sku]['status'] == 'failed'
    retry = send(publishing, checked, skus=[sku])
    assert retry['id'] != sent['id'] and len(remote.posts) == 2


def test_gallery_edit_keeps_failed_retained_image_blocking_and_new_asset_private(publishing, monkeypatch):
    c, _, _, _, _, base, remote = publishing
    doc, sku, _ = failed_images(publishing, secondary=True)
    row = doc['rows'][0]
    new_image = c.post('/api/products/' + row['listing_id'] + '/images/upload', content=picture(), headers={'Content-Type': 'image/png'}).json()['url']
    row['visible']['productSecondaryImageURL'].append(new_image)
    doc = c.patch(base, json={k: doc[k] for k in ('revision', 'version', 'rows')}).json()
    calls = []
    monkeypatch.setattr('catalog.listing_media_diagnostics.probe', lambda url: calls.append(url) or dict(url=url, ok='secondary' not in url, message='GET HTTP 403'))
    result = c.post(base + '/validate', json={'revision': doc['revision'], 'skus': [sku]}).json()
    errors = result['validation']['rows'][sku]['errors']
    assert not result['validation']['rows'][sku]['valid']
    assert any(e['path'] == 'visible.productSecondaryImageURL.0' and '403' in e['message'] for e in errors)
    assert len(calls) == 2 and all('/listing-media/' not in url for url in calls)
    assert len(remote.posts) == 1


@pytest.mark.parametrize(('fmt','mode','mime'), [('WEBP','RGB','image/jpeg'), ('JPEG','CMYK','image/jpeg'), ('JPEG','RGB','image/png')])
def test_recheck_refuses_incompatible_pixels_or_header(public_host, fmt, mode, mime):
    out = io.BytesIO()
    Image.new(mode, (64,64)).save(out, format=fmt)
    data = out.getvalue()
    result = probe(public_url(data), httpx.MockTransport(lambda request: httpx.Response(
        200, content=data, headers={'Content-Type': mime})))
    assert not result['ok'] and result['format'] == fmt and result['mode'] == mode

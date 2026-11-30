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

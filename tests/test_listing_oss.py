import hashlib
import io
import json
from urllib.parse import urlsplit

from PIL import Image
import httpx
import pytest

from catalog import listing_oss as relay, listing_submit_queue
from catalog.listing_media_diagnostics import probe
from test_walmart_publishing import publishing, ready, send, warehouse, settings, vault, PT


@pytest.fixture
def staged(publishing, monkeypatch):
    c,catalog,_,_,b,base,remote=publishing
    monkeypatch.setenv('CATALOG_PUBLIC_ORIGIN','https://catalog.example.test')
    monkeypatch.setenv('CATALOG_LISTING_OSS_BUCKET','private-test-bucket')
    monkeypatch.setenv('CATALOG_LISTING_OSS_STORES',str(b['preview']['store']['id']))
    monkeypatch.setenv('CATALOG_LISTING_OSS_DIRECT','1')
    doc=ready(publishing)
    row=doc['rows'][0]
    buf=io.BytesIO()
    Image.new('RGB',(800,800),'blue').save(buf,format='PNG')
    row['visible']['mainImageUrl']=c.post('/api/products/'+row['listing_id']+'/images/upload',
        content=buf.getvalue(),headers={'Content-Type':'image/png'}).json()['url']
    saved=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).json()
    sku=row['platform_sku']
    doc=c.post(base+'/validate',json={'revision':saved['revision'],'skus':[sku]}).json()
    with catalog.connect() as db:
        item=json.loads(db.execute('SELECT validation_json FROM walmart_listing_documents').fetchone()[0])['payloads'][sku]
    url=item['Visible'][PT]['mainImageUrl']
    assert relay.PATH.fullmatch(urlsplit(url).path)
    return publishing,doc,item,sku,url


@pytest.mark.parametrize('stores', [None, '', '999999'])
def test_private_preparation_and_store_queue(staged,monkeypatch,stores):
    env,doc,item,sku,url=staged
    c,catalog,*_,remote=env
    monkeypatch.delenv('CATALOG_LISTING_OSS_ALL_US', raising=False)
    if stores is None:
        monkeypatch.delenv('CATALOG_LISTING_OSS_STORES')
    else:
        monkeypatch.setenv('CATALOG_LISTING_OSS_STORES', stores)
    path=urlsplit(url).path
    assert c.get(path).status_code==404
    sent=send(env,doc,skus=[sku])
    assert sent['state']=='queued' and not remote.posts
    assert c.get(path).status_code==200
    contents=[]
    def upload(name,digest,data,mime):
        contents.append(data)
        assert not relay.tick(c.app)
        return hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(relay,'upload',upload)
    assert relay.tick(c.app)
    assert not relay.tick(c.app)
    listing_submit_queue.tick(c.app)
    assert len(remote.posts)==1 and len(contents)==1
    direct='https://'+relay.endpoint(relay.bucket())+path
    with catalog.connect() as db:
        actual=json.loads(db.execute('SELECT payload_json FROM walmart_listing_attempts').fetchone()[0])
    assert actual['MPItem'][0]['Visible'][PT]['mainImageUrl']==direct
    assert direct.encode() in remote.posts[0].content
    assert c.head(path).status_code==200
    assert c.get(path,follow_redirects=False).content==contents[0]


def test_us_default_respects_market_and_store_only_rollback(monkeypatch):
    monkeypatch.setenv('CATALOG_LISTING_OSS_BUCKET','private-test-bucket')
    monkeypatch.setenv('CATALOG_LISTING_OSS_DIRECT','1')
    monkeypatch.setenv('CATALOG_LISTING_OSS_STORES','11, 12')
    monkeypatch.delenv('CATALOG_LISTING_OSS_ALL_US', raising=False)
    us = {'MPItemFeedHeader': {'businessUnit':'WALMART_US'}}
    ca = {'MPItemFeedHeader': {'mart':'WALMART_CA'}}
    assert relay.enabled(13, us)
    assert not relay.enabled(13, ca) and not relay.enabled(13, {})
    assert relay.enabled(12, ca)
    monkeypatch.setenv('CATALOG_LISTING_OSS_ALL_US','0')
    assert not relay.enabled(13, us) and relay.enabled(11, us)
    monkeypatch.delenv('CATALOG_LISTING_OSS_BUCKET')
    assert not relay.enabled(11, us)


def test_us_retry_after_store_pilot_uses_oss_without_changing_original(staged, monkeypatch):
    from test_walmart_review import outcome
    env, doc, _, sku, url = staged
    c, catalog, *_, base, remote = env
    monkeypatch.setenv('CATALOG_WALMART_FEED_INTERVAL', '0')
    monkeypatch.setenv('CATALOG_LISTING_OSS_STORES', '999999')
    monkeypatch.setenv('CATALOG_LISTING_OSS_ALL_US', '0')
    original = send(env, doc, skus=[sku])
    assert url.encode() in remote.posts[0].content
    outcome(catalog, original['id'], 'unpublished', errors=[
        {'code':'ERR_EXT_DATA_0101149', 'original':'Main image URL setup failed.', 'message':'主图失败'}])
    monkeypatch.delenv('CATALOG_LISTING_OSS_ALL_US')
    checked = c.post(base+'/validate', json={'revision':doc['revision'], 'skus':[sku],
        'retry_unchanged':True, 'take_over_waiting_repair':True}).json()
    retry = send(env, checked, skus=[sku], retry_attempt_id=original['id'])
    assert retry['state'] == 'queued' and len(remote.posts) == 1
    monkeypatch.setattr(relay, 'upload', lambda n,d,b,m: hashlib.sha256(b).hexdigest())
    assert relay.tick(c.app)
    listing_submit_queue.tick(c.app)
    direct = 'https://' + relay.endpoint(relay.bucket()) + urlsplit(url).path
    assert len(remote.posts) == 2 and direct.encode() in remote.posts[1].content
    with catalog.connect() as db:
        before = db.execute('SELECT payload_json FROM walmart_listing_attempts WHERE id=?', (original['id'],)).fetchone()[0]
    assert url in before and direct not in before


def test_shared_and_delayed_cleaning(staged,monkeypatch):
    env,doc,item,sku,url=staged
    c,catalog,*_=env
    monkeypatch.setattr(relay,'upload',lambda n,d,b,m:hashlib.sha256(b).hexdigest())
    deleted=[]
    monkeypatch.setattr(relay,'remove',lambda *a:deleted.append(a))
    assert not relay.tick(c.app)
    assert c.get(urlsplit(url).path).status_code==404
    with catalog.connect() as db:
        relay.stage(db,[item],'a')
        relay.stage(db,[dict(Orderable={'sku':'another','mainImageUrl':{'en':url}})],'b')
        relay.record_results(db,'a',{sku:{'status':'published'}})
        relay.record_results(db,'b',{'another':{'status':'failed'}})
        db.execute('UPDATE listing_media_copies SET touched=1')
        db.execute('UPDATE listing_media_refs SET published_at=1 WHERE attempt_id=?',('a',))
    assert relay.tick(c.app) and not deleted
    assert not relay.tick(c.app)
    with catalog.connect() as db:
        relay.record_results(db,'b',{'another':{'status':'published'}})
    assert not relay.tick(c.app)
    with catalog.connect() as db:
        db.execute('UPDATE listing_media_refs SET published_at=1')
    assert relay.tick(c.app) and len(deleted)==1
    assert c.get(urlsplit(url).path).status_code==404  # Synthetic references alone are not authorization.
    with catalog.connect() as db:
        relay.stage(db,[item],'retry')
    assert relay.tick(c.app)


def test_failed_transfer_falls_back_without_duplicate_submission(staged,monkeypatch):
    env,doc,item,sku,url=staged
    c,catalog,*_,remote=env
    send(env,doc,skus=[sku])
    def fail(*args):
        raise TimeoutError()
    monkeypatch.setattr(relay,'upload',fail)
    for i in range(3):
        with catalog.connect() as db:
            db.execute('UPDATE listing_media_copies SET next_at=0')
        assert relay.tick(c.app)
        listing_submit_queue.tick(c.app)
        assert len(remote.posts)==int(i==2)
    assert url.encode() in remote.posts[0].content
    assert c.get(urlsplit(url).path,follow_redirects=False).status_code==200


def test_compressed_download_integrity_and_redirect_scope(staged,monkeypatch):
    env,doc,item,sku,url=staged
    monkeypatch.setattr('catalog.listing_media_diagnostics.socket.getaddrinfo',
                        lambda *a,**k:[(2,1,6,'',('8.8.8.8',443))])
    data=io.BytesIO()
    Image.effect_noise((1000,1000),80).convert('RGB').save(data,format='JPEG',quality=98)
    body=relay.compress(data.getvalue(),'image/jpeg')
    assert len(body)<len(data.getvalue()) and Image.open(io.BytesIO(body)).size==(1000,1000)
    digest=relay.PATH.fullmatch(urlsplit(url).path)[1]
    target='https://'+relay.endpoint(relay.bucket())+'/'+relay.key(digest,'image/jpeg')
    sha=hashlib.sha256(body).hexdigest()
    def handler(req):
        if req.method=='HEAD':
            return httpx.Response(200)
        return httpx.Response(200,headers={'Content-Type':'image/jpeg'},content=body)
    transport=httpx.MockTransport(handler)
    assert probe(target,transport,expected=sha)['ok']
    assert not probe(target,transport,expected='0'*64)['ok']
    redirect=httpx.MockTransport(lambda req:httpx.Response(307,headers={'Location':target}))
    assert not probe(target,redirect,expected=sha)['ok']
    assert not probe(target.replace(relay.endpoint(relay.bucket()),'other.invalid'),transport,expected=sha)['ok']


@pytest.mark.parametrize('after', [200, 404])
def test_mirror_miss_requires_a_successful_head_after_get(staged, monkeypatch, after):
    env, _, _, _, url = staged
    monkeypatch.setattr('catalog.listing_media_diagnostics.socket.getaddrinfo',
                        lambda *a,**k:[(2,1,6,'',('8.8.8.8',443))])
    path = urlsplit(url).path
    digest = relay.PATH.fullmatch(path)[1]
    data, mime = relay.original(env[1], env[0].app.state.image_storage, digest)
    calls = []
    def handler(request):
        calls.append(request.method)
        if request.method == 'HEAD':
            return httpx.Response(404 if len(calls) == 1 else after)
        return httpx.Response(200, headers={'Content-Type': mime}, content=data)
    result = probe('https://' + relay.endpoint(relay.bucket()) + path, httpx.MockTransport(handler))
    assert calls == ['HEAD', 'GET', 'HEAD']
    assert result['initial_head_status'] == 404 and result['head_status'] == after
    assert result['ok'] == (after == 200)


def test_disabled_and_unauthorized_copies_never_enter_feed(staged,monkeypatch):
    env,doc,item,sku,url=staged
    c,catalog,*_,remote=env
    monkeypatch.setenv('CATALOG_LISTING_OSS_DIRECT','0')
    send(env,doc,skus=[sku])
    assert len(remote.posts)==1 and url.encode() in remote.posts[0].content
    assert not relay.tick(c.app)


def test_cleanup_after_abandoned_attempt_and_concurrent_retry(staged,monkeypatch):
    env,doc,item,sku,url=staged
    c,catalog,*_=env
    monkeypatch.setattr(relay,'upload',lambda n,d,b,m:hashlib.sha256(b).hexdigest())
    with catalog.connect() as db:
        relay.stage(db,[item],'abandoned')
    assert relay.tick(c.app)
    with catalog.connect() as db:
        db.execute('UPDATE listing_media_copies SET touched=1')
        db.execute('UPDATE listing_media_refs SET created_at=1')
    def retry(*args):
        with catalog.connect() as db:
            relay.stage(db,[item],'new')
    monkeypatch.setattr(relay,'remove',retry)
    assert relay.tick(c.app)
    assert relay.tick(c.app)
    with catalog.connect() as db:
        assert db.execute('SELECT state FROM listing_media_copies').fetchone()[0]=='ready'


def test_ca_localization_main_image_priority_and_partial_fallback(staged,monkeypatch):
    env,doc,item,sku,url=staged
    c,catalog,_,_,b,*_=env
    store=b['preview']['store']['id']
    digest='f'*64
    second='https://catalog.example.test/'+relay.key(digest,'image/jpeg')
    ca={'Orderable':{'sku':sku,'mainImageUrl':{'en':url,'fr':url},
        'productSecondaryImageURL':{'en':[second]},'swatchImages':[{'swatchImageUrl':url}],
        'description':url}}
    with catalog.connect() as db:
        relay.stage(db,[ca],'ca')
    monkeypatch.setattr(relay,'upload',lambda n,d,b,m:hashlib.sha256(b).hexdigest())
    assert relay.tick(c.app)
    with catalog.connect() as db:
        assert relay.direct_payload(db,{'id':'ca','store_id':store},{'MPItem':[ca]})
    row=ca['Orderable']
    direct='https://'+relay.endpoint(relay.bucket())+urlsplit(url).path
    assert row['mainImageUrl']=={'en':direct,'fr':direct}
    assert row['swatchImages'][0]['swatchImageUrl']==direct
    assert row['productSecondaryImageURL']=={'en':[second]} and row['description']==url


def test_stalled_uploader_uses_domestic_after_deadline(staged):
    env,doc,item,sku,url=staged
    c,catalog,*_,remote=env
    send(env,doc,skus=[sku])
    with catalog.connect() as db:
        db.execute("UPDATE walmart_listing_attempts SET created_at='2020-01-01T00:00:00+00:00'")
    listing_submit_queue.tick(c.app)
    assert len(remote.posts)==1 and url.encode() in remote.posts[0].content

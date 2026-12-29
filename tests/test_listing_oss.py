import hashlib
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import urlsplit

from PIL import Image
import httpx
import pytest

from catalog import listing_oss as relay, listing_submit_queue
from catalog.listing_media_diagnostics import probe
from test_walmart_publishing import publishing, ready, send, warehouse, settings, vault, PT
from test_walmart_review import queue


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
    def upload(name,digest,data,mime, *, verify):
        assert verify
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
    monkeypatch.setattr(relay, 'upload', lambda n,d,b,m,**kwargs: hashlib.sha256(b).hexdigest())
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
    monkeypatch.setattr(relay,'upload',lambda n,d,b,m,**kwargs:hashlib.sha256(b).hexdigest())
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
    def fail(*args, **kwargs):
        raise TimeoutError()
    monkeypatch.setattr(relay,'upload',fail)
    for i in range(5):
        with catalog.connect() as db:
            db.execute('UPDATE listing_media_copies SET next_at=0')
        assert relay.tick(c.app)
        listing_submit_queue.tick(c.app)
        assert len(remote.posts)==int(i==4)
    assert url.encode() in remote.posts[0].content
    assert queue(c)['items'][0]['media_note']=='提交主图：国内原站'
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
    monkeypatch.setattr(relay,'upload',lambda n,d,b,m,**kwargs:hashlib.sha256(b).hexdigest())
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
    monkeypatch.setattr(relay,'upload',lambda n,d,b,m,**kwargs:hashlib.sha256(b).hexdigest())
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


def image_url(index):
    return 'https://catalog.example.test/' + relay.key(f'{index:064x}', 'image/jpeg')


def test_forty_heroes_before_galleries_across_eight_feeds(staged, monkeypatch):
    monkeypatch.setenv('CATALOG_WALMART_FEED_SIZE', '5')
    env, _, _, _, _ = staged
    c, catalog, _, _, batch, *_ = env
    from catalog.walmart_publishing import binding
    rows = [{'platform_sku': f'SKU{i}'} for i in range(40)]
    payloads = {r['platform_sku']: {
        'Orderable': {'sku': r['platform_sku']},
        'Visible': {PT: {'mainImageUrl': image_url(i),
                         'productSecondaryImageURL': [image_url(100+i), image_url(39)]}}
    } for i, r in enumerate(rows)}
    headers = dict.fromkeys(payloads, {'businessUnit': 'WALMART_US'})
    with catalog.connect() as db:
        _, bound = binding(db, batch['preview']['store']['id'])
        listing_submit_queue.enqueue(db, batch['id'], bound, SimpleNamespace(revision=1, request_key='bulk'),
            'hash', rows, [], dict(feed_headers=headers, payloads=payloads), SimpleNamespace(state=SimpleNamespace()))
        assert db.execute('SELECT count(*) FROM walmart_submit_queue').fetchone()[0] == 8
    uploaded = []
    monkeypatch.setattr(relay, 'original', lambda *args: (b'jpeg', 'image/jpeg'))
    def upload(name, digest, body, mime, *, verify):
        assert verify
        uploaded.append(int(digest, 16))
        return hashlib.sha256(body).hexdigest()
    monkeypatch.setattr(relay, 'upload', upload)
    for _ in rows:
        assert relay.tick(c.app)
    assert uploaded == list(range(40))  # SKU39 was also an earlier feed's gallery image.
    with catalog.connect() as db:
        # The second feed's pending gallery is also a main image in another submission.
        # That must not extend the gallery's wait after the store cooldown.
        relay.stage(db, [{'Orderable': {'sku':'later', 'mainImageUrl':image_url(105)}}], 'later', 9)
        db.execute("UPDATE walmart_listing_attempts SET created_at='2020-01-01T00:00:00+00:00'")
        for _ in range(8):
            entry = listing_submit_queue.claim(db)
            assert [routes for _, routes in relay.main_routes(json.loads(entry['payload_json']))] == [{'oss'}]*5
            db.execute('UPDATE walmart_submit_queue SET blocked_until=? WHERE attempt_id=?',
                       (int(time.time()), entry['id']))


def test_same_day_verified_copy_reused_without_reupload(staged, monkeypatch):
    env, doc, item, sku, url = staged
    c, catalog, *_, remote = env
    with catalog.connect() as db:
        relay.stage(db, [item], 'previous')
    monkeypatch.setattr(relay, 'upload', lambda n,d,b,m,**kwargs: hashlib.sha256(b).hexdigest())
    assert relay.tick(c.app)
    with catalog.connect() as db:
        db.execute('UPDATE listing_media_copies SET touched=?', (int(time.time()) - 5*3600,))
    sent = send(env, doc, skus=[sku])
    assert sent['feed_id'] and not relay.tick(c.app)
    assert relay.endpoint(relay.bucket()).encode() in remote.posts[0].content


def test_concurrent_claims_bound_unique_transfers_and_recover_expired_slot(staged, monkeypatch):
    env, *_ = staged
    catalog = env[1]
    monkeypatch.setenv('CATALOG_LISTING_OSS_WORKERS','3')
    with catalog.connect() as db:
        relay.stage(db, [{'Orderable': {'sku':str(i), 'mainImageUrl':image_url(i)}} for i in range(5)], 'bulk')
    def take(stamp):
        with catalog.connect() as db:
            return relay.claim(db, relay.bucket(), stamp)
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = [job for job in pool.map(take, [1000]*8) if job]
    assert len(jobs) == len({j['digest'] for j in jobs}) == 3
    assert not take(1179)
    recovered = take(1181)
    assert recovered['digest'] in {j['digest'] for j in jobs}
    assert recovered['token'] not in {j['token'] for j in jobs}


@pytest.mark.parametrize('recovers', [True, False])
def test_retry_gets_bounded_main_grace_after_store_cooldown(staged, monkeypatch, recovers):
    from test_walmart_review import outcome
    env, doc, _, sku, url = staged
    c, catalog, *_, base, remote = env
    monkeypatch.setenv('CATALOG_LISTING_OSS_DIRECT', '0')
    original = send(env, doc, skus=[sku])
    outcome(catalog, original['id'], 'unpublished', errors=[{'original':'This item is missing a primary image.'}])
    monkeypatch.setenv('CATALOG_LISTING_OSS_DIRECT', '1')
    checked = c.post(base+'/validate', json={'revision':doc['revision'], 'skus':[sku],
        'retry_unchanged':True, 'take_over_waiting_repair':True}).json()
    retry = send(env, checked, skus=[sku], retry_attempt_id=original['id'])
    with catalog.connect() as db:
        db.execute("UPDATE walmart_listing_attempts SET created_at='2020-01-01T00:00:00+00:00' WHERE id=?", (retry['id'],))
        db.execute('UPDATE walmart_submit_queue SET blocked_until=? WHERE attempt_id=?',
                   (int(time.time())-5, original['id']))
    listing_submit_queue.tick(c.app)
    assert len(remote.posts) == 1
    assert queue(c, status='queued', history=True)['items'][0]['media_note'] == 'OSS 图片已就绪 0/1'
    if recovers:
        monkeypatch.setattr(relay, 'upload', lambda n,d,b,m,**kwargs: hashlib.sha256(b).hexdigest())
        assert relay.tick(c.app)
    else:
        with catalog.connect() as db:
            db.execute('UPDATE walmart_submit_queue SET blocked_until=? WHERE attempt_id=?',
                       (int(time.time())-121, original['id']))
    listing_submit_queue.tick(c.app)
    listing_submit_queue.tick(c.app)
    assert len(remote.posts)==2
    assert (url.encode() in remote.posts[1].content) != recovers
    rows = {r['attempt_id']:r['media_note'] for r in queue(c, history=True)['items']}
    assert rows[original['id']] == '提交主图：国内原站'
    assert rows[retry['id']] == ('提交主图：北美 OSS' if recovers else '提交主图：国内原站')


@pytest.mark.parametrize('promote_in_flight', [False, True])
def test_gallery_promoted_to_hero_requires_verified_get(staged, monkeypatch, promote_in_flight):
    env, _, _, _, url = staged
    client, catalog, _, _, batch, *_ = env
    monkeypatch.setenv('CATALOG_LISTING_OSS_SAMPLE_PERCENT', '0')
    gallery = {'Orderable': {'sku': 'a', 'productSecondaryImageURL': [url]}}
    hero = {'Orderable': {'sku': 'b', 'mainImageUrl': url}}
    entry = {'id': 'hero', 'store_id': batch['preview']['store']['id']}
    calls = []

    def promote():
        with catalog.connect() as db:
            relay.stage(db, [hero], 'hero')

    def upload(name, digest, body, mime, *, verify):
        calls.append(verify)
        if not verify and promote_in_flight:
            promote()
        return hashlib.sha256(body).hexdigest()

    monkeypatch.setattr(relay, 'upload', upload)
    with catalog.connect() as db:
        relay.stage(db, [gallery], 'first')
    assert relay.tick(client.app)
    if not promote_in_flight:
        promote()
    with catalog.connect() as db:
        assert not relay.direct_payload(db, entry, {'MPItem': [hero]})
    assert relay.tick(client.app)
    with catalog.connect() as db:
        assert relay.direct_payload(db, entry, {'MPItem': [hero]})
    assert calls == [False, True]


def test_bucket_pause_survives_worker_restart_and_logs_only_safe_fields(staged, monkeypatch, caplog):
    env, _, item, _, _ = staged
    client, catalog, *_ = env
    class Forbidden(Exception):
        status_code = 403
        request_id = 'example-request'
        code = 'AccessDenied'

    class Wrapper(Exception):
        def unwrap(self):
            return Forbidden('secret credential')

    def denied(*args, **kwargs):
        raise Wrapper('secret credential')

    monkeypatch.setattr(relay, 'upload', denied)
    with catalog.connect() as db:
        relay.stage(db, [item], 'first', 1)
        relay.stage(db, [{'Orderable': {'sku': 'second', 'mainImageUrl': image_url(42)}}], 'second', 2)
    assert relay.tick(client.app)
    assert 'code=AccessDenied' in caplog.text and 'secret credential' not in caplog.text
    with catalog.connect() as db:
        assert relay.claim(db, relay.bucket(), int(time.time()) + 20) is None
        assert relay.claim(db, relay.bucket(), int(time.time()) + 301)


def test_oss_upload_day_night_limits_and_existing_explicit_cap(monkeypatch):
    for key in ('DAY_START', 'DAY_END', 'MBPS', 'NIGHT_MBPS', 'WORKERS'):
        monkeypatch.delenv('CATALOG_LISTING_OSS_' + key, raising=False)
    assert relay.transfer_workers() == 2
    assert relay.upload_limit(8) == relay.upload_limit(21) == 1500000
    assert relay.upload_limit(22) == relay.upload_limit(7) == 2000000
    monkeypatch.setenv('CATALOG_LISTING_OSS_MBPS', '1')
    assert relay.transfer_workers() == 1
    assert relay.upload_limit(23) == 1000000


def test_accelerated_put_uses_regular_public_read_and_checks_size(staged, monkeypatch):
    pytest.importorskip('alibabacloud_oss_v2')
    monkeypatch.setenv('CATALOG_LISTING_OSS_ACCELERATE', '1')
    name = relay.bucket()
    digest = 'a' * 64
    requests = []
    body = b'example-picture'
    length = len(body)
    def put(request):
        assert request.bucket == name and request.content_length == len(body) and request.content_md5
        requests.append('PUT')
    def client(accelerated=False):
        assert accelerated
        return SimpleNamespace(put_object=put)
    def response(request):
        assert request.url.host == relay.endpoint(name)
        requests.append(request.method)
        return httpx.Response(200, headers={'Content-Type': 'image/jpeg', 'Content-Length': str(length)},
                              content=body if request.method == 'GET' else b'')
    real = httpx.Client
    monkeypatch.setattr(relay, 'client', client)
    monkeypatch.setattr(httpx, 'Client', lambda **kw: real(transport=httpx.MockTransport(response), **kw))
    relay.upload(name, digest, body, 'image/jpeg', verify=False)
    assert requests == ['PUT', 'HEAD']
    relay.upload(name, digest, body, 'image/jpeg')
    assert requests[-3:] == ['PUT', 'HEAD', 'GET']
    length += 1
    with pytest.raises(ValueError, match='长度'):
        relay.upload(name, digest, body, 'image/jpeg', verify=False)

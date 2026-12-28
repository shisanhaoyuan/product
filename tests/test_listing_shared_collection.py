# 用本轮浏览器回执恢复生成，再替换为过期或其他商品的采集记录，验证复用与拒绝两条路径。
import json
import pytest
from fastapi import HTTPException

from catalog.listing_generation_jobs import start_job, run_job
from catalog.listing_shared_collection import resume_sources
from test_listing_generation import AI, generation_image_downloads
from test_listing_price_review import amazon_batch
from test_walmart_publishing import publishing
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault
from test_source_capture import page, verified_offer as offer


@pytest.fixture
def amazon(publishing):
    # 补采会话使用确实缺少标题的商品，单独缺价已不再触发浏览器。
    return amazon_batch(publishing, missing_title=True)


# 创建等待员工端来源回执的生成任务。
def begin(env):
    c,catalog,_,_,b,base,_=env
    job=start_job(catalog,c.app.state.walmart_publisher,b['id'],ai=AI(),schedule=False,source_mode='shared')
    assert job['state']=='awaiting_sources'
    assert len(job['report']['source_targets'])==2
    assert start_job(catalog,c.app.state.walmart_publisher,b['id'],ai=AI(),schedule=False,source_mode='shared')['id']==job['id']
    return job


# 通过商品库的采集入口为全部目标生成回执。
def capture_all(env,job,location='10001',other_sellers=False):
    c,*_=env
    receipts={}
    for target in job['report']['source_targets']:
        html=page(target['asin'],offer(price='85.49',original='89.99')).replace('10001',location)
        html += '<h1 id="productTitle">Wood chair</h1>'
        if other_sellers:
            row='<div id="aod-offer"><div id="aod-offer-heading">New</div>'+offer(price='20.00')+'</div>'
            html += '<div id="aod-offer-list">'+row*2+'</div>'
        response=c.post(f"/api/products/{target['listing_id']}/source-capture/browser",json={
            'variant_sku':target['sku'],'source_url':f"https://www.amazon.com/dp/{target['asin']}",'html':html})
        assert response.status_code==200,response.text
        receipts[target['platform_sku']]=response.json()['capture_id']
    return receipts


# 复用已回传商品库的浏览器报价，避免二次采集。
@pytest.mark.parametrize('other_sellers', [False, True])
def test_catalog_browser_quotes_are_used_without_a_second_collection(amazon,monkeypatch,other_sellers):
    c,catalog,_,_,b,base,_=amazon
    job=begin(amazon)
    captures=capture_all(amazon,job,other_sellers=other_sellers)
    # 若资料生成绕过共享回执重复采集则令用例失败。
    def fail(*args,**kwargs):raise AssertionError('Filling must not start a separate Amazon browser')
    monkeypatch.setattr('catalog.images.fetch_amazon_page',fail)
    monkeypatch.setattr('catalog.amazon_browser.fetch_page',fail)
    ai=AI()
    ready=resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],captures,ai=ai,schedule=False)
    assert ready['state']=='queued'
    assert resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],captures,ai=ai,schedule=False)['id']==job['id']
    run_job(catalog,c.app.state.walmart_publisher,job['id'],ai)
    status=c.get(base+'/generation').json()['job']
    assert status['state']=='complete',status
    doc=c.get(base).json()
    assert all(row['orderable']['price']==110.99 for row in doc['rows'])
    assert all(row['source_collection']['method']=='browser' for row in status['report']['rows'].values())
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0]==2


# 无关商品、无效地区或缺失的回执不能串用。
@pytest.mark.parametrize('invalid', ['wrong_sku','wrong_postcode','missing','missing_record','other_actor'])
def test_unrelated_or_stale_sources_cannot_resume_filling(amazon,invalid):
    c,catalog,_,_,b,base,_=amazon
    job=begin(amazon)
    captures=capture_all(amazon,job,'98101' if invalid=='wrong_postcode' else '10001')
    keys=list(captures)
    if invalid=='missing':captures.pop(keys[0])
    if invalid=='wrong_sku':captures[keys[0]]=captures[keys[1]]
    if invalid=='missing_record':captures[keys[0]]='missing-capture'
    with pytest.raises(HTTPException) as error:
        resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],captures,
                       actor_id=999 if invalid=='other_actor' else None,ai=AI(),schedule=False)
    assert error.value.status_code==409
    assert c.get(base+'/generation').json()['job']['state']=='awaiting_sources'


@pytest.mark.parametrize('older,other_collector', [(False, True), (True, False), (True, True)])
def test_same_product_receipts_are_shared_across_collectors_and_runs(amazon, older, other_collector):
    from datetime import datetime
    c,catalog,_,_,batch,base,_=amazon
    job=begin(amazon)
    receipts=capture_all(amazon,job)
    with catalog.connect() as db:
        if other_collector:
            # The receipt owner differs from the employee resuming this job.
            db.execute('UPDATE source_captures SET actor_id=999')
        if older:
            # Simulate a new run created against already captured catalog data.
            # Its baseline is the current source, and captures predate this run.
            last=db.execute('SELECT max(captured_at) FROM source_captures').fetchone()[0]
            started=int(datetime.fromisoformat(last).timestamp()*1000)+1
            report=json.loads(db.execute('SELECT report_json FROM listing_generation_jobs WHERE id=?',
                                         (job['id'],)).fetchone()[0])
            report['source_digests']={lid:db.execute('SELECT digest FROM current_listings WHERE id=?',
                (lid,)).fetchone()[0] for lid in report['source_digests']}
            db.execute('UPDATE listing_generation_jobs SET started_at=?,report_json=? WHERE id=?',
                       (started,json.dumps(report),job['id']))
    ai=AI()
    ready=resume_sources(catalog,c.app.state.walmart_publisher,batch['id'],job['id'],receipts,ai=ai,schedule=False)
    assert ready['state']=='queued'
    run_job(catalog,c.app.state.walmart_publisher,job['id'],ai)
    status=c.get(base+'/generation').json()['job']
    assert status['state']=='complete',status
    for sku,receipt in receipts.items():
        assert status['report']['rows'][sku]['source_collection']['capture_id']==receipt
    assert all(row['orderable']['price']==110.99 for row in c.get(base).json()['rows'])
    with catalog.connect() as db:
        assert db.execute('SELECT count(1) FROM source_captures').fetchone()[0]==len(receipts)


# 浏览器回传不能覆盖期间的人工草稿改动。
def test_concurrent_draft_edit_cannot_be_overwritten_by_browser_collection(amazon):
    c,catalog,_,_,b,base,_=amazon
    job=begin(amazon);captures=capture_all(amazon,job)
    doc=c.get(base).json();doc['rows'][0]['orderable']['price']=333
    assert c.patch(base,json={k:doc[k] for k in ('revision','version','rows')}).status_code==200
    with pytest.raises(HTTPException,match='其他操作修改'):
        resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],captures,ai=AI(),schedule=False)
    assert c.get(base).json()['rows'][0]['orderable']['price']==333


# 邮编失效后允许人工完成采集并恢复原任务。
def test_invalid_zip_then_manual_capture_can_resume_same_job(amazon,monkeypatch):
    c,catalog,_,_,b,base,_=amazon
    job=begin(amazon)
    capture_all(amazon,job,'98101')
    receipts=capture_all(amazon,job)
    resumed=resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],receipts,ai=AI(),schedule=False)
    assert resumed['state']=='queued'


# 通过 HTTP 启动生成时可复用采集结果并取消等待。
def test_http_generation_uses_shared_capture_and_can_cancel_wait(amazon,monkeypatch):
    import catalog.listing_generation_jobs as jobs
    c,catalog,_,_,b,base,_=amazon
    monkeypatch.setattr(jobs,'ListingAIClient',AI)
    result=c.post(base+'/generation')
    assert result.status_code==200,result.text
    job=result.json()
    assert job['state']=='awaiting_sources'
    assert c.post(base+f"/generation/{job['id']}/sources",json={'captures':{}}).status_code==409
    stopped=c.post(base+f"/generation/{job['id']}/cancel-sources")
    assert stopped.status_code==200 and stopped.json()['state']=='interrupted'
    retry=c.post(base+'/generation').json()
    assert retry['id']!=job['id'] and retry['state']=='awaiting_sources'


def test_catalog_changes_and_newer_receipts_do_not_stop_generation(amazon):
    c,catalog,_,_,b,base,_=amazon
    job=begin(amazon)
    receipts=capture_all(amazon,job)
    target=job['report']['source_targets'][0]
    response=c.post(f"/api/products/{target['listing_id']}/source-capture/browser",json={
        'variant_sku':target['sku'],'source_url':f"https://www.amazon.com/dp/{target['asin']}",
        'html':page(target['asin'],offer(price='95.49',original='99.99'))})
    assert response.status_code==200, response.text
    ai=AI()
    resumed=resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],receipts,ai=ai,schedule=False)
    assert resumed['state']=='queued'
    run_job(catalog,c.app.state.walmart_publisher,job['id'],ai)
    assert c.get(base+'/generation').json()['job']['state']=='complete'
    rows = {r['platform_sku']:r for r in c.get(base).json()['rows']}
    assert rows[target['platform_sku']]['orderable']['price']==122.99


# 邮编已核验但无价格时必须报告缺价。
def test_missing_price_report_does_not_claim_postal_verification_means_price_success(amazon):
    c,catalog,_,_,b,base,_=amazon
    job=begin(amazon);receipts={}
    for target in job['report']['source_targets']:
        response=c.post(f"/api/products/{target['listing_id']}/source-capture/browser",json={
            'variant_sku':target['sku'],'source_url':f"https://www.amazon.com/dp/{target['asin']}",
            'html':page(target['asin'],offer(price='unavailable',original='unavailable'))})
        assert response.status_code == 200
        receipts[target['platform_sku']]=response.json()['capture_id']
    ai=AI()
    resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],receipts,ai=ai,schedule=False)
    run_job(catalog,c.app.state.walmart_publisher,job['id'],ai)
    report=c.get(base+'/generation').json()['job']['report']
    assert all('本轮未取得可用价格' in row['source_collection']['message'] for row in report['rows'].values())


# 进度必须可从服务端恢复。
# 同一行重复回执或其他任务的回执都不能使已处理数增加。
# 分段采集进度按归属持久化，同一子项只计一次。
def test_partial_progress_is_durable_scoped_and_counted_once(amazon):
    c,_,_,_,_,base,_=amazon
    job=begin(amazon)
    first,second=job['report']['source_targets']
    url=f"/api/products/{first['listing_id']}/source-capture/browser"
    body=dict(variant_sku=first['sku'],source_url='https://www.amazon.com/dp/'+first['asin'],
              html=page(first['asin'],offer()))
    headers={'X-Generation-Job':job['id'],'X-Generation-SKU':first['platform_sku'], 'X-Generation-Session':'a'*32}
    c.post(base+f"/generation/{job['id']}/source-session/claim",headers=headers).raise_for_status()
    # 重新读取生成报告中已持久化的采集进度。
    def saved():
        return c.get(base+'/generation').json()['job']['report']['collected_sources']
    assert c.post(url,json=body,headers=headers|{'X-Generation-SKU':second['platform_sku']}).status_code==409
    c.post(url,json=body|{'html':body['html'].replace('10001','98101')},headers=headers).raise_for_status()
    assert saved()=={}
    for _ in range(2):
        result=c.post(url,json=body,headers=headers)
        result.raise_for_status()
        assert saved()=={first['platform_sku']:result.json()['capture_id']}
    c.post(base+f"/generation/{job['id']}/cancel-sources",headers=headers).raise_for_status()
    assert len(saved())==1


# 旧图文可跨任务复用，先生成有资料的行，再补采缺少标题的行。
@pytest.mark.parametrize('cached_count', [1, 2])
def test_generation_reuses_catalog_and_requests_only_missing_skus(amazon, cached_count, monkeypatch):
    from catalog.source_capture import amazon_source, save_capture
    c, catalog, _, _, batch, base, _ = amazon
    rows = c.get(base).json()['rows']
    publisher = c.app.state.walmart_publisher
    for row in rows[:cached_count]:
        sku = row['source_sku']
        listing = catalog.get(row['listing_id'])
        asin = next(v['asin'] for v in listing['variants'] if v['sku'] == sku)
        quote = amazon_source(page(asin, offer(original='89.99')), asin)
        quote['listing_facts'] = {'content.copy': {'title': 'Wood chair'}}
        with catalog.connect() as db:
            save_capture(catalog, db, row['listing_id'], sku, asin, quote, None,
                         f'https://www.amazon.com/dp/{asin}', 'browser',
                         observed_at='2020-01-01T00:00:00+00:00')
    job = start_job(catalog, publisher, batch['id'], ai=AI(), schedule=False)
    cached = {row['platform_sku'] for row in rows[:cached_count]}
    assert set(job['report']['rows']) == cached
    assert {t['platform_sku'] for t in job['report']['source_targets']} == {
        r['platform_sku'] for r in rows[cached_count:]}
    calls = []
    def unexpected_fetch(*args):
        """记录生成阶段误触发的外部商品页请求。"""
        calls.append(args)
        raise AssertionError('资料已在商品库中')
    monkeypatch.setattr('catalog.images.fetch_amazon_page', unexpected_fetch)
    if cached_count < len(rows):
        assert job['state'] == 'queued'
        run_job(catalog, publisher, job['id'], AI())
        job = c.get(base + '/generation').json()['job']
        assert job['state'] == 'awaiting_sources'
        assert {sku for sku, entry in job['report']['rows'].items()
                if entry['state'] in ('complete', 'review')} == cached
        receipts = capture_all(amazon, job)
        job = resume_sources(catalog, publisher, batch['id'], job['id'], receipts, ai=AI(), schedule=False)
    assert job['state'] == 'queued'
    run_job(catalog, publisher, job['id'], AI())
    final = c.get(base + '/generation').json()['job']
    assert final['state'] == 'complete' and not calls
    assert all(final['report']['rows'][sku]['source_collection']['method'] == 'catalog' for sku in cached)
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0] == len(rows)


def test_keepa_does_not_hide_web_copy_or_supply_missing_images(amazon):
    from catalog.listing_shared_collection import plan_amazon_sources
    from catalog.amazon_pricing import latest_capture
    from catalog.source_capture import save_capture
    c, catalog, _, _, _, base, _ = amazon
    basis = c.get(base).json()['basis']
    item, other = basis['items']
    child = item['variants'][0]
    other['variants'][0]['content']['images'] = []
    lid = item['listing_id']
    product = catalog.get(lid)
    with catalog.connect() as db:
        for method, data in [('browser', {'delivery_location': '10001',
                'listing_facts': {'content.copy': {'title': 'Child chair'}}}), ('keepa', {})]:
            save_capture(catalog, db, lid, child['sku'], child['asin'], dict(data, asin=child['asin']),
                         None, '', method, sync_to_catalog=False)
        assert json.loads(latest_capture(db, lid, product, child)[0])['method'] == 'keepa'
        targets, rows = plan_amazon_sources(db, basis, {}, {})
    assert rows[child['platform_sku']]['source_collection']['facts']['content.copy']['title'] == 'Child chair'
    assert [t['missing'] for t in targets] == [['文案', '图片']]


def test_common_parent_copy_only_fills_blanks_without_crossing_color_or_price():
    from catalog.listing_shared_collection import common_copy, copy_gaps, has_listing_content
    parent = {'title': 'Red chair', 'description': 'Folding wood frame', 'features': ['Red finish']}
    shared = common_copy(dict(asin='B000000001', copy=parent, variants=[
        dict(asin='B000000001', copy=parent),
        dict(asin='B000000002', copy=dict(parent, title='Blue chair', features=['Blue finish'])),
        dict(asin='B000000003', copy={'title': 'Green chair'})]))
    content = {'copy': {'title': 'Green chair'}}
    facts = copy_gaps(content, {}, shared)
    assert facts == {'content.copy': {'description': 'Folding wood frame'}}
    assert has_listing_content(content, facts)
    assert not has_listing_content({}, facts)
    assert copy_gaps(content, {'content.copy': {'description': 'Green version'}}, shared)['content.copy']['description'] == 'Green version'


def test_graphics_capture_does_not_overwrite_operator_price(amazon):
    c, catalog, _, _, batch, base, _ = amazon
    doc = c.get(base).json()
    doc['rows'][0]['orderable']['price'] = 123.45
    c.patch(base, json={k: doc[k] for k in ('revision','version','rows')}).raise_for_status()
    job = begin(amazon)
    receipts = capture_all(amazon, job)
    resume_sources(catalog, c.app.state.walmart_publisher, batch['id'], job['id'], receipts,
                   ai=AI(), schedule=False)
    assert [r['orderable']['price'] for r in c.get(base).json()['rows']] == [123.45, 110.99]


# 升级时终止仍等待全量回执的旧清单，下次生成使用已经采集入库的子项。
def test_legacy_waiting_job_replans_from_saved_catalog(amazon):
    c, catalog, _, _, batch, base, _ = amazon
    old = begin(amazon)
    first, second = old['report']['source_targets']
    capture_all(amazon, {'report': {'source_targets': [first]}})
    report = old['report'].copy()
    report['source_policy'] = 'catalog_first'
    with catalog.connect() as db:
        db.execute('UPDATE listing_generation_jobs SET report_json=? WHERE id=?',
                   (json.dumps(report), old['id']))
    assert c.get(base + '/generation').json()['job']['state'] == 'interrupted'
    new = start_job(catalog, c.app.state.walmart_publisher, batch['id'], ai=AI(), schedule=False)
    assert new['id'] != old['id']
    assert new['report']['source_targets'] == [second]


# 模拟两台使用同一账号的设备，查看、重复领取、迟到回执和取消都不能打断原页面。
def test_second_device_only_observes_and_expired_session_can_resume(amazon):
    from catalog.prelisting import encoded
    c, catalog, _, _, batch, base, _ = amazon
    job = begin(amazon)
    url = base + '/generation/' + job['id']
    first, second = job['report']['source_targets']
    a, b = ({'X-Generation-Session': char * 32} for char in ('a', 'b'))

    def capture(target, device):
        """模拟由指定执行页面交回带任务身份的商品页。"""
        return c.post(f"/api/products/{target['listing_id']}/source-capture/browser", json={
            'variant_sku': target['sku'], 'source_url': 'https://www.amazon.com/dp/' + target['asin'],
            'html': page(target['asin'], offer())}, headers=device | {
                'X-Generation-Job': job['id'], 'X-Generation-SKU': target['platform_sku']})

    assert capture(first, {}).status_code == 409
    c.post(url + '/source-session/claim', headers=a).raise_for_status()
    with catalog.connect() as db:
        db.execute("UPDATE listing_generation_jobs SET updated_at=1 WHERE id=?", (job['id'],))
    observed = c.get(base+'/generation').json()['job']
    assert observed['state'] == 'awaiting_sources' and observed['report']['source_busy']
    assert 'source_lease' not in observed['report']
    with catalog.connect() as db:
        assert db.execute('SELECT updated_at FROM listing_generation_jobs WHERE id=?',(job['id'],)).fetchone()[0] == 1
    c.post(base+'/prepare').raise_for_status()
    assert c.post(url+'/source-session/claim', headers=b).status_code == 409
    assert c.post(url+'/cancel-sources', headers=b).status_code == 409
    assert c.post(url+'/sources', json={'captures': {}}, headers=b).status_code == 409
    assert capture(first, b).status_code == 409
    c.post(url+'/source-session/renew', headers=a).raise_for_status()
    receipt = capture(first, a).json()['capture_id']
    summary = c.get('/api/prelisting/generation-progress',params={'ids': batch['id']}).json()[batch['id']]
    assert summary == dict(state='awaiting_sources', sources=1, filled=0, total=2)
    with catalog.connect() as db:
        report = json.loads(db.execute('SELECT report_json FROM listing_generation_jobs WHERE id=?',(job['id'],)).fetchone()[0])
        report['source_lease']['until'] = 0
        db.execute('UPDATE listing_generation_jobs SET report_json=? WHERE id=?',(encoded(report), job['id']))
    claim = c.post(url+'/source-session/claim', headers=b).json()
    assert claim['completed'] == {first['platform_sku']: receipt}
    assert capture(second, a).status_code == 409
    assert c.post(url+'/source-session/release', headers=a).status_code == 409
    second_receipt = capture(second, b).json()['capture_id']
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0] == 2
    receipts = claim['completed'] | {second['platform_sku']: second_receipt}
    resume_sources(catalog, c.app.state.walmart_publisher, batch['id'], job['id'], receipts,
                   ai=AI(), schedule=False, token=b['X-Generation-Session'])
    run_job(catalog, c.app.state.walmart_publisher, job['id'], AI())
    assert c.get('/api/prelisting/generation-progress',params={'ids': batch['id']}).json()[batch['id']] == dict(
        state='complete', sources=2, filled=2, total=2)


# 五个真实测试账号同时领取独立批次；一台设备失联时其余四批继续交回各自的 SKU。
def test_five_operators_collect_independently_and_recover_one_session(publishing, monkeypatch):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    import httpx
    from catalog.app import create_app
    from catalog.models import ImportBundle
    from test_auth import ORIGIN, PASSWORD, login
    from test_prelisting import create, inputs, product

    c, catalog, *_ = publishing
    goods = [product(index, brand='NewBrand') for index in range(90, 95)]
    catalog.ingest(ImportBundle(namespace='five-operators', label='test', listings=goods))
    with catalog.connect() as db:
        ids = {json.loads(row['data_json'])['asin']: row['id'] for row in db.execute('SELECT id,data_json FROM current_listings')}
    batches = [create(c, inputs(c, filters=None, listing_ids=[ids[good.asin]]))[0] for good in goods]
    monkeypatch.setenv('CATALOG_AUTH_ENABLED', '1')
    monkeypatch.setenv('CATALOG_PUBLIC_ORIGIN', ORIGIN)
    team = create_app(catalog.path)
    team.state.walmart_publisher = c.app.state.walmart_publisher
    monkeypatch.setattr('catalog.listing_generation_jobs.schedule_job', lambda *args: True)
    clients = []
    for index in range(5):
        name = f'operator{index}'
        team.state.auth.create_user(name, PASSWORD, 'editor', temporary=False)
        clients.append(login(team, name)[0])

    async def work(index, http, barrier):
        """五个请求同时入场，首位模拟中断，其余设备完成采集交接。"""
        client, batch = http[index], batches[index]
        base = f"/api/prelisting/batches/{batch['id']}/walmart/generation"
        await asyncio.wait_for(barrier.wait(), timeout=15)
        started = await client.post(base)
        started.raise_for_status()
        job = started.json()
        target, = job['report']['source_targets']
        assert target['asin'] == goods[index].asin
        url = base + '/' + job['id']
        headers = {'X-Generation-Session': str(index) * 32}
        (await client.post(url + '/source-session/claim', headers=headers)).raise_for_status()
        await asyncio.wait_for(barrier.wait(), timeout=15)
        page_result = await client.post(f"/api/products/{target['listing_id']}/source-capture/browser",
            headers=headers | {'X-Generation-Job': job['id'], 'X-Generation-SKU': target['platform_sku']},
            json=dict(variant_sku=target['sku'], source_url='https://www.amazon.com/dp/'+target['asin'],
                      html=page(target['asin'], offer())))
        page_result.raise_for_status()
        receipts = {target['platform_sku']: page_result.json()['capture_id']}
        if index:
            resumed = await client.post(url+'/sources', headers=headers, json={'captures': receipts})
            assert resumed.json()['state'] == 'queued', resumed.text
        return url, receipts

    async def run_five():
        """在同一个 ASGI 事件循环并发发送五个独立用户会话，与实际服务的连接模型一致。"""
        http = [httpx.AsyncClient(transport=httpx.ASGITransport(app=team), base_url=ORIGIN,
                                  cookies=dict(client.cookies), headers=dict(client.headers)) for client in clients]
        barrier = asyncio.Barrier(5)
        try:
            return await asyncio.gather(*(work(i, http, barrier) for i in range(5)))
        finally:
            for client in http:
                await client.aclose()

    def fill(result):
        """用测试模型执行一批生成、逐 SKU 保存与最终校验。"""
        endpoint, _ = result
        run_job(catalog, team.state.walmart_publisher, endpoint.split('/')[-1], AI())

    try:
        results = asyncio.run(run_five())
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(fill, results[1:]))
        summary = clients[0].get('/api/prelisting/generation-progress', params={'ids': [b['id'] for b in batches]}).json()
        assert [summary[b['id']]['state'] for b in batches] == ['awaiting_sources'] + ['complete'] * 4
        assert [summary[b['id']]['filled'] for b in batches] == [0, 1, 1, 1, 1]
        assert all(v['sources'] == 1 for v in summary.values())
        url, receipts = results[0]
        assert clients[1].post(url+'/cancel-sources').status_code == 409
        with catalog.connect() as db:
            job_id = url.split('/')[-1]
            data = json.loads(db.execute('SELECT report_json FROM listing_generation_jobs WHERE id=?',(job_id,)).fetchone()[0])
            data['source_lease']['until'] = 0
            db.execute('UPDATE listing_generation_jobs SET report_json=? WHERE id=?', (json.dumps(data), job_id))
        header = {'X-Generation-Session': 'f' * 32}
        assert clients[0].post(url+'/source-session/claim',headers=header).json()['completed'] == receipts
        assert clients[0].post(url+'/sources',headers=header,json={'captures': receipts}).json()['state'] == 'queued'
        fill(results[0])
        final = clients[0].get('/api/prelisting/generation-progress', params={'ids': [b['id'] for b in batches]}).json()
        assert all(final[b['id']] == dict(state='complete', total=1, sources=1, filled=1) for b in batches)
    finally:
        for client in clients:
            client.close()
        team.state.catalog.close()


# 一个来源页变化时，替换或合并对应草稿，再从原任务的回执继续生成。
@pytest.mark.parametrize('existing', [True, False])
def test_live_variant_replaces_or_merges_and_resumes(amazon, existing):
    c,catalog,_,_,b,base,_ = amazon
    job = begin(amazon)
    old, other = job['report']['source_targets']
    asin = other['asin'] if existing else 'B0ABCD0001'
    token = 'a' * 32
    from urllib.parse import quote
    headers = {'X-Generation-Job':job['id'], 'X-Generation-SKU':quote(old['platform_sku']), 'X-Generation-Session':token}
    assert c.post(f"{base}/generation/{job['id']}/source-session/claim", headers=headers).status_code == 200
    url = f"/api/products/{old['listing_id']}/source-capture/replacement/{asin}"
    html = page(asin, offer(price='85.49', original='89.99')) + '<h1 id="productTitle">Current chair</h1>'
    response = c.post(url,headers=headers,json=dict(variant_sku=old['sku'],source_url=f'https://www.amazon.com/dp/{asin}',html=html))
    assert response.status_code == 200, response.text
    assert response.json()['merged'] is existing
    job = c.get(base+'/generation').json()['job']
    assert job['report']['total'] == (1 if existing else 2)
    rows = c.get(base).json()['rows']
    assert old['platform_sku'] not in {r['platform_sku'] for r in rows}
    counts = c.get('/api/prelisting/generation-progress', params={'ids':b['id'], 'include_checks':'true'}).json()[b['id']]
    assert counts['products'] == len({r['listing_id'] for r in rows})
    assert counts['skus'] == counts['generation']['total'] == len(rows)
    assert counts['checked'] == counts['passed'] == 0
    new_sku = response.json()['platform_sku']
    captures = job['report']['collected_sources']
    assert new_sku in captures
    deferred = {} if existing else {other['platform_sku']:'页面暂时不可用'}
    resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],captures,ai=AI(),token=token,deferred=deferred,schedule=False)
    run_job(catalog,c.app.state.walmart_publisher,job['id'],AI())
    done = c.get(base+'/generation').json()['job']
    assert done['state']=='complete', done
    assert done['report']['rows'][new_sku]['source_collection']['asin']==asin
    if not existing:
        assert done['report']['rows'][other['platform_sku']]['preparation_state']=='needs_review'


def test_previous_parent_selection_keeps_only_its_original_identity():
    """原来选中的 Amazon 单品新增子项后，旧批次仍只选择原 SKU 与 ASIN 的组合。"""
    from catalog.prelisting import selected_variant_keys
    parent = dict(source='Amazon_CA', sku='old-sku', asin='B0H4GLVB5T')
    new_child = dict(sku='new-sku', asin='B0CDKN9FH1')
    original = dict(sku=parent['sku'], asin=parent['asin'])
    assert selected_variant_keys(parent | {'variants':[original, new_child]}, ['__parent__']) == {'old-sku'}
    assert selected_variant_keys(parent | {'variants':[new_child]}, ['__parent__']) == {'__parent__'}


def test_collect_only_finishes_without_model_or_dispatch(amazon, monkeypatch):
    c,catalog,_,_,batch,base,_=amazon
    def forbidden(*args, **kwargs):
        pytest.fail('单独采集不能启动 AI')
    monkeypatch.setattr('catalog.listing_generation_jobs.schedule_job',forbidden)
    monkeypatch.setattr('catalog.listing_generation_jobs.ListingAIClient',forbidden)
    response=c.post(base+'/generation',json={'mode':'collect'})
    assert response.status_code==200,response.text
    job=response.json()
    assert job['state']=='awaiting_sources'
    captures=capture_all(amazon,job)
    finished=resume_sources(catalog,c.app.state.walmart_publisher,batch['id'],job['id'],captures)
    assert finished['state']=='complete' and finished['report']['source_mode']=='collect'
    assert all(r['state']=='pending' for r in finished['report']['rows'].values())
    assert all(r['orderable']['price']==110.99 for r in c.get(base).json()['rows'])
    reused=c.post(base+'/generation',json={'mode':'collect'}).json()
    assert reused['state']=='complete' and not reused['report']['source_targets']


def test_fill_only_bypasses_browser_and_rejects_invalid_scope(amazon, monkeypatch):
    c,catalog,_,_,batch,base,_=amazon
    sku=c.get(base).json()['rows'][0]['platform_sku']
    monkeypatch.setattr('catalog.listing_generation_jobs.schedule_job',lambda *a:None)
    for skus in ([], [sku,sku], ['unknown']):
        assert c.post(base+'/generation',json={'mode':'fill','skus':skus}).status_code==422
    result=c.post(base+'/generation',json={'mode':'fill','skus':[sku]})
    assert result.status_code==200,result.text
    job=result.json()
    assert job['state']=='queued' and job['report']['source_targets']==[]
    assert list(job['report']['rows'])==[sku]
    assert c.post(base+'/generation',json={'mode':'fill'}).status_code==409
    monkeypatch.setattr('catalog.images.fetch_amazon_page_with_verification',lambda *a:pytest.fail('unexpected browser'))
    monkeypatch.setattr('catalog.source_images.recover_imported_images',lambda *a:pytest.fail('unexpected recapture'))
    run_job(catalog,c.app.state.walmart_publisher,job['id'],AI())
    assert c.get(base+'/generation').json()['job']['state']=='complete'


def test_legacy_waiting_job_can_finish_collection_without_doing_ai(amazon, monkeypatch):
    c,catalog,_,_,batch,base,_=amazon
    job=begin(amazon)
    receipts=capture_all(amazon,job)
    monkeypatch.setattr('catalog.listing_generation_jobs.schedule_job',lambda *args:pytest.fail('scheduled AI'))
    finished=resume_sources(catalog,c.app.state.walmart_publisher,batch['id'],job['id'],receipts,collect_only=True)
    assert finished['state']=='complete'
    assert finished['report']['source_mode']=='collect'
    assert not c.get(base+'/generation').json()['job']['report'].get('source_busy')


def test_inline_change_of_existing_quote_survives_selected_ai(amazon):
    c,catalog,_,_,batch,base,_=amazon
    publisher=c.app.state.walmart_publisher
    job=start_job(catalog,publisher,batch['id'],source_mode='collect')
    receipts=capture_all(amazon,job)
    resume_sources(catalog,publisher,batch['id'],job['id'],receipts)
    doc=c.get(base).json()
    sku=doc['rows'][0]['platform_sku']
    data={k:doc[k] for k in ('revision','version','rows')}
    data['amazon_costs']={sku:dict(original_price='80.00',shipping_fee='15.00')}
    saved=c.patch(base,json=data)
    assert saved.status_code==200,saved.text
    assert saved.json()['rows'][0]['orderable']['price']==114.99
    ai=AI()
    job=start_job(catalog,publisher,batch['id'],ai=ai,schedule=False,source_mode='fill',skus=[sku])
    run_job(catalog,publisher,job['id'],ai)
    result=c.get(base).json()
    assert c.get(base+'/generation').json()['job']['state']=='complete'
    assert result['rows'][0]['orderable']['price']==114.99
    assert result['source_price_reviews'][sku]['shipping_fee']=='15.00'
    assert result['rows'][1]==saved.json()['rows'][1]

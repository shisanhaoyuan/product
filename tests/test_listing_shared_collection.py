# 用本轮浏览器回执恢复生成，再替换为过期或其他商品的采集记录，验证复用与拒绝两条路径。
import json
import pytest
from fastapi import HTTPException

from catalog.listing_generation_jobs import start_job, run_job
from catalog.listing_shared_collection import resume_sources
from test_listing_generation import AI, generation_image_downloads
from test_listing_price_review import amazon
from test_walmart_publishing import publishing
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault
from test_source_capture import page, offer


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
    assert all(row['orderable']['price']==107.99 for row in doc['rows'])
    assert all(row['source_collection']['method']=='browser' for row in status['report']['rows'].values())
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0]==2


# 过期来源或无关商品不能恢复本轮填充。
@pytest.mark.parametrize('invalid', ['old','wrong_sku','wrong_postcode','missing','other_actor','superseded'])
def test_unrelated_or_stale_sources_cannot_resume_filling(amazon,invalid):
    c,catalog,_,_,b,base,_=amazon
    job=begin(amazon)
    captures=capture_all(amazon,job,'98101' if invalid=='wrong_postcode' else '10001')
    keys=list(captures)
    if invalid=='missing':captures.pop(keys[0])
    if invalid=='wrong_sku':captures[keys[0]]=captures[keys[1]]
    if invalid=='old':
        with catalog.connect() as db:
            db.execute('UPDATE source_captures SET captured_at=?',('2000-01-01T00:00:00+00:00',))
    if invalid=='superseded':capture_all(amazon,job)
    with pytest.raises(HTTPException) as error:
        resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],captures,
                       actor_id=999 if invalid=='other_actor' else None,ai=AI(),schedule=False)
    assert error.value.status_code==409
    assert c.get(base+'/generation').json()['job']['state']=='awaiting_sources'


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


# 两次采集之间的商品库变更应被识别。
def test_changed_catalog_between_captures_is_not_silently_accepted(amazon):
    c,catalog,_,_,b,base,_=amazon
    job=begin(amazon)
    receipts=capture_all(amazon,job)
    # A manual source mutation breaks the capture-only digest chain.
    with catalog.connect() as db:
        row=db.execute('SELECT id,data_json FROM source_captures LIMIT 1').fetchone()
        record=json.loads(row['data_json']);record['source_digest_before']='different-source'
        db.execute('UPDATE source_captures SET data_json=? WHERE id=?',(json.dumps(record),row['id']))
    with pytest.raises(HTTPException,match='其他操作修改'):
        resume_sources(catalog,c.app.state.walmart_publisher,b['id'],job['id'],receipts,ai=AI(),schedule=False)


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
    headers={'X-Generation-Job':job['id'],'X-Generation-SKU':first['platform_sku']}
    # 重新读取生成报告中已持久化的采集进度。
    def saved():
        return c.get(base+'/generation').json()['job']['report']['collected_sources']
    c.post(url,json=body,headers=headers|{'X-Generation-SKU':second['platform_sku']}).raise_for_status()
    c.post(url,json=body|{'html':body['html'].replace('10001','98101')},headers=headers).raise_for_status()
    assert saved()=={}
    for _ in range(2):
        result=c.post(url,json=body,headers=headers)
        result.raise_for_status()
        assert saved()=={first['platform_sku']:result.json()['capture_id']}
    c.post(base+f"/generation/{job['id']}/cancel-sources").raise_for_status()
    assert len(saved())==1


# 旧回执可跨生成任务复用，未取得同 SKU 报价的商品独立补采，补采后原样交接到 AI。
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
        assert job['state'] == 'awaiting_sources'
        receipts = capture_all(amazon, job)
        job = resume_sources(catalog, publisher, batch['id'], job['id'], receipts, ai=AI(), schedule=False)
    assert job['state'] == 'queued'
    run_job(catalog, publisher, job['id'], AI())
    final = c.get(base + '/generation').json()['job']
    assert final['state'] == 'complete' and not calls
    assert all(final['report']['rows'][sku]['source_collection']['method'] == 'catalog' for sku in cached)
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0] == len(rows)


# 升级时终止仍等待全量回执的旧清单，下次生成使用已经采集入库的子项。
def test_legacy_waiting_job_replans_from_saved_catalog(amazon):
    c, catalog, _, _, batch, base, _ = amazon
    old = begin(amazon)
    first, second = old['report']['source_targets']
    capture_all(amazon, {'report': {'source_targets': [first]}})
    report = old['report'].copy()
    report.pop('source_policy')
    with catalog.connect() as db:
        db.execute('UPDATE listing_generation_jobs SET report_json=? WHERE id=?',
                   (json.dumps(report), old['id']))
    assert c.get(base + '/generation').json()['job']['state'] == 'interrupted'
    new = start_job(catalog, c.app.state.walmart_publisher, batch['id'], ai=AI(), schedule=False)
    assert new['id'] != old['id']
    assert new['report']['source_targets'] == [second]

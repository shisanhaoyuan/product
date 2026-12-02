# 以采集回执把浏览器结果交给本轮生成。
# 前端的已处理数量用于展示，恢复任务时还要逐项校验。
from .amazon_markets import source_market, location_matches
"""Consume this filling run's catalog captures without starting another browser session."""
import json
import re
import time
from datetime import datetime, timezone

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .database import write_lock
from .prelisting import encoded


# 生成任务恢复所需的逐项来源采集回执。
class SourceReceipts(BaseModel):
    captures: dict[str, str] = Field(max_length=5000)


# 判断是否有足以生成文案的来源事实。标题外可使用描述、卖点或结构化参数，三者无需全部存在。
def has_listing_content(content, facts=None):
    from .listing_generation import empty
    saved = facts or {}
    copy = content.get('copy') or {}
    extra = saved.get('content.copy') or {}
    return (any(not empty(c.get('title')) for c in (copy, extra))
            and (any(not empty(c.get(k)) for c in (copy, extra) for k in ('features', 'description'))
                 or not empty(content.get('attributes')) or not empty(saved.get('content.attributes'))))


# 按每个可编辑子项检查库内报价、资料和图库；保存可复用的证据，让执行线程无需再次访问商品页。
def plan_amazon_sources(db, basis, statuses, price_reviews):
    from .amazon_pricing import latest_capture
    from .walmart_publishing import EDITABLE
    targets, rows = [], {}
    for item in basis['items']:
        if item['source'] not in ('Amazon', 'Amazon_CA'):
            continue
        lid = item['listing_id']
        product = json.loads(db.execute('SELECT data_json FROM current_listings WHERE id=?', (lid,)).fetchone()[0])
        market = source_market(item['source'])
        for variant in item['variants']:
            sku, asin = variant['platform_sku'], variant['asin']
            if statuses.get(sku, {}).get('status', 'unsubmitted') not in EDITABLE:
                continue
            record = latest_capture(db, lid, product, variant)
            quote = json.loads(record[0]) if record else {}
            if quote.get('asin') != asin or not location_matches(quote.get('delivery_location'), market):
                quote = {}
            facts = quote.get('listing_facts') or {}
            gallery = quote.get('image_collection') or {}
            content = variant.get('content') or {}
            # 亚马逊页面通常没有可核实的库存数量，缺库存交给库存校验，反复抓同一网页不能补出数量。
            needs_capture = ((variant.get('price') is None and sku not in price_reviews)
                             or not has_listing_content(content, facts)
                             or not (content.get('images') or gallery.get('images')))
            if needs_capture and re.fullmatch('[A-Z0-9]{10}', asin or ''):
                targets.append(dict(platform_sku=sku, listing_id=lid, sku=variant.get('capture_sku') or '',
                                    asin=asin, marketplace=market))
            else:
                collection = dict(state='catalog', method='catalog', asin=asin, facts=facts,
                                  image_collection=gallery, capture_id=quote.get('capture_id'),
                                  message=('缺少可定位的 ASIN，请核对该商品的来源资料' if needs_capture
                                           else '使用商品库已保存的同 SKU 资料'))
                rows[sku] = dict(state='pending', issues=[], fields={}, rounds=[], source_collection=collection)
    return targets, rows


# 浏览器必须先通过服务端领取任务；旧页面或迟到请求不能绕过设备间互斥。
def check_source_lease(report, token):
    lease = report.get('source_lease')
    if not lease:
        raise HTTPException(409, '请刷新页面并继续补采，先领取本批次的采集执行权')
    if lease['token'] != token or lease['until'] <= time.time():
        raise HTTPException(409, '采集由另一页面执行或本页执行权已到期，请刷新进度')


# 同一事务内领取、续期或释放某批次的浏览器执行权。失联后其他页面可显式继续。
def source_lease(db, bid, jid, actor_id, token, action):
    if not re.fullmatch('[a-f0-9]{32}', token or ''):
        raise HTTPException(422, '无效的采集会话')
    job = db.execute('SELECT * FROM listing_generation_jobs WHERE batch_id=? AND id=?', (bid, jid)).fetchone()
    if not job or job['actor_id'] != actor_id or job['state'] != 'awaiting_sources':
        raise HTTPException(409, '该采集任务已结束或属于其他操作者')
    report = json.loads(job['report_json'])
    lease = report.get('source_lease') or {}
    stamp = int(time.time())
    if action == 'claim':
        if lease.get('until', 0) > stamp and lease.get('token') != token:
            raise HTTPException(409, '另一页面正在采集，可在本页查看进度')
    elif action in ('renew', 'release'):
        if lease.get('token') != token or lease.get('until', 0) <= stamp:
            raise HTTPException(409, '本页已失去采集执行权，请刷新进度')
    else:
        raise HTTPException(422, '无效的采集操作')
    report['source_lease'] = dict(token=token, until=0 if action == 'release' else stamp + 120)
    db.execute('UPDATE listing_generation_jobs SET report_json=?,updated_at=? WHERE id=?',
               (encoded(report), stamp, jid))
    return {'completed': report.get('collected_sources', {})} if action == 'claim' else {}


# 在采集事务内核对操作人、任务和商品，将合格回执计入该 SKU 进度。
def record_source_progress(db,jid,platform_sku,actor_id,lid,sku,asin,capture):
    # Same transaction as the capture. Progress is informational; resume still verifies all receipts.
    job=db.execute("SELECT actor_id,report_json FROM listing_generation_jobs WHERE id=? AND state='awaiting_sources'",(jid,)).fetchone()
    if not job or job['actor_id']!=actor_id:
        return
    report=json.loads(job['report_json'])
    for target in report.get('source_targets',[]):
        if (target['platform_sku'],target['listing_id'],target['sku'],target['asin'])!=(platform_sku,lid,sku,asin):
            continue
        if location_matches(capture.get('delivery_location'),target.get('marketplace','US')):
            report.setdefault('collected_sources',{})[platform_sku]=capture['capture_id']
            db.execute('UPDATE listing_generation_jobs SET report_json=?,updated_at=? WHERE id=?',
                       (encoded(report),int(time.time()),jid))
        return


# 逐个校验回执的新旧、归属、邮编以及采集期间来源摘要的变化。
def checked_receipts(db, job, report, receipts):
    targets=report.get('source_targets',[])
    if set(receipts)!={t['platform_sku'] for t in targets}:
        raise HTTPException(409,'本轮采集尚未完成，请继续补采本批缺少资料的商品')
    result={}
    for target in targets:
        row=db.execute('SELECT * FROM source_captures WHERE id=?',
                       (receipts[target['platform_sku']],)).fetchone()
        if (not row or row['listing_id']!=target['listing_id'] or row['variant_sku']!=target['sku']
                or row['asin']!=target['asin'] or row['actor_id']!=job['actor_id']
                or datetime.fromisoformat(row['captured_at']).timestamp()*1000 < job['started_at']):
            raise HTTPException(409,'采集记录不属于本轮商品和操作者，请重新采集')
        # A concurrently captured quote must not silently replace the acknowledged one in pricing.
        # 生成必须使用操作员刚确认的那份报价；并发采集产生更新回执后，旧回执已经过期。
        newest=db.execute('SELECT id FROM source_captures WHERE listing_id=? AND asin=? ORDER BY captured_at DESC,id DESC LIMIT 1',
                          (target['listing_id'],target['asin'])).fetchone()
        if not newest or newest['id']!=row['id']:
            raise HTTPException(409,'采集记录已被更新，请重新采集后继续')
        quote=json.loads(row['data_json'])
        if quote.get('status') not in ('captured','partial') or not location_matches(quote.get('delivery_location'), target.get('marketplace','US')):
            raise HTTPException(409,'请在商品库使用的浏览器中设置当前站点的配送邮编，再继续采集')
        result[target['platform_sku']]=quote
    # Only this operator's captures may change the source overlay during the handoff.
    start=datetime.fromtimestamp(job['started_at']/1000,timezone.utc).isoformat()
    for lid,baseline in report.get('source_digests',{}).items():
        expected=baseline
        allowed={(t['sku'],t['asin']) for t in targets if t['listing_id']==lid}
        if allowed:
            for capture in db.execute('SELECT * FROM source_captures WHERE listing_id=? AND captured_at>=? ORDER BY captured_at,id',(lid,start)):
                data=json.loads(capture['data_json'])
                if (capture['actor_id']!=job['actor_id'] or (capture['variant_sku'],capture['asin']) not in allowed
                        or data.get('source_digest_before')!=expected):
                    raise HTTPException(409,'采集期间商品库资料被其他操作修改，请刷新来源后重试')
                expected=data.get('source_digest_after')
        current=db.execute('SELECT digest FROM current_listings WHERE id=?',(lid,)).fetchone()
        if not current or current[0]!=expected:
            raise HTTPException(409,'采集期间商品库资料被修改，请刷新来源后重试')
    return result


# 校验全部目标回执后刷新草稿版本并进入排队状态，重传相同回执可复用结果。
def resume_sources(catalog, publisher, bid, jid, receipts, actor_id=None, ai=None, schedule=True, token=None):
    from .listing_generation_jobs import checked_context, public_job, schedule_job
    from .listing_ai_client import ListingAIClient, ListingAIError
    ai=ai or ListingAIClient()
    with catalog.connect() as db:
        write_lock(db)
        row=db.execute('SELECT * FROM listing_generation_jobs WHERE id=? AND batch_id=?',(jid,bid)).fetchone()
        if not row or row['actor_id']!=actor_id:
            raise HTTPException(409,'该采集任务不属于当前批次或操作者')
        report=json.loads(row['report_json'])
        if row['state']!='awaiting_sources':
            if report.get('source_capture_ids')==receipts and row['state'] in ('queued','running','complete'):
                return public_job(row)
            raise HTTPException(409,'采集任务状态已变化，请刷新页面')
        if token is not None or 'source_lease' in report:
            check_source_lease(report, token)
        try:
            checked_context(db,dict(row),check_sources=False)
        except ListingAIError as exc:
            raise HTTPException(409,str(exc)) from None
        checked_receipts(db,row,report,receipts)
        from .listing_preparation_source import refresh_amazon
        from .walmart_publishing import document
        stored=refresh_amazon(catalog,db,document(db,bid),actor_id,jid)
        db.execute('UPDATE listing_generation_jobs SET revision=? WHERE id=?',(stored['revision'],jid))
        report['source_capture_ids']=receipts
        db.execute("UPDATE listing_generation_jobs SET state='queued',report_json=?,message=?,updated_at=? WHERE id=?",
                   (encoded(report),'本轮商品库采集完成，开始计算售价和生成资料',int(time.time()),jid))
        row=db.execute('SELECT * FROM listing_generation_jobs WHERE id=?',(jid,)).fetchone()
    # 事务提交后才启动调度，使执行线程能读到已保存的回执和新版本。
    if schedule:
        schedule_job(catalog,publisher,jid,ai)
    return public_job(row)


# 按平台 SKU 把已确认的采集事实写入生成报告，并刷新相应行的来源定价。
def apply_sources(catalog, job, report, progress, checked_context):
    from .listing_preparation_source import refresh_amazon
    with catalog.connect() as db:
        write_lock(db)
        stored,_=checked_context(db,job)
        captures=checked_receipts(db,job,report,report.get('source_capture_ids',{}))
        for target in report.get('source_targets',[]):
            sku=target['platform_sku'];quote=captures[sku]
            outcome=dict(state=quote['status'],asin=target['asin'],method=quote.get('method'),
                         message='已使用本轮商品库采集结果，配送地区已核验；未启动其他浏览器',
                         capture_id=quote['capture_id'],facts=quote.get('listing_facts',{}),
                         image_collection=quote.get('image_collection',{}))
            if not quote.get('original_price') and not quote.get('price'):
                reasons = [reason for reason in quote.get('issues', [])
                           if any(word in reason for word in ('价格', '售价', '报价', '币种', '原价'))]
                outcome['message'] += '；本轮未取得可用价格：' + '；'.join(reasons or ['主报价和划线价均未读取到'])
            entry=report['rows'].setdefault(sku,dict(state='running',preparation_state='collecting',issues=[],fields={},rounds=[]))
            entry['source_collection']=outcome
            if quote.get('image_collection'):
                entry['image_collection']=quote['image_collection']
            stored=refresh_amazon(catalog,db,stored,job.get('actor_id'),job['id'],sku)
            job['revision']=stored['revision']
        db.execute('UPDATE listing_generation_jobs SET revision=?,report_json=?,updated_at=? WHERE id=?',
                   (job['revision'],encoded(report),int(time.time()),job['id']))
        return stored

# 以采集回执把浏览器结果交给本轮生成。
# 前端的已处理数量用于展示，恢复任务时还要逐项校验。
from .amazon_markets import source_market, location_matches
"""Consume this filling run's catalog captures without starting another browser session."""
import json
import re
import time
from datetime import datetime, timezone

from fastapi import HTTPException
from typing import Annotated
from pydantic import BaseModel, Field

from .database import write_lock, read_snapshot
from .prelisting import encoded


# 生成任务恢复所需的逐项来源采集回执。
class SourceReceipts(BaseModel):
    collect_only: bool = False
    captures: dict[str, str] = Field(max_length=5000)
    deferred: dict[str, Annotated[str, Field(min_length=1, max_length=500)]] = Field(default_factory=dict, max_length=5000)


# 判断是否有足以生成文案的来源事实。标题外可使用描述、卖点或结构化参数，三者无需全部存在。
def has_listing_content(content, facts=None):
    from .listing_generation import empty
    saved = facts or {}
    copy = content.get('copy') or {}
    extra = saved.get('content.copy') or {}
    return (any(not empty(c.get('title')) for c in (copy, extra))
            and (any(not empty(c.get(k)) for c in (copy, extra) for k in ('features', 'description'))
                 or not empty(content.get('attributes')) or not empty(saved.get('content.attributes'))))


def common_copy(product):
    """Amazon 主体往往也是某个颜色的子项，仅复用跨 ASIN 一致的主体文案。"""
    from .listing_generation import empty
    parent = product.get('copy') or {}
    result = {}
    for key in ('title', 'features', 'description'):
        value = parent.get(key)
        if empty(value):
            continue
        seen = {product.get('asin')}
        for child in product.get('variants') or []:
            other = (child.get('copy') or {}).get(key)
            if empty(other):
                continue
            if other != value:
                break
            seen.add(child.get('asin'))
        else:
            if len(seen - {None, ''}) > 1:
                result[key] = value
    return result


def copy_gaps(content, facts, shared):
    from .listing_generation import empty
    own = content.get('copy') or {}
    saved = facts.get('content.copy') or {}
    additions = {k: v for k, v in shared.items() if empty(own.get(k)) and empty(saved.get(k))}
    if additions:
        return {**facts, 'content.copy': {**saved, **additions}}
    return facts


# 图文完整即可生成。报价仍由定价、人工 Keepa 补价和提交校验独立处理。
def plan_amazon_sources(db, basis, statuses, price_reviews, *, processed=(), allow_capture=True):
    from .amazon_pricing import latest_capture, legacy_offer
    from .walmart_publishing import EDITABLE
    targets, rows = [], {}
    for item in basis['items']:
        if item['source'] not in ('Amazon', 'Amazon_CA'):
            continue
        variants = [variant for variant in item['variants'] if variant['platform_sku'] not in processed]
        if not variants:
            continue
        lid = item['listing_id']
        product = json.loads(db.execute('SELECT data_json FROM current_listings WHERE id=?', (lid,)).fetchone()[0])
        market = source_market(item['source'])
        shared = common_copy(product)
        for variant in variants:
            sku, asin = variant['platform_sku'], variant['asin']
            if statuses.get(sku, {}).get('status', 'unsubmitted') not in EDITABLE:
                continue
            record = latest_capture(db, lid, product, variant, web_only=True)
            quote = json.loads(record[0]) if record else {}
            if quote.get('asin') != asin or not location_matches(quote.get('delivery_location'), market):
                quote = {}
            facts = quote.get('listing_facts') or {}
            gallery = quote.get('image_collection') or {}
            content = variant.get('content') or {}
            if not has_listing_content(content, facts):
                facts = copy_gaps(content, facts, shared)
            gaps = []
            if not has_listing_content(content, facts):
                gaps.append('文案')
            if not (content.get('images') or gallery.get('images')):
                gaps.append('图片')
            if allow_capture and gaps and re.fullmatch('[A-Z0-9]{10}', asin or ''):
                targets.append(dict(platform_sku=sku, listing_id=lid, sku=variant.get('capture_sku') or '',
                                    asin=asin, marketplace=market, missing=gaps))
            else:
                clean_facts = {key: value for key, value in facts.items() if key != 'capture_checks'}
                collection = dict(state='catalog', method='catalog', asin=asin, facts=clean_facts,
                                  image_collection=gallery, capture_id=quote.get('capture_id'),
                                  message=('按已有资料填充，缺失项请另行补采或手动补齐' if gaps and not allow_capture
                                           else '缺少可定位的 ASIN，请核对该商品的来源资料' if gaps
                                           else '使用商品库已保存的图文资料'))
                if variant.get('price') is None and sku not in price_reviews and not legacy_offer(variant):
                    collection['message'] += '；来源报价待核对，空白售价可用 Keepa 批量补价'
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
    return {'completed': report.get('collected_sources', {}), 'targets': report.get('source_targets', [])} if action == 'claim' else {}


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


# 同商品采集记录由团队共享，不限定采集人或必须晚于任务创建时间。
# 仍核对商品身份、最新报价、配送地区与来源变更，避免串用其他商品资料。
def checked_receipts(db, job, report, receipts):
    targets=report.get('source_targets',[])
    deferred = set(report.get('deferred_sources', {}))
    if deferred & (set(receipts) | set(report.get('collected_sources', {}))) or (set(receipts) | deferred) != {t['platform_sku'] for t in targets}:
        raise HTTPException(409,'本轮采集尚未完成，请继续补采本批缺少资料的商品')
    result={}
    ids = list(set(receipts.values()))
    records = {}
    for start in range(0,len(ids),400):
        chunk=ids[start:start+400]
        marks=','.join('?' for _ in chunk)
        records.update((r['id'],r) for r in db.execute(f"""SELECT c.*,
            (SELECT recent.id FROM source_captures recent WHERE recent.listing_id=c.listing_id
             AND recent.asin=c.asin ORDER BY captured_at DESC,id DESC LIMIT 1) AS newest
            FROM source_captures c WHERE c.id IN ({marks})""",chunk))
    for target in targets:
        if target['platform_sku'] in deferred:
            continue
        row=records.get(receipts[target['platform_sku']])
        if not row:
            raise HTTPException(409,'采集记录不存在，请刷新来源记录')
        if (row['listing_id']!=target['listing_id'] or row['variant_sku']!=target['sku']
                or row['asin']!=target['asin']):
            raise HTTPException(409,'采集记录与当前商品或变体不匹配，请核对来源记录')
        # A concurrently captured quote must not silently replace the acknowledged one in pricing.
        # 生成必须使用操作员刚确认的那份报价；并发采集产生更新回执后，旧回执已经过期。
        if row['newest']!=row['id']:
            raise HTTPException(409,'采集记录已被更新，请重新采集后继续')
        quote=json.loads(row['data_json'])
        if quote.get('status') not in ('captured','partial') or not location_matches(quote.get('delivery_location'), target.get('marketplace','US')):
            raise HTTPException(409,'请在商品库使用的浏览器中设置当前站点的配送邮编，再继续采集')
        result[target['platform_sku']]=quote
    check_source_changes(db, job, report)
    return result


def check_source_changes(db, job, report):
    """允许团队成员采集同商品，仍检查摘要链以识别不相关的资料修改。"""
    targets = report.get('source_targets', [])
    # Captures of the expected products may come from any team member.
    start=report.get('source_checked_at') or datetime.fromtimestamp(job['started_at']/1000,timezone.utc).isoformat()
    expected = dict(report.get('source_digests', {}))
    allowed = {}
    for target in targets:
        allowed.setdefault(target['listing_id'],set()).add((target['sku'],target['asin']))
    ids = list(expected)
    tracked = [lid for lid in ids if lid in allowed]
    for offset in range(0,len(tracked),400):
        chunk = tracked[offset:offset+400]
        marks = ','.join('?' for _ in chunk)
        for capture in db.execute(f"""SELECT listing_id,variant_sku,asin,data_json FROM source_captures
                WHERE listing_id IN ({marks}) AND captured_at>=? ORDER BY listing_id,captured_at,id""",
                (*chunk,start)):
            lid = capture['listing_id']
            data=json.loads(capture['data_json'])
            if ((capture['variant_sku'],capture['asin']) not in allowed[lid]
                    or data.get('source_digest_before')!=expected[lid]):
                raise HTTPException(409,'采集期间商品库资料被其他操作修改，请刷新来源后重试')
            expected[lid]=data.get('source_digest_after')
    for offset in range(0,len(ids),400):
        chunk = ids[offset:offset+400]
        marks = ','.join('?' for _ in chunk)
        current = {r[0]:r[1] for r in db.execute(
            f'SELECT id,digest FROM current_listings WHERE id IN ({marks})',chunk)}
        if any(lid not in current or current[lid]!=expected[lid] for lid in chunk):
            raise HTTPException(409,'采集期间商品库资料被修改，请刷新来源后重试')


# 校验全部目标回执后刷新草稿版本并进入排队状态，重传相同回执可复用结果。
def resume_sources(catalog, publisher, bid, jid, receipts, actor_id=None, ai=None, schedule=True, token=None, deferred=None, collect_only=False):
    from .listing_generation_jobs import checked_context, public_job, schedule_job
    from .listing_ai_client import ListingAIClient, client_for_report, ListingAIError, public_channels
    from .walmart_publishing import batch, fresh_basis, unchanged_sources
    # Build the preview in a read snapshot. Recheck receipts and source digests
    # after taking the batch lock, including captures by another operator.
    with catalog.connect() as db:
        read_snapshot(db)
        request = db.execute('SELECT * FROM listing_generation_jobs WHERE id=? AND batch_id=?',
                             (jid,bid)).fetchone()
        prepared = None
        if request and request['actor_id']==actor_id and request['state']=='awaiting_sources':
            snapshot = json.loads(request['report_json'])
            snapshot['deferred_sources'] = deferred or {}
            checked_receipts(db,request,snapshot,receipts)
            prepared = fresh_basis(catalog,db,batch(db,bid))
            prepared_basis = {'basis_json':encoded(prepared)}
    with catalog.connect() as db:
        write_lock(db, batch_id=bid)
        row=db.execute('SELECT * FROM listing_generation_jobs WHERE id=? AND batch_id=?',(jid,bid)).fetchone()
        if not row or row['actor_id']!=actor_id:
            raise HTTPException(409,'该采集任务不属于当前批次或操作者')
        report=json.loads(row['report_json'])
        if row['state']!='awaiting_sources':
            if report.get('source_capture_ids')==receipts and report.get('deferred_sources', {})==(deferred or {}) and row['state'] in ('queued','running','complete'):
                return public_job(row)
            raise HTTPException(409,'采集任务状态已变化，请刷新页面')
        if token is not None or 'source_lease' in report:
            check_source_lease(report, token)
        if collect_only:
            report['source_mode'] = 'collect'
        try:
            if report.get('source_mode') != 'collect':
                ai=ai or (client_for_report(report) if report.get('ai_channel') or public_channels() else ListingAIClient())
            checked_context(db,dict(row),check_sources=False)
        except ListingAIError as exc:
            raise HTTPException(409,str(exc)) from None
        report['deferred_sources'] = deferred or {}
        checked_receipts(db,row,report,receipts)
        from .listing_preparation_source import refresh_amazon
        from .walmart_publishing import document
        if prepared is None or request['revision'] != row['revision']:
            raise HTTPException(409,'采集任务已变化，请刷新页面')
        unchanged_sources(db, prepared_basis)
        stored=refresh_amazon(catalog,db,document(db,bid),actor_id,jid,set(receipts),prepared=prepared)
        report['source_prices_refreshed'] = True
        db.execute('UPDATE listing_generation_jobs SET revision=? WHERE id=?',(stored['revision'],jid))
        report['source_capture_ids']=receipts
        if report.get('source_mode') == 'collect':
            # 只回写采集结果，绝不进生成队列（包括服务重启后的后台调度）。
            for target in report['source_targets']:
                sku = target['platform_sku']
                reason = report['deferred_sources'].get(sku)
                report['rows'][sku] = dict(state='pending', issues=[], fields={},
                    source_collection=dict(state='deferred' if reason else 'captured', asin=target['asin'],
                                           message=reason or '来源已采集，等待手动 AI 填充'))
            message = f"采集完成：新增 {len(receipts)} 个，暂缓 {len(report['deferred_sources'])} 个。可手动开始 AI 填充"
            state = 'complete'
        else:
            state, message = 'queued', '已核对本轮来源，开始为资料就绪的商品生成刊登资料'
        db.execute("UPDATE listing_generation_jobs SET state=?,report_json=?,message=?,updated_at=? WHERE id=?",
                   (state,encoded(report),message,int(time.time()),jid))
        row=db.execute('SELECT * FROM listing_generation_jobs WHERE id=?',(jid,)).fetchone()
    # 事务提交后才启动调度，使执行线程能读到已保存的回执和新版本。
    if schedule and state == 'queued':
        schedule_job(catalog,publisher,jid,ai)
    return public_job(row)


# 按平台 SKU 把已确认的采集事实写入生成报告，并刷新相应行的来源定价。
def upsert_blockers(db, bid, blockers):
    # Stable lock order for overlapping input, with a bounded placeholder count.
    skus = sorted(blockers)
    for start in range(0, len(skus), 250):
        chunk = skus[start:start+250]
        params = [value for sku in chunk for value in (bid,sku,blockers[sku])]
        marks = ','.join('(?,?,?)' for _ in chunk)
        db.execute(f"""INSERT INTO listing_preparation_blockers VALUES {marks}
            ON CONFLICT(batch_id,platform_sku) DO UPDATE SET data_json=excluded.data_json""",params)


def captured_attributes(stored, captures):
    # 最终分组也读取这次核实的子项参数，避免生成后又从旧快照取回原颜色或尺寸。
    from .listing_source_evidence import live_attributes
    basis = json.loads(stored['basis_json'])
    for item in basis['items']:
        for variant in item['variants']:
            fields = captures.get(variant['platform_sku'], {}).get('listing_facts') or {}
            if fields.get('content.attributes'):
                content = variant.setdefault('content', {})
                content['attributes'] = live_attributes(content.get('attributes') or {}, fields['content.attributes'])
    return encoded(basis)


def apply_sources(catalog, job, report, progress, checked_context):
    from .listing_preparation_source import refresh_amazon
    with catalog.connect() as db:
        read_snapshot(db)
        stored,_=checked_context(db,job)
        captures=checked_receipts(db,job,report,report.get('source_capture_ids',{}))
        if not report.get('source_targets'):
            return stored
        pending = {}
        previous = {r[0]: r[1] for r in db.execute(
            'SELECT platform_sku,data_json FROM listing_preparation_blockers WHERE batch_id=?',
            (job['batch_id'],))} if report.get('deferred_sources') else {}
        items = {i['listing_id']:i for i in json.loads(stored['basis_json'])['items']}
        for target in report.get('source_targets',[]):
            sku=target['platform_sku']
            if sku in report.get('deferred_sources', {}):
                # 缺失变体只建立本行的来源阻断记录，保留草稿和其他 SKU 的生成资格。
                reason = f"{target['asin']} 来源待核实：{report['deferred_sources'][sku]}"
                item = items[target['listing_id']]
                issue = dict(path='', message=reason)
                blockers = [b for b in json.loads(previous.get(sku, '[]')) if b.get('kind') != 'source_deferred']
                blockers.append(dict(issue, kind='source_deferred', source_digest=item['source_digest']))
                pending[sku] = encoded(blockers)
                report['rows'][sku] = dict(state='review', preparation_state='needs_review', issues=[issue], fields={}, rounds=[],
                                           source_collection=dict(state='deferred', asin=target['asin'], message=reason))
                continue
            quote=captures[sku]
            outcome=dict(state=quote['status'],asin=target['asin'],method=quote.get('method'),
                         message='已使用本轮商品库采集结果，配送地区已核验；未启动其他浏览器',
                         capture_id=quote['capture_id'],facts=quote.get('listing_facts',{}),
                         image_collection=quote.get('image_collection',{}))
            from .source_prices import FULFILLMENT_QUOTE_KEYS
            outcome.update({key: quote[key] for key in FULFILLMENT_QUOTE_KEYS if key in quote})
            if not quote.get('selected_price'):
                reasons = [reason for reason in quote.get('issues', [])
                           if any(word in reason for word in ('价格', '售价', '报价', '币种', '原价'))]
                outcome['message'] += '；本轮未取得可用价格：' + '；'.join(reasons or ['主报价和划线价均未读取到'])
            entry=report['rows'].setdefault(sku,dict(state='running',preparation_state='collecting',issues=[],fields={},rounds=[]))
            entry['source_collection']=outcome
            if quote.get('image_collection'):
                entry['image_collection']=quote['image_collection']
        prepared_basis = captured_attributes(stored, captures)
        prepared_report = encoded(report)
    with catalog.connect() as db:
        write_lock(db, batch_id=job['batch_id'])
        stored,_=checked_context(db,job)
        checked_receipts(db,job,report,report.get('source_capture_ids',{}))
        upsert_blockers(db, job['batch_id'], pending)
        if captures and not report.get('source_prices_refreshed'):
            # Compatibility with queued jobs created before price preparation moved to resume.
            stored=refresh_amazon(catalog,db,stored,job.get('actor_id'),job['id'],set(captures))
            job['revision']=stored['revision']
            prepared_basis = captured_attributes(stored, captures)
        if prepared_basis != stored['basis_json']:
            db.execute('UPDATE walmart_listing_documents SET basis_json=?,revision=revision+1,validation_json=? WHERE batch_id=?',
                       (prepared_basis, '{}', job['batch_id']))
            from .walmart_publishing import document
            stored = document(db, job['batch_id'])
            job['revision'] = stored['revision']
        db.execute('UPDATE listing_generation_jobs SET revision=?,report_json=?,updated_at=? WHERE id=?',
                   (job['revision'],prepared_report,int(time.time()),job['id']))
        return stored

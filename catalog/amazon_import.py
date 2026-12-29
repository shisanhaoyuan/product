"""Own-browser collection jobs. The server plans tools, validates facts and imports.

No model receives browser credentials or decides URLs/code. Browser work stays on
operators' computers; the existing Wraith worker is a bounded server fallback.
"""
import asyncio
import hashlib
import json
import re
import time
import tempfile
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit
from typing import Literal
from .amazon_markets import product_path_matches, market_config, product_url, location_matches

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .database import write_lock, read_snapshot, resource_locks, retry_transaction
from .models import ImportBundle, Listing, Variant
from .source_capture import Document, amazon_source, save_capture
from .source_prices import FULFILLMENT_QUOTE_KEYS
from .listing_source_evidence import amazon_details
from .images import amazon_images

NAMESPACE = 'amazon-browser-us'
MAX_ROWS = 500
RUNNER_TTL = 90
ACTIVE_ITEMS = ('running', 'fallback_queued', 'fallback_running')


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS amazon_import_jobs(
        id TEXT PRIMARY KEY, actor_id INTEGER NOT NULL, created_at TEXT NOT NULL,
        include_variants INTEGER NOT NULL, state TEXT NOT NULL, result_json TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS amazon_import_items(
        job_id TEXT NOT NULL REFERENCES amazon_import_jobs(id), root_asin TEXT NOT NULL,
        asin TEXT NOT NULL, state TEXT NOT NULL, token TEXT NOT NULL, lease_until BIGINT NOT NULL,
        data_json TEXT NOT NULL, message TEXT NOT NULL,
        PRIMARY KEY(job_id,root_asin,asin))''')
    db.execute('CREATE INDEX IF NOT EXISTS amazon_import_queue ON amazon_import_items(state,lease_until)')
    db.execute('''CREATE TABLE IF NOT EXISTS amazon_import_execution(
        job_id TEXT PRIMARY KEY REFERENCES amazon_import_jobs(id),
        runner_id TEXT NOT NULL, lease_until BIGINT NOT NULL, revision BIGINT NOT NULL)''')
    db.execute('INSERT INTO migrations VALUES(26) ON CONFLICT DO NOTHING')
    db.execute('INSERT INTO migrations VALUES(27) ON CONFLICT DO NOTHING')
    from .catalog_access import initialize as initialize_access
    initialize_access(db)


def parse_inputs(text, marketplace="US"):
    config=market_config(marketplace)
    result=[]
    for word in re.split(r'[\s,，;；]+',text.strip()):
        if not word:continue
        asin=word.upper()
        if not re.fullmatch('[A-Z0-9]{10}',asin):
            try:
                u=urlsplit(word)
                if u.scheme!='https' or u.netloc not in (config['host'],config['host'].removeprefix('www.')) or u.username or u.password:
                    raise ValueError()
                match=re.fullmatch(r'/(?:[^/]+/)?dp/([A-Za-z0-9]{10})(?:/ref=[^/]*)?/?|/gp/product/([A-Za-z0-9]{10})(?:/ref=[^/]*)?/?',u.path)
                if not match:raise ValueError()
                asin=(match[1] or match[2]).upper()
            except ValueError:
                raise HTTPException(422,f'请输入 10 位 ASIN 或完整的 {config["host"]} 商品链接；当前采集 {marketplace} 站') from None
        if asin not in result:result.append(asin)
    if not 1<=len(result)<=100:
        raise HTTPException(422,'每批请输入 1–100 个不同的 ASIN 或商品网址')
    return result


def actor(request):
    return (getattr(request.state,'user',None) or {}).get('id',0)


def owned(db,jid,uid):
    job=db.execute('SELECT * FROM amazon_import_jobs WHERE id=? AND actor_id=?',(jid,uid)).fetchone()
    if not job:raise HTTPException(404,'采集任务不存在或不属于当前账号')
    return dict(job)


def touch(db,jid):
    db.execute("INSERT INTO amazon_import_execution VALUES(?,'',0,1) ON CONFLICT(job_id) DO UPDATE SET revision=amazon_import_execution.revision+1",(jid,))


def runner(request):
    value=request.headers.get('X-Collector-Runner','')
    if value and not re.fullmatch(r'[a-f0-9-]{32,36}',value):
        raise HTTPException(422,'采集执行标识无效，请刷新页面')
    return value


def execution_check(db,jid,identity):
    record=db.execute('SELECT * FROM amazon_import_execution WHERE job_id=?',(jid,)).fetchone()
    if record and record['runner_id']:
        if record['runner_id']!=identity or record['lease_until']<=time.time():
            raise HTTPException(409,'任务由另一设备执行或连接已过期，请刷新进度；未暂停其他设备')
    return record


def pause_job(db,job,reason):
    jid=job['id']
    result=json.loads(job['result_json'])
    result['_pause_reason']=reason
    db.execute("UPDATE amazon_import_jobs SET state='paused',result_json=? WHERE id=?",
               (json.dumps(result,ensure_ascii=False),jid))
    db.execute("UPDATE amazon_import_items SET state='pending',token='',lease_until=0,message=? WHERE job_id=? AND state IN ('running','fallback_queued','fallback_running')",
               (reason,jid))
    db.execute("UPDATE amazon_import_execution SET runner_id='',lease_until=0 WHERE job_id=?",(jid,))
    touch(db,jid)


def recover_execution(db,jid):
    record=db.execute('SELECT * FROM amazon_import_execution WHERE job_id=?',(jid,)).fetchone()
    if record and record['runner_id'] and record['lease_until']<=time.time():
        job=db.execute('SELECT * FROM amazon_import_jobs WHERE id=?',(jid,)).fetchone()
        if job['state']=='collecting':
            pause_job(db,job,f'执行设备超过 {RUNNER_TTL} 秒未续约，已释放任务')
        else:
            db.execute("UPDATE amazon_import_execution SET runner_id='',lease_until=0 WHERE job_id=?",(jid,))
            touch(db,jid)


def public_job(db,jid,uid):
    job=owned(db,jid,uid)
    rows=[]
    for r in db.execute('SELECT * FROM amazon_import_items WHERE job_id=? ORDER BY root_asin,asin',(jid,)):
        data=json.loads(r['data_json']); quote=data.get('quote',{})
        missing=[key for key in ('seller','delivery') if not quote.get(key)]
        if not quote.get('selected_price'):
            missing.append('price')
        if quote.get('stock_state') == 'unknown' or ('stock_state' not in quote and data.get('stock') == '0'):
            missing.append('stock')
        rows.append({k:r[k] for k in ('root_asin','asin','state','message')} | {
            'needs_review':r['state']=='done' and bool(missing),
            'missing_fields':missing if r['state']=='done' else []})
    counts={state:sum(r['state']==state for r in rows) for state in ('pending','running','fallback_queued','fallback_running','done','failed','cancelled')}
    record=db.execute('SELECT * FROM amazon_import_execution WHERE job_id=?',(jid,)).fetchone()
    running=any(counts[k] for k in ACTIVE_ITEMS)
    expired=bool(record and record['runner_id'] and record['lease_until']<=time.time())
    active=job['state']=='collecting' and not expired and (running or bool(record and record['runner_id']))
    result=json.loads(job['result_json'])
    return {**{k:job[k] for k in ('id','created_at','state')},
        'pause_reason':result.get('_pause_reason') if job['state']=='paused' else None,
        'revision':record['revision'] if record else 0,
        'execution':{'active':active,'lease_until':record['lease_until'] if record else 0,'interrupted':expired},
        'progress':dict(counts,total=len(rows),processed=counts['done']+counts['failed'],
                        needs_review=sum(r['needs_review'] for r in rows)),
        'marketplace':result.get('_marketplace','US'),'items':rows,
        'result':{k:v for k,v in result.items() if not k.startswith('_')}}


def active_actor(db,uid):
    if uid:
        user=db.execute('SELECT active FROM users WHERE id=?',(uid,)).fetchone()
        if not user or not user['active']:
            raise HTTPException(403,'账号已停用或不再拥有采集权限')


def target(db,jid,uid,root,asin,token):
    active_actor(db,uid)
    job=owned(db,jid,uid)
    row=db.execute('SELECT * FROM amazon_import_items WHERE job_id=? AND root_asin=? AND asin=?',
                   (jid,root,asin)).fetchone()
    if not row or row['token']!=token or not token or job['state']!='collecting':
        raise HTTPException(409,'任务归属或执行凭据已变化，请刷新采集进度')
    record=db.execute('SELECT * FROM amazon_import_execution WHERE job_id=?',(jid,)).fetchone()
    if record and record['runner_id'] and record['lease_until']<=time.time():
        raise HTTPException(409,'执行设备连接已过期，请继续任务后重试')
    if row['state']!='done' and row['lease_until']<time.time():
        raise HTTPException(409,'任务已过期，请继续采集后重试')
    return job,dict(row)


def verified_page(catalog,root,asin,html,url,method,marketplace="US"):
    config=market_config(marketplace)
    if urlsplit(url).scheme!='https' or urlsplit(url).netloc!=config['host'] or not product_path_matches(urlsplit(url).path, asin):
        raise HTTPException(422,'返回页面与任务 ASIN 不一致')
    try:
        facts=amazon_details(html,asin)
        if not facts['content.copy']['title'].strip():raise ValueError('未取得当前商品标题，不能入库')
        quote=amazon_source(html,asin,marketplace)
        if not location_matches(quote.get('delivery_location'), marketplace):
            raise ValueError(f'请在浏览器设置配送邮编 {config["postal_code"]} 后重新采集')
        if quote['status']=='browser_required':
            quote.update(status='partial',offers_need_browser=True,issues=[quote['reason']+'，价格待补齐'])
    except ValueError as exc:raise HTTPException(422,str(exc)) from None
    doc=Document(html).root
    variants=[]
    for n in doc.ids('jiwu-variants'):
        try:
            values=json.loads(n.text())
            if isinstance(values,list):
                variants.extend(v for v in values if isinstance(v,str) and re.fullmatch('[A-Z0-9]{10}',v))
        except ValueError:pass
    evidence={}
    for node in doc.ids('jiwu-variant-evidence'):
        try:
            candidate=json.loads(node.text())
            if isinstance(candidate,dict) and candidate.get('current_asin')==asin:evidence=candidate
        except ValueError:pass
    category=' > '.join(n.text() for n in doc.ids('wayfinding-breadcrumbs_feature_div'))
    attrs=facts['content.attributes']
    if category:attrs['category']=category[:1000]
    stock=quote['stock']
    from .source_images import collect_amazon_images
    lid=hashlib.sha256(f'{config["namespace"]}:{root}'.encode()).hexdigest()[:24]
    collection=collect_amazon_images(catalog,lid,asin,asin,html)
    try:urls=amazon_images(html,asin)
    except ValueError:urls=[]
    warnings=list(quote.get('issues',[]))
    if not evidence.get('complete'):
        warnings.append('仅采集已发现的子 ASIN，页面未证明变体列表完整')
    if collection['state']!='complete':warnings.append(collection['message'])
    mapped={r['source_url']:r['url'] for r in collection.get('saved',[])}
    images=list(dict.fromkeys(mapped.get(url,url) for url in urls)) or collection['images']
    report=getattr(html,'wraith_test',None)
    return dict(asin=asin,source_url=url,copy=facts['content.copy'],attributes=attrs,
        images=images,price=quote.get('price') if quote.get('selected_price') is not None else None,stock=stock,
        seller=quote.get('seller') or '',quote=quote,image_collection=collection,
        variants=list(dict.fromkeys(variants))[:MAX_ROWS],variant_evidence=evidence,warnings=warnings,
        observed_at=datetime.now(timezone.utc).isoformat(),method=method,wraith_test=report)


def save_page(catalog,jid,uid,root,asin,token,data):
    with catalog.connect() as db:
        write_lock(db, f'amazon-job:{jid}');job,row=target(db,jid,uid,root,asin,token)
        if row['state']=='done':return public_job(db,jid,uid)
        if row['state'] not in ('running','fallback_queued','fallback_running') or row['lease_until']<time.time():
            raise HTTPException(409,'采集任务已暂停或过期，请继续任务后重试')
        # Follow only verified variation links/maps. Child pages can reveal extra
        # combinations absent on the first page; explicit family conflicts stop.
        if root!=asin:
            parent=db.execute('SELECT data_json FROM amazon_import_items WHERE job_id=? AND root_asin=? AND asin=?',(jid,root,root)).fetchone()
            initial=json.loads(parent[0]).get('variant_evidence',{}).get('parent_asins',[]) if parent else []
            current=data.get('variant_evidence',{}).get('parent_asins',[])
            if initial and current and set(initial).isdisjoint(current):
                raise HTTPException(422,'子商品返回的父 ASIN 与当前商品组不一致，未合并入库')
        if job['include_variants']:
            count=db.execute('SELECT COUNT(*) FROM amazon_import_items WHERE job_id=?',(jid,)).fetchone()[0]
            for child in data['variants']:
                if child==asin:continue
                if count>=MAX_ROWS:
                    data['warnings'].append('本批最多采集 500 个 ASIN，更多变体请另建任务');break
                # A pasted child URL already pending as a separate root is part of
                # this confirmed family. Rehome it instead of collecting it twice.
                pending=db.execute('SELECT state FROM amazon_import_items WHERE job_id=? AND root_asin=? AND asin=?',(jid,child,child)).fetchone()
                if pending and pending['state']=='pending':
                    db.execute('DELETE FROM amazon_import_items WHERE job_id=? AND root_asin=? AND asin=?',(jid,child,child))
                    count-=1
                elsewhere=db.execute('SELECT root_asin FROM amazon_import_items WHERE job_id=? AND asin=? AND root_asin<>?',(jid,child,root)).fetchone()
                if elsewhere:
                    data['warnings'].append('子 ASIN '+child+' 已由本批另一组采集，未重复添加')
                    continue
                inserted=db.execute('INSERT INTO amazon_import_items VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                    (jid,root,child,'pending','',0,'{}','等待采集子变体')).rowcount
                count+=inserted
        db.execute('UPDATE amazon_import_items SET state=?,data_json=?,message=? WHERE job_id=? AND root_asin=? AND asin=?',
            ('done',json.dumps(data,ensure_ascii=False),'；'.join(data['warnings'])[:1000] or '采集完成，等待入库',jid,root,asin))
        touch(db,jid)
        return public_job(db,jid,uid)


def run_fallback(catalog):
    """Claim exactly one persisted fallback, sharing the existing process/profile lock."""
    from .amazon_browser import fetch_page, configured
    if not configured():return False
    with catalog.connect() as db:
        # Skip the browser lease when idle. Recheck the claim under its job lock.
        now = int(time.time())
        if not db.execute("""SELECT 1 WHERE EXISTS (
                SELECT 1 FROM amazon_import_execution WHERE runner_id<>'' AND lease_until<=?)
            OR EXISTS (SELECT 1 FROM amazon_import_items i JOIN amazon_import_jobs j ON j.id=i.job_id
                       WHERE i.state='fallback_queued' AND j.state='collecting' AND i.lease_until>?)""",
                          (now, now)).fetchone():
            return False
        write_lock(db, 'amazon-browser')
        for expired in db.execute("SELECT job_id FROM amazon_import_execution WHERE runner_id<>'' AND lease_until<=?",(int(time.time()),)).fetchall():
            write_lock(db, "amazon-job:" + expired[0])
            recover_execution(db,expired[0])
        if db.execute("SELECT 1 FROM amazon_import_items WHERE state='fallback_running' AND lease_until>? LIMIT 1",(int(time.time()),)).fetchone():return False
        row=db.execute('''SELECT i.*,j.actor_id,j.result_json FROM amazon_import_items i JOIN amazon_import_jobs j ON j.id=i.job_id
            WHERE i.state='fallback_queued' AND j.state='collecting' AND i.lease_until>? ORDER BY j.created_at,i.asin LIMIT 1''',(int(time.time()),)).fetchone()
        if not row:return False
        row=dict(row)
        write_lock(db, "amazon-job:" + row['job_id'])
        if not db.execute("SELECT 1 FROM amazon_import_items WHERE job_id=? AND root_asin=? AND asin=? AND token=? AND state='fallback_queued' AND lease_until>?",
                          (row['job_id'],row['root_asin'],row['asin'],row['token'],int(time.time()))).fetchone():
            return False
        if row['actor_id']:
            user=db.execute('SELECT active,role FROM users WHERE id=?',(row['actor_id'],)).fetchone()
            if not user or not user['active']:
                pause_job(db,owned(db,row['job_id'],row['actor_id']),'执行账号已停用或失去采集权限')
                return True
        db.execute("UPDATE amazon_import_items SET state='fallback_running',lease_until=?,message=? WHERE job_id=? AND root_asin=? AND asin=?",
            (int(time.time())+900,'服务器 Wraith 处理中（最多 3 次验证尝试）',row['job_id'],row['root_asin'],row['asin']))
        touch(db,row['job_id'])
    try:
        marketplace=json.loads(row['result_json']).get('_marketplace','US')
        html=fetch_page(row['asin']) if marketplace=='US' else fetch_page(row['asin'],marketplace)
        with catalog.connect() as db:
            target(db,row['job_id'],row['actor_id'],row['root_asin'],row['asin'],row['token'])
        data=verified_page(catalog,row['root_asin'],row['asin'],html,product_url(row['asin'],marketplace), 'wraith_background',marketplace)
        save_page(catalog,row['job_id'],row['actor_id'],row['root_asin'],row['asin'],row['token'],data)
    except Exception as exc:
        message=exc.detail if isinstance(exc,HTTPException) else str(exc) if isinstance(exc,ValueError) else '服务器 Wraith 采集失败'
        with catalog.connect() as db:
            write_lock(db, 'amazon-job:' + row['job_id'])
            db.execute("UPDATE amazon_import_items SET state='running',message=? WHERE job_id=? AND root_asin=? AND asin=? AND token=? AND state='fallback_running'",
                ('Wraith 未完成：'+message[:700]+'；请在员工浏览器人工处理',row['job_id'],row['root_asin'],row['asin'],row['token']))
            touch(db,row['job_id'])
    return True


async def fallback_worker(catalog):
    from .concurrency import background_call
    while True:
        try:await background_call(run_fallback,catalog)
        except asyncio.CancelledError:raise
        except Exception:pass
        await asyncio.sleep(2)


class NewJob(BaseModel):
    marketplace: Literal["US", "CA"]="US"
    text: str=Field(min_length=1,max_length=24000)
    include_variants: bool=True
    request_id: str=Field(pattern=r'^[a-f0-9-]{32,36}$')


class Task(BaseModel):
    marketplace: Literal["US", "CA"]="US"
    model_config=ConfigDict(extra='forbid')
    root_asin: str=Field(pattern=r'^[A-Z0-9]{10}$')
    asin: str=Field(pattern=r'^[A-Z0-9]{10}$')
    token: str=Field(pattern=r'^[a-f0-9]{32}$')


class Page(Task):
    html: str=Field(min_length=1,max_length=6*1024*1024)
    source_url: str=Field(max_length=2000)


class Progress(Task):
    stage: Literal['browser','location','verification','processing']


class Failed(Task):
    message: str=Field(max_length=1000)


class Pause(BaseModel):
    reason: str=Field(max_length=600)


def routes(catalog):
    router=APIRouter(prefix='/api/integrations/amazon-collector')

    @router.get('')
    def status(request:Request):
        from .amazon_browser import configured
        with catalog.connect() as db:
            read_snapshot(db)
            jobs=[public_job(db,r[0],actor(request)) for r in db.execute(
                'SELECT id FROM amazon_import_jobs WHERE actor_id=? ORDER BY created_at DESC LIMIT 20',(actor(request),))]
        return dict(jobs=jobs,wraith_configured=configured())

    @router.post('/spreadsheet')
    async def spreadsheet(request:Request, filename:str='links.xlsx', marketplace:Literal['US','CA']='US'):
        from .amazon_import_sheet import parse_sheet, MAX_FILE
        from .concurrency import background_call
        # Stream to disk: a 150 MB workbook must not become two full body copies.
        with tempfile.TemporaryFile() as upload:
            size=0
            async for chunk in request.stream():
                size+=len(chunk)
                if size>MAX_FILE:raise HTTPException(413,'采集表最大 150 MB')
                await background_call(upload.write,chunk)
            upload.seek(0)
            return await background_call(parse_sheet,upload,filename,marketplace)

    @router.post('/jobs')
    def create(data:NewJob,request:Request):
        config=market_config(data.marketplace)
        asins=parse_inputs(data.text,data.marketplace);uid=actor(request);jid=data.request_id
        signature=hashlib.sha256(json.dumps([asins,data.include_variants,data.marketplace]).encode()).hexdigest()
        with catalog.connect() as db:
            write_lock(db, f'amazon-actor:{uid}')
            write_lock(db, f'amazon-job:{jid}')
            if db.execute('SELECT 1 FROM amazon_import_jobs WHERE id=?',(jid,)).fetchone():
                job=owned(db,jid,uid)
                previous=json.loads(job['result_json'])
                legacy=hashlib.sha256(json.dumps([asins,data.include_variants]).encode()).hexdigest()
                legacy_match=(data.marketplace=='US' and '_marketplace' not in previous
                              and previous.get('_request_digest')==legacy)
                if previous.get('_request_digest')!=signature and not legacy_match:
                    raise HTTPException(409,'该请求已创建任务且输入不同，请刷新任务列表核对')
                return public_job(db,jid,uid)
            if db.execute("SELECT COUNT(*) FROM amazon_import_jobs WHERE actor_id=? AND state IN ('collecting','paused')",(uid,)).fetchone()[0]>=5:
                raise HTTPException(429,'每人最多保留 5 个未完成采集任务，请先完成或结束旧任务')
            db.execute('INSERT INTO amazon_import_jobs VALUES(?,?,?,?,?,?)',
                (jid,uid,datetime.now(timezone.utc).isoformat(),int(data.include_variants),'collecting',json.dumps({'_request_digest':signature,'_marketplace':data.marketplace})))
            # Re-entering a known child refreshes the same product family.
            roots=[]
            for asin in asins:
                matches=db.execute('SELECT DISTINCT l.external_id FROM listings l JOIN variants v ON v.listing_id=l.id WHERE l.namespace=? AND v.asin=?',(config['namespace'],asin)).fetchall()
                if len(matches)>1:raise HTTPException(409,'该 ASIN 已关联多个采集商品，请先核对商品档案：'+asin)
                root=matches[0][0] if matches else asin
                if root not in roots:roots.append(root)
            for asin in roots:db.execute('INSERT INTO amazon_import_items VALUES(?,?,?,?,?,?,?,?)',
                (jid,asin,asin,'pending','',0,'{}','等待插件采集'))
            return public_job(db,jid,uid)

    @router.get('/jobs/{jid}')
    def get(jid:str,request:Request):
        with catalog.connect() as db:
            read_snapshot(db)
            return public_job(db,jid,actor(request))

    @router.post('/jobs/{jid}/claim')
    def claim(jid:str,request:Request):
        uid=actor(request);now=int(time.time())
        with catalog.connect() as db:
            write_lock(db, f'amazon-actor:{uid}')
            expired_jobs = db.execute("""SELECT e.job_id FROM amazon_import_execution e
                JOIN amazon_import_jobs j ON j.id=e.job_id
                WHERE j.actor_id=? AND e.runner_id<>'' AND e.lease_until<=?""",(uid,now)).fetchall()
            resource_locks(db, ['amazon-job:' + jid, *('amazon-job:' + r[0] for r in expired_jobs)])
            job=owned(db,jid,uid)
            if job['state'] in ('complete','cancelled'):return dict(task=None,job=public_job(db,jid,uid))
            for expired in expired_jobs:
                recover_execution(db,expired[0])
            identity=runner(request)
            execution_check(db,jid,identity)
            if identity:
                other=db.execute("SELECT 1 FROM amazon_import_execution e JOIN amazon_import_jobs j ON j.id=e.job_id WHERE j.actor_id=? AND j.id<>? AND j.state='collecting' AND e.runner_id<>'' AND e.lease_until>?",(uid,jid,now)).fetchone()
                if other:raise HTTPException(409,'本账号已有其他采集任务运行，请先等待完成或暂停')
            db.execute("UPDATE amazon_import_items SET state='pending',token='',message='上次采集中断，等待继续' WHERE job_id=? AND state IN ('running','fallback_queued','fallback_running') AND lease_until<?",(jid,now))
            active=db.execute("SELECT 1 FROM amazon_import_items i JOIN amazon_import_jobs j ON j.id=i.job_id WHERE j.actor_id=? AND i.state IN ('running','fallback_queued','fallback_running') AND i.lease_until>?",(uid,now)).fetchone()
            if active:raise HTTPException(409,'本账号已有浏览器正在采集，请等待完成或先暂停该任务')
            touch(db,jid)
            if identity:
                db.execute('UPDATE amazon_import_execution SET runner_id=?,lease_until=? WHERE job_id=?',(identity,now+RUNNER_TTL,jid))
            db.execute("UPDATE amazon_import_jobs SET state='collecting' WHERE id=?",(jid,))
            row=db.execute("SELECT * FROM amazon_import_items WHERE job_id=? AND state='pending' ORDER BY root_asin,CASE WHEN root_asin=asin THEN 0 ELSE 1 END,asin LIMIT 1",(jid,)).fetchone()
            task=None
            if row:
                token=uuid.uuid4().hex
                db.execute("UPDATE amazon_import_items SET state='running',token=?,lease_until=?,message='员工浏览器采集中' WHERE job_id=? AND root_asin=? AND asin=?",(token,now+900,jid,row['root_asin'],row['asin']))
                task=dict(root_asin=row['root_asin'],asin=row['asin'],token=token,marketplace=json.loads(job['result_json']).get('_marketplace','US'))
            return dict(task=task,job=public_job(db,jid,uid))

    @router.post('/jobs/{jid}/heartbeat')
    def heartbeat(jid:str,request:Request):
        with catalog.connect() as db:
            write_lock(db, f'amazon-job:{jid}');job=owned(db,jid,actor(request));active_actor(db,actor(request))
            if job['state']!='collecting':return public_job(db,jid,actor(request))
            identity=runner(request)
            record=execution_check(db,jid,identity)
            if not identity or not record or record['runner_id']!=identity:
                raise HTTPException(409,'当前设备未取得任务执行权')
            db.execute('UPDATE amazon_import_execution SET lease_until=? WHERE job_id=?',(int(time.time())+RUNNER_TTL,jid))
            db.execute("UPDATE amazon_import_items SET lease_until=? WHERE job_id=? AND state IN ('running','fallback_queued','fallback_running')",(int(time.time())+900,jid))
            touch(db,jid)
            return public_job(db,jid,actor(request))

    @router.post('/jobs/{jid}/progress')
    def progress(jid:str,data:Progress,request:Request):
        with catalog.connect() as db:
            write_lock(db, f'amazon-job:{jid}');_,row=target(db,jid,actor(request),data.root_asin,data.asin,data.token)
            if row['state']=='running':
                messages={'browser':'员工浏览器后台采集中','location':'等待执行设备设置配送邮编',
                          'verification':'等待网页验证处理','processing':'页面已取得，正在解析商品与缓存图片'}
                db.execute('UPDATE amazon_import_items SET message=? WHERE job_id=? AND root_asin=? AND asin=?',
                           (messages[data.stage],jid,data.root_asin,data.asin))
                touch(db,jid)
            return public_job(db,jid,actor(request))

    @router.post('/jobs/{jid}/page')
    def page(jid:str,data:Page,request:Request):
        uid=actor(request)
        with catalog.connect() as db:
            job,row=target(db,jid,uid,data.root_asin,data.asin,data.token)
            if row['state']=='done':return public_job(db,jid,uid)
        parsed=verified_page(catalog,data.root_asin,data.asin,data.html,data.source_url,'browser',json.loads(job['result_json']).get('_marketplace','US'))
        return save_page(catalog,jid,uid,data.root_asin,data.asin,data.token,parsed)

    @router.post('/jobs/{jid}/fallback')
    def fallback(jid:str,data:Task,request:Request):
        from .amazon_browser import configured
        if not configured():raise HTTPException(409,'服务器尚未启用 Wraith，请在员工浏览器完成人工验证')
        with catalog.connect() as db:
            write_lock(db, f'amazon-job:{jid}');_,row=target(db,jid,actor(request),data.root_asin,data.asin,data.token)
            if row['state']=='running':
                queued=db.execute("SELECT COUNT(*) FROM amazon_import_items WHERE state IN ('fallback_queued','fallback_running')").fetchone()[0]
                if queued>=20:raise HTTPException(429,'Wraith 等待队列已满，请在员工浏览器处理')
                db.execute("UPDATE amazon_import_items SET state='fallback_queued',message='等待服务器 Wraith（单通道）' WHERE job_id=? AND root_asin=? AND asin=?",(jid,data.root_asin,data.asin))
            touch(db,jid)
            return public_job(db,jid,actor(request))

    @router.post('/jobs/{jid}/fail')
    def fail(jid:str,data:Failed,request:Request):
        with catalog.connect() as db:
            write_lock(db, f'amazon-job:{jid}');_,row=target(db,jid,actor(request),data.root_asin,data.asin,data.token)
            if row['state']!='done':db.execute("UPDATE amazon_import_items SET state='failed',message=? WHERE job_id=? AND root_asin=? AND asin=?",(data.message,jid,data.root_asin,data.asin))
            touch(db,jid)
            return public_job(db,jid,actor(request))

    @router.post('/jobs/{jid}/pause')
    def pause(jid:str,request:Request,data:Pause|None=None):
        with catalog.connect() as db:
            write_lock(db, f'amazon-job:{jid}');uid=actor(request);owned(db,jid,uid)
            recover_execution(db,jid)
            job=owned(db,jid,uid)
            if job['state']=='collecting':
                execution_check(db,jid,runner(request))
                reason=data.reason.strip() if data else ''
                pause_job(db,job,reason or '采集页面请求暂停')
            return public_job(db,jid,actor(request))

    @router.post('/jobs/{jid}/cancel')
    def cancel(jid:str,request:Request):
        uid=actor(request)
        with catalog.connect() as db:
            write_lock(db, f'amazon-job:{jid}');active_actor(db,uid);job=owned(db,jid,uid)
            if job['state']=='complete':
                raise HTTPException(409,'该任务已结束并保存，不能取消；已入库商品请在商品库管理')
            if job['state']!='cancelled':
                db.execute("UPDATE amazon_import_jobs SET state='cancelled' WHERE id=?",(jid,))
                db.execute("UPDATE amazon_import_items SET state='cancelled',token='',lease_until=0,data_json='{}',message='已取消采集，本批结果未入库' WHERE job_id=?",(jid,))
                db.execute("UPDATE amazon_import_execution SET runner_id='',lease_until=0 WHERE job_id=?",(jid,))
                touch(db,jid)
            return public_job(db,jid,uid)

    @router.post('/jobs/{jid}/finish')
    def finish(jid:str,request:Request):
        return finalize(catalog,jid,actor(request),runner(request))

    return router


@retry_transaction
def finalize(catalog,jid,uid,identity=''):
    with catalog.connect() as db:
        write_lock(db, f'amazon-job:{jid}');active_actor(db,uid);job=owned(db,jid,uid)
        marketplace=json.loads(job['result_json']).get('_marketplace','US')
        config=market_config(marketplace)
        if job['state']=='complete':return public_job(db,jid,uid)
        if job['state']=='cancelled':raise HTTPException(409,'该任务已取消，不能将本批结果入库')
        recover_execution(db,jid)
        execution_check(db,jid,identity)
        rows=[dict(r) for r in db.execute('SELECT * FROM amazon_import_items WHERE job_id=?',(jid,))]
        if any(r['state'] in ('running','fallback_queued','fallback_running') for r in rows):
            raise HTTPException(409,'请先暂停正在采集的任务，再保存已采集商品')
        if rows:
            ids = {hashlib.sha256(f'{config["namespace"]}:{r["root_asin"]}'.encode()).hexdigest()[:24] for r in rows}
            source = 'Amazon_CA' if marketplace == 'CA' else 'Amazon'
            write_lock(db, listing_ids=ids, source_keys={source + ':' + r['asin'] for r in rows})
        listings=[];captures=[];failures=[];stale=[]
        for root in dict.fromkeys(r['root_asin'] for r in rows):
            group=[r for r in rows if r['root_asin']==root]
            main=next(r for r in group if r['asin']==root)
            if main['state']!='done':failures.append(root);continue
            main_data=json.loads(main['data_json']);lid=hashlib.sha256(f'{config["namespace"]}:{root}'.encode()).hexdigest()[:24]
            old=db.execute('SELECT data_json FROM listings WHERE id=?',(lid,)).fetchone()
            old_data=json.loads(old[0]) if old else {}
            variants={v['sku']:v for v in old_data.get('variants',[])}
            completed=[json.loads(r['data_json']) for r in group if r['state']=='done']
            earliest=min(value['observed_at'] for value in completed)
            newer=db.execute('SELECT 1 FROM source_captures WHERE listing_id=? AND captured_at>? LIMIT 1',(lid,earliest)).fetchone()
            if old_data.get('observed_at','')>earliest or newer:
                stale.append(root)
                continue
            previous_stocks = {}
            if old and any(value['quote'].get('stock_state') == 'unknown' for value in completed):
                current = json.loads(db.execute('SELECT data_json FROM current_listings WHERE id=?', (lid,)).fetchone()[0])
                previous_stocks = {v['asin']: v.get('stock') for v in current['variants'] if v['sku'] == v['asin']}
            for value in completed:
                quote=value['quote']
                if quote.get('stock_state') == 'unknown' and previous_stocks.get(value['asin']) in ('0', '10'):
                    value['stock'] = previous_stocks[value['asin']]
                variant=Variant(sku=value['asin'],asin=value['asin'],source_url=value['source_url'],
                    copy=value['copy'],attributes=value['attributes'],images=value['images'],price=value['price'],stock=value['stock'],
                    seller=value['seller'],source_facts={k:quote.get(k) for k in ('price','original_price','basis_price','shipping','currency', *FULFILLMENT_QUOTE_KEYS)},
                    price_check={'state':quote['status']})
                previous=variants.get(variant.sku)
                if previous and previous.get('source_facts',{}).get('collected_at','')>value['observed_at']:continue
                variant.source_facts['collected_at']=value['observed_at']
                variant.source_facts['variant_evidence']=value.get('variant_evidence',{})
                variants[variant.sku]=variant.model_dump()
                captures.append((lid,variant.sku,value))
            incomplete=[r['asin'] for r in group if r['state']!='done']
            listing=Listing(external_id=root,asin=root,sku=root,source=config['source'],source_url=main_data['source_url'],
                store=f'Amazon {marketplace} 直接采集',template='自有插件采集',observed_at=max(v['observed_at'] for v in completed),
                evidence_kind='source_only',copy=main_data['copy'],fields=main_data['attributes'],images=main_data['images'],
                price=main_data['price'],stock=variants[root]['stock'],seller=main_data['seller'],
                variants=list(variants.values()),source_facts={**{k:main_data['quote'].get(k) for k in ('price','original_price','basis_price','shipping','currency', *FULFILLMENT_QUOTE_KEYS)},'collector':{'job_id':jid,'root_asin':root,'incomplete_asins':incomplete,'variant_evidence':main_data.get('variant_evidence',{})}},
                issues=([{'message':'部分子变体尚未采集：'+', '.join(incomplete)}] if incomplete else []) +
                    [{'sku':value['asin'],'section':'source_collection','message':warning}
                     for value in completed for warning in value.get('warnings',[])])
            listings.append(listing)
        result={'created':0,'updated':0,'unchanged':0}
        if listings:
            result=catalog.ingest(ImportBundle(namespace=config['namespace'],label=f'Amazon {marketplace} 自有插件采集',listings=listings),uid or None,connection=db)
            for lid,sku,value in captures:
                save_capture(catalog,db,lid,sku,value['asin'],value['quote']|{'listing_facts':{'content.copy':value['copy'],'content.attributes':value['attributes']},
                    'image_collection':value['image_collection'],'wraith_test':value['wraith_test']},uid or None,value['source_url'],value['method'],observed_at=value['observed_at'],sync_to_catalog=False)
        result['_marketplace']=marketplace
        result['_request_digest']=json.loads(job['result_json']).get('_request_digest')
        result.update(listing_ids=[hashlib.sha256(f'{config["namespace"]}:{l.external_id}'.encode()).hexdigest()[:24] for l in listings],failed_roots=failures,stale_roots=stale,
                      incomplete=sum(r['state']!='done' for r in rows))
        if uid and result['listing_ids']:
            db.executemany('INSERT INTO amazon_catalog_owners(listing_id,actor_id) VALUES(?,?) ON CONFLICT DO NOTHING',
                           [(lid,uid) for lid in result['listing_ids']])
        db.execute("UPDATE amazon_import_jobs SET state='complete',result_json=? WHERE id=?",(json.dumps(result),jid))
        db.execute("UPDATE amazon_import_execution SET runner_id='',lease_until=0 WHERE job_id=?",(jid,))
        touch(db,jid)
        return public_job(db,jid,uid)

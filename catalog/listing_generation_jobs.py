# 批次状态保存在数据库，SKU 的生成工作在线程池执行。
# 运营的批次上限与单个密钥的请求上限分别计算。
"""Durable preparation jobs. Never call submit/stock APIs or hold a DB lock during AI."""
import copy
import json
import os
import random
import time
import uuid
import asyncio
import logging
import threading
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, wait

from fastapi import APIRouter, HTTPException, Request

from .generation_dispatch import GenerationExecutor, sku_pool, row_capacity, sku_database_work, sku_database_stop
from . import listing_copy_registry as copy_registry
from .listing_copy_diversity import differentiate
from .database import write_lock, DatabaseBusy, is_postgres, cache_batch
from . import incremental
from .redis_cache import audience
from .concurrency import WorkQueueFull, background_call, setting
from .walmart_markets import session as market_session
from .listing_ai_client import ListingAIClient, ListingAISettings, ListingAIError, public_channels, public_configuration, client_for_report
from .listing_generation import (RULES_VERSION, source_facts, choose_type, fill_row, parent_dimension_sources,
                                 validate_generated, summarize_generation_issues)
from .prelisting import PROCESSED_GENERATION_STATES, editor_response, encoded, fingerprint
from .walmart_accounts import now
from datetime import datetime,timezone
from .listing_prerequisites import resource_digest, apply_prerequisites, validation_current
from .listing_repair import repair_row, repair_fields, MAX_REPAIR_ROUNDS, prerequisite_issue
from .listing_source_evidence import supplement_facts
from .listing_vision import image_evidence, vision_identity
from .walmart_listing_schema import normalize_spec, taxonomy_options
from .walmart_publishing import (batch, binding, document, ensure_document,
    normalize_titles, normalize_document_titles, latest_results, EDITABLE, DRAFT_EDITABLE, cache_value, cache_put, check_rows, validate_document)

POOL = GenerationExecutor()
_DISPATCH_LOCK = threading.Lock()
_INFLIGHT = set()
_JOB_STOP_LOCK = threading.Lock()
_JOB_STOP_EVENTS = {}
logger = logging.getLogger(__name__)
SOURCE_POLICY = 'catalog_content_only'


@contextmanager
def generation_connection(catalog, stopped, *, locked=False, batch_id=None):
    """Retry admission/initial lock in a fresh transaction, never the caller's work."""
    for attempt in range(4):
        entered = False
        try:
            with catalog.connect() as db:
                if batch_id is not None:
                    write_lock(db, batch_id=batch_id)
                elif locked:
                    write_lock(db, locked if isinstance(locked, str) else 'generation-admission')
                entered = True
                yield db
            return
        except DatabaseBusy as exc:
            if entered or attempt == 3:
                raise
            if sku_database_stop.get() is not None and exc.reason in ('pool_timeout', 'pool_queue_full'):
                # The SKU checkout already retried within the pool's timeout.
                raise
            if exc.sqlstate == '55P03':
                delay = 0.2 * (2 ** attempt) + random.uniform(0, 0.3)
            elif exc.reason in ('pool_timeout', 'pool_queue_full', 'unknown'):
                delay = 2 ** attempt
            else:
                raise
            logger.warning('Generation waiting for database: reason=%s retry=%s delay=%.2f',
                           exc.reason, attempt + 1, delay)
            if stopped.wait(delay) or getattr(catalog, '_closing', False):
                raise ListingAIError('生成已停止，已保存资料保留') from None


# 执行已调度的生成任务，结束时释放进程内占用，关闭中的库在最后一项退出后回收。
def _scheduled(catalog, publisher, jid, ai):
    try:
        if not getattr(catalog, '_closing', False):
            run_job(catalog, publisher, jid, ai)
    finally:
        with _DISPATCH_LOCK:
            _INFLIGHT.discard((str(catalog.path), jid))
            close = getattr(catalog, '_closing', False) and not any(
                key[0] == str(catalog.path) for key in _INFLIGHT)
        if close:
            catalog.close()


# 阻止此库再派发新任务，等待仍在使用连接的线程退出后关闭连接池。
def stop_generation(catalog):
    with _DISPATCH_LOCK:
        catalog._closing = True
        idle = not any(key[0] == str(catalog.path) for key in _INFLIGHT)
    if idle:
        catalog.close()


# 对数据库中的任务尝试派发一次，执行器满时保留持久化排队状态。
def schedule_job(catalog, publisher, jid, ai):
    """The DB is the queue. A full executor leaves the durable job queued."""
    key = (str(catalog.path), jid)
    with _DISPATCH_LOCK:
        if getattr(catalog, '_closing', False):
            return False
        if key in _INFLIGHT:
            return True
        _INFLIGHT.add(key)
        try:
            POOL.submit(_scheduled, catalog, publisher, jid, ai)
        except (WorkQueueFull, RuntimeError):
            _INFLIGHT.discard(key)
            return False
    return True


def job_channel(report, profiles):
    channel = report.get('ai_channel')
    if not channel:
        matches = [p['channel'] for p in profiles if p['configured'] and p['model'] == report.get('model')]
        channel = matches[0] if len(matches) == 1 else ''
    return channel


# 恢复超时任务的状态，并按运营与入队顺序尝试派发可运行批次。
def dispatch_queued(catalog, publisher):
    from .listing_retry_takeover import stop_automatic_repairs
    with catalog.connect() as db:
        if db.execute("""SELECT 1 FROM listing_generation_jobs j
                JOIN listing_result_tasks t ON t.repair_job_id=j.id
                WHERE j.state IN ('awaiting_sources','queued','running') LIMIT 1""").fetchone():
            write_lock(db, 'legacy-repair')
            stop_automatic_repairs(db)
    if not ListingAISettings().configured and not any(c['configured'] for c in public_channels()):
        return
    with catalog.connect() as db:
        stamp = int(time.time())
        if db.execute("""SELECT 1 FROM listing_generation_jobs
                WHERE (state='running' AND updated_at<?) OR (state='awaiting_sources' AND updated_at<?)
                LIMIT 1""", (stamp - 600, stamp - 3600)).fetchone():
            write_lock(db, 'generation-timeouts')
            db.execute("""UPDATE listing_generation_jobs SET state='interrupted',message=? || message
                          WHERE state='running' AND updated_at<?""",
                       ('超过 10 分钟未收到进度更新，已保留进度，请点击继续生成。最后进度：', stamp - 600))
            db.execute("UPDATE listing_generation_jobs SET state='interrupted',message=? WHERE state='awaiting_sources' AND updated_at<?",
                       ('采集等待已超时，请重新打开批次继续生成', stamp - 3600))
        if not db.execute("SELECT 1 FROM listing_generation_jobs WHERE state='queued' LIMIT 1").fetchone():
            return
        rows = db.execute("""SELECT id,actor_id,report_json,state FROM listing_generation_jobs
            WHERE state IN ('queued','running') ORDER BY started_at,id""").fetchall()
    profiles = public_channels()
    active = {}
    for row in rows:
        if row['state'] == 'running':
            lane = (row['actor_id'], job_channel(json.loads(row['report_json']), profiles))
            active[lane] = active.get(lane, 0) + 1
    seen = set()
    for row in rows:
        if row['state'] != 'queued':
            continue
        report=json.loads(row['report_json'])
        lane=(row['actor_id'],job_channel(report, profiles))
        if lane in seen or active.get(lane, 0) >= setting('CATALOG_GENERATION_PER_USER', 5, maximum=5):
            continue
        seen.add(lane)
        try:
            ai=(client_for_report(report) if report.get('ai_channel') or profiles
                else ListingAIClient())
        except ListingAIError as exc:
            with catalog.connect() as db:
                write_lock(db, 'generation-job:' + row['id'])
                db.execute("UPDATE listing_generation_jobs SET message=? WHERE id=? AND state='queued' AND message<>?",
                           (str(exc),row['id'],str(exc)))
            continue
        # A full GPT coordinator must not stop dispatch of queued Gemini work.
        schedule_job(catalog, publisher, row['id'], ai)


# 后台循环检查持久化队列，应用关闭时响应取消并停止新一轮调度。
async def serve_generation(app):
    while True:
        try:
            await background_call(dispatch_queued, app.state.catalog, app.state.walmart_publisher)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Do not log provider credentials/DSNs; durable queued work is retried.
            logger.warning('后台生成任务调度暂不可用，稍后继续')
        await asyncio.sleep(2)


# 建立生成任务、前置条件及恢复所需的数据结构。
def initialize(db):
    copy_registry.initialize(db)
    db.execute('''CREATE TABLE IF NOT EXISTS listing_generation_jobs(
        id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES prelisting_batches(id),
        state TEXT NOT NULL,revision INTEGER NOT NULL,store_id INTEGER NOT NULL,partner_id TEXT NOT NULL,
        binding_revision INTEGER NOT NULL,input_hash TEXT NOT NULL,actor_id INTEGER,
        report_json TEXT NOT NULL,message TEXT NOT NULL,started_at BIGINT NOT NULL,updated_at BIGINT NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS generation_batch ON listing_generation_jobs(batch_id,started_at)')
    db.execute('CREATE INDEX IF NOT EXISTS generation_queue ON listing_generation_jobs(state,started_at,id)')
    db.execute('INSERT INTO migrations VALUES(17) ON CONFLICT DO NOTHING')
    from .listing_prerequisites import initialize as initialize_preparation
    initialize_preparation(db)
    from .incremental import initialize as initialize_rows
    initialize_rows(db)


# 从任务记录生成可展示的状态、行级报告及进度信息。
def public_job(row, db=None, *, detail_sku=None, readiness=None):
    if not row:
        return None
    report = json.loads(row['report_json'])
    if 'rows' not in report and 'report_rows' in report:
        report['rows'] = copy.deepcopy(report['report_rows'])
    report.pop('previous_fields', None)
    lease = report.pop('source_lease', {})
    report['source_busy'] = row['state'] == 'awaiting_sources' and lease.get('until', 0) > time.time()
    if db is not None and readiness is None:
        stored=document(db,row['batch_id'])
        bound=db.execute('SELECT * FROM walmart_accounts WHERE store_id=?',(row['store_id'],)).fetchone()
        readiness=validation_current(db,stored,bound,json.loads(stored['validation_json']))
    if readiness is not None:
        report['readiness_current']=readiness
        if not readiness:
            for entry in report.get('rows',{}).values():
                if entry.get('preparation_state')=='ready':
                    entry['preparation_state']='needs_validation'
    for result in report.get('rows', {}).values():
        result['issues'] = summarize_generation_issues(result.get('issues') or [])
        if not isinstance(result.get('fields'), dict):
            result['fields'] = {}
    # Older workers left successfully checked rows at "validating" while
    # waiting for the final batch check. They have finished and hold no worker.
    for entry in report.get('rows', {}).values():
        if entry.get('state') == 'complete' and entry.get('preparation_state') == 'validating':
            entry['preparation_state'] = 'awaiting_validation'
    if detail_sku is not None:
        # Poll all SKU states, but transfer evidence only for the open SKU.
        # Preserve collection handoff data only while the task awaits receipts.
        state = row['state']
        allowed = {'rows', 'model', 'ai_channel', 'total', 'sku_parallel',
                   'source_busy', 'source_replacements', 'usage', 'readiness_current', 'source_mode', 'selected_skus',
                   'retained', 'recovered'}
        if state == 'awaiting_sources':
            allowed |= {'source_targets', 'collected_sources', 'source_capture_ids', 'deferred_sources'}
        report = {key: value for key, value in report.items() if key in allowed}
        for sku, entry in list(report.get('rows', {}).items()):
            if sku == detail_sku:
                continue
            light = {key: entry[key] for key in (
                'state', 'preparation_state', 'stage_started_at', 'estimated', 'brand_warning', 'copy_warning', 'title_warning') if key in entry}
            for key in ('collection', 'source_collection', 'image_collection'):
                value = entry.get(key)
                if isinstance(value, dict):
                    light[key] = {field: value[field] for field in ('state', 'method', 'message', 'listing_id')
                                  if field in value}
            light.update(issues=[], fields={})
            # Let the variant table flag uncertain cells without shipping evidence for every SKU.
            review_fields = {
                path: field['kind'] for path, field in entry['fields'].items()
                if isinstance(field, dict) and field.get('kind') in ('estimate', 'visual_inference')
            }
            if review_fields:
                light['review_fields'] = review_fields
            if entry.get('issues'):
                light['issues'] = [{field: issue[field][:500] if isinstance(issue.get(field), str) else issue[field]
                                    for field in ('path', 'message') if field in issue}
                                   for issue in entry['issues'][:12]]
            report['rows'][sku] = light
        report['usage'] = report.get('usage', [])[-1:]
    return {k: row[k] for k in ('id','batch_id','state','revision','message','started_at','updated_at')} | {
        'report':report}


# 按批次定位最近的生成任务，供刷新、重进或恢复页面使用。
def latest(db, bid, recover=False):
    row = db.execute('SELECT * FROM live_generation_jobs WHERE batch_id=? ORDER BY started_at DESC,id DESC LIMIT 1', (bid,)).fetchone()
    legacy = False
    if row and row['state'] == 'awaiting_sources':
        report = json.loads(row['report_json'])
        # 旧补价清单仅在浏览器不再执行时重排，保留已入库回执。
        legacy = (report.get('source_policy') != SOURCE_POLICY and
                  (report.get('source_lease') or {}).get('until', 0) <= time.time())
    if not recover:
        # 查询只展示旧清单的重新生成指引；实际迁移与新任务创建在同一个写事务中进行。
        return (dict(row) | dict(state='interrupted', message='采集策略已更新，请重新生成以复用商品库资料')
                if legacy else row)
    if legacy:
        db.execute("UPDATE listing_generation_jobs SET state='interrupted',message=? WHERE id=? AND state='awaiting_sources'",
                   ('采集策略已更新，点击重新生成即可使用商品库资料，仅补采缺项', row['id']))
        row = db.execute('SELECT * FROM live_generation_jobs WHERE id=?', (row['id'],)).fetchone()
    elif row and row['state'] in ('running','awaiting_sources') and row['updated_at'] < time.time()-(3600 if row['state']=='awaiting_sources' else 600):
        db.execute("UPDATE listing_generation_jobs SET state='interrupted',message=? WHERE id=? AND state IN ('queued','running','awaiting_sources')",
                   ('生成任务已中断，已保存的商品资料保留，请重新生成未完成项', row['id']))
        row = db.execute('SELECT * FROM live_generation_jobs WHERE id=?', (row['id'],)).fetchone()
    return row


def mark_processed(entry):
    issues = entry.get('issues') or []
    entry['state'] = 'review' if issues else 'complete'
    entry['preparation_state'] = ('needs_prerequisite' if any(prerequisite_issue(i) for i in issues)
                                  else 'needs_review') if issues else 'awaiting_validation'


def resume_checkpoints(rows):
    """Keep saved evidence, but a previous worker's active stage is not live work."""
    checkpoints = copy.deepcopy(rows)
    for entry in checkpoints.values():
        if entry.get('state') in ('running', 'pending'):
            # Older resumes requeued finished rows, retaining the estimate count
            # written only at the end of per-SKU validation (zero is valid).
            if 'estimated' in entry and 'generation_issues' in entry:
                mark_processed(entry)
            else:
                entry.update(state='pending', preparation_state='pending')
            entry.pop('stage_started_at', None)
        elif entry.get('state') == 'complete' and entry.get('preparation_state') == 'validating':
            entry['preparation_state'] = 'awaiting_validation'
    return checkpoints


def recover_legacy_rows(db, prior, report, checkpoints, stored, bound, source_digests, resources):
    """Repair the legacy restart that discarded finished rows before dispatch.

    Never copy draft values or combine different document versions. A fresh
    run, a different selection or an intervening edit ends the recovery chain.
    """
    if ('retained' in report or prior['revision'] != stored['revision'] or prior['store_id'] != bound['store_id']
            or prior['binding_revision'] != bound['revision'] or prior['partner_id'] != bound['partner_id']
            or report.get('source_digests') != source_digests or report.get('resources_digest') != resources):
        return 0
    previous = db.execute("""SELECT * FROM live_generation_jobs
        WHERE batch_id=? AND started_at<? ORDER BY started_at DESC,id DESC LIMIT 1""",
        (prior['batch_id'], prior['started_at'])).fetchone()
    if (not previous or previous['state'] not in ('failed', 'interrupted')
            or any(previous[k] != prior[k] for k in ('store_id', 'partner_id', 'binding_revision', 'revision'))):
        return 0
    old = json.loads(previous['report_json'])
    if any(old.get(k) != report.get(k) for k in (
            'selected_skus', 'source_mode', 'rules_version', 'source_digests', 'resources_digest', 'total')):
        return 0
    recovered = 0
    for sku, entry in old.get('rows', {}).items():
        current = report.get('rows', {}).get(sku, {})
        if (entry.get('state') not in PROCESSED_GENERATION_STATES
                or current.get('state') not in ('pending', 'running')
                or current.get('preparation_state') not in (None, 'collecting')
                or checkpoints.get(sku, {}).get('state') in PROCESSED_GENERATION_STATES
                or 'generation_issues' in current or current.get('rounds')):
            continue
        checkpoints[sku] = entry
        recovered += 1
    return recovered


def check_queue_limits(db, actor_id):
    active = db.execute("SELECT COUNT(*) FROM listing_generation_jobs WHERE state IN ('queued','running','awaiting_sources')").fetchone()[0]
    if active >= setting('CATALOG_GENERATION_QUEUE_LIMIT', 100, maximum=1000):
        raise HTTPException(429, '生成任务队列已满，请等待已有任务完成后再开始', headers={'Retry-After': '10'})
    condition = 'actor_id IS NULL' if actor_id is None else 'actor_id=?'
    actor_params = () if actor_id is None else (actor_id,)
    own_active = db.execute("SELECT COUNT(*) FROM listing_generation_jobs WHERE state IN ('queued','running','awaiting_sources') AND " + condition,
                            actor_params).fetchone()[0]
    if own_active >= setting('CATALOG_GENERATION_USER_QUEUE_LIMIT', 20, maximum=200):
        raise HTTPException(429, '您的生成任务较多，请等待已有批次完成后再继续', headers={'Retry-After': '10'})


@contextmanager
def start_transaction(catalog,bid):
    with catalog.connect() as db:
        write_lock(db, batch_id=bid)
        yield db


# 冻结本次批次版本、来源与操作者，建立待采集或可排队的持久化任务。
def start_job(catalog, publisher, bid, actor_id=None, ai=None, schedule=True, source_mode='shared', *,
              skus=None, resume_job_id=None, restart=False):
    collecting = source_mode == 'collect'
    if not collecting:
        ai = ai or ListingAIClient()
    if skus is not None and (source_mode != 'fill' or not skus or len(set(skus)) != len(skus)):
        raise HTTPException(422, '请选择不重复的批次 SKU 进行 AI 填充')
    scope = set(skus) if skus is not None else None
    with start_transaction(catalog,bid) as db:
        current = batch(db,bid)
        _,current_bound=binding(db,json.loads(current['preview_json'])['store']['id'])
        if current_bound['marketplace']=='CA' and not current_bound.get('_ca_bundle'):
            raise HTTPException(409,'加拿大官方规格未就绪，请重新部署或导入完整 MP_ITEM_INTL 规格')
        prior = latest(db,bid,recover=True)
        if resume_job_id is not None and (
                collecting or restart or not prior or prior['id'] != resume_job_id
                or prior['state'] not in ('failed', 'interrupted')
                or json.loads(prior['report_json']).get('source_mode') == 'collect'):
            raise HTTPException(409, '生成任务已变化，请刷新进度后再继续')
        if prior and prior['state'] in ('queued','running','awaiting_sources'):
            previous=json.loads(prior['report_json'])
            if previous.get('source_mode', 'shared') != source_mode or previous.get('selected_skus') != (sorted(scope) if scope else None):
                raise HTTPException(409,'当前批次已有其他范围的任务，请等待结束或先停止原任务')
            if collecting:
                return public_job(prior)
            channel=getattr(ai.settings,'channel','')
            if channel and (previous.get('ai_channel') not in (None, '', channel) or previous.get('model')!=ai.settings.model):
                raise HTTPException(409,'当前批次正在使用另一通道生成，请完成后再切换，或新建批次对比')
            return public_job(prior)
        check_queue_limits(db, actor_id)
        ensure_document(catalog, db, current)
        from .listing_preparation_source import refresh_amazon
        from .listing_shared_collection import plan_amazon_sources
        from .listing_price_review import reviews
        stored = document(db, bid)
        statuses = latest_results(db,bid)
        all_skus = {r['platform_sku'] for r in json.loads(stored['rows_json'])}
        if scope is not None:
            if not scope <= all_skus:
                raise HTTPException(422,'选择中包含本批次以外的 SKU')
            if any(statuses.get(k, {}).get('status', 'unsubmitted') not in DRAFT_EDITABLE for k in scope):
                raise HTTPException(409,'所选商品已发布，请取消选择后重试')
        stored = refresh_amazon(catalog,db,stored,actor_id,skus=scope)
        if not collecting:
            stored = normalize_document_titles(db,stored,clean_schema=False,skus=scope)
            from .listing_prerequisites import allocate_document_identifiers
            allocate_document_identifiers(db,stored,actor_id,skus=scope)
            from .listing_stock import initialize_missing_stock
            stored = initialize_missing_stock(db, document(db,bid), actor_id, skus=scope)
        basis = json.loads(stored['basis_json'])
        _,bound = binding(db,basis['store']['id'])
        resources = resource_digest(db,bound)
        jid, timestamp = uuid.uuid4().hex, int(time.time())
        started = max(int(time.time()*1000), prior['started_at']+1 if prior else 0)
        source_digests = {i['listing_id']:i['source_digest'] for i in basis['items']}
        prior_report = json.loads(prior['report_json']) if prior else {}
        if collecting:
            targets, catalog_rows = plan_amazon_sources(db, basis, statuses, reviews(db,stored))
            state = 'awaiting_sources' if targets else 'complete'
            message = (f'已复用 {len(catalog_rows)} 个 SKU 的商品库资料，待补采 {len(targets)} 个 SKU'
                       if targets else '无需补采，已使用商品库资料。可手动开始 AI 填充')
            report = dict(source_mode='collect', source_policy=SOURCE_POLICY, source_targets=targets,
                          collected_sources={}, rows=catalog_rows, total=len(targets)+len(catalog_rows),
                          source_digests=source_digests, resources_digest=resources,
                          previous_job=prior_report.get('previous_job') if prior_report.get('source_mode') == 'collect'
                          else prior['id'] if prior else None)
            if targets:
                db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',('{}',bid))
            db.execute('INSERT INTO listing_generation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (jid,bid,state,stored['revision'],basis['store']['id'],bound['partner_id'],bound['revision'],
                        fingerprint(report),actor_id,encoded(report),message,started,timestamp))
            return public_job(db.execute('SELECT * FROM live_generation_jobs WHERE id=?',(jid,)).fetchone())
        # 单独采集不是一次 AI 填充，继续沿用上一轮真实的生成证据和中断进度。
        if prior_report.get('source_mode') == 'collect':
            prior = db.execute('SELECT * FROM live_generation_jobs WHERE id=? AND batch_id=?',
                               (prior_report.get('previous_job'),bid)).fetchone()
            prior_report = json.loads(prior['report_json']) if prior else {}
        same_scope = prior_report.get('selected_skus') == (sorted(scope) if scope else None)
        if resume_job_id is not None and not same_scope:
            raise HTTPException(409, '继续生成的 SKU 范围与原任务不一致，请刷新后重试')
        draft_rows = json.loads(stored['rows_json'])
        schemas = {pt: cache_value(db,bound,'spec',stored['version'],pt)
                   for pt in {r['product_type'] for r in draft_rows if r['product_type']}}
        schema_digests = {pt:fingerprint(s) for pt,s in schemas.items() if s}
        identity = fingerprint(dict(rows=draft_rows,basis=basis,
            version=stored['version'],rules=RULES_VERSION,model=vision_identity(ai),channel=getattr(ai.settings,'channel',''),feedback=statuses,
            features=[getattr(ai.settings,'vision',False),getattr(ai.settings,'supplement',False)],resources=resources,
            schemas=schema_digests,partner=bound['partner_id'],binding_revision=bound['revision']))
        resume_report = prior_report if not restart and same_scope and prior and prior['state'] in ('failed','interrupted') else {}
        resume_rows = resume_checkpoints(resume_report.get('rows', resume_report.get('report_rows', {})))
        recovered = recover_legacy_rows(db, prior, resume_report, resume_rows, stored, bound,
                                        source_digests, resources) if resume_report else 0
        from .listing_generation import PARENT_DIMENSIONS, required_keys
        from .listing_source_attributes import blank_dimension
        from .walmart_listing_schema import sections
        # Missing data is a reason to refill on a fresh run, never to drop a
        # continuation checkpoint. Older clients may request a refill by
        # clearing a field manually after a job stopped.
        retry_skus = set()
        edited = set()
        if resume_report and resume_job_id is None and stored['revision'] != prior['revision']:
            since = datetime.fromtimestamp(prior['updated_at'], timezone.utc).isoformat()
            for event in db.execute("""SELECT details_json FROM walmart_listing_events
                    WHERE batch_id=? AND action='edit' AND at>=?""", (bid, since)):
                change = json.loads(event[0])
                before = {r['platform_sku']: r['visible'] for r in change.get('before', [])}
                for row in change.get('after', []):
                    sku = row['platform_sku']
                    if sku in before and any(not blank_dimension(before[sku].get(k))
                            and blank_dimension(row['visible'].get(k)) for k in ('productName', *PARENT_DIMENSIONS)):
                        edited.add(sku)
        for row in draft_rows:
            sku = row['platform_sku']
            if resume_report and sku not in edited:
                continue
            title = (row['visible'].get('productName') or '').strip()
            prior_entry = prior_report.get('rows', {}).get(sku, {})
            if not title or prior_entry.get('title_warning'):
                retry_skus.add(sku)
            schema = schemas.get(row['product_type'])
            if schema and (prior_entry or sku in resume_rows):
                shape = sections(schema, row['product_type'])['visible']
                missing = {key for key in PARENT_DIMENSIONS if key in shape.get('properties', {})
                           and blank_dimension(row['visible'].get(key))}
                if missing:
                    previously_filled = {key for key in missing if not blank_dimension(
                        prior_entry.get('fields', {}).get('visible.' + key, {}).get('value'))}
                    if (previously_filled or missing.intersection(required_keys(shape, row['visible']))
                            or missing.intersection(row.get('variant_reviewed_fields') or [])):
                        retry_skus.add(sku)
        resume_rows = {sku: entry for sku, entry in resume_rows.items()
                       if sku in (scope or all_skus) and sku not in retry_skus}
        processed = {sku for sku, entry in resume_rows.items() if entry.get('state') in PROCESSED_GENERATION_STATES}
        targets, catalog_rows = plan_amazon_sources(db, basis, statuses, reviews(db,stored),
                                                   processed=processed | (all_skus - scope if scope else set()),
                                                   allow_capture=source_mode != 'fill')
        # 继续生成时采用最新库内回执，不让旧任务的待处理行覆盖刚补采的资料。
        for sku, entry in catalog_rows.items():
            if sku in resume_rows:
                resume_rows[sku]['source_collection'] = entry['source_collection']
        target_skus = {target['platform_sku'] for target in targets}
        receipts = {sku: receipt for sku, receipt in resume_report.get('collected_sources', {}).items()
                    if sku in target_skus}
        if (not restart and not targets and same_scope and prior and prior['state']=='complete'
                and prior_report.get('source_mode') == source_mode and prior['input_hash']==identity
                and validation_current(db,stored,bound,json.loads(stored['validation_json']))
                and not retry_skus.intersection(scope or all_skus)
                and all(r['state'] in ('complete','skipped') for r in prior_report['rows'].values())
                and copy_registry.reusable(db, bid, basis, draft_rows, scope)):
            return public_job(prior)
        from .listing_generation import ACTUAL_MEASUREMENTS
        previous_fields = {sku: r.get('fields', {}) for sku, r in {**prior_report.get('rows', {}), **resume_rows}.items()
                           if scope is None or sku in scope}
        since = datetime.fromtimestamp(prior['started_at']/1000, timezone.utc).isoformat() if prior else ''
        # Retain explicit measurement edits, even before the first AI run.
        for e in db.execute("SELECT at,details_json FROM walmart_listing_events WHERE batch_id=? AND action='edit' ORDER BY at,id", (bid,)):
            change=json.loads(e['details_json']);old={r['platform_sku']:r for r in change.get('before',[])}
            for current in change.get('after',[]):
                sku=current['platform_sku']
                if sku not in old or (scope is not None and sku not in scope):
                    continue
                evidence_map=previous_fields.setdefault(sku,{})
                for path,evidence in evidence_map.items():
                    if path == 'visible.productName':
                        continue  # manual_fields distinguishes edits from automatic brand cleanup.
                    parts=path.split('.',1)
                    before=old[sku]
                    b=before.get(parts[0]) if len(parts)==1 else before.get(parts[0],{}).get(parts[1])
                    a=current.get(parts[0]) if len(parts)==1 else current.get(parts[0],{}).get(parts[1])
                    if a!=b and e['at']>=since:
                        evidence['manual_locked']=True
                for section in ('orderable','visible'):
                    for key in ACTUAL_MEASUREMENTS:
                        after = current.get(section,{}).get(key)
                        if old[sku].get(section,{}).get(key) != after:
                            if key in PARENT_DIMENSIONS and blank_dimension(after):
                                evidence_map.pop(section+'.'+key, None)
                                continue
                            evidence_map[section+'.'+key]=dict(value=after,kind='manual',manual_locked=True,
                                                              refs=[],reason='已人工核对实物规格')
        needs_browser = bool(targets and source_mode == 'shared')
        ready_first = needs_browser and bool(catalog_rows)
        state = 'awaiting_sources' if needs_browser and not ready_first else 'queued'
        if needs_browser:
            # Earlier validation cannot authorize submission while new quotes are pending.
            db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',('{}',bid))
        message = (f'已复用 {len(catalog_rows)} 个 SKU 的商品库资料，待补采 {len(targets)} 个 SKU'
                   if targets else '已加入生成队列，使用商品库资料计算售价、AI 填充与校验')
        if processed:
            message = f'已保留 {len(processed)} 个已处理 SKU，' + (f'待补采 {len(targets)} 个 SKU' if targets else '继续未完成项及最终校验')
        if resume_report:
            logger.info('Generation resume: batch=%s prior=%s job=%s retained=%s recovered=%s remaining=%s',
                        bid, prior['id'], jid, len(processed), recovered, len(scope or all_skus)-len(processed))
        if ready_first:
            message = f'先生成 {len(catalog_rows)} 个资料齐全的 SKU，再补采 {len(targets)} 个 SKU 的图文'
        report = dict(rules_version=RULES_VERSION, model=ai.settings.model,
                      retained=len(processed), recovered=recovered,
                      ai_channel=getattr(ai.settings,'channel',''), rows={**catalog_rows, **resume_rows},
                      previous_fields=previous_fields, report_rows=resume_rows, resources_digest=resources,
                      source_mode=source_mode, source_policy=SOURCE_POLICY, source_targets=targets,
                      ready_first=ready_first,
                      collected_sources=receipts, total=len(scope or all_skus),
                      selected_skus=sorted(scope) if scope else None, source_digests=source_digests)
        params = (jid,bid,state,stored['revision'],basis['store']['id'],bound['partner_id'],bound['revision'],
                  identity,actor_id,encoded(report),message,started,timestamp)
        if is_postgres(db):
            # Serialize only the final quota check and enqueue, after preparing the batch.
            write_lock(db, 'generation-admission')
            check_queue_limits(db, actor_id)
        db.execute('INSERT INTO listing_generation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',params)
        row = db.execute('SELECT * FROM live_generation_jobs WHERE id=?',(jid,)).fetchone()
    if schedule and state=='queued':
        schedule_job(catalog,publisher,jid,ai)
    return public_job(row)


# 新建批次只准备草稿，采集、整批和选中填充均由员工显式触发。
def auto_start(catalog, publisher, bid, actor_id=None):
    try:
        if public_channels() or ListingAISettings().configured:
            with catalog.connect() as db:
                write_lock(db, batch_id=bid)
                ensure_document(catalog, db, batch(db, bid))
    except (ValueError, HTTPException):
        # Unbound stores remain valid draft batches. The editor explains the prerequisite.
        return


# 生成结果只写入启动时的草稿版本，商品库后台更新不影响本轮任务。
def checked_context(db, job):
    active = db.execute('SELECT state FROM listing_generation_jobs WHERE id=?', (job['id'],)).fetchone()
    if (not active or active['state'] not in ('queued','running','awaiting_sources')
            or db.execute('SELECT 1 FROM listing_result_tasks WHERE repair_job_id=? LIMIT 1', (job['id'],)).fetchone()):
        raise ListingAIError('生成任务已停止，旧任务不会继续覆盖资料')
    if job.get('actor_id') is not None:
        actor=db.execute('SELECT role,active,must_change_password FROM users WHERE id=?',(job['actor_id'],)).fetchone()
        if not actor or not actor['active'] or actor['must_change_password']:
            raise ListingAIError('生成操作者权限已失效，已停止写入；保存资料保留')
    batch(db,job['batch_id'])
    _,bound = binding(db,job['store_id'],job['partner_id'])
    if bound['revision'] != job['binding_revision']:
        raise ListingAIError('店铺绑定已改变，已停止生成')
    stored = document(db,job['batch_id'])
    if stored['revision'] != job['revision']:
        raise ListingAIError('资料已被其他操作修改，已停止覆盖；请重新生成缺项')
    if job.get('resources_digest') and resource_digest(db,bound)!=job['resources_digest']:
        raise ListingAIError('生成前提配置或真实编码池已改变，已停止覆盖，请重新生成')
    return stored, bound


class SerializedRemote:
    # 为共用的远端客户端建立串行访问保护，允许各 SKU 的其他步骤并行。
    def __init__(self, remote):
        self.remote, self.lock = remote, threading.RLock()

    # 将底层远端方法包装为受锁保护的调用，减少共享客户端的状态竞争。
    def __getattr__(self, name):
        target=getattr(self.remote,name)
        if not callable(target):
            return target
        # 在共享客户端锁内执行目标远端方法，并把结果或异常传回当前线程。
        def invoke(*args, **kwargs):
            with self.lock:
                return target(*args, **kwargs)
        return invoke


# 领取一个可执行批次，协调逐 SKU 的采集、生成、修复、校验及事务写回。
def run_job(catalog, publisher, jid, ai):
    report = {}
    job_lock = threading.RLock()
    stopped = threading.Event()
    with _JOB_STOP_LOCK:
        _JOB_STOP_EVENTS[jid] = stopped

    # 在每次重新取得草稿前检查停止信号和当前任务上下文。
    def guarded_context(db, active_job):
        if stopped.is_set() or getattr(catalog, '_closing', False):
            raise ListingAIError('生成已停止，已保存资料保留')
        return checked_context(db, active_job)

    try:
        with generation_connection(catalog, stopped, locked='generation-job:' + jid) as db:
            row=db.execute('SELECT * FROM live_generation_jobs WHERE id=?',(jid,)).fetchone()
            if not row or row['state']!='queued':
                return
            condition = 'actor_id IS NULL' if row['actor_id'] is None else 'actor_id=?'
            params = () if row['actor_id'] is None else (row['actor_id'],)
            report=json.loads(row['report_json'])
            profiles=public_channels()
            channel=job_channel(report, profiles)
            write_lock(db, f"generation-lane:{row['actor_id']}:{channel}")
            own=[other for other in db.execute(
                "SELECT id,state,report_json FROM listing_generation_jobs WHERE state IN ('queued','running') AND "
                + condition + ' ORDER BY started_at,id', params).fetchall()
                if job_channel(json.loads(other['report_json']), profiles)==channel]
            if sum(other['state']=='running' for other in own) >= setting('CATALOG_GENERATION_PER_USER', 5, maximum=5):
                return
            oldest=next((other['id'] for other in own if other['state']=='queued'), None)
            if oldest != jid:
                return  # FIFO within this operator and model, not across models.
            job=dict(row);report=json.loads(job['report_json'])
            # Retain prepared catalog evidence alongside resumable SKU checkpoints.
            report['rows'] = {**report.get('rows', {}), **resume_checkpoints(report.pop('report_rows', {}))}
            job['resources_digest']=report.get('resources_digest')
            stored,bound=checked_context(db,job)
            basis=json.loads(stored['basis_json']);rows=json.loads(stored['rows_json'])
            workers=sku_pool(ai)
            scope = set(report['selected_skus']) if report.get('selected_skus') else None
            # Only an explicit operator selection may regenerate an in-flight draft.
            writable = DRAFT_EDITABLE if scope is not None else EDITABLE
            total = len(scope) if scope else len(rows)
            sku_parallel=min(total or 1, row_capacity(ai.settings),
                             setting('CATALOG_GENERATION_SKU_PARALLEL', row_capacity(ai.settings), maximum=320))
            report['sku_parallel']=sku_parallel
            report['total']=total
            if not db.execute("UPDATE listing_generation_jobs SET state='running',report_json=?,updated_at=? WHERE id=? AND state='queued' AND revision=?",
                              (encoded(report),int(time.time()),jid,row['revision'])).rowcount:
                return
            ca_bundle = bound.get('_ca_bundle')
            if ca_bundle:
                from .canada_tax_codes import FamilyTaxCodes, synchronize_tax_codes

        progress_saved_at = 0.0
        progress_message = ''
        dirty_progress = set()

        # Status-only writes never need the global catalog lock or full source/code scans.
        # Draft writes below still validate the complete context before persisting.
        def persist_progress(force=False):
            nonlocal progress_saved_at
            if stopped.is_set() or getattr(catalog, '_closing', False):
                raise ListingAIError('生成已停止，已保存资料保留')
            if not force and time.monotonic() - progress_saved_at < 1:
                return
            progress_saved_at = time.monotonic()
            try:
                with catalog.connect() as db:
                    cache_batch(db, job['batch_id'])
                    snapshot = not is_postgres(db)
                    fields = 'report_json=?,' if snapshot else ''
                    result = db.execute(f'''UPDATE listing_generation_jobs
                        SET {fields}message=?,updated_at=?
                        WHERE id=? AND state='running' AND revision=?
                          AND EXISTS (SELECT 1 FROM walmart_listing_documents
                                      WHERE batch_id=? AND revision=?)''',
                        ((encoded(report),) if snapshot else ()) + (progress_message,int(time.time()),jid,job['revision'],
                         job['batch_id'],job['revision']))
                    if result.rowcount != 1:
                        raise ListingAIError('生成任务已停止或资料已修改，已保存资料保留')
                    if not snapshot and dirty_progress:
                        updates = {s: report['rows'][s] for s in dirty_progress}
                        updates[''] = {'usage': report.get('usage', [])}
                        incremental.checkpoint(db, jid, updates)
                dirty_progress.clear()
            except DatabaseBusy:
                # Only the transient display update can be coalesced; checkpoints are mandatory.
                logger.warning('Generation progress delayed: job=%s', jid)

        # Merge rapid stage updates; completed SKU checkpoints still save immediately.
        def progress(sku,stage,message,entry=None):
            nonlocal progress_message
            if getattr(catalog, '_closing', False):
                raise ListingAIError('服务正在重启，已保存资料保留，请重新生成未完成项')
            with job_lock:
                if entry is None:
                    entry=report['rows'].get(sku,dict(state='running',issues=[],fields={},rounds=[]))
                if entry.get('preparation_state') != stage:
                    entry['stage_started_at']=int(time.time())
                if stage in ('collecting','generating','validating','repairing'):
                    entry['state']='running'
                entry['preparation_state']=stage
                report['rows'][sku]=copy.deepcopy(entry)
                report['usage']=getattr(ai,'usage_history',[])
                dirty_progress.add(sku)
                progress_message = message
                persist_progress()

        class DraftNoLongerEditable(Exception):
            """A platform receipt arrived while this SKU was generating."""

        # 落库前逐项复核平台状态，跳过刚刚发布的行。
        def save_row(updated, expected_identity, entry, blockers=None, *, reservation=None):
            with job_lock:
                sku=updated['platform_sku']
                original=rows[positions[sku]]
                from .listing_variants import preserve_manual
                preserve_manual(updated,original)
                for key in ('platform_sku','listing_id','source_sku'):
                    if updated[key]!=original[key]:
                        raise ListingAIError('生成结果改变商品身份，已停止保存')
                if updated.get('target_stock')!=original.get('target_stock'):
                    raise ListingAIError('生成结果改变人工目标库存，已停止保存')
                if updated['identification']!=expected_identity:
                    raise ListingAIError('AI 修改了真实编码或豁免绑定，已停止保存')
                for key in ('price','msrp','inventory','sku','productIdentifiers'):
                    if updated['orderable'].get(key)!=original['orderable'].get(key):
                        raise ListingAIError('生成结果改变价格或库存，已停止保存')
                with generation_connection(catalog, stopped) as db:
                    latest=latest_results(db,job['batch_id'])
                    title_changes=normalize_titles(db,[updated],basis,{},draft['version'])
                    if title_changes:
                        change=title_changes[0]
                        fields=entry.setdefault('fields',{})
                        if change['before']!=change['after']:
                            fields['visible.productName']=dict(kind='user_rule',
                                value=change['after'],previous_value=change['before'],refs=[],reason='用户指定：目标品牌置于标题开头，移除已识别品牌')
                        fields.update(change['origin_rule'])
                from .listing_variants import synchronize_types
                lid = updated['listing_id']
                live_rows = json.loads(draft['rows_json'])
                live_rows[positions[sku]] = updated
                siblings = [r for r in live_rows if r['listing_id'] == lid and (scope is None or r['platform_sku'] in scope)]
                synchronize_types(siblings, latest, family_history,
                    {lid:updated['product_type']} if updated['product_type'] else None)
                if ca_bundle:
                    synchronize_tax_codes(siblings, latest, ca_bundle['specs'])
                prepared = encoded(live_rows)
                checkpoint = copy.deepcopy(entry)
                with generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                    current,_=guarded_context(db,job)
                    if current['rows_json'] != draft['rows_json']:
                        raise ListingAIError('草稿已变化，停止覆盖生成资料')
                    statuses = latest_results(db,job['batch_id'])
                    if statuses.get(sku,{}).get('status','unsubmitted') not in writable:
                        raise DraftNoLongerEditable
                    # Do not propagate category/tax changes to a newly submitted sibling.
                    protected = [r['platform_sku'] for r in siblings if r['platform_sku'] != sku
                                 and latest.get(r['platform_sku'],{}).get('status','unsubmitted') in EDITABLE
                                 and statuses.get(r['platform_sku'],{}).get('status','unsubmitted') not in EDITABLE]
                    if protected:
                        saved_rows = json.loads(current['rows_json'])
                        for key in protected:
                            live_rows[positions[key]] = saved_rows[positions[key]]
                        prepared = encoded(live_rows)
                    if reservation:
                        registered_history = copy_registry.register(db, job, updated, *reservation)
                    if blockers is not None:
                        db.execute('''INSERT INTO listing_preparation_blockers VALUES(?,?,?) ON CONFLICT(batch_id,platform_sku)
                            DO UPDATE SET data_json=excluded.data_json''',(job['batch_id'],sku,encoded(blockers)))
                    revision = job['revision']
                    if prepared != draft['rows_json']:
                        original_rows = json.loads(current['rows_json'])
                        changed = [r for r, old in zip(live_rows, original_rows) if r != old]
                        if not incremental.save_rows(db, current, live_rows, changed, now(), previous=original_rows):
                            raise ListingAIError('生成资料保存回读不一致')
                        revision += 1
                    snapshot = not is_postgres(db)
                    fields = 'report_json=?,' if snapshot else ''
                    values = (encoded(dict(report, rows={**report['rows'], sku: checkpoint})),) if snapshot else ()
                    result = db.execute(f"""UPDATE listing_generation_jobs SET revision=?,{fields}updated_at=?
                        WHERE id=? AND revision=? AND state='running'""",
                        (revision, *values, int(time.time()), jid, job['revision']))
                    if result.rowcount != 1:
                        raise ListingAIError('生成任务已停止，已保存资料保留')
                    if not snapshot:
                        incremental.checkpoint(db, jid, {sku: checkpoint})
                dirty_progress.discard(sku)
                draft['rows_json'] = prepared
                # A rolled-back checkpoint must not invalidate a sibling's revision guard.
                job['revision'] = revision
                report['rows'][sku] = checkpoint
                if reservation:
                    return registered_history

        from .listing_preparation_source import collect_before_generation
        # 混合批次先保存现有图文能生成的行。两段共用同一任务和断点，避免浏览器与 AI 同时写草稿。
        waiting = {t['platform_sku'] for t in report['source_targets']} if report.get('ready_first') else set()
        if not waiting:
            stored=collect_before_generation(catalog,job,report,progress,checked_context)
        basis=json.loads(stored['basis_json']);rows=json.loads(stored['rows_json'])
        draft = dict(stored)
        positions = {r['platform_sku']: n for n, r in enumerate(rows)}
        family_tax = FamilyTaxCodes(rows) if ca_bundle else None
        with generation_connection(catalog, stopped) as db:
            checked_context(db,job)
            types=cache_value(db,bound,'taxonomy',age=3600);nodes=cache_value(db,bound,'nodes',age=3600)
            from .listing_variants import context
            families=context(db,rows,basis,stored['version'])
            sources, family_history = families['sources'], families['history']
            copy_ids, copy_history, incomplete = copy_registry.history(db, job['batch_id'], basis, scope)
            manual_copy = copy_registry.manual_fields(db, job['batch_id'])
        saved_conflicts = copy_registry.recheck_saved(rows, report['rows'], copy_ids, copy_history,
                                                     incomplete, preserve=True)
        with market_session(publisher,bound) as upstream:
            remote=SerializedRemote(upstream)
            refresh_types, refresh_nodes = types is None, nodes is None
            if refresh_types:
                types=taxonomy_options(remote.taxonomy())
            if nodes is None:
                from .walmart_publishing import normalize_nodes
                nodes=normalize_nodes(remote.nodes())
            if refresh_types or refresh_nodes:
                with generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                    checked_context(db,job)
                    if refresh_types:
                        cache_put(db,bound,'taxonomy',types)
                    if refresh_nodes:
                        cache_put(db,bound,'nodes',nodes)
            by_sku={v['platform_sku']:(i,v) for i in basis['items'] for v in i['variants']}
            family_types={}
            from .listing_source_attributes import contents
            from .listing_variant_rules import semantic_preferences
            group_rows = {}
            for member in rows:
                group_rows.setdefault(member['listing_id'], []).append(member)
            parent_sources = {i['listing_id']: parent_dimension_sources(
                sources[i['listing_id']], i, group_rows.get(i['listing_id'], [])) for i in basis['items']}
            preferences = {}
            # 类目按父商品协调。
            # 两个子项可并行生成属性，但首次确定共享类目时需要在同族内同步。
            family_locks={r['listing_id']:threading.Lock() for r in rows}
            metadata_lock=threading.Lock()
            deferred = set()

            @contextmanager
            def allocation_transaction():
                with job_lock, generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                    guarded_context(db,job)
                    yield db

            def process_row(original):
                try:
                    with sku_database_work(stopped):
                        generate_row(original)
                except DraftNoLongerEditable:
                    progress(original['platform_sku'], 'skipped', '已有提交结果，保留并跳过',
                             dict(state='skipped', issues=[], fields={}, rounds=[]))
                except DatabaseBusy as exc:
                    # Do not unwind the coordinator and cancel every other in-flight SKU.
                    sku = original['platform_sku']
                    with job_lock:
                        entry = report['rows'].setdefault(sku, dict(fields={}, rounds=[]))
                        entry.update(state='pending', preparation_state='pending',
                                     issues=[dict(path='', message='数据库繁忙，保留已保存资料，待继续处理')])
                        entry.pop('stage_started_at', None)
                        deferred.add(sku)
                    logger.warning('Generation SKU deferred: job=%s sku=%s reason=%s', jid, sku, exc.reason)

            def generate_row(original):
                sku=original['platform_sku']
                with job_lock:
                    if stopped.is_set():
                        return
                    entry=copy.deepcopy(report['rows'].get(sku,dict(state='running',issues=[],fields={},rounds=[])))

                # 将当前线程的 SKU 与阶段绑定后上报进度，避免进度记在其他行。
                def row_progress(stage,message):
                    progress(sku,stage,message,entry)

                with job_lock, generation_connection(catalog, stopped) as db:
                    # Read only; save_row checks this SKU again under the batch write lock.
                    guarded_context(db,job)
                    status=latest_results(db,job['batch_id']).get(sku,{}).get('status','unsubmitted')
                if status not in writable:
                    entry.update(state='skipped',issues=[dict(path='',message='已有提交结果，保留并跳过')])
                    row_progress('skipped','已有提交结果，保留并跳过')
                    return
                row_progress('collecting',f'正在补全 {sku} 的同 SKU 来源')
                # 每个工作线程独占本行和来源的副本。
                # 模型调用期间其他 SKU 可以独立修改自己的字段。
                item,variant=copy.deepcopy(by_sku[sku]);updated=copy.deepcopy(original)
                provenance={}
                for path,evidence in report.get('previous_fields',{}).get(sku,{}).items():
                    parts=path.split('.',1)
                    value=original.get(parts[0]) if len(parts)==1 else original.get(parts[0],{}).get(parts[1])
                    if evidence.get('value')==value:
                        provenance[path]=copy.deepcopy(evidence)
                entry['fields']=provenance
                for field in manual_copy.get(sku, ()):
                    provenance['visible.' + field] = dict(kind='manual', manual_locked=True,
                        value=original['visible'].get(field), refs=[], reason='保留运营人工编辑的文案')
                entry.pop('copy_audit', None)
                entry.pop('copy_warning', None)
                entry.pop('title_warning', None)
                copy_ready = False
                issues=[];blockers=[];schema=None;facts={};expected_identity=copy.deepcopy(original['identification'])
                try:
                    # Amazon quote collection is already complete and persisted above.
                    # Do not launch a second competing fetch of the same page during AI filling.
                    if item.get('source') in ('Amazon','Amazon_CA') and 'source_collection' in entry:
                        collection=entry['source_collection']
                        if collection.get('facts'):
                            facts,detail_collection=supplement_facts(catalog,sources[item['listing_id']],item,variant,ai,collection['facts'],live=collection.get('method') != 'catalog')
                            if detail_collection.get('state')=='conflict':
                                collection=detail_collection
                            elif detail_collection.get('copy_differences'):
                                collection = collection | {'copy_differences': detail_collection['copy_differences'],
                                                           'message': detail_collection['message']}
                            if detail_collection.get('dynamic_changes'):
                                collection = collection | {'dynamic_changes': detail_collection['dynamic_changes']}
                        else:
                            facts=source_facts(sources[item['listing_id']],item,variant)
                    elif report.get('source_mode') == 'fill':
                        facts = source_facts(sources[item['listing_id']],item,variant)
                        collection = dict(state='catalog', message='使用商品库已保存资料')
                    else:
                        facts,collection=supplement_facts(catalog,sources[item['listing_id']],item,variant,ai)
                    entry['collection']=collection
                    if collection.get('state')=='conflict':
                        from .listing_source_evidence import blocking_source_conflict
                        if blocking_source_conflict(item, collection):
                            blockers.append(dict(path='',message=collection['message'],source_digest=item['source_digest']))
                        else:
                            fields = [path.removeprefix('.content.attributes.')
                                      for path in collection.get('conflicts', [])]
                            collection = collection | dict(
                                state='warning',
                                message=('补采属性与商品库当前资料不同' + ('：' + '、'.join(fields[:10]) if fields else '')
                                         + '；已按当前商品库同 SKU 资料继续填充，最终校验仍检查草稿必填项'))
                            entry['collection'] = collection
                    row_progress('collecting',f'正在准备 {sku} 的图片，优先复用商品库已保存图片')
                    from .source_images import collect_images, localize_row, recover_imported_images
                    urls=[updated['visible'].get('mainImageUrl',''),
                          *updated['visible'].get('productSecondaryImageURL',[]),
                          *(variant.get('content',{}).get('images')
                            or ((entry.get('source_collection') or {}).get('image_collection') or {}).get('images',[]))]
                    capture = entry.get('source_collection') or {}
                    saved_gallery = (capture.get('image_collection')
                                     if capture.get('asin') == variant.get('asin') and variant.get('asin') else None)
                    image_collection=collect_images(catalog,item['listing_id'],variant['sku'],urls,
                                                    saved_gallery=saved_gallery)
                    if 'source_collection' in entry:
                        from .source_images import reuse_verified_source_gallery
                        image_collection=reuse_verified_source_gallery(
                            image_collection,entry['source_collection'],variant.get('asin',''))
                    # 库内旧图全部失效时，只对该 SKU 尝试恢复；本轮刚补采的页面不再重抓。
                    if report.get('source_mode') != 'fill' and ('source_collection' not in entry or
                            (entry['source_collection'].get('method') == 'catalog' and not image_collection['images'])):
                        image_collection=recover_imported_images(catalog,item,variant,urls,image_collection)
                    entry['image_collection']=image_collection
                    localize_row(updated,image_collection)
                    # Feed AI the collected bytes, not a second download of the same external URL.
                    variant=copy.deepcopy(variant)
                    if image_collection['images']:
                        variant.setdefault('content',{})['images']=image_collection['images']
                        variant['_collected_images']=image_collection['images']
                    row_progress('generating',f'正在生成 {sku} 刊登资料')
                    try:
                        lid=updated['listing_id']
                        with family_locks[lid]:
                            if lid in family_types:
                                pt=family_types[lid]
                                decision=dict(kind='family',reason='沿用同一来源商品整组已确定的类目',refs=[])
                            else:
                                choices={r['product_type'] for r in rows if r['listing_id']==lid and r['product_type']}
                                if len(choices)>1:
                                    raise ListingAIError('同组子变体的类目不一致，请在商品类型中统一选择一次后重新生成')
                                seed=copy.deepcopy(updated)
                                if choices:
                                    seed['product_type']=next(iter(choices))
                                pt,decision=choose_type(seed,item,facts,types,ai)
                                family_types[lid]=pt
                    except ListingAIError as exc:
                        issues.append(dict(path='product_type',message=str(exc)))
                        blockers.append(dict(path='product_type',value=updated['product_type'],message=str(exc),source_digest=item['source_digest']))
                        raise
                    prior_type=provenance.get('product_type',{})
                    if (original['product_type'] and pt!=original['product_type'] and
                            (prior_type.get('manual_locked') or prior_type.get('kind') not in ('source','ai_source','family'))):
                        blockers.append(dict(path='product_type',value=original['product_type'],source_digest=item['source_digest'],
                            message='现有人工商品类型与来源不一致，请确认类目后重新生成，系统未覆盖人工选择'))
                        raise ListingAIError('现有人工商品类型与来源不一致，已保留人工选择')
                    updated['product_type']=pt
                    if decision['kind']!='existing' or 'product_type' not in provenance:
                        provenance['product_type']=decision | {'value':pt}
                    # Only resource allocation holds the batch lock; upstream
                    # exemption reads must not block other SKU progress writes.
                    apply_prerequisites(catalog,bound,updated,item,nodes,remote,provenance,allocation_transaction)
                    expected_identity=copy.deepcopy(updated['identification'])
                    if not updated['fulfillment_center_id'] and len(nodes)==1:
                        updated['fulfillment_center_id']=nodes[0]['id']
                        provenance['fulfillment_center_id']=dict(kind='user_rule',value=nodes[0]['id'],refs=[],reason='绑定店铺唯一启用发货仓')
                    with metadata_lock:
                        with job_lock, generation_connection(catalog, stopped) as db:
                            schema=cache_value(db,bound,'spec',stored['version'],pt)
                        if schema is None:
                            schema=normalize_spec(remote.spec(pt,stored['version']),pt,stored['version'])
                            with job_lock, generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                                guarded_context(db,job);cache_put(db,bound,'spec',schema,stored['version'],pt)
                    # Only the first worker of a fully selected new family asks the model.
                    # Its siblings need not wait: the guarded final planner consumes the choice.
                    members = group_rows[lid]
                    with job_lock:
                        rank_family = len(members) > 1 and lid not in preferences
                        if rank_family:
                            preferences[lid] = {}
                    if rank_family and all(not m.get('variant_manual') and m['platform_sku'] not in family_history
                            and (scope is None or m['platform_sku'] in scope) for m in members):
                        group_content = contents({'items': [item]}, sources)
                        preferences[lid] = semantic_preferences(members, group_content, schema, pt, ai)
                        if preferences[lid]:
                            entry['variant_preferences'] = preferences[lid]
                    try:
                        if image_collection['images']:
                            visual,vision=image_evidence(catalog,updated,variant,ai,schema)
                        else:
                            visual,vision=[],dict(state='failed',images=[],message=image_collection['message'])
                        entry['vision']=vision
                        if visual:
                            facts['visual_evidence']=[v for v in visual if v.get('attribute')!='listingImageRole']
                    except ListingAIError as exc:
                        entry['vision']=dict(state='failed',message=str(exc),images=[])
                    if entry.get('source_collection', {}).get('method') == 'browser' and not updated.get('variant_manual'):
                        from .listing_variants import SHARED_ATTRIBUTES, allowed_axes, source_value
                        from .listing_source_evidence import live_attributes
                        axes, props = allowed_axes(schema, updated['product_type'])
                        live_attrs = live_attributes({}, entry['source_collection'].get('facts', {}).get('content.attributes') or {})
                        for key in dict.fromkeys((*SHARED_ATTRIBUTES, *axes)):
                            if key not in props or key in (updated.get('variant_reviewed_fields') or []):
                                continue
                            value = source_value({'attributes': live_attrs}, key, props[key])
                            if value is not None and value != updated['visible'].get(key):
                                updated['visible'][key] = value
                                provenance['visible.' + key] = dict(kind='source', value=value, refs=['content.attributes'],
                                                                    reason='按本轮同 ASIN 商品页更新变体属性')
                    from .listing_title_generation import TitleRewrite
                    template = item.get('reuse_template') or {}
                    updated['visible']['brand'] = basis['brand']
                    title = TitleRewrite(updated, facts, provenance,
                                         extra_brands=[*item.get('source_brands', []), template.get('brand', '')],
                                         frozen_copy=(variant.get('content') or {}).get('copy'), template=bool(template))
                    updated,issues=fill_row(updated,schema,facts,ai,provenance,family_tax=family_tax,
                                            title_rewrite=title, parent_sources=parent_sources[lid])
                    copy_ready = not blockers and not any(i['path'] in ('visible.productName','visible.keyFeatures') for i in issues)
                    if title.needs_rewrite(updated['visible']):
                        entry['title_warning'] = title.rewrite_warning()
                    warning = title.warning(updated['visible'])
                    if warning:
                        entry['brand_warning'] = warning
                    else:
                        entry.pop('brand_warning', None)
                except (ListingAIError,ValueError) as exc:
                    if not facts:
                        blockers.append(dict(path='',message='同 SKU 来源无法核实，请处理来源后重新生成',source_digest=item['source_digest']))
                    if not issues:
                        issues=[dict(path='',message=str(exc) if isinstance(exc,ListingAIError) else '资料生成失败，请检查来源和官方规格')]
                entry['issues']=issues
                entry['generation_issues']=copy.deepcopy(issues)
                if copy_ready:
                    key = copy_registry.matched(updated, copy_ids)
                    past = set(copy_history[key])
                    digest = fingerprint({k:v for k,v in facts.items() if k.startswith(('content.', 'detail.'))})
                    attempts = 0
                    pending_fields = set()
                    while True:
                        if key in incomplete:
                            audit = dict(policy=copy_registry.POLICY, status='review', attempts=0,
                                         fields=list(copy_registry.FIELDS), reason='历史记录与来源 SKU 对应关系不一致，无法核对文案')
                        else:
                            audit = differentiate(updated, schema, facts, ai, title.excluded, provenance, past,
                                                  budget=2-attempts)
                        attempts += audit['attempts']
                        pending_fields.update(audit.get('fields', ()))
                        if audit['status'] == 'review':
                            for field in pending_fields:
                                path = 'visible.' + field
                                if provenance.get(path, {}).get('kind') == 'ai_composed':
                                    if field == 'productName' and (not original['visible'].get(field)
                                            or title.needs_rewrite(original['visible'])):
                                        # Keep the rewritten draft for review, never restore the supplier title.
                                        # No duplicate is registered or marked resolved.
                                        continue
                                    if field in original['visible']:
                                        updated['visible'][field] = original['visible'][field]
                                    else:
                                        updated['visible'].pop(field, None)
                                    provenance.pop(path)
                            if key not in incomplete:
                                copy_registry.review_saved(audit, updated['visible'], past)
                        audit.update(attempts=attempts, snapshot=copy_registry.snapshot_hash(updated), identity=key)
                        entry['copy_audit'] = audit
                        if not title.needs_rewrite(updated['visible']):
                            entry.pop('title_warning', None)
                        reservation = (key, digest) if audit['status'] != 'review' else None
                        try:
                            registered_history = save_row(updated,expected_identity,entry,blockers,reservation=reservation)
                            # Compare concurrent acceptances outside the database lock.
                            past.update(registered_history or ())
                            copy_registry.update_warning(entry, updated['visible'], past)
                            break
                        except copy_registry.ConcurrentCopy as collision:
                            # Rolled back: retry only copy, without the job/batch/identity locks.
                            past.update(collision.args[0])
                else:
                    save_row(updated,expected_identity,entry,blockers)
                seen=set()
                for round_number in range(MAX_REPAIR_ROUNDS+1):
                    row_progress('validating',f'正在校验 {sku} 的上架资料')
                    with job_lock, generation_connection(catalog, stopped) as db:
                        snapshot,_=guarded_context(db,job)
                        snapshot=dict(snapshot)
                    # Remote exemption queries and row checks must not occupy the
                    # batch's save/progress lock. Persisting still rechecks the job
                    # and live revision, so manual edits cannot be overwritten.
                    candidate_row=next(r for r in json.loads(snapshot['rows_json']) if r['platform_sku']==sku)
                    exemption_checks={}
                    category=next((t['category'] for t in types if t['name']==candidate_row['product_type']),None)
                    if candidate_row['identification']['mode']=='exemption' and category is not None:
                        from .walmart_publishing import approved_exemption
                        exemption_checks[sku]=approved_exemption(remote,candidate_row,category,
                            candidate_row['identification']['submission_id'])
                    with generation_connection(catalog, stopped) as db:
                        validation=check_rows(db,snapshot,remote,bound,skus={sku},exemption_checks=exemption_checks)
                    current_errors=validation['rows'][sku]['errors']
                    # Collection conflicts and blocked prerequisites cannot be
                    # hidden by a formally valid set of ordinary attributes.
                    entry['issues']=current_errors
                    if not current_errors or schema is None or round_number==MAX_REPAIR_ROUNDS:
                        break
                    digest=fingerprint(dict(row=updated,errors=summarize_generation_issues(current_errors),facts=facts))
                    if digest in seen or not repair_fields(updated,schema,current_errors,provenance):
                        break
                    seen.add(digest)
                    row_progress('repairing',f'正在修复 {sku} 第{round_number+1}轮')
                    with job_lock, generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                        guarded_context(db,job)
                        db.execute('INSERT INTO listing_preparation_rounds VALUES(?,?,?,?,?,?,?)',
                            (jid,sku,round_number+1,digest,'started',encoded({'errors':current_errors}),int(time.time())))
                    try:
                        candidate,repair=repair_row(updated,schema,current_errors,facts,ai,provenance,round_number+1,
                                                    parent_sources=parent_sources[updated['listing_id']])
                    except ListingAIError as exc:
                        repair=dict(state='failed',message=str(exc),issues=current_errors);candidate=updated
                    with job_lock, generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                        guarded_context(db,job)
                        db.execute('UPDATE listing_preparation_rounds SET state=?,data_json=?,updated_at=? WHERE job_id=? AND platform_sku=? AND round=?',
                            (repair['state'],encoded(repair),int(time.time()),jid,sku,round_number+1))
                    entry['rounds'].append(repair)
                    if candidate==updated:
                        break
                    updated=candidate;save_row(updated,expected_identity,entry)
                entry['estimated']=sum(v.get('kind') in ('estimate','visual_inference') for v in provenance.values())
                mark_processed(entry)
                save_row(updated,expected_identity,entry)

            # 每当一个 SKU 返回就补入下一项，慢商品不会阻止同批其他商品完成。
            # A row that has contributed to the processed counter must never
            # enter collecting/generating again during this continuation.
            remaining=iter([row for row in rows
                            if (scope is None or row['platform_sku'] in scope)
                            and row['platform_sku'] not in waiting
                            and report['rows'].get(row['platform_sku'], {}).get('state') not in PROCESSED_GENERATION_STATES])
            pending=set()
            try:
                for _ in range(sku_parallel):
                    original=next(remaining,None)
                    if original is not None:
                        pending.add(workers.submit(job['actor_id'],process_row,original))
                while pending:
                    done,pending=wait(pending,timeout=5,return_when=FIRST_COMPLETED)
                    if not done:
                        # Flush coalesced progress while providers are slow, without a full scan.
                        with job_lock:
                            persist_progress(force=True)
                    for future in done:
                        # 在协调线程取出结果，让工作线程的异常进入批次的失败处理。
                        future.result()
                    for _ in done:
                        original=next(remaining,None)
                        if original is not None:
                            pending.add(workers.submit(job['actor_id'],process_row,original))
            finally:
                if pending:
                    stopped.set()
                for future in pending:
                    future.cancel()
                if pending:
                    wait(pending)

            if deferred:
                raise ListingAIError(f'数据库繁忙，{len(deferred)} 个 SKU 未完成，其余进度已保留。请点击继续生成')

            if waiting:
                report['ready_first'] = False
                with generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                    guarded_context(db, job)
                    db.execute("""UPDATE listing_generation_jobs SET state='awaiting_sources',
                        report_json=?,message=?,updated_at=? WHERE id=? AND state='running' AND revision=?""",
                        (encoded(report), f'已保存就绪商品，待补采 {len(waiting)} 个 SKU 的图文',
                         int(time.time()), jid, job['revision']))
                return

            # This is exactly the validation used by the explicit Validate button.
            with generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                checked_context(db,job)
                db.execute('UPDATE listing_generation_jobs SET report_json=?,message=?,updated_at=? WHERE id=?',
                    (encoded(report),'正在校验选中商品' if scope else '正在进行整批最终校验',int(time.time()),jid))

            last_check = time.monotonic()
            def validation_progress(message):
                nonlocal last_check
                if stopped.is_set() or getattr(catalog, '_closing', False):
                    raise ListingAIError('生成已停止，已保存资料保留')
                if time.monotonic() - last_check < 15:
                    return
                last_check = time.monotonic()
                try:
                    with catalog.connect() as db:
                        cache_batch(db, job['batch_id'])
                        result = db.execute("""UPDATE listing_generation_jobs SET message=?,updated_at=?
                            WHERE id=? AND state='running'""", (message, int(time.time()), jid))
                        if result.rowcount != 1:
                            raise ListingAIError('生成任务已停止，已保存资料保留')
                except DatabaseBusy:
                    logger.warning('Generation validation progress delayed: job=%s', jid)

            validation=validate_document(catalog,job['batch_id'],job['revision'],remote,bound,
                                         skus=report.get('selected_skus'), progress=validation_progress,
                                         variant_preferences=preferences)
            # Final group normalization can advance the document revision. The
            # validator returns the exact guarded revision it persisted.
            job['revision']=validation['revision']
            with generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                saved, _ = checked_context(db,job)
                persisted = {r['platform_sku']:r for r in json.loads(saved['rows_json'])}
                db.execute('UPDATE listing_generation_jobs SET revision=? WHERE id=?',(job['revision'],jid))
            for sku,entry in report['rows'].items():
                if entry['state']=='skipped' or entry.get('source_collection', {}).get('state') == 'deferred':
                    continue
                errors=list(validation['rows'][sku]['errors'])
                errors.extend(saved_conflicts.get(sku, ()))
                audit = entry.get('copy_audit')
                if audit:
                    copy_registry.readback(persisted.get(sku), copy_ids, entry, errors)
                paths={i['path'] for i in summarize_generation_issues(errors)}
                explanations=[i for i in entry.get('generation_issues',[]) if i['path'] in paths]
                entry['issues']=explanations+errors
                entry['state']='review' if errors else 'complete'
                entry['preparation_state']=('needs_prerequisite' if any(prerequisite_issue(i) for i in errors) else 'needs_review') if errors else 'ready'
            with generation_connection(catalog, stopped, batch_id=job['batch_id']) as db:
                stored,_=checked_context(db,job)
                # Persist any evidence conflicts in the same final validation.
                for sku,entry in report['rows'].items():
                    if entry['state']!='skipped' and entry['issues']:
                        validation['rows'][sku]=dict(valid=False,errors=entry['issues'])
                validation['valid_count']=sum(r['valid'] for r in validation['rows'].values())
                db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',(encoded(validation),job['batch_id']))
                schemas={pt:cache_value(db,bound,'spec',stored['version'],pt)
                    for pt in {r['product_type'] for r in json.loads(stored['rows_json']) if r['product_type']}}
                identity=fingerprint(dict(rows=json.loads(stored['rows_json']),basis=json.loads(stored['basis_json']),
                    version=stored['version'],rules=RULES_VERSION,model=vision_identity(ai),channel=getattr(ai.settings,'channel',''),feedback=latest_results(db,job['batch_id']),
                    features=[getattr(ai.settings,'vision',False),getattr(ai.settings,'supplement',False)],resources=resource_digest(db,bound),
                    schemas={pt:fingerprint(s) for pt,s in schemas.items() if s},partner=bound['partner_id'],binding_revision=bound['revision']))
                report.pop('previous_fields',None)
                report['usage']=getattr(ai,'usage_history',[])
                report['validation_id']=validation['id'];report['validated_at']=validation['at']
                count=sum(e.get('preparation_state')=='ready' for e in report['rows'].values())
                db.execute("UPDATE listing_generation_jobs SET state='complete',input_hash=?,report_json=?,message=?,updated_at=? WHERE id=?",
                    (identity,encoded(report),f'生成及校验结束：{count} 个 SKU 资料校验通过',int(time.time()),jid))
                db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
                    (uuid.uuid4().hex,job['batch_id'],job['actor_id'],'generate',now(),encoded({'job_id':jid,'rules':RULES_VERSION})))
    except Exception as exc:
        logger.warning('Generation interrupted: error_type=%s job=%s', type(exc).__name__, jid)
        message=('数据库连接持续繁忙，已保存进度；请点击继续生成处理未完成项' if isinstance(exc,DatabaseBusy)
                 else str(exc) if isinstance(exc,ListingAIError)
                 else '生成遇到延迟或连接异常，已保存进度；可继续生成未完成项')
        with generation_connection(catalog, stopped) as db:
            if report:
                report['usage']=getattr(ai,'usage_history',[])
                db.execute("UPDATE listing_generation_jobs SET state='failed',message=?,report_json=?,updated_at=? WHERE id=? AND state IN ('queued','running')",
                    (message,encoded(report),int(time.time()),jid))
            else:
                # Admission may fail before loading the report; retain the stored checkpoints.
                db.execute("UPDATE listing_generation_jobs SET state='failed',message=?,updated_at=? WHERE id=? AND state IN ('queued','running')",
                    (message,int(time.time()),jid))
    finally:
        with _JOB_STOP_LOCK:
            if _JOB_STOP_EVENTS.get(jid) is stopped:
                _JOB_STOP_EVENTS.pop(jid, None)


# 注册本批次生成状态、显式启动和采集交接的接口。
def generation_routes(catalog, publisher):
    router = APIRouter()
    generation = APIRouter(prefix='/api/prelisting/batches/{bid}/walmart/generation')

    @router.get('/api/prelisting/ai-models')
    def models():
        return public_configuration()

    # 返回此批次最近生成任务与 AI 配置摘要，供界面判断应继续采集还是轮询。
    # HTTP 接口 GET /api/prelisting/batches/{bid}/walmart/generation。
    @generation.get('')
    def read(bid: str, request: Request, detail_sku: str | None = None):
        def load_job():
            with catalog.connect() as db:
                batch(db,bid)
                return public_job(latest(db,bid),db,detail_sku=detail_sku)

        # Never cache full reports, browser handoffs, or the decision to resume a job.
        job = load_job() if detail_sku is None else catalog.cache.read(
            'job', [audience(request), bid, detail_sku], load_job,
            scopes=['progress', 'progress:' + bid, 'checks'],
            accept=lambda j: j['state'] in ('queued', 'running'))
        return editor_response(dict(job=job, **public_configuration()), request)

    # 为指定批次和操作人创建或恢复生成，返回可轮询的任务状态。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/generation。
    from pydantic import BaseModel, ConfigDict, Field
    from typing import Literal

    class ChannelSelection(BaseModel):
        model_config = ConfigDict(extra='forbid')
        channel: Literal['gpt', 'gemini'] | None = None
        mode: Literal['shared', 'collect', 'fill'] = 'shared'
        resume_job_id: str | None = Field(default=None, min_length=1, max_length=64)
        restart: bool = False
        skus: list[str] | None = Field(default=None, min_length=1, max_length=1000)

    @generation.post('')
    def start(bid: str,request: Request,data: ChannelSelection | None = None):
        try:
            ai=None
            if data and data.mode == 'collect':
                if data.skus is not None or data.channel or data.resume_job_id or data.restart:
                    raise HTTPException(422, '单独采集无需选择模型或填充范围')
            elif data and data.channel:
                settings=ListingAISettings(data.channel)
                if not settings.configured:
                    raise ListingAIError('所选 AI 通道未配置，请先完成通道设置')
                ai=ListingAIClient(settings)
            elif public_channels():
                raise ListingAIError('请先选择 AI 模型再开始填充')
            return start_job(catalog,request.app.state.walmart_publisher,bid,
                             getattr(request.state,'user',{}).get('id'),
                             ai=ai,source_mode=data.mode if data else 'shared',skus=data.skus if data else None,
                             resume_job_id=data.resume_job_id if data else None, restart=bool(data and data.restart))
        except ListingAIError as exc:
            raise HTTPException(409,str(exc)) from None

    from .listing_shared_collection import SourceReceipts, resume_sources, source_lease, check_source_lease

    # 领取、续租和释放本批次的独占采集会话；查看进度不调用此接口。
    @generation.post('/{jid}/source-session/{action}')
    def session_action(bid: str, jid: str, action: str, request: Request):
        with catalog.connect() as db:
            write_lock(db, batch_id=bid)
            return source_lease(db, bid, jid, getattr(request.state, 'user', {}).get('id'),
                                request.headers.get('X-Generation-Session'), action)


    # 用当前批次、任务和逐 SKU 采集回执验证本轮结果，成功后继续排队生成。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/generation/{jid}/sources。
    @generation.post('/{jid}/sources')
    def resume(bid: str, jid: str, data: SourceReceipts, request: Request):
        return resume_sources(catalog,request.app.state.walmart_publisher,bid,jid,data.captures,
                              getattr(request.state,'user',{}).get('id'),token=request.headers.get('X-Generation-Session', ''),deferred=data.deferred,collect_only=data.collect_only)

    # 终止尚在等待来源采集的任务并更新状态，已经写好的资料仍可查看。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/generation/{jid}/cancel-sources。
    # 显式错误：409 该采集任务不属于当前批次或操作者；409 任务已进入生成阶段，请刷新查看进度。
    @generation.post('/{jid}/cancel-sources')
    def cancel_sources(bid: str, jid: str, request: Request):
        with catalog.connect() as db:
            write_lock(db, batch_id=bid)
            row=db.execute('SELECT * FROM live_generation_jobs WHERE id=? AND batch_id=?',(jid,bid)).fetchone()
            if not row or row['actor_id']!=getattr(request.state,'user',{}).get('id'):
                raise HTTPException(409,'该采集任务不属于当前批次或操作者')
            if row['state']!='awaiting_sources':
                raise HTTPException(409,'任务已进入生成阶段，请刷新查看进度')
            report = json.loads(row['report_json'])
            if (report.get('source_lease') or {}).get('until', 0) > time.time():
                check_source_lease(report, request.headers.get('X-Generation-Session'))
            db.execute("UPDATE listing_generation_jobs SET state='interrupted',message=?,updated_at=? WHERE id=?",
                       ('本轮采集已停止，可重新采集；商品库已取得的记录保留',int(time.time()),jid))
            return public_job(db.execute('SELECT * FROM live_generation_jobs WHERE id=?',(jid,)).fetchone())

    @generation.post('/{jid}/cancel')
    def cancel(bid: str, jid: str, request: Request):
        """Cooperatively stop one AI job while preserving its last saved SKU progress."""
        actor_id = getattr(request.state, 'user', {}).get('id')
        with catalog.connect() as db:
            write_lock(db, batch_id=bid)
            row = db.execute('SELECT * FROM live_generation_jobs WHERE id=? AND batch_id=?',
                             (jid, bid)).fetchone()
            if not row or row['actor_id'] != actor_id:
                raise HTTPException(409, '该生成任务不属于当前批次或操作者')
            if row['state'] not in ('queued', 'running', 'awaiting_sources'):
                return public_job(row)
            with _JOB_STOP_LOCK:
                signal = _JOB_STOP_EVENTS.get(jid)
                if signal:
                    signal.set()
            db.execute("UPDATE listing_generation_jobs SET state='interrupted',message=?,updated_at=? WHERE id=?",
                       ('已手动停止，已完成 SKU 和已保存资料保留；可继续未完成项', int(time.time()), jid))
            return public_job(db.execute('SELECT * FROM live_generation_jobs WHERE id=?', (jid,)).fetchone())
    router.include_router(generation)
    return router

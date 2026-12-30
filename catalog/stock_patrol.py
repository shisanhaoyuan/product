"""Stock-only patrol. One observation per Amazon market and child ASIN, shared across offers."""
import io
import json
import logging
import re
import zipfile
from pathlib import Path
from time import time
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from .amazon_markets import location_matches, market_config, product_path_matches
from .auth import PATROL_ROLE
from .database import is_postgres, resource_locks
from .listing_stock import availability_state
from .store_performance import store_catalog
from .store_price_watch import sku_asins, values_sql, verified_origins
from .walmart_publishing import binding

Market = Literal['US', 'CA']
DAY = 86400
logger = logging.getLogger(__name__)

ISSUES = {
    'page': '商品页未核实（未记录具体原因）', 'timeout': '页面读取超时（未收到巡检阶段）',
    'closed': '巡检标签页已关闭', 'reader': '插件读取商品页面异常',
    'identity': '页面地址与子 ASIN 未能核对一致', 'redirect': 'ASIN 跳转',
    'missing_product': '页面加载后未找到商品 ASIN', 'invalid_receipt': '库存回传校验失败（422）',
    'verification_timeout': 'Amazon 验证等待超时', 'postal_timeout': '配送邮编核对超时',
    'identity_timeout': '商品身份核对超时', 'variant_timeout': '等待目标变体超时',
    'offer_timeout': '购买区读取超时', 'missing': '购买区未显示可读取的库存文字',
    'unstable': '库存文字未稳定', 'conflict': '购买区库存提示不一致',
    'unconfirmed': '普通购买选项未确认', 'unknown': '未识别到明确库存',
    'legacy': '旧记录（未分类）',
}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS amazon_stock_links(
        store_id INTEGER NOT NULL, partner TEXT NOT NULL, revision INTEGER NOT NULL,
        sku TEXT NOT NULL, market TEXT NOT NULL, asin TEXT NOT NULL,
        PRIMARY KEY(store_id,sku))""")
    db.execute('CREATE INDEX IF NOT EXISTS stock_origin ON amazon_stock_links(market,asin)')
    db.execute("""CREATE TABLE IF NOT EXISTS amazon_stock_checks(
        market TEXT NOT NULL, asin TEXT NOT NULL, due BIGINT NOT NULL DEFAULT 0,
        lease TEXT NOT NULL DEFAULT '', until_at BIGINT NOT NULL DEFAULT 0, actor INTEGER NOT NULL DEFAULT 0,
        checked BIGINT NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '',
        previous_at BIGINT NOT NULL DEFAULT 0, previous_state TEXT NOT NULL DEFAULT '',
        attempted BIGINT NOT NULL DEFAULT 0, issue TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(market,asin))""")
    db.execute('CREATE INDEX IF NOT EXISTS stock_due ON amazon_stock_checks(market,due,asin)')
    db.execute("""CREATE TABLE IF NOT EXISTS amazon_stock_history(
        id TEXT PRIMARY KEY, market TEXT NOT NULL, asin TEXT NOT NULL, at BIGINT NOT NULL,
        state TEXT NOT NULL, evidence TEXT NOT NULL, change_kind TEXT NOT NULL, issue TEXT NOT NULL)""")
    for table in ('amazon_stock_checks', 'amazon_stock_history'):
        columns = {'issue_code': "TEXT NOT NULL DEFAULT ''"}
        if table == 'amazon_stock_checks':
            columns['rechecks'] = 'INTEGER NOT NULL DEFAULT 0'
        if is_postgres(db):
            for name, definition in columns.items():
                db.execute(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {definition}')
        else:
            existing = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
            for name, definition in columns.items():
                if name not in existing:
                    db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
    db.execute("CREATE INDEX IF NOT EXISTS stock_review_due ON amazon_stock_checks(market,due,asin) WHERE issue<>''")
    db.execute('CREATE INDEX IF NOT EXISTS stock_history_time ON amazon_stock_history(market,at)')
    db.execute("""CREATE TABLE IF NOT EXISTS amazon_stock_runners(
        market TEXT NOT NULL, actor INTEGER NOT NULL, run_id TEXT NOT NULL,
        seq INTEGER NOT NULL, seen BIGINT NOT NULL, phase TEXT NOT NULL, detail TEXT NOT NULL,
        busy INTEGER NOT NULL, slots INTEGER NOT NULL, completed INTEGER NOT NULL,
        progress BIGINT NOT NULL, asin TEXT NOT NULL, PRIMARY KEY(market,actor,run_id))""")
    if is_postgres(db):
        db.execute("ALTER TABLE amazon_stock_runners ADD COLUMN IF NOT EXISTS diagnostic TEXT NOT NULL DEFAULT ''")
    elif 'diagnostic' not in {r[1] for r in db.execute('PRAGMA table_info(amazon_stock_runners)')}:
        db.execute("ALTER TABLE amazon_stock_runners ADD COLUMN diagnostic TEXT NOT NULL DEFAULT ''")
    db.execute("""CREATE TABLE IF NOT EXISTS amazon_stock_helper_events(
        market TEXT NOT NULL, actor INTEGER NOT NULL, run_id TEXT NOT NULL,
        seq INTEGER NOT NULL, at BIGINT NOT NULL, phase TEXT NOT NULL, detail TEXT NOT NULL,
        asin TEXT NOT NULL, PRIMARY KEY(market,actor,run_id,seq))""")
    db.execute('CREATE INDEX IF NOT EXISTS stock_helper_time ON amazon_stock_helper_events(market,at)')
    db.execute('CREATE INDEX IF NOT EXISTS stock_runner_seen ON amazon_stock_runners(market,seen)')
    db.execute('CREATE INDEX IF NOT EXISTS stock_leases ON amazon_stock_checks(market,until_at)')
    db.execute("""CREATE TABLE IF NOT EXISTS amazon_stock_sync(
        market TEXT PRIMARY KEY, job TEXT NOT NULL, started BIGINT NOT NULL, updated BIGINT NOT NULL,
        finished BIGINT NOT NULL, message TEXT NOT NULL)""")


# Only current, verified bindings can drive the queue. A rebound store must first be re-read.
LINKS = """amazon_stock_links l JOIN walmart_accounts a ON a.store_id=l.store_id
    AND a.partner_id=l.partner AND a.revision=l.revision AND a.marketplace=l.market
    AND a.status='verified' AND a.encrypted_credentials<>''
    JOIN listing_stores s ON s.id=l.store_id AND s.active=1"""
ACTIVE = f"EXISTS(SELECT 1 FROM {LINKS} WHERE l.market=c.market AND l.asin=c.asin)"
PRIOR = """EXISTS(SELECT 1 FROM keepa_checks k WHERE k.market=c.market AND k.asin=c.asin
    AND (k.checked>0 OR k.outcome IN ('no_quote','nonstandard','newer') OR k.review<>''))"""


def resolve(db, sid, partner, market, items):
    """Match actual store SKUs. Neither a legacy link guess nor a parent ASIN is evidence."""
    config = market_config(market)
    skus = [sku for sku, item in items.items()
            if item['lifecycle'].upper() == 'ACTIVE' and item['published'].upper() == 'PUBLISHED']
    if not skus:
        return {}
    mapped = sku_asins(db, skus, config, None)
    # Reservations are permanent: do not borrow another shop's SKU or an old partner's claim.
    blocked = {r[0] for r in db.execute(f"""SELECT p.platform_sku FROM platform_skus p
        LEFT JOIN walmart_listing_claims w ON w.store_id=p.store_id AND w.platform_sku=p.platform_sku
        LEFT JOIN walmart_listing_attempts t ON t.id=w.attempt_id
        WHERE p.platform_sku IN ({values_sql(db)}) AND (p.store_id<>? OR t.partner_id<>?)""",
                                      (json.dumps(skus), sid, partner))}
    candidates = {sku: next(iter(ids)) for sku, ids in mapped.items() if len(ids) == 1 and sku not in blocked}
    verified = verified_origins(db, set(candidates.values()), config['source'], None)
    return {sku: asin for sku, asin in candidates.items() if asin in verified and re.fullmatch('[A-Z0-9]{10}', asin)}


def refresh_stores(catalog, session, request, market, stores, job):
    """Replace one complete store at a time; no database connection during Marketplace requests."""
    failed = []
    for index, store in enumerate(stores, 1):
        sid = store['id']

        def progress():
            with catalog.connect() as db:
                if not db.execute("""UPDATE amazon_stock_sync SET updated=?,message=?
                        WHERE market=? AND job=?""", (int(time()), f"读取店铺 {index}/{len(stores)} · {store['name']}",
                                                     market, job)).rowcount:
                    raise RuntimeError('巡检同步已被替换')
        try:
            progress()
            with catalog.connect() as db:
                _, bound = binding(db, sid, store['partner_id'], include_spec=False)
                if bound['marketplace'] != market:
                    continue
            with session(request, sid, bound=bound) as (remote, _):
                items = store_catalog(remote, progress)
            with catalog.connect() as db:
                _, current = binding(db, sid, store['partner_id'], include_spec=False)
                if current['revision'] != bound['revision']:
                    raise RuntimeError('店铺绑定已变化')
                links = resolve(db, sid, bound['partner_id'], market, items)
                if not db.execute('UPDATE amazon_stock_sync SET updated=? WHERE market=? AND job=?',
                                  (int(time()), market, job)).rowcount:
                    return
                db.execute('DELETE FROM amazon_stock_links WHERE store_id=?', (sid,))
                if links:
                    db.executemany('INSERT INTO amazon_stock_links VALUES(?,?,?,?,?,?)',
                                   [(sid, bound['partner_id'], bound['revision'], sku, market, asin)
                                    for sku, asin in sorted(links.items())])
                    db.execute("""INSERT INTO amazon_stock_checks(market,asin)
                        SELECT DISTINCT market,asin FROM amazon_stock_links WHERE store_id=?
                        ON CONFLICT DO NOTHING""", (sid,))
        except Exception as exc:
            logger.warning('Stock patrol market=%s event=sync_error store=%s job=%s error=%s '
                           'reason=读取店铺清单失败 action=保留上次清单', market, sid, job, type(exc).__name__)
            failed.append(store['name'])
    message = f'已同步 {len(stores)-len(failed)}/{len(stores)} 家店铺'
    if failed:
        message += '，读取失败，保留上次清单：' + '、'.join(failed)
    with catalog.connect() as db:
        db.execute('UPDATE amazon_stock_sync SET finished=?,updated=?,message=? WHERE market=? AND job=?',
                   (int(time()), int(time()), message, market, job))


HELPER_REASONS = {
    'helper': '巡检助手异常（未提供具体错误码）', 'window': '巡检专用窗口操作失败',
    'helper_version': '巡检助手版本或功能不兼容', 'helper_permission': '巡检助手未获当前商品库授权',
    'helper_disconnected': '页面与巡检助手的消息连接已断开', 'helper_timeout': '巡检助手握手超过10秒未响应',
    'window_timeout': '助手已响应，10秒内未确认专用窗口就绪',
    'window_full': '专用窗口已满且没有可复用标签页', 'slots_full': '本站已有4个巡检任务占用名额',
}
STAGES = {'startup': '启动巡检', 'probe': '恢复检测', 'capture': '商品巡检',
          'sync': '同步店铺清单', 'claim': '领取任务', 'result': '回传库存'}
FAULTS = {
    'window_unavailable': '专用窗口不存在或创建失败', 'tab_unavailable': '标签页不存在或无法操作',
    'storage_limit': '插件存储超限', 'network': '网络请求失败，未收到HTTP响应',
    'TimeoutError': '请求超时', 'AbortError': '请求中止', 'SyntaxError': '数据解析异常',
    'SecurityError': '浏览器安全限制', 'TypeError': '类型错误', 'ReferenceError': '引用错误',
    'other': '未分类异常',
}
HTTP_REASONS = {401: '登录失效', 403: '请求被拒绝', 409: '任务冲突', 422: '请求参数校验失败',
                429: '请求频率受限', 500: '服务内部错误', 502: '网关错误', 503: '服务不可用', 504: '网关超时'}


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra='forbid')
    run_id: str = Field(pattern='^[0-9a-f]{32}$')
    seq: int = Field(ge=1, le=2147483647)
    phase: Literal['starting', 'syncing', 'running', 'idle', 'verification', 'location',
                   'retry', 'paused', 'failed']
    detail: Literal['', 'identity', 'postal', 'offer', 'variant', 'verification',
                    'helper', 'window', 'request', 'report', 'closed', 'helper_version',
                    'helper_permission', 'helper_disconnected', 'helper_timeout',
                    'window_timeout', 'window_full', 'slots_full'] = ''
    stage: Literal['', 'startup', 'probe', 'capture', 'sync', 'claim', 'result'] = ''
    fault: Literal['', 'plugin', 'http', 'network', 'window_unavailable', 'tab_unavailable', 'storage_limit',
                   'TimeoutError', 'AbortError', 'SyntaxError', 'TypeError', 'SecurityError', 'ReferenceError',
                   'other'] = ''
    http_status: int | None = Field(default=None, ge=100, le=599)
    attempt: int = Field(default=0, ge=0, le=3)
    busy: int = Field(ge=0, le=4)
    slots: int = Field(ge=1, le=4)
    completed: int = Field(ge=0, le=2147483647)
    asin: str = Field(default='', pattern='^([A-Z0-9]{10})?$')


def diagnosis(data):
    # Only server-owned text and bounded numbers reach the journal and admin panel.
    if data.phase == 'paused':
        return '巡检端主动暂停'
    if data.phase not in ('retry', 'failed'):
        return ''
    reason = HELPER_REASONS.get(data.detail) or {
        'request': '同步或领取任务失败', 'report': '库存回传失败', 'closed': '巡检页面关闭',
    }.get(data.detail, '巡检端未提供具体原因')
    if data.stage in ('sync', 'claim', 'result'):
        reason = STAGES[data.stage] + '失败'
    elif data.stage:
        reason = STAGES[data.stage] + '：' + reason
    if data.http_status:
        reason += f' HTTP {data.http_status} ' + HTTP_REASONS.get(data.http_status, '请求异常')
    elif data.fault in FAULTS:
        reason += '，' + FAULTS[data.fault]
    if data.attempt:
        reason += f'（第{data.attempt}次）'
    return reason


def log_transition(market, actor, data, old, reason):
    event = data.phase
    detail, asin = data.detail, data.asin
    if event == 'failed':
        action = {'helper_version': '更新巡检助手并刷新商品库后重启巡检',
                  'helper_permission': '重新连接当前商品库后重启巡检'}.get(detail, '本站已停止，请排查后重启巡检')
    elif event == 'paused':
        action = '等待手动启动'
    elif event == 'retry':
        if detail in HELPER_REASONS:
            action = '暂停本站领新任务，保留其余页面，每30秒检测'
        elif detail == 'report':
            action = {1: '3秒后重试', 2: '6秒后重试', 3: '回传重试已用尽，等待租约到期'}.get(data.attempt, '检查回传结果')
        else:
            action = '30秒后重试'
    elif old and old['phase'] == 'retry' and old['detail'] in HELPER_REASONS:
        event, detail, asin = 'recovered', old['detail'], old['asin']
        reason = '巡检助手和专用窗口已恢复，原因为：' + old['diagnostic']
        action = '恢复本站任务调度'
    else:
        return
    logger.warning('Stock patrol market=%s event=%s actor=%s run=%s seq=%s asin=%s detail=%s '
                   'stage=%s fault=%s http=%s completed=%s busy=%s/%s reason=%s action=%s',
                   market, event, actor, data.run_id, data.seq, asin or '-', detail or '-', data.stage or '-',
                   data.fault or '-', data.http_status or '-', data.completed, data.busy, data.slots, reason, action)


def heartbeat(db, market, actor, data, now):
    if data.busy > data.slots:
        raise HTTPException(422, '执行数超过并发数')
    if data.seq == 1:
        db.execute('DELETE FROM amazon_stock_runners WHERE seen<?', (now-7*DAY,))
        db.execute('DELETE FROM amazon_stock_helper_events WHERE at<?', (now-7*DAY,))
    reason = diagnosis(data)
    key = (market, actor, data.run_id)
    # Serialize only heartbeats of the same run. Even the first two can arrive concurrently.
    if not is_postgres(db):
        resource_locks(db, [])
    lock = ' FOR UPDATE' if is_postgres(db) else ''
    def current():
        return db.execute("""SELECT phase,detail,asin,diagnostic,seq FROM amazon_stock_runners
                          WHERE market=? AND actor=? AND run_id=?""" + lock, key).fetchone()

    old = current()
    if not old:
        inserted = db.execute("""INSERT INTO amazon_stock_runners
            (market,actor,run_id,seq,seen,phase,detail,busy,slots,completed,progress,asin,diagnostic)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(market,actor,run_id) DO NOTHING""",
            (*key, data.seq, now, data.phase, data.detail, data.busy, data.slots, data.completed, now, data.asin, reason))
        if not inserted.rowcount:
            old = current()
    if old:
        if data.seq <= old['seq'] or old['phase'] in ('paused', 'failed'):
            return None
        db.execute("""UPDATE amazon_stock_runners SET seq=?,seen=?,phase=?,detail=?,busy=?,slots=?,completed=?,
            asin=?,diagnostic=?,progress=CASE WHEN busy=0 OR ?=0 OR ?>completed THEN ? ELSE progress END
            WHERE market=? AND actor=? AND run_id=?""",
            (data.seq, now, data.phase, data.detail, data.busy, data.slots, data.completed,
             data.asin, reason, data.busy, data.completed, now, *key))
        if (old['phase'], old['detail'], old['asin'], old['diagnostic']) == (
                data.phase, data.detail, data.asin, reason):
            return None
    if data.phase in ('retry', 'failed') and data.detail in HELPER_REASONS:
        db.execute("""INSERT INTO amazon_stock_helper_events(market,actor,run_id,seq,at,phase,detail,asin)
                   VALUES(?,?,?,?,?,?,?,?)""", (*key, data.seq, now, data.phase, data.detail, data.asin))
    return old, reason


def monitor(db, now):
    sites = {}
    for market in ('US', 'CA'):
        last = db.execute('SELECT at FROM amazon_stock_history WHERE market=? ORDER BY at DESC LIMIT 1',
                          (market,)).fetchone()
        rows = db.execute("""SELECT phase,detail,seen,busy,slots,progress,asin,diagnostic FROM amazon_stock_runners
            WHERE market=? AND seen>=? ORDER BY seen DESC""", (market, now-7*DAY)).fetchall()
        live = [r for r in rows if now-r['seen'] < 150 and r['phase'] not in ('paused', 'failed')]
        runners = []
        for r in live or rows[:1]:
            item = dict(r)
            if r['phase'] not in ('paused', 'failed'):
                if now-r['seen'] >= 150:
                    item['phase'] = 'offline'
                elif r['busy'] and now-r['progress'] >= 180 and r['phase'] == 'running':
                    item['phase'] = 'stalled'
            runners.append(item)
        pending = 0
        if not live:
            pending = db.execute('SELECT COUNT(*) FROM amazon_stock_checks WHERE market=? AND until_at>?',
                                 (market, now)).fetchone()[0]
        # A new run must not erase the reason the previous run ended.
        previous = next((dict(r) for r in rows if r['phase'] in ('failed', 'paused')), None) if live else None
        event = db.execute("""SELECT at,phase,detail,asin FROM amazon_stock_helper_events
            WHERE market=? AND at>=? ORDER BY at DESC,seq DESC LIMIT 1""", (market, now-7*DAY)).fetchone()
        sites[market] = dict(last=last[0] if last else 0, runners=runners, pending=pending, previous=previous,
                             last_helper_event=dict(event) if event else None)
    return dict(now=now, sites=sites)


class Receipt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    asin: str = Field(pattern='^[A-Z0-9]{10}$')
    lease: str = Field(pattern='^[0-9a-f]{32}$')
    source_url: str = Field(default='', max_length=512)
    postal: str = Field(default='', max_length=32)
    availability: str = Field(default='', max_length=300)
    reason: Literal['', 'missing', 'unstable', 'conflict', 'unconfirmed'] = ''
    failure: Literal['', 'page', 'timeout', 'cancel', 'closed', 'reader', 'identity', 'redirect',
                     'missing_product', 'invalid_receipt', 'verification_timeout', 'postal_timeout',
                     'identity_timeout', 'variant_timeout', 'offer_timeout'] = ''
    observed: str = Field(default='', pattern='^([A-Z0-9]{10})?$')


def claim(db, market, actor, count, now, review_first=None):
    # Lock only selected ASINs. No transaction survives the response to the browser.
    lock = ' FOR UPDATE OF c SKIP LOCKED' if is_postgres(db) else ''
    if not lock:
        resource_locks(db, [])
    tasks = []

    def take(review, limit):
        if limit <= 0:
            return
        condition = "c.issue<>''" if review else "c.issue=''"
        priority = '' if review else f'CASE WHEN {PRIOR} THEN 0 ELSE 1 END,'
        rows = db.execute(f"""SELECT c.asin FROM amazon_stock_checks c
            WHERE c.market=? AND {condition} AND c.due<=? AND c.until_at<=? AND {ACTIVE}
            ORDER BY {priority} c.due,c.asin LIMIT ?{lock}""", (market, now, now, limit)).fetchall()
        for row in rows:
            lease = uuid4().hex
            db.execute("""UPDATE amazon_stock_checks SET lease=?,actor=?,until_at=?
                          WHERE market=? AND asin=?""", (lease, actor, now+660, market, row['asin']))
            task = dict(asin=row['asin'], lease=lease)
            # Old clients echo the whole task into a strict receipt.
            if review_first is not None:
                task['review'] = review
            tasks.append(task)

    if review_first or (review_first is None and count > 1):
        take(True, 1)
    take(False, count - len(tasks))
    take(True, count - len(tasks))
    return tasks


def finish(db, market, actor, data, now):
    config = market_config(market)
    state, evidence = 'unknown', ''
    code = data.failure
    if code == 'redirect' and (not data.observed or data.observed == data.asin):
        code = 'identity'
    if not data.failure:
        try:
            url = urlsplit(data.source_url)
            valid = (url.scheme == 'https' and url.netloc == config['host']
                     and product_path_matches(url.path, data.asin))
        except ValueError:
            valid = False
        if not valid or not location_matches(data.postal, market):
            raise HTTPException(422, '站点、子 ASIN 或配送邮编未通过校验')
        evidence = ' '.join(data.availability.split())
        state = availability_state(evidence)
        if state == 'unknown':
            code = data.reason or 'unknown'
    issue = ISSUES.get(code, '')
    if code in ('redirect', 'identity', 'variant_timeout') and data.observed and data.observed != data.asin:
        issue += f'：{data.asin} → {data.observed}' if code == 'redirect' else f'（页面出现 {data.observed}）'
    resource_locks(db, [f'stock:{market}:{data.asin}'])
    row = db.execute(f"""SELECT c.state,c.issue,c.rechecks FROM amazon_stock_checks c WHERE c.market=? AND c.asin=?
        AND c.lease=? AND c.actor=? AND c.until_at>? AND {ACTIVE}""",
                     (market, data.asin, data.lease, actor, now)).fetchone()
    if not row:
        raise HTTPException(409, '巡检任务已失效或店铺关联已变化')
    key = (market, data.asin, data.lease)
    if data.failure == 'cancel':
        db.execute("""UPDATE amazon_stock_checks SET lease='',until_at=0,actor=0
                      WHERE market=? AND asin=? AND lease=?""", key)
        return {'state': 'cancelled'}
    change = 'unknown'
    rechecks = row['rechecks'] + 1 if issue and row['issue'] else 0
    args = [now, now + (900 if issue else DAY), issue, code, rechecks]
    update = ''
    if not issue:
        previous = row['state']
        if previous:
            change = ('same' if (previous == 'in') == (state == 'in')
                      else 'restored' if state == 'in' else 'lost')
        update = ',previous_at=checked,previous_state=state,checked=?,state=?,evidence=?'
        args.extend([now, state, evidence])
    if not db.execute(f"""UPDATE amazon_stock_checks SET lease='',until_at=0,actor=0,
            attempted=?,due=?,issue=?,issue_code=?,rechecks=?{update} WHERE market=? AND asin=? AND lease=?""",
                      (*args, *key)).rowcount:
        raise HTTPException(409, '任务已交给其他设备')
    db.execute("""INSERT INTO amazon_stock_history
        (id,market,asin,at,state,evidence,change_kind,issue,issue_code) VALUES(?,?,?,?,?,?,?,?,?)""",
               (data.lease, market, data.asin, now, state, evidence, change, issue, code))
    return dict(state=state, change=change)


def review_queue(db, market, now, code, page):
    # Use the same live bindings and deadlines as claim(). Never infer a missing historical reason.
    where = f"c.market=? AND c.issue<>'' AND {ACTIVE}"
    groups = db.execute(f"""SELECT c.issue_code, COUNT(*) AS total,
        COUNT(*) FILTER (WHERE c.until_at>?) AS running,
        COUNT(*) FILTER (WHERE c.until_at<=? AND c.due<=?) AS ready
        FROM amazon_stock_checks c WHERE {where}
        GROUP BY c.issue_code ORDER BY COUNT(*) DESC,c.issue_code""", (now, now, now, market)).fetchall()
    reasons = []
    for row in groups:
        key = row['issue_code'] or 'legacy'
        reasons.append(dict(code=key, label=ISSUES.get(key, '其他异常'), total=row['total']))
    total = sum(r['total'] for r in reasons if not code or r['code'] == code)
    size = 10
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    params = [market]
    if code:
        where += ' AND c.issue_code=?'
        params.append('' if code == 'legacy' else code)
    rows = db.execute(f"""SELECT c.asin,c.attempted,c.due,c.until_at,c.issue,c.rechecks
        FROM amazon_stock_checks c WHERE {where} ORDER BY c.due,c.asin LIMIT ? OFFSET ?""",
                      (*params, size, (page - 1) * size)) if total else []
    return dict(code=code, reasons=reasons, ready=sum(r['ready'] for r in groups), running=sum(r['running'] for r in groups),
                page=page, pages=pages, total=total, items=[dict(row) for row in rows])


def status(db, market, now, review_code='', review_page=1):
    sync = db.execute('SELECT finished,updated,message FROM amazon_stock_sync WHERE market=?', (market,)).fetchone()
    start = now//3600*3600 - 23*3600
    today = (now+28800)//DAY*DAY - 28800
    summary = db.execute(f"""SELECT COUNT(*) AS total,
        COUNT(*) FILTER (WHERE c.checked>?) AS covered,
        COUNT(*) FILTER (WHERE c.until_at>?) AS running,
        COUNT(*) FILTER (WHERE c.issue<>'') AS issues,
        COUNT(*) FILTER (WHERE c.state='in') AS available,
        COUNT(*) FILTER (WHERE c.state='low') AS low,
        COUNT(*) FILTER (WHERE c.state='out') AS unavailable,
        COUNT(*) FILTER (WHERE c.due<=? AND c.until_at<=?) AS pending,
        COUNT(*) FILTER (WHERE c.due<=? AND c.until_at<=? AND c.issue='' AND {PRIOR}) AS priority
        FROM amazon_stock_checks c WHERE c.market=? AND {ACTIVE}""",
                         (now-DAY, now, now, now, now, now, market)).fetchone()
    links = db.execute(f"""SELECT COUNT(*) AS skus, COUNT(DISTINCT l.store_id) AS stores
        FROM {LINKS} WHERE l.market=?""", (market,)).fetchone()
    trend = {t: dict(start=t, success=0, unknown=0) for t in range(start, start+DAY, 3600)}
    for row in db.execute("""SELECT at/3600 AS hr, COUNT(*) FILTER (WHERE issue='') AS success,
            COUNT(*) FILTER (WHERE issue<>'') AS unknown FROM amazon_stock_history
            WHERE market=? AND at BETWEEN ? AND ? GROUP BY at/3600""", (market, start, now)):
        trend[row['hr']*3600].update(success=row['success'], unknown=row['unknown'])
    changes = db.execute("""SELECT COUNT(*) FILTER (WHERE at>=? AND change_kind='lost') AS lost,
        COUNT(*) FILTER (WHERE at>=? AND change_kind='restored') AS restored,
        COUNT(*) FILTER (WHERE at>=? AND issue='') AS success,
        COUNT(*) FILTER (WHERE at>? AND issue='') AS speed
        FROM amazon_stock_history WHERE market=? AND at>=?""",
                         (today, today, today, now-3600, market, min(today, now-3600))).fetchone()
    recent = [dict(r) for r in db.execute("""SELECT asin,at,state,evidence,change_kind,issue,issue_code
        FROM amazon_stock_history WHERE market=? ORDER BY at DESC,id DESC LIMIT 30""", (market,))]
    return dict(market=market, now=now, sync=dict(sync) if sync else None, totals=dict(summary),
                review=review_queue(db, market, now, review_code, review_page),
                skus=links['skus'], stores=links['stores'], today=dict(changes), trend=list(trend.values()), recent=recent)


def check_access(request: Request):
    user = getattr(request.state, 'user', None) or {}
    if not user.get('catalog_admin') and user.get('role') != PATROL_ROLE:
        raise HTTPException(403, '仅商品库管理员或巡检专用账号可使用库存巡检')


def routes(catalog, session, stores):
    router = APIRouter(prefix='/stock-patrol', dependencies=[Depends(check_access)])

    @router.get('/helper.zip')
    def stock_helper():
        root = Path(__file__).resolve().parent.parent / 'browser-helper'
        files = ['stock/manifest.json', 'stock/popup.html', 'stock/stock-worker.js', 'stock/waiting.html',
                 'worker.js', 'popup.js', 'bridge.js', 'location-state.js', 'offers.js',
                 'checkpoint.js', 'amazon.js']
        if not all((root / name).is_file() for name in files):
            raise HTTPException(503, '库存巡检助手文件缺失，请检查部署')
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name in files:
                archive.write(root / name, Path(name).name)
        return Response(output.getvalue(), media_type='application/zip',
                        headers={'Content-Disposition': 'attachment; filename="jiwu-stock-patrol.zip"',
                                 'Cache-Control': 'no-store'})

    @router.get('/monitor')
    def live_status():
        with catalog.connect() as db:
            return monitor(db, int(time()))

    @router.post('/{market}/heartbeat')
    def update_runner(market: Market, request: Request, data: Heartbeat):
        actor, now = request.state.user['id'], int(time())
        with catalog.connect() as db:
            change = heartbeat(db, market, actor, data, now)
        if change:
            log_transition(market, actor, data, *change)
        return {'now': now}

    @router.get('/{market}')
    def overview(market: Market, review_code: str = Query('', max_length=32), review_page: int = Query(1, ge=1)):
        if review_code and review_code not in ISSUES:
            raise HTTPException(422, '未知复查原因')
        with catalog.connect() as db:
            return status(db, market, int(time()), review_code, review_page)

    @router.post('/{market}/sync')
    def sync(market: Market, request: Request, background: BackgroundTasks, force: bool = False):
        selected = [s for s in stores() if s['marketplace'] == market]
        now, job = int(time()), uuid4().hex
        with catalog.connect() as db:
            resource_locks(db, ['stock-sync:'+market])
            row = db.execute('SELECT * FROM amazon_stock_sync WHERE market=?', (market,)).fetchone()
            if row and not row['finished'] and row['updated'] > now-600:
                return {'state': 'loading'}
            if row and not force and row['finished'] > now-DAY:
                return {'state': 'ready'}
            db.execute("""INSERT INTO amazon_stock_sync VALUES(?,?,?,?,0,'正在同步店铺')
                ON CONFLICT(market) DO UPDATE SET job=excluded.job,started=excluded.started,
                updated=excluded.updated,finished=0,message=excluded.message""", (market, job, now, now))
        background.add_task(refresh_stores, catalog, session, request, market, selected, job)
        return {'state': 'loading'}

    @router.post('/{market}/claim')
    def next_items(market: Market, request: Request, count: int = Query(1, ge=1, le=4),
                   review_first: bool | None = None):
        with catalog.connect() as db:
            return claim(db, market, request.state.user['id'], count, int(time()), review_first)

    @router.post('/{market}/result')
    def result(market: Market, request: Request, data: Receipt):
        with catalog.connect() as db:
            return finish(db, market, request.state.user['id'], data, int(time()))

    return router

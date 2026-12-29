"""Recoverable feed polling and first inventory initialization for new Canadian listings."""
import asyncio
import json
import time
import uuid
from types import SimpleNamespace

from fastapi import HTTPException

from .database import is_postgres, write_lock
from .listing_submit_queue import queue_catalog_lock


def enqueue(db,aid,actor_id):
    db.execute('''INSERT INTO listing_result_tasks
        (attempt_id,actor_id,state,next_at,tries,token,lease_until,last_error) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(attempt_id)
        DO UPDATE SET state=excluded.state,next_at=excluded.next_at,actor_id=excluded.actor_id,last_error='',token='',lease_until=0 ''',
        (aid,actor_id,'pending',int(time.time())+15,0,'',0,''))


def authorized(db,app,actor_id):
    if not app.state.auth:
        return {}
    user=db.execute('SELECT id,role,active,must_change_password FROM users WHERE id=?',(actor_id,)).fetchone()
    if not user or not user['active'] or user['must_change_password']:
        raise HTTPException(403,'原提交账号已停用或需修改密码，后台查询暂停；请重新登录后查询')
    return dict(user)


def pending_fulfillment(results):
    return any(row.get('stock_sync_pending') or (row.get('lag_time') or {}).get('state') in
               ('waiting', 'sending', 'unknown', 'pending') for row in results.values())


def tick(app):
    """At most one due task. Each process uses a lease, feed refresh has its own lock."""
    catalog=app.state.catalog;token=uuid.uuid4().hex;task=None
    with catalog.connect() as db:
        # Only legacy repair takeover changes generation jobs across batches.
        # Never upgrade a shared lock to exclusive in this transaction.
        if not is_postgres(db) or db.execute("""SELECT 1 FROM listing_result_tasks t
                JOIN listing_generation_jobs j ON j.id=t.repair_job_id
                WHERE t.repair_job_id<>'' AND j.state IN ('awaiting_sources','queued','running') LIMIT 1""").fetchone():
            write_lock(db, 'legacy-repair')
            from .listing_retry_takeover import stop_automatic_repairs
            stop_automatic_repairs(db)
        else:
            queue_catalog_lock(db)
        claim_lock=' FOR UPDATE OF t SKIP LOCKED' if is_postgres(db) else ''
        record=db.execute("""SELECT t.*,a.batch_id,a.state AS attempt_state,a.results_json FROM listing_result_tasks t
            JOIN walmart_listing_attempts a ON a.id=t.attempt_id
            WHERE t.state IN ('pending','running','repair_pending') AND t.next_at<=? AND t.lease_until<?
            ORDER BY t.next_at,t.attempt_id LIMIT 1"""+claim_lock,(int(time.time()),int(time.time()))).fetchone()
        if not record:
            return False
        task=dict(record)
        db.execute("UPDATE listing_result_tasks SET state='running',token=?,lease_until=? WHERE attempt_id=?",
                   (token,int(time.time())+300,task['attempt_id']))
    state='pending';error=''
    try:
        with catalog.connect() as db:
            user=authorized(db,app,task['actor_id'])
        if task['attempt_state'] in ('complete','rejected') and not pending_fulfillment(json.loads(task['results_json'])):
            state='complete'
        else:
            from .walmart_publishing import refresh_attempt
            request=SimpleNamespace(app=app,state=SimpleNamespace(user=user))
            # 仅新加拿大刊登处理已登记的首次库存及备货天数。
            result=refresh_attempt(catalog,task['batch_id'],task['attempt_id'],request,inventory_mode='initial')
            if result['state']=='complete' and not pending_fulfillment(result['results']):
                state='complete'
    except HTTPException as exc:
        error=str(exc.detail)
        state='paused' if exc.status_code in (403,404) else 'pending'
    except Exception:
        error='后台查询连接异常，稍后继续查询原批次，不会重复提交'
    with catalog.connect() as db:
        queue_catalog_lock(db)
        db.execute('''UPDATE listing_result_tasks SET state=?,next_at=?,tries=tries+1,token='',lease_until=0,last_error=?
            WHERE attempt_id=? AND token=?''',(state,int(time.time())+min(1800,30*2**min(task['tries'],6)),error,
                                               task['attempt_id'],token))
    return True


async def serve(app):
    from .concurrency import background_call
    while True:
        try:
            await background_call(tick,app)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # Health endpoints remain available; durable tasks survive a restart.
        await asyncio.sleep(15)

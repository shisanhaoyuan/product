"""Retire legacy automatic refilling while preserving manual generation and saved drafts."""
import json
import time

from fastapi import HTTPException


def stop_automatic_repairs(db, bid=None, skus=()):
    """在写事务中停止旧版回执触发的生成；保留草稿与报告，恢复正常结果轮询。"""
    jobs = db.execute("""SELECT j.* FROM listing_generation_jobs j
        WHERE j.state IN ('awaiting_sources','queued','running') AND EXISTS (
            SELECT 1 FROM listing_result_tasks t WHERE t.repair_job_id=j.id)
        """ + (' AND j.batch_id=?' if bid else '') + ' ORDER BY j.id' +
        (' FOR UPDATE OF j' if getattr(db, 'dialect', '') == 'postgresql' else ''), (bid,) if bid else ()).fetchall()
    stamp = int(time.time())
    for job in jobs:
        message = '已停止旧版自动重填，保留已保存资料；重试仅校验并提交，修改资料请手动编辑或生成'
        current = db.execute('SELECT report_json FROM live_generation_jobs WHERE id=?', (job['id'],)).fetchone()
        report = json.loads(current[0])
        report['retry_takeover'] = {'skus': list(skus), 'at': stamp, 'reason': 'automatic_repair_disabled'}
        db.execute("""UPDATE listing_generation_jobs SET state='interrupted',message=?,
            report_json=?,updated_at=? WHERE id=?""", (message, json.dumps(report, ensure_ascii=False), stamp, job['id']))
        db.execute("""UPDATE listing_result_tasks SET state='pending',next_at=0,last_error=?,token='',lease_until=0
            WHERE repair_job_id=?""", (message, job['id']))


def release_waiting_repair(db, bid, skus, *, enabled=False):
    """显式重试可停止旧自动填充；手动生成继续受保护，逐 SKU 校验照常执行。"""
    jobs = db.execute("""SELECT j.*, EXISTS (
        SELECT 1 FROM listing_result_tasks t WHERE t.repair_job_id=j.id
    ) AS automatic_repair FROM listing_generation_jobs j
        WHERE j.batch_id=? AND j.state IN ('awaiting_sources','queued','running')""", (bid,)).fetchall()
    if any(not enabled or not skus or not job['automatic_repair'] for job in jobs):
        raise HTTPException(409, '该批次仍有手动采集或生成任务；请在批次详情查看进度，完成或停止后再重试')
    if jobs:
        stop_automatic_repairs(db, bid, skus)

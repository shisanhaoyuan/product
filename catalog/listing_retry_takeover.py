"""Explicit review retries may replace an idle automatic repair, never active work."""
import json
import time

from fastapi import HTTPException


def release_waiting_repair(db, bid, skus, *, enabled=False):
    """调用方持有写锁并已核对草稿版本和 SKU；先检查全部任务，再原子接管。

    仅审核页重试可停止有修复关联且无有效采集租约的等待任务。保存资料不动，
    旧回执恢复及生成写入将被 interrupted 状态挡住；每个 SKU 仍须通过完整校验。
    """
    jobs = db.execute("""SELECT j.*, EXISTS (
        SELECT 1 FROM listing_result_tasks t WHERE t.repair_job_id=j.id
    ) AS automatic_repair FROM listing_generation_jobs j
        WHERE j.batch_id=? AND j.state IN ('awaiting_sources','queued','running')""", (bid,)).fetchall()
    stamp = int(time.time())
    for job in jobs:
        report = json.loads(job['report_json'])
        if (not enabled or not skus or not job['automatic_repair'] or job['state'] != 'awaiting_sources'
                or (report.get('source_lease') or {}).get('until', 0) > stamp):
            raise HTTPException(409, '该批次仍有采集或生成任务；请在批次详情查看进度。正在执行的任务不能由重试中断')
    for job in jobs:
        message = '已由审核页重试接管，停止等待自动补采；已保存资料保留，缺项商品需单独补齐后重试'
        report = json.loads(job['report_json'])
        report['retry_takeover'] = {'skus': list(skus), 'at': stamp}
        db.execute("""UPDATE listing_generation_jobs SET state='interrupted',message=?,
            report_json=?,updated_at=? WHERE id=?""", (message, json.dumps(report, ensure_ascii=False), stamp, job['id']))
        db.execute("""UPDATE listing_result_tasks SET state='paused',last_error=?,token='',lease_until=0
            WHERE repair_job_id=?""", (message, job['id']))

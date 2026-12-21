"""Durable admission and history for the order API. No connections held during network I/O."""
from datetime import datetime, timedelta, timezone
import json
from time import time
from uuid import uuid4

from fastapi import HTTPException

from .database import write_lock

INTERVAL = 300
MANUAL_DELAY = 30
RUN_TIMEOUT = 240
PLATFORM_ZONE = timezone(timedelta(hours=-8))


def today():
    return datetime.now(PLATFORM_ZONE).date()


def initialize(catalog):
    with catalog.connect() as db:
        write_lock(db, 'order-sync')
        db.execute("""CREATE TABLE IF NOT EXISTS order_sync_runs(
            id TEXT PRIMARY KEY, day TEXT NOT NULL, mode TEXT NOT NULL, actor TEXT NOT NULL,
            started BIGINT NOT NULL, finished BIGINT, state TEXT NOT NULL,
            report TEXT NOT NULL DEFAULT '{}', details TEXT)""")
        db.execute("CREATE INDEX IF NOT EXISTS order_sync_recent ON order_sync_runs(started DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS order_sync_day ON order_sync_runs(day,started DESC)")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS order_sync_active
                      ON order_sync_runs(state) WHERE state='running'""")


def claim(catalog, day, mode, actor=''):
    """Coordinate all app instances; reclaim an abandoned run after its hard timeout."""
    with catalog.connect() as db:
        write_lock(db, 'order-sync')
        now = int(time())
        db.execute("""UPDATE order_sync_runs SET state='interrupted',finished=?
                      WHERE state='running' AND started<=?""", (now, now - INTERVAL))
        if db.execute("SELECT 1 FROM order_sync_runs WHERE state='running' LIMIT 1").fetchone():
            if mode == 'auto':
                return None
            raise HTTPException(409, '采购链接正在同步，请稍后查看同步日志')
        if mode == 'auto' and db.execute("""SELECT 1 FROM order_sync_runs
                WHERE started>? AND day=? AND mode IN ('auto','manual') LIMIT 1""",
                (now - INTERVAL, day)).fetchone():
            return None
        if mode == 'manual' and db.execute("""SELECT 1 FROM order_sync_runs
                WHERE started>? AND mode='manual' LIMIT 1""", (now - MANUAL_DELAY,)).fetchone():
            raise HTTPException(429, '手动同步间隔为 30 秒，请稍后再试')
        token = uuid4().hex
        db.execute("""INSERT INTO order_sync_runs(id,day,mode,actor,started,state)
                      VALUES(?,?,?,?,?,'running')""", (token, day, mode, actor, now))
        db.execute("DELETE FROM order_sync_runs WHERE started<?", (now - 30 * 86400,))
        return token


def finish(catalog, token, state, report, details):
    with catalog.connect() as db:
        # Keep only the latest full detail per day; don't replicate order data every five minutes.
        updated = db.execute("""UPDATE order_sync_runs SET finished=?,state=?,report=?,details=?
            WHERE id=? AND state='running'""", (int(time()), state, json.dumps(report, ensure_ascii=False),
                                                json.dumps(details, ensure_ascii=False) if details else None, token))
        if updated.rowcount and details is not None:
            db.execute("""UPDATE order_sync_runs SET details=NULL
                WHERE day=(SELECT day FROM order_sync_runs WHERE id=?) AND id<>? AND details IS NOT NULL""",
                (token, token))


def history(catalog, day):
    now = int(time())
    with catalog.connect() as db:
        rows = db.execute("""SELECT id,day,mode,actor,started,finished,state,report
            FROM order_sync_runs ORDER BY started DESC LIMIT 30""").fetchall()
        detail = db.execute("""SELECT started,details FROM order_sync_runs
            WHERE day=? AND details IS NOT NULL ORDER BY started DESC LIMIT 1""", (day,)).fetchone()
        last = db.execute("SELECT max(started) FROM order_sync_runs WHERE mode='manual'").fetchone()[0]
    runs = []
    for row in rows:
        data = dict(row)
        data.update(json.loads(data.pop('report')))
        if data['state'] == 'running' and data['started'] <= now - INTERVAL:
            data['state'] = 'interrupted'
        runs.append(data)
    return dict(runs=runs, running=any(r['state'] == 'running' for r in runs),
                cooldown=max(0, (last or 0) + MANUAL_DELAY - now),
                snapshot=json.loads(detail['details']) if detail else None,
                snapshot_at=detail['started'] if detail else None)

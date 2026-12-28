"""Shared Keepa account readings and usage breakdown. No credentials or ASINs stored."""
import time
from fastapi import HTTPException

from . import keepa
from .database import write_lock

TTL = 30


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS keepa_live(
        id INTEGER PRIMARY KEY, started BIGINT NOT NULL DEFAULT 0, observed BIGINT NOT NULL DEFAULT 0,
        remaining INTEGER, rate INTEGER, refill_at BIGINT, attempted BIGINT NOT NULL DEFAULT 0,
        lease_until BIGINT NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0)""")
    db.execute("INSERT INTO keepa_live(id) VALUES(1) ON CONFLICT DO NOTHING")
    db.execute("""CREATE TABLE IF NOT EXISTS keepa_usage_minutes(
        minute BIGINT NOT NULL, market TEXT NOT NULL, manual INTEGER NOT NULL, patrol INTEGER NOT NULL,
        successes INTEGER NOT NULL, PRIMARY KEY(minute, market))""")


def observe(db, data, started):
    if not isinstance(data, dict) or data.get('error') or not valid_count(data.get('tokensLeft')):
        return False
    now = int(time.time()*1000)
    rate, delay = data.get('refillRate'), data.get('refillIn')
    rate = rate if valid_count(rate) and rate > 0 else None
    refill = now + delay if valid_count(delay) and delay >= 0 else None
    # A slow /token response must never overwrite a more recent product lookup.
    updated = db.execute("""UPDATE keepa_live SET remaining=?,rate=COALESCE(?,rate),refill_at=?,
                  started=?,observed=?,failed=0 WHERE id=1 AND started<=?""",
               (data['tokensLeft'], rate, refill, started, now, started)).rowcount
    if updated:
        # Use the same rate for dispatch and reporting. Never replenish local reservations here.
        db.execute("""UPDATE keepa_budget SET remaining=?,reported=?,refill=COALESCE(?,refill)
                      WHERE id=1""", (data['tokensLeft'], now//1000, rate))
    return True


def valid_count(value):
    return type(value) is int and -(2**31) <= value < 2**31


def refresh(catalog, key, force):
    now = int(time.time()*1000)
    cutoff = now - (5000 if force else TTL*1000)
    # Claim across all workers; release the database connection before HTTP.
    with catalog.connect() as db:
        row = db.execute('SELECT * FROM keepa_live WHERE id=1').fetchone()
        if row['lease_until'] > now or max(row['attempted'], row['observed']) > cutoff:
            return
        if not db.execute("""UPDATE keepa_live SET attempted=?,lease_until=?
                WHERE id=1 AND lease_until<=? AND attempted<=? AND observed<=?""",
                (now, now+15000, now, cutoff, cutoff)).rowcount:
            return
    try:
        data = keepa.token_status(key)
    except HTTPException:
        data = None
    with catalog.connect() as db:
        write_lock(db, 'keepa')
        valid = observe(db, data, now)
        db.execute("""UPDATE keepa_live SET lease_until=0, failed=CASE WHEN started<=? THEN ? ELSE failed END
                      WHERE id=1 AND attempted=?""", (now, int(not valid), now))


def public(row, configured):
    now = int(time.time()*1000)
    return dict(server_time=now, remaining=row['remaining'] if configured else None,
                refill_at=row['refill_at'] if configured else None, rate=row['rate'] if configured else None,
                observed=row['observed'] if configured else None,
                refreshing=configured and row['lease_until'] > now,
                stale=configured and (bool(row['failed']) or
                    bool(row['observed'] and now-row['observed'] > 2*TTL*1000)))


def record(db, now, manual, market, *, tokens=0, successes=0):
    minute = now//60
    db.execute("""INSERT INTO keepa_usage_minutes VALUES(?,?,?,?,?) ON CONFLICT(minute,market)
        DO UPDATE SET manual=keepa_usage_minutes.manual+excluded.manual,
        patrol=keepa_usage_minutes.patrol+excluded.patrol,
        successes=keepa_usage_minutes.successes+excluded.successes""",
        (minute, market, tokens if manual else 0, 0 if manual else tokens, successes))
    db.execute('DELETE FROM keepa_usage_minutes WHERE minute<?', (minute-2880,))


def history(db, now, markets):
    minute = now//60
    hours = [dict(start=(minute-1439+i*60)*60, manual=0, patrol=0) for i in range(24)]
    midnight = (now+28800)//86400*86400-28800
    manual = patrol = speed = 0
    for row in db.execute('SELECT * FROM keepa_usage_minutes WHERE minute BETWEEN ? AND ?',
                          (minute-1439, minute)):
        bucket = hours[23-(minute-row['minute'])//60]
        for key in ('manual', 'patrol'):
            bucket[key] += row[key]
        if row['minute']*60 >= midnight:
            manual += row['manual']
            patrol += row['patrol']
        if row['market'] in markets and minute-row['minute'] < 60:
            speed += row['successes']
    return dict(trend=hours, manual_today=manual, patrol_today=patrol, patrol_speed=speed)

"""Store-scoped, restartable upward price feeds. No database session during network calls."""

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException, Request, Query
from pydantic import BaseModel, ConfigDict, Field

from .credential_vault import decrypt
from .database import read_snapshot
from .giga_presentation import number
from .redis_cache import digest
from .store_price_watch import compare, operator_id
from .walmart_accounts import now
from .walmart_client import WalmartError
from .walmart_publishing_client import PriceFeedRateLimited, SubmissionUnknown

BATCH_SIZE = 500
INTERVAL = 370
PAGE_PAUSE = 0.35
logger = logging.getLogger(__name__)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS store_raise_jobs(
        id TEXT PRIMARY KEY,store_id INTEGER NOT NULL,partner TEXT NOT NULL,revision INTEGER NOT NULL,
        actor BIGINT NOT NULL,created TEXT NOT NULL,plan TEXT NOT NULL,stock TEXT NOT NULL,
        state TEXT NOT NULL,part INTEGER NOT NULL,parts INTEGER NOT NULL,next_at BIGINT NOT NULL,
        send_after BIGINT NOT NULL,token TEXT NOT NULL,feed TEXT NOT NULL,tries INTEGER NOT NULL,
        message TEXT NOT NULL)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS raise_active ON store_raise_jobs(store_id)
        WHERE state<>'done'""")
    db.execute("""CREATE TABLE IF NOT EXISTS store_raise_rows(
        job TEXT NOT NULL,part INTEGER NOT NULL,change_id TEXT PRIMARY KEY,asin TEXT NOT NULL,
        expected TEXT NOT NULL,multiplier TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS raise_parts ON store_raise_rows(job,part)")


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshot: str = Field(min_length=1, max_length=64)
    fingerprint: str = Field(min_length=64, max_length=64)
    sku: str = Field(default="", max_length=200)
    stock: Literal["", "lost", "restored", "unknown", "same"] = ""


def candidates(db, sid, bound, items):
    busy = {
        r[0]
        for r in db.execute(
            """SELECT sku FROM walmart_offer_changes
        WHERE store_id=? AND partner=? AND status='pending'
        UNION SELECT platform_sku FROM giga_patrol_actions WHERE store_id=?
        AND status IN ('queued','pending','sending')""",
            (sid, bound["partner_id"], sid),
        )
    }
    return sorted(
        (i["sku"], i["comparison"]["asin"], i["price"], i["comparison"]["suggested"],
         i["comparison"]["shipping"], i["comparison"]["postal_code"])
        for i in items
        if i["comparison"]["advice"] == "up"
        and i["sku"] not in busy
        and i["lifecycle"].upper() != "RETIRED"
        and len(i["sku"]) <= 200
        and i["sku"] not in (".", "..")
        and all(ord(c) >= 32 for c in i["sku"])
        and number(i["comparison"]["suggested"]) <= 99999999
    )


def describe(sid, bound, factor, rows):
    return dict(
        count=len(rows),
        size=BATCH_SIZE,
        interval=INTERVAL,
        fingerprint=digest([sid, bound["partner_id"], bound["revision"], factor, rows]),
    )


def preview(db, sid, bound, items, factor):
    return describe(sid, bound, factor, candidates(db, sid, bound, items))


def register(router, catalog):
    from .walmart_publishing import binding

    @router.post("/{sid}/raises")
    def start(sid: int, request: Request, data: Start):
        from .store_items import Change

        with catalog.connect() as db:
            read_snapshot(db)
            _, bound = binding(db, sid, include_spec=False)
            snapshot = db.execute(
                """SELECT metric FROM walmart_store_rankings
                WHERE store_id=? AND partner=? AND revision=? AND job=? AND state='ready'""",
                (sid, bound["partner_id"], bound["revision"], data.snapshot),
            ).fetchone()
            if not snapshot:
                raise HTTPException(409, "平台数据已更新，请重新查询后确认")
            sql = "SELECT item_json FROM walmart_store_rank_items WHERE store_id=? AND metric=?"
            args = [sid, snapshot[0]]
            if data.sku:
                sql += " AND sku=?"
                args.append(data.sku)
            items = [json.loads(r[0]) for r in db.execute(sql, args)]
            factor = compare(
                db,
                request,
                sid,
                bound["partner_id"],
                bound["marketplace"],
                items,
                include_stock=bool(data.stock),
            )
            rows = candidates(
                db, sid, bound, [i for i in items if not data.stock or i["comparison"]["stock"] == data.stock]
            )
            if not rows or describe(sid, bound, factor, rows)["fingerprint"] != data.fingerprint:
                raise HTTPException(409, "建议价、倍率或待调商品有变化，请重新查询后确认")
        job, actor, created = uuid4().hex, operator_id(request), now()
        parts = (len(rows) + BATCH_SIZE - 1) // BATCH_SIZE
        changes, members = [], []
        for index, (sku, asin, expected, target, shipping, postal) in enumerate(rows):
            change = Change(
                request_id=uuid4(),
                partner=bound["partner_id"],
                revision=bound["revision"],
                sku=sku,
                kind="price",
                expected=expected,
                target=target,
            )
            key = str(change.request_id)
            changes.append(
                (
                    key,
                    sid,
                    change.partner,
                    sku,
                    "price",
                    "",
                    actor,
                    created,
                    json.dumps(dict(change.model_dump(mode="json"), shipping=shipping,
                                    postal_code=postal)),
                    "pending",
                    target,
                    "跟涨排队中",
                )
            )
            members.append((job, index // BATCH_SIZE + 1, key, asin, expected, factor))
        with catalog.connect() as db:
            from .sku_operations import lock_skus, busy
            skus = [c[3] for c in changes]
            lock_skus(db, sid, skus)
            from .walmart_publishing import assert_not_sending
            _, live_bound = binding(db, sid, bound["partner_id"], include_spec=False)
            if live_bound["revision"] != bound["revision"]:
                raise HTTPException(409, "店铺绑定已更新，请重新查询")
            assert_not_sending(db, sid, skus=skus)
            if busy(db, sid, skus):
                raise HTTPException(409, "部分 SKU 正在处理，请重新查询")
            cooldown = (
                db.execute(
                    "SELECT MAX(send_after) FROM store_raise_jobs WHERE store_id=?", (sid,)
                ).fetchone()[0]
                or 0
            )
            changed = db.execute(
                """INSERT INTO store_raise_jobs VALUES(?,?,?,?,?,?,?,?,'queued',1,?,?,?,'','',0,'等待提交')
                ON CONFLICT DO NOTHING""",
                (
                    job,
                    sid,
                    bound["partner_id"],
                    bound["revision"],
                    actor,
                    created,
                    data.fingerprint,
                    data.stock,
                    parts,
                    cooldown,
                    cooldown,
                ),
            )
            if not changed.rowcount:
                raise HTTPException(409, "本店已有跟涨任务，请查看进度")
            db.executemany(
                "INSERT INTO walmart_offer_changes VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                changes,
            )
            db.executemany("INSERT INTO store_raise_rows VALUES(?,?,?,?,?,?)", members)
            count = db.execute(
                """SELECT COUNT(*) FROM store_raise_rows r JOIN walmart_offer_changes c
                ON c.id=r.change_id WHERE r.job=?""",
                (job,),
            ).fetchone()[0]
            if count != len(rows):
                raise HTTPException(409, "部分 SKU 正在调价，请重新查询")
        return dict(id=job, total=len(rows), parts=parts)

    @router.get("/{sid}/raises")
    def progress(sid: int, sku: list[str] = Query(default=[])):
        with catalog.connect() as db:
            _, bound = binding(db, sid, include_spec=False)
            job = db.execute(
                """SELECT id,state,part,parts,message,created FROM store_raise_jobs
                WHERE store_id=? AND partner=? AND revision=? ORDER BY created DESC LIMIT 1""",
                (sid, bound["partner_id"], bound["revision"]),
            ).fetchone()
            if not job:
                return None
            rows = db.execute(
                """SELECT c.status,COUNT(*) AS n FROM store_raise_rows r
                JOIN walmart_offer_changes c ON c.id=r.change_id WHERE r.job=? GROUP BY c.status""",
                (job["id"],),
            )
            counts = {r["status"]: r["n"] for r in rows}
            from .store_price_watch import values_sql

            visible = (
                [
                    dict(r)
                    for r in db.execute(
                        f"""SELECT c.id,c.sku,c.status,c.target FROM store_raise_rows r
                JOIN walmart_offer_changes c ON c.id=r.change_id WHERE r.job=? AND c.sku IN ({values_sql(db)})""",
                        (job["id"], json.dumps(sku[:50])),
                    )
                ]
                if sku
                else []
            )
            return dict(job) | dict(counts=counts, total=sum(counts.values()), visible=visible)


def pending(db, job):
    return [
        dict(r)
        for r in db.execute(
            """SELECT c.id,c.sku,c.target,c.payload,r.expected,r.asin,r.multiplier
        FROM store_raise_rows r JOIN walmart_offer_changes c ON c.id=r.change_id
        WHERE r.job=? AND r.part=? AND c.status='pending'""",
            (job["id"], job["part"]),
        )
    ]


def update(db, job, **fields):
    columns = ",".join(f"{k}=?" for k in fields)
    result = db.execute(
        f"UPDATE store_raise_jobs SET {columns} WHERE id=? AND token=?",
        (*fields.values(), job["id"], job["token"]),
    )
    if not result.rowcount:
        raise RuntimeError("跟涨处理权已转移")
    job.update(fields)


def mark(db, rows, status, message):
    db.executemany(
        "UPDATE walmart_offer_changes SET status=?,message=? WHERE id=? AND status='pending'",
        [(status, message, r["id"]) for r in rows],
    )


def advance(db, job, message):
    last = job["part"] >= job["parts"]
    update(
        db,
        job,
        state="done" if last else "queued",
        part=job["part"] if last else job["part"] + 1,
        next_at=job["send_after"],
        tries=0,
        feed="",
        message=message if last else "等待下一批",
        token="",
    )


def current(db, app, job):
    from .walmart_publishing import binding
    from .listing_result_worker import authorized

    _, bound = binding(db, job["store_id"], job["partner"], include_spec=False)
    if bound["revision"] != job["revision"]:
        raise HTTPException(409, "店铺绑定已变更")
    user = authorized(db, app, job["actor"])
    if user:
        user["catalog_admin"] = bool(
            db.execute("SELECT catalog_admin FROM users WHERE id=?", (job["actor"],)).fetchone()[0]
        )
    return bound, SimpleNamespace(app=app, state=SimpleNamespace(user=user))


def send(app, remote, job):
    from .store_performance import store_catalog
    from .store_items import patch_prices

    catalog = app.state.catalog
    remote.require_scope("price")
    # One paged catalog read per batch, no individual GET/PUT storm.
    live = store_catalog(remote, lambda: time.sleep(PAGE_PAUSE))
    sid = job["store_id"]
    from .store_shipping import attach_shipping
    with catalog.connect() as db:
        requested = pending(db, job)
    attach_shipping(remote, [live[r["sku"]] for r in requested if r["sku"] in live])
    with catalog.connect() as db:
        read_snapshot(db)
        bound, request = current(db, app, job)
        rows = pending(db, job)
        items = [live[r["sku"]] for r in rows if r["sku"] in live]
        factor = compare(
            db, request, sid, job["partner"], bound["marketplace"], items, include_stock=bool(job["stock"])
        )
        targets, skipped = {}, []
        for row in rows:
            sku = row["sku"]
            item = live.get(sku)
            info = item["comparison"] if item else {}
            original = json.loads(row["payload"])
            if (
                factor == row["multiplier"]
                and info.get("asin") == row["asin"]
                and info.get("advice") == "up"
                and info.get("suggested") == row["target"]
                and all(info.get(k) == original.get(k) for k in ("shipping", "postal_code"))
                and number(item["price"]) == number(row["expected"])
                and item["lifecycle"].upper() != "RETIRED"
                and (not job["stock"] or info["stock"] == job["stock"])
            ):
                targets[sku] = row["target"]
            else:
                skipped.append(row)
    with catalog.connect() as db:
        current(db, app, job)
        mark(db, skipped, "skipped", "商品、报价、运费、倍率或平台状态已变化或无法核实，未提交")
        patch_prices(
            db,
            sid,
            job["partner"],
            job["revision"],
            {
                r["sku"]: live[r["sku"]]["price"]
                for r in skipped
                if r["sku"] in live
                and live[r["sku"]]["currency"] == ("CAD" if remote.marketplace == "CA" else "USD")
            },
            live=live,
        )
        if not targets:
            advance(db, job, "已完成核对")
            return
        update(
            db,
            job,
            state="sending",
            next_at=int(time.time()) + 300,
            send_after=int(time.time()) + INTERVAL,
            message="正在提交沃尔玛",
        )
    feed = remote.submit_prices(targets)
    with catalog.connect() as db:
        update(
            db,
            job,
            state="poll",
            feed=feed,
            next_at=int(time.time()) + 300,
            token="",
            tries=0,
            send_after=int(time.time()) + INTERVAL,
            message="沃尔玛处理中",
        )
        mark(db, pending(db, job), "pending", "已提交，等待沃尔玛确认 · " + feed)


def poll(app, remote, job):
    from .store_items import patch_prices
    from .walmart_publishing import read_feed

    summary, details = read_feed(remote, job["feed"])
    states = {r.get("sku"): r.get("ingestionStatus") for r in details}
    terminal = summary.get("feedStatus") in ("PROCESSED", "ERROR")
    with app.state.catalog.connect() as db:
        prices = {}
        waiting = False
        for row in pending(db, job):
            state = states.get(row["sku"])
            if state == "SUCCESS":
                prices[row["sku"]] = row["target"]
                mark(db, [row], "verified", "沃尔玛已确认 · " + job["feed"])
            elif state in ("ERROR", "DATA_ERROR", "SYSTEM_ERROR") or summary.get("feedStatus") == "ERROR":
                mark(db, [row], "failed", "沃尔玛处理失败 · " + job["feed"])
            else:
                waiting = True
        patch_prices(db, job["store_id"], job["partner"], job["revision"], prices)
        if waiting and not terminal and job["tries"] < 30:
            update(db, job, token="", tries=job["tries"] + 1, next_at=int(time.time()) + 60)
        else:
            advance(db, job, "部分结果待回读" if waiting else "本次跟涨已处理")


def tick(app):
    catalog = app.state.catalog
    ts = int(time.time())
    with catalog.connect() as db:
        row = db.execute(
            """SELECT * FROM store_raise_jobs WHERE state<>'done' AND next_at<=?
                          ORDER BY next_at,created LIMIT 1""",
            (ts,),
        ).fetchone()
        if not row:
            return
        job = dict(row)
        token = uuid4().hex
        claim = db.execute(
            """UPDATE store_raise_jobs SET token=?,next_at=?
            WHERE id=? AND token=? AND next_at<=? AND state=?""",
            (token, ts + 900, job["id"], job["token"], ts, job["state"]),
        )
        if not claim.rowcount:
            return
        job["token"] = token
        if job["state"] == "sending":
            mark(db, pending(db, job), "pending", "上次提交被中断，待回读，不重复提交")
            advance(db, job, "提交结果未知，请回读")
            return
    try:
        with catalog.connect() as db:
            bound, _ = current(db, app, job)
        credentials = decrypt(job["store_id"], bound["encrypted_credentials"], bound["marketplace"])
        with app.state.walmart_publisher.session(
            credentials, job["partner"], marketplace=bound["marketplace"]
        ) as remote:
            if job["state"] == "poll":
                poll(app, remote, job)
            else:
                send(app, remote, job)
    except Exception as exc:
        if not job["token"]:
            raise
        with catalog.connect() as db:
            if isinstance(exc, PriceFeedRateLimited):
                due = int(time.time()) + exc.delay
                update(
                    db,
                    job,
                    state="queued",
                    token="",
                    next_at=due,
                    send_after=due,
                    message="平台限流，稍后自动重试",
                )
            elif job["state"] == "poll" and job["tries"] < 30:
                update(
                    db,
                    job,
                    next_at=int(time.time()) + 120,
                    tries=job["tries"] + 1,
                    token="",
                    message="稍后重查回执",
                )
            else:
                unknown = (
                    job["state"] == "poll"
                    or isinstance(exc, SubmissionUnknown)
                    or (job["state"] == "sending" and not isinstance(exc, WalmartError))
                )
                message = (
                    "结果待核对，请回读，未重复提交"
                    if unknown
                    else str(exc.detail)
                    if isinstance(exc, HTTPException)
                    else str(exc)
                    if isinstance(exc, WalmartError)
                    else "跟涨前核对失败，未提交"
                )
                if not isinstance(exc, (HTTPException, WalmartError)):
                    logger.exception("Store price job failed: %s", job["id"])
                mark(db, pending(db, job), "pending" if unknown else "failed", message)
                advance(db, job, message)


async def serve(app):
    from .concurrency import background_call

    while True:
        try:
            await background_call(tick, app)
        except Exception:
            logger.exception("Store price worker interrupted")
        await asyncio.sleep(5)

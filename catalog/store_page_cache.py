"""短期保存沃尔玛脱敏后的列表页，按店铺授权、筛选和分页快照隔离。"""
import hashlib
import json
from threading import Lock
from time import time
from uuid import uuid4

from fastapi import HTTPException

from .database import resource_locks

TTL = 900
PAGE_VERSION = 4  # 商品页按店铺 SKU 配送模板取费，旧邮编报价不可复用。
_locks = [Lock() for _ in range(64)]


def initialize(db):
    """缓存可重建，SQLite 与 PostgreSQL 使用同一表结构。"""
    db.execute("""CREATE TABLE IF NOT EXISTS walmart_page_refresh(
        store_id INTEGER NOT NULL, kind TEXT NOT NULL, cache_key TEXT NOT NULL,
        owner TEXT NOT NULL, expires BIGINT NOT NULL, PRIMARY KEY(store_id,kind,cache_key))""")
    db.execute("""CREATE TABLE IF NOT EXISTS walmart_store_pages(
        store_id INTEGER NOT NULL REFERENCES listing_stores(id), kind TEXT NOT NULL,
        cache_key TEXT NOT NULL, saved BIGINT NOT NULL, page_json TEXT NOT NULL,
        PRIMARY KEY(store_id,kind,cache_key))""")
    db.execute('CREATE INDEX IF NOT EXISTS walmart_store_pages_age ON walmart_store_pages(saved)')


def cached_page(catalog, sid, kind, query, refresh, load, *, cache_empty=True, enrich=None):
    """先校验当前绑定再读缓存；同页首次读取合并，平台错误不覆盖已保存的成功结果。"""
    from .walmart_publishing import binding
    def hit(db, key):
        """读取仍在有效期内的页面；显式刷新始终跳过旧值。"""
        if not refresh:
            row = db.execute('SELECT page_json FROM walmart_store_pages WHERE store_id=? AND kind=? AND cache_key=? AND saved>?',
                             (sid, kind, key, int(time()) - TTL)).fetchone()
            if row:
                return json.loads(row[0])

    with catalog.connect() as db:
        _, bound = binding(db, sid, include_spec=False)
        identity = (bound['marketplace'], bound['partner_id'], bound['revision'])
        key = hashlib.sha256(json.dumps([PAGE_VERSION, identity, query], ensure_ascii=False).encode()).hexdigest()
        if (page := hit(db, key)) is not None:
            return page
    owner = uuid4().hex
    with _locks[int(key[:4], 16) % len(_locks)]:
        with catalog.connect() as db:
            resource_locks(db, [f'store-page:{sid}:{key}'])
            _, current = binding(db, sid, bound['partner_id'], include_spec=False)
            if current['revision'] != bound['revision']:
                raise HTTPException(409, '店铺绑定已变化，请刷新')
            if (page := hit(db, key)) is not None:
                return page
            # Only the newest reader may publish a page. No connection during HTTP.
            db.execute("""INSERT INTO walmart_page_refresh VALUES(?,?,?,?,?)
                         ON CONFLICT(store_id,kind,cache_key) DO UPDATE SET
                         owner=excluded.owner,expires=excluded.expires""",
                       (sid,kind,key,owner,int(time())+180))
        page = load(current)
        with catalog.connect() as db:
            resource_locks(db, [f'store-page:{sid}:{key}'])
            _, live = binding(db, sid, bound['partner_id'], include_spec=False)
            if live['revision'] != bound['revision']:
                raise HTTPException(409, '店铺绑定已变化，请刷新')
            if enrich:
                enrich(db, page, live)
            if not db.execute("""DELETE FROM walmart_page_refresh
                    WHERE store_id=? AND kind=? AND cache_key=? AND owner=? AND expires>?""",
                    (sid,kind,key,owner,int(time()))).rowcount:
                return page
            if not cache_empty and not page['items']:
                db.execute('DELETE FROM walmart_store_pages WHERE store_id=? AND kind=? AND cache_key=?', (sid, kind, key))
                return page
            saved = int(time())
            page['cached_at'] = saved
            db.execute("""INSERT INTO walmart_store_pages(store_id,kind,cache_key,saved,page_json) VALUES(?,?,?,?,?)
                ON CONFLICT(store_id,kind,cache_key) DO UPDATE SET saved=excluded.saved,page_json=excluded.page_json""",
                       (sid, kind, key, saved, json.dumps(page, ensure_ascii=False)))
            if int(key[:2], 16) < 8:
                db.execute('DELETE FROM walmart_store_pages WHERE saved<=?', (saved-TTL,))
                db.execute('DELETE FROM walmart_page_refresh WHERE expires<=?', (saved,))
            return page

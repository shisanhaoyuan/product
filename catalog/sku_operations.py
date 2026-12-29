"""Short PG fences. Durable receipts, not transaction locks, cover the network gap."""
import time
from fastapi import HTTPException

from .database import resource_locks


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS walmart_sku_operations(
        operation_id TEXT PRIMARY KEY, store_id INTEGER NOT NULL, sku TEXT NOT NULL,
        binding_revision INTEGER NOT NULL, state TEXT NOT NULL, started BIGINT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS sku_operations_store ON walmart_sku_operations(store_id,sku)")
    db.execute("""CREATE INDEX IF NOT EXISTS pending_offer_skus ON walmart_offer_changes(store_id,sku)
                  WHERE status='pending'""")


def lock_skus(db, sid, skus):
    resource_locks(db, [f'walmart-submit-store:{sid}'], shared=True)
    resource_locks(db, (f'walmart-inventory:{sid}:{sku}' for sku in skus))


def reserve(db, key, sid, sku, revision):
    db.execute("INSERT INTO walmart_sku_operations VALUES(?,?,?,?,?,?)",
               (key,sid,sku,revision,'preparing',int(time.time())))


def sending(db, key):
    if not db.execute("""UPDATE walmart_sku_operations SET state='sending',started=?
                         WHERE operation_id=? AND state='preparing'""",(int(time.time()),key)).rowcount:
        raise HTTPException(409,'操作已结束，请重新核对')


def release(db, key):
    db.execute('DELETE FROM walmart_sku_operations WHERE operation_id=?',(key,))


def busy(db, sid, skus=None):
    extra = ''
    args = [sid]
    if skus is not None:
        if not skus:
            return False
        extra = ' AND sku IN (' + ','.join('?' for _ in skus) + ')'
        args.extend(skus)
    return db.execute("SELECT 1 FROM walmart_offer_changes WHERE store_id=? AND status='pending'" +
                      extra + ' LIMIT 1',args).fetchone() or db.execute(
        "SELECT 1 FROM giga_patrol_actions WHERE store_id=? AND status IN ('sending','pending')" +
        extra.replace(' AND sku ', ' AND platform_sku ') + ' LIMIT 1',args).fetchone()


def stock_pending(db, sid, skus=None):
    sql = "SELECT 1 FROM walmart_initial_inventory WHERE store_id=? AND state='sent'"
    args = [sid]
    if skus is not None:
        if not skus:
            return False
        sql += ' AND platform_sku IN (' + ','.join('?' for _ in skus) + ')'
        args.extend(skus)
    return db.execute(sql + ' LIMIT 1', args).fetchone()

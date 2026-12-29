"""Small DB-API boundary: bound parameters, rows, and explicit transaction locks.

SQL dialect differences belong in repository queries/schema, not in a SQL rewriter.
SQLite remains available for offline access to historical files and migrations.
"""
import logging
from functools import wraps
import random
import re
import sqlite3
import sys
import time

import psycopg

from .write_timing import Timing

logger = logging.getLogger(__name__)
SLOW_LOCK_SECONDS = 2

INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg.IntegrityError)


class DatabaseBusy(RuntimeError):
    """A bounded database wait elapsed; never expose a DSN or SQL parameters."""

    def __init__(self, message='数据库当前繁忙', *, reason='unknown', sqlstate=None):
        super().__init__(message)
        self.reason = reason
        self.sqlstate = sqlstate


class Row(dict):
    def __getitem__(self, key):
        return tuple(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


def row_factory(cursor):
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: Row(zip(names, values))


def bound_sql(query):
    """Translate only qmark placeholders outside quoted SQL literals/identifiers."""
    return re.sub(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\?",
                  lambda m: '%s' if m[0] == '?' else m[0], query.replace('%', '%%'))


def stored_jsonb(column):
    """查询历史 TEXT JSON 时兼容 U+0000；列名由调用方固定，原记录和字面反斜杠保持原样。"""
    # JSON 的反斜杠成对表示字面反斜杠，只替换剩下的单个反斜杠引入的空字符转义。
    # 常规记录只需一次子串扫描，避免逐份对商品快照执行正则替换。
    return (rf"(CASE WHEN strpos({column}, '\u0000') > 0 THEN "
            rf"regexp_replace({column}, '(?<!\\)((?:\\\\)*)\\u0000', '\1�', 'g') "
            f"ELSE {column} END)::jsonb")


class PostgresConnection:
    dialect = 'postgresql'

    def __init__(self, connection, changes=None, timing=None):
        self.raw = connection
        self.cache_changes = changes
        self.catalog_lock = None
        self.timing = timing or Timing()
        self.wrote = False

    def log_lock_duration(self):
        if self.catalog_lock:
            acquired, caller, pid, scope = self.catalog_lock
            elapsed = time.monotonic() - acquired
            if elapsed >= SLOW_LOCK_SECONDS:
                logger.warning('Catalog lock held: pid=%s caller=%s scope=%s seconds=%.2f', pid, caller, scope, elapsed)

    def execute(self, query, params=()):
        return self._execute(query, tuple(params), many=False)

    def executemany(self, query, rows):
        return self._execute(query, rows, many=True)

    def _execute(self, query, params, *, many):
        started = time.perf_counter()
        try:
            if many:
                cursor = self.raw.cursor()
                cursor.executemany(bound_sql(query), params)
            else:
                cursor = self.raw.execute(bound_sql(query), params)
        finally:
            elapsed = time.perf_counter() - started
            self.timing.calls += 1
            if query.lstrip().lower().startswith('select pg_advisory'):
                self.timing.advisory += elapsed
            else:
                self.timing.sql += elapsed
        if not self.wrote and cursor.rowcount != 0:
            self.wrote = (cursor.statusmessage or '').startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'MERGE '))
        if self.cache_changes is not None and cursor.rowcount != 0:
            self.cache_changes.sql(query)
        return cursor


def is_postgres(db):
    return getattr(db, 'dialect', '') == 'postgresql'


def cache_batch(db, bid):
    changes = getattr(db, 'cache_changes', None)
    if changes is not None:
        changes.batch_id = bid


def resource_locks(db, keys, *, shared=False):
    # Include absent rows (first edit/import). All callers use the same order.
    keys = sorted(set(keys))
    if not is_postgres(db):
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
    elif keys:
        fn = 'pg_advisory_xact_lock_shared' if shared else 'pg_advisory_xact_lock'
        db.execute(f'''SELECT {fn}(hashtextextended('jiwu:' || k,0))
                    FROM unnest(?::text[]) WITH ORDINALITY AS locks(k,n) ORDER BY n''', (keys,))


def lock_batches(db, ids):
    resource_locks(db, ('listing-batch:' + bid for bid in ids))


def retry_transaction(fn):
    """Only wrap DB-only operations with a single commit, never a remote write."""
    @wraps(fn)
    def run(*args, **kwargs):
        for attempt in range(3):
            try:
                return fn(*args, **kwargs)
            except (psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure) as exc:
                if attempt == 2:
                    raise DatabaseBusy(reason='transaction_conflict', sqlstate=exc.sqlstate) from None
                logger.warning('Retrying rolled-back transaction %s (%s)', fn.__name__, exc.sqlstate)
                time.sleep(random.uniform(.01, .04) * (2 ** attempt))
    return run


def _lock_listings(db, listing_ids, source_keys, shared_batches):
    keys = {'listing-write:' + lid for lid in listing_ids}
    keys.update('source-write:' + key for key in source_keys)
    resource_locks(db, keys)
    # Creators take the same listing identities before adding memberships.
    fn = 'pg_advisory_xact_lock_shared' if shared_batches else 'pg_advisory_xact_lock'
    db.execute(f'''SELECT {fn}(hashtextextended('jiwu:listing-batch:' || batch_id,0))
                  FROM (SELECT DISTINCT batch_id FROM prelisting_items
                        WHERE listing_id=ANY(?::text[])) batches ORDER BY batch_id''',
               (list(listing_ids),))


def write_lock(db, scope='catalog', *, batch_id=None, listing_ids=None, source_keys=(), shared_batches=False):
    """Scoped transaction locks. Unscoped calls are reserved for offline maintenance."""
    if batch_id is not None and (scope != 'catalog' or not batch_id):
        raise ValueError('Invalid batch lock scope')
    if listing_ids is not None and (scope != 'catalog' or batch_id is not None or not listing_ids):
        raise ValueError('Invalid listing lock scope')
    if source_keys and listing_ids is None:
        raise ValueError('Source locks require listings')
    if batch_id:
        cache_batch(db, batch_id)
    if is_postgres(db):
        started = time.monotonic()
        acquired = False
        try:
            if batch_id is None and listing_ids is None:
                db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))', ('jiwu:' + scope,))
            else:
                if listing_ids is not None:
                    _lock_listings(db, listing_ids, source_keys, shared_batches)
                else:
                    db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))', ('jiwu:listing-batch:' + batch_id,))
            acquired = True
        finally:
            # Only log code locations and backend IDs, never SQL, parameters or credentials.
            if scope == 'catalog' and isinstance(db, PostgresConnection) and db.catalog_lock is None:
                now = time.monotonic()
                caller = sys._getframe(1)
                while caller.f_back and caller.f_code.co_name in ('generation_connection', '__enter__'):
                    caller = caller.f_back
                name = f"{caller.f_globals.get('__name__')}.{caller.f_code.co_qualname}:{caller.f_lineno}"
                pid = getattr(getattr(db.raw, 'info', None), 'backend_pid', None)
                kind = 'listing' if listing_ids is not None else 'batch' if batch_id is not None else 'catalog'
                if not acquired or now - started >= SLOW_LOCK_SECONDS:
                    logger.warning('Catalog lock wait: pid=%s caller=%s scope=%s seconds=%.2f acquired=%s',
                                   pid, name, kind, now - started, acquired)
                if acquired:
                    db.catalog_lock = now, name, pid, kind
    elif not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')


def read_snapshot(db):
    db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ' if is_postgres(db) else 'BEGIN')


def insert_id(db, query, params):
    if is_postgres(db):
        return db.execute(query + ' RETURNING id', params).fetchone()[0]
    return db.execute(query, params).lastrowid

"""Transactional repository; upstream IDs are scoped by adapter namespace."""
import hashlib
import json
import logging
import sqlite3
import sys
import threading
import time
import weakref
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from .models import ImportBundle
from .catalog_access import visibility
from .giga_presentation import summary as giga_summary
from .categories import CATEGORY_SQL, category_option
from .blacklist import initialize, seller_key, BLOCKED_SQL, active_entries, matches
from .editing import initialize as initialize_editing, register as register_editing
from .database import DatabaseBusy, PostgresConnection, is_postgres, row_factory, write_lock, read_snapshot
from .concurrency import setting
from .generation_dispatch import sku_database_stop
from .product_search import identifier_sql, keyword_sql, parse_identifiers, page_store_skus, variant_preview
from .amazon_pricing import purchase_price
from .redis_cache import Changes, RedisCache
from .write_timing import Timing, current


class _TrackedSQLite(sqlite3.Connection):
    """Use SQLite's table notifications without expanding SQL or its arguments."""
    def track(self, changes):
        self.cache_changes = changes
        def observe(action, table, column, database, trigger):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                changes.table(table)
            return sqlite3.SQLITE_OK
        self.set_authorizer(observe)


def encoded(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _listing_id(namespace, item):
    return hashlib.sha256(f"{namespace}:{item.external_id}".encode()).hexdigest()[:24]


def _lock_import(db, bundle):
    from .import_sources import canonical_source
    keys = set()
    ids = set()
    for item in bundle.listings:
        source = canonical_source(bundle.namespace, item.source)
        ids.add(_listing_id(bundle.namespace, item))
        keys.add(f'{source}:{item.asin or item.external_id}')
        keys.update(f'{source}:{v.asin}' for v in item.variants if v.asin)
    if ids:
        write_lock(db, listing_ids=ids, source_keys=keys)
    elif not is_postgres(db):
        write_lock(db, 'empty-import')


class Catalog:
    cache = None  # Schema initialization precedes the first cached read.

    def __init__(self, path):
        self._pool = None
        self._pool_finalizer = None
        self._pool_lock = threading.Lock()
        self.postgres = str(path).startswith(('postgresql://', 'postgres://'))
        if self.postgres:
            self.path = str(path)
            with self.connect() as db:
                write_lock(db, 'schema')
                db.raw.execute(Path(__file__).with_name('postgres.sql').read_text())
                from .supplier_schema import initialize as initialize_suppliers
                initialize_suppliers(db, True)
                from .giga_patrol import initialize as initialize_patrol
                initialize_patrol(db)
                from .prelisting import initialize as initialize_prelisting
                initialize_prelisting(db)
                from .walmart_accounts import initialize as initialize_walmart
                initialize_walmart(db)
                from .walmart_publishing import initialize as initialize_publishing
                initialize_publishing(db)
                from .listing_generation_jobs import initialize as initialize_generation
                initialize_generation(db)
                if not db.execute('SELECT 1 FROM migrations WHERE version=7').fetchone():
                    from .projection import rebuild
                    rebuild(db)
                db.executemany('INSERT INTO migrations VALUES(?) ON CONFLICT DO NOTHING',
                               [(v,) for v in (1,2,3,5,6,7)])
                from .source_capture import initialize as initialize_source_capture
                initialize_source_capture(db)
                from .account_activity_stats import initialize as initialize_activity_stats
                initialize_activity_stats(db)
                if not db.execute('SELECT 1 FROM migrations WHERE version=12').fetchone():
                    from .projection import rebuild
                    rebuild(db)
                    db.execute('INSERT INTO migrations VALUES(12) ON CONFLICT DO NOTHING')
                from .saleyee_pricing import initialize as initialize_saleyee_pricing
                initialize_saleyee_pricing(db, True)
                from .saleyee_addresses import initialize as initialize_saleyee_addresses
                initialize_saleyee_addresses(db, True)
                from .product_ranges import initialize as initialize_product_ranges
                initialize_product_ranges(db, True)
                from .amazon_import import initialize as initialize_amazon_import
                initialize_amazon_import(db)
                from .import_sources import initialize as initialize_import_sources
                initialize_import_sources(db, True)
            self.cache = RedisCache(self.path)
            return
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS migrations(version INTEGER PRIMARY KEY);
                INSERT OR IGNORE INTO migrations VALUES(1);
                CREATE TABLE IF NOT EXISTS products(
                    id TEXT PRIMARY KEY, source TEXT NOT NULL, asin TEXT NOT NULL,
                    UNIQUE(source, asin));
                CREATE TABLE IF NOT EXISTS listings(
                    id TEXT PRIMARY KEY, product_id TEXT NOT NULL REFERENCES products(id),
                    namespace TEXT NOT NULL, external_id TEXT NOT NULL,
                    sku TEXT NOT NULL, store TEXT NOT NULL, brand TEXT NOT NULL,
                    template TEXT NOT NULL, uploaded_at TEXT NOT NULL,
                    observed_at TEXT NOT NULL, evidence_kind TEXT NOT NULL,
                    saved INTEGER NOT NULL, complete INTEGER NOT NULL, verified INTEGER NOT NULL,
                    search_text TEXT NOT NULL, data_json TEXT NOT NULL, digest TEXT NOT NULL,
                    UNIQUE(namespace, external_id));
                CREATE INDEX IF NOT EXISTS listing_store ON listings(store,uploaded_at);
                CREATE INDEX IF NOT EXISTS listing_product ON listings(product_id);
                CREATE TABLE IF NOT EXISTS variants(
                    listing_id TEXT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
                    sku TEXT NOT NULL, asin TEXT NOT NULL, data_json TEXT NOT NULL,
                    PRIMARY KEY(listing_id,sku));
                CREATE INDEX IF NOT EXISTS variant_asin ON variants(asin);
                CREATE TABLE IF NOT EXISTS snapshots(
                    id INTEGER PRIMARY KEY, listing_id TEXT NOT NULL REFERENCES listings(id),
                    digest TEXT NOT NULL, observed_at TEXT NOT NULL,
                    evidence_kind TEXT NOT NULL, data_json TEXT NOT NULL,
                    UNIQUE(listing_id,digest));
                CREATE TABLE IF NOT EXISTS imports(
                    id INTEGER PRIMARY KEY, at TEXT NOT NULL, namespace TEXT NOT NULL,
                    label TEXT NOT NULL, digest TEXT NOT NULL, result_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS listing_import_attribution(
                    listing_id TEXT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
                    actor_key TEXT NOT NULL, actor_id INTEGER, actor_name TEXT NOT NULL DEFAULT '', imported_at TEXT NOT NULL,
                    PRIMARY KEY(listing_id,actor_key));
                CREATE INDEX IF NOT EXISTS listing_imported_at ON listing_import_attribution(imported_at);
            """)

            from .supplier_schema import initialize as initialize_suppliers
            initialize_suppliers(db)
            from .giga_patrol import initialize as initialize_patrol
            initialize_patrol(db)
            initialize(db)
            initialize_editing(db)
            from .prelisting import initialize as initialize_prelisting
            initialize_prelisting(db)
            from .walmart_accounts import initialize as initialize_walmart
            initialize_walmart(db)
            from .walmart_publishing import initialize as initialize_publishing
            initialize_publishing(db)
            from .listing_generation_jobs import initialize as initialize_generation
            initialize_generation(db)
            from .images import initialize as initialize_images
            initialize_images(db)
            from .source_capture import initialize as initialize_source_capture
            initialize_source_capture(db)
            from .account_activity_stats import initialize as initialize_activity_stats
            initialize_activity_stats(db)
            db.execute('INSERT OR IGNORE INTO migrations VALUES(12)')
            from .saleyee_pricing import initialize as initialize_saleyee_pricing
            initialize_saleyee_pricing(db)
            from .saleyee_addresses import initialize as initialize_saleyee_addresses
            initialize_saleyee_addresses(db)
            from .product_ranges import initialize as initialize_product_ranges
            initialize_product_ranges(db)
            from .amazon_import import initialize as initialize_amazon_import
            initialize_amazon_import(db)
            from .import_sources import initialize as initialize_import_sources
            initialize_import_sources(db)
        self.cache = RedisCache(self.path.resolve())

    def pool(self):
        from psycopg_pool import ConnectionPool
        with self._pool_lock:
            if self._pool is None:
                size = setting('CATALOG_DB_POOL_SIZE', 32, maximum=64)
                # Share one limit across all providers and batches in this process.
                self._sku_slots = threading.BoundedSemaphore(max(1, size * 3 // 4))
                self._pool = ConnectionPool(
                    self.path, min_size=0,
                    max_size=size,
                    max_waiting=setting('CATALOG_DB_POOL_WAITING', 128, maximum=256),
                    timeout=setting('CATALOG_DB_POOL_TIMEOUT', 30, maximum=30),
                    max_idle=60, reconnect_timeout=10, num_workers=2,
                    kwargs=dict(row_factory=row_factory, connect_timeout=5,
                                application_name='jiwu'),
                    check=ConnectionPool.check_connection, open=True)
                self._pool_finalizer = weakref.finalize(self, self._pool.close)
            return self._pool

    def close(self):
        if self.cache:
            self.cache.close()
        with self._pool_lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None
                self._pool_finalizer.detach()
                self._pool_finalizer = None

    @contextmanager
    def _checkout(self):
        pool = self.pool()
        stopped = sku_database_stop.get()
        if stopped is None:
            with pool.connection() as connection:
                yield connection
            return
        from psycopg_pool import PoolTimeout, TooManyRequests
        slots = self._sku_slots
        deadline = time.monotonic() + pool.timeout
        while not slots.acquire(timeout=0.2):
            if stopped.is_set() or time.monotonic() >= deadline:
                raise PoolTimeout()
        try:
            # Only checkout may be retried. Never replay AI, a transaction
            # body or an uncertain commit.
            for attempt in range(4):
                remaining = deadline - time.monotonic()
                if stopped.is_set() or remaining <= 0:
                    raise PoolTimeout()
                entered = False
                try:
                    with pool.connection(timeout=min(remaining, 3 * (attempt+1))) as connection:
                        entered = True
                        if stopped.is_set():
                            raise PoolTimeout()
                        yield connection
                    return
                except (TooManyRequests, PoolTimeout):
                    delay = min(0.25 * 2**attempt, deadline - time.monotonic())
                    if entered or attempt == 3 or delay <= 0 or stopped.wait(delay):
                        raise
                    logging.getLogger(__name__).warning('Generation database checkout retry=%s', attempt+1)
        finally:
            slots.release()

    @contextmanager
    def connect(self):
        changes = Changes() if self.cache and self.cache.configured else None
        if self.postgres:
            import psycopg
            from psycopg_pool import PoolTimeout, TooManyRequests
            db = None
            request_timing = current.get()
            timing = request_timing or Timing()
            started = time.perf_counter()
            releasing = None
            try:
                with self._checkout() as connection:
                    timing.pool += time.perf_counter() - started
                    db = PostgresConnection(connection, changes, timing)
                    try:
                        db.execute("SET LOCAL lock_timeout='20s'")
                        db.execute("SET LOCAL statement_timeout='120s'")
                        yield db
                    finally:
                        releasing = time.perf_counter()
            except (PoolTimeout, TooManyRequests, psycopg.errors.LockNotAvailable,
                    psycopg.errors.QueryCanceled) as exc:
                reason = ('pool_timeout' if isinstance(exc, PoolTimeout) else
                          'pool_queue_full' if isinstance(exc, TooManyRequests) else
                          'lock_timeout' if isinstance(exc, psycopg.errors.LockNotAvailable) else
                          'query_canceled')
                # Do not log the exception: driver messages may contain SQL or a DSN.
                sqlstate = getattr(exc, 'sqlstate', None)
                logging.getLogger(__name__).warning('Database busy: reason=%s sqlstate=%s', reason, sqlstate)
                raise DatabaseBusy(reason=reason, sqlstate=sqlstate) from None
            finally:
                if releasing is not None:
                    timing.release += time.perf_counter() - releasing
                elif db is None:
                    timing.pool += time.perf_counter() - started
                if db is not None:
                    db.log_lock_duration()
            if changes:
                invalidating = time.perf_counter()
                self.cache.invalidate(changes)
                timing.invalidate += time.perf_counter() - invalidating
            if request_timing is None and db.wrote:
                caller = sys._getframe(2)
                name = f"{caller.f_globals.get('__name__')}.{caller.f_code.co_qualname}"
                timing.report('TX', name, 200, time.perf_counter() - started, -1)
            return
        db = sqlite3.connect(self.path, timeout=20, factory=_TrackedSQLite if changes else sqlite3.Connection)
        if changes:
            db.track(changes)
        db.row_factory = sqlite3.Row
        db.create_function("seller_key", 1, seller_key, deterministic=True)
        register_editing(db)
        from .product_ranges import encoded_metrics
        db.create_function('product_filter_metrics', 1, encoded_metrics, deterministic=True)
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()
        if changes:
            self.cache.invalidate(changes)

    def ingest(self, bundle: ImportBundle, actor_id=None, *, connection=None):
        result = dict(created=0, updated=0, unchanged=0, older_skipped=0, snapshots_added=0)
        seen = set()
        rank = {"source_only": 0, "editor_snapshot": 1, "persisted_readback": 2}
        with (nullcontext(connection) if connection is not None else self.connect()) as db:
            # An injected connection belongs to the already-locked caller transaction.
            if connection is None:
                _lock_import(db, bundle)
            from .import_history import context_data, previous_result
            context = context_data(bundle.import_context, actor_id)
            imported_at = datetime.now(timezone.utc).isoformat()
            actor_name = ''
            if actor_id is not None:
                users_exist = (db.execute("SELECT to_regclass('public.users')").fetchone()[0]
                               if self.postgres else db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone())
                if users_exist:
                    user = db.execute('SELECT username FROM users WHERE id=?', (actor_id,)).fetchone()
                    actor_name = user['username'] if user else ''

            def record_importer(listing_id):
                actor_key = str(actor_id) if actor_id is not None else 'local'
                db.execute('''INSERT INTO listing_import_attribution(listing_id,actor_key,actor_id,actor_name,imported_at)
                    VALUES(?,?,?,?,?) ON CONFLICT(listing_id,actor_key) DO UPDATE SET actor_id=excluded.actor_id,
                    actor_name=excluded.actor_name,imported_at=excluded.imported_at''',
                    (listing_id, actor_key, actor_id, actor_name, imported_at))
            bundle_digest = hashlib.sha256(encoded(bundle.model_dump()).encode()).hexdigest()
            if context:
                write_lock(db, "import:" + encoded([context[k] for k in ("batch_id","file_id","actor")]))
                previous = previous_result(db, self.postgres, context, bundle_digest)
                if previous is not None:
                    for item in bundle.listings:
                        lid = _listing_id(bundle.namespace, item)
                        if db.execute('SELECT 1 FROM listings WHERE id=?', (lid,)).fetchone():
                            record_importer(lid)
                    return previous
            for item in bundle.listings:
                from .import_sources import canonical_source
                source = canonical_source(bundle.namespace, item.source)
                if source != item.source:
                    item = item.model_copy(update={'source': source})
                if item.external_id in seen:
                    raise ValueError("同一次导入存在重复 external_id")
                seen.add(item.external_id)
                data = item.model_dump()
                raw = encoded(data)
                digest = hashlib.sha256(raw.encode()).hexdigest()
                lid = _listing_id(bundle.namespace, item)
                identity = f"{bundle.namespace}:{item.sku}" if item.source in ("GigaB2B", "GigaB2B_CA", "Saleyee") and not item.asin else item.asin
                pid = hashlib.sha256(f"{item.source}:{identity}".encode()).hexdigest()[:24]
                old = db.execute("SELECT * FROM listings WHERE id=?", (lid,)).fetchone()
                if old:
                    prev = json.loads(old["data_json"])
                    if any(prev[k] != data[k] for k in ("source", "asin", "sku", "store", "template", "record_id")):
                        raise ValueError(f"商品身份冲突：{item.external_id}；不能改变 ASIN、SKU、店铺或模板")
                    prior_variants = {v['sku']: v for v in prev['variants']}
                    for variant in data['variants']:
                        prior = prior_variants.get(variant['sku'])
                        if prior and prior['asin'] and variant['asin'] != prior['asin']:
                            raise ValueError(f"子 SKU 身份冲突：{variant['sku']}；不能更换或清空已确认的 ASIN")
                    if old["digest"] == digest:
                        result["unchanged"] += 1
                        record_importer(lid)
                        continue
                    if datetime.fromisoformat(item.observed_at) < datetime.fromisoformat(old["observed_at"]) or (
                        rank[item.evidence_kind] < rank[old["evidence_kind"]]
                    ):
                        result["older_skipped"] += 1
                        record_importer(lid)
                        continue
                    if datetime.fromisoformat(item.observed_at) == datetime.fromisoformat(old["observed_at"]):
                        raise ValueError(f"同一采集时间内容冲突：{item.external_id}；请使用真实的新采集时间")
                db.execute("INSERT INTO products VALUES(?,?,?) ON CONFLICT DO NOTHING", (pid,item.source,item.asin))
                search = " ".join([item.asin,item.sku,item.platform_sku,item.copy.title,item.seller,
                                   item.store,item.brand,item.creator,item.template,item.source,
                                   *[f"{v.asin} {v.sku} {v.seller}" for v in item.variants]]).casefold()
                db.execute("""INSERT INTO listings VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET product_id=excluded.product_id,
                    brand=excluded.brand, uploaded_at=excluded.uploaded_at,
                    observed_at=excluded.observed_at, evidence_kind=excluded.evidence_kind,
                    saved=excluded.saved,complete=excluded.complete,verified=excluded.verified,
                    search_text=excluded.search_text,data_json=excluded.data_json,digest=excluded.digest""",
                    (lid,pid,bundle.namespace,item.external_id,item.sku,item.store,item.brand,item.template,
                     item.uploaded_at,item.observed_at,item.evidence_kind,int(item.save_succeeded),
                     int(item.fill_complete),int(item.readback_verified),search,raw,digest))
                db.execute("DELETE FROM variants WHERE listing_id=?", (lid,))
                db.executemany("INSERT INTO variants VALUES(?,?,?,?)", [
                    (lid,v.sku,v.asin,encoded(v.model_dump())) for v in item.variants])
                if source in ('Amazon', 'Amazon_CA'):
                    from .keepa_patrol import enqueue
                    enqueue(db, source, [v.asin for v in item.variants] or [item.asin])
                cur = db.execute("INSERT INTO snapshots(listing_id,digest,observed_at,evidence_kind,data_json) VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
                                 (lid,digest,item.observed_at,item.evidence_kind,raw))
                result["snapshots_added"] += cur.rowcount
                result["updated" if old else "created"] += 1
                self.refresh(db, lid)
                record_importer(lid)
            db.execute("INSERT INTO imports(at,namespace,label,digest,result_json) VALUES(?,?,?,?,?)",
                       (datetime.now(timezone.utc).isoformat(),bundle.namespace,bundle.label,
                        bundle_digest,encoded(result | ({'_context': context} if context else {}))))
            if actor_id is not None:
                db.execute('INSERT INTO audit_events(at,actor_id,action,target) VALUES(?,?,?,?)',
                           (int(datetime.now(timezone.utc).timestamp()),actor_id,'catalog.import',bundle.namespace))
        return result

    def refresh(self, db, lid):
        if self.postgres:
            from .projection import refresh
            refresh(db, lid)

    @property
    def category_sql(self):
        return 'category' if self.postgres else CATEGORY_SQL

    def stats(self, source="", *, actor_id=None):
        # Filter every metric and option from the same source-scoped relation.
        where, args = self.filter_sql(source=source, actor_id=actor_id)
        relation = f"(SELECT listings.* FROM current_listings AS listings WHERE {where})"
        with self.connect() as db:
            read_snapshot(db)
            counts = dict(db.execute(f"""SELECT COUNT(*) listings,COALESCE(SUM(saved),0) saved,
                COALESCE(SUM(complete),0) complete,COALESCE(SUM(verified),0) verified,
                COALESCE(SUM(CASE WHEN evidence_kind='persisted_readback' THEN 1 ELSE 0 END),0) reopened
                FROM {relation} scoped""", args).fetchone())
            counts["products"] = db.execute(f"SELECT COUNT(DISTINCT product_id) FROM {relation} scoped", args).fetchone()[0]
            counts["variants"] = db.execute(f"SELECT COUNT(*) FROM variants WHERE listing_id IN (SELECT id FROM {relation} scoped)", args).fetchone()[0]
            counts["stores"] = [dict(r) for r in db.execute(f"SELECT store,COUNT(*) count FROM {relation} scoped GROUP BY store ORDER BY store", args)]
            counts["brands"] = [r[0] for r in db.execute(f"SELECT DISTINCT brand FROM {relation} scoped ORDER BY brand", args)]
            counts["dates"] = [r[0] for r in db.execute(f"SELECT DISTINCT substr(uploaded_at,1,10) AS day FROM {relation} scoped ORDER BY day DESC", args)]
            counts["categories"] = [category_option(row['category']) | {'count': row['count']}
                for row in db.execute(f"SELECT category,COUNT(*) AS count FROM (SELECT {self.category_sql} AS category FROM {relation} scoped) c GROUP BY category ORDER BY category='' ASC,lower(category)", args)]
            counts["review"] = counts["listings"] - counts["complete"]
            if source == 'Saleyee':
                from .saleyee_addresses import address_options
                counts.update(address_options(db, relation, args, self.postgres))
            counts["unique_counts"] = dict(db.execute(f"""SELECT
                COUNT(DISTINCT (p.source || ':' || COALESCE(NULLIF(p.asin,''),l.id))) AS all_products,
                COUNT(DISTINCT CASE WHEN l.complete=1 THEN (p.source || ':' || COALESCE(NULLIF(p.asin,''),l.id)) END) AS complete,
                COUNT(DISTINCT CASE WHEN l.complete=0 THEN (p.source || ':' || COALESCE(NULLIF(p.asin,''),l.id)) END) AS review
                FROM {relation} l JOIN products p ON p.id=l.product_id""", args).fetchone())
            return counts

    def filter_sql(self, q="", store="", brand="", status="", date="", category="", seller_status="",
                   listing_count_min=None, listing_count_max=None, source="", inventory_status="", identifiers="", listed_store="", price_change="", multi="", shipping_address="", return_address="", stock_min=None, stock_max=None, price_min=None, price_max=None, importer="", import_hour="", import_method="", import_batch="", keepa_status="", *, actor_id=None):
        scope, args = visibility(actor_id)
        clauses = [scope]
        from .product_filters import normalize_multi, import_clauses
        conditions, params = import_clauses(import_method, import_batch, keepa_status, self.postgres)
        clauses.extend(conditions)
        args.extend(params)
        groups = json.loads(normalize_multi(multi) or '{}')
        if source:
            clauses.append("listings.product_id IN (SELECT id FROM products WHERE source=?)")
            args.append(source)
        from .saleyee_addresses import address_clause
        for kind, value in (('shipping_addresses', shipping_address), ('return_addresses', return_address)):
            if value:
                clauses.append(address_clause(kind, self.postgres))
                args.append(value)
        from .product_ranges import clause as range_clause
        condition, parameters = range_clause(postgres=self.postgres, inventory_status=inventory_status,
            inventory_states=groups.get('inventory_status', []), stock_min=stock_min, stock_max=stock_max,
            price_min=price_min, price_max=price_max)
        if condition:
            clauses.append(condition)
            args.extend(parameters)
        if listed_store:
            from .product_filters import store_clause
            clauses.append(store_clause(self.postgres, listed_store))
            if listed_store not in {'published', 'unlisted', 'no_history'}:
                args.append(str(listed_store))
        if price_change in {'up', 'down', 'unchanged', 'unknown'}:
            from .product_filters import price_clause
            clauses.append(price_clause(price_change, self.postgres))
        if q:
            keyword_clause, keyword_args = keyword_sql(q, self.postgres)
            clauses.append(keyword_clause)
            args.extend(keyword_args)
        batch_clause, batch_args = identifier_sql(identifiers, self.postgres)
        if batch_clause:
            clauses.append(batch_clause)
            args.extend(batch_args)
        for key, value in (("store",store),("brand",brand)):
            if value:
                clauses.append(f"{key}=?"); args.append(value)
        if date:
            clauses.append("substr(uploaded_at,1,10)=?"); args.append(date)
        if importer or import_hour:
            importer_conditions = ['ia.listing_id=listings.id']
            if importer:
                importer_conditions.append('lower(ia.actor_name)=?')
                args.append(importer.strip().casefold())
            if import_hour:
                # The selected Beijing hour is an inclusive lower bound, including later days.
                hour_start = datetime.fromisoformat(import_hour + ':00:00+08:00').astimezone(timezone.utc)
                importer_conditions.append('ia.imported_at>=?')
                args.append(hour_start.isoformat())
            clauses.append('EXISTS (SELECT 1 FROM listing_import_attribution ia WHERE ' + ' AND '.join(importer_conditions) + ')')
        if status in {"complete","review","saved","unconfirmed","reopened","snapshot"}:
            clauses.append({"complete":"complete=1","review":"complete=0","saved":"saved=1",
                "unconfirmed":"saved=0","reopened":"evidence_kind='persisted_readback'",
                "snapshot":"evidence_kind!='persisted_readback'"}[status])
        if seller_status in {"blocked", "unblocked"}:
            blocked = """EXISTS (SELECT 1 FROM current_listing_sellers s JOIN seller_blacklist b
                ON b.source_key=s.source_key AND b.seller_key=s.seller_key
                WHERE b.active=1 AND s.listing_id=listings.id)""" if self.postgres else BLOCKED_SQL
            clauses.append(("NOT " if seller_status == "unblocked" else "") + blocked)
        if listing_count_min is not None or listing_count_max is not None:
            # A nonempty (source, ASIN) identifies one product_id. Aggregate once,
            # before store/keyword filtering. Each blank-ASIN listing counts as one.
            counted_scope, params = visibility(actor_id, "counted")
            args.extend(params)
            limits = []
            for value, operator in ((listing_count_min, '>='), (listing_count_max, '<=')):
                if value is not None:
                    limits.append(f'records.n {operator} ?')
                    args.append(value)
            clauses.append(f"""listings.product_id IN (
                SELECT records.product_id FROM (
                    SELECT counted.product_id, CASE WHEN p.asin='' THEN 1 ELSE COUNT(*) END AS n
                    FROM listings counted JOIN products p ON p.id=counted.product_id
                    WHERE {counted_scope} GROUP BY counted.product_id,p.asin
                ) AS records WHERE {' AND '.join(limits)})""")
        if multi:
            for key, values in groups.items():
                if key == 'inventory_status':
                    continue  # Combined with ranges on the same candidate above.
                choices = []
                for value in values:
                    condition, parameters = self.filter_sql(**{key: value})
                    choices.append('(' + condition + ')')
                    args.extend(parameters)
                clauses.append('(' + ' OR '.join(choices) + ')')
        where = " AND ".join(clauses)
        if category:
            if category == 'missing' or category.startswith('type:'):
                where += f" AND ({self.category_sql})=?"
                args.append('' if category == 'missing' else category[5:])
            else:
                where += ' AND 0=1'
        return where, args

    # 列表与按筛选条件选商品复用这里的选择逻辑，去重应发生在分页之前。
    # 根据筛选范围生成商品选择查询，在分页之前按需去重。
    def selection_sql(self, *, deduplicate=False, keys_only=False, **filters):
        where, args = self.filter_sql(**filters)
        columns = "listings.id,listings.uploaded_at" if keys_only else "listings.*"
        query = f"SELECT {columns} FROM current_listings AS listings WHERE {where}"
        if deduplicate:
            # Select a matching template before pagination, retaining every source record.
            query = f"""SELECT * FROM (
                SELECT {columns}, ROW_NUMBER() OVER (
                    PARTITION BY products.source,COALESCE(NULLIF(products.asin,''),listings.id)
                    ORDER BY listings.uploaded_at DESC,listings.id) AS asin_position
                FROM current_listings AS listings JOIN products ON products.id=listings.product_id
                WHERE {where}) AS grouped_listings WHERE asin_position=1"""
        return query, args

    # 在同一筛选条件下取总数与当前页摘要，并补上展示所需的商品关联。
    def find(self, q="", store="", brand="", status="", date="", page=1, page_size=24, category="", seller_status="", deduplicate=False,
             listing_count_min=None, listing_count_max=None, source="", inventory_status="", identifiers="", listed_store="", price_change="", multi="", shipping_address="", return_address="", stock_min=None, stock_max=None, price_min=None, price_max=None, sort="", importer="", import_hour="", import_method="", import_batch="", keepa_status="", *, actor_id=None):
        query, args = self.selection_sql(keys_only=True,q=q,store=store,brand=brand,status=status,date=date,
                                         category=category,seller_status=seller_status,deduplicate=deduplicate,
                                         listing_count_min=listing_count_min,listing_count_max=listing_count_max,source=source,inventory_status=inventory_status,identifiers=identifiers,listed_store=listed_store,price_change=price_change,multi=multi,shipping_address=shipping_address,return_address=return_address,stock_min=stock_min,stock_max=stock_max,price_min=price_min,price_max=price_max,importer=importer,import_hour=import_hour,import_method=import_method,import_batch=import_batch,keepa_status=keepa_status,actor_id=actor_id)
        with self.connect() as db:
            read_snapshot(db)
            order = 'listings.uploaded_at DESC, listings.id'
            prefix, joins, sort_column = '', '', ''
            related_scope, related_args = visibility(actor_id, 'l')
            prefix_args = []
            if sort in ('import_desc', 'import_asc'):
                joins = (' LEFT JOIN (SELECT listing_id,MAX(imported_at) AS imported_at '
                         'FROM listing_import_attribution GROUP BY listing_id) ia ON ia.listing_id=listings.id')
                sort_column = ', ia.imported_at AS import_time'
                order = 'import_time ' + ('ASC' if sort == 'import_asc' else 'DESC') + ' NULLS LAST, listings.id'
            elif sort in ('template_stores_desc', 'published_stores_desc'):
                # 无 ASIN 的档案独立排序，同一来源主商品的其他可见模板参与计数。
                prefix_args = related_args
                prefix = f"""WITH product_keys AS (
                    SELECT l.id, CASE WHEN COALESCE(p.asin,'')='' THEN 'listing:' || l.id
                           ELSE 'product:' || l.product_id END AS group_key
                    FROM listings l LEFT JOIN products p ON p.id=l.product_id WHERE {related_scope}
                )"""
                if sort == 'published_stores_desc':
                    from .product_filters import published_listing_stores
                    store_rows = published_listing_stores(self.postgres)
                else:
                    store_rows = "SELECT id AS listing_id, NULLIF(TRIM(store),'') AS store_id FROM listings"
                prefix += f""", coverage AS (
                    SELECT k.group_key, COUNT(DISTINCT s.store_id) AS n FROM ({store_rows}) s
                    JOIN product_keys k ON k.id=s.listing_id GROUP BY k.group_key
                ) """
                joins = ' JOIN product_keys k ON k.id=listings.id LEFT JOIN coverage c ON c.group_key=k.group_key'
                sort_column = ', COALESCE(c.n,0) AS ranked_store_count'
                order = 'ranked_store_count DESC, ' + order
            # 对轻量的 ID 分页并同时计数，取到本页后才加载大的档案 JSON。
            page_query = (f"SELECT listings.id,listings.uploaded_at,COUNT(*) OVER () AS total{sort_column} "
                          f"FROM ({query}) AS listings{joins} ORDER BY {order} LIMIT ? OFFSET ?")
            page_order = order.replace('listings.', 'page_rows.')
            rows = db.execute(f"{prefix}SELECT page_rows.*,listings.data_json,{self.category_sql} AS category "
                              f"FROM ({page_query}) AS page_rows JOIN current_listings AS listings ON listings.id=page_rows.id "
                              f"ORDER BY {page_order}", [*prefix_args,*args,page_size,(page-1)*page_size]).fetchall()
            total = rows[0]['total'] if rows else 0
            if not rows and page > 1:
                total = db.execute(f"SELECT COUNT(*) FROM ({query}) AS matches",args).fetchone()[0]
            documents = [json.loads(row['data_json']) for row in rows]
            keyword = q.strip().casefold()
            codes = set(parse_identifiers(identifiers))
            store_skus = page_store_skus(db, self.postgres, [r['id'] for r,d in zip(rows, documents) if d['variants']],
                                        keyword, codes)
            asins = list({doc['asin'] for doc in documents} - {''})
            coverage = {}
            if asins:
                placeholders = ','.join('?' for _ in asins)
                for row in db.execute(f"""SELECT p.source,p.asin,l.store,COUNT(*) AS count FROM listings l
                        JOIN products p ON p.id=l.product_id WHERE p.asin IN ({placeholders}) AND {related_scope}
                        GROUP BY p.source,p.asin,l.store ORDER BY l.store""", [*asins,*related_args]):
                    coverage.setdefault((row['source'], row['asin']), []).append(dict(store=row['store'],count=row['count']))
            from .product_store_history import histories
            store_history=histories(db,[r['id'] for r in rows])
            from .product_thumbnails import page_image_evidence, thumbnail_urls
            evidence = page_image_evidence(db, [r['id'] for r in rows])
            import_history = {}
            if rows:
                placeholders = ','.join('?' for _ in rows)
                for item in db.execute(f"SELECT listing_id,actor_name,imported_at FROM listing_import_attribution WHERE listing_id IN ({placeholders}) ORDER BY actor_name", [row['id'] for row in rows]):
                    import_history.setdefault(item['listing_id'], []).append(
                        dict(importer=item['actor_name'] or '本机/未知', imported_at=item['imported_at']))
            entries = active_entries(db)
            items=[]
            for r, d in zip(rows, documents):
                covers = thumbnail_urls(d, evidence[r['id']])
                from .product_ranges import matching_variants
                children = matching_variants(d, price_min=price_min, price_max=price_max,
                    stock_min=stock_min, stock_max=stock_max, inventory_status=inventory_status, multi=multi)
                prices=[v.get('price') for v in children] if d['variants'] else [d['price']]
                prices=[p for p in prices if p not in (None,'')]
                costs = [cost for child in (children if d['variants'] else [d])
                         if (cost := purchase_price(child, d['source'])) is not None]
                review = d.get('manual_review') or {}
                items.append({k:d[k] for k in ('asin','sku','source','source_url','seller','store','brand',
                    'template','creator','uploaded_at','observed_at','evidence_kind','save_succeeded',
                    'fill_complete','readback_verified','local_edit')} | dict(manual_review=d.get('manual_review'),id=r['id'],title=d['copy']['title'],
                    import_history=import_history.get(r['id'],[]),
                    image=covers[0] if covers else '', image_fallbacks=covers[1:],
                    saleyee_summary={k:d.get('source_facts',{}).get(k) for k in ('inventory','shipping','landed','warnings')} if d['source']=='Saleyee' else None,
                    giga_summary=giga_summary(d.get('source_facts')) if d['source'] in ('GigaB2B', 'GigaB2B_CA') else None,
                    variant_count=len(children),
                    **variant_preview(r['id'], d, children, keyword, codes, store_skus),
                    purchase_prices=costs,
                    **({'matching_variant_skus': [v['sku'] for v in children]} if d['variants'] and (price_min is not None or price_max is not None) else {}),
                    prices=prices,currency=(d.get('source_facts',{}).get('currency') or '') if d['source'] in ('GigaB2B','GigaB2B_CA','Saleyee') else ('CAD' if d['source']=='Amazon_CA' else 'USD'),issue_count=0 if review.get('valid') and review.get('complete') else len(d['issues']),category=r['category'],seller_blacklist=matches(d, entries),
                    listing_count=sum(s['count'] for s in coverage.get((d['source'], d['asin']), [])) or 1,
                    **({'ranked_store_count': r['ranked_store_count']} if sort in ('template_stores_desc', 'published_stores_desc') else {}),
                    store_history=store_history[r['id']],listing_stores=coverage.get((d['source'], d['asin']), [dict(store=d['store'],count=1)])))
            return dict(items=items,total=total,page=page,page_size=page_size)

    def get(self, listing_id, *, connection=None):
        from contextlib import nullcontext
        with (self.connect() if connection is None else nullcontext(connection)) as db:
            if connection is None:
                read_snapshot(db)
            r=db.execute(f"SELECT data_json,{self.category_sql} AS category FROM current_listings WHERE id=?",(listing_id,)).fetchone()
            if not r:return None
            data = json.loads(r[0])
            from .product_store_history import histories
            return data | dict(id=listing_id,category=r['category'],store_history=histories(db,[listing_id])[listing_id],
                giga_summary=giga_summary(data.get('source_facts')) if data['source'] in ('GigaB2B', 'GigaB2B_CA') else None,
                seller_blacklist=matches(data, active_entries(db)),history=[dict(h) for h in db.execute(
                "SELECT id,observed_at,evidence_kind,digest FROM snapshots WHERE listing_id=? ORDER BY observed_at DESC",(listing_id,))])

    def imports(self):
        from .import_history import grouped_imports
        with self.connect() as db:
            return grouped_imports(db, self.postgres)

    def export(self, *, actor_id=None, namespace=None):
        where, args = visibility(actor_id)
        if namespace is not None:
            where += ' AND namespace=?'
            args.append(namespace)
        with self.connect() as db:
            return [dict(namespace=r['namespace'],id=r['id'],**json.loads(r['data_json'])) for r in db.execute(f"SELECT id,namespace,data_json FROM listings WHERE {where} ORDER BY uploaded_at DESC",args)]

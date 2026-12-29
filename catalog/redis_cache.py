"""Optional cache of JSON read models. Transactions and job checkpoints stay in SQL."""
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import Counter
from functools import wraps

logger = logging.getLogger(__name__)
MAX_BYTES = 2 * 1024 * 1024
# Longer than the editor's 2.5s and the active queue's 4.5–5.5s polling intervals.
TTL = {'products': 10, 'stats': 15, 'batches': 5, 'progress': 8, 'job': 4, 'quota': 3}
WRITE = re.compile(r'^\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM)\s+"?(\w+)', re.I)


class Changes:
    """Collect affected views only; never call Redis while holding a DB connection."""
    def __init__(self):
        self.scopes = set()
        self.batch_id = None
        self.product_source = None

    def sql(self, query):
        match = WRITE.match(query)
        if match:
            self.table(match[1].lower())

    def table(self, table):
        if table in ('products', 'listings', 'variants', 'current_listings', 'product_edits',
                     'amazon_catalog_owners'):
            self.scopes.update(('stats', 'products', 'checks'))
        elif table in ('seller_blacklist', 'listing_import_attribution', 'source_captures',
                       'giga_patrol_items', 'listing_image_evidence', 'image_assets', 'image_objects',
                       'snapshots', 'walmart_listing_claims'):
            self.scopes.add('products')
        elif table == 'keepa_checks':
            self.scopes.add('quotes')
        elif table in ('keepa_live', 'keepa_patrol_spend'):
            self.scopes.add('quota')
        elif table in ('prelisting_batches', 'prelisting_items', 'prelisting_batch_trash',
                       'walmart_listing_attempts', 'walmart_accounts'):
            self.scopes.update(('products', 'batches', 'progress'))
        elif table in ('walmart_listing_metadata', 'listing_real_identifiers', 'listing_store_preparation'):
            self.scopes.add('checks')
        elif table in ('walmart_listing_documents', 'listing_generation_jobs', 'listing_generation_sku_state', 'walmart_listing_rows'):
            self.scopes.add('progress:' + self.batch_id if self.batch_id else 'progress')
            if table in ('walmart_listing_documents', 'walmart_listing_rows'):
                self.scopes.add('batches')


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str,
                                     separators=(',', ':')).encode()).hexdigest()


def audience(request):
    user = getattr(request.state, 'user', None)
    return (user['id'], user['role'], bool(user['catalog_admin'])) if user else None


class RedisCache:
    def __init__(self, database):
        url = os.getenv('CATALOG_REDIS_URL', '').strip()
        self.configured = bool(url)
        self.client = None
        self._lock = threading.Lock()
        self._counts = Counter()
        self._retry_at = 0
        self.prefix = 'jiwu:v1:' + digest([str(database), os.getenv('CATALOG_REDIS_NAMESPACE', '')]) + ':'
        if url:
            try:
                from redis import Redis
                from redis.backoff import NoBackoff
                from redis.retry import Retry
                # URL parameters would override the timeouts and pool limit.
                if '?' in url:
                    raise ValueError('unexpected connection options')
                self.client = Redis.from_url(url, socket_timeout=0.15, socket_connect_timeout=0.15,
                                             max_connections=16, retry=Retry(NoBackoff(), 0))
            except Exception:
                self._failure()

    def _count(self, name):
        with self._lock:
            self._counts[name] += 1

    def _failure(self):
        now = time.monotonic()
        with self._lock:
            self._counts['errors'] += 1
            if now >= self._retry_at:
                logger.warning('Redis cache unavailable; using database')
            # Outlive any view missed by a failed post-commit invalidation.
            self._retry_at = now + max(TTL.values()) + 1

    def available(self):
        return self.client is not None and time.monotonic() >= self._retry_at

    def close(self):
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                self._failure()

    def stats(self):
        connected = False
        if self.available():
            try:
                connected = bool(self.client.ping())
            except Exception:
                self._failure()
        with self._lock:
            counts = self._counts.copy()
        hits, misses = counts['hits'], counts['misses']
        return dict(configured=self.configured, connected=connected, hits=hits, misses=misses,
                    hit_rate=round(hits / max(hits + misses, 1), 4),
                    errors=counts['errors'], bypassed=counts['bypassed'])

    def _versions(self, scopes):
        keys = [self.prefix + 'version:' + digest(s) for s in scopes]
        versions = self.client.mget(keys)
        if None in versions:
            # Never reuse an old version after eviction, even if some pages survive.
            with self.client.pipeline(transaction=False) as pipe:
                for scope, key, value in zip(scopes, keys, versions):
                    if value is None:
                        # Polls can include unknown IDs. Limit read-created batch keys
                        # to one minute; committed writes use long-lived versions.
                        ttl = 60 if scope.startswith('progress:') else 86400
                        pipe.set(key, uuid.uuid4().hex, nx=True, ex=ttl)
                pipe.execute()
            versions = self.client.mget(keys)
            if None in versions:
                raise ValueError('missing cache version')
        return [v.decode('ascii') for v in versions]

    def invalidate(self, changes):
        if not self.available() or not changes.scopes:
            return
        try:
            with self.client.pipeline(transaction=False) as pipe:
                # Unfiltered lists depend on :all; unknown sources invalidate every partition.
                scopes = changes.scopes.copy()
                if changes.product_source:
                    for view in ('products', 'stats'):
                        if view in scopes:
                            scopes.remove(view)
                            scopes.update((view + ':all', view + ':source:' + changes.product_source))
                for scope in scopes:
                    pipe.set(self.prefix + 'version:' + digest(scope), uuid.uuid4().hex, ex=86400)
                pipe.execute()
        except Exception:
            self._failure()

    def read(self, view, params, loader, *, scopes=None, accept=None):
        results = self._read_many(view, params, [None], scopes or [view],
                                  lambda _: {None: loader()}, accept)
        return results[None]

    def progress(self, request, ids, include_checks, loader):
        scopes = ['progress', 'checks'] if include_checks else ['progress']
        return self._read_many('progress', [audience(request), include_checks],
                               list(dict.fromkeys(ids)), scopes, loader)

    def _read_many(self, view, params, ids, scopes, loader, accept=None):
        """An active batch should not force revalidation of the other 99 on the page."""
        if not self.available():
            if self.configured:
                self._count('bypassed')
            return loader(ids)
        try:
            # Capture versions BEFORE starting SQL. A late reader cannot repopulate
            # the current generation with a snapshot from a previous transaction.
            scoped = ['progress:' + bid for bid in ids if bid is not None]
            versions = self._versions(scopes + scoped)
            base = digest([versions[:len(scopes)], params])
            keys = {bid: self.prefix + view + ':' + digest([base, bid, versions[len(scopes)+i] if scoped else None])
                    for i, bid in enumerate(ids)}
            found = {}
            for bid, raw in zip(ids, self.client.mget(list(keys.values()))):
                if raw is not None:
                    value = json.loads(raw)
                    if not isinstance(value, dict):
                        raise ValueError('invalid cache entry')
                    found[bid] = value
        except Exception:
            self._failure()
            return loader(ids)
        missing = [bid for bid in ids if bid not in found]
        with self._lock:
            self._counts['hits'] += len(found)
            self._counts['misses'] += len(missing)
        if not missing:
            return found
        fresh = loader(missing)  # Business errors propagate; never retry a loader.
        try:
            with self.client.pipeline(transaction=False) as pipe:
                for bid, result in fresh.items():
                    if not isinstance(result, dict) or (accept and not accept(result)):
                        continue
                    payload = json.dumps(result, ensure_ascii=False, allow_nan=False,
                                         separators=(',', ':')).encode()
                    if len(payload) <= MAX_BYTES:
                        pipe.set(keys[bid], payload, ex=TTL[view])
                    else:
                        self._count('bypassed')
                pipe.execute()
        except (TypeError, ValueError, OverflowError):
            self._count('bypassed')
        except Exception:
            self._failure()
        return found | fresh

    def page(self, view):
        """FastAPI passes already validated dependencies and query parameters by name."""
        def decorate(fn):
            @wraps(fn)
            def cached(*args, **kwargs):
                if not self.configured or args:
                    return fn(*args, **kwargs)
                params = dict(kwargs)
                principal = audience(params.pop('request'))
                scopes = [view]
                if view in ('products', 'stats'):
                    source = params.get('source')
                    scopes.append(view + (':source:' + source if source else ':all'))
                if view == 'products' and params['imports']['keepa_status']:
                    scopes.append('quotes')
                return self.read(view, [principal, params], lambda: fn(**kwargs), scopes=scopes)
            return cached
        return decorate

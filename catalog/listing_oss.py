"""Disposable copies for Walmart. The domestic file remains authoritative."""
import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import httpx
from PIL import Image, ImageOps

from .concurrency import background_call, setting
from .database import is_postgres, write_lock
from .walmart_listing_schema import image_signature, IMAGE_SUFFIXES, listing_media_origin

LOG = logging.getLogger(__name__)
PUBLISHED_TTL = 7 * 86400
ABANDONED_TTL = 30 * 86400
PREFIX = '/api/listing-media/'
PATH = re.compile(PREFIX + r'([a-f0-9]{64})/([a-f0-9]{64})\.(jpg|png)')


def active():
    return bool(bucket() and os.getenv('CATALOG_LISTING_OSS_DIRECT') == '1')


def enabled(store, payload):
    """Use the same frozen feed header at enqueue and dispatch, including retries."""
    if not active():
        return False
    header = payload.get('MPItemFeedHeader') or {}
    if header.get('businessUnit') == 'WALMART_US' and os.getenv('CATALOG_LISTING_OSS_ALL_US', '1') == '1':
        return True
    stores = {v.strip() for v in os.getenv('CATALOG_LISTING_OSS_STORES', '').split(',') if v.strip()}
    return str(store) in stores


def bucket():
    value = os.getenv('CATALOG_LISTING_OSS_BUCKET', '').strip()
    return value if re.fullmatch('[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', value) else ''


def initialize(db):
    for sql in (
        """CREATE TABLE IF NOT EXISTS listing_media_copies(
            bucket TEXT NOT NULL,digest TEXT NOT NULL,state TEXT NOT NULL,
            priority BIGINT NOT NULL, touched BIGINT NOT NULL, next_at BIGINT NOT NULL DEFAULT 0,
            failures INTEGER NOT NULL DEFAULT 0, token TEXT NOT NULL DEFAULT '',
            sha TEXT NOT NULL DEFAULT '', bytes BIGINT NOT NULL DEFAULT 0,
            mime TEXT NOT NULL DEFAULT '', full_verified INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(bucket,digest))""",
        """CREATE TABLE IF NOT EXISTS listing_media_refs(
            bucket TEXT NOT NULL,digest TEXT NOT NULL,attempt_id TEXT NOT NULL,
            sku TEXT NOT NULL,created_at BIGINT NOT NULL,published_at BIGINT NOT NULL DEFAULT 0,
            is_main INTEGER,
            PRIMARY KEY(bucket,digest,attempt_id,sku))""",
        'CREATE INDEX IF NOT EXISTS media_refs_attempt ON listing_media_refs(attempt_id,sku)',
        'CREATE INDEX IF NOT EXISTS media_refs_digest ON listing_media_refs(digest)',
        'CREATE INDEX IF NOT EXISTS media_due ON listing_media_copies(bucket,state,next_at)',
        """CREATE TABLE IF NOT EXISTS listing_media_lease(
            bucket TEXT PRIMARY KEY, token TEXT NOT NULL, until_at BIGINT NOT NULL)""",
    ):
        db.execute(sql)
    # Old pending references have no role; only those use the legacy rank as a hint.
    if is_postgres(db):
        db.execute('ALTER TABLE listing_media_refs ADD COLUMN IF NOT EXISTS is_main INTEGER')
        db.execute('ALTER TABLE listing_media_copies ADD COLUMN IF NOT EXISTS full_verified INTEGER NOT NULL DEFAULT 1')
    elif 'is_main' not in {r[1] for r in db.execute('PRAGMA table_info(listing_media_refs)')}:
        db.execute('ALTER TABLE listing_media_refs ADD COLUMN is_main INTEGER')
    # All legacy ready copies passed a complete GET + SHA-256 check.
    if not is_postgres(db) and 'full_verified' not in {r[1] for r in db.execute('PRAGMA table_info(listing_media_copies)')}:
        db.execute('ALTER TABLE listing_media_copies ADD COLUMN full_verified INTEGER NOT NULL DEFAULT 1')


def stage(db, items, attempt_id, position=0):
    stage_many(db, [(items, attempt_id, position)])


def stage_many(db, batches):
    """Deduplicate before writing. Only the explicit submission creates public references."""
    from .listing_media_diagnostics import payload_images
    name = bucket()
    if not name:
        return
    origin = listing_media_origin().rstrip('/')
    pairs = {}
    priority = {}
    for items, attempt_id, position in batches:
        if not attempt_id:
            continue
        for item in items:
            for image in payload_images(item):
                url = image['url']
                if not url.startswith(origin + PREFIX):
                    continue
                match = PATH.fullmatch(url[len(origin):])
                if match and hmac.compare_digest(image_signature(match[1]), match[2]):
                    digest = match[1]
                    pair = (digest, attempt_id, item['Orderable']['sku'])
                    main = 'mainImageUrl' in image['path']
                    pairs[pair] = pairs.get(pair, False) or main
                    # Main images come first, then the earliest feed for that role.
                    rank = position * 2 + int(not main)
                    priority[digest] = min(priority.get(digest, rank), rank, key=lambda r: (r % 2, r))
    if not pairs:
        return
    stamp = int(time.time())
    db.executemany("""INSERT INTO listing_media_copies(bucket,digest,state,touched,priority)
        VALUES(?,?,'pending',?,?) ON CONFLICT(bucket,digest) DO UPDATE SET
        touched=excluded.touched,
        priority=CASE WHEN listing_media_copies.state IN ('pending','uploading') AND
            (listing_media_copies.priority % 2,listing_media_copies.priority) <
            (excluded.priority % 2,excluded.priority)
            THEN listing_media_copies.priority ELSE excluded.priority END,
        state=CASE WHEN listing_media_copies.state='failed' OR
            (listing_media_copies.state='ready' AND (listing_media_copies.touched<excluded.touched-86400
                OR (excluded.priority % 2=0 AND listing_media_copies.full_verified=0)))
            THEN 'pending' ELSE listing_media_copies.state END,
        failures=CASE WHEN listing_media_copies.state='failed' THEN 0 ELSE listing_media_copies.failures END,
        next_at=CASE WHEN listing_media_copies.state='failed' THEN 0 ELSE listing_media_copies.next_at END""",
        [(name, d, stamp, priority[d]) for d in sorted(priority)])
    db.executemany("""INSERT INTO listing_media_refs(bucket,digest,attempt_id,sku,created_at,is_main)
        VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
        [(name, d, aid, sku, stamp, int(pairs[d, aid, sku])) for d, aid, sku in sorted(pairs)])


def direct_payload(db, entry, payload):
    """Only replace local image fields with verified direct URLs for this exact attempt."""
    if not enabled(entry['store_id'], payload):
        return False
    name = bucket()
    rows = db.execute("""SELECT r.sku,c.digest,c.mime FROM listing_media_refs r
        JOIN listing_media_copies c ON c.bucket=r.bucket AND c.digest=r.digest
        WHERE r.attempt_id=? AND r.bucket=? AND c.state='ready'
        AND (r.is_main=0 OR c.full_verified=1)""", (entry['id'], name))
    origin = listing_media_origin().rstrip('/')
    links = {}
    for row in rows:
        path = '/' + key(row['digest'], row['mime'])
        links[(row['sku'], origin + path)] = 'https://' + endpoint(name) + path
    if not links:
        return False

    def replace(value, sku):
        if isinstance(value, dict):
            return {k:replace(v, sku) for k,v in value.items()}
        if isinstance(value, list):
            return [replace(v, sku) for v in value]
        return links.get((sku,value), value)

    changed = False
    for item in payload['MPItem']:
        sku = item['Orderable']['sku']
        for section in [item['Orderable'], *item.get('Visible', {}).values()]:
            if not isinstance(section,dict):
                continue
            for field in ('mainImageUrl','productSecondaryImageURL','swatchImages'):
                if field in section:
                    updated = replace(section[field], sku)
                    changed |= updated != section[field]
                    section[field] = updated
    return changed


def main_routes(payload):
    """Classify the frozen URLs, never infer the route from a copy's current state."""
    from .listing_media_diagnostics import payload_images
    for item in payload.get('MPItem', []):
        routes = set()
        for image in payload_images(item):
            if 'mainImageUrl' not in image['path']:
                continue
            url = image['url']
            if re.match(r'https://[a-z0-9-]+\.oss-us-west-1\.aliyuncs\.com/api/listing-media/', url):
                routes.add('oss')
            elif url.startswith(listing_media_origin().rstrip('/') + PREFIX):
                routes.add('origin')
            elif url:
                routes.add('external')
        if routes:
            yield item['Orderable']['sku'], routes


def review_media(db, rows):
    """Two bounded lookups for the visible page, without exposing signed links."""
    queued = {r['attempt_id'] for r in rows if r['attempt_state'] == 'queued'}
    sent = {r['attempt_id'] for r in rows if r['feed_id']}
    lookup = {}
    if queued and active():
        marks = ','.join('?' for _ in queued)
        for r in db.execute(f"""SELECT r.attempt_id,r.sku,count(*) AS total,
                sum(CASE WHEN c.state='ready' THEN 1 ELSE 0 END) AS ready,
                sum(CASE WHEN c.state='failed' THEN 1 ELSE 0 END) AS failed
            FROM listing_media_refs r JOIN listing_media_copies c
            ON c.bucket=r.bucket AND c.digest=r.digest
            WHERE r.bucket=? AND r.attempt_id IN ({marks}) GROUP BY r.attempt_id,r.sku""",
            (bucket(), *queued)):
            note = f"OSS 图片已就绪 {r['ready']}/{r['total']}"
            if r['failed']:
                note += f" · {r['failed']} 张将使用原站"
            lookup[r['attempt_id'], r['sku']] = note
    if sent:
        marks = ','.join('?' for _ in sent)
        labels = {'oss': '北美 OSS', 'origin': '国内原站', 'external': '外部链接'}
        for r in db.execute(f'SELECT id,payload_json FROM walmart_listing_attempts WHERE id IN ({marks})', tuple(sent)):
            for sku, routes in main_routes(json.loads(r['payload_json'])):
                lookup[r['id'], sku] = '提交主图：' + ' / '.join(labels[k] for k in sorted(routes))
    for row in rows:
        row['media_note'] = lookup.get((row['attempt_id'], row['platform_sku']), '')


def record_results(db, aid, results):
    if results and db.execute('SELECT 1 FROM listing_media_refs WHERE attempt_id=? LIMIT 1', (aid,)).fetchone():
        stamp = int(time.time())
        db.executemany("""UPDATE listing_media_refs SET published_at=CASE
            WHEN ?=0 THEN 0 WHEN published_at=0 THEN ? ELSE published_at END
            WHERE attempt_id=? AND sku=?""",
            [(int(r.get('status') == 'published'), stamp, aid, sku) for sku, r in results.items()])


def compress(data, mime):
    """Preserve dimensions, orientation, ICC profile and file type. Never enlarge."""
    if len(data) <= 200_000 or mime != 'image/jpeg':
        return data
    with Image.open(io.BytesIO(data)) as original:
        if original.mode != 'RGB' or original.format != 'JPEG' or original.width * original.height > 25_000_000:
            return data
        image = ImageOps.exif_transpose(original)
        buf = io.BytesIO()
        image.save(buf, 'JPEG', quality=88, optimize=True, icc_profile=original.info.get('icc_profile'))
        return min(data, buf.getvalue(), key=len)


def key(digest, mime):
    # A mirror miss reaches the existing, signed domestic route.
    return f'api/listing-media/{digest}/{image_signature(digest)}{IMAGE_SUFFIXES[mime]}'


def endpoint(name):
    if not re.fullmatch('[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', name):
        raise ValueError('刊登 OSS 桶名无效')
    return f'{name}.oss-us-west-1.aliyuncs.com'


@lru_cache(maxsize=2)
def client(accelerated=False):
    import alibabacloud_oss_v2 as oss
    from alibabacloud_credentials.client import Client
    from alibabacloud_credentials.models import Config
    role = os.environ['CATALOG_LISTING_OSS_ROLE']
    if not re.fullmatch(r'[a-zA-Z0-9-]{1,64}', role):
        raise ValueError('刊登 OSS 角色无效')
    provider = Client(Config(type='ecs_ram_role', role_name=role, disable_imds_v1=True))

    def credentials():
        c = provider.get_credential()
        return oss.Credentials(c.access_key_id, c.access_key_secret, c.security_token)

    host = 'oss-accelerate.aliyuncs.com' if accelerated else 'oss-us-west-1.aliyuncs.com'
    return oss.Client(oss.Config(region='us-west-1', endpoint='https://' + host,
        credentials_provider=oss.credentials.CredentialsProviderFunc(credentials),
        connect_timeout=5, readwrite_timeout=setting('CATALOG_LISTING_OSS_TIMEOUT', 30, maximum=60),
        enabled_redirect=False, retry_max_attempts=1))


BEIJING = timezone(timedelta(hours=8))


def bandwidth(night=False):
    day = setting('CATALOG_LISTING_OSS_MBPS', 3, maximum=9)
    if not night:
        return day
    # An explicit all-day limit stays in effect unless both limits are configured.
    default = day if 'CATALOG_LISTING_OSS_MBPS' in os.environ else 4
    return setting('CATALOG_LISTING_OSS_NIGHT_MBPS', default, maximum=9)


def transfer_workers():
    # Keep slot count stable across the day/night boundary and across processes.
    return min(setting('CATALOG_LISTING_OSS_WORKERS', 2, maximum=4), bandwidth(), bandwidth(True))


def upload_limit(hour):
    start = setting('CATALOG_LISTING_OSS_DAY_START', 8, minimum=0, maximum=23)
    end = setting('CATALOG_LISTING_OSS_DAY_END', 22, minimum=1, maximum=24)
    night = start < end and not start <= hour < end
    return bandwidth(night) * 1_000_000 // transfer_workers()


def full_check(job):
    if job['priority'] % 2 == 0 or job['failures']:
        return True
    percent = setting('CATALOG_LISTING_OSS_SAMPLE_PERCENT', 5, minimum=0, maximum=100)
    return int(job['digest'][:8], 16) % 100 < percent


def upload(name, digest, data, mime, *, verify=True):
    import alibabacloud_oss_v2 as oss
    endpoint(name)
    sha = hashlib.sha256(data).hexdigest()
    limit = upload_limit(datetime.now(BEIJING).hour)
    uploader = client(True) if os.getenv('CATALOG_LISTING_OSS_ACCELERATE') == '1' else client()
    uploader.put_object(oss.PutObjectRequest(bucket=name, key=key(digest, mime),
        body=data, content_type=mime, content_length=len(data), traffic_limit=limit,
        content_md5=base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode(),
        cache_control='private, max-age=300'))
    # Walmart needs a stable URL returning the bytes directly, without cookies or redirects.
    url = 'https://' + endpoint(name) + '/' + key(digest, mime)
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as http:
        head = http.head(url)
        if head.status_code != 200 or head.headers.get('content-type','').split(';')[0] != mime:
            raise ValueError(f'刊登图片 HEAD 未通过: {head.status_code}')
        if head.headers.get('content-length') != str(len(data)):
            raise ValueError('刊登图片 HEAD 长度异常')
        if verify:
            verify_download(http, url, mime, sha, len(data))
    return sha


def verify_download(http, url, mime, sha, size):
    with http.stream('GET', url) as response:
        if response.status_code != 200 or response.headers.get('content-type','').split(';')[0] != mime:
            raise ValueError('刊登图片下载未通过')
        actual = hashlib.sha256()
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > size:
                raise ValueError('刊登图片长度异常')
            actual.update(chunk)
        if total != size or actual.hexdigest() != sha:
            raise ValueError('刊登图片校验失败')


def remove(name, digest, mime):
    import alibabacloud_oss_v2 as oss
    endpoint(name)
    client().delete_object(oss.DeleteObjectRequest(bucket=name, key=key(digest, mime)))


def claim(db, name, stamp):
    """Bound transfers across processes; the token also protects the individual image."""
    write_lock(db, 'listing-media')
    # Slot zero reuses the legacy bucket lease. ':' cannot occur in a bucket name.
    slots = [name] + [f'{name}:{i}' for i in range(1, transfer_workers())]
    busy = {r[0] for r in db.execute('SELECT bucket FROM listing_media_lease WHERE until_at>?', (stamp,))}
    if name + ':cooldown' in busy:
        return
    slot = next((s for s in slots if s not in busy), None)
    if not slot:
        return
    row = db.execute("""SELECT c.* FROM listing_media_copies c
        WHERE c.bucket=? AND c.next_at<=? AND
        (?=0 OR c.state NOT IN ('pending','uploading')) AND
        (?=0 OR c.state IN ('pending','uploading')) AND
        NOT EXISTS (SELECT 1 FROM listing_media_lease l WHERE l.token=c.token AND l.until_at>?) AND
        (c.state IN ('pending','uploading','deleting') OR
        (c.state IN ('ready','failed') AND c.touched<=? AND c.mime<>'' AND NOT EXISTS (
            SELECT 1 FROM listing_media_refs r WHERE r.bucket=c.bucket AND r.digest=c.digest
            AND ((r.published_at=0 AND r.created_at>?) OR r.published_at>?))))
        ORDER BY CASE WHEN c.state IN ('pending','uploading') THEN 0 ELSE 1 END,
            c.priority % 2,c.priority,c.touched,c.digest LIMIT 1""",
        (name,stamp,int(name + ':upload' in busy),int(name + ':delete' in busy),
         stamp,stamp-PUBLISHED_TTL,stamp-ABANDONED_TTL,stamp-PUBLISHED_TTL)).fetchone()
    if not row:
        return
    # Reconcile a crashed deletion as an upload if a new reference arrived.
    deleting = row['state'] in ('ready','failed','deleting') and row['touched'] <= stamp-PUBLISHED_TTL
    if deleting and db.execute("""SELECT 1 FROM listing_media_refs WHERE bucket=? AND digest=?
            AND ((published_at=0 AND created_at>?) OR published_at>?) LIMIT 1""",(name,row['digest'],stamp-ABANDONED_TTL,stamp-PUBLISHED_TTL)).fetchone():
        deleting = False
    if name + (':delete' if deleting else ':upload') in busy:
        return
    token = uuid.uuid4().hex
    db.execute("""INSERT INTO listing_media_lease(bucket,token,until_at) VALUES(?,?,?)
        ON CONFLICT(bucket) DO UPDATE SET token=excluded.token,until_at=excluded.until_at""",
        (slot,token,stamp+180))
    db.execute('UPDATE listing_media_copies SET state=?,token=? WHERE bucket=? AND digest=?',
               ('deleting' if deleting else 'uploading',token,name,row['digest']))
    return dict(row, token=token, deleting=deleting)


def original(catalog, storage, digest):
    with catalog.connect() as db:
        row = db.execute('SELECT * FROM image_objects WHERE digest=?',(digest,)).fetchone()
        if not row and not catalog.postgres:
            row = db.execute('SELECT content,mime FROM image_assets WHERE digest=?',(digest,)).fetchone()
    if not row:
        raise ValueError('原图不存在')
    data = storage.get(row) if storage else row['content']
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('原图摘要不一致')
    return data, row['mime']


def transfer_error(exc):
    # Never serialize SDK messages: they may contain credentials or signed URLs.
    inner = exc
    for _ in range(5):
        unwrap = getattr(inner, 'unwrap', None)
        child = unwrap() if callable(unwrap) else getattr(inner, '__cause__', None)
        if not isinstance(child, Exception) or child is inner:
            break
        inner = child

    def safe(key):
        value = str(getattr(inner, key, '') or '')
        return value if re.fullmatch(r'[a-zA-Z0-9._-]{1,100}', value) else '-'

    return dict(cause=type(inner).__name__, status=safe('status_code'), code=safe('code'),
                request_id=safe('request_id'), ec=safe('ec'))


def pause_transfers(db, name, deleting, error, stamp):
    if error['code'] in ('UserDisable', 'AccountArrearage', 'InvalidAccessKeyId', 'NoSuchBucket'):
        scope = ':cooldown'
    elif error['status'] in ('401', '403', '429'):
        scope = ':delete' if deleting else ':upload'
    else:
        return
    # This bucket-wide deadline is shared by all processes. Reuse the existing
    # lease table with a unique token so image cleanup cannot release it.
    db.execute("""INSERT INTO listing_media_lease(bucket,token,until_at) VALUES(?,?,?)
        ON CONFLICT(bucket) DO UPDATE SET until_at=excluded.until_at""",
        (name + scope, uuid.uuid4().hex, stamp + 300))


def tick(app):
    catalog = app.state.catalog
    name = bucket()
    if not name or os.getenv('CATALOG_LISTING_OSS_DIRECT') != '1':
        return False
    with catalog.connect() as db:
        job = claim(db, name, int(time.time()))
    if not job:
        return False
    digest, token = job['digest'], job['token']
    mime = job['mime']
    succeeded = False
    verify = full_check(job)
    try:
        if job['deleting']:
            remove(name, digest, mime)
        else:
            data, mime = original(catalog, app.state.image_storage, digest)
            body = compress(data, mime)
            sha = upload(name, digest, body, mime, verify=verify)
            LOG.info('Listing OSS verified: image=%s original=%d sent=%d', digest[:12], len(data), len(body))
        succeeded = True
    except Exception as exc:
        # Never include SDK exception text, URLs or response bodies.
        error = transfer_error(exc)
        LOG.warning('Listing OSS transfer: image=%s deleting=%s error=%s cause=%s status=%s code=%s request_id=%s ec=%s',
                    digest[:12], job['deleting'], type(exc).__name__, error['cause'], error['status'],
                    error['code'], error['request_id'], error['ec'])
    with catalog.connect() as db:
        write_lock(db, 'listing-media')
        args = (name,digest,token)
        stamp = int(time.time())
        if not succeeded:
            failures = job['failures'] + 1
            pause_transfers(db, name, job['deleting'], error, stamp)
            delays = (10, 30, 300, 1800)
            if job['deleting']:
                state, delay = 'deleting', min(1800, 30 * 2**min(failures, 6))
            elif failures <= len(delays):
                state, delay = 'pending', delays[failures - 1]
            else:
                state, delay = 'failed', 0
            db.execute("""UPDATE listing_media_copies SET failures=?,state=?,next_at=?,mime=?,token=''
                WHERE bucket=? AND digest=? AND token=?""",
                (failures,state,stamp+delay,mime,*args))
        elif job['deleting']:
            # A concurrent retry during deletion must queue a fresh upload.
            deleted = db.execute("""DELETE FROM listing_media_copies
                WHERE bucket=? AND digest=? AND token=? AND touched<=?
                AND NOT EXISTS (SELECT 1 FROM listing_media_refs WHERE bucket=? AND digest=?
                    AND ((published_at=0 AND created_at>?) OR published_at>?))""", (*args,stamp-PUBLISHED_TTL,name,digest,stamp-ABANDONED_TTL,stamp-PUBLISHED_TTL))
            if not deleted.rowcount:
                db.execute("""UPDATE listing_media_copies SET state='pending',next_at=0,token='',failures=0
                    WHERE bucket=? AND digest=? AND token=?""", args)
        else:
            # A gallery image may have become a main image during this transfer.
            db.execute("""UPDATE listing_media_copies SET
                state=CASE WHEN priority % 2=0 AND ?=0 THEN 'pending' ELSE 'ready' END,
                full_verified=?,sha=?,bytes=?,mime=?,failures=0,token='',next_at=0
                WHERE bucket=? AND digest=? AND token=?""",
                (int(verify),int(verify),sha,len(body),mime,*args))
        db.execute('DELETE FROM listing_media_lease WHERE token=?',(token,))
    return True


async def transfer_worker(app):
    while True:
        try:
            if await background_call(tick, app):
                continue
        except Exception as exc:
            LOG.warning('Listing OSS queue: error=%s', type(exc).__name__)
        await asyncio.sleep(2)


async def serve(app):
    if not active():
        return
    async with asyncio.TaskGroup() as group:
        for _ in range(transfer_workers()):
            group.create_task(transfer_worker(app))


def ready(db, digest):
    return db.execute("""SELECT * FROM listing_media_copies WHERE bucket=? AND digest=?
        AND state='ready'""",(bucket(),digest)).fetchone()

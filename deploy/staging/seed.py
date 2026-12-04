"""Stream an Amazon-only fixture between isolated OS users. Run from the repository root."""
import base64
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import sys

import psycopg
from psycopg.rows import dict_row

from catalog.config import load_env_file
from catalog.database import write_lock
from catalog.db import Catalog
from catalog.models import ImportBundle, Listing
from catalog.object_storage import FileStorage, save_metadata

MARKETS = ('Amazon', 'Amazon_CA')
ASSET = re.compile(r'/api/products/images/assets/([0-9a-f]{64})')


def emit(kind, **data):
    print(json.dumps(dict(kind=kind, **data), ensure_ascii=False))


def export_sample():
    """Use a read-only production snapshot. Only product payloads and associated image data leave it."""
    seen = set()
    counts = Counter()
    with psycopg.connect(os.environ['CATALOG_DATABASE_URL'], row_factory=dict_row) as db:
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        for market in MARKETS:
            rows = db.execute("""
                SELECT c.id, c.namespace, c.data_json FROM current_listings c
                JOIN products p ON p.id=c.product_id
                LEFT JOIN product_edits e ON e.listing_id=c.id
                WHERE p.source=%s
                ORDER BY greatest(c.observed_at::timestamptz, nullif(e.updated_at,'')::timestamptz) DESC, c.id
                LIMIT 20
            """, (market,)).fetchall()
            for row in rows:
                current = json.loads(row['data_json'])
                # A manual review can mark partial source data complete in the UI only.
                review = current.get('manual_review') or {}
                if 'source_fill_complete' in review:
                    current['fill_complete'] = review['source_fill_complete']
                item = Listing.model_validate(current)
                if item.source != market:
                    raise ValueError('商品来源与站点不一致')
                # Strip audit trail, raw transport evidence and operator details from fixtures.
                item.creator = ''
                item.evidence = {}
                item.management = []
                item.checks = {}
                for variant in item.variants:
                    variant.raw_cells = {}
                payload = item.model_dump_json()
                emit('listing', namespace=row['namespace'], payload=item.model_dump())
                links = db.execute("""SELECT listing_id,source_sku,url_hash,digest,width,height,created_at
                    FROM listing_image_evidence WHERE listing_id=%s""", (row['id'],)).fetchall()
                digests = set(ASSET.findall(payload)) | {link['digest'] for link in links}
                for digest in sorted(digests - seen):
                    meta = db.execute('SELECT * FROM image_objects WHERE digest=%s', (digest,)).fetchone()
                    if not meta or meta['backend'] != 'filesystem':
                        raise ValueError(f'本地图片没有文件存储记录：{digest}')
                    content = FileStorage(os.environ['CATALOG_IMAGE_ROOT']).get(meta)
                    emit('image', digest=digest, mime=meta['mime'], data=base64.b64encode(content).decode())
                    seen.add(digest)
                for link in links:
                    emit('link', **link)
                counts[market] += 1
    emit('complete', listings=dict(counts), images=len(seen))


def import_sample():
    """Ingest an entire verified stream once. A broken pipe rolls back target database writes."""
    dsn = os.environ['CATALOG_DATABASE_URL']
    with psycopg.connect(dsn) as probe:
        identity = probe.execute('SELECT current_database(),current_user').fetchone()
        if identity != ('jiwu_stage', 'jiwu_stage') or os.environ.get('CATALOG_ENVIRONMENT') != 'staging':
            raise ValueError('仅可向测试库 jiwu_stage 导入')
    catalog = Catalog(dsn)
    storage = FileStorage(os.environ['CATALOG_IMAGE_ROOT'])
    groups = defaultdict(list)
    counts = Counter()
    images = set()
    manifest = None
    with catalog.connect() as db:
        write_lock(db)
        if db.execute('SELECT 1 FROM listings LIMIT 1').fetchone():
            raise ValueError('测试库已有商品，停止首次抽样')
        for line in sys.stdin:
            obj = json.loads(line)
            kind = obj.pop('kind')
            if manifest is not None:
                raise ValueError('样本结束后还有数据')
            if kind == 'listing':
                item = Listing.model_validate(obj['payload'])
                counts[item.source] += 1
                if item.source not in MARKETS or counts[item.source] > 20:
                    raise ValueError('样本超过指定站点或数量')
                groups[obj['namespace']].append(item)
            elif kind == 'image':
                raw = base64.b64decode(obj['data'], validate=True)
                save_metadata(db, storage.put(obj['digest'], raw, obj['mime']))
                images.add(obj['digest'])
            elif kind == 'link':
                if obj['digest'] not in images:
                    raise ValueError('图片关联缺少文件')
                db.execute('''INSERT INTO listing_image_evidence
                    (listing_id,source_sku,url_hash,digest,width,height,created_at)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING''',
                    tuple(obj[k] for k in ('listing_id','source_sku','url_hash','digest','width','height','created_at')))
            elif kind == 'complete':
                manifest = obj
            else:
                raise ValueError('未知样本格式')
        if manifest != dict(listings=dict(counts), images=len(images)):
            raise ValueError('样本流未完整传输')
        for namespace, items in groups.items():
            catalog.ingest(ImportBundle(namespace=namespace, label='测试服亚马逊样本', listings=items), connection=db)
    print('测试样本导入完成', dict(counts), '本地图片', len(images))


if __name__ == '__main__':
    action, env_file = sys.argv[1:]
    load_env_file(Path(env_file))
    {'export': export_sample, 'import': import_sample}[action]()

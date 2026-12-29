"""Canonical source names for the confirmed US DigitEmperor imports."""
import hashlib
import json
import logging

from .database import write_lock

US_SOURCE_ALIASES = ('Walmart 在线Listing', '数字酋长 Walmart 在线Listing')
MIGRATION_VERSION = 28


def canonical_source(namespace, source):
    # These two export labels describe the ERP page, not the source marketplace.
    # Their US origin was confirmed by the operator; do not infer other sources.
    if namespace == 'digitemperor' and source in US_SOURCE_ALIASES:
        return 'Amazon'
    return source


def initialize(db, postgres=False):
    if db.execute('SELECT 1 FROM migrations WHERE version=?', (MIGRATION_VERSION,)).fetchone():
        return
    if postgres or not db.in_transaction:
        write_lock(db, 'schema')
    if db.execute('SELECT 1 FROM migrations WHERE version=?', (MIGRATION_VERSION,)).fetchone():
        return
    from .db import encoded
    from .editing import local_search
    from .projection import refresh

    last_id, changed = '', 0
    while True:
        rows = db.execute('''SELECT l.id,l.product_id,l.data_json,l.digest FROM listings l
            JOIN products p ON p.id=l.product_id
            WHERE l.namespace=? AND p.source IN (?,?) AND l.id>?
            ORDER BY l.id LIMIT 100''', ('digitemperor', *US_SOURCE_ALIASES, last_id)).fetchall()
        if not rows:
            break
        for row in rows:
            data = json.loads(row['data_json'])
            if canonical_source('digitemperor', data['source']) != 'Amazon':
                raise ValueError('导入来源修复发现档案与来源索引不一致，已停止迁移')
            data['source'] = 'Amazon'
            raw = encoded(data)
            digest = hashlib.sha256(raw.encode()).hexdigest()
            pid = hashlib.sha256(f"Amazon:{data['asin']}".encode()).hexdigest()[:24]
            # Merge only the source-product identity, keeping every listing ID.
            db.execute('INSERT INTO products(id,source,asin) VALUES(?,?,?) ON CONFLICT DO NOTHING',
                       (pid, 'Amazon', data['asin']))
            db.execute('UPDATE listings SET product_id=?,data_json=?,digest=?,search_text=? WHERE id=?',
                       (pid, raw, digest, local_search(raw), row['id']))
            edit = db.execute('SELECT source_digest,changes_json FROM product_edits WHERE listing_id=?',
                              (row['id'],)).fetchone()
            if edit:
                changes = json.loads(edit['changes_json'])
                for change in changes:
                    if change.get('capture_source') in US_SOURCE_ALIASES:
                        change['capture_source'] = 'Amazon'
                    if change.get('field') == '_manual_review':
                        review = change.get('value') or {}
                        if review.get('source_digest') == row['digest']:
                            review['source_digest'] = digest
                # A classification-only correction must not invalidate current edits;
                # edits already stale before migration must remain stale.
                edit_digest = digest if edit['source_digest'] == row['digest'] else edit['source_digest']
                db.execute('UPDATE product_edits SET source_digest=?,changes_json=? WHERE listing_id=?',
                           (edit_digest, encoded(changes), row['id']))
            if postgres:
                refresh(db, row['id'])
            changed += 1
        last_id = rows[-1]['id']
    # Historical snapshots/import receipts remain unchanged for traceability.
    db.execute('INSERT INTO migrations VALUES(?) ON CONFLICT DO NOTHING', (MIGRATION_VERSION,))
    if changed:
        logging.getLogger(__name__).warning('已将 %s 条数字酋长美国商品归入 Amazon 商品库', changed)

"""PostgreSQL row deltas. Snapshot writes replace all deltas atomically.
Legacy databases need no initial scan. SQLite uses the original full snapshots.
"""
import json
from .database import is_postgres, stored_jsonb
from .prelisting import encoded


def initialize(db):
    if not is_postgres(db):
        db.execute('CREATE VIEW IF NOT EXISTS live_listing_documents AS SELECT * FROM walmart_listing_documents')
        db.execute('CREATE VIEW IF NOT EXISTS live_generation_jobs AS SELECT * FROM listing_generation_jobs')
        return
    if db.execute('SELECT 1 FROM migrations WHERE version=20261229').fetchone():
        return
    db.execute("""CREATE TABLE walmart_listing_rows(
        batch_id TEXT REFERENCES walmart_listing_documents(batch_id) ON DELETE CASCADE,
        platform_sku TEXT NOT NULL, position INTEGER NOT NULL, row_version INTEGER NOT NULL,
        data_json TEXT NOT NULL, PRIMARY KEY(batch_id,platform_sku))""")
    db.execute("""CREATE TABLE listing_generation_sku_state(
        job_id TEXT REFERENCES listing_generation_jobs(id) ON DELETE CASCADE,
        platform_sku TEXT NOT NULL, data_json TEXT NOT NULL, PRIMARY KEY(job_id,platform_sku))""")
    db.execute("""CREATE VIEW live_listing_documents AS
        SELECT batch_id,revision,version,COALESCE((
          SELECT '[' || string_agg(r.data_json,',' ORDER BY position) || ']'
          FROM walmart_listing_rows r WHERE r.batch_id=d.batch_id),d.rows_json) AS rows_json,
          basis_json,validation_json,updated_at FROM walmart_listing_documents d""")
    db.execute(f"""CREATE VIEW live_generation_jobs AS
        SELECT id,batch_id,state,revision,store_id,partner_id,binding_revision,input_hash,actor_id,
            CASE WHEN EXISTS(SELECT 1 FROM listing_generation_sku_state WHERE job_id=j.id)
            THEN jsonb_set({stored_jsonb('j.report_json')} ||
                     COALESCE((SELECT {stored_jsonb('m.data_json')} FROM listing_generation_sku_state m
                               WHERE m.job_id=j.id AND m.platform_sku=''),'{{}}'::jsonb),'{{rows}}',
                     COALESCE({stored_jsonb('j.report_json')}->'rows','{{}}'::jsonb) ||
                     COALESCE((SELECT jsonb_object_agg(platform_sku,{stored_jsonb('s.data_json')})
                        FROM listing_generation_sku_state s WHERE s.job_id=j.id AND s.platform_sku<>''),'{{}}'::jsonb))::text
            ELSE j.report_json END AS report_json,message,started_at,updated_at
        FROM listing_generation_jobs j""")
    for table, field, detail, fk, key in (
        ('walmart_listing_documents','rows_json','walmart_listing_rows','batch_id','batch_id'),
        ('listing_generation_jobs','report_json','listing_generation_sku_state','job_id','id')):
        db.execute(f"""CREATE FUNCTION clear_{detail}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN DELETE FROM {detail} WHERE {fk}=NEW.{key}; RETURN NEW; END $$""")
        db.execute(f"""CREATE TRIGGER clear_{detail} AFTER UPDATE OF {field}
                       ON {table} FOR EACH ROW EXECUTE FUNCTION clear_{detail}()""")
    db.execute('INSERT INTO migrations VALUES(20261229)')


def save_rows(db, doc, rows, changed, at, *, version=None, validation='{}', previous=None):
    """Called under batch lock. Structural/identifier changes use the original GTIN trigger."""
    bid, rev = doc['batch_id'], doc['revision']
    version = version or doc['version']
    old = previous if previous is not None else json.loads(doc['rows_json'])
    if is_postgres(db) and any(r.get('identification') != o.get('identification') for r,o in zip(rows,old)):
        identities = {r['platform_sku']: r['identification'] for r in old}
        keys = sorted({r['identification']['value'].zfill(14) for r in changed
                       if r['identification'].get('value') and r['identification']['mode']=='identifier'
                       and identities.get(r['platform_sku']) != r['identification']})
        if keys:
            # The allocator skips these rows until the draft's usage trigger has committed.
            db.execute('''SELECT code_key FROM listing_real_identifiers WHERE code_key=ANY(?::text[])
                          ORDER BY code_key FOR UPDATE''', (keys,))
    if (not is_postgres(db) or len(rows)!=len(old) or
            any(a['platform_sku']!=b['platform_sku'] or a.get('identification')!=b.get('identification')
                for a,b in zip(rows,old))):
        return db.execute("""UPDATE walmart_listing_documents SET revision=revision+1,version=?,
                  rows_json=?,validation_json=?,updated_at=? WHERE batch_id=? AND revision=?""",
                  (version,encoded(rows),validation,at,bid,rev)).rowcount
    updated = db.execute("""UPDATE walmart_listing_documents SET revision=revision+1,version=?,
                  validation_json=?,updated_at=? WHERE batch_id=? AND revision=?""",
                  (version,validation,at,bid,rev)).rowcount
    if not updated:
        return 0
    if not db.execute('SELECT 1 FROM walmart_listing_rows WHERE batch_id=? LIMIT 1',(bid,)).fetchone():
        values = [encoded(r) for r in rows]
        db.execute("""INSERT INTO walmart_listing_rows
            SELECT ?,sku,n,?,content FROM unnest(?::text[],?::text[]) WITH ORDINALITY AS r(sku,content,n)
            ORDER BY sku""", (bid,rev+1,[r['platform_sku'] for r in rows],values))
    elif changed:
        items = sorted((r['platform_sku'],encoded(r)) for r in changed)
        count = db.execute("""UPDATE walmart_listing_rows r SET data_json=v.content,row_version=?
                FROM unnest(?::text[],?::text[]) AS v(sku,content)
                WHERE r.batch_id=? AND r.platform_sku=v.sku""",
                (rev+1,[k for k,_ in items],[v for _,v in items],bid)).rowcount
        if count!=len(items):
            raise RuntimeError('草稿明细不完整，已回滚')
    return updated


def checkpoint(db, jid, entries):
    if not entries:
        return
    keys = sorted(entries)
    db.execute("""INSERT INTO listing_generation_sku_state
           SELECT ?,sku,content FROM unnest(?::text[],?::text[]) AS v(sku,content)
           ORDER BY sku ON CONFLICT(job_id,platform_sku) DO UPDATE SET data_json=excluded.data_json
           WHERE listing_generation_sku_state.data_json<>excluded.data_json""",
           (jid,keys,[encoded(entries[k]) for k in keys]))


def compact_for_rollback(db):
    """Offline only. Run after draining all writers and before downgrading."""
    for target, view, field, details, key, fk in (
        ('walmart_listing_documents','live_listing_documents','rows_json','walmart_listing_rows','batch_id','batch_id'),
        ('listing_generation_jobs','live_generation_jobs','report_json','listing_generation_sku_state','id','job_id')):
        for row in db.execute(f'SELECT DISTINCT {fk} FROM {details} ORDER BY {fk}').fetchall():
            value = db.execute(f'SELECT {field} FROM {view} WHERE {key}=?',(row[0],)).fetchone()[0]
            db.execute(f'UPDATE {target} SET {field}=? WHERE {key}=?',(value,row[0]))
            if db.execute(f'SELECT {field} FROM {view} WHERE {key}=?',(row[0],)).fetchone()[0]!=value:
                raise RuntimeError('回滚快照校验失败')


def rollback_offline(db):
    """Fence existing writers during the offline materialization only."""
    db.execute("""LOCK TABLE walmart_listing_documents, listing_generation_jobs,
        walmart_listing_rows, listing_generation_sku_state, walmart_listing_attempts,
        walmart_sku_operations, walmart_initial_inventory, store_raise_jobs, walmart_offer_changes,
        giga_patrol_actions IN SHARE ROW EXCLUSIVE MODE NOWAIT""")
    if db.execute("""SELECT 1 WHERE
            EXISTS (SELECT 1 FROM listing_generation_jobs WHERE state IN ('queued','running','awaiting_sources'))
            OR EXISTS (SELECT 1 FROM walmart_listing_attempts WHERE state IN ('queued','sending'))
            OR EXISTS (SELECT 1 FROM walmart_sku_operations)
            OR EXISTS (SELECT 1 FROM walmart_initial_inventory WHERE state='sent')
            OR EXISTS (SELECT 1 FROM store_raise_jobs WHERE state<>'done')
            OR EXISTS (SELECT 1 FROM walmart_offer_changes WHERE status='pending')
            OR EXISTS (SELECT 1 FROM giga_patrol_actions WHERE status IN ('sending','pending'))""").fetchone():
        raise RuntimeError('有未结束的任务或未核对的写入，不能降级')
    compact_for_rollback(db)
    if db.execute("""SELECT 1 WHERE EXISTS (SELECT 1 FROM walmart_listing_rows)
                OR EXISTS (SELECT 1 FROM listing_generation_sku_state)""").fetchone():
        raise RuntimeError('明细合并不完整，已撤销')


if __name__ == '__main__':
    import argparse
    import os
    import psycopg
    from .database import PostgresConnection, row_factory

    parser = argparse.ArgumentParser(description='停写后合并增量草稿与 AI 断点，供旧版读取')
    parser.add_argument('--compact-offline', action='store_true', required=True)
    parser.parse_args()
    with psycopg.connect(os.environ['CATALOG_DATABASE_URL'], row_factory=row_factory) as conn:
        rollback_offline(PostgresConnection(conn))
    print('合并和回读校验已完成，可切回旧版程序')

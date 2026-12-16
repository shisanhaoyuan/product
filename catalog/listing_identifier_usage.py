"""Indexed real barcode references. Never synthesize a GTIN or rescan old feeds on allocation."""
from .database import is_postgres, stored_jsonb


def initialize(db):
    if db.execute("SELECT 1 FROM migrations WHERE version=29").fetchone():
        return
    db.execute("""CREATE TABLE IF NOT EXISTS listing_identifier_usage(
        kind TEXT NOT NULL, owner_id TEXT NOT NULL, code_key TEXT NOT NULL,
        PRIMARY KEY(kind,owner_id,code_key))""")
    db.execute("CREATE INDEX IF NOT EXISTS listing_used_code ON listing_identifier_usage(code_key)")
    for table, kind, key in (("walmart_listing_documents", "draft", "batch_id"),
                             ("walmart_listing_attempts", "attempt", "id")):
        if is_postgres(db):
            # A document's key set normally stays unchanged across generation checkpoints.
            # Update only differences; claims for other batches/attempts remain independent.
            def codes(column):
                return f"""SELECT DISTINCT lpad(i->>'value',14,'0')
                    FROM jsonb_array_elements({stored_jsonb(column)}) AS r
                    CROSS JOIN LATERAL (SELECT r->'identification' AS i) ident
                    WHERE i->>'mode'='identifier' AND length(i->>'value') BETWEEN 1 AND 14"""
            db.raw.execute(f"""CREATE OR REPLACE FUNCTION sync_{kind}_codes() RETURNS trigger
                LANGUAGE plpgsql AS $body$
                DECLARE keys text[];
                BEGIN
                    IF TG_OP='DELETE' THEN
                        DELETE FROM listing_identifier_usage WHERE kind='{kind}' AND owner_id=OLD.{key};
                        RETURN OLD;
                    END IF;
                    keys := ARRAY({codes('NEW.rows_json')});
                    DELETE FROM listing_identifier_usage WHERE kind='{kind}' AND owner_id=NEW.{key}
                        AND NOT (code_key=ANY(keys));
                    INSERT INTO listing_identifier_usage
                        SELECT '{kind}',NEW.{key},k FROM unnest(keys) AS k
                        WHERE NOT EXISTS (SELECT 1 FROM listing_identifier_usage
                            WHERE kind='{kind}' AND owner_id=NEW.{key} AND code_key=k)
                        ORDER BY k ON CONFLICT DO NOTHING;
                    RETURN NEW;
                END $body$""")
            db.execute(f"""CREATE TRIGGER sync_{kind}_codes AFTER INSERT OR UPDATE OF rows_json OR DELETE
                ON {table} FOR EACH ROW EXECUTE FUNCTION sync_{kind}_codes()""")
            db.execute(f"""INSERT INTO listing_identifier_usage
                SELECT '{kind}',s.{key},v.code FROM {table} s
                CROSS JOIN LATERAL ({codes('s.rows_json')}) AS v(code)
                ON CONFLICT DO NOTHING""")
        else:
            def refs(prefix):
                value = "json_extract(r.value,'$.identification.value')"
                return f"""SELECT DISTINCT '{kind}',{prefix}.{key},substr('00000000000000'||{value},-14)
                    FROM {'' if prefix=='NEW' else table+' s,'} json_each({prefix}.rows_json) r
                    WHERE json_extract(r.value,'$.identification.mode')='identifier'
                    AND length({value}) BETWEEN 1 AND 14"""
            for op, event in (("ins","INSERT"), ("upd","UPDATE OF rows_json"), ("del","DELETE")):
                clear = f"DELETE FROM listing_identifier_usage WHERE kind='{kind}' AND owner_id=OLD.{key};"
                add = f"INSERT INTO listing_identifier_usage {refs('NEW')};"
                db.execute(f"""CREATE TRIGGER sync_{kind}_codes_{op} AFTER {event} ON {table}
                    BEGIN {clear if op!='ins' else ''} {add if op!='del' else ''} END""")
            db.execute(f"INSERT INTO listing_identifier_usage {refs('s')}")
    db.execute("INSERT INTO migrations VALUES(29)")

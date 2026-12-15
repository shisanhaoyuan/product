"""Lightweight batch status summaries: no feed payloads, images or platform calls."""
from .database import stored_jsonb


def batch_status_sql(postgres, candidates):
    if postgres:
        parsed = f'''SELECT a.id,a.batch_id,a.created_at,a.state,
            {stored_jsonb('a.rows_json')} AS rows_data,
            {stored_jsonb('a.results_json')} AS results_data
            FROM walmart_listing_attempts a JOIN candidates c ON c.id=a.batch_id'''
        entries = 'CROSS JOIN LATERAL jsonb_array_elements(a.rows_data) v(value)'
        sku = "v.value->>'platform_sku'"
        result = f'a.results_data->({sku})'
        state, published = "result->>'status'", "result->>'published_status'"
        documents = f'''SELECT d.batch_id,v.value->>'platform_sku' AS platform_sku
            FROM walmart_listing_documents d JOIN candidates c ON c.id=d.batch_id
            CROSS JOIN LATERAL jsonb_array_elements({stored_jsonb('d.rows_json')}) v(value)'''
    else:
        parsed = '''SELECT a.id,a.batch_id,a.created_at,a.state,a.rows_json AS rows_data,
            a.results_json AS results_data
            FROM walmart_listing_attempts a JOIN candidates c ON c.id=a.batch_id'''
        entries = 'JOIN json_each(a.rows_data) v'
        sku = "json_extract(v.value,'$.platform_sku')"
        result = f'(SELECT value FROM json_each(a.results_data) WHERE key={sku})'
        state, published = "json_extract(result,'$.status')", "json_extract(result,'$.published_status')"
        documents = '''SELECT d.batch_id,json_extract(v.value,'$.platform_sku') AS platform_sku
            FROM walmart_listing_documents d JOIN candidates c ON c.id=d.batch_id
            JOIN json_each(d.rows_json) v'''
    return f'''WITH candidates AS MATERIALIZED ({candidates}),
        parsed_attempts AS MATERIALIZED ({parsed}),
        expanded AS MATERIALIZED (
            SELECT a.id AS attempt_id,a.batch_id,a.created_at,a.state AS attempt_state,
                {sku} AS platform_sku,{result} AS result
            FROM parsed_attempts a {entries}
        ), ranked AS (
            SELECT batch_id,platform_sku,attempt_id,
                ROW_NUMBER() OVER (PARTITION BY batch_id,platform_sku ORDER BY created_at DESC,attempt_id DESC) AS position,
                CASE WHEN {state}='ingested' AND upper({published})='SYSTEM_PROBLEM' THEN 'unpublished'
                     WHEN {state} IN ('queued','processing','published','failed','ingested','unpublished',
                                      'stock_pending','unknown','rejected') THEN {state}
                     WHEN attempt_state='rejected' THEN 'rejected' ELSE 'unknown' END AS status
            FROM expanded
        ), latest AS MATERIALIZED (SELECT * FROM ranked WHERE position=1),
        batch_outcomes AS (
            SELECT batch_id,
                sum(CASE WHEN status IN ('failed','rejected','unpublished') THEN 1 ELSE 0 END) AS review_failed_count,
                sum(CASE WHEN status IN ('queued','processing') THEN 1 ELSE 0 END) AS processing_count,
                sum(CASE WHEN status IN ('ingested','stock_pending') THEN 1 ELSE 0 END) AS awaiting_publication_count,
                sum(CASE WHEN status='unknown' THEN 1 ELSE 0 END) AS unknown_count,
                sum(CASE WHEN status='published' THEN 1 ELSE 0 END) AS published_count
            FROM latest GROUP BY batch_id
        ), document_skus AS ({documents}), pending_counts AS (
            SELECT d.batch_id,sum(CASE WHEN l.attempt_id IS NULL THEN 1 ELSE 0 END) AS unsubmitted_count
            FROM document_skus d LEFT JOIN latest l ON l.batch_id=d.batch_id AND l.platform_sku=d.platform_sku
            GROUP BY d.batch_id
        ) '''

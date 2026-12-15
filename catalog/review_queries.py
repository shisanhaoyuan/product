"""Read-only review search: expand receipts once, enrich only the visible page."""
from .database import stored_jsonb


def review_page_sql(postgres, labels, *, store_id=0, submitter_id=0, query='',
                    history=False, status='', page=1, page_size=20):
    args = []
    scope = ''
    if store_id:
        scope = ' WHERE a.store_id=?'
        args.append(store_id)
    if postgres:
        rows, results = stored_jsonb('a.rows_json'), stored_jsonb('a.results_json')
        entries = 'CROSS JOIN LATERAL jsonb_array_elements(a.rows_data) v(value)'
        field = lambda name: f"v.value->>'{name}'"
        title, image = "v.value->'visible'->>'productName'", "v.value->'visible'->>'mainImageUrl'"
        result = f"a.results_data->({field('platform_sku')})"
        result_status, published = "result_json->>'status'", "result_json->>'published_status'"
        brand = f"{stored_jsonb('b.preview_json')}->>'brand'"
        event_attempt = f"{stored_jsonb('e.details_json')}->>'attempt_id'"
        mart = f"{stored_jsonb('a.payload_json')}->'MPItemFeedHeader'->>'mart'"
    else:
        rows, results = 'a.rows_json', 'a.results_json'
        entries = 'JOIN json_each(a.rows_data) v'
        field = lambda name: f"json_extract(v.value,'$.{name}')"
        title, image = "json_extract(v.value,'$.visible.productName')", "json_extract(v.value,'$.visible.mainImageUrl')"
        result = f"(SELECT value FROM json_each(a.results_data) WHERE key={field('platform_sku')})"
        result_status, published = "json_extract(result_json,'$.status')", "json_extract(result_json,'$.published_status')"
        brand = "json_extract(b.preview_json,'$.brand')"
        event_attempt = "json_extract(e.details_json,'$.attempt_id')"
        mart = "json_extract(a.payload_json,'$.MPItemFeedHeader.mart')"
    prefix = f'''WITH parsed_attempts AS MATERIALIZED (
        SELECT a.id,a.batch_id,a.store_id,a.partner_id,a.state,a.feed_id,a.message,a.created_at,a.updated_at,
            {rows} AS rows_data,{results} AS results_data
        FROM walmart_listing_attempts a{scope}
    ), batch_metadata AS MATERIALIZED (
        SELECT b.id,COALESCE({brand},'') AS brand FROM prelisting_batches b
        WHERE b.id IN (SELECT batch_id FROM parsed_attempts)
    ), expanded AS MATERIALIZED (
        SELECT a.id AS attempt_id,a.batch_id,a.store_id,a.partner_id,a.state AS attempt_state,
            a.feed_id,a.message AS attempt_message,a.created_at,a.updated_at,
            {field('platform_sku')} AS platform_sku,{field('source_sku')} AS source_sku,
            {field('listing_id')} AS listing_id,COALESCE({title},'') AS title,
            COALESCE({image},'') AS image_url,{result} AS result_json
        FROM parsed_attempts a {entries}
    ), ranked AS (
        SELECT *,ROW_NUMBER() OVER (PARTITION BY store_id,partner_id,platform_sku
            ORDER BY created_at DESC,attempt_id DESC) AS position,
            CASE WHEN {result_status}='ingested' AND upper({published})='SYSTEM_PROBLEM' THEN 'unpublished'
                 WHEN {result_status} IN ('queued','processing','published','failed','ingested','unpublished',
                                          'stock_pending','unknown','rejected') THEN {result_status}
                 WHEN attempt_state='rejected' THEN 'rejected' ELSE 'unknown' END AS status
        FROM expanded
    )'''
    conditions = [] if history else ['r.position=1']
    author_join = ''
    if submitter_id:
        # Resolve legacy submit events once per attempt, never once per SKU.
        # Apply the actor filter AFTER global latest ranking so old attempts stay historical.
        prefix += f''', submit_events AS MATERIALIZED (
            SELECT e.batch_id,e.actor_id,e.at,e.id,{event_attempt} AS attempt_id
            FROM walmart_listing_events e WHERE e.action LIKE 'submit%'
                AND e.batch_id IN (SELECT batch_id FROM parsed_attempts)
        ), first_events AS (
            SELECT *,ROW_NUMBER() OVER (PARTITION BY batch_id,attempt_id ORDER BY at,id) AS event_position
            FROM submit_events
        ), authors AS MATERIALIZED (
            SELECT a.id,COALESCE(q.actor_id,e.actor_id) AS actor_id FROM parsed_attempts a
            LEFT JOIN walmart_submit_queue q ON q.attempt_id=a.id
            LEFT JOIN first_events e ON e.batch_id=a.batch_id AND e.attempt_id=a.id AND e.event_position=1
        )'''
        author_join = ' JOIN authors author ON author.id=r.attempt_id'
        conditions.append('author.actor_id=?')
        args.append(submitter_id)
    if query.strip():
        needle = query.strip().lower().replace('!', '!!').replace('%', '!%').replace('_', '!_')
        columns = ('r.platform_sku', 'r.source_sku', 'r.title', 'r.feed_id', 'r.batch_id', 's.name', 'b.brand')
        conditions.append('(' + ' OR '.join(f"lower({c}) LIKE ? ESCAPE '!'" for c in columns) + ')')
        args.extend(['%' + needle + '%'] * len(columns))
    counts = ','.join(f"COALESCE(sum(CASE WHEN status='{key}' THEN 1 ELSE 0 END),0) AS count_{key}" for key in labels)
    prefix += f''', filtered AS MATERIALIZED (
        SELECT r.*,s.name AS store_name,b.brand FROM ranked r
        JOIN listing_stores s ON s.id=r.store_id JOIN batch_metadata b ON b.id=r.batch_id
        {author_join} WHERE {' AND '.join(conditions) or '1=1'}
    ), products AS (
        SELECT store_id,partner_id,NULLIF(listing_id,'') AS parent_id,
            CASE WHEN NULLIF(listing_id,'') IS NULL THEN platform_sku END AS fallback_sku
        FROM filtered GROUP BY store_id,partner_id,NULLIF(listing_id,''),
            CASE WHEN NULLIF(listing_id,'') IS NULL THEN platform_sku END
    ), summary AS (
        SELECT {counts},(SELECT count(*) FROM products) AS spu_count FROM filtered
    ), page_rows AS MATERIALIZED (
        SELECT * FROM filtered {'WHERE status=?' if status else ''}
        ORDER BY created_at DESC,attempt_id DESC,platform_sku LIMIT ? OFFSET ?
    ), page_attempts AS MATERIALIZED (
        SELECT a.id,CASE WHEN {mart}='WALMART_CA' THEN 'CA' ELSE 'US' END AS marketplace
        FROM walmart_listing_attempts a WHERE a.id IN (SELECT attempt_id FROM page_rows)
    ) SELECT summary.*,r.*,a.marketplace,t.state AS polling_state,t.next_at,t.last_error,
        CASE WHEN w.partner_id=r.partner_id AND w.marketplace=a.marketplace AND w.status='verified'
            AND w.encrypted_credentials<>'' AND s.active=1 THEN 1 ELSE 0 END AS binding_matches
        FROM summary LEFT JOIN page_rows r ON 1=1
        LEFT JOIN page_attempts a ON a.id=r.attempt_id
        LEFT JOIN listing_stores s ON s.id=r.store_id
        LEFT JOIN walmart_accounts w ON w.store_id=r.store_id
        LEFT JOIN listing_result_tasks t ON t.attempt_id=r.attempt_id
        ORDER BY r.created_at DESC,r.attempt_id DESC,r.platform_sku'''
    if status:
        args.append(status)
    args.extend([page_size, (page - 1) * page_size])
    return prefix, args

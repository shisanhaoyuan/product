"""Daily collection and Walmart upload statistics grouped by operator."""

from datetime import date, timedelta

from fastapi import APIRouter, HTTPException, Query

from .database import is_postgres, stored_jsonb


MAX_RANGE_DAYS = 366


def initialize(db):
    """Keep the two activity sources cheap to filter as history grows."""
    db.execute('CREATE INDEX IF NOT EXISTS source_capture_actor_time ON source_captures(actor_id,captured_at)')
    db.execute('CREATE INDEX IF NOT EXISTS walmart_attempt_created_time ON walmart_listing_attempts(created_at)')


def _range(start_date: str | None, end_date: str | None):
    today = date.today()
    try:
        end = date.fromisoformat(end_date) if end_date else today
        start = date.fromisoformat(start_date) if start_date else end - timedelta(days=6)
    except ValueError:
        raise HTTPException(422, '日期格式必须为 YYYY-MM-DD') from None
    if start > end:
        raise HTTPException(422, '开始日期不能晚于结束日期')
    if (end - start).days > MAX_RANGE_DAYS:
        raise HTTPException(422, f'统计范围不能超过 {MAX_RANGE_DAYS} 天')
    return start, end


def _date_expr(column: str, postgres: bool) -> str:
    if postgres:
        return f"(({column}::timestamptz AT TIME ZONE 'Asia/Shanghai')::date)::text"
    return f"date({column}, '+8 hours')"


def _has_users(db) -> bool:
    if is_postgres(db):
        return bool(db.execute("SELECT to_regclass('public.users')").fetchone()[0])
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone())


def _accounts(db):
    if not _has_users(db):
        return []
    rows = db.execute('SELECT id,username,active FROM users ORDER BY username,id').fetchall()
    return [dict(id=int(row['id']), username=row['username'], active=bool(row['active'])) for row in rows]


def _capture_rows(db, start: date, end: date, actor_id: int):
    postgres = is_postgres(db)
    d = _date_expr('c.captured_at', postgres)
    status = f"{stored_jsonb('c.data_json')}->>'status'" if postgres else "json_extract(c.data_json,'$.status')"
    actor = 'COALESCE(c.actor_id,-1)'
    conditions = [f'{d}>=?', f'{d}<=?', f"{status} IN ('captured','partial')"]
    args = [start.isoformat(), end.isoformat()]
    if actor_id != 0:
        conditions.append(f'{actor}=?')
        args.append(actor_id)
    key = "c.listing_id || ':' || COALESCE(c.variant_sku,'')"
    rows = db.execute(f'''SELECT {d} AS day,{actor} AS actor_id,
        COUNT(DISTINCT c.listing_id) AS collected_spu,
        COUNT(DISTINCT {key}) AS collected_sku
        FROM source_captures c
        WHERE {' AND '.join(conditions)}
        GROUP BY {d},{actor}''', args).fetchall()
    return rows


def _upload_rows(db, start: date, end: date, actor_id: int):
    postgres = is_postgres(db)
    d = _date_expr('a.created_at', postgres)
    if postgres:
        rows_data = stored_jsonb('a.rows_json')
        results_data = stored_jsonb('a.results_json')
        event_actor = f"(SELECT e.actor_id FROM walmart_listing_events e WHERE e.batch_id=a.batch_id AND {stored_jsonb('e.details_json')}->>'attempt_id'=a.id ORDER BY e.at,e.id LIMIT 1)"
        expanded = '''CROSS JOIN LATERAL jsonb_array_elements(attempt_data.rows_data) row_item(value)'''
        sku = "row_item.value->>'platform_sku'"
        result_lookup = "attempt_data.results_data->(row_item.value->>'platform_sku')"
        listing_id = "row_item.value->>'listing_id'"
        result_status = "result_json->>'status'"
        published_status = "result_json->>'published_status'"
    else:
        rows_data = 'a.rows_json'
        results_data = 'a.results_json'
        event_actor = "(SELECT e2.actor_id FROM walmart_listing_events e2 WHERE e2.batch_id=a.batch_id AND json_extract(e2.details_json,'$.attempt_id')=a.id ORDER BY e2.at,e2.id LIMIT 1)"
        expanded = 'JOIN json_each(attempt_data.rows_data) row_item'
        sku = "json_extract(row_item.value,'$.platform_sku')"
        result_lookup = "(SELECT value FROM json_each(attempt_data.results_data) WHERE key=json_extract(row_item.value,'$.platform_sku'))"
        listing_id = "json_extract(row_item.value,'$.listing_id')"
        result_status = "json_extract(result_json,'$.status')"
        published_status = "json_extract(result_json,'$.published_status')"

    actor = f'COALESCE(q.actor_id,{event_actor},-1)'
    conditions = [f'{d}>=?', f'{d}<=?']
    args = [start.isoformat(), end.isoformat()]
    if actor_id != 0:
        conditions.append(f'{actor}=?')
        args.append(actor_id)
    success = f"({result_status}='published' OR ({result_status}='ingested' AND COALESCE({published_status},'')<>'SYSTEM_PROBLEM'))"
    failed = f"({result_status} IN ('failed','rejected','unpublished') OR ({result_status}='ingested' AND {published_status}='SYSTEM_PROBLEM'))"
    rows = db.execute(f'''WITH attempt_data AS (
            SELECT a.id,a.batch_id,a.created_at,a.rows_json,a.results_json,
                   {rows_data} AS rows_data,{results_data} AS results_data,
                   {actor} AS actor_id
            FROM walmart_listing_attempts a
            LEFT JOIN walmart_submit_queue q ON q.attempt_id=a.id
            WHERE {' AND '.join(conditions)}
        ), expanded AS (
            SELECT {d.replace('a.', 'attempt_data.')} AS day,attempt_data.actor_id,
                   {sku} AS sku,{listing_id} AS listing_id,{result_lookup} AS result_json
            FROM attempt_data {expanded}
        ), sku_states AS (
            SELECT day,actor_id,COALESCE(NULLIF(listing_id,''),sku) AS spu_key,
                   CASE WHEN {success} THEN 'success' WHEN {failed} THEN 'failed' ELSE 'processing' END AS outcome
            FROM expanded
        ), spu_rollup AS (
            SELECT day,actor_id,spu_key,COUNT(*) AS sku_count,
                   SUM(CASE WHEN outcome='success' THEN 1 ELSE 0 END) AS success_sku,
                   SUM(CASE WHEN outcome='failed' THEN 1 ELSE 0 END) AS failed_sku,
                   SUM(CASE WHEN outcome='processing' THEN 1 ELSE 0 END) AS processing_sku
            FROM sku_states GROUP BY day,actor_id,spu_key
        )
        SELECT day,actor_id,SUM(sku_count) AS uploaded_sku,COUNT(*) AS uploaded_spu,
               SUM(success_sku) AS upload_success_sku,SUM(failed_sku) AS upload_failed_sku,
               SUM(processing_sku) AS upload_processing_sku,
               SUM(CASE WHEN failed_sku=0 AND processing_sku=0 AND success_sku=sku_count THEN 1 ELSE 0 END) AS upload_success_spu,
               SUM(CASE WHEN failed_sku>0 THEN 1 ELSE 0 END) AS upload_failed_spu,
               SUM(CASE WHEN failed_sku=0 AND (processing_sku>0 OR success_sku<sku_count) THEN 1 ELSE 0 END) AS upload_processing_spu
        FROM spu_rollup GROUP BY day,actor_id''', args).fetchall()
    return rows


def _build_response(db, start: date, end: date, actor_id: int):
    by_key: dict[tuple[str, int], dict[str, int | str]] = {}

    def entry(day, actor):
        key = (str(day), int(actor))
        return by_key.setdefault(key, dict(date=str(day), actor_id=int(actor),
                                           collected_spu=0, collected_sku=0,
                                           uploaded_spu=0, uploaded_sku=0,
                                           upload_success_spu=0, upload_success_sku=0,
                                           upload_failed_spu=0, upload_failed_sku=0,
                                           upload_processing_spu=0, upload_processing_sku=0))

    for row in _capture_rows(db, start, end, actor_id):
        item = entry(row['day'], row['actor_id'])
        item['collected_spu'] = int(row['collected_spu'] or 0)
        item['collected_sku'] = int(row['collected_sku'] or 0)
    for row in _upload_rows(db, start, end, actor_id):
        item = entry(row['day'], row['actor_id'])
        for key in ('uploaded_spu', 'uploaded_sku', 'upload_success_spu', 'upload_success_sku',
                    'upload_failed_spu', 'upload_failed_sku', 'upload_processing_spu', 'upload_processing_sku'):
            item[key] = int(row[key] or 0)

    all_accounts = _accounts(db)
    users = {row['id']: row for row in all_accounts}
    if any(row['actor_id'] == -1 for row in by_key.values()):
        users[-1] = dict(id=-1, username='未识别账号', active=False)
    for row in by_key.values():
        account = users.get(row['actor_id'])
        row['username'] = account['username'] if account else '未知账号'

    metric_keys = ('collected_spu', 'collected_sku', 'uploaded_spu', 'uploaded_sku',
                   'upload_success_spu', 'upload_success_sku', 'upload_failed_spu', 'upload_failed_sku',
                   'upload_processing_spu', 'upload_processing_sku')
    totals = {key: sum(int(row[key]) for row in by_key.values()) for key in metric_keys}
    totals.update(collected=totals['collected_sku'], uploaded=totals['uploaded_sku'],
                  upload_success=totals['upload_success_sku'], upload_failed=totals['upload_failed_sku'],
                  upload_processing=totals['upload_processing_sku'])
    summaries = {}
    for row in by_key.values():
        item = summaries.setdefault(row['actor_id'], dict(id=row['actor_id'], username=row['username'],
            active=bool(users.get(row['actor_id'], {}).get('active', False)), **{key: 0 for key in metric_keys}))
        for key in metric_keys:
            item[key] += int(row[key])
        item.update(collected=item['collected_sku'], uploaded=item['uploaded_sku'],
                    upload_success=item['upload_success_sku'], upload_failed=item['upload_failed_sku'],
                    upload_processing=item['upload_processing_sku'])
    if actor_id == 0:
        for account in users.values():
            summaries.setdefault(account['id'], dict(id=account['id'], username=account['username'],
                active=bool(account['active']), **{key: 0 for key in metric_keys},
                collected=0, uploaded=0, upload_success=0, upload_failed=0, upload_processing=0))
    elif actor_id in users and actor_id not in summaries:
        account = users[actor_id]
        summaries[actor_id] = dict(id=account['id'], username=account['username'],
            active=bool(account['active']), **{key: 0 for key in metric_keys},
            collected=0, uploaded=0, upload_success=0, upload_failed=0, upload_processing=0)
    accounts = sorted(summaries.values(), key=lambda x: (x['username'].casefold(), x['id']))
    account_options = sorted(users.values(), key=lambda x: (x['username'].casefold(), x['id']))
    daily = sorted(by_key.values(), key=lambda x: (x['date'], x['username']))
    return dict(start_date=start.isoformat(), end_date=end.isoformat(), accounts=accounts,
                account_options=account_options, daily=daily, totals=totals)


def account_activity_stats_routes(catalog):
    router = APIRouter()

    @router.get('/api/account-activity-stats')
    def stats(start_date: str | None = Query(None), end_date: str | None = Query(None),
              actor_id: int = Query(0, ge=-1)):
        start, end = _range(start_date, end_date)
        with catalog.connect() as db:
            return _build_response(db, start, end, actor_id)

    return router


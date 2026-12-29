"""Cross-store submission progress, using durable attempts as the only source.

GET never contacts Walmart. Manual polling reuses the store/Partner/Feed/SKU
checks and leases of publishing, explicitly disabling inventory writes.
"""
import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request

from .database import read_snapshot, stored_jsonb
from .walmart_publishing import admin, refresh_attempt
from .walmart_publication import RETRYABLE_STATUSES as RETRYABLE, normalize_saved_result

Status = Literal['', 'queued', 'processing', 'published', 'failed', 'ingested', 'unpublished',
                 'stock_pending', 'unknown', 'rejected']
LABELS = {
    'queued': '排队待提交', 'processing': '平台处理中', 'published': '已发布', 'failed': '审核失败',
    'ingested': '资料已接收，待发布', 'unpublished': '未发布',
    'stock_pending': '库存待核验', 'unknown': '结果待确认', 'rejected': '提交被拒绝',
}


def queue_sql(postgres):
    # Expand only submitted rows, not unsubmitted documents. JSON keys are data,
    # including SKUs with punctuation: never concatenate them into JSON paths.
    if postgres:
        expanded = 'CROSS JOIN LATERAL jsonb_array_elements(a.parsed_rows) AS entry(value)'
        # 按 PostgreSQL JSON 文本运算符取审核字段。
        field = lambda name: f"entry.value->>'{name}'"
        title = "entry.value->'visible'->>'productName'"
        image = "entry.value->'visible'->>'mainImageUrl'"
        brand = "''"  # Retry eligibility never reads the original preview.
        result = "a.parsed_results->(entry.value->>'platform_sku')"
        state = "result_json->>'status'"
        published = "result_json->>'published_status'"
        market = "a.parsed_market"
    else:
        expanded = 'JOIN json_each(a.rows_json) AS entry'
        field = lambda name: f"json_extract(entry.value,'$.{name}')"
        title = "json_extract(entry.value,'$.visible.productName')"
        image = "json_extract(entry.value,'$.visible.mainImageUrl')"
        brand = "json_extract(b.preview_json,'$.brand')"
        result = f"(SELECT value FROM json_each(a.results_json) WHERE key={field('platform_sku')})"
        state = "json_extract(result_json,'$.status')"
        published = "json_extract(result_json,'$.published_status')"
        market = "CASE WHEN json_extract(a.payload_json,'$.MPItemFeedHeader.mart')='WALMART_CA' THEN 'CA' ELSE 'US' END"
    # PostgreSQL 会内联普通 CTE：把整批 JSON 解析放在物化的提交层，避免每个 SKU 重复解析整批快照。
    # expanded 同样只求值一次，状态统计中的多次字段引用复用已经提取的单 SKU 结果。
    if postgres:
        prefix = f"""WITH parsed_attempts AS MATERIALIZED (
            SELECT a.id,a.batch_id,a.store_id,a.partner_id,a.state,a.feed_id,a.message,a.created_at,a.updated_at,
                {stored_jsonb('a.rows_json')} AS parsed_rows,
                {stored_jsonb('a.results_json')} AS parsed_results,
                CASE WHEN {stored_jsonb('a.payload_json')}->'MPItemFeedHeader'->>'mart'='WALMART_CA'
                     THEN 'CA' ELSE 'US' END AS parsed_market
            FROM walmart_listing_attempts a
            WHERE a.store_id=? AND a.partner_id=? AND a.created_at >= (
                SELECT min(created_at) FROM walmart_listing_attempts
                WHERE store_id=? AND partner_id=? AND id=ANY(?::text[]))
            AND EXISTS (SELECT 1 FROM jsonb_array_elements({stored_jsonb('a.rows_json')}) AS candidate
                        WHERE candidate->>'platform_sku'=ANY(?::text[]))
        ), expanded AS MATERIALIZED ("""
        attempts = 'parsed_attempts a'
    else:
        prefix = 'WITH expanded AS ('
        attempts = 'walmart_listing_attempts a JOIN prelisting_batches b ON b.id=a.batch_id'
    return prefix + f'''
        SELECT a.id AS attempt_id,a.batch_id,a.store_id,a.partner_id,a.state AS attempt_state,
               a.feed_id,a.message AS attempt_message,a.created_at,a.updated_at,s.name AS store_name,
               {market} AS marketplace,
               {field('platform_sku')} AS platform_sku,{field('source_sku')} AS source_sku,
               {field('listing_id')} AS listing_id,COALESCE({title},'') AS title,
               COALESCE({image},'') AS image_url,
               COALESCE({brand},'') AS brand,{result} AS result_json,
               t.state AS polling_state,t.next_at,t.last_error,
               CASE WHEN w.partner_id=a.partner_id AND w.marketplace=({market}) AND w.status='verified'
                         AND w.encrypted_credentials<>'' AND s.active=1 THEN 1 ELSE 0 END AS binding_matches
        FROM {attempts}
        JOIN listing_stores s ON s.id=a.store_id {expanded}
        LEFT JOIN listing_result_tasks t ON t.attempt_id=a.id
        LEFT JOIN walmart_accounts w ON w.store_id=a.store_id
    ), ranked AS (
        SELECT *,ROW_NUMBER() OVER (PARTITION BY store_id,partner_id,platform_sku
                                   ORDER BY created_at DESC,attempt_id DESC) AS position,
               CASE WHEN {state}='ingested' AND upper({published})='SYSTEM_PROBLEM' THEN 'unpublished'
                    WHEN {state} IN ('queued','processing','published','failed','ingested','unpublished',
                                     'stock_pending','unknown','rejected') THEN {state}
                    WHEN attempt_state='rejected' THEN 'rejected' ELSE 'unknown' END AS status
        FROM expanded
    ) '''


def public_row(record):
    item = dict(record)
    result = item.pop('result_json') or {}
    if isinstance(result, str):
        result = json.loads(result)
    result = normalize_saved_result(result)
    item['message'] = result.get('message') or item.pop('attempt_message') or '尚未获得完整平台结果'
    item.pop('attempt_message', None)
    item['errors'] = result.get('errors') or []
    item['stock_verified'] = result.get('stock_verified') is True
    item['stock_message'] = result.get('stock_message', '')
    if result.get('lag_time'):
        item['lag_time'] = result['lag_time']
    item['published_status'] = result.get('published_status', '')
    item['publication_checks'] = result.get('publication_checks', [])
    item['status_label'] = ('平台限流等待' if item['status'] == 'queued' and result.get('retry_at')
                            else LABELS[item['status']])
    item['is_latest'] = item.pop('position') == 1
    item['can_refresh'] = bool(item['feed_id'] and item['binding_matches'])
    item['binding_matches'] = bool(item['binding_matches'])
    item['can_retry'] = item['is_latest'] and item['binding_matches'] and item['status'] in RETRYABLE
    return item


# 正式重试沿用审核队列的跨批次排序和绑定判断。调用方持有刊登写锁，核对后在同一事务创建新尝试。
def require_retryable_rows(db, postgres, bid, store_id, partner_id, attempts):
    """在同一快照中逐 SKU 比对原审核记录，避免批量重试覆盖新的提交。"""
    if not attempts:
        raise HTTPException(409, '请选择要重试的商品')
    marks = ','.join('?' for _ in attempts)
    # A newer attempt in *another batch* must still disqualify the original.
    # Apply these bounds before the materialized JSON expansion, not after it.
    scope = (store_id, partner_id, store_id, partner_id, list(set(attempts.values())), list(attempts)) if postgres else ()
    rows = db.execute(queue_sql(postgres) + f"""
        SELECT platform_sku,batch_id,attempt_id,status,binding_matches FROM ranked
        WHERE store_id=? AND partner_id=? AND platform_sku IN ({marks}) AND position=1
    """, (*scope, store_id, partner_id, *attempts)).fetchall()
    eligible = {r['platform_sku']:r['attempt_id'] for r in rows
                if r['batch_id'] == bid and r['binding_matches'] and r['status'] in RETRYABLE}
    if eligible != attempts:
        raise HTTPException(409, '商品的提交记录、审核状态或店铺绑定已变化，请刷新审核进度后再操作')


def review_routes(catalog):
    router = APIRouter(prefix='/api/walmart-review')

    @router.get('')
    def queue(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
              store_id: int = Query(0, ge=0), status: Status = '',
              submitter_id: int = Query(0, ge=0),
              q: str = Query('', max_length=200), history: bool = False):
        with catalog.connect() as db:
            read_snapshot(db)
            from .review_queries import review_page_sql
            sql, args = review_page_sql(catalog.postgres, LABELS, store_id=store_id,
                submitter_id=submitter_id, query=q, history=history, status=status,
                page=page, page_size=page_size)
            records = db.execute(sql, args).fetchall()
            # The summary remains available even when a filter/page has no items.
            counts = {key: records[0]['count_' + key] for key in LABELS}
            spu_count = records[0]['spu_count']
            total = counts[status] if status else sum(counts.values())
            rows = []
            for record in records:
                if record['attempt_id'] is None:
                    continue
                row = dict(record)
                for key in LABELS:
                    row.pop('count_' + key)
                row.pop('spu_count')
                rows.append(row)
            from .listing_oss import review_media
            review_media(db, rows)
            stores = [dict(row) for row in db.execute('''SELECT DISTINCT s.id,s.name FROM listing_stores s
                JOIN walmart_listing_attempts a ON a.store_id=s.id ORDER BY s.name''')]
            return dict(items=[public_row(row) for row in rows], total=total, page=page,
                        page_size=page_size, counts=counts, spu_count=spu_count, stores=stores)

    @router.post('/attempts/{aid}/refresh')
    def refresh(aid: str, request: Request):
        admin(request)
        with catalog.connect() as db:
            row = db.execute('SELECT batch_id FROM walmart_listing_attempts WHERE id=?', (aid,)).fetchone()
            if not row:
                raise HTTPException(404, '提交记录不存在')
        return refresh_attempt(catalog, row['batch_id'], aid, request, inventory_mode='read')

    return router

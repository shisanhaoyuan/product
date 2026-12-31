"""Remove selected SKUs from one draft; retain catalog, allocations and platform receipts."""
import json
from decimal import Decimal

from fastapi import HTTPException

from .blacklist import seller_key
from .giga_prelisting import claim_identity
from .listing_prices import suggested_msrp
from .prelisting import encoded, preview_baseline, preview_fingerprint, stored_plan
from .walmart_accounts import now


def trim(snapshot, targets):
    # Check both frozen snapshots before writing. Rebuild each affected family only once.
    pending = {(r['listing_id'], r['platform_sku'], r['source_sku']) for r in targets}
    parents = {}
    for item in snapshot['items']:
        lid = item['listing_id']
        removed = set()
        for v in item['variants']:
            key = (lid, v['platform_sku'], v['sku'])
            if key in pending:
                pending.remove(key)
                removed.add(v['platform_sku'])
        if not removed:
            continue
        parents[lid] = item
        prefixes = tuple(v['sku'] + '：' for v in item['variants'] if v['platform_sku'] in removed)
        item['variants'] = [v for v in item['variants'] if v['platform_sku'] not in removed]
        if not item['variants']:
            continue
        for key in ('errors', 'warnings'):
            item[key] = [e for e in item.get(key, []) if not e.startswith(prefixes)]
        item['status'] = 'review' if item['errors'] else 'ready'
        prices = [v.get('price') for v in item['variants']]
        item['msrp'] = None if None in prices else f'{suggested_msrp(max(map(Decimal, prices))):.2f}'
    if pending:
        raise HTTPException(409, '批次与草稿的 SKU 对应关系已变化，请刷新')
    snapshot['items'] = [i for i in snapshot['items'] if i['variants']]
    snapshot['total'] = len(snapshot['items'])
    snapshot['variant_count'] = sum(len(i['variants']) for i in snapshot['items'])
    snapshot['ready_count'] = sum(i['status'] == 'ready' for i in snapshot['items'])
    snapshot['preview_hash'] = preview_fingerprint(snapshot)
    snapshot['preview_baseline'] = preview_baseline(snapshot)
    return parents


def trim_progress(db, bid, skus, remaining):
    """Keep the latest resume selection and counters aligned without losing other checkpoints."""
    job = db.execute("""SELECT id,report_json FROM live_generation_jobs WHERE batch_id=?
                        ORDER BY started_at DESC,id DESC LIMIT 1""", (bid,)).fetchone()
    if not job:
        return
    report = json.loads(job['report_json'])
    scope = report.get('selected_skus')
    if scope is not None:
        report['selected_skus'] = scope = [sku for sku in scope if sku not in skus]
    report['total'] = len(scope) if scope is not None else remaining
    for field in ('rows','report_rows','previous_fields','collected_sources','source_capture_ids'):
        if isinstance(report.get(field), dict):
            for sku in skus:
                report[field].pop(sku, None)
    if report.get('source_targets'):
        report['source_targets'] = [t for t in report['source_targets'] if t.get('platform_sku') not in skus]
    db.execute('UPDATE listing_generation_jobs SET report_json=? WHERE id=?', (encoded(report),job['id']))


def remove(db, record, doc, skus, request):
    from .walmart_publishing import EDITABLE, event, latest_results
    from .listing_variants import synchronize
    bid = record['id']
    rows = json.loads(doc['rows_json'])
    selected = set(skus)
    if not selected or len(selected) != len(skus) or any(not sku.strip() or len(sku) > 50 for sku in selected):
        raise HTTPException(422, '请选择有效且不重复的 SKU')
    targets = [r for r in rows if r['platform_sku'] in selected]
    if {r['platform_sku'] for r in targets} != selected:
        raise HTTPException(404, '当前批次没有这个 SKU')
    if len(rows) == len(targets):
        raise HTTPException(409, '请至少保留一个 SKU；如需删除整批，请在预上架队列操作')
    latest = latest_results(db, bid)
    if any(latest.get(sku, {}).get('status', 'unsubmitted') not in EDITABLE for sku in selected):
        raise HTTPException(409, '正在处理、结果未知或已上架的 SKU 不能删除')
    if db.execute("""SELECT 1 FROM listing_generation_jobs WHERE batch_id=?
                     AND state IN ('awaiting_sources','queued','running')""", (bid,)).fetchone():
        raise HTTPException(409, '请先停止采集或生成，再删除子变体')
    preview = json.loads(record['preview_json'])
    basis = json.loads(doc['basis_json'])
    trim(preview, targets)
    parents = trim(basis, targets)
    settings = json.loads(record['settings_json'])
    for lid, parent in parents.items():
        if parent['variants']:
            continue
        settings['listing_ids'].remove(lid)
        settings.get('template_batches', {}).pop(lid, None)
        db.execute('DELETE FROM prelisting_claims WHERE batch_id=? AND source_key=? AND asin=?',
                   (bid, seller_key(parent['source']), claim_identity(parent)))
        db.execute('DELETE FROM prelisting_items WHERE batch_id=? AND listing_id=?', (bid, lid))
    # Persist the exact remaining source selection, including legacy single-item parents.
    has_children = {r['listing_id']: bool(json.loads(r['source_json']).get('variants')) for r in db.execute(
        'SELECT listing_id,source_json FROM prelisting_items WHERE batch_id=?', (bid,))}
    settings['variant_skus'] = {
        i['listing_id']: [v['sku'] for v in i['variants']]
        if has_children[i['listing_id']] or len(i['variants']) > 1 or i['variants'][0].get('capture_sku')
        else ['__parent__']
        for i in preview['items']}
    stored_plan(encoded(settings))
    rows = [r for r in rows if r['platform_sku'] not in selected]
    siblings = [r for r in rows if r['listing_id'] in parents]
    if siblings:
        affected = [i for i in basis['items'] if i['listing_id'] in parents]
        synchronize(db, siblings, {**basis, 'items': affected}, doc['version'], latest, apply=True)
        updated = {r['platform_sku']: r for r in siblings}
        rows = [updated.get(r['platform_sku'], r) for r in rows]
    at = now()
    db.execute('UPDATE prelisting_batches SET settings_json=?,preview_json=?,updated_at=? WHERE id=?',
               (encoded(settings), encoded(preview), at, bid))
    db.execute("""UPDATE walmart_listing_documents SET rows_json=?,basis_json=?,revision=revision+1,
                  validation_json='{}',updated_at=? WHERE batch_id=?""", (encoded(rows), encoded(basis), at, bid))
    db.executemany('DELETE FROM listing_preparation_blockers WHERE batch_id=? AND platform_sku=?',
                   [(bid, sku) for sku in selected])
    trim_progress(db, bid, selected, len(rows))
    for target in targets:
        event(db, bid, request, 'remove_sku', dict(before=target, revision=doc['revision']+1))

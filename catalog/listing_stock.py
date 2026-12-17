"""目标库存由系统规则初始化，不交给 AI 猜测，也不改写来源库存。"""
import json
import uuid
from datetime import datetime, timezone


def default_target_stock(variant, source):
    """亚马逊来源明确为零时保留零，否则默认 10；供应商沿用实时库存规则。"""
    if source not in ('Amazon', 'Amazon_CA'):
        return None
    return 0 if str(variant.get('stock')) == '0' else 10


def initialize_missing_stock(db, doc, actor_id=None, *, skus=None):
    """生成任务冻结版本之前补齐旧草稿空库存，保留手填数量及不可编辑行。"""
    from .walmart_publishing import EDITABLE, latest_results, encoded, document
    rows = json.loads(doc['rows_json'])
    variants = {v['platform_sku']: (v, item.get('source')) for item in json.loads(doc['basis_json'])['items'] for v in item['variants']}
    latest = latest_results(db, doc['batch_id'])
    changed = []
    for row in rows:
        sku = row['platform_sku']
        if skus is not None and sku not in skus:
            continue
        if row.get('target_stock') is not None or latest.get(sku, {}).get('status', 'unsubmitted') not in EDITABLE:
            continue
        quantity = default_target_stock(*variants.get(sku, ({}, None)))
        if quantity is None:
            continue
        row['target_stock'] = quantity
        changed.append({'platform_sku': sku, 'quantity': row['target_stock']})
    if changed:
        now = datetime.now(timezone.utc).isoformat()
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,revision=revision+1,validation_json=?,updated_at=? WHERE batch_id=?',
                   (encoded(rows), '{}', now, doc['batch_id']))
        db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
                   (uuid.uuid4().hex, doc['batch_id'], actor_id, 'default_target_stock', now, encoded({'rows': changed})))
    return document(db, doc['batch_id'])

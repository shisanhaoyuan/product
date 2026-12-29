"""目标库存由系统规则初始化，不交给 AI 猜测，也不改写来源库存。"""
import json
import re
import uuid
from datetime import datetime, timezone

AMAZON_MIN_STOCK = 5


def availability_state(text):
    """只解读当前普通购买区原文，数量优先于同一句中的 In Stock。"""
    text = ' '.join((text or '').lower().split())
    if re.search(r'\bunavailable\b|out of stock|cannot be shipped|not available|not in stock|'
                 r'in stock (?:soon|on\b)|back[- ]?ordered|pre[- ]?order\b', text):
        return 'out'
    counts = re.findall(r'\b(\d{1,3}(?:,\d{3})*|\d{1,9})\s*(?:items? |units? |pieces? )?'
                        r'(?:left|remaining|in stock|available)\b', text)
    counts += re.findall(r'\bin stock\s*:\s*(\d{1,9})\b', text)
    if counts:
        remaining = min(int(n.replace(',', '')) for n in counts)
        return 'out' if remaining == 0 else 'low' if remaining < AMAZON_MIN_STOCK else 'in'
    return 'in' if re.search(r'\bin stock\b', text) else 'unknown'


def web_inventory(facts, asin, market):
    """新旧网页回执共用同一规则；旧 stock 可能因缺价被错误置零。"""
    from .amazon_markets import location_matches
    if (facts.get('method') == 'keepa' or facts.get('asin') != asin
            or facts.get('status') in ('verification_required', 'browser_required')
            or not location_matches(facts.get('delivery_location'), market)):
        return {}
    # 历史 low 按当时的阈值生成，须依据保存的网页原文重新判断。
    state = facts.get('stock_state')
    if not state or state == 'low':
        state = availability_state(facts.get('availability'))
    if state not in ('in', 'low', 'out'):
        return {}
    return dict(web_stock='10' if state == 'in' else '0', stock_state=state,
                availability=(facts.get('availability') or '')[:200])


def manual_stock_skus(db, bid):
    """按批次识别人工库存，普通文案/价格编辑不能把系统默认值变成人工库存。"""
    manual = set()
    for event in db.execute("""SELECT action,details_json FROM walmart_listing_events
            WHERE batch_id=? AND action IN ('edit','draft_stock','fill_missing_stock')
            ORDER BY at,id""", (bid,)):
        action, details = event['action'], json.loads(event['details_json'])
        if action == 'draft_stock':
            manual.update(details.get('before') or {})
        elif action == 'fill_missing_stock':
            manual.update(details.get('skus') or [])
        else:
            before = {r['platform_sku']: r.get('target_stock') for r in details.get('before', [])}
            for row in details.get('after', []):
                sku = row['platform_sku']
                if sku in before and row.get('target_stock') != before[sku]:
                    if row.get('target_stock') is None:
                        manual.discard(sku)
                    else:
                        manual.add(sku)
    return manual


def stock_refresher(db, bid):
    """仅当网页库存与已填数量冲突时读取一次本批次人工修改记录。"""
    manual = None

    def refresh(row, variant):
        nonlocal manual
        quantity = variant.get('web_stock')
        current = row.get('target_stock')
        if quantity not in ('0', '10') or current == int(quantity) or current not in (None, 0, 10):
            return
        if current is not None:
            if manual is None:
                manual = manual_stock_skus(db, bid)
            if row['platform_sku'] in manual:
                return
        row['target_stock'] = int(quantity)

    return refresh


def default_target_stock(variant, source):
    """亚马逊按网页或已有库存初始化，未核实不推定有货。"""
    if source not in ('Amazon', 'Amazon_CA'):
        return None
    return 10 if str(variant.get('web_stock', variant.get('stock'))) == '10' else 0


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

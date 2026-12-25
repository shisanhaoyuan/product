"""Fill blank Amazon draft prices in short, resumable chunks via the catalog Keepa path."""
import json
import re
import time

from fastapi import HTTPException

from . import keepa_patrol
from .amazon_markets import source_market
from .amazon_pricing import latest_capture, price_plan
from .catalog_access import can_open, catalog_actor
from .database import read_snapshot, write_lock
from .listing_prices import fill_msrp
from .prelisting import encoded, money
from .walmart_accounts import now
from .walmart_publishing import EDITABLE, batch, document, event, latest_results, revision_check


def _snapshot(db, bid, revision):
    batch(db, bid)
    doc = document(db, bid)
    revision_check(doc, revision)
    if db.execute("""SELECT 1 FROM listing_generation_jobs WHERE batch_id=?
            AND state IN ('awaiting_sources','queued','running')""", (bid,)).fetchone():
        raise HTTPException(409, '本批次正在采集或生成，请完成后再补价')
    basis = json.loads(doc['basis_json'])
    rows = {row['platform_sku']: row for row in json.loads(doc['rows_json'])}
    variants = {v['platform_sku']: (i, v) for i in basis['items'] for v in i['variants']}
    return doc, basis, rows, variants, latest_results(db, bid)


def _product(db, item, actor):
    lid = item['listing_id']
    if not can_open(db, lid, actor):
        raise HTTPException(403, '无权更新该商品库记录')
    current = db.execute('SELECT data_json,digest FROM current_listings WHERE id=?', (lid,)).fetchone()
    if not current:
        raise HTTPException(409, '商品库记录已不存在')
    # Only a contiguous chain of Keepa price writes may advance the frozen source.
    # This also recovers a catalog write if the previous request lost its response.
    digest = current['digest']
    offset = 0
    while digest != item['source_digest']:
        # Avoid fetching a product's full history, including large image receipts.
        captures = db.execute("""SELECT data_json FROM source_captures WHERE listing_id=?
                ORDER BY captured_at DESC,id DESC LIMIT 5 OFFSET ?""", (lid, offset)).fetchall()
        if not captures:
            raise HTTPException(409, '商品库其他资料已变化，请核对来源后再补价')
        for capture in captures:
            receipt = json.loads(capture[0])
            if receipt.get('method') != 'keepa' or receipt.get('source_digest_after') != digest:
                raise HTTPException(409, '商品库其他资料已变化，请核对来源后再补价')
            digest = receipt.get('source_digest_before')
            if digest == item['source_digest']:
                break
        offset += len(captures)
    return json.loads(current['data_json']), current['digest']


def _target(row, item, variant, product, market):
    children = product.get('variants') or []
    child = next((v for v in children if v['sku'] == row['source_sku']), {}) if children else product
    asin = variant.get('asin') or ''
    if (not re.fullmatch('[A-Z0-9]{10}', asin) or item['listing_id'] != row['listing_id']
            or product['source'] != item['source'] or source_market(item['source']) != market
            or child.get('sku') != row['source_sku'] or variant['sku'] != row['source_sku']
            or child.get('asin') != asin):
        raise HTTPException(409, '来源站点、子 SKU 或 ASIN 不匹配，请核对商品资料')
    return market, asin, row['listing_id'], child['sku'] if children else ''


def _blank(row, latest):
    return (latest.get(row['platform_sku'], {}).get('status', 'unsubmitted') in EDITABLE
            and str(row['orderable'].get('price') or '').strip() in ('', '0', '0.0', '0.00'))


def _apply(db, bid, revision, receipts, actor, request, issues):
    _, basis, rows, variants, latest = _snapshot(db, bid, revision)
    products, changes = {}, {}
    for sku, receipt in receipts.items():
        row = rows[sku]
        if not _blank(row, latest):
            issues[sku] = '已有价格或已提交，未覆盖'
            continue
        item, variant = variants[sku]
        lid = item['listing_id']
        try:
            if lid not in products:
                products[lid] = _product(db, item, actor)
            product, digest = products[lid]
            _target(row, item, variant, product, basis['store'].get('marketplace', 'US'))
            last = latest_capture(db, lid, product, variant)
            if not last or json.loads(last[0]).get('capture_id') != receipt['capture_id']:
                raise HTTPException(409, '采集记录已更新，请重新核对')
            plan = price_plan(db, lid, product, variant, money(basis['multiplier']))
            if not plan.get('price') or not plan.get('keepa'):
                raise HTTPException(422, plan.get('error') or '未取得有效的 Keepa 报价')
        except HTTPException as exc:
            issues[sku] = exc.detail
            continue
        # Replace pricing only. Stock, content, identifiers and sibling rows stay frozen.
        old_error = f"{variant['sku']}：{variant.get('error')}"
        item['errors'] = [e for e in item['errors'] if e != old_error]
        if variant.get('legacy_offer'):
            old_warning = f"{variant['sku']}：{variant.get('price_reason')}"
            item['warnings'] = [w for w in item.get('warnings', []) if w != old_warning]
        variant.pop('legacy_offer', None)
        variant.update(plan)
        if product.get('evidence_kind') == 'source_only':
            variant['current_price'] = receipt['price']
        item.setdefault('price_review_digest', item['source_digest'])
        item['source_digest'] = digest
        item['status'] = 'review' if item['errors'] else 'ready'
        row['orderable']['price'] = float(plan['price'])
        fill_msrp(row['orderable'])
        changes[sku] = dict(asin=variant['asin'], capture_id=receipt['capture_id'],
                            base=plan['base'], price=plan['price'], currency=plan['currency'],
                            cached=receipt['keepa'].get('cache_hit', False))
    if changes:
        basis['ready_count'] = sum(i['status'] == 'ready' for i in basis['items'])
        db.execute("""UPDATE walmart_listing_documents SET revision=revision+1,rows_json=?,
            basis_json=?,validation_json=?,updated_at=? WHERE batch_id=?""",
            (encoded(list(rows.values())), encoded(basis), '{}', now(), bid))
        event(db, bid, request, 'fill_keepa_prices', dict(multiplier=basis['multiplier'], prices=changes))
    return changes


def fill_missing(catalog, bid, revision, skus, request):
    actor = catalog_actor(request)
    user_id = getattr(request.state, 'user', {}).get('id')
    targets, products, issues, receipts = {}, {}, {}, {}
    with catalog.connect() as db:
        read_snapshot(db)
        _, basis, rows, variants, latest = _snapshot(db, bid, revision)
        for sku in dict.fromkeys(skus):
            if sku not in rows or sku not in variants:
                raise HTTPException(404, '商品不属于当前批次')
            item, variant = variants[sku]
            if item['source'] not in ('Amazon', 'Amazon_CA') or not _blank(rows[sku], latest):
                issues[sku] = '已有价格、不可编辑或非亚马逊商品，已跳过'
                continue
            lid = item['listing_id']
            try:
                if lid not in products:
                    products[lid], _ = _product(db, item, actor)
                targets[sku] = _target(rows[sku], item, variant, products[lid],
                                       basis['store'].get('marketplace', 'US'))
            except HTTPException as exc:
                issues[sku] = exc.detail

    # Keepa owns the ASIN lease, budget, cache, price checks and catalog update.
    # Never hold a database connection across the external lookup.
    deadline = time.monotonic() + 8
    pause = ''
    retry_after = 0
    for sku, target in targets.items():
        try:
            receipts[sku] = keepa_patrol.run_one(catalog, manual=target, actor=user_id)
        except HTTPException as exc:
            if (exc.status_code == 429 and not str(exc.detail).startswith('上次查价未成功')) or exc.status_code >= 500:
                pause = str(exc.detail)
                if exc.status_code == 429 and pause.startswith('Keepa 额度暂不足'):
                    retry_after = 5
                break
            issues[sku] = exc.detail
        if time.monotonic() >= deadline:
            break
    changes = {}
    if receipts:
        with catalog.connect() as db:
            write_lock(db, batch_id=bid)
            changes = _apply(db, bid, revision, receipts, actor, request, issues)
    return dict(revision=revision + int(bool(changes)), prices=changes, issues=issues, pause=pause, retry_after=retry_after)

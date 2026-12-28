"""在生成任务的写事务中，将 Amazon 已更换的子项替换或合并为页面实测的 ASIN。"""
import json
import time
import uuid

from fastapi import HTTPException

from . import platform_sku
from .models import ImportBundle, Listing, Variant
from .prelisting import PlanInput, build_preview, encoded
from .walmart_accounts import now
from .walmart_publishing import EDITABLE, batch, default_rows, document, fresh_basis, latest_results


def replace_variant(catalog, db, job, report, old_sku, page):
    """按本次页面重建选中范围、草稿、目标和回执；所有记录一起提交或一起回滚。"""
    from .listing_generation_jobs import checked_context
    from .source_capture import save_capture

    bid, actor = job['batch_id'], job['actor_id']
    from .listing_ai_client import ListingAIError
    try:
        stored, bound = checked_context(db, dict(job) | {'resources_digest': report.get('resources_digest')})
    except ListingAIError as exc:
        raise HTTPException(409, str(exc)) from None
    basis = json.loads(stored['basis_json'])
    record = batch(db, bid)
    settings = json.loads(record['settings_json'])
    statuses = latest_results(db, bid)
    if statuses.get(old_sku, {}).get('status', 'unsubmitted') not in EDITABLE:
        raise HTTPException(409, '原行已提交，不能替换其来源身份')
    old = next(t for t in report['source_targets'] if t['platform_sku'] == old_sku)
    asin = page['asin']
    if asin == old['asin']:
        raise HTTPException(422, '替换 ASIN 与原行相同')
    items = {i['listing_id']: i for i in basis['items']}
    lid = old['listing_id']
    selection = {}
    for key, item in items.items():
        record_source = db.execute('SELECT data_json FROM current_listings WHERE id=?', (key,)).fetchone()
        if not record_source:
            raise HTTPException(409, '该商品的来源记录已不存在，请核对商品库')
        product = json.loads(record_source[0])
        if key == lid and (product['source'] != item['source'] or not any(
                v.get('asin') == old['asin'] and (v.get('sku') if product['variants'] else '') == old['sku']
                for v in product['variants'] or [product])):
            raise HTTPException(409, '待替换子 SKU 与来源 ASIN 不匹配')
        selection[key] = [v['sku'] for v in item['variants']] if product['variants'] else ['__parent__']
    selection[lid].remove(old['sku'] or '__parent__')
    source = items[lid]['source']
    duplicate = next(((key, v) for key, i in items.items() if i['source'] == source
                      for v in i['variants'] if v['asin'] == asin), None)
    if duplicate:
        lid, dest = duplicate
        child = dest.get('capture_sku', dest['sku'])
    else:
        raw = db.execute('SELECT namespace,data_json FROM listings WHERE id=?', (lid,)).fetchone()
        parent = json.loads(raw['data_json'])
        own = next((v for v in parent['variants'] if v['asin'] == asin), None)
        if own:
            child = own['sku']
        else:
            # 新子项只使用新页证明的身份、资料和图库，原行的 UPC、库存及人工售价均不继承。
            child = asin
            variant = Variant(sku=asin, asin=asin, source_url=page['source_url'], copy=page['copy'],
                              attributes=page['attributes'], images=page['images'], price=page['price'],
                              seller=page['seller'], stock=page['stock'])
            if not parent['variants']:
                # 将原单品保留为独立可选子项，历史草稿的原 SKU 仍可定位。
                parent['variants'].append(Variant.model_validate(parent).model_dump())
            if any(v['sku'] == child for v in parent['variants']):
                raise HTTPException(409, '新 ASIN 对应的来源 SKU 已属于其他商品')
            parent['variants'].append(variant.model_dump())
            parent['observed_at'] = page['observed_at']
            result = catalog.ingest(ImportBundle(namespace=raw['namespace'], label='刊登补采新增 Amazon 变体',
                                    listings=[Listing.model_validate(parent)]), actor, connection=db)
            if not result['updated']:
                raise HTTPException(409, '商品库已有更新，请继续当前任务重新核对变体')
        selection[lid].append(child)
    # 保留已选父商品与模板，跨档案合并时释放已没有选中行的旧档案占用。
    selected = {key: value for key, value in selection.items() if value}
    settings.update(listing_ids=list(selected), variant_skus=selected)
    settings['template_batches'] = {k: v for k, v in settings.get('template_batches', {}).items() if k in selected}
    for removed in set(items) - set(selected):
        from .giga_prelisting import claim_identity
        from .blacklist import seller_key
        db.execute('DELETE FROM prelisting_claims WHERE batch_id=? AND source_key=? AND asin=?',
                   (bid, seller_key(items[removed]['source']), claim_identity(items[removed])))
        db.execute('DELETE FROM prelisting_items WHERE batch_id=? AND listing_id=?', (bid, removed))

    quote = page['quote'] | dict(listing_facts={'content.copy': page['copy'], 'content.attributes': page['attributes']},
                                 image_collection=page['image_collection'])
    capture = save_capture(catalog, db, lid, child, asin, quote, actor, page['source_url'], 'browser',
                           observed_at=page['observed_at'])
    preview, _ = build_preview(catalog, db, PlanInput.model_validate(settings), exclude_batch=bid)
    if not preview['can_create']:
        raise HTTPException(409, '替换后的商品已被其他批次占用')
    dest = next(v for i in preview['items'] if i['listing_id'] == lid for v in i['variants'] if v['asin'] == asin)
    new_sku = platform_sku.allocate(db, preview['store'], source, dest, now())
    dest['platform_sku'] = new_sku
    db.execute('UPDATE prelisting_batches SET settings_json=?,preview_json=?,updated_at=? WHERE id=?',
               (encoded(settings), encoded(preview), now(), bid))
    basis = fresh_basis(catalog, db, batch(db, bid))
    rows = json.loads(stored['rows_json'])
    defaults = {r['platform_sku']: r for r in default_rows(basis)}
    rows = [r for r in rows if r['platform_sku'] != old_sku]
    if not any(r['platform_sku'] == new_sku for r in rows):
        rows.append(defaults[new_sku])
    db.execute('UPDATE walmart_listing_documents SET basis_json=?,rows_json=?,revision=revision+1,validation_json=?,updated_at=? WHERE batch_id=?',
               (encoded(basis), encoded(rows), '{}', now(), bid))
    from .listing_prerequisites import allocate_document_identifiers, resource_digest
    document_now = document(db, bid)
    if report.get('source_mode') != 'collect':
        allocate_document_identifiers(db, document_now, actor)
    document_now = document(db, bid)
    report['resources_digest'] = resource_digest(db, bound)
    targets = [t for t in report['source_targets'] if t['platform_sku'] not in (old_sku, new_sku)]
    receipts = report.setdefault('collected_sources', {})
    receipts.pop(old_sku, None)
    if statuses.get(new_sku, {}).get('status', 'unsubmitted') in EDITABLE:
        targets.append(dict(platform_sku=new_sku, sku=child, asin=asin, listing_id=lid, marketplace=old['marketplace']))
        receipts[new_sku] = capture['capture_id']
    report['rows'].pop(old_sku, None)
    report['source_targets'] = targets
    report['total'] = len(rows)
    report['source_digests'] = {i['listing_id']: i['source_digest'] for i in basis['items']}
    change = dict(old_asin=old['asin'], asin=asin, old_sku=old_sku, platform_sku=new_sku, merged=bool(duplicate))
    report.setdefault('source_replacements', []).append(change)
    db.execute('UPDATE listing_generation_jobs SET revision=?,report_json=?,updated_at=? WHERE id=?',
               (document_now['revision'], encoded(report), int(time.time()), job['id']))
    db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
               (uuid.uuid4().hex, bid, actor, 'replace_amazon_variant', now(), encoded(change)))
    return change

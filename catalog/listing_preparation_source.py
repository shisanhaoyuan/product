# 先取本行来源采集结果，再计算价格并刷新草稿。
# 文本生成阶段使用已确定的来源与价格口径。
"""Ordered source collection and deterministic pricing before AI touches listing text."""
from .amazon_markets import source_market, product_url
import copy
import json
import time
import uuid
from decimal import Decimal, InvalidOperation

from .database import write_lock
from .prelisting import PROCESSED_GENERATION_STATES, encoded
from .walmart_accounts import now
from .listing_ai_client import ListingAIError


# 解析正数金额，无效、非有限或非正取值不能作为计算依据。
def positive(value):
    try:
        return Decimal(str(value)).is_finite() and Decimal(str(value)) > 0
    except (InvalidOperation, ValueError):
        return False


# 仅对满足刷新条件的行重算，生成中的目标 SKU 与其他行的手工改价需要分别处理。
# 根据已核实的来源刷新亚马逊草稿，按行保留应受保护的价格和库存。
def refresh_amazon(catalog, db, doc, actor_id=None, job_id=None, refreshed_skus=(), *, prepared=None, skus=None):
    from .amazon_pricing import legacy_offer
    from .walmart_publishing import batch, document, fresh_basis, latest_results, EDITABLE
    old=json.loads(doc['basis_json'])
    if not any(i.get('source') in ('Amazon', 'Amazon_CA') for i in old['items']):
        return doc
    current=prepared if prepared is not None else fresh_basis(catalog,db,batch(db,doc['batch_id']))
    fresh={i['listing_id']:i for i in current['items']}
    basis=copy.deepcopy(old)
    rows=json.loads(doc['rows_json']);statuses=latest_results(db,doc['batch_id'])
    grouped = {}
    for row in rows:
        grouped.setdefault(row['listing_id'], []).append(row)
    changes=[]
    for n,item in enumerate(old['items']):
        if item.get('source') not in ('Amazon', 'Amazon_CA'):
            continue
        revised=fresh[item['listing_id']]
        old_variants={v['platform_sku']:v for v in item['variants']}
        new_variants={v['platform_sku']:v for v in revised['variants']}
        for row in grouped.get(item['listing_id'], ()):
            if skus is not None and row['platform_sku'] not in skus:
                continue
            if statuses.get(row['platform_sku'],{}).get('status','unsubmitted') not in EDITABLE:
                continue
            previous=old_variants[row['platform_sku']];new=new_variants[row['platform_sku']]
            price=row['orderable'].get('price')
            # An explicit filling run recalculates its freshly captured SKU, including old manual prices.
            # Other rows retain deliberate overrides; submitted rows are never changed.
            automatic=row['platform_sku'] in refreshed_skus or not positive(price) or (positive(previous.get('price')) and Decimal(str(price))==Decimal(str(previous['price'])))
            before=copy.deepcopy(row['orderable'])
            prior_stock = row.get('target_stock')
            if new.get('web_stock') == '0' and (
                    row['platform_sku'] in refreshed_skus or previous.get('web_stock') != '0'):
                row['target_stock'] = 0
            if automatic:
                if positive(new.get('price')):
                    row['orderable']['price']=float(new['price'])
                elif not legacy_offer(new):
                    row['orderable'].pop('price',None)
            from .listing_prices import fill_msrp
            fill_msrp(row['orderable'])
            if before!=row['orderable'] or prior_stock != row.get('target_stock'):
                changes.append(dict(platform_sku=row['platform_sku'],before=before,after=row['orderable'],
                                    stock_before=prior_stock, stock_after=row.get('target_stock')))
        basis['items'][n]=revised
    if basis!=old or changes:
        from .source_prices import FULFILLMENT_QUOTE_KEYS
        pricing = {v['platform_sku']: {key: v.get(key) for key in FULFILLMENT_QUOTE_KEYS}
                   for i in basis['items'] if i.get('source') in ('Amazon', 'Amazon_CA')
                   for v in i['variants'] if skus is None or v['platform_sku'] in skus}
        db.execute('UPDATE walmart_listing_documents SET revision=revision+1,basis_json=?,rows_json=?,validation_json=?,updated_at=? WHERE batch_id=?',
                   (encoded(basis),encoded(rows),'{}',now(),doc['batch_id']))
        db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
                   (uuid.uuid4().hex,doc['batch_id'],actor_id,'prepare_source_prices',now(),encoded(dict(job_id=job_id,changes=changes,pricing=pricing))))
    return document(db,doc['batch_id'])


# 在 AI 文本生成之前取得本轮来源，记录采集结果并据此更新价格。
def collect_before_generation(catalog, job, report, progress, checked_context):
    if report.get('source_mode') in ('shared', 'fill'):
        from .listing_shared_collection import apply_sources
        return apply_sources(catalog,job,report,progress,checked_context)
    from .source_capture import collect_quote_page, save_capture
    from .images import fetch_amazon_page, HumanVerificationRequired
    from .walmart_publishing import document, latest_results, EDITABLE
    with catalog.connect() as db:
        stored,_=checked_context(db,job)
        basis=json.loads(stored['basis_json']);statuses=latest_results(db,job['batch_id'])
    targets=[(i,v) for i in basis['items'] if i.get('source') in ('Amazon', 'Amazon_CA') for v in i['variants']
             if statuses.get(v['platform_sku'],{}).get('status','unsubmitted') in EDITABLE
             and report['rows'].get(v['platform_sku'], {}).get('state') not in PROCESSED_GENERATION_STATES
             and not report['rows'].get(v['platform_sku'], {}).get('source_collection')]
    for index,(item,variant) in enumerate(targets):
        sku=variant['platform_sku'];asin=variant['asin']
        progress(sku,'collecting',f'后台采集报价 {index+1}/{len(targets)}：{variant["sku"]}')
        captured=None;method='generation_background'
        try:
            market=source_market(item['source'])
            html,quote,method=collect_quote_page(asin,fetch_amazon_page) if market=='US' else collect_quote_page(asin,fetch_amazon_page,market)
            from .listing_source_evidence import amazon_details
            facts=amazon_details(html,asin)
            progress(sku,'collecting',f'正在采集 {variant["sku"]} 的商品图片')
            from .source_images import collect_amazon_images
            quote['image_collection']=collect_amazon_images(catalog,item['listing_id'],variant['sku'],asin,html)
            captured=quote | {'listing_facts':facts}
            message=('后台报价采集完成' if quote['status']=='captured' else
                     '后台报价尚未完整核验；继续 AI 填充，售价可人工核对')
            outcome=dict(state=quote['status'],message=message,asin=asin,facts=facts,method=method,image_collection=quote['image_collection'])
            from .source_prices import FULFILLMENT_QUOTE_KEYS
            outcome.update({key: quote[key] for key in FULFILLMENT_QUOTE_KEYS if key in quote})
            if quote.get('wraith_test'):
                outcome['wraith_test'] = quote['wraith_test']
                outcome['message'] += '；' + quote['wraith_test']['message']
        except HumanVerificationRequired as exc:
            outcome=dict(state='verification_required',message=str(exc)+'；继续 AI 填充，售价可人工核对',asin=asin)
            if getattr(exc, 'wraith_test', None):
                outcome['wraith_test'] = exc.wraith_test
        except (ValueError, OSError, ListingAIError) as exc:
            outcome=dict(state='failed',message='后台报价采集失败，继续 AI 填充；'+str(exc)[:200],asin=asin)
        if captured is None:
            # Record this failed attempt so an old successful quote cannot masquerade as fresh.
            captured=dict(status='verification_required', asin=asin, issues=[outcome['message']])
        with catalog.connect() as db:
            write_lock(db);stored,_=checked_context(db,job)
            if captured is not None and (captured.get('status') in ('captured','partial','verification_required','browser_required') or (captured.get('image_collection') or {}).get('images')):
                save_capture(catalog,db,item['listing_id'],variant.get('capture_sku') or None,asin,captured,
                             job.get('actor_id'),product_url(asin,market),'wraith_background' if method=='wraith_background' else 'generation_background')
                stored=refresh_amazon(catalog,db,stored,job.get('actor_id'),job['id'],{sku})
                job['revision']=stored['revision']
            if outcome.get('image_collection'):
                report['rows'][sku]['image_collection']=outcome['image_collection']
            report['rows'][sku]['source_collection']=outcome
            db.execute('UPDATE listing_generation_jobs SET revision=?,report_json=?,updated_at=? WHERE id=?',
                       (job['revision'],encoded(report),int(time.time()),job['id']))
    with catalog.connect() as db:
        stored,_=checked_context(db,job)
        return stored

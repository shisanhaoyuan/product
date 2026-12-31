# 草稿、提交尝试和平台结果各自持久化。
# 发出平台请求前先记录发送状态，以便超时后核对是否已受理。
"""Versioned listing documents and durable, store-scoped Marketplace submissions.

The transaction commits a 'sending' record BEFORE the external POST. A crash or
ambiguous response is never treated as a failed request that can be resent.
"""
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
import uuid
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .listing_content import normalize as normalize_content
from .listing_numbers import normalize_numbers
from .listing_prices import suggested_msrp
from .listing_submit_queue import poll_lock
from .product_store_history import histories
from . import platform_sku, listing_oss
from .listing_titles import source_title, source_brands, listing_brands, normalize_copy_brand, brand_errors, BRAND_POLICY
from .blacklist import active_entries, matches
from .credential_vault import VaultError
from .database import write_lock, is_postgres, read_snapshot, retry_transaction
from .object_storage import StorageError
from .prelisting import editor_response, build_preview, encoded, fingerprint, preview_identities, stored_plan
from .projection import category
from .walmart_accounts import account, now, store
from .walmart_client import WalmartError
from .walmart_publication import lookup_publication, normalize_saved_result, publication_errors
from .walmart_publishing_client import InventoryWriteRateLimited
from .walmart_markets import market_of, require_sources, spec_version, session as market_session, header as market_header
from .walmart_listing_schema import (LABELS, feed_item, identifier_errors,
    IMAGE_SUFFIXES, image_signature, listing_media_origin, normalize_spec, schema_errors, sections, taxonomy_options, upstream_reason)

ACTIVE = {'sending', 'unknown', 'processing'}
RETRYABLE = {'failed'}
EDITABLE = {'unsubmitted', 'failed', 'rejected', 'unpublished'}
# The feed uses its own frozen rows. Draft edits never authorize a second submission.
DRAFT_EDITABLE = EDITABLE | ACTIVE | {'queued', 'ingested', 'stock_pending'}


# 初始化刊登草稿、提交尝试、结果及公网图片关联的持久化结构。
def initialize(db):
    statements = [
        '''CREATE TABLE IF NOT EXISTS walmart_listing_documents(
            batch_id TEXT PRIMARY KEY REFERENCES prelisting_batches(id), revision INTEGER NOT NULL,
            version TEXT NOT NULL, rows_json TEXT NOT NULL,basis_json TEXT NOT NULL,
            validation_json TEXT NOT NULL,updated_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS walmart_listing_metadata(
            store_id INTEGER NOT NULL REFERENCES listing_stores(id), partner_id TEXT NOT NULL,
            kind TEXT NOT NULL,version TEXT NOT NULL,product_type TEXT NOT NULL,
            data_json TEXT NOT NULL,fetched_at BIGINT NOT NULL,
            PRIMARY KEY(store_id,partner_id,kind,version,product_type))''',
        '''CREATE TABLE IF NOT EXISTS walmart_listing_attempts(
            id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES prelisting_batches(id),
            store_id INTEGER NOT NULL REFERENCES listing_stores(id),partner_id TEXT NOT NULL,
            binding_revision INTEGER NOT NULL,document_revision INTEGER NOT NULL,
            request_key TEXT NOT NULL UNIQUE,request_hash TEXT NOT NULL,
            state TEXT NOT NULL,feed_id TEXT NOT NULL,payload_json TEXT NOT NULL,
            rows_json TEXT NOT NULL,results_json TEXT NOT NULL,message TEXT NOT NULL,
            created_at TEXT NOT NULL,updated_at TEXT NOT NULL)''',
        '''CREATE UNIQUE INDEX IF NOT EXISTS walmart_listing_feed
            ON walmart_listing_attempts(store_id,feed_id) WHERE feed_id<>'' ''',
        '''CREATE INDEX IF NOT EXISTS walmart_attempt_batch_latest
            ON walmart_listing_attempts(batch_id,created_at DESC,id DESC)''',
        '''CREATE TABLE IF NOT EXISTS walmart_submit_queue(
            attempt_id TEXT PRIMARY KEY REFERENCES walmart_listing_attempts(id),position BIGINT NOT NULL UNIQUE,
            actor_id INTEGER,blocked_until BIGINT NOT NULL)''',
        'CREATE INDEX IF NOT EXISTS walmart_submit_cooldown ON walmart_submit_queue(blocked_until)',
        "CREATE INDEX IF NOT EXISTS walmart_submit_waiting ON walmart_listing_attempts(id) WHERE state='queued'",
        '''CREATE TABLE IF NOT EXISTS walmart_listing_claims(
            store_id INTEGER NOT NULL REFERENCES listing_stores(id),platform_sku TEXT NOT NULL,
            batch_id TEXT NOT NULL REFERENCES prelisting_batches(id),
            attempt_id TEXT NOT NULL REFERENCES walmart_listing_attempts(id),
            PRIMARY KEY(store_id,platform_sku))''',
        '''CREATE TABLE IF NOT EXISTS walmart_initial_inventory(
            store_id INTEGER NOT NULL REFERENCES listing_stores(id),partner_id TEXT NOT NULL,
            platform_sku TEXT NOT NULL,attempt_id TEXT NOT NULL REFERENCES walmart_listing_attempts(id),
            target INTEGER NOT NULL,state TEXT NOT NULL,
            PRIMARY KEY(store_id,partner_id,platform_sku))''',
        '''CREATE TABLE IF NOT EXISTS walmart_listing_events(
            id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES prelisting_batches(id),
            actor_id INTEGER,action TEXT NOT NULL,at TEXT NOT NULL,details_json TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS walmart_listing_polls(
            attempt_id TEXT PRIMARY KEY REFERENCES walmart_listing_attempts(id),
            token TEXT NOT NULL,started_at BIGINT NOT NULL)''',
    ]
    for sql in statements:
        db.execute(sql)
    from .listing_submit_queue import initialize_positions
    initialize_positions(db)
    listing_oss.initialize(db)
    db.execute('INSERT INTO migrations VALUES(16) ON CONFLICT DO NOTHING')


# 刊登请求的公共模型，拒绝未声明字段。
class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


# 该平台 SKU 使用的商品标识码模式及对应值。
class Identification(Input):
    mode: Literal['identifier', 'exemption'] = 'identifier'
    type: Literal['GTIN', 'UPC', 'EAN', 'ISBN'] = 'EAN'
    value: str = Field(default='', max_length=14)
    submission_id: str = Field(default='', max_length=150)


# 保存一条刊登草稿所需的父子身份、商品类型、编码及各规格区段。
class ListingRow(Input):
    platform_sku: str = Field(min_length=1, max_length=50)
    listing_id: str = Field(min_length=1, max_length=100)
    source_sku: str = Field(min_length=1, max_length=200)
    product_type: str = Field(default='', max_length=300)
    fulfillment_center_id: str = Field(default='',max_length=100)
    variant_manual: bool = Field(default=False, strict=True)
    variant_reviewed_fields: list[str] = Field(default_factory=list, max_length=100)
    variant_values: dict[str, Any] = Field(default_factory=dict)
    target_stock: int | None = Field(default=None, ge=0, le=999999999, strict=True)
    ca_lag_days: int | None = Field(default=None, ge=0, le=99, strict=True)
    identification: Identification
    visible: dict[str, Any]
    orderable: dict[str, Any]
    extra: dict[str, Any] = Field(default_factory=dict)

    # 校验草稿行中的嵌套字段可安全序列化，并符合输入边界。
    @model_validator(mode='after')
    def safe_json(self):
        # 递归验证输入的嵌套 JSON 成员，限制非法结构进入刊登文档。
        def check(value,depth=0):
            if depth>15:
                raise ValueError('属性嵌套过深')
            if isinstance(value,float) and not math.isfinite(value):
                raise ValueError('金额和属性数值必须为有限数值')
            if isinstance(value,dict):
                if len(value)>1000:
                    raise ValueError('属性数量过多')
                for key,child in value.items():
                    if len(key)>300:
                        raise ValueError('属性名过长')
                    check(child,depth+1)
            elif isinstance(value,list):
                if len(value)>10000:
                    raise ValueError('属性项目过多')
                for child in value:check(child,depth+1)
        for value in (self.visible,self.orderable,self.extra):check(value)
        return self


class AmazonCost(Input):
    original_price: Decimal = Field(gt=0, le=10000000, decimal_places=2)
    shipping_fee: Decimal = Field(ge=0, le=10000000, decimal_places=2)


# 将一组草稿行按客户端所见修订号和规格版本保存。
class Save(Input):
    partial: bool = False
    revision: int = Field(ge=1)
    version: str = Field(min_length=1, max_length=80, pattern=r'^[0-9]+\.[A-Za-z0-9_.-]+$')
    rows: list[ListingRow] = Field(min_length=1, max_length=1000)
    amazon_costs: dict[str, AmazonCost] = Field(default_factory=dict, max_length=1000)


# 要求写入或校验操作针对员工当前所见的草稿版本。
class Revision(Input):
    revision: int = Field(ge=1)


class DraftStock(Revision):
    skus: list[str] = Field(min_length=1, max_length=1000)
    quantity: int = Field(ge=0, le=999999999, strict=True)


class RemoveSku(Revision):
    platform_sku: str = Field(min_length=1, max_length=50)


class RemoveSkus(Revision):
    skus: list[str] = Field(min_length=1, max_length=1000)


class KeepaFill(Revision):
    skus: list[str] = Field(min_length=1, max_length=5)


class FillMissingStock(Revision):
    """将运营指定的数量应用于本次校验中缺少目标库存的可编辑行。"""
    validation_id: str = Field(min_length=32, max_length=64)
    quantity: int = Field(ge=0, le=999999999, strict=True)


# 在指定草稿修订上校验所选平台 SKU。
class ValidationSelection(Revision):
    skus: list[str] | None = Field(default=None, min_length=1, max_length=1000)
    take_over_waiting_repair: bool = False
    # 审核页显式重试可沿用原资料；历史失败不作为本次校验的修改要求。
    retry_unchanged: bool = False


# 针对一个平台 SKU 确认来源价格，可提交人工查到的原价。
class PriceReview(Revision):
    platform_sku: str = Field(min_length=1, max_length=50)
    original_price: Decimal | None = Field(default=None, gt=0, le=10000000, decimal_places=2)


# 把指定修订、校验凭据、选中 SKU 和幂等键绑定为一次真实提交请求。
class Submit(Revision):
    validation_id: str = Field(min_length=32, max_length=64)
    request_key: uuid.UUID
    retry_attempt_id: str | None = Field(default=None, min_length=1, max_length=64)
    retry_attempts: dict[str, str] | None = Field(default=None, max_length=1000)
    skus: list[str] = Field(min_length=1, max_length=1000)
    confirm_store_id: int = Field(gt=0)
    confirm_partner_id: str = Field(min_length=1, max_length=300)

    # 检查选中 SKU 的唯一性，拒绝重复成员。
    @model_validator(mode='after')
    def unique(self):
        if self.retry_attempt_id and len(self.skus) != 1:
            raise ValueError('审核页重试每次仅可提交当前 SKU')
        if self.retry_attempts is not None and (self.retry_attempt_id or set(self.retry_attempts) != set(self.skus)):
            raise ValueError('批量重试须逐项提供所选 SKU 的原审核记录')
        # 单件重试使用 retry_attempt_id；批量重试使用逐 SKU 映射，允许多条商品。
        # 原记录是否仍为最新、属于本店本批且可重试，由提交事务逐项核对。
        if len(set(self.skus)) != len(self.skus):
            raise ValueError('不能重复提交同一 SKU')
        return self


# 将人工确认的远端 feed ID 关联到原来结果不确定的提交尝试。
class Reconcile(Input):
    feed_id: str = Field(min_length=1, max_length=300, pattern=r'^[!-~]+$')


# 为当前批次的操作写入审计，包括操作人及必要上下文。
def event(db, bid, request, action, details=None):
    db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
               (uuid.uuid4().hex, bid, getattr(request.state, 'user', {}).get('id'), action, now(), encoded(details or {})))


# 检查请求的管理权限，限制能触发平台写入的身份。
def admin(request):
    return None


# 按批次 ID 取回可用于刊登的批次并核对当前状态。
def batch(db, bid, *, status_only=False):
    fields = 'status' if status_only else '*'
    row = db.execute(f'SELECT {fields} FROM prelisting_batches WHERE id=?', (bid,)).fetchone()
    if not row:
        raise HTTPException(404, '预上架批次不存在')
    if row['status'] == 'cancelled':
        raise HTTPException(409, '批次已取消，不能编辑或提交')
    return dict(row)


# 取得店铺授权和凭据，必要时对照预期合作方确认绑定未变。
def binding(db, store_id, expected_partner=None, *, include_spec=True):
    target = dict(store(db, store_id))
    row = account(db, store_id)
    if not row or not row['encrypted_credentials'] or row['status'] != 'verified':
        raise HTTPException(409, '请先绑定并验证目标沃尔玛店铺')
    if expected_partner and row['partner_id'] != expected_partner:
        raise HTTPException(409, '当前绑定店铺与原提交店铺不同，已阻止查询或写入')
    bound = dict(row)
    if include_spec and market_of(bound) == 'CA':
        bound['_ca_bundle'] = cache_value(db, bound, 'ca_bundle')
    return target, bound


# 读取当前批次的刊登文档，供保存与校验共用。
def document(db, bid):
    row = db.execute('SELECT * FROM live_listing_documents WHERE batch_id=?', (bid,)).fetchone()
    if not row:
        raise HTTPException(409, '请先点击“填写上架资料”准备资料')
    return dict(row)


# 比较草稿版本与请求版本，拒绝并发编辑产生的过期写入。
def revision_check(doc, revision):
    if doc['revision'] != revision:
        raise HTTPException(409, '上架资料已被其他操作修改，请刷新后重试')


# 汇总本批各平台 SKU 最近一次提交结果。
def latest_results(db, bid, *, originals=None):
    result = {}
    for attempt in db.execute('SELECT id,rows_json,results_json FROM walmart_listing_attempts WHERE batch_id=? ORDER BY created_at,id', (bid,)):
        outcomes=json.loads(attempt['results_json'])
        for row in json.loads(attempt['rows_json']):
            if originals is not None:
                originals[row['platform_sku']] = row
            result[row['platform_sku']] = normalize_saved_result(outcomes.get(row['platform_sku'],
                dict(status='unknown', message='提交结果未确认，请查询原批次', errors=[]))) | {'attempt_id': attempt['id']}
    return result


# 将内部提交记录整理为对外可展示的尝试状态和逐项结果。
def public_attempt(row):
    return {k: row[k] for k in ('id','store_id','partner_id','binding_revision','document_revision',
                                'state','feed_id','message','created_at','updated_at')} | {
        'results': {sku: normalize_saved_result(r) for sku, r in json.loads(row['results_json']).items()}, 'skus': [r['platform_sku'] for r in json.loads(row['rows_json'])]}


# 从来源资料的不同类目字段汇总候选线索。
def source_category_hints(source):
    """Carry actual source labels, never treat a supplier category code as Walmart's."""
    fields = source.get('fields') or {}
    detail = ((source.get('source_facts') or {}).get('giga') or {}).get('detail') or {}
    values = [category(source), fields.get('dc_productType')]
    if source.get('source') in ('GigaB2B', 'GigaB2B_CA'):
        values.extend([detail.get('category'), detail.get('categoryPath')])
    return list(dict.fromkeys(v.strip() for v in values if isinstance(v, str) and v.strip()))


def missing_stock_rows(rows, report, latest):
    """按目标库存字段的正式校验错误筛选，每个 SKU 最多一次，保留已有手填值（包括零）。"""
    eligible = []
    for row in rows:
        sku = row['platform_sku']
        if row.get('target_stock') is not None or latest.get(sku, {}).get('status', 'unsubmitted') not in EDITABLE:
            continue
        result = report.get('rows', {}).get(sku, {})
        if not result.get('diagnostic_only') and any(e.get('path') == 'target_stock' for e in result.get('errors', [])):
            eligible.append(row)
    return eligible


# 将持久化草稿、校验、来源及平台结果整理为完整编辑器响应。
def public_document(db, bid, *, retry_validation_id=None, preview=None):
    row = db.execute('SELECT * FROM live_listing_documents WHERE batch_id=?', (bid,)).fetchone()
    if not row:
        return None
    p = preview if preview is not None else json.loads(db.execute('SELECT preview_json FROM prelisting_batches WHERE id=?', (bid,)).fetchone()[0])
    from .listing_legacy_status import current_report_hints
    report=json.loads(row['validation_json'])
    validation=current_report_hints(report)
    cached_specs={}
    requirements={}
    account=spec_account(db,p['store']['id'])
    from .listing_prerequisites import validation_problem
    retry_skus = report.get('checked_skus') if retry_validation_id and retry_validation_id == report.get('id') else None
    validation={k:v for k,v in validation.items() if k not in ('payloads','schema_digests','feed_headers','source_versions','feedback_by_sku')}
    rows=json.loads(row['rows_json'])
    basis = json.loads(row['basis_json'])
    from .listing_variants import context, synchronize
    families = context(db,rows,basis,row['version'],account=account)
    if account:
        from .listing_generation import required_keys
        for pt in {r['product_type'] for r in rows if r['product_type']}:
            schema=families['schemas'].get(pt)
            if schema:
                cached_specs[pt]=dict(sections=sections(schema,pt),digest=fingerprint(schema),labels=LABELS)
        for entry in rows:
            cached=cached_specs.get(entry['product_type'])
            if cached:
                requirements[entry['platform_sku']]={section:sorted(required_keys(shape,entry.get(section,{})))
                    for section,shape in cached['sections'].items() if section in ('visible','orderable')}
    from .amazon_pricing import display_shipping, display_legacy_offers
    display_shipping(db, basis)
    # Older documents lack this hint. Resolve only their own source listing;
    # the browser still checks against the current store's actual taxonomy.
    store_history=histories(db,[i['listing_id'] for i in basis['items']])
    for item in basis['items']:
        display_legacy_offers(item)
        item['store_history']=store_history[item['listing_id']]
        if 'category' not in item or 'category_hints' not in item:
            data = families['sources'].get(item['listing_id']) or {}
            item.setdefault('category', category(data))
            item['category_hints'] = source_category_hints(data)
    attempts=[]
    latest={}
    for a in db.execute("""SELECT a.id,a.store_id,a.partner_id,a.binding_revision,a.document_revision,
        a.state,a.feed_id,a.message,a.created_at,a.updated_at,a.rows_json,a.results_json,
        t.state AS polling_state,t.next_at,t.tries,t.last_error
        FROM walmart_listing_attempts a LEFT JOIN listing_result_tasks t ON t.attempt_id=a.id
        WHERE a.batch_id=? ORDER BY a.created_at DESC,a.id DESC""",(bid,)):
        public=public_attempt(a)
        public['polling']=(dict(state=a['polling_state'],next_at=a['next_at'],tries=a['tries'],last_error=a['last_error'])
                           if a['polling_state'] else None)
        attempts.append(public)
        for sku in public['skus']:
            if sku not in latest:
                outcome=public['results'].get(sku,dict(status='unknown',message='提交结果未确认，请查询原批次',errors=[]))
                latest[sku]=outcome | {'attempt_id':a['id']}
    from .listing_prerequisites import changed_feedback, mark_changed_feedback
    changed = changed_feedback(report, latest) if report.get('id') else set()
    validation['current']=not validation_problem(db,dict(row),account,report,retry_skus=retry_skus,changed=changed)
    mark_changed_feedback(validation, changed)
    pool=dict(db.execute("SELECT count(*) AS total,COALESCE(sum(CASE WHEN source_sku='' AND (brand='' OR brand=?) THEN 1 ELSE 0 END),0) AS available FROM listing_real_identifiers",(p['brand'],)).fetchone())
    from .listing_price_review import reviews
    groups=synchronize(db,rows,basis,row['version'],latest,prepared=families)
    # 旧报告可能把未选中的来源规格也算进变体组。仅清理已失效的分组提示，不能据此放行。
    grouped = {sku for group in groups for sku in group['skus']}
    for sku, result in validation.get('rows', {}).items():
        if sku not in grouped and any(e.get('code') == 'variant_group' for e in result.get('errors', [])):
            result['errors'] = [e for e in result['errors'] if e.get('code') != 'variant_group']
            result.update(valid=False, diagnostic_only=True)
    if validation['current']:
        validation['missing_stock_count'] = len(missing_stock_rows(rows, validation, latest))
    ca_bundle=cache_value(db,account,'ca_bundle') if market_of(account)=='CA' else None
    if market_of(account)=='CA':
        for entry in rows:
            if latest.get(entry['platform_sku'], {}).get('status','unsubmitted') in EDITABLE:
                entry.setdefault('ca_lag_days', 1)
    ca_info=({'version':ca_bundle['version'],'product_types':len(ca_bundle['specs']),
              'source':ca_bundle.get('source',{'kind':'store_import'})} if ca_bundle else None)
    return dict(revision=row['revision'], version=row['version'], rows=rows,
                creation_changes=p.get('creation_changes'),
                creation_changed_ids=[i['listing_id'] for i in p['items'] if i.get('creation_changed')],
                stock_binding=dict(partner=account['partner_id'],revision=account['revision']) if account else None,
                marketplace=market_of(account), currency='CAD' if market_of(account)=='CA' else 'USD',
                canada_specs_ready=bool(ca_bundle) if market_of(account)=='CA' else True,
                canada_specification=ca_info,
                variant_groups=groups,
                source_price_reviews=reviews(db,row),
                basis=basis, validation=validation, labels=LABELS,
                store=p['store'], brand=p['brand'], specs=cached_specs, requirements=requirements, updated_at=row['updated_at'], results=latest,
                attempts=attempts,identifier_pool=pool)


def compact_editor_document(draft):
    """Trim only the outgoing display copy, after all draft rules have run."""
    if draft is None:
        return
    draft['source_details_deferred'] = True
    basis = draft['basis']
    basis.pop('preview_baseline', None)
    for item in basis['items']:
        item.pop('source_digest', None)
        item.pop('price_review_digest', None)
        for variant in item['variants']:
            variant.pop('source_facts', None)
            content = variant.get('content')
            if content:
                variant['content'] = {
                    'copy': {'title': (content.get('copy') or {}).get('title')},
                    'images': (content.get('images') or [])[:1],
                    'source_url': content.get('source_url'),
                    'seller': content.get('seller'),
                }
    # The editor already has the same label dictionary at document level.
    for spec in draft['specs'].values():
        spec.pop('labels', None)


# 刷新来源前后比较商品、变体和平台 SKU 的组合。
# 身份变化要求重新建批，避免把旧草稿绑定到新子项。
# 重建最新预览并核对来源及变体身份，只有身份对应不变才允许刷新。
def fresh_basis(catalog, db, record):
    old = json.loads(record['preview_json'])
    prepared, selected = build_preview(catalog, db, stored_plan(record['settings_json']),
                                       exclude_batch=record['id'], frozen=old)
    if (preview_identities(old) != preview_identities(prepared)
            or any(not v.get('platform_sku') for i in prepared['items'] for v in i['variants'])):
        raise HTTPException(409, '来源 SKU、平台 SKU 或变体对应关系已改变，请核查后重新创建批次')
    sources = {row['id']: row['data_json'] for row in selected}
    for item in prepared['items']:
        source=json.loads(sources[item['listing_id']])
        item['source_brands'] = source_brands(source)
        item['category'] = category(source)
        item['category_hints'] = source_category_hints(source)
        for v in item['variants']:
            if not v.get('content') and not source.get('variants') and v['sku']==source['sku']:
                v['content']={k:source.get(k) for k in ('copy','images','ean','product_id_type','seller','source_url')}
                v['content']['attributes'] = source.get('fields') or {}
    return prepared


# 把冻结的预览转换为按平台 SKU 独立的默认草稿行。
def default_rows(preview):
    from .listing_stock import default_target_stock
    from .walmart_canada import DEFAULT_NODE
    result = []
    for item in preview['items']:
        for v in item['variants']:
            c = v.get('content') or {}
            copy_data = c.get('copy') or {}
            images = c.get('images') or []
            code = str(c.get('ean') or '')
            code_type = ('UPC' if len(code) == 12 else 'EAN' if len(code) == 13
                         else c.get('product_id_type') or 'GTIN') if code else 'EAN'
            if code_type not in ('UPC','GTIN','EAN','ISBN'):
                code_type = 'GTIN' if code else 'EAN'
            allocated=v.get('assigned_identifier')
            if allocated is not None:
                code,code_type=allocated.get('value',''),allocated.get('type','EAN')
            orderable = {}
            if v.get('price') is not None:
                orderable['price'] = float(v['price'])
                from .listing_prices import fill_msrp
                fill_msrp(orderable)
            visible = dict(productName=source_title(copy_data,preview['brand'],item.get('source_brands',[])), brand=preview['brand'],
                           shortDescription=copy_data.get('description') or '', keyFeatures=copy_data.get('features') or [],
                           mainImageUrl=images[0] if images else '')
            from .listing_generation import DEFAULT_WEIGHT_LB, actual_measurement
            pounds, _ = actual_measurement('ShippingWeight', {'type': 'number'}, {
                'content.attributes': c.get('attributes'), 'content.copy': copy_data})
            if pounds is None:
                pounds = DEFAULT_WEIGHT_LB
            visible['assembledProductWeight'] = {'measure': pounds, 'unit': 'lb'}
            orderable['ShippingWeight'] = (dict(visible['assembledProductWeight'])
                if preview.get('store', {}).get('marketplace') == 'CA' else pounds)
            if len(images) > 1:
                visible['productSecondaryImageURL'] = images[1:]
            from .listing_content import image_policy
            image_policy(visible, default_selection=True)
            normalize_content(visible)
            normalize_copy_brand(visible, preview['brand'], item.get('source_brands', []))
            result.append(dict(platform_sku=v['platform_sku'], listing_id=item['listing_id'],source_sku=v['sku'],
                product_type='',fulfillment_center_id=DEFAULT_NODE if preview.get('store',{}).get('marketplace')=='CA' else '', identification=dict(mode='identifier',type=code_type,value=code,submission_id=''),
                visible=visible,orderable=orderable,extra={}))
            target_stock = default_target_stock(v, item.get('source'))
            if preview.get('store',{}).get('marketplace') == 'CA':
                result[-1]['ca_lag_days'] = 1
            if target_stock is not None:
                result[-1]['target_stock'] = target_stock
    if len(result) > 1000:
        raise HTTPException(422, '正式上架每批最多 1000 个 SKU，请拆分批次')
    return result


def ensure_document(catalog, db, record):
    """Create the editable draft from the catalog once, inside the caller's write transaction."""
    bid = record['id']
    if db.execute('SELECT 1 FROM walmart_listing_documents WHERE batch_id=?', (bid,)).fetchone():
        return False
    basis = fresh_basis(catalog, db, record)
    db.execute('INSERT INTO walmart_listing_documents VALUES(?,?,?,?,?,?,?)',
               (bid, 1, spec_version(db, basis['store']['id']), encoded(default_rows(basis)), encoded(basis), '{}', now()))
    return True


def spec_account(db, store_id):
    """只在本次读取内复用同一店铺的加拿大整包规格，避免每个类目重复解码。"""
    account = db.execute('SELECT * FROM walmart_accounts WHERE store_id=?',(store_id,)).fetchone()
    if market_of(account) == 'CA':
        return dict(account, _snapshot_specs=cache_value(db, account, 'ca_bundle'))
    return account


# 按店铺绑定、规格版本、类型和有效期读取缓存，兼容加拿大本地规格。
def cache_value(db, binding_row, kind, version='', pt='', age=None):
    if kind == 'ca_bundle' and isinstance(binding_row, dict) and '_snapshot_specs' in binding_row:
        return binding_row['_snapshot_specs']
    if kind == 'nodes' and market_of(binding_row) == 'CA':
        from .walmart_canada import default_nodes
        return normalize_nodes(default_nodes())
    if market_of(binding_row)=='CA' and kind in ('spec','taxonomy'):
        bundle=cache_value(db,binding_row,'ca_bundle') or {}
        if kind=='spec':
            return bundle.get('specs',{}).get(pt) if bundle.get('version')==version else None
        if bundle:
            from .walmart_canada import taxonomy
            return taxonomy_options(taxonomy(bundle))
    r = db.execute('''SELECT * FROM walmart_listing_metadata WHERE store_id=? AND partner_id=?
        AND kind=? AND version=? AND product_type=?''', (binding_row['store_id'],binding_row['partner_id'],kind,version,pt)).fetchone()
    if r and (age is None or kind=='ca_bundle' or r['fetched_at'] > time.time()-age):
        return json.loads(r['data_json'])
    if kind=='ca_bundle' and market_of(binding_row)=='CA':
        from .walmart_canada import official_bundle
        return official_bundle()
    return None


# 将取得的平台元数据按绑定及类型更新缓存。
def cache_put(db, account_row, kind, value, version='', pt=''):
    db.execute('''INSERT INTO walmart_listing_metadata VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(store_id,partner_id,kind,version,product_type)
        DO UPDATE SET data_json=excluded.data_json,fetched_at=excluded.fetched_at''',
        (account_row['store_id'],account_row['partner_id'],kind,version,pt,encoded(value),int(time.time())))


# 把发货节点接口的不同结构整理为统一候选。
def normalize_nodes(raw):
    if not isinstance(raw,list):
        raise WalmartError('沃尔玛发货仓响应格式异常')
    return [dict(id=str(n['shipNode']),name=n.get('shipNodeName') or str(n['shipNode']),type=n.get('nodeType',''))
            for n in raw if isinstance(n,dict) and n.get('status')=='ACTIVE' and n.get('shipNode')]


def source_identities(sources):
    """只核对所选商品身份。巡价、库存和文案更新不改变已保存的草稿。"""
    return {(lid, source.get('source'), child.get('sku'), (child.get('asin') or '').strip().upper())
            for lid, source in sources.items() for child in source.get('variants') or [source]}


def matches_source(identities, item, variant):
    return (item['listing_id'], item['source'], variant['sku'],
            (variant.get('asin') or '').strip().upper()) in identities


# 汇总该子项来源身份、价格和库存等准备问题，供行级校验显示。
def source_issues(item, variant, price_verified=False, target_stock=None, target_price=None):
    # Presentation gaps can be filled in this document. Core evidence cannot be overridden here.
    ignored = ('缺少标题，', '缺少描述，', '缺少卖点，', '缺少商品图片，', '缺少UPC / GTIN', '来源类目缺失，')
    # This flag describes an imported ERP snapshot, not the current Walmart
    # draft. check_rows validates this draft's actual required fields instead.
    # 这两项是来源档案的历史状态，不是当前沃尔玛草稿字段缺失。
    from .listing_legacy_status import LEGACY_SOURCE_FLAGS
    errors = [e for e in item['errors'] if e not in LEGACY_SOURCE_FLAGS and not e.startswith(ignored)]
    from .amazon_pricing import invalid_reference, legacy_offer, LEGACY_OFFER_ERROR
    from .source_prices import valid_price
    if item.get('source') in ('Amazon', 'Amazon_CA') and invalid_reference(
            variant.get('original'), variant.get('source_price')):
        errors.append('来源划线价低于商品售价，请刷新来源价格库存并重新校验')
    from .listing_price_review import eligible, MISSING
    # Each row owns its source-price warning; another SKU's acknowledgement cannot clear it.
    other_skus = tuple(f"{v['sku']}：" for v in item.get('variants', []) if v.get('sku') != variant.get('sku'))
    errors = [e for e in errors if not other_skus or not e.startswith(other_skus)]
    if target_stock is not None:
        errors = [e for e in errors if not (
            e.startswith(('Seller 可售库存缺失或异常', 'Seller 可售库存为 ', '赛盈可用库存为 ', '赛盈库存缺失'))
            or '：库存缺失或不符合 0 / 10 规则' in e)]
    verified = price_verified and eligible(item,variant)
    if verified:
        errors = [e for e in errors if e != f"{variant['sku']}：{MISSING}"]
    from .amazon_pricing import unknown_shipper
    amazon = item.get('source') in ('Amazon', 'Amazon_CA')
    if amazon:
        errors = [e for e in errors if not unknown_shipper(e.removeprefix(f"{variant['sku']}："))]
    if amazon and (legacy_offer(variant) or unknown_shipper(variant.get('error') or variant.get('price_reason'))):
        errors = [e for e in errors if e != f"{variant['sku']}：{LEGACY_OFFER_ERROR}"]
        if not valid_price(target_price):
            errors.append('请填写有效的上架价，或重新采集报价后自动计价')
    elif variant.get('price') is None and not verified:
        errors.append('缺少已核验的来源售价，不能提交')
    if target_stock is None and str(variant.get('stock')) != '10':
        errors.append('当前无可上架库存或库存未核验，请先更新来源库存')
    return list(dict.fromkeys(errors))


# 核对指定商品类目及品牌所用的豁免是否已得到平台批准。
def approved_exemption(session, row, category_name, submission_id):
    approval=session.exemptions(row['product_type'],str(row['visible'].get('brand','')),submission_id)
    expected=dict(productType=row['product_type'],brand=row['visible'].get('brand',''),
                  submissionId=submission_id,exemptionStatus='APPROVED',category=category_name)
    return any(all(str(a.get(k,'')).strip().casefold()==str(v).strip().casefold() for k,v in expected.items())
               for a in approval.get('gtinExemptions',[]) if isinstance(a,dict))


# 历史平台报错需与当前行和已复检的图片对应，再决定是否仍阻止本次提交。
# 将历史拒绝原因与当前行及图片复检证据对照，确定仍有效的问题。
def feedback_errors(db,row,spec,image_rechecks,original,result):
    """Keep unresolved ingestion/publication feedback tied to the submitted SKU."""
    from .walmart_listing_schema import primary_image_error
    sku=row['platform_sku']
    if original is not None:
        if not (result.get('status')=='unpublished' or
                (result.get('status')=='failed' and result.get('ingestion_status')=='DATA_ERROR')):
            return []
        issues=[]
        from .listing_media_diagnostics import download_feedback_scope, recovery_context
        proof=(image_rechecks or {}).get(sku,{})
        context,_=recovery_context(db,row,result) if proof else ('',[])
        proof_current=bool(proof) and proof.get('context')==context
        for error in result.get('errors',[]):
            if download_feedback_scope(error) and proof_current:
                if proof.get('ok'):
                    continue  # Transport recovered; retain historical failure in attempts only.
                issues.extend(dict(path=c['path'],message=('主图' if c['path']=='visible.mainImageUrl' else '附图')+'重新检查失败：'+c['message'])
                              for c in proof.get('checks',[]) if not c['ok'])
                continue
            text=error.get('original','');matched=[]
            for section,shape in sections(spec,row['product_type']).items():
                if section not in ('visible','orderable'):
                    continue
                for key in shape.get('properties',{}):
                    if (re.search(r'(?<![a-zA-Z0-9_])'+re.escape(key)+r'(?![a-zA-Z0-9_])',text,re.I)
                            or section=='visible' and key=='mainImageUrl' and primary_image_error(text)):
                        matched.append((section,key))
            for section,key in matched:
                if original.get(section,{}).get(key)==row[section].get(key):
                    issues.append(dict(path=section+'.'+key,message='平台处理反馈：'+error['message']+'；'+text[:400]))
            # 平台明确要求原样重发的系统故障没有待改字段；同一回执中的其他错误仍逐条校验。
            if (not matched and re.fullmatch(r'EXT_SYSTEM_ERROR_[0-9]+', (error.get('code') or '').strip())
                    and 'resubmit' in text.lower()):
                continue
            if not matched and all(row[k]==original.get(k) for k in ('visible','orderable','product_type','identification','extra')):
                issues.append(dict(path='',message='平台退回原因尚未处理：'+error['message']))
        return list({(i['path'],i['message']):i for i in issues}.values())
    return []


# 对选中 SKU 运行正式规格及业务校验，返回逐行结果与可定位的错误。
def check_rows(db, doc, session, binding_row, skus=None, *, preview=False, image_rechecks=None, retry_unchanged=False,
               exemption_checks=None, progress=None):
    basis = json.loads(doc['basis_json'])
    by_sku = {v['platform_sku']: (i,v) for i in basis['items'] for v in i['variants']}
    results, payloads, schema_digests, headers = {}, {}, {}, {}
    image_rechecks=image_rechecks if image_rechecks is not None else json.loads(doc['validation_json']).get('image_rechecks',{})
    rows=json.loads(doc['rows_json'])
    scope = set(skus) if skus is not None else None
    group_rows = [r for r in rows if scope is None or r['platform_sku'] in scope]
    family_ids = {r['listing_id'] for r in group_rows}
    group_basis={**basis,'items':[item for item in basis['items'] if item['listing_id'] in family_ids]}
    require_sources(group_basis['items'], market_of(binding_row))
    taxonomy = cache_value(db,binding_row,'taxonomy')
    if taxonomy is None:
        raise HTTPException(409, '请先获取沃尔玛实际类目列表')
    types = {t['name']:t for t in taxonomy}
    nodes=cache_value(db,binding_row,'nodes') or []
    from .listing_price_review import reviews, eligible
    price_reviews=reviews(db,doc)
    from .listing_variants import context, plan_selection, POLICY
    from .listing_prerequisites import identifier_owners
    owners = identifier_owners(rows if preview else group_rows)
    originals = {}
    latest = latest_results(db, doc['batch_id'], originals=originals)
    families = context(db,group_rows,group_basis,doc['version'])
    groups=plan_selection(rows,group_basis,scope,latest=latest,**families)
    group_errors={sku:[e for e in g['errors'] if e.get('platform_sku',sku)==sku]
                  for g in groups for sku in g['skus']}
    schemas = families['schemas']
    identities = source_identities(families['sources'])
    brands = {}
    validators = {}
    from .listing_prerequisites import validation_inputs
    blockers, codes, evidence, assets = validation_inputs(db,doc['batch_id'],group_rows)
    for index, row in enumerate(rows, 1):
        if skus is not None and row['platform_sku'] not in skus:
            continue
        if progress:
            progress(f'正在进行整批最终校验：第 {index}/{len(rows)} 个 SKU')
        sku = row['platform_sku']; item, variant = by_sku[sku]
        from .listing_prerequisites import evidence_errors, identifier_ownership_errors
        errors = evidence_errors(db,doc,row,item,blockers) + group_errors.get(sku,[])
        for message in source_issues(item,variant,sku in price_reviews,row.get('target_stock'),row['orderable'].get('price')):
            issue=dict(path='',message=message)
            if eligible(item,variant) and message in (f"{variant['sku']}：{variant['error']}", '缺少已核验的来源售价，不能提交'):
                issue.update(path='orderable.price',code='source_price_review')
            elif '库存' in message:
                issue.update(path='target_stock')
            errors.append(issue)
        errors.extend(dict(path='identification',message=e) for e in identifier_errors(row['identification']))
        lid = row['listing_id']
        source = families['sources'].get(lid) or {}
        errors.extend(identifier_ownership_errors(db,row,item,owners,source.get('brand', ''),codes))
        if row['fulfillment_center_id'] not in {n['id'] for n in nodes}:
            errors.append(dict(path='fulfillment_center_id',message='请选择该沃尔玛店铺实际启用的发货仓'))
        if not source:
            errors.append(dict(path='',message='该商品的来源记录已不存在，请核对商品库'))
        elif not matches_source(identities, item, variant):
            errors.append(dict(path='',message='来源站点、子 SKU 或 ASIN 不匹配，请核对商品资料'))
        if lid not in brands:
            brands[lid] = listing_brands(item, source)
        errors.extend(brand_errors(row['visible'],basis['brand'],brands[lid]))
        for field,urls in (('mainImageUrl',[row['visible'].get('mainImageUrl')]),
                           ('productSecondaryImageURL',row['visible'].get('productSecondaryImageURL',[])),
                           ('swatchImages',[s.get('swatchImageUrl') for s in row['visible'].get('swatchImages',[]) if isinstance(s,dict)]
                            if isinstance(row['visible'].get('swatchImages',[]),list) else [])):
            for url in urls if isinstance(urls,list) else []:
                local=re.fullmatch(r'/api/products/images/assets/([a-f0-9]{64})',url) if isinstance(url,str) else None
                if local:
                    if local[1] not in assets:
                        errors.append(dict(path='visible.'+field,message='本地图片不存在，请重新上传真实图片'))
        pt = row['product_type']
        if pt not in schemas:
            schemas[pt] = cache_value(db,binding_row,'spec',doc['version'],pt)
        schema = schemas[pt]
        if pt not in types:
            errors.append(dict(path='product_type',message='请选择当前沃尔玛实际存在的商品类型'))
        if schema is None:
            errors.append(dict(path='product_type',message='请加载该类目的最新官方规格'))
        else:
            from .canada_tax_codes import errors as tax_errors
            errors.extend(tax_errors(row, schema))
            # 显式重试保留历史回执，但不要求修改被平台退回的字段。
            if not retry_unchanged:
                errors.extend(feedback_errors(db,row,schema,image_rechecks,originals.get(sku),latest.get(sku)))
            if pt not in schema_digests:
                schema_digests[pt] = fingerprint(schema)
            exempt = False
            if row['identification']['mode'] == 'exemption' and pt in types:
                if preview:
                    exempt = True  # Schema shape only; never claim upstream approval.
                    errors.append(dict(path='identification',message='豁免授权需在最终校验时向沃尔玛核实'))
                else:
                    exempt = (exemption_checks or {}).get(sku, False)
                    if not exempt:
                        errors.append(dict(path='identification',message='未查到该店铺、品牌及类目的已批准豁免，不能用申请中或其他店铺的豁免'))
            try:
                from .listing_vision import stable_feed_row
                entry, validation_schema = feed_item(stable_feed_row(db,row,evidence),schema,doc['version'],listing_media_origin(),exemption=exempt,db=db,
                    stock=row.get('target_stock') if row.get('target_stock') is not None else int(variant['stock']) if str(variant.get('stock')) in ('0','10') else None)
                errors.extend(schema_errors(validation_schema,entry,doc['version'],
                                            validators=validators if validation_schema is schema else None))
                from .listing_skill_defaults import enforce_origin
                origin_check=copy.deepcopy(row)
                errors.extend(enforce_origin(origin_check,sections(schema,row['product_type'])))
                for section in ('visible','orderable'):
                    for key,value in origin_check[section].items():
                        if value!=row[section].get(key):
                            errors.append(dict(path=section+'.'+key,message='原产国须按用户固定规则填写 China，请重新保存资料'))
                if not preview:
                    payloads[sku] = entry
                    headers[sku] = market_header(validation_schema, doc['version'])
            except (ValueError,VaultError) as exc:
                errors.append(dict(path='visible.mainImageUrl',message=str(exc)))
        results[sku] = dict(valid=not errors,errors=errors)
    if preview:
        # Editing feedback has no validation ID, payloads or authorization to submit.
        return dict(advisory=True,revision=doc['revision'],rows=results,image_rechecks=image_rechecks,
                    valid_count=sum(r['valid'] for r in results.values()))
    from .listing_prerequisites import resource_digest
    from .listing_prerequisites import validation_feedback_digest, feedback_by_sku
    return dict(variant_policy=POLICY,media_origin=listing_media_origin(),feedback_policy='publication_feedback_v4',image_rechecks=image_rechecks,content_policy='default8_manual_images_copy_origin_v3',title_policy=BRAND_POLICY,feedback_digest=validation_feedback_digest(latest),
                feedback_by_sku=feedback_by_sku(latest),resources_digest=resource_digest(db,binding_row),id=uuid.uuid4().hex,revision=doc['revision'],at=int(time.time()),binding_revision=binding_row['revision'],
                partner_id=binding_row['partner_id'],rows=results,schema_digests=schema_digests,payloads=payloads,
                feed_headers=headers, marketplace=market_of(binding_row), valid_count=sum(r['valid'] for r in results.values()))


# 清理可编辑行的品牌或标题内容，并为变更保留依据。
def normalize_titles(db, rows, basis, latest, version=None, *, schemas=None, sources=None):
    changes=[]
    from .walmart_canada import DEFAULT_NODE
    canada = market_of(basis['store']) == 'CA'
    brands_by_listing = {}
    items = {item['listing_id']: item for item in basis['items']}
    schemas = {} if schemas is None else schemas
    bound = db.execute('SELECT * FROM walmart_accounts WHERE store_id=?',(basis['store']['id'],)).fetchone() if version and rows else None
    for row in rows:
        if latest.get(row['platform_sku'],{}).get('status','unsubmitted') not in DRAFT_EDITABLE:
            continue
        if canada:
            row['fulfillment_center_id'] = DEFAULT_NODE
        lid = row['listing_id']
        if lid not in brands_by_listing:
            if sources is None:
                source=db.execute('SELECT data_json FROM current_listings WHERE id=?',(lid,)).fetchone()
                product = json.loads(source[0]) if source else {}
            else:
                product = sources.get(lid) or {}
            brands_by_listing[lid] = listing_brands(items.get(lid, {}), product)
        brands=brands_by_listing[lid]
        old_content=copy.deepcopy(row['visible'])
        old_orderable=copy.deepcopy(row['orderable'])
        from .listing_prices import fill_msrp
        origin_audit={}
        spec = {}
        if version:
            pt = row['product_type']
            if pt not in schemas:
                schemas[pt]=cache_value(db,bound,'spec',version,pt) if bound else None
            schema=schemas[pt]
            if schema:
                from .listing_skill_defaults import enforce_origin
                from .listing_optional_attributes import fill_manufacturer
                spec = sections(schema, pt)
                enforce_origin(row, spec, origin_audit)
                fill_manufacturer(row, spec, [*brands, basis['brand']], origin_audit)
        for section in ('visible', 'orderable'):
            normalize_numbers(row[section], spec.get(section, {}).get('properties', {}))
        normalize_numbers(row.get('extra', {}), spec)
        fill_msrp(row['orderable'])
        previous=row['visible'].get('productName','')
        normalize_copy_brand(row['visible'],basis['brand'],brands)
        normalize_content(row['visible'])
        title=row['visible'].get('productName','')
        if row['visible']!=old_content or row['orderable']!=old_orderable:
            changes.append(dict(platform_sku=row['platform_sku'],before=previous,after=title,
                content_before=old_content,content_after=copy.deepcopy(row['visible']),
                orderable_before=old_orderable,orderable_after=copy.deepcopy(row['orderable']),origin_rule=origin_audit))
    return changes


# 在文档级统一执行标题规范及可选的规格清理，按选择限制处理范围。
def normalize_document_titles(db, doc, *, clean_schema=True, skus=None, variant_preferences=None):
    """Caller holds write lock. Explicit user rule also applies to existing drafts."""
    basis=json.loads(doc['basis_json'])
    rows=json.loads(doc['rows_json'])
    from .listing_variants import context, plan_selection
    families = context(db,rows,basis,doc['version'])
    schemas = families['schemas']
    latest = latest_results(db,doc['batch_id'])
    from .amazon_pricing import repair_draft_prices
    price_changes = repair_draft_prices(basis, rows, latest, EDITABLE, skus)
    changes=normalize_titles(db,[r for r in rows if skus is None or r['platform_sku'] in skus],
                             basis,latest,doc['version'],schemas=schemas,sources=families['sources'])
    before_groups=copy.deepcopy(rows)
    variant_groups=plan_selection(rows,basis,skus,latest=latest,apply=True,variant_preferences=variant_preferences,**families)
    group_changes=[dict(platform_sku=after['platform_sku'],before=before['visible'],after=after['visible'],
                        before_variants=before.get('variant_values', {}),after_variants=after.get('variant_values', {}),
                        before_type=before['product_type'],after_type=after['product_type'])
                   for before,after in zip(before_groups,rows)
                   if before['visible']!=after['visible'] or before['product_type']!=after['product_type']
                   or before.get('variant_values')!=after.get('variant_values')]
    cleanup_changes=[]
    if clean_schema:
        from .listing_schema_cleanup import cleanup
        bound=db.execute('SELECT * FROM walmart_accounts WHERE store_id=?',(basis['store']['id'],)).fetchone()
        for row in rows:
            if skus is not None and row['platform_sku'] not in skus:
                continue
            if latest.get(row['platform_sku'],{}).get('status','unsubmitted') not in DRAFT_EDITABLE:
                continue
            pt = row['product_type']
            if pt not in schemas:
                schemas[pt]=cache_value(db,bound,'spec',doc['version'],pt) if bound else None
            schema=schemas[pt]
            if schema:
                audit=cleanup(row,schema)
                if audit:
                    cleanup_changes.append(dict(platform_sku=row['platform_sku'],product_type=row['product_type'],fields=audit))
    if price_changes:
        db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
            (uuid.uuid4().hex,doc['batch_id'],None,'amazon_reference_correction',now(),encoded({'changes':price_changes})))
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,basis_json=?,revision=revision+1,validation_json=?,updated_at=? WHERE batch_id=?',
            (encoded(rows),encoded(basis),'{}',now(),doc['batch_id']))
    elif changes or encoded(rows)!=doc['rows_json']:
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,revision=revision+1,validation_json=?,updated_at=? WHERE batch_id=?',
            (encoded(rows),'{}',now(),doc['batch_id']))
    if changes or group_changes or cleanup_changes:
        db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
            (uuid.uuid4().hex,doc['batch_id'],None,'variant_group_rule' if group_changes else 'title_brand_rule',now(),
             encoded({'rule':'target_brand_and_listing_content','changes':changes,'schema_cleanup':cleanup_changes,'variant_changes':group_changes,'variant_rules':{g['listing_id']:g['rule_mappings'] for g in variant_groups}})))
    return document(db,doc['batch_id'])


def retain_unchanged_checks(previous, revision, changed, hints):
    """Carry only unmodified rows across a draft edit; never reuse a changed payload."""
    if (not previous.get('id') or previous.get('retry_unchanged') or previous.get('advisory')
            or previous.get('revision') != revision - 1):
        return hints
    rows = {sku: row for sku, row in previous['rows'].items() if sku not in changed}
    if not any(row.get('valid') and not row.get('diagnostic_only') for row in rows.values()):
        return hints
    for sku, row in hints.get('rows', {}).items():
        if sku not in rows:
            rows[sku] = dict(row, valid=False, diagnostic_only=True)
    for key in ('payloads', 'feed_headers', 'image_rechecks'):
        for sku in changed:
            previous.get(key, {}).pop(sku, None)
    previous.update(revision=revision, rows=rows, valid_count=sum(r['valid'] for r in rows.values()))
    return previous


def feedback_scope(previous, rows, families):
    # Changing an identifier also changes the duplicate warning on its old/new peers.
    def code(row):
        value = row['identification'].get('value')
        return value.zfill(14) if value else None
    codes = set()
    for row in rows:
        old = previous[row['platform_sku']]
        if old.get('identification') != row.get('identification'):
            codes.update((code(old), code(row)))
    codes.discard(None)
    peers = families | {r['listing_id'] for r in rows if code(r) in codes}
    return {r['platform_sku'] for r in rows if r['listing_id'] in peers}


def refresh_edit_feedback(catalog, bid, revision, store_id, previous_validation, *, affected=None, pending_edits=None):
    """Calculate advisory feedback after committing, without holding any write lock."""
    previous = json.loads(previous_validation)
    with catalog.connect() as db:
        read_snapshot(db)
        edited = document(db, bid)
        if edited['revision'] != revision or edited['validation_json'] != '{}':
            return
        try:
            _, bound = binding(db, store_id)
            feedback = check_rows(db, edited, None, bound, skus=affected, preview=True,
                                  image_rechecks=previous.get('image_rechecks', {}))
            if affected is not None:
                feedback['rows'] = {**previous.get('rows', {}), **feedback['rows']}
                feedback['valid_count'] = sum(bool(r.get('valid')) for r in feedback['rows'].values())
            if pending_edits:
                feedback = retain_unchanged_checks(previous, revision, pending_edits, feedback)
        except (HTTPException, WalmartError, VaultError) as exc:
            feedback = dict(advisory=True, revision=revision, rows=previous.get('rows', {}),
                            refresh_error=str(exc.detail) if isinstance(exc, HTTPException) else str(exc))
    with catalog.connect() as db:
        # A subsequent edit or completed official validation supersedes this hint.
        db.execute("""UPDATE walmart_listing_documents SET validation_json=?
            WHERE batch_id=? AND revision=? AND validation_json='{}'""",
            (encoded(feedback), bid, revision))


# 校验可能包含耗时的图片复查。
# 写回结果时再检查草稿版本，防止校验结论落到后来编辑过的资料上。
# 按请求版本校验文档，远端或图片检查结束后再次校验版本再保存。
def validate_document(catalog, bid, revision, remote, bound, *, allow_generation=True, skus=None,
                      take_over_waiting_repair=False, retry_unchanged=False, progress=None, variant_preferences=None):
    """Shared, read-only upstream validation with guarded persistence afterward."""
    with catalog.connect() as db:
        write_lock(db, batch_id=bid)
        batch(db,bid);doc=document(db,bid);revision_check(doc,revision)
        if retry_unchanged and not skus:
            raise HTTPException(422,'请选择要重试的商品')
        if skus is not None:
            available={r['platform_sku'] for r in json.loads(doc['rows_json'])}
            if not skus or len(set(skus))!=len(skus) or not set(skus)<=available:
                raise HTTPException(422,'请选择本批次内的商品，不能重复选择或传入其他批次 SKU')
            latest=latest_results(db,bid)
            if retry_unchanged and any(s not in latest for s in skus):
                raise HTTPException(409,'所选商品没有可重试的提交记录')
            allowed = EDITABLE if retry_unchanged else DRAFT_EDITABLE
            # A selected row can finish publishing during AI work. It remains
            # read-only, but must not stop final checks on the other drafts.
            if (not allow_generation or retry_unchanged) and any(
                    latest.get(s,{}).get('status','unsubmitted') not in allowed for s in skus):
                raise HTTPException(409,'所选商品已发布或不支持本次重试')
        if not allow_generation:
            from .listing_retry_takeover import release_waiting_repair
            release_waiting_repair(db, bid, skus, enabled=take_over_waiting_repair)
        doc=normalize_document_titles(db,doc,skus=skus,variant_preferences=variant_preferences)
        revision=doc['revision']
    from .listing_media_diagnostics import recheck_failed_images
    image_rechecks={**{sku:proof for sku,proof in json.loads(doc['validation_json']).get('image_rechecks',{}).items()
                      if skus is not None and sku not in skus},
                    **({} if retry_unchanged else recheck_failed_images(catalog,doc,skus,progress=progress))}
    exemptions = {}
    exempt_rows = [r for r in json.loads(doc['rows_json']) if r['identification']['mode']=='exemption'
                   and (skus is None or r['platform_sku'] in skus)]
    if exempt_rows:
        with catalog.connect() as db:
            taxonomy = cache_value(db,bound,'taxonomy') or []
        categories = {t['name']:t['category'] for t in taxonomy}
        approved = {}
        for r in exempt_rows:
            category = categories.get(r['product_type'])
            if category is None:
                continue
            submission = r['identification']['submission_id']
            key = (r['product_type'],str(r['visible'].get('brand','')),category,submission)
            if key not in approved:
                approved[key] = approved_exemption(remote,r,category,submission)
            exemptions[r['platform_sku']] = approved[key]
    with catalog.connect() as db:
        if exempt_rows and taxonomy != (cache_value(db,bound,'taxonomy') or []):
            raise HTTPException(409, '类目已更新，请重新校验')
        report=check_rows(db,doc,remote,bound,skus=skus,image_rechecks=image_rechecks,exemption_checks=exemptions,
                          retry_unchanged=retry_unchanged,progress=progress)
        if skus is not None:
            from .listing_prerequisites import validation_problem, changed_feedback, mark_changed_feedback
            from .listing_legacy_status import current_report_hints
            previous=json.loads(doc['validation_json'])
            changed = changed_feedback(previous, latest_results(db,bid)) if previous.get('id') else set()
            previous_current=not retry_unchanged and not validation_problem(db,doc,bound,previous,changed=changed)
            previous=current_report_hints(previous)
            mark_changed_feedback(previous, changed)
            if previous_current:
                for key in ('rows','payloads','schema_digests','feed_headers'):
                    report[key]={**previous.get(key,{}),**report[key]}
                report['valid_count']=sum(r['valid'] for r in report['rows'].values())
            else:
                # Keep other products' editing hints, without granting them a pass.
                hints={sku:{**row,'valid':False,'diagnostic_only':True}
                       for sku,row in previous.get('rows',{}).items() if sku not in skus}
                report['rows']={**hints,**report['rows']}
            report['checked_skus']=list(skus)
            if retry_unchanged:
                report['retry_unchanged']=True
    with catalog.connect() as db:
        write_lock(db, batch_id=bid);batch(db,bid);current=document(db,bid);revision_check(current,revision)
        if not allow_generation and db.execute("SELECT 1 FROM listing_generation_jobs WHERE batch_id=? AND state IN ('awaiting_sources','queued','running')",(bid,)).fetchone():
            raise HTTPException(409,'审核期间已开始生成资料，请生成完成后重新审核')
        _,live=binding(db,bound['store_id'],bound['partner_id'])
        from .listing_prerequisites import resource_digest
        if live['revision']!=bound['revision'] or resource_digest(db,live)!=report['resources_digest']:
            raise HTTPException(409,'店铺绑定或生成前提变化，请重新校验')
        db.execute('UPDATE walmart_listing_documents SET validation_json=?,updated_at=? WHERE batch_id=?',
                   (encoded(report),now(),bid))
    return report


# 根据批次和尝试 ID 取得确属此批的提交记录。
def attempt(db, bid, aid):
    r = db.execute('SELECT * FROM walmart_listing_attempts WHERE id=? AND batch_id=?',(aid,bid)).fetchone()
    if not r:
        raise HTTPException(404,'提交记录不存在')
    return dict(r)


def assert_not_sending(db, store_id, *, skus=None, submitting_batch=None):
    """店铺绑定与所有同步互斥；刊登只与涉及本次 SKU 的同步互斥。调用方持有写锁。"""
    from .sku_operations import busy, stock_pending
    if stock_pending(db, store_id, skus):
        raise HTTPException(409, '该店铺有库存变更待核对，请先刷新对应的上架回执')
    if (skus is None or submitting_batch is not None) and busy(db, store_id, skus):
        raise HTTPException(409, '该店铺有相关商品操作待确认，请先核对结果')
    selected = set(skus or ())
    pending="SELECT rows_json FROM walmart_listing_attempts WHERE store_id=? AND state IN ('queued','sending')"
    args=(store_id,)
    if submitting_batch is not None:
        pending+=" AND batch_id=?"
        args+=(submitting_batch,)
    for entry in db.execute(pending,args):
        if skus is None or any(row['platform_sku'] in selected for row in json.loads(entry['rows_json'])):
            raise HTTPException(409,'该店铺有相关商品正在排队或提交，请先查看原提交记录')
    active_polls = '''FROM walmart_listing_polls AS p
        JOIN walmart_listing_attempts AS a ON a.id=p.attempt_id
        WHERE a.store_id=? AND p.started_at>?'''
    params = (store_id, int(time.time()) - 180)
    if skus is None:
        if db.execute('SELECT 1 ' + active_polls + ' LIMIT 1', params).fetchone():
            raise HTTPException(409, '该店铺正在同步上架结果及库存，请稍后再修改绑定')
        return
    # 一个 Feed 可以包含多件商品。使用提交时冻结的 SKU 核对整个 Feed，
    # 即使历史回执缺少单独的 SKU 归属记录，也能保护正在同步的商品。
    selected = set(skus)
    for poll in db.execute('SELECT a.rows_json ' + active_polls, params):
        overlap = selected.intersection(row['platform_sku'] for row in json.loads(poll[0]))
        if overlap:
            raise HTTPException(409, '以下 SKU 正在同步上架结果及库存，请待同步完成后重试：' + '、'.join(sorted(overlap)))


def submission_versions(db, bid, bound, lids, skus, retries):
    """Compare one read snapshot with the locked state. xmin is only used
    within this request, never as a persistent or ordered version number.
    The queue and poll writer take the same store lock before changing history.
    """
    from .listing_price_review import ACTION
    sid, partner = bound['store_id'], bound['partner_id']
    def rows(sql, *args):
        return db.execute(sql, args).fetchall()

    # Draft validation can be replaced without incrementing the edit revision.
    draft = rows("""SELECT b.xmin::text AS batch,d.xmin::text AS doc,
                           s.xmin::text AS store,w.xmin::text AS binding
                    FROM prelisting_batches b JOIN walmart_listing_documents d ON d.batch_id=b.id
                    JOIN listing_stores s ON s.id=? JOIN walmart_accounts w ON w.store_id=s.id
                    WHERE b.id=?""", sid, bid)
    sources = rows("SELECT id,digest FROM current_listings WHERE id=ANY(?::text[]) ORDER BY id", lids)
    members = rows("""SELECT batch_id,listing_id FROM prelisting_items
                      WHERE listing_id=ANY(?::text[]) ORDER BY batch_id,listing_id""", lids)
    batches = sorted({bid, *(r['batch_id'] for r in members)})
    history = rows("""SELECT id,xmin::text FROM walmart_listing_attempts
                      WHERE batch_id=ANY(?::text[]) AND (batch_id=? OR (store_id=? AND partner_id=?))
                      ORDER BY id""", batches,bid,sid,partner)
    # Retry ranking spans even batches without a common source listing.
    newer = rows("""SELECT id FROM walmart_listing_attempts WHERE store_id=? AND partner_id=?
                    AND created_at >= (SELECT min(created_at) FROM walmart_listing_attempts
                        WHERE id=ANY(?::text[])) ORDER BY id""",
                 sid,partner,list(set(retries.values()))) if retries else []
    claims = rows("""SELECT p.platform_sku,p.xmin::text AS allocation,c.xmin::text AS claim
                     FROM platform_skus p LEFT JOIN walmart_listing_claims c
                     ON c.store_id=p.store_id AND c.platform_sku=p.platform_sku
                     WHERE p.store_id=? AND p.platform_sku=ANY(?::text[]) ORDER BY p.platform_sku""", sid,skus)
    prices = rows("""SELECT id,xmin::text FROM walmart_listing_events
                     WHERE batch_id=? AND action=? ORDER BY id""", bid,ACTION)
    blocked = rows("SELECT id,xmin::text FROM seller_blacklist WHERE active=1 ORDER BY id")
    metadata = rows("""SELECT kind,version,product_type,xmin::text
                       FROM walmart_listing_metadata WHERE store_id=? AND partner_id=?
                       AND kind IN ('spec','ca_bundle','taxonomy') ORDER BY kind,version,product_type""",
                    sid,partner)
    return (draft,members,history,newer,claims,prices,blocked,metadata), sources


def submit_timing(stage, started, bid, count):
    elapsed = time.monotonic()-started
    if elapsed >= 1:
        logging.warning('Walmart submit: batch=%s skus=%d stage=%s seconds=%.2f',bid,count,stage,elapsed)
    return time.monotonic()


def prepare_submission(db,bid,data,bound):
    """Read-only checks and payload planning; no network, writes or queue claims."""
    timer=time.monotonic()
    batch(db,bid)
    doc=document(db,bid)
    revision_check(doc,data.revision)
    _,current_binding=binding(db,bound['store_id'])
    from .listing_legacy_status import current_report_hints
    report=current_report_hints(json.loads(doc['validation_json']))
    retries = {data.skus[0]:data.retry_attempt_id} if data.retry_attempt_id else data.retry_attempts
    from .listing_prerequisites import validation_problem
    problem = validation_problem(db, doc, current_binding, report, retry_skus=retries, selected_skus=data.skus)
    if (current_binding['revision'], current_binding['partner_id']) != (bound['revision'], bound['partner_id']):
        raise HTTPException(409, '店铺绑定在提交期间发生变化，请重新校验')
    if problem:
        raise HTTPException(409, problem)
    if report.get('id') != data.validation_id:
        raise HTTPException(409, '校验凭据已被另一轮校验替换，未提交，请重新校验')
    if data.confirm_store_id!=bound['store_id'] or data.confirm_partner_id!=bound['partner_id']:
        raise HTTPException(409,'确认店铺与批次绑定不一致，未提交')
    timer=submit_timing('validation',timer,bid,len(data.skus))
    if retries:
        from .walmart_review import require_retryable_rows
        require_retryable_rows(db,is_postgres(db),bid,bound['store_id'],bound['partner_id'],retries)
    basis=json.loads(doc['basis_json'])
    timer=submit_timing('retry',timer,bid,len(data.skus))
    latest=latest_results(db,bid);all_rows={r['platform_sku']:r for r in json.loads(doc['rows_json'])}
    if not set(data.skus) <= all_rows.keys():
        raise HTTPException(409,'所选 SKU 不属于当前草稿')
    targets = [all_rows[s] for s in data.skus]
    lids = sorted({r['listing_id'] for r in targets})
    scope_basis = {**basis, 'items': [i for i in basis['items'] if i['listing_id'] in lids]}
    from .listing_variants import context as variant_context, plan_selection, submission_errors
    variant_state=variant_context(db,targets,scope_basis,doc['version'])
    identities = source_identities(variant_state['sources'])
    groups=plan_selection(list(all_rows.values()),scope_basis,data.skus,latest=latest,**variant_state)
    group_errors=submission_errors(groups,data.skus,latest,variant_state['history'])
    if group_errors:
        raise HTTPException(409,'；'.join(group_errors))
    from .listing_prerequisites import identifier_owners
    if any(len(owners)>1 for owners in identifier_owners(targets).values()):
        raise HTTPException(409, '所选 SKU 使用相同的商品编码，请核对')
    timer=submit_timing('variants',timer,bid,len(data.skus))
    from .listing_price_review import reviews
    price_reviews=reviews(db,doc)
    chosen=[];entries=active_entries(db)
    items={i['listing_id']:i for i in basis['items']}
    variants={v['platform_sku']:v for i in basis['items'] for v in i['variants']}
    brands_by_listing = {}
    checked_types = set()
    allocated = {}
    claims = {}
    for start in range(0, len(data.skus), 400):
        chunk = data.skus[start:start+400]
        marks = ','.join('?' for _ in chunk)
        params = (bound['store_id'], *chunk)
        allocated.update((r['platform_sku'], (r['source_key'], r['identity_key']))
            for r in db.execute(f"""SELECT platform_sku,source_key,identity_key FROM platform_skus
                WHERE store_id=? AND platform_sku IN ({marks})""", params))
        if market_of(bound)=='CA':
            claims.update((r['platform_sku'], r) for r in db.execute(
                f"SELECT * FROM walmart_listing_claims WHERE store_id=? AND platform_sku IN ({marks})", params))
    previous_attempts = {}
    for sku in data.skus:
        if sku not in all_rows or not report['rows'].get(sku,{}).get('valid'):
            raise HTTPException(409,'所选 SKU 尚未通过资料校验')
        if latest.get(sku,{}).get('status','unsubmitted') not in EDITABLE:
            raise HTTPException(409,'所选 SKU 已成功、正在处理或结果未知，禁止重复提交')
        row=all_rows[sku]
        from .listing_media_diagnostics import checked_payload_matches
        image_proof=report.get('image_rechecks',{}).get(sku,{})
        if image_proof.get('ok') and not checked_payload_matches(
                image_proof,report.get('payloads',{}).get(sku,{}),row['product_type']):
            raise HTTPException(409,'本次图片复查地址与实际提交地址不一致，请重新校验，未向沃尔玛提交')
        lid = row['listing_id']
        source = variant_state['sources'].get(lid)
        if not source:
            raise HTTPException(409,f'{sku} 的来源记录已不存在，请核对商品库')
        if lid not in brands_by_listing:
            brands_by_listing[lid] = listing_brands(items[lid], source)
        brands = brands_by_listing[lid]
        branding=brand_errors(row['visible'],basis['brand'],brands)
        if branding:
            raise HTTPException(409,'；'.join(e['path']+'：'+e['message'] for e in branding))
        pt=row['product_type'];s=variant_state['schemas'].get(pt)
        if pt not in checked_types:
            if not s or fingerprint(s)!=report['schema_digests'].get(pt):
                raise HTTPException(409,'官方规格已过期或变化，请重新加载并校验')
            checked_types.add(pt)
        # A pre-upgrade validation can still carry an old manufacturer in its frozen payload.
        from .listing_optional_attributes import manufacturer_payload_matches
        if not manufacturer_payload_matches(row, s, report['payloads'][sku], [*brands, basis['brand']]):
            raise HTTPException(409, f'{sku} 制造商需更新为无品牌商品关键词，请重新校验')
        basis_item = items[lid]
        basis_variant = variants[sku]
        if not matches_source(identities, basis_item, basis_variant):
            raise HTTPException(409, f'{sku} 来源站点、子 SKU 或 ASIN 不匹配，请核对商品资料')
        issues = source_issues(basis_item,basis_variant,sku in price_reviews,row.get('target_stock'),row['orderable'].get('price'))
        if issues:
            raise HTTPException(409, f"{sku}：{'；'.join(issues)}")
        if matches(source,entries):
            raise HTTPException(409,'商品卖家已被拉黑，已阻止提交')
        if allocated.get(sku) != platform_sku.identity(basis_item['source'],basis_variant):
            raise HTTPException(409,'平台 SKU 与目标店铺分配记录不符')
        claim=claims.get(sku)
        frozen_row = row | {'stock':row['target_stock'] if row.get('target_stock') is not None else int(basis_variant['stock'])}
        if market_of(bound)=='CA':
            frozen_row.setdefault('ca_lag_days', 1)
        if basis_item['source'] in ('Amazon', 'Amazon_CA'):
            frozen_row['amazon_price_checked'] = True
        if market_of(bound)=='CA' and 'inventory' not in report['payloads'][sku]['Orderable']:
            # 首次提交才登记。资料失败重提可以继承本批次的初始化任务；
            # 升级前已上架的 SKU 没有此标记，发布新版不会补写历史库存。
            if not claim:
                frozen_row['initialize_inventory']=True
            else:
                aid = claim['attempt_id']
                if aid not in previous_attempts:
                    previous=attempt(db,claim['batch_id'],aid)
                    previous_attempts[aid] = {old['platform_sku'] for old in json.loads(previous['rows_json'])
                        if old.get('initialize_inventory')} if previous['partner_id']==bound['partner_id'] else set()
                frozen_row['initialize_inventory'] = sku in previous_attempts[aid]
        if basis_item['source'] in ('GigaB2B', 'GigaB2B_CA', 'Saleyee'):
            frozen_row['patrol_basis'] = dict(multiplier=basis['multiplier'], landed=basis_variant['base'])
            if basis_item['source'] == 'Saleyee':
                from .saleyee_patrol import quote_key
                frozen_row['patrol_basis'].update(
                    quote=quote_key(basis_variant.get('source_facts') or {}),
                    namespace=db.execute('SELECT namespace FROM listings WHERE id=?',
                                         (row['listing_id'],)).fetchone()[0])
        chosen.append(frozen_row)
    chosen_headers=[report.get('feed_headers',{}).get(sku) for sku in data.skus]
    if any(h is None for h in chosen_headers):
        raise HTTPException(409,'提交格式已更新，请重新校验上架资料')
    # A first feed can omit the draft primary. Promote one selected child within
    # the same group; never promote over a member already sent to Walmart.
    by_sku = {row['platform_sku']: row for row in chosen}
    for group in groups:
        if group['primary_sku'] in by_sku or group['locked'] or group['retry_skus']:
            continue
        from .listing_vision import stable_feed_row
        sku = min(group['skus'])
        row = by_sku[sku]
        row['visible']['isPrimaryVariant'] = 'Yes'
        payload, schema = feed_item(stable_feed_row(db, row), variant_state['schemas'][row['product_type']],
            doc['version'], listing_media_origin(), exemption=row['identification']['mode']=='exemption',
            stock=row['stock'], db=db)
        if schema_errors(schema, payload, doc['version']):
            raise HTTPException(409, f'{sku} 不能作为本次主变体，请重新选择并校验')
        report['payloads'][sku] = payload
        group['promoted'] = sku
    submit_timing('sku_checks',timer,bid,len(data.skus))
    return chosen,groups,report,lids,retries


# 注册草稿读取、保存、校验、平台提交及后续状态核对端点。
def publishing_routes(catalog):
    router = APIRouter(prefix='/api/prelisting/batches/{bid}/walmart')

    # 按批次与 SKU 对照草稿、实际载荷及公网图片检查结果。
    # HTTP 接口 GET /api/prelisting/batches/{bid}/walmart/image-diagnostics。
    # 显式错误：404 该批次没有此商品。
    @router.get('/image-diagnostics')
    def image_diagnostics(bid: str, sku: str = Query(..., min_length=1, max_length=200)):
        from .listing_media_diagnostics import diagnose
        with catalog.connect() as db:
            batch(db, bid)
            doc = document(db, bid)
            row = next((r for r in json.loads(doc['rows_json']) if r['platform_sku'] == sku), None)
            if row is None:
                raise HTTPException(404, '该批次没有此商品')
        return diagnose(catalog, doc, row)

    # 在本批加拿大税码库中按文字或编码分页检索可用项。
    # HTTP 接口 GET /api/prelisting/batches/{bid}/walmart/canada/tax-codes。
    # 显式错误：409 加拿大税码库仅适用于加拿大店铺。
    @router.get('/canada/tax-codes')
    def tax_codes(bid: str, q: str = Query('', max_length=200),
                  offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                  code: str | None = Query(None, max_length=10)):
        with catalog.connect() as db:
            current = batch(db, bid)
            _, bound = binding(db, json.loads(current['preview_json'])['store']['id'])
            if market_of(bound) != 'CA':
                raise HTTPException(409, '加拿大税码库仅适用于加拿大店铺')
        from .canada_tax_codes import search
        return search(q, offset, limit, code)

    # 返回当前批次的刊登草稿及准备、校验和平台处理状态。
    # HTTP 接口 GET /api/prelisting/batches/{bid}/walmart。
    @router.get('')
    def read(bid: str, request: Request, compact: bool = False):
        with catalog.connect() as db:
            read_snapshot(db)
            batch(db, bid, status_only=True)
            draft = public_document(db, bid)
        if compact:
            compact_editor_document(draft)
        return editor_response(draft, request)

    @router.get('/source-detail')
    def source_detail(bid: str, request: Request, revision: int = Query(ge=1),
                      sku: str = Query(min_length=1, max_length=200)):
        from .amazon_pricing import display_legacy_offers, display_shipping
        with catalog.connect() as db:
            read_snapshot(db)
            batch(db, bid, status_only=True)
            doc = db.execute('SELECT revision,basis_json FROM walmart_listing_documents WHERE batch_id=?',
                             (bid,)).fetchone()
            if not doc:
                raise HTTPException(404, '未找到批次草稿')
            revision_check(doc, revision)
            for item in json.loads(doc['basis_json'])['items']:
                variant = next((v for v in item['variants'] if v['platform_sku'] == sku), None)
                if variant is not None:
                    display_shipping(db, {'items': [item]})
                    display_legacy_offers(item)
                    break
            else:
                raise HTTPException(404, '该批次没有此 SKU')
        return editor_response(variant, request)

    def prepare_draft(bid, request, config):
        from .listing_generation_jobs import start_transaction
        with start_transaction(catalog, bid) as db:
            current=batch(db,bid)
            if (config is not None and not config['ai']['configured'] and not config['channels']
                    and not db.execute('SELECT 1 FROM walmart_listing_documents WHERE batch_id=?',(bid,)).fetchone()):
                # Without an AI channel a new draft still requires the explicit prepare button.
                return dict(document=None, job=None, **config)
            created = ensure_document(catalog, db, current)
            if created or not db.execute("SELECT 1 FROM listing_generation_jobs WHERE batch_id=? AND state IN ('awaiting_sources','queued','running')",(bid,)).fetchone():
                from .listing_prerequisites import allocate_document_identifiers
                stored = document(db,bid)
                if not created:
                    stored = normalize_document_titles(db, stored)
                allocate_document_identifiers(db,stored,getattr(request.state,'user',{}).get('id'))
            if created:
                event(db,bid,request,'prepare')
            if config is None:
                return public_document(db,bid)

    def editor_snapshot(bid, detail_sku):
        from .listing_generation_jobs import latest, public_job
        with catalog.connect() as db:
            read_snapshot(db)
            preview = json.loads(batch(db, bid)['preview_json'])
            draft = public_document(db, bid, preview=preview)
            if draft is None:
                return None
            if draft['rows'] and not any(r['platform_sku'] == detail_sku for r in draft['rows']):
                detail_sku = draft['rows'][0]['platform_sku']
            job_row = latest(db,bid)
            # Only the editor snapshot already has the current validation for this store.
            readiness = (draft['validation']['current'] if job_row and
                         job_row['store_id'] == draft['store']['id'] else None)
            job = public_job(job_row,db,detail_sku=detail_sku,readiness=readiness)
        return dict(document=draft, job=job)

    # 依据冻结预览及店铺绑定建立可编辑的刊登资料。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/prepare。
    @router.post('/prepare')
    def prepare(bid: str, request: Request, editor: bool = False, detail_sku: str = '', compact: bool = False):
        if not editor:
            return prepare_draft(bid, request, None)
        from .listing_ai_client import public_configuration
        started = time.monotonic()
        config = public_configuration()
        # Reopening a persisted draft is read-only. Normalization and allocation
        # run on explicit preparation, generation or validation, never on a page refresh.
        entry = editor_snapshot(bid, detail_sku)
        checked = time.monotonic()
        prepared = checked
        if entry is None:
            result = prepare_draft(bid, request, config)
            if result is not None:
                return result
            prepared = time.monotonic()
            entry = editor_snapshot(bid, detail_sku)
            if entry is None:
                raise HTTPException(409, '批次草稿已变化，请刷新后重试')
        loaded = time.monotonic()
        if compact:
            compact_editor_document(entry['document'])
        response = editor_response(entry | config, request)
        response.headers['Server-Timing'] = (
            f"prepare;dur={(prepared-checked)*1000:.1f}, "
            f"snapshot;dur={(checked-started+loaded-prepared)*1000:.1f}, "
            f"encode;dur={(time.monotonic()-loaded)*1000:.1f}")
        if time.monotonic() - started >= 1 or len(response.body) >= 256 * 1024:
            logging.warning('Listing editor: batch=%s rows=%d bytes=%d encoding=%s %s', bid,
                            len(entry['document']['rows']), len(response.body),
                            response.headers.get('Content-Encoding', 'identity'), response.headers['Server-Timing'])
        return response

    # 为符合条件的当前草稿行分配真实商品编码，返回更新的草稿。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/identifiers/allocate。
    # 请求体按 Revision 校验，字段包括 revision。
    # 显式错误：409 资料正在生成，请结束后再分配编码。
    @router.post('/identifiers/allocate')
    def allocate_identifiers(bid:str,data:Revision,request:Request):
        with catalog.connect() as db:
            write_lock(db, batch_id=bid);batch(db,bid);doc=document(db,bid);revision_check(doc,data.revision)
            if db.execute("SELECT 1 FROM listing_generation_jobs WHERE batch_id=? AND state IN ('awaiting_sources','queued','running')",(bid,)).fetchone():
                raise HTTPException(409,'资料正在生成，请结束后再分配编码')
            from .listing_prerequisites import allocate_document_identifiers
            result=allocate_document_identifiers(db,doc,getattr(request.state,'user',{}).get('id'))
            return result | {'document':public_document(db,bid)}

    # 按版本保存编辑内容，保护已提交的行以及不应被覆盖的业务字段。
    # HTTP 接口 PATCH /api/prelisting/batches/{bid}/walmart。
    # 请求体按 Save 校验，字段包括 revision、version、rows。
    # 显式错误：409 加拿大资料版本须与已导入官方规格一致，请在当前批次重新导入规格；422 美国站须使用正式的 5.0 商品规格版本；409 不能修改 SKU、店铺及商品对应关系，或增删批次商品。
    @router.patch('')
    def save(bid: str, data: Save, request: Request, compact: bool = False, row_delta: bool = False):
        started = time.monotonic()
        doc, rows, edited_revision, latest, affected, changed_skus, store_id = persist_edit(bid, data, request)
        written = time.monotonic()
        if edited_revision is not None:
            pending = any(latest.get(s, {}).get('status') in DRAFT_EDITABLE - EDITABLE for s in changed_skus)
            refresh_edit_feedback(catalog, bid, edited_revision, store_id, doc['validation_json'],
                                  affected=affected, pending_edits=changed_skus if pending else None)
        checked = time.monotonic()
        with catalog.connect() as db:
            read_snapshot(db)
            saved = public_document(db,bid)
        saved_revision = edited_revision if edited_revision is not None else doc['revision']
        if not saved or saved['revision'] != saved_revision:
            raise HTTPException(409,'本次保存已处理，但批次资料随后被更新，请刷新后继续编辑')
        if compact:
            compact_editor_document(saved)
        if compact and row_delta and data.partial and data.version == doc['version']:
            # Include server-normalized siblings, even when only one row was edited.
            # The exact baseline revision was checked by persist_edit.
            included = affected | changed_skus | {row.platform_sku for row in data.rows}
            saved['row_order'] = [r['platform_sku'] for r in saved['rows']]
            saved['rows'] = [r for r in saved['rows'] if r['platform_sku'] in included]
        response = editor_response(saved, request)
        finished = time.monotonic()
        response.headers['Server-Timing'] = (
            f'write;dur={(written-started)*1000:.1f}, feedback;dur={(checked-written)*1000:.1f}, '
            f'readback;dur={(finished-checked)*1000:.1f}')
        if finished - started >= 1:
            logging.warning('Listing save: batch=%s rows=%d %s', bid, len(rows), response.headers['Server-Timing'])
        return response

    @retry_transaction
    def persist_edit(bid, data, request):
        rows=[r.model_dump(exclude=set() if 'ca_lag_days' in r.model_fields_set else {'ca_lag_days'}) for r in data.rows]
        changed = []
        edited_revision = None
        with catalog.connect() as db:
            write_lock(db, batch_id=bid);batch(db,bid,status_only=True);doc=document(db,bid);revision_check(doc,data.revision)
            basis=json.loads(doc['basis_json'])
            basis_store=basis['store']
            if basis_store.get('marketplace','US')=='CA':
                if data.version!=spec_version(db,basis_store['id']):
                    raise HTTPException(409,'加拿大资料版本须与已导入官方规格一致，请在当前批次重新导入规格')
            elif not re.fullmatch(r'5\.0\.[A-Za-z0-9_-]+',data.version):
                raise HTTPException(422,'美国站须使用正式的 5.0 商品规格版本')
            old=json.loads(doc['rows_json'])
            for r in rows:
                if not r.get('variant_reviewed_fields'):
                    r.pop('variant_reviewed_fields',None)
                if not r.get('variant_manual'):
                    r.pop('variant_manual',None)
                if not r.get('variant_values'):
                    r.pop('variant_values',None)
                if r.get('target_stock') is None:
                    r.pop('target_stock',None)
            # 按相同身份顺序比较新旧草稿，避免行序变化造成误判。
            key=lambda r:(r['platform_sku'],r['listing_id'],r['source_sku'])
            if data.partial:
                incoming = {key(r): r for r in rows}
                if len(incoming) != len(rows) or not incoming.keys() <= {key(r) for r in old}:
                    raise HTTPException(409,'不能修改 SKU、店铺及商品对应关系，或增删批次商品')
                rows = [incoming.get(key(r), r) for r in old]
            if len({key(r) for r in rows})!=len(rows) or {key(r) for r in old}!={key(r) for r in rows}:
                raise HTTPException(409,'不能修改 SKU、店铺及商品对应关系，或增删批次商品')
            latest=latest_results(db,bid)
            old_map={r['platform_sku']:r for r in old}
            for r in rows:
                if r is old_map[r['platform_sku']]:
                    continue
                if basis_store.get('marketplace')=='CA':
                    previous=old_map[r['platform_sku']]
                    if 'ca_lag_days' in previous:
                        r.setdefault('ca_lag_days', previous['ca_lag_days'])
                else:
                    r.pop('ca_lag_days',None)
                if latest.get(r['platform_sku'],{}).get('status','unsubmitted') not in DRAFT_EDITABLE and r!=old_map[r['platform_sku']]:
                    raise HTTPException(409,'已发布的商品不能通过预上架草稿修改')
                # A legacy invalid count must not block edits to other fields or siblings.
                previous = old_map[r['platform_sku']]
                for section in ('visible', 'orderable', 'extra'):
                    delta = {k: v for k, v in r[section].items() if previous.get(section, {}).get(k) != v}
                    invalid = normalize_numbers(delta, {})
                    if invalid:
                        raise HTTPException(422, f"{r['platform_sku']}：{invalid[0]} 必须为非负整数")
                if any(k in r['orderable'] for k in ('sku','productIdentifiers','inventory','SkuUpdate','ProductIdUpdate')) or any(k in r['extra'] for k in ('Visible','Orderable')):
                    raise HTTPException(422,'店铺 SKU 和商品编码只能通过专用字段设置')
            if data.amazon_costs:
                from .listing_price_review import apply_costs, ACTION
                if db.execute("SELECT 1 FROM listing_generation_jobs WHERE batch_id=? AND state IN ('awaiting_sources','queued','running')",(bid,)).fetchone():
                    raise HTTPException(409,'请先结束采集或填充再修改来源价格')
                rows = [copy.deepcopy(r) if r['platform_sku'] in data.amazon_costs else r for r in rows]
                for record in apply_costs(basis,rows,old_map,latest,data.amazon_costs):
                    event(db,bid,request,ACTION,record)
            from .listing_variants import plan, synchronize_types, context
            # Re-plan complete families, including unedited siblings, without touching other products.
            affected = {r['listing_id'] for r in rows if data.version != doc['version']
                        or r != old_map[r['platform_sku']] or r['platform_sku'] in data.amazon_costs}
            group_basis = dict(basis, items=[i for i in basis['items'] if i['listing_id'] in affected])
            group = [copy.deepcopy(r) for r in rows if r['listing_id'] in affected]
            group_context=context(db,group,group_basis,data.version)
            rule_changes=normalize_titles(db,group,group_basis,latest,data.version,
                                          schemas=group_context['schemas'], sources=group_context['sources'])
            preferred={}
            for r in group:
                if r['product_type']!=old_map[r['platform_sku']]['product_type']:
                    lid=r['listing_id']
                    if lid in preferred and preferred[lid]!=r['product_type']:
                        raise HTTPException(422,'同一商品的子变体只能选择一个沃尔玛商品类型')
                    preferred[lid]=r['product_type']
            try:
                synchronize_types(group,latest,group_context['history'],preferred)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None
            variant_groups=plan(group,group_basis,latest=latest,apply=True,previous=old_map,**group_context)
            planned = {r['platform_sku']: r for r in group}
            rows = [planned.get(r['platform_sku'], r) for r in rows]
            if data.version!=doc['version'] and latest:
                raise HTTPException(409,'已有提交记录的批次不能切换规格版本，请保留原版本')
            raw=encoded(rows)
            if len(raw.encode())>12*1024*1024:
                raise HTTPException(413,'上架资料过大，请拆分批次')
            if data.amazon_costs or rows != old or data.version!=doc['version']:
                from .incremental import save_rows
                changed = [r for r in rows if r != old_map[r['platform_sku']]]
                if not save_rows(db, doc, rows, changed, now(), version=data.version, previous=old):
                    raise HTTPException(409,'草稿版本已变化，请刷新后重试')
                edited_revision = doc['revision'] + 1
                changed_ids = {r['listing_id'] for r in changed}
                event(db,bid,request,'edit',{'revision':edited_revision,
                    'before':[old_map[r['platform_sku']] for r in changed], 'after':changed,
                    'rule_changes':rule_changes,'variant_rules':{g['listing_id']:g['rule_mappings']
                        for g in variant_groups if g['listing_id'] in changed_ids}})
        changed_skus = {r['platform_sku'] for r in changed} | data.amazon_costs.keys()
        return doc, rows, edited_revision, latest, feedback_scope(old_map, rows, affected), changed_skus, basis_store['id']

    @router.patch('/draft-stock')
    @retry_transaction
    def draft_stock(bid: str, data: DraftStock, request: Request):
        """仅修改所选草稿库存。不生成平台请求或重新构造整批编辑器。"""
        started = time.monotonic()
        selected = set(data.skus)
        with catalog.connect() as db:
            write_lock(db, batch_id=bid)
            acquired = time.monotonic()
            batch(db, bid, status_only=True)
            doc = db.execute("""SELECT batch_id,version,revision,rows_json,validation_json,updated_at
                FROM live_listing_documents WHERE batch_id=?""", (bid,)).fetchone()
            if not doc:
                raise HTTPException(409, '请先准备上架资料')
            revision_check(doc, data.revision)
            rows = json.loads(doc['rows_json'])
            targets = [row for row in rows if row['platform_sku'] in selected]
            if len(targets) != len(selected) or len(selected) != len(data.skus):
                raise HTTPException(422, '请选择本批次中不重复的 SKU')
            latest = latest_results(db, bid)
            if any(latest.get(sku, {}).get('status', 'unsubmitted') not in DRAFT_EDITABLE for sku in selected):
                raise HTTPException(409, '已发布的商品不能通过预上架草稿修改')
            changed = {r['platform_sku']: r.get('target_stock') for r in targets
                       if r.get('target_stock') != data.quantity}
            revision, updated = doc['revision'], doc['updated_at']
            if changed:
                previous_rows = rows
                rows = [dict(r, target_stock=data.quantity) if r['platform_sku'] in changed else r for r in rows]
                # 32 bytes exceeds the longest legal target_stock member including the comma.
                if (len(doc['rows_json'].encode()) + 32 * len(changed) > 12*1024*1024
                        and len(encoded(rows).encode()) > 12*1024*1024):
                    raise HTTPException(413, '上架资料过大，请拆分批次')
                revision += 1
                updated = now()
                # Keep field hints, never transfer a previous submission authorization.
                previous = json.loads(doc['validation_json'])
                hints = previous.get('rows', {})
                for sku in changed.keys() & hints.keys():
                    result = hints[sku]
                    result['errors'] = [e for e in result.get('errors', []) if e.get('path') != 'target_stock']
                    result.update(valid=False, diagnostic_only=True)
                feedback = dict(advisory=True, revision=revision, rows=hints,
                                image_rechecks=previous.get('image_rechecks', {}))
                from .incremental import save_rows
                if not save_rows(db, doc, rows, [r for r in rows if r['platform_sku'] in changed],
                                 updated, validation=encoded(feedback), previous=previous_rows):
                    raise HTTPException(409,'草稿版本已变化，请刷新后重试')
                event(db, bid, request, 'draft_stock', dict(revision=revision, before=changed, quantity=data.quantity))
        finished = time.monotonic()
        timing = f'lock;dur={(acquired-started)*1000:.1f}, stock;dur={(finished-acquired)*1000:.1f}'
        if finished - started >= 1:
            logging.warning('Listing stock: batch=%s rows=%d %s', bid, len(selected), timing)
        return JSONResponse(dict(revision=revision, updated_at=updated, changed=list(changed)),
                            headers={'Server-Timing': timing})

    @router.post('/remove-sku')
    def remove_sku(bid: str, data: RemoveSku | RemoveSkus, request: Request):
        from .listing_remove_sku import remove
        with catalog.connect() as db:
            write_lock(db, batch_id=bid)
            record = batch(db, bid)
            doc = document(db, bid)
            revision_check(doc, data.revision)
            remove(db, record, doc, data.skus if isinstance(data, RemoveSkus) else [data.platform_sku], request)
            updated = public_document(db, bid)
        return editor_response(updated, request)

    @router.post('/fill-keepa-prices')
    def fill_keepa_prices(bid: str, data: KeepaFill, request: Request):
        from .listing_keepa import fill_missing
        return fill_missing(catalog, bid, data.revision, data.skus, request)

    @router.post('/fill-missing-stock')
    def fill_missing_stock(bid: str, data: FillMissingStock, request: Request):
        """核对批次、草稿版本和审核结果，一次保存缺库存行并记录操作，返回待复核的新版本。"""
        from .listing_prerequisites import validation_current
        with catalog.connect() as db:
            write_lock(db, batch_id=bid)
            batch(db, bid)
            doc = document(db, bid)
            revision_check(doc, data.revision)
            if db.execute("SELECT 1 FROM listing_generation_jobs WHERE batch_id=? AND state IN ('awaiting_sources','queued','running')", (bid,)).fetchone():
                raise HTTPException(409, '该批次正在采集或生成，请完成后再填充库存')
            store_id = json.loads(doc['basis_json'])['store']['id']
            report = json.loads(doc['validation_json'])
            if report.get('id') != data.validation_id or not validation_current(db, doc, account(db, store_id), report):
                raise HTTPException(409, '批次审核结果已变化，请重新审核后再填充库存')
            rows = json.loads(doc['rows_json'])
            eligible = missing_stock_rows(rows, report, latest_results(db, bid))
            for row in eligible:
                row['target_stock'] = data.quantity
            if eligible:
                db.execute('UPDATE walmart_listing_documents SET rows_json=?,revision=revision+1,validation_json=?,updated_at=? WHERE batch_id=?',
                           (encoded(rows), '{}', now(), bid))
                event(db, bid, request, 'fill_missing_stock', dict(quantity=data.quantity, skus=[r['platform_sku'] for r in eligible]))
            return dict(updated=len(eligible), revision=doc['revision'] + int(bool(eligible)))

    # 在缺少可核实来源报价时保存本 SKU 的人工确认及价格依据。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/verify-source-price。
    # 请求体按 PriceReview 校验，字段包括 revision、platform_sku、original_price。
    # 显式错误：409 资料正在生成，请结束后再确认；409 已发布商品不能修改验证记录；404 商品不属于当前批次。
    @router.post('/verify-source-price')
    def verify_source_price(bid: str, data: PriceReview, request: Request):
        from .listing_price_review import ACTION, eligible, review_key, reviews
        with catalog.connect() as db:
            write_lock(db, batch_id=bid);batch(db,bid);doc=document(db,bid);revision_check(doc,data.revision)
            if db.execute("SELECT 1 FROM listing_generation_jobs WHERE batch_id=? AND state IN ('queued','running')",(bid,)).fetchone():
                raise HTTPException(409,'资料正在生成，请结束后再确认')
            if latest_results(db,bid).get(data.platform_sku,{}).get('status','unsubmitted') not in DRAFT_EDITABLE:
                raise HTTPException(409,'已发布商品不能修改验证记录')
            basis=json.loads(doc['basis_json'])
            rows=json.loads(doc['rows_json'])
            row=next((r for r in rows if r['platform_sku']==data.platform_sku),None)
            if not row:
                raise HTTPException(404,'商品不属于当前批次')
            item=next(i for i in basis['items'] if i['listing_id']==row['listing_id'])
            variant=next(v for v in item['variants'] if v['platform_sku']==row['platform_sku'])
            if not eligible(item,variant):
                raise HTTPException(409,'只有缺少来源原价的提醒可以人工确认，其他来源异常请单独处理')
            audit={}
            if data.original_price is not None:
                from .amazon_pricing import display_shipping, selling_price
                from .prelisting import money
                shipping = variant.get('shipping_fee')
                if 'shipping_fee' not in variant:
                    source_item = copy.deepcopy(item)
                    display_shipping(db, {'items': [source_item]})
                    shipping = next(v['shipping_fee'] for v in source_item['variants'] if v['platform_sku'] == data.platform_sku)
                try:
                    multiplier=money(basis['multiplier'])
                    base = data.original_price + (money(shipping, zero=True) if shipping is not None else Decimal(0))
                    price=money(selling_price(base,multiplier))
                except ValueError as exc:
                    raise HTTPException(422,'计入运费并乘倍率后的售价无效：'+str(exc)) from None
                row['orderable']['price']=float(price)
                row['orderable']['msrp'] = float(suggested_msrp(price))
                audit=dict(original_price=str(data.original_price),shipping_fee=shipping,multiplier=str(multiplier),method='manual_original')
            key=review_key(basis,item,variant,row)
            if not key:
                raise HTTPException(422,'请先填写并保存有效的上架售价，再点击已验证')
            previous=reviews(db,doc).get(data.platform_sku)
            if not previous or rows!=json.loads(doc['rows_json']) or any(previous.get(k)!=v for k,v in audit.items()):
                event(db,bid,request,ACTION,dict(key=key,platform_sku=row['platform_sku'],
                    source_sku=row['source_sku'],store_id=basis['store']['id'],price=row['orderable']['price'],
                    note='人工确认当前上架售价；解除缺少来源原价限制，不改写来源证据',**audit))
                db.execute('UPDATE walmart_listing_documents SET revision=revision+1,rows_json=?,validation_json=?,updated_at=? WHERE batch_id=?',
                           (encoded(rows),'{}',now(),bid))
            return public_document(db,bid)

    # 从当前商品档案重新取得来源，并在身份和状态允许时更新草稿。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/refresh-source。
    # 请求体按 Revision 校验，字段包括 revision。
    # 显式错误：409 存在未结束的提交，请先查询处理结果。
    @router.post('/refresh-source')
    def refresh_source(bid: str,data: Revision,request: Request):
        with catalog.connect() as db:
            write_lock(db, batch_id=bid);current=batch(db,bid);doc=document(db,bid);revision_check(doc,data.revision)
            if db.execute("SELECT 1 FROM walmart_listing_attempts WHERE batch_id=? AND state IN ('queued','sending','unknown','processing')",(bid,)).fetchone():
                raise HTTPException(409,'存在未结束的提交，请先查询处理结果')
            basis=fresh_basis(catalog,db,current);latest=latest_results(db,bid)
            defaults={r['platform_sku']:r for r in default_rows(basis)}
            from .amazon_pricing import legacy_offer
            keep_price = {v['platform_sku'] for i in basis['items'] for v in i['variants'] if legacy_offer(v)}
            from .listing_stock import stock_refresher
            refresh_stock = stock_refresher(db, bid)
            variants = {v['platform_sku']: v for i in basis['items'] for v in i['variants']}
            rows=json.loads(doc['rows_json'])
            for r in rows:
                if latest.get(r['platform_sku'],{}).get('status','unsubmitted') in EDITABLE:
                    refresh_stock(r, variants[r['platform_sku']])
                    if 'price' in defaults[r['platform_sku']]['orderable']:
                        r['orderable']['price']=defaults[r['platform_sku']]['orderable']['price']
                    elif r['platform_sku'] not in keep_price:
                        r['orderable'].pop('price',None)
                    from .listing_prices import fill_msrp
                    fill_msrp(r['orderable'])
            # MSRP is an editable suggestion; refreshing source prices preserves it.
            db.execute('UPDATE walmart_listing_documents SET revision=revision+1,rows_json=?,basis_json=?,validation_json=?,updated_at=? WHERE batch_id=?',
                (encoded(rows),encoded(basis),'{}',now(),bid))
            event(db,bid,request,'refresh_source',{'previous_basis':fingerprint(json.loads(doc['basis_json'])),'new_basis':fingerprint(basis)})
            return public_document(db,bid)

    # 为当前批次解析发布客户端及授权绑定，按需比对预期合作方。
    def context(request,bid,expected_partner=None):
        with catalog.connect() as db:
            b=batch(db,bid);p=json.loads(b['preview_json'])
            _,bound=binding(db,p['store']['id'],expected_partner)
        return bound,market_session(request.app.state.walmart_publisher,bound)

    # 读取上传的加拿大类目规格，限制大小并交给店铺绑定保存流程。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/canada/specifications。
    # 显式错误：413 加拿大规格文件不能超过 15 MB。
    @router.post('/canada/specifications')
    async def import_canadian_specs(bid: str, request: Request):
        admin(request)
        # Bounded streaming: a large file cannot exhaust worker memory.
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 15 * 1024 * 1024:
                raise HTTPException(413, '加拿大规格文件不能超过 15 MB')
        from .concurrency import background_call
        return await background_call(persist_canadian_specs, bid, request, bytes(raw))

    # 校验加拿大规格包后写入该店铺缓存，并处理现有草稿的规格版本。
    def persist_canadian_specs(bid, request, raw):
        try:
            from .walmart_canada import import_specs
            bundle = import_specs(json.loads(raw))
        except (ValueError, RecursionError, WalmartError) as exc:
            raise HTTPException(422, str(exc) if isinstance(exc, WalmartError) else '规格文件不是有效 JSON') from None
        with catalog.connect() as db:
            write_lock(db, batch_id=bid); current=batch(db,bid)
            sid=json.loads(current['preview_json'])['store']['id']
            write_lock(db, f'walmart-submit-store:{sid}')
            _,bound=binding(db,sid)
            if market_of(bound) != 'CA':
                raise HTTPException(409,'仅加拿大店铺可以导入加拿大官方规格')
            doc=document(db,bid)
            if db.execute("SELECT 1 FROM listing_generation_jobs WHERE store_id=? AND state IN ('queued','running','awaiting_sources')",(sid,)).fetchone():
                raise HTTPException(409,'请等待当前生成任务结束后再导入规格')
            if db.execute('SELECT 1 FROM walmart_listing_attempts WHERE batch_id=?',(bid,)).fetchone():
                raise HTTPException(409,'已提交的批次不能切换规格，请新建预上架批次')
            existing=cache_value(db,bound,'ca_bundle') or {}
            if existing.get('version')==bundle['version']:
                bundle['specs']={**existing.get('specs',{}),**bundle['specs']}
            from .walmart_canada import bundle_digest
            bundle['digest']=bundle_digest(bundle)
            bundle['source']={'kind':'store_import'}
            if len(encoded(bundle).encode()) > 15 * 1024 * 1024:
                raise HTTPException(413,'店铺加拿大规格总量不能超过 15 MB，请按需导入')
            cache_put(db,bound,'ca_bundle',bundle)
            # Cached validation must observe the new canonical spec, even when
            # the official version string did not change.
            db.execute('DELETE FROM walmart_listing_metadata WHERE store_id=? AND partner_id=? AND kind IN (\'taxonomy\',\'spec\')',
                       (sid,bound['partner_id']))
            for pt,schema in bundle['specs'].items():
                cache_put(db,bound,'spec',schema,bundle['version'],pt)
            from .walmart_canada import taxonomy as ca_taxonomy
            cache_put(db,bound,'taxonomy',taxonomy_options(ca_taxonomy(bundle)))
            db.execute('UPDATE walmart_listing_documents SET version=?,revision=revision+1,validation_json=?,updated_at=? WHERE batch_id=?',
                       (bundle['version'],'{}',now(),bid))
            event(db,bid,request,'import_canada_specs',{'version':bundle['version'],'product_types':sorted(bundle['specs'])})
            return public_document(db,bid)

    # 取得目标店铺当前可用的正式商品类型树，优先使用适配的缓存。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/taxonomy。
    # 显式错误：409 店铺绑定已变化，请刷新。
    @router.post('/taxonomy')
    def taxonomy(bid: str,request: Request):
        try:
            bound,session=context(request,bid)
            with catalog.connect() as db:
                value=cache_value(db,bound,'taxonomy',age=3600)
            if value is None:
                with session as remote:
                    value=taxonomy_options(remote.taxonomy())
                with catalog.connect() as db:
                    write_lock(db, 'walmart-submit-store:' + str(bound['store_id']));_,current=binding(db,bound['store_id'])
                    if current['revision']!=bound['revision']:
                        raise HTTPException(409,'店铺绑定已变化，请刷新')
                    cache_put(db,bound,'taxonomy',value)
            return {'items':value}
        except (WalmartError,VaultError) as exc:
            raise HTTPException(400,str(exc)) from None

    # 按商品行和类目读取正式规格，用于字段编辑与本地校验。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/spec。
    # 请求体按 ListingRow 校验，字段包括 platform_sku、listing_id、source_sku、product_type、fulfillment_center_id、variant_manual。
    # 显式错误：409 SKU 不属于该批次；422 请选择实际沃尔玛类目，请先获取类目列表；409 店铺绑定已变化，请刷新。
    @router.post('/spec')
    def spec(bid: str,data: ListingRow,request: Request):
        try:
            bound,session=context(request,bid)
            with catalog.connect() as db:
                doc=document(db,bid)
                if data.platform_sku not in {r['platform_sku'] for r in json.loads(doc['rows_json'])}:
                    raise HTTPException(409,'SKU 不属于该批次')
                types=cache_value(db,bound,'taxonomy',age=3600)
                if not types or data.product_type not in {t['name'] for t in types}:
                    raise HTTPException(422,'请选择实际沃尔玛类目，请先获取类目列表')
                value=cache_value(db,bound,'spec',doc['version'],data.product_type,age=86400)
            if value is None:
                with session as remote:
                    value=normalize_spec(remote.spec(data.product_type,doc['version']),data.product_type,doc['version'])
                with catalog.connect() as db:
                    write_lock(db, 'walmart-submit-store:' + str(bound['store_id']));_,current=binding(db,bound['store_id'])
                    if current['revision']!=bound['revision']:
                        raise HTTPException(409,'店铺绑定已变化，请刷新')
                    cache_put(db,bound,'spec',value,doc['version'],data.product_type)
            return dict(sections=sections(value,data.product_type),digest=fingerprint(value),labels=LABELS)
        except (WalmartError,VaultError) as exc:
            raise HTTPException(400,str(exc)) from None

    # 查询当前绑定的可用发货节点并返回统一格式。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/nodes。
    # 显式错误：409 店铺绑定已变化，请刷新。
    @router.post('/nodes')
    def nodes(bid: str,request: Request):
        try:
            bound,session=context(request,bid)
            with catalog.connect() as db:
                value=cache_value(db,bound,'nodes',age=3600)
            if value is None:
                with session as remote:
                    raw=remote.nodes()
                value=normalize_nodes(raw)
                with catalog.connect() as db:
                    write_lock(db, 'walmart-submit-store:' + str(bound['store_id']));_,current=binding(db,bound['store_id'])
                    if current['revision']!=bound['revision']:
                        raise HTTPException(409,'店铺绑定已变化，请刷新')
                    cache_put(db,bound,'nodes',value)
            return {'items':value}
        except (WalmartError,VaultError) as exc:
            raise HTTPException(400,str(exc)) from None

    # 校验本次勾选的 SKU 集合并返回保存后的逐行结果及复检状态。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/validate。
    # 请求体按 ValidationSelection 校验，字段包括 revision、skus。
    # 使用当前绑定和规格进行校验，按批次保存并返回最新文档。该调用不会向平台创建 feed。
    @router.post('/validate')
    def validate(bid: str,data: ValidationSelection,request: Request, compact: bool = False):
        try:
            bound,session=context(request,bid)
            with session as remote:
                report=validate_document(catalog,bid,data.revision,remote,bound,allow_generation=False,skus=data.skus,
                                         take_over_waiting_repair=data.take_over_waiting_repair, retry_unchanged=data.retry_unchanged)
            with catalog.connect() as db:
                event(db,bid,request,'validate',{'valid_count':report['valid_count'],'revision':data.revision,'skus':data.skus,'retry_unchanged':data.retry_unchanged})
                saved = public_document(db,bid,retry_validation_id=report['id'] if data.retry_unchanged else None)
            if compact:
                compact_editor_document(saved)
            return editor_response(saved, request)
        except (WalmartError,VaultError) as exc:
            raise HTTPException(400,str(exc)) from None

    # 按请求标识、版本和绑定核对选中行，落库发送记录后才调用平台并返回尝试。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/submit。
    # 请求体按 Submit 校验，字段包括 revision、validation_id、request_key、skus、confirm_store_id、confirm_partner_id。
    # 显式错误：409 提交请求编号已使用且参数不同，请刷新；409 请求编号冲突；409 资料、规格或店铺配置已变化，请重新校验。
    # 管理员用 request_key 标识本次写请求。相同参数重试返回原尝试，换批次或换参数复用同一键会返回 409。
    @router.post('/submit')
    def submit(bid: str,data: Submit,request: Request):
        from .listing_submit_queue import enqueue, claim as claim_next, deliver, receipt, submit_lock
        admin(request)
        request_hash=fingerprint(data.model_dump(mode='json', exclude_none=True))
        def existing(db):
            prior=db.execute('SELECT * FROM walmart_listing_attempts WHERE request_key=?',(str(data.request_key),)).fetchone()
            if prior:
                if prior['batch_id']!=bid or prior['request_hash']!=request_hash:
                    raise HTTPException(409,'提交请求编号已使用且参数不同，请刷新')
                return receipt(db,prior)

        with catalog.connect() as db:
            prior=existing(db)
            if prior:
                return prior
        try:
            bound,_=context(request,bid)
            with market_session(request.app.state.walmart_publisher,bound,writing=True) as remote:
                # Retry planning only. Never repeat an enqueue, claim or remote POST.
                for turn in range(2):
                    if catalog.postgres:
                        with catalog.connect() as snapshot:
                            read_snapshot(snapshot)
                            prior=existing(snapshot)
                            if prior:
                                return prior
                            chosen,groups,report,lids,retries=prepare_submission(snapshot,bid,data,bound)
                            versions, sources = submission_versions(snapshot,bid,bound,lids,data.skus,retries)
                    with catalog.connect() as db:
                        timer=time.monotonic()
                        submit_lock(db,bid,bound['store_id'],data.request_key)
                        timer=submit_timing('lock_wait',timer,bid,len(data.skus))
                        prior=existing(db)
                        if prior:
                            return prior
                        if catalog.postgres:
                            locked_versions, live_sources = submission_versions(db,bid,bound,lids,data.skus,retries)
                            if versions != locked_versions:
                                if turn==0:
                                    continue
                                raise HTTPException(409,'提交期间资料或审核记录发生变化，请刷新后重试')
                            if sources != live_sources:
                                # 巡价不是草稿修改。重新核对身份、品牌和黑名单，仍提交原校验载荷。
                                if turn == 0:
                                    continue
                                chosen,groups,report,_,_=prepare_submission(db,bid,data,bound)
                            from .listing_prerequisites import resource_digest
                            if resource_digest(db,bound)!=report['resources_digest']:
                                raise HTTPException(409,'店铺配置或编码资料发生变化，请重新校验')
                        else:
                            chosen,groups,report,_,_=prepare_submission(db,bid,data,bound)
                        assert_not_sending(db,bound['store_id'],skus=data.skus,submitting_batch=bid)
                        timer=submit_timing('recheck',timer,bid,len(data.skus))
                        aid=enqueue(db,bid,bound,data,request_hash,chosen,groups,report,request)
                        promoted = {g['listing_id']: g['promoted'] for g in groups if g.get('promoted')}
                        if promoted:
                            draft = document(db,bid)
                            rows = json.loads(draft['rows_json'])
                            changed = set()
                            for row in rows:
                                if row['listing_id'] in promoted:
                                    primary = row['platform_sku'] == promoted[row['listing_id']]
                                    value = 'Yes' if primary else 'No'
                                    if row['visible'].get('isPrimaryVariant') != value:
                                        changed.add(row['platform_sku'])
                                        row['visible']['isPrimaryVariant'] = value
                            checks = retain_unchanged_checks(json.loads(draft['validation_json']),
                                                            draft['revision']+1, changed, {})
                            db.execute("""UPDATE walmart_listing_documents SET rows_json=?,revision=revision+1,
                                          validation_json=?,updated_at=? WHERE batch_id=?""", (encoded(rows),encoded(checks),now(),bid))
                            event(db,bid,request,'promote_selected_primary',promoted)
                        timer=submit_timing('enqueue',timer,bid,len(data.skus))
                        entry=claim_next(db,expected=aid,store_locked=True)
                        submit_timing('claim',timer,bid,len(data.skus))
                    break
                if entry:
                    deliver(request.app,entry,remote)
                with catalog.connect() as db:
                    return receipt(db,attempt(db,bid,aid))
        except (WalmartError,VaultError) as exc:
            raise HTTPException(400,str(exc)) from None

    # 对指定提交尝试重新读取平台处理及商品发布结果。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/attempts/{aid}/refresh。
    @router.post('/attempts/{aid}/refresh')
    def refresh(bid: str,aid: str,request: Request):
        admin(request)
        return refresh_attempt(catalog,bid,aid,request)

    # 在远端结果不确定时手动关联已核实的 feed，使原尝试可继续追踪。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/walmart/attempts/{aid}/reconcile。
    # 请求体按 Reconcile 校验，字段包括 feed_id。
    # 显式错误：409 只有结果未知且尚未关联编号的请求可关联原沃尔玛批次；409 沃尔玛批次文件名与本次提交编号不匹配，不能将旧批次冒认为本次提交；409 原批次商品清单不完整或与本次 SKU 不一致，未关联；请等待平台返回完整明细。
    @router.post('/attempts/{aid}/reconcile')
    def reconcile(bid: str,aid: str,data: Reconcile,request: Request):
        admin(request)
        with catalog.connect() as db:
            a=attempt(db,bid,aid)
        if a['state'] not in ('sending','unknown') or a['feed_id']:
            raise HTTPException(409,'只有结果未知且尚未关联编号的请求可关联原沃尔玛批次')
        try:
            bound,_=context(request,bid,a['partner_id'])
            with market_session(request.app.state.walmart_publisher,bound) as remote:
                metadata=verify_feed_owner(remote,data.feed_id,a['partner_id'])
                if metadata.get('fileName') != f'jiwu-{aid}.json':
                    raise HTTPException(409,'沃尔玛批次文件名与本次提交编号不匹配，不能将旧批次冒认为本次提交')
                response,details=read_feed(remote,data.feed_id)
                expected={r['platform_sku'] for r in json.loads(a['rows_json'])}
                if {r.get('sku') for r in details}!=expected or response.get('itemsReceived')!=len(expected):
                    raise HTTPException(409,'原批次商品清单不完整或与本次 SKU 不一致，未关联；请等待平台返回完整明细')
            with catalog.connect() as db:
                write_lock(db, batch_id=bid);current=attempt(db,bid,aid)
                if current['feed_id'] or current['state'] not in ('sending','unknown'):
                    raise HTTPException(409,'该请求已被其他操作处理，请刷新')
                duplicate=db.execute('SELECT 1 FROM walmart_listing_attempts WHERE store_id=? AND feed_id=?',(a['store_id'],data.feed_id)).fetchone()
                if duplicate:
                    raise HTTPException(409,'该沃尔玛批次编号已经关联其他提交')
                db.execute("UPDATE walmart_listing_attempts SET state='processing',feed_id=?,message=?,updated_at=? WHERE id=?",(data.feed_id,'已关联原沃尔玛批次，请查询处理结果',now(),aid))
                from .listing_result_worker import enqueue
                enqueue(db,aid,getattr(request.state,'user',{}).get('id'))
                event(db,bid,request,'reconcile',{'attempt_id':aid,'feed_id':data.feed_id})
            return refresh_attempt(catalog,bid,aid,request)
        except (WalmartError,VaultError) as exc:
            raise HTTPException(400,str(exc)) from None

    return router


# 人工补录远端 feed 时先确认归属，避免把其他店铺或提交的结果套到当前尝试。
# 按合作方及 feed 记录核实人工关联的远端提交属于当前店铺。
def verify_feed_owner(remote, feed_id, partner_id):
    records=remote.feed_owner(feed_id).get('results',{}).get('feed',[])
    same=[r for r in records if r.get('feedId')==feed_id]
    canada = getattr(remote,'marketplace','US') == 'CA'
    # Canadian identity is the bound OAuth client hash, not a Walmart Partner ID.
    # The authenticated feed API scopes results to that seller; callers also
    # check the original request filename and the complete SKU list on recovery.
    if len(same)!=1 or (not canada and str(same[0].get('partnerId'))!=partner_id) or same[0].get('feedType')!=('MP_ITEM_INTL' if canada else 'MP_ITEM'):
        raise WalmartError('沃尔玛批次编号不属于该店铺的商品上架请求，已阻止关联或查询')
    return same[0]


# feed 可包含多个 SKU 和多页处理结果，读取明细后按各行匹配，避免批次级状态遮盖具体的商品失败。
# 分页读取 feed 的逐项处理结果，核对每页确属同一 feed。
def read_feed(remote, feed_id):
    summary=None;details=[];offset=0
    while True:
        page=remote.feed(feed_id,offset)
        if page.get('feedId')!=feed_id:
            raise WalmartError('沃尔玛返回了其他批次的处理结果，已阻止写入')
        rows=page.get('itemDetails',{}).get('itemIngestionStatus',[])
        if not isinstance(rows,list) or not all(isinstance(r,dict) for r in rows):
            raise WalmartError('沃尔玛逐项处理结果格式异常')
        summary=summary or page
        details.extend(rows)
        received=page.get('itemsReceived')
        if not isinstance(received,int) or received<0 or received>1000:
            raise WalmartError('沃尔玛批次商品数量异常，未更新状态')
        if len(details)>=received or len(rows)<getattr(remote,'feed_page_size',1000):
            break
        offset+=len(rows)
        if offset>1000:
            raise WalmartError('沃尔玛分页结果超出批次范围')
    skus=[r.get('sku') for r in details]
    if len(skus)!=len(set(skus)):
        raise WalmartError('沃尔玛返回重复 SKU，无法确认完整性')
    return summary,details


# 为本次尝试取得查询锁后刷新远端结果，结束时释放查询权。
def refresh_attempt(catalog,bid,aid,request,*,inventory_mode: Literal["manual","initial","read"]="manual"):
    token=uuid.uuid4().hex
    with catalog.connect() as db:
        owner=db.execute('SELECT store_id FROM walmart_listing_attempts WHERE batch_id=? AND id=?',(bid,aid)).fetchone()
        if not owner:
            raise HTTPException(404, '提交记录不存在')
        store_id=owner['store_id']
        poll_lock(db,store_id,aid)
        if not db.execute('SELECT 1 FROM walmart_listing_attempts WHERE batch_id=? AND id=? AND store_id=?',
                          (bid,aid,store_id)).fetchone():
            raise HTTPException(404, '提交记录不存在')
        prior=db.execute('SELECT * FROM walmart_listing_polls WHERE attempt_id=?',(aid,)).fetchone()
        if prior and prior['started_at']>time.time()-180:
            raise HTTPException(409,'此提交记录正在查询，请稍后刷新')
        db.execute('''INSERT INTO walmart_listing_polls VALUES(?,?,?) ON CONFLICT(attempt_id)
            DO UPDATE SET token=excluded.token,started_at=excluded.started_at''',(aid,token,int(time.time())))
    try:
        return _refresh_attempt(catalog,bid,aid,request,token,inventory_mode=inventory_mode)
    finally:
        with catalog.connect() as db:
            poll_lock(db,store_id,aid)
            db.execute('DELETE FROM walmart_listing_polls WHERE attempt_id=? AND token=?',(aid,token))


# 为已提交行确定当前目标库存及其来源依据。
def inventory_target(catalog,row,*,db=None):
    """Before a stock PUT, reread the exact SKU's current source, never another row."""
    from contextlib import nullcontext
    with (catalog.connect() if db is None else nullcontext(db)) as db:
        stored=db.execute('SELECT data_json FROM listings WHERE id=?',(row['listing_id'],)).fetchone()
        current=db.execute('SELECT data_json FROM current_listings WHERE id=?',(row['listing_id'],)).fetchone()
    if not stored or not current:
        raise WalmartError('商品来源已不存在，暂停库存写入')
    source=json.loads(stored[0]);item=json.loads(current[0])
    if row.get('target_stock') is not None:
        candidates=item.get('variants') or [item]
        if len([v for v in candidates if v['sku']==row['source_sku']])!=1:
            raise WalmartError('库存来源 SKU 不匹配，暂停写入')
        quantity=row['target_stock']
        if type(quantity) is not int or not 0<=quantity<=999999999:
            raise WalmartError('目标库存必须为 0 到 999999999 的整数')
        return quantity
    if item['source'] in ('GigaB2B', 'GigaB2B_CA', 'Saleyee'):
        if item['source'] == 'Saleyee':
            from .saleyee_prelisting import prepare
        else:
            from .giga_prelisting import prepare
        if item['sku']!=row['source_sku']:
            raise WalmartError('库存来源 SKU 不匹配，暂停写入')
        variants,_,_=prepare(item,source,Decimal('1'))
        stock=variants[0]['stock']
    else:
        candidates=item.get('variants') or [item]
        matched=[v for v in candidates if v['sku']==row['source_sku']]
        stock=matched[0]['stock'] if len(matched)==1 else None
    if str(stock) not in ('0','10'):
        raise WalmartError('该 SKU 当前库存未知或不符合 0 / 10 规则，暂停写入')
    return int(stock)


def initial_inventory_result(catalog, remote, a, row, poll_token, mode):
    """同步加拿大新商品的首次库存。写前持久化发送意图，进程中断后只回读，避免重复补货。"""
    sku=row['platform_sku']
    key=(a['store_id'],a['partner_id'],sku)
    node=row['fulfillment_center_id']
    target=row['stock']

    def checked_record(db):
        """在写锁内核对本次查询租约、最新 SKU 归属和店铺绑定，再读取首次库存记录。"""
        nonlocal retry
        lease=db.execute('SELECT token FROM walmart_listing_polls WHERE attempt_id=?',(a['id'],)).fetchone()
        claim=db.execute('SELECT attempt_id FROM walmart_listing_claims WHERE store_id=? AND platform_sku=?',
                         (a['store_id'],sku)).fetchone()
        if not lease or lease['token']!=poll_token:
            raise HTTPException(409,'库存查询租约已变化，请稍后刷新')
        if not claim or claim['attempt_id']!=a['id']:
            retry=False
            raise WalmartError('库存同步已停止：查询或 SKU 归属已变化')
        _,bound=binding(db,a['store_id'],a['partner_id'],include_spec=False)
        if market_of(bound)!='CA' or bound['revision']!=a['binding_revision']:
            retry=False
            raise WalmartError('库存同步已停止：店铺绑定版本已变化')
        return db.execute('SELECT state,target FROM walmart_initial_inventory WHERE store_id=? AND partner_id=? AND platform_sku=?',key).fetchone()

    def read_amount():
        """核对平台回读的 SKU 和实际数量，防止异常响应触发补货。"""
        try:
            item=remote.inventory(sku,node)
        except WalmartError as exc:
            raise WalmartError(f'读取沃尔玛库存失败：{exc}') from exc
        quantity=item.get('quantity')
        amount=quantity.get('amount') if isinstance(quantity,dict) else None
        if item.get('sku')!=sku or type(amount) is not int or amount<0:
            raise WalmartError('库存回读 SKU 或数量无效')
        return amount

    retry=True
    try:
        with catalog.connect() as db:
            poll_lock(db,a['store_id'],a['id'],sku=sku)
            record=checked_record(db)
        if record and record['state']=='verified':
            return dict(stock_verified=True,stock_message=f"首次库存已核验：{record['target']}")
        if record:
            target=record['target']
        if read_amount()!=target:
            if mode=='read' and not record:
                return dict(stock_verified=False,stock_sync_pending=True,stock_message='首次库存待同步，后台将按刊登数量处理')
            if record and mode!='manual':
                retry=False
                raise WalmartError('首次库存写入结果待确认，请核对当前可售量后在批次中手动同步')
            if inventory_target(catalog,row)!=target:
                retry=False
                raise WalmartError('当前来源库存与刊登目标不一致，请核对库存后手动处理')
            with catalog.connect() as db:
                poll_lock(db,a['store_id'],a['id'],sku=sku)
                checked_record(db)
                from .sku_operations import busy
                if busy(db, a['store_id'], [sku]):
                    raise WalmartError('该商品有其他操作待确认')
                db.execute('UPDATE walmart_listing_polls SET started_at=? WHERE attempt_id=? AND token=?',
                           (int(time.time()),a['id'],poll_token))
                db.execute("""INSERT INTO walmart_initial_inventory VALUES(?,?,?,?,?,'sent')
                    ON CONFLICT(store_id,partner_id,platform_sku) DO UPDATE SET
                    attempt_id=excluded.attempt_id,target=excluded.target,state='sent'""",(*key,a['id'],target))
            try:
                remote.set_inventory(sku,target,node)
            except InventoryWriteRateLimited:
                # 只有明确拒绝才撤销本次发送意图；此前已有不确定写入时保留原保护。
                if not record:
                    with catalog.connect() as db:
                        poll_lock(db,a['store_id'],a['id'],sku=sku)
                        checked_record(db)
                        db.execute("DELETE FROM walmart_initial_inventory WHERE store_id=? AND partner_id=? AND platform_sku=? AND attempt_id=? AND state='sent'",(*key,a['id']))
                raise
            except WalmartError as exc:
                raise WalmartError(f'首次库存写入未确认：{exc}') from exc
            if read_amount()!=target:
                raise WalmartError('首次库存已发送，等待平台回读确认')
        with catalog.connect() as db:
            poll_lock(db,a['store_id'],a['id'],sku=sku)
            checked_record(db)
            db.execute("""INSERT INTO walmart_initial_inventory VALUES(?,?,?,?,?,'verified')
                ON CONFLICT(store_id,partner_id,platform_sku) DO UPDATE SET state='verified'""",(*key,a['id'],target))
        return dict(stock_verified=True,stock_message=f'首次库存已核验：{target}')
    except WalmartError as exc:
        return dict(stock_verified=False,stock_sync_pending=retry,stock_message=str(exc))


# 持有查询权时合并逐 SKU 的接收、发布和必要库存结果并保存。
def _refresh_attempt(catalog,bid,aid,request,poll_token,*,inventory_mode: Literal["manual","initial","read"]="manual"):
    with catalog.connect() as db:
        a=attempt(db,bid,aid)
        if not a['feed_id']:
            raise HTTPException(409,'没有沃尔玛批次编号，结果未知；请在卖家中心核对并关联原批次，不能直接重提')
        _,bound=binding(db,a['store_id'],a['partner_id'])
    submitted={r['platform_sku']:r for r in json.loads(a['rows_json'])}
    initial_skus={sku for sku,row in submitted.items() if market_of(bound)=='CA' and row.get('initialize_inventory')}
    lag_targets={sku:row['ca_lag_days'] for sku,row in submitted.items()
                 if market_of(bound)=='CA' and row.get('ca_lag_days') is not None}
    try:
        with market_session(request.app.state.walmart_publisher,bound,writing=inventory_mode=='manual' or (inventory_mode=='initial' and bool(initial_skus or lag_targets))) as remote:
            verify_feed_owner(remote,a['feed_id'],a['partner_id'])
            summary,details=read_feed(remote,a['feed_id'])
            indexed={r['sku']:r for r in details}
            if set(indexed)-set(submitted) or summary['itemsReceived']>len(submitted):
                raise WalmartError('沃尔玛批次 SKU 与本地记录不一致，已阻止串位')
            results=json.loads(a['results_json'])
            feed_errors=upstream_reason(summary.get('ingestionErrors',{}).get('ingestionError',[]))
            for sku,row in submitted.items():
                with catalog.connect() as db:
                    poll_lock(db,a['store_id'],aid,sku=sku)
                    lease=db.execute('SELECT token FROM walmart_listing_polls WHERE attempt_id=?',(aid,)).fetchone()
                    if not lease or lease['token']!=poll_token:
                        raise WalmartError('查询任务归属已变化，暂停库存写入，请重新查询')
                    db.execute('UPDATE walmart_listing_polls SET started_at=? WHERE attempt_id=?',(int(time.time()),aid))
                detail=indexed.get(sku)
                if not detail:
                    # Absence is not evidence that an item failed; never make it retryable.
                    results[sku]=dict(status='processing',message='沃尔玛尚未返回该 SKU 的完整处理结果',errors=feed_errors)
                    if summary.get('feedStatus')=='ERROR' and feed_errors:
                        results[sku]=dict(status='failed',message='沃尔玛批次处理失败，请按错误提示修正',errors=feed_errors)
                    continue
                status=detail.get('ingestionStatus')
                errors=publication_errors((detail.get('ingestionErrors') or {}).get('ingestionError',[]))
                if status in ('DATA_ERROR','SYSTEM_ERROR','TIMEOUT_ERROR'):
                    results[sku]=dict(status='failed',ingestion_status=status,message='商品处理失败，可以修改资料后重新校验、重试',errors=errors or feed_errors)
                    continue
                if status!='SUCCESS':
                    results[sku]=dict(status='processing',message='沃尔玛正在处理或进行合规审核，请稍后查询',errors=errors)
                    continue
                # Publication is independent of source freshness and inventory synchronization.
                previous=normalize_saved_result(results.get(sku,{}))
                stock_done=previous.get('stock_verified') is True
                try:
                    results[sku]=lookup_publication(remote,sku,errors,previous) | dict(stock_verified=stock_done,
                        wpid=detail.get('wpid',''),item_id=detail.get('itemid',''))
                except WalmartError as exc:
                    if previous.get('status') == 'unpublished':
                        results[sku]=previous | {'status_check_error':str(exc)}
                    else:
                        results[sku]=dict(status='unknown',message='资料已接收，平台发布状态暂未核实：'+str(exc),
                                          errors=errors or previous.get('errors',[]),stock_verified=stock_done,
                                          stock_message=previous.get('stock_message',''))
                    continue
                if sku in initial_skus:
                    results[sku].update(initial_inventory_result(catalog,remote,a,row,poll_token,inventory_mode))
                    continue
                try:
                    if not stock_done:
                        with catalog.connect() as db:
                            claim=db.execute('SELECT attempt_id FROM walmart_listing_claims WHERE store_id=? AND platform_sku=?',(a['store_id'],sku)).fetchone()
                        if not claim or claim['attempt_id']!=aid:
                            # Historical attempts stay readable but cannot overwrite a newer retry's stock.
                            results[sku]['stock_message']='此 SKU 已有较新提交，本历史记录不再写入库存'
                            continue
                        target=inventory_target(catalog,row)
                        node=row['fulfillment_center_id']
                        inventory=remote.inventory(sku,node)
                        if inventory.get('sku')!=sku:
                            raise WalmartError('库存回读 SKU 与请求不一致，暂停写入')
                        # A GET can take time; recheck source and ownership immediately
                        # before a potentially consequential inventory PUT.
                        with catalog.connect() as db:
                            poll_lock(db,a['store_id'],aid,sku=sku)
                            from .sku_operations import busy
                            if busy(db, a['store_id'], [sku]):
                                raise WalmartError('该商品有其他操作待确认')
                            lease=db.execute('SELECT token FROM walmart_listing_polls WHERE attempt_id=?',(aid,)).fetchone()
                            claim=db.execute('SELECT attempt_id FROM walmart_listing_claims WHERE store_id=? AND platform_sku=?',(a['store_id'],sku)).fetchone()
                            if not lease or lease['token']!=poll_token or not claim or claim['attempt_id']!=aid:
                                raise WalmartError('查询或 SKU 归属已变化，暂停库存写入')
                            db.execute('UPDATE walmart_listing_polls SET started_at=? WHERE attempt_id=?',(int(time.time()),aid))
                            target=inventory_target(catalog,row,db=db)
                            key=(a['store_id'], a['partner_id'], sku)
                            prior = db.execute("""SELECT attempt_id,target FROM walmart_initial_inventory
                                WHERE store_id=? AND partner_id=? AND platform_sku=? AND state='sent'""", key).fetchone()
                            amount = inventory.get('quantity',{}).get('amount')
                            if prior:
                                if prior['attempt_id'] != aid or prior['target'] != amount:
                                    raise WalmartError('上次库存写入待核对，请先核实平台库存，暂不重复发送')
                                db.execute("""UPDATE walmart_initial_inventory SET state='verified'
                                    WHERE store_id=? AND partner_id=? AND platform_sku=?""", key)
                            send = amount != target and inventory_mode == 'manual'
                            if send:
                                db.execute("""INSERT INTO walmart_initial_inventory VALUES(?,?,?,?,?,'sent')
                                    ON CONFLICT(store_id,partner_id,platform_sku) DO UPDATE SET
                                    attempt_id=excluded.attempt_id,target=excluded.target,state='sent'""",
                                    (*key,aid,target))
                        if amount != target:
                            if not send:
                                raise WalmartError('资料已接收，库存尚未核验；请点击查询并同步库存')
                            try:
                                remote.set_inventory(sku,target,node)
                            except InventoryWriteRateLimited:
                                with catalog.connect() as db:
                                    poll_lock(db,a['store_id'],aid,sku=sku)
                                    db.execute("""DELETE FROM walmart_initial_inventory WHERE store_id=?
                                        AND partner_id=? AND platform_sku=? AND attempt_id=? AND state='sent'
                                        AND target=?""",(*key,aid,target))
                                raise
                            inventory=remote.inventory(sku,node)
                        if inventory.get('sku')!=sku or inventory.get('quantity',{}).get('amount')!=target:
                            raise WalmartError('库存写入后的回读与该 SKU 目标库存不一致，请再次同步结果')
                        if send:
                            with catalog.connect() as db:
                                poll_lock(db,a['store_id'],aid,sku=sku)
                                db.execute("""UPDATE walmart_initial_inventory SET state='verified'
                                    WHERE store_id=? AND partner_id=? AND platform_sku=? AND attempt_id=?
                                    AND target=? AND state='sent'""", (*key,aid,target))
                        stock_done=True
                    results[sku].update(stock_verified=stock_done,stock_message='库存回读已通过')
                except WalmartError as exc:
                    results[sku].update(stock_verified=stock_done,stock_message=str(exc))
            if lag_targets:
                from .canada_lag_time import sync_lag
                accepted={sku for sku,detail in indexed.items() if detail.get('ingestionStatus')=='SUCCESS'}
                sync_lag(catalog,remote,a,poll_token,lag_targets,accepted,results,inventory_mode)
            terminal=all(r.get('status') in ('failed','published','unpublished') for r in results.values())
            state='complete' if terminal else 'processing'
        with catalog.connect() as db:
            poll_lock(db,a['store_id'],aid,batch_id=bid)
            # Only update the same bound identity; never merge a response into another attempt.
            if not db.execute('SELECT 1 FROM walmart_listing_polls WHERE attempt_id=? AND token=?',(aid,poll_token)).fetchone():
                raise HTTPException(409,'查询任务已变化，请刷新')
            _,current=binding(db,a['store_id'],a['partner_id'],include_spec=False)
            if current['revision']!=bound['revision']:
                raise HTTPException(409,'查询期间店铺绑定变化，请重新查询')
            db.execute('UPDATE walmart_listing_attempts SET state=?,results_json=?,message=?,updated_at=? WHERE id=?',
                (state,encoded(results),'处理结果已更新',now(),aid))
            if listing_oss.bucket():
                listing_oss.record_results(db,aid,results)
            event(db,bid,request,'refresh_result',{'attempt_id':aid,'statuses':{s:r['status'] for s,r in results.items()}})
            return public_attempt(attempt(db,bid,aid))
    except (WalmartError,VaultError) as exc:
        raise HTTPException(400,str(exc)) from None


# 平台直接从此路由读取刊登图片；资源摘要和签名共同定位本次公开的内容。
# 注册通过摘要和签名读取刊登图片的公开端点。
def public_media_routes(catalog,storage):
    router=APIRouter()

    # 校验签名与图片发布记录后响应 GET 或 HEAD，GET 返回对应图片字节。
    # HTTP 接口 GET/HEAD /api/listing-media/{digest}/{signature}。
    # 显式错误：503 图片校验失败；503 图片暂不可用。
    @router.api_route('/api/listing-media/{digest}/{signature}', methods=['GET', 'HEAD'])
    def media(digest: str,signature: str,request: Request):
        signature, dot, extension = signature.partition('.')
        suffix = dot + extension
        if suffix and suffix not in IMAGE_SUFFIXES.values():
            raise HTTPException(404)
        if not re.fullmatch('[a-f0-9]{64}',digest) or not re.fullmatch('[a-f0-9]{64}',signature):
            raise HTTPException(404)
        try:
            if not hmac.compare_digest(signature,image_signature(digest)):
                raise HTTPException(404)
            # Only publish images explicitly referenced by a validated, submitted payload.
            with catalog.connect() as db:
                issued = db.execute('''SELECT 1 FROM listing_media_refs r
                    JOIN walmart_listing_attempts a ON a.id=r.attempt_id
                    WHERE r.digest=? LIMIT 1''',(digest,)).fetchone()
                if not issued:
                    issued=db.execute('SELECT 1 FROM walmart_listing_attempts WHERE payload_json LIKE ? LIMIT 1',('%/listing-media/'+digest+'/'+signature+'%',)).fetchone()
                row=db.execute('SELECT * FROM image_objects WHERE digest=?',(digest,)).fetchone()
                local=None if catalog.postgres else db.execute('SELECT content,mime FROM image_assets WHERE digest=?',(digest,)).fetchone()
            if not issued:
                raise HTTPException(404)
            if row and storage:
                content=storage.get(row);mime=row['mime']
            elif local:
                content=local['content'];mime=local['mime']
                if hashlib.sha256(content).hexdigest()!=digest:
                    raise HTTPException(503,'图片校验失败')
            else:
                raise HTTPException(404)
            if suffix and IMAGE_SUFFIXES.get(mime) != suffix:
                raise HTTPException(404)
            headers={'Cache-Control':'public, max-age=86400', 'ETag':'"'+digest+'"',
                     'Content-Length':str(len(content))}
            if request.headers.get('if-none-match') in (headers['ETag'], 'W/'+headers['ETag'], '*'):
                return Response(status_code=304,headers={k:v for k,v in headers.items() if k!='Content-Length'})
            return Response(b'' if request.method=='HEAD' else content,media_type=mime,headers=headers)
        except (VaultError,StorageError):
            raise HTTPException(503,'图片暂不可用') from None

    return router

"""Admin-managed real identifiers and store-scoped, verified prerequisites."""
from .walmart_markets import session as market_session
import json
import secrets
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request, Query
from pydantic import BaseModel, ConfigDict, Field

from .database import write_lock, is_postgres, resource_locks, stored_jsonb
from .prelisting import encoded, fingerprint
from .credential_vault import VaultError
from .walmart_listing_schema import identifier_errors
from .walmart_client import WalmartError


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS listing_store_preparation(
        store_id INTEGER PRIMARY KEY REFERENCES listing_stores(id),partner_id TEXT NOT NULL,
        revision INTEGER NOT NULL,data_json TEXT NOT NULL,updated_at TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS listing_real_identifiers(
        code_key TEXT PRIMARY KEY,kind TEXT NOT NULL,value TEXT NOT NULL,brand TEXT NOT NULL,
        proof TEXT NOT NULL,source_system TEXT NOT NULL,source_sku TEXT NOT NULL,
        package_key TEXT NOT NULL,actor_id INTEGER,created_at TEXT NOT NULL)''')
    db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS listing_identifier_product
        ON listing_real_identifiers(source_system,source_sku,brand,package_key) WHERE source_sku<>'' ''')
    db.execute('''CREATE TABLE IF NOT EXISTS listing_preparation_rounds(
        job_id TEXT NOT NULL REFERENCES listing_generation_jobs(id),platform_sku TEXT NOT NULL,
        round INTEGER NOT NULL,input_digest TEXT NOT NULL,state TEXT NOT NULL,
        data_json TEXT NOT NULL,updated_at BIGINT NOT NULL,
        PRIMARY KEY(job_id,platform_sku,round))''')
    db.execute('''CREATE TABLE IF NOT EXISTS listing_vision_cache(
        digest TEXT PRIMARY KEY,data_json TEXT NOT NULL,created_at BIGINT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS listing_result_tasks(
        attempt_id TEXT PRIMARY KEY REFERENCES walmart_listing_attempts(id),actor_id INTEGER,
        state TEXT NOT NULL,next_at BIGINT NOT NULL,tries INTEGER NOT NULL,
        token TEXT NOT NULL,lease_until BIGINT NOT NULL,last_error TEXT NOT NULL,
        repair_job_id TEXT NOT NULL DEFAULT '')''')
    columns = ({r[0] for r in db.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='listing_result_tasks'")}
               if is_postgres(db) else {r[1] for r in db.execute('PRAGMA table_info(listing_result_tasks)')})
    if 'repair_job_id' not in columns:
        db.execute("ALTER TABLE listing_result_tasks ADD COLUMN repair_job_id TEXT NOT NULL DEFAULT ''")
    db.execute('CREATE INDEX IF NOT EXISTS listing_result_repair_job ON listing_result_tasks(repair_job_id)')
    db.execute('''CREATE TABLE IF NOT EXISTS listing_identifier_events(
        id TEXT PRIMARY KEY,code_key TEXT NOT NULL REFERENCES listing_real_identifiers(code_key),
        actor_id INTEGER,action TEXT NOT NULL,details_json TEXT NOT NULL,at BIGINT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS listing_image_evidence(
        listing_id TEXT NOT NULL,source_sku TEXT NOT NULL,url_hash TEXT NOT NULL,
        digest TEXT NOT NULL,width INTEGER NOT NULL,height INTEGER NOT NULL,created_at BIGINT NOT NULL,
        PRIMARY KEY(listing_id,source_sku,url_hash,digest))''')
    db.execute('''CREATE TABLE IF NOT EXISTS listing_preparation_blockers(
        batch_id TEXT NOT NULL,platform_sku TEXT NOT NULL,data_json TEXT NOT NULL,
        PRIMARY KEY(batch_id,platform_sku))''')
    db.execute('INSERT INTO migrations VALUES(18) ON CONFLICT DO NOTHING')
    db.execute('''CREATE TABLE IF NOT EXISTS listing_identifier_imports(
        id TEXT PRIMARY KEY,filename TEXT NOT NULL,digest TEXT NOT NULL,brand TEXT NOT NULL,
        report_json TEXT NOT NULL,actor_id INTEGER,created_at TEXT NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS listing_identifier_available ON listing_real_identifiers(source_sku,brand,code_key)')
    db.execute('INSERT INTO migrations VALUES(19) ON CONFLICT DO NOTHING')
    from .listing_identifier_usage import initialize as initialize_usage
    initialize_usage(db)


def preparation_settings(db, bound):
    row=db.execute('SELECT * FROM listing_store_preparation WHERE store_id=?',(bound['store_id'],)).fetchone()
    if not row or row['partner_id']!=bound['partner_id']:
        return dict(revision=0,default_brand='',fulfillment_center_id='',exemptions=[])
    return {'default_brand':''} | json.loads(row['data_json']) | {'revision':row['revision']}


def resource_digest(db, bound):
    # Assignment is transactional but does not change available business evidence.
    codes=[dict(r) for r in db.execute('SELECT code_key,proof FROM listing_real_identifiers ORDER BY code_key')]
    resources=dict(settings=preparation_settings(db,bound),codes=codes)
    if dict(bound).get('marketplace')=='CA':
        from .walmart_publishing import cache_value
        bundle=cache_value(db,bound,'ca_bundle')
        from .walmart_canada import bundle_digest
        resources['canada_specs']=(bundle.get('digest') or bundle_digest(bundle)) if bundle else None
        from .canada_tax_codes import library, POLICY
        resources['canada_tax_codes'] = dict(digest=library()['digest'], policy=POLICY)
    return fingerprint(resources)


def evidence_errors(db, doc, row, item, records=None):
    record=records.get(row["platform_sku"]) if records is not None else db.execute('SELECT data_json FROM listing_preparation_blockers WHERE batch_id=? AND platform_sku=?',
                      (doc['batch_id'],row['platform_sku'])).fetchone()
    if not record:
        return []
    from .listing_legacy_status import is_legacy_issue
    from .amazon_pricing import unknown_shipper
    blockers=json.loads(record["data_json"]);issues=[]
    for blocker in blockers:
        if is_legacy_issue(blocker) or unknown_shipper(blocker.get('message')):
            continue
        if blocker.get('source_digest')!=item['source_digest']:
            continue
        if blocker.get('path')=='product_type' and blocker.get('value')!=row['product_type']:
            continue
        issues.append({k:blocker[k] for k in ('path','message')})
    return issues


def identifier_owners(rows):
    owners = {}
    for row in rows:
        code = row['identification']
        if code['mode'] == 'identifier' and code.get('value'):
            owners.setdefault(code['value'].zfill(14), set()).add((row['listing_id'], row['source_sku']))
    return owners


def identifier_ownership_errors(db,row,item,owners,source_brand,assigned_codes=None):
    identity=row['identification']
    if identity['mode']!='identifier' or not identity.get('value'):
        return []
    key=identity['value'].zfill(14);brand=row['visible'].get('brand','')
    assigned=assigned_codes.get(key) if assigned_codes is not None else db.execute('SELECT * FROM listing_real_identifiers WHERE code_key=?',(key,)).fetchone()
    errors=[]
    if assigned and (assigned['brand']!=brand or assigned['source_system']!=item['source'] or assigned['source_sku']!=row['source_sku']):
        errors.append(dict(path='identification',message='真实编码池归属与当前来源 SKU 或品牌不符，不能借用其他商品编码'))
    if len(owners.get(key, ())) > 1:
        errors.append(dict(path='identification',message='不同子 SKU 使用了同一真实编码，请按商品归属更正'))
    if source_brand and source_brand.casefold()!=str(brand).casefold() and not assigned:
        errors.append(dict(path='identification',message='来源品牌与目标品牌不同，请使用目标品牌真实编码池或已批准豁免'))
    return errors


# 只对会影响重试安全与变体分组的最新审核字段签名。
# 忽略轮询时间、展示文案和库存核验回执，避免后台无关刷新误作废用户刚完成的校验。
def validation_feedback_digest(latest):
    relevant = {}
    for sku, result in latest.items():
        status = result.get('status', 'unknown')
        row = {'attempt_id': result.get('attempt_id', ''), 'status': status}
        if status in {'failed', 'unpublished'}:
            row.update(ingestion_status=result.get('ingestion_status', ''),
                       published_status=result.get('published_status', ''),
                       errors=[{key: error.get(key, '') for key in ('code', 'message', 'original')}
                               for error in result.get('errors', []) if isinstance(error, dict)])
        relevant[sku] = row
    return fingerprint(relevant)


def feedback_by_sku(latest):
    return {sku: validation_feedback_digest({sku: result}) for sku, result in latest.items()}


def changed_feedback(report, latest):
    """A feed update affects only the corresponding SKU's validation."""
    rows = report.get('rows', {})
    previous = report.get('feedback_by_sku')
    if previous is None:
        # Legacy reports only have one digest. Unsubmitted rows have no
        # platform feedback; a previously submitted row needs fresh proof.
        if report.get('feedback_digest') == validation_feedback_digest(latest):
            return set()
        return rows.keys() & latest.keys()
    current = feedback_by_sku(latest)
    return {sku for sku in rows if previous.get(sku) != current.get(sku)}


def mark_changed_feedback(report, changed):
    for sku in changed:
        report['rows'][sku].update(valid=False, diagnostic_only=True)
    if changed:
        report['valid_count'] = sum(bool(r.get('valid')) for r in report['rows'].values())


# 对照当前文档及前置资源判断已有校验能否继续用于提交。
# 除草稿版本外，还比较店铺绑定、资源摘要、平台最新反馈和各项规则版本。
# 运营在旧页面看到的通过结果只有在这些依赖仍一致时才能用于提交。
def validation_problem(db, doc, bound, report, *, retry_skus=None, selected_skus=None, changed=None):
    from .listing_legacy_status import current_report_hints
    cleaned = current_report_hints(report)
    if cleaned is not report and cleaned.get('advisory'):
        return '尚无通过校验的商品，请校验所选草稿'
    from .listing_variants import POLICY
    from .listing_titles import BRAND_POLICY
    from .walmart_listing_schema import listing_media_origin
    if (not report or report.get('media_origin')!=listing_media_origin() or report.get('variant_policy')!=POLICY or report.get('feedback_policy')!='publication_feedback_v4' or report.get('content_policy')!='default8_manual_images_copy_origin_v3' or report.get('title_policy')!=BRAND_POLICY or report.get('revision')!=doc['revision']
            or not bound or bound['status']!='verified' or not bound['encrypted_credentials']
            or report.get('binding_revision')!=bound['revision'] or report.get('partner_id')!=bound['partner_id']
            or report.get('resources_digest')!=resource_digest(db,bound)):
        return '商品资料、店铺设置或校验规则已变化，请重新校验'
    from .walmart_publishing import cache_value, latest_results
    if report.get('retry_unchanged'):
        # 重试使用已保存的草稿。该凭据不授权普通提交，也不能扩大重试范围。
        if not retry_skus or not set(retry_skus) <= set(report['checked_skus']):
            return '本次校验仅适用于选中的重试商品，请重新校验'
    for pt,digest in report.get('schema_digests',{}).items():
        schema=cache_value(db,bound,'spec',doc['version'],pt)
        if not schema or fingerprint(schema)!=digest:
            return '商品类型规格已更新，请重新校验'
    if changed is None:
        changed = changed_feedback(report, latest_results(db,doc['batch_id']))
    if changed:
        checked = {sku for sku, row in report.get('rows', {}).items() if not row.get('diagnostic_only')}
        affected = not changed.isdisjoint(selected_skus) if selected_skus is not None else checked <= changed
        if affected:
            return '审核反馈已更新，未提交，请重新校验'
    return ''


def validation_current(db, doc, bound, report):
    """沿用同一套失效判定，界面与提交端不会各自判断。"""
    return not validation_problem(db, doc, bound, report)


def pool_lookup(db, source_system, source_sku, brand):
    return db.execute('''SELECT * FROM listing_real_identifiers WHERE
        source_system=? AND source_sku=? AND brand=? AND package_key='each' ''',
        (source_system,source_sku,brand)).fetchone()


def pool_assignment(db, source_system, source_sku, brand, actor_id=None, *, candidates=None):
    """Serialize identical source claims, never unrelated drafts."""
    if not source_system or not source_sku or not brand:
        raise HTTPException(422,'编码分配必须有来源、子 SKU 和品牌')
    if is_postgres(db):
        write_lock(db, 'ean-owner:' + encoded([source_system,source_sku,brand]))
    existing = pool_lookup(db, source_system, source_sku, brand)
    if existing:
        return dict(existing)
    if candidates is None:
        candidates = {}
    for scope in (brand, ''):
        if scope not in candidates:
            candidates[scope] = [r[0] for r in db.execute("""
                SELECT p.code_key FROM listing_real_identifiers p
                WHERE p.source_sku='' AND p.brand=? AND NOT EXISTS (
                    SELECT 1 FROM listing_identifier_usage u WHERE u.code_key=p.code_key)
                ORDER BY p.code_key""", (scope,))]
        available = candidates[scope]
        row = None
        while available:
            index = secrets.randbelow(len(available))
            available[index], available[-1] = available[-1], available[index]
            key = available.pop()
            if is_postgres(db):
                if not db.execute('''SELECT 1 FROM listing_real_identifiers WHERE code_key=?
                        AND source_sku='' FOR UPDATE SKIP LOCKED''', (key,)).fetchone():
                    continue
            row = db.execute("""UPDATE listing_real_identifiers
                SET source_system=?,source_sku=?,brand=?,package_key='each'
                WHERE code_key=? AND source_sku='' AND NOT EXISTS
                    (SELECT 1 FROM listing_identifier_usage WHERE code_key=?) RETURNING *""",
                (source_system,source_sku,brand,key,key)).fetchone()
            if row:
                break
        if not row:
            continue
        db.execute('INSERT INTO listing_identifier_events VALUES(?,?,?,?,?,?)',
            (uuid.uuid4().hex,key,actor_id,'assign',encoded(dict(source_system=source_system,
             source_sku=source_sku,brand=brand,package_key='each')),int(time.time())))
        return dict(row)
    return None


def needs_identifier(row):
    identity = row['identification']
    return (identity.get('mode')=='identifier' and not str(identity.get('value','')).strip()
            and not identity.get('submission_id'))


def allocate_document_identifiers(db, doc, actor_id=None, *, skus=None):
    """Caller holds write lock. Fill empty editable rows without AI/store API calls."""
    from .walmart_publishing import latest_results, EDITABLE
    basis=json.loads(doc['basis_json'])
    sources={(item['listing_id'],variant['sku']):item['source']
             for item in basis['items'] for variant in item['variants']}
    rows=json.loads(doc['rows_json']);latest=latest_results(db,doc['batch_id'])
    changed=[];missing=[];skipped=[]
    candidates = {}
    resource_locks(db, ('ean-owner:' + encoded([sources.get((r['listing_id'],r['source_sku'])),
                                                r['source_sku'],basis['brand']])
                        for r in rows if needs_identifier(r) and (skus is None or r['platform_sku'] in skus)))
    for row in rows:
        sku=row['platform_sku']
        if skus is not None and sku not in skus:
            continue
        if not needs_identifier(row):
            continue
        if latest.get(sku,{}).get('status','unsubmitted') not in EDITABLE:
            skipped.append(sku);continue
        source=sources.get((row['listing_id'],row['source_sku']))
        if not source:
            raise HTTPException(409,'子 SKU 与来源不对应，已停止编码分配')
        if row['visible'].get('brand','')!=basis['brand']:
            raise HTTPException(409,'商品品牌与批次品牌不一致，已停止编码分配')
        code=pool_assignment(db,source,row['source_sku'],row['visible'].get('brand',''),actor_id,candidates=candidates)
        if code:
            row['identification']=dict(mode='identifier',type=code['kind'],value=code['value'],submission_id='')
            changed.append(dict(platform_sku=sku,source_sku=row['source_sku'],type=code['kind'],value=code['value']))
        else:
            missing.append(sku)
    if changed:
        db.execute('UPDATE walmart_listing_documents SET revision=revision+1,rows_json=?,validation_json=?,updated_at=? WHERE batch_id=?',
                   (encoded(rows),'{}',datetime.now(timezone.utc).isoformat(),doc['batch_id']))
        # Reflect target identifiers in the batch overview as well; source codes stay intact.
        record=db.execute('SELECT preview_json FROM prelisting_batches WHERE id=?',(doc['batch_id'],)).fetchone()
        preview=json.loads(record[0])
        by_sku={r['platform_sku']:r for r in changed}
        for item in preview['items']:
            for variant in item['variants']:
                if variant.get('platform_sku') in by_sku:
                    code=by_sku[variant['platform_sku']]
                    variant['assigned_identifier']=dict(state='assigned',type=code['type'],value=code['value'])
        db.execute('UPDATE prelisting_batches SET preview_json=? WHERE id=?',(encoded(preview),doc['batch_id']))
        db.execute('INSERT INTO walmart_listing_events VALUES(?,?,?,?,?,?)',
                   (uuid.uuid4().hex,doc['batch_id'],actor_id,'allocate_identifiers',datetime.now(timezone.utc).isoformat(),encoded(changed)))
    return dict(assigned=len(changed),missing=missing,skipped=skipped)


def apply_prerequisites(catalog, bound, row, item, nodes, remote, audit, allocation_transaction):
    """Only this deterministic layer may allocate real codes; never the model."""
    with catalog.connect() as db:
        settings=preparation_settings(db,bound)
    node=settings.get('fulfillment_center_id')
    if bound.get('marketplace')=='CA':
        from .walmart_canada import DEFAULT_NODE
        node = node or DEFAULT_NODE
    if not row['fulfillment_center_id'] and node in {n['id'] for n in nodes}:
        row['fulfillment_center_id']=node
        audit['fulfillment_center_id']=dict(kind='user_rule',value=node,refs=[],reason='目标店铺已配置并核验的默认发货仓')
    identity=row['identification']
    if identity.get('value') or identity.get('submission_id'):
        return
    brand=row['visible'].get('brand','')
    candidates=[r for r in settings.get('exemptions',[]) if r['brand']==brand and r['product_type']==row['product_type']]
    if len(candidates)==1:
        configured=candidates[0]
        from .walmart_publishing import approved_exemption
        if approved_exemption(remote,row,configured['category'],configured['submission_id']):
            row['identification']=dict(mode='exemption',type=identity['type'],value='',submission_id=configured['submission_id'])
            audit['identification']=dict(kind='verified_prerequisite',value=row['identification'],refs=[],
                reason='当前店铺、品牌、类目及商品类型的已批准豁免已在线核验')
            return
    # start_job already allocated blank identifiers in bulk. Most remaining
    # blanks have no usable pool. Reuse a binding or skip the global writer.
    with catalog.connect() as db:
        assigned=pool_lookup(db,item['source'],row['source_sku'],brand)
        if not assigned and not db.execute("""SELECT 1 FROM listing_real_identifiers p
                WHERE source_sku='' AND brand IN (?,'') AND NOT EXISTS (
                    SELECT 1 FROM listing_identifier_usage u WHERE u.code_key=p.code_key) LIMIT 1""",
                (brand,)).fetchone():
            return
    if not assigned:
        with allocation_transaction() as db:
            assigned=pool_assignment(db,item['source'],row['source_sku'],brand)
    if assigned:
        row['identification']=dict(mode='identifier',type=assigned['kind'],value=assigned['value'],submission_id='')
        audit['identification']=dict(kind='verified_prerequisite',value=row['identification'],refs=[],
            reason='用户导入编码已校验格式，按来源、子 SKU、品牌和包装层级事务绑定；不代表平台已认可归属')


class Exemption(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    brand:str=Field(min_length=1,max_length=200)
    product_type:str=Field(min_length=1,max_length=200)
    category:str=Field(min_length=1,max_length=200)
    submission_id:str=Field(min_length=1,max_length=200)


class SettingsInput(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    revision:int=Field(ge=0)
    default_brand:str=Field(default='',max_length=100)
    fulfillment_center_id:str=Field(default='',max_length=200)
    exemptions:list[Exemption]=Field(default_factory=list,max_length=100)


class RealCode(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    type:str=Field(pattern='^(EAN|UPC|GTIN)$')
    value:str=Field(min_length=1,max_length=14)
    brand:str=Field(default='',max_length=200)
    proof:str=Field(min_length=3,max_length=1000)
    source_system:str=Field(default='',max_length=100)
    source_sku:str=Field(default='',max_length=200)


class CodeImport(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    items:list[RealCode]=Field(min_length=1,max_length=1000)


def import_identifier_rows(db, items, actor_id=None):
    """Shared atomic import; duplicates never overwrite allocation or metadata."""
    if is_postgres(db):
        items = [RealCode.model_validate(v) if isinstance(v,dict) else v for v in items]
        resource_locks(db, ('ean-owner:' + encoded([i.source_system,i.source_sku,i.brand])
                            for i in items if i.source_sku))
    existing={r['code_key']:dict(r) for r in db.execute('SELECT * FROM listing_real_identifiers')}
    owners={(r['source_system'],r['source_sku'],r['brand']) for r in existing.values() if r['source_sku']}
    new=[];events=[];seen=set();duplicates=0;at=datetime.now(timezone.utc).isoformat()
    for value in items:
        item=RealCode.model_validate(value) if isinstance(value,dict) else value
        if identifier_errors(dict(mode='identifier',type=item.type,value=item.value)):
            raise HTTPException(422,'编码格式或校验位不正确，保留前导零')
        if bool(item.source_system)!=bool(item.source_sku) or item.source_sku and not item.brand:
            raise HTTPException(422,'指定来源 SKU 时必须同时指定来源系统和品牌')
        key=item.value.zfill(14)
        prior=existing.get(key)
        if prior:
            if item.brand and prior['brand']!=item.brand or item.source_sku and (prior['source_system'],prior['source_sku'])!=(item.source_system,item.source_sku):
                raise HTTPException(409,'编码已有其他品牌或商品归属，不能覆盖或重新分配')
            duplicates+=1;continue
        if key in seen:
            duplicates+=1;continue
        owner=(item.source_system,item.source_sku,item.brand)
        if item.source_sku and owner in owners:
            raise HTTPException(409,'该来源 SKU 和品牌已绑定编码')
        if item.source_sku: owners.add(owner)
        seen.add(key)
        new.append((key,item.type,item.value,item.brand,item.proof,item.source_system,item.source_sku,'each',actor_id,at))
        events.append((uuid.uuid4().hex,key,actor_id,'import',encoded(item.model_dump()),int(time.time())))
    db.executemany('INSERT INTO listing_real_identifiers VALUES(?,?,?,?,?,?,?,?,?,?)',new)
    db.executemany('INSERT INTO listing_identifier_events VALUES(?,?,?,?,?,?)',events)
    return dict(imported=len(items),inserted=len(new),existing=duplicates)


def prerequisite_routes(catalog):
    router=APIRouter(prefix='/api/walmart')

    @router.get('/accounts/{sid}/preparation')
    def read(sid:int):
        from .walmart_publishing import binding
        with catalog.connect() as db:
            _,bound=binding(db,sid)
            return preparation_settings(db,bound)

    @router.post('/accounts/{sid}/preparation/options')
    def options(sid:int,request:Request):
        from .walmart_publishing import binding, normalize_nodes, cache_put
        from .walmart_listing_schema import taxonomy_options
        with catalog.connect() as db:
            _,bound=binding(db,sid)
        try:
            with market_session(request.app.state.walmart_publisher,bound) as remote:
                nodes=normalize_nodes(remote.nodes());types=taxonomy_options(remote.taxonomy())
            with catalog.connect() as db:
                write_lock(db, f'walmart-submit-store:{sid}');_,live=binding(db,sid,bound['partner_id'])
                if live['revision']!=bound['revision']:
                    raise HTTPException(409,'店铺绑定已改变，请刷新')
                cache_put(db,bound,'nodes',nodes);cache_put(db,bound,'taxonomy',types)
            return dict(nodes=nodes,types=types)
        except (WalmartError,VaultError) as exc:
            raise HTTPException(400,str(exc)) from None

    @router.put('/accounts/{sid}/preparation')
    def save(sid:int,data:SettingsInput,request:Request):
        from .walmart_publishing import binding, normalize_nodes, approved_exemption
        from .walmart_listing_schema import taxonomy_options
        with catalog.connect() as db:
            _,bound=binding(db,sid)
        if bound.get('marketplace')=='CA' and data.exemptions:
            raise HTTPException(422,'加拿大暂不支持自动核验 GTIN 豁免，请使用真实 EAN／UPC／GTIN 编码')
        try:
            with market_session(request.app.state.walmart_publisher,bound) as remote:
                if data.fulfillment_center_id and data.fulfillment_center_id not in {n['id'] for n in normalize_nodes(remote.nodes())}:
                    raise HTTPException(422,'默认仓库必须是该店铺实际启用的仓库')
                if data.exemptions:
                    taxonomy={t['name']:t['category'] for t in taxonomy_options(remote.taxonomy())}
                    seen=set()
                    for ex in data.exemptions:
                        key=(ex.brand,ex.product_type)
                        if key in seen or taxonomy.get(ex.product_type)!=ex.category:
                            raise HTTPException(422,'豁免商品类型/类目不匹配，或同品牌商品类型重复配置')
                        seen.add(key)
                        row=dict(product_type=ex.product_type,visible={'brand':ex.brand})
                        if not approved_exemption(remote,row,ex.category,ex.submission_id):
                            raise HTTPException(422,'未查到该店铺、品牌及类目准确的 APPROVED 豁免')
            with catalog.connect() as db:
                write_lock(db, f'walmart-submit-store:{sid}');_,live=binding(db,sid,bound['partner_id'])
                current=preparation_settings(db,live)
                if current['revision']!=data.revision or live['revision']!=bound['revision']:
                    raise HTTPException(409,'店铺或生成配置已变化，请刷新')
                record=data.model_dump(exclude={'revision'})
                if 'default_brand' not in data.model_fields_set:
                    record['default_brand']=current.get('default_brand','')
                db.execute('''INSERT INTO listing_store_preparation VALUES(?,?,?,?,?) ON CONFLICT(store_id)
                    DO UPDATE SET partner_id=excluded.partner_id,revision=excluded.revision,data_json=excluded.data_json,updated_at=excluded.updated_at''',
                    (sid,bound['partner_id'],data.revision+1,encoded(record),datetime.now(timezone.utc).isoformat()))
                # Configuration affects readiness, including drafts in other tabs.
                preview = stored_jsonb('preview_json') if is_postgres(db) else 'preview_json'
                db.execute(f"""UPDATE walmart_listing_documents SET validation_json='{{}}'
                    WHERE validation_json<>'{{}}' AND batch_id IN (
                       SELECT id FROM prelisting_batches WHERE CAST({preview}->'store'->>'id' AS TEXT)=?)""",
                    (str(sid),))
                from .walmart_accounts import event
                event(db,sid,getattr(request.state,'user',{}).get('id',0),'preparation_settings','已更新并核验生成前提配置')
                return record | {'revision':data.revision+1}
        except (WalmartError,VaultError) as exc:
            raise HTTPException(400,str(exc)) from None

    @router.get('/identifiers')
    def codes(q:str=Query('',max_length=200),status:str=Query('',pattern='^(available|assigned)?$'),page:int=Query(1,ge=1)):
        where=[];args=[]
        if q:
            where.append("(value LIKE ? OR brand LIKE ? OR source_sku LIKE ? OR proof LIKE ?)")
            args.extend(['%'+q+'%']*4)
        if status:
            where.append("source_sku=''" if status=='available' else "source_sku<>''")
        condition=' WHERE '+' AND '.join(where) if where else ''
        with catalog.connect() as db:
            stats=dict(db.execute("SELECT count(*) AS total,COALESCE(sum(CASE WHEN source_sku='' THEN 1 ELSE 0 END),0) AS available,COALESCE(sum(CASE WHEN source_sku<>'' THEN 1 ELSE 0 END),0) AS assigned FROM listing_real_identifiers").fetchone())
            total=db.execute('SELECT count(*) FROM listing_real_identifiers'+condition,args).fetchone()[0]
            records=[dict(r) for r in db.execute('SELECT * FROM listing_real_identifiers'+condition+' ORDER BY created_at DESC,code_key LIMIT 100 OFFSET ?',(*args,(page-1)*100))]
            imports=[json.loads(r[0]) for r in db.execute('SELECT report_json FROM listing_identifier_imports ORDER BY created_at DESC LIMIT 10')]
            return dict(items=records,total=total,page=page,page_size=100,stats=stats,imports=imports)

    @router.post('/identifiers')
    def import_codes(data:CodeImport,request:Request):
        # Preserve strict rejection of equivalent duplicates within a manual
        # request; spreadsheet uploads report and skip duplicates explicitly.
        if len({i.value.zfill(14) for i in data.items})!=len(data.items):
            raise HTTPException(422,'导入中包含重复或等价编码')
        with catalog.connect() as db:
            write_lock(db, 'identifier-import')
            return import_identifier_rows(db,data.items,getattr(request.state,'user',{}).get('id'))

    @router.post('/identifiers/spreadsheet')
    async def spreadsheet(request:Request,filename:str=Query(...,min_length=1,max_length=200),
                          brand:str=Query('',max_length=200),proof:str=Query('',max_length=1000),preview:bool=False):
        from .identifier_spreadsheets import MAX_FILE,parse_spreadsheet
        from starlette.concurrency import run_in_threadpool
        data=bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data)>MAX_FILE:
                raise HTTPException(413,'编码表最大8MB，请拆分导入')
        actor=getattr(request.state,'user',{}).get('id')
        def process():
            items,report=parse_spreadsheet(bytes(data),filename,brand,proof)
            if preview:
                return report | dict(preview=True)
            with catalog.connect() as db:
                write_lock(db, 'identifier-import')
                result=import_identifier_rows(db,items,actor)
                report |= result | dict(brand=brand.strip(),at=datetime.now(timezone.utc).isoformat())
                db.execute('INSERT INTO listing_identifier_imports VALUES(?,?,?,?,?,?,?)',
                    (uuid.uuid4().hex,report['filename'],report['digest'],brand.strip(),encoded(report),actor,report['at']))
            return report | dict(preview=False)
        return await run_in_threadpool(process)

    return router


def validation_inputs(db, bid, rows):
    """Batch even negative lookups. Images stay scoped by listing, child and URL."""
    blockers, codes, evidence, assets = {}, {}, {}, set()
    def select(sql, keys):
        keys = sorted(set(keys))
        for start in range(0, len(keys), 400):
            group = keys[start:start+400]
            yield from db.execute(sql + ' IN (' + ','.join('?' for _ in group) + ')', group)
    for start in range(0, len(rows), 400):
        skus = [r['platform_sku'] for r in rows[start:start+400]]
        marks = ','.join('?' for _ in skus)
        for record in db.execute(f"""SELECT platform_sku,data_json FROM listing_preparation_blockers
                WHERE batch_id=? AND platform_sku IN ({marks})""", (bid,*skus)):
            blockers[record['platform_sku']] = record
    keys = (r['identification']['value'].zfill(14) for r in rows if r['identification'].get('value'))
    for record in select('SELECT * FROM listing_real_identifiers WHERE code_key', keys):
        codes[record['code_key']] = record
    for r in select('SELECT listing_id,source_sku,url_hash,digest FROM listing_image_evidence WHERE listing_id',
                    (r['listing_id'] for r in rows)):
        evidence.setdefault((r[0], r[1], r[2]), set()).add(r[3])
    local = set()
    for row in rows:
        v = row['visible']
        urls = [v.get('mainImageUrl')]
        if isinstance(v.get('productSecondaryImageURL'),list):
            urls.extend(v['productSecondaryImageURL'])
        if isinstance(v.get('swatchImages'),list):
            urls.extend(x.get('swatchImageUrl') for x in v['swatchImages'] if isinstance(x,dict))
        local.update(u.rsplit('/',1)[1] for u in urls if isinstance(u,str) and u.startswith('/api/products/images/assets/'))
    assets.update(r[0] for r in select('SELECT digest FROM image_objects WHERE digest',local))
    if not is_postgres(db):
        assets.update(r[0] for r in select('SELECT digest FROM image_assets WHERE digest',local-assets))
    return blockers, codes, evidence, assets

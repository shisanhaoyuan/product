# 预上架先冻结所选来源及子变体，后续确认可核对版本。
# 批次计划和平台的实际提交各有单独的记录。
"""Reviewable listing plans. No publisher or external side effects live here."""
import gzip
import hashlib
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, BackgroundTasks
from fastapi.responses import JSONResponse, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .catalog_access import catalog_actor, visibility, can_open
from .blacklist import active_entries, matches, seller_key
from .database import retry_transaction, INTEGRITY_ERRORS, write_lock, read_snapshot, insert_id, is_postgres, stored_jsonb
from . import platform_sku
from .product_search import normalize_identifiers
from .product_ranges import ProductRanges
from .giga_prelisting import claim_identity, prepare as prepare_giga

# The progress counter and the resume queue must agree on which rows finished.
PROCESSED_GENERATION_STATES = frozenset({'complete', 'review', 'failed', 'skipped'})

# Only names visible in the user's screenshots; marketplace aliases are explicit.
SCREENSHOT_STORES = [
    ('MY-H-20', 'MY-H-20'), ('MY-HDS', 'MY-HDS'), ('MY-L-16', 'HomeYao'),
    ('MY-W-1', 'MY-W-1'), ('MY-Z-6', 'MY-Z-6'), ('MY-Z-7', 'MY-Z-7'),
    *[(f'MYZ-L-{n}', f'MYZ-L-{n}') for n in [1, 2, 10, 104, 109, 11, 12, 13, 15, 17, 18, 19, 20]],
    ('MYZ-L-14', 'YQ1'),
]


# 按稳定键序序列化计划数据，供哈希、保存与回执比较。
def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


# 对计划的规范 JSON 求摘要，用来识别预览后内容是否变化。
def fingerprint(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


# 初始化预上架批次、占用关系及已有版本的兼容数据。
def initialize(db):
    if not is_postgres(db):
        db.executescript('''
        CREATE TABLE IF NOT EXISTS listing_stores(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
            marketplace_name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
            origin TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS prelisting_batches(
            id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            actor_id INTEGER, settings_json TEXT NOT NULL, preview_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS prelisting_items(
            batch_id TEXT NOT NULL REFERENCES prelisting_batches(id),
            listing_id TEXT NOT NULL REFERENCES listings(id), source_digest TEXT NOT NULL,
            source_json TEXT NOT NULL, PRIMARY KEY(batch_id,listing_id));
        CREATE TABLE IF NOT EXISTS prelisting_claims(
            source_key TEXT NOT NULL, asin TEXT NOT NULL,
            store_id INTEGER NOT NULL REFERENCES listing_stores(id),
            batch_id TEXT NOT NULL REFERENCES prelisting_batches(id),
            UNIQUE(source_key,asin,store_id));
        CREATE TABLE IF NOT EXISTS prelisting_events(
            id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES prelisting_batches(id),
            at TEXT NOT NULL, actor_id INTEGER, action TEXT NOT NULL);
    ''')
    db.execute('CREATE INDEX IF NOT EXISTS prelisting_item_history ON prelisting_items(listing_id,batch_id)')
    if not db.execute('SELECT 1 FROM migrations WHERE version=4').fetchone():
        stores = [(name, alias, 'user_screenshot') for name, alias in SCREENSHOT_STORES]
        stores += [(r[0], r[0], 'catalog') for r in db.execute('SELECT DISTINCT store FROM listings') if r[0].strip()]
        db.executemany('INSERT INTO listing_stores(name,name_key,marketplace_name,origin) VALUES(?,?,?,?) ON CONFLICT DO NOTHING',
                       [(name, seller_key(name), alias, origin) for name, alias, origin in stores])
        db.execute('INSERT INTO migrations VALUES(4)')
    platform_sku.initialize(db)
    db.execute('''CREATE TABLE IF NOT EXISTS prelisting_batch_trash(
        batch_id TEXT PRIMARY KEY REFERENCES prelisting_batches(id),deleted_at TEXT NOT NULL,actor_id INTEGER)''')
    db.execute('INSERT INTO migrations VALUES(20) ON CONFLICT DO NOTHING')


# 预上架写入模型的公共边界，拒绝未声明的请求字段。
class StrictInput(BaseModel):
    model_config = ConfigDict(extra='forbid')


# 在建立或维护店铺时接收并规范化店铺 SKU 编码。
class StoreCodeInput(StrictInput):
    # 兼容旧客户端提交的两位店铺编码；新版界面编辑完整四位前缀。
    sku_code: str | None = Field(default=None, pattern=r'^(?:[A-Z0-9]{2}|[A-Z0-9]{4})$')

    # 规范店铺代码为大写并去除首尾空格。
    @field_validator('sku_code', mode='before')
    @classmethod
    def normalize_code(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


# 新建本地店铺时接收店名、平台显示名和可选 SKU 店铺编码。
class StoreInput(StoreCodeInput):
    name: str = Field(min_length=1, max_length=100)
    marketplace_name: str = Field(default='', max_length=100)

    # 按输入字段清理店铺名称或代码，保留允许的取值。
    @field_validator('name', 'marketplace_name')
    @classmethod
    def clean(cls, value, info):
        value = value.strip()
        if info.field_name == 'name' and not value:
            raise ValueError('店铺名称不能为空')
        return value


# 对已存在的目标店铺作部分更新，要求至少传入一项修改。
class StoreState(StoreCodeInput):
    active: bool | None = None

    # 验证一次店铺更新至少提供了合理的改动。
    @model_validator(mode='after')
    def changes(self):
        if not self.model_fields_set or ('active' in self.model_fields_set and self.active is None):
            raise ValueError('请提供店铺状态或四位 SKU 前缀')
        return self


# 定义按筛选条件选取商品时使用的来源、价库及其他查询范围。
class Filters(StrictInput, ProductRanges):
    source: Literal['', 'Amazon', 'Amazon_CA', 'GigaB2B', 'GigaB2B_CA', 'Saleyee'] = ''
    deduplicate: bool = False
    import_method: Literal['', 'browser', 'keepa', 'json'] = ''
    import_batch: Literal['', 'myz-us-20261225'] = ''
    keepa_status: Literal['', 'checked', 'missing', 'pending'] = ''
    q: str = Field(default='', max_length=300)
    identifiers: str = Field(default='', max_length=6000)
    inventory_status: Literal['', 'out_of_stock', 'in_stock'] = ''
    listed_store: str = Field(default='', pattern='^([0-9]+|published|unlisted|no_history)?$')
    price_change: Literal['', 'up', 'down', 'unchanged', 'unknown'] = ''
    shipping_address: str = Field(default='', pattern='^([a-f0-9]{64})?$')
    return_address: str = Field(default='', pattern='^([a-f0-9]{64})?$')
    multi: str = Field(default='', max_length=30000)

    # 校验并归一化批量筛选的多选参数。
    @field_validator('multi')
    @classmethod
    def valid_multi(cls, value):
        from .product_filters import normalize_multi
        return normalize_multi(value)

    store: str = Field(default='', max_length=100)
    brand: str = Field(default='', max_length=100)
    status: Literal['', 'complete', 'review', 'saved', 'unconfirmed', 'reopened', 'snapshot'] = ''
    date: str = Field(default='', max_length=32)
    category: str = Field(default='', max_length=300)
    seller_status: Literal['', 'blocked', 'unblocked'] = ''
    importer: str = Field(default='', max_length=100)
    import_hour: str = Field(default='', pattern=r'^(\d{4}-\d{2}-\d{2}T\d{2})?$')
    listing_count_min: int | None = Field(default=None, ge=1, le=2147483647)
    listing_count_max: int | None = Field(default=None, ge=1, le=2147483647)

    _identifiers = field_validator('identifiers')(normalize_identifiers)

    # 校验上架次数区间的上下边界关系。
    @model_validator(mode='after')
    def listing_count_range(self):
        if self.listing_count_min is not None and self.listing_count_max is not None and self.listing_count_min > self.listing_count_max:
            raise ValueError('上架次数下限不能大于上限')
        return self


# 限定预上架选品范围，可按实际商品标识或列表筛选条件选择。
class SelectionInput(StrictInput):
    variant_filters: Filters | None = None
    listing_ids: list[str] | None = Field(default=None, min_length=1, max_length=500)
    filters: Filters | None = None

    # 检查商品 ID 与筛选范围的选择关系，避免选集不明确。
    @model_validator(mode='after')
    def selection(self):
        if (self.listing_ids is None) == (self.filters is None):
            raise ValueError('请选择商品 ID 列表或筛选条件之一')
        if self.listing_ids is not None and len(set(self.listing_ids)) != len(self.listing_ids):
            raise ValueError('不能重复选择同一商品')
        return self


# 生成预览所需的店铺、选品范围、品牌、定价与模板设置。
class PlanInput(StrictInput):
    listing_ids: list[str] | None = Field(default=None, min_length=1, max_length=500)
    variant_skus: dict[str, list[str]] | None = None
    filters: Filters | None = None
    store_id: int = Field(gt=0)
    brand: str = Field(min_length=1, max_length=100)
    multiplier: Decimal = Field(gt=0, le=100, max_digits=8, decimal_places=4)
    template_batches: dict[str, str] = Field(default_factory=dict, max_length=500)

    # 清理待刊登品牌输入，供预览及模板替换使用。
    @field_validator('brand')
    @classmethod
    def brand_name(cls, value):
        if not value.strip():
            raise ValueError('品牌不能为空')
        return value.strip()

    # 核对建批请求选择的商品及变体范围，拒绝自相矛盾的组合。
    @model_validator(mode='after')
    def selection(self):
        if any(not k or len(k)>100 or not v or len(v)>100 for k,v in self.template_batches.items()):
            raise ValueError('请选择有效的商品模板')
        if (self.listing_ids is None) == (self.filters is None):
            raise ValueError('请选择商品 ID 列表或筛选条件之一')
        if self.listing_ids is not None and len(set(self.listing_ids)) != len(self.listing_ids):
            raise ValueError('不能重复选择同一商品')
        if self.variant_skus is not None:
            if self.listing_ids is None or set(self.variant_skus) != set(self.listing_ids):
                raise ValueError('子 SKU 选择必须逐个对应明确的商品 ID')
            selected_count=0
            for skus in self.variant_skus.values():
                if len(skus) > 5000 or len(set(skus)) != len(skus) or any(not s or len(s) > 200 for s in skus):
                    raise ValueError('请选择不重复的有效子 SKU')
                selected_count += len(skus)
            if selected_count == 0:
                raise ValueError('请至少保留一个子变体上架')
        return self


def stored_plan(raw):
    """Decode a saved batch, tolerating only legacy selections that were excluded."""
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            ids, variants = data.get('listing_ids'), data.get('variant_skus')
            if isinstance(ids, list) and isinstance(variants, dict):
                data['variant_skus'] = {lid: skus for lid, skus in variants.items()
                                        if lid in ids or skus != []}
        return PlanInput.model_validate(data)
    except ValueError as exc:
        raise HTTPException(409, '批次保存的商品与子 SKU 选择不一致，请核查批次') from exc


PreviewDigest = Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]


class PreviewBaseline(StrictInput):
    items: dict[Annotated[str, Field(min_length=1, max_length=100)], PreviewDigest] = Field(max_length=500)
    context: PreviewDigest


# 建批按最新资料执行；预览摘要只用于标记变化，请求标识用于防止重复建批。
class CreateInput(PlanInput):
    preview_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    preview_baseline: PreviewBaseline | None = None
    request_key: uuid.UUID


# 声明单个批次要执行的状态操作。
class BatchAction(StrictInput):
    action: Literal['confirm', 'cancel', 'upgrade_skus']


# 将同一种批次操作限定到一组明确且不重复的批次 ID。
class BatchBulkAction(StrictInput):
    ids: list[str] = Field(min_length=1,max_length=100)
    action: Literal['delete','restore']

    # 检查批量操作的批次 ID 列表，防止重复操作同一批次。
    @field_validator('ids')
    @classmethod
    def unique_ids(cls, values):
        if len(set(values))!=len(values) or any(not v or len(v)>100 for v in values):
            raise ValueError('请选择不重复的有效批次')
        return values


# 按金额精度验证输入，只有明确允许时接受零值。
def money(value, *, zero=False):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError('缺少有效金额')
    if not result.is_finite() or result < 0 or (not zero and result == 0) or result > Decimal('10000000'):
        raise ValueError('金额超出有效范围')
    return result


# 用可核验的来源报价和倍率计算变体价格，失败时保留具体缺项。
def planned_price(row, check, multiplier, variant):
    """Use an explicit SKU audit, never infer a base by dividing a marked-up price."""
    try:
        if not row.get('asin'):
            raise ValueError('缺少明确的 SKU→ASIN 对应关系')
        if check.get('status') != 'verified':
            raise ValueError('缺少该 SKU 已核验的价格依据')
        if variant and check.get('sku') != row['sku']:
            raise ValueError('价格审计与子 SKU 不一致')
        facts = row.get('source_facts', {})
        frozen = facts.get('frozen_price_basis', {})
        reference = check.get('price_reference', {})
        if not isinstance(frozen, dict) or not isinstance(reference, dict):
            raise ValueError('价格依据格式异常，需要重新核验')
        if frozen.get('source') == 'missing_verified_offer' or facts.get('offer_ambiguous'):
            raise ValueError('来源报价异常，需要重新核验')
        if facts.get('currency') not in (None, '', 'USD'):
            raise ValueError('来源报价不是 USD')
        refs = [facts.get('asin'), frozen.get('source_asin'), reference.get('asin')]
        if any(a and a != row['asin'] for a in refs):
            raise ValueError('来源 ASIN 与价格证据不一致')
        landed = money(check.get('landed_price'))
        original = money(check.get('existing_price'), zero=True)
        base = max(landed, original)
        if money(check.get('selected_basis')) != base:
            raise ValueError('历史价格基准与取较高值规则不一致')
        if money(check.get('actual')) != money(row.get('price')):
            raise ValueError('当前记录价格与核验结果不一致')
        if frozen.get('source_price') is not None:
            if money(frozen.get('source_price')) + money(frozen.get('shipping_price'), zero=True) != landed:
                raise ValueError('报价与运费合计不一致')
        # Preserve the existing floor-to-dollars + .99 variant rule.
        final = base * multiplier
        final = (final.to_integral_value(rounding=ROUND_FLOOR) + Decimal('.99') if variant
                 else final.quantize(Decimal('.01'), rounding=ROUND_HALF_UP))
        return dict(base=f'{base:.2f}', landed=f'{landed:.2f}', original=f'{original:.2f}',
                    price=f'{final:.2f}', error='')
    except (ValueError, InvalidOperation) as exc:
        return dict(base=None, landed=None, original=None, price=None, error=str(exc))


def selected_variant_keys(product, keys):
    """旧 Amazon 单品补采后可能新增子项；旧批次的父项选择仅匹配原 SKU 与 ASIN。"""
    selected = set(keys)
    if ('__parent__' in selected and product.get('source') in ('Amazon', 'Amazon_CA')
            and product.get('variants') and product.get('asin') and product.get('sku')):
        original = [v['sku'] for v in product['variants']
                    if v['asin'] == product['asin'] and v['sku'] == product['sku']]
        if len(original) == 1:
            selected.remove('__parent__')
            selected.add(original[0])
    return selected


# 显式勾选时逐个检查 ID。
# 跨页全选则按原筛选条件重新取商品，才能纳入当前页以外的匹配项。
# 按显式商品 ID 或筛选条件取得本批范围，核对每个要求的商品仍然存在。
def selected_rows(catalog, db, data, *, actor_id=None):
    if data.listing_ids is not None:
        placeholders = ','.join('?' for _ in data.listing_ids)
        scope, args = visibility(actor_id)
        rows = db.execute(f'SELECT * FROM current_listings AS listings WHERE id IN ({placeholders}) AND {scope} ORDER BY uploaded_at DESC,id', [*data.listing_ids, *args]).fetchall()
        if len(rows) != len(data.listing_ids):
            raise HTTPException(409, '部分所选商品不存在，请刷新商品库')
    else:
        query, args = catalog.selection_sql(actor_id=actor_id, **data.filters.model_dump())
        rows = db.execute(f'SELECT * FROM ({query}) AS listings ORDER BY uploaded_at DESC,id LIMIT 501', args).fetchall()
    if not rows or len(rows) > 500:
        raise HTTPException(422, '每批请选择 1–500 个商品；请缩小筛选范围')
    if isinstance(data, PlanInput) and data.variant_skus is not None:
        selected_rows=[]
        for row in rows:
            product=json.loads(row['data_json'])
            children=product['variants']
            chosen=selected_variant_keys(product, data.variant_skus[row['id']])
            allowed={v['sku'] for v in children} if children else {'__parent__'}
            if not chosen.issubset(allowed):
                raise HTTPException(409, '所选子 SKU 不属于该商品或已不存在，请刷新商品库')
            if chosen:
                selected_rows.append(row)
        if not selected_rows:
            raise HTTPException(422, '请至少保留一个子变体上架')
        rows=selected_rows
    return rows


# 按当前子项选图，仅在身份吻合时采用父商品图库。
def variant_images(product, variant):
    """Use current images for this ASIN; explicit child edits take precedence."""
    images = variant.get('images') or []
    changes = (product.get('local_edit') or {}).get('changes') or []
    child_edited = any(c.get('field') == 'images' and c.get('variant_sku') == variant['sku'] for c in changes)
    parent_edited = any(c.get('field') == 'images' and not c.get('variant_sku') for c in changes)
    if (product.get('source') in ('Amazon', 'Amazon_CA') and variant.get('asin')
            and product.get('asin') == variant['asin'] and not child_edited
            and (parent_edited or not images)):
        images = product.get('images') or []
    return list(dict.fromkeys(images))


# 按选中范围汇总来源、价格和库存。
# 先生成可审查的预览，再由创建流程写入批次和占用关系。
# 为所有勾选商品组装目标店铺、价格、库存、子变体和问题清单。
def preview_identities(preview):
    return {(i['listing_id'], i['source'], v['sku'], v.get('asin') or '', v.get('platform_sku'))
            for i in preview['items'] for v in i['variants']}


def build_preview(catalog, db, data, exclude_batch=None, *, actor_id=None, frozen=None):
    from .listing_prerequisites import pool_lookup
    from .amazon_pricing import PRICE_RULE as AMAZON_PRICE_RULE, price_plan as amazon_price
    from .amazon_pricing import batch_captures, matching_capture
    from .amazon_markets import source_market
    from .listing_stock import web_inventory
    has_pool = bool(db.execute('SELECT 1 FROM listing_real_identifiers LIMIT 1').fetchone())
    store = db.execute('SELECT * FROM listing_stores WHERE id=? AND active=1', (data.store_id,)).fetchone()
    if not store:
        raise HTTPException(409, '目标店铺不存在或已停用')
    bound = db.execute('SELECT marketplace,encrypted_credentials FROM walmart_accounts WHERE store_id=?', (data.store_id,)).fetchone()
    from .walmart_markets import market_of, require_sources
    marketplace = market_of(bound)
    if not store['sku_code']:
        raise HTTPException(409, '请先在店铺管理中设置该店铺唯一的四位 SKU 前缀')
    rows = selected_rows(catalog, db, data, actor_id=actor_id)
    products = [(row, json.loads(row['data_json'])) for row in rows]
    captures = batch_captures(db, [row['id'] for row, d in products if d['source'] in ('Amazon', 'Amazon_CA')])
    keepa_ids = {key[0] for key, (_, facts) in captures.items() if facts.get('method') == 'keepa'}
    web = batch_captures(db, keepa_ids, web_only=True)
    entries = active_entries(db)
    # 当初整件选入的商品，后续新增子变体不自动进入旧批次。
    selected_skus = {i['listing_id']: {v['sku'] for v in i['variants']}
                     for i in frozen['items']} if frozen else {}
    items, seen, seen_variants, conflict = [], set(), set(), False
    for row, d in products:
        require_sources([d], marketplace)
        is_supplier = d['source'] in ('GigaB2B', 'GigaB2B_CA', 'Saleyee')
        key = (seller_key(d['source']), claim_identity(d))
        errors, warnings = [], ['价格和库存取自商品库已保存的记录']
        edits = d.get('local_edit', {})
        capture_only = bool(edits.get('changes')) and not edits.get('conflicts') and not edits.get('source_changed') and all(
            c.get('capture_asin') for c in edits['changes'])
        if not is_supplier and edits.get('changed') and not capture_only:
            from .listing_legacy_status import LOCAL_EDIT_NOTE
            warnings.append(LOCAL_EDIT_NOTE)
        if key in seen:
            errors.append(('同来源供应商 SKU' if is_supplier else '同来源 ASIN') + ' 在本次选择中重复'); conflict = True
        seen.add(key)
        blocked = matches(d, entries)
        errors += [f"卖家已拉黑：{b['seller']}（{b['reason']}）" for b in blocked]
        if not is_supplier and not (d['fill_complete'] or capture_only and edits.get('source_status', {}).get('fill_complete')):
            errors.append('商品填写尚未核验完整')
        from .product_ranges import matching_variants
        children = matching_variants(d, **(data.filters.model_dump() if data.filters else {}))
        if selected_skus and children:
            children = [v for v in children if v['sku'] in selected_skus.get(row['id'], ())]
        if d['variants'] and not children:
            continue
        if data.variant_skus is not None:
            selected = selected_variant_keys(d, data.variant_skus[row['id']])
            if children:
                if not selected.issubset({v['sku'] for v in children}):
                    raise HTTPException(409, '所选子 SKU 不属于该商品或已不存在，请刷新后重新选择')
                children = [v for v in children if v['sku'] in selected]
            elif selected != {'__parent__'}:
                continue
        if is_supplier:
            original = json.loads(db.execute('SELECT data_json FROM listings WHERE id=?', (row['id'],)).fetchone()[0])
            if d['source'] == 'Saleyee':
                from .saleyee_prelisting import prepare as prepare_supplier
            else:
                prepare_supplier = prepare_giga
            priced, supplier_errors, warnings = prepare_supplier(d, original, data.multiplier)
            errors.extend(supplier_errors)
        elif children:
            from .listing_source_attributes import attributes as child_attributes
            priced = [dict(sku=v['sku'], asin=v['asin'], current_price=v['price'], stock=v['stock'],
                           content={**{k: v.get(k) for k in ('product_id_type', 'ean',
                               'swatch_attribute', 'swatch_image', 'shipping_weight', 'copy', 'source_url', 'seller')},
                               'attributes': child_attributes(v), 'images': variant_images(d, v),
                               'variant_evidence': (v.get('source_facts') or {}).get('variant_evidence') or {}},
                           **(amazon_price(db, row['id'], d, v, data.multiplier, captures=captures) if d['source'] in ('Amazon', 'Amazon_CA')
                              else planned_price(v, v['price_check'], data.multiplier, True))) for v in children]
        else:
            raw_checks = d['checks'].get('pricing_checks', [])
            checks = [c for c in raw_checks if isinstance(c, dict) and c.get('field') == 'dc_price'] if isinstance(raw_checks, list) else []
            priced = [dict(sku=d['sku'], asin=d['asin'], current_price=d['price'], stock=d['stock'],
                           **(amazon_price(db, row['id'], d, d, data.multiplier, captures=captures) if d['source'] in ('Amazon', 'Amazon_CA')
                              else planned_price(d, checks[0] if len(checks) == 1 else {}, data.multiplier, False)))]
        if d['source'] in ('Amazon', 'Amazon_CA'):
            records = web if row['id'] in keepa_ids else captures
            for variant in priced:
                receipt = matching_capture(records, row['id'], d, variant)
                variant.update(web_inventory(receipt, variant['asin'], source_market(d['source'])))
                if 'web_stock' in variant:
                    variant['stock'] = variant['web_stock']
        identities = [platform_sku.identity(d['source'], v) for v in priced]
        if len(set(identities)) != len(identities) or seen_variants.intersection(identities):
            errors.append('多个子 SKU 对应同一商品身份，无法分配唯一平台 SKU')
            conflict = True
        seen_variants.update(identities)
        for variant in priced:
            variant['platform_sku'] = platform_sku.lookup(db, data.store_id, d['source'], variant)
            assigned = pool_lookup(db,d['source'],variant['sku'],data.brand)
            if assigned:
                variant['assigned_identifier'] = dict(state='assigned',type=assigned['kind'],value=assigned['value'])
            elif has_pool:
                variant['assigned_identifier'] = dict(state='pending',type='EAN',value='')
        if not is_supplier:
            errors += [f"{v['sku']}：{v['error']}" for v in priced if v['error']]
            warnings += [f"{v['sku']}：{v['price_reason']}" for v in priced if v.get('legacy_offer')]
            errors += [f"{v['sku']}：库存缺失或不符合 0 / 10 规则，执行前需核验" for v in priced if str(v['stock']) not in {'0', '10'}]
        if not d['seller'] or any(not v['seller'] for v in children):
            warnings.append('部分卖家未采集，无法完整检查卖家黑名单')
        from .listing_prices import suggested_msrp
        msrp = None if any(v['price'] is None for v in priced) else f"{suggested_msrp(max(Decimal(v['price']) for v in priced)):.2f}"
        items.append(dict(listing_id=row['id'], source_digest=row['digest'], source=d['source'],
                          asin=d['asin'], sku=d['sku'], title=d['copy']['title'], source_store=d['store'],
                          template=d['template'], observed_at=d['observed_at'], variants=priced, msrp=msrp,
                          status='review' if errors else 'ready', errors=errors, warnings=warnings))
    store_snapshot = dict(store)
    if marketplace == 'CA':
        store_snapshot.update(marketplace='CA', currency='CAD')
    result = dict(store=store_snapshot, brand=data.brand, multiplier=str(data.multiplier), items=items,
                  total=len(items), variant_count=sum(len(d['variants']) for d in items),
                  ready_count=sum(d['status'] == 'ready' for d in items), can_create=not conflict,
                  execution_enabled=False,
                  price_rule=('giga_regular_landed_v1' if all(i['source'] in ('GigaB2B', 'GigaB2B_CA') for i in items)
                              else 'source_specific_v1' if any(i['source'] in ('GigaB2B', 'GigaB2B_CA', 'Saleyee') for i in items)
                              else AMAZON_PRICE_RULE if all(i['source'] in ('Amazon', 'Amazon_CA') for i in items)
                              else 'source_specific_v1'), sku_rule=platform_sku.RULE)
    from .listing_templates import annotate_preview
    annotate_preview(db, data, result, exclude_batch)
    # Allocation occurs only on creation; its persisted value is verified separately on confirmation.
    result['preview_hash'] = preview_fingerprint(result)
    result['preview_baseline'] = preview_baseline(result)
    return result, rows


# 预留 SKU 和编码的分配发生在后续步骤，从指纹中剔除后才可比较预览时的业务内容。
# 比较预览业务内容时排除稍后才分配的平台编号及编码。
def preview_fingerprint(result):
    hash_input = {k: v for k, v in result.items() if k not in ('preview_hash', 'preview_baseline', 'creation_changes')} | {'items': [preview_item(item) for item in result['items']]}
    return fingerprint(hash_input)


def preview_item(item):
    return {k: v for k, v in item.items() if k != 'creation_changed'} | {'variants': [
        {k: value for k, value in v.items() if k not in ('platform_sku','assigned_identifier')} for v in item['variants']
    ]}


def preview_baseline(result):
    return dict(items={item['listing_id']: fingerprint(preview_item(item)) for item in result['items']},
                context=fingerprint({k: result.get(k) for k in ('store', 'brand', 'multiplier', 'price_rule', 'sku_rule')}))


def mark_preview_changes(result, data):
    if result['preview_hash'] == data.preview_hash:
        return
    latest = result['preview_baseline']
    previous = data.preview_baseline
    changed = [lid for lid, digest in latest['items'].items() if previous and previous.items.get(lid) != digest]
    context_changed = bool(previous and previous.context != latest['context'])
    for item in result['items']:
        # 店铺或计价规则变化影响本批全部商品。旧页面缺少对照明细，只提示需核对。
        if item['listing_id'] in changed or context_changed:
            item['creation_changed'] = True
    result['creation_changes'] = dict(changed_listing_ids=changed,
        removed_listing_ids=sorted(set(previous.items) - set(latest['items'])) if previous else [],
        context_changed=context_changed, details_available=previous is not None)


# 为旧草稿迁移已预留的平台 SKU，检查冲突后才应用。
def upgrade_draft_skus(db, current):
    if current['status'] != 'draft':
        raise HTTPException(409, '只有未确认批次可以升级 SKU；历史确认或取消记录保持原样')
    preview = current['preview']
    if preview.get('sku_rule') not in (platform_sku.LEGACY_RULE, platform_sku.RULE):
        raise HTTPException(409, '旧批次没有 SKU 分配记录，请取消后重新创建')
    store = db.execute('SELECT * FROM listing_stores WHERE id=?', (preview['store']['id'],)).fetchone()
    if not store or not store['sku_code'] or platform_sku.prefix(store['sku_code']) != platform_sku.prefix(preview['store'].get('sku_code')):
        raise HTTPException(409, '店铺编码已变化，请重新创建批次')
    targets = {}
    for item in preview['items']:
        for variant in item['variants']:
            sku = platform_sku.lookup(db, store['id'], item['source'], variant)
            if not sku or sku != variant.get('platform_sku'):
                raise HTTPException(409, '批次 SKU 与分配记录不一致，未进行升级')
            if sku[4:].isascii() and sku[4:].isdigit():
                targets[platform_sku.identity(item['source'], variant)] = (item['source'], variant)
    if not targets and preview.get('sku_rule') == platform_sku.RULE:
        return False
    # Shared reservations cannot be changed underneath another active batch.
    others = db.execute("SELECT preview_json FROM prelisting_batches WHERE id<>? AND status<>'cancelled'", (current['id'],)).fetchall()
    for row in others:
        other = json.loads(row['preview_json'])
        if other['store']['id'] == store['id'] and any(
            platform_sku.identity(item['source'], variant) in targets
            for item in other['items'] for variant in item['variants']
        ):
            raise HTTPException(409, '部分 SKU 被其他未取消批次使用，保留原号码；请先核查相关批次')
    now = datetime.now(timezone.utc).isoformat()
    replacements = {}
    for key, (source, variant) in targets.items():
        # Numeric legacy suffixes are never generated again; cancelled snapshots keep the old IDs.
        db.execute('DELETE FROM platform_skus WHERE store_id=? AND source_key=? AND identity_key=?', (store['id'], *key))
        replacements[key] = platform_sku.allocate(db, store, source, variant, now)
    for item in preview['items']:
        for variant in item['variants']:
            key = platform_sku.identity(item['source'], variant)
            if key in replacements:
                variant['platform_sku'] = replacements[key]
    preview['sku_rule'] = platform_sku.RULE
    preview['preview_hash'] = preview_fingerprint(preview)
    db.execute('UPDATE prelisting_batches SET preview_json=?,updated_at=? WHERE id=?', (encoded(preview), now, current['id']))
    return True


def batch_sku_checks(db, ids, postgres):
    """统计当前草稿的父商品、SKU 和正式校验结果；未建草稿时仅显示计划数量。"""
    from .listing_prerequisites import validation_problem, changed_feedback
    from .walmart_publishing import latest_results
    marks = ','.join('?' for _ in ids)
    if postgres:
        preview = stored_jsonb('b.preview_json')
        identities = f"""SELECT jsonb_object_agg(v->>'platform_sku',v->>'listing_id')::text
                        FROM jsonb_array_elements({stored_jsonb('d.rows_json')}) v"""
        validation = stored_jsonb('d.validation_json')
    else:
        preview = 'b.preview_json'
        identities = """SELECT json_group_object(json_extract(value,'$.platform_sku'),json_extract(value,'$.listing_id'))
                        FROM json_each(d.rows_json)"""
        validation = 'd.validation_json'
    summaries = {}
    # 已建草稿的商品数和 SKU 数都由草稿行决定。只在未建草稿或有校验报告时读预览。
    records = db.execute(f"""SELECT b.id,
        CASE WHEN d.batch_id IS NULL THEN {preview}->>'total' END AS products,
        CASE WHEN d.batch_id IS NULL THEN {preview}->>'variant_count' END AS skus,
        CASE WHEN {validation}->>'id' IS NOT NULL THEN {preview}->'store'->>'id' END AS checked_store,
        d.revision, ({identities}) AS identities
        FROM prelisting_batches b LEFT JOIN walmart_listing_documents d ON d.batch_id=b.id
        WHERE b.id IN ({marks})""", tuple(ids)).fetchall()
    for row in records:
        bid = row['id']
        state, checked, passed = 'pending', 0, 0
        if row['revision'] is None:
            products, skus = int(row['products']), int(row['skus'])
        else:
            identities_by_sku = json.loads(row['identities'] or '{}')
            products, skus = len(set(identities_by_sku.values())), len(identities_by_sku)
            if row['checked_store'] is not None:
                doc = db.execute('SELECT batch_id,revision,version,validation_json FROM walmart_listing_documents WHERE batch_id=?', (bid,)).fetchone()
                account = db.execute('SELECT * FROM walmart_accounts WHERE store_id=?', (int(row['checked_store']),)).fetchone()
                report = json.loads(doc['validation_json'])
                changed = changed_feedback(report, latest_results(db, bid))
                if not validation_problem(db, doc, account, report, changed=changed):
                    results = [r for sku, r in report.get('rows', {}).items()
                               if sku in identities_by_sku and sku not in changed and not r.get('diagnostic_only')]
                    state, checked, passed = 'current', len(results), sum(r.get('valid') is True for r in results)
                else:
                    state = 'stale'
        summaries[bid] = dict(products=products, skus=skus, validation=state, checked=checked, passed=passed)
    return summaries


def editor_response(payload, request):
    response = JSONResponse(payload, headers={'Vary': 'Accept-Encoding'})
    accepted = request.headers.get('accept-encoding', '').lower().split(',')
    if len(response.body) >= 16384 and any(token.strip() == 'gzip' for token in accepted):
        return Response(gzip.compress(response.body, compresslevel=4), media_type='application/json',
                        headers={'Vary': 'Accept-Encoding', 'Content-Encoding': 'gzip'})
    return response


# 注册店铺维护、选择预览及批次创建、查询与管理端点。
def prelisting_routes(catalog):
    from .database import lock_batches, resource_locks
    router = APIRouter()

    # 从请求上下文提取当前操作人，用于本次批次的记录。
    def actor(request):
        return getattr(request.state, 'user', {}).get('id')

    # 将批次状态操作与账号、时间一起写入事件表。
    def event(db, bid, request, action, at):
        db.execute('INSERT INTO prelisting_events(batch_id,at,actor_id,action) VALUES(?,?,?,?)',
                   (bid, at, actor(request), action))

    # 按 ID 整理当前批次、设置及预览数据，供列表操作回显。
    def batch(db, bid):
        row = db.execute('SELECT * FROM prelisting_batches WHERE id=?', (bid,)).fetchone()
        if not row:
            raise HTTPException(404, '批次不存在')
        trash=db.execute('SELECT deleted_at FROM prelisting_batch_trash WHERE batch_id=?',(bid,)).fetchone()
        return dict(id=row['id'], status=row['status'], created_at=row['created_at'], updated_at=row['updated_at'],deleted_at=trash[0] if trash else None,
                    preview=json.loads(row['preview_json']), execution_enabled=False)

    # 列出本地刊登店铺及生成设置，供运营选择目标店铺。
    # HTTP 接口 GET /api/listing-stores。
    @router.get('/api/listing-stores')
    def stores():
        with catalog.connect() as db:
            from .listing_prerequisites import preparation_settings
            result=[]
            for r in db.execute('SELECT * FROM listing_stores ORDER BY lower(name)'):
                bound=db.execute("SELECT * FROM walmart_accounts WHERE store_id=? AND encrypted_credentials<>''",(r['id'],)).fetchone()
                result.append(dict(r) | {'marketplace':dict(bound).get('marketplace','US') if bound else 'US',
                    'default_brand':preparation_settings(db,bound).get('default_brand','') if bound else ''})
            return result

    # 新增店铺并分配唯一店铺代码，冲突时拒绝创建。
    # HTTP 接口 POST /api/listing-stores。
    # 请求体按 StoreInput 校验，字段包括 sku_code、name、marketplace_name。
    # 显式错误：409 SKU 店铺编码已被其他店铺使用；409 店铺已经存在，请使用已有店铺。
    @router.post('/api/listing-stores', status_code=201)
    def add_store(data: StoreInput):
        try:
            with catalog.connect() as db:
                write_lock(db, 'store-name:' + seller_key(data.name))
                code = data.sku_code or platform_sku.available_code(db, data.name)
                if code:
                    write_lock(db, 'store-prefix:' + platform_sku.prefix(code))
                    if not data.sku_code and platform_sku.code_in_use(db, code):
                        code = None
                if data.sku_code and platform_sku.code_in_use(db, code):
                    raise HTTPException(409, 'SKU 前缀已被其他店铺使用')
                store_id = insert_id(db, "INSERT INTO listing_stores(name,name_key,marketplace_name,origin,sku_code) VALUES(?,?,?,'manual',?)",
                                 (data.name, seller_key(data.name), data.marketplace_name or data.name, code))
                return dict(db.execute('SELECT * FROM listing_stores WHERE id=?', (store_id,)).fetchone())
        except INTEGRITY_ERRORS:
            raise HTTPException(409, '店铺已经存在，请使用已有店铺')

    # 更新店铺启用状态或代码，检查是否与已有预留冲突。
    # HTTP 接口 PATCH /api/listing-stores/{store_id}。
    # 请求体按 StoreState 校验，字段包括 sku_code、active。
    # 已分配 SKU 后只能显式设置完整前缀，不能清空或通过旧页面改写。
    @router.patch('/api/listing-stores/{store_id}')
    def store_status(store_id: int, data: StoreState):
        with catalog.connect() as db:
            write_lock(db, f'walmart-submit-store:{store_id}')
            store = db.execute('SELECT * FROM listing_stores WHERE id=?', (store_id,)).fetchone()
            if not store:
                raise HTTPException(404, '店铺不存在')
            if 'sku_code' in data.model_fields_set and data.sku_code != store['sku_code']:
                if len(data.sku_code or '') != 4 and db.execute(
                        'SELECT 1 FROM platform_skus WHERE store_id=?', (store_id,)).fetchone():
                    raise HTTPException(409, '该店铺已分配 SKU，请填写完整四位前缀')
                if data.sku_code:
                    write_lock(db, 'store-prefix:' + platform_sku.prefix(data.sku_code))
                if data.sku_code and platform_sku.code_in_use(db, data.sku_code, store_id):
                    raise HTTPException(409, 'SKU 前缀已被其他店铺使用')
                db.execute('UPDATE listing_stores SET sku_code=? WHERE id=?', (data.sku_code, store_id))
            if data.active is not None:
                db.execute('UPDATE listing_stores SET active=? WHERE id=?', (int(data.active), store_id))
            return {'ok': True}

    # 将显式勾选或筛选范围解析为可选择的商品和子变体，返回总数。
    # HTTP 接口 POST /api/prelisting/selection。
    # 请求体按 SelectionInput 校验，字段包括 listing_ids、filters。
    # 显式错误：409 部分所选商品不存在，请刷新商品库；422 每批请选择 1–500 个商品；请缩小筛选范围。
    @router.post('/api/prelisting/selection')
    def selection(data: SelectionInput, request: Request):
        with catalog.connect() as db:
            read_snapshot(db)
            rows = selected_rows(catalog, db, data, actor_id=catalog_actor(request))
        items=[]
        for row in rows:
            item=json.loads(row['data_json'])
            from .product_ranges import matching_variants
            scope = data.filters or data.variant_filters
            children = matching_variants(item, **(scope.model_dump() if scope else {}))
            if item['variants'] and not children:
                continue
            raw_variants=children or [dict(sku='__parent__',asin=item.get('asin',''),price=item.get('price'),stock=item.get('stock'),attributes={})]
            images=item.get('images') or next((v.get('images',[]) for v in raw_variants if v.get('images')),[])
            fallback_image=images[0] if images else ''
            items.append(dict(listing_id=row['id'],title=item['copy']['title'],source=item['source'],
                asin=item.get('asin',''),image=images[0] if images else '',
                currency=((item.get('source_facts') or {}).get('currency') or ('CAD' if item['source']=='GigaB2B_CA' else 'USD'))
                    if item['source'] in ('GigaB2B','GigaB2B_CA','Saleyee') else ('CAD' if item['source']=='Amazon_CA' else 'USD'),
                variants=[dict(sku=v['sku'],asin=v.get('asin',''),price=v.get('price'),stock=v.get('stock'),
                    image=(v.get('images') or [fallback_image])[0],attributes=v.get('attributes',{})) for v in raw_variants]))
        return editor_response(dict(items=items,total=len(items)), request)

    # 在稳定读快照中生成价格和子项预览，供创建前核对。
    # HTTP 接口 POST /api/prelisting/preview。
    # 请求体按 PlanInput 校验，字段包括 listing_ids、variant_skus、filters、store_id、brand、multiplier。
    @router.post('/api/prelisting/preview')
    def preview(data: PlanInput, request: Request):
        with catalog.connect() as db:
            read_snapshot(db)
            result = build_preview(catalog, db, data, actor_id=catalog_actor(request))[0]
        return editor_response(result, request)

    # 查询当前商品范围可复用的刊登模板与版本。
    # HTTP 接口 POST /api/prelisting/templates。
    # 请求体按 PlanInput 校验，字段包括 listing_ids、variant_skus、filters、store_id、brand、multiplier。
    @router.post('/api/prelisting/templates')
    def templates(data: PlanInput, request: Request):
        from .listing_templates import template_options
        with catalog.connect() as db:
            read_snapshot(db)
            return template_options(db, selected_rows(catalog, db, data, actor_id=catalog_actor(request)), data)

    # 按请求键和预览摘要创建批次，冻结来源并建立占用，重复请求可返回原结果。
    # HTTP 接口 POST /api/prelisting/batches。
    # 请求体按 CreateInput 校验，字段包括 listing_ids、variant_skus、filters、store_id、brand、multiplier。
    # 预览变化只标记提醒；仍核对请求幂等性和所选商品身份。
    @router.post('/api/prelisting/batches', status_code=201)
    def create(data: CreateInput, request: Request, background_tasks: BackgroundTasks):
        request_hash = fingerprint(data.model_dump(mode='json'))
        with catalog.connect() as db:
            write_lock(db, 'batch-request:' + str(data.request_key))
            prior = db.execute('SELECT id,request_hash FROM prelisting_batches WHERE request_key=?', (str(data.request_key),)).fetchone()
            if prior:
                if prior['request_hash'] != request_hash:
                    raise HTTPException(409, '重复请求的参数发生变化，请重新预览')
                return batch(db, prior['id'])
            selected = data.listing_ids or [r['id'] for r in selected_rows(catalog, db, data, actor_id=catalog_actor(request))]
            resource_locks(db, ('listing-write:' + lid for lid in selected))
            resource_locks(db, ['seller-rules', f'walmart-submit-store:{data.store_id}'], shared=True)
            result, rows = build_preview(catalog, db, data, actor_id=catalog_actor(request))
            if data.filters and set(selected) != {r['id'] for r in rows}:
                raise HTTPException(409, '筛选结果已变化，请刷新预览')
            mark_preview_changes(result, data)
            if not result['can_create']:
                raise HTTPException(409, '本次选择包含重复商品，请调整选择')
            bid, now = uuid.uuid4().hex, datetime.now(timezone.utc).isoformat()
            from .listing_prerequisites import pool_assignment
            candidates = {}
            resource_locks(db, ('ean-owner:' + encoded([item['source'], v['sku'], result['brand']])
                                for item in result['items'] for v in item['variants']))
            for item in result['items']:
                for variant in item['variants']:
                    variant['platform_sku'] = platform_sku.allocate(db, result['store'], item['source'], variant, now)
                    assigned=pool_assignment(db,item['source'],variant['sku'],result['brand'],actor(request),candidates=candidates)
                    if assigned:
                        variant['assigned_identifier']=dict(state='assigned',type=assigned['kind'],value=assigned['value'])
                    elif 'assigned_identifier' in variant:
                        variant['assigned_identifier']=dict(state='exhausted',type='EAN',value='')
            settings = dict(listing_ids=[r['id'] for r in rows], store_id=data.store_id, brand=data.brand, multiplier=str(data.multiplier))
            if data.variant_skus is not None:
                settings['variant_skus'] = {lid: data.variant_skus[lid] for lid in settings['listing_ids']}
            if data.template_batches:
                settings['template_batches'] = data.template_batches
            db.execute('INSERT INTO prelisting_batches VALUES(?,?,?,?,?,?,?,?,?)',
                       (bid, str(data.request_key), request_hash, 'draft', now, now, actor(request), encoded(settings), encoded(result)))
            for row, item in zip(rows, result['items']):
                db.execute('INSERT INTO prelisting_items VALUES(?,?,?,?)', (bid,row['id'],row['digest'],row['data_json']))
                db.execute('''INSERT INTO prelisting_claims VALUES(?,?,?,?)
                    ON CONFLICT(source_key,asin,store_id) DO UPDATE SET batch_id=excluded.batch_id''', (seller_key(item['source']),claim_identity(item),data.store_id,bid))
            event(db, bid, request, 'create', now)
            if data.template_batches:
                from .listing_templates import create_document
                create_document(catalog, db, bid, data, actor(request))
            from .listing_generation_jobs import auto_start
            # 复用模板的批次已有复制的文案，常规新建批次只准备草稿。
            if not data.template_batches:
                background_tasks.add_task(auto_start,catalog,request.app.state.walmart_publisher,bid,actor(request))
            return batch(db, bid)

    # 按时间、店铺、品牌或处理状态分页读取批次，区分仍待提交或需重试的行。
    # HTTP 接口 GET /api/prelisting/batches。
    # 显式错误：422 开始时间不能晚于结束时间。
    @router.get('/api/prelisting/batches')
    @catalog.cache.page('batches')
    def batches(request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                status:Literal['','draft','confirmed','cancelled','review_failed','unsubmitted','processing','awaiting_publication','unknown','published']='',store_id:int=Query(0,ge=0),
                q:str=Query('',max_length=200),trash:bool=False,
                created_from:AwareDatetime | None=None,created_to:AwareDatetime | None=None):
        if created_from and created_to and created_from>created_to:
            raise HTTPException(422,'开始时间不能晚于结束时间')
        with catalog.connect() as db:
            read_snapshot(db)
            store_expr=f"{stored_jsonb('b.preview_json')}->'store'->>'id'" if catalog.postgres else "CAST(json_extract(b.preview_json,'$.store.id') AS TEXT)"
            brand_expr=f"{stored_jsonb('b.preview_json')}->>'brand'" if catalog.postgres else "json_extract(b.preview_json,'$.brand')"
            name_expr=f"{stored_jsonb('b.preview_json')}->'store'->>'name'" if catalog.postgres else "json_extract(b.preview_json,'$.store.name')"
            where=['t.batch_id IS NOT NULL' if trash else 't.batch_id IS NULL'];args=[]
            counters = ('review_failed_count','processing_count','awaiting_publication_count','unknown_count','published_count')
            failed='COALESCE(o.review_failed_count,0)'
            total_skus=f"CAST({stored_jsonb('b.preview_json')}->>'variant_count' AS INTEGER)" if catalog.postgres else "CAST(json_extract(b.preview_json,'$.variant_count') AS INTEGER)"
            pending=f"(CASE WHEN d.batch_id IS NOT NULL THEN COALESCE(p.unsubmitted_count,0) ELSE COALESCE({total_skus},0) END)"
            outcome_conditions=[]
            # 审核失败按各 SKU 最新尝试统计，同一批次可同时留有未提交与已退回的行。
            if status=='review_failed':outcome_conditions.append(f'{failed}>0')
            elif status=='unsubmitted':outcome_conditions.append(f"b.status<>'cancelled' AND {pending}>0")
            elif status in ('processing','awaiting_publication','unknown'):
                outcome_conditions.append(f'COALESCE(o.{status}_count,0)>0')
            elif status=='published':
                outcome_conditions.append(f'COALESCE(o.published_count,0)>0 AND {pending}=0 AND {failed}=0 AND COALESCE(o.processing_count,0)=0 AND COALESCE(o.awaiting_publication_count,0)=0 AND COALESCE(o.unknown_count,0)=0')
            elif status:where.append('b.status=?');args.append(status)
            if store_id:where.append(f'{store_expr}=?');args.append(str(store_id))
            for value,operator in ((created_from,'>='),(created_to,'<=')):
                if value is not None:
                    # Stored timestamps are text; compare instants, including legacy offsets.
                    column='CAST(b.created_at AS timestamptz)' if catalog.postgres else 'julianday(b.created_at)'
                    parameter='CAST(? AS timestamptz)' if catalog.postgres else 'julianday(?)'
                    where.append(f'{column}{operator}{parameter}')
                    args.append(value.astimezone(timezone.utc).isoformat())
            if q.strip():
                from .product_search import batch_keyword_sql
                product_clause, product_params = batch_keyword_sql(catalog.postgres)
                where.append(f"(lower(b.id) LIKE ? ESCAPE '!' OR lower({brand_expr}) LIKE ? ESCAPE '!' OR lower({name_expr}) LIKE ? ESCAPE '!' OR {product_clause})")
                literal = q.strip().lower().replace('!', '!!').replace('%', '!%').replace('_', '!_')
                args.extend(['%' + literal + '%'] * (3 + product_params))
            from .prelisting_queries import batch_status_sql
            matching=' FROM prelisting_batches b LEFT JOIN prelisting_batch_trash t ON b.id=t.batch_id WHERE '+' AND '.join(where)
            order=' ORDER BY b.created_at DESC,b.id LIMIT ? OFFSET ?'
            # 普通列表先确定本页 ID，避免展开全部历史批次的草稿和提交记录。
            # 按提交结果筛选则必须先统计再分页，否则总数和跨页结果会不正确。
            if outcome_conditions:
                candidates='SELECT b.id'+matching
                total_expr='COUNT(*) OVER ()'
            else:
                candidates='SELECT b.id,COUNT(*) OVER () AS match_total'+matching+order
                total_expr='c.match_total'
            prefix=batch_status_sql(catalog.postgres,candidates)
            relation=(' FROM candidates c JOIN prelisting_batches b ON b.id=c.id'
                ' LEFT JOIN prelisting_batch_trash t ON b.id=t.batch_id'
                ' LEFT JOIN batch_outcomes o ON o.batch_id=b.id'
                ' LEFT JOIN walmart_listing_documents d ON d.batch_id=b.id'
                ' LEFT JOIN pending_counts p ON p.batch_id=b.id WHERE '+(' AND '.join(outcome_conditions) or '1=1'))
            counts_sql=','.join(f'COALESCE(o.{key},0) AS {key}' for key in counters)
            page_sql=f'SELECT b.id,t.deleted_at,{counts_sql},CASE WHEN d.batch_id IS NOT NULL THEN COALESCE(p.unsubmitted_count,0) END AS unsubmitted_count,{total_expr} AS match_total'+relation
            if outcome_conditions:
                page_sql+=order
            rows=db.execute(prefix+'SELECT b.id,b.status,b.created_at,b.preview_json,page_rows.* FROM ('+page_sql+') page_rows JOIN prelisting_batches b ON b.id=page_rows.id ORDER BY b.created_at DESC,b.id',(*args,page_size,(page-1)*page_size)).fetchall()
            total=rows[0]['match_total'] if rows else 0
            if not rows and page>1:
                count_sql=prefix+'SELECT count(*)'+relation if outcome_conditions else 'SELECT count(*)'+matching
                total=db.execute(count_sql,args).fetchone()[0]
            items=[]
            for r in rows:
                p=json.loads(r['preview_json'])
                items.append(dict(id=r['id'],status=r['status'],created_at=r['created_at'],deleted_at=r['deleted_at'],store=p['store']['name'],
                                  brand=p['brand'],multiplier=p['multiplier'],total=p['total'],ready_count=p['ready_count'],variant_count=p['variant_count'],**{key:r[key] for key in counters},
                                  unsubmitted_count=r['unsubmitted_count'] if r['unsubmitted_count'] is not None else int(p['variant_count'] or 0)))
            return dict(items=items,total=total,page=page,page_size=page_size)

    # 批次列表一次读取本页每批最新任务，只返回进度计数，避免轮询下载 SKU 资料和模型报告。
    @router.get('/api/prelisting/generation-progress')
    def generation_progress(request: Request, ids: list[str] = Query(min_length=1, max_length=100), include_checks: bool = False):
        return catalog.cache.progress(request, ids, include_checks,
                                      lambda missing: load_progress(missing, include_checks))

    def load_progress(ids, include_checks):
        marks = ','.join('?' for _ in ids)
        with catalog.connect() as db:
            read_snapshot(db)
            checks = batch_sku_checks(db, ids, catalog.postgres) if include_checks else {}
            jobs = db.execute(f"""SELECT j.batch_id,j.state,j.report_json FROM prelisting_batches b
                JOIN live_generation_jobs j ON j.id=(SELECT id FROM listing_generation_jobs
                    WHERE batch_id=b.id ORDER BY started_at DESC,id DESC LIMIT 1)
                WHERE b.id IN ({marks})""", tuple(ids)).fetchall()
        progress = {}
        for job in jobs:
            report = json.loads(job['report_json'])
            rows = report.get('rows', {})
            sources = set(report.get('collected_sources', {})) | set(report.get('source_capture_ids', {}))
            sources.update(sku for sku, row in rows.items()
                           if 'source_collection' in row or 'collection' in row or row.get('state') == 'skipped')
            filled = sum(row.get('state') in PROCESSED_GENERATION_STATES for row in rows.values())
            unknown = (job['state'] in ('failed', 'interrupted') and report.get('source_targets') and
                       'collected_sources' not in report and 'source_capture_ids' not in report and not sources)
            progress[job['batch_id']] = dict(state=job['state'], total=report.get('total'),
                sources=None if unknown else len(sources), filled=filled)
            if report.get('source_mode') == 'collect':
                progress[job['batch_id']]['collect_only'] = True
        if include_checks:
            return {bid: dict(**counts, generation=progress.get(bid)) for bid, counts in checks.items()}
        return progress

    # 在事务内核对所选全部批次后批量执行删除或恢复，防止部分成功。
    # HTTP 接口 POST /api/prelisting/batches/bulk-action。
    # 请求体按 BatchBulkAction 校验，字段包括 ids、action。
    # 显式错误：409 所选批次已有沃尔玛提交记录，请在审核进度中处理，不能直接删除。
    @router.post('/api/prelisting/batches/bulk-action')
    @retry_transaction
    def bulk_action(data:BatchBulkAction,request:Request):
        with catalog.connect() as db:
            lock_batches(db, data.ids)
            # Validate the whole selection first, so mixed-status requests change nothing.
            for bid in data.ids:
                current=batch(db,bid)
                if db.execute("SELECT 1 FROM walmart_listing_attempts WHERE batch_id=? AND state<>'rejected'",(bid,)).fetchone():
                    raise HTTPException(409,'所选批次已有沃尔玛提交记录，请在审核进度中处理，不能直接删除')
            at=datetime.now(timezone.utc).isoformat();changed=0
            for bid in data.ids:
                exists=db.execute('SELECT 1 FROM prelisting_batch_trash WHERE batch_id=?',(bid,)).fetchone()
                if data.action=='delete' and not exists:
                    # End local preparation atomically with hiding the record.
                    # Old workers and browser receipts must never resume deleted batches.
                    db.execute("UPDATE prelisting_batches SET status='cancelled',updated_at=? WHERE id=?",(at,bid))
                    db.execute('DELETE FROM prelisting_claims WHERE batch_id=?',(bid,))
                    db.execute("""UPDATE listing_generation_jobs SET state='interrupted',message=?,updated_at=?
                        WHERE batch_id=? AND state IN ('awaiting_sources','queued','running')""",
                        ('批次已删除，资料生成已停止；已保存内容保留',int(datetime.now(timezone.utc).timestamp()),bid))
                    db.execute('INSERT INTO prelisting_batch_trash VALUES(?,?,?)',(bid,at,actor(request)))
                elif data.action=='restore' and exists:
                    db.execute('DELETE FROM prelisting_batch_trash WHERE batch_id=?',(bid,))
                else:continue
                event(db,bid,request,'trash' if data.action=='delete' else 'restore',at);changed+=1
            return dict(changed=changed)

    @router.get('/api/prelisting/batches/{bid}/products/{listing_id}')
    def batch_product(bid: str, listing_id: str, request: Request):
        # Shared editor: verify membership in the actual batch, never grant catalog access.
        with catalog.connect() as db:
            if not db.execute('SELECT 1 FROM prelisting_items WHERE batch_id=? AND listing_id=?',
                              (bid, listing_id)).fetchone():
                raise HTTPException(404, '批次商品不存在')
            visible = can_open(db, listing_id, catalog_actor(request))
        product = catalog.get(listing_id)
        if not product:
            raise HTTPException(404, '批次商品不存在')
        return product | {'catalog_visible': visible}

    # 读取单个批次的设置、状态和冻结的商品资料。
    @router.get('/api/prelisting/batches/{bid}')
    def detail(bid: str, request: Request, summary: bool = False):
        with catalog.connect() as db:
            result = batch(db, bid)
            if summary:
                # Only the SKU rule is needed to decide whether the editor can open.
                result['preview'] = {'sku_rule': result['preview'].get('sku_rule')}
        return editor_response(result, request)

    # 按目标批次执行指定状态操作，核对现有状态、来源和占用关系。
    # HTTP 接口 POST /api/prelisting/batches/{bid}/action。
    # 请求体按 BatchAction 校验，字段包括 action。
    # 显式错误：409 批次已移入回收站，请先恢复记录；409 该批次已有沃尔玛提交记录，不能取消或重新分配 SKU；请在上架资料中修正失败项；409 已取消的批次不能确认，请重新创建。
    @router.post('/api/prelisting/batches/{bid}/action')
    @retry_transaction
    def action(bid: str, data: BatchAction, request: Request):
        with catalog.connect() as db:
            write_lock(db, batch_id=bid)
            current=batch(db,bid)
            resource_locks(db, ['seller-rules'], shared=True)
            resource_locks(db, ['walmart-submit-store:' + str(current['preview']['store']['id'])],
                           shared=data.action != 'upgrade_skus')
            if current['deleted_at']:
                raise HTTPException(409,'批次已移入回收站，请先恢复记录')
            if data.action in ('cancel','upgrade_skus') and db.execute(
                "SELECT 1 FROM walmart_listing_attempts WHERE batch_id=? AND state<>'rejected'", (bid,)).fetchone():
                raise HTTPException(409, '该批次已有沃尔玛提交记录，不能取消或重新分配 SKU；请在上架资料中修正失败项')
            if data.action == 'upgrade_skus':
                if upgrade_draft_skus(db, current):
                    event(db, bid, request, 'upgrade_skus', datetime.now(timezone.utc).isoformat())
                return batch(db, bid)
            target='confirmed' if data.action == 'confirm' else 'cancelled'
            if current['status'] == target:
                return current
            if current['status'] == 'cancelled':
                raise HTTPException(409, '已取消的批次不能确认，请重新创建')
            if target == 'confirmed':
                if current['preview'].get('sku_rule') != platform_sku.RULE:
                    raise HTTPException(409, '旧批次尚未使用新规则 SKU，请先升级 SKU，或取消后重新创建')
                row=db.execute('SELECT settings_json FROM prelisting_batches WHERE id=?',(bid,)).fetchone()
                # 确认已保存的批次，只核对店铺、商品归属和黑名单，不比较商品库内容或顺序。
                frozen = current['preview']
                refreshed,_=build_preview(catalog,db,stored_plan(row[0]),exclude_batch=bid,frozen=frozen)
                if (not refreshed['can_create'] or preview_identities(refreshed) != preview_identities(frozen)
                        or any(not v.get('platform_sku') for i in frozen['items'] for v in i['variants'])):
                    raise HTTPException(409, '批次平台 SKU 与店铺分配记录不一致，请核查')
                if any(e.startswith('卖家已拉黑') for i in refreshed['items'] for e in i['errors']):
                    raise HTTPException(409, '商品卖家已被拉黑，已阻止确认')
                if frozen['ready_count'] != frozen['total']:
                    raise HTTPException(409,'批次存在待复核项，请核对缺失资料')
            now=datetime.now(timezone.utc).isoformat()
            db.execute('UPDATE prelisting_batches SET status=?,updated_at=? WHERE id=?',(target,now,bid))
            if target == 'cancelled':
                db.execute('DELETE FROM prelisting_claims WHERE batch_id=?',(bid,))
            event(db,bid,request,data.action,now)
            return batch(db,bid)

    return router

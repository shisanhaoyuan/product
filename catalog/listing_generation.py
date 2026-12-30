# 先把当前子商品的证据映射到官方字段，再让模型处理仍缺失的内容。
# 校验依赖本行选定的商品类型。
"""SKU-scoped deterministic mappings and bounded AI proposals over official schemas."""
import copy
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fractions import Fraction
from math import gcd, lcm
from pathlib import Path

from jsonschema import Draft7Validator
from referencing import Registry
from referencing.exceptions import NoSuchResource, Unresolvable

from .listing_ai_client import ListingAIError
from .listing_source_attributes import length_unit
from .listing_titles import COPY_FIELDS, branded_title, source_title, source_brands, normalize_copy_brand, brand_errors, replace_brand
from .walmart_listing_schema import plain, sections, feed_item, schema_errors, identifier_errors, precise_validator
from .listing_skill_defaults import has_default, skill_default, fixed_origin, enforce_origin

RULES_VERSION = 'listing-generation-v48-title-review'
RULES = Path(__file__).with_name('listing_generation_rules.md').read_text()
BLOCKED = re.compile(r'^manufacturer(?:_?name)?$|prop.?65|warranty|certif|nrtl|chemical|origin|warning|exempt|gtin|upc|ean|model|partnumber|taxcode|^count_?per_?pack$', re.I)
PROTECTED = {'variantGroupId','variantAttributeNames','isPrimaryVariant','swatchImages','sku','productIdentifiers','inventory','price','msrp','SkuUpdate','ProductIdUpdate','fulfillmentCenterID'}
CONTENT_FIELDS = {'productName','brand','shortDescription','keyFeatures','mainImageUrl','productSecondaryImageURL'}


# 识别缺失标量或空结构，合法的零与布尔值需单独判断。
def empty(value):
    if value is None:
        return True
    if isinstance(value, str):
        return not plain(value).strip()
    if isinstance(value, (list, dict)):
        return not value or all(empty(v) for v in (value.values() if isinstance(value, dict) else value))
    return False


# 统一大小写、连词与空白，用于类目和属性的语义匹配。
def norm(value):
    return re.sub(r'\s+', ' ', str(value).casefold().replace('&', ' and ')).strip()


# 模式校验能确认数据类型，这里另行检查候选值与来源事实的语义是否相符，避免把有效格式写到错误字段。
# 在模式校验之外检查字段值的语义冲突，返回能供修复流程使用的原因。
def semantic_patch_error(path, value, facts, previous=None, *, estimated=False):
    """Reject known invalid shortcuts even when they satisfy a schema enum."""
    # 从嵌套事实中收集可比较文字，把视觉推断和直接来源分开处理。
    def values(data):
        if isinstance(data, dict):
            return ' '.join(values(v) for k,v in data.items() if k != 'visual_evidence')
        if isinstance(data, list):
            return ' '.join(values(v) for v in data)
        return str(data) if data is not None else ''
    text = values(facts)
    text += ' ' + ' '.join(str(v.get('source_text','')) for v in facts.get('visual_evidence',[])
                          if isinstance(v,dict) and v.get('kind')=='image_label')
    if path.split('.')[-1].casefold() == 'bedsize':
        if not estimated and not re.search(r'\b(bed|mattress|sleep\w*)\b|床|睡眠',text,re.I):
            return '没有床面、床垫或睡眠用途依据，不能选择离散床型'
        if 'non-standard' in norm(value).replace(' ','-') and not re.search(
                r'\bnon[ -]?standard\b|\bcustom[ -](?:size|mattress)\b|非标准|定制床',text,re.I):
            return '缺少非标准床面或定制床垫依据，不能因尺寸未知选择 Non-Standard'
    if (re.search(r'\bsleeper\b',str(previous),re.I) and
            not re.search(r'\bsleeper\b',str(value),re.I) and re.search(r'\bsleeper\b',text,re.I)):
        return '来源明确包含 Sleeper，不能删除睡眠款式以避开条件必填'
    return ''


# 从模型列出的候选中比较证据及可信度，只采纳符合规格的最高优先项。
def ranked_action(action, definition, facts):
    """Select the highest-confidence valid proposal, never enum order/default scores."""
    if not isinstance(action,dict):
        return action
    candidates=action.get('candidates')
    if candidates is None:
        return action  # Older compatible providers may still return one action.
    if not isinstance(candidates,list):
        return {}
    valid=[]
    for candidate in candidates[:20]:
        if not isinstance(candidate,dict):
            continue
        confidence=candidate.get('confidence');refs=candidate.get('refs',[])
        if (candidate_value(definition,candidate.get('value')) is None
                or type(confidence) not in (int,float) or not 0<confidence<=1
                or candidate.get('kind') not in ('source','estimate')
                or not isinstance(candidate.get('reason'),str) or not candidate['reason'].strip()
                or not isinstance(refs,list) or any(not fact_reference_exists(facts,r) for r in refs)
                or candidate['kind']=='source' and (confidence<=.75 or not refs
                    or any(r.startswith('visual_evidence') for r in refs))
                or semantic_patch_error(str(action.get('field','')),candidate.get('value'),facts,
                    estimated=candidate.get('kind')=='estimate')):
            continue
        valid.append(candidate)
    # 取合法候选中置信度最高的一项。
    return (max(valid,key=lambda c:c['confidence']) | {'field':action.get('field')}) if valid else {}


# 从图片证据识别可能的床尺寸，返回符合字段定义的候选或空值。
def visual_bed_size(key, definition, facts):
    if key.casefold()!='bedsize':
        return None
    candidates=[]
    for index,observation in enumerate(facts.get('visual_evidence',[])):
        if not isinstance(observation,dict):
            continue
        attribute=re.sub(r'[^a-z]', '',str(observation.get('attribute','')).casefold())
        if attribute not in ('bedsize','visiblebedsize'):
            continue
        value=candidate_value(definition,observation.get('value'))
        confidence=observation.get('confidence')
        if (value is None or observation.get('kind') not in ('visual_inference','image_label')
                or not observation.get('images') or not observation.get('reason')
                or type(confidence) not in (int,float) or not 0<confidence<=1
                or semantic_patch_error('visible.'+key,value,facts,estimated=True)):
            continue
        candidates.append(dict(value=value,kind='visual_inference',confidence=confidence,
            refs=['visual_evidence.'+str(index)],reason=observation['reason'],
            selection_policy='user_authorized_highest_confidence'))
    # 在有视觉证据的候选中按置信度择优。
    return max(candidates,key=lambda c:c['confidence']) if candidates else None


# 把底层校验错误按可编辑字段汇总，减少重复提示并保留定位路径。
def summarize_generation_issues(issues):
    """One navigable issue per field, keeping every distinct raw reason as detail.

    AI paths and official feed paths point at the same editable document. This
    also projects historical reports without changing their persisted audit.
    """
    grouped = {}
    for issue in issues:
        path = issue.get('path', '')
        path = re.sub(r'^MPItem\.\d+\.Visible\.[^.]+\.', 'visible.', path)
        path = re.sub(r'^MPItem\.\d+\.Orderable\.', 'orderable.', path)
        if path == 'identification' or path.startswith('orderable.productIdentifiers'):
            path = 'identification'
        key = path if path else ('', issue['message'])
        entry = grouped.setdefault(key, dict(path=path, message=issue['message'], details=[]))
        original = dict(path=issue.get('path', ''), message=issue['message'])
        if original not in entry['details']:
            entry['details'].append(original)
        # Keep the latest specific explanation instead of a second generic
        # "required"/"minLength" error for the same unresolved field.
        # 识别应由具体字段原因取代的通用缺项消息。
        generic = lambda text: any(v in text for v in ('缺少必填项', '内容不足', 'AI 属性值、证据'))
        if generic(entry['message']) or not generic(issue['message']):
            entry['message'] = issue['message']
    return list(grouped.values())


# 模型给出的证据引用要能回到该 SKU 的资料。
# 无效引用不能当作字段取值的依据。
# 检查模型声明的来源引用是否确实存在于当前 SKU 的事实集合。
def fact_reference_exists(facts, ref):
    """Resolve actual dotted fact paths, including dotted root keys and list indexes.

    Facts deliberately have roots such as content.copy and detail.attributes.
    A model may cite the precise leaf content.copy.title or an attribute whose
    name contains spaces/dots; accept only a present, nonempty value from facts.
    """
    if not isinstance(ref,str) or not ref or len(ref)>500:
        return False

    # 沿证据路径查找嵌套数据，路径无法还原时报告引用无效。
    def resolve(value, path):
        if not path:
            return not empty(value)
        if isinstance(value,dict):
            # Prefer the longest actual key. Do not invent a property by
            # splitting an existing dotted name into unrelated short names.
            for key in sorted((k for k in value if isinstance(k,str)),key=len,reverse=True):
                if path==key:
                    return not empty(value[key])
                if path.startswith(key+'.'):
                    return resolve(value[key],path[len(key)+1:])
        elif isinstance(value,list):
            index,_,rest=path.partition('.')
            if index.isascii() and index.isdigit() and len(index)<10 and int(index)<len(value):
                return resolve(value[int(index)],rest)
        return False

    return resolve(facts,ref)


# 按当前已经填入的值确定生效的必填项，先填控制字段可能会激活新的条件字段。
# 结合当前取值解析正式规格的必填集合，包含已触发的条件字段。
def required_keys(schema, value):
    result = set(schema.get('required', []))
    for branch in schema.get('allOf', []):
        result.update(required_keys(branch, value))
    if 'if' in schema:
        branch = schema.get('then' if Draft7Validator(schema['if']).is_valid(value) else 'else', {})
        result.update(required_keys(branch, value))
    for keyword in ('oneOf', 'anyOf'):
        valid = [s for s in schema.get(keyword, []) if Draft7Validator(s).is_valid(value)]
        if len(valid) == 1:
            result.update(required_keys(valid[0], value))
    for keyword in ('dependencies', 'dependentRequired', 'dependentSchemas'):
        for key, dep in schema.get(keyword, {}).items():
            if key in value:
                result.update(dep if isinstance(dep, list) else required_keys(dep, value))
    return result


# 从本行所属商品和变体建立输入，后续映射和模型提议均以这份资料为依据。
# 合并本商品和当前子项的冻结资料，生成后续字段映射限定的证据集。
def source_facts(source, item, variant):
    """Never attach a parent's/another variant's facts to a child."""
    content = variant.get('content') or {}
    facts = {f'content.{k}': v for k, v in content.items()
             if k in ('copy','attributes','shipping_weight') and not empty(v)}
    facts['category'] = item.get('category', '')
    facts['category_hints'] = item.get('category_hints', [])
    facts['source_brands'] = source_brands(source)
    if source.get('brand'):
        facts['source_brand'] = source['brand']
    if source.get('source') not in ('GigaB2B', 'GigaB2B_CA', 'Saleyee'):
        if source.get('variants'):
            own = [v for v in source['variants'] if v.get('sku') == variant['sku']]
            if len(own) != 1:
                raise ListingAIError('来源子 SKU 不唯一，已停止生成')
            if variant.get('asin') and own[0].get('asin') != variant['asin']:
                raise ListingAIError('来源子 SKU 的 ASIN 与预上架记录不一致，已停止生成')
            matched = own[0]
        elif source.get('sku') == variant['sku'] and (not variant.get('asin') or source.get('asin') == variant['asin']):
            matched = source
        else:
            matched = None
        if matched:
            if empty((facts.get('content.copy') or {}).get('title')):
                title = (matched.get('copy') or {}).get('title')
                if empty(title) and variant.get('asin') and variant['asin'] == source.get('asin'):
                    title = (source.get('copy') or {}).get('title') or item.get('title')
                if not empty(title):
                    facts['content.copy'] = {**(facts.get('content.copy') or {}), 'title': title}
            if matched.get('source_facts'):
                facts['verified_source'] = matched['source_facts']
            from .listing_source_attributes import attributes
            current = attributes(matched)
            if matched.get('fields'):
                current = attributes({'attributes': current, 'source_facts': {'raw_attributes': matched['fields']}})
            merged = attributes({'attributes': content.get('attributes') or {},
                                 'source_facts': {'raw_attributes': current}})
            if merged:
                facts['content.attributes'] = merged
    if source.get('source') == 'Saleyee':
        detail = ((source.get('source_facts') or {}).get('saleyee') or {}).get('detail') or {}
        if source.get('sku') != variant['sku'] or detail.get('Sku') != variant['sku']:
            raise ListingAIError('赛盈详情与当前来源 SKU 不一致，已停止生成')
        allowed = ('EnName', 'CnName', 'GoodsDescriptionList', 'ProductAttributeList',
                   'CategoryFirstNameEN', 'CategorySecondNameEN', 'CategoryThirdNameEN', 'MapGroupList')
        facts.update({f'detail.{k}': detail[k] for k in allowed if k in detail and not empty(detail[k])})
        # Spec/Goods dimensions have no documented units: do not guess inches or pounds.
    if source.get('source') in ('GigaB2B', 'GigaB2B_CA'):
        detail = ((source.get('source_facts') or {}).get('giga') or {}).get('detail') or {}
        if source.get('sku') != variant['sku'] or detail.get('sku') != variant['sku']:
            raise ListingAIError('云仓详情与当前来源 SKU 不一致，已停止生成')
        allowed = ['productName','description','characteristics','attributes','mainColor','mainMaterial',
                   'manufacturer','manufacturerName',
                   'placeOfOrigin','mpn','assembledLength','assembledWidth','assembledHeight','assembledWeight',
                   'assembledLengthUnit','assembledWeightUnit','length','width','height','weight','lengthUnit',
                   'weightUnit','lengthCm','widthCm','heightCm','weightKg','comboInfo','comboFlag','customList']
        facts.update({f'detail.{k}': detail[k] for k in allowed if k in detail and not empty(detail[k])})
    return facts


# 按品牌和文案规则调整当前行已有内容，并记录字段处理依据。
def prepare_copy(row, facts, provenance):
    """Normalize source copy, with the explicit title-brand exception for all drafts."""
    original = facts.get('content.copy') or {}
    brand = row['visible'].get('brand', '')
    old_brand = facts.get('source_brand', '')
    forbidden = re.compile(r'\b(?:manufacturer|warranty|UPC|EAN|GTIN|ASIN|best sellers rank|customer reviews)\b', re.I)
    # 清理当前行文案中的重复品牌或多余文字，保留其描述结构。
    def clean(text, description=False):
        text = plain(text)
        if old_brand and brand and norm(old_brand) != norm(brand):
            # 用目标品牌的字面值替换命中的来源品牌。
            text = replace_brand(text, [old_brand], brand)
        if description:
            parts = re.split(r'\n+|(?<=[.!?])\s+',text)
            text = '\n'.join(dict.fromkeys(p.strip() for p in parts if p.strip() and not forbidden.search(p)))
        return text
    title=row['visible'].get('productName','')
    branded=branded_title(title,brand,facts.get('source_brands',[]) + [old_brand])
    if branded!=title:
        row['visible']['productName']=branded
        provenance['visible.productName']=dict(kind='user_rule',value=branded,previous_value=title,refs=[],reason='用户指定：移除已识别品牌，目标店铺品牌置于标题开头')
    for field, source_key in [('shortDescription','description'),('keyFeatures','features')]:
        value = row['visible'].get(field)
        if value != original.get(source_key) or empty(value):
            continue
        cleaned = [clean(v,True) for v in value] if isinstance(value,list) else clean(value,field!='productName')
        if isinstance(cleaned,list):
            cleaned = list(dict.fromkeys(v for v in cleaned if v))
        if cleaned != value:
            row['visible'][field] = cleaned
            provenance['visible.'+field] = dict(kind='user_rule',value=cleaned,refs=['content.copy'],reason='品牌同步与来源文案清理，保留事实')


# 从来源资料提取适合目标字段的文案及引用，再验证其规格类型。
def source_copy(key, schema, facts, brand):
    """Recover missing copy using this SKU only, including a feature-based description."""
    original = facts.get('content.copy') or {}
    old_brand = facts.get('source_brand', '')
    # 拆分并清理来源文案后按顺序去重，再供目标规格作候选。
    def clean(value):
        from .listing_copy_safety import copy_text
        value = copy_text(value)
        if key == 'productName':
            from .listing_title_generation import title_facts
            value = title_facts(value)
        if old_brand and brand:
            # 将来源复制文案中的旧品牌替换为目标品牌原文。
            value = replace_brand(value, [old_brand], brand)
        sentences = re.split(r'\n+|(?<=[.!?])\s+',value)
        return '\n'.join(dict.fromkeys(v.strip() for v in sentences if v.strip() and not re.search(
            r'\b(?:Amazon|ASIN|SKU|UPC|EAN|GTIN|manufacturer|warranty|shipping|delivery|discount|price|reviews)\b',v,re.I)))
    refs = ['content.copy']
    if key == 'productName':
        primary = clean(original.get('title', ''))
        if not primary:
            for ref in ('detail.productName', 'detail.EnName'):
                if isinstance(facts.get(ref), str) and (primary := clean(facts[ref])):
                    refs.append(ref)
                    break
        value = source_title({'title':primary,
                              'subtitle':clean(original.get('subtitle', ''))},
                             brand,facts.get('source_brands',[]) + [old_brand])
    elif key == 'keyFeatures':
        value = list(dict.fromkeys(clean(v) for v in original.get('features', []) if isinstance(v,str)))
        value = [v for v in value if v]
    elif key == 'shortDescription':
        value = clean(original.get('description', ''))
        if not value:
            parts = []  # Features already have their own field; never duplicate them here.
            attrs = facts.get('content.attributes') or facts.get('detail.attributes') or {}
            if isinstance(attrs,dict):
                from .listing_copy_safety import compact_specifications
                specifications = compact_specifications([clean(f'{k}: {v}') for k,v in attrs.items()
                    if isinstance(v,(str,int,float)) and not empty(v)])
                specifications = [v for v in specifications if v]
                if specifications:
                    parts.append('Product Information:\n'+'\n'.join(specifications))
                    refs.append('content.attributes' if 'content.attributes' in facts else 'detail.attributes')
            value = '\n\n'.join(parts)
    else:
        return None, []
    # Never duplicate text to meet minimum lengths, or truncate a word/unit.
    if isinstance(value,str) and len(value) > schema.get('maxLength',len(value)):
        value = value[:schema['maxLength']].rsplit(' ',1)[0].rstrip()
    refs = [ref for ref in refs if fact_reference_exists(facts,ref)]
    return (candidate_value(schema,value), refs) if not empty(value) and refs else (None, [])


# 类目提议必须能在官方类型集合中定位；恢复候选同样受此范围约束。
# 依据官方目录与当前 SKU 证据选择商品类型，歧义或无合法匹配时进入恢复流程。
def choose_type(row, item, facts, types, ai):
    hints = {norm(v) for value in [item.get('category', ''), *item.get('category_hints', [])]
             for v in [value, re.split(r'>+|/|→|\||::', value)[-1]] if v}
    matches = [t for t in types if norm(t['name']) in hints]
    # An already selected type is rechecked too: older mappings may select Outdoor
    # Sofas for a Primary Living Space sofa. Never silently keep that mismatch.
    living = any('primary living space' in h or 'indoor' in h for h in hints)
    outdoor = any('outdoor' in h or 'patio' in h for h in hints)
    # Outdoor types such as Awnings need not contain the literal word Outdoor.
    conflict = living and 'outdoor' in norm(row['product_type']) or outdoor and 'indoor' in norm(row['product_type'])
    if row['product_type'] and not conflict:
        if row['product_type'] in {t['name'] for t in types}:
            return row['product_type'], dict(kind='existing', reason='保留现有有效商品类型', refs=[])
    if len(matches) == 1 and not (living and 'outdoor' in norm(matches[0]['name'])):
        return matches[0]['name'], dict(kind='source', reason='来源类目唯一准确匹配', refs=['category'])
    from .listing_category_selection import ranked_types, recovery_candidates
    if not types:
        raise ListingAIError('当前店铺未返回可用商品类型，请重新获取沃尔玛类目')
    ranked = ranked_types(types, item, facts, row)
    candidates = ranked[:60]
    official_names = {t['name'] for t in types}

    # 只接受能唯一反查到本次官方目录的类型名。
    def official_type(value):
        if not isinstance(value, str) or not value.strip():
            return ''
        if value in official_names:
            return value
        matches = [name for name in official_names if norm(name) == norm(value)]
        return matches[0] if len(matches) == 1 else ''

    # 将当前 SKU、官方候选与尝试次数提交给模型，取得类目建议及理由。
    def request(options, attempt):
        return ai.query('product_type', dict(source_sku=row['source_sku'], facts=facts,
        candidates=options, existing=row['product_type'], rules=RULES, selection_attempt=attempt,
        instructions='Select the official type by the actual product, structure and use. '
                     'Supplier categories are search hints, not Walmart product types. '
                     'Consider synonyms; a door/window rain cover may be described as an awning. '
                     'Return the exact official name, never a supplier category path or translated name.',
        output_contract={'source_sku': row['source_sku'], 'product_type': 'exact official candidate name or empty',
                         'reason': '中文选择理由或冲突原因',
                         'refs': ['existing fact key or nested dotted path, e.g. content.copy.title'],
                         'confidence': 'number 0..1'}))

    proposal = request(candidates, 1)
    if proposal.get('source_sku') != row['source_sku']:
        raise ListingAIError('AI 返回的来源 SKU 与当前商品不一致，未采用类目')
    pt = official_type(proposal.get('product_type'))
    if not pt:
        # A shortlist is a prompt optimization, never the official validity set.
        candidates = recovery_candidates(ranked, facts, row['source_sku'], ai)
        proposal = request(candidates, 2)
        pt = official_type(proposal.get('product_type'))
    refs = proposal.get('refs', [])
    confidence = proposal.get('confidence')
    if proposal.get('source_sku') != row['source_sku']:
        raise ListingAIError('AI 返回的来源 SKU 与当前商品不一致，未采用类目')
    if not pt:
        raise ListingAIError('已扩大官方类目检索并重试，AI 仍未选出当前店铺的有效商品类型；请搜索并选择真实商品类型后重新生成')
    if type(confidence) not in (int,float) or not 0.75 < confidence <= 1:
        raise ListingAIError('AI 类目判断的置信度不足或格式无效，未强行选择')
    if not isinstance(refs,list) or not refs or any(not fact_reference_exists(facts,r) for r in refs):
        raise ListingAIError('AI 类目依据引用不存在或内容为空，未采用结果')
    if not isinstance(proposal.get('reason'),str) or not proposal['reason'].strip():
        raise ListingAIError('AI 未提供类目选择理由，未采用结果')
    if living and 'outdoor' in norm(pt):
        raise ListingAIError('来源明确为室内用途，AI 却选择户外商品类型，未采用结果')
    if outdoor and 'indoor' in norm(pt):
        raise ListingAIError('来源明确为户外用途，AI 却选择室内商品类型，未采用结果')
    return pt, dict(kind='ai_source', reason=proposal['reason'], refs=refs, confidence=confidence)


# 按输入单位与目标单位转换尺寸或重量，不能确认换算时返回空值。
def converted(value, unit, target, weight=False, step=None):
    factors = {'lb': Decimal('1'), 'lbs': Decimal('1'), 'oz': Decimal('.0625'), 'kg': Decimal('2.2046226218'), 'g': Decimal('0.0022046226218')} if weight else {
        'in': Decimal('25.4'), 'cm': Decimal('10'), 'mm': Decimal('1'), 'm': Decimal('1000'), 'ft': Decimal('304.8')}
    if not weight:
        unit, target = length_unit(unit), length_unit(target)
    try:
        n = Decimal(str(value)) * factors[str(unit).strip().lower()] / factors[target]
        if not n.is_finite() or n <= 0:
            return None
        if step:
            precision = Decimal(str(step))
            n = (n / precision).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * precision
        else:
            n = n.quantize(Decimal('.0001'))
        return float(n) if n > 0 else None
    except (InvalidOperation, KeyError, ValueError):
        return None


def inch_value(schema, value):
    """Normalize generated measures only, never relabel dimensions or change non-length units."""
    if isinstance(value, list) and isinstance(schema.get('items'), dict):
        return [inch_value(schema['items'], v) for v in value]
    if not isinstance(value, dict) or 'measure' not in value or not length_unit(value.get('unit')):
        return value
    props = schema.get('properties', {})
    allowed = props.get('unit', {}).get('enum', [])
    inch = next((u for u in allowed if length_unit(u) == 'in'), None)
    if not inch or (value['unit'] == inch and precise_validator(schema).is_valid(value)):
        return value
    measure = props.get('measure', {})
    step = measure.get('multipleOf') or (1 if measure.get('type') == 'integer' else None)
    number = converted(value['measure'], value['unit'], inch, step=step)
    if number is None:
        return value
    result = dict(value, measure=number, unit=inch)
    return result if precise_validator(schema).is_valid(result) else value


# Convert explicit linear dimensions in generated copy, not arbitrary numbers,
# model codes, HTML attributes, area, volume, or a trailing number in a fraction.
_DIMENSION = re.compile(
    r'(?<![\w./,+\-])(?P<values>\d+(?:\.\d+)?[dlwh]?(?:\s*(?:[x×–-]|to)\s*\d+(?:\.\d+)?[dlwh]?){0,2})'
    r'\s*(?P<unit>cm|mm|ft|feet|foot|(?:centi|milli)?met(?:re|er)s?|厘米|毫米|英尺|米)\b(?![²³/]|\s*(?:\^|per\b))', re.I)


def inch_copy(value):
    if isinstance(value, list):
        return [inch_copy(v) for v in value]
    if not isinstance(value, str):
        return value

    def replace(match):
        if re.search(r'(?:\bsq\.?|\bsquare|\bcu\.?|\bcubic|\d\s*[×x/–-])\s*$', match.string[:match.start()], re.I):
            return match[0]
        numbers = re.split(r'(\d+(?:\.\d+)?)', match['values'])
        for i in range(1, len(numbers), 2):
            number = converted(numbers[i], match['unit'], 'in', step='.01')
            if number is None:
                return match[0]
            numbers[i] = f'{number:.2f}'.rstrip('0').rstrip('.')
        return ''.join(numbers) + ' in'

    parts = re.split(r'(<[^>]*>)', value)
    parts[::2] = [_DIMENSION.sub(replace, part) for part in parts[::2]]
    return ''.join(parts)


# 将候选值按字段定义规范化并验证，失败时不给上游一个伪有效值。
def candidate_value(schema, value):
    if value is None:
        return None
    if schema.get('type') == 'array' and isinstance(value, str):
        value = [value]
    if schema.get('enum') and isinstance(value, str):
        matches = [v for v in schema['enum'] if norm(v) == norm(value)]
        value = matches[0] if len(matches) == 1 else value
    value = inch_value(schema, value)
    return value if precise_validator(schema).is_valid(value) else None


def count_per_pack(schema, facts, *, index=None):
    """Only unambiguous units per pack, never number of packages or inventory."""
    from .listing_copy_safety import copy_text
    from .listing_optional_attributes import source_index
    from .listing_variant_rules import adapt, text_value
    counts = set()
    refs = []
    def collect(value, ref, direct=False):
        value = copy_text(text_value(value) or '')
        if not value:
            return
        if re.search(r'\b\d+[\s-]*packs?\s+of\s+\d+|\b\d+\s*[x×]\s*\d+[\s-]*packs?\b', value, re.I):
            counts.add(None)  # Multiple packaging levels need manual confirmation.
            return
        if direct:
            match = re.fullmatch(r'([1-9]\d{0,5})(?:\.0+)?(?:\s*(?:count|pcs?|pieces?|units?|件))?', value, re.I)
            if match:
                counts.add(match[1])
                refs.append(ref)
                return
        for match in re.finditer(
                r'(?<![\w./-])(?:pack\s+of\s+([1-9]\d{0,5})(?![\w./-])|'
                r'([1-9]\d{0,5})[\s-]*pack\b|([1-9]\d{0,5})\s*件装)', value, re.I):
            counts.add(next(v for v in match.groups() if v))
            refs.append(ref)

    if index is None:
        index = source_index(facts)
    for field in ('countperpack', 'unitsperpack', 'itemsperpack', '每包数量', '每包件数', 'size'):
        for raw, ref in index.get(field, ()):
            collect(raw, ref, field != 'size')
    original = facts.get('content.copy')
    if isinstance(original, dict):
        for key in ('title', 'subtitle'):
            collect(original.get(key), 'content.copy.' + key)
    if None in counts or len(counts) != 1:
        return None, []
    value = adapt(counts.pop(), schema)
    return (value, list(dict.fromkeys(refs))) if value is not None else (None, [])


# 为规格字段查找确定性的来源映射，返回字段值和对应的证据引用。
def mapped_value(key, schema, facts):
    if key in ('countPerPack', 'count_per_pack'):
        return count_per_pack(schema, facts)
    if key in ACTUAL_MEASUREMENTS:
        return actual_measurement(key, schema, facts)
    aliases = {
        'color': ['detail.mainColor'], 'material': ['detail.mainMaterial'],
        'manufacturerPartNumber': ['detail.mpn'],
        'country_of_origin_substantial_transformation': ['detail.placeOfOrigin'],
        'countryOfOriginSubstantialTransformation': ['detail.placeOfOrigin'],
    }
    for ref in aliases.get(key, []):
        if key == 'color':
            from .listing_variant_rules import color_value
            v = color_value(facts.get(ref), schema)
        else:
            v = candidate_value(schema, facts.get(ref))
        if v is not None:
            return v, [ref]
    attrs = facts.get('content.attributes') or facts.get('detail.attributes') or {}
    from .listing_variants import source_value
    v = source_value({'attributes': attrs, 'copy': facts.get('content.copy') or {}}, key, schema)
    if v is not None:
        if key == 'color' and source_value({'attributes':attrs}, key, schema) is None:
            return v, ['content.copy']
        return inch_value(schema, v), ['content.attributes' if 'content.attributes' in facts else 'detail.attributes']
    return None, []


DEFAULT_WEIGHT_LB = 22
WEIGHT_FIELDS = ('ShippingWeight', 'assembledProductWeight', 'productWeight', 'itemWeight')
PARENT_DIMENSIONS = ('assembledProductLength', 'assembledProductWidth', 'assembledProductHeight')
ACTUAL_MEASUREMENTS = {
    **dict.fromkeys(WEIGHT_FIELDS, 'assembledWeight'),
    'assembledProductLength': 'assembledLength', 'assembledProductDepth': 'assembledLength',
    'assembledProductWidth': 'assembledWidth', 'assembledProductHeight': 'assembledHeight',
}


def actual_measurement(key, schema, facts):
    from .listing_source_attributes import dimension_sources, physical_measurement, weight_sources
    weight = ACTUAL_MEASUREMENTS[key] == 'assembledWeight'
    target = 'lb' if weight else 'in'
    measurement = 'assembledProductWeight' if weight else key
    obj = schema.get('type') == 'object'
    shape = schema.get('properties', {}).get('measure', {}) if obj else schema
    allowed = schema.get('properties', {}).get('unit', {}).get('enum') if obj else None
    unit_label = target if not allowed else next(
        (unit for unit in allowed if (unit if weight else length_unit(unit)) == target), None)
    if unit_label is None and not weight:
        unit_label = next((unit for unit in allowed if length_unit(unit)), None)
        target = length_unit(unit_label)
    if unit_label is None:
        return None, []
    step = shape.get('multipleOf') or (1 if shape.get('type') == 'integer' and not weight else None)

    def validated(amount):
        return candidate_value(schema, {'measure': amount, 'unit': unit_label} if obj else amount)

    field = 'detail.' + ACTUAL_MEASUREMENTS[key]
    unit = 'detail.assembledWeightUnit' if weight else 'detail.assembledLengthUnit'
    amount = converted(facts.get(field), facts.get(unit), target, weight, step)
    if not weight and amount is not None and (value := validated(amount)) is not None:
        return value, [field, unit]
    if weight:
        sources = weight_sources(facts)
    else:
        sources = dimension_sources(facts, key)
    for ref, attrs in sources:
        measured = physical_measurement(attrs, measurement, [target], step=step)
        if measured and (value := validated(measured['measure'])) is not None:
            return value, [ref]
    if weight and amount is not None and (value := validated(amount)) is not None:
        return value, [field, unit]
    return None, []


def shared_actual_weight(spec, facts):
    """Round once to an increment accepted by all supported weight fields."""
    steps = []
    for section in ('orderable', 'visible'):
        props = spec[section].get('properties', {})
        for key in WEIGHT_FIELDS:
            if key not in props:
                continue
            shape = props[key]
            if shape.get('type') == 'object':
                shape = shape.get('properties', {}).get('measure', {})
            if shape.get('type') == 'integer':
                steps.append(Fraction(1))
            if shape.get('multipleOf'):
                steps.append(Fraction(str(shape['multipleOf'])))
    common = {'type': 'number'}
    if steps:
        numerator = lcm(*(v.numerator for v in steps))
        denominator = gcd(*(v.denominator for v in steps))
        common['multipleOf'] = float(Fraction(numerator, denominator))
    return actual_measurement('ShippingWeight', common, facts)


def parent_dimension_sources(source, item, rows):
    """Snapshot this listing's body before parallel generation. Keep it out of child AI facts."""
    from .listing_source_attributes import attributes
    children = source.get('variants') or []
    if not children or source.get('source') in ('GigaB2B', 'GigaB2B_CA', 'Saleyee'):
        return ()
    asin = item.get('asin') or source.get('asin')
    root_sku = item.get('sku') or source.get('sku')
    identity, value = ('asin', asin) if asin else ('sku', root_sku)
    roots = [v for v in children if value and v.get(identity) == value]
    records = [('listing', source)]
    if len(roots) == 1:
        records.append(('root', roots[0]))
    sources = []
    for label, record in records:
        attrs = attributes({'attributes': record.get('fields') or {},
                            'source_facts': {'raw_attributes': attributes(record)}})
        sources.append((label, None, {'content.attributes': attrs, 'content.copy': record.get('copy')}))
    # The Walmart primary can itself be the child missing data. Never pick an arbitrary sibling.
    family = [row for row in rows if row['listing_id'] == item['listing_id']]
    root_id = roots[0].get('sku') if len(roots) == 1 else None
    root = [row for row in family if root_id and row['source_sku'] == root_id]
    primary = [row for row in family if row['visible'].get('isPrimaryVariant') == 'Yes']
    drafts = {group[0]['platform_sku']: group[0] for group in (root, primary) if len(group) == 1}
    for sku, main in drafts.items():
        # Read the identified primary's actual data even before its draft has been filled.
        variants = [v for v in item.get('variants', []) if v.get('platform_sku') == sku
                    and v.get('sku') == main['source_sku']]
        if len(variants) == 1:
            variant = variants[0]
            content = variant.get('content') or {}
            sources.append(('primary.' + sku, sku, {'content.attributes': attributes(content),
                                                   'content.copy': content.get('copy')}))
            matches = [v for v in children if v.get('sku') == main['source_sku']]
            if len(matches) == 1 and (not variant.get('asin') or variant['asin'] == matches[0].get('asin')):
                sources.append(('primary_source.' + sku, sku, {'content.attributes': attributes(matches[0]),
                                                               'content.copy': matches[0].get('copy')}))
        dimensions = {k: main['visible'][k] for k in (*PARENT_DIMENSIONS, 'itemLength', 'itemWidth', 'itemHeight',
                                                      'productLength', 'productWidth', 'productHeight')
                      if k in main['visible']}
        if dimensions:
            sources.append(('draft.' + sku, sku, {'content.attributes': dimensions}))
    return sources


def parent_dimension(row, key, shape, sources):
    for label, sku, data in sources:
        if sku == row.get('platform_sku') and sku is not None:
            continue
        attrs = data.get('content.attributes') or {}
        stored = attrs.get(key)
        if isinstance(stored, dict):
            # Reuse the same schema precision and unit conversion as the child's own dimensions.
            data = {**data, 'detail.' + ACTUAL_MEASUREMENTS[key]: stored.get('measure', stored.get('value')),
                    'detail.assembledLengthUnit': stored.get('unit')}
        value, refs = actual_measurement(key, shape, data)
        if value is not None:
            ref = key if refs[0].startswith('detail.') else refs[0]
            return value, [label + '.' + ref]
    return None, []


def apply_actual_measurements(row, spec, facts, provenance, *, parent_sources=()):
    """Use SKU measurements first; only missing assembled L/W/H may use the product body."""
    from .listing_source_attributes import blank_dimension
    changes = []
    weight = None
    for section in ('orderable', 'visible'):
        props = spec[section].get('properties', {})
        for key in ACTUAL_MEASUREMENTS.keys() & props.keys():
            path = section + '.' + key
            before = row[section].get(key)
            prior = provenance.get(path, {})
            blank_weight = key in WEIGHT_FIELDS and empty(before.get('measure') if isinstance(before, dict) else before)
            refill = key in PARENT_DIMENSIONS and blank_dimension(before)
            if not refill and ((not blank_weight and (prior.get('manual_locked') or prior.get('kind') == 'manual'))
                               or key in row.get('variant_reviewed_fields', [])):
                continue
            shape = props[key]
            inherited = False
            defaulted = False
            if key in WEIGHT_FIELDS:
                if weight is None:
                    weight = shared_actual_weight(spec, facts)
                amount, refs = weight
                if amount is None:
                    amount = DEFAULT_WEIGHT_LB
                    defaulted = True
                value = {'measure': amount, 'unit': 'lb'} if shape.get('type') == 'object' else amount
                after = candidate_value(shape, value)
                if after is None:
                    defaulted = False
                    refs = []
            else:
                after, refs = actual_measurement(key, shape, facts)
                if after is None and refill:
                    axis = key.removeprefix('assembledProduct')
                    for field in ('item' + axis, 'product' + axis):
                        if field not in row['visible'] or provenance.get('visible.' + field, {}).get('kind') == 'estimate':
                            continue
                        after, _ = actual_measurement(key, shape, {'content.attributes': {field: row['visible'][field]}})
                        if after is not None:
                            refs = ['visible.' + field]
                            break
                if after is None and before is not None and prior.get('kind') not in ('estimate', 'user_rule'):
                    # Missing source data must not erase a valid saved dimension.
                    current = candidate_value(shape, before)
                    amount = current.get('measure') if isinstance(current, dict) else current
                    if isinstance(amount, (int, float)) and not isinstance(amount, bool) and amount > 0:
                        continue
                if after is None and section == 'visible' and key in PARENT_DIMENSIONS:
                    after, refs = parent_dimension(row, key, shape, parent_sources)
                    inherited = after is not None
            if defaulted:
                provenance[path] = dict(kind='user_rule', value=after, previous_value=before, refs=[],
                    reason=f'本 SKU 缺少实际商品重量，按运营默认值填写 {DEFAULT_WEIGHT_LB} lb，非实测')
            if before == after:
                if key in WEIGHT_FIELDS and refs and prior.get('kind') == 'user_rule':
                    provenance[path] = dict(kind='source', value=after, refs=refs, reason='按本 SKU 的实物规格换算')
                continue
            if after is None:
                row[section].pop(key, None)
            else:
                row[section][key] = after
            if not defaulted:
                provenance[path] = dict(kind='family' if inherited else 'source' if refs else 'missing_actual_measurement',
                    value=after, previous_value=before, refs=refs,
                    reason='本 SKU 缺少该尺寸，沿用同一商品的主体尺寸' if inherited else
                           '按本 SKU 的实物规格换算' if refs else '缺少本 SKU 的实物规格，清除未经核实的自动值')
            changes.append(dict(path=path, before=before, after=after))
    return changes


def fill_discovery_attributes(row, definition, facts, provenance, *, section='visible', index=None):
    """Select only supported empty fields with unambiguous evidence for this SKU."""
    from .listing_copy_safety import unsafe_copy
    from .listing_optional_attributes import descriptive_field, optional_value, source_index
    from .listing_variant_rules import color_value
    from .listing_variants import token, value_key
    if index is None:
        index = source_index(facts)
    values = row[section]
    props = definition.get('properties', {})
    required = required_keys(definition, values)
    reviewed = row.get('variant_reviewed_fields') or []
    brands = facts.get('source_brands') or []
    def refuse(uri):
        raise NoSuchResource(ref=uri)

    def violations(data):
        return {(tuple(e.path), tuple(e.schema_path), e.message) for e in validator.iter_errors(data)}

    validator = baseline = None
    for key, shape in props.items():
        path = section + '.' + key
        evidence = provenance.get(path, {})
        if (key in required or key in reviewed or not empty(values.get(key))
                or key in PROTECTED or key in ACTUAL_MEASUREMENTS or key in CONTENT_FIELDS or key == 'longDescription'
                or evidence.get('manual_locked') or evidence.get('kind') == 'manual'
                or not isinstance(shape, dict) or not descriptive_field(section, key, shape)):
            continue
        try:
            if token(key) == 'countperpack':
                value, refs = count_per_pack(shape, facts, index=index)
            elif has_default(key, shape):
                continue
            elif key == 'colorCategory':
                if 'color' in reviewed or provenance.get('visible.color', {}).get('manual_locked'):
                    continue
                color, refs = mapped_value('color', {'type':'string'}, facts)
                if color is not None and not empty(values.get('color')) and color_value(color, props.get('color', {})) != values['color']:
                    continue
                value = color_value(color, shape)
                if index.get('colorcategory'):
                    explicit, evidence_refs = optional_value(key, shape, index, brands)
                    if value is None and not empty(values.get('color')):
                        value = color_value(values['color'], shape)
                    if value is not None and value_key(explicit) != value_key(value):
                        continue
                    value, refs = explicit, evidence_refs
            elif key == 'size':
                value, refs = mapped_value(key, shape, facts)
                if value is None:
                    value, refs = optional_value(key, shape, index, brands)
            else:
                value, refs = optional_value(key, shape, index, brands)
            if (empty(value) or not refs or unsafe_copy(value)
                    or any(norm(v) in {'unknown','n/a','none','null','not specified','未知','未采集'}
                           for v in (value if isinstance(value, list) else [value]))):
                continue
            # A valid scalar can still activate a dependent field or violate an exclusion.
            if baseline is None:
                validator = precise_validator(definition, registry=Registry(retrieve=refuse))
                baseline = violations(values)
            remaining = violations({**values, key: value})
        except Unresolvable:
            # Never guess what an unresolved type reference allows.
            continue
        if remaining - baseline:
            continue
        baseline = remaining
        values[key] = value
        provenance[path] = dict(kind='source', value=value, refs=refs,
                                reason='本 SKU 来源明确，按当前类目规格补齐选填属性')


# 除字段值外还维护其来源，后续修复可以据此判断哪些字段允许调整。
# 逐轮填充当前 SKU 的规格字段，记录采用的来源、估算及遗留问题。
def fill_row(row, schema, facts, ai, provenance, *, family_tax=None, title_rewrite=None, parent_sources=()):
    reviewed_original = copy.deepcopy(row)
    row = copy.deepcopy(row)
    if (isinstance(row['visible'].get('color'), str) and '*' in row['visible']['color']
            and not row.get('variant_manual') and 'color' not in row.get('variant_reviewed_fields', [])):
        color_shape = sections(schema, row['product_type'])['visible'].get('properties', {}).get('color', {})
        base_color, refs = mapped_value('color', color_shape, facts) if color_shape else (None, [])
        if base_color is not None:
            row['visible']['color'] = base_color
            provenance['visible.color'] = dict(kind='source', value=base_color,
                previous_value=reviewed_original['visible']['color'], refs=refs,
                reason='修复旧草稿：恢复本 SKU 的原始颜色，变体规格另存，不混入商品属性')
    compose_description = (empty(row['visible'].get('shortDescription'))
        and empty((facts.get('content.copy') or {}).get('description'))
        and empty(facts.get('detail.description')))
    spec = sections(schema, row['product_type'])
    from .listing_title_generation import TitleRewrite, title_dimensions
    title_rewrite = title_rewrite or TitleRewrite(row, facts, provenance)
    title_rewrite.set_limits(spec['visible'].get('properties', {}).get('productName', {}))
    from .listing_copy_generation import copy_origins, fill_missing_copy
    source_fields = copy_origins(row, facts, provenance, title_rewrite)
    # Only revisit an automatic measurement whose saved evidence still matches.
    for section in ('visible', 'orderable'):
        for key, value in row[section].items():
            prior = provenance.get(section + '.' + key, {})
            if (key in ACTUAL_MEASUREMENTS or prior.get('kind') not in ('source', 'estimate', 'ai_source', 'visual_inference')
                    or prior.get('manual_locked') or prior.get('value') != value
                    or key in row.get('variant_reviewed_fields', [])):
                continue
            normalized = inch_value(spec[section].get('properties', {}).get(key, {}), value)
            if normalized != value:
                row[section][key] = normalized
                prior.update(previous_value=value, value=normalized, reason=prior.get('reason', '') + '；按类目精度换算为英寸')
    brands = title_rewrite.brands
    facts = dict(facts, source_brands=brands)
    copy_data = facts.get('content.copy') or {}
    subtitle = plain(copy_data.get('subtitle', '')).strip()
    current_title = row['visible'].get('productName', '')
    source_only_title = branded_title(plain(copy_data.get('title', '')), row['visible'].get('brand', ''), brands)
    if (title_rewrite.source and subtitle and source_only_title and norm(current_title) == norm(source_only_title)
            and subtitle.casefold() not in current_title.casefold()):
        combined = source_title(copy_data, row['visible'].get('brand', ''), brands)
        if combined != current_title:
            row['visible']['productName'] = combined
            provenance['visible.productName'] = dict(kind='source', value=combined,
                previous_value=current_title, refs=['content.copy.title', 'content.copy.subtitle'],
                reason='将同一亚马逊商品页的主标题和副标题合并，按目标品牌及 199 字符限制整理')
    from .listing_schema_cleanup import cleanup
    provenance.update(cleanup(row, schema))
    # Remove empty placeholders after archiving unsupported fields above.
    for section in ('visible','orderable'):
        for key,value in list(row[section].items()):
            if key not in PROTECTED and empty(value):
                del row[section][key]
    prepare_copy(row,facts,provenance)
    problems = enforce_origin(row,spec,provenance)
    from .canada_tax_codes import fill_tax_code
    tax_filler = family_tax.fill if family_tax else fill_tax_code
    problems.extend(tax_filler(row, schema, facts, ai, provenance))
    from .listing_part_number import part_number_field, fill_part_number
    for section in ('visible', 'orderable'):
        for key, shape in spec[section].get('properties', {}).items():
            if not part_number_field(key, shape) or not empty(row[section].get(key)):
                continue
            path = section + '.' + key
            try:
                value, evidence = fill_part_number(row, shape, facts, ai)
                row[section][key] = value
                provenance[path] = evidence
            except ListingAIError as exc:
                problems.append(dict(path=path, message=str(exc)))
    from .listing_optional_attributes import source_index, enrich_attributes, manufacturer_field, fill_manufacturer
    fill_manufacturer(row, spec, brands, provenance)
    index = source_index(facts)
    enrich_attributes(row, spec, facts, ai, provenance, index)
    apply_actual_measurements(row, spec, facts, provenance, parent_sources=parent_sources)
    attempted = set()
    for turn in range(3):
        prior = {s: dict(row[s]) for s in ('visible', 'orderable')}
        missing = {}
        for section in ('visible','orderable'):
            props = spec[section].get('properties', {})
            needed = required_keys(spec[section], row[section])
            needed |= {k for k,s in props.items() if has_default(k,s)}
            if section == 'visible':
                needed |= {'productName','brand','shortDescription','keyFeatures','mainImageUrl','color'}
                axes = row['visible'].get('variantAttributeNames') or []
                if isinstance(axes, list):
                    needed |= {k for k in axes if isinstance(k, str)}
            for key in sorted(needed):
                if '_ca' in schema and key == 'productTaxCode':
                    continue  # Dedicated matrix classifier, never free-form tax-code estimation.
                if key in PROTECTED or key not in props or fixed_origin(key,props[key]):
                    continue
                if key in ACTUAL_MEASUREMENTS:
                    field = section + '.' + key
                    if empty(row[section].get(key)) and not any(p['path'] == field for p in problems):
                        problems.append(dict(path=field, message='缺少本 SKU 的实际商品重量或尺寸，不做估算'))
                    continue
                if part_number_field(key, props[key]):
                    continue  # Dedicated user rule above; never treat as generic identifier estimation.
                field = section + '.' + key
                current = row[section].get(key)
                if manufacturer_field(key, props[key]):
                    if empty(current):
                        problems.append(dict(path=field, message='制造商缺少符合规格的无品牌商品关键词，请核对商品类型'))
                    continue
                if (key in row.get('variant_reviewed_fields', []) or provenance.get(field, {}).get('manual_locked')
                        or provenance.get(field, {}).get('kind') == 'manual'):
                    continue
                if not empty(current) and key != 'netContent':
                    continue
                v, refs = mapped_value(key, props[key], facts) if empty(current) else (None, [])
                kind = 'source'
                reason = '来源映射／确定单位换算'
                if section == 'visible' and key == 'color' and v is None:
                    continue
                if v is None and section == 'visible':
                    v,refs = source_copy(key,props[key],facts,row['visible'].get('brand',''))
                if v is None:
                    v, reason = skill_default(key,props[key],current,facts)
                    refs, kind = [], 'user_rule'
                visual=visual_bed_size(key,props[key],facts) if v is None else None
                if visual:
                    v,refs,kind,reason=visual['value'],visual['refs'],visual['kind'],visual['reason']
                if v is not None:
                    if v != current:
                        row[section][key] = v
                        provenance[field] = dict(kind=kind, refs=refs, value=v, reason=reason)
                        if visual:
                            provenance[field].update(visual)
                else:
                    if not empty(current):
                        continue
                    if section == 'visible' and key in ('shortDescription', 'longDescription', 'keyFeatures', 'brand', 'productName'):
                        # Copywriting has its own source-backed contract, not confidence-ranked attributes.
                        continue
                    if BLOCKED.search(key):
                        problems.append(dict(path=field,message='缺少该字段的明确来源或证明，不能估算'))
                    else:
                        missing[field] = props[key]
        # Later passes handle newly activated conditional fields. Do not ask the
        # same model the same unresolved question three times in a single run.
        missing = {path: definition for path,definition in missing.items() if path not in attempted}
        if not missing:
            if any(required_keys(spec[s], row[s]) - required_keys(spec[s], prior[s])
                   for s in ('visible', 'orderable')):
                continue
            break
        attempted.update(missing)
        try:
            proposal = title_rewrite.query(ai, 'required_attributes', dict(source_sku=row['source_sku'],
                product_type=row['product_type'], brand=row['visible'].get('brand'), facts=facts,
                fields=missing, existing=row, rules=RULES,
                selection_policy='For every listed ordinary attribute, rank plausible valid values and fill the highest-confidence one. '
                    'Low confidence or lack of exact evidence is not a reason to omit an ordinary attribute. '
                    'Return estimates with honest uncertainty; never fabricate source facts. Prefer image evidence for bedSize.',
                output_contract={'source_sku':row['source_sku'], 'actions':[
                    {'field':'visible.field or orderable.field', 'value':'schema value','kind':'source or estimate',
                     'refs':['existing fact key or nested dotted path, e.g. content.copy.features.0'],
                     'reason':'中文依据和不确定性', 'confidence':'number 0..1',
                     'candidates':[{'value':'plausible schema value','kind':'source or estimate',
                         'refs':['real fact path, or empty for contextual estimate'],
                         'reason':'中文依据和不确定性','confidence':'actual number 0..1; rank plausible alternatives'}]}],
                     'missing':[{'field':'path','reason':'中文缺失原因'}]}))
            if proposal.get('source_sku') != row['source_sku'] or not isinstance(proposal.get('actions'), list):
                raise ListingAIError('AI 返回的商品 SKU 或属性计划不匹配')
            seen = set()
            accepted = []
            for action in proposal['actions']:
                field = action.get('field') if isinstance(action, dict) else None
                if field not in missing or field in seen:
                    raise ListingAIError('AI 返回未知或重复属性，未采用该轮结果')
                seen.add(field)
                section, key = field.split('.', 1)
                action=ranked_action(action,missing[field],facts)
                value = candidate_value(missing[field], action.get('value'))
                refs = action.get('refs', [])
                confidence = action.get('confidence')
                kind = action.get('kind')
                if (value is None or type(confidence) not in (int,float) or not 0 < confidence <= 1
                        or not isinstance(action.get('reason'), str) or not action['reason'].strip()
                        or kind not in ('source','estimate') or not isinstance(refs, list)
                        or any(not fact_reference_exists(facts,r) for r in refs)
                        or kind == 'source' and (confidence <= .75 or not refs)
                        or kind == 'source' and any(r.startswith('visual_evidence') for r in refs)
                        or kind == 'estimate' and BLOCKED.search(key)):
                    problems.append(dict(path=field, message='AI 属性值、证据或估算权限未通过校验'))
                    continue
                accepted.append((section,key,value,action))
            for section,key,value,action in accepted:
                error = semantic_patch_error(section+'.'+key,value,facts,row[section].get(key),estimated=action['kind']=='estimate')
                if error:
                    problems.append(dict(path=section+'.'+key,message=error))
                    continue
                row[section][key] = value
                evidence = dict(action, value=value)
                if value != action.get('value'):
                    evidence['proposed_value'] = action.get('value')
                if action['kind']=='estimate':
                    evidence['selection_policy']='user_authorized_highest_confidence'
                if action['kind']=='estimate' and any(r.startswith('visual_evidence') for r in action.get('refs',[])):
                    evidence['kind']='visual_inference'
                provenance[section+'.'+key] = evidence
            for issue in proposal.get('missing', []):
                if isinstance(issue, dict) and issue.get('field') in missing and isinstance(issue.get('reason'), str):
                    problems.append(dict(path=issue['field'], message=issue['reason'][:400]))
        except ListingAIError as exc:
            problems.extend(dict(path=path, message=str(exc)) for path in missing)
            break
    # The explicit brand-prefix rule also covers titles filled by this pass.
    prepare_copy(row,facts,provenance)
    from .listing_content import normalize, source_specifications, split_single_feature
    before_content=copy.deepcopy(row['visible'])
    if 'shortDescription' in source_fields or empty(row['visible'].get('shortDescription')):
        source_specifications(row['visible'],facts)
    normalize(row['visible'])
    before_features = copy.deepcopy(row['visible'].get('keyFeatures'))
    features_split = split_single_feature(row['visible'], spec['visible'].get('properties', {}).get('keyFeatures', {}))
    for field in ('shortDescription','longDescription','keyFeatures','mainImageUrl','productSecondaryImageURL'):
        if row['visible'].get(field)!=before_content.get(field):
            provenance['visible.'+field]=dict(kind='user_rule',value=row['visible'].get(field),previous_value=before_content.get(field),
                refs=[r for r in ('content.copy','detail.description','content.attributes','detail.attributes') if r in facts] if field=='shortDescription' else [],
                reason='用户规则：从同 SKU 来源整理参数并整体覆盖描述，不追加旧编号；描述与卖点去重，默认优选8张图，手动选择数量不限')
    if features_split:
        provenance['visible.keyFeatures'] = dict(kind='user_rule', value=row['visible']['keyFeatures'],
            previous_value=before_features, refs=[r for r in ('content.copy.features',) if fact_reference_exists(facts,r)],
            reason='user_authorized_rule：按原 Skill 将单条长卖点按完整句子、独立分句拆分；遵守当前类目条数与字符限制，保留事实及顺序，不复制凑数')
    copy_problems = fill_missing_copy(row,spec['visible'].get('properties',{}),facts,ai,provenance,RULES,
                                      require_long='longDescription' in required_keys(spec['visible'], row['visible']),
                                      compose_description=compose_description, title_rewrite=title_rewrite,
                                      source_fields=source_fields)
    title_rewrite.apply(ai, row['visible'], spec['visible'].get('properties', {}).get('productName', {}), provenance)
    for field in ('productName', 'shortDescription', 'longDescription', 'keyFeatures'):
        record = provenance.get('visible.' + field, {})
        value = row['visible'].get(field)
        if (record.get('manual_locked') or record.get('kind') == 'manual' or not value
                or (record.get('kind') != 'ai_composed' and reviewed_original['visible'].get(field) == value)):
            continue
        updated = title_dimensions(value) if field == 'productName' else inch_copy(value)
        shape = spec['visible'].get('properties', {}).get(field)
        if updated != value and shape and precise_validator(shape).is_valid(updated):
            row['visible'][field] = updated
            provenance['visible.' + field] = {**record, 'value': updated, 'unit_policy': 'in'}
    # A later conditional pass may have filled a previously missing field.
    problems = [p for p in problems if '原产国固定规则' in p['message'] or not p['path'] or
                empty(row.get(p['path'].split('.')[0], {}).get(p['path'].split('.')[-1]))]
    from .listing_variants import preserve_manual
    preserve_manual(row,reviewed_original)
    from .listing_optional_attributes import fill_copy_material
    fill_copy_material(row, spec['visible'], facts, provenance, index)
    for section in ('visible', 'orderable'):
        fill_discovery_attributes(row, spec[section], facts, provenance, section=section, index=index)
    from .listing_variant_rules import separate_shape_size
    shape_record = provenance.get('visible.shape', {})
    before_shape = row['visible'].get('shape')
    if ('shape' not in row.get('variant_reviewed_fields', []) and not shape_record.get('manual_locked')
            and shape_record.get('kind') != 'manual'
            and separate_shape_size(row['visible'], spec['visible'].get('properties', {}))):
        provenance['visible.shape'] = dict(kind='user_rule', value=row['visible']['shape'],
            previous_value=before_shape, refs=shape_record.get('refs', []), reason='移除与本 SKU 的 Size 重复的形状后缀')
    for key in row.get('variant_reviewed_fields',[]):
        provenance['visible.'+key]=dict(kind='manual',value=row['visible'].get(key),refs=[],reason='保留人工复验的变体参数')
    # A legacy reviewed field can restore the source manufacturer during the merge.
    if reviewed_original.get('variant_manual'):
        fill_manufacturer(row, spec, brands, provenance)
    # Run after every AI/source-copy step so later prose generation cannot reintroduce a brand.
    before_brand=copy.deepcopy(row['visible'])
    normalize_copy_brand(row['visible'],row['visible'].get('brand',''),brands)
    for field in COPY_FIELDS:
        if row['visible'].get(field)!=before_brand.get(field):
            provenance['visible.'+field]=dict(kind='user_rule',value=row['visible'].get(field),
                previous_value=before_brand.get(field),refs=[],reason='强制品牌一致性：移除来源品牌残留，统一目标店铺品牌')
    problems.extend(brand_errors(row['visible'],row['visible'].get('brand',''),brands))
    return row, problems + copy_problems


# 对生成后的实际行执行最终规格及业务校验，返回可定位的错误列表。
def validate_generated(row, schema, version, origin):
    errors = [dict(path='identification', message=m) for m in identifier_errors(row['identification'])]
    from .canada_tax_codes import errors as tax_errors
    errors.extend(tax_errors(row, schema))
    if row['identification']['mode'] == 'exemption':
        errors.append(dict(path='identification',message='豁免仍需在正式校验时核对该店铺的批准记录'))
    if not row['fulfillment_center_id']:
        errors.append(dict(path='fulfillment_center_id', message='没有唯一可用的店铺发货仓，请设置店铺默认仓'))
    try:
        entry, validation_schema = feed_item(row, schema, version, origin, stock=row.get('target_stock') if row.get('target_stock') is not None else 10)
        errors.extend(schema_errors(validation_schema, entry, version))
    except (ValueError, KeyError, TypeError) as exc:
        errors.append(dict(path='', message='资料结构不完整，请查看缺失字段'))
    return errors

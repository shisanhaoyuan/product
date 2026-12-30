"""Targeted, source-backed rewrites of duplicate Walmart titles and feature groups."""
import copy
import re

from .listing_ai_client import ListingAIError
from .listing_content import FORBIDDEN, copy_policy
from .listing_copy_generation import copy_errors, measurements, supported_measurements
from .listing_copy_registry import FIELDS, POLICY, THRESHOLD, conflicts, normalize, title_similarity
from .listing_copy_safety import PROMOTION, copy_text, unsafe_copy
from .listing_generation import inch_copy
from .listing_title_generation import (COLORS, CONNECTORS, PACK_OF, STYLE, alternatives, keeps_product,
                                       keeps_variant, measurements as title_measures, required_title_tokens,
                                       title_dimensions, title_facts, title_limit, title_noise, tokens,
                                       unchanged_title)
from .listing_titles import branded_title, replace_brand, title_body
from .listing_variant_rules import name, text_value
from .walmart_listing_schema import precise_validator, sections


TITLE_REFS = ('content.copy.title', 'detail.productName', 'detail.EnName', 'content.copy.subtitle')


def source_lines(facts, brands, codes):
    """Only send SKU-local evidence. Give the model leaf IDs rather than whole record refs."""
    lines = {}

    def add(ref, value):
        if isinstance(value, list):
            for n, part in enumerate(value[:50]):
                add(f'{ref}.{n}', part)
            return
        value = copy_text(text_value(value))
        if ref in TITLE_REFS:
            value = title_facts(value)
        if value and not PROMOTION.search(value) and not FORBIDDEN.search(value):
            clean = title_body(value, brands)
            for code in codes:
                # Do not strip pure numeric SKU values from legitimate measurements.
                if code and not code.isdigit():
                    clean = re.sub(r'(?<!\w)' + re.escape(code) + r'(?!\w)', '', clean, flags=re.I)
            clean = clean.strip()[:1500]
            if clean:
                lines[ref] = clean

    for key, value in (facts.get('content.copy') or {}).items():
        if key in ('title', 'subtitle', 'description', 'features'):
            add('content.copy.' + key, value)
    for root in ('content.attributes', 'detail.attributes'):
        attrs = facts.get(root)
        if isinstance(attrs, dict):
            for label, value in attrs.items():
                if name(label) not in ('brand', 'brandname', '品牌', '品牌名称') and not (
                        FORBIDDEN.search(label) or unsafe_copy(label)):
                    add(root + '.' + label, value)
    for field in ('productName', 'description', 'characteristics', 'mainColor', 'mainMaterial', 'EnName'):
        add('detail.' + field, facts.get('detail.' + field))
    title = next((lines[k] for k in TITLE_REFS if k in lines), '')
    for ref, line in lines.items():
        if ref in TITLE_REFS:
            lines[ref] = title_dimensions(line, title)
        elif ref.startswith(('content.attributes.', 'detail.attributes.')) and name(ref.split('.')[2]) == 'size':
            lines[ref] = title_dimensions(line, title + ' ' + lines.get('content.copy.subtitle', ''))
        else:
            lines[ref] = inch_copy(line)
    return lines


def phrases(visible, lines):
    """Report only verbatim, evidenced phrases actually present in the finished bullets."""
    source = [line.casefold() for line in lines.values()]
    title = normalize(visible.get('productName'))
    found = []
    for point in visible.get('keyFeatures') or []:
        words = list(re.finditer(r"[A-Za-z0-9]+(?:[-.'][a-zA-Z0-9]+)*", point))
        for width in (5, 4, 3):
            for start in range(len(words)-width+1):
                phrase = point[words[start].start():words[start+width-1].end()]
                if (any(phrase.casefold() in line for line in source) and normalize(phrase) not in title
                        and not any(normalize(phrase) in normalize(v) for v in found)
                        and len(tokens(phrase) - CONNECTORS) >= 2):
                    found.append(phrase)
                    if len(found) == 8:
                        return found
                    break
    return found


def checked_text(action, lines, brands, *, title=False):
    refs = action.get('refs') if isinstance(action, dict) else None
    if not isinstance(refs, list) or not refs or any(not isinstance(r, str) or r not in lines for r in refs):
        raise ListingAIError('每条文案都必须引用本 SKU 的有效来源编号')
    raw = action.get('text')
    if (not isinstance(raw, str) or not raw.strip() or unsafe_copy(raw) or FORBIDDEN.search(raw)
            or PROMOTION.search(raw) or re.search(r'[<>{}$™®\r\n]|&#?\w+;|\bB0[A-Z0-9]{8}\b', raw, re.I)):
        raise ListingAIError('文案含无效文字、编码或营销内容')
    value = ' '.join(raw.split())
    if title:
        value = title_dimensions(title_body(value, brands))
        if not value or title_noise(value):
            raise ListingAIError('标题只填写单行商品名称')
    else:
        value = inch_copy(value)
        if replace_brand(value, brands, '') != value:
            raise ListingAIError('请返回无品牌正文，品牌由系统添加')
    evidence = {r: lines[r] for r in refs}
    words = tokens(value)
    support = tokens(' '.join(evidence.values()))
    measured = PACK_OF.sub(r'\1 pack', value) if title else value
    measured_evidence = {k: PACK_OF.sub(r'\1 pack', v) for k, v in evidence.items()} if title else evidence
    supported = supported_measurements(measured_evidence)
    if title:
        support.update(alternatives(support).values())
        if any(unit == 'in' for _, unit in supported):
            support.update(('inch', 'inches'))
    if (not any(w.isalpha() for w in (words & support) - CONNECTORS)
            or any(w[0].isdigit() and w not in support for w in words)
            or set(measurements(measured)) - supported
            or (words & COLORS) - support):
        raise ListingAIError('文案中的数字、单位、配色或商品词缺少对应来源')
    # Allow grammar changes, not new product claims. Short words such as UV and
    # BPA are facts too, even when a cited paragraph contains the product noun.
    grammar = set('the is are be its this these that it has have each your from as at comes includes made designed'.split())
    if any(w not in support and w.rstrip('s') not in support and w + 's' not in support
           for w in words - grammar - CONNECTORS):
        raise ListingAIError('请用所引来源中的具体商品用词重新组合，不添加新功能或材质')
    return value, refs


def validate(proposal, row, fields, lines, brands, props, count, past):
    if (not isinstance(proposal, dict) or proposal.get('source_sku') != row['source_sku']
            or set(proposal) != {'source_sku', *fields}):
        raise ListingAIError('返回 SKU 或指定文案字段不一致')
    candidate = copy.deepcopy(row['visible'])
    brand = candidate['brand']
    records = {}
    for field in fields:
        actions = proposal[field] if field == 'keyFeatures' else [proposal[field]]
        if not isinstance(actions, list) or not actions or field == 'keyFeatures' and len(actions) != count:
            raise ListingAIError('卖点数量与当前 SKU 不一致')
        checked = [checked_text(a, lines, brands, title=field=='productName') for a in actions]
        refs = [r for _, r in checked]
        if field == 'productName':
            body = checked[0][0]
            words = tokens(body)
            original = lines.get('content.copy.title') or lines.get('detail.productName') or lines.get('detail.EnName', '')
            subtitle = lines.get('content.copy.subtitle', '')
            if unchanged_title(body, original, subtitle, [brand, *brands]):
                raise ListingAIError('标题仅替换品牌、标点或截短，请根据本 SKU 的真实特点重新组织标题')
            if not keeps_product(body, original, row['product_type']):
                raise ListingAIError('标题缺少来源商品核心词')
            source = original + ' ' + subtitle
            required = required_title_tokens(source)
            measures = title_measures(source)
            for ref, line in lines.items():
                if not ref.startswith(('content.attributes.', 'detail.attributes.')):
                    continue
                attr = name(ref.split('.')[2])
                if attr == 'size':
                    measures |= title_measures(line)
                    required |= tokens(line) - CONNECTORS - {'inch', 'inches'}
                elif attr in ('color', 'packcount', 'countperpack'):
                    required |= tokens(line) - CONNECTORS
            if (required - words or measures - title_measures(body)
                    or set(measurements(PACK_OF.sub(r'\1 pack', source)))
                    - set(measurements(PACK_OF.sub(r'\1 pack', body)))
                    or not keeps_variant(body, source)):
                raise ListingAIError('标题缺少本 SKU 的颜色、尺寸、件数或单位')
            value = branded_title(body, brand, brands)
            if (len(brand + ' ' + body) > title_limit(props[field]) or not value.startswith(brand + ' ')
                    or not precise_validator(props[field]).is_valid(value)):
                raise ListingAIError('标题超过限制或不符合类目规格')
        else:
            value = [v for v, _ in checked]
            unique = {normalize(v) for v in value}
            if '' in unique or len(unique) != count or copy_errors(field, value, props[field]):
                raise ListingAIError('卖点重复、为空或不符合类目条数和长度限制')
        records['visible.' + field] = dict(kind='ai_composed', value=value, previous_value=candidate.get(field),
            policy=POLICY, refs=list(dict.fromkeys(r for group in refs for r in group)), item_refs=refs,
            reason='仅依据本 SKU 的来源事实改写，与历史文案比对')
        candidate[field] = value
    problems = conflicts(candidate, past)
    if problems:
        raise ListingAIError('；'.join(problems.values()))
    cleaned = copy.deepcopy(candidate)
    copy_policy(cleaned)
    if cleaned != candidate and 'keyFeatures' in fields:
        raise ListingAIError('卖点会与已有描述或其他卖点重复，请保留描述并重写卖点')
    return candidate, records


def differentiate(row, schema, facts, ai, brands, provenance, past, *, budget=2):
    """Apply both fields together or neither. Never generate from historical copy."""
    visible = row['visible']
    fields = conflicts(visible, past)
    audit = dict(policy=POLICY, compared=len(past), attempts=0, status='checked')
    # Never couple an optional title rewrite to a required feature rewrite.
    # A failed optional proposal leaves the original valid title in place.
    optional = not fields
    if optional:
        similarity = title_similarity(visible, past)
        if not similarity:
            return audit
        fields = {'productName': '历史标题相似，建议调整表达，保留必要规格'}
        budget = min(1, budget)
    else:
        audit['status'] = 'review'
    audit.update(fields=list(fields), reason='；'.join(fields.values()))
    for key in fields:
        record = provenance.get('visible.' + key, {})
        if record.get('manual_locked') or record.get('kind') == 'manual':
            audit['reason'] += '；保留人工编辑内容'
            return audit
    props = sections(schema, row['product_type'])['visible']['properties']
    lines = source_lines(facts, brands, (row['source_sku'], row['platform_sku']))
    if not lines or any(key not in props for key in fields):
        audit['reason'] += '；缺少本 SKU 的可用来源或类目规格'
        return audit
    count = len(visible.get('keyFeatures') or [])
    contract = dict(text='English text without brand', refs=['exact key from evidence'])
    payload = dict(source_sku=row['source_sku'], product_type=row['product_type'], evidence=lines,
        fields={k: props[k] for k in fields}, current={k:visible.get(k) for k in FIELDS},
        brand_length=len(visible['brand']), title_similarity_target=THRESHOLD,
        avoid=[dict(title_body=t, feature_group=g) for t,g in sorted(past)[-6:]],
        target_characters=[50,75], max_title_body=title_limit(props.get('productName', {}))-len(visible['brand'])-1,
        feature_count=count, feedback=audit['reason'],
        instructions='Rewrite only requested fields. Historical and current copy are exclusions, NOT evidence. '
          'Use only words from cited evidence plus grammar. Reorder major clauses, vary the lead, preserve '
          'the product noun, variant color, size in inches, units and quantities. No brands, codes or padding. '
          'Keep the title concise including brand. Similarity is advisory, but never repeat a normalized '
          'title or an entire set of features. For features return exactly feature_count distinct plain '
          'sentences with individual evidence. Vary emphasis, do not merely reorder. Naturally include 5–8 '
          'specific phrases absent from the title across all bullets if supported. Never invent facts.',
        output_contract={'source_sku':row['source_sku'], **{
            k: [contract] if k == 'keyFeatures' else contract for k in fields}})
    if 'productName' in fields:
        payload['title_instructions'] = STYLE + 'Use equivalents only for words in the cited evidence. Return plain text in productName.text.'
        payload['equivalents'] = alternatives(tokens(' '.join(lines.values())))
    for _ in range(budget):
        audit['attempts'] += 1
        try:
            proposal = ai.query('listing_copy_diversity', payload)
        except ListingAIError:
            audit['reason'] += '；改写请求失败，保留原文案'
            return audit
        try:
            candidate, records = validate(proposal, row, fields, lines, brands, props, count, past)
            if optional and title_similarity(candidate, past) >= similarity:
                audit['reason'] = '改写未降低相似度，已保留原标题'
                return audit
        except ListingAIError as exc:
            # Feedback describes a discarded proposal, not the saved SKU.
            audit['proposal_error'] = str(exc)
            payload = dict(payload, feedback=str(exc), rejected={k:proposal.get(k) for k in fields}
                           if isinstance(proposal, dict) and proposal.get('source_sku') == row['source_sku'] else {})
            continue
        for field in fields:
            visible[field] = candidate[field]
        provenance.update(records)
        audit.update(status='rewritten', reason='已按本 SKU 来源改写并通过历史比对')
        if 'keyFeatures' in fields:
            audit['phrases'] = phrases(visible, lines)
            if len(audit['phrases']) < 5:
                audit['phrase_note'] = '可与来源逐字核对且未出现在标题中的长尾短语不足 5 个，未补造关键词'
        if 'productName' in fields and len(visible['productName']) < 50:
            audit['title_note'] = '保留符合当前类目限制的精简标题，未为达到 50 字符追加卖点'
        break
    return audit

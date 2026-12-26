"""Deterministic brand prefix for listing copy; never changes source records."""
import html
import json
import re

BRAND_POLICY = 'brand_consistency_title_199_characters_subtitle_v6'
MAX_TITLE_CHARACTERS = 199
COPY_FIELDS = ('productName', 'shortDescription', 'longDescription', 'keyFeatures', 'productInformation')

# Fold full-width ASCII without changing fractions, units, or trademark markers.
_WIDTH = {n: n - 0xfee0 for n in range(0xff01, 0xff5f)}
_INVISIBLE = re.compile(r'[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]')


def brand_text(value):
    plain = html.unescape(value).translate(_WIDTH)
    plain = re.sub(r'(?i)</?(?:p|div|br|li|tr|td)\b[^>]*>', ' ', plain)
    return _INVISIBLE.sub('', re.sub(r'<[^>]*>', '', plain))


def listing_brands(item, source):
    """Keep frozen and template labels even after the source catalog is refreshed."""
    template = item.get('reuse_template') or {}
    labels = [*source_brands(source), *(item.get('source_brands') or []), template.get('brand')]
    return list(dict.fromkeys(b for b in labels if isinstance(b, str) and b.strip()))


def limit_title_characters(title):
    """刊登标题最多 199 个字符（含品牌、空格及标点），优先保留完整单词。"""
    if not isinstance(title, str):
        return title
    if len(title) <= MAX_TITLE_CHARACTERS:
        return title
    clipped = title[:MAX_TITLE_CHARACTERS]
    if not title[MAX_TITLE_CHARACTERS].isspace() and not clipped[-1].isspace():
        boundary = re.search(r'\s+\S*$', clipped)
        if boundary and boundary.start() >= len(clipped) * 0.75:
            clipped = clipped[:boundary.start()]
    return clipped.rstrip()


# 合并同一亚马逊商品页的主标题与副标题，去除重复文本并遵守刊登长度限制。
def source_title(copy_data, brand, brands=()):
    """Build a listing title from the source title and subtitle without duplication."""
    if not isinstance(copy_data, dict):
        return ''
    from .listing_copy_safety import copy_text
    title = ' '.join(copy_text(copy_data.get('title')).split())
    subtitle = ' '.join(copy_text(copy_data.get('subtitle')).split())
    if subtitle and subtitle.casefold() not in title.casefold():
        title = f'{title} {subtitle}'.strip()
    return branded_title(title, brand, brands)


def source_brands(source):
    """Read explicitly labeled brands, including Amazon/ERP retained attributes.

    Do not guess brands from titles, sellers, manufacturers or arbitrary prose.
    """
    values = []
    labels = {'brand', 'brandname', 'sourcebrand', 'sourcebrands', '品牌', '品牌名称'}
    def name(key):
        return re.sub(r'[\W_]+', '', str(key).translate(_WIDTH)).casefold()
    def unpack(value, depth=0):
        if depth > 12:
            return
        if isinstance(value, str):
            value = html.unescape(value).strip()
            if value.startswith(('[', '{')):
                try:
                    unpack(json.loads(value), depth+1)
                except (ValueError, TypeError):
                    pass
            elif (value := brand_text(value).strip()) and value.casefold() not in ('n/a', 'unknown', 'none', '未填写'):
                value = re.sub(r'^(?:brand(?: name)?|品牌(?:名称)?)\s*:\s*', '', value, flags=re.I)
                value = re.sub(r'^visit the (.+) store$', r'\1', value, flags=re.I)
                values.append(value)
        elif isinstance(value, list):
            for item in value:
                unpack(item, depth+1)
        elif isinstance(value, dict):
            for key in ('val', 'value', 'variant_value', 'en'):
                if key in value:
                    unpack(value[key], depth+1)
    def walk(value, depth=0):
        if depth > 16:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                if name(key) in labels:
                    unpack(child)
                else:
                    walk(child, depth+1)
            if name(value.get('name') or value.get('label') or value.get('AttributeName') or '') in labels:
                unpack(value.get('value', value.get('val', value.get('AttributeValue'))))
        elif isinstance(value, list):
            for child in value:
                walk(child, depth+1)
    walk(source)
    return list({value.casefold(): value for value in values}.values())


def brand_pattern(brand):
    # Known names only. Allow separators at word/CamelCase boundaries, never
    # consume part of an unrelated word (Oak in Oakwood, etc.).
    name = brand_text(brand).strip().strip('™®').strip()
    if not name:
        return r'(?!)'
    compact = re.sub(r'[\s_\-‐‑‒–—]+', '', name)
    if re.fullmatch(r'[A-Za-z0-9]{6,32}', compact):
        # Labels may be split inside a word, not just at a CamelCase boundary.
        parts = list(compact)
    else:
        parts = re.split(r'[\s_\-‐‑‒–—]+|(?<=[a-z])(?=[A-Z])', name)
    pattern = r'[\s_\-‐‑‒–—.·]*'.join(re.escape(p) for p in parts if p)
    if not pattern:
        return r'(?!)'
    return ((r'(?<![^\W_])' if name[0].isascii() and name[0].isalnum() else '') + pattern
            + (r'(?![^\W_])' if name[-1].isascii() and name[-1].isalnum() else '') + r'(?:\s*[™®])?')


def replace_brand(value, brands, target):
    """Replace only text nodes; match longest names first in a single pass."""
    if isinstance(value, list):
        return [replace_brand(v, brands, target) for v in value]
    if isinstance(value, dict):
        return {k: replace_brand(v, brands, target) for k,v in value.items()}
    if not isinstance(value, str) or not brands:
        return value
    names = {b.strip() for b in brands if isinstance(b, str) and b.strip()}
    if not names:
        return value
    if target:
        names.add(target)
    pattern = '|'.join(brand_pattern(b) for b in sorted(names, key=len, reverse=True))
    parts = re.split(r'(<[^>]*>)', value)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(pattern, lambda _: target, parts[i], flags=re.I)
    return ''.join(parts)


def brand_spellings(value, brands):
    """Only accept a one-letter typo with strong brand cues, not ordinary product words."""
    known = {re.sub(r'[\s_\-‐‑‒–—]+', '', brand_text(b)).strip('™®').casefold(): b
             for b in brands if isinstance(b, str) and b}
    aliases = {}
    for match in re.finditer(r'(?<!\w)([A-Za-z]{7,32})([™®]?)(?!\w)', value):
        word, mark = match.groups()
        if not (mark or re.search(r'[a-z][A-Z]', word) or word.isupper()):
            continue
        token = word.casefold()
        if token in known:
            continue
        for label, brand in known.items():
            if (len(label) == len(token) and label.isascii() and label.isalpha()
                    and sum(a != b for a, b in zip(label, token)) == 1):
                aliases[word] = brand
                break
    return aliases


def title_body(value, brands):
    """Strip verified labels even when removing one exposes another."""
    body = brand_text(value).strip()
    brands = [*brands, *brand_spellings(body, brands)]
    while body:
        cleaned = replace_brand(body, brands, '').strip()
        if cleaned == body:
            break
        body = cleaned
    return re.sub(r'\s+', ' ', body).strip(' \t\r\n-|:;,·–—™®')


def normalize_copy_brand(visible, target, brands):
    if 'productName' in visible:
        visible['productName'] = branded_title(visible['productName'], target, brands)
    for field in COPY_FIELDS[1:]:
        if field in visible:
            visible[field] = replace_brand(visible[field], brands, target)


def brand_errors(visible, target, brands):
    """Final guard catches residual markup/AI copy that normalization could not clean."""
    errors = []
    if visible.get('brand') != target:
        errors.append(dict(path='visible.brand', message='品牌与本批次目标品牌不一致，请核对'))
    def check(value, path):
        if isinstance(value, list):
            for index, item in enumerate(value):
                check(item, f'{path}.{index}')
        elif isinstance(value, dict):
            for key, item in value.items():
                check(item, f'{path}.{key}')
        elif isinstance(value, str):
            plain = brand_text(value)
            if target:
                plain = re.sub(brand_pattern(target), ' ', plain, count=1 if path=='visible.productName' else 0, flags=re.I)
            if path == 'visible.productName':
                for alias, brand in brand_spellings(plain, brands).items():
                    errors.append(dict(path=path, message=f'标题仍含来源品牌「{brand}」的拼写变体「{alias}」，请核对后提交'))
            for brand in brands:
                if brand and brand.casefold() != target.casefold() and re.search(brand_pattern(brand), plain, re.I):
                    errors.append(dict(path=path, message=f'文案仍含来源品牌「{brand}」，目标店铺品牌为「{target}」，禁止提交'))
    for field in COPY_FIELDS:
        check(visible.get(field), 'visible.'+field)
    title = html.unescape(re.sub(r'<[^>]*>', '', str(visible.get('productName', '')))).strip()
    if len(title) > MAX_TITLE_CHARACTERS:
        errors.append(dict(path='visible.productName', message='商品标题最多 199 个字符（含品牌、空格和标点），请缩短标题'))
    if target and not re.match(brand_pattern(target), title, re.I):
        errors.append(dict(path='visible.productName', message='商品标题必须以目标店铺品牌开头'))
    return errors


def branded_title(title, brand, brands=()):
    """Remove known brands as whole tokens, then prefix the target exactly once.

    Unknown words are retained: guessing that a title's first word is a brand
    could erase actual product facts. The 199-character cap prefers complete words.
    """
    if not isinstance(title, str) or not isinstance(brand, str) or not brand.strip():
        return limit_title_characters(title)
    brand = brand.strip()
    body = title_body(title, [brand, *brands])
    body = re.sub(r'\(\s*\)|\[\s*\]', '', body)
    body = re.sub(r'([-|:;·–—])\s*[-|:;·–—](?=\s|$)', r'\1', body)
    body = re.sub(r'\s+', ' ', body).strip(' \t\r\n-|:;,·–—™®')
    return limit_title_characters(f'{brand} {body}') if body else ''

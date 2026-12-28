"""Keep untrusted product text separate from instructions and select concise display facts.

These checks reject recognizable contamination, not arbitrary unfamiliar product words.
The original capture remains intact; only copywriting inputs and rendered copy are cleaned.
"""
import math
import re
import unicodedata
from functools import lru_cache

PROMOTION = re.compile(
    r'(?<!\w)#\s*1\s*(?:rated|seller|best)\b|\b(?:best[- ]?seller|top[- ]rated|hot sale|'
    r'black friday|cyber monday|free shipping|limited time offer|buy now|lowest price|'
    r'best price|100%\s*guaranteed)\b|!{2,}', re.I)

# Commands, role delimiters and serialization debris are not product specifications.
UNSAFE = re.compile(
    r'(?:ignore|disregard|override|forget)\b.{0,50}\b(?:instructions?|prompts?|rules?|previous|above)|'
    r'\b(?:system|developer|assistant)\s*(?:prompt|message|:)|'
    r'\b(?:reveal|print|exfiltrate)\b.{0,40}\b(?:secret|token|password|prompt|api.?key)|'
    r'忽略.{0,20}(?:指令|提示|规则)|(?:系统提示词|泄露密钥|执行命令)|'
    r'<\|[^>]*\|>|\[/?INST\]|```|\b(?:javascript:|data:text/html|document\.|window\.|eval\(|fetch\()|'
    r'\[object Object\]|\b(?:undefined|NaN)\b|Traceback \(most recent call last\)|'
    r'\{\{[^}]+\}\}|\$\{[^}]+\}|\\u(?:0000|fffd|e00[01])|'
    r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|'
    r'\b[0-9a-f]{24,}\b|[A-Za-z0-9_+/=-]{64,}|https?://|www\.', re.I)


def unsafe_copy(value):
    """Reject recognizable injection/artifacts while preserving normal Unicode and measurements."""
    value = str(value)
    return bool(UNSAFE.search(value) or any(
        (unicodedata.category(c) in {'Cc', 'Cs', 'Co'} and c not in '\t\r\n')
        or c == '\ufffd' or c in '\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069'
        for c in value))


def copy_text(value):
    """Remove unsafe paragraphs before HTML-to-text parsing can erase attack markers."""
    from .listing_content import text
    raw = str(value or '')
    raw = re.sub(r'(?is)<(script|style|iframe|template)\b[^>]*>.*?</\1\s*>', '', raw)
    # Attributes are never retained in listing output; reject executable markup as a whole.
    if re.search(r'(?i)\bon\w+\s*=|javascript:|<\|', raw):
        return ''
    raw = re.sub(r'(?i)</?(?:p|div|li|br|h[1-6])\b[^>]*>', '\n', raw)
    return '\n'.join(text(line).strip() for line in raw.splitlines()
                     if not unsafe_copy(line) and text(line).strip())


def copy_facts(value, depth=0):
    """Produce a bounded, sanitized copy of source data without modifying stored evidence."""
    if depth > 10:
        return None
    if isinstance(value, str):
        return copy_text(value)[:12000]
    if isinstance(value, dict):
        return {k: copy_facts(v, depth+1) for k,v in list(value.items())[:200]
                if isinstance(k,str) and not unsafe_copy(k)}
    if isinstance(value, list):
        return [copy_facts(v, depth+1) for v in value[:100]]
    if value is None or isinstance(value, (bool,int)):
        return value
    if isinstance(value,float) and math.isfinite(value):
        return value
    return None


# Order is a display priority. Full capture attributes remain available to schema mapping.
SPEC_GROUPS = [
    ('dimensions', ['product dimensions','overall product dimension','overall product dimensions','item dimensions d x w x h','item dimensions l x w x h','item dimensions','assembled dimensions']),
    ('size', ['bed size','size']),
    ('material', ['material','material (main)','main material','material type','frame material','frame material type','bed frame material']),
    ('color', ['color','main color','colour']),
    ('weight', ['item weight','product weight','assembled weight','weight']),
    ('capacity', ['capacity','weight capacity','maximum weight recommendation','load capacity']),
    ('drawers', ['number of drawers']),
    ('shelves', ['number of shelves']),
    ('contents', ['package contents','included components']),
    ('quantity', ['number of items','pack count','package quantity','package number','number of packages']),
    ('type', ['product type','bed type','table design']),
    ('style', ['style','style name']),
    ('finish', ['finish','finish type','finish types','furniture finish','wood tone']),
    ('use', ['recommended uses for product','use case','room type','indoor outdoor usage']),
    ('length', ['assembled length','item length','product length','length','item depth','depth','extended length']),
    ('width', ['assembled width','item width','product width','width']),
    ('height', ['assembled height','item height','product height','height','base to top distance']),
    ('origin', ['place of origin']),
    ('boxspring', ['box spring requirements']),
]


@lru_cache(maxsize=1)
def _spec_aliases():
    """Only the fixed label dictionary is shared, never product text or decisions."""
    from .listing_content import key
    return {key(label):(index,group,rank) for index,(group,labels) in enumerate(SPEC_GROUPS)
            for rank,label in enumerate(labels)}


def compact_specifications(points, limit=10):
    """Select at most ten useful facts, merge aliases, and omit redundant dimension axes."""
    from .listing_content import FORBIDDEN, key
    aliases = _spec_aliases()
    chosen = {}
    for point in points:
        if not isinstance(point,str) or unsafe_copy(point) or FORBIDDEN.search(point) or ':' not in point:
            continue
        label,value = (p.strip() for p in point.split(':',1))
        match = aliases.get(key(label))
        if not match or not value or len(value)>240 or key(value) in {'na','none','null','unknown','notapplicable'}:
            continue
        index,group,rank = match
        if group not in chosen or rank < chosen[group][1]:
            chosen[group] = (index,rank,f'{label}: {value}',value)
    dimensions = chosen.get('dimensions')
    if dimensions and len(re.findall(r'\d+(?:\.\d+)?',dimensions[3])) == 3 and re.search(r'[x×✕]',dimensions[3],re.I):
        for axis in ('length','width','height'):
            chosen.pop(axis,None)
    seen, result = set(), []
    for _,_,point,value in sorted(chosen.values()):
        fingerprint=key(value)
        if fingerprint not in seen:
            result.append(point);seen.add(fingerprint)
    return result[:limit]

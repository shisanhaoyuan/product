"""Cross-batch copy history. All AI runs outside the per-identity commit lock."""
import html
import json
import re
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher

from .database import is_postgres
from .listing_titles import replace_brand
from .platform_sku import identity
from .prelisting import encoded, fingerprint
from .walmart_accounts import now

POLICY = 'sku_copy_diversity_v1'
THRESHOLD = .88
FIELDS = ('productName', 'keyFeatures')


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS listing_copy_registry(
        identity_key TEXT NOT NULL, batch_id TEXT NOT NULL, platform_sku TEXT NOT NULL,
        store_id INTEGER NOT NULL, brand TEXT NOT NULL, source_hash TEXT NOT NULL,
        title_body TEXT NOT NULL, feature_group TEXT NOT NULL, copy_json TEXT NOT NULL,
        policy TEXT NOT NULL, accepted_at TEXT NOT NULL, copy_hash TEXT NOT NULL,
        PRIMARY KEY(identity_key,batch_id,platform_sku,copy_hash))''')


def normalize(value, brand=''):
    if not isinstance(value, str):
        return ''
    value = unicodedata.normalize('NFKC', html.unescape(value))
    value = re.sub(r'<[^>]*>|[\u200b-\u200f\ufeff]', '', value)
    return ''.join(c for c in replace_brand(value, [unicodedata.normalize('NFKC', brand)], '').casefold()
                   if c.isalnum())


def signature(visible):
    brand = visible.get('brand') or ''
    group = visible.get('keyFeatures')
    points = [normalize(v, brand) for v in group] if isinstance(group, list) else []
    return (normalize(visible.get('productName'), brand),
            tuple(sorted(set(points))) if all(points) else ())


def conflicts(visible, history):
    """Only exact reuse can invalidate a candidate, checkpoint or reservation."""
    body, group = signature(visible)
    problems = {}
    for title, features in history:
        if body and body == title:
            problems['productName'] = '去品牌后标题正文完全重复，请重组主要短语'
        if group and features == group:
            problems['keyFeatures'] = '卖点整组重复，仅调整顺序无效'
    return problems


def title_similarity(visible, history):
    """Return the highest advisory match; exact matches belong to conflicts()."""
    body = normalize(visible.get('productName'), visible.get('brand') or '')
    best = 0
    for title, _ in history:
        if not body or not title:
            continue
        if body == title:
            return 0
        matcher = SequenceMatcher(None, body, title)
        if matcher.quick_ratio() > max(THRESHOLD, best):
            best = max(best, matcher.ratio())
    return best if best > THRESHOLD else 0


def update_warning(entry, visible, history):
    similarity = title_similarity(visible, history)
    if similarity:
        entry['copy_warning'] = f'与同一商品的历史标题相似度为 {similarity:.1%}，正文有差异，不影响审核。'
    else:
        entry.pop('copy_warning', None)


def identities(basis):
    """A Walmart row represents a sellable SKU, never a synthetic parent."""
    result = {}
    for item in basis['items']:
        for variant in item['variants']:
            sku = variant.get('platform_sku')
            if not sku:
                continue
            if sku in result:
                raise ValueError('店铺 SKU 身份重复，无法核对文案')
            result[sku] = (item['listing_id'], variant['sku'], encoded(identity(item['source'], variant)))
    return result


def matched(row, mapping):
    entry = mapping.get(row['platform_sku'])
    if not entry or entry[:2] != (row['listing_id'], row['source_sku']):
        raise ValueError('来源 SKU 与文案身份不一致')
    return entry[2]


def registered(db, bid, keys):
    marks = ','.join('?' for _ in keys)
    for record in db.execute(
            f'''SELECT identity_key,title_body,feature_group FROM listing_copy_registry
                WHERE identity_key IN ({marks}) AND batch_id<>?''', (*keys, bid)):
        yield record[0], (record[1], tuple(json.loads(record[2])))


def history(db, bid, basis, scope=None):
    """Read relevant saved templates and legacy feed snapshots once per job, not once per SKU."""
    mapping = identities(basis)
    selected = [entry for sku, entry in mapping.items() if scope is None or sku in scope]
    keys = sorted({v[2] for v in selected})
    result = defaultdict(set)
    for start in range(0, len(keys), 400):
        for key, value in registered(db, bid, keys[start:start+400]):
            result[key].add(value)
    by_source = {(lid, sku): key for lid, sku, key in selected}
    ids = sorted({v[0] for v in selected})
    wanted = set(keys)
    previous = {}
    incomplete = set()

    def collect(snapshot, old):
        for row in json.loads(snapshot):
            # A historic feed may include removed siblings or unrelated items.
            # Never guess a match or interrupt the whole job for a stale row.
            entry = old.get(row.get('platform_sku'))
            source = (row.get('listing_id'), row.get('source_sku'))
            if not entry or entry[:2] != source:
                if source in by_source:
                    incomplete.add(by_source[source])
                if entry and entry[2] in wanted:
                    incomplete.add(entry[2])
                continue
            if entry[2] in wanted and row.get('product_type'):
                result[entry[2]].add(signature(row['visible']))

    for start in range(0, len(ids), 400):
        chunk = ids[start:start+400]
        marks = ','.join('?' for _ in chunk)
        for record in db.execute(f'''SELECT batch_id,basis_json,rows_json
                FROM live_listing_documents WHERE batch_id<>? AND batch_id IN (
                    SELECT batch_id FROM prelisting_items WHERE listing_id IN ({marks}))''', (bid, *chunk)):
            other, old_basis, raw = record[0], record[1], record[2]
            if other in previous:
                continue
            previous[other] = {sku: entry for sku, entry in identities(json.loads(old_basis)).items()
                               if entry[2] in wanted or entry[:2] in by_source}
            collect(raw, previous[other])
    batches = list(previous)
    for start in range(0, len(batches), 400):
        chunk = batches[start:start+400]
        marks = ','.join('?' for _ in chunk)
        for attempt in db.execute(f'''SELECT batch_id,rows_json FROM walmart_listing_attempts
                WHERE batch_id IN ({marks})''', chunk):
            collect(attempt[1], previous[attempt[0]])
    return mapping, result, incomplete


def reusable(db, bid, basis, rows, scope):
    mapping, past, incomplete = history(db, bid, basis, scope)
    return not incomplete and all(not conflicts(r['visible'], past[matched(r, mapping)])
               for r in rows if scope is None or r['platform_sku'] in scope)


def recheck_saved(rows, entries, mapping, past, incomplete=(), *, preserve=False):
    # A continuation keeps the checkpoint and reports conflicts at final validation.
    issues = {}
    eligible = ('complete', 'review') if preserve else ('complete',)
    for row in rows:
        entry = entries.get(row['platform_sku'])
        if not entry or entry.get('state') not in eligible:
            continue
        key = matched(row, mapping)
        update_warning(entry, row['visible'], past[key])
        problems = conflicts(row['visible'], past[key])
        if preserve:
            audit = entry.get('copy_audit')
            if (audit and audit.get('status') == 'review' and key not in incomplete
                    and audit.get('identity') == key and audit.get('snapshot') == snapshot_hash(row)):
                # Older checkpoints may still contain feedback for an unused proposal.
                # readback will report the current field-specific conflicts once.
                review_saved(audit, row['visible'], past[key])
                continue
            if key in incomplete:
                problems.setdefault('productName', '历史商品身份不完整，需复核文案')
            if problems:
                issues[row['platform_sku']] = [dict(path='visible.' + k, message=v) for k,v in problems.items()]
        elif key in incomplete or problems:
            entry.update(state='pending', preparation_state='pending')
            entry.pop('estimated', None)
    return issues


def manual_fields(db, bid):
    locked = defaultdict(set)
    for event in db.execute("SELECT details_json FROM walmart_listing_events WHERE batch_id=? AND action='edit' ORDER BY at,id", (bid,)):
        change = json.loads(event[0])
        before = {r['platform_sku']: r['visible'] for r in change.get('before', [])}
        # A price-only edit can also normalize a legacy brand. Compare the
        # operator's input, not the post-normalization title, for edit ownership.
        raw_titles = {r['platform_sku']: r['before'] for r in change.get('rule_changes', [])
                      if 'before' in r and 'platform_sku' in r}
        for row in change.get('after', []):
            sku = row['platform_sku']
            for field in FIELDS:
                value = row['visible'].get(field)
                raw = raw_titles.get(sku, value) if field == 'productName' else value
                if raw != before.get(sku, {}).get(field):
                    if field == 'productName' and not normalize(row['visible'].get(field), row['visible'].get('brand', '')):
                        locked[sku].discard(field)
                    else:
                        locked[sku].add(field)
    return locked


def snapshot_hash(row):
    return fingerprint([row['platform_sku'], row['listing_id'], row['source_sku'],
                        *(row['visible'].get(f) for f in ('brand', *FIELDS))])


def review_saved(audit, visible, past):
    """Recheck the actual draft after restoring any previously saved fields."""
    problems = conflicts(visible, past)
    audit.update(fields=list(problems), field_reasons=problems,
                 status='review' if problems else 'checked',
                 reason='；'.join(problems.values()) or '已保留原文案，历史比对通过')


def readback(row, mapping, entry, errors):
    audit = entry['copy_audit']
    if (not row or snapshot_hash(row) != audit['snapshot']
            or mapping.get(row['platform_sku']) != (row['listing_id'], row['source_sku'], audit['identity'])):
        audit.update(status='review', field_reasons={}, reason='保存后回读的商品身份、标题或卖点与生成记录不一致')
    if audit['status'] == 'review':
        for field in audit.get('fields') or FIELDS:
            reason = audit.get('field_reasons', {}).get(field, audit['reason'])
            errors.append(dict(path='visible.' + field, message='文案待复核：' + reason))


class ConcurrentCopy(Exception):
    """The caller must exit the transaction before it may ask for a new proposal."""


def register(db, job, row, key, source_hash):
    # SQLite's batch transaction already holds BEGIN IMMEDIATE. PostgreSQL batch
    # locks alone do not serialize two stores writing the same source identity.
    if is_postgres(db):
        db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))', ('jiwu:copy:' + key,))
    visible = row['visible']
    body, group = signature(visible)
    if not body and not group:
        return set()
    past = {value for _, value in registered(db, job['batch_id'], [key])}
    if conflicts(visible, past):
        raise ConcurrentCopy(past)
    snapshot = {field: visible.get(field) for field in FIELDS}
    db.execute('''INSERT INTO listing_copy_registry
        (identity_key,batch_id,platform_sku,store_id,brand,source_hash,title_body,feature_group,
         copy_json,policy,accepted_at,copy_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING''',
        (key, job['batch_id'], row['platform_sku'], job['store_id'], visible.get('brand', ''),
         source_hash, body, encoded(group), encoded(snapshot), POLICY, now(),
         fingerprint([snapshot, source_hash, POLICY])))
    return past

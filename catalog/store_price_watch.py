"""Compare actual Walmart offers with market-matched Amazon costs, without writing either."""
import json
from collections import defaultdict, OrderedDict
from threading import Lock
from datetime import datetime, timezone
from decimal import Decimal

from .amazon_markets import market_config, product_url
from .amazon_pricing import purchase_cost, selling_price
from .blacklist import seller_key
from .catalog_access import catalog_actor, visibility
from .database import is_postgres, stored_jsonb
from .giga_presentation import money
from .listing_stock import web_inventory
from .store_shipping import quote, recommend
from .source_prices import later_than, valid_price


def operator_id(request):
    return (getattr(request.state, 'user', None) or {}).get('id', 0)


DEFAULT_MULTIPLIER = '1.1'


def store_setting(db, sid, partner, market):
    key = (sid, partner, market)
    row = db.execute("""SELECT multiplier,version FROM store_shared_prices
        WHERE store_id=? AND partner=? AND marketplace=?""", key).fetchone()
    if row:
        return dict(row)
    # The legacy per-user table has no timestamps. Never pick an arbitrary winner.
    legacy = sorted({Decimal(r[0]) for r in db.execute("""SELECT multiplier FROM store_price_settings
        WHERE store_id=? AND partner=? AND marketplace=?""", key)})
    if len(legacy) > 1:
        return dict(multiplier='', version=0, conflicts=list(map(str, legacy)))
    return dict(multiplier=str(legacy[0]) if legacy else DEFAULT_MULTIPLIER, version=0)


def platform_field(db, column):
    return (f"({stored_jsonb(column)}->>'platform_sku')" if is_postgres(db)
            else f"json_extract({column},'$.platform_sku')")


def values_sql(db):
    # One bound array also works for a full-store filter with thousands of SKUs.
    return ('SELECT jsonb_array_elements_text(?::jsonb)' if is_postgres(db)
            else 'SELECT value FROM json_each(?)')


def sku_asins(db, skus, config, actor):
    """Use explicit mappings only. Never decode SKU prefixes or borrow a parent's ASIN."""
    scope, args = visibility(actor, 'l')
    platform = platform_field(db, 'l.data_json')
    found = defaultdict(set)
    key = seller_key(config['source'])
    for row in db.execute(f"""SELECT platform_sku,identity_key FROM platform_skus
            WHERE source_key=? AND platform_sku IN ({values_sql(db)})""", (key, json.dumps(skus))):
        kind, value = json.loads(row[1])
        if kind == 'asin':
            found[row[0]].add(value)
    rows = db.execute(f"""WITH requested(sku) AS ({values_sql(db)}),
        candidates AS (
          SELECT l.id,l.sku,p.asin FROM listings l JOIN products p ON p.id=l.product_id
          WHERE l.sku IN (SELECT sku FROM requested) AND p.source=?
          UNION ALL
          SELECT l.id,{platform},p.asin FROM listings l JOIN products p ON p.id=l.product_id
          WHERE p.source=?
            AND {platform} IN (SELECT sku FROM requested)
          UNION ALL
          SELECT v.listing_id,v.sku,v.asin FROM variants v JOIN listings l ON l.id=v.listing_id
          JOIN products p ON p.id=l.product_id WHERE v.sku IN (SELECT sku FROM requested) AND p.source=?
        )
        SELECT c.sku,c.asin FROM candidates c JOIN listings l ON l.id=c.id WHERE {scope} AND c.asin<>''""",
        (json.dumps(skus), config['source'], config['source'], config['source'], *args))
    for sku, asin in ((r[0], r[1]) for r in rows):
        found[sku].add(asin)
    return found


# Cache only derived facts by immutable effective content, never user-specific SKU mappings.
# Permissions and current digests are checked in the request snapshot on every read.
_quotes = OrderedDict()
_quote_lock = Lock()


def product_quotes(raw, market):
    product = json.loads(raw)
    stamps = {}
    for change in product.get('local_edit', {}).get('changes', []):
        if (change['field'] == 'source_facts' and change.get('capture_asin')
                and change['key'] in ('selected_price', 'price_source', 'shipping') and change.get('captured_at')):
            key = (change['variant_sku'], change['capture_asin'])
            if key not in stamps or later_than(change['captured_at'], stamps[key]):
                stamps[key] = change['captured_at']
    for item in product['variants'] or [product]:
        asin = item['asin']
        facts = item.get('source_facts') or {}
        if not facts.get('price_source'):
            continue
        stamp = facts.get('collected_at') or product['observed_at']
        captured = stamps.get((item['sku'] if product['variants'] else '', asin))
        if captured and (not stamp or later_than(captured, stamp)):
            stamp = captured
        yield asin, stamp, purchase_cost(facts, market, asin)


def observations(db, asins, config, actor, *, include_stock=True):
    scope, args = visibility(actor, 'l')
    wanted = json.dumps(sorted(asins))
    prices = {}
    source, market = config['source'], config['marketplace']
    rows = db.execute(f"""WITH wanted(asin) AS ({values_sql(db)}),
        targets AS (
            SELECT listing_id FROM variants WHERE asin IN (SELECT asin FROM wanted)
            UNION SELECT l.id FROM listings l JOIN products p ON p.id=l.product_id
                WHERE p.source=? AND p.asin IN (SELECT asin FROM wanted)
                AND NOT EXISTS (SELECT 1 FROM variants v WHERE v.listing_id=l.id)
        )
        SELECT l.id,l.digest FROM targets t JOIN current_listings l ON l.id=t.listing_id
        JOIN products p ON p.id=l.product_id WHERE p.source=? AND {scope}""", (wanted, source, source, *args))
    keys = {row['id']: (market, row['digest']) for row in rows}
    with _quote_lock:
        hits = {lid: _quotes[key] for lid, key in keys.items() if key in _quotes}
        for lid in hits:
            _quotes.move_to_end(keys[lid])
    missing = sorted(keys.keys() - hits.keys())
    for start in range(0, len(missing), 250):
        rows = db.execute(f"""SELECT id,data_json FROM current_listings
            WHERE id IN ({values_sql(db)})""", (json.dumps(missing[start:start+250]),))
        for row in rows:
            lid = row['id']
            hits[lid] = tuple(product_quotes(row['data_json'], market))
            with _quote_lock:
                _quotes[keys[lid]] = hits[lid]
                if len(_quotes) > 12000:
                    _quotes.popitem(last=False)
    for lid in sorted(keys):
        for asin, stamp, cost in hits[lid]:
            if asin in asins and (asin not in prices or later_than(stamp, prices[asin][0])):
                prices[asin] = stamp, cost
    return prices, stock_events(db, asins, config, actor) if include_stock else {}


def stock_events(db, asins, config, actor):
    stocks = defaultdict(dict)
    if not asins:
        return stocks
    source = config['source']
    scope, args = visibility(actor, 'l')
    wanted = json.dumps(sorted(asins))
    # Price-only patrol receipts never count as evidence of stock or a stock transition.
    method = (stored_jsonb('c.data_json') + "->>'method'" if is_postgres(db)
              else "json_extract(c.data_json,'$.method')")
    rows = db.execute(f"""WITH wanted(asin) AS ({values_sql(db)}), recent AS (
        SELECT c.id,c.asin,c.captured_at,
            DENSE_RANK() OVER (PARTITION BY c.asin ORDER BY c.captured_at DESC) AS n
        FROM source_captures c JOIN listings l ON l.id=c.listing_id JOIN products p ON p.id=l.product_id
        WHERE c.asin IN (SELECT asin FROM wanted) AND p.source=? AND {scope}
          AND COALESCE({method},'')<>'keepa'
          AND ((c.variant_sku='' AND p.asin=c.asin) OR EXISTS
            (SELECT 1 FROM variants v WHERE v.listing_id=c.listing_id AND v.sku=c.variant_sku AND v.asin=c.asin))
        )
        SELECT r.asin,r.captured_at,c.data_json FROM recent r JOIN source_captures c ON c.id=r.id
        WHERE r.n<=2 ORDER BY r.captured_at DESC""", (wanted, source, *args))
    for row in rows:
        asin, at = row['asin'], row['captured_at']
        facts = json.loads(row['data_json'])
        state = 'unknown'
        if (facts.get('asin', asin) == asin and facts.get('currency') in (None, '', config['currency'])
                and facts.get('status') not in ('verification_required', 'browser_required')):
            state = web_inventory(facts, asin, config['marketplace']).get('stock_state')
            if not state:
                state = 'out' if facts.get('unavailable') is True else 'in' if facts.get('in_stock') is True else 'unknown'
        if stocks[asin].setdefault(at, state) != state:
            stocks[asin][at] = 'unknown'
    return stocks


def verified_origins(db, asins, source, actor):
    """Only catalogued children (or genuinely standalone products) visible to this actor."""
    scope, args = visibility(actor, 'l')
    return {r[0] for r in db.execute(f"""WITH wanted(asin) AS ({values_sql(db)})
        SELECT v.asin FROM variants v JOIN listings l ON l.id=v.listing_id
        JOIN products p ON p.id=l.product_id WHERE p.source=? AND {scope} AND v.asin IN (SELECT asin FROM wanted)
        UNION SELECT p.asin FROM products p JOIN listings l ON p.id=l.product_id
        WHERE p.source=? AND {scope} AND p.asin IN (SELECT asin FROM wanted)
        AND NOT EXISTS(SELECT 1 FROM variants v WHERE v.listing_id=l.id)""",
         (json.dumps(sorted(asins)), source, *args, source, *args))}


def add_stock(db, items, stocks, sid, config, actor):
    # Only this store's verified links can consume a shared observation.
    from .stock_patrol import LINKS
    patrol = {}
    if items:
        rows = db.execute(f"""SELECT l.sku,c.asin,c.checked,c.state,c.previous_at,c.previous_state,c.attempted,c.issue
            FROM {LINKS} JOIN amazon_stock_checks c ON c.market=l.market AND c.asin=l.asin
            WHERE l.store_id=? AND l.market=? AND l.sku IN ({values_sql(db)})""",
                          (sid, config['marketplace'], json.dumps([i['sku'] for i in items])))
        patrol = {(r['sku'],r['asin']): r for r in rows}
    visible = verified_origins(db, {asin for _, asin in patrol}, config['source'], actor) if patrol else set()
    for item in items:
        info = item['comparison']
        asin = info.get('asin')
        merged = dict(stocks.get(asin, {}))
        row = patrol.get((item['sku'], asin))
        # Patrol attempts and confirmed observations have independent timestamps.
        # A failed attempt must not replace the last known state or create a transition.
        patrol_at = None
        if row and asin in visible:
            info['stock_patrol'] = 'checked' if row['checked'] else 'pending'
            if row['issue']:
                info.update(stock_patrol='review', stock_issue=row['issue'],
                            stock_attempted_at=datetime.fromtimestamp(row['attempted'], timezone.utc).isoformat())
            if row['checked']:
                patrol_at = datetime.fromtimestamp(row['checked'], timezone.utc).isoformat()
                merged[patrol_at] = row['state']
            if row['previous_at']:
                merged[datetime.fromtimestamp(row['previous_at'], timezone.utc).isoformat()] = row['previous_state']
        elif asin:
            info['stock_patrol'] = 'unlinked'
        events = sorted(merged.items(), reverse=True)[:2]
        if events:
            info.update(stock_at=events[0][0], current_stock=events[0][1],
                        stock_source='patrol' if events[0][0] == patrol_at else 'capture')
            if len(events) == 2:
                info['previous_stock'] = events[1][1]
            events = [(stamp, 'out' if state == 'low' else state) for stamp, state in events]
        if len(events) == 2 and all(state != 'unknown' for _, state in events):
            info['stock'] = ('same' if events[0][1] == events[1][1] else
                             'lost' if events[0][1] == 'out' else 'restored')


def compare(db, request, sid, partner, market, items, *, include_stock=True):
    config = market_config(market)
    value = store_setting(db, sid, partner, market)['multiplier']
    factor = Decimal(value) if value else None
    if not items:
        return value
    actor = catalog_actor(request)
    mapped = sku_asins(db, [item['sku'] for item in items], config, actor)
    needed = sorted({next(iter(ids)) for ids in mapped.values() if len(ids) == 1})
    prices, stocks = observations(db, set(needed), config, actor, include_stock=include_stock) if needed else ({}, {})
    for item in items:
        info = item['comparison'] = dict(multiplier=value, advice='unknown', stock='unknown')
        quote(item, config, info)
        ids = mapped[item['sku']]
        if len(ids) != 1:
            if ids:
                # Do not let a cached or inferred image source resolve an ambiguous SKU.
                item['amazon_url'] = ''
            info.update(advice='unmatched', reason='SKU 对应多个 ASIN' if ids else '商品库未匹配')
            continue
        asin = next(iter(ids))
        info['asin'] = asin
        item['amazon_url'] = product_url(asin, market)
        if factor is None:
            info['reason'] = '请先在寻店价格设置确认本店倍率'
            continue
        stamp, cost = prices.get(asin, (None, None))
        if not cost:
            info['reason'] = '暂无有效含运费报价'
            continue
        amount, label = cost
        target = selling_price(amount, factor)
        info.update(cost=money(amount), basis=label, target_total=money(target), at=stamp)
        if item.get('currency') != config['currency'] or not valid_price(item.get('price')):
            info['reason'] = '平台售价缺失或币种不符'
            continue
        recommend(item, info, target)
    if include_stock:
        add_stock(db, items, stocks, sid, config, actor)
    return value

"""Compare actual Walmart offers with market-matched Amazon costs, without writing either."""
import json
from collections import defaultdict
from decimal import Decimal

from .amazon_markets import market_config, product_url
from .amazon_pricing import purchase_cost, selling_price
from .blacklist import seller_key
from .catalog_access import catalog_actor, visibility
from .database import is_postgres, stored_jsonb
from .giga_presentation import money
from .source_prices import later_than, valid_price


def operator_id(request):
    return (getattr(request.state, 'user', None) or {}).get('id', 0)


DEFAULT_MULTIPLIER = '1.1'


def multiplier(db, request, sid, partner, market):
    row = db.execute("""SELECT multiplier FROM store_price_settings
        WHERE user_id=? AND store_id=? AND partner=? AND marketplace=?""",
        (operator_id(request), sid, partner, market)).fetchone()
    return Decimal(row[0] if row else DEFAULT_MULTIPLIER)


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


def observations(db, asins, config, actor):
    """Read the same effective purchase facts as the product cards, not the original ERP price."""
    scope, args = visibility(actor, 'l')
    wanted = json.dumps(sorted(asins))
    prices, stocks = {}, defaultdict(dict)
    source, market = config['source'], config['marketplace']
    # Load each matching parent once, even when many child SKUs appear on the same page.
    rows = db.execute(f"""WITH wanted(asin) AS ({values_sql(db)}),
        targets AS (
            SELECT listing_id FROM variants WHERE asin IN (SELECT asin FROM wanted)
            UNION SELECT l.id FROM listings l JOIN products p ON p.id=l.product_id
                WHERE p.source=? AND p.asin IN (SELECT asin FROM wanted)
                AND NOT EXISTS (SELECT 1 FROM variants v WHERE v.listing_id=l.id)
        )
        SELECT l.data_json FROM targets t JOIN current_listings l ON l.id=t.listing_id
        JOIN products p ON p.id=l.product_id WHERE p.source=? AND {scope}""", (wanted, source, source, *args))
    for row in rows:
        product = json.loads(row[0])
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
            if asin not in asins or not facts.get('price_source'):
                continue
            stamp = facts.get('collected_at') or product['observed_at']
            captured = stamps.get((item['sku'] if product['variants'] else '', asin))
            if captured and (not stamp or later_than(captured, stamp)):
                stamp = captured
            if asin not in prices or later_than(stamp, prices[asin][0]):
                prices[asin] = (stamp, purchase_cost(facts, market, asin))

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
            state = 'out' if facts.get('unavailable') is True else 'in' if facts.get('in_stock') is True else 'unknown'
        if stocks[asin].setdefault(at, state) != state:
            stocks[asin][at] = 'unknown'
    return prices, stocks


def compare(db, request, sid, partner, market, items):
    if not items:
        return
    config = market_config(market)
    factor = multiplier(db, request, sid, partner, market)
    actor = catalog_actor(request)
    mapped = sku_asins(db, [item['sku'] for item in items], config, actor)
    needed = sorted({next(iter(ids)) for ids in mapped.values() if len(ids) == 1})
    prices, stocks = {}, {}
    # Bound the amount of full catalog JSON held by the PostgreSQL driver per query.
    for offset in range(0, len(needed), 250):
        amounts, events = observations(db, set(needed[offset:offset+250]), config, actor)
        prices.update(amounts)
        stocks.update(events)
    for item in items:
        info = item['comparison'] = dict(multiplier=str(factor), advice='unknown', stock='unknown')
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
        events = list(stocks.get(asin, {}).items())
        if events:
            info.update(stock_at=events[0][0], current_stock=events[0][1])
        if len(events) == 2 and all(state != 'unknown' for _, state in events):
            info['stock'] = ('same' if events[0][1] == events[1][1] else
                             'lost' if events[0][1] == 'out' else 'restored')
        stamp, cost = prices.get(asin, (None, None))
        if not cost:
            info['reason'] = '暂无有效含运费报价'
            continue
        amount, label = cost
        suggested = selling_price(amount, factor)
        info.update(cost=money(amount), basis=label, suggested=money(suggested), at=stamp)
        if item.get('currency') != config['currency'] or not valid_price(item.get('price')):
            info['reason'] = '平台售价缺失或币种不符'
            continue
        delta = suggested - Decimal(str(item['price']))
        info.update(advice='up' if delta > 0 else 'down' if delta < 0 else 'same', difference=money(abs(delta)))

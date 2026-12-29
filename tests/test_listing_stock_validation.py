"""批量校验包含缺库存商品时，不能清空另一行已经保存的目标库存。"""
import json

import pytest

from test_walmart_canada_publishing import ca_publishing, canada, vault, ready_ca, settings
from test_listing_price_review import amazon
from test_walmart_publishing import publishing
from test_giga_prelisting import warehouse


@pytest.mark.parametrize('quantity', [0, 10, 23])
def test_ca_selected_validation_preserves_manual_stock_on_other_sku(ca_publishing, quantity):
    """复现先填一行再校验整个批次：缺库存提示只能属于另一条 SKU。"""
    client, catalog, batch, base, _ = ca_publishing
    doc = ready_ca(ca_publishing)
    with catalog.connect() as db:
        basis = doc['basis']
        for item in basis['items']:
            for variant in item['variants']:
                variant['stock'] = None
                item['errors'].append(f"{variant['sku']}：库存缺失或不符合 0 / 10 规则，执行前需核验")
        db.execute('UPDATE walmart_listing_documents SET basis_json=?,validation_json=? WHERE batch_id=?',
                   (json.dumps(basis), '{}', batch['id']))
    doc = client.get(base).json()
    filled, missing = doc['rows'][:2]
    for row in doc['rows']:
        row.pop('target_stock', None)
    filled['target_stock'] = quantity
    response = client.patch(base, json={key: doc[key] for key in ('revision', 'version', 'rows')})
    assert response.status_code == 200, response.text
    saved = response.json()
    for _ in range(2):
        response = client.post(base + '/validate', json={
            'revision': saved['revision'], 'skus': [row['platform_sku'] for row in saved['rows']]})
        assert response.status_code == 200, response.text
        saved = response.json()
        by_sku = {row['platform_sku']: row for row in saved['rows']}
        assert by_sku[filled['platform_sku']]['target_stock'] == quantity
        assert by_sku[missing['platform_sku']].get('target_stock') is None
        report = saved['validation']['rows']
        assert not any(error['path'] == 'target_stock' for error in report[filled['platform_sku']]['errors'])
        assert any(error['path'] == 'target_stock' for error in report[missing['platform_sku']]['errors'])
    persisted = {row['platform_sku']: row for row in client.get(base).json()['rows']}
    assert persisted[filled['platform_sku']]['target_stock'] == quantity


def test_new_draft_defaults_and_generation_repairs_legacy_empty_stock(amazon):
    """未知库存不推定有货；刷新商品库后只补空值，保留已填零。"""
    from catalog.walmart_publishing import default_rows
    from catalog.listing_generation_jobs import start_job
    from test_listing_generation import AI
    client, catalog, _, _, batch, base, _ = amazon
    doc = client.get(base).json()
    for item in doc['basis']['items']:
        for variant in item['variants']:
            variant['stock'] = None
    assert all(row['target_stock'] == 0 for row in default_rows(doc['basis']))
    rows = doc['rows']
    rows[0]['target_stock'] = 0
    rows[1].pop('target_stock', None)
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_documents SET rows_json=?,basis_json=? WHERE batch_id=?',
                   (json.dumps(rows), json.dumps(doc['basis']), batch['id']))
    job = start_job(catalog, client.app.state.walmart_publisher, batch['id'], ai=AI(), schedule=False)
    stored = client.get(base).json()
    assert [row['target_stock'] for row in stored['rows']] == [0, 10]
    assert job['revision'] == stored['revision']


@pytest.mark.parametrize('manual', ['edit', 'draft_stock'])
def test_fill_restores_legacy_system_zero_after_keepa_but_preserves_manual_zero(amazon, manual):
    from catalog import keepa
    from catalog.listing_generation_jobs import start_job, run_job
    from catalog.source_capture import amazon_source, save_capture
    from test_keepa import response
    from test_listing_generation import AI
    from test_source_capture import page

    c, catalog, _, _, batch, base, remote = amazon
    doc = c.get(base).json()
    first, other = doc['rows']
    skus = [r['platform_sku'] for r in doc['rows']]
    if manual == 'edit':
        other['target_stock'] = 0
        c.patch(base, json={key: doc[key] for key in ('revision','version','rows')}).raise_for_status()
    else:
        c.patch(base+'/draft-stock', json=dict(revision=doc['revision'], skus=[skus[1]], quantity=0)).raise_for_status()
    variants = {v['platform_sku']: v for item in doc['basis']['items'] for v in item['variants']}
    with catalog.connect() as db:
        # 两种旧版误置零：未取得报价、或旧阈值将剩余 5 件判为低库存。后来又有 Keepa 补价。
        for row in doc['rows']:
            asin = variants[row['platform_sku']]['asin']
            args = (catalog, db, row['listing_id'], row['source_sku'], asin)
            url = 'https://www.amazon.com/dp/' + asin
            old = amazon_source(page(asin, '<div id="availability">In Stock</div>'), asin)
            old.pop('stock_state')
            if row is first:
                old.update(stock_state='low', availability='Only 5 left in stock')
            old['stock'] = '0'
            save_capture(*args, old, None, url, 'browser', sync_to_catalog=False)
            save_capture(*args, keepa.parse(response(asin), 'US', asin), None, url, 'keepa')
        first['target_stock'] = other['target_stock'] = 0
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?',
                   (json.dumps(doc['rows']), batch['id']))
    publisher, ai = c.app.state.walmart_publisher, AI()
    job = start_job(catalog, publisher, batch['id'], ai=ai, schedule=False, source_mode='fill')
    run_job(catalog, publisher, job['id'], ai)
    filled = c.get(base).json()
    assert [r['target_stock'] for r in filled['rows']] == [10, 0]
    assert all(v['stock_state'] == 'in' and v['price_source'] == 'KEEPA_NEW'
               for item in filled['basis']['items'] for v in item['variants'])
    refreshed = c.post(base+'/refresh-source', json={'revision': filled['revision']}).json()
    assert [r['target_stock'] for r in refreshed['rows']] == [10, 0]
    assert not remote.posts and not remote.stock

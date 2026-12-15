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
    """系统先保存默认 10，再创建 AI 任务；已手填的零不被默认值覆盖。"""
    from catalog.walmart_publishing import default_rows
    from catalog.listing_generation_jobs import start_job
    from test_listing_generation import AI
    client, catalog, _, _, batch, base, _ = amazon
    doc = client.get(base).json()
    for item in doc['basis']['items']:
        for variant in item['variants']:
            variant['stock'] = None
    assert all(row['target_stock'] == 10 for row in default_rows(doc['basis']))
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

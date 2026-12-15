"""区分从未进入店铺批次与尚无平台发布确认，防止重复选品。"""
import json

from catalog.prelisting import PlanInput, selected_rows
from test_prelisting import local, inputs, create, product
from test_product_filters import ids
from catalog.models import ImportBundle


def test_no_history_filter_matches_list_export_and_batch_selection(local):
    client, catalog = local
    assert ids(client, listed_store='no_history') == {'parent-0', 'parent-1', 'parent-2'}
    selected = next(p for p in catalog.export() if p['sku'] == 'parent-0')
    batch, _ = create(client, inputs(client, filters=None, listing_ids=[selected['id']]))
    expected = {'parent-1', 'parent-2'}
    assert ids(client, listed_store='no_history') == expected
    assert ids(client, listed_store='unlisted') == expected | {'parent-0'}
    for params in ({'listed_store': 'no_history'}, {'multi': json.dumps({'listed_store': ['no_history']})}):
        result = client.get('/api/products', params=params | {'page_size': 1}).json()
        assert result['total'] == 2 and len(result['items']) == 1
        assert ids(client, **params) == expected
        response = client.get('/api/export.csv', params=params)
        assert response.status_code == 200, response.text
        assert 'parent-0' not in response.text and 'parent-1' in response.text
        query = PlanInput.model_validate(inputs(client, filters=params))
        with catalog.connect() as db:
            assert {r['sku'] for r in selected_rows(catalog, db, query)} == expected
    # 取消或移入回收站也不能让“曾处理”变成“从未处理”。
    with catalog.connect() as db:
        db.execute("UPDATE prelisting_batches SET status='cancelled' WHERE id=?", (batch['id'],))
    assert ids(client, listed_store='no_history') == expected


def test_related_source_record_cannot_hide_previous_store_history(local):
    client, catalog = local
    selected = next(p for p in catalog.export() if p['sku'] == 'parent-0')
    create(client, inputs(client, filters=None, listing_ids=[selected['id']]))
    # 同一 ASIN 重新导入到另一来源模板，仍关联原主商品的处理历史。
    catalog.ingest(ImportBundle(namespace='test', label='another template', listings=[
        product(0, external_id='second-template', template='second-template', store='Other source', sku='duplicate-0')
    ]))
    assert 'duplicate-0' in ids(client)
    assert ids(client, listed_store='no_history') == {'parent-1', 'parent-2'}

"""旧批次读取及选中行校验不再复用 ERP 修改状态错误。"""
import copy
import json

from catalog.listing_legacy_status import LOCAL_EDIT_FLAG, current_report_hints
from catalog.walmart_publishing import document
from catalog.listing_prerequisites import validation_current
from test_walmart_publishing import publishing, ready
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault


def test_old_hints_preserve_real_errors_and_never_create_a_pass():
    original = {'id': 'old', 'current': True, 'valid_count': 0, 'rows': {
        'sku': {'valid': False, 'errors': [
            {'path': '', 'message': LOCAL_EDIT_FLAG},
            {'path': 'visible.color', 'message': '缺少颜色'},
            {'path': '', 'message': '来源 ASIN 不一致'},
        ]}}}
    saved = copy.deepcopy(original)
    cleaned = current_report_hints(original)
    assert original == saved
    assert cleaned['rows']['sku']['errors'] == saved['rows']['sku']['errors'][1:]
    assert not cleaned['current'] and not cleaned['rows']['sku']['valid']
    assert cleaned['rows']['sku']['diagnostic_only']


def test_old_source_error_does_not_void_other_skus(publishing):
    from test_walmart_publishing import send
    client, catalog, _, _, batch, base, remote = publishing
    doc = ready(publishing)
    good, old = [row['platform_sku'] for row in doc['rows']]
    with catalog.connect() as db:
        report=json.loads(document(db,batch['id'])['validation_json'])
        report['refresh_error']='商品库来源价格、库存或内容已变化，请刷新来源并重新校验'
        report['rows'][old].update(valid=False, errors=[{'path':'','message':report['refresh_error']}])
        db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',
                   (json.dumps(report), batch['id']))
    current=client.get(base).json()
    validation=current['validation']
    assert 'refresh_error' not in validation and validation['current']
    assert not validation['rows'][old]['valid'] and not validation['rows'][old]['errors']
    assert validation['valid_count']==1
    result=send(publishing,current,skus=[good])
    assert len(remote.feeds[result['feed_id']]['MPItem'])==1


def test_open_old_batch_clears_hints_without_fetch_or_generation(publishing):
    client, catalog, _, _, batch, base, remote = publishing
    doc = ready(publishing)
    skus = [row['platform_sku'] for row in doc['rows']]
    with catalog.connect() as db:
        stored = document(db, batch['id'])
        report = json.loads(stored['validation_json'])
        for row in report['rows'].values():
            row.update(valid=False, errors=[{'path': '', 'message': LOCAL_EDIT_FLAG}])
        report['valid_count'] = 0
        basis = json.loads(stored['basis_json'])
        item = next(item for item in basis['items'] if any(v['platform_sku'] == skus[0] for v in item['variants']))
        db.execute('INSERT INTO listing_preparation_blockers VALUES(?,?,?)',
                   (batch['id'], skus[0], json.dumps([{'path': '', 'message': LOCAL_EDIT_FLAG,
                                                      'source_digest': item['source_digest']}])) )
        db.execute('UPDATE walmart_listing_documents SET validation_json=? WHERE batch_id=?',
                   (json.dumps(report), batch['id']))
        bound = db.execute('SELECT * FROM walmart_accounts WHERE store_id=?', (doc['store']['id'],)).fetchone()
        assert not validation_current(db, stored, bound, report)
    calls = len(remote.calls)
    loaded = client.get(base).json()
    assert len(remote.calls) == calls
    assert loaded['rows'] == doc['rows']
    assert not loaded['validation']['current']
    assert all(not row['errors'] and not row['valid'] for row in loaded['validation']['rows'].values())
    # 只校验第一行时，另一行的旧提示也不应通过报告合并重新出现。
    response = client.post(base+'/validate', json={'revision': loaded['revision'], 'skus': skus[:1]})
    assert response.status_code == 200, response.text
    checked = response.json()['validation']
    assert checked['rows'][skus[0]]['valid']
    assert not checked['rows'][skus[1]]['errors']
    assert not checked['rows'][skus[1]]['valid']
    assert checked['rows'][skus[1]]['diagnostic_only']
    with catalog.connect() as db:
        assert db.execute('SELECT count(*) FROM listing_generation_jobs WHERE batch_id=?', (batch['id'],)).fetchone()[0] == 0

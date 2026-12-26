# 以单个 SKU 的失败、重试与部分提交推进审核队列，检验尚未提交的行与结果未知的行仍可区分。
"""Queue is a read projection; polling cannot submit feeds or change inventory."""
import json
import time
import pytest
from fastapi.testclient import TestClient
from catalog.app import create_app
from catalog.prelisting import encoded
from test_walmart_publishing import publishing, ready, send, submission
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault
from test_auth import team, login, ORIGIN, PASSWORD


# 查询审核列表并取得可断言的分页结果。
def queue(c, **params):
    response=c.get('/api/walmart-review',params=params)
    assert response.status_code==200,response.text
    return response.json()


# 在隔离库中构造特定的提交和平台反馈状态。
def outcome(catalog,aid,status,**extra):
    with catalog.connect() as db:
        a=db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?',(aid,)).fetchone()
        results={r['platform_sku']:dict(status=status,message='测试结果',errors=[])|extra for r in json.loads(a[0])}
        db.execute('UPDATE walmart_listing_attempts SET results_json=? WHERE id=?',(encoded(results),aid))


def test_every_status_counter_reconciles_with_submitted_sku_total(publishing):
    """状态计数覆盖每个 SKU；状态筛选和分页不能改变顶部统计范围。"""
    from catalog.walmart_review import LABELS
    c, catalog, _, _, _, _, _ = publishing
    attempt = send(publishing, ready(publishing))
    for state in LABELS:
        outcome(catalog, attempt['id'], state)
        all_rows = queue(c, page_size=1)
        assert set(all_rows['counts']) == set(LABELS)
        assert all_rows['total'] == sum(all_rows['counts'].values()) == 2
        assert all_rows['counts'][state] == 2
        assert len(all_rows['items']) == 1
        filtered = queue(c, status=state, page_size=1)
        assert filtered['counts'] == all_rows['counts']
        assert filtered['total'] == filtered['counts'][state]


# 提交、失败重试与发布后均保留批次，并更新各 SKU 的平台状态计数。
def test_submission_remains_visible_through_review_retry_and_publication(publishing):
    c,catalog,_,_,b,base,remote=publishing
    assert queue(c)['total']==0
    assert c.get('/api/prelisting/batches').json()['total']==1
    doc=ready(publishing);a=send(publishing,doc)
    assert c.get('/api/prelisting/batches').json()['total']==1
    processing=c.get('/api/prelisting/batches?status=processing').json()
    assert processing['total']==1 and processing['items'][0]['processing_count']==2
    rows=queue(c)
    assert rows['total']==2 and rows['counts']['processing']==2
    assert all(r['feed_id']==a['feed_id'] and r['batch_id']==b['id'] for r in rows['items'])
    outcome(catalog,a['id'],'failed',ingestion_status='DATA_ERROR')
    batches=c.get('/api/prelisting/batches',params={'status':'review_failed'}).json()
    assert batches['total']==1 and batches['items'][0]['review_failed_count']==2
    doc=ready(publishing);retry=send(publishing,doc)
    assert retry['id']!=a['id']
    assert c.get('/api/prelisting/batches').json()['total']==1
    assert queue(c,status='failed')['total']==0
    assert queue(c)['total']==2 and queue(c,history=True)['total']==4
    assert all(r['attempt_id']==retry['id'] for r in queue(c)['items'])
    assert queue(c,history=True,status='failed')['total']==2
    outcome(catalog,retry['id'],'published',stock_verified=True)
    assert queue(c,status='published')['total']==2
    assert c.get('/api/prelisting/batches').json()['total']==1
    published=c.get('/api/prelisting/batches?status=published').json()
    assert published['total']==1 and published['items'][0]['published_count']==2
    assert c.get('/api/prelisting/batches?status=processing').json()['total']==0


# 部分提交保留未选任务，未知结果不得标成失败。
def test_partial_submission_keeps_unsubmitted_work_and_unknown_is_not_failure(publishing):
    c,catalog,_,_,b,base,remote=publishing
    doc=ready(publishing);a=send(publishing,doc,skus=[doc['rows'][0]['platform_sku']])
    batches=c.get('/api/prelisting/batches').json()
    assert batches['total']==1 and batches['items'][0]['unsubmitted_count']==1
    assert queue(c)['total']==1
    outcome(catalog,a['id'],'unknown')
    assert c.get('/api/prelisting/batches?status=review_failed').json()['total']==0
    assert queue(c,status='unknown')['total']==1


def test_batch_status_filters_keep_mixed_rows_and_completed_history(publishing):
    """混合批次按最新 SKU 回执计数，筛选、搜索及分页不隐藏已提交记录。"""
    c,catalog,_,_,batch,base,_=publishing
    doc=ready(publishing)
    attempt=send(publishing,doc,skus=[doc['rows'][0]['platform_sku']])
    for state,field,filter_value in [
        ('queued','processing_count','processing'),
        ('unknown','unknown_count','unknown'),
        ('ingested','awaiting_publication_count','awaiting_publication'),
        ('stock_pending','awaiting_publication_count','awaiting_publication'),
        ('published','published_count',''),
    ]:
        outcome(catalog,attempt['id'],state)
        response=c.get('/api/prelisting/batches',params={'status':filter_value,'q':batch['id'],'page_size':1})
        assert response.status_code==200,response.text
        result=response.json()
        assert result['total']==1 and result['items'][0][field]==1
        assert result['items'][0]['unsubmitted_count']==1
        assert c.get('/api/prelisting/batches?status=unsubmitted').json()['total']==1
        assert c.get('/api/prelisting/batches?status=published').json()['total']==0
        beyond=c.get('/api/prelisting/batches',params={'q':batch['id'],'page_size':1,'page':2}).json()
        assert beyond['total']==1 and not beyond['items']


# 审核图按真实提交 SKU 匹配并保留历史。
def test_review_images_match_submitted_skus_and_preserve_history(publishing):
    c,catalog,_,_,b,base,remote=publishing
    attempt=send(publishing,ready(publishing))
    with catalog.connect() as db:
        submitted=json.loads(db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?',
                                       (attempt['id'],)).fetchone()[0])
        for index,row in enumerate(submitted):
            row['visible']['mainImageUrl']=f'https://example.com/submitted-{index}.jpg'
        db.execute('UPDATE walmart_listing_attempts SET rows_json=? WHERE id=?',
                   (encoded(submitted),attempt['id']))
    before=len(remote.calls)
    expected={r['platform_sku']:r['visible']['mainImageUrl'] for r in submitted}
    assert {r['platform_sku']:r['image_url'] for r in queue(c)['items']}==expected
    assert len(remote.calls)==before
    outcome(catalog,attempt['id'],'failed')
    send(publishing,ready(publishing))
    history=queue(c,history=True)['items']
    assert {r['platform_sku']:r['image_url'] for r in history if r['attempt_id']==attempt['id']}==expected
    with catalog.connect() as db:
        submitted[0]['visible'].pop('mainImageUrl')
        submitted[1]['visible']['mainImageUrl']=None
        db.execute('UPDATE walmart_listing_attempts SET rows_json=? WHERE id=?',
                   (encoded(submitted),attempt['id']))
    assert all(r['image_url']=='' for r in queue(c,history=True)['items'] if r['attempt_id']==attempt['id'])


# 列表筛选、分页和绑定隔离均只读本地状态。
def test_filters_pagination_binding_scopes_and_read_does_not_contact_platform(publishing):
    c,catalog,_,_,b,base,remote=publishing
    doc=ready(publishing);a=send(publishing,doc)
    before=len(remote.calls)
    row=queue(c,page_size=1)['items'][0]
    assert len(remote.calls)==before
    assert queue(c,page_size=1,page=2)['total']==2
    for text in (row['platform_sku'],row['source_sku'],row['feed_id'],b['id'],row['store_name']):
        assert queue(c,q=text)['total']>=1
    assert queue(c,q='does_not_exist')['total']==0
    assert queue(c,store_id=9999)['total']==0
    assert queue(c,status='published')['total']==0
    assert c.get('/api/walmart-review?status=invalid').status_code==422
    assert c.get('/api/walmart-review?q='+('a'*201)).status_code==422
    reopened=TestClient(create_app(catalog.path))
    assert queue(reopened)['total']==2
    with catalog.connect() as db:
        db.execute("UPDATE walmart_accounts SET partner_id='other' WHERE store_id=?",(a['store_id'],))
    assert not queue(c)['items'][0]['can_refresh']
    response=c.post(f"/api/walmart-review/attempts/{a['id']}/refresh")
    assert response.status_code==409
    assert len(remote.posts)==1


# 查询结果和查询失败都应保留原提交回执。
def test_readonly_poll_and_failed_poll_preserve_original_results(publishing):
    c,catalog,_,_,b,base,remote=publishing
    a=send(publishing,ready(publishing));before=catalog.export()
    response=c.post(f"/api/walmart-review/attempts/{a['id']}/refresh")
    assert response.status_code==200,response.text
    assert all(r['status']=='published' and not r['stock_verified'] and r['stock_message'] for r in response.json()['results'].values())
    assert not any(r.method=='PUT' for r in remote.calls)
    assert len(remote.posts)==1 and catalog.export()==before
    old=queue(c)['items'];remote.owner_override='wrong'
    assert c.post(f"/api/walmart-review/attempts/{a['id']}/refresh").status_code==400
    assert queue(c)['items']==old
    assert c.post('/api/walmart-review/attempts/missing/refresh').status_code==404


# 已保存的系统问题可回到预上架处理且不发起写入。
def test_saved_system_problem_returns_to_prelisting_without_remote_write(publishing):
    c,catalog,_,_,b,base,remote=publishing
    a=send(publishing,ready(publishing))
    outcome(catalog,a['id'],'ingested',published_status='SYSTEM_PROBLEM')
    before=len(remote.calls)
    result=queue(c,status='unpublished')
    assert result['total']==2 and queue(c,status='ingested')['total']==0
    assert all('发布异常' in r['message'] for r in result['items'])
    assert c.get('/api/prelisting/batches?status=review_failed').json()['total']==1
    doc=c.get(base).json()
    assert all(r['status']=='unpublished' for r in doc['results'].values())
    assert all(r['status']=='unpublished' for r in doc['attempts'][0]['results'].values())
    assert len(remote.calls)==before and len(remote.posts)==1


# 只读用户可看审核结果，仅管理员可请求平台刷新。
def test_viewer_read_and_admin_only_polling(publishing,monkeypatch):
    c,catalog,_,_,b,base,remote=publishing
    a=send(publishing,ready(publishing))
    monkeypatch.setenv('CATALOG_AUTH_ENABLED','1')
    monkeypatch.setenv('CATALOG_PUBLIC_ORIGIN',ORIGIN)
    app=create_app(catalog.path)
    app.state.auth.create_user('viewer',PASSWORD,role='viewer',temporary=False)
    client,viewer=login(app,'viewer')
    assert client.get('/api/walmart-review').status_code==200
    response=client.post(f"/api/walmart-review/attempts/{a['id']}/refresh",headers={'X-CSRF-Token':viewer.json()['csrf']})
    assert response.status_code==403


# 混合结果只解除失败项的锁定，成功项不被解锁。
def test_mixed_results_return_only_failed_count_without_unlocking_success(publishing):
    c,catalog,_,_,b,base,remote=publishing
    a=send(publishing,ready(publishing))
    with catalog.connect() as db:
        rows=json.loads(db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?',(a['id'],)).fetchone()[0])
        result={rows[0]['platform_sku']:dict(status='published',message='已发布',errors=[],stock_verified=True),
                rows[1]['platform_sku']:dict(status='failed',message='审核失败',errors=[dict(code='ERR',message='缺少颜色',original='Missing color')])}
        db.execute('UPDATE walmart_listing_attempts SET results_json=? WHERE id=?',(encoded(result),a['id']))
    batch=c.get('/api/prelisting/batches?status=review_failed').json()['items'][0]
    assert batch['review_failed_count']==1 and batch['unsubmitted_count']==0
    assert queue(c,status='published')['total']==1 and queue(c,status='failed')['total']==1
    failure=queue(c,status='failed')['items'][0]
    assert failure['errors'][0]['message']=='缺少颜色'
    doc=c.get(base).json()
    assert doc['results'][rows[0]['platform_sku']]['status']=='published'
    assert c.post(base+'/submit',json=__import__('test_walmart_publishing').submission(doc,skus=[rows[0]['platform_sku']])).status_code==409
    assert len(remote.posts)==1


# 同号商品可以属于两个店铺，按 SKU 单独去重会隐藏其中一个店铺的实际处理结果。
# 同 SKU 跨店展示独立，搜索串按字面匹配。
def test_same_sku_across_stores_never_collapses_and_search_is_literal(publishing):
    c,catalog,_,_,b,base,remote=publishing
    a=send(publishing,ready(publishing))
    with catalog.connect() as db:
        old=dict(db.execute('SELECT * FROM walmart_listing_attempts WHERE id=?',(a['id'],)).fetchone())
        sid=db.execute('SELECT id FROM listing_stores WHERE id<>? ORDER BY id LIMIT 1',(a['store_id'],)).fetchone()[0]
        old.update(id='other-store-attempt',store_id=sid,partner_id='different-partner',request_key='other-store-key')
        db.execute('INSERT INTO walmart_listing_attempts VALUES('+','.join('?' for _ in old)+')',tuple(old.values()))
    assert queue(c)['total']==4
    assert queue(c,store_id=sid)['total']==2
    assert all(r['store_id']==sid and not r['can_refresh'] for r in queue(c,store_id=sid)['items'])
    assert queue(c,q='%')['total']==0 and queue(c,q='_')['total']==0
    assert 'payload_json' not in str(queue(c)) and 'encrypted_credentials' not in str(queue(c))


# 过期库存提示不能遮盖平台发布状态。
@pytest.mark.parametrize('published', ['PUBLISHED', 'UNPUBLISHED', 'STAGE'])
def test_stale_stock_does_not_hide_platform_status(publishing, published):
    import httpx
    from catalog.walmart_publishing_client import WalmartPublishingClient
    c,catalog,_,_,_,base,remote=publishing
    a=send(publishing,ready(publishing))
    with catalog.connect() as db:
        records=db.execute('SELECT id,data_json FROM listings').fetchall()
        for record in records:
            value=json.loads(record['data_json']);value['observed_at']='2020-01-01T00:00:00+00:00'
            db.execute('UPDATE listings SET data_json=? WHERE id=?',(json.dumps(value),record['id']))
    original=remote.handler
    # 模拟远端查询返回新状态以检验旧库存提示的优先级。
    def handler(request):
        if request.url.path.startswith('/v3/items/') and request.url.path != '/v3/items/spec':
            sku=request.url.path.split('/')[-1]
            return httpx.Response(200,json={'ItemResponse':[{'sku':sku,'publishedStatus':published,
                'unpublishedReasons':{'reason':['Missing primary image']}}]})
        return original(request)
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(handler))
    for sync, path in enumerate((f"/api/walmart-review/attempts/{a['id']}/refresh", base+f"/attempts/{a['id']}/refresh")):
        response=c.post(path)
        assert response.status_code==200,response.text
        for result in response.json()['results'].values():
            assert result['published_status']==published
            # A staging response containing rejection reasons is not a clean pending result.
            assert result['status']=={'PUBLISHED':'published','UNPUBLISHED':'unpublished','STAGE':'unknown'}[published]
            assert result['stock_verified'] is bool(sync)
            assert '24 小时' not in result['stock_message']
            assert '过期' not in result['message']
            if published=='UNPUBLISHED': assert result['errors']
        if not sync:
            assert not any(r.method=='PUT' for r in remote.calls)
    assert remote.stock=={sku:10 for sku in a['skus']}
    assert len(remote.posts)==1
    assert all(r['stock_verified'] for r in queue(c)['items'])


# 预上架搜索也包含已准备的草稿字段。
def test_prelisting_search_includes_prepared_document_fields(publishing):
    c, catalog, _, _, batch, _, _ = publishing
    doc = ready(publishing)
    assert c.get('/api/prelisting/batches', params={'q': doc['rows'][0]['platform_sku']}).json()['total'] == 1
    rows = doc['rows']
    rows[0]['visible']['productName'] = 'Unique edited cabinet title'
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?',
                   (json.dumps(rows), batch['id']))
    response = c.get('/api/prelisting/batches', params={'q': 'Unique edited cabinet'})
    assert response.status_code == 200, response.text
    assert [r['id'] for r in response.json()['items']] == [batch['id']]

# 审核页按原尝试和单个 SKU 重试；双击、跨行或使用已有新回执的旧页面均不能多发 feed。
def test_pg_retry_scopes_history_but_checks_other_batches(publishing):
    from catalog.walmart_review import require_retryable_rows
    from fastapi import HTTPException
    _, catalog, _, _, batch, _, _ = publishing
    if not catalog.postgres:
        pytest.skip('PostgreSQL retry query')
    original = send(publishing, ready(publishing))
    sku = original['skus'][0]
    outcome(catalog, original['id'], 'failed')
    with catalog.connect() as db:
        def check():
            require_retryable_rows(db, True, batch['id'], original['store_id'],
                                   original['partner_id'], {sku: original['id']})
        db.execute("INSERT INTO prelisting_batches VALUES('other','other','','draft','','',NULL,'{}','{}')")
        # The unrelated partner's old payload must not even be decoded.
        db.execute("""INSERT INTO walmart_listing_attempts SELECT 'other','other',store_id,
            'unrelated',binding_revision,document_revision,'other',request_hash,state,'',
            'unreadable',rows_json,results_json,message,created_at,updated_at
            FROM walmart_listing_attempts WHERE id=?""", (original['id'],))
        check()
        db.execute("""UPDATE walmart_listing_attempts SET partner_id=?,created_at='9999',
            payload_json='{}' WHERE id='other'""", (original['partner_id'],))
        with pytest.raises(HTTPException) as stale:
            check()
        assert stale.value.status_code == 409


def test_retry_only_selected_failed_sku_and_reject_stale_action(publishing):
    c, catalog, _, _, _, base, remote = publishing
    original = send(publishing, ready(publishing))
    sku, sibling = original['skus']
    assert not any(row['can_retry'] for row in queue(c)['items'])
    platform_error = dict(code='EXT_SYSTEM_ERROR_67495100555860', message='沃尔玛系统处理异常',
                          original='There was an unexpected error. Please try to resubmit this item again.')
    outcome(catalog, original['id'], 'failed', ingestion_status='DATA_ERROR', errors=[platform_error])
    assert all(row['can_retry'] for row in queue(c)['items'])
    checked = c.post(base + '/validate', json={'revision': c.get(base).json()['revision'], 'skus': [sku]}).json()
    assert checked['validation']['rows'][sku]['valid']
    payload = submission(checked, skus=[sku], retry_attempt_id=original['id'])
    assert c.post(base + '/submit', json=payload | {'skus': [sku, sibling]}).status_code == 422
    assert c.post(base + '/submit', json=payload | {'retry_attempt_id': 'other-attempt'}).status_code == 409
    response = c.post(base + '/submit', json=payload)
    assert response.status_code == 200, response.text
    retry = response.json()
    assert retry['skus'] == [sku] and retry['id'] != original['id']
    assert c.post(base + '/submit', json=payload).json()['id'] == retry['id']
    assert len(remote.posts) == 2
    rows = {row['platform_sku']: row for row in queue(c)['items']}
    assert rows[sibling]['attempt_id'] == original['id'] and rows[sibling]['can_retry']
    assert rows[sku]['attempt_id'] == retry['id'] and not rows[sku]['can_retry']
    outcome(catalog, retry['id'], 'failed')
    checked = c.post(base + '/validate', json={'revision': checked['revision'], 'skus': [sku]}).json()
    assert checked['validation']['rows'][sku]['valid']
    stale = submission(checked, skus=[sku], retry_attempt_id=original['id'])
    assert c.post(base + '/submit', json=stale).status_code == 409
    assert len(remote.posts) == 2


def test_retry_only_conflicts_with_active_poll_for_selected_sku(publishing):
    """同店另一条回执同步时允许重试，覆盖目标 SKU 的同步仍保护刊登和店铺绑定。"""
    client, catalog, _, _, _, base, remote = publishing
    original = send(publishing, ready(publishing))
    first, second = original['skus']
    outcome(catalog, original['id'], 'failed')

    def retry_payload(sku):
        revision = client.get(base).json()['revision']
        response = client.post(base + '/validate', json={'revision': revision, 'skus': [sku]})
        assert response.status_code == 200, response.text
        return submission(response.json(), skus=[sku], retry_attempt_id=original['id'])

    first_retry = client.post(base + '/submit', json=retry_payload(first))
    assert first_retry.status_code == 200, first_retry.text
    payload = retry_payload(second)
    now = int(time.time())
    with catalog.connect() as db:
        for aid in (original['id'], first_retry.json()['id']):
            db.execute('INSERT INTO walmart_listing_polls VALUES(?,?,?)', (aid, 'test-poll', now))

    blocked = client.post(base + '/submit', json=payload)
    assert blocked.status_code == 409 and second in blocked.json()['detail']
    assert len(remote.posts) == 2
    store_id = original['store_id']
    unbind = client.post(f'/api/walmart/accounts/{store_id}/unbind', json={'revision': 1})
    assert unbind.status_code == 409 and '同步' in unbind.json()['detail']

    # 原始的多 SKU 回执已超时，第一件商品的新回执仍在同步。
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_polls SET started_at=? WHERE attempt_id=?',
                   (now - 181, original['id']))
    submitted = client.post(base + '/submit', json=payload)
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()['skus'] == [second] and len(remote.posts) == 3
    assert client.post(base + '/submit', json=payload).json()['id'] == submitted.json()['id']
    assert len(remote.posts) == 3


# 同一回执同时含可重试的系统故障与可修正的资料错误时，后者继续逐字段阻止提交。
def test_retry_keeps_actionable_field_error(publishing):
    c, catalog, _, _, _, base, remote = publishing
    original = send(publishing, ready(publishing))
    outcome(catalog, original['id'], 'failed', ingestion_status='DATA_ERROR', errors=[
        dict(code='EXT_SYSTEM_ERROR_123', message='沃尔玛系统异常', original='Please resubmit this item.'),
        dict(code='REQUIRED', message='请修正商品名', original='Invalid productName'),
    ])
    sku = original['skus'][0]
    checked = c.post(base + '/validate', json={'revision': c.get(base).json()['revision'], 'skus': [sku]}).json()
    result = checked['validation']['rows'][sku]
    assert not result['valid'] and any(issue['path'] == 'visible.productName' for issue in result['errors'])
    assert len(remote.posts) == 1


def test_spu_count_groups_variants_across_status_pages_and_retries(publishing):
    """状态和分页不拆分主商品，搜索结果及历史重试使用相同分组。"""
    c, catalog, _, _, _, _, _ = publishing
    assert queue(c)['spu_count'] == 0
    first = send(publishing, ready(publishing))
    outcome(catalog, first['id'], 'failed')
    second = send(publishing, ready(publishing))
    with catalog.connect() as db:
        for attempt in (first, second):
            rows = json.loads(db.execute('SELECT rows_json FROM walmart_listing_attempts WHERE id=?',
                                         (attempt['id'],)).fetchone()[0])
            rows[1]['listing_id'] = rows[0]['listing_id']
            db.execute('UPDATE walmart_listing_attempts SET rows_json=? WHERE id=?',
                       (encoded(rows), attempt['id']))
    for params in ({'page_size': 1, 'page': 2}, {'q': rows[1]['platform_sku']}, {'history': True}):
        assert queue(c, **params)['spu_count'] == 1
    assert queue(c, history=True)['total'] == 4
    assert queue(c, q='does_not_exist')['spu_count'] == 0


def test_submitter_filter_scopes_counts_spu_search_and_pagination(publishing):
    """不同提交人的 SKU、SPU 和分页总数使用同一个筛选范围。"""
    c,catalog,_,_,_,_,_=publishing
    doc=ready(publishing)
    first=send(publishing,doc,skus=[doc['rows'][0]['platform_sku']])
    second=send(publishing,ready(publishing),skus=[doc['rows'][1]['platform_sku']])
    with catalog.connect() as db:
        for attempt,actor in [(first,101),(second,202)]:
            db.execute('UPDATE walmart_submit_queue SET actor_id=? WHERE attempt_id=?',(actor,attempt['id']))
    outcome(catalog,first['id'],'failed')
    outcome(catalog,second['id'],'published')
    mine=queue(c,submitter_id=101,page_size=1)
    assert mine['total']==1 and mine['spu_count']==1
    assert mine['counts']['failed']==1 and mine['counts']['published']==0
    assert mine['items'][0]['attempt_id']==first['id']
    assert queue(c,submitter_id=202)['items'][0]['attempt_id']==second['id']
    assert queue(c,submitter_id=101,page_size=1,page=2)['items']==[]
    assert queue(c,submitter_id=101,status='published')['total']==0
    assert queue(c,submitter_id=101,q=second['skus'][0])['total']==0
    assert queue(c,submitter_id=999)['total']==0
    assert queue(c,submitter_id=0)['total']==2
    assert c.get('/api/walmart-review?submitter_id=-1').status_code==422


def test_submitter_filter_recovers_legacy_actor_without_using_poll_actor(publishing):
    """历史提交从提交审计恢复归属，后续查询人的身份不能抢占该记录。"""
    c,catalog,_,_,_,_,_=publishing
    attempt=send(publishing,ready(publishing))
    with catalog.connect() as db:
        db.execute('DELETE FROM walmart_submit_queue WHERE attempt_id=?',(attempt['id'],))
        db.execute('UPDATE walmart_listing_events SET actor_id=? WHERE details_json LIKE ?',
                   (101,'%'+attempt['id']+'%'))
        db.execute('UPDATE listing_result_tasks SET actor_id=? WHERE attempt_id=?',(202,attempt['id']))
    assert queue(c,submitter_id=101)['total']==2
    assert queue(c,submitter_id=202)['total']==0
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_events SET actor_id=NULL WHERE details_json LIKE ?',
                   ('%'+attempt['id']+'%',))
    assert queue(c,submitter_id=101)['total']==0
    assert queue(c)['total']==2


def test_submitter_filter_keeps_global_latest_when_other_member_retries(publishing):
    """先判断最新回执再筛提交人，避免旧失败被误显示为可重试。"""
    c,catalog,_,_,_,_,_=publishing
    first=send(publishing,ready(publishing))
    outcome(catalog,first['id'],'failed')
    retry=send(publishing,ready(publishing))
    with catalog.connect() as db:
        for attempt,actor in [(first,101),(retry,202)]:
            db.execute('UPDATE walmart_submit_queue SET actor_id=? WHERE attempt_id=?',(actor,attempt['id']))
    assert queue(c,submitter_id=101)['total']==0
    historical=queue(c,submitter_id=101,history=True)
    assert historical['total']==2
    assert all(not row['is_latest'] and not row['can_retry'] for row in historical['items'])
    assert queue(c,submitter_id=202)['total']==2


@pytest.mark.parametrize('feed_size', [1, 5])
def test_bulk_retry_accepts_per_sku_attempts_and_queues_small_feeds(publishing, monkeypatch, feed_size):
    """审核页多 SKU 重试应按映射核对原记录，再按小批设置入队且保持幂等。"""
    client,catalog,_,_,_,base,remote=publishing
    original=send(publishing,ready(publishing))
    outcome(catalog,original['id'],'failed')
    checked=ready(publishing)
    monkeypatch.setenv('CATALOG_WALMART_FEED_SIZE', str(feed_size))
    payload=submission(checked,retry_attempts={sku:original['id'] for sku in original['skus']})
    response=client.post(base+'/submit',json=payload)
    assert response.status_code==200,response.text
    retry=response.json()
    parts=retry['parts']
    assert [len(part['skus']) for part in parts]==([1,1] if feed_size==1 else [2])
    assert {sku for part in parts for sku in part['skus']}==set(original['skus'])
    assert all(part['state'] in ('processing','queued') for part in parts)
    calls=len(remote.posts)
    repeated=client.post(base+'/submit',json=payload)
    assert repeated.status_code==200 and repeated.json()['id']==retry['id']
    assert len(remote.posts)==calls
    # 使用新请求键重放旧审核记录应被拒绝，不能绕过“最新失败尝试”检查。
    stale=client.post(base+'/submit',json=payload|{'request_key':str(__import__('uuid').uuid4())})
    assert stale.status_code==409
    assert len(remote.posts)==calls


def test_bulk_retry_requires_complete_mapping_and_supports_different_attempts(publishing):
    """同批商品可以来自不同原始尝试，但每个 SKU 都必须精确匹配最新失败记录。"""
    client,catalog,_,_,_,base,remote=publishing
    original=send(publishing,ready(publishing))
    first,second=original['skus']
    outcome(catalog,original['id'],'failed')
    single=send(publishing,ready(publishing),skus=[first],retry_attempt_id=original['id'])
    outcome(catalog,single['id'],'failed')
    checked=ready(publishing)
    attempts={first:single['id'],second:original['id']}
    payload=submission(checked,retry_attempts=attempts)
    calls=len(remote.posts)
    for changes,expected in [
        ({'retry_attempts':{first:single['id']}},422),
        ({'retry_attempts':attempts|{'foreign-sku':original['id']}},422),
        ({'retry_attempt_id':original['id']},422),
        ({'retry_attempts':{first:original['id'],second:original['id']}},409),
    ]:
        response=client.post(base+'/submit',json=payload|changes)
        assert response.status_code==expected,response.text
        assert len(remote.posts)==calls
    response=client.post(base+'/submit',json=payload)
    assert response.status_code==200,response.text
    assert set(response.json()['skus'])=={first,second}


def test_retry_validation_survives_nonsemantic_poll_updates(publishing):
    """轮询只更新展示文字和库存回执时，不应让刚完成的单件重试校验失效。"""
    client,catalog,_,_,_,base,remote=publishing
    original=send(publishing,ready(publishing))
    sku=original['skus'][0]
    issue=dict(code='EXT_SYSTEM_ERROR_67495100555860',message='沃尔玛临时异常',
               original='Unexpected error. Please resubmit this item.')
    outcome(catalog,original['id'],'failed',ingestion_status='DATA_ERROR',errors=[issue])
    checked=client.post(base+'/validate',json={'revision':client.get(base).json()['revision'],'skus':[sku]}).json()
    assert checked['validation']['rows'][sku]['valid']
    # 后台轮询可能刷新消息或库存核验标记，但最新尝试和可重试原因均未改变。
    outcome(catalog,original['id'],'failed',ingestion_status='DATA_ERROR',errors=[issue],
            message='结果已再次核对',stock_verified=True,stock_message='库存已核验',
            publication_checks=[{'endpoint':'item','checked_at':'2026-12-09T04:00:00Z','reasons':[]}])
    payload=submission(checked,skus=[sku],retry_attempt_id=original['id'])
    response=client.post(base+'/submit',json=payload)
    assert response.status_code==200,response.text
    assert len(remote.posts)==2


def test_retry_validation_expires_when_latest_feedback_reason_changes(publishing):
    """原审核原因或状态改变仍必须重新校验，不能沿用旧的通过结论。"""
    client,catalog,_,_,_,base,remote=publishing
    original=send(publishing,ready(publishing))
    sku=original['skus'][0]
    first=dict(code='EXT_SYSTEM_ERROR_67495100555860',message='临时异常',
               original='Unexpected error. Please resubmit this item.')
    outcome(catalog,original['id'],'failed',ingestion_status='DATA_ERROR',errors=[first])
    checked=client.post(base+'/validate',json={'revision':client.get(base).json()['revision'],'skus':[sku]}).json()
    changed=dict(code='REQUIRED',message='商品名无效',original='Invalid productName')
    outcome(catalog,original['id'],'failed',ingestion_status='DATA_ERROR',errors=[changed])
    payload=submission(checked,skus=[sku],retry_attempt_id=original['id'])
    response=client.post(base+'/submit',json=payload)
    assert response.status_code==409 and '重新校验' in response.json()['detail']
    assert len(remote.posts)==1


def test_replaced_validation_reports_safe_conflict_and_latest_proof_can_submit(publishing):
    """另一轮校验替换凭据时明确返回未提交，使用新凭据仍只创建一次重试。"""
    c, catalog, _, _, _, base, remote = publishing
    original = send(publishing, ready(publishing))
    outcome(catalog, original['id'], 'failed', ingestion_status='SYSTEM_ERROR')
    sku = original['skus'][0]
    data = {'revision': c.get(base).json()['revision'], 'skus': [sku]}
    old = c.post(base + '/validate', json=data).json()
    fresh = c.post(base + '/validate', json={'revision': old['revision'], 'skus': [sku]}).json()
    response = c.post(base + '/submit', json=submission(old, skus=[sku], retry_attempt_id=original['id']))
    assert response.status_code == 409
    assert response.json()['detail'] == '校验凭据已被另一轮校验替换，未提交，请重新校验'
    assert len(remote.posts) == 1
    response = c.post(base + '/submit', json=submission(fresh, skus=[sku], retry_attempt_id=original['id']))
    assert response.status_code == 200
    assert len(remote.posts) == 2


def test_feedback_conflict_can_revalidate_but_changed_reason_remains_checked(publishing):
    """平台新增错误先使旧凭据过期，重新校验不能绕过新增必填项错误。"""
    c, catalog, _, _, _, base, remote = publishing
    original = send(publishing, ready(publishing))
    outcome(catalog, original['id'], 'failed', ingestion_status='SYSTEM_ERROR')
    sku = original['skus'][0]
    checked = c.post(base + '/validate', json={'revision': c.get(base).json()['revision'], 'skus': [sku]}).json()
    outcome(catalog, original['id'], 'failed', ingestion_status='DATA_ERROR',
            errors=[{'code':'REQUIRED','message':'缺少属性','original':'Missing required manufacturerPartNumber'}])
    response = c.post(base + '/submit', json=submission(checked, skus=[sku], retry_attempt_id=original['id']))
    assert response.status_code == 409
    assert response.json()['detail'] == '审核反馈已更新，未提交，请重新校验'
    assert len(remote.posts) == 1
    fresh = c.post(base + '/validate', json={'revision': checked['revision'], 'skus': [sku]}).json()
    assert not fresh['validation']['rows'][sku]['valid']

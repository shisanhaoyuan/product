"""显式重试允许原资料再次提交，历史反馈不再成为本地修改门槛。"""
import json
import pytest
from catalog.giga import sync_page
from catalog.listing_submit_queue import tick
from test_walmart_publishing import publishing, ready, send, submission
from test_walmart_review import outcome
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault
from test_walmart_canada_publishing import ca_publishing, ready_ca
from test_giga_canada import canada


@pytest.mark.parametrize('market', ['US', 'CA'])
@pytest.mark.parametrize('batch_retry', [False, True])
@pytest.mark.parametrize('status,error', [
    ('failed', {'code': 'REQUIRED', 'message': '商品名有误', 'original': 'Invalid productName'}),
    ('failed', {'code': 'OTHER', 'message': '其他资料错误', 'original': 'Invalid item data'}),
    ('unpublished', {'code': 'ERR_EXT_DATA_0101149', 'message': '主图失败', 'original': 'Main image URL setup failed.'}),
])
def test_unchanged_retry_submits_without_historical_feedback_gate(request, monkeypatch, market, batch_retry, status, error):
    """单件和批量都沿用现有商品，图片重检繁忙也不会阻止显式重试。"""
    monkeypatch.setenv('CATALOG_WALMART_FEED_INTERVAL', '0')
    if market == 'CA':
        env = request.getfixturevalue('ca_publishing')
        c, catalog, _, base, remote = env
        response = c.post(base + '/submit', json=submission(ready_ca(env)))
        assert response.status_code == 200, response.text
        original = response.json()
    else:
        env = request.getfixturevalue('publishing')
        c, catalog, _, _, _, base, remote = env
        original = send(env, ready(env))
    outcome(catalog, original['id'], status, ingestion_status='DATA_ERROR', errors=[error])
    before = c.get(base).json()
    selected = original['skus'] if batch_retry else original['skus'][:1]
    def forbidden(*args, **kwargs):
        raise AssertionError('Explicit retry must not trigger AI or image rechecks')
    monkeypatch.setattr('catalog.listing_media_diagnostics.recheck_failed_images', forbidden)
    monkeypatch.setattr('catalog.listing_generation_jobs.start_job', forbidden)
    checked = c.post(base + '/validate', json={'revision': before['revision'], 'skus': selected,
                                              'take_over_waiting_repair': True, 'retry_unchanged': True})
    assert checked.status_code == 200, checked.text
    doc = checked.json()
    assert doc['rows'] == before['rows']
    assert all(doc['validation']['rows'][sku]['valid'] for sku in selected), doc['validation']
    assert not any(sku in doc['validation']['image_rechecks'] for sku in selected)
    retry = {'retry_attempts': {sku: original['id'] for sku in selected}} if batch_retry else {'retry_attempt_id': original['id']}
    payload = submission(doc, skus=selected, **retry)
    response = c.post(base + '/submit', json=payload)
    assert response.status_code == 200, response.text
    assert response.json()['id'] != original['id']
    assert len(remote.posts) == 2
    # 相同请求幂等；历史错误保留，重试不会抹掉旧回执。
    assert c.post(base + '/submit', json=payload).json()['id'] == response.json()['id']
    assert len(remote.posts) == 2
    with catalog.connect() as db:
        old = json.loads(db.execute('SELECT results_json FROM walmart_listing_attempts WHERE id=?', (original['id'],)).fetchone()[0])
        assert old[selected[0]]['errors'] == [error]
        assert db.execute('SELECT count(*) FROM listing_generation_jobs').fetchone()[0] == 0


@pytest.mark.parametrize('selected_sources', [('W2',), ('W1',), ('W1', 'W2')])
def test_retry_uses_saved_draft_when_catalog_changes(publishing, selected_sources, monkeypatch):
    monkeypatch.setenv('CATALOG_WALMART_FEED_INTERVAL', '90')
    c, catalog, fake, settings, _, base, remote = publishing
    original = send(publishing, ready(publishing))
    outcome(catalog, original['id'], 'unpublished', errors=[
        {'code': '', 'original': 'This item is missing a primary image.', 'message': '缺少主图'}])
    draft = c.get(base).json()
    rows = [row for row in draft['rows'] if row['source_sku'] in selected_sources]
    selected = [row['platform_sku'] for row in rows]
    rows[0]['orderable']['price'] = 91.99
    rows[0]['visible']['mainImageUrl'] = 'https://example.com/replacement.jpg'
    saved = c.patch(base, json={k: draft[k] for k in ('revision', 'version', 'rows')}).json()
    fake.prices[0]['price'] = '70'
    sync_page(catalog, settings, 1, client=fake)
    params = {'revision': saved['revision'], 'skus': selected}
    standard = c.post(base + '/validate', json=params)
    assert standard.status_code == 200 and standard.json()['basis'] == saved['basis']
    checked = c.post(base + '/validate', json=params | {'retry_unchanged': True, 'take_over_waiting_repair': True})
    assert checked.status_code == 200, checked.text
    doc = checked.json()
    assert doc['validation']['current'] and doc['basis'] == saved['basis']
    assert doc['rows'] == saved['rows']
    fake.stock[1]['sellerInventoryInfo']['sellerAvailableInventory'] = 0
    sync_page(catalog, settings, 1, client=fake)
    # 这份校验只允许重试指定的原提交，不授权普通提交或过期重试。
    payload = submission(doc, skus=selected)
    assert c.post(base + '/submit', json=payload).status_code == 409
    assert c.post(base + '/submit', json=payload | {'retry_attempts': dict.fromkeys(selected, 'stale')}).status_code == 409
    assert len(remote.posts) == 1
    retry = ({'retry_attempt_id': original['id']} if len(selected) == 1
             else {'retry_attempts': dict.fromkeys(selected, original['id'])})
    sent = send(publishing, doc, skus=selected, **retry)
    assert sent['state'] == 'queued'
    with catalog.connect() as db:
        db.execute('UPDATE walmart_submit_queue SET blocked_until=0 WHERE attempt_id=?', (original['id'],))
    tick(c.app)
    assert len(remote.posts) == 2
    items = {i['Orderable']['sku']: i for i in remote.feeds['feed-2']['MPItem']}
    assert set(items) == set(selected)
    item = items[selected[0]]
    assert item['Orderable']['price'] == 91.99
    assert item['Visible']['Chairs']['mainImageUrl'] == 'https://example.com/replacement.jpg'
    assert all(i['Orderable']['inventory'][0]['quantity'] == 10 for i in items.values())

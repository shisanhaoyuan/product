import pytest

from catalog.walmart_publication import publication_result


REASON = ('This item has been unpublished due to item content quality. '
          'To republish this item, please make sure you have the appropriate Product Type selected.')


@pytest.mark.parametrize('reasons', [
    {'reason': [REASON]}, {'reason': REASON}, REASON,
    [{'code': 'CONTENT_QUALITY', 'description': REASON}],
    {'reason': {'code': 'CONTENT_QUALITY', 'message': REASON}},
])
def test_system_problem_preserves_content_quality_reason(reasons):
    result = publication_result({'publishedStatus': 'SYSTEM_PROBLEM', 'unpublishedReasons': reasons})
    assert result['status'] == 'unpublished'
    assert result['published_status'] == 'SYSTEM_PROBLEM'
    assert result['errors'][0]['original'] == REASON
    assert '内容质量' in result['errors'][0]['message']


@pytest.mark.parametrize('status,expected', [
    ('PUBLISHED', 'published'), ('UNPUBLISHED', 'unpublished'),
    ('SYSTEM_PROBLEM', 'unpublished'), ('IN_PROGRESS', 'ingested'),
    ('READY_TO_PUBLISH', 'ingested'), ('unexpected', 'unknown'), (None, 'unknown'),
])
def test_publication_status_is_not_inferred_from_feed_success(status, expected):
    result = publication_result({'publishedStatus': status})
    assert result['status'] == expected
    if status == 'SYSTEM_PROBLEM':
        assert '未提供具体原因' in result['message']


def test_reason_code_is_preserved():
    result = publication_result({'publishedStatus': 'UNPUBLISHED', 'unpublishedReasons': {
        'reason': {'code': 'CONTENT_QUALITY', 'description': REASON}}})
    assert result['errors'][0]['code'] == 'CONTENT_QUALITY'


@pytest.mark.parametrize('value', [
    {'reasonCode': 'CONTENT_QUALITY', 'reasonDescription': REASON},
    {'reasonCode': 'CONTENT_QUALITY', 'reason': REASON},
    {'code': 'CONTENT_QUALITY', 'description': REASON, 'reasons': []},
])
def test_nested_or_alternate_reason_keeps_code_and_description(value):
    from catalog.walmart_publication import publication_errors
    errors = publication_errors(value)
    assert len(errors) == 1
    assert errors[0]['code'] == 'CONTENT_QUALITY'
    assert errors[0]['original'] == REASON


def test_code_only_detail_still_checks_list_and_records_exact_reason_fields():
    from types import SimpleNamespace
    from catalog.walmart_publication import lookup_publication
    detail = {'sku': 'target', 'publishedStatus': 'SYSTEM_PROBLEM', 'unpublishedReasons': {'code': 'CONTENT_QUALITY'}}
    listing = {**detail, 'unpublishedReasons': {'reasonCode': 'CONTENT_QUALITY', 'reasonDescription': REASON}}
    remote = SimpleNamespace(item=lambda sku: {'ItemResponse': [detail]}, items=lambda cursor, sku: {'ItemResponse': [listing]})
    result = lookup_publication(remote, 'target', [], {})
    assert any(error['original'] == REASON for error in result['errors'])
    assert [check['endpoint'] for check in result['publication_checks']] == ['item', 'items']
    assert result['publication_checks'][1]['reasons'] == listing['unpublishedReasons']
    assert all(check['sku'] == 'target' and check['checked_at'] for check in result['publication_checks'])


def test_missing_or_unrecognized_reason_is_visible_without_inventing_a_cause():
    from types import SimpleNamespace
    from catalog.walmart_publication import lookup_publication
    remote = SimpleNamespace(
        item=lambda sku: {'ItemResponse': [{'sku': sku, 'publishedStatus': 'SYSTEM_PROBLEM'}]},
        items=lambda cursor, sku: {'ItemResponse': [{'sku': sku, 'publishedStatus': 'SYSTEM_PROBLEM', 'unpublishedReasons': {'unrecognized': REASON}}]})
    result = lookup_publication(remote, 'target', [], {})
    assert result['errors'] == []
    assert result['publication_checks'][0]['reason_present'] is False
    assert result['publication_checks'][1]['reasons']['unrecognized'] == REASON


def test_list_status_conflict_and_sibling_reasons_are_not_used_as_confirmed_cause():
    from types import SimpleNamespace
    from catalog.walmart_publication import lookup_publication
    detail = {'sku': 'target', 'publishedStatus': 'SYSTEM_PROBLEM'}
    remote = SimpleNamespace(item=lambda sku: {'ItemResponse': [detail]},
        items=lambda cursor, sku: {'ItemResponse': [{'sku': sku, 'publishedStatus': 'PUBLISHED'}]})
    result = lookup_publication(remote, 'target', [], {})
    assert result['errors'] == [] and '状态不同' in result['message']
    assert result['publication_checks'][1]['published_status'] == 'PUBLISHED'
    remote.items = lambda cursor, sku: {'ItemResponse': [{'sku': 'sibling', 'publishedStatus': 'SYSTEM_PROBLEM', 'unpublishedReasons': REASON}]}
    result = lookup_publication(remote, 'target', [], {})
    assert result['errors'] == []
    assert 'error' in result['publication_checks'][1]
    assert 'reasons' not in result['publication_checks'][1]


# 平台查询可能只给状态。
# 详情与列表都缺文字时，仍需保留能归属该 SKU 的已有原因。
# 两个读取入口都无错误文本时保留 SKU 的 feed 错误和先前原因。
def test_unpublished_retains_sku_feed_error_and_previous_reason_when_both_reads_omit_text():
    from types import SimpleNamespace
    from catalog.walmart_publication import lookup_publication
    response = {'ItemResponse':[{'sku':'target','publishedStatus':'UNPUBLISHED'}]}
    remote = SimpleNamespace(item=lambda sku: response, items=lambda cursor, sku: response)
    issue = {'code':'IMAGE','original':'Missing primary image','message':'缺少主图'}
    current = lookup_publication(remote, 'target', [issue], {})
    assert current['errors'] == [issue]
    assert '未提供具体原因' not in current['message']
    later = lookup_publication(remote, 'target', [], current)
    assert later['errors'] == [issue] and '此前' in later['message']

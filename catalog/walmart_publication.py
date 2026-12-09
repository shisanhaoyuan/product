# 分开记录 feed 处理与商品发布结果。
# 成功接收 feed 后仍需按商品查询发布状态和未发布原因。
"""Publication state is independent of feed ingestion and inventory success."""
from datetime import datetime, timezone
from .walmart_listing_schema import upstream_reason
from .walmart_publishing_client import ItemLookupNotFound
from .walmart_client import WalmartError

# 只有这些明确的逐件结果允许审核页重试，变体组也使用同一套判定。
RETRYABLE_STATUSES = frozenset({'failed', 'rejected', 'unpublished'})


# 从平台未发布原因中取出代码及说明，供审核页定位问题。
def publication_errors(value):
    """Accept string, singleton object and list reason envelopes without losing codes."""
    if isinstance(value, list):
        return [error for item in value for error in publication_errors(item)]
    if isinstance(value, str):
        return upstream_reason([{'description': value}]) if value.strip() else []
    if isinstance(value, dict):
        description = value.get('description') or value.get('message') or value.get('reasonDescription') or ''
        code = value.get('code') or value.get('reasonCode') or ''
        found = []
        if isinstance(description, str) and description.strip():
            found.extend(upstream_reason([{'code': code, 'description': description}]))
        for key in ('reason', 'reasons', 'error', 'errors'):
            if key in value:
                for child in publication_errors(value[key]):
                    if code and not child['code']:
                        child = upstream_reason([{'code': code, 'description': child['original']}])[0]
                    found.append(child)
        if found:
            return list({(e['code'], e['original']): e for e in found}.values())
        if code:
            return upstream_reason([{'code': code, 'description': description}])
    return []


def publication_result(item, feed_errors=()):
    raw = item.get('publishedStatus')
    published = raw.strip().upper() if isinstance(raw, str) else ''
    errors = publication_errors(item.get('unpublishedReasons'))
    if published == 'PUBLISHED':
        status, message, errors = 'published', '沃尔玛已确认商品发布成功', []
    elif published in ('UNPUBLISHED', 'SYSTEM_PROBLEM'):
        status = 'unpublished'
        errors = list({(e['code'], e['original']): e for e in [*errors, *feed_errors]}.values())
        message = ('沃尔玛返回发布异常（SYSTEM_PROBLEM），不是待审核；请核对平台退回原因'
                   if published == 'SYSTEM_PROBLEM' else '沃尔玛确认商品未发布，请处理平台退回原因')
        if not errors:
            message += '。本次 API 未提供具体原因，请在卖家中心查看'
    elif published in ('IN_PROGRESS', 'READY_TO_PUBLISH', 'STAGE') and not errors:
        status, message = 'ingested', '商品资料处理成功，等待平台发布'
    else:
        status, message = 'unknown', '资料已接收，但发布状态尚未确认'
        if published:
            message += '（平台原始状态：' + published + '）'
    return dict(status=status, message=message, errors=errors, published_status=published)


def matching_item(response, sku, *, listing=False):
    rows = response.get('ItemResponse', response.get('responseRecord', []))
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise WalmartError('商品状态查询响应格式异常')
    matches = [row for row in rows if isinstance(row, dict) and row.get('sku') == sku]
    if len(matches) != 1 or (not listing and len(rows) != 1):
        raise WalmartError('查询未返回唯一匹配的店铺 SKU')
    return matches[0]


def lookup_publication(remote, sku, feed_errors, previous):
    missing = None
    result = None
    checks = []

    def evidence(endpoint, item):
        """只保存已精确匹配 SKU 的发布字段，供用户区分缺失、未解析及接口冲突。"""
        checks.append(dict(endpoint=endpoint, checked_at=datetime.now(timezone.utc).isoformat(),
            sku=sku, published_status=item.get('publishedStatus'),
            reason_present='unpublishedReasons' in item,
            reasons=item.get('unpublishedReasons')))

    def finish(value):
        return value | {'publication_checks': checks}

    try:
        item = matching_item(remote.item(sku), sku)
        evidence('item', item)
        result = publication_result(item, feed_errors)
        # 只有代码而无说明时仍补查列表；代码存在不代表拿到了具体原因。
        if result['status'] != 'unpublished' or any(
                error['original'].strip() for error in publication_errors(item.get('unpublishedReasons'))):
            return finish(result)
    except ItemLookupNotFound as exc:
        missing = exc
        checks.append(dict(endpoint='item', checked_at=datetime.now(timezone.utc).isoformat(), error=str(exc)))

    # Both global endpoints document unpublishedReasons; query the list only
    # when detail is absent or omits its reasons. Never use a sibling's row.
    try:
        item = matching_item(remote.items('', sku=sku), sku, listing=True)
        evidence('items', item)
        listed = publication_result(item, feed_errors)
        if result is None or listed['published_status'] == result['published_status']:
            if result is not None:
                listed['errors'] = list({(e['code'], e['original']): e for e in [*result['errors'], *listed['errors']]}.values())
                if listed['errors']:
                    listed['message'] = '沃尔玛确认商品未发布，请查看下方平台返回原因'
            result = listed
        else:
            result['message'] += '。商品列表与详情返回的发布状态不同，请稍后再查询'
    except WalmartError as exc:
        checks.append(dict(endpoint='items', checked_at=datetime.now(timezone.utc).isoformat(), error=str(exc)))
        if result is None:
            raise WalmartError(f'{missing}；按 SKU 查询商品列表也未核实：{exc}') from None
        result['message'] = '沃尔玛确认商品未发布。补查商品列表时未能核实下架原因：' + str(exc)
    if (result['status'] == 'unpublished' and not result['errors'] and previous.get('errors')
            and previous.get('published_status') == result['published_status']):
        result['errors'] = previous['errors']
        result['message'] = '沃尔玛确认商品仍未发布。以下为本次提交此前返回的原因，本次查询未取得新原因'
    return finish(result)


def normalize_saved_result(result):
    # Earlier versions mislabeled SYSTEM_PROBLEM as waiting and dropped its reasons.
    # Correct the projection immediately; the next poll obtains current reasons.
    if result.get('status') == 'ingested' and str(result.get('published_status', '')).upper() == 'SYSTEM_PROBLEM':
        corrected = publication_result({'publishedStatus': 'SYSTEM_PROBLEM'})
        if result.get('errors'):
            corrected['errors'] = result['errors']
        return result | corrected
    return result

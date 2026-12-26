"""Canada uses a separate lagtime feed after successful MP_ITEM_INTL ingestion."""
import json
import time

from fastapi import HTTPException

from .listing_submit_queue import poll_lock
from .prelisting import encoded
from .walmart_client import WalmartError
from .walmart_publishing_client import SubmissionUnknown


def check_lag(remote, sku, lag, feeds):
    """A feed ID is only a receipt. Verify the value against the exact seller SKU."""
    days = lag['days']
    fid = lag.get('feed_id')
    try:
        if fid:
            if fid not in feeds:
                feeds[fid] = remote.feed(fid)
            feed = feeds[fid]
            if feed.get('feedId') != fid:
                raise WalmartError('备货批次编号不匹配')
            items = feed.get('itemDetails') or {}
            details = items.get('itemIngestionStatus', []) if isinstance(items, dict) else None
            if not isinstance(details, list):
                raise WalmartError('备货批次明细格式异常')
            line = next((r for r in details if isinstance(r, dict) and r.get('sku') == sku), {})
            if feed.get('feedStatus') == 'ERROR' or line.get('ingestionStatus') in ('DATA_ERROR','SYSTEM_ERROR','TIMEOUT_ERROR'):
                lag.update(state='failed', message=f'{days} 天同步失败，请核对沃尔玛备货批次 {fid}')
                return
            if feed.get('feedStatus') not in ('PROCESSED', 'PROCESSED_WITH_ERRORS'):
                lag.update(state='pending', message=f'{days} 天已提交，等待沃尔玛处理')
                return
        actual = remote.lag_days(sku)
        if actual == days:
            lag.update(state='verified', message=f'已核验：{days} 天')
            return
        reason = f'平台当前为 {actual} 天'
    except WalmartError as exc:
        reason = str(exc)
    lag.update(state='pending', message=f'目标 {days} 天，{reason}，待核实')


def sync_lag(catalog, remote, attempt, token, targets, accepted, results, mode):
    """Only new attempts carry targets. Read-only review never submits a feed."""
    prior = json.loads(attempt['results_json'])
    send, feeds = {}, {}
    for sku, days in targets.items():
        lag = prior.get(sku, {}).get('lag_time')
        if lag:
            results[sku]['lag_time'] = lag
            if lag['state'] in ('pending', 'unknown', 'sending'):
                check_lag(remote, sku, lag, feeds)
                if mode != 'read' and lag['state'] == 'pending':
                    lag['checks'] = lag.get('checks', 0) + 1
                    if lag['checks'] >= 10:
                        lag.update(state='unconfirmed', message=lag['message'] + '，请在卖家中心核对')
            elif lag['state'] == 'unconfirmed' and mode != 'initial':
                check_lag(remote, sku, lag, feeds)
                if lag['state'] == 'pending':
                    lag['state'] = 'unconfirmed'
            if lag['state'] != 'waiting':
                continue
        if sku not in accepted:
            results[sku].pop('lag_time', None)
            continue
        if mode == 'read':
            results[sku]['lag_time'] = dict(days=days, state='waiting', message=f'{days} 天，等待后台同步')
        else:
            send[sku] = days
    if not send:
        return

    # Commit the intent before leaving the DB for the POST. A lost response or
    # worker restart can only trigger reads, never a duplicate submission.
    from .walmart_publishing import binding
    with catalog.connect() as db:
        poll_lock(db, attempt['store_id'], attempt['id'], batch_id=attempt['batch_id'])
        lease = db.execute('UPDATE walmart_listing_polls SET started_at=? WHERE attempt_id=? AND token=?',
                           (int(time.time()), attempt['id'], token))
        if lease.rowcount != 1:
            raise HTTPException(409, '查询任务已变化，请刷新')
        store, bound = binding(db, attempt['store_id'], attempt['partner_id'], include_spec=False)
        valid = store['active'] and bound['marketplace'] == 'CA' and bound['revision'] == attempt['binding_revision']
        claimed = {r[0] for r in db.execute('SELECT platform_sku FROM walmart_listing_claims WHERE store_id=? AND attempt_id=?',
                                          (attempt['store_id'], attempt['id']))}
        for sku, days in list(send.items()):
            if not valid or sku not in claimed:
                results[sku]['lag_time'] = dict(days=days, state='skipped', message='店铺绑定或 SKU 归属已变更，已跳过')
                del send[sku]
                continue
            results[sku]['lag_time'] = dict(days=days, state='sending', message=f'{days} 天发送结果待核实')
        if not send:
            return
        db.execute('UPDATE walmart_listing_attempts SET results_json=? WHERE id=?', (encoded(results), attempt['id']))
    try:
        fid = remote.submit_ca_lag(send)
    except SubmissionUnknown:
        for sku in send:
            results[sku]['lag_time'].update(state='unknown', message=f'目标 {send[sku]} 天，提交回执未知，等待回读')
    except WalmartError as exc:
        for sku in send:
            results[sku]['lag_time'].update(state='failed', message=f'{send[sku]} 天同步失败：{exc}')
    else:
        for sku in send:
            results[sku]['lag_time'].update(state='pending', feed_id=fid, message=f'{send[sku]} 天已提交，等待沃尔玛核验')

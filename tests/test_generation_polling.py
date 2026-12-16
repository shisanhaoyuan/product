"""Compact polling preserves counters and selected-row evidence without checkpoint copies."""
import json

from catalog.listing_generation_jobs import public_job


def test_compact_report_keeps_selected_details_and_other_row_progress():
    detail = {'state': 'pending', 'preparation_state': 'validating', 'issues': [],
              'fields': {'color': {'value': 'White', 'reason': 'x' * 10000}},
              'rounds': [{'message': 'y' * 10000}], 'source_collection': {'state': 'complete'}}
    report = {'rows': {str(i): detail for i in range(544)}, 'report_rows': {'old': detail},
              'total': 544, 'source_targets': [{'platform_sku': '0'}],
              'source_capture_ids': {'0': 'receipt'}, 'usage': [{'channel': 'gpt'}] * 544,
              'source_lease': {'until': 9999999999}}
    row = dict(id='j', batch_id='b', state='running', revision=7, message='checking',
               started_at=1, updated_at=2, report_json=json.dumps(report))
    full = public_job(row)
    compact = public_job(row, detail_sku='0')
    assert compact['report']['rows']['0'] == full['report']['rows']['0']
    assert compact['report']['rows']['1']['state'] == 'running'
    assert compact['report']['rows']['1']['preparation_state'] == 'validating'
    assert compact['report']['rows']['1']['source_collection'] == {'state': 'complete'}
    assert 'fields' not in compact['report']['rows']['1']
    assert compact['report'].get('source_capture_ids') is None
    assert compact['report'].get('source_targets') is None
    assert 'source_lease' not in compact['report']
    assert 'report_rows' not in compact['report']
    assert len(compact['report']['usage']) == 1
    assert len(json.dumps(compact)) < len(json.dumps(full)) / 20
    running_detail = public_job(row, detail_sku='1')['report']['rows']['1']
    assert running_detail['fields'] == detail['fields']
    assert running_detail['rounds'] == detail['rounds']
    assert public_job(row)['report']['rows']['1']['fields'] == detail['fields']

"""Compact polling preserves counters and selected-row evidence without checkpoint copies."""
import json

from catalog.listing_generation_jobs import public_job


def test_compact_report_keeps_selected_details_and_other_row_progress():
    detail = {'state': 'running', 'preparation_state': 'validating', 'issues': [],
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
    assert compact['report']['rows']['1']['fields'] == {}
    assert compact['report']['rows']['1']['issues'] == []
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


def test_other_variants_only_send_uncertain_field_paths_not_evidence():
    fields = {'visible.finish': {'kind': 'visual_inference', 'reason': 'photo', 'value': 'Matte'},
              'orderable.weight': {'kind': 'estimate', 'value': 2},
              'visible.material': {'kind': 'source', 'value': 'Wood'}}
    row = dict(id='j', batch_id='b', state='complete', revision=7, message='done',
               started_at=1, updated_at=2, report_json=json.dumps({'rows': {'B': {'fields': fields}}}))
    other = public_job(row, detail_sku='A')['report']['rows']['B']
    assert other['review_fields'] == {'visible.finish': 'visual_inference', 'orderable.weight': 'estimate'}
    assert other['fields'] == {}


def test_completed_validation_rows_are_never_reported_as_live_workers():
    # 105 finished rows awaiting the batch check must not inflate 79 active rows.
    rows = {f'done-{i}': dict(state='complete', preparation_state='validating', issues=[], fields={})
            for i in range(105)}
    rows.update({f'live-{i}': dict(state='running', preparation_state='generating', issues=[], fields={})
                 for i in range(79)})
    rows['pending'] = dict(state='pending', preparation_state='generating', issues=[], fields={})
    stored = dict(id='j', batch_id='b', state='running', revision=7, message='checking',
                  started_at=1, updated_at=2, report_json=json.dumps({'rows': rows, 'sku_parallel': 80}))
    for detail_sku in (None, 'done-0', 'live-0'):
        result = public_job(stored, detail_sku=detail_sku)['report']['rows']
        assert sum(r['state'] == 'complete' for r in result.values()) == 105
        assert sum(r['state'] == 'running' for r in result.values()) == 79
        assert result['done-0']['preparation_state'] == 'awaiting_validation'
        assert result['pending']['state'] == 'pending'
    assert json.loads(stored['report_json'])['rows']['done-0']['state'] == 'complete'


def test_resume_clears_active_stages_but_keeps_saved_evidence():
    from catalog.listing_generation_jobs import resume_checkpoints
    rows = {
        'active': dict(state='running', preparation_state='generating', stage_started_at=1,
                       fields={'color': {'value': 'White'}}, source_collection={'state': 'complete'}),
        'legacy': dict(state='pending', preparation_state='validating'),
        'finished': dict(state='complete', preparation_state='validating', issues=[]),
        'ready': dict(state='complete', preparation_state='ready', issues=[]),
        'review': dict(state='review', preparation_state='needs_review', issues=[{'message': 'check'}]),
    }
    resumed = resume_checkpoints(rows)
    assert resumed['active']['state'] == resumed['active']['preparation_state'] == 'pending'
    assert 'stage_started_at' not in resumed['active']
    assert resumed['active']['fields'] == rows['active']['fields']
    assert resumed['active']['source_collection'] == rows['active']['source_collection']
    assert resumed['legacy']['preparation_state'] == 'pending'
    assert resumed['finished']['state'] == 'complete'
    assert resumed['finished']['preparation_state'] == 'awaiting_validation'
    assert resumed['ready'] == rows['ready'] and resumed['review'] == rows['review']
    assert rows['active']['state'] == 'running'


def test_completed_compact_poll_keeps_required_empty_fields_for_every_sku():
    stored = dict(id='j', batch_id='b', state='complete', revision=8, message='done',
                  started_at=1, updated_at=2, report_json=json.dumps({'rows': {
                      'selected': {'state': 'complete', 'preparation_state': 'ready'},
                      'other': {'state': 'complete', 'preparation_state': 'ready'},
                      'review': {'state': 'review', 'issues': [{'path': 'color', 'message': 'check'}]},
                  }}))
    for selected in ('selected', 'other', ''):
        rows = public_job(stored, detail_sku=selected)['report']['rows']
        for sku in ('selected', 'other'):
            assert rows[sku]['issues'] == []
            assert rows[sku]['fields'] == {}
        assert rows['review']['issues'][0]['message'] == 'check'

"""SKU isolation, parallel dispatch and guarded writes with fixture AI responses."""
import threading
import time
from types import SimpleNamespace
import pytest

from catalog.listing_generation_jobs import run_job, start_job
from catalog.walmart_listing_schema import sections
from test_listing_generation import AI, generation_image_downloads
from test_walmart_publishing import publishing, PT
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault


def extra_attribute(remote):
    shape=sections(remote.schema,PT)['visible']
    shape['properties']['operatorLabel']={'type':'string','minLength':1}
    shape['required'].append('operatorLabel')


class VariantAI(AI):
    def __init__(self, barrier=None, action=None):
        super().__init__()
        self.barrier, self.action=barrier, action
        self.lock=threading.Lock()
        self.active=self.peak=0
        self.visited=[]

    def query(self,purpose,payload):
        if purpose!='required_attributes' or 'visible.operatorLabel' not in payload['fields']:
            return super().query(purpose,payload)
        sku=payload['source_sku']
        with self.lock:
            self.active+=1;self.peak=max(self.peak,self.active);self.visited.append(sku)
        try:
            if self.barrier:
                self.barrier.wait(timeout=30)
            if self.action:
                self.action(sku)
            return dict(source_sku=sku,actions=[dict(field='visible.operatorLabel',value='Label '+sku,
                kind='estimate',confidence=.8,refs=['content.copy.title'],reason='当前 SKU 的普通属性推断')])
        finally:
            with self.lock:self.active-=1


def generate(env, ai):
    c,catalog,_,_,batch,base,_=env
    job=start_job(catalog,c.app.state.walmart_publisher,batch['id'],ai=ai,schedule=False)
    run_job(catalog,c.app.state.walmart_publisher,job['id'],ai)
    return c.get(base).json(),c.get(base+'/generation').json()['job']


def test_two_skus_overlap_and_merge_without_mixing_fields(publishing):
    c,catalog,_,_,batch,base,remote=publishing
    extra_attribute(remote)
    before=c.get(base).json()
    ai=VariantAI(threading.Barrier(2))
    doc,job=generate(publishing,ai)
    assert job['state']=='complete',job
    assert ai.peak==2 and set(ai.visited)=={'W1','W2'}
    for old,row in zip(before['rows'],doc['rows']):
        assert row['visible']['operatorLabel']=='Label '+row['source_sku']
        for key in ('platform_sku','source_sku','listing_id','identification'):
            assert row[key]==old[key]
        for key in ('price','msrp'):
            assert row['orderable'][key]==old['orderable'][key]
    assert doc['validation']['valid_count']==2 and doc['validation']['current']
    assert not remote.posts and not remote.stock
    assert job['report']['sku_parallel']==2


def test_serial_switch_retains_same_output_contract(publishing,monkeypatch):
    monkeypatch.setenv('CATALOG_GENERATION_SKU_PARALLEL','1')
    extra_attribute(publishing[-1])
    ai=VariantAI()
    doc,job=generate(publishing,ai)
    assert job['state']=='complete' and job['report']['sku_parallel']==1
    assert ai.peak==1 and len(ai.visited)==2
    assert doc['validation']['valid_count']==2


def test_manual_edit_while_both_skus_are_computing_stops_both_writes(publishing):
    c,catalog,_,_,batch,base,remote=publishing
    extra_attribute(remote)
    edited=threading.Event()
    def edit(sku):
        if sku=='W1':
            doc=c.get(base).json();doc['rows'][0]['visible']['productName']='Manual title retained'
            response=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
            assert response.status_code==200,response.text
            edited.set()
        else:
            assert edited.wait(8)
    doc,job=generate(publishing,VariantAI(threading.Barrier(2),edit))
    assert job['state']=='failed'
    assert doc['rows'][0]['visible']['productName']=='NewBrand Manual title retained'
    assert all('operatorLabel' not in row['visible'] for row in doc['rows'])
    assert not remote.posts


def test_store_rebinding_during_parallel_generation_prevents_saving(publishing):
    c,catalog,_,_,batch,base,remote=publishing
    extra_attribute(remote)
    def rebind(sku):
        if sku=='W1':
            with catalog.connect() as db:
                db.execute('UPDATE walmart_accounts SET revision=revision+1')
        else:
            changed.wait(8)
        changed.set()
    changed=threading.Event()
    doc,job=generate(publishing,VariantAI(threading.Barrier(2),rebind))
    assert job['state']=='failed'
    assert all('operatorLabel' not in row['visible'] for row in doc['rows'])
    assert not remote.posts



@pytest.mark.parametrize('warehouse,number', [(tuple(f'W{i}' for i in range(1,n+1)), n) for n in (10,30)], indirect=['warehouse'])
def test_many_items_concurrently_return_to_the_correct_sku(publishing,monkeypatch,number):
    monkeypatch.delenv('CATALOG_GENERATION_SKU_PARALLEL', raising=False)
    extra_attribute(publishing[-1])
    client,_,_,_,_,base,_=publishing
    def wait_for_another_saved_row(sku):
        if sku!='W1':
            return
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            rows=client.get(base).json()['rows']
            if any(r['visible'].get('operatorLabel') for r in rows if r['source_sku']!='W1'):
                assert 'operatorLabel' not in next(r for r in rows if r['source_sku']=='W1')['visible']
                return
            time.sleep(.05)
        pytest.fail('A slow SKU prevented faster results from being saved')
    ai=VariantAI(threading.Barrier(number),wait_for_another_saved_row)
    ai.settings=SimpleNamespace(model=ai.settings.model,keys=[f'test-{n}' for n in range(number//10)],key_parallel=10,total_parallel=number)
    doc,job=generate(publishing,ai)
    assert job['state']=='complete',job['message']
    assert ai.peak==job['report']['sku_parallel']==number
    assert len(set(ai.visited))==len(ai.visited)==len(doc['rows'])==number
    for row in doc['rows']:
        assert row['visible']['operatorLabel']=='Label '+row['source_sku']


def test_slow_row_validation_does_not_block_other_sku_progress(publishing, monkeypatch):
    import catalog.listing_generation_jobs as jobs
    c, catalog, _, _, batch, base, remote = publishing
    extra_attribute(remote)
    original = jobs.check_rows
    barrier = threading.Barrier(2)
    visited = set()
    lock = threading.Lock()
    active_states = []

    def check(db, doc, session, bound, skus=None, **kwargs):
        with lock:
            first = skus is not None and not visited.intersection(skus)
            if first:
                visited.update(skus)
        if first:
            barrier.wait(timeout=10)
            with catalog.connect() as read_db:
                job = jobs.public_job(jobs.latest(read_db, batch['id']))
            active_states.append(job['report']['rows'][next(iter(skus))]['state'])
        return original(db, doc, session, bound, skus=skus, **kwargs)

    monkeypatch.setattr(jobs, 'check_rows', check)
    doc, job = generate(publishing, VariantAI())
    assert job['state'] == 'complete', job['message']
    assert len(visited) == 2 and active_states == ['running', 'running']
    assert doc['validation']['valid_count'] == 2


def test_selected_validation_only_synchronizes_its_product_family(publishing, monkeypatch):
    import catalog.listing_variants as variants
    import catalog.walmart_publishing as publishing_module
    c, catalog, _, _, batch, base, remote = publishing
    doc, job = generate(publishing, AI())
    original = variants.synchronize
    seen = []

    def synchronize(db, rows, basis, *args, **kwargs):
        seen.append(({row['listing_id'] for row in rows}, {item['listing_id'] for item in basis['items']}))
        return original(db, rows, basis, *args, **kwargs)

    monkeypatch.setattr(variants, 'synchronize', synchronize)
    target = doc['rows'][0]
    with catalog.connect() as db:
        stored = publishing_module.document(db, batch['id'])
        _, bound = publishing_module.binding(db, doc['store']['id'])
        result = publishing_module.check_rows(db, stored, remote, bound, skus={target['platform_sku']})
    assert seen == [({target['listing_id']}, {target['listing_id']})]
    assert set(result['rows']) == {target['platform_sku']}


def test_finished_rows_are_complete_before_final_batch_validation(publishing, monkeypatch):
    import catalog.listing_generation_jobs as jobs
    c, catalog, _, _, batch, base, remote = publishing
    original = jobs.validate_document
    observed = []

    def final_check(*args, **kwargs):
        with catalog.connect() as db:
            report = jobs.public_job(jobs.latest(db, batch['id']))['report']
        observed.append(report)
        assert all(r['state'] == 'complete' for r in report['rows'].values()), report
        assert all(r['preparation_state'] == 'awaiting_validation' for r in report['rows'].values())
        return original(*args, **kwargs)

    monkeypatch.setattr(jobs, 'validate_document', final_check)
    doc, job = generate(publishing, AI())
    assert observed and job['state'] == 'complete', job
    assert doc['validation']['valid_count'] == 2


def test_slow_final_validation_survives_dispatch_checks(publishing, monkeypatch):
    """Two progressing rows can take over ten minutes together without a stalled worker."""
    import catalog.listing_generation_jobs as jobs
    import catalog.walmart_publishing as publishing_module
    client, catalog, _, _, batch, _, _ = publishing
    publisher = client.app.state.walmart_publisher
    elapsed = 0
    observed = []
    validate = jobs.validate_document
    check_schema = publishing_module.schema_errors

    def slow_check(*args, **kwargs):
        nonlocal elapsed
        elapsed += 330
        jobs.dispatch_queued(catalog, publisher)
        with catalog.connect() as db:
            observed.append(jobs.latest(db, batch['id'])['state'])
        return check_schema(*args, **kwargs)

    def final_check(*args, **kwargs):
        monkeypatch.setattr(publishing_module, 'schema_errors', slow_check)
        return validate(*args, **kwargs)

    monkeypatch.setattr(jobs, 'time', SimpleNamespace(time=lambda: time.time() + elapsed,
                                                      monotonic=lambda: time.monotonic() + elapsed))
    monkeypatch.setattr(jobs, 'ListingAISettings', lambda: SimpleNamespace(configured=True))
    monkeypatch.setattr(jobs, 'validate_document', final_check)
    doc, job = generate(publishing, AI())
    assert observed == ['running', 'running']
    assert job['state'] == 'complete' and doc['validation']['valid_count'] == 2


def test_busy_sku_does_not_cancel_siblings_and_continue_only_revisits_it(publishing, monkeypatch):
    import catalog.listing_generation_jobs as jobs
    from catalog.database import DatabaseBusy
    client, _, _, _, _, base, _ = publishing
    first, second = (r['platform_sku'] for r in client.get(base).json()['rows'])
    checked = []
    check = jobs.check_rows

    def busy_once(*args, **kwargs):
        sku, = kwargs['skus']
        checked.append(sku)
        if sku == first and checked.count(first) == 1:
            raise DatabaseBusy()
        return check(*args, **kwargs)

    monkeypatch.setenv('CATALOG_GENERATION_SKU_PARALLEL', '1')
    monkeypatch.setattr(jobs, 'check_rows', busy_once)
    _, job = generate(publishing, AI())
    assert checked == [first, second]
    assert job['state'] == 'failed' and '1 个 SKU 未完成' in job['message']
    assert job['report']['rows'][first]['state'] == 'pending'
    assert job['report']['rows'][second]['state'] == 'complete'
    doc, resumed = generate(publishing, AI())
    assert checked == [first, second, first]
    assert resumed['state'] == 'complete' and doc['validation']['valid_count'] == 2


def test_pool_queue_full_after_ai_retries_checkout_without_regenerating(publishing, monkeypatch):
    from contextlib import contextmanager
    from psycopg_pool import TooManyRequests
    from catalog.generation_dispatch import sku_database_stop
    _, catalog, _, _, _, _, remote = publishing
    if not catalog.postgres:
        pytest.skip('PostgreSQL worker checkout')
    monkeypatch.setenv('CATALOG_GENERATION_SKU_PARALLEL', '1')
    extra_attribute(remote)
    pool = catalog.pool()
    checkout = pool.connection
    failures = []
    ai = VariantAI()

    @contextmanager
    def crowded(*args, **kwargs):
        if sku_database_stop.get() is not None and ai.visited and len(failures) < 2:
            failures.append(ai.visited[0])
            raise TooManyRequests()
        with checkout(*args, **kwargs) as db:
            yield db

    monkeypatch.setattr(pool, 'connection', crowded)
    doc, result = generate(publishing, ai)
    assert result['state'] == 'complete', result['message']
    assert len(failures) == 2 and sorted(ai.visited) == ['W1','W2']
    assert all(row['visible']['operatorLabel'] == 'Label '+row['source_sku'] for row in doc['rows'])


def test_selected_fill_limits_worker_writes_and_validation(publishing):
    c,catalog,_,_,batch,base,remote=publishing
    extra_attribute(remote)
    before=c.get(base).json()
    target, other=before['rows']
    sku=target['platform_sku']
    ai=VariantAI()
    publisher=c.app.state.walmart_publisher
    job=start_job(catalog,publisher,batch['id'],ai=ai,schedule=False,source_mode='fill',skus=[sku])
    run_job(catalog,publisher,job['id'],ai)
    status=c.get(base+'/generation',params={'detail_sku':sku}).json()['job']
    assert status['state']=='complete',status
    assert status['report']['selected_skus']==[sku] and status['report']['total']==1
    assert list(status['report']['rows'])==[sku]
    assert ai.visited==[target['source_sku']]
    after=c.get(base).json()
    assert after['rows'][1]==other
    assert after['rows'][0]['visible']['operatorLabel']=='Label '+target['source_sku']
    assert after['validation']['checked_skus']==[sku]
    assert not remote.posts

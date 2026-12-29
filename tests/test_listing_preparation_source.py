# 按子商品提供不同报价或缺价结果，确认先收集来源再计算价格，生成不会覆盖人工目标库存。
import json

from catalog.images import HumanVerificationRequired
from catalog.listing_generation_jobs import start_job, run_job
from test_listing_generation import AI, generation_image_downloads
from test_listing_price_review import amazon
from test_walmart_publishing import publishing, submission
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault
from test_source_capture import page, verified_offer as offer


# 读取当前草稿、应用指定行变更，再按版本保存。
def patch_rows(c, base, change):
    doc=c.get(base).json()
    change(doc['rows'])
    result=c.patch(base,json={k:doc[k] for k in ('revision','version','rows')})
    assert result.status_code==200,result.text
    return result.json()


# 清除各行的价格以制造待补价状态。
def empty_prices(rows):
    for row in rows:
        row['orderable']['price']=0
        row['orderable'].pop('msrp',None)


# 在给定模型与采集设置下执行生成并读取结果。
def execute(env, ai=None):
    c,catalog,_,_,b,base,_=env
    ai=ai or AI()
    job=start_job(catalog,c.app.state.walmart_publisher,b['id'],ai=ai,schedule=False,source_mode='server')
    assert start_job(catalog,c.app.state.walmart_publisher,b['id'],ai=ai,schedule=False,source_mode='server')['id']==job['id']
    run_job(catalog,c.app.state.walmart_publisher,job['id'],ai)
    status=c.get(base+'/generation').json()['job']
    return c.get(base).json(),status


# 一轮填充先逐子项采集最新资料，再定价并请求模型。
def test_filling_collects_missing_children_and_reuses_them_on_next_run(amazon,monkeypatch):
    c,catalog,_,_,b,base,remote=amazon
    patch_rows(c,base,empty_prices)
    fetched=[]
    # 记录各子项请求顺序并返回最新报价。
    def fetch(asin):
        fetched.append(asin)
        return page(asin,offer(price=('65.89' if asin.endswith('70') else '73.00') if len(fetched)<=2 else '90.00'))
    monkeypatch.setattr('catalog.images.fetch_amazon_page',fetch)
    ai=AI()
    # 在 AI 首次请求时断言两个子项均已采完。
    def before_ai():
        assert len(fetched)==2
        rows=c.get(base).json()['rows']
        assert sorted(r['orderable']['price'] for r in rows)==[87.99,96.99]
    ai.hook=before_ai
    doc,status=execute(amazon,ai)
    assert status['state']=='complete',status
    assert len(fetched)==2 and len(set(fetched))==2
    assert sorted(r['orderable']['price'] for r in doc['rows'])==[87.99,96.99]
    assert all(r['orderable']['msrp']>0 for r in doc['rows'])
    assert all(r['visible'].get('assembledProductHeight') for r in doc['rows'])
    with catalog.connect() as db:
        captures=db.execute('SELECT variant_sku,data_json FROM source_captures').fetchall()
        assert {r[0] for r in captures}=={'child-70','child-71'}
        assert all(json.loads(r[1])['method']=='generation_background' for r in captures)
    # 第二次填充直接复用同 SKU 已有报价。
    again,second=execute(amazon)
    assert second['state']=='complete' and len(fetched)==2
    assert sorted(r['orderable']['price'] for r in again['rows'])==[87.99,96.99]
    assert not remote.posts and not remote.stock


# 单个子项需人工处理时其他子项仍可继续填充。
def test_captcha_does_not_block_other_child_or_ai(amazon,monkeypatch):
    c,_,_,_,_,base,_=amazon
    patch_rows(c,base,empty_prices)
    # 仅让指定子项需人工接管，另一项正常报价。
    def fetch(asin):
        if asin.endswith('70'): raise HumanVerificationRequired('captcha')
        return page(asin,offer(price='73.00'))
    monkeypatch.setattr('catalog.images.fetch_amazon_page',fetch)
    doc,status=execute(amazon)
    assert status['state']=='complete',status
    rows={r['source_sku']:r for r in doc['rows']}
    assert 'price' not in rows['child-70']['orderable']
    assert rows['child-71']['orderable']['price']==96.99
    assert all(r['visible'].get('assembledProductHeight') for r in rows.values())
    report=status['report']['rows'][rows['child-70']['platform_sku']]
    assert report['collection']['state']=='verification_required'
    assert 'price' in str(doc['validation']['rows'][rows['child-70']['platform_sku']]['errors'])


# 新采集价格重算草稿售价，同时保留手工建议价及已提交行。
def test_fresh_capture_reprices_manual_draft_but_preserves_msrp_and_submitted_rows(amazon,monkeypatch):
    c,_,_,_,_,base,remote=amazon
    # 设置人工售价和建议价以测试采集后的保护行为。
    def change(rows):
        rows[0]['orderable'].update(price=123.45,msrp=150)
        rows[1]['orderable'].update(price=222,msrp=250)
    before=patch_rows(c,base,change)
    # 提供可核对的划线原价。
    monkeypatch.setattr('catalog.images.fetch_amazon_page',lambda asin:page(asin,offer(price='65.89')))
    doc,status=execute(amazon)
    assert status['state']=='complete',status
    assert [(r['orderable']['price'],r['orderable']['msrp']) for r in doc['rows']]==[(87.99,150),(87.99,250)]
    submitted=c.post(base+'/submit',json=submission(doc,skus=[doc['rows'][0]['platform_sku']]))
    assert submitted.status_code==200,submitted.text
    after=c.get(base).json()
    again,status=execute(amazon)
    assert again['rows'][0]==after['rows'][0]
    assert len(remote.posts)==1


# 采集中途发生并发编辑时停止写回采集及重算结果。
def test_concurrent_edit_during_fetch_stops_capture_and_reprice(amazon,monkeypatch):
    c,catalog,_,_,_,base,_=amazon
    patch_rows(c,base,empty_prices)
    # 在采集尚未返回时写入一次并发编辑。
    def fetch(asin):
        # 采集尚在进行时写入新的人工售价。
        patch_rows(c,base,lambda rows:rows[0]['orderable'].update(price=333))
        return page(asin,offer())
    monkeypatch.setattr('catalog.images.fetch_amazon_page',fetch)
    doc,status=execute(amazon)
    assert status['state']=='failed'
    assert doc['rows'][0]['orderable']['price']==333
    with catalog.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM source_captures').fetchone()[0]==0


# 生成前已写入商品库的新资料应同步到旧草稿。
def test_capture_saved_in_catalog_before_generation_rebases_old_document(amazon,monkeypatch):
    c,_,_,_,_,base,_=amazon
    before=patch_rows(c,base,empty_prices)
    fetched=[]
    # 记录生成前再次读取来源的具体 ASIN。
    def fetch(asin):
        fetched.append(asin)
        return page(asin,offer(price='65.89' if len(fetched)<=2 else '80.00'))
    monkeypatch.setattr('catalog.images.fetch_amazon_page',fetch)
    monkeypatch.setattr('catalog.source_capture.fetch_amazon_page',fetch)
    for row in before['rows']:
        result=c.post(f"/api/products/{row['listing_id']}/source-capture",json={'variant_sku':row['source_sku'],'background':True})
        assert result.status_code==200,result.text
    assert len(fetched)==2
    doc,status=execute(amazon)
    assert status['state']=='complete',status
    assert len(fetched)==2
    assert all(row['orderable']['price']==87.99 for row in doc['rows'])


# 同商品的两个变体按各自采集价格定价。
def test_two_variants_of_one_product_use_their_own_captured_prices(publishing,monkeypatch):
    from catalog.models import ImportBundle
    from test_prelisting import product, inputs, create
    from test_walmart_publishing import ready
    c,catalog,fake,settings,_,_,remote=publishing
    parent=product(70,brand='NewBrand')
    parent.variants.append(product(71).variants[0])
    for v,ean in zip(parent.variants,['012345678905','012345678912']):
        v.source_facts={'asin':v.asin,'currency':'USD'}
        v.ean=ean;v.copy.title='Wood chair';v.images=['https://example.com/chair.jpg']
    catalog.ingest(ImportBundle(namespace='two-children',label='test',listings=[parent]))
    b,_=create(c,inputs(c,filters={'source':'Amazon'}))
    base=f"/api/prelisting/batches/{b['id']}/walmart"
    assert c.post(base+'/prepare').status_code==200
    env=(c,catalog,fake,settings,b,base,remote)
    ready(env)
    patch_rows(c,base,empty_prices)
    fetched=[]
    # 给两个变体提供不同的实际报价。
    def fetch(asin):
        fetched.append(asin)
        return page(asin,offer(price='65.89', delivery='$9.99 delivery Friday, November 6')
                    if asin.endswith('70') else offer(price='73.00'))
    monkeypatch.setattr('catalog.images.fetch_amazon_page',fetch)
    doc,status=execute(env)
    assert status['state']=='complete',status
    assert len(fetched)==2
    assert {r['source_sku']:r['orderable']['price'] for r in doc['rows']}=={'child-70':87.99,'child-71':96.99}
    assert len({r['listing_id'] for r in doc['rows']})==1


def test_refresh_source_uses_fixed_fba_adjustment_instead_of_page_shipping(amazon):
    c, _, _, _, _, base, _ = amazon
    before = c.get(base).json()
    row = before['rows'][0]
    asin = next(v['asin'] for i in before['basis']['items'] for v in i['variants']
                if v['platform_sku'] == row['platform_sku'])
    response = c.post(f"/api/products/{row['listing_id']}/source-capture/browser", json={
        'variant_sku': row['source_sku'], 'source_url': f'https://www.amazon.com/dp/{asin}',
        'html': page(asin, offer(original='99.99', delivery='$9.99 delivery Friday, November 6')),
    })
    assert response.status_code == 200, response.text
    response = c.post(base+'/refresh-source', json={'revision': before['revision']})
    assert response.status_code == 200, response.text
    updated = response.json()
    variant = next(v for i in updated['basis']['items'] for v in i['variants']
                   if v['platform_sku'] == row['platform_sku'])
    assert (variant['original'], variant['shipping_fee'], variant['base'], variant['price']) == (
        None, '7.00', '44.99', '53.99')
    assert updated['rows'][0]['orderable']['price'] == 53.99
    assert not updated['validation']['current']


# 人工接管恢复后的采集结果进入定价和生成流程。
def test_wraith_recovery_flows_into_pricing_and_ai(amazon,monkeypatch):
    c,_,_,_,_,base,_=amazon
    patch_rows(c,base,empty_prices)
    # 模拟普通读取需要人工处理。
    def blocked(asin):raise HumanVerificationRequired('Amazon 要求人机验证')
    monkeypatch.setattr('catalog.images.fetch_amazon_page',blocked)
    monkeypatch.setenv('CATALOG_AMAZON_BROWSER_PYTHON','configured')
    # 准备重复填充可读取的正常原价。
    monkeypatch.setattr('catalog.amazon_browser.fetch_page',lambda asin:page(asin,offer(price='65.89')))
    doc,status=execute(amazon)
    assert status['state']=='complete',status
    assert all(row['orderable']['price']==87.99 for row in doc['rows'])
    assert all(row['source_collection']['method']=='wraith_background' for row in status['report']['rows'].values())


# 再次生成保留仍有效的人工确认价格。
def test_confirmed_manual_price_is_reused_when_filling_again(amazon,monkeypatch):
    c,_,_,_,_,base,_=amazon
    doc=c.get(base).json()
    for row in doc['rows']:
        result=c.post(base+'/verify-source-price',json=dict(revision=doc['revision'],platform_sku=row['platform_sku'],original_price='72.89'))
        assert result.status_code==200,result.text
        doc=result.json()
    fetched=[]
    # 记录价格已确认后是否仍重新读取来源。
    def fetch(asin):
        fetched.append(asin)
        return page(asin,offer(price='73.00'))
    monkeypatch.setattr('catalog.images.fetch_amazon_page',fetch)
    after,status=execute(amazon)
    assert status['state']=='complete',status
    assert not fetched
    assert all(row['orderable']['price']==87.99 for row in after['rows'])
    assert len(after['source_price_reviews'])==2


# 每个子项的报价和图片就绪后再发起其 AI 请求。
def test_quote_and_image_collection_complete_before_ai_for_each_child(amazon,monkeypatch):
    import io
    from PIL import Image
    c,catalog,_,_,_,base,_=amazon
    # 将各草稿图库替换为过期 ERP 图片。
    def expired_erp_galleries(rows):
        for row in rows:
            row['visible']['mainImageUrl']='https://pg-cdn-a2.datacaciques.com/'+row['source_sku']+'.jpg'
            row['visible']['productSecondaryImageURL']=[]
    patch_rows(c,base,expired_erp_galleries)
    fetched=[];downloads=[]
    # 分别记录子商品的报价采集顺序。
    def fetch(asin):
        fetched.append(asin)
        return page(asin,offer())+f'<img id="landingImage" data-old-hires="https://m.media-amazon.com/images/I/{asin}.jpg">'
    # 记录实际下载并模拟失效 ERP 图片。
    def download(url):
        # Old invalid links fail; valid current-ASIN galleries replace them.
        from catalog.listing_ai_client import ListingAIError
        if not url.startswith('https://m.media-amazon.com/'):
            raise ListingAIError('旧图片已失效')
        downloads.append(url)
        data=io.BytesIO()
        Image.new('RGB',(800,800),'red' if '70.jpg' in url else 'blue').save(data,format='JPEG')
        return data.getvalue()
    monkeypatch.setattr('catalog.images.fetch_amazon_page',fetch)
    monkeypatch.setattr('catalog.listing_vision.fetch_image',download)
    ai=AI()
    # 在 AI 开始前确认报价和图片阶段均已结束。
    def hook():
        assert len(fetched)==2 and len(downloads)==2
        with catalog.connect() as db:
            assert db.execute('SELECT COUNT(*) FROM image_assets').fetchone()[0]==2
    ai.hook=hook
    doc,status=execute(amazon,ai)
    assert status['state']=='complete',status
    urls=[r['visible']['mainImageUrl'] for r in doc['rows']]
    assert len(set(urls))==2 and all(u.startswith('/api/products/images/assets/') for u in urls)
    assert all(c.get(url).status_code==200 for url in urls)
    assert all(r['image_collection']['images'] for r in status['report']['rows'].values())
    assert all(r['image_collection']['recovery']=='saved_current_asin_gallery'
               for r in status['report']['rows'].values())
    assert len(downloads)==2  # No repeated external fetch during the image/AI stage.
    for row in doc['rows']:
        product=catalog.get(row['listing_id'])
        child=next(v for v in product['variants'] if v['sku']==row['source_sku'])
        assert child['images'][0]==row['visible']['mainImageUrl']
    cover=next(p for p in catalog.find()['items'] if p['id']==doc['rows'][0]['listing_id'])
    assert cover['image'] in urls and c.get(cover['image']).status_code==200


# 来源网页随后不可用时，已完整入库的商品仍按已保存的价格生成，不会因再次填充失去报价。
def test_complete_catalog_prices_survive_unavailable_source_site(amazon,monkeypatch):
    monkeypatch.setattr('catalog.images.fetch_amazon_page',lambda asin:page(asin,offer(price='82.99')))
    before,_=execute(amazon)
    assert all(r['orderable']['price']==107.99 for r in before['rows'])
    calls=[]
    def unavailable(asin):
        """记录任何未预期的商品页访问。"""
        calls.append(asin)
        raise HumanVerificationRequired('captcha')
    monkeypatch.setattr('catalog.images.fetch_amazon_page',unavailable)
    after,status=execute(amazon)
    assert status['state']=='complete' and not calls
    assert all(r['orderable']['price']==107.99 for r in after['rows'])


# 没有划线价时正常报价可用于定价。
def test_fresh_ordinary_offer_without_reference_fills_price(amazon,monkeypatch):
    content=offer(price='143.99').replace('<span class="a-price a-text-price"><span class="a-offscreen">$43.99</span></span>','')
    # 返回含指定报价和图库的来源页。
    monkeypatch.setattr('catalog.images.fetch_amazon_page',lambda asin:page(asin,content))
    doc,status=execute(amazon)
    assert status['state']=='complete',status
    assert all(r['orderable']['price']==181.99 for r in doc['rows'])
    assert all(v['price_basis']=='amazon_fulfillment_offer_v1' and v['original'] is None
               for item in doc['basis']['items'] for v in item['variants'])



# 重新采集和填充仍应保留人工库存。
def test_fresh_quote_and_ai_preserve_manual_target_inventory(amazon,monkeypatch):
    c,_,_,_,_,base,_=amazon
    # 设定各子项的人工库存。
    patch_rows(c,base,lambda rows:[r.update(target_stock=17) for r in rows])
    # 返回新报价供复核人工库存保留。
    monkeypatch.setattr('catalog.images.fetch_amazon_page',lambda asin:page(asin,offer()))
    doc,status=execute(amazon)
    assert status['state']=='complete',status
    assert all(row['target_stock']==17 for row in doc['rows'])


def test_recapture_low_stock_only_zeroes_affected_draft_sku(amazon):
    c, catalog, _, _, batch, base, remote = amazon
    doc = c.get(base).json()
    row = next(r for r in doc['rows'] if r['source_sku'] == 'child-70')
    asin = 'B000000070'
    c.post(f"/api/products/{row['listing_id']}/source-capture/browser", json={
        'variant_sku': row['source_sku'], 'source_url': 'https://www.amazon.com/dp/' + asin,
        'html': page(asin, offer().replace('In Stock', 'Only 3 left in stock')),
    }).raise_for_status()
    publisher, ai = c.app.state.walmart_publisher, AI()
    job = start_job(catalog, publisher, batch['id'], ai=ai, schedule=False, source_mode='fill')
    run_job(catalog, publisher, job['id'], ai)
    doc = c.get(base).json()
    assert c.get(base+'/generation').json()['job']['state'] == 'complete'
    assert {r['source_sku']: r['target_stock'] for r in doc['rows']} == {'child-70': 0, 'child-71': 10}
    assert not remote.posts and not remote.stock


def test_refresh_source_without_homepage_price_preserves_unverified_stock(amazon):
    client, _, _, _, _, base, _ = amazon
    doc = client.get(base).json()
    row = doc['rows'][0]
    asin = next(v['asin'] for i in doc['basis']['items'] for v in i['variants']
                if v['platform_sku'] == row['platform_sku'])
    client.post(f"/api/products/{row['listing_id']}/source-capture/browser", json={
        'variant_sku': row['source_sku'], 'source_url': 'https://www.amazon.com/dp/' + asin,
        'html': page(asin, '<a id="aod-ingress-link">See All Buying Options</a>'),
    }).raise_for_status()
    updated = client.post(base+'/refresh-source', json={'revision': doc['revision']}).json()
    assert updated['rows'][0]['target_stock'] == row['target_stock'] == 10
    assert 'price' not in updated['rows'][0]['orderable']
    assert updated['rows'][1]['target_stock'] == doc['rows'][1]['target_stock']

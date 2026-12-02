# 通过模拟批次接口验证预上架列表的批量选择和操作，不会触发真实生成或平台提交。
"""Browser acceptance with mocked batch APIs; never generates or publishes real items."""
import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright, expect

BASE = os.environ.get('CATALOG_TEST_URL', 'http://127.0.0.1:8765')
OUTPUT = Path(os.environ.get('CATALOG_TEST_OUTPUT', '/tmp/jiwu-prelisting-bulk'))
OUTPUT.mkdir(parents=True, exist_ok=True)


# 用模拟批次接口运行浏览器端批量选择、填充和审核的验收。
def main():
    items = [dict(id=f'batch-{n}', status=status, created_at=f'2026-11-{24-n}T02:00:00Z',
                  store=f'测试店铺 {n}', brand='TestBrand', multiplier='1.4', total=1,
                  ready_count=1, variant_count=1, review_failed_count=0, unsubmitted_count=1)
             for n, status in [(1, 'draft'), (2, 'confirmed')]]
    generated, validated, deleted, cancel_requests = [], [], [], []
    jobs = {}
    stock_writes = []
    edits = []
    source_count = 0
    errors = []
    queries = []

    # 组装指定批次的模拟草稿，供读取与校验动作复用。
    def document(bid):
        sku = 'SKU-' + bid
        listing_id = 'listing-' + bid
        valid = bid == 'batch-1' or bool(edits)
        needs_stock = not valid and not stock_writes
        rev = 4 + (int(bool(stock_writes)) + len(edits) if bid == 'batch-2' else 0)
        color = edits[-1]['rows'][0]['visible'].get('color') if edits else None
        issues = [] if valid else [dict(path='MPItem.0.Visible.Furniture.color', message='请选择商品颜色')]
        if needs_stock:
            issues.append(dict(path='target_stock', message='库存缺失'))
        draft = dict(revision=rev, version='5.0.test', marketplace='CA', brand='TestBrand',
                    store=dict(id=1, name='测试店铺'), results={}, attempts=[],
                    rows=[dict(platform_sku=sku, listing_id=listing_id, source_sku='B0CDKN9FH1',
                               product_type='Furniture', identification=dict(mode='identifier', type='EAN', value='123'),
                               fulfillment_center_id='01', visible=dict(productName='电视柜', color=color),
                               target_stock=23 if stock_writes else None, orderable={}, extra={})],
                    basis=dict(items=[dict(listing_id=listing_id, title='电视柜', source='Amazon_CA',
                                           variants=[dict(platform_sku=sku, asin='B0CDKN9FH1', sku='B0CDKN9FH1')])]),
                    specs=dict(Furniture=dict(sections=dict(visible=dict(properties=dict(color=dict(type='string')),
                                                                         required=['color']),
                                                            orderable=dict(properties={})), digest='spec', labels={})),
                    labels={'color': '颜色'},
                    validation=dict(current=True, revision=rev, id='v'*32, missing_stock_count=int(needs_stock),
                                    rows={sku: dict(valid=valid, errors=issues)}))

        if bid == 'batch-2':
            # 同一父商品的两个规格均受分组问题影响，但只有第一行缺少库存和颜色。
            sibling = sku + '-sibling'
            if edits:
                draft['rows'] = edits[-1]['rows']
            else:
                draft['rows'].append(dict(draft['rows'][0], platform_sku=sibling, target_stock=9,
                                          source_sku='B0F8R1V2BB', visible=dict(productName='电视柜', color='White')))
            draft['basis']['items'][0]['variants'].append(dict(platform_sku=sibling, asin='B0F8R1V2BB', sku='B0F8R1V2BB'))
            axes = draft['rows'][0]['visible'].get('variantAttributeNames', [])
            group_errors = [] if axes == ['color'] else [dict(path='visible.variantAttributeNames', message='请选择能区分子 SKU 的属性')]
            rows = draft['validation']['rows']
            rows[sku]['errors'].extend(group_errors)
            rows[sku]['valid'] = not rows[sku]['errors']
            rows[sibling] = dict(valid=not group_errors, errors=group_errors)
            draft['variant_groups'] = [dict(listing_id=listing_id, group_id='group', axes=axes, allowed_axes=['color'],
                                            primary_sku=sku, errors=group_errors, skus=[sku, sibling], locked=False,
                                            members=[dict(platform_sku=r['platform_sku'], in_batch=True, values=r['visible'])
                                                     for r in draft['rows']])]
            draft['labels']['variantAttributeNames'] = '变体属性名称'
        return draft

    # 按请求路径模拟批次接口响应并记录界面发出的实际操作。
    def handler(route):
        path = urlsplit(route.request.url).path
        if path == '/api/prelisting/generation-progress':
            assert parse_qs(urlsplit(route.request.url).query)['include_checks'] == ['true']
            return route.fulfill(json={
                'batch-1': dict(products=7, skus=87-source_count, checked=source_count, passed=source_count,
                                validation='current' if source_count else 'pending', generation=dict(
                                    state='running', total=87-source_count, sources=source_count, filled=0)),
                'batch-2': dict(products=1, skus=1, checked=0, passed=0, validation='pending', generation=None)})
        if path == '/api/prelisting/batches':
            query = parse_qs(urlsplit(route.request.url).query)
            queries.append(query)
            filtered = items[:]
            for key, direction in [('created_from', 1), ('created_to', -1)]:
                if key in query:
                    boundary = datetime.fromisoformat(query[key][0].replace('Z', '+00:00'))
                    filtered = [item for item in filtered if
                                (datetime.fromisoformat(item['created_at'].replace('Z', '+00:00'))
                                 - boundary).total_seconds() * direction >= 0]
            return route.fulfill(json=dict(items=filtered, total=len(filtered), page=1, page_size=20))
        if path == '/api/prelisting/batches/bulk-action':
            payload = route.request.post_data_json
            deleted.append(payload)
            items.clear()
            return route.fulfill(json={'changed': len(payload['ids'])})
        if path.endswith('/action'):
            cancel_requests.append(route.request.post_data_json)
            return route.fulfill(status=500, json={'detail': 'Redundant cancellation must not be called'})
        if path.startswith('/api/prelisting/batches/') and '/walmart' in path:
            bid = path.split('/')[4]
            if path.endswith('/generation'):
                if route.request.method == 'POST':
                    generated.append(bid)
                    jobs[bid] = dict(id='job-' + bid, batch_id=bid, revision=4, state='complete',
                                     message='生成完成：1 个 SKU 可提交', report=dict(rows={}))
                    return route.fulfill(json={**jobs[bid], 'state': 'queued', 'message': '已加入生成队列'})
                return route.fulfill(json=dict(ai={'configured': True}, job=jobs.get(bid)))
            if path.endswith('/fill-missing-stock'):
                assert bid == 'batch-2' and not stock_writes
                stock_writes.append(route.request.post_data_json)
                return route.fulfill(json=dict(updated=1, revision=5))
            if path.endswith('/validate'):
                validated.append((bid, route.request.post_data_json))
                return route.fulfill(json=document(bid))
            if path.endswith('/walmart'):
                if route.request.method == 'PATCH':
                    payload = route.request.post_data_json
                    assert bid == 'batch-2' and payload['revision'] == 5 + len(edits)
                    assert payload['rows'][0]['platform_sku'] == 'SKU-batch-2'
                    assert payload['rows'][0]['visible']['color'] == 'Black'
                    assert payload['rows'][1]['visible']['color'] == 'White' and payload['rows'][1]['target_stock'] == 9
                    if edits:
                        assert all(r['visible']['variantAttributeNames'] == ['color'] for r in payload['rows'])
                    edits.append(payload)
                return route.fulfill(json=document(bid))
            raise AssertionError('Unexpected platform operation: ' + path)
        return route.continue_()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width': 1440, 'height': 1080}, timezone_id='Asia/Shanghai')
        # 捕获浏览器脚本异常，验收结束时统一检查。
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/api/**', handler)
        page.goto(BASE + '/#/prelisting')
        expect(page.get_by_role('heading', name='预上架批次', exact=True)).to_be_visible()
        expect(page.get_by_label('选择批次 batch-1')).not_to_be_checked()
        # 另一浏览器会话打开列表时只查询状态，两边都能观察同一任务的后续进度。
        observer = browser.new_page()
        observer.route('**/api/**', handler)
        observer.goto(BASE + '/#/prelisting')
        for view in (page, observer):
            expect(view.locator('.batch-progress progress').first).to_have_attribute('value', '0')
            expect(view.get_by_text('7 件商品 · 87 个 SKU')).to_be_visible()
            expect(view.get_by_text('待校验 · 87 个 SKU')).to_be_visible()
        source_count = 1
        for view in (page, observer):
            expect(view.locator('.batch-progress progress').first).to_have_attribute('value', '1', timeout=10000)
            expect(view.locator('.batch-progress progress').nth(1)).to_have_attribute('value', '0')
            expect(view.get_by_text('7 件商品 · 86 个 SKU')).to_be_visible()
            expect(view.get_by_text('通过 1 / 86 个 SKU')).to_be_visible()
            expect(view.get_by_text('已校验 1 个 · 待校验 85 个')).to_be_visible()
        observer.close()
        assert not generated and not validated and not cancel_requests
        time_filter = page.locator('summary[aria-label^="创建时间"]')
        time_filter.click()
        page.get_by_label('创建开始时间', exact=True).fill('2026-11-23T00:00')
        page.get_by_label('创建结束时间', exact=True).fill('2026-11-23T23:59:59')
        page.screenshot(path=str(OUTPUT / 'time-desktop.png'), full_page=True)
        page.get_by_role('button', name='应用时间', exact=True).click()
        expect(page.get_by_label('选择批次 batch-2')).to_have_count(0)
        expect(page.get_by_label('选择批次 batch-1')).to_be_visible()
        assert queries[-1]['created_from'] == ['2026-11-22T16:00:00.000Z']
        assert queries[-1]['created_to'] == ['2026-11-23T15:59:59.999Z']
        time_filter.click()
        page.get_by_label('创建结束时间', exact=True).fill('2026-11-22T23:59:59')
        request_count = len(queries)
        page.get_by_role('button', name='应用时间', exact=True).click()
        expect(page.get_by_role('alert')).to_have_text('开始时间不能晚于结束时间')
        assert len(queries) == request_count
        page.get_by_role('button', name='清空', exact=True).click()
        expect(page.get_by_label('选择批次 batch-2')).to_be_visible()
        assert 'created_from' not in queries[-1] and 'created_to' not in queries[-1]
        for width in [390, 801, 1440]:
            page.set_viewport_size({'width': width, 'height': 1000})
            time_filter.click()
            panel = page.get_by_role('form', name='创建时间范围')
            bounds = panel.bounding_box()
            assert bounds and bounds['x'] >= 0 and bounds['x'] + bounds['width'] <= width
            if width == 390:
                page.screenshot(path=str(OUTPUT / 'time-mobile.png'), full_page=True)
            page.get_by_label('创建开始时间', exact=True).press('Escape')
            expect(panel).not_to_be_visible()
        page.get_by_label('全选本页记录', exact=True).check()
        expect(page.get_by_label('选择批次 batch-1')).to_be_checked()
        expect(page.get_by_label('选择批次 batch-2')).to_be_checked()
        page.get_by_role('button', name='AI 批量填充', exact=True).click()
        expect(page.locator('.batch-preparation-state.complete')).to_have_count(2)
        assert sorted(generated) == ['batch-1', 'batch-2']
        page.get_by_role('button', name='批量审核', exact=True).click()
        expect(page.locator('.batch-preparation-state.complete')).to_have_count(1)
        expect(page.locator('.batch-preparation-state.review')).to_have_count(1)
        assert sorted(bid for bid, _ in validated) == ['batch-1', 'batch-2']
        assert all(payload == {'revision': 4} for _, payload in validated)
        page.locator('summary').filter(has_text='待修正商品').click()
        page.locator('.stock-fill').screenshot(path=str(OUTPUT / 'inventory.png'))
        page.get_by_label('每个 SKU 的上架库存').fill('23')
        page.get_by_role('button', name='一键补填库存（1 个 SKU）').click()
        expect(page.get_by_text('已为 1 个 SKU 填写库存 23。', exact=False)).to_be_visible()
        assert stock_writes == [dict(revision=4, validation_id='v'*32, quantity=23)]
        assert validated[-1] == ('batch-2', {'revision':5})
        summary = page.locator('summary').filter(has_text='待修正商品')
        issue = page.get_by_role('button', name='修改 SKU-batch-2 的颜色')
        if not issue.is_visible():
            summary.click()
        expect(page.locator('.problem').first).to_contain_text('请选择商品颜色')
        expect(page.locator('.problem').first.get_by_role('link', name='来源商品')).to_have_attribute(
            'href', 'https://www.amazon.ca/dp/B0CDKN9FH1')
        expect(page.locator('.problem').first.get_by_role('link', name='商品档案')).to_have_attribute(
            'href', '#/amazon-canada-product/listing-batch-2')
        page.screenshot(path=str(OUTPUT / 'desktop.png'), full_page=True)
        issue.click()
        drawer = page.get_by_role('dialog', name='修正商品资料')
        control = drawer.locator('[data-listing-path="visible.color"] input')
        expect(control).to_be_focused()
        control.fill('Blue')
        drawer.get_by_role('button', name='放弃未保存修改').click()
        expect(drawer).not_to_be_visible()
        assert not edits
        issue.click()
        expect(control).to_have_value('')
        page.screenshot(path=str(OUTPUT / 'drawer.png'))
        control.fill('Black')
        drawer.get_by_role('button', name='保存并复核').click()
        expect(drawer).not_to_be_visible()
        expect(issue).to_have_count(0)
        expect(page.locator('.problem')).to_have_count(2)
        assert len(edits) == 1 and validated[-1] == ('batch-2', {'revision': 6})
        page.set_viewport_size({'width': 390, 'height': 844})
        page.get_by_role('button', name='修改 SKU-batch-2 的变体属性名称', exact=True).click()
        axis = drawer.locator('.axis-options input')
        expect(axis).to_be_enabled()
        axis.check()
        expect(drawer).to_contain_text('ASIN B0F8R1V2BB')
        assert drawer.evaluate('el => el.scrollWidth <= el.clientWidth')
        drawer.get_by_role('button', name='保存并复核').click()
        expect(page.locator('.batch-preparation-state.complete')).to_have_count(2)
        expect(page.locator('.problem')).to_have_count(0)
        assert len(edits) == 2 and validated[-1] == ('batch-2', {'revision': 7})
        assert sorted(generated) == ['batch-1', 'batch-2']
        expect(page.get_by_role('button', name='取消批次', exact=True)).to_have_count(0)
        for width in [390, 801, 1440]:
            page.set_viewport_size({'width': width, 'height': 1000})
            heading = page.get_by_role('heading', name='预上架批次', exact=True).bounding_box()
            assert heading and heading['height'] < 80, f'Heading compressed at {width}'
            # Scope this regression to the batch workspace; the global navigation
            # has its own responsive acceptance and may scroll independently.
            if not page.locator('#app').evaluate('el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth'):
                page.screenshot(path=str(OUTPUT / f'overflow-{width}.png'), full_page=True)
                outside = page.locator('#app *').evaluate_all('''elements => elements.map(el => ({
                    tag: el.tagName, cls: el.className, right: el.getBoundingClientRect().right,
                    width: el.getBoundingClientRect().width
                })).filter(el => el.right > innerWidth + 1).slice(0, 20)''')
                raise AssertionError(f'Overflow at {width}: {outside}')
        page.set_viewport_size({'width': 390, 'height': 844})
        page.evaluate('''async () => {
            window.scrollTo(0, 0);
            await new Promise(requestAnimationFrame);
            await new Promise(requestAnimationFrame);
        }''')
        page.screenshot(path=str(OUTPUT / 'mobile.png'), full_page=True)
        page.get_by_role('button', name='批量删除记录', exact=True).click()
        dialog = page.get_by_role('dialog')
        expect(dialog).to_contain_text('无需先取消批次')
        dialog.get_by_role('button', name='确认', exact=True).click()
        expect(page.locator('.empty')).to_contain_text('没有符合当前条件的批次')
        expect(page.locator('.batch-preparation')).to_have_count(0)
        assert deleted == [{'ids': ['batch-1', 'batch-2'], 'action': 'delete'}]
        assert not cancel_requests and not errors, (cancel_requests, errors)
        browser.close()
    print(json.dumps(dict(result='passed', shared_selection=2, generated=generated,
                          validated=[bid for bid, _ in validated], direct_delete=True,
                          responsive_widths=[390, 801, 1440]), ensure_ascii=False))


if __name__ == '__main__':
    main()

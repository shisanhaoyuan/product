"""Real editor regression using disposable fixtures and mocked Walmart transport."""
import os
import copy
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]

import pytest
import httpx
import uvicorn
from playwright.sync_api import expect, sync_playwright

from test_listing_variants import variant_publishing_fixture
from test_walmart_accounts import vault
from test_walmart_publishing import PT, ready
from catalog.walmart_listing_schema import sections
from catalog.walmart_publishing_client import WalmartPublishingClient


def main():
    with tempfile.TemporaryDirectory(prefix='jiwu-variant-editor-') as directory, pytest.MonkeyPatch.context() as patch:
        for key in ('CATALOG_AUTH_ENABLED', 'CATALOG_LISTING_AI_ENABLED', 'CATALOG_LISTING_RESULT_WORKER'):
            patch.setenv(key, '0')
        from test_keepa import response as keepa_response
        from catalog import keepa
        patch.setenv('KEEPA_API_KEY', 'offline')
        patch.setenv('KEEPA_AUTO_PATROL', '0')
        keepa_calls = []
        def quote(key, market, asin):
            keepa_calls.append(asin)
            return keepa_response(asin, stats={'current': [-1, 4000 + 100 * int(asin[-1])]})
        patch.setattr(keepa, '_request', quote)
        key = vault.__wrapped__(Path(directory), patch)
        fixture = variant_publishing_fixture(Path(directory), key, count=6)
        client, catalog, _, _, batch, base, remote = fixture
        shape = sections(remote.schema, PT)['visible']
        shape['properties'].update(finish={'type': 'string'}, size={'type': 'string'})
        shape['properties']['variantAttributeNames']['items']['enum'].append('size')
        # Long Walmart attribute names should only appear in tooltips.
        instrument_keys = ['pickup_type', 'scale_length', 'series', 'skillLevel', 'style', 'volts',
                           *('string_instrument_' + part for part in (
                               'body_shape', 'body_type', 'bridge_type', 'fingerboard_material',
                               'neck_shape', 'neck_type', 'neck_width', 'nut_material', 'nut_width',
                               'soundboard_material'))]
        for key in instrument_keys:
            shape['properties'][key] = {'type': 'string'}
            shape['properties']['variantAttributeNames']['items']['enum'].append(key)
        shape['required'].append('color')
        other_type = 'End Tables'
        original_handler = remote.handler
        def handler(request):
            if request.url.path == '/v3/items/taxonomy':
                return httpx.Response(200, json={'itemTaxonomy': [{'category': 'Furniture', 'productTypeGroup': [
                    {'productTypeGroupName': 'Furniture', 'productType': [
                        {'productTypeName': PT}, {'productTypeName': other_type}]}]}]})
            if request.url.path == '/v3/items/spec' and json.loads(request.content)['productTypes'] == [other_type]:
                schema = copy.deepcopy(remote.schema)
                visible = schema['properties']['MPItem']['items']['properties']['Visible']
                visible['properties'][other_type] = visible['properties'].pop(PT)
                visible['required'] = [other_type]
                return httpx.Response(200, json={'schema': schema})
            return original_handler(request)
        client.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
        doc = ready(fixture)
        first, second, *_ = doc['rows']
        # Six reviewed children: conflicting saved choices mixed with blanks.
        incomplete = copy.deepcopy(doc['rows'])
        incomplete[1]['visible']['size'] = '18 in'
        # A missing Amazon quote alone must be eligible even with a saved selling price.
        incomplete[-2]['orderable']['price'] = 89.25
        incomplete[-1]['orderable'].pop('price', None)
        basis = doc['basis']
        quote_missing = next(v for v in basis['items'][0]['variants']
                             if v['platform_sku'] == incomplete[-2]['platform_sku'])
        quote_missing.update(original=None, source_price=None, price_source='NONE', landed=None, selected_price=None)
        for row, pt in zip(incomplete, [PT, other_type, '', '', PT, '']):
            row['product_type'] = pt
        with catalog.connect() as db:
            db.execute('UPDATE walmart_listing_documents SET rows_json=?,basis_json=?,validation_json=? WHERE batch_id=?',
                       (json.dumps(incomplete), json.dumps(basis), '{}', batch['id']))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(client.app, host='127.0.0.1', port=port, log_level='error'))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            origin = f'http://127.0.0.1:{port}'
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel='chrome', headless=True)
                page = browser.new_page(viewport={'width': 1600, 'height': 1000})
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                # Fixture images are placeholders; never access external websites.
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
                channels = [
                    dict(channel=key, label=label, configured=True, model='test-' + key, key_count=1,
                         key_parallel=10, total_parallel=10, usage=dict(active=2, available=8, waiting=0, cooling=0,
                         per_key=[dict(number=1, active=2, capacity=10, cooling=False)]))
                    for key, label in [('gpt', 'GPT'), ('gemini', 'Gemini')]
                ]
                configuration = dict(ai=channels[0], channels=channels)
                spec_requests = []
                page.on('request', lambda req: spec_requests.append(req.url) if req.url.endswith('/walmart/spec') else None)
                def prepare_editor(route):
                    response = route.fetch()
                    data = response.json()
                    if not spec_requests:
                        # Simulate an expired group menu even though a spec is cached in the editor.
                        data['document']['variant_groups'][0].update(spec_ready=False, allowed_axes=[])
                    route.fulfill(response=response, json={**data, **configuration})
                page.route(origin + '/api/prelisting/batches/' + batch['id'] + '/walmart/prepare*', prepare_editor)
                page.route(origin + '/api/prelisting/ai-models', lambda route: route.fulfill(json=configuration))
                page.route(origin + '/api/prelisting/batches/' + batch['id'] + '/walmart/generation*',
                           lambda route: route.fulfill(json=dict(configuration, job=None)))
                page.goto(origin + '/#/prelisting/' + batch['id'])
                table = page.locator('.variant-group')
                expect(table.locator('tbody tr')).to_have_count(6)
                child = table.locator('tbody tr').nth(1)
                corner = {'x': 4, 'y': 4}
                def click_padding(cell):
                    cell.evaluate("el => el.scrollIntoView({block:'center', inline:'center'})")
                    cell.click(position=corner, timeout=4000)
                output = Path(os.environ.get('CATALOG_TEST_OUTPUT', '/tmp/jiwu-variant-editor'))
                output.mkdir(parents=True, exist_ok=True)
                menu = table.locator('.axis-menu')
                expect(menu).to_be_visible()
                expect(table.locator('tr.active input.variant-select')).not_to_be_checked()
                page.mouse.move(0, 0)
                expect(table.locator('tr.active td.sheet-sku')).to_have_css('background-color', 'rgb(255, 255, 255)')
                missing_price = table.locator('tbody tr').last
                missing_price.locator('.required-tag').click()
                expect(missing_price).to_have_class('active')
                expect(page.locator('.listing-tabs .required-tag')).to_be_visible()
                expect(page.locator('.listing-gaps')).to_contain_text('售价')
                table.locator('tbody tr').first.locator('.sheet-sku button.sheet-link').click()
                button = table.locator('th[data-section="prices"] .keepa-fill')
                expect(button).to_be_visible()
                expect(button).to_have_text('Keepa 补价 · 2 SKU')
                expect(button).to_be_enabled()
                assert not keepa_calls
                table.get_by_role('button', name='价格与库存').click()
                table.locator('.sheet-viewport').screenshot(path=str(output / 'keepa-empty-prices.png'))
                button.click()
                expect(page.locator('.keepa-feedback')).to_contain_text('已补价并回写 2 个')
                expect(table.locator('.listing-price input').last).to_have_value('54.99')
                expect(button).to_have_text('Keepa 补价 · 0 SKU')
                expect(button).to_be_disabled()
                page.reload()
                # The initial category repair may itself refresh the menu. Reload without
                # another repair to exercise the expired-spec fallback in that case.
                expect(menu).to_be_visible()
                assert len(spec_requests) == 1, spec_requests
                print('Expired axis menu recovered once, first row neutral, required badge navigated to missing SKU.', flush=True)
                expect(button).to_be_visible()
                expect(button).to_be_disabled()
                expect(table.locator('.source-cost input').nth(4)).to_have_value('44.00')
                expect(table.locator('.listing-price input').nth(4)).to_have_value('89.25')
                expect(table.locator('.listing-price input').last).to_have_value('54.99')
                assert keepa_calls == ['B000000004', 'B000000005'], keepa_calls
                assert client.get(base).json()['rows'][0]['orderable']['price'] == first['orderable']['price']
                print('Keepa: two empty prices filled, persisted and reloaded, existing prices preserved.', flush=True)
                selected_fill = page.get_by_role('button', name='AI 填充选中')
                expect(selected_fill).to_have_count(1)
                expect(page.get_by_role('button', name='整批 AI 填充')).to_be_disabled()
                expect(page.locator('.model-picker')).to_contain_text('使用中 2/10')
                page.get_by_role('button', name='通道详情').click()
                expect(page.locator('.key-usage').first).to_be_visible()
                page.get_by_role('button', name='收起通道').click()
                table.locator('input.variant-select').first.check()
                page.get_by_role('button', name='先选择填充模型').click()
                page.locator('.model-card').filter(has_text='Gemini').click()
                expect(selected_fill).to_be_enabled()
                expect(selected_fill).to_contain_text('选中（1）')
                expect(page.get_by_role('button', name='提交沃尔玛')).to_be_disabled()
                table.locator('input.variant-select').first.uncheck()
                expect(selected_fill).to_be_disabled()
                page.evaluate('window.scrollTo(0, 0)')
                expect(page.get_by_role('button', name='刷新类目属性')).to_have_count(1)
                for path in ('orderable.price', 'target_stock'):
                    control = page.locator(f'[data-listing-path="{path}"] input')
                    expect(control).to_have_count(1)
                    assert control.evaluate("el => !!el.closest('tr.active')")
                tools = page.get_by_text('批量设置与同步', exact=True)
                stock_form = page.get_by_role('form', name='批量设置目标库存', include_hidden=True)
                expect(stock_form).to_be_hidden()
                tools.click()
                expect(stock_form).to_be_visible()
                tools.click()
                for width in (1920, 1600, 1180, 390):
                    page.set_viewport_size({'width': width, 'height': 960})
                    page.screenshot(path=str(output / f'editor-{width}.png'))
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
                    if width >= 1180:
                        assert page.locator('.listing-workspace').bounding_box()['width'] >= width - 20
                        assert page.locator('.listing-sku-sidebar').bounding_box()['width'] <= 198
                page.set_viewport_size({'width': 1600, 'height': 1000})
                navigation = page.get_by_role('navigation', name='刊登资料分组')
                navigation.get_by_text('处理结果').click()
                expect(page.locator('.listing-results')).to_be_visible()
                navigation.get_by_text('图片与文案').click()
                expect(page.locator('#listing-content')).to_be_in_viewport()
                navigation.get_by_text('商品刊登资料').click()
                expect(page.locator('#listing-basic')).to_be_in_viewport()
                expect(table.locator('thead')).to_contain_text('颜色')
                expect(table.locator('thead')).not_to_contain_text('饰面')
                expect(table.locator('th.optional-column')).to_have_count(0)
                expect(table.locator('thead')).not_to_contain_text('商品资料')
                links = child.locator('.sheet-sku .sku-links')
                expect(links.locator('.listing-sku-detail-link')).to_have_count(1)
                expect(links.locator('.card-source')).to_have_count(1)
                links_x = links.bounding_box()['x']
                expect(table.locator('thead')).to_contain_text('平台 SKU / ASIN')
                pinned = table.locator('th.sheet-sku')
                before = pinned.bounding_box()['x']
                table.get_by_role('button', name='标题与卖点').click()
                assert table.locator('.sheet-viewport').evaluate('(el) => el.scrollLeft > 0')
                assert abs(pinned.bounding_box()['x'] - before) < 1
                assert abs(links.bounding_box()['x'] - links_x) < 1
                table.get_by_role('button', name='商品编码', exact=True).click()
                expect(child.locator('td.sheet-code-type + td.sheet-code:last-child')).to_be_in_viewport()
                assert abs(links.bounding_box()['x'] - links_x) < 1
                table.get_by_role('button', name='规格与图片').click()
                expect(page.locator('.listing-sku-sidebar')).not_to_contain_text(first['source_sku'])
                cards = page.locator('.listing-sku-card')
                expect(cards).to_have_count(1)
                expect(cards).to_contain_text('6 个子变体')
                expect(cards).not_to_contain_text(second['platform_sku'])
                expect(cards.locator('input[type=checkbox]')).to_have_count(1)
                sizes = table.locator('td[data-attribute="visible.size"]')
                expect(sizes).to_have_count(0)
                expect(page.locator('.shared-values')).to_have_count(0)
                table.get_by_role('button', name='查看选填项').click()
                expect(sizes.first).to_have_text('')
                expect(sizes.nth(1)).to_contain_text('18 in')
                table.get_by_role('button', name='收起选填项').click()
                expect(sizes).to_have_count(0)
                navigation.get_by_text('选填属性').click()
                shared = page.locator('.shared-attributes')
                expect(shared).to_be_in_viewport()
                expect(page.locator('#listing-required + .shared-attributes')).to_have_css('border-top-width', '3px')
                expect(shared).not_to_contain_text('未填写')
                expect(shared.get_by_text('饰面（Finish）', exact=True)).to_have_count(1)
                expect(shared.get_by_text('加州 65 号警告内容（')).to_have_count(1)
                expect(shared.get_by_text('尺寸（Size）', exact=True)).to_have_count(0)
                shared.get_by_label('搜索选填属性').fill('finish')
                expect(shared.locator('.shared-values button')).to_have_count(1)
                shared.locator('.shared-values button').click(position=corner)
                expect(page.locator('.attribute-dialog')).to_contain_text(first['platform_sku'])
                expect(page.locator('.attribute-dialog')).to_contain_text('饰面（Finish）')
                page.keyboard.press('Escape')
                shared.get_by_label('搜索选填属性').clear()
                table.get_by_role('button', name='放大表格').click()
                expect(page.locator('.listing-sku-sidebar')).to_be_hidden()
                table.get_by_role('button', name='查看选填项').click()
                expect(table.locator('th.optional-start')).to_have_css('border-left-width', '3px')
                expect(table.locator('td.optional-start')).to_have_count(6)
                expect(table.locator('th.optional-column + th[data-section="codes"] + th:last-child')).to_have_text('商品编码')
                expect(table.locator('td.optional-column + td.sheet-code-type + td.sheet-code:last-child')).to_have_count(6)
                expect(child.locator('.sheet-title + td [data-field="keyFeatures"]')).to_have_count(1)
                expect(table).not_to_contain_text('选填缺')
                expect(table.locator('td.optional-column.missing-cell, .optional-missing-cell')).to_have_count(0)
                page.screenshot(path=str(output / 'optional-comparison.png'))
                attribute = page.locator('.attribute-dialog')
                click_padding(sizes.first)
                expect(attribute).to_contain_text(first['platform_sku'])
                expect(attribute.locator('input')).to_have_value('')
                page.keyboard.press('Escape')
                click_padding(sizes.nth(1))
                expect(attribute).to_contain_text(second['platform_sku'])
                attribute.locator('input').fill('19 in')
                page.keyboard.press('Escape')
                expect(sizes.nth(1)).to_contain_text('18 in')
                sizes.nth(1).get_by_role('button').click()
                attribute.locator('input').fill('20 in')
                attribute.get_by_text('确定', exact=True).click()
                expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                expect(sizes.nth(1)).to_contain_text('20 in')
                expect(table.locator('tr.active')).to_contain_text(first['platform_sku'])
                sizes_saved = client.get(base).json()['rows']
                assert sizes_saved[1]['visible']['size'] == '20 in'
                assert not sizes_saved[0]['visible'].get('size')
                click_padding(child.locator('.sheet-swatch'))
                expect(attribute).to_contain_text(second['platform_sku'])
                page.keyboard.press('Escape')
                click_padding(child.locator('.sheet-weight'))
                expect(attribute).to_contain_text(second['platform_sku'])
                attribute.locator('input').fill('12')
                attribute.get_by_text('确定', exact=True).click()
                expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                weights = client.get(base).json()['rows']
                assert [r['orderable']['ShippingWeight'] for r in weights[:2]] == [10, 12]
                expect(table.locator('tr.active')).to_contain_text(first['platform_sku'])
                table.get_by_role('button', name='还原表格').click()
                page.get_by_role('button', name='商品刊登资料').click()
                table.locator('td.sheet-sku button').first.click()
                parent = cards.get_by_role('checkbox')
                choices = table.locator('input.variant-select')
                expect(choices).to_have_count(6)
                parent.check()
                expect(table.locator('input.variant-select:checked')).to_have_count(6)
                choices.nth(1).uncheck()
                assert parent.evaluate('(input) => input.indeterminate')
                expect(table.locator('input.variant-select:checked')).to_have_count(5)
                parent.check()
                parent.uncheck()
                expect(table.locator('input.variant-select:checked')).to_have_count(0)
                table_first = table.locator(f'[data-listing-path="variants.{first["platform_sku"]}.visible.color"] input')
                table_second = table.locator(f'[data-listing-path="variants.{second["platform_sku"]}.visible.color"] input')
                detail = page.locator('#listing-required [data-listing-path="visible.color"] input')
                expect(detail).to_be_enabled()
                type_picker = page.get_by_label('沃尔玛商品类型', exact=True)
                expect(type_picker).to_have_value(PT)
                expect(table).not_to_contain_text('沃尔玛商品类型不一致')
                repaired = client.get(base).json()
                assert len(repaired['rows']) == 6
                assert {row['product_type'] for row in repaired['rows']} == {PT}
                assert not repaired['variant_groups'][0]['errors'], repaired['variant_groups'][0]['errors']
                detail.fill('Child editor Brown')
                expect(table_first).to_have_value('Child editor Brown')
                table_first.fill('  BLUE  ')
                marked = table.locator('td.variant-edit-cell.missing-cell')
                expect(marked).to_have_count(2)
                expect(marked.first).to_contain_text(second['platform_sku'])
                expect(marked.last).to_contain_text(first['platform_sku'])
                expect(marked.first).to_have_css('background-color', 'rgb(255, 230, 230)')
                table.locator('.sheet-viewport').evaluate("el => { el.scrollTo(0,0); el.scrollIntoView({block:'center'}) }")
                page.screenshot(path=str(output / 'duplicate-color.png'))
                table_first.fill('Child editor Brown')
                expect(marked).to_have_count(0)
                # The group color is a variant override; keep the base product color.
                click_padding(table.locator('td.variant-edit-cell').first)
                expect(attribute.locator('input')).to_have_value('Child editor Brown')
                attribute.locator('input').fill('Table Coffee')
                attribute.get_by_text('确定', exact=True).click()
                expect(table_first).to_have_value('Table Coffee')
                click_padding(child.locator('.listing-price'))
                expect(child.locator('.listing-price input')).to_be_focused()
                stock = table.get_by_label(second['platform_sku'] + ' 目标库存', exact=True)
                click_padding(stock.locator('..'))
                expect(stock).to_be_focused()
                # Hold the first real save response while the operator types a new quantity.
                pending_stock = []
                def hold_save(route):
                    if route.request.method == 'PATCH':
                        pending_stock.append((route, route.fetch()))
                    else:
                        route.fallback()
                page.route(origin + base + '?compact=*', hold_save)
                stock.fill('12')
                stock.press('Tab')
                for _ in range(100):
                    if pending_stock:
                        break
                    page.wait_for_timeout(50)
                (route, response), = pending_stock
                assert response.ok
                page.unroute(origin + base + '?compact=*', hold_save)
                stock.fill('')
                page.keyboard.type('37')
                route.fulfill(response=response)
                expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                expect(stock).to_be_focused()
                expect(stock).to_have_value('37')
                stock.press('Enter')
                expect(detail).to_have_value('Child editor Brown')
                expect(table_second).to_have_value('Blue')
                # Saving uses the real local API and must retain this exact SKU value.
                expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                # 保存后的预检行在当前页面即可筛出，并能一次勾选这些可校验 SKU。
                snapshot = client.get(base).json()
                report = snapshot['validation']
                saved_rows = {r['platform_sku']: r for r in snapshot['rows']}
                assert saved_rows[first['platform_sku']]['target_stock'] == first['target_stock']
                assert saved_rows[second['platform_sku']]['target_stock'] == 37
                assert saved_rows[first['platform_sku']]['variant_values']['color'] == 'Table Coffee'
                pending = [sku for sku, item in report['rows'].items() if item['valid']]
                assert report['advisory'] and pending
                status_filter = page.get_by_label('筛选批次商品')
                status_filter.click()
                page.get_by_role('checkbox', name='填写完整待校验', exact=True).check()
                expect(cards).to_have_count(1)
                expect(table.locator('.variant-match')).to_have_count(len(pending))
                expect(table).to_contain_text('填写完整待校验')
                page.get_by_label('全选当前筛选商品进行校验').check()
                expect(page.get_by_label('全选当前筛选商品进行校验')).to_be_checked()
                expect(table.locator('input.variant-select:checked')).to_have_count(len(pending))
                page.get_by_role('button', name='清空筛选').click()
                status_filter.click()
                page.reload()
                expect(stock).to_have_value('37')
                expect(table_first).to_have_value('Table Coffee')
                expect(detail).to_have_value('Child editor Brown')
                asin = next(v['asin'] for item in doc['basis']['items'] for v in item['variants']
                            if v['platform_sku'] == second['platform_sku'])
                click_padding(child.locator('.sheet-code'))
                expect(page.locator('[data-listing-path="identification.value"]')).to_be_focused()
                expect(cards).to_have_count(1)
                expect(table.locator('tr.active')).to_contain_text(asin)
                expect(type_picker).to_have_value(PT)
                expect(detail).to_have_value('Blue')
                detail.fill('Child editor Navy')
                expect(table_second).to_have_value('Child editor Navy')
                expect(table_first).to_have_value('Table Coffee')
                table.get_by_role('button', name='查看商品档案 ASIN ' + asin, exact=True).click()
                dialog = page.locator('.product-info-dialog')
                expect(dialog).to_be_visible()
                expect(dialog.locator('.product-info-facts')).to_contain_text(asin)
                page.get_by_role('button', name='关闭商品档案', exact=True).click()
                type_picker.select_option(other_type)
                expect(type_picker).to_be_enabled()
                expect(detail).to_be_visible()
                saved = client.get(base).json()
                assert {row['product_type'] for row in saved['rows']} == {other_type}
                first_asin = next(v['asin'] for item in doc['basis']['items'] for v in item['variants']
                                  if v['platform_sku'] == first['platform_sku'])
                page.get_by_role('button', name='填写变体 ASIN ' + first_asin, exact=True).click()
                expect(type_picker).to_have_value(other_type)
                expect(detail).to_have_value('Child editor Brown')
                table.scroll_into_view_if_needed()
                page.screenshot(path=str(output / 'shared-color.png'))
                # Keep the first SKU active while editing its sibling in place.
                modal = page.locator('.variant-dialog')
                confirm = modal.get_by_role('button', name='确定', exact=True)
                def apply_edit():
                    confirm.click()
                    expect(modal).to_have_count(0)
                    expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                    expect(table.locator('tr.active')).to_contain_text(first_asin)

                table.get_by_role('button', name='标题与卖点').click()
                viewport = table.locator('.sheet-viewport')
                scroll = viewport.evaluate('el => [el.scrollLeft, el.scrollTop]')
                title = child.locator('[data-field="productName"]')
                child.locator('td.sheet-title').click(position=corner)
                expect(modal).to_contain_text(second['platform_sku'])
                expect(modal).to_contain_text(asin)
                modal.get_by_label('商品标题').fill('Discard this title')
                page.keyboard.press('Escape')
                expect(modal).to_have_count(0)
                title.click()
                expect(modal.get_by_label('商品标题')).to_have_value(saved['rows'][1]['visible']['productName'])
                modal.get_by_label('商品标题').fill('Wooden Chair in Navy Blue')
                apply_edit()
                assert viewport.evaluate('el => [el.scrollLeft, el.scrollTop]') == scroll
                child.locator('[data-field="keyFeatures"]').click()
                modal.get_by_text('＋ 添加更多').click()
                modal.get_by_label('卖点 2', exact=True).fill('Navy blue finish')
                modal.get_by_label('移除卖点 1', exact=True).click()
                modal.get_by_text('＋ 添加更多').click()
                modal.get_by_label('卖点 2', exact=True).fill('Wooden seat')
                modal.screenshot(path=str(output / 'variant-features.png'))
                apply_edit()
                child.locator('[data-field="shortDescription"]').click()
                modal.get_by_role('button', name='HTML 源码').click()
                modal.locator('textarea').fill('<p>Curved chair back.</p><p>Four solid legs.</p>')
                modal.get_by_text('返回正文').click()
                expect(modal.locator('.listing-richtext-body p')).to_have_count(2)
                modal.get_by_text('预览', exact=True).click()
                modal.screenshot(path=str(output / 'variant-description.png'))
                apply_edit()
                table.get_by_role('button', name='规格与图片').click()
                child.locator('.variant-image-button').first.click()
                modal.get_by_text('取消全选').click()
                modal.get_by_text('取消', exact=True).click()
                click_padding(child.locator('td.sheet-images'))
                expect(modal.locator('.preview')).to_have_count(1)
                modal.get_by_text('上传图片', exact=True).click()
                modal.locator('input[type=file]').set_input_files(str(output / 'variant-features.png'))
                expect(confirm).to_be_disabled()
                modal.get_by_text('开始上传').click()
                expect(modal.locator('.preview')).to_have_count(2)
                modal.get_by_text('外部图片', exact=True).click()
                external = 'https://example.com/side.jpg'
                modal.get_by_label('外部图片链接').fill(external + '\n' + external)
                modal.get_by_text('添加到已选图片').click()
                expect(modal.locator('.preview')).to_have_count(3)
                modal.get_by_label('图片 2 设为主图').click()
                modal.get_by_label('放大图片 1').click()
                expect(page.locator('.listing-image-dialog')).to_be_visible()
                page.keyboard.press('Escape')
                modal.get_by_text('图片库', exact=True).click()
                modal.locator('.preview').nth(2).drag_to(modal.locator('.preview').nth(1))
                modal.screenshot(path=str(output / 'variant-images.png'))
                apply_edit()
                after = client.get(base).json()['rows']
                updated = after[1]['visible']
                assert 'Wooden Chair in Navy Blue' in updated['productName']
                assert updated['keyFeatures'] == ['Navy blue finish', 'Wooden seat']
                assert 'Curved chair back.' in updated['shortDescription'] and 'Four solid legs.' in updated['shortDescription']
                assert updated['mainImageUrl'].startswith('/api/products/images/assets/')
                assert updated['productSecondaryImageURL'] == [external, saved['rows'][1]['visible']['mainImageUrl']]
                assert all(row['visible'] == saved['rows'][i]['visible'] for i, row in enumerate(after) if i != 1)
                menu = table.locator('.axis-menu')
                menu.locator('summary').click()
                for key in instrument_keys:
                    label = menu.locator(f'label[title="{key}"]')
                    text = label.inner_text().strip()
                    assert '\u4e00' <= text[0] <= '\u9fff' and '（' in text and text.endswith('）') and '_' not in text, key
                expect(menu.get_by_role('checkbox', name='拾音器类型（Pickup Type）', exact=True)).to_be_visible()
                expect(menu.get_by_role('checkbox', name='指板材质（String Instrument Fingerboard Material）', exact=True)).to_be_visible()
                menu.screenshot(path=str(output / 'attribute-names.png'))
                size_option = menu.locator('label').filter(has_text='尺寸').get_by_role('checkbox')
                size_option.check()
                expect(table.locator('[data-variant-key="size"]')).to_have_count(6)
                expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                page.reload()
                menu.locator('summary').click()
                expect(size_option).to_be_checked()
                size_option.uncheck()
                expect(table.locator('[data-variant-key="size"]')).to_have_count(0)
                expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                menu.locator('summary').click()
                bulk = table.get_by_role('button', name='批量修改', exact=True)
                dialog = page.get_by_role('dialog', name='批量修改目标库存')
                amount = dialog.get_by_role('spinbutton')
                apply_all = dialog.get_by_role('button', name='应用到 6 个 SKU')
                bulk.click()
                for invalid in ('', '-1', '1.5', '1000000000'):
                    amount.fill(invalid)
                    apply_all.click()
                    expect(dialog).to_be_visible()
                amount.fill('15')
                dialog.get_by_text('取消', exact=True).click()
                expect(stock).to_have_value('37')
                bulk.click()
                amount.fill('0')
                apply_all.click()
                expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                updated_rows = client.get(base).json()['rows']
                assert all(r['target_stock'] == 0 and r['visible']['variantAttributeNames'] == ['color']
                           for r in updated_rows)
                # Simulate unsaved platform and local anomalies on partially overlapping SKUs.
                def with_anomalies(route):
                    response = route.fetch()
                    data = response.json()
                    draft = data['document']
                    rows = draft['rows']
                    for index in (1, 2):
                        rows[index]['visible'].pop('mainImageUrl', None)
                    for index in (2, 3):
                        rows[index]['orderable']['price'] = 0
                    draft['results'][rows[4]['platform_sku']] = dict(status='unknown', message='待确认')
                    draft['results'][rows[5]['platform_sku']] = dict(status='unpublished', message='未发布')
                    route.fulfill(response=response, json={**data, **configuration})
                page.route(origin + '/api/prelisting/batches/' + batch['id'] + '/walmart/prepare*', with_anomalies)
                page.reload()
                expect(table.locator('tbody tr')).to_have_count(6)
                status_filter.click()
                def condition(label):
                    return page.locator('.sku-filters').get_by_role('checkbox', name=label, exact=True)
                selected_review = page.get_by_role('button', name='校验选中')
                condition('缺主图').check()
                expect(table.locator('tbody tr')).to_have_count(2)
                expect(table.locator('tr.active')).to_contain_text(second['platform_sku'])
                condition('缺价格').check()
                expect(table.locator('tbody tr')).to_have_count(3)
                bulk.click()
                # Both unknown and unpublished allow draft edits, including hidden rows.
                expect(apply_all).to_be_visible()
                dialog.get_by_text('取消', exact=True).click()
                expect(table.locator('.variant-match')).to_have_count(3)
                expect(cards).to_contain_text('筛选命中 3 / 6')
                expect(table.locator('th.optional-column')).to_have_count(0)
                page.get_by_label('全选当前筛选商品进行校验').check()
                expect(selected_review).to_contain_text('选中（3）')
                table.get_by_role('button', name='对照整组').click()
                expect(table.locator('tbody tr')).to_have_count(6)
                expect(choices.first).to_be_disabled()
                expect(table.locator('input.variant-select:checked')).to_have_count(3)
                table.get_by_role('button', name='只看命中').click()
                shared.get_by_role('button', name='查看选填项').click()
                shared.evaluate("el => el.scrollIntoView({block:'start'})")
                page.evaluate('window.scrollBy(0,-125)')
                assert shared.locator('.shared-values button').first.bounding_box()['height'] < 56
                page.screenshot(path=str(output / 'multi-filter.png'))
                condition('缺主图').uncheck()
                expect(selected_review).to_contain_text('选中（2）')
                expect(table.locator('tbody tr')).to_have_count(2)
                condition('处理异常').check()
                expect(table.locator('tbody tr')).to_have_count(4)
                condition('缺价格').uncheck()
                expect(table.locator('tbody tr')).to_have_count(2)
                expect(table).to_contain_text('结果待确认')
                expect(table).to_contain_text('未发布')
                navigation.get_by_text('处理结果').click()
                expect(page.locator('.listing-results .data-table tbody tr')).to_have_count(2)
                navigation.get_by_text('商品刊登资料').click()
                expect(selected_review).to_contain_text('选中（0）')
                condition('处理异常').uncheck()
                condition('已发布').check()
                expect(page.get_by_text('没有符合条件的 SKU', exact=True)).to_be_visible()
                page.get_by_role('button', name='清空筛选').click()
                expect(table.locator('tbody tr')).to_have_count(6)
                expect(condition('同组选填缺失（提醒）')).to_have_count(0)
                table.get_by_role('button', name='查看选填项').click()
                expect(sizes).to_have_count(6)
                # Reproduce a submitted primary with legacy modelNumber axes and
                # one failed child. Exercise the real draft save and reload.
                page.unroute(origin + '/api/prelisting/batches/' + batch['id'] + '/walmart/prepare*', with_anomalies)
                draft = client.get(base).json()
                legacy = draft['rows']
                failed = second['platform_sku']
                results = {}
                for row in legacy:
                    sku = row['platform_sku']
                    row['visible']['variantAttributeNames'] = ['modelNumber']
                    row.pop('variant_reviewed_fields', None)
                    results[sku] = dict(status='failed' if sku == failed else 'published', errors=[], message='测试')
                snapshot = json.dumps(legacy)
                with catalog.connect() as db:
                    db.execute('UPDATE walmart_listing_documents SET rows_json=?,validation_json=? WHERE batch_id=?',
                               (snapshot, '{}', batch['id']))
                    db.execute('INSERT INTO walmart_listing_attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                               ('legacy', batch['id'], doc['store']['id'], doc['validation']['partner_id'],
                                1, draft['revision'], 'legacy', 'test', 'complete', 'mock', '{}', snapshot,
                                json.dumps(results), '', batch['created_at'], batch['created_at']))
                page.reload()
                expect(table).to_contain_text('本批 1 个可编辑 SKU')
                expect(table.locator('.primary-picker select')).to_be_disabled()
                expect(menu.locator('summary')).to_have_text('选择规格属性')
                menu.locator('summary').click()
                color_option = menu.locator('label').filter(has_text='颜色').get_by_role('checkbox')
                color_option.check()
                expect(table.locator('[data-variant-key="color"]')).to_have_count(6)
                expect(page.locator('.listing-save-state')).to_have_text('资料已保存')
                page.reload()
                menu.locator('summary').click()
                expect(color_option).to_be_checked()
                for before, row in zip(legacy, client.get(base).json()['rows']):
                    if row['platform_sku'] == failed:
                        assert row['visible']['variantAttributeNames'] == ['color']
                    else:
                        assert row == before
                assert not errors, errors
                browser.close()
            print('Passed: shared and differing optional fields, scoped multi-status selection, pinned identities, targeted stock edits, separate group color, ASIN identity, legacy type repair, family category editing and fields.')
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            catalog.close()


if __name__ == '__main__':
    main()

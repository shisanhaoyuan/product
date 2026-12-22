"""Local UI verification only: intercept all Walmart store queries."""
import os
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

BASE = os.environ.get('CATALOG_TEST_URL', 'http://127.0.0.1:8765')


def check():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width': 1440, 'height': 950})
        errors, calls = [], []
        accounts = [dict(id=2, name='CA 02', marketplace='CA'),
                    dict(id=1, name='US 01', marketplace='US'),
                    dict(id=3, name='CA 03', marketplace='CA')]
        page.on('pageerror', lambda error: errors.append(str(error)))

        def stores(route):
            path = urlsplit(route.request.url)
            assert route.request.method == 'GET'
            if path.path == '/api/store-items':
                return route.fulfill(json=accounts)
            query = parse_qs(path.query)
            calls.append(query)
            if query['scope'] == ['summary']:
                if path.path == '/api/store-items/3/quality':
                    return route.fulfill(status=502, json={'detail':'店铺授权不足'})
                return route.fulfill(json=dict(summary=dict(overall=81 if '/2/' in path.path else 74.3),
                                               cached_at=1797840000))
            assert query.pop('scope') == ['items']
            if path.path == '/api/store-items/2/quality':
                if query.get('cursor'):
                    assert query['cursor'] == ['200']
                    return route.fulfill(json=dict(items=[], total=200, cursor='', cached_at=1797840000))
                assert query == {'max_score': ['100']}
                return route.fulfill(json=dict(
                    items=[dict(sku=f'CA-{i:02}', name='Chair', product_type='Chairs',
                                scores=dict(overall=85), issues=[]) for i in range(1, 201)],
                    total=None, cursor='200', cached_at=1797840000))
            assert path.path == '/api/store-items/1/quality'
            if query.get('sku'):
                return route.fulfill(json=dict(items=[], total=0, cursor='', cached_at=1797840000))
            second = bool(query.get('cursor'))
            issue = dict(field='count_per_pack', code='MISSING', message='Missing', editable=True)
            row = dict(sku='CHAIR-02' if second else 'CHAIR-01', name='Office chair', product_type='Office Chairs',
                       issues=[issue, issue], scores=dict(overall=70.1, content=0, offer=None))
            route.fulfill(json=dict(items=[row], total=2, cursor='' if second else 'next+/=',
                                    cached_at=1797840000))

        page.route('**/api/store-items**', stores)
        page.goto(BASE+'/#/listing-quality')
        market = page.get_by_role('combobox', name='站点')
        expect(page.get_by_role('combobox')).to_have_count(1)
        expect(market).to_have_value('US')
        expect(page.locator('.metrics > div')).to_have_count(7)
        expect(page.locator('.metrics')).to_contain_text('74.3')
        assert len(calls) == 1
        page.get_by_role('button', name='查看商品明细').click()
        expect(page.locator('tbody')).to_contain_text('CHAIR-01')
        expect(page.locator('.tags')).to_contain_text('每包数量 · 缺少属性')
        expect(page.locator('.tags')).to_contain_text('核对单包内的实际件数')
        expect(page.locator('td').nth(3)).to_have_text('0')
        expect(page.locator('td').nth(4)).to_have_text('—')
        page.get_by_role('button', name='查看 · 2').click()
        page.get_by_text('平台原文').first.click()
        expect(page.locator('.details')).to_contain_text('Missing')
        page.get_by_role('button', name='统计全部匹配项').click()
        expect(page.locator('.tags')).to_contain_text('2 个 SKU')
        assert calls[-1]['cursor'] == ['next+/=']
        page.get_by_role('button', name='下一页').click()
        expect(page.locator('tbody')).to_contain_text('CHAIR-02')
        page.get_by_role('button', name='刷新商品明细').click()
        expect(page.locator('tbody')).to_contain_text('CHAIR-01')
        page.get_by_role('button', name='统计全部匹配项').click()
        expect(page.locator('.tags')).to_contain_text('2 个 SKU')
        assert all(query.get('refresh') == ['true'] for query in calls[-2:])
        page.get_by_text('店内精确查询').click()
        page.get_by_placeholder('精确查询').fill('UNKNOWN')
        page.get_by_role('button', name='查询', exact=True).click()
        expect(page.locator('tbody')).to_contain_text('未返回匹配')
        assert calls[-1]['sku'] == ['UNKNOWN']
        market.select_option('CA')
        expect(page.locator('.shop')).to_have_count(2)
        expect(page.get_by_role('alert')).to_have_text('店铺授权不足')
        expect(page.locator('tbody')).to_have_count(0)
        page.locator('.shop').first.get_by_role('button', name='查看商品明细').click()
        expect(page.locator('tbody')).to_contain_text('CA-01')
        expect(page.locator('.metrics')).to_contain_text('81')
        expect(page.locator('.metrics > div')).to_have_count(4)
        expect(page.get_by_placeholder('精确查询')).to_have_value('')
        expect(page.get_by_role('heading', name='常见扣分原因与改进建议')).to_contain_text('已读取部分')
        page.get_by_role('button', name='下一页').click()
        expect(page.get_by_role('heading', name='常见扣分原因与改进建议')).to_contain_text('全部匹配结果 · 200 / 200 SKU')
        expect(page.locator('tbody')).to_contain_text('CA-01')
        expect(page.get_by_role('button', name='下一页')).to_be_disabled()
        page.reload()
        expect(page.locator('tbody')).to_contain_text('CA-01')
        expect(market).to_have_value('CA')
        market.select_option('US')
        expect(page.locator('.metrics')).to_contain_text('74.3')
        page.get_by_role('button', name='查看商品明细').click()
        expect(page.locator('tbody')).to_contain_text('CHAIR-01')
        expect(page.locator('.tags')).to_contain_text('1 个 SKU')
        accounts.pop(1)
        page.reload()
        expect(page.locator('.metrics')).to_contain_text('81')
        expect(market).to_have_value('CA')
        expect(market.locator('option[value=US]')).to_have_js_property('disabled', True)
        page.set_viewport_size({'width': 390, 'height': 844})
        assert page.locator('.quality').evaluate('e => e.scrollWidth <= e.clientWidth + 1')
        assert not errors, errors
        browser.close()


if __name__ == '__main__':
    check()

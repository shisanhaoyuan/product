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
                    dict(id=1, name='US 01', marketplace='US')]
        page.on('pageerror', lambda error: errors.append(str(error)))

        def stores(route):
            path = urlsplit(route.request.url)
            assert route.request.method == 'GET'
            if path.path == '/api/store-items':
                return route.fulfill(json=accounts)
            query = parse_qs(path.query)
            calls.append(query)
            if path.path == '/api/store-items/2/quality':
                assert query == {'max_score': ['100']}
                return route.fulfill(json=dict(
                    items=[dict(sku='CA-01', name='Chair', product_type='Chairs',
                                scores=dict(overall=85), issues=[])],
                    total=1, cursor='', cached_at=1797840000, summary=dict(overall=81)))
            assert path.path == '/api/store-items/1/quality'
            if query.get('sku'):
                return route.fulfill(json=dict(items=[], total=0, cursor='', cached_at=1797840000))
            second = bool(query.get('cursor'))
            issue = dict(field='material', code='MISSING', message='Missing', editable=True)
            row = dict(sku='CHAIR-02' if second else 'CHAIR-01', name='Office chair', product_type='Office Chairs',
                       issues=[issue, issue], scores=dict(overall=70.1, content=0, offer=None))
            route.fulfill(json=dict(items=[row], total=2, cursor='' if second else 'next+/=',
                                    cached_at=1797840000, summary=dict(overall=74.3, content=62)))

        page.route('**/api/store-items**', stores)
        page.goto(BASE+'/#/listing-quality')
        expect(page.locator('tbody')).to_contain_text('CHAIR-01')
        market = page.get_by_role('combobox', name='站点')
        store = page.get_by_role('combobox', name='店铺')
        expect(market).to_have_value('US')
        expect(store.locator('option')).to_have_text(['US 01'])
        expect(page.locator('.metrics')).to_contain_text('74.3')
        expect(page.locator('td').nth(3)).to_have_text('0')
        expect(page.locator('td').nth(4)).to_have_text('—')
        page.get_by_role('button', name='查看 · 2').click()
        expect(page.locator('.details')).to_contain_text('Missing')
        page.get_by_role('button', name='统计全部匹配项').click()
        expect(page.locator('.tags')).to_contain_text('2 个 SKU')
        assert calls[-1]['cursor'] == ['next+/=']
        page.get_by_role('button', name='下一页').click()
        expect(page.locator('tbody')).to_contain_text('CHAIR-02')
        page.get_by_role('button', name='刷新评分').click()
        expect(page.locator('tbody')).to_contain_text('CHAIR-01')
        page.get_by_role('button', name='统计全部匹配项').click()
        expect(page.locator('.tags')).to_contain_text('2 个 SKU')
        assert all(query.get('refresh') == ['true'] for query in calls[-2:])
        page.get_by_placeholder('精确查询').fill('UNKNOWN')
        page.get_by_role('button', name='查询', exact=True).click()
        expect(page.locator('tbody')).to_contain_text('未返回匹配')
        assert calls[-1]['sku'] == ['UNKNOWN']
        market.select_option('CA')
        expect(store.locator('option')).to_have_text(['CA 02'])
        expect(page.locator('tbody')).to_contain_text('CA-01')
        expect(page.locator('.metrics')).to_contain_text('81')
        expect(page.get_by_placeholder('精确查询')).to_have_value('')
        expect(page.get_by_role('button', name='下一页')).to_be_disabled()
        page.reload()
        expect(page.locator('tbody')).to_contain_text('CA-01')
        expect(market).to_have_value('CA')
        market.select_option('US')
        expect(page.locator('tbody')).to_contain_text('CHAIR-01')
        expect(page.locator('.metrics')).to_contain_text('74.3')
        expect(page.locator('.tags')).to_contain_text('1 个 SKU')
        accounts.pop()
        page.reload()
        expect(page.locator('tbody')).to_contain_text('CA-01')
        expect(market).to_have_value('CA')
        expect(market.locator('option[value=US]')).to_have_js_property('disabled', True)
        page.set_viewport_size({'width': 390, 'height': 844})
        assert page.locator('.quality').evaluate('e => e.scrollWidth <= e.clientWidth + 1')
        assert not errors, errors
        browser.close()


if __name__ == '__main__':
    check()

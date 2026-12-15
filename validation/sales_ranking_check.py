"""Offline browser check: built frontend, mocked API, isolated Chromium profile.

Run after npm run build. No account credentials or real Marketplace requests.
"""
import asyncio
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]


class QuietHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith('/assets/dist/'):
            self.path = self.path.removeprefix('/assets/dist')
        super().do_GET()

    def log_message(self, *_):
        pass


async def check(origin):
    state = {'mode': 'ready', 'calls': [], 'posts': 0, 'delay': 0, 'polls': 0}
    errors = []
    stores = [dict(id=13, name='MYZ-L-12', marketplace='CA'), dict(id=21, name='MYZ-L-21', marketplace='US')]

    def board(query):
        p = int(query.get('page', ['1'])[0])
        store = int(query.get('store_id', ['0'])[0])
        rows = [dict(spu_key=f'product:{i}', mapped=1, listing_id='', source='Amazon', asin=f'B{i:09d}',
                     title=f'月度畅销商品 {i + 1} · 收纳床头柜', image='', source_url=f'https://www.amazon.com/dp/B{i:09d}',
                     units=100 - i, store_count=2, sku_count=51, rank=i + 1) for i in range((p - 1) * 20, min(p * 20, 25))]
        coverage = [s | dict(state=state['mode'], synced_at='2026-12-15T01:00:00Z', data_as_of='2026-12-15T00:00:00Z', message='')
                    for s in stores if not store or store == s['id']]
        return dict(items=rows, total=25, units=2200, spu_count=25, unmapped=0, stores=stores, coverage=coverage, page=p, page_size=20)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel='chrome', headless=True)
        page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
        page.on('pageerror', lambda e: errors.append(str(e)))

        async def respond(route):
            req = route.request
            url = urlsplit(req.url)
            if not req.url.startswith(origin + '/'):
                return await route.abort()
            if not url.path.startswith('/api/'):
                return await route.continue_()
            query = parse_qs(url.query)
            if url.path == '/api/auth/me':
                value = {'enabled': False, 'user': None}
            elif url.path == '/api/sales-ranking/sync':
                assert req.method == 'POST'
                state['posts'] += 1
                state['mode'] = 'queued'
                value = {'queued': 2}
            elif url.path == '/api/sales-ranking/details':
                value = dict(items=[dict(sku='MY12ABCDEF', store_name='MYZ-L-12', marketplace='CA', units=7, title='Variant')], total=51)
                state['calls'].append((url.path, query))
            elif url.path == '/api/sales-ranking':
                state['calls'].append((url.path, query))
                if state['mode'] == 'queued':
                    state['polls'] += 1
                    if state['polls'] > 1:
                        state['mode'] = 'ready'
                if state['delay']:
                    await asyncio.sleep(state['delay'])
                value = board(query)
            elif url.path == '/api/store-items':
                value = []
            elif url.path == '/api/stats':
                value = {}
            else:
                value = {'items': [], 'total': 0, 'stores': [], 'counts': {}}
            await route.fulfill(status=200, content_type='application/json', body=json.dumps(value))

        await page.route('**/*', respond)
        try:
            await page.goto(origin + '/#/sales-ranking')
            await expect(page.get_by_role('heading', name='商品销量总榜')).to_be_visible()
            await expect(page.locator('.sales-table button', has_text='展开')).to_have_count(20)
            await page.locator('.sales-table button', has_text='展开').first.click()
            await expect(page.locator('.detail-table')).to_contain_text('MY12ABCDEF')
            await page.locator('.detail-row').get_by_role('button', name='下一页').click()
            assert state['calls'][-1][1]['page'] == ['2']
            await page.get_by_label('跳转页码').fill('2')
            await page.get_by_label('跳转页码').press('Tab')
            await expect(page.locator('.sales-table button', has_text='展开')).to_have_count(5)
            await page.get_by_label('店铺', exact=True).select_option('13')
            await expect(page.get_by_label('跳转页码')).to_have_value('1')
            await expect(page.locator('.sales-table button', has_text='展开')).to_have_count(20)
            assert state['calls'][-1][1]['store_id'] == ['13']
            assert state['posts'] == 0
            await page.get_by_role('button', name='同步所选店铺月销量').click()
            await expect(page.locator('.sales-coverage')).to_contain_text('正在后台同步')
            await expect(page.locator('.sales-coverage')).to_contain_text('店铺数据已就绪', timeout=10000)
            assert state['posts'] == 1
            await page.screenshot(path='/tmp/jiwu-sales-ranking-desktop.png', full_page=True)
            for width in (1280, 1024, 800, 390):
                await page.set_viewport_size({'width': width, 'height': 900})
                await expect(page.get_by_role('button', name='同步所选店铺月销量')).to_be_visible()
                overflow = await page.evaluate('document.documentElement.scrollWidth > innerWidth + 2')
                assert not overflow, f'horizontal page overflow at {width}px'
            await page.screenshot(path='/tmp/jiwu-sales-ranking-mobile.png', full_page=True)
            # Leave while a request is pending: it must not start polling on the next page.
            state['mode'] = 'running'
            state['delay'] = 1
            await page.get_by_role('button', name='刷新缓存结果').click()
            await page.get_by_role('link', name='店铺订单', exact=True).click()
            await expect(page.get_by_role('heading', name='店铺订单')).to_be_visible()
            before = len(state['calls'])
            await page.wait_for_timeout(6500)
            assert len(state['calls']) == before
            assert not errors, errors
            print('PASS: pagination, details, store filter, explicit sync, polling, navigation cancellation, responsive layouts')
        finally:
            await browser.close()


if __name__ == '__main__':
    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=str(ROOT / 'web/dist')))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        asyncio.run(check(f'http://127.0.0.1:{server.server_port}'))
    finally:
        server.shutdown()
        server.server_close()

"""Browser checks for shared range controls; no remote APIs or persistent data."""
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from catalog.app import create_app
from test_product_ranges import range_fixture


def main():
    with tempfile.TemporaryDirectory(prefix='jiwu-product-range-ui-') as directory, pytest.MonkeyPatch.context() as patch:
        patch.setenv('CATALOG_AUTH_ENABLED','0')
        patch.setenv('CATALOG_LISTING_AI_ENABLED','0')
        app=create_app(Path(directory)/'catalog.db')
        app.state.catalog.ingest(range_fixture())
        with app.state.catalog.connect() as db:
            db.execute("""UPDATE listing_import_attribution SET imported_at=(
                SELECT CASE sku WHEN 'AMAZON' THEN '2026-12-23T02:59:59+00:00'
                                WHEN 'SINGLE' THEN '2026-12-23T03:00:00+00:00'
                                ELSE '2026-12-23T16:45:00+00:00' END
                FROM current_listings WHERE id=listing_import_attribution.listing_id)""")
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='error'))
        thread=threading.Thread(target=server.run,daemon=True);thread.start()
        try:
            for _ in range(100):
                if server.started:break
                time.sleep(.05)
            assert server.started
            origin=f'http://127.0.0.1:{port}'
            output=Path('/tmp/jiwu-product-ranges');output.mkdir(parents=True,exist_ok=True)
            with sync_playwright() as playwright:
                browser=playwright.chromium.launch(channel='chrome',headless=True)
                page=browser.new_page(viewport={'width':1440,'height':1000})
                errors,writes=[],[]
                page.on('pageerror',lambda e: errors.append(str(e)))
                page.on('request',lambda r: writes.append(r.url) if r.method=='POST' else None)
                page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
                for name,path,total,available,stock,price in (
                    ('us','/giga-products',2,1,'33','69.33'),
                    ('canada','/giga-canada-products',1,1,'5','55'),
                    ('saleyee','/saleyee-products',2,1,'19','22.50'),
                    ('amazon','/products',3,2,'15','100.25'),
                ):
                    page.goto(origin+'/#'+path)
                    count=page.locator('.heading-count')
                    expect(count).to_have_text(str(total))
                    page.locator('summary[aria-label^="筛选库存："]').click()
                    page.get_by_role('button',name='有库存（可售库存大于 0）',exact=True).click()
                    expect(count).to_have_text(str(available))
                    range_box=page.get_by_role('group',name='库存与价格范围',exact=True)
                    range_box.get_by_role('spinbutton',name='库存下限',exact=True).fill(stock)
                    range_box.get_by_role('spinbutton',name='库存上限',exact=True).fill(stock)
                    range_box.get_by_role('spinbutton',name='价格下限',exact=True).fill(price)
                    range_box.get_by_role('spinbutton',name='价格上限',exact=True).fill(price)
                    page.get_by_role('button',name='查询商品',exact=True).click()
                    expect(count).to_have_text('1')
                    expect(range_box).to_contain_text('范围已应用')
                    assert 'stock_min='+stock in page.url
                    page.reload()
                    expect(count).to_have_text('1')
                    expect(range_box.get_by_role('spinbutton',name='价格下限',exact=True)).to_have_value(price)
                    # Invalid bounds never navigate or silently broaden the selection.
                    saved_url=page.url
                    range_box.get_by_role('spinbutton',name='库存下限',exact=True).fill('40')
                    range_box.get_by_role('spinbutton',name='库存上限',exact=True).fill('1')
                    expect(range_box).to_contain_text('库存下限不能大于上限')
                    expect(range_box.get_by_role('button',name='筛选范围',exact=True)).to_be_disabled()
                    range_box.get_by_role('spinbutton',name='库存上限',exact=True).press('Enter')
                    page.get_by_role('button',name='查询商品',exact=True).click()
                    assert page.url==saved_url
                    range_box.get_by_role('button',name='清空范围',exact=True).click()
                    expect(count).to_have_text(str(available))
                    expect(range_box.get_by_role('spinbutton',name='库存下限',exact=True)).to_have_value('')
                    # One-sided bounds apply along with the inventory dropdown.
                    range_box.get_by_role('spinbutton',name='价格上限',exact=True).fill('10')
                    range_box.get_by_role('button',name='筛选范围',exact=True).click()
                    expect(count).to_have_text('0')
                    page.locator('#reset').click()
                    expect(count).to_have_text(str(total))
                    expect(range_box.get_by_role('spinbutton',name='价格上限',exact=True)).to_have_value('')
                    # Draft survives unrelated route filters; reset also clears an unapplied draft.
                    range_box.get_by_role('spinbutton',name='价格上限',exact=True).fill('123.45')
                    page.locator('summary[aria-label^="筛选库存："]').click()
                    page.get_by_role('button',name='有库存（可售库存大于 0）',exact=True).click()
                    expect(range_box.get_by_role('spinbutton',name='价格上限',exact=True)).to_have_value('123.45')
                    page.locator('#reset').click()
                    expect(range_box.get_by_role('spinbutton',name='价格上限',exact=True)).to_have_value('')
                    page.locator('#filters').screenshot(path=str(output/(name+'-filters.png')))
                    if name=='amazon':
                        date=page.get_by_label('导入起始日期')
                        hour=page.get_by_label('导入起始小时')
                        date.fill('2026-12-23')
                        expect(hour).to_be_enabled()
                        hour.select_option('11')
                        expect(count).to_have_text('2')
                        page.reload()
                        expect(count).to_have_text('2')
                        expect(hour).to_have_value('11')
                        expect(date).to_have_value('2026-12-23')
                        page.locator('.import-hour-filter').screenshot(path=str(output/'import-start.png'))
                        page.get_by_label('清除导入时间').click()
                        expect(count).to_have_text('3')
                        expect(hour).to_be_disabled()
                        page.set_viewport_size({'width':390,'height':844})
                        range_box.scroll_into_view_if_needed()
                        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                        page.screenshot(path=str(output/'mobile-filters.png'))
                assert not errors,errors
                assert not writes,writes
                page.set_viewport_size({'width':1440,'height':1000})
                page.get_by_text('全选本页',exact=True).click()
                page.get_by_role('button',name='预上架',exact=True).click()
                cards=page.locator('.variant-selection-sku')
                expect(cards).to_have_count(4)
                expect(cards.filter(has_text='B000000001')).to_contain_text('商品库价格 · $9.99')
                expect(cards.filter(has_text='B000000002')).to_contain_text('商品库价格 · $100.25')
                expect(cards.filter(has_text='B000000011')).to_contain_text('商品库价格 · $20.00')
                expect(cards.filter(has_text='B000000012')).to_contain_text('商品库价格 · 未获取')
                page.locator('.variant-selection').screenshot(path=str(output/'selection-prices.png'))
                page.keyboard.press('Escape')
                page.get_by_role('button',name='展开子变体').click()
                expect(page.locator('.variant-preview-item')).to_have_count(2)
                range_box.get_by_role('spinbutton',name='价格下限',exact=True).fill('80')
                page.get_by_role('button',name='查询商品',exact=True).click()
                expect(page.locator('.heading-count')).to_have_text('1')
                expect(page.locator('.product-card .price')).to_contain_text('$100.25')
                expect(page.locator('.product-card .price')).not_to_contain_text('$9.99')
                # A new query clears the lazy variant preview; reopen it for the new result.
                page.get_by_role('button',name='展开子变体').click()
                expect(page.locator('.variant-preview-item')).to_have_count(1)
                expect(page.locator('.variant-preview-item')).to_contain_text('B000000002')
                page.get_by_text('全选本页',exact=True).click()
                page.get_by_role('button',name='预上架',exact=True).click()
                expect(cards).to_have_count(1)
                expect(cards).to_contain_text('B000000002')
                expect(cards).to_contain_text('$100.25')
                page.keyboard.press('Escape')
                range_box.get_by_role('button',name='清空范围',exact=True).click()
                expect(page.locator('.heading-count')).to_have_text('3')
                page.get_by_role('button',name='展开子变体').click()
                expect(page.locator('.variant-preview-item')).to_have_count(2)
                assert not errors,errors
                browser.close()
            print('Passed: all four libraries, in-stock toggle, inclusive ranges, Enter/apply, invalid bounds, reload, clear/reset, mobile, child selection prices and missing-price labels.')
        finally:
            server.should_exit=True;thread.join(timeout=10)


if __name__=='__main__':main()

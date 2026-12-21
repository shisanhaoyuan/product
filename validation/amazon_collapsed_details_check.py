"""离线重放真实商品折叠详情，通过同一套插件脚本验证采集到填充的链路。"""
from pathlib import Path
import sys
from playwright.sync_api import sync_playwright
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from catalog.source_capture import amazon_source
from catalog.listing_source_evidence import amazon_details
from catalog.listing_generation import mapped_value

ASIN = 'B0BM9KGHBD'
with sync_playwright() as p:
    browser = p.chromium.launch(channel='chrome', headless=True)
    page = browser.new_page()
    page.route('**/*', lambda route: route.fulfill(content_type='text/html', body=(ROOT/'tests/fixtures/amazon/b0bm9kghbd-collapsed-details.html').read_text()))
    page.goto(f'https://www.amazon.com/dp/{ASIN}')
    for file in ('offers.js', 'product.js', 'gallery.js', 'location-state.js'):
        page.add_script_tag(path=str(ROOT/'browser-helper'/file))
    page.evaluate('''() => { window.submissions=[]; window.chrome={runtime:{sendMessage:async data=>{
      if(data.action==='task')return {asin:'B0BM9KGHBD',mode:'source',marketplace:'US'};
      if(data.action==='page'){submissions.push(data);return {accepted:true};}
    }}}; }''')
    page.add_script_tag(path=str(ROOT/'browser-helper/amazon.js'))
    page.wait_for_function('submissions.length === 1', timeout=15000)
    html = page.evaluate('submissions[0].html')
    details = amazon_details(html, ASIN)
    attrs = details['content.attributes']
    assert attrs['Color'] == 'Grey', attrs
    assert attrs['Number of Drawers'] == '3', attrs
    assert attrs['Item Depth'] == '13.8 inches', attrs
    assert attrs['Material Type'] == 'particle board', attrs
    shape = {'type':'object', 'properties':{'unit':{'type':'string','enum':['in']},'measure':{'type':'number'}},'required':['unit','measure']}
    for key, value in [('assembledProductHeight',26.8),('assembledProductWidth',17.7),('assembledProductDepth',13.8)]:
        assert mapped_value(key, shape, details)[0] == dict(unit='in',measure=value), key
    assert amazon_source(html, ASIN)['shipping'] == '9.99'
    assert page.locator('#productDetails_expanderSectionTables .a-expander-content').first.is_hidden()
    page.set_content('''<input id="ASIN" value="B0BM9KGHBD">
      <div id="inline-twister-row-color_name">
        <button aria-checked="false" aria-label="Blue"></button>
        <button aria-checked="true" data-asin="B0BM9KGHBD" aria-label="Color: Red &amp; White"></button>
      </div>''')
    page.add_script_tag(path=str(ROOT/'browser-helper/product.js'))
    def captured_color():
        result = page.evaluate("document.querySelector('#ASIN').outerHTML + jiwuProductDetails()")
        return mapped_value('color', {'type':'string'}, amazon_details(result, ASIN))[0]
    assert captured_color() == 'Red / White'
    page.locator('[aria-checked=true]').evaluate("el => el.dataset.asin='B000000002'")
    assert captured_color() is None
    page.locator('#inline-twister-row-color_name').evaluate("""el => {
        el.id = 'variation_color_name';
        el.innerHTML = '<span class="selection" data-asin="B0BM9KGHBD">Red/White</span>';
    }""")
    assert captured_color() == 'Red / White'
    page.locator('.selection').evaluate("el => el.dataset.asin='B000000002'")
    assert captured_color() is None
    print(f'{ASIN}: {len(attrs)} attributes, Grey, D/W/H=13.8/17.7/26.8 in, shipping=$9.99; original page remains collapsed')
    browser.close()

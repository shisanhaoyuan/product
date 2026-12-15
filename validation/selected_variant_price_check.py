"""用本地页面运行真实插件报价读取器，验证选中变体原价不串价。"""
from pathlib import Path
import sys
from playwright.sync_api import sync_playwright
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from catalog.source_capture import amazon_source
ASIN = 'B0G1MZYCV5'


def card(asin, selected, original, current):
    return f'<li data-defaultasin="{asin}" class="{selected}"><span>${current}</span><span class="reference">${original}</span> With Prime</li>'


with sync_playwright() as p:
    browser = p.chromium.launch(channel='chrome', headless=True)
    page = browser.new_page()
    for market, postal in [('US','10001'), ('CA','M5V 3L9')]:
        for selected_asin, expected in [(ASIN, '119.99'), ('B0G1MZDQTZ', None)]:
            page.goto('about:blank')
            page.set_content(f'''<style>.reference {{text-decoration:line-through}}</style>
            <input id="ASIN" value="{ASIN}"><span id="glow-ingress-line2">{postal}</span>
            <div id="variation_color_name">{card('B0G1MZDQTZ','','139.99','119.99')}
            {card(selected_asin,'swatchSelect','119.99','99.99')}</div>''')
            page.add_script_tag(path=str(ROOT/'browser-helper/offers.js'))
            page.evaluate('globalThis.reader=jiwuOfferReader(); globalThis.html=""')
            # 使用测试时钟跳过缺价等待，正常轮询仍覆盖稳定片段路径。
            page.evaluate('Date.now = () => 9999999999999')
            html = page.evaluate('reader()')
            quote = amazon_source(f'<input id="ASIN" value="{ASIN}">'+html, ASIN, market)
            assert quote.get('original_price') == expected, quote
            assert quote.get('price') is None, quote
    # Prime 区域过滤不能丢掉当前商品公开展示的划线原价。
    cases = [
        ('prime-main-reference', '<div id="apex_desktop_primeSavingsUpsellAccordionRow"><div id="corePriceDisplay_desktop_feature_div"><span class="a-price"><span class="a-offscreen">$99.99</span></span>List Price: <span class="a-price a-text-price"><span class="a-offscreen">$119.99</span></span></div></div>', '119.99'),
        ('css-only-main-reference', '<div id="corePriceDisplay_desktop_feature_div"><div class="reference">$119.99</div><span class="a-price"><span class="a-offscreen">$99.99</span></span></div>', '119.99'),
        ('div-card-reference', f'<div id="variation_color_name"><div class="swatchSelect" data-asin="{ASIN}"><div class="reference">$119.99</div><div>$99.99 With Prime</div></div></div>', '119.99'),
        ('ad-reference-excluded', '<div id="sponsored"><div id="corePriceDisplay_desktop_feature_div"><s><span class="a-offscreen">$999.99</span></s></div></div>', None),
        ('hidden-reference-excluded', '<div style="display:none"><div id="corePriceDisplay_desktop_feature_div"><s><span class="a-offscreen">$999.99</span></s></div></div>', None),
        ('foreign-reference-excluded', '<div id="corePriceDisplay_desktop_feature_div"><div class="reference">CA$119.99</div></div>', None),
    ]
    for name, markup, expected in cases:
        page.goto('about:blank')
        page.set_content(f'<style>.reference {{text-decoration:line-through}}</style><input id="ASIN" value="{ASIN}"><span id="glow-ingress-line2">10001</span>{markup}')
        page.add_script_tag(path=str(ROOT/'browser-helper/offers.js'))
        page.evaluate('globalThis.reader=jiwuOfferReader(); Date.now = () => 9999999999999')
        html = page.evaluate('reader()')
        quote = amazon_source(f'<input id="ASIN" value="{ASIN}">'+html, ASIN)
        assert quote.get('original_price') == expected, (name, quote)
    # 从真实 ASIN 页提取的脱敏 DOM：新版 twister 单选框与普通价旁的 Prime 推广。
    page.goto('about:blank')
    page.set_content((ROOT/'tests/fixtures/amazon/b0g1mzycv5-price.html').read_text())
    page.add_script_tag(path=str(ROOT/'browser-helper/offers.js'))
    page.evaluate('globalThis.reader=jiwuOfferReader(); Date.now = () => 9999999999999')
    html = page.evaluate('reader()')
    quote = amazon_source(f'<input id="ASIN" value="{ASIN}">'+html, ASIN)
    assert quote['price'] == quote['original_price'] == '119.99', quote
    assert 'Join Prime' not in html and '$99.99' not in html, html
    # 普通价切换隐藏划线区域时，保留切换前已看到的同 ASIN 原价；换 ASIN 必须清空。
    page.goto('about:blank')
    page.set_content(f'''<input id="ASIN" value="{ASIN}"><span id="glow-ingress-line2">10001</span>
    <div id="primeSavings"><div id="corePriceDisplay_desktop_feature_div"><s><span class="a-offscreen">$119.99</span></s></div></div>
    <div id="rightCol"><span onclick="document.getElementById('primeSavings').hidden=true;this.remove()">Regular Price</span></div>''')
    page.add_script_tag(path=str(ROOT/'browser-helper/offers.js'))
    page.evaluate('globalThis.reader=jiwuOfferReader(); Date.now = () => 9999999999999')
    assert page.evaluate('reader()') == ''
    html = page.evaluate('reader()')
    assert amazon_source(f'<input id="ASIN" value="{ASIN}">'+html, ASIN)['original_price'] == '119.99'
    page.evaluate("document.getElementById('ASIN').value='B0G1MZDQTZ'")
    html = page.evaluate('reader()')
    assert not amazon_source('<input id="ASIN" value="B0G1MZDQTZ">'+html, 'B0G1MZDQTZ').get('original_price')
    browser.close()
print('US/CA selected variant reference: 13 browser cases passed')

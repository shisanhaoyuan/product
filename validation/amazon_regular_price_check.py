# 在浏览器中运行真实报价解析器，重现页面存在重复价格节点时的选价，并与预期金额对照。
"""Exercise the actual browser extractors against duplicate Amazon price IDs."""
import ast
from pathlib import Path
import sys
from playwright.sync_api import sync_playwright
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from catalog.source_capture import amazon_source

ASIN = 'B0HJ4NFJ4V'
# 生成浏览器价格节点样例，区分报价类型与展示文字。
def amount(value):
    return f'<span class="a-price"><span class="a-offscreen">${value}</span></span>'

# 把模拟报价包装成测试商品页，供实际插件解析器读取。
def markup():
    return f'''<style>.hidden-price {{display:none}}</style><input id="ASIN" value="{ASIN}">
    <span id="glow-ingress-line2">New York 10001</span><img id="landingImage" src="https://m.media-amazon.com/images/I/fixture.jpg"><h1 id="productTitle">Nightstand</h1>
    <div id="buyBoxAccordion">
      <div id="primeSavingsUpsellAccordionRow">Prime Member Price
        <div id="corePrice_feature_div">{amount('76.49')}</div>
      </div>
      <div id="newAccordionRow_1"><label>Regular Price</label>
        <div id="corePrice_feature_div">{amount('85.49')}</div>
        <div id="desktop_buybox"><a id="sellerProfileTriggerId">Giantex</a>
          <div tabular-attribute-name="Ships from">Giantex</div><div id="availability">In Stock</div>
          <div id="deliveryBlockMessage">FREE delivery November 25 - 30</div>
          <div class="hidden-price"><span class="a-offscreen">$0.00</span></div>
        </div>
      </div>
    </div>
    <div id="apex_desktop">
      <div id="apex_desktop_primeSavingsUpsellAccordionRow" style="display:none">
        <div id="corePriceDisplay_desktop_feature_div">{amount('76.49')}</div>
      </div>
      <div id="apex_desktop_newAccordionRow">
        <div id="corePriceDisplay_desktop_feature_div">{amount('85.49')}
          <span class="a-price a-text-price"><span class="a-offscreen">$89.99</span></span>
        </div>
      </div>
    </div>'''

tree = ast.parse((ROOT / 'catalog/amazon_browser_worker.py').read_text())
# The worker appends this returned markup after injecting the shared helpers.
extractor = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                 and isinstance(n.value, str) and "return identity.outerHTML + offer" in n.value)
with sync_playwright() as p:
    browser = p.chromium.launch(channel='chrome', headless=True)
    context = browser.new_context()
    # 用固定商品页面回应浏览器请求，使验收结果可重复。
    context.route('https://www.amazon.com/**', lambda r:r.fulfill(body=markup(),content_type='text/html'))
    page = context.new_page()
    page.goto(f'https://www.amazon.com/dp/{ASIN}')
    for name in ('offers.js','product.js','gallery.js','location-state.js'):
        page.add_script_tag(path=str(ROOT/'browser-helper'/name))
    page.evaluate('globalThis.jiwuReadOffer = jiwuOfferReader(); globalThis.jiwuOfferHTML = jiwuReadOffer();')
    # 服务器也是轮询共享读取器，只有其返回报价片段才执行最终提取。
    page.wait_for_function('!!(globalThis.jiwuOfferHTML = jiwuReadOffer())', polling=100)
    backend = page.evaluate('() => {' + extractor)
    page.evaluate('''() => {window.submissions=[];window.chrome={runtime:{sendMessage:async d=> {
      if(d.action==='task')return {asin:'B0HJ4NFJ4V',mode:'source'};
      if(d.action==='page'){submissions.push(d);return {accepted:true};}
    }}};}''')
    page.add_script_tag(path=str(ROOT / 'browser-helper/amazon.js'))
    page.wait_for_function('submissions.length===1', timeout=12000)
    helper = page.evaluate('submissions[0].html')
    for name, html in [('worker',backend), ('helper',helper)]:
        result = amazon_source(html, ASIN)
        assert result['price']=='85.49', (name, result)
        assert result['original_price']=='89.99', (name, result)
        assert result['currency']=='USD' and result['status']=='captured', (name,result)
        assert '76.49' not in html and '$0.00' not in html
        print(f'{name}: current=85.49, original=89.99, Prime and hidden prices excluded')
    # No test below contacts Amazon. Confirm the action boundary as well as returned HTML.
    for label, succeeds in [('One-time purchase', True), ('Buy new', True), ('Regular Price', False), ('', False)]:
        tab = context.new_page()
        tab.clock.install()
        tab.set_content(f"""
            <input id="ASIN" value="{ASIN}"><span id="glow-ingress-line2">10001</span>
            <div id="desktop_buybox">
              <div id="buyBoxAccordion">
                <div class="a-accordion-row" aria-expanded="true">Subscribe &amp; Save {amount('4.00')}
                  <div tabular-attribute-name="Ships from">Wrong Seller</div><div id="availability">Out of Stock</div>
                </div>
                <div id="newAccordionRow_0">
                  <div class="a-accordion-row" aria-expanded="false">{label}</div>
                  <div id="ordinary" hidden>{amount('26.10')}<div id="availability">In Stock</div>
                    <div tabular-attribute-name="Ships from">Amazon.com</div>
                    <div id="coupon_feature_div">{amount('1.00')} after coupon</div>
                  </div>
                </div>
              </div>
              <div id="buybox-see-all-buying-choices"><a>See All Buying Options</a></div>
              <div id="olpLinkWidget_feature_div"><a>New (3) from $1</a></div>
              <a id="aod-ingress-link" data-action="show-all-offers-display">Other Sellers on Amazon</a>
              <div id="aod-offer-list">{amount('2.00')}<button id="aod-show-more-offers">More</button></div>
            </div>""")
        tab.evaluate("""succeeds => {
            window.clicks = [];
            document.addEventListener('click', e => {
              clicks.push(e.target.innerText);
              if (succeeds && e.target.closest('#newAccordionRow_0')) setTimeout(() => {
                e.target.setAttribute('aria-expanded','true');
                document.getElementById('ordinary').hidden = false;
              }, 500);
            });
        }""", succeeds)
        tab.add_script_tag(path=str(ROOT/'browser-helper/offers.js'))
        tab.evaluate("window.readQuote = jiwuOfferReader()")
        assert not tab.evaluate("readQuote()")
        tab.clock.run_for(600 if succeeds else 31000)
        for _ in range(4):
            snippet = tab.evaluate("readQuote()")
            if snippet:
                break
        assert snippet and 'aod-offer-list' not in snippet
        assert tab.evaluate("clicks") == ([label] if label else [])
        result = amazon_source(f'<input id="ASIN" value="{ASIN}">' + snippet, ASIN)
        assert result['stock'] == ('10' if succeeds else '0'), result
        assert result['selected_price'] == (33.10 if succeeds else None), result
        print(label or 'drawer only', 'clicks:', tab.evaluate("clicks"), 'price:', result['selected_price'], 'stock:', result['stock'])
        tab.close()
    # aria-controls may target a separate ordinary panel, never a drawer or unrelated box.
    for target in ('ordinary', 'aod-offer-list', 'outside'):
        tab = context.new_page()
        tab.clock.install()
        body = amount('21.99') + '<div tabular-attribute-name="Ships from">Store</div><div id="availability">In Stock</div>'
        tab.set_content(f"""
            <input id="ASIN" value="{ASIN}"><span id="glow-ingress-line2">10001</span>
            <div id="desktop_buybox">
              <button type="button" aria-controls="{target}" aria-expanded="false">Buy new</button>
              <div id="ordinary" hidden>{body}</div>
              <div id="aod-offer-list">{body}</div>
            </div><div id="outside">{body}</div>
            <script>window.clicks = 0; document.querySelector('button').onclick = e => {{
              clicks++; e.target.setAttribute('aria-expanded', 'true');
              document.getElementById('ordinary').hidden = false;
            }};</script>""")
        tab.add_script_tag(path=str(ROOT/'browser-helper/offers.js'))
        tab.evaluate('window.readQuote = jiwuOfferReader(); readQuote()')
        tab.clock.run_for(31000)
        snippet = tab.evaluate('readQuote()')
        result = amazon_source(f'<input id="ASIN" value="{ASIN}">' + snippet, ASIN)
        assert tab.evaluate('clicks') == int(target == 'ordinary'), target
        assert result['selected_price'] == (21.99 if target == 'ordinary' else None), result
        assert result['stock'] == ('10' if target == 'ordinary' else '0')
        tab.close()
    print('aria-controls: ordinary panel only; outside and AOD clicks: 0')
    # 已展开面板旁的可见库存属于同一购买框；隐藏节点和其他卖家的库存不参与判断。
    for message, expected in [('In Stock', '10'), ('Only 4 left in stock', '0'), ('Only 5 left', '10'),
                              ('Only 9 left in stock', '10')]:
        tab = context.new_page()
        tab.set_content(f'''<input id="ASIN" value="{ASIN}"><span id="glow-ingress-line2">10001</span>
            <div id="desktop_buybox">
              <button aria-controls="ordinary" aria-expanded="true">Buy new</button>
              <div id="ordinary">{amount('23.99')}</div>
              <div id="availability_feature_div">{message}</div>
              <div id="availability" hidden>Out of stock</div>
              <div id="aod-offer-list"><div id="availability">Out of stock</div></div>
            </div>''')
        tab.add_script_tag(path=str(ROOT/'browser-helper/offers.js'))
        snippet = tab.evaluate('() => { const read = jiwuOfferReader(); read(); read(); return read(); }')
        result = amazon_source(f'<input id="ASIN" value="{ASIN}">' + snippet, ASIN)
        assert result['availability'] == message and result['stock'] == expected, result
        assert result['selected_price'] == 23.99 and result['web_adjustment'] == 0, result
        tab.close()
    # 加拿大普通价标题的 aria-expanded 在子节点，促销倒计时每秒刷新。
    # 用可控的页面时钟覆盖“展开有价格”和“只展示购物车提示”两种结果。
    for show_amount in (True, False):
        ca = context.new_page()
        ca.clock.install()
        ca.route('https://www.amazon.ca/**', lambda route: route.fulfill(
            content_type='text/html', body=f'''<input id="ASIN" value="{ASIN}">
            <span id="glow-ingress-line2">Toronto M5V 3L9</span><div id="rightCol"><div id="desktop_buybox">
            <div id="primeSavingsUpsellAccordionRow">Prime Member Price {amount('12.99')}</div>
            <div id="newAccordionRow_1"><div role="button" class="a-accordion-row" aria-expanded="false">
              <span>Non-Deal Price</span><span class="ordinary" hidden>{amount('18.99') if show_amount else 'To see product details, add this item to your cart.'}</span>
            </div><a id="sellerProfileTriggerId">Store</a>
            <div tabular-attribute-name="Ships from">Amazon.ca</div><div id="availability">In Stock</div>
            <div id="deliveryBlockMessage">FREE delivery tomorrow</div><span id="clock"></span></div></div></div>
            <script>let seconds = 1000;
            setInterval(() => document.getElementById('clock').textContent = --seconds, 1000);
            document.querySelector('[role="button"]').onclick = event => {{
              event.currentTarget.setAttribute('aria-expanded', 'true');
              event.currentTarget.querySelector('.ordinary').hidden = false;
            }};</script>'''))
        ca.goto(f'https://www.amazon.ca/dp/{ASIN}')
        for name in ('offers.js', 'product.js', 'gallery.js', 'location-state.js'):
            ca.add_script_tag(path=str(ROOT / 'browser-helper' / name))
        ca.evaluate('''() => { window.submissions = []; window.chrome = { runtime: {sendMessage: async d => {
          if (d.action === 'task') return {asin: 'B0HJ4NFJ4V', mode: 'source', marketplace: 'CA'};
          if (d.action === 'page') { submissions.push(d); return {accepted: true}; }
        }}}; }''')
        ca.add_script_tag(path=str(ROOT / 'browser-helper/amazon.js'))
        ca.clock.run_for(45000)
        submissions = ca.evaluate('submissions.map(s => s.html)')
        assert len(submissions) == 1
        parsed = amazon_source(submissions[0], ASIN, 'CA')
        assert parsed['seller'] == 'Store' and '12.99' not in submissions[0], parsed
        assert parsed['price'] == ('18.99' if show_amount else None), parsed
        assert parsed['status'] == ('captured' if show_amount else 'partial'), parsed
        assert parsed['selected_price'] == (25.99 if show_amount else None), parsed
        assert parsed['stock'] == '10', parsed
        if not show_amount:
            assert any('购物车' in issue for issue in parsed['issues'])
        print('CA dynamic non-deal row:', parsed['status'], parsed['price'])
        ca.close()
    # 员工看到同系列 3FT、任务要求 2FT：后台报告错项；手工模式切换回指定 ASIN 后只提交一次。
    target, other = 'B0H4GLVB5T', 'B0CDKN9FH1'
    for foreground, follow in ((False, False), (True, False), (False, True), (True, True)):
        ca = context.new_page()
        ca.clock.install()
        ca.route('https://www.amazon.ca/**', lambda route: route.fulfill(
            content_type='text/html', body=markup().replace(ASIN, other).replace('10001', 'M5V 3L9')))
        ca.goto(f'https://www.amazon.ca/dp/{other}')
        ca.evaluate('''([asin, foreground, followVariant]) => {
          window.events = [];
          window.chrome = {runtime: {sendMessage: async d => {
            if (d.action === 'task') return {mode:'source', marketplace:'CA', asin, foreground, followVariant};
            events.push(d); return {accepted:true};
          }}};
        }''', [target, foreground, follow])
        for name in ('offers.js', 'product.js', 'gallery.js', 'location-state.js', 'amazon.js'):
            ca.add_script_tag(path=str(ROOT / 'browser-helper' / name))
        ca.clock.run_for(12000 if follow else 40000)
        assert not ca.evaluate("events.some(e => e.action === 'page')")
        if follow:
            assert ca.evaluate("events.filter(e => e.action === 'failed').map(e => e.replacementAsin)") == [other]
        elif foreground:
            assert other in ca.locator('#jiwu-variant-help').inner_text()
            ca.evaluate('''asin => {
              history.replaceState(null, '', '/dp/' + asin + '/ref=twister');
              document.getElementById('ASIN').value = asin;
            }''', target)
            ca.clock.run_for(45000)
            assert ca.evaluate("events.filter(e => e.action === 'page').map(e => e.asin)") == [target]
        else:
            assert ca.evaluate("events.filter(e => e.action === 'failed').map(e => e.observed)") == [other]
        ca.close()
    print('CA 3FT/2FT: background reports mismatch; manual switch returns the requested ASIN; generation follows the verified replacement')
    browser.close()

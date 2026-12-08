"""Exercise shared checkpoint code in real DOMs; every request is a local fixture."""
from pathlib import Path
import sys
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from catalog import amazon_browser_worker as worker

ASIN = 'B012345678'
with sync_playwright() as pw:
    browser = pw.chromium.launch(channel='chrome', headless=True)
    try:
        for host in ['www.amazon.com', 'www.amazon.ca']:
            worker.HOST = host
            for initial_checked in [False, True]:
                context = browser.new_context()
                actions = []
                def fixture(route):
                    path = __import__('urllib.parse', fromlist=['urlparse']).urlparse(route.request.url).path
                    if path == '/checkpoint/continue':
                        # First check models a listener that missed its first notification.
                        markup = f'''<input id="continueCheck" type="checkbox" {'checked' if initial_checked else ''}>
                        <label for="continueCheck">I am human</label><button disabled>Continue shopping</button>
                        <script>
                        let checkedEvents = 0;
                        const box = document.querySelector('input'), button = document.querySelector('button');
                        box.addEventListener('change', () => {{
                          console.log(box.checked ? 'checked' : 'unchecked');
                          if (box.checked && ++checkedEvents >= {1 if initial_checked else 2}) button.disabled = false;
                        }});
                        button.addEventListener('click', () => {{console.log('continue');location.href='/';}});
                        </script>'''
                    elif path == '/':
                        markup = '<p>Amazon fixture home</p>'
                    elif path == '/dp/' + ASIN:
                        markup = f'<h1 id="productTitle">Fixture</h1><input id="ASIN" value="{ASIN}"><span id="glow-ingress-line2">New York 10001</span>'
                    else:
                        route.abort(); return
                    route.fulfill(status=200, content_type='text/html', body=markup)
                context.route('**/*', fixture)
                page = context.new_page()
                page.on('console', lambda message: actions.append(message.text))
                page.goto(f'https://{host}/checkpoint/continue')
                report = {'attempts': 0}
                worker.verify_or_try(type('Session', (), {'page': page})(), ASIN, report,
                                     lambda *a, **k: (_ for _ in ()).throw(AssertionError('generic solver called')),
                                     detect=lambda p: worker.is_continue_checkpoint(p))
                expected = ['unchecked', 'checked', 'continue'] if initial_checked else ['checked', 'unchecked', 'checked', 'continue']
                assert actions == expected, actions
                assert report['product_verified'] and report['challenge_cleared']
                assert page.url.startswith(f'https://{host}/dp/{ASIN}')
                print(f'PASS {host} initial_checked={initial_checked}: {actions}', flush=True)
                context.close()
    finally:
        browser.close()

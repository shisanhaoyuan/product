"""Executed by the separate browser venv; no application packages or secrets needed."""
import json
import os
from contextlib import contextmanager
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, urljoin


MARKET = os.environ.get('CATALOG_AMAZON_MARKET', 'US')
HOST = 'www.amazon.ca' if MARKET == 'CA' else 'www.amazon.com'
POSTAL = 'M5V 3L9' if MARKET == 'CA' else '10001'


class CaptureStopped(Exception):
    pass


def is_continue_checkpoint(page):
    url = urlparse(getattr(page, 'url', ''))
    return url.scheme == 'https' and url.hostname == HOST and url.path.rstrip('/') == '/checkpoint/continue'


def handle_continue_checkpoint(page, asin, report):
    """Run the same bounded checkbox flow as the browser helper in this page."""
    script = (Path(__file__).parent.parent / 'browser-helper' / 'checkpoint.js').read_text()
    page.evaluate('() => {' + script + '; globalThis.jiwuCheckpointStep = globalThis.jiwuCheckpointHandler(); }')
    deadline = time.monotonic() + 110
    while is_continue_checkpoint(page):
        if time.monotonic() >= deadline:
            raise CaptureStopped('verification_required')
        try:
            state = page.evaluate('() => globalThis.jiwuCheckpointStep()')
        except Exception:
            if not is_continue_checkpoint(page):
                break  # Clicking Continue may destroy the old execution context.
            raise CaptureStopped('verification_required') from None
        report['checkpoint_flow'] = state
        if state['state'] == 'manual':
            raise CaptureStopped('verification_required')
        page.wait_for_timeout(250)
    if urlparse(page.url).hostname == HOST and urlparse(page.url).path == '/':
        page.goto(f'https://{HOST}/dp/{asin}?th=1&psc=1', wait_until='domcontentloaded', timeout=20000)
    if not is_continue_checkpoint(page):
        page.locator('#productTitle').first.wait_for(state='visible', timeout=15000)


# 判断当前页面是否需要停留在访问提示环节。
def continue_gate(page):
    """Only a visible Amazon interstitial, never login/cart/product-page controls."""
    url = urlparse(page.url)
    if (url.scheme != 'https' or url.hostname != HOST
            or re.search(r'^/(?:ap/|gp/(?:cart|buy)/|checkout)', url.path)
            or not hasattr(page, 'locator')):
        return None
    if page.locator('#productTitle, input[type="password"], input[type="email"], input#captchacharacters').count():
        return None
    for node in page.locator('button, input[type="submit"], input[type="button"], a').all():
        label = node.get_attribute('value') or node.inner_text(timeout=1000)
        if not re.fullmatch(r'\s*continue(?:\s+shopping|\s+to\s+amazon)?\s*', label, re.I):
            continue
        if not node.is_visible() or not node.is_enabled():
            continue
        destination = node.get_attribute('href') or node.get_attribute('formaction')
        if destination:
            target = urlparse(urljoin(page.url, destination))
            if target.scheme != 'https' or target.hostname != HOST:
                continue
            if re.search(r'^/(?:ap/|gp/(?:cart|buy)/|checkout)', target.path):
                continue
        return node
    return None


def verify_page(page, asin):
    url = urlparse(page.url)
    if url.hostname != HOST or not re.fullmatch(r'/(?:[^/]+/)?dp/' + asin + '/?', url.path):
        if re.search(r'captcha|challenge|checkpoint', page.url, re.I):
            raise CaptureStopped('verification_required')
        raise CaptureStopped('identity_mismatch')
    if page.locator('input#captchacharacters, form[action*="validateCaptcha"]').count():
        raise CaptureStopped('verification_required')
    ids = page.locator('input#ASIN').evaluate_all('(els) => els.map(e => e.value)')
    if not ids or set(ids) != {asin}:
        raise CaptureStopped('identity_mismatch')
    if not page.locator('#productTitle').count():
        raise CaptureStopped('failed')


def challenge_visible(page):
    if is_continue_checkpoint(page):
        return True
    if continue_gate(page) is not None:
        return True
    from wraith._press_hold import inspect_press_hold
    html = page.content()
    active, _ = inspect_press_hold(page, html)
    text = page.locator('body').inner_text(timeout=3000)
    return bool(active or re.search(r'captcha|challenge|checkpoint', urlparse(page.url).path, re.I)
                or page.locator('input#captchacharacters, form[action*="validateCaptcha"]').count()
                or re.search(r'robot check|enter the characters you see below|verify you are human|not a robot', text, re.I))


def verify_or_try(session, asin, report, clear, detect=challenge_visible):
    """Three bounded Wraith rounds per child, shared across all page stages."""
    page = session.page
    while True:
        checkpoint = is_continue_checkpoint(page)
        gate = None if checkpoint else continue_gate(page)
        if not checkpoint and gate is None and not detect(page):
            break
        if urlparse(page.url).hostname != HOST:
            raise CaptureStopped('identity_mismatch')
        report['challenge_seen'] = True
        report['challenge_cleared'] = False
        report['product_verified'] = False
        if report['attempts'] >= 3:
            raise CaptureStopped('verification_required')
        report['attempts'] += 1
        try:
            if checkpoint:
                handle_continue_checkpoint(page, asin, report)
            elif gate is not None:
                gate.click(timeout=5000)
                page.wait_for_timeout(1000)
                page.wait_for_load_state('domcontentloaded', timeout=15000)
            else:
                clear(f'https://{HOST}/dp/{asin}?th=1&psc=1', session=session,
                      timeout=20, settle=1, press_hold=True)
        except Exception as exc:
            if type(exc).__name__ not in ('WaapChallengeTimeout', 'TimeoutError'):
                raise
            # A cookie or return code is insufficient; inspect the page below.
        if continue_gate(page) is None and not detect(page):
            verify_page(page, asin)
            report['challenge_cleared'] = True
            break
    verify_page(page, asin)
    report['product_verified'] = True


def ensure_location(page):
    def verified():
        nodes = page.locator('#glow-ingress-line2, #contextualIngressPtLabel_deliveryShortLine')
        return any(re.search(r'\bM5V\s*3L9\b' if MARKET=='CA' else r'\b10001\b', text, re.I) for text in nodes.all_text_contents())
    if verified():
        return
    try:
        page.locator('#nav-global-location-popover-link').click(timeout=5000)
        if MARKET == 'CA' and page.locator('#GLUXZipUpdateInput_0').count():
            page.locator('#GLUXZipUpdateInput_0').fill('M5V', timeout=5000)
            page.locator('#GLUXZipUpdateInput_1').fill('3L9', timeout=5000)
        else:
            page.locator('#GLUXZipUpdateInput').fill(POSTAL, timeout=5000)
        page.locator('#GLUXZipUpdate').click(timeout=5000)
        page.wait_for_timeout(1200)
        done = page.locator('button[name="glowDoneButton"], #GLUXConfirmClose').first
        if done.count() and done.is_visible():
            done.click(timeout=3000)
        page.reload(wait_until='domcontentloaded', timeout=20000)
        page.wait_for_timeout(1000)
    except Exception:
        raise CaptureStopped('location_unverified') from None
    if not verified():
        raise CaptureStopped('location_unverified')


@contextmanager
def persistent_profile():
    # This is a dedicated service profile, never a person's Chrome directory.
    directory = os.environ.get('CATALOG_AMAZON_BROWSER_PROFILE')
    if not directory:
        yield None
        return
    import fcntl
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    with (path / '.jiwu.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CaptureStopped('browser_busy') from None
        try:
            yield str(path)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def collect(asin, engine, report):
    with persistent_profile() as profile:
        return collect_in_profile(asin, engine, report, profile)


def collect_in_profile(asin, engine, report, profile):
    from wraith.engine import launch, clear_challenge
    session = None
    try:
        session = launch(engine=engine, headless=True, geoip=False, profile_dir=profile)
        page = session.page
        page.set_default_timeout(5000)
        page.set_default_navigation_timeout(25000)
        url = f'https://{HOST}/dp/{asin}?th=1&psc=1'
        try:
            response = page.goto(url, wait_until='domcontentloaded')
        except Exception as exc:
            # Navigation can time out even though the verification UI is ready.
            if type(exc).__name__ != 'TimeoutError' or not is_continue_checkpoint(page):
                raise
            response = None
        if (response is None or not response.ok) and not challenge_visible(page):
            raise CaptureStopped('rate_limited' if response and response.status in (403,429) else 'failed')
        # Wraith success alone is not proof of Amazon identity or a usable quote.
        verify_or_try(session, asin, report, clear_challenge)
        location_verified = True
        try:
            try:
                ensure_location(page)
            except CaptureStopped:
                if challenge_visible(page):
                    verify_or_try(session, asin, report, clear_challenge)
                    ensure_location(page)
                else:
                    raise
        except CaptureStopped as exc:
            if str(exc) != 'location_unverified':
                raise
            location_verified = False
        report['location_verified'] = location_verified
        verify_or_try(session, asin, report, clear_challenge)
        helper = Path(__file__).parent.parent / 'browser-helper'
        reader_setup = ('() => {' + (helper / 'offers.js').read_text() +
                        (helper / 'gallery.js').read_text() +
                        '; globalThis.jiwuReadOffer = globalThis.jiwuOfferReader(); }')

        def read_product(script):
            # A delayed challenge can replace the document while offers/images load.
            # Rebuild readers only after returning to the verified product document.
            if is_continue_checkpoint(page):
                verify_or_try(session, asin, report, clear_challenge)
                page.evaluate(reader_setup)
            if page.evaluate('() => typeof globalThis.jiwuReadOffer === "function" && typeof globalThis.jiwuImageGallery === "function"') is False:
                page.evaluate(reader_setup)
            try:
                return page.evaluate(script)
            except Exception:
                if not is_continue_checkpoint(page):
                    raise
                verify_or_try(session, asin, report, clear_challenge)
                page.evaluate(reader_setup)
                return page.evaluate(script)

        read_product(reader_setup)
        if location_verified:
            for _ in range(60):
                ready = read_product('() => { globalThis.jiwuOfferHTML = globalThis.jiwuReadOffer(); return !!globalThis.jiwuOfferHTML; }')
                if ready:
                    break
                page.wait_for_timeout(600)
            verify_or_try(session, asin, report, clear_challenge)
        read_product('() => {' + (helper / 'gallery.js').read_text() + '}')
        # Product media may arrive after the offer; wait briefly before snapshotting.
        previous_gallery = None
        stable_gallery = 0
        for _ in range(12):
            gallery = read_product('() => { const value = globalThis.jiwuImageGallery(); return {available:value.available, signature:value.signature}; }')
            if gallery['available'] and gallery['signature'] == previous_gallery:
                stable_gallery += 1
            else:
                stable_gallery = 0
            previous_gallery = gallery['signature']
            if stable_gallery >= 2:
                break
            page.wait_for_timeout(600)
        verify_or_try(session, asin, report, clear_challenge)
        # Send only product/offer markup, not scripts, account menus, tokens or cookies.
        html = read_product('() => {' + (helper / 'product.js').read_text() +
                             (helper / 'gallery.js').read_text() + r'''
          const identity = document.createElement('input'); identity.id = 'ASIN';
          identity.setAttribute('value', document.querySelector('input#ASIN')?.value || '');
          const offer = globalThis.jiwuOfferHTML || globalThis.jiwuReadOffer();
          return identity.outerHTML + offer + globalThis.jiwuProductDetails() + globalThis.jiwuImageGallery().html;
        }''')
        if len(html.encode()) > 6 * 1024 * 1024:
            raise CaptureStopped('failed')
        return dict(status='ok', html=html)
    finally:
        if session is not None:
            session.close()


def main():
    asin, engine, output = sys.argv[1:]
    if not re.fullmatch(r'[A-Z0-9]{10}', asin) or engine not in ('camoufox', 'chromium'):
        raise SystemExit(2)
    started = time.monotonic()
    report = dict(attempts=0, challenge_seen=False, challenge_cleared=False, product_verified=False)
    try:
        result = collect(asin, engine, report)
    except CaptureStopped as exc:
        result = dict(status=str(exc))
    except ImportError:
        result = dict(status='unavailable')
    except Exception as exc:
        name = type(exc).__name__
        status = ('unavailable' if name in ('EngineUnavailableError', 'PlaywrightVersionError') else
                  'rate_limited' if name in ('WaapRateLimitedError', 'WaapHardBlockError') else
                  'verification_required' if name == 'WaapChallengeTimeout' else 'failed')
        result = dict(status=status)
    report.update(elapsed_seconds=round(time.monotonic()-started, 1), status=result['status'])
    result['wraith_test'] = report
    Path(output).write_text(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()

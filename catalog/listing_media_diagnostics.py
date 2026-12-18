"""Read-only checks of submitted images, without browser cookies or publishing."""
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from PIL import Image, UnidentifiedImageError

from .credential_vault import VaultError
from .images import MAX_UPLOAD
from .listing_ai_client import ListingAIError
from .walmart_listing_schema import ensure_public_url, listing_media_origin, public_image
from .prelisting import fingerprint

_SLOTS = threading.BoundedSemaphore(2)
_LOCAL_PATH = re.compile(r'/api/listing-media/([a-f0-9]{64})/([a-f0-9]{64})(?:\.jpg|\.png)?')


def download_feedback_scope(error):
    """Only download/setup failures; content/image-quality rejections stay blocking."""
    code = error.get('code', '')
    text = error.get('original', '').lower()
    if code == 'ERR_EXT_DATA_0101178' or 'issue when we tried to download the image' in text:
        return 'all'
    if code == 'ERR_EXT_DATA_0101149' or 'main image url setup failed' in text or 'missing a primary image' in text:
        return 'main'
    return ''


def recovery_values(visible, result):
    values = [('visible.mainImageUrl', visible.get('mainImageUrl'))]
    if any(download_feedback_scope(e) == 'all' for e in result.get('errors', [])):
        values.extend((f'visible.productSecondaryImageURL.{i}', url)
                      for i, url in enumerate(visible.get('productSecondaryImageURL', [])))
        values.extend((f'visible.swatchImages.{i}.swatchImageUrl', swatch.get('swatchImageUrl'))
                      for i, swatch in enumerate(visible.get('swatchImages', [])) if isinstance(swatch, dict))
    return values


def recovery_context(db, row, result):
    from .listing_vision import stable_feed_row
    values = recovery_values(stable_feed_row(db, row)['visible'], result)
    origin = listing_media_origin()
    return fingerprint(dict(result=result, images=values, origin=origin)), values


def checked_payload_matches(proof, payload, product_type):
    """Compare the probed URLs to the final US/CA serialized payload, exactly."""
    def english(value):
        return value['en'] if isinstance(value, dict) and 'en' in value else value
    for check in proof.get('checks', []):
        parts=check['path'].split('.')[1:]
        section=payload.get('Orderable', {}) if parts[0] in payload.get('Orderable', {}) else payload.get('Visible', {}).get(product_type, {})
        value=section
        try:
            for part in parts:
                value=english(value)
                value=value[int(part)] if isinstance(value,list) else value[part]
        except (KeyError,IndexError,TypeError,ValueError):
            return False
        if english(value)!=check.get('url'):
            return False
    return bool(proof.get('checks'))


def recheck_failed_images(catalog, doc, skus=None, *, progress=None):
    """Recheck selected failed SKU images without holding a DB transaction during I/O."""
    from .walmart_publishing import latest_results, EDITABLE
    with catalog.connect() as db:
        latest = latest_results(db, doc['batch_id'])
        candidates = []
        for row in json.loads(doc['rows_json']):
            sku = row['platform_sku']
            result = latest.get(sku, {})
            if (skus is not None and sku not in skus or result.get('status') not in EDITABLE
                    or not any(download_feedback_scope(e) for e in result.get('errors', []))):
                continue
            key, values = recovery_context(db, row, result)
            targets = []
            for path, value in values:
                try:
                    url = public_image(value, listing_media_origin(), db)
                    local = _LOCAL_PATH.fullmatch(urlsplit(url).path)
                    if local and value.startswith('/api/products/images/assets/') and not issued_asset(db, local):
                        # New private uploads only become public on explicit submission.
                        continue
                    targets.append((path, url, ''))
                except (ValueError, VaultError) as exc:
                    targets.append((path, '', str(exc)))
            if targets:
                candidates.append((sku, key, targets))
    if not candidates:
        return {}
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(429, '图片检查繁忙，请稍后重新校验')
    try:
        checked = {}; reports = {}
        for index, (sku, key, values) in enumerate(candidates, 1):
            checks = []
            for path, url, error in values:
                if error:
                    check = dict(ok=False, message=error)
                else:
                    if url not in checked:
                        if progress:
                            progress(f'最终校验正在复查图片：第 {index}/{len(candidates)} 个 SKU')
                        checked[url] = probe(url)
                    check = checked[url]
                checks.append(dict(path=path, **check))
            reports[sku] = dict(context=key, ok=bool(checks) and all(c['ok'] for c in checks), checks=checks)
        return reports
    finally:
        _SLOTS.release()


def issued_asset(db, local):
    return db.execute('SELECT 1 FROM walmart_listing_attempts WHERE payload_json LIKE ? LIMIT 1',
                      ('%/listing-media/'+local[1]+'/'+local[2]+'%',)).fetchone()


def check_target(url):
    ensure_public_url(url)
    parsed = urlsplit(url)
    hosts = {urlsplit(origin).netloc for origin in (listing_media_origin(), os.environ.get('CATALOG_PUBLIC_ORIGIN', ''))}
    from . import listing_oss
    if listing_oss.bucket():
        hosts.add(listing_oss.endpoint(listing_oss.bucket()))
    if _LOCAL_PATH.fullmatch(parsed.path):
        if parsed.netloc not in hosts or parsed.port not in (None, 443):
            raise ValueError('提交图片的域名与当前公网配置不一致，请核对历史地址或重新校验')
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
            raise ValueError('公网图片域名未解析到可访问的公网地址')
    else:
        from .listing_vision import allowed_image_url
        allowed_image_url(url)


def catalog_probe(catalog, url):
    from . import listing_oss
    parsed = urlsplit(url)
    match = listing_oss.PATH.fullmatch(parsed.path)
    if match and listing_oss.bucket() and parsed.netloc == listing_oss.endpoint(listing_oss.bucket()):
        with catalog.connect() as db:
            cached = listing_oss.ready(db, match[1])
        if cached:
            return probe(url, expected=cached['sha'])
    return probe(url)


def probe(url, transport=None, *, expected=None):
    result = dict(url=url, ok=False, message='', head_status=None, get_status=None)
    try:
        check_target(url)
        # No cookies, authorization, proxy environment or unvalidated redirects.
        with httpx.Client(timeout=httpx.Timeout(12, connect=5), follow_redirects=False,
                          headers={'Accept-Encoding': 'identity'},
                          trust_env=False, transport=transport) as client:
            try:
                response = client.head(url)
                result['head_status'] = response.status_code
            except httpx.HTTPError:
                pass  # Still check GET: a probe failure is different from lost bytes.
            started = time.monotonic()
            with client.stream('GET', url) as response:
                result['get_status'] = response.status_code
                result['content_type'] = response.headers.get('content-type', '').split(';')[0].lower()
                if response.status_code != 200:
                    explanations = {401:'图片要求登录', 403:'图片访问被拒绝', 404:'公开图片链接不存在或尚未授权',
                                    429:'图片接口限流', 503:'图片服务繁忙或文件暂不可用'}
                    result['message'] = explanations.get(response.status_code, '图片下载未成功') + f'（GET HTTP {response.status_code}）'
                    return result
                if not result['content_type'].startswith('image/'):
                    result['message'] = '链接返回的不是图片类型，可能是登录页或错误页'
                    return result
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_UPLOAD:
                        result['message'] = '图片超过本系统 8 MB 检查上限'
                        return result
            result['download_ms'] = round((time.monotonic() - started) * 1000)
            # A cold mirror returns 404 for HEAD; only GET populates the object.
            # Keep the initial status for diagnostics and verify the warmed URL.
            if result['head_status'] == 404:
                from . import listing_oss
                parsed = urlsplit(url)
                if (listing_oss.bucket() and parsed.netloc == listing_oss.endpoint(listing_oss.bucket())
                        and listing_oss.PATH.fullmatch(parsed.path)):
                    result['initial_head_status'] = 404
                    result['head_status'] = client.head(url).status_code
        result['bytes'] = len(data)
        with Image.open(io.BytesIO(data)) as picture:
            result.update(format=picture.format, mode=picture.mode, width=picture.width, height=picture.height)
            picture.verify()
        # JPEG verify() only inspects headers; decode pixels to detect truncated files.
        with Image.open(io.BytesIO(data)) as picture:
            picture.load()
        local = _LOCAL_PATH.fullmatch(urlsplit(url).path)
        if local and hashlib.sha256(data).hexdigest() not in (local[1], expected):
            result['message'] = '公开图片内容与保存的图片摘要不一致'
        elif result['format'] not in {'JPEG', 'PNG', 'BMP'} or result['mode'] == 'CMYK':
            result['message'] = f"图片实际为 {result['format']} / {result['mode']}，请转换为 RGB JPEG 或 PNG 后重新校验"
        elif Image.MIME[result['format']] != result['content_type']:
            result['message'] = f"响应类型 {result['content_type']} 与实际 {result['format']} 格式不一致"
        elif result['head_status'] != 200:
            status = result['head_status']
            result['message'] = ('GET 能下载图片，但 HEAD 探测失败' + (f'（HTTP {status}）' if status else '')
                                 + '；外部平台可能因此无法接收图片')
        else:
            note = '首次 HEAD 返回 404，GET 回源后复检通过' if result.get('initial_head_status') else '无登录 GET 下载及 HEAD 探测通过'
            result.update(ok=True, message=note + '，文件可解析；不代表沃尔玛端已下载成功')
    except httpx.TimeoutException:
        result['message'] = '公网图片请求超时，请检查服务器带宽及访问链路'
    except httpx.ConnectError as exc:
        result['message'] = ('HTTPS 证书校验失败，请检查证书有效期、域名及完整证书链'
                             if any(s in str(exc).lower() for s in ('certificate', 'ssl', 'tls'))
                             else '无法连接公网图片服务，请检查域名、端口及防火墙')
    except httpx.HTTPError:
        result['message'] = '公网图片响应中断或协议异常'
    except (UnidentifiedImageError, Image.DecompressionBombError, SyntaxError):
        result['message'] = '下载内容不是完整可解析的图片'
    except ListingAIError as exc:
        result['message'] = str(exc)
    except (ValueError, OSError):
        result['message'] = '图片地址、DNS 解析或图片文件无效，请检查公网配置及图片内容'
    return result


def payload_images(item):
    """Read exact serialized US/CA URLs, including localized arrays and swatches."""
    values = []

    def localized(value, label, path):
        if isinstance(value, dict):
            for language, translated in value.items():
                localized(translated, f'{label}（{language}）', path + '.' + language)
        elif isinstance(value, list):
            for index, entry in enumerate(value):
                localized(entry, f'{label} {index + 1}', path + f'.{index}')
        else:
            values.append(dict(label=label, path=path, url=value if isinstance(value, str) else ''))

    sections = [('Orderable', item.get('Orderable', {}))]
    sections.extend((f'Visible.{pt}', section) for pt, section in item.get('Visible', {}).items())
    has_main = False
    for path, section in sections:
        if not isinstance(section, dict):
            continue
        for key, label in [('mainImageUrl', '最近一次实际提交的主图'),
                           ('productSecondaryImageURL', '最近一次实际提交的附图')]:
            if key in section:
                has_main = has_main or key == 'mainImageUrl'
                localized(section[key], label, path + '.' + key)
        for index, swatch in enumerate(section.get('swatchImages') or []):
            if isinstance(swatch, dict) and 'swatchImageUrl' in swatch:
                localized(swatch['swatchImageUrl'], f'最近一次实际提交的色板图 {index + 1}',
                          path + f'.swatchImages.{index}.swatchImageUrl')
    if not has_main:
        values.insert(0, dict(label='最近一次提交缺少主图', path='mainImageUrl', url=''))
    return values


def diagnose(catalog, doc, row):
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(429, '图片检查繁忙，请稍后重试')
    try:
        from .listing_vision import stable_feed_row
        submitted = None
        submitted_images = []
        with catalog.connect() as db:
            current = stable_feed_row(db, row)['visible'].get('mainImageUrl')
            for attempt in db.execute('SELECT id,created_at,feed_id,state,results_json,payload_json FROM walmart_listing_attempts '
                                      'WHERE batch_id=? ORDER BY created_at DESC,id DESC', (doc['batch_id'],)):
                item = next((item for item in json.loads(attempt['payload_json']).get('MPItem', [])
                             if item.get('Orderable', {}).get('sku') == row['platform_sku']), None)
                if item is None:
                    continue
                submitted = dict(attempt_id=attempt['id'], submitted_at=attempt['created_at'],
                                 feed_id=attempt['feed_id'], state=attempt['state'],
                                 result_status=json.loads(attempt['results_json']).get(row['platform_sku'], {}).get('status', 'unknown'))
                submitted_images = payload_images(item)
                # Never fall back to an older successful hero when the latest payload lacks one.
                break
        current_error = ''
        try:
            with catalog.connect() as db:
                current_url = public_image(current, listing_media_origin(), db)
        except (ValueError, VaultError) as exc:
            current_url = ''
            current_error = str(exc)
        checks = []
        # Bound image traffic across the two concurrent diagnostics; repeated URLs download once.
        urls = list(dict.fromkeys(image['url'] for image in submitted_images if image['url']))
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix='image-diagnostics') as pool:
            probed = dict(zip(urls, pool.map(lambda url: catalog_probe(catalog, url), urls)))
        for entry in submitted_images:
            check = probed.get(entry['url'], dict(url='', ok=False, message='实际提交的图片地址为空或缺失'))
            checks.append(entry | submitted | check)
        hero_urls = [image['url'] for image in submitted_images if 'mainImageUrl' in image['path']]
        if current_url and current_url not in hero_urls:
            local = _LOCAL_PATH.fullmatch(urlsplit(current_url).path)
            with catalog.connect() as db:
                issued = not local or issued_asset(db, local)
            checks.append(dict(label='当前填写主图的刊登链接', **(probe(current_url) if issued else dict(
                url=current_url, ok=False, pending=True, message='此图片尚未提交，公开链接按现有规则尚未启用；未将它误判为下载失败'))))
        submitted_checks = checks[:len(submitted_images)]
        return dict(platform_sku=row['platform_sku'], revision=doc['revision'],
                    preview_url=row['visible'].get('mainImageUrl'), current_url=current_url,
                    changed_since_submission=bool(submitted and current_url and current_url not in hero_urls),
                    checked_at=datetime.now(timezone.utc).isoformat(), submission=submitted,
                    submitted_summary=dict(total=len(submitted_checks), passed=sum(c['ok'] for c in submitted_checks)),
                    error=current_error, checks=checks)
    finally:
        _SLOTS.release()

"""Read-only checks of the actual hero URL, without browser cookies or publishing."""
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import threading
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from PIL import Image, UnidentifiedImageError

from .credential_vault import VaultError
from .images import MAX_UPLOAD
from .listing_ai_client import ListingAIError
from .walmart_listing_schema import ensure_public_url, public_image

_SLOTS = threading.BoundedSemaphore(2)
_LOCAL_PATH = re.compile(r'/api/listing-media/([a-f0-9]{64})/([a-f0-9]{64})')


def check_target(url):
    ensure_public_url(url)
    parsed = urlsplit(url)
    origin = urlsplit(os.environ.get('CATALOG_PUBLIC_ORIGIN', ''))
    if _LOCAL_PATH.fullmatch(parsed.path):
        if parsed.netloc != origin.netloc or parsed.port not in (None, 443):
            raise ValueError('提交图片的域名与当前公网配置不一致，请核对历史地址或重新校验')
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
            raise ValueError('公网图片域名未解析到可访问的公网地址')
    else:
        from .listing_vision import allowed_image_url
        allowed_image_url(url)


def probe(url, transport=None):
    result = dict(url=url, ok=False, message='', head_status=None, get_status=None)
    try:
        check_target(url)
        # No cookies, authorization, proxy environment or unvalidated redirects.
        with httpx.Client(timeout=httpx.Timeout(12, connect=5), follow_redirects=False,
                          trust_env=False, transport=transport) as client:
            try:
                response = client.head(url)
                result['head_status'] = response.status_code
            except httpx.HTTPError:
                pass  # Still check GET: a probe failure is different from lost bytes.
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
        result['bytes'] = len(data)
        with Image.open(io.BytesIO(data)) as picture:
            result.update(format=picture.format, width=picture.width, height=picture.height)
            picture.verify()
        local = _LOCAL_PATH.fullmatch(urlsplit(url).path)
        if local and hashlib.sha256(data).hexdigest() != local[1]:
            result['message'] = '公开图片内容与保存的图片摘要不一致'
        elif result['head_status'] != 200:
            status = result['head_status']
            result['message'] = ('GET 能下载图片，但 HEAD 探测失败' + (f'（HTTP {status}）' if status else '')
                                 + '；外部平台可能因此无法接收图片')
        else:
            result.update(ok=True, message='无登录 GET 下载及 HEAD 探测通过，文件可解析；不代表沃尔玛端已下载成功')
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


def diagnose(catalog, doc, row):
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(429, '图片检查繁忙，请稍后重试')
    try:
        from .listing_vision import stable_feed_row
        with catalog.connect() as db:
            current = stable_feed_row(db, row)['visible'].get('mainImageUrl')
            submitted = None
            for attempt in db.execute('SELECT id,created_at,payload_json FROM walmart_listing_attempts '
                                      'WHERE batch_id=? ORDER BY created_at DESC,id DESC', (doc['batch_id'],)):
                for item in json.loads(attempt['payload_json']).get('MPItem', []):
                    if item.get('Orderable', {}).get('sku') != row['platform_sku']:
                        continue
                    # CA stores the hero in Orderable; US stores it under Visible/PT.
                    for section in [item.get('Orderable', {}), *item.get('Visible', {}).values()]:
                        url = section.get('mainImageUrl') if isinstance(section, dict) else None
                        if isinstance(url, dict):
                            url = url.get('en')
                        if isinstance(url, str) and url:
                            submitted = dict(url=url, attempt_id=attempt['id'],
                                             submitted_at=attempt['created_at'])
                            break
                    break
                if submitted:
                    break
        current_error = ''
        try:
            current_url = public_image(current, os.environ.get('CATALOG_PUBLIC_ORIGIN', ''))
        except (ValueError, VaultError) as exc:
            current_url = ''
            current_error = str(exc)
        checks = []
        if submitted:
            checks.append(dict(label='最近一次实际提交的主图') | submitted | probe(submitted['url']))
        if current_url and (not submitted or current_url != submitted['url']):
            local = _LOCAL_PATH.fullmatch(urlsplit(current_url).path)
            with catalog.connect() as db:
                issued = not local or db.execute('SELECT 1 FROM walmart_listing_attempts WHERE payload_json LIKE ? LIMIT 1',
                                                 ('%'+local[0]+'%',)).fetchone()
            checks.append(dict(label='当前填写主图的刊登链接', **(probe(current_url) if issued else dict(
                url=current_url, ok=False, pending=True, message='此图片尚未提交，公开链接按现有规则尚未启用；未将它误判为下载失败'))))
        return dict(platform_sku=row['platform_sku'], revision=doc['revision'],
                    preview_url=row['visible'].get('mainImageUrl'), current_url=current_url,
                    changed_since_submission=bool(submitted and current_url and current_url != submitted['url']),
                    error=current_error, checks=checks)
    finally:
        _SLOTS.release()

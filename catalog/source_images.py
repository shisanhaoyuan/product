"""Download verified SKU galleries before generation; reuse content-addressed assets."""
from .amazon_markets import source_market
import hashlib
import re
import time
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from .concurrency import BoundedExecutor, WorkQueueFull, setting
from .listing_ai_client import ListingAIError
from .object_storage import StorageError

PREFIX = '/api/products/images/assets/'
IMAGE_POOL = BoundedExecutor(
    max_workers=setting('CATALOG_IMAGE_WORKERS', 4, maximum=16), max_pending=16,
    thread_name_prefix='source-images')


def image_source_keys(url):
    from .images import amazon_image_url, amazon_image_identity
    keys = [url]
    normalized = amazon_image_url(url)
    if normalized:
        keys.extend([normalized, 'amazon-asset:' + amazon_image_identity(normalized)])
    return list(dict.fromkeys(keys))


def deduplicate_gallery(db, lid, sku, urls):
    """Use exact assets and same-SKU download evidence, never visual similarity."""
    evidence = {}
    for row in db.execute('''SELECT url_hash,digest FROM listing_image_evidence
            WHERE listing_id=? AND source_sku=?''', (lid, sku)):
        evidence.setdefault(row[0], set()).add(PREFIX + row[1])
    groups = []
    for url in urls:
        keys = set(image_source_keys(url))
        for key in list(keys):
            matches = evidence.get(hashlib.sha256(key.encode()).hexdigest(), set())
            # A changing source URL must not merge different historical contents.
            if len(matches) == 1:
                keys.update(matches)
        overlaps = [i for i, (known, _) in enumerate(groups) if known & keys]
        if not overlaps:
            groups.append((keys, url))
            continue
        first = overlaps[0]
        preferred = groups[first][1]
        for index in reversed(overlaps):
            known, existing = groups.pop(index)
            keys.update(known)
            if existing.startswith(PREFIX):
                preferred = existing
        if url.startswith(PREFIX):
            preferred = url
        groups.insert(first, (keys, preferred))
    return [url for _, url in groups]


def cached_image(catalog, lid, sku, url):
    from .listing_vision import image_data
    with catalog.connect() as db:
        rows = db.execute('''SELECT DISTINCT digest FROM listing_image_evidence
            WHERE listing_id=? AND source_sku=? AND url_hash=?''',
            (lid, sku, hashlib.sha256(url.encode()).hexdigest())).fetchall()
    if len(rows) == 1:
        local = PREFIX + rows[0][0]
        try:
            image_data(catalog, local, thumbnail=False)
            return local
        except (ListingAIError, HTTPException, StorageError, ValueError, OSError):
            pass  # Missing/corrupt cached bytes must be collected again.
    return ''


def collect_images(catalog, lid, sku, urls, *, saved_gallery=None):
    from .listing_vision import image_data
    candidates = list(dict.fromkeys(u for u in urls if isinstance(u, str) and u))
    selected = candidates[:32]

    # Resolve only this SKU's associations once. Cached/local assets never enter
    # the bounded network queue, even when other employees fill it with downloads.
    with catalog.connect() as db:
        evidence = {}
        for row in db.execute("""SELECT url_hash,digest FROM listing_image_evidence
                WHERE listing_id=? AND source_sku=?""", (lid, sku)):
            evidence.setdefault(row[0], set()).add(row[1])
    verified = {}
    captured = {}
    for row in (saved_gallery or {}).get('saved', []):
        if isinstance(row, dict) and isinstance(row.get('url'), str) and row['url'].startswith(PREFIX):
            captured.setdefault(row.get('source_url'), set()).add(row['url'])

    def remember(url, digest, dimensions):
        missing = [key for key in image_source_keys(url)
                   if digest not in evidence.get(hashlib.sha256(key.encode()).hexdigest(), set())]
        if missing:
            with catalog.connect() as db:
                # Immutable evidence is idempotent under its composite primary key.
                hashes = sorted({hashlib.sha256(key.encode()).hexdigest() for key in missing})
                marks = ','.join('(?,?,?,?,?,?,?)' for _ in hashes)
                params = [v for key in hashes for v in
                          (lid, sku, key, digest, dimensions['width'], dimensions['height'], int(time.time()))]
                db.execute(f'INSERT INTO listing_image_evidence VALUES {marks} ON CONFLICT DO NOTHING', params)

    def reuse(url):
        if url.startswith(PREFIX):
            local = url
        else:
            # Exact history wins; conflicting versions must not be guessed.
            matches = evidence.get(hashlib.sha256(url.encode()).hexdigest(), set())
            if not matches:
                matches = set().union(*(evidence.get(hashlib.sha256(key.encode()).hexdigest(), set())
                                        for key in image_source_keys(url)[1:]))
            if len(matches) != 1:
                saved = captured.get(url, set()) if not matches else set()
                if len(saved) != 1:
                    return None
                local = next(iter(saved))
            else:
                local = PREFIX + next(iter(matches))
        try:
            if local not in verified:
                dimensions = {}
                digest, _ = image_data(catalog, local, dimensions, thumbnail=False)
                verified[local] = digest, dimensions
            digest, dimensions = verified[local]
        except (ListingAIError, HTTPException, StorageError, ValueError, OSError):
            return None  # Missing/corrupt assets need the original source again.
        remember(url, digest, dimensions)
        return dict(source_url=url, url=local, cached=True)

    def collect(url):
        try:
            dimensions = {}
            digest, _ = image_data(catalog, url, dimensions, thumbnail=False)
            remember(url, digest, dimensions)
            return dict(source_url=url, url=PREFIX + digest, cached=url.startswith(PREFIX))
        except (ListingAIError, HTTPException, StorageError, ValueError, OSError, httpx.HTTPError) as exc:
            if isinstance(exc, HTTPException):
                reason = str(exc.detail)
            elif isinstance(exc, httpx.TimeoutException):
                reason = '图片下载超时，请稍后重试或本地上传'
            elif isinstance(exc, httpx.HTTPError):
                reason = '图片服务器连接失败，请稍后重试或本地上传'
            elif isinstance(exc, (ListingAIError, StorageError)):
                reason = str(exc)
            else:
                reason = '图片地址或文件无效，请重新采集或本地上传'
            return dict(source_url=url, reason=reason,
                        temporary=isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)))

    results = [reuse(url) for url in selected]
    downloads = [(index, url) for index, url in enumerate(selected) if results[index] is None]
    # At most two outstanding missing images per gallery; preserve source order.
    for offset in range(0, len(downloads), 2):
        pending = []
        for index, url in downloads[offset:offset + 2]:
            try:
                pending.append((index, url, IMAGE_POOL.submit(collect, url)))
            except WorkQueueFull:
                pending.append((index, url, None))
        for index, url, future in pending:
            results[index] = future.result() if future else dict(
                source_url=url, reason='图片处理繁忙，请稍后重试', temporary=True)
    saved = [r for r in results if r.get('url')]
    failures = [dict(index=i+1, reason=r['reason']) for i, r in enumerate(results) if not r.get('url')]
    images = list(dict.fromkeys(r['url'] for r in saved))
    state = 'complete' if saved and not failures and len(candidates) <= 32 else 'partial' if saved else 'failed' if selected else 'missing'
    message = f'发现 {len(candidates)} 张图片，已保存 {len(images)} 张到服务器' if images else f'发现 {len(candidates)} 张图片，未取得可用图片'
    if saved and all(r.get('cached') for r in saved):
        message = f'已直接复用商品库图片 {len(images)} 张，无需重新下载'
    if failures:
        message += f'，{len(failures)} 张失败：' + failures[0]['reason']
    if len(candidates) > 32:
        message += '；本次最多采集前 32 张，其余原图保留'
    return dict(state=state, message=message, images=images, saved=saved, failures=failures,
                deferred_urls=[r['source_url'] for r in results if r.get('temporary')],
                discovered_count=len(candidates),
                failed_urls=[r['source_url'] for r in results if not r.get('url')])


def collect_amazon_images(catalog, lid, sku, asin, html):
    from .images import amazon_images
    try:
        urls = amazon_images(html, asin)
    except ValueError as exc:
        return dict(state='missing', message=str(exc), images=[], saved=[], failures=[])
    return collect_images(catalog, lid, sku or '', urls)


def recover_imported_images(catalog, item, variant, urls, collection):
    """One current-ASIN gallery attempt for failed ERP images, retaining successes."""
    from .listing_vision import IMPORTED_IMAGE_HOSTS
    from .images import HumanVerificationRequired, fetch_amazon_page
    from .source_capture import collect_quote_page
    if item.get('source') not in ('Amazon', 'Amazon_CA') or collection.get('recovery') or not collection.get('failures'):
        return collection
    asin = variant.get('asin', '')
    if not re.fullmatch(r'[A-Z0-9]{10}', asin):
        return collection
    def imported(url):
        try:
            return urlsplit(url).hostname in IMPORTED_IMAGE_HOSTS
        except ValueError:
            return False
    failed_urls = collection.get('failed_urls')
    if failed_urls is None:
        candidates = list(dict.fromkeys(u for u in urls if isinstance(u, str) and u))
        failed_urls = [candidates[f['index']-1] for f in collection['failures']
                       if 0 < f.get('index', 0) <= len(candidates)]
    if not any(imported(u) and u not in collection.get('deferred_urls', ()) for u in failed_urls):
        return collection
    try:
        market=source_market(item['source'])
        html, _, _ = collect_quote_page(asin, fetch_amazon_page) if market=='US' else collect_quote_page(asin, fetch_amazon_page,market)
        recovered = collect_amazon_images(catalog, item['listing_id'], variant['sku'], asin, html)
        images = list(dict.fromkeys(collection['images'] + recovered['images']))
        return collection | dict(
            state='partial' if images else 'failed', images=images,
            saved=collection['saved'] + recovered['saved'], recovery='amazon_current_asin',
            recovered_images=recovered['images'], failed_urls=failed_urls + recovered.get('failed_urls', []),
            deferred_urls=collection.get('deferred_urls', []) + recovered.get('deferred_urls', []),
            recovery_failures=recovered['failures'],
            message=f'原图片已保存 {len(collection["images"])} 张；当前 ASIN 补采保存 {len(recovered["images"])} 张。'
                    + (f'共 {len(images)} 张可用，失效旧链接已从本次刊登选择中移除。' if images else recovered['message']))
    except (ValueError, OSError, ListingAIError) as exc:
        message = 'Amazon 要求人机验证，请完成验证或上传当前 SKU 图片' if isinstance(exc, HumanVerificationRequired) else str(exc)[:200]
        return collection | dict(recovery='amazon_current_asin', message=collection['message']+'；原图补采失败：'+message)


def reuse_verified_source_gallery(collection, source_capture, asin):
    """Replace failed imported CDN images with the already saved same-ASIN gallery."""
    from .listing_vision import IMPORTED_IMAGE_HOSTS
    if collection.get('recovery') or not source_capture or source_capture.get('asin') != asin:
        return collection
    failed_urls = collection.get('failed_urls') or []
    def imported(url):
        try:
            return urlsplit(url).hostname in IMPORTED_IMAGE_HOSTS
        except (TypeError, ValueError):
            return False
    if not any(imported(url) for url in failed_urls):
        return collection
    gallery = source_capture.get('image_collection') or {}
    saved = [row for row in gallery.get('saved', [])
             if isinstance(row, dict) and isinstance(row.get('url'), str)
             and re.fullmatch(re.escape(PREFIX) + r'[a-f0-9]{64}', row['url'])]
    saved_urls = {row['url'] for row in saved}
    gallery_images = [url for url in gallery.get('images', [])
                      if isinstance(url, str) and url in saved_urls]
    if not gallery_images:
        return collection
    images = list(dict.fromkeys([*collection.get('images', []), *gallery_images]))
    existing_saved = {(row.get('source_url'), row.get('url')) for row in collection.get('saved', [])
                      if isinstance(row, dict)}
    recovered_saved = [row for row in saved if (row.get('source_url'), row['url']) not in existing_saved]
    return collection | dict(
        state='partial' if collection.get('failures') else 'complete',
        images=images,
        saved=[*collection.get('saved', []), *recovered_saved],
        recovery='saved_current_asin_gallery',
        recovered_images=gallery_images,
        message=(f'已复用来源采集保存的同 ASIN 图片 {len(gallery_images)} 张，替换失效 ERP 图片；'
                 f'目前共 {len(images)} 张服务器图片可用。'),
    )


def localize_row(row, collection):
    """Localize verified images without discarding selections on transient failures."""
    from .listing_content import DEFAULT_IMAGE_COUNT, image_urls
    from .walmart_listing_schema import ensure_public_url

    mapping = {r['source_url']: r['url'] for r in collection['saved']}
    visible = row['visible']
    original = image_urls(visible)
    failed = set(collection.get('failed_urls', []))
    pending = []
    for url in collection.get('deferred_urls', []):
        try:
            ensure_public_url(url)
        except ValueError:
            continue
        pending.append(url)
    failed.difference_update(pending)
    visible['mainImageUrl'] = mapping.get(visible.get('mainImageUrl'), visible.get('mainImageUrl', ''))
    if isinstance(visible.get('productSecondaryImageURL'), list):
        visible['productSecondaryImageURL'] = list(dict.fromkeys(
            mapping.get(url, url) for url in visible['productSecondaryImageURL'] if url not in failed))
    if visible['mainImageUrl'] in failed:
        visible['mainImageUrl'] = ''
    # Replace a failed hero with a verified image, preserving user-selected extras.
    if visible['mainImageUrl'] not in collection['images'] and collection['images']:
        if visible['mainImageUrl'] in pending:
            visible['productSecondaryImageURL'] = [visible['mainImageUrl'], *visible.get('productSecondaryImageURL', [])]
        visible['mainImageUrl'] = collection['images'][0]
        if not visible.get('productSecondaryImageURL'):
            visible['productSecondaryImageURL'] = collection['images'][1:DEFAULT_IMAGE_COUNT]
    if isinstance(visible.get('productSecondaryImageURL'), list):
        visible['productSecondaryImageURL'] = [u for u in visible['productSecondaryImageURL']
                                              if u != visible['mainImageUrl']]
    if collection.get('recovered_images'):
        selected = list(dict.fromkeys([visible['mainImageUrl'], *visible.get('productSecondaryImageURL', []),
                                       *collection['recovered_images']]))
        selected = [u for u in selected if u][:max(DEFAULT_IMAGE_COUNT, len(original))]
        visible['mainImageUrl'] = selected[0] if selected else ''
        visible['productSecondaryImageURL'] = selected[1:]
    if pending:
        # Unverified URLs belong only to the draft, never to the vision input.
        selected = image_urls(visible) or pending[:DEFAULT_IMAGE_COUNT]
        visible['mainImageUrl'] = selected[0]
        visible['productSecondaryImageURL'] = selected[1:]
        count = len(set(selected).intersection(pending))
        if count:
            collection['message'] += f'。草稿保留 {count} 张原图链接，服务器尚未验证这些图片的内容'

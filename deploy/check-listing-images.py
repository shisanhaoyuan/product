"""Run as jiwu from the project root: .venv/bin/python - zth 24 < deploy/check-listing-images.py"""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row

from catalog import listing_oss as oss
from catalog.config import load_env_file
from catalog.listing_media_diagnostics import download_feedback_scope, payload_images, probe
from catalog.walmart_listing_schema import listing_media_origin, primary_image_error


def problem(result):
    errors = result.get('errors') or []
    text = ' '.join(str(e.get('original', '')) + ' ' + str(e.get('code', '')) for e in errors)
    text += ' ' + str(result.get('message', ''))
    if any(download_feedback_scope(e) == 'main' for e in errors) or primary_image_error(text) or '主图' in text:
        return '主图异常'
    if any(download_feedback_scope(e) == 'all' for e in errors):
        return '下载失败(未指明主图)'
    if re.search('image|picture|图片', text, re.I):
        return '其他图片反馈'
    return ''


def attempts(db, username, hours):
    # Same attribution as account_activity_stats: submitter, not draft creator.
    with db.cursor(name='image_diagnostics') as cur:
        cur.itersize = 20
        cur.execute("""
            WITH recent AS MATERIALIZED (
                SELECT a.id, a.store_id, a.batch_id, a.created_at, q.actor_id
                FROM walmart_listing_attempts a LEFT JOIN walmart_submit_queue q ON q.attempt_id=a.id
                WHERE a.created_at::timestamptz >= now() - %s * interval '1 hour'
            ), actors AS (
                SELECT r.id, r.store_id, r.created_at FROM recent r
                JOIN users u ON u.id=COALESCE(r.actor_id, (
                    SELECT e.actor_id FROM walmart_listing_events e
                    WHERE e.batch_id=r.batch_id AND e.details_json::jsonb->>'attempt_id'=r.id
                    ORDER BY e.at,e.id LIMIT 1))
                WHERE lower(u.username)=lower(%s)
                ORDER BY r.created_at::timestamptz DESC,r.id DESC LIMIT 2001
            )
            SELECT a.id,a.store_id,s.name,a.feed_id,a.state,a.payload_json,a.results_json,
                   to_char(a.created_at::timestamptz AT TIME ZONE 'Asia/Shanghai','MM-DD HH24:MI') AS stamp
            FROM actors x JOIN walmart_listing_attempts a ON a.id=x.id
            JOIN listing_stores s ON s.id=a.store_id ORDER BY a.created_at::timestamptz DESC,a.id DESC
        """, (hours, username))
        yield from cur


def report(db, username, hours):
    print('北美 OSS（jiwu.env 配置）启用:', oss.active(), '美国默认:', os.getenv('CATALOG_LISTING_OSS_ALL_US', '1'),
          '单独启用的店铺 ID:', os.getenv('CATALOG_LISTING_OSS_STORES') or '无', '并发:', oss.transfer_workers())
    print('当前桶副本状态（全部账号）：')
    for row in db.execute("""
        SELECT state,count(*) AS n,count(*) FILTER (WHERE failures>0) AS retries,
          count(*) FILTER (WHERE touched>=extract(epoch FROM now())-3600) AS recent,
          count(*) FILTER (WHERE state='uploading' AND NOT EXISTS (
            SELECT 1 FROM listing_media_lease l WHERE l.token=c.token AND l.until_at>extract(epoch FROM now())
          )) AS expired
        FROM listing_media_copies c WHERE bucket=%s GROUP BY state ORDER BY state
    """, (oss.bucket(),)):
        print(row['state'], '共', row['n'], '最近1小时引用', row['recent'], '有失败记录', row['retries'],
              '上传租期已过', row['expired'])
    print('提交账号:', username, '最近', hours, '小时，按店铺 SKU 取该账号最近一次有 Feed 的提交')
    counts, codes, unsent = Counter(), Counter(), Counter()
    seen, samples, examples = set(), {}, []
    for index, row in enumerate(attempts(db, username, hours)):
        if index == 2000:
            print('超过上限，仅检查最近 2000 个小批')
            break
        if not row['feed_id']:
            unsent[row['state']] += 1
            continue
        payload = json.loads(row['payload_json'])
        results = json.loads(row['results_json'])
        routes = dict(oss.main_routes(payload))
        enabled = oss.enabled(row['store_id'], payload)
        for item in payload.get('MPItem', []):
            sku = item['Orderable']['sku']
            key = (row['store_id'], sku)
            if key in seen:
                continue
            seen.add(key)
            urls = [i['url'] for i in payload_images(item) if 'mainImageUrl' in i['path']]
            route = '+'.join(sorted(routes.get(sku, []))) or '缺主图'
            if route != '缺主图' and not all(urls):
                route += '+部分为空'
            result = results.get(sku) or {}
            issue = problem(result)
            counts[row['name'], enabled, route, issue or result.get('status', '无回执')] += 1
            if issue:
                for error in result.get('errors') or []:
                    code = str(error.get('code') or '')
                    codes[code if re.fullmatch('[A-Za-z0-9_.-]{1,100}', code) else '无标准码'] += 1
            if (issue or '缺主图' in route or '部分为空' in route) and len(examples) < 8:
                examples.append((row['stamp'], row['name'], sku, row['id'][:12], route, issue))
            for url in urls:
                if url and route in ('origin', 'oss'):
                    samples.setdefault((route, bool(issue)), (sku, url))
    print('未获 Feed 编号的小批:', dict(unsent), '已获 Feed 的去重 SKU:', len(seen))
    print('店铺 | 按当前配置应走OSS | 实际主图线路 | 回执/问题 | SKU数')
    for group, count in counts.most_common(40):
        print(*group, count, sep=' | ')
    print('图片异常 SKU 的回执错误码:', codes.most_common(12))
    for example in examples:
        print('样例(北京时间/店铺/SKU/小批前缀/线路/问题):', *example)
    return samples


def prepare(db, samples):
    # If the account used only the domestic route, still test a recent real OSS URL.
    name = oss.bucket()
    if name and not any(route == 'oss' for route, _ in samples):
        for row in db.execute("""SELECT payload_json FROM walmart_listing_attempts
                WHERE feed_id<>'' ORDER BY created_at DESC LIMIT 100"""):
            urls = (img['url'] for item in json.loads(row['payload_json']).get('MPItem', [])
                    for img in payload_images(item) if 'mainImageUrl' in img['path'])
            url = next((v for v in urls if v.startswith('https://' + oss.endpoint(name) + oss.PREFIX)), '')
            if url:
                samples['oss', False] = ('全站对照', url)
                break
    checks = []
    for (route, issue), (sku, url) in samples.items():
        parsed = urlsplit(url)
        match = oss.PATH.fullmatch(parsed.path)
        if not match or parsed.query or parsed.fragment:
            continue
        if route == 'oss':
            if not name or parsed.netloc != oss.endpoint(name):
                continue
        elif parsed.netloc != urlsplit(listing_media_origin()).netloc:
            continue
        digest = match[1]
        obj = db.execute('SELECT backend,size FROM image_objects WHERE digest=%s', (digest,)).fetchone()
        local = '无原图记录' if not obj else obj['backend']
        if local == 'filesystem' and os.getenv('CATALOG_IMAGE_ROOT'):
            path = Path(os.environ['CATALOG_IMAGE_ROOT']) / digest[:2] / digest
            try:
                local = '文件大小正常' if path.stat().st_size == obj['size'] else '大小不符'
            except OSError:
                local = '原文件不可读或不存在'
        copy = db.execute('SELECT state,sha FROM listing_media_copies WHERE bucket=%s AND digest=%s',
                          (name, digest)).fetchone()
        checks.append((route, issue, sku, local, copy, url))
    return checks


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('username')
    parser.add_argument('hours', type=int, nargs='?', default=24)
    args = parser.parse_args()
    if not 1 <= args.hours <= 168:
        parser.error('时间范围为 1 至 168 小时')
    load_env_file('/etc/jiwu.env')
    with psycopg.connect(os.environ['CATALOG_DATABASE_URL'], row_factory=dict_row,
                         connect_timeout=5, options='-c default_transaction_read_only=on -c statement_timeout=20000') as db:
        checks = prepare(db, report(db, args.username, args.hours))
    print('匿名抽查（从当前服务器发起，非沃尔玛节点），数量:', len(checks))
    for route, issue, sku, local, copy, url in checks:
        result = probe(url, expected=copy['sha'] if copy and route == 'oss' else None)
        print(sku, route, '异常样本' if issue else '对照样本', local, 'OSS副本:', copy['state'] if copy else '无',
              'HEAD:', result.get('initial_head_status', result['head_status']), 'GET:', result['get_status'],
              '下载毫秒:', result.get('download_ms'), result['message'])


if __name__ == '__main__':
    try:
        main()
    except (psycopg.Error, ValueError, OSError, KeyError) as exc:
        raise SystemExit('诊断未完成：' + type(exc).__name__ + ' ' + str(getattr(exc, 'sqlstate', '') or '')) from None

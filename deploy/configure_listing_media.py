"""Add a dedicated public-image transport/logging location to the BaoTa vhost.

Run after updating code: sudo python3 deploy/configure_listing_media.py
Does not change image URLs, authentication, files, ports or bandwidth limits.
"""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

MARKER = '# Managed listing image transport v1'
LOG_FORMAT = '''# Managed listing image transport log v1
log_format jiwu_image_transfer escape=json '{"time":"$time_iso8601","remote":"$remote_addr","method":"$request_method","uri":"$uri","status":"$status","body_bytes_sent":"$body_bytes_sent","content_length":"$sent_http_content_length","request_time":"$request_time","upstream_response_time":"$upstream_response_time","upstream_status":"$upstream_status","completion":"$request_completion","encoding":"$sent_http_content_encoding","user_agent":"$http_user_agent"}';

'''
LOCATION = '''    # Managed listing image transport v1
    location ^~ /api/listing-media/ {
        # JPEG/PNG are already compressed. Preserve length and raw image bytes.
        gzip off;
        proxy_set_header Accept-Encoding "";
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_connect_timeout 5s;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
        send_timeout 120s;
        proxy_buffering on;
        proxy_cache off;
        access_log /www/wwwlogs/jiwu_https.log;
        access_log /www/wwwlogs/jiwu_listing_media.log jiwu_image_transfer;
    }

'''


def patch_configuration(content):
    if MARKER in content:
        if LOCATION in content and LOG_FORMAT in content:
            return content
        raise ValueError('图片专用配置已被人工修改，未覆盖')
    if '/api/listing-media/' in content or 'jiwu_image_transfer' in content:
        raise ValueError('已有图片专用规则，请人工合并，未覆盖')
    servers = list(re.finditer(r'^\s*server\s*\{', content, flags=re.M))
    if len(servers) != 1:
        raise ValueError('文件不是单一站点配置，未修改')
    if 'proxy_pass http://127.0.0.1:8765;' not in content:
        raise ValueError('未找到集物后端地址，未修改')
    point = servers[0].end()
    return LOG_FORMAT + content[:point] + '\n' + LOCATION + content[point:]


def replace(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        os.fchmod(file.fileno(), mode)
        file.write(content.encode())
        file.flush()
        os.fsync(file.fileno())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('/www/server/panel/vhost/nginx/jiwu_https.conf'))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('请在服务器以 root 执行')
    nginx = shutil.which('nginx') or '/www/server/nginx/sbin/nginx'
    path = args.config
    if path.is_symlink():
        parser.error('配置路径是符号链接，未修改')
    original = path.read_text()
    updated = patch_configuration(original)
    subprocess.run([nginx, '-t'], check=True)
    if updated == original:
        print('图片专用配置已存在，无需重复修改')
        return
    # Backup suffix must not end in .conf (BaoTa includes every *.conf).
    backup = path.with_name(path.name + '.backup-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f'))
    shutil.copy2(path, backup)
    mode = path.stat().st_mode & 0o777
    replace(path, updated, mode)
    try:
        subprocess.run([nginx, '-t'], check=True)
        subprocess.run([nginx, '-s', 'reload'], check=True)
    except subprocess.CalledProcessError:
        replace(path, original, mode)
        subprocess.run([nginx, '-t'], check=False)
        subprocess.run([nginx, '-s', 'reload'], check=False)
        raise SystemExit('检查或重载失败，已恢复原配置') from None
    print(f'图片接口配置已重载；备份：{backup}')
    print('传输日志：/www/wwwlogs/jiwu_listing_media.log')
    print('此设置不会增加服务器公网带宽，也不能保证平台审核通过。')


if __name__ == '__main__':
    main()

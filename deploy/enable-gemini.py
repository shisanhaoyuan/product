"""Add Gemini to production; preserve GPT and copy only AI fields from staging."""
import os
from pathlib import Path
import shlex
import tempfile
import time
from urllib.parse import urlsplit

PREFIX = 'CATALOG_LISTING_AI_'
FIELDS = ('ENABLED', 'BASE_URL', 'MODEL', 'KEY', 'KEYS', 'STREAM', 'VISION', 'SUPPLEMENT')


def read(path):
    result = {}
    for line in path.read_text().splitlines():
        parts = shlex.split(line, comments=True)
        if len(parts) == 1 and '=' in parts[0]:
            key, value = parts[0].split('=', 1)
            if key.startswith(PREFIX):
                result[key[len(PREFIX):]] = value
    return result


def effective(path, root):
    values = read(path)
    private = Path(values.get('ENV_FILE') or root / '.env.listing-ai')
    if not private.is_absolute():
        private = root / private
    inherited = read(private) if private.exists() else {}
    return {**inherited, **values}


def complete(values, channel):
    profile = {field: values.get(channel.upper() + '_' + field, '') for field in FIELDS}
    return valid(profile)


def valid(profile):
    import json
    try:
        keys = json.loads(profile.get('KEYS') or '[]')
    except ValueError:
        return False
    endpoint = urlsplit(profile.get('BASE_URL', ''))
    return bool(profile.get('ENABLED') == '1' and profile.get('MODEL')
                and (profile.get('KEY') or isinstance(keys, list) and keys)
                and endpoint.scheme == 'https' and endpoint.hostname)


def restore(production, stage, production_root, stage_root):
    if production.is_symlink():
        raise ValueError('正式服配置不能是符号链接')
    original = production.read_text()
    if 'CATALOG_ENVIRONMENT=staging' in original.splitlines():
        raise ValueError('目标不能是测试服配置')
    values = effective(production, production_root)
    stage_values = effective(stage, stage_root)
    additions = {}
    for channel, source in (('gpt', values), ('gemini', stage_values)):
        if complete(values, channel):
            continue
        if any(values.get(channel.upper()+'_'+field) for field in FIELDS):
            raise ValueError('已有不完整的 ' + channel + ' 通道配置，未覆盖')
        profile = {field: source.get(channel.upper()+'_'+field, '') for field in FIELDS}
        if not valid(profile):
            profile = {field: source.get(field, '') for field in FIELDS}
        if not valid(profile) or not profile['MODEL'].lower().startswith(channel):
            raise ValueError('未找到完整的 ' + channel + ' 配置，原配置未修改')
        for field, value in profile.items():
            if value:
                if '\n' in value or '\r' in value:
                    raise ValueError('AI 配置不能含换行')
                additions[PREFIX+channel.upper()+'_'+field] = value
    # Do not replace legacy GPT credentials or unrelated service configuration.
    lines = [line for line in original.splitlines()
             if not line.strip().startswith(PREFIX+'CHANNEL=')]
    lines.extend(key+'='+shlex.quote(value) for key,value in additions.items())
    lines.append(PREFIX+'CHANNEL=gpt')
    updated = '\n'.join(lines)+'\n'
    if updated == original:
        return
    metadata = production.stat()
    backup_fd, backup_name = tempfile.mkstemp(prefix=production.name + '.ai-backup-' + str(int(time.time())) + '-', dir=production.parent)
    with os.fdopen(backup_fd, 'w') as saved:
        saved.write(original)
        saved.flush()
        os.fsync(saved.fileno())
    fd, name = tempfile.mkstemp(prefix=production.name + '.tmp-', dir=production.parent)
    try:
        with os.fdopen(fd, 'w') as target:
            target.write(updated)
            target.flush()
            os.fsync(target.fileno())
        os.chown(name, metadata.st_uid, metadata.st_gid)
        os.chmod(name, 0o600)
        os.replace(name, production)
    finally:
        Path(name).unlink(missing_ok=True)


if __name__ == '__main__':
    if os.geteuid() != 0:
        raise SystemExit('请在宝塔 root 终端执行')
    try:
        restore(Path('/etc/jiwu.env'), Path('/etc/jiwu-stage.env'),
                Path('/www/wwwroot/jiwu'), Path('/opt/jiwu-stage/current'))
    except (OSError, ValueError):
        raise SystemExit('Gemini 配置未完成。请核对正式服 GPT 和测试服 Gemini 配置；原文件已保留。') from None
    print('正式服已添加 Gemini（每个密钥最多 10 并发），默认仍为 GPT。请重启 jiwu 服务生效。')

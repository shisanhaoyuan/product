"""Preserve Gemini and copy only GPT AI settings into the isolated staging env."""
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


def restore(stage, production, stage_root, production_root):
    if stage.is_symlink():
        raise ValueError('测试服配置不能是符号链接')
    original = stage.read_text()
    if 'CATALOG_ENVIRONMENT=staging' not in original.splitlines():
        raise ValueError('目标不是测试服配置，未修改')
    values = effective(stage, stage_root)
    production_values = effective(production, production_root)
    additions = {}
    for channel, source in (('gemini', values), ('gpt', production_values)):
        if complete(values, channel):
            continue
        existing = {field: values.get(channel.upper() + '_' + field, '') for field in FIELDS}
        # Do not silently replace a partly configured named channel.
        if any(existing.values()):
            raise ValueError('已有不完整的 ' + channel + ' 通道配置，请补齐后重试')
        profile = {field: source.get(field, '') for field in FIELDS}
        if not valid(profile) or not profile['MODEL'].lower().startswith(channel):
            raise ValueError('未找到完整的 ' + channel + ' 配置，原配置未修改')
        for field, value in profile.items():
            if value:
                if '\n' in value or '\r' in value:
                    raise ValueError('AI 配置不能含换行')
                additions[PREFIX + channel.upper() + '_' + field] = value

    # Keep original Gemini variables and all other service settings unchanged.
    lines = [line for line in original.splitlines()
             if not (line.strip().startswith(PREFIX + 'CHANNEL='))]
    lines.extend(key + '=' + shlex.quote(value) for key, value in additions.items())
    lines.append(PREFIX + 'CHANNEL=gpt')
    updated = '\n'.join(lines) + '\n'
    if updated == original:
        return
    metadata = stage.stat()
    backup_fd, backup_name = tempfile.mkstemp(prefix=stage.name + '.ai-backup-' + str(int(time.time())) + '-', dir=stage.parent)
    with os.fdopen(backup_fd, 'w') as saved:
        saved.write(original)
        saved.flush()
        os.fsync(saved.fileno())
    fd, name = tempfile.mkstemp(prefix=stage.name + '.tmp-', dir=stage.parent)
    try:
        with os.fdopen(fd, 'w') as target:
            target.write(updated)
            target.flush()
            os.fsync(target.fileno())
        os.chown(name, metadata.st_uid, metadata.st_gid)
        os.chmod(name, 0o600)
        os.replace(name, stage)
    finally:
        Path(name).unlink(missing_ok=True)


if __name__ == '__main__':
    if os.geteuid() != 0:
        raise SystemExit('请在宝塔 root 终端执行')
    try:
        restore(Path('/etc/jiwu-stage.env'), Path('/etc/jiwu.env'),
                Path('/opt/jiwu-stage/current'), Path('/www/wwwroot/jiwu'))
    except (OSError, ValueError):
        raise SystemExit('AI 通道配置恢复失败，未写入新配置。请核对测试服 Gemini 和正式服 GPT 配置文件；原文件已保留。') from None
    print('已保留 Gemini 并恢复 GPT，测试服默认选择 GPT。')

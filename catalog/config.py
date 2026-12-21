"""Read a private systemd-compatible environment file without executing shell code."""
import os
import shlex
from pathlib import Path

ORDER_API_KEYS = frozenset({
    'ORDER_API_BASE', 'ORDER_API_KEY', 'ORDER_API_WRITE_ENABLED', 'ORDER_API_AUTO_SYNC',
})


def load_env_file(path):
    path = Path(path)
    if path.stat().st_mode & 0o077:
        raise ValueError('环境文件需设为 chmod 600，避免泄露数据库和 OSS 凭据')
    values = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        try:
            parts = shlex.split(line, comments=True)
        except ValueError:
            raise ValueError(f'环境文件第 {number} 行的引号或转义不完整') from None
        if not parts:
            continue
        if len(parts) != 1 or '=' not in parts[0]:
            raise ValueError(f'环境文件第 {number} 行需使用 KEY=value 格式，带空格的值请用引号')
        key, value = parts[0].split('=',1)
        if not key.startswith(('CATALOG_', 'OSS_')) and key not in ORDER_API_KEYS:
            raise ValueError(f'环境文件第 {number} 行包含未支持的配置项')
        values[key] = value
    os.environ.update(values)
    return values

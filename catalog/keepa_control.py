"""Live patrol policy. The public settings file never contains an API key."""
import argparse
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


def config_path():
    return Path(os.getenv('KEEPA_PATROL_CONFIG', '/etc/jiwu-keepa-patrol.conf'))


@dataclass(frozen=True)
class Policy:
    markets: tuple = ('US', 'CA')
    hourly: int | None = None
    reserve: int = 0
    active: bool = False
    error: str = ''
    mode: str = 'basic'

    def limit(self, rate):
        total = rate * 60
        return max(0, min(total - self.reserve, self.hourly if self.hourly is not None else total))


def parse(value):
    parts = value.upper().split()
    mode = parts.pop().lower() if parts and parts[-1] in ('BASIC', 'BUYBOX') else 'basic'
    if parts == ['PAUSE']:
        return Policy(hourly=0)
    if len(parts) not in (2, 3) or parts[0] not in ('CA', 'US', 'ALL'):
        raise ValueError('格式：CA|US|ALL 巡查上限 [运营最低预留] [basic|buybox]，或 pause')
    if not all(n.isascii() and n.isdecimal() and len(n) <= 6 for n in parts[1:]):
        raise ValueError('额度必须为非负整数')
    hourly = int(parts[1])
    reserve = int(parts[2]) if len(parts) == 3 else 0
    markets = ('US', 'CA') if parts[0] == 'ALL' else (parts[0],)
    return Policy(markets, hourly, reserve, hourly > 0, mode=mode)


def policy():
    try:
        return parse(config_path().read_text(encoding='utf-8'))
    except FileNotFoundError:
        return Policy(active=os.getenv('KEEPA_AUTO_PATROL') == '1')
    except (OSError, ValueError):
        return Policy(hourly=0, error='巡查配置不可读或格式错误，已暂停自动巡查')


def main(args=None):
    parser = argparse.ArgumentParser(description='设置 Keepa 自动巡查站点及每小时 Token 额度')
    parser.add_argument('settings', nargs='*', help='CA|US|ALL 巡查上限 [运营最低预留] [basic|buybox]，或 pause / status')
    values = parser.parse_args(args).settings
    path = config_path()
    if values and values != ['status']:
        value = ' '.join(values)
        if values == ['pause']:
            current = policy()
            market = current.markets[0] if len(current.markets) == 1 else 'ALL'
            value = f'{market} 0 {current.reserve} {current.mode}'
        try:
            parse(value)
        except ValueError as exc:
            parser.error(str(exc))
        with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as tmp:
            tmp.write(value + '\n')
        try:
            os.chmod(tmp.name, 0o644)
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    current = policy()
    if current.error:
        parser.error(current.error)
    if current.hourly is None:
        print('未设置独立巡查配置，沿用服务环境变量')
    elif not current.active:
        print('自动巡查：暂停')
    else:
        print('巡查配置：', '/'.join(current.markets), current.mode, '每小时上限', current.hourly,
              '运营最低预留', current.reserve, 'Token；实际额度见巡查页面')


if __name__ == '__main__':
    main()

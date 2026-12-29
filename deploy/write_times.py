"""journalctl -u jiwu --since '30 minutes ago' -o cat --no-pager | python3 deploy/write_times.py"""
import math
import sys
from collections import defaultdict
from statistics import median


def summarize(lines):
    groups = defaultdict(list)
    for line in lines:
        _, marker, record = line.partition('WriteTiming ')
        if not marker:
            continue
        try:
            method, route, *fields = record.split()
            values = dict(field.split('=', 1) for field in fields)
            status = int(values['status'])
            row = tuple(float(values[k]) for k in
                        ('app', 'queue', 'pool', 'advisory', 'sql', 'release', 'invalidate', 'calls'))
        except (ValueError, KeyError):
            continue
        groups[method, route, status].append(row)
    for key, samples in groups.items():
        samples.sort()
        times = [r[0] for r in samples]
        yield key, len(times), median(times), times[math.ceil(.95 * len(times)) - 1], samples[-1]


def main(lines):
    rows = sorted(summarize(lines), key=lambda item: item[3], reverse=True)
    if not rows:
        print('未找到写入计时记录，请确认已更新程序且时间段内有操作。')
        return
    print('单位为毫秒，按 P95 从高到低排列。最慢一笔的分项不包含全部业务处理时间。')
    print('次数  中位数   P95    最慢  | 最慢一笔的排队 取连接 协作锁 SQL 事务结束 缓存失效 SQL次数 | 状态 操作')
    for (method, route, status), count, p50, p95, worst in rows:
        total, *stages, calls = worst
        detail = ' '.join(f'{v:7.1f}' for v in stages)
        print(f'{count:4} {p50:7.1f} {p95:7.1f} {total:7.1f} | {detail} {calls:6.0f} | {status} {method} {route}')
    print('HTTP 统计到服务端开始响应。TX 单列请求外的 PostgreSQL 写入事务，含后台任务。')


if __name__ == '__main__':
    main(sys.stdin)

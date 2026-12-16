"""Conservative receipt watchdog for a dual01 + P001 engineering run."""
import json
import time
from pathlib import Path

import ering_protocol
import pressure_capture

NS = 1_000_000_000


def tail(path):
    """Ignore a partial final write. Bound disk work during screen transitions."""
    with path.open('rb') as src:
        src.seek(max(0, src.seek(0, 2) - 16384))
        lines = src.read().split(b'\n')
    for line in reversed(lines[:-1]):
        try:
            yield json.loads(line)
        except ValueError:
            continue


def live_imu(row):
    frame = ering_protocol.decode_frame(bytes.fromhex(row['raw_hex']))
    return frame['type'] == 0x11 and frame['flags'] == 0


def live_pressure(row):
    if row.get('register') != 9 or 'error' in row:
        return False
    raw = bytes.fromhex(row['response_hex'])
    bank = pressure_capture.AD_FIVE if len(raw) == 15 else pressure_capture.AD
    if row.get('request_hex') != pressure_capture.request(raw[0], bank).hex():
        return False
    pressure_capture.decode(raw, raw[0], bank[1])
    return True


class Watch:
    def __init__(self, episode, minimum=120):
        self.ep = Path(episode)
        run = json.loads((self.ep/'dual_run/request.json').read_text(encoding='utf8'))
        if run['clock'] != time.get_clock_info('perf_counter').implementation:
            raise ValueError('Different acquisition clock')
        self.start = run['origin']['host_monotonic_ns']
        # Deliberately exclude startup allowance. P001 must cover this same window.
        self.deadline = self.start + round(NS * run['requested_seconds'])
        self.minimum = minimum
        self.latched = False
        self.started = None
        self.alarm = None
        self.latest = {}

    def stale(self, now):
        arm = list((self.ep/'captures/dual01/source').glob('*/receive_chunks.jsonl'))
        ring = self.ep/'ring_captures/dual01'
        force = self.ep/'pressure_captures/P001'
        feeds = [
            ('臂环', arm[0] if len(arm) == 1 else None,
             'host_receive_monotonic_ns', lambda r: r['bytes'] > 0),
            ('戒指', ring/'raw_frames.jsonl', 'host_monotonic_ns', live_imu),
            ('压力', force/'transactions.jsonl', 'host_monotonic_ns', live_pressure)]
        missing = []
        for name, path, key, valid in feeds:
            try:
                item = next(row for row in tail(path)
                            if row[key] <= now and valid(row)) if path else None
                last = item[key] if item else None
                if last is not None and last >= self.start:
                    self.latest[name] = (last, item)
                if last is not None and self.start <= last <= now and now-last < 2*NS:
                    continue
            except (OSError, KeyError, ValueError, IndexError, StopIteration, TypeError):
                pass
            missing.append(name)
        if self.started is not None:
            try:
                for e in tail(ring/'events.jsonl'):
                    if (e.get('host_monotonic_ns', 0) >= self.started and e.get('kind')
                            in ('device_gap', 'imu_boundary', 'link_failure', 'window_closed')):
                        missing.append('戒指中断')
                        break
            except OSError:
                missing.append('戒指日志')
        return missing

    def check(self, now, trigger=False):
        remaining = (self.deadline-now)//NS
        missing = self.stale(now)
        if self.started is not None and not self.latched and (missing or remaining <= 0):
            self.latched = True
            self.alarm = {'host_monotonic_ns': now, 'missing': missing,
                          'remaining_s': remaining, 'repeat_required': True}
        if self.latched:
            reason = '、'.join(self.alarm['missing']) or '窗口到期'
            return False, '本轮需重测。请补拍尾标后停录  ' + reason
        if self.started is None:
            if remaining < self.minimum:
                return False, '剩余时间不足，请退出并新建试次'
            if missing:
                return False, '等待数据  ' + '、'.join(missing)
            if trigger:
                self.started = now
        return True, f'三路近期有接收  ·  保守剩余 {remaining} 秒'

"""Interactive local launcher; explicit choices, engineering capture only."""
import asyncio
from datetime import datetime
import sys
from pathlib import Path
import dual_capture
import ering_capture


def ask(label, default=''):
    value = input(f'{label}' + (f' [{default}]' if default else '') + ': ').strip()
    return value or default


def choose(label, values):
    if not values:
        raise RuntimeError(label + '：没有找到设备，请连接后重试。')
    print(label)
    for i, (text, _) in enumerate(values, 1):
        print(f'  {i}. {text}')
    while True:
        value = ask('输入序号')
        if value.isdigit() and 1 <= int(value) <= len(values):
            return values[int(value) - 1][1]
        print('请输入列表中的序号。')


def wear_options(mount):
    if mount != 'worn':
        return []
    hand = choose('戒指戴在哪只手', [('左手', 'left'), ('右手', 'right'), ('未确认', 'unknown')])
    finger = choose('戒指佩戴手指', [('拇指', 'thumb'), ('食指', 'index'), ('中指', 'middle'),
                                  ('无名指', 'ring'), ('小指', 'little'), ('未确认', 'unknown')])
    fit = choose('戒指贴合情况', [('稳固', 'stable'), ('偏松或易滑动', 'loose'), ('未确认', 'unknown')])
    if fit == 'loose':
        print('请先调整松紧。采集中若发生滑移，请结束本次记录，重戴后新建会话。')
    note = ask('戒指朝向备注，可直接回车跳过，无需测角度')
    return ['--ring-hand', hand, '--ring-finger', finger, '--ring-fit', fit,
            '--ring-orientation=' + note]


def main():
    from serial.tools import list_ports
    print('臂环 + 戒指工程采集\n请让厂商软件断开设备。臂环开机后不双击，优先采 HEX。兼容八列文本。')
    print('按电脑接收时间整理两路数据；尚未验证设备采样同步精度。\n')
    port = choose('选择臂环接收器（通常为 USB-SERIAL CH340）',
                  [(f'{p.device}: {p.description}', p.device) for p in list_ports.comports()])
    print('正在搜索戒指……')
    found = asyncio.run(ering_capture.scan(5))
    choices = [(f"{d['name']} ({d['address']})", d['address']) for d in found['devices']]
    if sys.platform == 'win32':
        choices.append(('未发现目标广播，手动输入已配对戒指的蓝牙地址', None))
    address = choose('选择戒指', choices)
    if address is None:
        import re
        address = ask('已配对戒指地址（六组十六进制数，冒号分隔）').upper()
        if not re.fullmatch(r'(?:[A-F0-9]{2}:){5}[A-F0-9]{2}', address):
            raise ValueError('戒指地址格式错误')
    subject = ask('被试编号，仅英文、数字或下划线', 'DEVICECHECK')
    session = ask('会话编号（重戴、换指或跨时段请新建会话）', datetime.now().strftime('%Y%m%d_%H%M%S'))
    trial = ask('试次编号', 'T001')
    task = ask('任务描述', '双设备工程检查')
    seconds = ask('戒指目标记录秒数，臂环另外预留30秒', '30')
    mount = choose('戒指当前安装状态', [('裸板', 'bare_board'), ('已佩戴', 'worn'), ('未确认', 'unknown')])
    wear = wear_options(mount)
    power = choose('戒指供电', [('连线供电', 'tethered'), ('电池', 'battery'), ('未确认', 'unknown')])
    side = choose('臂环佩戴侧', [('左前臂', 'left'), ('右前臂', 'right'), ('未佩戴或未确认', 'unknown')])
    scope = ask('已获同意的数据使用范围（元数据记录）', '项目工程采集与分析')
    if mount == 'worn':
        print('无需轴向标定。开始记录后先自然静止 3–5 秒，再做任务。原始六轴按戒指坐标保存。', flush=True)
    code = dual_capture.main(['record', '--subject', subject, '--session', session, '--trial', trial,
        '--task', task, '--seconds', seconds, '--port', port, '--address', address,
        '--ring-mount', mount, '--ring-power', power, '--wear-side', side, '--consent-scope', scope, *wear])
    print('\n' + ('双路工程检查通过。' if code == 0 else '本次未通过工程检查；请查看试次内日志与报告。'))
    print('同步精度仍未验证。原始记录不会被覆盖。')
    return code


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (Exception, KeyboardInterrupt) as exc:
        print(f'已停止：{type(exc).__name__}: {exc}', file=sys.stderr)
        raise SystemExit(1)

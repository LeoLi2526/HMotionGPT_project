# CMCU-05B 指尖力采集准备

适用于 N1 / R001。已对照[手册与示例](../knowledge_base/devices/pressure_2026-12-15.md)完成离线核对，并通过[桌面实机收数](../knowledge_base/devices/tabletop_2026-12-16.md)。程序可独立写入既有试次，尚未接入双路向导自动启动。五片有响应，逐指对应与定量力待验证。

## 现场首次验证

1. 先确认实物为 CMCU-05B 或兼容版本。请用采集板进入“数据查看”或“曲线查看”，保持在此界面。官方调试软件与采集程序只开一路。若先用官方软件，手册建议退出后拔插一次 USB 再接第三方程序。
2. 在项目根目录用下方第一条命令查看端口。通过拔插核对力采集板独有的端口和 VID:PID。只在已确认设备时填写，避免误用臂环接收器。USB 标识相同的同类设备还需逐一确认。
3. 已有试次时直接使用它的目录。独立工程检查可以按以下示例新建试次。所有编号均须唯一，按实际情况填写。站号默认 1，可用 `--address` 明确指定，不扫描其他站号。

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -m serial.tools.list_ports -v
$port = Read-Host '已确认的力采集板端口'
$usb = Read-Host '力采集板 VID:PID，如四位十六进制数加冒号再加四位十六进制数'
$session = Get-Date -Format 'yyyyMMdd_HHmmss'
& $python scripts/experiment_session.py create --subject DEVICECHECK --session $session --trial T001 --task pressure_bench --wear-side unknown --consent-scope '台架工程检查'
if ($LASTEXITCODE -ne 0) { throw '试次创建失败' }
$episode = "data/episodes/DEVICECHECK/$session/T001"
& $python scripts/pressure_capture.py --episode $episode --capture-id P001 --port $port --usb-id $usb --seconds 5 --poll-hz 10
& $python scripts/experiment_session.py status --episode $episode
```

4. 核对 `settings.enabled_channels`、`rate_code` 和 `configured_hz`。低速收数正常后再单独用新编号做 200 次/秒的主机轮询测试。程序只发功能码 03，不修改板上采集档位、时间或标定。若返回异常、超时、校验失败，保留失败记录并停止。先核对屏幕、站号、型号及串口占用。若连续读取配置不兼容，先对照官方软件收发日志，勿盲发写入命令。

```powershell
& $python scripts/pressure_capture.py --episode $episode --capture-id P002 --port $port --usb-id $usb --seconds 30 --poll-hz 200
```

5. 做一次空载及逐片按压试验，记录片号、接线、手指和贴片位置。未接通道和未启用通道不得作为有效力信号。未逐片验证时不换算牛顿。

## 保存和核对

在试次的 `pressure_captures/<capture-id>/` 下只新建文件。重试请换编号。

| 文件 | 用途 |
| --- | --- |
| `transactions.jsonl` | 每次请求与答帧的十六进制字节、发起时间、收完时间、UTC 及失败原因。编号 0 为配置查询 |
| `ad.csv` | 启用五路时保存 CH1–5，其他配置沿用整组九路查询。保留原始无符号整数、请求及接收时间、往返时长 |
| `report.json` | 板上设置、轮询目标、有效答帧数、首尾间平均答帧率、最长间隔、跳过的轮询时隙、文件 SHA-256 和结束状态 |

核对报告中 `settings.enabled_channels` 和 `ad_register_count`。本机当前均应为 5。旧文件无后者时按 9 解析。采集程序不写配置。板载年月日时分秒可单独读出，AD 回包未带逐样本时钟。电脑时间轴使用 `host_monotonic_ns`，即采集电脑收到整帧的时刻，另存 `host_utc_ns`。轮询间隔、USB 耗时和板上更新间隔可能不同。即使每秒收到 200 帧，也可能多次读到同一次转换的结果。静止时相邻 AD 值相同不能据此判断丢包或重复采样。

运行 `status` 可离线核对哈希，重新解码每个原始答帧并比对 CSV。四模态试次须取得完整记录、至少一帧有效 AD 且板上启用至少五路，才把 `fingertip_force` 标记为已有数据。这仅表示有工程记录，逐指映射、力值精度、同步和训练准入仍需单独检验。

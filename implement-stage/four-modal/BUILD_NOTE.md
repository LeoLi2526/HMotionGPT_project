# 四模态工作台构建
| 步骤 | 必做内容 | 核验 |
|---|---|---|
| F0 | 入口与试次索引 | .venv/Scripts/python.exe scripts/four_modal.py --smoke |
| F1 | 会话、采集与停止 | .venv/Scripts/python.exe -m unittest discover -s tests -p test_four*.py |
| F2 | 导入和时间回放 | .venv/Scripts/python.exe -m unittest discover -s tests -p test_four*.py |
| F3 | 整体操作窗口、报警与标记 | .venv/Scripts/python.exe scripts/four_modal.py --smoke |
| F4 | 整体回归与历史回放 | .venv/Scripts/python.exe -m unittest discover -s tests |
## 执行记录

- F0 入口检查通过，识别 36 个本地试次，写出 data/workstation_smoke.json。
- F1 被试与设备并发协调检查首次 4 项通过。停止路径以模拟串口、BLE 和压力板检查。轮询受限，未检测到有效样本时保留失败。
- F2 真实 T005 只读回放，首帧定位 133，映射 2013 帧。隔离目录重导入实际 MP4 得到相同留出残差，改动标记后拒绝原映射。
- F3 三页面启动与回放、登记、锁定、重测和首尾事件记录通过。屏幕亮暗时序测试使用模拟回调，没有拍摄新的硬件视频。
- F4 专项 28 项与总计 207 项测试均通过，退出码为 0。两轮静态检查发现的问题见 SILENT_ASSUMPTION_SWEEP.json，第二轮后由实现方修订并做针对性回归，未取得独立审阅通过。

## 后续工作

用工作台录制完整真实试次，包括同场复测和故障恢复。没有模拟结果代替现场验收。

## 阻塞

软件启动和离线回放无已知阻塞。蓝牙稳定性、真实同步误差、压力定标待现场核对。

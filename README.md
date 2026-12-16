# 三模态 EGO 数采与机器人 VLA 训练项目

当前数采平台已扩展至前臂肌电、戒指 IMU、指尖力和 Nano 视频。Windows 入口为 [start_four_modal.cmd](start_four_modal.cmd)，见[统一工作台操作说明](docs/FOUR_MODAL_WORKSTATION.md)。

本项目研究戒指手指运动、前臂肌电臂环和第一视角视频组成的低负担人类操作数据平台，以及这些数据能否改善机器人 VLA 的真实操作学习。当前处于设备联调与试采规划阶段；尚无本项目机器人成功率结论。

- [主目标参数](./PROJECT_GOAL.yaml) · [路线图](./ROADMAP.md) · [Agent 协作规范](./AGENTS.md) · [执行规则](./OPERATIONS_POLICY.yaml)
- [当前实验方案](./refine-logs/EXPERIMENT_PLAN.md) · [执行表](./refine-logs/EXPERIMENT_TRACKER.md)
- [第一次会议纪要](./meetings/2026-11-02-kickoff/README.md) · [设备知识库](./knowledge_base/devices/README.md) · [ARIS 技能](./ARIS_SKILLS.md)
- [跨设备接力与设备接入](./docs/CROSS_DEVICE.md) · [当前交接摘要](./PROJECT_HANDOFF.md)
- [思知瑞臂环连接与原始数据采集](./docs/SICHIRAY_CAPTURE.md)
- [公开仓库范围](./PUBLIC_RELEASE.md)

方案中的采集数量、性能门槛与预算是规划值。厂商规格是实验材料；项目实测另附原始数据、配置及分析记录。公开 Git 仓库保存代码、规范和可复核索引；内部会议原件、外部论文 PDF、原始大规模数据和模型权重另存并用清单追溯。

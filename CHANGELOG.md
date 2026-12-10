# 更新日志（CHANGELOG）

## v0.1.1 (2026-12-10)

首个公开版本：将电脑操作（CUA）能力独立封装为低延迟、可离线测试的 AstrBot 插件。

### 核心能力
- **原生低延迟通道**：接入 macOS ScreenCaptureKit 常驻单帧抓屏（自动懒编译 + `screencapture` 自动回退）与 CoreGraphics `CGEvent` 原生输入；320×180 动态靶标端到端闭环实测 200ms 达标率 8/8（P50 41.9 ms）。
- **13 个原生工具与统一端口**：实现 `companion.native-provider.v1` 契约，提供 `pc_screen`、`pc_screen_send`、`pc_click`、`pc_type`、`pc_key`、`pc_plan_run`、`pc_batch`、`pc_flow`、`pc_dsh_task`、`pc_agent`、`pc_dsh_link`、`pc_doctor`、`pc_overlay_end`。
- **本地流程经验库（`pc_ops.db`）**：基于纯标准库 SQLite + FTS 实现应用/细分流程经验记忆、跨应用防误迁移与 `off_target` 过滤。
- **四层安全守卫与脱敏**：私聊/管理员门禁、AX `ref` 代际校验、L3 高危操作硬阻断、`pc_screen_send` 独立二次确认与 DSH 沙箱工作空间隔离。
- **管理面板与用量透明**：内置原生 JS 面板，支持审计日志、整轮宿主 Token 用量明细、截图列表及分级配置管理。
- **可复现基准与测试**：内置 `scripts/bench_dynamic_roi.py`、`scripts/bench_experience_transfer.py` 及 737 项离线单元测试。

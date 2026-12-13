# 更新日志（CHANGELOG）

## v0.1.2 (2026-12-14)

### 能力增强
- **SCK 窗口级抓屏**：`pc_core/sck_helper.swift` 与 `pc_core/sck_capture.py` 新增 `SCWindow` 窗口级抓屏（`capture_window`），`pc_cua.capture(..., window_id=...)` 可直接抓取后台或被遮挡窗口，失败自动回退原有路径。
- **AX 增量 Diff 与后台无打扰原语**：`pc_core/pc_ax.py` 新增 `diff_elements` / `snapshot_diff` 增量对比及后台 `invoke` / `set_value`。
- **原生键鼠原语补齐**：`pc_core/pc_native.py` 扩展 `cg_click(..., hold_ms)`，新增 `cg_scroll`、`cg_drag`、`cg_key_event`（down/up 分离）与 `release_held_keys`（`atexit` 防卡键）。
- **锁屏与用户活跃防撞**：`pc_core/pc_native.py` 新增 `session_locked`、`user_idle_seconds` 与 `wait_user_quiet` 守卫。
- **移动端陪伴联动与意图修复**：同步 `pc_plugin/cep_screen_bridge.py` 屏幕桥接；新增 CEP v2 Action `pc_companion/dispatch_task` 支持手机端「与你」直接下发电脑操作指令并回传实时画面，同时复用与 QQ 侧共享的 `flow_kb` / `flow_run` 经验库（如打开微信后自动执行「进入微信」等流程），并在 `main.py` 热重载时强制 `importlib.reload` 子模块避免缓存；新增 AX 按钮定位点击（自动点进微信等应用主界面）、宿主 LLM 人格自然口语回复（去机械模板）以及 `latest_frame` 强制实时重截屏刷新；在 `pc_plugin/capability_hint.py` 补充 `dsh` / `DSH` / `链接` 意图关键词，修复调起 DSH 链接被误判为闲聊的问题。
- **测试覆盖**：新增 `tests/test_cua_enhancements.py` 与 `tests/test_cep_screen_bridge.py`，全套离线单测提升至 **747 passed**。

## v0.1.1 (2026-12-10)

首个公开版本：将电脑操作（CUA）能力独立封装为低延迟、可离线测试的 AstrBot 插件。

### 核心能力
- **原生低延迟通道**：接入 macOS ScreenCaptureKit 常驻单帧抓屏（自动懒编译 + `screencapture` 自动回退）与 CoreGraphics `CGEvent` 原生输入；320×180 动态靶标端到端闭环实测 200ms 达标率 8/8（P50 41.9 ms）。
- **13 个原生工具与统一端口**：实现 `companion.native-provider.v1` 契约，提供 `pc_screen`、`pc_screen_send`、`pc_click`、`pc_type`、`pc_key`、`pc_plan_run`、`pc_batch`、`pc_flow`、`pc_dsh_task`、`pc_agent`、`pc_dsh_link`、`pc_doctor`、`pc_overlay_end`。
- **本地流程经验库（`pc_ops.db`）**：基于纯标准库 SQLite + FTS 实现应用/细分流程经验记忆、跨应用防误迁移与 `off_target` 过滤。
- **四层安全守卫与脱敏**：私聊/管理员门禁、AX `ref` 代际校验、L3 高危操作硬阻断、`pc_screen_send` 独立二次确认与 DSH 沙箱工作空间隔离。
- **管理面板与用量透明**：内置原生 JS 面板，支持审计日志、整轮宿主 Token 用量明细、截图列表及分级配置管理。
- **可复现基准与测试**：内置 `scripts/bench_dynamic_roi.py`、`scripts/bench_experience_transfer.py` 及 737 项离线单元测试。

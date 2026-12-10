# 架构与安全设计（ARCHITECTURE）

## 1. 分层与目录职责

| 路径 | 职责 | 依赖约束 |
| --- | --- | --- |
| `main.py` | AstrBot 插件唯一入口：Star 注册、宿主符号注入、面板路由注册与生命周期清理 | 唯一允许 `import astrbot` 的宿主边界 |
| `port.py` | `companion.native-provider.v1` 原生工具端口：闭合 JSON Schema 声明、参数签名过滤、回执契约规范化 | 仅依赖 `pc_core` / `pc_plugin` |
| `pc_core/` | 纯桌面操控与安全内核：ScreenCaptureKit 截屏（`sck_capture.py` / `sck_helper.swift`）、CoreGraphics 注入（`pc_native.py`）、AX 无障碍树（`pc_ax.py`）、CUA 兜底与几何计算（`pc_cua.py`）、四门闸与硬拒绝（`task_auth.py` / `decision_gate.py`）、DSH 子进程沙箱（`dsh_task.py`） | 纯标准库 + 可选 `Pillow`，**零 AstrBot 依赖** |
| `pc_plugin/` | 业务与调度层：13 个工具实现（`pc_main.py`）、按需提示与工具集裁剪（`capability_hint.py`）、本地流程经验库（`flow_kb.py` / `ops_store.py`）、五段延迟计量（`latency.py`）、Web 面板 API（`panel_api.py` / `panel_config_api.py`）、只读桌面叠加层（`overlay_daemon.py` / `viewport_overlay.py`） | 通过 `host_shim.py` 接收宿主注入，不直接耦合宿主内部模块 |
| `views/panel/` | AstrBot 原生管理面板前端（`index.html` + `app.js`） | 纯原生 HTML/JS，无外部构建链与 CDN |
| `scripts/` | 可复现离线与本地基准脚本（动态 ROI 端到端回执、经验迁移检索） | 诊断专用，不影响运行时 |
| `tests/` | 全套离线单元测试与契约回归（737 tests） | 无外部网络与真实宿主进程依赖 |

---

## 2. 核心工作流

### 2.1 低延迟感知与动作闭环
1. **优先语义定位**：`pc_screen(action="elements")` 读取前台窗口 AX 控件树并生成带窗口指纹的 `@ref` 句柄，返回精简交互元素以降低视觉 Token 消耗。
2. **ScreenCaptureKit 常驻抓屏**：`pc_cua.capture()` 在 macOS 14+ 首次调用时懒编译 `pc_core/sck_helper.swift` 到 `~/.cache/pc_companion/sck_helper`，通过常驻 stdin/stdout 管道执行单帧抓图；若不可用、禁用（`PC_DISABLE_SCK=1`）或失败，则自动回退到后台 QoS 包裹的 `/usr/sbin/screencapture`。
3. **坐标与输入校验**：`pc_click` 优先解析 `@ref` 并核验窗口焦点与代际；使用屏幕坐标时支持逻辑坐标与截图读数（`assume_pixel_coords=true`）按实测 `scale` 换算，经 CoreGraphics `CGEvent` 注入。

### 2.2 经验沉淀与防误迁移（`pc_ops.db`）
- 成功动作序列写入本地 SQLite 经验表（`pc_flow:<App>` 与 `pc_flow:<App>/<流程名>`）。
- 召回采用三态否定判定与同应用受限改写，阻断跨应用错误迁移（如在浏览器场景中不会错误召回微信操作步骤），并支持将失败路径标记为 `off_target` 予以过滤。

### 2.3 安全护栏（Fail-Closed）
1. **入口身份门禁**：群聊默认关闭（`safety.allow_group = false`）；仅放行私聊与已配置管理员。
2. **L3 确定性硬阻断**：`pc_core/task_auth.py` 内置不可逆删除、磁盘格式化、系统重启/关机、密钥外泄等正则规则，命中即拒，不受连续执行开关豁免。
3. **高危工具二次确认**：`pc_screen_send` 独立校验权限与动作级确认，防止误将屏幕隐私图片外发。
4. **DSH 工作空间隔离**：`pc_dsh_task` 强制校验工作空间为绝对路径且已存在的目录，默认启用 `workspace-write` 受限模式，默认屏蔽联网工具，联网需用户显式确认。
5. **按需工具暴露与 Token 透明**：闲聊请求自动隐藏 `pc_*` 工具定义；面板审计页读取整轮真实请求用量，不向单次动作伪造分摊 Token。

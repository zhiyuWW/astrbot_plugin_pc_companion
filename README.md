# 我来帮你实现AGI · AstrBot 电脑伙伴插件

<div align="center">
  <p><strong><code>astrbot_plugin_pc_companion</code> · 让你的 AI 真正长出“眼睛和双手”——低延迟看屏、原生键鼠操控、可复用流程记忆与四层安全护栏</strong></p>
  <p>AstrBot ≥ 4.29.0 · macOS (推荐 14+) · Python 3.10+ · v0.1.2 · MIT</p>
</div>

**在微信 / QQ 私聊里直接指挥你的 Mac 干活。**
不用每次截图盲猜坐标，也不用担心 AI 乱点危险命令——`astrbot_plugin_pc_companion` 把 **macOS 原生抓屏（ScreenCaptureKit）**、**无障碍控件树（AX `ref`）**、**CoreGraphics 键鼠注入** 与 **本地操作经验库（`pc_ops.db`）** 打包成一套即装即用的独立 AstrBot 插件。

> **一眼看懂它有什么不同**：
> - **快到能跟上动态画面**：优先走常驻 ScreenCaptureKit 单帧抓屏 + 原生 `CGEvent` 注入；实测 320×180 动态靶标端到端闭环 **200ms 达标率 8/8（100%），P50 仅 41.9 ms**。
> - **点控件先认 `ref` 再兜底坐标**：先读系统无障碍控件树并绑定代际快照，窗口一变立即拒绝过期点击，避免“切窗瞬间点偏”。
> - **越用越稳的本地操作记忆**：走通的步骤自动沉淀到本机 `pc_ops.db`（0.3–3 ms 毫秒级召回），同应用改写也能命中，自动屏蔽无效经验与跨应用误迁移。
> - **默认安全、高危硬拦**：群聊默认关闭；只放行私聊与管理员；高危命令（`rm -rf`、格式化等）确定性硬拒；外发截图独立二次确认。
> - **省 Token 的按需工具表**：闲聊轮次自动隐藏电脑操作工具，不占上下文；多步操作支持 `pc_plan_run` / `pc_batch` 连续批处理、每步自验、失败即停。

---

## 它解决了什么痛点？

| 常见 CUA 插件的烦恼 | 传统做法怎么凑合 | 本插件怎么做 |
| --- | --- | --- |
| 每次截全屏再调 `screencapture` 子进程，动辄几百毫秒，动态画面根本点不中 | 盲目提高采样频率或硬等固定延时 | 内置 **ScreenCaptureKit 常驻助手**（首次自动编译，失败自动回退 `screencapture`），抓帧 + 点击端到端 **P50 41.9 ms** |
| 模型只能靠截图猜 `(x, y)`，窗口微调或缩放就点偏 | 让模型反复看图重试，狂烧视觉 Token | **先读 AX 控件树拿 `@ref` 语义句柄**，带窗口指纹与代际校验；支持快捷键优先（`pc_key`），必须点坐标时才看图 |
| 每次打开同一个软件都要从零试错 | 把教程全写进系统提示词 | **本地 `pc_ops.db` 经验库**：自动记录走通的步骤与失败反例，毫秒级精准召回，且隔离跨应用误迁移 |
| 担心 AI 一激动误删文件或把屏幕隐私发到群里 | 只能手动关闭全部控制开关 | **四门闸守卫 + L3 硬阻断清单 + 私聊/管理员白名单**；`pc_screen_send` 独立授权二次确认；群聊默认关闭 |
| 执行电脑任务时不知道它到底在干嘛、有没有卡死 | 翻后台终端日志 | 桌面**只读透明呼吸边框叠加层**（截图不可见、点击穿透、无操作自动收起）+ **内置深色 Web 控制台**看审计与 Token 用量 |

---

## 核心亮点

### 1. 原生级低延迟通道（ScreenCaptureKit + CoreGraphics）
- **窗口级/区域抓屏**：macOS 14+ 自动懒编译启用 [sck_helper.swift](pc_core/sck_helper.swift)，常驻管道支持全屏、区域及 **`SCWindow` 窗口级抓屏**（后台或被遮挡窗口也能精准截出干净画面）；非 macOS、无权限或异常时无缝回退 `/usr/sbin/screencapture`。
- **完整键鼠原语**：`CGEvent` 原生直注（[pc_native.py](pc_core/pc_native.py)），覆盖单/双/右击与长按（`hold_ms`）、滚轮（`cg_scroll`）、拖拽（`cg_drag`）、按键按下/释放分离（`cg_key_event` + 进程退出自动防卡键），以及中文剪贴板安全粘贴。
- **后台无打扰与 AX 增量 Diff**：[pc_ax.py](pc_core/pc_ax.py) 支持按应用缓存上一帧控件树并输出增量 diff（`added/changed/removed/unchanged`），并提供后台 AX `invoke` / `set_value` 原语，减少焦点抢占与 Token 消耗。
- **锁屏与用户活跃防撞**：内置 `session_locked()` 锁屏检测与 `wait_user_quiet()` 用户键鼠活跃静默守卫，锁屏或用户正在操作时自动避让，避免误触与抢键鼠。
- **后台 QoS 隔离**：截图与控件树解析走低优先级 QoS，不抢前台应用响应。

### 2. 「先读树、再批处理、带自验」的省 Token 闭环
- **按需工具暴露**：自动识别闲聊与操控意图，闲聊时不注入 13 个桌面工具 schema，显著节省上下文 Token。
- **多步批处理（`pc_plan_run` / `pc_batch`）**：模型可一次提交最多 8–12 步连续操作（点击/输入/按键/等待），每步自动校验结果，失败即停并附带窗口差异回执。
- **独立 CUA 模型路由**：支持单独配置 `model.provider_id` / `model.model_name` / `model.temperature`，让电脑操控走更快的视觉/推理模型，不干扰主对话人格模型。

### 3. 本地流程经验库（`pc_ops.db`）
- 纯标准库 SQLite + FTS 实现（[ops_store.py](pc_plugin/ops_store.py)、[flow_kb.py](pc_plugin/flow_kb.py)），**零外部向量库依赖**。
- 按 `pc_flow:<App>` 与 `pc_flow:<App>/<流程名>` 组织经验卡片，支持同应用有限改写匹配、三态否定过滤（防止“不要导出”被 FTS 误召回）及无效路线自动退役。

### 4. 安全与权限边界（Fail-Closed 设计）
- **访问控制**：默认只响应私聊；未设置管理员时仅限受信任会话；群聊默认关闭（`safety.allow_group = false`）。
- **防误操作**：L3 硬阻断正则清单覆盖不可逆删除（`rm -rf`）、磁盘抹除、系统电源/关机、凭据外泄等危险指令，**即使开启连续执行也永不放行**。
- **凭证脱敏**：日志与回执自动脱敏路径、口令与 API Key；内部记忆或面板密钥不进公开日志。

### 5. 自带 Web 管理面板（无需额外前端构建）
打开 AstrBot 管理后台 → 本插件详情页 → **「电脑助手」** 标签页，即可：
- 查看工具调用审计记录、允许/拦截状态、**整轮宿主 Token 用量明细**（不分摊单动作，真实可信）与截图记录；
- 可视化分组编辑全部配置项（支持折叠高级选项与密钥脱敏回显）。

---

## 三分钟快速上手

### 环境要求

| 依赖项 | 要求 | 说明 |
| --- | --- | --- |
| **操作系统** | macOS 14+（推荐） | 支持 ScreenCaptureKit 原生抓屏；低版本自动回退 `screencapture` |
| **AstrBot** | `>= 4.29.0` | 插件宿主环境 |
| **Python** | `>= 3.10` | 仅需标准库 + `Pillow >= 9.0` |
| **Xcode Command Line Tools** | 推荐安装 | 用于首次自动编译 ScreenCaptureKit helper（执行 `xcode-select --install`） |

### 第 1 步：安装插件

**方式 A：命令行克隆（推荐，方便更新）**

```bash
cd <你的 AstrBot 安装目录>/data/plugins
git clone https://github.com/zhiyuWW/astrbot_plugin_pc_companion.git
pip install -r astrbot_plugin_pc_companion/requirements.txt
```

**方式 B：ZIP 安装**
1. 在 GitHub Releases 下载最新源码压缩包；
2. 进入 AstrBot 仪表盘 → **插件** → **安装插件** → 上传并启用。

> **成功判据**：重启或重载 AstrBot 后，插件列表显示 **「我来帮你实现AGI」**，详情页出现 **「电脑助手」** 面板标签。

### 第 2 步：授予 macOS 系统权限（必做）

为了让插件正常看屏与操作键鼠，请前往 **系统设置 → 隐私与安全性**，为启动 AstrBot 的应用（AstrBot 客户端或终端）勾选以下两项权限：
1. **屏幕与系统音频录制**（Screen Recording）——用于看屏与截图；
2. **辅助功能**（Accessibility）——用于读取界面控件树、发送点击与按键。

改完权限后，建议重启一次 AstrBot 使其生效。

### 第 3 步：配置安全管理员并自检

1. 进入插件配置 → **权限、身份与反馈（`safety`）** → 在 `admin_qq_ids` 中填入你的用户 ID（多个用逗号分隔）；
2. 在私聊中发送一句话测试：
   - *“帮我跑一下电脑自检”*（触发 `pc_doctor`，确认屏幕录制、辅助功能与原生键鼠通道均正常）；
   - *“看看现在屏幕上打开了什么窗口”*（触发 `pc_screen`，只读控件树并返回结果）。

> **成功判据**：`pc_doctor` 返回各项均为正常，且桌面边缘出现轻微呼吸提示框并在结束后自动收起。

---

## 内置 13 个原生工具一览

本插件同时注册了原生工具端口（`companion.native-provider.v1`）供宿主与陪伴体调度：

| 分类 | 工具名 | 能力说明 |
| --- | --- | --- |
| **视觉与感知** | `pc_screen` | 读取前台应用 AX 控件树（`elements`，带 `@ref`，首选）或截取屏幕/指定区域（`look`） |
| **外发截图** | `pc_screen_send` | 截屏并发送给用户（含高危外发二次确认门禁） |
| **精准操控** | `pc_click` | 鼠标点击（优先按控件 `ref` 定位，支持单/双/右击与逻辑/像素坐标转换） |
| | `pc_type` | 输入文本（原生支持中文剪贴板安全粘贴并回读校验） |
| | `pc_key` | 快捷键与组合键（支持 `cmd/ctrl/opt/shift` + 字母/功能键/方向键） |
| **连续批处理** | `pc_plan_run` | 多步智能批处理（最多 8 步，每步自验，失败即停） |
| | `pc_batch` | 确定性动作序列回放（最多 12 步） |
| **经验记忆** | `pc_flow` | 读/跑/补注本地操作经验流程（支持 `dry_run` 预解析） |
| **任务委托（可选）** | `pc_dsh_task` | 将写代码、批量改文件等重活委托给本机 DeepSeek Harness 沙箱子进程（默认受限且禁联网） |
| | `pc_agent` | 派发或查询后台 DSH 代理状态 |
| | `pc_dsh_link` | 生成一次性安全的远程访问链接（默认禁用公网外泄，支持外部隧道基址） |
| **诊断与提示** | `pc_doctor` | 排查看屏、原生注入、系统概况（`cua` / `native` / `sysinfo`） |
| | `pc_overlay_end` | 手动收起桌面「正在操作电脑」状态提示框 |

---

## 进阶能力（全部默认按需或关闭，开箱零负担）

- **连接记忆插件**：如果你同时安装了配套记忆插件，可在配置「记忆联动（`memory`）」中开启本机回环联动，只在任务级里程碑写入 ≤120 字短摘要，不污染操作流水。详细步骤见 [docs/memory-linkage.md](docs/memory-linkage.md)。
- **委托本机 DeepSeek Harness (DSH)**：开启 `advanced.dsh.enabled` 并配置 `advanced.dsh.workspace_dir`（默认 `~/Documents/AstrBot工作区`）后，写代码/跑脚本类重活会自动收拢在受限工作空间（`workspace-write`）内执行；联网需用户明确口头授权。
- **自定义 CUA 独立模型**：在 `model` 分组中填入服务提供商 ID 与模型名即可让看屏决策使用专用快模型，留空则自动沿用宿主当前模型。

---

## 验证与可复现基准

本仓库内置完整离线单元测试与 macOS 本地可复现动态基准脚本：

```bash
# 1. 运行全套离线单元测试（747 passed）
python3 -m pytest -q

# 2. 运行本地经验召回与跨应用防迁移基准（纯临时 SQLite，无网络/无模型调用）
python3 -m scripts.bench_experience_transfer

# 3. 运行 macOS 独立靶窗动态目标端到端基准（测抓屏→识别→CGEvent 真实点击回执）
python3 -m scripts.bench_dynamic_roi --fixture-click
```

**当前基准实测参考（macOS arm64，320×180 动态靶窗）**：
- **移动目标 200ms 达标率**：`8/8 (100%)`，端到端真实回执 **P50 = 41.9 ms**（空白背景误触 **0/8**）；
- **经验迁移检索延迟**：冷库 `2.95 ms`，同应用重复/改写召回 `0.29–0.50 ms`，跨应用与否定句 `0/2` 误命中。

---

## 文档与目录

- [架构与安全设计（ARCHITECTURE.md）](docs/ARCHITECTURE.md) —— 目录职责、分层边界、13 工具契约与四门闸守卫详解
- [记忆插件联动配置指南（memory-linkage.md）](docs/memory-linkage.md) —— 外部记忆读写判据、幂等键与接口配置
- [更新日志（CHANGELOG.md）](CHANGELOG.md) —— 版本变更记录
- [开源许可（LICENSE）](LICENSE) —— MIT License

"""陪伴 native port（P4b：12 个 CUA/陪伴工具全量挂载；CUA 知识库子系统已删除）。

契约真源（只用只读方式核对，未改陪伴任何源码）：
- manifest 解析：companion_v2/capabilities/native.py:55-86（SCHEMA、闭合键集合、action 唯一、
  capability/source_owner 必须在 package 里、side_effect 不得是 message_delivery）。
- 请求：companion_v2/capabilities/native.py:137-143：
  * `origin_key` = `invocation.context.key`；`TaskContext.key` 是 actor/role/audience 的
    sha256 摘要（companion_v2/execution/models.py:112-120）——**不是** AstrBot 的 unified_msg_origin；
  * `context` = `asdict(TaskContext)`，只有 actor / role_binding / audience 三块
    （companion_v2/execution/models.py:100-104），**不携带 umo**。
- umo 还原依据（不是猜）：adapters/astrbot/native.py:668-669 定义
  `_umo(platform_id, session_id) = f"{platform_id}:FriendMessage:{session_id}"`；
  :957-961 `_verified_persona_umo` 用 `scope.platform`/`scope.session_id` 还原；
  :1011 用 `event.unified_msg_origin != self._umo(platform_id, session_id)` 校验；
  :1084 `ScopeRef(installation_id, platform_id, PRIVATE, sender, bot_id, login, cid, session_id)`。
  ⇒ 私聊 scope 里 platform + session_id 齐备时可以精确还原 umo（见 host_shim.umo_from_context）。
  拿不到时一律不发消息、只记日志（绝不伪造 umo）。
- 回执：companion_v2/capabilities/native.py:146-176。
  * `failed` 要求 result=null 且 receipt_ref 非空 ⇒ 失败/拒绝一律 `state=succeeded + result.ok=false`，
    失败原因才能回到模型；但 effect=committed 仍必须带非空 operation_id+receipt_ref
    （execution/models.py:348-351：committed ⇒ receipt_ref 非空且 operation_id 非空），
    否则真 parse_result 抛 ValueError("an owner receipt must support a known effect result")。
    回执 ID 与持久化见 pc_plugin/receipts.py（本插件自己的数据根 state/receipts/）。
  * `effect`：side_effect=none 时必须是 "none" 且 operation_id=None；其余 side_effect 成功时
    必须是 "committed"（native.py:155-157）。拒绝/失败/未接线分支同样按 succeeded 回执
    ⇒ effect 沿用该工具的声明值，operation_id/receipt_ref 照常非空。
- 会话硬闸：只有 `audience.scope.kind == "private"` 放行（群聊/thread/device/system 一律拒绝）。

挂载语义（RETIRED_TOOLS / RESTORE_TOOLS）：
- 源 pc_plugin/pc_main.py:958-965 的两个名单只作用于 **AstrBot 全局 LLM 工具表**
  （源实现 retire_tools / ensure_visible_tools 调 context.deactivate_llm_tool_async，:975-1031；
  本插件无这段兼容逻辑）。
- 本插件不再往全局工具表注册：@filter.llm_tool 在 pc_plugin/host_shim.py:60-83 是降级恒等装饰器，
  因此 native 通道里没有「停用 / 恢复」的对应机制 —— 源函数存在即可挂载。
  读屏三件（elements/look/send）在源插件实现层仍保留各自方法（screen_elements /
  screen_look / screen_send）：前两者由 pc_screen 的 action 分发，send 拆成独立工具
  pc_screen_send 直接分发；停用/恢复名单只作用于 AstrBot 全局工具表历史项，与 native manifest 无关。
- pc_plan_run 例外：本仓已下线快速模式，该方法由 pc_plugin 侧 advanced.plan_run_enabled
  配置门决定是否定义（默认开）。⇒ manifest 是否宣告它，取决于实例上是否真有该方法
  （main.py 注入 plan_run_enabled 回调做同口径判断），**绝不无条件宣告**。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional

from pc_plugin import memory
from pc_plugin import memory_boundary
from pc_plugin import host_shim
from pc_plugin import latency, receipts
from pc_plugin.log import get_logger

#: T2：会触发桌面叠加层的动作（与 pc_main._overlay_touch 的实际调用点一致；
#: pc_batch 整批操作期间也让提示框显示）：
#: pc_plan_run / pc_batch / pc_screen(look,elements) / pc_click / pc_type / pc_flow）。
_OVERLAY_ACTIONS = frozenset({"pc_plan_run", "pc_batch", "pc_screen", "pc_click", "pc_type", "pc_flow"})


def _overlay_begin(action: str) -> bool:
    """r74 回合级兜底：本轮首次 pc_* 才 begin；后续 pc_* 只 touch（就地更新，不重建窗口）。

    修复前（24799ef）：每次 execute 都调 overlay_daemon.begin → 每条命令都写一次
    state=active/reason=begin-renew，并在会话被中途 end 后重新 spawn helper（窗口重建
    = 用户看到的闪烁）。现在 begin 只有「本轮还没有会话」时发生一次；会话存在时
    只走 touch（overlay_daemon.renew 同款只落盘，不发重开信号）。
    本函数不改变 pc_main._overlay_touch 的行为；上层能力提示侧的 begin/end 也保持独立。
    """
    if action not in _OVERLAY_ACTIONS:
        return False
    try:
        from pc_plugin import overlay_daemon

        if overlay_daemon.round_active():
            return bool(overlay_daemon.touch(str(action)))
        return bool(overlay_daemon.begin(str(action)))
    except Exception:  # noqa: BLE001 - 叠加层失败绝不影响 pc_* 工具
        return False

log = get_logger(__name__)

SCHEMA = "companion.native-provider.v1"
PLUGIN_ID = "astrbot_plugin_pc_companion"
PROVIDER_ID = "pc_companion.native"
EXTENSION_ID = "companion.pc_companion.native"
PUBLISHER_ID = "pc-companion"
SOURCE_OWNER = "pc_companion"

#: 兼容 P1 导出（tests/test_port_contract.py 仍引用）：主工具 pc_screen 的默认值。
ACTION = "pc_screen"
CAPABILITY = "screen.read"
TIMEOUT_SECONDS = 30

PACKAGE_KEYS = frozenset({
    "extension_id", "package_id", "publisher_id", "package_version",
    "artifact_hash", "capabilities", "dataset_owners",
})
TOOL_KEYS = frozenset({
    "action", "capability", "source_owner", "description",
    "parameters", "side_effect", "timeout_seconds",
})


def _params(properties: Dict[str, Any], required=()) -> Dict[str, Any]:
    """闭合参数表（additionalProperties=false）：与 AstrBot 工具 schema 同口径。"""
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


@dataclass(frozen=True)
class ToolSpec:
    """一个 native 工具声明 + 分发目标。

    impl 是 PCControlPlugin 上的同名方法：execute() 里 `getattr(plugin, impl)(event, **arguments)`。
    """

    action: str
    capability: str
    side_effect: str
    timeout_seconds: float
    description: str
    parameters: Dict[str, Any]
    impl: str

    def declaration(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "capability": self.capability,
            "source_owner": SOURCE_OWNER,
            "description": self.description,
            "parameters": self.parameters,
            "side_effect": self.side_effect,
            "timeout_seconds": self.timeout_seconds,
        }


#: 每个 action 一份 JSON Schema；类型/默认值全部从 pc_plugin/pc_main.py 的方法签名推导，
#: 参数说明取自同名方法的 docstring（「Args:」段），不臆造参数。
#: 描述文案与参数说明共用同一份清单字节预算（上限见 tests/test_tool_spec_size.py）：
#: 只保留「做什么 / 何时用」，参数语义交给参数名与 enum 自明，不把 docstring 整段搬进 manifest。
TOOL_SPECS: Dict[str, ToolSpec] = {
    "pc_plan_run": ToolSpec(
        action="pc_plan_run",
        capability="device.control",
        side_effect="external_device",
        timeout_seconds=120,
        description="多步批处理:连续点击/输入,每步自验,失败即停",
        parameters=_params({
            "steps": {"type": "string"},
            "app": {"type": "string"},
            "max_steps": {"type": "integer", "minimum": 1, "maximum": 8, "default": 8},
            "snapshot": {"type": "string"},
        }, required=("steps",)),
        impl="pc_plan_run",
    ),
    "pc_batch": ToolSpec(
        action="pc_batch",
        capability="device.control",
        side_effect="external_device",
        timeout_seconds=120,
        description="批处理:scroll(x,y,dy)/drag(x,y,x2,y2)/hold(x,y,ms)",
        parameters=_params({
            "steps": {"type": "string"},
            "max_steps": {"type": "integer", "minimum": 1, "maximum": 12, "default": 12},
            "stop_on_error": {"type": "boolean", "default": True},
        }, required=("steps",)),
        impl="pc_batch",
    ),
    "pc_agent": ToolSpec(
        action="pc_agent",
        capability="dsh.agent",
        side_effect="external_network",
        timeout_seconds=120,
        description="写码/跑命令等多步任务交DSH后台,完成通知",
        parameters=_params({
            "action": {"type": "string", "enum": ["run", "status"], "default": "status"},
            "task": {"type": "string"},
        }),
        impl="pc_agent",
    ),
    "pc_dsh_link": ToolSpec(
        action="pc_dsh_link",
        capability="dsh.link",
        side_effect="external_network",
        timeout_seconds=120,
        description="发DSH外网一次性链接;只调一次;禁shell手拼",
        parameters=_params({}),
        impl="pc_dsh_link",
    ),
    "pc_screen": ToolSpec(
        action="pc_screen",
        capability="screen.read",
        side_effect="external_device",
        timeout_seconds=60,
        description="读屏:elements=控件树(首选,带ref);look=截图",
        parameters=_params({
            "action": {"type": "string", "enum": ["elements", "look"]},
            "app": {"type": "string"},
            "interactive_only": {"type": "boolean", "default": True},
            "since": {"type": "string"},
            "full": {"type": "boolean", "default": False},
            # root/depth/timeout 只对 action=elements 生效，region/max_width/window/scale
            # 只对 action=look 生效；跨子动作误传的键由 _filter_dispatch_arguments 丢弃并进
            # result.ignored_params（不抛 TypeError）。只给「名字无法自明」的属性写说明，
            # 其余一律省略（清单字节预算见 tests/test_tool_spec_size.py）。
            "root": {"type": "string", "description": "仅elements:该ref子树"},
            "depth": {"type": "integer", "minimum": 1, "maximum": 12, "default": 0,
                       "description": "仅elements:深度上限,0=默认"},
            "timeout": {"type": "number", "default": 0},
            "region": {"type": "string"},
            "max_width": {"type": "integer", "default": 1280},
            "window": {"type": "integer"},
            "scale": {"type": "string", "enum": ["view", "verify", "ocr"],
                     "description": "ocr=局部只读文字"},
        }, required=("action",)),
        impl="pc_screen",
    ),
    "pc_screen_send": ToolSpec(
        action="pc_screen_send",
        capability="screen.capture",
        side_effect="external_device",
        timeout_seconds=60,
        description="截图发给用户,可裁剪region",
        # 参数与源实现 pc_main.PCControlPlugin.screen_send(event, region="", note="") 一一对应：
        # 源方法不接受 full/max_width/window/scale（它们只属于 pc_screen(action=look)），
        # 若在 schema 里宣告就会被模型透传 → dispatch 绑参 TypeError → tool_failed。
        parameters=_params({
            "region": {"type": "string"},
            "note": {"type": "string"},
        }),
        impl="screen_send",
    ),
    "pc_click": ToolSpec(
        action="pc_click",
        capability="input.pointer",
        side_effect="external_device",
        timeout_seconds=30,
        description="点控件:优先ref;x,y为整屏逻辑坐标,截图读数传assume_pixel_coords;"
                   "有快捷键时优先pc_key",
        parameters=_params({
            "x": {"type": "integer"},
            "y": {"type": "integer"},
            "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
            "clicks": {"type": "integer", "minimum": 1, "default": 1},
            "assume_pixel_coords": {"type": "boolean", "default": False,
                                   "description": "x,y取自截图读数时置true"},
            "ref": {"type": "string", "description": "控件ref,优先于x,y"},
            "mood": {"type": "string"},
            "snapshot": {"type": "string"},
        }),
        impl="pc_click",
    ),
    "pc_type": ToolSpec(
        action="pc_type",
        capability="input.keyboard",
        side_effect="external_device",
        timeout_seconds=30,
        description="输入文字(支持中文),优先ref写入并回读校验",
        parameters=_params({
            "text": {"type": "string"},
            "ref": {"type": "string", "description": "目标控件ref,优先于焦点"},
            "snapshot": {"type": "string"},
        }),
        impl="pc_type",
    ),
    "pc_key": ToolSpec(
        action="pc_key",
        capability="input.keyboard",
        side_effect="external_device",
        timeout_seconds=30,
        description="按组合键:修饰键cmd/ctrl/opt/shift+字母或数字;键含enter/esc/tab/space/"
                   "delete/backspace/方向键/home/end/pageup/pagedown/f1-f12;"
                   "能用快捷键就别鼠标点菜单,如cmd+c/v/w/tab",
        parameters=_params({
            "keys": {"type": "string"},
            "snapshot": {"type": "string"},
        }),
        impl="pc_key",
    ),
    "pc_flow": ToolSpec(
        action="pc_flow",
        capability="flow.experience",
        side_effect="external_device",
        timeout_seconds=120,
        description="流程经验:open=读,run=跑(先dry_run),note=补注",
        parameters=_params({
            "action": {"type": "string", "enum": ["note", "open", "run"], "default": "open"},
            "app": {"type": "string"},
            "note": {"type": "string"},
            "flow": {"type": "string"},
            "key": {"type": "string"},
            "vars": {"type": "string"},
            "dry_run": {"type": "boolean", "default": False, "description": "run 先只解析"},
            "budget_ms": {"type": "integer", "default": 1500},
        }),
        impl="pc_flow",
    ),
    "pc_dsh_task": ToolSpec(
        action="pc_dsh_task",
        capability="dsh.task",
        side_effect="external_network",
        timeout_seconds=3600,
        description="重活交DSH子进程:写码/批改/长任务;联网须用户同意传network",
        parameters=_params({
            "task": {"type": "string"},
            "network": {"type": "boolean", "default": False},
            "timeout_sec": {"type": "integer", "default": 0},
        }, required=("task",)),
        impl="pc_dsh_task",
    ),
    "pc_doctor": ToolSpec(
        action="pc_doctor",
        capability="diagnostics.inspect",
        side_effect="external_device",
        timeout_seconds=30,
        description="自检:cua=桌面控制/native=注入/sysinfo=本机概况",
        parameters=_params({
            "kind": {"type": "string", "enum": ["cua", "native", "sysinfo"], "default": "cua"},
        }),
        impl="pc_doctor",
    ),
    "pc_overlay_end": ToolSpec(
        action="pc_overlay_end",
        capability="overlay.control",
        side_effect="local",
        timeout_seconds=10,
        description="结束整轮「正在操作电脑」提示",
        parameters=_params({}),
        impl="pc_overlay_end",
    ),
}

#: pc_screen 的子动作 → PCControlPlugin 实现方法（send 已拆成独立工具 pc_screen_send）
SCREEN_ACTIONS = {"elements": "screen_elements", "look": "screen_look"}
#: 动作级二次确认（C）：外发图片在合并前是独立工具、按工具名走 task_auth.gate_tool；
#: 拆回独立工具后继续用合并前原名过闸。
HIGH_RISK_ACTIONS = frozenset({"pc_screen_send"})


def _artifact_hash() -> str:
    """manifest.package.artifact_hash：契约只要求不透明字符串；用代码常量派生稳定值。"""
    return hashlib.sha256(("pc_companion-p4b:" + PLUGIN_ID).encode("utf-8")).hexdigest()


_SCHEMA_ALLOWED = frozenset({"type", "description", "title", "enum", "properties",
                                  "required", "additionalProperties", "items"})
_SCHEMA_TYPES = frozenset({"string", "integer", "number", "boolean", "null", "object", "array"})


def _sanitize_schema(node: Any, depth: int = 0) -> Dict[str, Any]:
    """把工具参数 schema 收敛成陪伴契约认的「闭合 JSON Schema 子集」。

    契约真源：companion_v2/conversation/external_tools.py:82-107 的 _check_schema —— 只允许
    type/description/title/enum/properties/required/additionalProperties/items 八个键，
    对象必须 additionalProperties=False 且 required ⊆ properties，数组必须有 items，深度 ≤ 8。
    源工具体系自带的 default/minimum/maximum 等键不在子集内；留一个就会让整份 manifest 在
    parse 之后的声明阶段被拒（discovery.py:100-112 的兜底标签 native_declaration_invalid），
    后果是 11 个工具一个都进不了她私聊的模型工具表。默认值改写成 description 尾注保留语义
    （真正取值仍由 _prepare_arguments 在服务端补）。
    """
    if depth > 8 or not isinstance(node, Mapping):
        return {"type": "string"}
    schema: Dict[str, Any] = {key: value for key, value in node.items()
                              if key in _SCHEMA_ALLOWED
                              and key not in ("properties", "required", "additionalProperties", "items")}
    kind = node.get("type")
    if kind not in _SCHEMA_TYPES:
        kind = "object" if isinstance(node.get("properties"), Mapping) else "string"
    schema["type"] = kind
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        schema.pop("enum")
    if "default" in node and isinstance(schema.get("description"), str):
        try:
            hint = json.dumps(node["default"], ensure_ascii=False)
        except (TypeError, ValueError):
            hint = ""
        if hint and "默认" not in schema["description"]:
            schema["description"] = schema["description"] + "（默认 " + hint + "）"
    if kind == "object":
        props = node.get("properties")
        props = dict(props) if isinstance(props, Mapping) else {}
        schema["properties"] = {str(name): _sanitize_schema(child, depth + 1)
                                for name, child in props.items()}
        schema["required"] = list(dict.fromkeys(
            name for name in (node.get("required") or [])
            if isinstance(name, str) and name in schema["properties"]))
        schema["additionalProperties"] = False
    elif kind == "array":
        schema["items"] = _sanitize_schema(node.get("items"), depth + 1)
    return schema


def _effect_for(spec: ToolSpec) -> str:
    """回执 effect：none → "none"；其余 → "committed"（native.py:155-157 的 expected 规则）。"""
    return "none" if spec.side_effect == "none" else "committed"


def _normalize_result(raw: Any) -> Dict[str, Any]:
    """把工具返回值收敛成契约要求的 plain JSON dict（源工具多数返回 json.dumps 字符串）。"""
    if isinstance(raw, Mapping):
        payload = dict(raw)
    elif isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        payload = dict(parsed) if isinstance(parsed, Mapping) else {"ok": True, "text": raw}
    elif raw is None:
        payload = {"ok": True}
    else:
        payload = {"ok": True, "text": str(raw)}
    try:
        return json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError):
        return {"ok": bool(payload.get("ok", True)), "text": str(payload)[:4000]}


def _filter_dispatch_arguments(impl: Any, arguments: Dict[str, Any]) -> tuple:
    """按目标实现方法的真实签名过滤 kwargs，返回 (可传入的 kwargs, 被丢弃的键)。

    缺陷背景：pc_screen 合并后 elements/look 共用一个闭合 schema，模型可能传另一个
    子动作专属的参数（如 action=elements 却带 region/scale）；陪伴契约的闭合
    JSON-Schema 子集（external_tools.py:82-107）不支持按 action 条件约束，直接
    **kwargs 会 TypeError→tool_failed。这里改成按 inspect.signature 丢弃目标方法
    不接受的键，并把键名写进回执 result.ignored_params（不静默丢弃、不抛错）。

    实现带 **kwargs 时它本就接受任意键（例如源 pc_key(event, keys, snapshot, **kwargs)
    兼容旧参数名 spec），此时不过滤；签名不可读（C 扩展等）也按接受全部处理。
    """
    try:
        parameters = inspect.signature(impl).parameters
    except (TypeError, ValueError):
        return dict(arguments), []
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD
           for parameter in parameters.values()):
        return dict(arguments), []
    accepted: Dict[str, Any] = {}
    for name, value in arguments.items():
        parameter = parameters.get(name)
        if parameter is not None and name != "event" and parameter.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            accepted[name] = value
    ignored = sorted(set(arguments) - set(accepted))
    return accepted, ignored


class PcCompanionPort:
    """陪伴 V2 native provider 端口：manifest() 同步、execute() 协作异步。

    plugin 是 pc_plugin.pc_main.PCControlPlugin 实例（main.py 注入）；离线/单测可为 None —— 此时
    execute 返回 ok=false（plugin_not_ready），manifest 仍可生成（除 pc_plan_run 外全部挂载）。
    plan_run_enabled 是 main.py 注入的回调（同源 pc_main._fast_should_register 的 plan_run 注册门口径），用于 pc_plan_run 挂载判断。
    """

    def __init__(self, version: str = "0.1.0", context: Any = None, *,
                 plugin: Any = None,
                 plan_run_enabled: Optional[Callable[[], bool]] = None) -> None:
        self.version = str(version or "0.1.0")
        self.context = context
        self.plugin = plugin
        self.plan_run_enabled = plan_run_enabled
        self.artifact_hash = _artifact_hash()
        self.generation = "p4b:" + self.version
        self._closed = False
        #: 记忆写入的后台任务（fire-and-forget；测试/收尾可用 drain_memory_writes 等）。
        self._memory_tasks: set = set()

    # ---- 契约：manifest -------------------------------------------------
    def _mounted(self, spec: ToolSpec) -> bool:
        """源语义挂载判定：pc_plan_run 默认注册（可关），其余函数存在即可挂载。"""
        if spec.action != "pc_plan_run":
            return True
        if self.plugin is not None:
            return callable(getattr(self.plugin, spec.impl, None))
        if callable(self.plan_run_enabled):
            try:
                return bool(self.plan_run_enabled())
            except Exception:  # noqa: BLE001 - 读配置失败按源默认「开」（A1：planner 默认可用）
                return True
        return False

    def mounted_specs(self) -> list:
        return [spec for spec in TOOL_SPECS.values() if self._mounted(spec)]

    def manifest(self) -> Dict[str, Any]:
        if self._closed:
            raise ValueError("native pc_companion provider is closed")
        specs = self.mounted_specs()
        tools = []
        for spec in specs:
            entry = spec.declaration()
            entry["parameters"] = _sanitize_schema(entry["parameters"])
            tools.append(entry)
        capabilities = sorted({spec.capability for spec in specs})
        return {
            "schema": SCHEMA,
            "plugin_id": PLUGIN_ID,
            "provider_id": PROVIDER_ID,
            "generation": self.generation,
            "package": {
                "extension_id": EXTENSION_ID,
                "package_id": PLUGIN_ID,
                "publisher_id": PUBLISHER_ID,
                "package_version": self.version,
                "artifact_hash": self.artifact_hash,
                "capabilities": capabilities,
                "dataset_owners": [SOURCE_OWNER],
            },
            "tools": tools,
        }

    def close(self) -> None:
        self._closed = True

    # ---- 契约：execute --------------------------------------------------
    async def execute(self, request: Any, *, before_dispatch: Any = None) -> Dict[str, Any]:
        """执行一次工具调用；任何异常都收敛成结构化回执，不向宿主抛出。

        唯一会抛 ValueError 的是**请求信封本身畸形**（schema/binding/参数闭合性不符）——那是宿主
        违约而非工具失败；未知 action 不抛异常，返回 succeeded+ok=false（见 _receipt 注释）。
        """
        request = self._validate(request)
        action = request["action"]
        spec = TOOL_SPECS.get(action)
        if spec is None:
            log.warning("[port] unknown action=%r", action)
            return self._receipt(request, effect="none", payload={
                "ok": False, "error": "unknown_action", "action": action,
                "msg": "本端口不提供 action=%s（可用：%s）" % (action, ", ".join(TOOL_SPECS)),
            })
        arguments = self._prepare_arguments(spec, request.get("arguments") or {})
        # 会话类型自校验（群聊/非私聊直接拒绝）——不改陪伴源码，在本端口内做硬闸门。
        denial = self._session_denial(request.get("context"), action)
        if denial is not None:
            log.info("[port] denied action=%s scope_kind=%s", action, denial.get("scope_kind"))
            return self._receipt(request, effect=_effect_for(spec), payload=denial)

        plugin = self.plugin
        if spec.action == "pc_screen":
            # action 只是分发键，不传给源实现方法
            sub = str(arguments.get("action") or "")
            impl = getattr(plugin, SCREEN_ACTIONS[sub], None) if plugin is not None else None
            arguments = {key: value for key, value in arguments.items() if key != "action"}
        else:
            impl = getattr(plugin, spec.impl, None) if plugin is not None else None
        if not callable(impl):
            if plugin is None:
                payload = {"ok": False, "error": "plugin_not_ready",
                           "msg": "PC 控制插件尚未接线（宿主离线或初始化失败），%s 暂不可用" % action}
            else:
                payload = {"ok": False, "error": "tool_unavailable",
                           "msg": "%s 在当前配置下未注册（pc_plan_run 由 advanced.plan_run_enabled 配置门控制）" % action}
            log.warning("[port] %s unavailable (plugin=%s)", action, plugin is not None)
            return self._receipt(request, effect=_effect_for(spec), payload=payload)
        # 缺陷 2：按目标方法的真实签名过滤 kwargs（pc_screen 两个子动作共享一份 schema，
        # 模型会混传另一子动作专属参数）；被丢弃的键进回执 result.ignored_params。
        arguments, ignored_params = _filter_dispatch_arguments(impl, arguments)
        event = host_shim.build_event(request.get("context") or {}, request)
        gate_error = self._action_gate(event, action)
        if gate_error:
            return self._action_denied(request, spec, action, gate_error)
        # T2：唯一分发出口兜底触达叠加层（幂等；不改各 pc_* 工具内部 _overlay_touch 行为）
        _overlay_begin(action)
        # 五段延迟度量：一次分发一个 StageTimer，pc_main 的 handler 用 latency.mark 打点。
        # 计时/落盘任何异常都在 latency 与 receipts 内部吞掉；stages 为空 ⇒ 回执行保持旧格式。
        timer = latency.StageTimer()
        with latency.using(timer):
            try:
                if callable(before_dispatch):
                    before_dispatch()
                raw = await impl(event, **arguments)
                payload = _normalize_result(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 工具失败不得升级为宿主异常
                log.exception("[port] %s failed", action)
                payload = {"ok": False, "error": "tool_failed",
                           "msg": "%s 执行异常：%s" % (action, type(exc).__name__)}
        if ignored_params:
            # 拒绝/失败回执同样要告诉模型「哪些参数没被这个子动作接受」。
            payload["ignored_params"] = ignored_params
        self._memory_after(action, payload, request)
        return self._receipt(request, effect=_effect_for(spec), payload=payload,
                             stages=timer.finish())

    # ---- P5：记忆读写边界（只有任务级里程碑才写；过程一律不写）------------
    def _memory_after(self, action: str, payload: Mapping, request: Mapping) -> None:
        """工具结果后的记忆钩子：过 memory_boundary 判据，非里程碑零网络请求。

        写判据唯一真源是 memory_boundary.judge_write：只有任务成果/重要阻塞/环境事实
        三类显式里程碑会写；点击/输入/按键/截图/流程步骤/失败重试/诊断/状态查询一律
        不写（操作经验归 pc_ops）。memory.enabled 为假、熔断期、同键重复均零开销；
        任何异常都只记 debug，不影响工具回执。
        """
        try:
            if not memory.enabled() or not memory_boundary.write_allowed():
                return
            draft = memory_boundary.judge_write(
                action, payload,
                origin_key=str(request.get("origin_key") or ""),
                umo=host_shim.umo_from_context(request.get("context")),
                arguments=request.get("arguments") or {},
            )
            if draft is None or not memory_boundary.take_write_slot(draft.dedupe_key):
                return
            task = asyncio.get_running_loop().create_task(
                asyncio.to_thread(self._memory_write, draft))
            self._memory_tasks.add(task)
            task.add_done_callback(self._memory_tasks.discard)
        except Exception:  # noqa: BLE001 - 记忆联动失败不得影响工具回执
            log.debug("[port] memory hook skipped", exc_info=True)

    @staticmethod
    def _memory_write(draft: Any) -> None:
        """后台线程执行一次写入；409 不重试不换键、429 直接丢弃、连续失败走熔断。"""
        try:
            ok = memory.remember(
                draft.content, importance=draft.importance,
                dedupe_key=draft.dedupe_key, memory_type=draft.memory_type)
            error = memory.last_error() or {}
            tripped = memory_boundary.note_memory_result(
                ok, "" if ok else str(error.get("code") or ""))
            if ok:
                log.info("[port] memory milestone kind=%s chars=%d",
                         draft.kind, len(draft.content))
            elif tripped:
                log.warning("[port] memory channel breaker tripped: %s",
                            error.get("code") or "unknown")
        except Exception:  # noqa: BLE001
            log.debug("[port] memory write failed", exc_info=True)

    async def drain_memory_writes(self, timeout: float = 5.0) -> bool:
        """等待后台记忆写入结束（测试/自检用）；超时返回 False，不影响主流程。"""
        pending = [task for task in self._memory_tasks if not task.done()]
        if not pending:
            return True
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        return True

    # ---- 校验 ------------------------------------------------------------
    def _validate(self, request: Any) -> Dict[str, Any]:
        """按 invocation_request/parse_result 的字段做闭合校验；畸形直接 ValueError。"""
        if not isinstance(request, Mapping):
            raise ValueError("native request must be a mapping")
        if request.get("schema") != SCHEMA:
            raise ValueError("native request schema mismatch")
        for key in ("invocation_id", "origin_key", "arguments_hash"):
            value = request.get(key)
            if not isinstance(value, str) or not value:
                raise ValueError("native request missing " + key)
        action = request.get("action")
        if not isinstance(action, str) or not action:
            raise ValueError("native request action missing")
        binding = request.get("binding")
        if not isinstance(binding, Mapping):
            raise ValueError("native request binding missing")
        if (binding.get("provider") != PROVIDER_ID
                or binding.get("version") != self.version
                or binding.get("generation") != self.generation):
            raise ValueError("native binding changed")
        arguments = request.get("arguments")
        if not isinstance(arguments, Mapping):
            raise ValueError("native arguments must be an object")
        return dict(request)

    def _prepare_arguments(self, spec: ToolSpec, arguments: Mapping) -> Dict[str, Any]:
        """按该工具的闭合 schema 校验参数名/必填，返回可直接 **kwargs 的 dict。"""
        allowed = set((spec.parameters.get("properties") or {}).keys())
        unknown = set(arguments) - allowed
        if unknown:
            raise ValueError("native arguments exceed the closed schema of %s: %s"
                             % (spec.action, ",".join(sorted(map(str, unknown)))))
        required = spec.parameters.get("required") or ()
        missing = [key for key in required
                   if arguments.get(key) is None or arguments.get(key) == ""]
        if missing:
            raise ValueError("native arguments missing required keys of %s: %s"
                             % (spec.action, ",".join(missing)))
        for name, child in (spec.parameters.get("properties") or {}).items():
            if "enum" in child and name in arguments and arguments[name] not in child["enum"]:
                raise ValueError("native argument %s=%r is outside the enum of %s"
                                 % (name, arguments[name], spec.action))
        return dict(arguments)

    def _session_denial(self, context: Any, action: str) -> Optional[Dict[str, Any]]:
        """群聊/非私聊拒绝；只有明确 private 才放行（fail-closed）。"""
        kind = _scope_kind(context)
        if kind == "private":
            return None
        return {
            "ok": False,
            "denied": True,
            "error": "session_not_private",
            "action": action,
            "scope_kind": kind or "unknown",
            "msg": "%s 只允许在私聊中调用；当前会话类型不是 private，已拒绝。" % action,
        }

    # ---- 动作级二次确认（C）-----------------------------------------------
    def _action_gate(self, event: Any, action: str) -> str:
        """仅高危动作（外发图片 / 写知识库）过 task_auth.gate_tool；'' = 放行。

        tool_name 用**合并前的原名**（源插件按工具名做动作级判定，合并后的 pc_screen
        落不进原表）。fail-open：导入/调用异常一律放行，与 pc_core/task_auth.py:619-636 的
        gate_tool 自身语义一致。不新增全局闸：只在这个高危 action 执行前调用。
        """
        if action not in HIGH_RISK_ACTIONS:
            return ""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        try:
            from pc_core import task_auth
            return str(task_auth.gate_tool(umo, action) or "")
        except Exception:  # noqa: BLE001 - 闸门故障不得拦住工具（fail-open）
            log.debug("[port] action gate skipped for %s", action, exc_info=True)
            return ""

    def _action_denied(self, request: Mapping, spec: ToolSpec, action: str,
                       msg: str) -> Dict[str, Any]:
        """动作级二次确认拒绝：succeeded + result.ok=false，effect 沿用该 spec 声明值。"""
        log.info("[port] action gate denied action=%s", action)
        return self._receipt(request, effect=_effect_for(spec), payload={
            "ok": False, "denied": True, "error": "action_confirm_required",
            "action": action, "msg": msg,
        })

    # ---- 回执 ------------------------------------------------------------
    def _receipt(self, request: Mapping, *, effect: str, payload: Dict[str, Any],
                 stages: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        """成功/拒绝/失败/未接线的统一回执。

        `state` 恒为 succeeded：契约规定 failed 时 result 必须为 null 且 receipt_ref 非空
        （native.py:161-166），失败原因就无法回到模型；因此工具失败/拒绝一律用
        succeeded + result.ok=false 表达「工具执行了并给出否定结论」。
        effect 由工具声明的 side_effect 决定（none→"none"；其余→"committed"）。

        **契约硬要求**（execution/models.py:348-351，真 parse_result 走这里）：
        effect=committed/not_committed 时 receipt_ref 必须非空，effect=committed 时
        operation_id 也必须非空；否则 ValueError("an owner receipt must support a known
        effect result")。⇒ 非 none 工具的每一种回执（含 ok=false 的拒绝/失败）都由
        pc_plugin/receipts.py 发一对非空 ID 并持久化；none 工具保持两个字段都是 None。
        """
        operation_id, receipt_ref = receipts.issue(
            action=request.get("action"),
            umo=host_shim.umo_from_context(request.get("context")),
            origin_key=request.get("origin_key"),
            state="succeeded",
            effect=effect,
            ok=bool(payload.get("ok")) if isinstance(payload, Mapping) else False,
            error=payload.get("error") if isinstance(payload, Mapping) else "",
            stages=stages,
        )
        return {
            "schema": SCHEMA,
            "invocation_id": request["invocation_id"],
            "origin_key": request["origin_key"],
            "arguments_hash": request["arguments_hash"],
            "binding": request["binding"],
            "state": "succeeded",
            "effect": effect,
            "operation_id": operation_id,
            "receipt_ref": receipt_ref,
            "result": payload,
            "artifacts": [],
        }


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _scope_kind(context: Any) -> str:
    """从请求上下文取会话类型（audience.scope.kind）；取不到返回 ""。"""
    try:
        if not isinstance(context, Mapping):
            return ""
        scope = None
        audience = context.get("audience")
        if isinstance(audience, Mapping):
            scope = audience.get("scope")
        if not isinstance(scope, Mapping):
            scope = context.get("scope")
        if not isinstance(scope, Mapping):
            return ""
        kind = scope.get("kind")
        return str(kind).strip() if isinstance(kind, str) else ""
    except Exception:  # noqa: BLE001 - 上下文畸形按「非私聊」处理
        return ""


__all__ = [
    "SCHEMA", "PLUGIN_ID", "PROVIDER_ID", "EXTENSION_ID", "PUBLISHER_ID",
    "SOURCE_OWNER", "CAPABILITY", "ACTION", "TIMEOUT_SECONDS", "HIGH_RISK_ACTIONS",
    "PACKAGE_KEYS", "TOOL_KEYS", "ToolSpec", "TOOL_SPECS", "PcCompanionPort",
]

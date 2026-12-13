"""astrbot_plugin_pc_companion 入口（P4b：宿主接线 + 13 个 native 工具）。
P4b 边界：
- 本文件是全仓唯一允许 import astrbot 的入口（pc_plugin/ 与 pc_core/ 保持纯 stdlib，
  host_shim 只接收注入符号；只有 port.py 与 main.py 位于宿主边界）；
- 启动顺序（重要）：先把真 AstrBot 符号 install 进 pc_plugin.host_shim，**再** import
  pc_plugin.pc_main —— 后者在 import 期就 'from .host_shim import filter/...' 取符号；
- 构造 PCControlPlugin 交给 port；注入真实 AstrBot 私聊出站 sink 到 pc_outbound；
- 所有注入都 fail-soft：任何一步失败只记日志，插件照常加载（port 退化为 plugin_not_ready）；
- 不安装、不重启、不热载：本阶段只保证「import 期零副作用 + 构造成功」可离线验证。
离线可验性：AstrBot 不存在时用降级基类，模块仍可 import、Star 仍可构造，
'python3 -c "import main; main.PcCompanionStar(None)"' 在纯 Python 下就能跑通。
"""
from __future__ import annotations
import asyncio
import importlib
import inspect
import time
import types
from typing import Any, Dict, List
# --- 自举：AstrBot 以 data.plugins.<dir>.main 方式导入插件，
#     不会把插件目录本身加进 sys.path；同级包（pc_plugin / pc_core / port）
#     的绝对导入必须在这里自举，否则 ModuleNotFoundError。 ---
import os as _os
import sys as _sys
_PLUGIN_DIR = _os.path.dirname(_os.path.abspath(__file__))
if _PLUGIN_DIR not in _sys.path:
    _sys.path.insert(0, _PLUGIN_DIR)
from pc_core import decision_gate
from pc_plugin import (capability_hint, cfg, host_shim, panel_api, panel_config_api, paths,
                       pc_outbound, voice_hint)
from pc_plugin.log import get_logger
from port import PcCompanionPort
log = get_logger(__name__)
#: PC 轮语音压制钩子的宿主优先级（必须晚于陪伴的 -1000000/-1000001；见 voice_hint 注释）
_VOICE_SUPPRESS_PRIORITY = voice_hint.VOICE_SUPPRESS_PRIORITY
PLUGIN_NAME = "astrbot_plugin_pc_companion"
PLUGIN_VERSION = "0.1.2"
try:  # 宿主边界：只有本文件 import AstrBot
    from astrbot.api.star import Context, Star, register  # type: ignore
    HOST_AVAILABLE = True
except Exception:  # noqa: BLE001 - 离线自检（未安装 AstrBot）不得让 import 失败
    Context = object  # type: ignore[assignment,misc]
    Star = object  # type: ignore[assignment,misc]
    HOST_AVAILABLE = False
    def register(*args: Any, **kwargs: Any):  # type: ignore[misc]
        """离线降级：@register(...) 退化为恒等装饰器。"""
        def _decorator(cls):
            return cls
        return _decorator
try:  # 真 filter 只用于给 PcCompanionStar 注册 on_llm_request 钩子（getattr 守卫）
    from astrbot.api.event import filter as _host_filter  # type: ignore
except Exception:  # noqa: BLE001
    _host_filter = None
#: host_shim 需要注入的符号 → 候选 import 路径（按顺序取第一个命中的）。
#: 路径均来自源插件 cua/main.py 与 continue_run.py 的历史 import（只保留仍然需要的），
#: 解析不到时保持降级符号并记日志（绝不因单个符号缺失让插件加载失败）。
_SYMBOL_CANDIDATES: Dict[str, tuple] = {
    "filter": ("astrbot.api.event",),
    "AstrMessageEvent": ("astrbot.api.event", "astrbot.core.platform.astr_message_event"),
    "MessageChain": ("astrbot.core.message.message_event_result", "astrbot.api.message_components",
                     "astrbot.core.message.message_chain"),
    "Plain": ("astrbot.api.message_components", "astrbot.core.message.components"),
    "Image": ("astrbot.api.message_components", "astrbot.core.message.components"),
    "AstrBotConfig": ("astrbot.core.config", "astrbot.api.star"),
    # 4.30 实测：三者都在 astrbot.core.platform 下（旧 message_obj 路径已不存在）
    "AstrBotMessage": ("astrbot.core.platform.astrbot_message", "astrbot.core.message.message_obj"),
    "MessageMember": ("astrbot.core.platform.astrbot_message", "astrbot.core.message.message_obj"),
    "MessageSession": ("astrbot.core.platform.message_session", "astrbot.core.message.message_obj"),
    "PlatformMetadata": ("astrbot.core.platform.astr_message_event", "astrbot.core.platform"),
    "ProviderRequest": ("astrbot.core.provider.entities", "astrbot.core.provider"),
    "sp": ("astrbot.core",),
    "llm_tools": ("astrbot.core.provider.register", "astrbot.core.provider"),
    "star_handlers_registry": ("astrbot.core.star.star_handler",),
}
def _resolve_host_symbols() -> tuple:
    """按候选路径解析宿主符号；返回 (found, missing)。任何异常都不上抛。"""
    found: Dict[str, Any] = {}
    missing: List[str] = []
    for name, module_names in _SYMBOL_CANDIDATES.items():
        hit = None
        for module_name in module_names:
            try:
                module = importlib.import_module(module_name)
            except Exception:  # noqa: BLE001 - 该路径不存在，换下一个候选
                continue
            value = getattr(module, name, None)
            if value is not None:
                hit = value
                break
        if hit is None:
            missing.append(name)
        else:
            found[name] = hit
    return found, missing
def _install_host_symbols() -> tuple:
    """把真 AstrBot 符号注入 pc_plugin.host_shim（必须先于 import pc_plugin.pc_main）。"""
    if not HOST_AVAILABLE:
        return {}, ["astrbot 不可用（离线模式，保持降级符号）"]
    found, missing = _resolve_host_symbols()
    try:
        host_shim.install(**found)
    except Exception:  # noqa: BLE001 - 注入失败只记日志
        log.exception("[main] host_shim.install failed")
    if missing:
        log.warning("[main] host shim 符号未解析（保持降级实现）：%s", ", ".join(sorted(missing)))
    else:
        log.info("[main] host shim 已注入 %d 个真符号", len(found))
    return found, missing
class _HostSink:
    """真实 AstrBot 私聊出站 sink（pc_outbound.Sink 实现）。
    ★ umo 来源：native 请求不携带 umo（见 port.py 顶部契约注释），由 host_shim.umo_from_context
    从私聊 scope 的 platform+session_id 精确还原（陪伴源码 native.py:668-669/:957-961/:1084 同式）。
    拿不到 umo 时不发消息、只记日志（绝不伪造目标会话）。
    """
    kind = "astrbot_private"
    def __init__(self, context: Any, chain_builder: Any = None) -> None:
        self.context = context
        self._chain_builder = chain_builder
    async def send(self, text: str, *, umo: str = "") -> dict:
        body = str(text or "").strip()
        if not body:
            return {"ok": False, "sink": self.kind, "chars": 0, "why": "empty_text"}
        target = str(umo or "").strip()
        if not target:
            log.warning("[main] 出站跳过：拿不到 umo（私聊 scope 不完整），chars=%d", len(body))
            return {"ok": False, "sink": self.kind, "chars": len(body), "why": "umo_unavailable"}
        sender = getattr(self.context, "send_message", None)
        builder = self._chain_builder
        if not callable(sender) or not callable(builder):
            log.warning("[main] 出站跳过：宿主发送通道不可用（send_message=%s, chain=%s）",
                        callable(sender), callable(builder))
            return {"ok": False, "sink": self.kind, "chars": len(body), "why": "host_sender_unavailable"}
        try:
            chain = builder(body)
            await sender(target, chain)
        except Exception as exc:  # noqa: BLE001 - 出站失败只返回原因，不许拖住主链
            log.warning("[main] 出站失败 umo=%s err=%r", target[:24], exc)
            return {"ok": False, "sink": self.kind, "chars": len(body),
                    "why": "send_failed:%s" % type(exc).__name__}
        log.info("[main] 出站成功 umo=%s chars=%d", target[:24], len(body))
        return {"ok": True, "sink": self.kind, "chars": len(body), "umo": target}
def _make_chain_builder() -> Any:
    """构造 MessageChain(chain=[Plain(text=...)])；宿主接口拿不到时返回 None（fail-soft）。"""
    if not HOST_AVAILABLE:
        return None
    try:
        MessageChain = host_shim.MessageChain
        Plain = host_shim.Plain
        if MessageChain is None or Plain is None:
            return None
        def _build(text: str):
            return MessageChain(chain=[Plain(text=text)])
        _build("ping")  # 自检：宿主接口形状不对就放弃（不把坏 builder 交给 sink）
        return _build
    except Exception:  # noqa: BLE001
        log.warning("[main] MessageChain/Plain 不可用，出站 sink 保持未接线", exc_info=True)
        return None
def _make_event_sender(context: Any) -> Any:
    """host_shim.make_event_sender：async (umo, chain) -> context.send_message(umo, chain)。"""
    sender = getattr(context, "send_message", None)
    if not callable(sender):
        log.warning("[main] context.send_message 不可用（源工具的事件内发送保持降级）")
        return None
    async def _send(umo: str, chain: Any) -> Any:
        target = str(umo or "").strip()
        if not target:
            log.warning("[main] 事件内发送跳过：umo 为空")
            return None
        return await sender(target, chain)
    return _send
def _make_text_part_appender() -> Any:
    """capability_hint.set_user_part_appender 的实现：往 req.extra_user_content_parts 追加 TextPart。
    宿主 API：from astrbot.core.agent.message import TextPart（源 better_life/core/card_fact.py:78-80
    同一写法）。拿不到就返回 None（capability_hint 退回 fail-open 的 system_prompt 主通道）。
    """
    if not HOST_AVAILABLE:
        return None
    try:
        from astrbot.core.agent.message import TextPart  # type: ignore
    except Exception:  # noqa: BLE001 - 宿主版本没有该模块时保持降级
        log.warning("[main] TextPart 不可用：能力提示只走 system_prompt 通道")
        return None
    def _append(req: Any, text: str) -> bool:
        try:
            parts = getattr(req, "extra_user_content_parts", None)
            if parts is None:
                return False
            for part in parts:
                if str(getattr(part, "text", "") or "") == text:
                    return True
            parts.append(TextPart(text=text))
            return True
        except Exception:  # noqa: BLE001 - 注入失败绝不影响主链
            log.debug("[main] TextPart 追加失败", exc_info=True)
            return False
    return _append
def _make_temp_text_part() -> Any:
    """voice_hint.set_part_factory 的实现：TextPart(text=...).mark_as_temp()（临时、不落库）。
    人格插件 core/injection.py:49-51 同一写法；mark_as_temp 置 _no_save，宿主
    dump_messages(include_temporary=False) 序列化上下文时会跳过该 part
    （AstrBot astrbot/core/agent/message.py:68-74、:295-320）。拿不到 TextPart 返回 None，
    voice_hint 保持 fail-open（本轮不注入提示）。
    """
    if not HOST_AVAILABLE:
        return None
    try:
        from astrbot.core.agent.message import TextPart  # type: ignore
    except Exception:  # noqa: BLE001 - 宿主版本没有该模块时保持 fail-open
        log.warning("[main] TextPart 不可用：语音临时提示不注入（fail-open）")
        return None
    def _make(text: str) -> Any:
        part = TextPart(text=text)
        marker = getattr(part, "mark_as_temp", None)
        return marker() if callable(marker) else part
    return _make
def _build_pc_plugin(context: Any, config: Any) -> tuple:
    """构造 PCControlPlugin（import pc_main 必须在 install 之后：其 import 期就取 host_shim 符号）。"""
    from pc_plugin import pc_main  # noqa: PLC0415 - 延迟到宿主符号注入之后
    plugin = pc_main.PCControlPlugin(context, config)
    return plugin, pc_main
def _fast_enabled_getter(pc_main_module: Any) -> Any:
    """pc_plan_run 挂载判定：与源 _fast_should_register() 同口径（现读配置，异常按默认开）。"""
    getter = getattr(pc_main_module, "_fast_should_register", None)
    if not callable(getter):
        return None
    def _fast() -> bool:
        try:
            return bool(getter())
        except Exception:  # noqa: BLE001 - 判据异常按默认开（默认能力不该被配置异常阉割）
            return True
    return _fast
def _config_dict(config: Any) -> Dict[str, Any]:
    """把 AstrBot 传入的配置对象整理成 mapping（只做取值，不猜测）。"""
    if config is None:
        return {}
    data = getattr(config, "data", None)
    if hasattr(data, "items"):
        return dict(data)
    if hasattr(config, "items"):
        try:
            return dict(config)
        except Exception:  # noqa: BLE001
            return {}
    return {}
def _panel_request() -> Any:
    """面板 handler 内取宿主 request 代理（含 username/query）；取不到返回 None。"""
    try:
        from astrbot.api.web import request as host_request  # type: ignore
        return host_request
    except Exception:  # noqa: BLE001 - 面板取不到请求时按未登录处理
        return None
def _panel_host_admins(context: Any) -> List[str]:
    """宿主管理员标识：读 AstrBot 全局配置的 dashboard.username + admins_id。
    本函数是面板侧唯一接触宿主配置 API 的胶水；读不到返回空列表，由 PanelService
    按 admin_identity_unavailable fail-closed（不再要求用户手填名单）。
    """
    getter = getattr(context, "get_config", None)
    if not callable(getter):
        return []
    try:
        return panel_api.parse_host_admins(getter())
    except Exception:  # noqa: BLE001 - 配置读取异常按「无法确认身份」处理
        return []
def _make_decision_asker(context: Any):
    """构造 decision_gate 的宿主适配器：纯 dict 题目规格 ↔ 宿主 Decision*Question。
    只有本文件位于宿主边界（允许 import astrbot）。拿不到 context.decision / 实体包时返回
    (None, None) → decision_gate 全程 fail-open（判定不了就沿用现有行为）。
    asker 每轮最多被调 2 次（decision_gate 计数），provider 不在时可用性探测会先拦住。
    """
    decision = getattr(context, "decision", None)
    ask = getattr(decision, "ask", None)
    if not callable(ask):
        return None, None
    try:
        from astrbot.core.provider.entities import (  # type: ignore
            DecisionBooleanQuestion, DecisionChoiceQuestion)
    except Exception:  # noqa: BLE001 - 实体包不可用 = 没有 Jev 通道
        return None, None
    async def _available() -> bool:
        try:
            from astrbot.core.provider.entities import ProviderType  # type: ignore
            manager = getattr(context, "provider_manager", None)
            if manager is None:
                return False
            provider = await manager.get_using_provider_async(ProviderType.DECISION)
            return provider is not None
        except Exception:  # noqa: BLE001 - 探测失败按不可用（fail-open）
            return False
    async def _ask(spec: Dict[str, Any], state: str) -> Dict[str, Any]:
        questions: Dict[str, Any] = {}
        options: Dict[str, Dict[str, str]] = {}
        for head, item in dict(spec or {}).items():
            instructions = str(item.get("instructions") or "")
            if item.get("kind") == "bool":
                questions[head] = DecisionBooleanQuestion(instructions=instructions)
                continue
            ids: Dict[str, str] = {}
            criteria: Dict[str, str] = {}
            for index, pair in enumerate(item.get("criteria") or (), start=1):
                value, desc = pair
                oid = "o%d" % index
                ids[oid] = str(value)
                criteria[oid] = str(desc)
            questions[head] = DecisionChoiceQuestion(instructions=instructions, criteria=criteria)
            options[head] = ids
        answers = await ask(questions, state)
        out: Dict[str, Any] = {}
        for head, answer in dict(answers or {}).items():
            try:
                probability = float(getattr(answer, "probability", 0.0) or 0.0)
            except (TypeError, ValueError):
                probability = 0.0
            if head in options:
                choice = str(getattr(answer, "choice", "") or "")
                out[head] = {"choice": options[head].get(choice, ""), "probability": probability}
            else:
                out[head] = {"probability": probability}
        return out
    return _ask, _available
async def _panel_json_body() -> Dict[str, Any]:
    """配置保存 POST 的 JSON 请求体（仅 handler 内可用）；读不到按空对象处理。"""
    try:
        from astrbot.api.web import request as host_request  # type: ignore
        data = await host_request.json(default={})
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 请求体异常由保存校验给出人话错误
        return {}
def _panel_config_file(config: Any) -> str:
    """本插件**宿主已加载的那份**配置文件路径（保存走它，不触发重载）。
    首选宿主传入的 config.config_path（AstrBotConfig 自带，star_manager.py:1294-1299
    的构造位置）；老宿主没有该属性时按同一命名约定用 <data>/config/<插件目录名>_config.json。
    """
    path = str(getattr(config, "config_path", "") or "").strip()
    if path:
        return path
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_config_path  # type: ignore
        return _os.path.join(str(get_astrbot_config_path()), PLUGIN_NAME + "_config.json")
    except Exception:  # noqa: BLE001 - 拿不到就返回空，面板会明确拒绝保存
        return ""
class PcCompanionExtensionAPI:
    """陪伴 V2 discovery 唯一认的属性：star_cls.extension_api.companion_v2_native()。
    同步方法（discovery.py:14-22 明确禁止 await），返回端口对象本身。
    """
    def __init__(self, context: Any = None, port: Any = None) -> None:
        self.context = context
        self.port = port if port is not None else PcCompanionPort(version=PLUGIN_VERSION,
                                                                 context=context)
    def companion_v2_native(self) -> PcCompanionPort:
        return self.port
def _hook_decorator(name: str = "on_llm_request", **kwargs: Any):
    """把宿主 filter 的同名钩子装饰器取出来用；宿主不可用/注册失败时退化为恒等装饰器。
    P5 修复（用户报「她介入电脑操作时原有的操作提示没有了」的根因）：
    源插件根 main.py:535-594 共 5 个「转调钩子」，P4b 搬代码时只注册了 on_llm_request，
    ⇒ bg_lease.on_tool_start / capability_hint.on_tool_respond / continue_run.on_agent_done
      在新仓全是「有定义、零调用点」的死代码（实测 grep 仅定义、AST 仅 1 个装饰钩子）。
    这里统一按名字取装饰器；带 kwargs 失败（老宿主签名差异）就退回无参调用。
    """
    if HOST_AVAILABLE and _host_filter is not None:
        factory = getattr(_host_filter, name, None)
        if callable(factory):
            attempts = ([kwargs] if kwargs else []) + [{}]
            for attempt in attempts:
                try:
                    return factory(**attempt)
                except Exception:  # noqa: BLE001 - 退到无参签名
                    continue
            log.exception("[main] filter.%s 注册失败（退化为普通方法）", name)
    return lambda fn: fn
def _decorating_result_decorator(priority: Any = None):
    """注册 on_decorating_result(priority=...)：宿主缺失/签名不符时 WARN 一行并跳过（fail-open）。
    与 _hook_decorator 分开的原因：本钩子必须**晚于**陪伴的 -1000000/-1000001 执行，
    优先级参数控制不了就等于失效（早于陪伴时它后续逻辑可能重新激活语音）。
    因此 priority 传不进去时要显式 WARN，而不是像普通钩子那样静默退化为无参注册。
    priority 默认 = 语音压制优先级（-1000002）；链接轮摘文本钩子用更小的 -1000003
    （宿主按 -priority 升序排序 ⇒ 数值越小越晚执行），保证它排在陪伴与压制钩子之后。
    """
    prio = _VOICE_SUPPRESS_PRIORITY if priority is None else int(priority)
    if HOST_AVAILABLE and _host_filter is not None:
        factory = getattr(_host_filter, "on_decorating_result", None)
        if callable(factory):
            try:
                return factory(priority=prio)
            except Exception:  # noqa: BLE001 - 老宿主不接受 priority
                log.warning(
                    "[main] filter.on_decorating_result 不接受 priority=%s："
                    "语音压制/链接轮摘文本钩子将先于陪伴执行，本轮不保证生效（插件照常加载）",
                    prio)
            try:
                return factory()
            except Exception:  # noqa: BLE001 - 装饰器签名完全不同
                log.warning("[main] filter.on_decorating_result 注册失败："
                            "语音压制钩子跳过（插件照常加载）")
        else:
            log.warning("[main] 宿主缺少 filter.on_decorating_result："
                        "语音压制钩子跳过（插件照常加载）")
    return lambda fn: fn
def _overlay_daemon_modules() -> List[Any]:
    """收集本进程里全部 overlay_daemon 模块实例（双实例：顶层 import 与包内相对导入）。
    只读 sys.modules，不 import 副作用；import 失败时返回空列表（fail-soft）。
    清理/兜底 end 都必须覆盖全部实例，否则「维护 _SESSION 的那份」漏掉就等于没做。
    """
    mods: List[Any] = []
    try:
        from pc_plugin import overlay_daemon as _overlay_daemon
        mods.append(_overlay_daemon)
    except Exception:  # noqa: BLE001
        log.warning("[main] overlay_daemon import 失败", exc_info=True)
    try:
        for name, mod in list(_sys.modules.items()):
            if name == "overlay_daemon" or name.endswith(".overlay_daemon"):
                if isinstance(mod, types.ModuleType) and mod not in mods:
                    mods.append(mod)
    except Exception:  # noqa: BLE001
        pass
    return mods
def end_overlay_round(reason: str = "turn-end") -> Dict[str, Any]:
    """宿主回合真正结束时的兜底 end()（不依赖「有没有发过消息」、不依赖 capability_hint 记账）。
    对所有 overlay_daemon 实例调 end(reason)：end 本身幂等（无会话时最多补写一次 mode=off），
    任何异常都吞掉只记日志（fail-soft），绝不影响聊天主链。返回统计供自检/单测。
    """
    summary: Dict[str, Any] = {"modules": 0, "ended": False, "errors": 0}
    try:
        mods = _overlay_daemon_modules()
    except Exception:  # noqa: BLE001
        return summary
    for mod in mods:
        summary["modules"] += 1
        fn = getattr(mod, "end", None)
        if not callable(fn):
            continue
        try:
            if fn(str(reason or "turn-end")):
                summary["ended"] = True
        except Exception:  # noqa: BLE001 - 单个实例失败不影响其余实例
            summary["errors"] += 1
            log.warning("[main] overlay end(%s) 失败（忽略）", reason, exc_info=True)
    if summary["ended"] or summary["errors"]:
        log.info("[main] overlay 回合兜底 end reason=%s modules=%d ended=%s errors=%d",
                 reason, summary["modules"], summary["ended"], summary["errors"])
    return summary
def _pc_operation_in_flight() -> bool:
    """仍有电脑操作在进行 ⇒ 回合末兜底 end 必须让路（续跑链 / 后台租约）。
    on_agent_done 在用户轮结束时调用，但连续游玩/自主续跑会立刻起下一轮、后台下载等
    由 bg_lease 持有叠加层 —— 这两类仍在操作时收提示框就是「操作中途消失」。
    任何判定异常一律按「没有在飞」处理（兜底 end 仍执行，宁可收早不可滞留）。
    """
    try:
        from pc_plugin import continue_run as _cr
        task = getattr(_cr, "_ACTIVE", None)
        if task is not None and not task.done():
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from pc_plugin import bg_lease as _bg
        owned = getattr(_bg, "lease_owned", None)
        if callable(owned) and owned():
            return True
    except Exception:  # noqa: BLE001
        pass
    return False
def cleanup_overlay_on_init(modules: Any = None) -> Dict[str, Any]:
    """插件 initialize 清场（fail-soft）：无条件 shutdown 全部 overlay_daemon 实例 + 清孤儿 helper。
    真机缺陷（2026-12-09）：插件进程被重载/崩溃后，上一轮的 osascript overlay helper 会被
    launchd 收养（PPID=1）并继续显示提示框，插件再加载时不会自动清掉它。initialize 必须
    无条件先清场，保证「插件一加载就没有上一次遗留的提示框」。
    - 模块双实例（顶层 `overlay_daemon` 与包内 `pc_plugin.overlay_daemon`，见
      capability_hint._overlay_daemon_mod 注释）逐个 shutdown 才能都清到；
    - shutdown 内部已做按 MARK 扫 ps + 孤儿判定；这里再显式调一次 cleanup_stale /
      cleanup_orphan_helpers，覆盖「模块 import 失败但残留进程/文件还在」的路径；
    - `modules` 仅供单测注入假模块；本函数任何异常都不上抛，返回统计供日志/自检。
    """
    summary: Dict[str, Any] = {"modules": 0, "killed": [], "removed": [], "errors": 0}
    try:
        mods: List[Any] = _overlay_daemon_modules()
    except Exception:  # noqa: BLE001 - 模块 import 失败仍可清残留文件/进程
        summary["errors"] += 1
        mods = []
        log.warning("[main] overlay_daemon import 失败（继续清残留）", exc_info=True)
    if modules is not None:
        mods = list(modules)
    for mod in mods:
        summary["modules"] += 1
        for fn_name, kwargs in (("shutdown", {"reason": "plugin-init"}),
                                ("cleanup_stale", {}),
                                ("cleanup_orphan_helpers", {})):
            fn = getattr(mod, fn_name, None)
            if not callable(fn):
                continue
            try:
                got = fn(**kwargs)
            except Exception:  # noqa: BLE001 - 单个清理步骤失败不影响其余步骤
                summary["errors"] += 1
                log.warning("[main] overlay %s 失败（忽略）", fn_name, exc_info=True)
                continue
            if isinstance(got, dict):
                for key in ("killed", "removed"):
                    vals = got.get(key)
                    if isinstance(vals, (list, tuple)):
                        summary[key].extend(vals)
    if summary["modules"] or summary["killed"] or summary["removed"]:
        log.info("[main] initialize overlay 清场：modules=%d killed=%s removed=%s errors=%d",
                 summary["modules"], summary["killed"], summary["removed"], summary["errors"])
    return summary
@register(
    PLUGIN_NAME,
    "zhiyuWW",
    "电脑操作（CUA）能力独立插件：让模型直接看屏、点击、输入并执行电脑任务，并与陪伴、记忆插件联动。",
    PLUGIN_VERSION,
)
class PcCompanionStar(Star):  # type: ignore[misc,valid-type]
    """宿主接线：注入真符号 → 构造 PCControlPlugin → 交给 port → 注入出站 sink。"""
    def __init__(self, context: Any = None, config: Any = None) -> None:
        try:
            super().__init__(context)
        except Exception:  # noqa: BLE001 - 离线降级基类 object 不接受参数
            pass
        try:
            cfg.load(_config_dict(config))
        except Exception:  # noqa: BLE001 - 配置异常不得阻断插件加载
            log.exception("[main] load config failed")
        try:
            paths.ensure_data_layout()
        except OSError as exc:
            log.warning("[main] ensure data layout failed: %r", exc)
        # ---- P4b 宿主接线（全部 fail-soft）--------------------------------
        self._pc_plugin: Any = None
        self.bound_tool_names: List[str] = []
        self._pc_main: Any = None
        self._host_symbols: Dict[str, Any] = {}
        self._host_missing: List[str] = []
        try:
            self._host_symbols, self._host_missing = _install_host_symbols()
        except Exception:  # noqa: BLE001 - 注入失败只记日志
            log.exception("[main] install host symbols failed")
        try:
            self._pc_plugin, self._pc_main = _build_pc_plugin(context, _config_dict(config))
            log.info("[main] PCControlPlugin 已构造（host=%s）", HOST_AVAILABLE)
        except Exception:  # noqa: BLE001 - 构造失败时 port 退化为 plugin_not_ready
            log.exception("[main] PCControlPlugin 构造失败（native 工具将不可用）")
        # 缺陷 B 修复：把 AstrBot 工具表里注册的**未绑定裸函数** handler 绑到 PCControlPlugin 实例。
        # 宿主 load() 只按「handler.__module__ == metadata.module_path」回绑（star_manager.py:1447-1472），
        # 而本插件的工具函数在 pc_plugin.pc_main、Star 在 main.py，永不相等 ⇒ 必须在这里显式绑。
        # 机制与证据见 pc_plugin/pc_main.py 的 bind_tool_handlers 注释。
        try:
            self._bind_native_tools()
        except Exception:  # noqa: BLE001 - 绑定失败只记日志；工具仍注册（调用会缺 event 参数）
            log.exception("[main] llm_tool handler 绑定失败（工具调用会缺 event 参数）")
        fast_getter = _fast_enabled_getter(self._pc_main) if self._pc_main is not None else None
        port = PcCompanionPort(version=PLUGIN_VERSION, context=context,
                               plugin=self._pc_plugin, plan_run_enabled=fast_getter)
        self.extension_api = PcCompanionExtensionAPI(context, port)
        # 出站 sink：真实 AstrBot 私聊发送（拿不到 umo 就拒发并记日志）
        try:
            pc_outbound.set_default_sink(_HostSink(context, _make_chain_builder()))
            log.info("[main] 出站 sink 已注入（kind=%s）", pc_outbound.get_default_sink().kind)
        except Exception:  # noqa: BLE001
            log.exception("[main] 出站 sink 注入失败（保持 NoopSink）")
        # 源工具的事件内发送（event.send / _send_plain 的 context.send_message）
        try:
            host_shim.make_event_sender = _make_event_sender(context)
        except Exception:  # noqa: BLE001
            log.exception("[main] make_event_sender 注入失败")
        # 能力提示的 extra_user_content_parts 通道（P4a 曾降级为 return False）
        try:
            capability_hint.set_user_part_appender(_make_text_part_appender())
        except Exception:  # noqa: BLE001
            log.exception("[main] capability_hint appender 注入失败")
        # Jev 前置闸：宿主 decision provider（可用性探测 + 缓存，未注入/不可用全链路 fail-open）
        try:
            _decision_ask, _decision_available = _make_decision_asker(context)
            decision_gate.configure(ask=_decision_ask, available=_decision_available, logger=log)
            log.info("[main] decision_gate 注入（ask=%s）", _decision_ask is not None)
        except Exception:  # noqa: BLE001 - 注入失败只影响判定，不影响任何现有行为
            log.exception("[main] decision_gate 注入失败（保持 fail-open）")
        # T3'：语音让路改为「本轮临时提示块注入」（零改陪伴/记忆，不包装任何第三方函数）
        try:
            from pc_plugin import voice_hint as _voice_hint
            _voice_hint.set_part_factory(_make_temp_text_part())
        except Exception:  # noqa: BLE001 - 接线不上只损失提示能力
            log.exception("[main] voice_hint 接线失败（fail-open，不注入提示）")
        # 面板接线：任何失败都只记 log，绝不让插件加载失败。
        self.panel_api: Any = None
        try:
            self.panel_api = panel_api.PanelService(
                version=PLUGIN_VERSION,
                config=_config_dict(config),
                port=self.extension_api.companion_v2_native(),
                request_getter=_panel_request,
                host_admins_getter=lambda: _panel_host_admins(context),
            )
            panel_api.register_web_api(context, self.panel_api)
        except Exception:  # noqa: BLE001 - 面板失败不得阻断插件加载
            log.exception("[main] panel init/register failed")
            try:
                panel_api.note_error("面板初始化/注册失败", "main")
            except Exception:  # noqa: BLE001
                pass
        # 可写配置面板接线（与只读面板同一鉴权；保存不触发插件热重载）
        self.panel_config_api: Any = None
        try:
            self.panel_config_api = panel_config_api.ConfigService(
                version=PLUGIN_VERSION,
                config=config,
                config_path=_panel_config_file(config),
                request_getter=_panel_request,
                host_admins_getter=lambda: _panel_host_admins(context),
                body_getter=_panel_json_body,
                cfg_module=cfg,
            )
            panel_config_api.register_web_api(context, self.panel_config_api)
        except Exception:  # noqa: BLE001 - 配置面板失败不得阻断插件加载
            log.exception("[main] config panel init/register failed")
            try:
                panel_api.note_error("配置面板初始化/注册失败", "main")
            except Exception:  # noqa: BLE001
                pass
        log.info("[main] %s %s port registered (host=%s, tools=%d, plugin=%s)",
                 PLUGIN_NAME, PLUGIN_VERSION, HOST_AVAILABLE,
                 len(self.extension_api.companion_v2_native().manifest()["tools"]),
                 self._pc_plugin is not None)
    @_hook_decorator()
    async def on_llm_request(self, event: Any, req: Any) -> None:
        """AstrBot 每轮 LLM 请求钩子：链接状态提示 + 联网授权状态机 + 电脑能力提示。
        P4b 之前这些逻辑搬进了 pc_main/capability_hint 却没有注册点（等于死代码）。
        全部 fail-soft：单个钩子异常只记日志，绝不影响聊天主链。
        """
        try:  # round19c（P5 补）：记录用户新请求时间戳，自主续跑的「用户无新消息」判据
            from pc_plugin import continue_run as _continue_run
            _continue_run.note_user_activity(event)
        except Exception:  # noqa: BLE001 - 取时间戳失败不影响注入主链
            log.debug("[main] 续跑时间戳跳过", exc_info=True)
        plugin = self._pc_plugin
        if plugin is None:
            return
        for name in ("on_dsh_link_state", "on_dsh_net_consent"):
            fn = getattr(plugin, name, None)
            if not callable(fn):
                continue
            try:
                await fn(event, req)
            except Exception:  # noqa: BLE001 - 钩子失败不影响主链
                log.exception("[main] %s hook failed", name)
        try:
            await capability_hint.on_request(plugin, event, req)
        except Exception:  # noqa: BLE001
            log.exception("[main] capability_hint.on_request failed")
        # T3'：语音让路临时提示（不进记忆）。**必须在 capability_hint.on_request 之后**：
        # PC 操作轮的第一条请求里，叠加层是在 capability_hint._overlay_round_hit 才 begin 的
        # （capability_hint.py:1749），放在它之前判定会看到「尚未开始操作」而恒跳过。
        try:
            from pc_plugin import voice_hint as _voice_hint
            # 传 event：判定命中时在**同一 event** 上打「本回合让路」粘性标记，
            # 供回合末 on_decorating_result 的压制判据读取（PC 收尾后活状态已不可靠）。
            _voice_hint.inject_hint(req, event)
        except Exception:  # noqa: BLE001 - 注入失败绝不影响本轮回复
            log.debug("[main] voice_hint 注入跳过", exc_info=True)
    @_hook_decorator("on_llm_response")
    async def on_llm_response(self, event: Any, resp: Any) -> None:
        """记录发起 PC 工具调用的模型响应；用量属于整轮，不属于某个动作。"""
        names = getattr(resp, "tools_call_name", None) or ()
        usage = getattr(resp, "usage", None)
        if self._pc_plugin is None or usage is None or not any(
                isinstance(n, str) and n.startswith("pc_") for n in names):
            return
        try:
            counts = {k: getattr(usage, k, None) for k in ("input", "output")}
            if all(type(v) is int and v >= 0 for v in counts.values()):
                await self._pc_plugin._pc_audit(action="模型轮次", uid=self._pc_plugin._uid(event),
                    summary="请求工具：" + "、".join(names)[:400], round_usage=counts)
        except Exception:
            log.debug("模型轮次用量未记录", exc_info=True)

    @_hook_decorator("on_using_llm_tool")
    async def on_using_llm_tool(self, event: Any, tool: Any, tool_args: Any = None) -> None:
        """任何工具开始 → 叠加层租约 begin + 每轮首个工具的开跑反馈（P5 修复）。
        Core shell 工具不经过 pc_ 工具包装器，只有这个钩子能给它们保活叠加层；
        开跑反馈优先由人格自己说；只有人格明确沉默时 bg_lease._maybe_start_ack 才发最小事实标记。
        全程 fail-soft：绝不影响工具执行。
        """
        plugin = self._pc_plugin
        if plugin is None:
            return
        try:
            from pc_plugin import bg_lease as _bg_lease
            await _bg_lease.on_tool_start(plugin, event, tool, tool_args)
        except Exception:  # noqa: BLE001 - 保活失败绝不影响工具执行
            log.debug("[main] bg_lease.on_tool_start 跳过", exc_info=True)
    @_hook_decorator("on_llm_tool_respond")
    async def on_llm_tool_respond(self, event: Any, tool: Any, tool_args: Any,
                                  tool_result: Any) -> Any:
        """工具返回 → 租约收尾 + 续跑统计 + 流程经验写回/逐步操作提醒（P5 修复）。
        tool_loop 内部不再触发 on_llm_request，只有这里能拿到每次工具的真实结果；
        返回非空字符串时宿主会追加到工具结果（「每步看→做→验证」的唯一触达点）。
        """
        plugin = self._pc_plugin
        if plugin is None:
            return None
        try:  # r32：工具返回 → 停该工具的叠加层续期（尾巴到期才收尾）
            from pc_plugin import bg_lease as _bg_lease
            await _bg_lease.on_tool_end(plugin, event, tool, tool_args, tool_result)
        except Exception:  # noqa: BLE001
            log.debug("[main] bg_lease.on_tool_end 跳过", exc_info=True)
        try:  # round19c：续跑轮统计 pc_* 动作数 / screen_changed / pc_overlay_end
            from pc_plugin import continue_run as _continue_run
            _continue_run.observe_tool(plugin, event, tool, tool_result)
        except Exception:  # noqa: BLE001
            pass
        cap_text: Any = None
        try:
            from pc_plugin import capability_hint as _cap
            cap_text = await asyncio.wait_for(
                _cap.on_tool_respond(plugin, event, tool, tool_args, tool_result), timeout=0.5)
        except Exception:  # noqa: BLE001 - 写回失败只记调试日志
            log.debug("[main] capability_hint.on_tool_respond 跳过", exc_info=True)
        try:  # T3'：工具轮内的语音让路（OnLLMRequestEvent 只在 agent 开始前派发一次，
            # 而最终回复是在工具轮之后生成的 —— 只有这里能触达它）
            from pc_plugin import voice_hint as _voice_hint
            voice_text = _voice_hint.tool_hint(event)  # 同时打本回合让路标记
        except Exception:  # noqa: BLE001 - 注入失败绝不影响工具链
            voice_text = ""
            log.debug("[main] voice_hint.tool_hint 跳过", exc_info=True)
        if not cap_text:
            return voice_text or None
        if not voice_text:
            return cap_text
        return str(cap_text) + "\n" + voice_text
    @_decorating_result_decorator()
    async def on_decorating_result(self, event: Any) -> None:
        """PC 操作轮硬压制陪伴 TTS（发送前最后一跳，fail-open）。
        时机依据：宿主阶段序 core/pipeline/stage_order.py 是
        ProcessStage → ResultDecorateStage（本钩子）→ RespondStage（发送/TTS 合成），
        陪伴的 TTS 在发送阶段读 event extra 里 prepared['voice_reply_policy']。
        陪伴自己的 on_decorating_result 是 -1000000 / -1000001，本钩子用 -1000002
        （宿主按 -priority 排序 ⇒ 数值越小越晚），保证覆盖它刚写好的 prepared。
        """
        try:
            from pc_plugin import voice_hint as _voice_hint
            _voice_hint.suppress_companion_voice(event)
        except Exception:  # noqa: BLE001 - 压制失败绝不影响回复
            log.debug("[main] voice 压制钩子跳过", exc_info=True)
    @_decorating_result_decorator(priority=voice_hint.LINK_STRIP_PRIORITY)
    async def on_decorating_result_link_strip(self, event: Any) -> None:
        """链接轮硬闸门：摘掉本轮模型自由文本，只留插件直发的那几条（只摘文本，不碰语音）。
        真机证据（backend.log 2026-12-09 23:55:34.002 respond.stage）：模型把招呼、长篇诊断、
        局域网链接、公网说明全写进同一条正文，用户只收到一条大长条（缺陷①）。链接本身已由
        pc_dsh_link 逐条直发，这里把她的正文 part 摘掉，用户只看到插件发的那几条。
        优先级 = voice_hint.LINK_STRIP_PRIORITY(-1000003)：比陪伴的 -1000000/-1000001 更小
        （宿主按 -priority 升序 ⇒ 更晚执行），保证陪伴写完 prepared、PC 语音压制判完
        （链接轮必为 False，语音保留）之后才摘文本。
        触发条件（link_turn + 链接直发成功）在 voice_hint.strip_link_turn_text 里，
        任何异常都 fail-open（绝不因摘文本打断发送）。
        """
        try:
            from pc_plugin import voice_hint as _voice_hint
            _voice_hint.strip_link_turn_text(event)
        except Exception:  # noqa: BLE001 - 摘文本失败绝不影响发送
            log.debug("[main] 链接轮摘文本钩子跳过", exc_info=True)
    @_hook_decorator("after_message_sent", priority=1000000)
    async def after_message_sent(self, event: Any) -> None:
        """记下「这一轮真的发出去过一条」，供交付看门狗判静默（只记内存，绝不出站）。
        A5（r71）：同时做「回合兜底结束」——本轮没有任何 pc_* 工具调用就关掉操作提示框，
        避免操作结束后提示框滞留（真机缺陷）。fail-soft，绝不影响出站。
        """
        try:
            setattr(event, "_bl_sent_ts", time.time())
        except Exception:  # noqa: BLE001
            pass
        plugin = self._pc_plugin
        if plugin is None:
            return
        try:
            from pc_plugin import capability_hint as _cap
            _cap.on_message_sent(plugin, event)
        except Exception:  # noqa: BLE001 - 兜底收尾失败绝不影响出站
            log.debug("[main] capability_hint.on_message_sent 跳过", exc_info=True)
    @_hook_decorator("on_agent_done")
    async def on_agent_done(self, event: Any, run_context: Any = None,
                            response: Any = None) -> None:
        """一轮真正结束后按机械判据决定是否自起一轮（真续跑在 continue_run 里建 task）。"""
        plugin = self._pc_plugin
        if plugin is None:
            return
        try:
            from pc_plugin import continue_run as _continue_run
            await asyncio.wait_for(
                _continue_run.on_agent_done(plugin, event, run_context, response), timeout=0.5)
        except Exception:  # noqa: BLE001 - 续跑判定不可用绝不拖住主链
            log.debug("[main] continue_run.on_agent_done 跳过", exc_info=True)
        try:  # r75：回合真正结束（且没有续跑链/后台租约在飞）⇒ 兜底收叠加层，绝不靠「发消息」路径
            if not _pc_operation_in_flight():
                end_overlay_round("agent-done")
        except Exception:  # noqa: BLE001 - 兜底结束失败绝不影响回合收尾
            log.debug("[main] overlay 回合兜底 end 跳过", exc_info=True)
    def _bind_native_tools(self) -> List[str]:
        """把本插件已注册的 llm_tool handler 绑到 PCControlPlugin 实例（幂等，fail-soft）。
        绑定用 types.MethodType：方法体依赖 PCControlPlugin 的字段，不能绑到 Star 实例；
        同时 MethodType 不满足宿主 load() 回绑的两个条件（见 pc_main.bind_tool_handlers 注释），
        宿主不会二次改写。另把 12 个方法按**函数名**挂到 Star 实例，便于自检与兜底取用。
        """
        names: List[str] = []
        bind = getattr(self._pc_main, "bind_tool_handlers", None)
        if self._pc_plugin is not None and callable(bind):
            names = [str(name) for name in
                     (bind(self._pc_plugin, owner_module=__name__) or [])]
        for fn_name in (getattr(self._pc_main, "LLM_TOOL_FUNCTION_NAMES", ()) or ()):
            member = getattr(self._pc_plugin, fn_name, None) if self._pc_plugin is not None else None
            if callable(member):
                try:
                    setattr(self, fn_name, member)
                except Exception:  # noqa: BLE001 - 挂不上只影响自检入口
                    pass
        self.bound_tool_names = names
        log.info("[main] llm_tool handler 已绑定到 PCControlPlugin：%d 个（%s）",
                 len(names), ", ".join(names))
        return names
    async def initialize(self) -> None:
        """宿主生命周期钩子：无条件清场遗留 overlay（提示框/孤儿 helper）+ 兜底重绑工具。
        覆盖两类路径：宿主版本变化导致回绑条件不同；插件热重载时工具表被重建。
        清场在任何绑定之前：保证插件一加载就不继承上一次遗留的提示框（fail-soft）。
        """
        try:
            cleanup_overlay_on_init()
        except Exception:  # noqa: BLE001 - 清场失败绝不阻断插件加载
            log.exception("[main] initialize overlay 清场失败（已 fail-soft）")
        try:
            self._bind_native_tools()
        except Exception:  # noqa: BLE001 - 兜底失败只记日志，不影响插件启动
            log.exception("[main] initialize 兜底绑定 llm_tool handler 失败")
        try:
            import importlib
            import pc_plugin.cep_screen_bridge as _csb_mod
            importlib.reload(_csb_mod)
            CepScreenBridge = _csb_mod.CepScreenBridge
            if getattr(self, "_cep_screen_bridge", None) is None:
                self._cep_screen_bridge = CepScreenBridge(context=self.context, pc_plugin=self._pc_plugin)
            if self._pc_plugin is not None:
                setattr(self._pc_plugin, "_cep_screen_bridge", self._cep_screen_bridge)
            self._cep_screen_bridge.register()
            self._cep_screen_bridge.start_sentinel()
        except Exception:  # noqa: BLE001 - CEP 旁路失败绝不影响 CUA 主链
            log.debug("[main] cep_screen_bridge initialize skipped", exc_info=True)
    async def terminate(self) -> None:
        """生命周期钩子：撤销临时提示的 TextPart 工厂 + 关闭端口 + 清理 PCControlPlugin 的子进程。"""
        try:  # T3'：临时提示是每轮注入的，无可还原状态；只撤销工厂引用（幂等）
            from pc_plugin import voice_hint as _voice_hint
            _voice_hint.set_part_factory(None)
        except Exception:  # noqa: BLE001 - 撤销失败不影响停用流程
            log.debug("[main] voice_hint 撤销跳过", exc_info=True)
        try:
            bridge = getattr(self, "_cep_screen_bridge", None)
            if bridge is not None:
                bridge.stop()
                self._cep_screen_bridge = None
        except Exception:  # noqa: BLE001
            log.debug("[main] cep_screen_bridge stop skipped", exc_info=True)
        try:
            self.extension_api.companion_v2_native().close()
        except Exception:  # noqa: BLE001 - 停用流程绝不因清理失败而报错
            log.exception("[main] close port failed")
        try:  # r75：插件停用/重载 = 可靠的回合结束点，无条件 end（幂等；shutdown 随后再杀 helper）
            end_overlay_round("plugin-terminate")
        except Exception:  # noqa: BLE001 - 兜底结束失败绝不影响停用流程
            log.debug("[main] overlay 终止兜底 end 跳过", exc_info=True)
        plugin = getattr(self, "_pc_plugin", None)
        stopper = getattr(plugin, "_stop_pc_control", None) if plugin is not None else None
        if callable(stopper):
            # 修复：_stop_pc_control 是 async 的（pc_main.py:3569），旧代码同步调用只拿到
            # 协程对象、从不执行 —— 真机每次停用/重载都报 RuntimeWarning 且子进程/后台 task
            # 根本没被收掉（main.py:475 与旧版 :427 两处历史调用点同一缺陷）。
            # terminate 本身是 async（Star.terminate），这里直接 await；若未来退化成同步函数，
            # 用 inspect.isawaitable 兼容，不把「返回值不是协程」当成清理失败。
            try:
                result = stopper()
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001
                log.exception("[main] stop pc control failed")
def main() -> None:
    """AstrBot 加载入口的兜底：只做幂等目录准备；Star 注册由 @register 装饰器完成。"""
    try:
        paths.ensure_data_layout()
        log.info("[main] %s %s initialized", PLUGIN_NAME, PLUGIN_VERSION)
    except OSError as exc:
        log.warning("[main] init layout failed: %r", exc)
if __name__ == "__main__":  # pragma: no cover - 手动自检
    star = PcCompanionStar(None)
    print(star.extension_api.companion_v2_native().manifest()["schema"])
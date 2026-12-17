"""r73：自主接续（去等待化）。

用户要求（2026-11-24）：
1) 删除所有「等待」代码与配置——不再有停顿等待态、不再有超时轮询/冷却/窗口/停滞自停，
   空转超时后绝不自行退出电脑操作；唯一允许的等待是「开始操作前那一次二次确认」。
2) 中途只汇报：汇报走陪伴插件人格化通道（kind="progress"），只出站一句话，
   绝不改变操作状态、不重置任务上下文、不打断工具链；开关 cua_continue_report_enabled
   （默认开），关闭后全程静默、只做事不汇报；间隔 cua_continue_report_interval。
3) 完整游玩：pc 工具调用在正常流动（inject_allowed 判 playing）时绝不注入续跑/重规划轮、
   不重启回合、不改她的目标；只有真停下且任务未完成、用户未叫停时才允许接续一轮；
   任务真正完成或用户停词才收尾。连续模式仍拒绝自行 pc_overlay_end。

本模块只绝对导入宿主 core，不 import PC 插件。
"""

from __future__ import annotations

import asyncio
import weakref
import json
import os
import re
import time
import uuid
from typing import Any

from .log import get_logger as _get_logger  # P4b：不 import astrbot
from .pc_paths import config_path as _pc_config_path  # P4b

_logger = _get_logger("bl_pc_continue")

try:  # round20 缺陷1：内部管理员凭证（包内加载与 cua/main.py 共享同一模块实例）
    from . import admin_token as _admin_token
except Exception:  # noqa: BLE001 - drill 独立单文件加载：按同目录兜底（同一模块实例）
    import sys as _sys

    _here = __import__("os").path.dirname(__import__("os").path.abspath(__file__))
    if _here not in _sys.path:
        _sys.path.insert(0, _here)
    from pc_core import admin_token as _admin_token  # type: ignore  # P4b


# ---------------------------------------------------------------- 配置与常量
DEFAULTS = {
    "cua_continue_enabled": False,          # 用户要求：先手动开一次实测
    "cua_continue_budget_default": 12,
    "cua_continue_budget_max": 24,         # <=0 = 不限制轮次（无上限）
    # r73：中途汇报开关（用户要求）——默认开：只经陪伴插件人格化通道说一句进展，
    # 不改变操作状态、不重置任务上下文、不打断工具链；关闭=全程静默，只做事不汇报。
    "cua_continue_report_enabled": True,
    "cua_continue_report_interval": 5,     # 每 N 轮汇报一次（里程碑达成也汇报）
    # r73：连续游玩保活——最后一次 pc 动作距今小于该值=她正在实际游玩，
    # 此时绝不注入续跑/重规划轮、不重启回合、不改目标（不是等待，是注入闸）。
    "cua_continue_play_quiet_sec": 90,
    "cua_continue_continuous_budget": 400,
    "cua_continue_say_done": True,          # 完成收尾一句：默认说，否则用户不知道结束
}
_INT_KEYS = ("cua_continue_budget_default", "cua_continue_budget_max",
             "cua_continue_report_interval", "cua_continue_play_quiet_sec",
             "cua_continue_continuous_budget")
_BOOL_KEYS = ("cua_continue_enabled", "cua_continue_report_enabled", "cua_continue_say_done")
_DEFAULT_PC_CONFIG = str(_pc_config_path())  # P4b：新插件自己的配置文件

# round26 缺陷二：叠加层 120s 空闲收尾只影响视效，不终止续跑/完成播报——自维护活跃有效期
SELF_ACTIVE_TTL = 150.0
DONE_SAY_TRIES = 2          # round26 缺陷三：完成播报有限重试次数（带退避）
MAX_STEPS = 8               # 单轮续跑的 agent 步数上限（PC 同款）
ROUNDS_PER_MILESTONE = 3    # 目标卡没写 r=N 时，每个里程碑按 3 轮预算
MILESTONE_RE = re.compile(r"#(?:MILESTONE|DONE)\s*(\d+)", re.I)
GOAL_RE = re.compile(r"#GOAL\b[ \t]*(.*)")

# 进程内状态（单飞：整个插件同一时刻只允许一条续跑链）
_S = None                        # 当前操作态会话的续跑状态 dict | None
_ACTIVE = None                   # asyncio.Task | None
_LAST_USER = {}                  # umo -> 最近一次用户 llm_request 时间
_LAST_USER_TEXT = {}             # umo -> 最近一次用户任务原文（目标卡缺失时续跑提示的回退来源）
_LAST_USER_MSG = {}              # r64-A1：umo -> 最近一次用户消息 id（停止词放行的审计来源，真实字段）
# r71b（缺陷1）：umo -> 最近一条「含实质任务描述」的用户原文（纯确认/续跑词绝不覆盖）
_LAST_TASK_TEXT = {}


def _task_auth() -> Any:
    """r63：懒解析授权状态机 task_auth（包内/同目录兜底；解析不到返回 None → 旧行为 fail-open）。"""
    try:
        from pc_core import task_auth as _ta  # type: ignore
        return _ta
    except Exception:  # noqa: BLE001 - drill 单文件加载没有包上下文
        try:
            from pc_core import task_auth as _ta  # type: ignore  # P4b
            return _ta
        except Exception:  # noqa: BLE001
            return None


def _turn_id(event: Any) -> str:
    """r63：事件的消息/turn 标识（授权审计用）；拿不到返回空串。"""
    try:
        v = getattr(event, "message_id", None)
        if not v:
            mo = getattr(event, "message_obj", None)
            v = getattr(mo, "message_id", None) if mo is not None else None
        return str(v or "")
    except Exception:  # noqa: BLE001
        return ""


def _log(level: str, msg: str, *args: Any) -> None:
    try:
        getattr(_logger, level, _logger.info)("[bili][pc_continue] " + msg, *args)
    except Exception:  # noqa: BLE001
        pass


def _read_pc_config() -> dict:
    """与 overlay_daemon.config() 同源：直接读 pc_control 配置文件（面板改完即时生效）。"""
    try:
        path = str(os.environ.get("BL_OVERLAY_CONFIG", "")).strip() or _DEFAULT_PC_CONFIG
        with open(os.path.expanduser(path), encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _coerce(key: str, raw: Any) -> Any:
    default = DEFAULTS[key]
    try:
        if key in _BOOL_KEYS:
            if isinstance(raw, bool):
                return raw
            return str(raw).strip().lower() in ("1", "true", "on", "yes")
        if key in _INT_KEYS:
            return int(float(raw))
    except (TypeError, ValueError):
        return default
    return raw if raw is not None else default


_CFG_CACHE = {}
_CFG_CACHE_TS = 0.0


def cfg(plugin: Any, key: str) -> Any:
    """现读配置：配置文件 > plugin.cfg > 默认值；1s 内缓存，避免每步都读盘。"""
    global _CFG_CACHE_TS
    now = time.time()
    if now - _CFG_CACHE_TS > 1.0 or not _CFG_CACHE:
        _CFG_CACHE.clear()
        file_cfg = _read_pc_config()
        plugin_cfg = getattr(plugin, "cfg", None)
        for k in DEFAULTS:
            if k in file_cfg:
                _CFG_CACHE[k] = _coerce(k, file_cfg[k])
            elif hasattr(plugin_cfg, "get"):
                cur = plugin_cfg.get(k)
                _CFG_CACHE[k] = _coerce(k, cur) if cur is not None else DEFAULTS[k]
            else:
                _CFG_CACHE[k] = DEFAULTS[k]
        _CFG_CACHE_TS = now
    return _CFG_CACHE.get(key, DEFAULTS[key])


def enabled(plugin: Any) -> bool:
    return bool(cfg(plugin, "cua_continue_enabled"))


def continuous_run_enabled() -> bool:
    """r76（P5-a）：safety.continuous_run 开关（默认 True=一次把当前任务做完）。

    开：用户这条消息已明确下达电脑任务时，L1.5 不再逐动作二次确认，直接放行；
    关：恢复旧的「做一个动作先问一次」行为（l15_action_gate 走原路径）。
    配置层异常时按默认 True（与 cfg.DEFAULTS 一致）。
    """
    try:
        from . import cfg as _cfg_mod  # noqa: PLC0415 - 惰性导入，避免模块级循环依赖
        return bool(_cfg_mod.get("safety.continuous_run", True))
    except Exception:  # noqa: BLE001
        return True


# ---------------------------------------------------------------- 预算无上限（round26）
def budget_unlimited(budget_max: Any) -> bool:
    """cua_continue_budget_max <= 0（面板填 0）= 不限制轮次。纯函数，解析失败按有限。"""
    try:
        return int(float(budget_max)) <= 0
    except (TypeError, ValueError):
        return False


def apply_unlimited(st: dict, plugin: Any = None, cfg_map: dict = None) -> bool:
    """把当前 budget_max 配置映射进状态：无上限时 budget=0（哨兵），绝不因预算耗尽而停。

    面板改完即时生效（cfg 每轮现读）；fail-open：异常按有限预算处理。
    """
    try:
        raw = (cfg_map or {}).get("cua_continue_budget_max")
        if raw is None:
            raw = cfg(plugin, "cua_continue_budget_max")
        unl = budget_unlimited(raw)
        was = bool(st.get("unlimited"))
        if unl:
            if not was:
                _log("info", "budget_unlimited on budget_max=%r（无上限：绝不因预算耗尽而停）", raw)
            st["unlimited"] = True
            st["budget"] = 0
        else:
            if was:
                st["budget"] = max(1, int(cfg(plugin, "cua_continue_budget_default")))
                _log("info", "budget_unlimited off budget_max=%r（恢复有限预算 budget=%d）",
                     raw, int(st.get("budget") or 0))
            st["unlimited"] = False
        return bool(st.get("unlimited"))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 宿主 core
_HOST = {}


def _host_api() -> dict:
    """绝对导入宿主 build_main_agent（与 PC astrbot_compat 同款多路径回退，不 import PC）。"""
    if _HOST.get("builder") is not None:
        return _HOST
    builder = None
    build_cfg = None
    for module_name in ("astrbot.core.astr_agent_runtime.main_agent",
                        "astrbot.core.astr_main_agent",
                        "astrbot.core.astr_main_agent.builder"):
        try:
            module = __import__(module_name, fromlist=("MainAgentBuildConfig", "build_main_agent"))
            build_cfg = getattr(module, "MainAgentBuildConfig")
            builder = getattr(module, "build_main_agent")
        except Exception:  # noqa: BLE001
            continue
        if callable(builder) and build_cfg is not None:
            break
    _HOST.update(builder=builder if callable(builder) else None, build_cfg=build_cfg)
    return _HOST


# --------------------------------------------- CUA 独立模型（内部续跑的 provider 接线）
#: 宿主 builder 是否接受 provider= 的缓存（按 builder 对象身份；老宿主无该参数时绝不传）。


def _supports_provider_kwarg(builder: Any) -> bool:
    """宿主 build_main_agent 是否接受 provider= 关键字（老宿主没有时返回 False）。

    新宿主签名见 astrbot/core/astr_agent_runtime/main_agent/builder.py:87-99（provider 可选，
    :119 不传时自己 select_chat_provider）。无法拿到签名时按「支持」处理，最坏由调用方兜底。
    """
    import inspect
    try:
        params = inspect.signature(builder).parameters
    except (TypeError, ValueError):
        return True
    return "provider" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _cua_route(route: dict | None = None) -> dict:
    """读 CUA 独立模型配置；任何异常都回退「宿主默认」（绝不阻断内部轮）。"""
    if isinstance(route, dict):
        return route
    try:
        from . import model_route
        got = model_route.resolve_model()
        return got if isinstance(got, dict) else {}
    except Exception:  # noqa: BLE001 - 配置解析失败 = 沿用宿主默认
        _log("debug", "cua_model route 解析失败（回退宿主默认）")
        return {}


def _cua_provider(plugin: Any, route: dict) -> Any:
    """按配置的 provider_id 取宿主 Provider 对象；空配置/取不到 -> None（宿主默认）。

    宿主 API：Context.get_provider_by_id(provider_id) —— **同步**方法，内部读
    provider_manager.inst_map（context.py:474-503），取不到时自身会记 warning 并返回 None。
    """
    provider_id = str(route.get("provider_id") or "").strip()
    if not provider_id:
        return None
    context = getattr(plugin, "context", None)
    getter = getattr(context, "get_provider_by_id", None)
    if not callable(getter):
        _log("warning", "cua_model provider 不可用 provider_id=%s why="
                        "context.get_provider_by_id 缺失（回退宿主默认）", provider_id)
        return None
    try:
        provider = getter(provider_id)
    except Exception as exc:  # noqa: BLE001 - 取不到只降级，绝不抛
        _log("warning", "cua_model provider 获取失败 provider_id=%s why=%s: %s（回退宿主默认）",
             provider_id, type(exc).__name__, exc)
        return None
    if provider is None:
        _log("warning", "cua_model provider 不存在 provider_id=%s（回退宿主默认）", provider_id)
        return None
    if not callable(getattr(provider, "text_chat", None)):
        _log("warning", "cua_model provider 非 chat 类型 provider_id=%s type=%s（回退宿主默认）",
             provider_id, type(provider).__name__)
        return None
    return provider


async def _invoke_builder(plugin: Any, api: dict, evt: Any, build_cfg: Any, req: Any,
                          *, route: dict | None = None) -> Any:
    """按 CUA 独立模型配置调用宿主 build_main_agent（离线单测入口）。

    三分支（用户口径）：
    1) 配置全空 ⇒ **与改造前完全一致**：kwargs 不出现 provider，req.model 不动，
       宿主自己 select_chat_provider（builder.py:119）。
    2) provider_id 配了且取到宿主 chat Provider ⇒ 传 provider=<Provider 对象>。
    3) 配了但取不到（无此 id / context API 缺失或抛错 / 非 chat 类型 / 老宿主无该参数）
       ⇒ warning（含 provider_id 与原因）+ 回退宿主默认，不传 provider，不抛异常。
    model_name：宿主支持 per-request 覆写（ProviderRequest.model，entities.py:221 →
    runner payload，tool_loop_agent_runner.py:769/730 → provider.text_chat(model=)；
    openai_source.py:1341 用 model or self.get_model()）⇒ 配了才写 req.model；
    绝不调 Provider.set_model（那是全宿主共享实例，会串会话）。
    temperature：宿主此路径无 per-request 入口（只有 provider_config 级 extra args，
    config/default.py:2403）⇒ 配了只记日志、不传参数。
    """
    route = _cua_route(route)
    provider_id = str(route.get("provider_id") or "").strip()
    model_name = str(route.get("model_name") or "").strip()
    temperature = route.get("temperature")
    provider = _cua_provider(plugin, route)
    if provider is not None and not _supports_provider_kwarg(api.get("builder")):
        _log("warning", "cua_model provider 已配置但宿主 builder 不支持 provider= 参数"
                        " provider_id=%s（回退宿主默认）", provider_id)
        provider = None
    if model_name:
        req.model = model_name
    if temperature is not None:
        _log("info", "cua_model temperature=%s 已配置但宿主 builder 无 per-request 覆写入口"
                     "（本轮不生效）", temperature)
    if provider_id or model_name or temperature is not None:
        _log("info", "cua_model route provider=%s name=%s temp=%s provider_wired=%s",
             provider_id or "-", model_name or "-",
             temperature if temperature is not None else "-", bool(provider is not None))
    kwargs = {"event": evt, "plugin_context": plugin.context,
              "config": build_cfg, "req": req}
    if provider is not None:
        kwargs["provider"] = provider
    return await api["builder"](**kwargs)


def _imports() -> dict | None:
    try:
        from .host_shim import (AstrMessageEvent, Plain, ProviderRequest, AstrBotMessage,
                                MessageMember, MessageSession, PlatformMetadata)  # P4b
        return {"event": AstrMessageEvent, "plain": Plain, "req": ProviderRequest,
                "msg": AstrBotMessage, "member": MessageMember,
                "session": MessageSession, "meta": PlatformMetadata}
    except Exception:  # noqa: BLE001
        _log("debug", "宿主类型导入失败（续跑不可用，fail-open）")
        return None


def _platform_meta(event: Any, session: Any = None) -> Any:
    try:
        meta = event.get_platform_metadata() if event is not None else None
    except Exception:  # noqa: BLE001
        meta = getattr(event, "platform_meta", None) if event is not None else None
    if meta is not None:
        return meta
    names = _imports()
    if names is None:
        return None
    try:
        pid = getattr(session, "platform_id", "") or "unknown"
        return names["meta"](name=pid, description="BL 自主续跑", id=pid)
    except Exception:  # noqa: BLE001
        return None


def _make_event(event: Any, umo: str, text: str, marker: int) -> Any:
    names = _imports()
    if names is None:
        return None
    session = names["session"].from_str(umo)
    message_obj = names["msg"]()
    message_obj.type = session.message_type
    message_obj.self_id = session.session_id
    message_obj.session_id = session.session_id
    message_obj.message_id = "bl_continue_%s" % uuid.uuid4().hex
    uid = str(umo).split(":")[-1] if ":" in str(umo) else session.session_id
    message_obj.sender = names["member"](user_id=uid, nickname="self")
    message_obj.message = [names["plain"](text)]
    message_obj.message_str = text
    message_obj.raw_message = text
    message_obj.timestamp = int(time.time())
    meta = _platform_meta(event, session)
    evt = names["event"](text, message_obj, meta, session.session_id)
    try:  # round20 缺陷1：盖上进程内管理员凭证（外部消息没有、也伪造不出这个属性）
        _admin_token.mark_internal_admin(evt)
    except Exception:  # noqa: BLE001
        pass
    try:
        evt.is_wake = True
        evt.set_extra("bl_continue_round", int(marker))
    except Exception:  # noqa: BLE001
        pass
    return evt


# ---------------------------------------------------------------- overlay 单真源
def _overlay_mod() -> Any:
    """取 viewport_overlay 实际使用的那份 overlay_daemon（模块双实例时以 sys.modules 真源为准）。"""
    try:
        import sys
        mod = sys.modules.get("overlay_daemon")
        if mod is not None and callable(getattr(mod, "state_active_fresh", None)):
            return mod
        try:
            from . import viewport_overlay as _vo  # type: ignore
            cand = getattr(_vo, "_daemon", None)
            if cand is not None and callable(getattr(cand, "state_active_fresh", None)):
                return cand
        except Exception:  # noqa: BLE001 - drill 单文件加载没有包上下文
            pass
        try:
            from . import overlay_daemon as _od  # type: ignore
        except Exception:  # noqa: BLE001
            from . import overlay_daemon as _od  # type: ignore  # P4b
        return _od
    except Exception:  # noqa: BLE001
        return None


def overlay_snapshot() -> tuple:
    """(活跃, t_begin 秒, t_last_action 秒)。只读、不写盘、异常按不活跃。"""
    try:
        mod = _overlay_mod()
        if mod is None:
            return False, 0.0, 0.0
        raw = {}
        try:
            read_json = getattr(mod, "_read_json", None)
            state_path = getattr(mod, "_state_path", None)
            if callable(read_json) and callable(state_path):
                got = read_json(state_path())
                if isinstance(got, dict):
                    raw = got
        except Exception:  # noqa: BLE001
            raw = {}
        active = bool(mod.state_active_fresh() or mod.active_for_hint())
        t_begin = float(raw.get("t_begin_ms") or 0.0) / 1000.0
        t_last = float(raw.get("t_last_action_ms") or 0.0) / 1000.0
        if not raw:
            try:
                st = mod.status() or {}
                t_begin = float(st.get("t_begin") or 0.0)
                t_last = float(st.get("t_last_action") or 0.0)
            except Exception:  # noqa: BLE001
                pass
        return active, t_begin, t_last
    except Exception:  # noqa: BLE001
        return False, 0.0, 0.0


def overlay_origin_tool() -> str:
    """r63 L2：当前 overlay 会话的「来源工具」。pc_* → pc 动作；bg 租约自有 → bg_*；未知返回空。

    只读、fail-open：daemon 不可用 / 来源不明一律空串（空串不做 origin 判据，绝不误杀）。
    bg 租约 renew 会把 daemon status 的 tool 刷成 bg_*（bg_lease.plan_tick）；
    只有「本租约拥有该 overlay 会话」时才算 bg 来源，避免 pc 任务里夹一个后台工具被误判。
    """
    try:
        mod = _overlay_mod()
        tool = ""
        if mod is not None:
            try:
                st = mod.status() or {}
                tool = str(st.get("tool") or "")
            except Exception:  # noqa: BLE001
                tool = ""
        if tool.startswith("pc_"):
            return tool
        owned = False
        try:
            bl = _bg_lease()
            fn = getattr(bl, "lease_owned", None) if bl is not None else None
            owned = bool(fn()) if callable(fn) else False
        except Exception:  # noqa: BLE001
            owned = False
        if owned and (not tool or tool.startswith("bg_")):
            return tool or "bg_lease"
        return ""
    except Exception:  # noqa: BLE001
        return ""


def _new_state(umo: str, t_begin: float, plugin: Any = None) -> dict:
    budget = int(cfg(plugin, "cua_continue_budget_default")) if plugin is not None \
        else int(DEFAULTS["cua_continue_budget_default"])
    budget_max = cfg(plugin, "cua_continue_budget_max") if plugin is not None \
        else DEFAULTS["cua_continue_budget_max"]
    unlimited = budget_unlimited(budget_max)
    return {
        "umo": umo, "t_begin": float(t_begin or time.time()),
        "budget": 0 if unlimited else budget,
        "budget_src": "unlimited" if unlimited else "default",
        "budget_max": budget_max, "unlimited": unlimited,
        "milestones": [], "milestones_done": [],
        "rounds_per": ROUNDS_PER_MILESTONE, "used": 0, "goal_pending": True,
        "stall": 0, "last_report_round": 0, "ended_explicit": False,
        # round26c：最近结束方式（explicit=她主动 pc_overlay_end；空=未结束/未知，按 idle 处理）
        "end_kind": "", "end_ts": 0.0,
        "ended_ok": False, "end_requested": False, "done_say_attempts": 0,
        # round26c：自维护活跃必须从建会话起就有时间戳
        "last_action_ts": time.time(), "started_ts": time.time(), "done_said": False,
        # round26：停滞分层自决计数（stall 判停滞 → recover 自决换方式 → 用尽才真停）
        "recover": 0, "recover_tries": 2,
        "recover_pending": False,
        # round25：续跑提示必须带「目标 + 动手指令 + 进度」；目标卡缺失时回退用户任务原文
        "goal_text": "", "user_task": "", "last_round_text": "", "last_prompt_len": 0,
        # r63 L1/L2/L4：会话归属（谁授权、哪一轮、什么来源）+ 空环境计数
        "origin_umo": str(umo or ""), "origin_turn": "", "origin_source": "auto",
        "origin_ts": 0.0, "origin_ttl": GOAL_INHERIT_TTL, "superseded": False,
        "empty_target": 0, "round_empty": False, "no_target_said": False,
    }


# ---------------------------------------------------------------- 会话生命周期
GOAL_INHERIT_TTL = 300.0  # 目标卡继承窗口：解析后 300s 内的重建才继承，更早视为上一会话


def _goal_is_parsed(st: Any) -> bool:
    """状态里是否已有解析好的目标卡（缺陷甲：overlay 新会话重建时不可丢）。"""
    try:
        return bool(st) and str(st.get("budget_src") or "") == "goal_card"             and not bool(st.get("goal_pending"))
    except Exception:  # noqa: BLE001
        return False


def rebuild_state(umo: str, t_begin: float, plugin: Any = None, *, where: str = "") -> dict:
    """overlay 新会话（t_begin 变了）时重建续跑状态：已解析目标卡按唯一规则继承。

    规则二选一，日志 rule= 写明选了哪条：
      inherit_goal —— 旧状态有 goal_card 且 goal_parsed_ts 距今 <= GOAL_INHERIT_TTL：
                      继承 budget/budget_src/milestones/rounds_per/goal_pending=False；
                      本会话计数（used/stall/报告/收尾位）仍然重置。
      fresh        —— 其余情况：默认预算 + goal_pending=True（等本轮目标卡）。
    """
    global _S
    fresh = _new_state(umo, t_begin, plugin)
    old = _S if isinstance(_S, dict) else {}
    rule = "fresh"
    age = -1.0
    # r63 L2：会话归属 + TTL —— origin 不是本 umo / 授权已失效 → 绝不继承目标（fresh 且清空）
    try:
        _ta = _task_auth()
        rec = _ta.auth_state(umo, now=time.time()) if (_ta is not None and umo) else {}
    except Exception:  # noqa: BLE001
        rec = {}
    _same_origin = (not str(old.get("origin_umo") or "")
                    or str(old.get("origin_umo") or "") == str(umo or ""))
    if _goal_is_parsed(old):
        try:
            age = time.time() - float(old.get("goal_parsed_ts") or 0.0)
        except Exception:  # noqa: BLE001
            age = 1e9
        if 0.0 <= age <= GOAL_INHERIT_TTL and _same_origin:
            for key in ("budget", "budget_src", "milestones", "rounds_per", "goal_pending",
                        "goal_text"):
                fresh[key] = old.get(key)
            fresh["goal_parsed_ts"] = old.get("goal_parsed_ts")
            if fresh.get("unlimited"):
                fresh["budget"] = 0  # round26：无上限时旧的有限预算值不能带回来
            rule = "inherit_goal"
    fresh["origin_umo"] = str(umo or old.get("origin_umo") or "")
    fresh["origin_ts"] = float((rec or {}).get("ts") or time.time())
    fresh["origin_turn"] = str((rec or {}).get("turn") or "")
    fresh["origin_source"] = str((rec or {}).get("source") or "auto")
    _S = fresh
    _log("info", "session_rebuild rule=%s where=%s old_t_begin=%.0f new_t_begin=%.0f "
                 "budget=%d milestones=%d goal_pending=%s goal_age=%.1fs old_used=%d",
         rule, where or "-", float(old.get("t_begin") or 0.0), float(t_begin or 0.0),
         int(fresh.get("budget") or 0), len(fresh.get("milestones") or []),
         bool(fresh.get("goal_pending")), age, int(old.get("used") or 0))
    _log("info", "pc_run_inherit rule=%s age=%.1fs origin_umo=%s source=%s",
         rule, age, str(fresh.get("origin_umo") or "-")[:30],
         str(fresh.get("origin_source") or "-"))
    return fresh


def session_begin(plugin: Any = None, tool: str = "") -> None:
    """操作态会话首次建立：初始化目标卡请求 + 默认预算。由 cua/main.py 的 overlay begin 调。"""
    global _S
    try:
        active, t_begin, _last = overlay_snapshot()
        if not active:
            # round26 缺陷一：pc_* 工具可能比 overlay begin 早 ~24ms 触发（实网
            # backend.log 19:08:51.361 session_begin_skip vs 19:08:51.385 fire=begin），
            # 时序竞态绝不能丢整场会话：pc_ 工具照常按工具时间戳建会话，后续动作对齐。
            if str(tool or "").startswith("pc_"):
                t_begin = time.time()
                _log("info", "session_begin reason=overlay_not_ready_yet tool=%s "
                             "t_begin=%.0f（pc_ 工具先到，仍建会话）", tool or "-", t_begin)
                rebuild_state("", t_begin, plugin,
                              where="session_begin tool=%s" % (tool or "-"))
                if _S is not None:
                    _S["overlay_pending"] = True
                return
            _log("info", "session_begin_skip why=overlay_inactive tool=%s", tool or "-")
            return
        if _S is not None and abs(float(_S.get("t_begin") or 0.0) - t_begin) < 1.0:
            _S["last_action_ts"] = time.time()
            _S["self_active_ts"] = _S["last_action_ts"]
            _log("info", "session_begin_skip why=same_session tool=%s t_begin=%.0f",
                 tool or "-", t_begin)
            return  # 同一会话，别重置已用轮次
        rebuild_state("", t_begin, plugin, where="session_begin tool=%s" % (tool or "-"))
    except Exception:  # noqa: BLE001 - 续跑初始化失败绝不影响 pc_* 工具
        pass


def session_end(reason: str = "", plugin: Any = None, event: Any = None) -> None:
    """pc_overlay_end 显式收尾：只标状态，收尾一句由续跑链在轮末统一说（避免工具内出站）。

    r73：删除交付看门狗等一切等待；收尾只记状态，不在工具内出站。
    """
    try:
        if _S is not None:
            # round20 缺陷2：这里只记「她请求收尾」；真正的结束标记要等 pc_overlay_end
            # 的成功工具结果被 observe_tool 看到才置（被门禁拒绝的调用绝不置真）。
            _S["end_requested"] = True
            _log("info", "session_end reason=%s used=%d/%d", reason or "-",
                 int(_S.get("used") or 0), int(_S.get("budget") or 0))
    except Exception:  # noqa: BLE001
        pass


async def _confirm_ask(plugin: Any, umo: str, task: str, *, key: str = "") -> tuple:
    """r63 L1.5：二次确认问句唯一出站口（core.proactive_say.confirm_ask → deliver）。"""
    try:
        try:
            from . import pc_outbound as proactive_say  # type: ignore
        except Exception:  # noqa: BLE001 - drill/独立加载
            from . import pc_outbound as proactive_say  # type: ignore
        fn = getattr(proactive_say, "confirm_ask", None)
        if not callable(fn):
            return False, "confirm_ask 不可用"
        # r73 门面断线（线上 pc_confirm_ask 5/5 ask_failed）：本调用点传入的 host 可能是
        # bound method（types.MethodType）或其它没有 context 的壳，confirm_ask → deliver →
        # facade_of 只从 host 自身的 context/plugin 属性找门面 ⇒ 取不到 context 就报
        # 「陪伴插件门面不在」。修法：有 context 的对象原样传（现状不变）；没有就解包
        # __self__，依次试它的 context / 它本尊；仍没有则维持原样（授权侧仍 fail-closed）。
        host = plugin
        if not getattr(host, "context", None):
            owner = getattr(host, "__self__", None)
            if owner is not None:
                host = getattr(owner, "context", None) or owner or host
        ok, why = await fn(host, umo, str(task or ""), key=str(key or ""))
        return bool(ok), str(why)
    except Exception as exc:  # noqa: BLE001 - 出站失败绝不影响已授权任务
        return False, "confirm_exc:%s" % type(exc).__name__


async def _pc_confirm_gate(plugin: Any, event: Any, umo: str) -> str:
    """r63 L1.5：该起 pc 链但未授权 → 先人格化二次确认，绝不起链（授权侧 fail-closed）。

    返回 'asked'（已问）/ 'dup'（同一消息不重复问）/ 'ask_failed'（问句没发出，仍不起链）/
    'void'（过期/问满/纠正超限，作废）/ 'none'（没有候选理解，按旧语义未授权）/ 'error'。
    """
    try:
        _ta = _task_auth()
        if _ta is None:
            return "none"          # 授权模块不在 → 与 L1 闸门一致 fail-open（旧行为）
        now = time.time()
        pend = _ta.pending_state(umo, now=now)
        if pend and not pend.get("valid"):
            _ta.drop_confirm(umo, why="ttl", now=now)
            _log("info", "pc_confirm_expire reason=ttl umo=%s", umo[:30])
            return "void"
        if not pend:
            cand = _ta.candidate_state(umo, now=now)
            if not cand:
                return "none"
            pend = _ta.begin_confirm(umo, now=now)
            if pend:
                _log("info", "pc_confirm_pending understanding=%r word=%s umo=%s",
                     str(pend.get("understanding") or "")[:60],
                     str(pend.get("word") or "-"), umo[:30])
        ask_n = int(pend.get("ask_count") or 0)
        if ask_n >= 2:
            _ta.drop_confirm(umo, why="ask_limit", now=now)
            _log("info", "pc_confirm_expire reason=ask_limit ask=%d umo=%s", ask_n, umo[:30])
            return "void"
        rec = _ta.ask_confirm(umo, msg_id=_turn_id(event), now=now)
        if not rec:
            return "void"
        if not rec.get("asked"):
            return "dup"
        task = str(rec.get("understanding") or "")
        ok, why = await _confirm_ask(
            plugin, umo, task,
            key="confirm:%d:%s" % (int(rec.get("ask_count") or 1),
                                   _turn_id(event) or time.time_ns()))
        _log("info", "pc_confirm_ask ask=%d ok=%s why=%s task=%r umo=%s",
             int(rec.get("ask_count") or 0), bool(ok), str(why)[:60], task[:40], umo[:30])
        if ok:
            return "asked"
        if str(why) == "persona_first":
            # 缺陷④：插件不再替人格发理解确认问句；问句交给她自己说。
            # 判定上仍算「已问」，由 _DENY_ASKED 指导模型下一句自己问用户（fail-closed 不变）。
            _log("info", "pc_confirm_defer ask=%d source=persona umo=%s",
                 int(rec.get("ask_count") or 0), umo[:30])
            return "asked_deferred"
        return "ask_failed"
    except Exception:  # noqa: BLE001
        _log("warning", "pc_confirm error auth_fail_closed")
        return "error"


_ACTION_UNDERSTANDING = {
    "pc_click": "去电脑上点一下",
    "pc_type": "在电脑上输入文字",
    "pc_key": "按快捷键操作电脑",
    "pc_flow": "在电脑上跑一段操作流程",
    "pc_drag": "在电脑上拖拽",
    "pc_scroll": "在电脑上滚动页面",
}
_DENY_ASKED = ("【先确认】动手之前先用你自己的一句话跟用户核对你的理解"
                "（自然说法，由你自己组织，别照抄固定话术）；等他回「好/确认」再动，说「不对」就改。"
                "这条之后不要再调用任何动作工具。")
_DENY_DUP = "【等你确认】这条我已经问过你了，你回一句「好」我就动；在那之前我不碰电脑。"
_DENY_FAIL = "【先确认】操作电脑前要先跟你确认；刚才那句没核对成功，我先不动。"
#: 第 3 批 B：L3 硬拒绝文案（命中即永远拒绝，不可被计划授权或连续执行开关越过）。
_DENY_HARD = ("【拒绝·不可逆】这条动作命中硬拒绝清单（%s）：无论是否已批准计划、"
              "无论连续执行开关是否打开，都不会执行。换一个不触碰不可逆操作的做法。")


async def l15_action_gate(plugin: Any, event: Any, umo: str, tool_name: str, *,
                          now: float = None, internal: bool = False,
                          plan_ctx: dict = None, payload: Any = None) -> str:
    """r65-A / 第 3 批：动作类 pc_* 的三层工具级闸。

    返回 "" 放行；非空 = 拒绝文案（直接返回给模型）。判据顺序（安全位只增不减）：
    - L3 硬拒绝（确定性关键词/正则）：命中即永远拒绝，internal / plan_scope /
      continuous_run 都不能越过；命中写 pc_hard_deny 可诊断日志；
    - 第 1 层 自动放行：只读 pc_screen_*/pc_sysinfo/pc_doctor，及内部续跑轮；
    - 第 2 层 授权后放行：计划执行期（plan_ctx）内、计划声明过的动作 + safety.continuous_run
      开 → 自动放行；scope 外/计划失效 → 回到请示（不走 continuous_run 旁路）；
      此外既有 explicit / explicit_continue / continuous_run 旁路保持原语义；
    - 未确认：有候选理解先问一次；没有候选则按「模型自己发起的动作」补候选再问。
    异常 fail-closed 拒绝；150s 过期由 pending_state 判作废，作废后重建候选再问一次
    （不死锁，也不会无声放行）。
    """
    name = str(tool_name or "")
    if not name.startswith("pc_"):
        return ""
    _ta = _task_auth()
    now = float(now if now is not None else time.time())
    # ---- L3 硬拒绝：最先判，任何授权/开关都不能越过 ----
    try:
        _hd = getattr(_ta, "hard_deny", None) if _ta is not None else None
        if callable(_hd):
            _hit = _hd(name, payload) or {}
            if _hit:
                _log("warning", "pc_hard_deny tool=%s rule=%s reason=%s evidence=%r umo=%s",
                     name, str(_hit.get("rule") or "-"), str(_hit.get("reason") or "-"),
                     str(_hit.get("evidence") or "")[:80], umo[:30])
                return _DENY_HARD % str(_hit.get("reason") or _hit.get("rule") or "危险动作")
    except Exception:  # noqa: BLE001
        _log("warning", "pc_hard_deny error fail_closed tool=%s", name)
        return _DENY_HARD % "硬拒绝判定异常"
    if internal:
        return ""
    if _ta is None:
        return ""    # 授权模块不在 → 与 L1/r63 语义一致 fail-open（旧行为）
    if name in getattr(_ta, "READONLY_TOOLS", frozenset()):
        return ""
    _auth = _ta.auth_state(umo, now=now) or {}
    _src = str(_auth.get("source") or "")
    # ---- 第 3 批 A：计划级一次审批。执行期（pc_plan_run 注入 plan_ctx）内只有
    # 计划声明过的动作放行；scope 外/计划失效 → 一律回到请示，且 continuous_run
    # 旁路在此不生效（防「批过一份计划就无限放行」）。
    _in_plan = isinstance(plan_ctx, dict) and bool(plan_ctx.get("plan_id"))
    if _in_plan:
        _pid = str(plan_ctx.get("plan_id") or "")
        _op = str(plan_ctx.get("op") or "")
        try:
            _pa_fn = getattr(_ta, "plan_action_allowed", None)
            _pa = (_pa_fn(umo, _pid, name, op=_op, now=now) if callable(_pa_fn)
                   else {"allowed": False, "reason": "no_plan_scope_api"})
        except Exception:  # noqa: BLE001
            _pa = {"allowed": False, "reason": "plan_scope_error"}
        if _pa.get("allowed") and continuous_run_enabled():
            _log("info", "pc_l15_gate allow source=plan_scope tool=%s op=%s plan_id=%s umo=%s",
                 name, _op or "-", _pid[-20:], umo[:30])
            return ""
        _log("info", "pc_l15_gate deny tool=%s gate=plan_scope reason=%s plan_id=%s umo=%s",
             name, str(_pa.get("reason") or "scope_denied"), _pid[-20:], umo[:30])
    if _src in ("explicit", "explicit_continue"):
        _log("info", "pc_l15_gate allow source=%s tool=%s umo=%s", _src, name, umo[:30])
        return ""
    # r76（P5-a）：连续执行开关。候选理解来自用户这条消息（word 非 model_action）
    # 且开关打开 → 用户已明确下达电脑任务，不再逐动作二次确认，直接放行让她做完。
    # 关闭时走下面原路径（有候选先问一次，仍是旧的「做一个动作问一次」）。
    if continuous_run_enabled() and not _in_plan:
        _cand0 = _ta.candidate_state(umo, now=now) or {}
        _word0 = str(_cand0.get("word") or "")
        if _word0 and _word0 != "model_action":
            _log("info", "pc_l15_gate allow source=continuous_run tool=%s word=%s umo=%s",
                 name, _word0, umo[:30])
            return ""
    _und = str(_LAST_USER_TEXT.get(umo) or "").strip()
    _word = _ACTION_UNDERSTANDING.get(name, "操作电脑")
    _seed_und = (("按你说的「%s」，" % _und[:60]) if _und else "") + _word
    _pend = _ta.pending_state(umo, now=now)
    if not _pend and not _ta.candidate_state(umo, now=now):
        _ta.seed_candidate(umo, understanding=_seed_und, word="model_action", now=now)
        _log("info", "pc_confirm_seed tool=%s understanding=%r umo=%s",
             name, _seed_und[:60], umo[:30])
    _gate = await _pc_confirm_gate(plugin, event, umo)
    if _gate == "void":
        _ta.seed_candidate(umo, understanding=_seed_und, word="model_action", now=now)
        _gate = await _pc_confirm_gate(plugin, event, umo)
    _log("info", "pc_l15_gate deny tool=%s gate=%s src=%s umo=%s",
         name, _gate, _src or "-", umo[:30])
    if _gate == "dup":
        return _DENY_DUP
    if _gate == "ask_failed":
        return _DENY_FAIL
    return _DENY_ASKED


def hard_deny_text(tool_name: str, payload: Any = None) -> str:
    """第 3 批 B：硬拒绝层的批处理入口（pc_batch 整批预检用）。

    命中返回拒绝文案（与闸门同一份 _DENY_HARD），未命中/模块缺失返回 ""。
    """
    try:
        _ta = _task_auth()
        fn = getattr(_ta, "hard_deny", None) if _ta is not None else None
        if not callable(fn):
            return ""
        hit = fn(str(tool_name or ""), payload) or {}
        if not hit:
            return ""
        _log("warning", "pc_hard_deny tool=%s rule=%s reason=%s evidence=%r",
             str(tool_name or ""), str(hit.get("rule") or "-"),
             str(hit.get("reason") or "-"), str(hit.get("evidence") or "")[:80])
        return _DENY_HARD % str(hit.get("reason") or hit.get("rule") or "危险动作")
    except Exception:  # noqa: BLE001
        return ""

# 只有运行中的批次强引用信号；停止后新批次绝不复用旧信号。
_batch_signals = weakref.WeakValueDictionary()


def batch_signal(event):
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if not umo:
        return asyncio.Event()
    return _batch_signals.setdefault((asyncio.get_running_loop(), umo), asyncio.Event())


def note_user_activity(event: Any) -> None:
    """用户新请求时间戳（BL/main.py on_llm_request 钩子转发）。用于「用户无新消息」判据。"""
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        getter = getattr(event, "get_extra", None)
        if callable(getter) and getter("bl_continue_round"):
            return  # 我们自己生成的内部轮：绝不把内部提示当成用户任务覆盖掉（round25）
        _LAST_USER[umo] = time.time()
        try:  # r64-A1：停止词放行审计要能对上具体消息（msg id 来自宿主 event，真实字段）
            _mid = _turn_id(event)
            if _mid:
                _LAST_USER_MSG[umo] = str(_mid)[:120]
        except Exception:  # noqa: BLE001
            pass
        _txt = str(getattr(event, "message_str", "") or "").strip()
        if _txt:
            if _batch_signals and re.fullmatch(
                    r"(?:请|先|快|马上|立刻)*(?:停|停下|停一下|停下来|暂停|停止|取消|结束|别动了|别操作了|我来接管|stop)"
                    r"(?:当前|本次)?(?:电脑操作|操作|任务|执行|批处理)?[吧了！!。\s]*", _txt, re.I):
                try:
                    current = asyncio.get_running_loop()
                except RuntimeError:
                    current = None
                for key, signal in list(_batch_signals.items()):
                    loop, origin = key
                    if origin == umo and not loop.is_closed():
                        _batch_signals.pop(key, None)
                        if loop is current:
                            signal.set()
                        else:
                            loop.call_soon_threadsafe(signal.set)
            _LAST_USER_TEXT[umo] = _txt[:500]
            if len(_LAST_USER_TEXT) > 200:
                _LAST_USER_TEXT.clear()
                _LAST_USER_TEXT[umo] = _txt[:500]
        # r63 L1/L1.5/L2：授权分类 + 二次确认回复 + 旧会话 supersede（fail-open）
        try:
            _ta = _task_auth()
            if _ta is not None:
                _prev = _ta.auth_state(umo, now=time.time())
                rec = _ta.note_user_turn(umo, _txt, msg_id=_turn_id(event),
                                         turn=_turn_id(event), now=time.time())
                _cf = str(rec.get("confirm") or "")
                _src = str(rec.get("source") or "")
                if _cf == "yes":
                    _log("info", "pc_confirm_yes source=%s understanding=%r umo=%s",
                         _src or "-", str(rec.get("understanding") or "")[:50], umo[:30])
                elif _cf == "no":
                    _log("info", "pc_confirm_no evidence=%r umo=%s", _txt[:50], umo[:30])
                    if isinstance(_S, dict) and str(_S.get("umo") or "") == umo:
                        _S["superseded"] = True
                elif _cf == "update":
                    _log("info", "pc_confirm_update understanding=%r umo=%s",
                         str(rec.get("understanding") or "")[:50], umo[:30])
                elif _cf == "ambiguous":
                    _log("info", "pc_confirm_ambiguous ask=%s umo=%s",
                         str(rec.get("ask_count") or ""), umo[:30])
                elif _cf == "expire":
                    _log("info", "pc_confirm_expire reason=%s umo=%s",
                         str(rec.get("expire_reason") or "-"), umo[:30])
                elif _src == "none" and _prev:
                    _log("info", "pc_run_skip why=user_new_topic umo=%s prev_source=%s",
                         umo[:30], str(_prev.get("source") or "-"))
                    if isinstance(_S, dict) and str(_S.get("umo") or "") == umo:
                        _S["superseded"] = True
                elif rec:
                    _log("info", "pc_auth_turn umo=%s source=%s word=%s evidence=%r turn=%s",
                         umo[:30], _src or "-", str(rec.get("word") or "-"),
                         str(rec.get("evidence") or "")[:50], str(rec.get("turn") or "-"))
        except Exception:  # noqa: BLE001
            _log("warning", "pc_auth error fail_open")
        # r71b（缺陷1）：把「含实质任务描述」的用户原文持久化供续跑继承；
        # 纯确认/应答/续跑词（嗯/好/继续吧…）与叫停词绝不覆盖真实任务原文。
        try:
            _rec = locals().get("rec")
            _rec = _rec if isinstance(_rec, dict) else {}
            _rec_word = str(_rec.get("word") or "")
            _rec_src = str(_rec.get("source") or "")
            if (bool(_txt) and not is_ack_text(_txt) and bool(_rec_word)
                    and not bool(_rec.get("stop")) and _rec_src != "explicit"):
                _LAST_TASK_TEXT[umo] = _txt[:500]
                if len(_LAST_TASK_TEXT) > 200:
                    _LAST_TASK_TEXT.clear()
                    _LAST_TASK_TEXT[umo] = _txt[:500]
                _log("info", "goal_task_persist word=%s evidence=%r source=%s umo=%s",
                     _rec_word[:20], _txt[:50], _rec_src or "-", umo[:30])
        except Exception:  # noqa: BLE001
            pass
        # r69（缺陷1b/1c）：用户叫停 → 立刻撤覆盖层 + 释放 bg 租约 + 作废 pending_confirm；
        # 非叫停消息行为不变（仍然只走原授权分类）。这里在 on_llm_request 同步钩子里，
        # 用户消息到达 ≤2s 内完成（PRE 实网要等 bg 宽限窗 89.2s，:54074）。
        try:
            _ta2 = _task_auth()
            if _ta2 is not None:
                _sfn = getattr(_ta2, "stop_word", None)
                _stop_w = str(_sfn(_txt) or "") if callable(_sfn) else ""
                if _stop_w:
                    user_stop_bypass(umo=umo, word=_stop_w, text=_txt, event=event)
                else:  # 1c：pending_confirm 超时/门面不可用也要有出口（不能永久挂住）
                    # r70（要求2）：非叫停消息 = 用户回到正常聊天/新指令 → 立刻解除叫停门
                    try:
                        _od = _overlay_mod()
                        _gc = getattr(_od, "stop_gate_clear", None) if _od is not None else None
                        if callable(_gc):
                            _gc(reason="user-message", umo=umo)
                    except Exception:  # noqa: BLE001
                        pass
                    _ps = getattr(_ta2, "pending_state", None)
                    _pend = _ps(umo) if callable(_ps) else {}
                    if isinstance(_pend, dict) and _pend and not _pend.get("valid"):
                        _dc = getattr(_ta2, "drop_confirm", None)
                        if callable(_dc):
                            _dc(umo, why="ttl")
                        _log("info", "pc_confirm_expire_cleanup reason=ttl umo=%s", umo[:30])
        except Exception:  # noqa: BLE001
            _log("warning", "pc_user_stop hook error fail_open")
        if len(_LAST_USER) > 200:
            _LAST_USER.clear()
            _LAST_USER[umo] = time.time()
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------ r64-A1：连续游玩（一直玩，不许自己收工）


def user_stop_info(umo: str) -> dict:
    """r64-A1 纯读：用户最近一条消息里有没有「叫停」词（唯一放行 pc_overlay_end 的依据）。

    返回 {"stop": bool, "word": 命中词, "note": 用户原文前 80 字, "msg_id": 消息 id}。
    数据来源是真实字段：_LAST_USER_TEXT（note_user_activity 写）/ _LAST_USER_MSG。
    """
    try:
        _ta = _task_auth()
        fn = getattr(_ta, "stop_word", None) if _ta is not None else None
        note = str(_LAST_USER_TEXT.get(str(umo or "")) or "")
        if callable(fn):
            w = str(fn(note) or "")
        else:  # 授权模块缺失时的兜底（同序：先续玩词再停词）
            low = note.lower()
            w = ""
            if not any(c in low for c in ("不要停", "别停", "一直玩")):
                for c in ("停了", "停下", "停", "不玩了", "结束", "收工", "退出", "别玩了"):
                    if c in low:
                        w = c
                        break
        return {"stop": bool(w), "word": w, "note": note[:80],
                "msg_id": str(_LAST_USER_MSG.get(str(umo or "")) or "")}
    except Exception:  # noqa: BLE001
        return {"stop": False, "word": "", "note": "", "msg_id": ""}


def continuous_active(umo: str = "") -> bool:
    """r64-A1：当前是否处于连续游玩（会话状态优先，其次授权模块的 mode 记录）。"""
    try:
        if isinstance(_S, dict) and _S.get("continuous"):
            return True
        _ta = _task_auth()
        fn = getattr(_ta, "continuous_of", None) if _ta is not None else None
        if callable(fn) and umo:
            return bool(fn(umo))
        return False
    except Exception:  # noqa: BLE001
        return False


def overlay_end_guard(umo: str, tool: str = "") -> dict:
    """r64-A1/r69：pc_overlay_end 闸。返回 {"refuse": bool, ...}。

    放行三条：① 用户最近一条消息命中停止词；② 非连续模式；
    ③ r69：tool=pc_overlay_end 属于纯清理工具（只撤提示、不产生新操作）→ 连续模式下也放行，
    但标 cleanup_only=True（调用方不得顺带 session_end —— 那才是 r64-A1 整场断掉的根因）。
    拒绝时计数并落审计键 pc_overlay_end_refused（防她反复刷调用）。
    """
    try:
        if not continuous_active(umo):
            return {"refuse": False, "reason": "not_continuous"}
        info = user_stop_info(umo)
        if info.get("stop"):
            _log("info", "pc_overlay_end_allow why=user_stop_word word=%s note=%r msg_id=%s",
                 str(info.get("word") or "-"), str(info.get("note") or "")[:60],
                 str(info.get("msg_id") or "-"))
            try:
                _ta = _task_auth()
                fn = getattr(_ta, "set_mode_off", None) if _ta is not None else None
                if not callable(fn):
                    fn = getattr(_ta, "_set_mode", None)
                if callable(fn):
                    fn(umo, "")
            except Exception:  # noqa: BLE001
                pass
            return {"refuse": False, "reason": "user_stop_word",
                    "word": str(info.get("word") or ""),
                    "note": str(info.get("note") or ""),
                    "msg_id": str(info.get("msg_id") or "")}
        # r72（缺陷·自退控制）：连续模式下 pc_overlay_end 一律**不放行**。
        # r69 的「纯清理工具放行」是个洞：main.py 的 pc_overlay_end 无条件
        # mod.end("explicit")，cleanup_only 只免 session_end —— 叠加层照样被真正结束，
        # 随后 done 钩子 done_skip why=overlay_explicit_end，整场退控
        # （r72 实网 backend.log 14:53:40.938 allow why=cleanup_tool → 14:53:42.383 done_skip）。
        # 唯一放行依据仍是用户叫停词（真叫停由 user_stop_bypass 在用户消息到达时立刻收尾）。
        if str(tool or "") == "pc_overlay_end":
            _log("info", "pc_overlay_end_denied why=continuous_cleanup_hole note=%r msg_id=%s",
                 str(info.get("note") or "")[:60], str(info.get("msg_id") or "-"))
        n = 0
        if isinstance(_S, dict):
            n = int(_S.get("overlay_end_refused") or 0) + 1
            _S["overlay_end_refused"] = n
            _S["overlay_end_refused_ts"] = time.time()
            _S["continuous"] = True
        _log("info", "pc_overlay_end_refused n=%d reason=continuous note=%r msg_id=%s "
                     "used=%d budget=%d",
             n, str(info.get("note") or "")[:60], str(info.get("msg_id") or "-"),
             int((_S or {}).get("used") or 0) if isinstance(_S, dict) else 0,
             int((_S or {}).get("budget") or 0) if isinstance(_S, dict) else 0)
        return {"refuse": True, "reason": "continuous", "count": n,
                "note": str(info.get("note") or ""),
                "msg_id": str(info.get("msg_id") or ""),
                "hint": "她还在连续玩（用户要求一直玩、只在轮末汇报），不许自己收工；"
                        "继续玩下一步，用户说停才结束。"}
    except Exception:  # noqa: BLE001 - 闸异常不得放行也不得崩：宁可按连续处理
        return {"refuse": True, "reason": "guard_error", "count": 0,
                "hint": "连续游玩闸异常，保持继续玩，不要自己收工。"}


# ------------------------------------------------ r69：用户叫停 → 立即撤覆盖层（旁路）
_STOP_DONE = {}   # umo -> msg_id（同一消息重复到达不重复撤，幂等）


def _bg_lease_mod() -> Any:
    """懒解析 bg_lease（包内/同目录/sys.modules 兜底；失败返回 None）。"""
    try:
        from . import bg_lease as _bg  # type: ignore
        return _bg
    except Exception:  # noqa: BLE001 - drill 单文件加载没有包上下文
        pass
    try:
        from . import bg_lease as _bg  # type: ignore  # P4b
        return _bg
    except Exception:  # noqa: BLE001
        return None


def user_stop_bypass(umo: str = "", word: str = "", text: str = "",
                     event: Any = None, plugin: Any = None) -> dict:
    """r69（缺陷1b/1c）：用户叫停 → **立刻**结束覆盖层会话，绕过连续游玩闸。

    只做清理（等价 pc_overlay_end 的 end 语义）：end 覆盖层 + 释放 bg 租约（停止续命）
    + 作废 pending_confirm + 解除连续模式 + 标记会话收尾；**不触发任何其他 PC 动作**，
    也不出站说话（禁止给用户发消息）。≤2s 内完成（daemon.end 是同步 state 写 + 杀 helper）。
    """
    out = {"ok": False, "word": word, "ended": False, "bg_released": False,
           "pending_dropped": False, "stop_gate": False, "skipped": ""}
    try:
        umo = str(umo or "")
        mid = str(_LAST_USER_MSG.get(umo) or "")[:120] if umo else ""
        if umo and mid and _STOP_DONE.get(umo) == mid:
            out["skipped"] = "dup"
            return out
        if umo and mid:
            _STOP_DONE[umo] = mid
            if len(_STOP_DONE) > 200:
                _STOP_DONE.clear()
                _STOP_DONE[umo] = mid
        _ta = _task_auth()
        if _ta is not None:
            dc = getattr(_ta, "drop_confirm", None)
            if callable(dc):
                try:
                    out["pending_dropped"] = bool(dc(umo, why="user_stop"))
                except Exception:  # noqa: BLE001
                    pass
            off = getattr(_ta, "set_mode_off", None)
            if callable(off):
                try:
                    off(umo)
                except Exception:  # noqa: BLE001
                    pass
            else:
                sm = getattr(_ta, "_set_mode", None)
                if callable(sm):
                    try:
                        sm(umo, "")
                    except Exception:  # noqa: BLE001
                        pass
        if isinstance(_S, dict) and (not umo or str(_S.get("umo") or "") == umo):
            _S["superseded"] = True
            _S["continuous"] = False
            _S["end_requested"] = True
            _S["end_reason"] = "user-stop"
        mod = _overlay_mod()
        # r70（要求1）：先落「用户已叫停」持久门，再撤窗口——堵住同轮后续工具 begin / renew 复活
        gate_fn = getattr(mod, "stop_gate_set", None) if mod is not None else None
        if callable(gate_fn):
            try:
                out["stop_gate"] = bool(gate_fn("user-stop", umo=umo, word=word))
            except Exception:  # noqa: BLE001
                out["stop_gate"] = False
        end_fn = getattr(mod, "end", None) if mod is not None else None
        if callable(end_fn):
            try:
                out["ended"] = bool(end_fn("user-stop"))
            except Exception:  # noqa: BLE001
                pass
        _bg = _bg_lease_mod()
        rel = getattr(_bg, "release", None) if _bg is not None else None
        if callable(rel):
            try:
                out["bg_released"] = bool(rel("user-stop"))
            except Exception:  # noqa: BLE001
                pass
        try:
            session_end("user-stop", plugin=plugin, event=event)
        except Exception:  # noqa: BLE001
            pass
        _log("info", "pc_user_stop_bypass word=%s overlay_end=%s bg_release=%s "
                     "stop_gate=%s pending_dropped=%s note=%r msg_id=%s umo=%s",
             word or "-", out["ended"], out["bg_released"], out["stop_gate"],
             out["pending_dropped"],
             str(text or "")[:60], mid or "-", umo[:30])
        out["ok"] = True
    except Exception:  # noqa: BLE001
        _log("warning", "pc_user_stop_bypass error fail_open")
    return out


def continuous_setup(plugin: Any, st: dict, auth: dict = None) -> bool:
    """r64-A1：把状态标成连续游玩（轮次近似无限 + 6h 保险 + 每 N 轮汇报）。

    只在用户话里含连续游玩词时生效；返回是否处于连续模式。任何异常不影响起链。
    """
    try:
        if not isinstance(st, dict):
            return False
        _auth = auth if isinstance(auth, dict) else {}
        _ta = _task_auth()
        mode = str(_auth.get("mode") or "")
        if not mode and _ta is not None:
            fn = getattr(_ta, "continuous_of", None)
            if callable(fn):
                mode = str((fn(str(st.get("umo") or "")) or {}).get("mode") or "")
        if mode != "continuous" and _ta is not None:
            try:
                _umo = str(st.get("umo") or _auth.get("umo") or "")
                _txt = str(_LAST_USER_TEXT.get(_umo) or "")
                fnc = getattr(_ta, "is_continuous", None)
                if callable(fnc) and _txt and fnc(_txt):
                    mode = "continuous"
            except Exception:  # noqa: BLE001
                pass
        if mode != "continuous":
            return False
        now = time.time()
        budget_cap = int(cfg(plugin, "cua_continue_continuous_budget") or 400)
        max_sec = float(cfg(plugin, "cua_continue_continuous_max_sec") or 21600)
        was = bool(st.get("continuous"))
        st["continuous"] = True
        st["continuous_since"] = float(st.get("continuous_since") or now)
        st["continuous_budget"] = budget_cap
        st["continuous_deadline_ts"] = float(st.get("continuous_deadline_ts") or (now + max_sec))
        # 近似无限：预算只放大不缩小（绝不把 unlimited=0 的哨兵改回有限）
        if not bool(st.get("unlimited")):
            st["budget"] = max(int(st.get("budget") or 0), budget_cap)
            st["budget_src"] = "continuous"
        if not was:
            _log("info", "continuous_on budget=%d max_sec=%.0fs deadline=%.0f umo=%s "
                         "max_sec_left=%.0fs",
                 budget_cap, max_sec, float(st["continuous_deadline_ts"]),
                 str(st.get("umo") or "-")[:30],
                 float(st["continuous_deadline_ts"]) - now)
        return True
    except Exception:  # noqa: BLE001
        return False


def _overlay_ended_after(ts: float) -> bool:
    """r52（要求5）：叠加层是否在 ts 之后「真的结束」——state.json mode!=active 且 t_ms>ts。

    修 overlay_self_active 假阳性（r50 取证实网：01:22:23.696 overlay 已 end，
    01:22:36.969 仍打 overlay_self_active on last_action_age=20.0s）。
    只读、不写盘；拿不到 daemon / state.json 一律 False（保持旧语义，drill 单文件加载不受影响）。
    """
    try:
        if float(ts or 0.0) <= 0.0:
            return False
        mod = _overlay_mod()
        if mod is None:
            return False
        read_json = getattr(mod, "_read_json", None)
        state_path = getattr(mod, "_state_path", None)
        if not (callable(read_json) and callable(state_path)):
            return False
        raw = read_json(state_path())
        if not isinstance(raw, dict) or str(raw.get("mode") or "") == "active":
            return False
        t_ms = float(raw.get("t_ms") or 0.0)
        return t_ms > 0.0 and t_ms > float(ts) * 1000.0
    except Exception:  # noqa: BLE001
        return False


def self_active(st: Any, now: float = None, ttl: float = SELF_ACTIVE_TTL) -> bool:
    """round26 缺陷二：叠加层 inactive 但自维护的最后 pc_ 动作仍在有效期内 → 视为在操作。

    纯函数、fail-open；叠加层空闲收尾只影响视效，不再作为「是否在操作」的唯一依据。
    r52：叠加层若在最后一次动作之后已显式/空闲结束，就不再算「自维护活跃」（修假阳性）。
    """
    try:
        if not isinstance(st, dict):
            return False
        ts = float(st.get("last_action_ts") or st.get("self_active_ts") or 0.0)
        if ts <= 0:
            return False
        if _overlay_ended_after(ts):
            return False
        return ((now if now is not None else time.time()) - ts) <= float(ttl)
    except Exception:  # noqa: BLE001
        return False


def observe_tool(plugin: Any, event: Any, tool: Any, tool_result: Any = None) -> None:
    """pc_* 工具结果：为续跑轮统计动作数 / screen_changed / pc_overlay_end（机械判据）。"""
    try:
        getter = getattr(event, "get_extra", None)
        marker = getter("bl_continue_round") if callable(getter) else None
        name = str(getattr(tool, "name", None) or getattr(tool, "__name__", "") or "")
        if not name.startswith("pc_"):
            return
        if not tool_result_ok(tool_result):
            # round20 缺陷2：被拒/失败的工具调用不算动作、不算变化、更不能置 ended
            _log("info", "tool_denied_or_failed n=%s tool=%s", marker, name)
            return
        # r63 L1：本轮成功调用 pc_* = tool_call 软授权（失败/被拒绝的调用已在上面 return）
        try:
            _ta = _task_auth()
            _umo = str(getattr(event, "unified_msg_origin", "") or "")
            if _ta is not None and _umo:
                _rec = _ta.note_tool_call(_umo, name, True, turn=_turn_id(event),
                                          now=time.time())
                if _rec and str(_rec.get("source") or "") in (
                        "explicit", "explicit_continue", "tool_call"):
                    _log("info", "pc_auth_grant source=tool_call tool=%s umo=%s",
                         name, _umo[:30])
        except Exception:  # noqa: BLE001
            _log("warning", "pc_auth error fail_open")
        if _S is not None and name == "pc_overlay_end":
            # round26c：显式结束必须等于停——记下结束方式，done 钩子区分 explicit / idle
            _S["end_kind"] = "explicit"
            _S["end_ts"] = time.time()
        if not marker or _S is None:
            return
        _S["round_actions"] = int(_S.get("round_actions") or 0) + 1
        text = _tool_text(tool_result)
        # r63 L4：0 窗口/0 控件 = 无目标信号（有窗口/控件才算目标存在）
        _sig = empty_target_signal(text)
        if _sig == "empty":
            _S["round_empty"] = True
        elif _sig == "targets":
            _S["round_empty"] = False
        if '"screen_changed": true' in text or '"screen_changed":true' in text:
            _S["round_changed"] = True
        if name == "pc_overlay_end":
            _S["round_ended"] = True
            _S["ended_ok"] = True  # round20 缺陷2：只有成功返回才算真结束
    except Exception:  # noqa: BLE001 - 统计失败绝不影响工具链
        pass


_EMPTY_TARGET_RE = re.compile(
    r'"window_count"\s*:\s*0\b|"count"\s*:\s*0\b|"windows"\s*:\s*\[\s*\]'
    r'|"elements"\s*:\s*\[\s*\]', re.I)
_TARGETS_RE = re.compile(
    r'"window_count"\s*:\s*[1-9]\d*|"count"\s*:\s*[1-9]\d*|"windows"\s*:\s*\[\s*\{', re.I)


def empty_target_signal(text: Any) -> str:
    """r63 L4 纯函数：'empty'=0 窗口/0 控件；'targets'=有窗口/有控件；''=无信号。"""
    try:
        t = str(text or "")
        if not t:
            return ""
        if _TARGETS_RE.search(t):
            return "targets"
        if _EMPTY_TARGET_RE.search(t):
            return "empty"
        return ""
    except Exception:  # noqa: BLE001
        return ""


def _tool_text(tool_result: Any) -> str:
    if tool_result is None:
        return ""
    if isinstance(tool_result, str):
        return tool_result
    if isinstance(tool_result, dict):
        try:
            return json.dumps(tool_result, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return str(tool_result)
    structured = getattr(tool_result, "structuredContent", None)
    if isinstance(structured, dict):
        try:
            return json.dumps(structured, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return str(structured)
    parts = []
    for part in list(getattr(tool_result, "content", None) or []):
        text = getattr(part, "text", None)
        if text is None and isinstance(part, dict):
            text = part.get("text")
        if text:
            parts.append(str(text))
    return "\n".join(parts)


_GUARD_TEXTS = ("只对管理员开放", "电脑助手还没启用", "只能在私聊里用", "未启用")


def _payload_ok(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return True
    if payload.get("ok") is False:
        return False
    if payload.get("ok") is True:
        return True
    if "error" in payload and not payload.get("ok", False):
        return False
    return True


def tool_result_ok(tool_result: Any) -> bool:
    """工具结果是否真的成功（round20 缺陷2）：被门禁拒绝的调用一律不算。

    AstrBot 的 llm_tool 拒绝是「返回一句文案」而不是异常，所以必须按内容判：
    门禁文案 -> 失败；JSON 里 ok=false / error -> 失败；MCP isError -> 失败；
    其余（合法 JSON / pc_sysinfo 这类纯文本）按成功。判定本身异常按失败（绝不自欺）。
    """
    try:
        if tool_result is None:
            return False
        if getattr(tool_result, "isError", False) is True:
            return False
        if isinstance(tool_result, str):
            text = tool_result.strip()
            if not text:
                return False
            if any(mark in text for mark in _GUARD_TEXTS):
                return False
            try:
                payload = json.loads(text)
            except (ValueError, TypeError):
                return True  # 纯文本成功（pc_sysinfo 等）
            return _payload_ok(payload)
        if isinstance(tool_result, dict):
            return _payload_ok(tool_result)
        structured = getattr(tool_result, "structuredContent", None)
        if isinstance(structured, dict):
            if getattr(tool_result, "isError", False) is True:
                return False
            return _payload_ok(structured)
        parts = []
        for part in list(getattr(tool_result, "content", None) or []):
            text = getattr(part, "text", None)
            if text is None and isinstance(part, dict):
                text = part.get("text")
            if text:
                parts.append(str(text))
        if not parts:
            return False
        return tool_result_ok("".join(parts))
    except Exception:  # noqa: BLE001 - 判定失败按「不成功」处理
        return False


# ---------------------------------------------------------------- 纯函数（离线单测对象）
def parse_goal_card(text: str, default_budget: int = 12, budget_max: int = 24):
    """宽松解析一行目标卡：#GOAL budget=12 r=3 milestones=1)甲 2)乙 3)丙。

    - budget 显式给则用（夹到 1..budget_max）；没给则 = 里程碑数 x r（r 默认 3）
    - 里程碑用 1)/1./1、 编号切分；解析不到目标卡返回 None（调用方用默认预算）
    """
    try:
        m = GOAL_RE.search(str(text or ""))
        if not m:
            return None
        line = (m.group(1) or "").splitlines()[0] if (m.group(1) or "").strip() else ""
        budget = _kv_int(line, "budget")
        r = _kv_int(line, "r") or _kv_int(line, "per") or ROUNDS_PER_MILESTONE
        r = max(1, min(int(r), 8))
        milestones = []
        mm = re.search(r"milestones?\s*[=:]\s*(.+)$", line, re.I)
        if mm:
            rest = mm.group(1)
            parts = re.split(r"(?:^|[\s,;；，])[0-9]{1,2}\s*[)）.、]\s*", rest)
            milestones = [p.strip(" ,;；，。") for p in parts if p and p.strip(" ,;；，。")]
        if budget is None and milestones:
            budget = len(milestones) * r
        if budget is None:
            budget = int(default_budget)
        if int(budget_max) > 0:
            budget = max(1, min(int(budget), int(budget_max)))
        else:  # round26：budget_max<=0 = 不限制轮次；目标卡预算只作参考、不再夹上限
            budget = max(1, int(budget))
        return {"budget": budget, "milestones": milestones, "rounds_per": r,
                "explicit_budget": _kv_int(line, "budget") is not None}
    except Exception:  # noqa: BLE001
        return None


def _kv_int(line: str, key: str):
    try:
        m = re.search(r"\b%s\s*=\s*([0-9]{1,4})\b" % re.escape(key), line, re.I)
        return int(m.group(1)) if m else None
    except Exception:  # noqa: BLE001
        return None


def milestone_marks(text: str) -> list:
    """她输出的 #MILESTONE 2 / #DONE 2 标记 → 已完成里程碑编号（1 基）。"""
    try:
        return sorted({int(x) for x in MILESTONE_RE.findall(str(text or ""))})
    except Exception:  # noqa: BLE001
        return []


# ------------------------------------------------ r71b：确认词守卫 / 目标任务原文
# 缺陷1（上一轮注意力框取证 §3）：目标卡缺失时回退「最近用户消息」，而最近一条是确认语
# 「嗯，好」→ 4 轮续跑拿确认语当目标、actions=0、stop why=stalled_after_recover。修法：
#   1) 纯确认/应答/续跑词永不成为/覆盖真实任务原文（is_ack_text 守卫 + 持久化字典）；
#   2) 目标回退顺序 = 持久化任务原文 > 非确认词的最后用户消息，并落 goal_source 审计。
_ACK_TOKENS = frozenset((
    "嗯", "嗯嗯", "嗯好", "好", "好的", "好嘞", "好哒", "行", "行的", "可以", "可以了",
    "对", "对的", "是", "是的", "确认", "确定", "没问题", "收到", "明白", "ok", "okay",
    "继续", "继续吧", "接着来", "接着", "继续玩", "继续下", "来吧", "走", "开吧",
    "开始吧", "上吧", "嗯嗯好",
))
_PUNCT_RE = re.compile(r"[\s,，。.、!！?？~～…:：;；()（）\[\]【】《》<>]+")
_ACK_RE = re.compile(r"(?:嗯|好|行|对|是|可以|ok){1,4}")


def is_ack_text(text: Any) -> bool:
    """r71b：纯确认/应答/续跑词判定（这类消息绝不能成为/覆盖任务目标）。纯函数、fail-safe。"""
    try:
        raw = str(text if text is not None else "").strip()
        if not raw:
            return True
        core = _PUNCT_RE.sub("", raw).lower()
        if not core:
            return True
        if len(core) > 12:
            return False
        return core in _ACK_TOKENS or bool(_ACK_RE.fullmatch(core))
    except Exception:  # noqa: BLE001
        return False


def resolve_user_task(umo: str, st: Any = None) -> tuple:
    """r71b：续跑目标文本回退解析（缺陷1）。

    顺序：状态里已持久化的非确认任务原文 > 模块级持久化任务原文（_LAST_TASK_TEXT）
          > 非确认词的最后一条用户消息（_LAST_USER_TEXT）。
    返回 (文本, 来源)，来源 ∈ persisted|last_task|none；同时落 goal_source= 审计日志。
    """
    src = "none"
    text = ""
    try:
        state = st if isinstance(st, dict) else {}
        keys = []
        for k in (str(umo or ""), str(state.get("umo") or "")):
            if k and k not in keys:
                keys.append(k)
        cur = str(state.get("user_task") or "").strip()
        if cur and not is_ack_text(cur):
            text, src = cur, "persisted"
        if not text:
            for k in keys:
                cand = str(_LAST_TASK_TEXT.get(k) or "").strip()
                if cand and not is_ack_text(cand):
                    text, src = cand, "persisted"
                    break
        if not text:
            for k in keys:
                cand = str(_LAST_USER_TEXT.get(k) or "").strip()
                if cand and not is_ack_text(cand):
                    text, src = cand, "last_task"
                    break
    except Exception:  # noqa: BLE001
        text, src = "", "none"
    try:
        _log("info", "goal_source=%s user_task=%r goal_text_present=%s umo=%s",
             src, text[:60],
             bool((st or {}).get("goal_text")) if isinstance(st, dict) else False,
             str(umo or "")[:30])
    except Exception:  # noqa: BLE001
        pass
    return text, src


def decide(now: float, st: dict, *, enabled_flag: bool, overlay_active: bool,
           last_action_ts: float, user_ts: float, trigger_ts: float,
           last_end_ts: float, first: bool, cfg_map: dict = None,
           self_active_flag: bool = False, grace_sec: float = 0.0,
           origin_umo: str = "", origin_ts: float = 0.0, origin_ttl: float = 0.0,
           superseded: bool = False, origin_tool: str = "",
           explicit_continue: bool = False) -> dict:
    """r73：该不该接续（纯函数）。等待语义已全部删除——不返回 wait、无冷却/窗口/停滞自停。

    只回答「该不该」；「现在能不能注入」由 inject_allowed 独立判定（游玩流动中禁止）。
    参数 last_action_ts/last_end_ts/grace_sec/first 为兼容旧调用保留，判据不再使用。
    """
    cm = cfg_map or DEFAULTS
    try:
        if not enabled_flag:
            return {"go": False, "why": "disabled"}
        if bool(superseded) or bool(st.get("superseded")) \
                or str(st.get("end_reason") or "") == "user-stop" \
                or bool(st.get("ended_explicit")):
            return {"go": False, "why": "user_stop"}
        if not overlay_active and not self_active_flag and not bool(explicit_continue):
            return {"go": False, "why": "overlay_inactive"}
        if origin_umo and str(st.get("umo") or "") and str(origin_umo) != str(st.get("umo") or ""):
            return {"go": False, "why": "origin_mismatch"}
        if float(origin_ts or 0.0) > 0.0 and float(origin_ttl or 0.0) > 0.0 \
                and (now - float(origin_ts)) > float(origin_ttl):
            return {"go": False, "why": "session_expired"}
        if origin_tool and not str(origin_tool).startswith("pc_"):
            if str(st.get("origin_source") or "") not in ("explicit", "explicit_continue",
                                                          "tool_call"):
                return {"go": False, "why": "not_pc_origin"}
        if user_ts and user_ts > trigger_ts:
            return {"go": False, "why": "user_new_message"}
        used = int(st.get("used") or 0)
        budget = int(st.get("budget") or cm.get("cua_continue_budget_default", 12))
        if not bool(st.get("unlimited")) and used >= budget:
            return {"go": False, "why": "budget_done"}
        _ig = inject_allowed(now, st, cm)  # r73：游玩流动中绝不注入（why=inject_skip:playing）
        if not _ig["go"]:
            return {"go": False, "why": "inject_skip:%s" % _ig["why"]}
        return {"go": True, "why": "go"}
    except Exception:  # noqa: BLE001
        return {"go": False, "why": "error"}


def play_quiet_sec(cfg_map: dict = None) -> float:
    """r73：游玩流动判定窗口（秒）；越久越保守，默认 90s。"""
    cm = cfg_map or DEFAULTS
    try:
        return max(1.0, float(cm.get("cua_continue_play_quiet_sec", 90) or 90))
    except Exception:  # noqa: BLE001
        return 90.0


def inject_allowed(now: float, st: dict, cfg_map: dict = None) -> dict:
    """r73：接续/重规划轮的唯一注入闸（纯函数，不改状态）。

    她正在实际操作（pc 动作在 play_quiet_sec 内仍在流动）时绝不注入——不重启回合、
    不改目标、不打断工具链；只有真停下、任务未完成、用户未叫停才允许接续一轮。
    返回 {go, why}，why ∈ playing/user_stop/done/idle/no_state/error。
    """
    cm = cfg_map or DEFAULTS
    try:
        if not st:
            return {"go": False, "why": "no_state"}
        if bool(st.get("superseded")) or bool(st.get("ended_explicit")) \
                or str(st.get("end_reason") or "") == "user-stop":
            return {"go": False, "why": "user_stop"}
        if bool(st.get("done")):
            return {"go": False, "why": "done"}
        last = float(st.get("last_action_ts") or 0.0)
        if last > 0.0 and (float(now) - last) < play_quiet_sec(cm):
            return {"go": False, "why": "playing"}
        return {"go": True, "why": "idle"}
    except Exception:  # noqa: BLE001
        return {"go": False, "why": "error"}


SAY_INSTRUCTION = (
    chr(10) + chr(10) + "#SAY 反馈（必须做）：这一轮结束时，在回复的最后单独一行写"
    "「#SAY <一句话>」，用你自己的口吻、第一人称，一句话说清这一轮你在做什么、做到哪一步、"
    "卡在哪、或者做完了；不超过 40 个字，口语化，不要引号、不要解释、不要换行、不要写工具名。"
    "这一行只用于给最近的人发一句即时反馈，不计入任务正文；它必须是你回复的最后一行。"
)


def build_prompt(st: dict, round_no: int, goal_pending: bool) -> str:
    return _build_prompt_base(st, round_no, goal_pending) + SAY_INSTRUCTION


def _build_prompt_base(st: dict, round_no: int, goal_pending: bool) -> str:
    """续跑轮 prompt（round25）：必须含 目标 + 明确动手指令 + 当前进度 三部分。

    - 目标：优先目标卡原文（goal_text）；目标卡缺失时回退最近一次用户任务原文（user_task）；
      两者都缺才退化为「按上一轮动作继续推进」，绝不发空提示。
    - 动手指令：明确要求「继续执行下一步、需要动手就用电脑工具、不要只回一句话」。
    - 进度：已用轮次 / 未完成与已完成里程碑 / 上一轮收尾文本摘要（已完成到哪一步）。
    """
    used = int(st.get("used") or 0)
    budget = int(st.get("budget") or 0)
    ms = list(st.get("milestones") or [])
    done = set(int(x) for x in (st.get("milestones_done") or []))
    pending = [("(%d) %s" % (i + 1, name)) for i, name in enumerate(ms) if (i + 1) not in done]
    pending_text = "；".join(pending) if pending else ("（未给出里程碑，按目标整体判断）" if not ms else "（全部完成）")
    done_text = "；".join("%s(#%d)" % (ms[i - 1], i) for i in sorted(done) if 1 <= i <= len(ms))
    goal_text = str(st.get("goal_text") or "").strip()
    user_task = str(st.get("user_task") or "").strip()
    # r71b（缺陷1）：纯确认/应答词绝不能当目标（历史状态可能已被 PRE 逻辑污染）→ 按缺失处理
    if user_task and is_ack_text(user_task):
        user_task = ""
    last_round_text = str(st.get("last_round_text") or "").strip()
    lines = [
        "【接着来·第 %d 轮】接着刚才的操作继续，用户没有叫停。" % round_no,
    ]
    # (a) 目标：目标卡原文 > 最近用户任务原文；两者都缺才显式说明
    if goal_text:
        lines.append("目标：%s。" % goal_text[:300])
    elif user_task:
        lines.append("目标（目标卡缺失，回退最近用户任务原文）：%s。" % user_task[:300])
    else:
        lines.append("目标：未记录（目标卡与用户任务文本都缺失），按上一轮动作继续推进。")
    # 进度：已用/预算、未完成里程碑、已完成到哪一步
    unlimited = bool(st.get("unlimited")) or budget <= 0
    if unlimited:
        lines.append("进度：已用 %d 轮（不限轮次）；未完成里程碑：%s。" % (used, pending_text))
    else:
        lines.append("进度：已用 %d/%d 轮；未完成里程碑：%s。" % (used, budget, pending_text))
    if done_text:
        lines.append("已完成里程碑：%s。" % done_text)
    if last_round_text:
        lines.append("上一轮你的收尾原文：%s" % last_round_text[:160])
    # round26：停滞分层——下一轮带「自决换方式」指令（不直接进待命）
    if st.get("recover_pending"):
        _tries = int(st.get("recover_tries") or 0)
        lines += [
            "【停滞自决·第 %d 次】上一轮连续 %d 轮既没有新的电脑动作、画面也没有变化；"
            "按旧逻辑这就要停了，现在先由你自己决定换一种最合适的方式继续。"
            % (int(st.get("recover") or 1), int(st.get("stall") or 0)),
            "本轮必须产生至少一个真实动作：先重新读屏确认当前界面，再换手段"
            "（换元素 ref/坐标、滚动、键盘操作、换工具），不要重复同样参数；"
            "若确实卡住，就明确写出「卡住：<卡在哪一步>」并调用 pc_overlay_end 结束。",
        ]
        if _tries:
            lines.append("这是第 %d/%d 次自决；再没有推进就会真正停下并如实告诉用户卡点。"
                         % (int(st.get("recover") or 1), _tries))
    # (b) 明确的继续指令：动手、用电脑工具、不要只回一句话
    lines += [
        "继续执行下一步，不要只回一句话：需要动手就用电脑工具"
        "（pc_screen(action=look/elements) / pc_click / pc_type / pc_key 等）"
        "把剩下的做完，每步 看→做→验证；连续 2 次 screen_changed=false 就换手段"
        "（换 ref/坐标、滚动、键盘、重新读屏），禁止同参数重复。",
        "不要给用户发任何消息、不要解释过程。真做完就调用 pc_overlay_end 并只回一行「已完成」；"
        "确实卡住就回一行「卡住：<一句原因>」，不要空转。",
    ]
    return "\n".join(lines)


def stall_plan(st: dict, cfg_map: dict = None) -> dict:
    """r73：停滞不再自行退出控制（空转超时自停路径已删除），只保留诊断计数。"""
    try:
        return {"action": "none", "recover": int(st.get("recover") or 0),
                "tries": 0, "stall": int(st.get("stall") or 0)}
    except Exception:  # noqa: BLE001
        return {"action": "none", "recover": 0, "tries": 0, "stall": 0}


def after_round(st: dict, text: str, *, overlay_active: bool, ended_explicit: bool = False,
                ended_ok: bool = False, cfg_map: dict = None) -> dict:
    """轮末状态机（纯函数）：更新里程碑/停滞/是否该停/是否该汇报。"""
    cm = cfg_map or DEFAULTS
    marks = milestone_marks(text)
    if marks:
        done = {int(x) for x in (st.get("milestones_done") or [])}
        done.update(marks)
        st["milestones_done"] = sorted(done)
    actions = int(st.get("round_actions") or 0)
    changed = bool(st.get("round_changed"))
    # r63 L4：空环境（0 窗口/0 控件）不算推进——changed:true 也不能把 stall 清零
    empty = bool(st.get("round_empty"))
    if empty:
        st["empty_target"] = int(st.get("empty_target") or 0) + 1
    else:
        st["empty_target"] = 0
    empty_stop = max(1, int(cm.get("cua_continue_empty_stop", 2)))
    if (actions <= 0 and not changed) or empty:
        st["stall"] = int(st.get("stall") or 0) + 1
    else:
        st["stall"] = 0
        st["recover"] = 0  # round26：有推进就结束本次停滞自决
        st["recover_pending"] = False
    st.pop("round_actions", None)
    st.pop("round_changed", None)
    st.pop("round_ended", None)
    st.pop("round_empty", None)
    used = int(st.get("used") or 0)
    budget = int(st.get("budget") or 0)
    unlimited = bool(st.get("unlimited")) or budget <= 0  # round26
    _re_key = ("cua_continue_report_interval" if st.get("continuous")
               else "cua_continue_report_interval")
    report_every = max(1, int(cm.get(_re_key, 5)))
    due_report = bool(marks or (used and used % report_every == 0))
    # round20 缺陷2：完成只能由真实信号推出——pc_overlay_end 成功返回（本轮观测到），
    # 或叠加层真的不在了；被门禁拒绝的调用既不算 ended_ok 也推不出 done。
    if ended_ok:
        done_reason = "overlay_end_ok"
    elif ended_explicit:
        done_reason = "ended_explicit"
    elif overlay_active is False:
        done_reason = "overlay_inactive"
    else:
        done_reason = ""
    done = bool(done_reason)
    stalled = int(st.get("stall") or 0) >= int(2)
    # round26：停滞分层——先自决（recover），连续 recover_tries 次仍无推进才真停。
    # 兼容旧状态（无 recover 字段）：保持 round19c 旧语义「停滞即停」，旧 drill 不被破坏。
    plan = stall_plan(st, cm)
    legacy_stall = "recover" not in st
    budget_done = (not unlimited) and used >= budget
    stall_stop = bool(stalled and (legacy_stall or plan["action"] == "stop"))
    no_target = int(st.get("empty_target") or 0) >= empty_stop
    stop_reason = ""
    if no_target:
        # r63 L4：屏幕空（0 窗口/0 控件）不是「做完了」，是无目标可操作 → 硬停、不再 recover
        stop_reason = "no_target"
    elif done:
        stop_reason = "done:" + done_reason
    elif budget_done:
        stop_reason = "budget_exhausted"
    elif stall_stop:
        stop_reason = "stalled" if legacy_stall else "stalled_after_recover"
    elif stalled:
        stop_reason = "stall_recover"
    return {"done": done, "done_reason": done_reason, "stalled": stalled,
            "budget_done": budget_done, "unlimited": unlimited,
            "report": due_report, "report_new_milestone": bool(marks),
            "no_target": no_target, "empty_target": int(st.get("empty_target") or 0),
            "stop": bool(no_target or done or budget_done or stall_stop),
            "stop_reason": stop_reason,
            "stall_plan": plan,
            "recover_attempt": bool(stalled and plan["action"] == "recover" and not legacy_stall),
            "used": used, "budget": budget}


def should_say_done(st: dict, outcome: dict, say_done_cfg: bool = True) -> bool:
    """完成播报的机械判据（round20 缺陷3）：真完成、且没说过、没失败过、没试过才说。"""
    try:
        if not say_done_cfg or not bool(outcome.get("done")):
            return False
        if not str(outcome.get("done_reason") or ""):
            return False
        if st.get("done_said") or st.get("done_say_failed"):
            return False
        if int(st.get("done_say_attempts") or 0) > 0:
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


def done_say_allowed(st: Any) -> bool:
    """r63 L1/L5：非 explicit 来源的完成一律不播报（auto/tool_call 静默）；旧状态（无来源）放行。"""
    try:
        src = str((st if isinstance(st, dict) else {}).get("origin_source") or "")
        return src in ("", "explicit", "explicit_continue")
    except Exception:  # noqa: BLE001
        return True


def note_done_say(st: dict, ok: bool) -> None:
    """记录完成播报结果：失败只记一次，之后绝不重试（round20 缺陷3）。"""
    try:
        st["done_say_attempts"] = int(st.get("done_say_attempts") or 0) + 1
        if ok:
            st["done_said"] = True
        else:
            st["done_say_failed"] = True
    except Exception:  # noqa: BLE001
        pass


_QUIET_STOP_REASONS = frozenset(("disabled", "user_new_message", "overlay_inactive",
                                  "no_pc_action", "no_state", "user_new_topic",
                                  "origin_mismatch", "session_expired"))
# r52（要求4）：这些停不是用户接管、也不是常态静默——是「她本来该继续却停了」，
# 无论 progress_say 开关都必须给用户一句人格化说明（走统一通道、无 TTS）。
_MUST_TELL_STOP_REASONS = frozenset(("budget_exhausted",
                                     "continuous_cap",
                                     "stalled_after_recover", "round_error",
                                     "chain_error", "no_host_builder", "event_none",
                                     "build_none", "no_state"))


def stuck_text(st: dict, reason: str = "") -> str:
    """真正停下时给用户的一句话（纯函数）：如实说明卡在哪里（round26）。"""
    try:
        reason = str(reason or "")
        stall = int(st.get("stall") or 0)
        recover = int(st.get("recover") or 0)
        last = str(st.get("last_round_text") or "").strip()
        if "stalled" in reason:
            msg = "卡住了：连续 %d 轮没有推进，自己换了 %d 次方式还是没动。" % (stall, recover)
        elif reason == "budget_exhausted":
            msg = "轮次预算用完了，先停在这里。"
        elif reason:
            msg = "续跑停在第 %d 轮（原因：%s）。" % (int(st.get("used") or 0), reason)
        else:
            msg = "续跑停下了。"
        if last:
            msg += "最后一步：" + last[:120]
        return msg
    except Exception:  # noqa: BLE001
        return "续跑停下了，原因见日志。"


def should_notify_stop(st: dict, outcome: dict, progress_say_cfg: bool = False) -> bool:
    """未完成而真停时是否告知用户（纯函数）：完成走 say_done 独立键，这里只看 progress_say。

    用户接管/叠加层自己结束这类「本来就该静默」的停（_QUIET_STOP_REASONS）一律不打扰。
    """
    try:
        if bool((outcome or {}).get("done")):
            return False
        reason = str((outcome or {}).get("stop_reason") or "")
        if reason == "no_target":
            # r63 L4：explicit 任务诚实反馈一次「没目标可做」；非 explicit 一律静默
            state = st if isinstance(st, dict) else {}
            if str(state.get("origin_source") or "") not in ("explicit", "explicit_continue"):
                return False
            return not bool(state.get("no_target_said"))
        if not reason or reason in _QUIET_STOP_REASONS:
            return False
        return bool(progress_say_cfg)
    except Exception:  # noqa: BLE001
        return False


def _stop_log(reason: str, st: Any = None, **fields: Any) -> None:
    """round26：任何一次真正停下都在日志里写明 stop why=<原因> + 预算/自决计数。"""
    try:
        state = st if isinstance(st, dict) else {}
        budget_txt = "unlimited" if state.get("unlimited") else str(int(state.get("budget") or 0))
        extra = " ".join("%s=%s" % (k, v) for k, v in fields.items())
        _log("info", "stop why=%s used=%s budget=%s recover=%s stall=%s %s",
             reason, int(state.get("used") or 0), budget_txt,
             int(state.get("recover") or 0), int(state.get("stall") or 0), extra)
    except Exception:  # noqa: BLE001
        pass


def _bg_lease() -> Any:
    """r52：懒解析 bg_lease（与 admin_token 同款相对/同目录兜底；解析不到返回 None）。"""
    try:
        from . import bg_lease as _bl  # type: ignore
        return _bl
    except Exception:  # noqa: BLE001 - drill 单文件加载没有包上下文
        try:
            from . import bg_lease as _bl  # type: ignore  # P4b
            return _bl
        except Exception:  # noqa: BLE001
            return None


def _lease_hold(reason: str = "") -> bool:
    """r52（要求2）：续跑链在跑就续租同一个 overlay lease（宽限窗内不 teardown）。"""
    try:
        bl = _bg_lease()
        fn = getattr(bl, "hold", None) if bl is not None else None
        if callable(fn):
            return bool(fn(reason))
    except Exception:  # noqa: BLE001 - 租约失败绝不影响续跑
        pass
    return False


def _lease_release(reason: str = "") -> bool:
    """r52（要求2）：她真停时把宽限租约干净收掉（残留 0 窗口）。"""
    try:
        bl = _bg_lease()
        fn = getattr(bl, "release", None) if bl is not None else None
        if callable(fn):
            return bool(fn(reason))
    except Exception:  # noqa: BLE001
        pass
    return False


def _take_self_say(text: str) -> tuple:
    """r43：从本轮输出里剥出她自己的 #SAY 一句；返回 (她的话, 正文)。任何异常都原样返回。"""
    try:
        try:
            from . import pc_outbound as proactive_say  # type: ignore
        except Exception:  # noqa: BLE001 - drill/独立加载
            from . import pc_outbound as proactive_say  # type: ignore
        say, body = proactive_say.take_self_say(text)
        return str(say or ""), str(body if body is not None else text)
    except Exception:  # noqa: BLE001 - fail-open：绝不因剥标记丢正文
        return "", text


def _mark_persona_silent(umo: str, why: str = "") -> bool:
    """缺陷④：标记「人格明确沉默」——插件兜底句表唯一允许启用的信号（失败不影响主链）。"""
    try:
        try:
            from . import pc_outbound as proactive_say  # type: ignore
        except Exception:  # noqa: BLE001 - drill/独立加载
            from . import pc_outbound as proactive_say  # type: ignore
        fn = getattr(proactive_say, "mark_persona_silent", None)
        if callable(fn):
            return bool(fn(umo, why=why))
    except Exception:  # noqa: BLE001 - 标记失败绝不影响续跑
        pass
    return False


def _note_self_say(umo: str, say: str, seq: int = 0) -> str:
    """r45：把这轮她自己的 #SAY 记进 proactive_say 的收件箱，下一次开跑反馈可直接复用（不等待）。"""
    try:
        try:
            from . import pc_outbound as proactive_say  # type: ignore
        except Exception:  # noqa: BLE001 - drill/独立加载
            from . import pc_outbound as proactive_say  # type: ignore
        fn = getattr(proactive_say, "note_self_say", None)
        if callable(fn):
            return str(fn(umo, say, seq=seq) or "")
    except Exception:  # noqa: BLE001 - 记录失败绝不影响续跑
        pass
    return ""


def _pc_fact_of(plugin: Any) -> dict:
    """最近一次 PC 操作的事实（main.py 记账；拿不到返回 {}，纯读取 fail-open）。"""
    try:
        cache = getattr(plugin, "_pc_activity", None)
        if not isinstance(cache, dict) or not cache:
            return {}
        rows = [r for r in cache.values() if isinstance(r, dict)]
        if not rows:
            return {}
        return dict(max(rows, key=lambda r: float(r.get("last_ts") or 0.0)))
    except Exception:  # noqa: BLE001
        return {}


def _pc_close_say_should(plugin: Any) -> bool:
    """r46：这一轮确实动过电脑（近 180s 有 pc_* 动作）才补收尾一句。"""
    try:
        pc = _pc_fact_of(plugin)
        return bool(pc) and (time.time() - float(pc.get("last_ts") or 0.0)) <= 180.0
    except Exception:  # noqa: BLE001
        return False


async def _pc_close_say(plugin: Any, event: Any, text: str) -> str:
    """r46：PC 操作/续跑结束、模型一个字都没给时的兜底收尾一句（统一投递，默认无 TTS）。

    只在「动过电脑」且「模型既没 #SAY 也没正文」时补说，避免重复打扰；
    投递失败如实返回原因、绝不抛。
    """
    try:
        if not bool(cfg(plugin, "cua_continue_say_done")):
            return "skip_cfg"
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return "skip_no_umo"
        try:
            say, body = _take_self_say(text)
        except Exception:  # noqa: BLE001
            say, body = "", str(text or "")
        if say or str(body or "").strip():
            return "skip_has_text"
        if not _pc_close_say_should(plugin):
            return "skip_no_pc"
        if getattr(event, "_pc_close_say_done", False):
            return "skip_once"
        try:
            setattr(event, "_pc_close_say_done", True)
        except Exception:  # noqa: BLE001
            pass
        _mark_persona_silent(umo, "close_say_no_text")  # 人格这一轮一个字都没出 → 才允许兜底
        facts = _feedback_facts(_S or {}, "explicit_end", plugin=plugin)
        body_text = _feedback_text("done", facts=facts, umo=umo)
        if not body_text:
            _log("info", "pc_close_say skip why=fallback_disabled")
            return "skip_fallback_disabled"
        ok, why = await _say(plugin, umo, body_text, kind="done")
        if ok:
            try:  # 同一轮只补一次：只有真发出去才清活动时间；失败保留事实（r48-P2-2）
                cache = getattr(plugin, "_pc_activity", None)
                if isinstance(cache, dict):
                    for row in cache.values():
                        if isinstance(row, dict):
                            row["last_ts"] = 0.0
            except Exception:  # noqa: BLE001
                pass
        _log("info", "pc_close_say ok=%s why=%s text=%r", ok, why, body_text[:80])
        return "sent" if ok else "fail:" + str(why)
    except Exception as exc:  # noqa: BLE001 - 收尾失败绝不影响主链
        _log("warning", "pc_close_say error（fail-open）%s", type(exc).__name__)
        return "error"


def _feedback_facts(st: Any, reason: str = "", plugin: Any = None) -> dict:
    """r40/r46：状态机字段 + 最近一次 PC 操作的事实（纯数据，绝不出站）。"""
    try:
        state = st if isinstance(st, dict) else {}
        done = state.get("milestones_done") or []
        facts = {"used": int(state.get("used") or 0), "budget": int(state.get("budget") or 0),
                 "stall": int(state.get("stall") or 0), "recover": int(state.get("recover") or 0),
                 "last": str(state.get("last_round_text") or "")[:40],
                 "reason": str(reason or ""),
                 "task": str(state.get("task") or state.get("user_task")
                             or state.get("goal") or "")[:40],
                 "say": str(state.get("last_say") or "")[:120],
                 "milestone": "%d/%d" % (len(done), len(state.get("milestones") or []))}
        pc = _pc_fact_of(plugin) if plugin is not None else {}
        if pc and (time.time() - float(pc.get("last_ts") or 0.0)) <= 180.0:
            facts["app"] = str(pc.get("app") or "")[:20]
            facts["window"] = str(pc.get("window") or "")[:20]
            # r47：棋类只认真实走成的步数（moves=0 就是一步没走成，绝不拿点击次数充数）
            if pc.get("chess"):
                facts["steps"] = str(int(pc.get("moves") or 0))
            else:
                facts["steps"] = str(int(pc.get("clicks") or 0))
            facts["pc_chess"] = bool(pc.get("chess"))
        return facts
    except Exception:  # noqa: BLE001
        return {}


def _feedback_text(kind: str, *, stage: str = "", facts: Any = None, umo: str = "") -> str:
    """r43：反馈走 core.proactive_say.feedback（她自己的 #SAY 优先，兜底事件陈述）；不可用返回空串。"""
    try:
        try:
            from . import pc_outbound as proactive_say  # type: ignore
        except Exception:  # noqa: BLE001 - drill/独立加载
            from . import pc_outbound as proactive_say  # type: ignore
        say = str((facts or {}).get("say") or "") if isinstance(facts, dict) else ""
        text, _source = proactive_say.feedback(kind, stage=stage, facts=facts,
                                               self_say=say, umo=umo)
        return str(text or "")
    except Exception:  # noqa: BLE001
        return ""


async def _notify_stop(plugin: Any, umo: str, st: Any, outcome: dict) -> None:
    """round26：真停时按配置告知用户；progress_say=false 也必落一行 stop_notify 日志。

    修掉「待命了却既没给用户发消息、日志里也查不到原因」的不一致。
    """
    try:
        state = st if isinstance(st, dict) else {}
        reason = str((outcome or {}).get("stop_reason") or "")
        say = should_notify_stop(state, outcome or {},
                                 bool(cfg(plugin, "cua_continue_report_enabled")))
        _mark_persona_silent(umo, "stop_notify")  # 真停时人格已不在轮内 → 允许最小事实状态兜底
        detail = (_feedback_text("stall", facts=_feedback_facts(state, reason), umo=umo)
                  or stuck_text(state, reason))
        _log("info", "stop_notify say=%s reason=%s detail=%r", say, reason, detail[:160])
        # r52（要求4）：停止要说出原因——窗口过期/预算耗尽/停滞/报错这类「该继续却停了」的
        # 分支一律告知（progress_say=false 也发）；用户接管/开关关闭/本就结束的不打扰。
        if not say and umo and reason in _MUST_TELL_STOP_REASONS:
            say = True
            _log("info", "stop_say_forced reason=%s（该继续却停了，必须告知用户）", reason)
        if say and umo:
            ok, why = await _say(plugin, umo, detail, kind="stall")
            _log("info", "stop_say ok=%s why=%s reason=%s", ok, why, reason)
            if reason == "no_target" and ok and isinstance(state, dict):
                state["no_target_said"] = True
    except Exception:  # noqa: BLE001 - 告知失败绝不影响状态机
        _log("warning", "stop_notify error（fail-open）")


# ---------------------------------------------------------------- 触发与执行
def _capture_goal(text: str, plugin: Any) -> bool:
    """从一轮的最终文本里解析目标卡；成功则写进状态并返回 True。"""
    try:
        if _S is None or not _S.get("goal_pending"):
            return False
        parsed = parse_goal_card(text,
                                 int(cfg(plugin, "cua_continue_budget_default")),
                                 int(cfg(plugin, "cua_continue_budget_max")))
        if not parsed:
            return False
        goal_text = ""
        try:
            m = GOAL_RE.search(str(text or ""))
            if m:
                goal_text = ("#GOAL " + (m.group(1) or "").splitlines()[0]).strip()[:300]
        except Exception:  # noqa: BLE001
            goal_text = ""
        _unl = budget_unlimited(cfg(plugin, "cua_continue_budget_max"))
        _S.update(budget=(0 if _unl else parsed["budget"]),
                  budget_src="goal_card", unlimited=_unl,
                  milestones=parsed["milestones"], rounds_per=parsed["rounds_per"],
                  goal_pending=False, goal_parsed_ts=time.time())
        if goal_text:
            _S["goal_text"] = goal_text
        _log("info", "goal_parsed budget=%s milestones=%d r=%d explicit_budget=%s unlimited=%s",
             "unlimited" if _unl else parsed["budget"], len(parsed["milestones"]),
             parsed["rounds_per"], parsed["explicit_budget"], _unl)
        return True
    except Exception:  # noqa: BLE001
        return False


def goal_prompt_if_pending() -> str:
    """给逐步提醒（capability_hint._step_reminder）追加目标卡请求；无待解析状态返回空串。"""
    try:
        st = _S
        if not st or not st.get("goal_pending"):
            return ""
        active, _tb, _tl = overlay_snapshot()
        if not active:
            return ""
        return ("；若尚未输出目标卡：本轮先用一行纯文本写出目标和预算 "
                "#GOAL budget=<总轮次> r=<每里程碑轮次> milestones=1)… 2)…（不要代码块）")
    except Exception:  # noqa: BLE001
        return ""


async def on_agent_done(plugin: Any, event: Any, run_context: Any = None,
                        response: Any = None) -> None:
    """宿主 on_agent_done 钩子（BL/main.py 转发）：用户轮次结束后按机械判据排一次续跑。

    每个静默 return 分支都落一条 info（round24 缺陷乙取证）：分支名 + umo 一致性 /
    overlay_active / last_action_age / single_flight 快照，实网一眼定位被哪条挡掉。
    """
    global _ACTIVE, _S
    try:
        text = ""
        try:
            text = str(getattr(response, "completion_text", "") or "")
        except Exception:  # noqa: BLE001
            text = ""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        try:
            getter = getattr(event, "get_extra", None)
            marker = getter("bl_continue_round") if callable(getter) else None
        except Exception:  # noqa: BLE001
            marker = None
        enabled_flag = enabled(plugin)
        active, t_begin, last_action = overlay_snapshot()
        # r46：这一轮她动过电脑、但轮末一个字都没说 → 统一投递补一句收尾（无 #SAY 也发）。
        try:
            if not marker:
                await _pc_close_say(plugin, event, text)
        except Exception:  # noqa: BLE001 - 补收尾失败绝不影响续跑判定
            pass
        if (not active and str((_S or {}).get("end_kind") or "") == "explicit"
                and continuous_active(umo)):
            # r64-A1：连续游玩模式里 end_kind 不该出现（pc_overlay_end 已被拒）；
            # 万一从旧状态带进来，也只记审计、绝不因此收工。
            _log("info", "continuous_ignore_end_kind end_age=%.1fs used=%d budget=%d",
                 (time.time() - float((_S or {}).get("end_ts") or 0.0))
                 if (_S or {}).get("end_ts") else -1.0,
                 int((_S or {}).get("used") or 0), int((_S or {}).get("budget") or 0))
        if not active and str((_S or {}).get("end_kind") or "") == "explicit" \
                and not continuous_active(umo):
            # round26c：她主动 pc_overlay_end 收尾＝这件事做完了，绝不再自动开新一轮
            _log("info", "done_skip why=overlay_explicit_end end_age=%.1fs used=%d budget=%d",
                 (time.time() - float((_S or {}).get("end_ts") or 0.0))
                 if (_S or {}).get("end_ts") else -1.0,
                 int((_S or {}).get("used") or 0), int((_S or {}).get("budget") or 0))
            return
        if not active and self_active(_S):
            # round26 缺陷二：叠加层 120s 空闲收尾只影响视效，done 钩子照常执行
            active = True
            last_action = float((_S or {}).get("last_action_ts") or 0.0)
            t_begin = float((_S or {}).get("t_begin") or 0.0)
            _log("info", "overlay_self_active on last_action_age=%.1fs（自维护活跃，续跑不被带死）",
                 (time.time() - last_action) if last_action > 0 else -1.0)
        last_action_age = (time.time() - last_action) if last_action > 0 else -1.0
        _log("info", "done_enter umo=%s marker=%s enabled=%s overlay_active=%s "
                     "last_action_age=%.1fs t_begin=%.0f state=%s state_t_begin=%.0f "
                     "state_umo_match=%s goal_pending=%s budget=%d used=%d task=%s",
             umo or "-", marker, enabled_flag, active, last_action_age, t_begin,
             "none" if _S is None else "yes",
             float((_S or {}).get("t_begin") or 0.0) if _S else 0.0,
             (str((_S or {}).get("umo") or "") == umo) if _S else None,
             bool((_S or {}).get("goal_pending")) if _S else None,
             int((_S or {}).get("budget") or 0) if _S else 0,
             int((_S or {}).get("used") or 0) if _S else 0,
             "none" if _ACTIVE is None else ("done" if _ACTIVE.done() else "running"))
        # 1) 缺陷甲：先让状态与 overlay 当前会话（t_begin）对齐，再解析目标卡——否则刚解析出的
        #    目标卡会被重建覆盖丢弃。重建时已解析且未过期的目标卡按 inherit_goal 继承。
        if active and last_action > 0 and (
                _S is None or abs(float(_S.get("t_begin") or 0.0) - t_begin) > 1.0):
            rebuild_state(umo, t_begin, plugin, where="on_agent_done")
        if _S is not None and not _S.get("umo"):
            _S["umo"] = umo
        # 2) 目标卡解析：所有轮次都做（我们自己的续跑轮也会输出目标卡）
        parsed = _capture_goal(text, plugin)
        if not parsed:
            _log("info", "goal_absent marker=%s state=%s goal_pending=%s text_len=%d",
                 marker, "none" if _S is None else "yes",
                 bool((_S or {}).get("goal_pending")) if _S else None, len(text))
        # 3) 我们自己发起的内部轮次：只做目标卡解析，绝不再次触发（防自激）
        if marker:
            _log("info", "done_skip why=own_round marker=%s", marker)
            return
        if not enabled_flag:
            _log("info", "done_skip why=disabled umo=%s overlay_active=%s", umo or "-", active)
            return
        if not umo:
            _log("info", "done_skip why=no_umo overlay_active=%s", active)
            return
        # r71b（缺陷2）：先取本轮授权记录——用户显式续跑（继续/继续吧/接着来）不被
        # last_action_age / overlay_inactive 一票否决；但用户叫停后绝不自动复活。
        _resume_auth = {}
        try:
            _ta0 = _task_auth()
            if _ta0 is not None and umo:
                _resume_auth = _ta0.auth_state(umo, now=time.time()) or {}
        except Exception:  # noqa: BLE001
            _resume_auth = {}
        _explicit_continue = str((_resume_auth or {}).get("source") or "") == "explicit_continue"
        _stop_locked_done = (bool((_S or {}).get("superseded"))
                             or str((_S or {}).get("end_reason") or "") == "user-stop")
        if not active or last_action <= 0:
            if not (_explicit_continue and not _stop_locked_done):
                _log("info", "done_skip why=overlay_inactive active=%s last_action_age=%.1fs "
                             "explicit_continue=%s",
                     active, last_action_age, _explicit_continue)
                return
            _log("info", "overlay_inactive_override why=explicit_continue last_action_age=%.1fs "
                         "evidence=%r", last_action_age,
                 str((_resume_auth or {}).get("evidence") or "")[:40])
        expected = str((_S or {}).get("umo") or "")
        if expected and expected != umo:
            # 同一会话的 umo 有短式(webchat:FriendMessage:webchat!<uid>!)与长式(带
            # webchat_live/<会话id>)两种形态：互为前缀即同会话，收养当前 umo 继续（缺陷乙）。
            if umo.startswith(expected) or expected.startswith(umo):
                _log("info", "done_umo_adopt expected=%s got=%s rule=same_session_prefix",
                     expected[:40], umo[:40])
                _S["umo"] = umo
            else:
                _log("info", "done_skip why=umo_mismatch expected=%s got=%s",
                     expected[:40], umo[:40])
                return
        if _ACTIVE is not None and not _ACTIVE.done():
            _log("info", "done_skip why=single_flight task=running last_action_age=%.1fs used=%d/%d",
                 last_action_age, int((_S or {}).get("used") or 0),
                 int((_S or {}).get("budget") or 0))
            return
        if _explicit_continue and not _stop_locked_done:
            # 显式续跑 = 用户要求把这件事接着做：清掉上一链的停滞计数、补自维护动作
            # 时间戳；目标文本优先用持久化的任务原文（绝不用「继续吧」）。
            try:
                _now_r = time.time()
                if _S is None:
                    rebuild_state(umo, _now_r, plugin, where="explicit_resume")
                    _log("info", "explicit_resume_state where=rebuild reason=none")
                _prev_stall = int((_S or {}).get("stall") or 0)
                _prev_recover = int((_S or {}).get("recover") or 0)
                _S["explicit_resume"] = True
                _S["explicit_resume_ts"] = _now_r
                _S["stall"] = 0
                _S["recover"] = 0
                _S["recover_pending"] = False
                _S["last_action_ts"] = _now_r
                _S["self_active_ts"] = _now_r
                _ut_r, _ut_src_r = resolve_user_task(umo, _S)
                _cur_ut = str(_S.get("user_task") or "").strip()
                if _ut_r and (not _cur_ut or is_ack_text(_cur_ut)):
                    _S["user_task"] = _ut_r[:500]
                    _S["user_task_source"] = _ut_src_r
                _log("info", "explicit_resume on umo=%s stall_reset=%d->0 recover_reset=%d->0 "
                             "goal_source=%s user_task=%r active=%s",
                     umo[:30], _prev_stall, _prev_recover, _ut_src_r,
                     str((_S or {}).get("user_task") or "")[:50], active)
            except Exception:  # noqa: BLE001
                _log("warning", "explicit_resume prep error fail_open")
        # r63 L1：只有「本轮用户显式要求操作电脑」或「本 turn 成功调过 pc_*」才允许起链。
        # 普通聊天（含图片编辑等 bg 工具）即使 bg 租约把 overlay 点着，也绝不自动起 pc 链。
        _auth = {}
        try:
            _ta = _task_auth()
            if _ta is not None:
                _auth = _ta.auth_state(umo, now=time.time())
                _asrc = str((_auth or {}).get("source") or "")
                # r64-A3：只有「用户二次确认过的 explicit / 进行中任务的 explicit_continue」才
                # 允许起链。tool_call 软授权**不再**替代 L1.5（PRE：_auth 非空就整段跳过闸门，
                # 模型先调 pc_screen(action=elements) 便拿到 source=tool_call 直接起链 —— backend.log
                # 49883 pc_auth_grant source=tool_call 且全日志 0 条 pc_confirm_ask）。
                if _asrc not in ("explicit", "explicit_continue"):
                    _gate = await _pc_confirm_gate(plugin, event, umo)
                    _gwhy = ("pc_pending_confirm" if _gate != "none"
                             else "pc_unauthorized")
                    _log("info", "done_skip why=%s source=%s prev_source=%s evidence=%r "
                                 "last_action_age=%.1fs confirm_gate=%s",
                         _gwhy, _asrc or "none", _asrc or "none",
                         str(_LAST_USER_TEXT.get(umo) or "")[:60],
                         last_action_age, _gate)
                    _log("info", "pc_run_skip why=%s umo=%s", _gwhy, umo[:30])
                    return
                _log("info", "pc_auth_grant source=%s word=%s evidence=%r umo=%s",
                     str(_auth.get("source") or "-"), str(_auth.get("word") or "-"),
                     str(_auth.get("evidence") or "")[:60], umo[:30])
        except Exception:  # noqa: BLE001 - 授权判据异常 fail-open（旧行为继续）
            _log("warning", "pc_auth error fail_open")
        if _S is not None and _auth:
            _S["origin_umo"] = umo
            _S["origin_ts"] = float(_auth.get("ts") or time.time())
            _S["origin_turn"] = str(_auth.get("turn") or "")
            _S["origin_source"] = str(_auth.get("source") or "auto")
        # r64-A1：连续游玩（用户说「一直玩/不要停」）→ 轮次近似无限 + 6h 保险 + 定期汇报。
        # 连续模式下 pc_overlay_end 被 overlay_end_guard 拒绝，链绝不因「她调了收尾」而停。
        try:
            continuous_setup(plugin, _S, _auth)
        except Exception:  # noqa: BLE001 - 连续标记失败不影响起链
            _log("warning", "continuous_setup error")
        if not _goal_reasonable_size(plugin):
            _log("info", "done_skip why=goal_unreasonable")
            return
        _log("info", "pc_run_begin source=%s origin_turn=%s evidence=%r umo=%s budget=%d used=%d",
             str((_S or {}).get("origin_source") or "auto"),
             str((_S or {}).get("origin_turn") or "-"),
             str((_auth or {}).get("evidence") or "")[:60], umo[:30],
             int((_S or {}).get("budget") or 0), int((_S or {}).get("used") or 0))
        _ACTIVE = asyncio.create_task(_chain(plugin, event, umo, time.time()))
        _log("info", "scheduled umo=%s last_action_age=%.1fs budget=%d used=%d goal_pending=%s "
                     "t_begin=%.0f",
             umo[:30], last_action_age, int((_S or {}).get("budget") or 0),
             int((_S or {}).get("used") or 0), bool((_S or {}).get("goal_pending")), t_begin)
    except Exception:  # noqa: BLE001 - 续跑判定异常绝不拖住主链
        _log("warning", "on_agent_done warn（fail-open）")


def _goal_reasonable_size(plugin: Any) -> bool:
    """单会话硬上限护栏：预算被硬夹到 budget_max，且「已用轮次」不会被清零重来。

    round26：budget_max<=0 = 不限制轮次 → 不夹上限，直接把状态标成 unlimited（绝不预算停）。
    """
    try:
        max_budget = int(cfg(plugin, "cua_continue_budget_max"))
        if _S is not None and budget_unlimited(max_budget):
            if not _S.get("unlimited"):
                _log("info", "budget_unlimited on budget_max=%d（无上限）", max_budget)
            _S["unlimited"] = True
            _S["budget"] = 0
            return True
        if _S is not None and not _S.get("unlimited") and int(_S.get("budget") or 0) > max(max_budget, 1):
            _S["budget"] = max(max_budget, 1)
        return True
    except Exception:  # noqa: BLE001
        return False


async def _chain(plugin: Any, template_event: Any, umo: str, trigger_ts: float) -> None:
    """续跑链：按判据等窗口 → 跑一轮 → 轮末状态机 → 决定下一轮/停。整链异常静默。"""
    global _ACTIVE
    last_end_ts = 0.0
    first = True
    _lease_hold("chain_begin")  # r52（要求2）：链一开始就续租 overlay lease，避免轮间空窗
    try:
        while True:
            active, _tb, last_action = overlay_snapshot()
            st = _S
            if st is None:
                _log("info", "chain_stop why=no_state")
                _stop_log("no_state", None)
                # r52（要求4）：这是「该继续却起不来」的停，必须说一句为什么
                await _notify_stop(plugin, umo, {}, {"done": False, "stop_reason": "no_state"})
                return
            cm = {k: cfg(plugin, k) for k in DEFAULTS}
            apply_unlimited(st, plugin, cm)  # round26：面板改 budget_max 即时生效
            _sa = self_active(st)  # round26 缺陷二：叠加层收尾不影响续跑
            if not active and _sa:
                last_action = float(st.get("last_action_ts") or last_action or 0.0)
            verdict = decide(time.time(), st, enabled_flag=enabled(plugin),
                             overlay_active=bool(active or _sa), last_action_ts=last_action,
                             self_active_flag=_sa,
                             user_ts=_LAST_USER.get(umo, 0.0), trigger_ts=trigger_ts,
                             last_end_ts=last_end_ts, first=first, cfg_map=cm,
                             origin_umo=str(st.get("origin_umo") or ""),
                             origin_ts=float(st.get("origin_ts") or 0.0),
                             origin_ttl=float(st.get("origin_ttl") or 0.0),
                             superseded=bool(st.get("superseded")),
                             origin_tool=overlay_origin_tool(),
                             explicit_continue=bool(st.get("explicit_resume")))
            if not verdict["go"] and verdict["why"] == "stalled":
                # round26 停滞分层：先让她自己决定换方式（recover），不直接进待命
                if st.get("recover_pending"):
                    verdict = {"go": True, "why": "stall_recover"}
                else:
                    plan = stall_plan(st, cm)
                    if plan["action"] == "recover":
                        st["recover"] = int(plan["recover"])
                        st["recover_tries"] = int(plan["tries"])
                        st["recover_pending"] = True
                        _log("info", "stall_self_decide attempt=%d/%d stall=%d"
                                     "（先自决换方式，不直接停）",
                             int(plan["recover"]), int(plan["tries"]), int(plan["stall"]))
                        verdict = {"go": True, "why": "stall_recover"}
                    else:
                        _stop_log("stalled_after_recover", st, tries=int(plan["tries"]))
                        await _notify_stop(plugin, umo, st,
                                           {"done": False,
                                            "stop_reason": "stalled_after_recover"})
                        return
            if verdict["why"] == "window_renew":
                # r52（要求3）：窗口过期但目标还有预算、用户没喊停 → 续租继续，绝不静默停轮。
                _lease_hold("window_renew")
                _log("info", "window_renew last_action_age=%.1fs used=%d/%s"
                             "（窗口过期改续租继续，不停轮）",
                     (time.time() - last_action) if last_action > 0 else -1.0,
                     int(st.get("used") or 0),
                     "unlimited" if st.get("unlimited") else int(st.get("budget") or 0))
            if verdict["why"] in ("too_soon", "cooldown") and verdict["wait"] > 0:
                _log("info", "wait %.1fs why=%s", verdict["wait"], verdict["why"])
                await asyncio.sleep(verdict["wait"])
                continue
            if not verdict["go"]:
                _stop_log(verdict["why"], st)
                await _notify_stop(plugin, umo, st,
                                   {"done": False, "stop_reason": verdict["why"]})
                return
            ok = await _run_round(plugin, template_event, umo, st)
            last_end_ts = time.time()
            first = False
            if not ok:
                return
            if st.get("stop_now"):
                st.pop("stop_now", None)
                return
            await asyncio.sleep(0)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - 任何异常静默降级（只保留契约注入）
        _log("warning", "chain error（fail-open）")
        _stop_log("chain_error", _S)
    finally:
        _ACTIVE = None
        # r52（要求2）：链真结束（完成/停滞/预算/用户接管）时把宽限租约干净收掉，
        # 不留下「半开着」的窗口：她真停 → 残留 0 窗口。
        _lease_release("chain_end")


async def _run_round(plugin: Any, template_event: Any, umo: str, st: dict) -> bool:
    """跑一轮真实内部轮次（build_main_agent + step_until_done），零出站；返回是否继续。"""
    global _S
    try:
        names = _imports()
        api = _host_api()
        if names is None or not api.get("builder"):
            _log("warning", "round_skip why=no_host_builder")
            _stop_log("no_host_builder", st)
            await _notify_stop(plugin, umo, st,
                               {"done": False, "stop_reason": "no_host_builder"})
            return False
        _lease_hold("round_start")  # r52（要求2）：每一轮开跑都续租同一份 lease
        used = int(st.get("used") or 0)
        budget = int(st.get("budget") or 0)
        round_no = used + 1
        st["round_actions"] = 0
        st["round_changed"] = False
        st["round_ended"] = False
        st["ended_ok"] = False
        # r71b（缺陷1）：目标回退顺序 = 持久化任务原文 > 非确认词的最后用户消息；
        # 纯确认/应答词（嗯，好/继续吧）绝不成为目标文本（goal_source 落日志便于取证）。
        _ut, _ut_src = resolve_user_task(umo, st)
        _cur_ut = str(st.get("user_task") or "").strip()
        if _ut and (not _cur_ut or is_ack_text(_cur_ut)):
            st["user_task"] = _ut[:500]
            st["user_task_source"] = _ut_src
        apply_unlimited(st, plugin)  # round26：无上限即时生效（fail-open）
        text = build_prompt(st, round_no, bool(st.get("goal_pending")))
        if st.get("recover_pending"):
            _log("info", "recover_round n=%d attempt=%d/%d stall=%d（本轮 prompt 带自决指令）",
                 round_no, int(st.get("recover") or 0),
                 int(st.get("recover_tries") or 0), int(st.get("stall") or 0))
            st["recover_pending"] = False
        st["last_prompt_len"] = len(text)
        evt = _make_event(template_event, umo, text, round_no)
        try:  # r45：把当前目标挂到 event 上，开跑反馈才能说出「在办哪件事」（不是内部提示词）
            setattr(evt, "_bg_task", str(st.get("task") or st.get("goal_text")
                                         or st.get("user_task") or "")[:80])
        except Exception:  # noqa: BLE001
            pass
        if evt is None:
            _log("warning", "round_skip why=event_none n=%d", round_no)
            _stop_log("event_none", st)
            await _notify_stop(plugin, umo, st,
                               {"done": False, "stop_reason": "event_none"})
            return False
        session_id = umo
        started = time.time()
        _log("info", "round_start n=%d budget=%d goal_pending=%s", round_no, budget,
             bool(st.get("goal_pending")))
        try:
            cfg_obj = plugin.context.get_config(umo=session_id)
            provider_settings = cfg_obj.get("provider_settings", {}) if isinstance(cfg_obj, dict) else {}
            build_cfg = api["build_cfg"](
                tool_call_timeout=int(provider_settings.get("tool_call_timeout", 120) or 120),
                llm_safety_mode=False, streaming_response=False)
            conv_mgr = plugin.context.conversation_manager
            conv_id = await conv_mgr.get_curr_conversation_id(session_id)
            if not conv_id:
                conv_id = await conv_mgr.new_conversation(session_id, title="BL 自主续跑")
            conv = await conv_mgr.get_conversation(session_id, conv_id)
            req = names["req"](prompt=text, conversation=conv, session_id=session_id)
            # CUA 独立模型：空配置严格保持原行为（不传 provider）；配了才接线，取不到只 warning 回退。
            result = await _invoke_builder(plugin, api, evt, build_cfg, req)
            if not result:
                _log("warning", "round_skip why=build_none n=%d", round_no)
                _stop_log("build_none", st)
                await _notify_stop(plugin, umo, st,
                                   {"done": False, "stop_reason": "build_none"})
                return False
            # round25 取证：内部轮实际注入的提示（长度+首 200 字）与工具挂载情况。
            # 用来区分「提示太空」还是「工具没挂上」——两者修法完全不同。
            try:
                _req = getattr(result, "provider_request", None)
                _toolset = getattr(_req, "func_tool", None) if _req is not None else None
                _tools = list(getattr(_toolset, "tools", None) or [])
                _names = [str(getattr(t, "name", "") or "") for t in _tools]
                _pc = [n for n in _names if n.startswith("pc_")]
                _sys_len = len(str(getattr(_req, "system_prompt", "") or ""))
                _req_prompt_len = len(str(getattr(_req, "prompt", "") or ""))
                _log("info", "round_inject n=%d prompt_len=%d req_prompt_len=%d system_len=%d "
                             "tools=%d pc_tools=%d pc_sample=%s prompt_head=%r",
                     round_no, len(text), _req_prompt_len, _sys_len, len(_tools), len(_pc),
                     ",".join(_pc[:6]) or "-", text[:200])
            except Exception:  # noqa: BLE001 - 取证失败不阻断内部轮
                try:
                    _runner = getattr(result, "agent_runner", None)
                    _has = ",".join(k for k in ("tools", "tool_manager", "tool_mgr", "request",
                                                "req", "provider_request")
                                    if hasattr(_runner, k)) or "-"
                except Exception:  # noqa: BLE001
                    _has = "?"
                _log("info", "round_inject n=%d prompt_len=%d prompt_head=%r tools=unknown "
                             "agent_fields=%s",
                     round_no, len(text), text[:200], _has)
            runner = result.agent_runner
            steps = 0
            async for _ in runner.step_until_done(MAX_STEPS):
                steps += 1
            resp = runner.get_final_llm_resp()
            final_text = str(getattr(resp, "completion_text", "") or "")
            _say, _body = _take_self_say(final_text)
            if _say or _body != final_text:
                st["last_say"] = _say[:120]
                _note_self_say(umo, _say, seq=round_no)
                final_text = _body
                _log("info", "round_say n=%d say=%r body_len=%d", round_no, _say[:80],
                     len(final_text))
            # round24 缺口取证：续跑轮 actions=0 时看它到底回了什么、走了几步
            _log("info", "round_text n=%d steps=%d len=%d text=%r",
                 round_no, steps, len(final_text), final_text[:160])
        except Exception:  # noqa: BLE001 - 单轮失败静默降级，不再续
            _log("warning", "round_error n=%d（fail-open，停止续跑）", round_no)
            _stop_log("round_error", st)
            try:
                await _notify_stop(plugin, umo, st,
                                   {"done": False, "stop_reason": "round_error"})
            except Exception:  # noqa: BLE001
                pass
            return False
        st["used"] = used + 1
        if final_text:
            _capture_goal(final_text, plugin)
        st["last_round_text"] = str(final_text or "")[:200]
        actions = int(st.get("round_actions") or 0)
        if actions or st.get("round_changed"):
            st["origin_ts"] = time.time()  # r63 L2：有真实 pc 动作就刷新会话 TTL（长任务不被 300s 掐死）
        active, _tb, _last = overlay_snapshot()
        self_ok = self_active(st)  # round26 缺陷二：自维护活跃时不误判「overlay 结束=完成」
        cm = {k: cfg(plugin, k) for k in DEFAULTS}
        outcome = after_round(st, final_text, overlay_active=bool(active or self_ok),
                              ended_ok=bool(st.get("ended_ok")), cfg_map=cm)
        _log("info", "round_end n=%d elapsed=%.1fs actions=%d used=%d/%d stall=%d "
                     "done=%s report=%s text_len=%d prompt_len=%d text_head=%r",
             round_no, time.time() - started, actions, outcome["used"], outcome["budget"],
             int(st.get("stall") or 0), outcome["done"], outcome["report"], len(final_text),
             int(st.get("last_prompt_len") or 0), str(final_text or "")[:120])
        # 汇报（默认静默：只落 LOG，零出站）
        if outcome["report"]:
            report = _feedback_text("progress", facts=_feedback_facts(st), umo=umo)
            if not report:
                report = _feedback_text("progress", facts=_feedback_facts(st), umo=umo)
            if bool(cfg(plugin, "cua_continue_report_enabled")):
                ok, why = await _say(plugin, umo, report, kind="progress")
                _log("info", "report_sent ok=%s why=%s text_len=%d", ok, why, len(report))
            else:
                _log("info", "report_silent round=%d milestone=%s (report_enabled=false, 未出站)",
                     outcome["used"], outcome["report_new_milestone"])
            # round26：汇报不是终止条件——汇报后继续下一轮，绝不进待命
            # r52（要求1）：阶段性汇报/里程碑后默认继续；只有用户明确说停、任务完成、
            # 预算真耗尽才停（见本函数下方的 done/budget_done 分支）。
            _log("info", "report_continue used=%d unlimited=%s（汇报后继续，不是终止条件）",
                 outcome["used"], bool(outcome.get("unlimited")))
        # r63 L4：空环境硬停（无目标可操作；不再 recover，也不冒充 done）
        if str(outcome.get("stop_reason") or "") == "no_target":
            st["stop_now"] = True
            _stop_log("no_target", st, empty_target=int(outcome.get("empty_target") or 0))
            await _notify_stop(plugin, umo, st, {"done": False, "stop_reason": "no_target"})
            return True
        # 任务完成 / 卡住 / 预算尽：收尾一句（独立键 say_done）
        if outcome["done"]:
            # round20 缺陷3：只在真实完成信号（done_reason 非空）下播报；失败只记一行、不重试
            if not done_say_allowed(st):
                _log("info", "done_say_skip why=non_explicit_source source=%s reason=%s",
                     str(st.get("origin_source") or "-"), outcome.get("done_reason"))
            elif should_say_done(st, outcome, bool(cfg(plugin, "cua_continue_say_done"))):
                _done_text = _feedback_text("done", facts=_feedback_facts(
                    st, str(outcome.get("done_reason") or ""), plugin=plugin), umo=umo)
                ok, why = await _deliver_done(plugin, umo, st, text=_done_text)
                _log("info", "done_say ok=%s why=%s reason=%s", ok, why,
                     outcome.get("done_reason"))
            else:
                _log("info", "done_silent reason=%s say_done=%s attempts=%d",
                     outcome.get("done_reason"), bool(cfg(plugin, "cua_continue_say_done")),
                     int(st.get("done_say_attempts") or 0))
            _stop_log("done:%s" % outcome.get("done_reason"), st)
            _S = None
            return False
        if outcome["stalled"]:
            plan = stall_plan(st, cm)
            if plan["action"] == "recover":
                # round26：判停滞但不直接停——先自决换方式，下一轮带自决指令
                st["recover"] = int(plan["recover"])
                st["recover_tries"] = int(plan["tries"])
                st["recover_pending"] = True
                _log("info", "stall_self_decide attempt=%d/%d stall=%d"
                             "（不直接停，下一轮自决换方式）",
                     int(plan["recover"]), int(plan["tries"]), int(plan["stall"]))
                return True
            st["stop_now"] = True
            _stop_log("stalled_after_recover", st, tries=int(plan["tries"]))
            await _notify_stop(plugin, umo, st,
                               {"done": False, "stop_reason": "stalled_after_recover"})
            return True
        if outcome["budget_done"]:
            _stop_log("budget_exhausted", st)
            await _notify_stop(plugin, umo, st,
                               {"done": False, "stop_reason": "budget_exhausted"})
            st["stop_now"] = True
            return True
        return True
    except Exception:  # noqa: BLE001 - 任何异常静默降级为「只注入契约」
        _log("warning", "run_round error（fail-open）")
        _stop_log("run_round_error", _S)
        return False


# --- r47：交付看门狗（overlay 显式收尾后整轮静默 → 补一句真话）---


# r73：汇报/完成播报必须人格优先。同一事件曾因 core 的 1.0s 生成预算被换成插件模板句
# （日志锚点：人格化文案生成超时（1.0s），用兜底句 → 0.37s 后 start_ack_sent ... 开跑句）。
# 只在这一次出站期间把生成预算临时抬高，出站后立即恢复，绝不拖慢其它出口。
SAY_PERSONA_BUDGET_SEC = 8.0


async def _say(plugin: Any, umo: str, text: str, *, key: str = "",
               kind: str = "") -> tuple:
    """出站唯一口：core/proactive_say.deliver（走 PC 门面；失败只返回原因，绝不抛）。

    key：这次投递的幂等键种子（转成 bvid 交给 proactive_say 拼 operation_key）。
    空 = 本次一句话自己一把唯一键；重试同一句话（_deliver_done）由调用方传同一个 key，
    既不会撞 PC 的 idempotency_key_conflict，也不会在重试时重复发。
    """
    try:
        try:
            from . import pc_outbound as proactive_say  # type: ignore
        except Exception:  # noqa: BLE001 - drill/独立加载
            from . import pc_outbound as proactive_say  # type: ignore
        _old_budget = getattr(proactive_say, "PERSONA_TIMEOUT_SEC", None)
        try:
            if _old_budget is None or float(_old_budget) < SAY_PERSONA_BUDGET_SEC:
                proactive_say.PERSONA_TIMEOUT_SEC = SAY_PERSONA_BUDGET_SEC
        except Exception:  # noqa: BLE001 - 预算读取失败绝不影响出站
            _old_budget = None
        try:
            ok, why = await proactive_say.deliver(plugin, umo, text, bvid=str(key or ""),
                                                   kind=str(kind or ""))
        finally:
            if _old_budget is not None:
                try:
                    proactive_say.PERSONA_TIMEOUT_SEC = _old_budget
                except Exception:  # noqa: BLE001
                    pass
        return bool(ok), str(why)
    except Exception as exc:  # noqa: BLE001 - 出站失败绝不影响续跑状态机
        return False, "deliver_exc:%s" % type(exc).__name__


async def _deliver_done(plugin: Any, umo: str, st: dict,
                        text: str = "电脑上的事做完了。") -> tuple:
    """完成播报（round26 缺陷三）：失败有限重试 DONE_SAY_TRIES 次带退避；最终失败如实记失败。"""
    last_why = "not_tried"
    # 这次「完成播报」是一个逻辑消息：整段重试共用一把唯一键（r29）。
    # 旧实现 bvid 恒为空 => operation_key 恒定 => 后续每次播报被 PC 判
    # idempotency_key_conflict（TaskError）或当重放静默不发，用户因此收不到完成提示。
    say_key = "done:%d:%s" % (time.time_ns(), uuid.uuid4().hex[:8])
    try:
        if st.get("done_say_failed"):
            return False, "skipped_after_failed"
        for _try in range(int(DONE_SAY_TRIES)):
            try:
                ok, why = await _say(plugin, umo, text, key=say_key, kind="done")
            except Exception as exc:  # noqa: BLE001 - 出站失败绝不影响状态机
                ok, why = False, "say_exc:%s" % type(exc).__name__
            last_why = str(why)
            note_done_say(st, bool(ok))
            if ok:
                if _try:
                    _log("info", "done_say_retry_ok try=%d/%d", _try + 1, int(DONE_SAY_TRIES))
                return True, last_why
            _log("info", "done_say_retry_fail try=%d/%d why=%s",
                 _try + 1, int(DONE_SAY_TRIES), last_why)
            if _try + 1 >= int(DONE_SAY_TRIES):
                break
        return False, last_why
    except Exception as exc:  # noqa: BLE001
        return False, "deliver_exc:%s" % type(exc).__name__

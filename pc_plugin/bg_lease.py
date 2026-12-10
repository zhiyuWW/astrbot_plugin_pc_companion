"""r32：后台长操作叠加层租约 + 每轮开跑一次性反馈（全程 fail-open）。
背景（r31 取证）：21:12:46–21:14:19 的下载/挂载/安装全程走 Core shell 工具
（astrbot_execute_shell / astrbot_shell_session），而叠加层唯一的续期入口
_overlay_touch 只挂在 pc_ 工具包装器里 → 那 93 秒零 begin、零 renew。
另一条真实隐患：单条 pc_ 工具若在飞超过 idle_sec（默认 120s）且中途无 renew，
也会被 daemon 的 idle 规则收尾。
本模块由插件根 main.py 的两个 AstrBot 钩子驱动（注册一次，对所有工具生效）：
    @filter.on_using_llm_tool()    → on_tool_start(plugin, event, tool, tool_args)
    @filter.on_llm_tool_respond()  → on_tool_end(plugin, event, tool, tool_args, result)
A. 租约：任一工具开始即让叠加层 begin（不等 3 秒，用户口径是「工具开始即 begin」），
   后台线程按 RENEW_SEC=10s 续期一次，阶段由工具名/shell 命令内容派生
   （download/install/exec/waiting，各配颜文字+情绪，复用 overlay_daemon 现有同一张表）；
   工具返回即停该工具的续期，保留 TAIL_SEC 尾巴（显示「等待中」）桥接下一次工具调用，
   尾巴到期且叠加层归本租约所有时才 end。pc_ 会话在跑时只停续期、绝不 end。
B. 开跑反馈：同一个 event（=同一轮对话）第一个工具调用时，经陪伴插件
   proactive_say.deliver 说一句第一人称反馈（做什么 + 大概多久），只发一次；
   面板开关 start_ack_enabled 默认开；发失败记 start_ack_skip 与原因，绝不谎报已发。
硬约束：所有入口 try/except 吞掉；工具执行与主链绝不受影响，也绝不阻塞；
叠加层 helper 窗口属性一行不动（本模块只调用 daemon 既有 begin/renew/end）。
"""
from __future__ import annotations
import logging
import re
import threading
import time
logger = logging.getLogger(__name__)
# ---- 节奏（drill / 实网可调；线程每拍现读，不缓存） -------------------------------
RENEW_SEC = 10.0        # 租约续期间隔（用户要求约 10 秒）
TAIL_SEC = 10.0         # 工具返回后保留的尾巴，桥接下一次工具调用，避免叠加层闪烁
TAIL_RENEW_SEC = 4.0    # 尾巴期间的续期间隔（须小于 overlay_daemon.IDLE_STATUS_SEC=12）
TICK_SEC = 0.5          # 后台线程节拍
MAX_LEASE_SEC = 1800.0  # 单条租约硬上限（钩子漏掉 on_tool_end 时的兜底，不无限续期）
# r52（要求2）：lease 与轮次解耦——最后一个工具返回后，先保留尾巴 TAIL_SEC，
# 再给一个宽限窗；窗内续租同一份 lease（下次工具开始 renew 复用，绝不再 begin 第二份），
# 窗耗尽才 end。continue_run 真停时调 release() 立刻收掉 → 残留 0 窗口。
LEASE_GRACE_SEC = 60.0  # 尾后宽限窗：覆盖「一轮结束 → 续跑下一轮开始」的判据等待（8~25s+冷却）
HOLD_SEC = 90.0         # 续跑链 hold() 每次把保留窗推到 now+HOLD_SEC（链在跑就不掉窗口）
STAGES = ("download", "install", "exec", "waiting")
def _renew_daemon(daemon, tool, hint, reason):
    """向 overlay_daemon 续期后台租约会话（fail-open）。"""
    if daemon is None:
        return False
    try:
        return bool(daemon.renew(app="", kind="", label="", tool=str(tool or ""),
                                 hint=str(hint or ""), reason=str(reason or "")))
    except Exception:  # noqa: BLE001
        return False
BG_PREFIX = "bg_"
_UNSET = object()
_LOCK = threading.RLock()
_WAKE = threading.Event()
_ACTIVE = {}            # tool 名 -> {"stage","hint","t0","n"}
_DRAIN_UNTIL = 0.0      # 尾巴截止时间（0=无尾巴）
_GRACE_UNTIL = 0.0      # r52：宽限窗截止时间（0=无宽限；窗内只 renew 不 end）
_LAST_TOUCH = 0.0       # 上次真正调用 daemon 的时间
_OWNED = False          # 当前叠加层会话是否由本租约开启
_THREAD = None
_GEN = 0                # 代次：reset/停用后旧线程自行退出
_OVERLAY_OVERRIDE = _UNSET
_DELIVER_OVERRIDE = _UNSET
_OVERLAY_CACHE = _UNSET      # 单真源解析缓存（None=不可用）
_DELIVER_CACHE = _UNSET      # 投递函数解析缓存（None=不可用）
_DELIVER_LAST_ERR = ""       # 上次解析失败的完整原因（含异常类型）
_ACK = {"sent": 0, "skip": 0, "last_sent": "", "last_skip": "", "last_skip_why": "",
        "last_tool": ""}
_COUNTS = {"tool_start": 0, "tool_end": 0, "begin": 0, "renew": 0, "end": 0}
# ---- r73：开跑反馈（汇报）以人格为准（用户 2026-11-24：汇报允许慢，人格优先） ------
# 现状缺陷：本出口把 deliver 包在 2.0s 里，而 core.proactive_say 的人格生成预算只有
# 1.0s ⇒ 生成几乎必超时，出站被迫用「事件陈述」兜底句（模板腔），人格化形同虚设。
# 这里只放宽本出口预算（不改人格设定、不改陪伴插件、不改 core 源码）：
# 出站前临时把 proactive_say.PERSONA_TIMEOUT_SEC 抬到 PERSONA_BUDGET_SEC，投递总超时
# 给它留余量；出站后立刻恢复原值，不影响其它出口的时延口径。
PERSONA_BUDGET_SEC = 8.0
ACK_DELIVER_TIMEOUT_SEC = 12.0
def _raise_persona_budget(ps):
    """临时放宽人格生成预算；返回原值（None=没改）。任何异常都按未改处理。"""
    try:
        old = getattr(ps, "PERSONA_TIMEOUT_SEC", None)
        if old is None or float(old) >= PERSONA_BUDGET_SEC:
            return None
        setattr(ps, "PERSONA_TIMEOUT_SEC", PERSONA_BUDGET_SEC)
        return old
    except Exception:  # noqa: BLE001 - 预算是体验项，读不到就不动
        return None
def _restore_persona_budget(ps, old):
    """恢复人格生成预算（出站结束立刻收回，避免影响其它出口）。"""
    try:
        if old is not None:
            setattr(ps, "PERSONA_TIMEOUT_SEC", old)
    except Exception:  # noqa: BLE001
        pass
# ---- 阶段派生（C：状态文案要跟在飞工具/shell 命令内容相关） ---------------------
_WAIT_WORDS = ("sleep", "poll", "wait", "watch ", "tail -f", "pend", "retry",
               "等待", "轮询", "shell_session")
_INSTALL_WORDS = ("install", "安装", "ditto", "hdiutil", "pkgutil", "brew ",
                  "npm ", "pnpm ", "pip ", "pip3 ", "yarn ", "mount", "挂载",
                  "unzip", "tar -x", "tar -z", ".pkg", ".dmg", ".app/", "cp -r", "cp -a")
_DOWNLOAD_WORDS = ("curl ", "curl-", "curl	", "wget ", "aria2c", "下载", "download ",
                   "git clone", "scp ", "http://", "https://")
_FILE_RE = re.compile(r"[^\s/'\"`]+\.(?:dmg|pkg|zip|tgz|tar\.gz|app|exe|msi|deb|rpm|iso|pdf|mp4|mkv|bin|whl|jar)", re.I)
def _tool_name(tool):
    """FunctionTool / 字符串 → 工具名（截断 64）。异常返回空串。"""
    try:
        n = getattr(tool, "name", None)
        if n:
            return str(n)[:64]
        if isinstance(tool, str):
            return tool[:64]
        return ""
    except Exception:  # noqa: BLE001
        return ""
def _args_dict(tool_args):
    return tool_args if isinstance(tool_args, dict) else {}
def _command_of(tool_args):
    d = _args_dict(tool_args)
    for k in ("command", "cmd", "script", "command_line"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""
def derive_stage(tool, tool_args=None):
    """工具名 + 命令内容 → download/install/exec/waiting（纯函数，drill 可测）。"""
    try:
        name = _tool_name(tool)
        cmd = _command_of(tool_args)
        low = (name + " " + cmd).lower()
        if any(w in low for w in _DOWNLOAD_WORDS):
            return "download"
        if any(w in low for w in _INSTALL_WORDS):
            return "install"
        if any(w in low for w in _WAIT_WORDS):
            return "waiting"
        return "exec"
    except Exception:  # noqa: BLE001
        return "exec"
def derive_hint(tool, tool_args=None):
    """给叠加层的一句「在做什么」提示：优先文件名，其次命令首词；不含密钥。"""
    try:
        cmd = str(_command_of(tool_args) or "")
        if cmd:
            m = _FILE_RE.findall(cmd)
            if m:
                return str(m[-1]).strip("'\"")[:24]
            first = cmd.strip().split()
            if first:
                return str(first[0])[:24]
        name = _tool_name(tool)
        return name[:24]
    except Exception:  # noqa: BLE001
        return ""
def plan_tick(now, active, drain_until, last_touch, owned,
              session_active, session_tool, grace_until=0.0):
    """纯函数：这一拍该对 daemon 做什么（""/begin/renew/end）。drill 直接注入假 clock。
    active: [(stage, hint)] 在飞工具（按开始时间）；drain_until: 尾巴截止时间。
    r52（要求2）：轮次与 lease 解耦——尾巴到期后不立刻 end，而在 grace_until 宽限窗内
    继续 renew「下一步」；下一轮工具开始复用/续租同一份 lease（不第二次 begin），
    宽限窗耗尽才 end（bg-grace-expired）；grace_until=0 保持旧语义 end bg-done。
    """
    try:
        act = [(str(s), str(h)) for s, h in (active or [])]
        now = float(now)
        if act:
            stage, hint = act[-1]
            tool = BG_PREFIX + stage
            if not session_active:
                # 叠加层被 daemon 收掉时：自己开的才重启，别人（pc_）的会话不抢
                return ("begin", tool, hint, "bg-begin") if not owned else ("", tool, hint, "")
            if str(session_tool or "") != tool:
                # r52：宽限窗内下一轮工具开始 → 续租同一个窗口（不 end 再 begin，没有第二份）
                return ("renew", tool, hint, "bg-stage")
            if (now - float(last_touch or 0.0)) >= float(RENEW_SEC):
                return ("renew", tool, hint, "bg-renew")
            return ("", tool, hint, "")
        du = float(drain_until or 0.0)
        if du > now:
            if session_active and (now - float(last_touch or 0.0)) >= float(TAIL_RENEW_SEC):
                return ("renew", BG_PREFIX + "waiting", "下一步", "bg-tail")
            return ("", BG_PREFIX + "waiting", "下一步", "")
        if owned and session_active and str(session_tool or "").startswith(BG_PREFIX):
            gu = float(grace_until or 0.0)
            if gu > now:
                # r52：宽限窗内保留操作态（renew 同一租约），不 end → 用户看不到窗口消失
                if (now - float(last_touch or 0.0)) >= float(TAIL_RENEW_SEC):
                    return ("renew", BG_PREFIX + "waiting", "下一步", "bg-hold")
                return ("", BG_PREFIX + "waiting", "下一步", "")
            return ("end", "", "", "bg-grace-expired" if gu > 0.0 else "bg-done")
        return ("", "", "", "")
    except Exception:  # noqa: BLE001
        return ("", "", "", "")
def _overlay():
    """懒加载 overlay_daemon，并保证与 viewport_overlay 用的是**同一个模块实例**。
    r35 根因：此前优先包内相对导入，而 viewport_overlay.py 用顶层 `import overlay_daemon`，
    两者在实网是**两个模块对象**，各自持有 _SESSION/_SEQ 且各写同一份 state.json ——
    修法：以 sys.modules 里的顶层实例为单真源（continue_run._overlay_daemon_mod 同款），
    取不到才退回包内/顶层导入；结果缓存到模块级。异常返回 None。
    """
    global _OVERLAY_CACHE
    if _OVERLAY_OVERRIDE is not _UNSET:
        return _OVERLAY_OVERRIDE or None
    if _OVERLAY_CACHE is not _UNSET:
        return _OVERLAY_CACHE or None
    mod = None
    why = ""
    try:
        import sys as _sys  # noqa: PLC0415
        mod = _sys.modules.get("overlay_daemon")
    except Exception as exc:  # noqa: BLE001
        why += "sysmodules:%s;" % type(exc).__name__
    if mod is None:
        try:
            from . import overlay_daemon as mod  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            why += "relative:%s;" % type(exc).__name__
            mod = None
    if mod is None:
        try:
            import overlay_daemon as mod  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            why += "top:%s;" % type(exc).__name__
            mod = None
    _OVERLAY_CACHE = mod if mod is not None else None
    try:
        logger.info("[bili][bg] overlay-instance pick=%s why=%s",
                    getattr(mod, "__name__", "-"), why or "-")
    except Exception:  # noqa: BLE001
        pass
    return _OVERLAY_CACHE
def _load_deliver():
    """解析陪伴插件的 proactive_say.deliver → (fn|None, 失败原因含异常类型)。"""
    errs = []
    try:  # ① 包内相对导入（与 continue_run.py 的出站唯一口同一路径，实网已证可用）
        from . import pc_outbound as proactive_say  # type: ignore  # noqa: PLC0415  P4a
        fn = getattr(proactive_say, "deliver", None)
        if callable(fn):
            return fn, ""
        errs.append("relative:deliver 不可调用")
    except Exception as exc:  # noqa: BLE001
        errs.append("relative:%s:%s" % (type(exc).__name__, str(exc)[:80]))
    try:  # ② 顶层导入（插件根在 sys.path 的环境）
        from . import pc_outbound as proactive_say  # type: ignore  # noqa: PLC0415  P4a
        fn = getattr(proactive_say, "deliver", None)
        if callable(fn):
            return fn, ""
        errs.append("top:deliver 不可调用")
    except Exception as exc:  # noqa: BLE001
        errs.append("top:%s:%s" % (type(exc).__name__, str(exc)[:80]))
    try:  # ③ 已加载模块兜底（完整包名已在 sys.modules 的情况）
        import sys as _sys  # noqa: PLC0415
        for name, mod in list(_sys.modules.items()):
            if name == "core.proactive_say" or name.endswith(".core.proactive_say"):
                fn = getattr(mod, "deliver", None)
                if callable(fn):
                    return fn, ""
    except Exception as exc:  # noqa: BLE001
        errs.append("sysmodules:%s" % type(exc).__name__)
    return None, " | ".join(errs) or "unknown"
def _deliver_fn():
    """懒加载陪伴插件 proactive_say.deliver：模块级缓存 + 一次性自检；注入优先。"""
    global _DELIVER_CACHE, _DELIVER_LAST_ERR
    if _DELIVER_OVERRIDE is not _UNSET:
        return _DELIVER_OVERRIDE
    if _DELIVER_CACHE is not _UNSET:
        return _DELIVER_CACHE
    fn, err = _load_deliver()
    _DELIVER_CACHE = fn if callable(fn) else None
    _DELIVER_LAST_ERR = "" if _DELIVER_CACHE is not None else (err or "unknown")[:300]
    try:  # 一次性自检：只在首次解析时打一条，不刷屏
        if _DELIVER_CACHE is not None:
            logger.info("[bili][bg] start-ack deliver self-check ok fn=%s.%s",
                        getattr(_DELIVER_CACHE, "__module__", "-"),
                        getattr(_DELIVER_CACHE, "__name__", "-"))
        else:
            logger.info("[bili][bg] start-ack deliver self-check FAIL why=%s",
                        _DELIVER_LAST_ERR)
    except Exception:  # noqa: BLE001
        pass
    return _DELIVER_CACHE
def _cfg_get(plugin, key, default):
    try:
        from . import cfg as _cfg  # noqa: PLC0415  单一配置访问器：只认点号键
        return _cfg.get(key, default)
    except Exception:  # noqa: BLE001 - 配置读失败按缺省走
        return default
def _truthy(v, default=True):
    if v is None:
        return default
    s = str(v).strip().lower()
    return s not in ("0", "false", "off", "no", "none", "", "disable", "disabled")
def start_ack_enabled(plugin):
    """面板开关（默认 True）：只读点号键 safety.start_ack_enabled。"""
    try:
        v = _cfg_get(plugin, "safety.start_ack_enabled", _UNSET)
        if v is not _UNSET:
            return _truthy(v)
    except Exception:  # noqa: BLE001
        pass
    return True
def _admin_ok(plugin, event):
    """管理员私聊判据：与 PCControlPlugin._deny 同源。判不了 → 不发（不误发）。"""
    try:
        deny = getattr(plugin, "_deny", None)
        if not callable(deny):
            return False
        return deny(event) is None
    except Exception:  # noqa: BLE001
        return False
def _task_auth():
    """r63：懒解析授权状态机（包内/同目录兜底；解析不到返回 None → 旧行为）。"""
    try:
        from pc_core import task_auth as _ta  # type: ignore  P4a
        return _ta
    except Exception:  # noqa: BLE001
        try:
            from pc_core import task_auth as _ta  # type: ignore  P4a
            return _ta
        except Exception:  # noqa: BLE001
            return None
def _start_ack_skip_reason(event, umo="") -> str:
    """r63 L1/A14 纯判据：内部续跑轮 / 非 pc 授权任务 都不发开跑反馈（返回原因，空=可发）。"""
    try:
        getter = getattr(event, "get_extra", None)
        marker = getter("bl_continue_round") if callable(getter) else None
        if marker:
            return "own_round"
        umo = str(umo or getattr(event, "unified_msg_origin", "") or "")
        ta = _task_auth()
        if ta is not None and umo:
            try:
                if not ta.is_authorized(umo):
                    return "pc_unauthorized"
            except Exception:  # noqa: BLE001 - 授权判据异常按旧行为（可发）
                return ""
        return ""
    except Exception:  # noqa: BLE001 - fail-open：判据异常按旧行为
        return ""
def lease_owned() -> bool:
    """r63 L2：当前 overlay 会话是否由本后台租约自己开启（bg origin 判据）。只读 fail-open。"""
    try:
        with _LOCK:
            return bool(_OWNED)
    except Exception:  # noqa: BLE001
        return False
def _load_proactive_say():
    """懒加载 core.proactive_say（feedback_text 用）；解析不到返回 None（fail-open）。"""
    global _PS_CACHE
    if _PS_CACHE is not _UNSET:
        return _PS_CACHE
    mod = None
    try:
        from . import pc_outbound as mod  # noqa: PLC0415  P4a
    except Exception:  # noqa: BLE001
        try:
            from . import pc_outbound as mod  # noqa: PLC0415  P4a
        except Exception:  # noqa: BLE001
            try:
                import sys as _sys  # noqa: PLC0415
                for _name, _m in list(_sys.modules.items()):
                    if _name == "core.proactive_say" or _name.endswith(".core.proactive_say"):
                        mod = _m
                        break
            except Exception:  # noqa: BLE001
                mod = None
    _PS_CACHE = mod
    return mod
_PS_CACHE = _UNSET
_INTERNAL_HINTS = ("自主续跑", "目标：", "进度：", "里程碑", "#SAY")
def _event_task(event) -> str:
    """用户这条消息的原文（续跑轮由 continue_run 挂 _bg_task 传当前目标）；内部提示词一律不算任务。"""
    try:
        for name in ("_bg_task", "message_str", "message", "text"):
            value = getattr(event, name, None)
            if not isinstance(value, str) or not value.strip():
                continue
            text = " ".join(value.split())
            if any(hint in text for hint in _INTERNAL_HINTS):
                continue
            return text[:60]
    except Exception:  # noqa: BLE001
        pass
    return ""
def _start_facts(tool=None, tool_args=None, *, plugin=None, event=None) -> dict:
    """开跑反馈的可用事实：任务优先取用户原话，其次工具参数里的自然语言字段；抽取失败返回空 dict。"""
    try:
        args = dict(tool_args or {}) if hasattr(tool_args, "keys") else {}
    except Exception:  # noqa: BLE001
        args = {}
    def _pick(*names):
        for name in names:
            try:
                value = args.get(name)
            except Exception:  # noqa: BLE001
                value = None
            if value:
                text = " ".join(str(value).split())
                if text:
                    return text[:40]
        return ""
    try:
        tool_name = str(_tool_name(tool) or "")[:24]
    except Exception:  # noqa: BLE001
        tool_name = ""
    task = _event_task(event) or _pick("goal", "task", "query", "prompt", "text", "title")
    return {"task": task, "tool": tool_name}
def _ack_marker(event):
    """同一 event（同一轮）只发一次的标记；对象不能挂属性时退回进程内 id 表。"""
    try:
        if getattr(event, "_bg_start_ack_done", False):
            return False
        setattr(event, "_bg_start_ack_done", True)
        return True
    except Exception:  # noqa: BLE001
        k = id(event)
        with _LOCK:
            seen = _COUNTS.setdefault("_seen_ids", {})  # type: ignore[arg-type]
            if k in seen:
                return False
            seen[k] = time.time()
            return True
async def on_tool_start(plugin, event, tool, tool_args=None):
    """钩子：任何工具开始。绝不影响工具执行（全程 try/except、无 await 阻塞点）。"""
    try:
        with _LOCK:
            _COUNTS["tool_start"] = int(_COUNTS.get("tool_start") or 0) + 1
        _lease_start(tool, tool_args)
    except Exception:  # noqa: BLE001
        logger.debug("[bili][bg] 租约开始跳过", exc_info=True)
    try:
        await _maybe_start_ack(plugin, event, tool, tool_args)
    except Exception:  # noqa: BLE001
        logger.debug("[bili][bg] 开跑反馈跳过", exc_info=True)
    return True
async def on_tool_end(plugin, event, tool, tool_args=None, tool_result=None):
    """钩子：工具返回。只停该工具的续期，保留尾巴；绝不 end 别人的会话。"""
    try:
        with _LOCK:
            _COUNTS["tool_end"] = int(_COUNTS.get("tool_end") or 0) + 1
        _lease_end(tool)
    except Exception:  # noqa: BLE001
        logger.debug("[bili][bg] 租约结束跳过", exc_info=True)
    return True
def _stop_gate_active():
    """r70：取 overlay_daemon 的「用户已叫停」门（同 r35 单真源）；daemon 不可用视为无门。"""
    try:
        d = _overlay()
        fn = getattr(d, "stop_gate_active", None) if d is not None else None
        return bool(fn()) if callable(fn) else False
    except Exception:  # noqa: BLE001
        return False
def _lease_start(tool, tool_args):
    name = _tool_name(tool) or "?"
    stage = derive_stage(tool, tool_args)
    hint = derive_hint(tool, tool_args)
    now = time.time()
    if _stop_gate_active():
        # r70（要求1）：用户已叫停 → 同轮后续工具不得再 begin 覆盖层
        logger.info("[bili][bg] lease skipped reason=user-stop tool=%s", name)
        return
    with _LOCK:
        ent = _ACTIVE.get(name)
        if ent is None:
            _ACTIVE[name] = {"stage": stage, "hint": hint, "t0": now, "n": 1}
        else:
            ent["stage"] = stage
            ent["hint"] = hint
            ent["n"] = int(ent.get("n") or 1) + 1
            ent["t0"] = min(float(ent.get("t0") or now), now)
    _ensure_thread()
    _WAKE.set()
def _lease_end(tool):
    global _DRAIN_UNTIL, _GRACE_UNTIL
    name = _tool_name(tool) or "?"
    now = time.time()
    if _stop_gate_active():
        # r70（要求4）：叫停门内不再重设 10s 尾巴 / 60s 宽限，避免最后一次工具结束又把存活拖长
        with _LOCK:
            _ACTIVE.pop(name, None)
            _DRAIN_UNTIL = 0.0
            _GRACE_UNTIL = 0.0
        _WAKE.set()
        logger.info("[bili][bg] lease end under stop-gate tool=%s grace=0", name)
        return
    with _LOCK:
        ent = _ACTIVE.get(name)
        if ent is not None:
            ent["n"] = int(ent.get("n") or 1) - 1
            if ent["n"] <= 0:
                _ACTIVE.pop(name, None)
        if not _ACTIVE:
            _DRAIN_UNTIL = now + float(TAIL_SEC)
            # r52（要求2）：工具全部返回后进入「尾巴 + 宽限窗」，不再 10s 就 teardown；
            # 下一轮工具开始 → plan_tick 返回 renew（复用同一 lease），没有消失/重现。
            _GRACE_UNTIL = now + float(TAIL_SEC) + float(LEASE_GRACE_SEC)
    _WAKE.set()
def _ensure_thread():
    global _THREAD
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return True
        t = threading.Thread(target=_loop, name="bb-bg-lease", daemon=True)
        try:
            t.start()
        except Exception:  # noqa: BLE001 - 线程都起不来也只当没画
            _THREAD = None
            return False
        _THREAD = t
        return True
def _apply(now, action, tool, hint, reason):
    """真正调用 daemon；任何异常只记 debug（fail-open）。
    """
    global _LAST_TOUCH, _OWNED
    daemon = _overlay()
    try:
        if action == "begin":
            ok = bool(daemon.begin(reason or "bg-begin"))
            if ok:
                _OWNED = True
                _renew_daemon(daemon, tool, hint, "bg-begin")
        elif action == "renew":
            _renew_daemon(daemon, tool, hint, str(reason or "bg-renew"))
        elif action == "end":
            daemon.end(reason or "bg-done")
            _OWNED = False
        else:
            return
        with _LOCK:
            _LAST_TOUCH = float(now)
            _COUNTS[action] = int(_COUNTS.get(action) or 0) + 1
    except Exception:  # noqa: BLE001
        logger.debug("[bili][bg] daemon 调用失败 action=%s", action, exc_info=True)
def hold(reason="", sec=None):
    """r52（要求2）：续跑链在跑 → 把保留窗推到 now+HOLD_SEC，续租同一份 lease。
    只延长「保留窗口」，绝不新开 begin；daemon/线程不可用时 fail-open 返回 False。
    """
    global _GRACE_UNTIL
    try:
        if _stop_gate_active():   # r70：叫停门内不延长保留窗
            return False
        now = time.time()
        win = float(HOLD_SEC if sec is None else sec)
        with _LOCK:
            _GRACE_UNTIL = max(float(_GRACE_UNTIL or 0.0), now + win)
        _ensure_thread()
        _WAKE.set()
        logger.debug("[bili][bg] lease hold reason=%s grace=%.1fs", reason or "-", win)
        return True
    except Exception:  # noqa: BLE001
        return False
def release(reason=""):
    """r52（要求2/5）：她真停时立刻收掉宽限 lease（end 自己的会话），残留 0 窗口。
    只 end 由本租约 own 的会话；pc_ 自己的会话绝不动。fail-open，永不抛。
    """
    global _GRACE_UNTIL, _DRAIN_UNTIL, _OWNED
    try:
        with _LOCK:
            _GRACE_UNTIL = 0.0
            _DRAIN_UNTIL = 0.0
            owned = bool(_OWNED)
            _ACTIVE.clear()
        if owned:
            daemon = _overlay()
            try:
                if daemon is not None:
                    daemon.end(str(reason or "bg-release"))
            except Exception:  # noqa: BLE001
                logger.debug("[bili][bg] release end 失败", exc_info=True)
            with _LOCK:
                _OWNED = False
                _COUNTS["end"] = int(_COUNTS.get("end") or 0) + 1
        _WAKE.set()
        logger.info("[bili][bg] lease release reason=%s owned=%s", reason or "-", owned)
        return True
    except Exception:  # noqa: BLE001
        return False
def _loop():
    global _THREAD
    gen = _GEN
    try:
        while gen == _GEN:
            act = None
            action = tool = hint = reason = ""
            try:
                now = time.time()
                gated = _stop_gate_active()
                with _LOCK:
                    # 兜底：钩子漏掉 on_tool_end 的租约按硬上限丢弃，避免永久续期
                    for k, v in list(_ACTIVE.items()):
                        if now - float(v.get("t0") or now) > float(MAX_LEASE_SEC):
                            _ACTIVE.pop(k, None)
                    if gated:
                        # r70（要求1/4）：叫停门内不 begin、不 renew，尾巴/宽限一律清零
                        _ACTIVE.clear()
                        _DRAIN_UNTIL = 0.0
                        _GRACE_UNTIL = 0.0
                        act = []
                        action, tool, hint, reason = "", "", "", ""
                        drain, grace = 0.0, 0.0
                    else:
                        act = [(v.get("stage"), v.get("hint")) for v in _ACTIVE.values()]
                        action, tool, hint, reason = plan_tick(
                            now, act, _DRAIN_UNTIL, _LAST_TOUCH, _OWNED,
                            *_session_snapshot(), grace_until=_GRACE_UNTIL)
                        drain, grace = _DRAIN_UNTIL, _GRACE_UNTIL
                if action:
                    _apply(now, action, tool, hint, reason)
                elif not act and drain <= now and grace <= now:
                    with _LOCK:
                        if (not _ACTIVE and _DRAIN_UNTIL <= time.time()
                                and _GRACE_UNTIL <= time.time()):
                            _THREAD = None
                            return
            except Exception:  # noqa: BLE001
                logger.debug("[bili][bg] 租约线程单拍失败", exc_info=True)
            _WAKE.wait(float(TICK_SEC))
            _WAKE.clear()
    except Exception:  # noqa: BLE001
        pass
    finally:
        if gen == _GEN:
            with _LOCK:
                _THREAD = None
def _session_snapshot():
    """daemon.status() 的安全快照 → (session_active, session_tool)。"""
    daemon = _overlay()
    if daemon is None:
        return (False, "")
    try:
        st = daemon.status() or {}
        return (bool(st.get("session_active")), str(st.get("tool") or ""))
    except Exception:  # noqa: BLE001
        return (False, "")
async def _maybe_start_ack(plugin, event, tool, tool_args):
    """每轮首个工具调用 → 一句开跑反馈（同一 event 只发一次）。"""
    if event is None or not _ack_marker(event):
        return False
    # r63 L1/A14：内部续跑轮（合成 event）不再重复「开跑反馈」；非 pc 授权任务（纯聊天/图片编辑
    # 等 bg 租约）也不发——「开跑」只在用户明确让操作电脑的任务里说一次。
    _why = _start_ack_skip_reason(event)
    if _why:
        _note_ack("skip", why="r63:" + _why, text="")
        return False
    stage = derive_stage(tool, tool_args)
    with _LOCK:
        _ACK["last_tool"] = _tool_name(tool)
    if not start_ack_enabled(plugin):
        _note_ack("skip", why="面板开关关闭", text="")
        return False
    if not _admin_ok(plugin, event):
        _note_ack("skip", why="非管理员私聊", text="")
        return False
    deliver = _deliver_fn()
    if not callable(deliver):
        _note_ack("skip",
                  why="陪伴插件 proactive_say 不可用（import 解析失败）: "
                      + str(_DELIVER_LAST_ERR or "unknown"),
                  text="")
        return False
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    facts = _start_facts(tool, tool_args, plugin=plugin, event=event)
    # 缺陷④：默认路径是人格自己回（capability_hint 已把她该做什么注给她，让她自己组织语言）；
    # 插件不再替人格说开跑式整句。只有人格**明确沉默/超时**
    # （pc_outbound.mark_persona_silent 置位）才允许启用兜底句表，且日志带 source=template_fallback。
    ps = _load_proactive_say()
    if ps is None or not callable(getattr(ps, "fallback_text", None)):
        _note_ack("skip", why="兜底句表不可用（pc_outbound 未接线）", text="")
        return False
    try:
        if not bool(getattr(ps, "FALLBACK_ENABLED", True)):
            _note_ack("skip", why="兜底句表已整体关闭", text="")
            return False
        if not ps.persona_silent(umo):
            _note_ack("skip", why="persona_first（默认人格自己回，插件沉默）", text="")
            logger.info("[bili][bg] start_ack_defer umo=%s task=%r stage=%s source=persona",
                        umo, str(facts.get("task") or "")[:40], stage)
            return False
        text = str(ps.fallback_text("start", stage=stage) or "")
    except Exception as exc:  # noqa: BLE001 - 判定失败按「人格优先」跳过（fail-open）
        text = ""
        with _LOCK:
            _ACK["last_ack_error"] = "%s: %s" % (type(exc).__name__, str(exc)[:120])
    if not text:
        _note_ack("skip", why="没有可说的话（兜底表空，按 fail-open 跳过）", text="")
        return False
    _saved_budget = _raise_persona_budget(ps)
    try:
        import asyncio  # noqa: PLC0415
        ok, why = await asyncio.wait_for(
            deliver(plugin, umo, text, bvid="", kind="start"),
            timeout=ACK_DELIVER_TIMEOUT_SEC)
    except TypeError:  # 旧桩/旧签名不认 kind：退回不带 kind 的调用（等价发同一句）
        try:
            ok, why = await asyncio.wait_for(deliver(plugin, umo, text, bvid=""),
                                             timeout=ACK_DELIVER_TIMEOUT_SEC)
        except Exception as exc:  # noqa: BLE001
            ok, why = False, "%s: %s" % (type(exc).__name__, str(exc)[:120])
    except Exception as exc:  # noqa: BLE001 - 投递失败绝不拖住工具
        ok, why = False, "%s: %s" % (type(exc).__name__, str(exc)[:120])
    finally:
        _restore_persona_budget(ps, _saved_budget)
    if ok:
        _note_ack("sent", why=str(why or ""), text=text, umo=umo,
                  source="template_fallback")
        return True
    _note_ack("skip", why=str(why or "deliver 返回 False"), text="")
    return False
def _note_ack(kind, why="", text="", umo="", source=""):
    with _LOCK:
        if kind == "sent":
            _ACK["sent"] = int(_ACK.get("sent") or 0) + 1
            _ACK["last_sent"] = str(text or "")[:120]
            _ACK["last_source"] = str(source or "persona")
            _ACK["last_skip"] = ""
            _ACK["last_skip_why"] = ""
            logger.info("[bili][bg] start_ack_sent umo=%s source=%s text=%s",
                        umo, _ACK["last_source"], str(text)[:60])
        else:
            _ACK["skip"] = int(_ACK.get("skip") or 0) + 1
            _ACK["last_skip"] = "start_ack_skip"
            _ACK["last_skip_why"] = str(why or "")[:160]
            logger.info("[bili][bg] start_ack_skip why=%s tool=%s",
                        _ACK["last_skip_why"], _ACK.get("last_tool") or "-")
def status():
    """诊断快照（drill / 排查用）。fail-open。"""
    try:
        with _LOCK:
            act = {k: dict(v) for k, v in _ACTIVE.items()}
            return {"ok": True, "active": act, "owned": bool(_OWNED),
                    "drain_until": float(_DRAIN_UNTIL), "last_touch": float(_LAST_TOUCH),
                    "grace_until": float(_GRACE_UNTIL), "lease_grace_sec": float(LEASE_GRACE_SEC),
                    "thread_alive": bool(_THREAD is not None and _THREAD.is_alive()),
                    "counts": dict(_COUNTS), "ack": dict(_ACK)}
    except Exception:  # noqa: BLE001
        return {"ok": False}
def reset_for_tests(overlay=_UNSET, deliver=_UNSET):
    """drill 用：停线程、清内存态；可注入假 daemon / 假 deliver。"""
    global _THREAD, _ACTIVE, _DRAIN_UNTIL, _GRACE_UNTIL, _LAST_TOUCH, _OWNED, _GEN
    global _OVERLAY_OVERRIDE, _DELIVER_OVERRIDE, _ACK
    global _OVERLAY_CACHE, _DELIVER_CACHE, _DELIVER_LAST_ERR
    with _LOCK:
        _GEN += 1
        _THREAD = None
        _ACTIVE = {}
        _DRAIN_UNTIL = 0.0
        _GRACE_UNTIL = 0.0
        _LAST_TOUCH = 0.0
        _OWNED = False
        _OVERLAY_OVERRIDE = overlay
        _DELIVER_OVERRIDE = deliver
        _OVERLAY_CACHE = _UNSET
        _DELIVER_CACHE = _UNSET
        _DELIVER_LAST_ERR = ""
        _ACK = {"sent": 0, "skip": 0, "last_sent": "", "last_skip": "",
                "last_skip_why": "", "last_tool": ""}
        _COUNTS.update({"tool_start": 0, "tool_end": 0, "begin": 0, "renew": 0, "end": 0})
    _WAKE.clear()
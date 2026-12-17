"""电脑能力提示：仅管理员私聊且本轮带看屏/操作意图时，往 system_prompt 追加一句工具事实。
R14 约束：不改人格、不进记忆、不产生任何外发，只追加 system_prompt；
管理员门禁复用 main.py 的 plugin._deny；任何异常由调用方 fail-open 兜住。
文案刻意做窄：只解决「她有两个截屏工具时选错/不选」这一件事。
2026-11-23 round2 变更（取证驱动）：
- 加 INFO 取证日志（只在命中意图词时打印一行，避免刷屏）：private/admin/hit/sys 长度，
  用于判定「提示没注入」还是「注入了但被历史惯性压过」；
- 文案改为「显式推翻历史'看不见'结论 + 控件树语义 + 确认/回报」：历史里她已连续多轮
  说看不见，单纯写「别说看不见」压不过一致性惯性（think 块有'前面已经反复说过'）。
2026-11-23 R15（流程经验，走插件自己的知识库 pc_ops，不写视频库）：
- 意图词扩到操作动词 + 常见 App；命中 App 流程时改注入「流程步骤 + rev」摘要，
  总长仍严格 ≤ MAX_CHARS（用更短的基础文案给步骤腾预算）；
- 写回：on_request 开头先看 req.tool_calls_result（上一轮 pc_* 结果），按 pending 流程
  记成功/失败；能解析出控件名就记步骤名，解析不到只记工具级证据；同轮同步骤只记一次、
  跨轮按 tool_call_id 去重（工具结果会在后续多轮请求里重复出现）；
- 流程经验模块 kb 异常一律 fail-open（只 warning，注入与工具不受影响）。
2026-11-23 R16（指针式，反重复）：
- 注入不再贴步骤原文/证据/成功失败计数，只给
  「查哪一条（key/rev/步骤数）」的指针，避免同一份步骤两处维护漂移。
2026-11-23 R17（真证据判定）：
- R16 的 kb_in_prompt 在注入后搜 key，而注入文案本身就含 key → 恒 True（自证）。
  改为取「注入前」prompt 快照（pre = system_prompt + extra_user_content_parts），
  只搜知识库正文才会带的东西（首个步骤文本 / 「流程经验·<App>」正文标记），
  key 不算证据；日志拆 kb_in_prompt=True/False + kb_pre=step/key/none 三态。
2026-11-23 R18（混合分层·事件驱动 + 语义入口）：
- 写回改事件驱动：本地计数每次照写，宿主知识库文档只在事件触发时重写；日志加
  event=first_ok|fail|correct|milestone|count_only（count_only 也打，便于核对没漏记）；
- 每次 pc_* 结果更新每个会话的「最近界面控件名」；pc_screen(action=elements) 成功时按元素名
  自动提取界面判别式 seen，交给 flow_kb 存 states（语义 mean 等 note 补）；
- 新增 note()：pc_flow:note 工具的校验入口（仅当该 App 有 pending 事实才接受；note 里
  引号内控件名必须 ⊆ 最近控件树，否则整句拒绝、条目不污染）；
- 注入（_flow_hint）加一行「上次界面判别：seen → mean」（总长仍 ≤ MAX_CHARS）；
- 用户消息纠正（否定词 + 命中流程/pending）走 record_correction：显式事件必写文档。
2026-11-23 round9（坐标契约 + 读屏优先级）：
- TEXT/SHORT 都加四条硬约束：读屏先 pc_screen(action=elements)（文本≈400token）、确需画面才
  pc_screen(action=look) 一次且读数×ratio、每轮取图≤2、禁止 shell screencapture/cliclick/读图文件绕行；
- 读屏幕文字（聊天记录等）先看 AX，读不到如实说，不得拿发消息代替读；
- 点击后 front_app 与预期不符 ⇒ 停下重读界面，不连点；MAX_CHARS 240→300 容纳这四条。
2026-11-23 round14（读屏硬上限）：
- 提示词「每轮≤2」升级为代码硬约束：screen_look_gate() 按 (umo, round) 计数，同一轮
  第 3 次起返回 {"ok": false, "msg": ...}，不再截图；计数只存在 _FLOW_STATE[umo]，
  每轮注入提示时由 _begin_round() 归零（与 first_ok 的 round 同一口径）。
- 接线点在 cua/main.py 的 pc_screen(action=look) 开头（见函数 docstring）：
  本轮按纪律不改 main.py（round15 速度改造并行），由 Lead 合并。
"""
import asyncio
import hashlib
import json
import time
from typing import Any
from . import cfg as _cfg  # 单一配置访问器：只认点号键
try:  # P5：记忆读写边界（纯 stdlib；drill 按文件路径加载时退回顶层 import）
    from . import memory_boundary as _memory_boundary
except Exception:  # noqa: BLE001 - 拿不到就整条读通道关闭（fail-open，绝不加依赖）
    _memory_boundary = None  # type: ignore[assignment]
try:  # Jev 前置闸（纯 stdlib；asker 由 main.py 注入，未注入 = 全链路 fail-open）
    from pc_core import decision_gate as _decision_gate  # type: ignore
except Exception:  # noqa: BLE001 - 拿不到就等价于「无 Jev」，行为与改造前完全一致
    _decision_gate = None  # type: ignore[assignment]
try:  # 关键词意图表（pc_core.task_auth）——Jev 兜底判定的锚点，纯 stdlib
    from pc_core import task_auth as _task_auth  # type: ignore
except Exception:  # noqa: BLE001
    _task_auth = None  # type: ignore[assignment]
from .log import get_logger  # P4a：不 import astrbot（硬约束）
logger = get_logger(__name__)
try:  # P4a：新插件自己的面板文本适配层（纯 stdlib）
    from . import panel_text as _panel_text
except Exception:  # noqa: BLE001 - 不可用时一律用内置默认
    _panel_text = None
INTENT_WORDS = (
    "屏幕", "电脑", "桌面", "验证码", "显示器", "远程", "dsh", "DSH", "链接",
    # R15：操作动词与常见 App 也算「要你操作电脑」的意图（用户说「打开微信」就该给流程经验）
    "打开", "启动", "点开", "进入", "点击", "登录", "关掉", "关闭", "退出",
    "微信", "WeChat", "wechat", "浏览器", "网易云",
)
TEXT = (
    # round9 坐标契约：读屏优先级 + 禁绕行 + 读文字/读消息通道 + 点击后前台校验（硬约束）
    "操作电脑时先一句确认，再调 pc_screen(action=elements)"
    "（别用 companion_v2_screen_capture）。读屏优先其文本（≈400token）；"
    "确需画面才 pc_screen(action=look) 截一次（降采样图，读数×ratio 才是逻辑坐标），每轮≤3（点后可多 1 次复核）；"
    "禁止 shell screencapture/cliclick/读图文件绕行。"
    "读屏幕文字先看 AX，没有就 look 读图一次；读不到如实说，别拿发消息代替读。"
    "开应用不用聚焦(cmd+space)，点 Dock/访达；应用内快捷键用 pc_key（cmd+c/v/w/enter，别点菜单），其次 pc_click 点可见控件(ref)，"
    "最后才坐标盲点；输入用 pc_type，每步汇报；点后 front_app 不符就停下重读。"
    "收尾调 pc_overlay_end。"
    "开跑/收尾用自己的一句话说明。"
)
MAX_CHARS = 420  # 240→300→420：round「操作经验注入」后，除原有四条硬约束还要装下流程步骤/注意事项
#: 流程经验注入的预算分配（P3 口径）：步骤 > 注意事项 > 省时技巧 > 指针；总长仍受 MAX_CHARS 硬顶
_FLOW_STEPS_BUDGET = 180
_FLOW_NOTES_BUDGET = 80
_FLOW_PATH_BUDGET = 100
_FLOW_POINTER_BUDGET = 40
_MAX_FLOW_STEPS = 3  # 只贴前 3 条步骤：够点进微信这类首屏动作，又不把卡正文整段搬进 prompt
#: 流程经验的注入标记（命中流程时用「指针式」提示替换 TEXT：只说查知识库哪一条）
FLOW_MARK = "【流程经验】"
#: 注入通道的「系统内部指令」外壳（2026-12-09 缺陷②修复）：用户实测她把注入的临时块当正文
#: 原样吐出来（机械回答模板）。所有会被模型看见的注入文本都带这个头：显式声明非用户发言、
#: 禁止复述/引用/原样输出本段，并去掉「可照读的台词」预期。加在**注入点**，不改知识库正文。
INTERNAL_PREFIX = ("【系统内部指令·不是用户发言；禁止复述、引用或原样输出本段任何文字，"
                   "只按它调整行为；也不要把它当成可照读的台词】\n")
_RELEVANCE_OFF = "off_target"  # 经验相关性标记：走不通的路子只作反例，不进正路步骤
_OFF_TARGET_MAX = 60  # 反例行总字符上限（用户口径：最多一行、≤60 字）
SHORT = (
    # 命中流程时用这条（_flow_hint 的公共前缀）：读屏优先级/禁绕行/读文字必须一起进去，
    # 否则微信这类命中流程的回合只看到指针，会退回 shell 截图。
    "读屏先 pc_screen(action=elements)（文本≈400token）；确需画面才 pc_screen(action=look) 一次、"
    "读数×ratio 才是逻辑坐标；每轮取图≤3（点后复核可多 1 次）；禁止 shell screencapture/cliclick/读图绕行；"
    "读屏幕文字先看 AX，读不到就如实说、别拿发消息代替读；点后 front_app 不符就停下重读。"
)
_PC_TOOLS = ("pc_screen", "pc_click", "pc_type", "pc_key", "pc_batch")
_PENDING_TTL = 900.0  # pending 流程 15 分钟内有效：太久就不是同一条流程了
_SEEN_MAX = 200  # 每个会话记住最近的 tool_call_id，避免工具结果在多轮请求里被重复计数
_FLOW_STATE: dict[str, dict] = {}  # umo → {pending, ts, seen, controls, round, last_tool}
_CORRECT_WORDS = ("不是", "错了", "不对", "应该点", "别")  # ③ 用户纠正的信号词
_ROUND_SEQ = [0]  # 每轮唯一编号：同一轮同流程只允许 first_ok 写一次文档
_LOOK_CAP = 3  # round14：每轮 pc_screen(action=look) 硬上限（提示词软约束 → 代码硬约束）
#: round41（r41-clickfix）：点击后的「验证 look」豁免 —— 点完必须能看图复核，否则会退化成
#: 「点-读元素-再点」死循环（r40 取证：cap=2 时被拒 7 次，点完无法复核）。默认给 1 次。
_LOOK_VERIFY_EXTRA = 1
_CLICK_VERIFY_WINDOW = 8.0  # 点击后 8 秒内的 look 视为「验证 look」
_LOOK_DENY = ("本轮已读屏 {n} 次，请改用 pc_screen(action=elements)（更省 token）；"
              "需要看清晰细节用 scale=verify")
def _cfg_int(plugin, key, default):
    """从单一配置访问器读整数（缺键/类型不对/异常 → default），fail-open 的配置驱动。"""
    try:
        raw = _cfg.get(key)
        if raw is not None:
            val = int(raw)
            if val >= 0:
                return val
    except Exception:  # noqa: BLE001 - 配置异常绝不影响读屏
        pass
    return int(default)
def _look_cap(plugin=None):
    """本轮 look 上限（配置 cua_look_cap，默认 3）；"点击后验证 look"再放宽 _LOOK_VERIFY_EXTRA 次。
    返回 (cap, extra)：extra>0 表示本次额外豁免（点击后验证）。纯逻辑，drill 断言。
    """
    cap = _cfg_int(plugin, "screen.look_cap", _LOOK_CAP)
    extra = _cfg_int(plugin, "screen.look_verify_extra", _LOOK_VERIFY_EXTRA)
    try:
        clicked_ago = time.time() - float(getattr(plugin, "_last_click_at", 0.0) or 0.0)
        if 0.0 <= clicked_ago <= _CLICK_VERIFY_WINDOW:
            return cap + extra, extra
    except Exception:  # noqa: BLE001
        pass
    return cap, 0
def _next_round() -> str:
    _ROUND_SEQ[0] += 1
    return "r%d" % _ROUND_SEQ[0]
def _begin_round(state: dict) -> None:
    """开新一轮：round_id 换新 + round14 读屏计数归零（同一轮内计数累加）。"""
    state["round"] = _next_round()
    state["look_round"] = state["round"]
    state["look_n"] = 0
def screen_look_gate(plugin=None, event=None) -> dict:
    """pc_screen(action=look) 每轮硬上限判定（round14）：第 3 次起拒绝，不改其它行为。
    接线点（Lead 合并用）：cua/main.py 的 pc_screen(action=look) 开头、
    _cua_deny 之后加两行：
        gate = _pc_hint.screen_look_gate(self, event)
        if not gate.get("ok"):
            return json.dumps(gate, ensure_ascii=False)
    通过时返回 {"ok": True, "count": n, "cap": 2}，照常截图（图不额外下发）。
    计数键 = (umo, state["round"])：同一轮同 umo 累加，_begin_round() 每轮归零；
    round 为空（本轮没注入提示，极少见）时按 umo 持续计数，不会静默清零。
    任何异常 fail-open（ok=True）：绝不因计数把看屏拦死。
    """
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        cap, extra = _look_cap(plugin)
        if not umo:
            return {"ok": True, "count": 0, "cap": cap}
        state = _state(umo)
        rnd = str(state.get("round") or "")
        if str(state.get("look_round") or "") != rnd:
            state["look_round"] = rnd
            state["look_n"] = 0
        state["look_n"] = int(state.get("look_n") or 0) + 1
        count = state["look_n"]
        logger.info("[bili][pc_look_cap] umo=%s round=%s count=%s cap=%s extra=%s",
                    umo, rnd or "-", count, cap, extra)
        if count > cap:
            return {"ok": False, "msg": _LOOK_DENY.format(n=cap), "count": count, "cap": cap,
                    "hint": ("点完要复核可先用 pc_screen(action=elements, since=...) 看控件树 diff；"
                             "确需看图，下一轮再看")}
        return {"ok": True, "count": count, "cap": cap, "verify_extra": extra}
    except Exception as exc:  # noqa: BLE001 - 计数异常绝不影响看屏主链
        logger.warning("[bili][pc_look_cap] warn=%r（fail-open）", exc)
        return {"ok": True, "count": 0, "cap": _LOOK_CAP}
def _is_correction(text: Any) -> bool:
    return any(word in str(text or "") for word in _CORRECT_WORDS)
def _user_text(event) -> str:
    return str(getattr(event, "message_str", "") or "")
def _private(event) -> bool:
    fn = getattr(event, "is_private_chat", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return ":FriendMessage:" in str(getattr(event, "unified_msg_origin", "") or "")
def _admin(plugin, event) -> bool:
    deny = getattr(plugin, "_deny", None)
    if not callable(deny):
        return False
    try:
        return deny(event) is None
    except Exception:
        return False
#: 每轮（用户消息）唯一键：Jev 每轮最多 2 次调用 / 同一轮同问题不重复问的计数维度
_TURN_SEQ = [0]
#: Jev 判「要看画面」时给提示补的一句（只在 MAX_CHARS 预算内追加）
_CHANNEL_SHOT_LINE = ("本轮要看画面：pc_screen(action=look) 一次即可（≤1200token），"
                      "随后用 elements 校核。")
#: r74：单次注入的最小必要提示（只在「必须和用户交流」时才用得上的一句话；
#: 人格设定 / 任务无关内容一律不进 prompt，用户口径：她只需要 cua 给的那点信息）。
PC_HINT_MINIMAL = ("需配合时用一句普通话说明并等回复；"
                   "pc_screen 读屏；开应用点 Dock/访达，不用聚焦；应用内快捷键 pc_key，其次 pc_click，"
                   "最后才坐标盲点。")
#: r76（P5-a）：safety.continuous_run=开（默认）时的注入口径。
#: 用户原话：「默认连续执行打开，任务可以连续执行直到完成所有目标」；
#: 停止条件只剩不可逆/高风险操作或用户信息缺失。
PC_HINT_MINIMAL_CONTINUOUS = (
    "一次把当前任务做完，中途不要为了确认而停下；不可逆/高风险/缺信息才问。"
    "pc_screen；Dock开应用不用聚焦；快捷键pc_key优先，再点控件，最后盲点。")
def continuous_run_enabled() -> bool:
    """r76（P5-a）：safety.continuous_run 开关（默认 True=连续执行）。
    配置层异常时按默认 True 处理（新默认：一次做完；需要旧行为就显式关掉）。
    """
    try:
        from . import cfg as _cfg  # noqa: PLC0415 - 惰性导入，避免 hook 模块硬依赖
        return bool(_cfg.get("safety.continuous_run", True))
    except Exception:  # noqa: BLE001
        return True
#: 同一用户回合内工具循环会重复触发 on_request：用「原话 + 时间窗」判同一轮（秒）
OVERLAY_TURN_DEDUPE_SEC = 30.0
def pc_hint_minimal() -> str:
    """r74 最小注入文本（单次注入字符数从 MAX_CHARS 级降到一句话级）。
    r76（P5-a）：safety.continuous_run 开（默认）→ 注入「一次做完、别为确认停下」的约束；
    关 → 恢复旧口径（需要配合/确认就一句话说明并等回复）。
    """
    if continuous_run_enabled():
        return PC_HINT_MINIMAL_CONTINUOUS
    return PC_HINT_MINIMAL
def _turn_key() -> str:
    _TURN_SEQ[0] += 1
    return "t%d" % _TURN_SEQ[0]
def _front_app(plugin, event) -> str:
    """前台 App 名（只给 Jev 当上下文；拿不到就是空串，绝不抛异常）。"""
    for owner in (event, plugin):
        for attr in ("front_app", "_front_app", "last_app"):
            try:
                value = getattr(owner, attr, None)
                if isinstance(value, str) and value:
                    return value[:40]
            except Exception:  # noqa: BLE001
                continue
    return ""
async def _decision_intent(plugin, event, text, kw_intent, private, admin, turn_key) -> tuple:
    """入口闸（Jev 兜底）：关键词命中 0 延迟优先；未命中且管理员私聊时才问 Jev。
    fail-open 铁律：Jev 不可用/异常/超时/None → 返回 (kw_intent, None) 沿用现有行为。
    Jev 判否 → 只说一句理由并跳过工具提示注入（不修改原回复内容）。
    Jev 判是 → 只登记候选理解（task_auth.note_jev_candidate，绝不授权）。
    """
    if kw_intent or not (private and admin):
        return kw_intent, None
    if _decision_gate is None or _task_auth is None:
        return kw_intent, None
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    seen: dict = {}
    async def _judge(one_text):
        verdict = await _decision_gate.should_operate(
            one_text, app=_front_app(plugin, event), scope=umo, round_key=turn_key)
        seen["verdict"] = verdict
        return verdict
    try:
        kind, source = await _task_auth.intent_of_async(text, judge=_judge)
    except Exception:  # noqa: BLE001 - 判定异常绝不影响提示注入与聊天主链
        logger.warning("[bili][pc_decision] 入口闸异常（fail-open）", exc_info=True)
        return kw_intent, None
    if source == "jev":
        try:
            _task_auth.note_jev_candidate(umo, text)
        except Exception:  # noqa: BLE001
            pass
        logger.info("[bili][pc_decision] operate=yes（Jev 兜底命中关键词表未覆盖的说法）")
        return True, True
    if seen.get("verdict") is False:
        logger.info("[bili][pc_decision] operate=no（Jev 判否：只是聊天/提问，跳过工具提示注入）")
    return bool(kind), seen.get("verdict")
async def _channel_hint(hint, plugin, event, text, private, admin, turn_key) -> str:
    """通道闸：Jev 判「要看画面」时给提示补一句（≤MAX_CHARS）；否则原文不动。"""
    if _decision_gate is None or not (private and admin):
        return hint
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    try:
        channel = await _decision_gate.choose_channel(
            text, app=_front_app(plugin, event), scope=umo, round_key=turn_key)
    except Exception:  # noqa: BLE001 - 通道判定失败一律用现有提示
        return hint
    if channel != "shot":
        return hint
    room = MAX_CHARS - len(hint) - 1
    if room <= 0:
        return hint
    logger.info("[bili][pc_decision] channel=shot（补一句看画面提示，room=%d）", room)
    return hint + "\n" + _CHANNEL_SHOT_LINE[:room]
#: P4b：宿主内部消息段追加回调（main.py 注入；形如 fn(req, text) -> bool）。
#: P4a 把这条通道降级成 return False（等于能力提示静默失效），P4b 恢复为可注入。
_USER_PART_APPENDER = None
def set_user_part_appender(fn) -> None:
    """注入 extra_user_content_parts 追加实现（main.py 用 AstrBot TextPart 实现；None 恢复降级）。"""
    global _USER_PART_APPENDER
    _USER_PART_APPENDER = fn if callable(fn) else None
def _append_user_part(req, text: str) -> bool:
    """把同一要求挂到用户消息尾部（extra_user_content_parts）——比 system_prompt 更靠近对话末尾。
    round4 取证：round3 已把提示放到 system_prompt 末尾（tail_is_hint=True），但管理员 QQ 会话
    （history 40 条、8+ 轮拒绝）里模型 think 仍引用更早的「自我提醒」照旧拒绝；故再加一层
    「用户消息后追加块」（AstrBot 官方 ContentPart 通道，mark_as_temp 不落库）。异常一律 False。
    """
    parts = getattr(req, "extra_user_content_parts", None)
    if parts is None:
        return False
    try:
        part_text = INTERNAL_PREFIX + text if INTERNAL_PREFIX not in text else text
        for part in parts:
            if str(getattr(part, "text", "") or "") == part_text:
                return True
        # P4b：宿主内部消息段追加走 main.py 注入的回调（capability_hint 自身仍不 import astrbot）。
        if callable(_USER_PART_APPENDER):
            return bool(_USER_PART_APPENDER(req, part_text))
        return False  # 未接线（离线/降级）：fail-open，只走 system_prompt 主通道
    except Exception:  # noqa: BLE001 - 追加失败不影响 system_prompt 主通道
        return False
# ==== 2026-11-29 面板注入文本（voice_guard.* 文本字段）读取 ====
# 唯一读取实现 = runtime/panel_text.py：utf-8-sig + (mtime_ns, size) 缓存 + 先嵌套 voice_guard
# 分组 → 根级扁平键 → 扫一层嵌套字典；缺文件/坏 JSON/权限/编码/类型不对一律返回 ""，绝不外抛、
# import 期零 I/O。本文件只做「面板值优先，空或读失败用内置默认」的薄封装（默认值 = 下方常量）。
def _panel_text_or(key: str, default: str) -> str:
    """面板值优先；缺键/空值/读失败 → 内置默认（绝不外抛）。"""
    try:
        if _panel_text is not None:
            value = _panel_text.get_text(key)
            if value:
                return value
    except Exception:  # noqa: BLE001 - 读取异常绝不影响注入主链
        pass
    return default
def pc_hint_text() -> str:
    """PC 能力提示正文（TEXT 的面板替身；空/读失败=内置默认）。"""
    return _panel_text_or("pc_hint_text", TEXT)
def pc_hint_short() -> str:
    """流程命中时替代 TEXT 的短版提示（SHORT 的面板替身；空/读失败=内置默认）。"""
    return _panel_text_or("pc_hint_short", SHORT)
# ---- 流程经验（pc_ops 本地操作经验库，见 pc_plugin/flow_kb.py）------
def _flow_mod():
    """惰性导入流程经验模块：包内运行走相对导入，drill 走 sys.modules 里的同名模块。
    拿不到就返回 None（fail-open：退回原 TEXT 提示，写回静默跳过）。
    """
    try:
        from . import flow_kb as module  # noqa: PLC0415 - 惰性导入，避免 hook 模块硬依赖
        return module
    except Exception:  # noqa: BLE001 - drill 按文件路径加载时没有包上下文
        pass
    try:
        import flow_kb as module  # noqa: PLC0415
        return module
    except Exception:  # noqa: BLE001
        return None
def _stats_mod():
    """惰性导入路径统计模块（32b）：包内相对导入，drill 退回裸导入；拿不到 → None。"""
    try:
        from . import path_stats as module  # noqa: PLC0415
        return module
    except Exception:  # noqa: BLE001 - drill 按文件路径加载时没有包上下文
        pass
    try:
        import path_stats as module  # noqa: PLC0415
        return module
    except Exception:  # noqa: BLE001
        return None
# ==== 32b：首选路径一行注入（A）====
def _best_path_line(key: Any) -> str:
    """取该流程的高置信首选路径 → 单行提示；无经验/异常一律 ""（零注入 token）。
    硬要求：最多一行、≤100 字符、失败 fail-open（绝不打断对话）。
    """
    key_text = str(key or "").strip()
    if not key_text:
        return ""
    module = _flow_mod()
    if module is None:
        return ""
    try:
        line = str(module.best_path_hint(key_text) or "")
    except Exception as exc:  # noqa: BLE001 - 取提示失败 = 不注入（fail-open）
        logger.warning("[bili][pc_flow_hint] 首选路径提示失败（忽略）warn=%r", exc)
        return ""
    line = " ".join(line.split()).strip()  # 压成单行（换行/多空白一律抹掉）
    return line[:100] if line else ""
# ==== 32b：episode 成本回流（B）====
_EP_DONE: dict[str, float] = {}  # episode 去重 token → ts（同一 flow 同轮只记一次）
_EP_DONE_MAX = 256
def _ep_token(umo: str, round_id: str, key: str, kind: str) -> str:
    return "|".join(("step" if kind == "step" else str(kind or "step"),
                    str(umo or ""), str(round_id or ""), str(key or "")))
def _ep_claim(token: str) -> bool:
    """首次占用 token 返回 True；同 (flow, 轮, 类别) 已记过 → False（防重复计数）。"""
    if token in _EP_DONE:
        return False
    _EP_DONE[token] = time.time()
    if len(_EP_DONE) > _EP_DONE_MAX:
        for old in list(_EP_DONE)[:len(_EP_DONE) - _EP_DONE_MAX]:
            _EP_DONE.pop(old, None)
    return True
def _episode(module, key: str, state: dict) -> dict:
    """取/建当前 episode 的成本采集器（同 flow 同轮复用一个）。"""
    round_id = str(state.get("round") or "")
    ep = state.get("ep")
    if isinstance(ep, dict) and str(ep.get("key") or "") == key and str(ep.get("round") or "") == round_id:
        return ep
    if isinstance(ep, dict):
        _flush_episode(state)  # 上一条没结算先结算（不同 flow / 不同轮）
    ep = {"key": key, "round": round_id, "c": module.CostCollector(), "t0": time.time(),
          "fail": False, "fail_code": ""}
    state["ep"] = ep
    return ep
def _note_episode(state: dict, key: str, name: str, args: dict, data: dict, ok: bool) -> None:
    """把一次 pc_* 工具结果记进当前 episode 的成本采集器（拿不到的量保持 None）。"""
    try:
        if not key:
            return
        module = _stats_mod()
        if module is None:
            return
        ep = _episode(module, key, state)
        collector = ep.get("c")
        if collector is None:
            return
        collector.note_tool()  # 每次 pc_* 结果 = 一次工具往返
        if name == "pc_screen":
            action = str((args or {}).get("action") or "")
            if action == "look":
                collector.note_look()  # 截图视觉读取（权重最高）
            else:
                collector.note_ax()    # 控件树读取（文本≈400token）
        if not ok:
            collector.note_retry()  # 失败/重来 = 纯浪费
            ep["fail"] = True
            ep["fail_code"] = str(name or "tool") + "_fail"
    except Exception:  # noqa: BLE001 - 成本标注失败绝不影响写回
        logger.warning("[bili][pc_flow_cost] 成本标注失败（忽略）", exc_info=True)
def _flush_episode(state: dict) -> None:
    """episode 结束：采集器 → cost_units → flow_kb.record_path（同 flow 同轮只写一次）。"""
    ep = state.get("ep")
    if not isinstance(ep, dict):
        return
    state["ep"] = None
    key = str(ep.get("key") or "")
    collector = ep.get("c")
    if not key or collector is None:
        return
    try:
        module = _flow_mod()
        if module is None:
            return
        raw = collector.snapshot()
        # 墙钟只算工具活动时长（从首次工具到最近一次工具），不含「等用户回话」的空闲
        t0 = float(ep.get("t0") or 0.0)
        last = float(state.get("last_tool") or t0)
        raw["ms"] = round(max(0.0, last - t0) * 1000.0, 1)
        stats = _stats_mod()
        raw["cost"] = stats.cost_units(raw) if stats is not None else None
        if not _ep_claim(_ep_token("", str(ep.get("round") or ""), key, "step")):
            return
        module.record_path(key, path_id="step", ok=not bool(ep.get("fail")),
                           kind="ax", ref=key, cost=raw.get("cost"),
                           fail_code=str(ep.get("fail_code") or ""), safe=False)
        logger.info("[bili][pc_flow_cost] key=%s ok=%s tools=%s ax=%s look=%s retries=%s cu=%s",
                    key, not bool(ep.get("fail")), raw.get("tools"), raw.get("ax"),
                    raw.get("look"), raw.get("retries"), raw.get("cost"))
    except Exception:  # noqa: BLE001 - 回流失败只 warning，绝不影响对话
        logger.warning("[bili][pc_flow_cost] episode 结算失败 key=%s（忽略）", key, exc_info=True)
def flow_guard(plugin, key: Any) -> dict:
    """宏回放前取「缓存指纹 + 首选路径」（32b/C，fail-open：拿不到 → {}）。
    返回 {"expect_fp": dict, "path": {"id","kind"}}；没有统计/没有指纹时 expect_fp={}，
    回放侧不判 stale（宁可放行也不误杀）。
    """
    try:
        module = _flow_mod()
        stats = _stats_mod()
        key_text = str(key or "").strip()
        if module is None or stats is None or not key_text:
            return {}
        meta = module.read_meta(key_text)
        if not isinstance(meta, dict):
            return {}
        best = stats.best_path(meta) or {}
        fp = meta.get("fp")
        return {"expect_fp": dict(fp) if isinstance(fp, dict) else {},
                "path": {"id": str(best.get("id") or "macro"),
                         "kind": str(best.get("kind") or "macro")}}
    except Exception:  # noqa: BLE001 - 取不到守卫信息就不判 stale（fail-open）
        logger.warning("[bili][pc_flow_cost] 回放守卫读取失败（忽略）", exc_info=True)
        return {}
def record_flow_run(plugin, event, key: Any, result: Any, path: Any = None) -> bool:
    """宏回放结束 → 成本回流 + 路径统计落库（32b/B，同 flow 同轮只记一次）。
    dry_run 不计（零注入不构成 episode）；stale_fp/unauthorized 等失败也记账，
    fail_code 用回包 failed_at（stale 失效因此是一次 n_fail，不静默当成功）。
    """
    try:
        if not isinstance(result, dict) or result.get("dry_run"):
            return False
        key_text = str(key or "").strip()
        if not key_text:
            return False
        module = _flow_mod()
        stats = _stats_mod()
        if module is None or stats is None:
            return False
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        state = _state(umo)
        if not _ep_claim(_ep_token(umo, str(state.get("round") or ""), key_text, "macro")):
            return False
        signals = stats.collector_from_flow_run(result).snapshot()
        ok = bool(result.get("ok"))
        info = path if isinstance(path, dict) else {}
        module.record_path(key_text, path_id=str(info.get("id") or "macro"), ok=ok,
                           kind=str(info.get("kind") or "macro"), ref=key_text,
                           cost=signals.get("cost"),
                           fail_code="" if ok else str(result.get("failed_at") or "failed"),
                           fp=result.get("fp") if ok else None)
        logger.info("[bili][pc_flow_cost] key=%s kind=macro ok=%s cu=%s fail=%s",
                    key_text, ok, signals.get("cost"),
                    "" if ok else str(result.get("failed_at") or "-"))
        return True
    except Exception:  # noqa: BLE001 - 成本回流失败绝不影响工具回包
        logger.warning("[bili][pc_flow_cost] 宏回放成本回流失败（忽略）", exc_info=True)
        return False
def _attach(plugin) -> None:
    """round12：热重载后模块全局后端为空，必须在本轮任何读写之前先装配。
    以前只有 _flow_hit 会 attach，而 on_request 里 _correct 先于 _flow_hit 跑：
    纯纠正消息（无意图词）走不到 _flow_hit，于是整轮在「后端未装配」下写了假 rev=2。
    fail-open：装配异常只 warning，注入与 pc_* 工具照常。
    """
    try:
        module = _flow_mod()
        if module is not None:
            module.attach(plugin)
    except Exception:  # noqa: BLE001 - 装配失败只 warning（写回入口自己判空）
        logger.warning("[bili][pc_flow] pc_ops 后端装配失败（忽略）", exc_info=True)
def _state(umo: str) -> dict:
    state = _FLOW_STATE.get(umo)
    if state is None:
        state = {"pending": "", "ts": 0.0, "seen": [], "controls": [], "round": "",
                 "last_tool": 0.0, "look_round": "", "look_n": 0}
        _FLOW_STATE[umo] = state
    return state
def _json_obj(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(str(raw or "") or "{}")
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}
def _tool_name(tool: Any) -> str:
    return str(getattr(tool, "name", None) or getattr(tool, "__name__", "") or "")
def _tool_text(tool_result: Any) -> str:
    """mcp CallToolResult / str / dict → 结果文本（尽量给 JSON，解析不到就原样）。"""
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
def _result_ok(tool_result: Any, data: dict) -> bool:
    if tool_result is not None and bool(getattr(tool_result, "isError", False)):
        return False
    return bool(data.get("ok")) if data else False
def _sig(name: str, content: str) -> str:
    """工具结果指纹：同一结果只记一次（tool-respond 与 llm_request 兜底路径去重）。"""
    return name + ":" + hashlib.sha1(
        str(content or "").encode("utf-8", "ignore")).hexdigest()[:16]
def _record(module, key: str, name: str, args: dict, data: dict,
            tool_result: Any, names: dict, *, round_id: str = "",
            controls: Any = None, seen: str = "", next_hint: str = "",
            binding: Any = None) -> bool:
    """一次 pc_* 结果 → 流程经验更新（本地计数必写；宿主文档由事件门控决定写不写）。
    event=first_ok|fail|correct|milestone|count_only 由 flow_kb 判定并回传；count_only
    也打日志（便于核对「没漏记」）。控件名/界面判别式只从工具结果元素名来，不编造。
    next_hint（界面判别式「下次看到该界面该点哪里」）与 binding（{action,role,name}）
    也只搬工具结果里真实存在的部分：拿不到就是空，由 flow_kb 标 missing。
    """
    ok = _result_ok(tool_result, data)
    step = _step_label(name, args, data, names)
    evidence = "%s(%s)%s" % (name, "ok" if ok else "fail",
                             ("「%s」" % step) if step else "")
    try:
        flow = (module.record_success(key, step, evidence, controls=controls,
                                      seen=seen, next_hint=next_hint,
                                      binding=binding, round_id=round_id) if ok
                else module.record_failure(key, step, evidence, seen=seen,
                                           next_hint=next_hint, round_id=round_id))
    except Exception as exc:  # noqa: BLE001 - 写回失败只 warning，不影响工具链
        logger.warning("[bili][pc_flow_learn] warn=%r key=%s step=%s",
                       exc, key, step or "-")
        return False
    flow = flow if isinstance(flow, dict) else {}
    logger.info("[bili][pc_flow_learn] key=%s rev=%s ok=%s fail=%s step=%s evidence=%s"
                " event=%s",
                key, flow.get("rev", "-"), flow.get("ok", 0), flow.get("fail", 0),
                step or "-", evidence or "-", flow.get("event") or "count_only")
    return True
def _tool_rounds(req) -> list[tuple]:
    """req.tool_calls_result → [(tool_call_id, 工具名, 参数 dict, 结果文本)]；结构不认识返回 []。"""
    raw = getattr(req, "tool_calls_result", None)
    if not raw:
        return []
    items = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    out: list[tuple] = []
    for item in items:
        info = getattr(item, "tool_calls_info", None)
        calls = list(getattr(info, "tool_calls", None) or []) if info is not None else []
        by_id: dict[str, tuple] = {}
        for call in calls:
            cid = str(getattr(call, "id", "") or getattr(call, "tool_call_id", "") or "")
            fn = getattr(call, "function", None)
            if cid:
                by_id[cid] = (str(getattr(fn, "name", "") or ""),
                              _json_obj(getattr(fn, "arguments", "")))
        for res in list(getattr(item, "tool_calls_result", None) or []):
            cid = str(getattr(res, "tool_call_id", "") or getattr(res, "id", "") or "")
            name, args = by_id.get(cid, ("", {}))
            content = getattr(res, "content", None)
            out.append((cid, name, args,
                        content if isinstance(content, str) else str(content or "")))
    return out
def _step_label(name: str, args: dict, data: dict, names: dict) -> str:
    """工具名+参数+回包 → 步骤名；解析不到就记工具级（""），不瞎编步骤。"""
    if name == "pc_click":
        ref = str(args.get("ref") or data.get("ref") or "")
        if ref and names.get(ref):
            return names[ref]
        if ref:
            return "点击 " + ref[:24]
        logical = data.get("logical")
        return "点击坐标 %s" % (tuple(logical),) if logical else "点击"
    if name == "pc_type":
        label = names.get(str(args.get("ref") or ""), "")
        return ("在「%s」输入" % label) if label else "输入文字"
    if name == "pc_key":
        return "按键 " + (str(args.get("spec") or data.get("spec") or "")[:20] or "?")
    return ""  # pc_screen(action=elements) 只算取证，不占步骤（别把「读数」记成流程步骤）
def _step_binding(name: str, args: dict, data: dict, names: dict, roles: dict) -> dict:
    """工具调用 → 步骤结构化绑定 {action,role,name}（给 pc_flow_run 编译，缺项留空不猜）。
    动作来自工具名（真做过的动作）；role/name 来自最近一次 pc_screen 的 AX 元素
    （_screen_facts 保存的 ref→role/name）。ref 缺失或该 ref 没读到过 → 只留 action，
    其余由 flow_kb 标 missing，绝不按 App 猜控件。
    """
    if name == "pc_click":
        action = "click"
    elif name == "pc_type":
        action = "type"
    elif name == "pc_key":
        action = "key"
    else:
        return {}
    out: dict = {"action": action}
    if action == "key":
        spec = str(args.get("spec") or data.get("spec") or "")[:20]
        if spec:
            out["name"] = spec
        return out
    ref = str(args.get("ref") or data.get("ref") or "")
    if ref:
        role = str(roles.get(ref) or "")[:24]
        label = str(names.get(ref) or "")[:40]
        if role:
            out["role"] = role
        if label:
            out["name"] = label
    return out
def _observe(plugin, event, req) -> None:
    """兜底写回：读上一轮 tool_calls_result（tool-respond 钩子漏记时补记）。
    R15 取证（2026-11-23）：on_llm_request 只在每轮用户消息发一次，tool_loop 内部的
    工具调用不会再触发它 —— 所以主写回挂在 on_llm_tool_respond；这里按「工具名+回包」
    指纹去重，两条路径不会重复计数。
    """
    rounds = _tool_rounds(req)
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if not rounds or not umo:
        return
    state = _state(umo)
    key = str(state.get("pending") or "")
    if not key or time.time() - float(state.get("ts") or 0.0) > _PENDING_TTL:
        return  # 没有 pending 流程：这些动作不属于任何流程经验，不瞎记
    if state.get("hook"):
        return  # 主钩子 on_tool_respond 已负责写回（R15），兜底路径不重复计数
    module = _flow_mod()
    if module is None:
        return
    seen = state.setdefault("seen", [])
    recorded = state.setdefault("recorded", [])
    known = set(seen)
    names = state.setdefault("names", {})  # ref → 控件名（供点击/输入步骤名）
    controls, seen_sig, next_hint = _screen_facts(module, state, rounds)
    done: set = set()
    for cid, name, args, content in rounds:
        if name not in _PC_TOOLS or not cid or cid in known:
            continue
        known.add(cid)
        seen.append(cid)
        sig = _sig(name, content)
        if sig in recorded:
            continue  # on_tool_respond 已经记过这一条
        recorded.append(sig)
        data = _json_obj(content)
        step = _step_label(name, args, data, names)
        if step and (name, step) in done:
            continue  # 同轮同步骤只记一次
        done.add((name, step))
        _record(module, key, name, args, data, None, names,
                round_id=str(state.get("round") or ""), controls=controls,
                seen=seen_sig, next_hint=next_hint,
                binding=_step_binding(name, args, data, names,
                                      state.get("roles") or {}))
    if len(seen) > _SEEN_MAX:
        del seen[:len(seen) - _SEEN_MAX]
    if len(recorded) > _SEEN_MAX:
        del recorded[:len(recorded) - _SEEN_MAX]
def _screen_facts(module, state: dict, rounds: list) -> tuple:
    """从本轮 pc_screen(action=elements) 成功回包里取「控件名 + role/层级线索 + 界面判别式」。
    控件名只来自元素 name（最近一轮真实界面，供 pc_flow:note 校验用）；role 同时保留
    （state["roles"]：ref→role，给步骤的 (role,name) 绑定 / pc_flow_run 编译用）。
    层级只搬 AX 真给的字段（depth/window/parent），拿不到就存 role:name 组合 —— 不编造字段。
    界面判别式 seen 由 flow_kb.seen_from_names 按元素名自动提取；next_hint 只由「可见且
    可点」的控件名拼出（下次看到该界面该点哪里），同样不编造语义。
    返回 (controls, seen, next_hint)；没有屏幕结果时返回 ([], "", "")，不覆盖已有的最近界面。
    """
    controls: list = []
    layers: list = []
    next_names: list = []
    for _cid, name, _args, content in rounds:
        if name != "pc_screen":
            continue
        data = _json_obj(content)
        if not data.get("ok"):
            continue
        items = [element for element in list(data.get("elements") or [])
                 if isinstance(element, dict)]
        names = state.setdefault("names", {})
        roles = state.setdefault("roles", {})
        layers, next_names = [], []
        for element in items:
            ref = str(element.get("ref") or "")
            label = str(element.get("name") or "")[:40]
            role = str(element.get("role") or "")[:40]
            if ref:
                if label:
                    names[ref] = label
                if role:
                    roles[ref] = role
            anchor = str(element.get("depth") or element.get("window")
                         or element.get("parent") or "")
            if anchor:  # AX 真给了层级字段才用（pc_ax 当前是扁平列表，走下面的组合分支）
                layers.append("%s>%s:%s" % (anchor, role or "?", label or "?"))
            elif role or label:
                layers.append("%s:%s" % (role or "?", label or "?"))
            actions = [str(item).lower() for item in list(element.get("actions") or [])]
            if label and label not in next_names and (
                    any("press" in item or "click" in item for item in actions)
                    or "button" in role.lower()):
                next_names.append(label)
        fresh = [str(element.get("name")) for element in items if element.get("name")]
        if fresh:
            controls = fresh[:60]
    if not controls:
        return [], "", ""
    state["controls"] = list(controls)
    state["layers"] = layers[:60]  # 会话内层级线索：AX 有 depth 用 depth，没有就 role:name 组合
    hint = "可点：" + "/".join(next_names[:2]) if next_names else "可见：" + "/".join(controls[:2])
    state["next_hint"] = hint[:40]
    try:
        seen = str(module.seen_from_names(controls) or "") if module is not None else ""
    except Exception:  # noqa: BLE001 - 判别式提取失败只影响注入一行
        seen = ""
    return controls, seen, state["next_hint"]
async def _tool_respond_writeback(plugin, event, tool, tool_args, tool_result) -> None:
    """主写回钩子（R15 修复）：每次 pc_* 工具返回后立即记一条流程经验。
    on_llm_request 在 tool_loop 内部不再触发，req.tool_calls_result 因此拿不到本轮
    工具结果；AstrBot 的 on_llm_tool_respond 钩子在每个工具调用后必发（MainAgentHooks
    .on_tool_end），是唯一可靠的写回时机。只处理 pending 流程内的 pc_* 工具；
    流程级 ok/fail + rev+1 + 证据必写，步骤名能解析就记、解析不到不编造。
    任何异常只打一行 warning，绝不影响工具链。
    """
    try:
        name = _tool_name(tool)
        if name not in _PC_TOOLS:
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        content = _tool_text(tool_result)
        data = _json_obj(content)
        args = tool_args if isinstance(tool_args, dict) else {}
        state = _state(umo)
        names = state.setdefault("names", {})
        state["last_tool"] = time.time()  # pending 事实时间（pc_flow:note 门禁用）
        state.setdefault("recorded", []).append(_sig(name, content))
        del state["recorded"][:-_SEEN_MAX]
        module = _flow_mod()
        controls, seen, next_hint = _screen_facts(module, state,
                                                  [(None, name, args, content)])
        key = str(state.get("pending") or "")
        if not key or time.time() - float(state.get("ts") or 0.0) > _PENDING_TTL:
            return
        if module is None:
            return
        if _record(module, key, name, args, data, tool_result, names,
                   round_id=str(state.get("round") or ""), controls=controls,
                   seen=seen, next_hint=next_hint,
                   binding=_step_binding(name, args, data, names,
                                         state.get("roles") or {})):
            state["hook"] = True  # 主钩子已生效：兜底 _observe 不再重复计数
            # 32b：把这次工具往返的成本记进当前 episode（拿不到的量保持 None）
            _note_episode(state, key, name, args, data, _result_ok(tool_result, data))
    except Exception as exc:  # noqa: BLE001 - 写回失败绝不影响 pc_* 工具链
        logger.warning("[bili][pc_flow_learn] warn=%r", exc)
async def on_tool_respond(plugin, event, tool, tool_args, tool_result) -> str:
    """工具返回钩子（round19b）：先做流程写回，再返回「逐步操作提醒」给工具结果。
    返回非空字符串时由宿主追加到工具结果（on_llm_request 在 tool_loop 内不重触发，
    这是「每步看→做→验证」唯一能逐步触达的位置）。任何异常一律返回 ""。
    """
    _overlay_note_tool(plugin, event, tool)  # A4：pc_* 工具记账（操作未结束的证据）
    try:
        await _tool_respond_writeback(plugin, event, tool, tool_args, tool_result)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[bili][pc_flow_learn] warn=%r", exc)
    try:
        return _step_reminder(plugin, event, tool)
    except Exception:  # noqa: BLE001 - 提醒失败绝不影响工具链
        return ""
def _flow_hit(plugin, text: str):
    """召回流程经验 → (flow, key)；没有流程库/没命中 App → (None, "")。
    首次命中即落库：库里还没有该 key 时，先把内置默认流程以 rev=1 写进 pc_ops
    （本地同步 + 尽力宿主），保证知识库里始终有这条可被后续 rev+1 修改的经验。
    """
    module = _flow_mod()
    if module is None:
        return None, ""
    try:
        module.attach(plugin)  # 装配 pc_ops 后端（独立 pc_ops.db）
    except Exception:  # noqa: BLE001 - 装配失败退回内置默认（仍能注入已知流程）
        logger.warning("[bili][pc_flow] pc_ops 后端装配失败（fail-open）", exc_info=True)
    try:
        # round11：先按「库里已存在的细分流程名」命中（pc_flow:<App>/<flow>），否则 App 级
        # relevance 读侧：默认只认 on_task（off_target 由 recall 开关显式放行，这里不取反例卡）
        key = str(module.match_flow(text, include_off_target=False) or "") \
            or str(module.match(text) or "")
    except Exception:  # noqa: BLE001
        return None, ""
    if not key:
        return None, ""
    flow = None
    try:
        flow = module.ensure(key)  # 首次命中即落库（rev=1）；已有则原样读回
    except Exception:  # noqa: BLE001 - 落库失败不影响注入
        logger.warning("[bili][pc_flow] 首次命中落库失败（fail-open）", exc_info=True)
    if isinstance(flow, dict) and flow.get("retired"):
        flow = None  # EXP#1：软退役卡不进自动注入（数据保留，仍可 get/open 查阅/人工恢复）
    if flow is None:
        try:
            flows = list(module.recall(text, k=1) or [])
        except Exception:  # noqa: BLE001 - 检索失败就走原提示
            logger.warning("[bili][pc_flow] 流程召回失败（走原提示）", exc_info=True)
            flows = []
        flow = flows[0] if flows else None
    return flow, key
def _prompt_blob(req) -> str:
    """system_prompt + extra_user_content_parts（含 part.text）：判断流程指针是否真在最终 prompt。"""
    chunks = [str(getattr(req, "system_prompt", "") or "")]
    for part in list(getattr(req, "extra_user_content_parts", None) or []):
        chunks.append(str(getattr(part, "text", "") or ""))
    return "\n".join(chunks)
def _kb_body_mark(flow: dict) -> str:
    """流程正文首行标记（「流程经验·微信」）：只有知识库正文才带，我们自己的指针不含它。"""
    title = str(flow.get("title") or "")
    return ("流程经验·" + title) if title else ""
def _kb_in_prompt(pre: Any, flow: dict | None) -> bool:
    """真证据：注入前的 prompt 快照里是否已有该流程正文（首步文本或正文标记）。
    pre 必须在追加流程提示之前取；流程 key 不算证据（我们自己的指针也含 key，会自证）。
    """
    if not pre or flow is None:
        return False
    for step in list(flow.get("steps") or [])[:1]:
        label = str(step.get("label") or "") if isinstance(step, dict) else ""
        if label and label in pre:
            return True
    mark = _kb_body_mark(flow)
    return bool(mark and mark in pre)
def _kb_pre_state(pre: Any, flow: dict | None, key: str) -> str:
    """注入前快照里的流程内容三态：step=有正文/首步，key=只有 key，none=都没有。"""
    if not pre:
        return "none"
    if _kb_in_prompt(pre, flow):
        return "step"
    return "key" if key and key in pre else "none"
def _clip_line(value: Any, limit: int) -> str:
    """压成单行并截到 limit 字（超出补「…」）；空值 → ""。"""
    text = " ".join(str(value or "").split())
    if limit <= 0 or not text:
        return ""
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"
def _off_target_line(flow: dict) -> str:
    """off_target 反例：最多一行、总字符 ≤60；无 off_target / 异常 → ""。
    口径：走不通的步骤不进「正路步骤」，只在末尾留一句「上次无效，不要重复：<label>（<reason>）」，
    且放在最低预算优先级（不挤掉任何正面提示）。
    """
    try:
        flow = flow if isinstance(flow, dict) else {}
        steps = [step for step in list(flow.get("steps") or [])
                 if isinstance(step, dict) and str(step.get("relevance") or "") == _RELEVANCE_OFF]
        if steps:
            step = steps[0]
            label = _clip_line(step.get("label"), 40)
            reason = _clip_line(step.get("relevance_reason"), 40)
        elif str(flow.get("relevance") or "") == _RELEVANCE_OFF:
            label = _clip_line(flow.get("title") or flow.get("key"), 40)
            reason = _clip_line(flow.get("relevance_reason"), 40)
        else:
            return ""
        if not label:
            return ""
        line = "上次无效，不要重复：%s%s" % (label, ("（%s）" % reason) if reason else "")
        return _clip_line(line, _OFF_TARGET_MAX)
    except Exception:  # noqa: BLE001 - 反例行失败 = 不注入
        return ""
def _flow_hint(flow: dict, key: str = "") -> str:
    """内容式流程提示：直接把该卡前 3 条步骤贴进 prompt（不再只给「去读条目」的指针）。
    用户口径：操作次数变多后她要知道「更有效率的方式」——所以注入必须是可执行动作本身，
    「点『进入微信』」这类步骤要在 prompt 里直接看得到，而不是让她再去做一次 open。
    预算顺序（P3）：步骤≤180 > 注意事项≤80（界面判别 next + 禁行）> 省时技巧≤100
    （首选路径）> 指针≤40（完整条目 key，兜底让 pc_flow open 还能查到原文）；
    超预算按相反顺序丢弃/截断，总长严格 ≤ MAX_CHARS。
    取不到步骤（空卡/老卡没步骤）→ 退回指针，绝不抛。
    """
    flow = flow if isinstance(flow, dict) else {}
    key = str(flow.get("key") or "") or str(key or "")
    steps = [step for step in list(flow.get("steps") or [])
             if isinstance(step, dict)
             and str(step.get("relevance") or "") != _RELEVANCE_OFF]  # 走不通的步骤不进正路
    head = "%s「%s」（rev%s，共%d步）" % (FLOW_MARK, flow.get("title") or "?",
                                         flow.get("rev") or "?", len(steps))
    step_lines: list = []
    used = 0
    for index, step in enumerate(steps[:_MAX_FLOW_STEPS], 1):
        label = _clip_line(step.get("label"), 40)
        if not label:
            continue
        fail = int(step.get("fail") or 0)
        line = "%d. %s%s" % (index, label, ("（失败%d）" % fail) if fail else "")
        if used and used + 1 + len(line) > _FLOW_STEPS_BUDGET:
            break
        step_lines.append(line)
        used += len(line) + (1 if used else 0)
    parts = [pc_hint_minimal()]
    if step_lines:  # 主内容：可执行步骤
        parts.append(head + "：\n" + "\n".join(step_lines))
    else:  # 退指针：没有步骤可贴时仍然让她能 open 到原文
        parts.append(head + " 完整条目 " + (key or "?"))
    notes: list = []
    tagged = next((item for item in list(flow.get("states") or [])
                   if isinstance(item, dict) and (item.get("next") or item.get("mean"))), None)
    if tagged:  # 界面判别式：看到什么界面 → 该点什么（next 来自 AX 可见控件，mean 来自 note）
        seen = _clip_line(tagged.get("seen"), 30)
        action = _clip_line(tagged.get("next") or tagged.get("mean"), 40)
        if seen or action:
            notes.append("注意：界面「%s」→ %s" % (seen, action))
    for ban in list(flow.get("bans") or [])[:_MAX_FLOW_STEPS]:  # 步骤级失败：「别再走」的行
        if isinstance(ban, dict) and ban.get("label"):
            notes.append("别再走：%s（失败%d）" % (_clip_line(ban.get("label"), 40),
                                                 int(ban.get("fail") or 1)))
    tail: list = []
    if notes:
        tail.append(_clip_line("；".join(notes), _FLOW_NOTES_BUDGET))
    path_line = _clip_line(_best_path_line(key), _FLOW_PATH_BUDGET)
    if path_line:
        tail.append(path_line)
    if step_lines and key:
        tail.append(_clip_line("完整条目 " + key, _FLOW_POINTER_BUDGET))
    off_line = _off_target_line(flow)  # 最低优先级：不挤掉任何正面提示
    if off_line:
        tail.append(off_line)
    text = "\n".join(parts)
    for segment in tail:  # 优先级装入：注意 > 首选 > 指针；装不下就截断并丢掉更次要的
        room = MAX_CHARS - len(text) - 1
        if room <= 0:
            break
        text += "\n" + segment[:room]
        if len(segment) > room:
            break
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS]
def _correct(event, text: str) -> None:
    """③ 用户在消息里纠正流程（否定词 + 命中流程/pending）：显式事件 → 必写文档。
    只在管理员私聊的 on_request 里调用；异常一律只 warning，绝不影响注入。
    """
    try:
        module = _flow_mod()
        if module is None:
            return
        state = _state(str(getattr(event, "unified_msg_origin", "") or ""))
        pend = str(state.get("pending") or "")
        fresh = time.time() - float(state.get("ts") or 0.0) <= _PENDING_TTL
        # round12：pending 优先 —— 它才是本轮真正注入的那条流程（round11 起可能是细分流程 key）；
        # match(text) 只能退回 App 级，会把对细分流程的纠正写到应用级行上。
        key = pend if (pend and fresh) else str(module.match(text) or "")
        if not key:
            return
        flow = module.record_correction(key, text, round_id=str(state.get("round") or ""))
        try:  # 32b：用户纠正 = 最高成本（human 权重 20），记进当前 episode
            ep = state.get("ep")
            if isinstance(ep, dict) and str(ep.get("key") or "") == key and ep.get("c") is not None:
                ep["c"].note_human()
        except Exception:  # noqa: BLE001 - 成本标注失败不影响纠正写回
            pass
        flow = flow if isinstance(flow, dict) else {}
        logger.info("[bili][pc_flow_learn] key=%s rev=%s ok=%s fail=%s step=%s"
                    " evidence=%s event=%s",
                    key, flow.get("rev", "-"), flow.get("ok", 0), flow.get("fail", 0), "-",
                    "用户纠正：" + str(text or "")[:60],
                    flow.get("event") or "correct")
    except Exception as exc:  # noqa: BLE001 - 纠正写回失败只 warning
        logger.warning("[bili][pc_flow_learn] warn=%r", exc)
def note(plugin, event, app: str = "", note: Any = "", flow: str = "") -> dict:
    """语义标注入口（pc_flow:note 工具调用）：她补一句 → 该流程 notes（≤6）+ states.mean。
    门禁：仅当该 App 有 pending 事实（最近一轮有 pc_* 工具结果，15 分钟内）才接受；
    round11：flow 非空 → 写 `pc_flow:<App>/<flow>` 细分流程（库里没有就新建 rev=1），
    门禁改为 App 级（同一 App 有 pending 即可给新细分流程起名）；flow 非法/为空 → 退回
    应用级行为（fail-open）。校验：note 里「」/引号内控件名必须 ⊆ 最近一次控件树的控件名，
    否则整句拒绝、条目不污染（返回 ok:false + 未知控件名）。合法 ⇒ 该条目标 verified=true。
    返回 dict（工具直接 json 化）；任何异常只 warning + ok:false（fail-open）。
    """
    try:
        module = _flow_mod()
        if module is None:
            return {"ok": False, "msg": "流程知识库不可用"}
        if isinstance(note, (list, tuple)):
            note = " ".join(str(item) for item in note)
        text = str(note or "").strip()
        if not text:
            return {"ok": False, "msg": "note 是空的：先说一句这个界面/步骤的含义"}
        state = _state(str(getattr(event, "unified_msg_origin", "") or ""))
        pend = str(state.get("pending") or "")
        fresh = time.time() - float(state.get("last_tool") or 0.0) <= _PENDING_TTL
        if not pend or not fresh:
            return {"ok": False, "msg": "最近没有该 App 的操作记录，先操作一次再补语义"}
        app_text = str(app or "").strip()
        base = str(module.match(app_text) or "") if app_text else str(pend)
        if not base:
            base = str(module.KEY_PREFIX) + app_text
        name = str(module.clean_flow_name(flow) or "")  # 非法流程名 → 退回应用级（fail-open）
        key = str(module.key_of(base, name))
        if not module.app_of(key) or module.app_of(key) != module.app_of(pend):
            return {"ok": False,
                    "msg": "最近操作的不是「%s」，没有 pending 事实；先操作一次再补语义"
                           % (app_text or key)}
        allowed = list(state.get("controls") or []) or list((state.get("names") or {}).values())
        ok, unknown = module.validate_note(text, allowed)
        if not ok:
            return {"ok": False,
                    "msg": "控件名未在最近界面出现：%s，请只写已出现的控件" % unknown}
        data = module.add_note(key, text, name)
        if not isinstance(data, dict):
            return {"ok": False, "msg": "写库失败，稍后再试"}
        logger.info("[bili][pc_flow:note] key=%s app=%s flow=%s rev=%s verified=%s"
                    " event=%s note=%s",
                    key, module.app_of(key), name or "-", data.get("rev", "-"),
                    bool(data.get("verified")), data.get("event") or "correct", text)
        return {"ok": True, "key": key, "app": module.app_of(key), "flow": name,
                "rev": data.get("rev"),
                "verified": bool(data.get("verified")),
                "states": len(data.get("states") or []),
                "notes": len(data.get("notes") or [])}
    except Exception as exc:  # noqa: BLE001 - 语义补注失败不影响工具链/注入
        logger.warning("[bili][pc_flow:note] warn=%r", exc)
        return {"ok": False, "msg": "流程知识库写回异常，稍后再试"}
def open_flow(plugin, app: Any = "", flow: Any = "") -> dict:
    """按名直开一条流程（pc_flow:open 工具调用）：只读、不操作电脑、不写库。
    「提醒她从知识库里对应条目获取参考」的落点：她可随时按名取，不必先操作。
    任何异常只 warning + ok:false（fail-open），绝不抛出到工具链。
    """
    try:
        module = _flow_mod()
        if module is None:
            return {"ok": False, "msg": "流程知识库不可用"}
        try:
            module.attach(plugin)
        except Exception:  # noqa: BLE001 - 装配失败仍可试内置默认
            logger.warning("[bili][pc_flow:open] pc_ops 后端装配失败（fail-open）", exc_info=True)
        data = module.open_flow(app, flow)
        data = data if isinstance(data, dict) else {"ok": False, "msg": "读取失败"}
        logger.info("[bili][pc_flow:open] app=%s flow=%s key=%s ok=%s steps=%s names=%s",
                    app or "-", flow or "-", data.get("key") or "-", bool(data.get("ok")),
                    len(data.get("steps") or []), len(data.get("names") or []))
        return data
    except Exception as exc:  # noqa: BLE001 - 只读工具失败不影响工具链
        logger.warning("[bili][pc_flow:open] warn=%r", exc)
        return {"ok": False, "msg": "流程知识库读取异常，稍后再试"}
OVERLAY_CONTRACT = (
    "【操作契约·仅本轮】你正在操作他的电脑（叠加层会话活跃）。1) 任务没真正完成前不要用文字收尾，"
    "继续调工具，完成后才总结；2) 每一步都走 看(pc_screen(action=elements)/screen_changed)→做(pc_click/pc_type)→验证；"
    "3) 连续 2 次 changed/screen_changed 为 false 必须换手段（换 ref/坐标、pc_screen(action=look) 复核、滚动或键盘），"
    "禁止同参数重试；4) 只有任务真正完成或他叫停才 pc_overlay_end；5) 卡住就用一句话报进度并继续，不要原地等。")
def overlay_contract_text() -> str:
    """操作契约（voice_guard.overlay_contract 优先；空/读失败=OVERLAY_CONTRACT）。
    去重/注入/日志都用这一个运行期值 —— 面板化后不能再用常量身份做「是否已注入」判断。
    """
    return _panel_text_or("overlay_contract", OVERLAY_CONTRACT)
def _overlay_daemon_mod():
    """单真源：取 viewport_overlay 实际使用的那个 overlay_daemon 模块对象。
    round19c：此前用 `from . import overlay_daemon` 会加载**第二个实例**（顶层
    `import overlay_daemon` 与包内相对导入是两个模块对象），维护 _SESSION 的实例只有
    顶层那份 → 该实例 _SESSION 恒空 → active_for_hint() 恒 False，契约注入线上是死代码。
    这里按 sys.modules 优先级拿真源；都拿不到再退回相对导入（drill 单独加载兼容）。
    """
    try:
        import sys
        mod = sys.modules.get("overlay_daemon")
        if mod is not None and callable(getattr(mod, "active_for_hint", None)):
            return mod
        try:
            from . import viewport_overlay as _vo
            mod = getattr(_vo, "_daemon", None)
        except Exception:  # noqa: BLE001 - drill 单文件加载没有包上下文
            mod = None
        if mod is not None and callable(getattr(mod, "active_for_hint", None)):
            return mod
        try:
            from . import overlay_daemon as _od
        except Exception:  # noqa: BLE001 - drill 单独加载时退回同名模块
            import overlay_daemon as _od
        return _od
    except Exception:  # noqa: BLE001
        return None
def _overlay_active_for_hint() -> bool:
    """overlay 会话是否活跃（无锁只读）；任何异常按不活跃处理。"""
    try:
        mod = _overlay_daemon_mod()
        if mod is None:
            return False
        return bool(mod.active_for_hint())
    except Exception:  # noqa: BLE001
        return False
def _overlay_contract(plugin, event, req) -> bool:
    """持续操作契约（round19b）：overlay 活跃 + 管理员私聊时注入 ≤500 字操作纪律。
    必须在意图词门之前调用（「继续啊」这类消息会被那道门直接 return）。
    只追加 system_prompt 末尾 + 用户消息尾部；非管理员/未激活零注入；整段 fail-open。
    """
    try:
        if not _private(event):
            return False
        if not _admin(plugin, event):
            return False
        if not _overlay_active_for_hint():
            return False
        base = str(getattr(req, "system_prompt", "") or "")
        contract = overlay_contract_text()  # 运行期值（面板优先）：去重/注入/日志同一份文本
        if contract in base:
            return True
        req.system_prompt = base + "\n\n" + INTERNAL_PREFIX + contract
        _append_user_part(req, contract)
        logger.info("[bili][pc_contract] inject=1 chars=%d sys_before=%d sys_after=%d",
                    len(contract), len(base), len(req.system_prompt))
        return True
    except Exception as exc:  # noqa: BLE001 - 契约注入失败绝不影响主链
        logger.warning("[bili][pc_contract] warn=%r", exc)
        return False
_STEP_TIMES = {}
_STEP_GAP = 4
_STEP_COOLDOWN = 30.0
STEP_REMINDER_ENABLED = True
STEP_REMINDER = ("（操作契约提醒）每一步都要 看→做→验证：先读上一步的 screen_changed/控件树再决定下一步；"
                 "连续 2 次无变化就换手段（换 ref/坐标、滚动、读屏），别原地重复同一参数；"
                 "任务没完成前不要用文字收尾。")
def step_reminder_text() -> str:
    """逐步提醒（voice_guard.step_reminder 优先；空/读失败=STEP_REMINDER）。"""
    return _panel_text_or("step_reminder", STEP_REMINDER)
def _step_reminder(plugin, event, tool) -> str:
    """逐步提醒（round19b）：只对 pc_* 工具、overlay 活跃+管理员私聊；每 4 步一次、30s 冷却。"""
    try:
        if not STEP_REMINDER_ENABLED:
            return ""
        reminder = step_reminder_text()  # 运行期值（面板优先）
        if _tool_name(tool) not in _PC_TOOLS:
            return ""
        if not _private(event) or not _admin(plugin, event):
            return ""
        if not _overlay_active_for_hint():
            return ""
        umo = str(getattr(event, "unified_msg_origin", "") or "") or "anon"
        st = _STEP_TIMES.get(umo)
        now = time.time()
        if not isinstance(st, dict):
            st = {"n": 0, "last": 0.0}
            _STEP_TIMES[umo] = st
        if len(_STEP_TIMES) > 200:
            _STEP_TIMES.clear()
            _STEP_TIMES[umo] = st
        st["n"] = int(st.get("n") or 0) + 1
        if st["n"] % _STEP_GAP != 0:
            return ""
        if now - float(st.get("last") or 0.0) < _STEP_COOLDOWN:
            return ""
        st["last"] = now
        try:  # round19c：有待解析目标卡时，逐步提醒追加一次目标卡请求（续跑预算的来源）
            from . import continue_run as _pc_continue
            extra = _pc_continue.goal_prompt_if_pending()
        except Exception:  # noqa: BLE001 - 目标卡请求失败绝不影响提醒
            extra = ""
        logger.info("[bili][pc_contract] step=%d chars=%d uid=%s goal=%d", st["n"],
                    len(reminder), umo[:24], len(extra))
        return INTERNAL_PREFIX + reminder + extra
    except Exception as exc:  # noqa: BLE001 - 逐步提醒失败绝不影响工具链
        logger.debug("[bili][pc_contract] step_reminder warn=%r", exc)
        return ""
async def _memory_context(plugin, event, req, text: str) -> str:
    """R1：用户话里出现指向她自己的偏好/约定信号时，读一次记忆并注入（≤300 字）。
    读判据唯一真源是 memory_boundary.should_recall：私聊 + 信号词命中 + 当前 prompt
    里还没有这条信息 + 本轮未读 + 本会话未超 3 次；top_k≤3、硬上限 1.5s。
    任何失败都静默（不追问、不声明、不编造），也不影响后续能力提示。
    """
    if _memory_boundary is None:
        return ""
    memory_mod = None
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not _private(event):
            return ""
        if not _memory_boundary.should_recall(text, context_text=_prompt_blob(req)):
            return ""
        if not _memory_boundary.recall_allowed(umo, text):
            return ""
        from . import memory as memory_mod  # noqa: PLC0415 - 只在触发行 import
        if not memory_mod.ready():
            return ""
        query = _memory_boundary.build_recall_query(text)
        rows = await asyncio.wait_for(
            asyncio.to_thread(memory_mod.recall, query,
                              top_k=_memory_boundary.RECALL_TOP_K),
            timeout=_memory_boundary.READ_HARD_TIMEOUT_SECONDS,
        )
        _memory_boundary.note_memory_result(True)
        hint = _memory_boundary.format_recall_hint(rows or [])
        if not hint:
            return ""
        base = str(getattr(req, "system_prompt", "") or "")
        if _memory_boundary.RECALL_MARKER not in base:
            req.system_prompt = base + "\n\n" + INTERNAL_PREFIX + hint
        _append_user_part(req, hint)
        logger.info("[bili][pc_mem] recall rows=%d chars=%d", len(rows or []), len(hint))
        return hint
    except Exception:  # noqa: BLE001 - 读通道失败静默（不得影响聊天主链）
        code = ""
        try:
            code = str(((memory_mod.last_error() if memory_mod else None) or {}).get("code") or "")
        except Exception:  # noqa: BLE001
            code = ""
        _memory_boundary.note_memory_result(False, code)
        logger.info("[bili][pc_mem] recall skipped (ignored)", exc_info=True)
        return ""
# ---------------------------------------------------------------- A：轮级意图驱动叠加层生命周期
# 用户口径：操作提示框必须在「她开始操作电脑前的第一条命令」之前就显示，并在所有电脑操作
# 真正结束后才退出。旧实现只在 pc_* 工具内部 begin（pc_main._overlay_touch）⇒ 本轮若没走到
# pc_* 工具，叠加层永不出现（真机缺陷）。这里把生命周期提前到 capability_hint 判定「本轮要
# 注入操作契约（hit=True）」这一刻：
#   hit=True  → begin（同一 umo 已活跃只 renew，不重建）
#   跨轮持续  → 每轮 hit=True 都 renew；工具轮由 daemon 心跳 + pc_* 记账续期
#   结束判据（任一成立才 end，并打日志）
#     ① 连续 N 轮未命中且期间无任何 pc_* 工具调用（N=overlay.idle_turns，默认 2）
#     ② 她调用 pc_overlay_end（daemon 侧已有 end("explicit")）
#     ③ 用户明确叫停（overlay_daemon.stop_gate，daemon 侧已有）
#     ④ 安全兜底 TTL：距最后一次操作活动 > OVERLAY_SAFETY_TTL_SEC（默认 1800s，远大于会话）
# 只在管理员私聊记账；任何异常 fail-soft（绝不拖住聊天主链）。
OVERLAY_IDLE_TURNS = 2           # ① 默认连续 2 轮未命中收尾（配置 overlay.idle_turns）
OVERLAY_SAFETY_TTL_SEC = 1800.0  # ④ 安全兜底：距最后一次操作活动超过该值才收
_OVERLAY_LIFE: dict[str, dict] = {}
_OVERLAY_LIFE_MAX = 64
def _overlay_life_key(event) -> str:
    return str(getattr(event, "unified_msg_origin", "") or "") or "anon"
def _overlay_life(umo: str) -> dict:
    """umo → 生命周期状态 {miss, t_open, last_activity, opens, closes}；异常不抛。"""
    st = _OVERLAY_LIFE.get(umo)
    if not isinstance(st, dict):
        if len(_OVERLAY_LIFE) >= _OVERLAY_LIFE_MAX:
            _OVERLAY_LIFE.clear()
        st = {"miss": 0, "t_open": 0.0, "last_activity": 0.0, "opens": 0, "closes": 0,
              "pc_round": 0}  # A5：本回合 pc_* 调用数（回合兜底结束用）
        _OVERLAY_LIFE[umo] = st
    return st
def _overlay_trackable(plugin, event) -> bool:
    """只对管理员私聊记账（与 _overlay_contract 同一道门）；判不了就不动。"""
    try:
        return bool(_private(event) and _admin(plugin, event))
    except Exception:  # noqa: BLE001
        return False
def _overlay_idle_turns(plugin) -> int:
    try:
        n = int(_cfg_int(plugin, "overlay.idle_turns", OVERLAY_IDLE_TURNS))
    except Exception:  # noqa: BLE001
        n = OVERLAY_IDLE_TURNS
    return max(1, min(n, 10))
def _overlay_session_active() -> bool:
    """daemon 里是否有活跃会话（比 active_for_hint 宽：不受 90s 空闲判定影响）。"""
    try:
        mod = _overlay_daemon_mod()
        if mod is None:
            return False
        return bool((mod.status() or {}).get("session_active"))
    except Exception:  # noqa: BLE001
        return False
def _overlay_turn_sig(event) -> str:
    """r74：用户回合指纹（原话压缩）。工具循环里的后续 LLM 请求原话不变 ⇒ 同一轮。"""
    try:
        return " ".join(str(_user_text(event) or "").split())[:120]
    except Exception:  # noqa: BLE001
        return ""
def _overlay_open_for_hint(event, app="") -> bool:
    """hit=True：在第一条命令之前让叠加层出现；已活跃只续期（不重建）。"""
    mod = _overlay_daemon_mod()
    if mod is None:
        return False
    umo = _overlay_life_key(event)
    st = _overlay_life(umo)
    now = time.time()
    try:
        sess = mod.status() or {}
    except Exception:  # noqa: BLE001
        sess = {}
    ok = False
    if sess.get("session_active"):
        try:
            ok = bool(mod.renew(reason="hint"))
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            logger.info("[bili][pc_contract] overlay-renew why=hint umo=%s app=%s",
                        umo, str(sess.get("app") or "") or app or "-")
    else:
        try:
            ok = bool(mod.begin("hint"))
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            logger.info("[bili][pc_contract] overlay-open why=hint umo=%s app=%s",
                        umo, app or "-")
    if ok:
        st["t_open"] = float(st.get("t_open") or 0.0) or now
        st["last_activity"] = now
        st["opens"] = int(st.get("opens") or 0) + 1
    return ok
def _overlay_close_for_hint(event, reason) -> bool:
    """结束判据命中 → 关会话（daemon 不可用时只清本地记账并打日志）。"""
    mod = _overlay_daemon_mod()
    umo = _overlay_life_key(event)
    st = _overlay_life(umo)
    ok = False
    if mod is not None:
        try:
            ok = bool(mod.end(str(reason or "idle-turns")))
        except Exception:  # noqa: BLE001
            ok = False
    miss = int(st.get("miss") or 0)
    st.update({"miss": 0, "t_open": 0.0, "last_activity": 0.0, "pc_round": 0})
    st["closes"] = int(st.get("closes") or 0) + 1
    logger.info("[bili][pc_contract] overlay-close why=%s umo=%s miss_turns=%s ok=%s",
                reason or "-", umo, miss, ok)
    return ok
def _overlay_round_enter(plugin, event) -> None:
    """每轮请求入口：未命中轮数 +1；顺带做安全兜底 TTL（只按最后一次操作活动计时）。"""
    try:
        if not _overlay_trackable(plugin, event):
            return
        st = _overlay_life(_overlay_life_key(event))
        now = time.time()
        sig = _overlay_turn_sig(event)
        # 只在「操作进行中」才按同一回合去重：会话活跃且本回合已有 pc_* 证据。
        # 否则（普通聊天/未开操作态）保持原口径：每次请求都算一轮。
        same_turn = (bool(sig) and sig == str(st.get("turn_sig") or "")
                     and (now - float(st.get("turn_ts") or 0.0)) <= OVERLAY_TURN_DEDUPE_SEC
                     and _overlay_session_active()
                     and int(st.get("turn_pc") or 0) > 0)
        st["turn_sig"] = sig
        st["turn_ts"] = now
        st["new_turn"] = not same_turn
        if same_turn:
            # r74 根因修复：工具循环里每次 LLM 请求都会再进本钩子；以前每次都 +1 miss，
            # 连续两次请求就能在操作进行中触发 settle 关窗 → 下一条 pc_* 再 begin → 闪烁。
            return
        st["turn_pc"] = 0          # 新用户回合：清本回合操作证据
        st["miss"] = int(st.get("miss") or 0) + 1
        if _overlay_session_active() and not float(st.get("t_open") or 0.0):
            st["t_open"] = now
            st["last_activity"] = now
        last = float(st.get("last_activity") or 0.0)
        if last > 0 and (now - last) > float(OVERLAY_SAFETY_TTL_SEC) and _overlay_session_active():
            _overlay_close_for_hint(event, "ttl")
    except Exception:  # noqa: BLE001 - 记账失败绝不影响注入主链
        logger.debug("[bili][pc_contract] overlay round-enter warn", exc_info=True)
def _overlay_round_settle(plugin, event) -> None:
    """每轮请求出口：连续 N 轮未命中且期间无 pc_* 工具 ⇒ 操作真的结束了，收叠加层。"""
    try:
        if not _overlay_trackable(plugin, event):
            return
        st = _overlay_life(_overlay_life_key(event))
        if not st.get("new_turn"):
            return  # 同一用户回合内的工具循环请求：不结算，绝不中途收窗
        if int(st.get("miss") or 0) < _overlay_idle_turns(plugin):
            return
        if not _overlay_session_active():
            st["miss"] = 0
            return
        _overlay_close_for_hint(event, "idle-turns")
    except Exception:  # noqa: BLE001
        logger.debug("[bili][pc_contract] overlay round-settle warn", exc_info=True)
def _overlay_round_hit(plugin, event) -> None:
    """本轮判定为电脑操作轮（hit=True）：归零未命中计数并开/续叠加层。"""
    try:
        if not _overlay_trackable(plugin, event):
            return
        st = _overlay_life(_overlay_life_key(event))
        st["miss"] = 0
        st["last_activity"] = time.time()
        _overlay_open_for_hint(event)
    except Exception:  # noqa: BLE001
        logger.debug("[bili][pc_contract] overlay round-hit warn", exc_info=True)
def _overlay_note_tool(plugin, event, tool) -> None:
    """A4：工具返回记账 —— pc_* 调用证明操作仍在进行（清未命中计数并续期）。"""
    try:
        name = _tool_name(tool)
        if not str(name).startswith("pc_"):
            return
        umo = _overlay_life_key(event)
        st = _OVERLAY_LIFE.get(umo)
        if not isinstance(st, dict):
            return  # 本会话没被判定为操作轮 → 不动（工具内部 _overlay_touch 仍有兜底 begin）
        if name == "pc_overlay_end":
            st.update({"miss": 0, "t_open": 0.0, "last_activity": 0.0, "pc_round": 0})
            return
        st["miss"] = 0
        st["last_activity"] = time.time()
        st["pc_round"] = int(st.get("pc_round") or 0) + 1  # A5：本回合确有操作证据
        st["turn_pc"] = int(st.get("turn_pc") or 0) + 1    # r74：回合级累计（不被中间消息清掉）
    except Exception:  # noqa: BLE001 - 记账失败绝不影响工具链
        pass
def on_message_sent(plugin, event) -> None:
    """A5 回合兜底结束（after_message_sent 钩子）：本轮结束且本轮没有任何 pc_* 工具调用 ⇒ 关提示框。
    判据只看「本轮」：pc_round 在每次 pc_* 工具返回时 +1，本函数消费后清零。
    这样即使 daemon 心跳仍活跃、或 on_request 没有再次触发，只要这一轮没走到任何 pc_*
    工具，提示框就在消息发出后立即收掉（不必等 idle-turns 连续两轮）。
    只有管理员私聊记账；任何异常 fail-soft，绝不拖住出站主链。
    """
    try:
        if not _overlay_trackable(plugin, event):
            return
        st = _OVERLAY_LIFE.get(_overlay_life_key(event))
        if not isinstance(st, dict):
            return  # 本会话从未被判定为操作轮：没有「本轮开过提示框」的证据，不动
        pc_calls = int(st.get("pc_round") or 0)
        st["pc_round"] = 0  # 消费本回合计数：下一回合重新累计
        if pc_calls > 0:
            return  # 本轮确有 pc_* 操作：提示框继续保活
        if int(st.get("turn_pc") or 0) > 0:
            # r74 根因修复：本用户回合里已经发生过 pc_*（pc_round 被上一条中间消息消费掉了），
            # 这条只是没有工具的过渡消息 —— 不得据此销毁提示框（否则下一条 pc_* 重建 = 闪烁）。
            return
        if not float(st.get("t_open") or 0.0):
            return  # 本会话没开过提示框
        if not _overlay_session_active():
            st.update({"t_open": 0.0, "last_activity": 0.0, "miss": 0})
            return
        _overlay_close_for_hint(event, "no-pc-tool")
    except Exception:  # noqa: BLE001 - 兜底收尾失败绝不影响出站
        logger.debug("[bili][pc_contract] overlay on-message-sent warn", exc_info=True)
def _omit_idle_pc_tools(req, plugin):
    """仅裁剪请求副本；宿主注册表和其他会话的工具保持原样。"""
    from copy import copy
    original = getattr(req, "func_tool", None)
    tools = getattr(original, "tools", None)
    if not isinstance(tools, list):
        return
    keep = [tool for tool in tools
            if getattr(getattr(tool, "handler", None), "__self__", None) is not plugin]
    if len(keep) != len(tools):
        subset = copy(original)
        if subset is not original:
            subset.tools = keep
            req.func_tool = subset


async def on_request(plugin, event, req) -> None:
    """每轮 LLM 请求钩子入口（A：轮级意图驱动的叠加层生命周期也在这里按 hit 结算）。"""
    # A：进入本轮先记一轮未命中（hit=True 时在下面归零）；顺带做安全兜底 TTL
    _overlay_round_enter(plugin, event)
    # round12：先装配后端（热重载后模块全局为空；_correct 可能先于 _flow_hit 写回）
    _attach(plugin)
    # 32b：上一轮 episode 收尾 → 成本回流（本轮工具还没跑，先把上一轮结算掉）
    try:
        _flush_episode(_state(str(getattr(event, "unified_msg_origin", "") or "")))
    except Exception:  # noqa: BLE001 - 成本回流失败绝不影响注入主链
        logger.warning("[bili][pc_flow_cost] 成本回流失败（忽略）", exc_info=True)
    # 写回：开头先看上一轮 pc_* 结果（本轮她可能只回「嗯」，但动作结果已经回来了）
    try:
        _observe(plugin, event, req)
    except Exception:  # noqa: BLE001 - 写回异常绝不影响注入主链
        logger.warning("[bili][pc_flow] 流程写回异常（忽略）", exc_info=True)
    # round19b：overlay 会话活跃时注入持续操作契约（必须在意图词门之前：那道门会直接 return）
    continuing = _overlay_contract(plugin, event, req)
    text = _user_text(event)
    if not text:
        _overlay_round_settle(plugin, event)  # 本轮无文本：按未命中轮结算
        return
    # P5-R1：出现「记得/上次/习惯/以后/别/叫我…」且 prompt 里没有时才读一次记忆
    # （每轮 ≤1、每会话 ≤3、top_k≤3、硬上限 1.5s；失败静默）。
    try:
        await _memory_context(plugin, event, req, text)
    except Exception:  # noqa: BLE001 - 读失败绝不影响提示注入与聊天主链
        logger.warning("[bili][pc_mem] recall failed (ignored)", exc_info=True)
    private = _private(event)
    admin = _admin(plugin, event) if private else False
    turn_key = _turn_key()  # 本轮唯一键：Jev 每轮≤2 次调用 / 同题不重复问的计数维度
    # 入口闸：关键词命中 0 延迟优先；未命中且管理员私聊时才问 Jev（判否→只说理由并跳过注入）
    intent, _verdict = await _decision_intent(plugin, event, text,
                                              any(word in text for word in INTENT_WORDS),
                                              private, admin, turn_key)
    correcting = _is_correction(text)
    if not intent and not correcting:
        if _verdict is False and not continuing:
            _omit_idle_pc_tools(req, plugin)
        _overlay_round_settle(plugin, event)  # 未命中：按未命中轮结算
        return
    if correcting and private and admin:  # ③ 用户纠正：显式事件，立即重写文档
        _correct(event, text)
    if not intent:
        _overlay_round_settle(plugin, event)  # 未命中：按未命中轮结算
        return
    # 纯 DSH 链接请求：保留工具表让模型直接调 pc_dsh_link，不弹出桌面操作提示框、不注入读屏契约
    _low = text.lower()
    if "dsh" in _low and ("链接" in text or "link" in _low):
        _overlay_round_settle(plugin, event)
        return
    flow = None
    key = ""
    if private and admin:  # 召回流程经验沿用同一道门禁：仅管理员私聊
        flow, key = _flow_hit(plugin, text)
    pre = _prompt_blob(req) if flow is not None else None  # 注入前快照（key 自证不算证据）
    hint = _flow_hint(flow, key) if flow is not None else pc_hint_minimal()
    # 通道闸：Jev 判「要看画面」才补一句，否则提示原文不动（fail-open = 原文）
    hint = await _channel_hint(hint, plugin, event, text, private, admin, turn_key)
    base = str(getattr(req, "system_prompt", "") or "")
    hit = bool(private and admin and hint not in base)
    if hit:
        req.system_prompt = base + "\n\n" + INTERNAL_PREFIX + hint
        state = _state(str(getattr(event, "unified_msg_origin", "") or ""))
        _begin_round(state)  # 新一轮：first_ok 文档写权限重置 + round14 读屏计数归零
        # A1：本轮被判为电脑操作轮 ⇒ 在第一条命令之前就拉起叠加层（已活跃只 renew）
        _overlay_round_hit(plugin, event)
        # 同一轮补注入持续操作契约（daemon 刚在上面 begin；_overlay_contract 自身按文本去重）
        _overlay_contract(plugin, event, req)
        if flow is not None and key:  # 记住 pending 流程：下一轮按它的 pc_* 结果写回
            state["pending"] = key
            state["ts"] = time.time()
    after = len(str(getattr(req, "system_prompt", "") or ""))
    extra = _append_user_part(req, "【本轮硬要求】" + hint) if hit else False
    kb_in_prompt = _kb_in_prompt(pre, flow)  # 真证据：注入前快照里有无知识库正文（key 不算）
    kb_pre = _kb_pre_state(pre, flow, key)
    logger.info("[bili][pc_hint] private=%s admin=%s hit=%s extra=%s sys_before=%d sys_after=%d",
                private, admin, hit, extra, len(base), after)
    logger.info("[bili][pc_flow] key=%s rev=%s hit=%s len=%d seeded=%s kb_in_prompt=%s kb_pre=%s",
                key or "-", (flow or {}).get("rev", "-"),
                bool(flow is not None and hit), len(hint),
                (flow or {}).get("seeded", "-"), kb_in_prompt, kb_pre)
    _overlay_round_settle(plugin, event)  # A：未命中轮累计到阈值且无 pc_* 工具 ⇒ 收尾
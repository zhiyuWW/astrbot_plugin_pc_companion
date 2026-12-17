"""decision_gate：用宿主 decision provider（Jev）做 CUA 的廉价前置判定。纯 stdlib，禁 import astrbot。

两层判定（入口闸 operate / 通道闸 channel），每轮最多 2 次远端调用（合并为 1 次批量 ask）。
宿主接线在 main.py（唯一允许 import astrbot 的边界）里用 configure() 注入 asker：
    async def ask(spec: dict, state: str) -> dict
    spec = {"head": {"kind": "bool"|"choice", "instructions": str, "criteria": [(value, desc), ...]}}
    ret  = {"head": {"probability": float} | {"choice": value, "probability": float}}
未注入 / provider 不在 / 抛异常 / 超时 / None / 不可解析 → None=「不确定」→ 调用方沿用现有行为（fail-open）。
入口闸总预算硬上限 1.2s。隐私：只送 sanitize(text, app)（用户原话≤400 字脱敏 + App≤40 字 + 闭集问题）。
"""

from __future__ import annotations

import asyncio
import inspect
import re
import time

MAX_STATE_CHARS = 400      # 用户原话硬上限
MAX_APP_CHARS = 40         # 前台 App 名硬上限
GATE_BUDGET_SECONDS = 1.2  # 入口闸总预算
MAX_ASKS_PER_ROUND = 2     # 每轮（scope+round_key）远端调用上限
CACHE_TTL_SECONDS = 600.0  # 判定结果缓存：同文同题不重复问
CACHE_MAX = 128
FAIL_STREAK_LIMIT = 3      # 连续失败 → 冷却，避免 provider 挂掉时每轮吃满超时
UNAVAILABLE_TTL = 120.0
BOOL_THRESHOLD = 0.5
CHANNEL_MIN_PROBABILITY = 0.5

QUESTION_OPERATE = ("判断用户这句话是否要求电脑助手在电脑上执行操作（点击 / 输入 / 打开或关闭软件 / "
                    "看屏幕 / 截图 / 控制键盘鼠标）；只是聊天、提问、要一段文字答案时判否。")
QUESTION_CHANNEL = "用户需要在电脑上看或操作界面。选最省成本且够用的感知方式。"
CHANNEL_CRITERIA = (
    ("ax", "读控件树 / 元素文本就够：聊天记录、列表、按钮、输入框、菜单"),
    ("shot", "必须看画面像素：图片、颜色、图标、布局、游戏或视频画面"),
)
CHANNELS = tuple(value for value, _ in CHANNEL_CRITERIA)

#: T4：第三题（与 operate/channel 同一次批量 ask，不新增远端调用次数）
QUESTION_VOICE = ("判断这一轮电脑操作是否需要同时用语音回复用户（用户想听声音/明确要语音/要朗读）；"
                  "只要文字、或用户正专注看屏幕不希望出声时判否。")

_PATHS = re.compile(r"(?:/Users|/home|/Applications|/private|/var|/tmp|/System|~/|[A-Za-z]:\\)"
                    r"[^\s\"'，。；、）)]*")
_REDACTIONS = ((_PATHS, "[路径]"), (re.compile(r"https?://\S+"), "[链接]"),
               (re.compile(r"(?i)\b(?:sk|ak|ghp|gho|xox[baprs])[-_][A-Za-z0-9_-]{8,}"), "[密钥]"),
               (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b"), "[邮箱]"),
               (re.compile(r"\b(?:pos|size|frame|tag|title|name|value|desc)=\S*"), "[属性]"))
#: AX 转储特征：命中即整段丢弃（控件树文本绝不外送）
_AX_SIGNATURE = re.compile(r"\bAX[A-Z][A-Za-z]+\b|\brole=|[A-Za-z]Role\b|\bsubrole=|\bframe=|\bpos=\d|控件树")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACES = re.compile(r"\s+")

_ASK = None
_AVAILABLE = None
_BUDGET = GATE_BUDGET_SECONDS
_LOG = None
_CACHE, _ROUNDS = {}, {}
_AVAIL = {"ok": None, "ts": 0.0}
_FAIL = {"streak": 0, "ts": 0.0}
_STATS = {"calls": 0, "cache_hits": 0, "cap_denied": 0, "failures": 0, "ok": 0}
#: T4：最近一次 evaluate 的 voice 判定（bool|None + 时间戳），供 voice_hint 只读消费。
_LAST_VOICE = {"value": None, "ts": 0.0}


def configure(ask=None, available=None, *, timeout=GATE_BUDGET_SECONDS, logger=None) -> None:
    """注入宿主 asker / 可用性探测；传 None 即整体禁用（全链路 fail-open）。"""
    global _ASK, _AVAILABLE, _BUDGET, _LOG
    _ASK = ask if callable(ask) else None
    _AVAILABLE = available if callable(available) else None
    try:
        _BUDGET = max(0.05, float(timeout))
    except (TypeError, ValueError):
        _BUDGET = GATE_BUDGET_SECONDS
    if logger is not None:
        _LOG = logger
    _AVAIL.update({"ok": None, "ts": 0.0})
    _FAIL.update({"streak": 0, "ts": 0.0})
    clear()


def clear() -> None:
    """清空缓存与每轮计数（测试 / 热重载用）。"""
    _CACHE.clear()
    _ROUNDS.clear()
    _LAST_VOICE.update({"value": None, "ts": 0.0})


def reset_for_tests() -> None:
    configure(None, None)
    for key in _STATS:
        _STATS[key] = 0
    clear()


def stats() -> dict:
    return dict(_STATS, enabled=_ASK is not None, budget=_BUDGET)


def sanitize(text, app="") -> str:
    """隐私裁剪：用户原话（≤400 字，路径/链接/密钥/邮箱/AX 属性脱敏）+ App 名（≤40 字）。

    命中 AX 转储特征 → 返回空串（整段丢弃），绝不让控件树文本进入 state。
    """
    try:
        app = _SPACES.sub(" ", _CTRL.sub("", str(app or ""))).strip()[:MAX_APP_CHARS]
        raw = _CTRL.sub("", str(text or ""))
    except Exception:  # noqa: BLE001
        return ""
    if _AX_SIGNATURE.search(raw):
        return ""
    for pattern, repl in _REDACTIONS:
        raw = pattern.sub(repl, raw)
    raw = _SPACES.sub(" ", raw).strip()
    if not raw:
        return ""
    raw = raw[:MAX_STATE_CHARS]
    return ("[前台App] " + app + "\n[用户原话] " + raw) if app else raw


def _spec() -> dict:
    """固定闭集题目（不随本机状态变化）。"""
    return {"operate": {"kind": "bool", "instructions": QUESTION_OPERATE},
            "channel": {"kind": "choice", "instructions": QUESTION_CHANNEL,
                        "criteria": CHANNEL_CRITERIA},
            "voice": {"kind": "bool", "instructions": QUESTION_VOICE}}


def _cache_get(key):
    hit = _CACHE.get(key)
    if not hit:
        return None
    ts, value = hit
    if time.time() - float(ts) > CACHE_TTL_SECONDS:
        _CACHE.pop(key, None)
        return None
    return dict(value)


def _cache_put(key, value) -> None:
    if len(_CACHE) >= CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)), None)
    _CACHE[key] = (time.time(), dict(value))


def _round_allow(scope: str, round_key: str) -> bool:
    """每轮次数上限；scope/round_key 缺省时不计数（单次调用仍在预算内）。"""
    scope, round_key = str(scope or ""), str(round_key or "")
    if not scope or not round_key:
        return True
    key = (scope, round_key)
    rec = _ROUNDS.get(key)
    if not rec or rec.get("round") != round_key:
        rec = _ROUNDS[key] = {"round": round_key, "n": 0}
    if len(_ROUNDS) > 256:
        for old in list(_ROUNDS)[:128]:
            _ROUNDS.pop(old, None)
    if int(rec.get("n") or 0) >= MAX_ASKS_PER_ROUND:
        _STATS["cap_denied"] += 1
        return False
    rec["n"] = int(rec.get("n") or 0) + 1
    return True


async def _probe_available() -> bool:
    """可用性探测（同步/异步探测函数都支持），结果缓存 60s；异常按不可用。"""
    if _ASK is None:
        return False
    if _AVAILABLE is None:
        return True
    now = time.time()
    if _AVAIL["ok"] is not None and now - float(_AVAIL["ts"]) < 60.0:
        return bool(_AVAIL["ok"])
    ok = False
    try:
        result = _AVAILABLE()
        if inspect.isawaitable(result):
            result = await result
        ok = bool(result)
    except Exception:  # noqa: BLE001 - 探测失败按不可用，绝不外抛
        ok = False
    _AVAIL.update({"ok": ok, "ts": now})
    return ok


def _note_failure(exc) -> None:
    _STATS["failures"] += 1
    _FAIL["streak"] = int(_FAIL["streak"] or 0) + 1
    _FAIL["ts"] = time.time()
    if _LOG is not None:
        try:
            _LOG.info("[bili][pc_decision] fail=%r streak=%d（fail-open）", exc, _FAIL["streak"])
        except Exception:  # noqa: BLE001
            pass


def _cooldown_active() -> bool:
    return (int(_FAIL["streak"] or 0) >= FAIL_STREAK_LIMIT
            and (time.time() - float(_FAIL["ts"] or 0.0)) < UNAVAILABLE_TTL)


def _parse(result) -> dict | None:
    """宿主答案 → {"operate","channel","voice"}；结构不符返回 None。"""
    try:
        if not isinstance(result, dict) or not result:
            return None
        out = {"operate": None, "channel": None, "voice": None}
        op = result.get("operate")
        if isinstance(op, dict):
            try:
                out["operate"] = float(op.get("probability")) >= BOOL_THRESHOLD
            except (TypeError, ValueError):
                out["operate"] = None
        ch = result.get("channel")
        if isinstance(ch, dict):
            value = str(ch.get("choice") or "")
            try:
                prob = float(ch.get("probability") or 0.0)
            except (TypeError, ValueError):
                prob = 0.0
            if value in CHANNELS and prob >= CHANNEL_MIN_PROBABILITY:
                out["channel"] = value
        vo = result.get("voice")
        if isinstance(vo, dict):
            try:
                out["voice"] = float(vo.get("probability")) >= BOOL_THRESHOLD
            except (TypeError, ValueError):
                out["voice"] = None
        return out
    except Exception:  # noqa: BLE001
        return None


async def evaluate(text, *, app="", scope="", round_key="") -> dict:
    """一次批量问两个闭集问题（1 次远端调用）：{"operate", "channel", "state"}。

    None=不确定，调用方沿用现有行为。异常/超时/不可解析都在这里收敛成 None。
    """
    state = sanitize(text, app)
    empty = {"operate": None, "channel": None, "voice": None, "state": state}
    if not state or _ASK is None or _cooldown_active():
        return empty
    cached = _cache_get(("eval", state))
    if cached is not None:
        _STATS["cache_hits"] += 1
        cached["state"] = state
        return cached
    if not await _probe_available() or not _round_allow(scope, round_key):
        return empty
    _STATS["calls"] += 1
    try:
        result = await asyncio.wait_for(_ASK(_spec(), state), timeout=_BUDGET)
    except Exception as exc:  # noqa: BLE001 - 超时/网络/契约错误一律 fail-open
        _note_failure(exc)
        return empty
    parsed = _parse(result)
    if parsed is None:
        _note_failure("unparsable")
        return empty
    _FAIL["streak"] = 0
    _STATS["ok"] += 1
    _cache_put(("eval", state), parsed)
    try:  # T4：只记录，供 voice_hint 读取；不新增任何远端调用
        # 仅当 operate is True（确实需要操作电脑）时才采信 voice 判定；
        # 非 PC 操作轮（operate=False/None）置 None，避免普通闲聊误压制陪伴语音及 120s 跨轮连坐。
        voice_val = parsed.get("voice") if parsed.get("operate") is True else None
        _LAST_VOICE.update({"value": voice_val, "ts": time.time()})
    except Exception:  # noqa: BLE001
        pass
    if _LOG is not None:
        try:
            _LOG.info("[bili][pc_decision] operate=%s channel=%s voice=%s len=%d",
                      parsed["operate"], parsed["channel"] or "-",
                      parsed.get("voice"), len(state))
        except Exception:  # noqa: BLE001
            pass
    parsed["state"] = state
    return parsed


async def should_operate(text, *, app="", scope="", round_key=""):
    """入口闸：True=需要操作电脑 / False=不需要 / None=不确定（fail-open）。"""
    try:
        return (await evaluate(text, app=app, scope=scope, round_key=round_key))["operate"]
    except Exception:  # noqa: BLE001
        return None


async def choose_channel(text, *, app="", scope="", round_key=""):
    """通道闸："ax" / "shot" / None（不确定）。"""
    try:
        return (await evaluate(text, app=app, scope=scope, round_key=round_key))["channel"]
    except Exception:  # noqa: BLE001
        return None


def last_voice(max_age=120.0):
    """T4：最近一次 evaluate 的 voice 判定（True/False/None）。

    只读内存、零远端调用、零缓存穿透；超过 max_age 秒视为 None（不跨轮误用）。
    None = 不确定 → 调用方沿用现有语音行为（fail-open）。
    """
    try:
        if _LAST_VOICE.get("value") is None:
            return None
        if time.time() - float(_LAST_VOICE.get("ts") or 0.0) > float(max_age):
            return None
        return bool(_LAST_VOICE["value"])
    except Exception:  # noqa: BLE001
        return None

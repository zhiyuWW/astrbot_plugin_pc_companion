"""出站消息适配层（P4a 重写；不搬 proactive_say.py 的全局状态与宿主门面）。

旧源：core/proactive_say.py 的 6 个符号（deliver / feedback / feedback_text /
take_self_say / confirm_ask / PERSONA_TIMEOUT_SEC）。重写原因（12-p4-recon.md R3.1/R3.6）：
- 旧实现带模块级可变状态（PERSONA_TIMEOUT_SEC :97 被 bg_lease/continue_run 运行时改写、
  去重/统计字典）与陪伴插件门面副作用；
- P4a 阶段新插件还没有 AstrBot 发送通道 → 统一走可注入 sink：默认 NoopSink 只记日志、
  返回「未接线」，P4b 注入真实 sink（AstrBot 私聊发送）即可，调用方无需再改。
纯组装函数（take_self_say / feedback 的事件陈述）沿用旧源算法（纯函数、无副作用）。
红线：不 import astrbot / better_life / astrbot_plugin_*。
"""

from __future__ import annotations

import re
import time
from typing import Protocol, runtime_checkable

from .log import get_logger

log = get_logger(__name__)

#: 旧源的生成硬超时默认值（proactive_say.py:97）。保留为只读常量：
#: 新实现用 Outbound(persona_timeout_sec=...) 的实例状态，禁止运行时改写模块全局。
PERSONA_TIMEOUT_SEC = 8.0

# ---- 缺陷④修复：插件兜底句表（全仓唯一一处定义） --------------------------------
# 口吻红线（用户真机取证）：插件**不得冒充人格说整句**（理解确认式问句、
# 开跑/收尾式整句模板）。插件自己只能发**最小事实状态**标记，
# 默认路径是人格自己组织语言（事实经 capability_hint 注入通道交给她）。
# 整体关闭：FALLBACK_ENABLED = False（或沿用面板开关 safety.start_ack_enabled）。
FALLBACK_ENABLED = True
FALLBACK_COPY = {
    "start": "（已开始处理）",
    "progress": "（处理中）",
    "stall": "（遇到问题，正在换方式）",
    "done": "（已完成）",
    "confirm": "（需要你确认一次）",
}
#: 人格是否说过话的进程内信号：note_self_say 由 continue_run 轮末写入；
#: mark_persona_silent 只在「人格明确一个字都没出」时标记。插件默认沉默，
#: 只有 persona_silent() 为真（= 人格明确沉默/超时）才允许启用兜底表（缺陷③）。
_PERSONA_STATE: dict = {}
PERSONA_STATE_TTL = 900.0

SAY_MARK = "#SAY"
SAY_MAX = 60
FEEDBACK_KINDS = ("start", "progress", "stall", "done")
_SAY_RE = re.compile(r"[#" + chr(0xFF03) + r"]\s*SAY", re.I)
_SAY_BARE_RE = re.compile(r"^\s*SAY\s*[:\uff1a]\s*", re.I)
_TELEMETRY_WORDS = ("工具", "已启动", "上一步", "轮")
_TELEMETRY_ASCII = re.compile(r"(?i)(?:bash|done|pc_)\w*|(?<![A-Za-z0-9])ok(?![A-Za-z0-9])")
_ACTION_HEADS = ("把", "下载", "安装", "打开", "启动", "关闭", "跑", "执行", "写",
                 "整理", "清理", "查", "搜", "点", "看", "发给", "发送")
_GOAL_VERBS = ("打开", "下载", "安装", "整理", "清理", "查一下", "查查", "查询", "查",
               "搜索", "搜一下", "搜", "玩会", "玩玩", "玩", "启动", "关闭",
               "看看", "看一下", "看", "写一下", "写", "做一个", "做", "修一下", "修")
_GOAL_PRONOUN = re.compile(r"^(?:鱼|小[^，,]{0,2}|你|您|请|帮我|给我|麻烦|能不能|可以)+[，,]?\s*")
_GOAL_TAIL_CUT = ("，", ",", "。", "；", "！", "？", "看看", "看一下", "玩会", "自己玩",
                  "跑一下", "弄一下", "吧", "呗", "呀")
_RAW_KEYS = ("task", "goal", "query", "prompt", "hint", "title", "app", "text")
_POLITE = ("帮我", "帮忙", "麻烦你", "麻烦", "请", "给我", "替我", "能不能",
           "可以", "你能", "你可以")
_LOC_RE = re.compile(r"^在(?:我的)?(?:电脑|本机|[Mm]ac[Bb]ook|[Mm]ac)(?:上|里)\s*")


@runtime_checkable
class Sink(Protocol):
    """出站 sink 协议：协作异步的 send(text, umo=...) → dict。

    umo 是 AstrBot 会话标识；真实 sink 拿不到 umo 时必须拒发（见 main.py 的 HostSink），
    绝不猜测目标会话。默认 NoopSink 只记日志。
    """

    async def send(self, text: str, *, umo: str = "") -> dict:
        ...


class NoopSink:
    """默认 sink：只记日志、不触达任何平台（P4b 用真实 sink 替换）。"""

    kind = "noop"

    async def send(self, text: str, *, umo: str = "") -> dict:
        body = str(text or "")
        log.info("[pc_outbound] noop sink chars=%d text=%s", len(body), body[:120])
        # ok=False：明确表示「未接线」，避免调用方把 no-op 当成已送达（P4b 注入真实 sink 后才是 True）
        return {"ok": False, "sink": self.kind, "chars": len(body),
                "why": "P4a noop sink（P4b 注入 AstrBot 发送通道）"}


def _clean_self_say(raw) -> str:
    """她自己的那一句：剥标记/引号/空白，只要一句（旧源 proactive_say.py:162 逐字沿用）。"""
    try:
        text = " ".join(str(raw or "").replace(SAY_MARK, " ").split())
        _quotes = "".join(chr(c) for c in (0x201c, 0x201d, 0x2018, 0x2019, 0x300c,
                                           0x300d, 0x300e, 0x300f, 0xff08, 0xff09))
        text = text.strip(" " + chr(9) + chr(34) + chr(39) + _quotes + "()[]<>")
        if not text:
            return ""
        for sep in ("。", "！", "？"):
            idx = text.find(sep)
            if idx > 0:
                text = text[:idx]
                break
        text = text.strip(" ，,；;：:")
        if len(text) > SAY_MAX:
            text = text[:SAY_MAX].rstrip(" ，,；; ")
        bad = ("{", "}", chr(96) * 3, SAY_MARK, "source=", "http://", "https://")
        if not text or any(b in text for b in bad):
            return ""
        return text
    except Exception:  # noqa: BLE001
        return ""


def _persona_entry(umo, now=None):
    key = str(umo or "")
    if not key:
        return None
    ts = float(now if now is not None else time.time())
    ent = _PERSONA_STATE.get(key)
    if not isinstance(ent, dict):
        ent = {}
        _PERSONA_STATE[key] = ent
    if ts - float(ent.get("ts") or 0.0) > PERSONA_STATE_TTL:
        ent.clear()
        ent["ts"] = ts
    return ent


def note_self_say(umo, say, seq=0, now=None) -> str:
    """记录人格自己说的一句话（continue_run 轮末调用；恢复 P4a 漏掉的旧源符号）。"""
    try:
        text = str(say or "").strip()
        ent = _persona_entry(umo, now=now)
        if ent is None:
            return ""
        if text:
            ent["say"] = text[:200]
            ent["say_ts"] = float(now if now is not None else time.time())
            ent.pop("silent_ts", None)
        return text
    except Exception:  # noqa: BLE001
        return ""


def fresh_self_say(umo, max_age=120.0) -> str:
    """人格最近一句自己的话（超时/为空返回空串）。"""
    ent = _PERSONA_STATE.get(str(umo or ""))
    if not isinstance(ent, dict):
        return ""
    try:
        ts = float(ent.get("say_ts") or 0.0)
        if ts and (time.time() - ts) <= float(max_age):
            return str(ent.get("say") or "")
    except Exception:  # noqa: BLE001
        return ""
    return ""


def mark_persona_silent(umo, why="", now=None) -> bool:
    """人格明确没出声（整轮无任何文字输出）——兜底表唯一允许启用的信号。"""
    ent = _persona_entry(umo, now=now)
    if ent is not None:
        ent["silent_ts"] = float(now if now is not None else time.time())
        ent["silent_why"] = str(why or "")[:80]
        ent.pop("say_ts", None)
        ent.pop("say", None)
    return True


def persona_silent(umo, within=180.0) -> bool:
    """人格是否「明确沉默」（窗口内被标记过、且之后没再说过话）。"""
    ent = _PERSONA_STATE.get(str(umo or ""))
    if not isinstance(ent, dict):
        return False
    try:
        ts = float(ent.get("silent_ts") or 0.0)
        return bool(ts) and (time.time() - ts) <= float(within)
    except Exception:  # noqa: BLE001
        return False


def reset_persona_state() -> None:
    """离线单测复位。"""
    _PERSONA_STATE.clear()


def fallback_text(kind, *, stage="") -> str:
    """唯一兜底句出口：只返回最小事实状态；整体关闭/未知 kind 返回空串。

    每次生成都打一行 source=template_fallback，供真机 backend.log 直接取证（缺陷③）。
    """
    if not FALLBACK_ENABLED:
        return ""
    key = str(kind or "")
    text = (FALLBACK_COPY.get(key + ":" + str(stage or ""))
            or FALLBACK_COPY.get(key) or "")
    if text:
        log.info("[pc_outbound] fallback_text kind=%s text=%s source=template_fallback",
                 key, text)
    return text


def take_self_say(raw_text) -> tuple:
    """从她这轮输出里取出 #SAY 那一句，并从正文里剥掉：返回 (她的话, 剩下正文)。纯函数。

    与旧源 proactive_say.py:376 同算法：全角井号/大小写/行首裸 SAY:/标记后换行都认。
    """
    try:
        lines = str(raw_text or "").splitlines()
        say = ""
        kept = []
        i = 0
        while i < len(lines):
            line = lines[i]
            hit = _SAY_RE.search(line)
            if hit:
                rest = line[hit.end():].lstrip(" " + chr(9) + ":：-—>》")
                candidate = _clean_self_say(rest)
                if not candidate:
                    j = i + 1
                    while j < len(lines):
                        nxt = lines[j].strip()
                        j += 1
                        if not nxt or _SAY_RE.search(nxt):
                            continue
                        bare = _SAY_BARE_RE.match(nxt)
                        if bare:
                            nxt = nxt[bare.end():]
                        candidate = _clean_self_say(nxt)
                        if candidate:
                            i = j - 1
                            break
                if candidate and not say:
                    say = candidate
                i += 1
                continue
            bare = _SAY_BARE_RE.match(line)
            if bare and not say:
                candidate = _clean_self_say(line[bare.end():])
                if candidate:
                    say = candidate
                    i += 1
                    continue
            kept.append(line)
            i += 1
        return say, chr(10).join(kept).strip()
    except Exception:  # noqa: BLE001
        return "", str(raw_text or "")


def _looks_verb(text) -> bool:
    t = str(text or "").strip()
    return bool(t) and any(t.startswith(head) for head in _ACTION_HEADS)


def _plain(raw, width=20) -> str:
    """把一句人话压成能拼进反馈的短任务串（旧源 proactive_say.py:236 逐字沿用）。"""
    try:
        text = " ".join(str(raw or "").split())
        if not text:
            return ""
        for word in _TELEMETRY_WORDS:
            text = text.replace(word, " ")
        text = _TELEMETRY_ASCII.sub(" ", text)
        head_match = re.match(r"^([^，,]{1,3})[，,]\s*(.+)$", text)
        if head_match and not _looks_verb(head_match.group(1)):
            text = head_match.group(2)
        for word in _POLITE:
            if text.startswith(word) and len(text) > len(word):
                text = text[len(word):].lstrip(" ，,")
                break
        text = _LOC_RE.sub("", text)
        clauses = [c.strip() for c in re.split(r"[，,。！？!?；;]", text) if c.strip()]
        if clauses:
            text = clauses[0] if len(clauses[0]) >= 4 else text
        text = text.replace("#SAY", " ").strip(" .，,、:：…")
        text = " ".join(text.split())
        if len(text) > width:
            text = text[:width].rstrip(" ")
        return text
    except Exception:  # noqa: BLE001
        return ""


def _raw_task(facts) -> str:
    try:
        for key in _RAW_KEYS:
            value = " ".join(str((facts or {}).get(key) or "").split())
            if value:
                return value
    except Exception:  # noqa: BLE001
        pass
    return ""


def _event_statement(kind, *, stage="", facts=None) -> str:
    """兜底：只出最小事实状态标记（缺陷④：不再拼第一人称整句/冒充人格）。

    组成逻辑收敛到 fallback_text()/FALLBACK_COPY（全仓唯一一处），facts 仅保留签名兼容。
    """
    return fallback_text(kind, stage=stage)


def confirm_fallback(task) -> str:
    """确认问句兜底：只出最小事实状态，不再冒充人格复述理解（缺陷④）。

    task 参数保留签名兼容；问句本身由人格自己组织（见 Outbound.confirm_ask 的默认路径）。
    """
    return fallback_text("confirm")


def feedback(kind, *, stage="", facts=None, self_say="", umo="") -> tuple:
    """纯组装：优先她自己的 #SAY（source=self），否则事件陈述（source=fallback）。"""
    try:
        raw = str(self_say or "")
        say = take_self_say(raw)[0] if SAY_MARK in raw else _clean_self_say(raw)
        if say:
            return say, "self"
        text = str(_event_statement(kind, stage=stage, facts=facts) or "").strip()
        return (text, "fallback") if text else ("", "none")
    except Exception:  # noqa: BLE001
        return "", "none"


def feedback_text(kind, *, stage="", facts=None, self_say="") -> str:
    """兼容入口：只要文本；组装失败返回空串。"""
    return feedback(kind, stage=stage, facts=facts, self_say=self_say)[0]


#: 运行期默认 sink（P4b：main.py 启动时注入真实 AstrBot 私聊发送；注入失败保持 NoopSink）。
_DEFAULT_SINK = NoopSink()


def set_default_sink(sink) -> None:
    """注入全局出站 sink（main.py 的宿主边界调用；传 None 恢复 NoopSink）。"""
    global _DEFAULT_SINK
    _DEFAULT_SINK = sink if sink is not None else NoopSink()


def get_default_sink():
    return _DEFAULT_SINK


class Outbound:
    """出站服务：sink 可注入；超时等状态都是实例状态，不是模块全局。"""

    def __init__(self, sink=None, *, persona_timeout_sec=PERSONA_TIMEOUT_SEC):
        self.sink = sink if sink is not None else get_default_sink()
        self.persona_timeout_sec = float(persona_timeout_sec)
        self._last = None

    async def deliver(self, host, umo, text, *, bvid="", kind="") -> tuple:
        """把一句话交给 sink：(成功, 一句话原因)；任何失败都只返回 False，绝不上抛。"""
        body = str(text or "").strip()
        if not body:
            return False, "没有要说的话"
        try:
            try:  # P4b：真实 sink 需要 umo 才知道发到哪个会话；旧式单参 sink 保持兼容。
                receipt = await self.sink.send(body, umo=str(umo or ""))
            except TypeError:
                receipt = await self.sink.send(body)
        except Exception as exc:  # noqa: BLE001 - 出站失败不许拖住主链
            log.warning("[pc_outbound] sink 异常 umo=%s err=%r", umo, exc)
            return False, "sink 抛异常：%s" % type(exc).__name__
        ok = bool(isinstance(receipt, dict) and receipt.get("ok"))
        self._last = {"text": body[:120], "kind": str(kind or ""), "ok": ok}
        if ok:
            return True, "已交给 sink(%s)" % receipt.get("sink", "?")
        return False, "sink 未接收：%r" % (receipt,)

    async def confirm_ask(self, host, umo, task, *, key="") -> tuple:
        """二次确认问句：默认交给人格自己问（插件不出站），仅人格明确沉默才兜底。

        返回 (False, "persona_first") 表示「问句交给对话人格」——调用方
        （continue_run._pc_confirm_gate）据此把问句请求转成给模型的指令，而不是替她说。
        """
        if not persona_silent(umo):
            log.info("[pc_outbound] confirm_defer umo=%s（问句交给对话人格自己组织）",
                     str(umo or "")[:24])
            return False, "persona_first"
        text = fallback_text("confirm")
        if not text:
            return False, "fallback_disabled"
        return await self.deliver(host, umo, text, bvid=str(key or ""), kind="confirm")


async def deliver(host, umo, text, *, bvid="", kind="", sink=None) -> tuple:
    """模块级兼容入口（调用方不传 sink 时用默认 NoopSink，只记日志）。"""
    return await Outbound(sink=sink).deliver(host, umo, text, bvid=bvid, kind=kind)


async def confirm_ask(host, umo, task, *, key="", sink=None) -> tuple:
    return await Outbound(sink=sink).confirm_ask(host, umo, task, key=key)


__all__ = ["PERSONA_TIMEOUT_SEC", "SAY_MARK", "FEEDBACK_KINDS", "Sink", "NoopSink",
           "Outbound", "deliver", "confirm_ask", "feedback", "feedback_text",
           "take_self_say", "confirm_fallback", "set_default_sink", "get_default_sink",
           "FALLBACK_ENABLED", "FALLBACK_COPY", "fallback_text", "note_self_say",
           "fresh_self_say", "mark_persona_silent", "persona_silent", "reset_persona_state"]

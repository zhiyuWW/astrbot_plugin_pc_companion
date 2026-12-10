"""记忆读写边界（P5）：什么时候需要从记忆插件读写、写什么/读什么（纯 stdlib，零依赖）。

用户判据原话：「cua 插件会自己维护电脑的操作经验，不会污染记忆，她只需要记真正
需要知道的那些，cua 这一侧也仅仅读她真正需要告诉 cua 的那些」。

判据（唯一真源，全部代码只看这一个模块）：

- 写判据：这条信息在 7 天后、换一个不相关的任务、她仍然需要知道，且无法从当前电脑
  状态重新观察出来，才写；只限称呼 / 电脑偏好 / 约定与禁忌 / 重要成果 / 重要阻塞 /
  电脑环境事实。普通点击、输入、按键、截图、流程步骤、失败重试、诊断输出、回执与
  会话上下文一律不写（操作经验归 pc_ops，本次结果归回执与回复）。
- 读判据：平时 0 次；只有用户这一轮的话里出现指向她自己的偏好/约定信号（记得/上次/
  习惯/以后/别/叫我…）且当前 prompt 里还没有这条信息时，读一次、top_k≤3；
  每轮≤1、每会话≤3，硬上限 1.5s；拿不到就按默认执行，不追问不编造。

契约口径（来自 pc_plugin/memory.py 的只读核对，不在本模块重述）：
- 幂等键 4–128 字符；本模块三种前缀：
    pcpref:<sha12(umo)>:<sha16(规范化正文)>   同一句偏好说十遍 = 1 条
    pctask:<origin_key[:32]>:done|blocked     同一任务最多 1 条
    pcenv:<sha16(事实)>                       同一环境事实 = 1 条
- memory_type：event 已证合法；其余类型走 MEMORY_TYPE_MAP，遇 422 由 memory.remember
  单次回落 event（不是重试风暴）。
- 失败纪律：409 不重试不换键；429 直接丢弃不排队；连续 3 次失败 => 5 分钟熔断；
  任何记忆失败绝不影响操作与回执。

本模块禁止 import astrbot / better_life / cua / core / runtime / assembly；只用 stdlib。
所有网络请求都不在本模块发生：写由 port.py、读由 capability_hint.py 调用，
两边都 fail-soft。这里只提供判据、模板、键口径、频率上限与熔断。
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

# ---------------------------------------------------------------------------
# 契约常量
# ---------------------------------------------------------------------------
#: memory_type 回落值：仓库内已证合法（memory.py:68-71 的实证）。
MEMORY_TYPE_FALLBACK = "event"
#: 语义类别 -> 记忆插件 memory_type。event 全部已证合法；pref 用服务端对非法值的归一
#: 目标 explicit_memory（memory.py:12,69-70 的实证），若被 422 拒绝则回落 event。
MEMORY_TYPE_MAP: Dict[str, str] = {
    "task_done": "event",
    "task_blocked": "event",
    "env": "event",
    "pref": "explicit_memory",
}

#: 实际写入正文上限（契约 2000；本插件刻意更短，只写关键事实字段）。
MAX_CONTENT_CHARS = 120
#: 读：单次 top_k 上限与硬超时。
RECALL_TOP_K = 3
READ_HARD_TIMEOUT_SECONDS = 1.5
#: 读频率上限：每会话 ≤3 次；同一轮（同一条用户消息）只 1 次。
SESSION_RECALL_MAX = 3
ROUND_RECALL_TTL_SECONDS = 600.0
#: 写频率上限（任务级键天然 1/任务，这里补偏好/环境两类）。
PREF_SESSION_MAX = 5
ENV_DAILY_MAX = 2
#: 进程内写入去重台账容量：同键第二次不再发请求（服务端 replayed 也不该白花一次 HTTP）。
WRITE_LEDGER_CAP = 256
#: 熔断：连续 3 次失败 -> 两通道静默 5 分钟。
BREAKER_FAILURE_THRESHOLD = 3
BREAKER_SECONDS = 300.0

# ---------------------------------------------------------------------------
# 写入白名单（显式里程碑表）
# ---------------------------------------------------------------------------
#: 任务级动作：只有它们的结果可能成为「重要成果 / 重要阻塞」；其余 11 个工具不存在
#: 任何自动写入路径（普通点击/输入/截图/流程步骤/诊断/状态查询一律不写）。
TASK_ACTIONS = frozenset({"pc_plan_run", "pc_agent"})
#: 「重要阻塞」只认显式的环境级失败码（UI 临时失败、重试、读屏失败都不算）。
ENV_BLOCK_CODES = frozenset({
    "auth_required", "permission_denied", "login_required",
    "app_unavailable", "credential_expired",
})
#: 「环境事实」只有 payload 显式带 env_facts 字段才写（当前无生产者 ⇒ 不自动写）。
ENV_FACT_FIELD = "env_facts"

#: 允许写记忆的语义类别（白名单全表；judge_write 只产出 task_done/task_blocked/env）。
WRITE_KINDS = frozenset({"pref", "task_done", "task_blocked", "env"})
#: 显式不写清单（写进代码而不是注释：任何新增自动写路径都必须先从这里删条目）。
NEVER_WRITE_ACTIONS = frozenset({
    "pc_click", "pc_type", "pc_key", "pc_screen", "pc_screen_send",
    "pc_flow", "pc_doctor", "pc_dsh_link", "pc_dsh_task", "pc_overlay_end",
    "pc_batch",
})

#: R1 信号词：用户这一轮的话在问「她记得我的偏好/约定吗」。
SIGNAL_WORDS: Tuple[str, ...] = (
    "记得", "上次", "以前", "之前", "习惯", "偏好", "喜欢", "以后", "每次",
    "叫我", "称呼", "说过", "告诉过", "不要", "别忘",
)
_SIGNAL_RE = re.compile("|".join(SIGNAL_WORDS))
#: 「这条信息已经在当前 prompt 里」的标记（本插件读注入的固定前缀）。
RECALL_MARKER = "【她记得】"

#: 旧版本写入的逐工具模板（"pc_click：执行成功"）—— 读回来也不能注入，否则污染会回流。
_LEGACY_NOISE_RE = re.compile(
    r"^[a-z_]+(?:\([a-z_]+\))?：执行成功$"
    r"|^pc_screen\(look\)：截图成功"
)


@dataclass(frozen=True)
class Draft:
    """一条准备写入记忆的摘要（模板拼装，零额外 LLM token）。"""

    kind: str          # pref / task_done / task_blocked / env
    content: str       # 关键事实字段，≤ MAX_CONTENT_CHARS
    importance: float
    dedupe_key: str    # 幂等键（口径见本模块 docstring）
    memory_type: str   # 契约类型（MEMORY_TYPE_MAP 解析结果）

    def as_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind, "content": self.content,
            "importance": self.importance, "dedupe_key": self.dedupe_key,
            "memory_type": self.memory_type,
        }


# ---------------------------------------------------------------------------
# 幂等键口径
# ---------------------------------------------------------------------------
def _sha(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8", "ignore")).hexdigest()


def sha12(text: str) -> str:
    return _sha(text)[:12]


def sha16(text: str) -> str:
    return _sha(text)[:16]


def normalize(text: str) -> str:
    """规范化正文：折叠空白、去首尾、压缩全角空格——同一句话措辞不变 = 同一键。"""
    value = str(text or "").replace("\u3000", " ").strip()
    return re.sub(r"\s+", " ", value)


def build_idem_key(kind: str, *, umo: str = "", norm: str = "",
                   origin_key: str = "", variant: str = "done") -> str:
    """按新口径生成幂等键；参数缺失抛 ValueError（调用方必须显式给全）。

    kind: pref => pcpref:<sha12(umo)>:<sha16(norm)>
          task_done/task_blocked => pctask:<origin_key[:32]>:done|blocked
          env => pcenv:<sha16(norm)>
    键长恒在 4–128 契约区间内。
    """
    name = str(kind or "").strip()
    if name == "pref":
        if not umo or not normalize(norm):
            raise ValueError("pref key requires umo and norm")
        return "pcpref:%s:%s" % (sha12(umo), sha16(normalize(norm)))
    if name in ("task_done", "task_blocked"):
        token = str(origin_key or "").strip()
        if not token:
            raise ValueError("%s key requires origin_key" % name)
        suffix = "done" if name == "task_done" else "blocked"
        if variant and name == "task_done":
            suffix = "done"
        return "pctask:%s:%s" % (token[:32], suffix)
    if name == "env":
        fact = normalize(norm)
        if not fact:
            raise ValueError("env key requires fact")
        return "pcenv:%s" % sha16(fact)
    raise ValueError("unknown memory kind: %r" % (kind,))


# ---------------------------------------------------------------------------
# 写入判据：工具结果 -> Draft or None
# ---------------------------------------------------------------------------
def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _first_str(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _clip(text: str, limit: int = MAX_CONTENT_CHARS) -> str:
    value = normalize(text)
    return value[:limit]


def judge_write(action: str, payload: Mapping, *, origin_key: str = "",
                umo: str = "", arguments: Optional[Mapping] = None) -> Optional[Draft]:
    """工具结果 -> 是否写记忆、写什么。返回 None 表示不写（绝大多数情况）。

    只有三种显式里程碑能写：
      1) 任务成果：pc_plan_run 成功且 payload.done>0（一次批量任务 = 1 条，任务级）；
      2) 重要阻塞：任务级动作失败且错误码属于环境级（ENV_BLOCK_CODES）；
      3) 环境事实：payload 显式携带 env_facts（显式信号；当前无生产者）。
    其余一切（普通点击/输入/按键/截图/流程步骤/失败重试/诊断/状态查询/回执）不写。
    """
    name = str(action or "").strip()
    data = payload if isinstance(payload, Mapping) else {}
    args = arguments if isinstance(arguments, Mapping) else {}
    origin = str(origin_key or "").strip()

    if name in NEVER_WRITE_ACTIONS:
        return None

    ok = data.get("ok") is True

    # 0) 环境事实：payload 显式声明 env_facts 才写（不猜、不从诊断输出里挖）
    facts = data.get(ENV_FACT_FIELD)
    if ok and isinstance(facts, (list, tuple)) and facts:
        fact = _clip(_first_str(*facts), 80)
        if fact:
            return Draft(
                kind="env", content=_clip("环境：%s" % fact), importance=0.5,
                dedupe_key=build_idem_key("env", norm=fact),
                memory_type=MEMORY_TYPE_MAP["env"],
            )

    # 1) 任务成果：pc_plan_run 的 {"ok":true,"done":N,"app":X}（pc_main.py:1275）
    if ok and name == "pc_plan_run":
        done = _as_int(data.get("done"), 0)
        if done <= 0 or not origin:
            return None
        app = _first_str(data.get("app"), args.get("app"))
        content = "任务完成：批量执行 %d 步" % done
        if app:
            content += "（应用：%s）" % app
        return Draft(
            kind="task_done", content=_clip(content), importance=0.6,
            dedupe_key=build_idem_key("task_done", origin_key=origin),
            memory_type=MEMORY_TYPE_MAP["task_done"],
        )

    # 2) 重要阻塞：只认环境级失败码（临时 UI 失败/重试不写）
    if not ok and name in TASK_ACTIONS and origin:
        code = _first_str(data.get("code"), data.get("error")).lower()
        if code in ENV_BLOCK_CODES:
            msg = _first_str(data.get("msg"), data.get("message"), data.get("text"), code)
            content = "阻塞：%s（%s）" % (_clip(msg, 80), code)
            return Draft(
                kind="task_blocked", content=_clip(content), importance=0.5,
                dedupe_key=build_idem_key("task_blocked", origin_key=origin),
                memory_type=MEMORY_TYPE_MAP["task_blocked"],
            )

    return None


def build_pref_draft(umo: str, label: str, text: str, *, importance: float = 0.8) -> Optional[Draft]:
    """用户明确说出的称呼/偏好/约定（由上层显式判定后调用）——本迭代不自动触发。

    保留构造器是为了键口径与模板只有一处：以后若由模型/面板显式声明偏好，直接用它。
    """
    body = _clip(text, 100)
    label = str(label or "").strip() or "偏好"
    if not body:
        return None
    try:
        key = build_idem_key("pref", umo=umo, norm=body)
    except ValueError:
        return None
    return Draft(kind="pref", content=_clip("%s：%s" % (label, body)),
                 importance=float(importance), dedupe_key=key,
                 memory_type=MEMORY_TYPE_MAP["pref"])


# ---------------------------------------------------------------------------
# 读判据：R1（用户话里的偏好/约定信号）
# ---------------------------------------------------------------------------
def should_recall(user_text: str, *, context_text: str = "") -> bool:
    """R1 判据：有信号词，且当前 prompt 里还没有注入过这条信息。"""
    text = str(user_text or "")
    if not text.strip():
        return False
    if RECALL_MARKER in str(context_text or ""):
        return False
    return bool(_SIGNAL_RE.search(text))


def build_recall_query(user_text: str) -> str:
    """窄查询串：「用户原话前 120 字 + 电脑 偏好 约定」（契约 query ≤500）。"""
    head = str(user_text or "").strip()[:120]
    return (head + " 电脑 偏好 约定").strip()[:500]


def format_recall_hint(rows: Iterable[Mapping], *, top_k: int = RECALL_TOP_K,
                       max_chars: int = 300) -> str:
    """把 recall 结果收成 ≤300 字的注入块；旧版逐工具模板（噪声）一律丢弃。"""
    items: List[str] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        content = normalize(str(row.get("content") or ""))
        if not content or _LEGACY_NOISE_RE.search(content):
            continue
        if content in items:
            continue
        items.append(content[:100])
        if len(items) >= max(1, min(RECALL_TOP_K, int(top_k or RECALL_TOP_K))):
            break
    if not items:
        return ""
    body = ("；".join(items))[: max_chars - len(RECALL_MARKER)]
    return ("%s（来自记忆插件，仅作参考）%s" % (RECALL_MARKER, body))[:max_chars]


# ---------------------------------------------------------------------------
# 频率上限与进程内状态
# ---------------------------------------------------------------------------
class WriteLedger:
    """同键只发一次写请求的进程内台账（容量上限，防内存增长）。"""

    def __init__(self, cap: int = WRITE_LEDGER_CAP) -> None:
        self._cap = int(cap)
        self._seen: Dict[str, float] = {}

    def take(self, key: str) -> bool:
        token = str(key or "").strip()
        if not token:
            return False
        if token in self._seen:
            return False
        self._seen[token] = time.time()
        while len(self._seen) > self._cap:
            self._seen.pop(next(iter(self._seen)))
        return True

    def reset(self) -> None:
        self._seen.clear()


class Breaker:
    """连续失败熔断：连续 N 次失败 -> 两通道静默 M 秒（只留一条日志）。"""

    def __init__(self, threshold: int = BREAKER_FAILURE_THRESHOLD,
                 seconds: float = BREAKER_SECONDS) -> None:
        self._threshold = int(threshold)
        self._seconds = float(seconds)
        self._fails = 0
        self._until = 0.0

    def allowed(self, now: Optional[float] = None) -> bool:
        current = time.time() if now is None else float(now)
        return current >= self._until

    def success(self) -> None:
        self._fails = 0
        self._until = 0.0

    def failure(self, code: str = "", now: Optional[float] = None) -> bool:
        """记一次失败；返回是否刚触发熔断。409 是代码 bug（同键不同内容），不计入熔断。"""
        if str(code or "").strip() == "idempotency_conflict":
            return False
        current = time.time() if now is None else float(now)
        self._fails += 1
        if self._fails >= self._threshold:
            self._fails = 0
            self._until = current + self._seconds
            return True
        return False

    def reset(self) -> None:
        self._fails = 0
        self._until = 0.0


class FrequencyLimiter:
    """会话/日级频率上限（只存计数，不写盘）。"""

    def __init__(self) -> None:
        self._session: Dict[str, int] = {}
        self._round_seen: Dict[Tuple[str, str], float] = {}
        self._day = ""
        self._day_count = 0

    # -- 读：每轮 ≤1、每会话 ≤3 ---------------------------------------------
    def recall_allowed(self, umo: str, user_text: str, now: Optional[float] = None) -> bool:
        current = time.time() if now is None else float(now)
        session = str(umo or "")
        round_key = (session, sha16(str(user_text or "").strip()))
        # 同一轮（同一条用户消息）只允许一次：LLM 重试会重复触发钩子。
        for token in [key for key, ts in self._round_seen.items()
                      if current - ts > ROUND_RECALL_TTL_SECONDS]:
            self._round_seen.pop(token, None)
        if round_key in self._round_seen:
            return False
        if self._session.get(session, 0) >= SESSION_RECALL_MAX:
            return False
        self._round_seen[round_key] = current
        self._session[session] = self._session.get(session, 0) + 1
        return True

    # -- 写：偏好 ≤5/会话，环境事实 ≤2/天（任务级键天然 1/任务）----------------
    def pref_allowed(self, umo: str) -> bool:
        session = str(umo or "")
        if self._session.get("pref:" + session, 0) >= PREF_SESSION_MAX:
            return False
        self._session["pref:" + session] = self._session.get("pref:" + session, 0) + 1
        return True

    def env_allowed(self, now: Optional[float] = None) -> bool:
        current = time.time() if now is None else float(now)
        day = time.strftime("%Y-%m-%d", time.localtime(current))
        if day != self._day:
            self._day = day
            self._day_count = 0
        if self._day_count >= ENV_DAILY_MAX:
            return False
        self._day_count += 1
        return True

    def reset(self) -> None:
        self._session.clear()
        self._round_seen.clear()
        self._day = ""
        self._day_count = 0


#: 进程级单例（port.py / capability_hint.py 共用；测试用 reset_state 复位）。
WRITES = WriteLedger()
BREAKER = Breaker()
BUDGET = FrequencyLimiter()


def write_allowed(now: Optional[float] = None) -> bool:
    """写通道总闸：熔断期间零请求。"""
    return BREAKER.allowed(now)


def take_write_slot(key: str) -> bool:
    """同键只写一次（服务端幂等 replay 也不值得白花一次 HTTP）。"""
    return WRITES.take(key)


def note_memory_result(ok: bool, code: str = "", now: Optional[float] = None) -> bool:
    """写/读通道的失败记账；返回是否刚触发熔断（调用方只记一条日志，别打扰用户）。"""
    if ok:
        BREAKER.success()
        return False
    return BREAKER.failure(str(code or ""), now=now)


def recall_allowed(umo: str, user_text: str, now: Optional[float] = None) -> bool:
    return BUDGET.recall_allowed(umo, user_text, now=now)


def reset_state() -> None:
    """测试/重载复位：清空去重台账、熔断与频率计数（幂等）。"""
    WRITES.reset()
    BREAKER.reset()
    BUDGET.reset()


__all__ = [
    "MEMORY_TYPE_FALLBACK", "MEMORY_TYPE_MAP", "MAX_CONTENT_CHARS",
    "RECALL_TOP_K", "READ_HARD_TIMEOUT_SECONDS",
    "SESSION_RECALL_MAX", "PREF_SESSION_MAX", "ENV_DAILY_MAX",
    "TASK_ACTIONS", "ENV_BLOCK_CODES", "ENV_FACT_FIELD", "WRITE_KINDS",
    "NEVER_WRITE_ACTIONS", "SIGNAL_WORDS", "RECALL_MARKER",
    "Draft", "sha12", "sha16", "normalize", "build_idem_key", "judge_write",
    "build_pref_draft", "should_recall", "build_recall_query", "format_recall_hint",
    "WriteLedger", "Breaker", "FrequencyLimiter",
    "WRITES", "BREAKER", "BUDGET",
    "write_allowed", "take_write_slot", "note_memory_result", "recall_allowed",
    "reset_state",
]

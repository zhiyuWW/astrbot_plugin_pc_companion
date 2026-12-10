"""owner receipt 存根：native 回执的稳定标识 + 持久化。

契约真源（对陪伴插件只读核对，未改其源码）：
- companion_v2/capabilities/native.py:146-176 parse_result：
  * 受理的回执键集合恰好 11 个（native.py:150-153）；
  * effect：side_effect==none 必须是 "none" 且 operation_id 必须为 None；其余
    succeeded→"committed" / failed→"not_committed" / unknown→"unknown"（:155-158）；
  * failed 状态必须带 receipt_ref（:161-162）。
- 随后构造 TaskResult（companion_v2/execution/models.py:316-363）：
  * effect 为 committed/not_committed 时 receipt_ref 必须非空，否则抛
    ValueError("an owner receipt must support a known effect result")（:348-349）；
  * effect=committed 时 status 必须 succeeded 且 operation_id 非空（:350-351）。
- operation_id/receipt_ref 走 _opaque（companion_v2/identity_policy/models.py:65-70）：
  非空 str、无首尾空白、长度 ≤512。
⇒ 因此凡是 side_effect != none 的工具（本插件 12 个全部如此，无 side_effect=none 的工具），
  成功/拒绝/失败/未接线等**每一种**回执都必须带非空 operation_id 与 receipt_ref。

持久化口径（用户要求「持久化到新插件自己的数据目录，不要写别处」）：
  <data_root>/state/receipts/{counter.json,receipts.jsonl}
  <data_root> = PC_COMPANION_DATA_ROOT > ~/.astrbot/data/plugin_data/astrbot_plugin_pc_companion
只落回执元数据（ID/action/state/effect/ok/error/时间 + origin/umo 的 sha256），
不含屏幕文本、截图、消息原文；不写仓库、不写别的插件数据根。
可选 stages 字段：仅当 issue(stages=...) 传入且清洗后非空时写入，形如
  "stages": {"capture": 12.3, "parse": 8.0}  （五段口径见 pc_plugin/latency.py:STAGES，毫秒；
  键不在五段内、NaN/Inf、非数值一律丢弃，值钳到 0..600000）。缺省/空/全非法时不写该字段，
旧行格式保持不变（汇总入口见 pc_plugin/latency.py:summarize）。

标识规则（用户给的形状）：action + umo 摘要 + 单调计数。
  operation_id = pcop_<action>_<trace12>_<seq>
  receipt_ref  = pcr_<action>_<trace12>_<seq>（同一稳定标识的两个不透明引用）
trace12 = sha256(umo + "|" + origin_key)[:12]；umo 拿不到时（群聊/缺字段）退化为
origin_key（TaskContext.key，身份/角色/受众摘要），绝不伪造 umo。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from pc_plugin import latency, paths
from pc_plugin.log import get_logger

log = get_logger(__name__)

RECEIPT_SUBDIR = "receipts"
COUNTER_NAME = "counter.json"
LEDGER_NAME = "receipts.jsonl"
MAX_OPAQUE = 512

_LOCK = threading.Lock()
_FALLBACK_SEQ = 0
_PERSIST_WARNED = False


def _safe_action(action: Any) -> str:
    """action → 只含 [A-Za-z0-9_.-] 的短 token（ID 里不出现空白/冒号/中文）。"""
    text = "".join(ch if (ch.isalnum() or ch in "_.-") else "_"
                   for ch in str(action or "").strip())
    return text[:48] or "unknown"


def _digest(value: Any) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def _fallback_seq() -> int:
    """持久化不可用时的进程内单调回退：纳秒时间戳，保证唯一且不倒退。"""
    global _FALLBACK_SEQ
    _FALLBACK_SEQ = max(_FALLBACK_SEQ + 1, time.time_ns())
    return _FALLBACK_SEQ


def _receipt_dir() -> Path:
    return paths.state_dir() / RECEIPT_SUBDIR


def _read_counter(counter: Path) -> int:
    try:
        data = json.loads(counter.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    try:
        return max(0, int(data.get("seq") or 0))
    except (TypeError, ValueError):
        return 0


def _write_counter(counter: Path, seq: int) -> None:
    tmp = counter.with_name(counter.name + ".tmp")
    tmp.write_text(json.dumps({"seq": seq}), encoding="utf-8")
    os.replace(tmp, counter)


def _next_seq() -> int:
    """取下一个单调序号：优先读改写 counter.json；失败则用进程内纳秒回退。"""
    try:
        directory = _receipt_dir()
        directory.mkdir(parents=True, exist_ok=True)
        counter = directory / COUNTER_NAME
        with _LOCK:
            seq = _read_counter(counter) + 1
            _write_counter(counter, seq)
        return seq
    except OSError:
        return _fallback_seq()


def _persist(record: Dict[str, Any]) -> None:
    """追加一行回执元数据；失败只记日志，绝不让工具回执失败。"""
    global _PERSIST_WARNED
    try:
        directory = _receipt_dir()
        directory.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with _LOCK:
            with (directory / LEDGER_NAME).open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.write(chr(10))
    except (OSError, TypeError, ValueError):
        if not _PERSIST_WARNED:
            _PERSIST_WARNED = True
            log.warning("[receipts] 回执持久化失败（本进程后续只告警一次）", exc_info=True)


def issue(*, action: Any, umo: Any = "", origin_key: Any = "", state: str = "succeeded",
          effect: str = "committed", ok: bool = True,
          error: Any = "", stages: Optional[Dict[str, float]] = None,
          ) -> Tuple[Optional[str], Optional[str]]:
    """为一次 native 回执生成 (operation_id, receipt_ref) 并落盘。

    effect=="none"（side_effect=none 的工具）返回 (None, None)——parse_result 明确要求
    side_effect=none 时 operation_id 为 None。其余 effect 一律返回两个非空不透明串；
    ok=False（工具拒绝/失败）同样返回——契约只按 side_effect 判，不按 result.ok 判。

    stages（可选，仅关键字）：五段耗时 {"capture": 12.3, ...}（毫秒）。清洗后非空才写进
    同一条记录的 stages 字段；缺省/空/全非法 → 不写该字段（旧行格式不变）。
    """
    if effect == "none":
        return None, None
    action_token = _safe_action(action)
    trace = _digest("%s|%s" % (str(umo or ""), str(origin_key or "")))[:12]
    seq = _next_seq()
    operation_id = ("pcop_%s_%s_%d" % (action_token, trace, seq))[:MAX_OPAQUE]
    receipt_ref = ("pcr_%s_%s_%d" % (action_token, trace, seq))[:MAX_OPAQUE]
    record: Dict[str, Any] = {
        "operation_id": operation_id,
        "receipt_ref": receipt_ref,
        "action": action_token,
        "state": str(state),
        "effect": str(effect),
        "ok": bool(ok),
        "error": str(error or "")[:120],
        "origin_key_sha256": _digest(origin_key),
        "umo_sha256": _digest(umo) if umo else None,
        "issued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    cleaned_stages = latency.sanitize_stages(stages)
    if cleaned_stages:
        record["stages"] = cleaned_stages
    _persist(record)
    return operation_id, receipt_ref


__all__ = ["RECEIPT_SUBDIR", "COUNTER_NAME", "LEDGER_NAME", "MAX_OPAQUE", "issue"]

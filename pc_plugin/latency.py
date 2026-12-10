"""五段延迟度量：StageTimer（进程内分段计时）+ summarize（回执分段耗时汇总）。

契约真源与口径：
- 分段：一次电脑操作工具调用拆成 capture（截屏/AX 快照）→ parse（解析成元素/坐标）
  → decide（选动作）→ act（真实注入键鼠）→ verify（动作后校验）五段，见 STAGES。
- 持久化：回执元数据落在 <data_root>/state/receipts/receipts.jsonl（口径见
  pc_plugin/receipts.py 模块头）。可选 stages 字段形如 {"capture": 12.3, ...}（毫秒），
  由 receipts.issue(stages=...) 清洗后写进同一条记录；旧行没有该字段 —— 汇总时直接跳过。
- 本模块纯标准库、零宿主依赖（不 import astrbot/better_life/cua/core/runtime/assembly），
  导入期零 IO；计时/汇总的任何异常都在模块内吞掉（度量不得影响工具回执与主链）。
- 单位统一毫秒（float）；StageTimer.finish() 与 summarize() 的输出统一保留 1 位小数。
"""

from __future__ import annotations

import contextvars
import json
import math
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from pc_plugin import paths

#: 五段耗时口径（元组顺序 = 总耗时链上的顺序，也是 finish() 的输出顺序）
STAGES = ("capture", "parse", "decide", "act", "verify")

#: 单段耗时上限（ms）：与回执落盘的清洗口径一致，超出按上限计（主链卡死也不写天文数字）。
MAX_STAGE_MS = 600000.0

#: 分位口径参数（最近邻，不插值）
_P50 = 0.5
_P95 = 0.95

RECEIPT_SUBDIR = "receipts"
LEDGER_NAME = "receipts.jsonl"


def _as_ms(value: Any) -> Optional[float]:
    """任意值 → 合法毫秒（有限 float、钳到 0..MAX_STAGE_MS）；不合法返回 None。绝不外抛。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return min(max(number, 0.0), MAX_STAGE_MS)


def sanitize_stages(stages: Any) -> Optional[Dict[str, float]]:
    """清洗外部传入的 stages：仅保留 STAGES 键、有限数值、钳到 0..600000 ms。

    非 dict / 无有效键 → None（调用方据此「不写字段」，保持旧行格式不变）。
    键序固定按 STAGES 输出（便于落盘 diff 与单测断言）；值保留 1 位小数。
    """
    if not isinstance(stages, dict):
        return None
    cleaned: Dict[str, float] = {}
    for stage in STAGES:
        if stage not in stages:
            continue
        value = _as_ms(stages.get(stage))
        if value is not None:
            cleaned[stage] = round(value, 1)
    return cleaned or None


class StageTimer:
    """五段单调计时器（毫秒）。线程安全、零副作用、任何异常都不外抛。

    用法：
        timer = StageTimer()
        ... 截屏/取 AX 快照 ...  timer.mark("capture")
        ... 解析元素/坐标 ...    timer.mark("parse")
        timer.record_ms("act", 12.3)   # 外部已测好的耗时直接喂
        timer.finish()                 # {"capture": 8.1, "parse": 2.4, "act": 12.3}

    mark(stage)：记录「上次 mark → 本次」的耗时（首次从构造时刻起算）；乱序/重复调用都允许，
    同一阶段以**最后一次**为准。未知阶段的 mark 只推进计时原点、不落盘。
    finish()：返回仅含已记录阶段、按 STAGES 顺序、毫秒保留 1 位小数的 dict（未记录的不出现）。
    clock 仅供单测注入假时钟，默认 time.perf_counter（单调，不受系统时间跳变影响）。
    """

    def __init__(self, clock: Optional[Callable[[], float]] = None) -> None:
        self._lock = threading.Lock()
        self._clock: Callable[[], float] = clock or time.perf_counter
        self._marks: Dict[str, float] = {}
        self._last: Optional[float] = None
        try:
            self._last = float(self._clock())
        except Exception:  # noqa: BLE001 - 时钟坏掉也不让「度量」把调用方拖垮
            self._last = None

    def mark(self, stage: Any) -> Optional[float]:
        """记一段耗时，返回毫秒（1 位小数）；未知阶段/时钟异常/坏值 → None。"""
        try:
            with self._lock:
                now = float(self._clock())
                last = self._last
                self._last = now
                if last is None or stage not in STAGES:
                    return None
                value = _as_ms((now - last) * 1000.0)
                if value is None:
                    return None
                self._marks[str(stage)] = value
                return round(value, 1)
        except Exception:  # noqa: BLE001 - 计时失败绝不影响主链
            return None

    def record_ms(self, stage: Any, ms: Any) -> Optional[float]:
        """直接记录一段已测好的耗时（ms），返回清洗后毫秒；未知阶段/坏值 → None。"""
        try:
            if stage not in STAGES:
                return None
            value = _as_ms(ms)
            if value is None:
                return None
            with self._lock:
                self._marks[str(stage)] = value
            return round(value, 1)
        except Exception:  # noqa: BLE001 - 度量失败绝不影响主链
            return None

    def finish(self) -> Dict[str, float]:
        """返回已记录阶段 → 毫秒（1 位小数，按 STAGES 顺序）；未记录的阶段不出现。"""
        try:
            with self._lock:
                marks = dict(self._marks)
            return {stage: round(marks[stage], 1) for stage in STAGES if stage in marks}
        except Exception:  # noqa: BLE001
            return {}

    def total_ms(self) -> float:
        """已记录阶段耗时之和（1 位小数）；无记录 → 0.0。"""
        try:
            with self._lock:
                total = sum(self._marks.values())
            return round(total, 1)
        except Exception:  # noqa: BLE001
            return 0.0


#: 当前调用链上的分段计时器（每个工具调用一个；contextvars 保证并发任务之间互不串扰）。
_CURRENT: "contextvars.ContextVar[Optional[StageTimer]]" = contextvars.ContextVar(
    "pc_companion_stage_timer", default=None)


def current() -> Optional[StageTimer]:
    """取当前调用链上的 StageTimer；没有（非 port 分发/单测/宿主直调）返回 None。绝不外抛。"""
    try:
        return _CURRENT.get()
    except Exception:  # noqa: BLE001 - 度量取不到就当没有
        return None


@contextmanager
def using(timer: Optional[StageTimer]):
    """with 体内把 timer 设为「当前」计时器；退出即还原（业务异常路径同样还原）。"""
    token = None
    try:
        token = _CURRENT.set(timer)
    except Exception:  # noqa: BLE001 - 设置失败也照常执行 with 体
        token = None
    try:
        yield timer
    finally:
        if token is not None:
            try:
                _CURRENT.reset(token)
            except Exception:  # noqa: BLE001 - 还原失败不影响调用方
                pass


def mark(stage: Any) -> Optional[float]:
    """给「当前」计时器打一个分段点；没有计时器/计时器异常 → None（调用方不必判空）。"""
    try:
        timer = _CURRENT.get()
        return None if timer is None else timer.mark(stage)
    except Exception:  # noqa: BLE001 - 度量绝不影响业务
        return None


def record_ms(stage: Any, ms: Any) -> Optional[float]:
    """给「当前」计时器直接记一段外部耗时；没有计时器/坏值 → None。绝不外抛。"""
    try:
        timer = _CURRENT.get()
        return None if timer is None else timer.record_ms(stage, ms)
    except Exception:  # noqa: BLE001
        return None


def _ledger_path(path: Any = None) -> Path:
    """回执文件路径：显式 path 优先，否则 <data_root>/state/receipts/receipts.jsonl。"""
    if path is not None:
        return Path(str(path))
    return paths.state_dir() / RECEIPT_SUBDIR / LEDGER_NAME


def _read_lines(ledger: Path, limit: int) -> List[str]:
    """读回执行（只取最近 limit 行；文件不存在/不可读 → []）。"""
    try:
        text = ledger.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return []
    lines = text.splitlines()
    return lines[-limit:] if limit > 0 else []


def _load_record(line: str) -> Optional[Dict[str, Any]]:
    """一行 → dict；坏 JSON / 非 dict（含 null/数组/空行）→ None（容错跳过）。"""
    try:
        data = json.loads(line)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _quantile_ms(values: List[float], q: float) -> float:
    """最近邻分位：排序后取下标 int((n-1)*q + 0.5)（half-up 取整），再 clamp 到 [0, n-1]。

    不插值、不引第三方库；n=4,q=0.5 时取第 3 个值（并列取上邻），n=6,q=0.95 时取最大值。
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    index = int((len(ordered) - 1) * q + 0.5)
    index = max(0, min(index, len(ordered) - 1))
    return round(ordered[index], 1)


def summarize(action: Optional[str] = None, *, path: Any = None,
              limit: int = 2000) -> Dict[str, Any]:
    """按 (action, stage) 汇总回执里的五段耗时。

    读 <data_root>/state/receipts/receipts.jsonl（可用 path 覆盖），只看**最近** limit 行；
    坏行/坏字段/旧格式（无 stages 字段）直接跳过，不报错。
    action 过滤按回执里的 action token（receipts._safe_action 清洗后的短 token，如 "pc_click"）；
    total_receipts_with_stages = 参与统计的回执条数（过滤后）。

    返回 {"total_receipts_with_stages": N,
          "actions": {action: {stage: {"count", "p50_ms", "p95_ms", "max_ms", "mean_ms"}}}}
    分位口径：最近邻分位（见 _quantile_ms），毫秒保留 1 位小数。
    文件不存在/不可读 → 空结构而不是报错；任何异常返回已收集部分。
    """
    result: Dict[str, Any] = {"total_receipts_with_stages": 0, "actions": {}}
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 2000
    if cap <= 0:
        return result
    try:
        wanted = None if action is None else str(action)
    except Exception:  # noqa: BLE001 - 过滤器坏掉按「不过滤」处理
        wanted = None
    buckets: Dict[str, Dict[str, List[float]]] = {}
    total = 0
    try:
        for line in _read_lines(_ledger_path(path), cap):
            record = _load_record(line)
            if not record:
                continue
            token = record.get("action")
            if not isinstance(token, str) or not token:
                continue
            if wanted is not None and token != wanted:
                continue
            stages = sanitize_stages(record.get("stages"))
            if not stages:
                continue
            total += 1
            per_action = buckets.setdefault(token, {})
            for stage, value in stages.items():
                per_action.setdefault(stage, []).append(value)
        actions: Dict[str, Dict[str, Dict[str, float]]] = {}
        for token in sorted(buckets):
            stages_out: Dict[str, Dict[str, float]] = {}
            for stage in STAGES:
                values = buckets[token].get(stage)
                if not values:
                    continue
                stages_out[stage] = {
                    "count": len(values),
                    "p50_ms": _quantile_ms(values, _P50),
                    "p95_ms": _quantile_ms(values, _P95),
                    "max_ms": round(max(values), 1),
                    "mean_ms": round(sum(values) / len(values), 1),
                }
            actions[token] = stages_out
        result["total_receipts_with_stages"] = total
        result["actions"] = actions
    except Exception:  # noqa: BLE001 - 汇总失败只回已收集部分，绝不外抛
        return result
    return result


__all__ = ["STAGES", "MAX_STAGE_MS", "RECEIPT_SUBDIR", "LEDGER_NAME",
           "StageTimer", "sanitize_stages", "summarize",
           "current", "using", "mark", "record_ms"]

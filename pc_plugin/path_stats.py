"""32a：电脑操作经验沉淀 —— 路径统计与排序地基（纯 stdlib）。

闭环位置：一次 episode（一个目标的一次执行）结束 → 本模块把「同 key 同路径」的成功/失败/成本
聚合成一份 meta 字典 → pc_plugin/flow_kb.py 把它写成 pc_ops 卡正文末尾的 `## meta <json>` 一行
（同 key 覆盖、rev+1，不新增行）→ 读侧用 Laplace 成功率 / 成本代理 / UCB / 时间衰减给候选路径
打分 → 取「首选」渲染成 ≤100 字的一行提示；无高置信经验时返回空串（零新增注入）。

硬约束（违反即失败）：
· 纯标准库：禁止 import astrbot / better_life / assembly / runtime / core.*。
· 不新增配置键、不新增 LLM 工具：阈值与权重全部是模块常量（与 flow_kb.MILESTONE_EVERY 同风格）。
· 失败永久记账：n_fail 只增不减，时间衰减只作用于打分时的「有效计数」，不改原始计数；
  一次失败绝不清零 n_ok（5 胜 1 负后 p=(5+1)/(6+2)=0.667 > 0.5，见 tests/test_path_stats.py）。
· 反锁定：样本不足（episodes<3 或该路径 n_ok+n_fail<3）不产出 best_path；每 5 次同 key 运行
  强制探索一次「次优路径」，且只有显式标记为幂等/只读的 flow（meta.safe_explore 且该路径
  safe=True）才允许被强制探索；不可逆/高副作用 flow 永不强制探索。
"""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any, Callable, Mapping

# ---- 常量（全部是代码常量，不进配置 schema）---------------------------------
SCHEMA_V = 1
META_TAG = "## meta "  # pc_ops 卡正文里的机器可读行前缀（一行一个 JSON）
HINT_MAX = 100  # 首选提示单行上限（字）

MIN_SAMPLES = 3  # 反锁定：总 episode 数 / 单路径样本数不足 3 → 不产出首选
P_MIN = 0.6  # 置信阈值：Laplace 成功率低于它不注入
STALE_S = 30 * 86400  # 末次使用超过 30 天 → 视为过期，不注入
HALF_LIFE_S = 30 * 86400  # 时间衰减半衰期：30 天前的样本权重减半
EXPLORE_EVERY = 5  # 每 5 次同 key 运行强制探索一次
UCB_C = 0.2  # UCB 探索项系数（只用于排序，不做绝对断言）
EPS = 0.05  # 成本代理下限，避免除零
DEFAULT_COST = 3.0  # 无成本样本时的中性先验（只影响排序，不写入统计）

#: 成本代理权重（CU，cost unit）：一次工具往返 = 1 单位对齐。
#: 权重是拍的（未真机校准，见报告「必须真机才能证」），只用于 argmin/argmax 排序。
WEIGHTS: dict[str, float] = {
    "tools": 1.0,    # 工具往返轮数（token 主项：每轮都是一次完整上下文重算）
    "ax": 1.0,       # AX 控件树读取次数（pc_screen(action=elements)，≈400token/次量级）
    "look": 8.0,     # 截图视觉读取次数（图 + 后续推理，保守占位 8×）
    "retries": 2.0,  # 重试次数（纯浪费，权重高于正常步）
    "human": 20.0,   # 用户纠正次数（≈重来一遍对话，最高成本）
    "ms": 0.5,       # 墙钟秒（系数 0.5；冷启动噪声大，只做次级权重）
}
SIGNALS: tuple[str, ...] = tuple(WEIGHTS)


# ---- 基础清洗 ---------------------------------------------------------------
def _now(value: Any = None) -> int:
    """秒级时间戳；非法值退回当前时间。"""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return int(time.time())


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def _float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return float(default)
    return num if math.isfinite(num) else float(default)


def _text(value: Any, limit: int = 80) -> str:
    """压空白 + 截断（meta 行必须单行、可 JSON 序列化）。"""
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


# ---- meta 模型 --------------------------------------------------------------
def empty_meta(goal: str = "", now: Any = None) -> dict[str, Any]:
    """空 meta（schema v1）：一个 goal 一张卡，卡内多条候选路径。"""
    stamp = _now(now)
    return {"v": SCHEMA_V, "goal": _text(goal, 40), "episodes": 0, "explore_i": 0,
            "detours": 0, "updated_ts": stamp, "n_ok": 0, "n_fail": 0, "sum_cost": 0.0,
            "last_ts": 0, "fail_ts": 0, "best_path": "", "safe_explore": False,
            "fp": {}, "paths": []}


def _new_path(path_id: str, kind: str = "macro", ref: str = "") -> dict[str, Any]:
    return {"id": _text(path_id, 40), "kind": _text(kind, 8) or "ax", "ref": _text(ref, 80),
            "n_ok": 0, "n_fail": 0, "cost_n": 0, "sum_cost": 0.0, "last_ts": 0,
            "fail_ts": 0, "fail_streak": 0, "ok_streak": 0, "last_fail_code": "",
            "safe": False}


def _normalize_path(row: Mapping[str, Any]) -> dict[str, Any] | None:
    path_id = _text(row.get("id"), 40)
    if not path_id:
        return None
    path = _new_path(path_id, _text(row.get("kind"), 8) or "ax", _text(row.get("ref"), 80))
    path["n_ok"] = max(0, _int(row.get("n_ok")))
    path["n_fail"] = max(0, _int(row.get("n_fail")))
    path["cost_n"] = max(0, _int(row.get("cost_n")))
    path["sum_cost"] = max(0.0, _float(row.get("sum_cost")))
    path["last_ts"] = max(0, _int(row.get("last_ts")))
    path["fail_ts"] = max(0, _int(row.get("fail_ts")))
    path["fail_streak"] = max(0, _int(row.get("fail_streak")))
    path["ok_streak"] = max(0, _int(row.get("ok_streak")))
    path["last_fail_code"] = _text(row.get("last_fail_code"), 32)
    path["safe"] = bool(row.get("safe"))
    return path


def _normalize_fp(raw: Any) -> dict[str, Any]:
    """指纹 dict 规范化（32b）：只保留 JSON 标量，拿不到的项保留 None（不臆造值）。"""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key, value in list(raw.items())[:16]:
        name = _text(key, 24)
        if not name:
            continue
        if value is None:
            out[name] = None
        elif isinstance(value, bool) or isinstance(value, int):
            out[name] = value
        elif isinstance(value, float):
            out[name] = round(value, 4) if math.isfinite(value) else None
        else:
            out[name] = _text(value, 60)
    return out


def _aggregate(meta: dict[str, Any]) -> dict[str, Any]:
    """按候选路径行重算 goal 级汇总（n_ok/n_fail/sum_cost/last_ts/fail_ts）。"""
    paths = list(meta.get("paths") or [])
    meta["n_ok"] = sum(int(p.get("n_ok") or 0) for p in paths)
    meta["n_fail"] = sum(int(p.get("n_fail") or 0) for p in paths)
    meta["sum_cost"] = round(sum(float(p.get("sum_cost") or 0.0) for p in paths), 3)
    last = [int(p.get("last_ts") or 0) for p in paths if int(p.get("last_ts") or 0) > 0]
    fail = [int(p.get("fail_ts") or 0) for p in paths if int(p.get("fail_ts") or 0) > 0]
    meta["last_ts"] = max(last) if last else 0
    meta["fail_ts"] = max(fail) if fail else 0
    return meta


def parse_meta(raw: Any) -> dict[str, Any] | None:
    """JSON 串 / dict → 规范化 meta；空、坏 JSON、非 dict 一律 None（绝不抛异常）。"""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            raw = json.loads(text)
        except ValueError:
            return None
    if not isinstance(raw, Mapping):
        return None
    meta = empty_meta(_text(raw.get("goal"), 40), _now(raw.get("updated_ts")))
    meta["v"] = _int(raw.get("v"), SCHEMA_V)
    meta["episodes"] = max(0, _int(raw.get("episodes")))
    meta["explore_i"] = max(0, _int(raw.get("explore_i")))
    meta["detours"] = max(0, _int(raw.get("detours")))
    meta["safe_explore"] = bool(raw.get("safe_explore"))
    meta["best_path"] = _text(raw.get("best_path"), 40)
    meta["fp"] = _normalize_fp(raw.get("fp"))
    paths: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw.get("paths") or []:
        if not isinstance(row, Mapping):
            continue
        path = _normalize_path(row)
        if path is not None and path["id"] not in seen:
            seen.add(path["id"])
            paths.append(path)
    meta["paths"] = paths
    return _aggregate(meta)


def dump_meta(meta: Any) -> str:
    """meta → 单行 JSON（紧凑分隔符；坏输入退回空 meta 的 JSON）。"""
    data = parse_meta(meta) or empty_meta()
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def render_meta_line(meta: Any) -> str:
    """meta → `## meta <json>` 一行（存 pc_ops 卡正文末尾）。"""
    return META_TAG + dump_meta(meta)


def parse_meta_line(line: Any) -> dict[str, Any] | None:
    """一行 `## meta <json>` → meta；不是 meta 行或 JSON 坏了 → None。"""
    text = str(line or "").strip()
    if not text.startswith(META_TAG):
        return None
    return parse_meta(text[len(META_TAG):])


def extract_meta(body: Any) -> dict[str, Any] | None:
    """从卡正文里找 meta 行（找不到/坏了 → None，绝不抛异常）。"""
    for line in str(body or "").splitlines():
        if line.strip().startswith(META_TAG):
            return parse_meta_line(line)
    return None


def strip_meta(body: Any) -> str:
    """去掉 meta 行后的正文（给模型看的视图用：机器统计不占提示 token）。"""
    return "\n".join(line for line in str(body or "").splitlines()
                       if not line.strip().startswith(META_TAG))


# ---- 统计原语 ---------------------------------------------------------------
def samples(path: Mapping[str, Any]) -> int:
    """该路径的原始样本数（n_ok+n_fail，未经衰减）。"""
    return max(0, _int(path.get("n_ok"))) + max(0, _int(path.get("n_fail")))


def laplace(n_ok: Any, n_fail: Any) -> float:
    """Laplace 校正成功率 p=(n_ok+1)/(n_ok+n_fail+2)；1 次成功 p=0.67 而非 1.0。"""
    ok = max(0.0, _float(n_ok))
    fail = max(0.0, _float(n_fail))
    return (ok + 1.0) / (ok + fail + 2.0)


def decay_factor(ts: Any, now: Any = None) -> float:
    """时间衰减因子 0.5^(age/半衰期)；ts 未知（<=0）时按 1.0（不过期）。"""
    stamp = _int(ts)
    if stamp <= 0:
        return 1.0
    age = max(0.0, float(_now(now) - stamp))
    return 0.5 ** (age / float(HALF_LIFE_S))


def effective_counts(path: Mapping[str, Any], now: Any = None) -> tuple[float, float]:
    """打分用有效计数 = 原始计数 × 时间衰减（原始 n_ok/n_fail 永不改写）。"""
    factor = decay_factor(path.get("last_ts"), now)
    return (max(0, _int(path.get("n_ok"))) * factor,
            max(0, _int(path.get("n_fail"))) * factor)


def p_effective(path: Mapping[str, Any], now: Any = None) -> float:
    ok, fail = effective_counts(path, now)
    return laplace(ok, fail)


def path_cost(path: Mapping[str, Any]) -> float:
    """成本代理：sum_cost / cost_n（没有成本样本 → DEFAULT_COST 中性先验）。"""
    count = max(0, _int(path.get("cost_n")))
    if count <= 0:
        return DEFAULT_COST
    return max(0.0, _float(path.get("sum_cost"))) / count


def exploitation(path: Mapping[str, Any], now: Any = None) -> float:
    """利用项：p / max(成本代理, eps)，越大越好。"""
    return p_effective(path, now) / max(path_cost(path), EPS)


def ucb_bonus(path: Mapping[str, Any], episodes: Any, ucb_c: float = UCB_C) -> float:
    """UCB1 式探索奖励：C*sqrt(ln(N+1)/(n+1))，n 小的路径获得探索机会。"""
    total = max(0, _int(episodes))
    n = samples(path)
    return float(ucb_c) * math.sqrt(math.log(total + 1.0) / (n + 1.0))


def score(path: Mapping[str, Any], meta: Any, now: Any = None,
          ucb_c: float = UCB_C) -> float:
    """单路径综合分 = 利用项 p/cost + UCB 探索项（越大越好）。"""
    data = parse_meta(meta) or empty_meta(now=now)
    return exploitation(path, now) + ucb_bonus(path, data.get("episodes"), ucb_c)


def rank_paths(meta: Any, now: Any = None, ucb_c: float = UCB_C) -> list[dict[str, Any]]:
    """候选路径按综合分降序（同分时样本多者优先、再按 id 稳定排序）。"""
    data = parse_meta(meta)
    if data is None:
        return []
    ranked = sorted(data["paths"],
                    key=lambda p: (-score(p, data, now, ucb_c), -samples(p), p["id"]))
    return [dict(path) for path in ranked]


def _fresh(path: Mapping[str, Any], now: Any = None) -> bool:
    stamp = _int(path.get("last_ts"))
    return stamp <= 0 or (_now(now) - stamp) <= STALE_S


def best_path(meta: Any, now: Any = None, ucb_c: float = UCB_C) -> dict[str, Any] | None:
    """反锁定后的首选路径；无高置信经验 → None。

    条件：goal 总 episode >= MIN_SAMPLES；该路径样本 >= MIN_SAMPLES；未过期（<=30 天）；
    Laplace 成功率 >= P_MIN。样本不足时**不猜**（返回 None，调用方零注入）。
    """
    data = parse_meta(meta)
    if data is None or int(data.get("episodes") or 0) < MIN_SAMPLES:
        return None
    candidates = [path for path in data["paths"]
                  if samples(path) >= MIN_SAMPLES and _fresh(path, now)]
    if not candidates:
        return None
    ranked = sorted(candidates,
                    key=lambda p: (-score(p, data, now, ucb_c), -samples(p), p["id"]))
    best = ranked[0]
    p_value = p_effective(best, now)
    if p_value < P_MIN:
        return None
    return {"id": best["id"], "kind": best["kind"], "ref": best["ref"],
            "p": round(p_value, 4), "cost": round(path_cost(best), 3),
            "cost_known": int(best.get("cost_n") or 0) > 0,
            "score": round(score(best, data, now, ucb_c), 4),
            "n_ok": int(best["n_ok"]), "n_fail": int(best["n_fail"]),
            "samples": samples(best), "last_ts": int(best.get("last_ts") or 0)}


def should_explore(meta: Any, *, safe_explore: Any = None) -> bool:
    """本次是否该强制探索：每 EXPLORE_EVERY 次触发一次，且只对幂等/只读 flow。"""
    data = parse_meta(meta)
    if data is None:
        return False
    gate = bool(data.get("safe_explore")) if safe_explore is None else bool(safe_explore)
    if not gate:
        return False
    episodes = int(data.get("episodes") or 0)
    if episodes <= 0 or episodes % EXPLORE_EVERY != 0:
        return False
    return int(data.get("explore_i") or 0) < episodes // EXPLORE_EVERY


def choose_path(meta: Any, *, now: Any = None, safe_explore: Any = None) -> dict[str, Any]:
    """选本次执行路径：默认选最优；到第 5/10/15… 次且 goal 幂等/只读时改试次优路径。

    返回 {"path": 路径行|None, "explored": bool, "meta": 新 meta, "reason": str}；
    只有真正探索时新 meta 的 explore_i+1（调用方负责落库）。不安全路径永不被强制探索。
    """
    data = parse_meta(meta) or empty_meta(now=now)
    ranked = rank_paths(data, now=now)
    choice: dict[str, Any] = {"path": ranked[0] if ranked else None, "explored": False,
                              "meta": data,
                              "reason": "exploit" if ranked else "no_path"}
    gate = bool(data.get("safe_explore")) if safe_explore is None else bool(safe_explore)
    if not ranked or not gate or not should_explore(data, safe_explore=gate):
        return choice
    tried = [path for path in ranked if samples(path) > 0]
    alternate = tried[1] if len(tried) >= 2 else None
    if alternate is None or not bool(alternate.get("safe")):
        return choice  # 没有安全的次优路径 → 不探索（高副作用路径永不强制探索）
    out = dict(data)
    out["explore_i"] = int(data.get("explore_i") or 0) + 1
    choice.update({"path": alternate, "explored": True, "meta": out, "reason": "explore"})
    return choice


def record(meta: Any, *, path_id: str, ok: bool, kind: str = "macro", ref: str = "",
           cost: Any = None, ts: Any = None, fail_code: str = "", safe: Any = None,
           detour: bool = False, goal: str = "", fp: Any = None) -> dict[str, Any]:
    """一次 episode 结果 → 新 meta（纯函数：不改入参，返回深拷贝后的新 dict）。

    成功只加 n_ok；失败只加 n_fail（**永不清零 n_ok**）；成本只在实际拿到时累加
    （拿不到就不写，不臆造 0）。时间衰减只在打分时应用，原始计数永久保留。
    """
    stamp = _now(ts)
    base = parse_meta(meta) or empty_meta(goal=goal, now=stamp)
    if goal:
        base["goal"] = _text(goal, 40)
    pid = _text(path_id, 40) or "macro"
    paths = [dict(path) for path in base["paths"]]
    path = next((row for row in paths if row["id"] == pid), None)
    if path is None:
        path = _new_path(pid, kind, ref)
        paths.append(path)
    if kind:
        path["kind"] = _text(kind, 8) or path["kind"]
    if ref:
        path["ref"] = _text(ref, 80)
    if ok:
        path["n_ok"] = int(path["n_ok"]) + 1
        path["ok_streak"] = int(path["ok_streak"]) + 1
        path["fail_streak"] = 0
    else:
        path["n_fail"] = int(path["n_fail"]) + 1
        path["fail_streak"] = int(path["fail_streak"]) + 1
        path["ok_streak"] = 0
        path["fail_ts"] = stamp
        path["last_fail_code"] = _text(fail_code, 32)
    if cost is not None:
        value = _float(cost, default=-1.0)
        if value >= 0.0:
            path["cost_n"] = int(path["cost_n"]) + 1
            path["sum_cost"] = round(float(path["sum_cost"]) + value, 3)
    path["last_ts"] = stamp
    if safe is not None:
        path["safe"] = bool(safe)
    if ok and isinstance(fp, Mapping):
        base["fp"] = _normalize_fp(fp)  # 32b：成功时记住本次回放指纹（失败不覆盖旧指纹）
    if detour:
        base["detours"] = int(base.get("detours") or 0) + 1
    base["episodes"] = int(base.get("episodes") or 0) + 1
    base["updated_ts"] = stamp
    base["paths"] = paths
    _aggregate(base)
    chosen = best_path(base, now=stamp)
    base["best_path"] = chosen["id"] if chosen else ""
    return base


# ---- 一行首选提示（≤100 字；无高置信经验 → ""）------------------------------
def _goal_label(meta: Mapping[str, Any] | None, key: Any = "") -> str:
    goal = _text((meta or {}).get("goal"), 40)
    if goal:
        return goal
    tail = str(key or "")
    for prefix in ("pc_flow:",):
        if tail.startswith(prefix):
            tail = tail[len(prefix):]
    return _text(tail, 40) or "该流程"


def format_best_path_hint(key: Any, *, meta: Any = None, now: Any = None,
                          loader: Callable[[str], Any] | None = None) -> str:
    """按稳定 key 产出 ≤100 字单行首选提示；样本不足/成功率低/过期 → ""。

    纯函数：不写任何状态。meta 未给时用 loader（默认延迟导入 pc_plugin.flow_kb.read_meta，
    避免 path_stats ↔ flow_kb 循环导入）；loader 异常/返回 None 一律当无经验。
    """
    data = parse_meta(meta) if meta is not None else None
    if data is None:
        load = loader or _load_meta_from_flow_kb
        try:
            data = parse_meta(load(str(key or "")))
        except Exception:  # noqa: BLE001 - 读失败 = 无经验（零注入）
            data = None
    best = best_path(data, now=now)
    if best is None:
        return ""
    goal = _goal_label(data, key)
    if best["kind"] == "macro" and best.get("ref"):
        text = "【首选】%s→宏回放 %s（成功%d，成本%.1f；别读屏）" % (
            goal, best["ref"], best["n_ok"], best["cost"])
    elif best.get("ref"):
        text = "【首选】%s→%s:%s（成功%d，成本%.1f）" % (
            goal, best["kind"], best["ref"], best["n_ok"], best["cost"])
    else:
        text = "【首选】%s→%s（成功%d，成本%.1f）" % (
            goal, best["kind"], best["n_ok"], best["cost"])
    return re.sub(r"\s+", " ", text).strip()[:HINT_MAX]


def _load_meta_from_flow_kb(key: str) -> dict[str, Any] | None:
    """默认 loader：延迟导入 flow_kb（导入期不反向依赖，避免循环）。"""
    try:
        from . import flow_kb  # noqa: PLC0415
        return flow_kb.read_meta(key)
    except Exception:  # noqa: BLE001 - drill/未装配环境 = 无经验
        return None


# ---- 成本代理采集器（可注入，不硬耦合宿主模块）-------------------------------
def cost_units(signals: Mapping[str, Any]) -> float | None:
    """信号 dict → CU 标量；一个可用分量都没有 → None（不臆造 0）。"""
    if not isinstance(signals, Mapping):
        return None
    total = 0.0
    known = False
    for name, weight in WEIGHTS.items():
        value = signals.get(name)
        if value is None:
            continue
        number = _float(value, default=float("nan"))
        if not math.isfinite(number):
            continue
        total += float(weight) * (number / 1000.0 if name == "ms" else number)
        known = True
    return round(total, 3) if known else None


def cost_coverage(signals: Mapping[str, Any]) -> float:
    """已采集到的权重占比（0~1）；报告里用来区分「离线可证」与「真机埋点才能拿」。"""
    if not isinstance(signals, Mapping):
        return 0.0
    total = sum(abs(float(w)) for w in WEIGHTS.values())
    known_weight = sum(abs(float(w)) for name, w in WEIGHTS.items()
                       if signals.get(name) is not None)
    return round(known_weight / total, 3) if total else 0.0


class CostCollector:
    """可注入的 episode 成本采集器。

    调用方（capability_hint 的 episode 钩子 / flow_run 回包 / 未来真机埋点）逐事件上报：
        c = CostCollector(); c.note_tool(); c.note_ax(); c.note_look(); c.note_retry()
        c.note_human(); c.stop()  # 结束，ms 由注入的 clock 算
        signals = c.snapshot()   # {"tools":1,"ax":2,...,"ms":1234.5,"cost":...}
    没有发生的量是 0（确实没有），无法观测的量保持 None（不臆造）。
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self.clock = clock or time.time
        self._started = float(self.clock())
        self._values: dict[str, Any] = {"tools": 0, "ax": 0, "look": 0, "retries": 0,
                                        "human": 0, "ms": None}

    def _bump(self, name: str, count: int = 1) -> "CostCollector":
        self._values[name] = int(self._values.get(name) or 0) + max(0, int(count))
        return self

    def note_tool(self, count: int = 1) -> "CostCollector":
        return self._bump("tools", count)

    def note_ax(self, count: int = 1) -> "CostCollector":
        """一次 AX 控件树读取（pc_screen(action=elements)）。"""
        return self._bump("ax", count)

    def note_look(self, count: int = 1) -> "CostCollector":
        """一次截图视觉读取（pc_screen(action=look)）。"""
        return self._bump("look", count)

    def note_retry(self, count: int = 1) -> "CostCollector":
        return self._bump("retries", count)

    def note_human(self, count: int = 1) -> "CostCollector":
        """一次用户纠正（人工介入 = 最高成本）。"""
        return self._bump("human", count)

    def stop(self) -> "CostCollector":
        """episode 结束：按注入时钟结算墙钟 ms。"""
        self._values["ms"] = round(max(0.0, float(self.clock()) - self._started) * 1000.0, 1)
        return self

    def snapshot(self) -> dict[str, Any]:
        """当前信号（含 CU）；未知分量是 None，不臆造。"""
        data = dict(self._values)
        data["cost"] = cost_units(data)
        return data

    @classmethod
    def from_signals(cls, signals: Mapping[str, Any],
                     *, clock: Callable[[], float] | None = None) -> "CostCollector":
        """外部已算好的计数 → 采集器（capability_hint 等已有节流器时用）。"""
        obj = cls(clock=clock)
        for name in SIGNALS:
            if name in signals:
                obj._values[name] = signals.get(name)
        return obj


def collector_from_flow_run(result: Mapping[str, Any] | None,
                            *, clock: Callable[[], float] | None = None) -> CostCollector:
    """宏回放回包 → 采集器：1 次工具调用、0 次读屏；human/重试无法观测 → None/0。

    flow_run 是「一次工具调用 + 原生注入 + 变化等待」，不读控件树、不截图，因此 ax/look
    确定是 0；墙钟用回包的 ms；用户纠正它看不到 ⇒ human 保持 None（不作 0 处理）。
    """
    data = result if isinstance(result, Mapping) else {}
    collector = CostCollector(clock=clock)
    collector._values.update({"tools": 1, "ax": 0, "look": 0, "retries": 0, "human": None,
                              "ms": round(max(0.0, _float(data.get("ms"))), 1)})
    collector._started = 0.0  # 已由回包结算，stop() 不再覆盖
    return collector


__all__ = [
    "CostCollector", "DEFAULT_COST", "EPS", "EXPLORE_EVERY", "HALF_LIFE_S", "HINT_MAX",
    "MIN_SAMPLES", "META_TAG", "P_MIN", "SCHEMA_V", "SIGNALS", "STALE_S", "UCB_C", "WEIGHTS",
    "best_path", "choose_path", "collector_from_flow_run", "cost_coverage", "cost_units",
    "decay_factor", "dump_meta", "effective_counts", "empty_meta", "exploitation",
    "extract_meta", "format_best_path_hint", "laplace", "p_effective", "parse_meta",
    "parse_meta_line", "path_cost", "rank_paths", "record", "render_meta_line", "samples",
    "score", "should_explore", "strip_meta", "ucb_bonus",
]

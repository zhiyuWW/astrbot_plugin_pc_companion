"""电脑操作流程经验库（pc_ops）：独立知识库，绝不写进视频知识库。

本模块只保留本地操作经验通道：独立 sqlite <插件数据根>/pc_ops.db（pc_plugin/ops_store.py，
纯 stdlib，表结构与旧 CUA 知识库本地索引兼容）。宿主 AstrBot 知识库文档支路已随 CUA 知识库子系统一并删除 —— 不再有宿主文档同步。
· 稳定 key（pc_flow:<App>）→ 稳定 card_id（crc32 定址，1_000_000 起）：
  同 key 永远覆盖同一行 ⇒ 更新 = 重写正文 + rev+1，不新增条目。
· 读（recall/get）：只从 pc_ops 库取，命中不到用内置默认流程兜底；写（record_*）重写正文。
· 任何存储异常只 warning（fail-open）：流程经验挂了不影响注入与 pc_* 工具。

R14 边界：不改人格、不外发消息、不读其他插件数据。宿主写回丢后台任务：llm_request 钩子
只有 0.2s 预算，等不了 embedding 网络调用；本地 SQLite 同步写保证「一定落库」。

R18（混合分层·事件驱动）：事实层由插件自动记（工具结果/控件名/ok），语义层由用户在低频
节点用 pc_flow:note 补一句，合并权在本插件。本地 pc_ops.db 每次观测照写；事件标签
first_ok/fail/correct/milestone/count_only 仍在返回 dict 里（供调用方与日志使用，已无宿主
文档可重写）。界面判别式 states 的 seen 只由工具结果里的元素名自动提取（不编造语义），
mean 来自 note；note 里引号内控件名必须在最近一次控件树里出现过，否则整句不落库。

2026-11-23 round9：add_note 单条上限 60→120 字（NOTE_MAX）——60 字会把坐标契约这类语义
砍成半句，库里留下「…clicl」这种坏知识；mean 仍 ≤40（判别句）。

2026-11-23 round11（多命名流程·零迁移）：旧 key `pc_flow:<App>` 原地升级为「应用级索引
条目」（保留已学到的通用步骤，正文多一行 `细分流程：<名称>｜<名称>` 只放名称，禁止内置
流程名关键词表——名字只来自库里已落库的条目）；细分流程
用 `pc_flow:<App>/<flow>` 稳定 key，按需新建、互不覆盖，可分别 rev/ok/fail 迭代。读路径
`match_flow` 只认库里已存在的细分流程名（禁止内置意图关键词表）；命中细分流程时 recall
追加应用级索引条目（≤2 行）。`open_flow` 只读按名直开（pc_flow:open 的落点）。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import zlib
from pathlib import Path
from typing import Any

try:  # 宿主内是包内导入（真实运行路径）；离机 drill 按文件路径加载时这里失败，由 bind() 注入假件
    from .ops_store import OpsStore, card_id as _ops_card_id
except Exception:  # noqa: BLE001 - drill 环境没有包上下文，只为让模块可离线加载
    OpsStore = None  # type: ignore[assignment]
    _ops_card_id = None  # type: ignore[assignment]

try:  # 32a：路径统计/首选提示（纯 stdlib，见 path_stats.py）
    from . import path_stats as _stats
except Exception:  # noqa: BLE001 - dril 环境没有包上下文时退化为「无统计」，不影响读写
    _stats = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DB_NAME = "pc_ops.db"  # 本地操作经验库（插件数据根下）
KIND = "pc_flow"  # 台账 kind/state 标记（state 不是 dropped，检索就看得到）
STATE = "pc_ops"
TOPIC = "电脑操作流程"
HOST_UP = "pc_ops"  # 占位的 up 字段（PC 流程没有 UP 主）
KEY_PREFIX = "pc_flow:"
CARD_BASE = 1_000_000  # 独立 id 空间（视频看片笔记从 1e9 起，互不相交）
MAX_EVIDENCE = 6
MAX_STEPS = 6
MAX_NOTES = 6  # 语义层：note 只保最近 6 条（每条带 rev/时间）
NOTE_MAX = 120  # round9：note 单条上限 60→120（坐标契约这类语义一句就要 100+ 字，截断=坏知识）
FLOW_NAME_MAX = 12  # round11：细分流程名 ≤12 字（pc_flow:<App>/<flow>，同名覆盖、不同名分开迭代）
MAX_INDEX_NAMES = 8  # 应用级索引条目里的名称清单上限（只名称、不含正文，省 token）
MAX_STATES = 4  # 界面判别式：只保最近 4 条（seen 自动提取 + mean 来自 note）
MAX_BANS = 4  # 「禁行」行：步骤级失败且从未走通的动作（复用正文行，不新建表/不改 schema）
MAX_CONTROLS = 60  # 最近一次控件树里的控件名（note 校验 + 界面判别式用）
MILESTONE_EVERY = 5  # 成功计数达到 5 的整数倍时触发一次宿主文档重写
#: 经验相关性标记（蒸馏写侧 / 召回读侧共用）：on_task=正路；off_target=无效路（只作反例）
RELEVANCE_ON = "on_task"
RELEVANCE_OFF = "off_target"
RELEVANCE_MAX = 40  # relevance_reason 上限（字）
#: 相关性扩展键（写进卡正文末尾的 meta 行；path_stats 归一化会丢未知键，读写时单独补齐）
_RELEVANCE_KEYS = ("relevance", "relevance_reason", "step_relevance")

#: P3-1 卡片来源：demo=内置/演示种子；self=自学习；correction=用户纠正过。
#: source 只作排序的确定性 tiebreaker（demo > correction > self），**绝不据此跳过安全校验**。
SOURCE_DEMO = "demo"
SOURCE_SELF = "self"
SOURCE_CORRECTION = "correction"
SOURCE_DEFAULT = SOURCE_SELF
SOURCE_RANK: dict[str, int] = {SOURCE_DEMO: 0, SOURCE_CORRECTION: 1, SOURCE_SELF: 2}
#: 卡片级计数键（meta 扩展键；老卡缺失按 0 读，向后兼容）
COUNT_KEYS = ("hits", "successes", "failures")
#: EXP#1 tail：坏卡片软退役（纯确定性阈值；只影响读侧召回/排序，数据保留、可被后续成功数据恢复）
RETIRED = "retired"  # meta 扩展键：True=软退役（不参与召回/排序，仍可 get/open 到原卡）
RETIRE_MIN_HITS = 3  # 样本足够：命中 < 3 次不判退役（避免小样本误杀）
RETIRE_SUCCESS_RATE = 0.5  # 成功率 < 0.5 才退役（hits>=3 且 successes/hits < 0.5）
#: 扩展 meta 键（path_stats 归一化会丢未知键，读/写路径按这份清单补齐）
_EXT_META_KEYS = _RELEVANCE_KEYS + ("source", "hits", "successes", "failures",
                                    "fail_streak", "last_event", RETIRED)
#: P3-2：待重绑标记（步骤行后缀，人可读；不改老行格式，老读者忽略即可）
PENDING_MARK = "｜待重绑"
#: P3-3：step 级检索阈值与「连续失败降权」常量（模块常量，不进 cfg/schema）
STEP_QUERY_MAX = 12  # 查询最多取 12 个 term（中文二元组 + 英文词）
STEP_MATCH_MIN = 0.5  # 该步查询命中率低于它不召回
STEP_SEARCH_K = 4  # 跨卡召回时 FTS 取前 N 张卡
FAIL_DEMOTE_STREAK = 2  # 连续失败达到该步长开始降权
FAIL_DEMOTE_STEP = 0.15  # 每档降权系数（只降排序）
FAIL_DEMOTE_CAP = 0.6  # 最大降权下界（连续失败再多也只降到 0.6；绝不删卡）

#: App 别名 → 稳定 key 的匹配表；只有 key 命中才会注入流程（避免关键词误召回）
ALIASES: dict[str, tuple[str, ...]] = {
    "微信": ("微信", "wechat"),
    "网易云": ("网易云", "网易云音乐", "cloudmusic"),
    "浏览器": ("浏览器", "safari", "chrome", "edge", "firefox"),
    "访达": ("访达", "finder"),
}

#: 内置流程只写确实知道的步骤（目前只有微信「进入微信」这一步）；其他 App 等真实操作成功后
#: 由 record_* 学习，不预先编造步骤。
DEFAULT_FLOWS: dict[str, dict[str, Any]] = {
    "微信": {"trigger": "打开/启动 微信",
             "steps": ["启动后若停在登录/欢迎页，点「进入微信」"]},
}

_INDEX: Any = None
_OWNER: Any = None
_LOCKS: dict[str, Any] = {}
_LOCK_GUARD = threading.Lock()  # 保护 _LOCKS 建锁（P3-1 计数写路径）

_HEAD = re.compile(r"流程经验·(.+?)（rev(\d+)，成功(\d+)/失败(\d+)，更新 ([^）]+)）")
_STEP_HEAD = re.compile(r"^步骤(\d+) (.+)$")
_STEP_OK = re.compile(r"（成功(\d+)(?:，失败(\d+))?）$")
_STEP_FAIL = re.compile(r"（失败(\d+)）$")
_STEP_DO = re.compile(r"｜do:(\{.*\})$")
_BAN = re.compile(r"^禁行：(.+?)(?:（失败(\d+)）)?$")
_NOTE = re.compile(r"^语义：(.+?)（rev(\d+) ([^）]+)）$")
_QUOTED = re.compile(r"[「『“\"]([^」』”\"]{1,40})[」』”\"]")
#: 步骤黑名单：「坐标点击 / 裸按键」只是这次怎么点的证据，不是可复用的流程步骤（只留 evidence）
_JUNK_STEP = re.compile(r"^(?:点击坐标|坐标点击|点击坐标点?)\s*[（(]|^按键\s")
_WIN_THREE = ("close", "full screen", "minimize")  # 三键齐全 → 界面判别式「已登录主窗口」的 seen
_ROUND_PUSH: dict[str, str] = {}  # key → 本轮已写过宿主文档的 round_id（同轮最多一次）
_ROUND_OK: dict[str, str] = {}  # key → 本轮已成功过的 round_id（用于判定「本轮首次成功」）


# ---- 后端装配 ---------------------------------------------------------------
def bind(*, index: Any = None) -> None:
    """注入后端（drill 用假件；生产走 attach()）。"""
    global _INDEX, _OWNER
    _INDEX, _OWNER = index, None


def _db_path() -> Path:
    """pc_ops.db 落点：<插件数据根>/pc_ops.db（绝不跟随进程 cwd）。"""
    from .pc_paths import data_root  # noqa: PLC0415 - 延迟导入，drill 环境可能没有包上下文
    return Path(data_root()) / DB_NAME


def attach(plugin: Any) -> bool:
    """从插件实例装配 pc_ops 后端；失败返回 False，调用方据此 fail-open。

    每次 llm_request 都调用，但只装一次（owner 不变直接返回）：构造开销只花在首轮。
    数据根只认 pc_plugin.pc_paths.data_root()（PC_COMPANION_DATA_ROOT >
    ~/.astrbot/data/plugin_data/astrbot_plugin_pc_companion），不读进程 cwd。
    """
    global _INDEX, _OWNER
    if plugin is _OWNER:
        return _INDEX is not None
    _OWNER = plugin
    if _INDEX is None and OpsStore is not None:
        try:
            _INDEX = OpsStore(_db_path())
        except Exception:  # noqa: BLE001 - 装配失败只降级
            logger.warning("[bili][pc_flow] 本地 pc_ops 索引装配失败，流程经验退回内置默认",
                           exc_info=True)
    return _INDEX is not None


# ---- 流程模型：正文 ↔ dict --------------------------------------------------
def _split(key: str) -> tuple[str, str]:
    """pc_flow:<App> → (App, "")；pc_flow:<App>/<flow> → (App, flow)。

    round11：旧 key 不动、语义升级为「应用级索引条目」（应用级 = flow 为空的形态），细分流程
    用 pc_flow:<App>/<flow>，同 App 可多条、分别迭代；不做 key 搬迁（零迁移）。
    """
    tail = str(key or "")
    if tail.startswith(KEY_PREFIX):
        tail = tail[len(KEY_PREFIX):]
    app, _sep, flow = tail.partition("/")
    return app, flow


def _key(app: str, flow: str = "") -> str:
    """稳定 key：应用级 pc_flow:<App>；细分流程 pc_flow:<App>/<flow>。"""
    return KEY_PREFIX + str(app) + (("/" + str(flow)) if flow else "")


def app_of(key: str) -> str:
    """key → App 名（pc_flow:<App>[/<flow>] 里的 <App>）；capability_hint 的 App 级门禁用。"""
    return _split(key)[0]


def clean_flow_name(value: Any) -> str:
    """细分流程名清洗：空 / 「坐标点击」「按键 x」这类一次性动作 / 含 "/" → ""（退回应用级）。"""
    text = _learnable_step(value)  # 与步骤同一套清洗：压空白、剔一次性动作
    if not text or "/" in text:
        return ""
    return _clean(text, FLOW_NAME_MAX)


def key_of(key: str, flow: Any = "") -> str:
    """「App 级 key（或别名 key）+ 细分流程名」→ 稳定 key；名字非法/为空 → 应用级 key。"""
    app, cur = _split(str(key or ""))
    return _key(app, clean_flow_name(flow) or cur)


def _title(key: str) -> str:
    """应用级 → 微信；细分 → 微信·<名称>（正文首行「流程经验·微信·<名称>（rev…）」）。"""
    app, flow = _split(key)
    return (app + "·" + flow) if flow else app


def _card_id(key: str) -> int:
    """稳定 card_id：同一 key 永远同一行（覆盖更新，不新增条目）。"""
    if _ops_card_id is not None:
        return _ops_card_id(key)
    return CARD_BASE + zlib.crc32(str(key).encode("utf-8")) % 900_000


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M")


def _clean(value: Any, limit: int = 60) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _learnable_step(label: Any) -> str:
    """可学的步骤名：空值或「坐标点击/裸按键」这类一次性动作 → ""（只作为证据保留）。"""
    text = _clean(label, 40)
    if not text or _JUNK_STEP.search(text):
        return ""
    return text


def _step(label: Any, *, ok: Any = 0, fail: Any = 0, action: Any = "",
          role: Any = "", name: Any = "", pending: Any = False) -> dict[str, Any]:
    """步骤行统一结构：label=给人看的动作句；action/role/name=给 pc_flow_run 编译的绑定。

    AX 给不出的字段留空串，并在 missing 里逐项标注（绝不猜：内置默认流程的自然语言步骤
    三个都缺，只有真实观测到的点击/输入才补得上）。
    """
    data = {"label": _clean(label, 40), "ok": int(ok or 0), "fail": int(fail or 0),
            "action": _clean(action, 12), "role": _clean(role, 24),
            "name": _clean(name, 40), "pending": bool(pending)}
    return _bind_step(data)


def _bind_step(step: dict[str, Any], binding: Any = None) -> dict[str, Any]:
    """把真实观测到的绑定补进步骤（只补空字段，不覆盖已学到的），并刷新 missing 标记。"""
    if isinstance(binding, dict):
        for name, limit in (("action", 12), ("role", 24), ("name", 40)):
            value = _clean(binding.get(name), limit)
            if value and not step.get(name):
                step[name] = value
    step["missing"] = ",".join(item for item in ("action", "role", "name")
                               if not step.get(item))
    return step


def _render_binding(step: dict[str, Any]) -> str:
    """步骤的机器可读绑定 → JSON 片段；一个字段都没有 → ""（正文保持人话，不塞空壳）。"""
    data = {name: str(step.get(name) or "") for name in ("action", "role", "name")
            if step.get(name)}
    if not data:
        return ""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _same_label(left: Any, right: Any) -> bool:
    """动作标签是否同一件事（互为子串；与 _bump 的模糊匹配同一口径）。"""
    a, b = str(left or "").strip(), str(right or "").strip()
    return bool(a and b and (a in b or b in a))


def _add_ban(bans: list, label: str) -> list:
    """失败观测 → 「禁行」行：同一动作失败计数累加，不占 steps 预算（MAX_BANS 截断）。"""
    for ban in bans:
        if isinstance(ban, dict) and _same_label(ban.get("label"), label):
            ban["fail"] = int(ban.get("fail") or 0) + 1
            return bans
    bans.insert(0, {"label": label, "fail": 1})
    return bans[:MAX_BANS]


def _drop_bans(bans: list, label: str) -> list:
    """后来走通了 ⇒ 该动作不再是「别再走」。"""
    return [ban for ban in bans
            if not (isinstance(ban, dict) and _same_label(ban.get("label"), label))]


# ---- 经验相关性标记（蒸馏写侧）：确定性判定 + meta 行持久化 -------------------
def _relevance_reason(ok: int, fail: int, *, success_path: bool = False) -> str:
    """判定理由（≤RELEVANCE_MAX 字；确定性：同一份证据永远同一句话）。"""
    if ok > 0:
        return _clean("成功%d次，已验证" % ok, RELEVANCE_MAX)
    if success_path:
        return _clean("有成功路径", RELEVANCE_MAX)
    if fail > 0:
        return _clean("失败%d次，从未走通" % fail, RELEVANCE_MAX)
    return _clean("暂无证据，默认正路", RELEVANCE_MAX)


def judge_relevance(ok: Any, fail: Any, *, success_path: bool = False) -> tuple[str, str]:
    """确定性判定（可单测）：有成功证据（ok>0 或成功 path）⇒ on_task；

    只失败无成功（fail>0 且 ok==0）⇒ off_target；完全没有证据（老数据/内置默认）⇒ on_task
    （向后兼容硬要求：老数据没有该字段时必须按正路处理）。返回 (relevance, reason)。
    """
    ok_n, fail_n = max(0, int(ok or 0)), max(0, int(fail or 0))
    reason = _relevance_reason(ok_n, fail_n, success_path=success_path)
    if ok_n > 0 or success_path:
        return RELEVANCE_ON, reason
    if fail_n > 0:
        return RELEVANCE_OFF, reason
    return RELEVANCE_ON, reason


def _has_success_path(meta: Any) -> bool:
    """meta 里是否有成功路径证据（任一 path 的 n_ok>0，或已产出 best_path）。"""
    if not isinstance(meta, dict):
        return False
    if str(meta.get("best_path") or "").strip():
        return True
    for path in list(meta.get("paths") or []):
        if isinstance(path, dict) and int(path.get("n_ok") or 0) > 0:
            return True
    return False


def _meta_step_relevance(meta: Any) -> list[dict[str, Any]]:
    """meta 里已持久化的步骤级标记（坏数据逐项丢弃，绝不抛）。"""
    if not isinstance(meta, dict):
        return []
    rows: list[dict[str, Any]] = []
    for row in list(meta.get("step_relevance") or []):
        if not isinstance(row, dict):
            continue
        label = _learnable_step(row.get("label"))
        rel = str(row.get("relevance") or "")
        if not label or rel not in (RELEVANCE_ON, RELEVANCE_OFF):
            continue
        rows.append({"label": label, "relevance": rel,
                     "relevance_reason": _clean(row.get("relevance_reason"), RELEVANCE_MAX)})
    return rows[:MAX_STEPS]


def _apply_relevance(flow: dict[str, Any]) -> dict[str, Any]:
    """给 flow 与每个 step 补 relevance/relevance_reason（读路径统一入口，原地改）。

    证据优先：标记由现有成败证据确定性判定，meta 行里的持久化值只在**与证据一致**时
    沿用其 reason（新增成功/失败后自动改判，不会把旧标记当真理）；与 bans 同名的步骤
    天然属于「不要做」，不重复标。
    """
    if not isinstance(flow, dict):
        return flow
    meta = flow.get("meta") if isinstance(flow.get("meta"), dict) else {}
    card_rel, card_reason = judge_relevance(flow.get("ok"), flow.get("fail"),
                                            success_path=_has_success_path(meta))
    stored_card = str(meta.get("relevance") or "")
    stored_reason = _clean(meta.get("relevance_reason"), RELEVANCE_MAX)
    if stored_card == card_rel and stored_reason:
        card_reason = stored_reason
    flow["relevance"], flow["relevance_reason"] = card_rel, card_reason
    stored_steps = _meta_step_relevance(meta)
    bans = [ban for ban in list(flow.get("bans") or []) if isinstance(ban, dict)]
    for step in list(flow.get("steps") or []):
        if not isinstance(step, dict):
            continue
        label = str(step.get("label") or "")
        if label and any(_same_label(ban.get("label"), label) for ban in bans):
            step.pop("relevance", None)  # bans 已经是「不要做」，不重复标
            step.pop("relevance_reason", None)
            continue
        rel, reason = judge_relevance(step.get("ok"), step.get("fail"))
        row = next((item for item in stored_steps
                    if _same_label(item.get("label"), label)), None)
        if row is not None and row.get("relevance") == rel and row.get("relevance_reason"):
            reason = row["relevance_reason"]  # 与证据一致才沿用持久化的理由文本
        step["relevance"], step["relevance_reason"] = rel, reason
    return flow


def _relevance_meta(meta: Any, flow: dict[str, Any]) -> dict[str, Any]:
    """渲染 meta 行时把相关性标记并进去（只加扩展键，不动路径统计字段）。"""
    data = dict(meta) if isinstance(meta, dict) else {}
    data["relevance"] = str(flow.get("relevance") or RELEVANCE_ON)
    data["relevance_reason"] = _clean(flow.get("relevance_reason"), RELEVANCE_MAX)
    rows: list[dict[str, Any]] = []
    for step in list(flow.get("steps") or []):
        if not isinstance(step, dict) or not step.get("relevance"):
            continue
        rows.append({"label": str(step.get("label") or ""),
                     "relevance": str(step["relevance"]),
                     "relevance_reason": _clean(step.get("relevance_reason"), RELEVANCE_MAX)})
    data["step_relevance"] = rows[:MAX_STEPS]
    return data


def _include_off_target(flag: Any = None) -> bool:
    """是否连 off_target 也当候选返回：显式 True，或配置关掉过滤时放行；默认过滤。

    配置键 experience.experience_filter_off_target（默认 true=过滤；关掉回到旧行为）。
    """
    if flag is True:
        return True
    try:
        from . import cfg as _cfg  # noqa: PLC0415 - 惰性导入，drill 环境可能没有包上下文
        return not bool(_cfg.get("experience.experience_filter_off_target", True))
    except Exception:  # noqa: BLE001 - 配置不可用 = 默认过滤
        return False


def _relevance_allowed(flow: Any, include_off_target: bool) -> bool:
    """该条是否允许返回：默认只认 on_task；off_target 仅显式/配置放行时返回。"""
    if include_off_target:
        return True
    return str((flow or {}).get("relevance") or RELEVANCE_ON) != RELEVANCE_OFF


def _card_allowed(flow: Any, include_off_target: bool) -> bool:
    """召回串用门：软退役卡永不参与召回/排序（不看 include_off_target）；其余按 relevance。

    退役只挡「自动召回」，get(key) / open_flow / iter_flows 仍能读到原卡（人工恢复入口）。
    """
    if is_retired(flow):
        return False
    return _relevance_allowed(flow, include_off_target)

def _parse_step(line: str) -> dict[str, Any] | None:
    """正文一行 → 步骤结构（向后兼容老行：无计数/无 do 绑定 = ok0/fail0 + 三要素 missing）。"""
    head = _STEP_HEAD.match(str(line or ""))
    if not head:
        return None
    body = head.group(2)
    binding: dict[str, Any] = {}
    found = _STEP_DO.search(body)
    if found:
        try:
            binding = json.loads(found.group(1))
        except ValueError:
            binding = {}  # 坏 JSON 只丢绑定，步骤本身照样读回
        body = body[:found.start()]
    pending = False
    if body.endswith(PENDING_MARK):  # P3-2：待重绑标记（老行没有该标记 ⇒ 保持 False）
        pending = True
        body = body[:-len(PENDING_MARK)]
    ok = fail = 0
    yes = _STEP_OK.search(body)
    no = _STEP_FAIL.search(body)
    if yes:
        ok, fail = int(yes.group(1)), int(yes.group(2) or 0)
        body = body[:yes.start()]
    elif no:
        fail = int(no.group(1))
        body = body[:no.start()]
    binding = binding if isinstance(binding, dict) else {}
    return _step(body.strip(), ok=ok, fail=fail, action=binding.get("action", ""),
                 role=binding.get("role", ""), name=binding.get("name", ""),
                 pending=pending)


def _sanitize(flow: dict[str, Any]) -> dict[str, Any]:
    """读路径统一清洗：历史脏步骤（坐标/裸按键）剔出 steps、states 丢空 seen 并截断长文。

    只清展示/落库字段：note 原文仍在「语义：」行，信息不丢；原地返回。
    """
    steps = []
    for step in list(flow.get("steps") or [])[:MAX_STEPS]:
        if not isinstance(step, dict):
            continue
        label = _learnable_step(step.get("label"))
        if label:
            steps.append(_step(label, ok=step.get("ok"), fail=step.get("fail"),
                               action=step.get("action"), role=step.get("role"),
                               name=step.get("name"), pending=step.get("pending")))
    flow["steps"] = steps[:MAX_STEPS]
    states = []
    for state in list(flow.get("states") or []):
        if not isinstance(state, dict):
            continue
        seen = _clean(state.get("seen"), 80)
        if not seen:
            continue
        states.append({"seen": seen, "mean": _clean(state.get("mean"), 40),
                       "next": _clean(state.get("next"), 40)})
    flow["states"] = states[:MAX_STATES]
    bans = []
    for ban in list(flow.get("bans") or []):
        if not isinstance(ban, dict):
            continue
        label = _learnable_step(ban.get("label"))
        if label:
            bans.append({"label": label, "fail": int(ban.get("fail") or 1)})
    flow["bans"] = bans[:MAX_BANS]
    return _apply_relevance(flow)  # 读路径统一补相关性标记（重建 steps 后按证据重判）


def _next_flow(key: str, *, steps: Any = (), trigger: str = "",
               source: str = SOURCE_SELF) -> dict[str, Any]:
    app, _flow = _split(key)
    title = _title(key)
    return {"key": key, "title": title, "rev": 1, "ok": 0, "fail": 0, "updated": _now(),
            "trigger": str(trigger or ("打开/启动 " + app)),  # 细分流程的触发语仍是 App 级
            "steps": [_step(s) for s in steps],
            "bans": [],
            "evidence": [], "states": [], "notes": [], "names": [], "event": "",
            "meta": ({"source": source} if source != SOURCE_SELF else None),
            "card_id": _card_id(key), "doc_id": ""}


def _default(key: str) -> dict[str, Any] | None:
    spec = DEFAULT_FLOWS.get(_title(key))
    if not spec:
        return None
    return _next_flow(key, steps=spec.get("steps") or (), trigger=spec.get("trigger") or "",
                      source=SOURCE_DEMO)


def _read_meta_line(line: Any) -> dict[str, Any] | None:
    """`## meta <json>` 行 → meta；坏 JSON / 无 path_stats 时退回原生 json（绝不抛）。

    相关性标记是本模块的扩展字段：path_stats 归一化会丢弃未知键，所以再从原始 JSON
    里补回 meta（向后兼容：老行没有这些键 ⇒ 不补，判定按证据默认 on_task）。
    """
    text = str(line or "").strip()
    raw: dict[str, Any] = {}
    if text.startswith("## meta "):
        try:
            loaded = json.loads(text[len("## meta "):])
            raw = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            raw = {}
    if _stats is not None:
        meta = _stats.parse_meta_line(text)
    else:
        meta = dict(raw) if raw else None
    if isinstance(meta, dict) and raw:
        for name in _EXT_META_KEYS:
            if name in raw:
                meta[name] = raw[name]
    return meta


def _render_meta_line(meta: Any) -> str:
    """meta → `## meta <json>` 一行（32a 的主存储：卡正文末尾，不依赖 anchors 列）。

    path_stats 按自己的 schema 归一化 meta（会丢未知键），所以相关性扩展字段在归一化
    之后再补回，保证标记随正文持久化、往返不丢。
    """
    source = meta if isinstance(meta, dict) else {}
    if _stats is not None:
        try:
            data = json.loads(_stats.dump_meta(source))
        except Exception:  # noqa: BLE001 - 归一化失败时退回原 dict（绝不抛）
            data = dict(source)
    else:
        data = dict(source)
    for name in _EXT_META_KEYS:
        if name in source:
            data[name] = source[name]
    return "## meta " + json.dumps(data, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":"))


def render_body(flow: dict[str, Any], *, include_meta: bool = True) -> str:
    """流程经验正文（宿主文档与本地索引共用同一份正文 = 同样的检索可读性）。

    round11：应用级条目额外一行「细分流程：<名称>｜<名称>」（只名称清单、不含正文）；
    细分流程正文不带这行（避免自引用）。
    32a：include_meta=True 时末尾追加机器可读的 `## meta <json>` 一行（路径统计主存储）；
    include_meta=False 用于给模型看的视图（机器统计不占提示 token）。
    """
    app, sub = _split(str(flow.get("key") or ""))
    _apply_relevance(flow)  # 相关性标记：渲染前按证据补齐（写进 meta 行持久化）
    lines = ["流程经验·%s（rev%d，成功%d/失败%d，更新 %s）" % (
        flow.get("title") or _title(str(flow.get("key") or "")),
        int(flow.get("rev") or 1), int(flow.get("ok") or 0), int(flow.get("fail") or 0),
        flow.get("updated") or _now())]
    names = [] if sub else [str(name) for name in list(flow.get("names") or [])[:MAX_INDEX_NAMES]]
    if names:
        lines.append("细分流程：" + "｜".join(names))
    if flow.get("trigger"):
        lines.append("触发：" + str(flow["trigger"]))
    for i, step in enumerate(list(flow.get("steps") or [])[:MAX_STEPS], 1):
        step = step if isinstance(step, dict) else {}
        ok, fail = int(step.get("ok") or 0), int(step.get("fail") or 0)
        counter = ""
        if ok or fail:  # 步骤级成败：失败也留痕（下次读到就知道这一步在这里没走通）
            counter = "（%s）" % "，".join(
                (["成功%d" % ok] if ok else []) + (["失败%d" % fail] if fail else []))
        bound = _render_binding(step)
        mark = PENDING_MARK if step.get("pending") else ""
        lines.append("步骤%d %s%s%s%s" % (i, step.get("label") or "", counter, mark,
                                          ("｜do:" + bound) if bound else ""))
    for ban in list(flow.get("bans") or [])[:MAX_BANS]:
        if isinstance(ban, dict) and ban.get("label"):
            lines.append("禁行：%s（失败%d）" % (ban.get("label"), int(ban.get("fail") or 1)))
    for state in list(flow.get("states") or [])[:MAX_STATES]:
        if not isinstance(state, dict) or not state.get("seen"):
            continue
        lines.append("界面：%s｜%s｜%s" % (state.get("seen") or "", state.get("mean") or "",
                                          state.get("next") or ""))
    for note in list(flow.get("notes") or [])[-MAX_NOTES:]:
        if not isinstance(note, dict) or not note.get("text"):
            continue
        lines.append("语义：%s（rev%s %s）" % (note.get("text"), note.get("rev") or 1,
                                             note.get("time") or ""))
    for ev in list(flow.get("evidence") or [])[-MAX_EVIDENCE:]:
        lines.append("证据：" + str(ev))
    meta = flow.get("meta")
    if include_meta and isinstance(meta, dict):
        # 32a：路径统计 + 相关性标记（一行 JSON，parse_body 认它）
        lines.append(_render_meta_line(_relevance_meta(meta, flow)))
    return "\n".join(lines)


def parse_body(body: Any) -> dict[str, Any] | None:
    """正文 → dict；不是流程文档（老数据/别的 kind）返回 None。"""
    lines = [line.strip() for line in str(body or "").splitlines() if line.strip()]
    if not lines:
        return None
    found = _HEAD.search(lines[0])
    if not found:
        return None
    flow = {"title": found.group(1), "rev": int(found.group(2)), "ok": int(found.group(3)),
            "fail": int(found.group(4)), "updated": found.group(5), "event": "",
            "trigger": "", "steps": [], "bans": [], "evidence": [], "states": [],
            "notes": [], "names": [], "meta": None}
    for line in lines[1:]:
        if line.startswith("## meta "):  # 32a：路径统计行（坏 JSON → None，正文照常可读）
            flow["meta"] = _read_meta_line(line)
        elif line.startswith("触发："):
            flow["trigger"] = line[3:]
        elif line.startswith("细分流程："):  # round11：应用级索引条目的名称清单
            flow["names"] = [name.strip() for name in line[5:].split("｜") if name.strip()]
        elif line.startswith("证据："):
            flow["evidence"].append(line[3:])
        elif line.startswith("界面："):
            parts = (line[3:].split("｜") + ["", "", ""])[:3]
            if parts[0].strip():
                flow["states"].append({"seen": parts[0].strip(), "mean": parts[1].strip(),
                                       "next": parts[2].strip()})
        elif line.startswith("禁行："):
            ban = _BAN.match(line)
            if ban:
                flow["bans"].append({"label": ban.group(1).strip(),
                                     "fail": int(ban.group(2) or 1)})
        elif line.startswith("语义："):
            note = _NOTE.match(line)
            if note:
                flow["notes"].append({"text": note.group(1), "rev": int(note.group(2)),
                                      "time": note.group(3)})
        else:
            step = _parse_step(line)
            if step:
                flow["steps"].append(step)
    return _apply_relevance(flow)


def _public(flow: dict[str, Any] | None) -> dict[str, Any] | None:
    if flow is None:
        return None
    _apply_relevance(flow)  # 读侧统一补相关性标记（老数据没字段 ⇒ 默认 on_task）
    data = {name: flow.get(name) for name in
            ("key", "title", "rev", "ok", "fail", "updated", "trigger", "card_id", "event",
             "relevance", "relevance_reason")}
    data["steps"] = [dict(step) for step in flow.get("steps") or []]
    data["bans"] = [dict(ban) for ban in flow.get("bans") or []]
    data["evidence"] = list(flow.get("evidence") or [])
    data["states"] = [dict(state) for state in list(flow.get("states") or [])[:MAX_STATES]]
    data["notes"] = [dict(note) for note in list(flow.get("notes") or [])[-MAX_NOTES:]]
    data["verified"] = bool(data["notes"])  # 有合法校验过的 note = verified，否则 pending
    data["source"] = meta_source(flow.get("meta"))
    data["counts"] = meta_counts(flow.get("meta"))
    data["retired"] = is_retired(flow.get("meta"))  # EXP#1：软退役标记（读侧可解释）
    data["flow"] = _split(str(flow.get("key") or ""))[1]
    data["names"] = [] if data["flow"] else _names(_split(str(flow.get("key") or ""))[0])
    # 32a：模型可见正文不含 `## meta` 行（机器统计留在库里，不占提示 token）
    data["body"] = render_body(dict(flow, names=data["names"]), include_meta=False)
    return data


def _from_row(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    flow = parse_body(row.get("body"))
    if flow is None:
        return None
    flow["key"] = str(row.get("key") or "")
    flow["card_id"] = int(row.get("card_id") or 0)
    flow["doc_id"] = str(row.get("doc_id") or "")
    return _sanitize(flow)


# ---- 读 ---------------------------------------------------------------------
def match(text: Any) -> str:
    """按 App 别名命中稳定 key；没命中返回 ""（只有命中才注入流程）。"""
    low = str(text or "").lower()
    if not low:
        return ""
    for app, words in ALIASES.items():
        if any(str(word).lower() in low for word in words):
            return _key(app)
    return ""


def _names(app: str) -> list[str]:
    """该 App 已落库的细分流程名（只名称清单、不含正文；应用级正文那行名字用它拼）。"""
    app = str(app or "")
    out: list[str] = []
    if not app or _INDEX is None:
        return out
    prefix = KEY_PREFIX + app + "/"
    try:
        rows = _INDEX.rows(limit=500)
    except Exception:  # noqa: BLE001 - 名称清单失败不影响读/写
        logger.warning("[bili][pc_flow] 细分流程名清单读取失败 app=%s", app, exc_info=True)
        return out
    for row in rows:
        if not isinstance(row, dict) or str(row.get("kind") or "") != KIND:
            continue
        key = str(row.get("key") or "")
        if key.startswith(prefix):
            name = clean_flow_name(key[len(prefix):])
            if name and name not in out:
                out.append(name)
    return sorted(out)[:MAX_INDEX_NAMES]


def _sync_names(app: str) -> None:
    """细分流程新增后刷新应用级索引条目正文（rev 不变、不新增行；名称没变就不写不推）。

    应用级条目的语义是「这个 App 的流程索引」：名称清单变了才动正文，保证知识库里
    `pc_flow:<App>` 与 `pc_flow:<App>/<flow>` 两份文档各自可读、不互相覆盖。
    """
    try:
        flow = _load(_key(app))
        if flow is None:
            return
        want = _names(app)
        if list(flow.get("names") or []) == want:
            return
        flow["names"] = want
        _persist(flow, push=True)
    except Exception:  # noqa: BLE001 - 索引刷新失败不影响流程本身
        logger.warning("[bili][pc_flow] 应用级索引刷新失败 app=%s", app, exc_info=True)


_NEG_WORDS = ("不", "别", "没", "勿")  # round16a：名称前 3 字内的否定信号（「不发消息」≠「发消息」）


def _negated_at(low: str, pos: int) -> bool:
    """名称在 low[pos:] 处出现时，前 3 字内是否有否定词（「不/别/没/勿」）。"""
    window = low[max(0, pos - 3):pos]
    return any(word in window for word in _NEG_WORDS)


def _name_mention(low: str, name: str, app: str = "") -> bool | None:
    """True: a positive occurrence; False: exclusively negated; None: absent."""
    needle = name.lower()
    pos = low.find(needle) if needle else -1
    if pos < 0:
        # Only a complete, app-qualified 把 clause. Never infer synonyms or executable steps.
        if app and "把" in low and len(name) >= 4:
            verb, obj = needle[:2], needle[2:]
            clause = low.strip().rstrip("。！!")
            for alias in ALIASES.get(app, (app,)):
                form = "把" + alias.lower() + obj + verb
                for suffix in (("", "来", "去") if verb.endswith(("出", "进")) else ("",)):
                    if clause.endswith(form + suffix):
                        prefix = clause[:len(clause) - len(form + suffix)]
                        if prefix in ("", "请", "帮我", "请帮我"):
                            return True
                        if any(word in prefix for word in _NEG_WORDS):
                            return False
        return None
    while pos >= 0:
        if not _negated_at(low, pos):
            return True
        pos = low.find(needle, pos + 1)
    return False


def match_flow(text: Any, *, include_off_target: bool | None = None) -> str:
    """按「库里已存在的细分流程名」命中稳定 key；没有该名返回 ""（退回应用级）。

    relevance 读侧：默认只认 on_task（无效/走不通的路子不进正路）；include_off_target=True
    或配置 experience.experience_filter_off_target=false 时才把 off_target 也当候选。
    round11 规格：只认库里已经有的名字，禁止内置「意图关键词表」硬映射（会编造/误召回）；
    库里没有该名就当没命中。单字名不参与匹配（太容易误命中）。
    round16a 修两个误命中（实网「不发消息」被挂到「发消息」流程）：
      ① 显式识别 App 后仅匹配该 App 的步骤，再取最长流程名；
      ② 名称前 3 字内出现 不/别/没/勿 → 这次出现不算命中（跳过该次出现，继续找下一次）；
      ③ 仍只认库里已存在的名字，不引入任何内置意图词表。
    """
    low = str(text or "").lower()
    if not low or _INDEX is None:
        return ""
    try:
        app_hit = _split(str(match(text) or ""))[0]
    except Exception:  # noqa: BLE001 - App 匹配失败只失去 App 平局优先权
        app_hit = ""
    best, best_score = "", 0
    allow_off = _include_off_target(include_off_target)
    try:
        rows = _INDEX.rows(limit=500)
    except Exception:  # noqa: BLE001 - 读失败就退回应用级
        logger.warning("[bili][pc_flow] 细分流程匹配失败（退回应用级）", exc_info=True)
        return ""
    for row in rows:
        if not isinstance(row, dict) or str(row.get("kind") or "") != KIND:
            continue
        key = str(row.get("key") or "")
        app, name = _split(key)
        if not app or not name or len(name) < 2 or (app_hit and app != app_hit):
            continue
        if _name_mention(low, name, app_hit) is not True:
            continue  # 没出现，或出现处全被否定
        if not _card_allowed(_from_row(row), allow_off):
            continue  # 默认只认 on_task + 软退役卡：走不通/已退役的细分流程不进正路
        # 已识别应用内选最长名；未识别应用时沿用按名称检索。
        score = len(name)
        if score > best_score:
            best, best_score = key, score
    return best


def get(key: str) -> dict[str, Any] | None:
    """按稳定 key 取一条流程：本地 pc_ops 库优先，内置默认兜底。"""
    key = str(key or "").strip()
    if not key:
        return None
    try:
        flow = _load(key)
    except Exception:  # noqa: BLE001 - 读失败退回内置默认（不抛给钩子）
        flow = None
    return _public(flow or _default(key))


def _index_view(app: str) -> dict[str, Any] | None:
    """应用级索引条目视图（细分流程命中时追加）：只标题行 + 细分流程名称清单，≤2 行。"""
    try:
        flow = _load(_key(app))
    except Exception:  # noqa: BLE001 - 读失败退回内置默认
        flow = None
    flow = flow or _default(_key(app))
    if flow is None:
        return None
    data = _public(flow)
    if data is None:
        return None
    names = _names(app)
    lines = render_body(flow).splitlines()[:1]
    if names:
        lines.append("细分流程：" + "｜".join(names))
    data["body"] = "\n".join(lines)
    data["names"] = names
    data["index"] = True
    return data


# ---- P2 设计（本次只留 TODO，不上代码）------------------------------------
# 目标：用户说「微信打不开/卡在登录页」时，除 App 级流程卡外再召回一条「症状 → 处置」。
# 方案（不动 kb_docs 表、不升 schema 版本、复用 body 行解析）：
#   · key = "pc_problem:<症状摘要>"（症状 ≤12 字，如 pc_problem:微信停在登录页）；kind 仍为 pc_flow，
#     body 沿用现有格式，加两行「症状：…」「处置：…」即可被 parse_body 原样读回；
#   · 召回第二跳：on_request 里 _flow_hit 之后独立调 _INDEX.search(用户原话, k=1)，只接受
#     key 以 "pc_problem:" 开头、且不是本次已命中 key 的条目；
#   · 已知坑（报告 Q2）：_flow_hit 的 module.ensure(key) 对 4 个内置 App 必成功 ⇒ recall() 里的
#     FTS 分支永不执行。第二跳必须**独立于 ensure** 直接调 _INDEX.search，不能靠 recall() 兜底；
#   · 冷启动：DEFAULT_FLOWS 不做问题级预置（会把猜测当经验）。
# TODO(p2)：等 pc_screen 绑定缺陷修好、真有失败观测数据后再接，避免现在把空表检索挂上热路径。
def recall(text: Any, k: int = 2, *, include_off_target: bool | None = None) -> list[dict[str, Any]]:
    """读流程经验：细分流程名命中优先，否则按 App 别名命中（内置默认兜底），再本地 FTS5 召回。

    relevance 读侧：默认只返回 on_task（无效/走不通的路子不再当正路注入）；显式传
    include_off_target=True（或配置 experience.experience_filter_off_target=false）才取反例。
    round11：主条目是细分流程时追加「应用级索引条目」（只标题 + 细分流程名称清单，≤2 行，
    不 dump 别的流程正文）；总数仍 ≤k。只读 pc_ops 库（独立库），异常时返回已拿到的部分。
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    limit = max(1, int(k))
    allow_off = _include_off_target(include_off_target)
    sub_key = match_flow(text, include_off_target=include_off_target)
    app_key = match(text)
    app_scope = _split(app_key)[0] if app_key else ""
    key = sub_key or app_key
    if key:
        flow = get(key)
        if flow is not None and _card_allowed(flow, allow_off):
            out.append(flow)
            seen.add(key)
    if sub_key and len(out) < limit:
        index = _index_view(_split(sub_key)[0])
        index_key = str((index or {}).get("key") or "")
        if (index is not None and index_key and index_key not in seen
                and _card_allowed(index, allow_off)):
            out.append(index)
            seen.add(index_key)
    if len(out) < limit and _INDEX is not None:
        try:
            # EXP#4：把已解析出的 App 名交给混合打分（文本相似 + 应用名字段命中）
            rows = _INDEX.search(str(text or ""), limit,
                                 app=_split(key)[0] if key else "")
        except Exception:  # noqa: BLE001 - 检索挂了就当没命中
            rows = []
        for row in rows:
            if not isinstance(row, dict) or str(row.get("kind") or "") != KIND:
                continue
            app, name = _split(str(row.get("key") or ""))
            if (app_scope and app != app_scope) or _name_mention(str(text or "").lower(), name, app_scope) is False:
                continue
            flow = _from_row(row)
            key2 = str((flow or {}).get("key") or "")
            if (flow is not None and key2 and key2 not in seen
                    and _card_allowed(flow, allow_off)):
                out.append(_public(flow))
                seen.add(key2)
            if len(out) >= limit:
                break
    return out[:limit]


def ensure(key: str) -> dict[str, Any] | None:
    """读一条流程并确保它已落库：库里没有该 key 时，用内置默认流程以 rev=1 写入
    （本地同步 + 宿主后台），保证「知识库里始终有这条可被修改的经验」。

    返回 dict 额外带 seeded=True/False（本次是否新建）；任何异常只 warning，
    仍返回内置默认（注入不受影响）。
    """
    key = str(key or "").strip()
    if not key:
        return None
    created = False
    try:
        flow = _load(key)
        if flow is None:
            flow = _default(key)
            if flow is None:
                return None
            _persist(flow)  # 本地同步写 + 宿主后台写
            created = True
            logger.info("[bili][pc_flow_seed] key=%s rev=%s", key, flow.get("rev"))
        data = _public(flow)
        if data is not None:
            data["seeded"] = created
        return data
    except Exception:  # noqa: BLE001 - 落库失败仍用内置默认
        logger.warning("[bili][pc_flow] 首次命中落库失败 key=%s", key, exc_info=True)
        data = _public(_default(key))
        if data is not None:
            data["seeded"] = False
        return data


def _load(key: str) -> dict[str, Any] | None:
    if _INDEX is None:
        return None
    row = _INDEX.by_key(str(key), kind=KIND)
    return _from_row(row) if row else None


# ---- 32a：路径统计读取（path_stats 组装数据源）-------------------------------

# ---- P3-1：卡片来源 + 召回/成功/失败计数（meta 扩展键；老卡缺省 self/0）-----
def _as_int(value: Any, default: int = 0) -> int:
    """容错整数（坏值 → default；绝不抛）。"""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _meta_dict(meta: Any) -> dict[str, Any]:
    """meta 的防御性拷贝：非 dict（老卡 None / 坏 JSON）→ {}。"""
    return dict(meta) if isinstance(meta, dict) else {}


def _clean_source(value: Any) -> str:
    """source ∈ {demo, correction, self}；未知/缺失 → self（老卡向后兼容）。"""
    text = str(value or "").strip().lower()
    return text if text in SOURCE_RANK else SOURCE_DEFAULT


def meta_source(meta: Any) -> str:
    """meta 的来源标记；旧卡没有该键 → self（只作确定性 tiebreaker）。"""
    return _clean_source(_meta_dict(meta).get("source"))


def source_rank(meta: Any) -> int:
    """排序用来源等级：demo(0) < correction(1) < self(2)，越小越优先。"""
    return SOURCE_RANK[meta_source(meta)]


def meta_counts(meta: Any) -> dict[str, int]:
    """卡片级计数（hits/successes/failures）；缺失/负值按 0，绝不抛。"""
    data = _meta_dict(meta)
    return {name: max(0, _as_int(data.get(name))) for name in COUNT_KEYS}


def should_retire(meta: Any) -> bool:
    """纯确定性退役判定：hits >= RETIRE_MIN_HITS 且 successes/hits < RETIRE_SUCCESS_RATE。

    老卡/坏值：缺失键按 0（hits<3 ⇒ 永不退役），绝不抛；同一 meta 重复调用结论不变。
    """
    counts = meta_counts(meta)
    hits = counts["hits"]
    if hits < RETIRE_MIN_HITS:
        return False
    return (counts["successes"] / float(hits)) < RETIRE_SUCCESS_RATE


def is_retired(meta_or_flow: Any) -> bool:
    """该卡是否软退役：优先信持久化的 retired 标记（故人工恢复/成功恢复可覆盖），

    老卡没有该键时按当前计数现算（读侧与写侧同一口径，避免「写前老卡不退役」的漏洞）。
    """
    data = meta_or_flow if isinstance(meta_or_flow, dict) else {}
    if RETIRED in data:
        return bool(data.get(RETIRED))
    meta = data.get("meta")  # 传的是整张卡（含 meta 子字典）→ 看 meta；公开视图已带 retired
    if isinstance(meta, dict):
        return is_retired(meta)
    return should_retire(data)


def _apply_retirement(meta: Any) -> dict[str, Any]:
    """计数更新后重判 retired（纯函数；命中变多/成功率回升 ⇒ 自动恢复 False）。"""
    data = _meta_dict(meta)
    data[RETIRED] = should_retire(data)
    return data


def _counts_meta(meta: Any, *, hit: bool = False, success: bool = False,
                 failure: bool = False, source: str = "",
                 event_id: str = "") -> dict[str, Any]:
    """在 meta 上累加一次计数（纯函数；source 只在显式给出时改写）。"""
    data = _meta_dict(meta)
    counts = {name: max(0, _as_int(data.get(name))) for name in COUNT_KEYS}
    if hit:
        counts["hits"] += 1
    if success:
        counts["successes"] += 1
    if failure:
        counts["failures"] += 1
    data.update(counts)
    if source:
        data["source"] = _clean_source(source)
    streak = max(0, _as_int(data.get("fail_streak")))
    if failure:
        streak += 1
    if success:
        streak = 0
    data["fail_streak"] = streak
    if event_id:
        data["last_event"] = _clean(event_id, 40)
    return _apply_retirement(data)  # EXP#1 tail：一次命中结果写入后按阈值重判退役（幂等）


def _bump_counts(meta: Any, *, ok: bool, count_ok: bool = True,
                 correct: bool = False) -> Any:
    """一次 record_* → 计数 meta；correction 只改 source，不记成功/失败。"""
    try:
        if correct:
            return _counts_meta(meta, source=SOURCE_CORRECTION)
        if ok:
            return _counts_meta(meta, success=True) if count_ok else meta
        return _counts_meta(meta, failure=True)
    except Exception:  # noqa: BLE001 - 计数失败不影响主流程写入
        return meta


def _key_lock(key: str) -> Any:
    """按稳定 key 取进程内可重入锁（写路径串行化；_LOCKS 是既有预留表）。"""
    name = str(key or "")
    with _LOCK_GUARD:
        lock = _LOCKS.get(name)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[name] = lock
        return lock


def note_card(key: str, *, hit: bool = False, success: bool = False,
              failure: bool = False, source: str = "",
              event_id: str = "") -> dict[str, Any] | None:
    """卡片级计数写入口：hits/successes/failures 累加 + source 标记（幂等/并发安全）。

    · event_id 非空且与上次相同 ⇒ 直接返回当前卡（重放同一事件不重复计数）；
    · 走同一 _persist 覆盖同一行（rev+1，不新增行），按 key 加进程内锁串行写；
    · 失败只 warning 返回 None，绝不抛（与 record_* 同口径）；
    · source 只写 meta，**不参与任何安全/授权判定**，仅供排序 tiebreaker。
    """
    key_str = str(key or "").strip()
    if not key_str or _INDEX is None:
        return None
    lock = _key_lock(key_str)
    with lock:
        try:
            existing = _load(key_str)
            flow = existing or _default(key_str) or _next_flow(key_str)
            meta = flow.get("meta")
            want_event = _clean(event_id, 40)
            if want_event and want_event == str(_meta_dict(meta).get("last_event") or ""):
                return _public(flow)  # 幂等：同一事件重放不重复计数
            updated = dict(flow)
            updated["rev"] = int(flow.get("rev") or 1) + (1 if existing is not None else 0)
            updated["updated"] = _now()
            updated["event"] = "count_only"
            for name in ("steps", "states", "notes", "bans"):
                updated[name] = [dict(item) for item in flow.get(name) or []]
            updated["evidence"] = list(flow.get("evidence") or [])
            updated["meta"] = _counts_meta(meta, hit=hit, success=success,
                                           failure=failure, source=source,
                                           event_id=want_event)
            _persist(updated)
            return _public(updated)
        except Exception:  # noqa: BLE001 - 计数写失败只 warning，不影响工具
            logger.warning("[bili][pc_flow] 卡片计数写回失败 key=%s", key_str,
                           exc_info=True)
            return None


def evaluate_retirement(key: str) -> bool:
    """按当前计数重判 retired；只有结论变化才写回（幂等：重复调用不改正文/不重复写）。

    写侧（note_card/_bump 的计数更新）已内联判定；本函数是显式/人工复查入口，
    也用于让老卡按现有计数补齐退役标记。无此卡/后端不可用/异常 → False（fail-open）。
    """
    key_str = str(key or "").strip()
    if not key_str or _INDEX is None:
        return False
    with _key_lock(key_str):
        try:
            flow = _load(key_str)
            if flow is None:
                return False
            meta = _meta_dict(flow.get("meta"))
            want = should_retire(meta)
            if RETIRED in meta and bool(meta.get(RETIRED)) == want:
                return want  # 幂等：结论没变就不写
            updated = dict(flow)
            updated["meta"] = _apply_retirement(meta)
            _persist(updated)
            return want
        except Exception:  # noqa: BLE001 - 复查失败只 warning，不拦读
            logger.warning("[bili][pc_flow] 退役复查失败 key=%s", key_str, exc_info=True)
            return False


# ---- P3-2：第 k 步失败 → 精炼 steps（保前序 bindings，k 起待重绑）-----------
def refine_after_failure(key: str, failed_step: Any, *, evidence: str = "",
                         count_failure: bool = True,
                         round_id: str = "") -> dict[str, Any] | None:
    """回放在第 k 步失败 → 生成精炼卡：1..k-1 步原样保留（含已绑定 action/role/name），

    第 k 步起标记 pending=True 并清空旧绑定（下次按 label 重检索重绑），不整卡重写/丢弃。
    返回 {ok, key, failed_at, total, kept, pending, written, reason?, rev?, flow?}：
    · k<=0（第一步就失败）⇒ 不写库、卡片原样（reason=first_step，kept=0/pending=0）；
    · k>总步数 ⇒ 不写库（reason=beyond_steps）；
    · 1<=k<=总步数 ⇒ 同一次写入里 rev+1（并默认记一次失败：成功计数不变量不变），
      kept=k-1、pending=total-k+1。
    异常只 warning 返回 None（与 record_* 同口径，绝不抛）。
    """
    key_str = str(key or "").strip()
    if not key_str or _INDEX is None:
        return None
    k = _as_int(failed_step, -1)
    lock = _key_lock(key_str)
    with lock:
        try:
            existing = _load(key_str)
            flow = existing or _default(key_str)
            if flow is None:
                return {"ok": False, "key": key_str, "failed_at": k, "total": 0,
                        "kept": 0, "pending": 0, "written": False,
                        "reason": "no_steps", "flow": None}
            steps = [dict(item) for item in flow.get("steps") or []
                     if isinstance(item, dict)]
            total = len(steps)
            if k <= 0:
                return {"ok": False, "key": key_str, "failed_at": k, "total": total,
                        "kept": 0, "pending": 0, "written": False,
                        "reason": "first_step", "rev": int(flow.get("rev") or 1),
                        "flow": _public(flow)}
            kept = min(k - 1, total)
            if k > total:
                return {"ok": False, "key": key_str, "failed_at": k, "total": total,
                        "kept": total, "pending": 0, "written": False,
                        "reason": "beyond_steps", "rev": int(flow.get("rev") or 1),
                        "flow": _public(flow)}
            if count_failure:
                updated = _bump(flow, False, str(steps[k - 1].get("label") or ""),
                                evidence)
            else:  # 纯结构精炼：不动任何计数/证据（由调用方另行 record_failure）
                updated = dict(flow)
                updated["rev"] = int(flow.get("rev") or 1) + (
                    1 if existing is not None else 0)
                updated["updated"] = _now()
                updated["event"] = "count_only"
                for name in ("steps", "states", "notes", "bans"):
                    updated[name] = [dict(item) for item in flow.get(name) or []]
                updated["evidence"] = list(flow.get("evidence") or [])
                updated["meta"] = flow.get("meta")
            pending = 0
            for idx, step in enumerate(updated["steps"], 1):
                if idx < k:
                    continue  # 前序步骤原样保留（bindings 不动）
                step["pending"] = True  # 第 k 步起：标记待重绑
                step["action"] = step["role"] = step["name"] = ""
                _bind_step(step)  # missing 刷新为 action,role,name（不猜）
                pending += 1
            _persist(updated)
            report = {"ok": True, "key": key_str, "failed_at": k, "total": total,
                      "kept": kept, "pending": pending, "written": True,
                      "rev": int(updated.get("rev") or 1),
                      "event": str(updated.get("event") or ""),
                      "flow": _public(updated)}
            if round_id:
                report["round_id"] = str(round_id)
            return report
        except Exception:  # noqa: BLE001 - 精炼失败只 warning，原卡保持可读
            logger.warning("[bili][pc_flow] 失败精炼写回失败 key=%s", key_str,
                           exc_info=True)
            return None


# ---- P3-3：step 级重检索（步序 + 该步查询；跨卡匹配，可中途换卡）-------------
def _query_terms(query: Any) -> list[str]:
    """查询 → term 列表（中文二元组 + 英文词，确定性、无外部依赖）。"""
    low = str(query or "").lower()
    terms: list[str] = []
    for run in re.findall("[\\u3400-\\u4dbf\\u4e00-\\u9fff\\uf900-\\ufaff]+", low):
        if len(run) == 1:
            terms.append(run)
        else:
            terms.extend(run[i:i + 2] for i in range(len(run) - 1))
    terms.extend(re.findall("[a-z0-9][a-z0-9_.+#\\-]*", low))
    out: list[str] = []
    for term in terms:
        if term and term not in out:
            out.append(term)
        if len(out) >= STEP_QUERY_MAX:
            break
    return out


def _step_match(label: Any, query: Any) -> float:
    """该步 label 对查询的命中率（0~1）；无查询 → 0（调用方按无查询处理）。"""
    terms = _query_terms(query)
    if not terms:
        return 0.0
    low = str(label or "").lower()
    hits = sum(1 for term in terms if term in low)
    return round(hits / float(len(terms)), 4)


def _demote_factor(fail_streak: Any) -> float:
    """连续失败降权系数：只降排序分，最低 FAIL_DEMOTE_CAP；**绝不删卡**。"""
    streak = max(0, _as_int(fail_streak))
    if streak < FAIL_DEMOTE_STREAK:
        return 1.0
    levels = streak // FAIL_DEMOTE_STREAK
    return max(FAIL_DEMOTE_CAP, 1.0 - FAIL_DEMOTE_STEP * levels)


def _candidate_cards(key: str, query: str) -> list[dict[str, Any]]:
    """step 检索候选卡：本卡 + FTS 命中的卡 + 细分流程名命中的卡（去重、保序）。"""
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(flow: Any) -> None:
        if not isinstance(flow, dict):
            return
        card_key = str(flow.get("key") or "")
        if not card_key or card_key in seen:
            return
        seen.add(card_key)
        cards.append(flow)

    try:
        add(_load(key))
    except Exception:  # noqa: BLE001 - 本卡读失败不影响跨卡检索
        pass
    if _INDEX is not None:
        try:
            app = _split(str(key or ""))[0]  # EXP#4：本卡 App 作为字段权重（同 App 候选优先）
            for row in _INDEX.search(str(query or ""), STEP_SEARCH_K, app=app):
                if isinstance(row, dict) and str(row.get("kind") or "") == KIND:
                    add(_from_row(row))
        except Exception:  # noqa: BLE001 - FTS 挂了只少候选，不抛
            pass
        try:
            hit = match_flow(query) if query else ""
            if hit:
                add(_load(hit))
        except Exception:  # noqa: BLE001
            pass
    return cards


def step_candidates(key: str, *, step: int = 0, query: str = "",
                    now: Any = None, limit: int = STEP_SEARCH_K) -> list[dict[str, Any]]:
    """按「步序 + 该步查询」召回候选步骤（P3-3）。

    step 是 1-based「从第几步起看」（0/负数 = 全部）；query 为空 = 不做文本匹配。
    排序：匹配率×连续失败降权 > 来源 tiebreaker（demo>correction>self）> hits > key。
    off_target 卡默认不召回（relevance 安全读侧口径不变）。
    """
    key_str = str(key or "").strip()
    try:
        start = max(0, int(step or 0))
    except (TypeError, ValueError):
        start = 0
    query_str = str(query or "")
    allow_off = _include_off_target(None)
    out: list[dict[str, Any]] = []
    for flow in _candidate_cards(key_str, query_str):
        if not _card_allowed(flow, allow_off):
            continue
        meta = flow.get("meta")
        streak = max(0, _as_int(_meta_dict(meta).get("fail_streak")))
        demote = _demote_factor(streak)
        for idx, row in enumerate(flow.get("steps") or [], 1):
            if not isinstance(row, dict) or idx < start:
                continue
            label = str(row.get("label") or "")
            if not label:
                continue
            ratio = _step_match(label, query_str)
            if query_str and ratio < STEP_MATCH_MIN:
                continue
            score = round((ratio if query_str else 1.0) * demote, 4)
            out.append({"id": "step:%d" % idx, "kind": "step", "step": idx,
                        "ref": label, "label": label,
                        "key": str(flow.get("key") or key_str),
                        "card_key": str(flow.get("key") or key_str),
                        "title": str(flow.get("title") or ""), "score": score,
                        "source": meta_source(meta), "source_rank": source_rank(meta),
                        "fail_streak": streak, "hits": meta_counts(meta)["hits"],
                        "pending": bool(row.get("pending")),
                        "label_match": ratio,
                        "n_ok": int(row.get("ok") or 0),
                        "n_fail": int(row.get("fail") or 0)})
    out.sort(key=lambda item: (-item["score"], item["source_rank"],
                               -item["hits"], item["card_key"], item["step"]))
    return out[:max(1, int(limit or 1))]


def step_best_path(key: str, *, step: int = 0, query: str = "",
                   now: Any = None, limit: int = 1) -> dict[str, Any] | None:
    """step 级首选（best_path 扩展参数的显式入口）：无匹配 → None。"""
    rows = step_candidates(key, step=step, query=query, now=now, limit=limit)
    return rows[0] if rows else None


def read_meta(key: str) -> dict[str, Any] | None:
    """读该 key 的路径统计 meta（卡正文 `## meta` 行）；无统计/坏了 → None。"""
    try:
        flow = _load(str(key or ""))
    except Exception:  # noqa: BLE001 - 读失败 = 无经验
        logger.warning("[bili][pc_flow] meta 读取失败 key=%s", key, exc_info=True)
        return None
    meta = (flow or {}).get("meta")
    return dict(meta) if isinstance(meta, dict) else None


def best_path(key: str, *, now: Any = None, step: int = 0, query: str = "",
              limit: int = 1) -> dict[str, Any] | None:
    """该 key 的高置信首选路径（样本不足/成功率低/过期 → None）。

    向后兼容：不传 step/query 时行为与旧签名完全一致（只走 path_stats 首选路径）。
    传 step/query 时改走 step 级重检索（P3-3）：按「步序 + 该步查询」召回当前任务
    后续步骤，也允许命中另一张更匹配的卡；无匹配则退回旧首选。
    """
    base = None
    if _stats is not None:
        base = _stats.best_path(read_meta(key), now=now)
    if not step and not query:
        return base
    rows = step_candidates(key, step=step, query=query, now=now, limit=limit)
    return rows[0] if rows else base


def best_path_hint(key: str) -> str:
    """≤100 字一行首选提示；无高置信经验 → ""（32a 只产数据源，不改注入点代码）。"""
    if _stats is None:
        return ""
    return _stats.format_best_path_hint(key, meta=read_meta(key))


def iter_flows() -> list[dict[str, Any]]:
    """列出全部流程（本地台账 + 还没落库的内置默认），按更新时间倒序。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if _INDEX is not None:
        try:
            rows = _INDEX.rows(limit=200)
        except Exception:  # noqa: BLE001
            rows = []
        for row in rows:
            if not isinstance(row, dict) or str(row.get("kind") or "") != KIND:
                continue
            flow = _from_row(row)
            if flow is not None:
                out.append(_public(flow))
                seen.add(flow["key"])
    for app in DEFAULT_FLOWS:
        if _key(app) not in seen:
            flow = _default(_key(app))
            if flow is not None:
                out.append(_public(flow))
    out.sort(key=lambda item: str(item.get("updated") or ""), reverse=True)
    return out


def open_flow(app: Any, flow: Any = "") -> dict[str, Any]:
    """按名直开一条流程（只读，不操作电脑、不写库、不新建条目）。

    flow 空 → 应用级条目（pc_flow:<App>）+ 该 App 全部细分流程名；flow 非空 → 该细分条目。
    返回 {ok, key, app, flow, title, rev, ok_count, fail, steps[], notes[], names[], body}；
    找不到时 ok:false + names（便于按已有名字重试）。异常由调用方 fail-open 兜住。
    """
    app_text = str(app or "").strip()
    app_name, app_flow = _split(app_text)
    name = clean_flow_name(flow) or (app_flow if app_text.startswith(KEY_PREFIX) else "")
    if not app_name:
        return {"ok": False, "msg": "没说是哪个 App：先给 App 名（微信/网易云/浏览器…）",
                "key": "", "names": []}
    base = str(match(app_name) or "")
    if base:  # 别名（wechat/finder…）→ 规范 App 名
        app_name = _split(base)[0]
    key = _key(app_name, name)
    try:
        flow_obj = _load(key)
    except Exception:  # noqa: BLE001 - 读失败只退回内置默认
        flow_obj = None
    if flow_obj is None and not name:
        flow_obj = _default(key)
    names = _names(app_name)
    if flow_obj is None:
        return {"ok": False, "key": key, "app": app_name, "flow": name, "names": names,
                "msg": ("库里还没有「%s」这条细分流程：先按它操作一次让它学到，"
                        "或从 names 里选已存在的名字" % name) if name
                       else "库里还没有这个 App 的流程经验：先操作一次让它学到"}
    data = _public(flow_obj) or {}
    return {"ok": True, "key": str(data.get("key") or key), "app": app_name, "flow": name,
            "title": data.get("title") or _title(key), "rev": data.get("rev") or 1,
            "ok_count": data.get("ok") or 0, "fail": data.get("fail") or 0,
            "steps": list(data.get("steps") or []), "notes": list(data.get("notes") or []),
            "names": names, "body": str(data.get("body") or "")}


# ---- 写 ---------------------------------------------------------------------
def _persist(flow: dict[str, Any], push: bool = False) -> None:
    """本地同步写（毫秒级、保证落库）。push 参数仅为旧调用点兼容保留（已无宿主写回）。"""
    if _INDEX is None:  # round12：后端未装配（热重载首轮）→ 不写假行
        logger.warning("[bili][pc_flow] 后端未装配，跳过写回 key=%s",
                       str(flow.get("key") or ""))
        return
    key = str(flow["key"])
    app, sub = _split(key)
    if not sub:  # 应用级 = 索引条目：正文里带一行细分流程名称清单（只名称，省 token）
        try:
            flow["names"] = _names(app)
        except Exception:  # noqa: BLE001 - 清单拼装失败不影响正文/写入
            logger.warning("[bili][pc_flow] 名称清单拼装失败 key=%s", key, exc_info=True)
    body = render_body(flow)
    card_id = int(flow.get("card_id") or _card_id(key))
    flow["card_id"] = card_id
    try:
        _INDEX.put(card_id, bvid="", title=str(flow["title"]), up=HOST_UP, topic=TOPIC,
                   state=STATE, backend="local", doc_id=None, body=body,
                   anchors=(), kind=KIND, key=key)
    except Exception:  # noqa: BLE001 - 写失败只 warning：注入与 pc_* 工具照常
        logger.warning("[bili][pc_flow] 本地 pc_ops 写入失败 key=%s", key, exc_info=True)


def _bump(flow: dict[str, Any], ok: bool, step_label: str, evidence: str, *,
          count_ok: bool = True, correct: bool = False, controls: Any = None,
          seen: str = "", next_hint: str = "", binding: Any = None) -> dict[str, Any]:
    """一次观测 → 新正文：rev+1、成功/失败计数、步骤级成败、证据行（最多 MAX_EVIDENCE）。

    controls/seen 由工具结果里的元素名自动提取（不是语义）：controls 供 note 校验，
    seen 只在出现新的界面判别式时插到 states 头部（mean 留空，等 note 补语义）。
    next_hint（「看到这个界面该点哪里」，只由 AX 可见控件拼出）写到 states 的 next 侧；
    binding（{action,role,name}，pc_ax 给得出才补）补进步骤行供 pc_flow_run 编译。
    失败观测给命中步骤加 step["fail"]；失败且从未走通的动作落一行「禁行」（别再走）。
    """
    updated = {"key": flow["key"], "title": flow["title"], "rev": int(flow.get("rev") or 1) + 1,
               "ok": int(flow.get("ok") or 0) + (1 if ok and count_ok else 0),
               "fail": int(flow.get("fail") or 0) + (0 if ok else 1),
               "updated": _now(), "trigger": flow.get("trigger") or "",
               "steps": [dict(step) for step in flow.get("steps") or []],
               "evidence": list(flow.get("evidence") or []),
               "states": [dict(state) for state in flow.get("states") or []],
               "bans": [dict(ban) for ban in flow.get("bans") or []],
               "notes": [dict(note) for note in flow.get("notes") or []],
               "event": "",
               # 32a/P3-1：路径统计 + 卡片级计数（hits/successes/failures）随写入搬运
               "meta": _bump_counts(flow.get("meta"), ok=ok, count_ok=count_ok,
                                    correct=correct),
               "card_id": flow.get("card_id"), "doc_id": flow.get("doc_id") or ""}
    label = _learnable_step(step_label)  # 坐标/裸按键只进证据，不进步骤
    if label:
        hit = next((step for step in updated["steps"]
                    if isinstance(step, dict) and _same_label(step.get("label"), label)), None)
        if hit is not None:
            if ok:
                hit["ok"] = int(hit.get("ok") or 0) + 1
                hit["pending"] = False  # 走通 = 重绑完成（P3-2）
                _bind_step(hit, binding)  # 只补空字段：已学到的不覆盖
            else:
                hit["fail"] = int(hit.get("fail") or 0) + 1  # 步骤级失败：下次读到就知道这里点不通
        elif ok and len(updated["steps"]) < MAX_STEPS:
            step = _step(label, ok=1)
            _bind_step(step, binding)
            updated["steps"].append(step)  # 只把确实做成功的那一步记成步骤
        elif not ok:
            updated["bans"] = _add_ban(updated["bans"], label)  # 失败且没走通过 ⇒ 落「禁行」行
        if ok:  # 任何一次成功都证明这条路能走 ⇒ 撤销同名禁行（新增步骤分支也要撤）
            updated["bans"] = _drop_bans(updated["bans"], label)
    text = _clean(evidence, 100)
    if text:
        updated["evidence"].append(text + " @ " + updated["updated"])
        del updated["evidence"][:-MAX_EVIDENCE]
    if controls:
        updated["controls"] = [_clean(item, 40) for item in list(controls)[:MAX_CONTROLS]]
    sig = _clean(seen, 80)
    hint = _clean(next_hint, 40)
    if sig:
        row = next((state for state in updated["states"]
                    if isinstance(state, dict) and str(state.get("seen") or "") == sig), None)
        if row is None:
            updated["states"].insert(0, {"seen": sig, "mean": "", "next": hint})
            del updated["states"][MAX_STATES:]
        elif hint and str(row.get("next") or "") != hint:
            row["next"] = hint  # 同一界面（seen 相同）才刷新判别式 next
    return updated


def _event(flow: dict[str, Any], *, ok: bool, correct: bool = False, round_id: str = "",
           prev_ok: int = 0) -> str:
    """事件判定（决定这次要不要重写宿主文档）：fail/correct/milestone 必写；
    first_ok 每轮最多写一次；其余 count_only（只落本地计数/证据）。"""
    key = str(flow.get("key") or "")
    succ = int(flow.get("ok") or 0)
    if not ok:
        return "fail"  # ② 任何 ok:false 失败必写
    if correct:
        return "correct"  # ③ 用户消息纠正必写
    if succ and succ % MILESTONE_EVERY == 0:
        return "milestone"  # ④ 成功计数 5 的整数倍必写
    first = (_ROUND_OK.get(key) != round_id) if round_id else (prev_ok == 0)
    if round_id:
        _ROUND_OK[key] = round_id
        if _ROUND_PUSH.get(key) == round_id:
            return "count_only"  # 同一轮同流程已经写过文档了
    if first:
        if round_id:
            _ROUND_PUSH[key] = round_id
        return "first_ok"  # ① 本轮/该流程首次成功
    return "count_only"


def _record(key: str, ok: bool, step_label: str, evidence: str, *,
            correct: bool = False, count_ok: bool = True, controls: Any = None,
            seen: str = "", next_hint: str = "", binding: Any = None,
            round_id: str = "", note: str = "",
            path_id: str = "", path_kind: str = "macro", path_ref: str = "",
            cost: Any = None, fail_code: str = "", safe: Any = None) -> dict[str, Any] | None:
    """一次观测：本地 SQLite 必写；宿主文档只在事件触发时重写（event 写进返回 dict）。

    round12：后端未装配（插件热重载首轮）→ 直接返回 None，不把「读不到」当成「首次见到」
    再造一条 rev=2 的假记录；note 非空时整句进 notes（语义层），证据行只留摘要。
    """
    key = str(key or "").strip()
    if not key:
        return None
    if _INDEX is None:  # round12：不假装写成功（否则日志 rev=2 而真实行没动）
        logger.warning("[bili][pc_flow] 后端未装配，跳过写回 key=%s", key)
        return None
    try:
        flow = _load(key) or _default(key) or _next_flow(key)
        prev_ok = int(flow.get("ok") or 0)
        updated = _bump(flow, ok, step_label, evidence, count_ok=count_ok,
                        correct=correct, controls=controls, seen=seen,
                        next_hint=next_hint, binding=binding)
        note_text = _clean(note, NOTE_MAX)
        if note_text:  # round12：长句进 notes（≤6 条）；证据最多 6 条会把整句挤丢
            updated["notes"].append({"text": note_text,
                                     "rev": int(updated.get("rev") or 1),
                                     "time": updated.get("updated") or _now()})
            del updated["notes"][:-MAX_NOTES]
        event = _event(updated, ok=ok, correct=correct,
                       round_id=str(round_id or ""), prev_ok=prev_ok)
        updated["event"] = event
        if path_id and _stats is not None:  # 32a：同一次写入顺带更新 `## meta` 行（rev+1）
            try:
                updated["meta"] = _stats.record(
                    updated.get("meta"), path_id=path_id, ok=bool(ok),
                    kind=path_kind or "macro", ref=path_ref or key, cost=cost,
                    fail_code=fail_code, safe=safe,
                    goal=str(updated.get("title") or ""))
            except Exception:  # noqa: BLE001 - 统计失败不影响门控/正文写入
                logger.warning("[bili][pc_flow] 路径统计更新失败 key=%s", key, exc_info=True)
        _persist(updated, push=event != "count_only")
        return _public(updated)
    except Exception:  # noqa: BLE001 - 写库失败只 warning：注入与 pc_* 工具照常
        logger.warning("[bili][pc_flow] 流程经验写回失败 key=%s", key, exc_info=True)
        return None


def record_success(key: str, step_label: str = "", evidence: str = "", *,
                   controls: Any = None, seen: str = "", next_hint: str = "",
                   binding: Any = None, round_id: str = "") -> dict[str, Any] | None:
    """记一次成功：本地必写计数；宿主文档按事件（first_ok/milestone）重写，其余只计数。

    binding={action,role,name} 只在 pc_ax 真给得出时传（步骤行的可执行绑定）；
    next_hint 是「看到该界面该点哪里」，落进 states 的 next 侧供下次判别。
    """
    return _record(key, True, step_label, evidence, controls=controls, seen=seen,
                   next_hint=next_hint, binding=binding, round_id=round_id)


def record_failure(key: str, step_label: str = "", evidence: str = "",
                   *, seen: str = "", next_hint: str = "",
                   round_id: str = "") -> dict[str, Any] | None:
    """记一次失败：fail+1、命中步骤的 fail+1（或落「禁行」行），不改步骤成功计数。"""
    return _record(key, False, step_label, evidence, seen=seen, next_hint=next_hint,
                   round_id=round_id)


def record_correction(key: str, text: str = "", round_id: str = "") -> dict[str, Any] | None:
    """用户在消息里纠正流程：显式事件 → 必写文档（rev+1 + 一条纠正语义，不记成功/失败）。

    round12：纠正整句写进 notes（NOTE_MAX=120、≤6 条），证据行只留 ≤40 字摘要 ——
    以前整句只进证据（100 字截断 + 最多留 6 条），后续成功证据会把纠正挤掉、长句被砍半。
    """
    return _record(key, True, "", "用户纠正：" + _clean(text, 40), correct=True,
                   count_ok=False, round_id=round_id, note=str(text or ""))


# ---- 32a：路径统计写入（episode 结果回流；不动门控事件）---------------------
def record_path(key: str, *, path_id: str, ok: bool, kind: str = "macro",
                ref: str = "", cost: Any = None, fail_code: str = "",
                safe: Any = None, detour: bool = False, now: Any = None,
                goal: str = "", fp: Any = None) -> dict[str, Any] | None:
    """一次 episode 的路径结果 → 更新卡 meta 行（rev+1、同 key 覆盖、不新增行）。

    只动 meta（路径统计），**不改 ok/fail 门控计数、不产生事件**：成功/失败事件仍由
    record_success/record_failure 负责，first_ok 同轮至多 1 次的语义原样保留。
    cost 拿不到时传 None（不臆造 0）；失败只加 n_fail，永不清零 n_ok。
    """
    key_str = str(key or "").strip()
    if not key_str or _stats is None or _INDEX is None:
        return None
    try:
        existing = _load(key_str)
        flow = existing or _default(key_str) or _next_flow(key_str)
        updated = dict(flow)
        # 已有条目 → rev+1；首次新建的条目 rev=1（与 seed 口径一致）
        updated["rev"] = int(flow.get("rev") or 1) + (1 if existing is not None else 0)
        updated["updated"] = _now()
        updated["event"] = "count_only"
        for name in ("steps", "states", "notes"):
            updated[name] = [dict(item) for item in flow.get(name) or []]
        updated["evidence"] = list(flow.get("evidence") or [])
        updated["meta"] = _stats.record(
            flow.get("meta"), path_id=path_id, ok=bool(ok), kind=kind,
            ref=ref or key_str, cost=cost,
            ts=float(now) if now is not None else None,
            fail_code=fail_code, safe=safe, detour=detour,
            goal=goal or str(flow.get("title") or ""), fp=fp)
        _persist(updated)
        return _public(updated)
    except Exception:  # noqa: BLE001 - 写库失败只 warning，统计丢了也不影响工具
        logger.warning("[bili][pc_flow] 路径统计写回失败 key=%s", key_str, exc_info=True)
        return None


def set_safe_explore(key: str, value: bool = True) -> dict[str, Any] | None:
    """标记/取消该 flow 为「幂等或只读」——只有被标记的 flow 才允许被强制探索次优路径。

    默认安全方向：没标记 = 不可强制探索（不可逆/高副作用 flow 永不强制探索）。
    标记同时把已有候选路径置 safe，供 choose_path 的次优路径判定使用。
    """
    key_str = str(key or "").strip()
    if not key_str or _stats is None or _INDEX is None:
        return None
    try:
        existing = _load(key_str)
        flow = existing or _default(key_str) or _next_flow(key_str)
        meta = flow.get("meta") or _stats.empty_meta(goal=str(flow.get("title") or ""))
        meta["safe_explore"] = bool(value)
        for path in list(meta.get("paths") or []):
            if isinstance(path, dict):
                path["safe"] = bool(value)
        updated = dict(flow)
        updated["rev"] = int(flow.get("rev") or 1) + (1 if existing is not None else 0)
        updated["updated"] = _now()
        updated["meta"] = meta
        _persist(updated)
        return _public(updated)
    except Exception:  # noqa: BLE001
        logger.warning("[bili][pc_flow] safe_explore 标记失败 key=%s", key_str, exc_info=True)
        return None


# ---- 语义层（她补一句；控件名校验防编造）------------------------------------
def seen_from_names(names: Any) -> str:
    """控件名 → 界面判别式 seen（只摘元素名，不编造语义）。

    三键齐全（Close / Full Screen / Minimize）是 macOS 已登录主窗口的固定判别式，
    其余取前 3 个不重复控件名。
    """
    items: list[str] = []
    for name in list(names or []):
        text = _clean(name, 30)
        if text and text not in items:
            items.append(text)
    if not items:
        return ""
    low = [item.lower() for item in items]
    if all(word in low for word in _WIN_THREE):
        return "Close/Full Screen/Minimize 三键"
    return "/".join(items[:3])


def quoted_names(note: Any) -> list[str]:
    """note 里「」/引号括起来的候选控件名（只校验这些，自由文字不限制）。"""
    return [match.group(1).strip() for match in _QUOTED.finditer(str(note or ""))
            if match.group(1).strip()]


def validate_note(note: Any, allowed: Any) -> tuple[bool, str]:
    """校验：note 引号内控件名必须 ⊆ 最近控件树的控件名；返回 (ok, 第一个未知名)。"""
    allowed_set = {str(item).strip() for item in list(allowed or []) if str(item).strip()}
    for token in quoted_names(note):
        if token not in allowed_set:
            return False, token
    return True, ""


def add_note(key: str, note: Any, flow: str = "") -> dict[str, Any] | None:
    """语义层落库：note 追加进该流程的 notes（≤6，带 rev/时间）并把语义挂到最近 states.mean；
    合法 note ⇒ verified=true。调用方必须先过 validate_note（本函数不做校验）。

    round11：flow 非空 → 写 `pc_flow:<App>/<flow>` 那条细分流程（库里没有就新建 rev=1、
    继承应用级触发语、步骤为空、不复制旧步骤，避免互相污染）；note 只写细分行 ⇒ 应用级 rev
    不变（分别修改优化）。flow 非法/为空 → 退回应用级行为（fail-open）。
    """
    key = str(key or "").strip()
    # round9：60→120。坐标契约这类语义一条就要 100+ 字，60 字截断会把知识砍成半句
    #（线上库里「截图工具坐标是整屏逻辑坐标的一半…clicl」就是被截断的坏知识）。
    text = _clean(note, NOTE_MAX)
    if not key or not text:
        return None
    if _INDEX is None:  # round12：后端未装配时既读不到也写不了 → None（入口映射成 ok:false）
        logger.warning("[bili][pc_flow] 后端未装配，跳过写回 key=%s", key)
        return None
    app, cur = _split(key)
    name = clean_flow_name(flow) or cur  # 非法 flow 名 → 退回当前 key 的形态（应用级）
    key = _key(app, name)
    try:
        existing = _load(key)
        created = False
        if existing is not None:
            flow_obj = existing
        elif name:  # 新建细分流程：rev=1（继承应用级触发语，不复制旧步骤）
            try:
                app_flow = _load(_key(app)) or _default(_key(app)) or {}
            except Exception:  # noqa: BLE001 - 取应用级失败就用默认触发语
                app_flow = {}
            flow_obj = _next_flow(key, trigger=str((app_flow or {}).get("trigger") or ""))
            created = True
        else:
            flow_obj = _default(key) or _next_flow(key)
        if created:
            updated = flow_obj  # 新建即 rev=1（note 就是它的第一条内容）
        else:
            updated = _bump(flow_obj, True, "", "", count_ok=False)  # rev+1，不加成功/失败计数
        updated["notes"].append({"text": text, "rev": int(updated.get("rev") or 1),
                                 "time": updated.get("updated") or _now()})
        del updated["notes"][:-MAX_NOTES]
        states = updated.get("states") or []
        if states and isinstance(states[0], dict):  # seen 自动提取；mean 只放短判别句（≤40）
            states[0]["mean"] = _clean(text, 40)
        updated["event"] = "correct"  # 语义补注 = 显式事件，必写宿主文档
        _persist(updated)
        if name:  # 细分流程新增/更新后刷新应用级索引的名称清单（rev 不变）
            _sync_names(app)
        return _public(updated)
    except Exception:  # noqa: BLE001 - 写库失败只 warning
        logger.warning("[bili][pc_flow] 语义补注写回失败 key=%s", key, exc_info=True)
        return None


def seed_defaults() -> int:
    """把内置已知流程落进 pc_ops 库（本地同步、宿主后台）；已有记录的跳过，返回新写条数。"""
    written = 0
    for app in DEFAULT_FLOWS:
        key = _key(app)
        try:
            if _load(key) is not None:
                continue
            spec = DEFAULT_FLOWS[app]
            _persist(_next_flow(key, steps=spec.get("steps") or (),
                               trigger=spec.get("trigger") or "",
                               source=SOURCE_DEMO))
            written += 1
        except Exception:  # noqa: BLE001 - 种子失败不影响后续使用（内置默认仍可用）
            logger.warning("[bili][pc_flow] 内置流程落库失败 key=%s", key, exc_info=True)
    return written

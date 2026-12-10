"""记忆联动通道（P3）：纯 stdlib 访问记忆插件 /external/v1/*（remember / recall）。

契约真源（本机记忆插件只读核对 + 2026-12-09 只读实测联调，未改其任何源码；file:line 见 docs/memory-linkage.md）：
- 端点白名单 core/external_api.py:100-112（共 11 个端点；本模块只用 /external/v1/remember 与 recall）。
- 鉴权头优先级 core/external_api.py:589-615：
  X-Memory-Api-Key -> X-API-Key -> Authorization: Bearer <key>；
  调度入口 core/external_api.py:4697-4702 按同一优先级取 key。
- 默认监听端口 core/external_api.py:117（DEFAULT_LISTEN_PORT = 18765）；开关/地址/限流配额来自记忆插件
  _conf_schema.json 的 "external_api" 段，以及 memory_companion.db 的 external_api_keys 表（每把 key 独立配额）。
- remember 校验 core/external_api.py:1853-2023：idempotency_key 必填 4–128 字符（请求体字段或
  Idempotency-Key 头，:1866-1875）；content 截 2000（:1877-1882）；memory_type 白名单 :51-67
  （非法值静默归一成 explicit_memory，:1947-1949）；durability 合法值 :49
  （ephemeral/short/normal/durable，非法归一 normal）；importance 夹 0.1–0.9；confidence 夹 0.3–1.0；
  source_harness 截 60 并转小写。
- recall 校验 core/external_api.py:1685-1756：query 必填并截 500；top_k 夹在 1..min(key.max_results_cap,50)
  （:1697-1702）；format 仅 structured/prompt/both（:50、:1741-1744）；结果序列化 :1758-1851。
- 成功响应由调度层统一加 success=true（:4955 / :5087 / :5213）：
  recall -> {"success": true, "ok": true, "format", "count", "key_prefix", "applied_filters",
             "results": [...], "rate_limit_remaining"}
    results 每项 :1826-1849（id/memory_type/content/scope/visibility/persona_id/importance/confidence/
    durability/tags/occurred_at/created_at/score/reason [+evidence]）
  remember -> {"success": true, "ok": true, "memory_id", "replayed", "deduplicated", "redacted",
               "scope", "visibility", "durability", "review_status", "source_harness", "key_prefix"
               [, "write_rate_limit_remaining"]}
- 错误响应统一形状 core/external_api.py:4557-4574：
  {"ok": false, "success": false, "code", "error": {"code", "message"}, "message"}；常见：
  401 invalid_api_key；403 external_api_disabled / loopback_only / insufficient_scope / forbidden_*；
  422 missing_query / missing_content / idempotency_key_required / invalid_format / invalid_scope /
      scope_conflict / user_conflict / group_conflict / persona_id_required / user_id_required 等；
  429 rate_limited（Retry-After 头 + retry_after/bucket 字段）；
  503 store_unavailable；500 remember_failed / recall_failed；404 not_found。
- 限流：读/写两个独立令牌桶（core/external_api.py:4795-4835），默认 60 rpm 读、20 rpm 写，按 key 配额。

本模块禁止 import astrbot / 记忆插件 / 生活插件；只用 urllib.request + json + typing。
全部 fail-soft：未启用/缺 key/超时/非 2xx/JSON 坏/HTTP 200 但 ok=false -> False/[] 并记一条 logger，
绝不把异常抛到工具执行路径；最近一次失败原因由 last_error() 返回（只读诊断，绝不回显 key）。

记忆减负（memory.detail_level / memory.max_items）：
- summary（默认）：remember 正文经 summarize() 压到 ≤120 字，只留「目标一句话 + 结果成败 +
  一句关键事实」，不写逐步动作、不写整段对话；recall 只取 ≤max_items 条（默认 5）。
- full：按原文写入（≤2000 字），仅排障用；off：读写都关，零网络请求。
"""

from __future__ import annotations

import hashlib
import json
import socket
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from pc_plugin import cfg
from pc_plugin.log import get_logger

log = get_logger(__name__)

#: 记忆插件外部 API 默认回环基址（其 _conf_schema.json external_api.listen_port 默认 18765）。
DEFAULT_BASE_URL = "http://127.0.0.1:18765"
REMEMBER_PATH = "/external/v1/remember"
RECALL_PATH = "/external/v1/recall"
#: 写入来源标签（契约 source_harness，≤60，服务端会转小写）。
SOURCE_HARNESS = "pc_companion"
#: 记忆插件每把 key 的 max_results_cap 默认 20（契约上限 50）：本插件对外承诺 recall 绝不超过 20 条。
MAX_TOP_K = 20
DEFAULT_TOP_K = 5
#: 契约上限（core/external_api.py:1877 content 截 2000 / :1690 query 截 500）。
MAX_CONTENT_CHARS = 2000
MAX_QUERY_CHARS = 500
#: 记忆写入粒度（memory.detail_level）：off=读写都关；summary=只写要点；full=按原文（仅排障）。
DETAIL_OFF = "off"
DETAIL_SUMMARY = "summary"
DETAIL_FULL = "full"
DETAIL_LEVELS = (DETAIL_OFF, DETAIL_SUMMARY, DETAIL_FULL)
#: summary 粒度下写入正文的硬上限：目标一句话 + 结果成败 + 一句关键事实。
SUMMARY_MAX_CHARS = 120
#: 单次 recall 条数上限的默认值（memory.max_items）与钳制区间。
DEFAULT_MAX_ITEMS = 5
MAX_MAX_ITEMS = MAX_TOP_K
#: 幂等键契约（core/external_api.py:1866-1875）：4–128 字符，请求体字段或 Idempotency-Key 头。
MIN_IDEMPOTENCY_KEY_CHARS = 4
MAX_IDEMPOTENCY_KEY_CHARS = 128
#: memory_type 白名单里的合法值（core/external_api.py:51-67）。
#: 注意：参考客户端用的 "self_action" **不在**该白名单，服务端会静默归一成 explicit_memory；
#: 本插件显式写 "event"，语义是「工具执行成功这件客观事件」。
MEMORY_TYPE = "event"
#: durability 合法值（core/external_api.py:49）：ephemeral / short / normal / durable。
DURABILITY = "normal"
#: 鉴权头：契约优先级 X-Memory-Api-Key -> X-API-Key -> Bearer（core/external_api.py:589-615）。
#: 本模块发「专用头 X-API-Key + Authorization: Bearer」两把（同值），既走新版首选通道，
#: 也兼容只认 Bearer 的旧版记忆插件；专用头在服务端优先，不会被宿主的 Authorization 干扰。
AUTH_PRIMARY_HEADER = "X-API-Key"

_WARNED: Dict[str, bool] = {}
_LAST_ERROR: Optional[Dict[str, Any]] = None

#: 失败码 -> 人读提示（错误体 code 字段，core/external_api.py:4557-4574）。
_ERROR_HINTS: Dict[str, str] = {
    "invalid_api_key": "API Key 缺失/无效/已撤销（401）；请在记忆插件面板重新创建并填入 memory.api_key",
    "insufficient_scope": "该 API Key 缺少所需 read/write 权限（403）",
    "forbidden_scope": "该 API Key 不允许此 scope（403）",
    "forbidden_persona": "该 API Key 不允许此人设（403）",
    "forbidden_user": "该 API Key 不允许此用户（403）",
    "external_api_disabled": "记忆插件未启用外部记忆接口（external_api.enabled=false，403）",
    "loopback_only": "记忆插件只允许本机回环地址访问（403）",
    "rate_limited": "被记忆插件限流（429，读写配额独立）",
    "store_unavailable": "记忆库暂时不可用（503）",
    "not_found": "接口路径或记忆不存在（404）",
    "missing_query": "query 为空（422）",
    "missing_content": "content 为空（422）",
    "idempotency_key_required": "idempotency_key 缺失或长度不在 4–128（422）",
    "idempotency_conflict": "同一 idempotency_key 已用于不同内容（409）",
    "invalid_format": "format 只能是 structured/prompt/both（422）",
    "response_rejected": "HTTP 200 但响应 ok/success 不为 true（被拒绝或契约不符）",
    "response_malformed": "HTTP 200 但 JSON 体缺 results/结构不符",
}

#: 错误码 -> 分类（供日志/面板按类处理；测试覆盖分类稳定性）。
_CODE_CATEGORY: Dict[str, str] = {
    "invalid_api_key": "auth",
    "insufficient_scope": "forbidden",
    "forbidden_scope": "forbidden",
    "forbidden_persona": "forbidden",
    "forbidden_user": "forbidden",
    "external_api_disabled": "disabled",
    "loopback_only": "forbidden",
    "rate_limited": "rate_limited",
    "store_unavailable": "unavailable",
    "not_found": "not_found",
    "idempotency_conflict": "conflict",
    "response_rejected": "protocol",
    "response_malformed": "protocol",
}

_VALIDATION_PREFIXES = (
    "missing_", "invalid_", "idempotency_key_required",
    "scope_conflict", "user_conflict", "group_conflict",
    "persona_id_required", "user_id_required", "group_id_required",
)


# ---------------------------------------------------------------------------
# 配置读取（只读；永远不返回/记录 api_key 明文）
# ---------------------------------------------------------------------------
def _cfg(key: str, default: Any) -> Any:
    try:
        return cfg.get(key, default)
    except Exception:  # noqa: BLE001 - 配置层异常也不得中断调用方
        return default


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def enabled() -> bool:
    """记忆联动开关（只读 memory.enabled；真却缺 key 时仍按未就绪降级）。"""
    return _as_bool(_cfg("memory.enabled", False))


def base_url() -> str:
    """外部 API 基址（origin，去掉尾部 /；容忍误填 .../external/v1；非法/空 -> 默认回环地址）。"""
    value = str(_cfg("memory.base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).strip()
    if not value:
        return DEFAULT_BASE_URL
    value = value.rstrip("/")
    # openapi.json 的 server 前缀是 <origin>/external/v1；用户可能整段贴进来。
    # 这里剥掉它，避免拼成 /external/v1/external/v1/recall。
    if value.lower().endswith("/external/v1"):
        value = value[: -len("/external/v1")].rstrip("/")
    return value or DEFAULT_BASE_URL


def api_key() -> str:
    """API Key 明文（仅用于请求头）；空串 = 未配置。绝不写日志/摘要。"""
    return str(_cfg("memory.api_key", "") or "").strip()


def timeout_seconds() -> float:
    """单次请求超时（秒）；默认 3，夹在 0.05–30 防止配置把工具路径拖死。"""
    try:
        value = float(_cfg("memory.timeout_seconds", 3))
    except (TypeError, ValueError):
        value = 3.0
    return max(0.05, min(30.0, value))


def detail_level() -> str:
    """写入粒度 off/summary/full；缺失/非法一律回 summary（宁可少写，不写流水账）。"""
    raw = str(_cfg("memory.detail_level", DETAIL_SUMMARY) or "").strip().lower()
    return raw if raw in DETAIL_LEVELS else DETAIL_SUMMARY


def max_items() -> int:
    """单次 recall 最多返回多少条（memory.max_items，默认 5，钳在 1–20）。"""
    try:
        value = int(_cfg("memory.max_items", DEFAULT_MAX_ITEMS))
    except (TypeError, ValueError):
        value = DEFAULT_MAX_ITEMS
    return max(1, min(MAX_MAX_ITEMS, value))


def ready() -> bool:
    """真正可发请求：开关开 + 基址 + key 都在。"""
    return enabled() and bool(base_url()) and bool(api_key())


def config_summary() -> Dict[str, Any]:
    """给面板/日志用的只读摘要；只报「key 是否已配置」，绝不回显明文。"""
    return {
        "enabled": enabled(),
        "ready": ready(),
        "base_url": base_url(),
        "api_key_configured": bool(api_key()),
        "timeout_seconds": timeout_seconds(),
        "source_harness": SOURCE_HARNESS,
        "remember_path": REMEMBER_PATH,
        "recall_path": RECALL_PATH,
        "max_top_k": MAX_TOP_K,
        "detail_level": detail_level(),
        "max_items": max_items(),
    }


def mask_key() -> str:
    """key 形状提示（只给运维判断配没配，不暴露任何字符）。"""
    return "<KEY>" if api_key() else ""


# ---------------------------------------------------------------------------
# 失败分类（只读诊断；不抛异常、不回显 key）
# ---------------------------------------------------------------------------
def classify_error(status: int, data: Any) -> Dict[str, Any]:
    """把「HTTP 状态 + 契约错误体」收敛成稳定的失败描述（供日志/面板/测试）。

    返回值字段：status / code / category / message / retry_after / hint。
    错误体真源：core/external_api.py:4557-4574（ok/success/code/error{code,message}/message）。
    """
    payload = data if isinstance(data, dict) else {}
    err = payload.get("error")
    err = err if isinstance(err, dict) else {}
    code = str(payload.get("code") or err.get("code") or "").strip()
    message = str(payload.get("message") or err.get("message") or "").strip()
    retry_after: Optional[float] = None
    raw_retry = payload.get("retry_after")
    if raw_retry is not None:
        try:
            retry_after = float(raw_retry)
        except (TypeError, ValueError):
            retry_after = None
    if not code:
        code = ("http_%d" % int(status)) if status else "no_response"
    category = _CODE_CATEGORY.get(code)
    if category is None:
        if code.startswith("http_5") or code in {"remember_failed", "recall_failed"}:
            category = "server"
        elif code.startswith("http_4"):
            category = "http"
        elif code.startswith(_VALIDATION_PREFIXES):
            category = "validation"
        else:
            category = "unknown"
    hint = _ERROR_HINTS.get(code) or ("HTTP %d%s" % (status, ("：" + message[:120]) if message else "")
                                     if status else "无响应")
    if code == "rate_limited" and retry_after is not None:
        hint = "%s，建议 %.1fs 后重试" % (hint, retry_after)
    return {
        "status": int(status or 0),
        "code": code,
        "category": category,
        "message": message[:300],
        "retry_after": retry_after,
        "hint": hint,
    }


def last_error() -> Optional[Dict[str, Any]]:
    """最近一次记忆通道失败（成功会清空）；无失败返回 None。只读、可直接进日志。"""
    return dict(_LAST_ERROR) if _LAST_ERROR else None


def _record_failure(op: str, info: Dict[str, Any]) -> Dict[str, Any]:
    global _LAST_ERROR
    _LAST_ERROR = {"op": op, **info}
    return info


def _warn_once(category: str, message: str, *args: Any) -> None:
    """同一类失败每个进程只 warn 一次，避免每次工具调用刷屏。"""
    if _WARNED.get(category):
        log.debug(message, *args)
        return
    _WARNED[category] = True
    log.warning(message, *args)


def _fail_http(op: str, status: int, data: Any) -> Dict[str, Any]:
    """非 2xx / 契约拒绝：记录 + 只 warn 一次。返回失败描述。"""
    info = classify_error(status, data)
    _record_failure(op, info)
    _warn_once("%s:%s:%s" % (op, status, info["code"]),
               "[memory] %s未成功（%s），按无记忆降级：%s",
               op, info["code"] or status, info["hint"])
    return info


def _fail_transport(op: str, exc: Exception) -> Dict[str, Any]:
    """网络/超时异常：记录 + 只 warn 一次。返回失败描述。"""
    timed_out = isinstance(exc, (TimeoutError, socket.timeout))
    info = {
        "status": 0,
        "code": "transport_timeout" if timed_out else "transport_error",
        "category": "transport",
        "message": type(exc).__name__,
        "retry_after": None,
        "hint": "请求超时，按无记忆降级" if timed_out else "连不上记忆插件外部 API，按无记忆降级",
    }
    _record_failure(op, info)
    _warn_once("%s:%s" % (op, info["code"]),
               "[memory] %s请求失败（%s），按无记忆降级", op, info["code"])
    log.debug("[memory] %s transport error", op, exc_info=True)
    return info


def _response_ok(data: Any) -> bool:
    """成功判定：新契约同时带 ok/success=true；旧版只有 ok。任一明确 false 即失败。"""
    if not isinstance(data, dict) or not data:
        return False
    if data.get("ok") is False or data.get("success") is False:
        return False
    return data.get("ok") is True or data.get("success") is True


# ---------------------------------------------------------------------------
# 传输层（单次 POST JSON；所有失败都收敛成状态/空 dict）
# ---------------------------------------------------------------------------
def _decode(raw: bytes) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


#: 不走环境代理：记忆接口只在本机回环，宿主进程若带 http_proxy 也不能被劫走。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _post(path: str, payload: Dict[str, Any]) -> "tuple[int, Dict[str, Any]]":
    """POST 一次；非 2xx 也返回 (status, body)，网络异常向上抛给调用方 fail-soft。

    用 urllib.request 而非第三方库：本插件配置零依赖，记忆通道也不能给宿主加依赖。
    """
    url = base_url() + path
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    key = api_key()
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            # 契约首选专用头（X-Memory-Api-Key -> X-API-Key -> Bearer 中第二位）；
            # 同时带 Bearer 以兼容旧版记忆插件。
            AUTH_PRIMARY_HEADER: key,
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        },
    )
    try:
        with _OPENER.open(request, timeout=timeout_seconds()) as response:
            status = int(getattr(response, "status", 0) or response.getcode() or 0)
            raw = response.read()
    except urllib.error.HTTPError as exc:  # 非 2xx：HTTPError 本身也是响应
        status = int(getattr(exc, "code", 0) or 0)
        try:
            raw = exc.read()
        finally:
            exc.close()
    return status, _decode(raw)


# ---------------------------------------------------------------------------
# 对外能力
# ---------------------------------------------------------------------------
def _idempotency_key(content: str, dedupe_key: Optional[str]) -> str:
    """幂等键：调用方给了就规整到契约要求的 4–128 字符，没给就用内容哈希（同文重放）。"""
    raw = str(dedupe_key or "").strip()
    if MIN_IDEMPOTENCY_KEY_CHARS <= len(raw) <= MAX_IDEMPOTENCY_KEY_CHARS:
        return raw
    seed = "pc_companion|" + (raw if raw else content)
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def summarize(text: Any, limit: int = SUMMARY_MAX_CHARS) -> str:
    """把任意正文压成「一句要点」：折叠空白、≤limit 字、优先在句末标点截断。

    只保留最开头的信息（调用方按「目标 + 成败 + 关键事实」顺序拼），
    不保留多行步骤流水；这是 memory.detail_level=summary 的唯一压缩口径。
    """
    raw = str(text or "")
    first = ""
    for line in raw.splitlines():  # 多行正文只取第一行：逐步动作/整段对话在后续行，一律丢弃
        if line.strip():
            first = line
            break
    value = " ".join((first or raw).split())
    if not value:
        return ""
    limit = max(16, int(limit))
    if len(value) <= limit:
        return value
    head = value[:limit]
    for idx in range(len(head) - 1, max(0, limit // 2), -1):
        if head[idx] in "。！？；.;!?":
            return head[: idx + 1]
    return head[: limit - 1] + "…"


def compose_memory(goal: Any, ok: bool, fact: Any = "", *,
                   steps: Optional[List[str]] = None,
                   level: Optional[str] = None) -> str:
    """按「目标一句话 + 结果成败 + 一句关键事实」拼记忆正文。

    summary（默认）：只写这三项，正文 ≤ SUMMARY_MAX_CHARS，步骤一律丢弃；
    full：额外附 steps（仅排障/回看用，生产默认不写）；off：返回空串。
    level 省略时读 memory.detail_level。
    """
    name = str(level or detail_level() or DETAIL_SUMMARY).strip().lower()
    if name not in DETAIL_LEVELS:
        name = DETAIL_SUMMARY
    if name == DETAIL_OFF:
        return ""
    goal_text = summarize(goal, 60)
    fact_text = summarize(fact, 60)
    parts: List[str] = []
    if goal_text:
        parts.append("目标：%s" % goal_text)
    parts.append("结果：%s" % ("成功" if ok else "失败"))
    if fact_text:
        parts.append("关键：%s" % fact_text)
    body = "；".join(parts)
    if name == DETAIL_FULL:
        extras = [summarize(step, 80) for step in (steps or []) if summarize(step, 80)]
        if extras:
            body += "；步骤：" + " / ".join(extras)
        return body[:MAX_CONTENT_CHARS]
    return summarize(body, SUMMARY_MAX_CHARS)


def remember(content: str, *, importance: Optional[float] = None,
             dedupe_key: Optional[str] = None,
             memory_type: Optional[str] = None) -> bool:
    """写一条记忆；成功 True，任何未配置/失败 False（绝不抛异常）。

    content 会截到契约上限 2000 字符；source_harness 固定 pc_companion；durability=normal。
    幂等键保证同一内容重复调用不会在记忆库堆重复条目（服务端回 replayed/deduplicated）。
    memory_type 默认 event（已证合法）；调用方按 memory_boundary.MEMORY_TYPE_MAP 显式传入，
    若服务端 422 拒绝该类型，用已证合法的 event 单次回落（不换键、不循环重试）。
    """
    global _LAST_ERROR
    if not enabled():
        return False
    level = detail_level()
    if level == DETAIL_OFF:
        log.debug("[memory] detail_level=off，写入跳过")
        return False
    if not ready():
        _warn_once("not_ready", "[memory] 记忆联动未就绪（memory.base_url / memory.api_key），写入跳过")
        return False
    text = str(content or "").strip()
    if not text:
        log.debug("[memory] 空内容，写入跳过")
        return False
    # 记忆减负：summary（默认）只写要点，长正文/逐步动作用 summarize 压到 ≤120 字。
    text = summarize(text) if level == DETAIL_SUMMARY else text[:MAX_CONTENT_CHARS]
    mtype = str(memory_type or "").strip() or MEMORY_TYPE
    payload: Dict[str, Any] = {
        "content": text,
        "idempotency_key": _idempotency_key(text, dedupe_key),
        "memory_type": mtype,
        "source_harness": SOURCE_HARNESS,
        "durability": DURABILITY,
    }
    if importance is not None:
        try:
            payload["importance"] = max(0.1, min(0.9, float(importance)))
        except (TypeError, ValueError):
            pass
    try:
        status, data = _post(REMEMBER_PATH, payload)
    except Exception as exc:  # noqa: BLE001 - 工具路径不许被记忆通道拖崩
        _fail_transport("记忆写入", exc)
        return False
    if status == 422 and mtype != MEMORY_TYPE:
        # 服务端版本不认该 memory_type：用已证合法的 event 单次回落（同一幂等键，不换键）。
        payload["memory_type"] = MEMORY_TYPE
        mtype = MEMORY_TYPE
        try:
            status, data = _post(REMEMBER_PATH, payload)
        except Exception as exc:  # noqa: BLE001
            _fail_transport("记忆写入", exc)
            return False
    if status != 200 or not data:
        _fail_http("记忆写入", status, data)
        return False
    if not _response_ok(data):
        _fail_http("记忆写入", status, {"ok": False, "code": "response_rejected"})
        return False
    _LAST_ERROR = None
    log.info("[memory] 已写记忆 memory_id=%s type=%s chars=%d replay=%s dedup=%s",
             str(data.get("memory_id") or ""), mtype, len(text),
             bool(data.get("replayed")), bool(data.get("deduplicated")))
    return True


def recall(query: str, *, top_k: int = DEFAULT_TOP_K) -> List[Dict[str, Any]]:
    """读相关记忆；无配置/无命中/失败一律 []（绝不抛异常）。

    top_k 夹在 1–20：契约按 key.max_results_cap 截断（默认 20、上限 50），本插件对外承诺绝不超过 20。
    请求 format=structured，响应 results 在顶层（契约 :5087 包 success=true 后仍平铺）。
    """
    global _LAST_ERROR
    if not enabled():
        return []
    if detail_level() == DETAIL_OFF:
        log.debug("[memory] detail_level=off，读取跳过")
        return []
    if not ready():
        _warn_once("not_ready_recall", "[memory] 记忆联动未就绪（memory.base_url / memory.api_key），读取跳过")
        return []
    text = str(query or "").strip()[:MAX_QUERY_CHARS]
    if not text:
        return []
    try:
        limit = int(top_k)
    except (TypeError, ValueError):
        limit = DEFAULT_TOP_K
    limit = max(1, min(MAX_TOP_K, limit, max_items()))
    payload: Dict[str, Any] = {"query": text, "top_k": limit, "format": "structured"}
    try:
        status, data = _post(RECALL_PATH, payload)
    except Exception as exc:  # noqa: BLE001
        _fail_transport("记忆读取", exc)
        return []
    if status != 200 or not data:
        _fail_http("记忆读取", status, data)
        return []
    if not _response_ok(data):
        _fail_http("记忆读取", status, {"ok": False, "code": "response_rejected"})
        return []
    rows = data.get("results")
    if not isinstance(rows, list):
        # format=prompt 时契约合法地不返回 results：按无结果处理，不算失败。
        if data.get("format") in {"prompt", "both"}:
            _LAST_ERROR = None
            return []
        _fail_http("记忆读取", status, {"ok": False, "code": "response_malformed"})
        return []
    _LAST_ERROR = None
    out: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        content = str(row.get("content") or "").strip()
        if not content:
            continue
        tags = row.get("tags")
        out.append({
            "memory_id": str(row.get("id") or ""),
            "memory_type": str(row.get("memory_type") or ""),
            "content": content,
            "scope": str(row.get("scope") or ""),
            "persona_id": str(row.get("persona_id") or ""),
            "score": row.get("score") if isinstance(row.get("score"), (int, float)) else None,
            "importance": row.get("importance") if isinstance(row.get("importance"), (int, float)) else None,
            "confidence": row.get("confidence") if isinstance(row.get("confidence"), (int, float)) else None,
            "durability": str(row.get("durability") or ""),
            "tags": [str(t) for t in tags if str(t).strip()][:16] if isinstance(tags, list) else [],
            "occurred_at": str(row.get("occurred_at") or ""),
            "created_at": str(row.get("created_at") or ""),
            "reason": str(row.get("reason") or ""),
        })
        if len(out) >= limit:
            break
    return out


def reset_state() -> None:
    """清空「同类失败只 warn 一次」状态与 last_error（测试/重载用，幂等）。"""
    global _LAST_ERROR
    _WARNED.clear()
    _LAST_ERROR = None


__all__ = [
    "DEFAULT_BASE_URL", "REMEMBER_PATH", "RECALL_PATH", "SOURCE_HARNESS",
    "MAX_TOP_K", "DEFAULT_TOP_K", "MEMORY_TYPE", "DURABILITY",
    "MAX_CONTENT_CHARS", "MAX_QUERY_CHARS",
    "DETAIL_OFF", "DETAIL_SUMMARY", "DETAIL_FULL", "DETAIL_LEVELS",
    "SUMMARY_MAX_CHARS", "DEFAULT_MAX_ITEMS", "MAX_MAX_ITEMS",
    "detail_level", "max_items", "summarize", "compose_memory",
    "MIN_IDEMPOTENCY_KEY_CHARS", "MAX_IDEMPOTENCY_KEY_CHARS", "AUTH_PRIMARY_HEADER",
    "enabled", "ready", "base_url", "api_key", "timeout_seconds",
    "config_summary", "mask_key", "classify_error", "last_error",
    "remember", "recall", "reset_state",
]

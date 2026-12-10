"""自带面板的数据层（纯 stdlib；本模块不得 import astrbot）。

页面：views/panel/index.html（宿主把本插件根目录下的 views/<name>/index.html 识别为插件页面）。

数据接口（两条只读 GET；由 main.py 用 getattr 守卫注册，路由与 methods 一旦定下不再改动）：
    /astrbot_plugin_pc_companion/panel/overview
    /astrbot_plugin_pc_companion/panel/items?kind=audit|shots&limit=50

响应信封（与生活插件面板同一口径）：
    {"status": "ok", "data": {...}}
    {"status": "error", "code": "...", "message": "...", "data": {}}

鉴权是**插件侧二次门禁**：宿主 transport 层已用 require_plugin_scope 保证只有 dashboard
登录用户能打到 handler（plugins.py:406），本模块再判定「当前身份是否属于 AstrBot 管理员」：
  1) session：request.username 非空；
  2) admin：用户名命中宿主管理员标识即放行。宿主管理员 = 全局配置 dashboard.username
     （仪表盘唯一账号）+ admins_id（「访问控制 → 管理员 → 管理员 ID」）；由 main.py 注入
     读配置的 getter，本模块不 import astrbot；
  3) 可选扩展名单 admin.panel_user_ids 默认空串，只做加法，**不因空而拒绝宿主管理员**；
  4) 宿主管理员身份读不到时 fail-closed（admin_identity_unavailable）。
不混用本插件 chat 侧 safety.admin_qq_ids（两者身份空间不同）。

数据根一律走 pc_plugin/paths.py，绝不读取生活插件目录；目录/文件缺失时返回空值而不抛错。
"""

from __future__ import annotations

import heapq
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import cfg, paths, round_usage
from .log import get_logger

log = get_logger(__name__)

PLUGIN_NAME = paths.PLUGIN_NAME
ROUTE_OVERVIEW = "/" + PLUGIN_NAME + "/panel/overview"
ROUTE_ITEMS = "/" + PLUGIN_NAME + "/panel/items"

AUDIT_FILENAME = "audit.jsonl"
LAST_ERROR_FILENAME = "last_error.json"
#: 可选扩展名单（dashboard 用户名，逗号分隔）；默认空 = 只认宿主管理员。
ADMIN_IDS_KEY = "admin.panel_user_ids"
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
ITEM_KINDS = ("audit", "shots")

DEFAULT_LIMIT = 50
MIN_LIMIT = 1
MAX_LIMIT = 200

#: 进程内「最近一次错误」；main.py 注册失败等边界可调用 note_error() 写入。
_LAST_ERROR: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------- 时间/配置工具


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def _ts_text(value: Any) -> str:
    """把 ts（秒/毫秒时间戳或字符串）转成可读时间串；不抛异常。"""
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    stamp = float(value)
    if stamp > 1e12:  # 毫秒
        stamp /= 1000.0
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp))
    except (OSError, OverflowError, ValueError):
        return str(value)


def _ts_key(value: Any) -> Tuple[int, Any]:
    """排序键：数值时间戳按数值排，其余按字符串排（同组类型一致，不抛 TypeError）。"""
    if isinstance(value, bool):
        return (0, str(value))
    if isinstance(value, (int, float)):
        stamp = float(value)
        return (1, stamp / 1000.0 if stamp > 1e12 else stamp)
    text = str(value or "")
    try:
        return (1, float(text))
    except ValueError:
        return (0, text)


def _config_lookup(config: Any, dotted_key: str) -> Any:
    """在原始配置 mapping 里按点号键取值，同时支持嵌套 dict 与扁平点号键。"""
    if not hasattr(config, "get"):
        return None
    try:
        if dotted_key in config:
            return config[dotted_key]
    except TypeError:
        pass
    node: Any = config
    for part in dotted_key.split("."):
        if not hasattr(node, "get"):
            return None
        try:
            if part not in node:
                return None
            node = node[part]
        except TypeError:
            return None
    return node


def parse_admin_ids(raw: Any) -> List[str]:
    """解析 admin.panel_user_ids：字符串按中英文逗号/分号分隔，也接受 list。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts: List[str] = raw.replace(";", ",").replace("，", ",").split(",")
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(item) for item in raw]
    else:
        parts = [str(raw)]
    return [part.strip() for part in parts if str(part).strip()]


def parse_host_admins(config: Any) -> List[str]:
    """从 AstrBot 全局配置映射提取权威管理员标识（去重、保序，读不到给空列表）。

    来源（AstrBot 4.30 宿主配置）：
      1) dashboard.username —— 仪表盘唯一账号，登录用户名与 JWT username 的真源
         （auth_service.py:297,316,454-462）；
      2) admins_id —— 顶层「访问控制 → 管理员 → 管理员 ID」列表（默认 ["astrbot"]，
         default.py:247 / 4743-4752）；这是 chat 身份空间，仅按字符串相等比对。
    """
    names: List[str] = []
    if isinstance(config, (str, list, tuple, set)):
        # 也接受「已经是名单」的形态（getter 直接返回用户名列表时）
        names.extend(parse_admin_ids(config))
    else:
        try:
            names.extend(parse_admin_ids(_config_lookup(config, "dashboard.username")))
            names.extend(parse_admin_ids(_config_lookup(config, "admins_id")))
        except Exception:  # noqa: BLE001 - 配置对象形态异常按读不到处理
            return []
    ordered: List[str] = []
    seen = set()
    for name in names:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def _metadata_version() -> str:
    """从本插件 metadata.yaml 读 version（读不到返回空串，绝不抛）。"""
    try:
        text = (Path(__file__).resolve().parent.parent / "metadata.yaml").read_text(
            encoding="utf-8"
        )
    except OSError:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("version:"):
            return stripped.split(":", 1)[1].strip().strip("'\"")
    return ""


# ---------------------------------------------------------------- 鉴权与信封


class PanelError(Exception):
    """面板业务错误：code 进信封，message 给用户看。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


def require_panel_access(username: Any, host_admins: Any, extra_ids: Any = None) -> str:
    """面板二次门禁：请求身份属于 AstrBot 管理员即放行；可选扩展名单只做加法。

    判定顺序：
      - 身份缺失 → unauthenticated；
      - 命中可选扩展名单 admin.panel_user_ids → 放行（默认空串，不影响宿主管理员）；
      - 命中宿主管理员（dashboard.username / admins_id）→ 放行；
      - 宿主管理员身份读不到 → admin_identity_unavailable（fail-closed），不再是
        「名单未配置」语义；
      - 其余 → not_admin。
    """
    name = str(username or "").strip()
    if not name:
        raise PanelError("unauthenticated", "请先登录 AstrBot 仪表盘。")
    if name in parse_admin_ids(extra_ids):
        return name
    listed = parse_admin_ids(host_admins)
    if not listed:
        raise PanelError(
            "admin_identity_unavailable",
            "无法确认当前实例的 AstrBot 管理员身份"
            "（全局配置里的 dashboard.username / admins_id 均不可读），已按 fail-closed 拒绝。",
        )
    if name not in listed:
        raise PanelError("not_admin", "当前 dashboard 账号不是 AstrBot 管理员。")
    return name


def ok(data: Any) -> Dict[str, Any]:
    return {"status": "ok", "data": data}


def fail(code: str, message: str) -> Dict[str, Any]:
    return {"status": "error", "code": str(code), "message": str(message), "data": {}}


# ---------------------------------------------------------------- 数据读取


def parse_limit(value: Any, default: int = DEFAULT_LIMIT) -> int:
    """limit 解析：非法值回默认，超出 [1,200] 夹紧。"""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(MIN_LIMIT, min(MAX_LIMIT, number))


def audit_file_path(root: Any = None) -> Path:
    if root:
        return Path(str(root)) / paths.DATA_DOMAINS["logs"] / AUDIT_FILENAME
    return paths.logs_dir() / AUDIT_FILENAME


def shots_dir_path(root: Any = None) -> Path:
    if root:
        return Path(str(root)) / paths.DATA_DOMAINS["artifacts"] / "shots"
    return paths.artifacts_dir() / "shots"


def jobs_dir_path(root: Any = None) -> Path:
    if root:
        return Path(str(root)) / paths.DATA_DOMAINS["state"] / "jobs"
    return paths.state_dir() / "jobs"


def _audit_item(row: Mapping[str, Any]) -> Dict[str, Any]:
    allowed = row.get("allowed")
    return {
        "ts": row.get("ts"),
        "time": _ts_text(row.get("ts")),
        "round_usage": row.get("round_usage") if row.get("action") == "模型轮次" else None,
        "action": str(row.get("action") or row.get("tool") or ""),
        "allowed": allowed if isinstance(allowed, bool) else None,
        "uid": str(row.get("uid") or row.get("user_id") or ""),
        "summary": str(row.get("summary") or row.get("msg") or ""),
    }


def read_audit_rows(path: Any, limit: Any = DEFAULT_LIMIT) -> Dict[str, Any]:
    """读 audit.jsonl：逐行解析、坏行计数跳过、按时间倒序、保留 limit 条。"""
    file_path = Path(str(path))
    count = parse_limit(limit)
    result: Dict[str, Any] = {
        "rows": [],
        "total": 0,
        "bad_lines": 0,
        "path": str(file_path),
        "exists": False,
    }
    try:
        if not file_path.is_file():
            return result
        result["exists"] = True
        rows = []
        with file_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    parsed = json.loads(text)
                except (TypeError, ValueError):
                    result["bad_lines"] += 1
                    continue
                if not isinstance(parsed, dict):
                    result["bad_lines"] += 1
                    continue
                result["total"] += 1
                entry = (_ts_key(parsed.get("ts")), result["total"], parsed)
                if len(rows) < count:
                    heapq.heappush(rows, entry)
                else:
                    heapq.heappushpop(rows, entry)
        result["rows"] = [_audit_item(entry[2]) for entry in sorted(rows, reverse=True)]
    except OSError:
        pass
    return result


def read_shot_rows(path: Any, limit: Any = DEFAULT_LIMIT) -> Dict[str, Any]:
    """列出 shots 目录里的图片文件：name/size/mtime/时间串，按 mtime 倒序。"""
    shot_dir = Path(str(path))
    count = parse_limit(limit)
    result: Dict[str, Any] = {
        "rows": [],
        "total": 0,
        "path": str(shot_dir),
        "exists": False,
    }
    try:
        if not shot_dir.is_dir():
            return result
        result["exists"] = True
        rows: List[Dict[str, Any]] = []
        for item in shot_dir.iterdir():
            try:
                if not item.is_file() or item.suffix.lower() not in IMAGE_SUFFIXES:
                    continue
                stat = item.stat()
            except OSError:
                continue
            rows.append({
                "name": item.name,
                "size": int(stat.st_size),
                "mtime": float(stat.st_mtime),
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
            })
        rows.sort(key=lambda row: row["mtime"], reverse=True)
        result["total"] = len(rows)
        result["rows"] = rows[:count]
    except OSError:
        pass
    return result


def count_job_files(path: Any) -> int:
    """state/jobs 下的任务事件文件数（当前无完成标记，见 09 报告遗留项）。"""
    jobs_dir = Path(str(path))
    try:
        if not jobs_dir.is_dir():
            return 0
        return sum(
            1 for item in jobs_dir.iterdir() if item.is_file() and item.suffix == ".jsonl"
        )
    except OSError:
        return 0


def screen_capability() -> Dict[str, Any]:
    """屏幕能力探测（macOS 原生截图链是否可用）；探测本身不抛异常。"""
    info: Dict[str, Any] = {
        "available": False,
        "platform": sys.platform,
        "screencapture": False,
        "osascript": False,
        "reason": "",
    }
    try:
        info["screencapture"] = shutil.which("screencapture") is not None
        info["osascript"] = shutil.which("osascript") is not None
    except Exception:  # noqa: BLE001 - 探测失败按不可用处理
        pass
    if sys.platform != "darwin":
        info["reason"] = "platform_unsupported"
    elif not info["screencapture"]:
        info["reason"] = "screencapture_missing"
    else:
        info["available"] = True
    return info


# ---------------------------------------------------------------- 最近错误记录


def note_error(message: Any, where: str = "") -> None:
    """记录一条进程内最近错误（供概览卡展示）；覆盖式，不落盘、不抛。"""
    global _LAST_ERROR
    _LAST_ERROR = {
        "message": str(message or ""),
        "where": str(where or ""),
        "at": _now_iso(),
    }


def clear_error() -> None:
    global _LAST_ERROR
    _LAST_ERROR = None


def last_error() -> Optional[Dict[str, Any]]:
    return dict(_LAST_ERROR) if _LAST_ERROR else None


def _read_last_error_file(root: Any = None) -> Optional[Dict[str, Any]]:
    """可选约定：logs/last_error.json 存在时作为最近错误来源。"""
    path = (
        Path(str(root)) / paths.DATA_DOMAINS["logs"] / LAST_ERROR_FILENAME
        if root
        else paths.logs_dir() / LAST_ERROR_FILENAME
    )
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {
        "message": str(data.get("message") or ""),
        "where": str(data.get("where") or ""),
        "at": str(data.get("at") or ""),
    }


# ---------------------------------------------------------------- 服务对象


class PanelService:
    """面板取数服务：所有外部依赖（host 请求、端口、探测函数）都以鸭子类型注入。"""

    def __init__(
        self,
        *,
        version: str = "",
        data_root: Any = None,
        config: Any = None,
        request_getter: Optional[Callable[[], Any]] = None,
        port: Any = None,
        screen_probe: Optional[Callable[[], Dict[str, Any]]] = None,
        task_counter: Optional[Callable[[], int]] = None,
        host_admins_getter: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._version = str(version or "") or _metadata_version()
        self._root = Path(str(data_root)) if data_root else None
        self._config = config if hasattr(config, "get") else None
        self._request_getter = request_getter
        self._port = port
        self._screen_probe = screen_probe
        self._task_counter = task_counter
        self._host_admins_getter = host_admins_getter

    # -- 路径（全部走 paths.py 的域定义；root 只给单测注入）=---------------
    def logs_dir(self) -> Path:
        if self._root is not None:
            return self._root / paths.DATA_DOMAINS["logs"]
        return paths.logs_dir()

    def shots_dir(self) -> Path:
        if self._root is not None:
            return self._root / paths.DATA_DOMAINS["artifacts"] / "shots"
        return paths.artifacts_dir() / "shots"

    def jobs_dir(self) -> Path:
        if self._root is not None:
            return self._root / paths.DATA_DOMAINS["state"] / "jobs"
        return paths.state_dir() / "jobs"

    def audit_file(self) -> Path:
        return self.logs_dir() / AUDIT_FILENAME

    # -- host 请求（handler 内由 astrbot.api.web.request 代理提供）---------
    def _request(self) -> Any:
        getter = self._request_getter
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:  # noqa: BLE001 - 取不到请求按未登录处理
            return None

    def username(self) -> str:
        request = self._request()
        if request is None:
            return ""
        try:
            return str(getattr(request, "username", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _query(self, name: str, default: str = "") -> str:
        request = self._request()
        if request is None:
            return default
        query = getattr(request, "query", None)
        if query is None:
            return default
        try:
            value = query.get(name)
        except Exception:  # noqa: BLE001 - 查询参数对象形态不猜
            return default
        return default if value is None else str(value)

    # -- 配置读取（优先 cfg 单例；键未声明时回落到宿主原始配置 mapping）----
    def _setting(self, dotted_key: str, default: Any = None) -> Any:
        # 宿主原始配置优先（它是本实例真正加载的那份），再回落 cfg 单例默认值。
        value = _config_lookup(self._config, dotted_key)
        if value is not None:
            return value
        try:
            if cfg.has(dotted_key):
                return cfg.get(dotted_key)
        except Exception:  # noqa: BLE001
            pass
        return default

    def host_admins(self) -> List[str]:
        """宿主管理员标识：由 main.py 注入的 getter 从 AstrBot 全局配置读取。"""
        getter = self._host_admins_getter
        if not callable(getter):
            return []
        try:
            return parse_host_admins(getter())
        except Exception:  # noqa: BLE001 - 读不到宿主身份按空处理（fail-closed）
            return []

    def extra_admin_ids(self) -> List[str]:
        """可选扩展名单（admin.panel_user_ids），默认空串。"""
        return parse_admin_ids(self._setting(ADMIN_IDS_KEY, ""))

    # -- 概览 ------------------------------------------------------------
    def _enabled(self) -> Optional[bool]:
        value = self._setting("enabled", None)
        if isinstance(value, bool):
            return value
        try:
            return bool(cfg.get("enabled"))
        except Exception:  # noqa: BLE001
            return None

    def _port_status(self) -> Dict[str, Any]:
        port = self._port
        if port is None:
            return {"available": False, "reason": "port_missing", "tools": 0}
        try:
            manifest = port.manifest()
        except Exception as exc:  # noqa: BLE001
            # 原因必须可诊断：端口已 close 时 manifest() 会抛 ValueError("...closed")，
            # 旧代码把异常吞成笼统的 manifest_error，面板只能显示「原因 unknown」。
            log.warning("[panel] port.manifest failed: %r", exc)
            return {
                "available": False,
                "reason": "manifest_error:%s" % type(exc).__name__,
                "detail": str(exc)[:200],
                "tools": 0,
            }
        if not isinstance(manifest, dict):
            return {"available": False, "reason": "manifest_invalid", "tools": 0}
        tools = manifest.get("tools")
        return {
            "available": True,
            "reason": "",
            "provider_id": str(manifest.get("provider_id") or ""),
            "generation": str(manifest.get("generation") or ""),
            "tools": len(tools) if isinstance(tools, list) else 0,
        }

    def _screen_status(self) -> Dict[str, Any]:
        probe = self._screen_probe or screen_capability
        try:
            result = probe()
        except Exception as exc:  # noqa: BLE001
            log.warning("[panel] screen probe failed: %r", exc)
            return {"available": False, "reason": "probe_failed:%s" % type(exc).__name__}
        if not isinstance(result, dict):
            return {"available": False, "reason": "probe_invalid"}
        if not result.get("available") and not result.get("reason"):
            # 探测函数没给原因时补一个「确实探测过、但不支持」的明确原因，绝不落到 unknown。
            result = dict(result)
            result["reason"] = "probe_unspecified"
        return result

    def _tasks_status(self) -> Dict[str, Any]:
        if callable(self._task_counter):
            try:
                return {"running": int(self._task_counter()), "source": "injected"}
            except Exception:  # noqa: BLE001
                return {"running": None, "source": "injected_error"}
        return {
            "running": count_job_files(self.jobs_dir()),
            "source": "jobs_dir",
            "jobs_dir": str(self.jobs_dir()),
        }

    def _last_error_status(self) -> Optional[Dict[str, Any]]:
        return last_error() or _read_last_error_file(self._root)

    def overview(self) -> Dict[str, Any]:
        """概览数据；任一子项读不到就用空值，整体绝不抛。"""
        try:
            audit = read_audit_rows(self.audit_file(), 1)
            shots = read_shot_rows(self.shots_dir(), 1)
            return {
                "plugin": {"name": paths.PLUGIN_NAME, "version": self._version},
                "enabled": self._enabled(),
                "port": self._port_status(),
                "screen": self._screen_status(),
                "tasks": self._tasks_status(),
                "last_error": self._last_error_status(),
                "data": {
                    "root": str(self._root if self._root is not None else paths.data_root()),
                    "audit": {
                        "count": audit["total"],
                        "bad_lines": audit["bad_lines"],
                        "path": audit["path"],
                        "exists": audit["exists"],
                    },
                    "shots": {
                        "count": shots["total"],
                        "path": shots["path"],
                        "exists": shots["exists"],
                    },
                },
                "generated_at": _now_iso(),
            }
        except Exception:  # noqa: BLE001 - 面板取数失败不得把异常抛给宿主
            log.exception("[panel] build overview failed")
            return {
                "plugin": {"name": paths.PLUGIN_NAME, "version": self._version},
                "enabled": None,
                # 整份快照构建失败时也要给出具体原因，前端不能显示 unknown。
                "port": {
                    "available": False,
                    "reason": "overview_error",
                    "detail": "概览构建失败，详情见 AstrBot 日志 [panel] build overview failed",
                    "tools": 0,
                },
                "screen": {"available": False, "reason": "overview_error"},
                "tasks": None,
                "last_error": None,
                "data": None,
                "generated_at": _now_iso(),
            }

    # -- 列表 ------------------------------------------------------------
    def items(self, kind: Any, limit: Any = None) -> Dict[str, Any]:
        kind_text = str(kind or "audit").strip().lower()
        if kind_text not in ITEM_KINDS:
            raise PanelError("bad_kind", "kind 只能是 audit 或 shots。")
        count = parse_limit(DEFAULT_LIMIT if limit in (None, "") else limit)
        if kind_text == "audit":
            data = read_audit_rows(self.audit_file(), count)
            return {
                "kind": "audit",
                "items": data["rows"],
                "host_rounds": round_usage.recent_rounds(self.logs_dir().parent, count),
                "total": data["total"],
                "bad_lines": data["bad_lines"],
                "path": data["path"],
                "exists": data["exists"],
                "limit": count,
                "generated_at": _now_iso(),
            }
        data = read_shot_rows(self.shots_dir(), count)
        return {
            "kind": "shots",
            "items": data["rows"],
            "total": data["total"],
            "path": data["path"],
            "exists": data["exists"],
            "limit": count,
            "generated_at": _now_iso(),
        }

    # -- 带鉴权/信封的响应 ----------------------------------------------
    def _guarded(self, build: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        try:
            require_panel_access(self.username(), self.host_admins(), self.extra_admin_ids())
            return ok(build())
        except PanelError as exc:
            return fail(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 异常必须变成信封而不是 500
            log.exception("[panel] request failed")
            return fail("internal_error", "面板取数失败：" + str(exc))

    def overview_response(self) -> Dict[str, Any]:
        return self._guarded(self.overview)

    def items_response(self, kind: Any = None, limit: Any = None) -> Dict[str, Any]:
        query_kind = kind if kind is not None else self._query("kind", "audit")
        query_limit = limit if limit is not None else self._query("limit", "")
        return self._guarded(lambda: self.items(query_kind, query_limit))

    # -- 交给宿主的注册清单 ----------------------------------------------
    def web_api_specs(self) -> List[Tuple[str, Callable[[], Any], List[str], str]]:
        async def panel_overview() -> Dict[str, Any]:
            return self.overview_response()

        async def panel_items() -> Dict[str, Any]:
            return self.items_response()

        return [
            (ROUTE_OVERVIEW, panel_overview, ["GET"], "电脑助手面板：概览"),
            (ROUTE_ITEMS, panel_items, ["GET"], "电脑助手面板：审计 / 截图列表"),
        ]


def register_web_api(
    context: Any,
    service: Optional[PanelService] = None,
    logger: Any = None,
) -> bool:
    """用 getattr 守卫把面板 API 挂到宿主；无入口或任何失败都不抛，只记 log。

    Returns:
        两条路由是否都注册成功（False 时插件照常加载，只是面板无数据接口）。
    """
    active_logger = logger or log
    try:
        registrar = getattr(context, "register_web_api", None)
        if not callable(registrar):
            active_logger.info("[panel] host has no register_web_api; panel API skipped")
            return False
        panel = service or PanelService()
        registered = 0
        for route, handler, methods, desc in panel.web_api_specs():
            try:
                registrar(route, handler, methods, desc)
                registered += 1
            except Exception:  # noqa: BLE001 - 单条失败不影响其它路由
                active_logger.exception("[panel] register web api failed: %s", route)
        if registered != 2:
            active_logger.warning(
                "[panel] panel API partially registered (%d/2)", registered
            )
        return registered == 2
    except Exception:  # noqa: BLE001 - 注册阶段崩溃绝不阻断插件加载
        active_logger.exception("[panel] panel registration crashed")
        return False


__all__ = [
    "PLUGIN_NAME",
    "ROUTE_OVERVIEW",
    "ROUTE_ITEMS",
    "ADMIN_IDS_KEY",
    "IMAGE_SUFFIXES",
    "ITEM_KINDS",
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "PanelError",
    "PanelService",
    "parse_admin_ids",
    "parse_host_admins",
    "parse_limit",
    "require_panel_access",
    "ok",
    "fail",
    "audit_file_path",
    "shots_dir_path",
    "jobs_dir_path",
    "read_audit_rows",
    "read_shot_rows",
    "count_job_files",
    "screen_capability",
    "note_error",
    "clear_error",
    "last_error",
    "register_web_api",
]

"""可写配置面板的数据层（纯 stdlib；本模块不得 import astrbot）。

页面：views/panel/index.html 的「配置」页（同面板内切换，不另开页面）。
表单由插件根 _conf_schema.json **运行时驱动**：后端每次 GET 都重新读 schema 并展平成
字段树，前端不再硬编码任何键。

路由（★ 冻结：route 与 methods 一经注册不得变更，宿主热重载残留按同 route+同 methods 覆盖）：
    /astrbot_plugin_pc_companion/panel/config        GET
    /astrbot_plugin_pc_companion/panel/config/save   POST

保存路径（与宿主官方路径的区别，见报告 17-cfg-panel.md §2）：
    宿主 dashboard 保存插件配置走 ConfigFileService.save_plugin_configs
    → metadata.config.save_config(...) + plugin_manager.reload(plugin_name)
    （config_service.py:1151-1180），会热重载整个插件，打断在飞的电脑操作。
    本模块改为**直接原子写宿主已加载的那份插件配置文件**
    （<data>/config/<插件目录名>_config.json，star_manager.py:1294-1299），
    写完立即 cfg.load() 刷进程内配置单例，并尽力同步宿主内存里的 config 对象：
    不触发插件重载，运行中的 CUA 会话不受影响；少数只在构造期读取的项
    （如 enabled / overlay.enabled 等）仍标注「需重载」由 UI 提示用户。

写盘纪律：临时文件 + os.replace 原子替换；替换前把旧文件复制成 <file>.bak；
新文件 0600；失败时原文件与临时文件都清理/保留原状，绝不半写。

鉴权：复用 panel_api.require_panel_access（同一判定，不复制逻辑）：
request.username ∈ {dashboard.username} ∪ admins_id ∪ admin.panel_user_ids，fail-closed。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from . import cfg, paths
from .log import get_logger
from . import panel_api

log = get_logger(__name__)

PLUGIN_NAME = paths.PLUGIN_NAME
ROUTE_CONFIG = "/" + PLUGIN_NAME + "/panel/config"
ROUTE_CONFIG_SAVE = "/" + PLUGIN_NAME + "/panel/config/save"

SCHEMA_FILENAME = "_conf_schema.json"
ADMIN_IDS_KEY = "admin.panel_user_ids"
BACKUP_SUFFIX = ".bak"

#: 只允许出现的字段类型；未知类型按 string 处理并在 warnings 里提示。
SCALAR_TYPES = ("bool", "int", "float", "string", "text", "list", "object")
KNOWN_TYPES = set(SCALAR_TYPES)
MAX_TEXT_LENGTH = 20000


class ConfigError(Exception):
    """配置面板业务错误：code 进信封，message 是给用户看的中文人话。"""

    def __init__(self, code: str, message: str, data: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.data = dict(data or {})


# ---------------------------------------------------------------- 信封


def ok(data: Any) -> Dict[str, Any]:
    return {"status": "ok", "data": data}


def fail(code: str, message: str, data: Any = None) -> Dict[str, Any]:
    return {
        "status": "error",
        "code": str(code),
        "message": str(message),
        "data": {} if data is None else data,
    }


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


# ---------------------------------------------------------------- schema 读/展平


def default_schema_path() -> Path:
    """插件根 _conf_schema.json（本模块位于 pc_plugin/ 下）。"""
    return Path(__file__).resolve().parent.parent / SCHEMA_FILENAME


def load_schema(path: Any = None) -> Dict[str, Any]:
    """读 schema JSON；文件缺失/坏 JSON 抛 ConfigError（给用户看的提示）。"""
    target = Path(str(path)) if path else default_schema_path()
    try:
        text = target.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError(
            "schema_missing",
            "找不到配置定义文件 _conf_schema.json，配置面板无法生成表单。",
        ) from None
    except OSError as exc:
        raise ConfigError("schema_unreadable", "读取配置定义文件失败：" + str(exc)) from None
    try:
        schema = json.loads(text)
    except ValueError:
        raise ConfigError(
            "schema_invalid",
            "配置定义文件 _conf_schema.json 不是合法 JSON，请检查文件内容。",
        ) from None
    if not isinstance(schema, dict):
        raise ConfigError("schema_invalid", "配置定义文件 _conf_schema.json 的顶层必须是对象。")
    return schema


def _field_type(meta: Mapping[str, Any]) -> Tuple[str, bool]:
    """返回 (归一化类型, 是否未知类型)。"""
    raw = str(meta.get("type") or "string").strip().lower()
    if raw in KNOWN_TYPES:
        return raw, False
    return "string", True


def _is_group(meta: Mapping[str, Any]) -> bool:
    """带非空 items 的对象 = 分组；不带 items 的 object 当普通字段（JSON 文本）。"""
    items = meta.get("items")
    return str(meta.get("type") or "") == "object" and isinstance(items, dict) and bool(items)


def schema_keys(schema: Mapping[str, Any]) -> List[str]:
    """展平成点号叶子键（顺序与 schema 一致）。"""
    keys: List[str] = []

    def walk(container: Mapping[str, Any], prefix: str) -> None:
        for name, meta in container.items():
            if not isinstance(meta, dict):
                continue
            key = prefix + "." + str(name) if prefix else str(name)
            if _is_group(meta):
                walk(meta["items"], key)
            else:
                keys.append(key)

    walk(schema, "")
    return keys


def schema_fields(schema: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """叶子键 → 字段元信息（含 group/key、默认值等）；供保存校验使用。"""
    fields: Dict[str, Dict[str, Any]] = {}

    def walk(container: Mapping[str, Any], prefix: str) -> None:
        for name, meta in container.items():
            if not isinstance(meta, dict):
                continue
            key = prefix + "." + str(name) if prefix else str(name)
            if _is_group(meta):
                walk(meta["items"], key)
                continue
            ftype, unknown = _field_type(meta)
            fields[key] = {
                "key": key,
                "name": str(name),
                "type": ftype,
                "unknown_type": unknown,
                "default": meta.get("default"),
                "description": str(meta.get("description") or name),
                "hint": str(meta.get("hint") or ""),
                "secret": bool(meta.get("secret")),
                "options": list(meta.get("options") or []) if isinstance(meta.get("options"), (list, tuple)) else [],
                "min": meta.get("min"),
                "max": meta.get("max"),
                "step": meta.get("step"),
                "slider": bool(meta.get("slider")),
                "reload_needed": "重载" in (str(meta.get("hint") or "") + str(meta.get("description") or "")),
            }

    walk(schema, "")
    return fields


# ---------------------------------------------------------------- 当前值


def _lookup(mapping: Any, dotted_key: str) -> Any:
    """嵌套/扁平两种 mapping 都能按点号键取值；读不到返回 None。"""
    return panel_api._config_lookup(mapping, dotted_key)


def flatten_current(config: Any, fields: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """按 schema 叶子键取当前生效值：显式配置 > schema 默认 > (缺省 None)。

    只取 schema 里声明过的键，绝不把宿主配置里的其它键带进面板。
    """
    values: Dict[str, Any] = {}
    for key, meta in fields.items():
        value = _lookup(config, key)
        if value is None:
            value = meta.get("default")
        values[key] = value
    return values


def _nested_from_flat(flat: Mapping[str, Any]) -> Dict[str, Any]:
    """点号键 dict → 嵌套 dict。"""
    nested: Dict[str, Any] = {}
    for key, value in flat.items():
        node = nested
        parts = str(key).split(".")
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        node[parts[-1]] = value
    return nested


def _set_dotted(nested: Dict[str, Any], dotted_key: str, value: Any) -> None:
    node = nested
    parts = str(dotted_key).split(".")
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


# ---------------------------------------------------------------- 表单构建


def _public_value(meta: Mapping[str, Any], value: Any) -> Any:
    """敏感项不回显明文：只给出是否已配置。"""
    if meta.get("secret"):
        return ""
    return value


def _masked_configured(meta: Mapping[str, Any], value: Any) -> bool:
    if not meta.get("secret"):
        return False
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def build_form(schema: Mapping[str, Any], current: Mapping[str, Any]) -> Dict[str, Any]:
    """把 schema + 当前值构造成前端可直接渲染的组/字段树。"""
    warnings: List[str] = []

    def make_field(key: str, name: str, meta: Mapping[str, Any]) -> Dict[str, Any]:
        ftype, unknown = _field_type(meta)
        if unknown:
            warnings.append("字段 " + key + " 的类型无法识别，已按单行文本处理。")
        options = meta.get("options")
        reload_needed = "重载" in (str(meta.get("hint") or "") + str(meta.get("description") or ""))
        return {
            "key": key,
            "name": name,
            "label": str(meta.get("description") or name),
            "hint": str(meta.get("hint") or ""),
            "type": ftype,
            "default": meta.get("default"),
            "value": _public_value(meta, current.get(key)),
            "secret": bool(meta.get("secret")),
            "configured": _masked_configured(meta, current.get(key)),
            "min": meta.get("min"),
            "max": meta.get("max"),
            "step": meta.get("step"),
            "slider": bool(meta.get("slider")),
            "options": list(options) if isinstance(options, (list, tuple)) else [],
            "reload_needed": reload_needed,
        }

    def walk(container: Mapping[str, Any], prefix: str, title: str, hint: str) -> List[Dict[str, Any]]:
        fields: List[Dict[str, Any]] = []
        subgroups: List[Dict[str, Any]] = []
        for name, meta in container.items():
            if not isinstance(meta, dict):
                continue
            key = prefix + "." + str(name) if prefix else str(name)
            if _is_group(meta):
                subgroup_fields, subgroup_children = walk(meta["items"], key, "", "")
                subgroups.append({
                    "key": key,
                    "name": str(name),
                    "title": str(meta.get("description") or name),
                    "hint": str(meta.get("hint") or ""),
                    "fields": subgroup_fields,
                    "subgroups": subgroup_children,
                })
            else:
                fields.append(make_field(key, str(name), meta))
        return fields, subgroups

    root_fields, root_groups = walk(schema, "", "", "")
    groups: List[Dict[str, Any]] = []
    if root_fields:
        groups.append({
            "key": "__root__",
            "name": "__root__",
            "title": "基础开关",
            "hint": "",
            "fields": root_fields,
            "subgroups": [],
        })
    groups.extend(root_groups)
    return {"groups": groups, "warnings": warnings}


def form_field_count(groups: Iterable[Mapping[str, Any]]) -> int:
    """统计组树里的字段总数（测试与自检用）。"""
    total = 0
    for group in groups:
        total += len(group.get("fields") or [])
        total += form_field_count(group.get("subgroups") or [])
    return total


# ---------------------------------------------------------------- 值校验


def _human_key(meta: Mapping[str, Any]) -> str:
    return str(meta.get("description") or meta.get("key") or "")


def _coerce_number(meta: Mapping[str, Any], raw: Any, integer: bool) -> Any:
    if isinstance(raw, bool):
        raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要填写数字，收到的是开关值。")
    if isinstance(raw, (int, float)):
        number = raw
    elif isinstance(raw, str) and raw.strip() != "":
        try:
            number = float(raw.strip())
        except ValueError:
            raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要填写数字。") from None
    else:
        raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要填写数字。")
    if integer:
        if isinstance(number, float) and not number.is_integer():
            raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要填写整数。")
        number = int(number)
    low, high = meta.get("min"), meta.get("max")
    try:
        if low is not None and float(number) < float(low):
            raise ConfigError("out_of_range", "「" + _human_key(meta) + "」不能小于 " + str(low) + "。")
        if high is not None and float(number) > float(high):
            raise ConfigError("out_of_range", "「" + _human_key(meta) + "」不能大于 " + str(high) + "。")
    except (TypeError, ValueError):
        pass
    return number


def validate_field(meta: Mapping[str, Any], raw: Any) -> Any:
    """按 schema 类型校验/归一化单个字段；不合法抛 ConfigError。"""
    ftype = str(meta.get("type") or "string")
    if ftype == "bool":
        if not isinstance(raw, bool):
            raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要是开关（true/false）。")
        return raw
    if ftype == "int":
        return _coerce_number(meta, raw, integer=True)
    if ftype == "float":
        return float(_coerce_number(meta, raw, integer=False))
    if ftype == "list":
        value = raw
        if isinstance(value, str):
            try:
                value = json.loads(value) if value.strip() else []
            except ValueError:
                raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要是 JSON 数组。") from None
        if not isinstance(value, list):
            raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要是数组。")
        return value
    if ftype == "object":
        value = raw
        if isinstance(value, str):
            try:
                value = json.loads(value) if value.strip() else {}
            except ValueError:
                raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要是 JSON 对象。") from None
        if not isinstance(value, dict):
            raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要是对象。")
        return value
    # string / text / 未知类型
    if not isinstance(raw, str):
        if isinstance(raw, (int, float, bool)):
            raw = str(raw)
        else:
            raise ConfigError("invalid_type", "「" + _human_key(meta) + "」需要填写文本。")
    if len(raw) > MAX_TEXT_LENGTH:
        raise ConfigError("too_long", "「" + _human_key(meta) + "」文本过长（最多 " + str(MAX_TEXT_LENGTH) + " 字符）。")
    options = meta.get("options")
    if isinstance(options, (list, tuple)) and options:
        allowed = [str(item) for item in options]
        if raw not in allowed:
            raise ConfigError(
                "invalid_option",
                "「" + _human_key(meta) + "」只能选：" + "、".join(allowed) + "。",
            )
    return raw


# ---------------------------------------------------------------- 原子写


def atomic_write_json(path: Any, payload: Mapping[str, Any], backup: bool = True) -> str:
    """原子写 JSON（临时文件 + os.replace + fsync），替换前保留一份 .bak。

    Returns:
        备份文件路径（旧文件不存在时返回空串）。
    """
    target = Path(str(path))
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n"
    backup_path = ""
    if backup and target.is_file():
        candidate = Path(str(target) + BACKUP_SUFFIX)
        try:
            shutil.copy2(target, candidate)
            backup_path = str(candidate)
        except OSError:
            backup_path = ""
    fd, tmp_name = tempfile.mkstemp(prefix=".cfg-", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        os.replace(tmp_path, target)
        try:
            dir_fd = os.open(str(parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return backup_path


# ---------------------------------------------------------------- 服务对象


class ConfigService:
    """配置面板服务：所有宿主依赖（请求、配置对象、schema 路径）以鸭子类型注入。"""

    def __init__(
        self,
        *,
        version: str = "",
        config: Any = None,
        config_path: Any = "",
        schema_path: Any = None,
        request_getter: Optional[Callable[[], Any]] = None,
        host_admins_getter: Optional[Callable[[], Any]] = None,
        body_getter: Optional[Callable[[], Any]] = None,
        cfg_module: Any = None,
    ) -> None:
        self._version = str(version or "")
        self._config = config
        self._config_path = str(config_path or "")
        self._schema_path = Path(str(schema_path)) if schema_path else default_schema_path()
        self._request_getter = request_getter
        self._host_admins_getter = host_admins_getter
        self._body_getter = body_getter
        self._cfg = cfg_module if cfg_module is not None else cfg
        self._lock = threading.Lock()

    # -- 宿主请求 ---------------------------------------------------------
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

    def host_admins(self) -> List[str]:
        getter = self._host_admins_getter
        if not callable(getter):
            return []
        try:
            return panel_api.parse_host_admins(getter())
        except Exception:  # noqa: BLE001
            return []

    def extra_admin_ids(self) -> List[str]:
        return panel_api.parse_admin_ids(_lookup(self._config, ADMIN_IDS_KEY) or "")

    async def _read_body(self) -> Dict[str, Any]:
        getter = self._body_getter
        if not callable(getter):
            return {}
        try:
            value = getter()
            if hasattr(value, "__await__"):
                value = await value
        except Exception:  # noqa: BLE001 - 读不到 body 按空处理，由校验给出人话错误
            return {}
        return value if isinstance(value, dict) else {}

    # -- 路径/读取 -------------------------------------------------------
    def config_path(self) -> Path:
        if self._config_path:
            return Path(self._config_path)
        return Path("")

    def config_path_text(self) -> str:
        path = self.config_path()
        return str(path) if str(path) else ""

    def _read_file_payload(self) -> Dict[str, Any]:
        path = self.config_path()
        if not str(path):
            return {}
        try:
            if not path.is_file():
                return {}
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    # -- GET -------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        """构造配置表单数据；任何 schema 问题都以 ConfigError 的人话返回。"""
        schema = load_schema(self._schema_path)
        fields = schema_fields(schema)
        current = flatten_current(self._config, fields)
        form = build_form(schema, current)
        path_text = self.config_path_text()
        return {
            "plugin": {"name": PLUGIN_NAME, "version": self._version},
            "config_path": path_text,
            "config_exists": bool(path_text and Path(path_text).is_file()),
            "writable": bool(path_text),
            "schema_path": str(self._schema_path),
            "schema_keys": len(fields),
            "count": form_field_count(form["groups"]),
            "groups": form["groups"],
            "warnings": form["warnings"],
            "save_mode": "plugin_config_file",
            "reload_note": (
                "保存只原子写插件配置文件并立即热读生效，不触发 AstrBot 插件热重载，"
                "在飞的电脑操作不会被打断。标注「需重载」的项要重载插件后才完全生效。"
            ),
            "generated_at": _now_iso(),
        }

    # -- POST ------------------------------------------------------------
    def save(self, payload: Any) -> Dict[str, Any]:
        """校验并保存；成功返回 saved/backup 等，失败抛 ConfigError。"""
        schema = load_schema(self._schema_path)
        fields = schema_fields(schema)
        values = payload.get("values") if isinstance(payload, dict) else None
        if not isinstance(values, dict):
            raise ConfigError("bad_payload", "保存请求格式不对：缺少 values 对象。")
        if not self._config_path:
            raise ConfigError(
                "config_path_unavailable",
                "拿不到本插件配置文件路径（宿主未提供 config_path），为避免写错位置已拒绝保存。",
            )

        cleaned: Dict[str, Any] = {}
        errors: List[Dict[str, str]] = []
        for raw_key, raw_value in values.items():
            key = str(raw_key)
            meta = fields.get(key)
            if meta is None:
                errors.append({"key": key, "message": "未知配置项，已拒绝（不允许写入 schema 之外的键）。"})
                continue
            if meta.get("secret") and (raw_value is None or raw_value == ""):
                continue  # 敏感项留空 = 不修改
            try:
                cleaned[key] = validate_field(meta, raw_value)
            except ConfigError as exc:
                errors.append({"key": key, "message": exc.message})
        if errors:
            raise ConfigError(
                "invalid_values",
                "有 " + str(len(errors)) + " 项配置未通过校验，整次保存已取消（没有写入任何内容）。",
                {"errors": errors},
            )

        with self._lock:
            current = flatten_current(self._config, fields)
            base = self._read_file_payload()
            if not base:
                base = _nested_from_flat({key: current[key] for key in fields})
            for key, value in cleaned.items():
                _set_dotted(base, key, value)
            backup_path = atomic_write_json(self.config_path(), base, backup=True)
            self._apply_runtime(base)
        reload_keys = [key for key in cleaned if fields[key].get("reload_needed")]
        return {
            "saved": len(cleaned),
            "changed_keys": sorted(cleaned),
            "config_path": self.config_path_text(),
            "backup": backup_path,
            "reload_needed_keys": reload_keys,
            "applied_at": _now_iso(),
            "message": (
                "已保存 " + str(len(cleaned)) + " 项配置并立即生效；没有触发插件热重载。"
                + ("其中 " + "、".join(reload_keys) + " 需重载插件后完全生效。" if reload_keys else "")
            ),
        }

    def _apply_runtime(self, nested: Mapping[str, Any]) -> None:
        """把新配置刷进运行期：cfg 单例 + 宿主内存里的 config 对象（尽力而为）。"""
        try:
            if hasattr(self._cfg, "load"):
                self._cfg.load(nested)
        except Exception:  # noqa: BLE001 - 热读失败不影响已落盘结果
            log.exception("[panel-config] cfg.load after save failed")
        target = self._config
        if isinstance(target, Mapping) or hasattr(target, "update"):
            try:
                target.update(nested)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 - 宿主对象形态不猜，失败只记日志
                log.debug("[panel-config] update host config object failed", exc_info=True)

    # -- 带鉴权/信封的响应 ----------------------------------------------
    def _guarded(self, build: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        try:
            panel_api.require_panel_access(self.username(), self.host_admins(), self.extra_admin_ids())
        except panel_api.PanelError as exc:
            return fail(exc.code, exc.message)
        try:
            return ok(build())
        except ConfigError as exc:
            return fail(exc.code, exc.message, exc.data or None)
        except Exception:  # noqa: BLE001 - 异常必须变成人话信封而不是 500
            log.exception("[panel-config] request failed")
            return fail("internal_error", "配置面板处理失败，请稍后重试；详情已写入 AstrBot 日志。")

    def snapshot_response(self) -> Dict[str, Any]:
        return self._guarded(self.snapshot)

    def save_response(self, payload: Any = None) -> Dict[str, Any]:
        if payload is None:
            return fail("bad_payload", "保存请求格式不对：请求体为空。")
        return self._guarded(lambda: self.save(payload))

    async def save_response_async(self) -> Dict[str, Any]:
        body = await self._read_body()
        return self.save_response(body)

    # -- 交给宿主的注册清单 ----------------------------------------------
    def web_api_specs(self) -> List[Tuple[str, Callable[[], Any], List[str], str]]:
        async def panel_config() -> Dict[str, Any]:
            return self.snapshot_response()

        async def panel_config_save() -> Dict[str, Any]:
            return await self.save_response_async()

        return [
            (ROUTE_CONFIG, panel_config, ["GET"], "电脑助手面板：读取配置表单"),
            (ROUTE_CONFIG_SAVE, panel_config_save, ["POST"], "电脑助手面板：保存配置（原子写，不重载插件）"),
        ]


def register_web_api(
    context: Any,
    service: Optional[ConfigService] = None,
    logger: Any = None,
) -> bool:
    """用 getattr 守卫把两条配置路由挂到宿主；失败只记 log，不抛。"""
    active_logger = logger or log
    try:
        registrar = getattr(context, "register_web_api", None)
        if not callable(registrar):
            active_logger.info("[panel-config] host has no register_web_api; config API skipped")
            return False
        panel = service or ConfigService()
        registered = 0
        for route, handler, methods, desc in panel.web_api_specs():
            try:
                registrar(route, handler, methods, desc)
                registered += 1
            except Exception:  # noqa: BLE001 - 单条失败不影响另一条
                active_logger.exception("[panel-config] register web api failed: %s", route)
        if registered != 2:
            active_logger.warning("[panel-config] config API partially registered (%d/2)", registered)
        return registered == 2
    except Exception:  # noqa: BLE001 - 注册阶段崩溃绝不阻断插件加载
        active_logger.exception("[panel-config] registration crashed")
        return False


__all__ = [
    "PLUGIN_NAME",
    "ROUTE_CONFIG",
    "ROUTE_CONFIG_SAVE",
    "SCHEMA_FILENAME",
    "BACKUP_SUFFIX",
    "ConfigError",
    "ConfigService",
    "load_schema",
    "schema_keys",
    "schema_fields",
    "flatten_current",
    "build_form",
    "form_field_count",
    "validate_field",
    "atomic_write_json",
    "ok",
    "fail",
    "register_web_api",
]

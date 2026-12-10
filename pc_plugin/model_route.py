"""CUA 独立模型解析（纯 stdlib，零依赖）。

用户要求：「cua 这边可以单独配置进行 cua 的模型」——电脑操作/续跑链路可以指定
自己的 provider / model / temperature，与陪伴、记忆插件所用模型解耦。

三条硬规则：
1) **空串/空 = 沿用宿主默认**：三个键都为空时返回 uses_host_default=True，
   调用点必须原样走宿主选择逻辑（continue_run.py 的 _invoke_builder 不传 provider、
   不动 req.model），绝不在这里挑一个「看着像默认」的模型。
2) **绝不写死厂商**：本模块不出现任何厂商名/模型名常量；键值只来自配置。
3) **只解析，不发请求、不 import astrbot**：调用点负责把结果翻译成宿主 API
   （provider 对象 / event extra），本模块只给 dict。

配置真源：pc_plugin/cfg.py 的 DEFAULTS（model.provider_id / model.model_name /
model.temperature）与 _conf_schema.json 的 model 分组；两边键集与默认值由
由 tests/test_model_route.py 断言。

用法（实接在 continue_run.py 的 _invoke_builder）：
    from pc_plugin import model_route
    route = model_route.resolve_model()          # 读进程级 cfg 单例
    # route == {"provider_id": "", "model_name": "", "temperature": None,
    #           "uses_host_default": True, "explicit": []}
    # 接线口径（调用点负责翻译，本模块只给 dict）：
    #   uses_host_default=True -> 不传 provider、不动 req.model（严格保持改造前行为）
    #   provider_id  -> plugin.context.get_provider_by_id(id)  # 同步方法；取不到 -> warning + 宿主默认
    #                   build_main_agent(..., provider=<Provider 对象>)
    #   model_name   -> req.model = name  # 宿主 per-request 覆写（ProviderRequest.model）
    #   temperature  -> 宿主此路径无 per-request 入口，仅记日志（不生效）
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from pc_plugin import cfg as _cfg_default

#: 三个配置键（点号键；顺序即面板顺序）。
KEY_PROVIDER_ID = "model.provider_id"
KEY_MODEL_NAME = "model.model_name"
KEY_TEMPERATURE = "model.temperature"

#: temperature 合法区间（OpenAI 兼容口径；宿主会再做一次校验）。
TEMPERATURE_MIN = 0.0
TEMPERATURE_MAX = 2.0

#: 空值判定：None / 空白字符串都算「未配置 = 沿用宿主默认」。


def _lookup(source: Any, key: str, default: Any) -> Any:
    """从多种形态读点号键：None=进程级 cfg；Mapping=嵌套或点号；对象=cfg.Config/模块。"""
    if source is None:
        source = _cfg_default
    if isinstance(source, Mapping):
        if key in source:
            return source[key]
        node: Any = source
        for part in key.split("."):
            if not isinstance(node, Mapping) or part not in node:
                return default
            node = node[part]
        return node
    getter = getattr(source, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except KeyError:  # Config.get 不传 default 时才抛；这里已传
            return default
        except TypeError:
            return default
    return default


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _coerce_temperature(value: Any) -> Optional[float]:
    """temperature：空/非法 -> None（沿用宿主默认）；合法数值夹到 0–2。"""
    if _is_empty(value) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):  # noqa: PLR0124 - NaN
        return None
    return max(TEMPERATURE_MIN, min(TEMPERATURE_MAX, number))


def resolve_model(cfg: Any = None) -> Dict[str, Any]:
    """解析 CUA 独立模型配置；cfg 省略时用 pc_plugin.cfg 进程级单例。

    返回（键名稳定，供调用点直接解包）：
      provider_id        str  提供方 ID；空串 = 不指定
      model_name         str  模型名；空串 = 不指定
      temperature        Optional[float]  采样温度；None = 不指定
      uses_host_default  bool 三个键都未配置（调用点必须走宿主默认选择）
      explicit           List[str] 被显式配置的键（诊断/日志用）

    「未配置」的判定：provider_id/model_name 去空白后为空，temperature 为空/非法。
    """
    provider_id = str(_lookup(cfg, KEY_PROVIDER_ID, "") or "").strip()
    model_name = str(_lookup(cfg, KEY_MODEL_NAME, "") or "").strip()
    temperature = _coerce_temperature(_lookup(cfg, KEY_TEMPERATURE, ""))
    explicit = []
    if provider_id:
        explicit.append(KEY_PROVIDER_ID)
    if model_name:
        explicit.append(KEY_MODEL_NAME)
    if temperature is not None:
        explicit.append(KEY_TEMPERATURE)
    return {
        "provider_id": provider_id,
        "model_name": model_name,
        "temperature": temperature,
        "uses_host_default": not explicit,
        "explicit": explicit,
    }


def describe(cfg: Any = None) -> str:
    """一行诊断（只读、可直接进日志；绝不回显密钥——这里没有密钥）。"""
    route = resolve_model(cfg)
    if route["uses_host_default"]:
        return "model=host-default"
    return "model=provider:%s name:%s temp:%s" % (
        route["provider_id"] or "-", route["model_name"] or "-",
        "-" if route["temperature"] is None else ("%.2f" % route["temperature"]))


__all__ = [
    "KEY_PROVIDER_ID", "KEY_MODEL_NAME", "KEY_TEMPERATURE",
    "TEMPERATURE_MIN", "TEMPERATURE_MAX",
    "resolve_model", "describe",
]

"""单一配置访问器：只认点号分组键，不做扁平别名、不做桥接。
键清单/默认值与 _conf_schema.json 同步维护。
P3 新增 memory.*（4 键）：契约见 core/external_api.py:101-112、1685-2024、external_http_server.py:506-518。
P5 新增 memory.detail_level / memory.max_items（记忆减负）与 model.*（CUA 独立模型，空=宿主默认）。
与 §5.1（新插件 _conf_schema.json 草案，语义最小改名、去掉 cua. 前缀）。
使用方式：
    from pc_plugin import cfg
    cfg.get("screen.screenshot_max_width")      # 缺失 → 默认
    cfg.has("safety.allow_group")               # 已声明即 True
    cfg.set("safety.allow_group", True)         # 只接受已声明的键
    cfg.as_dict()                               # 嵌套 dict，供 P2 面板用
"""
from __future__ import annotations
from typing import Any, Dict, Iterable, Tuple
_MISSING = object()
#: 点号键 → 默认值（顺序即 §5.1 分组顺序）
DEFAULTS: Dict[str, Any] = {
    # 顶层总开关（AstrBot 惯例，不计入分组）
    "enabled": True,
    # model：CUA 独立模型（与陪伴/人格所用模型解耦；空串/空 = 沿用宿主默认，绝不写死厂商）
    "model.provider_id": "",
    "model.model_name": "",
    "model.temperature": "",
    # remote：远程访问与链接
    "remote.link_public_enabled": True,
    "remote.link_ttl_minutes": 120,
    "remote.link_lan_ttl_minutes": 0,
    "remote.gateway_port": 8765,
    # 外部隧道模式（2026-12-10）：设了 public_base_url 就不启动 cloudflared，
    # 链接直接拼 <public_base_url>/p/<code>，口令代理固定绑 public_proxy_port。
    # 空串 = 沿用原路径（临时端口 + cloudflared quick tunnel），行为完全不变。
    "remote.public_base_url": "",
    "remote.public_proxy_port": 18779,
    "remote.api_key": "",
    # overlay：叠加层提示
    "overlay.enabled": True,
    "overlay.session": True,
    "overlay.idle_turns": 2,
    "overlay.opacity": 0.9,
    "overlay.theme": "deepseek",
    # screen：读屏与桌面动作
    "screen.screenshot_max_width": 1280,
    "screen.screenshot_quality": 70,
    "screen.actions_per_minute": 30,
    "screen.click_ref_engine": "ax",
    "screen.look_cap": 3,
    "screen.look_verify_extra": 1,
    # task：执行、限流与续跑
    "task.timeout_seconds": 600,
    "task.rate_limit_minutes": 2,
    "task.dedupe_minutes": 10,
    # admin：面板访问控制（可选扩展名单；默认空 = 只认 AstrBot 管理员）
    "admin.panel_user_ids": "",
    # safety：权限、身份与反馈
    "safety.admin_qq_ids": "",
    "safety.allow_group": False,
    "safety.max_reply_chars": 1200,
    "safety.start_ack_enabled": True,
    # r76（P5-a）：连续执行开关——默认开=一次把当前任务做完、不为确认停下；
    # 关=恢复「做一个动作先问一次」的旧行为。
    "safety.continuous_run": True,
    # memory：记忆联动（记忆插件 /external/v1/*；默认关闭，无 key 时零网络请求）
    "memory.enabled": False,
    "memory.base_url": "http://127.0.0.1:18765",
    "memory.api_key": "",
    "memory.timeout_seconds": 3,
    # P5 减负：写入粒度（off/summary/full）与单次读取条数上限
    "memory.detail_level": "summary",
    "memory.max_items": 5,
    # experience：经验相关性过滤（默认开=off_target 不当正路召回；关掉回到旧行为）
    "experience.experience_filter_off_target": True,
    # advanced：DSH 子任务与实验开关
    "advanced.workspace_dir": "~/Documents/AstrBot工作区",
    "advanced.dsh.enabled": True,
    "advanced.dsh.ptc": True,
    "advanced.dsh.timeout_seconds": 600,
    "advanced.dsh.max_timeout_seconds": 1800,
    "advanced.dsh.workspace": "~/Documents/AstrBot工作区",
    # 问题④：DSH 会话唯一允许的工作空间（用户指定绝对路径；不存在/非目录/相对路径 → 拒绝建会话）
    "advanced.dsh.workspace_dir": "~/Documents/AstrBot工作区",
    # 新 DSH 会话默认三项：完全访问 / PTC / 子代理团队（2026-12-09 用户要求）
    # 问题④改默认：full_access 默认关 = workspace-write + --add-dir（受限）；显式打开才退回完全访问
    "advanced.dsh.full_access": False,
    "advanced.dsh.agent_teams": True,
    "advanced.dsh.net_default": False,
    "advanced.dsh.net_grant_ttl_seconds": 300,
    # A1：pc_plan_run 批处理工具注册开关（默认开；关=工具彻底不注册，回到一步一往返）
    "advanced.plan_run_enabled": True,
    # T3'：PC 操作期间向本轮注入临时提示，让她只发文字（零改陪伴/记忆，不进记忆）
    "advanced.voice_hold_enabled": True,
}
KEYS: Tuple[str, ...] = tuple(DEFAULTS)
def _flatten(values: Any, prefix: str = "") -> Iterable[Tuple[str, Any]]:
    """把嵌套 mapping 压成点号键；只走 dict-like，不猜对象属性。"""
    if not hasattr(values, "items"):
        return
    for key, value in values.items():
        name = str(key)
        dotted = prefix + "." + name if prefix else name
        if hasattr(value, "items"):
            yield from _flatten(value, dotted)
        else:
            yield dotted, value
class Config:
    """点号键配置容器：默认值常量 + 运行期覆盖值。"""
    def __init__(self, values: Any = None) -> None:
        self._values: Dict[str, Any] = {}
        if values:
            self.load(values)
    def load(self, values: Any) -> "Config":
        """载入嵌套或点号 mapping；未声明的键忽略（P1 无桥接、也不猜别名）。"""
        for key, value in _flatten(values):
            if key in DEFAULTS:
                self._values[key] = value
        return self
    def get(self, key: str, default: Any = _MISSING) -> Any:
        """取键：显式值 > 默认值 > 调用方 default；都没有时默认 KeyError（显式暴露缺键）。"""
        if key in self._values:
            return self._values[key]
        if key in DEFAULTS:
            return DEFAULTS[key]
        if default is _MISSING:
            raise KeyError(key)
        return default
    def has(self, key: str) -> bool:
        return key in self._values or key in DEFAULTS
    def set(self, key: str, value: Any) -> None:
        """写入单个点号键；未声明的键拒绝（防止面板/迁移脚本写错键名）。"""
        if key not in DEFAULTS:
            raise KeyError(key)
        self._values[str(key)] = value
    def as_dict(self) -> Dict[str, Any]:
        """嵌套 dict（默认值为底、显式值为覆盖），供 P2 面板/诊断使用。"""
        merged: Dict[str, Any] = {}
        for key, value in list(DEFAULTS.items()) + list(self._values.items()):
            node = merged
            parts = key.split(".")
            for part in parts[:-1]:
                child = node.get(part)
                if not isinstance(child, dict):
                    child = {}
                    node[part] = child
                node = child
            node[parts[-1]] = value
        return merged
    def flat(self) -> Dict[str, Any]:
        """点号键 → 显式值（只含被显式设置过的键）。"""
        return dict(self._values)
    def reset(self, values: Any = None) -> "Config":
        self._values.clear()
        if values:
            self.load(values)
        return self
#: 进程级单例；AstrBot 构造 Star 时由 main.py 用插件配置调用 load()
config = Config()
def get(key: str, default: Any = _MISSING) -> Any:
    return config.get(key, default)
def has(key: str) -> bool:
    return config.has(key)
def set(key: str, value: Any) -> None:  # noqa: A001 - 与任务约定的 API 名一致
    config.set(key, value)
def load(values: Any) -> Config:
    return config.load(values)
def as_dict() -> Dict[str, Any]:
    return config.as_dict()
def reset(values: Any = None) -> Config:
    return config.reset(values)
__all__ = ["DEFAULTS", "KEYS", "Config", "config", "get", "has", "set", "load", "as_dict", "reset"]
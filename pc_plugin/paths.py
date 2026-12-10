"""路径收口层（新插件自己的数据根 + 四域）。

复刻源插件 runtime/paths.py 的四域语义（file:line 见报告）：
    <data_root> = env PC_COMPANION_DATA_ROOT > ~/.astrbot/data/plugin_data/astrbot_plugin_pc_companion
    ├── state/      不可再生状态（jobs/）
    ├── logs/       audit.jsonl / gateway.log 等（0600 由写入方负责）
    └── artifacts/  产物（shots/ 截图）

与源实现的差异（有意为之，P1 不迁移数据）：
- 源插件用 astrbot 的 get_astrbot_plugin_data_path()/StarTools.get_data_dir() 求 plugin_data 根；
  本包不得 import astrbot（硬约束），故仅用「env 覆盖 > ~/.astrbot/data/plugin_data」，
  与 AstrBot 实测惯例一致（见 05-config-map.md §4a）。
- 源实现有 cache/models/migrations 三个域，CUA 不用；P1 只收口实际用到的 state/logs/artifacts。
- 导入/构造零 IO：所有目录只在显式调用 ensure_data_layout() 时才创建。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional

PLUGIN_NAME = "astrbot_plugin_pc_companion"
DATA_ROOT_ENV = "PC_COMPANION_DATA_ROOT"

#: 数据根下的域（域 → 目录名；名字保持源插件口径）
DATA_DOMAINS: Dict[str, str] = {
    "state": "state",
    "logs": "logs",
    "artifacts": "artifacts",
}

STATE_SUBDIRS = ("jobs",)
ARTIFACT_SUBDIRS = ("shots",)
#: 本插件自带工具二进制的相对位置。源实现是
#: <companion plugin_data>/installations/main/runtime/tools/bin（core/companion.py:62）；
#: 新插件没有 installations/main/runtime 那层安装布局，P2 迁移时再决定是否搬工具。
TOOLS_REL = ("tools", "bin")


def _env_path(name: str) -> Optional[Path]:
    """读一个「目录型」env 覆盖：空串/缺省返回 None；相对路径按 cwd 解析。"""
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    return path


def plugin_data_root() -> Path:
    """AstrBot 的 plugin_data 根（不创建、不判断存在）。"""
    override = _env_path("ASTRBOT_PLUGIN_DATA_ROOT")
    if override is not None:
        return override
    return Path.home() / ".astrbot" / "data" / "plugin_data"


def data_root() -> Path:
    """唯一数据根：env PC_COMPANION_DATA_ROOT > <plugin_data>/<本插件名>。"""
    override = _env_path(DATA_ROOT_ENV)
    if override is not None:
        return override
    return plugin_data_root() / PLUGIN_NAME


def state_dir() -> Path:
    """不可再生状态域：<data_root>/state（jobs/）。"""
    return data_root() / DATA_DOMAINS["state"]


def logs_dir() -> Path:
    """日志域：<data_root>/logs（audit.jsonl / gateway.log）。"""
    return data_root() / DATA_DOMAINS["logs"]


def artifacts_dir() -> Path:
    """产物域：<data_root>/artifacts（shots/ 截图）。"""
    return data_root() / DATA_DOMAINS["artifacts"]


def tools_bin_dir() -> Path:
    """本插件工具二进制目录：<data_root>/tools/bin（cloudflared 探测用）。"""
    return data_root().joinpath(*TOOLS_REL)


def ensure_data_layout(root: Any = None) -> Dict[str, Path]:
    """建齐四域与必需子目录（幂等），返回「逻辑名 → 绝对路径」。

    只在显式调用时建目录；失败直接抛 OSError，由调用方决定是否降级。
    """
    base = Path(str(root)) if root else data_root()
    layout: Dict[str, Path] = {"root": base}
    for name in DATA_DOMAINS:
        path = base / DATA_DOMAINS[name]
        path.mkdir(parents=True, exist_ok=True)
        layout[name] = path
    for sub in STATE_SUBDIRS:
        (layout["state"] / sub).mkdir(parents=True, exist_ok=True)
    for sub in ARTIFACT_SUBDIRS:
        (layout["artifacts"] / sub).mkdir(parents=True, exist_ok=True)
    (base / "tools" / "bin").mkdir(parents=True, exist_ok=True)
    return layout


__all__ = [
    "PLUGIN_NAME",
    "DATA_ROOT_ENV",
    "DATA_DOMAINS",
    "STATE_SUBDIRS",
    "ARTIFACT_SUBDIRS",
    "TOOLS_REL",
    "plugin_data_root",
    "data_root",
    "state_dir",
    "logs_dir",
    "artifacts_dir",
    "tools_bin_dir",
    "ensure_data_layout",
]

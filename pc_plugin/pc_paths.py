"""路径适配层（薄壳）：旧 runtime/paths.py 的 CUA 子集 → 新插件 pc_plugin.paths。

旧源：runtime/paths.py:84-198（PLUGIN_DATA_NAME / data_root / state_dir / logs_dir /
artifacts_dir / ensure_data_layout）。不照抄：源实现会把数据根解析到生活插件目录
（runtime/paths.py:66，实测 .../plugin_data/astrbot_plugin_better_life = 误连）。
真实解析全部交给 pc_plugin/paths.py（它自己算 astrbot_plugin_pc_companion），本模块只补
CUA 旧模块会调用的派生路径与配置路径名。
"""

from __future__ import annotations

import os
from pathlib import Path

from . import paths as _paths

PLUGIN_NAME = _paths.PLUGIN_NAME
DATA_ROOT_ENV = _paths.DATA_ROOT_ENV
#: CUA 新插件的 AstrBot 配置文件名（旧模块硬编码的是 astrbot_plugin_pc_control_config.json）
CONFIG_FILE_NAME = PLUGIN_NAME + "_config.json"
CONFIG_PATH_ENV = "PC_COMPANION_CONFIG"

data_root = _paths.data_root
state_dir = _paths.state_dir
logs_dir = _paths.logs_dir
artifacts_dir = _paths.artifacts_dir
tools_bin_dir = _paths.tools_bin_dir
ensure_data_layout = _paths.ensure_data_layout


def jobs_dir() -> Path:
    """后台任务状态：<state>/jobs（源 runtime/paths.py:STATE_SUBDIRS）。"""
    return state_dir() / "jobs"


def shots_dir() -> Path:
    """截图产物：<artifacts>/shots（源 ARTIFACT_SUBDIRS）。"""
    return artifacts_dir() / "shots"


def kb_db_path() -> Path:
    """本地 KB 索引库：<data_root>/pc_ops.db（flow_kb.py:57-59 口径）。"""
    return data_root() / "pc_ops.db"


def audit_path() -> Path:
    return logs_dir() / "audit.jsonl"


def gateway_log_path() -> Path:
    return logs_dir() / "gateway.log"


def config_path() -> Path:
    """新插件自己的 AstrBot 配置文件（只读自己的，绝不读生活插件配置）。"""
    env = str(os.environ.get(CONFIG_PATH_ENV, "") or "").strip()
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".astrbot" / "data" / "config" / CONFIG_FILE_NAME


__all__ = [
    "PLUGIN_NAME", "DATA_ROOT_ENV", "CONFIG_FILE_NAME", "CONFIG_PATH_ENV",
    "data_root", "state_dir", "logs_dir", "artifacts_dir", "tools_bin_dir",
    "ensure_data_layout", "jobs_dir", "shots_dir", "kb_db_path", "audit_path",
    "gateway_log_path", "config_path",
]

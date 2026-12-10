"""统一 logger（纯 stdlib logging，根 logger 名 astrbot_plugin_pc_companion）。

约定：
- 模块内统一 `log = get_logger(__name__)`；日志器名会自动挂到根名下；
- `exception()` 与 `log_exception()` 用于「必须记录但不许把异常抛给调用方」的边界；
- 不给根 logger 装 StreamHandler（避免和宿主 logging 重复输出），只保证不会出现
  "No handlers could be found"：每个 logger 拿到时补一个 NullHandler。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

ROOT_NAME = "astrbot_plugin_pc_companion"
_PACKAGE = "pc_plugin"


def _qualify(name: Optional[str]) -> str:
    text = str(name or "").strip()
    if not text or text == ROOT_NAME:
        return ROOT_NAME
    if text.startswith(ROOT_NAME + "."):
        return text
    if text.startswith(_PACKAGE + "."):
        text = text[len(_PACKAGE) + 1:]
    return ROOT_NAME + "." + text


def get_logger(name: Optional[str] = None) -> logging.Logger:
    """取本插件命名空间下的 logger（幂等；不抛异常）。"""
    try:
        logger = logging.getLogger(_qualify(name))
        if not logger.handlers:
            logger.addHandler(logging.NullHandler())
        return logger
    except Exception:  # noqa: BLE001 - logging 自身故障也不得中断调用方
        return logging.getLogger(ROOT_NAME)


log = get_logger(__name__)


def exception(logger: logging.Logger, msg: str = "", *args: Any, **kwargs: Any) -> None:
    """在 logger 上记一条 exception，绝不上抛。"""
    try:
        logger.exception(msg, *args, **kwargs)
    except Exception:  # noqa: BLE001
        pass


def log_exception(msg: str = "", *args: Any, **kwargs: Any) -> None:
    """用模块级 logger 记一条 exception（`log.exception` 的安全包装）。"""
    exception(log, msg, *args, **kwargs)


__all__ = ["ROOT_NAME", "get_logger", "log", "exception", "log_exception"]

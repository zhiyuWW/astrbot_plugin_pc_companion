"""日志适配层：新插件 logger + 旧 runtime/logrotate.py 的 rotate_if_larger。
- logger 主体复用 pc_plugin/log.py（不重复实现）；
- rotate_if_larger 逐字复制自源插件 runtime/logrotate.py:30-57（纯 stdlib；
  严格大于阈值才轮转、path→path.1、os.replace、失败只告警返回 False）。
CUA 旧模块此前从 ..runtime.logrotate 引入它（cua/main.py:58），P4b 改指向本模块。
"""
from __future__ import annotations
import os
from .log import ROOT_NAME, exception, get_logger, log, log_exception  # noqa: F401 - 统一出口
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
def rotate_if_larger(path, max_bytes=DEFAULT_MAX_BYTES, backups=1, mode=None):
    """path 超过 max_bytes 时轮转成 path.1（旧 .1 变 .2 ...）；返回是否真的轮转。
    path / max_bytes / backups 与既有调用点同名同义；mode 给了就对新 .1 显式 chmod
    （保 0o600）。所有失败只告警返回 False。
    """
    try:
        size = os.path.getsize(path)
        limit = int(max_bytes)
    except (OSError, TypeError, ValueError):
        return False
    if size <= limit:
        return False
    try:
        keep = max(1, int(backups or 1))
        for index in range(keep - 1, 0, -1):
            src = "%s.%d" % (path, index)
            dst = "%s.%d" % (path, index + 1)
            if os.path.exists(src):
                os.replace(src, dst)
        target = "%s.1" % (path,)
        os.replace(path, target)
        if mode is not None:
            os.chmod(target, mode)
        log.info("[日志轮转] %s %.1fMB > %.1fMB，转到 %s",
                 path, size / 1048576.0, limit / 1048576.0, target)
        return True
    except OSError as exc:
        log.warning("[日志轮转] 失败（忽略，继续写日志）: %s (%s)", path, exc)
        return False
__all__ = ["ROOT_NAME", "get_logger", "log", "exception", "log_exception",
           "rotate_if_larger", "DEFAULT_MAX_BYTES"]
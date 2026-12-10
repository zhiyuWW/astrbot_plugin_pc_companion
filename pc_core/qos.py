"""后台 QoS（macOS taskpolicy）：让读屏/解析子进程以 background 策略运行，不抢占前台应用。

2026-12 P2-a：截帧（screencapture）与无障碍树解析（osascript / agent-desktop）都是
一次性 CPU/IO 突发，默认 QoS 会与前台 app 争调度。用 `/usr/sbin/taskpolicy -c background`
包一层即可把子进程降到后台策略（实测 taskpolicy 对自身子进程无需 root）。
非 macOS / 没有 taskpolicy 时原样返回 argv（零依赖、可离线单测）。
"""
import os
import shutil

TASKPOLICY = "/usr/sbin/taskpolicy"
BACKGROUND = "background"


def taskpolicy_path():
    """可执行的 taskpolicy 路径；没有返回空串。"""
    for p in (TASKPOLICY, shutil.which("taskpolicy") or ""):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def available():
    return bool(taskpolicy_path())


def wrap(argv, enabled=True):
    """argv → [taskpolicy, -c, background, ...argv]；不可用/已包裹/禁用时原样 list。"""
    args = list(argv or ())
    if not args or not enabled:
        return args
    exe = taskpolicy_path()
    if not exe:
        return args
    if os.path.basename(str(args[0])) == "taskpolicy":
        return args
    return [exe, "-c", BACKGROUND] + args


def info():
    """自检信息（pc_doctor 可用）：是否可用、策略名、路径。"""
    return {"available": available(), "policy": BACKGROUND, "path": taskpolicy_path()}


__all__ = ["TASKPOLICY", "BACKGROUND", "taskpolicy_path", "available", "wrap", "info"]

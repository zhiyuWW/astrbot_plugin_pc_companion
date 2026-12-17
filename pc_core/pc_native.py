"""macOS 原生桌面注入与画面指纹：零第三方依赖，纯 ctypes 直调 CoreGraphics/ApplicationServices。
round16a 近实时 P0 的依据（probe/RESULTS.md 实测，同一台机器 2560×1440）：
  · AX IPC 往返是主成本：单属性读 100–126ms、snapshot 240–500ms（常驻 MCP 也省不掉）；
  · 注入：cliclick 73ms / osascript 104ms / AX press 122–247ms，而
    CGEventCreateMouseEvent/KeyboardEvent + CGEventPost down+up **<0.05ms**；
  · 画面变化：screencapture 固定 ~72ms，而 CGWindowListCreateImage 240×160 + 哈希 **16.4ms**；
  · CGWarpMouseCursorPosition p50 0.017ms。
本模块只提供「单步注入 + 变化确认」的原子能力，接线在 cua/main.py 的 pc_* 工具里；
老路径（cliclick / osascript / agent-desktop）不受影响，本模块任何失败都 fail-open。
★ TCC 授权判定的是**发起进程**（AstrBot.app 及其内嵌 python），不是模块本身：
  从终端/别的 python 调用 ax_trusted() 得到的是那个进程的授权，不能代表 AstrBot。
  真正判定必须在运行中的 AstrBot 里调 pc_doctor(kind=native)。
★ CGEventPost 在未获辅助功能授权时**静默丢弃**、不报错 —— 所以注入函数先查 ax_trusted()，
  未授权一律返回 (False, "need_permission")，绝不假装成功。
"""
from __future__ import annotations
import ctypes
import hashlib
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import zlib
_DARWIN = sys.platform == "darwin"
#: drill 用测试缝：None=走系统真值；True/False=强制模拟授权状态（不改真实 TCC）
_TRUST_OVERRIDE = None
_AS = None
_CG = None
_CF = None
_LOAD_ERR = ""
_LOADED = False
_FW = {
    "AS": "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
    "CG": "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics",
    "CF": "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation",
}
HASH_MAX_W = 240   # 抓图指纹的最大逻辑宽（点）
HASH_MAX_H = 160   # 抓图指纹的最大逻辑高（点）
HASH_SAMPLE = 7    # 哈希采样步长：只读 1/7 字节，够检测变化且 Python 侧成本 μs 级
# --- round16b：抓图后端三级自动选择（quartz → screencapture → none）---------
SCREENCAPTURE = "/usr/sbin/screencapture"  # 系统自带，不依赖 cliclick / agent-desktop
HASH_HARD_TIMEOUT_MS = 250    # 单次抓图硬上限：超时立即降级，绝不拖住工具调用
HASH_SLOW_MS = 200            # 单次超过即判定 quartz 退化（后端切换阈值）
SCREENCAPTURE_TIMEOUT_S = 0.35  # 子进程超时（实测 70–80ms，留余量）
#: 当前生效抓图后端：quartz（~17ms）| screencapture（~75ms）| none
_HASH_BACKEND = "quartz"
_HASH_QUARTZ_TIMEOUTS = 0
_HASH_LOCK = threading.Lock()
_HASH_LAST = {"backend": "", "ms": 0.0, "ok": False, "err": "", "at": 0.0}
_HASH_QUARTZ_LAST = {"ok": False, "ms": 0.0, "err": "not_probed"}
class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]
class CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]
class CGRect(ctypes.Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]
_KCGHIDEVENTTAP = 0           # kCGHIDEventTap：投递到 HID 层（等价真实输入）
_KCGMOUSEEVENTCLICKSTATE = 1  # kCGMouseEventClickState（双击计数）
_KCGWINDOWLISTONSCREENONLY = 1
_KCGNULLWINDOWID = 0
_KCGWINDOWIMAGEDEFAULT = 0
_EV_MOUSE_MOVED = 5
_MOUSE = {"left": (1, 2), "right": (3, 4)}  # (down, up)
_MOD_FLAGS = {
    "cmd": 0x100000, "command": 0x100000, "⌘": 0x100000,
    "shift": 0x20000, "⇧": 0x20000,
    "ctrl": 0x40000, "control": 0x40000, "⌃": 0x40000,
    "alt": 0x80000, "opt": 0x80000, "option": 0x80000, "⌥": 0x80000,
    "fn": 0x800000,
}
#: 键码表（macOS 虚拟键码，US 布局）
KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "eq": 24, "=": 24,
    "9": 25, "7": 26, "minus": 27, "-": 27, "8": 28, "0": 29,
    "rightbracket": 30, "]": 30, "o": 31, "u": 32, "leftbracket": 33, "[": 33,
    "i": 34, "p": 35, "return": 36, "enter": 36, "ret": 36,
    "l": 37, "j": 38, "quote": 39, "'": 39, "k": 40, "semicolon": 41, ";": 41,
    "backslash": 42, "comma": 43, ",": 43, "slash": 44, "/": 44,
    "n": 45, "m": 46, "period": 47, ".": 47,
    "tab": 48, "space": 49, "grave": 50,
    "delete": 51, "backspace": 51, "bs": 51,
    "escape": 53, "esc": 53,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "forwarddelete": 117, "del": 117,
    "left": 123, "right": 124, "down": 125, "up": 126,
}
def available() -> bool:
    """原生通道是否可用（macOS + 框架加载成功）。任何异常都返回 False。"""
    try:
        return _load()
    except Exception:  # noqa: BLE001
        return False
def load_error() -> str:
    return _LOAD_ERR
def _load() -> bool:
    global _AS, _CG, _CF, _LOAD_ERR, _LOADED
    if _LOADED:
        return _AS is not None
    _LOADED = True
    if not _DARWIN:
        _LOAD_ERR = "not-darwin:" + sys.platform
        return False
    try:
        as_ = ctypes.cdll.LoadLibrary(_FW["AS"])
        cg = ctypes.cdll.LoadLibrary(_FW["CG"])
        cf = ctypes.cdll.LoadLibrary(_FW["CF"])
        u = ctypes.c_uint32
        as_.CGEventCreate.restype = ctypes.c_void_p
        as_.CGEventCreate.argtypes = [ctypes.c_void_p]
        as_.CGEventGetLocation.restype = CGPoint
        as_.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        as_.CGWarpMouseCursorPosition.restype = ctypes.c_int32
        as_.CGWarpMouseCursorPosition.argtypes = [CGPoint]
        as_.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        as_.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, u, CGPoint, u]
        as_.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        as_.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        as_.CGEventPost.restype = None
        as_.CGEventPost.argtypes = [u, ctypes.c_void_p]
        as_.CGEventSetFlags.restype = None
        as_.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        as_.CGEventKeyboardSetUnicodeString.restype = None
        as_.CGEventKeyboardSetUnicodeString.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_uint16)]
        as_.AXIsProcessTrusted.restype = ctypes.c_bool
        as_.AXIsProcessTrusted.argtypes = []
        try:  # 双击 clickState（取不到就退化为两次快速点击）
            as_.CGEventSetIntegerValueField.restype = None
            as_.CGEventSetIntegerValueField.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        except AttributeError:
            pass
        cg.CGMainDisplayID.restype = u
        cg.CGMainDisplayID.argtypes = []
        cg.CGDisplayBounds.restype = CGRect
        cg.CGDisplayBounds.argtypes = [u]
        cg.CGDisplayPixelsWide.restype = ctypes.c_size_t
        cg.CGDisplayPixelsWide.argtypes = [u]
        cg.CGDisplayPixelsHigh.restype = ctypes.c_size_t
        cg.CGDisplayPixelsHigh.argtypes = [u]
        cg.CGGetActiveDisplayList.restype = ctypes.c_int32
        cg.CGGetActiveDisplayList.argtypes = [u, ctypes.POINTER(u), ctypes.POINTER(u)]
        cg.CGWindowListCreateImage.restype = ctypes.c_void_p
        cg.CGWindowListCreateImage.argtypes = [CGRect, u, u, u]
        cg.CGImageGetDataProvider.restype = ctypes.c_void_p
        cg.CGImageGetDataProvider.argtypes = [ctypes.c_void_p]
        cg.CGDataProviderCopyData.restype = ctypes.c_void_p
        cg.CGDataProviderCopyData.argtypes = [ctypes.c_void_p]
        cg.CGImageGetWidth.restype = ctypes.c_size_t
        cg.CGImageGetWidth.argtypes = [ctypes.c_void_p]
        try:  # 屏幕录制预授权（10.15+；取不到就当未知 None）
            cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
            cg.CGPreflightScreenCaptureAccess.argtypes = []
        except AttributeError:
            pass
        try:  # 锁屏检测 / 用户静默检测 / 滚轮事件（缺失时按降级处理）
            cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
            cg.CGSessionCopyCurrentDictionary.argtypes = []
            as_.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
            as_.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
            as_.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
            as_.CGEventCreateScrollWheelEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32, ctypes.c_int32]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFDictionaryGetValue.restype = ctypes.c_void_p
            cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            cf.CFBooleanGetValue.restype = ctypes.c_bool
            cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        except AttributeError:
            pass
        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFDataGetLength.restype = ctypes.c_long
        cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
        cf.CFDataGetBytePtr.restype = ctypes.c_void_p
        cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        _AS, _CG, _CF = as_, cg, cf
        return True
    except Exception as exc:  # noqa: BLE001
        _LOAD_ERR = repr(exc)[:240]
        _AS = _CG = _CF = None
        return False
def _release(ptr) -> None:
    """CFRelease（失败忽略）。"""
    try:
        if ptr and _CF is not None:
            _CF.CFRelease(ptr)
    except Exception:  # noqa: BLE001
        pass
def _post(ev) -> bool:
    """把事件投到 HID 层；失败返回 False（不抛）。"""
    try:
        if not ev or _AS is None:
            return False
        _AS.CGEventPost(_KCGHIDEVENTTAP, ev)
        return True
    except Exception:  # noqa: BLE001
        return False
def ax_trusted() -> bool:
    """当前进程是否有「辅助功能」授权（AXIsProcessTrusted）。异常/非 mac 返回 False。"""
    if _TRUST_OVERRIDE is not None:
        return bool(_TRUST_OVERRIDE)
    try:
        if not _load():
            return False
        return bool(_AS.AXIsProcessTrusted())
    except Exception:  # noqa: BLE001
        return False
def screen_recording_trusted():
    """屏幕录制预授权：True/False；取不到（老系统/符号缺失）返回 None。"""
    try:
        if not _load():
            return None
        fn = getattr(_CG, "CGPreflightScreenCaptureAccess", None)
        if fn is None:
            return None
        return bool(fn())
    except Exception:  # noqa: BLE001
        return None
def permission_hint() -> dict:
    """授权指引（不自动弹系统设置窗口）。返回要勾选的 app / 解释器 / 步骤。"""
    exe = ""
    try:
        exe = sys.executable or ""
    except Exception:  # noqa: BLE001
        pass
    return {
        "target_app": "/Applications/AstrBot.app",
        "target_python": exe,
        "accessibility": ("系统设置 > 隐私与安全性 > 辅助功能 → 打开开关并勾选 AstrBot"
                          "（列表里没有就点 + 添加 /Applications/AstrBot.app）。"),
        "screen_recording": ("系统设置 > 隐私与安全性 > 屏幕录制与系统录音 → 勾选 AstrBot；"
                             "改完必须完全退出并重开 AstrBot 进程才生效。"),
        "note": ("授权对象是发起进程：AstrBot.app（及其内嵌 python " + (exe or "?") + "）。"
                 "本模块不自动弹系统设置窗口、不伪造凭据。"),
    }
def screen_geometry():
    """主屏几何（逻辑点）：{display_id, origin, size, pixel, scale, displays}；失败返回 None。
    用 CoreGraphics 直读（非 osascript），实测 <1ms：origin 是主屏左上角（副屏可为负）。
    """
    try:
        if not _load():
            return None
        mid = int(_CG.CGMainDisplayID())
        rc = _CG.CGDisplayBounds(mid)
        w, h = float(rc.size.width), float(rc.size.height)
        pw, ph = int(_CG.CGDisplayPixelsWide(mid)), int(_CG.CGDisplayPixelsHigh(mid))
        n = ctypes.c_uint32(0)
        ids = (ctypes.c_uint32 * 16)()
        try:
            _CG.CGGetActiveDisplayList(16, ids, ctypes.byref(n))
        except Exception:  # noqa: BLE001 - 显示器数量只做参考
            pass
        return {
            "display_id": mid,
            "origin": [round(float(rc.origin.x), 2), round(float(rc.origin.y), 2)],
            "size": [round(w, 2), round(h, 2)],
            "pixel": [pw, ph],
            "scale": round(pw / w, 4) if w > 0 else 0.0,
            "displays": int(n.value),
        }
    except Exception:  # noqa: BLE001
        return None
def parse_combo(combo):
    """解析 "cmd+shift+t" / "enter" / "a" → (keycode, flags, err)。
    返回 (int|None, int, str)。认不出时 keycode=None 且 err 非空（不抛异常）。
    """
    spec = str(combo or "").strip()
    if not spec:
        return None, 0, "empty-combo"
    parts = [p.strip() for p in spec.split("+") if p.strip()]
    if not parts:
        return None, 0, "empty-combo"
    flags = 0
    key = None
    for i, part in enumerate(parts):
        low = part.lower()
        if low in _MOD_FLAGS and i < len(parts) - 1:
            flags |= _MOD_FLAGS[low]
            continue
        if key is not None:
            return None, 0, "multiple-keys:" + spec[:40]
        key = part
    if key is None:
        return None, 0, "no-key:" + spec[:40]
    low = key.lower()
    kc = KEYCODES.get(low)
    if kc is None:
        if len(key) == 1 and key.isupper() and key.lower() in KEYCODES:
            kc = KEYCODES[key.lower()]
            flags |= _MOD_FLAGS["shift"]
        elif len(key) == 1 and len(key.encode("utf-8", "replace")) == 1:
            kc = ord(low)
        else:
            return None, 0, "unknown-key:" + key[:20]
    return int(kc), int(flags), ""
def warp(x, y):
    """把光标瞬移到 (x, y)（逻辑点）；返回 (ok, err)。"""
    try:
        if not _load():
            return False, "unavailable:" + _LOAD_ERR
        reason = input_block_reason()
        if reason:
            return False, reason
        rc = _AS.CGWarpMouseCursorPosition(CGPoint(float(x), float(y)))
        return (rc == 0), ("" if rc == 0 else "warp-rc=%s" % rc)
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]
def cursor_pos():
    """读当前光标位置 [x, y]（逻辑点）；失败返回 None。"""
    try:
        if not _load():
            return None
        ev = _AS.CGEventCreate(None)
        if not ev:
            return None
        try:
            p = _AS.CGEventGetLocation(ev)
        finally:
            _release(ev)
        return [round(float(p.x), 2), round(float(p.y), 2)]
    except Exception:  # noqa: BLE001
        return None
def event_post_move(x, y):
    """投递一个 mouseMoved 事件（会真正移动光标）→ (ok, err)。用于注入自证。"""
    try:
        if not _load():
            return False, "unavailable:" + _LOAD_ERR
        if not ax_trusted():
            return False, "need_permission"
        reason = input_block_reason()
        if reason:
            return False, reason
        ev = _AS.CGEventCreateMouseEvent(None, _EV_MOUSE_MOVED,
                                         CGPoint(float(x), float(y)), 0)
        if not ev:
            return False, "create-event-failed"
        try:
            if not _post(ev):
                return False, "post-failed"
        finally:
            _release(ev)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]
_HELD_KEYS = set()


def _release_held_keys_atexit():
    try:
        release_held_keys()
    except Exception:  # noqa: BLE001
        pass


import atexit as _atexit
_atexit.register(_release_held_keys_atexit)


def session_locked():
    """检测 macOS 当前桌面会话是否锁屏；非 macOS 或无法读取返回 None。"""
    if not _load():
        return None
    try:
        d = _CG.CGSessionCopyCurrentDictionary()
        if not d:
            return None
        try:
            key = _CF.CFStringCreateWithCString(None, b"CGSSessionScreenIsLocked", 0x08000100)
            if not key:
                return None
            try:
                val = _CF.CFDictionaryGetValue(d, key)
                return bool(_CF.CFBooleanGetValue(val)) if val else False
            finally:
                _release(key)
        finally:
            _release(d)
    except Exception:  # noqa: BLE001
        return None


def user_idle_seconds():
    """距离用户最近一次物理键鼠输入的秒数（HIDSystemState）；不可用返回 None。"""
    if not _load():
        return None
    try:
        sec = float(_AS.CGEventSourceSecondsSinceLastEventType(1, 0xFFFFFFFF))
        return sec if sec >= 0.0 else None
    except Exception:  # noqa: BLE001
        return None


def input_block_reason(quiet_ms=500) -> str:
    """单次采样，不等待。HIDSystemState 排除合并会话中的程序事件。"""
    if session_locked() is True:
        return "SESSION_LOCKED"
    if quiet_ms <= 0:
        return ""
    idle = user_idle_seconds()
    return "USER_ACTIVE" if idle is not None and idle < quiet_ms / 1000.0 else ""


def wait_user_quiet(quiet_ms=500, budget_ms=1000):
    deadline = time.perf_counter() + max(0.0, float(budget_ms) / 1000.0)
    while True:
        reason = input_block_reason(float(quiet_ms))
        remaining = deadline - time.perf_counter()
        if reason != "USER_ACTIVE" or remaining <= 0:
            return not reason, reason
        time.sleep(min(0.05, remaining))


def _hold(seconds, stopped=None):
    while seconds > 0:
        if stopped and stopped():
            return "USER_STOPPED"
        interval = min(0.05, seconds)
        time.sleep(interval)
        seconds -= interval
        reason = input_block_reason()
        if reason:
            return reason
    return ""


def _mouse_event(kind, x, y, btn, count=0):
    ev = _AS.CGEventCreateMouseEvent(None, kind, CGPoint(x, y), int(btn == "right"))
    if not ev:
        return "create-event-failed"
    try:
        if count:
            _AS.CGEventSetIntegerValueField(ev, _KCGMOUSEEVENTCLICKSTATE, count)
        return "" if _post(ev) else "post-failed"
    finally:
        _release(ev)


def cg_click(x, y, button="left", clicks=1, hold_ms=0, *, stopped=None):
    """原生鼠标点击（down+up，<0.05ms；支持 hold_ms 长按）：返回 (ok, err)。
    未授权 → (False, "need_permission")（CGEventPost 会被系统静默丢弃，不能假装成功）。
    """
    try:
        if not _load():
            return False, "unavailable:" + _LOAD_ERR
        if not ax_trusted():
            return False, "need_permission"
        btn = str(button or "left").strip().lower()
        if btn not in _MOUSE:
            return False, "bad-button:" + btn[:16]
        try:
            n = max(1, min(3, int(clicks or 1)))
        except (TypeError, ValueError):
            return False, "bad-clicks"
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            return False, "bad-coords"
        hold = max(0.0, min(5000.0, float(hold_ms or 0))) / 1000.0
        ok, err = warp(fx, fy)
        if not ok:
            return False, err
        err = _mouse_event(_EV_MOUSE_MOVED, fx, fy, "left")
        if err:
            return False, err
        down_type, up_type = _MOUSE[btn]
        for count in range(1, n + 1):
            err = input_block_reason() or _mouse_event(down_type, fx, fy, btn, count)
            if err:
                return False, err
            try:
                reason = _hold(hold, stopped)
            finally:
                err = _mouse_event(up_type, fx, fy, btn, count)
            if reason or err:
                return False, reason or err
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]
def cg_scroll(x, y, delta_y=0, delta_x=0):
    """原生滚轮（按行滚动，正值向上/向左）：返回 (ok, err)。"""
    try:
        if not _load():
            return False, "unavailable:" + _LOAD_ERR
        if not ax_trusted():
            return False, "need_permission"
        dy = max(-20, min(20, int(delta_y or 0)))
        dx = max(-20, min(20, int(delta_x or 0)))
        if dy == 0 and dx == 0:
            return False, "zero-scroll"
        ok, err = warp(float(x), float(y))
        if not ok:
            return False, err
        ev = _AS.CGEventCreateScrollWheelEvent(None, 1, 2, dy, dx)
        if not ev:
            return False, "create-event-failed"
        try:
            if not _post(ev):
                return False, "post-failed"
        finally:
            _release(ev)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]


def cg_drag(x1, y1, x2, y2, button="left", steps=10, duration_ms=120, *, stopped=None):
    """原生鼠标拖拽（down -> 线性插值 dragged -> up，异常必释放）：返回 (ok, err)。"""
    try:
        if not _load():
            return False, "unavailable:" + _LOAD_ERR
        if not ax_trusted():
            return False, "need_permission"
        btn = str(button or "left").strip().lower()
        if btn not in _MOUSE:
            return False, "bad-button:" + btn[:16]
        fx1, fy1, fx2, fy2 = float(x1), float(y1), float(x2), float(y2)
        n = max(1, min(60, int(steps or 10)))
        dt = max(0.0, min(2000.0, float(duration_ms or 0))) / 1000.0 / n
        down_type, up_type = _MOUSE[btn]
        drag_type = 6 if btn == "left" else 7
        ok, err = warp(fx1, fy1)
        if not ok:
            return False, err
        px, py = fx1, fy1
        err = _mouse_event(down_type, px, py, btn)
        if err:
            return False, err
        try:
            for i in range(1, n + 1):
                if stopped and stopped():
                    err = "USER_STOPPED"
                    break
                err = input_block_reason()
                if err:
                    break
                t = i / n
                x = fx1 + (fx2 - fx1) * t
                y = fy1 + (fy2 - fy1) * t
                err = _mouse_event(drag_type, x, y, btn)
                if err:
                    break
                px, py = x, y
                err = _hold(dt, stopped)
                if err:
                    break
        finally:
            up_err = _mouse_event(up_type, px, py, btn)
        return not (err or up_err), err or up_err
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]


def cg_key_event(key, direction="down"):
    """单键按下或释放（direction='down'|'up'），用于动作游戏持续按键；自动登记以防卡键。"""
    try:
        if not _load():
            return False, "unavailable:" + _LOAD_ERR
        if not ax_trusted():
            return False, "need_permission"
        d = str(direction or "").strip().lower()
        if d not in ("down", "up"):
            return False, "bad-direction:" + d[:16]
        kc, flags, err = parse_combo(key)
        if kc is None:
            return False, "bad-key:" + str(err or "")[:60]
        with _KEY_LOCK:
            return _key_event(kc, d == "down", flags)
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]


_KEY_LOCK = threading.Lock()


def _key_event(kc, down, flags=0, buf=None):
    # 调用者持锁，保证投递和登记不会被并发清理拆开。
    if down:
        reason = input_block_reason()
        if reason:
            return False, reason
    elif kc not in _HELD_KEYS:
        return False, "key-not-held"
    ev = _AS.CGEventCreateKeyboardEvent(None, kc, down)
    if not ev:
        return False, "create-event-failed"
    try:
        if flags:
            _AS.CGEventSetFlags(ev, ctypes.c_uint64(flags))
        if buf is not None:
            _AS.CGEventKeyboardSetUnicodeString(ev, len(buf), buf)
        if not _post(ev):
            return False, "post-failed"
        if down:
            _HELD_KEYS.add(kc)
        else:
            _HELD_KEYS.discard(kc)
        return True, ""
    finally:
        _release(ev)


def fallback_block(error):
    """仅在确认未开始投递时允许切换引擎。创建失败也可能发生在 up。"""
    error = str(error or "")
    if error == "need_permission" or error.startswith(("unavailable:", "bad-combo:")):
        return ""
    if error in ("USER_ACTIVE", "SESSION_LOCKED", "WINDOW_CHANGED", "USER_STOPPED"):
        return error
    return "DELIVERY_UNKNOWN"


def _tap(kc, flags=0, buf=None):
    with _KEY_LOCK:
        if kc in _HELD_KEYS:
            return False, "key-already-held"
        ok, err = _key_event(kc, True, flags, buf)
        return _key_event(kc, False, flags) if ok else (False, err)


def release_held_keys():
    """仅清理本模块已投递的按键。失败项保留供重试。"""
    with _KEY_LOCK:
        if not _HELD_KEYS or not _load() or not ax_trusted():
            return 0
        released = 0
        for kc in tuple(_HELD_KEYS):
            try:
                ok, _ = _key_event(kc, False)
                released += int(ok)
            except Exception:  # 一个键创建失败不影响其他键
                continue
        return released


def cg_key(combo):
    """发送按键组合（如 "cmd+a" / "enter"）：返回 (ok, err)。未授权返回 need_permission。"""
    try:
        if not _load():
            return False, "unavailable:" + _LOAD_ERR
        kc, flags, err = parse_combo(combo)
        if kc is None:
            return False, "bad-combo:" + str(err or "")[:60]
        if not ax_trusted():
            return False, "need_permission"
        return _tap(kc, flags)
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]
def _utf16_chunks(text, limit=16):
    """按 UTF-16 码元切块（不切开代理对/emoji），每块 ≤limit 码元。"""
    out = []
    buf = ""
    used = 0
    for ch in str(text or ""):
        n = len(ch.encode("utf-16-le", "surrogatepass")) // 2
        if buf and used + n > limit:
            out.append(buf)
            buf, used = "", 0
        buf += ch
        used += n
    if buf:
        out.append(buf)
    return out
def cg_type(text):
    """用 Unicode 字符串事件打字（支持中文/emoji）：返回 (ok, err)。
    走 CGEventKeyboardSetUnicodeString，不依赖剪贴板、不经过键盘布局。
    """
    try:
        if not _load():
            return False, "unavailable:" + _LOAD_ERR
        body = str(text or "")
        if not body:
            return False, "empty-text"
        if not ax_trusted():
            return False, "need_permission"
        for chunk in _utf16_chunks(body):
            units = chunk.encode("utf-16-le", "surrogatepass")
            n = len(units) // 2
            buf = (ctypes.c_uint16 * n).from_buffer_copy(units)
            ok, err = _tap(0, buf=buf)
            if not ok:
                return False, err
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]
def hash_rect(x, y, w, h):
    """把请求区域裁成 ≤240×160 点、以原区域中心为中心的抓图矩形 (x, y, w, h)（纯函数）。
    幂等：对已裁剪的矩形再裁一次结果不变（drill 断言）。
    """
    try:
        fx, fy, fw, fh = float(x), float(y), float(w), float(h)
    except (TypeError, ValueError):
        fx, fy, fw, fh = 0.0, 0.0, float(HASH_MAX_W), float(HASH_MAX_H)
    fw = fw if fw > 0 else float(HASH_MAX_W)
    fh = fh if fh > 0 else float(HASH_MAX_H)
    rw = max(1, int(round(min(fw, float(HASH_MAX_W)))))
    rh = max(1, int(round(min(fh, float(HASH_MAX_H)))))
    cx = fx + fw / 2.0
    cy = fy + fh / 2.0
    return (int(round(cx - rw / 2.0)), int(round(cy - rh / 2.0)), rw, rh)
def hash_bytes(raw):
    """像素字节 → 稳定整数指纹（sha1 采样 1/7 字节）：同样字节同值。"""
    try:
        data = bytes(raw or b"")
        if not data:
            return 0
        digest = hashlib.sha1(data[::HASH_SAMPLE]).digest()
        return int.from_bytes(digest[:8], "big")
    except Exception:  # noqa: BLE001
        return 0
def hash_backend() -> str:
    """当前实际生效的抓图后端：quartz | screencapture | none（进程内自动选择、sticky 降级）。"""
    return str(_HASH_BACKEND)
def hash_stats() -> dict:
    """最近一次抓图的后端/耗时/错误 + quartz 超时次数（只读，任何异常都不抛）。"""
    try:
        with _HASH_LOCK:
            return {"backend": str(_HASH_BACKEND), "last": dict(_HASH_LAST),
                    "quartz_timeouts": int(_HASH_QUARTZ_TIMEOUTS),
                    "quartz_last": dict(_HASH_QUARTZ_LAST)}
    except Exception:  # noqa: BLE001
        return {"backend": str(_HASH_BACKEND), "last": {}, "quartz_timeouts": 0,
                "quartz_last": {}}
def hash_reset(backend="quartz") -> None:
    """drill 测试缝：复位后端与统计（生产路径不调用）。"""
    global _HASH_BACKEND, _HASH_QUARTZ_TIMEOUTS
    _HASH_BACKEND = str(backend or "quartz")
    _HASH_QUARTZ_TIMEOUTS = 0
def _hash_record(backend, ms, ok, err=""):
    """记录最近一次抓图（只做统计，失败忽略）。"""
    global _HASH_LAST
    try:
        item = {"backend": str(backend), "ms": round(float(ms), 2), "ok": bool(ok),
                "err": str(err or "")[:160], "at": round(time.time(), 3)}
        with _HASH_LOCK:
            _HASH_LAST = item
    except Exception:  # noqa: BLE001
        pass
def _degrade_hash(reason):
    """quartz → screencapture（sticky：进程内不再回头，避免每次工具调用再被 30s 卡住）。"""
    global _HASH_BACKEND, _HASH_QUARTZ_LAST
    try:
        if _HASH_BACKEND == "quartz":
            _HASH_BACKEND = "screencapture"
            _HASH_QUARTZ_LAST = {"ok": False, "ms": 0.0, "err": str(reason or "")[:120]}
    except Exception:  # noqa: BLE001
        pass
def _hash_quartz(x, y, w, h):
    """Quartz 直读（首选后端）：返回 (hash|None, err)。
    注意 CGWindowListCreateImage 是同步 C 调用：WindowServer 异常期会阻塞 ~30s
    （实测 30002–30060ms），必须由 _hash_quartz_budgeted 套硬超时后再调用。
    """
    data = None
    img = None
    try:
        if not _load():
            return None, "unavailable:" + _LOAD_ERR
        rx, ry, rw, rh = hash_rect(x, y, w, h)
        img = _CG.CGWindowListCreateImage(
            CGRect(CGPoint(float(rx), float(ry)), CGSize(float(rw), float(rh))),
            _KCGWINDOWLISTONSCREENONLY, _KCGNULLWINDOWID, _KCGWINDOWIMAGEDEFAULT)
        if not img:
            return None, "null-image"
        prov = _CG.CGImageGetDataProvider(img)
        if not prov:
            return None, "null-provider"
        data = _CG.CGDataProviderCopyData(prov)
        if not data:
            return None, "null-data"
        n = int(_CF.CFDataGetLength(data))
        ptr = _CF.CFDataGetBytePtr(data)
        if n <= 0 or not ptr:
            return None, "empty-data"
        return hash_bytes(ctypes.string_at(ptr, n)), ""
    except Exception as exc:  # noqa: BLE001
        return None, repr(exc)[:160]
    finally:
        _release(data)
        _release(img)
def _hash_quartz_budgeted(x, y, w, h, timeout_ms=HASH_HARD_TIMEOUT_MS):
    """带硬超时的 Quartz 抓图 → (hash|None, ms, timed_out, err)。
    Python 无法中断同步 C 调用：把抓图放进 daemon 线程、等 timeout_ms；超时就放弃该线程
    （系统恢复后它自己退出），调用方立即降级。这样单次调用最长就是 timeout_ms。
    """
    box = {}
    done = threading.Event()
    def _work():
        t0 = time.perf_counter()
        try:
            box["hash"], box["err"] = _hash_quartz(x, y, w, h)
        except Exception as exc:  # noqa: BLE001
            box["hash"], box["err"] = None, repr(exc)[:160]
        finally:
            box["ms"] = (time.perf_counter() - t0) * 1000.0
            done.set()
    th = threading.Thread(target=_work, name="cg-hash-quartz", daemon=True)
    t0 = time.perf_counter()
    th.start()
    if not done.wait(max(0.01, float(timeout_ms) / 1000.0)):
        return None, round((time.perf_counter() - t0) * 1000.0, 2), True, "quartz-timeout"
    return box.get("hash"), round(float(box.get("ms") or 0.0), 2), False, str(box.get("err") or "")
def _png_pixels(raw):
    """最小 PNG 解码（8bit、非隔行、color type 2/6）→ 去 filter 的像素字节；不支持返回 None。
    只用 stdlib zlib，不引第三方图像库（screencapture 实测输出 RGBA8 非隔行）。
    """
    try:
        data = bytes(raw or b"")
        if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        pos, w, h, depth, ctype, interlace, idat = 8, 0, 0, 0, 0, 0, []
        while pos + 8 <= len(data):
            ln = int.from_bytes(data[pos:pos + 4], "big")
            typ = data[pos + 4:pos + 8]
            chunk = data[pos + 8:pos + 8 + ln]
            if typ == b"IHDR" and len(chunk) >= 13:
                w = int.from_bytes(chunk[0:4], "big")
                h = int.from_bytes(chunk[4:8], "big")
                depth, ctype, interlace = chunk[8], chunk[9], chunk[12]
            elif typ == b"IDAT":
                idat.append(chunk)
            elif typ == b"IEND":
                break
            pos += 12 + ln
        if w <= 0 or h <= 0 or depth != 8 or interlace != 0:
            return None
        channels = {2: 3, 6: 4}.get(ctype)
        if not channels:
            return None
        body = zlib.decompress(b"".join(idat))
        stride = int(w) * channels
        if len(body) < int(h) * (stride + 1):
            return None
        out = bytearray(int(h) * stride)
        prev = bytearray(stride)
        src = 0
        for row in range(int(h)):
            ft = body[src]
            cur = bytearray(body[src + 1:src + 1 + stride])
            src += stride + 1
            if ft == 1:
                for i in range(channels, stride):
                    cur[i] = (cur[i] + cur[i - channels]) & 0xFF
            elif ft == 2:
                for i in range(stride):
                    cur[i] = (cur[i] + prev[i]) & 0xFF
            elif ft == 3:
                for i in range(stride):
                    left = cur[i - channels] if i >= channels else 0
                    cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 0xFF
            elif ft == 4:
                for i in range(stride):
                    a = cur[i - channels] if i >= channels else 0
                    b = prev[i]
                    c = prev[i - channels] if i >= channels else 0
                    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    cur[i] = (cur[i] + pr) & 0xFF
            elif ft != 0:
                return None
            out[row * stride:(row + 1) * stride] = cur
            prev = cur
        return bytes(out)
    except Exception:  # noqa: BLE001
        return None
def _hash_screencapture(x, y, w, h):
    """兜底后端：screencapture -x -R 子进程抓图（实测 70–80ms）→ (hash|None, ms, err)。
    ★ -R 用**逻辑坐标**（与 Quartz 同一坐标系）；输出像素可能带 Retina 倍率，
    解码后按像素字节哈希（不依赖文件名/时间戳），跨调用稳定。
    """
    rx, ry, rw, rh = hash_rect(x, y, w, h)
    path = ""
    try:
        exe = SCREENCAPTURE if os.path.exists(SCREENCAPTURE) else "screencapture"
        fd, path = tempfile.mkstemp(prefix="cg_hash_", suffix=".png")
        os.close(fd)
        try:
            os.unlink(path)  # screencapture 不写已存在文件，避免拿到旧图
        except OSError:
            pass
        t0 = time.perf_counter()
        cp = subprocess.run(
            [exe, "-x", "-R", "%d,%d,%d,%d" % (rx, ry, rw, rh), path],
            capture_output=True, timeout=SCREENCAPTURE_TIMEOUT_S)
        ms = (time.perf_counter() - t0) * 1000.0
        if cp.returncode != 0:
            return None, round(ms, 2), "rc=%s %s" % (
                cp.returncode, (cp.stderr or b"")[:120].decode("utf-8", "replace"))
        with open(path, "rb") as f:
            raw = f.read()
        pixels = _png_pixels(raw)
        if pixels is None:
            return None, round(ms, 2), "png-decode-failed:" + str(len(raw))
        return hash_bytes(pixels), round(ms, 2), ""
    except subprocess.TimeoutExpired:
        return None, round(SCREENCAPTURE_TIMEOUT_S * 1000.0, 2), "screencapture-timeout"
    except Exception as exc:  # noqa: BLE001
        return None, 0.0, repr(exc)[:160]
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
def cg_hash(x, y, w, h):
    """抓 ≤240×160 点区域并返回整数指纹；三级后端自动选择（round16b）。
    ① Quartz CGWindowListCreateImage（实测 ~17ms）；
    ② 单次 >200ms 或超时（硬上限 250ms）→ 进程内 sticky 降级 screencapture（~75ms）；
    ③ 两条都失败 → None（调用方按 AX 变更检测兜底）。
    单次调用最长 ≤ HASH_HARD_TIMEOUT_MS（超时那次直接返回 None，不追加子进程），
    绝不拖住工具调用。当前后端用 hash_backend() / hash_stats() 读取。
    """
    global _HASH_QUARTZ_TIMEOUTS
    try:
        if _HASH_BACKEND == "none":
            return None
        if _HASH_BACKEND == "quartz":
            hv, ms, timed_out, err = _hash_quartz_budgeted(x, y, w, h)
            if timed_out:
                with _HASH_LOCK:
                    _HASH_QUARTZ_TIMEOUTS += 1
                _hash_record("quartz", ms, False, "timeout>%dms" % HASH_HARD_TIMEOUT_MS)
                _degrade_hash("timeout>%dms" % HASH_HARD_TIMEOUT_MS)
                return None  # 守硬上限：本次不追加 screencapture
            if hv is not None and ms <= HASH_SLOW_MS:
                with _HASH_LOCK:
                    _HASH_QUARTZ_TIMEOUTS = 0
                _hash_record("quartz", ms, True, "")
                return hv
            # 快但拿不到图，或单次 >200ms：降级并当场用兜底完成这次请求
            _degrade_hash(str(err or ("slow:%sms" % ms)))
            _hash_record("quartz", ms, False, str(err or ("slow:%sms" % ms)))
        hv, ms, err = _hash_screencapture(x, y, w, h)
        if hv is not None:
            _hash_record("screencapture", ms, True, "")
            return hv
        _hash_record("screencapture", ms, False, err)
        return None
    except Exception:  # noqa: BLE001
        return None
_LAST_PROBE = {"rect": None, "hash": None, "t": 0.0}
_LAST_PROBE_END_AT = 0.0
_PROBE_LOCK = threading.Lock()
def _rect_near(a, b, tol=4):
    """同区域判定：rect 四元组各差 ≤tol（跨 app 换区域必重取）。"""
    try:
        return (abs(int(a[0]) - int(b[0])) <= tol and abs(int(a[1]) - int(b[1])) <= tol
                and abs(int(a[2]) - int(b[2])) <= tol and abs(int(a[3]) - int(b[3])) <= tol)
    except (TypeError, ValueError, IndexError, KeyError):
        return False
def click_probe_begin(x, y):
    """坐标点击前的基线指纹（点击点中心 240×160）；失败返回 None，绝不阻塞点击。
    round19b：连击/连续同点复用上次 click_probe_end 的哈希作基线（省一次抓图，
    40.8ms → ~17ms）；缓存按 rect±4px、3s 内有效，跨 app 换区域必重取。
    """
    try:
        rx, ry, rw, rh = hash_rect(float(x) - HASH_MAX_W / 2.0,
                                   float(y) - HASH_MAX_H / 2.0, HASH_MAX_W, HASH_MAX_H)
        rect = [rx, ry, rw, rh]
        now = time.perf_counter()
        with _PROBE_LOCK:
            cached = dict(_LAST_PROBE)
        if (cached.get("hash") is not None and (now - float(cached.get("t") or 0.0)) < 3.0
                and _rect_near(cached.get("rect"), rect)):
            return {"hash": cached["hash"], "rect": rect, "t0": now,
                    "backend": hash_backend(), "cached": True}
        hv = cg_hash(rx, ry, rw, rh)
        if hv is None:
            return None
        return {"hash": hv, "rect": rect, "t0": now, "backend": hash_backend(),
                "cached": False}
    except Exception:  # noqa: BLE001
        return None

def click_settle_seconds():
    return 0.005 if time.perf_counter() - float(_LAST_PROBE_END_AT or 0.0) < 0.3 else 0.02


def click_probe_end(probe, settle=None):
    """点击后的变化探测：返回 {changed, confirm_ms, probe_ms, backend}；不可用返回 None。
    confirm_ms = settle + 抓图总开销；probe_ms = 本次实际抓图耗时。距上次 end <300ms
    （连击）settle 降到 5ms；结果写回 _LAST_PROBE 供下次 begin 直接复用。全 fail-open。
    """
    global _LAST_PROBE_END_AT
    try:
        if not isinstance(probe, dict) or not probe.get("rect"):
            return None
        if settle is None:
            settle = click_settle_seconds()
        if settle:
            time.sleep(max(0.0, min(0.2, float(settle))))
        rx, ry, rw, rh = probe["rect"]
        t_hash = time.perf_counter()
        hv = cg_hash(rx, ry, rw, rh)
        probe_ms = round((time.perf_counter() - t_hash) * 1000.0, 2)
        if hv is None:
            return None
        result = {"changed": bool(hv != probe.get("hash")),
                  "confirm_ms": round((time.perf_counter()
                                       - float(probe.get("t0") or 0)) * 1000.0, 1),
                  "probe_ms": probe_ms,
                  "backend": hash_backend()}
        with _PROBE_LOCK:
            _LAST_PROBE["rect"] = list(probe["rect"])
            _LAST_PROBE["hash"] = hv
            _LAST_PROBE["t"] = time.perf_counter()
        _LAST_PROBE_END_AT = time.perf_counter()
        return result
    except Exception:  # noqa: BLE001
        return None
def _bench_warp(n=20):
    """warp 往返 p50/p95（含还原光标）。"""
    try:
        home = cursor_pos()
        if home is None:
            return {"ok": False}
        xs = []
        for i in range(max(1, int(n))):
            t = time.perf_counter()
            warp(home[0] + 20 + (i % 5), home[1] + 10 + (i % 7))
            xs.append((time.perf_counter() - t) * 1000.0)
        warp(home[0], home[1])
        xs.sort()
        return {"ok": True, "n": len(xs),
                "p50_ms": round(xs[len(xs) // 2], 4),
                "p95_ms": round(xs[min(len(xs) - 1, int(len(xs) * 0.95))], 4),
                "min_ms": round(xs[0], 4), "max_ms": round(xs[-1], 4),
                "cursor_restored": cursor_pos() == home}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": repr(exc)[:160]}
def _bench_hash(geo, n=5):
    """同区域连续抓图指纹：耗时分布 + 是否稳定（distinct=1 表示画面静止）。"""
    try:
        size = (geo or {}).get("size") or [1280, 800]
        w, h = int(size[0]) or 1280, int(size[1]) or 800
        rx = max(0, w // 2 - int(HASH_MAX_W) // 2)
        ry = max(0, h // 2 - int(HASH_MAX_H) // 2)
        xs, hs = [], []
        for _ in range(max(1, int(n))):
            t = time.perf_counter()
            hs.append(cg_hash(rx, ry, HASH_MAX_W, HASH_MAX_H))
            xs.append((time.perf_counter() - t) * 1000.0)
        xs.sort()
        ok = [x for x in hs if x is not None]
        return {"ok": bool(ok), "n": len(xs), "backend": hash_backend(),
                "p50_ms": round(xs[len(xs) // 2], 2),
                "p95_ms": round(xs[min(len(xs) - 1, int(len(xs) * 0.95))], 2),
                "min_ms": round(xs[0], 2), "max_ms": round(xs[-1], 2),
                "distinct": len(set(ok)), "rect": [rx, ry, int(HASH_MAX_W), int(HASH_MAX_H)]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": repr(exc)[:160]}
def _prove_move(geo):
    """注入自证 A：CGEventPost 投递 mouseMoved，再用 CGEventGetLocation 读回真实光标。
    无害可逆：只移动光标 + 立刻还原，不点任何控件。这是「CGEventPost 生效与否」的直接证据。
    """
    try:
        home = cursor_pos()
        if home is None:
            return {"ok": False, "why": "读不到光标位置"}
        size = (geo or {}).get("size") or [2560, 1440]
        sw, sh = float(size[0]), float(size[1])
        dx = 37.0 if home[0] + 37.0 < sw - 2 else -37.0
        dy = 23.0 if home[1] + 23.0 < sh - 2 else -23.0
        tx, ty = home[0] + dx, home[1] + dy
        ok, err = event_post_move(tx, ty)
        time.sleep(0.05)
        after = cursor_pos()
        warp(home[0], home[1])
        moved = bool(after and abs(after[0] - tx) < 2.0 and abs(after[1] - ty) < 2.0)
        return {"ok": bool(ok and moved), "method": "CGEventPost(mouseMoved) → CGEventGetLocation",
                "before": home, "target": [round(tx, 1), round(ty, 1)],
                "after": after, "moved": moved, "err": ("" if ok else str(err)),
                "cursor_restored": cursor_pos() == home}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "why": repr(exc)[:160]}
def _probe_backends(geo):
    """doctor 用：分别测量 quartz / screencapture 两条抓图通道（只读，不改画面）。
    WindowServer 异常期 quartz 会挂 ~30s：所以只在当前后端还是 quartz 时才真测（套 250ms
    超时并当场降级），已降级则直接报告上次的 quartz 失败记录，不再制造挂起线程。
    """
    try:
        size = (geo or {}).get("size") or [1280, 800]
        rx = max(0, int(float(size[0])) // 2 - int(HASH_MAX_W) // 2)
        ry = max(0, int(float(size[1])) // 2 - int(HASH_MAX_H) // 2)
        out = {"screen_w": int(float(size[0])), "screen_h": int(float(size[1]))}
        if hash_backend() == "quartz":
            hv, ms, timed_out, err = _hash_quartz_budgeted(rx, ry, HASH_MAX_W, HASH_MAX_H)
            out["quartz"] = {"ok": bool(hv is not None and not timed_out),
                             "ms": ms, "timed_out": bool(timed_out), "err": err}
            if timed_out:
                global _HASH_QUARTZ_LAST
                _HASH_QUARTZ_LAST = {"ok": False, "ms": ms, "err": "timeout"}
                _degrade_hash("doctor-timeout")
        else:
            last = dict(_HASH_QUARTZ_LAST)
            out["quartz"] = {"ok": False, "ms": last.get("ms", 0.0), "skipped": True,
                             "err": str(last.get("err") or "degraded")}
        hv2, ms2, err2 = _hash_screencapture(rx, ry, HASH_MAX_W, HASH_MAX_H)
        out["screencapture"] = {"ok": hv2 is not None, "ms": ms2, "err": err2}
        return out
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": repr(exc)[:160]}
def doctor(ax_probe=None, inject=True):
    """原生通道体检（只读自证；pc_doctor(kind=native) 的实现）。
    ax_probe：可选回调，由调用方做「键盘注入 + AX 回读」自证（pc_ax 在 main 里），
    返回 dict 原样并入 inject_ax（注入前/后 AX 值）。
    inject=False 时跳过光标移动自证（drill 用，避免动指针）。
    """
    out = {"ok": False}
    try:
        out["os"] = platform.mac_ver()[0] or ""
        out["python"] = (sys.version.split()[0] if sys.version else "") + " / " + (sys.executable or "")
        out["available"] = available()
        out["load_error"] = _LOAD_ERR
        out["ax_trusted"] = ax_trusted()
        out["screen_recording"] = screen_recording_trusted()
        geo = screen_geometry()
        out["geometry"] = geo
        if out["available"]:
            out["warp"] = _bench_warp()
            out["hash_probe"] = _probe_backends(geo)
            out["cg_hash"] = _bench_hash(geo)
            if inject:
                out["inject_move"] = _prove_move(geo)
                if callable(ax_probe):
                    try:
                        out["inject_ax"] = ax_probe()
                    except Exception as exc:  # noqa: BLE001 - 自证失败只报告，不抛
                        out["inject_ax"] = {"ok": False, "why": repr(exc)[:200]}
        else:
            out["warp"] = {"ok": False, "why": "native-unavailable"}
            out["cg_hash"] = {"ok": False, "why": "native-unavailable"}
            out["hash_probe"] = {"ok": False, "why": "native-unavailable"}
        # round16b：每次返回都带「当前实际生效后端」（hash: quartz|screencapture|none）
        out["hash_backend"] = hash_backend()
        out["inject_backend"] = ("native" if (out["available"] and out["ax_trusted"])
                                 else "none")
        out["hash_stats"] = hash_stats()
        out["backends"] = {"hash": out["hash_backend"], "inject": out["inject_backend"]}
        if not out["ax_trusted"] or out["screen_recording"] is False:
            out["permission_hint"] = permission_hint()
        move_ok = bool((out.get("inject_move") or {}).get("ok"))
        ax_ok = bool((out.get("inject_ax") or {}).get("ok"))
        out["injection_works"] = move_ok or ax_ok
        out["ok"] = bool(out["available"] and out["ax_trusted"])
    except Exception as exc:  # noqa: BLE001 - 体检自身绝不抛
        out["err"] = repr(exc)[:200]
    return out
__all__ = ["available", "load_error", "ax_trusted", "screen_recording_trusted",
           "permission_hint", "screen_geometry", "parse_combo", "warp", "cursor_pos",
           "event_post_move", "cg_click", "cg_key", "cg_type", "hash_rect", "hash_bytes",
           "cg_hash", "click_probe_begin", "click_probe_end", "doctor", "KEYCODES",
           "hash_backend", "hash_stats", "hash_reset",
           "HASH_MAX_W", "HASH_MAX_H"]

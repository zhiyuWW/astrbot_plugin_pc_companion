"""macOS 桌面看屏与鼠标键盘（纯 stdlib + 可选 PIL），可离线单测。

坐标约定：
- screencapture 出的是**像素**，System Events / cliclick 吃的是**逻辑点**；
  两者差 scale 倍（Retina 2，普通屏 1），由 compute_scale 动态算，不写死。
- region 用逻辑点写（与 screencapture -R 一致），带 region 时按 region 大小算 scale。

不依赖 pyobjc / pyautogui / nut.js；cliclick 只做可选加速（没装也能截图、发键盘）。
系统调用一律带超时；不打印、不记录屏幕内容。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

from pc_core import qos

SCREENCAPTURE = "/usr/sbin/screencapture"
OSASCRIPT = "/usr/bin/osascript"
PBCOPY = "/usr/bin/pbcopy"
PBPASTE = "/usr/bin/pbpaste"
CLICLICK = "cliclick"

SHOT_MAX_WIDTH = 1280
SHOT_QUALITY = 70
ACTIONS_PER_MINUTE = 30
SYSTEM_TIMEOUT = 10
ELEMENTS_TIMEOUT = 8

# 总开关关掉时的统一文案（main.py 与测试共用，避免两处漂移）
CUA_OFF_MSG = "桌面控制已在面板关闭（插件设置里的 cua_enabled），要用先让管理员打开。"

KEY_CODES = {
    "return": 36, "enter": 36, "tab": 48, "esc": 53, "escape": 53,
    "space": 49, "left": 123, "right": 124, "down": 125, "up": 126,
    "delete": 51, "backspace": 51, "del": 117, "forwarddelete": 117,
    # 2026-12-10 键盘可发现性：补齐 home/end/pageup/pagedown 与 F1-F12。
    # 原生通道 pc_native.KEYCODES 早已支持这些键，只有这条 osascript 兜底通道会
    # ValueError 拒掉 → 真机主通道未授权/失败时同一个按键 spec 行为不一致。
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}
MODIFIERS = {
    "cmd": "command down", "command": "command down",
    "shift": "shift down",
    "opt": "option down", "option": "option down", "alt": "option down",
    "ctrl": "control down", "control": "control down",
}

PASTE_SCRIPT = 'tell application "System Events" to keystroke "v" using command down'
FRONT_APP_SCRIPT = ('tell application "System Events" to get name of '
                    'first application process whose frontmost is true')
BOUNDS_SCRIPT = 'tell application "Finder" to get bounds of window of desktop'

ELEMENTS_SCRIPT = r'''
global accLines
global maxCount
set accLines to {}
set maxCount to 120
tell application "System Events"
    set frontProc to first application process whose frontmost is true
    set appName to name of frontProc
    try
        set win to first window of frontProc
        set winName to name of win
        set winPos to position of win
        set winSize to size of win
        set end of accLines to ("window" & tab & winName & tab & ((item 1 of winPos) as text) & "," & ((item 2 of winPos) as text) & tab & ((item 1 of winSize) as text) & "," & ((item 2 of winSize) as text) & tab & "0")
        my walk(win, 1)
    end try
end tell
set AppleScript's text item delimiters to linefeed
set joined to accLines as text
set AppleScript's text item delimiters to ""
return "APP" & tab & appName & linefeed & joined

on walk(el, depth)
    global accLines
    global maxCount
    if depth > 3 then return
    if (count of accLines) >= maxCount then return
    tell application "System Events"
        try
            set kids to UI elements of el
        on error
            return
        end try
        repeat with k in kids
        if (count of accLines) >= maxCount then exit repeat
        set kk to contents of k
        set r to ""
        set n to ""
        set p to ""
        set s to ""
        try
            set r to role of kk
            if r is missing value then set r to ""
        end try
        try
            set n to name of kk
            if n is missing value then set n to ""
        end try
        try
            set pp to position of kk
            set p to ((item 1 of pp) as text) & "," & ((item 2 of pp) as text)
        end try
        try
            set ss to size of kk
            set s to ((item 1 of ss) as text) & "," & ((item 2 of ss) as text)
        end try
        set end of accLines to (r & tab & n & tab & p & tab & s & tab & (depth as text))
        my walk(kk, depth + 1)
        end repeat
    end tell
end walk
'''


def _run(argv, timeout=SYSTEM_TIMEOUT):
    """跑系统命令，返回 (returncode, stdout, stderr)；失败/超时 rc 为 None。"""
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "", "超时"
    except OSError as e:
        return None, "", str(e)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def compute_scale(pixel_size, logical_size):
    """像素尺寸/逻辑点尺寸 → 缩放倍数；任一维无效退回 1.0。"""
    try:
        pw, ph = int(pixel_size[0]), int(pixel_size[1])
        lw, lh = int(logical_size[0]), int(logical_size[1])
    except (TypeError, ValueError, IndexError):
        return 1.0
    if pw <= 0 or ph <= 0 or lw <= 0 or lh <= 0:
        return 1.0
    return round(pw / float(lw), 3)


def parse_region(region):
    """'x,y,w,h' 或 4 元组 → 整数四元组；空值 None；非法抛 ValueError。"""
    if region is None or region == "" or region is False:
        return None
    if isinstance(region, str):
        parts = [p.strip() for p in region.replace("，", ",").split(",")]
    else:
        try:
            parts = list(region)
        except TypeError:
            raise ValueError("region 要写成 x,y,w,h")
    if len(parts) != 4:
        raise ValueError("region 要写成 x,y,w,h")
    try:
        x, y, w, h = (int(float(p)) for p in parts)
    except (TypeError, ValueError):
        raise ValueError("region 要写成四个整数 x,y,w,h")
    if w <= 0 or h <= 0 or x < 0 or y < 0:
        raise ValueError("region 的宽高要大于 0，坐标不能为负")
    return (x, y, w, h)


def png_size(path):
    """读 PNG 头拿像素尺寸，读不到返回 (0, 0)（不依赖 PIL）。"""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
    except OSError:
        return (0, 0)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return (0, 0)
    return (int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big"))


def image_size(path):
    """图片尺寸：先读 PNG 头，读不出再用 PIL（没有 PIL 就 (0, 0)）。"""
    w, h = png_size(path)
    if w > 0 and h > 0:
        return (w, h)
    try:
        from PIL import Image
        with Image.open(path) as im:
            return (int(im.width), int(im.height))
    except Exception:  # noqa: BLE001
        return (0, 0)


def parse_bounds(text):
    """osascript 的 '0, 0, 2560, 1440' → 主屏逻辑尺寸 (宽, 高)。"""
    nums = []
    for token in str(text or "").replace("{", " ").replace("}", " ").replace(",", " ").split():
        try:
            nums.append(float(token))
        except ValueError:
            continue
    if len(nums) < 4:
        return (0, 0)
    w = int(round(nums[2] - nums[0]))
    h = int(round(nums[3] - nums[1]))
    return (w, h) if w > 0 and h > 0 else (0, 0)


def _display_size():
    """读取主屏 Quartz 全局坐标尺寸（点，不是 Retina 背板像素）。不缓存几何。"""
    if sys.platform != "darwin":
        return (0, 0)
    import ctypes

    class Rect(ctypes.Structure):
        _fields_ = [(name, ctypes.c_double) for name in ("x", "y", "w", "h")]

    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGMainDisplayID.argtypes = []
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        cg.CGDisplayBounds.restype = Rect
        rect = cg.CGDisplayBounds(cg.CGMainDisplayID())
        return int(rect.w), int(rect.h)
    except (OSError, AttributeError, ValueError, OverflowError):
        return (0, 0)


def screen_size_logical(timeout=SYSTEM_TIMEOUT):
    """主屏逻辑尺寸（点）；取不到返回 (0, 0)，由调用方按像素=逻辑回退。"""
    w, h = _display_size()
    if w > 0 and h > 0:
        return w, h
    rc, out, _ = _run([OSASCRIPT, "-e", BOUNDS_SCRIPT], timeout)
    if rc != 0:
        return (0, 0)
    return parse_bounds(out)


def capture(path, region=None, timeout=SYSTEM_TIMEOUT, window_id=None):
    """截主屏到 path（PNG），返回像素/逻辑尺寸、scale、字节数；失败带 error。

    region: 逻辑点 (x, y, w, h) 或 "x,y,w,h"，对应 screencapture -R。
    window_id: 正 UInt32，与 region 互斥。窗口失败不允许退回主屏。
    """
    try:
        reg = parse_region(region)
    except ValueError as e:
        return {"error": str(e)}
    path = os.path.abspath(os.path.expanduser(str(path)))
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    pw = ph = 0
    try:
        from . import sck_capture
        sck_to = min(float(timeout if timeout is not None else 5.0), 5.0)
        if window_id is not None:
            wid = sck_capture.normalize_window_id(window_id)
            if not wid or reg:
                return {"error": "window_id 必须为正 UInt32，且不能与 region 同时指定"}
            sck_res = sck_capture.capture_window(path, wid, timeout=sck_to)
        else:
            sck_res = sck_capture.capture_region(path, reg, timeout=sck_to)
        if sck_res is not None:
            pw, ph = sck_res
            if type(pw) is not int or type(ph) is not int:
                pw = ph = 0
    except Exception:
        pw = ph = 0
    if pw <= 0 or ph <= 0:
        if window_id is not None:
            return {"error": "窗口截图失败，未回退到全屏"}
        argv = [SCREENCAPTURE, "-x"]
        if reg:
            argv += ["-R", "%d,%d,%d,%d" % reg]
        argv.append(path)
        argv = qos.wrap(argv)  # P2-a：截帧走后台 QoS，不抢前台应用
        rc, _, err = _run(argv, timeout)
        if rc != 0 or not os.path.isfile(path):
            return {"error": "截图失败：" + ((err or "").strip()[:200] or "screencapture 返回 " + str(rc))}
        pw, ph = image_size(path)
    if window_id is not None:
        # Swift requests one pixel per window point, without shadows.
        lw, lh = pw, ph
    elif reg:
        lw, lh = reg[2], reg[3]
    else:
        lw, lh = screen_size_logical(timeout)
        if lw <= 0 or lh <= 0:
            lw, lh = pw, ph
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return {"pixel_w": pw, "pixel_h": ph, "logical_w": lw, "logical_h": lh,
            "scale": compute_scale((pw, ph), (lw, lh)), "bytes": size}


def fit_size(width, height, max_width=SHOT_MAX_WIDTH):
    """等比缩放目标尺寸；不放大，尺寸无效原样返回。"""
    w, h = int(width or 0), int(height or 0)
    try:
        mw = int(max_width or SHOT_MAX_WIDTH)
    except (TypeError, ValueError):
        mw = SHOT_MAX_WIDTH
    mw = max(1, mw)
    if w <= 0 or h <= 0:
        return (w, h)
    if w <= mw:
        return (w, h)
    return (mw, max(1, int(round(h * mw / float(w)))))


def downscale_jpeg(src, dst, max_width=SHOT_MAX_WIDTH, quality=SHOT_QUALITY):
    """PNG 转 JPEG 并等比缩到 max_width；PIL 缺失就原样复制并返回 False。"""
    try:
        q = min(95, max(30, int(quality or SHOT_QUALITY)))
    except (TypeError, ValueError):
        q = SHOT_QUALITY
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        try:
            shutil.copyfile(src, dst)
            return False
        except OSError:
            return False
    try:
        with Image.open(src) as im:
            if im.mode != "RGB":
                im = im.convert("RGB")
            tw, th = fit_size(im.width, im.height, max_width)
            if (tw, th) != (im.width, im.height):
                im = im.resize((tw, th), Image.LANCZOS)
            im.save(dst, "JPEG", quality=q, optimize=True)
        return True
    except Exception:  # noqa: BLE001
        try:
            shutil.copyfile(src, dst)
        except OSError:
            return False
        return False


def has_cliclick():
    """cliclick 在不在 PATH 里（不在仍可截图、发键盘）。"""
    return bool(shutil.which(CLICLICK))


def cliclick_argv(action, x=0, y=0, text="", button="left", clicks=1, x2=None, y2=None):
    """构造 cliclick 参数列表（纯函数，便于单测）。"""
    act = str(action or "").strip().lower()
    if act == "click":
        btn = str(button or "left").strip().lower()
        if btn not in ("left", "right"):
            raise ValueError("button 只能是 left 或 right")
        try:
            n = max(1, min(3, int(clicks or 1)))
        except (TypeError, ValueError):
            n = 1
        coord = "%d,%d" % (int(x), int(y))
        if btn == "right":
            return [CLICLICK] + ["rc:" + coord] * n
        return [CLICLICK, {1: "c:", 2: "dc:", 3: "tc:"}[n] + coord]
    if act == "move":
        return [CLICLICK, "m:%d,%d" % (int(x), int(y))]
    if act == "drag":
        if x2 is None or y2 is None:
            raise ValueError("drag 需要终点 x2,y2")
        return [CLICLICK, "dd:%d,%d" % (int(x), int(y)), "du:%d,%d" % (int(x2), int(y2))]
    if act == "type":
        return [CLICLICK, "t:" + str(text)]
    raise ValueError("不支持的 cliclick 动作：" + act)


def key_combo(spec):
    """'cmd+shift+s' / 'enter' / 'home' → osascript 脚本字符串（纯函数）。

    修饰键大小写不敏感、重复修饰键去重；单个大写字母（'A'、'Cmd+Shift+S' 的 S）自动补
    shift down —— 与原生通道 pc_native.parse_combo 同口径，两条通道对同一 spec 行为一致。
    """
    raw = str(spec or "").strip()
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        raise ValueError("按键不能为空")
    key = parts[-1]
    low = key.lower()
    mods = []
    for p in parts[:-1]:
        m = MODIFIERS.get(p.lower())
        if not m:
            raise ValueError("不认识的修饰键：" + p)
        if m not in mods:
            mods.append(m)
    if low in KEY_CODES:
        key_code, ch = KEY_CODES[low], None
    elif len(key) == 1:
        key_code = None
        if key.isascii() and key.isupper() and "shift down" not in mods:
            mods.append("shift down")
        ch = low.replace("\\", "\\\\").replace('"', '\\"')
    else:
        raise ValueError("不认识的按键：" + key
                         + "（可用 enter/esc/tab/space/delete/backspace/方向键/"
                           "home/end/pageup/pagedown/f1-f12 或单个字母/数字）")
    using = (" using {" + ", ".join(mods) + "}") if mods else ""
    if key_code is not None:
        return 'tell application "System Events" to key code %d%s' % (key_code, using)
    return 'tell application "System Events" to keystroke "%s"%s' % (ch, using)


def type_text_via_clipboard(text, timeout=SYSTEM_TIMEOUT):
    """剪贴板粘贴输入（中文可靠）；先存旧剪贴板，结束后恢复。"""
    body = str(text or "")
    if not body:
        return {"ok": False, "method": "none", "detail": "没有要输入的文字"}
    rc, old, _ = _run([PBPASTE], 5)
    saved = old if rc == 0 else None
    try:
        try:
            p = subprocess.run([PBCOPY], input=body.encode("utf-8"), timeout=5)
        except (OSError, subprocess.TimeoutExpired) as e:
            return {"ok": False, "method": "none", "detail": "写剪贴板失败：" + str(e)}
        if p.returncode != 0:
            return {"ok": False, "method": "none", "detail": "写剪贴板失败"}
        rc2, _, err = _run([OSASCRIPT, "-e", PASTE_SCRIPT], timeout)
        if rc2 == 0:
            return {"ok": True, "method": "clipboard", "detail": "已粘贴"}
        if has_cliclick():
            rc3, _, err3 = _run([CLICLICK, "t:" + body], timeout)
            if rc3 == 0:
                return {"ok": True, "method": "cliclick", "detail": "剪贴板粘贴失败，已改用 cliclick"}
            return {"ok": False, "method": "cliclick", "detail": "都失败了：" + (err3 or "").strip()[:160]}
        return {"ok": False, "method": "clipboard",
                "detail": "粘贴失败（多半缺“辅助功能”权限）：" + (err or "").strip()[:160]}
    finally:
        if saved is not None:
            try:
                subprocess.run([PBCOPY], input=saved.encode("utf-8"), timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass


def _pair(text):
    """'12,34' → (12, 34)，解析失败给 (0, 0)。"""
    try:
        a, b = str(text).split(",", 1)
        return int(float(a.strip())), int(float(b.strip()))
    except (TypeError, ValueError):
        return 0, 0


def parse_elements(raw):
    """解析 elements_json 的原始输出 → {"app": 名字, "elements": [...]}。"""
    app = ""
    items = []
    for line in str(raw or "").splitlines():
        if not line.strip():
            continue
        if line.startswith("APP\t"):
            app = line[4:].strip()
            continue
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        role = parts[0].strip()
        if not role:
            continue
        depth = parts[-1].strip()
        w, h = _pair(parts[-2].strip())
        x, y = _pair(parts[-3].strip())
        name = " ".join(p.strip() for p in parts[1:-3]).strip()
        if name == "missing value":
            name = ""
        items.append({"index": len(items) + 1, "role": role, "name": name[:80],
                      "x": x, "y": y, "w": w, "h": h,
                      "depth": int(depth) if depth.lstrip("-").isdigit() else 0})
    return {"app": app, "elements": items}


#: osascript 回退路径的默认观测预算（agent-desktop 主路可传更大的 depth）
ELEMENTS_MAX_DEPTH = 3
ELEMENTS_MAX_COUNT = 120


def elements_script(depth=ELEMENTS_MAX_DEPTH, max_count=ELEMENTS_MAX_COUNT):
    """把 ELEMENTS_SCRIPT 的深度/条数上限替换成请求值（纯函数，便于单测观测预算）。"""
    try:
        d = max(1, min(6, int(depth)))
    except (TypeError, ValueError):
        d = ELEMENTS_MAX_DEPTH
    try:
        n = max(1, min(1000, int(max_count)))
    except (TypeError, ValueError):
        n = ELEMENTS_MAX_COUNT
    return (ELEMENTS_SCRIPT
            .replace("if depth > 3 then return", "if depth > %d then return" % d)
            .replace("set maxCount to 120", "set maxCount to %d" % n))


def elements_json(timeout=ELEMENTS_TIMEOUT, depth=ELEMENTS_MAX_DEPTH,
                  max_count=ELEMENTS_MAX_COUNT):
    """前台 app 的窗口与控件（role/name/position/size，逻辑点；默认深度≤3、≤120 条）。

    complete=False 表示观测到上限即被截断（条数触顶），调用方不得当全量用。
    """
    argv = qos.wrap([OSASCRIPT, "-e", elements_script(depth, max_count)])  # 解析走后台 QoS
    rc, out, err = _run(argv, timeout)
    if rc != 0:
        msg = (err or "").strip()[:300]
        if rc is None:  # _run 超时
            return {"error": "取控件超时（%ss）" % timeout, "timeout": True,
                    "depth": depth, "complete": False}
        hint = ""
        low = msg.lower()
        if "-1719" in msg or "1002" in msg or "not allowed" in low or "assistive" in low:
            hint = "（需要 系统设置→隐私与安全性→辅助功能 里给 AstrBot 勾上）"
        return {"error": "取控件失败：" + (msg or "osascript 返回 " + str(rc)) + hint}
    data = parse_elements(out)
    data["count"] = len(data["elements"])
    data["depth"] = depth
    data["complete"] = len(data["elements"]) < max(int(max_count), 1)
    return data


def _mostly_black(path, ratio=0.01):
    """抽约 ratio 的像素判断是否全黑；PIL 缺失返回 None。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return None
    try:
        step = max(1, int(round((1.0 / max(ratio, 1e-4)) ** 0.5)))
        with Image.open(path) as im:
            grey = im.convert("L")
            w, h = grey.size
            peak = 0
            for yy in range(0, h, step):
                for xx in range(0, w, step):
                    v = grey.getpixel((xx, yy))
                    if v > peak:
                        peak = v
                        if peak > 8:
                            return False
            return peak <= 8
    except Exception:  # noqa: BLE001
        return None


def doctor():
    """自检：截图/黑屏/缩放/前台 app/cliclick/TCC 提示；不含屏幕内容。"""
    hints = []
    path = os.path.join(tempfile.gettempdir(), "pc_cua_doctor_%d.png" % os.getpid())
    try:
        shot = capture(path)
        if shot.get("error"):
            screen = {"ok": False, "error": shot["error"]}
            hints.append("系统设置 → 隐私与安全性 → 屏幕录制：给 AstrBot（或启动它的终端）勾上，改完重启 AstrBot。")
        else:
            black = _mostly_black(path)
            enough = int(shot.get("bytes") or 0) > 10240
            screen = {"ok": bool(enough and black is not True), "bytes": shot.get("bytes", 0),
                      "pixel": [shot.get("pixel_w", 0), shot.get("pixel_h", 0)],
                      "logical": [shot.get("logical_w", 0), shot.get("logical_h", 0)],
                      "scale": shot.get("scale", 1.0), "black": black}
            if not enough:
                hints.append("截图文件太小（可能权限被拒或屏幕刚锁）；到 屏幕录制 里检查 AstrBot。")
            if black:
                hints.append("截图全黑：多半是缺 屏幕录制 权限，到 系统设置→隐私与安全性→屏幕录制 勾上 AstrBot 后重启。")
            if black is None:
                hints.append("没装 Pillow，跳过了全黑判定（可选）。")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    rc, _, err = _run([OSASCRIPT, "-e", "return 1"], 5)
    osa = {"ok": rc == 0}
    if rc != 0:
        osa["error"] = (err or "").strip()[:160]
        hints.append("osascript 不可用：键盘/控件功能都发不出去。")

    rc2, out2, err2 = _run([OSASCRIPT, "-e", FRONT_APP_SCRIPT], ELEMENTS_TIMEOUT)
    front = {"ok": rc2 == 0 and bool(out2.strip())}
    if front["ok"]:
        front["name"] = out2.strip()[:80]
    else:
        front["error"] = (err2 or "").strip()[:160]
        hints.append("读不到前台 app：系统设置 → 隐私与安全性 → 辅助功能 给 AstrBot 勾上（点击/按键/控件清单都靠它）。")

    cl = {"ok": has_cliclick(), "path": shutil.which(CLICLICK) or "",
          "note": "没装也能截图、发键盘；鼠标点击/拖动需要它"}
    if not cl["ok"]:
        hints.append("没装 cliclick：鼠标点击暂不可用（可选安装 brew install cliclick）。")

    if not hints:
        hints.append("没有发现问题。")
    return {"ok": bool(screen.get("ok") and osa["ok"]),
            "checks": {"screen_capture": screen, "osascript": osa, "front_app": front, "cliclick": cl},
            "hints": hints}


def brief(text, limit=40):
    """审计摘要：压成一行取前 limit 字，超出加省略号（不写全文）。"""
    s = str(text or "").replace("\n", " ").replace("\r", " ")
    try:
        n = max(0, int(limit or 0))
    except (TypeError, ValueError):
        n = 40
    return s[:n] + ("…" if len(s) > n else "")


class RateWindow:
    """滑动窗口限频（纯逻辑，now 可注入便于单测）。"""

    def __init__(self, limit=ACTIONS_PER_MINUTE, window=60.0):
        self.limit = int(limit)
        self.window = float(window)
        self.stamps = []

    def allow(self, now=None):
        """记一次动作并返回是否放行；窗口外的旧记录自动过期。"""
        now = time.time() if now is None else float(now)
        self.stamps = [t for t in self.stamps if now - t < self.window]
        if len(self.stamps) >= self.limit:
            return False
        self.stamps.append(now)
        return True

    def remaining(self, now=None):
        """窗口内还能做几次。"""
        now = time.time() if now is None else float(now)
        self.stamps = [t for t in self.stamps if now - t < self.window]
        return max(0, self.limit - len(self.stamps))


def cua_off_text(cfg):
    """cua_enabled 关闭时返回提示文案；开着或没配置返回 None。"""
    if (cfg or {}).get("cua_enabled", True):
        return None
    return CUA_OFF_MSG

def cg_window_bounds(pid=0, on_screen=True):
    """Quartz CGWindowListCopyWindowInfo → z 序最前普通窗口的整屏逻辑 (x, y, w, h)。

    pid>0 时只认该进程的窗口；pid=0 取系统 z 序最前的 layer==0 窗口。
    只读窗口几何（bounds 不需要屏幕录制权限）；非 macOS / 失败返回 None，绝不抛。
    2026-12：给「看窗口却截全屏」补一条不依赖 osascript 的确定性定位源。
    """
    if sys.platform != "darwin":
        return None
    try:
        import ctypes

        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        u32, vp, cl = ctypes.c_uint32, ctypes.c_void_p, ctypes.c_long
        cg.CGWindowListCopyWindowInfo.restype = vp
        cg.CGWindowListCopyWindowInfo.argtypes = [u32, u32]
        cf.CFArrayGetCount.restype = cl
        cf.CFArrayGetCount.argtypes = [vp]
        cf.CFArrayGetValueAtIndex.restype = vp
        cf.CFArrayGetValueAtIndex.argtypes = [vp, cl]
        cf.CFDictionaryGetValue.restype = vp
        cf.CFDictionaryGetValue.argtypes = [vp, vp]
        cf.CFStringCreateWithCString.restype = vp
        cf.CFStringCreateWithCString.argtypes = [vp, ctypes.c_char_p, u32]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [vp, ctypes.c_int, vp]
        cf.CFRelease.argtypes = [vp]
        keys = {}

        def _key(name):
            k = keys.get(name)
            if k is None:
                k = cf.CFStringCreateWithCString(None, name.encode("utf-8"), 0x08000100)
                keys[name] = k
            return k

        def _num(d, name):
            v = cf.CFDictionaryGetValue(d, _key(name))
            if not v:
                return None
            out = ctypes.c_double()
            return out.value if cf.CFNumberGetValue(v, 13, ctypes.byref(out)) else None

        # kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=16
        arr = cg.CGWindowListCopyWindowInfo((1 if on_screen else 0) | 16, 0)
        if not arr:
            return None
        try:
            for i in range(cf.CFArrayGetCount(arr)):
                d = cf.CFArrayGetValueAtIndex(arr, i)
                owner = _num(d, "kCGWindowOwnerPID")
                if pid and int(owner or 0) != int(pid):
                    continue
                if int(_num(d, "kCGWindowLayer") or 0) != 0:  # 菜单栏/遮挡层不算普通窗口
                    continue
                bd = cf.CFDictionaryGetValue(d, _key("kCGWindowBounds"))
                if not bd:
                    continue
                vals = [_num(bd, k) for k in ("X", "Y", "Width", "Height")]
                if any(v is None for v in vals):
                    continue
                x, y, w, h = (int(round(v)) for v in vals)
                if w > 0 and h > 0:
                    return (x, y, w, h)
        finally:
            try:
                cf.CFRelease(arr)
            except Exception:  # noqa: BLE001 - 释放失败不影响结果
                pass
        return None
    except Exception:  # noqa: BLE001 - 纯取证，失败交给调用方
        return None

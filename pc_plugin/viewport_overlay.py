"""视口光晕 overlay：把「她正在看的范围」画到屏幕上（macOS / 零依赖 / 单次进程）。

目的
    她读屏或点击时，屏幕上出现一圈 Siri 式呼吸光晕的视口框（圆角 14、青蓝渐层、右上角小标签），
    或一个 ego 式扩散圆环标出点击落点。纯提示层：不读屏、不参与判断、不改任何状态。

★ 使用顺序（硬约束，违反会污染模型输入）
    先截图/读屏 → 再调 show_region 显示她刚看过的范围。
    不要先 show_region 再截图：光晕会被 screencapture 一起拍进去，混进喂给模型的图里干扰判断。
    hide() 是兜底：她下一次读屏前调一次 hide()，或依赖 ms 自动消失。

对外 4 个 API（全部 fail-open：内部异常一律吞掉、返回 False；绝不抛、绝不阻塞调用方）
    show_region(x, y, w, h, label="", ms=1600, mode="look") -> bool
        在整屏逻辑坐标 (x, y, w, h) 处画圆角发光视口框 + 右上角标签（如「正在看」）。
        mode="click" 时不画框，改在 (x, y) 画扩散落点圆环（标签仍可带，如「操作中」）。
    show_click(x, y, ms=900) -> bool
        点击位置一个扩散圆环（ego 式光标提示）。
    hide() -> bool
        立刻撤掉当前所有 overlay（终止对应 osascript 进程，也算 fail-open）。
    enabled() -> bool
        总开关：环境变量 BL_OVERLAY=0/false/off 关闭（优先级最高）；否则读插件配置里的
        overlay 开关（键见 _CONFIG_KEYS），缺省开。

坐标
    整屏逻辑坐标，左上角原点、y 向下（与 screencapture / 截图工具一致），如 2560×1440。
    多显示器：按 NSScreen.screens 的并集换算（不只取 main screen），负坐标副屏也支持；
    越界/负数坐标在 Python 侧先裁到屏幕内，JXA 侧再用真实 NSScreen 并集兜底夹一次。

技术路线（本机实测选定，按顺序试）
    1) AstrBot 后端 python 无 PyObjC（import AppKit 失败）→ 放弃；
    2) 系统自带 osascript -l JavaScript 的 Cocoa 桥（本模块采用）：零依赖，不 pip 装任何东西，
       建 borderless 透明窗口 + CALayer 圆角描边/标签，进程按 120ms 渐入 → hold → 250ms 渐出
       播完自动退出，不留常驻进程、不留窗口；
    3) swiftc 兜底未启用（2 已够用，且避开 swift 编译 1~2s 冷启动）。
    窗口属性：borderless / 透明（clearColor + opaque=false）/ ignoresMouseEvents（鼠标点击穿透）/
    level=1000（盖过菜单栏，所有 Space 可见 = canJoinAllSpaces+stationary+fullScreenAuxiliary）/
    accessory 激活策略 + orderFront（不激活 app、不抢焦点、不进 Dock）。

集成点（调用方 fire-and-forget，别 await、别让异常冒出去；模块自身已 fail-open，无需再包 try）
    - pc_screen(action=look) 返回截图后：show_region(x, y, w, h, label="正在看")   # 先读屏再显示（见上）
    - pc_click 返回后：show_click(x, y)                                    # 画点击落点

性能（本机 M4 Pro，实测）：osascript 冷启动 ~60ms + 建窗 ~80ms，调用到可见 ~150ms（预算 250ms）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time

# ---------------------------------------------------------------- 常量
MAX_MS = 10000           # ms 上限保护：单次 overlay 最长 10s
MIN_MS = 150
DEFAULT_LOOK_MS = 1600
DEFAULT_CLICK_MS = 900
FADE_IN_MS = 120         # 渐入
FADE_OUT_MS = 250        # 渐出后进程退出
MARK = "blview_overlay_proc"
_OSASCRIPT_CANDIDATES = ("/usr/bin/osascript",)
_CONFIG_KEYS = (
    "bl_overlay", "viewport_overlay", "bl_viewport_overlay",
    "pc_overlay", "overlay_enabled",
)
_MIN_W = 8
_MIN_H = 8
_BOUNDS_TTL = 300.0

_THIS = os.path.abspath(__file__)
_PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(_THIS))))
# P4a：只读新插件自己的配置（硬约束：禁止读生活插件 astrbot_plugin_better_life_config.json）
_DEFAULT_CONFIG = os.path.expanduser(
    "~/.astrbot/data/config/astrbot_plugin_pc_companion_config.json")

_BOUNDS = None
_BOUNDS_TS = 0.0
_SPAWN_LOCK = threading.Lock()
_LIVE = {}               # pid -> (Popen, t_start)
_LAST_CALL_TS = 0.0

# round18：常驻「操作态」后端（overlay_daemon + overlay_helper.js）。缺失/导入失败 → 退回旧一次性路径。
try:
    from . import overlay_daemon as _daemon  # noqa: E402  P4a
except Exception:  # noqa: BLE001
    _daemon = None


# ---------------------------------------------------------------- 开关
def enabled():
    """总开关。round18：优先读 overlay_daemon 的**正确**配置源（pc_control 模块配置
    + BL_OVERLAY 急救开关）；daemon 不可用才退回旧插件配置扫描。异常/缺失默认开（fail-open）。"""
    try:
        if _daemon is not None:
            return bool(_daemon.enabled())
    except Exception:  # noqa: BLE001
        pass
    try:
        raw = str(os.environ.get("BL_OVERLAY", "")).strip().lower()
        if raw in ("0", "false", "off", "no", "none", "disable", "disabled"):
            return False
        if raw in ("1", "true", "on", "yes", "enable", "enabled"):
            return True
        flag = _config_overlay_flag()
        if flag is not None:
            return bool(flag)
    except Exception:
        pass
    return True


def _config_path():
    env = str(os.environ.get("BL_OVERLAY_CONFIG", "")).strip()
    return os.path.expanduser(env) if env else _DEFAULT_CONFIG


def _config_overlay_flag():
    try:
        with open(_config_path(), encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception:
        return None
    return _find_flag(data, 0)


def _find_flag(node, depth):
    if depth > 4 or not isinstance(node, dict):
        return None
    for key, val in node.items():
        low = str(key).strip().lower()
        if low in _CONFIG_KEYS:
            if isinstance(val, bool):
                return val
            if isinstance(val, dict):
                for ekey in ("enabled", "enable", "on", "show", "display"):
                    if isinstance(val.get(ekey), bool):
                        return val[ekey]
            if isinstance(val, (int, float)) and val in (0, 1):
                return bool(val)
        got = _find_flag(val, depth + 1)
        if got is not None:
            return got
    return None


# ---------------------------------------------------------------- 公开 API
def show_region(x, y, w, h, label="", ms=DEFAULT_LOOK_MS, mode="look"):
    """兼容门面：优先转发常驻 daemon 的 begin/renew；
    daemon 不可用/降级 → 回退旧一次性 osascript 光晕（round10 行为不变）。fail-open，永不抛。"""
    global _LAST_CALL_TS
    try:
        _LAST_CALL_TS = time.time()
        if not enabled():
            return False
        mode = "click" if str(mode).strip().lower() == "click" else "look"
        if _daemon is not None:
            try:
                if mode == "click":
                    if _daemon.renew(tool="show_click"):
                        return True
                elif _daemon.renew(kind="region",
                                   label=str(label or "")[:12], tool="show_region"):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return _one_shot_region(x, y, w, h, label=label, ms=ms, mode=mode)
    except Exception:  # noqa: BLE001
        return False


def _one_shot_region(x, y, w, h, label="", ms=DEFAULT_LOOK_MS, mode="look"):
    """降级 B：旧的一次性 osascript 光晕（round10 原行为，原样保留）。"""
    try:
        xi, yi = _to_int(x), _to_int(y)
        wi, hi = _to_int(w, 0), _to_int(h, 0)
        if xi is None or yi is None or wi is None or hi is None:
            return False
        mode = "click" if str(mode).strip().lower() == "click" else "look"
        hold = _clamp_ms(ms, DEFAULT_LOOK_MS)
        bounds = _screen_bounds()
        cfg = {
            "mode": mode,
            "label": str(label or "")[:24],
            "hold": hold,
            "fade_in": FADE_IN_MS,
            "fade_out": FADE_OUT_MS,
            "t0": int(time.time() * 1000),
            "trace": _trace_path(),
        }
        if mode == "click":
            pt = _clip_point(xi, yi, bounds)
            if pt is None:
                return False
            cfg.update({"x": pt[0], "y": pt[1], "w": 0, "h": 0})
        else:
            if wi <= 0 or hi <= 0 or wi > 20000 or hi > 20000:
                return False
            rx, ry, rw, rh = _clip_rect(xi, yi, wi, hi, bounds)
            cfg.update({"x": rx, "y": ry, "w": rw, "h": rh})
        return _spawn(_build_script(cfg))
    except Exception:  # noqa: BLE001
        return False


def show_click(x, y, ms=DEFAULT_CLICK_MS):
    """点击位置提示。round18：只续期操作态（点≠区域，不送 rect）；
    daemon 不可用/降级 → 回退旧一次性扩散圆环。fail-open，永不抛。"""
    global _LAST_CALL_TS
    try:
        _LAST_CALL_TS = time.time()
        if not enabled():
            return False
        if _daemon is not None:
            try:
                if _daemon.renew(tool="show_click"):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return _one_shot_region(x, y, 0, 0, label="", ms=ms, mode="click")
    except Exception:  # noqa: BLE001
        return False


def hide():
    """立刻撤掉当前所有 overlay 并结束操作态会话。fail-open，永不抛。"""
    ok = False
    try:
        if _daemon is not None:
            try:
                ok = bool(_daemon.end("hide")) or ok
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    try:
        with _SPAWN_LOCK:
            procs = [item[0] for item in _LIVE.values()]
        for proc in procs:
            try:
                proc.terminate()
                ok = True
            except Exception:
                pass
        try:
            out = subprocess.run(
                ["/bin/ps", "-axo", "pid=,command="],
                capture_output=True, text=True, timeout=1.5)
            me = os.getpid()
            left = 0
            for line in (out.stdout or "").splitlines():
                line = line.strip()
                if not line or MARK not in line:
                    continue
                pid_s, _, cmd = line.partition(" ")
                if os.path.basename(cmd.split(" ")[0] if cmd else "") != "osascript":
                    continue
                try:
                    pid = int(pid_s)
                except (TypeError, ValueError):
                    continue
                if pid == me:
                    continue
                try:
                    os.kill(pid, 15)
                    ok = True
                except Exception:
                    left += 1
            ok = ok or left == 0
        except Exception:
            pass
    except Exception:
        pass
    return ok


# ---------------------------------------------------------------- round18：常驻会话门面
def renew(app="", kind="", label="",
          tool="", reason="", hint=""):
    """续期会话（首次自动 begin）。fail-open。

    r72 兼容别名：main._overlay_touch 已直连 overlay_daemon（批3-B/P3B 叠加层去门面）；
    但 「def renew」这个名字仍被 r72 回归 drill ④ 按源码断言依赖，保留不删。
    """
    if _daemon is None:
        return False
    try:
        return bool(_daemon.renew(app=app or "", kind=kind or "",
                                  label=label or "", tool=tool or "",
                                  reason=reason or "", hint=hint or ""))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 内部：数值/坐标
def _to_int(val, default=None):
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")):
        return default
    return int(round(num))


def _clamp_ms(ms, default=DEFAULT_LOOK_MS):
    try:
        val = int(float(ms))
    except (TypeError, ValueError):
        val = default
    return max(MIN_MS, min(MAX_MS, val))


def _clip_point(x, y, bounds=None):
    """把点夹进屏幕并集；完全离谱/无 bounds 时按原值尽力而为。"""
    try:
        if not bounds:
            return (int(x), int(y))
        bx, by = int(bounds["x"]), int(bounds["y"])
        bw, bh = int(bounds["w"]), int(bounds["h"])
        px = max(bx, min(int(x), bx + bw - 1))
        py = max(by, min(int(y), by + bh - 1))
        return (px, py)
    except Exception:
        return None


def _clip_rect(x, y, w, h, bounds=None):
    """把矩形裁到屏幕并集内（负数/越界都裁进来），保证最小 8×8。纯函数，drill 直接测。"""
    x, y, w, h = int(x), int(y), int(w), int(h)
    if w < _MIN_W:
        w = _MIN_W
    if h < _MIN_H:
        h = _MIN_H
    if not bounds:
        x0 = max(0, x)
        y0 = max(0, y)
        return (x0, y0, w, h)
    bx, by = int(bounds["x"]), int(bounds["y"])
    bw, bh = int(bounds["w"]), int(bounds["h"])
    x0 = max(x, bx)
    y0 = max(y, by)
    x1 = min(x + w, bx + bw)
    y1 = min(y + h, by + bh)
    if x1 - x0 < _MIN_W:
        x0 = max(bx, min(x, bx + bw - _MIN_W))
        x1 = x0 + _MIN_W
    if y1 - y0 < _MIN_H:
        y0 = max(by, min(y, by + bh - _MIN_H))
        y1 = y0 + _MIN_H
    x1 = min(x1, bx + bw)
    y1 = min(y1, by + bh)
    if x1 - x0 < _MIN_W:
        x0 = max(bx, x1 - _MIN_W)
    if y1 - y0 < _MIN_H:
        y0 = max(by, y1 - _MIN_H)
    return (int(x0), int(y0), int(x1 - x0), int(y1 - y0))


# ---------------------------------------------------------------- 内部：屏幕几何
def _osascript():
    for cand in _OSASCRIPT_CANDIDATES:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("osascript") or ""


def _screen_bounds():
    """屏幕并集（整屏逻辑坐标，左上原点）→ dict(x,y,w,h)；失败返回 None（fail-open）。"""
    global _BOUNDS, _BOUNDS_TS
    if _BOUNDS is not None and (time.time() - _BOUNDS_TS) < _BOUNDS_TTL:
        return _BOUNDS
    exe = _osascript()
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "-l", "JavaScript", "-e", _JS_SCREENS],
            capture_output=True, text=True, timeout=3.0)
        # osascript 的 JXA console.log 走 stderr，两路都收
        raw = (out.stdout or "") + "\n" + (out.stderr or "")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip().startswith("{")]
        data = json.loads(lines[-1])
        bounds = {
            "x": int(data["x"]), "y": int(data["y"]),
            "w": int(data["w"]), "h": int(data["h"]),
        }
        if bounds["w"] > 0 and bounds["h"] > 0:
            _BOUNDS = bounds
            _BOUNDS_TS = time.time()
            return bounds
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- 内部：脚本生成
def _trace_path():
    try:
        return os.path.join(_create_temp_dir(), "visible.json")
    except Exception:
        return "/tmp/bl_viewport_overlay/visible.json"


def _create_temp_dir():
    path = os.path.join(tempfile.gettempdir(), "bl_viewport_overlay")
    try:
        os.makedirs(path, exist_ok=True)
    except Exception:
        pass
    return path


def _build_script(cfg):
    """生成 ocascript JXA 源码（内部函数，drill 只检查文本关键字段，不执行）。"""
    payload = dict(cfg)
    payload.setdefault("pad", 20)         # look 模式窗口内边距（容纳 6 层发光 + 描边）
    payload.setdefault("cpad", 96)        # click 模式窗口半径（容纳扩散圆环）
    payload.setdefault("gstep", 2)        # 每层发光外扩像素
    payload.setdefault("gwidth", 3)       # 发光层线宽
    payload.setdefault("radius", 14)      # 圆角半径
    js = _JS_TEMPLATE
    js = js.replace("@@MARK@@", MARK + ":" + os.urandom(4).hex())
    js = js.replace("@@CFG@@", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return js


# ---------------------------------------------------------------- 内部：进程
def _spawn(js):
    exe = _osascript()
    if not exe or not js:
        return False
    try:
        proc = subprocess.Popen(
            [exe, "-l", "JavaScript", "-e", js],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        return False
    try:
        _write_trace_pending()
    except Exception:
        pass
    with _SPAWN_LOCK:
        _LIVE[proc.pid] = (proc, time.time())
    try:
        threading.Thread(target=_reap, args=(proc,), daemon=True).start()
    except Exception:
        pass
    return True


def _reap(proc):
    try:
        proc.wait()
    except Exception:
        pass
    finally:
        with _SPAWN_LOCK:
            _LIVE.pop(getattr(proc, "pid", 0), None)


def _write_trace_pending():
    """先建空 trace 文件：JXA 打开已有文件写入可见时刻（跨进程测启动延迟用）。"""
    path = _trace_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("")
    except Exception:
        pass


# ---------------------------------------------------------------- JXA 源码
_JS_SCREENS = r"""ObjC.import('Cocoa');
const s = $.NSScreen.screens;
let top = -1e9;
for (let i = 0; i < s.count; i++) {
  const f = s.objectAtIndex(i).frame;
  const ty = f.origin.y + f.size.height;
  if (ty > top) top = ty;
}
let minX = 1e9, minY = 1e9, maxX = -1e9, maxY = -1e9;
for (let i = 0; i < s.count; i++) {
  const f = s.objectAtIndex(i).frame;
  const ty = top - (f.origin.y + f.size.height);
  if (f.origin.x < minX) minX = f.origin.x;
  if (ty < minY) minY = ty;
  if (f.origin.x + f.size.width > maxX) maxX = f.origin.x + f.size.width;
  if (ty + f.size.height > maxY) maxY = ty + f.size.height;
}
console.log(JSON.stringify({x: minX, y: minY, w: maxX - minX, h: maxY - minY, n: s.count}));
"""

_JS_TEMPLATE = r"""/*@@MARK@@*/
ObjC.import('Cocoa');
ObjC.import('QuartzCore');
const CFG = @@CFG@@;
const t0 = Date.now();
const app = $.NSApplication.sharedApplication;
app.setActivationPolicy(1);
function col(r, g, b, a) {
  return $.NSColor.colorWithCalibratedRedGreenBlueAlpha(r, g, b, a);
}
function mkview(fr) {
  const v = $.NSView.alloc.initWithFrame(fr);
  v.setWantsLayer(true);
  return v;
}
function textWidth(txt, size) {
  try {
    const font = $.NSFont.systemFontOfSize(size);
    const attrs = $.NSDictionary.dictionaryWithObjectForKey(font, $.NSFontAttributeName);
    const sz = $(String(txt)).sizeWithAttributes(attrs);
    return Math.ceil(sz.width);
  } catch (e) {
    return Math.ceil(String(txt).length * size * 1.05);
  }
}
// 屏幕并集（整屏逻辑坐标：左上原点、y 向下），不只取 main screen
const screens = $.NSScreen.screens;
let top = -1e9;
for (let i = 0; i < screens.count; i++) {
  const f = screens.objectAtIndex(i).frame;
  const ty = f.origin.y + f.size.height;
  if (ty > top) top = ty;
}
let maxX = -1e9, maxY = -1e9, minX = 1e9, minY = 1e9;
for (let i = 0; i < screens.count; i++) {
  const f = screens.objectAtIndex(i).frame;
  const ty = top - (f.origin.y + f.size.height);
  minX = Math.min(minX, f.origin.x);
  minY = Math.min(minY, ty);
  maxX = Math.max(maxX, f.origin.x + f.size.width);
  maxY = Math.max(maxY, ty + f.size.height);
}
let dw, dh, dx, dy;
if (CFG.mode === 'click') {
  dw = CFG.cpad * 2; dh = CFG.cpad * 2;
  dx = CFG.x - CFG.cpad; dy = CFG.y - CFG.cpad;
} else {
  dw = CFG.w + CFG.pad * 2; dh = CFG.h + CFG.pad * 2;
  dx = CFG.x - CFG.pad; dy = CFG.y - CFG.pad;
}
// 兜底夹到屏幕并集内（Python 已裁过；这里防 NSScreen 与假设不一致）
dx = Math.max(minX, Math.min(dx, maxX - 8));
dy = Math.max(minY, Math.min(dy, maxY - 8));
const cocoaX = dx;
const cocoaY = top - (dy + dh);
const win = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
  $.NSMakeRect(cocoaX, cocoaY, dw, dh), 0, 2, false);
win.setOpaque(false);
win.setBackgroundColor($.NSColor.clearColor);
win.setLevel(1000);
win.setIgnoresMouseEvents(true);
win.setHasShadow(false);
win.setCollectionBehavior(1 | 16 | 256);   // canJoinAllSpaces | stationary | fullScreenAuxiliary
try { win.setHidesOnDeactivate(false); } catch (e) {}
const root = mkview($.NSMakeRect(0, 0, dw, dh));
win.setContentView(root);
const glow = [];
const rings = [];
function addLabel(txt, px, py) {
  const tw = Math.max(34, Math.min(CFG.mode === 'click' ? 150 : CFG.w - 12,
                                    textWidth(txt, 12) + 18));
  const pill = mkview($.NSMakeRect(px, py, tw, 22));
  pill.layer.setCornerRadius(9);
  pill.layer.setBackgroundColor(col(0.04, 0.06, 0.09, 0.62).CGColor);
  pill.layer.setBorderWidth(1);
  pill.layer.setBorderColor(col(0.45, 0.95, 1.0, 0.45).CGColor);
  root.addSubview(pill);
  const tf = $.NSTextField.alloc.initWithFrame($.NSMakeRect(px + 7, py + 3, tw - 14, 16));
  tf.setStringValue(txt);
  tf.setBezeled(false);
  tf.setDrawsBackground(false);
  tf.setEditable(false);
  tf.setSelectable(false);
  tf.setTextColor(col(0.92, 0.99, 1.0, 0.98));
  tf.setFont($.NSFont.systemFontOfSize(12));
  try { tf.setAlignment(2); } catch (e) {}
  root.addSubview(tf);
}
if (CFG.mode === 'click') {
  const dot = mkview($.NSMakeRect(CFG.cpad - 4, CFG.cpad - 4, 8, 8));
  dot.layer.setCornerRadius(4);
  dot.layer.setBackgroundColor(col(0.45, 0.95, 1.0, 0.92).CGColor);
  root.addSubview(dot);
  for (let j = 0; j < 2; j++) {
    const r = mkview($.NSMakeRect(CFG.cpad - 11, CFG.cpad - 11, 22, 22));
    r.layer.setCornerRadius(11);
    r.layer.setBorderWidth(2.0);
    r.layer.setBorderColor(col(0.45, 0.95, 1.0, 0.9).CGColor);
    root.addSubview(r);
    rings.push({v: r, phase: j * 0.5});
  }
  if (CFG.label) {
    const tw2 = Math.max(34, Math.min(150, textWidth(CFG.label, 12) + 18));
    addLabel(CFG.label, CFG.cpad - tw2 / 2, CFG.cpad + 28);
  }
} else {
  for (let i = 6; i >= 1; i--) {
    const s = i * CFG.gstep;
    const v = mkview($.NSMakeRect(CFG.pad - s, CFG.pad - s, CFG.w + 2 * s, CFG.h + 2 * s));
    v.layer.setCornerRadius(CFG.radius + s);
    v.layer.setBorderWidth(CFG.gwidth);
    v.layer.setBorderColor(col(0.20, 0.85, 1.0, 0.045 * i).CGColor);
    root.addSubview(v);
    glow.push({layer: v.layer, i: i});
  }
  const core = mkview($.NSMakeRect(CFG.pad, CFG.pad, CFG.w, CFG.h));
  core.layer.setCornerRadius(CFG.radius);
  core.layer.setBorderWidth(2.5);
  core.layer.setBorderColor(col(0.45, 0.95, 1.0, 0.95).CGColor);
  root.addSubview(core);
  const fill = mkview($.NSMakeRect(CFG.pad + 1, CFG.pad + 1, CFG.w - 2, CFG.h - 2));
  fill.layer.setCornerRadius(CFG.radius);
  fill.layer.setBackgroundColor(col(0.25, 0.85, 1.0, 0.04).CGColor);
  root.addSubview(fill);
  if (CFG.label) {
    const tw = Math.max(34, Math.min(CFG.w - 12, textWidth(CFG.label, 12) + 18));
    addLabel(CFG.label, CFG.pad + CFG.w - tw - 8, CFG.pad + CFG.h - 30);
  }
}
win.setAlphaValue(0.0);
win.orderFront(null);
const tShow = Date.now();
try {
  const obj = {t_visible: tShow, t0: CFG.t0, mode: CFG.mode};
  const data = $(JSON.stringify(obj)).dataUsingEncoding($.NSUTF8StringEncoding);
  $.NSFileManager.defaultManager.createFileAtPathContentsAttributes(
    CFG.trace, data, $());
} catch (e) {}
const FIN = CFG.fade_in, HOLD = CFG.hold, FOUT = CFG.fade_out;
const TOTAL = FIN + HOLD + FOUT;
while (true) {
  const el = Date.now() - tShow;
  if (el >= TOTAL) break;
  let a;
  if (el < FIN) a = el / FIN;
  else if (el < FIN + HOLD) a = 1.0;
  else a = 1.0 - (el - FIN - HOLD) / FOUT;
  win.setAlphaValue(Math.max(0.0, Math.min(1.0, a)));
  const k = 0.55 + 0.45 * Math.abs(Math.sin(el / 620.0));
  if (CFG.mode === 'click') {
    for (let j = 0; j < rings.length; j++) {
      const p = ((el / 640.0) + rings[j].phase) % 1.0;
      const d = 22 + 132 * p;
      const rv = rings[j].v;
      rv.setFrameSize($.NSMakeSize(d, d));
      rv.setFrameOrigin($.NSMakePoint(CFG.cpad - d / 2, CFG.cpad - d / 2));
      rv.layer.setCornerRadius(d / 2);
      rv.layer.setBorderColor(col(0.45, 0.95, 1.0, 0.85 * (1 - p)).CGColor);
    }
  } else {
    for (let i = 0; i < glow.length; i++) {
      glow[i].layer.setOpacity(k * (0.60 + 0.40 * glow[i].i / 6));
    }
  }
  $.NSRunLoop.currentRunLoop.runUntilDate(
    $.NSDate.dateWithTimeIntervalSinceNow(0.016));
}
try { win.setAlphaValue(0.0); win.orderOut(null); } catch (e) {}
"""

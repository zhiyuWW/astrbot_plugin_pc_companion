"""agent-desktop 桥：无障碍树读屏 + 语义动作（纯 stdlib）。

与 pc_cua 的分工（2026-11-14 实测）：
  - pc_cua.elements_json：osascript System Events，只读**前台** app，深度≤3、≤120 条，
    坐标定位（要自己算逻辑点），无动作校验。
  - 本模块：`agent-desktop` 读**指定** app 的完整无障碍树，每个可操作元素带 ref
    （`@<snapshot_id>:eN`），动作直接打 ref，且每条动作自带 element_value 级校验
    （`delivery=delivered_verified`），默认 headless 不动指针、不抢焦点。
实测成本（TextEdit 单窗口）：snapshot 1511 B ≈ 400 tok；type 549 B；get 167 B；
对比一张 1280×720 截图 ≈ 1200 tok 且要两次往返才能验证。

任何一步失败都返回 {"ok": False, "code": ...}，调用方据此回退到 pc_cua 老路径。
"""

import json
import os
import shutil
import subprocess
from copy import deepcopy
from threading import Lock

from pc_core import qos

CANDIDATES = ("/usr/local/bin/agent-desktop", "/opt/homebrew/bin/agent-desktop")
TIMEOUT = 8.0
SNAPSHOT_TIMEOUT = 15.0
#: 观测预算：默认整树深度（agent-desktop --max-depth 默认 10，这里沿用 8）
DEFAULT_DEPTH = 8
MAX_DEPTH = 12

#: round16b：最近一次 snapshot/find 归属的 app（pc_click ref 路径的前台校验基线）
_LAST_APP = ""


def last_app() -> str:
    """最近一次 AX 读取归属的 app 名（空=未知）。只做取证，绝不影响动作。"""
    return _LAST_APP


def binary():
    """agent-desktop 可执行路径；找不到返回空串。"""
    p = shutil.which("agent-desktop")
    if p:
        return p
    for c in CANDIDATES:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return ""


def available():
    return bool(binary())


def _run(args, timeout=TIMEOUT, background=False):
    """跑一条 agent-desktop 命令 → (envelope dict | None, 错误串)。

    background=True 时用 taskpolicy -c background 包一层：读树/解析不抢占前台应用。
    """
    exe = binary()
    if not exe:
        return None, "NOT_INSTALLED"
    argv = [exe] + list(args)
    if background:
        argv = qos.wrap(argv)
    try:
        cp = subprocess.run(argv, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT"
    except OSError as e:
        return None, "SPAWN_FAILED: " + str(e)[:120]
    raw = (cp.stdout or b"").strip()
    if not raw:
        return None, "EMPTY_OUTPUT: " + ((cp.stderr or b"").decode("utf-8", "replace")[:160])
    try:
        env = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None, "BAD_JSON: " + raw[:160].decode("utf-8", "replace")
    if not env.get("ok"):
        err = env.get("error") or {}
        return (env, str(err.get("code") or "ERROR") + ": "
                + str(err.get("message") or "")[:200])
    return env, ""


def _walk(node, out, depth=0, max_depth=8):
    if not isinstance(node, dict) or depth > max_depth:
        return
    ref = node.get("ref_id")
    if ref:
        item = {"ref": ref, "role": node.get("role") or ""}
        name = node.get("title") or node.get("name") or node.get("label") or ""
        if not name and node.get("value") not in (None, "", []):
            name = node.get("value")
        if name:
            item["name"] = str(name)[:80]
        acts = node.get("available_actions") or []
        if acts:
            item["actions"] = [str(a) for a in acts][:8]
        st = node.get("states") or []
        if st:
            item["states"] = [str(s) for s in st][:6]
        out.append(item)
    for child in node.get("children") or []:
        _walk(child, out, depth + 1, max_depth)


def _clamp_depth(depth):
    try:
        d = int(depth)
    except (TypeError, ValueError):
        return DEFAULT_DEPTH
    if d <= 0:
        return DEFAULT_DEPTH
    return max(1, min(MAX_DEPTH, d))


def _timeout_ms(timeout):
    """秒 → 毫秒（agent-desktop --timeout-ms）；<=0/非法 → (0, 0) 表示用引擎默认。"""
    try:
        sec = float(timeout)
    except (TypeError, ValueError):
        sec = 0.0
    if sec <= 0:
        return 0, 0.0
    return max(1, int(round(sec * 1000))), sec


def snapshot(app="", window_id="", interactive_only=True, max_depth=DEFAULT_DEPTH,
             root="", timeout=0):
    """取无障碍树 → {ok, app, snapshot_id, count, elements, complete, depth, root, ...}。

    观测预算（P2-a）：
      - max_depth：只走到第 N 层（agent-desktop --max-depth），减少解析/回传量；
      - root：从某个 ref 的子树开始遍历（agent-desktop --root），只看任务相关区域；
      - timeout：观测截止（秒 → --timeout-ms），超时返回 {ok:False, code:"TIMEOUT"}；
      - complete：False 表示**观测不完整**（引擎 deadline 截断），调用方不得当全量用。
    """
    depth = _clamp_depth(max_depth)
    ms, sec = _timeout_ms(timeout)
    args = ["snapshot", "--compact", "--max-depth", str(depth)]
    if interactive_only:
        args.append("-i")
    if app:
        args += ["--app", str(app)]
    if window_id:
        args += ["--window-id", str(window_id)]
    root_ref = str(root or "").strip()
    if root_ref:
        args += ["--root", root_ref]
    if ms > 0:  # 只在调用方显式给超时时才覆盖引擎默认 deadline（3s）
        args += ["--timeout-ms", str(ms)]
    run_timeout = max(TIMEOUT, sec + 2.0) if sec > 0 else SNAPSHOT_TIMEOUT
    env, err = _run(args, run_timeout, background=True)
    if env is None or err:
        return {"ok": False, "code": err.split(":")[0], "msg": err,
                "depth": depth, "root": root_ref, "timeout": sec}
    data = env.get("data") or {}
    global _LAST_APP
    _LAST_APP = str(data.get("app") or app or _LAST_APP or "")[:80]
    items = []
    _walk(data.get("tree") or {}, items, 0, depth)
    complete = data.get("complete") is not False
    return {"ok": True, "app": data.get("app") or app, "snapshot_id": data.get("snapshot_id") or "",
            "window_id": str(data.get("window_id") or window_id or ""),
            "count": len(items), "elements": items,
            "complete": bool(complete), "truncated": not complete,
            "ref_count": data.get("ref_count"), "depth": depth, "root": root_ref,
            "timeout": sec}


def find(role="", name="", app=""):
    """按属性找元素（比整棵树便宜：实测 323 B）。"""
    args = ["find"]
    if role:
        args += ["--role", str(role)]
    if name:
        args += ["--name", str(name)]
    if app:
        args += ["--app", str(app)]
    env, err = _run(args)
    if env is None:
        return {"ok": False, "code": err.split(":")[0], "msg": err}
    data = env.get("data") or {}
    global _LAST_APP
    _LAST_APP = str(data.get("app") or app or _LAST_APP or "")[:80]
    return {"ok": True, "snapshot_id": data.get("snapshot_id") or "",
            "total": data.get("total_matches", 0),
            "matches": [{"ref": m.get("ref_id") or "", "role": m.get("role") or "",
                         "name": str(m.get("value") or m.get("name") or "")[:80]}
                        for m in (data.get("matches") or [])][:20]}


def _act(args, timeout=TIMEOUT):
    env, err = _run(args, timeout)
    if env is None:
        return {"ok": False, "code": err.split(":")[0], "msg": err}
    data = env.get("data") or {}
    disp = env.get("disposition") or data.get("disposition") or {}
    return {"ok": True, "delivery": disp.get("delivery") or "",
            "verification": (data.get("details") or {}).get("verification_scope") or ""}


def click(ref, button="left", clicks=1):
    """语义点击 ref；双击/右键在 headless 下不可用（需 --headed）。"""
    ref = str(ref or "").strip()
    if not ref.startswith("@"):
        return {"ok": False, "code": "BAD_REF", "msg": "ref 形如 @sxxx:e2，从 snapshot 取"}
    btn = str(button or "left").strip().lower()
    n = max(1, min(3, int(clicks or 1)))
    if btn == "right":
        cmd = ["right-click", ref]
    elif n >= 2:
        cmd = ["double-click", ref, "--headed"]
    else:
        cmd = ["click", ref]
    return _act(cmd)


def type_text(ref, text):
    """把 text 打进 ref（走 --stdin，支持中文/换行），返回校验结果。"""
    ref = str(ref or "").strip()
    if not ref.startswith("@"):
        return {"ok": False, "code": "BAD_REF", "msg": "ref 形如 @sxxx:e2，从 snapshot 取"}
    body = str(text or "")
    if not body.strip():
        return {"ok": False, "code": "EMPTY", "msg": "没有要输入的文字"}
    exe = binary()
    if not exe:
        return {"ok": False, "code": "NOT_INSTALLED", "msg": "agent-desktop 未安装"}
    try:
        cp = subprocess.run([exe, "type", ref, "--stdin"], input=body.encode("utf-8"),
                            capture_output=True, timeout=TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as e:
        return {"ok": False, "code": "SPAWN_FAILED", "msg": str(e)[:120]}
    raw = (cp.stdout or b"").strip()
    try:
        env = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except ValueError:
        return {"ok": False, "code": "BAD_JSON", "msg": raw[:160].decode("utf-8", "replace")}
    if not env.get("ok"):
        err = env.get("error") or {}
        return {"ok": False, "code": str(err.get("code") or "ERROR"),
                "msg": str(err.get("message") or "")[:200]}
    disp = env.get("disposition") or {}
    return {"ok": True, "delivery": disp.get("delivery") or "",
            "verification": ((env.get("data") or {}).get("details") or {})
            .get("verification_scope") or ""}


MAX_DIFF_SCOPES = 32
MAX_DIFF_ELEMENTS = 512
_DIFF_LOCK = Lock()
_LAST_ELEMENTS = {}


def _elem_key(el, index):
    # eN 是遍历位置，仅用于差分，动作始终使用新帧完整 ref。
    ref = str(el.get("ref") or "")
    prefix, _, number = ref.partition(":e")
    if prefix.startswith("@") and number.isdigit():
        return ("slot", number)
    return ref or index


def diff_elements(prev_elements, curr_elements):
    """计算两帧 AX 控件列表的增量 diff（added/changed/removed/unchanged），省 Token。"""
    prev_map = {_elem_key(e, i): e for i, e in enumerate(prev_elements or [])}
    curr_map = {_elem_key(e, i): e for i, e in enumerate(curr_elements or [])}
    added, changed, removed = [], [], []
    unchanged = 0
    for k, cur in curr_map.items():
        old = prev_map.get(k)
        if old is None:
            added.append(cur)
        elif (old.get("role"), old.get("name"), old.get("value"), old.get("states")) != (
            cur.get("role"), cur.get("name"), cur.get("value"), cur.get("states")
        ):
            changed.append(cur)
        else:
            unchanged += 1
    for k, old in prev_map.items():
        if k not in curr_map:
            removed.append({"ref": old.get("ref"), "role": old.get("role"), "name": old.get("name")})
    return {"added": added, "changed": changed, "removed": removed, "unchanged": unchanged}


def snapshot_diff(app="", window_id="", interactive_only=True, max_depth=DEFAULT_DEPTH,
                  timeout=TIMEOUT, root="", background=False):
    """同窗口同查询的完整快照附带 diff。保留 background 兼容旧调用，snapshot 已后台执行。"""
    res = snapshot(app=app, window_id=window_id, interactive_only=interactive_only,
                   max_depth=max_depth, timeout=timeout, root=root)
    if not res.get("ok"):
        return res
    wid = str(res.get("window_id") or window_id or "")
    if not wid:  # 无法确认窗口，避免同 app 跨窗口比较
        return res
    key = (str(res.get("app") or app), wid, bool(interactive_only),
           _clamp_depth(max_depth), str(root or "").strip())
    curr = res.get("elements") or []
    with _DIFF_LOCK:
        prev = _LAST_ELEMENTS.pop(key, None)
        if res.get("complete") is False or res.get("truncated") or len(curr) > MAX_DIFF_ELEMENTS:
            return res
        _LAST_ELEMENTS[key] = deepcopy(curr)
        if len(_LAST_ELEMENTS) > MAX_DIFF_SCOPES:
            del _LAST_ELEMENTS[next(iter(_LAST_ELEMENTS))]
    if prev is not None:
        res["diff"] = diff_elements(prev, curr)
    return res


def invoke(ref):
    """后台 AX 默认动作（Level 4 无打扰，不抢焦点/不移动鼠标）。"""
    ref = str(ref or "").strip()
    if not ref.startswith("@"):
        return {"ok": False, "code": "BAD_REF", "msg": "ref 形如 @sxxx:e2，从 snapshot 取"}
    return _act(["press", ref])


def set_value(ref, value):
    """后台 AX 直接写值（Level 4 无打扰，不抢焦点/不移动鼠标）。"""
    ref = str(ref or "").strip()
    if not ref.startswith("@"):
        return {"ok": False, "code": "BAD_REF", "msg": "ref 形如 @sxxx:e2，从 snapshot 取"}
    return _act(["set-value", ref, str(value if value is not None else "")])


def focus(ref):
    return _act(["focus", str(ref or "").strip()])


def get_text(ref, prop="value"):
    env, err = _run(["get", str(ref or "").strip(), "--property", str(prop or "value")])
    if env is None:
        return {"ok": False, "code": err.split(":")[0], "msg": err}
    return {"ok": True, "value": str((env.get("data") or {}).get("value") or "")[:2000]}


def bounds(ref):
    """按 ref 读元素几何（x/y/width/height，逻辑坐标）；拿不到返回 {ok:False}，绝不抛。"""
    env, err = _run(["get", str(ref or "").strip(), "--property", "bounds"])
    if env is None:
        return {"ok": False, "code": err.split(":")[0], "msg": err}
    value = (env.get("data") or {}).get("value") or {}
    try:
        x, y = float(value.get("x")), float(value.get("y"))
        w, h = float(value.get("width")), float(value.get("height"))
    except (AttributeError, TypeError, ValueError):
        return {"ok": False, "code": "NO_BOUNDS", "msg": "元素没有坐标"}
    if w <= 0 or h <= 0:
        return {"ok": False, "code": "NO_BOUNDS", "msg": "元素没有坐标"}
    return {"ok": True, "x": x, "y": y, "width": w, "height": h}


def _safe_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def window_list(app=""):
    """系统窗口列表（agent-desktop list-windows）→ {ok, count, windows:[...]}。

    顺序即系统 z 序（前→后）；每行 {id, app, pid, title, visible, focused, bounds}。
    用于动作前 C 闸遮挡近似与 D 闸窗口身份复核；失败返回 ok=False（调用方 fail-open）。
    """
    args = ["list-windows"]
    if app:
        args += ["--app", str(app)]
    env, err = _run(args)
    if env is None:
        return {"ok": False, "code": err.split(":")[0], "msg": err, "windows": []}
    data = env.get("data")
    rows = (data if isinstance(data, list)
            else (data or {}).get("windows") if isinstance(data, dict) else [])
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        b = row.get("bounds") or {}
        try:
            bounds = {"x": float(b.get("x")), "y": float(b.get("y")),
                      "width": float(b.get("width")), "height": float(b.get("height"))}
        except (AttributeError, TypeError, ValueError):
            bounds = None
        out.append({"id": str(row.get("id") or ""),
                    "app": str(row.get("app_name") or row.get("app") or ""),
                    "pid": _safe_int(row.get("pid")),
                    "title": str(row.get("title") or ""),
                    "visible": bool(row.get("visible", True)),
                    "focused": bool(row.get("is_focused") or row.get("focused")),
                    "bounds": bounds})
    return {"ok": True, "count": len(out), "windows": out}


def element_info(ref):
    """按 ref 现取 role/states（A 闸的兜底数据源）；每个字段独立 fail-open。"""
    info = {"ok": True, "role": "", "states": [], "ref": str(ref or "")}
    for prop in ("role", "states"):
        env, err = _run(["get", str(ref or "").strip(), "--property", prop])
        if env is None:
            continue
        value = (env.get("data") or {}).get("value")
        if prop == "role":
            info["role"] = str(value or "")[:80]
        elif isinstance(value, dict):
            info["states"] = [str(k) for k, v in value.items() if v][:12]
        elif isinstance(value, (list, tuple)):
            info["states"] = [str(v) for v in value][:12]
        elif value not in (None, ""):
            info["states"] = [str(value)]
    return info


__all__ = ["available", "binary", "snapshot", "find", "click", "type_text", "focus",
           "get_text", "bounds", "doctor", "last_app", "window_list", "element_info"]

def doctor():
    """自检：有没有装、权限给没给（不含屏幕内容）。"""
    if not available():
        return {"ok": False, "msg": "没装 agent-desktop", "path": ""}
    env, err = _run(["status"])
    if env is None:
        return {"ok": False, "msg": err, "path": binary()}
    d = env.get("data") or {}
    perms = d.get("permissions") or d.get("checks") or {}
    return {"ok": True, "path": binary(), "version": d.get("version") or "",
            "platform": d.get("platform") or "", "permissions": perms}


__all__ = ["available", "binary", "snapshot", "find", "click", "type_text", "focus",
           "get_text", "bounds", "doctor", "last_app"]

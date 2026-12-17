"""纯逻辑（不 import astrbot），可离线单测。"""
import hashlib
import json
import os
import shutil
DSH_CLI_CANDIDATES = [
    "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh",
]
DEFAULT_WORKSPACE = "~/Documents/AstrBot工作区"
VERBS = ("写", "改", "建", "删", "跑", "运行", "调试", "修", "测试", "生成", "整理", "安装", "部署", "重构", "分析", "编译", "抓", "下")
def find_dsh_cli(candidates=None):
    for p in (candidates or DSH_CLI_CANDIDATES):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("dsh")
def build_argv(task, session_id=None, cli=None, read_only=False, *,
               permission_mode=None, approval_policy="never", patches=()):
    """headless 子进程 argv（向后兼容旧调用；pc_dsh_task 走 dsh_task.build_argv，热重载即生效）。"""
    cli = cli or find_dsh_cli()
    if not cli:
        raise RuntimeError("找不到 dsh CLI")
    # 2026-11-23 用户新决定：PC 通道要「完全权限跑完」→ 固定 danger-full-access + --approval-policy never。
    # headless 没有实时审批通道，ask 会把需要审批的调用直接拒掉，never 是唯一不阻塞的选择。
    # 旧注释「2026-11-18 按用户要求删除自动授权、回到 DSH 默认策略」是已作废的旧决定，勿再照抄。
    mode = permission_mode or ("read-only" if read_only else "danger-full-access")
    # 2026-11-23 r21 实测：--patch 是 dsh 启动器参数，必须排在 --profile 之前，
    # 放到应用参数之后会被 headless 拒绝（unknown option '--patch'）。
    argv = [cli]
    for p in (patches or ()):
        if p:
            argv += ["--patch", str(p)]
    argv += ["--profile", "headless", "--permission-mode", mode,
             "--approval-policy", approval_policy, "--json"]
    if session_id:
        argv += ["--session-id", session_id]
    argv.append(task)
    return argv
def ensure_workspace(path=None):
    p = os.path.expanduser(path or DEFAULT_WORKSPACE)
    os.makedirs(p, exist_ok=True)
    return p
def is_admin(uid, allowed):
    return str(uid).strip() in {s.strip() for s in str(allowed or "").split(",") if s.strip()}
def classify_intent(task):
    t = (task or "").strip()
    if len(t) < 15:
        return "too_short"
    if not any(v in t for v in VERBS):
        return "no_verb"
    return "ok"
def parse_line(line):
    s = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
    s = s.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        return None
def summarize(events, max_chars=1200):
    """按 recon 报告的真实事件词表汇总（§1.3）：token 只认 status.phase==step_end 的 usage，
    final 的 text/reason/sessionId 一起取。旧格式（顶层 usage、无 reason 的 final）仍兼容。"""
    final, reason, sid, texts, tokens, tools, steps = None, {}, None, [], 0, 0, 0
    for ev in events:
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        if t == "final":
            final = ev.get("text") or ""
            if isinstance(ev.get("reason"), dict):
                reason = ev["reason"]
            sid = ev.get("sessionId") or sid
        elif t == "session":
            sid = ev.get("sessionId") or sid
        elif t == "text" and ev.get("text"):
            texts.append(ev["text"])
        elif t == "tool_call":
            tools += 1
        elif t == "error":
            reason = reason or {"kind": "runner_error", "message": str(ev.get("message") or "")}
        elif t == "status":
            if ev.get("phase") == "step_end":
                steps += 1
            usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else None
            if usage:
                try:
                    tokens += int(usage.get("totalTokens") or 0)
                except (TypeError, ValueError):
                    pass
            if ev.get("phase") == "turn_end" and isinstance(ev.get("reason"), dict):
                reason = reason or ev["reason"]
    body = (final or (texts[-1] if texts else "")).strip()
    truncated = len(body) > max_chars
    if truncated:
        body = body[:max_chars] + "…"
    return {"facts": body, "text": body, "tokens": tokens, "tool_calls": tools,
            "steps": steps, "truncated": truncated, "reason": reason, "session_id": sid}
def read_api_key(cfg_key="", cred_path=None):
    if cfg_key:
        return cfg_key.strip()
    p = os.path.expanduser(cred_path or "~/.dsh/.credentials.yaml")
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                if "DEEPSEEK_API_KEY" in line and ":" in line:
                    return line.split(":", 1)[1].strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""
QUESTION_MARKS = ("?", "？", "吗", "怎么", "为什么", "是什么", "多少", "能不能", "是不是", "查一下")
def is_question(task):
    """纯问答 → 用 read-only 沙箱，缩权限面。"""
    t = (task or "").strip()
    if not t:
        return False
    return t.endswith(("?", "？")) or any(m in t[:14] for m in QUESTION_MARKS)
def dedupe_key(task):
    """同一任务文本的归一化指纹（去空白/小写），用于 10 分钟内去重。"""
    t = "".join((task or "").split()).lower()
    return hashlib.sha1(t.encode("utf-8")).hexdigest()[:16]
SKIP_DIRS = (".git", "node_modules", "__pycache__", ".venv", ".mypy_cache")
def changed_files(workspace, since_ts, limit=12):
    """按 mtime 列出工作区里本次任务动过的文件（相对路径），作为完成证据。"""
    root = os.path.expanduser(workspace or DEFAULT_WORKSPACE)
    hits = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            p = os.path.join(dirpath, name)
            try:
                mtime = os.stat(p).st_mtime
            except OSError:
                continue
            if mtime >= since_ts:
                hits.append((mtime, os.path.relpath(p, root)))
    hits.sort(reverse=True)
    return [rel for _, rel in hits[:limit]]
# --- 截图区域化原语（2026-12 用户要求：只截任务相关区域，全屏仅显式兜底）---
# 纯逻辑层：只算矩形/拼 argv，不执行命令；执行点在 pc_plugin/pc_main.py 的 _capture_png。
# 坐标语义与 pc_cua.capture 的 -R 一致（屏幕逻辑点）。
SCREENCAPTURE = "/usr/sbin/screencapture"
SHOT_PADDING = 8          # 窗口 bbox 外扩（逻辑点）：给标题栏/边框留余量
ELEMENT_PADDING = 4       # 元素 bbox 外扩
SHOT_MAX_PADDING = 240
FULL_PRESETS = ("full", "all", "screen")
BATCH_OPS = ("click", "type", "key", "wait", "screen", "drag", "scroll", "hold")
BATCH_MAX_STEPS = 12
BATCH_WAIT_MAX_MS = 5000
def shot_padding(value=SHOT_PADDING):
    """padding 归一：非法/None → 默认；夹到 0..SHOT_MAX_PADDING。"""
    try:
        p = int(value)
    except (TypeError, ValueError):
        p = SHOT_PADDING
    return max(0, min(SHOT_MAX_PADDING, p))
def parse_shot_region(region):
    """截图目标解析：None/"" → None；full/all/screen → "full"；x,y,w,h → 四元组。
    与 pc_cua.parse_region 的区别：认识 full 预设、纯逻辑可离线单测。非法抛 ValueError。
    """
    if region is None or region == "" or region is False:
        return None
    if isinstance(region, str):
        s = region.strip().lower()
        if s in FULL_PRESETS:
            return "full"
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
    if w <= 0 or h <= 0:
        raise ValueError("region 的宽高要大于 0")
    return (max(0, x), max(0, y), w, h)
def clamp_region(region, screen=None):
    """把区域夹进屏幕逻辑范围（给了 screen=(w,h) 才夹右/下边）；无效返回 None。"""
    try:
        x, y, w, h = (int(v) for v in region)
    except (TypeError, ValueError):
        return None
    x, y, w, h = max(0, x), max(0, y), max(1, w), max(1, h)
    if screen:
        try:
            sw, sh = int(screen[0]), int(screen[1])
        except (TypeError, ValueError, IndexError):
            sw, sh = 0, 0
        if sw > 0 and sh > 0:
            w = min(w, max(1, sw - x))
            h = min(h, max(1, sh - y))
    return (x, y, w, h)
def pad_region(region, padding=SHOT_PADDING, screen=None):
    """区域四周外扩 padding 后夹回屏幕；region 无效返回 None。"""
    try:
        x, y, w, h = (int(float(v)) for v in region)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    p = shot_padding(padding)
    return clamp_region((x - p, y - p, w + 2 * p, h + 2 * p), screen)
def union_bounds(boxes):
    """多个 (x,y,w,h) 的包围盒并集；忽略非法/空，全部无效返回 None。
    用于 ROI：只涉及任务的那几个元素时，截它们的并集而不是整屏/整窗。
    坐标语义与 AX bounds 一致（屏幕逻辑点）。
    """
    xs, ys, xe, ye = [], [], [], []
    for box in boxes or ():
        try:
            x, y, w, h = (float(v) for v in box)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        xs.append(x)
        ys.append(y)
        xe.append(x + w)
        ye.append(y + h)
    if not xs:
        return None
    x0, y0 = min(xs), min(ys)
    return (int(round(x0)), int(round(y0)),
            max(1, int(round(max(xe) - x0))), max(1, int(round(max(ye) - y0))))
def region_from_bboxes(boxes, padding=ELEMENT_PADDING, screen=None):
    """多个元素 bbox → 并集截图区域；无有效 bbox 返回 None。"""
    ub = union_bounds(boxes)
    if not ub:
        return None
    return pad_region(ub, padding, screen)
def image_point_to_screen(ix, iy, ratio, region=None):
    """截图图内像素坐标 → 整屏逻辑坐标：screen = origin + image * ratio。
    ratio = 截图覆盖的逻辑宽 / 图宽（整屏=screen_w/image_w，ROI=region_w/image_w）；
    region=(x,y,w,h) 时 origin 取 region 左上角（整屏截图 origin=(0,0)）。
    取不到有效 ratio 时退回 1.0。
    """
    try:
        r = float(ratio)
    except (TypeError, ValueError):
        r = 1.0
    if r <= 0:
        r = 1.0
    try:
        ox, oy = (int(region[0]), int(region[1])) if region else (0, 0)
    except (TypeError, ValueError, IndexError):
        ox, oy = 0, 0
    try:
        return (int(round(float(ix) * r)) + ox, int(round(float(iy) * r)) + oy)
    except (TypeError, ValueError):
        return (ox, oy)
def image_to_screen_contract(image_size, logical_size, ratio, region=None, tolerance=1):
    """「图像像素 ↔ 屏幕坐标」可验证契约（写进读屏回执，调用方自己就能核对）。
    image_size=(图宽,图高) 像素；logical_size=(截图覆盖的逻辑宽,高)；
    自检 ratio*image_w ≈ logical_w 且 ratio*image_h ≈ logical_h。
    """
    try:
        iw, ih = int(image_size[0]), int(image_size[1])
        lw, lh = int(logical_size[0]), int(logical_size[1])
        r = float(ratio)
    except (TypeError, ValueError, IndexError):
        return {"verified": False}
    try:
        tol = max(0, float(tolerance))
        verified = (r > 0 and iw > 0 and ih > 0 and lw > 0 and lh > 0
                    and abs(r * iw - lw) <= tol and abs(r * ih - lh) <= tol)
    except (TypeError, ValueError):
        verified = False
    origin = [0, 0]
    if region:
        try:
            origin = [int(region[0]), int(region[1])]
        except (TypeError, ValueError, IndexError):
            origin = [0, 0]
    return {"formula": "screen_x = origin_x + image_x * ratio；screen_y = origin_y + image_y * ratio",
            "origin": origin, "ratio": r, "image_px": [iw, ih],
            "logical_size": [lw, lh], "verified": bool(verified)}
def normalize_window_id(value):
    """窗口 id 归一：'w-30884' / '30884' / 30884 → 30884；非法/0 → 0。
    agent-desktop list-windows 的 id 形如 'w-30884'，screencapture -l 要数字 CGWindowID。
    """
    s = str(value or "").strip().lower()
    if s.startswith("w-"):
        s = s[2:]
    try:
        n = int(float(s))
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0
def screencapture_argv(path, region=None, window_id=0, exclude_shadow=True):
    """screencapture argv：窗口 id → -l（默认 -o 去阴影）；否则区域 → -R；都没有 → 整屏。"""
    argv = [SCREENCAPTURE, "-x"]
    wid = normalize_window_id(window_id)
    if wid:
        argv += ["-l", str(wid)]
        if exclude_shadow:
            argv.append("-o")
    elif region:
        argv += ["-R", "%d,%d,%d,%d" % tuple(int(v) for v in region)]
    argv.append(str(path))
    return argv
def plan_shot(region=None, window_id=0, bounds=None, padding=SHOT_PADDING, screen=None):
    """截图目标决策（无副作用）：显式区域 > 窗口 id > bounds+padding > 全屏兜底。
    返回 {"mode": "region|window|full", "region": (x,y,w,h)|None,
          "window_id": int, "padding": int}。
    mode=window 表示按窗口区域 -R；window_id>0 表示按 CGWindowID 的 -l。
    """
    preset = parse_shot_region(region)  # 非法 region 抛 ValueError，由调用方转错误回包
    wid = normalize_window_id(window_id)
    p = shot_padding(padding)
    if preset == "full":
        return {"mode": "full", "region": None, "window_id": 0, "padding": p}
    if wid:
        return {"mode": "window", "region": None, "window_id": wid, "padding": 0}
    if preset:
        reg = clamp_region(preset, screen)
        return {"mode": "region", "region": reg, "window_id": 0, "padding": 0}
    if bounds:
        reg = pad_region(bounds, p, screen)
        if reg:
            return {"mode": "window", "region": reg, "window_id": 0, "padding": p}
    return {"mode": "full", "region": None, "window_id": 0, "padding": p}
# ============ P2-b：动作可执行性四道闸 + effect witness（纯逻辑，离线单测）============
# 口径：闸门只做「正值证据」判定——拿到证据且不过 → 拒绝（结构化 code）；拿不到证据 → unknown，
# 放行但如实标注（AX 未授权/引擎缺失时不能把所有动作全拦死）。默认开启，没有任何开关能关掉。
GATE_NOT_INTERACTIVE = "NOT_INTERACTIVE"
GATE_OUT_OF_VIEWPORT = "OUT_OF_VIEWPORT"
GATE_OCCLUDED = "OCCLUDED"
GATE_WINDOW_CHANGED = "WINDOW_CHANGED"
#: 明确的静态展示角色（不可交互）：只收「确定不可点」的角色，避免把可点的容器误判。
_STATIC_AX_ROLES = frozenset({
    "AXStaticText", "AXHeading", "AXImage", "AXSeparator",
})
#: 不可用状态词（大小写不敏感，可带 AX 前缀）
_DISABLED_STATES = frozenset({"disabled", "unavailable", "notenabled"})
def _norm_state(value):
    s = str(value or "").strip().lower()
    return s[2:] if s.startswith("ax") else s
def _state_disabled(states):
    """状态列表里有禁用证据 → True。支持 "disabled" / "enabled:false" / "AXEnabled=0"。"""
    for st in list(states or []):
        s = _norm_state(st)
        if s in _DISABLED_STATES:
            return True
        if s.startswith("enabled") and (":" in s or "=" in s):
            val = s.replace(":", "=").split("=", 1)[-1].strip()
            if val in ("0", "false", "no", "off"):
                return True
    return False
def _rect4(value):
    """dict/tuple/list → (x, y, w, h) 浮点；形状不对或显式 ok=False 返回 None。"""
    try:
        if isinstance(value, dict):
            if value.get("ok") is False:
                return None
            x, y = value.get("x"), value.get("y")
            w, h = value.get("width"), value.get("height")
        elif isinstance(value, (list, tuple)) and len(value) == 4:
            x, y, w, h = value
        else:
            return None
        return (float(x), float(y), float(w), float(h))
    except (TypeError, ValueError):
        return None
def rect_intersection_area(a, b):
    """两个矩形（dict 或 4 元组）的交集面积；任一形状不对 → 0.0。"""
    ra, rb = _rect4(a), _rect4(b)
    if not ra or not rb:
        return 0.0
    ax, ay, aw, ah = ra
    bx, by, bw, bh = rb
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    right = min(ax + aw, bx + bw) - max(ax, bx)
    bottom = min(ay + ah, by + bh) - max(ay, by)
    if right <= 0 or bottom <= 0:
        return 0.0
    return float(right * bottom)
def point_in_rect(x, y, rect):
    r = _rect4(rect)
    if not r:
        return False
    rx, ry, rw, rh = r
    return rx <= float(x) <= rx + rw and ry <= float(y) <= ry + rh
def gate_interactive(role="", states=()):
    """A 闸：目标元素可交互。静态展示角色 / 禁用状态 → NOT_INTERACTIVE；无元数据 → unknown。"""
    sts = list(states or [])
    if _state_disabled(sts):
        return {"ok": False, "code": GATE_NOT_INTERACTIVE, "known": True,
                "reason": "元素处于禁用（disabled/unavailable）状态"}
    r = str(role or "").strip()
    if r in _STATIC_AX_ROLES:
        return {"ok": False, "code": GATE_NOT_INTERACTIVE, "known": True,
                "reason": "静态展示角色 %s 不可交互" % r}
    return {"ok": True, "code": "", "known": bool(r or sts), "reason": ""}
def gate_viewport(bounds=None, viewport=None):
    """B 闸：元素 bounds 与「窗口/屏幕视口」正交集。完全无交集 → OUT_OF_VIEWPORT。"""
    rb = _rect4(bounds)
    if rb is None:
        return {"ok": True, "code": "", "known": False, "reason": "元素几何不可用"}
    rv = _rect4(viewport)
    if rv is None:
        return {"ok": True, "code": "", "known": False, "reason": "视口几何不可用"}
    if rect_intersection_area(rb, rv) <= 0.0:
        return {"ok": False, "code": GATE_OUT_OF_VIEWPORT, "known": True,
                "reason": "元素 bounds 与窗口/屏幕完全没有交集"}
    return {"ok": True, "code": "", "known": True, "reason": ""}
def gate_occlusion(bounds=None, windows=None, target_pid=0, target_title=""):
    """C 闸：遮挡判定（可测近似，不是系统 hit-test）。
    近似口径：windows 按「前→后」z 序给出（agent-desktop list-windows 顺序）；先找
    「同 pid 且包含元素中心」的第一个可见窗口当作目标窗，再看它**前面**是否有可见窗口
    包含元素中心——有即 OCCLUDED（同 app 的其他窗压在上面也算）。找不到目标窗 / 无窗口
    数据 → unknown 放行（不臆造遮挡结论）。已知局限：不做逐像素 alpha 判断，也不处理
    形状非矩形的窗口。
    """
    rb = _rect4(bounds)
    if rb is None:
        return {"ok": True, "code": "", "known": False, "reason": "元素几何不可用"}
    rows = [w for w in list(windows or []) if isinstance(w, dict)]
    if not rows:
        return {"ok": True, "code": "", "known": False, "reason": "窗口 z 序不可用"}
    cx = rb[0] + rb[2] / 2.0
    cy = rb[1] + rb[3] / 2.0
    target = -1
    try:
        want_pid = int(target_pid or 0)
    except (TypeError, ValueError):
        want_pid = 0
    want_title = str(target_title or "").strip()
    if want_pid:
        hits = []
        for i, w in enumerate(rows):
            if not w.get("visible", True):
                continue
            try:
                pid = int(w.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            if pid == want_pid and point_in_rect(cx, cy, w.get("bounds")):
                hits.append(i)
        if want_title:  # 优先按绑定时看到的窗口标题认窗
            for i in hits:
                if str(rows[i].get("title") or "") == want_title:
                    target = i
                    break
        if target < 0 and hits:  # 无标题：取最靠后（z 序最底）的那扇当目标窗
            target = hits[-1]
    if target < 0:
        return {"ok": True, "code": "", "known": False,
                "reason": "找不到目标窗口（pid 未知或窗口已撤）"}
    for w in rows[:target]:
        if not w.get("visible", True):
            continue
        if point_in_rect(cx, cy, w.get("bounds")):
            return {"ok": False, "code": GATE_OCCLUDED, "known": True,
                    "reason": "目标窗口上方有可见窗口遮挡",
                    "occluded_by": {"app": str(w.get("app") or ""),
                                    "title": str(w.get("title") or "")}}
    return {"ok": True, "code": "", "known": True, "reason": ""}
def action_gates(*, role="", states=(), bounds=None, viewport=None, windows=None,
                 target_pid=0, target_title="", window_check=None):
    """四道闸统一编排（纯函数）：按 a 可交互 → b 视口 → c 遮挡 → d 窗口身份 顺序，
    首个失败即返回结构化 code；全部通过返回 ok=True 并附每道闸的判定状态。
    window_check: {"ok": bool, "code": str, "reason": str} 或 None（未知 → unknown）。
    gates 里每项取值 pass / reject / unknown。
    """
    results = {}
    for name, res in (("interactive", gate_interactive(role, states)),
                      ("viewport", gate_viewport(bounds, viewport)),
                      ("occluded", gate_occlusion(bounds, windows, target_pid,
                                                  target_title))):
        results[name] = "reject" if not res.get("ok") else (
            "pass" if res.get("known") else "unknown")
        if not res.get("ok"):
            return {"ok": False, "code": str(res.get("code") or ""), "gate": name,
                    "reason": str(res.get("reason") or ""), "gates": results,
                    "occluded_by": res.get("occluded_by")}
    if window_check is None:
        results["window"] = "unknown"
    elif window_check.get("ok"):
        results["window"] = "pass"
    else:
        results["window"] = "reject"
        return {"ok": False, "code": str(window_check.get("code") or GATE_WINDOW_CHANGED),
                "gate": "window", "reason": str(window_check.get("reason") or ""),
                "gates": results}
    return {"ok": True, "code": "", "gate": "", "reason": "", "gates": results}
def effect_witness(*, ax_changed=None, pixel_changed=None):
    """动作后 effect witness 三态（纯函数）：changed True / False / None。
    - ax_changed=True 或 pixel_changed=True → changed=True，basis 取先确认变化的那一路；
    - 至少一路「可读且明确没变」且另一路没报变化 → changed=False；
    - 两路都不可用 → changed=None + basis="none"（**无法判定时绝不假装成功**）。
    """
    ax = None if ax_changed is None else bool(ax_changed)
    px = None if pixel_changed is None else bool(pixel_changed)
    if ax:
        return {"changed": True, "basis": "ax_diff", "ax_changed": True,
                "pixel_changed": px}
    if px:
        return {"changed": True, "basis": "pixel_diff", "ax_changed": ax,
                "pixel_changed": True}
    if ax is not None or px is not None:
        return {"changed": False, "basis": "ax_diff" if ax is not None else "pixel_diff",
                "ax_changed": ax, "pixel_changed": px}
    return {"changed": None, "basis": "none", "ax_changed": None, "pixel_changed": None}
def parse_batch_steps(steps, max_steps=BATCH_MAX_STEPS):
    """pc_batch 的 steps 解析/校验（纯函数，失败返回错误 dict 而不抛）。
    返回 (list, error|None)。每步 dict 且 op ∈ click/type/key/wait/screen：
    click 需 ref 或 x,y；type 需 text 或 ref；key 需 keys；wait 的 ms 夹到 1..5000；
    screen 可带 region/max_width/window/scale。步数上限 max_steps（1..BATCH_MAX_STEPS）。
    """
    raw = steps
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            return [], {"ok": False, "code": "BAD_STEPS", "msg": "steps 不是合法 JSON 数组"}
    if not isinstance(raw, (list, tuple)):
        return [], {"ok": False, "code": "BAD_STEPS", "msg": "steps 要是 JSON 数组"}
    try:
        cap = max(1, min(int(max_steps or BATCH_MAX_STEPS), BATCH_MAX_STEPS))
    except (TypeError, ValueError):
        cap = BATCH_MAX_STEPS
    plan = []
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            return [], {"ok": False, "code": "BAD_STEPS", "msg": "第 %d 步不是对象" % i}
        op = str(item.get("op") or "").strip().lower()
        if op not in BATCH_OPS:
            return [], {"ok": False, "code": "BAD_STEPS",
                        "msg": "第 %d 步 op 不支持（%s）" % (i, op or "空")}
        step = dict(item)
        step["op"] = op
        if op in ("drag", "scroll", "hold"):
            fields = ("x", "y", "x2", "y2") if op == "drag" else ("x", "y")
            valid = all(type(item.get(k)) is int and item[k] >= 0 for k in fields)
            if op == "scroll":
                delta = (item.get("dx", 0), item.get("dy", 0))
                valid = valid and any(delta) and all(type(d) is int and abs(d) <= 20 for d in delta)
            if op == "hold":
                valid = valid and type(item.get("ms")) is int and 1 <= item["ms"] <= 5000
            if not valid or item.get("ref") or item.get("assume_pixel_coords"):
                return [], {"ok": False, "code": "BAD_STEPS", "msg": "手势参数非法，需要整屏逻辑坐标"}
        if op == "click":
            if not (str(item.get("ref") or "").strip()
                    or (item.get("x") is not None and item.get("y") is not None)):
                return [], {"ok": False, "code": "BAD_STEPS",
                            "msg": "第 %d 步 click 要给 ref 或 x,y" % i}
        elif op == "type":
            if not (str(item.get("text") or "") or str(item.get("ref") or "").strip()):
                return [], {"ok": False, "code": "BAD_STEPS",
                            "msg": "第 %d 步 type 要给 text 或 ref" % i}
        elif op == "key":
            if not str(item.get("keys") or "").strip():
                return [], {"ok": False, "code": "BAD_STEPS",
                            "msg": "第 %d 步 key 要给 keys" % i}
        elif op == "wait":
            try:
                ms = int(float(item.get("ms") or 200))
            except (TypeError, ValueError):
                ms = 200
            step["ms"] = max(1, min(BATCH_WAIT_MAX_MS, ms))
        plan.append(step)
        if len(plan) >= cap:
            break
    if not plan:
        return [], {"ok": False, "code": "BAD_STEPS", "msg": "steps 不能为空"}
    return plan, None

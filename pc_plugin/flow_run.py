"""round16b：宏回放（pc_flow:run）——把流程经验正文编译成动作序列，原生注入执行。

设计要点（对应用户验收口径）：
  · 编译：`步骤N <label>` + `界面：seen｜mean｜next` → 动作；目标优先按 label 里「引号控件名」
    解析（如「进入微信」），解析不到就 failed_at 返回，**绝不猜坐标盲点**；多实例歧义一律拒跑。
  · 执行：每步 = 动作（原生注入）→ wait_until（cg_hash 变化或 AX 谓词，禁固定 sleep）→ 断言；
    单调预算 budget_ms，超预算中止并返回已执行步数。
  · 安全：dry_run 只解析零注入；实跑前内部必跑同一套编译（未通过即零注入）；前台 app 不符拒跑；
    任何异常 fail-open 返回 {ok:false, failed_at, diff}。
  · 回包：{ok, ms, steps_run, engine, backends, failed_at?, diff?}。

不写库、不发消息、不改人格；注入全部走 pc_native（未授权时 pc_ax/osascript 兜底由 deps 决定）。
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from pc_core.pc_native import fallback_block

KEY_PREFIX = "pc_flow:"
MAX_STEPS = 6
BUDGET_MIN = 100
BUDGET_MAX = 10000
WAIT_MAX_MS = 600
POLL_S = 0.015
AX_POLL_EVERY = 4  # 每 N 次哈希轮询查一次 AX 谓词（agent-desktop find 有 IPC 成本）

_STEP_LINE = re.compile(r"^步骤(\d+)\s+(.+?)(?:（成功\d+）)?$")
_PENDING = re.compile(r"｜待重绑$")  # P3-2：精炼卡的待重绑标记（只剥标记，不改解析结果）
_QUOTED = re.compile(r"[「『“\"]([^」』”\"]{1,40})[」』”\"]")
_KEYLIKE = re.compile(r"^(?:[a-z0-9]+|cmd|shift|ctrl|alt|opt|fn)(?:\+(?:[a-z0-9]+|cmd|shift|ctrl|alt|opt|fn))+$", re.I)
_TYPE_WORDS = ("输入", "打字", "填写", "填入")


# ---------------------------------------------------------------- 编译
def app_of_key(key):
    """pc_flow:<App>[/<flow>] → (app, flow)；非法 key → ("", "")。"""
    tail = str(key or "").strip()
    if tail.startswith(KEY_PREFIX):
        tail = tail[len(KEY_PREFIX):]
    app, _sep, flow = tail.partition("/")
    return app.strip(), flow.strip()


def parse_steps(body):
    """流程正文 → 步骤列表 [{n,label,names,action}]（纯函数，不碰系统）。

    names：label 里「引号控件名」优先；没有引号就把动词/过渡词剥掉后当 AX 名称候选；
    最后兜底整句 label（find 找不到就由调用方 failed_at，不猜坐标）。
    """
    out = []
    for line in str(body or "").splitlines():
        m = _STEP_LINE.match(line.strip())
        if not m:
            continue
        label = _PENDING.sub("", m.group(2).strip()).strip()  # 待重绑标记不进 label
        quoted = [q.strip() for q in _QUOTED.findall(label) if q.strip()]
        names = []
        for q in quoted:
            if len(q) <= 40 and q not in names:
                names.append(q)
        if not quoted:
            for kw in ("点开", "点击", "按下", "点", "按", "选择", "进入", "打开", "关闭", "切换到"):
                if label.startswith(kw) and len(label) > len(kw):
                    cand = label[len(kw):].strip(" ，。,.")
                    if cand and len(cand) <= 40 and cand not in names:
                        names.append(cand)
                    break
            if label and label not in names and len(label) <= 40:
                names.append(label)
        action = "click"
        keylikes = [q for q in quoted if _KEYLIKE.match(q)]
        if keylikes:
            action = "key"
        elif any(w in label for w in _TYPE_WORDS):
            action = "type"
        out.append({"n": int(m.group(1)), "label": label, "names": names,
                    "action": action,
                    "text": (vars_text(label) if action == "type" else "")})
        if len(out) >= MAX_STEPS:
            break
    return out


def vars_text(label):
    """type 动作的文字：label 里第二个引号段（「输入「你好」」→ 你好）；没有则留空等 vars 覆盖。"""
    quoted = [q.strip() for q in _QUOTED.findall(str(label or "")) if q.strip()]
    return quoted[-1] if len(quoted) >= 2 else ""


def app_matches(front, expected):
    """前台 app 是否匹配流程所属 App（别名表 + 子串；任一为空视为未知→不阻断但 diff 标注）。"""
    f = str(front or "").strip().lower()
    exp = str(expected or "").strip().lower()
    diff = {"expected": expected, "front": front}
    if not f or not exp:
        return True, dict(diff, unknown=True)
    try:
        from . import flow_kb  # P4a
        for app, aliases in getattr(flow_kb, "ALIASES", {}).items():
            if str(app).lower() == exp:
                hit = str(app).lower() in f or any(str(a).lower() in f for a in aliases)
                return bool(hit), diff
    except Exception:  # noqa: BLE001 - 别名表不可用只退回子串
        pass
    return bool(exp in f or f in exp), diff


def resolve_step(step, deps):
    """把一个 click/type 步骤解析成唯一 AX 目标（find + bounds）；返回 (ok, diff)。

    多实例（total>1）一律判歧义 → 拒跑；找不到任何候选 → diff 带 tried_names。
    """
    tried = []
    for name in step.get("names") or []:
        res = deps["find"](name)
        total = int((res or {}).get("total") or 0)
        tried.append({"name": name, "total": total, "ok": bool((res or {}).get("ok"))})
        if not (res or {}).get("ok"):
            continue
        if total > 1:  # 多实例：不猜是哪一个
            step["ambiguous"] = {
                "name": name, "total": total,
                "matches": [{"role": m.get("role") or "", "name": m.get("name") or ""}
                            for m in list((res or {}).get("matches") or [])[:5]]}
            return False, {"kind": "ambiguous", "step": step.get("n"),
                           "name": name, "total": total,
                           "matches": step["ambiguous"]["matches"]}
        if total == 1:
            match = list((res or {}).get("matches") or [{}])[0]
            ref = str(match.get("ref") or "")
            if not ref:
                continue
            target = {"name": name, "ref": ref, "role": match.get("role") or ""}
            box = deps["bounds"](ref)
            if (box or {}).get("ok"):
                x, y = float(box["x"]), float(box["y"])
                w, h = float(box["width"]), float(box["height"])
                target["center"] = [int(round(x + w / 2.0)), int(round(y + h / 2.0))]
                target["box"] = [int(round(x)), int(round(y)),
                                 int(round(w)), int(round(h))]
            step["target"] = target
            return True, {}
    return False, {"kind": "not_found", "step": step.get("n"),
                   "label": step.get("label"), "tried": tried}


def compile_flow(data, deps):
    """流程数据 → 可执行计划；返回 (plan|None, failed_at, diff)。

    dry_run 与实跑共用这一份编译：解析不通过就绝不注入。
    """
    steps = parse_steps((data or {}).get("body") or "")
    if not steps:
        return None, "no_steps", {"kind": "empty_plan", "body_head": str((data or {}).get("body") or "")[:200]}
    app = str((data or {}).get("app") or app_of_key((data or {}).get("key") or "")[0])
    front = deps["front_app"]()
    ok, diff = app_matches(front, app)
    if not ok:
        return None, "front_app_mismatch", diff
    for step in steps:
        if step.get("action") == "key":
            combo = (step.get("names") or [""])[0]
            if not combo:
                return None, "resolve_failed", {"kind": "key_no_combo", "step": step["n"]}
            step["combo"] = combo
            continue
        if step.get("action") == "type" and not step.get("text"):
            step["text"] = str(deps["vars"].get("text") or deps["vars"].get("内容") or "")                 if isinstance(deps.get("vars"), dict) else ""
        ok, diff = resolve_step(step, deps)
        if not ok:
            return None, "resolve_failed", diff
    plan = {"key": data.get("key") or "", "app": app, "front_app": front,
            "steps": steps, "dry_run_ok": True}
    return plan, "", {}


# ---------------------------------------------------------------- 执行
# ---- 32b：回放指纹（缓存坐标/步骤是否仍适用于当前环境）---------------------
#: 指纹字段。拿不到的保持 None（调用方不得当 0/"" 比，None = 不可比 = 不判 stale）。
FINGERPRINT_KEYS = ("front_app", "screen", "scale", "displays", "flow_rev",
                    "steps_sig", "app_version")


def _screen_geometry():
    """主屏几何（逻辑点）；拿不到 → None（离线/drill 环境正常返回 None）。"""
    try:
        from pc_core import pc_native  # P4a
        return pc_native.screen_geometry()
    except Exception:  # noqa: BLE001 - 几何拿不到只让该字段为 None
        return None


def fingerprint(data, *, front_app="", screen=None, app_version=None):
    """流程数据 + 当前环境 → 指纹 dict（32b stale 防护）。

    可获得的指纹：目标 App（前台名）、屏幕逻辑尺寸/缩放/显示器数（CoreGraphics 直读）、
    流程 rev、步骤正文哈希（步骤/文案变更即失效）。**拿不到的写 None**（app_version 目前
    没有可靠取法；窗口几何不在本函数采集）。干跑（dry_run）也可以用（只算不解）。
    """
    data = data if isinstance(data, dict) else {}
    steps = parse_steps(str(data.get("body") or ""))
    labels = "|".join(str(step.get("label") or "") for step in steps)
    sig = hashlib.sha1(labels.encode("utf-8", "ignore")).hexdigest()[:16] if labels else None
    geom = screen if isinstance(screen, dict) else _screen_geometry()
    fp = {"front_app": (str(front_app).strip()[:40] or None),
          "screen": None, "scale": None, "displays": None,
          "flow_rev": None, "steps_sig": sig, "app_version": None}
    try:
        if data.get("rev") is not None:
            fp["flow_rev"] = int(data.get("rev"))
    except (TypeError, ValueError):
        fp["flow_rev"] = None
    try:
        if isinstance(geom, dict):
            size = geom.get("size") or []
            if len(size) >= 2:
                fp["screen"] = "%gx%g" % (float(size[0]), float(size[1]))
            scale = geom.get("scale")
            fp["scale"] = round(float(scale), 4) if scale is not None else None
            fp["displays"] = int(geom.get("displays") or 0) or None
    except Exception:  # noqa: BLE001 - 坏几何只让字段 None，绝不臆造
        pass
    if app_version is not None:  # 没有可靠取法时保持 None（需真机埋点）
        fp["app_version"] = str(app_version)[:40]
    return fp


def stale_fingerprint(cached, current):
    """缓存指纹 vs 当前指纹：返回 (stale, diff)。只比较双方都非 None 的字段。

    任一侧为 None = 该维度拿不到（或缓存时没采到），不据此判失效（宁可放行也不误杀）；
    判 stale 时 diff 带每个字段的缓存值/当前值，调用方落 n_fail（不静默当成功）。
    """
    old = cached if isinstance(cached, dict) else {}
    new = current if isinstance(current, dict) else {}
    keys, detail = [], {}
    for name in FINGERPRINT_KEYS:
        before, after = old.get(name), new.get(name)
        if before is None or after is None:
            continue
        if str(before) != str(after):
            keys.append(name)
            detail[name] = {"cached": before, "now": after}
    return bool(keys), {"kind": "stale_fp", "keys": keys, "diff": detail}


def tool_for_action(action):
    """回放步骤动作 → 对应的 pc_* 工具名（安全闸 gate_tool 的拦截口径）。未知/只读 → ""。"""
    return {"click": "pc_click", "type": "pc_type", "key": "pc_key"}.get(
        str(action or "").strip().lower(), "")


def _fail(out, started, failed_at, diff=None, **extra):
    out.update({"ok": False, "failed_at": failed_at,
                "ms": round((time.perf_counter() - started) * 1000.0, 1)})
    if diff is not None:
        out["diff"] = diff
    out.update(extra)
    return out


def _region_of(step):
    """动作前指纹区域：目标框外扩到 hash 裁剪上限（没有坐标返回 None）。"""
    center = (step.get("target") or {}).get("center")
    if not center:
        return None
    try:
        from pc_core import pc_native  # P4a
        rx, ry, rw, rh = pc_native.hash_rect(center[0] - pc_native.HASH_MAX_W / 2.0,
                                             center[1] - pc_native.HASH_MAX_H / 2.0,
                                             pc_native.HASH_MAX_W, pc_native.HASH_MAX_H)
        return [rx, ry, rw, rh]
    except Exception:  # noqa: BLE001
        return None


def _wait_until(step, expect_name, deps, deadline, region, base=None):
    """等待变化：cg_hash 相对「动作前」基线变化，或 AX 谓词出现；轮询、非固定 sleep。

    base 必须由调用方在动作**之前**采样（动作之后再采会把变化本身当成基线，永远等不到）。
    """
    polls, ax_hits, changed = 0, 0, False
    why = ""
    stop_reason = deps.get("stop_reason", lambda: "")
    next_ax = time.perf_counter() + (AX_POLL_EVERY - 1) * POLL_S
    while True:
        why = stop_reason()
        if why:
            break
        now = time.perf_counter()
        if now >= deadline:
            why = "deadline"
            break
        polls += 1
        if region and base is not None:
            hv = deps["hash"](*region)
            if time.perf_counter() >= deadline or stop_reason():
                why = stop_reason() or "deadline"
                break
            if hv is not None and hv != base:
                changed = True
                why = "changed"
                break
        if expect_name and time.perf_counter() >= next_ax:
            res = deps["find"](expect_name)
            next_ax = time.perf_counter() + AX_POLL_EVERY * POLL_S
            if time.perf_counter() >= deadline or stop_reason():
                why = stop_reason() or "deadline"
                break
            if int((res or {}).get("total") or 0) >= 1:
                ax_hits += 1
                why = "ax_predicate"
                break
        # 活跃期快速采样，静止时逐级退避；不跨过下一次 AX 检查和总预算。
        wake = min(deadline, next_ax) if expect_name else deadline
        # 从采样开始计时，扣除读图耗时。为 20ms 短时变化留出调度余量。
        cadence = POLL_S if polls < 4 else .019
        delay = max(0., now + cadence - time.perf_counter())
        time.sleep(max(0., min(delay, wake - time.perf_counter())))
    return bool(changed or ax_hits), {"changed": bool(changed),
                                     "ax_predicate": bool(ax_hits),
                                     "polls": polls, "why": why,
                                     "baseline_hash": base}


def _do_action(step, deps):
    """执行一步注入；返回 (ok, engine, inject_ms, err, target_ref)。原生优先、失败回老路。"""
    target = step.get("target") or {}
    ref = str(target.get("ref") or "")
    stop_reason = deps.get("stop_reason", lambda: "")
    if reason := stop_reason():
        return False, "blocked", 0., reason, ref
    if step.get("action") == "key":
        ok, err, ms = deps["key"](step.get("combo") or "")
        if ok:
            return True, "native", ms, "", ref
        if reason := fallback_block(err):
            return False, "native", ms, reason, ref
        if reason := stop_reason():
            return False, "blocked", ms, reason, ref
        fok, ferr = deps["key_fallback"](step.get("combo") or "")
        return bool(fok), "osascript", 0.0, "" if fok else (err or ferr), ref
    if step.get("action") == "type":
        res = deps["ax_type"](ref, step.get("text") or "")
        return bool((res or {}).get("ok")), "ax", 0.0, str((res or {}).get("msg") or ""), ref
    center = target.get("center")
    if center:
        ok, err, ms = deps["click"](int(center[0]), int(center[1]), "left", 1)
        if ok:
            return True, "native", ms, "", ref
        nerr = str(err or "")
        if reason := fallback_block(nerr):
            return False, "native", ms, reason, ref
    else:
        nerr = "no_bounds"
    if reason := stop_reason():
        return False, "blocked", 0., reason, ref
    res = deps["ax_click"](ref, "left", 1)
    return bool((res or {}).get("ok")), "ax", 0.0, \
        "" if (res or {}).get("ok") else (nerr or str((res or {}).get("msg") or "")), ref


def run(key, vars=None, dry_run=False, budget_ms=1500, deps=None, on_step=None,
        gate=None, expect_fp=None):
    """pc_flow:run 的实现（同步；用 asyncio.to_thread 调）。任何异常 fail-open。

    32b 两项安全接线：
    · gate(step) -> "" = 放行、非空 = 拒绝文案：每步注入**之前**调用（生产里接
      task_auth.gate_tool）；拒绝即中止，零注入（宏回放不得绕过工具授权）。
    · expect_fp：上次成功回放时缓存的环境指纹；与本次指纹不一致 → failed_at=stale_fp，
      diff 带差异字段，调用方把这次失效记成一次 n_fail（不静默当成功）。
    """
    started = time.perf_counter()
    try:
        budget = max(BUDGET_MIN, min(BUDGET_MAX, int(float(budget_ms or 1500))))
    except (TypeError, ValueError):
        budget = 1500
    out = {"ok": False, "ms": 0.0, "steps_run": 0, "engine": "", "dry_run": bool(dry_run),
           "budget_ms": budget, "key": str(key or "")}
    try:
        deps = deps or default_deps()
        out["backends"] = deps["backends"]()
        vard = deps.get("vars") or {}
        if isinstance(vard, str):
            try:
                vard = json.loads(vard) if vard.strip() else {}
            except ValueError:
                return _fail(out, started, "bad_vars", {"kind": "vars_not_json"})
        if not isinstance(vard, dict):
            vard = {}
        deps["vars"] = vard
        app, flow = app_of_key(key)
        if not app:
            return _fail(out, started, "bad_key", {"kind": "bad_key", "key": str(key or "")})
        data = deps["open_flow"](app, flow)
        if not (data or {}).get("ok"):
            return _fail(out, started, "no_flow",
                         {"kind": "no_flow", "key": str(key or ""),
                          "names": (data or {}).get("names") or [],
                          "msg": (data or {}).get("msg") or ""})
        out["key"] = data.get("key") or key
        out["app"] = data.get("app") or app
        plan, failed_at, diff = compile_flow(data, deps)
        if plan is None:
            return _fail(out, started, failed_at or "resolve_failed", diff,
                         compile={"key": out["key"], "app": out["app"]})
        out["compile"] = {"key": plan["key"], "app": plan["app"],
                          "front_app": plan["front_app"],
                          "steps": [{"n": s["n"], "label": s["label"],
                                     "action": s["action"],
                                     "target": (s.get("target") or {}).get("name") or ""}
                                    for s in plan["steps"]]}
        current_fp = fingerprint(data, front_app=plan.get("front_app") or "")
        out["fp"] = current_fp
        if not dry_run and isinstance(expect_fp, dict):
            stale, fp_diff = stale_fingerprint(expect_fp, current_fp)
            if stale:  # 缓存坐标/步骤已不适用于当前窗口/屏幕/App 版本 → 退回重新探测
                return _fail(out, started, "stale_fp", fp_diff,
                             compile={"key": out["key"], "app": out["app"]})
        if dry_run:  # 只解析、零注入
            out.update({"ok": True, "engine": "none", "steps_planned": len(plan["steps"]),
                        "ms": round((time.perf_counter() - started) * 1000.0, 1)})
            return out
        # 实跑：编译已通过（等价内部 dry-run），才允许注入
        out["dry_run_ok"] = True
        deadline = started + budget / 1000.0
        engines = []
        steps = plan["steps"]
        for idx, step in enumerate(steps):
            if (deadline - time.perf_counter()) * 1000.0 < 30:
                return _fail(out, started, "budget",
                             {"kind": "budget", "step": step["n"],
                              "executed": out["steps_run"]},
                             engine=",".join(engines))
            # 每步动作前重新校验前台 app（安全校验不因提速丢失）
            front = deps["front_app"]()
            same, adiff = app_matches(front, plan["app"])
            if not same:
                return _fail(out, started, "front_app_mismatch", adiff,
                             step=step["n"], engine=",".join(engines))
            if callable(gate):  # 32b：高副作用动作仍必须过授权闸（不可回放无授权动作）
                try:
                    denied = str(gate(step) or "")
                except Exception:  # noqa: BLE001 - 闸门自身异常按放行处理（gate_tool 自己 fail-open）
                    denied = ""
                if denied:
                    return _fail(out, started, "unauthorized",
                                 {"kind": "unauthorized", "step": step["n"],
                                  "action": step.get("action") or "",
                                  "msg": denied[:160]},
                                 step=step["n"], engine=",".join(engines))
            region = _region_of(step)
            base = deps["hash"](*region) if region else None  # 动作前基线，用于判「画面变了」
            # round18：每步目标框上报（只实跑、dry_run 在前面已返回；叠加层任何异常绝不中断回放）
            if on_step is not None:
                try:
                    _tgt = step.get("target") or {}
                    on_step(step.get("n"), step.get("label") or "",
                            _tgt.get("box"), step.get("action") or "")
                except Exception:  # noqa: BLE001 - 叠加层失败绝不影响宏回放
                    pass
            ok, engine, inject_ms, err, ref = _do_action(step, deps)
            engines.append(engine)
            if not ok:
                return _fail(out, started, "action_failed",
                             {"kind": "action_failed", "step": step["n"],
                              "label": step["label"], "engine": engine, "err": str(err)[:200]},
                             engine=",".join(engines), inject_ms=round(inject_ms, 2))
            expect = ""
            if idx + 1 < len(steps):
                nxt = steps[idx + 1]
                expect = str((nxt.get("target") or {}).get("name") or "")
            wait_deadline = min(deadline, time.perf_counter() + WAIT_MAX_MS / 1000.0)
            wok, winfo = _wait_until(step, expect, deps, wait_deadline, region, base)
            if not wok:
                return _fail(out, started, "assert_failed",
                             {"kind": "assert_failed", "step": step["n"],
                              "label": step["label"], "wait": winfo,
                              "expect": expect or "画面变化"},
                             engine=",".join(engines), inject_ms=round(inject_ms, 2),
                             steps_run=out["steps_run"])
            out["steps_run"] = idx + 1
        out.update({"ok": True, "engine": ",".join(engines) or "none",
                    "ms": round((time.perf_counter() - started) * 1000.0, 1),
                    "backends": deps["backends"]()})
        return out
    except Exception as exc:  # noqa: BLE001 - 宏回放任何异常都 fail-open
        return _fail(out, started, "exception", {"kind": "exception", "err": repr(exc)[:240]})


def format_log(result):
    """固定格式的一行日志（日志格式是 drill 断言项）。"""
    r = result or {}
    b = r.get("backends") or {}
    return ("[pc_flow:run] key=%s dry_run=%s ok=%s steps=%s/%s ms=%s engine=%s "
            "backends=hash:%s,inject:%s failed_at=%s"
            % (r.get("key") or "-", bool(r.get("dry_run")), bool(r.get("ok")),
               r.get("steps_run", 0),
               (r.get("compile") or {}).get("steps") and len((r.get("compile") or {}).get("steps"))
               or r.get("steps_planned", 0),
               r.get("ms", 0), r.get("engine") or "-", b.get("hash") or "?",
               b.get("inject") or "?", r.get("failed_at") or "-"))


# ---------------------------------------------------------------- 生产依赖
def default_deps():
    """装配生产依赖：pc_ax（解析/动作兜底）+ pc_native（注入/指纹）+ pc_cua（osascript 前台/按键）。"""
    from pc_core import pc_ax  # P4a
    from pc_core import pc_cua
    from pc_core import pc_native

    def front_app():
        try:
            rc, out, _ = pc_cua._run([pc_cua.OSASCRIPT, "-e", pc_cua.FRONT_APP_SCRIPT], 5)
            return str(out or "").strip()[:80] if rc == 0 else ""
        except Exception:  # noqa: BLE001 - 取证失败不阻断（app_matches 会标 unknown）
            return ""

    def click(x, y, button="left", clicks=1):
        t = time.perf_counter()
        try:
            ok, err = pc_native.cg_click(x, y, button=button, clicks=clicks)
        except Exception as exc:  # noqa: BLE001
            ok, err = False, repr(exc)[:160]
        return bool(ok), str(err or ""), round((time.perf_counter() - t) * 1000.0, 3)

    def key(combo):
        t = time.perf_counter()
        try:
            ok, err = pc_native.cg_key(combo)
        except Exception as exc:  # noqa: BLE001
            ok, err = False, repr(exc)[:160]
        return bool(ok), str(err or ""), round((time.perf_counter() - t) * 1000.0, 3)

    def key_fallback(combo):
        try:
            rc, err = pc_cua._run([pc_cua.OSASCRIPT, "-e", pc_cua.key_combo(combo)], 10)
            return rc == 0, str(err or "")
        except Exception as exc:  # noqa: BLE001
            return False, repr(exc)[:160]

    def backends():
        try:
            return {"hash": pc_native.hash_backend(),
                    "inject": "native" if pc_native.ax_trusted() else "none"}
        except Exception:  # noqa: BLE001
            return {"hash": "none", "inject": "none"}

    def ax_click(ref, button="left", clicks=1):
        try:
            return pc_ax.click(str(ref or ""), button, clicks)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "msg": repr(exc)[:160]}

    def ax_type(ref, text):
        try:
            return pc_ax.type_text(str(ref or ""), str(text or ""))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "msg": repr(exc)[:160]}

    return {
        "open_flow": lambda app, flow="": _open_flow(app, flow),
        "front_app": front_app,
        "find": lambda name: pc_ax.find(name=str(name or "")),
        "bounds": lambda ref: pc_ax.bounds(str(ref or "")),
        "click": click,
        "ax_click": ax_click,
        "key": key,
        "key_fallback": key_fallback,
        "ax_type": ax_type,
        "hash": lambda x, y, w, h: pc_native.cg_hash(x, y, w, h),
        "backends": backends,
        "vars": {},
    }


def _flow_module():
    """取「包内那份」flow_kb（与 capability_hint 同族）。

    裸 `import flow_kb` 会命中 main.py:12 sys.path hack 产生的**顶层副本**：那份模块没有包
    上下文，flow_kb.py:50-53 的 `from .ops_store import OpsStore` 失败 → OpsStore=None
    → attach() 装不出 _INDEX → _load() 恒 None → open_flow 恒 no_flow（round17b 缺陷）。
    生产里插件包名不是目录名（AstrBot 注册成 data.plugins.<name>.*），所以除相对导入外还要
    按「同目录 + OpsStore 已可用」在 sys.modules 里认亲，最后才退回裸导入（=修前 fail-open）。
    """
    import importlib.util
    import os
    import sys

    here = os.path.dirname(os.path.abspath(__file__))

    def good(mod):
        f = getattr(mod, "__file__", "") or ""
        return (getattr(mod, "OpsStore", None) is not None
                and os.path.dirname(os.path.abspath(f)) == here)

    try:
        from . import flow_kb as module  # 包内运行（被相对导入时）
        return module
    except Exception:  # noqa: BLE001 - 顶层运行（main.py 裸 import）没有包上下文
        pass
    plugin = _PLUGIN[0]
    base = ""
    if plugin is not None:  # 插件实例所在包 = flow_kb 所在包（pc_control.main 与 flow_kb 同目录）
        base = str(getattr(getattr(plugin, "__class__", None), "__module__", "")
                   or getattr(plugin, "__module__", "") or "").rsplit(".", 1)[0]
    if base:
        try:
            return importlib.import_module(base + ".flow_kb")
        except Exception:  # noqa: BLE001 - 包名与目录名不同（data.plugins.<name>）时走下面的认亲
            pass
    for name, mod in list(sys.modules.items()):  # 认亲：同目录且 OpsStore 可用的副本
        if name.endswith(".flow_kb") and good(mod):
            return mod
    # 用 sys.modules 里同目录的任一包模块定位包名，再按包上下文显式装载（相对导入才有效）
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", "") or ""
        if not f.endswith(".py") or os.path.dirname(os.path.abspath(f)) != here:
            continue
        pkg = name.rsplit(".", 1)[0]
        if not pkg or (pkg + ".flow_kb") in sys.modules:
            continue
        try:
            spec = importlib.util.spec_from_file_location(pkg + ".flow_kb",
                                                          os.path.join(here, "flow_kb.py"))
            new = importlib.util.module_from_spec(spec)
            sys.modules[pkg + ".flow_kb"] = new
            spec.loader.exec_module(new)
            if good(new):
                return new
        except Exception:  # noqa: BLE001
            sys.modules.pop(pkg + ".flow_kb", None)
    from . import flow_kb  # drill / 旧环境兜底（保持修前 fail-open 行为）
    return flow_kb


def _open_flow(app, flow=""):
    """按 key 取流程（与 pc_flow:open 同一后端；装配失败 fail-open）。

    先借**已加载的包内 capability_hint**（pc_flow:open 生产路径就是它，已实测 rev53 可用）；
    拿不到才自行解析 flow_kb 副本。
    """
    import sys
    for name, mod in list(sys.modules.items()):
        if name.endswith(".capability_hint") and callable(getattr(mod, "open_flow", None)):
            try:
                return mod.open_flow(_PLUGIN[0], app, flow)
            except Exception:  # noqa: BLE001 - 借道失败就回自己的装配
                break
    flow_kb = _flow_module()
    try:
        flow_kb.attach(_PLUGIN[0]) if _PLUGIN[0] is not None else None
    except Exception:  # noqa: BLE001
        pass
    return flow_kb.open_flow(app, flow)


#: main.py 在插件实例上注册，供 _open_flow 装配 pc_ops 后端（drill 不设也能跑 FakeIndex）
_PLUGIN = [None]


def bind_plugin(plugin):
    """把插件实例交给 flow_run（main.py 加载时调用一次；只用于 KB 装配）。"""
    _PLUGIN[0] = plugin


__all__ = ["run", "parse_steps", "compile_flow", "app_of_key", "app_matches",
           "format_log", "default_deps", "bind_plugin", "KEY_PREFIX"]

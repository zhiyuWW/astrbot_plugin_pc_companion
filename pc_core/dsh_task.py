"""DSH 子任务通道（pc_dsh_task 的全部逻辑）：拼 argv / 起子进程 / 解析 NDJSON 事件 /
读结构化出口 result.json / 联网授权状态机 / cwd 白名单 / 单飞锁。

为什么新逻辑都放这个文件：AstrBot 热重载不会重新导入 sys.modules 里的旧模块（pc_core 已两次实证），
新模块名第一次导入一定是新代码；main.py 只做门禁与审计接线。
不 import astrbot；只用标准库，可离线单测（tools/pc_dsh_task_drill.py）。

决策来由（2026-11-23 用户拍板，详见 .dsh-switchman/dsh-as-tool-recon.md）：
- 通道 = headless 子进程 + NDJSON（方案 A）；argv 固定完全权限 danger-full-access + --approval-policy never，
  缺一即失败（headless 没有实时审批通道，ask 会把需要审批的调用直接拒掉）；
- PTC 用 --patch 覆盖（tool-executor-native 停、tool-executor-ptc 起），面板可关；
- 结构化出口 = 任务里约定写 <cwd>/.dsh-task/result.json，插件读文件；读不到回退 final 文本并标 structured=None；
- 成功判据 = exit code 0 且 final.reason.kind == "completed"，缺一即失败；
- 联网默认关：prompt 写死禁止 + 机械停掉联网工具（no-net patch）；只有用户明确同意（一次性授权）才放行。
"""
import asyncio
import json
import os
import re
import shutil
import signal
import struct
import time
import uuid

DEFAULT_WORKSPACE = "~/Documents/AstrBot工作区"
WS_SUBDIR = "dsh"                      # 每个任务目录：<workspace>/dsh/<yyyymmdd-hhmmss>-<短id>
RESULT_REL = (".dsh-task", "result.json")
RESULT_DIR = ".dsh-task"
DEFAULT_TIMEOUT = 600                  # 面板 cua_dsh_timeout_sec 默认
MAX_TIMEOUT = 1800                     # 面板 cua_dsh_max_timeout_sec 默认（硬上限）
MIN_TIMEOUT = 30
DEFAULT_NET_TTL = 300                  # 面板 cua_dsh_net_grant_ttl_sec 默认
PTC_PATCH_NAME = "headless-ptc.yml"
NONET_PATCH_NAME = "headless-nonet.yml"
# 官方 Team patch：DSH docs/user/guide/python-sdk.zh.md §启用 Team 模式（agent-team.defaultEnabled）
TEAM_PATCH_NAME = "headless-team.yml"
# 0.2.2-rc.5 实测：dsh-base 的联网工具面就是 tool-web（另两个是它依赖的 provider layer）
KNOWN_NET_IDS = ("tool-web", "web-fetch-http", "web-search-deepseek")
BASE_PATCH_INNER = "dsh/node_modules/@deepseek-ai/dsh-base/cordis.patch.yml"
CLI_CANDIDATES = ("/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh",)
CONSENT_WORDS = ("同意", "批准", "允许", "授权", "可以", "没问题")
CONSENT_BARE = {"好", "好的", "行", "ok", "okay", "yes", "可以", "同意", "批准", "允许", "授权", "没问题"}
DENY_WORDS = ("不同意", "别", "不要", "不用", "拒绝", "取消", "不行", "算了", "不要联网")

ERROR_HINTS = {
    "NO_API_KEY": "缺少 DEEPSEEK_API_KEY，没法起 DSH 子任务",
    "NO_CLI": "找不到 dsh 命令行（DeepSeek Harness 桌面版）",
    "EMPTY_TASK": "任务书是空的",
    "CWD_FAILED": "建任务工作目录失败",
    # 问题④：工作空间 fail-closed（绝对路径 / 存在 / 是目录，缺一即拒绝建会话）
    "WORKSPACE_EMPTY": "DSH 工作空间未配置（advanced.dsh.workspace_dir 不能为空）",
    "WORKSPACE_NOT_ABSOLUTE": "DSH 工作空间必须是绝对路径（advanced.dsh.workspace_dir）",
    "WORKSPACE_NOT_FOUND": "DSH 工作空间不存在（advanced.dsh.workspace_dir）",
    "WORKSPACE_NOT_DIR": "DSH 工作空间不是目录（advanced.dsh.workspace_dir）",
    "WORKSPACE_BAD_PATH": "DSH 工作空间路径无法解析（advanced.dsh.workspace_dir）",
}


def patch_path(name):
    """插件目录下随包分发的 patch yml 绝对路径。"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def find_cli():
    for p in CLI_CANDIDATES:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("dsh") or ""


# 2026-11-23 r21 实测（dsh 0.2.2-rc.5，原文见 .dsh-switchman/r21-dsh-help.txt）：
#   dsh --help                → 启动器参数：--profile / --patch <path>（可重复）/ --from-default-profile /
#                               --dump-config* 。--patch 是「启动器」参数，用来叠加 profile 层之外的 patch 列表。
#   dsh --profile headless --help → 应用参数：--json / --session-id / --permission-mode <preset> /
#                               --approval-policy {ask,never} / --add-dir <path>。
# 顺序硬约束（实测两次）：--patch 必须放在 --profile 之前；放到应用参数之后会被 headless 当未知选项
# 直接拒绝（exit 1，{"type":"error","message":"unknown option '--patch'"}）。旧版把 --patch 放最后
# 就是 2026-11-23 18:12 实网失败 "unknown option --patch" 的根因。
# 权限：--permission-mode danger-full-access 是 profile 里真实存在的 preset（sandbox=danger-full-access,
# approval=never）；--approval-policy never 是 headless 帮助里的合法取值（choices: ask, never）。
# PTC：当前版本没有 --ptc 之类的开关，只能靠启动器 --patch 停 tool-executor-native、起
# tool-executor-ptc（headless-ptc.yml）；已用 --dump-config 验证 patch 生效（disabled: false）。


def build_argv(task, cli_path, *, session_id=None, ptc=True, ptc_patch=None,
               nonet_patch=None, team_patch=None, agent_teams=True,
               full_access=True, permission_mode=None, approval_policy="never",
               add_dirs=None):
    """拼 headless 子进程 argv。不传 session_id = 每次全新会话（session-<uuid> 由 DSH 生成）。

    顺序：启动器参数（--patch）→ --profile → 应用参数（--permission-mode/--approval-policy/--json）
    → --session-id → 任务文本。--patch 必须在 --profile 之前，否则 headless 报 unknown option。

    官方依据（本机 0.2.2-rc.5）：
    - `dsh --help`：--patch <path> 是启动器参数（叠加 profile 之上的 patch 列表，可重复）；
    - `dsh --profile headless --help`：--permission-mode <preset> / --approval-policy {ask,never}；
    - 完全访问 = permission preset danger-full-access（headless --dump-config 里该 preset =
      sandbox: danger-full-access + approval: never）；
    - PTC 无独立 CLI 开关，只能用 --patch 覆盖 tool-executor-ptc（headless README 指引 PTC overlay）；
    - 子代理团队默认关，官方 Team patch 设 agent-team.config.defaultEnabled: true。
    """
    argv = [str(cli_path)]
    for p in ((team_patch if agent_teams else None),
              (ptc_patch if ptc else None), nonet_patch):
        if p:
            argv += ["--patch", str(p)]
    mode = str(permission_mode or ("danger-full-access" if full_access else "workspace-write"))
    argv += ["--profile", "headless",
             "--permission-mode", mode,
             "--approval-policy", str(approval_policy)]
    # 文件边界硬约束（问题④）：workspace-write 下用 --add-dir 显式放行工作空间根；
    # danger-full-access 下不加（该 preset 无文件沙箱，加了只是噪音）。选项拼写经
    # `dsh --profile headless --help` 实测：--add-dir <path>（可重复，仅 workspace-write 生效）。
    if mode == "workspace-write":
        for extra in (add_dirs or ()):
            if str(extra or "").strip():
                argv += ["--add-dir", str(extra)]
    argv += ["--json"]
    if session_id:
        argv += ["--session-id", str(session_id)]
    argv.append(str(task))
    return argv


def resolve_workspace(workspace):
    """用户配置的「DSH 任务工作区」→ 绝对路径；为空时 fail-soft 回落 DEFAULT_WORKSPACE。

    返回 (绝对路径, 是否回落)。回落只发生在配置为空/全空白，绝不改成进程 cwd 或插件目录。
    """
    raw = str(workspace or "").strip()
    if not raw:
        return os.path.abspath(os.path.expanduser(DEFAULT_WORKSPACE)), True
    return os.path.abspath(os.path.expanduser(raw)), False


def validate_workspace_dir(workspace):
    """校验「DSH 会话唯一允许的工作空间」（问题④）：绝对路径 / 存在 / 是目录，fail-closed。

    返回 (realpath, "") 合法；否则 ("", 稳定错误码)，由 prepare 直接拒绝建会话。
    """
    raw = str(workspace or "").strip()
    if not raw:
        return "", "WORKSPACE_EMPTY"
    try:
        expanded = os.path.expanduser(raw)
    except (OSError, ValueError):
        return "", "WORKSPACE_BAD_PATH"
    if not os.path.isabs(expanded):
        return "", "WORKSPACE_NOT_ABSOLUTE"
    try:
        path = os.path.realpath(expanded)
    except (OSError, ValueError):
        return "", "WORKSPACE_BAD_PATH"
    if not os.path.exists(path):
        return "", "WORKSPACE_NOT_FOUND"
    if not os.path.isdir(path):
        return "", "WORKSPACE_NOT_DIR"
    return path, ""


def make_cwd(workspace, now=None, tid=None):
    """在工作区根下新建 per-task 子目录并返回 realpath（含 <workspace>/dsh 一级）。

    新 DSH Session 的工作目录 = 子进程 cwd（官方 headless README：新 Session 记录进程 cwd /
    fs 提供方解析出的目录），因此本函数决定会话落在哪个工作区。
    先校验工作空间（fail-closed），再把 per-session 子目录钉在它下面。
    """
    ws, _fallback = resolve_workspace(workspace)
    _checked, why = validate_workspace_dir(ws)
    if why:
        raise ValueError("WORKSPACE_REJECTED:" + why)
    now = time.time() if now is None else float(now)
    tid = str(tid or uuid.uuid4().hex[:8])
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    base = os.path.join(ws, WS_SUBDIR)
    os.makedirs(base, exist_ok=True)
    path = os.path.join(base, stamp + "-" + tid)
    os.makedirs(path, exist_ok=True)
    path = os.path.realpath(path)
    ok, why_cwd = check_cwd(ws, path)
    if not ok:
        raise ValueError("CWD_REJECTED:" + why_cwd)
    return path


def check_cwd(workspace, path):
    """cwd 白名单：只接受 <workspace 真实路径>/dsh/<子目录>，越界一律拒。返回 (ok, reason)。"""
    try:
        ws = os.path.realpath(os.path.expanduser(str(workspace or "")))
        root = os.path.join(ws, WS_SUBDIR)
        p = os.path.realpath(os.path.expanduser(str(path or "")))
    except (OSError, ValueError):
        return False, "bad_path"
    if not ws or not p or p == root:
        return False, "not_task_dir"
    if p != root and not p.startswith(root + os.sep):
        return False, "outside_workspace"
    return True, ""


# ------------------------------------------------------------------ 单飞 / 联网授权

class SingleFlight:
    """同一会话同时只允许一个 DSH 任务在跑（不同会话互不影响）。"""

    def __init__(self):
        self._running = {}

    def begin(self, session, tid):
        key = str(session or "")
        prev = self._running.get(key)
        if prev:
            return False, prev
        self._running[key] = str(tid or "running")
        return True, self._running[key]

    def end(self, session):
        self._running.pop(str(session or ""), None)

    def running(self, session):
        return self._running.get(str(session or ""))


def is_consent(text):
    """明确同意词判定（机械化，不看语义）：短句整句命中或含多字同意词；含否定词一律不算。"""
    t = str(text or "").strip().lower()
    if not t:
        return False
    clean = re.sub(r"[\s，。！!？?~～、,.：:；;\-—…]+", "", t)
    if len(clean) > 40:
        return False
    if any(w in t for w in DENY_WORDS):
        return False
    if clean in CONSENT_BARE:
        return True
    return any(w in t for w in CONSENT_WORDS)


class NetGrant:
    """联网一次性授权状态机：请求 → 记录 pending；用户明确同意 → 记 consent；consume 用掉即失效。

    机械判据：consume 必须同时满足 ① 有 pending 且未超 TTL ② consent 时间晚于 pending 且未超 TTL。
    无关消息不会产生 consent，因此绝不会因为「用户说了句话」就放行。
    """

    def __init__(self, ttl=DEFAULT_NET_TTL):
        self.ttl = int(ttl or DEFAULT_NET_TTL)
        self._pending = {}
        self._consent = {}

    def request(self, session, now=None):
        key = str(session or "")
        self._pending.setdefault(key, time.time() if now is None else float(now))
        return self._pending[key]

    def note_message(self, session, text, now=None):
        """新用户消息入账：只有存在 pending 且出现明确同意词才记 consent。"""
        key = str(session or "")
        if key not in self._pending:
            return False
        if not is_consent(text):
            return False
        self._consent[key] = time.time() if now is None else float(now)
        return True

    def consume(self, session, now=None):
        """返回 (是否放行, 原因)；放行一次即清空 pending/consent。"""
        key = str(session or "")
        now = time.time() if now is None else float(now)
        pending = self._pending.get(key)
        if pending is None:
            return False, "no_pending"
        if now - pending > self.ttl:
            self._pending.pop(key, None)
            self._consent.pop(key, None)
            return False, "expired"
        consent = self._consent.get(key)
        if consent is None or consent < pending:
            return False, "no_consent"
        if now - consent > self.ttl:
            self._pending.pop(key, None)
            self._consent.pop(key, None)
            return False, "consent_expired"
        self._pending.pop(key, None)
        self._consent.pop(key, None)
        return True, "granted"

    def state(self, session, now=None):
        key = str(session or "")
        now = time.time() if now is None else float(now)
        if key not in self._pending:
            return "idle"
        if now - self._pending[key] > self.ttl:
            return "expired"
        return "consented" if key in self._consent else "pending"


# ---------------------------------------------------------------- 联网工具探测 / patch

def net_ids_from_base_patch(text):
    """从 dsh-base 的 cordis.patch.yml 里认出联网工具插件 id（按 KNOWN_NET_IDS 顺序）。"""
    found = []
    for pid in KNOWN_NET_IDS:
        if re.search(r"(?m)^\s*-?\s*id:\s*" + re.escape(pid) + r"\s*$", str(text or "")):
            found.append(pid)
    return found


def net_patch_text(ids):
    """生成 no-net patch：把探测到的联网工具插件逐个停用。"""
    lines = ["# 自动生成（r20 pc_dsh_task）：network=false 时停掉联网工具面",
             "# 依据 = 本机 DSH dsh-base 的 cordis.patch.yml（探测到的 id 见下）"]
    for pid in (ids or ()):
        lines += ["- id: " + str(pid), "  disabled: true"]
    return "\n".join(lines) + "\n"


def _asar_read(asar_path, inner_path):
    with open(asar_path, "rb") as f:
        head = f.read(16)
        if len(head) < 16:
            raise ValueError("asar 头不完整")
        size = struct.unpack("<I", head[12:16])[0]
        header = json.loads(f.read(size).decode("utf-8"))
        node = header
        for part in str(inner_path).split("/"):
            node = node["files"][part]
        f.seek(16 + size + int(node["offset"]))
        return f.read(int(node["size"])).decode("utf-8", "replace")


def _asar_from_cli(cli_path):
    p = os.path.realpath(str(cli_path or ""))
    # <Resources>/runtime/cli/bin/dsh -> <Resources>/app.asar
    resources = os.path.dirname(os.path.dirname(os.path.dirname(p)))
    cand = os.path.join(resources, "app.asar")
    return cand if os.path.isfile(cand) else ""


def probe_net_tools(cli_path=None):
    """探测 headless 组合里有没有联网类工具。返回 {ids, evidence, asar}。

    探测失败按「有联网工具」fail-closed（多带一个 patch 顶多白写一行，漏停才危险）。
    """
    try:
        asar = _asar_from_cli(cli_path or find_cli())
        if not asar:
            raise OSError("找不到 app.asar")
        ids = net_ids_from_base_patch(_asar_read(asar, BASE_PATCH_INNER))
        return {"ids": ids, "evidence": "base_patch" if ids else "base_patch_none", "asar": asar}
    except Exception as exc:  # noqa: BLE001 - 探测失败不能拦任务，按最保守假设
        return {"ids": list(KNOWN_NET_IDS), "evidence": "probe_failed:" + type(exc).__name__, "asar": ""}


# ------------------------------------------------------------------ 事件解析 / 判据

def parse_events(raw):
    """NDJSON 行流 -> 事件列表（坏行静默跳过，绝不能因解析崩掉）。"""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    events = []
    for line in str(raw or "").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if isinstance(ev, dict):
            events.append(ev)
    return events


def summarize(events, max_chars=1200):
    """按侦察报告的真实事件词表汇总：token 只累加 step_end.usage，final 取 text/reason/sessionId。

    与 pc_core.summarize 同口径（那里是重启后才生效的旧模块，两边都要有）。
    """
    final, reason, sid, texts, tokens, tools, steps = None, {}, None, [], 0, 0, 0
    for ev in events or ():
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


def judge(exit_code, reason, timed_out=False):
    """成功判据：exit code 0 且 final.reason.kind == completed，缺一即失败。"""
    if timed_out:
        return False, "TIMEOUT"
    kind = str((reason or {}).get("kind") or "")
    if kind != "completed":
        return False, "reason:" + (kind or "unknown")
    if exit_code != 0:
        return False, "exit:" + str(exit_code)
    return True, ""


def read_result(cwd):
    """读 <cwd>/.dsh-task/result.json；缺失/坏 JSON/非对象一律 None（调用方回退 final 文本）。"""
    path = os.path.join(str(cwd or ""), *RESULT_REL)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    out = {"summary": _clip(data.get("summary"), 1200),
           "facts": _clip_list(data.get("facts")),
           "artifacts": _clip_list(data.get("artifacts")),
           "next_steps": _clip_list(data.get("next_steps"))}
    if not any(out.values()):
        return None
    return out


def build_prompt(task, cwd, network):
    """任务书 + 结构化出口契约；network=False 时写死禁止联网。"""
    net_rule = ("4) 已获用户一次性授权，可以联网；若要做的事超出这次同意的范围，停下并写进 next_steps。"
                if network else
                "4) 禁止联网：不要调用 web_search / web_fetch 等联网工具，也不要下载或安装任何依赖；"
                "需要联网就停下，并在 next_steps 里写明要联网做什么、等用户同意。")
    return ("【任务】\n" + str(task or "").strip() + "\n\n"
            "【完成契约·必做】\n"
            "1) 结束前把结构化结果写到 " + os.path.join(str(cwd), *RESULT_REL) + "（UTF-8 JSON 对象）：\n"
            '   {"summary": "一句话结论", "facts": ["关键事实/数值"], '
            '"artifacts": ["产出文件的绝对路径"], "next_steps": ["没做完的事"]}\n'
            "2) 最后一条消息只回一句话结论（≤200 字），细节全部写进 result.json；"
            "没做完也要写，summary 写明卡在哪。\n"
            "3) 只改工作目录 " + str(cwd) + " 内的文件，不要动工作目录以外的任何东西。\n"
            + net_rule)


# ---------------------------------------------------------------- 凭据 / 审计

def build_env(api_key, base=None):
    """子进程 env：只在这里注入 key（headless 禁用 GUI 凭据库，实测不注入会 MISSING_CREDENTIAL）。"""
    env = dict(base if base is not None else os.environ)
    if api_key:
        env["DEEPSEEK_API_KEY"] = str(api_key)
    return env


def redact(text, *secrets):
    """把已知密钥从任何要落日志/返回的文本里抹掉。"""
    t = str(text or "")
    for s in secrets:
        s = str(s or "")
        if len(s) >= 8 and s in t:
            t = t.replace(s, "***")
    return t


def audit_row(**kw):
    """审计行：字段固定，任务摘要截断 200 字，绝不含 key。

    phase = started / finished（2026-11-23 r21 补）：起进程前先落 started，结束时必落 finished，
    失败路径也落 finished 并带 reason —— 上一轮实网调用后审计里一条 dsh 行都没有，就是因为
    审计写在了进程成功之后；进程失败/超时/异常时查不到任何记录。
    """
    return {"action": "dsh_task",
            "phase": str(kw.get("phase") or "finished"),
            "uid": str(kw.get("uid") or ""),
            "task": str(kw.get("task") or "")[:200],
            "session_id": str(kw.get("session_id") or ""),
            "seconds": round(float(kw.get("seconds") or 0.0), 1),
            "tokens": int(kw.get("tokens") or 0),
            "ptc": bool(kw.get("ptc")),
            "network": bool(kw.get("network")),
            "cwd": str(kw.get("cwd") or ""),
            "ok": bool(kw.get("ok")),
            "reason": str(kw.get("reason") or "")[:120]}


def _clip(value, limit):
    s = str(value or "").strip()
    return s[:limit]


def _clip_list(value, limit=20, item_chars=300):
    items = []
    for v in list(value or [])[:limit]:
        s = str(v or "").strip()
        if s:
            items.append(s[:item_chars])
    return items


# ---------------------------------------------------------------- 运行器

async def _spawn_default(argv, cwd, env):
    return await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, start_new_session=True,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)


async def run_events(argv, cwd, env, timeout_sec, *, spawn=None, killgroup=None, grace=5.0):
    """跑子进程并收流；超时按进程组 killpg 回收，绝不留僵尸。"""
    spawn = spawn or _spawn_default
    killgroup = killgroup or os.killpg
    proc = await spawn(list(argv), cwd, env)
    timed_out = False
    killed = False
    try:
        out, err = await asyncio.wait_for(proc.communicate(),
                                          timeout=max(1.0, float(timeout_sec or DEFAULT_TIMEOUT)))
    except asyncio.TimeoutError:
        timed_out = True
        try:
            killgroup(proc.pid, signal.SIGKILL)
            killed = True
        except (ProcessLookupError, PermissionError, OSError, AttributeError):
            pass
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=grace)
        except Exception:  # noqa: BLE001 - 杀完还收不到就算了，不能卡死主链
            out, err = b"", b""
    return {"stdout": out or b"", "stderr": err or b"", "timed_out": timed_out,
            "killed": killed, "returncode": getattr(proc, "returncode", None)}


def prepare(task, workspace, api_key, *, cli_path=None, ptc=True, network=False,
            full_access=True, agent_teams=True,
            session_id=None, timeout_sec=0, default_timeout=DEFAULT_TIMEOUT,
            max_timeout=MAX_TIMEOUT, probe=None, now=None, tid=None):
    """校验 + 建任务目录 + 拼 argv/prompt/env。返回 dict；失败时 ok=False 且 error 是稳定错误码。

    三项默认开关（2026-12-09 用户要求）：完全访问 full_access / PTC ptc / 子代理团队 agent_teams。
    """
    out = {"ok": False, "error": "", "cwd": "", "argv": [], "env": {}, "prompt": "",
           "timeout": 0, "ptc": bool(ptc), "network": bool(network), "network_block": "",
           "full_access": bool(full_access), "agent_teams": bool(agent_teams),
           "workspace": "", "workspace_fallback": False}
    task_text = str(task or "").strip()
    if not task_text:
        out["error"] = "EMPTY_TASK"
        return out
    if not str(api_key or "").strip():
        out["error"] = "NO_API_KEY"
        return out
    try:
        timeout = int(float(timeout_sec or default_timeout))
    except (TypeError, ValueError):
        timeout = int(default_timeout or DEFAULT_TIMEOUT)
    try:
        cap = int(max_timeout or MAX_TIMEOUT)
    except (TypeError, ValueError):
        cap = MAX_TIMEOUT
    out["timeout"] = max(MIN_TIMEOUT, min(max(1, cap), timeout))
    cli = cli_path or find_cli()
    if not cli:
        out["error"] = "NO_CLI"
        return out
    raw_ws = str(workspace or "").strip()
    if raw_ws and not os.path.isabs(os.path.expanduser(raw_ws)):
        # fail-closed：相对路径不猜、不按进程 cwd 解析（问题④）
        out["error"] = "WORKSPACE_NOT_ABSOLUTE"
        return out
    ws, ws_fallback = resolve_workspace(workspace)
    out["workspace"], out["workspace_fallback"] = ws, bool(ws_fallback)
    ws_checked, ws_why = validate_workspace_dir(ws)
    if ws_why:  # fail-closed：工作空间不合法就不建会话（问题④）
        out["error"] = ws_why
        return out
    out["workspace_real"] = ws_checked
    try:
        cwd = make_cwd(ws_checked, now=now, tid=tid)
    except (OSError, ValueError):
        out["error"] = "CWD_FAILED"
        return out
    ok_cwd, why_cwd = check_cwd(ws, cwd)
    if not ok_cwd:
        out["error"] = "CWD_REJECTED:" + why_cwd
        return out
    ptc_patch = patch_path(PTC_PATCH_NAME) if (ptc and os.path.isfile(patch_path(PTC_PATCH_NAME))) else None
    team_patch = patch_path(TEAM_PATCH_NAME) if (agent_teams
                                                 and os.path.isfile(patch_path(TEAM_PATCH_NAME))) else None
    nonet_patch = ""
    if network:
        out["network_block"] = "granted"
    else:
        info = (probe or probe_net_tools)() or {}
        ids = [i for i in (info.get("ids") or []) if i]
        if ids:
            nonet_patch = os.path.join(cwd, RESULT_DIR, NONET_PATCH_NAME)
            os.makedirs(os.path.dirname(nonet_patch), exist_ok=True)
            with open(nonet_patch, "w", encoding="utf-8") as f:
                f.write(net_patch_text(ids))
            out["network_block"] = "patched:" + ",".join(ids)
        else:
            out["network_block"] = "本通道无联网工具（" + str(info.get("evidence") or "probe") + "）"
    prompt = build_prompt(task_text, cwd, bool(network))
    out.update({"ok": True, "cwd": cwd, "prompt": prompt,
                "argv": build_argv(prompt, cli, session_id=session_id, ptc=bool(ptc),
                                   ptc_patch=ptc_patch, nonet_patch=nonet_patch,
                                   team_patch=team_patch, agent_teams=bool(agent_teams),
                                   full_access=bool(full_access),
                                   add_dirs=([] if full_access else [ws_checked])),
                "env": build_env(api_key)})
    return out


async def run(prep, *, spawn=None, killgroup=None, clock=time.time):
    """执行一次 prepared 任务并汇总；任何异常都收敛成结构化 payload（fail-open，绝不抛）。"""
    started = clock()
    secret = str((prep.get("env") or {}).get("DEEPSEEK_API_KEY") or "")
    payload = {"ok": False, "error": "", "summary": "", "structured": None, "facts": [],
               "artifacts": [], "next_steps": [], "session_id": "", "tokens": 0,
               "tool_calls": 0, "seconds": 0.0, "ptc": bool(prep.get("ptc")),
               "network": bool(prep.get("network")),
               "network_block": str(prep.get("network_block") or ""),
               "cwd": str(prep.get("cwd") or ""), "timed_out": False,
               "exit_code": None, "reason": {}, "stderr_tail": "",
               "timeout": int(prep.get("timeout") or 0)}
    try:
        got = await run_events(prep.get("argv") or [], prep.get("cwd") or "",
                               prep.get("env") or {},
                               float(prep.get("timeout") or DEFAULT_TIMEOUT),
                               spawn=spawn, killgroup=killgroup)
    except Exception as exc:  # noqa: BLE001 - 起进程失败也要回结构化错误
        payload["error"] = "SPAWN_FAILED:" + type(exc).__name__
        payload["seconds"] = round(clock() - started, 1)
        return payload
    try:
        events = parse_events(got.get("stdout") or b"")
        summary = summarize(events)
        structured = read_result(prep.get("cwd") or "")
        ok, why = judge(got.get("returncode"), summary.get("reason") or {}, got.get("timed_out"))
        payload.update({
            "ok": bool(ok), "error": "" if ok else why,
            "summary": summary.get("text") or "",
            "structured": structured,
            "facts": (structured or {}).get("facts") or [],
            "artifacts": (structured or {}).get("artifacts") or [],
            "next_steps": (structured or {}).get("next_steps") or [],
            "session_id": str(summary.get("session_id") or ""),
            "tokens": int(summary.get("tokens") or 0),
            "tool_calls": int(summary.get("tool_calls") or 0),
            "timed_out": bool(got.get("timed_out")),
            "exit_code": got.get("returncode"),
            "reason": summary.get("reason") or {},
            "stderr_tail": redact((got.get("stderr") or b"").decode("utf-8", "replace")[-600:], secret),
        })
    except Exception as exc:  # noqa: BLE001 - 解析阶段异常也要 fail-open
        payload["ok"] = False
        payload["error"] = "PARSE_FAILED:" + type(exc).__name__
    payload["seconds"] = round(clock() - started, 1)
    return payload


async def audited_flow(audit, *, uid, task, ptc, network, prep_factory, runner=None):
    """带审计的任务执行骨架：started 先落盘，finished 在 finally 里必落盘（失败/异常都带 reason）。

    audit：可 await 的审计写入器（main.py 传 self._audit，签名 **row）。
    prep_factory：无参可调用，返回 prepare(...) 的 dict（可能 ok=False）。
    runner：异步执行器，默认本模块 run（drill 里注入假执行器）。
    返回 (payload, prep_error)。prep_error 非 None = 没起进程，调用方直接回错误 JSON。
    设计约束（2026-11-23 r21）：审计必须在**任务开始时**就写 started，不能等进程成功；
    任何出口（prepare 失败 / 执行失败 / 抛异常）都必须留下 finished，且 reason 非空。
    """
    runner = runner or run
    base = dict(uid=str(uid or ""), task=str(task or ""), ptc=bool(ptc), network=bool(network))
    await audit(**audit_row(phase="started", seconds=0, tokens=0, cwd="", ok=False, **base))
    payload, err, prep = None, "", {}
    try:
        prep = prep_factory() or {}
        if not prep.get("ok"):
            err = str(prep.get("error") or "PREPARE_FAILED")
            return None, {"ok": False, "error": err,
                          "msg": ERROR_HINTS.get(err, "没能开始 DSH 子任务：" + err)}
        payload = await runner(prep)
        if not payload.get("ok"):
            err = str(payload.get("error") or "FAILED")
        return payload, None
    except Exception as exc:  # noqa: BLE001 - 审计不能掩盖原始异常（main 会兜成 fail-open）
        err = "EXCEPTION:" + type(exc).__name__
        raise
    finally:
        try:
            await audit(**audit_row(
                phase="finished", cwd=str((prep or {}).get("cwd") or ""),
                session_id=str((payload or {}).get("session_id") or ""),
                seconds=(payload or {}).get("seconds", 0),
                tokens=(payload or {}).get("tokens", 0),
                ok=bool((payload or {}).get("ok")), reason=err, **base))
        except Exception:  # noqa: BLE001 - 审计写失败绝不能把任务拖挂
            pass

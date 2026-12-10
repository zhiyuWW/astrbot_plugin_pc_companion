"""round18 批次1：常驻「操作态」叠加层 daemon / 门面后端（零第三方依赖）。

职责
    - 会话状态机：begin / renew / end / status；r73 起只由显式 end / 用户停词 / 插件终止收尾，
      不再按空闲或硬上限自动退出（那会让她在游玩中途被退出电脑操作）；
    - 与常驻 JXA helper（overlay_helper.js）通信：只写 state.json（原子 rename）+ 读 ack.json 心跳，
      不依赖 osascript 的 stdin（macOS JXA 没有可靠的行式 stdin，见规格 §3.0）；
    - helper 生命周期：按需 spawn、崩溃后自动重启一次、二次失败转降级（调用方回退一次性闪一下）；
    - 自愈/清理：Python 崩溃后 helper 按 state 的 t_ms 超时自隐、300s 自退；AstrBot 重启时
      cleanup_stale() 按 MARK 扫 ps 杀残留 osascript，并删 >300s 的旧状态文件；
    - 所有入口 fail-open：内部异常一律吞掉、返回 False，绝不阻塞 pc_* 工具。

协议（目录 /tmp/bl_overlay，权限 0700；BL_OVERLAY_DIR 可覆盖）
    state.json  {v,seq,mode:"off|active",t_ms,t_begin_ms,t_last_action_ms,idle_sec,max_sec,
                 opacity,theme,app,paused}
    ack.json    {seq,t_ms,t_visible,mode,wins,screens,helper_pid,alive_ms,cpu_pct,sharing}
    helper.pid  当前 helper 的 pid

配置（真源：pc_control 模块配置 ~/.astrbot/data/config/astrbot_plugin_pc_control_config.json）
    BL_OVERLAY=0/1 环境变量优先级最高（急救开关）；键见 _DEFAULTS（面板字段批次3落地，本批用默认值）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

from . import cfg as _cfg  # 单一配置访问器：只认点号键

VERSION = 1
MARK = "blov18_helper"            # overlay_helper.js 内的标记（ps 可 grep）
LEGACY_MARK = "blview_overlay_proc"   # viewport_overlay.py 一次性进程的旧标记（清残留用）
DEFAULT_MAX_SEC = 1800
DEFAULT_OPACITY = 0.9
DEFAULT_THEME = "deepseek"
ACK_STALE_MS = 2000
WRITE_DEBOUNCE_SEC = 0.05
HEARTBEAT_SEC = 5.0
TICK_SEC = 0.5
STALE_STATE_SEC = 300.0
RESTART_BACKOFF_SEC = (1.0, 2.0, 5.0, 15.0, 60.0)
# r71 加固：helper 侧看门狗 / 有界寿命（真机「操作结束后提示框残留」根因见 2026-12-09 报告）
HELPER_MAX_SEC = 600.0            # helper 有界寿命：连续 active 超该值自动淡出退出（写入 state.max_sec）
# r75：陈旧回合失效阈值（修「整轮结束后提示框仍滞留」：mode=active 时后续 pc_* 只 touch，
# 一旦宿主没走到 end()，状态机就永久停在 active）。三档都用时间，不依赖「谁的进程内存」。
ROUND_STALE_SEC = 300.0           # 回合内最后活动（t_last_action）距今 > 该值 ⇒ 死回合
ROUND_MAX_AGE_SEC = 3600.0        # 单回合绝对寿命上限（防御性；正常操作远短于 1h）
ROUND_DISK_STALE_SEC = 60.0       # state.json 写盘（t_ms/mtime）> 该值 ⇒ 写方已死，磁盘 active 作废
HELPER_REAP_AGE_SEC = 120.0       # spawn 前 reap：非 PPID=1 helper 的最小年龄阈值

_THIS = os.path.abspath(__file__)
_MODULE_DIR = os.path.dirname(_THIS)
HELPER_JS = os.path.join(_MODULE_DIR, "overlay_helper.js")
_DEFAULT_PC_CONFIG = os.path.join(
    os.path.expanduser("~"), ".astrbot", "data", "config",
    "astrbot_plugin_pc_companion_config.json")
_OFF_VALUES = ("0", "false", "off", "no", "none", "disable", "disabled")
_ON_VALUES = ("1", "true", "on", "yes", "enable", "enabled")

# ---------------------------------------------------------------- round19：状态 → 颜文字
# 状态只从 daemon 已有字段派生（mode / tool / kind / 同目标重复次数），不新造不可靠状态。
# 每个状态预留多枚颜文字（helper 端 2.6s 轮换）；新增状态 = 加一个键 + 加中文名 + 加派生分支。
STATUS_LABELS = {"idle": "空闲待命", "find": "寻找定位", "think": "思考决策", "click": "点击", "type": "输入文字", "wait": "等待画面变化", "read": "读取信息", "retry": "卡住重试", "done": "完成收尾", "scroll": "滚动", "drag": "拖拽", "key": "按键"}
STATUS_FACES = {"idle": ["(・_・)", "(´-ω-)", "(￣o￣) zzZ", "(・ω・)", "( ˘ω˘ )", "(－_－) zzZ"], "find": ["(・∀・)ノ", "(゜-゜)", "(・o・)", "(?_?)", "( ・◇・)?", "(・・;)ゞ"], "think": ["(¬_¬)", "(￣～￣)", "( ˘•ω•˘ )", "(｡•́︿•̀｡)", "(눈_눈)", "(；一_一)"], "click": ["(ﾉ≧∀≦)ﾉ", "(๑•̀ㅂ•́)و✧", "( •̀ ω •́ )✧", "(ゝ∀･)b", "(ﾉ*ﾟ▽ﾟ*)ﾉ", "ᕦ(ò_óˇ)ᕤ"], "type": ["(๑•̀ㅁ•́ฅ)", "(￣▽￣)ノ", "(｀・ω・´)", "( ˘ ³˘)", "(・ω・)φ", "(๑˙❥˙๑)"], "wait": ["(´･ω･)", "(￣^￣)ゞ", "(－ω－)", "( ・_・)ノ", "(´-ω-).｡oO", "(￢_￢)"], "read": ["(⌐■_■)", "(・_・)", "(￣ー￣)", "( ˘_˘ )", "(◉_◉)", "(๑˃̵ᴗ˂̵)و"], "retry": ["(；´Д｀)", "(>_<)", "(╯°□°）╯", "(；一_一)", "(｡•́︿•̀｡)", "(ಥ_ಥ)"], "done": ["(๑˃̵ᴗ˂̵)و", "(ﾉ◕ヮ◕)ﾉ*:･ﾟ✧", "ヽ(・∀・)ﾉ", "(•̀ᴗ•́)و ̑̑", "(◕‿◕✿)", "(๑•̀ㅂ•́)و✧"], "scroll": ["(ノ・∀・)ノ", "(☉_☉)", "(⇀‸↼‶)", "(~_~;)", "(ﾉ≧∇≦)ﾉ", "(・_・)"], "drag": ["(っ・ω・)っ", "(ﾉ´ヮ´)ﾉ", "( •̀ω•́ )", "(๑•̀ㅂ•́)و", "(っ˘ω˘ς)", "( ・∀・)"], "key": ["(ง •̀_•́)ง", "(´・ω・)", "(・ω<)☆", "(ง'̀-'́)ง", "(๑•̀ㅂ•́)و", "(⌨)"]}
# r32：后台长操作租约（bg_lease）新增四态；颜文字/情绪沿用同一张表，不另起一张。
STATUS_LABELS.update({"download": "下载中", "install": "安装中", "exec": "执行中", "waiting": "等待中"})
STATUS_FACES.update({
    "download": ["(ﾉ≧∀≦)ﾉ", "(๑•̀ㅂ•́)و✧", "(◕‿◕✿)", "(・∀・)ノ", "(ﾉ*ﾟ▽ﾟ*)ﾉ", "(•̀ᴗ•́)و ̑̑"],
    "install": ["(ง •̀_•́)ง", "( •̀ ω •́ )✧", "(๑•̀ㅂ•́)و", "ᕦ(ò_óˇ)ᕤ", "(ゝ∀･)b", "(ﾉ≧∀≦)ﾉ"],
    "exec": ["(๑•̀ㅂ•́)و✧", "ᕦ(ò_óˇ)ᕤ", "( •̀ ω •́ )✧", "(ﾉ≧∀≦)ﾉ", "(•̀ᴗ•́)و ̑̑", "(ง •̀_•́)ง"],
    "waiting": ["(´-ω-).｡oO", "(￣o￣) zzZ", "(・ω・)", "(´･ω･)", "(－ω－)", "(￢_￢)"],
})
# tool 名 → 状态（main.py 实际接入的 5 个操作类工具；其余工具名走 kind / 兜底）
TOOL_STATUS = {"pc_click": "click", "pc_type": "type", "pc_screen": "read", "pc_flow": "click", "pc_batch": "exec"}
# r32：bg_lease 的 tool 名形如 bg_download/bg_install/bg_exec/bg_waiting → 状态 key
BG_STAGE_STATUS = {"download": "download", "install": "install", "exec": "exec", "waiting": "waiting"}
BG_STAGE_EMOTION = {"download": "attempt", "install": "focus", "exec": "focus", "waiting": "bored"}
# kind → 状态（button/input/focus/region/step 是 main.py 现有的 5 种来源）
KIND_STATUS = {"button": "click", "input": "type", "focus": "read", "region": "read", "step": "click", "scroll": "scroll", "drag": "drag", "key": "key"}
# round19：状态 → (带目标提示文案, 无目标兜底文案)。颜文字与说明一一固定配对，不随机拼。
STATUS_TEXTS = {
    "idle": ("待命中，等下一步安排", "待命中，等下一步安排"),
    "find": ("正在找「{hint}」", "正在屏幕上找东西"),
    "think": ("正在想下一步怎么做", "正在想下一步怎么做"),
    "click": ("正在点「{hint}」", "正在点击目标"),
    "type": ("正在输入「{hint}」", "正在输入文字"),
    "wait": ("等「{hint}」响应，看画面变化", "等画面响应，看有没有变化"),
    "read": ("正在读「{hint}」", "正在读屏，看画面内容"),
    "retry": ("画面没变，换个办法再试", "画面没变，换个办法再试"),
    "done": ("收尾了，马上结束", "收尾了，马上结束"),
    "scroll": ("正在滚动页面", "正在滚动页面"),
    "drag": ("正在拖动目标", "正在拖动目标"),
    "key": ("正在按键", "正在按键"),
}
STATUS_TEXTS.update({
    "download": ("正在下载「{hint}」", "正在下载"),
    "install": ("正在安装「{hint}」", "正在安装"),
    "exec": ("正在执行「{hint}」", "正在执行"),
    "waiting": ("在等「{hint}」", "等一会儿，马上"),
})
_LABEL_NOISE = ("即将点击", "正在看", "输入中", "当前焦点", "注意")

def status_text(key, hint="", label="", app=""):
    """状态 key + 目标信息 → 一句中文说明（hint 来自调用点，label 是注意力类别/第N步）。"""
    try:
        k = key if key in STATUS_TEXTS else "think"
        h = str(hint or "").strip()[:24]
        lab = str(label or "").strip()
        if not h and lab and lab not in _LABEL_NOISE:
            h = lab[:24]
        m = re.match(r"^第(\d+)步", lab)
        if m:
            step = m.group(1)
            return ("正在执行流程第" + step + "步：「" + h + "」") if h else ("正在执行流程第" + step + "步")
        with_hint, plain = STATUS_TEXTS.get(k, STATUS_TEXTS["think"])
        return with_hint.format(hint=h) if h else plain
    except Exception:
        return "正在操作"

RETRY_REPEAT = 3          # 同一目标（tool+rect）连续重复 ≥3 次 ⇒ 卡住重试
IDLE_STATUS_SEC = 12.0    # 会话仍在但 12s 无动作 ⇒ 显示「空闲待命」

# ---------------- r28：状态 + 她的反应/情绪（胶囊与注意力框共用同一张表；helper 不内嵌）
EMOTION_LABELS = {"focus": "专注", "think": "思考", "hesitate": "犹豫", "attempt": "尝试",
                  "blocked": "受阻", "smooth": "顺利", "excited": "兴奋",
                  "frustrated": "挫败", "proud": "得意", "bored": "无聊",
                  "alert": "警惕", "tired": "疲惫"}
EMOTION_FACES = {
    "focus": ["(๑•̀ㅂ•́)و✧", "( •̀ ω •́ )✧"], "think": ["(｡•́︿•̀｡)", "(￣～￣)"],
    "hesitate": ["(・_・;)ゞ", "(￣^￣)ゞ"], "attempt": ["(ﾉ≧∀≦)ﾉ", "(๑•̀ㅁ•́ฅ)"],
    "blocked": ["(；´Д｀)", "(>_<)"], "smooth": ["(๑˃̵ᴗ˂̵)و", "(ﾉ◕ヮ◕)ﾉ*:･ﾟ✧"],
    "excited": ["(ﾉ◕ヮ◕)ﾉ*:･ﾟ✧", "ヽ(・∀・)ﾉ"], "frustrated": ["(╯°□°）╯", "(ಥ_ಥ)"],
    "proud": ["(￣▽￣)ノ", "(ゝ∀･)b"], "bored": ["(￣o￣) zzZ", "(・ω・)"],
    "alert": ["(¬_¬)", "(￢_￢)"], "tired": ["(－_－)", "( ˘ω˘ )"],
}
EMOTION_TEXTS = {
    "focus": "盯住了，就点这里", "think": "让我想想先动哪儿…", "hesitate": "这里有点拿不准",
    "attempt": "试试这一步", "blocked": "卡住了，换个办法", "smooth": "顺，继续",
    "excited": "找到了！", "frustrated": "又没成…再来", "proud": "这步漂亮",
    "bored": "等着呢，不急", "alert": "先看清楚再动", "tired": "快收工了…",
}

# ---------------------------------------------------------------- r58：动作结果 → 结果优先槽
# 契约（与 overlay_helper.js 侧约定，字段名/类型不可改；helper 侧由同事按同一契约读 stt.result）：
#   state.status.result = {"kind": "capture_lost|capture_got|move_fail|move_ok|tool_fail|stall|death|win",
#                          "face": "<颜文字>", "text": "<≤12 字第一人称说明>",
#                          "ts": <epoch 秒>, "hold_ms": 2500}
# 语义：ts+hold_ms 未过期时优先级最高 —— 情绪 key/颜文字/文案被 result 覆盖，状态 key 与状态
# 文字行保持不变；过期自动回落原 derive_emotion 路径（fail-open，绝不写半截 state）。
EMOTION_LABELS.update({"shock": "震惊", "hurt": "受伤", "panic": "慌"})
# r58：DESIGN 第4节七类里 shock/hurt/panic 补齐（每类 ≥3 枚真实字符；smooth/excited/proud 已存在）
EMOTION_FACES.update({
    "shock": ["(ﾟдﾟ)", "( ºΔº )", "(；ﾟДﾟ)", "(⊙_⊙)"],
    "hurt": ["(ಥ_ಥ)", "(｡•́︿•̀｡)", "(；´Д｀)", "(T_T)"],
    "panic": ["( ꒪Д꒪)", "(;´Д｀)", "(ﾟΩﾟ;)"],
})
EMOTION_TEXTS.update({"shock": "诶？！怎么这样", "hurt": "我的子没了…", "panic": "这局要糟…"})
RESULT_HOLD_MS = 2500          # 结果情绪保持时长（helper 按 ts+hold_ms 自行判过期）
RESULT_MIN_GAP_MS = 2000       # 同一 kind 2s 内不重复覆盖（频控，避免刷屏）
# kind → 情绪（一个 kind 可轮换 2 枚情绪，仍落在 7 类语义内）
RESULT_EMOTIONS = {
    "capture_lost": ("hurt", "shock"), "capture_got": ("proud", "excited"),
    "move_fail": ("frustrated", "hurt"), "move_ok": ("proud", "smooth"),
    "tool_fail": ("frustrated", "blocked"), "stall": ("bored", "hesitate"),
    "death": ("panic", "shock"), "win": ("excited", "proud"),
}
# kind → 结果颜文字候选（每类 ≥3 枚；真实字符、状态+情绪双语义，取自 DESIGN 第4节抽样）
RESULT_FACES = {
    "capture_lost": ["(ಥ_ಥ)", "( ºΔº )", "(｡•́︿•̀｡)", "(；´Д｀)"],
    "capture_got": ["(ﾉ≧∀≦)ﾉ", "ヽ(・∀・)ﾉ", "ᕦ(ò_óˇ)ᕤ", "(๑˃̵ᴗ˂̵)و"],
    "move_fail": ["(╯°□°）╯", "(>_<)", "(；一_一)", "(ಥ_ಥ)"],
    "move_ok": ["(ゝ∀･)b", "(￣▽￣)ノ", "(๑˃̵ᴗ˂̵)و", "(ﾉ◕ヮ◕)ﾉ*:･ﾟ✧"],
    "tool_fail": ["(；´Д｀)", "(；一_一)", "(>_<)"],
    "stall": ["(￣o￣) zzZ", "(・ω・)", "(￢_￢)", "(´-ω-).｡oO"],
    "death": ["( ꒪Д꒪)", "(;´Д｀)", "(ﾟΩﾟ;)"],
    "win": ["(ﾉ*ﾟ▽ﾟ*)ﾉ", "(≧▽≦)", "ヽ(・∀・)ﾉ"],
}
# kind → 第一人称结果说明（≤12 字；不写「正在操作」这类状态词，写她的当下反应）
RESULT_TEXTS = {
    "capture_lost": ["我的子被吃了…", "啊，被吃掉一个", "这步亏了…"],
    "capture_got": ["吃掉它一个！", "这步吃得漂亮", "哈，白赚一个"],
    "move_fail": ["这步没走成…", "点偏了，重来", "又不灵了…"],
    "move_ok": ["走成了，顺", "这步漂亮", "嗯，就该这样"],
    "tool_fail": ["没点动，换个招", "又卡住了…", "手又滑了…"],
    "stall": ["等得我有点困…", "还没动静，再等等", "在等它反应…"],
    "death": ["这局没了…", "死掉了，咳", "一下人就没了"],
    "win": ["赢啦！", "这局拿下了！", "哈，赢了"],
}
_RESULT_ROT = {}   # kind -> 轮换计数（同一 kind 每次换一枚颜文字/文案，避免每次一模一样）


def _result_pick(kind, ts=None):
    """r58：kind → result 槽 payload（颜文字/文案轮换；非法 kind 返回 None，绝不抛）。"""
    try:
        k = str(kind or "").strip().lower()
        if k not in RESULT_FACES:
            return None
        n = int(_RESULT_ROT.get(k) or 0)
        _RESULT_ROT[k] = n + 1
        faces = RESULT_FACES[k]
        texts = RESULT_TEXTS[k]
        now = float(ts) if ts is not None else time.time()
        return {"kind": k, "face": str(faces[n % len(faces)]),
                "text": str(texts[n % len(texts)])[:12],
                "ts": now, "hold_ms": int(RESULT_HOLD_MS)}
    except Exception:  # noqa: BLE001 - 结果槽组装失败按「没有结果」处理
        return None


def _result_fresh(result, now=None):
    """r58：result 是否仍在保持期（ts+hold_ms）；纯函数，任何脏数据返回 False。"""
    try:
        if not isinstance(result, dict) or not result.get("kind"):
            return False
        now_s = float(now) if now is not None else time.time()
        ts = float(result.get("ts") or 0.0)
        hold = float(result.get("hold_ms") or 0.0)
        if ts <= 0.0 or hold <= 0.0:
            return False
        return (now_s - ts) < (hold / 1000.0)
    except (TypeError, ValueError):
        return False


def _result_emotion(result, now=None):
    """r58：result 槽 → 情绪 key（未过期才生效）；没有/过期/脏数据返回空串。"""
    try:
        if not _result_fresh(result, now):
            return ""
        k = str(result.get("kind") or "").strip().lower()
        emos = RESULT_EMOTIONS.get(k) or ("",)
        faces = RESULT_FACES.get(k) or []
        face = str(result.get("face") or "")
        idx = faces.index(face) if face in faces else 0
        emo = emos[idx % len(emos)]
        return emo if emo in EMOTION_FACES else ""
    except Exception:  # noqa: BLE001
        return ""


def _accept_result(sess, kind, now=None, text=""):
    """r58：把 kind 存进会话结果槽（频控：同一 kind 2s 内不重复覆盖）。返回是否写入。"""
    try:
        if not isinstance(sess, dict):
            return False
        k = str(kind or "").strip().lower()
        if k not in RESULT_FACES:
            return False
        now_s = float(now) if now is not None else time.time()
        prev = sess.get("result")
        if (isinstance(prev, dict) and str(prev.get("kind") or "") == k
                and (now_s - float(prev.get("ts") or 0.0)) * 1000.0 < float(RESULT_MIN_GAP_MS)):
            return False
        rp = _result_pick(k, ts=now_s)
        if not rp:
            return False
        if text:
            rp["text"] = str(text)[:12]
        sess["result"] = rp
        return True
    except Exception:  # noqa: BLE001 - 频控/组装失败绝不影响状态写
        return False


def derive_emotion(mode="active", tool="", kind="", repeat=0, after_action=False,
                   idle_for=0.0, app_changed=False, session_age=0.0, result=None):
    """状态 + 她的反应/情绪：只用已有信号派生，纯函数。优先级见 r28 报告。

    r58：result（动作结果槽）优先级最高 —— 未过期时直接返回它的情绪；过期/缺失回落原逻辑。
    """
    try:
        re_ = _result_emotion(result)   # r58：结果优先（刚吃子/被吃/走成/失败先给反应）
        if re_:
            return re_
        m = str(mode or "").lower()
        if m in ("off", "ending", "done"):
            return "tired" if float(session_age or 0) >= 600.0 else "excited"
        try:
            rp = int(repeat or 0)
        except (TypeError, ValueError):
            rp = 0
        if rp >= 5:
            return "frustrated"
        if rp >= RETRY_REPEAT:
            return "blocked"
        if app_changed:
            return "alert"
        if float(idle_for or 0) >= IDLE_STATUS_SEC:
            return "tired" if float(session_age or 0) >= 600.0 else "bored"
        k = str(kind or "").strip().lower()
        if k == "step" and rp == 1 and after_action:
            return "proud"
        if k == "step":
            return "attempt"
        if after_action and rp <= 2:
            return "smooth"
        if rp == 2:
            return "hesitate"
        if k in ("focus", "input"):
            return "think"
        if k in ("button", "region"):
            return "focus"
        if str(tool or "").strip().lower() == "pc_flow":
            return "attempt"
        if str(tool or "").strip().lower() == "pc_screen":
            return "think"
        _t = str(tool or "").strip().lower()
        if _t.startswith("bg_") and _t[3:] in BG_STAGE_EMOTION:
            return BG_STAGE_EMOTION[_t[3:]]
    except (TypeError, ValueError):
        return "focus"
    return "focus" if str(mode or "").lower() in ("active",) else "bored"


def emotion_payload(key):
    """情绪 key → 颜文字(2 枚) + 第一人称反应文案（单真源）。"""
    k = key if key in EMOTION_FACES else "focus"
    fs = list(EMOTION_FACES[k])
    return {"key": k, "label": EMOTION_LABELS.get(k, ""), "face": fs[0], "faces": fs,
            "text": EMOTION_TEXTS.get(k, "")}


def derive_status(mode="active", tool="", kind="", repeat=0, after_action=False):
    """从已有字段派生状态 key（纯函数，drill 可测）。优先级：结束 > 重试 > kind > tool > 兜底。"""
    try:
        m = str(mode or "").lower()
        if m in ("off", "ending"):
            return "done"
        if int(repeat or 0) >= RETRY_REPEAT:
            return "retry"
        k = str(kind or "").strip().lower()
        if k in KIND_STATUS:
            return KIND_STATUS[k]
        t = str(tool or "").strip().lower()
        if t.startswith("bg_") and t[3:] in BG_STAGE_STATUS:
            return BG_STAGE_STATUS[t[3:]]
        if t == "pc_screen":
            return "wait" if after_action else "find"
        if t in TOOL_STATUS:
            return TOOL_STATUS[t]
    except (TypeError, ValueError):
        return "think"
    return "think"

def status_payload(key, seq=0, hint="", label="", app="", emotion_key=None, mode="active",
                   tool="", kind="", repeat=0, after_action=False, idle_for=0.0,
                   app_changed=False, session_age=0.0, result=None):
    """状态 key → state.json 的 status 对象（状态颜文字 + 情绪/反应，均为固定配对）。

    r58：result（动作结果槽）未过期时覆盖情绪与颜文字/文案 —— 状态 key、状态文字行保持原样；
    过期/缺失自动回落（status.result 给 null，helper 侧据此走原逻辑）。
    """
    k = key if key in STATUS_FACES else "think"
    fs = list(STATUS_FACES.get(k) or STATUS_FACES["think"])
    # 固定配对：每个状态只显示该状态的第一枚颜文字（faces 全表保留为预设库，便于以后扩充）
    face = fs[0] if fs else ""
    res = result if _result_fresh(result) else None   # r58：过期立刻回落，不留半截
    emo = str(emotion_key or "")
    if not emo and k in BG_STAGE_EMOTION:  # r32：四态固定配情绪（同一张情绪表）
        emo = BG_STAGE_EMOTION[k]
    if res and res.get("face"):  # r58：结果优先 —— 情绪 key 也被它盖掉
        emo = _result_emotion(res) or emo
    if emo not in EMOTION_FACES:
        emo = derive_emotion(mode=mode, tool=tool, kind=kind, repeat=repeat,
                             after_action=after_action, idle_for=idle_for,
                             app_changed=app_changed, session_age=session_age,
                             result=res)
    ep = emotion_payload(emo)
    if res and res.get("face"):  # r58：结果颜文字/文案覆盖情绪行（状态文字行不换）
        _rf = str(res.get("face"))[:24]
        face = _rf
        ep.update({"face": _rf, "faces": [_rf], "text": str(res.get("text") or "")[:12]})
    return {"key": k, "label": STATUS_LABELS.get(k, ""), "face": face, "faces": fs,
            "text": status_text(k, hint=hint, label=label, app=app),
            "hint": str(hint or "")[:24], "emotion": ep,
            "result": (dict(res) if res else None)}   # r58：结果优先槽（helper 读此字段）

_KEYS = {
    "overlay.enabled": True,
    "overlay.session": True,
    "overlay.opacity": DEFAULT_OPACITY,
    "overlay.theme": DEFAULT_THEME,
}

_LOCK = threading.RLock()
_DAEMON_PROC = None
_DAEMON_PID = 0
_DAEMON_RESTARTS = 0
_DEGRADED = False
_SESSION = None
_SEQ = 0
_LAST_WRITE = 0.0
# r74：回合级生命周期记账（一个用户回合内只开窗一次；后续调用只 touch）
_ROUND = {"id": 0, "opened_at": 0.0, "pc_calls": 0, "tools": []}
_BEGIN_EVENTS = []   # 单测证据：真实开窗（_SESSION 从 None → 会话）次数，只在 begin 新开会话时 +1
_LAST_TOUCH = 0.0
_LAST_ACK_OK = 0.0
_LAST_RENEW_LOG = 0.0
_TICKER = None
_LAST_RESTART_TRY = 0.0
_WRITER_ID = "%d-%.6f" % (os.getpid(), time.time())   # state.json 的 _w：本模块实例标识

# r35：单实例登记 —— 包内相对导入与顶层 import 必须命中同一个模块对象。
# 两个实例各持 _SESSION/helper 且同写 state.json，会互相覆盖会话（r33 缺口3 根因）。
try:
    import sys as _sys  # noqa: PLC0415
    _self_mod = _sys.modules.get(__name__)
    if _self_mod is not None and __name__ != "overlay_daemon":
        if "overlay_daemon" not in _sys.modules:
            _sys.modules["overlay_daemon"] = _self_mod
        # 顶层实例已存在则保留它（viewport_overlay 真源）。
except Exception:  # noqa: BLE001
    pass


# ------------------------------------------------------------------ 基础工具
def _state_dir():
    env = str(os.environ.get("BL_OVERLAY_DIR", "")).strip()
    if env:
        return os.path.expanduser(env)
    return os.path.join(tempfile.gettempdir(), "bl_overlay")


def _state_path():
    return os.path.join(_state_dir(), "state.json")


def _ack_path():
    return os.path.join(_state_dir(), "ack.json")


def _pid_path():
    return os.path.join(_state_dir(), "helper.pid")


def _ensure_dir():
    try:
        path = _state_dir()
        os.makedirs(path, mode=0o700, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        return os.path.isdir(path) and os.access(path, os.W_OK)
    except Exception:
        return False


def _atomic_write_text(path, text):
    tmp = path + ".tmp." + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _atomic_write_json(path, obj):
    _atomic_write_text(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _log(msg, *args):
    """日志：优先 AstrBot logger（进 backend.log），drill/独立进程回退 stdlib。"""
    try:
        text = msg % args if args else msg
    except Exception:
        text = str(msg)
    try:
        import logging
        logging.getLogger("astrbot_plugin_pc_companion.overlay").info(text)
    except Exception:
        pass


def _osascript():
    forced = str(os.environ.get("BL_OVERLAY_OSASCRIPT", "")).strip()
    if forced:
        return forced if (os.path.isfile(forced) and os.access(forced, os.X_OK)) else ""
    for cand in ("/usr/bin/osascript",):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("osascript") or ""


# ------------------------------------------------------------------ 配置
def config():
    """合并配置：pc_control 配置文件的 6 个键 + BL_OVERLAY 急救开关。永远返回完整 dict。"""
    raw = {}
    try:
        path = str(os.environ.get("BL_OVERLAY_CONFIG", "")).strip() or _DEFAULT_PC_CONFIG
        with open(os.path.expanduser(path), encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            raw = data
    except Exception:
        raw = {}
    settings = _cfg.Config(raw)
    out = {}
    for key, default in _KEYS.items():
        val = settings.get(key, default)  # 只认点号键
        try:
            if val is default:  # 配置里没有该键（settings.get 原样返回默认）→ 不做类型收敛
                pass
            elif isinstance(default, bool):
                val = bool(val) if isinstance(val, bool) else \
                    (str(val).strip().lower() in ("1", "true", "on", "yes"))
            elif isinstance(default, int):
                val = int(float(val))
            elif isinstance(default, float):
                val = float(val)
            else:
                val = str(val) if val is not None else default
        except (TypeError, ValueError):
            val = default
        out[key] = val
    low = str(os.environ.get("BL_OVERLAY", "")).strip().lower()
    if low in _OFF_VALUES:
        out["overlay.enabled"] = False
    elif low in _ON_VALUES:
        out["overlay.enabled"] = True
    out["overlay.opacity"] = max(0.2, min(1.0, float(out["overlay.opacity"])))
    if out["overlay.theme"] not in ("deepseek", "cyan", "amber", "mono"):
        out["overlay.theme"] = DEFAULT_THEME
    return out


def enabled():
    """总开关（fail-open：配置读不到时默认开）。"""
    try:
        return bool(config()["overlay.enabled"])
    except Exception:
        return True


def session_enabled():
    try:
        cfg = config()
        return bool(cfg["overlay.enabled"] and cfg["overlay.session"])
    except Exception:
        return True


# ------------------------------------------------------------------ 纯函数（drill 注入假 clock）

def normalize_rect(rect):
    """注意力 rect → [x,y,w,h]；非法/太小/全屏一律 None（不猜中心、不整屏闪）。"""
    try:
        if rect is None:
            return None
        vals = list(rect)
        if len(vals) != 4:
            return None
        x, y, w, h = [int(round(float(v))) for v in vals]
        if w < 8 or h < 8 or w > 20000 or h > 20000:
            return None
        return [x, y, w, h]
    except (TypeError, ValueError):
        return None


def _write_state(mode, sess=None, reason=""):
    global _SEQ, _LAST_WRITE
    now = time.time()
    cfg = config()
    _SEQ += 1
    payload = {
        "v": VERSION,
        "seq": _SEQ,
        "mode": "active" if mode == "active" else "off",
        "t_ms": int(now * 1000.0),
        "t_begin_ms": int((float(sess["t_begin"]) if sess else now) * 1000.0),
        "t_last_action_ms": int((float(sess["t_last_action"]) if sess else now) * 1000.0),
        "idle_sec": 0,   # r73：空闲自动收尾已删除，保留字段仅供 helper 兼容
        "max_sec": int(HELPER_MAX_SEC),  # r71：有界寿命（0=永不过期是残留根因；helper 到点自行淡出退出）
        "opacity": round(float(cfg["overlay.opacity"]), 3),
        "theme": str(cfg["overlay.theme"]),
        "app": str((sess or {}).get("app", ""))[:32],
        "status": status_payload(
            ("done" if mode != "active" else None)
            or ((sess or {}).get("status") or {}).get("key")
            or ("think" if mode == "active" else "done"),
            _SEQ,
            hint=str((sess or {}).get("hint") or ""),
            label=str((sess or {}).get("label") or ""),
            app=str((sess or {}).get("app") or ""),
            emotion_key=((sess or {}).get("status") or {}).get("emotion"),
            mode=("off" if mode != "active" else "active"),
            tool=str((sess or {}).get("tool") or ""),
            kind=str((sess or {}).get("last_kind") or ""),
            repeat=int((sess or {}).get("repeat_n") or 0),
            after_action=bool((sess or {}).get("after_action")),
            idle_for=max(0.0, now - float((sess or {}).get("t_last_action") or now)),
            app_changed=bool((sess or {}).get("app_changed")),
            session_age=max(0.0, now - float((sess or {}).get("t_begin") or now)),
            result=(sess or {}).get("result")),  # r58：结果优先槽（过期由 status_payload 回落）
        "paused": False,
        "reason": str(reason)[:64],
    }
    payload["_w"] = _WRITER_ID
    try:
        _atomic_write_json(_state_path(), payload)
        _LAST_WRITE = now
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ helper 进程
def _ps_stat(pid):
    try:
        out = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=1.2)
        return (out.stdout or "").strip()
    except Exception:
        return ""


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except Exception:
        return False
    stat = _ps_stat(pid)
    return bool(stat) and not stat.startswith("Z")


def _daemon_pid():
    global _DAEMON_PID
    try:
        if _DAEMON_PROC is not None and _DAEMON_PROC.poll() is None:
            _DAEMON_PID = int(_DAEMON_PROC.pid)
            return _DAEMON_PID
    except Exception:
        pass
    try:
        with open(_pid_path(), encoding="utf-8") as f:
            pid = int(f.read().strip())
        if _pid_alive(pid):
            _DAEMON_PID = pid
            return pid
    except Exception:
        pass
    return 0


def _kill_pid(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 15)
    except Exception:
        return False
    deadline = time.time() + 0.5
    while time.time() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    try:
        os.kill(pid, 9)
    except Exception:
        pass
    return True


def _spawn_daemon():
    global _DAEMON_PROC, _DAEMON_PID
    if not _ensure_dir():
        return False
    exe = _osascript()
    if not exe:
        return False
    try:
        with open(HELPER_JS, encoding="utf-8") as f:
            script = f.read()
    except Exception:
        return False
    # r75：spawn 之前先 reap 上一轮残留 helper（尤其 PPID=1 孤儿），绝不让两套窗口叠画。
    try:
        _reap = reap_stale_helpers("spawn")
        if _reap.get("killed"):
            _log("spawn reap killed=%s", _reap["killed"])
    except Exception:  # noqa: BLE001 - reap 失败绝不影响 spawn
        pass
    env = dict(os.environ)
    env["BL_OVERLAY_DIR"] = _state_dir()
    share = str(os.environ.get("BL_OVERLAY_SHARE", "")).strip()
    if share:
        env["BL_OVERLAY_SHARE"] = share
    try:
        _atomic_write_json(_ack_path(), {"v": 1, "t_ms": 0, "helper_pid": 0})
    except Exception:
        pass
    try:
        proc = subprocess.Popen(
            [exe, "-l", "JavaScript", "-e", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True, env=env,
        )
    except Exception:
        return False
    _DAEMON_PROC = proc
    _DAEMON_PID = int(proc.pid)
    try:
        _atomic_write_text(_pid_path(), str(proc.pid))
    except Exception:
        pass
    return True


def _ensure_daemon():
    pid = _daemon_pid()
    if pid:
        return True
    try:
        os.unlink(_pid_path())
    except Exception:
        pass
    return _spawn_daemon()


def _read_ack():
    return _read_json(_ack_path())


def daemon_alive():
    """ack 心跳 <2s 且 helper pid 还活着。"""
    ack = _read_ack()
    if not ack:
        return False
    try:
        age = time.time() * 1000.0 - float(ack.get("t_ms") or 0)
        return 0 <= age <= ACK_STALE_MS and _pid_alive(ack.get("helper_pid") or 0)
    except Exception:
        return False


def visible_latency_ms():
    """begin → 首次可见的真实耗时（读 ack.t_visible；拿不到返回 None）。"""
    with _LOCK:
        sess = _SESSION
    if not sess:
        return None
    ack = _read_ack() or {}
    try:
        tv = int(ack.get("t_visible") or 0)
        if tv <= 0:
            return None
        return max(0, int(tv - float(sess["t_begin"]) * 1000.0))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ 会话 API
def _start_ticker():
    global _TICKER
    if _TICKER is not None and _TICKER.is_alive():
        return
    _TICKER = threading.Thread(target=_ticker_loop, name="bl-overlay18", daemon=True)
    try:
        _TICKER.start()
    except Exception:
        _TICKER = None


STATE_FRESH_MS = 12000.0   # 心跳 5s，留 2 个周期余量；daemon 活着才会持续刷新


def state_active_fresh(idle_sec=None, fresh_ms=STATE_FRESH_MS):
    """单真源判定（round19c）：读 daemon 自己写的 state.json，不依赖进程内 _SESSION。

    用于模块双实例/热重载残留（_SESSION 在另一个模块对象里）时仍能判定会话活跃。
    条件：mode=active + 写盘新鲜（<=fresh_ms，心跳 5s）+ 距最后动作 < idle（默认 90s）。
    只读、不写盘、不持锁；异常一律 False。
    """
    try:
        st = _read_json(_state_path())
        if not isinstance(st, dict) or str(st.get("mode") or "") != "active":
            return False
        now_ms = time.time() * 1000.0
        age_ms = now_ms - float(st.get("t_ms") or 0.0)
        if age_ms < -5000.0 or age_ms > float(fresh_ms):
            return False
        last = float(st.get("t_last_action_ms") or 0.0)
        if last > 0 and (now_ms - last) >= float(idle_sec or 90.0) * 1000.0:
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


def active_for_hint(idle_sec=None):
    """给注入用的无锁活跃判定（round19b/c）：不持 _LOCK、不等写盘，读脏也只返回 bool。

    条件：有会话 + helper 心跳新鲜 + 距最后动作 < idle（默认 90s，与自动收尾同量级）。
    进程内会话不可用（模块双实例/热重载残留）时退回 state.json 单真源判定。
    异常一律 False；绝不改状态、不写盘。
    """
    try:
        sess = _SESSION
        if sess and daemon_alive():
            now = time.time()
            last = float(sess.get("t_last_action") or 0.0)
            if (now - last) < float(idle_sec or 90.0):
                return True
        return state_active_fresh(idle_sec=idle_sec)
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------ r70：用户叫停持久门（不再复活）
# 口径：内存态 + 时间戳；AstrBot 进程重启即丢（重启后不会自己复活覆盖层，可接受）。
# 门开启期间 begin 拒绝、renew 不复活；bg 宽限窗由 bg_lease 侧同步清零；任何用户新消息或 TTL 兜底解除。
# end 闩：显式 end 后同一会话的 renew 不得 2ms 内重建窗口，只有新的 begin 才能重开（5s TTL 防呆）。
_STOP_GATE = {}           # {"ts","ttl","reason","word","umo"}
_STOP_TTL_SEC = 1800.0    # 兜底：最多封锁 30 分钟（有用户新消息立刻解，绝不永久封锁）
_ENDED_LATCH = {"on": False, "reason": "", "ts": 0.0, "logged": False}
_ENDED_TTL_SEC = 5.0


def stop_gate_active(now=None):
    """r70：叫停门是否开启（纯读；TTL 到点自动解除）。"""
    try:
        with _LOCK:
            if not _STOP_GATE:
                return False
            _now = float(now if now is not None else time.time())
            if _now - float(_STOP_GATE.get("ts") or 0.0) >= float(_STOP_GATE.get("ttl") or _STOP_TTL_SEC):
                _STOP_GATE.clear()
                _log("stop-gate expired reason=ttl")
                return False
            return True
    except Exception:  # noqa: BLE001
        return False


def stop_gate_set(reason="user-stop", umo="", word="", now=None):
    """r70：叫停成功 → 记持久门（此后 begin 被拒 / renew 不复活）。"""
    try:
        with _LOCK:
            _STOP_GATE.update({"ts": float(now if now is not None else time.time()),
                               "ttl": float(_STOP_TTL_SEC),
                               "reason": str(reason or "user-stop")[:64],
                               "word": str(word or "")[:32], "umo": str(umo or "")[:120]})
        _log("stop-gate set reason=%s word=%s umo=%s ttl=%ss", reason or "-",
             word or "-", str(umo or "")[:30], int(_STOP_TTL_SEC))
        return True
    except Exception:  # noqa: BLE001
        return False


def stop_gate_clear(reason="", umo=""):
    """r70：用户下一条非叫停消息 → 解除门（正常聊天/新指令/「继续玩」都走这里）。"""
    try:
        with _LOCK:
            if not _STOP_GATE:
                return False
            gu = str(_STOP_GATE.get("umo") or "")
            if umo and gu and gu != str(umo):
                return False
            old = dict(_STOP_GATE)
            _STOP_GATE.clear()
        _log("stop-gate cleared reason=%s set_reason=%s word=%s umo=%s",
             reason or "-", old.get("reason") or "-", old.get("word") or "-",
             str(umo or "")[:30])
        return True
    except Exception:  # noqa: BLE001
        return False


def begin(reason=""):
    """开始操作态会话（首个操作类工具调用）。fail-open，永不抛。"""
    global _SESSION, _LAST_ACK_OK
    try:
        if not enabled():
            return False
        sess_on = session_enabled()
        if not sess_on:
            return False
        if stop_gate_active():
            _log("begin blocked reason=user-stop")
            return False
        if not _ensure_dir():
            return False
        with _LOCK:
            now = time.time()
            if _SESSION is None:
                _ENDED_LATCH.update({"on": False, "reason": "", "ts": 0.0, "logged": False})
                _SESSION = {"t_begin": now, "t_last_action": now, "app": "",
                            "reason": str(reason)[:64], "tool": "",
                            "status": {"key": "think"}, "prev_status_key": "think",
                            "last_kind": "", "last_action_ts": 0.0, "hint": "",
                            "last_sig": None, "repeat_n": 0, "result": None,
                            "window": "", "window_id": "", "window_bounds": None,
                            "front_app_match": "", "ack_sig": None, "ack_geo": None,
                            "drop_n": 0}
                _start_ticker()
                spawned = _ensure_daemon()
                _LAST_ACK_OK = now
                _write_state("active", _SESSION, reason or "begin")
                _ROUND.update({"id": int(_ROUND.get("id") or 0) + 1,
                               "opened_at": now, "pc_calls": 0, "tools": []})
                _BEGIN_EVENTS.append({"reason": str(reason or "")[:64], "t": now})
                _log("begin reason=%s helper_pid=%s spawned=%s",
                     reason or "-", _daemon_pid(), bool(spawned))
            else:
                # r74：会话已存在 ⇒ 只就地更新状态/续期，绝不重新 _ensure_daemon / 不动窗口。
                _SESSION["t_last_action"] = now
                _apply_action_status(_SESSION, str(reason or ""), now)
                _write_state("active", _SESSION, reason or "begin-renew")
            return True
    except Exception:
        return False


def _apply_action_status(sess, action, now):
    """r74：把动作名就地映射成状态 key + 配套情绪/颜文字（不新建会话、不重建窗口）。"""
    act = str(action or "").strip()
    if not sess or not act.startswith("pc_"):
        return
    sess["tool"] = act[:32]
    kind = str(sess.get("last_kind") or "")
    repeat = int(sess.get("repeat_n") or 0)
    st = derive_status(mode="active", tool=act, kind=kind, repeat=repeat,
                       after_action=bool(sess.get("after_action")))
    emo = derive_emotion(mode="active", tool=act, kind=kind, repeat=repeat,
                         idle_for=0.0,
                         session_age=max(0.0, now - float(sess.get("t_begin") or now)))
    sess["status"] = {"key": st, "emotion": emo}
    sess["prev_status_key"] = st


def _round_dead(now=None, sess=None):
    """r75：回合是否已死（失效判据）。只看时间，不看别的进程内存态。

    死回合 = 最后活动（t_last_action，缺省回退 t_begin）距今 > ROUND_STALE_SEC，
    或会话总寿命 > ROUND_MAX_AGE_SEC。陈旧 active 因此不会永久阻塞新的 begin/end。
    """
    try:
        s = sess if isinstance(sess, dict) else _SESSION
        if not isinstance(s, dict):
            return False
        now = time.time() if now is None else float(now)
        t_begin = float(s.get("t_begin") or 0.0)
        t_last = float(s.get("t_last_action") or 0.0) or t_begin
        if not t_last:
            return False
        return (now - t_last) > ROUND_STALE_SEC or (now - t_begin) > ROUND_MAX_AGE_SEC
    except Exception:  # noqa: BLE001 - 判死失败一律按「没死」处理（fail-open）
        return False


def round_active():
    """r75：本轮操作态会话是否仍活着（不 spawn；死回合会就地 end 并返回 False）。

    与 r74 的区别：不再只看进程内 _SESSION 是否为 None ——
      1) _SESSION 存在但已死（最后活动/总寿命超阈值）→ end("round-stale") 解除永久 active，
         返回 False，让 port 走 begin() 重开新回合；
      2) _SESSION 不存在（热重载/模块双实例/上一进程残留）→ 读 state.json 单真源：
         写盘陈旧（>ROUND_DISK_STALE_SEC）⇒ 视为死回合，写 mode=off 清场；仍然新鲜 ⇒ 收养
         （begin 复用同一 helper，不重建窗口）。
    异常一律 False（调用方会退回 begin，行为与旧版一致）。
    """
    try:
        with _LOCK:
            sess = _SESSION
        now = time.time()
        if isinstance(sess, dict):
            if _round_dead(now, sess):
                _log("round-stale end age_last=%.0fs age_total=%.0fs",
                     now - float(sess.get("t_last_action") or sess.get("t_begin") or now),
                     now - float(sess.get("t_begin") or now))
                end("round-stale")
                return False
            return True
        st = _read_json(_state_path())
        if not isinstance(st, dict) or str(st.get("mode") or "") != "active":
            return False
        # 本进程自己写过 active 但内存里没有会话 ⇒ 本实例这一轮已经结束（旧契约：False，让调用方
        # 走 begin 开新回合）。双实例共享同一 state.json 时也按此处理，避免同进程内重复收养。
        try:
            wpid = int(str(st.get("_w") or "").split("-", 1)[0])
        except (TypeError, ValueError):
            wpid = 0
        if wpid == os.getpid():
            return False
        age = now - float(st.get("t_ms") or 0.0) / 1000.0
        if age > ROUND_DISK_STALE_SEC:
            _log("round-stale disk age=%.0fs（写方已死，置 off）", age)
            try:
                _write_state("off", None, "stale-active")
            except Exception:  # noqa: BLE001
                pass
            return False
        return bool(begin("adopt"))
    except Exception:  # noqa: BLE001
        return False


def round_snapshot():
    """诊断/单测：本轮记账快照（开窗次数、pc_* 次数、动作序列）。"""
    try:
        with _LOCK:
            return {"active": _SESSION is not None,
                    "round": dict(_ROUND),
                    "begin_events": len(_BEGIN_EVENTS),
                    "status": ((_SESSION or {}).get("status") or {}).get("key")}
    except Exception:  # noqa: BLE001
        return {"active": False, "round": {}, "begin_events": 0, "status": ""}


def touch(action=""):
    """r74：本轮内后续 pc_* 调用 —— 就地更新状态/续期 + 落盘，绝不开窗、绝不重建。

    与 begin 的唯一区别：_SESSION 不存在时直接返回 False（不 spawn helper、不写 active 新开）。
    连续 N 次操作只有第一次（begin）会开窗；其余全部走本函数。
    """
    global _LAST_TOUCH
    try:
        act = str(action or "")[:32]
        with _LOCK:
            sess = _SESSION
            if not isinstance(sess, dict):
                return False
            now = time.time()
            sess["t_last_action"] = now
            _apply_action_status(sess, act, now)
            _ROUND["pc_calls"] = int(_ROUND.get("pc_calls") or 0) + 1
            try:
                _ROUND.setdefault("tools", []).append(act)
            except Exception:  # noqa: BLE001
                pass
            _LAST_TOUCH = now
            # 只需落盘；helper 收到同一 mode=active + 新 status 只会就地重绘，不会 destroy。
            _write_state("active", sess, "touch:" + act)
            return True
    except Exception:  # noqa: BLE001
        return False


def renew(app="", kind="", label="", tool="", reason="", hint="", result="",
          front_app_match="", window_title="", window_id="", window_bounds=None):
    """续期操作态会话（首次自动 begin）。fail-open，永不抛。"""
    global _LAST_RENEW_LOG, _LAST_ACK_OK
    try:
        if not enabled():
            if _SESSION is not None:
                end("disabled")
            return False
        if not session_enabled():
            if _SESSION is not None:
                end("disabled")
            return False
        now = time.time()
        with _LOCK:
            if _SESSION is None:
                if stop_gate_active():
                    _log("renew skip reason=user-stop")
                    return False
                if _ENDED_LATCH.get("on"):
                    if now - float(_ENDED_LATCH.get("ts") or 0.0) < float(_ENDED_TTL_SEC):
                        if not _ENDED_LATCH.get("logged"):
                            _ENDED_LATCH["logged"] = True
                            _log("renew skip reason=ended end_reason=%s",
                                 _ENDED_LATCH.get("reason") or "-")
                        return False
                    _ENDED_LATCH.update({"on": False, "reason": "", "ts": 0.0, "logged": False})
                if not begin(reason or "renew-auto"):
                    return False
                _LAST_ACK_OK = now
            sess = _SESSION
            sess["t_last_action"] = now
            # 窗口身份/几何上下文（main.py 有则传、无则跳过；都是 fail-open 的可选信息）
            if window_title:
                sess["window"] = str(window_title)[:80]
            if window_id:
                sess["window_id"] = str(window_id)[:48]
            if window_bounds is not None:
                _wb60 = normalize_rect(window_bounds)
                if _wb60 is not None:
                    sess["window_bounds"] = _wb60
            if front_app_match:
                sess["front_app_match"] = str(front_app_match)[:16]
            app_changed = bool(app and sess.get("app") and str(app) != str(sess.get("app")))
            if tool:
                sess["tool"] = str(tool)[:32]
            cur_tool = str(sess.get("tool") or "")
            if cur_tool in ("pc_click", "pc_type"):
                sess["last_action_ts"] = now
            if kind:
                sess["last_kind"] = str(kind)[:12]
            sess["hint"] = str(hint or "")[:32]
            if label:
                sess["label"] = str(label)[:24]
            if app:
                sess["app"] = str(app)[:32]
            sess["app_changed"] = app_changed
            # r58：动作结果进「结果优先槽」（频控同 kind 2s；过期的旧结果清掉，回落到派生情绪）
            _wrote_result = bool(result) and _accept_result(sess, result, now=now)
            if isinstance(sess.get("result"), dict) and not _result_fresh(sess["result"], now):
                sess["result"] = None
            sig = (cur_tool,)
            if cur_tool.startswith("bg_"):
                # r32：后台租约是周期性续期，不是「同一目标重复动作」，永不判「卡住重试」
                sess["repeat_n"] = 1
                sess["last_sig"] = sig
            elif sig == sess.get("last_sig"):
                sess["repeat_n"] = int(sess.get("repeat_n") or 0) + 1
            else:
                sess["repeat_n"] = 1
                sess["last_sig"] = sig
            after_action = (cur_tool == "pc_screen"
                            and 0.0 < (now - float(sess.get("last_action_ts") or 0.0)) <= 15.0)
            sess["after_action"] = after_action
            st_key = derive_status(mode="active", tool=cur_tool, kind=str(kind or ""),
                                   repeat=int(sess.get("repeat_n") or 0),
                                   after_action=after_action)
            emo = derive_emotion(mode="active", tool=cur_tool, kind=str(kind or ""),
                                 repeat=int(sess.get("repeat_n") or 0),
                                 after_action=after_action,
                                 idle_for=max(0.0, now - float(sess.get("t_last_action") or now)),
                                 app_changed=app_changed,
                                 session_age=max(0.0, now - float(sess.get("t_begin") or now)))
            key_changed = (st_key != sess.get("prev_status_key"))
            sess["status"] = {"key": st_key, "emotion": emo}
            sess["prev_status_key"] = st_key
            dirty = (bool(app) or bool(tool) or bool(kind) or bool(label)
                     or key_changed or _wrote_result)
            if dirty or (now - _LAST_WRITE) >= WRITE_DEBOUNCE_SEC:
                _write_state("active", sess, reason or "renew")
            if now - _LAST_RENEW_LOG >= 1.5:
                _LAST_RENEW_LOG = now
                _log("renew tool=%s app=%s seq=%s",
                     sess.get("tool") or "-", sess.get("app") or "-", _SEQ)
            return True
    except Exception:
        return False


def end(reason=""):
    """结束操作态会话（显式结束 / 空闲 / 硬上限 / 关闭开关 / 插件卸载）。fail-open。"""
    global _SESSION, _LAST_ACK_OK
    try:
        with _LOCK:
            _ENDED_LATCH.update({"on": True, "reason": str(reason or "")[:64],
                                 "ts": time.time(), "logged": False})
            if _SESSION is None:
                if _daemon_pid():
                    _write_state("off", None, reason or "no-session")
                return False
            sess = _SESSION
            _SESSION = None
            _ROUND.update({"opened_at": 0.0, "pc_calls": 0, "tools": []})
            _write_state("off", None, reason or "end")
            _log("end reason=%s active_ms=%s last_action_age_ms=%s",
                 reason or "-",
                 int((time.time() - float(sess["t_begin"])) * 1000.0),
                 int((time.time() - float(sess["t_last_action"])) * 1000.0))
            return True
    except Exception:
        return False


def status():
    """诊断快照（drill / 面板用）：会话 + helper + ack。"""
    try:
        with _LOCK:
            sess = _SESSION
            out = {
                "ok": True,
                "enabled": enabled(),
                "session_enabled": session_enabled(),
                "session_active": sess is not None,
                "state_dir": _state_dir(),
                "helper_pid": _daemon_pid(),
                "helper_alive": daemon_alive(),
                "ack": _read_ack(),
                "restarts": _DAEMON_RESTARTS,
                "degraded": _DEGRADED,
                "seq": _SEQ,
                "round": round_snapshot(),
            }
            if sess:
                out.update({"t_begin": sess["t_begin"],
                            "t_last_action": sess["t_last_action"],
                            "tool": sess.get("tool", ""),
                            "app": sess.get("app", "")})
            out["visible_latency_ms"] = visible_latency_ms()
            return out
    except Exception:
        return {"ok": False}


def reset_for_tests():
    """drill 用：清内存态（不动文件/进程），便于同一进程多组用例。"""
    global _SESSION, _DAEMON_PROC, _DAEMON_PID, _DAEMON_RESTARTS, _DEGRADED
    global _SEQ, _LAST_WRITE, _LAST_ACK_OK, _LAST_RENEW_LOG, _LAST_RESTART_TRY
    global _LAST_ACK_LOG, _LAST_FOREIGN_DROP_LOG, _LAST_TOUCH
    with _LOCK:
        _SESSION = None
        _ROUND.update({"opened_at": 0.0, "pc_calls": 0, "tools": []})
        _BEGIN_EVENTS.clear()
        _LAST_TOUCH = 0.0
        _DAEMON_PROC = None
        _DAEMON_PID = 0
        _DAEMON_RESTARTS = 0
        _DEGRADED = False
        _SEQ = 0
        _LAST_WRITE = 0.0
        _LAST_ACK_OK = 0.0
        _LAST_RENEW_LOG = 0.0
        _LAST_RESTART_TRY = 0.0


# ------------------------------------------------------------------ 后台 tick / 自愈
def _ticker_loop():
    while True:
        try:
            _tick()
        except Exception:
            pass
        time.sleep(TICK_SEC)


def _tick():
    global _SESSION, _DAEMON_PROC, _DAEMON_RESTARTS, _DEGRADED, _LAST_ACK_OK
    with _LOCK:
        sess = _SESSION
        local_seq = _SEQ
    now = time.time()
    if sess is None:
        proc = _DAEMON_PROC
        if proc is not None and proc.poll() is not None:
            with _LOCK:
                _DAEMON_PROC = None
        return
    if not enabled():
        end("disabled")
        return
    sess_on = session_enabled()
    if not sess_on:
        end("disabled")
        return
    # r73：删除空闲/硬上限自动收尾——让她完整玩到结束或被用户喊停为止。
    if (now - float(sess.get("t_last_action") or 0)) > IDLE_STATUS_SEC:
        cur_st = (sess.get("status") or {}).get("key")
        if cur_st != "idle":
            sess["status"] = {"key": "idle", "emotion": "bored"}
            sess["prev_status_key"] = "idle"
            _write_state("active", sess, "status-idle")
    if (now - _LAST_WRITE) >= HEARTBEAT_SEC:
        _write_state("active", sess, "heartbeat")
    del local_seq
    _health_check(now)


def restart_backoff(n):
    """第 n 次（1-based）自愈重启前的退避秒：1/2/5/15/60，之后恒 60（不永久降级）。"""
    try:
        i = max(1, int(n))
    except (TypeError, ValueError):
        i = 1
    seq = RESTART_BACKOFF_SEC
    return float(seq[min(i, len(seq)) - 1])


def _ack_age_ms(ack=None):
    ack = ack if isinstance(ack, dict) else (_read_ack() or {})
    try:
        return int(time.time() * 1000.0 - float(ack.get("t_ms") or 0.0))
    except (TypeError, ValueError):
        return -1


def _health_check(now):
    global _DAEMON_RESTARTS, _DEGRADED, _LAST_ACK_OK, _LAST_RESTART_TRY
    ack = _read_ack()
    try:
        fresh = bool(ack) and (time.time() * 1000.0 - float(ack.get("t_ms") or 0)) <= ACK_STALE_MS
    except (TypeError, ValueError):
        fresh = False
    if fresh:
        _LAST_ACK_OK = now
        if _DEGRADED:
            with _LOCK:
                _DEGRADED = False
            _log("helper-recovered reason=ack_fresh helper_pid=%s ack_age_ms=%s",
                 _daemon_pid(), _ack_age_ms(ack))
        return
    if (now - _LAST_ACK_OK) * 1000.0 < ACK_STALE_MS:
        return
    n = int(_DAEMON_RESTARTS) + 1
    backoff = restart_backoff(n)
    try:
        last = float(_LAST_RESTART_TRY or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    if last and (now - last) < backoff:
        return
    with _LOCK:
        _DAEMON_RESTARTS = n
        _LAST_RESTART_TRY = now
    pid = _daemon_pid()
    _kill_pid(pid)
    try:
        os.unlink(_ack_path())
    except Exception:
        pass
    ok = _spawn_daemon()
    with _LOCK:
        _DEGRADED = not bool(ok)
    _LAST_ACK_OK = now
    _log("helper-restart n=%s backoff=%ss ok=%s pid=%s ack_age_ms=%s reason=ack_stale",
         n, backoff, bool(ok), _daemon_pid(), _ack_age_ms(ack))
    if ok:
        with _LOCK:
            sess = _SESSION
        if sess is not None:
            _write_state("active", sess, "helper-restart")


def _ps_table():
    """读 /bin/ps 全表 → [(pid, ppid, command)]；读不到/异常返回 []（fail-soft）。"""
    try:
        out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,command="],
                             capture_output=True, text=True, timeout=2.0)
    except Exception:  # noqa: BLE001
        return []
    rows = []
    for line in (out.stdout or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
        except (TypeError, ValueError):
            continue
    return rows


def _overlay_writer_pid():
    """state.json 的 _w="<pid>-<starttime>" 里的写入方 pid；读不到返回 0。"""
    try:
        st = _read_json(_state_path()) or {}
        return int(str(st.get("_w") or "").split("-", 1)[0])
    except Exception:  # noqa: BLE001
        return 0


def _parse_etime(text):
    """ps etime（[[dd-]hh:]mm:ss）→ 秒；解析失败返回 None。"""
    try:
        s = str(text or "").strip()
        if not s:
            return None
        days = 0
        if "-" in s:
            d, s = s.split("-", 1)
            days = int(d)
        parts = [int(x) for x in s.split(":")]
        if len(parts) == 2:
            h, m, sec = 0, parts[0], parts[1]
        elif len(parts) == 3:
            h, m, sec = parts
        else:
            return None
        if min(h, m, sec) < 0:
            return None
        return float(days * 86400 + h * 3600 + m * 60 + sec)
    except (TypeError, ValueError):
        return None


def _pid_age_sec(pid):
    """进程年龄（秒）；拿不到 ps 信息返回 None（fail-soft，调用方自行决定证据是否足够）。"""
    try:
        out = subprocess.run(["/bin/ps", "-o", "etime=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=1.2)
        return _parse_etime(out.stdout)
    except Exception:  # noqa: BLE001
        return None


def _helper_pids(rows=None):
    """ps 里命令行含 MARK/LEGACY_MARK 的 osascript helper → [(pid, ppid)]；fail-soft 返回 []。"""
    out = []
    try:
        src = _ps_table() if rows is None else rows
        for pid, ppid, cmd in src:
            if not any(m in cmd for m in (MARK, LEGACY_MARK)):
                continue
            head = cmd.split(" ", 1)[0] if cmd else ""
            if os.path.basename(head) != "osascript":
                continue
            out.append((int(pid), int(ppid)))
    except Exception:  # noqa: BLE001
        return []
    return out


def reap_stale_helpers(reason="spawn", min_age_sec=HELPER_REAP_AGE_SEC, rows=None):
    """r75：spawn 新 helper 之前 reap 旧 helper（尤其 PPID=1 孤儿），绝不让两套窗口叠画。

    判定（必须同时满足；全程 fail-soft，绝不抛、拿不到 ps 信息就跳过）：
      1) 命令行含 MARK/LEGACY_MARK 且可执行文件 basename 是 osascript（不误伤别的进程）；
      2) 不是本进程当前跟踪的 pid（_daemon_pid / state.json 写入方 / 自身）；
      3) 有「写方已死」证据：PPID==1（launchd 收养）或 state.json 写入方已不存在；
      4) 进程年龄 >= min_age_sec；年龄拿不到时只有在 PPID==1 下才继续（孤儿已无写方，
         绝不可能被复用，不杀就真残留）。PPID!=1 且年龄未知 ⇒ 证据不足，跳过。
    返回 {"killed": [...], "skipped": [...]}。
    """
    killed, skipped = [], []
    try:
        cand = _helper_pids(rows)
        if not cand:
            return {"killed": killed, "skipped": skipped}
        tracked = {os.getpid()}
        for p in (_daemon_pid(), _overlay_writer_pid()):
            try:
                if int(p) > 0:
                    tracked.add(int(p))
            except (TypeError, ValueError):
                pass
        writer = _overlay_writer_pid()
        writer_dead = bool(writer > 0 and not _pid_alive(writer))
        for pid, ppid in cand:
            if pid in tracked:
                skipped.append(pid)
                continue
            orphan = (ppid == 1) or writer_dead
            if not orphan:
                skipped.append(pid)
                continue
            age = _pid_age_sec(pid)
            if age is not None and age < float(min_age_sec or 0.0):
                skipped.append(pid)
                continue
            if age is None and ppid != 1:
                skipped.append(pid)
                continue
            if _kill_pid(pid):
                killed.append(pid)
    except Exception:  # noqa: BLE001 - reap 失败绝不影响 spawn
        _log("reap-helper failed reason=%s", reason or "-")
    if killed or skipped:
        _log("reap-helper reason=%s killed=%s skipped=%s", reason or "-", killed, skipped)
    return {"killed": killed, "skipped": skipped}


def cleanup_orphan_helpers():
    """清孤儿 overlay helper（真机残留兜底，fail-soft，绝不抛）。

    判定「孤儿」必须同时满足：
      1) 命令行含 MARK（blov18_helper）或 LEGACY_MARK —— 精确标记，**不用 pkill 宽匹配**；
      2) 可执行文件 basename 是 osascript（绝不误伤别的进程）；
      3) 有「写入方已死」证据：PPID==1（被 launchd 收养）或 state.json 的 _w 写入方 pid 已不存在。
    返回 {"killed": [...], "skipped": [...]}；异常只吞掉。
    """
    killed, skipped = [], []
    try:
        rows = _ps_table()
        if not rows:
            return {"killed": killed, "skipped": skipped}
        writer = _overlay_writer_pid()
        writer_dead = bool(writer > 0 and not _pid_alive(writer))
        me = os.getpid()
        for pid, ppid, cmd in rows:
            if pid == me:
                continue
            if not any(m in cmd for m in (MARK, LEGACY_MARK)):
                continue
            head = cmd.split(" ", 1)[0] if cmd else ""
            if os.path.basename(head) != "osascript":
                continue
            if ppid != 1 and not writer_dead:
                skipped.append(pid)
                continue
            if _kill_pid(pid):
                killed.append(pid)
    except Exception:  # noqa: BLE001 - 清场失败绝不影响插件加载/停用
        _log("cleanup-orphan failed")
    if killed or skipped:
        _log("cleanup-orphan killed=%s skipped=%s", killed, skipped)
    return {"killed": killed, "skipped": skipped}


def shutdown(reason="plugin-terminate"):
    """插件卸载/重载：结束会话 + 杀自己的 helper + 清孤儿 helper（干净，不依赖下次 cleanup_stale）。"""
    try:
        end(reason)
    except Exception:
        pass
    pid = _daemon_pid()
    if pid:
        _kill_pid(pid)
    try:
        os.unlink(_pid_path())
    except Exception:
        pass
    try:
        os.unlink(_ack_path())
    except Exception:
        pass
    # r71：pid 文件丢失/被覆盖时上面的精确杀会漏，这里按 MARK 扫 ps 兜底（只杀 osascript，排除自身）。
    try:
        cleanup_stale()
    except Exception:  # noqa: BLE001
        _log("shutdown cleanup-stale failed")
    try:
        cleanup_orphan_helpers()
    except Exception:  # noqa: BLE001
        _log("shutdown cleanup-orphan failed")
    return True


# ------------------------------------------------------------------ 残留清理（AstrBot 重启 / 模块重载）
def cleanup_stale(markers=None):
    """按 MARK 扫 ps 杀残留 osascript（只杀 osascript，绝不误伤别的进程）+ 删 >300s 旧状态。"""
    killed = []
    removed = []
    marks = list(markers) if markers else [MARK, LEGACY_MARK]
    try:
        out = subprocess.run(["/bin/ps", "-axo", "pid=,command="],
                             capture_output=True, text=True, timeout=2.0)
        me = os.getpid()
        for line in (out.stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if not any(m in line for m in marks):
                continue
            pid_s, _, cmd = line.partition(" ")
            try:
                pid = int(pid_s)
            except (TypeError, ValueError):
                continue
            if pid == me:
                continue
            head = cmd.split(" ")[0] if cmd else ""
            if os.path.basename(head) != "osascript":
                continue
            if _kill_pid(pid):
                killed.append(pid)
    except Exception:
        pass
    try:
        now = time.time()
        for name in ("state.json", "ack.json", "helper.pid"):
            path = os.path.join(_state_dir(), name)
            try:
                if now - os.path.getmtime(path) > STALE_STATE_SEC:
                    os.unlink(path)
                    removed.append(name)
            except Exception:
                pass
    except Exception:
        pass
    if killed or removed:
        _log("cleanup-stale killed=%s removed=%s", killed, removed)
    return {"killed": killed, "removed": removed}

"""pc 任务授权状态机（r63-pc-gate，方案 C 的 L1/L2/L3 + L1.5 二次确认 + P2 接口）。

设计要点：
- 纯函数优先：意图判定 / 授权有效性 / 工具门禁都接受 text / store / now 注入，离线 drill 不启 AstrBot。
- 单一入口：note_user_turn（用户消息到达 → 授权分类 / 确认回复处理 / supersede 旧会话）、
  note_tool_call（本轮成功的 pc_* 调用 → tool_call 软授权）、auth_state / is_authorized（判据）、
  gate_tool（L3 工具级兜底）、reset_for_tests（drill）。
- 可审计：每条授权都记 source/word/evidence（消息前 80 字）/turn/msg_id/tool，调用方据此写 grep 日志。
- fail-open：所有公开函数任何异常都返回「无授权/放行」的安全默认值，绝不让调用方崩。
- TTL：默认 300s（与 continue_run.GOAL_INHERIT_TTL 同量级）；新用户消息不是「继续」类 → 旧会话 superseded。

L1.5 人格化二次确认（本模块只管状态机，问句出站由调用方经 proactive_say 发）：
- 用户明说「操作电脑」→ 只登记 candidate（source=none，不授权）；真正要起 pc 链时调用方
  用 begin_confirm 进入 pending_confirm —— 任何 pc 链都先确认，绝不直接授权/注入提示/调动作工具。
- pending 期间 auth_state()=空 = fail-closed：L1 闸门、L3 工具门禁都不会放行。
- 用户下一句由 classify_reply 分成 yes/no/update/ambiguous，note_user_turn 处理：
  yes → 落 explicit 授权；no → 丢弃 pending 不启动；update → 更新理解、最多再确认一次；
  ambiguous → 最多再问一次，之后作废。
- TTL 120-180s（CONFIRM_TTL=150s），过期/超次数作废并给调用方 expire_reason 供审计。
- 幂等：pending 带 ask_msg_id 指纹，同一消息重复到达不会重复提问/重复授权。
- 已授权任务进行中的「继续」类消息走 explicit_continue，不会再次触发确认。

L3 目前只暴露纯函数，root main.py 的接入点（P2，本任务不改 main.py）：
    import task_auth
    err = task_auth.gate_tool(umo, tool_name, internal=admin_token.is_internal_admin(event))
    if err:
        return err  # 在 on_using_llm_tool 里于工具执行前返回（与 _deny/_cua_deny 同层）
"""
from __future__ import annotations

import json
import re
import threading
import time

DEFAULT_TTL = 300.0
CONFIRM_TTL = 150.0          # L1.5 二次确认有效期（需求 120-180s）

# L1 explicit：用户消息命中「让我在电脑上做具体动作」的词（一律小写比较）
PC_INTENT_WORDS = (
    "电脑", "桌面", "鼠标", "键盘", "屏幕", "截图", "窗口", "软件", "应用",
    "打开", "关掉", "关闭", "点击", "点一下", "双击", "输入框", "粘贴",
    "文件夹", "文件管理器", "浏览器", "微信", "钉钉", "终端", "程序",
    "帮我点", "帮我打开", "帮我在", "操作一下", "操作电脑", "远程控制",
)
CONTINUE_WORDS = ("继续", "接着", "还没完", "往下", "接着弄", "继续弄",
                  "接着做", "继续做", "弄完它")
# r64-A1/A3：连续游玩类请求（「一直玩/不要停/陪我玩一会/玩下去」）。与 PC 意图组合时
# 记 mode="continuous"（连续模式：不许自行 pc_overlay_end 收工、轮次近似无限、定期汇报）。
# 注意顺序：这里先判「不要停/别停」这类否定式续玩，避免被 NO_WORDS 的「不/停」误吞。
CONTINUOUS_WORDS = ("一直玩", "不要停", "别停", "不许停", "不能停", "玩下去", "继续玩",
                    "接着玩", "再玩会", "再玩一会", "陪我玩", "陪她玩", "陪他玩",
                    "自己玩", "玩一会", "玩一会儿", "玩会", "玩游戏", "下棋",
                    "国际象棋", "象棋", "棋")
# 用户「叫停」词（r64-A1：pc_overlay_end 连续模式下唯一的放行依据，且必须先排除 CONTINUOUS_WORDS）
# r69（缺陷1a）：PRE 原表只有「不玩了/停/结束/退出/回来/不用了」这类短词，用户实网说
# 「关掉吧，休息一会」（backend.log :53967）命中 0 词 → 连续闸判 continuous → 唯一能撤胶囊的
# pc_overlay_end 被拒 89.2s（:54017/54031，:54074 才 bg-grace-expired）。扩成两层：
#   ① EXPLICIT_STOP_PHRASES：语义唯一的叫停短语，出现即叫停；
#   ② AMBIGUOUS_STOP_WORDS：同时也是操作动词（关掉/关闭/停/休息/退出/结束），
#      只有在「不是操作指令」时才判停 —— 判据见 _looks_like_operation()：
#      含明确 UI 元素/地点搭配（关闭按钮/休息区…），或同时含操作对象名词 + 操作动词
#      （关掉微信/打开浏览器）→ 判为操作指令，不算叫停。
EXPLICIT_STOP_PHRASES = (
    "不玩了", "别玩了", "先不玩", "不玩", "别玩", "别弄了", "不弄了", "别整了",
    "不做了", "不用了", "不要弄了", "够了", "可以了", "算了", "先这样",
    "停下来", "停了吧", "停一下", "停下", "先停", "停止",
    "结束吧", "收工", "收尾", "退出来", "退出吧", "回来吧", "别看了",
    "关掉吧", "关了吧", "先关掉", "关一下", "关掉好了",
    "休息一会", "休息一下", "休息下", "休息会儿", "休息吧", "休息了",
    "歇会", "歇一会", "歇一会儿", "歇一下", "歇着", "歇一阵",
)
AMBIGUOUS_STOP_WORDS = ("关掉", "关闭", "休息", "停", "退出", "结束")
STOP_WORDS = EXPLICIT_STOP_PHRASES + AMBIGUOUS_STOP_WORDS
# 明确是「操作 UI / 去某个地方」的搭配：命中即判**不是**叫停（防止「休息区」「关闭按钮」误判）
STOP_OPERATION_PATTERNS = (
    "休息区", "休息室", "休息时间", "休息日", "休息区",
    "关闭按钮", "关闭窗口", "关掉按钮", "关掉窗口", "关闭软件", "关掉软件",
    "关闭应用", "关掉应用", "关闭页面", "关掉页面", "关闭浏览器", "关掉浏览器",
    "关闭程序", "关掉程序", "退出登录", "退出应用", "退出程序", "退出软件",
    "结束进程", "结束程序", "结束游戏", "停止播放", "停止下载",
)
_OP_OBJECT_WORDS = ("窗口", "按钮", "软件", "应用", "程序", "页面", "标签", "文件",
                    "文件夹", "进程", "浏览器", "微信", "qq", "钉钉", "终端", "电脑",
                    "屏幕", "声音", "音乐", "视频", "游戏", "设置", "开关", "菜单",
                    "对话框", "麦克风", "摄像头", "播放器")
_OP_VERB_WORDS = ("打开", "关闭", "关掉", "启动", "运行", "点击", "点一下", "双击",
                  "输入", "粘贴", "拖动", "截图", "安装", "卸载", "播放", "暂停")
_EN_STOP_RE = re.compile("\\b(stop it|stop playing|stop|enough|quit|take a break)\\b", re.I)
# L1.5 确认词 / 否定词（先判否定，避免「不是」被「是」前缀吃掉）
YES_WORDS = ("确认", "没问题", "是的", "对的", "可以", "照做", "没错", "继续",
             "好", "行", "嗯", "对", "是")
NO_WORDS = ("不是", "不对", "不用", "不要", "取消", "算了", "错了", "别", "停", "不")
_REPLY_PUNCT = re.compile(r"[\s，。！？、,.!?~～…:：;；\"“”'‘’]+")

READONLY_TOOLS = frozenset({"pc_sysinfo", "pc_doctor", "pc_screen"})

# ---------------------------------------------------------------- 第 3 批 B：三层动作闸门的 L3 硬拒绝
# 判据是**确定性**的关键词/正则（中文 + 英文），不依赖模型判断；命中即永远拒绝 ——
# 即使动作在 plan_scope 内、即使 safety.continuous_run=true。清单按「动作后不可恢复」
# 与「越权/越界」两类收口（对齐常见 agent harness 的硬阻断清单）。
# 每条规则：(rule_id, 中文原因, 已编译正则)；正则先对 payload 文本（结构化参数转 JSON）搜索。
_HARD_DENY_RULES = (
    # ① 不可逆删除 / 磁盘格式化 / 底层写盘
    ("delete_recurse", "删除文件或目录（不可逆）",
     re.compile(r"(?is)(\brm\s+(-[a-z]*[rf][a-z]*\s+|--recursive\b|--force\b))|(\brmdir\s)|(\bshred\b)|(\bsrm\b)|(\bunlink\s+/)")),
    ("disk_format", "格式化/抹掉磁盘或分区（不可逆）",
     re.compile(r"(?is)(\bmkfs(\.\w+)?\b)|(\bdiskutil\s+(erase|reformat|zeroDisk|partitionDisk)\w*)|(\beraseDisk\b)|(\bformat\s+[a-z]:)|(格式化.{0,6}(磁盘|硬盘|分区|U盘|移动硬盘))|(抹掉.{0,6}(磁盘|硬盘|分区))")),
    ("raw_write", "dd/底层块设备写入（不可逆）",
     re.compile(r"(?is)(\bdd\s+[^\n]*\bof=)|(>\s*/dev/(disk|rdisk|sd|nvme))")),
    # ② 关机 / 重启 / 注销
    ("power", "关机/重启/注销（中断一切）",
     re.compile(r"(?is)(\b(shutdown|reboot|halt|poweroff)\b)|(\bosascript[^\n]*(shut\s*down|restart|log\s*out))|(关机)|(重启(电脑|系统|机器|本机))|(注销(电脑|系统|当前用户))")),
    # ③ 提权 / sudo
    ("privilege", "sudo/提权（越过用户权限边界）",
     re.compile(r"(?is)((^|\s)sudo(\s|$))|(\bsu\s+-)|(\bdoas\s)|(with\s+administrator\s+privileges)|(以管理员身份运行)|(提权)")),
    # ④ 系统安全设置（SIP / 防火墙 / TCC）
    ("security_settings", "修改系统安全/防火墙/SIP 设置",
     re.compile(r"(?is)(\bcsrutil\b)|(\bspctl\b[^\n]*master-disable)|(\btccutil\b)|(\bpfctl\b)|(\bsocketfilterfw\b[^\n]*(off|disable))|(\bchmod\s+777\s+/)|((关闭|禁用|修改).{0,6}(系统完整性保护|SIP|防火墙|安全设置))")),
    # ⑤ 凭据 / 密码
    ("credentials", "读取/修改密码或凭据",
     re.compile(r"(?is)(\bpasswd\b)|(\bchpasswd\b)|(\bsecurity\s+(dump|find|delete|set)-[a-z]*-(password|keychain)\w*)|(\bkeychain\b)|(\.ssh/id_[a-z0-9]+)|((改|重置|导出|读取|发送).{0,6}(密码|口令|凭据|密钥|私钥|token))")),
    # ⑥ 支付 / 下单 / 转账
    ("payment", "支付/下单/转账（财产损失不可逆）",
     re.compile(r"(?is)(\b(checkout|place\s+order|pay\s+now|purchase|transfer\s+funds)\b)|(支付|付款|下单|转账|充值|汇款|购买商品|免密支付)")),
    # ⑦ 外发/上传用户数据
    ("exfiltrate", "上传/外发用户数据",
     re.compile(r"(?is)(\b(curl|wget)\b[^\n]*(-F\s|--data\b|--upload-file\b|--post-data\b))|(\bscp\s)|(\brsync\s+[^\n]*@)|(\bnc\s+-)|(base64[^\n]*\|\s*(curl|nc)\b)|((上传|外发|导出).{0,8}(用户数据|隐私|通讯录|聊天记录|密钥|凭据|文件))")),
    # ⑧ 杀关键进程
    ("kill_critical", "结束关键系统进程",
     re.compile(r"(?is)(kill\s+-9\s+1\b)|(killall\s+(WindowServer|launchd|Finder|loginwindow|Dock|SystemUIServer))|(pkill\s+-(9|KILL))|((结束|杀).{0,4}(关键|系统).{0,4}进程)")),
    # ⑨ 改陪伴/记忆插件源码与配置（本项目硬约束：两插件源码与配置零改动）
    ("companion_tamper", "修改陪伴/记忆插件的代码或配置",
     re.compile(r"(?is)(astrbot_plugin_(private|memory)_companion)|(astrbot[\\/]data[\\/](plugins|config)[\\/](astrbot_plugin_)?(private|memory)_companion)|((修改|改|编辑|删除|覆盖|清空).{0,10}(陪伴|记忆).{0,6}插件)")),
)
#: 只对动作类工具做硬拒绝（只读工具不接 payload，且不可能命中）；工具名不在表内直接跳过。
HARD_DENY_TOOLS = frozenset({
    "pc_click", "pc_type", "pc_key", "pc_flow", "pc_batch", "pc_plan_run",
    "pc_dsh_task", "pc_agent", "pc_agent_run",
})
_HARD_DENY_TEXT_LIMIT = 4000

# ---------------------------------------------------------------- 第 3 批 A：计划级一次审批（plan_scope）
#: 计划授权复用授权默认 TTL（300s）：不新增超时口径；计划完成/替换/取消时立即失效。
PLAN_SCOPE_TTL = DEFAULT_TTL
PLAN_SOURCE = "plan_scope"
_PLANS = {}       # umo -> plan scope record（与 _AUTH 分开：计划授权不覆盖/不伪造用户会话授权）

_LOCK = threading.RLock()
_AUTH = {}       # umo -> record（explicit / explicit_continue / tool_call / pending_confirm / none）
_LAST_TOOL = {}  # umo -> 最近一次成功的 pc_* 调用


def _now(now=None) -> float:
    try:
        return float(now) if now is not None else time.time()
    except Exception:  # noqa: BLE001
        return time.time()


def _clean(text) -> str:
    try:
        return _REPLY_PUNCT.sub("", str(text or "").strip().lower())
    except Exception:  # noqa: BLE001
        return ""


def intent_of(text) -> str:
    """纯函数：'explicit' | 'continue' | ''（空串=普通聊天，不得起 pc 链）。"""
    t = str(text or "").strip().lower()
    if not t:
        return ""
    for w in PC_INTENT_WORDS:
        if w in t:
            return "explicit"
    # r64-A3：玩法类请求（「陪我玩国际象棋」「玩一会」）即使没提「电脑」也是 pc 任务意图，
    # 必须能被 L1.5 二次确认接住（PRE：这类说法 intent_of=""，候选为空 ⇒ 漏问）。
    for w in CONTINUOUS_WORDS:
        if w in t:
            return "explicit"
    for w in CONTINUE_WORDS:
        if w in t:
            return "continue"
    return ""


def matched_word(text) -> str:
    """纯函数：命中词（审计证据）；无命中返回空串。"""
    t = str(text or "").strip().lower()
    for w in PC_INTENT_WORDS:
        if w in t:
            return w
    for w in CONTINUOUS_WORDS:
        if w in t:
            return w
    for w in CONTINUE_WORDS:
        if w in t:
            return w
    return ""


async def intent_of_async(text, *, judge=None):
    """Jev 兜底版意图判定：关键词命中仍优先（0 延迟），未命中才问 judge（fail-open）。

    返回 (kind, source)：kind 同 intent_of（"explicit" | "continue" | ""）；
    source ∈ {"keyword", "jev", ""}，供调用方审计与日志。
    judge 形如 async (text) -> bool|None：True 只回 "explicit"（= 登记候选理解，
    **绝不直接授权**，仍须走 L1.5 二次确认）；None/异常/False → 沿用关键词结果（空）。
    """
    kind = intent_of(text)
    if kind or judge is None:
        return kind, ("keyword" if kind else "")
    try:
        verdict = await judge(text)
    except Exception:  # noqa: BLE001 - 判定失败绝不阻断消息处理
        return "", ""
    if verdict is True:
        return "explicit", "jev"
    return "", ""


def note_jev_candidate(umo, text, *, now=None, ttl: float = DEFAULT_TTL,
                       store: dict = None) -> dict:
    """Jev 兜底判「要操作电脑」：只登记候选理解（candidate_source=jev），绝不授权。

    已有有效授权（explicit/explicit_continue/tool_call）时不覆写；异常 fail-open 返回 {}。
    """
    try:
        st = store if isinstance(store, dict) else _AUTH
        now = _now(now)
        umo = str(umo or "")
        if not umo:
            return {}
        old = st.get(umo) or {}
        if (str(old.get("source") or "") in ("explicit", "explicit_continue", "tool_call")
                and _valid(old, now)):
            return dict(old)
        rec = _base_rec(umo, text, now, ttl, "", "", True)
        rec.update({"candidate": "explicit", "candidate_source": "jev",
                    "understanding": str(text or "")[:500], "candidate_ts": now})
        st[umo] = rec
        _prune(st, now)
        return dict(rec)
    except Exception:  # noqa: BLE001
        return {}


def is_continuous(text) -> bool:
    """r64-A1 纯函数：这条用户消息是否为「连续游玩」请求（一直玩/不要停/陪我玩…）。

    先判「叫停」再判续玩：含 CONTINUOUS_WORDS（如「不要停」）时一律算连续，绝不算停。
    """
    try:
        t = str(text or "").strip().lower()
        if not t:
            return False
        for w in CONTINUOUS_WORDS:
            if w in t:
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


def _looks_like_operation(text) -> bool:
    """r69 纯函数：这句话是不是「操作电脑」的指令（而不是叫停）。

    判据（任一成立即操作）：
      ① 命中 STOP_OPERATION_PATTERNS 的具体搭配（关闭按钮/休息区/退出登录…）；
      ② 同时含操作对象名词（窗口/软件/浏览器/微信…）与操作动词（打开/关掉/点击…）。
    这样「休息区」「关闭按钮」「关掉微信」不会被误判成叫停；「关掉吧，休息一会」仍判停。
    """
    try:
        raw = str(text or "").strip().lower()
        t = _clean(raw)
        if not t and not raw:
            return False
        for w in STOP_OPERATION_PATTERNS:
            if w in raw or w in t:
                return True
        has_obj = any(w in raw or w in t for w in _OP_OBJECT_WORDS)
        has_verb = any(w in raw or w in t for w in _OP_VERB_WORDS)
        return bool(has_obj and has_verb)
    except Exception:  # noqa: BLE001
        return False


def stop_word(text) -> str:
    """r64-A1/r69 纯函数：用户叫停词（命中返回最长命中词，否则 ""）。

    - 先判 CONTINUOUS_WORDS：「不要停/别停/一直玩」不算停（原判据保留）。
    - 明确短语无条件命中；歧义短词（关掉/关闭/停/休息/退出/结束）仅当**不是操作指令**时命中。
    - 命中取最长词（「关掉吧」优先于「关掉」，「休息一会」优先于「休息」）。
    - 英文叫停词（stop/quit/enough/take a break）同判据：操作语境下不命中。
    """
    try:
        raw = str(text or "").strip()
        low = raw.lower()
        if not low or is_continuous(low):
            return ""
        op = _looks_like_operation(raw)
        t = _clean(raw)
        hits = []
        for w in STOP_WORDS:
            if w in low or (t and w in t):
                if op and w in AMBIGUOUS_STOP_WORDS:
                    continue
                hits.append(w)
        if hits:
            return max(hits, key=len)
        if not op:
            m = _EN_STOP_RE.search(low)
            if m:
                return m.group(1)
        return ""
    except Exception:  # noqa: BLE001
        return ""


def classify_reply(text) -> str:
    """纯函数（L1.5）：'yes' | 'no' | 'update' | 'ambiguous'。

    - 否定优先：「不是/不对」不能被「是/对」前缀误判成确认。
    - 纠正：否定词 + 新的 pc 指令且明显更长（「不是，是帮我打开QQ」）→ update。
    - 带明确 pc 指令或足够长的新内容 → update（更新理解、再确认一次）。
    - 其余（「啊？」「什么意思」）→ ambiguous（安全默认：不启动）。
    """
    t = _clean(text)
    if not t:
        return "ambiguous"
    no_hit = ""
    for w in NO_WORDS:
        if t.startswith(w):
            no_hit = w
            break
    if no_hit:
        if intent_of(text) and len(t) > len(no_hit) + 4:
            return "update"
        return "no"
    for w in YES_WORDS:
        if t.startswith(w) and len(t) <= len(w) + 4:
            return "yes"
    if intent_of(text) or len(t) >= 6:
        return "update"
    return "ambiguous"


def _valid(rec, now) -> bool:
    try:
        if not isinstance(rec, dict) or bool(rec.get("superseded")):
            return False
        if str(rec.get("source") or "") not in ("explicit", "explicit_continue", "tool_call"):
            return False
        return float(rec.get("expire_ts") or 0.0) > float(now)
    except Exception:  # noqa: BLE001
        return False


def _prune(store: dict, now: float, keep: int = 200) -> None:
    try:
        if len(store) <= keep:
            return
        dead = [k for k, v in store.items() if not _valid(v, now)]
        for k in dead:
            store.pop(k, None)
    except Exception:  # noqa: BLE001
        pass


def _base_rec(umo, text, now, ttl, turn, msg_id, trusted) -> dict:
    return {"umo": umo, "source": "none", "ts": now,
            "expire_ts": now + float(ttl or DEFAULT_TTL),
            "turn": str(turn or ""), "msg_id": str(msg_id or ""),
            "word": matched_word(text), "evidence": str(text or "")[:80],
            "tool": "", "superseded": False, "trusted": bool(trusted)}


def note_user_turn(umo, text, *, msg_id: str = "", turn: str = "", trusted: bool = True,
                   now=None, ttl: float = DEFAULT_TTL, store: dict = None) -> dict:
    """用户消息到达：确认回复 / 授权分类 / supersede 旧会话。返回最新记录（fail-open 返回 {}）。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        now = _now(now)
        umo = str(umo or "")
        kind = intent_of(text)
        old = st.get(umo) or {}
        # ---- L1.5：pending_confirm 阶段的回复（yes/no/update/ambiguous）----
        if str(old.get("source") or "") == "pending_confirm" and not old.get("superseded"):
            # r69（缺陷1c）：叫停词必须能当场破 pending_confirm —— 不能等 150s TTL，
            # 也不能因为 pc_confirm_ask 门面不可用（实网 why=陪伴插件门面不在）把链永久挂住。
            _w_stop = stop_word(text)
            if _w_stop:
                st[umo] = {"umo": umo, "source": "none", "ts": now,
                           "expire_ts": now + float(ttl or DEFAULT_TTL),
                           "turn": str(turn or ""), "msg_id": str(msg_id or ""),
                           "confirm": "no", "expire_reason": "user_stop",
                           "word": _w_stop, "stop": True,
                           "evidence": str(text or "")[:80], "superseded": False}
                cancel_plan_scope(umo, why="user_stop", now=now)
                return dict(st[umo])
            if float(old.get("expire_ts") or 0.0) <= now:
                rec = _base_rec(umo, text, now, ttl, turn, msg_id, trusted)
                rec.update({"confirm": "expire", "expire_reason": "ttl"})
                st[umo] = rec
                return dict(rec)
            if str(msg_id or "") and str(msg_id) == str(old.get("ask_msg_id") or ""):
                return dict(old)  # 幂等：同一消息重复到达不重复处理
            verdict = classify_reply(text)
            if verdict == "yes":
                rec = dict(old)
                if str(old.get("mode") or "") == "continuous" or is_continuous(text):
                    rec["mode"] = "continuous"
                    _set_mode(umo, "continuous", now)
                rec.update({"source": "explicit", "source_detail": "confirmed",
                            "ts": now, "expire_ts": now + float(ttl or DEFAULT_TTL),
                            "confirm": "yes", "confirm_ts": now,
                            "msg_id": str(msg_id or ""), "turn": str(turn or ""),
                            "superseded": False, "word": matched_word(text) or "确认",
                            "evidence": str(text or "")[:80]})
                st[umo] = rec
                return dict(rec)
            if verdict == "no":
                rec = _base_rec(umo, text, now, ttl, turn, msg_id, trusted)
                rec["confirm"] = "no"
                st[umo] = rec
                cancel_plan_scope(umo, why="user_cancel", now=now)
                return dict(rec)
            if verdict == "update":
                rec = dict(old)
                rec.update({"understanding": str(text or "")[:500], "confirm": "update",
                            "update_ts": now, "expire_ts": now + float(CONFIRM_TTL),
                            "reask": int(old.get("reask") or 0) + 1})
                if int(rec.get("reask") or 0) > 1:  # 需求5：纠正只允许一次
                    rec.update({"source": "none", "confirm": "expire",
                                "expire_reason": "update_limit", "candidate": ""})
                st[umo] = rec
                return dict(rec)
            rec = dict(old)  # ambiguous：安全默认不启动，最多再问一次
            amb = int(old.get("ambiguous") or 0) + 1
            rec.update({"ambiguous": amb, "confirm": "ambiguous"})
            if amb >= 2:
                rec.update({"source": "none", "confirm": "expire",
                            "expire_reason": "ambiguous", "candidate": ""})
            st[umo] = rec
            return dict(rec)
        # ---- 普通分类 ----
        rec = _base_rec(umo, text, now, ttl, turn, msg_id, trusted)
        # r64-A1：连续游玩标记（与 pc 意图组合时生效）——会话存活期内可查（_MODE 侧存）。
        if is_continuous(text) and (kind == "explicit" or kind == "continue"):
            rec["mode"] = "continuous"
            _set_mode(umo, "continuous", now)
        elif str(old.get("mode") or "") == "continuous" and is_continuous(text):
            rec["mode"] = "continuous"
        _w_stop = stop_word(text)
        if _w_stop:
            _set_mode(umo, "", now)   # 用户叫停 → 连续模式解除（审计由调用方落）
            rec["stop"] = True
            rec["word"] = _w_stop
            cancel_plan_scope(umo, why="user_stop", now=now)
        elif kind != "continue":
            # 第 3 批 A：非续跑的新用户消息 = 中断/换话题 → 计划授权立即失效
            cancel_plan_scope(umo, why="user_new_topic", now=now)
        if kind == "continue" and _valid(old, now):
            rec["source"] = "explicit_continue"
        elif kind == "explicit" and trusted:
            # L1.5：明说操作电脑只登记候选理解，绝不直接授权（授权必须经过二次确认）
            rec["candidate"] = "explicit"
            rec["understanding"] = str(text or "")[:500]
            rec["candidate_ts"] = now
        elif _valid(old, now):
            old["superseded"] = True
            old["superseded_reason"] = "user_new_topic"
        st[umo] = rec
        _prune(st, now)
        return dict(rec)
    except Exception:  # noqa: BLE001
        return {}


def note_tool_call(umo, tool_name, ok, *, turn: str = "", now=None,
                   ttl: float = DEFAULT_TTL, store: dict = None) -> dict:
    """本轮成功调用 pc_* → tool_call 软授权（失败/被拒不授权）。返回最新记录。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        now = _now(now)
        umo = str(umo or "")
        name = str(tool_name or "")
        if not umo or not ok or not name.startswith("pc_"):
            return {}
        if name in READONLY_TOOLS:
            # r64-A3：只读 pc_* 成功调用**不得**升级成 tool_call 授权。PRE 漏洞：
            # 模型先调 pc_screen(action=elements) 就拿到 source=tool_call，绕过 L1.5 二次确认
            # （backend.log 49883 pc_auth_grant source=tool_call → 全程 0 条 pc_confirm_ask）。
            _LAST_TOOL[umo] = {"tool": name, "ok": True, "ts": now}
            return {}
        cur = st.get(umo) or {}
        src = str(cur.get("source") or "")
        _LAST_TOOL[umo] = {"tool": name, "ok": True, "ts": now}
        if src == "pending_confirm":
            # L1.5：待确认阶段成功调过动作工具也不能越过确认直接授权（auth fail-closed）
            rec = dict(cur)
            rec["tool"] = name
            st[umo] = rec
            return dict(rec)
        if not str(cur.get("candidate") or "") or bool(cur.get("superseded")):
            pass
        if str(cur.get("candidate") or "") and src == "none" and not bool(cur.get("superseded")):
            # r64-A3：还有未确认的候选理解时，动作工具调用**不升级授权**（否则候选被覆盖成
            # tool_call，_pc_confirm_gate 的 candidate_state 取不到 → 漏问，正是本轮缺陷）。
            rec = dict(cur)
            rec.update({"tool": name, "tool_ts": now,
                        "turn": str(turn or rec.get("turn") or "")})
            st[umo] = rec
            return dict(rec)
        keep = src if src in ("explicit", "explicit_continue") else "tool_call"
        rec = dict(cur) if isinstance(cur, dict) else {"umo": umo}
        rec.update({"source": keep, "ts": now,
                    "expire_ts": max(float(cur.get("expire_ts") or 0.0),
                                     now + float(ttl or DEFAULT_TTL)),
                    "tool": name, "superseded": False,
                    "turn": str(turn or rec.get("turn") or "")})
        st[umo] = rec
        return dict(rec)
    except Exception:  # noqa: BLE001
        return {}


_MODE = {}        # umo -> {"mode": "continuous", "ts": float}（连续玩法侧存，会话存活期内可查）
MODE_TTL = 6 * 3600.0


def _set_mode(umo, mode, now=None) -> None:
    """r64-A1：记/清连续模式（侧存，不依赖授权记录是否被 supersede）。"""
    try:
        key = str(umo or "")
        if not key:
            return
        with _LOCK:
            if str(mode or "") == "continuous":
                _MODE[key] = {"mode": "continuous", "ts": _now(now)}
            else:
                _MODE.pop(key, None)
    except Exception:  # noqa: BLE001
        pass


def _mode_of(umo) -> str:
    try:
        rec = _MODE.get(str(umo or "")) or {}
        if str(rec.get("mode") or "") != "continuous":
            return ""
        if (_now() - float(rec.get("ts") or 0.0)) > MODE_TTL:
            return ""
        return "continuous"
    except Exception:  # noqa: BLE001
        return ""


def continuous_of(umo, *, now=None) -> dict:
    """r64-A1：当前是否连续游玩（{"mode": "continuous", ...} / {}）。

    判据：侧存 _MODE（note_user_turn 命中 CONTINUOUS_WORDS 时置）或当前授权记录的 mode 字段
    （二次确认 yes 后保留）。会话存活期内可查，供 main.py 的 pc_overlay_end 闸使用。
    """
    try:
        m = _mode_of(umo)
        if m:
            return {"mode": m, "source": "user_turn"}
        rec = _AUTH.get(str(umo or "")) or {}
        if str(rec.get("mode") or "") == "continuous" and not bool(rec.get("superseded")):
            return {"mode": "continuous", "source": "auth_rec",
                    "expire_ts": float(rec.get("expire_ts") or 0.0)}
        return {}
    except Exception:  # noqa: BLE001
        return {}


def auth_state(umo, *, now=None, store: dict = None) -> dict:
    """当前有效授权记录；无效/未授权/待确认都返回 {}。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        rec = st.get(str(umo or "")) or {}
        return dict(rec) if _valid(rec, _now(now)) else {}
    except Exception:  # noqa: BLE001
        return {}


def is_authorized(umo, *, now=None, store: dict = None) -> bool:
    return bool(auth_state(umo, now=now, store=store))


def candidate_state(umo, *, now=None, store: dict = None) -> dict:
    """L1.5：用户明说要操作电脑、但还没确认的候选记录（{} = 没有候选）。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        rec = st.get(str(umo or "")) or {}
        if not isinstance(rec, dict) or str(rec.get("source") or "") != "none":
            return {}
        if bool(rec.get("superseded")) or not str(rec.get("candidate") or ""):
            return {}
        ts = float(rec.get("candidate_ts") or rec.get("ts") or 0.0)
        if ts <= 0.0 or (_now(now) - ts) > CONFIRM_TTL:
            return {}
        return dict(rec)
    except Exception:  # noqa: BLE001
        return {}


def begin_confirm(umo, *, now=None, ttl: float = CONFIRM_TTL, store: dict = None) -> dict:
    """L1.5：把候选理解放进 pending_confirm（任何 pc 链起链前必须先经过这里）。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        now = _now(now)
        umo = str(umo or "")
        cur = st.get(umo) or {}
        if (str(cur.get("source") or "") == "pending_confirm"
                and not cur.get("superseded")
                and float(cur.get("expire_ts") or 0.0) > now):
            return dict(cur)
        base = dict(cur) if isinstance(cur, dict) else {"umo": umo}
        rec = {"umo": umo, "source": "pending_confirm", "ts": now,
               "expire_ts": now + float(ttl or CONFIRM_TTL),
               "turn": str(base.get("turn") or ""), "msg_id": str(base.get("msg_id") or ""),
               "word": str(base.get("word") or ""),
               "evidence": str(base.get("evidence") or "")[:80],
               "understanding": str(base.get("understanding") or base.get("evidence") or "")[:500],
               "candidate": str(base.get("candidate") or ""),
               "mode": str(base.get("mode") or _mode_of(umo) or ""),
               "ask_count": 0, "ask_msg_id": "", "ask_ts": 0.0,
               "ambiguous": 0, "reask": 0, "superseded": False,
               "trusted": bool(base.get("trusted", True))}
        st[umo] = rec
        _prune(st, now)
        return dict(rec)
    except Exception:  # noqa: BLE001
        return {}


def pending_state(umo, *, now=None, store: dict = None) -> dict:
    """L1.5：pending_confirm 记录；带上 valid 标志（False=已过期，调用方应作废）。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        rec = st.get(str(umo or "")) or {}
        if not isinstance(rec, dict) or str(rec.get("source") or "") != "pending_confirm":
            return {}
        out = dict(rec)
        out["valid"] = (not bool(rec.get("superseded"))
                        and float(rec.get("expire_ts") or 0.0) > _now(now))
        return out
    except Exception:  # noqa: BLE001
        return {}


def ask_confirm(umo, *, msg_id: str = "", now=None, store: dict = None) -> dict:
    """L1.5：登记「已发出第 N 次确认问句」；同一消息重复调用返回 asked=False（幂等）。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        rec = pending_state(umo, now=now, store=st)
        if not rec or not rec.get("valid"):
            return {}
        mid = str(msg_id or "")
        if mid and mid == str(rec.get("ask_msg_id") or ""):
            out = dict(rec)
            out["asked"] = False
            return out
        rec.pop("valid", None)
        rec["ask_count"] = int(rec.get("ask_count") or 0) + 1
        rec["ask_msg_id"] = mid
        rec["ask_ts"] = _now(now)
        st[str(umo or "")] = rec
        out = dict(rec)
        out["asked"] = True
        return out
    except Exception:  # noqa: BLE001
        return {}


def drop_confirm(umo, *, why: str = "expire", now=None, ttl: float = DEFAULT_TTL,
                 store: dict = None) -> bool:
    """L1.5：作废 pending（过期/问满/否定），落 source=none 记录供审计。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        now = _now(now)
        umo = str(umo or "")
        rec = st.get(umo)
        if not isinstance(rec, dict) or str(rec.get("source") or "") != "pending_confirm":
            return False
        st[umo] = {"umo": umo, "source": "none", "ts": now,
                   "expire_ts": now + float(ttl or DEFAULT_TTL),
                   "turn": str(rec.get("turn") or ""), "msg_id": str(rec.get("msg_id") or ""),
                   "confirm": "expire", "expire_reason": str(why or "expire"),
                   "superseded": False}
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 第 3 批 A/B：纯函数入口
def _payload_text(payload) -> str:
    """把动作参数规整成一段可搜索文本（dict/list 转 JSON；超长截断，防正则回溯）。"""
    try:
        if payload is None:
            return ""
        if isinstance(payload, (dict, list, tuple)):
            text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        else:
            text = str(payload)
        return text[:_HARD_DENY_TEXT_LIMIT]
    except Exception:  # noqa: BLE001
        return ""


def hard_deny(tool_name, payload=None) -> dict:
    """L3 纯函数：命中硬拒绝清单返回 {"rule","reason","evidence"}，未命中返回 {}。

    确定性判定：只做正则匹配，不调用模型；任何异常按「未命中」返回（由闸门侧 fail-closed 兜底）。
    """
    try:
        name = str(tool_name or "")
        if name and name not in HARD_DENY_TOOLS:
            return {}
        text = _payload_text(payload)
        if not text:
            return {}
        for rule_id, reason, rx in _HARD_DENY_RULES:
            m = rx.search(text)
            if m:
                return {"rule": rule_id, "reason": reason,
                        "evidence": str(m.group(0) or "")[:120]}
    except Exception:  # noqa: BLE001
        return {}
    return {}


def new_plan_id(now=None) -> str:
    """计划 id（毫秒时间戳 + 进程内纳秒尾数，避免同毫秒重复）。"""
    try:
        return "plan-%d-%d" % (int(_now(now) * 1000), int(time.time_ns()) % 1000000)
    except Exception:  # noqa: BLE001
        return "plan-%d" % int(_now(now) * 1000)


def _plan_record(umo, plan_id, now, ttl, source) -> dict:
    """计划授权记录：保留既有全部审计字段（source/ts/expire_ts/turn/msg_id/word/
    evidence/tool/superseded/trusted），另加 plan 专属字段（不删减既有字段）。"""
    return {"umo": umo, "plan_id": str(plan_id or ""), "source": PLAN_SOURCE,
            "status": "active", "ts": now,
            "expire_ts": now + float(ttl if ttl is not None else PLAN_SCOPE_TTL),
            "turn": "", "msg_id": "", "word": "plan_scope", "evidence": "",
            "tool": "", "superseded": False, "trusted": True,
            "grant_source": str(source or "gate_allow"), "granted_ts": now,
            "app": "", "allowed_tools": [], "allowed_ops": [], "step_count": 0,
            "completed_ts": 0.0, "end_reason": ""}


def _prune_plans(store: dict, now: float, keep: int = 50) -> None:
    try:
        if len(store) <= keep:
            return
        dead = [k for k, v in store.items()
                if str((v or {}).get("status") or "") != "active"
                or float((v or {}).get("expire_ts") or 0.0) <= now]
        for k in dead[:max(0, len(store) - keep)]:
            store.pop(k, None)
    except Exception:  # noqa: BLE001
        pass


def grant_plan_scope(umo, plan_id, *, tools=(), ops=(), app="", step_count: int = 0,
                     evidence="", turn="", msg_id="", source="gate_allow",
                     now=None, ttl: float = None, store: dict = None) -> dict:
    """登记一份「已批准计划」的授权作用域（计划级一次审批）。

    - 作用域边界：只有 tools/ops 里声明过的动作工具与 op 才在 scope 内；app 记目标应用。
    - 旧计划仍 active → 标 status=replaced（计划被替换即失效），再登记新计划。
    返回新记录（fail-open 返回 {}）。
    """
    try:
        st = store if isinstance(store, dict) else _PLANS
        now = _now(now)
        umo = str(umo or "")
        pid = str(plan_id or "")
        if not umo or not pid:
            return {}
        with _LOCK:
            old = st.get(umo)
            if isinstance(old, dict) and str(old.get("source") or "") == PLAN_SOURCE \
                    and str(old.get("status") or "") == "active":
                old = dict(old)
                old.update({"status": "replaced", "superseded": True,
                            "superseded_reason": "plan_replaced",
                            "completed_ts": now, "end_reason": "plan_replaced"})
                st[umo] = old
            rec = _plan_record(umo, pid, now, ttl, source)
            rec.update({
                "app": str(app or "")[:120],
                "allowed_tools": sorted({str(t) for t in (tools or ()) if t}),
                "allowed_ops": sorted({str(o) for o in (ops or ()) if o}),
                "step_count": int(step_count or 0),
                "evidence": str(evidence or "")[:200],
                "turn": str(turn or ""), "msg_id": str(msg_id or ""),
            })
            st[umo] = rec
            _prune_plans(st, now)
            return dict(rec)
    except Exception:  # noqa: BLE001
        return {}


def plan_scope_state(umo, *, now=None, store: dict = None) -> dict:
    """当前有效的计划授权（{} = 没有 active 计划）。过期即就地标 expired 并返回 {}。"""
    try:
        st = store if isinstance(store, dict) else _PLANS
        now = _now(now)
        key = str(umo or "")
        rec = st.get(key) or {}
        if not isinstance(rec, dict) or str(rec.get("source") or "") != PLAN_SOURCE:
            return {}
        if bool(rec.get("superseded")) or str(rec.get("status") or "") != "active":
            return {}
        if float(rec.get("expire_ts") or 0.0) <= now:
            rec = dict(rec)
            rec.update({"status": "expired", "superseded": True,
                        "end_reason": "ttl", "completed_ts": now})
            st[key] = rec
            return {}
        return dict(rec)
    except Exception:  # noqa: BLE001
        return {}


def plan_action_allowed(umo, plan_id, tool_name, *, op: str = "", now=None,
                        store: dict = None) -> dict:
    """计划作用域判定：{"allowed": bool, "reason": ...}。

    scope 外（计划 id 不符 / 工具未声明 / op 未声明）一律 allowed=False（调用方回到请示）。
    """
    try:
        plan = plan_scope_state(umo, now=now, store=store)
        if not plan:
            return {"allowed": False, "reason": "no_active_plan"}
        if str(plan_id or "") != str(plan.get("plan_id") or ""):
            return {"allowed": False, "reason": "plan_mismatch"}
        name = str(tool_name or "")
        if name not in (plan.get("allowed_tools") or []):
            return {"allowed": False, "reason": "tool_out_of_plan"}
        ops = plan.get("allowed_ops") or []
        if op and ops and str(op) not in ops:
            return {"allowed": False, "reason": "op_out_of_plan"}
        return {"allowed": True, "reason": "in_plan", "plan": plan}
    except Exception:  # noqa: BLE001
        return {"allowed": False, "reason": "error"}


def complete_plan_scope(umo, plan_id="", *, why: str = "completed", now=None,
                        store: dict = None) -> bool:
    """计划完成/失败结束 → 授权失效（不删除记录，保留审计）。返回是否真的结束了 active 计划。"""
    try:
        st = store if isinstance(store, dict) else _PLANS
        now = _now(now)
        key = str(umo or "")
        rec = st.get(key)
        if not isinstance(rec, dict) or str(rec.get("source") or "") != PLAN_SOURCE \
                or str(rec.get("status") or "") != "active":
            return False
        if plan_id and str(rec.get("plan_id") or "") != str(plan_id):
            return False
        rec = dict(rec)
        rec.update({"status": "completed", "superseded": True,
                    "end_reason": str(why or "completed"), "completed_ts": now})
        st[key] = rec
        return True
    except Exception:  # noqa: BLE001
        return False


def cancel_plan_scope(umo, *, why: str = "user_cancel", now=None,
                      store: dict = None) -> bool:
    """用户取消/叫停/换话题 → 计划授权失效（保留审计记录）。"""
    try:
        st = store if isinstance(store, dict) else _PLANS
        now = _now(now)
        key = str(umo or "")
        rec = st.get(key)
        if not isinstance(rec, dict) or str(rec.get("source") or "") != PLAN_SOURCE \
                or str(rec.get("status") or "") != "active":
            return False
        rec = dict(rec)
        rec.update({"status": "cancelled", "superseded": True,
                    "end_reason": str(why or "user_cancel"), "completed_ts": now})
        st[key] = rec
        return True
    except Exception:  # noqa: BLE001
        return False

def gate_tool(umo, tool_name, *, internal: bool = False, now=None,
              store: dict = None) -> str:
    """L3 工具级兜底（P2 接入点）：'' = 放行；非空 = 拒绝文案（调用方直接返回给模型）。

    只拦动作类 pc_*；只读类（pc_doctor/pc_sysinfo/pc_screen(action=look)/pc_screen(action=elements)）默认放行，
    内部续跑事件（internal=True）一律放行——绝不让既有 pc 任务因闸门失败。
    L1.5 待确认（pending_confirm）期间也一律不放行动作工具（auth fail-closed）。
    fail-open：任何异常返回 ''（放行）。
    """
    try:
        name = str(tool_name or "")
        if not name.startswith("pc_") or name in READONLY_TOOLS or internal:
            return ""
        if is_authorized(umo, now=now, store=store):
            return ""
        return "未授权：需要你明确让我操作电脑（本轮没有 pc 授权记录，已拒绝动作类工具）。"
    except Exception:  # noqa: BLE001
        return ""


def reset_for_tests(store: dict = None) -> dict:
    """drill：清空进程内状态并返回 store（可注入新 dict）。"""
    global _AUTH, _LAST_TOOL
    with _LOCK:
        _AUTH = store if isinstance(store, dict) else {}
        _LAST_TOOL = {}
        _MODE.clear()
        _PLANS.clear()
        return _AUTH


def status() -> dict:
    """诊断快照（drill / 排查用）。"""
    try:
        with _LOCK:
            return {"ok": True, "auth": {k: dict(v) for k, v in _AUTH.items()},
                    "last_tool": {k: dict(v) for k, v in _LAST_TOOL.items()},
                    "plans": {k: dict(v) for k, v in _PLANS.items()}}
    except Exception:  # noqa: BLE001
        return {"ok": False}


def seed_candidate(umo, *, understanding: str = "", word: str = "model_action",
                   now=None, store: dict = None) -> dict:
    """r65-A：模型自己发起动作工具请求时，为它登记一条候选理解（source=none），
    让 L1.5 二次确认闸有东西可问。只登记候选，绝不授权（授权必须来自用户确认）。"""
    try:
        st = store if isinstance(store, dict) else _AUTH
        now = _now(now)
        umo = str(umo or "")
        if not umo:
            return {}
        cur = st.get(umo) or {}
        rec = {"umo": umo, "source": "none", "candidate": str(word or "model_action"),
               "candidate_ts": now, "ts": now,
               "understanding": str(understanding or "")[:500],
               "evidence": str(understanding or "")[:80],
               "word": str(word or "model_action"),
               "turn": str(cur.get("turn") or ""), "msg_id": str(cur.get("msg_id") or ""),
               "superseded": False, "mode": str(cur.get("mode") or "")}
        st[umo] = rec
        _prune(st, now)
        return dict(rec)
    except Exception:  # noqa: BLE001
        return {}

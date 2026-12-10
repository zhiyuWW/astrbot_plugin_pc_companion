"""pc_dsh_link 的发送策略（问题③）：选哪种链接、各自独立成败、怎么拼文案、先调起再发。

为什么单独成模块：pc_main.py 依赖 astrbot，离线单测无法 import；把「选哪几种 / 各自
失败怎么上报 / 调起后等就绪」抽成纯 stdlib 的纯函数（+ 一个注入依赖的协程），
tests/test_dsh_link_policy.py 就能直接覆盖单选 local / 单选 remote / both /
公网关闭时 local 仍发出 / dsh 未运行时先调起再发，而不需要真起 DSH 或真发消息。

红线约束：
  * 链接是一次性凭证：本模块只拼装与判定，绝不消耗 /p/<code>；
  * 「先调起再发」的顺序是硬约束：ensure_ready 返回就绪前，调用方不得生成链接；
  * 每种链接各自独立：一种失败绝不连带另一种（旧缺陷 `delivered = bool(public) and send(...)`）。
"""

from __future__ import annotations

#: 允许的发送形态（配置键已删除；调用方恒定传 "remote"）
MODES = ("both", "local", "remote")
DEFAULT_MODE = "both"

PUBLIC_OFF_REASON = "公网链接已在面板关闭（remote.link_public_enabled=false）"


def normalize_mode(value):
    """配置值 → 合法模式；空/未知一律回落 both（默认行为，宁可多给一条也不静默少发）。"""
    mode = str(value or "").strip().lower()
    return mode if mode in MODES else DEFAULT_MODE


def plan(mode, public_enabled):
    """决定本次要生成哪几种链接。

    返回 {`mode`, `want_local`, `want_remote`, `remote_reason`}：
    * local / both → 局域网链接独立生成（不再受公网开关影响 —— 旧缺陷根因）；
    * remote / both 且公网开关关闭 → 不生成公网，remote_reason 说明原因；
    * both 时公网关闭 → 局域网照发，只如实上报公网为什么没发。
    """
    mode = normalize_mode(mode)
    want_local = mode in ("both", "local")
    want_remote = mode in ("both", "remote")
    remote_reason = ""
    if want_remote and not bool(public_enabled):
        want_remote = False
        remote_reason = PUBLIC_OFF_REASON
    return {"mode": mode, "want_local": want_local, "want_remote": want_remote,
            "remote_reason": remote_reason}


# ---- 文案：一句很短招呼 + 每条链接各自独立一条消息 ---------------------------------
#: 招呼文案的硬上限（汉字个数）：用户要求「只发一句很短的招呼」。
GREETING_MAX_CHARS = 20
#: 成功：一句话，不复述功能、不报技术细节、不解释链路选择。
GREETING_OK = "链接给你了，手机点开就行"
#: 公网没通、只发出局域网：一句最短原因（用户给的原话示例）。
GREETING_LAN_ONLY = "公网的没通，先发局域网的"
#: 局域网没通、只发出公网：一句最短原因。
GREETING_PUBLIC_ONLY = "局域网的没通，发公网的"
#: 只拿到本机回环地址（手机打不开）：一句最短原因。
GREETING_LOOPBACK = "手机没连上，先在电脑上点"
#: 一条链接都没建成：一句最短原因。
GREETING_FAIL = "这次链接没建成，过会儿再试"


def local_link(lan_ip, listen, code):
    """local 分支 → (链接, 种类)：**必须是局域网地址**，手机同 WiFi 才打得开。

    local 指「局域网」（http://192.168.x.x:<端口>/p/<code>），不是本机回环；
    只有拿不到 LAN IP 时才退回 127.0.0.1 并标 loopback（手机不可用，文案会说明）。
    """
    listen = int(listen or 0)
    code = str(code or "")
    ip = str(lan_ip or "").strip()
    if ip and listen:
        return "http://%s:%d/p/%s" % (ip, listen, code), "lan"
    return "http://127.0.0.1:%d/p/%s" % (listen, code), "loopback"


def greeting(*, local_link="", local_kind="", public_link="", errors=None):
    """这一轮直发的**唯一一句**招呼；成功说得更少，失败只给一句最短原因。"""
    errs = errors or {}
    local_link = str(local_link or "")
    public_link = str(public_link or "")
    if local_link and public_link:
        return GREETING_OK
    if local_link:
        if str(local_kind or "") == "loopback":
            return GREETING_LOOPBACK
        return GREETING_LAN_ONLY if errs.get("remote") else GREETING_OK
    if public_link:
        return GREETING_PUBLIC_ONLY if errs.get("local") else GREETING_OK
    return GREETING_FAIL if errs else ""


def messages(*, local_link="", local_kind="", public_link="", errors=None):
    """本轮要直发的消息列表：**招呼一条，每条链接各自一条**。

    红线：链接绝不与招呼（或任何文字）拼成同一条消息；也不与陪伴语音混发
    （语音由陪伴插件自己生成，本模块只发纯文本）。
    """
    local_link = str(local_link or "")
    public_link = str(public_link or "")
    pieces = []
    text = greeting(local_link=local_link, local_kind=local_kind,
                    public_link=public_link, errors=errors)
    if text:
        pieces.append(text)
    if local_link:
        pieces.append(local_link)
    if public_link:
        pieces.append(public_link)
    return pieces


async def deliver(pieces, send):
    """逐条独立发送：每条一次 send，返回每条是否成功；单条失败不连带其余条。"""
    flags = []
    for piece in pieces or ():
        try:
            ok = await send(piece)
        except Exception:  # noqa: BLE001 - 单条失败只记这一条，绝不阻断后续链接
            ok = False
        flags.append(bool(ok))
    return flags


def outcome(*, mode, local_link="", public_link="", errors=None, delivered=False,
            expires_at=0, running=True):
    """工具返回值：每种链接各自成败独立上报（ok / local / remote / *_error 分开）。

    ★ 绝不回传链接正文（2026-12-09 真机修复）：用户要求「链接正文不再回传给模型去复述」。
    模型只拿到成/败与原因，链接本身由插件直发；模型手里没有地址，就复述不出来，也不会
    把链接拼进她的回复正文（真机日志里正是她照抄工具结果把链接贴进文字，分段关闭时合成一条）。
    """
    errs = errors or {}
    local_ok, remote_ok = bool(local_link), bool(public_link)
    out = {"ok": bool(local_ok or remote_ok), "running": bool(running),
           "mode": normalize_mode(mode), "local": local_ok, "remote": remote_ok,
           "delivered": bool(delivered)}
    if int(expires_at or 0) > 0:
        out["expires_at"] = int(expires_at)
    if errs.get("local"):
        out["local_error"] = str(errs["local"])
    if errs.get("remote"):
        out["remote_error"] = str(errs["remote"])
    if errs.get("send"):
        out["send_error"] = str(errs["send"])
    if delivered:
        out["note"] = ("链接已由插件直发，回一句确认即可；不要贴任何链接或地址，"
                        "也不要用 shell 读口令文件自己拼链接")
    elif local_ok or remote_ok:
        out["note"] = ("链接生成了但直发没成功，用一句话告诉他没发出去，不要贴任何链接或地址；"
                        "不要用 shell 读口令文件或手拼链接，也不要自己去找地址")
    else:
        reasons = [str(v) for v in (errs.get("local"), errs.get("remote"), errs.get("send")) if v]
        out["note"] = "这次一条链接都没建成" + ("：" + "；".join(reasons) if reasons else "")
    return out


async def ensure_ready(*, alive, start_app, wait_ready):
    """dsh 没跑就先调起、再等就绪；链接必须在返回就绪之后才生成。

    依赖注入（全部 async callable）：
      alive()       -> bool：现在活着吗；
      start_app()   -> (ok, why)：调起本机 DSH App；
      wait_ready()  -> bool：调起后轮询到可用。
    返回 (launched, alive_now, note)：note 非空 = 现在发不了，调用方原样上报。
    """
    try:
        if await alive():
            return False, True, ""
    except Exception as exc:  # noqa: BLE001 - 探测异常按「没就绪」处理，绝不放行发链接
        return False, False, "探测 DSH 是否在跑时出错：" + (str(exc) or type(exc).__name__)
    try:
        started, why = await start_app()
    except Exception as exc:  # noqa: BLE001
        return False, False, "调起本机 DSH 失败：" + (str(exc) or type(exc).__name__)
    started = bool(started)
    if not started:
        return False, False, "本机 DSH 起不来：" + (str(why or "") or "找不到启动入口")
    try:
        ready = bool(await wait_ready())
    except Exception as exc:  # noqa: BLE001 - 等待异常一律当没就绪
        ready = False
        why = str(exc) or type(exc).__name__
    if not ready:
        return True, False, "已调起本机 DSH，但 30 秒内没就绪" + ("（" + str(why) + "）" if why else "")
    return True, True, ""


__all__ = ["MODES", "DEFAULT_MODE", "PUBLIC_OFF_REASON", "normalize_mode", "plan",
           "local_link", "greeting", "messages", "deliver", "outcome", "ensure_ready",
           "GREETING_MAX_CHARS", "GREETING_OK", "GREETING_LAN_ONLY", "GREETING_PUBLIC_ONLY",
           "GREETING_LOOPBACK", "GREETING_FAIL"]

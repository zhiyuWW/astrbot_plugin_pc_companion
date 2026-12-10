"""cua/dsh_link_state.py — 「刚发过 DSH 链接」状态（纯内存：只记账，不发消息）。

为什么要有：用户要链接时，模型若不知道刚才已经发过，就会再调一次 pc_dsh_link；多一次
工具调用 = 多一轮 LLM 请求 + 整段超大上下文重发，这才是真正的 token 消耗。本模块只回答
一句话：**这条会话现在有没有一条还没过期的链接**，由 main.py 的 on_llm_request 钩子注入
system_prompt（照 shigejiba/cover_progress.py 的做法：模块只存状态、插件不发消息）。

红线：
  * 纯内存、绝不落盘：链接是一次性凭证，过期与重载后一律不认；
  * describe() 只返回一行中文（≤60 字），不加标题块 —— 注入文本本身就是成本；
  * 任何异常都在内部吞掉：状态模块绝不影响对话主链。
"""

from __future__ import annotations

import time


try:  # 面板注入文本读取（本仓 pc_plugin/panel_text；纯 stdlib、import 期零 I/O）
    from . import panel_text as _panel_text
except Exception:  # noqa: BLE001 - 面板文本不可用时一律用内置默认
    _panel_text = None

# 会话键 → {"url", "sent_at", "expires_ts"}；url 只留作凭证记录，绝不注入、不打印。
_STATE = {}

#: 没有有效链接时注入的指令（2026-12-09 真机修复：/new 换会话后模型靠上下文里
#: 残留的 shell 做法去读 phone-gateway.json 拼 8765 链接，拼不出就干说「没蹦出链接」）。
#: 这里显式点名唯一入口 + 禁止自拼，冷启动（/new）也照此执行。
_NO_LINK = ("现在没有有效链接。要发链接时：调用一次 pc_dsh_link，它会调起服务并自己"
            "直发给他；禁止用 shell 读 phone-gateway.json、禁止自己拼 :8765 链接；"
            "工具结果不含链接正文，回复里不要贴任何地址")




def _no_link_text() -> str:
    """没有有效链接时注入的那句（voice_guard.no_link_text 优先；空/读失败=_NO_LINK）。"""
    try:
        if _panel_text is not None:
            value = _panel_text.get_text("no_link_text")
            if value:
                return value
    except Exception:  # noqa: BLE001
        pass
    return _NO_LINK


def clamp_public_ttl_minutes(value, default: int = 120) -> int:
    """外部（公网）链接有效期钳制：硬上限 120 分钟。

    面板可以改小，但不能超过 120；配置文件被手改成 1440/9999 时运行时一律按 120 走。
    非法值回默认，下限 1（面板 min=1）。
    """
    try:
        ttl = int(value)
    except (TypeError, ValueError):
        ttl = int(default)
    return max(1, min(120, ttl))


def clamp_lan_ttl_minutes(value, default: int = 0) -> int:
    """局域网链接有效期：0 = 不限期（长期有效）；正数分钟，硬上限 525600（365 天）。"""
    try:
        ttl = int(value)
    except (TypeError, ValueError):
        ttl = int(default)
    return max(0, min(525600, ttl))


def record_sent(url: str, expires_ts: float, session: str) -> None:
    """记下「刚把这条链接发给了这条会话」。记账失败静默，绝不影响已经发出去的消息。"""
    try:
        key = str(session or "").strip() or "global"
        _STATE.clear()  # 只留最近一条：别的会话的旧链接留着只会误导模型
        _STATE[key] = {"url": str(url or ""), "sent_at": time.time(),
                       "expires_ts": float(expires_ts or 0.0)}
    except Exception:  # noqa: BLE001 - 记账失败绝不影响发送
        pass


#: 冷启动硬约束：无论面板文案怎么改，都追加这句唯一入口/禁止自拼的指令。
#: 面板文案（panel_text.no_link_text）可被用户覆盖，覆盖后不能把「调 pc_dsh_link」
#: 这条程序性记忆一起覆盖掉 —— /new 后的失败正是缺这条。
COLD_START_NOTE = "；发链接只调用 pc_dsh_link，禁止用 shell 读 phone-gateway.json 或自己拼 :8765 链接"


def describe(session: str) -> str:
    """注入 system_prompt 的一行状态；没有有效链接时给「什么时候该发」的提示。"""
    try:
        key = str(session or "").strip() or "global"
        rec = _STATE.get(key)
        now = time.time()
        if rec is not None and float(rec["expires_ts"]) > now:
            age = max(1, int((now - float(rec["sent_at"])) // 60))
            left = max(1, int((float(rec["expires_ts"]) - now) // 60))
            return (f"你 {age} 分钟前已把 DSH 远程链接发给对方，"
                    f"约剩 {left} 分钟有效，没到期就别重发" + COLD_START_NOTE)
        if rec is not None:  # 防御性过期：到点就丢，宁可说没有也别让模型以为还能用
            _STATE.pop(key, None)
    except Exception:  # noqa: BLE001 - 状态读失败按「没有链接」处理
        pass
    return _no_link_text() + COLD_START_NOTE


def clear() -> None:
    """清空（重载/停用语义；纯内存本来也会丢，显式清只为不留过期凭证）。"""
    _STATE.clear()

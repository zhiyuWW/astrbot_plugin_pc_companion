"""宿主边界垫片（P4b）：pc_plugin 内唯一允许被注入 AstrBot 符号的地方。

本模块自身是纯 stdlib（不 import astrbot）。真 AstrBot 类由 main.py（唯一宿主入口）在启动时
通过 install() 注入；离线/单测环境用降级实现，import 期零副作用。
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from .log import get_logger

logger = get_logger(__name__)


class _FallbackStar:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass


class _FallbackObject:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._args = args
        self._kwargs = kwargs


Star = _FallbackStar
Context = _FallbackObject
AstrMessageEvent = _FallbackObject
AstrBotConfig = _FallbackObject
MessageChain = _FallbackObject
Plain = _FallbackObject
Image = _FallbackObject
AstrBotMessage = _FallbackObject
MessageMember = _FallbackObject
MessageSession = _FallbackObject
PlatformMetadata = _FallbackObject
ProviderRequest = _FallbackObject
sp = None
llm_tools = None
star_handlers_registry = None


def note_direct(umo: str, kind: str = "", **kwargs: Any) -> None:
    """源 voice_out.outbound.note_direct 的降级：P4b 不写生活插件事实总线。"""
    return None


def record_enabled() -> bool:
    return False


async def try_event_send_recorded(event: Any, chain: Any, tag: str = "", kind: str = "",
                                text: str = "") -> Any:
    """把一条消息挂到本回合出站结果（callable event.send 优先）。

    ★ 2026-12-09 真机缺陷（三处，都由本函数修掉）：
      1) pc_main 按 (event, chain, tag, kind=, text=) 调用，本函数原先只有前四个参数
         ⇒ 每次必抛 TypeError（被上层 except 吞掉，直发通道形同虚设）；
      2) pc_main 传进来的 chain 是 str，event.send 要的是 MessageChain ⇒ 真 AstrBot 里
         会直接抛错。现在用注入的 MessageChain/Plain 现场组装；拿不到宿主符号时返回 None
         （调用方回退 context.send_message）；
      3) event.send 成功时返回 None（AstrBot 不保证有返回值），原样返回会被当成失败。
         这里统一返回 True；只有「没有 event.send」才返回 None。

    真机证据（backend.log 23:54:59.292）：两次「链接直发失败，退回模型转述：
    PCControlPlugin object has no attribute context」—— event.send 通道先失效，
    兜底通道又因 self.context 缺失而 AttributeError，最终 delivered=false，
    模型只能自己去 shell 里手拼链接（用户报的缺陷③）。
    """
    fn = getattr(event, "send", None)
    if not callable(fn):
        return None
    payload = chain
    if isinstance(chain, str):
        payload = _build_text_chain(chain)
        if payload is None:
            return None  # 没有宿主符号 ⇒ 让调用方回退 context.send_message
    await fn(payload)
    return True


def _build_text_chain(text: str) -> Any:
    """用注入的真 MessageChain/Plain 组一条纯文本链；宿主符号不可用时返回 None。"""
    try:
        return MessageChain(chain=[Plain(text=str(text))])
    except Exception:  # noqa: BLE001 - 组装失败交给调用方兜底
        return None


class _FilterShim:
    """AstrBot filter 的降级：装饰器原样返回函数（本插件工具注册走 port）。"""

    @staticmethod
    def llm_tool(*args: Any, **kwargs: Any):
        def _decorator(fn):
            return fn
        return _decorator

    @staticmethod
    def on_llm_request(*args: Any, **kwargs: Any):
        def _decorator(fn):
            return fn
        return _decorator

    def __getattr__(self, name: str):
        def _decorator(*args: Any, **kwargs: Any):
            def _inner(fn):
                return fn
            return _inner
        return _decorator


filter = _FilterShim()


class _Sender:
    def __init__(self, user_id: str = "") -> None:
        self.user_id = user_id


class _MessageObj:
    def __init__(self, user_id: str = "", group_id: str = "") -> None:
        self.sender = _Sender(user_id)
        self.group_id = group_id
        self.message_id = ""


class ShimEvent:
    """execute() 内构造的最小事件：只提供源工具实际用到的属性 + get_extra。"""

    def __init__(self, *, umo: str = "", user_id: str = "", group_id: str = "",
                 extra: Optional[dict] = None, sender: Any = None) -> None:
        self.unified_msg_origin = str(umo or "")
        self.message_obj = _MessageObj(str(user_id or ""), str(group_id or ""))
        self.message_id = ""
        self._extra = dict(extra or {})
        self._sender = sender

    def get_group_id(self) -> str:
        return str(getattr(self.message_obj, "group_id", "") or "")

    def get_extra(self, key: str = "", default: Any = None) -> Any:
        return self._extra.get(key, default)

    def chain_result(self, chain: Any) -> Any:
        return chain

    async def send(self, chain: Any) -> Any:
        sender = self._sender or make_event_sender
        if sender is None:
            return None
        return await sender(self.unified_msg_origin, chain)


#: main.py 注入：(context_dict, request) -> 事件对象
make_event = None
#: main.py 注入：async (umo, chain) -> Any（AstrBot context.send_message 包装）
make_event_sender = None


def umo_from_context(context: Any) -> str:
    """从 native 请求的 context 里还原 AstrBot unified_msg_origin。

    证据（陪伴源码只读核对）：
    - native 请求的 context = asdict(TaskContext)，只有 actor/role_binding/audience
      （companion_v2/capabilities/native.py:137-143；execution/models.py:100-104）——**没有 umo 字段**；
      origin_key 是 TaskContext.key 的 sha256 摘要（models.py:112-120），**不是** umo。
    - 私聊 scope 由 ScopeRef(installation_id, platform_id, PRIVATE, sender, bot_id, login, cid,
      session_id) 构造（companion_v2/adapters/astrbot/native.py:1084）；
      umo 的官方还原式是 f"{platform_id}:FriendMessage:{session_id}"（native.py:668-669），
      并在 native.py:957-961 / :1011 用 event.unified_msg_origin 双向校验。
    ⇒ 只在 kind=private 且 platform、session_id 都非空时还原；任何字段缺失返回 ""（调用方必须
      按「拿不到 umo 就不发消息 + 记日志」处理，绝不伪造）。
    """
    try:
        ctx = context if isinstance(context, Mapping) else {}
        audience = ctx.get("audience") if isinstance(ctx.get("audience"), Mapping) else {}
        scope = audience.get("scope") if isinstance(audience.get("scope"), Mapping) else {}
        if not scope and isinstance(ctx.get("scope"), Mapping):
            scope = ctx["scope"]
        kind = str(scope.get("kind") or "").strip()
        platform = str(scope.get("platform") or "").strip()
        session_id = str(scope.get("session_id") or "").strip()
        if kind != "private" or not platform or not session_id:
            return ""
        return platform + ":FriendMessage:" + session_id
    except Exception:  # noqa: BLE001 - 上下文畸形按「拿不到 umo」
        return ""


def build_event(context: Any, request: Any) -> Any:
    """把 native 请求的 context 字段变成源工具期待的事件对象（fail-safe）。"""
    try:
        if callable(make_event):
            return make_event(context, request)
    except Exception:  # noqa: BLE001
        logger.warning("[host_shim] make_event failed", exc_info=True)
    ctx = context if isinstance(context, dict) else {}
    audience = ctx.get("audience") if isinstance(ctx.get("audience"), dict) else {}
    scope = audience.get("scope") if isinstance(audience.get("scope"), dict) else {}
    actor = ctx.get("actor") if isinstance(ctx.get("actor"), dict) else {}
    # actor = ResolvedIdentity：SubjectRef 在 actor["subject"] 里（execution/models.py:138-148 /
    # foundation/refs.py: SubjectRef(installation_id, kind, subject_id)）——subject_id 就是发送者 id。
    subject = actor.get("subject") if isinstance(actor.get("subject"), dict) else {}
    user_id = str(subject.get("subject_id") or actor.get("subject_id")
                  or actor.get("id") or ctx.get("user_id") or "")
    group_id = str(scope.get("group_id") or ctx.get("group_id") or "")
    # ★ origin_key 是 TaskContext 摘要、不是 umo（native.py:137-143）；绝不拿它冒充 umo。
    umo = str(ctx.get("unified_msg_origin") or ctx.get("umo") or "") or umo_from_context(ctx)
    return ShimEvent(umo=umo, user_id=user_id, group_id=group_id, extra=ctx.get("extra") or {})


def install(**kwargs: Any) -> None:
    """main.py 启动时注入真 AstrBot 符号（未给的保持降级实现）。"""
    g = globals()
    for name, value in kwargs.items():
        if value is not None:
            g[name] = value


__all__ = ["logger", "filter", "install", "build_event", "umo_from_context", "ShimEvent",
           "note_direct", "record_enabled", "try_event_send_recorded"]

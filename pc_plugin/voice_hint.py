"""T3'：PC 操作期间的语音让路 —— 只注入「本轮临时提示」，不再改任何代码。

背景（用户口径）：旧实现 pc_plugin/voice_patch.py 用 in-process monkeypatch 包装陪伴插件的
prepare_core_reply_voice_message，把 prepared["voice_reply_policy"] 置 None 来跳过 TTS。
用户明确否掉这种「改代码」的方式：「只需要告诉她这轮不要发语音就可以，注入方式是临时块，
不进记忆，参考人格插件」。故本模块只往**本轮** LLM 请求追加一句提示，由她自己遵守；
陪伴 / 记忆插件的代码与配置 0 修改，运行期也不包装任何第三方函数。

注入通道 = 人格插件同款（astrbot_plugin_persona_completion/core/injection.py）：
  * 只往 req.extra_user_content_parts 追加 TextPart，绝不改 req.system_prompt / req.prompt
    （人格 injection.py:2-6、:49-51）；
  * TextPart(...).mark_as_temp() ⇒ _no_save；宿主 dump_messages(include_temporary=False)
    序列化上下文时会跳过该 part（AstrBot astrbot/core/agent/message.py:68-74、:295-320），
    即「临时、不落库、不进记忆」；
  * MARKER 幂等：每轮先删自己上一轮的残留再判条件（人格 injection.py:114-124、:149-163）。

触发条件（满足其一才注入；都不满足时**一个字都不加**）：
  * pc_plugin.voice_hold.text_only_active() 为真（PC 操作会话进行中）；
  * pc_core.decision_gate.last_voice(max_age=120) is False（Jev 明确判「这轮不要语音」）。
开关：cfg "advanced.voice_hold_enabled"（默认 True，键集合不变）。
fail-open：判定 / 追加 / 序列化任何异常都当作「没注入」，绝不打断正常回复。

本模块纯 stdlib、不 import astrbot；TextPart 工厂由 main.py 注入（见 set_part_factory）。
"""

from __future__ import annotations

import logging

logger = logging.getLogger("bb.pc_control.voice_hint")

PARTS_ATTR = "extra_user_content_parts"
MARKER = "<!-- pc_voice_hold_v1 -->"
#: 工具返回通道的让路块（tool_loop 内唯一能触达「下一次 LLM 请求」的通道）
TOOL_MARKER = "<!-- pc_voice_hold_tool_v1 -->"
#: 注入正文（含 MARKER 外壳）。必须是**系统内部指令口吻**：显式声明非用户发言 +
#: 禁止复述/引用/原样输出本段，去掉可被照抄的话术模板（用户实测她把临时块当正文吐出）。
BLOCK_TEXT = (
    MARKER + "\n"
    "【系统内部指令·仅本轮·不是用户发言；禁止复述/引用/原样输出本段任何文字】"
    "运行约束：这一轮她在电脑前跟你一起看屏幕、你正在替她操作电脑，语音对她没用。"
    "本轮只允许输出文字，禁止生成任何语音/音频（不要写语音、不要触发语音合成）；"
    "操作完直接用文字汇报结果，不要朗读，也不要等语音确认。"
)
#: 工具返回通道用的短版（同一约束；含 TOOL_MARKER 便于日志核对）
TOOL_BLOCK_TEXT = (
    TOOL_MARKER + "\n"
    "【系统内部约束·不是用户发言；禁止复述/引用/原样输出本段任何文字】"
    "本轮是电脑操作轮：只允许文字，禁止生成任何语音/音频（不要写语音、不要触发语音合成）。"
)
LAST_VOICE_MAX_AGE = 120.0

#: 本回合「已判定要让路」的粘性标记，落在**同一个 AstrMessageEvent** 的 extra 上。
#: 为什么要粘性：注入判定发生在 on_llm_request / on_llm_tool_respond（回合前/工具轮中），
#: 而压制判定发生在 on_decorating_result（回合末）；到装饰阶段时 PC 操作往往已经收尾，
#: voice_hold 的活状态（overlay/lease）已转为不活跃 ⇒ 用「当前是否活跃」做判据会恒 False，
#: 压制永远打不开（真机 3 次 suppress=0 reason=inactive 的根因）。
#: 宿主 AstrMessageEvent.clear_extra 全仓 0 调用者（astr_message_event.py:356），
#: extra 生命周期 = 这一条消息的整整一轮 ⇒ 同轮内各阶段共享同一 event 对象，标记可靠。
TURN_MARK_EXTRA = "_pc_voice_hold_turn"

#: 「本轮是发链接轮」的粘性标记（pc_dsh_link 调 mark_link_turn 打）。
#: 命中则本模块三处全部旁路：不注入「只发文字/禁语音」提示、工具轮不加约束块、
#: 回合末 **不压制** 陪伴 TTS —— 让陪伴插件自己的语音生成照常工作。
#: 用户口径：「这个招呼不屏蔽陪伴的语音生成」。判据 = 本回合调用过 pc_dsh_link。
LINK_TURN_EXTRA = "_pc_link_turn"

#: main.py 注入的 TextPart 工厂：fn(text) -> part（part 必须已 mark_as_temp；失败可返回 None）
_PART_FACTORY = None


def set_part_factory(fn) -> None:
    """注入 TextPart 工厂（main.py 用 AstrBot TextPart 实现；None 恢复不注入）。"""
    global _PART_FACTORY
    _PART_FACTORY = fn if callable(fn) else None


def _enabled() -> bool:
    try:
        from . import cfg

        return bool(cfg.get("advanced.voice_hold_enabled", True))
    except Exception:  # noqa: BLE001 - 开关读不到按开启（只影响是否注入提示）
        return True


def _pc_active() -> bool:
    """PC 操作会话是否进行中（voice_hold.text_only_active 的唯一信号源；异常按不活跃）。"""
    try:
        from . import voice_hold

        return bool(voice_hold.text_only_active())
    except Exception:  # noqa: BLE001 - 组件不可用按不活跃
        return False


def _jev_says_no_voice() -> bool:
    """Jev 最近一次判定是否**明确**为 False（None=不确定，不干预）。"""
    try:
        from pc_core import decision_gate

        return decision_gate.last_voice(max_age=LAST_VOICE_MAX_AGE) is False
    except Exception:  # noqa: BLE001 - 判定不可用按不干预
        return False


def hold_active() -> bool:
    """本轮是否应注入「只发文字」提示；判定失败一律 False（保持原语音行为）。"""
    try:
        return bool(_pc_active() or _jev_says_no_voice())
    except Exception:  # noqa: BLE001
        return False


def mark_turn(event) -> None:
    """把「本回合让路」写到 event extra（粘性，供回合末的压制判据读）。fail-open。"""
    try:
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            setter(TURN_MARK_EXTRA, True)
    except Exception:  # noqa: BLE001 - 标记失败只降级为「按活状态判定」
        logger.debug("[pc_voice_hint] 回合标记失败（fail-open）", exc_info=True)


def turn_marked(event) -> bool:
    """本回合是否已被 inject_hint / tool_hint 判定为「要让路」。fail-open 返回 False。"""
    try:
        getter = getattr(event, "get_extra", None)
        if not callable(getter):
            return False
        return getter(TURN_MARK_EXTRA) is True
    except Exception:  # noqa: BLE001 - 读不到按未标记
        return False


def mark_link_turn(event) -> None:
    """把「本轮是发链接轮」写到 event extra（粘性、同轮各阶段共享同一 event）。fail-open。"""
    try:
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            setter(LINK_TURN_EXTRA, True)
    except Exception:  # noqa: BLE001 - 标记失败只降级为按活状态判定
        logger.debug("[pc_voice_hint] 链接轮标记失败（fail-open）", exc_info=True)


def link_turn(event) -> bool:
    """本轮是否是发链接轮（pc_dsh_link 打过标记）。fail-open 返回 False。"""
    try:
        getter = getattr(event, "get_extra", None)
        if not callable(getter):
            return False
        return getter(LINK_TURN_EXTRA) is True
    except Exception:  # noqa: BLE001 - 读不到按「不是链接轮」
        return False


def mark_link_delivered(event) -> None:
    """链接已由插件直发成功（本回合）→ 允许回合末摘掉模型自由文本。fail-open。"""
    try:
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            setter(LINK_DELIVERED_EXTRA, True)
    except Exception:  # noqa: BLE001
        logger.debug("[pc_link_strip] 直发成功标记失败（fail-open）", exc_info=True)


def link_delivered(event) -> bool:
    """本回合链接是否已由插件直发成功。fail-open 返回 False（宁可不摘文本）。"""
    try:
        getter = getattr(event, "get_extra", None)
        if not callable(getter):
            return False
        return getter(LINK_DELIVERED_EXTRA) is True
    except Exception:  # noqa: BLE001
        return False


def _part_text(part) -> str:
    text = getattr(part, "text", None)
    return text if isinstance(text, str) else ""


def _is_own_part(part) -> bool:
    """只有自己的块才删：文本 part 且含 MARKER。"""
    return _part_text(part).find(MARKER) >= 0


def remove_own_parts(req) -> int:
    """删除 extra_user_content_parts 中含 MARKER 的自有 part，返回删除数量（幂等）。"""
    try:
        parts = getattr(req, PARTS_ATTR, None)
        if not parts:
            return 0
        kept = [part for part in parts if not _is_own_part(part)]
        removed = len(parts) - len(kept)
        if not removed:
            return 0
        try:
            setattr(req, PARTS_ATTR, kept)
        except Exception:  # noqa: BLE001 - 极端情况下退化为原地清理
            del parts[:]
            parts.extend(kept)
        return removed
    except Exception:  # noqa: BLE001 - 清理失败不影响本轮回复
        return 0


def _get_parts(req):
    """取本轮 part 列表；属性缺失时尝试建一个（建不出来返回 None）。"""
    parts = getattr(req, PARTS_ATTR, None)
    if parts is not None:
        return parts
    try:
        parts = []
        setattr(req, PARTS_ATTR, parts)
        return parts
    except Exception:  # noqa: BLE001
        return None


def _log_decision(injected: bool, reason: str) -> None:
    """可观测性硬要求：每次决定都打一行（注入 / 跳过 + 原因码），fail-open。"""
    try:
        logger.info("[pc_voice_hint] inject=%d reason=%s", 1 if injected else 0, reason)
    except Exception:  # noqa: BLE001
        pass


def inject_hint(req, event=None) -> bool:
    """本轮需要让路则追加**恰好一个**临时提示块；返回是否真的注入了。全程 fail-open。

    每轮先删自有残留（同一请求被重复调用也不叠加），条件不成立时一个字都不加。
    每次决定都记一行 INFO（inject=1/0 reason=<原因码>），供 backend.log 直接核验。

    event 非空时，**判定命中即打本回合标记**（在 TextPart 注入成功与否之前）：
    压制判据要的是「本回合是否决定让路」，不是「TextPart 是否塞进去了」（无工厂时
    注入会失败，但让路意图仍然成立）。
    """
    try:
        remove_own_parts(req)
        if link_turn(event):
            _log_decision(False, "link_turn")  # 发链接轮：不注入「禁语音」约束
            return False
        if not _enabled():
            _log_decision(False, "disabled")
            return False
        if not hold_active():
            _log_decision(False, "not_active")
            return False
        mark_turn(event)  # 让路意图成立 ⇒ 回合末压制必须有据可依（与注入成败解耦）
        factory = _PART_FACTORY
        if not callable(factory):
            _log_decision(False, "no_factory")
            return False
        parts = _get_parts(req)
        if parts is None:
            _log_decision(False, "no_parts")
            return False
        if any(_part_text(part) == BLOCK_TEXT for part in parts):  # 同文本去重（防御）
            _log_decision(False, "dup")
            return False
        part = factory(BLOCK_TEXT)
        if part is None:
            _log_decision(False, "factory_none")
            return False
        parts.append(part)
        _log_decision(True, "overlay_or_jev")
        return True
    except Exception:  # noqa: BLE001 - 注入失败绝不打断主回复
        _log_decision(False, "error")
        logger.debug("[pc_voice_hint] 临时提示注入失败（fail-open，本轮照常回复）", exc_info=True)
        return False


#: 「本轮链接已由插件直发成功」的粘性标记（pc_dsh_link 直发成功后打）。
#: 只有它为 True 时回合末才清文本 —— 直发没成功时清文本等于这轮什么都不发（用户明确否掉）。
LINK_DELIVERED_EXTRA = "_pc_link_delivered"

#: 陪伴 V2 挂在 AstrMessageEvent extra 上的 core reply 上下文键（core_reply.py:24）。
#: prepared 是发送阶段读取的**同一个 dict 对象**（core_reply.py:1744 state.update(prepared=prepared)
#: → event.set_extra，main.py:1985 prepare_send 回调发送时读 state["prepared"]）。
CORE_REPLY_CONTEXT_EXTRA = "_companion_v2_core_reply_context"

#: 压制钩子在宿主 handler 表里的优先级。宿主 StarHandlerRegistry.append 按
#: -priority 升序排序（star_handler.py:26），即**数值越小越晚执行**；陪伴的
#: on_decorating_result 是 -1000000 / -1000001（陪伴 main.py:4140、:4185），
#: 必须排在它们之后才能覆盖它写好的 prepared。
VOICE_SUPPRESS_PRIORITY = -1000002

#: 链接轮「清空模型自由文本」钩子的宿主优先级。必须比陪伴的 -1000000/-1000001 **更小**
#: （数值越小越晚执行，见上面的排序说明），也必须晚于语音压制钩子：本钩子只摘文本 part，
#: 与语音压制互不依赖，但按「先压制、再摘文本」的固定顺序更易读。
LINK_STRIP_PRIORITY = VOICE_SUPPRESS_PRIORITY - 1


def _log_suppress(suppressed: bool, reason: str) -> None:
    """可观测性硬要求：每次决定都打一行 INFO（重载后可直接从 backend.log 核验）。"""
    try:
        logger.info("[pc_voice_suppress] suppress=%d reason=%s",
                    1 if suppressed else 0, reason)
    except Exception:  # noqa: BLE001 - 日志失败不影响回复
        pass


def suppress_companion_voice(event) -> bool:
    """PC 操作轮**硬压制**陪伴 TTS：把 prepared['voice_reply_policy'] 置 None。

    为什么有效：陪伴的 TTS 合成发生在**发送阶段**（core_reply_voice.py:1271
    prepare_core_reply_voice_message 由 core_reply.py:1399-1406 的 prepare_send 回调调用），
    它从 state['prepared'] 读 voice_reply_policy；prepared 是 event extra 上的同一 dict。
    因此在本钩子（ResultDecorateStage，stage_order: Process → ResultDecorate → Respond）
    里改这个键，发送时读到 None ⇒ 命中 core_reply_voice.py:1287-1298 的硬闸门直接 return，
    不合成、不生成 Record。反过来「删 Record」无效：Record 是发送时临时生成的（:686-717）。

    仅当 PC 操作轮活跃时动作；不活跃 / 上下文缺失 / 类型不符 / 任何异常一律 False
    且零副作用（不写 prepared），全程 fail-open。
    """
    try:
        # 链接轮旁路（用户口径：这个招呼不屏蔽陪伴的语音生成）：本回合调过 pc_dsh_link
        # ⇒ 绝不压制，prepared 原样保留，陪伴插件自己的 TTS 照常合成。必须放在最前，
        # 因为注入钩子可能在工具调用之前就已打了「让路」标记（那时还不可能知道会发链接）。
        if link_turn(event):
            _log_suppress(False, "link_turn")
            return False
        # 判据 = 「本回合决定让路」（inject_hint / tool_hint 打的粘性标记）
        #        or 「此刻 PC 仍活跃」（兜底：没有 turn 标记但活状态在，例如别的钩子路径）。
        # 为什么不能只留后者：装饰阶段 PC 回合常常已收尾，活状态恒 False ⇒ 压制恒不触发。
        marked = turn_marked(event)
        if not (marked or _pc_active()):
            _log_suppress(False, "inactive")
            return False
        getter = getattr(event, "get_extra", None)
        if not callable(getter):
            _log_suppress(False, "no_extra")
            return False
        core = getter(CORE_REPLY_CONTEXT_EXTRA)
        if not isinstance(core, dict):
            _log_suppress(False, "no_extra")
            return False
        prepared = core.get("prepared")
        if prepared is None:
            _log_suppress(False, "no_prepared")
            return False
        if not isinstance(prepared, dict):
            _log_suppress(False, "bad_type")
            return False
        prepared["voice_reply_policy"] = None
        # 与陪伴自己在 core_reply_voice.py:171-177 的写法一致：保留配置态策略，
        # 只压本轮的 per-turn policy。
        prepared.setdefault("configured_voice_reply_policy", None)
        _log_suppress(True, "turn_mark" if marked else "pc_active")
        return True
    except Exception:  # noqa: BLE001 - 压制失败绝不打断回复
        _log_suppress(False, "bad_type")
        logger.debug("[pc_voice_suppress] 压制异常（fail-open，本轮照常发送）", exc_info=True)
        return False


def _is_text_part(part) -> bool:
    """是否「纯文本」part：只摘 Plain/TextPart，绝不碰 Record(语音)/Image 等富媒体。

    判据用 duck-typing（不 import astrbot）：有字符串 text，且没有 file/url/path。
    AstrBot 的 Record 带 file/url；Plain 只有 text。任何属性异常一律当作「不是文本」
    （宁可不摘，绝不误删语音）。
    """
    try:
        text = getattr(part, "text", None)
        if not isinstance(text, str):
            return False
        return not any(getattr(part, name, None) for name in ("file", "url", "path"))
    except Exception:  # noqa: BLE001
        return False


def _log_strip(stripped: int, reason: str) -> None:
    try:
        logger.info("[pc_link_strip] strip=%d reason=%s", int(stripped), reason)
    except Exception:  # noqa: BLE001
        pass


def strip_link_turn_text(event) -> int:
    """链接轮硬闸门：清空本轮回复里的**文本 part**，只留语音/图片等非文本，返回摘掉的条数。

    为什么：链接由 pc_dsh_link 直发（一条招呼 + 每条链接各自一条），模型自由文本若保留，
    用户会再收到一条「招呼+诊断+链接」的大长条（真机 2026-12-09 23:55 复现：respond.stage
    只打印了一条把链接和诊断拼在一起的正文）。这里在本轮**文本装饰阶段**摘掉她写的正文，
    让这一轮只剩插件直发的那几条。

    只摘文本、不碰语音：Record 等富媒体 part 原样保留；语音压制在本钩子之前由
    suppress_companion_voice 决定（链接轮它直接返回 False，prepared 原样保留）。

    触发条件（三者同时满足，否则零副作用）：
      * 本回合调过 pc_dsh_link（link_turn）；
      * 链接确实直发成功（link_delivered；失败时不能摘，否则这轮什么都不发）；
      * 事件能拿到结果链且是 list。
    全程 fail-open：任何异常都返回 0 且不改结果链。
    """
    try:
        if not link_turn(event):
            _log_strip(0, "not_link_turn")
            return 0
        if not link_delivered(event):
            _log_strip(0, "not_delivered")
            return 0
        getter = getattr(event, "get_result", None)
        result = getter() if callable(getter) else None
        if result is None:
            _log_strip(0, "no_result")
            return 0
        chain = getattr(result, "chain", None)
        if not isinstance(chain, list):
            _log_strip(0, "no_chain")
            return 0
        kept = [part for part in chain if not _is_text_part(part)]
        removed = len(chain) - len(kept)
        if removed:
            result.chain = kept
            _log_strip(removed, "link_turn")
        else:
            _log_strip(0, "no_text")
        return removed
    except Exception:  # noqa: BLE001 - 摘文本失败绝不影响发送
        _log_strip(0, "error")
        logger.debug("[pc_link_strip] 摘文本异常（fail-open）", exc_info=True)
        return 0


def tool_hint(event=None) -> str:
    """tool_loop 内的让路通道：返回要追加到工具结果的约束块（空串=不注入）。

    为什么需要：AstrBot 的 OnLLMRequestEvent 只在 agent 跑起来**之前**派发一次
    （astrbot/core/astr_agent_runtime/main_agent/builder.py:237，先于 create_native_runner），
    on_llm_request 里的临时 part 进不了「工具轮之后才生成的那条最终回复」；on_llm_tool_respond
    是每个工具轮都会调、且返回值会拼进工具结果的唯一触达点。全程 fail-open。
    """
    try:
        if link_turn(event):
            _log_decision(False, "tool_link_turn")  # 发链接轮：工具轮也不加禁语音约束
            return ""
        if not _enabled():
            _log_decision(False, "tool_disabled")
            return ""
        if not hold_active():
            _log_decision(False, "tool_not_active")
            return ""
        mark_turn(event)  # 工具轮同样代表本轮要让路，供回合末压制读取
        _log_decision(True, "tool_inject")
        return TOOL_BLOCK_TEXT
    except Exception:  # noqa: BLE001
        _log_decision(False, "tool_error")
        return ""


__all__ = ["MARKER", "BLOCK_TEXT", "TOOL_MARKER", "TOOL_BLOCK_TEXT", "PARTS_ATTR",
           "CORE_REPLY_CONTEXT_EXTRA", "VOICE_SUPPRESS_PRIORITY", "LINK_STRIP_PRIORITY",
           "TURN_MARK_EXTRA", "LINK_TURN_EXTRA", "LINK_DELIVERED_EXTRA",
           "set_part_factory", "hold_active", "remove_own_parts",
           "mark_turn", "turn_marked", "mark_link_turn", "link_turn",
           "mark_link_delivered", "link_delivered", "strip_link_turn_text",
           "inject_hint", "tool_hint", "suppress_companion_voice"]

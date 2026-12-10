"""PC 操作轮硬压制陪伴 TTS（经 event extra 置 voice_reply_policy=None）的离线单测。

为什么走这条路径（宿主源码依据）：
  * 陪伴 TTS 在**发送阶段**才合成：core_reply_voice.py:1271 的
    prepare_core_reply_voice_message 由 core_reply.py:1399-1406 的 prepare_send 回调调用；
  * 唯一硬闸门 core_reply_voice.py:1287-1298：voice_reply_policy 不是 VoiceReplyPolicy
    就直接 return（只 strip 标记，完全不合成）；
  * prepared 是 event extra 上的同一 dict（core_reply.py:1744→:1767 event.set_extra；
    发送时 core_reply.py:1401 读 state["prepared"]）⇒ 在 on_decorating_result 里置 None 有效。

覆盖：不活跃不动 / 活跃且 prepared 正常 / extra 缺失 / prepared 非 dict /
get_extra 抛异常 / 无 get_extra 属性 / configured 已有值不被覆盖 / main 钩子接线。
不依赖真 AstrBot、不联网。
"""

from __future__ import annotations

import asyncio
import types
import unittest
from unittest import mock

from pc_plugin import voice_hint

CORE_KEY = "_companion_v2_core_reply_context"
_MISSING = object()


class _Event:
    """AstrMessageEvent 的最小桩：只需要 get_extra。"""

    def __init__(self, extra=_MISSING, raises=None):
        self._extra = extra
        self._raises = raises
        self.calls = []

    def get_extra(self, key):
        self.calls.append(key)
        if self._raises is not None:
            raise self._raises
        return self._extra


class _Policy:
    """VoiceReplyPolicy 的替身：哨兵对象，只验证身份。"""


def _core(policy=None, configured=_MISSING):
    prepared = {"voice_reply_policy": policy}
    if configured is not _MISSING:
        prepared["configured_voice_reply_policy"] = configured
    return {"prepared": prepared, "event_ref": "evt-1"}


class _Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(voice_hint, "_pc_active", return_value=False)
        self._pc = patcher.start()
        self.addCleanup(patcher.stop)

    def _log(self, cm):
        return [line for line in cm.output if "[pc_voice_suppress]" in line]


class SuppressCompanionVoiceTest(_Base):
    def test_inactive_leaves_prepared_untouched(self):
        """不活跃 → 零副作用：连 extra 都不读，policy 原样保留。"""
        policy = _Policy()
        core = _core(policy)
        event = _Event(core)
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.suppress_companion_voice(event))
        # 只读一次「回合标记」就返回，连陪伴上下文都不读
        # 链接轮旁路判据先读一次（新语义）：先看 LINK_TURN_EXTRA，再看待续回合标记
        self.assertEqual(event.calls, [voice_hint.LINK_TURN_EXTRA, voice_hint.TURN_MARK_EXTRA])
        self.assertIs(core["prepared"]["voice_reply_policy"], policy)
        self.assertNotIn("configured_voice_reply_policy", core["prepared"])
        self.assertTrue(any("suppress=0 reason=inactive" in line
                            for line in self._log(cm)), cm.output)

    def test_active_normal_sets_none_and_logs_pc_active(self):
        """活跃且 prepared 正常 → 置 None + configured 补 None + INFO reason=pc_active。"""
        policy = _Policy()
        core = _core(policy)
        event = _Event(core)
        self._pc.return_value = True
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertTrue(voice_hint.suppress_companion_voice(event))
        self.assertIsNone(core["prepared"]["voice_reply_policy"])
        self.assertIsNone(core["prepared"]["configured_voice_reply_policy"])
        self.assertEqual(event.calls, [voice_hint.LINK_TURN_EXTRA,
                                       voice_hint.TURN_MARK_EXTRA, CORE_KEY])
        self.assertTrue(any("suppress=1 reason=pc_active" in line
                            for line in self._log(cm)), cm.output)

    def test_active_keeps_existing_configured_policy(self):
        """configured_voice_reply_policy 已存在时 setdefault 不覆盖（与陪伴 :171-177 一致）。"""
        policy = _Policy()
        configured = _Policy()
        core = _core(policy, configured=configured)
        self._pc.return_value = True
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO"):
            self.assertTrue(voice_hint.suppress_companion_voice(_Event(core)))
        self.assertIsNone(core["prepared"]["voice_reply_policy"])
        self.assertIs(core["prepared"]["configured_voice_reply_policy"], configured)

    def test_extra_missing_returns_false(self):
        """event extra 上没有陪伴上下文 → False，reason=no_extra。"""
        self._pc.return_value = True
        event = _Event(None)
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.suppress_companion_voice(event))
        self.assertTrue(any("suppress=0 reason=no_extra" in line
                            for line in self._log(cm)), cm.output)

    def test_prepared_missing_returns_false(self):
        """extra 是 dict 但没有 prepared → False，reason=no_prepared。"""
        self._pc.return_value = True
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.suppress_companion_voice(_Event({})))
        self.assertTrue(any("suppress=0 reason=no_prepared" in line
                            for line in self._log(cm)), cm.output)

    def test_prepared_not_dict_returns_false(self):
        """prepared 非 dict → False，reason=bad_type，不抛。"""
        self._pc.return_value = True
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.suppress_companion_voice(
                _Event({"prepared": "not-a-dict"})))
        self.assertTrue(any("suppress=0 reason=bad_type" in line
                            for line in self._log(cm)), cm.output)

    def test_get_extra_raises_returns_false_without_raising(self):
        """get_extra 抛异常 → 吞掉返回 False（fail-open），reason=bad_type。"""
        self._pc.return_value = True
        event = _Event(raises=RuntimeError("boom"))
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.suppress_companion_voice(event))
        self.assertTrue(any("suppress=0 reason=bad_type" in line
                            for line in self._log(cm)), cm.output)

    def test_event_without_get_extra_returns_false(self):
        """事件对象连 get_extra 都没有 → False，不 AttributeError。"""
        self._pc.return_value = True
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.suppress_companion_voice(object()))
        self.assertTrue(any("suppress=0 reason=no_extra" in line
                            for line in self._log(cm)), cm.output)


class DecoratorRegistrationTest(unittest.TestCase):
    """钩子注册语义：必须带 priority=-1000002（晚于陪伴的 -1000000/-1000001）。"""

    def test_priority_kwarg_passed_to_host_decorator(self):
        import main
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)
            return lambda fn: fn

        fake_filter = types.SimpleNamespace(on_decorating_result=factory)
        with mock.patch.object(main, "HOST_AVAILABLE", True), \
                mock.patch.object(main, "_host_filter", fake_filter):
            main._decorating_result_decorator()(lambda event: None)
        self.assertEqual(calls, [{"priority": voice_hint.VOICE_SUPPRESS_PRIORITY}])
        self.assertEqual(voice_hint.VOICE_SUPPRESS_PRIORITY, -1000002)

    def test_priority_rejected_warns_and_falls_back_to_noarg(self):
        import main
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)
            if kwargs:
                raise TypeError("unexpected keyword argument 'priority'")
            return lambda fn: fn

        fake_filter = types.SimpleNamespace(on_decorating_result=factory)
        with mock.patch.object(main, "HOST_AVAILABLE", True), \
                mock.patch.object(main, "_host_filter", fake_filter), \
                self.assertLogs("astrbot_plugin_pc_companion", level="WARNING") as cm:
            main._decorating_result_decorator()(lambda event: None)
        self.assertEqual(calls, [{"priority": -1000002}, {}])
        self.assertTrue(any("不接受 priority" in line for line in cm.output), cm.output)

    def test_missing_host_decorator_skips_with_warning(self):
        import main
        with mock.patch.object(main, "HOST_AVAILABLE", True), \
                mock.patch.object(main, "_host_filter", types.SimpleNamespace()), \
                self.assertLogs("astrbot_plugin_pc_companion", level="WARNING") as cm:
            decorated = main._decorating_result_decorator()(lambda event: None)
        self.assertTrue(callable(decorated))
        self.assertTrue(any("缺少 filter.on_decorating_result" in line
                            for line in cm.output), cm.output)


class MainHookWiringTest(unittest.TestCase):
    def test_main_hook_delegates_to_voice_hint(self):
        """main.PcCompanionStar.on_decorating_result 必须把 event 交给压制函数（fail-open）。"""
        import main

        star = main.PcCompanionStar.__new__(main.PcCompanionStar)
        event = _Event(_core())
        with mock.patch.object(voice_hint, "suppress_companion_voice",
                               return_value=True) as spy:
            asyncio.run(star.on_decorating_result(event))
        spy.assert_called_once_with(event)

    def test_main_hook_swallows_exceptions(self):
        """压制函数抛异常时钩子不得让结果装饰阶段失败。"""
        import main

        star = main.PcCompanionStar.__new__(main.PcCompanionStar)
        with mock.patch.object(voice_hint, "suppress_companion_voice",
                               side_effect=RuntimeError("boom")):
            asyncio.run(star.on_decorating_result(_Event(_core())))  # 不抛即通过


class _MarkEvent:
    """带 set_extra/get_extra 的最小事件桩（模拟 AstrMessageEvent 的该对接口）。"""

    def __init__(self):
        self._extras = {}

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)


class _Part:
    def __init__(self, text):
        self.text = text


class _Req:
    def __init__(self):
        self.extra_user_content_parts = []


class TurnMarkTest(_Base):
    """粘性让路标记：注入判定 → 回合末压制判据（真机 suppress 恒 inactive 的修复点）。"""

    # --- 判据侧 -------------------------------------------------------
    def test_turn_mark_suppresses_even_when_pc_inactive(self):
        """活状态已收尾（_pc_active=False）但本回合有标记 ⇒ 仍压制，reason=turn_mark。"""
        policy = _Policy()
        core = _core(policy)
        event = _MarkEvent()
        event.set_extra(CORE_KEY, core)
        voice_hint.mark_turn(event)
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertTrue(voice_hint.suppress_companion_voice(event))
        self.assertIsNone(core["prepared"]["voice_reply_policy"])
        self.assertTrue(any("suppress=1 reason=turn_mark" in line
                            for line in self._log(cm)), cm.output)

    def test_no_mark_and_inactive_still_skips(self):
        """无标记 + 活状态 False ⇒ 不动作（非 PC 轮绝不压制）。"""
        core = _core(_Policy())
        event = _MarkEvent()
        event.set_extra(CORE_KEY, core)
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.suppress_companion_voice(event))
        self.assertIsNotNone(core["prepared"]["voice_reply_policy"])
        self.assertTrue(any("suppress=0 reason=inactive" in line
                            for line in self._log(cm)), cm.output)

    def test_mark_does_not_leak_across_events(self):
        """标记按 event 隔离：另一条消息的 event 读不到。"""
        e1, e2 = _MarkEvent(), _MarkEvent()
        voice_hint.mark_turn(e1)
        self.assertTrue(voice_hint.turn_marked(e1))
        self.assertFalse(voice_hint.turn_marked(e2))

    # --- 标记写入侧 ---------------------------------------------------
    def test_inject_hint_marks_turn_on_hit(self):
        """inject_hint 判定命中 ⇒ 在同一 event 上打标记（与 TextPart 注入成败解耦）。"""
        voice_hint.set_part_factory(lambda text: _Part(text))
        self.addCleanup(voice_hint.set_part_factory, None)
        event = _MarkEvent()
        with mock.patch.object(voice_hint, "hold_active", return_value=True):
            self.assertTrue(voice_hint.inject_hint(_Req(), event))
        self.assertTrue(voice_hint.turn_marked(event))

    def test_inject_hint_marks_even_without_part_factory(self):
        """无 TextPart 工厂（注入会失败）但让路意图成立 ⇒ 仍要打标记。"""
        voice_hint.set_part_factory(None)
        event = _MarkEvent()
        with mock.patch.object(voice_hint, "hold_active", return_value=True):
            self.assertFalse(voice_hint.inject_hint(_Req(), event))
        self.assertTrue(voice_hint.turn_marked(event))

    def test_inject_hint_does_not_mark_when_not_active(self):
        """非 PC 轮（hold_active=False）⇒ 一个字不加、也不打标记。"""
        event = _MarkEvent()
        with mock.patch.object(voice_hint, "hold_active", return_value=False):
            self.assertFalse(voice_hint.inject_hint(_Req(), event))
        self.assertFalse(voice_hint.turn_marked(event))

    def test_tool_hint_marks_turn(self):
        """工具轮让路同样打标记（最终回复在工具轮之后生成，只靠 on_llm_request 触达不到）。"""
        event = _MarkEvent()
        with mock.patch.object(voice_hint, "hold_active", return_value=True):
            self.assertEqual(voice_hint.tool_hint(event), voice_hint.TOOL_BLOCK_TEXT)
        self.assertTrue(voice_hint.turn_marked(event))

    def test_tool_hint_does_not_mark_when_not_active(self):
        event = _MarkEvent()
        with mock.patch.object(voice_hint, "hold_active", return_value=False):
            self.assertEqual(voice_hint.tool_hint(event), "")
        self.assertFalse(voice_hint.turn_marked(event))

    # --- fail-open ----------------------------------------------------
    def test_mark_turn_fails_open_on_bad_event(self):
        """event 无 set_extra / 抛出 ⇒ 不抛，且 turn_marked 返回 False。"""
        voice_hint.mark_turn(object())  # 不抛即通过
        self.assertFalse(voice_hint.turn_marked(object()))

    def test_mark_turn_swallows_set_extra_errors(self):
        class _Boom:
            def set_extra(self, key, value):
                raise RuntimeError("boom")

        voice_hint.mark_turn(_Boom())  # 不抛即通过



if __name__ == "__main__":
    unittest.main()

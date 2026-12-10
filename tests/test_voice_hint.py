"""T3'：语音让路改为「本轮临时提示块注入」（假对象，不依赖宿主/陪伴插件，不联网）。

覆盖：①条件成立注入一次 ②条件不成立一个字都不加 ③重复调用不叠加 ④异常 fail-open，
以及开关关闭、外来 part 不被误删、MARKER 幂等、decision_gate/voice_hold 两个信号接线。
"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from pc_core import decision_gate
from pc_plugin import voice_hold, voice_hint


class _FakePart:
    """AstrBot TextPart 的等价桩：text + mark_as_temp() -> _no_save。"""

    type = "text"

    def __init__(self, text):
        self.text = text
        self._no_save = False

    def mark_as_temp(self):
        self._no_save = True
        return self


def _factory(text):
    return _FakePart(text).mark_as_temp()


def _req(parts=None, **extra):
    data = {
        "system_prompt": "原始系统提示",
        "prompt": "原话",
        "extra_user_content_parts": list(parts or []),
    }
    data.update(extra)
    return SimpleNamespace(**data)


def _own_parts(req):
    return [part for part in req.extra_user_content_parts
            if voice_hint.MARKER in str(getattr(part, "text", "") or "")]


class _Base(unittest.TestCase):
    def setUp(self):
        voice_hint.set_part_factory(_factory)
        self.addCleanup(voice_hint.set_part_factory, None)
        patcher = mock.patch.object(voice_hint, "_enabled", return_value=True)
        self._enabled = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(voice_hint, "_pc_active", return_value=False)
        self._pc = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(voice_hint, "_jev_says_no_voice", return_value=False)
        self._jev = patcher.start()
        self.addCleanup(patcher.stop)


class VoiceHintInjectTest(_Base):
    def test_condition_true_injects_exactly_one_temp_block(self):
        self._pc.return_value = True
        req = _req()
        self.assertTrue(voice_hint.inject_hint(req))
        own = _own_parts(req)
        self.assertEqual(len(own), 1)
        self.assertEqual(own[0].text, voice_hint.BLOCK_TEXT)
        # 缺陷②硬约束：系统内部指令口吻 + 禁止复述/原样输出
        self.assertIn("系统内部指令", own[0].text)
        self.assertIn("不是用户发言", own[0].text)
        self.assertIn("禁止复述", own[0].text)
        self.assertIn("禁止生成任何语音", own[0].text)
        self.assertTrue(own[0]._no_save)  # mark_as_temp ⇒ 不落库
        self.assertEqual(req.system_prompt, "原始系统提示")  # 未改 system_prompt
        self.assertEqual(req.prompt, "原话")                  # 未改 prompt

    def test_jev_false_alone_also_injects(self):
        self._pc.return_value = False
        self._jev.return_value = True
        req = _req()
        self.assertTrue(voice_hint.inject_hint(req))
        self.assertEqual(len(_own_parts(req)), 1)

    def test_condition_false_adds_nothing_and_keeps_foreign_part(self):
        foreign = _FakePart("别人的内容")
        req = _req(parts=[foreign])
        self.assertFalse(voice_hint.inject_hint(req))
        self.assertEqual(req.extra_user_content_parts, [foreign])
        self.assertEqual(len(req.extra_user_content_parts), 1)  # 一个字都没加
        self.assertIs(req.extra_user_content_parts[0], foreign)

    def test_condition_false_keeps_request_without_parts_untouched(self):
        req = _req()
        before = list(req.extra_user_content_parts)
        self.assertFalse(voice_hint.inject_hint(req))
        self.assertEqual(req.extra_user_content_parts, before)

    def test_repeated_calls_do_not_stack(self):
        self._pc.return_value = True
        req = _req()
        for _ in range(3):
            voice_hint.inject_hint(req)
        self.assertEqual(len(_own_parts(req)), 1)
        self.assertEqual(req.extra_user_content_parts[0].text.count(voice_hint.MARKER), 1)

    def test_stale_own_part_from_previous_round_is_replaced_not_kept(self):
        self._pc.return_value = True
        req = _req(parts=[_FakePart(voice_hint.BLOCK_TEXT), _FakePart("别人的内容")])
        self.assertTrue(voice_hint.inject_hint(req))
        own = _own_parts(req)
        self.assertEqual(len(own), 1)
        self.assertEqual(len(req.extra_user_content_parts), 2)  # 自有1 + 外来1
        self.assertTrue(any(getattr(p, "text", "") == "别人的内容"
                            for p in req.extra_user_content_parts))

    def test_disabled_switch_injects_nothing(self):
        self._pc.return_value = True
        self._enabled.return_value = False
        req = _req()
        self.assertFalse(voice_hint.inject_hint(req))
        self.assertEqual(req.extra_user_content_parts, [])

    def test_missing_part_factory_is_fail_open(self):
        self._pc.return_value = True
        voice_hint.set_part_factory(None)
        req = _req()
        self.assertFalse(voice_hint.inject_hint(req))
        self.assertEqual(req.extra_user_content_parts, [])


class VoiceHintFailOpenTest(_Base):
    def test_factory_exception_is_swallowed(self):
        self._pc.return_value = True

        def _boom(_text):
            raise RuntimeError("TextPart 构造炸了")

        voice_hint.set_part_factory(_boom)
        req = _req()
        self.assertFalse(voice_hint.inject_hint(req))  # 不抛异常
        self.assertEqual(req.extra_user_content_parts, [])

    def test_factory_returning_none_is_ignored(self):
        self._pc.return_value = True
        voice_hint.set_part_factory(lambda _text: None)
        req = _req()
        self.assertFalse(voice_hint.inject_hint(req))
        self.assertEqual(req.extra_user_content_parts, [])

    def test_signal_exception_falls_back_to_no_injection(self):
        self._pc.side_effect = RuntimeError("overlay 读崩了")
        self._jev.side_effect = RuntimeError("decision_gate 读崩了")
        req = _req()
        self.assertFalse(voice_hint.inject_hint(req))
        self.assertEqual(req.extra_user_content_parts, [])

    def test_request_without_settable_parts_is_fail_open(self):
        self._pc.return_value = True
        req = object()  # 无 __dict__，无法挂 extra_user_content_parts
        self.assertFalse(voice_hint.inject_hint(req))

    def test_broken_req_attribute_is_fail_open(self):
        self._pc.return_value = True
        req = _req()
        req.extra_user_content_parts = None
        self.assertTrue(voice_hint.inject_hint(req))  # 属性缺失/None 时尝试新建
        self.assertEqual(len(_own_parts(req)), 1)


class VoiceHintSignalWiringTest(unittest.TestCase):
    """不 mock 我们的两个判定函数，验证它们真的接在既有信号源上。"""

    def setUp(self):
        voice_hint.set_part_factory(_factory)
        self.addCleanup(voice_hint.set_part_factory, None)
        self.addCleanup(decision_gate.clear)

    def test_voice_hold_text_only_active_is_used(self):
        with mock.patch.object(voice_hold, "text_only_active", return_value=True):
            self.assertTrue(voice_hint.hold_active())

    def test_decision_gate_last_voice_false_injects_true_does_not(self):
        now = time.time()
        with mock.patch.object(voice_hint, "_pc_active", return_value=False):
            with mock.patch.object(decision_gate, "_LAST_VOICE", {"value": False, "ts": now}):
                self.assertTrue(voice_hint.hold_active())
            with mock.patch.object(decision_gate, "_LAST_VOICE", {"value": True, "ts": now}):
                self.assertFalse(voice_hint.hold_active())
            with mock.patch.object(decision_gate, "_LAST_VOICE", {"value": None, "ts": now}):
                self.assertFalse(voice_hint.hold_active())  # 不确定 → 不干预

    def test_decision_gate_stale_verdict_is_ignored(self):
        old = time.time() - voice_hint.LAST_VOICE_MAX_AGE - 5
        with mock.patch.object(voice_hint, "_pc_active", return_value=False):
            with mock.patch.object(decision_gate, "_LAST_VOICE", {"value": False, "ts": old}):
                self.assertFalse(voice_hint.hold_active())  # 过期判定不跨轮误用


class VoiceHintObservabilityTest(_Base):
    """硬要求：每次决定都打一行 inject=1/0 reason=<原因码>（backend.log 可直接核验）。"""

    def test_injected_decision_is_logged(self):
        self._pc.return_value = True
        req = _req()
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertTrue(voice_hint.inject_hint(req))
        self.assertTrue(any("inject=1 reason=overlay_or_jev" in line for line in cm.output))

    def test_skipped_decision_is_logged_with_reason(self):
        req = _req()
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.inject_hint(req))
        self.assertTrue(any("inject=0 reason=not_active" in line for line in cm.output))

    def test_disabled_switch_logs_reason(self):
        self._pc.return_value = True
        self._enabled.return_value = False
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.inject_hint(_req()))
        self.assertTrue(any("reason=disabled" in line for line in cm.output))


class VoiceHintToolRoundChannelTest(_Base):
    """OnLLMRequestEvent 只在 agent 开始前派发一次；工具轮要单独有一条触达通道。"""

    def test_tool_hint_injects_when_pc_active_and_is_hardened(self):
        self._pc.return_value = True
        text = voice_hint.tool_hint()
        self.assertTrue(text)
        self.assertIn(voice_hint.TOOL_MARKER, text)
        self.assertIn("禁止复述", text)
        self.assertIn("禁止生成任何语音", text)
        self.assertIn("不是用户发言", text)

    def test_tool_hint_empty_when_inactive(self):
        self.assertEqual(voice_hint.tool_hint(), "")

    def test_tool_hint_fail_open_on_signal_exception(self):
        self._pc.side_effect = RuntimeError("overlay 读崩了")
        self._jev.side_effect = RuntimeError("gate 读崩了")
        self.assertEqual(voice_hint.tool_hint(), "")


class CapabilityHintInternalPrefixTest(unittest.TestCase):
    """缺陷②：注入到 user content parts 的文本必须带「系统内部指令」外壳，避免被当用户原话/模板照读。"""

    def setUp(self):
        from pc_plugin import capability_hint
        self.cap = capability_hint
        capability = self

        class _P:
            def __init__(self, text):
                self.text = text

        self._P = _P
        capability_hint.set_user_part_appender(
            lambda req, text: (req.extra_user_content_parts.append(_P(text)) or True))
        self.addCleanup(capability_hint.set_user_part_appender, None)

    def test_user_part_is_wrapped_with_internal_directive(self):
        req = _req()
        self.assertTrue(self.cap._append_user_part(req, "读屏先 pc_screen(action=elements)"))
        self.assertEqual(len(req.extra_user_content_parts), 1)
        wrapped = req.extra_user_content_parts[0].text
        self.assertTrue(wrapped.startswith(self.cap.INTERNAL_PREFIX))
        self.assertIn("不是用户发言", wrapped)
        self.assertIn("禁止复述", wrapped)
        self.assertIn("读屏先 pc_screen(action=elements)", wrapped)

    def test_user_part_idempotent_and_does_not_double_prefix(self):
        req = _req()
        for _ in range(3):
            self.cap._append_user_part(req, "同一条硬要求")
        self.assertEqual(len(req.extra_user_content_parts), 1)
        self.assertEqual(req.extra_user_content_parts[0].text.count(self.cap.INTERNAL_PREFIX), 1)


if __name__ == "__main__":
    unittest.main()

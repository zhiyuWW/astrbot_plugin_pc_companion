"""decision_gate 单测：全部用 fake decision service（零联网）。

覆盖：可用 / 不可用 / 超时 / 异常 / 返回垃圾 / 判否 / 判是 / 批量一次 / 裁剪与隐私 /
每轮次数上限 / 结果缓存 / 连续失败冷却，以及 task_auth 关键词优先兜底与 capability_hint
入口闸的 fail-open 接线（provider 缺失时沿用现有行为、不抛异常）。
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from pc_core import decision_gate, task_auth
from pc_plugin import capability_hint


def _run(coro):
    return asyncio.run(coro)


class _Fake:
    """fake decision service：记录每次 (spec, state)，可注入延迟/异常/任意返回值。"""

    def __init__(self, answer=None, exc=None, delay=0.0):
        self.calls = []
        self.answer = answer
        self.exc = exc
        self.delay = delay

    async def ask(self, spec, state):
        self.calls.append((spec, state))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.answer


YES = {"operate": {"probability": 0.93}, "channel": {"choice": "ax", "probability": 0.8}}
NO = {"operate": {"probability": 0.02}, "channel": {"choice": "ax", "probability": 0.9}}


class DecisionGateTest(unittest.TestCase):
    def setUp(self):
        decision_gate.reset_for_tests()
        task_auth.reset_for_tests()

    def tearDown(self):
        decision_gate.reset_for_tests()
        task_auth.reset_for_tests()

    def test_unconfigured_is_fail_open(self):
        """provider 缺失：不调用、不抛异常、返回 None（调用方沿用现有行为）。"""
        self.assertIsNone(_run(decision_gate.should_operate("帮我把那个弄一下")))
        self.assertIsNone(_run(decision_gate.choose_channel("帮我把那个弄一下")))
        self.assertEqual(decision_gate.stats()["calls"], 0)

    def test_yes_and_channel_in_one_batch_call(self):
        """判是 + 通道选择：一次 ask 带两道题（批量=1 次远端调用）。"""
        fake = _Fake(YES)
        decision_gate.configure(ask=fake.ask)
        out = _run(decision_gate.evaluate("帮我把浏览器关掉", app="Safari"))
        self.assertIs(out["operate"], True)
        self.assertEqual(out["channel"], "ax")
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(set(fake.calls[0][0]), {"operate", "channel", "voice"})
        self.assertIn("[前台App] Safari", fake.calls[0][1])
        self.assertIn("[用户原话] 帮我把浏览器关掉", fake.calls[0][1])

    def test_no_verdict(self):
        fake = _Fake(NO)
        decision_gate.configure(ask=fake.ask)
        self.assertIs(_run(decision_gate.should_operate("今天天气怎么样")), False)

    def test_channel_shot(self):
        fake = _Fake({"operate": {"probability": 0.9},
                      "channel": {"choice": "shot", "probability": 0.7}})
        decision_gate.configure(ask=fake.ask)
        self.assertEqual(_run(decision_gate.choose_channel("帮我看看这个图标是什么颜色")), "shot")

    def test_provider_unavailable_no_call(self):
        async def _avail():
            return False

        fake = _Fake(YES)
        decision_gate.configure(ask=fake.ask, available=_avail)
        self.assertIsNone(_run(decision_gate.should_operate("打开微信")))
        self.assertEqual(fake.calls, [])

    def test_timeout_fail_open(self):
        decision_gate.configure(ask=_Fake(YES, delay=0.2).ask, timeout=0.05)
        self.assertIsNone(_run(decision_gate.should_operate("打开微信")))
        self.assertEqual(decision_gate.stats()["failures"], 1)

    def test_exception_fail_open(self):
        decision_gate.configure(ask=_Fake(exc=RuntimeError("network down")).ask)
        self.assertIsNone(_run(decision_gate.should_operate("打开微信")))
        self.assertEqual(decision_gate.stats()["failures"], 1)

    def test_garbage_answer_fail_open(self):
        for bad in (None, {}, {"operate": "yes"}, {"operate": {"probability": "abc"}}):
            decision_gate.reset_for_tests()
            decision_gate.configure(ask=_Fake(bad).ask)
            self.assertIsNone(_run(decision_gate.should_operate("打开微信")), repr(bad))

    def test_cooldown_after_three_failures(self):
        fake = _Fake(exc=RuntimeError("down"))
        decision_gate.configure(ask=fake.ask)
        for _ in range(3):
            _run(decision_gate.should_operate("打开微信"))
        calls = len(fake.calls)
        _run(decision_gate.should_operate("打开微信"))
        self.assertEqual(len(fake.calls), calls)  # 冷却期内不再打远端

    def test_per_round_cap_two_calls(self):
        fake = _Fake(YES)
        decision_gate.configure(ask=fake.ask)
        for text in ("把那个弄一下", "那个也弄一下", "再弄第三个"):
            _run(decision_gate.should_operate(text, scope="umo1", round_key="t1"))
        self.assertEqual(len(fake.calls), decision_gate.MAX_ASKS_PER_ROUND)
        self.assertEqual(decision_gate.stats()["cap_denied"], 1)

    def test_same_question_cached(self):
        fake = _Fake(YES)
        decision_gate.configure(ask=fake.ask)
        _run(decision_gate.should_operate("把那个弄一下", scope="u", round_key="t1"))
        _run(decision_gate.should_operate("把那个弄一下", scope="u", round_key="t2"))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(decision_gate.stats()["cache_hits"], 1)

    def test_sanitize_truncates_long_text(self):
        state = decision_gate.sanitize("帮我把那个关掉" + "啊" * 900)
        self.assertLessEqual(len(state), decision_gate.MAX_STATE_CHARS)
        self.assertTrue(state.startswith("帮我把那个关掉"))

    def test_sanitize_drops_ax_dump_and_paths(self):
        ax_dump = 'AXButton "发送" role=button subrole=AXButton pos=10,20 frame=0,0,80,24'
        self.assertEqual(decision_gate.sanitize(ax_dump), "")
        self.assertEqual(decision_gate.sanitize("屏幕控件树：按钮 发送"), "")
        state = decision_gate.sanitize("看看 /Users/me/Documents/secret.txt 这个文件")
        self.assertNotIn("/Users/", state)
        self.assertNotIn("secret.txt", state)
        self.assertIn("[路径]", state)

    def test_privacy_state_carries_no_path_or_ax(self):
        fake = _Fake(YES)
        decision_gate.configure(ask=fake.ask)
        _run(decision_gate.evaluate("打开 /Users/me/keys.txt", app="Safari"))
        state = fake.calls[0][1]
        self.assertNotIn("/Users/", state)
        self.assertNotIn("keys.txt", state)
        blob = repr(fake.calls[0][0])
        self.assertNotIn("/Users/", blob)  # 题目模板本身不含本机数据


class TaskAuthJevFallbackTest(unittest.TestCase):
    def setUp(self):
        task_auth.reset_for_tests()

    def tearDown(self):
        task_auth.reset_for_tests()

    def test_keyword_wins_zero_delay(self):
        async def _must_not_call(_text):
            raise AssertionError("关键词命中时不得调用 Jev")

        kind, source = _run(task_auth.intent_of_async("打开微信", judge=_must_not_call))
        self.assertEqual((kind, source), ("explicit", "keyword"))

    def test_jev_yes_is_candidate_only(self):
        async def _yes(_text):
            return True

        kind, source = _run(task_auth.intent_of_async("把那个东西给我弄一下", judge=_yes))
        self.assertEqual((kind, source), ("explicit", "jev"))
        rec = task_auth.note_jev_candidate("umo1", "把那个东西给我弄一下")
        self.assertEqual(rec.get("source"), "none")
        self.assertEqual(rec.get("candidate_source"), "jev")
        self.assertFalse(task_auth.is_authorized("umo1"))  # Jev 绝不直接授权

    def test_jev_failure_falls_back_to_keyword_result(self):
        async def _boom(_text):
            raise RuntimeError("timeout")

        self.assertEqual(_run(task_auth.intent_of_async("把那个弄一下", judge=_boom)), ("", ""))
        self.assertEqual(_run(task_auth.intent_of_async("把那个弄一下")), ("", ""))


class _Host:
    """capability_hint.on_request 的最小宿主夹具（管理员私聊）。"""

    def __init__(self):
        self.cfg = {}
        self._deny = lambda event: None

    @staticmethod
    def _flow():
        return object()


class CapabilityHintGateTest(unittest.TestCase):
    def setUp(self):
        decision_gate.reset_for_tests()
        task_auth.reset_for_tests()
        # A（叠加层生命周期）：hit=True 现在会真开叠加层会话 —— 单测必须隔离，
        # 否则会 spawn 真 helper 进程并让后续用例看到「会话活跃」的脏状态。
        from unittest import mock as _mock

        self._overlay_guard = _mock.patch.object(
            capability_hint, "_overlay_daemon_mod", lambda: None)
        self._overlay_guard.start()
        self.addCleanup(self._overlay_guard.stop)
        capability_hint._OVERLAY_LIFE.clear()
        self.event = SimpleNamespace(
            unified_msg_origin="aiocqhttp:FriendMessage:10001",
            message_str="把那个东西给我弄一下",
            is_private_chat=lambda: True,
        )
        self.plugin = _Host()

    def tearDown(self):
        decision_gate.reset_for_tests()
        task_auth.reset_for_tests()
        capability_hint._USER_PART_APPENDER = None

    def _call(self, text):
        self.event.message_str = text
        req = SimpleNamespace(system_prompt="", extra_user_content_parts=[])
        _run(capability_hint.on_request(self.plugin, self.event, req))
        return req

    def test_provider_missing_is_fail_open(self):
        """验收 e：decision service 缺失时入口闸返回「放行」且不抛异常，原有行为不变。"""
        intent, verdict = _run(capability_hint._decision_intent(
            self.plugin, self.event, "把那个东西给我弄一下", False, True, True, "t1"))
        self.assertEqual((intent, verdict), (False, None))  # 沿用现有行为（不注入）
        req = self._call("把那个东西给我弄一下")
        self.assertEqual(req.system_prompt, "")  # 无关键词 + 无 Jev → 与改造前一致
        self.assertTrue(decision_gate.stats()["calls"] == 0)

    def test_jev_yes_injects_hint_but_never_authorizes(self):
        fake = _Fake(YES)
        decision_gate.configure(ask=fake.ask)

        async def _run_request():
            req = SimpleNamespace(system_prompt="", extra_user_content_parts=[])
            await capability_hint.on_request(self.plugin, self.event, req)
            return req

        req = _run(_run_request())
        self.assertIn("pc_screen", req.system_prompt)
        self.assertFalse(task_auth.is_authorized("aiocqhttp:FriendMessage:10001"))

    def test_jev_no_skips_hint(self):
        decision_gate.configure(ask=_Fake(NO).ask)
        req = self._call("把那个东西给我弄一下")
        self.assertEqual(req.system_prompt, "")

    def test_jev_exception_keeps_old_behavior(self):
        decision_gate.configure(ask=_Fake(exc=RuntimeError("boom")).ask)
        req = self._call("把那个东西给我弄一下")  # 不得抛异常
        self.assertEqual(req.system_prompt, "")

    def test_keyword_hit_still_injects_with_jev_down(self):
        req = self._call("打开微信")
        self.assertIn("pc_screen", req.system_prompt)


class DecisionGateVoiceTest(unittest.TestCase):
    """T4：voice(bool) 与 operate/channel 复用同一次批量 ask。"""

    def setUp(self):
        decision_gate.reset_for_tests()
        task_auth.reset_for_tests()

    def tearDown(self):
        decision_gate.reset_for_tests()
        task_auth.reset_for_tests()

    def test_voice_true_parsed_in_same_batch(self):
        fake = _Fake({"operate": {"probability": 0.9},
                      "channel": {"choice": "ax", "probability": 0.8},
                      "voice": {"probability": 0.91}})
        decision_gate.configure(ask=fake.ask)
        out = _run(decision_gate.evaluate("帮我看下屏幕并念给我听"))
        self.assertIs(out["voice"], True)
        self.assertIs(decision_gate.last_voice(), True)
        self.assertEqual(len(fake.calls), 1)  # 一次 ask 三题，不新增远端调用

    def test_voice_false_parsed(self):
        fake = _Fake({"operate": {"probability": 0.9},
                      "channel": {"choice": "ax", "probability": 0.8},
                      "voice": {"probability": 0.03}})
        decision_gate.configure(ask=fake.ask)
        self.assertIs(_run(decision_gate.evaluate("帮我把文件改个名，别出声"))["voice"], False)
        self.assertIs(decision_gate.last_voice(), False)

    def test_voice_false_ignored_when_operate_is_false(self):
        fake = _Fake({"operate": {"probability": 0.05},
                      "channel": {"choice": "ax", "probability": 0.8},
                      "voice": {"probability": 0.03}})
        decision_gate.configure(ask=fake.ask)
        out = _run(decision_gate.evaluate("我要出门一趟，你自己在家乖乖的"))
        self.assertIs(out["operate"], False)
        self.assertIs(out["voice"], False)
        self.assertIsNone(decision_gate.last_voice())

    def test_operate_false_clears_stale_voice_false(self):
        fake_pc = _Fake({"operate": {"probability": 0.9},
                         "channel": {"choice": "ax", "probability": 0.8},
                         "voice": {"probability": 0.03}})
        decision_gate.configure(ask=fake_pc.ask)
        _run(decision_gate.evaluate("帮我把文件改个名，别出声"))
        self.assertIs(decision_gate.last_voice(), False)

        fake_chat = _Fake({"operate": {"probability": 0.05},
                           "channel": {"choice": "ax", "probability": 0.8},
                           "voice": {"probability": 0.03}})
        decision_gate.configure(ask=fake_chat.ask)
        _run(decision_gate.evaluate("好，知道了"))
        self.assertIsNone(decision_gate.last_voice())

    def test_voice_missing_question_is_none(self):
        fake = _Fake(YES)  # 宿主只回两题
        decision_gate.configure(ask=fake.ask)
        self.assertIsNone(_run(decision_gate.evaluate("帮我打开浏览器"))["voice"])
        self.assertIsNone(decision_gate.last_voice())

    def test_voice_timeout_is_none(self):
        decision_gate.configure(ask=_Fake(YES, delay=0.2).ask, timeout=0.05)
        self.assertIsNone(_run(decision_gate.evaluate("打开微信"))["voice"])
        self.assertIsNone(decision_gate.last_voice())

    def test_voice_unavailable_is_none(self):
        async def _avail():
            return False

        fake = _Fake({"voice": {"probability": 0.9}})
        decision_gate.configure(ask=fake.ask, available=_avail)
        self.assertIsNone(_run(decision_gate.evaluate("打开微信"))["voice"])
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()

"""链接轮「直发 + 硬闸门 + 语音保留」的离线单测（2026-12-09 真机缺陷 ①②③）。

真机证据：
  * backend.log 23:54:59.292 两次「链接直发失败，退回模型转述：
    PCControlPlugin object has no attribute context」⇒ 直发两条通道全废，delivered=false；
  * backend.log 23:55:34.002 respond.stage 只有一条正文，把招呼/诊断/链接/公网说明全拼在一起
    ⇒ 缺陷①（链接没有单独一条消息）；
  * backend.log 23:55:33.955 media=voice state=no_authored_speech spans=0
    ⇒ 缺陷②（该出的语音没出）；本仓能保证的是「链接轮不压制语音」
    （23:55:34.002 pc_voice_suppress suppress=0 reason=link_turn）。

覆盖：
  ① 直发通道真的能发（event.send 组装 MessageChain / context.send_message 兜底）；
  ② 每条链接各自一条消息（1 条=仅局域网，2 条=局域网+公网），链接条里只有链接；
  ③ 链接轮文本被清空，语音（Record）与 prepared voice_reply_policy 不动；
  ④ 直发失败时不清文本（否则这轮什么都收不到）。
"""

from __future__ import annotations

import asyncio
import unittest

import port
from pc_plugin import dsh_link_policy, host_shim, voice_hint
from pc_plugin import pc_main

LOCAL = "http://192.168.1.2:63661/p/" + "a" * 24
PUBLIC = "https://example.trycloudflare.com/p/" + "b" * 24


class _Plain:
    """AstrBot Plain 的替身：只有 text。"""

    def __init__(self, text):
        self.text = str(text)


class _Record:
    """AstrBot Record（语音）的替身：带 file/url，没有可朗读正文。"""

    def __init__(self, file="/tmp/a.wav"):
        self.file = file
        self.url = "file://" + file


class _Result:
    def __init__(self, chain):
        self.chain = list(chain)


class _Event:
    def __init__(self):
        self._extras = {}
        self.unified_msg_origin = "test:umo"
        self.result = None

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def get_result(self):
        return self.result


def _link_turn_event(chain, delivered=True):
    event = _Event()
    voice_hint.mark_link_turn(event)
    if delivered:
        voice_hint.mark_link_delivered(event)
    event.result = _Result(chain)
    return event


class DirectSendChannelTest(unittest.TestCase):
    """① 直发通道必须真的能发（真机 AttributeError 根因回归）。"""

    def test_try_event_send_recorded_builds_chain_and_returns_true(self):
        sent = []

        class _Chain:
            def __init__(self, chain=None):
                self.chain = list(chain or [])

        class _PlainComp:
            def __init__(self, text=""):
                self.text = text

        class _Ev:
            async def send(self, payload):
                sent.append(payload)
                return None  # AstrBot 成功时可能返回 None

        old_chain, old_plain = host_shim.MessageChain, host_shim.Plain
        host_shim.MessageChain, host_shim.Plain = _Chain, _PlainComp
        try:
            ok = asyncio.run(host_shim.try_event_send_recorded(_Ev(), "hello", "T"))
        finally:
            host_shim.MessageChain, host_shim.Plain = old_chain, old_plain
        self.assertIs(ok, True)  # 成功返回 None 也不算失败
        self.assertEqual(len(sent), 1)  # 一条只发一次
        self.assertEqual(sent[0].chain[0].text, "hello")  # 组的是 MessageChain

    def test_send_plain_falls_back_to_context_and_succeeds(self):
        class _Ctx:
            def __init__(self):
                self.sent = []

            async def send_message(self, umo, chain):
                self.sent.append((umo, chain))
                return True

        class _Ev:
            unified_msg_origin = "test:umo"

        plugin = pc_main.PCControlPlugin.__new__(pc_main.PCControlPlugin)
        plugin.context = _Ctx()
        ok = asyncio.run(plugin._send_plain(_Ev(), LOCAL))
        self.assertTrue(ok)
        self.assertEqual(len(plugin.context.sent), 1)

    def test_send_plain_reports_false_without_any_channel(self):
        class _Ev:
            unified_msg_origin = "test:umo"

        plugin = pc_main.PCControlPlugin.__new__(pc_main.PCControlPlugin)
        plugin.context = None
        self.assertFalse(asyncio.run(plugin._send_plain(_Ev(), LOCAL)))


class MessageSplitTest(unittest.TestCase):
    """② 每条链接各自一条消息；1 条=仅局域网，2 条=局域网+公网。"""

    def _links(self, pieces):
        return [p for p in pieces if str(p).startswith("http")]

    def test_lan_only_sends_exactly_one_link_message(self):
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan")
        links = self._links(pieces)
        self.assertEqual(links, [LOCAL])
        self.assertEqual(len(pieces), 1)  # 只发纯链接，不发模板招呼

    def test_lan_plus_public_sends_two_link_messages(self):
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan",
                                          public_link=PUBLIC)
        self.assertEqual(self._links(pieces), [LOCAL, PUBLIC])
        self.assertEqual(len(pieces), 2)  # 两条纯链接，不发模板招呼

    def test_link_pieces_contain_only_the_link(self):
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan",
                                          public_link=PUBLIC)
        for piece in self._links(pieces):
            self.assertEqual(piece, piece.strip())
            self.assertNotIn(" ", piece)
            self.assertNotIn("链接", piece)

    def test_deliver_sends_each_piece_separately(self):
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan",
                                          public_link=PUBLIC)
        sent = []

        async def _send(text):
            sent.append(text)
            return True

        flags = asyncio.run(dsh_link_policy.deliver(pieces, _send))
        self.assertEqual(flags, [True] * len(pieces))
        self.assertEqual(sent, pieces)  # 逐条各一次，顺序不变


class LinkTurnStripGateTest(unittest.TestCase):
    """③ 链接轮清空模型文本、保留语音；④ 直发失败不清文本。"""

    def test_strip_removes_text_parts_only(self):
        record = _Record()
        event = _link_turn_event([_Plain("长篇诊断 + " + LOCAL), record, _Plain("公网说明")])
        removed = voice_hint.strip_link_turn_text(event)
        self.assertEqual(removed, 2)
        self.assertEqual(event.result.chain, [record])  # 语音原样保留

    def test_strip_keeps_voice_part_object_identity(self):
        record = _Record()
        event = _link_turn_event([_Plain("她写的招呼"), record])
        voice_hint.strip_link_turn_text(event)
        self.assertIs(event.result.chain[0], record)

    def test_strip_skipped_when_not_delivered(self):
        event = _link_turn_event([_Plain("正文")], delivered=False)
        self.assertEqual(voice_hint.strip_link_turn_text(event), 0)
        self.assertEqual(len(event.result.chain), 1)

    def test_strip_skipped_when_not_link_turn(self):
        event = _Event()
        event.result = _Result([_Plain("正文")])
        self.assertEqual(voice_hint.strip_link_turn_text(event), 0)

    def test_strip_fail_open_on_missing_result(self):
        event = _Event()
        voice_hint.mark_link_turn(event)
        voice_hint.mark_link_delivered(event)
        event.result = None
        self.assertEqual(voice_hint.strip_link_turn_text(event), 0)

    def test_strip_fail_open_on_bad_result(self):
        event = _Event()
        voice_hint.mark_link_turn(event)
        voice_hint.mark_link_delivered(event)

        def _boom():
            raise RuntimeError("boom")

        event.get_result = _boom
        self.assertEqual(voice_hint.strip_link_turn_text(event), 0)

    def test_strip_does_nothing_without_text_parts(self):
        record = _Record()
        event = _link_turn_event([record])
        self.assertEqual(voice_hint.strip_link_turn_text(event), 0)
        self.assertEqual(event.result.chain, [record])

    def test_strip_priority_is_later_than_companion_hooks(self):
        # 陪伴 -1000000/-1000001；本钩子必须更小（更晚执行）
        self.assertLess(voice_hint.LINK_STRIP_PRIORITY, -1000001)
        self.assertLess(voice_hint.LINK_STRIP_PRIORITY, voice_hint.VOICE_SUPPRESS_PRIORITY)

    def test_main_hook_delegates_without_raising(self):
        import main

        record = _Record()
        event = _link_turn_event([_Plain("正文"), record])
        asyncio.run(main.PcCompanionStar.on_decorating_result_link_strip(None, event))
        self.assertEqual(event.result.chain, [record])

    def test_main_hook_swallows_exceptions(self):
        import main

        class _Bad:
            def get_extra(self, key, default=None):
                raise RuntimeError("bad event")

        asyncio.run(main.PcCompanionStar.on_decorating_result_link_strip(None, _Bad()))


class VoicePreservedOnLinkTurnTest(unittest.TestCase):
    """③ 链接轮：TTS 压制必须返回 False（prepared 不动），禁语音提示不注入。"""

    def _event_with_prepared(self):
        event = _Event()
        voice_hint.mark_link_turn(event)
        event.set_extra(voice_hint.CORE_REPLY_CONTEXT_EXTRA,
                        {"prepared": {"voice_reply_policy": "POLICY_SENTINEL"}})
        return event

    def test_suppress_returns_false_on_link_turn(self):
        event = self._event_with_prepared()
        self.assertFalse(voice_hint.suppress_companion_voice(event))
        prepared = event.get_extra(voice_hint.CORE_REPLY_CONTEXT_EXTRA)["prepared"]
        self.assertEqual(prepared["voice_reply_policy"], "POLICY_SENTINEL")

    def test_inject_hint_adds_nothing_on_link_turn(self):
        event = _link_turn_event([_Plain("正文")])
        req = type("Req", (), {"extra_user_content_parts": []})()
        self.assertFalse(voice_hint.inject_hint(req, event))
        self.assertEqual(req.extra_user_content_parts, [])


class LinkGuardRuleTest(unittest.TestCase):
    """A：状态块明确「链接只能由 pc_dsh_link 直发，禁止 shell 手拼」。"""

    def test_rule_forbids_shell_hand_assembly(self):
        rule = pc_main.LINK_GUARD_RULE
        self.assertIn("pc_dsh_link", rule)
        self.assertIn("shell", rule)
        self.assertIn("禁止", rule)
        self.assertIn("dsh_lan_link.json", rule)

    def test_on_llm_request_state_block_carries_rule(self):
        plugin = pc_main.PCControlPlugin.__new__(pc_main.PCControlPlugin)
        plugin.cfg = {"enabled": True}
        event = _Event()
        req = type("Req", (), {"system_prompt": "BASE"})()
        asyncio.run(pc_main.PCControlPlugin.on_dsh_link_state(plugin, event, req))
        self.assertIn("BASE", req.system_prompt)
        self.assertIn(pc_main.LINK_GUARD_RULE, req.system_prompt)

    def test_tool_description_forbids_shell_hand_assembly(self):
        spec = port.TOOL_SPECS["pc_dsh_link"]
        self.assertIn("shell", spec.description)
        self.assertIn("禁", spec.description)


if __name__ == "__main__":
    unittest.main()

"""发链接轮瘦身与旁路（本次用户要求）的离线单测。

覆盖五条验收：
  ① local 是局域网地址（192.168.x.x），不是 127.0.0.1/localhost；
  ② 招呼文案 ≤GREETING_MAX_CHARS 个汉字，不说技术细节、不含链接；
  ③ 链接单独发送：招呼一条、每条链接各自一条，绝不拼成同一条；
  ④ 链接不进记忆：memory_boundary 白名单排除 pc_dsh_link，port 记忆钩子不写；
  ⑤ 发链接轮不触发陪伴 TTS 压制：链接轮标记命中 ⇒ suppress 旁路、不注入禁语音提示。

全部离线：不真起 DSH、不联网、不发真实消息。
"""

from __future__ import annotations

import asyncio
import json
import re
import unittest
from unittest import mock

import port
from pc_plugin import dsh_link_policy, memory, memory_boundary, voice_hint
from pc_plugin import pc_main

LOCAL = "http://192.168.31.7:43111/p/deadbeefcafe"
PUBLIC = "https://example.trycloudflare.com/p/deadbeefcafe"
CORE_KEY = voice_hint.CORE_REPLY_CONTEXT_EXTRA
_CJK = re.compile(r"[\u4e00-\u9fff]")


def _cjk_len(text):
    return len(_CJK.findall(str(text or "")))


class _Event:
    """AstrMessageEvent 的最小桩：extra + unified_msg_origin。"""

    def __init__(self):
        self._extras = {}
        self.unified_msg_origin = "test:umo"

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)


class _Policy:
    """VoiceReplyPolicy 的替身：哨兵对象，只验证身份。"""


class LocalLinkLanTest(unittest.TestCase):
    """① local 分支必须是局域网地址。"""

    def test_local_link_uses_lan_ip(self):
        url, kind = dsh_link_policy.local_link("192.168.31.7", 43111, "a" * 20)
        self.assertEqual(kind, "lan")
        self.assertEqual(url, "http://192.168.31.7:43111/p/" + "a" * 20)
        self.assertNotIn("127.0.0.1", url)
        self.assertNotIn("localhost", url)

    def test_pc_main_local_link_is_lan(self):
        """pc_dsh_link 的 local 分支走同一函数：有 LAN IP 就产出局域网 URL。"""
        plugin = pc_main.PCControlPlugin.__new__(pc_main.PCControlPlugin)
        with mock.patch("pc_plugin.pc_link.lan_ip", return_value="192.168.1.23"):
            url, kind, ttl, host = plugin._local_link(
                {"listen": 43111, "code": "c" * 20, "ttl_min": 0})
        self.assertEqual(kind, "lan")
        self.assertEqual(url, "http://192.168.1.23:43111/p/" + "c" * 20)
        self.assertNotIn("127.0.0.1", url)
        self.assertEqual(host, "192.168.1.23:43111")
        self.assertEqual(ttl, 0)

    def test_no_lan_ip_falls_back_to_labelled_loopback(self):
        plugin = pc_main.PCControlPlugin.__new__(pc_main.PCControlPlugin)
        with mock.patch("pc_plugin.pc_link.lan_ip", return_value=""):
            url, kind, _ttl, host = plugin._local_link(
                {"listen": 43111, "code": "c" * 20, "ttl_min": 0})
        self.assertEqual(kind, "loopback")
        self.assertIn("127.0.0.1", url)
        self.assertEqual(host, "")


class GreetingSlimTest(unittest.TestCase):
    """② 招呼文案很短；链接不混进招呼。"""

    def test_all_greetings_short_and_link_free(self):
        for text in (dsh_link_policy.GREETING_OK, dsh_link_policy.GREETING_LAN_ONLY,
                     dsh_link_policy.GREETING_PUBLIC_ONLY,
                     dsh_link_policy.GREETING_LOOPBACK, dsh_link_policy.GREETING_FAIL):
            self.assertLessEqual(_cjk_len(text), dsh_link_policy.GREETING_MAX_CHARS, text)
            self.assertNotIn("http", text)
            self.assertNotIn("/p/", text)
            self.assertNotIn("cloudflare", text.lower())

    def test_success_greeting_is_one_short_sentence(self):
        self.assertEqual(dsh_link_policy.greeting(local_link=LOCAL, local_kind="lan"),
                         dsh_link_policy.GREETING_OK)
        self.assertLessEqual(_cjk_len(dsh_link_policy.GREETING_OK), 20)
        for banned in ("链接", "端口", "隧道", "TTS", "有效期"):
            self.assertNotIn(banned + "说明", dsh_link_policy.GREETING_OK)

    def test_failure_greeting_is_one_short_reason(self):
        errors = {"remote": "公网隧道没建成（cloudflared 未就绪或自检没过）"}
        self.assertEqual(
            dsh_link_policy.greeting(local_link=LOCAL, local_kind="lan", errors=errors),
            dsh_link_policy.GREETING_LAN_ONLY)
        self.assertLessEqual(_cjk_len(dsh_link_policy.GREETING_LAN_ONLY),
                             dsh_link_policy.GREETING_MAX_CHARS)

    def test_messages_never_mix_greeting_and_link(self):
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan",
                                          public_link=PUBLIC)
        self.assertEqual(pieces, [dsh_link_policy.GREETING_OK, LOCAL, PUBLIC])
        self.assertNotIn(LOCAL, pieces[0])
        self.assertNotIn(PUBLIC, pieces[0])
        self.assertEqual(pieces[1], LOCAL)   # 链接单独一条，无额外文字
        self.assertEqual(pieces[2], PUBLIC)


class DeliverSeparationTest(unittest.TestCase):
    """③ 两条链接各自独立发送，不与招呼同一条。"""

    def test_each_piece_sent_independently(self):
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan",
                                          public_link=PUBLIC)
        calls = []

        async def send(text):
            calls.append(text)
            return True

        flags = asyncio.run(dsh_link_policy.deliver(pieces, send))
        self.assertEqual(flags, [True, True, True])
        self.assertEqual(calls, [dsh_link_policy.GREETING_OK, LOCAL, PUBLIC])
        # 两次链接 send 是两条独立消息：没有一条同时含两个链接，也没有一条把链接和招呼拼一起
        self.assertFalse(any(LOCAL in c and PUBLIC in c for c in calls))
        self.assertFalse(any("http" in c and _CJK.search(c) and "/p/" in c and
                             len(c) > len(LOCAL) for c in calls))

    def test_one_failure_does_not_block_other_link(self):
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan",
                                          public_link=PUBLIC)
        calls = []

        async def send(text):
            calls.append(text)
            return text != LOCAL

        flags = asyncio.run(dsh_link_policy.deliver(pieces, send))
        self.assertEqual(flags, [True, False, True])
        self.assertEqual(calls, [dsh_link_policy.GREETING_OK, LOCAL, PUBLIC])

    def test_send_exception_only_fails_that_piece(self):
        calls = []

        async def send(text):
            calls.append(text)
            if text == LOCAL:
                raise RuntimeError("boom")
            return True

        flags = asyncio.run(dsh_link_policy.deliver([LOCAL, PUBLIC], send))
        self.assertEqual(flags, [False, True])
        self.assertEqual(calls, [LOCAL, PUBLIC])


class LinkTurnVoiceBypassTest(unittest.TestCase):
    """⑤ 发链接轮不触发 PC 轮陪伴 TTS 压制。"""

    def setUp(self):
        patcher = mock.patch.object(voice_hint, "_pc_active", return_value=True)
        self._pc = patcher.start()
        self.addCleanup(patcher.stop)

    def test_mark_and_read_link_turn(self):
        event = _Event()
        self.assertFalse(voice_hint.link_turn(event))
        voice_hint.mark_link_turn(event)
        self.assertTrue(voice_hint.link_turn(event))

    def test_suppress_is_bypassed_on_link_turn_even_if_turn_marked(self):
        """注入钩子可能先打了「让路」标记；链接轮标记必须让它旁路，policy 原样保留。"""
        policy = _Policy()
        core = {"prepared": {"voice_reply_policy": policy}}
        event = _Event()
        event.set_extra(CORE_KEY, core)
        voice_hint.mark_turn(event)       # 模拟注入钩子已判「让路」
        voice_hint.mark_link_turn(event)  # 本回合调过 pc_dsh_link
        with self.assertLogs("bb.pc_control.voice_hint", level="INFO") as cm:
            self.assertFalse(voice_hint.suppress_companion_voice(event))
        self.assertIs(core["prepared"]["voice_reply_policy"], policy)  # 没被置 None
        self.assertTrue(any("suppress=0 reason=link_turn" in line
                            for line in cm.output), cm.output)

    def test_inject_hint_adds_nothing_on_link_turn(self):
        voice_hint.set_part_factory(lambda text: type("P", (), {"text": text})())
        self.addCleanup(voice_hint.set_part_factory, None)
        req = type("R", (), {"extra_user_content_parts": []})()
        event = _Event()
        voice_hint.mark_link_turn(event)
        with mock.patch.object(voice_hint, "hold_active", return_value=True):
            self.assertFalse(voice_hint.inject_hint(req, event))
        self.assertEqual(req.extra_user_content_parts, [])
        self.assertFalse(voice_hint.turn_marked(event))

    def test_tool_hint_adds_nothing_on_link_turn(self):
        event = _Event()
        voice_hint.mark_link_turn(event)
        with mock.patch.object(voice_hint, "hold_active", return_value=True):
            self.assertEqual(voice_hint.tool_hint(event), "")
        self.assertFalse(voice_hint.turn_marked(event))

    def test_link_turn_isolated_per_event(self):
        e1, e2 = _Event(), _Event()
        voice_hint.mark_link_turn(e1)
        self.assertFalse(voice_hint.link_turn(e2))


class MemoryNotWrittenTest(unittest.TestCase):
    """④ 链接不进记忆。"""

    def test_judge_write_never_writes_link_action(self):
        self.assertIn("pc_dsh_link", memory_boundary.NEVER_WRITE_ACTIONS)
        payload = {"ok": True, "local_link": LOCAL, "public_link": PUBLIC,
                   "mode": "both"}
        self.assertIsNone(memory_boundary.judge_write(
            "pc_dsh_link", payload, origin_key="umo", umo="umo"))

    def test_port_memory_hook_sends_no_remember_request(self):
        port_obj = port.PcCompanionPort()
        payload = {"ok": True, "local_link": LOCAL, "public_link": PUBLIC}
        with mock.patch.object(memory, "enabled", return_value=True), \
                mock.patch.object(memory, "remember") as remember:
            port_obj._memory_after("pc_dsh_link", payload, {"umo": "umo"})
        remember.assert_not_called()
        self.assertEqual(port_obj._memory_tasks, set())


class PcDshLinkSlimSendTest(unittest.TestCase):
    """端到端（mock 掉宿主）：pc_dsh_link 只发一句招呼 + 每条链接独立一条，并打链接轮标记。"""

    def _run(self):
        # 局域网链接已停用（mode 恒定 remote）：只发公网链接，仍是「招呼一条 + 链接一条」。
        plugin = pc_main.PCControlPlugin.__new__(pc_main.PCControlPlugin)
        plugin.cfg = {"enabled": True,
                          "dsh_gateway_port": 8765, "link_public_enabled": True,
                          "link_ttl_minutes": 120, "link_lan_ttl_minutes": 0}
        sent = []

        async def fake_send(event, text):
            sent.append(text)
            return True

        plugin._pc_deny = lambda event: None
        plugin._pc_audit = mock.AsyncMock()
        plugin._send_plain = fake_send
        plugin._public_link = mock.AsyncMock(return_value=PUBLIC)
        event = _Event()
        with mock.patch("pc_plugin.pc_link.read_gateway",
                        return_value={"port": 8765, "token": "tok"}), \
                mock.patch.object(dsh_link_policy, "ensure_ready",
                                  mock.AsyncMock(return_value=(False, True, ""))):
            out = json.loads(asyncio.run(plugin.pc_dsh_link(event)))
        return out, sent, event

    def test_sends_greeting_then_link_separately(self):
        out, sent, event = self._run()
        self.assertTrue(out["ok"])
        self.assertEqual(len(sent), 2)                       # 招呼一条 + 公网链接一条
        self.assertEqual(sent[0], dsh_link_policy.GREETING_OK)
        self.assertEqual(sent[1], PUBLIC)
        self.assertNotIn("http", sent[0])                    # 招呼里没有链接
        self.assertLessEqual(_cjk_len(sent[0]), dsh_link_policy.GREETING_MAX_CHARS)

    def test_marks_link_turn_for_voice_bypass(self):
        _out, _sent, event = self._run()
        self.assertTrue(voice_hint.link_turn(event))


class ColdStartAfterNewTest(unittest.TestCase):
    """/new 冷启动：新会话必须被明确告知「调用 pc_dsh_link」，且不许自己拼 8765 链接。

    真机缺陷（2026-12-09）：/new 清上下文后她两次发链接都失败 —— 日志显示她先试着
    用 shell 读 phone-gateway.json 拼链接，拿不到就回「我这边没蹦出链接来」。注入文本
    是冷启动唯一的程序性记忆，必须点名唯一入口并禁止自拼。
    """

    def setUp(self):
        from pc_plugin import dsh_link_state
        self.state = dsh_link_state
        dsh_link_state.clear()
        self.addCleanup(dsh_link_state.clear)

    def test_new_session_note_points_at_tool(self):
        note = self.state.describe("new:umo")
        self.assertIn("pc_dsh_link", note)
        self.assertIn("phone-gateway", note)          # 明确禁止那条自拼路径
        self.assertNotIn("http", note)                # 注入文本里绝不带地址

    def test_old_session_record_does_not_leak_into_new_session(self):
        self.state.record_sent(PUBLIC, 0, "old:umo")  # 过期记录
        new_note = self.state.describe("new:umo")
        self.assertIn("pc_dsh_link", new_note)
        # 同一会话里刚发过：提示「别重发」，同样禁止自拼
        self.state.record_sent(PUBLIC, 10 ** 12, "same:umo")
        same = self.state.describe("same:umo")
        self.assertIn("别重发", same)
        self.assertIn("禁止用 shell", same)


class LinkResultNoBodyTest(unittest.TestCase):
    """工具返回值绝不回传链接正文（模型复述不出来，也就不会贴进回复文字）。"""

    def test_outcome_success_has_no_url(self):
        out = dsh_link_policy.outcome(mode="both", local_link=LOCAL, public_link=PUBLIC,
                                      delivered=True)
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("http", blob)
        self.assertNotIn("/p/", blob)
        self.assertTrue(out["ok"] and out["local"] and out["remote"] and out["delivered"])

    def test_outcome_failure_reports_reason_without_url(self):
        errors = {"local": "局域网入口没起来", "remote": "找不到 cloudflared",
                  "send": "公网链接直发失败（umo）"}
        out = dsh_link_policy.outcome(mode="both", local_link=LOCAL, errors=errors)
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("http", blob)
        self.assertIn("cloudflared", out["remote_error"])
        self.assertIn("直发失败", out["send_error"])


class DirectSendSignatureTest(unittest.TestCase):
    """直发通道签名契约：pc_main 按 (event, chain, tag, kind=, text=) 调用必须能work。

    真机缺陷（2026-12-09）：host_shim.try_event_send_recorded 原来没有 text 参数，
    工具内直发每次必抛 TypeError 并被吞掉，直发通道形同虚设。
    """

    def test_text_kwarg_is_accepted_and_event_send_used(self):
        from pc_plugin import host_shim

        calls = []

        class _E:
            async def send(self, chain):
                calls.append(chain)
                return True

        ok = asyncio.run(host_shim.try_event_send_recorded(
            _E(), "x", "PC_CONTROL", kind="pc_dsh_link", text="链接已经直接发给他了"))
        self.assertTrue(ok)
        # 真机 2026-12-09：event.send 要 MessageChain，直接传 str 会抛错（被吞成直发失败）。
        # 现在由 host_shim 用注入的 MessageChain/Plain 现场组装；离线降级类把参数存在 _kwargs。
        self.assertEqual(len(calls), 1)
        chain = calls[0]._kwargs.get("chain") or []
        self.assertEqual(chain[0]._kwargs.get("text"), "x")


if __name__ == "__main__":
    unittest.main()

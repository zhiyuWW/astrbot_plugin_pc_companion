# -*- coding: utf-8 -*-
"""缺陷④：插件不得替人格说话。

覆盖：①出站文本里不得再出现被禁整句模板；②只有人格明确沉默才兜底；
③兜底日志带 source=template_fallback；④默认路径不产生插件出站句。
"""

import asyncio
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BANNED = ("我理解的是", "对吗？", "我上手了", "弄完跟你说", "我接着弄", "我盯着呢")


def _sources():
    files = [ROOT / "main.py", ROOT / "port.py"] + sorted((ROOT / "pc_plugin").glob("*.py"))
    for path in files:
        yield path, path.read_text(encoding="utf-8")


class _Event:
    """最小 event 桩：真机字段只取 unified_msg_origin。"""

    def __init__(self, umo=""):
        self.unified_msg_origin = umo
        self._bg_task = "帮我打开微信"


class _Plugin:
    cfg = {}
    _pc_activity = {}

    def _deny(self, event):
        return None


def _deliver_recorder(sent):
    async def _deliver(plugin, umo, text, bvid="", kind=""):
        sent.append(str(text))
        return True, "ok"

    return _deliver


class OutboundCopyTest(unittest.TestCase):
    def setUp(self):
        from pc_plugin import pc_outbound

        pc_outbound.reset_persona_state()
        self.pc_outbound = pc_outbound

    def test_01_no_banned_template_in_outbound_text(self):
        for path, source in _sources():
            for phrase in BANNED:
                self.assertNotIn(phrase, source, "%s 仍含被禁句式：%r" % (path.name, phrase))
        from pc_plugin import pc_outbound

        allowed = set(pc_outbound.FALLBACK_COPY.values()) | {""}
        produced = [pc_outbound.fallback_text(k) for k in pc_outbound.FALLBACK_COPY]
        produced += [pc_outbound.feedback(k, facts={"task": "帮我打开微信"})[0]
                     for k in pc_outbound.FEEDBACK_KINDS]
        produced.append(pc_outbound.confirm_fallback("打开微信"))
        for text in produced:
            self.assertIn(text, allowed, "出站文本不在最小事实状态表内：%r" % (text,))
            for phrase in BANNED:
                self.assertNotIn(phrase, text)

    def test_02_fallback_only_when_persona_silent(self):
        from pc_plugin import bg_lease

        sent = []
        bg_lease.reset_for_tests(overlay=None, deliver=_deliver_recorder(sent))
        self.addCleanup(bg_lease.reset_for_tests)
        old_auth = bg_lease._task_auth
        bg_lease._task_auth = lambda: None  # 授权判据不参与本用例
        self.addCleanup(setattr, bg_lease, "_task_auth", old_auth)

        # 人格没沉默 → 不发
        ok = asyncio.run(bg_lease._maybe_start_ack(_Plugin(), _Event("umo-a"),
                                                   "pc_click", {"x": 1}))
        self.assertFalse(ok)
        self.assertEqual(sent, [])

        # 人格明确沉默 → 才允许兜底，且文本只能是兜底表里的最小事实状态
        self.pc_outbound.mark_persona_silent("umo-b", "test")
        ok2 = asyncio.run(bg_lease._maybe_start_ack(_Plugin(), _Event("umo-b"),
                                                    "pc_click", {"x": 1}))
        self.assertTrue(ok2)
        self.assertEqual(sent, [self.pc_outbound.FALLBACK_COPY["start"]])
        self.assertEqual(bg_lease.status()["ack"]["last_source"], "template_fallback")

    def test_03_fallback_log_has_source_marker(self):
        from pc_plugin import bg_lease

        sent = []
        bg_lease.reset_for_tests(overlay=None, deliver=_deliver_recorder(sent))
        self.addCleanup(bg_lease.reset_for_tests)
        old_auth = bg_lease._task_auth
        bg_lease._task_auth = lambda: None
        self.addCleanup(setattr, bg_lease, "_task_auth", old_auth)
        self.pc_outbound.mark_persona_silent("umo-c", "test")
        with self.assertLogs(self.pc_outbound.log.name, level="INFO") as logs:
            asyncio.run(bg_lease._maybe_start_ack(_Plugin(), _Event("umo-c"),
                                                  "pc_click", {"x": 1}))
        self.assertTrue(any("source=template_fallback" in line for line in logs.output),
                        logs.output)

    def test_04_default_path_has_no_plugin_outbound(self):
        from pc_plugin import bg_lease

        sent = []
        bg_lease.reset_for_tests(overlay=None, deliver=_deliver_recorder(sent))
        self.addCleanup(bg_lease.reset_for_tests)
        old_auth = bg_lease._task_auth
        bg_lease._task_auth = lambda: None
        self.addCleanup(setattr, bg_lease, "_task_auth", old_auth)
        asyncio.run(bg_lease._maybe_start_ack(_Plugin(), _Event("umo-d"),
                                              "pc_click", {"x": 1}))
        self.assertEqual(sent, [])

        async def _confirm():
            return await self.pc_outbound.confirm_ask(None, "umo-d", "帮我打开微信")

        ok, why = asyncio.run(_confirm())
        self.assertFalse(ok)
        self.assertEqual(why, "persona_first")


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""P4a 冒烟：适配层 + 低耦合模块搬迁。

只读断言，不建目录、不联网、不写新插件数据根。
"""

import asyncio
import os
import unittest
from pathlib import Path

NEW_ROOT = Path.home() / ".astrbot" / "data" / "plugin_data" / "astrbot_plugin_pc_companion"
LIFE_ROOT = Path.home() / ".astrbot" / "data" / "plugin_data" / "astrbot_plugin_better_life"

MODULES = (
    "pc_plugin.pc_paths",
    "pc_plugin.pc_log",
    "pc_plugin.pc_outbound",
    "pc_plugin.voice_hold",
    "pc_plugin.flow_run",
    "pc_plugin.fastloop",
    "pc_plugin.overlay_daemon",
    "pc_plugin.viewport_overlay",
    "pc_plugin.capability_hint",
    "pc_plugin.bg_lease",
    "pc_plugin.flow_kb",
)


class P4aAdaptersTest(unittest.TestCase):
    def test_all_new_modules_importable(self):
        for name in MODULES:
            with self.subTest(module=name):
                __import__(name)

    def test_data_root_is_not_life_plugin_root(self):
        from pc_plugin import pc_paths

        new = os.path.realpath(str(pc_paths.data_root()))
        life = os.path.realpath(str(LIFE_ROOT))
        self.assertNotEqual(new, life, "新插件数据根绝不能等于生活插件数据根")
        self.assertTrue(new.endswith("astrbot_plugin_pc_companion"), new)
        self.assertNotIn("better_life", new)
        self.assertNotEqual(os.path.realpath(str(pc_paths.logs_dir())),
                            os.path.realpath(str(LIFE_ROOT / "logs")))

    def test_cfg_point_key_api(self):
        from pc_plugin import cfg

        self.assertEqual(cfg.Config({"overlay": {"enabled": False}}).get("overlay.enabled"), False)
        self.assertEqual(cfg.Config({}).get("screen.look_cap"), 3)
        self.assertEqual(cfg.Config({}).get("no.such.key", "D"), "D")

    def test_outbound_default_sink_callable_and_no_raise(self):
        from pc_plugin import pc_outbound

        async def _go():
            self.assertEqual(len(await pc_outbound.deliver(None, "u", "hi")), 2)
            self.assertEqual(len(await pc_outbound.confirm_ask(None, "u", "打开微信")), 2)
            self.assertFalse((await pc_outbound.deliver(None, "u", ""))[0])

        asyncio.run(_go())
        text, source = pc_outbound.feedback("start", facts={"task": "帮我打开微信"})
        self.assertTrue(text)
        self.assertIn(source, ("self", "fallback", "none"))
        say, rest = pc_outbound.take_self_say("好 #SAY 我去打开微信\n正文")
        self.assertTrue(say)
        self.assertEqual(rest, "正文")
        self.assertIsInstance(pc_outbound.PERSONA_TIMEOUT_SEC, float)


if __name__ == "__main__":
    unittest.main()

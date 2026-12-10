"""宿主接线契约（B1/B2）+ 叠加层轮级生命周期（A）自检。

B1 的由来（真机反复踩的根因类别）：离线单测全绿、真机恒 False —— main.py 把某个对象 /
属性名传给 pc_plugin 模块，而模块 getattr 的名字对不上（P4b 拆分后 _deny / cfg 别名缺失
⇒ 管理员恒判 False、操作提示框从不注入）。这里用 is 身份 + 属性存在性把契约钉死。

A 的由来（用户口径）：操作提示框要在「开始操作前的第一条命令」之前显示、在所有电脑操作
真正结束后才退出；此前 begin 只挂在 pc_* 工具内部，没走到工具就永不出现。
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import tempfile
import time
import types
import unittest
from unittest import mock

import main
from pc_plugin import bg_lease, capability_hint, continue_run, pc_main, voice_hint


class _StubStar:
    def __init__(self, context=None):
        self.context = context


class _Event:
    """最小事件桩：私聊 + 指定 uid（_private / _admin 只读这几个属性）。"""

    def __init__(self, uid="100001", private=True, text="帮我在访达里新建一个文件夹"):
        self.unified_msg_origin = "aiocqhttp:FriendMessage:%s" % uid
        self.message_str = text
        self.is_private_chat = lambda: private
        self.message_obj = types.SimpleNamespace(
            sender=types.SimpleNamespace(user_id=uid))


def _make_plugin():
    """真实 PCControlPlugin 实例（离线构造：桩掉 Star 基类/目录/线程/配置解析/续跑钩子）。"""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="pc-wire-"))
    with mock.patch.object(pc_main, "Star", _StubStar), \
            mock.patch.object(pc_main, "rotate_if_larger", lambda *a, **k: None), \
            mock.patch.object(pc_main.os, "makedirs"), \
            mock.patch.object(pc_main.threading, "Thread"), \
            mock.patch.object(pc_main.fastloop, "plan_tool_enabled",
                              lambda *a, **k: None), \
            mock.patch("pc_plugin.pc_paths.data_root", lambda: tmp), \
            mock.patch("pc_plugin.pc_paths.logs_dir", lambda: tmp), \
            mock.patch("pc_plugin.pc_paths.state_dir", lambda: tmp), \
            mock.patch("pc_plugin.pc_paths.artifacts_dir", lambda: tmp):
        return pc_main.PCControlPlugin(None, {})


# ------------------------------------------------------------------ B1：宿主接线契约
class HostWiringTest(unittest.TestCase):
    def setUp(self):
        self.plugin = _make_plugin()
        self.star = main.PcCompanionStar.__new__(main.PcCompanionStar)
        self.star._pc_plugin = self.plugin

    def test_build_pc_plugin_returns_pc_control_plugin(self):
        plugin, module = main._build_pc_plugin(None, {})
        self.assertIs(module, pc_main)
        self.assertIsInstance(plugin, pc_main.PCControlPlugin)

    def test_each_hook_passes_the_same_pc_control_plugin(self):
        captured = []

        async def _cap_request(p, e, r):
            captured.append(("llm_request/capability_hint.on_request", p))

        async def _bg_start(p, e, t, a=None):
            captured.append(("using_llm_tool/bg_lease.on_tool_start", p))

        async def _bg_end(p, e, t, a, res):
            captured.append(("tool_respond/bg_lease.on_tool_end", p))

        def _observe(p, e, t, res):
            captured.append(("tool_respond/continue_run.observe_tool", p))

        async def _cap_respond(p, e, t, a, res):
            captured.append(("tool_respond/capability_hint.on_tool_respond", p))
            return None

        async def _agent_done(p, e, ctx=None, resp=None):
            captured.append(("agent_done/continue_run.on_agent_done", p))

        event = _Event()
        req = types.SimpleNamespace(system_prompt="", extra_user_content_parts=[])
        tool = types.SimpleNamespace(name="pc_click")
        with mock.patch.object(continue_run, "note_user_activity", lambda e: None), \
                mock.patch.object(voice_hint, "inject_hint", lambda r: ""), \
                mock.patch.object(capability_hint, "on_request", _cap_request), \
                mock.patch.object(bg_lease, "on_tool_start", _bg_start), \
                mock.patch.object(bg_lease, "on_tool_end", _bg_end), \
                mock.patch.object(continue_run, "observe_tool", _observe), \
                mock.patch.object(capability_hint, "on_tool_respond", _cap_respond), \
                mock.patch.object(continue_run, "on_agent_done", _agent_done):
            asyncio.run(self.star.on_llm_request(event, req))
            asyncio.run(self.star.on_using_llm_tool(event, tool, {}))
            asyncio.run(self.star.on_llm_tool_respond(event, tool, {}, {"ok": True}))
            asyncio.run(self.star.on_agent_done(event, None, None))
        names = [name for name, _ in captured]
        for expected in ("llm_request/capability_hint.on_request",
                         "using_llm_tool/bg_lease.on_tool_start",
                         "tool_respond/bg_lease.on_tool_end",
                         "tool_respond/continue_run.observe_tool",
                         "tool_respond/capability_hint.on_tool_respond",
                         "agent_done/continue_run.on_agent_done"):
            self.assertIn(expected, names, "hook 未把 plugin 传给 %s" % expected)
        for name, passed in captured:
            self.assertIs(passed, self.plugin,
                          "%s 拿到的不是 self._pc_plugin（对象身份不一致）" % name)
            self.assertIsInstance(passed, pc_main.PCControlPlugin, name)

    def test_plugin_has_attributes_pc_modules_getattr(self):
        required = ("_deny", "cfg", "ax_cache", "_last_click_at", "_pc_activity")
        missing = [name for name in required if not hasattr(self.plugin, name)]
        self.assertEqual(missing, [],
                         "PCControlPlugin 缺少 pc_plugin 模块 getattr 的属性：%s" % missing)
        self.assertTrue(callable(self.plugin._deny))
        self.assertIsInstance(self.plugin.cfg, dict)
        self.assertEqual(self.plugin.ax_cache, {})
        self.assertEqual(self.plugin._pc_activity, {})
        self.assertEqual(self.plugin._last_click_at, 0.0)


# ------------------------------------------------------------------ B2：管理员判据
class AdminGateTest(unittest.TestCase):
    def test_admin_true_for_whitelisted_uid(self):
        allowed = {"100001"}
        plugin = mock.Mock()
        plugin._deny = (lambda event: None
                        if str(event.message_obj.sender.user_id) in allowed
                        else "这个功能只对管理员开放")
        self.assertTrue(capability_hint._admin(plugin, _Event(uid="100001")))
        self.assertFalse(capability_hint._admin(plugin, _Event(uid="123456")))


# ------------------------------------------------------------------ A：轮级意图驱动生命周期
class _FakeDaemon:
    def __init__(self, active=False, app="Finder"):
        self.active = active
        self.app = app
        self.calls = []

    def status(self):
        return {"session_active": self.active, "app": self.app}

    def begin(self, reason=""):
        self.calls.append(("begin", reason))
        self.active = True
        return True

    def renew(self, **kwargs):
        self.calls.append(("renew", kwargs.get("reason", "")))
        return True

    def end(self, reason=""):
        self.calls.append(("end", reason))
        self.active = False
        return True

    def active_for_hint(self, idle_sec=None):
        return self.active


class OverlayLifecycleTest(unittest.TestCase):
    def setUp(self):
        capability_hint._OVERLAY_LIFE.clear()
        self.daemon = _FakeDaemon()
        self.plugin = types.SimpleNamespace(_deny=lambda event: None, cfg={})
        self.event = _Event()
        patcher = mock.patch.object(capability_hint, "_overlay_daemon_mod",
                                    lambda: self.daemon)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_hit_opens_before_first_command_and_renews_after(self):
        capability_hint._overlay_round_hit(self.plugin, self.event)
        self.assertEqual(self.daemon.calls, [("begin", "hint")])
        capability_hint._overlay_round_hit(self.plugin, self.event)
        self.assertEqual(self.daemon.calls, [("begin", "hint"), ("renew", "hint")])

    def test_two_miss_turns_close_overlay(self):
        capability_hint._overlay_round_hit(self.plugin, self.event)
        self.daemon.calls.clear()
        capability_hint._overlay_round_enter(self.plugin, self.event)
        capability_hint._overlay_round_settle(self.plugin, self.event)
        self.assertEqual(self.daemon.calls, [], "1 轮未命中不得收（跨轮操作要继续显示）")
        capability_hint._overlay_round_enter(self.plugin, self.event)
        capability_hint._overlay_round_settle(self.plugin, self.event)
        self.assertEqual(self.daemon.calls, [("end", "idle-turns")])

    def test_pc_tool_call_resets_miss_streak(self):
        capability_hint._overlay_round_hit(self.plugin, self.event)
        self.daemon.calls.clear()
        capability_hint._overlay_round_enter(self.plugin, self.event)
        capability_hint._overlay_note_tool(
            self.plugin, self.event, types.SimpleNamespace(name="pc_click"))
        capability_hint._overlay_round_settle(self.plugin, self.event)
        self.assertEqual(self.daemon.calls, [], "期间有 pc_* 工具调用不得收尾")

    def test_ttl_closes_after_no_activity(self):
        capability_hint._overlay_round_hit(self.plugin, self.event)
        state = capability_hint._overlay_life(
            capability_hint._overlay_life_key(self.event))
        state["last_activity"] = (time.time()
                                  - capability_hint.OVERLAY_SAFETY_TTL_SEC - 10)
        self.daemon.calls.clear()
        capability_hint._overlay_round_enter(self.plugin, self.event)
        self.assertIn(("end", "ttl"), self.daemon.calls)

    def test_on_request_is_async_entry_with_lifecycle_hooks(self):
        self.assertTrue(asyncio.iscoroutinefunction(capability_hint.on_request))
        self.assertTrue(hasattr(capability_hint, "_overlay_round_enter"))
        self.assertTrue(hasattr(capability_hint, "_overlay_round_settle"))

    def test_idle_turns_config_key_declared_both_sides(self):
        from pc_plugin import cfg as plugin_cfg

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "_conf_schema.json"), encoding="utf-8") as handle:
            schema = json.load(handle)

        def leaves(node, prefix=""):
            found = set()
            for key, value in node.items():
                if isinstance(value, dict) and value.get("type") == "object":
                    found |= leaves(value.get("items") or {}, prefix + key + ".")
                else:
                    found.add(prefix + key)
            return found

        self.assertEqual(leaves(schema), set(plugin_cfg.DEFAULTS))
        self.assertIn("overlay.idle_turns", plugin_cfg.DEFAULTS)


if __name__ == "__main__":
    unittest.main()

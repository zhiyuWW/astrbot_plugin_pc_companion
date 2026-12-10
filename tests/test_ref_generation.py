"""元素 ref ↔ 观测代际绑定（A1-A3/A5）：旧代际/窗口变化拒绝且零副作用、正常路径照常、歧义拒绝。

设计口径（三份 GitHub 高星调研共识第一项）：ref 必须绑定观测代际 snapshot；动作前必须
重新校验；不符 → 结构化失败（STALE_REF / WINDOW_CHANGED），绝不能静默点错位置。
这里全部离线：monkeypatch pc_ax / pc_native，假插件事件，不触屏、不依赖 AstrBot。
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import tempfile
import time
import types
import unittest
from unittest import mock

from pc_plugin import flow_run, pc_main


class _Event:
    """最小事件桩（_cua_deny/_l15_deny 已被替换，不需要真实消息体）。"""

    unified_msg_origin = "aiocqhttp:FriendMessage:100001"
    message_str = "点一下"

    def __init__(self):
        self.message_obj = types.SimpleNamespace(
            sender=types.SimpleNamespace(user_id="100001"))


def _make_plugin():
    """真实 PCControlPlugin 实例（离线构造，同 tests/test_host_wiring.py 的做法）。"""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="pc-refgen-"))
    with mock.patch.object(pc_main, "Star", type("_S", (), {"__init__": lambda self, ctx=None: None})), \
            mock.patch.object(pc_main, "rotate_if_larger", lambda *a, **k: None), \
            mock.patch.object(pc_main.os, "makedirs"), \
            mock.patch.object(pc_main.threading, "Thread"), \
            mock.patch("pc_plugin.pc_paths.data_root", lambda: tmp), \
            mock.patch("pc_plugin.pc_paths.logs_dir", lambda: tmp), \
            mock.patch("pc_plugin.pc_paths.state_dir", lambda: tmp), \
            mock.patch("pc_plugin.pc_paths.artifacts_dir", lambda: tmp):
        return pc_main.PCControlPlugin(None, {})


async def _async_none(*_a, **_k):
    return None


def _async_dict(value):
    async def _f(*_a, **_k):
        return value
    return _f


class _Harness:
    """把 PCControlPlugin 上所有真实 IO 换成桩，只保留被测动作路径。"""

    def __init__(self, window=None):
        self.plugin = _make_plugin()
        p = self.plugin
        p._cua_deny = lambda event: None
        p._l15_deny = _async_none
        p._cua_rate_ok = lambda: True
        p._pc_audit = _async_none
        p._front_window_for_click = _async_dict(window or {})
        p._chess_turn_of = _async_dict({})
        p._chess_verify_move = _async_dict({})
        p._note_pc_activity = lambda *_a, **_k: None
        p._front_app = _async_dict("")
        p._overlay_touch = lambda *_a, **_k: None
        p._uid = lambda event: "100001"
        self.event = _Event()
        self.calls = []

    def patch_ax(self, bounds_ok=True):
        def _bounds(ref):
            return ({"ok": True, "x": 10, "y": 20, "width": 30, "height": 40}
                    if bounds_ok else {"ok": False, "code": "NO_BOUNDS"})

        def _click(ref, button="left", clicks=1):
            self.calls.append(("click", str(ref), str(button), int(clicks)))
            return {"ok": True, "delivery": "delivered_verified"}

        def _type(ref, text):
            self.calls.append(("type", str(ref), str(text)))
            return {"ok": True, "verification": "value"}

        def _snap(app="", window_id="", interactive_only=True, max_depth=8):
            return {"ok": True, "app": "Finder", "snapshot_id": "s1",
                    "elements": [{"ref": "@s1:e5", "role": "button", "name": "OK"}]}

        return [mock.patch.object(pc_main.pc_ax, "bounds", _bounds),
                mock.patch.object(pc_main.pc_ax, "click", _click),
                mock.patch.object(pc_main.pc_ax, "type_text", _type),
                mock.patch.object(pc_main.pc_ax, "snapshot", _snap),
                mock.patch.object(pc_main.pc_ax, "last_app", lambda: "Finder"),
                mock.patch.object(pc_main.pc_native, "click_probe_begin", lambda *_a: None),
                mock.patch.object(pc_main.pc_native, "click_probe_end", lambda *_a: None),
                mock.patch.object(pc_main.pc_native, "hash_backend", lambda: "sha256"),
                mock.patch.object(pc_main.pc_native, "ax_trusted", lambda: False)]

    def seed_observation(self, snapshot="s1", pid=100, title="Win A", age=0.0):
        self.plugin._r78_obs = {"latest": {
            "snapshot": snapshot, "app": "Finder", "pid": int(pid),
            "window_title": str(title), "focused": True,
            "origin": "cocoa_bottom_left", "at": time.time() - float(age), "count": 1}}

    def click(self, ref):
        return json.loads(asyncio.run(pc_main.PCControlPlugin.pc_click(
            self.plugin, self.event, ref=ref)))

    def type(self, ref, text="hello"):
        return json.loads(asyncio.run(pc_main.PCControlPlugin.pc_type(
            self.plugin, self.event, text=text, ref=ref)))


class RefGenerationTest(unittest.TestCase):
    def setUp(self):
        self.h = _Harness()
        self._patches = self.h.patch_ax()
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(self._patches)])

    def test_ref_generation_parsing(self):
        self.assertEqual(pc_main._ref_generation("@s1:e13"), "s1")
        self.assertEqual(pc_main._ref_generation("  @snap_2:e7 "), "snap_2")
        for bad in ("", "s1:e13", "@s1", "@s1:e", "@s1:x3", "@s1:e1 extra"):
            self.assertEqual(pc_main._ref_generation(bad), "", bad)

    def test_click_old_generation_is_rejected_without_side_effect(self):
        self.h.seed_observation(snapshot="s2")
        out = self.h.click("@s1:e5")
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "STALE_REF")
        self.assertEqual(self.h.calls, [], "旧代际 ref 必须零副作用（不许点）")

    def test_type_old_generation_is_rejected_without_side_effect(self):
        self.h.seed_observation(snapshot="s2")
        out = self.h.type("@s1:e7")
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "STALE_REF")
        self.assertEqual(self.h.calls, [], "旧代际 ref 必须零副作用（不许输入）")

    def test_window_changed_is_rejected_without_side_effect(self):
        self.h.seed_observation(snapshot="s1", pid=100, title="Win A")
        self.h.plugin._front_window_for_click = _async_dict(
            {"pid": 200, "window_title": "Win A"})
        out = self.h.click("@s1:e5")
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "WINDOW_CHANGED")
        self.assertEqual(self.h.calls, [])

    def test_expired_observation_is_rejected(self):
        self.h.seed_observation(snapshot="s1", age=601.0)
        out = self.h.click("@s1:e5")
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "STALE_REF")
        self.assertEqual(self.h.calls, [])

    def test_current_generation_still_works(self):
        self.h.seed_observation(snapshot="s1")
        out = self.h.click("@s1:e5")
        self.assertTrue(out["ok"], out)
        self.assertEqual([c[0] for c in self.h.calls], ["click"])
        self.assertEqual(self.h.calls[0][1], "@s1:e5")

    def test_current_generation_type_still_works(self):
        self.h.seed_observation(snapshot="s1")
        out = self.h.type("@s1:e7", "晴天")
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.h.calls, [("type", "@s1:e7", "晴天")])

    def test_no_baseline_is_fail_open_but_unbound(self):
        # 插件刚重启/快照没报 snapshot_id：没有可比的代际基线 → 不拦动作，也不假装校验过。
        self.h.plugin._r78_obs = {}
        st = pc_main._ref_stale_check(self.h.plugin, "@s1:e5")
        self.assertTrue(st["ok"])
        self.assertFalse(st["bound"])

    def test_plan_check_ref_uses_generation(self):
        self.h.seed_observation(snapshot="s2")
        st = pc_main._plan_check_ref(self.h.plugin, "@s1:e5")
        self.assertFalse(st["ok"])
        self.assertEqual(st["code"], "STALE_REF")
        self.h.seed_observation(snapshot="s1")
        self.assertTrue(pc_main._plan_check_ref(self.h.plugin, "@s1:e5")["ok"])

    def test_denial_is_structured_failure_not_plain_text(self):
        # 总开关关闭时 _cua_deny 返回中文纯文本；必须以 ok=false 结构回包，不能被 port 当成成功。
        self.h.plugin._cua_deny = lambda event: pc_main.pc_cua.CUA_OFF_MSG
        out = self.h.click("@s1:e5")
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "BLOCKED")
        self.assertEqual(self.h.calls, [])

    def test_empty_type_text_is_structured_failure(self):
        out = json.loads(asyncio.run(pc_main.PCControlPlugin.pc_type(
            self.h.plugin, self.h.event, text="", ref="")))
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "EMPTY")


class AmbiguityTest(unittest.TestCase):
    """目标不唯一：pc_flow 的模糊匹配多候选取第一个会被判歧义拒跑（不是取第一个）。"""

    def _step(self):
        return {"n": 1, "action": "click", "names": ["搜索"], "label": "搜索"}

    def _deps(self, total):
        matches = [{"ref": "@s1:e3", "role": "button", "name": "搜索"},
                   {"ref": "@s1:e9", "role": "button", "name": "搜索"}]
        return {"find": lambda name: {"ok": True, "total": total,
                                      "matches": matches[:max(1, total)]},
                "bounds": lambda ref: {"ok": True, "x": 1, "y": 2,
                                       "width": 10, "height": 12}}

    def test_multi_match_is_rejected_not_first(self):
        ok, diff = flow_run.resolve_step(self._step(), self._deps(2))
        self.assertFalse(ok)
        self.assertEqual(diff["kind"], "ambiguous")
        self.assertEqual(diff["total"], 2)

    def test_single_match_resolves(self):
        ok, diff = flow_run.resolve_step(self._step(), self._deps(1))
        self.assertTrue(ok, diff)


if __name__ == "__main__":
    unittest.main()

"""P2-b 动作前四道闸：可交互 / 视口 / 遮挡 / 窗口身份 —— 纯逻辑 + 真实 pc_click 路径。

覆盖：四道闸各自通过/拒绝、unknown 语义、调用顺序、D 闸复用 P1-a 窗口身份，
以及「闸门拒绝时零副作用」（打桩动作函数并断言一次都没调用）。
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

from pc_core import pc_core
from pc_plugin import pc_main

VIEW = {"x": 0, "y": 0, "width": 1000, "height": 1000}
BOUNDS = {"ok": True, "x": 100, "y": 100, "width": 20, "height": 20}
TARGET = {"app": "Finder", "pid": 100, "title": "Win A", "visible": True,
          "bounds": {"x": 0, "y": 0, "width": 1000, "height": 1000}}


class _Event:
    unified_msg_origin = "aiocqhttp:FriendMessage:100001"
    message_str = "点一下"

    def __init__(self):
        self.message_obj = types.SimpleNamespace(
            sender=types.SimpleNamespace(user_id="100001"))


def _make_plugin():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="pc-gates-"))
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
    """真实 PCControlPlugin + 全 IO 打桩（不触屏、不 subprocess）。"""

    def __init__(self, elements=None, windows=None, bounds=BOUNDS,
                 fp_before="FP", fp_after="FP"):
        self.plugin = _make_plugin()
        self.event = _Event()
        self.calls = []
        self.elements = list(elements or [])
        self.windows = list(windows if windows is not None else [dict(TARGET)])
        p = self.plugin
        p._cua_deny = lambda event: None
        p._l15_deny = _async_none
        p._cua_rate_ok = lambda: True
        p._pc_audit = _async_none
        p._front_window_for_click = _async_dict({"pid": 100, "window_title": "Win A"})
        p._chess_turn_of = _async_dict({})
        p._chess_verify_move = _async_dict({})
        p._note_pc_activity = lambda *_a, **_k: None
        p._front_app = _async_dict("")
        p._overlay_touch = lambda *_a, **_k: None
        p._uid = lambda event: "100001"
        self._patches = [
            mock.patch.object(pc_main.pc_ax, "bounds",
                              lambda ref: dict(bounds)),
            mock.patch.object(pc_main.pc_ax, "click", self._click),
            mock.patch.object(pc_main.pc_ax, "type_text", self._type),
            mock.patch.object(pc_main.pc_ax, "snapshot",
                              lambda *a, **k: {"ok": True, "app": "Finder",
                                               "snapshot_id": "s1",
                                               "elements": self.elements}),
            mock.patch.object(pc_main.pc_ax, "last_app", lambda: "Finder"),
            mock.patch.object(pc_main.pc_ax, "element_info",
                              lambda ref: {"ok": True, "role": "AXButton", "states": []}),
            mock.patch.object(pc_main.pc_ax, "window_list",
                              lambda app="": {"ok": True, "windows": self.windows}),
            mock.patch.object(pc_main.pc_native, "screen_geometry",
                              lambda: {"size": [1000, 1000], "origin": [0, 0]}),
            mock.patch.object(pc_main.pc_native, "click_probe_begin", lambda *_a: None),
            mock.patch.object(pc_main.pc_native, "click_probe_end", lambda *_a: None),
            mock.patch.object(pc_main.pc_native, "hash_backend", lambda: "sha256"),
            mock.patch.object(pc_main.pc_native, "input_block_reason", return_value=""),
            mock.patch.object(pc_main.pc_native, "ax_trusted", lambda: False),
            mock.patch.object(pc_main, "_ax_elements_cached",
                              lambda plugin, app: list(self.elements)),
            mock.patch.object(pc_main, "_ax_fp_cached", lambda *a, **k: fp_before),
            mock.patch.object(pc_main, "_ax_fingerprint", lambda els: fp_after),
            mock.patch.object(pc_main, "_ax_store", lambda *a, **k: None),
        ]
        for patch in self._patches:
            patch.start()

    def _click(self, ref, button="left", clicks=1):
        self.calls.append(("click", str(ref)))
        return {"ok": True, "delivery": "delivered_verified"}

    def _type(self, ref, text):
        self.calls.append(("type", str(ref)))
        return {"ok": True, "verification": "value"}

    def seed(self, snapshot="s1", pid=100, title="Win A"):
        self.plugin._r78_obs = {"latest": {
            "snapshot": snapshot, "app": "Finder", "pid": int(pid),
            "window_title": str(title), "focused": True,
            "origin": "cocoa_bottom_left", "at": time.time(), "count": 1}}

    def click(self, ref="@s1:e5"):
        return json.loads(asyncio.run(pc_main.PCControlPlugin.pc_click(
            self.plugin, self.event, ref=ref)))

    def close(self):
        for patch in reversed(self._patches):
            patch.stop()


class GatePureTest(unittest.TestCase):
    def test_interactive_static_text_rejected(self):
        r = pc_core.gate_interactive(role="AXStaticText", states=[])
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], "NOT_INTERACTIVE")

    def test_interactive_disabled_state_rejected(self):
        r = pc_core.gate_interactive(role="AXButton", states=["AXEnabled=0"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], "NOT_INTERACTIVE")

    def test_interactive_enabled_button_passes(self):
        r = pc_core.gate_interactive(role="AXButton", states=["enabled"])
        self.assertTrue(r["ok"])
        self.assertTrue(r["known"])

    def test_interactive_missing_metadata_is_unknown(self):
        r = pc_core.gate_interactive(role="", states=[])
        self.assertTrue(r["ok"])
        self.assertFalse(r["known"])

    def test_viewport_outside_rejected(self):
        r = pc_core.gate_viewport({"x": 5000, "y": 5000, "width": 10, "height": 10}, VIEW)
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], "OUT_OF_VIEWPORT")

    def test_viewport_partial_overlap_passes(self):
        r = pc_core.gate_viewport({"x": 995, "y": 995, "width": 50, "height": 50}, VIEW)
        self.assertTrue(r["ok"])

    def test_viewport_unknown_bounds_passes_unknown(self):
        r = pc_core.gate_viewport(None, VIEW)
        self.assertTrue(r["ok"])
        self.assertFalse(r["known"])

    def test_occlusion_covering_window_rejected(self):
        cover = {"app": "Finder", "pid": 100, "title": "Pop",
                 "visible": True, "bounds": {"x": 0, "y": 0, "width": 300, "height": 300}}
        r = pc_core.gate_occlusion(BOUNDS, [cover, dict(TARGET)], target_pid=100)
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], "OCCLUDED")
        self.assertEqual(r["occluded_by"]["title"], "Pop")

    def test_occlusion_clear_passes(self):
        r = pc_core.gate_occlusion(BOUNDS, [dict(TARGET)], target_pid=100)
        self.assertTrue(r["ok"])
        self.assertTrue(r["known"])

    def test_occlusion_without_windows_is_unknown(self):
        r = pc_core.gate_occlusion(BOUNDS, [], target_pid=100)
        self.assertTrue(r["ok"])
        self.assertFalse(r["known"])

    def test_action_gates_order_first_failure(self):
        # 同时静态文本 + 视口外：按 a→b→c→d 顺序，先报 A 闸。
        verdict = pc_core.action_gates(role="AXStaticText", bounds=
                                       {"x": 9000, "y": 9000, "width": 5, "height": 5},
                                       viewport=VIEW, windows=[dict(TARGET)],
                                       target_pid=100)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["code"], "NOT_INTERACTIVE")
        self.assertEqual(verdict["gate"], "interactive")

    def test_action_gates_window_identity_rejected(self):
        verdict = pc_core.action_gates(
            role="AXButton", bounds=BOUNDS, viewport=VIEW,
            windows=[dict(TARGET)], target_pid=100,
            window_check={"ok": False, "code": "WINDOW_CHANGED", "reason": "pid 变了"})
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["code"], "WINDOW_CHANGED")
        self.assertEqual(verdict["gates"]["interactive"], "pass")


class WindowIdentityTest(unittest.TestCase):
    def test_pid_change_reuses_p1a_and_returns_window_changed(self):
        class P:
            pass
        plugin = P()
        plugin._r78_obs = {"latest": {
            "snapshot": "s1", "app": "Finder", "pid": 100, "window_title": "Win A",
            "focused": True, "origin": "cocoa_bottom_left", "at": time.time()}}
        r = pc_main._gate_window_identity(plugin, "@s1:e5",
                                          current={"pid": 200, "window_title": "Win A"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], "WINDOW_CHANGED")

    def test_same_identity_passes(self):
        class P:
            pass
        plugin = P()
        plugin._r78_obs = {"latest": {
            "snapshot": "s1", "app": "Finder", "pid": 100, "window_title": "Win A",
            "focused": True, "origin": "cocoa_bottom_left", "at": time.time()}}
        r = pc_main._gate_window_identity(plugin, "@s1:e5",
                                          current={"pid": 100, "window_title": "Win A"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["bound"])


class GateClickIntegrationTest(unittest.TestCase):
    def _run(self, elements, windows=None, bounds=BOUNDS):
        h = _Harness(elements=elements, windows=windows, bounds=bounds)
        self.addCleanup(h.close)
        h.seed()
        return h, h.click()

    def test_static_text_rejected_with_zero_side_effect(self):
        h, out = self._run([{"ref": "@s1:e5", "role": "AXStaticText", "name": "标签"}])
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "NOT_INTERACTIVE")
        self.assertFalse(out["executed"])
        self.assertIsNone(out["verified"])
        self.assertEqual(h.calls, [], "闸门拒绝必须零副作用（不许调用动作函数）")

    def test_out_of_viewport_rejected_with_zero_side_effect(self):
        h, out = self._run([{"ref": "@s1:e5", "role": "AXButton"}],
                           bounds={"ok": True, "x": 5000, "y": 5000,
                                   "width": 10, "height": 10})
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "OUT_OF_VIEWPORT")
        self.assertEqual(h.calls, [])

    def test_occluded_rejected_with_zero_side_effect(self):
        cover = {"app": "Finder", "pid": 100, "title": "Pop", "visible": True,
                 "bounds": {"x": 0, "y": 0, "width": 300, "height": 300}}
        h, out = self._run([{"ref": "@s1:e5", "role": "AXButton"}],
                           windows=[cover, dict(TARGET)])
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "OCCLUDED")
        self.assertEqual(h.calls, [])

    def test_window_changed_rejected_with_zero_side_effect(self):
        h = _Harness(elements=[{"ref": "@s1:e5", "role": "AXButton"}])
        self.addCleanup(h.close)
        h.seed()
        h.plugin._front_window_for_click = _async_dict(
            {"pid": 200, "window_title": "Win A"})
        out = h.click()
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "WINDOW_CHANGED")
        self.assertEqual(h.calls, [])

    def test_all_gates_pass_executes_and_reports_gate_states(self):
        h, out = self._run([{"ref": "@s1:e5", "role": "AXButton", "name": "OK"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual([c[0] for c in h.calls], ["click"])
        self.assertTrue(out["executed"])
        self.assertEqual(out["gates"], {"interactive": "pass", "viewport": "pass",
                                        "occluded": "pass", "window": "pass"})


if __name__ == "__main__":
    unittest.main()

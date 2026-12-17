"""P2-b effect witness：动作后回读校验三态 + pc_batch 逐步回执「执行/生效分开」。

覆盖：changed=true（AX / 像素两路）、changed=false（明确无变化）、changed=null/basis=none
（无法判定，禁止假装成功），以及 pc_batch 单步回执里的 executed/verified/witness 字段。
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
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="pc-witness-"))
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
    def __init__(self, fp_before="FP", fp_after="FP", snapshot_ok=True,
                 probe_end=None, type_verification="value"):
        self.plugin = _make_plugin()
        self.event = _Event()
        self.calls = []
        self.elements = [{"ref": "@s1:e5", "role": "AXButton", "name": "OK"}]
        self.fp_before = fp_before
        self.fp_after = fp_after
        self.snapshot_ok = snapshot_ok
        self.probe_end = probe_end
        self.type_verification = type_verification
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
            mock.patch.object(pc_main.pc_ax, "bounds", lambda ref: dict(BOUNDS)),
            mock.patch.object(pc_main.pc_ax, "click", self._click),
            mock.patch.object(pc_main.pc_ax, "type_text", self._type),
            mock.patch.object(pc_main.pc_ax, "snapshot", self._snap),
            mock.patch.object(pc_main.pc_ax, "last_app", lambda: "Finder"),
            mock.patch.object(pc_main.pc_ax, "element_info",
                              lambda ref: {"ok": True, "role": "AXButton", "states": []}),
            mock.patch.object(pc_main.pc_ax, "window_list",
                              lambda app="": {"ok": True, "windows": [dict(TARGET)]}),
            mock.patch.object(pc_main.pc_native, "screen_geometry",
                              lambda: {"size": [1000, 1000], "origin": [0, 0]}),
            mock.patch.object(pc_main.pc_native, "click_probe_begin", lambda *_a: None),
            mock.patch.object(pc_main.pc_native, "click_probe_end",
                              lambda *_a: self.probe_end),
            mock.patch.object(pc_main.pc_native, "hash_backend", lambda: "sha256"),
            mock.patch.object(pc_main.pc_native, "input_block_reason", return_value=""),
            mock.patch.object(pc_main.pc_native, "ax_trusted", lambda: False),
            mock.patch.object(pc_main, "_ax_elements_cached",
                              lambda plugin, app: list(self.elements)),
            mock.patch.object(pc_main, "_ax_fp_cached",
                              lambda *a, **k: self.fp_before),
            mock.patch.object(pc_main, "_ax_fingerprint", lambda els: self.fp_after),
            mock.patch.object(pc_main, "_ax_store", lambda *a, **k: None),
        ]
        for patch in self._patches:
            patch.start()

    def _snap(self, *a, **k):
        if not self.snapshot_ok:
            return {"ok": False, "code": "AX_ERROR"}
        return {"ok": True, "app": "Finder", "snapshot_id": "s1",
                "elements": list(self.elements)}

    def _click(self, ref, button="left", clicks=1):
        self.calls.append(("click", str(ref)))
        return {"ok": True, "delivery": "delivered_verified"}

    def _type(self, ref, text):
        self.calls.append(("type", str(ref)))
        return {"ok": True, "verification": self.type_verification}

    def seed(self):
        self.plugin._r78_obs = {"latest": {
            "snapshot": "s1", "app": "Finder", "pid": 100,
            "window_title": "Win A", "focused": True,
            "origin": "cocoa_bottom_left", "at": time.time(), "count": 1}}

    def click(self):
        return json.loads(asyncio.run(pc_main.PCControlPlugin.pc_click(
            self.plugin, self.event, ref="@s1:e5")))

    def close(self):
        for patch in reversed(self._patches):
            patch.stop()


class WitnessPureTest(unittest.TestCase):
    def test_ax_changed_true(self):
        w = pc_core.effect_witness(ax_changed=True, pixel_changed=None)
        self.assertEqual((w["changed"], w["basis"]), (True, "ax_diff"))

    def test_pixel_only_change_true(self):
        w = pc_core.effect_witness(ax_changed=False, pixel_changed=True)
        self.assertEqual((w["changed"], w["basis"]), (True, "pixel_diff"))

    def test_both_unchanged_false(self):
        w = pc_core.effect_witness(ax_changed=False, pixel_changed=False)
        self.assertIs(w["changed"], False)

    def test_no_evidence_is_none(self):
        w = pc_core.effect_witness()
        self.assertIsNone(w["changed"])
        self.assertEqual(w["basis"], "none")

    def test_ax_read_unchanged_pixel_unknown_is_false(self):
        w = pc_core.effect_witness(ax_changed=False, pixel_changed=None)
        self.assertIs(w["changed"], False)
        self.assertEqual(w["basis"], "ax_diff")


class BatchStepWitnessTest(unittest.TestCase):
    def test_passthrough_witness(self):
        w = pc_main._batch_step_witness(
            {"witness": {"changed": True, "basis": "pixel_diff"}})
        self.assertIs(w["changed"], True)
        self.assertEqual(w["basis"], "pixel_diff")

    def test_legacy_changed_becomes_pixel_diff(self):
        w = pc_main._batch_step_witness({"changed": True})
        self.assertIs(w["changed"], True)
        self.assertEqual(w["basis"], "pixel_diff")

    def test_missing_evidence_is_none(self):
        w = pc_main._batch_step_witness({})
        self.assertIsNone(w["changed"])
        self.assertEqual(w["basis"], "none")

    def test_undetermined_witness_stays_none(self):
        w = pc_main._batch_step_witness({"witness": {"changed": None, "basis": "none"}})
        self.assertIsNone(w["changed"])


class ClickWitnessIntegrationTest(unittest.TestCase):
    def test_late_update_refreshes_unchanged_tree_once(self):
        h = _Harness()
        self.addCleanup(h.close)
        h.seed()
        with mock.patch.object(pc_main.pc_native, "click_probe_begin", return_value={"rect": [1,2,3,4]}), \
                mock.patch.object(pc_main.pc_native, "click_probe_end", return_value={"changed": True}), \
                mock.patch.object(pc_main, "_ax_fingerprint", side_effect=["FP", "new"]), \
                mock.patch.object(pc_main.pc_ax, "snapshot", side_effect=h._snap) as snaps:
            out = h.click()
        self.assertEqual(snaps.call_count, 2)
        self.assertTrue(out["ax_verified"])
        self.assertEqual(len(h.calls), 1)

    def test_cancelled_observation_does_not_replay_click(self):
        h = _Harness()
        self.addCleanup(h.close)
        h.seed()
        with mock.patch.object(pc_main.pc_native, "click_probe_begin", return_value={"rect": [1,2,3,4]}), \
                mock.patch.object(pc_main.pc_native, "click_probe_end", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                h.click()
        self.assertEqual(len(h.calls), 1)

    def test_pixel_failure_keeps_ax_evidence(self):
        h = _Harness(fp_after="new")
        self.addCleanup(h.close)
        h.seed()
        with mock.patch.object(pc_main.pc_native, "click_probe_begin", return_value={"rect": [1,2,3,4]}), \
                mock.patch.object(pc_main.pc_native, "click_probe_end", side_effect=OSError):
            self.assertTrue(h.click()["ax_verified"])
        self.assertEqual(len(h.calls), 1)

    def test_post_click_reads_overlap_without_replaying_input(self):
        import threading
        h = _Harness(fp_after="new")
        self.addCleanup(h.close)
        h.seed()
        barrier = threading.Barrier(2, timeout=1)
        def pixel(*args):
            barrier.wait()
            return {"changed": True}
        def snapshot(*args):
            barrier.wait()
            return h._snap()
        with mock.patch.object(pc_main.pc_native, "click_probe_begin", return_value={"rect": [1, 2, 3, 4]}), \
                mock.patch.object(pc_main.pc_native, "click_probe_end", pixel), \
                mock.patch.object(pc_main.pc_ax, "snapshot", snapshot):
            out = h.click()
        self.assertFalse(barrier.broken)
        self.assertTrue(out["verified"])
        self.assertEqual(h.calls, [("click", "@s1:e5")])

    def _run(self, **kw):
        h = _Harness(**kw)
        self.addCleanup(h.close)
        h.seed()
        return h, h.click()

    def test_verified_no_change_still_ok_but_verified_false(self):
        h, out = self._run(fp_after="FP")
        self.assertTrue(out["ok"], out)              # 动作 API 成功
        self.assertTrue(out["executed"])             # 确实执行了
        self.assertIs(out["verified"], False)        # 但回读未见变化
        self.assertIs(out["witness"]["changed"], False)
        self.assertEqual(out["witness"]["basis"], "ax_diff")
        self.assertEqual([c[0] for c in h.calls], ["click"])

    def test_ax_diff_confirms_effect(self):
        h, out = self._run(fp_after="FP2")
        self.assertTrue(out["ok"], out)
        self.assertIs(out["verified"], True)
        self.assertIs(out["witness"]["changed"], True)
        self.assertEqual(out["witness"]["basis"], "ax_diff")

    def test_undetermined_witness_is_none_not_success(self):
        h, out = self._run(fp_before="", snapshot_ok=False)
        self.assertTrue(out["ok"], out)              # 动作执行了
        self.assertTrue(out["executed"])
        self.assertIsNone(out["verified"])           # 无法判定 ≠ 成功
        self.assertIsNone(out["witness"]["changed"])
        self.assertEqual(out["witness"]["basis"], "none")

    def test_type_readback_witness(self):
        h = _Harness(type_verification="value")
        self.addCleanup(h.close)
        h.seed()
        out = json.loads(asyncio.run(pc_main.PCControlPlugin.pc_type(
            h.plugin, h.event, text="hello", ref="@s1:e5")))
        self.assertTrue(out["ok"], out)
        self.assertIs(out["witness"]["changed"], True)
        self.assertEqual(out["witness"]["basis"], "ax_diff")


class BatchReceiptTest(unittest.TestCase):
    def test_step_receipt_separates_executed_and_verified(self):
        h = _Harness()
        self.addCleanup(h.close)
        h.seed()

        async def _fake_click(event, **kw):
            return json.dumps({"ok": True, "executed": True,
                               "witness": {"changed": False, "basis": "ax_diff"},
                               "verified": False})

        h.plugin.pc_click = _fake_click
        out = json.loads(asyncio.run(pc_main.PCControlPlugin.pc_batch(
            h.plugin, h.event,
            steps='[{"op":"click","ref":"@s1:e5"}]')))
        self.assertTrue(out["ok"], out)
        step = out["steps"][0]
        self.assertTrue(step["executed"])
        self.assertIs(step["verified"], False)
        self.assertIs(step["witness"]["changed"], False)

    def test_step_receipt_gate_rejection_marks_not_executed(self):
        h = _Harness()
        self.addCleanup(h.close)
        h.seed()

        async def _fake_click(event, **kw):
            return json.dumps({"ok": False, "code": "OCCLUDED", "executed": False,
                               "verified": None,
                               "witness": {"changed": None, "basis": "none"}})

        h.plugin.pc_click = _fake_click
        out = json.loads(asyncio.run(pc_main.PCControlPlugin.pc_batch(
            h.plugin, h.event,
            steps='[{"op":"click","ref":"@s1:e5"}]')))
        step = out["steps"][0]
        self.assertFalse(step["executed"])
        self.assertIsNone(step["verified"])
        self.assertEqual(step["witness"]["basis"], "none")


if __name__ == "__main__":
    unittest.main()

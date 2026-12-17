import json
import unittest
from unittest.mock import AsyncMock, Mock, patch
from pc_plugin import pc_main as m


class Wire(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = object.__new__(m.PCControlPlugin)
        self.p._cua_deny = lambda event: None
        self.p._l15_deny = AsyncMock(return_value=None)
        self.p._cua_rate_ok = lambda: True
        self.p._cua_exec = AsyncMock(return_value=(1, "disabled"))
        self.p._cep_screen_bridge = Mock()
        self.p._pc_audit = AsyncMock()
        self.p._uid = lambda e: "fixture"

    async def test_invalid_window_never_captures_screen(self):
        with patch.object(m.pc_native, "session_locked", return_value=False), \
                patch.object(m.pc_cua, "capture", return_value={}) as capture:
            result = await self.p._capture_png("fixture.png", {"mode": "window_id", "window_id": -2})
        self.assertIn("error", result)
        capture.assert_not_called()

    def test_ax_field_change_changes_fingerprint(self):
        self.assertNotEqual(m._ax_fingerprint([{"name":"field", "value":"A"}]),
                            m._ax_fingerprint([{"name":"field", "value":"B"}]))

    async def test_window_capture_keeps_bridge(self):
        with patch.object(m.pc_cua, "capture", return_value={"pixel_w": 500, "pixel_h": 300}) as capture:
            info = await self.p._capture_png("fixture.png", {"window_id": 27})
        self.assertEqual(capture.call_args.kwargs["window_id"], 27)
        self.assertEqual(info["pixel_w"], 500)
        self.p._cep_screen_bridge.on_shot_saved.assert_called_once()

    async def test_uncertain_key_never_replays_or_continues(self):
        self.p._front_app_invalidate = Mock()
        plan = [{"op": "key", "keys": "enter"}] * 2
        with patch.object(m.pc_native, "input_block_reason", return_value=""), \
                patch.object(m.pc_native, "cg_key", return_value=(False, "post-failed")) as key:
            result = json.loads(await self.p.pc_batch(None, json.dumps(plan), stop_on_error=False))
        self.p._cua_exec.assert_not_awaited()
        key.assert_called_once()
        self.assertEqual(result["steps"][0]["code"], "DELIVERY_UNKNOWN")

    async def test_key_up_creation_failure_never_replays(self):
        with patch.object(m.pc_native, "input_block_reason", return_value=""), \
                patch.object(m.pc_native, "cg_key", return_value=(False, "create-event-failed")):
            result = json.loads(await self.p.pc_key(None, keys="enter"))
        self.p._cua_exec.assert_not_awaited()
        self.assertEqual(result["code"], "DELIVERY_UNKNOWN")

    def test_flow_only_retries_known_pre_dispatch_failure(self):
        for error, allowed in (("need_permission", True), ("unavailable:missing", True),
                               ("create-event-failed", False), ("unexpected", False)):
            fallback = Mock(return_value=(True, ""))
            result = m.flow_run._do_action({"action": "key", "combo": "a"},
                {"key": lambda k: (False, error, 0), "key_fallback": fallback})
            self.assertEqual(fallback.called, allowed, error)
            self.assertEqual(result[0], allowed, error)

    async def test_user_active_blocks_fallback(self):
        with patch.object(m.pc_native, "input_block_reason", return_value="USER_ACTIVE"), \
                patch.object(m.pc_native, "cg_key", return_value=(False, "USER_ACTIVE")) as key:
            out = json.loads(await self.p.pc_key(None, keys="enter"))
        self.assertEqual(out["code"], "USER_ACTIVE")
        key.assert_not_called()
        self.p._cua_exec.assert_not_awaited()
    async def test_uncertain_native_key_never_uses_osascript(self):
        with patch.object(m.pc_native, "input_block_reason", return_value=""), \
                patch.object(m.pc_native, "cg_key", return_value=(False, "post-failed")) as key:
            out = json.loads(await self.p.pc_key(None, keys="enter"))
        self.assertEqual(out["code"], "DELIVERY_UNKNOWN")
        key.assert_called_once()
        self.p._cua_exec.assert_not_awaited()

    async def test_known_permission_denial_allows_osascript_fallback(self):
        self.p._cua_exec = AsyncMock(return_value=(0, ""))
        with patch.object(m.pc_native, "input_block_reason", return_value=""), \
                patch.object(m.pc_native, "cg_key", return_value=(False, "need_permission")) as key:
            out = json.loads(await self.p.pc_key(None, keys="enter"))
        self.assertEqual(out["engine"], "osascript")
        key.assert_called_once()
        self.p._cua_exec.assert_awaited_once()

    async def test_ocr_no_image_or_bridge(self):
        self.p._shot_target = AsyncMock(return_value={"region": [1, 2, 40, 30]})
        self.p._cfg_read = lambda k, default: default
        self.p.shots_dir = "unused"
        with patch("pc_plugin.capability_hint.screen_look_gate", return_value={"ok": True}), \
                patch.object(m.pc_native, "session_locked", return_value=False), \
                patch.object(m.pc_cua, "capture", return_value={"pixel_w": 40, "pixel_h": 30}), \
                patch("pc_core.local_ocr.recognize", return_value={"ok": True, "text": "sample"}):
            out = json.loads(await self.p.pc_screen(None, action="look", scale="ocr", region="1,2,40,30"))
        self.assertEqual(out["text"], "sample")
        self.p._cep_screen_bridge.on_shot_saved.assert_not_called()

    async def test_gesture_stops_batch_on_takeover(self):
        self.p.pc_key = AsyncMock()
        plan = [{"op":"scroll", "x": 2, "y": 4, "dy": -2}, {"op":"key", "keys":"enter"}]
        with patch.object(m.pc_native, "input_block_reason", return_value="USER_ACTIVE"), \
                patch.object(m.pc_native, "cg_scroll") as scroll:
            out = json.loads(await self.p.pc_batch(None, json.dumps(plan), stop_on_error=False))
        self.assertEqual(out["steps"][0]["code"], "USER_ACTIVE")
        self.p.pc_key.assert_not_called()
        scroll.assert_not_called()

    def test_flow_takeover_no_fallback(self):
        fallback = Mock(return_value=(True, ""))
        result = m.flow_run._do_action({"action": "key", "combo": "a"},
            {"key": lambda k: (False, "USER_ACTIVE", 0), "key_fallback": fallback})
        self.assertFalse(result[0])
        fallback.assert_not_called()

    def test_wait_stops_before_sampling(self):
        deps = {"hash": Mock(return_value=2), "stop_reason": lambda: "USER_STOPPED"}
        ok, info = m.flow_run._wait_until({}, "", deps, float("inf"), (1,2,3,4), 1)
        self.assertFalse(ok)
        self.assertEqual(info["why"], "USER_STOPPED")
        deps["hash"].assert_not_called()

    def test_idle_backoff_and_deadline(self):
        clock = [0.]
        def sleep(t):
            clock[0] += t
        with patch.object(m.flow_run, "time", Mock(perf_counter=lambda: clock[0], sleep=sleep)):
            ok, info = m.flow_run._wait_until({}, "", {"hash": lambda *a: 1}, .6, (1,2,3,4), 1)
        self.assertFalse(ok)
        # 旧固定策略为 40 次；同时保留 20ms 瞬态覆盖。
        self.assertLessEqual(info["polls"], 33)
        self.assertAlmostEqual(clock[0], .6)

    def test_short_targets_survive_backoff(self):
        from scripts.bench_wait_policy import simulate
        for start in range(1, 501):
            self.assertTrue(simulate(start, 20)[0], start)

    def test_late_hash_is_not_evidence(self):
        clock = [0.]
        def late(*a):
            clock[0] = .8
            return 2
        with patch.object(m.flow_run, "time", Mock(perf_counter=lambda: clock[0])):
            ok, info = m.flow_run._wait_until({}, "", {"hash": late}, .6, (1,2,3,4), 1)
        self.assertFalse(ok)
        self.assertEqual(info["why"], "deadline")

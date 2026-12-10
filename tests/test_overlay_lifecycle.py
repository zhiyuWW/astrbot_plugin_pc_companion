"""r75 单测：陈旧回合失效 / 宿主回合结束兜底 end / spawn 前 reap 旧 helper。
全部离线：不 spawn osascript、不真杀进程、不写真实 state.json（ps/文件/进程均打桩）。
"""
from __future__ import annotations
import asyncio
import os
import time
import types
import unittest
from unittest import mock
import main
from pc_plugin import continue_run, overlay_daemon
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UMO = "aiocqhttp:FriendMessage:10086"
def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()
def _sess(t_begin=None, t_last=None):
    now = time.time()
    return {"t_begin": now if t_begin is None else t_begin,
            "t_last_action": now if t_last is None else t_last,
            "status": {"key": "click"}, "tool": "pc_click"}
class RoundStaleTest(unittest.TestCase):
    """修复 A：round_active 不能只看 _SESSION is not None。"""
    def setUp(self):
        overlay_daemon.reset_for_tests()
    def tearDown(self):
        overlay_daemon.reset_for_tests()
    def test_fresh_session_still_active(self):
        overlay_daemon._SESSION = _sess()
        self.assertTrue(overlay_daemon.round_active())
    def test_old_last_action_ends_round(self):
        now = time.time()
        overlay_daemon._SESSION = _sess(t_begin=now - 600, t_last=now - 400)
        ended = []
        with mock.patch.object(overlay_daemon, "end", lambda reason="": ended.append(reason) or True):
            self.assertFalse(overlay_daemon.round_active())
        self.assertEqual(ended, ["round-stale"])
    def test_total_age_cap_ends_round(self):
        now = time.time()
        overlay_daemon._SESSION = _sess(t_begin=now - overlay_daemon.ROUND_MAX_AGE_SEC - 10,
                                        t_last=now - 5)
        with mock.patch.object(overlay_daemon, "end", lambda reason="": True):
            self.assertFalse(overlay_daemon.round_active())
    def test_stale_disk_state_written_off(self):
        now = time.time()
        writes = []
        with mock.patch.object(overlay_daemon, "_read_json",
                               lambda path: {"mode": "active",
                                             "t_ms": int((now - 120) * 1000.0)}), \
                mock.patch.object(overlay_daemon, "_write_state",
                                  lambda mode, sess=None, reason="": writes.append((mode, reason)) or True):
            self.assertFalse(overlay_daemon.round_active())
        self.assertEqual(writes, [("off", "stale-active")])
    def test_fresh_disk_state_adopted(self):
        now = time.time()
        began = []
        with mock.patch.object(overlay_daemon, "_read_json",
                               lambda path: {"mode": "active", "t_ms": int(now * 1000.0)}), \
                mock.patch.object(overlay_daemon, "begin",
                                  lambda reason="": began.append(reason) or True):
            self.assertTrue(overlay_daemon.round_active())
        self.assertEqual(began, ["adopt"])
    def test_disk_off_not_active(self):
        with mock.patch.object(overlay_daemon, "_read_json",
                               lambda path: {"mode": "off", "t_ms": 1}), \
                mock.patch.object(overlay_daemon, "begin", lambda reason="": self.fail("不应 begin")):
            self.assertFalse(overlay_daemon.round_active())
    def test_end_is_idempotent(self):
        overlay_daemon._SESSION = _sess()
        writes = []
        with mock.patch.object(overlay_daemon, "_daemon_pid", lambda: 0), \
                mock.patch.object(overlay_daemon, "_write_state",
                                  lambda mode, sess=None, reason="": writes.append(mode) or True):
            self.assertTrue(overlay_daemon.end("unit"))
            self.assertFalse(overlay_daemon.end("unit"))
        self.assertIsNone(overlay_daemon._SESSION)
        self.assertIn("off", writes)
class _Mod:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []
    def end(self, reason=""):
        self.calls.append(reason)
        return self.ok
class EndOverlayRoundTest(unittest.TestCase):
    """修复 B：宿主回合结束兜底 end()——幂等、跨双实例、异常吞掉。"""
    def test_calls_every_module_and_swallows_errors(self):
        good = _Mod(ok=True)
        class _Boom:
            def end(self, reason=""):
                raise RuntimeError("end boom")
        with mock.patch.object(main, "_overlay_daemon_modules", lambda: [good, _Boom()]):
            r1 = main.end_overlay_round("agent-done")
            r2 = main.end_overlay_round("agent-done")
        self.assertEqual(good.calls, ["agent-done", "agent-done"])
        self.assertEqual(r1["modules"], 2)
        self.assertTrue(r1["ended"])
        self.assertGreaterEqual(r1["errors"], 1)
        self.assertTrue(r2["ended"])  # 幂等：第二次仍正常返回，不抛
    def test_real_module_is_collected(self):
        self.assertIn(overlay_daemon, main._overlay_daemon_modules())
    def test_import_failure_fail_soft(self):
        with mock.patch.object(main, "_overlay_daemon_modules",
                               side_effect=RuntimeError("no module")):
            self.assertEqual(main.end_overlay_round("x")["modules"], 0)
class AgentDoneFallbackTest(unittest.TestCase):
    """修复 B：on_agent_done 是无条件兜底点，但续跑链/后台租约在飞时必须让路。"""
    def setUp(self):
        self.star = object.__new__(main.PcCompanionStar)
        self.star._pc_plugin = object()
        self.event = types.SimpleNamespace(unified_msg_origin=UMO)
    def _run(self, in_flight):
        calls = []
        async def _done(*a, **k):
            calls.append("continue")
        with mock.patch.object(continue_run, "on_agent_done", _done), \
                mock.patch.object(main, "_pc_operation_in_flight", lambda: in_flight), \
                mock.patch.object(main, "end_overlay_round",
                                  lambda reason="": calls.append(("end", reason))):
            asyncio.run(self.star.on_agent_done(self.event, None, None))
        return calls
    def test_ends_after_turn_when_no_chain(self):
        self.assertEqual(self._run(False), ["continue", ("end", "agent-done")])
    def test_keeps_overlay_while_chain_running(self):
        self.assertEqual(self._run(True), ["continue"])
    def test_terminate_ends_overlay(self):
        calls = []
        star = object.__new__(main.PcCompanionStar)
        star._pc_plugin = None
        star.extension_api = types.SimpleNamespace(
            companion_v2_native=lambda: types.SimpleNamespace(close=lambda: None))
        with mock.patch.object(main, "end_overlay_round", lambda reason="": calls.append(reason)):
            asyncio.run(star.terminate())
        self.assertIn("plugin-terminate", calls)
class ReapTest(unittest.TestCase):
    """修复 C：spawn 前 reap 旧 helper（尤其 PPID=1 孤儿），fail-soft。"""
    def _reap(self, rows, ages=None, tracked=0, writer=0, writer_alive=False):
        killed = []
        with mock.patch.object(overlay_daemon, "_helper_pids", lambda r=None: rows), \
                mock.patch.object(overlay_daemon, "_daemon_pid", lambda: tracked), \
                mock.patch.object(overlay_daemon, "_overlay_writer_pid", lambda: writer), \
                mock.patch.object(overlay_daemon, "_pid_alive", lambda pid: writer_alive), \
                mock.patch.object(overlay_daemon, "_pid_age_sec",
                                  lambda pid: (ages or {}).get(pid)), \
                mock.patch.object(overlay_daemon, "_kill_pid",
                                  lambda pid: killed.append(pid) or True):
            got = overlay_daemon.reap_stale_helpers("test")
        return got, killed
    def test_kills_ppid1_orphans_only(self):
        got, killed = self._reap([(41253, 1), (41257, 1), (500, 321)],
                                 ages={41253: 221, 41257: 221, 500: 900})
        self.assertEqual(sorted(killed), [41253, 41257])
        self.assertIn(500, got["skipped"])  # 父进程还活着且有写入方 ⇒ 不是孤儿
        self.assertEqual(got["killed"], killed)
    def test_skips_tracked_pid(self):
        got, killed = self._reap([(41253, 1), (41257, 1)], ages={41253: 221, 41257: 221},
                                 tracked=41253)
        self.assertEqual(killed, [41257])
        self.assertIn(41253, got["skipped"])
    def test_skips_young_helper(self):
        got, killed = self._reap([(900, 1)], ages={900: 5})
        self.assertEqual(killed, [])
        self.assertIn(900, got["skipped"])
    def test_writer_dead_kills_helpers(self):
        got, killed = self._reap([(500, 321)], ages={500: 900}, writer=999, writer_alive=False)
        self.assertEqual(killed, [500])
    def test_unknown_age_fail_soft(self):
        got, killed = self._reap([(700, 1), (701, 321)], ages={}, writer=999, writer_alive=False)
        self.assertEqual(killed, [700])      # PPID=1 铁证孤儿：年龄未知也杀
        self.assertIn(701, got["skipped"])   # 非孤儿且无年龄证据：证据不足，跳过
    def test_ps_failure_fail_soft(self):
        with mock.patch.object(overlay_daemon, "_helper_pids", side_effect=OSError("ps down")):
            got = overlay_daemon.reap_stale_helpers("test")
        self.assertEqual(got["killed"], [])
    def test_parse_etime(self):
        self.assertEqual(overlay_daemon._parse_etime("00:45"), 45.0)
        self.assertEqual(overlay_daemon._parse_etime("02:03"), 123.0)
        self.assertEqual(overlay_daemon._parse_etime("1-02:03:04"), 93784.0)
        self.assertIsNone(overlay_daemon._parse_etime(""))
        self.assertIsNone(overlay_daemon._parse_etime("bogus"))
    def test_spawn_reaps_before_popen(self):
        src = _read("pc_plugin/overlay_daemon.py")
        self.assertLess(src.index('reap_stale_helpers("spawn")'),
                        src.index("subprocess.Popen("))
class HelperRuntimeJsTest(unittest.TestCase):
    """附加修复：真正被 daemon spawn 的是 pc_plugin/overlay_helper.js，看门狗/有界寿命/
    颜文字轮换必须落在这一份（pc_core 那份是旧副本，只被旧测试断言 ⇒ 真机 max_sec 不生效）。"""
    def _js(self):
        return _read("pc_plugin/overlay_helper.js")
    def test_watchdog_and_bounded_lifetime(self):
        js = self._js()
        self.assertIn("var WATCHDOG_STALE_MS = 45000;", js)
        self.assertIn("now - stMtime > WATCHDOG_STALE_MS", js)
        self.assertIn("now - activeSince > cfg.maxSec * 1000", js)
    def test_rotation_not_blocked_by_status_text(self):
        js = self._js()
        self.assertIn("!pillResultActive", js)
        self.assertNotIn("pillFaces.length > 1 && !pillStatusText", js)
    def test_rotate_face_keeps_status_line(self):
        js = self._js()
        idx = js.index("function rotateFace()")
        body = js[idx:idx + 1200]
        self.assertIn("face + '  ' + pillStatusText", body)
if __name__ == "__main__":
    unittest.main()
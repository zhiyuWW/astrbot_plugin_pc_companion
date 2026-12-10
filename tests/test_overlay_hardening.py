"""r71 加固单测：孤儿 helper 看门狗 / 有界寿命 / init 清场 / 回合兜底结束。

全部离线：不起 GUI、不 spawn osascript，只读源码断言 + 假对象注入。
"""

from __future__ import annotations

import os
import types
import unittest
from unittest import mock

import main
from pc_plugin import capability_hint, overlay_daemon

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UMO = "aiocqhttp:FriendMessage:10086"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class HelperLifetimeConstantsTest(unittest.TestCase):
    def test_daemon_constants(self):
        src = _read("pc_plugin/overlay_daemon.py")
        self.assertIn("HELPER_MAX_SEC = 600.0", src)
        # 用户叫停门的 TTL 语义不同（抑制时长），本次不再改动
        self.assertIn("_STOP_TTL_SEC = 1800.0", src)

    def test_write_state_sets_finite_max_sec(self):
        cap = {}
        sess = {"t_begin": 1000.0, "t_last_action": 1001.0}
        with mock.patch.object(overlay_daemon, "config",
                               lambda: {"overlay.opacity": 0.9,
                                        "overlay.theme": "deepseek"}), \
                mock.patch.object(overlay_daemon, "_atomic_write_json",
                                  lambda path, payload: cap.update(payload) or True):
            self.assertTrue(overlay_daemon._write_state("active", sess, "test"))
        self.assertEqual(cap["max_sec"], 600)
        self.assertNotEqual(cap["max_sec"], 0)

    def test_helper_has_watchdog_and_lifetime_enforcement(self):
        js = _read("pc_core/overlay_helper.js")
        self.assertIn("var WATCHDOG_STALE_MS = 45000;", js)
        self.assertIn("var WATCHDOG_CHECK_MS = 15000;", js)
        self.assertIn("function stateMtimeMs()", js)
        self.assertIn("attributesOfItemAtPathError(STATE_PATH", js)
        # 看门狗块：state 过期/缺失 → destroyChrome + break（自杀退出）
        self.assertIn("now - stMtime > WATCHDOG_STALE_MS", js)
        # 有界寿命块：active 超 cfg.maxSec → 退出（旧实现 maxSec 只读不判）
        self.assertIn("now - activeSince > cfg.maxSec * 1000", js)


class OrphanCleanupTest(unittest.TestCase):
    PS = (
        "  101     1 /usr/bin/osascript -l JavaScript -e /*blov18_helper*/x\n"
        "  202   500 /usr/bin/osascript -l JavaScript -e /*blov18_helper*/x\n"
        "  303     1 /Applications/Foo.app/Contents/MacOS/Foo\n"
    )

    def _run(self, ps_text=None, writer=0, writer_alive=False, raise_exc=False):
        killed = []

        def _fake_run(*a, **k):
            if raise_exc:
                raise OSError("ps failed")
            return types.SimpleNamespace(stdout=ps_text or "")
        with mock.patch.object(overlay_daemon.subprocess, "run", _fake_run), \
                mock.patch.object(overlay_daemon, "_overlay_writer_pid", lambda: writer), \
                mock.patch.object(overlay_daemon, "_pid_alive", lambda pid: writer_alive), \
                mock.patch.object(overlay_daemon, "_kill_pid",
                                  lambda pid: killed.append(pid) or True):
            got = overlay_daemon.cleanup_orphan_helpers()
        return got, killed

    def test_only_orphan_helper_killed(self):
        got, killed = self._run(self.PS)
        self.assertEqual(killed, [101])          # PPID==1 的 helper
        self.assertEqual(got["skipped"], [202])  # 父进程仍在的 helper 不动
        self.assertNotIn(303, killed)            # 非 osascript 绝不误伤

    def test_writer_dead_kills_all_overlay_helpers(self):
        got, killed = self._run(self.PS, writer=999, writer_alive=False)
        self.assertEqual(killed, [101, 202])

    def test_fail_soft_on_ps_error(self):
        got, killed = self._run(raise_exc=True)
        self.assertEqual(got["killed"], [])
        self.assertEqual(killed, [])


class InitCleanupTest(unittest.TestCase):
    def test_cleans_all_modules_and_swallows_errors(self):
        class _Boom:
            def shutdown(self, **kw):
                raise RuntimeError("shutdown boom")

            def cleanup_stale(self):
                raise RuntimeError("stale boom")

            def cleanup_orphan_helpers(self):
                raise RuntimeError("orphan boom")

        class _Good:
            def __init__(self):
                self.calls = []

            def shutdown(self, **kw):
                self.calls.append(("shutdown", kw.get("reason")))

            def cleanup_stale(self):
                return {"killed": [11], "removed": ["state.json"]}

            def cleanup_orphan_helpers(self):
                return {"killed": [12]}

        good = _Good()
        summary = main.cleanup_overlay_on_init(modules=[_Boom(), good])
        self.assertEqual(summary["modules"], 2)
        self.assertGreaterEqual(summary["errors"], 3)
        self.assertEqual(good.calls, [("shutdown", "plugin-init")])
        self.assertIn(11, summary["killed"])
        self.assertIn(12, summary["killed"])
        self.assertEqual(summary["removed"], ["state.json"])


class _FakeDaemon:
    def __init__(self, active=True):
        self.active = active
        self.ended = []

    def status(self):
        return {"session_active": self.active}

    def end(self, reason):
        self.ended.append(reason)
        return True


class _Event:
    def __init__(self, umo=UMO):
        self.unified_msg_origin = umo


class RoundFallbackTest(unittest.TestCase):
    def setUp(self):
        capability_hint._OVERLAY_LIFE.clear()
        self.plugin = object()
        self.event = _Event()

    def _call(self, fake):
        with mock.patch.object(capability_hint, "_overlay_trackable", lambda *a: True), \
                mock.patch.object(capability_hint, "_overlay_daemon_mod", lambda: fake):
            capability_hint.on_message_sent(self.plugin, self.event)

    def _st(self, t_open=1.0, pc_round=0):
        st = capability_hint._overlay_life(UMO)
        st["t_open"] = t_open
        st["pc_round"] = pc_round
        return st

    def test_no_pc_tool_closes_overlay(self):
        fake = _FakeDaemon(active=True)
        st = self._st()
        self._call(fake)
        self.assertEqual(fake.ended, ["no-pc-tool"])
        self.assertEqual(st["t_open"], 0.0)

    def test_pc_tool_keeps_overlay(self):
        fake = _FakeDaemon(active=True)
        st = self._st(pc_round=3)
        self._call(fake)
        self.assertEqual(fake.ended, [])
        self.assertEqual(st["pc_round"], 0)  # 计数已消费
        self.assertEqual(st["t_open"], 1.0)

    def test_inactive_session_just_clears_local_state(self):
        fake = _FakeDaemon(active=False)
        st = self._st()
        self._call(fake)
        self.assertEqual(fake.ended, [])
        self.assertEqual(st["t_open"], 0.0)

    def test_untracked_session_not_touched(self):
        fake = _FakeDaemon(active=True)
        with mock.patch.object(capability_hint, "_overlay_trackable", lambda *a: False), \
                mock.patch.object(capability_hint, "_overlay_daemon_mod", lambda: fake):
            capability_hint.on_message_sent(self.plugin, self.event)
        self.assertEqual(fake.ended, [])


if __name__ == "__main__":
    unittest.main()

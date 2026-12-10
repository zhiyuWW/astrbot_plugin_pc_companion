"""r74 回合级叠加层生命周期 + 最小注入 回归测试（覆盖用户报障①②③）。"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from pc_plugin import capability_hint, overlay_daemon  # noqa: E402
import port  # noqa: E402


class RoundLifecycleTest(unittest.TestCase):
    def setUp(self):
        overlay_daemon.reset_for_tests()
        self._ps = [
            mock.patch.object(overlay_daemon, "enabled", lambda: True),
            mock.patch.object(overlay_daemon, "session_enabled", lambda: True),
            mock.patch.object(overlay_daemon, "stop_gate_active", lambda: False),
            mock.patch.object(overlay_daemon, "_ensure_dir", lambda: True),
            mock.patch.object(overlay_daemon, "_start_ticker", lambda: None),
            mock.patch.object(overlay_daemon, "_ensure_daemon", lambda: True),
            mock.patch.object(overlay_daemon, "_daemon_pid", lambda: 0),
            mock.patch.object(overlay_daemon, "config",
                              lambda: {"overlay.opacity": 0.9,
                                       "overlay.theme": "deepseek"}),
            mock.patch.object(overlay_daemon, "_atomic_write_json", lambda *a, **k: True),
        ]
        for p in self._ps:
            p.start()

    def tearDown(self):
        for p in self._ps:
            p.stop()
        overlay_daemon.reset_for_tests()

    def test_n_operations_begin_once(self):
        for act in ("pc_click", "pc_type", "pc_screen", "pc_click", "pc_flow", "pc_type"):
            self.assertTrue(port._overlay_begin(act))
        self.assertEqual(len(overlay_daemon._BEGIN_EVENTS), 1)  # 连续 N 次操作只 begin 1 次
        snap = overlay_daemon.round_snapshot()
        self.assertTrue(snap["active"])
        self.assertEqual(snap["round"]["pc_calls"], 5)  # 首条 begin，其余 5 条 touch
        self.assertEqual(snap["begin_events"], 1)

    def test_repeated_begin_does_not_reopen(self):
        overlay_daemon.begin("pc_click")
        overlay_daemon.begin("pc_click")
        overlay_daemon.begin("pc_click")
        self.assertEqual(len(overlay_daemon._BEGIN_EVENTS), 1)

    def test_touch_updates_status_and_faces(self):
        overlay_daemon.begin("pc_click")
        cases = {"pc_click": "click", "pc_type": "type", "pc_screen": "find"}
        for act, key in cases.items():
            overlay_daemon.touch(act)
            self.assertEqual(overlay_daemon.round_snapshot()["status"], key)
            self.assertEqual(overlay_daemon._SESSION["prev_status_key"], key)

    def test_touch_never_opens_window(self):
        self.assertFalse(overlay_daemon.touch("pc_click"))  # 无会话：touch 不 spawn
        self.assertEqual(len(overlay_daemon._BEGIN_EVENTS), 0)
        overlay_daemon.begin("pc_click")
        for _ in range(5):
            overlay_daemon.touch("pc_click")
        self.assertEqual(len(overlay_daemon._BEGIN_EVENTS), 1)

    def test_end_then_new_round_begins_again(self):
        overlay_daemon.begin("pc_click")
        overlay_daemon.end("test")
        self.assertFalse(overlay_daemon.round_active())
        self.assertEqual(overlay_daemon._ROUND["pc_calls"], 0)
        overlay_daemon.begin("pc_click")
        self.assertEqual(len(overlay_daemon._BEGIN_EVENTS), 2)


class HintTrimTest(unittest.TestCase):
    def test_minimal_hint_much_shorter(self):
        full = capability_hint.pc_hint_text()
        mini = capability_hint.pc_hint_minimal()
        self.assertLessEqual(len(mini), 80)
        self.assertLess(len(mini), len(full))
        # 人格/任务无关词不得进入最小注入
        for banned in ("颜文字", "人格", "陪伴", "人设"):
            self.assertNotIn(banned, mini)


class _FakeDaemon:
    def __init__(self, active=True):
        self.active = active
        self.ended = []

    def end(self, reason=""):
        self.ended.append(reason)
        return True


class UMOEvent:
    def __init__(self, umo="test:umo"):
        self.unified_msg_origin = umo


class MidMessageKeepTest(unittest.TestCase):
    def setUp(self):
        capability_hint._OVERLAY_LIFE.clear()
        self.event = UMOEvent()

    def _run(self, fake, pc_round=0, turn_pc=0):
        st = capability_hint._overlay_life("test:umo")
        st.update({"t_open": 1.0, "pc_round": pc_round, "turn_pc": turn_pc,
                   "last_activity": 1.0})
        with mock.patch.object(capability_hint, "_overlay_trackable", lambda *a: True), \
                mock.patch.object(capability_hint, "_overlay_daemon_mod", lambda: fake), \
                mock.patch.object(capability_hint, "_overlay_session_active", lambda: True):
            capability_hint.on_message_sent(object(), self.event)
        return st

    def test_mid_message_without_tool_keeps_overlay(self):
        fake = _FakeDaemon()
        st = self._run(fake, pc_round=0, turn_pc=2)
        self.assertEqual(fake.ended, [])          # 本回合已有 pc_*：过渡消息不关窗
        self.assertEqual(st["t_open"], 1.0)

    def test_round_without_any_pc_tool_closes(self):
        fake = _FakeDaemon()
        st = self._run(fake, pc_round=0, turn_pc=0)
        self.assertEqual(fake.ended, ["no-pc-tool"])


if __name__ == "__main__":
    unittest.main()

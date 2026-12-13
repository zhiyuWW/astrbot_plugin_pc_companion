"""离线单测：覆盖方案1(SCK窗口抓屏)、方案2(AX增量diff+后台invoke/setValue)、
方案3(scroll/drag/hold_ms/key_event+防卡键)、方案4(锁屏+用户活跃防撞)。"""
import os
import unittest
from unittest import mock

from pc_core import pc_ax, pc_cua, pc_native, sck_capture


class SckWindowCaptureTest(unittest.TestCase):
    def test_capture_window_rejects_invalid_id(self):
        self.assertIsNone(sck_capture.capture_window('/tmp/a.png', 0))
        self.assertIsNone(sck_capture.capture_window('/tmp/a.png', 'bad'))

    def test_capture_window_disabled_env(self):
        with mock.patch.dict(os.environ, {'PC_DISABLE_SCK': '1'}):
            self.assertIsNone(sck_capture.capture_window('/tmp/a.png', 1234))

    def test_pc_cua_capture_routes_window_id_to_sck(self):
        with mock.patch.object(sck_capture, 'capture_window', return_value=(400, 300)) as m_win, \
                mock.patch.object(pc_cua, 'screen_size_logical', return_value=(2560, 1440)), \
                mock.patch.object(pc_cua.os.path, 'getsize', return_value=1234):
            res = pc_cua.capture('/tmp/win.png', window_id=99)
        m_win.assert_called_once()
        self.assertEqual(res['pixel_w'], 400)
        self.assertEqual(res['pixel_h'], 300)


class AxDiffAndBackgroundTest(unittest.TestCase):
    def test_diff_elements_tracks_added_changed_removed_unchanged(self):
        prev = [
            {'ref': '@s1:e1', 'role': 'AXButton', 'name': 'Save', 'value': '', 'states': []},
            {'ref': '@s1:e2', 'role': 'AXTextField', 'name': 'Title', 'value': 'old', 'states': []},
            {'ref': '@s1:e3', 'role': 'AXButton', 'name': 'Cancel', 'value': '', 'states': []},
        ]
        curr = [
            {'ref': '@s1:e1', 'role': 'AXButton', 'name': 'Save', 'value': '', 'states': []},
            {'ref': '@s1:e2', 'role': 'AXTextField', 'name': 'Title', 'value': 'new', 'states': []},
            {'ref': '@s1:e4', 'role': 'AXButton', 'name': 'OK', 'value': '', 'states': []},
        ]
        d = pc_ax.diff_elements(prev, curr)
        self.assertEqual(d['unchanged'], 1)
        self.assertEqual([x['ref'] for x in d['added']], ['@s1:e4'])
        self.assertEqual([x['ref'] for x in d['changed']], ['@s1:e2'])
        self.assertEqual([x['ref'] for x in d['removed']], ['@s1:e3'])

    def test_invoke_and_set_value_validate_ref(self):
        self.assertEqual(pc_ax.invoke('bad')['code'], 'BAD_REF')
        self.assertEqual(pc_ax.set_value('bad', 'x')['code'], 'BAD_REF')
        with mock.patch.object(pc_ax, '_act', return_value={'ok': True}) as m:
            self.assertTrue(pc_ax.invoke('@s1:e1')['ok'])
            m.assert_called_with(['press', '@s1:e1'])
            self.assertTrue(pc_ax.set_value('@s1:e2', 'hello')['ok'])
            m.assert_called_with(['set-value', '@s1:e2', 'hello'])


class NativeSafetyAndPrimitivesTest(unittest.TestCase):
    def test_wait_user_quiet_blocks_when_locked(self):
        with mock.patch.object(pc_native, 'session_locked', return_value=True):
            ok, err = pc_native.wait_user_quiet(quiet_ms=500, budget_ms=100)
        self.assertFalse(ok)
        self.assertEqual(err, 'SESSION_LOCKED')

    def test_wait_user_quiet_passes_when_idle(self):
        with mock.patch.object(pc_native, 'session_locked', return_value=False), \
                mock.patch.object(pc_native, 'user_idle_seconds', return_value=2.0):
            ok, err = pc_native.wait_user_quiet(quiet_ms=500, budget_ms=100)
        self.assertTrue(ok)
        self.assertEqual(err, '')

    def test_wait_user_quiet_returns_user_active_on_budget_exhausted(self):
        with mock.patch.object(pc_native, 'session_locked', return_value=False), \
                mock.patch.object(pc_native, 'user_idle_seconds', return_value=0.05):
            ok, err = pc_native.wait_user_quiet(quiet_ms=500, budget_ms=60)
        self.assertFalse(ok)
        self.assertEqual(err, 'USER_ACTIVE')

    def test_scroll_and_key_event_validation(self):
        with mock.patch.object(pc_native, '_load', return_value=True), \
                mock.patch.object(pc_native, 'ax_trusted', return_value=True):
            ok, err = pc_native.cg_scroll(10, 10, 0, 0)
            self.assertFalse(ok)
            self.assertEqual(err, 'zero-scroll')
            ok2, err2 = pc_native.cg_key_event('w', 'sideways')
            self.assertFalse(ok2)
            self.assertTrue(err2.startswith('bad-direction'))


if __name__ == '__main__':
    unittest.main()

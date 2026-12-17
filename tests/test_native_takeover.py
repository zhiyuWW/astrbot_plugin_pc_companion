"""Quartz doubles only. No system input, permission checks or real waits."""
import unittest
from unittest.mock import Mock, patch

from pc_core import pc_native as native


class NativeTakeover(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.idle = self.api.CGEventSourceSecondsSinceLastEventType
        self.idle.return_value = 1.0
        self.api.CGEventCreateKeyboardEvent.side_effect = lambda _, k, d: (k, d)
        self.api.CGEventCreateMouseEvent.side_effect = lambda _, t, p, b: (t, p.x, b)
        self.api.CGWarpMouseCursorPosition.return_value = 0
        doubles = patch.multiple(native, _AS=self.api, _CF=Mock(), _CG=Mock(),
                                 _HELD_KEYS=set(), _load=Mock(return_value=True),
                                 ax_trusted=Mock(return_value=True), time=Mock(),
                                 session_locked=Mock(return_value=False))
        doubles.start()
        self.addCleanup(doubles.stop)

    def events(self):
        return [call.args[1] for call in self.api.CGEventPost.call_args_list]

    def test_stop_during_hold_releases_mouse(self):
        ok, code = native.cg_click(2, 4, hold_ms=500, stopped=lambda: native.time.sleep.called)
        self.assertFalse(ok)
        self.assertEqual(code, "USER_STOPPED")
        self.assertEqual(self.events()[-1][0], 2)
        native.time.sleep.assert_called_once()

    def test_locked_pointer_actions_do_not_move(self):
        native.session_locked.return_value = True
        for action in (native.warp, native.event_post_move, native.cg_click):
            self.assertEqual(action(1, 2), (False, "SESSION_LOCKED"))
        self.assertEqual(native.cg_scroll(1, 2, 1), (False, "SESSION_LOCKED"))
        self.api.CGWarpMouseCursorPosition.assert_not_called()
        self.assertEqual(self.events(), [])

    def test_unavailable_cleanup_retains_ownership(self):
        native._HELD_KEYS.add(3)
        native._load.return_value = False
        self.assertEqual(native.release_held_keys(), 0)
        self.assertEqual(native._HELD_KEYS, {3})

    def test_no_wait_lock_priority(self):
        native.session_locked.return_value = True
        self.assertEqual(native.input_block_reason(), "SESSION_LOCKED")
        self.idle.assert_not_called()
        native.time.sleep.assert_not_called()

    def test_physical_hid_not_combined_session(self):
        self.idle.side_effect = lambda source, kind: 0.5 if source == 1 else 0.0
        self.assertTrue(native.cg_key("a")[0])
        self.assertEqual(native.input_block_reason(), "")
        self.idle.assert_called_with(1, 0xFFFFFFFF)
        self.idle.side_effect = None
        self.idle.return_value = 0.01
        self.assertEqual(native.input_block_reason(), "USER_ACTIVE")
        native.time.sleep.assert_not_called()

    def test_only_owned_keys_release_even_when_busy(self):
        self.assertTrue(native.cg_key_event("w")[0])
        self.idle.return_value = 0
        self.assertFalse(native.cg_key_event("s")[0])
        self.assertFalse(native.cg_key_event("s", "up")[0])
        self.assertTrue(native.cg_key_event("w", "up")[0])
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(native.release_held_keys(), 0)

    def test_release_retains_failed_key(self):
        native._HELD_KEYS.update([1, 2, 3])
        self.api.CGEventPost.side_effect = [RuntimeError(), None, None]
        self.assertEqual(native.release_held_keys(), 2)
        self.assertEqual(native._HELD_KEYS, {self.events()[0][0]})
        self.api.CGEventPost.side_effect = None
        self.assertEqual(native.release_held_keys(), 1)

    def test_drag_stops_at_last_point(self):
        native.time.sleep.side_effect = lambda _: setattr(self.idle, "return_value", 0)
        result = native.cg_drag(0, 0, 10, 10, "right", steps=2)
        self.assertEqual(result, (False, "USER_ACTIVE"))
        self.assertEqual(self.events(), [(3, 0, 1), (7, 5, 1), (4, 5, 1)])

    def test_hold_interrupted_still_releases(self):
        native.time.sleep.side_effect = RuntimeError("cancelled")
        self.assertFalse(native.cg_click(2, 3, hold_ms=500)[0])
        self.assertEqual(self.events()[-1], (2, 2, 0))

    def test_unicode_up_failure_is_retryable(self):
        self.api.CGEventPost.side_effect = [None, RuntimeError(), None]
        self.assertFalse(native.cg_type("中文")[0])
        self.assertEqual(native.release_held_keys(), 1)

import unittest
from unittest.mock import AsyncMock, Mock, patch
from contextlib import ExitStack
from pc_plugin import pc_main as m


class RefTiming(unittest.IsolatedAsyncioTestCase):
    async def test_preflight_is_not_reported_as_input_injection(self):
        p = object.__new__(m.PCControlPlugin)
        p._cua_deny = lambda _: ""
        p._l15_deny = AsyncMock(return_value="")
        p._cua_rate_ok = lambda: True
        p._front_window_for_click = AsyncMock(return_value={})
        p._chess_turn_of = AsyncMock(return_value={})
        p._front_app_invalidate = lambda: None
        p._uid = lambda _: "test"
        # Stop just after the action, before post-click desktop checks.
        class Captured(Exception):
            pass
        p._pc_audit = AsyncMock(side_effect=Captured)
        now = [0.0]
        def bounds(*args):
            now[0] += .300
            return {"ok": False}
        def click(*args):
            now[0] += .020
            return {"ok": True}
        with ExitStack() as stack:
            for obj, name, fn in [
                (m, "time", Mock(perf_counter=lambda: now[0])),
                (m.pc_ax, "bounds", bounds), (m.pc_ax, "click", click),
                (m.pc_ax, "last_app", lambda: ""),
                (m, "_ref_stale_check", lambda *a, **k: {"ok": True}),
                (m, "_action_gate_precheck", lambda *a, **k: {"ok": True}),
                (m, "_transient_click_gate", lambda *a: None),
                (m, "_ref_click_engines", lambda cfg: ["ax"]),
            ]:
                stack.enter_context(patch.object(obj, name, fn))
            with self.assertRaises(Captured):
                await p.pc_click(None, ref="@s:e1")
        data = p._pc_audit.await_args.kwargs
        self.assertEqual(data["inject_ms"], 20.0)
        self.assertEqual(data["preflight_ms"], 300.0)

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pc_plugin import pc_main as m


class WindowObservation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p = object.__new__(m.PCControlPlugin)
        self.p._cua_deny = lambda _: ""
        self.p._pc_audit = AsyncMock()
        self.p._uid = lambda _: "test"
        self.p._overlay_touch = Mock()
        self.p._remember_text_window = Mock()
        self.p._chess_turn_of = AsyncMock(return_value={})
        self.win = "A"
        async def windows(app):
            return {"windows": [{"id": self.win, "title": self.win, "focused": True}]}
        self.p._list_app_windows = windows
        def snapshot(app, wid, *args, **kwargs):
            return {"ok": True, "app": app, "snapshot_id": wid,
                    "elements": [{"role":"button","name":"item"+str(i),"ref":"@"+wid+":e"+str(i)} for i in range(108)]}
        for target, kw in [(m.pc_ax, {"snapshot": snapshot}), (m.pc_cua, {"screen_size_logical":lambda:(800,600)}),
                           (m, {"_repeat_hint":lambda *args:""})]:
            ctx = patch.multiple(target, **kw)
            ctx.start()
            self.addCleanup(ctx.stop)

    async def observe(self, **kw):
        raw = await self.p.screen_elements(None, app="Editor", **kw)
        self.last_bytes = len(raw.encode())
        return json.loads(raw)

    async def test_chess_turn_uses_observed_window_not_window_one(self):
        del self.p._chess_turn_of
        self.win = "棋局（白方走棋）"
        self.p._window_title = AsyncMock(return_value="棋局（黑方走棋）")
        result = json.loads(await self.p.screen_elements(None, app="Chess"))
        self.assertEqual(result.get("turn_side"), "白")
        self.p._window_title.assert_not_awaited()

    async def test_switch_never_returns_previous_window_refs(self):
        await self.observe()
        self.win = "B"
        result = await self.observe()
        self.assertEqual(result["snapshot_id"], "B")
        self.assertTrue(all(x["ref"].startswith("@B:") for x in result["elements"]))

    async def test_new_generation_never_advertises_old_actions(self):
        old = await self.observe()
        new = {"ok":True, "app":"Editor", "snapshot_id":"latest",
               "elements":[{"role":"button","name":"item"+str(i),"ref":"@latest:e"+str(i)} for i in range(108)]}
        with patch.object(m.pc_ax, "snapshot", return_value=new):
            out = await self.observe(since=old["snapshot_id"])
        self.assertEqual(out["snapshot_id"], "latest")
        self.assertFalse(out["changed"])
        self.assertTrue(out["refs_changed"])

    async def test_incomplete_frame_is_not_a_delta_baseline(self):
        first = await self.observe()
        broken = {"ok":True,"app":"Editor","snapshot_id":"partial","complete":False,
                  "elements":[{"role":"button","name":"X","ref":"@partial:e0"}]}
        with patch.object(m.pc_ax, "snapshot", return_value=broken):
            out = await self.observe(since=first["snapshot_id"])
        self.assertFalse(out.get("since_hit"))
        self.assertFalse((await self.observe(since="partial")).get("since_hit"))

    async def test_explicit_full_wins_over_since(self):
        a = await self.observe()
        result = await self.observe(full=True, since=a["snapshot_id"])
        self.assertEqual(len(result.get("elements", [])), 108)

    async def test_delta_skips_unused_state_analysis(self):
        a = await self.observe()
        with patch.object(m, "_obs_state", wraps=m._obs_state) as state:
            self.assertFalse((await self.observe(since=a["snapshot_id"]))["changed"])
            state.assert_not_called()

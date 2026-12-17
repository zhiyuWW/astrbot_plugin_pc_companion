import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pc_plugin import continue_run as cr, pc_main


def message(text, session="test:FriendMessage:a", internal=False):
    return SimpleNamespace(unified_msg_origin=session, message_str=text,
                           get_extra=lambda key, *args: internal and key == "bl_continue_round")


class Interrupt(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = object.__new__(pc_main.PCControlPlugin)
        self.p._cua_deny = lambda event: None
        self.p._l15_deny = AsyncMock(return_value=None)
        self.p._overlay_touch = Mock()
        self.p.pc_key = AsyncMock(return_value=json.dumps({"ok": True, "verified": True}))
        self.key = {"op": "key", "keys": "enter"}
        self.event = message("执行任务")
        for name in ("_LAST_USER", "_LAST_USER_TEXT", "_LAST_USER_MSG"):
            patcher = patch.dict(getattr(cr, name), clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(cr, "_task_auth", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_stop_wakes_wait_and_skips_input(self):
        steps = json.dumps([{"op": "wait", "ms": 500}, self.key])
        task = asyncio.create_task(self.p.pc_batch(self.event, steps, stop_on_error=False))
        await asyncio.sleep(0)
        cr.note_user_activity(message("停下！"))
        out = json.loads(await asyncio.wait_for(task, .25))
        self.assertEqual(out["code"], "USER_STOPPED")
        self.assertEqual(out["done"], 0)
        self.p.pc_key.assert_not_awaited()

    async def test_stop_during_plan_skips_second_step(self):
        async def first(*a, **kw):
            cr.note_user_activity(message("停一下"))
            return json.dumps({"ok": True, "verified": True})
        self.p.pc_key.side_effect = first
        with patch.object(pc_main.pc_ax, "snapshot", return_value={}), patch.object(cr, "continuous_run_enabled", return_value=False):
            out = json.loads(await self.p.pc_plan_run(self.event, json.dumps([self.key]*2), app="Test"))
        self.assertEqual(self.p.pc_key.await_count, 1)
        self.assertEqual(out["code"], "USER_STOPPED")
        self.assertEqual(out["done"], 1)

    async def test_stop_between_immediate_keys_then_fresh_request(self):
        async def first(*args, **kwargs):
            cr.note_user_activity(message("停止操作"))
            return json.dumps({"ok": True})
        self.p.pc_key.side_effect = first
        out = json.loads(await self.p.pc_batch(self.event, json.dumps([self.key]*2)))
        self.assertEqual(out["done"], 1)
        self.assertEqual(out["code"], "USER_STOPPED")
        self.p.pc_key.side_effect = None
        self.assertTrue(json.loads(await self.p.pc_batch(message("继续"), json.dumps([self.key])))["ok"])

    async def test_no_false_stop(self):
        task = asyncio.create_task(self.p.pc_batch(self.event, json.dumps([{"op":"wait","ms":20}, self.key])))
        await asyncio.sleep(0)
        for msg in (message("别停"), message("点击停止按钮"), message("停下", "other"), message("停下", internal=True)):
            cr.note_user_activity(msg)
        self.assertTrue(json.loads(await task)["ok"])
        self.p.pc_key.assert_awaited_once()

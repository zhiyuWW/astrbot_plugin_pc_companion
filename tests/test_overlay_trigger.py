"""T2：port.execute 唯一出口兜底触达 overlay_daemon.begin（离线，不真弹窗）。"""
from __future__ import annotations
import asyncio
import json
import unittest
from unittest import mock
from pc_core import task_auth
from port import PROVIDER_ID, SCHEMA, TOOL_SPECS, PcCompanionPort
from pc_plugin import overlay_daemon
UMO = "aiocqhttp:FriendMessage:10086"
class _FakePCControlPlugin:
    def __init__(self):
        self.calls = []
    async def pc_click(self, event, **kwargs):
        self.calls.append(kwargs)
        return json.dumps({"ok": True}, ensure_ascii=False)
def _request(port, action, arguments):
    return {
        "schema": SCHEMA,
        "invocation_id": "inv-t2-0001",
        "tool_call_id": "call-t2-0001",
        "action": action,
        "origin_key": "origin-t2",
        "context": {"audience": {"scope": {"kind": "private", "platform": "aiocqhttp",
                                           "session_id": "10086"}},
                    "actor": {"subject": {"subject_id": "123456"}}},
        "binding": {"provider": PROVIDER_ID,
                    "capability": TOOL_SPECS[action].capability,
                    "version": port.version,
                    "generation": port.generation},
        "arguments": arguments,
        "arguments_hash": "sha256:t2-selftest",
    }
class OverlayTriggerTest(unittest.TestCase):
    def setUp(self):
        task_auth.reset_for_tests()
        task_auth.begin_confirm(UMO)
        task_auth.note_user_turn(UMO, "确认")
    def test_pc_click_triggers_begin_once_offline(self):
        spawns = []
        plugin = _FakePCControlPlugin()
        port = PcCompanionPort(version="0.1.0", context=None, plugin=plugin)
        with mock.patch.object(overlay_daemon, "_SESSION", None), \
                mock.patch.object(overlay_daemon, "enabled", lambda: True), \
                mock.patch.object(overlay_daemon, "session_enabled", lambda: True), \
                mock.patch.object(overlay_daemon, "stop_gate_active", lambda: False), \
                mock.patch.object(overlay_daemon, "_ensure_dir", lambda: True), \
                mock.patch.object(overlay_daemon, "_daemon_pid", lambda: 0), \
                mock.patch.object(overlay_daemon, "_start_ticker", lambda: None), \
                mock.patch.object(overlay_daemon, "_write_state", lambda *a, **k: None), \
                mock.patch.object(overlay_daemon, "_spawn_daemon",
                                  lambda: (spawns.append(1), True)[1]):
            req = _request(port, "pc_click", {"x": 10, "y": 20})
            asyncio.run(port.execute(req))
            asyncio.run(port.execute(req))
        # 第一次 begin 真正 spawn；第二次 session 已存在只续期（begin 幂等）→ 仅 1 次 spawn
        self.assertEqual(len(spawns), 1)
        self.assertEqual(len(plugin.calls), 2)
if __name__ == "__main__":
    unittest.main()
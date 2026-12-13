import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from pc_plugin.cep_screen_bridge import CepScreenBridge


class _FakeCompanionAPI:
    def __init__(self):
        self.controller = type("Ctrl", (), {"_terminated": False})()
        self.actions = {}
        self.pushed = []

    def capabilities(self):
        return {"cep_primitives": ["mobile_actions"]}

    def register_mobile_action(self, ns, action, *, handler, description="", timeout_seconds=15.0, is_active=None):
        key = f"{ns}/{action}"
        self.actions[key] = handler
        return key

    def unregister_mobile_action(self, tok):
        self.actions.pop(tok, None)
        return True

    def list_mobile_actions(self, ns=None):
        return [k for k in self.actions if not ns or k.startswith(f"{ns}/")]

    def push_mobile_event(self, user_id, namespace, event_type, data):
        self.pushed.append((user_id, namespace, event_type, data))
        return 1


class TestCepScreenBridge(unittest.TestCase):
    def _make_bridge(self):
        api = _FakeCompanionAPI()
        bridge = CepScreenBridge(context=None, pc_plugin=None)
        bridge._discover_api = lambda: api
        self.assertTrue(bridge.register())
        return bridge, api

    def test_strict_double_gating_and_hide_stops_push(self):
        bridge, api = self._make_bridge()
        # 1. User not in room -> on_tool_start & on_shot_saved push nothing
        bridge.on_tool_start("pc_click")
        self.assertEqual(len(api.pushed), 0)

        # 2. User enters「与你」with viewer hidden -> cua_state is pushed, frames are NOT pushed
        asyncio.run(bridge.action_viewer_lease({"in_room": True, "viewer_open": False}, auth_ctx={"user_id": "u1"}))
        bridge.on_tool_start("pc_screen")
        self.assertTrue(any(ev == "cua_state" and data.get("active") is True for _, _, ev, data in api.pushed))

        fd, jpg = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        try:
            Path(jpg).write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 64 + b"\xff\xd9")
            bridge.on_shot_saved(jpg, app_name="Safari", action="正在查看电脑屏幕")
            self.assertFalse(any(ev == "frame_ready" for _, _, ev, _ in api.pushed))

            # Hidden viewer pulling latest_frame is rejected (streaming=False)
            pulled_hidden = asyncio.run(bridge.action_latest_frame({}, auth_ctx={"user_id": "u1"}))
            self.assertFalse(pulled_hidden["streaming"])

            # 3. User expands viewer -> on_shot_saved publishes frame_ready and pull returns JPEG
            asyncio.run(bridge.action_viewer_lease({"in_room": True, "viewer_open": True}, auth_ctx={"user_id": "u1"}))
            bridge.on_shot_saved(jpg, app_name="Safari", action="正在查看电脑屏幕")
            self.assertTrue(any(ev == "frame_ready" and not data.get("privacy_masked") for _, _, ev, data in api.pushed))

            pulled = asyncio.run(bridge.action_latest_frame({}, auth_ctx={"user_id": "u1"}))
            self.assertTrue(pulled["streaming"])
            self.assertTrue(pulled["has_frame"])
            self.assertFalse(pulled["privacy_masked"])
            self.assertTrue(len(pulled["image_base64"]) > 10)

            # 4. Sensitive app triggers privacy mask with zero image bytes
            bridge.on_shot_saved(jpg, app_name="1Password", action="正在查看电脑屏幕")
            masked = asyncio.run(bridge.action_latest_frame({}, auth_ctx={"user_id": "u1"}))
            self.assertTrue(masked["privacy_masked"])
            self.assertNotIn("image_base64", masked)
        finally:
            try:
                os.unlink(jpg)
            except OSError:
                pass
            bridge.stop()


if __name__ == "__main__":
    unittest.main()

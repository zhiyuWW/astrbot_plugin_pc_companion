"""P1 纯函数级自检：port 契约结构 + 群聊拒绝分支（不触屏、不依赖 AstrBot）。
运行：PYTHONPATH=. python3 -m unittest discover -s tests -v
"""
from __future__ import annotations
import asyncio
import json
import unittest
from pc_plugin import paths
from port import (
    ACTION,
    TOOL_SPECS,
    CAPABILITY,
    PACKAGE_KEYS,
    PLUGIN_ID,
    PROVIDER_ID,
    SCHEMA,
    SOURCE_OWNER,
    TIMEOUT_SECONDS,
    TOOL_KEYS,
    PcCompanionPort,
)
def _request(port, kind, arguments=None):
    return {
        "schema": SCHEMA,
        "invocation_id": "inv-p1-0001",
        "parent_task_id": None,
        "tool_call_id": "call-p1-0001",
        "action": ACTION,
        "origin_key": "origin-p1",
        "context": {"audience": {"scope": {"kind": kind}}},
        "binding": {
            "provider": PROVIDER_ID,
            "capability": CAPABILITY,
            "version": port.version,
            "generation": port.generation,
        },
        "arguments": arguments if arguments is not None else {"action": "elements"},
        "arguments_hash": "sha256:p1-selftest",
        "deadline_at": "2026-12-09T12:00:00+08:00",
    }
class ManifestContractTest(unittest.TestCase):
    def setUp(self):
        self.port = PcCompanionPort(version="0.1.0")
    def test_manifest_top_level_is_closed(self):
        manifest = self.port.manifest()
        self.assertEqual(set(manifest), {"schema", "plugin_id", "provider_id",
                                         "generation", "package", "tools"})
        self.assertEqual(manifest["schema"], SCHEMA)
        self.assertEqual(manifest["plugin_id"], PLUGIN_ID)
        self.assertEqual(manifest["provider_id"], PROVIDER_ID)
        self.assertIsInstance(manifest["generation"], str)
        # json 契约：必须可被 json.dumps 切不出现 NaN/非字符串键
        self.assertEqual(json.loads(json.dumps(manifest)), manifest)
    def test_package_matches_loaded_star(self):
        manifest = self.port.manifest()
        package = manifest["package"]
        self.assertEqual(set(package), PACKAGE_KEYS)
        self.assertEqual(package["package_id"], manifest["plugin_id"])
        self.assertEqual(package["package_version"], self.port.version)
        self.assertIn(CAPABILITY, package["capabilities"])
        self.assertIn(SOURCE_OWNER, package["dataset_owners"])
    def test_tool_catalog_is_complete(self):
        manifest = self.port.manifest()
        tools = manifest["tools"]
        # 拆分后 13 个 ToolSpec；默认挂 12 个（pc_plan_run 由 plan_run_enabled 回调控制，本构造默认关闭）。
        self.assertEqual(len(tools), 12)
        self.assertIn(ACTION, {t["action"] for t in tools})
        self.assertNotIn("pc_plan_run", {t["action"] for t in tools})
        self.assertEqual(len({t["action"] for t in tools}), len(tools))
        for tool in tools:
            self.assertEqual(set(tool), TOOL_KEYS)
            self.assertIn(tool["capability"], manifest["package"]["capabilities"])
            self.assertIn(tool["source_owner"], manifest["package"]["dataset_owners"])
            self.assertNotEqual(tool["side_effect"], "message_delivery")
            self.assertIsInstance(tool["timeout_seconds"], (int, float))
            self.assertGreater(tool["timeout_seconds"], 0)
            self.assertEqual(tool["parameters"]["type"], "object")
            self.assertFalse(tool["parameters"]["additionalProperties"])
            self.assertIn("description", tool)
class SessionGateTest(unittest.TestCase):
    def setUp(self):
        self.port = PcCompanionPort(version="0.1.0")
        self.shots = paths.artifacts_dir() / "shots"
    def _run(self, kind):
        before = set(self.shots.iterdir()) if self.shots.is_dir() else set()
        result = asyncio.run(self.port.execute(_request(self.port, kind),
                                               before_dispatch=lambda: None))
        after = set(self.shots.iterdir()) if self.shots.is_dir() else set()
        self.assertEqual(before, after, "拒绝分支不得产生截图产物")
        return result
    def _assert_denied(self, result, kind):
        self.assertEqual(result["schema"], SCHEMA)
        self.assertEqual(result["state"], "succeeded")
        expected = "none" if TOOL_SPECS[ACTION].side_effect == "none" else "committed"
        self.assertEqual(result["effect"], expected)
        if TOOL_SPECS[ACTION].side_effect == "none":
            self.assertIsNone(result["operation_id"])
            self.assertIsNone(result["receipt_ref"])
        else:
            # 拒绝分支（ok=false）同样必须满足 owner receipt 契约。
            self.assertTrue(result["operation_id"])
            self.assertTrue(result["receipt_ref"])
        self.assertEqual(result["artifacts"], [])
        payload = result["result"]
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["denied"])
        self.assertEqual(payload["error"], "session_not_private")
        self.assertEqual(payload["scope_kind"], kind)
    def test_group_session_is_denied(self):
        self._assert_denied(self._run("group"), "group")
    def test_thread_session_is_denied(self):
        self._assert_denied(self._run("thread"), "thread")
    def test_missing_scope_is_denied(self):
        request = _request(self.port, "group")
        request["context"] = {}
        result = asyncio.run(self.port.execute(request, before_dispatch=lambda: None))
        self.assertEqual(result["result"]["scope_kind"], "unknown")
    def test_unexpected_argument_is_rejected(self):
        request = _request(self.port, "private", {"pwn": 1})
        with self.assertRaises(ValueError):
            asyncio.run(self.port.execute(request, before_dispatch=lambda: None))
if __name__ == "__main__":
    unittest.main()
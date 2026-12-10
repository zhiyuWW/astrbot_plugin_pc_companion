"""真 parse_result 契约回归：每个工具、每种回执都必须被陪伴宿主接受。
缺陷 1 的验收：不复制/不猜 parse_result，直接从安装树里的陪伴插件导入真实现：
  <安装树>/astrbot_plugin_private_companion/companion_v2/capabilities/native.py:146
默认 ~/.astrbot/data/plugins/astrbot_plugin_private_companion，可用
COMPANION_PLUGIN_DIR 覆盖。找不到就 skip（不伪造通过）。
契约要点（真实现）：side_effect=none ⇒ effect 必须 "none" 且 operation_id=None；
其余 ⇒ effect=committed 时 receipt_ref 与 operation_id 都必须非空（TaskResult
execution/models.py:348-351），否则抛 ValueError("an owner receipt must support
a known effect result")。本测试对 14 个工具逐一覆盖成功/拒绝/执行异常三种回执。
"""
from __future__ import annotations
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from pc_core import task_auth
from port import PROVIDER_ID, SCHEMA, TOOL_SPECS, PcCompanionPort
COMPANION_DIR = Path(os.environ.get("COMPANION_PLUGIN_DIR") or
                     Path.home() / ".astrbot" / "data" / "plugins" /
                     "astrbot_plugin_private_companion")
UMO = "aiocqhttp:FriendMessage:10086"
def _load_contract():
    """导入安装树里的真 parse_result / SideEffect；不可用返回 None。"""
    native = COMPANION_DIR / "companion_v2" / "capabilities" / "native.py"
    if not native.is_file():
        return None
    # 追加到 sys.path 末尾而不是插到最前：陪伴安装树里也有 main.py，
    # 插到最前会让其它测试的 "import main" 解析到陪伴插件（其 import astrbot 会失败）。
    if str(COMPANION_DIR) not in sys.path:
        sys.path.append(str(COMPANION_DIR))
    try:
        from companion_v2.capabilities.native import parse_result
        from companion_v2.execution.models import SideEffect
    except Exception:  # noqa: BLE001 - 安装树不完整时跳过，不伪造
        return None
    return parse_result, SideEffect
_CONTRACT = _load_contract()
class _FakePlugin:
    """记录调用；默认成功，raise_error=True 时全部抛异常（失败回执分支）。"""
    def __init__(self, raise_error=False):
        self.raise_error = raise_error
        self.calls = []
    async def _handle(self, name, event, **kwargs):
        if self.raise_error:
            raise RuntimeError("boom")
        self.calls.append({"name": name, "kwargs": kwargs})
        return json.dumps({"ok": True, "tool": name}, ensure_ascii=False)
    def __getattr__(self, name):
        if name.startswith("pc_") or name in ("screen_elements", "screen_look", "screen_send"):
            async def _call(event, **kwargs):
                return await self._handle(name, event, **kwargs)
            return _call
        raise AttributeError(name)
#: 每个 action 的最小合法参数（只给必填项）。
_MIN_ARGS = {
    "pc_plan_run": {"steps": "[]"},
    "pc_batch": {"steps": "[]"},
    "pc_agent": {"action": "status"},
    "pc_dsh_task": {"task": "跑一下自检"},
    "pc_screen": {"action": "elements"},
    "pc_screen_send": {"region": "0,0,10,10"},
    "pc_flow": {"action": "open", "app": "WeChat"},
    "pc_doctor": {"kind": "cua"},
}
def _authorize(umo=UMO):
    task_auth.reset_for_tests()
    task_auth.begin_confirm(umo)
    task_auth.note_user_turn(umo, "确认")
def _request(port, action, arguments, kind="private"):
    return {
        "schema": SCHEMA,
        "invocation_id": "inv-contract-%s" % action,
        "parent_task_id": None,
        "tool_call_id": "call-contract-%s" % action,
        "action": action,
        "origin_key": "origin-contract-%s" % action,
        "context": {
            "audience": {"scope": {"kind": kind, "platform": "aiocqhttp",
                                   "session_id": "10086"}},
            "actor": {"subject": {"subject_id": "123456"}},
        },
        "binding": {
            "provider": PROVIDER_ID,
            "capability": TOOL_SPECS[action].capability,
            "version": port.version,
            "generation": port.generation,
        },
        "arguments": arguments,
        "arguments_hash": "sha256:contract-%s" % action,
        "deadline_at": "2026-12-09T12:00:00+08:00",
    }
class NativeReceiptContractTest(unittest.TestCase):
    """真 parse_result 逐工具断言：成功 / 拒绝 / 执行异常三种回执都不抛异常。"""
    @classmethod
    def setUpClass(cls):
        if _CONTRACT is None:
            raise unittest.SkipTest("未找到陪伴安装树，跳过真 parse_result 契约测试")
        cls._tmp = tempfile.TemporaryDirectory()
        cls._env = mock.patch.dict(os.environ,
                                   {"PC_COMPANION_DATA_ROOT": cls._tmp.name})
        cls._env.start()
    @classmethod
    def tearDownClass(cls):
        cls._env.stop()
        cls._tmp.cleanup()
    def setUp(self):
        task_auth.reset_for_tests()
        self.plugin = _FakePlugin()
        self.port = PcCompanionPort(version="0.1.0", plugin=self.plugin)
        _authorize()
    def _execute(self, action, arguments=None, kind="private", port=None):
        port = port or self.port
        request = _request(port, action, arguments if arguments is not None
                           else dict(_MIN_ARGS.get(action) or {}), kind=kind)
        return request, asyncio.run(port.execute(request))
    def _assert_contract(self, action, request, receipt):
        """真 parse_result 必须接受；并复核 ID 形状契约。"""
        spec = TOOL_SPECS[action]
        self.assertEqual(receipt["state"], "succeeded")
        expected_effect = "none" if spec.side_effect == "none" else "committed"
        self.assertEqual(receipt["effect"], expected_effect)
        # 真 parse_result（含 TaskResult.__post_init__ 的 owner receipt 校验）。
        # 注意：函数挂到类属性会变成绑定方法，这里直接用模块级元组。
        parse_result, side_effect_cls = _CONTRACT
        parse_result(json.loads(json.dumps(receipt)), request=request,
                     side_effect=side_effect_cls(spec.side_effect))
        if spec.side_effect == "none":
            self.assertIsNone(receipt["operation_id"])
            self.assertIsNone(receipt["receipt_ref"])
        else:
            for field in ("operation_id", "receipt_ref"):
                value = receipt[field]
                self.assertIsInstance(value, str)
                self.assertTrue(value, "%s 的 %s 不能为空" % (action, field))
                self.assertEqual(value, value.strip())
                self.assertLessEqual(len(value), 512)
            self.assertNotEqual(receipt["operation_id"], receipt["receipt_ref"])
        self.assertEqual(receipt["artifacts"], [])
        self.assertEqual(set(receipt), {
            "schema", "invocation_id", "origin_key", "arguments_hash", "binding",
            "state", "effect", "operation_id", "receipt_ref", "result", "artifacts"})
    def test_every_tool_success_receipt_passes_real_parse_result(self):
        for action, spec in TOOL_SPECS.items():
            with self.subTest(action=action):
                if action == "pc_screen_send":
                    _authorize()
                request, receipt = self._execute(action)
                self.assertTrue(receipt["result"]["ok"], receipt["result"])
                self._assert_contract(action, request, receipt)
    def test_every_tool_denial_receipt_passes_real_parse_result(self):
        for action in TOOL_SPECS:
            with self.subTest(action=action):
                request, receipt = self._execute(action, kind="group")
                self.assertFalse(receipt["result"]["ok"])
                self.assertEqual(receipt["result"]["error"], "session_not_private")
                self._assert_contract(action, request, receipt)
    def test_every_tool_exception_receipt_passes_real_parse_result(self):
        plugin = _FakePlugin(raise_error=True)
        port = PcCompanionPort(version="0.1.0", plugin=plugin)
        for action in TOOL_SPECS:
            with self.subTest(action=action):
                _authorize()
                request, receipt = self._execute(action, port=port)
                self.assertFalse(receipt["result"]["ok"])
                self.assertEqual(receipt["result"]["error"], "tool_failed")
                self._assert_contract(action, request, receipt)
    def test_offline_plugin_receipts_still_pass_real_parse_result(self):
        port = PcCompanionPort(version="0.1.0")
        for action in TOOL_SPECS:
            with self.subTest(action=action):
                request, receipt = self._execute(action, port=port)
                self.assertEqual(receipt["result"]["error"], "plugin_not_ready")
                self._assert_contract(action, request, receipt)
    def test_receipts_are_persisted_under_plugin_data_root(self):
        for action in ("pc_click", "pc_type"):
            self._execute(action)
        state = Path(os.environ["PC_COMPANION_DATA_ROOT"]) / "state" / "receipts"
        ledger = state / "receipts.jsonl"
        self.assertTrue(ledger.is_file(), "回执必须持久化到新插件自己的数据目录")
        lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        self.assertGreaterEqual(len(lines), 2)
        for record in lines:
            # receipt_ref = "pcr_" + operation_id[5:]（同一稳定标识的两个不透明引用）
            self.assertEqual(record["receipt_ref"], "pcr_" + record["operation_id"][5:])
            self.assertEqual(record["state"], "succeeded")
if __name__ == "__main__":
    unittest.main()
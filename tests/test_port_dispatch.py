"""P4b native 工具分发自检：假 PCControlPlugin（不触屏、不依赖 AstrBot）。
覆盖：
① 每个 action 都分发到 PCControlPlugin 上对应的方法（含参数透传）；
② 群聊/thread/未知会话类型被拒，且假插件一次都没被调用；
③ 未知 action 返回 succeeded+ok=false（不抛异常）；
④ 插件未接线时返回 plugin_not_ready；参数不闭合时抛 ValueError（宿主违约）。
"""
from __future__ import annotations
import asyncio
import json
import unittest
from pc_core import task_auth
from port import (
    PLUGIN_ID,
    PROVIDER_ID,
    SCHEMA,
    SCREEN_ACTIONS,
    TOOL_SPECS,
    PcCompanionPort,
)
#: 源实现方法：读屏三件（screen_elements/screen_look）加上拆出来的外发截图（screen_send）
SCREEN_IMPLS = frozenset(SCREEN_ACTIONS.values()) | {"screen_send"}
UMO = "aiocqhttp:FriendMessage:10086"
def _authorize(umo=UMO):
    """用 task_auth 公开状态机造一条有效授权（等价于用户二次确认 yes）。"""
    task_auth.reset_for_tests()
    task_auth.begin_confirm(umo)
    task_auth.note_user_turn(umo, "确认")
class FakePCControlPlugin:
    """记录被调用的方法名与 kwargs，返回 json 字符串（与源工具一致）。"""
    def __init__(self):
        self.calls = []
    async def _handle(self, name, event, **kwargs):
        self.calls.append({"name": name, "umo": getattr(event, "unified_msg_origin", ""),
                           "user_id": getattr(getattr(event, "message_obj", None), "sender",
                                              None).user_id if getattr(getattr(event, "message_obj", None), "sender", None) else "",
                           "kwargs": kwargs})
        return json.dumps({"ok": True, "tool": name, "echo": sorted(kwargs)}, ensure_ascii=False)
    def __getattr__(self, name):
        if name.startswith("pc_") or name in SCREEN_IMPLS:
            async def _call(event, **kwargs):
                return await self._handle(name, event, **kwargs)
            return _call
        raise AttributeError(name)
def _request(port, action, arguments=None, kind="private", context=None):
    payload = {
        "schema": SCHEMA,
        "invocation_id": "inv-p4b-0001",
        "parent_task_id": None,
        "tool_call_id": "call-p4b-0001",
        "action": action,
        "origin_key": "origin-p4b",
        "context": context if context is not None else {
            "audience": {"scope": {"kind": kind, "platform": "aiocqhttp",
                                   "session_id": "10086"}},
            "actor": {"subject": {"subject_id": "123456"}},
        },
        "binding": {
            "provider": PROVIDER_ID,
            "capability": TOOL_SPECS[action].capability if action in TOOL_SPECS else "screen.read",
            "version": port.version,
            "generation": port.generation,
        },
        "arguments": arguments if arguments is not None else {"action": "elements"},
        "arguments_hash": "sha256:p4b-selftest",
        "deadline_at": "2026-12-09T12:00:00+08:00",
    }
    return payload
#: 每个 action 一份最小合法参数（只给必填项，其余走源方法默认值）。
_MIN_ARGS = {
    "pc_plan_run": {"steps": "[]"},
    "pc_batch": {"steps": "[]"},
    "pc_dsh_task": {"task": "跑一下自检"},
    "pc_screen": {"action": "elements"},
}
class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.plugin = FakePCControlPlugin()
        # fake 插件上所有 pc_* 方法都存在 => pc_plan_run 也挂载
        self.port = PcCompanionPort(version="0.1.0", plugin=self.plugin)
        _authorize()
    def _execute(self, action, arguments=None, kind="private"):
        return asyncio.run(self.port.execute(_request(self.port, action, arguments, kind)))
    def test_every_action_dispatches_to_plugin_method(self):
        for action, spec in TOOL_SPECS.items():
            with self.subTest(action=action):
                self.plugin.calls.clear()
                arguments = dict(_MIN_ARGS.get(action) or {})
                result = self._execute(action, arguments)
                self.assertEqual(result["schema"], SCHEMA)
                self.assertEqual(result["state"], "succeeded")
                expected_effect = "none" if spec.side_effect == "none" else "committed"
                self.assertEqual(result["effect"], expected_effect)
                # 回执契约：side_effect=none 时 operation_id 必须 None；其余工具
                # 成功回执必须带非空 operation_id+receipt_ref（见 tests/test_native_receipt_contract.py）。
                if spec.side_effect == "none":
                    self.assertIsNone(result["operation_id"])
                    self.assertIsNone(result["receipt_ref"])
                else:
                    self.assertTrue(result["operation_id"], result["operation_id"])
                    self.assertTrue(result["receipt_ref"], result["receipt_ref"])
                self.assertEqual(result["artifacts"], [])
                self.assertTrue(result["result"]["ok"], result["result"])
                expected_impl = spec.impl
                if action == "pc_screen":
                    expected_impl = SCREEN_ACTIONS[str(arguments["action"])]
                self.assertEqual(result["result"]["tool"], expected_impl)
                self.assertEqual(len(self.plugin.calls), 1)
                call = self.plugin.calls[0]
                self.assertEqual(call["name"], expected_impl)
                # 私聊 umo 由 scope 精确还原（platform:FriendMessage:session_id）
                self.assertEqual(call["umo"], "aiocqhttp:FriendMessage:10086")
                self.assertEqual(call["user_id"], "123456")
    def test_arguments_are_passed_through(self):
        result = self._execute("pc_click", {"ref": "@s1:e13", "clicks": 2})
        self.assertTrue(result["result"]["ok"])
        kwargs = self.plugin.calls[0]["kwargs"]
        self.assertEqual(kwargs["ref"], "@s1:e13")
        self.assertEqual(kwargs["clicks"], 2)
    def test_manifest_mounts_plan_run_when_plugin_has_it(self):
        tools = self.port.manifest()["tools"]
        self.assertEqual(len(tools), 13)
        self.assertIn("pc_plan_run", {t["action"] for t in tools})
class SessionGateTest(unittest.TestCase):
    def setUp(self):
        self.plugin = FakePCControlPlugin()
        self.port = PcCompanionPort(version="0.1.0", plugin=self.plugin)
    def test_group_and_thread_are_denied_before_dispatch(self):
        for kind in ("group", "thread", "device", "system", ""):
            with self.subTest(kind=kind):
                self.plugin.calls.clear()
                result = asyncio.run(self.port.execute(
                    _request(self.port, "pc_click", {"ref": "@s1:e1"}, kind=kind)))
                self.assertEqual(result["state"], "succeeded")
                self.assertEqual(result["result"]["ok"], False)
                self.assertTrue(result["result"]["denied"])
                self.assertEqual(result["result"]["error"], "session_not_private")
                self.assertEqual(self.plugin.calls, [], "被拒时绝不许分发到插件方法")
    def test_missing_scope_is_denied(self):
        self.plugin.calls.clear()
        request = _request(self.port, "pc_screen", context={})
        result = asyncio.run(self.port.execute(request))
        self.assertEqual(result["result"]["scope_kind"], "unknown")
        self.assertEqual(self.plugin.calls, [])
class UnknownActionTest(unittest.TestCase):
    def setUp(self):
        self.plugin = FakePCControlPlugin()
        self.port = PcCompanionPort(version="0.1.0", plugin=self.plugin)
    def test_unknown_action_returns_ok_false_not_exception(self):
        result = asyncio.run(self.port.execute(_request(self.port, "pc_nonexistent")))
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["effect"], "none")
        self.assertFalse(result["result"]["ok"])
        self.assertEqual(result["result"]["error"], "unknown_action")
        self.assertEqual(self.plugin.calls, [])
    def test_malformed_envelope_still_raises_value_error(self):
        request = _request(self.port, "pc_screen")
        request["binding"]["version"] = "999.0.0"
        with self.assertRaises(ValueError):
            asyncio.run(self.port.execute(request))
        request = _request(self.port, "pc_screen")
        request["arguments"] = {"pwn": 1}
        with self.assertRaises(ValueError):
            asyncio.run(self.port.execute(request))
class UnwiredPluginTest(unittest.TestCase):
    def test_offline_port_reports_plugin_not_ready(self):
        port = PcCompanionPort(version="0.1.0")  # 无插件：manifest 仍可生成
        self.assertEqual(len(port.manifest()["tools"]), 12)
        result = asyncio.run(port.execute(_request(port, "pc_screen")))
        self.assertEqual(result["state"], "succeeded")
        self.assertFalse(result["result"]["ok"])
        self.assertEqual(result["result"]["error"], "plugin_not_ready")
if __name__ == "__main__":
    unittest.main()
class ActionGateTest(unittest.TestCase):
    """动作级二次确认：两个高危工具未授权时拒绝；look/search 不受影响。"""
    def setUp(self):
        self.plugin = FakePCControlPlugin()
        self.port = PcCompanionPort(version="0.1.0", plugin=self.plugin)
        task_auth.reset_for_tests()  # 无任何授权记录 = 未二次确认
    def _execute(self, action, arguments):
        return asyncio.run(self.port.execute(_request(self.port, action, arguments)))
    def test_unauthorized_send_is_denied_before_dispatch(self):
        result = self._execute("pc_screen_send", {"region": "0,0,10,10"})
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["effect"], "committed")
        self.assertFalse(result["result"]["ok"])
        self.assertTrue(result["result"]["denied"])
        self.assertEqual(result["result"]["error"], "action_confirm_required")
        self.assertEqual(self.plugin.calls, [], "闸门拒绝时绝不许分发到插件方法")
    def test_authorized_send_passes_with_original_tool_name(self):
        _authorize()
        result = self._execute("pc_screen_send", {"region": "0,0,10,10", "note": "二维码"})
        self.assertTrue(result["result"]["ok"], result["result"])
        self.assertEqual(self.plugin.calls[0]["name"], "screen_send")
        self.assertEqual(self.plugin.calls[0]["kwargs"], {"region": "0,0,10,10", "note": "二维码"})
    def test_gate_fails_open_when_state_machine_raises(self):
        original = task_auth.gate_tool
        task_auth.gate_tool = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            result = self._execute("pc_screen_send", {"note": "x"})
        finally:
            task_auth.gate_tool = original
        self.assertTrue(result["result"]["ok"], result["result"])
        self.assertTrue(self.plugin.calls)
class MergedToolDispatchTest(unittest.TestCase):
    """pc_screen 的两个子动作、拆出的独立高危工具分发 + 非法 action。"""
    def setUp(self):
        self.plugin = FakePCControlPlugin()
        self.port = PcCompanionPort(version="0.1.0", plugin=self.plugin)
        _authorize()  # 已二次确认：这里只测分发，不测闸门
    def _execute(self, action, arguments):
        return asyncio.run(self.port.execute(_request(self.port, action, arguments)))
    def test_pc_screen_dispatches_two_actions(self):
        cases = {
            "elements": ({"action": "elements", "app": "WeChat", "interactive_only": False},
                         {"app": "WeChat", "interactive_only": False}),
            "look": ({"action": "look", "region": "chat", "scale": "verify"},
                     {"region": "chat", "scale": "verify"}),
        }
        for sub, (arguments, expected_kwargs) in cases.items():
            with self.subTest(sub=sub):
                self.plugin.calls.clear()
                result = self._execute("pc_screen", dict(arguments))
                self.assertTrue(result["result"]["ok"], result["result"])
                self.assertEqual(result["result"]["tool"], SCREEN_ACTIONS[sub])
                call = self.plugin.calls[0]
                self.assertEqual(call["name"], SCREEN_ACTIONS[sub])
                self.assertEqual(call["kwargs"], expected_kwargs)
                self.assertNotIn("action", call["kwargs"])
    def test_pc_screen_send_is_standalone_tool(self):
        result = self._execute("pc_screen_send", {"region": "0,0,10,10", "note": "二维码"})
        self.assertTrue(result["result"]["ok"], result["result"])
        self.assertEqual(result["result"]["tool"], "screen_send")
        call = self.plugin.calls[0]
        self.assertEqual(call["name"], "screen_send")
        self.assertEqual(call["kwargs"], {"region": "0,0,10,10", "note": "二维码"})
        self.assertNotIn("action", call["kwargs"])
    def test_invalid_action_is_rejected(self):
        cases = (("pc_screen", "bogus"), ("pc_screen", "send"))
        for action, sub in cases:
            with self.subTest(action=action, sub=sub):
                with self.assertRaises(ValueError):
                    self._execute(action, {"action": sub})
        self.assertEqual(self.plugin.calls, [])
class _SignedScreenPlugin:
    """显式签名替身（等价源 pc_main 的 screen_elements/screen_look 真实签名）。"""
    def __init__(self):
        self.calls = []
    async def screen_elements(self, event, app="", interactive_only=True, since="", full=False):
        self.calls.append(("screen_elements", {"app": app, "interactive_only": interactive_only,
                                               "since": since, "full": full}))
        return json.dumps({"ok": True, "tool": "screen_elements"})
    async def screen_look(self, event, region="", max_width=0, window=0, scale="view"):
        self.calls.append(("screen_look", {"region": region, "max_width": max_width,
                                           "window": window, "scale": scale}))
        return json.dumps({"ok": True, "tool": "screen_look"})
class DispatchSignatureFilterTest(unittest.TestCase):
    """缺陷 2：pc_screen 共享 schema 的交叉参数按目标方法真实签名过滤并回执。
    闭合 JSON-Schema 子集不支持按 action 条件约束，模型传另一子动作专属参数时
    旧实现会 TypeError→tool_failed；现在 dispatch 前按 inspect.signature 过滤，
    被丢弃的键写进 result.ignored_params（不静默丢弃、不抛错）。
    """
    def setUp(self):
        self.plugin = _SignedScreenPlugin()
        self.port = PcCompanionPort(version="0.1.0", plugin=self.plugin)
    def _execute(self, arguments):
        return asyncio.run(self.port.execute(_request(self.port, "pc_screen", arguments)))
    def test_cross_action_parameters_are_dropped_and_reported(self):
        result = self._execute({"action": "elements", "app": "WeChat",
                                "max_width": 800, "scale": "verify"})
        self.assertTrue(result["result"]["ok"], result["result"])
        self.assertEqual(result["result"]["ignored_params"], ["max_width", "scale"])
        name, kwargs = self.plugin.calls[0]
        self.assertEqual(name, "screen_elements")
        self.assertEqual(kwargs["app"], "WeChat")
        self.assertNotIn("max_width", kwargs)
        self.assertNotIn("scale", kwargs)
    def test_look_drops_elements_only_parameters(self):
        result = self._execute({"action": "look", "region": "chat", "full": True})
        self.assertTrue(result["result"]["ok"], result["result"])
        self.assertEqual(result["result"]["ignored_params"], ["full"])
        name, kwargs = self.plugin.calls[0]
        self.assertEqual(name, "screen_look")
        self.assertEqual(kwargs["region"], "chat")
    def test_no_ignored_params_key_when_nothing_dropped(self):
        result = self._execute({"action": "elements", "app": "WeChat"})
        self.assertTrue(result["result"]["ok"], result["result"])
        self.assertNotIn("ignored_params", result["result"])
if __name__ == "__main__":
    unittest.main()
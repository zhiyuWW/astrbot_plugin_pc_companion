"""P3 记忆联动自检：离线跑，不连真实记忆插件（localhost 假服务 + 注入的端口钩子）。

运行：cd astrbot_plugin_pc_companion && python3 -m unittest tests.test_memory -v

覆盖：未启用不发请求 / 缺 key 降级 / remember 请求形状（路径/方法/鉴权/source_harness）/
recall 解析 / 非 2xx / JSON 坏 / 超时 / top_k 上限截断 / 端口成功钩子 / 失败不写。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from pc_plugin import capability_hint, cfg, memory, memory_boundary
from port import (ACTION, CAPABILITY, PROVIDER_ID, SCHEMA,
                  TOOL_SPECS, PcCompanionPort)

FAKE_KEY = "test-key-not-real-0001"


class _State:
    def __init__(self) -> None:
        self.requests = []
        self.status = 200
        self.body = {}
        self.raw_body = None
        self.delay = 0.0


class _Handler(BaseHTTPRequestHandler):
    """最小假记忆服务：记录请求，按 State 回包/延迟/改状态码。"""

    server_version = "FakeMemory/1.0"

    def do_POST(self):  # noqa: N802 - http.server 约定
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = {}
        state = self.server.state  # type: ignore[attr-defined]
        state.requests.append({
            "path": self.path,
            "method": self.command,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "payload": payload,
        })
        if state.delay:
            time.sleep(state.delay)
        body = state.raw_body if state.raw_body is not None else json.dumps(state.body).encode("utf-8")
        try:
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):  # 静音
        pass


def _port_request(port):
    return {
        "schema": SCHEMA,
        "invocation_id": "inv-p3-0001",
        "parent_task_id": None,
        "tool_call_id": "call-p3-0001",
        "action": ACTION,
        "origin_key": "origin-p3",
        "context": {"audience": {"scope": {"kind": "private"}}},
        "binding": {
            "provider": PROVIDER_ID,
            "capability": CAPABILITY,
            "version": port.version,
            "generation": port.generation,
        },
        "arguments": {"action": "look"},
        "arguments_hash": "sha256:p3-selftest",
        "deadline_at": "2026-12-09T12:00:00+08:00",
    }


class MemoryChannelTest(unittest.TestCase):
    def setUp(self):
        cfg.reset()
        memory.reset_state()
        self.state = _State()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.server.state = self.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        cfg.set("memory.base_url", self.base)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        cfg.reset()
        memory.reset_state()

    # -- helpers -----------------------------------------------------------
    def _enable(self, *, key=FAKE_KEY, timeout=1):
        cfg.set("memory.enabled", True)
        cfg.set("memory.api_key", key)
        cfg.set("memory.timeout_seconds", timeout)

    def _ok_remember(self):
        self.state.body = {"ok": True, "memory_id": "ext_test_1", "replayed": False}

    def _ok_recall(self, rows):
        self.state.body = {"ok": True, "count": len(rows), "results": rows}

    # -- 未启用 / 缺 key ----------------------------------------------------
    def test_disabled_makes_no_request(self):
        self.assertFalse(memory.enabled())
        self.assertFalse(memory.remember("不该发出去的记忆"))
        self.assertEqual(memory.recall("电脑操作"), [])
        self.assertEqual(self.state.requests, [])

    def test_missing_key_fails_soft_without_request(self):
        cfg.set("memory.enabled", True)
        self.assertTrue(memory.enabled())
        self.assertFalse(memory.ready())
        self.assertFalse(memory.remember("缺 key 不写"))
        self.assertEqual(memory.recall("缺 key 不读"), [])
        self.assertEqual(self.state.requests, [])

    def test_missing_base_url_does_not_send(self):
        cfg.set("memory.base_url", "")
        self._enable()
        self.assertEqual(memory.base_url(), memory.DEFAULT_BASE_URL)
        # base_url 为空会回落默认值，请求会真的发出去——这里改成不可解析地址验证 fail-soft。
        cfg.set("memory.base_url", "http://127.0.0.1:1")
        cfg.set("memory.timeout_seconds", 0.05)
        self.assertFalse(memory.remember("连不上也不抛"))
        self.assertEqual(memory.recall("x"), [])

    # -- remember 形状 ------------------------------------------------------
    def test_remember_request_shape(self):
        self._enable()
        self._ok_remember()
        self.assertTrue(memory.remember("pc_screen(look)：截图成功（640x400，view 档）", importance=0.5))
        self.assertEqual(len(self.state.requests), 1)
        req = self.state.requests[0]
        self.assertEqual(req["path"], "/external/v1/remember")
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["headers"].get("authorization"), "Bearer " + FAKE_KEY)
        self.assertIn("application/json", req["headers"].get("content-type", ""))
        payload = req["payload"]
        self.assertEqual(payload["source_harness"], "pc_companion")
        self.assertEqual(payload["memory_type"], "event")
        self.assertEqual(payload["content"], "pc_screen(look)：截图成功（640x400，view 档）")
        self.assertEqual(payload["importance"], 0.5)
        self.assertTrue(4 <= len(payload["idempotency_key"]) <= 128)

    def test_remember_dedupe_key_normalized(self):
        self._enable()
        self._ok_remember()
        self.assertTrue(memory.remember("同一件事", dedupe_key="ab"))
        self.assertTrue(memory.remember("同一件事", dedupe_key="ab"))
        keys = [r["payload"]["idempotency_key"] for r in self.state.requests]
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])
        self.assertTrue(4 <= len(keys[0]) <= 128)
        # 合法长度原样透传
        self.assertTrue(memory.remember("另一件事", dedupe_key="task-0001"))
        self.assertEqual(self.state.requests[-1]["payload"]["idempotency_key"], "task-0001")

    def test_remember_empty_content_is_skipped(self):
        self._enable()
        self.assertFalse(memory.remember("   "))
        self.assertEqual(self.state.requests, [])

    # -- remember 失败降级 --------------------------------------------------
    def test_remember_non_2xx_fails_soft(self):
        self._enable()
        self.state.status = 500
        self.state.body = {"ok": False, "message": "boom"}
        self.assertFalse(memory.remember("写失败"))
        self.assertEqual(len(self.state.requests), 1)

    def test_remember_bad_json_fails_soft(self):
        self._enable()
        self.state.raw_body = b"not-json-at-all"
        self.assertFalse(memory.remember("JSON 坏"))

    def test_remember_ok_false_fails_soft(self):
        self._enable()
        self.state.body = {"ok": False, "success": False}
        self.assertFalse(memory.remember("被拒绝"))

    # -- recall 解析与截断 --------------------------------------------------
    def test_recall_parses_results(self):
        self._enable()
        self._ok_recall([
            {"id": "m1", "content": "她记得今天要喝咖啡", "memory_type": "event",
             "score": 0.9, "importance": 0.6, "created_at": "2026-12-09T10:00:00Z"},
            {"id": "m2", "content": "", "score": 0.1},  # 空正文跳过
            "not-a-dict",
        ])
        rows = memory.recall("咖啡", top_k=5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["memory_id"], "m1")
        self.assertEqual(rows[0]["content"], "她记得今天要喝咖啡")
        self.assertEqual(rows[0]["score"], 0.9)
        req = self.state.requests[0]
        self.assertEqual(req["path"], "/external/v1/recall")
        self.assertEqual(req["payload"]["format"], "structured")
        self.assertEqual(req["payload"]["top_k"], 5)
        self.assertEqual(req["headers"].get("authorization"), "Bearer " + FAKE_KEY)

    def test_recall_top_k_is_clamped_to_20(self):
        self._enable()
        # memory.max_items 默认 5 会再收窄；这里放开到契约上限，单测 top_k 钳制本身。
        cfg.set("memory.max_items", memory.MAX_TOP_K)
        rows = [{"id": "m%d" % i, "content": "记忆 %d" % i} for i in range(30)]
        self._ok_recall(rows)
        out = memory.recall("记忆", top_k=999)
        self.assertEqual(len(out), 20)
        self.assertEqual(self.state.requests[0]["payload"]["top_k"], memory.MAX_TOP_K)
        self.assertEqual(self.state.requests[0]["payload"]["top_k"], 20)
        self._ok_recall(rows)
        memory.recall("记忆", top_k=0)
        self.assertEqual(self.state.requests[1]["payload"]["top_k"], 1)
        self._ok_recall(rows)
        memory.recall("记忆", top_k="bad")  # 畸形 top_k 回落默认 5
        self.assertEqual(self.state.requests[2]["payload"]["top_k"], memory.DEFAULT_TOP_K)

    def test_recall_non_2xx_and_bad_json_fail_soft(self):
        self._enable()
        self.state.status = 401
        self.state.body = {"ok": False, "message": "invalid key"}
        self.assertEqual(memory.recall("无权限"), [])
        self.state.status = 200
        self.state.raw_body = b"<html>oops</html>"
        self.assertEqual(memory.recall("坏响应"), [])

    # -- 超时 --------------------------------------------------------------
    def test_timeout_fails_soft(self):
        self._enable(timeout=0.1)
        self.state.delay = 1.0
        started = time.monotonic()
        self.assertFalse(memory.remember("超时"))
        self.assertEqual(memory.recall("超时"), [])
        self.assertLess(time.monotonic() - started, 0.8)

    def test_config_summary_masks_key(self):
        self._enable()
        summary = memory.config_summary()
        self.assertTrue(summary["enabled"])
        self.assertTrue(summary["ready"])
        self.assertTrue(summary["api_key_configured"])
        self.assertNotIn("api_key", summary)
        self.assertNotIn(FAKE_KEY, json.dumps(summary, ensure_ascii=False))
        self.assertEqual(memory.mask_key(), "<KEY>")


class _FakeScreenLook:
    """假 PCControlPlugin：只实现 screen_look，返回用例里可变的 payload。"""

    def __init__(self, owner):
        self.owner = owner

    async def screen_look(self, event, **kwargs):
        return dict(self.owner.payload)


class _FakePlugin:
    """假 PCControlPlugin：任意工具方法都返回同一个可变 payload（普通成功）。"""

    def __init__(self):
        self.payload = {"ok": True}

    def __getattr__(self, name):
        if name.startswith("__") or name == "payload":
            raise AttributeError(name)

        async def _impl(event, **kwargs):
            return dict(self.payload)

        return _impl


def _required_arguments(spec):
    """按工具闭合 schema 生成最小必填参数（enum 取首值），供 13 工具普通调用用例。"""
    props = spec.parameters.get("properties") or {}
    out = {}
    for key in spec.parameters.get("required") or ():
        node = props.get(key) or {}
        if node.get("enum"):
            out[key] = node["enum"][0]
        elif node.get("type") == "integer":
            out[key] = 1
        elif node.get("type") == "boolean":
            out[key] = False
        elif node.get("type") == "array":
            out[key] = []
        elif node.get("type") == "object":
            out[key] = {}
        else:
            out[key] = "x"
    return out


def _tool_request(port, action, arguments=None, origin_key="origin-p5"):
    return {
        "schema": SCHEMA,
        "invocation_id": "inv-p5-0001",
        "parent_task_id": None,
        "tool_call_id": "call-p5-0001",
        "action": action,
        "origin_key": origin_key,
        "context": {"audience": {"scope": {
            "kind": "private", "platform": "aiocqhttp", "session_id": "10001"}}},
        "binding": {
            "provider": PROVIDER_ID,
            "capability": CAPABILITY,
            "version": port.version,
            "generation": port.generation,
        },
        "arguments": dict(arguments or {}),
        "arguments_hash": "sha256:p5-selftest",
        "deadline_at": "2026-12-09T12:00:00+08:00",
    }


class PortMemoryHookTest(unittest.TestCase):
    """port.execute 成功后的记忆钩子：只在成功后写、未启用零请求、内容短且不含路径。"""

    def setUp(self):
        cfg.reset()
        memory.reset_state()
        self.state = _State()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.server.state = self.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        cfg.set("memory.base_url", "http://127.0.0.1:%d" % self.server.server_address[1])
        cfg.set("memory.api_key", FAKE_KEY)
        cfg.set("memory.timeout_seconds", 1)
        self.payload = {"ok": True, "image_w": 640, "image_h": 400,
                        "scale_level": "view", "path": "/tmp/secret-screen.png"}
        # P4b：port.execute 分发到 PCControlPlugin 实例；这里用假插件隔离截图与记忆钩子。
        self.port = PcCompanionPort(version="0.1.0", plugin=_FakeScreenLook(self))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        cfg.reset()
        memory.reset_state()

    def _run(self, action=ACTION, arguments=None, origin_key="origin-p5"):
        if arguments is None:
            arguments = {"action": "look"} if action == ACTION else {}

        async def _go():
            request = _tool_request(self.port, action, arguments, origin_key)
            result = await self.port.execute(request)
            drained = await self.port.drain_memory_writes(timeout=3)
            return result, drained

        return asyncio.run(_go())

    def _use_fake_plugin(self):
        self.plugin = _FakePlugin()
        self.port = PcCompanionPort(version="0.1.0", plugin=self.plugin)
        self.port._action_gate = lambda event, action: ""  # 本类只测记忆边界

    def _plan_args(self):
        return _required_arguments(TOOL_SPECS["pc_plan_run"])

    def test_plain_success_of_all_tools_writes_nothing(self):
        """① 10 个工具普通成功调用：一条记忆都不写（过程不写记忆）。"""
        self._use_fake_plugin()
        cfg.set("memory.enabled", True)
        self.state.body = {"ok": True, "memory_id": "should_not_happen"}
        for name, spec in TOOL_SPECS.items():
            self.plugin.payload = {"ok": True}
            with self.subTest(action=name):
                result, drained = self._run(name, _required_arguments(spec),
                                           origin_key="origin-" + name)
                self.assertTrue(drained)
                self.assertEqual(result["state"], "succeeded")
                self.assertTrue(result["result"].get("ok"))
        self.assertEqual(self.state.requests, [])

    def test_plan_run_milestone_writes_task_level_key(self):
        """② 任务级里程碑写 1 条，幂等键 = pctask:<origin[:32]>:done。"""
        self._use_fake_plugin()
        cfg.set("memory.enabled", True)
        self.state.body = {"ok": True, "memory_id": "ext_milestone"}
        self.plugin.payload = {"ok": True, "done": 3, "app": "微信"}
        result, drained = self._run("pc_plan_run", self._plan_args(),
                                    origin_key="task-abc-123")
        self.assertTrue(drained)
        self.assertTrue(result["result"]["ok"])
        self.assertEqual(len(self.state.requests), 1)
        payload = self.state.requests[0]["payload"]
        self.assertIn("任务完成", payload["content"])
        self.assertIn("3", payload["content"])
        self.assertIn("微信", payload["content"])
        self.assertTrue(payload["idempotency_key"].startswith("pctask:task-abc-123"))
        self.assertTrue(payload["idempotency_key"].endswith(":done"))
        self.assertEqual(payload["memory_type"], "event")
        self.assertEqual(payload["source_harness"], "pc_companion")
        self.assertLessEqual(len(payload["content"]), 120)

    def test_same_task_same_summary_writes_once(self):
        """③ 同一任务（同 origin_key）同一摘要：同键复用，只发 1 次请求。"""
        self._use_fake_plugin()
        cfg.set("memory.enabled", True)
        self.state.body = {"ok": True, "memory_id": "ext_dedupe"}
        self.plugin.payload = {"ok": True, "done": 2, "app": "浏览器"}
        self._run("pc_plan_run", self._plan_args(), origin_key="task-same")
        self._run("pc_plan_run", self._plan_args(), origin_key="task-same")
        self.assertEqual(len(self.state.requests), 1)
        keys = [r["payload"]["idempotency_key"] for r in self.state.requests]
        self.assertEqual(keys[0], memory_boundary.build_idem_key(
            "task_done", origin_key="task-same"))
        # 另一个任务不受去重台账影响
        self._run("pc_plan_run", self._plan_args(), origin_key="task-other")
        self.assertEqual(len(self.state.requests), 2)

    def test_memory_failures_do_not_change_receipt(self):
        """④ 409/429 不重试不换键，回执与工具结果完全不受影响。"""
        self._use_fake_plugin()
        cfg.set("memory.enabled", True)
        self.plugin.payload = {"ok": True, "done": 1, "app": "微信"}
        for status, code, origin in ((409, "idempotency_conflict", "task-409"),
                                     (429, "rate_limited", "task-429")):
            with self.subTest(status=status):
                memory_boundary.reset_state()
                self.state.status = status
                self.state.body = {"ok": False, "code": code}
                before = len(self.state.requests)
                result, drained = self._run("pc_plan_run", self._plan_args(),
                                            origin_key=origin)
                self.assertTrue(drained)
                self.assertEqual(result["state"], "succeeded")
                self.assertTrue(result["result"]["ok"])
                self.assertEqual(len(self.state.requests) - before, 1)  # 只发一次，不重试

    def test_continuous_failures_trip_breaker_but_receipt_ok(self):
        """④ 连续 3 次失败 => 5 分钟熔断：第 4 个任务零请求，回执照常。"""
        self._use_fake_plugin()
        cfg.set("memory.enabled", True)
        self.plugin.payload = {"ok": True, "done": 1, "app": "微信"}
        self.state.status = 500
        self.state.body = {"ok": False, "message": "boom"}
        receipts = []
        for index in range(4):
            result, drained = self._run("pc_plan_run", self._plan_args(),
                                        origin_key="task-fail-%d" % index)
            self.assertTrue(drained)
            receipts.append(result)
        self.assertEqual(len(self.state.requests), 3)  # 前 3 次各 1 请求，第 4 次熔断
        self.assertFalse(memory_boundary.write_allowed())
        for result in receipts:
            self.assertEqual(result["state"], "succeeded")
            self.assertTrue(result["result"]["ok"])
        memory_boundary.reset_state()
        self.assertTrue(memory_boundary.write_allowed())

    def test_disabled_hook_makes_no_request(self):
        self._use_fake_plugin()
        self.assertFalse(memory.enabled())
        result, drained = self._run("pc_plan_run", self._plan_args())
        self.assertTrue(drained)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(self.state.requests, [])

    def test_failed_payload_is_not_written(self):
        self._use_fake_plugin()
        cfg.set("memory.enabled", True)
        self.plugin.payload = {"ok": False, "error": "capture_failed", "msg": "截图失败"}
        self.state.body = {"ok": True, "memory_id": "should_not_happen"}
        result, drained = self._run()
        self.assertTrue(drained)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(self.state.requests, [])


class MemoryBoundaryTest(unittest.TestCase):
    """判据/键口径/熔断的纯函数单测（不发网络请求）。"""

    def setUp(self):
        cfg.reset()
        memory_boundary.reset_state()

    def tearDown(self):
        cfg.reset()
        memory_boundary.reset_state()

    def test_idem_key_formats(self):
        pref_a = memory_boundary.build_idem_key("pref", umo="umo-1", norm=" 别动我微信 ")
        pref_b = memory_boundary.build_idem_key("pref", umo="umo-1", norm="别动我微信")
        self.assertEqual(pref_a, pref_b)
        self.assertTrue(pref_a.startswith("pcpref:"))
        self.assertNotEqual(pref_a, memory_boundary.build_idem_key(
            "pref", umo="umo-2", norm="别动我微信"))
        task = memory_boundary.build_idem_key("task_done", origin_key="x" * 64)
        self.assertEqual(task, "pctask:" + "x" * 32 + ":done")
        blocked = memory_boundary.build_idem_key("task_blocked", origin_key="abc")
        self.assertEqual(blocked, "pctask:abc:blocked")
        env = memory_boundary.build_idem_key("env", norm="默认浏览器换成 Chrome")
        self.assertTrue(env.startswith("pcenv:"))
        for key in (pref_a, task, blocked, env):
            self.assertTrue(4 <= len(key) <= 128, key)
        with self.assertRaises(ValueError):
            memory_boundary.build_idem_key("task_done", origin_key="")
        with self.assertRaises(ValueError):
            memory_boundary.build_idem_key("nope")

    def test_judge_write_ignores_process_tools(self):
        for action in sorted(memory_boundary.NEVER_WRITE_ACTIONS):
            with self.subTest(action=action):
                self.assertIsNone(memory_boundary.judge_write(
                    action, {"ok": True, "done": 5, "app": "微信"},
                    origin_key="task-1", arguments={}))

    def test_judge_write_task_milestone_and_idempotency(self):
        payload = {"ok": True, "done": 3, "app": "微信"}
        draft = memory_boundary.judge_write("pc_plan_run", payload,
                                            origin_key="task-1", arguments={})
        self.assertIsNotNone(draft)
        self.assertEqual(draft.kind, "task_done")
        self.assertEqual(draft.memory_type, "event")
        self.assertEqual(draft.dedupe_key, "pctask:task-1:done")
        same = memory_boundary.judge_write("pc_plan_run", payload,
                                           origin_key="task-1", arguments={})
        self.assertEqual(draft, same)
        # 无 done / 无 origin_key / 非任务级工具 => 不写
        self.assertIsNone(memory_boundary.judge_write(
            "pc_plan_run", {"ok": True}, origin_key="task-1"))
        self.assertIsNone(memory_boundary.judge_write(
            "pc_plan_run", payload, origin_key=""))
        self.assertIsNone(memory_boundary.judge_write(
            "pc_click", payload, origin_key="task-1"))

    def test_judge_write_blocked_only_for_env_codes(self):
        self.assertIsNone(memory_boundary.judge_write(
            "pc_plan_run", {"ok": False, "code": "tool_failed"}, origin_key="t"))
        draft = memory_boundary.judge_write(
            "pc_plan_run", {"ok": False, "code": "permission_denied",
                            "msg": "辅助功能未授权"}, origin_key="t")
        self.assertIsNotNone(draft)
        self.assertEqual(draft.kind, "task_blocked")
        self.assertEqual(draft.dedupe_key, "pctask:t:blocked")
        self.assertIn("阻塞", draft.content)

    def test_judge_write_env_fact_requires_explicit_field(self):
        self.assertIsNone(memory_boundary.judge_write(
            "pc_doctor", {"ok": True, "text": "诊断输出"}, origin_key="t"))
        draft = memory_boundary.judge_write(
            "pc_plan_run", {"ok": True, "env_facts": ["默认浏览器换成 Chrome"]},
            origin_key="t", arguments={})
        self.assertIsNotNone(draft)
        self.assertEqual(draft.kind, "env")
        self.assertTrue(draft.dedupe_key.startswith("pcenv:"))

    def test_pref_draft_uses_pref_key(self):
        draft = memory_boundary.build_pref_draft(
            "aiocqhttp:FriendMessage:10001", "称呼", "以后叫我小林")
        self.assertIsNotNone(draft)
        self.assertEqual(draft.kind, "pref")
        self.assertTrue(draft.dedupe_key.startswith("pcpref:"))
        self.assertEqual(draft.memory_type, "explicit_memory")

    def test_should_recall_signal_and_context_gap(self):
        self.assertTrue(memory_boundary.should_recall("你记得我上次说的吗"))
        self.assertTrue(memory_boundary.should_recall("以后别动我微信"))
        self.assertFalse(memory_boundary.should_recall("打开微信"))
        self.assertFalse(memory_boundary.should_recall(""))
        self.assertFalse(memory_boundary.should_recall(
            "你记得我上次说的吗",
            context_text=memory_boundary.RECALL_MARKER + "她喜欢深色模式"))
        query = memory_boundary.build_recall_query("x" * 800)
        self.assertLessEqual(len(query), 500)
        self.assertIn("偏好", query)

    def test_format_recall_hint_filters_legacy_noise_and_caps(self):
        rows = [{"content": "pc_click：执行成功"},
                {"content": "pc_screen(look)：截图成功（640x400，view 档）"},
                {"content": "她喜欢深色模式"},
                {"content": "她讨厌自动更新"},
                {"content": "她习惯用 Chrome"},
                {"content": "她叫我小林"}]
        hint = memory_boundary.format_recall_hint(rows)
        self.assertIn(memory_boundary.RECALL_MARKER, hint)
        self.assertIn("深色模式", hint)
        self.assertNotIn("执行成功", hint)
        self.assertNotIn("截图成功", hint)
        self.assertLessEqual(len(hint), 300)
        self.assertEqual(hint.count("；"), 2)  # top_k=3：只保留 3 条

    def test_breaker_three_failures_and_conflict_ignored(self):
        breaker = memory_boundary.Breaker(threshold=3, seconds=300)
        self.assertTrue(breaker.allowed(now=0))
        self.assertFalse(breaker.failure("idempotency_conflict", now=0))
        self.assertTrue(breaker.allowed(now=0))
        self.assertFalse(breaker.failure("http_500", now=0))
        self.assertFalse(breaker.failure("http_500", now=0))
        self.assertTrue(breaker.failure("http_500", now=0))  # 第 3 次触发熔断
        self.assertFalse(breaker.allowed(now=1))
        self.assertTrue(breaker.allowed(now=301))
        breaker.success()
        self.assertTrue(breaker.allowed(now=302))


class MemoryRecallHintTest(unittest.TestCase):
    """读侧接线：只有信号词命中才读，且每轮只 1 次、每会话 ≤3 次。"""

    def setUp(self):
        cfg.reset()
        memory.reset_state()
        memory_boundary.reset_state()
        self.state = _State()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.server.state = self.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        cfg.set("memory.base_url", "http://127.0.0.1:%d" % self.server.server_address[1])
        cfg.set("memory.api_key", FAKE_KEY)
        cfg.set("memory.timeout_seconds", 1)
        cfg.set("memory.enabled", True)
        self._orig_private = capability_hint._private

    def tearDown(self):
        capability_hint._private = self._orig_private
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        cfg.reset()
        memory.reset_state()
        memory_boundary.reset_state()

    def _call(self, text, private=True):
        capability_hint._private = lambda event: private
        event = SimpleNamespace(unified_msg_origin="aiocqhttp:FriendMessage:10001")
        req = SimpleNamespace(system_prompt="", extra_user_content_parts=[])
        hint = asyncio.run(capability_hint._memory_context(None, event, req, text))
        return hint, req

    def test_signal_word_triggers_one_recall_per_round(self):
        """⑤⑥ 信号词命中只读 1 次（top_k=3）；同一轮再次触发不再读。"""
        self.state.body = {"ok": True, "count": 2, "results": [
            {"id": "m1", "content": "她喜欢深色模式"},
            {"id": "m2", "content": "pc_click：执行成功"},
        ]}
        hint, req = self._call("你记得我上次说的习惯吗")
        self.assertIn(memory_boundary.RECALL_MARKER, hint)
        self.assertIn("深色模式", hint)
        self.assertNotIn("执行成功", hint)
        self.assertIn(memory_boundary.RECALL_MARKER, req.system_prompt)
        self.assertEqual(len(self.state.requests), 1)
        recall_req = self.state.requests[0]
        self.assertEqual(recall_req["path"], "/external/v1/recall")
        self.assertEqual(recall_req["payload"]["top_k"],
                         memory_boundary.RECALL_TOP_K)
        self.assertIn("偏好", recall_req["payload"]["query"])
        # 同一轮同一条消息（LLM 重试）不再读
        self._call("你记得我上次说的习惯吗")
        self.assertEqual(len(self.state.requests), 1)
        # 换一条消息：本会话第 2 次（上限 3）允许
        self._call("以后别动我微信")
        self.assertEqual(len(self.state.requests), 2)

    def test_no_signal_words_makes_zero_recall(self):
        """⑥ 无信号词 => recall 0 调用。"""
        self.state.body = {"ok": True, "results": [{"id": "m1", "content": "她喜欢深色模式"}]}
        hint, _req = self._call("打开微信")
        self.assertEqual(hint, "")
        self.assertEqual(self.state.requests, [])

    def test_non_private_session_does_not_read(self):
        self.state.body = {"ok": True, "results": [{"id": "m1", "content": "她喜欢深色模式"}]}
        hint, _req = self._call("你记得我上次说的吗", private=False)
        self.assertEqual(hint, "")
        self.assertEqual(self.state.requests, [])

    def test_on_request_is_wired_to_memory_context(self):
        import inspect

        source = inspect.getsource(capability_hint.on_request)
        self.assertIn("_memory_context", source)


if __name__ == "__main__":
    unittest.main()


class MemoryDetailLevelTest(unittest.TestCase):
    """P5 减负：detail_level=summary 写入显著短于 full；off 零请求；recall 条数受 max_items 约束。"""

    LONG_DETAIL = (
        "目标：把微信切到通讯录并给张三发消息\n"
        "步骤：1) 点击微信图标 2) 等待主界面 3) 点击通讯录 4) 搜索张三 5) 点开对话 6) 输入并发送\n"
        "对话原文：她说「帮我看看张三在不在」然后我一直点来点去最后成功了。"
    ) * 3

    def setUp(self):
        cfg.reset()
        memory.reset_state()
        self.state = _State()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.server.state = self.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        cfg.set("memory.base_url", "http://127.0.0.1:%d" % self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        cfg.reset()
        memory.reset_state()

    def _enable(self):
        cfg.set("memory.enabled", True)
        cfg.set("memory.api_key", FAKE_KEY)
        cfg.set("memory.timeout_seconds", 1)
        self.state.body = {"ok": True, "memory_id": "ext_detail_1"}

    def test_defaults_are_summary_and_five_items(self):
        self.assertEqual(memory.detail_level(), "summary")
        self.assertEqual(memory.max_items(), 5)
        summary = memory.config_summary()
        self.assertEqual(summary["detail_level"], "summary")
        self.assertEqual(summary["max_items"], 5)

    def test_summary_write_is_significantly_shorter_than_full(self):
        self._enable()
        cfg.set("memory.detail_level", "full")
        self.assertTrue(memory.remember(self.LONG_DETAIL))
        full_content = self.state.requests[-1]["payload"]["content"]
        self.assertEqual(full_content, self.LONG_DETAIL.strip())
        full_len = len(full_content)

        cfg.set("memory.detail_level", "summary")
        self.assertTrue(memory.remember(self.LONG_DETAIL))
        summary_content = self.state.requests[-1]["payload"]["content"]
        self.assertLessEqual(len(summary_content), memory.SUMMARY_MAX_CHARS)
        self.assertLess(len(summary_content), full_len * 0.5)  # 显著小于
        self.assertLess(len(summary_content), full_len)
        self.assertNotIn("步骤：", summary_content)  # 不写逐步动作

    def test_off_makes_no_request(self):
        self._enable()
        cfg.set("memory.detail_level", "off")
        self.assertFalse(memory.remember("任务完成"))
        self.assertEqual(memory.recall("任务"), [])
        self.assertEqual(self.state.requests, [])

    def test_compose_memory_summary_vs_full(self):
        goal, fact = "把微信切到通讯录并给张三发消息", "微信需先点进入微信再点通讯录"
        steps = ["点击微信图标", "点击通讯录", "搜索张三", "输入并发送"]
        summary = memory.compose_memory(goal, True, fact, steps=steps)
        full = memory.compose_memory(goal, True, fact, steps=steps, level="full")
        self.assertLessEqual(len(summary), memory.SUMMARY_MAX_CHARS)
        self.assertIn("目标：", summary)
        self.assertIn("成功", summary)
        self.assertIn(fact[:8], summary)
        self.assertNotIn("步骤：", summary)
        self.assertGreater(len(full), len(summary))
        self.assertIn("步骤：", full)
        self.assertEqual(memory.compose_memory(goal, True, fact, level="off"), "")
        self.assertIn("失败", memory.compose_memory(goal, False))

    def test_recall_capped_by_max_items(self):
        self._enable()
        rows = [{"id": "m%d" % i, "content": "第%d条" % i} for i in range(10)]
        self.state.body = {"ok": True, "count": len(rows), "results": rows}
        cfg.set("memory.max_items", 2)
        out = memory.recall("任务", top_k=10)
        self.assertEqual(len(out), 2)
        self.assertEqual(self.state.requests[-1]["payload"]["top_k"], 2)

    def test_max_items_is_clamped(self):
        cfg.set("memory.max_items", 999)
        self.assertEqual(memory.max_items(), memory.MAX_MAX_ITEMS)
        cfg.set("memory.max_items", 0)
        self.assertEqual(memory.max_items(), 1)
        cfg.set("memory.max_items", "bad")
        self.assertEqual(memory.max_items(), memory.DEFAULT_MAX_ITEMS)


if __name__ == "__main__":
    unittest.main()

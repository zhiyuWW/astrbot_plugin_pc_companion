"""P2b 面板数据层自检（纯 stdlib；临时目录造夹具，不碰真实数据根）。
运行：PYTHONPATH=. python3 -m unittest discover -s tests -v
"""
from __future__ import annotations
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from pc_plugin import panel_api
class _FakeRequest:
    """鸭子类型的宿主 request：只提供 username / query。"""
    def __init__(self, username="admin", query=None):
        self.username = username
        self.query = dict(query or {})
class _FakePort:
    def manifest(self):
        return {"provider_id": "pc_companion.native", "generation": "g1", "tools": [{"action": "pc_screen"}]}
#: 合成标识：不写任何真实用户名 / QQ / 端口。
STUB_OWNER = "stub-owner"       # 宿主 dashboard.username
STUB_EXTRA = "stub-extra"       # 可选扩展名单里的账号
STUB_OTHER = "stub-other"
#: 宿主全局配置的鸭子类型替身（AstrBotConfig 的口径：mapping/dict-like）。
STUB_HOST_CONFIG = {"dashboard": {"username": STUB_OWNER}, "admins_id": [STUB_OWNER]}
def _service(root, username=STUB_OWNER, extra_ids=None, host_config=STUB_HOST_CONFIG, **kwargs):
    """构造 PanelService：请求身份 / 宿主全局配置 / 可选扩展名单都用 stub。"""
    request = _FakeRequest(username)
    config = {}
    if extra_ids is not None:
        config = {"admin": {"panel_user_ids": extra_ids}}
    return panel_api.PanelService(
        version="0.1.0",
        data_root=root,
        config=config,
        request_getter=lambda: request,
        host_admins_getter=lambda: host_config,
        **kwargs,
    )
class EmptyDirsTest(unittest.TestCase):
    def test_overview_and_items_on_empty_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = _service(tmp)
            overview = service.overview()
            self.assertEqual(overview["plugin"]["version"], "0.1.0")
            self.assertFalse(overview["port"]["available"])
            self.assertEqual(overview["port"]["reason"], "port_missing")
            self.assertEqual(overview["tasks"]["running"], 0)
            self.assertIsNone(overview["last_error"])
            self.assertFalse(overview["data"]["audit"]["exists"])
            self.assertEqual(overview["data"]["audit"]["count"], 0)
            self.assertFalse(overview["data"]["shots"]["exists"])
            audit = service.items("audit")
            self.assertEqual(audit["items"], [])
            self.assertEqual(audit["total"], 0)
            self.assertFalse(audit["exists"])
            shots = service.items("shots")
            self.assertEqual(shots["items"], [])
            self.assertEqual(shots["total"], 0)
            self.assertFalse(shots["exists"])
    def test_response_envelope_and_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(tmp).overview_response()
            self.assertEqual(response["status"], "ok")
            self.assertIn("plugin", response["data"])
class AuditItemsTest(unittest.TestCase):
    def _write(self, root, lines):
        logs = Path(root) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "audit.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    def test_bad_lines_and_desc_order_and_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, [
                json.dumps({"ts": 100, "action": "pc_screen", "allowed": True, "uid": "u1"}),
                "{not valid json",
                json.dumps({"ts": 300, "action": "pc_click", "allowed": False, "uid": "u2", "summary": "拒绝"}),
                json.dumps([1, 2, 3]),
                json.dumps({"ts": 200, "action": "pc_type", "allowed": True, "uid": "u3"}),
            ])
            data = _service(tmp).items("audit", 2)
            self.assertTrue(data["exists"])
            self.assertEqual(data["total"], 3)      # 3 条合法对象
            self.assertEqual(data["bad_lines"], 2)  # 坏 JSON + 非对象各 1
            self.assertEqual(data["limit"], 2)
            self.assertEqual([row["action"] for row in data["items"]], ["pc_click", "pc_type"])
            self.assertEqual(data["items"][0]["allowed"], False)
            self.assertEqual(data["items"][0]["uid"], "u2")
            self.assertEqual(data["items"][0]["summary"], "拒绝")
            self.assertTrue(data["items"][0]["time"])
    def test_limit_parsing_and_bad_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = _service(tmp)
            self.assertEqual(panel_api.parse_limit("0"), 1)
            self.assertEqual(panel_api.parse_limit("9999"), 200)
            self.assertEqual(panel_api.parse_limit("abc"), panel_api.DEFAULT_LIMIT)
            self.assertEqual(panel_api.parse_limit(None), panel_api.DEFAULT_LIMIT)
            self.assertEqual(service.items("audit", "3")["limit"], 3)
            with self.assertRaises(panel_api.PanelError):
                service.items("bogus", 1)
            response = service.items_response("bogus", 1)
            self.assertEqual(response["status"], "error")
            self.assertEqual(response["code"], "bad_kind")
class ShotItemsTest(unittest.TestCase):
    def test_image_files_sorted_and_filtered(self):
        with tempfile.TemporaryDirectory() as tmp:
            shots = Path(tmp) / "artifacts" / "shots"
            shots.mkdir(parents=True)
            old = shots / "a.png"
            new = shots / "b.JPG"
            old.write_bytes(b"x" * 10)
            new.write_bytes(b"y" * 20)
            (shots / "note.txt").write_text("ignore", encoding="utf-8")
            (shots / "subdir").mkdir()
            os.utime(old, (1_700_000_000, 1_700_000_000))
            os.utime(new, (1_700_000_100, 1_700_000_100))
            data = _service(tmp).items("shots", 50)
            self.assertTrue(data["exists"])
            self.assertEqual(data["total"], 2)
            self.assertEqual([row["name"] for row in data["items"]], ["b.JPG", "a.png"])
            self.assertEqual(data["items"][0]["size"], 20)
            self.assertIsInstance(data["items"][0]["mtime"], float)
            self.assertTrue(data["items"][0]["time"])
class AdminAutoMatchTest(unittest.TestCase):
    """面板访问 = 「当前身份属于 AstrBot 管理员」；不再要求手填名单。"""
    def test_host_dashboard_account_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(tmp).overview_response()
            self.assertEqual(response["status"], "ok")
            self.assertIn("plugin", response["data"])
    def test_host_admins_id_entry_allowed(self):
        # dashboard.username 不是该账号，但它在宿主 admins_id 里 → 仍算宿主管理员
        config = {"dashboard": {"username": STUB_OWNER}, "admins_id": ["stub-chat-admin"]}
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(tmp, username="stub-chat-admin", host_config=config).overview_response()
            self.assertEqual(response["status"], "ok")
    def test_non_admin_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(tmp, username=STUB_OTHER).overview_response()
            self.assertEqual(response["status"], "error")
            self.assertEqual(response["code"], "not_admin")
    def test_missing_identity_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(tmp, username="  ").overview_response()
            self.assertEqual(response["status"], "error")
            self.assertEqual(response["code"], "unauthenticated")
    def test_host_identity_unavailable_fail_closed(self):
        # 读不到宿主管理员身份 ⇒ 拒绝，理由码表达「无法确认管理员身份」
        with tempfile.TemporaryDirectory() as tmp:
            for host_config in ({}, None):
                response = _service(tmp, host_config=host_config).overview_response()
                self.assertEqual(response["status"], "error")
                self.assertEqual(response["code"], "admin_identity_unavailable")
                self.assertNotEqual(response["code"], "panel_not_configured")
    def test_host_identity_getter_error_is_fail_closed(self):
        def boom():
            raise RuntimeError("host config unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            service = panel_api.PanelService(
                version="0.1.0",
                data_root=tmp,
                request_getter=lambda: _FakeRequest(STUB_OWNER),
                host_admins_getter=boom,
            )
            response = service.overview_response()
            self.assertEqual(response["code"], "admin_identity_unavailable")
    def test_optional_extension_list_hit_and_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            hit = _service(tmp, username=STUB_EXTRA, extra_ids=STUB_EXTRA).overview_response()
            self.assertEqual(hit["status"], "ok")
            miss = _service(tmp, username=STUB_EXTRA, extra_ids="someone-else").overview_response()
            self.assertEqual(miss["status"], "error")
            self.assertEqual(miss["code"], "not_admin")
    def test_empty_extension_list_never_blocks_host_admin(self):
        with tempfile.TemporaryDirectory() as tmp:
            for extra in (None, "", []):
                response = _service(tmp, extra_ids=extra).overview_response()
                self.assertEqual(response["status"], "ok")
    def test_extension_list_works_without_host_identity(self):
        # 显式扩展名单是开发者的主动放行，不依赖宿主身份可读性
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(tmp, username=STUB_EXTRA, extra_ids=STUB_EXTRA, host_config={}).overview_response()
            self.assertEqual(response["status"], "ok")
    def test_parse_admin_ids(self):
        self.assertEqual(panel_api.parse_admin_ids(" a, b ，c;d "), ["a", "b", "c", "d"])
        self.assertEqual(panel_api.parse_admin_ids(["a", " b "]), ["a", "b"])
        self.assertEqual(panel_api.parse_admin_ids(""), [])
    def test_parse_host_admins(self):
        self.assertEqual(
            panel_api.parse_host_admins({"dashboard": {"username": "a"}, "admins_id": ["b", "a"]}),
            ["a", "b"],
        )
        self.assertEqual(panel_api.parse_host_admins({}), [])
        self.assertEqual(panel_api.parse_host_admins(None), [])
class OverviewStatusTest(unittest.TestCase):
    def test_port_screen_tasks_and_last_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "state" / "jobs"
            jobs.mkdir(parents=True)
            (jobs / "t1.jsonl").write_text("{}\n", encoding="utf-8")
            (jobs / "t2.jsonl").write_text("{}\n", encoding="utf-8")
            service = _service(
                tmp,
                port=_FakePort(),
                screen_probe=lambda: {"available": True, "platform": "darwin"},
            )
            overview = service.overview()
            self.assertTrue(overview["port"]["available"])
            self.assertEqual(overview["port"]["tools"], 1)
            self.assertEqual(overview["port"]["provider_id"], "pc_companion.native")
            self.assertTrue(overview["screen"]["available"])
            self.assertEqual(overview["tasks"]["running"], 2)
            self.assertEqual(overview["tasks"]["source"], "jobs_dir")
            panel_api.note_error("模拟错误", "unit")
            self.assertEqual(service.overview()["last_error"]["message"], "模拟错误")
            panel_api.clear_error()
            self.assertIsNone(service.overview()["last_error"])
    def test_injected_task_counter(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = _service(tmp, task_counter=lambda: 3)
            self.assertEqual(service.overview()["tasks"], {"running": 3, "source": "injected"})
class RegistrationTest(unittest.TestCase):
    def test_routes_are_fixed_and_register_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = _service(tmp)
            routes = [(spec[0], spec[2]) for spec in service.web_api_specs()]
            self.assertEqual(routes, [
                ("/astrbot_plugin_pc_companion/panel/overview", ["GET"]),
                ("/astrbot_plugin_pc_companion/panel/items", ["GET"]),
            ])
            class _Context:
                def __init__(self):
                    self.calls = []
                def register_web_api(self, route, handler, methods, desc):
                    self.calls.append((route, handler, methods, desc))
            context = _Context()
            self.assertTrue(panel_api.register_web_api(context, service))
            self.assertEqual([call[0] for call in context.calls], [
                "/astrbot_plugin_pc_companion/panel/overview",
                "/astrbot_plugin_pc_companion/panel/items",
            ])
            # handler 无参可调，返回信封
            envelope = asyncio.run(context.calls[0][1]())
            self.assertEqual(envelope["status"], "ok")
            class _Broken:
                def register_web_api(self, *args, **kwargs):
                    raise RuntimeError("boom")
            self.assertFalse(panel_api.register_web_api(_Broken(), service))
            self.assertFalse(panel_api.register_web_api(object(), service))
            self.assertFalse(panel_api.register_web_api(None, service))
    def test_items_handler_reads_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            request = _FakeRequest("admin", {"kind": "shots", "limit": "7"})
            service = panel_api.PanelService(
                version="0.1.0",
                data_root=tmp,
                config={},
                request_getter=lambda: request,
                host_admins_getter=lambda: {"dashboard": {"username": "admin"}},
            )
            envelope = asyncio.run(service.web_api_specs()[1][1]())
            self.assertEqual(envelope["status"], "ok")
            self.assertEqual(envelope["data"]["kind"], "shots")
            self.assertEqual(envelope["data"]["limit"], 7)
if __name__ == "__main__":
    unittest.main()
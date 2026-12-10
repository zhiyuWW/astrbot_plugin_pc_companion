"""可写配置面板自检（纯 stdlib；临时目录造夹具，不碰真实 data/config）。
运行：cd <repo> && PYTHONPATH=. python3 -m unittest tests.test_panel_config -v
覆盖任务约定的 5 项：
  1) 非管理员被拒（fail-closed；扩展名单只做加法）
  2) schema → 表单字段展平正确（叶子数量/键集合 == cfg.DEFAULTS）
  3) 保存写入后回读一致（原子替换、未改键保留、敏感项不回显）
  4) 非法值被拒且整次保存不落盘
  5) 原子写/备份存在；写失败时原文件不变、临时文件清理
"""
from __future__ import annotations
import asyncio
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from pc_plugin import cfg
from pc_plugin import panel_config_api as pca
REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "_conf_schema.json"
STUB_OWNER = "stub-owner"      # 宿主 dashboard.username / admins_id
STUB_EXTRA = "stub-extra"      # admin.panel_user_ids 扩展名单
STUB_OTHER = "stub-other"      # 非管理员
class _FakeRequest:
    """鸭子类型的宿主 request：面板只读 username。"""
    def __init__(self, username=""):
        self.username = username
        self.query = {}
class _FakeConfig(dict):
    """鸭子类型的 AstrBotConfig：dict-like + config_path 属性。"""
    def __init__(self, data=None, config_path=""):
        super().__init__(data or {})
        self.config_path = str(config_path)
class _FakeCfgModule:
    """替身 cfg 单例：记录 load() 收到的嵌套配置（验证运行期热读）。"""
    def __init__(self):
        self.loaded = None
    def load(self, values):
        self.loaded = dict(values) if isinstance(values, dict) else values
        return self
def _service(config_path, *, username=STUB_OWNER, host_admins=(STUB_OWNER,), body=None,
             config=None, extra_ids=None, cfg_module=None):
    request = _FakeRequest(username)
    cfg_obj = config if config is not None else _FakeConfig()
    if extra_ids is not None:
        cfg_obj["admin"] = {"panel_user_ids": extra_ids}
    return pca.ConfigService(
        version="0.1.0",
        config=cfg_obj,
        config_path=str(config_path),
        schema_path=str(SCHEMA_PATH),
        request_getter=lambda: request,
        host_admins_getter=lambda: list(host_admins),
        body_getter=(lambda: body) if body is not None else None,
        cfg_module=cfg_module if cfg_module is not None else _FakeCfgModule(),
    )
def _written_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))
class SchemaFormTest(unittest.TestCase):
    """② schema 展平：键集合必须与 cfg.DEFAULTS 完全一致。"""
    def test_schema_leaves_equal_defaults_both_ways(self):
        schema = pca.load_schema(SCHEMA_PATH)
        leaves = pca.schema_keys(schema)
        self.assertEqual(len(leaves), len(set(leaves)), "schema 存在重复叶子键")
        only_schema = sorted(set(leaves) - set(cfg.DEFAULTS))
        only_defaults = sorted(set(cfg.DEFAULTS) - set(leaves))
        self.assertEqual(only_schema, [], "只在 schema 里出现的键：%s" % only_schema)
        self.assertEqual(only_defaults, [], "只在 DEFAULTS 里出现的键：%s" % only_defaults)
        self.assertEqual(len(leaves), len(cfg.DEFAULTS))
    def test_snapshot_groups_flatten_to_all_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = _service(Path(tmp) / "pc_config.json")
            response = service.snapshot_response()
            self.assertEqual(response["status"], "ok", response)
            data = response["data"]
            self.assertEqual(data["count"], len(cfg.DEFAULTS))
            self.assertEqual(pca.form_field_count(data["groups"]), len(cfg.DEFAULTS))
            keys = []
            def walk(groups):
                for group in groups:
                    keys.extend(field["key"] for field in group["fields"])
                    walk(group["subgroups"])
            walk(data["groups"])
            self.assertEqual(sorted(keys), sorted(cfg.DEFAULTS))
            fields = {field["key"]: field for group in data["groups"]
                      for field in group["fields"]}
            # 嵌套分组（advanced.dsh）必须在子组里
            subgroup_keys = set()
            def walk_sub(groups):
                for group in groups:
                    subgroup_keys.update(field["key"] for field in group["fields"])
                    walk_sub(group["subgroups"])
            walk_sub(data["groups"])
            self.assertIn("advanced.dsh.timeout_seconds", subgroup_keys)
            # 类型/默认值/敏感项口径
            self.assertEqual(fields["overlay.opacity"]["type"], "float")
            self.assertEqual(fields["overlay.opacity"]["default"], 0.9)
            self.assertEqual(fields["remote.link_ttl_minutes"]["type"], "int")
            self.assertEqual(fields["enabled"]["type"], "bool")
            api_key = None
            def find(groups):
                nonlocal api_key
                for group in groups:
                    for field in group["fields"]:
                        if field["key"] == "remote.api_key":
                            api_key = field
                    find(group["subgroups"])
            find(data["groups"])
            self.assertTrue(api_key["secret"])
            self.assertEqual(api_key["value"], "", "敏感项不得回显明文")
            self.assertFalse(api_key["configured"])
    def test_secret_value_masked_but_marked_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _FakeConfig({"remote": {"api_key": "sk-should-not-leak"}})
            service = _service(Path(tmp) / "pc_config.json", config=config)
            data = service.snapshot_response()["data"]
            flat = {}
            def walk(groups):
                for group in groups:
                    for field in group["fields"]:
                        flat[field["key"]] = field
                    walk(group["subgroups"])
            walk(data["groups"])
            self.assertEqual(flat["remote.api_key"]["value"], "")
            self.assertTrue(flat["remote.api_key"]["configured"])
class AuthTest(unittest.TestCase):
    """① 非管理员被拒；鉴权与只读面板复用同一判定。"""
    def test_anonymous_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(Path(tmp) / "c.json", username="").snapshot_response()
            self.assertEqual(response["status"], "error")
            self.assertEqual(response["code"], "unauthenticated")
    def test_non_admin_rejected_on_get_and_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            response = _service(path, username=STUB_OTHER).snapshot_response()
            self.assertEqual(response["code"], "not_admin")
            saved = _service(path, username=STUB_OTHER, body={"values": {"enabled": False}})
            self.assertEqual(saved.save_response({"values": {"enabled": False}})["code"], "not_admin")
            self.assertFalse(path.exists(), "未授权请求绝不允许写盘")
    def test_host_admin_identity_unavailable_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(Path(tmp) / "c.json", host_admins=()).snapshot_response()
            self.assertEqual(response["code"], "admin_identity_unavailable")
    def test_extra_ids_only_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            response = _service(Path(tmp) / "c.json", username=STUB_EXTRA,
                                extra_ids=STUB_EXTRA).snapshot_response()
            self.assertEqual(response["status"], "ok")
            # 扩展名单为空时不影响宿主管理员
            response = _service(Path(tmp) / "c2.json", username=STUB_OWNER,
                                extra_ids="").snapshot_response()
            self.assertEqual(response["status"], "ok")
    def test_routes_are_frozen(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = _service(Path(tmp) / "c.json")
            specs = service.web_api_specs()
            self.assertEqual(
                [(route, methods) for route, _handler, methods, _desc in specs],
                [
                    ("/astrbot_plugin_pc_companion/panel/config", ["GET"]),
                    ("/astrbot_plugin_pc_companion/panel/config/save", ["POST"]),
                ],
            )
class SaveTest(unittest.TestCase):
    """③ 保存后回读一致；保留未改键；敏感项不回显；运行期热读。"""
    def test_save_writes_and_reads_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pc_config.json"
            old = {
                "enabled": True,
                "overlay": {"enabled": True, "session": True, "opacity": 0.7, "theme": "deepseek"},
                "remote": {"gateway_port": 8765, "api_key": ""},
                "legacy_extra": {"keep": 1},
            }
            path.write_text(json.dumps(old), encoding="utf-8")
            config = _FakeConfig(old)
            cfg_module = _FakeCfgModule()
            service = _service(path, config=config, cfg_module=cfg_module)
            response = service.save_response({
                "values": {
                    "overlay.opacity": 0.55,
                    "remote.gateway_port": 9000,
                    "safety.allow_group": True,
                }
            })
            self.assertEqual(response["status"], "ok", response)
            data = response["data"]
            self.assertEqual(data["saved"], 3)
            self.assertTrue(data["backup"].endswith(".bak"))
            on_disk = _written_json(path)
            self.assertEqual(on_disk["overlay"]["opacity"], 0.55)
            self.assertEqual(on_disk["remote"]["gateway_port"], 9000)
            self.assertIs(on_disk["safety"]["allow_group"], True)
            self.assertEqual(on_disk["legacy_extra"], {"keep": 1}, "schema 外的既有键必须保留")
            # 运行期热读：cfg.load 收到新嵌套配置
            self.assertIsNotNone(cfg_module.loaded)
            self.assertEqual(cfg_module.loaded["overlay"]["opacity"], 0.55)
            # 回读 GET 一致
            flat = {}
            def walk(groups):
                for group in groups:
                    for field in group["fields"]:
                        flat[field["key"]] = field
                    walk(group["subgroups"])
            walk(service.snapshot_response()["data"]["groups"])
            self.assertEqual(flat["overlay.opacity"]["value"], 0.55)
            self.assertEqual(flat["remote.gateway_port"]["value"], 9000)
            self.assertIs(flat["safety.allow_group"]["value"], True)
    def test_secret_empty_keeps_value_and_masks_after_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pc_config.json"
            old = {"remote": {"api_key": "sk-old"}, "memory": {"api_key": ""}}
            path.write_text(json.dumps(old), encoding="utf-8")
            service = _service(path, config=_FakeConfig(old))
            # 留空 = 不修改
            response = service.save_response({"values": {"remote.api_key": "", "memory.api_key": ""}})
            self.assertEqual(response["status"], "ok")
            self.assertEqual(_written_json(path)["remote"]["api_key"], "sk-old")
            # 有新值才写
            service.save_response({"values": {"remote.api_key": "sk-new"}})
            self.assertEqual(_written_json(path)["remote"]["api_key"], "sk-new")
            self.assertNotEqual(json.loads(json.dumps(service.snapshot_response())), {})
    def test_unknown_keys_preserved_from_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pc_config.json"
            path.write_text(json.dumps({"enabled": True, "future_key": "x"}), encoding="utf-8")
            service = _service(path, config=_FakeConfig({"enabled": True}))
            response = service.save_response({"values": {"safety.max_reply_chars": 1500}})
            self.assertEqual(response["status"], "ok")
            on_disk = _written_json(path)
            self.assertEqual(on_disk["future_key"], "x")
            self.assertEqual(on_disk["safety"]["max_reply_chars"], 1500)
    def test_async_body_getter(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pc_config.json"
            request = _FakeRequest(STUB_OWNER)
            async def body():
                return {"values": {"overlay.opacity": 0.4}}
            service = pca.ConfigService(
                version="0.1.0",
                config=_FakeConfig(),
                config_path=str(path),
                schema_path=str(SCHEMA_PATH),
                request_getter=lambda: request,
                host_admins_getter=lambda: [STUB_OWNER],
                body_getter=body,
                cfg_module=_FakeCfgModule(),
            )
            response = asyncio.run(service.save_response_async())
            self.assertEqual(response["status"], "ok", response)
            self.assertEqual(_written_json(path)["overlay"]["opacity"], 0.4)
class ValidationTest(unittest.TestCase):
    """④ 非法值被拒，且整次保存不落盘（全有或全无）。"""
    def _assert_rejected(self, values, code="invalid_values"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pc_config.json"
            path.write_text(json.dumps({"overlay": {"opacity": 0.7}}), encoding="utf-8")
            before = path.read_bytes()
            service = _service(path, config=_FakeConfig({"overlay": {"opacity": 0.7}}))
            response = service.save_response({"values": values})
            self.assertEqual(response["status"], "error", response)
            self.assertEqual(response["code"], code)
            self.assertEqual(path.read_bytes(), before, "非法保存不得改动原文件")
            self.assertFalse((Path(str(path) + ".bak")).exists(), "非法保存不得产生备份")
            return response
    def test_int_out_of_range(self):
        self._assert_rejected({"remote.link_ttl_minutes": 999})
    def test_int_wrong_type(self):
        self._assert_rejected({"remote.link_ttl_minutes": "abc"})
    def test_float_out_of_range(self):
        self._assert_rejected({"overlay.opacity": 2.0})
    def test_bool_wrong_type(self):
        self._assert_rejected({"safety.allow_group": "true"})
    def test_option_not_allowed(self):
        self._assert_rejected({"overlay.theme": "rainbow"})
    def test_unknown_key_rejected(self):
        self._assert_rejected({"not.a.key": 1})
    def test_partial_invalid_cancels_whole_save(self):
        response = self._assert_rejected({
            "overlay.opacity": 0.5,          # 合法
            "screen.screenshot_quality": 0,   # 越界
        })
        errors = response["data"]["errors"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["key"], "screen.screenshot_quality")
    def test_bad_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = _service(Path(tmp) / "c.json")
            self.assertEqual(service.save_response(None)["code"], "bad_payload")
            self.assertEqual(service.save_response({"nope": 1})["code"], "bad_payload")
    def test_config_path_unavailable_is_rejected(self):
        service = pca.ConfigService(
            version="0.1.0",
            config=_FakeConfig(),
            config_path="",
            schema_path=str(SCHEMA_PATH),
            request_getter=lambda: _FakeRequest(STUB_OWNER),
            host_admins_getter=lambda: [STUB_OWNER],
            cfg_module=_FakeCfgModule(),
        )
        response = service.save_response({"values": {"enabled": False}})
        self.assertEqual(response["code"], "config_path_unavailable")
class AtomicWriteTest(unittest.TestCase):
    """⑤ 原子写/备份/失败清理。"""
    def test_backup_holds_previous_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pc_config.json"
            old_text = json.dumps({"overlay": {"opacity": 0.7}}, ensure_ascii=False)
            path.write_text(old_text, encoding="utf-8")
            service = _service(path, config=_FakeConfig({"overlay": {"opacity": 0.7}}))
            response = service.save_response({"values": {"overlay.opacity": 0.5}})
            self.assertEqual(response["status"], "ok", response)
            backup = Path(response["data"]["backup"])
            self.assertTrue(backup.is_file())
            self.assertEqual(json.loads(backup.read_text(encoding="utf-8")),
                             {"overlay": {"opacity": 0.7}})
            leftovers = list(Path(tmp).glob(".cfg-*.tmp"))
            self.assertEqual(leftovers, [], "成功写盘后不得残留临时文件")
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o600, "配置文件含密钥，权限必须是 0600")
    def test_failed_replace_keeps_original_and_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pc_config.json"
            old = json.dumps({"overlay": {"opacity": 0.7}})
            path.write_text(old, encoding="utf-8")
            service = _service(path, config=_FakeConfig({"overlay": {"opacity": 0.7}}))
            with mock.patch.object(pca.os, "replace", side_effect=OSError("disk full")):
                response = service.save_response({"values": {"overlay.opacity": 0.5}})
            self.assertEqual(response["status"], "error")
            self.assertEqual(response["code"], "internal_error")
            self.assertIn("日志", response["message"])
            self.assertEqual(path.read_text(encoding="utf-8"), old)
            self.assertEqual(list(Path(tmp).glob(".cfg-*.tmp")), [])
    def test_atomic_write_json_no_previous_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "new.json"
            backup = pca.atomic_write_json(path, {"a": 1})
            self.assertEqual(backup, "")
            self.assertEqual(_written_json(path), {"a": 1})
if __name__ == "__main__":
    unittest.main(verbosity=2)
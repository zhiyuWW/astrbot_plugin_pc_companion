"""CUA 独立模型解析自检：model_route.resolve_model 的三种输入形态与「空=宿主默认」。

运行：cd astrbot_plugin_pc_companion && python3 -m unittest tests.test_model_route -v
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from pc_plugin import cfg, model_route

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "_conf_schema.json"


def _schema_leaves(node):
    out = []
    for key, value in node.items():
        if isinstance(value, dict) and value.get("type") == "object":
            out.extend(_schema_leaves(value.get("items") or {}))
        else:
            out.append(key)
    return out


class ModelRouteDefaultTest(unittest.TestCase):
    def setUp(self):
        cfg.reset()

    def tearDown(self):
        cfg.reset()

    def test_empty_config_means_host_default(self):
        route = model_route.resolve_model()
        self.assertEqual(route["provider_id"], "")
        self.assertEqual(route["model_name"], "")
        self.assertIsNone(route["temperature"])
        self.assertTrue(route["uses_host_default"])
        self.assertEqual(route["explicit"], [])

    def test_cfg_defaults_are_empty_and_vendor_free(self):
        for key in (model_route.KEY_PROVIDER_ID, model_route.KEY_MODEL_NAME,
                    model_route.KEY_TEMPERATURE):
            self.assertEqual(cfg.DEFAULTS[key], "", key)
        route = model_route.resolve_model()
        blob = json.dumps(route, ensure_ascii=False).lower()
        for vendor in ("openai", "deepseek", "claude", "gemini", "qwen", "moonshot"):
            self.assertNotIn(vendor, blob)

    def test_describe_is_host_default(self):
        self.assertEqual(model_route.describe(), "model=host-default")


class ModelRouteResolveTest(unittest.TestCase):
    def setUp(self):
        cfg.reset()

    def tearDown(self):
        cfg.reset()

    def test_explicit_values_from_process_singleton(self):
        cfg.set(model_route.KEY_PROVIDER_ID, " deepseek ")
        cfg.set(model_route.KEY_MODEL_NAME, "deepseek-chat")
        cfg.set(model_route.KEY_TEMPERATURE, "0.3")
        route = model_route.resolve_model()
        self.assertEqual(route["provider_id"], "deepseek")
        self.assertEqual(route["model_name"], "deepseek-chat")
        self.assertAlmostEqual(route["temperature"], 0.3)
        self.assertFalse(route["uses_host_default"])
        self.assertEqual(route["explicit"], [
            model_route.KEY_PROVIDER_ID, model_route.KEY_MODEL_NAME,
            model_route.KEY_TEMPERATURE])
        self.assertIn("deepseek-chat", model_route.describe())

    def test_nested_and_dotted_mappings(self):
        nested = {"model": {"provider_id": "p1", "model_name": "m1", "temperature": 1}}
        dotted = {"model.provider_id": "p2", "model.model_name": "m2", "model.temperature": "1.5"}
        r1 = model_route.resolve_model(nested)
        r2 = model_route.resolve_model(dotted)
        self.assertEqual((r1["provider_id"], r1["model_name"], r1["temperature"]), ("p1", "m1", 1.0))
        self.assertEqual((r2["provider_id"], r2["model_name"], r2["temperature"]), ("p2", "m2", 1.5))

    def test_temperature_is_coerced_and_clamped(self):
        cases = [("", None), ("   ", None), ("bad", None), (True, None),
                 ("-1", 0.0), ("9", 2.0), (0, 0.0), ("1.25", 1.25)]
        for raw, expected in cases:
            cfg.reset()
            cfg.set(model_route.KEY_TEMPERATURE, raw)
            self.assertEqual(model_route.resolve_model()["temperature"], expected, repr(raw))

    def test_blank_strings_do_not_count_as_configured(self):
        cfg.set(model_route.KEY_PROVIDER_ID, "   ")
        cfg.set(model_route.KEY_MODEL_NAME, "")
        route = model_route.resolve_model()
        self.assertTrue(route["uses_host_default"])

    def test_partial_config_is_explicit(self):
        cfg.set(model_route.KEY_MODEL_NAME, "only-name")
        route = model_route.resolve_model()
        self.assertFalse(route["uses_host_default"])
        self.assertEqual(route["explicit"], [model_route.KEY_MODEL_NAME])


class ModelRouteSchemaTest(unittest.TestCase):
    """model.* 三键必须在 _conf_schema.json 与 cfg.DEFAULTS 两边同步存在。"""

    def test_schema_has_model_group_matching_defaults(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        items = schema["model"]["items"]
        self.assertEqual(set(items), {"provider_id", "model_name", "temperature"})
        for leaf in ("provider_id", "model_name", "temperature"):
            self.assertIn("model." + leaf, cfg.DEFAULTS)
            self.assertEqual(items[leaf]["default"], cfg.DEFAULTS["model." + leaf])
        leaves = _schema_leaves({"model": schema["model"], "memory": schema["memory"]})
        self.assertEqual(sorted(leaves), sorted([
            "provider_id", "model_name", "temperature",
            "enabled", "base_url", "api_key", "timeout_seconds",
            "detail_level", "max_items"]))


if __name__ == "__main__":
    unittest.main()

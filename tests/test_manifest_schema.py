"""回归：manifest 里的每个工具参数 schema 必须是陪伴契约认的闭合子集。

踩过的坑（真机证据）：源工具体系自带 default/minimum/maximum 键，被原样写进 manifest，
于是 companion 的声明阶段抛 ValueError（external_tools.py:82-107 的 _check_schema），
被 discovery.py:100-112 的兜底 except 记成 native_declaration_invalid ——
12 个工具一个都进不了她私聊的模型工具表，日志里只有一行标签、看不到真因。
本测试在离线侧复刻同一套规则，任何新增工具/改 schema 都不能再破坏它。
"""

from __future__ import annotations

import json
import unittest

from port import PLUGIN_ID, PcCompanionPort

ALLOWED_KEYS = {"type", "description", "title", "enum", "properties", "required",
                "additionalProperties", "items"}
ALLOWED_TYPES = {"string", "integer", "number", "boolean", "null", "object", "array"}


def _violations(schema, path="", depth=0):
    """复刻 companion_v2/conversation/external_tools.py:82-107 的判据。"""
    problems = []
    if depth > 8:
        return [path + ": nesting exceeds 8"]
    if not isinstance(schema, dict):
        return [path + ": schema must be a JSON object"]
    extra = set(schema) - ALLOWED_KEYS
    if extra:
        problems.append(path + ": unsupported keys " + ",".join(sorted(extra)))
    if schema.get("type") not in ALLOWED_TYPES:
        problems.append(path + ": unsupported type " + repr(schema.get("type")))
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        problems.append(path + ": enum must be nonempty list")
    kind = schema.get("type")
    if kind == "object":
        props = schema.get("properties")
        required = schema.get("required")
        if not isinstance(props, dict):
            problems.append(path + ": object requires properties dict")
            return problems
        if schema.get("additionalProperties") is not False:
            problems.append(path + ": object requires additionalProperties=false")
        if not isinstance(required, list) or any(not isinstance(k, str) for k in required):
            problems.append(path + ": object requires string required list")
            return problems
        if len(set(required)) != len(required):
            problems.append(path + ": duplicate required names")
        missing = [k for k in required if k not in props]
        if missing:
            problems.append(path + ": required not in properties " + ",".join(missing))
        for name, child in props.items():
            problems.extend(_violations(child, path + "." + str(name), depth + 1))
    elif kind == "array":
        if "items" not in schema:
            problems.append(path + ": array requires items")
        else:
            problems.extend(_violations(schema["items"], path + "[]", depth + 1))
    return problems


class ManifestSchemaTest(unittest.TestCase):
    def setUp(self):
        self.manifest = PcCompanionPort(version="0.1.0", context=None).manifest()

    def test_every_tool_schema_is_inside_the_closed_subset(self):
        tools = self.manifest["tools"]
        self.assertTrue(tools, "manifest must declare at least one tool")
        for tool in tools:
            with self.subTest(action=tool["action"]):
                self.assertEqual(_violations(tool["parameters"], tool["action"]), [])

    def test_no_source_side_schema_keywords_survive(self):
        """default/minimum/maximum 等源侧关键字不得出现在任何参数 schema 里。"""
        blob = json.dumps([tool["parameters"] for tool in self.manifest["tools"]])
        for word in ('"default"', '"minimum"', '"maximum"', '"exclusiveMinimum"',
                     '"minLength"', '"maxLength"', '"pattern"', '"format"'):
            self.assertNotIn(word, blob)

    def test_tool_parameters_are_object_roots(self):
        for tool in self.manifest["tools"]:
            with self.subTest(action=tool["action"]):
                self.assertEqual(tool["parameters"]["type"], "object")

    def test_manifest_identity_matches_loaded_star_convention(self):
        """package_version 必须能被 str(star.version) 原样比对（空版本会让整份 manifest 被拒）。"""
        package = self.manifest["package"]
        self.assertEqual(self.manifest["plugin_id"], PLUGIN_ID)
        self.assertEqual(package["package_id"], PLUGIN_ID)
        self.assertTrue(package["package_version"])
        self.assertEqual(package["package_version"], str(package["package_version"]).strip())


if __name__ == "__main__":
    unittest.main()

"""回归：native manifest 工具清单的「布局 + 体积」双冻结（瘦身后防回涨）。

背景：manifest 每个版本都会被陪伴侧当作 KV 前缀的一部分，13 个工具的描述与参数 schema
的每个字节都要长期占用模型的工具表。2026-12 做了一轮只压缩文案的瘦身：
tools 的 canonical 紧凑 JSON 从 6506 B 降到 5695 B（约 -12.5%），工具数、action 名、
参数名、capability/side_effect/timeout_seconds 等契约字段一个都没动。

本测试把三件事钉死，任何未来的改动都必须显式面对：
- 工具数仍是 13、action 名逐字一致（改名会破坏 AstrBot 持久化的 inactivated_llm_tools 语义）；
- canonical 紧凑 JSON 的 tools 字节数 <= 5895（实测上限，防止描述/schema 悄悄回涨）；
- 每个工具的描述非空；每个工具的参数名集合与瘦身前逐字相同（瘦身只压缩文案，绝不删参数）。
"""

from __future__ import annotations

import json
import unittest

from port import TOOL_SPECS, PcCompanionPort

#: 13 个 action 名（AstrBot 持久化的历史名，禁止改名/合并/拆分）。
EXPECTED_ACTIONS = frozenset({
    "pc_plan_run", "pc_batch", "pc_agent", "pc_dsh_link", "pc_screen",
    "pc_screen_send", "pc_click", "pc_type", "pc_key", "pc_flow",
    "pc_dsh_task", "pc_doctor", "pc_overlay_end",
})

#: 每个工具的参数名（瘦身前的原样快照；只允许改文案，不允许增删/改名/改类型）。
EXPECTED_PARAM_NAMES = {
    "pc_plan_run": frozenset({"steps", "app", "max_steps", "snapshot"}),
    "pc_batch": frozenset({"steps", "max_steps", "stop_on_error"}),
    "pc_agent": frozenset({"action", "task"}),
    "pc_dsh_link": frozenset(),
    "pc_screen": frozenset({
        "action", "app", "interactive_only", "since", "full",
        "root", "depth", "timeout", "region", "max_width", "window", "scale",
    }),
    "pc_screen_send": frozenset({"region", "note"}),
    "pc_click": frozenset({
        "x", "y", "button", "clicks", "assume_pixel_coords", "ref", "mood", "snapshot",
    }),
    "pc_type": frozenset({"text", "ref", "snapshot"}),
    "pc_key": frozenset({"keys", "snapshot"}),
    "pc_flow": frozenset({
        "action", "app", "note", "flow", "key", "vars", "dry_run", "budget_ms",
    }),
    "pc_dsh_task": frozenset({"task", "network", "timeout_sec"}),
    "pc_doctor": frozenset({"kind"}),
    "pc_overlay_end": frozenset(),
}

#: canonical 紧凑 JSON 的 tools 字节上限。瘦身实测 4890 B（基线 6506 B）；
#: 留 10 B 余量只用于无歧义的文案微调，任何结构性回涨都必须先改这里并说明代价。
#: 2026-12-10 键盘可发现性修复（用户反馈「她好像不会用快捷键」）是显式回涨：
#: pc_key 描述从「按组合键,如cmd+shift+v/enter/esc」(37 B) 扩到列出修饰键+全部可按键名+
#: 「能用快捷键就别点菜单」(195 B)，pc_click 描述追加「有快捷键时优先pc_key」(69→107 B)，
#: 实测 5698→5884 B（+186 B，约 +50 token/轮，换来模型能自己想到用 pc_key 而不是点坐标）。
#: 新上限只留 11 B 余量，继续拦住无声的文案回涨。
MAX_TOOLS_BYTES = 5895


def _canonical(obj) -> str:
    """与陪伴侧 KV 前缀同口径的规范序列化（键序稳定、无多余空白、中文不转义）。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _manifest():
    # plan_run_enabled=True => pc_plan_run 也挂载，得到 13 个工具的全量清单。
    return PcCompanionPort(version="0.1.0", plugin=None,
                           plan_run_enabled=lambda: True).manifest()


class ToolSpecSizeTest(unittest.TestCase):
    def setUp(self):
        self.manifest = _manifest()

    def test_tool_count_is_thirteen(self):
        self.assertEqual(len(TOOL_SPECS), 13)
        self.assertEqual(len(self.manifest["tools"]), 13)

    def test_action_names_are_frozen(self):
        names = [tool["action"] for tool in self.manifest["tools"]]
        self.assertEqual(len(names), len(set(names)), "action 名必须互不重复")
        self.assertEqual(set(names), EXPECTED_ACTIONS)
        self.assertEqual(set(TOOL_SPECS), EXPECTED_ACTIONS)

    def test_tools_json_stays_within_byte_budget(self):
        size = len(_canonical(self.manifest["tools"]).encode("utf-8"))
        self.assertLessEqual(
            size, MAX_TOOLS_BYTES,
            "tools 清单回涨到 %d B（上限 %d B）：描述或 schema 又变长了，"
            "请压缩文案而不是放宽预算" % (size, MAX_TOOLS_BYTES))

    def test_every_tool_has_nonempty_description(self):
        for action in sorted(TOOL_SPECS):
            with self.subTest(action=action):
                description = TOOL_SPECS[action].description
                self.assertIsInstance(description, str)
                self.assertGreater(len(description.strip()), 0)
        for tool in self.manifest["tools"]:
            with self.subTest(action=tool["action"]):
                self.assertGreater(len(str(tool.get("description") or "").strip()), 0)

    def test_parameter_names_are_frozen(self):
        for action in sorted(EXPECTED_PARAM_NAMES):
            with self.subTest(action=action):
                spec = TOOL_SPECS[action]
                self.assertEqual(set((spec.parameters.get("properties") or {})),
                                 set(EXPECTED_PARAM_NAMES[action]))
        # manifest 侧（过了 _sanitize_schema 之后）也必须一致，防止序列化时被误删。
        for tool in self.manifest["tools"]:
            with self.subTest(action=tool["action"]):
                self.assertEqual(
                    set(tool["parameters"].get("properties") or {}),
                    set(EXPECTED_PARAM_NAMES[tool["action"]]))

    def test_manifest_is_stable_for_same_version(self):
        """同版本两次 manifest 必须逐字节一致（不得混入时间戳/随机值，否则 KV 前缀失效）。"""
        self.assertEqual(_canonical(_manifest()["tools"]),
                         _canonical(self.manifest["tools"]))


if __name__ == "__main__":
    unittest.main()

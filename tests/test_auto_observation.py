"""A2 + A6：动作回执自带新鲜观测差集 / 观察通道动态降级（离线单测）。

全部确定性断言，不碰真屏幕、不跑外部进程：
- A2：pc_click/pc_type/pc_key 回执里的 observation 字段由「已取到的动作后 AX 树」与
  动作前快照做差集得到；用 `_post_action_observation` 直接断言，
  并断言默认关（fast_mode 关）时绝不新增 AX 快照。
- A6：`fastloop.degrade_plan` 的判据表（AX 优先、无变化只回 diff、只有显式 look 才截图）。
- 预算沿用 fastloop.OBS_LIMIT=4000 与超预算 4800 字符回执硬顶。
"""
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from pc_plugin import fastloop, pc_main  # noqa: E402


def _el(ref, name, role="button", actions=("AXPress",)):
    return {"ref": ref, "role": role, "name": name, "actions": list(actions),
            "states": []}


class A2DiffBriefTest(unittest.TestCase):
    """A2 基础：diff 摘要同源（复用 fastloop 三行 diff），且受 OBS_LIMIT 约束。"""

    def test_unchanged_returns_changed_false_only(self):
        els = [_el("@s1:e1", "OK"), _el("@s1:e2", "Cancel")]
        out = fastloop.diff_brief(els, list(els), {"snapshot": "s1", "app": "A"})
        self.assertFalse(out["changed"])
        self.assertFalse(out["truncated"])
        self.assertIn("changed=false", out["text"])
        self.assertEqual(out["diff_lines"], 0)
        self.assertTrue(out["complete"])

    def test_changed_reports_added_and_changed(self):
        old = [_el("@s1:e1", "OK")]
        new = [_el("@s1:e1", "OK"), _el("@s2:e2", "Save")]
        out = fastloop.diff_brief(old, new, {"snapshot": "s2", "app": "A"})
        self.assertTrue(out["changed"])
        self.assertIn("changed=true", out["text"])
        self.assertIn("@s2:e2", out["text"])
        self.assertLessEqual(len(out["text"]), fastloop.OBS_LIMIT)

    def test_truncation_flagged_and_bounded(self):
        old = [_el("@s1:e1", "seed")]
        new = [_el("@s2:e%d" % i, "按钮%d" % i) for i in range(300)]
        out = fastloop.diff_brief(old, new, {"snapshot": "s2", "app": "A"})
        self.assertTrue(out["changed"])
        self.assertTrue(out["truncated"])
        self.assertLessEqual(len(out["text"]), fastloop.OBS_LIMIT)

    def test_complete_flag_passthrough(self):
        out = fastloop.diff_brief([], [_el("@s1:e1", "x")], {}, complete=False)
        self.assertFalse(out["complete"])


class A2PostActionObservationTest(unittest.TestCase):
    """A2 回执字段：auto/source/channel/since/complete/truncated/added/removed。"""

    def test_changed_tree_diff_matches_ax_diff(self):
        before = [_el("@s1:e1", "OK"), _el("@s1:e2", "Cancel")]
        after = [_el("@s2:e1", "OK"), _el("@s2:e3", "Save"), _el("@s2:e4", "Dialog")]
        obs = pc_main._post_action_observation(None, "App", before, after, "s2",
                                               source="pc_click", complete=True)
        self.assertTrue(obs["auto"])
        self.assertEqual(obs["source"], "pc_click")
        self.assertEqual(obs["channel"], "diff")
        self.assertEqual(obs["degrade_reason"], "changed")
        self.assertEqual(obs["snapshot"], "s2")
        self.assertEqual(len(obs["since"]), 16)
        self.assertTrue(obs["complete"])
        self.assertFalse(obs["truncated"])
        self.assertTrue(obs["changed"])
        exp_added, exp_removed = pc_main._ax_diff(before, after)
        self.assertEqual(obs["added_count"], len(exp_added))
        self.assertEqual(obs["removed_count"], len(exp_removed))
        self.assertEqual({a["name"] for a in obs["added"]}, {"Save", "Dialog"})
        self.assertEqual([r["name"] for r in obs["removed"]], ["Cancel"])
        self.assertIn("changed=true", obs["text"])
        self.assertLessEqual(len(json.dumps(obs, ensure_ascii=False)), 4800)

    def test_unchanged_tree_only_diff_no_full_tree(self):
        els = [_el("@s1:e1", "OK"), _el("@s1:e2", "Cancel")]
        obs = pc_main._post_action_observation(None, "App", els,
                                               [dict(e) for e in els], "s1")
        self.assertFalse(obs["changed"])
        self.assertEqual(obs["degrade_reason"], "unchanged")
        self.assertEqual(obs["added_count"], 0)
        self.assertEqual(obs["removed_count"], 0)
        self.assertIn("changed=false", obs["text"])
        self.assertNotIn("| [", obs["text"])  # 不回全树
        self.assertTrue(obs["complete"])

    def test_no_baseline_gives_since_only(self):
        after = [_el("@s2:e1", "OK")]
        obs = pc_main._post_action_observation(None, "App", None, after, "s2")
        self.assertIsNone(obs["changed"])
        self.assertEqual(obs["degrade_reason"], "no_baseline")
        self.assertEqual(obs["text"], "")
        self.assertEqual(obs["added_count"], None)
        self.assertEqual(len(obs["since"]), 16)
        self.assertIn("since=", obs["msg"])

    def test_no_after_tree_returns_none_never_fake_empty(self):
        self.assertIsNone(pc_main._post_action_observation(None, "App", [], None, "s1"))
        self.assertIsNone(pc_main._post_action_observation(None, "App", [], [], "s1"))
        self.assertIsNone(pc_main._post_action_observation(None, "App", [], [1, "x"], "s1"))

    def test_big_change_receipt_stays_bounded(self):
        before = [_el("@s1:e1", "seed")]
        after = [_el("@s2:e%d" % i, "控件%d" % i) for i in range(300)]
        obs = pc_main._post_action_observation(None, "App", before, after, "s2")
        blob = json.dumps(obs, ensure_ascii=False)
        self.assertLessEqual(len(blob), 4800)
        self.assertLessEqual(len(obs["added"]), 10)
        self.assertTrue(obs["truncated"])

    def test_automatic_observation_never_uses_screenshot_channel(self):
        ax_ok = {"ok": True, "count": 3}
        for changed in (True, False, None):
            plan = fastloop.degrade_plan(ax_ok, since_hit=True, changed=changed)
            self.assertNotEqual(plan["channel"], "shot")
        obs = pc_main._post_action_observation(None, "App", [_el("@s1:e1", "a")],
                                               [_el("@s2:e2", "b")], "s2")
        self.assertIn(obs["channel"], ("ax", "diff"))


class A6DegradePlanTest(unittest.TestCase):
    """A6 判据表：AX 优先；有 since 基线只回 diff；只有显式 look/画布才截图。"""

    def test_ax_available_uses_ax_full(self):
        plan = fastloop.degrade_plan({"ok": True, "count": 5, "complete": True})
        self.assertEqual(plan["channel"], "ax")
        self.assertEqual(plan["reason"], "first_observation")
        self.assertTrue(plan["send_full"])
        self.assertTrue(plan["ax_ok"])

    def test_since_unchanged_is_diff_only(self):
        plan = fastloop.degrade_plan({"ok": True, "count": 5}, since_hit=True, changed=False)
        self.assertEqual((plan["channel"], plan["reason"]), ("diff", "unchanged"))
        self.assertFalse(plan["send_full"])

    def test_since_changed_is_diff_only(self):
        plan = fastloop.degrade_plan({"ok": True, "count": 5}, since_hit=True, changed=True)
        self.assertEqual((plan["channel"], plan["reason"]), ("diff", "changed"))
        self.assertFalse(plan["send_full"])

    def test_ax_empty_degrades_to_shot(self):
        plan = fastloop.degrade_plan({"ok": True, "count": 0})
        self.assertEqual((plan["channel"], plan["reason"]), ("shot", "ax_empty"))

    def test_ax_unavailable_degrades_to_shot(self):
        plan = fastloop.degrade_plan({"ok": False, "count": 0})
        self.assertEqual((plan["channel"], plan["reason"]), ("shot", "ax_unavailable"))

    def test_explicit_look_and_canvas_are_the_only_shot_exits(self):
        ax = {"ok": True, "count": 5}
        self.assertEqual(fastloop.degrade_plan(ax, explicit_look=True)["reason"],
                         "explicit_look")
        self.assertEqual(fastloop.degrade_plan(ax, canvas_app=True)["reason"], "canvas_app")
        self.assertEqual(fastloop.degrade_plan(ax)["channel"], "ax")

    def test_complete_flag_propagates(self):
        plan = fastloop.degrade_plan({"ok": True, "count": 2, "complete": False})
        self.assertFalse(plan["complete"])
        self.assertEqual(plan["channel"], "ax")

    def test_channels_and_reasons_are_closed_sets(self):
        self.assertEqual(set(fastloop.OBS_CHANNELS), {"ax", "shot", "diff"})
        all_plans = [
            fastloop.degrade_plan({"ok": True, "count": 3}),
            fastloop.degrade_plan({"ok": True, "count": 3}, since_hit=True, changed=False),
            fastloop.degrade_plan({"ok": True, "count": 3}, since_hit=True, changed=True),
            fastloop.degrade_plan({"ok": True, "count": 0}),
            fastloop.degrade_plan({"ok": False, "count": 0}),
            fastloop.degrade_plan({"ok": True, "count": 3}, explicit_look=True),
            fastloop.degrade_plan({"ok": True, "count": 3}, canvas_app=True),
        ]
        for plan in all_plans:
            self.assertIn(plan["channel"], fastloop.OBS_CHANNELS)
            self.assertIn(plan["reason"], fastloop.DEGRADE_REASONS)

    def test_ax_empty_payload_marks_shot_channel(self):
        payload = pc_main._ax_empty_payload("FakeApp", [], None)
        self.assertEqual(payload["code"], "AX_EMPTY")
        self.assertEqual(payload["channel"], "shot")
        self.assertEqual(payload["degrade_reason"], "ax_empty")


if __name__ == "__main__":
    unittest.main()

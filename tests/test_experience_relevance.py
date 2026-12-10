# -*- coding: utf-8 -*-
"""经验相关性标记（on_task / off_target）：判定规则、meta 往返、legacy 默认、召回过滤、
提示层一行反例、schema↔cfg↔迁移键集一致。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pc_plugin import capability_hint, cfg, flow_kb, panel_config_api as pca
from pc_plugin.ops_store import OpsStore

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))


KEY = "pc_flow:微信"
STEP = "进入微信"


def _flow(**extra):
    flow = {"key": KEY, "title": "微信", "rev": 2, "ok": 1, "fail": 0,
            "trigger": "打开微信", "steps": [], "bans": [], "states": [],
            "notes": [], "evidence": [], "meta": None}
    flow.update(extra)
    return flow


class JudgeTest(unittest.TestCase):
    def test_success_is_on_task(self):
        rel, reason = flow_kb.judge_relevance(2, 0)
        self.assertEqual(rel, flow_kb.RELEVANCE_ON)
        self.assertIn("成功", reason)
        self.assertLessEqual(len(reason), flow_kb.RELEVANCE_MAX)

    def test_success_path_is_on_task_even_with_failures(self):
        rel, _ = flow_kb.judge_relevance(0, 3, success_path=True)
        self.assertEqual(rel, flow_kb.RELEVANCE_ON)

    def test_only_failures_is_off_target(self):
        rel, reason = flow_kb.judge_relevance(0, 3)
        self.assertEqual(rel, flow_kb.RELEVANCE_OFF)
        self.assertIn("失败", reason)
        self.assertLessEqual(len(reason), flow_kb.RELEVANCE_MAX)

    def test_no_evidence_defaults_on_task(self):
        self.assertEqual(flow_kb.judge_relevance(0, 0)[0], flow_kb.RELEVANCE_ON)


class MetaRoundtripTest(unittest.TestCase):
    def _card(self):
        return _flow(steps=[{"label": STEP, "ok": 1, "fail": 0},
                             {"label": "点错的地方", "ok": 0, "fail": 2}],
                     meta={"v": 1, "goal": "微信"})

    def test_render_parse_keeps_markers(self):
        body = flow_kb.render_body(self._card())
        self.assertIn("on_task", body)
        self.assertIn("off_target", body)
        flow = flow_kb.parse_body(body)
        self.assertEqual(flow["relevance"], flow_kb.RELEVANCE_ON)
        steps = {step["label"]: step for step in flow["steps"]}
        self.assertEqual(steps[STEP]["relevance"], flow_kb.RELEVANCE_ON)
        self.assertEqual(steps["点错的地方"]["relevance"], flow_kb.RELEVANCE_OFF)
        self.assertLessEqual(len(steps["点错的地方"]["relevance_reason"]), 40)

    def test_sanitize_keeps_markers(self):
        flow = flow_kb._from_row({"key": KEY, "card_id": 1,
                                 "body": flow_kb.render_body(self._card())})
        steps = {step["label"]: step for step in flow["steps"]}
        self.assertEqual(steps["点错的地方"]["relevance"], flow_kb.RELEVANCE_OFF)

    def test_legacy_body_without_fields_defaults_on_task(self):
        body = "流程经验·微信（rev1，成功1/失败0，更新 x）\n步骤1 进入微信（成功1）"
        flow = flow_kb.parse_body(body)
        self.assertEqual(flow["relevance"], flow_kb.RELEVANCE_ON)
        self.assertEqual(flow["steps"][0]["relevance"], flow_kb.RELEVANCE_ON)

    def test_legacy_meta_without_relevance_defaults_on_task(self):
        body = ("流程经验·微信（rev1，成功1/失败0，更新 x）\n步骤1 进入微信（成功1）\n"
                "## meta {\"v\":1,\"goal\":\"微信\"}")
        flow = flow_kb.parse_body(body)
        self.assertEqual(flow["relevance"], flow_kb.RELEVANCE_ON)

    def test_ban_label_is_not_double_marked(self):
        flow = _flow(ok=0, fail=2, bans=[{"label": "点错的地方", "fail": 2}],
                     steps=[{"label": "点错的地方", "ok": 0, "fail": 2}])
        flow_kb._apply_relevance(flow)
        self.assertNotIn("relevance", flow["steps"][0])


class RecallFilterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = OpsStore(Path(self.tmp.name) / "pc_ops.db")
        flow_kb.bind(index=self.store)
        self.addCleanup(flow_kb.bind, index=None)
        cfg.reset()
        self.addCleanup(cfg.reset)

    def _put(self, key, ok, fail):
        flow_kb._persist(_flow(key=key, title=flow_kb._title(key), ok=ok, fail=fail))

    def test_fts_cannot_restore_an_explicitly_negated_action(self):
        key = KEY + "/导出记录"
        self._put(key, 1, 0)
        self.assertNotIn(key, [h["key"] for h in flow_kb.recall("微信别导出记录", k=2)])
        self.assertEqual(flow_kb.match_flow("先别导出记录，之后再导出记录"), key)

    def test_ba_form_requires_same_application_object_and_action(self):
        for action in ("导出记录", "打开文件"):
            self._put(KEY + "/" + action, 1, 0)
        self.assertEqual(flow_kb.match_flow("把微信记录导出来"), KEY + "/导出记录")
        self.assertEqual(flow_kb.match_flow("请把微信文件打开"), KEY + "/打开文件")
        for text in ("把浏览器记录导出来", "把微信文件导出来", "别把微信记录导出来",
                     "把微信记录导出来吗", "把微信记录导出来再删除"):
            self.assertNotEqual(flow_kb.match_flow(text), KEY + "/导出记录")
        self.assertNotIn(KEY + "/导出记录", [h["key"] for h in flow_kb.recall("别把微信记录导出来", k=4)])

    def test_explicit_browser_never_inherits_wechat_steps(self):
        key = KEY + "/导出记录"
        self._put(key, 1, 0)
        self.assertEqual(flow_kb.match_flow("微信导出记录"), key)
        self.assertEqual(flow_kb.match_flow("在 Chrome 导出记录"), "")
        self.assertNotIn(key, [hit["key"] for hit in flow_kb.recall("在 Chrome 导出记录", k=4)])

    def test_recall_default_filters_off_target(self):
        self._put(KEY + "/失败路", 0, 3)
        got = flow_kb.recall("微信 失败路", k=2)
        keys = {item["key"] for item in got}
        self.assertNotIn(KEY + "/失败路", keys)
        self.assertTrue(all(item["relevance"] != flow_kb.RELEVANCE_OFF for item in got))

    def test_recall_explicit_include_returns_counterexample(self):
        self._put(KEY + "/失败路", 0, 3)
        got = flow_kb.recall("微信 失败路", k=1, include_off_target=True)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["relevance"], flow_kb.RELEVANCE_OFF)

    def test_match_flow_default_vs_include(self):
        self._put(KEY + "/失败路", 0, 3)
        self.assertEqual(flow_kb.match_flow("微信 失败路"), "")
        self.assertEqual(flow_kb.match_flow("微信 失败路", include_off_target=True),
                         KEY + "/失败路")

    def test_config_off_restores_old_behavior(self):
        cfg.set("experience.experience_filter_off_target", False)
        self._put(KEY + "/失败路", 0, 3)
        got = flow_kb.recall("微信 失败路", k=1)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["relevance"], flow_kb.RELEVANCE_OFF)


class HintCounterexampleTest(unittest.TestCase):
    def _card(self):
        return _flow(steps=[{"label": STEP, "ok": 1, "fail": 0,
                             "relevance": "on_task"},
                            {"label": "先点右上角加号", "ok": 0, "fail": 2,
                             "relevance": "off_target",
                             "relevance_reason": "失败2次，从未走通"}])

    def test_off_target_not_positive_and_one_counterexample_line(self):
        with mock.patch.object(capability_hint, "_best_path_line", lambda key: ""):
            text = capability_hint._flow_hint(self._card(), KEY)
        self.assertIn(STEP, text)
        self.assertEqual(text.count("先点右上角加号"), 1, "只允许出现在反例行里")
        lines = [line for line in text.splitlines() if "上次无效，不要重复" in line]
        self.assertEqual(len(lines), 1)
        self.assertLessEqual(len(lines[0]), 60)
        self.assertLessEqual(len(text), capability_hint.MAX_CHARS)

    def test_no_off_target_keeps_old_behavior(self):
        flow = self._card()
        flow["steps"] = flow["steps"][:1]
        with mock.patch.object(capability_hint, "_best_path_line", lambda key: ""):
            text = capability_hint._flow_hint(flow, KEY)
        self.assertNotIn("上次无效，不要重复", text)
        self.assertIn(STEP, text)


class ConfigKeySetTest(unittest.TestCase):
    NEW_KEY = "experience.experience_filter_off_target"

    def test_schema_leaves_equal_defaults(self):
        schema = pca.load_schema(REPO_ROOT / "_conf_schema.json")
        leaves = pca.schema_keys(schema)
        self.assertEqual(sorted(leaves), sorted(cfg.DEFAULTS))
        self.assertIn(self.NEW_KEY, cfg.DEFAULTS)
        self.assertIs(cfg.DEFAULTS[self.NEW_KEY], True)


if __name__ == "__main__":
    unittest.main()
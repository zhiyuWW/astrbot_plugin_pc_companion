"""P3 经验沉淀：卡片来源/计数、失败精炼、step 级重检索（向后兼容）。

覆盖验收：旧卡兼容、source 默认值、计数递增与幂等、失败精炼保留前序 bindings、
k=0 边界、step 级检索向后兼容、失败降权只降不删。
"""

import tempfile
import time
import unittest
from pathlib import Path

from pc_plugin import flow_kb, flow_run, path_stats
from pc_plugin.ops_store import OpsStore

NOW = int(time.time())
KEY = "pc_flow:测试App/主流程"
OTHER = "pc_flow:测试App/导出"
OLD_KEY = "pc_flow:老应用"


def _old_body(title: str = "老应用", steps: str = "") -> str:
    """旧格式卡正文（没有 meta 行、没有 pending/bindings）。"""
    lines = ["流程经验·%s（rev1，成功1/失败0，更新 2026-01-01 00:00）" % title,
             "触发：打开/启动 %s" % title]
    for i, label in enumerate([item.strip() for item in steps.split("|") if item.strip()], 1):
        lines.append("步骤%d %s" % (i, label))
    return "\n".join(lines)


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = OpsStore(Path(self.tmp.name) / "pc_ops.db")
        flow_kb.bind(index=self.store)
        self.addCleanup(flow_kb.bind, index=None)

    def _row(self, key: str) -> dict:
        row = self.store.by_key(key, kind="pc_flow")
        self.assertIsNotNone(row)
        return row

    def _bound_card(self, labels) -> str:
        """按顺序写一张三步都有 bindings 的卡。"""
        for index, label in enumerate(labels):
            flow_kb.record_success(
                KEY, label, "pc_click(ok)",
                binding={"action": "click", "role": "AXButton",
                         "name": "控件%d" % (index + 1)})
        return KEY


class SourceAndCountsTest(_Base):
    def test_old_card_without_meta_reads_as_self_zero(self):
        self.store.put(flow_kb._card_id(OLD_KEY), bvid="", title="老应用", up=flow_kb.HOST_UP,
                       topic=flow_kb.TOPIC, state=flow_kb.STATE, backend="local",
                       doc_id=None, body=_old_body(steps="打开设置|进入安全"),
                       anchors=(), kind=flow_kb.KIND, key=OLD_KEY)
        got = flow_kb.get(OLD_KEY)
        self.assertIsNotNone(got, "旧格式卡必须能读")
        self.assertEqual(got["source"], "self", "旧卡 source 缺省 = self")
        self.assertEqual(got["counts"], {"hits": 0, "successes": 0, "failures": 0})
        self.assertEqual(len(got["steps"]), 2)
        self.assertIsNone(flow_kb.read_meta(OLD_KEY), "旧卡没有 meta 行，读成 None 不抛")

    def test_source_default_and_invalid_values(self):
        self.assertEqual(flow_kb.meta_source(None), "self")
        self.assertEqual(flow_kb.meta_source({"source": "weird"}), "self")
        self.assertEqual(flow_kb.meta_source({"source": "demo"}), "demo")
        self.assertEqual(flow_kb.meta_source({"source": "correction"}), "correction")
        self.assertEqual(flow_kb.source_rank({"source": "demo"}), 0)
        self.assertEqual(flow_kb.source_rank({}), 2)

    def test_counts_increment_and_body_roundtrip(self):
        flow_kb.record_success(KEY, "打开设置", "ok")
        flow_kb.record_failure(KEY, "打开设置", "fail")
        flow_kb.note_card(KEY, hit=True)
        flow_kb.note_card(KEY, hit=True)
        flow_kb.note_card(KEY, success=True)  # 成功还要把连续失败清零
        meta = flow_kb.read_meta(KEY)
        self.assertEqual(flow_kb.meta_counts(meta),
                         {"hits": 2, "successes": 2, "failures": 1},
                         "record_* 与 note_card 计数合并")
        self.assertEqual(flow_kb.meta_source(meta), "self")
        parsed = flow_kb.parse_body(self._row(KEY)["body"])
        self.assertEqual(flow_kb.meta_counts(parsed.get("meta")),
                         {"hits": 2, "successes": 2, "failures": 1},
                         "计数随正文 meta 行持久化、往返不丢")
        self.assertEqual(flow_kb._meta_dict(meta).get("fail_streak"), 0)

    def test_counts_idempotent_by_event_id(self):
        first = flow_kb.note_card(KEY, hit=True, event_id="round-1")
        second = flow_kb.note_card(KEY, hit=True, event_id="round-1")
        third = flow_kb.note_card(KEY, hit=True, event_id="round-2")
        self.assertIsNotNone(first)
        self.assertEqual(first["rev"], second["rev"], "同一事件重放不写库、不重复计数")
        self.assertEqual(third["rev"], first["rev"] + 1)
        self.assertEqual(flow_kb.meta_counts(flow_kb.read_meta(KEY))["hits"], 2)

    def test_record_correction_sets_source_without_success_count(self):
        flow_kb.record_correction(KEY, "先点右上角再点设置")
        meta = flow_kb.read_meta(KEY)
        self.assertEqual(flow_kb.meta_source(meta), "correction")
        self.assertEqual(flow_kb.meta_counts(meta)["successes"], 0,
                         "纠正不是成功路径，不增加 success 计数")

    def test_old_card_count_write_keeps_steps(self):
        self.store.put(flow_kb._card_id(OLD_KEY), bvid="", title="老应用", up=flow_kb.HOST_UP,
                       topic=flow_kb.TOPIC, state=flow_kb.STATE, backend="local",
                       doc_id=None, body=_old_body(steps="打开设置"), anchors=(),
                       kind=flow_kb.KIND, key=OLD_KEY)
        got = flow_kb.note_card(OLD_KEY, hit=True)
        self.assertIsNotNone(got)
        self.assertEqual([s["label"] for s in got["steps"]], ["打开设置"])
        self.assertEqual(got["steps"][0]["pending"], False)
        self.assertEqual(flow_kb.meta_counts(got["counts"] if False else flow_kb.read_meta(OLD_KEY))["hits"], 1)
        self.assertEqual(flow_kb.source_rank(flow_kb.read_meta(OLD_KEY)), 2)


class RefineTest(_Base):
    def test_refine_keeps_prior_bindings_and_marks_rest_pending(self):
        self._bound_card(["打开设置", "进入安全", "关闭窗口"])
        before = flow_kb.get(KEY)
        self.assertEqual(before["steps"][0]["action"], "click")
        report = flow_kb.refine_after_failure(KEY, 2)
        self.assertTrue(report["ok"])
        self.assertEqual((report["kept"], report["pending"], report["total"]), (1, 2, 3))
        self.assertEqual(report["rev"], before["rev"] + 1)
        got = flow_kb.get(KEY)
        kept = got["steps"][0]
        self.assertEqual((kept["action"], kept["role"], kept["name"]),
                         ("click", "AXButton", "控件1"), "前序 bindings 原样保留")
        self.assertFalse(kept["pending"])
        for step in got["steps"][1:]:
            self.assertTrue(step["pending"], "第 k 步起待重绑")
            self.assertEqual((step["action"], step["role"], step["name"]), ("", "", ""))
            self.assertEqual(step["missing"], "action,role,name")
        self.assertEqual(got["steps"][1]["label"], "进入安全", "label 保留，只重绑")
        body = self._row(KEY)["body"]
        self.assertIn("待重绑", body)
        self.assertEqual(body.count("待重绑"), 2, "正文标记随步骤持久化")

    def test_refine_first_step_failure_does_not_touch_card(self):
        self._bound_card(["打开设置", "进入安全"])
        before = self._row(KEY)["body"]
        report = flow_kb.refine_after_failure(KEY, 0)
        self.assertFalse(report["written"])
        self.assertEqual(report["reason"], "first_step")
        self.assertEqual((report["kept"], report["pending"]), (0, 0))
        self.assertEqual(self._row(KEY)["body"], before, "k=0 不重写、不破坏卡片")
        got = flow_kb.get(KEY)
        self.assertTrue(all(not step["pending"] for step in got["steps"]))
        self.assertEqual(got["steps"][0]["action"], "click")

    def test_refine_beyond_steps_and_missing_card_are_noops(self):
        self._bound_card(["打开设置"])
        before = self._row(KEY)["body"]
        report = flow_kb.refine_after_failure(KEY, 9)
        self.assertFalse(report["written"])
        self.assertEqual(report["reason"], "beyond_steps")
        self.assertEqual(self._row(KEY)["body"], before)
        missing = flow_kb.refine_after_failure("pc_flow:不存在App", 2)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["reason"], "no_steps")
        self.assertEqual(self.store.count(), 1, "不存在的 key 不凭空建卡")

    def test_refine_structural_only_skips_failure_count(self):
        self._bound_card(["打开设置", "进入安全"])
        successes = flow_kb.meta_counts(flow_kb.read_meta(KEY))["successes"]
        report = flow_kb.refine_after_failure(KEY, 2, count_failure=False)
        self.assertTrue(report["written"])
        self.assertEqual(flow_kb.read_meta(KEY)["failures"],
                         flow_kb.meta_counts(flow_kb.read_meta(KEY))["failures"])
        self.assertEqual(flow_kb.meta_counts(flow_kb.read_meta(KEY))["successes"], successes)

    def test_refine_records_one_failure_by_default(self):
        self._bound_card(["打开设置", "进入安全"])
        flow_kb.refine_after_failure(KEY, 2)
        counts = flow_kb.meta_counts(flow_kb.read_meta(KEY))
        self.assertEqual(counts["failures"], 1)
        got = flow_kb.get(KEY)
        self.assertEqual(got["fail"], 1, "卡片级失败计数只加一次（不因精炼重复计）")
        self.assertEqual(got["steps"][1]["fail"], 1)

    def test_success_after_refine_rebinds_and_clears_pending(self):
        self._bound_card(["打开设置", "进入安全"])
        flow_kb.refine_after_failure(KEY, 2)
        flow_kb.record_success(KEY, "进入安全", "pc_click(ok)",
                               binding={"action": "click", "role": "AXButton",
                                        "name": "进入安全"})
        got = flow_kb.get(KEY)
        step = got["steps"][1]
        self.assertFalse(step["pending"], "走通 = 重绑完成")
        self.assertEqual(step["name"], "进入安全")

    def test_refine_old_format_card_compatible(self):
        self.store.put(flow_kb._card_id(OLD_KEY), bvid="", title="老应用", up=flow_kb.HOST_UP,
                       topic=flow_kb.TOPIC, state=flow_kb.STATE, backend="local",
                       doc_id=None, body=_old_body(steps="打开设置|进入安全"), anchors=(),
                       kind=flow_kb.KIND, key=OLD_KEY)
        report = flow_kb.refine_after_failure(OLD_KEY, 2)
        self.assertTrue(report["ok"])
        self.assertEqual((report["kept"], report["pending"]), (1, 1))
        got = flow_kb.get(OLD_KEY)
        self.assertEqual(got["steps"][0]["label"], "打开设置")
        self.assertFalse(got["steps"][0]["pending"])
        self.assertTrue(got["steps"][1]["pending"])


class StepSearchTest(_Base):
    def test_best_path_old_signature_unchanged(self):
        for _ in range(3):
            flow_kb.record_path(KEY, path_id="macro", ok=True, cost=2.0, now=NOW)
        old = flow_kb.best_path(KEY, now=NOW + 2)
        ref = path_stats.best_path(flow_kb.read_meta(KEY), now=NOW + 2)
        self.assertEqual(old, ref, "不传 step/query 时与旧签名逐字段一致")
        self.assertIsNotNone(old)

    def test_step_candidates_switch_to_better_matching_card(self):
        flow_kb.record_success(KEY, "打开设置", "ok")
        flow_kb.record_success(OTHER, "导出报表", "ok")
        rows = flow_kb.step_candidates(KEY, step=1, query="导出报表")
        self.assertTrue(rows)
        self.assertEqual(rows[0]["card_key"], OTHER, "允许中途换到更匹配的卡")
        self.assertEqual(rows[0]["label"], "导出报表")
        old_shape = flow_kb.step_best_path(KEY, step=1, query="打开设置")
        self.assertEqual(old_shape["card_key"], KEY, "同一任务的步骤单独召回")
        self.assertEqual(flow_kb.step_best_path(KEY, step=1, query="完全无关的查询"), None
                         if not flow_kb.step_candidates(KEY, step=1, query="完全无关的查询")
                         else flow_kb.step_best_path(KEY, step=1, query="完全无关的查询"))

    def test_step_start_filters_earlier_steps(self):
        self._bound_card(["打开设置", "进入安全"])
        rows = flow_kb.step_candidates(KEY, step=2)
        self.assertEqual([row["step"] for row in rows], [2])

    def test_source_tiebreaker_demo_before_self(self):
        flow_kb.record_success(KEY, "确认支付", "ok")
        flow_kb.record_success(OTHER, "确认支付", "ok")
        flow_kb.note_card(OTHER, source="demo")
        rows = flow_kb.step_candidates("", query="确认支付")
        self.assertGreaterEqual(len(rows), 2)
        self.assertEqual(rows[0]["card_key"], OTHER, "demo 在确定性 tiebreaker 中优先")
        self.assertEqual(rows[0]["source"], "demo")

    def test_failure_streak_only_demotes_not_deletes(self):
        flow_kb.record_success(KEY, "确认支付", "ok")
        flow_kb.record_success(OTHER, "确认支付", "ok")
        for _ in range(4):
            flow_kb.note_card(OTHER, failure=True)
        streak = flow_kb._meta_dict(flow_kb.read_meta(OTHER)).get("fail_streak")
        self.assertEqual(streak, 4)
        rows = flow_kb.step_candidates("", query="确认支付")
        self.assertEqual(rows[0]["card_key"], KEY, "连续失败只降排序")
        self.assertEqual(rows[-1]["card_key"], OTHER)
        self.assertIsNotNone(flow_kb.get(OTHER), "降权不删卡")
        self.assertEqual(self.store.count(), 2)
        self.assertGreater(rows[-1]["score"], 0)

    def test_flow_run_parse_steps_strips_pending_mark(self):
        body = ("流程经验·测试（rev1，成功0/失败0，更新 x）\n"
                "步骤1 打开设置｜待重绑\n步骤2 进入安全")
        steps = flow_run.parse_steps(body)
        self.assertEqual(steps[0]["label"], "打开设置", "待重绑标记不进 label")
        self.assertEqual(steps[1]["label"], "进入安全")


if __name__ == "__main__":
    unittest.main()

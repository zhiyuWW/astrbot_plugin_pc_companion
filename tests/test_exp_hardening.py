# -*- coding: utf-8 -*-
"""EXP#1 tail（坏卡片软退役）+ EXP#4（召回字段加权）硬化测试。

覆盖：退役阈值边界 / 老卡缺字段不抛 / 幂等 / 退役后三类召回都不出现（数据仍可读）/
成功率回升自动恢复 / 不传字段时召回与旧行为逐条一致 / app·window·control 加权能改排序。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from pc_plugin import cfg, flow_kb
from pc_plugin import ops_store
from pc_plugin.ops_store import OpsStore

KEY_APP = "pc_flow:微信"
KEY_BAD = "pc_flow:微信/坏流程"
KEY_GOOD = "pc_flow:微信/好流程"
STEP = "点发送"


def _card(key, *, steps=(), meta=None):
    flow = flow_kb._next_flow(key, steps=steps)
    if meta is not None:
        flow["meta"] = meta
    return flow


class _StoreCase(unittest.TestCase):
    """每个用例独立临时 pc_ops.db + 绑定 flow_kb 后端（与生产同一 OpsStore）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "pc_ops.db"
        self.store = OpsStore(self.db)
        flow_kb.bind(index=self.store)
        self.addCleanup(flow_kb.bind, index=None)
        cfg.reset()
        self.addCleanup(cfg.reset)

    def put(self, key, *, steps=(), meta=None):
        flow = _card(key, steps=steps, meta=meta)
        flow_kb._persist(flow)
        return flow

    def retire(self, key):
        """真实写路径凑到 hits=3 / successes=1（成功率 1/3 < 0.5）。"""
        flow_kb.note_card(key, hit=True, success=True)
        flow_kb.note_card(key, hit=True)
        flow_kb.note_card(key, hit=True)
        return flow_kb.read_meta(key)


# ---------------------------------------------------------------------------
# ① 退役阈值边界（纯确定性判定）
# ---------------------------------------------------------------------------
class RetireThresholdTest(unittest.TestCase):
    def test_small_sample_is_not_retired(self):
        self.assertFalse(flow_kb.should_retire({"hits": 2, "successes": 0}))
        self.assertFalse(flow_kb.should_retire({"hits": 2, "successes": 0, "failures": 2}))

    def test_three_hits_one_success_is_retired(self):
        self.assertTrue(flow_kb.should_retire({"hits": 3, "successes": 1}))
        self.assertTrue(flow_kb.should_retire({"hits": 3, "successes": 0, "failures": 3}))

    def test_half_success_rate_is_not_retired(self):
        self.assertFalse(flow_kb.should_retire({"hits": 3, "successes": 2}))
        self.assertFalse(flow_kb.should_retire({"hits": 4, "successes": 2}))
        self.assertFalse(flow_kb.should_retire({"hits": 100, "successes": 50}))

    def test_thresholds_are_module_constants(self):
        self.assertEqual(flow_kb.RETIRE_MIN_HITS, 3)
        self.assertEqual(flow_kb.RETIRE_SUCCESS_RATE, 0.5)
        self.assertEqual(flow_kb.RETIRED, "retired")

    def test_legacy_card_without_counts_does_not_raise(self):
        self.assertFalse(flow_kb.should_retire(None))
        self.assertFalse(flow_kb.should_retire({}))
        self.assertFalse(flow_kb.should_retire({"hits": "bad", "successes": None}))
        self.assertFalse(flow_kb.is_retired(None))
        self.assertFalse(flow_kb.is_retired({"meta": None}))

    def test_missing_flag_falls_back_to_counts(self):
        # 老卡没写 retired 标记：读侧按现有计数现算（坏卡照样过滤）
        self.assertTrue(flow_kb.is_retired({"hits": 3, "successes": 1}))
        self.assertFalse(flow_kb.is_retired({"hits": 2, "successes": 0}))


# ---------------------------------------------------------------------------
# ② 写路径：一次命中结果写入后判定并持久化；幂等；可自动恢复
# ---------------------------------------------------------------------------
class RetireWriteTest(_StoreCase):
    def test_note_card_retires_and_persists(self):
        self.put(KEY_BAD, steps=[STEP])
        meta = self.retire(KEY_BAD)
        self.assertEqual(flow_kb.meta_counts(meta)["hits"], 3)
        self.assertTrue(meta["retired"])
        self.assertTrue(flow_kb.is_retired(meta))
        self.assertTrue(flow_kb.get(KEY_BAD)["retired"], "数据保留：get 仍读得到退役卡")

    def test_evaluate_retirement_is_idempotent(self):
        self.put(KEY_BAD, steps=[STEP])
        self.retire(KEY_BAD)
        rev = flow_kb.get(KEY_BAD)["rev"]
        self.assertTrue(flow_kb.evaluate_retirement(KEY_BAD))
        self.assertTrue(flow_kb.evaluate_retirement(KEY_BAD))
        self.assertEqual(flow_kb.get(KEY_BAD)["rev"], rev, "结论没变就不重复写（rev 不变）")
        self.assertTrue(flow_kb.read_meta(KEY_BAD)["retired"])

    def test_later_successes_restore_card(self):
        self.put(KEY_BAD, steps=[STEP])
        self.retire(KEY_BAD)
        flow_kb.note_card(KEY_BAD, hit=True, success=True)  # hits=4 successes=2 ⇒ 0.5 不退役
        meta = flow_kb.read_meta(KEY_BAD)
        self.assertFalse(meta["retired"])
        self.assertFalse(flow_kb.is_retired(meta))
        self.assertEqual(flow_kb.match_flow("微信 坏流程"), KEY_BAD, "恢复后重新参与召回")

    def test_legacy_card_without_counts_survives_write(self):
        self.put(KEY_BAD, steps=[STEP], meta=None)
        self.assertFalse(flow_kb.evaluate_retirement(KEY_BAD))
        flow_kb.note_card(KEY_BAD, hit=True)  # hits=1 样本不足 ⇒ 不退役
        self.assertEqual(flow_kb.meta_counts(flow_kb.read_meta(KEY_BAD))["hits"], 1)
        self.assertFalse(flow_kb.read_meta(KEY_BAD)["retired"])


# ---------------------------------------------------------------------------
# ③ 退役后不出现在召回结果（match_flow / recall / step_candidates），数据仍可读
# ---------------------------------------------------------------------------
class RetireRecallFilterTest(_StoreCase):
    def setUp(self):
        super().setUp()
        self.put(KEY_BAD, steps=[STEP])
        self.put(KEY_GOOD, steps=[STEP])
        self.retire(KEY_BAD)

    def test_match_flow_skips_retired(self):
        self.assertEqual(flow_kb.match_flow("微信 坏流程"), "")
        self.assertEqual(flow_kb.match_flow("微信 好流程"), KEY_GOOD)

    def test_recall_skips_retired(self):
        keys = {item["key"] for item in flow_kb.recall("微信 坏流程", k=3)}
        self.assertNotIn(KEY_BAD, keys)
        self.assertIn(KEY_GOOD, {item["key"] for item in flow_kb.recall("微信 好流程", k=3)})

    def test_step_candidates_skip_retired(self):
        rows = flow_kb.step_candidates(KEY_BAD, step=0, query="发送", limit=5)
        self.assertTrue(rows)
        self.assertTrue(all(row["card_key"] != KEY_BAD for row in rows),
                        "退役卡不参与召回；允许中途换到别的在役卡")
        rows = flow_kb.step_candidates(KEY_GOOD, step=0, query="发送", limit=5)
        self.assertTrue(rows and rows[0]["card_key"] != KEY_BAD)

    def test_data_preserved_and_listed(self):
        self.assertIn(KEY_BAD, {item["key"] for item in flow_kb.iter_flows()})
        flow = flow_kb.get(KEY_BAD)
        self.assertIsNotNone(flow)
        self.assertTrue(flow["retired"])
        self.assertEqual(flow["steps"][0]["label"], STEP, "退役只影响召回，步骤数据不删")


# ---------------------------------------------------------------------------
# ④ EXP#4：字段加权 —— 不传字段时与旧行为逐条一致
# ---------------------------------------------------------------------------
def _raw_bm25_order(db_path, query, k):
    """测试内独立复算旧 SQL：bm25 升序 + card_id DESC（等价于改动前的 search 口径）。"""
    expr = ops_store.match_expr(query)
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(
            "SELECT d.card_id, bm25(kb_fts) AS rank FROM kb_fts "
            "JOIN kb_docs d ON d.card_id = kb_fts.rowid "
            "WHERE kb_fts MATCH ? AND d.state <> 'dropped' "
            "ORDER BY rank ASC, d.card_id DESC LIMIT ?", (expr, int(k))).fetchall()
    return [(int(row[0]), round(-float(row[1] or 0.0), 4)) for row in rows]


def _put_card(store, key, title, body):
    store.put(ops_store.card_id(key), bvid="", title=title, up="", topic="",
              state="pc_ops", backend="local", doc_id=None, body=body, anchors=(),
              kind="pc_flow", key=key)


BODY_SEND = ("流程经验·发消息（rev1，成功1/失败0，更新 x）\n"
             "步骤1 点发送（成功1）\n界面：发送框｜发送｜点发送")
BODY_SEND_BOOST = ("流程经验·发消息（rev1，成功1/失败0，更新 x）\n"
                   "步骤1 点发送（成功1）\n语义：发消息\n语义：发消息\n语义：发消息\n"
                   "语义：发消息\n语义：发消息\n界面：发送框｜发送｜点发送")


class FieldWeightCompatTest(_StoreCase):
    def setUp(self):
        super().setUp()
        _put_card(self.store, "pc_flow:微信/发消息", "发消息", BODY_SEND)
        _put_card(self.store, "pc_flow:相册/发消息", "发消息", BODY_SEND_BOOST)

    def test_no_fields_matches_old_bm25_order(self):
        got = self.store.search("发消息", 5)
        expected = _raw_bm25_order(self.db, "发消息", 5)
        self.assertEqual([(item["card_id"], item["score"]) for item in got], expected)
        self.assertTrue(all("field_hits" not in item for item in got))

    def test_empty_fields_identical_to_no_fields(self):
        old = self.store.search("发消息", 5)
        new = self.store.search("发消息", 5, app="", window="", control="")
        self.assertEqual(old, new)

    def test_empty_query_keeps_threshold(self):
        self.assertEqual(self.store.search("", 5, app="微信"), [], "无 FTS 命中不放宽召回")

    def test_k_still_caps_results(self):
        self.assertEqual(len(self.store.search("发消息", 1, app="微信")), 1)


class FieldWeightOrderTest(_StoreCase):
    def setUp(self):
        super().setUp()
        # 两张文本都命中「发消息」；相册卡词频更高 ⇒ 旧口径下 BM25 排前
        _put_card(self.store, "pc_flow:微信/发消息", "发消息", BODY_SEND)
        _put_card(self.store, "pc_flow:相册/发消息", "发消息", BODY_SEND_BOOST)

    def test_app_hit_lifts_similar_candidate(self):
        plain = self.store.search("发消息", 5)
        self.assertEqual(plain[0]["key"], "pc_flow:相册/发消息", "前提：旧口径下相册卡在前")
        weighted = self.store.search("发消息", 5, app="微信")
        self.assertEqual(weighted[0]["key"], "pc_flow:微信/发消息", "App 命中的卡被加权提到最前")
        self.assertEqual(weighted[0]["field_hits"], {"app": 1, "window": 0, "control": 0})

    def test_window_hit_lifts_candidate(self):
        weighted = self.store.search("发消息", 5, window="发送框")
        self.assertEqual(weighted[0]["key"], "pc_flow:微信/发消息")
        self.assertEqual(weighted[0]["field_hits"]["window"], 1)

    def test_control_hit_lifts_candidate(self):
        weighted = self.store.search("发消息", 5, control="点发送")
        self.assertEqual(weighted[0]["key"], "pc_flow:微信/发消息")
        self.assertEqual(weighted[0]["field_hits"]["control"], 1)

    def test_field_score_weights_are_module_constants(self):
        row = {"key": "pc_flow:微信/发消息", "title": "发消息", "body": BODY_SEND}
        score = ops_store.field_score(row, app="微信", window="发送框", control="点发送")
        self.assertAlmostEqual(score, ops_store.W_APP + ops_store.W_WINDOW
                               + ops_store.W_CONTROL, places=4)
        self.assertEqual(ops_store.field_hits(row, app="相册")["app"], 0)


if __name__ == "__main__":
    unittest.main()

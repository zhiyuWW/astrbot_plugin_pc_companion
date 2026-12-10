# -*- coding: utf-8 -*-
"""32a：电脑操作经验路径统计与排序地基自检（纯离线，临时目录/临时 db）。

覆盖：Laplace 排序、UCB 探索项、时间衰减、反锁定三条（样本<3 无 best_path；
每 5 次强制探索且只对幂等/只读 flow；失败不清零）、无高置信返回空串、提示 ≤100 字、
meta 行往返（写→读→再写 rev+1 且同 key 不新增行）、删掉/损坏 meta 行不崩溃、
成本代理采集器（拿不到的项 None）。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pc_plugin import flow_kb, path_stats
from pc_plugin.ops_store import OpsStore

NOW = 1_800_000_000  # 固定时钟：所有用例显式传 now=NOW，结果与真实时间无关


def _row(pid, ok=0, fail=0, cost=None, ts=NOW, safe=False, kind="macro", ref=""):
    """构造一条候选路径行（schema 与 path_stats 一致）。"""
    total = ok + fail
    row = {"id": pid, "kind": kind, "ref": ref or ("pc_flow:微信/" + pid),
           "n_ok": ok, "n_fail": fail, "cost_n": 0, "sum_cost": 0.0,
           "last_ts": ts if total else 0, "fail_ts": 0, "fail_streak": 0,
           "ok_streak": 0, "last_fail_code": "", "safe": safe}
    if cost is not None and total:
        row["cost_n"] = total
        row["sum_cost"] = round(float(cost) * total, 3)
    return row


def _meta(rows, *, episodes=None, safe=False, goal="微信·进入微信", explore_i=0):
    meta = path_stats.empty_meta(goal, NOW)
    meta["paths"] = [dict(r) for r in rows]
    meta["episodes"] = (sum(r["n_ok"] + r["n_fail"] for r in rows)
                        if episodes is None else episodes)
    meta["safe_explore"] = safe
    meta["explore_i"] = explore_i
    return path_stats.parse_meta(meta)


class LaplaceAndRankingTest(unittest.TestCase):
    def test_laplace_one_success_is_not_certain(self):
        self.assertAlmostEqual(path_stats.laplace(1, 0), 2.0 / 3.0, places=6)
        self.assertAlmostEqual(path_stats.laplace(0, 0), 0.5, places=6)

    def test_laplace_ranking_prefers_higher_success_rate(self):
        meta = _meta([_row("ax", 3, 1, cost=2.0), _row("visual", 1, 2, cost=2.0)])
        ranked = path_stats.rank_paths(meta, now=NOW)
        self.assertEqual([p["id"] for p in ranked], ["ax", "visual"])

    def test_lower_cost_wins_at_equal_success_rate(self):
        meta = _meta([_row("slow", 3, 0, cost=5.0), _row("fast", 3, 0, cost=1.0)])
        ranked = path_stats.rank_paths(meta, now=NOW)
        self.assertEqual(ranked[0]["id"], "fast")

    def test_ucb_gives_under_sampled_path_a_trial(self):
        meta = _meta([_row("old", 8, 1, cost=2.0), _row("new", 1, 0, cost=2.0)])
        top = path_stats.rank_paths(meta, now=NOW)[0]
        self.assertEqual(top["id"], "new", "UCB 应给样本少的路径探索机会")
        top_no_ucb = path_stats.rank_paths(meta, now=NOW, ucb_c=0.0)[0]
        self.assertEqual(top_no_ucb["id"], "old", "关掉 UCB 后应按 p/cost 选老路径")


class DecayTest(unittest.TestCase):
    def test_half_life_halves_effective_counts(self):
        self.assertAlmostEqual(path_stats.decay_factor(NOW - path_stats.HALF_LIFE_S, NOW),
                               0.5, places=6)

    def test_old_path_is_down_weighted_but_not_deleted(self):
        fresh = _row("fresh", 5, 1, ts=NOW)
        stale = _row("stale", 5, 1, ts=NOW - 2 * path_stats.HALF_LIFE_S)
        self.assertLess(path_stats.p_effective(stale, NOW), path_stats.p_effective(fresh, NOW))
        self.assertEqual(stale["n_ok"], 5, "衰减只作用于打分，原始计数不得改写")


class AntiLockTest(unittest.TestCase):
    def test_no_best_path_before_three_samples(self):
        two = _meta([_row("macro", 2, 0)])
        self.assertIsNone(path_stats.best_path(two, now=NOW))
        three = _meta([_row("macro", 3, 0)])
        self.assertIsNotNone(path_stats.best_path(three, now=NOW))

    def test_best_path_requires_confidence_threshold(self):
        low = _meta([_row("macro", 1, 2)])
        self.assertIsNone(path_stats.best_path(low, now=NOW), "p=0.4 < 0.6 不得注入")
        high = _meta([_row("macro", 3, 0)])
        self.assertIsNotNone(path_stats.best_path(high, now=NOW))

    def test_stale_path_is_not_best(self):
        old = _meta([_row("macro", 5, 0, ts=NOW - path_stats.STALE_S - 1)])
        self.assertIsNone(path_stats.best_path(old, now=NOW))

    def test_failure_never_zeroes_successes(self):
        meta = path_stats.empty_meta("微信·进入微信", NOW)
        for i in range(5):
            meta = path_stats.record(meta, path_id="macro", ok=True, cost=2.0,
                                     ts=NOW + i, goal="微信·进入微信")
        before = path_stats.parse_meta(meta)
        meta = path_stats.record(meta, path_id="macro", ok=False, cost=1.0,
                                 ts=NOW + 5, fail_code="assert_failed",
                                 goal="微信·进入微信")
        after = path_stats.parse_meta(meta)
        row = after["paths"][0]
        self.assertEqual(row["n_ok"], 5, "失败不得清零 n_ok")
        self.assertEqual(row["n_fail"], 1)
        self.assertGreater(path_stats.laplace(row["n_ok"], row["n_fail"]), 0.5)
        self.assertEqual(row["last_fail_code"], "assert_failed")
        self.assertEqual(row["fail_ts"], NOW + 5)
        self.assertEqual(before["n_fail"], 0)
        self.assertIsNotNone(path_stats.best_path(after, now=NOW + 5))

    def test_force_explore_every_five_runs_on_safe_flow(self):
        rows = [_row("macro", 5, 0, cost=1.0, safe=True),
                _row("ax", 1, 0, cost=1.0, safe=True)]
        safe = _meta(rows, episodes=5, safe=True)
        chosen = path_stats.choose_path(safe, now=NOW)
        self.assertTrue(chosen["explored"], "第 5 次应强制探索次优路径")
        self.assertEqual(chosen["path"]["id"], "ax")
        self.assertEqual(chosen["meta"]["explore_i"], 1)
        not_yet = path_stats.choose_path(_meta(rows, episodes=4, safe=True), now=NOW)
        self.assertFalse(not_yet["explored"])

    def test_unsafe_flow_is_never_force_explored(self):
        rows = [_row("macro", 5, 0, cost=1.0), _row("ax", 1, 0, cost=1.0)]
        unsafe = path_stats.choose_path(_meta(rows, episodes=5, safe=False), now=NOW)
        self.assertFalse(unsafe["explored"], "未标记幂等/只读的 flow 永不强制探索")
        self.assertEqual(unsafe["path"]["id"], "macro")
        # 即使 goal 安全，次优路径本身不安全也不探索
        rows2 = [_row("macro", 5, 0, cost=1.0, safe=True),
                 _row("ax", 1, 0, cost=1.0, safe=False)]
        mixed = path_stats.choose_path(_meta(rows2, episodes=5, safe=True), now=NOW)
        self.assertFalse(mixed["explored"])
        self.assertFalse(path_stats.should_explore(_meta(rows, episodes=10, safe=True,
                                                         explore_i=2)))


class HintTest(unittest.TestCase):
    def test_no_confidence_returns_empty_string(self):
        self.assertEqual(path_stats.format_best_path_hint("pc_flow:微信", meta=None,
                                                          loader=lambda _k: None), "")
        self.assertEqual(path_stats.format_best_path_hint(
            "pc_flow:微信", meta=_meta([_row("macro", 2, 0)]), now=NOW), "")
        self.assertEqual(path_stats.format_best_path_hint(
            "pc_flow:微信", meta=_meta([_row("macro", 1, 2)]), now=NOW), "")
        self.assertEqual(path_stats.format_best_path_hint(
            "pc_flow:微信", meta=_meta([_row("macro", 5, 0, ts=NOW - path_stats.STALE_S - 1)]),
            now=NOW), "")

    def test_hint_is_one_line_at_most_100_chars(self):
        meta = _meta([_row("macro", 5, 0, cost=2.0,
                           ref="pc_flow:微信/" + "很长的流程名" * 12)],
                     goal="微信" + "·进入微信" * 12)
        hint = path_stats.format_best_path_hint("pc_flow:微信", meta=meta, now=NOW)
        self.assertTrue(hint)
        self.assertLessEqual(len(hint), 100)
        self.assertNotIn("\n", hint)
        self.assertIn("宏回放", hint)

    def test_hint_loader_error_means_no_experience(self):
        def boom(_key):
            raise RuntimeError("db gone")
        self.assertEqual(path_stats.format_best_path_hint("pc_flow:微信", loader=boom), "")


class MetaLineTest(unittest.TestCase):
    def test_meta_line_roundtrip(self):
        meta = path_stats.record(path_stats.empty_meta("微信", NOW), path_id="macro",
                                 ok=True, cost=2.0, ts=NOW, goal="微信")
        line = path_stats.render_meta_line(meta)
        self.assertNotIn("\n", line)
        parsed = path_stats.parse_meta_line(line)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["paths"][0]["n_ok"], 1)
        body = "流程经验·微信（rev1，成功1/失败0，更新 x）\n" + line
        self.assertIsNotNone(path_stats.extract_meta(body))
        self.assertNotIn("## meta", path_stats.strip_meta(body))

    def test_corrupted_meta_line_does_not_crash(self):
        self.assertIsNone(path_stats.parse_meta_line("## meta {不是 json"))
        self.assertIsNone(path_stats.extract_meta("## meta {坏"))
        flow = flow_kb.parse_body("流程经验·微信（rev1，成功1/失败0，更新 x）\n"
                                  "## meta {坏\n步骤1 进入微信")
        self.assertIsNotNone(flow)
        self.assertIsNone(flow.get("meta"))
        self.assertEqual(len(flow["steps"]), 1)
        self.assertNotIn("## meta", flow_kb.render_body(dict(flow, meta=None)))


class _TmpFlowCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = OpsStore(Path(self.tmp.name) / "pc_ops.db")
        flow_kb.bind(index=self.store)
        self.addCleanup(flow_kb.bind, index=None)
        self.key = "pc_flow:微信/进入微信"

    def _row(self):
        return self.store.by_key(self.key, kind="pc_flow")

    def test_record_path_updates_meta_line_rev_and_single_row(self):
        first = flow_kb.record_path(self.key, path_id="macro", ok=True, ref=self.key,
                                    cost=2.0, now=NOW)
        self.assertIsNotNone(first)
        self.assertEqual(first["rev"], 1, "首次新建条目 rev=1")
        row = self._row()
        self.assertEqual(row["body"].count("## meta "), 1, "meta 只应有一行")
        self.assertEqual(row["anchors"], [], "主存储不得依赖 anchors 列")
        meta = flow_kb.read_meta(self.key)
        self.assertEqual(meta["paths"][0]["n_ok"], 1)
        self.assertEqual(meta["paths"][0]["sum_cost"], 2.0)

        second = flow_kb.record_path(self.key, path_id="macro", ok=False, cost=None,
                                     fail_code="assert_failed", now=NOW + 1)
        self.assertEqual(second["rev"], 2, "同 key 再写 rev+1")
        self.assertEqual(self.store.count(), 1, "同 key 覆盖不得新增行")
        meta = flow_kb.read_meta(self.key)
        path = meta["paths"][0]
        self.assertEqual((path["n_ok"], path["n_fail"]), (1, 1))
        self.assertEqual(path["cost_n"], 1, "cost=None 不臆造成本样本")

        third = flow_kb.record_path(self.key, path_id="macro", ok=True, cost=2.0,
                                    now=NOW + 2)
        self.assertEqual(third["rev"], 3)
        self.assertEqual(self.store.count(), 1)
        self.assertIsNotNone(flow_kb.best_path(self.key, now=NOW + 2))

    def test_meta_line_hidden_from_model_view(self):
        flow_kb.record_path(self.key, path_id="macro", ok=True, cost=2.0, now=NOW)
        view = flow_kb.get(self.key)
        self.assertIn("流程经验", view["body"])
        self.assertNotIn("## meta", view["body"], "给模型看的正文不含机器统计行")
        self.assertIn("## meta", self._row()["body"], "库里正文必须带统计行")

    def test_deleted_or_corrupted_meta_line_recovers(self):
        flow_kb.record_path(self.key, path_id="macro", ok=True, cost=2.0, now=NOW)
        body_ok = self._row()["body"]
        plain = path_stats.strip_meta(body_ok)  # 模拟 meta 行被删
        flow_kb._INDEX.put(flow_kb._card_id(self.key), bvid="", title="微信·进入微信",
                           up=flow_kb.HOST_UP, topic=flow_kb.TOPIC, state=flow_kb.STATE,
                           backend="local", doc_id=None, body=plain, anchors=(),
                           kind=flow_kb.KIND, key=self.key)
        self.assertIsNone(flow_kb.read_meta(self.key))
        self.assertEqual(flow_kb.best_path_hint(self.key), "")
        again = flow_kb.record_path(self.key, path_id="macro", ok=True, cost=2.0, now=NOW + 1)
        self.assertIsNotNone(again)
        self.assertEqual(flow_kb.read_meta(self.key)["paths"][0]["n_ok"], 1)

        broken = body_ok.replace("## meta ", "## meta {坏")
        flow_kb._INDEX.put(flow_kb._card_id(self.key), bvid="", title="微信·进入微信",
                           up=flow_kb.HOST_UP, topic=flow_kb.TOPIC, state=flow_kb.STATE,
                           backend="local", doc_id=None, body=broken, anchors=(),
                           kind=flow_kb.KIND, key=self.key)
        self.assertIsNone(flow_kb.read_meta(self.key), "损坏 meta 行读成 None，不抛异常")
        flow_kb.record_path(self.key, path_id="macro", ok=True, cost=2.0, now=NOW + 2)
        self.assertEqual(flow_kb.read_meta(self.key)["paths"][0]["n_ok"], 1)

    def test_set_safe_explore_marks_flow_only_when_asked(self):
        flow_kb.record_path(self.key, path_id="macro", ok=True, cost=2.0, now=NOW)
        self.assertFalse(flow_kb.read_meta(self.key)["safe_explore"],
                         "默认不可强制探索（安全方向）")
        self.assertIsNotNone(flow_kb.set_safe_explore(self.key, True))
        meta = flow_kb.read_meta(self.key)
        self.assertTrue(meta["safe_explore"])
        self.assertTrue(all(path["safe"] for path in meta["paths"]))


class CostCollectorTest(unittest.TestCase):
    def test_cost_units_sums_known_signals_only(self):
        full = {"tools": 2, "ax": 1, "look": 1, "retries": 1, "human": 1, "ms": 1500.0}
        self.assertAlmostEqual(path_stats.cost_units(full), 2 + 1 + 8 + 2 + 20 + 0.75, places=6)
        self.assertEqual(path_stats.cost_units({"look": 2}), 16.0)
        self.assertIsNone(path_stats.cost_units({}))
        self.assertIsNone(path_stats.cost_units({"human": None}))

    def test_collector_counts_events_and_wall_clock(self):
        ticks = [100.0]
        collector = path_stats.CostCollector(clock=lambda: ticks[0])
        collector.note_tool(2).note_ax().note_look().note_retry().note_human()
        ticks[0] += 1.5
        collector.stop()
        signals = collector.snapshot()
        self.assertEqual((signals["tools"], signals["ax"], signals["look"]), (2, 1, 1))
        self.assertEqual((signals["retries"], signals["human"]), (1, 1))
        self.assertEqual(signals["ms"], 1500.0)
        self.assertAlmostEqual(signals["cost"], 2 + 1 + 8 + 2 + 20 + 0.75, places=6)

    def test_flow_run_adapter_does_not_invent_human_corrections(self):
        collector = path_stats.collector_from_flow_run({"ok": True, "ms": 1234.0})
        signals = collector.snapshot()
        self.assertEqual(signals["tools"], 1)
        self.assertEqual((signals["ax"], signals["look"]), (0, 0))
        self.assertIsNone(signals["human"], "宏回放看不到用户纠正 → None，不臆造 0")
        self.assertAlmostEqual(signals["cost"], 1 + 0.617, places=6)
        self.assertLess(path_stats.cost_coverage(signals), 1.0)


if __name__ == "__main__":
    unittest.main()

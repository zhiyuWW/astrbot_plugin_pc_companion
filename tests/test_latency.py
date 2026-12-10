# -*- coding: utf-8 -*-
"""37：五段延迟度量自检（纯离线，tempfile 隔离数据根）。

覆盖：
- StageTimer：五段/部分段、mark 乱序与重复以最后一次为准、构造期/运行期时钟异常不外抛、
  坏值与未知阶段过滤、钳位、1 位小数、总耗时、并发 smoke；
- receipts.issue(stages=...)：清洗后落进同一条 jsonl、effect="none" 不落盘、
  缺省/空/全非法时保持旧行格式、既有 ID 契约不变；
- latency.summarize：缺文件/坏行/坏字段容错、已知序列的 p50/p95 手算一致、
  action 过滤、limit 取最近 N 行、path 覆盖。

不联网、不新增配置键；环境变量在 tearDown 恢复。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pc_plugin import latency, receipts

_OLD_FIELDS = {"operation_id", "receipt_ref", "action", "state", "effect", "ok",
               "error", "origin_key_sha256", "umo_sha256", "issued_at"}


class _SeqClock:
    """假时钟：按给定序列返回（用完后停在最后一个值），让 mark 断言完全确定。"""

    def __init__(self, *values):
        self._values = list(values) or [0.0]
        self._index = 0

    def __call__(self):
        value = self._values[min(self._index, len(self._values) - 1)]
        self._index += 1
        return value


class _BoomAfterFirst:
    """构造时正常、之后每次都抛异常：模拟计时时钟坏掉。"""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls > 1:
            raise RuntimeError("clock boom")
        return 0.0


class _BoomAlways:
    def __call__(self):
        raise RuntimeError("clock boom")


class StageTimerTest(unittest.TestCase):
    """StageTimer：正常/部分/乱序/重复/坏时钟/坏值/并发。"""

    def test_records_all_five_stages(self):
        timer = latency.StageTimer(clock=_SeqClock(0.0))
        for stage, ms in (("capture", 10.0), ("parse", 5.5), ("decide", 2.3),
                          ("act", 30.0), ("verify", 1.0)):
            timer.record_ms(stage, ms)
        self.assertEqual(timer.finish(), {
            "capture": 10.0, "parse": 5.5, "decide": 2.3, "act": 30.0, "verify": 1.0})
        self.assertEqual(timer.total_ms(), 48.8)

    def test_finish_omits_unrecorded_stages(self):
        timer = latency.StageTimer(clock=_SeqClock(0.0))
        timer.record_ms("capture", 3.0)
        timer.record_ms("verify", 4.0)
        self.assertEqual(timer.finish(), {"capture": 3.0, "verify": 4.0})
        self.assertNotIn("parse", timer.finish())
        self.assertNotIn("act", timer.finish())

    def test_mark_measures_since_previous_mark(self):
        # 构造=10.0s；capture 到 10.010s（10ms）；parse 到 10.030s（20ms）
        timer = latency.StageTimer(clock=_SeqClock(10.0, 10.010, 10.030))
        self.assertEqual(timer.mark("capture"), 10.0)
        self.assertEqual(timer.mark("parse"), 20.0)
        self.assertEqual(timer.finish(), {"capture": 10.0, "parse": 20.0})

    def test_mark_out_of_order_and_duplicate_keeps_last(self):
        # capture 10ms（10→10.010）→ parse 10ms → capture 重记 15ms（10.020→10.035）
        # → decide 5ms；乱序/重复都以最后一次为准。
        timer = latency.StageTimer(clock=_SeqClock(0.0, 0.010, 0.020, 0.035, 0.040))
        timer.mark("capture")
        timer.mark("parse")
        timer.mark("capture")
        timer.mark("decide")
        self.assertEqual(timer.finish(), {"capture": 15.0, "parse": 10.0, "decide": 5.0})
        self.assertEqual(timer.total_ms(), 30.0)

    def test_mark_unknown_stage_advances_origin_without_recording(self):
        # 未知阶段的 mark 只推进计时原点，不落盘；随后的 capture 从 10.020s 起算。
        timer = latency.StageTimer(clock=_SeqClock(0.0, 0.010, 0.020, 0.030))
        self.assertIsNone(timer.mark("total"))
        self.assertIsNone(timer.mark(None))
        self.assertEqual(timer.mark("capture"), 10.0)
        self.assertEqual(timer.finish(), {"capture": 10.0})

    def test_record_ms_filters_and_clamps(self):
        timer = latency.StageTimer(clock=_SeqClock(0.0))
        timer.record_ms("capture", -5)            # 负数 → 0
        timer.record_ms("parse", 600001)          # 超上限 → 600000
        timer.record_ms("decide", float("nan"))   # NaN 丢弃
        timer.record_ms("act", float("inf"))      # Inf 丢弃
        timer.record_ms("verify", "oops")         # 非数值丢弃
        timer.record_ms("bogus", 10)              # 非五段键丢弃
        timer.record_ms("capture", None)          # 坏值不影响已记值
        timer.record_ms("capture", object())
        self.assertEqual(timer.finish(), {"capture": 0.0, "parse": 600000.0})

    def test_finish_rounds_to_one_decimal(self):
        timer = latency.StageTimer(clock=_SeqClock(0.0))
        timer.record_ms("capture", 12.34)
        timer.record_ms("act", 56.78)
        self.assertEqual(timer.finish(), {"capture": 12.3, "act": 56.8})

    def test_runtime_clock_failure_never_raises(self):
        timer = latency.StageTimer(clock=_BoomAfterFirst())
        timer.record_ms("capture", 1.0)
        self.assertIsNone(timer.mark("parse"))
        self.assertEqual(timer.finish(), {"capture": 1.0})
        self.assertEqual(timer.total_ms(), 1.0)

    def test_constructor_clock_failure_is_safe(self):
        timer = latency.StageTimer(clock=_BoomAlways())
        timer.record_ms("act", 2.0)
        self.assertIsNone(timer.mark("capture"))
        self.assertEqual(timer.finish(), {"act": 2.0})

    def test_concurrent_use_never_raises(self):
        timer = latency.StageTimer(clock=_SeqClock(0.0))
        errors = []

        def work(index):
            try:
                for _ in range(50):
                    timer.record_ms("act", index)
                    timer.finish()
                    timer.total_ms()
            except Exception as exc:  # noqa: BLE001 - 收集后统一断言
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertIn("act", timer.finish())


class _DataRootCase(unittest.TestCase):
    """把 PC_COMPANION_DATA_ROOT 指到临时目录，tearDown 恢复环境变量。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"PC_COMPANION_DATA_ROOT": self._tmp.name})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _ledger_path(self):
        return Path(self._tmp.name) / "state" / "receipts" / "receipts.jsonl"

    def _records(self):
        if not self._ledger_path().is_file():
            return []
        text = self._ledger_path().read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def _write_ledger(self, lines, path=None):
        target = Path(path) if path is not None else self._ledger_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return target


class ReceiptStagesTest(_DataRootCase):
    """receipts.issue(stages=...)：落盘/清洗/向后兼容。"""

    def test_issue_writes_cleaned_stages_to_jsonl(self):
        receipts.issue(action="pc_click", umo="aiocqhttp:FriendMessage:1",
                       origin_key="origin-1",
                       stages={"capture": 12.34, "parse": 5, "verify": 0.5})
        record = self._records()[-1]
        self.assertEqual(record["stages"], {"capture": 12.3, "parse": 5.0, "verify": 0.5})
        self.assertEqual(record["action"], "pc_click")

    def test_issue_without_stages_keeps_old_line_shape(self):
        receipts.issue(action="pc_type", umo="u", origin_key="k")
        record = self._records()[-1]
        self.assertNotIn("stages", record)
        self.assertEqual(set(record), _OLD_FIELDS)

    def test_issue_empty_or_none_stages_keeps_old_line_shape(self):
        receipts.issue(action="pc_type", umo="u", origin_key="k", stages={})
        receipts.issue(action="pc_type", umo="u", origin_key="k", stages=None)
        for record in self._records()[-2:]:
            self.assertNotIn("stages", record)
            self.assertEqual(set(record), _OLD_FIELDS)

    def test_issue_effect_none_returns_none_and_persists_nothing(self):
        result = receipts.issue(action="pc_click", effect="none",
                                stages={"capture": 1.0})
        self.assertEqual(result, (None, None))
        self.assertFalse(self._ledger_path().exists(), "effect=none 不得落盘")
        self.assertFalse((Path(self._tmp.name) / "state" / "receipts").exists())

    def test_issue_filters_invalid_stage_keys_and_values(self):
        receipts.issue(action="pc_click", umo="u", origin_key="k", stages={
            "capture": "oops",          # 非数值
            "parse": float("nan"),      # NaN
            "decide": float("inf"),     # Inf
            "act": -3,                  # 负数 → 0
            "verify": 1e9,              # 超上限 → 600000
            "total": 99,                # 非五段键
            123: 1,                     # 非字符串键
        })
        record = self._records()[-1]
        self.assertEqual(record["stages"], {"act": 0.0, "verify": 600000.0})

    def test_issue_all_invalid_stages_writes_no_field(self):
        receipts.issue(action="pc_click", umo="u", origin_key="k", stages={"total": 1.0})
        record = self._records()[-1]
        self.assertNotIn("stages", record)
        self.assertEqual(set(record), _OLD_FIELDS)

    def test_issue_ids_stay_backward_compatible(self):
        operation_id, receipt_ref = receipts.issue(
            action="pc_click", umo="u", origin_key="k", stages={"capture": 1.0})
        self.assertEqual(receipt_ref, "pcr_" + operation_id[5:])
        record = self._records()[-1]
        self.assertEqual(record["operation_id"], operation_id)
        self.assertEqual(record["receipt_ref"], receipt_ref)


class SummarizeTest(_DataRootCase):
    """latency.summarize：容错、分位口径、过滤、limit。"""

    def test_missing_file_returns_empty_structure(self):
        self.assertEqual(latency.summarize(),
                         {"total_receipts_with_stages": 0, "actions": {}})

    def test_bad_lines_and_fields_are_tolerated(self):
        self._write_ledger([
            "{not json",
            "",
            "null",
            "[1, 2, 3]",
            json.dumps({"action": "pc_click"}),                       # 无 stages
            json.dumps({"action": "pc_click", "stages": []}),         # stages 非 dict
            json.dumps({"action": "pc_click", "stages": {"capture": "x"}}),
            json.dumps({"action": "pc_click", "stages": {"capture": None}}),
            json.dumps({"action": "", "stages": {"capture": 1.0}}),   # action 空
            json.dumps({"action": "pc_click", "stages": {"capture": 10.0}}),
        ])
        summary = latency.summarize()
        self.assertEqual(summary["total_receipts_with_stages"], 1)
        self.assertEqual(summary["actions"]["pc_click"]["capture"], {
            "count": 1, "p50_ms": 10.0, "p95_ms": 10.0, "max_ms": 10.0, "mean_ms": 10.0})

    def test_p50_p95_match_hand_computed_series(self):
        for capture_ms, act_ms in zip((10, 20, 30, 40, 50, 60), (5, 9, 13, 17, 21, 25)):
            receipts.issue(action="pc_click", umo="u", origin_key="k",
                           stages={"capture": capture_ms, "act": act_ms})
        summary = latency.summarize()
        self.assertEqual(summary["total_receipts_with_stages"], 6)
        capture = summary["actions"]["pc_click"]["capture"]
        # 最近邻 half-up：n=6 → p50 index=int(5*0.5+0.5)=3 → 40；p95 index=int(5*0.95+0.5)=5 → 60
        self.assertEqual(capture, {"count": 6, "p50_ms": 40.0, "p95_ms": 60.0,
                                   "max_ms": 60.0, "mean_ms": 35.0})
        act = summary["actions"]["pc_click"]["act"]
        self.assertEqual(act, {"count": 6, "p50_ms": 17.0, "p95_ms": 25.0,
                               "max_ms": 25.0, "mean_ms": 15.0})

    def test_quantile_is_nearest_neighbor_not_interpolated(self):
        # n=4：(3*0.5+0.5)=2 → 第 3 个值（并列取上邻）；p95：int(3*0.95+0.5)=3 → 最大值
        for value in (10, 20, 30, 40):
            receipts.issue(action="pc_click", umo="u", origin_key="k",
                           stages={"capture": value})
        capture = latency.summarize()["actions"]["pc_click"]["capture"]
        self.assertEqual(capture["p50_ms"], 30.0)
        self.assertEqual(capture["p95_ms"], 40.0)
        self.assertEqual(capture["mean_ms"], 25.0)

    def test_action_filter_limits_receipts_and_actions(self):
        receipts.issue(action="pc_click", umo="u", origin_key="k",
                       stages={"capture": 10.0})
        receipts.issue(action="pc_click", umo="u", origin_key="k",
                       stages={"capture": 20.0})
        receipts.issue(action="pc_type", umo="u", origin_key="k",
                       stages={"capture": 99.0})
        summary = latency.summarize("pc_click")
        self.assertEqual(summary["total_receipts_with_stages"], 2)
        self.assertEqual(list(summary["actions"]), ["pc_click"])
        self.assertEqual(summary["actions"]["pc_click"]["capture"]["max_ms"], 20.0)

    def test_limit_keeps_most_recent_receipts(self):
        for value in range(1, 11):
            receipts.issue(action="pc_click", umo="u", origin_key="k",
                           stages={"capture": float(value)})
        summary = latency.summarize(limit=3)
        self.assertEqual(summary["total_receipts_with_stages"], 3)
        capture = summary["actions"]["pc_click"]["capture"]
        self.assertEqual(capture, {"count": 3, "p50_ms": 9.0, "p95_ms": 10.0,
                                   "max_ms": 10.0, "mean_ms": 9.0})

    def test_zero_limit_returns_empty_and_bad_limit_falls_back(self):
        self._write_ledger([json.dumps({"action": "pc_click",
                                        "stages": {"capture": 1.0}})])
        self.assertEqual(latency.summarize(limit=0),
                         {"total_receipts_with_stages": 0, "actions": {}})
        # 坏 limit（不可转 int）→ 回退默认 2000，仍能统计，不报错
        self.assertEqual(latency.summarize(limit="oops"), latency.summarize())

    def test_path_override_reads_given_file(self):
        custom = Path(self._tmp.name) / "elsewhere" / "ledger.jsonl"
        self._write_ledger([json.dumps({"action": "pc_click",
                                        "stages": {"capture": 7.0}})], path=custom)
        summary = latency.summarize(path=custom)
        self.assertEqual(summary["total_receipts_with_stages"], 1)
        self.assertEqual(summary["actions"]["pc_click"]["capture"]["p50_ms"], 7.0)


if __name__ == "__main__":
    unittest.main()

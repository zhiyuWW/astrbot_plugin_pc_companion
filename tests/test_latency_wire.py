"""端到端接线自检：port.execute() 分发 → StageTimer → 回执 stages 落盘（temp 数据根）。

覆盖：
① 打点 handler 的回执行含 stages（五段键、毫秒为正、action 不变）；
② 未打点 handler 的之行保持旧 10 键格式（stages 缺席，逐键集合断言）；
③ 群聊拒绝分支照旧拒绝且不带 stages（度量不改变业务分支）；
④ handler 抛异常仍生成 tool_failed 回执行且已打的 stages 不丢（度量不阻断回执）；
⑤ execute 结束后 contextvar 还原（current() 为 None），外部 mark 是 no-op；
⑥ 并发两个 execute 各自计时器互不串扰（id 不同、两行都有 stages）；
⑦ summarize() 在测试临时收据上能出 p50/p95（样本数=执行数）。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest

from pc_plugin import latency
from pc_plugin.receipts import LEDGER_NAME, RECEIPT_SUBDIR
from port import PROVIDER_ID, SCHEMA, TOOL_SPECS, PcCompanionPort

_STAGES = set(latency.STAGES)
_OLD_KEYS = {
    "operation_id", "receipt_ref", "action", "state", "effect", "ok", "error",
    "origin_key_sha256", "umo_sha256", "issued_at",
}


class _FakePlugin:
    """假插件：只实现被测的工具方法；mark 全部五段（带 10ms 间隔保证正值）。"""

    def __init__(self, marked=True, boom=False):
        self.marked = marked
        self.boom = boom
        self.seen_timer_ids = []

    async def pc_click(self, event, x=0, y=0, button="left", clicks=1,
                       assume_pixel_coords=False, ref="", mood="", snapshot=""):
        self.seen_timer_ids.append(id(latency.current()))
        if self.marked:
            await asyncio.sleep(0.01)  # 保证首段 capture 是正的（计时器自 execute 入口起算）
            latency.mark("capture")
            await asyncio.sleep(0.01)
            latency.mark("parse")
            await asyncio.sleep(0.01)
            latency.mark("decide")
            await asyncio.sleep(0.01)
            latency.mark("act")
            await asyncio.sleep(0.01)
            latency.mark("verify")
        if self.boom:
            raise RuntimeError("fake handler boom")
        return json.dumps({"ok": True, "ref": str(ref)}, ensure_ascii=False)


def _request(port, action="pc_click", arguments=None, kind="private"):
    return {
        "schema": SCHEMA,
        "invocation_id": "inv-latency-wire",
        "parent_task_id": None,
        "tool_call_id": "call-latency-wire",
        "action": action,
        "origin_key": "origin-latency-wire",
        "context": {"audience": {"scope": {"kind": kind, "platform": "aiocqhttp",
                                          "session_id": "10086"}},
                    "actor": {"subject": {"subject_id": "123456"}}},
        "binding": {"provider": PROVIDER_ID,
                    "capability": TOOL_SPECS[action].capability,
                    "version": port.version,
                    "generation": port.generation},
        "arguments": arguments if arguments is not None else {"ref": "@s1:e1"},
        "arguments_hash": "sha256:latency-wire",
        "deadline_at": "2026-12-09T12:00:00+08:00",
    }


class LatencyWireTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pc-latency-wire-")
        self.root = self._tmp.name
        self._old = os.environ.get("PC_COMPANION_DATA_ROOT")
        os.environ["PC_COMPANION_DATA_ROOT"] = self.root
        self.ledger = os.path.join(self.root, "state", RECEIPT_SUBDIR, LEDGER_NAME)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("PC_COMPANION_DATA_ROOT", None)
        else:
            os.environ["PC_COMPANION_DATA_ROOT"] = self._old
        self._tmp.cleanup()

    # ---- 工具 ----------------------------------------------------------
    def _records(self):
        if not os.path.isfile(self.ledger):
            return []
        with open(self.ledger, "r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def _execute(self, plugin, kind="private", action="pc_click", arguments=None):
        port = PcCompanionPort(version="0.1.0", plugin=plugin)
        return port, asyncio.run(port.execute(_request(port, action, arguments, kind)))

    # ---- ① 打点 → stages 真的落盘 --------------------------------------
    def test_marked_handler_receipt_carries_stages(self):
        plugin = _FakePlugin(marked=True)
        _, result = self._execute(plugin)
        self.assertIn("result", result)
        self.assertTrue(result["result"]["ok"])
        records = self._records()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["action"], "pc_click")
        self.assertEqual(record["state"], "succeeded")
        self.assertEqual(record["effect"], "committed")
        self.assertIn("stages", record, "打点后回执行必须带 stages 字段")
        self.assertEqual(set(record["stages"]), _STAGES)
        for stage, value in record["stages"].items():
            self.assertIsInstance(value, (int, float))
            self.assertGreater(value, 0.0, stage + " 段必须是正的毫秒值")

    # ---- ② 未打点 → 旧 10 键格式 ----------------------------------------
    def test_unmarked_handler_keeps_legacy_ten_key_format(self):
        _, result = self._execute(_FakePlugin(marked=False))
        self.assertTrue(result["result"]["ok"])
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(set(records[0]), _OLD_KEYS,
                         "未打点时回执行必须逐字节保持旧 10 键格式")
        self.assertNotIn("stages", records[0])

    # ---- ③ 拒绝分支：度量不改变业务 -------------------------------------
    def test_denied_session_receipt_has_no_stages(self):
        plugin = _FakePlugin(marked=True)
        _, result = self._execute(plugin, kind="group")
        self.assertFalse(result["result"]["ok"])
        self.assertEqual(result["result"]["error"], "session_not_private")
        self.assertEqual(plugin.seen_timer_ids, [], "被拒时 handler 不应被调用")
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(set(records[0]), _OLD_KEYS)
        self.assertNotIn("stages", records[0])

    # ---- ④ handler 异常：回执不丢、已打 stages 保留 ---------------------
    def test_handler_exception_still_persists_receipt_with_stages(self):
        _, result = self._execute(_FakePlugin(marked=True, boom=True))
        self.assertFalse(result["result"]["ok"])
        self.assertEqual(result["result"]["error"], "tool_failed")
        self.assertTrue(result["operation_id"])
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]["ok"])
        self.assertIn("stages", records[0], "异常前已打的段不能丢")
        self.assertEqual(set(records[0]["stages"]), _STAGES)

    # ---- ⑤ contextvar 生命周期 ------------------------------------------
    def test_contextvar_restored_and_marks_outside_are_noop(self):
        self.assertIsNone(latency.current())
        self.assertIsNone(latency.mark("capture"))
        self.assertIsNone(latency.record_ms("act", 1.0))
        self._execute(_FakePlugin(marked=True))
        self.assertIsNone(latency.current(), "execute 结束后 contextvar 必须还原")

    # ---- ⑥ 并发互不串扰 --------------------------------------------------
    def test_concurrent_executes_use_separate_timers(self):
        p1, p2 = _FakePlugin(marked=True), _FakePlugin(marked=True)
        port1 = PcCompanionPort(version="0.1.0", plugin=p1)
        port2 = PcCompanionPort(version="0.1.0", plugin=p2)

        async def _both():
            return await asyncio.gather(
                port1.execute(_request(port1)),
                port2.execute(_request(port2)),
            )

        results = asyncio.run(_both())
        self.assertEqual(len(results), 2)
        self.assertNotEqual(p1.seen_timer_ids, [])
        self.assertNotEqual(p2.seen_timer_ids, [])
        self.assertIsNotNone(p1.seen_timer_ids[0])
        self.assertNotEqual(p1.seen_timer_ids[0], p2.seen_timer_ids[0],
                            "两次并发分发必须是两个独立 StageTimer")
        records = self._records()
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertEqual(set(record["stages"]), _STAGES)

    # ---- ⑦ summarize 在测试收据上出 p50/p95 ----------------------------
    def test_summarize_aggregates_test_receipts(self):
        for _ in range(5):
            self._execute(_FakePlugin(marked=True))
        summary = latency.summarize(path=self.ledger)
        self.assertEqual(summary["total_receipts_with_stages"], 5)
        self.assertIn("pc_click", summary["actions"])
        per_stage = summary["actions"]["pc_click"]
        for stage in latency.STAGES:
            self.assertIn(stage, per_stage)
            self.assertEqual(per_stage[stage]["count"], 5)
            self.assertGreater(per_stage[stage]["p50_ms"], 0.0)
            self.assertGreaterEqual(per_stage[stage]["p95_ms"], per_stage[stage]["p50_ms"])


if __name__ == "__main__":
    unittest.main()

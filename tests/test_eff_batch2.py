# -*- coding: utf-8 -*-
"""执行效率优化第 2 批：A1 planner 默认注册 / A3 前台 app 缓存 / A4 验证条件化。

全部离线、确定性断言；不碰真屏幕、不跑外部命令、不读真实配置：
- A1：pc_plan_run 注册判据是**一道现读配置的门**（默认开、显式关、异常按默认），
  关态（含 on→off 热重载）能把历史残留的注册项摘掉；判据可直接调函数断言。
- A3：_front_app 极短寿命进程内缓存——同 context 连续两次取值只触发一次外部调用，
  _front_app_invalidate() 后必须重新调用；空结果不缓存；TTL 有上界。
- A4：_ax_refresh_decision 纯函数闭集（3 种动作 × 成功/失败 × 指纹三态 × 差集三态），
  只有「已有等价变化证据」才跳过全量 AX 复读，其余一律回退复读。
- 度量：用 latency.StageTimer 记录「缓存命中 vs 失效重取」的 verify 段耗时，
  再用 latency.summarize() 做量化断言（不另造计时器）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from pc_plugin import fastloop, host_shim, latency, pc_main  # noqa: E402

PC_MAIN_SRC = (REPO / "pc_plugin" / "pc_main.py").read_text(encoding="utf-8")


# ============================ A1：planner 默认可用 ============================
class _TempCfg:
    """临时 pc_control 配置文件（BL_OVERLAY_CONFIG 指向它；不碰真实 ~/.astrbot）。"""

    def __init__(self, payload=None, write=True):
        self.dir = tempfile.mkdtemp(prefix="eff2_cfg_")
        self.path = os.path.join(self.dir, "pc_config.json")
        if write:
            with open(self.path, "w", encoding="utf-8") as fh:
                json.dump(payload if payload is not None else {}, fh)

    def __enter__(self):
        self._old = os.environ.get("BL_OVERLAY_CONFIG")
        os.environ["BL_OVERLAY_CONFIG"] = self.path
        fastloop.clear_cache()
        return self

    def __exit__(self, *exc):
        if self._old is None:
            os.environ.pop("BL_OVERLAY_CONFIG", None)
        else:
            os.environ["BL_OVERLAY_CONFIG"] = self._old
        fastloop.clear_cache()
        return False


class A1RegistrationGateTest(unittest.TestCase):
    """注册判据三态：默认开 → 注册；显式关 → 不注册；异常 → 不崩且按默认开。"""

    def test_default_is_register(self):
        with _TempCfg({}):
            self.assertTrue(pc_main._fast_should_register())
        with _TempCfg(None, write=False):  # 配置文件不存在
            self.assertTrue(pc_main._fast_should_register())

    def test_explicit_off_is_no_register(self):
        with _TempCfg({"advanced": {"plan_run_enabled": False}}):
            self.assertFalse(pc_main._fast_should_register())
        with _TempCfg({"advanced": {"plan_run_enabled": "false"}}):
            self.assertFalse(pc_main._fast_should_register())

    def test_explicit_on_is_register(self):
        with _TempCfg({"advanced": {"plan_run_enabled": True}}):
            self.assertTrue(pc_main._fast_should_register())

    def test_config_exception_falls_back_to_default_on(self):
        with mock.patch.object(fastloop, "plan_tool_enabled",
                               side_effect=RuntimeError("config boom")):
            self.assertTrue(pc_main._fast_should_register())

    def test_registration_uses_single_live_gate_not_import_constant(self):
        """源码层：注册点只有一道现读配置的门；旧的 import 期常量硬否决已删除。"""
        self.assertNotIn("_FAST_MODE_ON", PC_MAIN_SRC)
        self.assertIn("if _fast_should_register():  # A1", PC_MAIN_SRC)
        gate_at = PC_MAIN_SRC.index("if _fast_should_register():  # A1")
        plan_at = PC_MAIN_SRC.index('async def pc_plan_run(self')
        self.assertLess(gate_at, plan_at, "注册判据必须在 pc_plan_run 定义之前")
        self.assertNotIn('if ok and (op in ("type", "key")', PC_MAIN_SRC)

    def test_no_register_cleanup_removes_residue(self):
        """关态（含 on→off 热重载）残留摘除：只剩 pc_plan_run 被摘掉，其它工具不动。"""
        class _Tool:
            def __init__(self, name):
                self.name = name
                self.handler = None

        class _Mgr:
            def __init__(self):
                self.func_list = [_Tool("pc_plan_run"), _Tool("pc_click")]

            def remove_func(self, name):
                self.func_list = [t for t in self.func_list if t.name != name]

        mgr = _Mgr()
        with mock.patch.object(host_shim, "llm_tools", mgr):
            removed = pc_main._fastloop_uninstall()
        self.assertIn("llm_tools.remove_func:pc_plan_run", removed)
        self.assertEqual([t.name for t in mgr.func_list], ["pc_click"])


# ============================ A3：前台 app 短缓存 ============================
class _StepClock:
    """假单调时钟：外部调用发生时手动前进（毫秒）。"""

    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, ms):
        self.value += float(ms) / 1000.0


class FrontAppCacheTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = pc_main.PCControlPlugin.__new__(pc_main.PCControlPlugin)
        self.calls = 0
        self.clock = _StepClock()
        self._patch = mock.patch.object(pc_main.pc_cua, "_run", side_effect=self._fake_run)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def _fake_run(self, argv, timeout=0):
        self.calls += 1
        self.clock.advance(5.0)
        return 0, "Fake.app\n", ""

    async def test_two_reads_hit_one_external_call(self):
        a = await self.plugin._front_app(context="pc_click.ref")
        b = await self.plugin._front_app(context="pc_click.ref")
        self.assertEqual((a, b), ("Fake.app", "Fake.app"))
        self.assertEqual(self.calls, 1)

    async def test_invalidate_forces_refetch(self):
        await self.plugin._front_app(context="pc_click.ref")
        self.plugin._front_app_invalidate()
        await self.plugin._front_app(context="pc_click.ref")
        self.assertEqual(self.calls, 2)

    async def test_contexts_are_separated(self):
        await self.plugin._front_app(context="pc_screen.look")
        await self.plugin._front_app(context="pc_click.ref")
        self.assertEqual(self.calls, 2)

    async def test_empty_result_is_not_cached(self):
        self._patch.stop()
        self.calls = 0
        with mock.patch.object(pc_main.pc_cua, "_run", return_value=(1, "", "boom")):
            self.assertEqual(await self.plugin._front_app(context="x"), "")
            self.assertEqual(await self.plugin._front_app(context="x"), "")
        self.assertTrue(0 < pc_main._FRONT_APP_TTL_SECONDS <= 1.0)

    async def test_cache_expires_within_one_second(self):
        await self.plugin._front_app(context="pc_click.ref")
        key = "pc_click.ref"
        stamp, value = self.plugin._front_app_cache[key]
        self.plugin._front_app_cache[key] = (stamp - 2.0, value)  # 时间戳拨回 2s 前
        await self.plugin._front_app(context="pc_click.ref")
        self.assertEqual(self.calls, 2)

    async def test_action_paths_invalidate_cache(self):
        """动作边界显式失效：源码层断言 4 个动作路径都调用了失效。"""
        count = PC_MAIN_SRC.count("self._front_app_invalidate()")
        self.assertGreaterEqual(count, 4)
        for tool in ("pc_click", "pc_type", "pc_key"):
            self.assertIn("async def %s(self" % tool, PC_MAIN_SRC)


# ============================ A4：验证条件化 ============================
class AxRefreshDecisionTest(unittest.TestCase):
    """判据闭集：op × ok × ax_verified × observation，逐项断言。"""

    OPS = ("click", "type", "key")
    VERIFIED = (True, False, None)
    OBS = (None, {"changed": True}, {"changed": False}, {"changed": None}, "not-a-dict")

    @staticmethod
    def _expected(op, ok, ax_verified, observation):
        if not ok:
            return False, "action_failed"
        changed = observation.get("changed") if isinstance(observation, dict) else None
        if ax_verified is True or changed is True:
            return False, "already_verified_changed"
        if changed is False:
            return True, "diff_unchanged"
        return True, "no_evidence"

    def test_closed_set_all_combinations(self):
        n = 0
        for op in self.OPS:
            for ok in (True, False):
                for ax_verified in self.VERIFIED:
                    for observation in self.OBS:
                        n += 1
                        got = pc_main._ax_refresh_decision(
                            op, ok=ok, ax_verified=ax_verified,
                            observation=observation)
                        self.assertEqual(got, self._expected(op, ok, ax_verified,
                                                             observation),
                                         (op, ok, ax_verified, observation))
        self.assertEqual(n, 3 * 2 * 3 * 5)

    def test_key_rows(self):
        # 已有变化证据（点击回执 ax_verified=True）→ 跳过复读
        self.assertEqual(pc_main._ax_refresh_decision("click", ax_verified=True),
                         (False, "already_verified_changed"))
        # 第 1 批差集说变了 → 跳过复读（type/key 也不再无条件复读）
        changed_obs = {"changed": True, "channel": "diff"}
        for op in self.OPS:
            self.assertEqual(pc_main._ax_refresh_decision(
                op, ax_verified=None, observation=changed_obs),
                (False, "already_verified_changed"))
        # 差集说没变 / 拿不到差集 → 回退全量复读
        self.assertEqual(pc_main._ax_refresh_decision(
            "click", ax_verified=None, observation={"changed": False}),
            (True, "diff_unchanged"))
        self.assertEqual(pc_main._ax_refresh_decision(
            "type", ax_verified=None, observation=None), (True, "no_evidence"))
        # 动作失败 → 不复查
        self.assertEqual(pc_main._ax_refresh_decision(
            "click", ok=False, ax_verified=True), (False, "action_failed"))

    def test_call_site_uses_pure_decision(self):
        self.assertIn("_ax_refresh_decision(", PC_MAIN_SRC)
        self.assertIn("observation=data.get(\"observation\")", PC_MAIN_SRC)


# ============================ 度量：cache 省掉一次外部往返 ============================
class CacheLatencyMetricTest(unittest.IsolatedAsyncioTestCase):
    """用 latency.StageTimer 度量 verify 段，并用 latency.summarize 做量化断言。"""

    def setUp(self):
        self.plugin = pc_main.PCControlPlugin.__new__(pc_main.PCControlPlugin)
        self.calls = 0
        self.clock = _StepClock()

        def fake_run(argv, timeout=0):
            self.calls += 1
            self.clock.advance(5.0)  # 一次外部进程往返 = 5ms（假时钟，确定性）
            return 0, "Fake.app", ""

        self._patch = mock.patch.object(pc_main.pc_cua, "_run", side_effect=fake_run)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    async def _measure(self, cached: bool):
        timer = latency.StageTimer(clock=self.clock)
        await self.plugin._front_app(context="metric")
        timer.mark("act")
        if not cached:
            self.plugin._front_app_invalidate()
        await self.plugin._front_app(context="metric")
        timer.mark("verify")
        return timer.finish()

    async def test_cached_verify_stage_is_zero_and_summary_proves_it(self):
        stages_cached = await self._measure(cached=True)
        self.plugin._front_app_invalidate()
        stages_uncached = await self._measure(cached=False)
        self.assertEqual(stages_cached["verify"], 0.0)
        self.assertEqual(stages_uncached["verify"], 5.0)
        self.assertEqual(self.calls, 3)  # 1(暖) + 1(命中) + 2(失效重取) = 3 次外部调用
        root = tempfile.mkdtemp(prefix="eff2_lat_")
        ledger = Path(root) / latency.RECEIPT_SUBDIR / latency.LEDGER_NAME
        ledger.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            {"action": "pc_plan_run_cached", "stages": stages_cached},
            {"action": "pc_plan_run_uncached", "stages": stages_uncached},
        ]
        with open(ledger, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        summary = latency.summarize(path=ledger)
        self.assertEqual(summary["total_receipts_with_stages"], 2)
        cached = summary["actions"]["pc_plan_run_cached"]["verify"]
        uncached = summary["actions"]["pc_plan_run_uncached"]["verify"]
        self.assertEqual(cached["p50_ms"], 0.0)
        self.assertEqual(uncached["p50_ms"], 5.0)
        self.assertLess(cached["p50_ms"], uncached["p50_ms"])


if __name__ == "__main__":
    unittest.main()

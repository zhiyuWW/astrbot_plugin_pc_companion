# -*- coding: utf-8 -*-
"""32b：经验注入接线 + 成本回流 + 宏回放 stale/授权防护自检（纯离线）。

覆盖硬要求：注入行单行 ≤100 字、空串零注入、取提示失败 fail-open；
episode 成本回流同 flow 同轮只记一次；宏回放指纹不一致判 stale 且零注入并记 n_fail；
宏回放每步仍过授权闸（假 gate 验证被调用，拒绝时零注入）。
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from pc_plugin import capability_hint, flow_run, path_stats

BODY = "流程经验·微信（rev1，成功0/失败0，更新 2026-01-01）\n步骤1 点击「进入微信」\n"
KEY = "pc_flow:微信/进入微信"


def _event(umo="u1"):
    return SimpleNamespace(unified_msg_origin=umo)


class _FlowModule:
    """flow_kb 替身：只实现本期接线用到的读写。"""

    def __init__(self, hint="", meta=None):
        self.hint = hint
        self.meta = meta or {}
        self.calls = []

    def best_path_hint(self, key):
        if isinstance(self.hint, Exception):
            raise self.hint
        return self.hint

    def read_meta(self, key):
        return self.meta

    def record_path(self, key, **kwargs):
        self.calls.append((key, kwargs))
        return {}


def _flow(hint=""):
    return {"key": KEY, "title": "微信", "rev": 1, "steps": [{"label": "点击「进入微信」"}],
            "states": []}, _FlowModule(hint)


class InjectionTest(unittest.TestCase):
    def test_line_is_single_line_and_at_most_100_chars(self):
        flow, module = _flow("【首选】微信→宏回放 进入微信（成功3，成本1.0；别读屏）\n第二行")
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module):
            line = capability_hint._best_path_line(KEY)
        self.assertNotIn("\n", line)
        self.assertLessEqual(len(line), 100)
        self.assertIn("【首选】", line)
        long_line = "【首选】" + "很长的提示" * 40
        module.hint = long_line
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module):
            self.assertLessEqual(len(capability_hint._best_path_line(KEY)), 100)

    def test_empty_hint_injects_nothing(self):
        flow, module = _flow("")
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module):
            text = capability_hint._flow_hint(flow, KEY)
        self.assertNotIn("【首选】", text)
        self.assertNotIn("首选路径", text)
        _, module2 = _flow("【首选】微信→宏回放 进入微信（成功3，成本1.0；别读屏）")
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module2):
            text2 = capability_hint._flow_hint(flow, KEY)
        self.assertIn("【首选】", text2)
        self.assertGreater(len(text2), len(text))  # 只有确有经验才多 token

    def test_hint_failure_is_fail_open(self):
        flow, module = _flow(RuntimeError("kb 挂了"))
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module):
            self.assertEqual(capability_hint._best_path_line(KEY), "")
            text = capability_hint._flow_hint(flow, KEY)
        self.assertNotIn("【首选】", text)

    def test_flow_hint_stays_within_max_chars(self):
        flow, module = _flow("【首选】" + "x" * 96)
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module):
            text = capability_hint._flow_hint(flow, KEY)
        self.assertLessEqual(len(text), capability_hint.MAX_CHARS)
        self.assertIn("【首选】", text)  # 有经验时优先保留这一行


class CostFeedbackTest(unittest.TestCase):
    def setUp(self):
        capability_hint._EP_DONE.clear()
        capability_hint._FLOW_STATE.clear()

    def test_macro_replay_recorded_once_per_round(self):
        module = _FlowModule()
        event = _event("umo-cost")
        capability_hint._state("umo-cost")["round"] = "r7"
        result = {"ok": True, "ms": 42.0, "dry_run": False, "failed_at": "", "fp": {"flow_rev": 1}}
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module), \
                mock.patch.object(capability_hint, "_stats_mod", lambda: path_stats):
            self.assertTrue(capability_hint.record_flow_run(None, event, KEY, result))
            self.assertFalse(capability_hint.record_flow_run(None, event, KEY, result),
                             "同一 flow 同一轮第二次必须被去重")
        self.assertEqual(len(module.calls), 1)
        _key, kwargs = module.calls[0]
        self.assertTrue(kwargs["ok"])
        self.assertIsNotNone(kwargs["cost"], "宏回放的 ms 已知，CU 不应是 None")
        self.assertEqual(kwargs["fp"], {"flow_rev": 1})

    def test_stepwise_episode_recorded_once(self):
        module = _FlowModule()
        state = capability_hint._state("umo-step")
        state["round"] = "r1"
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module), \
                mock.patch.object(capability_hint, "_stats_mod", lambda: path_stats):
            capability_hint._note_episode(state, KEY, "pc_screen", {"action": "look"},
                                           {"ok": True}, True)
            capability_hint._note_episode(state, KEY, "pc_click", {}, {"ok": False}, False)
            capability_hint._flush_episode(state)
            capability_hint._flush_episode(state)  # 已结算：不得重复写
        self.assertEqual(len(module.calls), 1)
        _key, kwargs = module.calls[0]
        self.assertFalse(kwargs["ok"], "本轮有一次工具失败 → episode 也应记失败")
        self.assertIsNotNone(kwargs["cost"])
        self.assertEqual(kwargs["fail_code"], "pc_click_fail")

    def test_dry_run_is_not_an_episode(self):
        module = _FlowModule()
        with mock.patch.object(capability_hint, "_flow_mod", lambda: module), \
                mock.patch.object(capability_hint, "_stats_mod", lambda: path_stats):
            out = capability_hint.record_flow_run(None, _event("umo-dry"), KEY,
                                                  {"ok": True, "dry_run": True})
        self.assertFalse(out)
        self.assertEqual(module.calls, [])


def _deps():
    """flow_run 生产依赖替身（零真实注入）：记录动作调用次数供断言。"""
    stats = {"click": 0, "key": 0, "type": 0, "hash": 0}

    def find(name):
        return {"ok": True, "total": 1, "matches": [{"ref": "r1", "role": "Button"}]}

    def bounds(ref):
        return {"ok": True, "x": 10, "y": 10, "width": 100, "height": 40}

    def click(x, y, button="left", clicks=1):
        stats["click"] += 1
        return True, "", 0.5

    def key(combo):
        stats["key"] += 1
        return True, "", 0.5

    def key_fallback(combo):
        return True, ""

    def hash_region(x, y, w, h):
        stats["hash"] += 1
        return stats["hash"]  # 每次都变 → wait_until 立即判「画面变了」

    flow = {"ok": True, "key": KEY, "app": "微信", "rev": 1, "body": BODY,
            "steps": [], "notes": [], "names": []}
    return {"open_flow": lambda app, name="": flow, "front_app": lambda: "微信",
            "find": find, "bounds": bounds, "click": click, "key": key,
            "key_fallback": key_fallback,
            "ax_click": lambda ref, button="left", clicks=1: {"ok": True},
            "ax_type": lambda ref, text: {"ok": True},
            "hash": hash_region, "backends": lambda: {"hash": "test", "inject": "native"},
            "vars": {}}, stats


class MacroReplaySafetyTest(unittest.TestCase):
    def test_stale_fingerprint_aborts_before_any_injection(self):
        deps, stats = _deps()
        result = flow_run.run(KEY, None, False, 800, deps, None, None,
                              {"flow_rev": 999})
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_at"], "stale_fp")
        self.assertEqual(stats["click"], 0, "stale 判定后必须零注入")
        self.assertIn("flow_rev", result["diff"]["keys"])

    def test_matching_or_unknown_fingerprint_does_not_block(self):
        deps, stats = _deps()
        ok = flow_run.run(KEY, None, False, 800, deps, None, None,
                          {"flow_rev": 1, "app_version": None})
        self.assertTrue(ok["ok"])
        self.assertEqual(stats["click"], 1)
        self.assertEqual(ok["fp"]["flow_rev"], 1)
        self.assertIsNone(ok["fp"]["app_version"], "拿不到的指纹写 None，不臆造")

    def test_gate_denied_blocks_injection(self):
        deps, stats = _deps()
        calls = []

        def fake_gate(step):
            calls.append(step.get("action"))
            return "未授权：本轮没有 pc 授权记录"

        result = flow_run.run(KEY, None, False, 800, deps, None, fake_gate, None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_at"], "unauthorized")
        self.assertEqual(calls, ["click"], "宏回放每一步都必须过授权闸")
        self.assertEqual(stats["click"], 0, "未授权动作不得注入")

    def test_gate_allowed_still_runs_replay(self):
        deps, stats = _deps()
        calls = []

        def fake_gate(step):
            calls.append(flow_run.tool_for_action(step.get("action")))
            return ""

        result = flow_run.run(KEY, None, False, 800, deps, None, fake_gate, None)
        self.assertTrue(result["ok"])
        self.assertEqual(calls, ["pc_click"])
        self.assertEqual(stats["click"], 1)


class FingerprintHelpersTest(unittest.TestCase):
    def test_unavailable_fields_are_none_and_not_stale(self):
        data = {"rev": 3, "body": BODY}
        fp = flow_run.fingerprint(data, front_app="微信", screen={},
                                  app_version=None)
        self.assertIsNone(fp["screen"])
        self.assertIsNone(fp["app_version"])
        self.assertEqual(fp["flow_rev"], 3)
        stale, diff = flow_run.stale_fingerprint({"flow_rev": 3, "app_version": None}, fp)
        self.assertFalse(stale)
        self.assertEqual(diff["keys"], [])

    def test_changed_steps_or_screen_is_stale(self):
        base = flow_run.fingerprint({"rev": 1, "body": BODY}, front_app="微信")
        moved = flow_run.fingerprint({"rev": 1, "body": BODY}, front_app="微信",
                                     screen={"size": [100.0, 100.0], "scale": 2.0,
                                             "displays": 1})
        stale, diff = flow_run.stale_fingerprint(base, moved)
        self.assertTrue(stale)
        self.assertIn("screen", diff["keys"])
        stale2, diff2 = flow_run.stale_fingerprint(
            base, flow_run.fingerprint({"rev": 1, "body": BODY + "步骤2 点击「确定」\n"},
                                       front_app="微信"))
        self.assertTrue(stale2)
        self.assertIn("steps_sig", diff2["keys"])

    def test_action_to_tool_mapping(self):
        self.assertEqual(flow_run.tool_for_action("click"), "pc_click")
        self.assertEqual(flow_run.tool_for_action("type"), "pc_type")
        self.assertEqual(flow_run.tool_for_action("key"), "pc_key")
        self.assertEqual(flow_run.tool_for_action("unknown"), "")


if __name__ == "__main__":
    unittest.main()

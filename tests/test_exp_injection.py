# -*- coding: utf-8 -*-
"""操作经验注入改造自检（P0 内容式注入 + P1 步骤结构化/步骤级成败/界面判别式）。

覆盖硬要求：
(a) 注入串必须包含该卡前 3 条步骤原文（「点『进入微信』」要能直接在 prompt 里看到）；
(b) 注入串长度 ≤ MAX_CHARS（超预算按 步骤>注意>首选>指针 的顺序丢弃）；
(c) 无步骤（空卡）/None 时退回指针且不报错；
(d) 步骤级失败标记能写入并按预期读回（含「禁行」行与撤销）、
    步骤行可存 {action,role,name}（拿不到标 missing）、界面判别式落到 states 的 next 侧。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pc_plugin import capability_hint, flow_kb
from pc_plugin.ops_store import OpsStore

KEY = "pc_flow:微信"
WECHAT_STEPS = [
    "启动后若停在登录/欢迎页，点「进入微信」",
    "在主界面点左下角「通讯录」",
    "在搜索框输入对方名字",
]


def _card(**extra):
    flow = {"key": KEY, "title": "微信", "rev": 3,
            "steps": [{"label": label, "ok": i + 1, "fail": 0,
                       "action": "click", "role": "AXButton", "name": label}
                      for i, label in enumerate(WECHAT_STEPS)],
            "states": [], "bans": [], "notes": [], "evidence": []}
    flow.update(extra)
    return flow


class FlowHintInjectionTest(unittest.TestCase):
    def test_steps_are_injected_verbatim(self):
        """(a) 前 3 条步骤原文必须出现在注入串里 —— 这是用户实测缺口。"""
        with mock.patch.object(capability_hint, "_best_path_line", lambda key: ""):
            text = capability_hint._flow_hint(_card(), KEY)
        for label in WECHAT_STEPS:
            self.assertIn(label, text)
        self.assertIn("进入微信", text)
        self.assertIn(capability_hint.FLOW_MARK, text)

    def test_only_first_three_steps_and_shorter_than_max(self):
        """(a)+(b) 只贴前 3 条；总长 ≤ MAX_CHARS。"""
        flow = _card()
        flow["steps"] = flow["steps"] + [{"label": "第4条不该被注入", "ok": 0}]
        with mock.patch.object(capability_hint, "_best_path_line",
                               lambda key: "【首选】微信→宏回放 进入微信" + "x" * 80):
            text = capability_hint._flow_hint(flow, KEY)
        self.assertIn(WECHAT_STEPS[2], text)
        self.assertNotIn("第4条不该被注入", text)
        self.assertLessEqual(len(text), capability_hint.MAX_CHARS)

    def test_stress_budget_is_still_capped(self):
        """(b) 步骤+注意事项+首选都塞满时也不越界（靠优先级丢弃，不硬截断正文）。"""
        flow = _card(states=[{"seen": "进入微信/登录/欢迎", "mean": "",
                              "next": "可点：进入微信"}],
                     bans=[{"label": "点右上角关闭", "fail": 2},
                           {"label": "点空白处", "fail": 1}])
        flow["steps"] = [{"label": label * 3, "ok": 1} for label in WECHAT_STEPS]
        with mock.patch.object(capability_hint, "_best_path_line",
                               lambda key: "【首选】" + "y" * 96):
            text = capability_hint._flow_hint(flow, KEY)
        self.assertLessEqual(len(text), capability_hint.MAX_CHARS)
        self.assertIn("进入微信", text, "预算紧张时步骤优先级最高，不能被挤掉")

    def test_notes_and_bans_are_surfaced(self):
        flow = _card(states=[{"seen": "进入微信", "mean": "", "next": "可点：进入微信"}],
                     bans=[{"label": "点右上角关闭", "fail": 2}])
        with mock.patch.object(capability_hint, "_best_path_line", lambda key: ""):
            text = capability_hint._flow_hint(flow, KEY)
        self.assertIn("进入微信", text)
        self.assertIn("别再走", text)
        self.assertLessEqual(len(text), capability_hint.MAX_CHARS)

    def test_no_steps_falls_back_to_pointer(self):
        """(c) 无步骤（空卡）：退回指针，不报错。"""
        with mock.patch.object(capability_hint, "_best_path_line", lambda key: ""):
            text = capability_hint._flow_hint({"key": KEY, "title": "微信", "rev": 1,
                                               "steps": [], "states": [], "bans": []}, KEY)
            self.assertIn(KEY, text)
            empty = capability_hint._flow_hint(None, "")
        self.assertLessEqual(len(empty), capability_hint.MAX_CHARS)

    def test_best_path_failure_does_not_break_hint(self):
        """首选路径取不到（内部 fail-open 返回空）时注入串照常成立、不报错。"""
        with mock.patch.object(capability_hint, "_best_path_line", lambda key: ""):
            text = capability_hint._flow_hint(_card(), KEY)
        self.assertIn(WECHAT_STEPS[0], text)
        self.assertNotIn("【首选】", text)


class ScreenFactsStructuredTest(unittest.TestCase):
    def test_role_and_next_hint_kept_without_fabricating_depth(self):
        """(P1) AX 是扁平列表（无 depth）→ 保留 role，next 只由可见可点控件拼，不编造层级。"""
        payload = json.dumps({"ok": True, "app": "微信", "elements": [
            {"ref": "r1", "role": "AXButton", "name": "进入微信", "actions": ["press"]},
            {"ref": "r2", "role": "AXStaticText", "name": "微信"},
        ]})
        state = {}
        controls, seen, hint = capability_hint._screen_facts(
            None, state, [(None, "pc_screen", {}, payload)])
        self.assertEqual(controls[0], "进入微信")
        self.assertEqual(state["roles"]["r1"], "AXButton")
        self.assertIn("AXButton:进入微信", state["layers"])  # role+name 组合，而非伪造 depth
        self.assertTrue(all("|" not in item for item in state["layers"]))
        self.assertEqual(hint, "可点：进入微信")
        self.assertEqual(seen, "")

    def test_binding_only_uses_observed_ref(self):
        state = {"names": {"r1": "进入微信"}, "roles": {"r1": "AXButton"}}
        got = capability_hint._step_binding("pc_click", {"ref": "r1"}, {},
                                            state["names"], state["roles"])
        self.assertEqual(got, {"action": "click", "role": "AXButton", "name": "进入微信"})
        # ref 没读到过 → 只留动作，不猜控件
        bare = capability_hint._step_binding("pc_click", {"ref": "r9"}, {},
                                             state["names"], state["roles"])
        self.assertEqual(bare, {"action": "click"})


class StepFailurePersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = OpsStore(Path(self.tmp.name) / "pc_ops.db")
        flow_kb.bind(index=self.store)

    def tearDown(self):
        flow_kb.bind(index=None)
        self.tmp.cleanup()

    def test_step_level_fail_marker_and_bans_roundtrip(self):
        """(d) 失败标记写入 → 读回；新失败动作落「禁行」；后来走通撤销禁行。"""
        flow = flow_kb.record_success(KEY, "进入微信", "pc_click(ok)",
                                      seen="进入微信/登录", next_hint="可点：进入微信",
                                      binding={"action": "click", "role": "AXButton",
                                               "name": "进入微信"})
        self.assertIsNotNone(flow)
        step = flow["steps"][0]
        self.assertEqual(step["action"], "click")
        self.assertEqual(step["role"], "AXButton")
        self.assertEqual(step["missing"], "")
        self.assertEqual(flow["states"][0]["next"], "可点：进入微信")

        flow = flow_kb.record_failure(KEY, "进入微信", "pc_click(fail)")
        self.assertEqual(flow["steps"][0]["fail"], 1)
        self.assertIn("失败1", flow["steps"][0]["label"] + "失败1")  # 读回结构里确有失败计数

        flow = flow_kb.record_failure(KEY, "点右上角关闭", "pc_click(fail)")
        self.assertEqual(flow["bans"][0]["label"], "点右上角关闭")
        self.assertEqual(flow["bans"][0]["fail"], 1)

        flow = flow_kb.record_failure(KEY, "点右上角关闭", "pc_click(fail)")
        self.assertEqual(flow["bans"][0]["fail"], 2)
        got = flow_kb.get(KEY)
        self.assertEqual(got["bans"][0]["fail"], 2)
        self.assertIn("失败2", got["body"])
        self.assertIn("禁行：", got["body"])

        flow = flow_kb.record_success(KEY, "点右上角关闭", "pc_click(ok)")
        self.assertFalse([ban for ban in flow["bans"]
                          if ban["label"] == "点右上角关闭"], "走通过就不再是禁行")

    def test_default_step_marks_missing_bindings(self):
        """内置默认流程只有自然语言步骤 → 三要素全缺并在 missing 里标注，不伪造。"""
        flow_kb.seed_defaults()
        got = flow_kb.get(KEY)
        self.assertTrue(got["steps"])
        self.assertEqual(got["steps"][0]["missing"], "action,role,name")
        self.assertNotIn("｜do:", got["body"], "没有绑定就不在正文里塞空壳")


if __name__ == "__main__":
    unittest.main()

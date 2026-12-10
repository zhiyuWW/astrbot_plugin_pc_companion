"""safety.continuous_run 开关（P5-a）：连续执行 vs 「做一件问一件」。

真机日志模式摘要（~/.astrbot/logs/backend.log）：
  21:23:58.173 pc_auth_turn source=none（用户明确说「帮我打开腾讯会议，新建一个快速会议，
    然后打开QQ音乐放一首歌。」仍判未授权）
  21:24:13.289 pc_confirm_ask why=persona_first → pc_confirm_defer
  21:24:13.289 pc_l15_gate deny tool=pc_click gate=asked_deferred
  → 模型收到 continue_run._DENY_ASKED（"先确认…这条之后不要再调用任何动作工具"）
  → 21:24:20 她停下问「我打算直接点快速会议…这样可以吗？」
开关打开（默认）时上面这条路径必须放行；关闭时恢复旧的 deny+ask 行为。
"""

from __future__ import annotations

import asyncio
import json
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from pc_plugin import capability_hint, cfg, continue_run

REPO_ROOT = Path(__file__).resolve().parent.parent


def _schema_leaf_keys(node, prefix: str = "") -> set:
    """_conf_schema.json 的叶子键（带 type+default），去掉分组用的 items 层。"""
    out = set()
    if isinstance(node, dict):
        if "type" in node and "default" in node:
            return {prefix}
        for key, value in node.items():
            child = prefix + "." + key if prefix else key
            out |= _schema_leaf_keys(value, child)
    return out


class SchemaParityTest(unittest.TestCase):
    """新键必须同时出现在 schema 与 cfg.DEFAULTS，且两边键集合严格 1:1。"""

    def test_schema_leaf_set_equals_defaults(self):
        data = json.loads((REPO_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        leaves = {k.replace(".items", "") for k in _schema_leaf_keys(data)}
        self.assertEqual(leaves, set(cfg.DEFAULTS))
        self.assertIn("safety.continuous_run", leaves)
        # 删旧扁平键兼容层后（2026-12-10）：去掉 remote.link_send_mode /
        # remote.link_warmup_seconds / screen.element_control_enabled / task.continue.* 共 12 个
        # 零读取点键（65 → 53）。
        self.assertEqual(len(leaves), 51)


class DefaultSwitchTest(unittest.TestCase):
    def tearDown(self):
        cfg.reset()

    def test_default_is_continuous(self):
        cfg.reset()
        self.assertIs(cfg.get("safety.continuous_run"), True)
        self.assertTrue(continue_run.continuous_run_enabled())
        self.assertTrue(capability_hint.continuous_run_enabled())


class HintTextTest(unittest.TestCase):
    """注入文本两态：开=一次做完约束；关=旧口径。"""

    def tearDown(self):
        cfg.reset()

    def test_continuous_hint_text(self):
        cfg.reset()
        hint = capability_hint.pc_hint_minimal()
        self.assertIn("一次把当前任务做完", hint)
        self.assertIn("中途不要为了确认而停下", hint)
        self.assertIn("不可逆", hint)
        self.assertNotIn("每次都要问", hint)

    def test_legacy_hint_text(self):
        cfg.reset()
        cfg.set("safety.continuous_run", False)
        hint = capability_hint.pc_hint_minimal()
        self.assertNotIn("一次把当前任务做完", hint)
        self.assertNotIn("中途不要为了确认而停下", hint)
        self.assertIn("用一句普通话说明并等回复", hint)


class _FakeAuth:
    """最小 task_auth 替身：只覆盖 l15_action_gate 会调到的接口。"""

    READONLY_TOOLS = frozenset({"pc_sysinfo", "pc_doctor", "pc_screen"})

    def __init__(self, word: str = "打开"):
        self.rec = {"source": "none", "candidate": "explicit", "word": word,
                    "understanding": "帮我打开腾讯会议", "ts": time.time()}
        self.ask_calls = 0
        self.seed_calls = 0

    def auth_state(self, umo, **kw):
        return {}

    def candidate_state(self, umo, **kw):
        return dict(self.rec) if self.rec.get("word") else {}

    def pending_state(self, umo, **kw):
        return {}

    def begin_confirm(self, umo, **kw):
        return dict(self.rec, ask_count=0)

    def ask_confirm(self, umo, **kw):
        self.ask_calls += 1
        return {"asked": True, "ask_count": 1,
                "understanding": self.rec.get("understanding") or ""}

    def seed_candidate(self, umo, understanding="", word="", **kw):
        self.seed_calls += 1
        self.rec = {"source": "none", "candidate": "model_action",
                    "word": word or "model_action",
                    "understanding": understanding, "ts": time.time()}
        return dict(self.rec)


class GateSwitchTest(unittest.TestCase):
    """判据函数两态：开=用户明确任务放行；关=仍 deny 并要求先问。"""

    def tearDown(self):
        cfg.reset()

    def _gate(self, enabled: bool, word: str = "打开"):
        cfg.reset()
        cfg.set("safety.continuous_run", enabled)
        fake = _FakeAuth(word)
        event = types.SimpleNamespace(message_id="m1",
                                      unified_msg_origin="u:1")
        asked = []

        async def _fake_ask(*a, **k):
            asked.append(1)
            return False, "persona_first"

        with mock.patch.object(continue_run, "_task_auth", lambda: fake), \
                mock.patch.object(continue_run, "_confirm_ask", _fake_ask):
            text = asyncio.run(continue_run.l15_action_gate(
                None, event, "u:1", "pc_click"))
        return text, fake, asked

    def test_enabled_allows_user_task(self):
        text, fake, asked = self._gate(True, word="打开")
        self.assertEqual(text, "")
        self.assertEqual(fake.ask_calls, 0)
        self.assertEqual(asked, [])

    def test_disabled_denies_and_asks(self):
        text, fake, asked = self._gate(False, word="打开")
        self.assertEqual(text, continue_run._DENY_ASKED)
        self.assertEqual(fake.ask_calls, 1)
        self.assertEqual(len(asked), 1)

    def test_enabled_still_asks_for_model_initiated(self):
        text, fake, asked = self._gate(True, word="model_action")
        self.assertEqual(text, continue_run._DENY_ASKED)
        self.assertEqual(fake.ask_calls, 1)


if __name__ == "__main__":
    unittest.main()

"""键盘可发现性回归：key_combo 解析 + 工具描述/注入提示里的快捷键导向。

背景（2026-12-10 用户反馈）：「她（陪伴插件角色）好像还不知道怎么控制键盘？
有时候不需要鼠标点，用快捷键也行」——键盘工具 pc_key 与 key_combo 早就在，缺的是
模型侧不知道该用：pc_key 描述只有 37 B、注入给她的提示只提 pc_screen/pc_click。
本测试钉住三件事，防止以后被改回去：
- key_combo 能解析大小写/多修饰键/新增的 home/end/pageup/pagedown/f1-f12，未知键明确报错；
- osascript 兜底通道的键表与原生通道 pc_native.KEYCODES 对同名键给同一个键码（两通道不漂移）；
- port.py 的 pc_key/pc_click 描述与 capability_hint 的注入文本里保留「快捷键优先」关键字。
"""

from __future__ import annotations

import unittest

from port import TOOL_SPECS
from pc_core import pc_cua, pc_native
from pc_plugin import capability_hint


class KeyComboNamedKeysTest(unittest.TestCase):
    def test_named_keys_resolve_to_key_codes(self):
        cases = {
            "enter": 36, "return": 36, "tab": 48, "esc": 53, "escape": 53,
            "space": 49, "delete": 51, "backspace": 51,
            "left": 123, "right": 124, "down": 125, "up": 126,
            "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
            "f1": 122, "f6": 97, "f12": 111,
        }
        for key, code in cases.items():
            with self.subTest(key=key):
                self.assertEqual(
                    pc_cua.key_combo(key),
                    'tell application "System Events" to key code %d' % code)

    def test_every_osascript_key_matches_native_keycode(self):
        """两条通道（原生 CGEvent / osascript 兜底）不能对同名键给不同键码。"""
        for name, code in pc_cua.KEY_CODES.items():
            with self.subTest(key=name):
                self.assertIn(name, pc_native.KEYCODES)
                self.assertEqual(pc_cua.KEY_CODES[name], pc_native.KEYCODES[name])


class KeyComboModifierTest(unittest.TestCase):
    def test_multi_modifier_combo(self):
        self.assertEqual(
            pc_cua.key_combo("cmd+shift+s"),
            'tell application "System Events" to keystroke "s"'
            ' using {command down, shift down}')

    def test_modifier_aliases_and_dedupe(self):
        expected = ('tell application "System Events" to keystroke "a"'
                    ' using {command down}')
        self.assertEqual(pc_cua.key_combo("cmd+command+a"), expected)
        self.assertEqual(pc_cua.key_combo("command+cmd+a"), expected)

    def test_modifier_names_case_insensitive(self):
        self.assertEqual(
            pc_cua.key_combo("Ctrl+Alt+a"),
            'tell application "System Events" to keystroke "a"'
            ' using {control down, option down}')

    def test_uppercase_single_letter_adds_shift(self):
        """大写单字母要和 pc_native.parse_combo 同口径：自动补 shift。"""
        self.assertEqual(
            pc_cua.key_combo("A"),
            'tell application "System Events" to keystroke "a" using {shift down}')
        self.assertEqual(
            pc_cua.key_combo("cmd+Shift+S"),
            'tell application "System Events" to keystroke "s"'
            ' using {command down, shift down}')

    def test_named_key_is_case_insensitive_and_not_shifted(self):
        self.assertEqual(pc_cua.key_combo("ENTER"),
                         'tell application "System Events" to key code 36')


class KeyComboErrorTest(unittest.TestCase):
    def test_unknown_modifier_raises(self):
        with self.assertRaises(ValueError) as ctx:
            pc_cua.key_combo("hyper+a")
        self.assertIn("不认识的修饰键", str(ctx.exception))

    def test_unknown_key_raises(self):
        with self.assertRaises(ValueError) as ctx:
            pc_cua.key_combo("没有这个键")
        self.assertIn("不认识的按键", str(ctx.exception))
        self.assertIn("home", str(ctx.exception))  # 报错要告诉她可用键名

    def test_empty_raises(self):
        with self.assertRaises(ValueError):
            pc_cua.key_combo("   ")
        with self.assertRaises(ValueError):
            pc_cua.key_combo(None)


class DiscoverabilityTest(unittest.TestCase):
    """描述与注入文本必须让模型知道「能用快捷键，且优先用」。"""

    def test_pc_key_description_lists_keys_and_preference(self):
        desc = TOOL_SPECS["pc_key"].description
        for token in ("cmd", "ctrl", "opt", "shift", "enter", "esc", "tab",
                      "space", "delete", "backspace", "方向键", "home", "end",
                      "pageup", "pagedown", "f1", "快捷键"):
            with self.subTest(token=token):
                self.assertIn(token, desc)

    def test_launch_guidance_avoids_spotlight(self):
        for hint in (capability_hint.TEXT, capability_hint.PC_HINT_MINIMAL,
                     capability_hint.PC_HINT_MINIMAL_CONTINUOUS):
            self.assertIn("不用聚焦", hint)
            self.assertIn("Dock", hint)

    def test_pc_click_description_points_at_pc_key(self):
        desc = TOOL_SPECS["pc_click"].description
        self.assertIn("pc_key", desc)
        self.assertIn("快捷键", desc)

    def test_injected_minimal_hints_prefer_keyboard(self):
        for hint in (capability_hint.PC_HINT_MINIMAL,
                     capability_hint.PC_HINT_MINIMAL_CONTINUOUS):
            with self.subTest(hint=hint[:12]):
                self.assertIn("pc_key", hint)
                self.assertIn("快捷键", hint)
                # 三档偏好必须同现且有序：快捷键 → 可见控件 → 盲点
                self.assertLess(hint.index("快捷键"), hint.index("盲点"))
                # 读屏指引不能因为加键盘偏好被挤掉（test_decision_gate 用它当注入标记）
                self.assertIn("pc_screen", hint)

    def test_panel_default_text_prefers_keyboard(self):
        text = capability_hint.TEXT
        self.assertIn("pc_key", text)
        self.assertIn("快捷键", text)
        self.assertLess(text.index("快捷键"), text.index("坐标盲点"))
        self.assertLessEqual(len(text), capability_hint.MAX_CHARS)


if __name__ == "__main__":
    unittest.main()

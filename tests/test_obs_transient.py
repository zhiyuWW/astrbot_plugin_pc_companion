"""2026-12 缺陷：变化快的界面（全屏视频 / 播放器）——观测/动作层回归。

用户真机复现的两个缺陷：
  1) B 站视频全屏后鼠标与进度条自动隐藏，她去找/点进度条 ⇒ 反复重试；
  2) QQ 音乐里答的不是正在播放那首：截屏读到了进度时间/滚动歌词/推荐位这类变化区。

验收（本文件逐条钉死 fastloop 的确定性判定；纯函数、离线、零外部进程）：
  ① 全屏视频控件不可见时走等价路径（键盘），而不是重试；
  ② 判定为「变化区」的读数被排除、稳定锚点被采用；
  ③ 一次观测多次复用（不重复读树/截图）；
  ④ 不可见判定回执含 app/mode/visible_set/chosen_path/排除理由；
  ⑤ 显式重试上限 ≤1（禁止静默连试）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from pc_plugin import fastloop  # noqa: E402

BILI = "哔哩哔哩"
SCREEN = (2560, 1440)
FULLSCREEN_WIN = {"app": BILI, "bounds": {"x": 0, "y": 0, "width": 2560, "height": 1440}}


def _els():
    """仿 B 站/播放器 AX 树：时间、推荐位、歌词、稳定标题、进度条（有 actions 与无 actions 两版）。"""
    return [
        {"ref": "@s1:e1", "role": "static_text", "name": "01:23 / 04:56"},
        {"ref": "@s1:e2", "role": "button", "name": "推荐视频"},
        {"ref": "@s1:e3", "role": "static_text", "name": "晴天 - 周杰伦"},
        {"ref": "@s1:e4", "role": "static_text", "name": "爱是你我 第 12 句歌词"},
        {"ref": "@s1:e5", "role": "slider", "name": "进度条"},
    ]


class TestWindowMode(unittest.TestCase):
    def test_1_fullscreen_by_bounds_ratio(self):
        wm = fastloop.window_mode(FULLSCREEN_WIN, SCREEN, _els())
        self.assertEqual(wm["mode"], "fullscreen")
        self.assertTrue(wm["media_app"])

    def test_2_mini_player_by_area(self):
        win = {"app": "QQ音乐", "bounds": {"x": 100, "y": 100, "width": 320, "height": 180}}
        wm = fastloop.window_mode(win, SCREEN, [])
        self.assertEqual(wm["mode"], "mini")

    def test_3_no_bounds_is_unknown_not_guess(self):
        wm = fastloop.window_mode({"app": "SomeApp"}, SCREEN, [])
        self.assertEqual(wm["mode"], "unknown")
        self.assertEqual(wm["evidence"], [])


class TestTransientEquivalentPath(unittest.TestCase):
    """① 全屏视频控件不可见 → 等价路径（键盘），不是重试。"""

    def test_1_fullscreen_hidden_timeline_uses_key(self):
        d = fastloop.transient_control_decision(
            {"name": "进度条"}, _els(), "fullscreen", app=BILI)
        self.assertFalse(d["present"])
        self.assertEqual(d["hidden_by"], "fullscreen_autohide")
        self.assertEqual(d["chosen_path"], "key")
        self.assertEqual(d["keys"], "right")
        self.assertEqual(d["retry_allowance"], 0)  # 已知模式不重试
        self.assertTrue(any(x["path"] == "click_and_retry" for x in d["excluded_paths"]))
        self.assertTrue(any(x["path"] == "wait_for_control" for x in d["excluded_paths"]))

    def test_2_present_control_still_ref_click(self):
        els = [{"ref": "@s1:e9", "role": "button", "name": "暂停播放",
                "actions": ["AXPress"]}]
        d = fastloop.transient_control_decision({"name": "播放"}, els, "fullscreen", app=BILI)
        self.assertTrue(d["present"])
        self.assertEqual(d["chosen_path"], "ref_click")
        self.assertEqual(d["retry_allowance"], 0)

    def test_3_unknown_mode_allows_only_one_explicit_retry(self):
        d = fastloop.transient_control_decision({"name": "神秘控件"}, _els(), "window", app="XApp")
        self.assertEqual(d["chosen_path"], "reobserve")
        self.assertEqual(d["retry_allowance"], fastloop.MAX_OBS_RETRIES)
        self.assertLessEqual(fastloop.MAX_OBS_RETRIES, 1)

    def test_4_click_failed_overrides_present(self):
        """树里有 actions 但点击失败 = 实际不可点击中 → 仍走等价路径。"""
        els = [{"ref": "@s1:e5", "role": "slider", "name": "进度条", "actions": ["AXPress"]}]
        d = fastloop.transient_control_decision(
            {"name": "进度条"}, els, "fullscreen", app=BILI, click_failed=True)
        self.assertEqual(d["chosen_path"], "key")
        self.assertEqual(d["keys"], "right")


class TestInvisibleReceipt(unittest.TestCase):
    """④ 回执含 app/mode/visible_set/chosen_path 与排除理由。"""

    def test_1_receipt_fields(self):
        els = _els()
        d = fastloop.transient_control_decision({"name": "进度条"}, els, "fullscreen", app=BILI)
        r = fastloop.invisible_receipt(BILI, "fullscreen", fastloop.visible_controls(els), d)
        for key in ("app", "mode", "visible_set", "chosen_path", "retry_budget",
                    "excluded_paths", "why", "next_call"):
            self.assertIn(key, r)
        self.assertEqual(r["app"], BILI)
        self.assertEqual(r["mode"], "fullscreen")
        self.assertEqual(r["chosen_path"], "key")
        self.assertEqual(r["next_call"], {"tool": "pc_key", "keys": "right"})
        self.assertEqual(r["retry_budget"], 0)
        self.assertTrue(r["visible_set"]["count"] >= 1)
        self.assertTrue(all(x.get("path") and x.get("why") for x in r["excluded_paths"]))

    def test_2_receipt_is_failure_not_fake_success(self):
        d = fastloop.transient_control_decision({"name": "进度条"}, _els(), "fullscreen", app=BILI)
        r = fastloop.invisible_receipt(BILI, "fullscreen", {"count": 0, "items": []}, d)
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], "TRANSIENT_CONTROL")


class TestStableAnchorAndVolatile(unittest.TestCase):
    """② 变化区被排除、稳定锚点被采用。"""

    def test_1_volatile_rules(self):
        self.assertIn("时间", fastloop.volatile_reason({"name": "01:23 / 04:56"}))
        self.assertIn("计数", fastloop.volatile_reason({"name": "12.3万次播放"}))
        self.assertIn("推荐", fastloop.volatile_reason({"name": "猜你喜欢"}))
        self.assertIn("列表", fastloop.volatile_reason({"role": "list", "name": "热歌榜"}))
        self.assertEqual(fastloop.volatile_reason({"name": "晴天"}), "")

    def test_2_anchor_skips_volatile_uses_main_info(self):
        a = fastloop.stable_anchor(_els(), "", "fullscreen", BILI)
        self.assertTrue(a["ok"])
        self.assertEqual(a["value"], "晴天 - 周杰伦")
        self.assertEqual(a["source"], "ax_main_info")
        excluded_names = {row["name"] for row in a["excluded"]}
        self.assertIn("01:23 / 04:56", excluded_names)
        self.assertIn("推荐视频", excluded_names)

    def test_3_window_title_anchor_wins_over_volatile(self):
        a = fastloop.stable_anchor([{"role": "static_text", "name": "01:23"}],
                                   "【教程】一次做对 - 哔哩哔哩", "fullscreen", BILI)
        self.assertEqual(a["source"], "window_title")
        self.assertEqual(a["value"], "【教程】一次做对")

    def test_4_anchor_label_takes_value(self):
        els = [{"role": "static_text", "name": "正在播放：晴天"}]
        a = fastloop.stable_anchor(els, "", "window", "QQ音乐")
        self.assertEqual(a["source"], "ax_label")
        self.assertEqual(a["value"], "晴天")

    def test_5_no_anchor_never_fabricates(self):
        a = fastloop.stable_anchor([{"role": "static_text", "name": "01:23"}], "", "window", "QQ音乐")
        self.assertFalse(a["ok"])
        self.assertEqual(a["value"], "")

    def test_6_obs_analysis_bundle(self):
        st = fastloop.obs_analysis(_els(), FULLSCREEN_WIN, SCREEN, "", BILI)
        self.assertEqual(st["mode"], "fullscreen")
        self.assertEqual(st["anchor"]["value"], "晴天 - 周杰伦")
        self.assertIn("transient", st)
        self.assertGreaterEqual(st["visible_set"]["count"], 1)
        self.assertTrue(st["volatile"]["excluded"])


class TestObservationReuse(unittest.TestCase):
    """③ 同一动作序列内一次观测多次复用，不重复读树/截图。"""

    def test_1_second_read_is_reuse_hit(self):
        cache = fastloop.ObservationCache(ttl=2.0)
        key = fastloop.ObservationCache.key("哔哩哔哩", True, "", 8)
        calls = []

        def read_tree():
            calls.append(1)
            row = {"snapshot_id": "s1", "fingerprint": "fp1", "elements": _els()}
            cache.put(key, row, now=100.0)
            return row

        first = cache.get(key, now=100.0) or read_tree()
        second = cache.get(key, now=100.5)
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(second)
        self.assertTrue(second.get("reuse_age_ms", 0) >= 0)
        self.assertEqual(cache.stats()["reads"], 1)
        self.assertEqual(cache.stats()["hits"], 1)
        self.assertEqual(second["elements"], first["elements"])

    def test_2_ttl_expiry_forces_fresh_read(self):
        cache = fastloop.ObservationCache(ttl=1.0)
        cache.put("k", {"elements": []}, now=10.0)
        self.assertIsNone(cache.get("k", now=11.5))
        self.assertEqual(cache.stats()["misses"], 1)

    def test_3_action_boundary_invalidates(self):
        cache = fastloop.ObservationCache(ttl=60.0)
        cache.put("k", {"elements": _els()}, now=1.0)
        cache.invalidate()
        self.assertIsNone(cache.get("k", now=1.1))
        self.assertEqual(cache.stats()["reads"], 1)


class TestRetryBudget(unittest.TestCase):
    """⑤ 重试上限 ≤1。"""

    def test_1_only_one_retry_per_target(self):
        b = fastloop.RetryBudget(fastloop.MAX_OBS_RETRIES)
        self.assertEqual(b.remaining("t"), 1)
        self.assertTrue(b.take("t"))      # 第 1 次显式重试：允许
        self.assertFalse(b.take("t"))     # 第 2 次：拒绝
        self.assertEqual(b.remaining("t"), 0)
        self.assertEqual(b.state()["used"], 1)

    def test_2_targets_are_independent(self):
        b = fastloop.RetryBudget()
        self.assertTrue(b.take("a"))
        self.assertTrue(b.take("b"))


if __name__ == "__main__":
    unittest.main()

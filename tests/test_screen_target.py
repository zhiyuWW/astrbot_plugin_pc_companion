"""2026-12 缺陷：pc_screen(action=look) 看窗口却截全屏 + 空 AX 树伪装成功。

验收（真机日志 20:17:05/20:17:07/20:20:41）：
  ① 有窗口目标 → 区域截图，不出整屏；
  ② 无目标且能定位前台窗口 → 自动取前台窗口区域；
  ③ 无目标且定位失败 → 结构化失败 + 指路，绝不产生整屏图；
  ④ 显式整屏参数（region=full / window=-1）→ 才整屏。
  另：AX 树为空时必须给 AX_EMPTY 诊断而不是「共 0 个控件」。
"""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from pc_core import pc_core, pc_cua  # noqa: E402
from pc_plugin import pc_main  # noqa: E402

SCREEN = (2560, 1440)


class _FakePlugin:
    """只实现 _shot_target / _resolve_shot_bounds 依赖的最小接口。"""

    def __init__(self, bounds=None, info=None):
        self._bounds = bounds
        self._info = info or {"source": "", "pid": 0, "app": "", "tried": [], "errors": []}
        self.calls = []

    async def _screen_size(self):
        return SCREEN

    async def _front_window_bounds(self):
        self.calls.append("osascript")
        return None

    async def _front_window_id(self):
        return 0

    async def _resolve_shot_bounds(self):
        self.calls.append("resolve")
        return self._bounds, self._info


def _shot(fake, **kwargs):
    return asyncio.run(pc_main.PCControlPlugin._shot_target(fake, **kwargs))


class ShotTargetTest(unittest.TestCase):
    def test_1_explicit_region_is_region_shot(self):
        out = _shot(_FakePlugin(), region="100,200,300,400")
        self.assertEqual(out["mode"], "region")
        self.assertEqual(list(out["region"]), [100, 200, 300, 400])
        self.assertEqual(out["error"], "")

    def test_1b_explicit_window_id_is_window_shot(self):
        out = _shot(_FakePlugin(), window=5)
        self.assertEqual(out["mode"], "window_id")
        self.assertEqual(out["window_id"], 5)
        self.assertEqual(out["error"], "")

    def test_2_no_target_auto_front_window(self):
        bounds = (100, 120, 800, 600)
        fake = _FakePlugin(bounds=bounds, info={"source": "agent-desktop", "tried": [], "errors": []})
        out = _shot(fake)
        self.assertTrue(fake.calls)  # 真的走了「定位前台窗口」而不是直接整屏
        self.assertEqual(out["mode"], "window")
        self.assertEqual(out["error"], "")
        self.assertEqual(tuple(out["bounds"]), bounds)
        self.assertEqual(out["resolved_by"], "agent-desktop")
        pad = pc_core.shot_padding(pc_core.SHOT_PADDING)
        self.assertEqual(list(out["region"]), list(pc_core.pad_region(bounds, pad, SCREEN)))

    def test_3_locate_failure_is_structured_failure_no_fullscreen(self):
        info = {"source": "", "pid": 0, "app": "", "tried": ["osascript", "agent-desktop", "quartz"],
                "errors": ["osascript:超时", "quartz:无窗口"]}
        out = _shot(_FakePlugin(bounds=None, info=info))
        self.assertEqual(out["mode"], "none")
        self.assertIsInstance(out["error"], dict)
        err = out["error"]
        self.assertFalse(err["ok"], "定位失败必须 ok=false，而不是带一张整屏图成功返回")
        self.assertEqual(err["code"], "NO_WINDOW_TARGET")
        self.assertEqual(err["scope"], "none")
        self.assertIn("pc_screen(action=elements)", err["hint"])
        self.assertIn("region=full", err["hint"])
        self.assertIn("osascript:超时", err["reason"])
        self.assertNotEqual(out["mode"], "full")
        json.dumps(out)  # 回包必须可 JSON 序列化（tools JSON 字节预算内）

    def test_3b_explicit_front_window_1_failure_no_fullscreen(self):
        out = _shot(_FakePlugin(bounds=None), window=1)
        self.assertEqual(out["mode"], "none")
        self.assertEqual(out["error"]["code"], "NO_WINDOW_TARGET")
        self.assertNotEqual(out["mode"], "full")

    def test_4_explicit_fullscreen_only_when_asked(self):
        self.assertEqual(_shot(_FakePlugin(), region="full")["mode"], "full")
        self.assertEqual(_shot(_FakePlugin(), window=-1)["mode"], "full")
        out = _shot(_FakePlugin(), region="full")
        self.assertEqual(out["error"], "")

    def test_4b_chat_preset_still_works(self):
        fake = _FakePlugin()
        fake._front_window_bounds = lambda: _async((100, 100, 800, 600))
        out = _shot(fake, region="chat")
        self.assertEqual(out["mode"], "region")
        self.assertTrue(out["region"][2] > 0 and out["region"][3] > 0)


def _async(value):
    async def _coro():
        return value
    return _coro()


class ResolveShotBoundsTest(unittest.TestCase):
    def test_agent_desktop_second_source(self):
        class P(_FakePlugin):
            async def _front_window_bounds(self):
                return None

            async def _front_app_pid(self):
                return 1234

            async def _list_app_windows(self, app=""):
                return {"ok": True, "windows": [
                    {"id": "w-1", "app": "Foo", "pid": 99, "focused": False, "visible": True,
                     "bounds": (0, 0, 10, 10)},
                    {"id": "w-2", "app": "Foo", "pid": 1234, "focused": False, "visible": True,
                     "bounds": (40, 50, 700, 500)},
                ]}

        bounds, info = asyncio.run(pc_main.PCControlPlugin._resolve_shot_bounds(P()))
        self.assertEqual(tuple(bounds), (40, 50, 700, 500))
        self.assertEqual(info["source"], "agent-desktop")

    def test_quartz_third_source(self):
        class P(_FakePlugin):
            async def _front_window_bounds(self):
                return None

            async def _front_app_pid(self):
                return 0

            async def _list_app_windows(self, app=""):
                return {"ok": False, "windows": []}

        with mock.patch.object(pc_cua, "cg_window_bounds", return_value=(5, 6, 700, 500)):
            bounds, info = asyncio.run(pc_main.PCControlPlugin._resolve_shot_bounds(P()))
        self.assertEqual(tuple(bounds), (5, 6, 700, 500))
        self.assertEqual(info["source"], "quartz")

    def test_all_sources_fail(self):
        class P(_FakePlugin):
            async def _front_window_bounds(self):
                return None

            async def _front_app_pid(self):
                return 0

            async def _list_app_windows(self, app=""):
                return {"ok": False, "windows": []}

        with mock.patch.object(pc_cua, "cg_window_bounds", return_value=None):
            bounds, info = asyncio.run(pc_main.PCControlPlugin._resolve_shot_bounds(P()))
        self.assertIsNone(bounds)
        self.assertEqual(info["tried"], ["osascript", "quartz"])


class AxEmptyPayloadTest(unittest.TestCase):
    def test_empty_ax_is_actionable_not_fake_success(self):
        windows = [{"id": "w-32026", "title": "微信", "app": "微信", "pid": 57352,
                    "focused": True, "visible": True, "accessible": True}]
        out = pc_main._ax_empty_payload("微信", windows, {"msg": "APP_NOT_FOUND"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["code"], "AX_EMPTY")
        self.assertTrue(out["empty"])
        self.assertEqual(out["count"], 0)
        self.assertEqual(out["window_count"], 1)
        self.assertIn("pc_screen(action=look)", out["hint"])
        self.assertIn("这不是「成功读到 0 个控件」", out["msg"])
        self.assertIn("AX 未就绪", out["msg"])
        json.dumps(out)

    def test_empty_ax_without_windows(self):
        out = pc_main._ax_empty_payload("", [], None)
        self.assertEqual(out["code"], "AX_EMPTY")
        self.assertEqual(out["window_count"], 0)


class ToolDocContractTest(unittest.TestCase):
    def test_doc_mentions_explicit_fullscreen_and_no_silent_fallback(self):
        import inspect
        doc = inspect.getsource(pc_main.PCControlPlugin.pc_screen)
        self.assertIn("full=显式整屏", doc)
        self.assertIn("-1=显式整屏", doc)
        self.assertIn("不会截整屏", doc)


if __name__ == "__main__":
    unittest.main()

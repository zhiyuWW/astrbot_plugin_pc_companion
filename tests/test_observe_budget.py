"""P2-a 观察预算：root/depth/超时/complete:false、ROI 裁剪坐标契约、后台 QoS。

离线单测（不碰真截图/真无障碍树）：子进程层全部 fake，几何层用纯函数断言。
"""
import asyncio
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from pc_core import pc_ax, pc_core, pc_cua, qos  # noqa: E402
from pc_plugin import pc_main  # noqa: E402


def _fake_exec(d):
    """临时目录里造一个可执行的 taskpolicy 替身。"""
    p = os.path.join(str(d), "taskpolicy")
    with open(p, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(p, stat.S_IRWXU)
    return p


class QosTest(unittest.TestCase):
    """后台 QoS：截帧/解析子进程用 taskpolicy -c background 包一层。"""

    def test_wrap_prefixes_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            exe = _fake_exec(d)
            with mock.patch.object(qos, "TASKPOLICY", exe), \
                    mock.patch.object(qos.shutil, "which", lambda *a, **k: None):
                cmd = ["/usr/sbin/screencapture", "-x", "/tmp/x.png"]
                self.assertEqual(qos.wrap(cmd),
                                 [exe, "-c", "background"] + cmd)
                wrapped = ["taskpolicy", "-c", "background", "x"]
                self.assertEqual(qos.wrap(wrapped), wrapped)
                self.assertEqual(qos.wrap(cmd, enabled=False), cmd)

    def test_wrap_degrades_when_taskpolicy_absent(self):
        with mock.patch.object(qos, "TASKPOLICY", "/nonexistent/taskpolicy"), \
                mock.patch.object(qos.shutil, "which", lambda *a, **k: None):
            self.assertFalse(qos.available())
            self.assertEqual(qos.wrap(["/bin/echo", "hi"]), ["/bin/echo", "hi"])

    def test_capture_uses_background_qos(self):
        seen = {}

        def fake_run(argv, timeout=None):
            seen["argv"] = list(argv)
            return None, "", "超时"

        with tempfile.TemporaryDirectory() as d:
            exe = _fake_exec(d)
            with mock.patch.dict(os.environ, {"PC_DISABLE_SCK": "1"}), \
                    mock.patch.object(qos, "TASKPOLICY", exe), \
                    mock.patch.object(qos.shutil, "which", lambda *a, **k: None), \
                    mock.patch.object(pc_cua, "_run", fake_run):
                pc_cua.capture(os.path.join(d, "shot.png"), region=(1, 2, 3, 4))
        self.assertEqual(seen["argv"][:3], [exe, "-c", "background"])
        self.assertIn("/usr/sbin/screencapture", seen["argv"])


class ElementsBudgetTest(unittest.TestCase):
    """osascript 回退路径的 depth/条数/超时。"""

    def test_script_substitutes_budget(self):
        script = pc_cua.elements_script(2, 40)
        self.assertIn("if depth > 2 then return", script)
        self.assertIn("set maxCount to 40", script)
        self.assertIn("if depth > 3 then return", pc_cua.ELEMENTS_SCRIPT)  # 原常量不被改

    def test_elements_json_timeout_flags_incomplete(self):
        with mock.patch.object(pc_cua, "_run", lambda argv, timeout=None: (None, "", "超时")):
            out = pc_cua.elements_json(0.2, 2)
        self.assertTrue(out.get("timeout"))
        self.assertFalse(out.get("complete"))

    def test_elements_json_complete_false_when_count_cap_hit(self):
        raw = "APP\tDemo\nbutton\tOK\t10,20\t30,40\t1\n"
        with mock.patch.object(pc_cua, "_run", lambda argv, timeout=None: (0, raw, "")):
            full = pc_cua.elements_json(8, 3, 120)
            capped = pc_cua.elements_json(8, 3, 1)
        self.assertTrue(full["complete"])
        self.assertFalse(capped["complete"])
        self.assertEqual(full["count"], 1)


class SnapshotBudgetTest(unittest.TestCase):
    """agent-desktop 快照：root/depth/timeout 参数与 complete 回传。"""

    def _snap(self, data, **kwargs):
        seen = {}

        def fake_run(argv, timeout=None, background=False):
            seen["argv"] = list(argv)
            seen["timeout"] = timeout
            seen["background"] = background
            return {"ok": True, "data": data}, ""

        with mock.patch.object(pc_ax, "_run", fake_run):
            out = pc_ax.snapshot(**kwargs)
        return out, seen

    def test_root_depth_timeout_passed_and_complete_false(self):
        data = {"app": "Demo", "snapshot_id": "s1", "complete": False, "ref_count": 7,
                "tree": {"ref_id": "@s1:e1", "role": "window",
                         "children": [{"ref_id": "@s1:e2", "role": "button", "name": "OK"}]}}
        out, seen = self._snap(data, app="Demo", interactive_only=True,
                               max_depth=3, root="@s1:e1", timeout=2.5)
        args = seen["argv"]
        self.assertEqual(args[args.index("--max-depth") + 1], "3")
        self.assertEqual(args[args.index("--root") + 1], "@s1:e1")
        self.assertEqual(args[args.index("--timeout-ms") + 1], "2500")
        self.assertTrue(seen["background"])
        self.assertFalse(out["complete"])
        self.assertTrue(out["truncated"])
        self.assertEqual(out["root"], "@s1:e1")
        self.assertEqual(out["depth"], 3)
        self.assertEqual(out["count"], 2)

    def test_default_does_not_override_engine_deadline(self):
        data = {"app": "Demo", "snapshot_id": "s1", "complete": True,
                "tree": {"ref_id": "@s1:e1"}}
        out, seen = self._snap(data)
        self.assertNotIn("--timeout-ms", seen["argv"])
        self.assertNotIn("--root", seen["argv"])
        self.assertTrue(out["complete"])

    def test_walk_respects_depth(self):
        tree = {"ref_id": "@s:e1", "children": [
            {"ref_id": "@s:e2", "children": [{"ref_id": "@s:e3"}]}]}
        items = []
        pc_ax._walk(tree, items, 0, 1)
        self.assertEqual([i["ref"] for i in items], ["@s:e1", "@s:e2"])


class RoiCoordTest(unittest.TestCase):
    """ROI：多元素 bounds 并集裁剪 + 图内像素→逻辑坐标换算可验证。"""

    def test_union_bounds(self):
        self.assertEqual(pc_core.union_bounds(
            [(100, 100, 200, 100), (400, 300, 100, 50)]), (100, 100, 400, 250))
        self.assertIsNone(pc_core.union_bounds([None, (1, 2, 0, 4)]))
        self.assertEqual(pc_core.union_bounds([(5, 6, 2, 2)]), (5, 6, 2, 2))

    def test_roi_region_padding_and_screen_clamp(self):
        reg = pc_core.region_from_bboxes([(100, 100, 200, 100), (400, 300, 100, 50)],
                                         padding=4, screen=(500, 400))
        self.assertEqual(reg, (96, 96, 404, 258))  # 右/下夹进屏幕
        self.assertIsNone(pc_core.region_from_bboxes([]))

    def test_image_pixel_to_screen_roundtrip(self):
        region = (100, 200, 640, 400)   # ROI 左上角 (100,200)，逻辑宽 640
        iw, ih = 320, 200               # 降采样后半宽 → ratio = 2.0
        ratio = region[2] / float(iw)
        self.assertEqual(pc_core.image_point_to_screen(0, 0, ratio, region), (100, 200))
        self.assertEqual(pc_core.image_point_to_screen(10, 20, ratio, region), (120, 240))
        # 整屏截图 origin=(0,0)
        self.assertEqual(pc_core.image_point_to_screen(10, 20, ratio), (20, 40))
        contract = pc_core.image_to_screen_contract((iw, ih), (640, 400), ratio, region)
        self.assertTrue(contract["verified"])
        self.assertEqual(contract["origin"], [100, 200])

    def test_contract_detects_bad_ratio(self):
        bad = pc_core.image_to_screen_contract((320, 200), (640, 400), 1.0, (0, 0, 640, 400))
        self.assertFalse(bad["verified"])


class ShotTargetRoiTest(unittest.TestCase):
    """_shot_target：@ref1,@ref2 → 只截元素 bounds 并集（不全屏/整窗）。"""

    def _plugin(self):
        plugin = types.SimpleNamespace()

        async def _screen_size():
            return (2560, 1440)

        plugin._screen_size = _screen_size
        return plugin

    def test_multi_ref_union_roi(self):
        boxes = {"@a:e1": {"ok": True, "x": 100, "y": 100, "width": 200, "height": 100},
                 "@a:e2": {"ok": True, "x": 400, "y": 300, "width": 100, "height": 50}}
        with mock.patch.object(pc_ax, "bounds", lambda ref: boxes.get(ref, {"ok": False})):
            target = asyncio.run(pc_main.PCControlPlugin._shot_target(
                self._plugin(), region="@a:e1,@a:e2"))
        self.assertEqual(target["mode"], "elements")
        self.assertEqual(target["bounds"], (100, 100, 400, 250))
        self.assertEqual(target["region"], (96, 96, 408, 258))  # ELEMENT_PADDING=4
        self.assertEqual(target["refs"], ["@a:e1", "@a:e2"])

    def test_single_ref_path_unchanged(self):
        with mock.patch.object(pc_ax, "bounds", lambda ref: {
                "ok": True, "x": 10, "y": 20, "width": 30, "height": 40}):
            target = asyncio.run(pc_main.PCControlPlugin._shot_target(
                self._plugin(), region="@a:e1"))
        self.assertEqual(target["mode"], "element")
        self.assertEqual(target["bounds"], (10, 20, 30, 40))
        self.assertEqual(target["region"], (6, 16, 38, 48))


class _FakePlugin:
    """screen_elements 的最小宿主替身（只实现它真正会调的方法）。"""

    def __init__(self, snap=None, fallback=None):
        self.ax_cache = {}
        self._r78_obs = {}
        self._snap = snap
        self._fallback = fallback
        self.snapshot_kwargs = {}
        self.fallback_kwargs = {}

    def _cua_deny(self, event):
        return None

    def _uid(self, event):
        return "u-p2a"

    async def _pc_audit(self, **row):
        return None

    def _remember_text_window(self, app, fields):
        return None

    def _overlay_touch(self, *a, **k):
        return None

    async def _list_app_windows(self, app):
        return {"ok": False, "windows": []}

    async def _chess_turn_of(self, app, window_title=""):
        return {}


def _fake_snapshot_factory(plugin, result):
    def fake_snapshot(app="", window_id="", interactive_only=True, max_depth=8,
                      root="", timeout=15):
        plugin.snapshot_kwargs = {"app": app, "window_id": window_id,
                                  "interactive_only": interactive_only,
                                  "max_depth": max_depth, "root": root, "timeout": timeout}
        return result
    return fake_snapshot


_OK_SNAP = {"ok": True, "app": "Demo", "snapshot_id": "s1", "count": 2,
            "elements": [{"ref": "@s1:e1", "role": "button", "name": "OK"},
                         {"ref": "@s1:e2", "role": "button", "name": "Cancel"}],
            "complete": True, "truncated": False, "ref_count": 2,
            "depth": 2, "root": "@s1:e0", "timeout": 1.5}


class ScreenElementsBudgetTest(unittest.TestCase):
    """pc_screen(action=elements) 端到端：root/depth/超时/complete 回执。"""

    def _run(self, plugin, **kwargs):
        with mock.patch.object(pc_main.pc_ax, "snapshot",
                               _fake_snapshot_factory(plugin, plugin._snap)), \
                mock.patch.object(pc_main.pc_cua, "screen_size_logical",
                                  lambda timeout=None: (2560, 1440)), \
                mock.patch.object(pc_main, "_repeat_hint", lambda *a, **k: ""):
            return asyncio.run(pc_main.PCControlPlugin.screen_elements(
                plugin, object(), **kwargs))

    def test_root_depth_timeout_effective_and_receipt(self):
        plugin = _FakePlugin(snap=dict(_OK_SNAP))
        out = self._run(plugin, root="@s1:e0", depth=2, timeout=1.5)
        self.assertEqual(plugin.snapshot_kwargs["max_depth"], 2)
        self.assertEqual(plugin.snapshot_kwargs["root"], "@s1:e0")
        self.assertEqual(plugin.snapshot_kwargs["timeout"], 1.5)
        data = json.loads(out)
        self.assertTrue(data["complete"])
        self.assertEqual(data["depth"], 2)
        self.assertEqual(data["root"], "@s1:e0")
        self.assertEqual(data["coordinate_space"], "logical")
        self.assertEqual(len(data["elements"]), 2)

    def test_timeout_returns_complete_false(self):
        plugin = _FakePlugin(snap={"ok": False, "code": "TIMEOUT", "msg": "deadline"})
        out = self._run(plugin, depth=2, timeout=0.5)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertFalse(data["complete"])
        self.assertEqual(data["code"], "OBSERVE_TIMEOUT")
        self.assertEqual(data["depth"], 2)
        self.assertEqual(data["timeout"], 0.5)

    def test_engine_truncation_not_reported_complete(self):
        snap = dict(_OK_SNAP)
        snap["complete"] = False
        snap["truncated"] = True
        plugin = _FakePlugin(snap=snap)
        data = json.loads(self._run(plugin))
        self.assertFalse(data["complete"])

    def test_default_path_unchanged(self):
        plugin = _FakePlugin(snap=dict(_OK_SNAP))
        data = json.loads(self._run(plugin))
        self.assertEqual(plugin.snapshot_kwargs["max_depth"], pc_ax.DEFAULT_DEPTH)
        self.assertEqual(plugin.snapshot_kwargs["root"], "")
        self.assertEqual(plugin.snapshot_kwargs["timeout"], 0)
        for key in ("ok", "engine", "msg", "app", "snapshot_id", "count",
                    "elements", "fingerprint", "changed", "screen_w", "screen_h"):
            self.assertIn(key, data)

    def test_osascript_fallback_receipt_complete(self):
        plugin = _FakePlugin(snap={"ok": False, "code": "NOT_INSTALLED", "msg": "no"})
        fb = {"app": "Demo", "count": 1,
              "elements": [{"index": 1, "role": "button", "name": "OK",
                            "x": 1, "y": 2, "w": 3, "h": 4, "depth": 1}],
              "complete": True, "depth": 3}
        with mock.patch.object(pc_main.pc_cua, "elements_json",
                               lambda timeout=8, depth=3, **k: fb):
            data = json.loads(self._run(plugin))
        self.assertEqual(data["engine"], "osascript")
        self.assertTrue(data["complete"])

    def test_osascript_fallback_root_unsupported(self):
        plugin = _FakePlugin(snap={"ok": False, "code": "NOT_INSTALLED", "msg": "no"})
        data = json.loads(self._run(plugin, root="@s1:e1"))
        self.assertFalse(data["ok"])
        self.assertFalse(data["complete"])
        self.assertEqual(data["code"], "ROOT_UNSUPPORTED")


class PcScreenForwardTest(unittest.TestCase):
    """pc_screen 把新增可选参数只转发给 elements 子动作（向下兼容）。"""

    def test_forwards_budget_kwargs(self):
        plugin = types.SimpleNamespace()
        plugin._cua_deny = lambda event: None
        captured = {}

        async def screen_elements(event, **kwargs):
            captured.update(kwargs)
            return "{}"

        plugin.screen_elements = screen_elements
        asyncio.run(pc_main.PCControlPlugin.pc_screen(
            plugin, object(), action="elements", root="@s:e1", depth=3, timeout=1.0))
        self.assertEqual(captured["root"], "@s:e1")
        self.assertEqual(captured["depth"], 3)
        self.assertEqual(captured["timeout"], 1.0)
        self.assertEqual(captured["app"], "")
        self.assertTrue(captured["interactive_only"])


if __name__ == "__main__":
    unittest.main()

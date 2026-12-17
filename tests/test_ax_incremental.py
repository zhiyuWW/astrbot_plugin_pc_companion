import unittest
from unittest.mock import patch

from pc_core import pc_ax as ax


class IncrementalTest(unittest.TestCase):
    def setUp(self):
        self.enter_patch = patch.object(ax, "_run")
        self.run_cli = self.enter_patch.start()
        self.addCleanup(self.enter_patch.stop)
        self.addCleanup(setattr, ax, "_LAST_APP", ax.last_app())
        ax._LAST_ELEMENTS.clear()
        self.addCleanup(ax._LAST_ELEMENTS.clear)
        self.data = {"app": "Demo", "tree": {"ref_id": "@s1:e1", "name": "OK"}}
        self.run_cli.return_value = ({"ok": True, "data": self.data}, "")

    def test_generation_and_current_refs(self):
        first = ax.snapshot_diff(window_id="1", timeout=.4, background=True)
        self.assertNotIn("diff", first)
        self.assertIn("400", self.run_cli.call_args.args[0])
        first["elements"][0]["name"] = "caller mutation"
        self.data["tree"]["ref_id"] = "@s2:e1"
        second = ax.snapshot_diff(window_id="1")
        self.assertEqual(second["diff"], dict(added=[], changed=[], removed=[], unchanged=1))
        self.data["tree"].update(ref_id="@s3:e1", states=["disabled"])
        third = ax.snapshot_diff(window_id="1")
        self.assertEqual(third["diff"]["changed"][0]["ref"], "@s3:e1")

    def test_window_and_query_scope(self):
        for opts in ({}, {"root": "@s1:e2"}, {"interactive_only": False}, {"max_depth": 3}):
            self.assertNotIn("diff", ax.snapshot_diff(window_id="1", **opts))
        self.assertNotIn("diff", ax.snapshot_diff(window_id="2"))
        self.assertIn("diff", ax.snapshot_diff(window_id="1"))
        for wid in ("3", "4"):
            self.data["window_id"] = wid
            self.assertNotIn("diff", ax.snapshot_diff())

    def test_unknown_window_has_no_baseline(self):
        for _ in range(2):
            self.assertNotIn("diff", ax.snapshot_diff(app="Demo"))
        self.assertFalse(ax._LAST_ELEMENTS)

    def test_incomplete_and_failed_frames(self):
        ax.snapshot_diff(window_id="1")
        self.data.update(complete=False, tree={})
        self.assertNotIn("diff", ax.snapshot_diff(window_id="1"))
        self.run_cli.return_value = ({"ok": False}, "TIMEOUT: deadline")
        self.assertFalse(ax.snapshot_diff(window_id="1")["ok"])

    def test_eviction_and_oversized_frame(self):
        with patch.object(ax, "MAX_DIFF_SCOPES", 2), patch.object(ax, "MAX_DIFF_ELEMENTS", 1):
            for wid in ("1", "2", "3"):
                ax.snapshot_diff(window_id=wid)
            self.assertNotIn("diff", ax.snapshot_diff(window_id="1"))
            self.data["tree"]["children"] = [{"ref_id": "@s1:e2"}]
            self.assertNotIn("diff", ax.snapshot_diff(window_id="1"))
            self.assertLessEqual(len(ax._LAST_ELEMENTS), 2)

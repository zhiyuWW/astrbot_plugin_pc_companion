import unittest

from pc_plugin.pc_main import _screen_delta


def rows(names, generation):
    return [{"ref": f"@{generation}:e{i}", "role": "button", "name": name}
            for i, name in enumerate(names)]


class ScreenDeltaTests(unittest.TestCase):
    def test_ambiguous_changes_need_current_ordered_rows(self):
        for before, after in [(["a"], ["a", "a"]), (["a", "a"], ["a"]),
                              (["a", "b"], ["b", "a"]), ([], list(map(str, range(41))))]:
            with self.subTest(before=before):
                current = rows(after, "new")
                self.assertEqual(_screen_delta(rows(before, "old"), current), {"elements": current})

    def test_large_duplicate_and_dense_changes_stay_bounded(self):
        names = ["保存"] + list(map(str, range(1, 1000)))
        old, new = rows(names, "old"), rows(names + ["保存"], "new")
        diff = _screen_delta(old, new)
        self.assertEqual(diff["splice_start"], 1000)
        self.assertEqual(diff["replacement"], [new[-1]])
        self.assertFalse(diff["delta_truncated"])
        dense = _screen_delta([], new)
        self.assertTrue(dense["delta_truncated"])
        self.assertEqual(len(dense["replacement"]), 40)
        self.assertEqual(dense["replacement_count"], len(new))

    def test_sparse_changes_and_ref_only_churn_do_not_expand(self):
        names = list(map(str, range(108)))
        before = rows(names, "old")
        after = rows(names, "new")
        self.assertEqual(_screen_delta(before, after)["added_count"], 0)
        after[0]["name"], after[-1]["name"] = "first", "last"
        diff = _screen_delta(before, after)
        self.assertEqual(diff["added"], [after[0], after[-1]])
        self.assertEqual(diff["removed_count"], 2)

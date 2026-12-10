from unittest.mock import patch

from pc_core import pc_cua


def test_native_geometry_is_fresh_and_needs_no_process():
    with patch.object(pc_cua, "_display_size", create=True,
                      side_effect=[(1512, 982), (1280, 800)]), patch.object(
                          pc_cua, "_run", return_value=(1, "", "")) as cmd:
        assert pc_cua.screen_size_logical() == (1512, 982)
        assert pc_cua.screen_size_logical() == (1280, 800)
        cmd.assert_not_called()


def test_missing_display_uses_existing_finder_fallback():
    with patch.object(pc_cua, "_display_size", create=True, return_value=(0, 0)), patch.object(
            pc_cua, "_run", return_value=(0, "0, 0, 800, 600", "")) as cmd:
        assert pc_cua.screen_size_logical(timeout=2) == (800, 600)
        cmd.assert_called_once_with([pc_cua.OSASCRIPT, "-e", pc_cua.BOUNDS_SCRIPT], 2)

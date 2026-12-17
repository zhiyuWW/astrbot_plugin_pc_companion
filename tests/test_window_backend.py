"""Offline window routing, helper protocol and build cache."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pc_core import pc_cua as cua, sck_capture as sck


class WindowBackend(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "a b.png"
        self.path.write_bytes(b"png")
        for obj, name, result in (
            (cua, "_run", (1, "", "failed")),
            (cua, "screen_size_logical", (1440, 900)),
            (sck, "capture_region", (12, 12)),
            (sck, "capture_window", (400, 300)),
        ):
            p = patch.object(obj, name, return_value=result)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def test_window_size(self):
        info = cua.capture(self.path, window_id="99")
        self.assertEqual((info["logical_w"], info["logical_h"], info["scale"]), (400, 300, 1))
        self.screen_size_logical.assert_not_called()

    def test_invalid_target_never_captures(self):
        for wid in (0, False, True, "", "bad", -1, 2**32, 2.1):
            with self.subTest(wid=wid):
                self.assertIn("error", cua.capture(self.path, window_id=wid))
        self.assertIn("error", cua.capture(self.path, (0, 0, 20, 20), window_id=9))
        self.capture_region.assert_not_called()
        self.capture_window.assert_not_called()
        self._run.assert_not_called()

    def test_window_failure_never_falls_back(self):
        self.capture_window.side_effect = [None, OSError(), (0, 10), ("x", 10)]
        for _ in range(4):
            self.assertIn("error", cua.capture(self.path, window_id=9))
        self._run.assert_not_called()
        self.capture_region.assert_not_called()

    def test_region_still_falls_back(self):
        self.capture_region.return_value = None
        cua.capture(self.path, (2, 3, 40, 50))
        self.assertIn("-R", self._run.call_args.args[0])


class Helper(unittest.TestCase):
    def test_busy_lock_times_out_without_starting_helper(self):
        with sck._LOCK, patch.object(sck, "_ensure_proc") as start:
            self.assertIsNone(sck._send_cmd("win 1 file\n", "file", timeout=.02))
            start.assert_not_called()

    def test_reuse_pipe_after_window_error(self):
        script = "input(); print('err window_not_found', flush=True); input(); print('ok 40 30')"
        with tempfile.NamedTemporaryFile() as out, subprocess.Popen(
                [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as proc, patch.object(sck, "_PROC", proc), patch.object(sck, "_ensure_binary", return_value=None):
            out.write(b"png")
            out.flush()
            self.assertIsNone(sck._send_cmd(f"win 1 {out.name}\n", out.name))
            self.assertEqual(sck._send_cmd(f"win 2 {out.name}\n", out.name), (40, 30))

    def test_partial_reply_timeout(self):
        script = "import time; print('ok 1', end='', flush=True); time.sleep(3)"
        with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as proc, patch.object(sck, "_PROC", proc):
            start = time.monotonic()
            self.assertIsNone(sck._send_cmd("win 1 file\n", "file", timeout=.2))
            self.assertLess(time.monotonic() - start, 1.5)
            self.assertIsNotNone(proc.poll())

    def test_reject_multiple_commands(self):
        with patch.object(sck, "_ensure_proc", return_value=None) as start:
            sck._send_cmd("win 1 a\n0 0 0 0 b\n", "a\n0 0 0 0 b")
            start.assert_not_called()

    @patch.dict(os.environ, PC_DISABLE_SCK="0")
    @patch.object(sys, "platform", "darwin")
    @patch.object(sck, "_DISABLED", False)
    def test_cache_uses_content_and_atomic_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dest = Path(tmp) / "src.swift", Path(tmp) / "helper"
            src.write_text("first")
            stamp = src.stat().st_mtime_ns
            def build(argv, **kwargs):
                out = Path(argv[-1])
                out.write_bytes(b"binary")
                out.chmod(0o700)
                return subprocess.CompletedProcess(argv, 0)
            with patch.object(sck, "_SWIFT_SRC", src), patch.object(sck, "_CACHE_BIN", dest), \
                    patch.object(subprocess, "run", side_effect=build) as compiler:
                first = sck._ensure_binary()
                self.assertTrue(first and Path(first).is_file())
                self.assertNotEqual(first, compiler.call_args.args[0][-1])
                self.assertEqual(first, sck._ensure_binary())
                src.write_text("other")
                os.utime(src, ns=(stamp, stamp))
                self.assertTrue(sck._ensure_binary())
                self.assertEqual(compiler.call_count, 2)

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pc_core import local_ocr as ocr


class TestLocalOCR(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "private image.png"
        self.empty = {"ok": False, "text": ""}

    def test_missing_file(self):
        with patch.object(subprocess, "run") as run:
            self.assertEqual(ocr.recognize(self.path), self.empty)
            run.assert_not_called()

    @patch.object(sys, "platform", "darwin")
    @patch.object(ocr, "_helper", return_value="helper")
    @patch.object(subprocess, "run")
    def test_limit_and_privacy(self, run, helper):
        self.path.write_bytes(b"synthetic")
        run.return_value = subprocess.CompletedProcess([], 0, ("字" * 2100).encode())
        self.assertEqual(ocr.recognize(str(self.path)), {"ok": True, "text": "字" * 2000})
        self.assertNotIn(str(self.path), str(run.call_args.args))
        self.assertEqual(run.call_args.kwargs["timeout"], 1)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
        timeout = subprocess.TimeoutExpired("helper", 1, output=b"private")
        run.side_effect = [timeout, subprocess.CompletedProcess([], 0, b"fallback")]
        self.assertEqual(ocr.recognize(self.path), {"ok": True, "text": "fallback"})
        self.assertIn("--fast", run.call_args.args[0])
        run.side_effect = timeout
        self.assertEqual(ocr.recognize(self.path), self.empty)

    @unittest.skipUnless(sys.platform == "darwin", "requires Apple Vision and swiftc")
    def test_vision_on_synthetic_image(self):
        from PIL import Image, ImageDraw, ImageFont

        image = Image.new("RGB", (900, 160), "white")
        image.save(self.path)
        self.assertEqual(ocr.recognize(self.path), self.empty)
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 72)
        ImageDraw.Draw(image).text((40, 25), "HELLO WORLD 2026", "black", font=font)
        image.save(self.path)
        result = ocr.recognize(self.path)
        self.assertTrue(result["ok"])
        self.assertIn("HELLO WORLD", result["text"].upper())

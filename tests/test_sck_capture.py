import os
import unittest
from unittest import mock

from pc_core import sck_capture


class SckCaptureTest(unittest.TestCase):
    def test_disabled_env_returns_none(self):
        with mock.patch.dict(os.environ, {"PC_DISABLE_SCK": "1"}):
            self.assertIsNone(sck_capture.capture_region("/tmp/nope.png", (0, 0, 10, 10)))

    def test_missing_binary_returns_none_gracefully(self):
        with mock.patch.object(sck_capture, "_ensure_binary", return_value=None):
            self.assertIsNone(sck_capture.capture_region("/tmp/nope.png", (0, 0, 10, 10)))

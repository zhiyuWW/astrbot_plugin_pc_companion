"""Lazy ScreenCaptureKit single-frame capture with automatic fallback."""
import atexit
import os
import subprocess
import sys
import threading
from pathlib import Path

_LOCK = threading.Lock()
_PROC = None
_DISABLED = False
_SWIFT_SRC = Path(__file__).with_name("sck_helper.swift")
_CACHE_BIN = Path(os.path.expanduser("~/.cache/pc_companion/sck_helper"))


def _stop_proc():
    global _PROC
    proc, _PROC = _PROC, None
    if proc is not None:
        try:
            proc.kill()
            proc.wait(timeout=1)
        except Exception:
            pass


atexit.register(_stop_proc)


def _ensure_binary():
    global _DISABLED
    if _DISABLED or sys.platform != "darwin" or os.environ.get("PC_DISABLE_SCK") == "1":
        return None
    if not _SWIFT_SRC.is_file():
        _DISABLED = True
        return None
    try:
        src_mtime = _SWIFT_SRC.stat().st_mtime
        if _CACHE_BIN.is_file() and _CACHE_BIN.stat().st_mtime >= src_mtime:
            return str(_CACHE_BIN)
        _CACHE_BIN.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(
            ["xcrun", "swiftc", "-O", "-parse-as-library", str(_SWIFT_SRC), "-o", str(_CACHE_BIN)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if res.returncode == 0 and _CACHE_BIN.is_file():
            return str(_CACHE_BIN)
    except Exception:
        pass
    _DISABLED = True
    return None


def _ensure_proc():
    global _PROC
    if _PROC is not None and _PROC.poll() is None:
        return _PROC
    bin_path = _ensure_binary()
    if not bin_path:
        return None
    try:
        _PROC = subprocess.Popen(
            [bin_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        return _PROC
    except Exception:
        _PROC = None
        return None


def _send_cmd(cmd, path, timeout=5.0):
    with _LOCK:
        proc = _ensure_proc()
        if proc is None or proc.stdin is None or proc.stdout is None:
            return None
        try:
            proc.stdin.write(cmd)
            proc.stdin.flush()
            timer = threading.Timer(float(timeout), _stop_proc)
            timer.daemon = True
            timer.start()
            try:
                line = proc.stdout.readline()
            finally:
                timer.cancel()
            if not line or not line.startswith("ok "):
                if not line:
                    _stop_proc()
                return None
            parts = line.strip().split()
            if len(parts) == 3 and os.path.isfile(path):
                return int(parts[1]), int(parts[2])
        except Exception:
            _stop_proc()
    return None


def capture_region(path, region=None, timeout=5.0):
    """Capture main display or region to PNG path via SCK. Returns (pw, ph) or None to fallback."""
    if sys.platform != "darwin" or os.environ.get("PC_DISABLE_SCK") == "1":
        return None
    x, y, w, h = region if region else (0, 0, 0, 0)
    return _send_cmd(f"{int(x)} {int(y)} {int(w)} {int(h)} {path}\n", path, timeout=timeout)


def capture_window(path, window_id, timeout=5.0):
    """Capture a specific macOS window (even if occluded/background) via SCK. Returns (pw, ph) or None."""
    if sys.platform != "darwin" or os.environ.get("PC_DISABLE_SCK") == "1":
        return None
    try:
        wid = int(window_id)
    except (TypeError, ValueError):
        return None
    if wid <= 0:
        return None
    return _send_cmd(f"win {wid} {path}\n", path, timeout=timeout)

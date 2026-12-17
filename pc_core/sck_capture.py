"""Lazy ScreenCaptureKit single-frame capture with automatic fallback."""
import atexit
import hashlib
import os
import selectors
import subprocess
import sys
import tempfile
import threading
import time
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
        finally:
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    pipe.close()


atexit.register(_stop_proc)


def _ensure_binary(timeout=30):
    global _DISABLED
    if _DISABLED or sys.platform != "darwin" or os.environ.get("PC_DISABLE_SCK") == "1":
        return None
    if not _SWIFT_SRC.is_file():
        _DISABLED = True
        return None
    try:
        digest = hashlib.sha256(_SWIFT_SRC.read_bytes()).hexdigest()[:24]
        binary = _CACHE_BIN.with_name(f"{_CACHE_BIN.name}-{os.uname().machine}-{digest}")
        if (not binary.is_symlink() and binary.is_file() and binary.stat().st_size
                and os.access(binary, os.X_OK)):
            return str(binary)
        binary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=binary.parent) as tmp:
            out = Path(tmp) / "helper"
            res = subprocess.run(
                ["xcrun", "swiftc", "-O", "-parse-as-library", str(_SWIFT_SRC), "-o", str(out)],
                capture_output=True, timeout=timeout, check=False,
            )
            if res.returncode == 0 and out.is_file() and out.stat().st_size and os.access(out, os.X_OK):
                os.replace(out, binary)
                return str(binary)
    except subprocess.TimeoutExpired:
        return None
    except Exception:
        pass
    _DISABLED = True
    return None


def _ensure_proc(timeout=30):
    global _PROC
    if _PROC is not None and _PROC.poll() is None:
        return _PROC
    _stop_proc()
    bin_path = _ensure_binary(timeout)
    if not bin_path:
        return None
    try:
        _PROC = subprocess.Popen(
            [bin_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        return _PROC
    except Exception:
        _PROC = None
        return None


def _send_cmd(cmd, path, timeout=5.0):
    if not cmd.endswith("\n") or cmd.count("\n") != 1 or "\r" in cmd or "\0" in cmd:
        return None
    timeout = float(timeout)
    deadline = time.monotonic() + timeout
    if not 0 < timeout <= threading.TIMEOUT_MAX or not _LOCK.acquire(timeout=timeout):
        return None
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        proc = _ensure_proc(min(30, remaining))
        if proc is None:
            return None
        # No timer thread can race a later request. Partial frames share the same budget.
        with selectors.DefaultSelector() as selector:
            def wait_ready():
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    raise TimeoutError

            fd = proc.stdin.fileno()
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_WRITE)
            pending = cmd.encode()
            while pending:
                wait_ready()
                pending = pending[os.write(fd, pending):]
            selector.unregister(fd)
            fd = proc.stdout.fileno()
            selector.register(fd, selectors.EVENT_READ)
            line = b""
            while b"\n" not in line:
                wait_ready()
                data = os.read(fd, 256)
                if not data or len(line) + len(data) > 256:
                    raise ValueError("invalid helper response")
                line += data
        if not line.endswith(b"\n") or line.count(b"\n") != 1:
            raise ValueError("unexpected helper output")
        if line.startswith(b"err "):
            return None
        status, width, height = line.split()
        if status != b"ok" or not width.isdigit() or not height.isdigit() or min(int(width), int(height)) <= 0:
            raise ValueError("invalid helper dimensions")
        if os.path.isfile(path) and os.path.getsize(path):
            return int(width), int(height)
    except (OSError, ValueError, AttributeError, OverflowError):
        _stop_proc()
    finally:
        _LOCK.release()
    return None


def capture_region(path, region=None, timeout=5.0):
    """Capture main display or region to PNG path via SCK. Returns (pw, ph) or None to fallback."""
    if sys.platform != "darwin" or os.environ.get("PC_DISABLE_SCK") == "1":
        return None
    x, y, w, h = region if region else (0, 0, 0, 0)
    return _send_cmd(f"{int(x)} {int(y)} {int(w)} {int(h)} {path}\n", path, timeout=timeout)


def normalize_window_id(value):
    if isinstance(value, str):
        value = value.strip()
        if not (value.isascii() and value.isdecimal() and len(value) <= 10):
            return None
        value = int(value)
    return value if type(value) is int and 0 < value <= 0xFFFFFFFF else None


def capture_window(path, window_id, timeout=5.0):
    """Capture a specific macOS window (even if occluded/background) via SCK. Returns (pw, ph) or None."""
    if sys.platform != "darwin" or os.environ.get("PC_DISABLE_SCK") == "1":
        return None
    wid = normalize_window_id(window_id)
    if not wid:
        return None
    return _send_cmd(f"win {wid} {path}\n", path, timeout=timeout)

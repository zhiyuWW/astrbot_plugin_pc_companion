"""On-device Apple Vision OCR. Never log or cache image content or text."""
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

_lock = threading.Lock()
_build = None


def _helper():
    global _build
    with _lock:
        if _build is None:
            build = tempfile.TemporaryDirectory(prefix="pc-ocr-")
            source = Path(__file__).with_suffix(".swift")
            try:
                subprocess.run(
                    ["/usr/bin/xcrun", "swiftc", source, "-o", Path(build.name) / "ocr"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10, check=True,
                )
            except (OSError, subprocess.SubprocessError):
                build.cleanup()
                raise
            _build = build
        return Path(_build.name) / "ocr"


def recognize(path) -> dict:
    """Return up to 2000 characters. Empty results and failures allow fallback."""
    empty = {"ok": False, "text": ""}
    try:
        if sys.platform != "darwin" or not Path(path).is_file():
            return empty
        helper = _helper()
        with open(path, "rb") as image:
            options = dict(stdin=image, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
            try:
                result = subprocess.run([helper], timeout=1, **options)
            except subprocess.TimeoutExpired:
                # Fast mode covers fewer languages but avoids slow model startup.
                image.seek(0)
                result = subprocess.run([helper, "--fast"], timeout=2, **options)
        text = result.stdout.decode("utf-8").strip()[:2000]
        return {"ok": bool(text), "text": text}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return empty

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "cnki-ieee-download"))


def temporary_directory(test, cleanup_timeout=0):
    base = ROOT / ".test-artifacts"
    base.mkdir(exist_ok=True)
    temporary = tempfile.TemporaryDirectory(dir=base)

    def cleanup():
        deadline = time.monotonic() + cleanup_timeout
        while True:
            try:
                temporary.cleanup()
                return
            except OSError as error:
                # Edge may briefly keep profile files open after Browser.close.
                if getattr(error, "winerror", None) not in (5, 32, 145) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)

    test.addCleanup(cleanup)
    return Path(temporary.name)

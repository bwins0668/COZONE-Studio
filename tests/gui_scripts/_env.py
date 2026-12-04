"""Common start-up for the offscreen GUI scripts (imported *before* anything from cozone / PySide6).

The scripts are run as child processes by tests/test_gui_*.py (see conftest.run_gui_script) but
also work standalone:  ``python -X utf8 tests/gui_scripts/gui_smoke.py``.

* QT_QPA_PLATFORM=offscreen             -> no window appears
* APPDATA = $OG_TEST_HOME or a fresh temp dir -> isolated settings.json / tasks.json / subscriptions.json
* USERPROFILE: under pytest the session's temp profile (tests/conftest.py); run by hand, a ``profile`` folder in that
  temp dir, so Qt's AppData / cache folders (QtWebEngine) never land in the real user profile
* project root on sys.path
* every script ends with ``qt_helpers.end_process(0)``: Qt's teardown hangs without an event loop once
  QtWebEngine has been imported, so the process is left without running destructors.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.qt_helpers import end_process  # noqa: E402

os.environ["QT_QPA_PLATFORM"] = "offscreen"


def setup(prefix: str = "og_gui_") -> str:
    """Isolate %APPDATA%; returns the download dir to use for Settings.out_dir."""
    home = os.environ.get("OG_TEST_HOME")
    if not home:
        base = os.environ.get("LOCALAPPDATA")
        root = os.path.join(base, "Temp", "og") if base else tempfile.gettempdir()
        os.makedirs(root, exist_ok=True)
        home = tempfile.mkdtemp(prefix=prefix, dir=root)
    os.environ["APPDATA"] = home
    base = os.environ.get("LOCALAPPDATA")
    og_root = os.path.normcase(os.path.join(base, "Temp", "og", "")) if base else ""
    if not og_root or not os.path.normcase(os.environ.get("USERPROFILE", "")).startswith(og_root):
        profile = os.path.join(home, "profile")             # (run by hand: not under the tests' temp profile)
        for sub in (("AppData", "Roaming"), ("AppData", "Local"), ("Downloads",)):
            os.makedirs(os.path.join(profile, *sub), exist_ok=True)
        os.environ["USERPROFILE"] = profile
    out = os.path.join(home, "downloads")
    os.makedirs(out, exist_ok=True)
    return out


def step(msg: str) -> None:
    print("..", msg, flush=True)


def finish(marker: str) -> None:
    print(marker, flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    end_process(0)

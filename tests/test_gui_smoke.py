"""Offscreen GUI smoke tests, each run in a child interpreter (see conftest.run_gui_script).

Qt teardown hangs once QtWebEngine has been imported, so the GUI scripts under tests/gui_scripts/
end with os._exit(0) and pytest itself never imports PySide6.  Every child gets its own %APPDATA%
(OG_TEST_HOME) and never opens a modal dialog.
"""
import re
from pathlib import Path


def test_gui_smoke(run_gui_script):
    """duplicate blocking, tasks.json persistence, restore + paused queue, incremental flag."""
    run_gui_script("gui_smoke.py", "GUI SMOKE TEST OK", timeout=240)


def test_gui_screenshots_render(run_gui_script):
    """main window / subscriptions dialog / lite login dialog / login manager render to non-empty PNGs."""
    out = run_gui_script("gui_shots.py", "GUI SHOTS OK", timeout=240)
    folder = Path(re.search(r"GUI SHOTS OK: (.+)", out).group(1).strip())
    names = {p.name for p in folder.glob("*.png")}
    assert names == {"main.png", "subs.png", "lite_login.png", "lite_manager.png"}, names
    for p in folder.glob("*.png"):
        assert p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", p

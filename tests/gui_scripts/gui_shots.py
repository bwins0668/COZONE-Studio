"""Offscreen rendering smoke test (lite mode so the manual login dialog renders): main window with
the date-range row, subscriptions dialog, manual login dialog, login manager -> PNG screenshots.
(ported from t_gui_shots.py; run by tests/test_gui_smoke.py). Screenshots go to %APPDATA%/shots."""
import os
import sys

import _env

OUT = _env.setup("og_appdata_shots_")
sys.modules["PySide6.QtWebEngineWidgets"] = None
sys.modules["PySide6.QtWebEngineCore"] = None

from PySide6.QtWidgets import QApplication  # noqa: E402

from cozone.core.settings import Settings  # noqa: E402
from cozone.gui import app as gui_app  # noqa: E402
from cozone.gui import login_dialog as ld  # noqa: E402
from cozone.gui.main_window import MainWindow  # noqa: E402

SHOTS = os.path.join(os.environ["APPDATA"], "shots")
os.makedirs(SHOTS, exist_ok=True)


def shot(widget, name):
    p = os.path.join(SHOTS, name)
    assert widget.grab().save(p), "grab().save failed for " + name
    size = os.path.getsize(p)
    assert size > 1000, f"{name} is suspiciously small ({size} bytes)"
    _env.step(f"{name}: {size} bytes")


app = QApplication(sys.argv)
gui_app.apply_theme("light")
f = app.font(); f.setFamily("Microsoft YaHei UI"); f.setPointSizeF(9.5); app.setFont(f)
s = Settings.load()
s.out_dir = OUT
w = MainWindow(s)
w._set_paused(True)
w.cb_date.setChecked(True)
w.input.setPlainText("https://www.instagram.com/nasa/\nhttps://www.threads.com/@zuck")
w.show(); app.processEvents()
shot(w, "main.png")
w._add_tasks(); app.processEvents()
w._subscribe_tasks(list(w.sched.tasks.values()))
w._open_subscriptions(); app.processEvents()
shot(w._subs_dlg, "subs.png")
d = ld.LoginBrowser("instagram", w)
d.show(); app.processEvents()
shot(d, "lite_login.png")
lm = ld.LoginManager(w)
lm.show(); app.processEvents()
shot(lm, "lite_manager.png")
w.sched.shutdown()
_env.finish("GUI SHOTS OK: " + SHOTS)

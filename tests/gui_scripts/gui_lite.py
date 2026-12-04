"""Offscreen test of the lite build: QtWebEngine made unimportable before the GUI is imported.
(ported from t_gui_lite.py; run by tests/test_gui_features.py in a child process)"""
import os
import sys

import _env

OUT = _env.setup("og_appdata_lite_")
sys.modules["PySide6.QtWebEngineWidgets"] = None
sys.modules["PySide6.QtWebEngineCore"] = None

from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from cozone.core.settings import Settings  # noqa: E402
from cozone.gui import app as gui_app  # noqa: E402
from cozone.gui import login_dialog as ld  # noqa: E402
from cozone.gui.main_window import MainWindow  # noqa: E402

step = _env.step

app = QApplication(sys.argv)
gui_app.apply_theme("light")
s = Settings.load()
s.out_dir = OUT
w = MainWindow(s)
w._set_paused(True)
step("main window imports fine without QtWebEngine")
assert ld.webengine_available() is False

d = ld.LoginBrowser("instagram", w)         # same call the main window / login manager make
assert isinstance(d, QDialog) and isinstance(d, ld.ManualLoginDialog), type(d)
assert d.s is s, "fallback dialog must edit the live Settings object (found via parent chain)"
step(f"LoginBrowser() -> ManualLoginDialog; title={d.windowTitle()!r}")

cookie_path = os.path.join(os.environ["APPDATA"], "ig_cookies.txt")
open(cookie_path, "w", encoding="utf-8").write("# Netscape HTTP Cookie File\n")
d.apply_cookie_file(cookie_path)
assert d.result() == QDialog.Accepted
assert s.cookies["instagram"]["mode"] == "file" and s.cookies["instagram"]["file"] == cookie_path
assert Settings.load().cookies["instagram"]["mode"] == "file"
assert s.cookie_spec("instagram") == {"file": cookie_path}
step("pick cookies.txt -> settings.cookies[instagram] = file mode, saved, cookie_spec resolves")

d2 = ld.LoginBrowser("x", w, s)
d2.use_browser("firefox")
assert s.cookies["x"] == {"mode": "browser", "browser": "firefox", "file": ""}, s.cookies["x"]
step("use_browser -> browser mode")

lm = ld.LoginManager(w)
assert lm.s is s
rows = {lm.table.item(i, 0).text(): (lm.table.item(i, 1).text(), lm.table.cellWidget(i, 2).text())
        for i in range(lm.table.rowCount())}
assert rows["Instagram"] == ("📄 使用 cookies.txt", "设置 Cookie"), rows["Instagram"]
assert rows["X / Twitter"][0].startswith("🌐"), rows["X / Twitter"]
assert rows["TikTok"] == ("未登录", "设置 Cookie"), rows["TikTok"]
step(f"LoginManager rows: {rows}")
# v0.13: 「重新设置 Cookie」 is usable for a lite login (a picked cookies.txt / the browser's), not only for the full
# build's login export
btn = lm._relogin_buttons
assert btn["instagram"].text() == "重新设置 Cookie" and btn["instagram"].isEnabled(), "a cookies.txt login"
assert btn["x"].isEnabled(), "a browser login"
assert not btn["tiktok"].isEnabled(), "no login: nothing to set again"
step("lite 「重新设置 Cookie」: enabled for the cookies.txt and the browser login, disabled without one")

# The lite path must not have pulled QtWebEngine in anywhere
assert sys.modules["PySide6.QtWebEngineWidgets"] is None and sys.modules["PySide6.QtWebEngineCore"] is None
w.sched.shutdown()
_env.finish("LITE GUI TEST OK")

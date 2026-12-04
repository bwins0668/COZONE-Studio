"""UpdateDialog opens offscreen, runs its QThread version check against PyPI, closes via QTimer.
NETWORK. (ported from upd_test/t_dialog.py; run by tests/test_updater.py::test_net_update_dialog_check)"""

import _env

_env.setup("og_appdata_upd_dlg_")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cozone.gui.app import apply_theme  # noqa: E402
from cozone.gui.update_dialog import UpdateDialog  # noqa: E402

app = QApplication([])
apply_theme("light")
dlg = UpdateDialog(None)
dlg.show()
state = {}


def poll():
    if dlg._running():
        return
    state["info"] = dlg._info
    state["rows"] = {p: (c["current"].text(), c["latest"].text(), c["status"].text()) for p, c in dlg._rows.items()}
    state["log"] = dlg.logbox.toPlainText()
    state["btn_update"] = dlg.btn_update.isEnabled()
    state["btn_check"] = dlg.btn_check.isEnabled()
    timer.stop()
    dlg.close()
    app.quit()


timer = QTimer()
timer.timeout.connect(poll)
timer.start(200)
QTimer.singleShot(90000, app.quit)
app.exec()
print("rows:", state.get("rows"))
print("log:", state.get("log"))
print("buttons update/check:", state.get("btn_update"), state.get("btn_check"))
assert state.get("info"), "the check never finished"
assert state["rows"]["gallery_dl"][1] not in ("—", "获取失败"), state
assert state["btn_check"]
info = state["info"]
assert state["btn_update"] == bool(info["gallery_dl"]["update_available"] or info["yt_dlp"]["update_available"])
_env.finish("DIALOG CHECK OK")

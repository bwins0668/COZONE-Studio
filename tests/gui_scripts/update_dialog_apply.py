"""UpdateDialog: 更新全部 (real download of both wheels into the isolated extractors dir) then
恢复内置版本; offscreen, modal boxes auto-dismissed. NETWORK, a few minutes.
(ported from upd_test/t_dialog_apply.py; run by tests/test_updater.py::test_net_update_dialog_apply_and_restore)"""

import _env

_env.setup("og_appdata_upd_apply_")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from cozone.core import updater as u  # noqa: E402
from cozone.gui.app import apply_theme  # noqa: E402
from cozone.gui.update_dialog import UpdateDialog  # noqa: E402

real_bundled = {p: u.bundled_version(p) for p in u.PACKAGES}
u._bundled_cache["yt_dlp"] = "2026.1.1"      # pretend the bundled yt-dlp is old so both packages update
app = QApplication([])
apply_theme("dark")
dlg = UpdateDialog(None)
dlg.show()
phase = {"n": 0, "boxes": []}


def tick():
    m = QApplication.activeModalWidget()
    if isinstance(m, QMessageBox):
        phase["boxes"].append(m.windowTitle() + ": " + m.text()[:40])
        yes = m.button(QMessageBox.Yes)
        (yes.click() if yes else m.accept())
        return
    if dlg._running():
        return
    if phase["n"] == 0:
        phase["info"] = dlg._info
        assert dlg.btn_update.isEnabled(), "update button should be enabled"
        phase["n"] = 1
        dlg.btn_update.click()
    elif phase["n"] == 1:
        phase["after_update"] = (dlg.changed, u.active_versions(),
                                 {p: c["status"].text() for p, c in dlg._rows.items()}, dlg.bar.value())
        phase["n"] = 2
        QTimer.singleShot(0, dlg.btn_restore.click)   # separate timer: Qt never re-enters a running timer slot
    elif phase["n"] == 2:
        phase["after_restore"] = (u.active_versions(), u._read_record(), dlg.btn_restore.isEnabled())
        phase["log"] = dlg.logbox.toPlainText()
        timer.stop()
        dlg.close()
        app.quit()


timer = QTimer()
timer.timeout.connect(tick)
timer.start(150)
QTimer.singleShot(480000, app.quit)
app.exec()
print("boxes:", phase["boxes"])
print("after update:", phase.get("after_update"))
print("after restore:", phase.get("after_restore"))
print("log:\n" + phase.get("log", ""))
info = phase.get("info")
assert info and info["gallery_dl"]["latest"] and info["yt_dlp"]["latest"], info
latest = {p: info[p]["latest"] for p in u.PACKAGES}
au = phase.get("after_update")
assert au, "update never finished"
assert au[0], "dlg.changed should be True after an update"
assert au[1]["gallery_dl"] == (latest["gallery_dl"], u.UPDATED), au
assert au[1]["yt_dlp"] == (latest["yt_dlp"], u.UPDATED), au
assert au[3] == 100, au
ar = phase.get("after_restore")
assert ar, "restore never finished"
assert ar[0]["gallery_dl"] == (real_bundled["gallery_dl"], u.BUILTIN), ar
assert ar[1] == {} and not ar[2], ar
_env.finish("DIALOG APPLY + RESTORE OK")

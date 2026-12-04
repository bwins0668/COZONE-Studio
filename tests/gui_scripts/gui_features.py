"""Offscreen test: subscriptions, date range / captions options, update-check plumbing, settings tab.
(ported from t_gui_feat.py; run by tests/test_gui_features.py in a child process)"""
import json
import sys
import time

import _env

OUT = _env.setup("og_appdata_feat_")

from PySide6.QtCore import QDate  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cozone.core.scheduler import DONE, QUEUED  # noqa: E402
from cozone.core.settings import Settings, subscriptions_file  # noqa: E402
from cozone.core.subscriptions import SubscriptionStore, is_subscribable  # noqa: E402
from cozone.gui import main_window as mw  # noqa: E402
from cozone.gui.main_window import MainWindow  # noqa: E402
from cozone.gui.settings_dialog import SettingsDialog  # noqa: E402

step = _env.step

# never block on a modal box in this test
mw.QMessageBox.information = lambda *a, **k: print("   [QMessageBox.information]", a[1:3])
mw.QMessageBox.warning = lambda *a, **k: print("   [QMessageBox.warning]", a[1:3])

app = QApplication(sys.argv)
s = Settings.load()
s.out_dir = OUT
w = MainWindow(s)
w._set_paused(True)
texts = [a.text() for a in w.findChild(mw.QToolBar).actions()]
step("window created; toolbar actions: " + " | ".join(t for t in texts if t))
# v0.41: 内核 sank from the toolbar into 维护与诊断; the action still exists off-toolbar.
assert "订阅" in texts and "内核" not in texts, texts
assert w.update_act.text() == "内核"

# ---------------------------------------------------------------- core store
store = SubscriptionStore.load()
assert len(store) == 0
sub, created = store.add("https://www.instagram.com/nasa/")
assert created and sub.platform == "instagram" and sub.kind == "profile" and sub.ident == "nasa"
sub2, created2 = store.add("https://instagram.com/NASA")           # same profile, different spelling
assert not created2 and sub2 is sub
assert store.add("https://www.instagram.com/p/ABC123/") == (None, False)   # single post: not subscribable
assert not is_subscribable("https://www.instagram.com/p/ABC123/")
assert store.remove([sub.key]) == 1 and len(store) == 0
step(f"core store add/dedup/remove OK; file: {subscriptions_file()}")

# ---------------------------------------------------------------- date range + captions -> TaskOptions
w.cb_date.setChecked(True)
w.date_from.setDate(QDate(2025, 10, 2))
w.date_to.setDate(QDate(2025, 11, 1))
w.cb_captions.setChecked(True)
w.input.setPlainText("https://www.instagram.com/nasa/\nhttps://www.threads.com/@zuck\nhttps://x.com/nasa/status/123")
w._preview_links()  # Explicit paste/preview seam; typing itself is debounced.
# the label is elided to its width (audit2); the full 识别到 text is the tooltip
assert "日期 2025-10-02 ~ 2025-11-01" in w.preview.toolTip(), w.preview.toolTip()
assert w.preview.text().startswith("识别到 3 个链接")         # (v0.17: two links or more are counted)
w._add_tasks()
tasks = list(w.sched.tasks.values())
assert len(tasks) == 3, len(tasks)
for t in tasks:
    o = t.spec.options
    assert o.date_from == "20251002" and o.date_to == "20251101", o
    assert o.captions is True
    assert o.stop_on_existing == s.stop_on_existing
assert Settings.load().captions is True, "captions not persisted"
assert "加入订阅" in w.statusBar().currentMessage(), w.statusBar().currentMessage()
step("date range + captions in TaskOptions, captions persisted, first-time hint shown")

# unchecked -> None
w.cb_date.setChecked(False)
w.cb_captions.setChecked(False)
assert "日期" not in w.preview.text()
o = w._task_options("x", 0)
assert o.date_from is None and o.date_to is None and o.captions is False

# ---------------------------------------------------------------- 加入订阅 from tasks (profiles only)
new = w._subscribe_tasks(tasks)
assert new == 2, new               # nasa (profile) + zuck (profile); the x status is a single post
assert len(w.subs) == 2
data = json.loads(subscriptions_file().read_text("utf-8"))
assert isinstance(data, list) and {d["ident"] for d in data} == {"nasa", "zuck"}, data
assert set(data[0]) >= {"url", "platform", "ident", "name", "added", "last_run", "last_new", "kind"}
step("right-click 加入订阅 -> subscriptions.json: %s" % [d["ident"] for d in data])

# ---------------------------------------------------------------- dialog
w._open_subscriptions()
dlg = w._subs_dlg
assert dlg is not None and dlg.isVisible() and dlg.table.rowCount() == 2
n_new, n_exist, n_bad = dlg.add_links("https://www.tiktok.com/@scout2015\nhttps://www.instagram.com/nasa/\n"
                                      "https://www.bilibili.com/video/BV1GJ411x7h7")
assert (n_new, n_exist, n_bad) == (1, 1, 1), (n_new, n_exist, n_bad)
assert dlg.table.rowCount() == 3
# update all: nasa + zuck are still active (queued) -> skipped; tiktok -> added
added, skipped = w.update_subscriptions(list(w.subs.items))
assert (added, skipped) == (1, 2), (added, skipped)
tt = [t for t in w.sched.tasks.values() if t.spec.platform == "tiktok"][0]
assert tt.spec.options.stop_on_existing == s.stop_on_existing and tt.spec.kind == "profile"
assert tt.status == QUEUED
step(f"dialog add/update: added={added} skipped={skipped}, status='{dlg.status.text()}'")

# ---------------------------------------------------------------- record last_run / last_new on completion
# (deliberately NOT processing events first: the GUI may see the state object for the first time when it
#  is already DONE, exactly as happens when the queued QUEUED→DONE notifications pile up)
tt.status, tt.ok, tt.skip, tt.ended, tt.message = DONE, 7, 3, time.time(), "完成"
w.bridge.changed.emit(tt)
app.processEvents()
sub = w.subs.find(tt.spec.url)
assert sub.last_new == 7 and sub.last_run > 0, (sub.last_new, sub.last_run)
# a second DONE notification for the same run must not be recorded twice / a retry re-arms it
sub.last_new = 99; w.bridge.changed.emit(tt); app.processEvents()
assert w.subs.find(tt.spec.url).last_new == 99
tt.status = QUEUED; w.bridge.changed.emit(tt); app.processEvents()
tt.status, tt.ok = DONE, 2; w.bridge.changed.emit(tt); app.processEvents()
assert w.subs.find(tt.spec.url).last_new == 2
tt.ok = 7; w.subs.record_run(tt.spec.url, 7); dlg.refresh()
saved = json.loads(subscriptions_file().read_text("utf-8"))
assert [d for d in saved if d["ident"] == "scout2015"][0]["last_new"] == 7
row = [r for r in range(dlg.table.rowCount()) if dlg.table.item(r, 2).text() == "scout2015"][0]
assert dlg.table.item(row, 5).text() == "7 个文件", dlg.table.item(row, 5).text()
step("task completion recorded: last_new=7, dialog refreshed")

# a DONE task restored from disk (never active this session) must NOT be recorded
w.sched.shutdown()
w._save_tasks(force=True)
w2 = MainWindow(Settings.load())
w2._set_paused(True)
app.processEvents()
assert w2.subs.find(tt.spec.url).last_new == 7
step("restore does not re-record runs")

# ---------------------------------------------------------------- update check plumbing
sys.modules["cozone.core.updater"] = None       # force ImportError path
w2._start_update_check()                          # must be a silent no-op
w2.bridge.update_info.emit({"gallery_dl": {"current": "1.29.0", "latest": "1.30.1", "update_available": True},
                            "yt_dlp": {"current": "2025.10.22", "latest": "2025.10.22", "update_available": False}})
app.processEvents()
assert w2.notices.current.startswith(mw.UPDATE_HINT), w2.notices.current
assert w2.statusBar().currentMessage() == w2.notices.current          # legacy accessor routes to the notice bar
assert w2._update_badge and w2.update_act.text() == "内核" and "1.30.1" in w2.update_act.toolTip()
step(f"update hint: '{w2.notices.current}'")
sys.modules["cozone.gui.update_dialog"] = None  # ImportError -> QMessageBox (patched above)
w2._open_update_dialog()

# ---------------------------------------------------------------- settings: 检查更新 + tab selection
sd = SettingsDialog(w2.s, w2, tab="cookie")
assert sd.tabs.currentIndex() == 2
assert sd.check_updates.isChecked() is True
sd.check_updates.setChecked(False)
sd._save()
assert w2.s.check_updates is False and Settings.load().check_updates is False
step("settings dialog: cookie tab preselected, check_updates saved")

w2.sched.shutdown()
_env.finish("FEATURE GUI TEST OK")

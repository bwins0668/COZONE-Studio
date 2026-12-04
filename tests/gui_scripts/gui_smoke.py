"""Offscreen GUI smoke test: duplicate blocking, task persistence, restore + paused queue, incremental flag.
(ported from gui_smoke.py; run by tests/test_gui_smoke.py in a child process)"""
import json
import os
import sys

import _env

OUT = _env.setup("og_appdata_smoke_")

from PySide6.QtWidgets import QApplication  # noqa: E402

from cozone.core.scheduler import QUEUED  # noqa: E402
from cozone.core.settings import Settings, tasks_file  # noqa: E402
from cozone.gui.main_window import MainWindow  # noqa: E402

step = _env.step

app = QApplication(sys.argv)
s = Settings.load()
s.out_dir = OUT
w = MainWindow(s)
w._set_paused(True)                       # don't actually download
step("window 1 created")
w.input.setPlainText("https://www.instagram.com/nasa/\nhttps://instagram.com/nasa\n"
                     "https://www.threads.com/@zuck")   # (no unsupported links: they open a modal box)
w._add_tasks()                            # 3 supported urls, one duplicate -> 2 tasks
step("tasks added")
n = len(w.sched.tasks)
assert n == 2, f"expected 2 tasks after dedup, got {n}"
w.input.setPlainText("https://www.threads.com/@zuck")
w._add_tasks()
assert len(w.sched.tasks) == 2, "active duplicate was not blocked"
assert all(t.spec.options.stop_on_existing == s.stop_on_existing for t in w.sched.tasks.values())
w._save_tasks(force=True)
data = json.loads(tasks_file().read_text("utf-8"))
assert len(data) == 2 and data[0]["status"] == QUEUED, data
assert str(tasks_file()).startswith(os.environ["APPDATA"]), tasks_file()
w.sched.shutdown()
step(f"tasks.json written: {tasks_file()}")

w2 = MainWindow(Settings.load())          # restore
assert len(w2.sched.tasks) == 2, len(w2.sched.tasks)
assert w2.sched.paused, "queue should be paused after restoring unfinished tasks"
assert "恢复了 2 个未完成的任务" in w2.notices.current, w2.notices.current      # shown in the notice bar
w2.cb_incr.setChecked(False)
w2.input.setPlainText("https://www.bilibili.com/video/BV1GJ411x7h7")
w2._add_tasks()
t = [t for t in w2.sched.tasks.values() if t.spec.platform == "bilibili"][0]
assert t.spec.options.stop_on_existing == 0, "unchecked incremental should pass 0"
w2.sched.shutdown()
_env.finish("GUI SMOKE TEST OK: dedup, persistence, restore, paused, incremental flag")

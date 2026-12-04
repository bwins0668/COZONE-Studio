"""v0.17 the exit path (mw_tray._shutdown): every step on its own - one that raises is logged and never skips the
scheduler's shutdown or the last save of the task list; ``_exit_saved`` is set after that save."""
from __future__ import annotations

import json
import logging

import pytest

from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, tasks_file
from cozone.gui import main_window as mw
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _window(og_tmp) -> mw.MainWindow:
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = mw.MainWindow(s)
    w._set_paused(True)
    return w


def test_a_step_that_raises_never_skips_the_shutdown_or_the_save(app, fresh_appdata, og_tmp, monkeypatch, caplog):
    w = _window(og_tmp)
    st = w.sched.add(TaskSpec(url="https://x.com/a/status/1", platform="x", kind="single", out_dir=w.s.out_dir))
    w._tasks_dirty = True
    calls = []

    def boom(name):
        def f(*a, **k):
            calls.append(name)
            raise RuntimeError(f"{name} broke")
        return f

    real_shutdown = w.sched.shutdown
    monkeypatch.setattr(w, "_stop_bulk", boom("stop_bulk"))
    monkeypatch.setattr(w, "_checkpoint_bulk", boom("checkpoint_bulk"))
    saved_flag = []
    real_save = w._save_tasks

    def save(force=False):
        saved_flag.append(getattr(w, "_exit_saved", False))
        return real_save(force=force)

    monkeypatch.setattr(w, "_save_tasks", save)
    monkeypatch.setattr(w.sched, "shutdown", lambda: calls.append("shutdown") or real_shutdown())
    with caplog.at_level(logging.ERROR, logger="cozone.gui"):
        w._shutdown()
    assert calls == ["stop_bulk", "shutdown", "checkpoint_bulk"], calls
    assert saved_flag and saved_flag[-1] is False, "the last save ran before _exit_saved was set"
    assert w._exit_saved
    data = json.loads(tasks_file().read_text("utf-8"))
    assert [d["spec"]["url"] if "spec" in d else d.get("url") for d in data] == [st.spec.url]
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "停止批量下载" in logged and "批量检查点" in logged, logged
    if w._indexer is not None:
        w._indexer.stop()


def test_the_notice_history_is_written_at_the_exit(app, fresh_appdata, og_tmp):
    from cozone.core import notify_policy as NP

    w = _window(og_tmp)
    w.notify("一条要留下来的通知", key="t:1")
    w._shutdown()
    doc = json.loads(NP.notices_file().read_text("utf-8"))
    assert any(e["text"] == "一条要留下来的通知" for e in doc["entries"]), doc
    if w._indexer is not None:
        w._indexer.stop()

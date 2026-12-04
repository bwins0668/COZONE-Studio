"""Keep generic web contracts from otherwise retired BT feature modules.

Replacement IDs:
* test_gui_v014_exit.py::test_no_torrent_no_wait ->
  test_ordinary_web_exit_has_no_bt_wait_and_shuts_down
* test_v026_resource_admission.py::test_shared_admission_preserves_explicit_capture_editor_identity ->
  test_ordinary_capture_admission_preserves_explicit_editor_identity

The real generic admission helper remains used by mw_input._commit_input.
No resource-search admission, native BT feature or worker is enabled here.
"""
from __future__ import annotations

import builtins
import time

import pytest

WEB_URL = "https://x.com/owned_fixture/status/123456789"


@pytest.fixture(autouse=True)
def no_native_or_task_worker(fresh_appdata, monkeypatch):
    imports, spawns = [], []
    original_import = builtins.__import__

    def checked_import(name, *args, **kwargs):
        if name.split(".", 1)[0] == "libtorrent":
            imports.append(name)
            raise AssertionError("Generic web contracts must not import native BT")
        return original_import(name, *args, **kwargs)

    def no_spawn(*args, **kwargs):
        spawns.append((args, kwargs))
        raise AssertionError("Paused generic contract unexpectedly spawned a task worker")

    monkeypatch.setattr(builtins, "__import__", checked_import)
    from cozone.core import scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "spawn_worker", no_spawn)
    yield
    assert not imports and not spawns


@pytest.fixture(scope="module")
def app(request):
    from tests import qt_helpers

    return qt_helpers.qapp(request)


@pytest.fixture
def window(app, og_tmp):
    from PySide6.QtCore import QCoreApplication, QEvent, QTimer
    from cozone import __version__
    from cozone.core.settings import Settings
    from cozone.gui.main_window import MainWindow

    settings = Settings(out_dir=str(og_tmp / "web-downloads"), max_tasks=0,
        check_updates=False, auto_update_kernel=False, health_probe=False, health_probe_scope="off",
        watch_clipboard=False, restore_tasks=False, sub_auto_hours=0, use_system_proxy=False,
        auto_retry=0, min_free_gb=0, tray_notify=False, minimize_to_tray=False,
        last_seen_version=__version__, onboarding_state="done")
    previous_quit = app.quitOnLastWindowClosed()
    owned = MainWindow(settings)
    owned._set_paused(True)
    try:
        yield owned
    finally:
        owned.hide()
        for timer in owned.findChildren(QTimer):
            timer.stop()
        owned._shutdown()
        owned.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
        app.setQuitOnLastWindowClosed(previous_quit)


def test_ordinary_web_exit_has_no_bt_wait_and_shuts_down(window, app, monkeypatch):
    """Preserve the old no-torrent exit timing, confirmation and actual shutdown."""
    from PySide6.QtWidgets import QMessageBox
    from cozone.core.models import TaskSpec
    from cozone.core.scheduler import RUNNING
    from cozone.gui import mw_tray

    questions, stops, shutdowns = [], [], []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda *args, **kwargs: questions.append(args[2]) or QMessageBox.Yes))
    original_stop = window.sched.stop_long
    original_shutdown = window.sched.shutdown

    def stop_long(why="exit"):
        stops.append(why)
        return original_stop(why)

    def shutdown():
        shutdowns.append(time.monotonic())
        return original_shutdown()

    monkeypatch.setattr(window.sched, "stop_long", stop_long)
    monkeypatch.setattr(window.sched, "shutdown", shutdown)
    state = window.sched.add(TaskSpec(WEB_URL, "x", "single", window.s.out_dir))
    state.status = RUNNING  # an observed web row; the paused, zero-width queue never starts a worker
    assert window.sched.running_count() == 1 and window.sched.long_alive() == 0
    window.show()
    app.processEvents()
    started = time.monotonic()
    window.close()
    assert time.monotonic() - started < 2.0
    assert stops == [] and len(shutdowns) == 1
    assert questions == [mw_tray.QUIT_TEXT] == ["还有任务在下载，确定退出吗？下次启动会重新排队。"]
    assert window.sched.stopped and not window.isVisible()


def test_ordinary_capture_admission_preserves_explicit_editor_identity(og_tmp):
    """Use the real ordinary-web helper and scheduler, including real completed-row readmission."""
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.core.scheduler import DONE, QUEUED, Scheduler
    from cozone.gui.resource_admission import admit_prepared

    scheduler = Scheduler(lambda: (0, {}), lambda state: None)
    scheduler.set_paused(True)
    spec = TaskSpec(WEB_URL, "x", "single", str(og_tmp / "web-downloads"), options=TaskOptions())
    try:
        first = scheduler.admit(spec, intent_id="original-capture")
        assert first.created and len(scheduler.tasks) == 1
        past = scheduler.tasks[first.task_id]
        original_spec = past.spec
        status, _, task_id = admit_prepared(scheduler, spec, editor_key="a-different-page")
        assert status == "busy_other_page"
        assert task_id == first.task_id and past.spec is original_spec and past.spec.url == WEB_URL
        assert past._input_intent_id == "original-capture" and len(scheduler.tasks) == 1
        past.status = DONE
        assert admit_prepared(scheduler, spec, past=past, intent_id="explicit-web-readmit")[0] == "requeued"
        assert scheduler.tasks[first.task_id] is past and past.spec is original_spec
        assert past.spec.url == WEB_URL and past.status == QUEUED
        assert past._input_intent_id == "explicit-web-readmit" and len(scheduler.tasks) == 1
        assert not (og_tmp / "web-downloads").exists()
    finally:
        scheduler.shutdown()

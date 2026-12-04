"""Real MainWindow/Scheduler gateway, with an inert Qt discovery surface.

Discovery and browser behavior have their own tests. Here no network or worker
is needed: an actual dialog signal must pass explicit admission, owner and
option guards exactly once, and must not consume the capture editor.
"""
from __future__ import annotations

from types import ModuleType, SimpleNamespace
import sys

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Signal, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPushButton, QVBoxLayout

from cozone.core.media_discovery import make_candidate
from cozone.core.settings import Settings
from cozone.gui.main_window import MainWindow
from tests import qt_helpers


class DiscoverySurface(QDialog):
    download_requested = Signal(object)
    platform_requested = Signal(str)

    def __init__(self, parent=None, *, initial_url="", proxy=None):
        super().__init__(parent)
        self.initial_url = initial_url
        self.proxy = proxy
        self.generation = 1
        self.closed = False
        self.selection = ()
        layout = QVBoxLayout(self)
        self.save = QPushButton("保存已选媒体", self)
        self.save.clicked.connect(lambda: self.download_requested.emit(self.selection))
        layout.addWidget(self.save)

    def closeEvent(self, event):  # noqa: N802
        self.closed = True
        self.generation += 1
        super().closeEvent(event)


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def pump():
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture
def window(app, og_tmp, fresh_appdata, monkeypatch):
    monkeypatch.setattr(MainWindow, "_startup_hooks", lambda self: None)
    fake = ModuleType("cozone.gui.media_capture_dialog")
    fake.MediaCaptureDialog = DiscoverySurface
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    capabilities = ModuleType("cozone.gui.media_capabilities_dialog")
    capabilities.MediaCapabilitiesDialog = DiscoverySurface
    monkeypatch.setitem(sys.modules, capabilities.__name__, capabilities)
    settings = Settings(out_dir=str(og_tmp / "downloads"), check_updates=False, restore_tasks=False,
                        minimize_to_tray=False, watch_clipboard=False, auto_update_kernel=False,
                        use_system_proxy=False,
                        max_tasks=0, onboarding_state="done")
    value = MainWindow(settings)
    value.sched.set_paused(True)
    value.resize(1280, 800)
    value.show()
    pump()
    yield value
    value._quitting = value._quit_force = True
    value.close()
    pump()
    value.deleteLater()
    pump()


def audio(name="one"):
    result = make_candidate(f"https://media.example.test/{name}.m4a?token=synthetic-private",
                            kind="audio", mime="audio/mp4", source_url="https://example.test/article",
                            evidence=("html:audio",))
    assert result is not None
    return result


def test_capture_workbench_has_real_actions_and_four_content_choices(window):
    assert window.media_workbench.isVisibleTo(window)
    assert window.media_capture_btn.isEnabled() and window.media_capabilities_btn.isEnabled()
    assert window.cb_audio.isChecked() and window.cb_documents.isChecked()
    assert "音频" in window._options_summary() and "文档" in window._options_summary()
    assert "媒体下载器" in window.windowTitle()
    assert not hasattr(window, "_media_capture_dialog")
    assert not window.sched.tasks


def test_audio_and_documents_are_part_of_snapshot_and_invalidation(window):
    window.input.setPlainText("https://example.test/episode.m4a")
    controller = window._input_controller_obj()
    before = window._input_snapshot()
    window.cb_audio.setChecked(False)
    after = window._input_snapshot()
    assert dict(before.options_view)["audios"] is True
    assert dict(after.options_view)["audios"] is False
    assert dict(after.options_view)["documents"] is True
    assert before.options_generation != after.options_generation
    assert controller is window._input_controller_obj()


def test_input_options_do_not_pollute_subscription_media_defaults(window):
    window.s.audios = False
    window.s.documents = True
    window.cb_audio.setChecked(True)
    window.cb_documents.setChecked(False)
    capture = window._task_options("sites", 0)
    subscription = window._sub_task_options("sites", SimpleNamespace(), True, True)
    assert capture.audios and not capture.documents
    assert not subscription.audios and subscription.documents


def test_accepted_snapshot_saves_its_audio_choices_not_later_controls(window):
    window.cb_audio.setChecked(False)
    window.cb_documents.setChecked(True)
    snapshot = window._input_snapshot()
    window.cb_audio.setChecked(True)
    window.cb_documents.setChecked(False)
    window._store_snapshot_choices(snapshot)
    assert window.s.audios is False and window.s.documents is True


def test_open_discovery_preserves_editor_and_only_uses_first_web_link(window):
    original = "magnet:?xt=urn:btih:" + "1" * 40 + "\nhttps://example.test/story\nhttps://example.test/other"
    window.input.setPlainText(original)
    QTest.mouseClick(window.media_capture_btn, Qt.LeftButton)
    dialog = window._media_capture_dialog
    assert dialog.initial_url == "https://example.test/story"
    assert window._open_media_capture() is dialog
    assert window.input.toPlainText() == original and not window.sched.tasks
    QTest.mouseClick(dialog.save, Qt.LeftButton)
    assert not window.sched.tasks


def test_explicit_selection_admits_once_and_scheduler_alone_updates_the_model(window):
    window.input.setPlainText("do-not-consume-this-source\nhttps://example.test/story")
    original = window.input.toPlainText()
    dialog = window._open_media_capture()
    callback = window.sched.on_change
    calls = []

    def changed(state):
        calls.append(state.id)
        callback(state)

    window.sched.on_change = changed
    dialog.selection = (audio(), audio())
    QTest.mouseClick(dialog.save, Qt.LeftButton)
    pump()
    assert len(window.sched.tasks) == window.model.rowCount() == len(calls) == 1
    task = next(iter(window.sched.tasks.values()))
    assert task.spec.platform == "sites" and task.spec.kind == "single"
    assert task.spec.options.media["selected"] is True
    assert task.spec.cookies is None and task.spec.proxy is None
    assert window._media_last_admission[0]["status"] == "added"
    QTest.mouseClick(dialog.save, Qt.LeftButton)
    pump()
    assert len(window.sched.tasks) == window.model.rowCount() == len(calls) == 1
    assert window._media_last_admission[0]["status"] == "already_queued"
    assert window.input.toPlainText() == original
    assert "synthetic-private" not in window.notices.current


def test_disabled_audio_selection_is_refused_without_creating_a_task(window):
    window.cb_audio.setChecked(False)
    dialog = window._open_media_capture()
    dialog.selection = (audio(),)
    QTest.mouseClick(dialog.save, Qt.LeftButton)
    assert not window.sched.tasks
    assert window._media_last_admission[0]["status"] == "refused"


@pytest.mark.parametrize("change", ["generation", "out_dir", "options", "quit", "stop_on_existing", "sleep"])
def test_reentrant_preparation_cannot_admit_a_changed_selection(window, monkeypatch, change):
    from cozone.core import media_admission

    dialog = window._open_media_capture()
    original = media_admission.create_media_spec

    def prepare(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "generation":
            dialog.generation += 1
        elif change == "out_dir":
            window.s.out_dir += "-changed"
        elif change == "options":
            window.cb_audio.setChecked(False)
        elif change == "stop_on_existing":
            window.s.stop_on_existing += 1
        elif change == "sleep":
            window.s.sleep["sites"] = float(window.s.sleep.get("sites", 0)) + 1
        else:
            window._quitting = True
        return result

    monkeypatch.setattr(media_admission, "create_media_spec", prepare)
    result = window._admit_media_selection(dialog, window._media_capture_serial, (audio(),))
    assert result[0]["status"] == "stale" and not window.sched.tasks


@pytest.mark.parametrize("boundary", ["admit", "notice"])
def test_late_option_change_does_not_save_preferences_from_a_retired_intent(window, monkeypatch, boundary):
    window.s.documents = False
    assert window.cb_documents.isChecked()
    dialog = window._open_media_capture()
    saves = []
    monkeypatch.setattr(window, "_save_input_choices", lambda: saves.append(True))
    if boundary == "admit":
        original = window.sched.on_change

        def changed(state):
            original(state)
            window.cb_audio.setChecked(False)

        window.sched.on_change = changed
    else:
        original_notice = window.notify

        def notify(*args, **kwargs):
            original_notice(*args, **kwargs)
            window.cb_audio.setChecked(False)

        monkeypatch.setattr(window, "notify", notify)
    result = window._admit_media_selection(dialog, window._media_capture_serial, (audio(),))
    assert result[0]["status"] == "added" and len(window.sched.tasks) == 1
    assert not saves and window.s.documents is False


def test_replaced_or_closed_dialog_cannot_admit_late_candidates(window):
    first = window._open_media_capture()
    serial = window._media_capture_serial
    first.close()
    second = window._open_media_capture()
    assert second is not first
    assert window._admit_media_selection(first, serial, (audio(),)) == ()
    pump()
    assert window._media_capture_dialog is second and not window.sched.tasks


def test_invalid_or_oversized_signal_payload_is_not_admitted(window):
    dialog = window._open_media_capture()
    serial = window._media_capture_serial
    assert window._admit_media_selection(dialog, serial, ({"url": "https://example.test/fake.mp3"},)) == ()
    assert window._admit_media_selection(dialog, serial, (audio(),) * 513) == ()
    assert not window.sched.tasks


def test_supported_types_viewer_and_shutdown_never_create_tasks(window):
    QTest.mouseClick(window.media_capabilities_btn, Qt.LeftButton)
    capabilities = window._media_capabilities_dialog
    dialog = window._open_media_capture()
    assert capabilities.isVisible() and dialog.isVisible() and not window.sched.tasks
    window._shutdown_media_capture()
    pump()
    assert window._media_capture_dialog is None and window._media_capabilities_dialog is None
    assert not window.sched.tasks


def test_main_window_shares_one_clock_and_releases_consumers_before_it(window):
    assert window.workspace_shell._frame_clock is window.frame_clock
    assert window.workspace_shell._motion_policy is window.motion_policy
    window._shutdown()
    assert window.frame_clock.diagnostics()["reason"] == "closed"
    assert not window.frame_clock.diagnostics()["running"]


def test_discovery_uses_resolved_sites_proxy_and_reopens_after_policy_change(window):
    window.s.use_system_proxy = False
    window.s.proxy_policy = {"sites": "custom"}
    window.s.proxy_custom = {"sites": "http://127.0.0.1:17891"}
    first = window._open_media_capture()
    assert first.proxy == window.s.proxy_for("sites") == "http://127.0.0.1:17891"
    window.s.proxy_policy["sites"] = "direct"
    second = window._open_media_capture()
    assert second is not first and first.closed and second.proxy is None


def test_captured_task_uses_selected_proxy_and_stale_proxy_session_cannot_admit(window):
    window.s.proxy_policy = {"sites": "custom"}
    window.s.proxy_custom = {"sites": "http://127.0.0.1:17891"}
    dialog = window._open_media_capture()
    dialog.selection = (audio(),)
    QTest.mouseClick(dialog.save, Qt.LeftButton)
    assert len(window.sched.tasks) == 1
    assert next(iter(window.sched.tasks.values())).spec.proxy == "http://127.0.0.1:17891"
    window.s.proxy_custom["sites"] = "http://127.0.0.1:17892"
    dialog.selection = (audio("two"),)
    QTest.mouseClick(dialog.save, Qt.LeftButton)
    assert len(window.sched.tasks) == 1


def test_platform_handoff_preserves_editor_returns_to_capture_and_never_starts(window, monkeypatch):
    original = "尚未提交的说明\nhttps://example.test/source"
    target = "https://v.qq.com/x/page/w0359j0eowu.html"
    window.input.setPlainText(original)
    dialog = window._open_media_capture()
    window.set_workspace("downloads")
    monkeypatch.setattr(window, "_add_tasks", lambda: pytest.fail("Platform handoff must not start downloads"))
    dialog.platform_requested.emit(target)
    assert window.input.toPlainText().startswith(original + "\n")
    assert window.input.toPlainText().splitlines()[-1] == target
    assert window.workspace_shell.current_workspace == "capture"
    assert window._media_capture_dialog is None
    assert not window.sched.tasks


@pytest.mark.parametrize("target", ["http://v.qq.com/x/page/w0359j0eowu.html",
    "https://v.qq.com.evil.test/x/page/w0359j0eowu.html", "https://v.qq.com/x/page/w0359j0eowu.html?token=private"])
def test_platform_handoff_rejects_noncanonical_or_stale_requests(window, target):
    original = "https://example.test/source"
    window.input.setPlainText(original)
    first = window._open_media_capture()
    first.platform_requested.emit(target)
    assert window.input.toPlainText() == original and not window.sched.tasks
    serial = window._media_capture_serial
    first.close()
    assert not window._route_media_platform(first, serial, "https://v.qq.com/x/page/w0359j0eowu.html")
    assert window.input.toPlainText() == original and not window.sched.tasks


def test_platform_handoff_rechecks_context_after_navigation_before_editing(window, monkeypatch):
    original = "尚未提交的说明"
    window.input.setPlainText(original)
    dialog = window._open_media_capture()
    navigate = window.set_workspace

    def changed(*args, **kwargs):
        result = navigate(*args, **kwargs)
        dialog.generation += 1
        return result

    monkeypatch.setattr(window, "set_workspace", changed)
    assert not window._route_media_platform(dialog, window._media_capture_serial,
                                           "https://v.qq.com/x/page/w0359j0eowu.html")
    assert window.input.toPlainText() == original and not window.sched.tasks

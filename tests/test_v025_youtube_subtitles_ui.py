"""Owned real Qt subtitle chooser: explicit lookup, full list and stale/cancel boundaries."""
import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication

from cozone.core.youtube_subtitles import SubtitleTrack
from cozone.gui.youtube_subtitles_dialog import YouTubeSubtitlesDialog
from tests import qt_helpers

URL = "https://www.youtube.com/watch?v=subtitle001"
VID = "subtitle001"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(predicate, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(.002)
    return bool(predicate())


def dispose(dialog):
    dialog.shutdown()
    dialog.close()
    dialog.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_explicit_read_shows_all_literal_languages_search_multiselect_and_none(fresh_appdata):
    calls = []
    rows = (SubtitleTrack("en", "<English> & raw", "manual", True),
            SubtitleTrack("en", "English automatic", "automatic", True),
            SubtitleTrack("zh-Hans", "简体中文", "translated", True),
            SubtitleTrack("ja", "日本語", "manual", False),
            *(SubtitleTrack(f"x-{i}", f"Language {i}", "automatic", True) for i in range(150)))
    def reader(url, **kwargs):
        calls.append(url)
        return VID, rows, ()
    dialog = YouTubeSubtitlesDialog(URL, reader=reader)
    try:
        dialog.show()
        QApplication.processEvents()
        assert calls == [] and dialog.table.rowCount() == 0
        dialog.read_button.click()
        assert pump(lambda: dialog.table.rowCount() == len(rows))
        assert calls == [URL] and dialog.table.item(0, 1).text() == "<English> & raw"
        assert not dialog.table.item(3, 0).flags() & Qt.ItemIsEnabled
        dialog.search.setText("简体")
        assert not dialog.table.isRowHidden(2) and dialog.table.isRowHidden(0)
        dialog.search.clear()
        import os
        from pathlib import Path
        evidence = os.environ.get("OG_V020_E2E_EVIDENCE_DIR")
        if evidence:
            directory = Path(evidence)
            directory.mkdir(parents=True, exist_ok=True)
            assert dialog.grab().save(str(directory / "youtube-subtitles-languages.png"))
        dialog.table.item(0, 0).setCheckState(Qt.Checked)
        dialog.table.item(2, 0).setCheckState(Qt.Checked)
        dialog.accept()
        assert dialog.choice == {"video_id": VID, "tracks": [
            {"language": "en", "source": "manual"}, {"language": "zh-Hans", "source": "translated"}]}
        assert "http" not in str(dialog.choice)
    finally:
        dispose(dialog)
    no_download = YouTubeSubtitlesDialog(URL, reader=reader)
    try:
        no_download.accept()
        assert no_download.choice is None and calls == [URL]
    finally:
        dispose(no_download)


def test_owner_change_and_cancel_drop_late_background_results_without_new_choice(fresh_appdata):
    gate, entered = threading.Event(), threading.Event()
    owner = [VID]
    def reader(url, **kwargs):
        entered.set()
        gate.wait(3)
        return VID, (SubtitleTrack("en", "English", "manual", True),), ()
    dialog = YouTubeSubtitlesDialog(URL, reader=reader, current_video=lambda: owner[0])
    try:
        dialog.start_read()
        assert pump(entered.is_set)
        owner[0] = "other000001"
        gate.set()
        assert pump(lambda: "已变化" in dialog.status.text())
        assert dialog.table.rowCount() == 0 and dialog.choice is None
        dialog.accept()
        assert dialog.choice is None
    finally:
        gate.set()
        dispose(dialog)
    gate.clear()
    entered.clear()
    cancelled = YouTubeSubtitlesDialog(URL, reader=reader)
    try:
        cancelled.start_read()
        assert pump(entered.is_set)
        cancelled.cancel_read.click()
        gate.set()
        assert "已取消" in cancelled.status.text() and cancelled.choice is None
        assert pump(lambda: cancelled._worker is None)
        assert cancelled.table.rowCount() == 0
    finally:
        gate.set()
        dispose(cancelled)


def test_empty_error_warning_and_timeout_feedback_are_distinct(fresh_appdata):
    def empty(url, **kwargs):
        return VID, (), ("匿名访问提示",)
    dialog = YouTubeSubtitlesDialog(URL, reader=empty)
    try:
        dialog.start_read()
        assert pump(lambda: "未返回可选字幕" in dialog.status.text())
        assert "可能不完整" in dialog.status.text() and "匿名访问提示" in dialog.status.text()
    finally:
        dispose(dialog)
    def fail(url, **kwargs):
        raise ValueError("owned metadata failure")
    dialog = YouTubeSubtitlesDialog(URL, reader=fail)
    try:
        dialog.start_read()
        assert pump(lambda: "读取失败" in dialog.status.text())
        assert "owned metadata failure" in dialog.status.text()
    finally:
        dispose(dialog)
    gate = threading.Event()
    def delayed(url, **kwargs):
        gate.wait(3)
        return VID, (), ()
    dialog = YouTubeSubtitlesDialog(URL, reader=delayed)
    try:
        dialog.start_read()
        dialog._deadline.start(1)
        assert pump(lambda: "读取超时" in dialog.status.text())
        assert dialog.choice is None
    finally:
        gate.set()
        dispose(dialog)


def test_real_main_input_admission_binds_only_its_original_video_and_serializes_choice(monkeypatch, fresh_appdata, og_tmp):
    from cozone.core.settings import Settings
    from cozone.gui.main_window import MainWindow
    settings = Settings.load()
    settings.out_dir = str(og_tmp / "downloads")
    settings.check_updates = settings.auto_update_kernel = settings.health_probe = settings.autostart = False
    settings.restore_tasks = settings.watch_clipboard = False
    window = MainWindow(settings)
    window.sched.set_paused(True)
    try:
        assert pump(lambda: window._bulk_initial_summary_received)
        window.input.setPlainText(URL)
        choice = {"video_id": VID, "tracks": [{"language": "en", "source": "manual"}]}
        window._youtube_subtitle_choice = choice
        window._input_options_changed()
        assert "字幕 1 项" in window._options_summary()
        window._add_tasks()
        assert pump(lambda: bool(window.sched.tasks))
        state = next(iter(window.sched.tasks.values()))
        assert state.spec.url == URL and state.spec.options.youtube_subtitles == choice
        assert state.spec.to_dict()["options"]["youtube_subtitles"] == choice
        window.input.setPlainText("https://www.youtube.com/watch?v=other000001")
        assert window._youtube_subtitle_choice is None
        assert state.spec.options.youtube_subtitles == choice
        assert window.youtube_subtitles_button.text() == "选择 YouTube 字幕…"
    finally:
        window._shutdown()
        window.hide()
        window.deleteLater()
        qt_helpers.flush_deferred_deletes()

"""Actual main-window consent and scheduler boundary, with inert Qt source pages."""
from __future__ import annotations

from dataclasses import replace
from types import ModuleType
import sys

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, Signal, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QVBoxLayout, QWidget

from cozone.core.aggregation_models import CatalogItem, DownloadOption
from cozone.core.audio_quality import AudioQuality
from cozone.core.settings import Settings
from cozone.gui.main_window import MainWindow
from tests import qt_helpers


class Registry:
    def __init__(self, kind, *, sources=None, fetch=None):
        self.kind, self.sources = kind, sources


class Store:
    load_calls = 0
    save_calls = 0

    def __init__(self, root):
        self.root = root

    def load(self):
        type(self).load_calls += 1
        return ()


class Controller(QObject):
    search_finished = Signal(int, object)
    detail_finished = Signal(int, object, object)
    failed = Signal(int, str)
    busy_changed = Signal(bool)
    provider_infos = ()

    def __init__(self, kind, *, registry=None, proxy=None, parent=None):
        super().__init__(parent)
        self.kind, self.registry, self.proxy = kind, registry, proxy
        self.generation = 0
        self.closed = False
        self.updates = 0

    def cancel(self):
        self.generation += 1

    def update_context(self, *, registry, proxy):
        self.cancel()
        self.registry, self.proxy = registry, proxy
        self.updates += 1

    def close(self):
        if not self.closed:
            self.cancel()
            self.closed = True


class Surface(QWidget):
    download_requested = Signal(object)
    manage_sources_requested = Signal()
    status_message = Signal(str)
    connect_source_requested = Signal(str)

    def __init__(self, parent=None, *, controller=None, confirm_downloads=None, connection_presets=()):
        super().__init__(parent)
        self.controller = controller
        self.confirm_downloads = confirm_downloads
        self.connection_presets = connection_presets
        self.generation = 1
        self.closed = False
        self.lossless_only = True
        self.selection = ()
        self.confirmed = False
        self.resets = 0
        self.save = QPushButton("加入所选下载", self)
        layout = QVBoxLayout(self)
        layout.addWidget(self.save)
        self.save.clicked.connect(self._save)

    def _save(self):
        self.confirmed = self.confirm_downloads(self.selection)
        if self.confirmed:
            for pair in self.selection:
                self.download_requested.emit(pair)

    def reset_context(self):
        self.generation += 1
        self.selection = ()
        self.resets += 1

    def close_workspace(self):
        if not self.closed:
            self.closed = True
            self.generation += 1
            self.controller.close()


class SourcesDialog(QDialog):
    connect_source_requested = Signal(str)
    response = QDialog.Rejected
    callback = None
    shutdowns = 0

    def __init__(self, parent=None, *, kind, store, proxy=None, connection_presets=()):
        super().__init__(parent)
        self.kind, self.store, self.proxy = kind, store, proxy
        self.connection_presets = connection_presets

    def exec(self):
        callback = type(self).callback
        if callback:
            callback(self)
        return type(self).response

    def shutdown(self):
        type(self).shutdowns += 1


def pump():
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def window(app, og_tmp, fresh_appdata, monkeypatch):
    monkeypatch.setattr(MainWindow, "_startup_hooks", lambda self: None)
    for name, values in (
        ("cozone.core.aggregation_sources", dict(SourceStore=Store, SourceRegistry=Registry)),
        ("cozone.gui.aggregation_controller", dict(AggregationController=Controller)),
        ("cozone.gui.music_workspace", dict(MusicWorkspace=Surface)),
        ("cozone.gui.ebook_workspace", dict(EbookWorkspace=Surface)),
        ("cozone.gui.aggregation_sources_dialog", dict(AggregationSourcesDialog=SourcesDialog)),
    ):
        module = ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)
    Store.load_calls = Store.save_calls = SourcesDialog.shutdowns = 0
    SourcesDialog.response, SourcesDialog.callback = QDialog.Rejected, None
    settings = Settings(out_dir=str(og_tmp / "downloads"), check_updates=False, restore_tasks=False,
                        minimize_to_tray=False, watch_clipboard=False, auto_update_kernel=False,
                        use_system_proxy=False, max_tasks=0, onboarding_state="done")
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


def choice(kind="music", item_id="track-one", option_id="original", **option_changes):
    audio = kind == "music"
    suffix = "flac" if audio else "pdf"
    item = CatalogItem("fixture", item_id, kind, "合成曲目" if audio else "合成书籍",
                       creators=("合成作者",), source_url=f"https://example.test/item/{item_id}",
                       evidence=("synthetic:catalog",))
    option = DownloadOption("fixture", item_id, option_id, title=item.title,
                            url=f"https://files.example.test/{item_id}.{suffix}?token=synthetic-private",
                            format=suffix, mime="audio/flac" if audio else "application/pdf",
                            quality=AudioQuality(codec="flac", container="flac", lossless=True,
                                                 sample_rate=96000, bit_depth=24) if audio else None,
                            availability="public", source_url=item.source_url,
                            evidence=("synthetic:original-file",))
    return item, replace(option, **option_changes)


def workspace(window, kind="music"):
    return window.set_workspace(kind)


def test_real_main_has_five_lazy_workspaces_and_no_source_store_read_before_visit(window):
    assert window.workspace_shell.workspace_keys == ("capture", "resources", "downloads", "music", "ebooks")
    assert Store.load_calls == 0 and not hasattr(window, "music_workspace")
    assert not window.sched.tasks
    page = workspace(window)
    assert page is window.music_workspace
    assert workspace(window) is page and Store.load_calls == 1
    assert not window.sched.tasks and Store.save_calls == 0


@pytest.mark.parametrize("kind", ("music", "ebooks"))
def test_cancelled_real_confirmation_admits_zero_and_does_not_create_output(window, monkeypatch, kind):
    page = workspace(window, kind)
    page.selection = (choice(kind),)
    calls = []
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda *args: calls.append(args) or False)
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert len(calls) == 1 and not page.confirmed
    assert not window.sched.tasks
    from pathlib import Path

    assert not Path(window.s.out_dir).exists()


def test_unapproved_signal_and_old_exact_approval_cannot_be_replayed(window, monkeypatch):
    page = workspace(window)
    pair = choice()
    page.download_requested.emit(pair)
    assert not window.sched.tasks
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda *_: True)
    page.selection = (pair,)
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert page.confirmed and len(window.sched.tasks) == 1
    page.download_requested.emit(pair)
    assert len(window.sched.tasks) == 1
    assert not window._collection_pages["music"].permits


def test_two_tracks_share_one_confirmation_and_existing_scheduler_only(window, monkeypatch):
    page = workspace(window)
    page.selection = (choice(item_id="track-one"), choice(item_id="track-two"))
    requests = []
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda kind, specs: requests.append((kind, specs)) or True)
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert len(requests) == 1 and len(requests[0][1]) == 2
    assert len(window.sched.tasks) == 2
    assert [row["status"] for row in window._collection_last_admission] == ["added", "added"]
    for state in window.sched.tasks.values():
        assert state.spec.platform == "sites" and state.spec.kind == "single"
        assert state.spec.cookies is None and state.spec.options.media["collection"]["kind"] == "music"


def test_stable_duplicate_keeps_existing_quality_path_and_proxy_and_tells_the_user(window, monkeypatch):
    from cozone.core.collection_admission import create_collection_spec

    item, old_option = choice()
    old_root = window.s.out_dir + "-original"
    old_proxy = "http://127.0.0.1:7898"
    old_spec = create_collection_spec(item, old_option, old_root, selected=True,
                                      lossless_only=False, proxy=old_proxy)
    original = window.sched.admit(old_spec, intent_id="synthetic-existing")
    assert original.created
    before = window.sched.tasks[original.task_id].spec.to_dict()
    assert before["options"]["media"]["collection"]["lossless_only"] is False
    window.s.out_dir += "-new-selection"
    monkeypatch.setattr(window.s, "proxy_for", lambda _platform: "http://127.0.0.1:7899")
    page = workspace(window)
    renewed = replace(old_option, url=old_option.url + "&renewed=1")
    page.selection = ((item, renewed),)
    requested = []
    notices = []
    monkeypatch.setattr(window, "notify", lambda text, **_kwargs: notices.append(text))
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda kind, specs: requested.extend(specs) or True)
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert page.confirmed and len(requested) == 1
    assert requested[0].out_dir == window.s.out_dir
    assert requested[0].options.media["collection"]["lossless_only"] is True
    assert requested[0].proxy == "http://127.0.0.1:7899"
    assert len(window.sched.tasks) == 1
    observation = window._collection_last_admission[-1]
    assert observation["status"] == "already_queued" and observation["task_id"] == original.task_id
    assert window.sched.tasks[original.task_id].spec.to_dict() == before
    QTest.qWait(5)
    pump()
    assert any("沿用该任务原有设置和保存位置" in text for text in notices)
    assert not any("已加入" in text for text in notices)


@pytest.mark.parametrize("change", ("out_dir", "speed", "reserve", "proxy", "page", "controller", "quit", "close"))
def test_modal_reentry_invalidates_the_complete_context(window, monkeypatch, change):
    page = workspace(window)
    page.selection = (choice(),)

    def ask(*_args):
        if change == "out_dir":
            window.s.out_dir += "-changed"
        elif change == "speed":
            window.s.speed_limit_kb += 1
        elif change == "reserve":
            window.s.min_free_gb = float(window.s.min_free_gb) + 1
        elif change == "proxy":
            monkeypatch.setattr(window.s, "proxy_for", lambda _platform: "http://127.0.0.1:7899")
        elif change == "page":
            page.generation += 1
        elif change == "controller":
            page.controller.cancel()
        elif change == "quit":
            window._quitting = True
        else:
            page.close_workspace()
        return True

    monkeypatch.setattr(window, "_ask_collection_downloads", ask)
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert not page.confirmed and not window.sched.tasks


@pytest.mark.parametrize("change", ("signed_url", "quality", "recording"))
def test_same_option_identity_cannot_replace_approved_bytes(window, monkeypatch, change):
    page = workspace(window)
    pair = choice()
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda *_: True)
    assert page.confirm_downloads((pair,))
    item, option = pair
    if change == "signed_url":
        option = replace(option, url=option.url + "-changed")
    elif change == "quality":
        option = replace(option, quality=replace(option.quality, bit_depth=16))
    else:
        option = replace(option, recording_id="another-recording")
    page.download_requested.emit((item, option))
    page.download_requested.emit(pair)
    assert not window.sched.tasks and not window._collection_pages["music"].permits


def test_positive_one_shot_expiry_refuses_a_later_queued_signal(window, monkeypatch):
    page = workspace(window)
    pair = choice()
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda *_: True)
    assert page.confirm_downloads((pair,))
    QTest.qWait(5)
    pump()
    page.download_requested.emit(pair)
    assert not window.sched.tasks


def test_admission_preparation_reentry_cannot_use_a_consumed_permission(window, monkeypatch):
    from cozone.core import collection_admission

    page = workspace(window)
    pair = choice()
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda *_: True)
    assert page.confirm_downloads((pair,))
    original = collection_admission.create_collection_spec

    def prepare(*args, **kwargs):
        page.download_requested.emit(pair)
        result = original(*args, **kwargs)
        page.generation += 1
        return result

    monkeypatch.setattr(collection_admission, "create_collection_spec", prepare)
    page.download_requested.emit(pair)
    assert not window.sched.tasks and not window._collection_pages["music"].permits


def test_partial_approved_batch_stops_after_scheduler_callback_changes_settings(window, monkeypatch):
    page = workspace(window)
    page.selection = (choice(item_id="track-one"), choice(item_id="track-two"))
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda *_: True)
    original = window.sched.on_change

    def changed(state):
        original(state)
        window.s.out_dir += "-changed"

    window.sched.on_change = changed
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert len(window.sched.tasks) == 1
    assert not window._collection_pages["music"].permits


def test_music_options_do_not_inherit_capture_content_or_date_controls(window, monkeypatch):
    window.cb_audio.setChecked(False)
    window.cb_documents.setChecked(False)
    page = workspace(window)
    page.selection = (choice(),)
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda *_: True)
    QTest.mouseClick(page.save, Qt.LeftButton)
    state = next(iter(window.sched.tasks.values()))
    options = state.spec.options
    assert options.audios and not options.images and not options.videos and not options.documents
    assert options.max_items == 1 and options.date_from is options.date_to is None


def test_actual_confirmation_is_one_plain_text_dialog_with_destination_and_quality(window):
    page = workspace(window)
    item, option = choice()
    page.selection = ((replace(item, title="<b>合成曲目</b>"), option),)
    seen = []

    def decline():
        for dialog in QApplication.topLevelWidgets():
            if isinstance(dialog, QMessageBox) and dialog.parent() is window:
                seen.append((dialog.textFormat(), dialog.text(), dialog.informativeText(), dialog.detailedText()))
                dialog.done(QMessageBox.No)

    QTimer.singleShot(10, decline)
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert len(seen) == 1 and seen[0][0] == Qt.PlainText
    assert window.s.out_dir in seen[0][1]
    assert "fixture" in seen[0][2] and "96" in seen[0][2]
    assert "synthetic-private" not in " ".join(seen[0][1:])
    assert not page.confirmed and not window.sched.tasks


def test_skip_note_mutation_during_modal_invalidates_approval_without_page_generation_change(window, monkeypatch):
    page = workspace(window)
    page.confirmation_notes = ("已有曲目未提供无损版本", 123, {"bad": "not plain text"})
    page.selection = (choice(),)

    def changed(*_args):
        page.confirmation_notes = ("不同的批量跳过说明",)
        return True

    monkeypatch.setattr(window, "_ask_collection_downloads", changed)
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert not page.confirmed and not window.sched.tasks


def test_refresh_collection_task_never_queries_saved_cookie_choices(window, monkeypatch):
    from cozone.core.collection_admission import create_collection_spec

    pair = choice()
    spec = create_collection_spec(*pair, window.s.out_dir, selected=True, lossless_only=True)
    monkeypatch.setattr(window.s, "cookie_spec", lambda *_: pytest.fail("collection must stay anonymous"))
    window._refresh_spec(spec)
    assert spec.cookies is None and spec.options.media["collection"]["kind"] == "music"


def test_source_dialog_cancel_does_not_reload_and_accept_invalidates_both_pages(window):
    music, ebooks = workspace(window), workspace(window, "ebooks")
    before = Store.load_calls
    assert window._open_collection_sources("music") is False
    assert Store.load_calls == before and music.resets == ebooks.resets == 0
    SourcesDialog.response = QDialog.Accepted
    assert window._open_collection_sources("music") is True
    assert Store.load_calls == before + 1
    assert music.resets == ebooks.resets == 1
    assert music.controller.updates == ebooks.controller.updates == 1


def test_proxy_settings_commit_preserves_controller_identity_and_capture_hook(window, monkeypatch):
    page = workspace(window)
    original = page.controller
    monkeypatch.setattr(window.s, "proxy_for", lambda _platform: "http://127.0.0.1:7899")
    window._input_settings_committed("settings_changed")
    assert page.controller is original and original.proxy == "http://127.0.0.1:7899"
    assert page.resets == 1 and window._collection_settings_revision == 1


def test_close_during_source_modal_does_not_reload_or_admit(window):
    page = workspace(window)
    before = Store.load_calls
    SourcesDialog.response = QDialog.Accepted
    SourcesDialog.callback = lambda dialog: window._shutdown_collections()
    assert window._open_collection_sources("music") is False
    assert Store.load_calls == before and page.closed and page.controller.closed
    assert not window.sched.tasks and not window._collection_pages["music"].permits


def test_nested_confirm_is_refused_without_overwriting_the_outer_approval(window, monkeypatch):
    page = workspace(window)
    pair = choice()
    attempts = []

    def ask(*_args):
        attempts.append(page.confirm_downloads((choice(item_id="other"),)))
        return True

    monkeypatch.setattr(window, "_ask_collection_downloads", ask)
    page.selection = (pair,)
    QTest.mouseClick(page.save, Qt.LeftButton)
    assert attempts == [False] and len(window.sched.tasks) == 1


def test_close_and_late_page_signal_cannot_admit(window, monkeypatch):
    page = workspace(window)
    pair = choice()
    monkeypatch.setattr(window, "_ask_collection_downloads", lambda *_: True)
    assert page.confirm_downloads((pair,))
    window._shutdown_collections()
    page.download_requested.emit(pair)
    assert page.closed and not window.sched.tasks

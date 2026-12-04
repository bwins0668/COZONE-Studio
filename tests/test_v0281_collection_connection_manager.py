"""Grant, immutable-consent and real local-pipe ownership for browser sources.

The browser double below isolates the manager's queue contract. Actual Chromium
cookie/login/native-download scenarios live in the browser module's own tests.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QTimer, Signal
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core.collection_connection import (ConnectionPreset, connection_intent_digest,
                                                connection_output_path, connection_presets)
from cozone.core.collection_connection_ipc import (open_client_from_environment, receive_message,
                                                    send_message)
from cozone.core.errors import UnsupportedError
from cozone.core.models import TaskOptions
from cozone.gui.collection_connection_dialog import CollectionConnectionManager
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def spin(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if predicate():
            return
        time.sleep(0.005)
    assert predicate(), "controlled connection operation did not terminate"


class Browser(QWidget):
    links_ready = Signal(object)
    transfer_progress = Signal(str, int, int)
    transfer_finished = Signal(str, object)
    notice = Signal(str)
    closed = Signal()
    download_offered = Signal(object)

    instances = []
    delay_close = False

    def __init__(self, preset, parent=None):
        super().__init__(parent)
        self.preset = preset
        self.generation = 1
        self.urls = []
        self.starts = []
        self.cancelled = []
        self.is_closed = False
        self.instances.append(self)

    def navigate(self, url):
        self.urls.append(url)
        self.generation += 1

    def collect_links(self):
        self.links_ready.emit({"generation": self.generation,
                              "page_url": self.preset.homepage + "/book/one",
                              "links": ({"url": self.preset.homepage + "/files/one.pdf?signature=ram-only",
                                         "text": "Controlled public-domain sample", "mime": "application/pdf",
                                         "page_url": self.preset.homepage + "/book/one"},)})

    def start_transfer(self, task_id, url, directory, name, maximum):
        self.starts.append((task_id, url, directory, name, maximum))
        path = Path(directory) / name
        raw = b"%PDF-1.4\ncontrolled-manager-pipe-only\n%%EOF\n"
        path.write_bytes(raw)
        self.transfer_progress.emit(task_id, len(raw), len(raw))
        self.transfer_finished.emit(task_id, {"ok": True, "cancelled": False,
            "job_id": task_id, "generation": self.generation, "state": "completed",
            "path": str(path), "url": url, "mime": "application/pdf",
            "received_bytes": len(raw), "total_bytes": len(raw), "error": "",
            "terminal_confirmed": True})

    def cancel_transfer(self, task_id):
        self.cancelled.append(task_id)

    def close_connection(self):
        if not self.is_closed and not self.delay_close:
            self.finish_close()

    def finish_close(self):
        if not self.is_closed:
            self.is_closed = True
            self.closed.emit()


def presets(kind):
    if kind == "ebooks":
        return (ConnectionPreset("controlled-books", "Controlled books", kind, "isolated manager contract",
            "controlled_books", "https://example.test", "https://example.test/login", True, False),
            ConnectionPreset("other-books", "Other controlled source", kind, "second source",
            "other_books", "https://other.test", "https://other.test/login", True, False))
    return (ConnectionPreset("controlled-music", "Controlled music", kind, "isolated music contract",
        "controlled_music", "https://example.test", "https://example.test/login", True, False),)


@pytest.fixture
def manager(app):
    Browser.instances.clear()
    Browser.delay_close = False
    value = CollectionConnectionManager(browser_factory=Browser, _preset_provider=presets)
    value.owner_guard_factory = lambda spec: lambda: True
    yield value
    Browser.delay_close = False
    for browser in tuple(Browser.instances):
        try:
            browser.finish_close()
        except RuntimeError:
            pass
    value.close()
    spin(lambda: value.physical_active_count == 0)
    value.close()
    value.deleteLater()
    QApplication.processEvents()


def offered(manager, kind="ebooks", *, lossless=False):
    chosen = []
    manager.selection_ready.connect(chosen.append)
    request = manager.open_source(kind=kind, provider_id=presets(kind)[0].id, lossless_only=lossless)
    assert not chosen
    spin(lambda: bool(Browser.instances))
    dialog = manager._dialogs[request]
    browser = Browser.instances[-1]
    browser.collect_links()
    dialog._offer()
    assert len(chosen) == 1
    return chosen[0], dialog, browser


def test_open_is_nonmodal_and_cancelled_picker_has_no_profile_or_leftover_window(manager):
    request = manager.open_source(kind="ebooks")
    assert request in manager._dialogs and not Browser.instances
    manager.cancel_request(request)
    spin(lambda: request not in manager._dialogs)
    assert not Browser.instances and not manager._offers


def test_reading_candidates_and_declining_selection_never_starts_payload(manager, og_tmp):
    selection, dialog, browser = offered(manager)
    spec = manager.preview_spec(selection, str(og_tmp))
    assert spec.id == selection.spec_id
    assert manager.output_path(spec) == connection_output_path(spec)
    assert not browser.starts
    assert list(og_tmp.iterdir()) == []
    assert manager._offers[selection.grant_id].spec is None
    manager.discard_selection(selection)
    assert not manager.is_selection_current(selection)
    assert not browser.starts and list(og_tmp.iterdir()) == []


def test_confirmed_snapshot_is_not_mutated_by_returned_scheduler_spec(manager, og_tmp):
    selection, _dialog, _browser = offered(manager)
    preview = manager.preview_spec(selection, str(og_tmp))
    actual = manager.create_spec(selection, str(og_tmp), selected=True)
    assert actual.to_dict() == preview.to_dict()
    actual.out_dir = str(og_tmp / "not-approved")
    with pytest.raises(UnsupportedError):
        manager.worker_environment(actual)
    assert manager._offers[selection.grant_id].spec.out_dir == str(og_tmp)


def test_modal_generation_change_expiry_and_revocation_fail_closed(manager, og_tmp):
    selection, _dialog, browser = offered(manager)
    browser.generation += 1
    assert not manager.is_selection_current(selection)
    with pytest.raises(UnsupportedError):
        manager.create_spec(selection, str(og_tmp), selected=True)
    assert not browser.starts


def test_cancelled_admission_releases_only_new_grant(manager, og_tmp):
    selection, _dialog, _browser = offered(manager)
    spec = manager.create_spec(selection, str(og_tmp), selected=True)
    manager.admission_result(spec, False)
    assert selection.grant_id not in manager._offers


def test_source_switch_cannot_hide_or_close_new_source_window(manager):
    request = manager.open_source(kind="ebooks", provider_id="controlled-books")
    spin(lambda: len(Browser.instances) == 1)
    dialog = manager._dialogs[request]
    old = Browser.instances[0]
    dialog.source_combo.setCurrentIndex(1)
    dialog._open()
    assert len(Browser.instances) == 2
    assert dialog.isVisible()
    assert Browser.instances[1].preset.id == "other-books"
    old.finish_close()
    QApplication.processEvents()
    assert dialog.isVisible()


def test_reopening_a_closing_source_creates_fresh_browser(manager):
    request = manager.open_source(kind="ebooks", provider_id="controlled-books")
    spin(lambda: len(Browser.instances) == 1)
    dialog = manager._dialogs[request]
    old_session = manager._sessions[dialog.session_id]
    old_session.closing = True
    dialog._open()
    assert len(Browser.instances) == 2
    assert manager._sessions[dialog.session_id] is not old_session
    assert dialog.isVisible()


def test_private_download_path_does_not_enter_task_metadata(manager, og_tmp):
    request = manager.open_source(kind="ebooks", provider_id="controlled-books")
    spin(lambda: bool(Browser.instances))
    dialog = manager._dialogs[request]
    chosen = []
    manager.selection_ready.connect(chosen.append)
    manager._offer_link(dialog, {"url": "https://example.test/private/download/path-token-should-stay-in-ram.pdf",
        "text": "source PDF", "page_url": "https://example.test/private/path-token-should-stay-in-ram"}, "pdf")
    assert len(chosen) == 1
    spec = manager.preview_spec(chosen[0], str(og_tmp))
    assert spec.url == "https://example.test/"
    assert "path-token-should-stay-in-ram" not in str(spec.to_dict())


def test_physical_close_waits_for_browser_closed_and_parent_destruction_is_safe(manager):
    Browser.delay_close = True
    request = manager.open_source(kind="ebooks", provider_id="controlled-books")
    spin(lambda: bool(Browser.instances))
    assert manager.close() is False
    assert manager.close_outcome == "closing" and manager.physical_active_count > 0
    Browser.instances[0].finish_close()
    manager._expire()
    assert manager.close_outcome == "closed"
    assert manager.physical_active_count == 0


def test_no_live_scheduler_guard_or_changed_owner_gets_no_credentials(manager, og_tmp):
    selection, _dialog, _browser = offered(manager)
    spec = manager.create_spec(selection, str(og_tmp), selected=True)
    manager.owner_guard_factory = None
    with pytest.raises(UnsupportedError):
        manager.worker_environment(spec)
    manager.owner_guard_factory = lambda value: lambda: False
    with pytest.raises(UnsupportedError):
        manager.worker_environment(spec)


def test_strict_music_policy_cannot_offer_mp3_without_new_user_policy(manager):
    request = manager.open_source(kind="music", provider_id="controlled-music", lossless_only=True)
    spin(lambda: bool(Browser.instances))
    dialog = manager._dialogs[request]
    chosen = []
    manager.selection_ready.connect(chosen.append)
    manager._offer_link(dialog, {"url": "https://example.test/music/file.mp3",
        "text": "source music", "page_url": "https://example.test/music/one"}, "mp3")
    assert chosen == [] and manager._offers == {}
    manager._offer_link(dialog, {"url": "https://example.test/music/file.flac",
        "text": "source FLAC", "page_url": "https://example.test/music/one"}, "flac")
    assert len(chosen) == 1 and chosen[0].lossless_only is True
    assert chosen[0].quality.lossless is True and chosen[0].quality.verified is False


def test_fixed_official_cdn_is_bound_to_offer_and_not_custom_source(manager, og_tmp):
    preset = next(preset for preset in connection_presets("music") if preset.id == "commons-music-account")
    manager._preset_provider = lambda kind: (preset,) if kind == "music" else presets(kind)
    chosen = []
    manager.selection_ready.connect(chosen.append)
    request = manager.open_source(kind="music", provider_id=preset.id, lossless_only=True)
    spin(lambda: bool(Browser.instances))
    dialog = manager._dialogs[request]
    manager._offer_link(dialog, {"url": "https://upload.wikimedia.org/wikipedia/commons/a/ab/controlled.flac",
        "text": "Public FLAC", "page_url": "https://commons.wikimedia.org/wiki/File:Controlled.flac"}, "flac")
    assert len(chosen) == 1
    serialized = manager.preview_spec(chosen[0], str(og_tmp)).to_dict()
    assert "upload.wikimedia.org" not in str(serialized)
    assert "file_policy_digest" in str(serialized)
    manager._offer_link(dialog, {"url": "https://upload.wikimedia.org.evil.invalid/payload.flac",
        "text": "not official", "page_url": "https://commons.wikimedia.org/wiki/File:Controlled.flac"}, "flac")
    assert len(chosen) == 1


def test_real_pipe_claim_does_not_publish_or_delete_worker_owned_stage(manager, og_tmp):
    selection, _dialog, browser = offered(manager)
    spec = manager.create_spec(selection, str(og_tmp), selected=True)
    environment = manager.worker_environment(spec)
    parent = connection_output_path(spec).parent
    parent.mkdir(parents=True)
    directory = parent / (".og-connection-" + "a" * 32)
    directory.mkdir()
    path = directory / "payload.part"
    received, errors = [], []

    def client():
        connection = None
        try:
            connection = open_client_from_environment(environ=environment, timeout=3)
            send_message(connection, {"v": 1, "t": "hello", "task_id": spec.id,
                "grant_id": selection.grant_id, "intent_digest": connection_intent_digest(selection),
                "stage": {"directory": str(directory), "path": str(path), "max_bytes": 1024 ** 3}})
            while True:
                message = receive_message(connection, timeout=3)
                received.append(message)
                if message["t"] == "completed":
                    send_message(connection, {"v": 1, "t": "claim"})
                elif message["t"] == "claimed":
                    assert path.read_bytes().startswith(b"%PDF-")
                    send_message(connection, {"v": 1, "t": "release", "published": False})
                elif message["t"] == "released":
                    break
        except BaseException as error:
            errors.append(repr(error))
        finally:
            if connection is not None:
                connection.close()

    thread = threading.Thread(target=client)
    thread.start()
    spin(lambda: not thread.is_alive(), 8)
    thread.join()
    spin(lambda: not manager._jobs)
    assert errors == []
    assert [event["t"] for event in received] == ["ready", "progress", "completed", "claimed", "released"]
    assert path.is_file() and not connection_output_path(spec).exists()
    assert selection.grant_id not in manager._offers
    assert len(browser.starts) == 1
    path.unlink(); directory.rmdir()


def test_attempt_channel_cannot_claim_another_confirmed_grant(manager, og_tmp):
    first, dialog, browser = offered(manager)
    later = []
    manager.selection_ready.connect(later.append)
    manager._offer_link(dialog, {"url": "https://example.test/files/two.pdf",
        "text": "second file", "page_url": "https://example.test/book/two"}, "pdf")
    second = later[-1]
    first_spec = manager.create_spec(first, str(og_tmp), selected=True)
    second_spec = manager.create_spec(second, str(og_tmp), selected=True)
    first_env = manager.worker_environment(first_spec)
    second_env = manager.worker_environment(second_spec)
    assert first_env["COZONE_COLLECTION_PIPE"] != second_env["COZONE_COLLECTION_PIPE"]
    assert first_env["COZONE_COLLECTION_NONCE"] != second_env["COZONE_COLLECTION_NONCE"]
    parent = connection_output_path(second_spec).parent
    parent.mkdir(parents=True)
    directory = parent / (".og-connection-" + "b" * 32)
    directory.mkdir()
    messages, errors = [], []

    def mismatched_client():
        connection = None
        try:
            connection = open_client_from_environment(environ=first_env, timeout=3)
            send_message(connection, {"v": 1, "t": "hello", "task_id": second_spec.id,
                "grant_id": second.grant_id, "intent_digest": connection_intent_digest(second),
                "stage": {"directory": str(directory), "path": str(directory / "payload.part"),
                          "max_bytes": 1024 ** 3}})
            messages.append(receive_message(connection, timeout=3))
        except BaseException as error:
            errors.append(type(error).__name__)
        finally:
            if connection is not None:
                connection.close()

    thread = threading.Thread(target=mismatched_client)
    thread.start(); spin(lambda: not thread.is_alive(), 6); thread.join()
    assert errors == []
    assert len(messages) == 1 and messages[0]["t"] == "error"
    assert browser.starts == [] and not manager._jobs
    assert list(directory.iterdir()) == []
    directory.rmdir()


def test_changed_queue_owner_cannot_start_native_transfer(manager, og_tmp):
    selection, _dialog, browser = offered(manager)
    spec = manager.create_spec(selection, str(og_tmp), selected=True)
    owner = {"current": True}
    manager.owner_guard_factory = lambda value: lambda: owner["current"]
    environment = manager.worker_environment(spec)
    owner["current"] = False
    parent = connection_output_path(spec).parent
    parent.mkdir(parents=True)
    directory = parent / (".og-connection-" + "c" * 32)
    directory.mkdir()
    results = []

    def stale_client():
        connection = None
        try:
            connection = open_client_from_environment(environ=environment, timeout=2)
            send_message(connection, {"v": 1, "t": "hello", "task_id": spec.id,
                "grant_id": selection.grant_id, "intent_digest": connection_intent_digest(selection),
                "stage": {"directory": str(directory), "path": str(directory / "payload.part"),
                          "max_bytes": 1024 ** 3}})
            results.append(receive_message(connection, timeout=2)["t"])
        except (ValueError, OSError, EOFError):
            results.append("closed")
        finally:
            if connection is not None:
                connection.close()

    thread = threading.Thread(target=stale_client)
    thread.start(); spin(lambda: not thread.is_alive(), 6); thread.join()
    assert results in (["error"], ["closed"])
    assert browser.starts == [] and list(directory.iterdir()) == []
    directory.rmdir()

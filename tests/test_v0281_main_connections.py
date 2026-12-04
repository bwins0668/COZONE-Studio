"""Real Main/Scheduler consent boundary with a credential-free RAM connection double.

The manager's actual browser, IPC and authenticated transfer have separate
tests. These cases never open a browser, connect to an account or launch a
download. They retain the real immutable connection DTO and pure spec builder.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sys
import threading
import time
from types import ModuleType

import pytest
from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from cozone.core.audio_quality import AudioQuality
from cozone.core.collection_connection import (
    ConnectionSelection, connection_from_spec, connection_output_path, connection_presets,
    create_connection_spec,
)
from cozone.core.models import TaskSpec
from cozone.core import scheduler as scheduler_module
from cozone.core.scheduler import CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED
from tests.test_v028_main_collections import (  # noqa: F401
    SourcesDialog, app, choice, pump, window, workspace,
)


class RamConnectionManager(QObject):
    """No browser, profile or IPC; the actual DTO/spec validation stays in use."""

    selection_ready = Signal(object)
    notice = Signal(str)
    instances = []

    def __init__(self, parent=None):
        # Match the physical-keeper contract without making a worker child of
        # MainWindow. The double has no physical worker or account material.
        super().__init__(None)
        self.logical_parent = parent
        self.closed = False
        self.generation = 1
        self.requests = []
        self.cancelled = []
        self.previews = []
        self.creates = []
        self.reserved = {}
        self.activated = set()
        self.revoked = []
        self.discarded = []
        self.outcomes = []
        self.offers = {}
        self.current = True
        self.sequence = 0
        self.create_callback = None
        self.preview_callback = None
        self.admission_callback = None
        self.spec_transform = None
        self.close_calls = 0
        self.requested_lossless = {}
        type(self).instances.append(self)

    def open_source(self, kind, provider_id="", *, lossless_only=False):
        request_id = len(self.requests) + 1
        self.requests.append((kind, provider_id, request_id))
        self.requested_lossless[request_id] = lossless_only
        return request_id

    def cancel_request(self, request_id):
        self.cancelled.append(request_id)
        return True

    def offer(self, kind, request_id, *, preset_id="", **changes):
        preset = next(p for p in connection_presets(kind) if not preset_id or p.id == preset_id)
        self.sequence += 1
        number = self.sequence
        fields = dict(
            kind=kind, provider_id=preset.provider_id,
            item_id="synthetic-track" if kind == "music" else "synthetic-book",
            option_id="original", title="合成音乐 <b>纯文本</b>" if kind == "music" else "合成电子书",
            format="flac" if kind == "music" else "epub",
            mime="audio/flac" if kind == "music" else "application/epub+zip",
            size_bytes=4096,
            quality=AudioQuality(codec="flac", container="flac", sample_rate=96000, bit_depth=24,
                                 channels=2, lossless=True) if kind == "music" else None,
            lossless_only=kind == "music", source_url=preset.homepage + "/details/synthetic-selected-item",
            origin=preset.homepage, connection_id=f"{1000 + number:032x}", grant_id=f"{2000 + number:032x}",
            request_id=request_id, generation=self.generation, expires_at=time.monotonic() + 600,
            spec_id=f"{3000 + number:032x}",
        )
        fields.update(changes)
        selected = ConnectionSelection(**fields)
        self.offers[selected.grant_id] = selected.to_dict()
        return selected

    def is_selection_current(self, selection):
        return bool(not self.closed and self.current and isinstance(selection, ConnectionSelection)
                    and selection.expires_at > time.monotonic()
                    and selection.generation == self.generation
                    and self.offers.get(selection.grant_id) == selection.to_dict()
                    and selection.grant_id not in self.discarded)

    def preview_spec(self, selection, out_dir, *, options=None, ffmpeg=None, proxy=None):
        assert self.is_selection_current(selection)
        self.previews.append(selection.grant_id)
        if self.preview_callback:
            self.preview_callback(selection)
        return create_connection_spec(selection, out_dir, selected=True, options=options,
                                      ffmpeg=ffmpeg, proxy=proxy)

    def create_spec(self, selection, out_dir, *, selected=False, options=None, ffmpeg=None, proxy=None):
        assert self.is_selection_current(selection)
        spec = create_connection_spec(selection, out_dir, selected=selected, options=options,
                                      ffmpeg=ffmpeg, proxy=proxy)
        self.creates.append(selection.grant_id)
        self.reserved[spec.id] = spec
        if self.create_callback:
            self.create_callback(selection, spec)
        return self.spec_transform(spec) if self.spec_transform else spec

    def output_path(self, spec):
        return connection_output_path(spec)

    def admission_result(self, spec, created):
        self.outcomes.append((spec.id, created))
        if created:
            self.activated.add(spec.id)
        else:
            self.revoke(spec)
        if self.admission_callback:
            self.admission_callback(spec, created)

    def revoke(self, spec):
        self.revoked.append(spec.id)
        self.reserved.pop(spec.id, None)
        self.activated.discard(spec.id)

    def discard_selection(self, selection):
        # A reserved or running offer belongs to its task, rather than to the
        # source window that supplied it. Discard may not revoke that task.
        if selection.spec_id not in self.reserved:
            self.discarded.append(selection.grant_id)

    def worker_environment(self, spec):
        intent = connection_from_spec(spec)
        reserved = self.reserved.get(spec.id)
        if intent is None or reserved is None or reserved.to_dict() != spec.to_dict():
            raise RuntimeError("Only the reserved exact connection task has an environment")
        return {scheduler_module._CONNECTION_PIPE_ENV: r"\\.\pipe\og-collection-" + "1" * 32,
                scheduler_module._CONNECTION_NONCE_ENV: "1" * 64}

    def close(self):
        self.close_calls += 1
        self.closed = True
        self.reserved.clear()
        self.activated.clear()
        return True


@pytest.fixture
def connected_window(window, monkeypatch):  # noqa: F811 - imported pytest fixture dependency
    module = ModuleType("cozone.gui.collection_connection_dialog")
    module.CollectionConnectionManager = RamConnectionManager
    monkeypatch.setitem(sys.modules, module.__name__, module)
    RamConnectionManager.instances = []
    return window


def opened(value, kind="music", preset_id=None):
    page = workspace(value, kind)
    preset = next(p for p in connection_presets(kind) if preset_id is None or p.id == preset_id)
    assert value._open_collection_connection(kind, preset.id) is True
    manager = value._collection_connection_manager
    request = value._collection_connection_request
    assert manager.requests[-1] == (kind, preset.id, request.request_id)
    selection = manager.offer(kind, request.request_id, preset_id=preset.id)
    return page, manager, selection


def test_public_page_and_existing_public_confirmation_do_not_create_a_connection(connected_window, monkeypatch):
    value = connected_window
    page = workspace(value)
    assert page.connection_presets == connection_presets("music")
    assert not RamConnectionManager.instances and not hasattr(value, "_collection_connection_manager")
    monkeypatch.setattr(value, "_ask_collection_downloads", lambda *_: True)
    page.selection = (choice(),)
    page._save()
    assert len(value.sched.tasks) == 1 and not RamConnectionManager.instances
    spec = next(iter(value.sched.tasks.values())).spec
    assert "connection" not in spec.options.media and spec.cookies is None


def test_missing_connection_environment_never_creates_the_login_manager(connected_window):
    value = connected_window
    ordinary = TaskSpec("https://example.test/public", "sites", "single", value.s.out_dir)
    with pytest.raises(RuntimeError):
        value._connection_worker_environment(ordinary)
    assert not RamConnectionManager.instances and not value.sched.tasks


@pytest.mark.parametrize("kind", ("music", "ebooks"))
def test_connection_manager_is_lazy_and_only_an_explicit_preset_opens_it(connected_window, kind):
    value = connected_window
    page, manager, selection = opened(value, kind)
    assert len(RamConnectionManager.instances) == 1 and manager.logical_parent is value
    assert not manager.previews and not manager.creates and not value.sched.tasks
    assert selection.provider_id in {p.provider_id for p in page.connection_presets}
    assert value._collection_connection_request.request_id == selection.request_id
    assert manager.requested_lossless[selection.request_id] is (kind == "music")


@pytest.mark.parametrize("blocked", ("unknown_preset", "proxy", "speed"))
def test_unknown_source_proxy_or_precision_speed_does_not_open_or_silently_downgrade(
        connected_window, monkeypatch, blocked):
    value = connected_window
    workspace(value)
    preset = connection_presets("music")[0]
    preset_id = preset.id
    if blocked == "unknown_preset":
        preset_id = "outside-the-allowlist"
    elif blocked == "proxy":
        monkeypatch.setattr(value.s, "proxy_for", lambda _kind: "http://127.0.0.1:7899")
    else:
        value.s.speed_limit_kb = 12
    assert value._open_collection_connection("music", preset_id) is False
    assert not RamConnectionManager.instances and not value.sched.tasks


def test_actual_plain_text_confirmation_cancel_has_no_reservation_or_task(connected_window):
    value = connected_window
    _page, manager, selected = opened(value)
    boxes = []

    def decline():
        for box in QApplication.topLevelWidgets():
            if isinstance(box, QMessageBox) and box.parent() is value:
                boxes.append((box.textFormat(), box.text(), box.informativeText()))
                box.done(QMessageBox.No)

    QTimer.singleShot(10, decline)
    assert value._connection_selection_ready(selected) is None
    assert len(boxes) == 1 and boxes[0][0] == Qt.PlainText
    text = "\n".join(boxes[0][1:])
    assert selected.title in text and str(Path(value.s.out_dir)) in text
    assert "系统网络" in text and "96" in text
    assert selected.grant_id not in text and selected.connection_id not in text
    assert manager.previews == [selected.grant_id] and not manager.creates
    assert not manager.reserved and not value.sched.tasks
    assert selected.grant_id in manager.discarded and value._collection_connection_request is None
    assert not Path(value.s.out_dir).exists()


def test_confirmed_selection_uses_real_scheduler_once_and_contains_no_credentials(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    observation = value._connection_selection_ready(selected)
    assert observation["status"] == "added" and observation["task_id"] == selected.spec_id
    assert len(value.sched.tasks) == 1 and manager.creates == [selected.grant_id]
    assert manager.outcomes == [(selected.spec_id, True)] and selected.spec_id in manager.reserved
    state = value.sched.tasks[selected.spec_id]
    assert connection_from_spec(state.spec)["grant_id"] == selected.grant_id
    assert state.spec.cookies is None and state.spec.proxy is None
    assert state.spec.options.min_free_mb == int(value.s.reserve_gb() * 1024)
    encoded = state.spec.to_json()
    assert scheduler_module._CONNECTION_PIPE_ENV not in encoded
    assert scheduler_module._CONNECTION_NONCE_ENV not in encoded
    assert "payload_url" not in encoded and "Cookie" not in encoded and "Authorization" not in encoded
    assert value._connection_selection_ready(selected) is None
    assert manager.creates == [selected.grant_id] and len(value.sched.tasks) == 1


def test_a_late_old_offer_cannot_use_or_cancel_a_new_pending_request(connected_window, monkeypatch):
    value = connected_window
    _page, manager, first = opened(value)
    assert value._open_collection_connection("music", connection_presets("music")[0].id)
    second_request = value._collection_connection_request
    second = manager.offer("music", second_request.request_id)
    confirms = []
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *args: confirms.append(args) or True)
    assert value._connection_selection_ready(first) is None
    assert value._collection_connection_request is second_request
    assert second_request.request_id not in manager.cancelled
    assert not confirms and not manager.creates and not value.sched.tasks
    assert value._connection_selection_ready(second)["status"] == "added"
    assert len(confirms) == 1 and len(value.sched.tasks) == 1


def test_explicit_cancel_invalidates_the_pending_request_and_late_payload(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: pytest.fail("Cancelled offer prompted"))
    assert value._cancel_collection_connection_request() is True
    assert selected.request_id in manager.cancelled
    assert value._connection_selection_ready(selected) is None
    assert not manager.creates and not value.sched.tasks


@pytest.mark.parametrize("change", ("out_dir", "proxy", "speed", "reserve", "page", "controller", "quit", "close"))
def test_context_change_inside_the_modal_cannot_reserve_or_admit(connected_window, monkeypatch, change):
    value = connected_window
    page, manager, selected = opened(value)

    def changed(*_args):
        if change == "out_dir":
            value.s.out_dir += "-changed"
        elif change == "proxy":
            monkeypatch.setattr(value.s, "proxy_for", lambda _kind: "http://127.0.0.1:7899")
        elif change == "speed":
            value.s.speed_limit_kb += 1
        elif change == "reserve":
            value.s.min_free_gb = float(value.s.min_free_gb) + 1
        elif change == "page":
            page.generation += 1
        elif change == "controller":
            page.controller.cancel()
        elif change == "quit":
            value._quitting = True
        else:
            page.close_workspace()
        return True

    monkeypatch.setattr(value, "_ask_connection_downloads", changed)
    assert value._connection_selection_ready(selected) is None
    assert not manager.creates and not manager.reserved and not value.sched.tasks


def test_changed_or_expired_manager_offer_is_rechecked_after_the_modal(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)

    def invalidate(*_args):
        manager.current = False
        return True

    monkeypatch.setattr(value, "_ask_connection_downloads", invalidate)
    assert value._connection_selection_ready(selected) is None
    assert not manager.creates and not value.sched.tasks


def test_forged_same_grant_dto_cannot_replace_the_managers_offered_selection(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: pytest.fail("Forged DTO prompted"))
    changed = replace(selected, title="different unapproved title")
    assert value._connection_selection_ready(changed) is None
    assert not manager.previews and not manager.creates and not value.sched.tasks


def test_reservation_is_revoked_when_create_returns_a_changed_spec(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    manager.spec_transform = lambda spec: replace(spec, out_dir=spec.out_dir + "-different")
    assert value._connection_selection_ready(selected) is None
    assert manager.creates == [selected.grant_id] and selected.spec_id in manager.revoked
    assert not manager.reserved and not value.sched.tasks


def test_post_reservation_context_change_revokes_without_adding_task(connected_window, monkeypatch):
    value = connected_window
    page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    manager.create_callback = lambda *_: setattr(page, "generation", page.generation + 1)
    assert value._connection_selection_ready(selected) is None
    assert selected.spec_id in manager.revoked and not manager.reserved and not value.sched.tasks


def test_reentrant_same_offer_during_confirmation_does_not_discard_the_outer_offer(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    inner = []

    def answer(*_args):
        inner.append(value._connection_selection_ready(selected))
        assert selected.grant_id not in manager.discarded
        return True

    monkeypatch.setattr(value, "_ask_connection_downloads", answer)
    assert value._connection_selection_ready(selected)["status"] == "added"
    assert inner == [None] and manager.creates == [selected.grant_id]


def test_notification_exception_after_real_scheduler_insertion_does_not_revoke_committed_grant(
        connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    value.sched.on_change = lambda _state: (_ for _ in ()).throw(RuntimeError("synthetic notification failure"))
    observed = value._connection_selection_ready(selected)
    assert observed["status"] == "added_notification_error"
    assert selected.spec_id in value.sched.tasks and selected.spec_id in manager.reserved
    assert selected.spec_id not in manager.revoked and manager.outcomes == [(selected.spec_id, True)]


def test_manager_ack_failure_keeps_the_inserted_owner_tracked_until_terminal(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)

    def failed_ack(spec, created):
        assert created is True and value._collection_connection_tasks[spec.id] is spec
        raise RuntimeError("synthetic post-admission acknowledgement failure")

    manager.admission_callback = failed_ack
    observed = value._connection_selection_ready(selected)
    assert observed["status"] == "added_notification_error" and observed["task_id"] == selected.spec_id
    state = value.sched.tasks[selected.spec_id]
    assert value._collection_connection_tasks[selected.spec_id] is state.spec
    assert selected.spec_id in manager.reserved and selected.spec_id not in manager.revoked
    state.status = DONE
    value._connection_task_changed(state)
    assert selected.spec_id in manager.revoked and selected.spec_id not in value._collection_connection_tasks


def test_strict_music_policy_cannot_be_bypassed_by_a_lossy_connection_selection(connected_window, monkeypatch):
    value = connected_window
    _page, manager, first = opened(value)
    selected = manager.offer("music", first.request_id, format="mp3", mime="audio/mpeg",
                             quality=AudioQuality(codec="mp3", container="mp3", lossless=False),
                             lossless_only=False)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: pytest.fail("Lossy offer reached strict modal"))
    assert manager.requested_lossless[first.request_id] is True
    assert value._connection_selection_ready(selected) is None
    assert not manager.previews and not manager.creates and not value.sched.tasks


def test_source_dialog_cancels_pending_connection_before_it_can_deliver_an_old_selection(
        connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads",
                        lambda *_: pytest.fail("Old browser offer opened nested modal"))

    def deliver(_dialog):
        assert selected.request_id in manager.cancelled
        assert value._collection_connection_request is None
        manager.selection_ready.emit(selected)

    SourcesDialog.callback = deliver
    assert value._open_collection_sources("music") is False
    assert not manager.previews and not manager.creates and not value.sched.tasks


@pytest.mark.parametrize("status", (DONE, FAILED, CANCELED, NEED_LOGIN, NEED_VERIFY, PAUSED))
def test_terminal_or_user_held_task_releases_its_connection_grant(connected_window, monkeypatch, status):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    assert value._connection_selection_ready(selected)["status"] == "added"
    state = value.sched.tasks[selected.spec_id]
    state.status = status
    value._connection_task_changed(state)
    assert selected.spec_id in manager.revoked and selected.spec_id not in manager.reserved
    assert selected.spec_id not in value._collection_connection_tasks


def test_queued_connection_refresh_never_reads_cookies_or_changes_confirmed_context(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    assert value._connection_selection_ready(selected)["status"] == "added"
    spec = value.sched.tasks[selected.spec_id].spec
    before = spec.to_dict()
    value.s.out_dir += "-changed"
    value.s.speed_limit_kb = 50
    monkeypatch.setattr(value.s, "cookie_spec", lambda *_: pytest.fail("Connection refresh read stored account"))
    monkeypatch.setattr(value.s, "proxy_for", lambda *_: pytest.fail("Connection refresh changed frozen route"))
    value._refresh_spec(spec)
    assert spec.to_dict() == before and selected.spec_id in manager.reserved


def test_shutdown_cancels_pending_and_blocks_late_selection(connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: pytest.fail("Closed source prompted"))
    value._shutdown_collections()
    assert manager.closed and manager.close_calls == 1
    assert selected.request_id in manager.cancelled and value._collection_connection_request is None
    assert value._connection_selection_ready(selected) is None and not value.sched.tasks


def test_unpaused_scheduler_claims_confirmed_reservation_before_main_admission_acknowledgement(
        connected_window, monkeypatch):
    """A controlled hook failure proves dispatch ordering, never an IPC/download success."""
    value = connected_window
    _page, manager, selected = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    entered = threading.Event()
    claims, spawns = [], []
    original_environment = manager.worker_environment
    original_admission_result = manager.admission_result

    def export_then_stop(spec):
        try:
            environment = original_environment(spec)
            claims.append(dict(spec=spec.to_dict(), reserved=spec.id in manager.reserved,
                               acknowledged=spec.id in manager.activated, outcomes=tuple(manager.outcomes),
                               environment_keys=frozenset(environment)))
        finally:
            entered.set()
        # Stop before Popen: no endpoint exists and no account or network is involved.
        raise RuntimeError("synthetic controlled stop after confirmed reservation export")

    def acknowledge_after_worker_claim(spec, created):
        assert created is True
        assert entered.wait(5), "Unpaused real Scheduler did not request the reserved grant before UI ack"
        original_admission_result(spec, created)

    def unexpected_spawn(*args, **kwargs):
        spawns.append((args, kwargs))
        raise RuntimeError("No worker process may start in this consent-boundary test")

    monkeypatch.setattr(manager, "worker_environment", export_then_stop)
    monkeypatch.setattr(manager, "admission_result", acknowledge_after_worker_claim)
    monkeypatch.setattr(scheduler_module, "spawn_worker", unexpected_spawn)
    value.s.max_tasks, value.s.auto_retry = 1, 0
    value.sched.set_paused(False)
    try:
        observed = value._connection_selection_ready(selected)
        assert observed["status"] == "added" and observed["task_id"] == selected.spec_id
        assert len(claims) == 1 and claims[0]["reserved"] is True
        assert claims[0]["acknowledged"] is False and claims[0]["outcomes"] == ()
        assert claims[0]["environment_keys"] == frozenset((scheduler_module._CONNECTION_PIPE_ENV,
                                                          scheduler_module._CONNECTION_NONCE_ENV))
        state = value.sched.tasks[selected.spec_id]
        assert claims[0]["spec"] == state.spec.to_dict()
        deadline = time.monotonic() + 5
        while state.status != FAILED and time.monotonic() < deadline:
            pump()
            time.sleep(0.01)
        assert state.status == FAILED and state.proc is None
        pump()
        assert selected.spec_id in manager.revoked and selected.spec_id not in manager.reserved
        assert selected.spec_id not in value._collection_connection_tasks
        assert not spawns and not Path(value.s.out_dir).exists()
    finally:
        value.sched.set_paused(True)


def test_renewed_source_url_uses_stable_connection_owner_and_revokes_only_the_new_grant(
        connected_window, monkeypatch):
    value = connected_window
    _page, manager, first = opened(value)
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    assert value._connection_selection_ready(first)["status"] == "added"
    original = value.sched.tasks[first.spec_id]
    original_spec, original_context = original.spec, original.spec.to_dict()
    original_position = value.sched._task_positions[first.spec_id]
    value.s.out_dir += "-new-selection"
    assert value._open_collection_connection("music", connection_presets("music")[0].id)
    request = value._collection_connection_request
    second = manager.offer("music", request.request_id,
                           source_url=first.origin + "/details/synthetic-selected-item-renewed")
    assert second.source_url != first.source_url and second.spec_id != first.spec_id
    assert second.grant_id != first.grant_id
    observed = value._connection_selection_ready(second)
    assert observed["status"] == "already_queued" and observed["task_id"] == first.spec_id
    assert tuple(value.sched.tasks) == (first.spec_id,) and value.sched.tasks[first.spec_id] is original
    assert original.spec is original_spec and original.spec.to_dict() == original_context
    assert value.sched._task_positions[first.spec_id] == original_position
    assert manager.outcomes == [(first.spec_id, True), (second.spec_id, False)]
    assert first.spec_id in manager.reserved and first.spec_id in manager.activated
    assert first.spec_id not in manager.revoked and second.spec_id in manager.revoked
    assert second.spec_id not in manager.reserved and second.spec_id not in manager.activated
    assert value._collection_connection_tasks == {first.spec_id: original_spec}
    assert not Path(value.s.out_dir).exists() and not Path(original_spec.out_dir).exists()


def test_manager_receives_actual_scheduler_owner_guard_and_terminal_attempt_invalidates_it(
        connected_window, monkeypatch):
    value = connected_window
    _page, manager, selected = opened(value)
    factory = manager.owner_guard_factory
    assert factory.__self__ is value.sched
    assert factory.__func__ is scheduler_module.Scheduler.capture_connection_owner_guard
    ordinary = TaskSpec("https://example.test/public", "sites", "single", value.s.out_dir)
    assert factory(ordinary)() is False
    monkeypatch.setattr(value, "_ask_connection_downloads", lambda *_: True)
    entered = threading.Event()
    guards, spawns = [], []
    original_environment = manager.worker_environment
    original_admission_result = manager.admission_result

    def capture_guard_then_stop(spec):
        try:
            original_environment(spec)
            guard = manager.owner_guard_factory(spec)
            guards.append((guard, guard()))
        finally:
            entered.set()
        raise RuntimeError("synthetic controlled stop after owner capture")

    def acknowledge_after_owner_capture(spec, created):
        assert entered.wait(5), "Real Scheduler never exported this confirmed connection task"
        original_admission_result(spec, created)

    def unexpected_spawn(*args, **kwargs):
        spawns.append((args, kwargs))
        raise RuntimeError("Owner-guard integration tests never launch a worker")

    monkeypatch.setattr(manager, "worker_environment", capture_guard_then_stop)
    monkeypatch.setattr(manager, "admission_result", acknowledge_after_owner_capture)
    monkeypatch.setattr(scheduler_module, "spawn_worker", unexpected_spawn)
    value.s.max_tasks, value.s.auto_retry = 1, 0
    value.sched.set_paused(False)
    try:
        assert value._connection_selection_ready(selected)["status"] == "added"
        assert len(guards) == 1 and guards[0][1] is True
        state = value.sched.tasks[selected.spec_id]
        deadline = time.monotonic() + 5
        while state.status != FAILED and time.monotonic() < deadline:
            pump()
            time.sleep(0.01)
        assert state.status == FAILED and guards[0][0]() is False
        assert factory(state.spec)() is False
        pump()
        assert selected.spec_id not in value._collection_connection_tasks
        assert selected.spec_id in manager.revoked and not spawns
        assert not Path(value.s.out_dir).exists()
    finally:
        value.sched.set_paused(True)

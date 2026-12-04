"""Task presentation stays proportional to active/visible rows, using synthetic state only."""
from __future__ import annotations

import time
import json
import inspect
import ast
import hashlib
import textwrap
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPersistentModelIndex, Qt, Signal
from PySide6.QtGui import QImage, QPainter, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QStyleOptionViewItem, QTableView, QWidget

from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, RUNNING, TaskState
from cozone.gui.mw_tasks import TasksMixin
from cozone.gui.task_model import COL_PROGRESS, ProgressDelegate, TaskFilterProxy, TaskModel
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def task(number, *, status=DONE, platform="x", url=None):
    spec = TaskSpec(url or f"https://x.com/fixture/status/{number}", platform, "single", "synthetic-output",
                    id=f"task-{number}")
    return TaskState(spec, status=status, total=0 if status == RUNNING else 1, ok=0 if status == RUNNING else 1)


class NoFullScan(list):
    def __iter__(self):
        raise AssertionError("presentation scanned all historical task rows")


def test_refresh_10000_rows_reads_only_active_ids_and_coalesces_signals(app, request):
    model = TaskModel()
    for number in range(10000):
        model.upsert(task(number, status=RUNNING if number < 20 else DONE))
    changes = []
    model.dataChanged.connect(lambda first, last, _roles: changes.append(
        (first.row(), first.column(), last.row(), last.column())))
    model.rows = NoFullScan(model.rows)
    model.refresh_running()
    assert changes == [(0, COL_PROGRESS, 19, 6)]
    assert len(model._running_ids) == 20 and model.rowCount() == 10000
    samples = []
    for _number in range(500):
        start = time.perf_counter()
        model.refresh_running()
        samples.append((time.perf_counter() - start) * 1000)
    assert changes == [(0, COL_PROGRESS, 19, 6)] * 501
    evidence = request.config.getoption("og_evidence_dir", default=None)
    if evidence:
        ordered = sorted(samples)
        report = dict(schema="omnigrab.task-presentation-benchmark.v1", rows=10000, active=20,
            callbacks=500, whole_row_iteration=False, emitted_spans=500,
            p50_ms=ordered[len(ordered) // 2], p95_ms=ordered[int(len(ordered) * 0.95)], max_ms=max(ordered),
            scope="Model refresh callback CPU timing only; not widget paint or physical presentation FPS.")
        target = Path(evidence).parent / "task-presentation-benchmark.json"
        with target.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")


def test_active_ids_follow_reorder_remove_and_in_place_completion(app):
    model = TaskModel()
    tasks = [task(number, status=RUNNING if number in (1, 3) else DONE) for number in range(5)]
    for state in tasks:
        model.upsert(state)
    persistent = QPersistentModelIndex(model.index(1, 2))
    model.set_order([state.id for state in reversed(tasks)])
    assert persistent.data(Qt.UserRole) is tasks[1] and persistent.row() == 3
    model.remove_ids({tasks[3].id})
    tasks[1].status = DONE  # A late paint tick must not animate a mutable task that just ended.
    changes = []
    model.dataChanged.connect(lambda *_args: changes.append(1))
    model.refresh_running()
    assert not changes and not model._running_ids
    tasks[1].status = RUNNING
    model.upsert(tasks[1])
    assert model._running_ids == {tasks[1].id}
    assert persistent.data(Qt.UserRole) is tasks[1]


def test_progress_default_clock_has_submillisecond_steps_for_high_refresh():
    samples = [ProgressDelegate.clock() for _number in range(2000)]
    steps = [later - earlier for earlier, later in zip(samples, samples[1:], strict=False)]
    positive = [step for step in steps if step > 0]
    assert all(step >= 0 for step in steps)
    assert len(positive) > 20 and min(positive) < 0.001


def test_one_refresh_with_proxy_has_active_reads_and_legitimate_filter_rereads(app, request):
    class ReadCounter(list):
        def __init__(self, values):
            super().__init__(values)
            self.readers = Counter()
            self.iterations = 0

        def __getitem__(self, key):
            self.readers[inspect.currentframe().f_back.f_code.co_name] += 1
            return super().__getitem__(key)

        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    model = TaskModel()
    for number in range(10000):
        model.upsert(task(number, status=RUNNING if number < 32 else DONE))
    model.rows = ReadCounter(model.rows)
    proxy = TaskFilterProxy()
    proxy.setSourceModel(model)
    assert proxy.rowCount() == 10000  # Warm the normal Qt proxy mapping before counting one update.
    model.rows.readers.clear()
    model.rows.iterations = 0
    model.refresh_running()
    readers = dict(model.rows.readers)
    assert readers.get("refresh_running") == 32
    assert readers.get("task_at") == 32  # The synchronous dataChanged recipient rechecks affected rows.
    assert sum(readers.values()) == 64 and model.rows.iterations == 0
    evidence = request.config.getoption("og_evidence_dir", default=None)
    if evidence:
        report = dict(schema="omnigrab.active-refresh-read-audit.v1", rows=10000, active=32, calls=1,
            source_row_reads=readers, total_reads=64, whole_row_iterations=0,
            scope="One non-native Qt model/proxy update; rereads are not frames or a whole-model scan.")
        report["source_ast_sha256"] = {
            name: hashlib.sha256(ast.dump(ast.parse(textwrap.dedent(inspect.getsource(function))).body[0],
                include_attributes=False).encode()).hexdigest()
            for name, function in (("refresh_running", TaskModel.refresh_running), ("task_at", TaskModel.task_at),
                                   ("filterAcceptsRow", TaskFilterProxy.filterAcceptsRow))
        }
        target = Path(evidence).parent / "active-refresh-read-audit.json"
        with target.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")


def test_domain_aggregates_track_mutable_task_replacement_removal_and_recount(app):
    model = TaskModel()
    first = task(1, platform="sites", url="https://audio.example/item/1")
    second = task(2, platform="sites", url="https://audio.example/item/2")
    for state in (first, second, task(3)):
        model.upsert(state)
    assert model.site_domain_counts == Counter({"audio.example": 2})
    first.spec = replace(first.spec, url="https://podcast.example/episode/1")
    first.status = RUNNING
    model.upsert(first)
    assert model.site_domain_counts == Counter({"audio.example": 1, "podcast.example": 1})
    model.remove_ids({second.id})
    assert model.site_domain_counts == Counter({"podcast.example": 1})
    first.spec = replace(first.spec, platform="x", url="https://x.com/fixture/status/1")
    first.status = DONE
    model.recount()
    assert not model.site_domain_counts and not model._running_ids


class Policy(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.enabled = True


class Clock:
    def __init__(self):
        self.callbacks = {}
        self.changes = []

    def subscribe(self, callback, *, active=True):
        token = len(self.callbacks) + 1
        self.callbacks[token] = [callback, active]
        return token

    def update_active(self, token, active):
        self.callbacks[token][1] = active
        self.changes.append(active)

    def unsubscribe(self, token):
        self.callbacks.pop(token, None)

    def pulse(self):
        for callback, active in list(self.callbacks.values()):
            if active:
                callback(time.monotonic())


class Window(QWidget, TasksMixin):
    def __init__(self):
        super().__init__()
        self.workspace_shell = SimpleNamespace()
        self.model = TaskModel(self)
        self.proxy = TaskFilterProxy(self)
        self.proxy.setSourceModel(self.model)
        self.table = QTableView(self)
        self.table.setModel(self.proxy)
        self.resize(900, 360)
        self.table.setGeometry(0, 0, 900, 360)


@pytest.fixture()
def window(app):
    result = Window()
    result.show()
    result.table.show()
    app.processEvents()
    yield result
    result.close()
    result.deleteLater()
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_shared_clock_one_subscription_and_one_visible_progress_region(window, app, monkeypatch):
    for number in range(10000):
        window.model.upsert(task(number, status=RUNNING))
    clock, policy = Clock(), Policy()
    window._init_task_animation(policy=policy, clock=clock)
    assert len(clock.callbacks) == 1 and window._anim_timer.isActive()
    updates = []
    monkeypatch.setattr(window.table.viewport(), "update", lambda region: updates.append(region))
    calls = []
    original = window.proxy.task_at
    monkeypatch.setattr(window.proxy, "task_at", lambda row: (calls.append(row), original(row))[1])
    clock.pulse()
    assert len(updates) == 1 and isinstance(updates[0], QRegion)
    assert updates[0].boundingRect().width() <= window.table.columnWidth(COL_PROGRESS)
    assert updates[0].boundingRect().height() <= window.table.viewport().height()
    assert 0 < len(calls) < 30 and max(calls) < 30
    assert window._anim_frames == 1
    # Changing policy stops the existing subscription; no second driver is started.
    policy.enabled = False
    policy.changed.emit()
    clock.pulse()
    assert len(updates) == 1 and not window._anim_timer.isActive()
    assert len(clock.callbacks) == 1 and not clock.callbacks[1][1]


def test_hidden_and_zero_sized_viewport_never_map_historical_rows(window, app, monkeypatch):
    for number in range(10000):
        window.model.upsert(task(number, status=RUNNING))
    clock, policy = Clock(), Policy()
    window._init_task_animation(policy=policy, clock=clock)
    window.table.viewport().setFixedHeight(0)
    monkeypatch.setattr(window.proxy, "task_at", lambda _row: pytest.fail("zero viewport mapped a row"))
    assert window._busy_rows_in_view() == []
    clock.pulse()
    assert not window._anim_timer.isActive()
    window.table.hide()
    app.processEvents()
    assert window._busy_rows_in_view() == []
    window._anim_timer.close()
    assert not clock.callbacks


def test_hidden_progress_column_sleeps_and_reinitialization_keeps_one_subscription(window, app):
    window.model.upsert(task(1, status=RUNNING))
    clock, policy = Clock(), Policy()
    window._init_task_animation(policy=policy, clock=clock)
    window.table.setColumnHidden(COL_PROGRESS, True)
    window._anim_check()
    assert not window._anim_timer.isActive()
    window.table.setColumnHidden(COL_PROGRESS, False)
    app.processEvents()
    window._anim_check()
    assert window._anim_timer.isActive()
    window._init_task_animation(policy=policy, clock=clock)
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert len(clock.callbacks) == 1
    policy.enabled = False
    policy.changed.emit()
    assert not window._anim_timer.isActive() and clock.changes[-1] is False


def test_frame_subscription_is_removed_when_window_is_destroyed(app):
    result = Window()
    clock, policy = Clock(), Policy()
    result._init_task_animation(policy=policy, clock=clock)
    assert len(clock.callbacks) == 1
    result.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert not clock.callbacks


def test_reduced_progress_phase_does_not_jump_on_status_repaint(window, monkeypatch):
    from cozone.gui import task_model

    state = task(1, status=RUNNING)
    window.model.upsert(state)
    window.motion_policy = SimpleNamespace(enabled=False)
    delegate = ProgressDelegate(window.table)
    image = QImage(200, 40, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    option = QStyleOptionViewItem()
    option.widget = window.table
    option.rect = image.rect()
    phases = []
    monkeypatch.setattr(task_model.theme, "paint_progress", lambda *_args, **kw: phases.append(kw["phase"]))
    try:
        for moment in (1.0, 1.7):
            monkeypatch.setattr(delegate, "clock", lambda moment=moment: moment)
            delegate.paint(painter, option, window.model.index(0, COL_PROGRESS))
    finally:
        painter.end()
    assert phases == [0.5, 0.5]


class SaveOwner(QObject, TasksMixin):
    def __init__(self, saved):
        super().__init__()
        self.saved = saved

    def _save_tasks(self):
        self.saved.append(time.monotonic())


def test_finish_burst_has_one_save_callback_without_restarting_first_deadline(app):
    saved = []
    owner = SaveOwner(saved)
    owner._save_finished_soon()
    timer = owner._finished_save_timer
    QTest.qWait(70)
    remaining = timer.remainingTime()
    for _number in range(1000):
        owner._save_finished_soon()
    assert owner._finished_save_timer is timer and timer.isSingleShot() and timer.interval() == 300
    assert timer.remainingTime() <= remaining + 3  # Restarting at every completion would jump back to 300ms.
    QTest.qWait(300)
    assert len(saved) == 1 and not timer.isActive()
    owner.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_finish_save_callback_is_owned_by_window_lifetime(app):
    saved = []
    owner = SaveOwner(saved)
    owner._save_finished_soon()
    owner.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    QTest.qWait(330)
    assert not saved

"""Bounded background task control; view changes never change an accepted operation's scope."""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QToolButton,
                               QVBoxLayout, QWidget)

from ..core.local_wait_view import project
from ..core.task_control import ControlSnapshot
from .qthreads import FnWorker, disconnect_all, release

# An abandoned slow refresh retains its slot until it really returns, even after its window closes.
_CONTROL_SLOTS = threading.BoundedSemaphore(1)


class _SlotLease:
    def __init__(self):
        self._lock = threading.Lock()
        self._released = False

    def release(self):
        with self._lock:
            if not self._released:
                self._released = True
                _CONTROL_SLOTS.release()


@dataclass(frozen=True)
class QueueScope:
    kind: str
    label: str
    task_ids: tuple[str, ...]
    view_revision: int


@dataclass(frozen=True)
class QueueControlView:
    scope: QueueScope
    snapshot: ControlSnapshot | None = None
    lost_count: int = 0
    waits: tuple[str, ...] = ()
    error: str = ''


class QueueControlController(QObject):
    snapshot_changed = Signal(object)
    busy_changed = Signal(bool)
    message_changed = Signal(str)
    operation_applied = Signal(object)

    def __init__(self, scheduler, parent=None):
        super().__init__(parent)
        self.scheduler = scheduler
        self.view = None
        self._worker = None
        self._lease = None
        self._worker_started = False
        self._generation = 0
        self._worker_generation = 0
        self._closed = False
        self._operation_id = ''
        self._timer = QTimer(self, interval=250)
        self._timer.timeout.connect(self.refresh)

    @property
    def busy(self):
        return self._worker is not None

    @property
    def operation_id(self):
        return self._operation_id

    def submit(self, action, task_ids, *, kind, label, view_revision, command_kind='failed'):
        if self._closed:
            return None
        if self.busy:
            self.message_changed.emit('上一项操作尚在处理；请等待，或停止剩余操作')
            return None
        ids = tuple(dict.fromkeys(task_ids))
        scope = QueueScope(kind, label, ids, view_revision)
        if not ids:
            self._generation += 1
            self._operation_id = ''
            self._timer.stop()
            self.view = QueueControlView(scope)
            generation = self._generation
            self.snapshot_changed.emit(self.view)
            if generation == self._generation and not self._closed:
                self.message_changed.emit(f'{label}没有任务，本次处理 0 项')
            return None
        if not _CONTROL_SLOTS.acquire(blocking=False):
            self.message_changed.emit('上一窗口的控制操作尚在收尾，暂未执行新操作')
            return None
        lease = _SlotLease()
        try:
            refs = self.scheduler.capture_control_refs(ids)
            plan = self.scheduler.prepare_control(action, refs, operation_id=uuid.uuid4().hex,
                                                  command_kind=command_kind)
        except Exception:
            lease.release()
            self.message_changed.emit('控制操作未受理，请检查任务状态后重试')
            return None
        self._generation += 1
        self._worker_generation = self._generation
        generation = self._generation
        self._operation_id = plan.operation_id
        self.view = QueueControlView(scope, lost_count=len(ids) - len(refs))
        scheduler = self.scheduler

        def work(stop):
            try:
                if stop():
                    scheduler.stop_control_remaining(plan.operation_id)
                return scheduler.apply_control(plan)
            finally:
                lease.release()

        try:
            worker = FnWorker(work)
        except RuntimeError:
            self._startup_failed(plan, lease)
            return None
        self._worker = worker
        self._lease = lease
        self._worker_started = False
        worker.done.connect(self._done, Qt.QueuedConnection)
        worker.finished.connect(self._finished, Qt.QueuedConnection)
        self.busy_changed.emit(True)
        self.refresh()
        if self._closed or generation != self._generation or self._worker is not worker:
            lease.release()
            return None
        self._timer.start()
        self._worker_started = True
        try:
            worker.start()
        except RuntimeError:
            disconnect_all(worker.done, worker.finished)
            release(worker)
            self._startup_failed(plan, lease)
            return None
        return plan.operation_id

    def _startup_failed(self, plan, lease):
        self._timer.stop()
        self._worker_started = False
        self._worker = None
        self._lease = None
        lease.release()
        self.scheduler.stop_control_remaining(plan.operation_id)
        message = '后台控制未能启动，本次未执行，请重试'
        self.view = QueueControlView(self.view.scope, self.scheduler.poll_control(plan.operation_id),
                                     self.view.lost_count, error=message)
        self.snapshot_changed.emit(self.view)
        self.busy_changed.emit(False)
        self.message_changed.emit(message)

    def refresh(self):
        if self._closed or not self._operation_id or self.view is None:
            return
        snapshot = self.scheduler.poll_control(self._operation_id)
        if snapshot is None:
            return
        waits = tuple(dict.fromkeys(r.text for r in project(
            self.scheduler.peek_control_wait_snapshot(self._operation_id))))
        view = QueueControlView(self.view.scope, snapshot, self.view.lost_count, waits, self.view.error)
        if view != self.view:
            self.view = view
            self.snapshot_changed.emit(view)
        if not self.busy and all(p.phase in ('settled', 'superseded') for p in snapshot.progress):
            self._timer.stop()

    def stop_remaining(self):
        if self._closed or not self._operation_id:
            return False
        stopped = self.scheduler.stop_control_remaining(self._operation_id)
        self.message_changed.emit('已请求停止剩余操作；已受理的部分继续按原请求处理' if stopped
                                  else '本次没有可停止的剩余操作')
        self.refresh()
        return stopped

    def _done(self, result, error):
        if self._closed or self._worker_generation != self._generation:
            return
        if result is not None and result.operation_id != self._operation_id:
            return
        if error:
            self.view = QueueControlView(self.view.scope, self.view.snapshot, self.view.lost_count,
                                         self.view.waits, '部分操作可能已受理，请查看逐项结果后重试')
            self.snapshot_changed.emit(self.view)
        elif result is not None:
            self.operation_applied.emit(result)
        self.refresh()

    def _finished(self):
        if self.sender() is not self._worker:
            return
        worker, generation = self._worker, self._worker_generation
        self._worker = None
        self._lease = None
        self._worker_started = False
        release(worker)
        if not self._closed:
            self.busy_changed.emit(False)
            if generation == self._generation:
                self.refresh()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._generation += 1
        self._timer.stop()
        if self._operation_id:
            self.scheduler.stop_control_remaining(self._operation_id)
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            disconnect_all(worker.done, worker.finished)
            if not self._worker_started and self._lease is not None:
                self._lease.release()
            release(worker)
        self._lease = None


class QueueControlStrip(QWidget):
    """Explicit snapshot controls, separate from the global future-dispatch gate."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('queueControlStrip')
        self.counts = QLabel('所选 0 · 当前列表 0 · 主列表 0')
        self.counts.setWordWrap(True)
        self.scope = QComboBox()
        for label, key in (('所选任务', 'selected'), ('当前列表全部任务', 'visible'), ('主列表全部任务', 'main_queue')):
            self.scope.addItem(label, key)
        self.scope.setAccessibleName('本次任务操作范围')
        self.scope.setToolTip('主列表不含未派发的批量条目')
        self.pause = QPushButton('暂停任务')
        self.resume = QPushButton('继续任务')
        self.retry = QPushButton('重试失败')
        self.retry.setToolTip('只处理失败、需要登录或验证的任务；保留登录选择、网站保护和暂缓重试规则')
        self.stop = QPushButton('停止剩余操作')
        self.stop.hide()
        self.details = QToolButton()
        self.details.setText('操作详情')
        self.details.setCheckable(True)
        self.feedback = QLabel('选择范围后操作；空选择不会扩大到其他任务')
        self.feedback.setWordWrap(True)
        self.gate = QLabel('暂停队列只影响后续派发，正在运行的任务继续')
        self.gate.setWordWrap(True)
        self.detail_text = QPlainTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setMaximumHeight(100)
        self.detail_text.hide()
        self.details.toggled.connect(self.detail_text.setVisible)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.scope)
        for widget in (self.pause, self.resume, self.retry, self.stop, self.details):
            top.addWidget(widget)
        top.addStretch(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addWidget(self.counts)
        layout.addLayout(top)
        layout.addWidget(self.feedback)
        layout.addWidget(self.gate)
        layout.addWidget(self.detail_text)


class QueueControlDialog(QDialog):
    """An explicit, nonmodal control panel; the default task table keeps its existing row budget."""
    def __init__(self, strip, parent=None):
        super().__init__(parent)
        from .guards import settle_default

        self.setWindowTitle('任务操作')
        self.resize(820, 260)
        self.setModal(False)
        layout = QVBoxLayout(self)
        layout.addWidget(strip)
        footer = QHBoxLayout()
        self.results_button = QPushButton('查看所选任务结果…')
        self.results_button.setAccessibleName('查看所选任务下载结果')
        footer.addWidget(self.results_button)
        footer.addStretch(1)
        self.close_button = QPushButton('收起')
        self.close_button.setToolTip("收起后，后台操作继续")
        self.close_button.clicked.connect(self.hide)
        footer.addWidget(self.close_button)
        layout.addLayout(footer)
        settle_default(self)

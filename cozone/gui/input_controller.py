"""One explicit input intent, with bounded background preparation and guarded GUI admission."""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass

from PySide6.QtCore import QObject, QTimer, Signal

from ..core.input_analysis import InputAnalysis, InputSnapshot
from ..core.router import safe_classify
from .qthreads import FnWorker, release

# Cancelled blocking calls keep their slot until they really return. Repeated cancel/start cannot spawn
# unbounded daemon calls; a new intent waits in the GUI controller without making another thread.
_PREPARATION_SLOTS = threading.BoundedSemaphore(2)
PREPARATION_SECONDS = 30


@dataclass(frozen=True)
class PreparationJob:
    candidate_id: str
    url: str
    kind: str
    proxy: str | None = None


@dataclass(frozen=True)
class StartIntent:
    id: str
    snapshot: InputSnapshot
    purpose: str
    candidate_ids: tuple[str, ...]
    deadline: float


def _preparation_work(intent, jobs, resolver, judge):
    """The returned function captures only immutable input, plain callables and the global slot."""
    def work(stop):
        result = {'intent_id': intent.id, 'targets': {}, 'errors': {}, 'sites': {}}
        try:
            for job in jobs:
                if stop() or time.monotonic() >= intent.deadline:
                    break
                try:
                    if job.kind == 'short':
                        target = resolver(job.url, job.proxy, stop=stop, deadline=intent.deadline)
                        if target and target != job.url:
                            result['targets'][job.url] = str(target)
                            if not stop() and safe_classify(target).platform.value == 'unknown':
                                try:
                                    result['sites'][str(target)] = judge(str(target))
                                except Exception:
                                    result['errors'][str(target)] = '暂未判定，请重试'
                        else:
                            result['errors'][job.url] = '暂时无法解析，请重试或直接粘贴展开后的完整链接'
                    else:
                        result['sites'][job.url] = judge(job.url)
                except Exception:  # detailed transport/account errors never become input UI text
                    result['errors'][job.url] = ('暂时无法解析，请重试或直接粘贴完整链接' if job.kind == 'short'
                                                else '暂未判定，请重试')
            return result
        finally:
            _PREPARATION_SLOTS.release()
    return work


class InputController(QObject):
    analysis_changed = Signal(object)
    receipt_ready = Signal(object)
    pending_changed = Signal(bool, str)

    def __init__(self, current_snapshot, analyse, make_jobs, commit, *, resolver, judge, parent=None):
        super().__init__(parent)
        self._current_snapshot = current_snapshot
        self._analyse = analyse
        self._make_jobs = make_jobs
        self._commit = commit
        self._resolver, self._judge = resolver, judge
        self._intent = None
        self._worker = None
        self._queued_jobs = ()
        self._closed = False
        self._busy = False
        self._targets, self._errors, self._sites = {}, {}, {}
        self._committed = set()
        self.analysis = InputAnalysis(0, '', ())
        self.receipt = None
        self._timer = QTimer(self, interval=50)
        self._timer.timeout.connect(self._launch_queued)
        self._deadline_timer = QTimer(self, singleShot=True)
        self._deadline_timer.timeout.connect(self._deadline_expired)

    @property
    def busy(self):
        return self._busy

    @property
    def targets(self):
        return dict(self._targets)

    @property
    def site_verdicts(self):
        return dict(self._sites)

    @property
    def resolution_errors(self):
        return dict(self._errors)

    def replace_receipt(self, receipt):
        current = self.receipt
        if (self._closed or current is None or receipt.intent_id != current.intent_id
                or not set(receipt.task_ids).issubset(current.task_ids)
                or not set(receipt.batch_ids).issubset(current.batch_ids)):
            return False
        self.receipt = receipt
        self.receipt_ready.emit(receipt)
        return True

    @property
    def intent_id(self):
        return self._intent.id if self._intent is not None else ''

    def remember_sites(self, pairs):
        self._sites.update((url, match) for url, match in pairs if match is not None)
        while len(self._sites) > 512:
            self._sites.pop(next(iter(self._sites)))

    def is_current(self, intent):
        return (not self._closed and self._intent is intent
                and self._current_snapshot().token == intent.snapshot.token)

    def refresh(self, snapshot=None):
        if self._closed:
            return self.analysis
        snapshot = snapshot or self._current_snapshot()
        if self._intent is not None and snapshot.token != self._intent.snapshot.token:
            self.cancel_pending('输入或选项已改变，请再次开始')
        self.analysis = self._analyse(snapshot, self._targets, self._errors, self._sites)
        self.analysis_changed.emit(self.analysis)
        return self.analysis

    def begin_start(self, snapshot=None):
        return self._begin('start', (), snapshot)

    def resolve_selected(self, candidate_ids, snapshot=None):
        return self._begin('resolve_only', tuple(candidate_ids), snapshot)

    def _begin(self, purpose, candidate_ids, snapshot):
        if self._closed:
            return ''
        snapshot = snapshot or self._current_snapshot()
        if self._busy and self._intent and self._intent.snapshot.token == snapshot.token \
                and self._intent.purpose == purpose and self._intent.candidate_ids == candidate_ids:
            return self._intent.id
        self.cancel_pending('')
        self._errors.clear()  # explicit retry is never blocked by a permanent negative URL cache
        analysis = self.refresh(snapshot)
        intent = StartIntent(uuid.uuid4().hex, snapshot, purpose, candidate_ids,
                             time.monotonic() + PREPARATION_SECONDS)
        self._intent = intent
        jobs = tuple(self._make_jobs(snapshot, analysis, purpose, candidate_ids))
        if jobs:
            self._queued_jobs = jobs
            self._set_pending(True, '正在准备链接，可取消')
            self._deadline_timer.start(max(1, int(PREPARATION_SECONDS * 1000)))
            self._launch_queued()
        else:
            self._complete(intent)
        return intent.id

    def _set_pending(self, busy, message):
        self._busy = busy
        self.pending_changed.emit(busy, message)

    def _launch_queued(self):
        intent = self._intent
        if not self._queued_jobs or intent is None or not self.is_current(intent):
            self._timer.stop()
            return
        if time.monotonic() >= intent.deadline:
            self.cancel_pending('准备超时，原输入已保留，请重试')
            return
        if not _PREPARATION_SLOTS.acquire(blocking=False):
            self._timer.start()
            return
        self._timer.stop()
        jobs, self._queued_jobs = self._queued_jobs, ()
        worker = FnWorker(_preparation_work(intent, jobs, self._resolver, self._judge), abandon=True)
        self._worker = worker
        worker.done.connect(self._prepared)
        try:
            worker.start()
        except Exception:
            self._worker = None
            _PREPARATION_SLOTS.release()
            release(worker)
            self._errors.update((job.url, '后台准备暂不可用，请重试') for job in jobs)
            self.cancel_pending('后台准备暂不可用，请重试')
            self.refresh()
            return
        release(worker)

    def _deadline_expired(self):
        intent = self._intent
        if intent is not None and self._busy:
            remaining = intent.deadline - time.monotonic()
            if remaining > 0:  # coarse Qt timers may fire early; the deadline still needs an owner
                self._deadline_timer.start(max(1, int(remaining * 1000) + 1))
                return
            self._errors.update((row.candidate.raw_url, '准备超时，请重试或直接粘贴完整链接')
                                for row in self.analysis.rows if row.decision in ('needs_resolution', 'needs_judgement'))
            self.cancel_pending('准备超时，原输入已保留，请重试')
            self.refresh()

    def _prepared(self, result, error):
        if self._closed:
            return
        # Successful old results may enter the bounded URL cache; they never own a later intent or its busy state.
        for url, target in (result or {}).get('targets', {}).items():
            self._targets[url] = target
        while len(self._targets) > 512:
            self._targets.pop(next(iter(self._targets)))
        intent = self._intent
        if intent is None or (result or {}).get('intent_id') != intent.id:
            return
        if not self.is_current(intent):
            self.cancel_pending('输入或选项已改变，请再次开始')
            return
        if time.monotonic() >= intent.deadline:
            self.cancel_pending('准备超时，原输入已保留，请重试')
            return
        self._errors.update((result or {}).get('errors', {}))
        self.remember_sites((result or {}).get('sites', {}).items())
        self._worker = None
        self._complete(intent)

    def _complete(self, intent):
        if not self.is_current(intent):
            return
        self.analysis = self._analyse(intent.snapshot, self._targets, self._errors, self._sites)
        self.analysis_changed.emit(self.analysis)
        if intent.purpose == 'start' and intent.id not in self._committed:
            self._committed.add(intent.id)
            if len(self._committed) > 128:
                self._committed = {intent.id}
            self.receipt = self._commit(intent, self.analysis)
            if self.receipt is not None:
                self.receipt_ready.emit(self.receipt)
        if self._intent is intent:
            self._deadline_timer.stop()
            self._set_pending(False, '')

    def cancel_pending(self, reason='cancelled'):
        existed = self._busy
        self._intent = None  # invalidate before touching the worker or emitting UI signals
        self._queued_jobs = ()
        self._timer.stop()
        self._deadline_timer.stop()
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
        self._set_pending(False, reason if existed else '')
        return existed

    def invalidate(self, reason='edited'):
        return self.cancel_pending(reason)

    def close(self):
        self._closed = True
        self.cancel_pending('closed')

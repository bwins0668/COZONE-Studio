"""Main window integration for the paged, durable large-link queue.

v0.16 hooks (contract C10), called by the task list and the start-up code: ``_bulk_owns`` (is a task a resident bulk
row), ``_bulk_summary`` (the counts the dispatcher thread last reported through ``Bridge.bulk_summary``, a
:class:`BulkSummary`), ``_bulk_resume_held`` (「继续队列」 also resumes the batches this start held), ``_bulk_release``
(bulk rows leaving the main list: finished ones keep their outcome, the others wait in the bulk queue, held) and
``_bulk_startup`` (once after start-up: the persistent 「继续批量下载」 notice).  The breaker's notice offers to log in,
to skip the platform for this batch or to go on anyway; ``_bulk_login_saved`` ends its holds after a login.  At the
exit an import in progress stops without being canceled (the next start offers 「恢复整理」)."""
from __future__ import annotations

import logging
import uuid
from typing import NamedTuple

from PySide6.QtCore import QObject, Qt, SIGNAL
from PySide6.QtWidgets import QMessageBox

from ..core import platforms as PF
from ..core.bt_policy import BT_REMOVED_MESSAGE
from ..core.bulk_dispatch import BulkDispatcher
from ..core.bulk_control import BatchControlIntent, BatchOperation
from ..core.bulk_queue import BulkQueue
from ..core.models import Platform, TaskSpec
from ..core.media_options import has_selection
from ..core.scheduler import RUNNING
from ..core.settings import LOGIN_PLATFORMS, app_dir
from ..core.task_state import _url_key
from .bulk_dialog import BulkDialog
from .bulk_input import BULK_THRESHOLD
from .qthreads import FnWorker, disconnect_all, release

_log = logging.getLogger(__name__)
# (both important notices, core.notify_policy: a later routine notice covers them for a while only, and one waits
# under the other until it is over)
HELD_KEY = "bulk:held"                  # the persistent 「继续批量下载」 notice
BREAKER_KEY = "bulk:breaker:"           # + platform: the breaker's notice (one per platform)
REFUSAL_TEXTS = {"need_login": "需要登录", "need_verify": "需要验证", "anon_refused": "匿名访问受限"}


def breaker_key(batch_id: str, platform: str) -> str:
    return BREAKER_KEY + batch_id + ":" + platform


def _bulk_label(platform: str) -> str:
    return platform[6:] if platform.startswith("sites:") else PF.label(platform)


def _media_selection(window) -> tuple[bool, bool, bool, bool]:
    """Current content choice, including defaults for older non-GUI owners."""
    settings = getattr(window, 's', None)
    result = []
    for control, key in (('cb_img', 'images'), ('cb_vid', 'videos'),
                         ('cb_audio', 'audios'), ('cb_documents', 'documents')):
        checkbox = getattr(window, control, None)
        value = checkbox.isChecked() if checkbox is not None else getattr(settings, key, True)
        result.append(value if isinstance(value, bool) else True)
    return tuple(result)


class BulkSummary(NamedTuple):
    """What the bulk queue holds, as its dispatcher thread last reported (the GUI thread never queries the database):
    ``pending`` rows not yet in the main task list (held ones included), ``resident`` rows in the main task list, of
    these the ``running`` ones, ``failed`` rows, ``held`` rows (of the pending ones: held at start-up, removed by the
    user, stopped by the breaker) and ``paused_batches``."""

    pending: int = 0
    resident: int = 0
    running: int = 0
    failed: int = 0
    held: int = 0
    paused_batches: int = 0

    @classmethod
    def from_event(cls, data) -> "BulkSummary":
        """A summary from what ``Bridge.bulk_summary`` carried: a BulkSummary or a dict with these keys."""
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        out = {}
        for k in cls._fields:
            try:
                out[k] = max(0, int(data.get(k) or 0))
            except (TypeError, ValueError):
                out[k] = 0
        return cls(**out)


class BulkMixin:
    def _bulk_has_active(self, url: str) -> bool:
        """Whether a bulk row owns ``url`` in the main list now (memory only, no database on the GUI thread).  Rows that
        wait in the bulk queue - a paused batch's - never make a pasted link or a subscription 「已在队列中」."""
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        if dispatcher is None:
            return False
        try:
            key = _url_key(url)
        except Exception:  # noqa: BLE001 - a link the router cannot read is in no bulk row either
            return False
        return dispatcher.has_key(key)

    # ---------------------------------------------------------------- v0.16 hooks (module docstring)
    def _bulk_owns(self, task_id: str) -> bool:
        """True while task ``task_id`` is a resident row of the bulk queue (it never goes into tasks.json)."""
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        return dispatcher is not None and task_id in dispatcher.task_ids

    def _bulk_summary(self) -> BulkSummary:
        """The counts the dispatcher last reported; all zero until it reports."""
        return getattr(self, "_bulk_last_summary", None) or BulkSummary()

    def _bulk_summary_received(self, data) -> None:
        """``Bridge.bulk_summary`` (GUI thread): keep the latest counts for ``_bulk_summary``."""
        self._bulk_last_summary = BulkSummary.from_event(data)
        self._bulk_initial_summary_received = True

    def _bulk_resume_held(self) -> int:
        """「继续队列」 / 「继续批量下载」: the batches this start held go on (the user's own paused batches stay
        paused).  Returns how many of their rows wait; 0 when nothing was held."""
        held = getattr(self, "_bulk_held", None) or {}
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        if not held or dispatcher is None:
            return 0
        rows = sum(held.values())
        held.clear()
        self._bulk_startup()             # reset the published snapshot before a later real hold can return
        dispatcher.resume_held()
        self.notices.drop(HELD_KEY)
        return rows

    def _bulk_release(self, ids) -> int:
        """Bulk rows ``ids`` leave the main task list (Delete, 清除完成; contract C10): a finished row keeps its real
        outcome in the bulk queue (never in the main archive), an unfinished one goes back to pending, held, until its
        batch or platform goes on or 「继续这些」 is clicked - a running one is paused first (its resume point stays).
        Rows that are no bulk rows (any more) are removed like any task.  Returns how many."""
        ids = set(ids or ())
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        owned = {i for i in ids if dispatcher is not None and i in dispatcher.task_ids}
        if ids - owned:
            self._forget(ids - owned)
            self._tasks_dirty = True
        if owned:
            dispatcher.release_rows(owned)
            # (a running row stays visible while it stops; the others leave the list now)
            gone = {i for i in owned if getattr(self.sched.tasks.get(i), "status", "") != RUNNING}
            if gone:
                self._bulk_unloaded(gone)
        return len(ids)

    def _bulk_startup(self) -> None:
        """Once after start-up (after ``_safety_startup``): the batches this start held are told about with a notice
        that stays until they go on - its button, 「继续队列」 or 继续 in the bulk manager."""
        held = getattr(self, "_bulk_held", None) or {}
        rows = sum(held.values())
        if rows <= 0:
            self._bulk_held_notice_signature = None
            return
        if getattr(self, "_bulk_dispatcher", None) is None:
            return
        signature = tuple(sorted(held.items()))
        if getattr(self, "_bulk_held_notice_signature", None) == signature:
            return
        self.notify(f"上次没下完的批量任务已暂停：还有 {rows:,} 条待处理。", key=HELD_KEY, counted=False,
                    actions=[(f"继续批量下载（{rows:,} 条待处理）", self._bulk_resume_held),
                             ("批量管理", self._open_bulk)])
        self._bulk_held_notice_signature = signature

    def _bulk_login_saved(self, platform: str) -> None:
        """A login of ``platform`` was saved (the login window): the breaker's holds of it end in every batch."""
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        if dispatcher is not None and platform:
            dispatcher.login_saved(platform)
            self.notices.drop(BREAKER_KEY + platform)
            for key in [getattr(self.notices, "_sticky_key", ""), *getattr(self.notices, "held_keys", ())]:
                if key.startswith(BREAKER_KEY) and key.endswith(":" + platform):
                    self.notices.drop(key)

    def _bulk_wake(self, *_args) -> None:
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        if dispatcher is not None:
            dispatcher.wake()

    def _init_bulk(self) -> None:
        self._bulk_initial_summary_received = False
        self._bulk_store = None
        self._bulk_dispatcher = None
        self._bulk_dialog = None
        self._bulk_last_summary = BulkSummary()
        self._bulk_held: dict = {}            # batch id -> pending rows, held by this start (``_bulk_startup``)
        self._bulk_held_notice_signature = None
        self.bridge.bulk_removed.connect(self._bulk_unloaded, Qt.QueuedConnection)
        self.bridge.bulk_update.connect(self._bulk_updated, Qt.QueuedConnection)
        self.bridge.bulk_summary.connect(self._bulk_summary_received, Qt.QueuedConnection)
        # (a platform paused / resumed / cooled down: the bulk queue looks again at once)
        self.bridge.platform_state.connect(self._bulk_wake, Qt.QueuedConnection)
        try:
            store = BulkQueue(app_dir() / "bulk_queue.db")
            store.recover_claims()
            fresh = []
            # a normal start holds the batches (one persistent notice and 继续队列 resume them); an unattended start
            # that resumes its tasks, or 「启动时自动继续」, goes on downloading
            resume = (self.unattended or self._resume_restored) and self.s.restore_tasks
            if self._settings_unread():
                resume = False              # v0.17: settings that are only the defaults resume nothing (mw_selfcheck)
            if self.s.bulk_resume_on_start:
                store.resume_held()
            elif not resume:
                fresh = store.hold_ready_batches()
            self._bulk_held = dict(fresh)
            if not self.s.bulk_resume_on_start:
                self._bulk_held.update(store.startup_held())      # (held by an earlier start, never resumed)
            self._bulk_store = store
            dispatcher = BulkDispatcher(store, self.sched,
                                        on_unloaded=self.bridge.bulk_removed.emit,
                                        on_update=self.bridge.bulk_update.emit,
                                        on_summary=self.bridge.bulk_summary.emit,
                                        pacing=self.s.bulk_pacing_for,
                                        breaker=lambda: self.s.bulk_breaker,
                                        startup_held=[batch_id for batch_id, _rows in fresh])
            self._bulk_dispatcher = dispatcher
            dispatcher.start()
        except Exception as exc:
            _log.exception("无法打开批量队列")
            self.notify(f"批量队列暂不可用：{exc}", level="warn", timeout_ms=0)

    def _bulk_defaults(self) -> dict:
        stop = self.s.stop_on_existing if self.cb_incr.isChecked() else 0
        platforms = {}
        for platform in Platform:
            if platform in (Platform.UNKNOWN, Platform.BT):
                continue
            p = platform.value
            spec = TaskSpec(url="", platform=p, kind="", out_dir=self.s.out_dir,
                            cookies=self.s.cookie_spec(p), proxy=self.s.proxy_for(p),
                            options=self._task_options(p, stop))
            platforms[p] = spec.to_dict()
        for spec in platforms.values():
            for key in ("url", "id", "platform", "kind"):
                spec.pop(key, None)
        # Approval runs in the GUI once the background parser knows the platforms.
        return {"platforms": platforms, "_start_paused": True}

    def _open_bulk(self):
        if self._bulk_store is None:
            QMessageBox.warning(self, "批量管理", "批量队列无法打开，请查看程序日志。")
            return None
        dialog = self._bulk_dialog
        if dialog is None:
            dialog = BulkDialog(self._bulk_store, self, task_defaults=self._bulk_defaults,
                                platform_states=self.sched.platform_states)
            dialog.batch_action.connect(self._bulk_action)
            dialog.platform_action.connect(self._bulk_platform_action)
            dialog.batch_control_requested.connect(self._bulk_control)
            dialog.retry_stop_requested.connect(self._bulk_stop_retry)
            dialog.control_snapshot = self._bulk_dispatcher.operation_snapshot
            dialog.import_finished.connect(self._bulk_import_finished)
            dialog.receipt_ready.connect(self._bulk_receipt_ready)
            dialog.import_failed.connect(self._bulk_import_failed)
            dialog.recovery_finished.connect(self._bulk_reimport_done)
            dialog.changed.connect(self._bulk_dispatcher.wake)
            self._bulk_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        dialog.refresh()
        dialog.show_controls()
        return dialog

    def _bulk_control(self, batch_id: str, action: str, platform: str = '') -> None:
        dispatcher = self._bulk_dispatcher
        if dispatcher is None:
            return
        pending = getattr(self, '_bulk_approval_worker', None)
        if pending is not None and pending.batch_id == batch_id:
            pending.cancel()
        epoch, generation = dispatcher.control_context()
        media = _media_selection(self) if action == 'retry' else None
        intent = BatchControlIntent(uuid.uuid4().hex, epoch, generation, batch_id, action, platform or None, media)
        if action != 'retry':
            observation = dispatcher.submit_control(intent)
            self._bulk_control_feedback(observation)
            return
        if pending is not None:
            self.notify('正在检查批次设置，请等待；尚未执行新的重试。')
            return
        worker = FnWorker(lambda stop: self._bulk_store.get_batch(batch_id))
        worker.batch_id = batch_id
        self._bulk_approval_worker = worker
        if isinstance(self, QObject) and isinstance(worker, QObject):
            QObject.connect(
                worker,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda batch, error: self._bulk_control_ready(worker, intent, batch, error),
                Qt.QueuedConnection,
            )
        else:
            worker.done.connect(
                lambda batch, error: self._bulk_control_ready(worker, intent, batch, error),
                Qt.QueuedConnection,
            )
        worker.start()

    def _bulk_control_ready(self, worker, intent, batch, error):
        if worker is not getattr(self, '_bulk_approval_worker', None):
            return
        disconnect_all(worker.done)
        release(worker)
        dispatcher = self._bulk_dispatcher

        def current():
            return (worker is getattr(self, '_bulk_approval_worker', None) and not worker.cancelled
                    and not getattr(self, '_quitting', False) and not getattr(self, '_exit_saved', False)
                    and dispatcher is not None and dispatcher is self._bulk_dispatcher
                    and dispatcher.control_context() == (intent.session_epoch, intent.store_generation)
                    and intent.media_selection == (_media_selection(self) if len(intent.media_selection or ()) == 4
                                                   else _media_selection(self)[:2]))

        try:
            if error or batch is None or not current():
                if not worker.cancelled:
                    self.notify('批次或下载选项已变化，未执行旧的重试请求；请刷新后再试。', level='warn')
                return
            # Keep the worker token visible while a modal notice processes nested Qt events.
            # A later hold/cancel, option change or shutdown invalidates this approval too.
            if self._bulk_approve(batch) and current():
                self._bulk_control_feedback(dispatcher.submit_control(intent))
        finally:
            if worker is getattr(self, '_bulk_approval_worker', None):
                self._bulk_approval_worker = None

    def _bulk_stop_retry(self, operation_id: str) -> None:
        dispatcher = self._bulk_dispatcher
        if dispatcher is None:
            return
        try:
            self._bulk_control_feedback(dispatcher.stop_retry_remaining(operation_id, dispatcher.session_epoch))
        except ValueError:
            self.notify('这次后台操作已经结束或不在当前会话，未停止其他操作。')

    def _bulk_control_feedback(self, observation: BatchOperation) -> None:
        self.notify(observation.reason, level='warn' if observation.outcome in ('failed', 'stale') else 'info')
        dialog = getattr(self, '_bulk_dialog', None)
        if dialog is not None:
            dialog.show_controls()

    def _bulk_add_text(self, text: str, *, force: bool = False, start_when_ready: bool = False,
                       intent_id: str | None = None, source_text: str | None = None,
                       remaining_text: str = '') -> bool:
        """True means the large-input path owns this request, including refusals.  v0.17 ``force``: the caller has
        decided already, by its own count of the links, that this text goes to the bulk import (the line rule below
        is not asked). ``source_text`` guards the original editor when ``text`` was filtered; ``remaining_text``
        replaces it only after an accepted complete receipt still matches that source and input intent."""
        if not force and text.count("\n") < BULK_THRESHOLD and len(text) <= 65_536:
            return False
        if not self.input.accepts_text(text):
            return True
        dialog = self._open_bulk()
        if dialog is not None and dialog.import_text(text, start_when_ready=start_when_ready, intent_id=intent_id) is not False:
            # Receipt completion, not request ownership, permits clearing this intent's unchanged input.
            self._bulk_pending_input = text if source_text is None else source_text
            self._bulk_pending_backend = text
            self._bulk_pending_remaining = remaining_text
            self._bulk_pending_intent = intent_id
        return True

    def _bulk_import_failed(self, text: str) -> None:
        if text != getattr(self, '_bulk_pending_backend', getattr(self, '_bulk_pending_input', None)):
            return
        source_text = getattr(self, '_bulk_pending_input', text)
        current = getattr(self, '_input_intent_current', None)
        intent = getattr(self, '_bulk_pending_intent', None)
        self._bulk_pending_input = None
        if current is not None and intent and not current(intent):
            return
        if self.input.toPlainText() == source_text:
            return
        if not self.input.toPlainText():
            self.input.setPlainText(source_text)
        elif not self.input.append_text(source_text):
            self.notify("整理未完成，原粘贴文本已保存在批次源文件中；当前输入内容已保留", level="warn")

    def _bulk_import_file(self, path) -> bool:
        """v0.17: a TXT / CSV file (one dropped on the window) goes to the bulk import - the bulk manager opens and
        reads it in the background.  True when the import started (False: no bulk queue, or another import runs)."""
        dialog = self._open_bulk()
        if dialog is None:
            return False
        return bool(dialog.import_file(path))

    def _bulk_import_files(self, paths, *, intent_id=None) -> bool:
        dialog = self._open_bulk()
        return bool(dialog is not None and dialog.import_files(paths, intent_id=intent_id))

    def _bulk_import_finished(self, batch_id: str) -> None:
        self.notify('链接已整理并保存；接收不等于开始下载，可在批量管理查看并明确继续。', timeout_ms=6000)

    def _bulk_receipt_ready(self, data: dict) -> None:
        hook = getattr(self, '_input_bulk_receipt', None)
        if hook is not None:
            hook(data)
        current = getattr(self, '_input_intent_current', None)
        intent = data.get('intent_id')
        is_current = current is None or not intent or current(intent)
        if (data.get('detail_state') == 'complete' and data.get('accepted', 0) > 0 and is_current
                and intent == getattr(self, '_bulk_pending_intent', None)
                and self.input.toPlainText() == getattr(self, '_bulk_pending_input', None)):
            remaining = getattr(self, '_bulk_pending_remaining', '')
            if remaining:
                self.input.setPlainText(remaining)
            else:
                self.input.clear()
            self._bulk_pending_input = None
        if (data.get('start_requested') and data.get('detail_state') == 'complete'
                and data.get('accepted', 0) > 0 and is_current):
            self._bulk_action(data['receipt_id'], 'resume', intent_id=intent)

    def _bulk_approve(self, batch: dict) -> bool:
        platforms = batch.get("platforms", {})
        # Empty or malformed batches are never a reason to start a network task.
        if not isinstance(platforms, dict) or not platforms:
            return False
        if "bt" in platforms:
            self.notify(BT_REMOVED_MESSAGE, level="warn", timeout_ms=8000)
            return False
        configs = batch.get("template", {}).get("platforms", {})
        needs_media = any(not has_selection(configs.get(p, {}).get("options", {}))
                          for p in platforms)
        if needs_media and not any(_media_selection(self)):
            QMessageBox.information(self, "批量任务已保留", "图片、视频、音频和文档至少要选择一种，然后在批量管理中继续。")
            return False
        return True

    def _bulk_action(self, batch_id: str, action: str, platform: str | None = None, *, intent_id=None) -> None:
        if self._bulk_dispatcher is None:
            return
        pending = getattr(self, '_bulk_approval_worker', None)
        if pending is not None and pending.batch_id == batch_id:
            pending.cancel()             # a later user action cannot be undone by a late approval
        if action in ("resume", "retry"):
            if getattr(self, '_bulk_approval_worker', None) is not None:
                self.notify('正在检查另一批的设置，请等待；尚未开始的批次保持暂停。')
                return
            self._bulk_approval_serial = getattr(self, '_bulk_approval_serial', 0) + 1
            store = self._bulk_store
            generation = store._generation
            worker = FnWorker(lambda stop: store.get_batch(batch_id))
            worker.batch_id = batch_id
            worker.intent_id = intent_id
            worker.approval_serial = self._bulk_approval_serial
            self._bulk_approval_worker = worker
            if isinstance(self, QObject) and isinstance(worker, QObject):
                QObject.connect(
                    worker,
                    SIGNAL("done(PyObject,PyObject)"),
                    self,
                    lambda batch, error: self._bulk_approval_ready(
                        worker, batch_id, action, platform, generation, batch, error
                    ),
                    Qt.QueuedConnection,
                )
            else:
                worker.done.connect(
                    lambda batch, error: self._bulk_approval_ready(
                        worker, batch_id, action, platform, generation, batch, error
                    ),
                    Qt.QueuedConnection,
                )
            worker.start()
            return
        self._bulk_approval_serial = getattr(self, '_bulk_approval_serial', 0) + 1
        self._bulk_dispatch_action(batch_id, action, platform)

    def _bulk_approval_ready(self, worker, batch_id, action, platform, generation, batch, error):
        if worker is not getattr(self, '_bulk_approval_worker', None):
            return
        disconnect_all(worker.done)
        release(worker)
        try:
            if worker.cancelled:
                return
            # The receipt already validated this intent before its own clear
            # changed the editor revision. Keep its token visible while a modal
            # lets a later batch pause/cancel invalidate that approval.
            if getattr(self, '_quitting', False) or getattr(self, '_exit_saved', False):
                return
            if error or batch is None or generation != self._bulk_store._generation:
                self.notify('批次设置尚未读取，请刷新后重试；接收内容保留。', level='warn')
                return
            serial = getattr(worker, 'approval_serial', getattr(self, '_bulk_approval_serial', 0))
            # Some BulkMixin hosts delegate scheduling entirely to the dispatcher.
            # Preserve that absence as an owner identity across a nested modal.
            missing_scheduler = object()
            scheduler = getattr(self, 'sched', missing_scheduler)
            dispatcher = self._bulk_dispatcher
            resource_current = getattr(self, '_resource_bulk_approval_current', lambda _intent: True)
            if (serial != getattr(self, '_bulk_approval_serial', 0)
                    or not resource_current(getattr(worker, 'intent_id', None))):
                return
            if self._bulk_approve(batch):
                # Approval dialogs run a nested event loop. Exit,
                # pause, or a changed search owner wins over this return.
                if (worker is not getattr(self, '_bulk_approval_worker', None) or worker.cancelled
                        or getattr(self, '_quitting', False) or getattr(self, '_exit_saved', False)
                        or scheduler is not getattr(self, 'sched', missing_scheduler)
                        or getattr(scheduler, '_stop', False)
                        or dispatcher is not self._bulk_dispatcher
                        or generation != self._bulk_store._generation
                        or serial != getattr(self, '_bulk_approval_serial', 0)
                        or not resource_current(getattr(worker, 'intent_id', None))):
                    return
                self._bulk_dispatch_action(batch_id, action, platform)
        finally:
            if worker is getattr(self, '_bulk_approval_worker', None):
                self._bulk_approval_worker = None

    def _bulk_dispatch_action(self, batch_id, action, platform=None):
        if self._bulk_dispatcher is None:
            return
        if action == "resume" and self._bulk_held.pop(batch_id, None) is not None:
            self._bulk_startup()
            if not self._bulk_held:
                self.notices.drop(HELD_KEY)
        self._bulk_dispatcher.action(batch_id, action,
                                     media_selection=_media_selection(self),
                                     platform=platform)

    def _bulk_platform_action(self, batch_id: str, platform: str, op: str) -> None:
        """The bulk manager's platform chip menu: 'pause' / 'resume' the platform (Scheduler.pause_platform - the same
        state as 暂停本平台 in the main window), 'release' its holds in this batch, 'retry' its failed rows there."""
        if op == "pause":
            self._pause_platform(platform)
        elif op == "resume":
            self._resume_platform(platform)
            self._bulk_action(batch_id, "release", platform)
        elif op in ("release", "retry"):
            self._bulk_action(batch_id, op, platform)
            if op == "release":
                self.notices.drop(BREAKER_KEY + platform)

    def _bulk_unloaded(self, ids) -> None:
        self.model.remove_ids(set(ids))
        for task_id in ids:
            self._save_sigs.pop(task_id, None)
            self._login_hinted.discard(task_id)
        if self._log_task_id in ids:
            self._show_log()

    def _bulk_updated(self, event: dict) -> None:
        if isinstance(event.get('control'), BatchOperation):
            result = event['control']
            if result.finished or result.outcome == 'failed':
                self._bulk_control_feedback(result)
        if isinstance(event.get("startup_held"), dict):
            self._bulk_held = {b: int(n) for b, n in event["startup_held"].items() if int(n) > 0}
            self._bulk_startup()
            if not self._bulk_held:
                self.notices.drop(HELD_KEY)
        if event.get("action") in ("resume", "release") and event.get("batch_id"):
            prefix = BREAKER_KEY + str(event["batch_id"]) + ":"
            platform = str(event.get("platform") or "")
            for key in [getattr(self.notices, "_sticky_key", ""), *getattr(self.notices, "held_keys", ())]:
                if key.startswith(prefix) and (not platform or key == prefix + platform
                                               or (platform == "sites" and key.startswith(prefix + "sites:"))):
                    self.notices.drop(key)
        if isinstance(event.get("recovery"), dict):
            info = event["recovery"]
            self._tasks_dirty = True
            n = int(info.get("batches") or 0)
            actions = [(f"重新导入 {n} 批", self._bulk_reimport_sources)] if n else []
            self.notify(f"批量队列文件损坏，已另存为 {info.get('path')}，并新建空队列；已下载的文件保留。",
                        level="error", key="bulk:damaged", actions=actions)
        if event.get("error"):
            self.notify(str(event["error"]), level="warn", timeout_ms=10000, key="bulk:error")
        if isinstance(event.get("breaker"), dict):
            self._bulk_breaker_notice(event["breaker"])
        if isinstance(event.get("finished"), dict):
            self._bulk_finished_notice(event["finished"])
        if self._bulk_dialog is not None:
            self._bulk_dialog.show_controls()
            if isinstance(event.get("op"), dict):
                self._bulk_dialog.show_operation(event["op"])     # v0.17: 「正在取消：120,000 / 1,000,000」
            self._bulk_dialog.refresh(auto=True)

    def _bulk_reimport_sources(self) -> bool:
        dialog = self._open_bulk()
        return bool(dialog is not None and dialog.reimport_sources())

    def _bulk_reimport_done(self, result: dict) -> None:
        n = len(result.get("reimported") or ())
        skipped = result.get("skipped") or ()
        self.notices.drop("bulk:damaged")
        text = f"批量源恢复：已重新导入 {n} 批"
        if skipped:
            text += f"，跳过 {len(skipped)} 批：" + "；".join(skipped)
        self.notify(text, level="warn" if skipped else "info", key="bulk:recovered",
                    timeout_ms=0 if skipped else 15_000,
                    actions=[("批量管理", self._open_bulk)] if skipped else [])

    def _bulk_finished_notice(self, info: dict) -> None:
        """A batch ended: a notice, and a tray balloon when the window is not in front (P1)."""
        done, failed = int(info.get("done") or 0), int(info.get("failed") or 0)
        batch_id = str(info.get("batch_id") or "")
        actions = [("查看失败", lambda b=batch_id: self._bulk_show_failed(b))] if failed else []
        self.notify(f"批量下载完成：完成 {done:,} · 失败 {failed:,}", key="bulk:done:" + batch_id, actions=actions,
                    tray=not self.isActiveWindow(), timeout_ms=0 if failed else 15000)

    def _bulk_show_failed(self, batch_id: str) -> None:
        dialog = self._open_bulk()
        if dialog is not None and batch_id:
            dialog.status_filter.setCurrentIndex(dialog.status_filter.findData("failed"))
            dialog.select_batch(batch_id)

    def _bulk_breaker_notice(self, info: dict) -> None:
        """The breaker held a platform of a batch: one persistent notice per platform (C12 safety default)."""
        p = str(info.get("platform") or "")
        label = _bulk_label(p)
        name = str(info.get("name") or "")
        what = REFUSAL_TEXTS.get(str(info.get("reason") or ""), "连续被拒绝")
        batch_id = str(info.get("batch_id") or "")
        which = f"这批（{name}）" if name else "这批"
        actions = []
        if p in LOGIN_PLATFORMS:
            actions.append((f"登录 {label}", lambda p=p: self._bulk_breaker_login(p)))
        actions.append((f"跳过 {label}", lambda p=p, b=batch_id: self._bulk_breaker_skip(p, b)))
        actions.append(("仍然继续", lambda b=batch_id, p=p: self._bulk_breaker_go_on(b, p)))
        self.notify(f"{label} {what}：{which}的后续链接已暂停", level="warn", key=breaker_key(batch_id, p),
                    actions=actions, counted=False)

    def _bulk_breaker_login(self, platform: str) -> bool:
        """「登录 X」 of the breaker's notice: the login window; once a login is saved the held rows go on."""
        from .login_dialog import LoginBrowser

        dlg = LoginBrowser(platform, self, self.s)
        ok = dlg.exec()
        dlg.deleteLater()
        if not ok:
            return False
        self.sched.release_verify(platform)          # (a fresh login also ends a 「需要人工验证」 hold)
        self._refresh_queued_specs()
        self._bulk_login_saved(platform)
        return True

    def _bulk_breaker_skip(self, platform: str, batch_id: str = "") -> None:
        self.notices.drop(breaker_key(batch_id, platform) if batch_id else BREAKER_KEY + platform)
        self.notify(f"{_bulk_label(platform)} 的批量链接保持暂停，其他平台照常下载；可在「批量管理」里点该平台继续。",
                    timeout_ms=8000)

    def _bulk_breaker_go_on(self, batch_id: str, platform: str) -> None:
        self.notices.drop(breaker_key(batch_id, platform))
        if batch_id:
            self._bulk_action(batch_id, "release", platform)

    def _stop_bulk(self) -> None:
        """Stop admission without waiting on source I/O; release the bounded dispatcher window."""
        worker = getattr(self, '_bulk_approval_worker', None)
        if worker is not None:
            self._bulk_approval_worker = None
            worker.cancel()
            disconnect_all(worker.done)
            release(worker)
        dialog = getattr(self, "_bulk_dialog", None)
        if dialog is not None:
            dialog.shutdown(halt=True)
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        if dispatcher is None:
            return
        if not dispatcher.stop():
            _log.warning("批量队列仍在保存；未完成的领取记录将在下次启动恢复")
            return
        try:
            dispatcher.unload_for_exit()
        except Exception:  # noqa: BLE001 - the next start re-queues them as interrupted instead
            _log.exception("退出时没能退回排队中的批量链接；下次启动将按中断任务重新排队")

    def _checkpoint_bulk(self) -> None:
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        if dispatcher is not None:
            try:
                dispatcher.checkpoint()
            except Exception:
                _log.exception("保存批量队列续传状态失败；下次启动将按中断任务完整重扫")
        store = getattr(self, "_bulk_store", None)
        thread = getattr(dispatcher, "_thread", None)
        if store is not None and (thread is None or not thread.is_alive()):
            try:
                store.close()              # v0.17: the bulk manager's reader (it opens again when used)
            except Exception:  # noqa: BLE001
                _log.exception("关闭批量队列数据库出错")

"""Main-window-owned, runtime-only subscription intentions, route callbacks and save receipts."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import uuid
import weakref

from PySide6.QtCore import QTimer

from ..core import sites
from ..core.subscription_updates import (SubscriptionRef, UpdateIntent, UpdateOperation, UpdateTarget)
from ..core.subscriptions import subscription_route, run_signature as _run_signature
from .qthreads import FnWorker, release


@dataclass(frozen=True)
class PendingWrite:
    ref: SubscriptionRef
    signature: tuple
    save_serial: int


class SubscriptionUpdateController:
    def __init__(self, window):
        self.window = window
        self.operations = OrderedDict()
        self.latest = ''
        self.pending = {}  # captured subscription key -> (unique token, operation id, row token)
        self.workers = {}
        self.task_refs = {}
        self.pending_writes = {}
        self.dialog = None
        self.dialog_operation = ''
        self.closed = False
        self._opening = None
        self._opening_operation = ''
        self.timer = QTimer(window)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self._tick)

    def create(self, subs, *, auto=False, mark_new=False, tray=False, skip_paused=False,
               source_label='', preview=False):
        w = self.window
        images, videos = w.cb_img.isChecked(), w.cb_vid.isChecked()
        if not (images or videos):
            images = videos = True
        targets = []
        for sub in tuple(subs):
            img, vid = sub.media_choice(images, videos)
            options = w._sub_task_options(sub.platform, sub, img, vid)
            targets.append(UpdateTarget.capture(w.subs, sub, options))
        label = source_label or ('托盘更新' if tray else '自动更新' if auto else '列表更新' if mark_new else '手动更新')
        intent = UpdateIntent(uuid.uuid4().hex, label, auto, mark_new, tray, skip_paused, tuple(targets))
        op = UpdateOperation(intent, preview=preview)
        self.operations[op.operation_id] = op
        self.latest = op.operation_id
        # Live route requests and an open preview keep their ownership. Bound completed receipts only.
        for key in tuple(self.operations):
            if len(self.operations) <= 32:
                break
            old = self.operations[key]
            if old.phase in ('complete', 'cancelled') and key != self.dialog_operation and key != op.operation_id:
                self.operations.pop(key)
                for task_key in [entry for entry in self.task_refs if entry[0] == key]:
                    self.task_refs.pop(task_key, None)
        return op

    def bind_task(self, op, target, task):
        try:
            self.task_refs[op.operation_id, task.id] = weakref.ref(task)
        except TypeError:  # A test double need not support weak references; never retain a departed task instead.
            return

    def task(self, operation_id, task_id):
        ref = self.task_refs.get((operation_id, task_id))
        task = ref() if ref is not None else None
        return task if task is not None and self.window.sched.tasks.get(task_id) is task else None

    def view(self, op):
        persistence = self.persistence_status()
        return op.view(self.window.subs, persistence_message=persistence['message'],
                       can_retry_save=persistence['can_retry'],
                       task_exists=lambda task_id: self.task(op.operation_id, task_id) is not None)

    def preview(self, subs, source='selected'):
        if self.closed or getattr(self.window, '_exit_saved', False):
            return None
        previous = self.operations.get(self.dialog_operation or self._opening_operation)
        if previous is not None and previous.phase == 'preview':
            self.cancel(previous.operation_id)
        labels = {'selected': '选中的订阅', 'visible': '显示的订阅', 'all': '全部订阅'}
        all_ = source in ('visible', 'all')
        op = self.create(subs, mark_new=all_, skip_paused=all_, source_label=labels[source], preview=True)
        w = self.window
        members = {id(sub): sub for sub in w.subs.items}
        for target in op.intent.targets:
            sub = target.ref.member
            if not target.ref.matches(w.subs, members):
                op.set(target.token, 'changed', '原订阅已移除、替换或下载选择已变化。')
            elif getattr(w.subs, 'read_only', False):
                op.set(target.token, 'readonly', '订阅列表只读，未创建任务。')
            elif all_ and sub.paused:
                op.set(target.token, 'paused', '此入口跳过已暂停订阅；单独更新仍可手动选择。')
            else:
                route = subscription_route(target.ref.url)
                active = w.sched.find_active(route.url) if route is not None else None
                if active is not None or route is not None and w._bulk_has_active(route.url):
                    op.set(target.token, 'duplicate', '当前主队列或批量队列已有任务，提交时仍会原子复核。')
                elif route is None and sub.platform == 'sites' and sites.match_cached(target.ref.url) is None:
                    op.set(target.token, 'needs_route', '尚未准备站点路由；本次检查不启动网络、Cookie或后台匹配。')
                elif route is None:
                    op.set(target.token, 'unsupported', '当前没有可用的订阅更新路由。')
        self.show(op.operation_id)
        return op.operation_id

    def submit(self, operation_id):
        op = self.operations.get(operation_id)
        if self.closed or getattr(self.window, '_exit_saved', False) or op is None or op.phase != 'preview':
            return
        eligible = tuple(t.token for t in op.intent.targets
                         if op.outcomes[t.token].state in ('planned', 'needs_route', 'duplicate'))
        op.phase = 'complete'  # Seal before any callback or widget re-entry; submission happens once.
        try:
            self.window._queue_subscriptions([], auto=op.intent.auto, mark_new=op.intent.mark_new,
                tray=op.intent.tray, skip_paused=op.intent.skip_paused,
                _operation_id=operation_id, _target_tokens=eligible)
        except Exception:  # A partial submission keeps every row whose task was already accepted.
            for token in eligible:
                if op.outcomes[token].state in ('planned', 'needs_route', 'preparing'):
                    target = op.target(token)
                    pending = self.pending.get(target.ref.key)
                    if pending is not None and pending[1:] == (operation_id, token):
                        self.pending.pop(target.ref.key)
                    op.set(token, 'error', '本次提交未完成，请重新检查；已经创建的任务仍保留。')
        finally:
            self._sync_pending()
            op.finish()
            self.publish()

    def cancel(self, operation_id):
        op = self.operations.get(operation_id)
        if op is None:
            return
        for target in op.intent.targets:
            if op.outcomes[target.token].state in ('planned', 'needs_route', 'preparing'):
                current = self.pending.get(target.ref.key)
                if current is not None and current[1:] == (operation_id, target.token):
                    self.pending.pop(target.ref.key, None)
                op.set(target.token, 'cancelled', '已停止尚未加入任务的等待；已创建的任务仍由任务列表管理。')
        op.phase = 'cancelled' if not any(o.task_id for o in op.outcomes.values()) else 'complete'
        self._sync_pending()
        self.publish()

    def warm(self, op, targets):
        if self.closed:
            return
        todo = []
        for target in targets:
            old = self.pending.get(target.ref.key)
            if old is not None:
                old_op = self.operations.get(old[1])
                old_target = old_op.target(old[2]) if old_op is not None else None
                if old_target is not None and old_target.ref.matches(self.window.subs):
                    if op.intent.auto or old_target.content == target.content:
                        op.set(target.token, 'preparing_other', '另一项站点检查尚未结束，未重复创建任务；完成后可重新检查。')
                        continue
                if old_target is not None:
                    changed = not old_target.ref.matches(self.window.subs)
                    old_op.set(old_target.token, 'changed' if changed else 'cancelled',
                        '原订阅已变化，旧等待不再提交。' if changed else '较新的手动更新替代了尚未提交的下载选择。')
                    old_op.finish()
            token = uuid.uuid4().hex
            self.pending[target.ref.key] = (token, op.operation_id, target.token)
            op.set(target.token, 'preparing', '正在后台准备站点支持，尚未创建任务。')
            todo.append((target, token))
        self._sync_pending()
        if not todo:
            return
        urls = tuple(target.ref.url for target, _token in todo)  # Never pass mutable members to the worker.

        def work(stop):
            for url in urls:
                if stop():
                    break
                sites.match(url)
            return True

        worker_key = uuid.uuid4().hex

        def done(_result, error):
            self.workers.pop(worker_key, None)
            ready = []
            members = {id(sub): sub for sub in self.window.subs.items}
            try:
                for target, token in todo:
                    identity = (token, op.operation_id, target.token)
                    if self.pending.get(target.ref.key) != identity:
                        continue
                    self.pending.pop(target.ref.key, None)
                    if op.outcomes[target.token].state != 'preparing':
                        continue  # A terminal row is never permission for a late callback to admit a task.
                    try:
                        if self.closed or getattr(self.window, '_exit_saved', False):
                            op.set(target.token, 'cancelled', '窗口已结束，不再创建任务。')
                        elif not target.ref.matches(self.window.subs, members):
                            op.set(target.token, 'changed', '原订阅已移除、替换或下载选择已变化，未采用旧回调。')
                        elif getattr(self.window.subs, 'read_only', False):
                            op.set(target.token, 'readonly', '订阅列表已变为只读，未创建任务。')
                        elif error:
                            op.set(target.token, 'error', '站点检查未完成，可稍后重新检查。')
                        elif subscription_route(target.ref.url) is None:
                            op.set(target.token, 'unsupported', '站点准备后仍没有可用的订阅更新路由。')
                        else:
                            ready.append(target.token)
                    except Exception:
                        op.set(target.token, 'error', '站点路由检查未完成，可重新检查。')
                self._sync_pending()
                if ready and not self.closed and not getattr(self.window, '_exit_saved', False):
                    try:
                        self.window._queue_subscriptions([], auto=op.intent.auto, mark_new=op.intent.mark_new,
                            tray=op.intent.tray, skip_paused=op.intent.skip_paused,
                            _operation_id=op.operation_id, _target_tokens=tuple(ready))
                    except Exception:
                        for row_token in ready:
                            if op.outcomes[row_token].state == 'preparing':
                                op.set(row_token, 'error', '本次提交未完成，请重新检查；已经创建的任务仍保留。')
            finally:
                self._sync_pending()
                op.finish()
                self.publish()

        worker = None
        try:
            worker = FnWorker(work, abandon=True)
            from PySide6.QtCore import Qt
            worker.done.connect(done, Qt.QueuedConnection)
            self.workers[worker_key] = worker
            worker.start()
        except Exception:
            self.workers.pop(worker_key, None)
            for target, token in todo:
                if self.pending.get(target.ref.key) == (token, op.operation_id, target.token):
                    self.pending.pop(target.ref.key)
                    op.set(target.token, 'error', '站点检查未能启动，可重新检查。')
            if worker is not None:
                worker.cancel()
            self._sync_pending()
            op.finish()
            self.publish()
        finally:
            if worker is not None:
                release(worker)  # Retain a possibly started worker; only an unstarted/finished one may be deleted.

    def _sync_pending(self):
        self.window._site_sub_pending = set(self.pending)

    def track_write(self, store, sub, receipt):
        if self.closed or sub is None or receipt is None or receipt.sub is not sub or not receipt.applied:
            return
        key = id(store), id(sub)
        if receipt.saved:
            self.pending_writes.pop(key, None)
        else:
            self.pending_writes[key] = PendingWrite(SubscriptionRef.capture(store, sub), _run_signature(sub),
                                                    receipt.save_serial)
        self.publish()

    def persistence_status(self):
        store = self.window.subs
        count = abandoned = 0
        for key, pending in tuple(self.pending_writes.items()):
            if not pending.ref.is_member(store):
                # Keep ownership to reconcile a legitimate undo of the same object. Never adopt a new member.
                abandoned += 1
            elif _run_signature(pending.ref.member) != pending.signature:
                self.pending_writes.pop(key)  # A newer fact replaces last_*; never replay an older result.
            elif store.run_is_saved(pending.ref.member):
                self.pending_writes.pop(key)  # The successful primary write included this member and exact fact.
            else:
                count += 1
        text = f'本次有 {count} 个订阅结果未保存；重启后只会显示上次成功保存的结果。' if count else ''
        if abandoned:
            text += f' {abandoned} 项旧结果因原成员变化未保存，未写入其他订阅。'
        return dict(pending=count + abandoned, message=text.strip(),
                    can_retry=bool(count and not self.closed and not getattr(self.window, '_exit_saved', False)
                                   and not store.read_only and not store.damaged))

    def retry_save(self):
        if self.closed or getattr(self.window, '_exit_saved', False):
            return False
        status = self.persistence_status()
        saved = bool(status['can_retry'] and self.window.subs.save())
        self.publish()
        return saved

    def show(self, operation_id=None):
        op = self.operations.get(operation_id or self.latest)
        if self.closed or op is None:
            return None
        previous = self.operations.get(self.dialog_operation or self._opening_operation)
        if previous is not None and previous is not op and previous.phase == 'preview':
            self.cancel(previous.operation_id)
        if self.dialog is None:
            from .subscription_update_dialog import SubscriptionUpdateDialog
            token = self._opening = object()
            self._opening_operation = op.operation_id
            dialog = SubscriptionUpdateDialog(self.window, on_submit=self.submit, on_cancel=self.cancel,
                                              on_task=self.open_task, on_retry_save=self.retry_save)
            if self._opening is not token or self.closed:
                dialog.close()
                return self.dialog
            self._opening = None
            self._opening_operation = ''
            self.dialog = dialog
            dialog.finished.connect(lambda *_: self._dialog_destroyed(dialog))
            dialog.destroyed.connect(lambda *_: self._dialog_destroyed(dialog))
        self.dialog_operation = op.operation_id
        self.dialog.set_view(self.view(op))  # Revalidate after the QWidget constructor; no recapture.
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        self.timer.start()
        return self.dialog

    def _dialog_destroyed(self, dialog):
        if self.dialog is dialog:
            self.dialog = None
            self.dialog_operation = ''

    def open_task(self, operation_id, token):
        if self.closed or getattr(self.window, '_exit_saved', False):
            return
        op = self.operations.get(operation_id)
        outcome = op.outcomes.get(token) if op is not None else None
        task = self.task(operation_id, outcome.task_id) if outcome is not None else None
        if task is not None:
            self.window._open_task_results(task)

    def publish(self):
        if self.closed:
            return
        self._tick()
        self.timer.start()

    def _tick(self):
        if self.closed:
            return
        dlg = getattr(self.window, '_subs_dlg', None)
        try:
            if dlg is not None and dlg.isVisible():
                dlg._refresh_persistence()
            if self.dialog is not None and self.dialog.isVisible():
                op = self.operations.get(self.dialog_operation)
                if op is not None:
                    self.dialog.set_view(self.view(op))
            if not (dlg is not None and dlg.isVisible() or self.dialog is not None and self.dialog.isVisible()):
                self.timer.stop()
        except RuntimeError:  # A deferred Qt deletion is not permission to reuse a departed view.
            self.timer.stop()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.timer.stop()
        for _key, (_token, operation_id, row_token) in tuple(self.pending.items()):
            op = self.operations.get(operation_id)
            if op is not None:
                op.set(row_token, 'cancelled', '窗口已结束，不再创建任务。')
                op.finish()
        self.pending.clear()
        self._sync_pending()
        for worker in tuple(self.workers.values()):
            worker.cancel()
        if self.dialog is not None:
            self.dialog.close()

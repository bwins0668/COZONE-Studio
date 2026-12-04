"""Main-window presentation for local analysis, admission receipts and first-use help."""
from __future__ import annotations

from dataclasses import replace
import os

from PySide6.QtCore import QEvent, QObject, QTimer, QUrl, Qt
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QApplication

from ..core.onboarding import should_offer_help
from ..core.task_state import QUEUED
from .qthreads import FnWorker, release


class _ExperienceKeys(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self._watching = False
        window.installEventFilter(self)
        self._watch(window.isVisible())

    def _watch(self, visible):
        active = bool(visible and not getattr(self.window, '_experience_closed', True))
        app = QApplication.instance()
        if app is not None and active != self._watching:
            (app.installEventFilter if active else app.removeEventFilter)(self)
        self._watching = active

    def close(self):
        self._watch(False)
        self.window.removeEventFilter(self)

    def eventFilter(self, watched, event):  # noqa: N802
        if watched is self.window:
            if event.type() == QEvent.Show:
                self._watch(True)
            elif event.type() == QEvent.Hide:
                self._watch(False)
        if event.type() not in (QEvent.ShortcutOverride, QEvent.KeyPress) or event.key() != Qt.Key_Escape:
            return False
        window = self.window
        shell = getattr(window, "workspace_shell", None)
        if shell is not None and shell.current_workspace != "capture":
            return False
        if (getattr(window, "_experience_closed", True) or QApplication.activeModalWidget() is not None
                or QApplication.activePopupWidget() is not None):
            return False
        focus = QApplication.focusWidget()
        if focus is None or focus.window() is not window:
            return False
        controller = getattr(window, "_experience_controller", None)
        busy = bool(controller is not None and controller.busy)
        panel = window.input_experience
        help_open = not panel.coach.isHidden()
        if not busy and not (panel.toggle.isChecked() or help_open):
            return False
        event.accept()
        if event.type() == QEvent.KeyPress:
            if busy:
                window._cancel_input_pending("escape")
            else:
                panel.toggle.setChecked(False)
                if help_open:
                    window._dismiss_input_coach()
            window.input.setFocus(Qt.ShortcutFocusReason)
        return True


class InputExperienceMixin:
    def _init_input_experience(self):
        self._experience_closed = False
        self._experience_receipt = None
        self._experience_objects = {}
        self._experience_saved_path = ""
        self._experience_action_note = ""
        self._experience_path_generation = None
        self._coach_dismissed_run = False
        self._coach_manual = None
        panel = self.input_experience
        panel.edit_requested.connect(self._focus_input_row)
        panel.remove_requested.connect(self._remove_input_row)
        panel.resolve_requested.connect(self._resolve_input_rows)
        panel.cancel_requested.connect(lambda: self._cancel_input_pending("button"))
        panel.copy_requested.connect(self._copy_input_detail)
        panel.path_edit_requested.connect(lambda: self._open_settings_tab(getattr(self, "_experience_path_tab", "general")))
        panel.path_open_requested.connect(self._open_input_root)
        panel.path_check_requested.connect(self._check_input_root)
        panel.help_dismissed.connect(self._dismiss_input_coach)
        panel.help_toggled.connect(self._input_help_toggled)
        panel.mode_changed.connect(lambda _mode: self._refresh_input_destination())
        panel.undo_requested.connect(self._undo_input_receipt)
        panel.cancel_tasks_requested.connect(self._cancel_input_receipt_tasks)
        panel.open_result_requested.connect(self._open_input_saved_result)
        panel.file_details_requested.connect(self._open_input_receipts)
        self._experience_keys = _ExperienceKeys(self)
        QApplication.instance().focusChanged.connect(self._input_focus_visible)
        factory = getattr(self, "_input_controller_obj", None)
        if callable(factory):
            self._bind_input_experience(factory())
        from .path_preview_controller import PathPreviewController
        self._experience_path = PathPreviewController(self)
        self._experience_path.result_ready.connect(self._input_path_result)
        self._refresh_input_destination()
        self.bridge.changed.connect(self._refresh_receipt_waits, Qt.QueuedConnection)
        self.bridge.platform_state.connect(self._refresh_receipt_waits, Qt.QueuedConnection)
        self.bridge.bulk_summary.connect(self._refresh_input_coach, Qt.QueuedConnection)
        self._status_timer.timeout.connect(self._refresh_receipt_waits)
        QTimer.singleShot(50, self, self._refresh_input_coach)

    def _bind_input_experience(self, controller):
        if getattr(self, "_experience_controller", None) is controller:
            return
        self._experience_controller = controller
        controller.analysis_changed.connect(self._input_analysis_changed)
        controller.receipt_ready.connect(self._input_receipt_received)
        controller.pending_changed.connect(self.input_experience.set_pending)
        controller.refresh()

    def _input_analysis_changed(self, analysis):
        self.input_experience.set_analysis(analysis)
        self._refresh_input_destination()

    def _copy_input_detail(self, text):
        self._last_clip = str(text or "")
        QGuiApplication.clipboard().setText(self._last_clip)

    def _input_focus_visible(self, _previous, current):
        if (getattr(self, "_experience_closed", True) or current is None
                or current.window() is not self):
            return
        # Folding a section can move the focused editor after focusChanged; use the settled layout.
        QTimer.singleShot(0, self, lambda: self._ensure_input_focus_visible(current))

    def _ensure_input_focus_visible(self, current):
        if getattr(self, "_experience_closed", True) or QApplication.focusWidget() is not current:
            return
        from PySide6.QtWidgets import QScrollArea
        parent = current.parentWidget()
        while parent is not None and parent is not self:
            if isinstance(parent, QScrollArea) and parent.widget() is not None and parent.widget().isAncestorOf(current):
                parent.ensureWidgetVisible(current, 8, 8)
            parent = parent.parentWidget()

    def _input_destination_context(self):
        panel = self.input_experience
        receipt = getattr(self, "_experience_receipt", None)
        if panel._mode == "receipt" and receipt is not None:
            states = self.sched.peek_wait_snapshot(self._receipt_task_ids(receipt)).tasks
            roots = list(dict.fromkeys(state.out_dir for state in states if state.out_dir))
            if roots:
                prefix = ("本次使用多个保存位置：" + "；".join(roots) if len(roots) > 1 else "以实际任务保存根为准")
                tab = "bt" if all(state.platform == "bt" for state in states) else "general"
                return roots[0], "实际任务保存根", prefix, tab
        analysis = panel.analysis
        platforms = {row.candidate.platform for row in analysis.rows} if analysis is not None else set()
        from ..core import bt_policy

        bt_open = bt_policy.bt_enabled()
        if platforms == {"bt"}:
            if bt_open:
                return str(self.s.bt_root()), "BT 保存根", "内置 BT 下载/续传保存到该目录（设置→BT 下载可改）", "bt"
            return "", "外部客户端保存位置", "请在资源区复制磁链，交给外部客户端下载；保存位置由外部客户端设置", "general"
        prefix = "按平台／作者整理"
        if "bt" in platforms and not bt_open:
            prefix += "；磁链请在资源区复制，交给外部客户端处理"
        return str(self.s.out_dir or ""), "平台／作者／作品", prefix, "general"

    def _refresh_input_destination(self, *, inspect_root=False):
        if getattr(self, "_experience_closed", True) or not hasattr(self, "_experience_path"):
            return
        raw, rule, prefix, tab = self._input_destination_context()
        context = (raw, rule, prefix, tab)
        if not inspect_root and context == getattr(self, "_experience_destination_context", None):
            return
        self._experience_destination_context = context
        self._experience_destination_raw, self._experience_path_prefix, self._experience_path_tab = raw, prefix, tab
        panel = self.input_experience
        panel.path.setText(raw)
        panel.path.setToolTip(raw)
        panel.path_open.setEnabled(bool(raw))
        panel.path_open.setToolTip("打开显示的保存根目录")
        panel.path_note.setText(prefix + "；目录和写入权限尚未检查")
        self._experience_path_generation = None
        self._experience_path_generation = self._experience_path.request(
            raw, platform_rule=rule, inspect_root=inspect_root)

    def _input_path_result(self, result):
        if (getattr(self, "_experience_closed", True)
                or result.description.raw != getattr(self, "_experience_destination_raw", "")):
            return
        expected = self._experience_path_generation
        if expected is not None and result.generation != expected:
            return
        if expected is None and result.state != "unchecked":
            return
        prefix = self._experience_path_prefix + "；"
        text = prefix + (result.limitation or "目录和写入权限尚未检查")
        if result.state == "timeout":
            text = prefix + "本机检查超时，目录和写入权限仍未知；可重新检查或修改位置"
        elif result.state == "error":
            text = prefix + "暂时无法完成本机检查，目录和写入权限仍未知；可重新检查或修改位置"
        if result.free_bytes is not None:
            text += f"；本地卷剩余 {result.free_bytes / (1024 ** 3):.1f} GiB"
        if result.checked_at is not None:
            from datetime import datetime
            text += "（" + datetime.fromtimestamp(result.checked_at).strftime("%H:%M:%S") + "检查）"
        self.input_experience.path_note.setText(text)

    def _check_input_root(self):
        self._refresh_input_destination(inspect_root=True)
        receipt = self._experience_receipt
        if receipt is not None:
            self.sched.request_local_recheck(self._receipt_task_ids(receipt))

    def _open_input_root(self):
        path = getattr(self, "_experience_destination_raw", str(self.s.out_dir or ""))
        if path and not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self.notify("无法打开该保存位置，请检查路径或修改位置", level="warn")

    def _input_settings_committed(self, reason="settings_changed"):
        controller = getattr(self, "_experience_controller", None)
        if controller is not None:
            controller.invalidate(reason)
        if hasattr(self, "_experience_path") and not getattr(self, "_experience_closed", True):
            self._refresh_input_destination()

    def _refresh_input_coach(self, *_args):
        if (getattr(self, "_experience_closed", True) or self._coach_dismissed_run
                or self._coach_manual is not None):
            return
        summary = self._bulk_summary()
        pending = summary.pending + summary.resident + summary.held + summary.paused_batches
        recovery = bool(self._restore_hint or self._pending_restore or self._lib_problem
                        or getattr(self, "_bulk_held", None)
                        or not getattr(self, "_bulk_initial_summary_received", False))
        offered = should_offer_help(self.s, task_count=self.model.rowCount(), subscription_count=len(self.subs),
                                    bulk_pending=pending, recovery_pending=recovery)
        self.input_experience.set_help_visible(offered)

    def _input_help_toggled(self, visible):
        self._coach_manual = bool(visible)

    def _show_input_help(self):
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("capture")
        self._coach_manual = True
        self.input_experience.set_help_visible(True)
        self.input_experience.help_button.setFocus(Qt.OtherFocusReason)

    def _finish_input_coach(self):
        self._coach_dismissed_run = True
        self._coach_manual = None
        self.input_experience.set_help_visible(False)
        if self.s.onboarding_state != "pending":
            return
        previous = self.s.onboarding_state
        self.s.onboarding_state = "done"
        try:
            self.s.save()
        except OSError:
            self.s.onboarding_state = previous
            self.notify("使用提示已在本次收起，偏好尚未保存；可从「使用提示」重看", level="warn")

    def _dismiss_input_coach(self):
        self._finish_input_coach()
        self.input.setFocus(Qt.OtherFocusReason)

    def _input_receipt_received(self, receipt):
        if getattr(self, "_experience_closed", True):
            return
        old = self._experience_receipt
        changed = old is None or old.intent_id != receipt.intent_id
        self._experience_receipt = receipt
        if changed:
            self._experience_saved_path = ""
            self._experience_action_note = ""
        self._experience_objects = {
            tid: state for tid in receipt.task_ids
            if (state := self.sched.tasks.get(tid)) is not None
            and getattr(state, "_input_intent_id", None) == receipt.intent_id
        }
        self.input_experience.set_receipt(receipt)
        self._refresh_input_destination()
        if any(item.status in ("added", "requeued") for item in receipt.items) or receipt.batch_ids:
            self._finish_input_coach()
        self._refresh_receipt_waits()

    def _refresh_receipt_waits(self, *_args):
        receipt = getattr(self, "_experience_receipt", None)
        if getattr(self, "_experience_closed", True) or receipt is None:
            return
        if self.input_experience._mode == "receipt":
            self._refresh_input_destination()
        from ..core.local_wait_view import project
        ids = self._receipt_task_ids(receipt)
        reasons = project(self.sched.peek_wait_snapshot(ids), ids)
        lines = list(dict.fromkeys(item.text for item in reasons if item.text))
        if self._experience_action_note:
            lines.insert(0, self._experience_action_note)
        if not lines and ids:
            lines.append("接收记录已保留；任务结果与实际保存文件请查看任务列表")
        elif not lines and receipt.batch_ids:
            lines.append("文件已接收；请在文件接收详情查看开始、暂停及来源问题")
        self.input_experience.set_wait_text("；".join(lines))
        owned = {tid: state for tid, state in self._experience_objects.items()
                 if self.sched.tasks.get(tid) is state
                 and getattr(state, "_input_intent_id", None) == receipt.intent_id}
        added = {item.task_id for item in receipt.items if item.status == "added"}
        undoable = any(tid in added and state.status == QUEUED and not state.started and not state.ended
                       for tid, state in owned.items())
        self.input_experience.undo.setEnabled(undoable)
        self.input_experience.cancel_tasks.setEnabled(any(state.unfinished and not state.canceled for state in owned.values()))
        self.input_experience.open_result.setEnabled(bool(self._experience_saved_path))

    def _receipt_task_ids(self, receipt):
        ids = set(receipt.task_ids)
        dispatcher = getattr(self, "_bulk_dispatcher", None)
        if receipt.batch_ids and dispatcher is not None:
            ids.update(dispatcher.task_ids_for_batches(receipt.batch_ids))
        return tuple(sorted(ids))

    def _undo_input_receipt(self):
        receipt = self._experience_receipt
        if receipt is None:
            return
        added = {item.task_id for item in receipt.items if item.status == "added"}
        expected = {tid: state for tid, state in self._experience_objects.items() if tid in added}
        removed = set(self.sched.withdraw_queued(expected, intent_id=receipt.intent_id))
        if not removed:
            self._experience_action_note = "任务已经开始或状态已改变，未撤销；可取消本次任务，保留文件"
            self._refresh_receipt_waits()
            return
        self.model.remove_ids(removed)
        for tid in removed:
            self._save_sigs.pop(tid, None)
            self._login_hinted.discard(tid)
        self._tasks_dirty = True
        self._save_tasks(force=True)
        items = tuple(replace(item, status="cancelled", reason="尚未开始，已撤销加入", wait_reason="")
                      if item.task_id in removed else item for item in receipt.items)
        updated = replace(receipt, items=items, task_ids=tuple(i for i in receipt.task_ids if i not in removed))
        controller = self._experience_controller
        controller.replace_receipt(updated)
        controller.refresh()
        self._experience_action_note = f"已撤销 {len(removed)} 个尚未开始的新增项；原链接可在接收记录中复制"
        self._update_filter_count()
        self._refresh_receipt_waits()

    def _cancel_input_receipt_tasks(self):
        receipt = self._experience_receipt
        if receipt is None or getattr(self, "_experience_cancel_worker", None) is not None:
            return
        expected, scheduler, intent_id = dict(self._experience_objects), self.sched, receipt.intent_id
        def cancel(stop):
            accepted = []
            for tid, state in expected.items():
                if stop():
                    break
                if scheduler.cancel(tid, expected=state, intent_id=intent_id):
                    accepted.append(tid)
            return intent_id, tuple(accepted)
        worker = self._experience_cancel_worker = FnWorker(cancel)
        self._experience_cancel_intent = intent_id
        worker.done.connect(self._input_receipt_cancelled, Qt.QueuedConnection)
        worker.start()
        release(worker)

    def _input_receipt_cancelled(self, result, error):
        origin = getattr(self, "_experience_cancel_intent", None) or (result[0] if result else None)
        self._experience_cancel_worker = None
        if getattr(self, "_experience_closed", True):
            return
        receipt = self._experience_receipt
        if receipt is None or receipt.intent_id != origin:
            return
        if error:
            self.notify("部分任务尚未取消，请查看任务状态后重试", level="warn")
        elif receipt is not None and result[0] == receipt.intent_id:
            self._experience_action_note = f"已请求取消 {len(result[1])} 个本次任务；已保存文件保留"
        self._refresh_receipt_waits()

    def _input_file_saved(self, task_id, intent_id, status, path):
        receipt = getattr(self, "_experience_receipt", None)
        if (getattr(self, "_experience_closed", True) or receipt is None or status != "ok"
                or task_id not in receipt.task_ids or intent_id != receipt.intent_id or not path):
            return
        state = self._experience_objects.get(task_id)
        if (state is None or self.sched.tasks.get(task_id) is not state
                or getattr(state, "_input_intent_id", None) != receipt.intent_id):
            return
        self._experience_saved_path = str(path)
        self.input_experience.open_result.setEnabled(True)

    def _open_input_saved_result(self):
        if self._experience_saved_path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(self._experience_saved_path)))

    def _open_input_receipts(self, batch_ids):
        ids = tuple(batch_ids or ())
        if not ids:
            return
        dialog = self._open_bulk()
        if dialog is not None:
            dialog.open_receipt(ids[0]) if len(ids) == 1 else dialog.open_receipts(ids)

    def _close_input_experience(self):
        self._experience_closed = True
        for obj in (getattr(self, "_experience_controller", None), getattr(self, "_experience_path", None)):
            if obj is not None:
                obj.close()
        worker = getattr(self, "_experience_cancel_worker", None)
        if worker is not None:
            worker.cancel()
        keys = getattr(self, "_experience_keys", None)
        if keys is not None:
            keys.close()

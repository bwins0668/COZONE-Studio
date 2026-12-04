"""Fixed library scopes: atomic organization and non-destructive local file inspection."""
from __future__ import annotations

import copy
from dataclasses import dataclass

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout,
                               QFrame, QLabel, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from ..core.library_scopes import LibraryScopeCancelled, LibraryScopeError
from .library_export import OpWorker
from .qthreads import disconnect_all, release
from .studio.widgets import polish_studio_dialog, style_dialog_buttons


@dataclass(frozen=True)
class _Result:
    value: object = None
    error: str = ""
    cancelled: bool = False


class LibraryOrganizeDialog(QDialog):
    """One runtime-only, captured scope. Workers never read controls or open external files."""

    applied = Signal(object)
    retry_previews = Signal(object)

    def __init__(self, lib, *, query=None, rows=None, label="全部匹配作品", parent=None):
        super().__init__(parent)
        self.setWindowTitle("整理作品库")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(600, 560)
        self.lib = lib
        self.scope = None
        self.inspection = None
        self.label = str(label)
        self._query = copy.deepcopy(dict(query or {}))
        self._rows = None if rows is None else tuple(copy.deepcopy(list(rows)))
        self._worker = None
        self._kind = ""
        self._completion = None
        self._closed = False

        layout = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            layout,
            "整理作品库",
            "",
            spacing=6,
        )
        self.scope_label = QLabel("正在固定本次范围…")
        self.scope_label.setTextFormat(Qt.PlainText)
        self.scope_label.setWordWrap(True)
        self.scope_label.setAccessibleName("本次固定范围")
        layout.addWidget(self.scope_label)
        explanation = "更改筛选或新增下载不影响本次范围；核对文件不改索引。"
        self.scope_label.setToolTip("范围固定，核对文件不改索引")
        self.scope_label.setAccessibleDescription(explanation)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        form_widget = QWidget()
        form = QFormLayout(form_widget)
        form.setContentsMargins(0, 0, 0, 0)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.add_edit = QLineEdit()
        self.add_edit.setAccessibleDescription("多个标签用逗号分隔，保留其他标签")
        self.add_edit.setAccessibleName("添加标签")
        self.remove_edit = QLineEdit()
        self.remove_edit.setAccessibleName("移除标签")
        self.favorite = QComboBox()
        for text, value in (("保持原状", None), ("设为收藏", True), ("取消收藏", False)):
            self.favorite.addItem(text, value)
        self.favorite.setEnabled(bool(lib.has_favorite))
        self.favorite.setAccessibleName("收藏调整")
        self.seen = QCheckBox("仅将本次范围标为已看")
        self.seen.setEnabled(bool(lib.has_new))
        form.addRow("添加标签", self.add_edit)
        form.addRow("移除标签", self.remove_edit)
        form.addRow("收藏", self.favorite)
        form.addRow("新内容", self.seen)
        scroll.setWidget(form_widget)
        scroll.setMinimumHeight(form_widget.sizeHint().height())
        layout.addWidget(scroll, 1)

        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setTabChangesFocus(True)
        self.details.setCenterOnScroll(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.details.setAccessibleName("整理及文件核对详情")
        self.details.setPlaceholderText("核对结果列出缺失、打不开或解码失败的文件。")
        self.details.setMinimumHeight(80)
        layout.addWidget(self.details, 2)
        self.status = QLabel("正在读取索引，尚未修改任何资料。")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setAccessibleName("本次操作状态")
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 0)
        layout.addWidget(self.progress)

        actions = QHBoxLayout()
        self.apply_button = QPushButton("应用整理")
        self.check_button = QPushButton("核对文件")
        self.retry_button = QPushButton("重试异常预览")
        self.retry_button.setToolTip("重试已加载作品的异常预览")
        self.apply_button.clicked.connect(self.apply_changes)
        self.check_button.clicked.connect(self.inspect_files)
        self.retry_button.clicked.connect(self.retry_failed_previews)
        for button in (self.apply_button, self.check_button, self.retry_button):
            button.setAutoDefault(False)
            actions.addWidget(button)
        layout.addLayout(actions)
        footer = QHBoxLayout()
        self.cancel_button = QPushButton("取消本次操作")
        self.cancel_button.clicked.connect(self.cancel_work)
        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.close)
        self.close_button.setAutoDefault(False)
        footer.addWidget(self.cancel_button)
        footer.addStretch()
        footer.addWidget(self.close_button)
        layout.addLayout(footer)
        style_dialog_buttons(
            primary=(self.apply_button,),
            pill=(self.check_button, self.retry_button, self.cancel_button, self.close_button),
        )
        self._update_controls()
        QTimer.singleShot(0, self._capture)

    @property
    def busy(self):
        return self._worker is not None

    def _update_controls(self):
        if self._closed:
            return
        ready = not self.busy and self.scope is not None and self.scope.count > 0
        self.apply_button.setEnabled(ready)
        self.check_button.setEnabled(ready)
        self.retry_button.setEnabled(ready and self.inspection is not None and bool(self.inspection.issues))
        self.cancel_button.setEnabled(self.busy)
        self.progress.setVisible(self.busy)

    def _capture(self):
        if self._closed:
            return
        lib, query, rows = self.lib, self._query, self._rows
        self._start("capture", lambda stop, _report: lib.capture_scope(query=query, rows=rows, cancelled=stop))

    def _start(self, kind, operation):
        if self._closed or self.busy:
            return False
        lib = self.lib

        def run(stop, report):
            try:
                return _Result(value=operation(stop, report))
            except LibraryScopeCancelled:
                return _Result(cancelled=True)
            except LibraryScopeError as error:
                return _Result(error=str(error))
            except Exception as error:
                return _Result(error=str(error))
            finally:
                lib.close()  # This worker's connection; never the GUI thread's connection.

        worker = OpWorker(run)
        self._worker, self._kind, self._completion = worker, kind, None
        worker.done.connect(self._done, Qt.QueuedConnection)
        worker.progress.connect(self._progress, Qt.QueuedConnection)
        worker.finished.connect(lambda worker=worker: self._finished(worker), Qt.QueuedConnection)
        self.progress.setRange(0, 0)
        self.status.setText({"capture": "正在固定本次范围…", "organize": "正在保存本次整理…", "inspect": "正在核对已索引文件，不改动原资料…"}[kind])
        self._update_controls()
        try:
            worker.start()
        except Exception as error:
            # A failing start wrapper may have already run or even finished the real job.
            # Keep its slot and queued completion until the original handle's finished signal.
            if worker.isRunning() or worker.isFinished():
                self.status.setText("操作已经启动，正在等待实际结果…")
                return True
            self._worker = None
            disconnect_all(worker.done, worker.progress, worker.finished)
            release(worker)
            self.status.setText(f"未能开始：{error}")
            self._update_controls()
            return False
        return True

    def _done(self, result, error):
        if self._closed or self.sender() is not self._worker:
            return
        self._completion = _Result(error=str(error)) if error else result

    def _progress(self, done, total, _path):
        if self._closed or self.sender() is not self._worker:
            return
        self.progress.setRange(0, max(1, total))
        self.progress.setValue(done)
        self.status.setText(f"已核对 {done} / {total} 个文件；尚未修改索引。")

    def _finished(self, worker):
        if self._worker is not worker:
            return
        result, kind = self._completion, self._kind
        self._worker, self._completion = None, None
        release(worker)
        if self._closed:
            return
        if not isinstance(result, _Result):
            self.status.setText("操作未返回完整结果，请重新核对。")
        elif result.cancelled:
            self.status.setText("已取消本次操作，未提交整理。")
        elif result.error:
            self.status.setText(f"操作未完成：{result.error}")
        elif kind == "capture":
            self.scope = result.value
            self.scope_label.setText(f"{self.label} · 本次已固定 {self.scope.count} 条作品")
            self.status.setText("范围已固定。可以整理或核对文件。" if self.scope.count else "本次范围没有作品，请关闭后重新选择。")
        elif kind == "organize":
            receipt = result.value
            if receipt.committed:
                self.status.setText(f"整理已保存：本次 {receipt.count} 条作品，实际更改 {receipt.changed} 条。")
                self.applied.emit(receipt)
            else:
                self.status.setText("未确认保存完成，请刷新资料库核对。")
        elif kind == "inspect":
            self.inspection = result.value
            self._show_inspection()
        self._update_controls()

    def apply_changes(self):
        if self.scope is None or self.scope.count == 0:
            return False
        lib, scope = self.lib, self.scope
        options = dict(add_tags=self.add_edit.text(), remove_tags=self.remove_edit.text(),
                       favorite=self.favorite.currentData(), mark_seen=self.seen.isChecked())
        return self._start("organize", lambda stop, _report: lib.organize_scope(scope, cancelled=stop, **options))

    def inspect_files(self):
        if self.scope is None or self.scope.count == 0:
            return False
        lib, scope = self.lib, self.scope

        def check(stop, report):
            from ..core.library_preview_check import inspect_library_files
            files = lib.scope_files(scope, cancelled=stop)
            return inspect_library_files(files, cancelled=stop, progress=report)

        return self._start("inspect", check)

    def _show_inspection(self):
        report = self.inspection
        ending = "（已取消，以下是已核对部分）" if report.cancelled else ""
        self.status.setText(f"已核对 {report.checked} / {report.total} 个文件，异常 {report.issues_total} 个。{ending}")
        names = {"missing": "文件缺失", "unreadable": "无法读取", "decode_failed": "图片解码失败"}
        lines = [f"图片解码成功 {report.decoded_images} 个；视频及其他文件仅验证可读取 {report.readable_other} 个，未验证其解码。",
                 "本次核对没有删除或重建索引，也没有修改作品资料。", ""]
        for issue in report.issues:
            lines.append(f"{names.get(issue.state, issue.state)} · {issue.path}\n{issue.reason}")
        if report.issues_truncated:
            lines.append(f"另有 {report.issues_truncated} 个异常未在此列出；全部检查计数已包含这些文件。")
        self.details.setPlainText("\n".join(lines))

    def retry_failed_previews(self):
        if self._closed or self.busy or self.inspection is None:
            return False
        paths = tuple(dict.fromkeys(issue.path for issue in self.inspection.issues))
        self.status.setText("已请求重试当前已加载结果中的异常预览；其他作品可加载后再试。")
        self.retry_previews.emit(paths)
        return True

    def report_preview_retry(self, started, total):
        if self._closed:
            return
        text = (f"已请求重试 {started} 个已加载预览。" if started
                else "当前已加载结果中没有本次异常预览。")
        if total > started:
            text += f"另有 {total - started} 个请加载对应作品后再试。"
        self.status.setText(text)

    def cancel_work(self):
        if self._worker is not None:
            self._worker.cancel()
            self.cancel_button.setEnabled(False)
            self.status.setText("正在取消；已提交的整理仍会按实际结果报告。")

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            disconnect_all(worker.done, worker.progress, worker.finished)
            release(worker)

    def done(self, result):
        self.shutdown()
        super().done(result)

    def closeEvent(self, event):  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

"""Optional subscription update check and receipt; all effects stay with caller callbacks."""
from __future__ import annotations

from collections.abc import Mapping
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QHBoxLayout, QHeaderView,
                               QLabel, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout)

from .guards import settle_default


def _get(value, name, default=None):
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def _text(value) -> str:
    return "" if value is None else str(value)


class SubscriptionUpdateDialog(QDialog):
    """A nonmodal view of one operation, with no platform, filesystem or process access."""

    def __init__(self, parent=None, *, on_submit=None, on_cancel=None, on_task=None, on_retry_save=None):
        super().__init__(parent)
        self._on_submit, self._on_cancel = on_submit, on_cancel
        self._on_task, self._on_retry_save = on_task, on_retry_save
        self._operation_id = ""
        self._phase = "complete"
        self._rows = ()
        self._table_scope = None
        self._table_texts = ()
        self._details_identity = None
        self._details_text = None
        self._submitted = False
        self._cancelled = False
        self._can_submit = False
        self.setWindowTitle("订阅更新详情")
        self.setModal(False)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(720, 480)
        self.setMinimumSize(420, 360)

        self.scope_label = self._label()
        self.phase_label = self._label()
        self.policy_label = self._label("检查固定本次范围和下载内容；开始运行时仍会检查队列、登录和等待条件。")
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["订阅", "原始链接", "下载内容", "结果", "原因"])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideRight)
        self.table.setAccessibleName("本次订阅逐项结果")
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        for column, width in enumerate((110, 200, 160, 110, 220)):
            header.resizeSection(column, width)
        header.setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._show_row)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setTabChangesFocus(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.details.setAccessibleName("完整订阅更新详情")
        self.details.setMinimumHeight(60)
        self.write_status = self._label()
        self.write_status.hide()

        self.submit_button = self._button("提交更新", self._submit)
        self.cancel_button = self._button("停止等待", self._cancel)
        self.cancel_button.setToolTip("停止准备和等待，已建任务保留")
        self.cancel_hint = self._label("停止等待不会撤销已经创建的任务。")
        intent_buttons = QHBoxLayout()
        intent_buttons.addWidget(self.submit_button)
        intent_buttons.addWidget(self.cancel_button)
        intent_buttons.addStretch(1)
        self.copy_button = self._button("复制完整详情", self._copy)
        self.task_button = self._button("查看任务", self._task)
        self.retry_button = self._button("重试保存", self._retry_save)
        self.close_button = self._button("关闭", self.close)
        buttons = QHBoxLayout()
        for button in (self.copy_button, self.task_button, self.retry_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.scope_label)
        layout.addWidget(self.phase_label)
        layout.addWidget(self.policy_label)
        layout.addWidget(self.table, 3)
        layout.addWidget(self.details, 2)
        layout.addWidget(self.write_status)
        layout.addLayout(intent_buttons)
        layout.addWidget(self.cancel_hint)
        layout.addLayout(buttons)
        settle_default(self, None)
        self.set_view({})

    @staticmethod
    def _label(text=""):
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        return label

    @staticmethod
    def _button(text, callback):
        button = QPushButton(text)
        button.setAccessibleName(text)
        button.clicked.connect(callback)
        return button

    def set_view(self, view) -> None:
        operation_id = _get(view, "operation_id", "")
        same_operation = operation_id == self._operation_id
        if not same_operation:
            self._submitted = self._cancelled = False
        old_row = self.table.currentRow()
        old_token = _get(self._rows[old_row], "token") if 0 <= old_row < len(self._rows) else None
        self._operation_id = operation_id
        self._phase = _text(_get(view, "phase", "complete"))
        self._rows = tuple(_get(view, "rows", ()) or ())
        self._can_submit = bool(_get(view, "can_submit", False)) and self._phase == "preview"
        self.scope_label.setText("本次范围：" + _text(_get(view, "source_label", "")) + f" · {len(self._rows)} 个订阅")
        phases = {"preview": "检查结果，尚未提交", "preparing": "正在准备和提交",
                  "complete": "本次提交已结束", "cancelled": "已停止等待"}
        self.phase_label.setText(phases.get(self._phase, "更新详情"))
        scope = (operation_id, tuple(_get(row, "token") for row in self._rows))
        texts = tuple(tuple(_text(_get(row, field, "")) for field in
                            ("name", "url", "content", "state_label", "reason")) for row in self._rows)
        same_scope = scope == self._table_scope
        # Fixed membership/order is the normal receipt update. Preserve existing items and the reader's
        # current index, selection and scrollbars; even another row completing must not scroll to this row.
        blocked = self.table.blockSignals(True)
        try:
            if not same_scope:
                self.table.setRowCount(len(self._rows))
            for index, values in enumerate(texts):
                for column, text in enumerate(values):
                    if same_scope and text == self._table_texts[index][column]:
                        continue
                    item = self.table.item(index, column) if same_scope else None
                    if item is None:
                        item = QTableWidgetItem(text)
                        self.table.setItem(index, column, item)
                    else:
                        item.setText(text)
                    item.setToolTip("<qt>" + escape(text).replace("\n", "<br>") + "</qt>")
        finally:
            self.table.blockSignals(blocked)
        self._table_scope, self._table_texts = scope, texts
        if not same_scope and self._rows:
            selected = next((index for index, row in enumerate(self._rows)
                             if same_operation and old_token is not None and _get(row, "token") == old_token), 0)
            self.table.setCurrentCell(selected, 0)
            self.table.selectRow(selected)
        self.submit_button.setVisible(self._phase == "preview")
        self.submit_button.setEnabled(self._can_submit and not self._submitted and not self._cancelled
                                      and self._on_submit is not None)
        self.cancel_button.setVisible(self._phase in ("preview", "preparing"))
        self.cancel_button.setEnabled(not self._cancelled and self._on_cancel is not None)
        message = _text(_get(view, "persistence_message", ""))
        self.write_status.setText(message)
        self.write_status.setVisible(bool(message))
        self.retry_button.setVisible(bool(message) and self._on_retry_save is not None)
        self.retry_button.setEnabled(bool(_get(view, "can_retry_save", False)))
        self._show_row()

    def _row_text(self, row) -> str:
        return "\n".join(label + "：" + _text(_get(row, field, "")) for label, field in
                         (("订阅", "name"), ("原始链接", "url"), ("下载内容", "content"),
                          ("结果", "state_label"), ("原因", "reason")))

    def _current(self):
        index = self.table.currentRow()
        return self._rows[index] if 0 <= index < len(self._rows) else None

    def _show_row(self) -> None:
        row = self._current()
        identity = (self._operation_id, _get(row, "token") if row is not None else None)
        text = self._row_text(row) if row is not None else "本次没有订阅条目。"
        # A controller tick may change another row or only task availability. Keep the reader's document,
        # selection and scroll position when this same operation/row still has the same complete text.
        if identity != self._details_identity or text != self._details_text:
            self.details.setPlainText(text)
            self._details_identity = identity
            self._details_text = text
        self.task_button.setEnabled(row is not None and bool(_get(row, "can_open_task", False))
                                    and self._on_task is not None)

    def _copy(self) -> None:
        sections = [self.scope_label.text(), self.phase_label.text()]
        sections.extend(self._row_text(row) for row in self._rows)
        if self.write_status.text():
            sections.append(self.write_status.text())
        QApplication.clipboard().setText("\n\n".join(sections))

    def _submit(self) -> None:
        if not self._can_submit or self._submitted or self._cancelled or self._on_submit is None:
            return
        self._submitted = True
        self.submit_button.setEnabled(False)
        self._on_submit(self._operation_id)

    def _cancel(self) -> None:
        if self._cancelled or self._phase not in ("preview", "preparing") or self._on_cancel is None:
            return
        self._cancelled = True
        self.cancel_button.setEnabled(False)
        self.submit_button.setEnabled(False)
        self._on_cancel(self._operation_id)

    def _task(self) -> None:
        row = self._current()
        if row is not None and _get(row, "can_open_task", False) and self._on_task is not None:
            self._on_task(self._operation_id, _get(row, "token"))

    def _retry_save(self) -> None:
        if self.retry_button.isEnabled() and self._on_retry_save is not None:
            self._on_retry_save()

    def done(self, result: int) -> None:
        try:
            if self._phase == "preview" and not self._submitted:
                self._cancel()
        finally:
            super().done(result)

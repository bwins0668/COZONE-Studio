"""The result of a Discover selection, with actions on its exact task IDs."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QLabel, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget

from .widgets import StudioCard


@dataclass(frozen=True)
class AdmissionRow:
    title: str
    status: str
    detail: str = ""
    task_id: str = ""
    action: Callable[[], None] | None = None


class AdmissionResults(QWidget):
    locate_requested = Signal(str)

    def __init__(self, rows: list[AdmissionRow], parent: QWidget | None = None):
        super().__init__(parent)
        self.rows = tuple(rows)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        head_card = StudioCard(self, padding=(12, 10, 12, 10), spacing=4)
        counts = Counter(row.status for row in self.rows)
        summary = QLabel("  ·  ".join(f"{status} {count}" for status, count in counts.items()), head_card)
        summary.setTextFormat(Qt.PlainText)
        summary.setWordWrap(True)
        summary.setProperty("role", "section")
        head_card.body_layout().addWidget(summary)
        layout.addWidget(head_card)

        self.results = QListWidget(self)
        self.results.setAccessibleName("逐项入队结果")
        self.results.setWordWrap(True)
        for row in self.rows:
            line = f"{row.title} · {row.status}"
            if row.detail:
                line += "\n" + row.detail
            self.results.addItem(QListWidgetItem(line))
        layout.addWidget(self.results, 1)
        self.action_btn = QPushButton(self)
        self.action_btn.setProperty("tier", "primary")
        self.action_btn.setCursor(Qt.PointingHandCursor)
        layout.addWidget(self.action_btn)
        self.results.currentRowChanged.connect(self._sync_action)
        self.action_btn.clicked.connect(self._activate)
        self.results.setCurrentRow(0)

    def _sync_action(self, index: int) -> None:
        row = self.rows[index] if index >= 0 else None
        self.action_btn.setText("定位任务" if row and row.task_id else "在工坊打开")
        self.action_btn.setVisible(bool(row and (row.task_id or row.action)))

    def _activate(self) -> None:
        index = self.results.currentRow()
        if index < 0:
            return
        row = self.rows[index]
        if row.task_id:
            self.locate_requested.emit(row.task_id)
        elif row.action is not None:
            row.action()

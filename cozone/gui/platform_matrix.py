"""Responsive, read-only platform overview with explicit settings navigation."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QStyle, QStyledItemDelegate, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from . import theme

WIDE_HEADERS = ("平台", "显示", "下载方式", "登录", "同时", "请求间隔", "批量节奏", "冷却", "文件夹", "状态")
SMALL_HEADERS = ("平台", "登录", "节奏", "文件夹", "状态")


class _Pills(QStyledItemDelegate):
    def paint(self, painter, option, index):
        role = index.data(Qt.UserRole + 1)
        if role:
            theme.paint_pill(painter, option.rect.adjusted(4, 4, -4, -4), str(index.data() or ""), role,
                             font=option.font, selected=bool(option.state & QStyle.State_Selected))
        else:
            super().paint(painter, option, index)


class PlatformMatrix(QWidget):
    modify_requested = Signal(str)
    support_requested = Signal(str)

    def __init__(self, data, parent=None):
        super().__init__(parent)
        self.rows = list(data)
        self._wide = None
        title = QLabel("平台总览")
        f = title.font()
        f.setPointSizeF(12)
        f.setBold(True)
        title.setFont(f)
        hint = QLabel("查看支持的链接、登录、下载节奏与保存位置。此页只读，不会访问网站或读取 Cookie 内容。")
        hint.setWordWrap(True)
        hint.setForegroundRole(QPalette.PlaceholderText)
        self.table = QTableWidget(self)
        theme.style_table(self.table)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setWordWrap(False)
        self.table.setItemDelegate(_Pills(self.table))
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.modify = QPushButton("去修改…")
        self.modify.setEnabled(bool(self.rows))
        self.modify.clicked.connect(self._modify)
        bottom = QHBoxLayout()
        bottom.addWidget(self.detail, 1)
        self.support = QPushButton("支持范围与证据…")
        self.support.setAccessibleName("支持范围与离线证据")
        self.support.setAutoDefault(False)
        self.support.clicked.connect(self._support)
        actions = QVBoxLayout()
        actions.addWidget(self.support)
        actions.addWidget(self.modify)
        bottom.addLayout(actions)
        self.setTabOrder(self.table, self.support)
        self.setTabOrder(self.support, self.modify)
        layout = QVBoxLayout(self)
        layout.addWidget(title)
        layout.addWidget(hint)
        layout.addWidget(self.table, 1)
        layout.addLayout(bottom)
        self.table.itemSelectionChanged.connect(self._selection)
        self._fill()

    def _fill(self):
        selected = self.table.currentRow()
        self.table.blockSignals(True)
        wide = self.width() >= 940
        self._wide = wide
        headers = WIDE_HEADERS if wide else SMALL_HEADERS
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setRowCount(len(self.rows))
        for row, entry in enumerate(self.rows):
            login = ("无需登录" if entry.login.startswith("不需要") else
                     entry.login.replace("已保存登录（未验证）", "已保存 · 待验证").replace("浏览器登录（未验证）", "浏览器 · 待验证"))
            values = ([entry.label, "显示" if entry.shown else "隐藏", entry.engine, login, entry.concurrency,
                       entry.interval, entry.pacing, entry.cooldown, entry.folder, entry.status] if wide else
                      [entry.label, login, entry.interval + " · 同时 " + entry.concurrency, entry.folder, entry.status])
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setToolTip(entry.detail)
                item.setData(Qt.UserRole, entry.key)
                if col == 0:
                    item.setIcon(theme.mark_icon(entry.key))
                if col == (3 if wide else 1):
                    item.setData(Qt.UserRole + 1, entry.login_role)
                if col == len(headers) - 1:
                    item.setData(Qt.UserRole + 1, entry.status_role)
                if not entry.shown:
                    item.setForeground(theme.token("muted"))
                self.table.setItem(row, col, item)
        h = self.table.horizontalHeader()
        h.setStretchLastSection(False)
        h.setSectionResizeMode(QHeaderView.ResizeToContents)
        h.setSectionResizeMode(len(headers) - 2, QHeaderView.Stretch)
        if wide:
            h.setSectionResizeMode(2, QHeaderView.Fixed)
            h.resizeSection(2, 210)
        for col in ((3 if wide else 1), len(headers) - 1):
            h.setSectionResizeMode(col, QHeaderView.Fixed)
            metrics = self.table.fontMetrics()
            text_width = max((metrics.horizontalAdvance(self.table.item(row, col).text()) for row in range(len(self.rows))),
                             default=70)
            h.resizeSection(col, max(112, text_width + theme.PILL_PAD * 2 + 16))
        self.table.blockSignals(False)
        if self.rows:
            self.table.selectRow(max(0, min(selected, len(self.rows) - 1)))
        self._selection()

    def _selection(self):
        row = self.table.currentRow()
        self.detail.setText(self.rows[row].detail if 0 <= row < len(self.rows) else "选择一个平台查看完整说明")
        self.support.setEnabled(0 <= row < len(self.rows))

    def _modify(self):
        row = self.table.currentRow()
        if 0 <= row < len(self.rows):
            self.modify_requested.emit(self.rows[row].key)

    def _support(self):
        row = self.table.currentRow()
        if 0 <= row < len(self.rows):
            self.support_requested.emit(self.rows[row].key)

    def select_platform(self, key: str):
        row = next((i for i, entry in enumerate(self.rows) if entry.key == key), None)
        if row is not None:
            self.table.selectRow(row)
            self.table.scrollToItem(self.table.item(row, 0))

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if hasattr(self, "table") and (self.width() >= 940) != self._wide:
            self._fill()

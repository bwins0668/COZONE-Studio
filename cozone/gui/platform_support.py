"""DRAFT: literal, metadata-only support evidence view; no platform or kernel access.

Consumes SupportView/SupportEntry mappings or frozen objects supplied by core.
The owner validates async identities before calling set_view; this widget never
infers verification from an extractor name or claims that a website is online.
"""
from __future__ import annotations

from collections.abc import Mapping
from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QHBoxLayout, QHeaderView,
                               QLabel, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout)

from .guards import settle_default


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def _text(value):
    return "" if value is None else str(value)


def unavailable_view(key, label="", reason="尚未提供可信的离线能力证据。"):
    """An honest fallback when no metadata producer is connected, never a green state."""
    return dict(key=str(key), label=str(label or key), summary=reason,
                capabilities=(), accepted_links=(), refused_links=(), evidence=(),
                kernel_version="", kernel_state="unknown", kernel_reason=reason,
                advice=("查看随版本提供的能力说明；证据不足的项目保持未核验。",), can_check=False)


KERNEL_STATES = {
    "unchecked": "尚未核对", "checking": "正在核对本地资料", "compatible": "离线证据版本匹配",
    "incompatible": "离线证据版本不匹配", "missing": "缺少所需内核", "unknown": "无法判断",
}
SECTIONS = (("capabilities", "能力"), ("accepted_links", "接受链接"),
            ("refused_links", "拒绝链接"), ("evidence", "离线证据"))

# View-only names. Raw entries, identity, copy text and evidence remain intact.
HEADER_STATES = {**KERNEL_STATES, "compatible": "匹配", "incompatible": "不匹配", "unknown": "未核实"}
DISPLAY_NAMES = {
    "local-routing": "链接识别", "offline-engine": "离线引擎提取",
    "youtube-accept": "单个视频", "youtube-refuse": "搜索链接",
    "pinterest-accept": "单张图片", "pinterest-refuse": "搜索链接",
    "pinterest-engine-accept": "单张图片（引擎用例）", "pinterest-engine-refuse": "搜索链接（引擎用例）",
    "threads-accept": "单个帖子", "threads-refuse": "回复页",
    "niconico-accept": "单个视频", "niconico-refuse": "直播链接",
    "niconico-engine-accept": "单个视频（引擎用例）", "niconico-engine-refuse": "直播链接（引擎用例）",
    "twitch-accept": "录像", "twitch-refuse": "直播频道",
    "twitch-engine-accept": "录像（引擎用例）", "twitch-engine-refuse": "直播频道（引擎用例）",
    "tumblr-accept": "单篇帖子", "tumblr-refuse": "喜欢页",
    "tumblr-engine-accept": "单篇帖子（引擎用例）", "tumblr-engine-refuse": "喜欢页（引擎用例）",
}


def _display_version(version):
    sources = {"builtin": "程序内置", "frozen": "程序内置", "updated": "本机更新包",
               "running_application": "当前程序", "not_checked": "尚未检查", "unknown": "未知",
               "recorded:内置": "已记录：程序内置", "recorded:已更新": "已记录：本机更新包"}
    for raw, label in sources.items():
        version = version.replace("(" + raw + ")", "(" + label + ")")
    return version


class PlatformSupportDialog(QDialog):
    """Display-only callbacks; opening, selecting and copying cannot start any work."""

    check_requested = Signal(str)
    settings_requested = Signal(str)
    closed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("平台支持范围与证据")
        self.setModal(False)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(720, 480)
        self.setMinimumSize(420, 360)
        self._key = ""
        self._closed = False
        self._view = {}
        self._entries = ()
        self._identities = ()
        self._texts = ()
        self._details_identity = None
        self._details_text = None
        self.title = self._label()
        self.boundary = self._label("只显示本机离线资料与证据版本；不代表网站在线、账号有效或现在可以下载。")
        self.kernel_status = self._label()
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["类别", "项目", "当前声明或例子"])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.setAccessibleName("支持能力、接受和拒绝链接、离线证据")
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.resizeSection(0, 88)
        header.resizeSection(1, 160)
        header.resizeSection(2, 300)
        header.setStretchLastSection(True)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setTabChangesFocus(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.details.setAccessibleName("当前条目的完整能力与证据说明")
        self.details.setMinimumHeight(80)
        self.check_button = self._button("核对本地兼容", self._check)
        self.settings_button = self._button("去修改设置…", self._settings)
        self.copy_button = self._button("复制全部详情", self._copy)
        self.close_button = self._button("关闭", self.close)
        self.check_button.setToolTip("仅本地核对，不访问平台或登录")
        actions = QHBoxLayout()
        actions.addWidget(self.check_button)
        actions.addWidget(self.settings_button)
        actions.addStretch(1)
        footer = QHBoxLayout()
        footer.addWidget(self.copy_button)
        footer.addStretch(1)
        footer.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.title)
        layout.addWidget(self.boundary)
        layout.addWidget(self.kernel_status)
        layout.addWidget(self.table, 3)
        layout.addWidget(self.details, 2)
        layout.addLayout(actions)
        layout.addLayout(footer)
        self.table.itemSelectionChanged.connect(self._show_current)
        self.setTabOrder(self.table, self.details)
        self.setTabOrder(self.details, self.check_button)
        self.setTabOrder(self.check_button, self.settings_button)
        self.setTabOrder(self.settings_button, self.copy_button)
        self.setTabOrder(self.copy_button, self.close_button)
        settle_default(self, None)
        self.set_view(unavailable_view(""))

    @staticmethod
    def _label(text=""):
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        return label

    @staticmethod
    def _button(text, callback):
        button = QPushButton(text)
        button.setAccessibleName(text)
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        return button

    @property
    def platform_key(self):
        return self._key

    def set_view(self, view):
        if self._closed:
            return
        key = _text(_get(view, "key", ""))
        same_key = key == self._key
        self._key, self._view = key, view
        label = _text(_get(view, "label", key))
        state = _text(_get(view, "kernel_state", "unknown"))
        state = state if state in KERNEL_STATES else "unknown"
        version = _text(_get(view, "kernel_version", ""))
        self.title.setText(label + " · 支持范围与证据")
        self._raw_kernel_status = "本地兼容：" + KERNEL_STATES[state] + (" · " + version if version else "")
        shown_version = _display_version(version)
        self.kernel_status.setText("离线证据版本：" + HEADER_STATES[state]
                                   + (" · " + shown_version if shown_version else ""))
        self.check_button.setEnabled(bool(key) and _get(view, "can_check", False) is True and state != "checking")
        self.settings_button.setEnabled(bool(key))
        entries = []
        for field, section in SECTIONS:
            values = _get(view, field, ()) or ()
            if not isinstance(values, (list, tuple)):
                values = ()
            if not values:
                entries.append((section, "尚无资料", "未核验", "本机尚未提供这一项的可信离线证据。"))
            for entry in values:
                entries.append((section, _text(_get(entry, "name", "")),
                                _text(_get(entry, "value", "")), _text(_get(entry, "detail", ""))))
        if _get(view, "summary", ""):
            entries.append(("范围说明", "总体限制", _text(_get(view, "summary")), ""))
        entries.append(("本地兼容", "当前内核", KERNEL_STATES[state],
                        ("版本：" + version + "\n" if version else "") + _text(_get(view, "kernel_reason", ""))))
        advice = _get(view, "advice", ()) or ()
        if isinstance(advice, (list, tuple)):
            entries.extend(("可执行建议", f"建议 {number}", _text(text), "")
                           for number, text in enumerate(advice, 1))
        identities = tuple((entry[0], entry[1], index) for index, entry in enumerate(entries))
        same_scope = same_key and identities == self._identities
        old_row = self.table.currentRow()
        vertical, horizontal = self.table.verticalScrollBar().value(), self.table.horizontalScrollBar().value()
        blocked = self.table.blockSignals(True)
        try:
            if not same_scope:
                self.table.setRowCount(len(entries))
            for row, entry in enumerate(entries):
                for col, raw_text in enumerate(entry[:3]):
                    text = DISPLAY_NAMES.get(raw_text, raw_text) if col == 1 else raw_text
                    item = self.table.item(row, col) if same_scope else None
                    changed = not same_scope or row >= len(self._texts) or self._texts[row][col] != raw_text
                    if item is None:
                        item = QTableWidgetItem(text)
                        self.table.setItem(row, col, item)
                        changed = True
                    elif item.text() != text:
                        item.setText(text)
                    if changed:
                        item.setToolTip("<qt>" + escape(text).replace("\n", "<br>") + "</qt>")
            if not same_scope and entries:
                self.table.setCurrentCell(max(0, min(old_row, len(entries) - 1)) if same_key else 0, 0)
                self.table.selectRow(self.table.currentRow())
            if same_scope:
                # Updating another entry's status must not move the user's cell,
                # selection, scroll position, or detail cursor.
                self.table.verticalScrollBar().setValue(vertical)
                self.table.horizontalScrollBar().setValue(horizontal)
        finally:
            self.table.blockSignals(blocked)
        self._entries, self._identities, self._texts = tuple(entries), identities, tuple(entries)
        self._show_current()

    def _show_current(self):
        index = self.table.currentRow()
        entry = self._entries[index] if 0 <= index < len(self._entries) else None
        identity = (self._key, self._identities[index]) if entry is not None else (self._key, None)
        text = "\n".join((entry[0] + " · " + entry[1], entry[2], "", entry[3])) if entry else "选择一个条目查看完整原文。"
        if identity != self._details_identity or text != self._details_text:
            self.details.setPlainText(text)
            self._details_identity, self._details_text = identity, text

    def complete_text(self):
        lines = [_text(_get(self._view, "label", self._key)) + " · 支持范围与证据",
                 self.boundary.text(), _text(_get(self._view, "summary", "")), self._raw_kernel_status]
        for section, name, value, detail in self._entries:
            lines.extend(("", section + " · " + name, value, detail))
        return "\n".join(lines)

    def _copy(self):
        QApplication.clipboard().setText(self.complete_text())

    def _check(self):
        if not self._closed and self.check_button.isEnabled():
            self.check_requested.emit(self._key)

    def _settings(self):
        if not self._closed and self._key:
            self.settings_requested.emit(self._key)

    def _close_once(self):
        if not self._closed:
            self._closed = True
            self.closed.emit(self._key)

    def done(self, result):
        self._close_once()
        super().done(result)

    def closeEvent(self, event):  # noqa: N802
        self._close_once()
        super().closeEvent(event)

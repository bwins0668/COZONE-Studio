"""Opt-in single-video subtitle discovery; background work never owns Qt widgets."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
                               QLineEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from .studio.theme import studio_theme
from ..core.youtube_subtitles import SOURCES, clean_intent, read_catalog, video_id
from .qthreads import FnWorker, disconnect_all, release
from .studio.widgets import polish_studio_dialog, style_dialog_buttons


class YouTubeSubtitlesDialog(QDialog):
    def __init__(self, url, parent=None, *, selected=None, current_video=None, reader=read_catalog, proxy=None):
        super().__init__(parent)
        self.url, self.ident = str(url), video_id(url)
        self._reader, self._proxy, self._current_video = reader, proxy, current_video
        self._worker = None
        self._closed = False
        self._rows = ()
        self.choice = None
        self._selected = clean_intent(selected) if selected else None
        if self._selected and self._selected["video_id"] != self.ident:
            self._selected = None
        self.setWindowTitle("YouTube 字幕 · 单视频")
        self.resize(740, 540)
        layout = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            layout,
            "YouTube 字幕 · 单视频",
            "",
        )
        link = QLabel(self.url)
        link.setTextFormat(Qt.PlainText)
        link.setWordWrap(True)
        layout.addWidget(link)
        note = QLabel("默认不下载字幕。读取后可多选或清空语言。"
                      "原始 VTT 与视频同目录，不转 SRT，也不扫描频道或播放列表。")
        note.setTextFormat(Qt.PlainText)
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        layout.addWidget(note)
        line = QHBoxLayout()
        self.read_button = QPushButton("读取该视频的字幕语言")
        self.cancel_read = QPushButton("取消读取")
        self.cancel_read.setEnabled(False)
        self.search = QLineEdit()
        self.search.setAccessibleName("筛选字幕语言或来源")
        self.search.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        line.addWidget(self.read_button)
        line.addWidget(self.cancel_read)
        line.addWidget(self.search, 1)
        layout.addLayout(line)
        self.status = QLabel("尚未读取；没有发送字幕查询请求。")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["语言代码（勾选下载）", "语言名称", "来源", "保存格式"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table, 1)
        choices = QHBoxLayout()
        self.all_button = QPushButton("全选可用 VTT")
        self.none_button = QPushButton("清空 / 不下载")
        choices.addWidget(self.all_button)
        choices.addWidget(self.none_button)
        choices.addStretch(1)
        layout.addLayout(choices)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("应用字幕选择")
        style_dialog_buttons(
            primary=(self.read_button, self.buttons.button(QDialogButtonBox.Ok)),
            pill=(self.cancel_read, self.all_button, self.none_button, self.buttons.button(QDialogButtonBox.Cancel)),
        )
        layout.addWidget(self.buttons)
        self.read_button.clicked.connect(self.start_read)
        self.cancel_read.clicked.connect(self.cancel_reading)
        self.search.textChanged.connect(self.filter_rows)
        self.all_button.clicked.connect(self.select_all)
        self.none_button.clicked.connect(self.select_none)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.setInterval(45000)
        self._deadline.timeout.connect(self.read_timeout)

    def owner_valid(self):
        if self._closed:
            return False
        try:
            return self._current_video is None or self._current_video() == self.ident
        except Exception:
            return False

    def start_read(self):
        if not self.owner_valid():
            self.invalidate()
            return
        self._stop_worker()
        self._rows = ()
        self.table.setRowCount(0)
        self.read_button.setEnabled(False)
        self.cancel_read.setEnabled(True)
        self.status.setText("正在匿名读取该视频实际字幕；关闭或取消不会应用迟到结果…")
        reader, url, proxy = self._reader, self.url, self._proxy
        worker = FnWorker(lambda stop: reader(url, proxy=proxy, cancelled=stop, timeout=45), abandon=True)
        self._worker = worker
        worker.done.connect(self.read_finished)
        worker.start()
        self._deadline.start()

    def _stop_worker(self):
        self._deadline.stop()
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            disconnect_all(worker.done)
            release(worker)
        self.read_button.setEnabled(True)
        self.cancel_read.setEnabled(False)

    def cancel_reading(self):
        self._stop_worker()
        self.status.setText("已取消读取；没有应用字幕列表或新增下载。")

    def read_timeout(self):
        self._stop_worker()
        self.status.setText("字幕列表读取超时；没有应用迟到结果，可重试。")

    def invalidate(self):
        self._stop_worker()
        self.table.setRowCount(0)
        self._rows = ()
        self.status.setText("原视频链接已变化；旧字幕结果和选择不会应用，请重新打开。")
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(False)
        self.read_button.setEnabled(False)

    def read_finished(self, result, error):
        if self.sender() is not self._worker:
            return
        self._stop_worker()
        if not self.owner_valid():
            self.invalidate()
            return
        if error:
            self.status.setText("字幕列表读取失败；未应用选择：" + str(error))
            return
        if not result or result[0] != self.ident:
            self.status.setText("字幕资料视频身份不匹配；未应用。")
            return
        self._rows = tuple(result[1])
        self.table.setRowCount(len(self._rows))
        selected = self._selected["tracks"] if self._selected else []
        for index, row in enumerate(self._rows):
            for column, text in enumerate((row.language, row.name, SOURCES[row.source],
                                            "VTT" if row.vtt else "无 VTT，不能按此格式保存")):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    item.setCheckState(Qt.Checked if {"language": row.language, "source": row.source} in selected else Qt.Unchecked)
                    if not row.vtt:
                        item.setFlags(item.flags() & ~Qt.ItemIsEnabled)
                        item.setCheckState(Qt.Unchecked)
                self.table.setItem(index, column, item)
        self.table.resizeColumnsToContents()
        self.filter_rows()
        count = sum(row.vtt for row in self._rows)
        message = (f"本次读取返回 {len(self._rows)} 个语言/来源条目（已全部列出），其中 {count} 个可保存 VTT。"
                   if self._rows else "本次内核未返回可选字幕；也可能受匿名访问或内核限制。聊天重放不作为字幕语言。")
        warnings = result[2] if len(result) > 2 else ()
        if warnings:
            message += "\n内核提示，列表可能不完整：" + "；".join(str(v) for v in warnings)[:600]
        self.status.setText(message)

    def filter_rows(self, *_args):
        query = self.search.text().casefold()
        for index, row in enumerate(self._rows):
            self.table.setRowHidden(index, query not in (row.language + " " + row.name + " " + SOURCES[row.source]).casefold())

    def select_all(self):
        for index, row in enumerate(self._rows):
            if row.vtt:
                self.table.item(index, 0).setCheckState(Qt.Checked)

    def select_none(self):
        self._selected = None
        for index in range(len(self._rows)):
            self.table.item(index, 0).setCheckState(Qt.Unchecked)

    def accept(self):
        if not self.owner_valid():
            self.invalidate()
            return
        if self._worker is not None:
            self.status.setText("请等读取完成或先取消读取，再应用选择。")
            return
        tracks = [{"language": row.language, "source": row.source} for index, row in enumerate(self._rows)
                  if row.vtt and self.table.item(index, 0).checkState() == Qt.Checked]
        self.choice = {"video_id": self.ident, "tracks": tracks} if tracks else None
        self.shutdown()
        super().accept()

    def shutdown(self):
        self._closed = True
        self._stop_worker()

    def reject(self):
        self.shutdown()
        super().reject()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

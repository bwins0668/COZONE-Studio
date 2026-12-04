"""A fixed task-result snapshot with explicit, cancellable checks of the selected recorded path."""
from __future__ import annotations

import ntpath

from PySide6.QtCore import QDateTime, Qt, QTimer, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QGridLayout, QHeaderView, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from ..core.task_results import MAX_RESULT_RECORDS, ResultOwnerRef
from .guards import settle_default
from .studio.widgets import polish_studio_dialog, style_dialog_buttons

REPORT_LABELS = {'ok': '保存', 'skip': '跳过', 'fail': '失败', 'reported': '目录位置'}


class TaskResultDialog(QDialog):
    def __init__(self, scheduler, controller, parent=None, *, reveal_controller=None):
        super().__init__(parent)
        self.setWindowTitle('任务下载结果')
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setModal(False)
        self.resize(720, 480)
        self.setMinimumSize(360, 360)
        self._scheduler, self._controller = scheduler, controller
        self._reveal_controller = reveal_controller
        self._reveal_generation = None
        self._revealing = False
        self._state = self._spec = None
        self._rows = ()
        self._released = False
        self._generation = None
        self._response = None
        self._checking = False
        self.url = QLineEdit()
        self.url.setReadOnly(True)
        self.url.setAccessibleName('这份结果记录的任务链接')
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        self.banner = QLabel()
        self.banner.setTextFormat(Qt.PlainText)
        self.banner.setWordWrap(True)
        self.banner.hide()
        self.empty = QLabel('暂无逐文件记录。任务仍可能有下载文件。')
        self.empty.setTextFormat(Qt.PlainText)
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(['下载时报告', '文件或目录', '记录来源'])
        self.table.setAccessibleName('下载结果记录')
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setWordWrap(False)
        self.table.setMinimumHeight(64)
        self.table.verticalHeader().hide()
        for column in (0, 2):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.currentCellChanged.connect(self._row_changed)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setTabChangesFocus(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.details.setMinimumHeight(64)
        self.details.setMaximumHeight(80)
        self.details.setAccessibleName('所选结果完整路径与记录说明')
        self.probe_status = QLabel()
        self.probe_status.setTextFormat(Qt.PlainText)
        self.probe_status.setWordWrap(True)
        self.probe_status.setAccessibleName('当前位置检查状态')
        self.check_button = QPushButton('检查当前位置')
        self.copy_button = QPushButton('复制路径')
        self.open_button = QPushButton('在资源管理器中显示')
        self.open_button.setToolTip('仅定位文件或目录')
        self.refresh_button = QPushButton('刷新记录')
        self.close_button = QPushButton('关闭')
        for button, name in ((self.check_button, '检查所选结果当前位置'), (self.copy_button, '复制所选结果路径'),
                             (self.open_button, '在资源管理器中选中所选结果'), (self.refresh_button, '刷新这个任务的结果记录'),
                             (self.close_button, '关闭下载结果')):
            button.setAccessibleName(name)
        self.check_button.clicked.connect(self._check)
        self.copy_button.clicked.connect(self._copy)
        self.open_button.clicked.connect(self._open)
        self.refresh_button.clicked.connect(self._refresh)
        self.close_button.clicked.connect(self.close)
        footer = QGridLayout()
        footer.addWidget(self.check_button, 0, 0)
        footer.addWidget(self.copy_button, 0, 1)
        footer.addWidget(self.open_button, 0, 2)
        footer.addWidget(self.refresh_button, 1, 0)
        footer.addWidget(self.close_button, 1, 2)
        style_dialog_buttons(
            primary=(self.open_button,),
            pill=(self.check_button, self.copy_button, self.refresh_button, self.close_button),
        )
        layout = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            layout,
            '任务下载结果',
            '查看逐文件记录，并按需核对当前磁盘位置（不会执行文件）',
            spacing=8,
        )
        for widget in (self.url, self.summary, self.banner):
            layout.addWidget(widget)
        layout.addWidget(self.empty, 1)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.details)
        layout.addWidget(self.probe_status)
        self.reveal_status = QLabel()
        self.reveal_status.setTextFormat(Qt.PlainText)
        self.reveal_status.setWordWrap(True)
        self.reveal_status.setAccessibleName('资源管理器定位请求状态')
        self.reveal_status.hide()
        layout.addWidget(self.reveal_status)
        layout.addLayout(footer)
        self._controller.result_ready.connect(self._on_probe)
        if self._reveal_controller is not None:
            self._reveal_controller.result_ready.connect(self._on_reveal)
        self._watch = QTimer(self)
        self._watch.setInterval(250)
        self._watch.timeout.connect(self._watch_scope)
        settle_default(self)

    def _matches_locked(self):
        state = self._state
        return state is not None and self._scheduler.tasks.get(state.id) is state and self._owner_ref.matches(state)

    def show_task(self, state, *, expected_ref=None):
        with self._scheduler._lock:
            ref = ResultOwnerRef.capture(state) if expected_ref is None else expected_ref
            if self._scheduler.tasks.get(state.id) is not state or not ref.matches(state):
                return False
            self._state, self._spec, self._scope, self._owner_ref = state, state.spec, ref.scope, ref
            self._identity = (ref.url, ref.platform, ref.intent)
            self._history = state.result_history
            self._counts = (state.ok, state.skip, state.fail)
            self._status = state.status
            run = getattr(state, '_control_run_record', None)
            self._attempt = (run.get('token', '') if run and run.get('spec') is state.spec
                             and run.get('epoch') == getattr(state, '_attempt_epoch', 0) else '')
        self.url.setText(str(self._identity[0]))
        def number(value):
            return f'{value:,}' if type(value) is int and value >= 0 else '?'
        self.summary.setText('任务统计：保存 {} · 跳过 {} · 失败 {}；下方保留 {} 条记录'.format(
            *(number(n) for n in self._counts), len(self._history.records)))
        self.banner.hide()
        self.refresh_button.setEnabled(True)
        self._rows = tuple(reversed(self._history.records))
        self.empty.setVisible(not self._rows)
        self.table.setVisible(bool(self._rows))
        blocked = self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(self._rows))
            for row, record in enumerate(self._rows):
                source = '本轮记录' if record.attempt == self._attempt else '较早尝试' if self._attempt else '历史记录'
                name = ntpath.basename(record.path.rstrip('\\/')) or record.path
                for column, text in enumerate((REPORT_LABELS[record.status], name, source)):
                    self.table.setItem(row, column, QTableWidgetItem(text))
            if self._rows:
                self.table.setCurrentCell(0, 0)
        finally:
            self.table.blockSignals(blocked)
        self._row_changed()
        self._watch.start()
        return True

    def _coverage(self):
        lines = [f'仅保留最近最多 {MAX_RESULT_RECORDS} 条结果记录，长路径等可能使保留数更少。',
                 '当前位置需要主动检查；任务统计与历史记录的范围可能不同。']
        if not self._attempt:
            lines.append('以下记录可能来自较早尝试或重启前。')
        if self._history.omitted:
            lines.append(f'另有 {self._history.omitted:,} 条记录未保留。')
        if self._history.unavailable:
            lines.append('部分结果未能记录，列表不完整。')
        return lines

    def _current(self):
        row = self.table.currentRow()
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def _row_changed(self, *_args):
        if self._released:
            return
        record = self._current()
        self._cancel_reveal()
        self._checking, self._response = False, None
        self.open_button.setEnabled(False)
        self.check_button.setEnabled(record is not None)
        self.copy_button.setEnabled(record is not None)
        if record is None:
            self._controller.cancel()
            self._generation = None
            self.details.setPlainText('\n'.join(self._coverage()))
            self.probe_status.setText('未选择可检查的记录。')
            return
        lines = [f'下载时报告：{REPORT_LABELS[record.status]}', f'路径：{record.path}',
                 '记录时间：' + QDateTime.fromMSecsSinceEpoch(int(record.at * 1000)).toString('yyyy-MM-dd HH:mm:ss')]
        if record.original_path:
            lines.extend(['位置已跟随应用内成功改名。', '下载时原路径：' + record.original_path])
        if record.message:
            lines.append('说明：' + record.message + ('（说明已截取）' if record.message_clipped else ''))
        if record.kind == 'folder':
            lines.append('这是传输报告的目录位置，不代表其中每个文件已完成。')
        lines.extend(self._coverage())
        self.details.setPlainText('\n'.join(lines))
        self.probe_status.setText('当前位置尚未检查；下载时的报告不能证明文件现在仍存在。')
        self._generation = self._controller.request(record.path, record.kind)

    def _check(self):
        record = self._current()
        if record is not None and not self._released:
            self._cancel_reveal()
            self._checking, self._response = True, None
            self.open_button.setEnabled(False)
            self.probe_status.setText('正在检查当前路径…')
            self._generation = self._controller.request(record.path, record.kind, inspect_path=True)

    @Slot(object)
    def _on_probe(self, response):
        record = self._current()
        if (self._released or record is None or response.generation != self._generation
                or (response.path, response.kind) != (record.path, record.kind)):
            return
        if response.state == 'unchecked':
            if not self._checking:
                self.probe_status.setText('当前位置尚未检查；下载时的报告不能证明文件现在仍存在。')
            return
        self._checking, self._response = False, response
        self.open_button.setEnabled(response.state == 'present' and self._reveal_controller is not None
                                    and not self._revealing)
        text = {
            'missing': '当前位置未找到。可重新检查或复制记录路径定位。',
            'unreadable': '当前无法读取这个位置，状态未知；可能无权限或存储暂不可用。',
            'kind_changed': '当前位置的文件/目录类型与记录不同，请复制路径核对。',
            'unsupported': '此路径格式暂不能检查，请复制路径手动定位。',
            'timeout': '检查未能及时完成，当前位置状态未知；可稍后重查。',
            'cancelled': '检查已取消，当前位置尚未确认。',
            'error': '当前位置检查未完成，状态未知。',
        }.get(response.state, '当前位置状态未知。')
        if response.state == 'present':
            text = (f'当前位置有文件（{response.size:,} 字节）；这里只检查存在和类型，不能确认内容完整。'
                    if response.actual_kind == 'file' else '当前位置有目录；不代表其中每个文件已完成。')
        if response.checked_at is not None:
            text += ' 检查于 ' + QDateTime.fromMSecsSinceEpoch(int(response.checked_at * 1000)).toString('HH:mm:ss')
        self.probe_status.setText(text)

    def _copy(self):
        record = self._current()
        if record is not None:
            QGuiApplication.clipboard().setText(record.path)

    def _open(self):
        record, response = self._current(), self._response
        if (self._released or self._revealing or self._reveal_controller is None
                or record is None or response is None or response.state != 'present'
                or (response.generation, response.path, response.kind) != (self._generation, record.path, record.kind)):
            return
        self._revealing = True
        self.open_button.setEnabled(False)
        self.probe_status.hide()
        self.reveal_status.setText('正在请求资源管理器定位这个文件或目录…')
        self.reveal_status.show()
        try:
            self._reveal_generation = self._reveal_controller.request(record.path, record.kind, reveal=True)
        except Exception:
            self._revealing = False
            self._reveal_generation = None
            self._response = None
            self.reveal_status.setText('定位请求未能开始，请复制路径或重新检查。')

    def _cancel_reveal(self):
        self._reveal_generation = None
        self._revealing = False
        if self._reveal_controller is not None:
            self._reveal_controller.cancel()
        self.reveal_status.hide()
        self.probe_status.show()

    @Slot(object)
    def _on_reveal(self, response):
        record = self._current()
        if (self._released or record is None or response.generation != self._reveal_generation
                or (response.path, response.kind) != (record.path, record.kind) or response.state == 'unchecked'):
            return
        self._revealing = False
        if response.state == 'requested':
            text = '已向资源管理器提交定位请求，将在上级文件夹中选中此项；不运行文件。'
            self.open_button.setEnabled(self._response is not None and self._response.state == 'present')
        else:
            self._response = None
            self.open_button.setEnabled(False)
            text = {
                'missing': '当前位置未找到，无法定位；可复制路径或重新检查。',
                'kind_changed': '当前位置的文件/目录类型已改变，请重新检查；不运行文件。',
                'unsupported': '此位置暂不能安全定位；可复制路径手动查找。',
                'timeout': '定位请求未能及时确认；可复制路径。已交给系统的请求可能稍后显示。',
                'cancelled': '定位请求已取消；已交给系统的请求无法撤回。',
            }.get(response.state, '定位请求未能确认，请复制路径或重新检查。')
        self.reveal_status.setText(text)
        self.probe_status.hide()
        self.reveal_status.show()

    def _refresh(self):
        with self._scheduler._lock:
            current = self._matches_locked()
        if current:
            if not self.show_task(self._state, expected_ref=self._owner_ref):
                self._watch_scope()
        else:
            self._watch_scope()

    def _watch_scope(self):
        if self._released or self._state is None:
            return
        with self._scheduler._lock:
            current = self._matches_locked()
            changed = current and (self._state.result_history is not self._history
                or (self._state.ok, self._state.skip, self._state.fail) != self._counts or self._state.status != self._status)
        self.refresh_button.setEnabled(current)
        if not current:
            self.banner.setText('原任务已变化或移除，此处保留打开时的记录；重新打开可查看新的任务。')
            self.banner.show()
        elif changed:
            self.banner.setText('任务有新的状态或记录，点“刷新记录”查看。')
            self.banner.show()

    def _release(self):
        if self._released:
            return
        self._released = True
        self._watch.stop()
        self._controller.cancel()  # The MainWindow keeps the sole service across dialog close/reopen.
        self._cancel_reveal()
        try:
            self._controller.result_ready.disconnect(self._on_probe)
        except (RuntimeError, TypeError):
            pass
        if self._reveal_controller is not None:
            try:
                self._reveal_controller.result_ready.disconnect(self._on_reveal)
            except (RuntimeError, TypeError):
                pass

    def closeEvent(self, event):  # noqa: N802
        self._release()
        super().closeEvent(event)

    def reject(self):
        self._release()
        super().reject()

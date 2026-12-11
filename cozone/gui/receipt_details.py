"""Bounded receipt pages and repair actions. Every source/SQLite/export operation is off-thread."""
from __future__ import annotations

import uuid

from PySide6.QtCore import QObject, Qt, SIGNAL, Signal
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
                               QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from ..core.receipt_import import submit_corrections
from ..core.receipt_store import ReceiptStore
from ..core.source_records import text_sample
from .bt_files_dialog import display_name
from .qthreads import FnWorker, disconnect_all, release
from .studio.widgets import polish_studio_dialog, style_dialog_buttons


class ReceiptDetailsDialog(QDialog):
    correction_received = Signal(dict)

    def __init__(self, bulk, batch_id, parent=None, *, batch_ids=None):
        super().__init__(parent)
        self.bulk, self.batch_id = bulk, batch_id
        self.store = ReceiptStore(bulk)
        self._worker, self._closed, self._generation = None, False, bulk._generation
        self._job_state = None
        self._after, self._history, self._next = 0, [], None
        self._operation_key, self._operation_id = None, None
        self._batch_ids = tuple(batch_ids or (batch_id,))
        self._file_names = None
        self._original_raw = ''
        self.setWindowTitle('接收结果与问题修正')
        self.resize(900, 680)
        layout = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            layout,
            '接收结果与问题修正',
            '分页查看导入问题并提交单条修正，已接收内容保持不变',
        )
        self.files = QComboBox()
        self.files.setAccessibleName('本次接收的来源文件')
        self.files.setVisible(len(self._batch_ids) > 1)
        self.files.currentIndexChanged.connect(self._select_batch)
        layout.addWidget(self.files)
        self.summary = QLabel('正在后台读取接收结果…')
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['记录', '物理行', '结果', '原因'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table)
        row = QHBoxLayout()
        self.previous = QPushButton('上一页问题')
        self.next = QPushButton('下一页问题')
        self.read = QPushButton('查看原片段')
        self.copy = QPushButton('复制原片段')
        self.copy.setToolTip('复制保留原字符的片段；最多8KiB，截断时请先核对完整来源')
        self.export = QPushButton('导出问题…')
        for button in (self.previous, self.next, self.read, self.copy, self.export):
            row.addWidget(button)
        layout.addLayout(row)
        self.original = QPlainTextEdit()
        self.original.setReadOnly(True)
        self.original.setTabChangesFocus(True)
        self.original.setAccessibleName('已验证原片段或已保存的问题样本')
        self.original.setMaximumBlockCount(1000)
        layout.addWidget(self.original)
        self.editor = QPlainTextEdit()
        self.editor.setTabChangesFocus(True)
        self.editor.setAccessibleName('仅修正所选问题的内容')
        self.editor.setPlaceholderText('选择问题，查看原片段后编辑；这里只提交修正内容，原批次已接收内容不会重跑')
        layout.addWidget(self.editor)
        bottom = QHBoxLayout()
        self.submit = QPushButton('接收修正内容（先暂停）')
        self.cancel = QPushButton('取消本次操作')
        self.close_button = QPushButton('关闭')
        for button in (self.submit, self.cancel, self.close_button):
            bottom.addWidget(button)
        layout.addLayout(bottom)
        style_dialog_buttons(
            primary=(self.submit,),
            pill=(self.previous, self.next, self.read, self.copy, self.export, self.cancel, self.close_button),
        )
        self.previous.clicked.connect(self._previous_page)
        self.next.clicked.connect(self._next_page)
        self.read.clicked.connect(self._read)
        self.copy.clicked.connect(lambda: QApplication.clipboard().setText(self._original_raw))
        self.export.clicked.connect(self._export)
        self.submit.clicked.connect(self._submit)
        self.cancel.clicked.connect(self.cancel_current)
        self.close_button.clicked.connect(self.reject)
        self.load_page()

    def _job(self, function, done):
        busy = getattr(self.bulk, '_receipt_ui_worker', None)
        if self._worker is not None or busy is not None or self._closed:
            self.summary.setText('正在处理本次操作，请等待或先取消；输入内容保留。')
            return False
        worker = FnWorker(function)
        self._worker = worker
        state = dict(worker=worker, callback=done, received=False, finished=False, abandoned=False,
                     settled=False, finishing=False, released=False, result=None, error=None)
        self._job_state = state
        self.files.setEnabled(False)
        self.bulk._receipt_ui_worker = worker
        worker.finished.connect(lambda: self._thread_finished(state))
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda result, error: self._done(worker, done, result, error, state=state),
            Qt.QueuedConnection,
        )
        worker.start()
        return True

    def _release_slot(self, worker):
        if getattr(self.bulk, '_receipt_ui_worker', None) is worker:
            self.bulk._receipt_ui_worker = None

    @staticmethod
    def _release_worker_once(state):
        if not state['released']:
            state['released'] = True
            release(state['worker'])

    def _thread_finished(self, state):
        state['finished'] = True
        self._finish_job(state)

    def _done(self, worker, callback, result, error, *, state=None):
        state = state if state is not None else self._job_state
        if (state is None or state['worker'] is not worker or state['received'] or state['abandoned']
                or worker is not self._worker):
            return
        state.update(received=True, result=result, error=error)
        self._finish_job(state)

    def _finish_job(self, state):
        # Either queued signal may arrive first. Keep both the view and shared slot busy until the real thread
        # finished AND its result callback completed; shutdown instead abandons the result but still waits for exit.
        if (state['settled'] or state['finishing'] or not state['finished']
                or not (state['received'] or state['abandoned'])):
            return
        state['finishing'] = True
        worker = state['worker']
        try:
            if not self._closed and not state['abandoned'] and self._worker is worker:
                if self.bulk._generation != self._generation:
                    self.summary.setText('队列已恢复或换代，请关闭后重新打开；旧问题位置不再使用。')
                elif state['error']:
                    self.summary.setText('操作未完成，原内容保留：' + display_name(state['error']))
                else:
                    state['callback'](state['result'])
        finally:
            state['settled'] = True
            self._release_slot(worker)
            if self._worker is worker:
                self._worker = None
                if not self._closed:
                    self.files.setEnabled(True)
            if self._job_state is state:
                self._job_state = None
            disconnect_all(worker.done)
            self._release_worker_once(state)

    def load_page(self):
        after = self._after
        def page(stop):
            names = self._file_names
            if names is None:
                names = []
                for batch_id in self._batch_ids:
                    if stop():
                        raise InterruptedError('已取消读取文件列表')
                    batch = self.bulk.get_batch(batch_id)
                    names.append((batch_id, batch['name'] if batch else '已移除的文件批次'))
            return self.store.summary(self.batch_id), self.store.page_problems(self.batch_id, after_id=after), names
        self._job(page, self._page_ready)

    def _select_batch(self, index):
        batch_id = self.files.itemData(index)
        if not batch_id or batch_id == self.batch_id:
            return
        self.batch_id = batch_id
        self._after, self._history, self._next = 0, [], None
        self.original.clear()
        self._original_raw = ''
        self.editor.clear()
        self.load_page()

    def _page_ready(self, result):
        summary, page, names = result
        if self._file_names is None:
            self._file_names = names
            self.files.blockSignals(True)
            for batch_id, name in names:
                safe_name = display_name(name)
                self.files.addItem(safe_name, batch_id)
                index = self.files.count() - 1
                self.files.setItemData(index, safe_name, Qt.ToolTipRole)
                self.files.setItemData(index, safe_name, Qt.AccessibleTextRole)
            self.files.blockSignals(False)
        if summary is None:
            self.summary.setText('旧批次没有记录来源问题详情，可重新检查原文件；不会伪造旧行号。')
            return
        detail = {'complete': '已整理完成', 'importing': '整理中', 'interrupted': '整理中断，可恢复',
                  'budget_full': '详情容量已满，剩余部分未接收', 'canceled_partial': '已取消，保留已提交部分',
                  'legacy_modified': '部分记录由旧版整理，问题详情只覆盖此前已保存部分，不能推断其余无问题',
                  'source_changed_or_failed': '来源改变或读取失败，本批未开始'}.get(summary['detail_state'], '尚未完成')
        self.summary.setText(f'已保存接收 {summary["accepted"]} · 已有 {summary["duplicates"]} · '
                             f'拒绝 {summary["rejected"]} · 无链接记录 {summary["invalid_records"]} · '
                             f'警告记录 {summary["warnings"]}；来源记录已提交到 {summary["committed_record_seq"]}。'
                             f'{detail}。接收不等于开始下载。')
        self.table.setRowCount(len(page['rows']))
        for number, record in enumerate(page['rows']):
            values = [record['record_seq'], f'{record["physical_start"]}–{record["physical_end"]}',
                      {'rejected': '拒绝', 'invalid': '无链接', 'duplicate': '已有', 'warning': '已恢复/需核对'}.get(record['disposition'], record['disposition']),
                      record['reason']]
            for column, value in enumerate(values):
                text = display_name(value)
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                item.setData(Qt.AccessibleTextRole, text)
                if column == 0:
                    item.setData(Qt.UserRole, record)
                self.table.setItem(number, column, item)
        self._next = page['next_id']
        self.previous.setEnabled(bool(self._history))
        self.next.setEnabled(self._next is not None)

    def _selected(self):
        return [self.table.item(row, 0).data(Qt.UserRole) for row in
                sorted({i.row() for i in self.table.selectedIndexes()})]

    def _next_page(self):
        if self._next is not None and self._worker is None:
            self._history.append(self._after)
            self._after = self._next
            self.load_page()

    def _previous_page(self):
        if self._history and self._worker is None:
            self._after = self._history.pop()
            self.load_page()

    def _read(self):
        selected = self._selected()
        if not selected:
            self.summary.setText('请选择一个问题记录。')
            return
        record = selected[0]
        batch_id = self.batch_id
        self._job(lambda stop: self.store.read_problem(record['id'], batch_id=batch_id, cancel=stop), self._fragment_ready)

    def _fragment_ready(self, record):
        if not any(r['id'] == record['id'] for r in self._selected()):
            return
        display, clipped = text_sample(record['fragment'], 8192)
        self._original_raw = display
        normalized = display.replace('\r\n', '\n').replace('\r', '\n')
        safe_display = '\n'.join(display_name(line) for line in normalized.split('\n'))
        self.original.setPlainText(safe_display)
        self.editor.setPlainText(record['token'] if record['disposition'] in ('rejected', 'duplicate')
                                 and not record['truncated'] else '')
        self.summary.setText(('原片段字节范围与hash已验证。' if record['source_state'] == 'verified'
                              else '来源不可用或已改变，仅显示已保存样本：' + display_name(record['limitation']))
                             + (' 显示片段限8KiB，已截断；请勿直接提交截断链接。' if clipped else '')
                             + (' 问题样本有截断，请手动填写完整的修正链接。' if record['truncated'] else '')
                             + (' 原文含不可见或方向控制字符，预览已标记；复制与修正框保留原字符。'
                                if safe_display != normalized else '')
                             + ' 选择的记录范围包含同一行已接收的内容，修正提交会排除原批次已有内容。')

    def _export(self):
        path, _ = QFileDialog.getSaveFileName(self, '导出选中问题（未选中则全部）', '', '问题片段 (*.jsonl)')
        if path:
            self.export_to(path)

    def export_to(self, path):
        ids = [r['id'] for r in self._selected()]
        return self._job(lambda stop: self.store.export_problems(self.batch_id, path, ids=ids, cancel=stop),
                         lambda result: self.summary.setText(f'已导出 {result["exported"]} 个问题片段。'))

    def _submit(self):
        ids = tuple(r['id'] for r in self._selected())
        text = self.editor.toPlainText()
        if not ids or not text.strip():
            self.summary.setText('选择需要修正的问题，并在编辑框填写修正内容。')
            return
        if len(text.encode('utf-8')) > 1_048_576:
            self.summary.setText('本次修正超过1MiB，请拆分。')
            return
        key = (ids, text)
        if key != self._operation_key:
            self._operation_key, self._operation_id = key, uuid.uuid4().hex
        operation_id = self._operation_id
        def submit(stop):
            batch = submit_corrections(self.bulk, self.batch_id, ids, text, operation_id, cancel=stop)
            return self.store.summary(batch['id'])
        self._job(submit, self._correction_ready)

    def _correction_ready(self, receipt):
        self.summary.setText(f'修正批次已保存接收 {receipt["accepted"]} · 已有 {receipt["duplicates"]}；'
                             '请在批量管理选择该批次，明确开始后才下载。')
        self.correction_received.emit(receipt)

    def cancel_current(self):
        if self._worker is not None:
            self._worker.cancel()
            self.summary.setText('正在取消；已提交部分会保留且不会开始，未提交内容不接收。')

    def shutdown(self):
        self._closed = True
        state = self._job_state
        if state is not None:
            worker = state['worker']
            state['abandoned'] = True
            self._worker = self._job_state = None
            worker.cancel()
            disconnect_all(worker.done)
            self._release_worker_once(state)
            self._finish_job(state)

    def done(self, result):
        self.shutdown()
        super().done(result)

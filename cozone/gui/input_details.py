"""Bounded views of the shared input analysis and the actual admission receipt.

This widget only displays supplied values. It never classifies URLs, reads settings/cookies,
probes a path, or creates a download task.
"""
from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QFrame, QHBoxLayout, QHeaderView, QLabel, QLayout, QLineEdit,
                               QPlainTextEdit, QPushButton, QScrollArea, QTableView, QToolButton,
                               QVBoxLayout, QWidget)

from .bt_files_dialog import display_name
from . import theme

DECISIONS = {
    "ready": "可加入", "needs_resolution": "目标未解析", "needs_judgement": "等待本地判定",
    "needs_options": "需要补充选项", "refused": "暂不能加入", "duplicate_input": "本次重复",
    "duplicate_editor": "框内已有", "queued_same": "已在队列", "queued_other_page": "同账号其他页排队",
    "added": "已加入队列", "requeued": "已重新排队", "already_queued": "已在队列",
    "busy_other_page": "同账号其他页排队", "unresolved": "目标尚未确定", "cancelled": "本次已取消",
}
MAX_ROWS = 200


class InputRows(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = ()
        self.receipt = False

    def set_rows(self, rows, *, receipt=False):
        self.beginResetModel()
        self.rows = tuple(rows)[:MAX_ROWS]
        self.receipt = receipt
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else 3

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return ("链接", "结果", "说明")[section] if 0 <= section < 3 else None
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        item = self.rows[index.row()]
        url = item.url if self.receipt else item.candidate.raw_url
        decision = item.status if self.receipt else item.decision
        reason = "；".join(x for x in (item.reason, item.wait_reason) if x)
        cells = tuple(display_name(value) for value in (url, DECISIONS.get(decision, "尚待处理"), reason))
        if role in (Qt.DisplayRole, Qt.ToolTipRole, Qt.AccessibleTextRole):
            return cells[index.column()] if role == Qt.DisplayRole else "；".join(x for x in cells if x)
        return None


class InputDetailsPanel(QFrame):
    edit_requested = Signal(str)
    remove_requested = Signal(str)
    resolve_requested = Signal(object)
    copy_requested = Signal(str)
    cancel_requested = Signal()
    undo_requested = Signal()
    cancel_tasks_requested = Signal()
    open_result_requested = Signal()
    path_edit_requested = Signal()
    path_open_requested = Signal()
    path_check_requested = Signal()
    help_dismissed = Signal()
    help_toggled = Signal(bool)
    mode_changed = Signal(str)
    file_details_requested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("inputExperience")
        self.analysis = self.receipt = None
        self._mode = "analysis"
        self._analysis_summary = self._receipt_summary = ""
        self._pending_summary = None
        self._wait_text = ""
        self._auto_key = None
        outer = QVBoxLayout(self)
        outer.setSizeConstraint(QLayout.SetMinAndMaxSize)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)
        path = QHBoxLayout()
        path.setSpacing(8)
        path.addWidget(QLabel("保存到"))
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        self.path.setAccessibleName("本次保存根目录，可选中复制")
        self.path.setMinimumWidth(0)
        path.addWidget(self.path, 1)
        self.path_open = QPushButton("打开位置")
        self.path_edit = QPushButton("修改位置")
        self.path_check = QPushButton("检查本机")
        for button, signal in ((self.path_open, self.path_open_requested), (self.path_edit, self.path_edit_requested),
                               (self.path_check, self.path_check_requested)):
            button.clicked.connect(lambda _on=False, target=signal: target.emit())
            theme.set_tier(button, "quiet")
            path.addWidget(button)
        outer.addLayout(path)
        self.path_note = QLabel("按平台／作者整理；目录和写入权限尚未检查")
        self.path_note.setTextFormat(Qt.PlainText)
        self.path_note.setObjectName("caption")
        self.path_note.setWordWrap(True)
        outer.addWidget(self.path_note)
        head = QHBoxLayout()
        self.toggle = QToolButton()
        self.toggle.setText("识别详情")
        self.toggle.setCheckable(True)
        self.toggle.setAccessibleName("展开或收起输入识别和接收详情")
        self.toggle.toggled.connect(self._show_details)
        theme.set_tier(self.toggle, "quiet")
        head.addWidget(self.toggle)
        self.summary = QLabel("")
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        self.summary.setAccessibleName("本次输入与接收结果")
        head.addWidget(self.summary, 1)
        self.cancel_pending = QPushButton("取消解析")
        self.cancel_pending.clicked.connect(lambda: self.cancel_requested.emit())
        theme.set_tier(self.cancel_pending, "quiet")
        self.cancel_pending.hide()
        head.addWidget(self.cancel_pending)
        self.help_button = QToolButton()
        self.help_button.setText("使用提示")
        self.help_button.setCheckable(True)
        self.help_button.toggled.connect(self.set_help_visible)
        self.help_button.clicked.connect(self.help_toggled)
        theme.set_tier(self.help_button, "quiet")
        head.addWidget(self.help_button)
        outer.addLayout(head)
        self.more_body = QWidget()
        more = QVBoxLayout(self.more_body)
        more.setContentsMargins(0, 0, 0, 0)
        more.setSpacing(8)
        self.coach = QWidget()
        coach_row = QHBoxLayout(self.coach)
        coach_row.setContentsMargins(8, 8, 8, 8)
        text = QLabel("① 粘贴公开内容链接　② 核对保存位置和本次选项　③ 点击开始下载\n"
                      "需要时再登录；加入队列后可查看等待原因或打开真实保存结果。")
        text.setWordWrap(True)
        coach_row.addWidget(text, 1)
        dismiss = QPushButton("知道了")
        dismiss.clicked.connect(lambda: self.help_dismissed.emit())
        theme.set_tier(dismiss, "quiet")
        coach_row.addWidget(dismiss)
        self.coach.hide()
        more.addWidget(self.coach)
        self.details = QWidget()
        details = QVBoxLayout(self.details)
        details.setContentsMargins(0, 0, 0, 0)
        details.setSpacing(8)
        switches = QHBoxLayout()
        self.analysis_button = QPushButton("识别结果")
        self.receipt_button = QPushButton("接收结果")
        self.analysis_button.clicked.connect(lambda: self.show_mode("analysis"))
        self.receipt_button.clicked.connect(lambda: self.show_mode("receipt"))
        for button in (self.analysis_button, self.receipt_button):
            theme.set_tier(button, "quiet")
        switches.addWidget(self.analysis_button)
        switches.addWidget(self.receipt_button)
        switches.addStretch(1)
        details.addLayout(switches)
        self.source_details = QPlainTextEdit()
        self.source_details.setReadOnly(True)
        self.source_details.setAccessibleName("本次文件接收情况与警告，内容可复制")
        self.source_details.setMaximumBlockCount(110)
        self.source_details.setMinimumHeight(58)
        self.source_details.setMaximumHeight(100)
        self.source_details.hide()
        details.addWidget(self.source_details)
        self.rows = InputRows(self)
        self.table = QTableView()
        self.table.setAccessibleName("链接、接收结果和完整原因；可用方向键选择")
        self.table.setModel(self.rows)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setMinimumHeight(84)
        self.table.setMaximumHeight(156)
        self.table.selectionModel().selectionChanged.connect(self._selection_changed)
        details.addWidget(self.table)
        actions = QHBoxLayout()
        self.edit = QPushButton("编辑此项")
        self.remove = QPushButton("移除此项")
        self.copy = QPushButton("复制链接")
        self.resolve = QPushButton("解析此链接")
        for button, action in ((self.edit, "edit"), (self.remove, "remove"), (self.copy, "copy"),
                               (self.resolve, "resolve")):
            button.clicked.connect(lambda _on=False, name=action: self._action(name))
            theme.set_tier(button, "quiet")
            actions.addWidget(button)
        actions.addStretch(1)
        details.addLayout(actions)
        self.details.hide()
        more.addWidget(self.details)
        receipt_actions = QHBoxLayout()
        self.undo = QPushButton("撤销尚未开始的新增项")
        self.undo.clicked.connect(lambda: self.undo_requested.emit())
        self.cancel_tasks = QPushButton("取消本次任务（保留文件）")
        self.cancel_tasks.clicked.connect(lambda: self.cancel_tasks_requested.emit())
        self.open_result = QPushButton("打开保存结果")
        self.open_result.clicked.connect(lambda: self.open_result_requested.emit())
        for button in (self.undo, self.cancel_tasks, self.open_result):
            button.setEnabled(False)
            theme.set_tier(button, "quiet")
            receipt_actions.addWidget(button)
        self.file_details = QPushButton("查看文件接收详情")
        self.file_details.clicked.connect(lambda: self.file_details_requested.emit(
            self.receipt.batch_ids if self.receipt is not None else ()))
        theme.set_tier(self.file_details, "quiet")
        self.file_details.hide()
        receipt_actions.addWidget(self.file_details)
        receipt_actions.addStretch(1)
        self.receipt_actions = QWidget()
        self.receipt_actions.setLayout(receipt_actions)
        self.receipt_actions.hide()
        more.addWidget(self.receipt_actions)
        self.waits = QLabel("")
        self.waits.setTextFormat(Qt.PlainText)
        self.waits.setWordWrap(True)
        self.waits.hide()
        more.addWidget(self.waits)
        self.more_scroll = QScrollArea()
        self.more_scroll.setFrameShape(QFrame.NoFrame)
        self.more_scroll.setWidgetResizable(True)
        self.more_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.more_scroll.setWidget(self.more_body)
        self.more_scroll.setMaximumHeight(190)
        self.more_scroll.hide()
        outer.addWidget(self.more_scroll)

    def set_analysis(self, analysis):
        self.analysis = analysis
        count = analysis.counts
        if analysis.bulk:
            known = analysis.source_count
            self._analysis_summary = ((f"识别到 {known:,} 个链接；" if known is not None else "批量输入；")
                                      + "开始后在批量管理查看真实接收结果")
        elif analysis.rows:
            self._analysis_summary = f"本地识别 {len(analysis.rows)} 项 · 可加入 {count.get('ready', 0)} 项；详情可查看原因"
        else:
            self._analysis_summary = ""
        key = (analysis.revision, analysis.source_token)
        issues = any(row.decision != "ready" for row in analysis.rows)
        if key != self._auto_key:
            self._auto_key = key
            if analysis.rows or analysis.bulk:
                self.show_mode("analysis")
            if issues:
                self.show_mode("analysis")
                self.toggle.setChecked(True)
        if self._mode == "analysis":
            self.show_mode("analysis")

    def set_receipt(self, receipt):
        self.receipt = receipt
        counts = receipt.counts
        accepted = counts.get("accepted_urls", counts.get("accepted", counts.get("added", 0) + counts.get("requeued", 0)))
        parts = [f"已接收 {accepted:,} 个链接"]
        duplicate = counts.get("duplicate_urls", counts.get("duplicates", counts.get("already_queued", 0)))
        if duplicate:
            parts.append(f"已有／重复 {duplicate:,} 个链接")
        invalid = counts.get("invalid_records", 0)
        if invalid:
            parts.append(f"问题记录 {invalid:,} 条")
        refused = counts.get("rejected_urls", counts.get("rejected", counts.get("refused", 0)))
        if refused:
            parts.append(f"暂不能接收 {refused:,} 个链接")
        if counts.get("warnings"):
            parts.append(f"警告 {counts['warnings']:,} 条")
        if counts.get("undecided"):
            parts.append(f"待判断 {counts['undecided']:,} 个链接")
        pending = sum(counts.get(key, 0) for key in ("unresolved", "needs_options", "busy_other_page"))
        if pending:
            parts.append(f"待处理 {pending:,} 个链接")
        if receipt.state in ("pending", "importing"):
            parts = ["正在整理来源，真实接收数尚未确定"]
        elif receipt.state in ("partial", "cancelled"):
            parts.append("本次部分接收／已停止，未接收内容仍保留")
        elif receipt.state == "failed":
            parts.append("本次未能完成接收，原输入和文件保留")
        self._receipt_summary = " · ".join(parts) + "；加入队列不等于已经保存文件"
        for button in (self.undo, self.cancel_tasks, self.open_result):
            button.setVisible(bool(receipt.task_ids))
        self.file_details.setVisible(bool(receipt.batch_ids))
        self.show_mode("receipt")
        self.toggle.setChecked(True)
        self._refresh_scroll()

    def set_pending(self, busy, text=""):
        self.cancel_pending.setVisible(bool(busy))
        self.cancel_pending.setAccessibleName("取消本次链接解析，保留输入和已有任务")
        self._pending_summary = (text or "正在准备本次输入；可取消，不会提前加入任务") if busy else None
        self._refresh_summary()
        self._refresh_scroll()

    def show_mode(self, mode):
        changed = mode != self._mode
        self._mode = mode
        receipt_mode = mode == "receipt"
        self.receipt_actions.setVisible(bool(receipt_mode and self.receipt is not None
                                            and (self.receipt.task_ids or self.receipt.batch_ids)))
        self.waits.setVisible(receipt_mode and bool(self._wait_text))
        self._refresh_summary()
        value = self.receipt if mode == "receipt" else self.analysis
        rows = (value.items if mode == "receipt" else value.rows) if value is not None else ()
        self.rows.set_rows(rows, receipt=mode == "receipt")
        extra = getattr(value, "details", ()) if mode == "receipt" and value is not None else ()
        self.source_details.setPlainText("\n".join(display_name(value) for value in extra[:100]))
        self.source_details.setVisible(bool(extra))
        if self.rows.rowCount():
            self.table.selectRow(0)
        self._selection_changed()
        self._refresh_scroll()
        if changed:
            self.mode_changed.emit(mode)

    def _refresh_summary(self):
        text = self._receipt_summary if self._mode == "receipt" else self._analysis_summary
        self.summary.setText(self._pending_summary if self._pending_summary is not None else text)

    def _show_details(self, on):
        self.details.setVisible(on)
        self.toggle.setText("收起详情" if on else "识别详情")
        self._refresh_scroll()

    def set_help_visible(self, on):
        self.coach.setVisible(bool(on))
        if self.help_button.isChecked() != bool(on):
            self.help_button.setChecked(bool(on))
        self._refresh_scroll()

    def set_wait_text(self, text):
        self._wait_text = display_name(text)
        self.waits.setText(self._wait_text)
        self.waits.setVisible(self._mode == "receipt" and bool(self._wait_text))
        self._refresh_scroll()

    def _refresh_scroll(self):
        scroll = getattr(self, "more_scroll", None)
        if scroll is None:
            return
        visible = any(not item.isHidden() for item in (self.coach, self.details, self.receipt_actions, self.waits))
        scroll.setVisible(visible)
        limit = 190 if not self.details.isHidden() else 100
        height = min(limit, max(36, self.more_body.sizeHint().height())) if visible else 0
        scroll.setFixedHeight(height)
        has_input = self.analysis is not None and bool(self.analysis.rows or self.analysis.bulk)
        self.setVisible(bool(has_input or self.receipt is not None or self._pending_summary is not None
                             or not self.coach.isHidden()))

    def selected(self):
        index = self.table.currentIndex()
        return self.rows.rows[index.row()] if index.isValid() and 0 <= index.row() < len(self.rows.rows) else None

    def _selection_changed(self, *_):
        item = self.selected()
        allowed = {"copy"} if self._mode == "receipt" and item is not None else set(getattr(item, "action_codes", ()))
        for button, code in ((self.edit, "edit"), (self.remove, "remove"), (self.copy, "copy"), (self.resolve, "resolve")):
            button.setEnabled(item is not None and code in allowed)

    def _action(self, action):
        item = self.selected()
        if item is None:
            return
        if action == "copy":
            self.copy_requested.emit(item.url if self._mode == "receipt" else item.candidate.raw_url)
        elif self._mode == "analysis" and action in item.action_codes:
            key = item.candidate.id
            if action == "edit":
                self.edit_requested.emit(key)
            elif action == "remove":
                self.remove_requested.emit(key)
            elif action == "resolve":
                self.resolve_requested.emit((key,))

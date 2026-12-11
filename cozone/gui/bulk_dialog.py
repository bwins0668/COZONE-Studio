"""A paged, non-modal view of bulk batches. Only the current 100 tasks are ever put in a Qt table.

Imports and queries run outside the GUI thread. The main window owns scheduling: ``batch_action(id, action)``
asks it to pause/resume/cancel a batch, and ``changed`` wakes its dispatcher after a completed import.

v0.16: a 平台 column, and a labelled 「平台」 filter bar (facets.FacetBar) with the selected batch's live counts per
platform and their state (paused, held by the breaker ...).  A chip's menu asks the owner (``platform_action(batch id,
platform, op)``) to pause / resume the platform, to go on with it in this batch or to retry its failed rows.
「取消这批…」 asks first, with the number of links left.  Closing the window only hides it: an import goes on (only
the exit stops it, without canceling it).  Hidden, it does not query; it refreshes at most once a second by itself.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
import uuid
from itertools import islice
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Qt, QTimer, SIGNAL, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QDialog, QFileDialog, QHBoxLayout,
                               QHeaderView, QLabel, QMenu, QMessageBox, QProgressBar, QPushButton, QTableWidget,
                               QTableWidgetItem, QToolButton, QVBoxLayout)

from ..core import platforms as PF
from ..core.bt_policy import BT_REMOVED_MESSAGE
from ..core.settings import app_dir
from . import theme
from .facets import Facet, FacetBar, FacetModel
from .guards import settle_default
from .qthreads import FnWorker, disconnect_all, release

PAGE_SIZE = 100
REFRESH_MS = 2000
AUTO_REFRESH_MS = 1000           # refreshes the window starts by itself: at most one a second
BATCH_ROWS = 4                   # the batch table shows up to this many rows, then scrolls
UI_STATE_FILE = "ui_state.ini"   # bulk/geometry, bulk/platforms (same ini as the main window)
STATE_LABELS = {"pending": "待处理", "claimed": "主队列", "leased": "主队列", "done": "完成",
                "failed": "失败", "canceled": "取消", "held": "已挂起"}
BATCH_LABELS = {"importing": "整理中", "interrupted": "整理中断，可恢复", "ready": "等待下载", "paused": "已暂停",
                "complete": "已结束", "canceled": "已取消", "failed": "整理失败"}
FILTERS = [("全部状态", None), ("待处理", "pending"), ("主队列", "claimed"), ("完成", "done"),
           ("失败", "failed"), ("取消", "canceled"), ("已挂起", "held")]
BATCH_COLUMNS = ["批次", "状态", "链接数", "待处理", "主队列", "完成", "失败", "取消"]
ITEM_COLUMNS = ["平台", "链接", "状态", "原因"]
# a platform's state on its chip: the scheduler's block, then this batch's holds
BLOCK_BADGES = {"paused": ("⏸", "已暂停本平台（主窗口里的任务也不会开始）"),
                "held": ("需验证", "等待验证（处理验证后继续）"),
                "cooldown": ("限流", "平台限流，冷却结束后继续"),
                "rest": ("休息", "按节奏休息中，稍后继续")}
HOLD_BADGES = {"need_login": ("需登录", "连续被要求登录，这批的该平台已暂停"),
               "need_verify": ("需验证", "连续被要求验证，这批的该平台已暂停"),
               "anon_refused": ("受限", "连续匿名访问受限，这批的该平台已暂停"),
               "user": ("已暂停", "这批的该平台已暂停")}
HINT = "关闭窗口后仍继续整理和下载。"
DETAILS = ("每页 100 条。主队列可在主窗口查看和暂停。重复和未知链接另计。"
           "仅导入受支持的网页链接。磁链在资源区复制后交外部客户端。"
           "遇登录失败，更新登录后重试。右键可暂停、继续或重试该平台。")
_log = logging.getLogger(__name__)
NUMBER_COLUMNS = range(2, len(BATCH_COLUMNS))      # the batch table's counts: right-aligned, headers too
# v0.17: a chunked 取消 / 移除 / 重试失败 in progress (the dispatcher's {"op": ...} events), and when it is done
OP_WORDS = {"cancel": "取消", "delete": "移除", "retry": "重试"}
OP_PROGRESS = "正在{word}：{done:,} / {total:,}"
OP_DONE = {"cancel": "已取消 {done:,} 条待处理的链接", "delete": "批次记录已移除",
           "retry": "已重新排队 {done:,} 条失败的链接"}


def _bulk_qss(_theme: str) -> str:
    """The two tables' cells keep clear of the selected row's 3 px accent bar and line up with their headers."""
    tables = ("QTableWidget#bulkBatches", "QTableWidget#bulkItems")
    return (", ".join(f"{t}::item" for t in tables) + " { padding: 0px 6px; }\n"
            + ", ".join(f"{t} QHeaderView::section" for t in tables) + " { padding: 4px 9px; }")


theme.register_qss("bulk", _bulk_qss)


def _import_error(error) -> str:
    text = str(error or "无法完成整理")
    if any(word in text.lower() for word in ("sqlite", "database", "operationalerror", "integrityerror")):
        _log.warning("批量整理写入数据库失败：%s", text)
        return "暂时无法保存整理结果，请检查可用空间后重试。"
    head, separator, detail = text.partition(": ")
    return detail if separator and head.endswith("Error") else text


def _number(value) -> int:
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError):
        return 0


def _state(row: dict, holds: dict | None = None) -> str:
    """A row's 状态: a pending row that waits for the user (taken out of the main list, or its platform held in this
    batch) is 已挂起."""
    if row.get("status") == "pending" and (row.get("hold") or (holds or {}).get(row.get("platform"))):
        return STATE_LABELS["held"]
    return STATE_LABELS.get(row.get("status"), row.get("status") or "")


def _why(row: dict, holds: dict | None = None) -> str:
    if row.get("status") == "pending":
        if row.get("hold") == "user_removed":
            return "已从主列表移除，点「继续这些」重新排队"
        reasons = (holds or {}).get(row.get("platform")) or ()
        reason = next((r for r in reasons if r in HOLD_BADGES), "")
        if reason:
            return HOLD_BADGES[reason][1]
    return row.get("error") or ""


def _rows(counts: dict, status) -> int:
    """Rows of one platform of a batch with ``status`` (None = all; 'held' = held pending rows)."""
    if status:
        return _number(counts.get(status, 0))
    return sum(_number(n) for s, n in counts.items() if s != "held")


def _counts(batch: dict) -> dict:
    raw = batch.get("counts") or {}
    return {k: _number(raw.get(k, raw.get("leased") if k == "claimed" else 0))
            for k in ("pending", "claimed", "done", "failed", "canceled")}


def admission_receipt(data, *, start_requested=False):
    """Receiving completed is distinct from the durable batch's paused/download state."""
    detail = data.get('detail_state')
    state = ('complete' if detail == 'complete' else 'partial' if detail in ('budget_full', 'canceled_partial', 'legacy_modified')
             else 'interrupted' if detail == 'interrupted' else 'failed')
    return dict(data, state=state, batch_state=data['state'], start_requested=bool(start_requested))


class _ImportWorker(FnWorker):
    progress = Signal(object)

    def __init__(self, fn):
        self._last_report = 0.0
        self.halt = threading.Event()        # the exit: stop without canceling (the batch stays resumable)
        super().__init__(lambda stop: fn(stop, self._report))

    def _report(self, batch):
        now = time.monotonic()
        if now - self._last_report < 0.1 and batch.get("status") == "importing":
            return
        self._last_report = now
        self.progress.emit(copy.deepcopy(batch))


class BulkDialog(QDialog):
    """``task_defaults`` is a template dict or a callable read on the GUI thread before each import.

    The store is owned by the caller, not this window. Closing only hides the window (an import goes on);
    ``shutdown`` ends its work: canceled, or with ``halt`` (the exit) stopped so that it stays resumable. MainWindow
    connects ``batch_action`` / ``platform_action`` and applies the store action together with any tasks it already
    handed to Scheduler, then calls ``refresh``.  ``platform_states`` (Scheduler.platform_states, read on the query
    thread) marks the chips of paused / cooling platforms.
    """

    changed = Signal()
    import_finished = Signal(str)
    receipt_ready = Signal(dict)
    import_failed = Signal(str)
    recovery_finished = Signal(dict)
    batch_action = Signal(str, str)
    platform_action = Signal(str, str, str)      # batch id, platform, 'pause' | 'resume' | 'release' | 'retry'
    batch_control_requested = Signal(str, str, str)
    retry_stop_requested = Signal(str)

    def __init__(self, store, parent=None, *, task_defaults=None, platform_states=None):
        super().__init__(parent)
        self.store = store
        self.task_defaults = task_defaults
        self.platform_states = platform_states
        self.control_snapshot = None
        self._control_stop_token = ''
        self._closed = False
        self._shown_once = False
        self._platform_counts: dict = {}
        self._platform_holds: dict = {}
        self._platform_blocks: dict = {}
        self._batch_id = ""
        self._batch_page = 0
        self._item_page = 0
        self._query_worker = None
        self._import_worker = None
        self._receipt_dialog = None
        self._query_again = False
        self._batch_rows: list[dict] = []
        self._items: list[dict] = []
        self.setWindowTitle("批量任务管理")
        self.setModal(False)
        self.setWindowFlag(Qt.WindowMinMaxButtonsHint, True)
        self.resize(1120, 700)
        self._build()
        settle_default(self, None)                # Enter in the window presses nothing (no file dialog)
        self._timer = QTimer(self, interval=REFRESH_MS)
        self._timer.timeout.connect(self._poll)
        self._auto_timer = QTimer(self, singleShot=True)
        self._auto_timer.timeout.connect(self.refresh)
        self._query_at = -AUTO_REFRESH_MS / 1000.0
        # (no slot on ``destroyed``: the owner calls shutdown - MainWindow._stop_bulk at the exit - and a result that
        # arrives after the window was deleted is dropped, see _alive)
        self._restore_ui_state()
        self.refresh()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        bar = QHBoxLayout()
        self.import_btn = QPushButton("导入 TXT / CSV…")
        theme.set_tier(self.import_btn, "primary")
        self.import_btn.setToolTip("TXT/CSV，最多一百万行")
        self.import_btn.clicked.connect(self._choose_file)
        bar.addWidget(self.import_btn)
        self.resume_import_btn = QPushButton("恢复整理")
        self.resume_import_btn.setToolTip("从中断处继续整理")
        self.resume_import_btn.clicked.connect(lambda: self.resume_import())
        bar.addWidget(self.resume_import_btn)
        self.refresh_btn = QPushButton("刷新")
        theme.set_tier(self.refresh_btn, "quiet")
        self.refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(self.refresh_btn)
        self.receipt_btn = QPushButton('接收详情/修正…')
        self.receipt_btn.clicked.connect(self._open_receipt)
        self.receipt_btn.setEnabled(hasattr(self.store, 'receipt_summary'))
        bar.addStretch(1)
        self.pause_btn = QPushButton("暂停这批")
        self.resume_btn = QPushButton("继续这批")
        self.release_btn = QPushButton("继续这些")
        self.retry_btn = QPushButton("重试整批失败")
        self.cancel_btn = QPushButton("取消这批…")
        self.delete_btn = QPushButton("移除记录…")
        tips = {self.pause_btn: "排队项退回待处理，保留续传进度",
                self.resume_btn: "继续本批，包括暂停和移除的链接",
                self.release_btn: "挂起链接重新排队",
                self.retry_btn: "失败链接重新排队",
                self.cancel_btn: "取消剩余下载，保留已下载文件",
                self.delete_btn: "仅移除记录，保留下载和导入文件"}
        for button, action in ((self.pause_btn, "pause"), (self.resume_btn, "resume"),
                               (self.release_btn, "release"), (self.retry_btn, "retry"), (self.cancel_btn, "cancel"),
                               (self.delete_btn, "delete")):
            button.setToolTip(tips[button])
            button.clicked.connect(lambda _checked=False, action=action: self._action(action))
            bar.addWidget(button)
        layout.addLayout(bar)
        hint_row = QHBoxLayout()
        hint = QLabel(HINT)
        hint.setWordWrap(True)
        hint.setForegroundRole(QPalette.PlaceholderText)
        hint_row.addWidget(hint, 1)
        # Group receipt details with the explanatory controls so the task action row
        # remains usable in the supported 1000 px window.
        hint_row.addWidget(self.receipt_btn)
        self.details_btn = QToolButton()
        self.details_btn.setText("说明")
        self.details_btn.setCheckable(True)
        self.details_btn.setAutoRaise(True)
        self.details_btn.setArrowType(Qt.DownArrow)
        self.details_btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        hint_row.addWidget(self.details_btn)
        layout.addLayout(hint_row)
        self.details = QLabel(DETAILS)
        self.details.setWordWrap(True)
        self.details.setForegroundRole(QPalette.PlaceholderText)
        self.details.hide()
        self.details_btn.toggled.connect(self._toggle_details)
        layout.addWidget(self.details)

        self.batch_table = self._table(BATCH_COLUMNS)
        self.batch_table.setObjectName("bulkBatches")
        for c in NUMBER_COLUMNS:
            self.batch_table.horizontalHeaderItem(c).setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.batch_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.batch_table.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.batch_table.itemSelectionChanged.connect(self._batch_selected)
        layout.addWidget(self.batch_table)
        navigation = QHBoxLayout()
        self.batch_prev = QPushButton("上一页批次")
        self.batch_next = QPushButton("下一页批次")
        self.batch_page_label = QLabel()
        self.batch_prev.clicked.connect(lambda: self._move_batch(-1))
        self.batch_next.clicked.connect(lambda: self._move_batch(1))
        navigation.addWidget(self.batch_prev)
        navigation.addWidget(self.batch_page_label)
        navigation.addWidget(self.batch_next)
        navigation.addStretch(1)
        self._batch_nav = [self.batch_prev, self.batch_page_label, self.batch_next]
        layout.addLayout(navigation)
        self.summary = QLabel("选择一个批次查看链接")
        layout.addWidget(self.summary)
        self.status_filter = QComboBox()
        self.status_filter.setAccessibleName("状态")
        for label, status in FILTERS:
            self.status_filter.addItem(label, status)
        self.status_filter.currentIndexChanged.connect(self._filter_changed)
        self.platform_model = FacetModel(self)
        self.platform_bar = FacetBar("平台", self.platform_model, multi=False, all_label="全部平台", max_rows=2)
        self.platform_bar.set_trailing(self.status_filter)
        self.platform_model.selection_changed.connect(self._platform_changed)
        self.platform_bar.context_requested.connect(self._platform_menu)
        layout.addWidget(self.platform_bar)
        scope_row = QHBoxLayout()
        scope_row.addWidget(QLabel('本批所选平台 · 全部分页：'))
        self.scope_pause = QPushButton('暂停后续派发')
        self.scope_continue = QPushButton('仅解除用户暂停')
        self.scope_retry = QPushButton('重试该平台失败项')
        for button, action in ((self.scope_pause, 'hold_user'), (self.scope_continue, 'continue_user'),
                               (self.scope_retry, 'retry')):
            button.clicked.connect(lambda checked=False, a=action: self._scope_control(a))
            scope_row.addWidget(button)
        scope_row.addStretch(1)
        layout.addLayout(scope_row)
        self.item_table = self._table(ITEM_COLUMNS)
        self.item_table.setObjectName("bulkItems")
        header = self.item_table.horizontalHeader()
        header.resizeSection(0, 96)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.resizeSection(2, 96)
        header.resizeSection(3, 300)
        layout.addWidget(self.item_table, 1)
        self.progress_label = QLabel("")
        self.progress_label.setWordWrap(True)
        self.progress_label.hide()
        layout.addWidget(self.progress_label)
        self.control_label = QLabel('')
        self.control_label.setTextFormat(Qt.PlainText)
        self.control_label.setWordWrap(True)
        layout.addWidget(self.control_label)
        self.stop_retry_btn = QPushButton('停止剩余重试并暂停本批')
        self.stop_retry_btn.clicked.connect(lambda: self.retry_stop_requested.emit(self._control_stop_token)
                                           if self._control_stop_token else None)
        self.stop_retry_btn.hide()
        layout.addWidget(self.stop_retry_btn)
        bottom = QHBoxLayout()
        self.item_prev = QPushButton("上一页")
        self.item_next = QPushButton("下一页")
        self.item_page_label = QLabel()
        self.item_prev.clicked.connect(lambda: self._move_items(-1))
        self.item_next.clicked.connect(lambda: self._move_items(1))
        bottom.addWidget(self.item_prev)
        bottom.addWidget(self.item_page_label)
        bottom.addWidget(self.item_next)
        bottom.addStretch(1)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setMaximumWidth(220)
        self.progress_bar.hide()
        bottom.addWidget(self.progress_bar)
        self.cancel_import_btn = QPushButton("取消整理")
        self.cancel_import_btn.setEnabled(False)
        self.cancel_import_btn.setToolTip("取消整理，本批不会开始下载")
        self.cancel_import_btn.clicked.connect(self.cancel_import)
        bottom.addWidget(self.cancel_import_btn)
        close = QPushButton("关闭")
        close.setToolTip("关闭窗口，继续整理和下载")
        close.clicked.connect(self.reject)
        bottom.addWidget(close)
        layout.addLayout(bottom)
        self._enable_actions(None)

    @staticmethod
    def _table(columns):
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        theme.style_table(table)
        return table

    @staticmethod
    def _fill(table, rows):
        table.setRowCount(len(rows))
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                number = isinstance(value, int) and not isinstance(value, bool)
                text = f"{value:,}" if number else str(value)
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if number:                          # (counts: thousands separators, right-aligned)
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                table.setItem(r, c, item)

    def _alive(self) -> bool:
        """False once the window's C++ side is gone (deleted with its owner without shutdown)."""
        try:
            self.objectName()
            return True
        except RuntimeError:
            return False

    def _key(self):
        return (self._batch_page, self._batch_id, self._item_page, self.status_filter.currentData(),
                self._platform())

    def _platform(self) -> str:
        sel = self.platform_model.selection()
        return next(iter(sel)) if sel else ""

    def _poll(self):
        if self.isVisible():
            self.refresh(auto=True)

    def refresh(self, *_, auto: bool = False):
        """Read the batches and the shown page again (on a worker thread).  ``auto`` (the window's own timer, the
        dispatcher's events): not while the window is hidden after it was shown, and at most once a second."""
        if self._closed:
            return
        if auto:
            if self._shown_once and not self.isVisible():
                return
            wait = AUTO_REFRESH_MS / 1000.0 - (time.monotonic() - self._query_at)
            if wait > 0:
                if not self._auto_timer.isActive():
                    self._auto_timer.start(int(wait * 1000) + 1)
                return
        if self._query_worker is not None:
            self._query_again = True
            return
        self._query_at = time.monotonic()
        key = self._key()
        store = self.store
        states_of = self.platform_states

        def query(stop):
            batch_page, batch_id, item_page, status, platform = key
            batch_page_rows = list(store.list_batches(limit=PAGE_SIZE + 1, offset=batch_page * PAGE_SIZE))
            batches, batch_more = batch_page_rows[:PAGE_SIZE], len(batch_page_rows) > PAGE_SIZE
            if stop():
                return None
            batch = next((b for b in batches if str(b.get("id")) == batch_id), None)
            if batch is None and batch_id:
                batch = store.get_batch(batch_id)
            if batch is None:
                batch = batches[0] if batches else None
                item_page = 0
            if batch is None:
                return {"key": key, "batches": batches, "batch_more": batch_more, "batch": None,
                        "items": [], "total": 0, "page": 0}
            batch = dict(batch)
            batch_id = str(batch["id"])
            batch["counts"] = store.counts(batch_id)
            counts = _counts(batch)
            per = store.platform_counts(batch_id) if hasattr(store, "platform_counts") else {}
            holds = store.platform_holds(batch_id).get(batch_id, {}) if hasattr(store, "platform_holds") else {}
            try:
                blocks = {p: b for p, (b, _u) in (states_of() if callable(states_of) else {}).items()}
            except Exception:  # noqa: BLE001 - the chips just show no state then
                blocks = {}
            if platform:
                total = _rows(per.get(platform, {}), status)
            elif status == "held":
                total = sum(_rows(c, "held") for c in per.values())
            else:
                total = counts.get(status, 0) if status else sum(counts.values())
            item_page = min(item_page, max(0, (total - 1) // PAGE_SIZE))
            kw = {"platform": platform} if platform else {}
            items = list(store.page_items(batch_id, status=status, limit=PAGE_SIZE,
                                          offset=item_page * PAGE_SIZE, **kw))[:PAGE_SIZE]
            return {"key": key, "batches": batches, "batch_more": batch_more, "batch": batch,
                    "items": items, "total": total, "page": item_page, "per": per, "holds": holds,
                    "blocks": blocks}

        worker = FnWorker(query)
        self._query_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda result, error, worker=worker: self._query_done(worker, result, error),
            Qt.QueuedConnection,
        )
        worker.start()

    def _query_done(self, worker, result, error):
        if worker is not self._query_worker:
            return
        self._query_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._closed or not self._alive():
            return
        if error:
            _log.warning("读取批量批次失败：%s", error)
            self._set_progress("暂时无法读取批次，请稍后点「刷新」重试。")
        elif result is not None and result["key"] == self._key():
            self._show_snapshot(result)
        else:
            self._query_again = True
        if self._query_again:
            self._query_again = False
            self.refresh()

    def _show_snapshot(self, result):
        self._batch_rows = result["batches"]
        selected = result["batch"]
        self._batch_id = str(selected["id"]) if selected else ""
        self._item_page = result["page"]
        self._items = result["items"]
        self.batch_table.blockSignals(True)
        try:
            rows = []
            for batch in self._batch_rows:
                counts = _counts(batch)
                label = BATCH_LABELS.get(batch.get("status"), "等待下载")
                if batch.get("status") == "paused" and batch.get("hold") == "startup":
                    label = "启动时暂停"                  # (继续队列 resumes it too)
                rows.append([batch.get("name") or "未命名批次", label,
                             _number(batch.get("accepted", batch.get("total"))),
                             *[counts[k] for k in ("pending", "claimed", "done", "failed", "canceled")]])
            self._fill(self.batch_table, rows)
            for row, batch in enumerate(self._batch_rows):
                self.batch_table.item(row, 0).setData(Qt.UserRole, str(batch["id"]))
                if str(batch["id"]) == self._batch_id:
                    self.batch_table.selectRow(row)
        finally:
            self.batch_table.blockSignals(False)
        self._fit_batch_table()
        self._platform_counts = result.get("per") or {}
        self._platform_holds = result.get("holds") or {}
        self._platform_blocks = result.get("blocks") or {}
        if getattr(self, "_check_restored", False) and selected:
            self._check_restored = False
            if not self.platform_model.selection() <= set(self._platform_counts):
                self.platform_model.clear_selection()         # (refreshes again, with every platform)
        self._show_platforms()
        holds = self._platform_holds
        self._fill(self.item_table, [[PF.label(r.get("platform") or ""), r.get("url") or "", _state(r, holds),
                                      _why(r, holds)] for r in self._items])
        self.batch_prev.setEnabled(self._batch_page > 0)
        self.batch_next.setEnabled(result["batch_more"])
        self.batch_page_label.setText(f"批次第 {self._batch_page + 1} 页")
        for w in self._batch_nav:
            w.setVisible(self._batch_page > 0 or bool(result["batch_more"]))
        total = result["total"]
        start = self._item_page * PAGE_SIZE + 1 if total else 0
        end = self._item_page * PAGE_SIZE + len(self._items) if total else 0
        self.item_page_label.setText(f"第 {self._item_page + 1:,} / {max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE):,} 页"
                                     f" · {start:,}–{end:,} / {total:,} 条")
        self.item_prev.setEnabled(self._item_page > 0)
        self.item_next.setEnabled((self._item_page + 1) * PAGE_SIZE < total)
        if selected:
            c = _counts(selected)
            held = sum(_rows(v, "held") for v in self._platform_counts.values())
            self.summary.setText(f"{selected.get('name') or '未命名批次'}：待处理 {c['pending']:,}"
                                 + (f"（挂起 {held:,}）" if held else "") +
                                 f" · 主队列 {c['claimed']:,} · 完成 {c['done']:,} · "
                                 f"失败 {c['failed']:,} · 取消 {c['canceled']:,}")
            reasons = selected.get("invalid_reasons") or {}
            if reasons:
                detail = "、".join(f"{int(n):,} 个{k}" for k, n in reasons.items())
                self.summary.setText(self.summary.text() + "；其中 " + detail)
        else:
            self.summary.setText("还没有批次，点「导入 TXT / CSV…」或从主窗口粘贴大量链接。")
        self._enable_actions(selected)

    def _enable_actions(self, batch):
        status = batch.get("status") if batch else ""
        held = sum(_rows(v, "held") for v in self._platform_counts.values()) if batch else 0
        self.pause_btn.setEnabled(status == "ready")
        self.resume_btn.setEnabled(status == "paused" or (status == "ready" and bool(self._platform_holds)))
        self.release_btn.setEnabled(status in ("ready", "paused") and held > 0)
        self.resume_import_btn.setEnabled(status == "interrupted" and self._import_worker is None)
        self.cancel_btn.setEnabled(status in ("ready", "paused", "interrupted"))
        self.retry_btn.setEnabled(bool(batch) and _counts(batch)["failed"] > 0)
        can_delete = status in ("complete", "failed", "canceled") and _counts(batch or {})["claimed"] == 0
        self.delete_btn.setEnabled(can_delete)

    def _batch_selected(self):
        row = self.batch_table.currentRow()
        item = self.batch_table.item(row, 0) if row >= 0 else None
        if item is not None:
            self.select_batch(str(item.data(Qt.UserRole)))

    def select_batch(self, batch_id):
        batch_id = str(batch_id or "")
        if batch_id != self._batch_id:
            self.platform_model.blockSignals(True)          # (another batch: its own platforms)
            self.platform_model.clear_selection()
            self.platform_model.blockSignals(False)
        self._batch_id = batch_id
        self._item_page = 0
        self.refresh()
        self.show_controls()

    def _scope_control(self, action):
        batch, platform = self._batch_id, self._platform()
        if batch and platform:
            self.batch_control_requested.emit(batch, action, platform)

    def show_controls(self) -> None:
        """Process-local cards only; changing pages never changes a submitted scope."""
        if self._closed:
            return
        enabled = bool(self._batch_id and self._platform() and callable(self.control_snapshot))
        for button in (self.scope_pause, self.scope_continue, self.scope_retry):
            button.setEnabled(enabled)
        observations = self.control_snapshot() if callable(self.control_snapshot) else ()
        current = [o for o in observations if o.intent.batch_id == self._batch_id]
        other = sum(not o.finished and o.intent.batch_id != self._batch_id for o in observations)
        self._control_stop_token = ''
        if current:
            value = current[-1]
            platform = PF.label(value.intent.platform) if value.intent.platform else '整批'
            phase = {'queued': '请求已提交', 'running': '处理中', 'completed': '已结束', 'stopped': '剩余已停止'}
            # File names remain data; render a safe projection, never mutate stored identity.
            from .bt_files_dialog import display_name
            name = display_name(value.batch_name or '本批')
            progress = (f'{value.done:,}/{value.total:,} 条链接' if value.phase != 'queued' else '正在确认范围')
            if value.intent.action != 'retry':
                progress = '平台派发规则'
            text = f'{name} · {platform} · {phase[value.phase]}：{progress}；{value.reason}'
            if not value.finished and value.intent.action == 'retry':
                self._control_stop_token = value.intent.operation_id
        else:
            text = ''
        if other:
            text += f'\n另有 {other} 个其他批次后台操作，切换到对应批次查看。'
        self.control_label.setText(text.strip())
        self.control_label.setVisible(bool(text.strip()))
        self.stop_retry_btn.setVisible(bool(self._control_stop_token))

    def _move_batch(self, delta):
        self._batch_page = max(0, self._batch_page + delta)
        self._batch_id = ""
        self._item_page = 0
        self.refresh()
        self.show_controls()

    def _move_items(self, delta):
        self._item_page = max(0, self._item_page + delta)
        self.refresh()

    def _filter_changed(self, *_):
        self._item_page = 0
        self._show_platforms()
        self.refresh()

    def _platform_changed(self, _keys=None):
        self._item_page = 0
        self.refresh()
        self.show_controls()

    def _toggle_details(self, on: bool) -> None:
        self.details.setVisible(on)
        self.details_btn.setArrowType(Qt.UpArrow if on else Qt.DownArrow)

    def _fit_batch_table(self) -> None:
        """The batch table is as tall as its rows (up to BATCH_ROWS), so the links get the room."""
        t = self.batch_table
        rows = max(1, min(BATCH_ROWS, t.rowCount()))
        height = t.horizontalHeader().height() + rows * t.verticalHeader().defaultSectionSize() + 2 * t.frameWidth()
        t.setFixedHeight(height)

    def _show_platforms(self) -> None:
        """The 「平台」 chips of the selected batch: each platform's rows for the 状态 filter, and its state."""
        status = self.status_filter.currentData()
        facets = []
        for p in PF.ordered(self._platform_counts):
            counts = self._platform_counts[p]
            badge, tips = "", []
            block = self._platform_blocks.get(p, "")
            if block in BLOCK_BADGES:
                badge, tip = BLOCK_BADGES[block]
                tips.append(tip)
            for reason in self._platform_holds.get(p, ()):
                if reason in HOLD_BADGES:
                    badge = badge or HOLD_BADGES[reason][0]
                    tips.append(HOLD_BADGES[reason][1])
            if counts.get("failed"):
                tips.append(f"失败 {counts['failed']:,} 条（右键可只重试该平台）")
            facets.append(Facet(p, PF.label(p), _rows(counts, status), platform=p, badge=badge,
                                tooltip="；".join(tips)))
        total = None if status else sum(_rows(c, None) for c in self._platform_counts.values())
        self.platform_model.set_facets(facets, total)

    def _platform_menu(self, platform: str, pos) -> None:
        """A platform chip's menu: pause / resume the platform, go on with it in this batch, retry its failures."""
        if not platform or not self._batch_id:
            return
        label = PF.label(platform)
        counts = self._platform_counts.get(platform, {})
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        if self._platform_blocks.get(platform) == "paused":
            act = menu.addAction(f"继续 {label}")
            act.triggered.connect(lambda: self._emit_platform(platform, "resume"))
        else:
            act = menu.addAction(f"暂停 {label}")
            act.setToolTip("同时暂停该平台现有及新任务")
            act.triggered.connect(lambda: self._emit_platform(platform, "pause"))
        held = _rows(counts, "held")
        if self._platform_holds.get(platform) or held:
            act = menu.addAction(f"继续这批的 {label}（{held:,} 条）")
            act.triggered.connect(lambda: self._emit_platform(platform, "release"))
        act = menu.addAction(f"重试 {label} 的失败（{_number(counts.get('failed')):,} 条）")
        act.setEnabled(bool(counts.get("failed")))
        act.triggered.connect(lambda: self._emit_platform(platform, "retry"))
        menu.exec(pos)
        menu.deleteLater()

    def _emit_platform(self, platform: str, op: str) -> None:
        if self._batch_id:
            self.platform_action.emit(self._batch_id, platform, op)
            self.refresh()

    def _set_progress(self, text: str) -> None:
        self.progress_label.setText(text)
        self.progress_label.setVisible(bool(text))

    def show_operation(self, info: dict) -> str:
        """v0.17: the progress of a chunked 取消 / 移除 / 重试失败 (``{"batch_id", "op", "done", "total",
        "finished"}``) in the progress line - not while an import shows its own.  Returns the text shown ('' none)."""
        if self._closed or self._import_worker is not None or not isinstance(info, dict):
            return ""
        if info.get('batch_id') and info['batch_id'] != self._batch_id:
            return ''
        op = str(info.get("op") or "")
        if op not in OP_WORDS:
            return ""
        done, total = _number(info.get("done")), _number(info.get("total"))
        if info.get("finished"):
            text = OP_DONE[op].format(done=done)
        else:
            text = OP_PROGRESS.format(word=OP_WORDS[op], done=done, total=max(total, done))
        if info.get("remaining_only"):
            text = (text.replace(f"{done:,} 条", f"剩余的 {done:,} 条") if info.get("finished")
                    else "继续处理剩余任务：" + text)
        self._set_progress(text)
        return text

    def _action(self, action):
        if self._batch_id:
            if action == 'retry' and callable(self.control_snapshot):
                self.batch_control_requested.emit(self._batch_id, 'retry', '')
                return
            if action == "delete" and QMessageBox.question(
                    self, "移除批次记录", "移除这个批次的记录吗？已下载文件和原 TXT / CSV 文件不受影响。",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            if action == "cancel":
                batch = next((b for b in self._batch_rows if str(b.get("id")) == self._batch_id), {})
                c = _counts(batch)
                left = c["pending"] + c["claimed"]
                if QMessageBox.question(self, "取消批次", f"取消这批剩下的 {left:,} 条链接吗？已下载的文件会保留。",
                                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                    return
            self.batch_action.emit(self._batch_id, action)

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入批量链接", "", "链接文件 (*.txt *.csv);;所有文件 (*)")
        if path:
            self.import_file(path)

    def import_text(self, text: str, label: str = "粘贴链接", *, start_when_ready=False, intent_id=None) -> bool:
        return self._start_import("import_text", text, label, start_when_ready=start_when_ready, intent_id=intent_id)

    def import_resource_text(self, text: str, template: dict, *, intent_id: str) -> bool:
        """Reject the retired resource-to-BT admission bridge before any import starts."""
        self._set_progress(BT_REMOVED_MESSAGE)
        return False

    def import_file(self, path, *, start_when_ready=False, intent_id=None) -> bool:
        if hasattr(self.store, 'receipt_summary') and not start_when_ready:
            return self.import_files((path,), intent_id=intent_id)
        return self._start_import("import_file", str(path), Path(path).name,
                                  start_when_ready=start_when_ready, intent_id=intent_id)

    def import_files(self, paths, *, intent_id=None) -> bool:
        paths = tuple(str(path) for path in islice(iter(paths), 101))
        if not paths or len(paths) > 100:
            self._set_progress('每次请选择1–100个TXT/CSV文件，超过上限时本次未接收。')
            return False
        return self._start_import('import_files', paths, f'{len(paths)}个文件', intent_id=intent_id or uuid.uuid4().hex)

    def open_receipt(self, batch_id):
        self._batch_id = str(batch_id)
        return self._open_receipt()

    def open_receipts(self, batch_ids):
        ids = tuple(str(value) for value in islice(iter(batch_ids), 101))
        if not ids or len(ids) > 100:
            self._set_progress('本次文件详情最多显示100个文件，请重新选择。')
            return None
        return self._open_receipt(ids)

    def _open_receipt(self, batch_ids=None):
        # clicked(bool) is not a batch-id scope.
        if isinstance(batch_ids, bool):
            batch_ids = None
        if batch_ids:
            self._batch_id = batch_ids[0]
        if not self._batch_id:
            self._set_progress('请选择已接收的批次。')
            return None
        from .receipt_details import ReceiptDetailsDialog

        if self._receipt_dialog is not None:
            self._receipt_dialog.shutdown()
            self._receipt_dialog.close()
        dialog = ReceiptDetailsDialog(self.store, self._batch_id, self, batch_ids=batch_ids)
        dialog.correction_received.connect(self._correction_received)
        self._receipt_dialog = dialog
        dialog.show()
        return dialog

    def _correction_received(self, receipt):
        self.receipt_ready.emit(admission_receipt(receipt))
        self._batch_id = receipt['receipt_id']
        self.refresh()

    def resume_import(self, batch_id=None) -> bool:
        batch_id = str(batch_id or self._batch_id or "")
        if not batch_id:
            return False
        return self._start_import("resume_import", batch_id, "中断的批次")

    def reimport_sources(self) -> bool:
        if self._import_worker is not None:
            self._set_progress("正在整理另一批链接，请等待完成或先取消整理。")
            return False
        sources = self.store.recoverable_sources()
        if not sources:
            self._set_progress("没有可恢复的批次源清单。")
            return False
        box = QMessageBox(self)
        box.setWindowTitle("重新导入批次")
        box.setText(f"找到 {len(sources)} 批源清单。重新整理链接，已下载的文件保留。")
        box.setInformativeText("外部文件已变化。可跳过或按当前内容处理，源文件保留。")
        box.setDetailedText("\n".join(f"{s['name']} · {'粘贴' if s['kind'] == 'text' else s['kind'].upper()} · "
                                        f"{s['source_path']}" for s in sources))
        unchanged = box.addButton("跳过已改变的源文件", QMessageBox.AcceptRole)
        changed = box.addButton("使用源文件的当前内容", QMessageBox.ActionRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() not in (unchanged, changed):
            return False
        return self._start_import("reimport_sources", box.clickedButton() is changed, "恢复批次")

    def _start_import(self, method, source, label, *, start_when_ready=False, intent_id=None,
                      template_override=None):
        if self._closed:
            return False
        if self._import_worker is not None:
            self._set_progress("正在整理另一批链接，请等待完成或先取消整理。")
            return False
        store = self.store
        if getattr(store, '_receipt_import_worker', None) is not None:
            self._set_progress('上次来源读取尚未返回，请等待；不会再启动另一个来源读取。')
            return False
        holder: list = []                        # (the worker, so its halt event reaches the store call)
        if method == 'import_files':
            from ..core.receipt_import import receive_files

            try:
                template = (template_override if template_override is not None else
                            self.task_defaults() if callable(self.task_defaults) else self.task_defaults)
                template = copy.deepcopy(template)
            except Exception as exc:
                self._set_progress('无法读取本次设置，来源未接收：' + str(exc))
                return False
            worker = _ImportWorker(lambda stop, report: receive_files(
                store, source, template, intent_id, cancel=stop, progress=report, halt=holder[0].halt))
        elif method == "resume_import":
            def resume(stop, report):
                batch = store.resume_import(source, cancel=stop, progress=report, halt=holder[0].halt)
                batch['_receipt'] = store.receipt_summary(batch['id']) if hasattr(store, 'receipt_summary') else None
                return batch
            worker = _ImportWorker(resume)
        elif method == "reimport_sources":
            worker = _ImportWorker(lambda stop, report: store.reimport_sources(source, cancel=stop, progress=report,
                                                                               halt=holder[0].halt))
        else:
            try:
                template = (template_override if template_override is not None else
                            self.task_defaults() if callable(self.task_defaults) else self.task_defaults)
                template = copy.deepcopy(template)
            except Exception as e:  # noqa: BLE001 - a settings snapshot must not break the window
                _log.warning("读取批量下载设置失败：%s", e)
                self._set_progress("无法读取当前下载设置，请关闭窗口后重试。")
                return False
            def admission(stop, report):
                # Legacy third-party/fake providers keep their old protocol. The
                # real BulkQueue advertises receipts through its public reader.
                receipt_capable = hasattr(store, 'receipt_summary')
                receipt_options = {'receipt': True, 'intent_id': intent_id} if receipt_capable else {}
                batch = getattr(store, method)(source, template=template, name=label, cancel=stop, progress=report,
                                               halt=holder[0].halt, **receipt_options)
                batch['_receipt'] = store.receipt_summary(batch['id']) if receipt_capable else None
                return batch
            worker = _ImportWorker(admission)
        holder.append(worker)
        worker.source_text = source if method == "import_text" else ""
        worker.start_when_ready = bool(start_when_ready)
        worker.intent_id = intent_id
        worker.source_label = label
        self._import_worker = worker
        store._receipt_import_worker = worker
        worker.finished.connect(lambda: self._release_import_slot(worker))
        QObject.connect(
            worker,
            SIGNAL("progress(PyObject)"),
            self,
            lambda batch, worker=worker: self._import_progress(worker, batch),
            Qt.QueuedConnection,
        )
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda result, error, worker=worker: self._import_done(worker, result, error),
            Qt.QueuedConnection,
        )
        self.import_btn.setEnabled(False)
        self.resume_import_btn.setEnabled(False)
        self.cancel_import_btn.setEnabled(True)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self._set_progress(f"正在后台整理「{label}」…（关闭本窗口不影响整理）")
        worker.start()
        return True

    def _release_import_slot(self, worker):
        if getattr(self.store, '_receipt_import_worker', None) is worker:
            self.store._receipt_import_worker = None

    def _import_progress(self, worker, batch):
        if self._closed or worker is not self._import_worker or worker.cancelled or not self._alive():
            return
        # The accepted count is not the number of source lines. Keep an honest busy bar until streaming ends.
        scanned = _number(batch.get("scanned"))
        self._set_progress(f"正在整理：已读取 {scanned:,} 行 · 可用 {_number(batch.get('accepted')):,} · "
                                    f"重复 {_number(batch.get('duplicates')):,} · "
                                    f"无法识别 {_number(batch.get('invalid')):,}"
                                    + (f" · 待判定 {_number(batch.get('undecided')):,}"
                                       if batch.get("undecided") else ""))

    def cancel_import(self):
        if self._import_worker is not None:
            self._import_worker.cancel()
            self.cancel_import_btn.setEnabled(False)
            self._set_progress("正在取消整理，本批不会开始下载…")

    def _import_done(self, worker, batch, error):
        if worker is not self._import_worker:
            return
        self._import_worker = None
        self._release_import_slot(worker)
        disconnect_all(worker.progress, worker.done)
        release(worker)
        if self._closed or not self._alive():
            return
        if (getattr(worker, "source_text", "") and
                (error or not isinstance(batch, dict) or not batch.get("accepted")
                 or batch.get("status") not in ("ready", "complete", "paused"))):
            self.import_failed.emit(worker.source_text)
        self.import_btn.setEnabled(True)
        self.cancel_import_btn.setEnabled(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100 if not error else 0)
        if error:
            self._set_progress("整理失败，本批未开始下载：" + _import_error(error))
            self.receipt_ready.emit(dict(intent_id=worker.intent_id or '', receipt_id='', batch_ids=(),
                                         state='failed', detail_state='source_changed_or_failed',
                                         accepted=0, duplicates=0, rejected=0, invalid_records=0,
                                         warnings=0, undecided=0, start_requested=False,
                                         file_results=[{'source_name': worker.source_label, 'state': 'not_received',
                                                        'reason': _import_error(error)}]))
        elif isinstance(batch, dict) and 'file_results' in batch:
            self.receipt_ready.emit(batch)
            self._batch_id = batch['receipt_id']
            for item in batch['file_results']:
                if item['state'] == 'complete' and item.get('accepted', 0) > 0:
                    self.import_finished.emit(item['receipt_id'])
            failures = [r for r in batch['file_results'] if r['state'] != 'complete']
            self._set_progress(f'已接收 {len(batch["batch_ids"])} 个文件批次、{batch["accepted"]} 条内容，均先暂停，等待确认后下载。'
                               + (' 尚未完整接收：' + '；'.join(r['source_name'] + '：' + r['reason'] for r in failures)
                                  if failures else ' 可查看各文件接收详情。'))
            self.changed.emit()
        elif isinstance(batch, dict) and "reimported" in batch:
            done, skipped = batch["reimported"], batch["skipped"]
            self._set_progress(f"已重新导入 {len(done)} 批、{batch['accepted']:,} 条链接"
                               + (f"；跳过 {len(skipped)} 批：" + "；".join(skipped) if skipped else ""))
            for batch_id in done:
                self.import_finished.emit(batch_id)
            self.recovery_finished.emit(batch)
            self.changed.emit()
        elif isinstance(batch, dict):
            if batch.get('_receipt') is not None:
                self.receipt_ready.emit(admission_receipt(batch['_receipt'], start_requested=worker.start_when_ready))
            status = batch.get("status")
            if status not in ("ready", "complete", "paused"):
                self.progress_bar.setValue(0)
            accepted = _number(batch.get("accepted"))
            detail = (f"可用 {accepted:,} · 重复 {_number(batch.get('duplicates')):,} · "
                      f"无法识别 {_number(batch.get('invalid')):,}")
            if batch.get("undecided"):
                detail += f" · 待判定 {_number(batch.get('undecided')):,}（其他网站在下载前识别）"
            if status in ("ready", "complete", "paused"):
                heading = "整理完成，等待确认后下载：" if status == "paused" else "整理完成："
                self._set_progress(heading + detail + ("；" + str(batch["error"]) if batch.get("error") else ""))
            elif status in ("canceled", "interrupted"):
                self._set_progress("整理已取消或中断，本批未开始下载。" + detail)
            else:
                self._set_progress("整理失败，本批未开始下载：" + _import_error(batch.get("error")))
            self._batch_page = self._item_page = 0
            self._batch_id = str(batch.get("id") or "")
            if status in ("ready", "complete", "paused") and accepted > 0:
                self.import_finished.emit(self._batch_id)
                self.changed.emit()
        self.refresh()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while self._query_worker is not None or self._import_worker is not None or self._auto_timer.isActive():
            if time.monotonic() >= deadline:
                return False
            QApplication.processEvents()
            time.sleep(0.005)
        QApplication.processEvents()
        return True

    def shutdown(self, halt: bool = False):
        """End this window's work.  ``halt`` (the program's exit): an import in progress stops without being canceled
        - its batch stays 'importing' and the next start offers 「恢复整理」; otherwise it is canceled."""
        if not self._closed and self._shown_once:
            self._save_ui_state()
        self._closed = True
        if self._receipt_dialog is not None:
            self._receipt_dialog.shutdown()
        self._query_again = False
        for timer in (getattr(self, "_timer", None), getattr(self, "_auto_timer", None)):
            if timer is not None:
                try:
                    timer.stop()
                except RuntimeError:
                    pass
        for name in ("_query_worker", "_import_worker"):
            worker = getattr(self, name, None)
            setattr(self, name, None)
            if worker is not None:
                if halt and isinstance(worker, _ImportWorker):
                    worker.halt.set()
                    # The GUI never waits for source/OS I/O. release retains the live thread.
                else:
                    worker.cancel()
                signals = [worker.done]
                if isinstance(worker, _ImportWorker):
                    signals.append(worker.progress)
                disconnect_all(*signals)
                release(worker)

    def showEvent(self, event):  # noqa: N802 - Qt override
        if self._closed:
            self.import_btn.setEnabled(True)
            self.cancel_import_btn.setEnabled(False)
            self.progress_bar.hide()
        self._closed = False
        self._shown_once = True
        self._timer.start()
        self.refresh()
        super().showEvent(event)

    def hideEvent(self, event):  # noqa: N802 - Qt override
        # Hidden, the window neither polls nor queries; an import goes on (and tells the main window when done).
        self._timer.stop()
        if not self._closed:
            self._save_ui_state()
        super().hideEvent(event)

    # ------------------------------------------------------------ ui_state.ini (bulk/geometry, bulk/platforms)
    @staticmethod
    def _ui_settings() -> QSettings:
        return QSettings(str(app_dir() / UI_STATE_FILE), QSettings.IniFormat)

    def _restore_ui_state(self) -> None:
        try:
            st = self._ui_settings()
            geometry = st.value("bulk/geometry")
            if geometry is not None:
                self.restoreGeometry(geometry)
            state = st.value("bulk/platforms")
            if state and self.platform_bar.restore_state(str(state)):
                self._check_restored = True       # (dropped at the first view when the batch lacks that platform)
        except Exception:  # noqa: BLE001 - a damaged ini only costs the remembered size
            pass

    def _save_ui_state(self) -> None:
        try:
            st = self._ui_settings()
            st.setValue("bulk/geometry", self.saveGeometry())
            st.setValue("bulk/platforms", self.platform_bar.save_state())
            st.sync()
        except Exception:  # noqa: BLE001
            pass


__all__ = ["BulkDialog", "PAGE_SIZE"]

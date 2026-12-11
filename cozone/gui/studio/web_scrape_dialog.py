"""Generic Webpage Share Link Scraper & Virtualized Multi-Select Batch Enqueue Dialog."""
from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, SIGNAL, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ...core import platforms as PF
from ...core.netdisk_search_models import VALIDITY_VALID
from ...core.web_share_scraper import ScrapedWebShare, WebScrapeResult, scrape_webpage_shares
from ..qthreads import FnWorker, disconnect_all, release
from .theme import apply_windows_titlebar, studio_theme
from .widgets import StudioDialogHeader, apply_studio_chrome


class WebScrapeTableModel(QAbstractTableModel):
    """Virtualized model for WebScrapePickerDialog supporting thousands of scraped shares cleanly."""

    checked_changed = Signal()
    _HEADERS = ("平台", "标题 / 链接", "提取码 / 解压码", "状态")

    def __init__(self, checked: set[str], parent: QWidget | None = None):
        super().__init__(parent)
        self._checked = checked
        self._rows: list[ScrapedWebShare] = []

    def set_rows(self, rows: list[ScrapedWebShare]) -> None:
        self.beginResetModel()
        self._rows = list(rows or ())
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else 4

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < 4:
            return self._HEADERS[section]
        return None

    def flags(self, index: QModelIndex):
        if not index.isValid():
            return Qt.NoItemFlags
        fl = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if index.column() == 0:
            fl |= Qt.ItemIsUserCheckable
        return fl

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        it = self._rows[index.row()]
        col = index.column()
        if role == Qt.CheckStateRole and col == 0:
            return Qt.Checked if it.url in self._checked else Qt.Unchecked
        if role == Qt.UserRole and col == 0:
            return it.url
        if role == Qt.DisplayRole:
            if col == 0:
                return PF.label(it.platform) if PF.is_known(it.platform) else it.platform.upper()
            if col == 1:
                return f"{it.title}\n{it.url}"
            if col == 2:
                codes = []
                if it.access_code:
                    codes.append(f"提取码:{it.access_code}")
                if it.unpack_password:
                    codes.append(f"解压码:{it.unpack_password}")
                return " · ".join(codes) if codes else "—"
            if col == 3:
                return "已失效 / 取消" if not it.alive else (it.probe_summary or ("可用" if it.validity == VALIDITY_VALID else "待确认"))
        if role == Qt.ToolTipRole and col == 1:
            return it.url
        if role == Qt.ForegroundRole and col == 3:
            if not it.alive:
                return studio_theme.color("err")
            if it.validity == VALIDITY_VALID:
                return studio_theme.color("ok")
        return None

    def setData(self, index: QModelIndex, value, role: int = Qt.EditRole) -> bool:  # noqa: N802
        if role != Qt.CheckStateRole or not index.isValid() or index.column() != 0:
            return False
        url = self._rows[index.row()].url
        if not url:
            return False
        if Qt.CheckState(value) == Qt.Checked:
            self._checked.add(url)
        else:
            self._checked.discard(url)
        self.dataChanged.emit(index, index, [Qt.CheckStateRole])
        self.checked_changed.emit()
        return True

    def notify_checks(self) -> None:
        if self._rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._rows) - 1, 0), [Qt.CheckStateRole])
        self.checked_changed.emit()


class _CompatScrapeTableView(QTableView):
    """QTableView preserving .rowCount() / .columnCount() convenience helpers."""

    def rowCount(self) -> int:  # noqa: N802
        m = self.model()
        return m.rowCount() if m is not None else 0

    def columnCount(self) -> int:  # noqa: N802
        m = self.model()
        return m.columnCount() if m is not None else 0


class WebScrapePickerDialog(QDialog):
    """Scrapes netdisk/magnet shares from a webpage, filters dead shares, and batch-enqueues selections."""

    def __init__(
        self,
        url: str,
        *,
        proxy: str | None = None,
        parent: QWidget | None = None,
        scrape_fn=None,
    ):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("网页分享链接批量提取与有效性筛选")
        self.resize(820, 520)
        self._url = url
        self._proxy = proxy
        self._scrape_fn = scrape_fn or scrape_webpage_shares
        self._result: WebScrapeResult | None = None
        self._checked: set[str] = set()
        self._worker: FnWorker | None = None
        self._closed = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(12)

        self._dialog_header = StudioDialogHeader("网页分享链接批量提取", f"正在抓取代查页面资源：{url[:84]}…", self)
        self.head_lbl = self._dialog_header.sub_lbl
        lay.addWidget(self._dialog_header)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.filter_edit = QLineEdit(self)
        self.filter_edit.setAccessibleName("按标题、平台或链接筛选")
        self.filter_edit.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self.filter_edit.textChanged.connect(self._render)
        bar.addWidget(self.filter_edit, 1)

        self.hide_dead_cb = QCheckBox("自动隐藏已失效分享", self)
        self.hide_dead_cb.setChecked(True)
        self.hide_dead_cb.toggled.connect(lambda _on: self._render())
        bar.addWidget(self.hide_dead_cb)

        btn_all = QPushButton("全选有效", self)
        btn_all.setProperty("pill", True)
        btn_all.clicked.connect(self._select_all_alive)
        btn_none = QPushButton("全不选", self)
        btn_none.setProperty("pill", True)
        btn_none.clicked.connect(self._select_none)
        bar.addWidget(btn_all)
        bar.addWidget(btn_none)
        lay.addLayout(bar)

        self.table_model = WebScrapeTableModel(self._checked, self)
        self.table_model.checked_changed.connect(self._update_summary)
        self.table = _CompatScrapeTableView(self)
        self.table.setModel(self.table_model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        lay.addWidget(self.table, 1)

        self.summary_lbl = QLabel("正在解析页面源码与探测网盘有效状态…", self)
        self.summary_lbl.setProperty("role", "muted")
        lay.addWidget(self.summary_lbl)

        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        self.ok_btn = box.button(QDialogButtonBox.Ok)
        self.ok_btn.setProperty("tier", "primary")
        self.ok_btn.setText("批量加入队列")
        self.ok_btn.setEnabled(False)
        box.button(QDialogButtonBox.Cancel).setText("取消")
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        lay.addWidget(box)

        apply_studio_chrome(self, animate=True)
        self._start_load()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        apply_windows_titlebar(self)

    def _start_load(self) -> None:
        url, proxy, fn = self._url, self._proxy, self._scrape_fn

        def _work(_stop):
            return fn(url, proxy=proxy)

        w = FnWorker(_work)
        self._worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_loaded(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_loaded(self, worker: FnWorker, res, exc) -> None:
        if worker is self._worker:
            self._worker = None
        release(worker)
        if self._closed:
            return
        if exc or res is None:
            self.summary_lbl.setText(f"抓取失败：{exc or '未知错误'}")
            return
        self._result = res
        if res.error and not res.items:
            self.head_lbl.setText(res.page_title or self._url)
            self.summary_lbl.setText(res.error)
            return
        title = res.page_title or self._url
        dead = res.dead_filtered_count
        self.head_lbl.setText(f"来源页面：{title}  （共发现 {res.all_count} 条，已标记/排查失效 {dead} 条）")
        self._checked.clear()
        for it in res.items:
            if it.alive:
                self._checked.add(it.url)
        self._render()

    def _visible_items(self) -> list[ScrapedWebShare]:
        if self._result is None:
            return []
        kw = self.filter_edit.text().strip().lower()
        hide_dead = self.hide_dead_cb.isChecked()
        out = []
        for it in self._result.items:
            if hide_dead and not it.alive:
                continue
            if kw and kw not in it.title.lower() and kw not in it.url.lower() and kw not in it.platform.lower():
                continue
            out.append(it)
        return out

    def _render(self) -> None:
        rows = self._visible_items()
        self.table_model.set_rows(rows)
        self._update_summary()

    def _update_summary(self) -> None:
        n_sel = len(self._checked)
        self.summary_lbl.setText(f"已勾选 {n_sel} 条资源准备加入队列")
        self.ok_btn.setEnabled(n_sel > 0)
        self.ok_btn.setText(f"批量加入队列 ({n_sel})" if n_sel else "批量加入队列")

    def _select_all_alive(self) -> None:
        if self._result is None:
            return
        for it in self._visible_items():
            if it.alive:
                self._checked.add(it.url)
        self.table_model.notify_checks()

    def _select_none(self) -> None:
        self._checked.clear()
        self.table_model.notify_checks()

    def selected_shares(self) -> list[ScrapedWebShare]:
        if self._result is None:
            return []
        return [it for it in self._result.items if it.url in self._checked]

    def shutdown(self) -> None:
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            disconnect_all(worker.done)
            release(worker)

    def done(self, result: int) -> None:  # noqa: N802
        self.shutdown()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

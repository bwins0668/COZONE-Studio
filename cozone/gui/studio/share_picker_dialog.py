"""Selective Share Folder File Picker Dialog (login-free preview -> virtualized pick list to download)."""
from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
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

from ...core.netdisk_preview import SharePreview, list_share_files
from ..qthreads import FnWorker, release
from ..task_model import fmt_bytes
from .theme import apply_windows_titlebar, studio_theme
from .widgets import StudioDialogHeader


class ShareFileTableModel(QAbstractTableModel):
    """Virtualized table model backing ShareFilePickerDialog."""

    checked_changed = Signal()
    _HEADERS = ("文件名", "大小")

    def __init__(self, checked: set[str], parent: QWidget | None = None):
        super().__init__(parent)
        self._checked = checked
        self._rows: list = []

    def set_rows(self, rows: list) -> None:
        self.beginResetModel()
        self._rows = list(rows or ())
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else 2

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < 2:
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
        f = self._rows[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            return (f.name or f.fid) if col == 0 else (fmt_bytes(f.size) if f.size else "—")
        if role == Qt.CheckStateRole and col == 0:
            return Qt.Checked if str(f.fid) in self._checked else Qt.Unchecked
        if role == Qt.UserRole and col == 0:
            return str(f.fid)
        if role == Qt.TextAlignmentRole and col == 1:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        return None

    def setData(self, index: QModelIndex, value, role: int = Qt.EditRole) -> bool:  # noqa: N802
        if role != Qt.CheckStateRole or not index.isValid() or index.column() != 0:
            return False
        fid = str(self._rows[index.row()].fid or "")
        if not fid:
            return False
        if Qt.CheckState(value) == Qt.Checked:
            self._checked.add(fid)
        else:
            self._checked.discard(fid)
        self.dataChanged.emit(index, index, [Qt.CheckStateRole])
        self.checked_changed.emit()
        return True

    def notify_checks(self) -> None:
        if self._rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._rows) - 1, 0), [Qt.CheckStateRole])
        self.checked_changed.emit()


class _CompatTableView(QTableView):
    """QTableView preserving .rowCount() / .columnCount() convenience helpers."""

    def rowCount(self) -> int:  # noqa: N802
        m = self.model()
        return m.rowCount() if m is not None else 0

    def columnCount(self) -> int:  # noqa: N802
        m = self.model()
        return m.columnCount() if m is not None else 0


class ShareFilePickerDialog(QDialog):
    """Lists files inside a netdisk share without login so users can pick only what they need."""

    def __init__(
        self,
        url: str,
        pwd: str = "",
        *,
        proxy: str | None = None,
        cookie_spec=None,
        parent: QWidget | None = None,
        preview_fn=None,
    ):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("预览分享目录并选择文件")
        self.resize(700, 480)
        self._url = url
        self._pwd = pwd
        self._proxy = proxy
        self._cookie_spec = cookie_spec
        self._preview_fn = preview_fn or list_share_files
        self._preview: SharePreview | None = None
        self._files: list = []
        self._checked: set[str] = set()
        self._worker: FnWorker | None = None
        self._closed = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(12)

        self._dialog_header = StudioDialogHeader("预览分享目录并选择文件", f"正在免登录解析目录：{url[:72]}…", self)
        self.head_lbl = self._dialog_header.sub_lbl
        lay.addWidget(self._dialog_header)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.filter_edit = QLineEdit(self)
        self.filter_edit.setAccessibleName("筛选文件名")
        self.filter_edit.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self.filter_edit.textChanged.connect(self._render)
        bar.addWidget(self.filter_edit, 1)

        btn_all = QPushButton("全选", self)
        btn_all.setProperty("pill", True)
        btn_all.clicked.connect(self._select_all)
        btn_none = QPushButton("全不选", self)
        btn_none.setProperty("pill", True)
        btn_none.clicked.connect(self._select_none)
        bar.addWidget(btn_all)
        bar.addWidget(btn_none)
        lay.addLayout(bar)

        self.table_model = ShareFileTableModel(self._checked, self)
        self.table_model.checked_changed.connect(self._update_summary)
        self.table = _CompatTableView(self)
        self.table.setModel(self.table_model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        lay.addWidget(self.table, 1)

        self.summary_lbl = QLabel("正在读取文件清单…", self)
        self.summary_lbl.setProperty("role", "muted")
        lay.addWidget(self.summary_lbl)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        self.ok_btn = btns.button(QDialogButtonBox.Ok)
        self.ok_btn.setText("下载选中文件")
        self.ok_btn.setProperty("tier", "primary")
        self.ok_btn.setEnabled(False)
        btns.button(QDialogButtonBox.Cancel).setText("取消")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

        from .widgets import apply_studio_chrome
        apply_studio_chrome(self, animate=True)
        self._start_load()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        apply_windows_titlebar(self)

    def _start_load(self) -> None:
        url, pwd, proxy, cookie_spec, fn = self._url, self._pwd, self._proxy, self._cookie_spec, self._preview_fn

        def _work(stop):
            if cookie_spec is not None and fn is list_share_files:
                return fn(url, pwd, proxy=proxy, cookie_spec=cookie_spec, stop=stop)
            return fn(url, pwd, proxy=proxy, stop=stop)

        w = FnWorker(_work)
        self._worker = w
        w.done.connect(lambda res, err, wk=w: self._on_loaded(wk, res, err), Qt.QueuedConnection)
        w.start()

    def _on_loaded(self, worker: FnWorker, res, err) -> None:
        if worker is self._worker:
            self._worker = None
        release(worker)
        if self._closed:
            return
        if err or res is None:
            self.head_lbl.setText(f"目录读取失败：{err or '未知错误'}")
            self.summary_lbl.setText("可检查提取码或网络后重试，或直接关闭后整包/在工坊接管下载")
            return
        self._preview = res
        self._files = list(res.files)
        self._checked.clear()
        self._checked.update(str(f.fid) for f in self._files)
        self.head_lbl.setText(f"分享标题：{res.title}（共 {len(self._files)} 个文件，总计 {fmt_bytes(res.total_bytes)}）")
        self._render()

    def _render(self) -> None:
        kw = self.filter_edit.text().strip().lower()
        visible = [f for f in self._files if not kw or kw in (f.name or "").lower()]
        self.table_model.set_rows(visible)
        self._update_summary()

    def _select_all(self) -> None:
        self._checked.update(str(f.fid) for f in self._files)
        self.table_model.notify_checks()

    def _select_none(self) -> None:
        self._checked.clear()
        self.table_model.notify_checks()

    def _update_summary(self) -> None:
        sel = [f for f in self._files if str(f.fid) in self._checked]
        total_b = sum(max(0, int(f.size or 0)) for f in sel)
        self.summary_lbl.setText(f"已选 {len(sel)} / {len(self._files)} 个文件 · 预计下载 {fmt_bytes(total_b)}")
        self.ok_btn.setEnabled(len(sel) > 0)

    def selected_fids(self) -> list[str]:
        return [str(f.fid) for f in self._files if str(f.fid) in self._checked]

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closed = True
        if self._worker is not None:
            try:
                self._worker.cancel()
            except Exception:
                pass
            release(self._worker)
            self._worker = None
        super().closeEvent(event)

"""Selective Share Folder File Picker Dialog (login-free preview -> virtualized pick list to download)."""
from __future__ import annotations

from collections import defaultdict
import re

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, SIGNAL, Qt, Signal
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

_MEDIA_FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("video", "视频"),
    ("audio", "音频"),
    ("archive", "压缩包"),
    ("subtitle", "字幕"),
)
_MEDIA_EXTS: dict[str, frozenset[str]] = {
    "video": frozenset({"mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v", "ts", "m2ts", "rmvb", "iso", "vob"}),
    "audio": frozenset({"flac", "ape", "wav", "dsf", "dff", "alac", "aac", "mp3", "ogg", "opus", "m4a", "wma", "wv", "cue", "aiff"}),
    "archive": frozenset({"zip", "7z", "rar", "tar", "gz", "bz2", "xz", "zst", "cab"}),
    "subtitle": frozenset({"srt", "ass", "ssa", "vtt", "sub", "idx", "sup", "lrc"}),
}
_AD_PROMO_EXTS: frozenset[str] = frozenset({"txt", "url", "html", "htm", "lnk", "webloc"})
_AD_PROMO_IMAGE_EXTS: frozenset[str] = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp"})
_AD_PROMO_NAME_RE = re.compile(
    r"(?:公众号|加群|微信|qq群|防走丢|关注|推广|营销|引流|二维码|扫码|教程链接|先看这里|必看说明|"
    r"解压密码看|最新地址|官网|免责声明|更多资源|广告|福利|交流群|网盘群)",
    re.I,
)
_SPLIT_PART_RE = re.compile(r"^(?P<base>.+?)\.part(?P<num>\d+)\.(?P<ext>rar|7z|zip)$", re.I)
_SPLIT_NUM_RE = re.compile(r"^(?P<base>.+?)\.(?P<ext>zip|7z|rar)\.(?P<num>\d{3,})$", re.I)
_SPLIT_Z_RE = re.compile(r"^(?P<base>.+?)\.(?P<ext>zip|z\d{2,})$", re.I)
_SPLIT_R_RE = re.compile(r"^(?P<base>.+?)\.(?P<ext>rar|r\d{2,})$", re.I)
_AD_SMALL_BYTES = 64 * 1024


def _display_file_path(f) -> str:
    name = str(getattr(f, "name", "") or getattr(f, "fid", "") or "")
    rel = str(getattr(f, "rel_dir", "") or "").strip().strip("/\\")
    return f"{rel}/{name}" if rel else name


def _file_ext(name: str) -> str:
    low = str(name or "").strip().lower()
    if "." not in low:
        return ""
    return low.rsplit(".", 1)[-1]


def matches_media_filter(f, media_key: str) -> bool:
    if not media_key or media_key == "all":
        return True
    name = str(getattr(f, "name", "") or "").strip()
    ext = _file_ext(name)
    if media_key == "archive":
        if ext in _MEDIA_EXTS["archive"]:
            return True
        return bool(
            _SPLIT_PART_RE.match(name)
            or _SPLIT_NUM_RE.match(name)
            or re.search(r"\.(?:z\d{2,}|r\d{2,})$", name, re.I)
        )
    return ext in _MEDIA_EXTS.get(media_key, frozenset())


def is_ad_promo_file(f) -> bool:
    """Return True for small ad/promo/lure files (.txt/.url/.html/QR promo images < 64KB)."""
    name = str(getattr(f, "name", "") or "").strip()
    if not name:
        return False
    ext = _file_ext(name)
    size = max(0, int(getattr(f, "size", 0) or 0))
    if ext in _AD_PROMO_EXTS:
        # Tiny (<64KB) or explicitly promo-named link/txt/html files
        if size < _AD_SMALL_BYTES or _AD_PROMO_NAME_RE.search(name):
            return True
    if ext in _AD_PROMO_IMAGE_EXTS and _AD_PROMO_NAME_RE.search(name) and (size == 0 or size < 512 * 1024):
        return True
    return False


def find_incomplete_split_selection(all_files: list, selected_fids: set[str]) -> list[str]:
    """Return human-readable warnings when a split-archive series is only partially checked."""
    groups: dict[tuple[str, str, str], list] = defaultdict(list)
    z_candidates: dict[tuple[str, str], list] = defaultdict(list)
    r_candidates: dict[tuple[str, str], list] = defaultdict(list)

    for f in all_files:
        name = str(getattr(f, "name", "") or "").strip()
        rel = str(getattr(f, "rel_dir", "") or "").strip().strip("/\\").lower()
        if not name:
            continue
        m_part = _SPLIT_PART_RE.match(name)
        if m_part:
            key = (rel, m_part.group("base").lower(), f"part.{m_part.group('ext').lower()}")
            groups[key].append(f)
            continue
        m_num = _SPLIT_NUM_RE.match(name)
        if m_num:
            key = (rel, m_num.group("base").lower(), f"num.{m_num.group('ext').lower()}")
            groups[key].append(f)
            continue
        m_z = _SPLIT_Z_RE.match(name)
        if m_z:
            z_candidates[(rel, m_z.group("base").lower())].append(f)
        m_r = _SPLIT_R_RE.match(name)
        if m_r:
            r_candidates[(rel, m_r.group("base").lower())].append(f)

    for (rel, base), items in z_candidates.items():
        if len(items) >= 2 and any(re.search(r"\.z\d{2,}$", str(getattr(x, "name", "")), re.I) for x in items):
            groups[(rel, base, "zsplit")].extend(items)
    for (rel, base), items in r_candidates.items():
        if len(items) >= 2 and any(re.search(r"\.r\d{2,}$", str(getattr(x, "name", "")), re.I) for x in items):
            groups[(rel, base, "rsplit")].extend(items)

    warnings: list[str] = []
    for (_rel, base, _kind), items in groups.items():
        if len(items) < 2:
            continue
        picked = sum(1 for x in items if str(getattr(x, "fid", "")) in selected_fids)
        if 0 < picked < len(items):
            warnings.append(f"分卷压缩包「{base}」仅选了 {picked}/{len(items)} 卷，缺卷将无法解压")
    return warnings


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
            return _display_file_path(f) if col == 0 else (fmt_bytes(f.size) if f.size else "—")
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
        self._visible_files: list = []
        self._checked: set[str] = set()
        self._media_filter: str = "all"
        self._media_chip_buttons: dict[str, QPushButton] = {}
        self._worker: FnWorker | None = None
        self._closed = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(10)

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

        self.btn_all = QPushButton("全选", self)
        self.btn_all.setProperty("pill", True)
        self.btn_all.setToolTip("仅全选当前筛选出的文件")
        self.btn_all.clicked.connect(self._select_all)
        self.btn_none = QPushButton("全不选", self)
        self.btn_none.setProperty("pill", True)
        self.btn_none.setToolTip("取消当前筛选出的文件")
        self.btn_none.clicked.connect(self._select_none)
        bar.addWidget(self.btn_all)
        bar.addWidget(self.btn_none)
        lay.addLayout(bar)

        chip_bar = QHBoxLayout()
        chip_bar.setSpacing(6)
        for mkey, mlbl in _MEDIA_FILTER_SPECS:
            chip = QPushButton(mlbl, self)
            chip.setProperty("pill", True)
            chip.setCheckable(True)
            chip.setChecked(mkey == "all")
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _checked=False, k=mkey: self.set_media_filter(k))
            self._media_chip_buttons[mkey] = chip
            chip_bar.addWidget(chip)
        chip_bar.addStretch(1)
        self.strip_ad_btn = QPushButton("剔除引流/广告小文件", self)
        self.strip_ad_btn.setProperty("tier", "subtle")
        self.strip_ad_btn.setCursor(Qt.PointingHandCursor)
        self.strip_ad_btn.setToolTip("取消勾选引流广告与小说明文件")
        self.strip_ad_btn.clicked.connect(self.strip_ad_promo_files)
        chip_bar.addWidget(self.strip_ad_btn)
        lay.addLayout(chip_bar)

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

        self.split_warn_lbl = QLabel("", self)
        self.split_warn_lbl.setProperty("role", "warn")
        self.split_warn_lbl.setWordWrap(True)
        self.split_warn_lbl.hide()
        lay.addWidget(self.split_warn_lbl)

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
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_loaded(wk, res, err),
            Qt.QueuedConnection,
        )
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

    def set_media_filter(self, media_key: str) -> None:
        self._media_filter = media_key if media_key in dict(_MEDIA_FILTER_SPECS) else "all"
        for k, btn in self._media_chip_buttons.items():
            btn.setChecked(k == self._media_filter)
        self._render()

    def strip_ad_promo_files(self) -> int:
        removed = 0
        for f in self._files:
            fid = str(f.fid)
            if fid in self._checked and is_ad_promo_file(f):
                self._checked.discard(fid)
                removed += 1
        self.table_model.notify_checks()
        if removed > 0:
            self.summary_lbl.setText(f"{self.summary_lbl.text()} · 已剔除 {removed} 个引流/小文件")
        return removed

    def _render(self) -> None:
        kw = self.filter_edit.text().strip().lower()
        visible = [
            f
            for f in self._files
            if matches_media_filter(f, self._media_filter)
            and (not kw or kw in _display_file_path(f).lower())
        ]
        self._visible_files = visible
        self.table_model.set_rows(visible)
        self._update_summary()

    def _select_all(self) -> None:
        self._checked.update(str(f.fid) for f in self._visible_files)
        self.table_model.notify_checks()

    def _select_none(self) -> None:
        for f in self._visible_files:
            self._checked.discard(str(f.fid))
        self.table_model.notify_checks()

    def _update_summary(self) -> None:
        sel = [f for f in self._files if str(f.fid) in self._checked]
        total_b = sum(max(0, int(f.size or 0)) for f in sel)
        vis_note = f"（当前筛选显示 {len(self._visible_files)} 项）" if len(self._visible_files) != len(self._files) else ""
        self.summary_lbl.setText(f"已选 {len(sel)} / {len(self._files)} 个文件{vis_note} · 预计下载 {fmt_bytes(total_b)}")
        warnings = find_incomplete_split_selection(self._files, self._checked)
        if warnings:
            self.split_warn_lbl.setText("注意：" + "；".join(warnings[:3]))
            self.split_warn_lbl.show()
        else:
            self.split_warn_lbl.clear()
            self.split_warn_lbl.hide()
        self.ok_btn.setEnabled(len(sel) > 0)

    def selected_fids(self) -> list[str]:
        return [str(f.fid) for f in self._files if str(f.fid) in self._checked]

    def _cleanup_worker(self) -> None:
        self._closed = True
        if self._worker is not None:
            try:
                self._worker.cancel()
            except Exception:
                pass
            release(self._worker)
            self._worker = None

    def done(self, result: int) -> None:
        self._cleanup_worker()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._cleanup_worker()
        super().closeEvent(event)

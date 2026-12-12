"""Selective Share Folder File Picker Dialog (login-free preview -> virtualized pick list to download)."""
from __future__ import annotations

from collections import defaultdict
import re

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, SIGNAL, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ...core.netdisk_preview import SharePreview, list_share_files
from ..qthreads import FnWorker, release
from ..task_model import fmt_bytes
from .theme import apply_windows_titlebar, studio_theme
from .widgets import (
    EmptyState,
    FlowLayout,
    StatusBadge,
    StudioDialogHeader,
    _bind_theme_changed,
    apply_studio_chrome,
)

_MEDIA_FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("video", "视频"),
    ("audio", "音频"),
    ("archive", "压缩包"),
    ("subtitle", "字幕"),
)
_RESOLUTION_FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部画质"),
    ("4k", "4K / 2160p"),
    ("1080p", "1080p+"),
    ("720p", "720p+"),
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
_RES_P_RE = re.compile(r"(?<!\d)(2160|1440|1080|720|480)p(?![a-z0-9])", re.I)
_RES_4K_RE = re.compile(r"(?<![a-z0-9])(?:4k|uhd)(?![a-z0-9])", re.I)
_RES_DIM_RE = re.compile(r"(?<!\d)(\d{3,4})\s*[x×]\s*(\d{3,4})(?!\d)", re.I)
_AD_SMALL_BYTES = 64 * 1024


def _rel_luminance(hex_color: str) -> float:
    c = QColor(hex_color)
    rgb = (c.redF(), c.greenF(), c.blueF())
    lin = tuple(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb)
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1, l2 = _rel_luminance(fg_hex), _rel_luminance(bg_hex)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_wcag_fg(fg_hex: str, bg_hexes: tuple[str, ...], min_ratio: float = 4.5) -> str:
    if all(_contrast_ratio(fg_hex, bg) >= min_ratio for bg in bg_hexes):
        return QColor(fg_hex).name()
    bg_dark = _rel_luminance(bg_hexes[0]) < 0.5
    target = QColor("#ffffff" if bg_dark else "#09090b")
    base = QColor(fg_hex)
    lo, hi = 0.0, 1.0
    best = target
    for _ in range(16):
        mid = (lo + hi) * 0.5
        cand = QColor(
            int(round(base.red() + (target.red() - base.red()) * mid)),
            int(round(base.green() + (target.green() - base.green()) * mid)),
            int(round(base.blue() + (target.blue() - base.blue()) * mid)),
        )
        if all(_contrast_ratio(cand.name(), bg) >= min_ratio for bg in bg_hexes):
            best = cand
            hi = mid
        else:
            lo = mid
    return best.name()


def _set_label_fg(label: QLabel | None, hex_color: str) -> None:
    if label is None:
        return
    pal = label.palette()
    col = QColor(hex_color)
    pal.setColor(QPalette.ColorRole.WindowText, col)
    pal.setColor(QPalette.ColorRole.Text, col)
    label.setPalette(pal)


def _display_file_path(f) -> str:
    name = str(getattr(f, "name", "") or getattr(f, "fid", "") or "")
    rel = str(getattr(f, "rel_dir", "") or "").strip().strip("/\\")
    return f"{rel}/{name}" if rel else name


def _file_ext(name: str) -> str:
    low = str(name or "").strip().lower()
    if "." not in low:
        return ""
    return low.rsplit(".", 1)[-1]


def _file_resolution_height(f) -> int:
    text = _display_file_path(f)
    m_p = _RES_P_RE.search(text)
    if m_p:
        return int(m_p.group(1))
    if _RES_4K_RE.search(text):
        return 2160
    m_dim = _RES_DIM_RE.search(text)
    if m_dim:
        return min(int(m_dim.group(1)), int(m_dim.group(2)))
    return 0


def matches_resolution_filter(f, res_key: str) -> bool:
    if not res_key or res_key == "all":
        return True
    h = _file_resolution_height(f)
    if res_key == "4k":
        return h >= 2160
    if res_key == "1080p":
        return h >= 1080
    if res_key == "720p":
        return h >= 720
    return True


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
        self.setMinimumSize(620, 440)
        self.resize(780, 520)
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
        self._resolution_filter: str = "all"
        self._media_chip_buttons: dict[str, QPushButton] = {}
        self._worker: FnWorker | None = None
        self._closed = False
        self._loading = True
        self._error_text = ""
        self._applied_theme: str = ""
        self._contrast_pairs: list[tuple[str, str, str]] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(10)
        self._root_lay = lay

        self._dialog_header = StudioDialogHeader("预览分享目录并选择文件", f"正在免登录解析目录：{url[:72]}…", self)
        self.head_lbl = self._dialog_header.sub_lbl
        self.selection_badge = StatusBadge("已选 0 项", "muted", self)
        self._dialog_header.add_action(self.selection_badge)
        lay.addWidget(self._dialog_header)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.filter_edit = QLineEdit(self)
        self.filter_edit.setAccessibleName("筛选文件名")
        self._search_action = self.filter_edit.addAction(
            studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition
        )
        self.filter_edit.textChanged.connect(self._render)
        bar.addWidget(self.filter_edit, 1)

        self.btn_all = QPushButton("全选", self)
        self.btn_all.setProperty("pill", True)
        self.btn_all.setCursor(Qt.PointingHandCursor)
        self.btn_all.setToolTip("仅全选当前筛选出的文件")
        self.btn_all.clicked.connect(self._select_all)
        self.btn_invert = QPushButton("反选", self)
        self.btn_invert.setProperty("pill", True)
        self.btn_invert.setCursor(Qt.PointingHandCursor)
        self.btn_invert.setToolTip("反选当前筛选出的文件")
        self.btn_invert.clicked.connect(self._invert_selection)
        self.btn_none = QPushButton("全不选", self)
        self.btn_none.setProperty("pill", True)
        self.btn_none.setCursor(Qt.PointingHandCursor)
        self.btn_none.setToolTip("取消当前筛选出的文件")
        self.btn_none.clicked.connect(self._select_none)
        bar.addWidget(self.btn_all)
        bar.addWidget(self.btn_invert)
        bar.addWidget(self.btn_none)
        lay.addLayout(bar)

        chip_wrap = QWidget(self)
        self._chip_flow = FlowLayout(chip_wrap, margin=0, spacing=6)
        for mkey, mlbl in _MEDIA_FILTER_SPECS:
            chip = QPushButton(mlbl, chip_wrap)
            chip.setProperty("pill", True)
            chip.setCheckable(True)
            chip.setChecked(mkey == "all")
            chip.setFixedHeight(26)
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _checked=False, k=mkey: self.set_media_filter(k))
            self._media_chip_buttons[mkey] = chip
            self._chip_flow.addWidget(chip)

        self.resolution_combo = QComboBox(chip_wrap)
        self.resolution_combo.setAccessibleName("按画质筛选")
        self.resolution_combo.setToolTip("按文件名画质筛选")
        self.resolution_combo.setFixedHeight(26)
        for rkey, rlbl in _RESOLUTION_FILTER_SPECS:
            self.resolution_combo.addItem(rlbl, rkey)
        self.resolution_combo.currentIndexChanged.connect(
            lambda _idx: self.set_resolution_filter(str(self.resolution_combo.currentData() or "all"))
        )
        self._chip_flow.addWidget(self.resolution_combo)

        self.strip_ad_btn = QPushButton("剔除引流/广告小文件", chip_wrap)
        self.strip_ad_btn.setProperty("tier", "subtle")
        self.strip_ad_btn.setFixedHeight(26)
        self.strip_ad_btn.setCursor(Qt.PointingHandCursor)
        self.strip_ad_btn.setToolTip("取消勾选引流广告与小说明文件")
        self.strip_ad_btn.clicked.connect(self.strip_ad_promo_files)
        self._chip_flow.addWidget(self.strip_ad_btn)
        lay.addWidget(chip_wrap)

        self.table_model = ShareFileTableModel(self._checked, self)
        self.table_model.checked_changed.connect(self._update_summary)
        self.table = _CompatTableView(self)
        self.table.setModel(self.table_model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)

        self.empty_state = EmptyState(
            "正在读取分享目录",
            "正在免登录解析文件清单，请稍候。",
            icon_name="folder",
            action_text="重置筛选",
            on_action=self.reset_filters,
            parent=self,
        )
        if self.empty_state.action_btn is not None:
            self.empty_state.action_btn.hide()

        self._content_stack = QStackedWidget(self)
        self._content_stack.addWidget(self.table)
        self._content_stack.addWidget(self.empty_state)
        self._content_stack.setCurrentWidget(self.empty_state)
        lay.addWidget(self._content_stack, 1)

        self.split_warn_lbl = QLabel("", self)
        self.split_warn_lbl.setProperty("role", "warn")
        self.split_warn_lbl.setWordWrap(True)
        self.split_warn_lbl.hide()
        lay.addWidget(self.split_warn_lbl)

        self.summary_lbl = QLabel("正在读取文件清单…", self)
        self.summary_lbl.setProperty("role", "muted")
        self.summary_lbl.setWordWrap(True)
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

        apply_studio_chrome(self, animate=True)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._start_load()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        narrow = self.width() <= 740
        m = (14, 12, 14, 12) if narrow else (20, 16, 20, 16)
        self._root_lay.setContentsMargins(*m)

    def theme_contrast_pairs(self) -> list[tuple[str, str, str]]:
        return list(self._contrast_pairs)

    def apply_theme(self, *_args) -> None:
        bg_hex = studio_theme.token("bg")
        card_hex = studio_theme.token("card")
        card2_hex = studio_theme.token("card2")
        input_hex = studio_theme.token("input")

        text_on_bg = _ensure_wcag_fg(studio_theme.token("text"), (bg_hex,))
        muted_on_bg = _ensure_wcag_fg(studio_theme.token("muted"), (bg_hex,))
        warn_on_bg = _ensure_wcag_fg(studio_theme.token("warn"), (bg_hex,))
        text_on_card = _ensure_wcag_fg(studio_theme.token("text"), (card_hex, card2_hex))
        muted_on_card = _ensure_wcag_fg(studio_theme.token("muted"), (card_hex, card2_hex))
        icon_on_input = _ensure_wcag_fg(studio_theme.token("muted"), (input_hex,))

        self._contrast_pairs = [
            ("title_on_bg", text_on_bg, bg_hex),
            ("subtitle_on_bg", muted_on_bg, bg_hex),
            ("summary_on_bg", muted_on_bg, bg_hex),
            ("split_warn_on_bg", warn_on_bg, bg_hex),
            ("empty_title_on_card", text_on_card, card_hex),
            ("empty_sub_on_card", muted_on_card, card_hex),
        ]

        _set_label_fg(self._dialog_header.title_lbl, text_on_bg)
        _set_label_fg(self.head_lbl, muted_on_bg)
        _set_label_fg(self.summary_lbl, muted_on_bg)
        _set_label_fg(self.split_warn_lbl, warn_on_bg)
        _set_label_fg(self.empty_state.title_lbl, text_on_card)
        _set_label_fg(self.empty_state.sub_lbl, muted_on_card)

        if self._search_action is not None:
            self._search_action.setIcon(studio_theme.icon("search", color_override=icon_on_input, size=14))

        self.table.viewport().update()
        apply_windows_titlebar(self)
        for widget in (
            self,
            self.selection_badge,
            self.btn_all,
            self.btn_invert,
            self.btn_none,
            self.resolution_combo,
            self.strip_ad_btn,
            self.empty_state,
            self.ok_btn,
            *self._media_chip_buttons.values(),
        ):
            st = widget.style()
            if st is not None:
                st.unpolish(widget)
                st.polish(widget)
            widget.update()
        self._applied_theme = studio_theme.name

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
        self._loading = False
        if err or res is None:
            self._error_text = f"目录读取失败：{err or '未知错误'}"
            self.head_lbl.setText(self._error_text)
            self.summary_lbl.setText("可检查提取码或网络后重试，或直接关闭后整包接管下载")
            self._update_empty_guidance(0)
            return
        self._preview = res
        self._error_text = ""
        self._files = list(res.files)
        self._checked.clear()
        self._checked.update(str(f.fid) for f in self._files)
        self.head_lbl.setText(f"分享标题：{res.title}（共 {len(self._files)} 个文件，总计 {fmt_bytes(res.total_bytes)}）")
        self._refresh_media_chip_counts()
        self._render()

    def _refresh_media_chip_counts(self) -> None:
        for mkey, mlbl in _MEDIA_FILTER_SPECS:
            btn = self._media_chip_buttons.get(mkey)
            if btn is None:
                continue
            cnt = sum(1 for f in self._files if matches_media_filter(f, mkey))
            btn.setText(f"{mlbl} ({cnt})" if self._files else mlbl)

    def set_media_filter(self, media_key: str) -> None:
        self._media_filter = media_key if media_key in dict(_MEDIA_FILTER_SPECS) else "all"
        for k, btn in self._media_chip_buttons.items():
            btn.setChecked(k == self._media_filter)
        self._render()

    def set_resolution_filter(self, res_key: str) -> None:
        key = res_key if res_key in dict(_RESOLUTION_FILTER_SPECS) else "all"
        self._resolution_filter = key
        idx = self.resolution_combo.findData(key)
        if idx >= 0 and self.resolution_combo.currentIndex() != idx:
            self.resolution_combo.blockSignals(True)
            self.resolution_combo.setCurrentIndex(idx)
            self.resolution_combo.blockSignals(False)
        self._render()

    def reset_filters(self) -> None:
        self.filter_edit.blockSignals(True)
        self.filter_edit.clear()
        self.filter_edit.blockSignals(False)
        self._media_filter = "all"
        for k, btn in self._media_chip_buttons.items():
            btn.setChecked(k == "all")
        self._resolution_filter = "all"
        self.resolution_combo.blockSignals(True)
        self.resolution_combo.setCurrentIndex(0)
        self.resolution_combo.blockSignals(False)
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

    def _update_empty_guidance(self, visible_count: int) -> None:
        if visible_count > 0:
            self._content_stack.setCurrentWidget(self.table)
            return
        self._content_stack.setCurrentWidget(self.empty_state)
        show_reset = False
        if self._loading:
            self.empty_state.title_lbl.setText("正在读取分享目录")
            self.empty_state.sub_lbl.setText("正在免登录解析文件清单，请稍候。")
        elif self._error_text:
            self.empty_state.title_lbl.setText("目录读取失败")
            self.empty_state.sub_lbl.setText("可检查提取码或网络后重试，或关闭后直接提交下载。")
        elif self._files:
            self.empty_state.title_lbl.setText("当前筛选没有匹配文件")
            self.empty_state.sub_lbl.setText("可清空文件名关键词，或切换媒体类型与画质筛选查看全部文件。")
            show_reset = True
        else:
            self.empty_state.title_lbl.setText("分享目录为空")
            self.empty_state.sub_lbl.setText("该分享链接下没有可下载的文件。")
        if self.empty_state.action_btn is not None:
            self.empty_state.action_btn.setVisible(show_reset)

    def _render(self) -> None:
        kw = self.filter_edit.text().strip().lower()
        visible = [
            f
            for f in self._files
            if matches_media_filter(f, self._media_filter)
            and matches_resolution_filter(f, self._resolution_filter)
            and (not kw or kw in _display_file_path(f).lower())
        ]
        self._visible_files = visible
        self.table_model.set_rows(visible)
        self._update_empty_guidance(len(visible))
        self._update_summary()

    def _select_all(self) -> None:
        self._checked.update(str(f.fid) for f in self._visible_files)
        self.table_model.notify_checks()

    def _invert_selection(self) -> None:
        for f in self._visible_files:
            fid = str(f.fid)
            if fid in self._checked:
                self._checked.discard(fid)
            else:
                self._checked.add(fid)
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
        self.selection_badge.set_badge(f"已选 {len(sel)} 项", "ok" if sel else "muted")
        warnings = find_incomplete_split_selection(self._files, self._checked)
        if warnings:
            self.split_warn_lbl.setText("注意：" + "；".join(warnings[:3]))
            self.split_warn_lbl.show()
        else:
            self.split_warn_lbl.clear()
            self.split_warn_lbl.hide()
        self.ok_btn.setEnabled(len(sel) > 0)
        self.ok_btn.setText(f"下载选中文件 ({len(sel)})" if sel else "下载选中文件")
        has_vis = bool(self._visible_files)
        self.btn_all.setEnabled(has_vis)
        self.btn_invert.setEnabled(has_vis)
        self.btn_none.setEnabled(has_vis)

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


SharePickerDialog = ShareFilePickerDialog

"""Generic Webpage Share Link Scraper & Virtualized Multi-Select Batch Enqueue Dialog."""
from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, SIGNAL, Qt, Signal
from PySide6.QtGui import QColor, QPalette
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
    QStackedWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ...core import platforms as PF
from ...core.netdisk_search_models import VALIDITY_VALID
from ...core.web_share_scraper import ScrapedWebShare, WebScrapeResult, scrape_webpage_shares
from ..qthreads import FnWorker, disconnect_all, release
from .theme import apply_windows_titlebar, studio_theme
from .widgets import (
    EmptyState,
    FlowLayout,
    StatusBadge,
    StudioDialogHeader,
    _bind_theme_changed,
    apply_studio_chrome,
)

_TYPE_FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("netdisk", "网盘"),
    ("bt", "磁力 / BT"),
    ("code", "含提取码"),
)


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


def _table_status_color(role: str) -> QColor:
    surfaces = (studio_theme.token("card"), studio_theme.token("card2"))
    return QColor(_ensure_wcag_fg(studio_theme.token(role), surfaces))


def _matches_type_filter(item: ScrapedWebShare, type_key: str) -> bool:
    if not type_key or type_key == "all":
        return True
    plat = str(item.platform or "").strip().lower()
    if type_key == "bt":
        return plat == "bt" or str(item.url or "").lower().startswith("magnet:")
    if type_key == "netdisk":
        return plat != "bt" and not str(item.url or "").lower().startswith("magnet:")
    if type_key == "code":
        return bool((item.access_code or "").strip() or (item.unpack_password or "").strip())
    return True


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
                return _table_status_color("err")
            if it.validity == VALIDITY_VALID:
                return _table_status_color("ok")
            return _table_status_color("muted")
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

    def refresh_theme(self) -> None:
        if self._rows:
            self.dataChanged.emit(
                self.index(0, 3),
                self.index(len(self._rows) - 1, 3),
                [Qt.ForegroundRole],
            )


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
        self.setMinimumSize(640, 460)
        self.resize(860, 560)
        self._url = url
        self._proxy = proxy
        self._scrape_fn = scrape_fn or scrape_webpage_shares
        self._result: WebScrapeResult | None = None
        self._checked: set[str] = set()
        self._type_filter: str = "all"
        self._type_chip_buttons: dict[str, QPushButton] = {}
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

        self._dialog_header = StudioDialogHeader("网页分享链接批量提取", f"正在抓取代查页面资源：{url[:84]}…", self)
        self.head_lbl = self._dialog_header.sub_lbl
        self.selection_badge = StatusBadge("已选 0 条", "muted", self)
        self._dialog_header.add_action(self.selection_badge)
        lay.addWidget(self._dialog_header)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.filter_edit = QLineEdit(self)
        self.filter_edit.setAccessibleName("按标题、平台或链接筛选")
        self._search_action = self.filter_edit.addAction(
            studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition
        )
        self.filter_edit.textChanged.connect(self._render)
        bar.addWidget(self.filter_edit, 1)

        self.hide_dead_cb = QCheckBox("自动隐藏已失效分享", self)
        self.hide_dead_cb.setChecked(True)
        self.hide_dead_cb.toggled.connect(lambda _on: self._render())
        bar.addWidget(self.hide_dead_cb)

        self.btn_all = QPushButton("全选有效", self)
        self.btn_all.setProperty("pill", True)
        self.btn_all.setCursor(Qt.PointingHandCursor)
        self.btn_all.setToolTip("全选当前可见有效分享")
        self.btn_all.clicked.connect(self._select_all_alive)
        self.btn_invert = QPushButton("反选", self)
        self.btn_invert.setProperty("pill", True)
        self.btn_invert.setCursor(Qt.PointingHandCursor)
        self.btn_invert.setToolTip("反选当前可见分享")
        self.btn_invert.clicked.connect(self._invert_selection)
        self.btn_none = QPushButton("全不选", self)
        self.btn_none.setProperty("pill", True)
        self.btn_none.setCursor(Qt.PointingHandCursor)
        self.btn_none.setToolTip("取消全部已勾选分享")
        self.btn_none.clicked.connect(self._select_none)
        bar.addWidget(self.btn_all)
        bar.addWidget(self.btn_invert)
        bar.addWidget(self.btn_none)
        lay.addLayout(bar)

        chip_wrap = QWidget(self)
        self._chip_flow = FlowLayout(chip_wrap, margin=0, spacing=6)
        for tkey, tlbl in _TYPE_FILTER_SPECS:
            chip = QPushButton(tlbl, chip_wrap)
            chip.setProperty("pill", True)
            chip.setCheckable(True)
            chip.setChecked(tkey == "all")
            chip.setFixedHeight(26)
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _c=False, k=tkey: self.set_type_filter(k))
            self._type_chip_buttons[tkey] = chip
            self._chip_flow.addWidget(chip)
        lay.addWidget(chip_wrap)

        self.table_model = WebScrapeTableModel(self._checked, self)
        self.table_model.checked_changed.connect(self._update_summary)
        self.table = _CompatScrapeTableView(self)
        self.table.setModel(self.table_model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)

        self.empty_state = EmptyState(
            "正在抓取网页分享链接",
            "正在解析页面源码并核验有效状态，请稍候。",
            icon_name="link",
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

        self.summary_lbl = QLabel("正在解析页面源码与探测网盘有效状态…", self)
        self.summary_lbl.setProperty("role", "muted")
        self.summary_lbl.setWordWrap(True)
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
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._start_load()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        narrow = self.width() <= 760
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
        text_on_card = _ensure_wcag_fg(studio_theme.token("text"), (card_hex, card2_hex))
        muted_on_card = _ensure_wcag_fg(studio_theme.token("muted"), (card_hex, card2_hex))
        ok_on_rows = _ensure_wcag_fg(studio_theme.token("ok"), (card_hex, card2_hex))
        err_on_rows = _ensure_wcag_fg(studio_theme.token("err"), (card_hex, card2_hex))
        icon_on_input = _ensure_wcag_fg(studio_theme.token("muted"), (input_hex,))

        self._contrast_pairs = [
            ("title_on_bg", text_on_bg, bg_hex),
            ("subtitle_on_bg", muted_on_bg, bg_hex),
            ("summary_on_bg", muted_on_bg, bg_hex),
            ("empty_title_on_card", text_on_card, card_hex),
            ("empty_sub_on_card", muted_on_card, card_hex),
            ("table_ok_on_card", ok_on_rows, card_hex),
            ("table_ok_on_card2", ok_on_rows, card2_hex),
            ("table_err_on_card", err_on_rows, card_hex),
            ("table_err_on_card2", err_on_rows, card2_hex),
        ]

        _set_label_fg(self._dialog_header.title_lbl, text_on_bg)
        _set_label_fg(self.head_lbl, muted_on_bg)
        _set_label_fg(self.summary_lbl, muted_on_bg)
        _set_label_fg(self.empty_state.title_lbl, text_on_card)
        _set_label_fg(self.empty_state.sub_lbl, muted_on_card)

        if self._search_action is not None:
            self._search_action.setIcon(studio_theme.icon("search", color_override=icon_on_input, size=14))

        self.table_model.refresh_theme()
        self.table.viewport().update()
        apply_windows_titlebar(self)
        for widget in (
            self,
            self.selection_badge,
            self.btn_all,
            self.btn_invert,
            self.btn_none,
            self.empty_state,
            self.ok_btn,
            *self._type_chip_buttons.values(),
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
        self._loading = False
        if exc or res is None:
            self._error_text = f"抓取失败：{exc or '未知错误'}"
            self.summary_lbl.setText(self._error_text)
            self._update_empty_guidance(0)
            return
        self._result = res
        self._error_text = ""
        if res.error and not res.items:
            self.head_lbl.setText(res.page_title or self._url)
            self._error_text = res.error
            self.summary_lbl.setText(res.error)
            self._update_empty_guidance(0)
            return
        title = res.page_title or self._url
        dead = res.dead_filtered_count
        self.head_lbl.setText(f"来源页面：{title}  （共发现 {res.all_count} 条，已标记/排查失效 {dead} 条）")
        self._checked.clear()
        for it in res.items:
            if it.alive:
                self._checked.add(it.url)
        self._refresh_type_chip_counts()
        self._render()

    def _refresh_type_chip_counts(self) -> None:
        items = list(self._result.items) if self._result is not None else []
        hide_dead = self.hide_dead_cb.isChecked()
        pool = [it for it in items if (it.alive or not hide_dead)]
        for tkey, tlbl in _TYPE_FILTER_SPECS:
            btn = self._type_chip_buttons.get(tkey)
            if btn is None:
                continue
            cnt = sum(1 for it in pool if _matches_type_filter(it, tkey))
            btn.setText(f"{tlbl} ({cnt})" if items else tlbl)

    def set_type_filter(self, type_key: str) -> None:
        self._type_filter = type_key if type_key in dict(_TYPE_FILTER_SPECS) else "all"
        for k, btn in self._type_chip_buttons.items():
            btn.setChecked(k == self._type_filter)
        self._render()

    def reset_filters(self) -> None:
        self.filter_edit.blockSignals(True)
        self.filter_edit.clear()
        self.filter_edit.blockSignals(False)
        self._type_filter = "all"
        for k, btn in self._type_chip_buttons.items():
            btn.setChecked(k == "all")
        if self._result is not None and self._result.items and not any(it.alive for it in self._result.items):
            self.hide_dead_cb.setChecked(False)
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
            if not _matches_type_filter(it, self._type_filter):
                continue
            if kw and kw not in it.title.lower() and kw not in it.url.lower() and kw not in it.platform.lower():
                continue
            out.append(it)
        return out

    def _update_empty_guidance(self, visible_count: int) -> None:
        if visible_count > 0:
            self._content_stack.setCurrentWidget(self.table)
            return
        self._content_stack.setCurrentWidget(self.empty_state)
        show_reset = False
        if self._loading:
            self.empty_state.title_lbl.setText("正在抓取网页分享链接")
            self.empty_state.sub_lbl.setText("正在解析页面源码并核验有效状态，请稍候。")
        elif self._error_text:
            self.empty_state.title_lbl.setText("未能提取分享链接")
            self.empty_state.sub_lbl.setText(self._error_text)
        elif self._result is not None and self._result.items:
            self.empty_state.title_lbl.setText("当前筛选没有匹配分享")
            self.empty_state.sub_lbl.setText("可清空关键词、切换类型筛选，或取消勾选「自动隐藏已失效分享」。")
            show_reset = True
        else:
            self.empty_state.title_lbl.setText("未发现可提取的分享链接")
            self.empty_state.sub_lbl.setText("该页面未包含受支持的网盘或磁力链接，可换页后重试。")
        if self.empty_state.action_btn is not None:
            self.empty_state.action_btn.setVisible(show_reset)

    def _render(self) -> None:
        self._refresh_type_chip_counts()
        rows = self._visible_items()
        self.table_model.set_rows(rows)
        self._update_empty_guidance(len(rows))
        self._update_summary()

    def _update_summary(self) -> None:
        n_sel = len(self._checked)
        total = len(self._result.items) if self._result is not None else 0
        vis_rows = self._visible_items()
        vis_n = len(vis_rows)
        vis_sel = sum(1 for it in vis_rows if it.url in self._checked)
        if self._result is not None:
            self.summary_lbl.setText(
                f"已勾选 {n_sel} / {total} 条资源（当前显示 {vis_n} 条，可见已选 {vis_sel} 条）"
            )
        else:
            self.summary_lbl.setText(f"已勾选 {n_sel} 条资源准备加入队列")
        self.selection_badge.set_badge(f"已选 {n_sel} 条", "ok" if n_sel > 0 else "muted")
        self.ok_btn.setEnabled(n_sel > 0)
        self.ok_btn.setText(f"批量加入队列 ({n_sel})" if n_sel else "批量加入队列")
        self.btn_all.setEnabled(vis_n > 0)
        self.btn_invert.setEnabled(vis_n > 0)
        self.btn_none.setEnabled(n_sel > 0)

    def _select_all_alive(self) -> None:
        if self._result is None:
            return
        for it in self._visible_items():
            if it.alive:
                self._checked.add(it.url)
        self.table_model.notify_checks()

    def _invert_selection(self) -> None:
        if self._result is None:
            return
        for it in self._visible_items():
            if it.url in self._checked:
                self._checked.discard(it.url)
            else:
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


WebScrapeDialog = WebScrapePickerDialog

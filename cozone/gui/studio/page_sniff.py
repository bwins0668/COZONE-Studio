"""Embedded Sniff page: live web browser + stream/MSE sniffer radar with 4-theme adaptation."""
from __future__ import annotations

import re

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..task_model import fmt_bytes
from .motion import LoadingPulseBar, ShimmerSkeleton
from .theme import studio_theme
from .widgets import EmptyState, FlowLayout, StatusBadge, StudioCard, StudioPageHeader, _bind_theme_changed

try:
    from .theme import (
        ensure_wcag_contrast as _theme_ensure_wcag_contrast,
        relative_luminance as _theme_relative_luminance,
        wcag_contrast_ratio as _theme_wcag_contrast_ratio,
    )
except ImportError:
    _theme_ensure_wcag_contrast = None
    _theme_relative_luminance = None
    _theme_wcag_contrast_ratio = None

_TYPE_FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("video", "视频"),
    ("audio", "音频"),
    ("hls", "清单"),
    ("image", "图片"),
)
_RES_FILTER_SPECS: tuple[tuple[int, str], ...] = (
    (0, "不限画质"),
    (1080, "1080p+"),
    (720, "720p+"),
)
_QUICK_MIN_SIZE_BYTES = 10 * 1024 * 1024
_HEIGHT_P_RE = re.compile(r"(?<!\d)(2160|1440|1080|720|480|360)p\b", re.IGNORECASE)
_DIM_RE = re.compile(r"(?<!\d)(\d{3,4})\s*[x×]\s*(\d{3,4})(?!\d)", re.IGNORECASE)


def _rel_luminance(hex_color: str | QColor) -> float:
    if _theme_relative_luminance is not None:
        try:
            return float(_theme_relative_luminance(hex_color))
        except Exception:
            pass
    c = hex_color if isinstance(hex_color, QColor) else QColor(hex_color)
    rgb = (c.redF(), c.greenF(), c.blueF())
    lin = tuple(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb)
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(fg_hex: str | QColor, bg_hex: str | QColor) -> float:
    if _theme_wcag_contrast_ratio is not None:
        try:
            return float(_theme_wcag_contrast_ratio(fg_hex, bg_hex))
        except Exception:
            pass
    l1, l2 = _rel_luminance(fg_hex), _rel_luminance(bg_hex)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_wcag_fg_multi(
    fg_hex: str,
    bg_hexes: str | tuple[str, ...],
    min_ratio: float = 4.5,
) -> str:
    bgs = (bg_hexes,) if isinstance(bg_hexes, str) else tuple(b for b in bg_hexes if b)
    if not bgs:
        return QColor(fg_hex).name()
    if _theme_ensure_wcag_contrast is not None:
        try:
            res = _theme_ensure_wcag_contrast(fg_hex, bgs, min_ratio=min_ratio)
            res_hex = res if isinstance(res, str) else QColor(res).name()
            if res_hex and all(_contrast_ratio(res_hex, bg) >= min_ratio for bg in bgs):
                return QColor(res_hex).name()
        except Exception:
            pass
    if all(_contrast_ratio(fg_hex, bg) >= min_ratio for bg in bgs):
        return QColor(fg_hex).name()
    avg_lum = sum(_rel_luminance(bg) for bg in bgs) / len(bgs)
    bg_dark = avg_lum < 0.5
    target = QColor(Qt.GlobalColor.white if bg_dark else Qt.GlobalColor.black)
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
        if all(_contrast_ratio(cand.name(), bg) >= min_ratio for bg in bgs):
            best = cand
            hi = mid
        else:
            lo = mid
    if all(_contrast_ratio(best.name(), bg) >= min_ratio for bg in bgs):
        return best.name()
    dark_ext = QColor(Qt.GlobalColor.black).name()
    light_ext = QColor(Qt.GlobalColor.white).name()
    dark_min = min(_contrast_ratio(dark_ext, bg) for bg in bgs)
    light_min = min(_contrast_ratio(light_ext, bg) for bg in bgs)
    return dark_ext if dark_min >= light_min else light_ext


def _ensure_wcag_fg(
    fg_hex: str,
    bg_hex: str | tuple[str, ...],
    min_ratio: float = 4.5,
) -> str:
    return _ensure_wcag_fg_multi(fg_hex, bg_hex, min_ratio=min_ratio)


def _set_label_fg(label: QLabel | None, hex_color: str) -> None:
    if label is None:
        return
    pal = label.palette()
    col = QColor(hex_color)
    pal.setColor(QPalette.ColorRole.WindowText, col)
    pal.setColor(QPalette.ColorRole.Text, col)
    label.setPalette(pal)


def _candidate_size_bytes(candidate) -> int:
    sz = getattr(candidate, "size_bytes", None)
    if sz is None:
        return 0
    try:
        return max(0, int(sz))
    except (TypeError, ValueError):
        return 0


def _candidate_height(candidate) -> int:
    h = getattr(candidate, "height", None)
    if isinstance(h, int) and h > 0:
        return h
    w = getattr(candidate, "width", None)
    if isinstance(w, int) and w > 0 and isinstance(h, int) and h > 0:
        return min(w, h)
    text = f"{getattr(candidate, 'quality', '')} {getattr(candidate, 'title', '')}"
    m_p = _HEIGHT_P_RE.search(text)
    if m_p:
        return int(m_p.group(1))
    m_dim = _DIM_RE.search(text)
    if m_dim:
        return min(int(m_dim.group(1)), int(m_dim.group(2)))
    if "4k" in text.lower() or "uhd" in text.lower():
        return 2160
    return 0


class SniffStudioPage(QWidget):
    """Wraps MediaCapturePanel into the single-window workspace using real create_media_spec."""

    submitted = Signal()
    route_platform_url = Signal(str)
    browser_download_taken = Signal(object)
    scrape_web_requested = Signal(str)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self._embedded = None
        self._built = False
        self._proxy = None
        self._proxy_dirty = False
        self._type_filter: str = "all"
        self._min_height: int = 0
        self._min_size_bytes: int = 0
        self._type_chip_buttons: dict[str, QPushButton] = {}
        self._res_chip_buttons: dict[int, QPushButton] = {}
        self._quick_filter_buttons: dict[str, QPushButton] = {}
        self._syncing_filters = False
        self._sniff_loading = False
        self._applied_theme: str = ""
        self._contrast_pairs: list[tuple[str, str, str]] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 14, 20, 14)
        lay.setSpacing(10)
        self._root_lay = lay

        self.status_badge = StatusBadge("尚未启动", "muted", self)
        self.status_badge.hide()
        self.bridge_badge = StatusBadge("浏览器扩展待连接", "muted", self)
        self.queue_fallback_btn = QPushButton("直接下载", self)
        self.queue_fallback_btn.setProperty("chrome", "tool")
        self.queue_fallback_btn.setProperty("tier", "ghost")
        self.queue_fallback_btn.setFixedHeight(28)
        self.queue_fallback_btn.setIconSize(QSize(13, 13))
        self.queue_fallback_btn.setCursor(Qt.PointingHandCursor)
        self.queue_fallback_btn.setToolTip("将当前链接加入下载")
        self.queue_fallback_btn.clicked.connect(self._send_to_queue_fallback)
        self.page_header = StudioPageHeader(
            "网页嗅探",
            badge=self.status_badge,
            parent=self,
        )
        self.page_header.add_action(self.bridge_badge)
        self.scrape_page_btn = QPushButton("提取网页分享…", self)
        self.scrape_page_btn.setProperty("tier", "subtle")
        self.scrape_page_btn.setFixedHeight(28)
        self.scrape_page_btn.setIconSize(QSize(13, 13))
        self.scrape_page_btn.setCursor(Qt.PointingHandCursor)
        self.scrape_page_btn.setToolTip("提取当前页网盘、磁力及密码")
        self.scrape_page_btn.clicked.connect(self._scrape_current_page)
        self.page_header.add_action(self.scrape_page_btn)
        self.page_header.add_action(self.queue_fallback_btn)
        lay.addWidget(self.page_header)

        # Floating netdisk access-code helper bar (shown only when opened with an access code)
        self._active_pwd = ""
        self.pwd_bar = StudioCard(self, padding=(12, 8, 12, 8), spacing=0)
        p_row = QHBoxLayout()
        p_row.setSpacing(8)
        self.pwd_bar_lbl = QLabel("", self.pwd_bar)
        pwd_font = QFont(self.pwd_bar_lbl.font())
        pwd_font.setWeight(QFont.Weight.DemiBold)
        self.pwd_bar_lbl.setFont(pwd_font)
        p_row.addWidget(self.pwd_bar_lbl, 1)
        self.pwd_copy_btn = QPushButton("复制提取码", self.pwd_bar)
        self.pwd_copy_btn.setProperty("tier", "primary")
        self.pwd_copy_btn.setIconSize(QSize(13, 13))
        self.pwd_copy_btn.setCursor(Qt.PointingHandCursor)
        self.pwd_copy_btn.setToolTip("复制当前提取码")
        self.pwd_copy_btn.clicked.connect(self._copy_active_pwd)
        p_row.addWidget(self.pwd_copy_btn)
        pwd_close_btn = QPushButton("收起", self.pwd_bar)
        pwd_close_btn.setProperty("tier", "ghost")
        pwd_close_btn.setCursor(Qt.PointingHandCursor)
        pwd_close_btn.clicked.connect(self.pwd_bar.hide)
        p_row.addWidget(pwd_close_btn)
        self.pwd_bar.body_layout().addLayout(p_row)
        self.pwd_bar.hide()
        lay.addWidget(self.pwd_bar)

        # Responsive quick filter + selection counter toolbar (wraps cleanly at 940x620)
        self.filter_bar = StudioCard(self, padding=(10, 7, 10, 7), spacing=6)
        self.filter_bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        bar_top = QWidget(self.filter_bar)
        self._filter_flow = FlowLayout(bar_top, margin=0, spacing=6)
        for key, lbl in _TYPE_FILTER_SPECS:
            btn = QPushButton(lbl, bar_top)
            btn.setProperty("pill", True)
            btn.setCheckable(True)
            btn.setChecked(key == "all")
            btn.setFixedHeight(26)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(f"仅显示{lbl}资源" if key != "all" else "显示全部媒体类型")
            btn.clicked.connect(lambda _c=False, k=key: self.set_type_filter(k))
            self._type_chip_buttons[key] = btn
            self._filter_flow.addWidget(btn)
        for min_h, lbl in _RES_FILTER_SPECS:
            btn = QPushButton(lbl, bar_top)
            btn.setProperty("pill", True)
            btn.setCheckable(True)
            btn.setChecked(min_h == 0)
            btn.setFixedHeight(26)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip("筛选清晰度范围" if min_h else "不限制清晰度")
            btn.clicked.connect(lambda _c=False, h=min_h: self.set_resolution_filter(h))
            self._res_chip_buttons[min_h] = btn
            self._filter_flow.addWidget(btn)

        # Quick filter-and-select pills (video only / audio only / >= 10MB)
        self.btn_quick_video = QPushButton("仅选视频", bar_top)
        self.btn_quick_video.setProperty("pill", True)
        self.btn_quick_video.setCheckable(True)
        self.btn_quick_video.setFixedHeight(26)
        self.btn_quick_video.setCursor(Qt.PointingHandCursor)
        self.btn_quick_video.setToolTip("筛选并勾选全部视频")
        self.btn_quick_video.clicked.connect(self.toggle_quick_video)
        self._quick_filter_buttons["video"] = self.btn_quick_video
        self._filter_flow.addWidget(self.btn_quick_video)

        self.btn_quick_audio = QPushButton("仅选音频", bar_top)
        self.btn_quick_audio.setProperty("pill", True)
        self.btn_quick_audio.setCheckable(True)
        self.btn_quick_audio.setFixedHeight(26)
        self.btn_quick_audio.setCursor(Qt.PointingHandCursor)
        self.btn_quick_audio.setToolTip("筛选并勾选全部音频")
        self.btn_quick_audio.clicked.connect(self.toggle_quick_audio)
        self._quick_filter_buttons["audio"] = self.btn_quick_audio
        self._filter_flow.addWidget(self.btn_quick_audio)

        self.btn_quick_large = QPushButton("≥10MB", bar_top)
        self.btn_quick_large.setProperty("pill", True)
        self.btn_quick_large.setCheckable(True)
        self.btn_quick_large.setFixedHeight(26)
        self.btn_quick_large.setCursor(Qt.PointingHandCursor)
        self.btn_quick_large.setToolTip("筛选并勾选大于10MB资源")
        self.btn_quick_large.clicked.connect(self.toggle_quick_min_size)
        self._quick_filter_buttons["size10m"] = self.btn_quick_large
        self._filter_flow.addWidget(self.btn_quick_large)
        self.filter_bar.body_layout().addWidget(bar_top)

        sel_row = QHBoxLayout()
        sel_row.setContentsMargins(0, 0, 0, 0)
        sel_row.setSpacing(6)
        self.selected_count_badge = StatusBadge("已选 0", "muted", self.filter_bar)
        self.selection_counter_lbl = QLabel("已选 0 / 0（筛选显示 0）", self.filter_bar)
        self.selection_counter_lbl.setProperty("role", "muted")
        sel_row.addWidget(self.selected_count_badge)
        sel_row.addWidget(self.selection_counter_lbl, 1)
        self.btn_select_all = QPushButton("全选当前", self.filter_bar)
        self.btn_select_all.setProperty("pill", True)
        self.btn_select_all.setFixedHeight(26)
        self.btn_select_all.setCursor(Qt.PointingHandCursor)
        self.btn_select_all.setToolTip("全选当前筛选媒体")
        self.btn_select_all.clicked.connect(self.select_all_visible)
        self.btn_invert = QPushButton("反选", self.filter_bar)
        self.btn_invert.setProperty("pill", True)
        self.btn_invert.setFixedHeight(26)
        self.btn_invert.setCursor(Qt.PointingHandCursor)
        self.btn_invert.setToolTip("反选当前筛选媒体")
        self.btn_invert.clicked.connect(self.invert_selection)
        self.btn_select_none = QPushButton("清空勾选", self.filter_bar)
        self.btn_select_none.setProperty("pill", True)
        self.btn_select_none.setFixedHeight(26)
        self.btn_select_none.setCursor(Qt.PointingHandCursor)
        self.btn_select_none.setToolTip("取消全部已勾选项")
        self.btn_select_none.clicked.connect(self.clear_selection)
        sel_row.addWidget(self.btn_select_all)
        sel_row.addWidget(self.btn_invert)
        sel_row.addWidget(self.btn_select_none)
        self.filter_bar.body_layout().addLayout(sel_row)
        lay.addWidget(self.filter_bar)

        # Top streaming loading bar & status strip shown during deep sniff probing
        self.loading_pulse = LoadingPulseBar(self, height=3)
        self.loading_pulse.hide()
        lay.addWidget(self.loading_pulse)

        self.loading_banner = StudioCard(self, padding=(12, 7, 12, 7), spacing=0)
        self.loading_banner.setObjectName("sniffLoadingBanner")
        lb_row = QHBoxLayout()
        lb_row.setContentsMargins(0, 0, 0, 0)
        lb_row.setSpacing(8)
        self.loading_badge = StatusBadge("探测中", "accent", self.loading_banner)
        self.loading_status_lbl = QLabel("正在深度嗅探网页媒体流…", self.loading_banner)
        self.loading_status_lbl.setWordWrap(True)
        self.loading_cancel_btn = QPushButton("停止", self.loading_banner)
        self.loading_cancel_btn.setProperty("pill", True)
        self.loading_cancel_btn.setFixedHeight(24)
        self.loading_cancel_btn.setCursor(Qt.PointingHandCursor)
        self.loading_cancel_btn.setToolTip("停止当前嗅探探测")
        self.loading_cancel_btn.clicked.connect(self.cancel_sniff_probe)
        lb_row.addWidget(self.loading_badge)
        lb_row.addWidget(self.loading_status_lbl, 1)
        lb_row.addWidget(self.loading_cancel_btn)
        self.loading_banner.body_layout().addLayout(lb_row)
        self.loading_banner.hide()
        lay.addWidget(self.loading_banner)

        self._container = StudioCard(self, padding=(4, 4, 4, 4), spacing=0)
        self._container_lay = self._container.body_layout()
        self.loading_skeleton = ShimmerSkeleton(self._container, rows=4, card_height=46)
        self.loading_skeleton.setObjectName("sniffShimmerSkeleton")
        self.loading_skeleton.setMinimumHeight(120)
        self.loading_skeleton.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.loading_skeleton.hide()
        self._container_lay.addWidget(self.loading_skeleton, 1)
        self.empty_guidance = EmptyState(
            "准备嗅探网页媒体",
            "粘贴网页链接后点击「分析页面」，或开启浏览器嗅探播放视频；也可点击右上角「提取网页分享…」批量抓取网盘链接。",
            icon_name="globe",
            action_text="启动嗅探",
            on_action=self.ensure_initialized,
            secondary_text="提取网页分享…",
            on_secondary=self._scrape_current_page,
            parent=self._container,
        )
        self._placeholder = self.empty_guidance.sub_lbl
        self._container_lay.addWidget(self.empty_guidance, 1)
        lay.addWidget(self._container, 1)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._sync_selection_counter()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        narrow = self.width() <= 980
        m = (14, 10, 14, 10) if narrow else (20, 14, 20, 14)
        self._root_lay.setContentsMargins(*m)
        self._root_lay.setSpacing(8 if narrow else 10)

    def theme_contrast_pairs(self) -> list[tuple[str, str, str]]:
        """Return (label, fg_hex, bg_hex) pairs applied for the active theme."""
        return list(self._contrast_pairs)

    def apply_theme(self, *_args) -> None:
        """Re-apply theme tokens, contrast-safe colors, and crisp icons across all 4 themes."""
        bg_hex = studio_theme.token("bg")
        card_hex = studio_theme.token("card")
        card2_hex = studio_theme.token("card2")
        input_hex = studio_theme.token("input")

        text_on_card = _ensure_wcag_fg(studio_theme.token("text"), card_hex)
        muted_on_card = _ensure_wcag_fg(studio_theme.token("muted"), card_hex)
        text_on_bg = _ensure_wcag_fg(studio_theme.token("text"), bg_hex)
        muted_on_bg = _ensure_wcag_fg(studio_theme.token("muted"), bg_hex)
        icon_on_btn = _ensure_wcag_fg(studio_theme.token("text"), card2_hex)
        icon_on_input = _ensure_wcag_fg(studio_theme.token("muted"), input_hex)
        pri_bg = studio_theme.token("text")
        pri_fg = _ensure_wcag_fg(studio_theme.token("surface"), pri_bg)

        self._contrast_pairs = [
            ("header_text_on_bg", text_on_bg, bg_hex),
            ("muted_on_bg", muted_on_bg, bg_hex),
            ("card_text_on_card", text_on_card, card_hex),
            ("counter_on_card", muted_on_card, card_hex),
            ("loading_status_on_card", text_on_card, card_hex),
            ("empty_title_on_card", text_on_card, card_hex),
            ("empty_sub_on_card", muted_on_card, card_hex),
            ("button_icon_on_card2", icon_on_btn, card2_hex),
            ("primary_fg_on_primary_bg", pri_fg, pri_bg),
        ]

        _set_label_fg(self.pwd_bar_lbl, text_on_card)
        _set_label_fg(self.selection_counter_lbl, muted_on_card)
        _set_label_fg(self.loading_status_lbl, text_on_card)
        _set_label_fg(self.empty_guidance.title_lbl, text_on_card)
        _set_label_fg(self.empty_guidance.sub_lbl, muted_on_card)

        self.scrape_page_btn.setIcon(studio_theme.icon("link", color_override=icon_on_btn, size=13))
        self.queue_fallback_btn.setIcon(studio_theme.icon("download", color_override=icon_on_btn, size=13))
        self.pwd_copy_btn.setIcon(studio_theme.icon("copy", color_override=pri_fg, size=13))

        for widget in (
            self.page_header,
            self.status_badge,
            self.bridge_badge,
            self.scrape_page_btn,
            self.queue_fallback_btn,
            self.pwd_bar,
            self.filter_bar,
            self.loading_banner,
            self.loading_badge,
            self.loading_cancel_btn,
            self.loading_skeleton,
            self._container,
            self.empty_guidance,
            self.btn_select_all,
            self.btn_invert,
            self.btn_select_none,
            self.selected_count_badge,
            *self._type_chip_buttons.values(),
            *self._res_chip_buttons.values(),
            *self._quick_filter_buttons.values(),
        ):
            style = widget.style()
            if style is not None:
                style.unpolish(widget)
                style.polish(widget)
            widget.update()

        dlg = self._embedded
        if dlg is not None:
            self._sync_embedded_theme(dlg, text_on_card, muted_on_card, icon_on_input, pri_fg)

        self._applied_theme = studio_theme.name

    def _sync_embedded_theme(
        self,
        dlg: QWidget,
        text_on_card: str,
        muted_on_card: str,
        icon_on_input: str,
        pri_fg: str,
    ) -> None:
        url_edit = getattr(dlg, "url_edit", None)
        if url_edit is not None:
            acts = url_edit.actions()
            if acts:
                acts[0].setIcon(studio_theme.icon("link", color_override=icon_on_input, size=14))
        search_edit = getattr(dlg, "search_edit", None)
        if search_edit is not None:
            acts = search_edit.actions()
            if acts:
                acts[0].setIcon(studio_theme.icon("search", color_override=icon_on_input, size=14))
        analyze_btn = getattr(dlg, "analyze_button", None)
        if analyze_btn is not None:
            analyze_btn.setIcon(studio_theme.icon("search", color_override=pri_fg, size=14))
        for attr in ("empty_label", "network_label", "selection_label", "status_label"):
            lbl = getattr(dlg, attr, None)
            if isinstance(lbl, QLabel):
                _set_label_fg(lbl, muted_on_card if attr != "empty_label" else text_on_card)
        table = getattr(dlg, "table", None)
        if table is not None:
            model = table.model()
            if model is not None and model.rowCount() > 0:
                model.dataChanged.emit(
                    model.index(0, 0),
                    model.index(model.rowCount() - 1, max(0, model.columnCount() - 1)),
                    [Qt.ForegroundRole],
                )
            table.viewport().update()
        dock = getattr(dlg, "_action_dock", None)
        for target in (dlg, dock):
            if target is not None:
                st = target.style()
                if st is not None:
                    st.unpolish(target)
                    st.polish(target)
                target.update()

    def set_type_filter(self, type_key: str) -> None:
        key = type_key if type_key in dict(_TYPE_FILTER_SPECS) else "all"
        self._type_filter = key
        for k, btn in self._type_chip_buttons.items():
            btn.setChecked(k == key)
        if key != "video":
            self.btn_quick_video.setChecked(False)
        if key != "audio":
            self.btn_quick_audio.setChecked(False)
        dlg = self._embedded
        if dlg is not None and not self._syncing_filters:
            self._syncing_filters = True
            try:
                combo = getattr(dlg, "kind_filter", None)
                if combo is not None:
                    target_kind = "" if key in ("all", "hls") else key
                    idx = combo.findData(target_kind)
                    if idx >= 0 and combo.currentIndex() != idx:
                        combo.setCurrentIndex(idx)
                self._reapply_embedded_filter()
            finally:
                self._syncing_filters = False
        else:
            self._sync_selection_counter()

    def set_resolution_filter(self, min_height: int) -> None:
        val = int(min_height or 0)
        if val not in self._res_chip_buttons:
            val = 0
        self._min_height = val
        for h, btn in self._res_chip_buttons.items():
            btn.setChecked(h == val)
        self._reapply_embedded_filter()

    def set_min_size_filter(self, min_bytes: int, *, auto_select: bool = False) -> None:
        val = max(0, int(min_bytes or 0))
        self._min_size_bytes = val
        self.btn_quick_large.setChecked(val >= _QUICK_MIN_SIZE_BYTES)
        self._reapply_embedded_filter()
        if auto_select:
            self.select_all_visible()

    def toggle_quick_video(self, checked: bool | None = None) -> None:
        on = (not self.btn_quick_video.isChecked()) if checked is None else bool(checked)
        self.btn_quick_video.setChecked(on)
        if on:
            self.btn_quick_audio.setChecked(False)
            self.set_type_filter("video")
            self.select_all_visible()
        else:
            self.set_type_filter("all")
            if self._min_size_bytes > 0:
                self.select_all_visible()

    def toggle_quick_audio(self, checked: bool | None = None) -> None:
        on = (not self.btn_quick_audio.isChecked()) if checked is None else bool(checked)
        self.btn_quick_audio.setChecked(on)
        if on:
            self.btn_quick_video.setChecked(False)
            self.set_type_filter("audio")
            self.select_all_visible()
        else:
            self.set_type_filter("all")
            if self._min_size_bytes > 0:
                self.select_all_visible()

    def toggle_quick_min_size(self, checked: bool | None = None) -> None:
        on = (self._min_size_bytes < _QUICK_MIN_SIZE_BYTES) if checked is None else bool(checked)
        if on:
            self.set_min_size_filter(_QUICK_MIN_SIZE_BYTES, auto_select=True)
        else:
            keep_selected = self.btn_quick_video.isChecked() or self.btn_quick_audio.isChecked()
            self.set_min_size_filter(0, auto_select=keep_selected)

    def reset_quick_filters(self) -> None:
        self._min_height = 0
        self._min_size_bytes = 0
        for h, btn in self._res_chip_buttons.items():
            btn.setChecked(h == 0)
        for btn in self._quick_filter_buttons.values():
            btn.setChecked(False)
        self.set_type_filter("all")

    def _reapply_embedded_filter(self) -> None:
        dlg = self._embedded
        if dlg is None:
            self._sync_selection_counter()
            return
        model = getattr(dlg, "model", None)
        if model is not None:
            kind = getattr(dlg, "kind_filter", None)
            search = getattr(dlg, "search_edit", None)
            model.set_filter(kind.currentData() if kind is not None else "", search.text() if search is not None else "")
        refresh = getattr(dlg, "_refresh_results", None)
        if callable(refresh):
            refresh()
        self._sync_selection_counter()

    def select_all_visible(self) -> None:
        dlg = self._embedded
        model = getattr(dlg, "model", None) if dlg is not None else None
        if model is not None:
            model.select_all()
        self._sync_selection_counter()

    def invert_selection(self) -> None:
        dlg = self._embedded
        model = getattr(dlg, "model", None) if dlg is not None else None
        if model is not None:
            visible_keys = [c.key for c in getattr(model, "visible", ())]
            for key in visible_keys:
                if key in model.checked:
                    model.checked.discard(key)
                else:
                    model.checked.add(key)
            reset_fn = getattr(model, "_checked_reset", None)
            if callable(reset_fn):
                reset_fn()
            else:
                model.checked_changed.emit()
        self._sync_selection_counter()

    def clear_selection(self) -> None:
        dlg = self._embedded
        model = getattr(dlg, "model", None) if dlg is not None else None
        if model is not None:
            model.clear_checked()
        self._sync_selection_counter()

    def _sync_selection_counter(self, *_args) -> None:
        dlg = self._embedded
        model = getattr(dlg, "model", None) if dlg is not None else None
        if model is None:
            total = visible = selected = sel_bytes = 0
        else:
            total = len(getattr(model, "candidates", ()))
            visible = len(getattr(model, "visible", ()))
            sel_items = model.selected()
            selected = len(sel_items)
            sel_bytes = sum(_candidate_size_bytes(c) for c in sel_items)
        parts = [f"已选 {selected} / {total}（筛选显示 {visible}）"]
        if sel_bytes > 0:
            parts.append(f"共 {fmt_bytes(sel_bytes)}")
        if self._min_size_bytes >= _QUICK_MIN_SIZE_BYTES:
            parts.append("≥10MB")
        self.selection_counter_lbl.setText(" · ".join(parts))
        self.selected_count_badge.set_badge(f"已选 {selected}", "ok" if selected > 0 else "muted")
        has_vis = visible > 0
        self.btn_select_all.setEnabled(has_vis)
        self.btn_invert.setEnabled(has_vis)
        self.btn_select_none.setEnabled(selected > 0)

    @property
    def is_sniff_loading(self) -> bool:
        return bool(self._sniff_loading)

    def set_sniff_loading(self, active: bool, status_text: str = "") -> None:
        """Toggle top streaming loading state and shimmer placeholder rows during deep sniff probing."""
        self._sniff_loading = bool(active)
        if self._sniff_loading:
            msg = str(status_text or "").strip() or "正在深度嗅探网页媒体流…"
            self.loading_status_lbl.setText(msg)
            self.loading_pulse.set_loading(True)
            self.loading_banner.show()
            self.status_badge.set_badge("嗅探中", "accent")
            self.status_badge.show()
        else:
            self.loading_pulse.set_loading(False)
            self.loading_banner.hide()
            if self._embedded is not None:
                self.status_badge.set_badge("浏览器已打开", "ok")
                self.status_badge.show()
        self._sync_loading_skeleton_view()

    def cancel_sniff_probe(self) -> None:
        dlg = self._embedded
        if dlg is not None and hasattr(dlg, "cancel_capture"):
            dlg.cancel_capture()
        self.set_sniff_loading(False)

    def _on_panel_busy_changed(self, busy: bool) -> None:
        dlg = self._embedded
        prog = getattr(dlg, "progress", None) if dlg is not None else None
        if prog is not None:
            prog.hide()
        status_lbl = getattr(dlg, "status_label", None) if dlg is not None else None
        msg = status_lbl.text().strip() if isinstance(status_lbl, QLabel) and busy else ""
        self.set_sniff_loading(bool(busy), status_text=msg)

    def _on_panel_status_changed(self, text: str) -> None:
        if self._sniff_loading and str(text or "").strip():
            self.loading_status_lbl.setText(str(text).strip()[:240])

    def _sync_loading_skeleton_view(self) -> None:
        dlg = self._embedded
        if dlg is None:
            if self._sniff_loading:
                self.empty_guidance.hide()
                self.loading_skeleton.show()
            else:
                self.loading_skeleton.hide()
                self.empty_guidance.show()
            return
        rstack = getattr(dlg, "result_stack", None)
        model = getattr(dlg, "model", None)
        has_vis = bool(model is not None and len(getattr(model, "visible", ())) > 0)
        if isinstance(rstack, QStackedWidget):
            if rstack.indexOf(self.loading_skeleton) < 0:
                self._container_lay.removeWidget(self.loading_skeleton)
                rstack.addWidget(self.loading_skeleton)
            if self._sniff_loading and not has_vis:
                rstack.setCurrentWidget(self.loading_skeleton)
            else:
                target_w = getattr(dlg, "table", None) if has_vis else getattr(dlg, "empty_label", None)
                if target_w is not None:
                    rstack.setCurrentWidget(target_w)

    def _install_panel_hooks(self, panel: QWidget) -> None:
        model = getattr(panel, "model", None)
        if model is not None and not getattr(model, "_s16_filter_wrapped", False):
            orig_filtered = model._filtered
            orig_data = model.data

            def _filtered_with_sniff_filters():
                rows = orig_filtered()
                if self._type_filter == "hls":
                    rows = tuple(c for c in rows if getattr(c, "kind", "") in ("hls", "dash"))
                elif self._type_filter != "all":
                    rows = tuple(c for c in rows if getattr(c, "kind", "") == self._type_filter)
                if self._min_height > 0:
                    rows = tuple(c for c in rows if _candidate_height(c) >= self._min_height)
                if self._min_size_bytes > 0:
                    rows = tuple(c for c in rows if _candidate_size_bytes(c) >= self._min_size_bytes)
                return rows

            def _contrast_safe_data(index, role=Qt.DisplayRole):
                val = orig_data(index, role)
                if role == Qt.ForegroundRole and val is not None:
                    col = QColor(val)
                    if col.isValid():
                        safe_hex = _ensure_wcag_fg_multi(
                            col.name(),
                            (studio_theme.token("card"), studio_theme.token("card2")),
                        )
                        return QColor(safe_hex)
                return val

            model._filtered = _filtered_with_sniff_filters
            model.data = _contrast_safe_data
            model._s16_filter_wrapped = True
            model.checked_changed.connect(self._sync_selection_counter)
            model.modelReset.connect(self._sync_selection_counter)
            model.modelReset.connect(self._sync_loading_skeleton_view)

        if not getattr(panel, "_s07_refresh_wrapped", False):
            orig_refresh = getattr(panel, "_refresh_results", None)
            if callable(orig_refresh):
                def _wrapped_refresh_results():
                    orig_refresh()
                    self._sync_loading_skeleton_view()

                panel._refresh_results = _wrapped_refresh_results
                panel._s07_refresh_wrapped = True

        ctrl = getattr(panel, "controller", None)
        if ctrl is not None and not getattr(panel, "_s07_ctrl_hooked", False):
            if hasattr(ctrl, "busy_changed"):
                ctrl.busy_changed.connect(self._on_panel_busy_changed)
            if hasattr(ctrl, "status_changed"):
                ctrl.status_changed.connect(self._on_panel_status_changed)
            if hasattr(ctrl, "candidates_changed"):
                ctrl.candidates_changed.connect(lambda _c: self._sync_loading_skeleton_view())
            panel._s07_ctrl_hooked = True

        prog = getattr(panel, "progress", None)
        if prog is not None:
            prog.hide()

        combo = getattr(panel, "kind_filter", None)
        if combo is not None:
            def _on_combo_changed(_idx: int = 0) -> None:
                if self._syncing_filters:
                    return
                val = str(combo.currentData() or "")
                mapped = "all" if not val else ("hls" if val in ("hls", "dash") else (val if val in self._type_chip_buttons else "all"))
                self._type_filter = mapped
                for k, btn in self._type_chip_buttons.items():
                    btn.setChecked(k == mapped)
                if mapped != "video":
                    self.btn_quick_video.setChecked(False)
                if mapped != "audio":
                    self.btn_quick_audio.setChecked(False)
                self._sync_selection_counter()

            combo.currentIndexChanged.connect(_on_combo_changed)

    def set_bridge_status(self, port: int, *, active: bool = True) -> None:
        if int(port or 0) > 0 and active:
            self.bridge_badge.set_badge(f"扩展端口 {port}", "ok")
        else:
            self.bridge_badge.set_badge("扩展未连接", "warn")

    def _scrape_current_page(self) -> None:
        dlg = self._embedded
        edit = (getattr(dlg, "url_edit", None) or getattr(dlg, "url_input", None)) if dlg is not None else None
        raw = str(edit.text() if edit is not None else "").strip()
        if not raw:
            self._host.toast_requested.emit("打开网页后可提取分享链接")
            return
        self.scrape_web_requested.emit(raw)

    def _send_to_queue_fallback(self) -> None:
        dlg = self._embedded
        edit = (getattr(dlg, "url_edit", None) or getattr(dlg, "url_input", None)) if dlg is not None else None
        raw = str(edit.text() if edit is not None else "").strip()
        if not raw:
            self._host.toast_requested.emit("输入网址后可直接下载")
            return
        added, dup, errs = self._host.admit_text(raw)
        if added:
            self._host.toast_requested.emit("已加入下载")
            self.submitted.emit()
        elif dup:
            self._host.toast_requested.emit("该链接已在队列中")
        elif errs:
            self._host.toast_requested.emit(errs[0])

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._built:
            self.ensure_initialized()
        elif self._proxy_dirty:
            self.refresh_proxy()

    def ensure_initialized(self) -> None:
        if self._built:
            return
        self._built = True
        self._proxy_dirty = False
        try:
            from ..media_capture_dialog import MediaCapturePanel

            self._proxy = self._host.s.proxy_for("sites")
            panel = MediaCapturePanel(
                self, initial_url="", proxy=self._proxy, embedded_in_sniff=True
            )
            panel.download_requested.connect(self._on_download_requested)
            panel.platform_requested.connect(self.route_platform_url.emit)
            if hasattr(panel, "browser_download_requested"):
                panel.browser_download_requested.connect(self._on_browser_download_takeover)
            self._install_panel_hooks(panel)
            self.empty_guidance.hide()
            self.loading_skeleton.hide()
            self._container_lay.addWidget(panel, 1)
            panel.show()
            self._embedded = panel
            self._sync_loading_skeleton_view()
            if not self._sniff_loading:
                self.status_badge.set_badge("浏览器已打开", "ok")
                self.status_badge.show()
            self.apply_theme()
            self._sync_selection_counter()
        except Exception as exc:
            self.empty_guidance.title_lbl.setText("嗅探组件不可用")
            self._placeholder.setText(f"浏览器启动失败：{exc}。可尝试直接下载或提取网页分享。")
            self.empty_guidance.show()
            self.status_badge.set_badge("不可用", "warn")
            self.status_badge.show()

    def _copy_active_pwd(self) -> None:
        if not self._active_pwd:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._active_pwd)
        self._host.toast_requested.emit(f"已复制提取码：{self._active_pwd}")

    def open_url(self, url: str, password: str = "") -> None:
        """Open a webpage in the embedded browser so the user can trigger free download takeover."""
        pwd = (password or "").strip()
        self._active_pwd = pwd
        if pwd:
            self.pwd_bar_lbl.setText(f"提取码：{pwd}。点击网页的普通下载按钮可转入传输。")
            self.pwd_bar.show()
        else:
            self.pwd_bar.hide()
        self.ensure_initialized()
        dlg = self._embedded
        target = str(url or "").strip()
        if dlg is None or not target:
            return
        try:
            edit = getattr(dlg, "url_edit", None) or getattr(dlg, "url_input", None)
            if edit is not None:
                edit.setText(target)
            if getattr(dlg, "_browser_supported", False) and hasattr(dlg, "open_in_browser"):
                dlg.open_in_browser()
            else:
                if hasattr(dlg, "browser_toggle") and dlg.browser_toggle.isEnabled():
                    dlg.browser_toggle.setChecked(True)
                for meth in ("open_in_browser", "_start_analysis", "start_analysis"):
                    fn = getattr(dlg, meth, None)
                    if callable(fn):
                        fn()
                        break
        except Exception as exc:
            self._host.toast_requested.emit(f"打开网页失败：{exc}。可尝试直接下载。")

    def _on_browser_download_takeover(self, payload: dict) -> None:
        """Intercept a browser-triggered free download and hand it to the transfer queue."""
        if not isinstance(payload, dict):
            return
        url = str(payload.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return
        from ...core.media_admission import create_media_spec
        from ...core.media_discovery import MediaCandidate
        from ...core.models import TaskOptions
        from ...core.takeover_store import save_takeover_secrets

        fname = str(payload.get("filename") or "").strip()
        mime = str(payload.get("mime") or "").strip()
        referer = str(payload.get("referer") or "").strip()
        cookie = str(payload.get("cookie") or "").strip()
        ua = str(payload.get("user_agent") or "").strip()
        total_b = int(payload.get("total_bytes") or 0) or None
        takeover_headers: dict[str, str] = {}
        secret_headers: dict[str, str] = {}
        if referer:
            takeover_headers["Referer"] = referer
        if cookie:
            takeover_headers["Cookie"] = cookie
            secret_headers["Cookie"] = cookie
        if ua:
            takeover_headers["User-Agent"] = ua
        takeover_token = save_takeover_secrets(secret_headers) if secret_headers else ""
        cand = MediaCandidate(
            url=url,
            kind="document" if not mime.startswith(("video/", "audio/", "image/")) else mime.split("/", 1)[0],
            mime=mime,
            title=fname or "浏览器接管下载",
            size_bytes=total_b,
            source_url=referer,
            evidence=("browser-download-takeover",),
        )
        opts = TaskOptions(
            images=True,
            videos=True,
            audios=True,
            documents=True,
            captions=False,
            chunks=4,
            max_height=0,
            max_file_mb=self._host.s.file_size_cap(),
            min_free_mb=int(self._host.s.reserve_gb() * 1024),
        )
        eff_proxy = self._host.s.proxy_for("sites") if self._proxy is None else self._proxy
        try:
            spec = create_media_spec(cand, self._host.s.out_dir, selected=True, options=opts, proxy=eff_proxy)
            spec.options.media = dict(spec.options.media or {})
            bt_payload: dict[str, object] = {
                "url": url,
                "filename": fname,
                "headers": takeover_headers,
                "total_bytes": total_b or 0,
                "auto_categorize": True,
            }
            if takeover_token:
                bt_payload["takeover_token"] = takeover_token
            spec.options.media["browser_takeover"] = bt_payload
            res = self._host.sched.admit(spec, intent_id="studio:takeover")
            self.browser_download_taken.emit(payload)
            if res.created:
                self._host._tasks_dirty = True
                self._host.tasks_updated.emit()
                ck_hint = "，已使用当前登录会话" if cookie else ""
                self._host.toast_requested.emit(f"已加入下载：{fname or url[:48]}{ck_hint}")
                self.submitted.emit()
            else:
                self._host.toast_requested.emit(f"该下载已在队列中：{fname or url[:48]}")
        except Exception as exc:
            self._host.toast_requested.emit(f"接管下载失败：{exc}。可尝试直接下载。")

    def refresh_proxy(self) -> None:
        """Rebuild embedded sniff session when sites proxy settings change and session is idle."""
        new_proxy = self._host.s.proxy_for("sites")
        if not self._built or self._embedded is None:
            self._proxy = new_proxy
            self._proxy_dirty = False
            return
        if new_proxy == self._proxy and not self._proxy_dirty:
            return
        busy = bool(getattr(self._embedded, "busy", False) or getattr(self._embedded, "_busy", False))
        browser = getattr(self._embedded, "_browser", None)
        recording = bool(getattr(browser, "recording", False)) if browser is not None else False
        if busy or recording:
            self._proxy_dirty = True
            self._host.toast_requested.emit("当前分析或录制结束后切换代理")
            return
        self.shutdown()
        self._built = False
        self._proxy_dirty = False
        self.ensure_initialized()

    def _on_download_requested(self, candidates) -> None:
        from ...core.media_admission import create_media_spec
        from ...core.media_discovery import MediaCandidate
        from ...core.models import TaskOptions

        items = [c for c in (candidates or ()) if isinstance(c, MediaCandidate)]
        if not items:
            return
        opts = TaskOptions(
            images=bool(self._host.s.images),
            videos=bool(self._host.s.videos),
            audios=bool(self._host.s.audios),
            documents=bool(self._host.s.documents),
            captions=bool(self._host.s.captions),
            max_height=self._host.s.max_height_for("sites"),
            max_file_mb=self._host.s.file_size_cap(),
            min_free_mb=int(self._host.s.reserve_gb() * 1024),
        )
        added, dup = 0, 0
        errs: list[str] = []
        for c in items:
            try:
                spec = create_media_spec(c, self._host.s.out_dir, selected=True, options=opts, proxy=self._proxy)
                res = self._host.sched.admit(spec, intent_id="studio:sniff")
                if res.created:
                    added += 1
                else:
                    dup += 1
            except Exception as exc:
                errs.append(str(exc))
                continue
        if added:
            self._host._tasks_dirty = True
            self._host.tasks_updated.emit()
            self._host.toast_requested.emit(f"已加入下载：{added} 个媒体流" + (f"（{dup} 个重复）" if dup else ""))
            self.submitted.emit()
        elif dup:
            self._host.toast_requested.emit("所选嗅探资源已在队列中")
        elif errs:
            self._host.toast_requested.emit(f"嗅探提交失败：{errs[0]}")

    def shutdown(self) -> None:
        self._sniff_loading = False
        self.loading_pulse.set_loading(False)
        self.loading_banner.hide()
        dlg = self._embedded
        self._embedded = None
        if dlg is not None:
            rstack = getattr(dlg, "result_stack", None)
            if isinstance(rstack, QStackedWidget) and rstack.indexOf(self.loading_skeleton) >= 0:
                self.loading_skeleton.hide()
                rstack.removeWidget(self.loading_skeleton)
                self.loading_skeleton.setParent(self._container)
                self._container_lay.insertWidget(0, self.loading_skeleton, 1)
            for name in ("close_capture", "_shutdown", "shutdown"):
                fn = getattr(dlg, name, None)
                if callable(fn):
                    try:
                        fn()
                        break
                    except Exception:
                        pass
            try:
                self._container_lay.removeWidget(dlg)
                dlg.hide()
                dlg.setParent(None)
                dlg.deleteLater()
            except Exception:
                pass
            self.empty_guidance.title_lbl.setText("准备嗅探网页媒体")
            self._placeholder.setText(
                "粘贴网页链接后点击「分析页面」，或开启浏览器嗅探播放视频；也可点击右上角「提取网页分享…」批量抓取网盘链接。"
            )
            self.empty_guidance.show()
            self.status_badge.set_badge("尚未启动", "muted")
            self.status_badge.hide()
            self._sync_selection_counter()


SniffPage = SniffStudioPage

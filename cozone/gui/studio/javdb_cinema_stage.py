"""Isolated JavDB Cinema poster wall stage with RAM-only poster cache and local rating parser.

Privacy & architecture invariants:
- Zero QtWebEngine imports (works identically in Full and Lite builds).
- Strictly RAM-only poster cache (_PosterCache(disk_dir=None, max_items=240)); never touches disk.
- _JavdbPosterDelegate parses score badges locally from item.remarks only; never invokes
  cozone.core.cinema_metadata.resolve_rating_badge or public Cinema stores.
- Honest full-stream vs preview-only separation: detail_has_full is never True unless the detail
  result says has_full_stream, even if preview trailers are available.  Playback controls live in the
  detail panel and the player window; the wall only tracks which title is open.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
import re
import weakref

from PySide6.QtCore import (
    QAbstractAnimation,
    QEvent,
    QModelIndex,
    QObject,
    QPoint,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    SIGNAL,
    Signal,
)
import shiboken6
from PySide6.QtGui import QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QBoxLayout,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_models import CinemaItem
from ...core.javdb_models import (
    JAVDB_CATEGORIES,
    JavdbCatalogResult,
    JavdbDetailResult,
    JavdbPageState,
    access_state_ui_spec,
    state_label,
)
from ...core.javdb_session import redact_sensitive_text
from ...core.search_history_store import EphemeralSearchHistory
from ..qthreads import FnWorker, disconnect_all, release
from .cinema_poster_wall import (
    _CARD_H,
    _CARD_W,
    _POSTER_DRAW_H,
    _POSTER_DRAW_W,
    CinemaPosterWall,
    _CinemaGridModel,
    _CinemaPosterDelegate,
    _PosterCache,
    _PosterPaintMeta,
    _scale_crop_qimage,
)
from .db_detail_sections import ensure_wcag_fg
from .motion import ShimmerSkeleton, bind_frame_clock, motion_enabled, window_frame_clock
from .search_history_bar import SearchHistoryBar
from .theme import mono_font, studio_theme
from .widgets import EmptyState, FlowLayout

_MAX_CONCURRENT_POSTERS = 6
_MIN_STAGE_W = 400            # two poster columns plus the scroll bar
_SEARCH_MIN_W = 240
_SEARCH_MAX_W = 380
_VIDEO_ID_RE = re.compile(r"/v/([A-Za-z0-9]{1,64})(?=[/?#]|$)")


def _item_id(item: CinemaItem | None) -> str:
    """Movie id of a real catalog item (``""`` for skeletons and items without one)."""
    if item is None or item.key == "__skeleton__":
        return ""
    vid = str(item.vod_id or "").strip()
    if vid:
        return vid
    m = _VIDEO_ID_RE.search(str(item.detail_url or ""))
    return m.group(1) if m else ""


_LOGIN_CTA_STATES: frozenset[JavdbPageState] = frozenset(
    {
        JavdbPageState.UNAUTHENTICATED,
        JavdbPageState.SESSION_EXPIRED,
        JavdbPageState.AGE_GATE_REQUIRED,
        JavdbPageState.HUMAN_CHALLENGE_REQUIRED,
        JavdbPageState.REGION_BLOCKED,
        JavdbPageState.PERMISSION_DENIED,
    }
)

_STATE_LOOKUP: dict[str, JavdbPageState] = {
    key: member
    for member in JavdbPageState
    for key in (member.value.lower(), member.name.lower())
}

_PURE_RATING_RE = re.compile(r"^\s*(\d(?:\.\d{1,2})?|10(?:\.0{1,2})?)\s*$")
_LOCAL_RATING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[★⭐☆]\s*(\d(?:\.\d{1,2})?|10(?:\.0{1,2})?)(?![\d.])"),
    re.compile(r"(?<![\d.-])(\d(?:\.\d{1,2})?|10(?:\.0{1,2})?)\s*分(?!钟|鐘)"),
    re.compile(r"(?:评分|評分|score|rating)\s*[:：]?\s*(\d(?:\.\d{1,2})?|10(?:\.0{1,2})?)(?![\d.])", re.I),
)


def _format_score(raw_num: str) -> str:
    try:
        val = float(raw_num)
    except ValueError:
        return ""
    if not (0.0 < val <= 10.0):
        return ""
    formatted = f"{val:.2f}"
    return formatted[:-1] if formatted.endswith("0") else formatted


def _extract_local_rating(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    for pattern in _LOCAL_RATING_PATTERNS:
        m = pattern.search(raw)
        if m:
            score = _format_score(m.group(1))
            if score:
                return score
    return ""


def _extract_javdb_item_rating(it: CinemaItem) -> str:
    """Resolve score badge strictly from local item fields once at model ingestion time."""
    direct = str(getattr(it, "rating", "") or "").strip()
    if direct:
        m = _PURE_RATING_RE.match(direct)
        if m:
            score = _format_score(m.group(1))
            if score:
                return score
        parsed = _extract_local_rating(direct)
        if parsed:
            return parsed
    return _extract_local_rating(getattr(it, "remarks", ""))


class _JavdbPosterDelegate(_CinemaPosterDelegate):
    """Privacy-isolated poster delegate that resolves ratings strictly from local item fields."""

    def __init__(
        self,
        cache: _PosterCache,
        request_poster_fn: Callable[[str], None],
        watchlist_keys_fn: Callable[[], set[str]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(cache, request_poster_fn, watchlist_keys_fn, parent, rating_lookup_fn=None)
        self.current_id = ""  # the title open in the detail panel
        self._item_id_cache: dict[str, str] = {}

    def _cached_item_id(self, it: CinemaItem | None) -> str:
        if it is None or it.key == "__skeleton__":
            return ""
        vid = it.vod_id
        if vid:
            return vid.strip()
        cached = self._item_id_cache.get(it.key)
        if cached is not None:
            return cached
        resolved = _item_id(it)
        if len(self._item_id_cache) >= 4096:
            self._item_id_cache.clear()
        self._item_id_cache[it.key] = resolved
        return resolved

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802
        super().paint(painter, option, index)
        if not self.current_id or self._cached_item_id(index.data(_CinemaGridModel.ITEM_ROLE)) != self.current_id:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(studio_theme.color("accent"), 2.0))
        painter.drawRoundedRect(QRectF(option.rect.adjusted(4, 4, -4, -4)), 14.0, 14.0)
        painter.restore()

    def _resolve_rating(self, it: CinemaItem, meta: _PosterPaintMeta | None = None) -> str:
        if meta is not None:
            return super()._resolve_rating(it, meta)
        cached = super()._resolve_rating(it, None)
        if cached:
            return cached
        return _extract_javdb_item_rating(it)


class _FillPosterListView(CinemaPosterWall):
    """Spread the spare width over the columns with native QListView viewport virtualization."""

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        base = _CARD_W + 6
        vp = self.viewport()
        vp_w = vp.width() if vp is not None and vp.width() > 0 else event.size().width()
        avail = max(base, vp_w - 2)
        cell = max(base, avail // max(1, avail // base))
        if self.gridSize().width() != cell:
            self.setGridSize(QSize(cell, _CARD_H + 6))


class _JavdbPosterShimmerSkeleton(ShimmerSkeleton):
    """Responsive animated poster-grid loading skeleton (0% idle CPU when hidden)."""

    def __init__(self, parent: QWidget | None = None, *, rows: int = 3) -> None:
        super().__init__(parent, rows=rows, card_height=58)
        self.setObjectName("javdbLoadingSkeleton")
        self.setMinimumHeight(180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def is_animating(self) -> bool:
        clock_active = bool(self._clock_binding is not None and self._clock_binding.active)
        anim_running = bool(self._anim.state() == QAbstractAnimation.Running)
        return clock_active or anim_running

    def shutdown(self) -> None:
        binding = getattr(self, "_clock_binding", None)
        if binding is not None:
            try:
                binding.close()
            except Exception:
                pass
            self._clock_binding = None
        try:
            if self._anim.state() == QAbstractAnimation.Running:
                self._anim.stop()
        except RuntimeError:
            pass
        self.hide()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w = self.width()
        h = self.height()
        if w < 120 or h < 80:
            return
        base = _CARD_W + 6
        avail = max(base, w - 8)
        cols = max(2 if w >= 360 else 1, avail // base)
        cell_w = max(140, avail // cols)
        card_w = min(float(_POSTER_DRAW_W), max(120.0, float(cell_w - 16)))
        poster_h = max(140.0, round(card_w * (float(_POSTER_DRAW_H) / float(_POSTER_DRAW_W))))
        row_h = poster_h + 54.0
        vis_rows = max(1, min(self._rows, int((h + row_h - 1) // max(1.0, row_h))))

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        poster_col = studio_theme.color("card2")
        bar_col = studio_theme.color("card2")
        border_col = studio_theme.color("border")
        hi_col = QColor(studio_theme.color("text" if studio_theme.is_dark else "surface"))
        hi_col.setAlpha(24 if studio_theme.is_dark else 118)
        animate_shimmer = motion_enabled(self)

        for r in range(vis_rows):
            top_y = 6.0 + r * row_h
            if top_y > h:
                break
            for c in range(cols):
                left_x = 4.0 + c * cell_w + max(0.0, (cell_w - card_w) * 0.5)
                poster_r = QRectF(left_x, top_y, card_w, poster_h).adjusted(0.5, 0.5, -0.5, -0.5)
                t1_w = card_w * (0.84 - ((r + c) % 3) * 0.08)
                t2_w = card_w * (0.50 + ((r + c) % 2) * 0.14)
                t1_r = QRectF(left_x + 2.0, poster_r.bottom() + 9.0, t1_w, 12.0)
                t2_r = QRectF(left_x + 2.0, t1_r.bottom() + 7.0, t2_w, 9.5)

                p.setBrush(poster_col)
                p.setPen(QPen(border_col, 1.0))
                p.drawRoundedRect(poster_r, 10.0, 10.0)

                p.setPen(Qt.NoPen)
                p.setBrush(bar_col)
                p.drawRoundedRect(t1_r, 4.5, 4.5)
                p.drawRoundedRect(t2_r, 4.5, 4.5)

                if animate_shimmer:
                    cx = poster_r.left() + self._phase * poster_r.width()
                    span = max(56.0, poster_r.width() * 0.36)
                    grad = QLinearGradient(cx - span, 0.0, cx + span, 0.0)
                    trans = QColor(hi_col)
                    trans.setAlpha(0)
                    grad.setColorAt(0.0, trans)
                    grad.setColorAt(0.5, hi_col)
                    grad.setColorAt(1.0, trans)
                    p.setBrush(grad)
                    p.drawRoundedRect(poster_r, 10.0, 10.0)
                    p.drawRoundedRect(t1_r, 4.5, 4.5)
                    p.drawRoundedRect(t2_r, 4.5, 4.5)

        p.end()


class _LoadingPulseStrip(QWidget):
    """Slim 3px animated loading bar that ticks strictly while visible (0% idle CPU when hidden)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("javdbRefreshPulse")
        self.setFixedHeight(3)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._phase = -0.35
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(1200)
        self._anim.setStartValue(-0.35)
        self._anim.setEndValue(1.35)
        self._anim.setLoopCount(-1)
        self._anim.valueChanged.connect(self._on_anim_tick)
        self._clock_binding = None

    def is_animating(self) -> bool:
        clock_active = bool(self._clock_binding is not None and self._clock_binding.active)
        return clock_active or (self._anim.state() == QAbstractAnimation.Running)

    def _on_anim_tick(self, val) -> None:
        if not motion_enabled(self):
            if self._anim.state() == QAbstractAnimation.Running:
                self._anim.stop()
            return
        self._phase = float(val)
        self.update()

    def _on_frame_tick(self, now: float) -> None:
        if not self.isVisible() or not motion_enabled(self):
            if self._clock_binding is not None:
                self._clock_binding.set_active(False)
            return
        self._phase = -0.35 + ((now / 1.20) % 1.0) * 1.70
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not motion_enabled(self):
            self._stop_motion()
            return
        if window_frame_clock(self) is not None:
            if self._anim.state() == QAbstractAnimation.Running:
                self._anim.stop()
            if self._clock_binding is None:
                self._clock_binding = bind_frame_clock(self, self._on_frame_tick)
            self._clock_binding.set_active(True)
        else:
            if self._clock_binding is not None:
                self._clock_binding.set_active(False)
            if self._anim.state() != QAbstractAnimation.Running:
                self._anim.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_motion()
        super().hideEvent(event)

    def _stop_motion(self) -> None:
        if self._clock_binding is not None:
            self._clock_binding.set_active(False)
        if self._anim.state() == QAbstractAnimation.Running:
            self._anim.stop()

    def shutdown(self) -> None:
        self._stop_motion()
        if self._clock_binding is not None:
            try:
                self._clock_binding.close()
            except Exception:
                pass
            self._clock_binding = None
        self.hide()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w = float(self.width())
        h = float(self.height())
        if w <= 4.0 or h <= 0.5:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        track = studio_theme.color("card2")
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(0.0, 0.0, w, h), 1.5, 1.5)
        accent = studio_theme.color("accent")
        cx = (self._phase if motion_enabled(self) else 0.5) * w
        span = max(48.0, w * 0.24)
        grad = QLinearGradient(cx - span, 0.0, cx + span, 0.0)
        trans = QColor(accent)
        trans.setAlpha(0)
        grad.setColorAt(0.0, trans)
        grad.setColorAt(0.5, accent)
        grad.setColorAt(1.0, trans)
        p.setBrush(grad)
        p.drawRoundedRect(QRectF(0.0, 0.0, w, h), 1.5, 1.5)
        p.end()


class _InlineRefreshBar(QFrame):
    """Subtle animated refresh indicator shown above existing posters during background/manual refresh."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("javdbRefreshBar")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 2)
        lay.setSpacing(3)
        self.pulse = _LoadingPulseStrip(self)
        self.label = QLabel("", self)
        self.label.setObjectName("javdbRefreshLabel")
        self.label.setTextFormat(Qt.PlainText)
        self.label.setMinimumWidth(0)
        self.label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        lay.addWidget(self.pulse)
        lay.addWidget(self.label)
        self.hide()

    def set_active(self, active: bool, message: str = "") -> None:
        if active:
            self.label.setText(redact_sensitive_text(str(message or "").strip()) or "正在刷新目录…")
            self.show()
        else:
            self.hide()

    def apply_theme(self) -> None:
        muted = ensure_wcag_fg(studio_theme.token("muted"), studio_theme.token("bg"))
        self.setStyleSheet("QFrame#javdbRefreshBar { background: transparent; border: none; }")
        self.label.setStyleSheet(f"QLabel#javdbRefreshLabel {{ color: {muted}; background: transparent; }}")
        self.pulse.update()

    def shutdown(self) -> None:
        self.pulse.shutdown()
        self.hide()


class JavdbCinemaStage(QWidget):
    """Cinema poster-wall stage for browsing JavDB catalogs and launching honest playback."""

    category_selected = Signal(str)
    search_submitted = Signal(str)
    page_requested = Signal(int)
    item_selected = Signal(object)  # CinemaItem
    play_requested = Signal(object, object, object, bool)  # (item, route, episode, is_preview)
    open_web_detail_requested = Signal(str)
    login_requested = Signal()
    retry_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        poster_fetcher: Callable[[str], bytes] | None = None,
    ) -> None:
        super().__init__(parent)
        self._poster_fetcher: Callable[[str], bytes] | None = poster_fetcher
        self._poster_cache = _PosterCache(disk_dir=None, max_items=240)
        self._poster_workers: list[FnWorker] = []
        poster_workers = self._poster_workers

        def _cleanup_posters_on_destroy(*_args) -> None:
            active = list(poster_workers)
            poster_workers.clear()
            for wk in active:
                if wk is None:
                    continue
                try:
                    wk.cancel()
                except (RuntimeError, AttributeError):
                    pass
                disconnect_all(wk.done)
                release(wk)

        try:
            self.destroyed.connect(_cleanup_posters_on_destroy)
        except (AttributeError, RuntimeError, TypeError):
            pass
        self._poster_inflight: set[str] = set()
        self._poster_queue: deque[str] = deque()
        self._poster_queued_set: set[str] = set()
        self._poster_gen = 0
        self._req_gen: int = 0
        self._shut = False
        self._theme_connected = False
        self._theme_unbind: Callable[[], None] | None = None

        self._current_category = JAVDB_CATEGORIES[0].id if JAVDB_CATEGORIES else "home"
        self._current_keyword = ""
        self._search_history = EphemeralSearchHistory(max_items=8)
        self._current_page = 1
        self._has_next_page = False
        self._loading = False
        self._empty_primary_mode = "retry"

        self._selected_item: CinemaItem | None = None
        self._detail_has_full = False
        self._detail_has_preview = False
        self._current_id = ""
        self._anchor: tuple[int, int] | None = None  # (row, its top relative to the viewport)
        self._anchor_pending = False
        self._category_buttons: dict[str, QPushButton] = {}

        self._build_ui()
        self._bind_theme()
        self._apply_styles()

    # ------------------------------------------------------------------ UI Construction
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # Row 1: category pills + search capsule; narrow walls stack them (pills wrap, search below)
        self._top_row = QWidget(self)
        self._top_lay = QBoxLayout(QBoxLayout.LeftToRight, self._top_row)
        self._top_lay.setContentsMargins(0, 0, 0, 0)
        self._top_lay.setSpacing(8)
        self._pills = QWidget(self._top_row)
        pills_policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        pills_policy.setHeightForWidth(True)
        self._pills.setSizePolicy(pills_policy)
        pills_lay = FlowLayout(self._pills, spacing=6)

        self._category_group = QButtonGroup(self)
        self._category_group.setExclusive(True)
        for cat in JAVDB_CATEGORIES:
            btn = QPushButton(cat.name, self._pills)
            btn.setProperty("pill", True)
            btn.setCheckable(True)
            btn.setChecked(cat.id == self._current_category)
            btn.setAutoDefault(False)
            btn.setFixedHeight(30)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, cid=cat.id: self._on_category_clicked(cid))
            self._category_group.addButton(btn)
            self._category_buttons[cat.id] = btn
            pills_lay.addWidget(btn)
        self._top_lay.addWidget(self._pills, 1)

        self._search_box = QFrame(self)
        self._search_box.setObjectName("cinemaSearchBox")
        self._search_box.setFixedHeight(34)
        self._search_box.setMinimumWidth(_SEARCH_MIN_W)
        self._search_box.setMaximumWidth(_SEARCH_MAX_W)
        search_lay = QHBoxLayout(self._search_box)
        search_lay.setContentsMargins(2, 2, 2, 2)
        search_lay.setSpacing(2)

        self.search_input = QLineEdit(self._search_box)
        self.search_input.setObjectName("javdbSearchInput")
        self.search_input.setPlaceholderText("")
        self.search_input.setAccessibleName("搜索番号、片名或演员")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setFixedHeight(30)
        self.search_input.setMinimumWidth(160)
        self.search_input.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0 4px 0 6px; }")
        self._search_action = self.search_input.addAction(
            studio_theme.icon("search", "subtle", 14),
            QLineEdit.LeadingPosition,
        )
        self.search_input.returnPressed.connect(self._on_search_triggered)
        search_lay.addWidget(self.search_input, 1)

        self._search_btn = QPushButton("搜索", self._search_box)
        self._search_btn.setProperty("tier", "primary")
        self._search_btn.setAutoDefault(False)
        self._search_btn.setFixedSize(60, 28)
        self._search_btn.setCursor(Qt.PointingHandCursor)
        self._search_btn.clicked.connect(self._on_search_triggered)
        search_lay.addWidget(self._search_btn)

        self._top_lay.addWidget(self._search_box, 0, Qt.AlignTop)
        root.addWidget(self._top_row)

        self.search_history_bar = SearchHistoryBar(
            self,
            label_text="本次搜索：",
            max_visible=6,
            compact=True,
        )
        self.search_history_bar.bind_callbacks(
            load_fn=lambda: self._search_history.list_recent(limit=6),
            on_select=self._on_search_history_selected,
            remove_fn=self._remove_search_history,
            clear_fn=self._clear_search_history,
        )
        root.addWidget(self.search_history_bar)

        # Hidden compatibility status sink (eliminates redundant stacked text strip)
        self._status_lbl = QLabel("就绪 · 点击刷新或选择分类加载目录", self)
        self._status_lbl.setTextFormat(Qt.PlainText)
        self._status_lbl.setProperty("role", "muted")
        self._status_lbl.hide()

        # Row 2 (main body): Stacked EmptyState guidance (Page 0) vs Poster Grid + Capsule Paginator (Page 1)
        self.stage_body_stack = QStackedWidget(self)
        self.stage_body_stack.setObjectName("javdbStageBodyStack")

        # Page 0: Calm centered Studio EmptyState guidance card
        self.empty_state = EmptyState(
            "影片目录",
            "选择分类或搜索影片",
            icon_name="film",
            action_text="重新加载",
            on_action=self._on_empty_primary_action,
            secondary_text="",
            on_secondary=self._on_empty_secondary_action,
            parent=self.stage_body_stack,
        )
        self.empty_state.title_lbl.setTextFormat(Qt.PlainText)
        self.empty_state.sub_lbl.setTextFormat(Qt.PlainText)
        self.empty_state.sub_lbl.setMaximumWidth(520)

        # Compact synchronized state banner embedded cleanly inside Page 0 (no separate top text strip)
        self.stage_banner = QLabel("", self.empty_state)
        self.stage_banner.setObjectName("javdbStageBanner")
        self.stage_banner.setTextFormat(Qt.PlainText)
        self.stage_banner.setWordWrap(True)
        self.stage_banner.setAlignment(Qt.AlignCenter)
        self.stage_banner.setMaximumWidth(540)
        self.stage_banner.setProperty("level", "warn")
        self.stage_banner.hide()
        insert_idx = self.empty_state._layout.indexOf(self.empty_state.sub_lbl) + 1
        if insert_idx <= 0:
            insert_idx = max(0, self.empty_state._layout.count() - 1)
        self.empty_state._layout.insertWidget(insert_idx, self.stage_banner, 0, Qt.AlignCenter)
        self._polish_empty_cta_buttons()

        self.stage_body_stack.addWidget(self.empty_state)

        # Page 1: Scrollable responsive poster grid + sleek centered bottom capsule paginator
        self._grid_page = QWidget(self.stage_body_stack)
        grid_page_lay = QVBoxLayout(self._grid_page)
        grid_page_lay.setContentsMargins(0, 0, 0, 0)
        grid_page_lay.setSpacing(8)

        self._refresh_bar = _InlineRefreshBar(self._grid_page)
        grid_page_lay.addWidget(self._refresh_bar)

        self.grid_model = _CinemaGridModel(self, rating_resolver=_extract_javdb_item_rating)
        self.grid_view = _FillPosterListView(self._grid_page)
        self.grid_view.setObjectName("javdbPosterGrid")
        self.grid_view.setModel(self.grid_model)
        self.grid_view.setViewMode(QListView.IconMode)
        self.grid_view.setResizeMode(QListView.Adjust)
        self.grid_view.setMovement(QListView.Static)
        self.grid_view.setUniformItemSizes(True)
        self.grid_view.setGridSize(QSize(_CARD_W + 6, _CARD_H + 6))
        self.grid_view.setSpacing(4)
        self.grid_view.setMouseTracking(True)
        self.grid_view.setFrameShape(QFrame.NoFrame)
        self.grid_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.grid_view.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.grid_view.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.grid_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.grid_view.setStyleSheet("QListView { background: transparent; border: none; }")

        self.grid_delegate = _JavdbPosterDelegate(
            self._poster_cache,
            self._request_poster,
            lambda: set(),
            self.grid_view,
        )
        self.grid_view.setItemDelegate(self.grid_delegate)
        self.grid_view.clicked.connect(self._on_grid_clicked)
        self.grid_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid_view.customContextMenuRequested.connect(self._on_grid_context_menu)
        self.grid_view.installEventFilter(self)
        self.grid_view.viewport().installEventFilter(self)
        self.grid_view.selectionModel().currentChanged.connect(self._on_grid_current_changed)
        self.grid_view.verticalScrollBar().valueChanged.connect(self._on_scroll_value_changed)
        grid_page_lay.addWidget(self.grid_view, 1)

        # Sleek centered bottom capsule pagination bar
        pager_row = QHBoxLayout()
        pager_row.setContentsMargins(0, 2, 0, 2)
        pager_row.setSpacing(0)
        pager_row.addStretch(1)

        self._pager_capsule = QFrame(self._grid_page)
        self._pager_capsule.setObjectName("javdbPagerCapsule")
        capsule_lay = QHBoxLayout(self._pager_capsule)
        capsule_lay.setContentsMargins(6, 4, 6, 4)
        capsule_lay.setSpacing(6)

        self.prev_page_btn = QPushButton("上一页", self._pager_capsule)
        self.prev_page_btn.setObjectName("javdbPrevPage")
        self.prev_page_btn.setProperty("tier", "ghost")
        self.prev_page_btn.setAutoDefault(False)
        self.prev_page_btn.setFixedHeight(30)
        self.prev_page_btn.setIconSize(QSize(14, 14))
        self.prev_page_btn.setCursor(Qt.PointingHandCursor)
        self.prev_page_btn.setEnabled(False)
        self.prev_page_btn.clicked.connect(self._on_prev_page_clicked)
        self.prev_btn = self.prev_page_btn
        capsule_lay.addWidget(self.prev_page_btn)

        self.page_lbl = QLabel("第 1 页", self._pager_capsule)
        self.page_lbl.setObjectName("javdbPageBadge")
        self.page_lbl.setTextFormat(Qt.PlainText)
        self.page_lbl.setFont(mono_font(9.5, bold=True))
        self.page_lbl.setProperty("mono", True)
        self.page_lbl.setAlignment(Qt.AlignCenter)
        self.page_lbl.setFixedHeight(30)
        self.page_lbl.setMinimumWidth(78)
        self._page_lbl = self.page_lbl
        capsule_lay.addWidget(self.page_lbl)

        self.next_page_btn = QPushButton("下一页", self._pager_capsule)
        self.next_page_btn.setObjectName("javdbNextPage")
        self.next_page_btn.setProperty("tier", "ghost")
        self.next_page_btn.setLayoutDirection(Qt.RightToLeft)
        self.next_page_btn.setAutoDefault(False)
        self.next_page_btn.setFixedHeight(30)
        self.next_page_btn.setIconSize(QSize(14, 14))
        self.next_page_btn.setCursor(Qt.PointingHandCursor)
        self.next_page_btn.setEnabled(False)
        self.next_page_btn.clicked.connect(self._on_next_page_clicked)
        self.next_btn = self.next_page_btn
        capsule_lay.addWidget(self.next_page_btn)

        pager_row.addWidget(self._pager_capsule)
        pager_row.addStretch(1)
        grid_page_lay.addLayout(pager_row)

        self.stage_body_stack.addWidget(self._grid_page)

        # Page 2: Animated poster-grid shimmer loading skeleton (0% idle CPU when hidden)
        self.loading_skeleton = _JavdbPosterShimmerSkeleton(self.stage_body_stack, rows=3)
        self.stage_body_stack.addWidget(self.loading_skeleton)

        self.stage_body_stack.setCurrentIndex(0)
        root.addWidget(self.stage_body_stack, 1)

    def _bind_theme(self) -> None:
        if self._theme_connected:
            return
        self._theme_connected = True
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None or w._shut:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._apply_styles()
            except RuntimeError:
                _unbind()

        self._theme_unbind = _unbind
        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _polish_empty_cta_buttons(self) -> None:
        act = self.empty_state.action_btn
        if act is not None:
            act.setAutoDefault(False)
            act.setFixedHeight(32)
            act.setIconSize(QSize(14, 14))
        sec = self.empty_state.secondary_btn
        if sec is not None:
            sec.setAutoDefault(False)
            sec.setProperty("pill", True)
            sec.setFixedHeight(32)
            sec.setIconSize(QSize(14, 14))

    def _refresh_icons(self) -> None:
        if self._shut:
            return
        self._search_action.setIcon(studio_theme.icon("search", "subtle", 14))
        self.prev_page_btn.setIcon(studio_theme.icon("chevron_left", "text", 14))
        self.next_page_btn.setIcon(studio_theme.icon("chevron_right", "text", 14))
        act = self.empty_state.action_btn
        if act is not None:
            act_icon = "user" if self._empty_primary_mode == "login" else "sync"
            act.setIcon(studio_theme.icon(act_icon, "accent_fg", 14))
        sec = self.empty_state.secondary_btn
        if sec is not None:
            sec.setIcon(studio_theme.icon("sync", "text", 14))

    def _apply_styles(self, *_args) -> None:
        if self._shut:
            return
        try:
            bg = studio_theme.token("bg")
            surface = studio_theme.token("surface")
            border = studio_theme.token("border")
            qss_border = studio_theme.token("qss_border")
            hover = studio_theme.token("hover")
            text = studio_theme.token("text")
            muted = studio_theme.token("muted")
            warn = studio_theme.token("warn")
            warn_bg = studio_theme.token("warn_bg")
            err = studio_theme.token("err")
            err_bg = studio_theme.token("err_bg")
            pri_bg = studio_theme.token("accent")
            pri_fg = ensure_wcag_fg(studio_theme.token("accent_fg"), pri_bg, min_ratio=4.5)
            muted_on_bg = ensure_wcag_fg(muted, bg, min_ratio=4.5)
            text_on_hover = ensure_wcag_fg(text, hover, min_ratio=4.5)
            muted_on_surface = ensure_wcag_fg(muted, surface, min_ratio=4.5)

            self._pills.setStyleSheet(
                'QPushButton[pill="true"] {'
                " background: transparent;"
                f" color: {muted_on_bg};"
                " border: 1px solid transparent;"
                " border-radius: 13px;"
                " padding: 4px 12px;"
                " }"
                'QPushButton[pill="true"]:hover {'
                f" background: {hover};"
                f" color: {text_on_hover};"
                f" border-color: {qss_border};"
                " }"
                'QPushButton[pill="true"]:checked {'
                f" background: {pri_bg};"
                f" color: {pri_fg};"
                f" border-color: {pri_bg};"
                " font-weight: 700;"
                " }"
            )

            level = str(self.stage_banner.property("level") or "warn")
            b_fg = err if level == "err" else warn
            b_bg = err_bg if level == "err" else warn_bg
            banner_text = ensure_wcag_fg(text, b_bg, min_ratio=4.5)
            self.stage_banner.setStyleSheet(
                f"QLabel#javdbStageBanner {{ background: {b_bg}; color: {banner_text}; "
                f"border: 1px solid {border}; border-left: 3px solid {b_fg}; "
                f"border-radius: 10px; padding: 6px 14px; }}"
            )
            self._pager_capsule.setStyleSheet(
                f"QFrame#javdbPagerCapsule {{ background: {surface}; "
                f"border: 1px solid {border}; border-radius: 19px; }}"
            )
            self.page_lbl.setStyleSheet(
                f"QLabel#javdbPageBadge {{ background: transparent; color: {muted_on_surface}; "
                "border: none; padding: 0 10px; }"
            )
            self._status_lbl.setStyleSheet(f"color: {muted_on_bg}; background: transparent;")
            self._refresh_bar.apply_theme()
            self.loading_skeleton.update()
            self._refresh_icons()
            self.grid_view.viewport().update()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ Public API
    def next_request_generation(self) -> int:
        """Increment and return the monotonic catalog request generation token."""
        self._req_gen += 1
        return self._req_gen

    def is_current_generation(self, gen: int) -> bool:
        """Return True iff ``gen`` matches the latest active request generation."""
        try:
            return int(gen) == self._req_gen
        except (TypeError, ValueError):
            return False

    def set_poster_fetcher(self, fetcher: Callable[[str], bytes] | None) -> None:
        """Install or replace the isolated poster byte-fetcher callable."""
        self._poster_fetcher = fetcher
        if fetcher is not None and not self._shut and self.grid_model.rowCount() > 0:
            self.grid_view.viewport().update()

    def set_background_refreshing(self, active: bool, message: str = "") -> None:
        """Show or hide subtle animated refresh indicator while keeping existing items interactive."""
        if self._shut:
            return
        clean_msg = redact_sensitive_text(str(message or "").strip())
        if active and self._real_items():
            self._refresh_bar.set_active(True, clean_msg or "正在刷新目录…")
        else:
            self._refresh_bar.set_active(False)

    def set_loading(self, loading: bool, message: str = "") -> None:
        """Toggle loading shimmer skeleton (when empty) or inline refresh status (when populated)."""
        self._loading = bool(loading)
        self._sync_highlight()
        clean_msg = redact_sensitive_text(str(message or "").strip())
        if self._loading:
            status_msg = clean_msg or "正在加载目录…"
            self._status_lbl.setText(status_msg)
            self.prev_page_btn.setEnabled(False)
            self.next_page_btn.setEnabled(False)
            has_real = bool(self._real_items())
            if not has_real:
                if self.grid_model.rowCount() > 0:
                    self.grid_model.set_items([])
                self._refresh_bar.set_active(False)
                self.stage_body_stack.setCurrentWidget(self.loading_skeleton)
            else:
                self._refresh_bar.set_active(True, status_msg)
                self.stage_body_stack.setCurrentIndex(1)
        else:
            self._refresh_bar.set_active(False)
            has_real = bool(self._real_items())
            if not has_real and self.grid_model.rowCount() > 0:
                self.grid_model.set_items([])
            if clean_msg:
                self._status_lbl.setText(clean_msg)
            self.stage_body_stack.setCurrentIndex(1 if has_real else 0)
            self._sync_pager_ui()

    def apply_catalog_result(
        self,
        result: JavdbCatalogResult,
        *,
        page: int = 1,
        generation: int | None = None,
        preserve_scroll: bool = False,
    ) -> bool:
        """Render catalog items or calm EmptyState guidance; ignores stale responses."""
        if self._shut:
            return False
        if generation is not None and not self.is_current_generation(generation):
            return False

        self._loading = False
        self._refresh_bar.set_active(False)
        self._current_page = max(1, int(page or 1))
        state = _coerce_state(result.state)
        raw_msg = str(result.message or "").strip()

        if self._poster_workers or self._poster_queue:
            self._cancel_poster_workers()

        if state != JavdbPageState.OK:
            self.grid_model.set_items([])
            self._drop_missing_current()
            self._has_next_page = False
            badge_label, _badge_tone, icon_name, calm_subtitle = access_state_ui_spec(state)
            if state in _LOGIN_CTA_STATES:
                self._empty_primary_mode = "login"
                action_text = "登录账号"
                secondary_text = "重新加载"
            else:
                self._empty_primary_mode = "retry"
                action_text = "重新加载"
                secondary_text = ""
            self.empty_state.set_content(
                badge_label,
                calm_subtitle,
                icon_name=icon_name,
                action_text=action_text,
                secondary_text=secondary_text,
            )
            self._polish_empty_cta_buttons()
            banner_msg = redact_sensitive_text(state_label(state, raw_msg))
            self._show_banner(banner_msg, level=_banner_level(state))
            self._status_lbl.setText(banner_msg)
            self.stage_body_stack.setCurrentIndex(0)
            self._sync_pager_ui()
            return True

        items = list(result.items or ())
        self.grid_model.set_items(items)
        self._drop_missing_current()
        self._has_next_page = bool(result.has_next_page)

        if items:
            self.stage_banner.hide()
            self.stage_banner.setText("")
            self._status_lbl.setText(f"已加载 {len(items)} 部影片 · 第 {self._current_page} 页")
            self.stage_body_stack.setCurrentIndex(1)
        else:
            ok_default = state_label(JavdbPageState.OK)
            empty_msg = (
                redact_sensitive_text(raw_msg)
                if raw_msg and raw_msg != ok_default
                else "当前条件下没有影片"
            )
            self._empty_primary_mode = "retry"
            self.empty_state.set_content(
                "暂无匹配影片",
                empty_msg,
                icon_name="inbox",
                action_text="重新加载",
                secondary_text="",
            )
            self._polish_empty_cta_buttons()
            self._show_banner(empty_msg, level="warn")
            self._status_lbl.setText(empty_msg)
            self.stage_body_stack.setCurrentIndex(0)

        self._sync_pager_ui()
        if not preserve_scroll:
            self.grid_view.verticalScrollBar().setValue(0)
        return True

    def apply_detail_result(self, detail: JavdbDetailResult) -> None:
        """Track the resolved title and which streams it has (state only; the panel and player render it)."""
        if detail.item is not None:
            self._selected_item = detail.item
        self._detail_has_full = bool(detail.has_full_stream)
        self._detail_has_preview = bool(
            detail.has_preview_only or any(c.kind == "preview" for c in detail.streams)
        )

    @property
    def detail_has_full(self) -> bool:
        return self._detail_has_full

    @property
    def detail_has_preview(self) -> bool:
        return self._detail_has_preview

    # ------------------------------------------------------------------ Current title / neighbours
    @property
    def current_page(self) -> int:
        return self._current_page

    @property
    def has_next_page(self) -> bool:
        return self._has_next_page

    def item_count(self) -> int:
        """Real catalog items on this page (skeletons excluded)."""
        return len(self._real_items())

    def set_current_item(self, vod_id: str) -> None:
        """Highlight the title open in the detail panel; ``""`` clears it."""
        self._current_id = str(vod_id or "").strip()
        self._sync_highlight()
        row = self._row_of(self._current_id)
        if row >= 0 and not self._loading:
            self.grid_view.setCurrentIndex(self.grid_model.index(row, 0))
        elif not self._current_id:
            self.grid_view.setCurrentIndex(QModelIndex())

    def neighbor(self, vod_id: str, step: int) -> CinemaItem | None:
        """The real item ``step`` places after ``vod_id`` on this page (None past an edge or while loading)."""
        if self._loading:
            return None
        items = [it for it in self._real_items() if _item_id(it)]
        wanted = str(vod_id or "").strip()
        pos = next((i for i, it in enumerate(items) if _item_id(it) == wanted), -1)
        target = pos + int(step)
        return items[target] if pos >= 0 and 0 <= target < len(items) else None

    def ensure_visible(self, vod_id: str) -> bool:
        """Scroll the wall so the title's whole card is in view; False when it is not on this page."""
        row = self._row_of(vod_id)
        if row < 0:
            return False
        self._scroll_to_row(row)
        return True

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        # The top row re-stacks and the grid re-flows, so the wide layout's minimum does not apply.
        return QSize(_MIN_STAGE_W, 180)

    @property
    def _scroll(self) -> QListView:
        """Read-only compatibility alias exposing the native virtualized ``QListView``."""
        return self.grid_view

    def resizeEvent(self, event) -> None:  # noqa: N802
        if (
            not self._anchor_pending
            and self._anchor is None
            and event.oldSize().width() > 0
            and event.oldSize().width() != event.size().width()
            and self.grid_model.rowCount()
        ):
            self._capture_anchor()
        super().resizeEvent(event)
        self._sync_top_row()
        if self._anchor is not None and not self._anchor_pending:
            self._anchor_pending = True
            QTimer.singleShot(0, self, self._restore_anchor)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_top_row()

    def _sync_top_row(self) -> None:
        pills = [b.sizeHint().width() for b in self._category_buttons.values()]
        need = sum(pills) + 6 * max(0, len(pills) - 1) + 8 + _SEARCH_MIN_W
        stacked = self.width() < need
        direction = QBoxLayout.TopToBottom if stacked else QBoxLayout.LeftToRight
        if self._top_lay.direction() != direction:
            self._top_lay.setDirection(direction)
            self._top_lay.setStretch(0, 0 if stacked else 1)
            self._top_lay.setAlignment(self._search_box, Qt.Alignment() if stacked else Qt.AlignTop)
            self._search_box.setMaximumWidth(16777215 if stacked else _SEARCH_MAX_W)

    def _real_items(self) -> list[CinemaItem]:
        return [it for it in self.grid_model.all_items() if it.key != "__skeleton__"]

    def _row_of(self, vod_id: str) -> int:
        wanted = str(vod_id or "").strip()
        if not wanted:
            return -1
        for row in range(self.grid_model.rowCount()):
            if _item_id(self.grid_model.item_at(row)) == wanted:
                return row
        return -1

    def _sync_highlight(self) -> None:
        # nothing is highlighted while a page loads: the old rows are about to go
        self.grid_delegate.current_id = "" if self._loading else self._current_id
        self.grid_view.viewport().update()

    def _drop_missing_current(self) -> None:
        self._anchor = None
        if self._row_of(self._current_id) < 0:
            self._current_id = ""
        self.set_current_item(self._current_id)

    def _row_rect_in_content(self, row: int):
        rect = self.grid_view.visualRect(self.grid_model.index(row, 0))
        return rect.translated(0, self.grid_view.verticalScrollBar().value())

    def _scroll_to_row(self, row: int) -> None:
        idx = self.grid_model.index(row, 0)
        if not idx.isValid():
            return
        rect = self.grid_view.visualRect(idx)
        if not rect.isValid():
            self.grid_view.scrollTo(idx, QListView.EnsureVisible)
            return
        sb = self.grid_view.verticalScrollBar()
        height = self.grid_view.viewport().height()
        if rect.top() < 0 or rect.height() > height:
            sb.setValue(max(0, sb.value() + rect.top() - 6))
        elif rect.bottom() > height:
            sb.setValue(sb.value() + rect.bottom() - height + 6)

    def _on_grid_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if current.isValid() and self.grid_view.hasFocus():
            self._scroll_to_row(current.row())

    # ------------------------------------------------------------------ Scroll anchor on width changes
    def _on_scroll_value_changed(self, _value: int) -> None:
        if not self._anchor_pending:
            self._anchor = None  # the user scrolled: the next width change picks a new anchor

    def _capture_anchor(self) -> None:
        vp_h = self.grid_view.viewport().height()
        if vp_h <= 0:
            return
        rows = range(self.grid_model.rowCount())
        cur = self._row_of(self._current_id)
        for row in ([cur] if cur >= 0 else []) + list(rows):
            rect = self.grid_view.visualRect(self.grid_model.index(row, 0))
            if rect.isValid() and rect.bottom() > 0 and rect.top() < vp_h:
                self._anchor = (row, rect.top())
                return

    def _restore_anchor(self, tries: int = 4) -> None:
        if self._shut or self._anchor is None or self._anchor[0] >= self.grid_model.rowCount():
            self._anchor_pending = False
            return
        row, offset = self._anchor
        self.grid_view.doItemsLayout()
        rect = self.grid_view.visualRect(self.grid_model.index(row, 0))
        height = self.grid_view.viewport().height()
        sb = self.grid_view.verticalScrollBar()
        content_top = rect.top() + sb.value()
        clamped_offset = max(min(offset, height - rect.height()), min(0, -6))
        target = max(0, min(sb.maximum(), content_top - clamped_offset))
        sb.setValue(target)
        if sb.value() != target and tries > 0:
            QTimer.singleShot(0, self, lambda: self._restore_anchor(tries - 1))
            return
        self._anchor_pending = False

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        etype = event.type()
        if obj is self.grid_view.viewport() and etype == QEvent.Resize:
            # a width change picks the anchor; a height change that follows it (the search row
            # re-stacks) only re-applies it
            if not self._anchor_pending:
                width_changed = event.oldSize().width() != event.size().width()
                if width_changed and self._anchor is None and self.grid_model.rowCount():
                    self._capture_anchor()
                if self._anchor is not None:
                    self._anchor_pending = True
                    QTimer.singleShot(0, self, self._restore_anchor)
        elif obj is self.grid_view and etype == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            index = self.grid_view.currentIndex()
            if index.isValid():
                self._on_grid_clicked(index)
            return True
        return super().eventFilter(obj, event)

    def clear_stage(self) -> None:
        """Reset all visible catalog/detail state and drop in-memory poster thumbnails."""
        self._req_gen += 1
        self._cancel_poster_workers()
        self._loading = False
        self._refresh_bar.set_active(False)
        self._current_page = 1
        self._has_next_page = False
        self._current_keyword = ""
        self.search_input.blockSignals(True)
        self.search_input.clear()
        self.search_input.blockSignals(False)

        self.grid_model.set_items([])
        self.stage_banner.hide()
        self.stage_banner.setText("")

        self._empty_primary_mode = "retry"
        self.empty_state.set_content(
            "已清空视图",
            "选择分类或重新加载",
            icon_name="inbox",
            action_text="重新加载",
            secondary_text="",
        )
        self._polish_empty_cta_buttons()
        self._refresh_icons()
        self.stage_body_stack.setCurrentIndex(0)

        self._selected_item = None
        self._detail_has_full = False
        self._detail_has_preview = False
        self._anchor = None
        self.set_current_item("")

        self._status_lbl.setText("已清空视图")
        self._sync_pager_ui()
        self._poster_cache.clear_memory()
        self._search_history.clear()
        self._refresh_search_history_bar()
        self.grid_view.verticalScrollBar().setValue(0)

    def shutdown(self) -> None:
        """Idempotently cancel all poster workers and wipe the RAM-only poster cache."""
        self._shut = True
        self._req_gen += 1
        self._cancel_poster_workers()
        self._refresh_bar.shutdown()
        self.loading_skeleton.shutdown()
        self.grid_view.shutdown()
        if self._theme_connected:
            self._theme_connected = False
            unbind = self._theme_unbind
            self._theme_unbind = None
            if callable(unbind):
                unbind()
        self._poster_cache.clear_memory()
        self._search_history.clear()
        self._refresh_search_history_bar()

    # ------------------------------------------------------------------ Poster Loading (RAM-only, HiDPI)
    def _poster_dpr(self) -> float:
        try:
            if hasattr(self, "devicePixelRatioF"):
                val = float(self.devicePixelRatioF() or 0.0)
                if val > 0.0:
                    return max(1.0, min(3.0, val))
        except RuntimeError:
            pass
        return 1.0

    def _cancel_poster_workers(self) -> None:
        self._poster_gen += 1
        self._poster_queue.clear()
        self._poster_queued_set.clear()
        self._poster_inflight.clear()
        for worker in list(self._poster_workers):
            worker.cancel()
            disconnect_all(worker.done)
            release(worker)
        self._poster_workers.clear()

    def _request_poster(self, url: str) -> None:
        if self._shut or self._poster_fetcher is None:
            return
        clean_url = str(url or "").strip()
        if not clean_url:
            return
        if (
            clean_url in self._poster_inflight
            or clean_url in self._poster_queued_set
            or self._poster_cache.is_failed(clean_url)
        ):
            return
        dpr = self._poster_dpr()
        if self._poster_cache.get(clean_url, dpr=dpr) is not None:
            return
        self._poster_queue.append(clean_url)
        self._poster_queued_set.add(clean_url)
        self._pump_poster_queue()

    def _pump_poster_queue(self) -> None:
        while (
            not self._shut
            and self._poster_fetcher is not None
            and self._poster_queue
            and len(self._poster_workers) < _MAX_CONCURRENT_POSTERS
        ):
            url = self._poster_queue.popleft()
            self._poster_queued_set.discard(url)
            if url in self._poster_inflight or self._poster_cache.is_failed(url):
                continue
            dpr = self._poster_dpr()
            if self._poster_cache.get(url, dpr=dpr) is not None:
                continue

            self._poster_inflight.add(url)
            fetcher = self._poster_fetcher
            tw = max(1, int(round(_POSTER_DRAW_W * dpr)))
            th = max(1, int(round(_POSTER_DRAW_H * dpr)))
            gen = self._poster_gen

            def _work(stop, u: str = url, fn: Callable[[str], bytes] = fetcher, w_px: int = tw, h_px: int = th):
                if stop():
                    return None
                raw = fn(u)
                if stop() or not raw:
                    return None
                img = QImage.fromData(bytes(raw))
                if img.isNull():
                    return None
                # Center-crop & smooth-scale off the UI thread at physical HiDPI resolution
                scaled = _scale_crop_qimage(img, w_px, h_px)
                if scaled.isNull():
                    return None
                if scaled.width() != w_px or scaled.height() != h_px:
                    scaled = scaled.scaled(w_px, h_px, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                if scaled.format() != QImage.Format_ARGB32_Premultiplied:
                    scaled = scaled.convertToFormat(QImage.Format_ARGB32_Premultiplied)
                return scaled

            worker = FnWorker(_work, parent=None, abandon=True)
            self._poster_workers.append(worker)
            QObject.connect(
                worker,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda res, err, wk=worker, u=url, scale=dpr, g=gen: self._on_poster_worker_done(
                    res, err, wk, u, scale, g
                ),
                Qt.QueuedConnection,
            )
            worker.start()

    def _on_poster_worker_done(
        self,
        res: object,
        err: object,
        wk: FnWorker,
        u: str,
        scale: float,
        g: int,
    ) -> None:
        if wk is not None:
            disconnect_all(wk.done)
        release(wk)
        if wk in self._poster_workers:
            self._poster_workers.remove(wk)
        self._poster_inflight.discard(u)
        if not shiboken6.isValid(self) or self._shut or g != self._poster_gen:
            return
        if err is None and isinstance(res, QImage) and not res.isNull():
            pix = QPixmap.fromImage(res)
            pix.setDevicePixelRatio(scale)
            self._poster_cache.put(u, pix, raw_bytes=None)
            self.grid_model.notify_url_loaded(u)
        else:
            self._poster_cache.mark_failed(u)
        self._pump_poster_queue()

    # ------------------------------------------------------------------ Internal Helpers & Slots
    def _show_banner(self, text: str, *, level: str = "warn") -> None:
        self.stage_banner.setProperty("level", level)
        self.stage_banner.setText(text)
        self._apply_styles()
        self.stage_banner.show()

    def _sync_pager_ui(self) -> None:
        self.page_lbl.setText(f"第 {self._current_page} 页")
        self.prev_page_btn.setEnabled(not self._loading and self._current_page > 1)
        self.next_page_btn.setEnabled(not self._loading and self._has_next_page)

    def _on_empty_primary_action(self) -> None:
        if self._empty_primary_mode == "login":
            self.login_requested.emit()
        else:
            self.retry_requested.emit()

    def _on_empty_secondary_action(self) -> None:
        self.retry_requested.emit()

    def _on_category_clicked(self, category_id: str) -> None:
        self._current_category = category_id
        self._current_keyword = ""
        self.search_input.blockSignals(True)
        self.search_input.clear()
        self.search_input.blockSignals(False)
        self.category_selected.emit(category_id)

    def _refresh_search_history_bar(self) -> None:
        bar = getattr(self, "search_history_bar", None)
        if bar is not None:
            try:
                bar.refresh()
            except RuntimeError:
                pass

    def _on_search_history_selected(self, query: str) -> None:
        q = str(query or "").strip()
        if not q:
            return
        self.search_input.setText(q)
        self._on_search_triggered()

    def _remove_search_history(self, query: str) -> None:
        self._search_history.remove(query)
        self._refresh_search_history_bar()

    def _clear_search_history(self) -> None:
        self._search_history.clear()
        self._refresh_search_history_bar()

    def _on_search_triggered(self) -> None:
        keyword = self.search_input.text().strip()
        self._current_keyword = keyword
        if keyword:
            self._search_history.record(keyword)
            self._refresh_search_history_bar()
        self.search_submitted.emit(keyword)

    def _on_prev_page_clicked(self) -> None:
        if self._current_page > 1:
            self.page_requested.emit(self._current_page - 1)

    def _on_next_page_clicked(self) -> None:
        if self._has_next_page:
            self.page_requested.emit(self._current_page + 1)

    def _emit_item_selected(self, item: CinemaItem) -> None:
        self._selected_item = item
        self._detail_has_full = False
        self._detail_has_preview = False
        self.item_selected.emit(item)

    @staticmethod
    def _copy_title(title: str) -> None:
        clean = str(title or "").strip()
        if not clean:
            return
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(clean)

    def _on_grid_context_menu(self, pos: QPoint) -> None:
        idx = self.grid_view.indexAt(pos)
        if not idx.isValid():
            return
        item = self.grid_model.item_at(idx.row())
        if item is None or getattr(item, "key", "") == "__skeleton__":
            return
        menu = QMenu(self)
        try:
            menu.addAction("查看详情").triggered.connect(lambda _c=False, it=item: self._emit_item_selected(it))
            menu.addAction("复制片名").triggered.connect(lambda _c=False, title=item.title: self._copy_title(title))
            vp = self.grid_view.viewport()
            global_pos = vp.mapToGlobal(pos) if vp is not None else self.grid_view.mapToGlobal(pos)
            menu.exec(global_pos)
        finally:
            menu.hide()
            menu.deleteLater()

    def _on_grid_clicked(self, index: QModelIndex) -> None:
        item = self.grid_model.item_at(index.row())
        if item is None or getattr(item, "key", "") == "__skeleton__":
            return
        self._emit_item_selected(item)


def _coerce_state(state: JavdbPageState | str) -> JavdbPageState:
    if isinstance(state, JavdbPageState):
        return state
    raw = str(state or "").strip().lower()
    if not raw:
        return JavdbPageState.NETWORK_ERROR
    return _STATE_LOOKUP.get(raw, JavdbPageState.NETWORK_ERROR)


def _banner_level(state: JavdbPageState) -> str:
    if state in (
        JavdbPageState.REGION_BLOCKED,
        JavdbPageState.PERMISSION_DENIED,
        JavdbPageState.UNSUPPORTED_DRM_OR_CODEC,
        JavdbPageState.NETWORK_ERROR,
    ):
        return "err"
    return "warn"


__all__ = ["JavdbCinemaStage", "_JavdbPosterDelegate"]

"""方案 05 · 全网多源聚合寻书台（免登录分类直达、并发多源检索、实时书源矩阵与双列封面流）。"""
from __future__ import annotations

from collections.abc import Callable
import inspect
import logging
import os
import threading
import time
import unicodedata
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, Qt, QTimer, SIGNAL, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.ebook_ast import (
    CATEGORY_LABELS,
    STANDARD_CATEGORIES,
    normalize_category_key,
)
from ...core.search_history_store import (
    sanitize_search_query,
    shared_search_history_store,
    should_record_query,
)
from ..qthreads import FnWorker, disconnect_all, release
from .ebook_widgets import (
    AsyncCoverPool,
    EbookCatalogCard,
    is_qt_valid,
    normalize_book_card_dict,
    retire_child_widget,
)
from .motion import ShimmerSkeleton
from .search_history_bar import SearchHistoryBar
from .theme import studio_theme
from .widgets import EmptyState, FlowLayout, StatusBadge, StudioCard, _bind_theme_changed

if TYPE_CHECKING:
    from ...core.ebook_hub import EbookHubService
    from ...core.ebook_store import EbookStore

_FORMAT_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("全部格式", ""),
    ("在线全本", "stream"),
    ("EPUB", "epub"),
    ("PDF", "pdf"),
    ("TXT", "txt"),
    ("MOBI / AZW3", "mobi"),
)

_DEFAULT_COLLAPSED_SOURCE_PILLS = 12
_PARTIAL_RENDER_THROTTLE_MS = 90
_log = logging.getLogger("cozone.ebook_discover")


def _norm_identity_part(text: str) -> str:
    cleaned = unicodedata.normalize("NFC", str(text or "").strip()).casefold()
    return "".join(ch for ch in cleaned if ch.isalnum())


def _call_hub_method(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke a hub method passing only keyword arguments accepted by its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


class EbookDiscoverSection(QWidget):
    """方案 05 · 全网多源聚合寻书台。"""

    open_book_requested = Signal(object)
    cache_book_requested = Signal(object)
    export_book_requested = Signal(object)
    manage_sources_requested = Signal()
    _partial_received = Signal(object, str, object, object, int, int)

    def __init__(
        self,
        hub: EbookHubService,
        store: EbookStore,
        cover_pool: AsyncCoverPool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ebookDiscoverSection")
        self.hub = hub
        self.store = store
        self.cover_pool = cover_pool

        self._shut = False
        self._initial_loaded = False
        self._req_gen = 0
        self._active_worker: FnWorker | None = None
        self._active_cancel_event: threading.Event | None = None
        self._live_workers: set[FnWorker] = set()
        self._live_cancel_events: set[threading.Event] = set()
        self._sources_init_pending: bool = True
        self._last_sources_snapshot: list[dict[str, Any]] = []
        self._active_request_key: tuple[int, str, str, str, int] | None = None

        live_workers_ref = self._live_workers
        live_cancels_ref = self._live_cancel_events

        def _cleanup_on_destroy(
            *_args,
            _workers=live_workers_ref,
            _cancels=live_cancels_ref,
        ) -> None:
            for ev in list(_cancels):
                ev.set()
            _cancels.clear()
            for w in list(_workers):
                w.cancel()
                disconnect_all(w.done)
                release(w)
            _workers.clear()

        self.destroyed.connect(_cleanup_on_destroy)
        self._interrupted_request: dict[str, Any] | None = None
        self._retry_target: dict[str, Any] | None = None
        self._auto_resume_on_show: bool = False

        self._mode: str = "category"  # "category" | "search"
        self._active_category: str = "all"
        self._active_query: str = ""
        self._active_source_id: str = ""
        self._active_page: int = 1
        self._sources_expanded: bool = False

        self._raw_items: list[dict[str, Any]] = []
        self._source_counts: dict[str, int] = {}
        self._source_names: dict[str, str] = {}
        self._queried_source_count: int = 0
        self._last_error: str = ""
        self._has_warm_cache_cards: bool = False

        self._cards: list[EbookCatalogCard] = []
        self._grid_slots: dict[tuple[int, int], EbookCatalogCard] = {}
        self._src_pill_pool: dict[str, QPushButton] = {}
        self._grid_cols: int = 2
        self._reset_scroll_on_next_render: bool = True
        self._last_partial_render_ts: float = 0.0
        self._rendered_partial_req_key: tuple[int, str, str, str, int] | None = None
        self._pending_partial_req_key: tuple[int, str, str, str, int] | None = None
        self._pending_partial_mode: str = ""
        self._pending_partial_status: str = ""
        self._partial_flush_timer = QTimer(self)
        self._partial_flush_timer.setSingleShot(True)
        self._partial_flush_timer.timeout.connect(self._flush_pending_partial_render)
        self.category_buttons: dict[str, QPushButton] = {}
        self.source_buttons: dict[str, QPushButton] = {}

        self.setAttribute(Qt.WA_StyledBackground, True)
        self._partial_received.connect(self._on_partial_results, Qt.QueuedConnection)
        self._build_ui()
        self.apply_theme()
        _bind_theme_changed(self, "apply_theme")
        self._init_default_source_pill()
        QTimer.singleShot(0, self, self._deferred_init_sources)
        self._show_idle_empty_state()

    # ------------------------------------------------------------------ UI construction

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        # 1. Top Header Row: Title + Search Edit + Primary Pearl Search + Format Filter + Source Mgmt
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)

        self.title_label = QLabel("聚合书城", self)
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setProperty("role", "title")
        header_row.addWidget(self.title_label, 0, Qt.AlignVCenter)

        header_row.addSpacing(6)

        self.search_edit = QLineEdit(self)
        self.search_edit.setObjectName("ebookDiscoverSearchEdit")
        self.search_edit.setPlaceholderText("")
        self.search_edit.setAccessibleName("搜索书名、作者或 ISBN")
        self.search_edit.setToolTip("输入书名、作者或 ISBN")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumHeight(34)
        self.search_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._search_lead_action = self.search_edit.addAction(
            studio_theme.icon("search", "muted", 14),
            QLineEdit.LeadingPosition,
        )
        self.search_edit.returnPressed.connect(self._on_search_submitted)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        header_row.addWidget(self.search_edit, 1)

        self.search_btn = QPushButton("全源搜索", self)
        self.search_btn.setObjectName("ebookDiscoverSearchBtn")
        self.search_btn.setProperty("tier", "primary")
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.search_btn.setMinimumHeight(34)
        self.search_btn.setToolTip("检索全部已启用书源")
        self.search_btn.clicked.connect(self._on_search_submitted)
        header_row.addWidget(self.search_btn, 0)

        self.format_combo = QComboBox(self)
        self.format_combo.setObjectName("ebookDiscoverFormatCombo")
        self.format_combo.setAccessibleName("按电子书格式筛选")
        self.format_combo.setToolTip("筛选书籍格式")
        self.format_combo.setMinimumHeight(34)
        self.format_combo.setMinimumWidth(112)
        for label, code in _FORMAT_FILTER_OPTIONS:
            self.format_combo.addItem(label, code)
        self.format_combo.currentIndexChanged.connect(self._on_format_filter_changed)
        header_row.addWidget(self.format_combo, 0)

        self.manage_sources_btn = QPushButton("书源管理", self)
        self.manage_sources_btn.setObjectName("ebookDiscoverManageSourcesBtn")
        self.manage_sources_btn.setProperty("tier", "ghost")
        self.manage_sources_btn.setCursor(Qt.PointingHandCursor)
        self.manage_sources_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.manage_sources_btn.setMinimumHeight(34)
        self.manage_sources_btn.setToolTip("管理书源与测速")
        self.manage_sources_btn.clicked.connect(self.manage_sources_requested.emit)
        header_row.addWidget(self.manage_sources_btn, 0)

        root.addLayout(header_row)

        # 2. Recent Search History Strip (scope="ebook")
        self.history_bar = SearchHistoryBar(self, max_visible=8, compact=True)
        self.search_history_bar = self.history_bar
        hb_ref = self.history_bar

        def _safe_history_clear_layout() -> None:
            while hb_ref._lay.count():
                it = hb_ref._lay.takeAt(0)
                if it is not None:
                    retire_child_widget(it.widget())

        self.history_bar._clear_layout = _safe_history_clear_layout  # type: ignore[method-assign]
        self.history_bar.bind_callbacks(
            load_fn=lambda: shared_search_history_store().list_recent("ebook", limit=8),
            on_select=self._on_history_selected,
            remove_fn=self._on_history_removed,
            clear_fn=self._on_history_cleared,
        )
        root.addWidget(self.history_bar)

        # 3. Category Pill Bar + Live Source Matrix Strip inside a calm surface card
        self.filter_card = StudioCard(self, padding=(14, 10, 14, 10), spacing=8)
        self.filter_card.setObjectName("studioSurfaceCard")
        fc_body = self.filter_card.body_layout()

        # 3a. Category Pill Bar (全面接入分类 · 点击即看)
        cat_row = QHBoxLayout()
        cat_row.setContentsMargins(0, 0, 0, 0)
        cat_row.setSpacing(10)

        self.cat_caption = QLabel("题材分类", self.filter_card)
        self.cat_caption.setObjectName("ebookDiscoverCatCaption")
        self.cat_caption.setTextFormat(Qt.PlainText)
        self.cat_caption.setProperty("role", "muted")
        cat_row.addWidget(self.cat_caption, 0, Qt.AlignTop)

        self._cat_pills_host = QWidget(self.filter_card)
        self._cat_flow = FlowLayout(self._cat_pills_host, margin=0, spacing=6)
        self._cat_group = QButtonGroup(self)
        self._cat_group.setExclusive(True)

        categories = self._resolve_categories()
        for cat_key, cat_label in categories:
            btn = QPushButton(cat_label, self._cat_pills_host)
            btn.setObjectName(f"ebookCatPill_{cat_key}")
            btn.setProperty("pill", True)
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(28)
            btn.setToolTip(f"浏览{cat_label}")
            if cat_key == "all":
                btn.setChecked(True)
            self._cat_group.addButton(btn)
            btn.clicked.connect(lambda _c=False, k=cat_key: self.load_category(k))
            self._cat_flow.addWidget(btn)
            self.category_buttons[cat_key] = btn

        cat_row.addWidget(self._cat_pills_host, 1)
        fc_body.addLayout(cat_row)

        div = QFrame(self.filter_card)
        div.setObjectName("studioDialogDivider")
        div.setFixedHeight(1)
        fc_body.addWidget(div)

        # 3b. Live Source Matrix Strip + Status Summary Label
        src_row = QHBoxLayout()
        src_row.setContentsMargins(0, 0, 0, 0)
        src_row.setSpacing(10)

        self.src_caption = QLabel("实时书源", self.filter_card)
        self.src_caption.setObjectName("ebookDiscoverSrcCaption")
        self.src_caption.setTextFormat(Qt.PlainText)
        self.src_caption.setProperty("role", "muted")
        src_row.addWidget(self.src_caption, 0, Qt.AlignTop)

        self._src_pills_host = QWidget(self.filter_card)
        self._src_flow = FlowLayout(self._src_pills_host, margin=0, spacing=6)
        src_row.addWidget(self._src_pills_host, 1)

        self.status_label = QLabel("已检索 0 个书源 · 共 0 本", self.filter_card)
        self.status_label.setObjectName("ebookDiscoverStatusLabel")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setProperty("role", "muted")
        self.status_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        src_row.addWidget(self.status_label, 0, Qt.AlignTop)

        fc_body.addLayout(src_row)
        root.addWidget(self.filter_card, 0)

        # 3c. Contextual Retry Banner bound to current (source_id, keyword)
        self.retry_banner = QFrame(self)
        self.retry_banner.setObjectName("ebookDiscoverRetryBanner")
        retry_row = QHBoxLayout(self.retry_banner)
        retry_row.setContentsMargins(12, 8, 12, 8)
        retry_row.setSpacing(10)

        self.retry_icon_label = QLabel(self.retry_banner)
        self.retry_icon_label.setObjectName("ebookDiscoverRetryIcon")
        self.retry_icon_label.setFixedSize(16, 16)
        retry_row.addWidget(self.retry_icon_label, 0, Qt.AlignVCenter)

        self.retry_banner_label = QLabel("", self.retry_banner)
        self.retry_banner_label.setObjectName("ebookDiscoverRetryLabel")
        self.retry_banner_label.setTextFormat(Qt.PlainText)
        self.retry_banner_label.setProperty("role", "body")
        self.retry_banner_label.setWordWrap(True)
        retry_row.addWidget(self.retry_banner_label, 1, Qt.AlignVCenter)

        self.retry_banner_btn = QPushButton("重试", self.retry_banner)
        self.retry_banner_btn.setObjectName("ebookDiscoverRetryBtn")
        self.retry_banner_btn.setProperty("tier", "primary")
        self.retry_banner_btn.setCursor(Qt.PointingHandCursor)
        self.retry_banner_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.retry_banner_btn.setMinimumHeight(28)
        self.retry_banner_btn.setToolTip("重试当前检索")
        self.retry_banner_btn.clicked.connect(self._on_retry_banner_clicked)
        retry_row.addWidget(self.retry_banner_btn, 0, Qt.AlignVCenter)

        self.retry_dismiss_btn = QPushButton("忽略", self.retry_banner)
        self.retry_dismiss_btn.setObjectName("ebookDiscoverRetryDismissBtn")
        self.retry_dismiss_btn.setProperty("tier", "ghost")
        self.retry_dismiss_btn.setCursor(Qt.PointingHandCursor)
        self.retry_dismiss_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.retry_dismiss_btn.setMinimumHeight(28)
        self.retry_dismiss_btn.setToolTip("关闭重试提示")
        self.retry_dismiss_btn.clicked.connect(self._on_retry_banner_dismissed)
        retry_row.addWidget(self.retry_dismiss_btn, 0, Qt.AlignVCenter)

        self.retry_banner.setVisible(False)
        root.addWidget(self.retry_banner, 0)

        # 3d. Subtle progressive live status pill while tail sources are still streaming
        self.live_status_bar = QWidget(self)
        self.live_status_bar.setObjectName("ebookDiscoverLiveBar")
        live_row = QHBoxLayout(self.live_status_bar)
        live_row.setContentsMargins(0, 0, 0, 0)
        live_row.setSpacing(8)

        self.live_status_pill = StatusBadge("", role="accent", parent=self.live_status_bar)
        self.live_status_pill.setObjectName("ebookDiscoverLiveStatusPill")
        self.live_status_pill.setToolTip("后台正在汇总更多书源")
        live_row.addWidget(self.live_status_pill, 0, Qt.AlignVCenter)
        live_row.addStretch(1)

        self.live_status_bar.setVisible(False)
        root.addWidget(self.live_status_bar, 0)

        # 4. Main Content Switcher: Page 0 = EmptyState, Page 1 = 2-Column Scrollable Results Grid
        self.content_stack = QStackedWidget(self)

        self.empty_state = EmptyState(
            "点击分类或搜索书籍",
            "支持免登录在线阅读、整书离线缓存与多格式转换导出",
            icon_name="book",
            action_text="浏览全部精选",
            on_action=self._on_empty_primary_action,
            secondary_text="书源管理",
            on_secondary=self.manage_sources_requested.emit,
            parent=self.content_stack,
        )
        self._empty_action_mode = "browse_all"
        self.content_stack.addWidget(self.empty_state)

        self.scroll_area = QScrollArea(self.content_stack)
        self.scroll_area.setObjectName("ebookDiscoverScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.grid_container = QWidget(self.scroll_area)
        grid_outer = QVBoxLayout(self.grid_container)
        grid_outer.setContentsMargins(2, 2, 6, 12)
        grid_outer.setSpacing(0)

        self.grid_layout = QGridLayout()
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setHorizontalSpacing(12)
        self.grid_layout.setVerticalSpacing(12)
        self.grid_layout.setColumnStretch(0, 1)
        self.grid_layout.setColumnStretch(1, 1)
        grid_outer.addLayout(self.grid_layout)
        grid_outer.addStretch(1)

        self.scroll_area.setWidget(self.grid_container)
        self.content_stack.addWidget(self.scroll_area)

        self.loading_skeleton = ShimmerSkeleton(self.content_stack, rows=5, card_height=88)
        self.loading_skeleton.setObjectName("ebookDiscoverLoadingSkeleton")
        self.content_stack.addWidget(self.loading_skeleton)

        root.addWidget(self.content_stack, 1)

    def _resolve_categories(self) -> list[tuple[str, str]]:
        try:
            cats = list(self.hub.list_categories())
            if cats:
                return cats
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            _log.debug("读取分类目录回退默认分类: %s", exc)
        return list(STANDARD_CATEGORIES)

    def apply_theme(self) -> None:
        """Apply dynamic theme tokens for icons and contextual retry banner."""
        if not is_qt_valid(self):
            return
        self._sync_icons()
        try:
            bg_c = studio_theme.token("bg")
            card_bg = studio_theme.token("card2")
            border_c = studio_theme.token("border_strong")
            text_c = studio_theme.token("text")
            self.setStyleSheet(f"QWidget#ebookDiscoverSection {{ background: {bg_c}; }}")
            self.retry_banner.setStyleSheet(
                f"QFrame#ebookDiscoverRetryBanner {{"
                f" background: {card_bg};"
                f" border: 1px solid {border_c};"
                f" border-radius: 10px;"
                f"}}"
                f"QLabel#ebookDiscoverRetryLabel {{ color: {text_c}; background: transparent; }}"
            )
            self.retry_icon_label.setPixmap(studio_theme.pixmap("alert", "text", 15))
            if hasattr(self, "live_status_pill") and is_qt_valid(self.live_status_pill):
                self.live_status_pill.update()
            if hasattr(self, "loading_skeleton"):
                self.loading_skeleton.update()
            self.update()
        except RuntimeError:
            pass

    def _sync_icons(self) -> None:
        try:
            pri_fg = studio_theme.token("bg") if studio_theme.is_dark else studio_theme.token("surface")
            self._search_lead_action.setIcon(studio_theme.icon("search", "muted", 14))
            self.search_btn.setIcon(studio_theme.icon("search", "accent_fg", 14, color_override=pri_fg))
            self.manage_sources_btn.setIcon(studio_theme.icon("sliders", "muted", 14))
            if hasattr(self, "retry_banner_btn"):
                self.retry_banner_btn.setIcon(
                    studio_theme.icon("rotate_cw", "accent_fg", 13, color_override=pri_fg)
                )
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ Lifecycle & initial auto-load

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._shut:
            return
        if self._interrupted_request is not None:
            self._handle_return_with_interrupted_request()
        else:
            self.ensure_initial_load()
        self._maybe_reflow_columns()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        if self._shut:
            return
        self._cancel_inflight_on_leave()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._maybe_reflow_columns()

    def ensure_initial_load(self) -> None:
        """Auto-load ``load_category('all')`` once on first show in normal user runtime."""
        if self._shut or self._initial_loaded:
            return
        if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("OG_SKIP_UPDATE_CHECK") == "1":
            return
        self._initial_loaded = True
        self.load_category("all")

    def focus_search(self) -> None:
        """Focus and select the discover search input box."""
        self.search_edit.setFocus(Qt.ShortcutFocusReason)
        self.search_edit.selectAll()

    def _reset_partial_throttle(self) -> None:
        if hasattr(self, "_partial_flush_timer") and self._partial_flush_timer.isActive():
            self._partial_flush_timer.stop()
        self._pending_partial_req_key = None
        self._pending_partial_mode = ""
        self._pending_partial_status = ""
        self._rendered_partial_req_key = None
        self._last_partial_render_ts = 0.0

    def shutdown(self) -> None:
        """Cancel any running discovery worker cleanly without blocking GUI teardown."""
        if self._shut:
            return
        if self._active_worker is not None and self._active_request_key is not None:
            gen, sid, cat_id, kw, page = self._active_request_key
            self._interrupted_request = {
                "mode": self._mode,
                "source_id": sid,
                "category_id": cat_id,
                "keyword": kw,
                "page": page,
                "request_gen": gen,
                "request_key": self._active_request_key,
            }
        self._shut = True
        self._sources_init_pending = False
        self._req_gen += 1
        self._active_request_key = None
        self._reset_partial_throttle()
        self._hide_live_status_pill()
        disconnect_all(self._partial_received)
        self._cancel_active_worker()
        self._hide_retry_banner()
        self._clear_cards()
        while self._src_flow.count():
            li = self._src_flow.takeAt(0)
            if li is not None:
                retire_child_widget(li.widget())
        for btn in self._src_pill_pool.values():
            retire_child_widget(btn)
        self._src_pill_pool.clear()
        self.source_buttons.clear()

    # ------------------------------------------------------------------ Public actions

    def current_category(self) -> str:
        return self._active_category

    def current_source_filter(self) -> str:
        return self._active_source_id

    def current_page(self) -> int:
        return self._active_page

    def current_request_key(self) -> tuple[int, str, str, str, int]:
        """Return active ``(request_gen, source_id, category_id, keyword, page)`` key."""
        cat_id = self._active_category if self._mode == "category" else ""
        keyword = self._active_query if self._mode == "search" else ""
        return (
            self._req_gen,
            self._active_source_id,
            cat_id,
            keyword,
            self._active_page,
        )

    def has_active_request(self) -> bool:
        return self._active_worker is not None

    def interrupted_request(self) -> dict[str, Any] | None:
        return dict(self._interrupted_request) if self._interrupted_request is not None else None

    def current_format_filter(self) -> str:
        return str(self.format_combo.currentData() or "").strip().lower()

    def result_cards(self) -> list[EbookCatalogCard]:
        return list(self._cards)

    def result_items(self) -> list[dict[str, Any]]:
        return [card.item() for card in self._cards]

    def refresh_search_history(self) -> None:
        self.history_bar.refresh()

    def load_category(self, category_key: str = "all", *, source_id: str = "", page: int = 1) -> None:
        """Browse books in ``category_key`` immediately without requiring login or search keywords."""
        if self._shut:
            return
        self._initial_loaded = True
        raw_cat = str(category_key or "all").strip().lower()
        cat_key = raw_cat if raw_cat in CATEGORY_LABELS else normalize_category_key(raw_cat)
        target_sid = str(source_id or "").strip()
        safe_page = max(1, int(page or 1))

        self._mode = "category"
        self._active_category = cat_key
        self._active_query = ""
        self._active_source_id = target_sid
        self._active_page = safe_page
        self._last_error = ""
        self._interrupted_request = None
        self._hide_retry_banner()

        self._set_checked_category_pill(cat_key)
        self._sync_source_pill_checked()

        self._req_gen += 1
        gen = self._req_gen
        req_key: tuple[int, str, str, str, int] = (gen, target_sid, cat_key, "", safe_page)
        self._active_request_key = req_key
        self._reset_partial_throttle()
        self._hide_live_status_pill()
        self._reset_scroll_on_next_render = True
        self._cancel_active_worker()

        warm_cached: list[dict[str, Any]] = []
        get_cached = getattr(self.hub, "get_cached_category", None)
        if callable(get_cached):
            try:
                raw_cached = get_cached(cat_key, source_id=target_sid, page=safe_page)
                if isinstance(raw_cached, list) and raw_cached:
                    warm_cached = self._bind_items_to_source(
                        [dict(it) for it in raw_cached if isinstance(it, dict)],
                        target_sid,
                    )
            except Exception:
                warm_cached = []

        self._has_warm_cache_cards = bool(warm_cached)
        if warm_cached:
            self._raw_items = warm_cached
            self._source_counts = self._tally_item_sources(warm_cached)
            self._queried_source_count = max(1 if target_sid else 0, len(self._source_counts))
            self._render_filtered_results(
                status_override=f"已加载缓存书目（共 {len(warm_cached)} 本）· 后台刷新中…",
            )
        else:
            self._enter_loading_feedback(
                f"正在加载「{CATEGORY_LABELS.get(cat_key, '全部精选')}」书目…"
            )

        hub_ref = self.hub
        cancel_ev = threading.Event()
        self._active_cancel_event = cancel_ev
        self._live_cancel_events.add(cancel_ev)

        def _emit_partial(
            partial_items: list[dict[str, Any]],
            partial_counts: dict[str, int],
            responded: int,
            total: int,
        ) -> None:
            if cancel_ev.is_set() or self._shut:
                return
            try:
                self._partial_received.emit(
                    req_key,
                    "category",
                    list(partial_items or ()),
                    dict(partial_counts or {}),
                    int(responded),
                    int(total),
                )
            except RuntimeError:
                pass

        def _job(stop: Callable[[], bool]) -> dict[str, Any]:
            def effective_stop() -> bool:
                return cancel_ev.is_set() or stop()
            if effective_stop():
                return {"items": [], "sources": []}
            sources = hub_ref.list_sources()
            items = _call_hub_method(
                hub_ref.browse_category,
                cat_key,
                source_id=target_sid,
                page=safe_page,
                max_sources=8,
                cancel=effective_stop,
                on_partial=_emit_partial,
                use_cache=False,
            )
            return {
                "items": list(items or ()),
                "sources": list(sources or ()),
            }

        worker = FnWorker(_job, parent=None, abandon=True)
        self._active_worker = worker
        self._live_workers.add(worker)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, rk=req_key, w=worker: self._on_category_done(rk, w, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def run_search(
        self,
        query: str | None = None,
        *,
        source_id: str = "",
        page: int = 1,
    ) -> None:
        """Fan out multi-source federated search across all enabled Legado and public providers."""
        if self._shut:
            return
        raw_q = self.search_edit.text() if query is None else str(query or "")
        clean_q = sanitize_search_query(raw_q)
        target_sid = str(source_id or "").strip()
        safe_page = max(1, int(page or 1))
        if self.search_edit.text().strip() != clean_q:
            self.search_edit.blockSignals(True)
            self.search_edit.setText(clean_q)
            self.search_edit.blockSignals(False)
        if not clean_q:
            self.load_category(self._active_category or "all", source_id=target_sid, page=1)
            return

        self._initial_loaded = True
        if should_record_query(clean_q):
            try:
                shared_search_history_store().record("ebook", clean_q)
                self.history_bar.refresh()
            except (OSError, RuntimeError, ValueError) as exc:
                _log.debug("记录电子书搜索历史跳过: %s", exc)

        self._mode = "search"
        self._active_query = clean_q
        self._active_source_id = target_sid
        self._active_page = safe_page
        self._last_error = ""
        self._interrupted_request = None
        self._hide_retry_banner()

        self._set_checked_category_pill("")
        self._sync_source_pill_checked()

        self._req_gen += 1
        gen = self._req_gen
        req_key: tuple[int, str, str, str, int] = (gen, target_sid, "", clean_q, safe_page)
        self._active_request_key = req_key
        self._has_warm_cache_cards = False
        self._reset_partial_throttle()
        self._hide_live_status_pill()
        self._reset_scroll_on_next_render = True
        self._cancel_active_worker()
        self._enter_loading_feedback(f"正在检索「{clean_q}」…")

        hub_ref = self.hub
        cancel_ev = threading.Event()
        self._active_cancel_event = cancel_ev
        self._live_cancel_events.add(cancel_ev)

        def _emit_partial(
            partial_items: list[dict[str, Any]],
            partial_counts: dict[str, int],
            responded: int,
            total: int,
        ) -> None:
            if cancel_ev.is_set() or self._shut:
                return
            try:
                self._partial_received.emit(
                    req_key,
                    "search",
                    list(partial_items or ()),
                    dict(partial_counts or {}),
                    int(responded),
                    int(total),
                )
            except RuntimeError:
                pass

        def _job(stop: Callable[[], bool]) -> dict[str, Any]:
            def effective_stop() -> bool:
                return cancel_ev.is_set() or stop()
            if effective_stop():
                return {"items": [], "source_counts": {}, "sources": []}
            sources = hub_ref.list_sources()
            payload = _call_hub_method(
                hub_ref.search_all,
                clean_q,
                source_id=target_sid,
                page=safe_page,
                max_workers=24,
                cancel=effective_stop,
                on_partial=_emit_partial,
            )
            if isinstance(payload, dict):
                items = list(payload.get("items") or ())
                raw_counts = payload.get("source_counts")
                counts = dict(raw_counts) if isinstance(raw_counts, dict) else {}
            elif isinstance(payload, (list, tuple)):
                items = list(payload)
                counts = {}
            else:
                items = []
                counts = {}
            return {
                "items": items,
                "source_counts": counts,
                "sources": list(sources or ()),
            }

        worker = FnWorker(_job, parent=None, abandon=True)
        self._active_worker = worker
        self._live_workers.add(worker)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, rk=req_key, w=worker: self._on_search_done(rk, w, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    search_books = run_search

    # ------------------------------------------------------------------ Worker callbacks & cancellation

    def _cancel_active_worker(self) -> None:
        cancel_ev = self._active_cancel_event
        self._active_cancel_event = None
        if cancel_ev is not None:
            cancel_ev.set()
            self._live_cancel_events.discard(cancel_ev)
        worker = self._active_worker
        self._active_worker = None
        if worker is not None:
            self._live_workers.discard(worker)
            worker.cancel()
            disconnect_all(worker.done)
            release(worker)

    def _cancel_inflight_on_leave(self) -> None:
        if self._active_worker is None or self._active_request_key is None:
            return
        gen, sid, cat_id, kw, page = self._active_request_key
        interrupted = {
            "mode": self._mode,
            "source_id": sid,
            "category_id": cat_id,
            "keyword": kw,
            "page": page,
            "request_gen": gen,
            "request_key": self._active_request_key,
        }
        self._interrupted_request = interrupted
        self._req_gen += 1
        self._active_request_key = None
        self._reset_partial_throttle()
        self._hide_live_status_pill()
        self._cancel_active_worker()
        self.status_label.setText("已取消进行中的检索")
        if not self._cards:
            self._empty_action_mode = "retry"
            self.empty_state.set_content(
                "检索已中断",
                "离开页面时已取消进行中的请求，点击重试继续当前检索",
                icon_name="alert",
                action_text="重试",
                secondary_text="书源管理",
            )
            self.content_stack.setCurrentWidget(self.empty_state)
        self._show_retry_banner(interrupted, reason="interrupted")

    def _request_matches_current_binding(self, req: dict[str, Any] | None) -> bool:
        if not isinstance(req, dict):
            return False
        mode = str(req.get("mode") or "")
        sid = str(req.get("source_id") or "").strip()
        if mode != self._mode or sid != self._active_source_id:
            return False
        if mode == "search":
            kw = str(req.get("keyword") or "").strip()
            edit_kw = sanitize_search_query(self.search_edit.text())
            bound_kw = edit_kw if edit_kw else self._active_query
            return bool(kw) and kw == bound_kw
        cat_id = str(req.get("category_id") or "all").strip()
        return cat_id == (self._active_category or "all")

    def _handle_return_with_interrupted_request(self) -> None:
        req = self._interrupted_request
        if req is None or self._active_worker is not None:
            return
        if not self._request_matches_current_binding(req):
            self._interrupted_request = None
            self._hide_retry_banner()
            return
        if self._auto_resume_on_show:
            self.resume_interrupted_request()
            return
        self._show_retry_banner(req, reason="interrupted")

    def resume_interrupted_request(self) -> bool:
        """Resume the recorded interrupted request if it still matches current binding."""
        req = self._interrupted_request
        if self._shut or req is None or not self._request_matches_current_binding(req):
            self._interrupted_request = None
            self._hide_retry_banner()
            return False
        self._dispatch_retry_target(req)
        return True

    def _source_display_name(self, source_id: str) -> str:
        sid = str(source_id or "").strip()
        if not sid:
            return "全部书源"
        if sid in self._source_names:
            return self._source_names[sid]
        try:
            for s in self.hub.list_sources() or ():
                if isinstance(s, dict) and str(s.get("source_id") or "").strip() == sid:
                    name = str(s.get("name") or s.get("source_name") or sid).strip()
                    self._source_names[sid] = name
                    return name
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            _log.debug("解析书源名称跳过 (%s): %s", sid, exc)
        return sid

    def _show_retry_banner(self, target: dict[str, Any], *, reason: str = "interrupted") -> None:
        self._retry_target = dict(target)
        mode = str(target.get("mode") or "search")
        sid = str(target.get("source_id") or "").strip()
        kw = str(target.get("keyword") or "").strip()
        cat_id = str(target.get("category_id") or "all").strip()
        src_name = self._source_display_name(sid)

        if mode == "search" and kw:
            scope_desc = f"「{kw}」（{src_name}）"
        else:
            cat_label = CATEGORY_LABELS.get(cat_id, "全部精选")
            scope_desc = f"「{cat_label}」（{src_name}）"

        if reason == "error":
            msg = f"检索 {scope_desc} 暂时失败，点击重试再次请求"
        else:
            msg = f"上次检索 {scope_desc} 已中断，点击重试继续"
        self.retry_banner_label.setText(msg)
        self.retry_banner_btn.setText("重试")
        self.retry_banner.setVisible(True)

    def _hide_retry_banner(self) -> None:
        self._retry_target = None
        if hasattr(self, "retry_banner"):
            self.retry_banner.setVisible(False)

    def _dispatch_retry_target(self, target: dict[str, Any]) -> None:
        mode = str(target.get("mode") or "search")
        sid = str(target.get("source_id") or "").strip()
        page = max(1, int(target.get("page") or 1))
        if mode == "search":
            kw = str(target.get("keyword") or "").strip()
            if kw:
                self.run_search(kw, source_id=sid, page=page)
                return
        cat_id = str(target.get("category_id") or self._active_category or "all").strip()
        self.load_category(cat_id, source_id=sid, page=page)

    def _on_retry_banner_clicked(self) -> None:
        target = self._retry_target or self._interrupted_request
        if target is None or not self._request_matches_current_binding(target):
            self._interrupted_request = None
            self._hide_retry_banner()
            return
        self._dispatch_retry_target(target)

    def _on_retry_banner_dismissed(self) -> None:
        self._interrupted_request = None
        self._hide_retry_banner()

    def _on_search_text_changed(self, text: str) -> None:
        target = self._retry_target or self._interrupted_request
        if target is None or str(target.get("mode") or "") != "search":
            return
        expected_kw = str(target.get("keyword") or "").strip()
        current_kw = sanitize_search_query(text)
        if current_kw != expected_kw:
            self._interrupted_request = None
            self._hide_retry_banner()

    def _validate_callback_key(
        self,
        req_key: tuple[int, str, str, str, int] | int,
        *,
        expected_mode: str,
        worker: FnWorker | None,
    ) -> tuple[int, str, str, str, int] | None:
        """Strictly validate ``(request_gen, source_id, category_id, keyword, page)``."""
        if self._shut:
            return None
        if self._mode != expected_mode:
            return None
        if worker is not None and self._active_worker is not None and worker is not self._active_worker:
            return None
        if self._active_request_key is None:
            return None
        if isinstance(req_key, tuple):
            if len(req_key) != 5:
                return None
            norm_key = (
                int(req_key[0]),
                str(req_key[1] or "").strip(),
                str(req_key[2] or "").strip(),
                str(req_key[3] or "").strip(),
                max(1, int(req_key[4] or 1)),
            )
            if norm_key != self._active_request_key or norm_key != self.current_request_key():
                return None
            return norm_key
        try:
            gen_int = int(req_key)
        except (TypeError, ValueError):
            return None
        if gen_int != self._req_gen or self._active_request_key[0] != gen_int:
            return None
        return self._active_request_key

    def _bind_items_to_source(
        self,
        items: list[dict[str, Any]],
        target_sid: str,
    ) -> list[dict[str, Any]]:
        """Filter and project returned items strictly onto ``target_sid`` when specified."""
        if not target_sid:
            return items
        bound: list[dict[str, Any]] = []
        for it in items:
            proj = self._project_item_for_source(it, target_sid)
            if proj is not None and str(proj.get("source_id") or "").strip() == target_sid:
                bound.append(proj)
        return bound

    def _show_live_status_pill(self, responded: int, total: int) -> None:
        if self._shut or not hasattr(self, "live_status_pill") or not is_qt_valid(self.live_status_pill):
            return
        resp_n = max(0, int(responded or 0))
        tot_n = max(resp_n, int(total or 0))
        if tot_n <= 0:
            self._hide_live_status_pill()
            return
        pill_text = f"正在汇总更多书源 ({resp_n}/{tot_n})…"
        self.live_status_pill.set_badge(pill_text, "accent")
        fm = self.live_status_pill.fontMetrics()
        self.live_status_pill.setMinimumWidth(fm.horizontalAdvance(pill_text) + 28)
        if hasattr(self, "live_status_bar") and is_qt_valid(self.live_status_bar):
            if not self.live_status_bar.isVisible():
                self.live_status_bar.setVisible(True)

    def _hide_live_status_pill(self) -> None:
        if hasattr(self, "live_status_bar") and is_qt_valid(self.live_status_bar):
            self.live_status_bar.setVisible(False)
        if hasattr(self, "live_status_pill") and is_qt_valid(self.live_status_pill):
            self.live_status_pill.setText("")

    def _enter_loading_feedback(self, status_text: str) -> None:
        self.status_label.setText(status_text)
        self._empty_action_mode = ""
        self._clear_cards()
        self._raw_items = []
        self._source_counts = {}
        self.content_stack.setCurrentWidget(self.loading_skeleton)

    def _on_partial_results(
        self,
        req_key: tuple[int, str, str, str, int],
        mode: str,
        items: Any,
        source_counts: Any,
        responded: int,
        total: int,
    ) -> None:
        validated = self._validate_callback_key(req_key, expected_mode=mode, worker=None)
        if validated is None:
            return
        _gen, target_sid, _cat_id, _kw, _page = validated
        raw_items = [dict(it) for it in (items or ()) if isinstance(it, dict)]
        bound_items = self._bind_items_to_source(raw_items, target_sid)

        if target_sid:
            counts = {target_sid: len(bound_items)} if bound_items else {}
        elif isinstance(source_counts, dict) and source_counts:
            counts = {str(k): max(0, int(v or 0)) for k, v in source_counts.items()}
        else:
            counts = self._tally_item_sources(bound_items)

        resp_n = max(0, int(responded or 0))
        tot_n = max(resp_n, int(total or 0))
        self._show_live_status_pill(resp_n, tot_n)
        if bound_items:
            self._last_error = ""
            self._has_warm_cache_cards = False
            self._raw_items = bound_items
            self._source_counts = counts
            self._queried_source_count = max(resp_n, len(counts), 1 if target_sid else 0)
            filtered = self._filter_items()
            live_status = f"正在检索书源… 已响应 {resp_n}/{tot_n} · 已找到 {len(filtered)} 本"
            self.status_label.setText(live_status)

            now = time.monotonic()
            throttle_s = _PARTIAL_RENDER_THROTTLE_MS / 1000.0
            is_first_wave = self._rendered_partial_req_key != validated
            elapsed = now - self._last_partial_render_ts
            if is_first_wave or elapsed >= throttle_s:
                if self._partial_flush_timer.isActive():
                    self._partial_flush_timer.stop()
                self._pending_partial_req_key = None
                self._pending_partial_mode = ""
                self._pending_partial_status = ""
                self._rendered_partial_req_key = validated
                self._last_partial_render_ts = now
                self._render_filtered_results(
                    status_override=live_status,
                    keep_skeleton_if_empty=True,
                )
                if not filtered:
                    self.status_label.setText(live_status)
            else:
                self._pending_partial_req_key = validated
                self._pending_partial_mode = mode
                self._pending_partial_status = live_status
                if not self._partial_flush_timer.isActive():
                    rem_ms = max(
                        16,
                        min(_PARTIAL_RENDER_THROTTLE_MS, int(round((throttle_s - elapsed) * 1000.0))),
                    )
                    self._partial_flush_timer.start(rem_ms)
        else:
            found_n = len(self._filter_items()) if self._raw_items else 0
            self.status_label.setText(f"正在检索书源… 已响应 {resp_n}/{tot_n} · 已找到 {found_n} 本")

    def _flush_pending_partial_render(self) -> None:
        req_key = self._pending_partial_req_key
        mode = self._pending_partial_mode
        status_txt = self._pending_partial_status
        self._pending_partial_req_key = None
        self._pending_partial_mode = ""
        self._pending_partial_status = ""
        if req_key is None:
            return
        validated = self._validate_callback_key(req_key, expected_mode=mode, worker=None)
        if validated is None:
            return
        self._rendered_partial_req_key = validated
        self._last_partial_render_ts = time.monotonic()
        self._render_filtered_results(
            status_override=status_txt,
            keep_skeleton_if_empty=True,
        )
        if status_txt and not self._cards:
            self.status_label.setText(status_txt)

    def _on_category_done(
        self,
        req_key: tuple[int, str, str, str, int] | int,
        worker: FnWorker | None,
        result: Any,
        error: Any,
    ) -> None:
        release(worker)
        if not is_qt_valid(self):
            return
        if worker is not None:
            self._live_workers.discard(worker)
            disconnect_all(worker.done)
            if self._active_worker is worker:
                self._active_worker = None
                if self._active_cancel_event is not None:
                    self._live_cancel_events.discard(self._active_cancel_event)
                self._active_cancel_event = None
        if self._shut:
            return
        validated = self._validate_callback_key(req_key, expected_mode="category", worker=worker)
        if validated is None:
            return

        _gen, target_sid, cat_id, _kw, page = validated
        self._reset_partial_throttle()
        self._hide_live_status_pill()
        self._active_request_key = None
        had_warm_cache = self._has_warm_cache_cards
        self._has_warm_cache_cards = False

        if error is not None:
            if had_warm_cache and self._raw_items:
                self.status_label.setText(f"已加载缓存书目 · 共 {len(self._filter_items())} 本")
                return
            self._last_error = str(error)
            self._raw_items = []
            self._source_counts = {}
            self._queried_source_count = 0
            self.refresh_sources()
            self._render_filtered_results()
            self._show_retry_banner(
                {
                    "mode": "category",
                    "source_id": target_sid,
                    "category_id": cat_id,
                    "keyword": "",
                    "page": page,
                },
                reason="error",
            )
            return

        payload = result if isinstance(result, dict) else {}
        raw_items = [dict(it) for it in (payload.get("items") or ()) if isinstance(it, dict)]
        items = self._bind_items_to_source(raw_items, target_sid)
        sources = [dict(s) for s in (payload.get("sources") or ()) if isinstance(s, dict)]

        if not items and had_warm_cache and self._raw_items:
            self.refresh_sources(sources_snapshot=sources)
            self.status_label.setText(f"已加载缓存书目 · 共 {len(self._filter_items())} 本")
            return

        counts = self._tally_item_sources(items)
        enabled_sources = [s for s in sources if s.get("enabled", True)]
        if target_sid:
            queried_n = 1
        elif enabled_sources:
            queried_n = max(len(counts), min(8, len(enabled_sources)))
        else:
            queried_n = len(counts)

        self._last_error = ""
        self._hide_retry_banner()
        self._raw_items = items
        self._source_counts = counts
        self._queried_source_count = queried_n
        self.refresh_sources(sources_snapshot=sources)
        self._render_filtered_results()

    def _on_search_done(
        self,
        req_key: tuple[int, str, str, str, int] | int,
        worker: FnWorker | None,
        result: Any,
        error: Any,
    ) -> None:
        release(worker)
        if not is_qt_valid(self):
            return
        if worker is not None:
            self._live_workers.discard(worker)
            disconnect_all(worker.done)
            if self._active_worker is worker:
                self._active_worker = None
                if self._active_cancel_event is not None:
                    self._live_cancel_events.discard(self._active_cancel_event)
                self._active_cancel_event = None
        if self._shut:
            return
        validated = self._validate_callback_key(req_key, expected_mode="search", worker=worker)
        if validated is None:
            return

        _gen, target_sid, _cat_id, kw, page = validated
        self._reset_partial_throttle()
        self._hide_live_status_pill()
        self._active_request_key = None

        if error is not None:
            self._last_error = str(error)
            self._raw_items = []
            self._source_counts = {}
            self._queried_source_count = 0
            self.refresh_sources()
            self._render_filtered_results()
            self._show_retry_banner(
                {
                    "mode": "search",
                    "source_id": target_sid,
                    "category_id": "",
                    "keyword": kw,
                    "page": page,
                },
                reason="error",
            )
            return

        payload = result if isinstance(result, dict) else {}
        raw_items = [dict(it) for it in (payload.get("items") or ()) if isinstance(it, dict)]
        items = self._bind_items_to_source(raw_items, target_sid)
        sources = [dict(s) for s in (payload.get("sources") or ()) if isinstance(s, dict)]
        raw_counts = payload.get("source_counts")
        if target_sid:
            counts = {target_sid: len(items)} if items else {}
        elif isinstance(raw_counts, dict) and raw_counts:
            counts = {str(k): max(0, int(v or 0)) for k, v in raw_counts.items()}
        else:
            counts = self._tally_item_sources(items)

        queried_n = (
            1
            if target_sid
            else (len(counts) if counts else sum(1 for s in sources if s.get("enabled", True)))
        )
        self._last_error = ""
        self._hide_retry_banner()
        self._raw_items = items
        self._source_counts = counts
        self._queried_source_count = queried_n
        self.refresh_sources(sources_snapshot=sources)
        self._render_filtered_results()

    @staticmethod
    def _tally_item_sources(items: list[dict[str, Any]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in items:
            seen_for_book: set[str] = set()
            sid = str(item.get("source_id") or "").strip()
            if sid:
                seen_for_book.add(sid)
            for alt in item.get("alternative_hits") or ():
                if isinstance(alt, dict):
                    asid = str(alt.get("source_id") or "").strip()
                    if asid:
                        seen_for_book.add(asid)
            for matched_sid in seen_for_book:
                counts[matched_sid] = counts.get(matched_sid, 0) + 1
        return counts

    # ------------------------------------------------------------------ Source matrix & filters

    def _init_default_source_pill(self) -> None:
        """Build only the default '全部书源' pill on initial cold-switch frame."""
        btn = QPushButton("全部书源", self._src_pills_host)
        btn.setObjectName("ebookSrcPill_all")
        btn.setProperty("pill", True)
        btn.setCheckable(True)
        btn.setChecked(True)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setMinimumHeight(26)
        btn.setToolTip("显示全部书源结果")
        btn.clicked.connect(lambda _c=False: self._on_source_pill_clicked(""))
        self._src_pill_pool[""] = btn
        self._src_flow.addWidget(btn)
        self.source_buttons[""] = btn

    def _deferred_init_sources(self) -> None:
        """Asynchronously populate all source pills after the cold-switch frame completes."""
        if self._shut or not is_qt_valid(self) or not self._sources_init_pending:
            return
        self._sources_init_pending = False
        self.refresh_sources()

    def refresh_sources(self, *, sources_snapshot: list[dict[str, Any]] | None = None) -> None:
        """Rebuild the Live Source Matrix Strip from ``hub.list_sources()`` and hit counts."""
        self._sources_init_pending = False
        if sources_snapshot is None:
            try:
                sources = [dict(s) for s in (self.hub.list_sources() or ()) if isinstance(s, dict)]
            except Exception:
                sources = []
        else:
            sources = list(sources_snapshot)
        self._last_sources_snapshot = list(sources)

        while self._src_flow.count():
            self._src_flow.takeAt(0)

        enabled_sources = [s for s in sources if s.get("enabled", True)]
        name_by_id: dict[str, str] = {}
        weight_by_id: dict[str, int] = {}
        for s in sources:
            sid = str(s.get("source_id") or "").strip()
            if sid:
                disp_name = str(s.get("name") or s.get("source_name") or sid).strip()
                name_by_id[sid] = disp_name
                self._source_names[sid] = disp_name
                try:
                    weight_by_id[sid] = int(s.get("weight", 50))
                except (TypeError, ValueError):
                    weight_by_id[sid] = 50

        # Include any hit source_id even if dynamically discovered
        candidate_ids: list[str] = []
        seen_ids: set[str] = set()
        for sid, cnt in sorted(
            self._source_counts.items(),
            key=lambda kv: (-int(kv[1]), -weight_by_id.get(kv[0], 50), kv[0]),
        ):
            if cnt > 0 and sid not in seen_ids:
                seen_ids.add(sid)
                candidate_ids.append(sid)

        for s in sorted(enabled_sources, key=lambda row: -int(row.get("weight", 50) or 50)):
            sid = str(s.get("source_id") or "").strip()
            if sid and sid not in seen_ids:
                seen_ids.add(sid)
                candidate_ids.append(sid)

        if self._active_source_id and self._active_source_id not in seen_ids:
            candidate_ids.insert(0, self._active_source_id)
            seen_ids.add(self._active_source_id)

        total_count = len(self._raw_items)
        all_label = f"全部书源 · {total_count}" if total_count > 0 and not self._active_source_id else "全部书源"

        hit_count_positive = sum(1 for sid in candidate_ids if self._source_counts.get(sid, 0) > 0)
        visible_cap = max(_DEFAULT_COLLAPSED_SOURCE_PILLS, hit_count_positive)
        need_toggle = len(candidate_ids) > visible_cap
        shown_ids = candidate_ids if (self._sources_expanded or not need_toggle) else candidate_ids[:visible_cap]
        if self._active_source_id and self._active_source_id not in shown_ids:
            shown_ids = [*shown_ids, self._active_source_id]

        desired_specs: list[tuple[str, str, str, bool, str, bool]] = [
            ("", "ebookSrcPill_all", all_label, not self._active_source_id, "显示全部书源结果", False),
        ]
        for sid in shown_ids:
            disp = name_by_id.get(sid, sid)
            cnt = int(self._source_counts.get(sid, 0) or 0)
            pill_text = f"{disp} · {cnt}" if cnt > 0 else disp
            desired_specs.append(
                (sid, f"ebookSrcPill_{sid}", pill_text, self._active_source_id == sid, "按此书源筛选结果", False)
            )
        if need_toggle:
            hidden_n = max(0, len(candidate_ids) - len(shown_ids))
            toggle_txt = "收起书源" if self._sources_expanded else f"更多书源 (+{hidden_n})"
            desired_specs.append(
                ("__toggle__", "ebookSrcPillToggle", toggle_txt, False, "展开或收起书源", True)
            )

        desired_keys = {spec[0] for spec in desired_specs}
        for stale_key in [k for k in self._src_pill_pool if k not in desired_keys]:
            stale_btn = self._src_pill_pool.pop(stale_key)
            retire_child_widget(stale_btn)

        self.source_buttons.clear()
        host_vis = self._src_pills_host.isVisible()
        for pool_key, obj_name, label, checked, tip, is_toggle in desired_specs:
            btn = self._src_pill_pool.get(pool_key)
            if not is_qt_valid(btn):
                btn = QPushButton(label, self._src_pills_host)
                btn.setObjectName(obj_name)
                btn.setProperty("pill", True)
                btn.setCursor(Qt.PointingHandCursor)
                btn.setMinimumHeight(26)
                if is_toggle:
                    btn.setProperty("tier", "ghost")
                    btn.clicked.connect(self._toggle_sources_expanded)
                else:
                    btn.setCheckable(True)
                    btn.clicked.connect(lambda _c=False, s=pool_key: self._on_source_pill_clicked(s))
                self._src_pill_pool[pool_key] = btn
            else:
                if btn.text() != label:
                    btn.setText(label)
            btn.setToolTip(tip)
            if not is_toggle and btn.isChecked() != checked:
                btn.setChecked(checked)
            self._src_flow.addWidget(btn)
            if btn.isHidden() or (host_vis and not btn.isVisible()):
                btn.show()
            if not is_toggle:
                self.source_buttons[pool_key] = btn

        if not self._initial_loaded and not self._raw_items and self._active_worker is None:
            self.status_label.setText(f"已检索 {len(enabled_sources)} 个书源 · 共 0 本")

    def _toggle_sources_expanded(self) -> None:
        self._sources_expanded = not self._sources_expanded
        self.refresh_sources()

    def _set_checked_category_pill(self, cat_key: str) -> None:
        self._cat_group.setExclusive(False)
        for key, btn in self.category_buttons.items():
            btn.setChecked(bool(cat_key) and key == cat_key)
        self._cat_group.setExclusive(True)

    def _sync_source_pill_checked(self) -> None:
        for sid, btn in self.source_buttons.items():
            btn.setChecked(sid == self._active_source_id)

    def _on_source_pill_clicked(self, source_id: str) -> None:
        sid = str(source_id or "").strip()
        if self._mode == "search" and self._active_query:
            if self._active_worker is not None or not self._raw_items:
                self.run_search(self._active_query, source_id=sid, page=1)
                return
            self._active_source_id = sid
            if self._retry_target is not None and str(self._retry_target.get("source_id") or "") != sid:
                self._interrupted_request = None
                self._hide_retry_banner()
            self._sync_source_pill_checked()
            self._reset_scroll_on_next_render = True
            self._render_filtered_results()
            return
        self.load_category(self._active_category or "all", source_id=sid, page=1)

    def _on_format_filter_changed(self, _index: int = 0) -> None:
        if self._active_worker is not None:
            if self._raw_items:
                self._reset_scroll_on_next_render = True
                self._render_filtered_results(
                    status_override=self.status_label.text(),
                    keep_skeleton_if_empty=True,
                )
            return
        if not self._initial_loaded and not self._raw_items:
            return
        self._reset_scroll_on_next_render = True
        self._render_filtered_results()

    def _on_search_submitted(self) -> None:
        clean_q = sanitize_search_query(self.search_edit.text())
        if clean_q:
            self.run_search(clean_q)
        else:
            self.load_category(self._active_category or "all")

    def _on_history_selected(self, query: str) -> None:
        self.search_edit.setText(query)
        self.run_search(query)

    def _on_history_removed(self, query: str) -> None:
        shared_search_history_store().remove("ebook", query)
        self.history_bar.refresh()

    def _on_history_cleared(self) -> None:
        shared_search_history_store().clear("ebook")
        self.history_bar.refresh()

    # ------------------------------------------------------------------ Filtering & store enrichment

    def _filter_items(self) -> list[dict[str, Any]]:
        fmt_pref = self.current_format_filter()
        target_sid = self._active_source_id
        out: list[dict[str, Any]] = []

        for raw in self._raw_items:
            candidate = self._project_item_for_source(raw, target_sid)
            if candidate is None:
                continue
            if fmt_pref and not self._matches_format_filter(candidate, fmt_pref):
                continue
            out.append(candidate)
        return out

    @staticmethod
    def _project_item_for_source(item: dict[str, Any], target_sid: str) -> dict[str, Any] | None:
        if not target_sid:
            return dict(item)
        if str(item.get("source_id") or "").strip() == target_sid:
            return dict(item)
        alts = [a for a in (item.get("alternative_hits") or ()) if isinstance(a, dict)]
        matched_alt: dict[str, Any] | None = None
        remaining_alts: list[dict[str, Any]] = []
        for alt in alts:
            if matched_alt is None and str(alt.get("source_id") or "").strip() == target_sid:
                matched_alt = alt
            else:
                remaining_alts.append(alt)
        if matched_alt is None:
            return None

        primary_snapshot = {k: v for k, v in item.items() if k != "alternative_hits"}
        projected = dict(item)
        projected.update(
            {
                "source_id": matched_alt.get("source_id") or item.get("source_id"),
                "source_name": matched_alt.get("source_name") or item.get("source_name"),
                "book_url": matched_alt.get("book_url") or item.get("book_url"),
                "formats": list(matched_alt.get("formats") or item.get("formats") or ()),
                "kind": matched_alt.get("kind") or item.get("kind"),
                "alternative_hits": [primary_snapshot, *remaining_alts],
            }
        )
        if matched_alt.get("cover_url"):
            projected["cover_url"] = matched_alt["cover_url"]
        if matched_alt.get("catalog_item"):
            projected["catalog_item"] = matched_alt["catalog_item"]
        if matched_alt.get("item_id"):
            projected["item_id"] = matched_alt["item_id"]
        return projected

    @staticmethod
    def _matches_format_filter(item: dict[str, Any], fmt_pref: str) -> bool:
        if not fmt_pref:
            return True
        fmts_upper = {str(f or "").strip().upper() for f in (item.get("formats") or ())}
        badge_upper = str(item.get("format_badge") or item.get("format") or "").strip().upper()
        if badge_upper:
            fmts_upper.add(badge_upper)
        is_legado = str(item.get("kind") or "").strip().lower() == "legado"

        if fmt_pref == "stream":
            return is_legado or bool(fmts_upper & {"在线全本", "在线", "STREAM", "ONLINE"})
        if fmt_pref == "epub":
            return bool(fmts_upper & {"EPUB", "EPUB3"}) or is_legado
        if fmt_pref == "pdf":
            return "PDF" in fmts_upper or is_legado
        if fmt_pref == "txt":
            return "TXT" in fmts_upper or is_legado
        if fmt_pref in ("mobi", "azw3"):
            return bool(fmts_upper & {"MOBI", "AZW3", "KF8"}) or is_legado
        return fmt_pref.upper() in fmts_upper

    def _build_store_lookup(
        self,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
        by_id: dict[str, dict[str, Any]] = {}
        by_url: dict[str, dict[str, Any]] = {}
        by_identity: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            rows = self.store.list_books()
        except Exception:
            rows = []
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            norm_row = normalize_book_card_dict(row)
            bid = str(norm_row.get("book_id") or "").strip()
            if bid:
                by_id[bid] = norm_row
            surl = str(row.get("source_url") or norm_row.get("book_url") or "").strip()
            if surl:
                by_url[surl] = norm_row
            t_key = _norm_identity_part(norm_row.get("title") or "")
            a_key = _norm_identity_part(norm_row.get("author") or "")
            if t_key:
                by_identity.setdefault((t_key, a_key), norm_row)
                by_identity.setdefault((t_key, ""), norm_row)
        return by_id, by_url, by_identity

    def _enrich_with_store_state(
        self,
        item: dict[str, Any],
        by_id: dict[str, dict[str, Any]],
        by_url: dict[str, dict[str, Any]],
        by_identity: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        enriched = dict(item)
        norm_preview = normalize_book_card_dict(enriched)
        bid = str(norm_preview.get("book_id") or "").strip()
        burl = str(enriched.get("book_url") or enriched.get("source_url") or "").strip()
        t_key = _norm_identity_part(norm_preview.get("title") or "")
        a_key = _norm_identity_part(norm_preview.get("author") or "")

        matched = (
            by_id.get(bid)
            or (by_url.get(burl) if burl else None)
            or (by_identity.get((t_key, a_key)) if t_key and a_key else None)
            or (by_identity.get((t_key, "")) if t_key else None)
        )
        if matched is not None:
            if matched.get("offline"):
                enriched["offline"] = True
                enriched["status"] = "offline"
            if matched.get("cover_path") and not enriched.get("cover_path"):
                enriched["cover_path"] = matched["cover_path"]
            if float(matched.get("progress_pct") or 0.0) > 0.0:
                enriched["progress_pct"] = matched["progress_pct"]
            if int(matched.get("total_chapters") or 0) > 0 and not int(enriched.get("total_chapters") or 0):
                enriched["total_chapters"] = matched["total_chapters"]
        return enriched

    def refresh_offline_states(self) -> None:
        """Sync offline/progress badges on currently displayed cards from ``EbookStore``."""
        if not self._cards:
            return
        by_id, by_url, by_identity = self._build_store_lookup()
        for card in self._cards:
            updated = self._enrich_with_store_state(card.item(), by_id, by_url, by_identity)
            card.set_item(updated)

    # ------------------------------------------------------------------ Grid rendering & EmptyState

    def _compute_column_count(self) -> int:
        vp = self.scroll_area.viewport()
        vw = vp.width() if vp is not None else self.width()
        if vw < 240:
            vw = max(vw, self.content_stack.width(), self.width() - 48)
        if self.isVisible() and 0 < vw < 684:
            return 1
        return 2

    def _maybe_reflow_columns(self) -> None:
        if not self._cards:
            return
        new_cols = self._compute_column_count()
        if new_cols == self._grid_cols:
            return
        self._grid_cols = new_cols
        self._place_cards_in_grid()

    @staticmethod
    def _item_identity_keys(item: dict[str, Any]) -> tuple[str, str, tuple[str, str]]:
        norm = normalize_book_card_dict(item)
        bid = str(norm.get("book_id") or "").strip()
        burl = str(norm.get("book_url") or norm.get("source_url") or "").strip()
        t_key = _norm_identity_part(norm.get("title") or "")
        a_key = _norm_identity_part(norm.get("author") or "")
        return bid, burl, (t_key, a_key)

    @staticmethod
    def _visual_item_signature(item: dict[str, Any]) -> tuple[Any, ...]:
        norm = normalize_book_card_dict(item)
        cov_bytes = norm.get("cover_bytes") or b""
        return (
            norm.get("title"),
            norm.get("author"),
            norm.get("category"),
            norm.get("source_name"),
            norm.get("intro"),
            tuple(norm.get("formats") or ()),
            norm.get("format_badge"),
            bool(norm.get("offline")),
            norm.get("status"),
            round(float(norm.get("progress_pct") or 0.0), 2),
            int(norm.get("total_chapters") or 0),
            norm.get("cover_url"),
            norm.get("cover_path"),
            len(cov_bytes),
            norm.get("pub_year"),
            norm.get("language"),
        )

    def _create_catalog_card(self, enriched: dict[str, Any]) -> EbookCatalogCard:
        card = EbookCatalogCard(
            enriched,
            self.grid_container,
            mode="horizontal",
            cover_pool=self.cover_pool,
            store=self.store,
        )
        card.read_requested.connect(self.open_book_requested.emit)
        card.cache_requested.connect(self.cache_book_requested.emit)
        card.export_requested.connect(self.export_book_requested.emit)
        card.cover_widget.clicked.connect(card._emit_read)
        return card

    def _clear_cards(self) -> None:
        self._grid_slots.clear()
        seen: set[int] = set()
        while self.grid_layout.count():
            li = self.grid_layout.takeAt(0)
            w = li.widget() if li is not None else None
            if w is not None:
                seen.add(id(w))
                retire_child_widget(w)
        for card in self._cards:
            if id(card) not in seen:
                retire_child_widget(card)
        self._cards.clear()

    def _place_cards_in_grid(self) -> None:
        cols = max(1, self._grid_cols)
        self.grid_layout.setColumnStretch(0, 1)
        self.grid_layout.setColumnStretch(1, 1 if cols > 1 else 0)

        desired_slots: dict[tuple[int, int], EbookCatalogCard] = {}
        desired_set = set(self._cards)
        for idx, card in enumerate(self._cards):
            if not is_qt_valid(card):
                continue
            row, col = divmod(idx, cols)
            desired_slots[(row, col)] = card

        for slot, old_card in list(self._grid_slots.items()):
            if not is_qt_valid(old_card):
                self._grid_slots.pop(slot, None)
                continue
            if desired_slots.get(slot) is not old_card:
                self.grid_layout.removeWidget(old_card)
                self._grid_slots.pop(slot, None)
                if old_card not in desired_set:
                    retire_child_widget(old_card)

        container_vis = self.grid_container.isVisible()
        for (row, col), card in desired_slots.items():
            if self._grid_slots.get((row, col)) is not card:
                self.grid_layout.addWidget(card, row, col)
                self._grid_slots[(row, col)] = card
            if card.isHidden() or (container_vis and not card.isVisible()):
                card.show()

    def _render_filtered_results(
        self,
        *,
        status_override: str = "",
        keep_skeleton_if_empty: bool = False,
    ) -> None:
        filtered = self._filter_items()
        if status_override:
            self.status_label.setText(status_override)
        else:
            n_sources = (
                1
                if self._active_source_id
                else max(self._queried_source_count, len(self._source_counts))
            )
            self.status_label.setText(f"已检索 {n_sources} 个书源 · 共 {len(filtered)} 本")

        if not filtered:
            self._clear_cards()
            if keep_skeleton_if_empty:
                self.content_stack.setCurrentWidget(self.loading_skeleton)
            else:
                self._show_contextual_empty_state()
            return

        by_id, by_url, by_identity = self._build_store_lookup()
        enriched_items = [
            self._enrich_with_store_state(raw_item, by_id, by_url, by_identity)
            for raw_item in filtered
        ]

        live_existing = [card for card in self._cards if is_qt_valid(card)]
        by_bid_url: dict[tuple[str, str], list[EbookCatalogCard]] = {}
        by_bid_map: dict[str, list[EbookCatalogCard]] = {}
        by_url_map: dict[str, list[EbookCatalogCard]] = {}
        by_ta_map: dict[tuple[str, str], list[EbookCatalogCard]] = {}
        for card in live_existing:
            c_bid, c_url, c_ta = self._item_identity_keys(card._item)
            if c_bid and c_url:
                by_bid_url.setdefault((c_bid, c_url), []).append(card)
            if c_bid:
                by_bid_map.setdefault(c_bid, []).append(card)
            if c_url:
                by_url_map.setdefault(c_url, []).append(card)
            if c_ta[0]:
                by_ta_map.setdefault(c_ta, []).append(card)

        used_ids: set[int] = set()

        def _claim(bucket: list[EbookCatalogCard] | None) -> EbookCatalogCard | None:
            if not bucket:
                return None
            for cand in bucket:
                if id(cand) not in used_ids:
                    used_ids.add(id(cand))
                    return cand
            return None

        resolved_cards: list[EbookCatalogCard | None] = [None] * len(enriched_items)

        # Pass 1: preserve existing card instances in place by book identity
        for idx, enriched in enumerate(enriched_items):
            e_bid, e_url, e_ta = self._item_identity_keys(enriched)
            matched = (
                (_claim(by_bid_url.get((e_bid, e_url))) if (e_bid and e_url) else None)
                or (_claim(by_bid_map.get(e_bid)) if e_bid else None)
                or (_claim(by_url_map.get(e_url)) if e_url else None)
                or (_claim(by_ta_map.get(e_ta)) if e_ta[0] else None)
            )
            if matched is not None:
                if self._visual_item_signature(matched._item) != self._visual_item_signature(enriched):
                    matched.set_item(enriched)
                else:
                    matched._item = normalize_book_card_dict(enriched)
                resolved_cards[idx] = matched

        # Pass 2: reuse any leftover live cards before allocating new widgets
        unused_cards = [c for c in live_existing if id(c) not in used_ids]
        unused_iter = iter(unused_cards)
        still_unused: list[EbookCatalogCard] = []

        final_cards: list[EbookCatalogCard] = []
        for idx, enriched in enumerate(enriched_items):
            existing_card = resolved_cards[idx]
            if existing_card is not None:
                final_cards.append(existing_card)
                continue
            recycled = next(unused_iter, None)
            if recycled is not None:
                recycled.set_selected(False)
                recycled.set_item(enriched)
                final_cards.append(recycled)
            else:
                final_cards.append(self._create_catalog_card(enriched))

        still_unused.extend(unused_iter)
        for surplus_card in still_unused:
            for slot, mapped in list(self._grid_slots.items()):
                if mapped is surplus_card:
                    self._grid_slots.pop(slot, None)
            retire_child_widget(surplus_card, self.grid_layout)

        self._cards = final_cards
        self.content_stack.setCurrentWidget(self.scroll_area)
        self._grid_cols = self._compute_column_count()
        self._place_cards_in_grid()
        if self._reset_scroll_on_next_render:
            self._reset_scroll_on_next_render = False
            self.scroll_area.verticalScrollBar().setValue(0)

    def _show_idle_empty_state(self) -> None:
        self._empty_action_mode = "browse_all"
        self.empty_state.set_content(
            "点击分类或搜索书籍",
            "支持免登录在线阅读、整书离线缓存与多格式转换导出",
            icon_name="book",
            action_text="浏览全部精选",
            secondary_text="书源管理",
        )
        self.content_stack.setCurrentWidget(self.empty_state)

    def _show_contextual_empty_state(self) -> None:
        if self._last_error:
            self._empty_action_mode = "retry"
            self.empty_state.set_content(
                "书源检索暂时不可用",
                "请检查网络连接，或在书源管理中测速探活并切换可用书源",
                icon_name="alert",
                action_text="重试",
                secondary_text="书源管理",
            )
        elif self._raw_items and (self._active_source_id or self.current_format_filter()):
            self._empty_action_mode = "reset_filters"
            self.empty_state.set_content(
                "当前筛选条件下暂无书籍",
                "可重置格式与书源筛选条件，查看本次检索到的其余书目",
                icon_name="layers",
                action_text="重置筛选",
                secondary_text="书源管理",
            )
        elif self._mode == "search" and self._active_query:
            self._empty_action_mode = "browse_all"
            self.empty_state.set_content(
                "未找到匹配书籍",
                "可尝试更换书名或作者关键词，或在书源管理中导入更多书源",
                icon_name="search",
                action_text="浏览全部精选",
                secondary_text="书源管理",
            )
        else:
            self._empty_action_mode = "retry"
            self.empty_state.set_content(
                "该分类下暂无可用书目",
                "可切换其他题材分类，或在书源管理中启用并导入更多书源",
                icon_name="book",
                action_text="重新加载",
                secondary_text="书源管理",
            )
        self.content_stack.setCurrentWidget(self.empty_state)

    def _on_empty_primary_action(self) -> None:
        if self._empty_action_mode == "reset_filters":
            self._active_source_id = ""
            self._sync_source_pill_checked()
            if self.format_combo.currentIndex() != 0:
                self.format_combo.blockSignals(True)
                self.format_combo.setCurrentIndex(0)
                self.format_combo.blockSignals(False)
            self._render_filtered_results()
            return
        if self._empty_action_mode == "retry":
            if self._mode == "search" and self._active_query:
                self.run_search(self._active_query, source_id=self._active_source_id, page=self._active_page)
            else:
                self.load_category(
                    self._active_category or "all",
                    source_id=self._active_source_id,
                    page=self._active_page,
                )
            return
        self.load_category("all")


__all__ = ["EbookDiscoverSection"]

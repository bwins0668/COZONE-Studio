"""聚合视频 (vhub) portal section (v0.95): active multi-source bar, HiDPI 16:9 card wall,
two-tier ad-free stream resolution, and standalone native player playback.

Key architectural invariants:
* ``has_native_surface()`` returns ``False`` — zero embedded ``QWebEngineView``
  in the section stack, restoring ``DbPortalOverlay`` 215ms veil and
  ``DbSectionStack`` 190ms ``FadeSlideStack`` transitions.
* Zero top-level ``PySide6.QtWebEngine*`` imports — 100% Lite-safe.
* Nothing is requested over the network until ``on_enter`` / explicit user action.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from dataclasses import replace
import inspect
import logging
import os
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit, urlunsplit
import weakref

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPoint, SIGNAL, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...core import vhub_registry
from ...core.vhub_registry import VhubAlternateSource, find_alternate_vhub_sources
from ...core.search_history_store import EphemeralSearchHistory
from ...core.vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamResult,
    VhubVideoItem,
    extract_av_code,
    filter_compliant_catalog_page,
    is_compliant_vhub_text,
    validate_vhub_url,
)
from ...core.vhub_resolver import VhubCatalogLoader, VhubStreamResolver
from ..qthreads import FnWorker, disconnect_all, release
from .db_section import DbSectionPage
from .motion import motion_enabled
from .search_history_bar import SearchHistoryBar
from .section_kit import Pager, PictureQueue, StateLine
from .theme import studio_theme
from .vhub_browser import (
    VhubCookieJar,
    VhubGateDialog,
    _ensure_wcag_contrast,
    _is_valid_qobject,
    make_vhub_profile,
    redact_log_text,
    redact_sensitive_url,
    should_block_vhub_request,
    webengine_available,
)
from .vhub_player_bridge import VhubPlayerBridge

try:
    from .section_kit import safe_disconnect as _safe_disconnect
except ImportError:  # fallback before canonical section_kit safe_disconnect is present
    from .vhub_browser import _safe_disconnect
from .vhub_widgets import (
    HOVER_PREVIEW_DELAY_MS,
    VhubAltSourceStrip,
    VhubCardDelegate,
    VhubCardModel,
    VhubCardView,
    VhubGridSkeleton,
    VhubSourceBar,
    VhubSourceDrawer,
    _VhubHoverPreviewOverlay,
)
from .widgets import EmptyState, PillSegment

if TYPE_CHECKING:  # pragma: no cover - typing only
    from PySide6.QtWebEngineCore import QWebEngineProfile

logger = logging.getLogger(__name__)

KEY = "vhub"
_MAX_INLINE_CATS = 6
_STREAM_CACHE_MAX = 48
_STREAM_CACHE_TTL_S = 600.0
_CATALOG_CACHE_MAX = 64
_CATALOG_CACHE_TTL_S = 300.0
_SCROLL_COVER_THROTTLE_MS = 60
_SCROLL_OVERSCAN_COUNT = 8
_INFINITE_SCROLL_THRESHOLD = 0.78
_MAX_EMPTY_APPEND_STREAK = 2
_HOVER_PRERESOLVE_DELAY_MS = 400
_RESOLVE_CANCEL_DEBOUNCE_S = 0.45
_FEDERATED_MAX_WORKERS = 16
_FEDERATED_WAVE_BUDGET_S = 2.6
_CATALOG_WATCHDOG_DEFAULT_MS = 2_800
_VERIFY_COOKIE_NAMES = frozenset({"cf_clearance", "__cf_bm", "cf_chl_2", "age_verified", "over18"})


def _normalize_dedup_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
        scheme = (sp.scheme or "").lower()
        netloc = (sp.netloc or "").lower()
        path = (sp.path or "").rstrip("/")
        return urlunsplit((scheme, netloc, path, sp.query, ""))
    except ValueError:
        return raw.rstrip("/").lower()


def mount_vhub_section(portal) -> "VhubSection":
    """DbSectionProvider factory: portal overlay -> section page."""
    return VhubSection(host=getattr(portal, "_studio", None))


class VhubSection(DbSectionPage):
    """The 聚合视频 portal section page (v0.95 native-player workflow)."""

    section_key = KEY
    HOVER_PREVIEW_DELAY_MS = HOVER_PREVIEW_DELAY_MS
    _fed_site_result = Signal(str, str, str, object, int, int)  # req_id, site_key, site_title, items|None, done, total
    _cache_event_signal = Signal(str)
    alternate_sources_ready = Signal(object, list)  # target item, list[VhubAlternateSource]

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        host: QWidget | None = None,
        catalog_loader: VhubCatalogLoader | None = None,
        stream_resolver: VhubStreamResolver | None = None,
        player_bridge: VhubPlayerBridge | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("dbVhubSection")
        self._host = host
        self._profile: "QWebEngineProfile | None" = None
        self._cookie_jar: VhubCookieJar | None = None
        self._cookie_store_hooked: Any = None
        self._source_drawer: VhubSourceDrawer | None = None
        self._gate_dialog: VhubGateDialog | None = None
        self._ctx_menu: QMenu | None = None
        self._cache_unbind: Callable[[], None] | None = None
        self._cache_mgr_ref: Callable[[], Any | None] = lambda: None
        self._stream_cache: OrderedDict[tuple[str, str], tuple[float, VhubStreamResult]] = OrderedDict()
        self._catalog_cache: OrderedDict[tuple[str, str, int, str], tuple[float, float, VhubCatalogPage]] = OrderedDict()
        self._swr_active_key: tuple[str, str, int, str] | None = None
        self._displayed_query_sig: tuple[str, str, int, str] | None = None
        self._displayed_cached_at: float | None = None
        self._req_sig_map: dict[str, tuple[str, str, int, str]] = {}
        self._canceled_req_ids: set[str] = set()
        self._interrupted_catalog_query: tuple[str, str, int, str] | None = None

        self._sources: list[Any] = []
        self._current_key: str = ""
        self._categories: list[VhubCategory] = []
        self._category: str = ""
        self._query: str = ""
        self._search_history = EphemeralSearchHistory(max_items=8)
        self._page: int = 1
        self._has_next: bool = False
        self._first_enter: bool = True

        self._catalog_seq: int = 0
        self._catalog_req_id: str = ""
        self._append_gen: int = 0
        self._append_loader_gen: int = 0
        self._append_worker: FnWorker | None = None
        self._append_cancel_ev: threading.Event | None = None
        self._append_loader: VhubCatalogLoader | None = None
        self._append_req_id: str = ""
        self._append_target_page: int = 0
        self._append_target_site: str = ""
        self._append_target_sig: tuple[str, str, int, str] | None = None
        self._empty_append_streak: int = 0
        self._cover_gen: int = 0
        self._fed_worker: FnWorker | None = None
        self._fed_cancel_ev: threading.Event | None = None
        self._federated_active: bool = False
        self._fast_maccms_only: bool = False
        self._fast_maccms_top_k: int = 8
        self._fed_items: list[VhubVideoItem] = []
        self._fed_seen_urls: set[str] = set()
        self._fed_seen_keys: set[tuple[str, str]] = set()
        self._fed_site_titles: dict[str, str] = {}
        self._stream_req_id: str = ""
        self._resolving_item: VhubVideoItem | None = None
        self._resolving_started_at: float = 0.0
        self._resolving_cross_site: bool = False
        self._resolving_resume_ms: int = 0
        self._alt_target_item: VhubVideoItem | None = None
        self._alt_sources: list[VhubAlternateSource] = []
        self._alt_resume_position_ms: int = 0
        self._alt_worker: FnWorker | None = None
        self._alt_cancel_ev: threading.Event | None = None
        self._alt_gen: int = 0
        self._hover_preresolve_enabled: bool | None = None
        self._hover_preresolve_row: int = -1
        self._hover_preresolve_worker: FnWorker | None = None
        self._hover_preresolve_key: tuple[str, str] | None = None
        self._hover_preresolve_item: VhubVideoItem | None = None
        self._hover_preresolve_gen: int = 0
        self._hover_preresolve_lock = threading.Lock()
        self._hover_preresolve_ready: dict[tuple[str, str], tuple[VhubVideoItem, VhubStreamResult]] = {}
        self._hover_preresolve_promoted: tuple[VhubVideoItem, bool, int] | None = None
        self._prewarm_bound_signals: list[tuple[weakref.ref[Any], Any]] = []
        self._next_prewarm_gen: int = 0
        self._next_prewarm_worker: FnWorker | None = None
        self._next_prewarm_inflight_key: tuple[str, str] | None = None
        self._next_prewarmed_key: tuple[str, str] | None = None
        self._next_prewarmed_url: str = ""
        self._retry_action: Callable[[], None] = self._load_catalog
        self._empty_action: Callable[[], None] = self._load_catalog
        self._empty_secondary_action: Callable[[], None] | None = None
        self._pending_challenge_url: str = ""
        self._pending_challenge_kind: str = "cloudflare"
        self._pending_challenge_keyword: str = ""
        self._pending_challenge_retry: Callable[[], None] | None = None

        self._scroll_cover_timer = QTimer(self)
        self._scroll_cover_timer.setSingleShot(True)
        self._scroll_cover_timer.setInterval(_SCROLL_COVER_THROTTLE_MS)
        self._scroll_cover_timer.timeout.connect(self._on_scroll_cover_timeout)

        self._hover_preresolve_timer = QTimer(self)
        self._hover_preresolve_timer.setSingleShot(True)
        self._hover_preresolve_timer.setInterval(_HOVER_PRERESOLVE_DELAY_MS)
        self._hover_preresolve_timer.timeout.connect(self._on_hover_preresolve_timeout)

        self._catalog_timeout_ms: int = _CATALOG_WATCHDOG_DEFAULT_MS
        self._federated_budget_s: float = _FEDERATED_WAVE_BUDGET_S
        self._catalog_watchdog = QTimer(self)
        self._catalog_watchdog.setSingleShot(True)
        self._catalog_watchdog.timeout.connect(self._on_catalog_watchdog_timeout)

        self._cache_badge_timer = QTimer(self)
        self._cache_badge_timer.setSingleShot(True)
        self._cache_badge_timer.setInterval(80)
        self._cache_badge_timer.timeout.connect(self._on_cache_badge_refresh_timeout)
        self._cache_event_signal.connect(self._on_cache_event_queued, Qt.QueuedConnection)

        self._fed_site_result.connect(self._on_fed_site_result, Qt.QueuedConnection)

        # Core async controllers
        self.catalog_loader = catalog_loader if catalog_loader is not None else VhubCatalogLoader(self)
        self.catalog_loader.loaded.connect(self._on_catalog_loaded)
        self.catalog_loader.challenge_required.connect(self._on_catalog_challenge)
        self.catalog_loader.failed.connect(self._on_catalog_failed)

        self.stream_resolver = stream_resolver if stream_resolver is not None else VhubStreamResolver(self)
        self.stream_resolver.resolved.connect(self._on_stream_resolved)
        self.stream_resolver.challenge_required.connect(self._on_stream_challenge)
        self.stream_resolver.failed.connect(self._on_stream_failed)

        self.player_bridge = player_bridge if player_bridge is not None else VhubPlayerBridge(host=host, parent=self)
        if hasattr(self.player_bridge, "set_cache_options"):
            self.player_bridge.set_cache_options(section_key=KEY)
        self.player_bridge.resolve_item_requested.connect(self._on_player_resolve_next)
        if hasattr(self.player_bridge, "playback_started"):
            pb_started = getattr(self.player_bridge, "playback_started", None)
            if pb_started is not None and callable(getattr(pb_started, "connect", None)):
                pb_started.connect(self._on_bridge_playback_started)
        if hasattr(self.player_bridge, "player_closed"):
            self.player_bridge.player_closed.connect(self._on_player_closed)
        if hasattr(self.player_bridge, "fast_maccms_fallback_requested"):
            self.player_bridge.fast_maccms_fallback_requested.connect(self._on_bridge_fast_maccms_fallback)

        # DPR-aware cover queue (12-thread bounded pool, 2x of 320x180 for crisp HiDPI supersampling)
        self.covers = PictureQueue(
            self._fetch_cover,
            limit=12,
            budget=48 << 20,
            size=(640, 360),
            parent=self,
        )
        self.covers.ready.connect(self._on_cover_ready)

        self._build_ui()
        self._bind_theme()
        self._bind_cache_listener()
        self._bind_player_prewarm_signal()
        self._refresh_sources(preserve_current=False)
        self.refresh_cache_dir_hint()

    # ------------------------------------------------------------------ UI construction
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(8)

        # Row 1: Single-row active source strip + pinned 「源管理」 trigger
        self.source_bar = VhubSourceBar(self)
        self.source_bar.source_selected.connect(self._on_source_selected)
        self.source_bar.manage_requested.connect(self.open_source_drawer)
        root.addWidget(self.source_bar)

        # Row 2: Dynamic category pills (+ overflow combo) + unified 32px search bar + cache controls + preview + refresh
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(6)

        self._cat_host = QWidget(self)
        self._cat_host.setFixedHeight(32)
        self._cat_lay = QHBoxLayout(self._cat_host)
        self._cat_lay.setContentsMargins(0, 0, 0, 0)
        self._cat_lay.setSpacing(6)
        self._seg: PillSegment | None = None
        self._more_cat: QComboBox | None = None
        toolbar.addWidget(self._cat_host, 0, Qt.AlignVCenter)
        toolbar.addStretch(1)

        # Unified 32px search bar with integrated borderless scope segment
        self._search_box = QFrame(self)
        self._search_box.setObjectName("cinemaSearchBox")
        self._search_box.setFixedHeight(32)
        self._search_box.setMinimumWidth(200)
        self._search_box.setMaximumWidth(360)
        s_lay = QHBoxLayout(self._search_box)
        s_lay.setContentsMargins(2, 1, 2, 1)
        s_lay.setSpacing(2)

        self.search_edit = QLineEdit(self._search_box)
        self.search_edit.setObjectName("vhubSearchInput")
        self.search_edit.setAccessibleName("搜索视频")
        self.search_edit.setPlaceholderText("")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setFixedHeight(28)
        self.search_edit.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0 4px 0 6px; }")
        self._search_icon_action = self.search_edit.addAction(
            studio_theme.icon("search", "subtle", 14),
            QLineEdit.LeadingPosition,
        )
        self.search_edit.returnPressed.connect(self._on_search)
        s_lay.addWidget(self.search_edit, 1)

        self.search_scope_btn = QPushButton("本站", self._search_box)
        self.search_scope_btn.setObjectName("vhubSearchScopeBtn")
        self.search_scope_btn.setCheckable(True)
        self.search_scope_btn.setChecked(False)
        self.search_scope_btn.setAutoDefault(False)
        self.search_scope_btn.setMinimumWidth(52)
        self.search_scope_btn.setFixedHeight(28)
        self.search_scope_btn.setCursor(Qt.PointingHandCursor)
        self.search_scope_btn.setToolTip("切换本站或全源搜索")
        self.search_scope_btn.setAccessibleName("切换搜索范围")
        self.search_scope_btn.toggled.connect(self._on_search_scope_toggled)
        s_lay.addWidget(self.search_scope_btn)

        self.search_btn = QPushButton("搜索", self._search_box)
        self.search_btn.setObjectName("vhubSearchBtn")
        self.search_btn.setProperty("tier", "primary")
        self.search_btn.setAutoDefault(False)
        self.search_btn.setFixedSize(56, 26)
        self.search_btn.setStyleSheet("QPushButton { padding: 0px 10px; border-radius: 7px; }")
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.setAccessibleName("搜索")
        self.search_btn.clicked.connect(self._on_search)
        s_lay.addWidget(self.search_btn)
        toolbar.addWidget(self._search_box, 0, Qt.AlignVCenter)

        # Local cache directory picker & batch page cache controls (compact at 940px)
        self._cache_dir_btn = QPushButton("缓存目录", self)
        self._cache_dir_btn.setObjectName("vhubCacheDirBtn")
        self._cache_dir_btn.setProperty("tier", "subtle")
        self._cache_dir_btn.setAutoDefault(False)
        self._cache_dir_btn.setFixedHeight(32)
        self._cache_dir_btn.setIconSize(QSize(13, 13))
        self._cache_dir_btn.setCursor(Qt.PointingHandCursor)
        self._cache_dir_btn.setToolTip("选择本地缓存目录")
        self._cache_dir_btn.setAccessibleName("缓存目录")
        self._cache_dir_btn.clicked.connect(self._on_pick_cache_dir)
        toolbar.addWidget(self._cache_dir_btn, 0, Qt.AlignVCenter)

        self._cache_page_btn = QPushButton("缓存本页", self)
        self._cache_page_btn.setObjectName("vhubCachePageBtn")
        self._cache_page_btn.setProperty("tier", "subtle")
        self._cache_page_btn.setAutoDefault(False)
        self._cache_page_btn.setFixedHeight(32)
        self._cache_page_btn.setIconSize(QSize(13, 13))
        self._cache_page_btn.setCursor(Qt.PointingHandCursor)
        self._cache_page_btn.setToolTip("缓存本页全部视频")
        self._cache_page_btn.setAccessibleName("缓存本页")
        self._cache_page_btn.clicked.connect(self._on_cache_current_page)
        toolbar.addWidget(self._cache_page_btn, 0, Qt.AlignVCenter)

        # Optional muted hover preview toggle (default OFF to avoid unsolicited bandwidth)
        self.preview_btn = QPushButton("预览", self)
        self.preview_btn.setObjectName("vhubPreviewToggleBtn")
        self.preview_btn.setProperty("tier", "subtle")
        self.preview_btn.setCheckable(True)
        self.preview_btn.setChecked(False)
        self.preview_btn.setAutoDefault(False)
        self.preview_btn.setFixedHeight(32)
        self.preview_btn.setIconSize(QSize(13, 13))
        self.preview_btn.setCursor(Qt.PointingHandCursor)
        self.preview_btn.setToolTip("悬停静音预览")
        self.preview_btn.setAccessibleName("悬停静音预览")
        self.preview_btn.toggled.connect(self._on_preview_toggled)
        toolbar.addWidget(self.preview_btn, 0, Qt.AlignVCenter)

        # Refresh button
        self.refresh_btn = QPushButton(self)
        self.refresh_btn.setObjectName("vhubRefreshBtn")
        self.refresh_btn.setProperty("tier", "ghost")
        self.refresh_btn.setAutoDefault(False)
        self.refresh_btn.setFixedSize(32, 32)
        self.refresh_btn.setIconSize(QSize(15, 15))
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.setToolTip("刷新当前目录")
        self.refresh_btn.setAccessibleName("刷新目录")
        self.refresh_btn.clicked.connect(self._on_refresh)
        toolbar.addWidget(self.refresh_btn, 0, Qt.AlignVCenter)

        root.addLayout(toolbar)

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

        # Row 3: StateLine with retry + inline on-demand 「站点验证」 & 「高速直连源搜同款 / 切换最快直连源」 buttons
        self.state = StateLine(self)
        self.state.retry.connect(self._on_retry)
        self.verify_btn = QPushButton("站点验证", self.state)
        self.verify_btn.setObjectName("vhubVerifyBtn")
        self.verify_btn.setProperty("pill", True)
        self.verify_btn.setAutoDefault(False)
        self.verify_btn.setCursor(Qt.PointingHandCursor)
        self.verify_btn.setToolTip("打开站点验证窗口")
        self.verify_btn.setAccessibleName("站点验证")
        self.verify_btn.clicked.connect(self._reopen_gate_dialog)
        self.verify_btn.hide()

        self.fast_direct_btn = QPushButton("高速直连源搜同款", self.state)
        self.fast_direct_btn.setObjectName("vhubFastDirectBtn")
        self.fast_direct_btn.setProperty("pill", True)
        self.fast_direct_btn.setAutoDefault(False)
        self.fast_direct_btn.setCursor(Qt.PointingHandCursor)
        self.fast_direct_btn.setToolTip("直连源搜同款或切最快源")
        self.fast_direct_btn.setAccessibleName("高速直连源搜同款")
        self.fast_direct_btn.clicked.connect(self._on_challenge_fast_direct_clicked)
        self.fast_direct_btn.hide()

        self.alt_source_btn = QPushButton("快速换源", self.state)
        self.alt_source_btn.setObjectName("vhubAltSourceBtn")
        self.alt_source_btn.setProperty("pill", True)
        self.alt_source_btn.setAutoDefault(False)
        self.alt_source_btn.setCursor(Qt.PointingHandCursor)
        self.alt_source_btn.setToolTip("查找健康备用源")
        self.alt_source_btn.setAccessibleName("快速换源")
        self.alt_source_btn.clicked.connect(self._on_alt_source_btn_clicked)
        self.alt_source_btn.hide()

        state_lay = self.state.layout()
        if state_lay is not None:
            insert_idx = max(1, state_lay.count() - 1)
            state_lay.insertWidget(insert_idx, self.verify_btn)
            state_lay.insertWidget(insert_idx + 1, self.fast_direct_btn)
            state_lay.insertWidget(insert_idx + 2, self.alt_source_btn)
        root.addWidget(self.state)

        self.alt_source_strip = VhubAltSourceStrip(self, position_provider=self.current_position_ms)
        self.alt_source_strip.alternate_selected_at.connect(self._on_alternate_selected)
        self.alt_source_strip.alternate_selected.connect(self._on_alternate_selected_compat)
        self.alt_source_strip.dismissed.connect(self.clear_alternate_sources)
        root.addWidget(self.alt_source_strip)

        # Row 4: Content switcher (VhubGridSkeleton / VhubCardView / EmptyState)
        self.body_stack = QStackedWidget(self)
        self.body_stack.setObjectName("vhubBodyStack")

        self.skeleton = VhubGridSkeleton(self.body_stack, rows=3)
        self.card_model = VhubCardModel(self)
        self.card_delegate = VhubCardDelegate(self.body_stack)
        self.card_delegate.set_providers(site_label_provider=self._card_site_label)
        self.card_view = VhubCardView(self.card_model, self.card_delegate, self.body_stack)
        self._hover_preview = _VhubHoverPreviewOverlay(
            self.card_view,
            self,
            is_enabled_fn=lambda: bool(self.preview_btn.isChecked()),
            headers_fn=self._preview_headers_for_item,
            upstream_proxy_fn=self._resolve_upstream_proxy,
        )
        self.card_view.hovered_row_changed.connect(self._hover_preview.on_hover_changed)
        self.card_view.hovered_row_changed.connect(self._on_card_hovered_for_preresolve)
        self.card_view.clicked.connect(self._on_card_clicked)
        self.card_view.download_requested.connect(self._on_card_download_requested)
        self.card_view.card_context_menu_requested.connect(self._on_card_context_menu)
        self.card_view.verticalScrollBar().valueChanged.connect(self._on_cards_scrolled)
        self.card_view.metrics_changed.connect(self._on_card_metrics_changed)
        self.card_model.modelReset.connect(self.stop_hover_preview)
        self.card_view.installEventFilter(self)
        self.card_view.viewport().installEventFilter(self)

        self.empty_state = EmptyState(
            "暂无视频",
            "选择上方视频源或打开源管理添加可用源",
            icon_name="tv",
            action_text="重试",
            on_action=self._on_empty_primary,
            on_secondary=self._on_empty_secondary,
            parent=self.body_stack,
        )
        self.empty_state.title_lbl.setTextFormat(Qt.PlainText)
        self.empty_state.sub_lbl.setTextFormat(Qt.PlainText)

        self.body_stack.addWidget(self.skeleton)
        self.body_stack.addWidget(self.card_view)
        self.body_stack.addWidget(self.empty_state)
        self.body_stack.setCurrentWidget(self.card_view)
        root.addWidget(self.body_stack, 1)

        # Row 5: Pager
        self.pager = Pager(self)
        self.pager.changed.connect(self._on_page)
        root.addWidget(self.pager)

        self._apply_icons()

    def _bind_theme(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            _safe_disconnect(studio_theme.theme_changed, _on_theme)

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._apply_icons()
                w.card_view.viewport().update()
                w.skeleton.update()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _apply_icons(self) -> None:
        self._search_icon_action.setIcon(studio_theme.icon("search", "subtle", 14))
        self.refresh_btn.setIcon(studio_theme.icon("sync", "muted", 15))
        self.verify_btn.setIcon(studio_theme.icon("shield", "muted", 13))
        if hasattr(self, "_cache_dir_btn"):
            self._cache_dir_btn.setIcon(studio_theme.icon("folder", "muted", 13))
        if hasattr(self, "_cache_page_btn"):
            self._cache_page_btn.setIcon(studio_theme.icon("download", "muted", 13))
        if self._ctx_menu is not None:
            self._style_context_menu(self._ctx_menu)
        if self.preview_btn.isChecked():
            self.preview_btn.setIcon(studio_theme.icon("play", "accent", 13))
        else:
            self.preview_btn.setIcon(studio_theme.icon("volume_mute", "muted", 13))
        div = studio_theme.token("divider")
        inp_bg = studio_theme.color("input")
        hov_bg = studio_theme.color("hover")
        acc_bg_c = studio_theme.color("accent_bg")
        muted_c = _ensure_wcag_contrast(studio_theme.color("muted"), inp_bg, 4.5)
        text_c = _ensure_wcag_contrast(studio_theme.color("text"), hov_bg, 4.5)
        acc_c = _ensure_wcag_contrast(studio_theme.color("accent"), acc_bg_c, 4.5)
        self.search_scope_btn.setStyleSheet(
            "QPushButton#vhubSearchScopeBtn {"
            " background: transparent;"
            " border: none;"
            f" border-left: 1px solid {div};"
            " border-radius: 0px;"
            " padding: 0px 10px;"
            f" color: {muted_c.name()};"
            " font-weight: 500;"
            " }"
            "QPushButton#vhubSearchScopeBtn:hover {"
            f" background: {hov_bg.name()};"
            f" color: {text_c.name()};"
            " }"
            "QPushButton#vhubSearchScopeBtn:checked {"
            f" background: {acc_bg_c.name()};"
            f" color: {acc_c.name()};"
            " font-weight: 600;"
            " }"
        )
        pill_bg_c = studio_theme.color("card2" if studio_theme.is_dark else "card")
        pill_fg_c = _ensure_wcag_contrast(studio_theme.color("accent"), pill_bg_c, 4.5)
        verify_fg_c = _ensure_wcag_contrast(studio_theme.color("text"), pill_bg_c, 4.5)
        border_tok = studio_theme.token("qss_border")
        self.verify_btn.setStyleSheet(
            "QPushButton#vhubVerifyBtn {"
            f" background: {pill_bg_c.name()};"
            f" color: {verify_fg_c.name()};"
            f" border: 1px solid {border_tok};"
            " border-radius: 12px;"
            " padding: 2px 10px;"
            " font-weight: 500;"
            " }"
            "QPushButton#vhubVerifyBtn:hover {"
            f" background: {hov_bg.name()};"
            f" color: {text_c.name()};"
            " }"
        )
        self.fast_direct_btn.setIcon(
            studio_theme.icon("play", "accent", 12, color_override=pill_fg_c.name())
        )
        self.fast_direct_btn.setStyleSheet(
            "QPushButton#vhubFastDirectBtn {"
            f" background: {pill_bg_c.name()};"
            f" color: {pill_fg_c.name()};"
            f" border: 1px solid {border_tok};"
            " border-radius: 12px;"
            " padding: 2px 10px;"
            " font-weight: 600;"
            " }"
            "QPushButton#vhubFastDirectBtn:hover {"
            f" background: {hov_bg.name()};"
            f" color: {text_c.name()};"
            " }"
        )
        if hasattr(self, "alt_source_btn"):
            self.alt_source_btn.setIcon(
                studio_theme.icon("sync", "accent", 12, color_override=pill_fg_c.name())
            )
            self.alt_source_btn.setStyleSheet(
                "QPushButton#vhubAltSourceBtn {"
                f" background: {pill_bg_c.name()};"
                f" color: {pill_fg_c.name()};"
                f" border: 1px solid {border_tok};"
                " border-radius: 12px;"
                " padding: 2px 10px;"
                " font-weight: 600;"
                " }"
                "QPushButton#vhubAltSourceBtn:hover {"
                f" background: {hov_bg.name()};"
                f" color: {text_c.name()};"
                " }"
            )
        if hasattr(self, "alt_source_strip"):
            self.alt_source_strip.apply_theme()
        sec_btn = getattr(self.empty_state, "secondary_btn", None)
        if sec_btn is not None:
            sec_btn.setIcon(studio_theme.icon("play", "accent", 12, color_override=pill_fg_c.name()))
            sec_btn.setStyleSheet(
                "QPushButton {"
                f" background: {pill_bg_c.name()};"
                f" color: {pill_fg_c.name()};"
                f" border: 1px solid {border_tok};"
                " border-radius: 8px;"
                " padding: 5px 14px;"
                " font-weight: 600;"
                " }"
                "QPushButton:hover {"
                f" background: {hov_bg.name()};"
                f" color: {text_c.name()};"
                " }"
            )

    # ------------------------------------------------------------------ properties
    def apply_theme(self) -> None:
        self._apply_icons()

    @property
    def preview_enabled(self) -> bool:
        return bool(self.preview_btn.isChecked())

    @preview_enabled.setter
    def preview_enabled(self, enabled: bool) -> None:
        self.preview_btn.setChecked(bool(enabled))

    @property
    def current_source_key(self) -> str:
        return self._current_key

    @property
    def is_preview_active(self) -> bool:
        return self._hover_preview.is_preview_active

    @property
    def active_preview_row(self) -> int:
        return self._hover_preview.active_preview_row

    @property
    def active_preview_url(self) -> str:
        return self._hover_preview.active_preview_url

    def stop_hover_preview(self, *, preserve_cache: bool = False) -> None:
        """Immediately stop any pending or running muted hover video preview (0 ms).

        Never invalidates in-memory resolved stream cache entries in ``self._stream_cache``.
        """
        hp = getattr(self, "_hover_preview", None)
        if hp is None:
            return
        try:
            hp.stop(preserve_cache=preserve_cache)
        except TypeError:
            hp.stop()

    def _resolve_upstream_proxy(self) -> str | None:
        host = self._host
        if host is None:
            return None
        try:
            settings = getattr(host, "s", None)
            if settings is None:
                return None
            proxy_for = getattr(settings, "proxy_for", None)
            if callable(proxy_for):
                val = proxy_for("sites")
                return str(val).strip() or None if val else None
            effective = getattr(settings, "effective_proxy", None)
            if callable(effective):
                val = effective()
                return str(val).strip() or None if val else None
        except Exception:  # noqa: BLE001
            return None
        return None

    def _adapter_for_item(self, item: Any) -> VhubSiteAdapter | None:
        site_key = str(getattr(item, "site_key", "") or "").strip()
        if site_key:
            return vhub_registry.get_adapter(site_key)
        return self._current_adapter()

    def _preview_headers_for_item(self, item: Any) -> tuple[dict[str, str], bool]:
        preview_url = str(getattr(item, "preview_url", "") or "").strip()
        item_url = str(getattr(item, "url", "") or "").strip()
        adapter = self._adapter_for_item(item)
        headers: dict[str, str] = {"User-Agent": DEFAULT_DESKTOP_UA}
        cover_hdrs = getattr(item, "cover_headers_dict", None)
        if callable(cover_hdrs):
            for k, v in cover_hdrs().items():
                if k and v:
                    headers[str(k)] = str(v)
        if adapter is not None:
            try:
                for k, v in (adapter.stream_headers(preview_url, referer_url=item_url) or {}).items():
                    if k and v:
                        headers[str(k)] = str(v)
            except Exception:  # noqa: BLE001
                pass
        cookies = self._cookies_for(preview_url) or self._cookies_for(item_url)
        if cookies and not any(k.lower() == "cookie" for k in headers):
            cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v is not None)
            if cookie_header:
                headers["Cookie"] = cookie_header
        allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
        return headers, allow_lb

    def _site_title_for(self, site_key: str) -> str:
        key = str(site_key or "").strip()
        if not key:
            return ""
        cached = self._fed_site_titles.get(key)
        if cached:
            return cached
        for src in self._sources:
            if getattr(src, "key", "") == key:
                title = str(getattr(src, "title", "") or "").strip()
                if title:
                    return title
        adapter = vhub_registry.get_adapter(key)
        if adapter is not None and getattr(adapter, "title", ""):
            return str(adapter.title).strip()
        return key

    def _card_site_label(self, item: Any) -> str:
        site_key = str(getattr(item, "site_key", "") or "").strip()
        if not site_key:
            return ""
        if self._federated_active or (self._current_key and site_key != self._current_key):
            return self._site_title_for(site_key)
        return ""

    def _on_cards_scrolled(self, *_args) -> None:
        self.stop_hover_preview()
        self._cancel_hover_preresolve()
        if not self._db_section_shut:
            self._scroll_cover_timer.start(_SCROLL_COVER_THROTTLE_MS)
            self._maybe_trigger_infinite_scroll()

    def _on_scroll_cover_timeout(self) -> None:
        if self._db_section_shut or not self.isVisible():
            return
        self._want_covers()

    def _on_card_metrics_changed(self, *_args) -> None:
        self.stop_hover_preview()
        if not self._db_section_shut and self.isVisible():
            self._scroll_cover_timer.start(0)

    # ------------------------------------------------------------------ DbSectionPage lifecycle
    def has_native_surface(self) -> bool:
        """Strictly False: no embedded QWebEngineView, restoring 215ms veil & 190ms transitions."""
        return False

    def set_catalog_timeout_ms(self, timeout_ms: int) -> None:
        self._catalog_timeout_ms = max(0, int(timeout_ms))
        if self._catalog_req_id:
            self._start_catalog_watchdog()
        else:
            self._catalog_watchdog.stop()

    def set_federated_budget_s(self, budget_s: float) -> None:
        """Set bounded wall-clock budget (seconds) for interactive federated search waves."""
        self._federated_budget_s = max(0.05, float(budget_s))

    def _start_catalog_watchdog(self) -> None:
        self._catalog_watchdog.stop()
        if self._catalog_timeout_ms > 0 and self._catalog_req_id:
            self._catalog_watchdog.start(self._catalog_timeout_ms)

    def _on_catalog_watchdog_timeout(self) -> None:
        if self._db_section_shut or not self._catalog_req_id:
            return
        if self._federated_active and self._fed_items:
            self._cancel_catalog_load()
            self.pager.set(1, False)
            self.body_stack.setCurrentWidget(self.card_view)
            self.state.show()
            self.state.set(f"全源共 {len(self._fed_items)} 条（已跳过超时源）", retry=False)
            return
        self._cancel_catalog_load()
        self._present_catalog_failure("请求超时，请点击重试")

    def on_enter(self, params: dict | None = None) -> None:
        params = dict(params or {})
        self._refresh_sources(preserve_current=True)
        self._bind_cache_listener()
        self.refresh_cache_dir_hint()
        self.refresh_cache_badges()
        fast_kw = str(params.get("fast_maccms_query") or params.get("vhub_code") or "").strip()
        if fast_kw:
            self._first_enter = False
            self._interrupted_catalog_query = None
            self.search_across_fast_maccms(fast_kw)
            return
        want = str(params.get("source") or params.get("module") or "").strip()
        if want and want in self.source_bar.source_keys():
            self._first_enter = False
            self._interrupted_catalog_query = None
            if want == self._current_key and self._catalog_req_id:
                return
            self._select_source(want, force_reload=True)
            return
        if self._first_enter:
            self._first_enter = False
            self._interrupted_catalog_query = None
            first_key = self._pick_initial_source()
            if first_key:
                self._select_source(first_key, force_reload=True)
            else:
                self._show_no_sources_empty()
            return
        if not self._current_key and self.source_bar.source_keys():
            self._interrupted_catalog_query = None
            self._select_source(self._pick_initial_source(), force_reload=True)
            return
        if self._catalog_req_id:
            return
        if self._interrupted_catalog_query is not None:
            self._interrupted_catalog_query = None
            if self._current_key and self._current_key in self.source_bar.source_keys():
                self._load_catalog()
            elif self.source_bar.source_keys():
                self._select_source(self._pick_initial_source(), force_reload=True)
            else:
                self._show_no_sources_empty()

    def _close_gate_dialog(self) -> None:
        dlg = self._gate_dialog
        if dlg is None:
            return
        try:
            if dlg.isVisible():
                dlg.reject()
            else:
                stop_page = getattr(dlg, "_stop_active_page", None)
                if callable(stop_page):
                    stop_page()
                poll = getattr(dlg, "_poll_timer", None)
                if poll is not None and hasattr(poll, "stop"):
                    poll.stop()
        except Exception:  # noqa: BLE001
            pass

    def on_leave(self) -> None:
        was_loading = bool(self._catalog_req_id)
        if was_loading:
            self._interrupted_catalog_query = self._current_query_sig()
        self.stop_hover_preview()
        self.clear_alternate_sources()
        self._cancel_stale_covers(prune_caches=False)
        self._cancel_hover_preresolve(force=True)
        self._cancel_next_item_prewarm()
        self._cancel_catalog_load()
        self._cancel_stream_resolve(silent=True)
        bridge = self.player_bridge
        if bridge is not None:
            stop_close = getattr(bridge, "stop_and_close", None)
            if callable(stop_close):
                stop_close()
            else:
                stop_fn = getattr(bridge, "stop", None)
                if callable(stop_fn):
                    stop_fn()
        if self._source_drawer is not None and self._source_drawer.isVisible():
            self._source_drawer.close()
        self._close_gate_dialog()
        self._close_context_menu()
        if was_loading and not self._has_bound_cards_for_current_query():
            self._clear_displayed_cards()
            self._empty_action = self._load_catalog
            self._empty_secondary_action = None
            site_title = "" if self._federated_active else self._site_title_for(self._current_key)
            self.empty_state.set_content(
                f"{site_title} 加载已暂停" if site_title else "加载已暂停",
                "切换页面时已取消未完成的查询，返回后将自动继续或点击下方重试。",
                icon_name="tv",
                action_text=f"重试 {site_title}" if site_title else "重试",
                secondary_text="",
            )
            self.body_stack.setCurrentWidget(self.empty_state)
            self.fast_direct_btn.hide()
            self.alt_source_btn.hide()
            self.state.set("", retry=False)
            self.state.hide()
        elif was_loading and self._has_bound_cards_for_current_query() and self._displayed_cached_at is not None:
            self.state.show()
            self.state.set(
                self._format_cache_state_text(
                    self.card_model.rowCount(),
                    self._page,
                    self._current_key,
                    self._displayed_cached_at,
                ),
                retry=False,
            )
        self.skeleton.hide()
        self.card_view.sync_animation_state()

    def handle_escape(self) -> bool:
        if self._ctx_menu is not None and self._ctx_menu.isVisible():
            self._close_context_menu()
            return True
        if self.alt_source_strip.isVisible():
            self.clear_alternate_sources()
            return True
        if self._stream_req_id or self.card_model.resolving_url():
            self._cancel_stream_resolve()
            return True
        if self._source_drawer is not None and self._source_drawer.isVisible():
            self._source_drawer.close()
            return True
        if self._gate_dialog is not None and self._gate_dialog.isVisible():
            self._gate_dialog.reject()
            return True
        return False

    def shutdown(self) -> None:
        if self._db_section_shut:
            return
        super().shutdown()
        self._close_context_menu()
        self._cache_badge_timer.stop()
        unbind_cache = self._cache_unbind
        self._cache_unbind = None
        if callable(unbind_cache):
            try:
                unbind_cache()
            except Exception:  # noqa: BLE001
                pass
        self.stop_hover_preview()
        self.clear_alternate_sources()
        self._cancel_stale_covers(prune_caches=True)
        self._cancel_hover_preresolve(force=True)
        self._cancel_next_item_prewarm()
        self._unbind_player_prewarm_signals()
        if getattr(self, "player_bridge", None) is not None:
            _safe_disconnect(getattr(self.player_bridge, "playback_started", None), self._on_bridge_playback_started)
            _safe_disconnect(getattr(self.player_bridge, "player_closed", None), self._on_player_closed)
        self._cancel_catalog_load()
        self._cancel_stream_resolve(silent=True)
        self._clear_stream_cache()
        self._clear_catalog_cache()
        self._search_history.clear()
        self._refresh_search_history_bar()
        cv = getattr(self, "card_view", None)
        if cv is not None and _is_valid_qobject(cv):
            try:
                cv.removeEventFilter(self)
            except (RuntimeError, TypeError, AttributeError):
                pass
            vp = cv.viewport()
            if vp is not None and _is_valid_qobject(vp):
                try:
                    vp.removeEventFilter(self)
                except (RuntimeError, TypeError, AttributeError):
                    pass
        store = self._cookie_store_hooked
        self._cookie_store_hooked = None
        if store is not None:
            _safe_disconnect(getattr(store, "cookieAdded", None), self._on_profile_cookie_added)
        for obj in (
            self._hover_preview,
            self.alt_source_strip,
            self.catalog_loader,
            self._append_loader,
            self.stream_resolver,
            self.player_bridge,
            self._gate_dialog,
            self._source_drawer,
            self._cookie_jar,
            self.source_bar,
            self.card_view,
            self.skeleton,
        ):
            fn = getattr(obj, "shutdown", None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
        self._append_loader = None
        if self._gate_dialog is not None:
            try:
                self._gate_dialog.close()
                self._gate_dialog.deleteLater()
            except Exception:  # noqa: BLE001
                pass
            self._gate_dialog = None
        if self._source_drawer is not None:
            try:
                self._source_drawer.close()
                self._source_drawer.deleteLater()
            except Exception:  # noqa: BLE001
                pass
            self._source_drawer = None
        close_covers = getattr(self.covers, "shutdown", None) or getattr(self.covers, "close", None)
        if callable(close_covers):
            try:
                close_covers()
            except Exception:  # noqa: BLE001
                pass
        profile = self._profile
        # Destroy all tracked and child WebEngine pages and deactivate request guard BEFORE releasing self._profile.
        try:
            from . import vhub_browser as _vb

            cleanup_pages = getattr(_vb, "cleanup_vhub_webengine_pages", None)
            if callable(cleanup_pages):
                cleanup_pages()
            teardown_page = getattr(_vb, "_teardown_gate_page_sync", None)
            sync_del = getattr(_vb, "_sync_delete_qobject", None)
            is_valid = getattr(_vb, "_is_valid_qobject", lambda o: o is not None)
        except Exception:  # noqa: BLE001
            teardown_page = None
            sync_del = None
            is_valid = lambda o: o is not None  # noqa: E731
        if profile is not None:
            page_cls = None
            if webengine_available():
                try:
                    from PySide6.QtWebEngineCore import QWebEnginePage as _QWebEnginePage

                    page_cls = _QWebEnginePage
                except Exception:  # noqa: BLE001
                    page_cls = None
            seen_pages: set[int] = set()
            for container in (profile, self):
                find_children = getattr(container, "findChildren", None)
                if not callable(find_children):
                    continue
                try:
                    children = [
                        c
                        for c in find_children(QObject)
                        if (page_cls is not None and isinstance(c, page_cls))
                        or "WebEnginePage" in type(c).__name__
                    ]
                except Exception:  # noqa: BLE001
                    children = []
                for child_page in children:
                    pid = id(child_page)
                    if pid in seen_pages or not is_valid(child_page):
                        continue
                    seen_pages.add(pid)
                    if callable(teardown_page):
                        try:
                            teardown_page(child_page, profile=profile, detach_profile_guard=False)
                        except Exception:  # noqa: BLE001
                            pass
                    elif callable(sync_del):
                        try:
                            sync_del(child_page)
                        except Exception:  # noqa: BLE001
                            pass
            guard = getattr(profile, "_vhub_request_guard", None)
            if guard is not None:
                deactivate = getattr(guard, "deactivate", None)
                if callable(deactivate):
                    try:
                        deactivate()
                    except Exception:  # noqa: BLE001
                        pass
            try:
                set_ic = getattr(profile, "setUrlRequestInterceptor", None)
                if callable(set_ic):
                    set_ic(None)
            except Exception:  # noqa: BLE001
                pass
            if guard is not None:
                try:
                    profile._vhub_request_guard = None
                except (AttributeError, RuntimeError, TypeError):
                    pass
                if callable(sync_del) and is_valid(guard):
                    try:
                        sync_del(guard)
                    except Exception:  # noqa: BLE001
                        pass
            self._profile = None

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.stop_hover_preview()
        self._cancel_hover_preresolve()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._close_context_menu()
        self.stop_hover_preview()
        self._cancel_alt_source_search()
        self._scroll_cover_timer.stop()
        self._cancel_hover_preresolve()
        self._close_gate_dialog()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if not self._db_section_shut:
            cv = getattr(self, "card_view", None)
            vp = cv.viewport() if cv is not None else None
            if cv is not None and watched in (cv, vp):
                etype = event.type()
                if etype == QEvent.Wheel:
                    self.stop_hover_preview()
                    self._cancel_hover_preresolve()
                    ad = event.angleDelta().y() if hasattr(event, "angleDelta") else 0
                    pd = event.pixelDelta().y() if hasattr(event, "pixelDelta") else 0
                    if ad < 0 or pd < 0:
                        sb = cv.verticalScrollBar()
                        maximum = int(sb.maximum())
                        val = int(sb.value())
                        if (
                            maximum <= 0
                            or val >= max(0, maximum - 2)
                            or float(val) >= float(maximum) * _INFINITE_SCROLL_THRESHOLD
                        ):
                            self._maybe_trigger_infinite_scroll(force_at_boundary=True)
                elif etype == QEvent.KeyPress:
                    key = event.key() if hasattr(event, "key") else 0
                    if key in (Qt.Key_PageDown, Qt.Key_Down, Qt.Key_End):
                        sb = cv.verticalScrollBar()
                        maximum = int(sb.maximum())
                        val = int(sb.value())
                        if maximum <= 0 or val >= max(0, maximum - 2):
                            self._maybe_trigger_infinite_scroll(force_at_boundary=True)
                elif etype in (QEvent.Leave, QEvent.HoverLeave, QEvent.Hide):
                    self.stop_hover_preview()
                    self._cancel_hover_preresolve()
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.accept()

    # ------------------------------------------------------------------ sources & categories
    def _ensure_web_context(self) -> tuple["QWebEngineProfile | None", VhubCookieJar | None]:
        if not webengine_available():
            return None, None
        if self._profile is None:
            self._profile = make_vhub_profile(self)
        if self._profile is not None and self._cookie_jar is None:
            self._cookie_jar = VhubCookieJar(self._profile, self)
        if self._profile is not None and self._cookie_store_hooked is None:
            try:
                store = self._profile.cookieStore()
                if store is not None:
                    store.cookieAdded.connect(self._on_profile_cookie_added)
                    self._cookie_store_hooked = store
            except Exception:  # noqa: BLE001
                pass
        return self._profile, self._cookie_jar

    def _on_profile_cookie_added(self, cookie: Any) -> None:
        if self._db_section_shut:
            return
        if self._gate_dialog is not None and self._gate_dialog.isVisible():
            self._clear_stream_cache()
            return
        try:
            raw_name = cookie.name() if cookie is not None and callable(getattr(cookie, "name", None)) else ""
            if isinstance(raw_name, str):
                cname = raw_name.strip().lower()
            else:
                cname = bytes(raw_name).decode("utf-8", errors="ignore").strip().lower()
        except Exception:  # noqa: BLE001
            cname = ""
        if cname in _VERIFY_COOKIE_NAMES:
            self._clear_stream_cache()

    def _has_visible_cards(self) -> bool:
        return self.body_stack.currentWidget() is self.card_view and self.card_model.rowCount() > 0

    def _stream_cache_key(self, item: Any) -> tuple[str, str] | None:
        if item is None:
            return None
        site_key = str(
            getattr(item, "site_key", "")
            or getattr(item, "source_id", "")
            or self._current_key
            or ""
        ).strip()
        raw_url = str(getattr(item, "url", "") or getattr(item, "detail_url", "") or "").strip()
        norm_url = _normalize_dedup_url(raw_url)
        if not site_key or not norm_url:
            return None
        return (site_key, norm_url)

    def _harvest_hover_preresolve_ready(self) -> int:
        """Move any already-completed hover pre-resolve results into the RAM stream cache."""
        with self._hover_preresolve_lock:
            if not self._hover_preresolve_ready:
                return 0
            drained = list(self._hover_preresolve_ready.values())
            self._hover_preresolve_ready.clear()
        added = 0
        if self._db_section_shut:
            return 0
        for ready_item, ready_stream in drained:
            if ready_stream is not None and getattr(ready_stream, "url", ""):
                self._put_cached_stream(ready_item, ready_stream)
                added += 1
        return added

    def _get_cached_stream(self, item: Any) -> VhubStreamResult | None:
        self._harvest_hover_preresolve_ready()
        key = self._stream_cache_key(item)
        if key is None:
            return None
        entry = self._stream_cache.get(key)
        if entry is None:
            return None
        ts, stream = entry
        if (time.monotonic() - ts) > _STREAM_CACHE_TTL_S:
            self._stream_cache.pop(key, None)
            return None
        self._stream_cache.move_to_end(key)
        return stream

    def _put_cached_stream(self, item: Any, stream: Any) -> None:
        if self._db_section_shut or stream is None or not getattr(stream, "url", ""):
            return
        key = self._stream_cache_key(item)
        if key is None:
            return
        self._stream_cache[key] = (time.monotonic(), stream)
        self._stream_cache.move_to_end(key)
        while len(self._stream_cache) > _STREAM_CACHE_MAX:
            self._stream_cache.popitem(last=False)

    def _clear_stream_cache(self) -> None:
        with self._hover_preresolve_lock:
            self._hover_preresolve_ready.clear()
        self._stream_cache.clear()
        self._next_prewarmed_key = None
        self._next_prewarmed_url = ""

    @staticmethod
    def _catalog_cache_key(site_key: str, category: str, page: int, query: str) -> tuple[str, str, int, str]:
        return (str(site_key or "").strip(), str(category or ""), max(1, int(page or 1)), str(query or "").strip())

    def _current_query_sig(self) -> tuple[str, str, int, str]:
        if self._fast_maccms_only and self._query:
            return ("__fast_maccms__", "", 1, str(self._query or "").strip())
        if self.search_scope_btn.isChecked() and self._query:
            return ("__federated__", "", 1, str(self._query or "").strip())
        return self._catalog_cache_key(self._current_key, self._category, self._page, self._query)

    def _has_bound_cards_for_current_query(self) -> bool:
        return (
            self.card_model.rowCount() > 0
            and self._displayed_query_sig is not None
            and self._displayed_query_sig == self._current_query_sig()
        )

    def _clear_displayed_cards(self) -> None:
        if self.card_model.rowCount() > 0:
            self.card_model.set_items(())
        self._displayed_query_sig = None
        self._displayed_cached_at = None
        self._cancel_stale_covers(prune_caches=True)

    def _format_cache_state_text(
        self,
        item_count: int,
        page_num: int,
        site_key: str,
        wall_ts: float,
        *,
        error_msg: str = "",
    ) -> str:
        site_title = self._site_title_for(site_key) or site_key or "当前源"
        ts_label = time.strftime("%H:%M:%S", time.localtime(wall_ts))
        if error_msg:
            return f"刷新失败（{error_msg}）· 当前显示缓存（来源：{site_title} · {ts_label}）"
        return f"{item_count} 条 · 第 {page_num} 页 · 缓存（来源：{site_title} · {ts_label}）"

    def _get_cached_catalog_entry(self, key: tuple[str, str, int, str]) -> tuple[float, VhubCatalogPage] | None:
        if not key[0]:
            return None
        entry = self._catalog_cache.get(key)
        if entry is None:
            return None
        if len(entry) == 3:
            mono_ts, wall_ts, page_obj = entry
        else:
            mono_ts, page_obj = entry  # type: ignore[misc]
            wall_ts = time.time()
        if (time.monotonic() - mono_ts) > _CATALOG_CACHE_TTL_S:
            self._catalog_cache.pop(key, None)
            return None
        self._catalog_cache.move_to_end(key)
        return (wall_ts, page_obj)

    def _get_cached_catalog(self, key: tuple[str, str, int, str]) -> VhubCatalogPage | None:
        hit = self._get_cached_catalog_entry(key)
        return hit[1] if hit is not None else None

    def _put_cached_catalog(self, key: tuple[str, str, int, str], page_obj: VhubCatalogPage) -> None:
        if self._db_section_shut or not key[0] or not page_obj.items:
            return
        self._catalog_cache[key] = (time.monotonic(), time.time(), page_obj)
        self._catalog_cache.move_to_end(key)
        while len(self._catalog_cache) > _CATALOG_CACHE_MAX:
            self._catalog_cache.popitem(last=False)

    def _clear_catalog_cache(self) -> None:
        self._catalog_cache.clear()
        self._swr_active_key = None
        self._displayed_cached_at = None

    def _cookies_for(self, url: str) -> dict[str, str]:
        if self._cookie_jar is None or not url:
            return {}
        return self._cookie_jar.cookies_for_url(url)

    def _refresh_sources(self, *, preserve_current: bool = True) -> None:
        # Show all enabled active sources; Lite-incompatible ones render a clear fallback notice if selected.
        entries = list(vhub_registry.active_sources(lite_mode=False) or [])
        self._sources = entries
        want = self._current_key if (preserve_current and any(e.key == self._current_key for e in entries)) else ""
        self.source_bar.set_sources(entries, current_key=want)
        if want:
            self._current_key = want
        elif not entries:
            self._current_key = ""

    def _pick_initial_source(self) -> str:
        if not self._sources:
            return ""
        if not webengine_available():
            static_first = next((s.key for s in self._sources if not getattr(s, "requires_webengine", False)), "")
            if static_first:
                return static_first
        return str(self._sources[0].key)

    def _current_entry(self) -> Any | None:
        return next((s for s in self._sources if s.key == self._current_key), None)

    def _current_adapter(self) -> VhubSiteAdapter | None:
        if not self._current_key:
            return None
        return vhub_registry.get_adapter(self._current_key)

    def _on_source_selected(self, key: str) -> None:
        self._select_source(key, force_reload=True)

    def _select_source(self, key: str, *, force_reload: bool = True) -> None:
        if key not in self.source_bar.source_keys():
            return
        self.stop_hover_preview()
        self._cancel_hover_preresolve(force=True)
        self._cancel_stale_covers(prune_caches=False)
        self._empty_append_streak = 0
        self._federated_active = False
        self._fast_maccms_only = False
        if self._current_key != key or (self._displayed_query_sig is not None and self._displayed_query_sig[0] != key):
            self._clear_displayed_cards()
        self._current_key = key
        self.source_bar.select(key, emit=False, animate=True)
        self._page = 1
        self._query = ""
        self._pending_challenge_keyword = ""
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)
        self.verify_btn.hide()
        self.fast_direct_btn.hide()
        self.alt_source_btn.hide()
        self.clear_alternate_sources()

        adapter = self._current_adapter()
        cats = list(adapter.categories()) if adapter is not None else []
        self._rebuild_categories(cats, select_key=cats[0].key if cats else "")
        if force_reload:
            self._load_catalog()

    def _rebuild_categories(self, categories: list[VhubCategory], *, select_key: str = "") -> None:
        categories = [c for c in (categories or ()) if is_compliant_vhub_text(getattr(c, "label", ""), is_category=True)]
        new_keys = [c.key for c in categories]
        old_keys = [c.key for c in self._categories]
        if new_keys == old_keys and self._seg is not None:
            if select_key and select_key != self._category:
                self._set_category_ui(select_key)
            return

        self._categories = list(categories)
        while self._cat_lay.count():
            it = self._cat_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._seg = None
        self._more_cat = None

        if not self._categories:
            self._category = ""
            self._cat_host.hide()
            return

        self._cat_host.show()
        primary = self._categories[:_MAX_INLINE_CATS]
        overflow = self._categories[_MAX_INLINE_CATS:]

        self._seg = PillSegment([(c.key, c.label) for c in primary], self._cat_host)
        self._seg.setProperty("vhubRole", "category")
        self._seg.setFixedHeight(32)
        self._seg.setStyleSheet("QFrame#studioSegmentBox QPushButton { padding: 0px 11px; }")
        for seg_btn in self._seg._buttons.values():
            seg_btn.setMinimumHeight(24)
            seg_btn.setFixedHeight(26)
        self._seg.changed.connect(self._on_category_changed)
        self._cat_lay.addWidget(self._seg)

        if overflow:
            combo = QComboBox(self._cat_host)
            combo.setObjectName("vhubMoreCatCombo")
            combo.setAccessibleName("更多分类")
            combo.setFixedHeight(32)
            combo.setMinimumWidth(96)
            combo.setStyleSheet("QComboBox { padding-top: 0px; padding-bottom: 0px; }")
            combo.addItem("更多分类", "")
            for c in overflow:
                combo.addItem(c.label, c.key)
            combo.activated.connect(self._on_more_category_activated)
            self._more_cat = combo
            self._cat_lay.addWidget(combo)

        chosen = select_key if any(c.key == select_key for c in self._categories) else self._categories[0].key
        self._set_category_ui(chosen)

    def _set_category_ui(self, key: str) -> None:
        self._category = key
        if self._seg is not None and key in self._seg._buttons:
            self._seg.set_current(key, emit=False)
            if self._more_cat is not None:
                self._more_cat.setCurrentIndex(0)
        elif self._more_cat is not None:
            idx = self._more_cat.findData(key)
            if idx > 0:
                self._more_cat.setCurrentIndex(idx)

    def _on_category_changed(self, key: str) -> None:
        self.stop_hover_preview()
        self._cancel_hover_preresolve(force=True)
        self._cancel_stale_covers(prune_caches=False)
        self._empty_append_streak = 0
        self._federated_active = False
        self._fast_maccms_only = False
        self._category = str(key or "")
        if self._more_cat is not None:
            self._more_cat.setCurrentIndex(0)
        self._query = ""
        self.search_edit.clear()
        self._page = 1
        self._load_catalog()

    def _on_more_category_activated(self, idx: int) -> None:
        if self._more_cat is None:
            return
        key = str(self._more_cat.itemData(idx) or "")
        if not key:
            return
        self.stop_hover_preview()
        self._cancel_hover_preresolve(force=True)
        self._cancel_stale_covers(prune_caches=False)
        self._empty_append_streak = 0
        self._federated_active = False
        self._fast_maccms_only = False
        self._category = key
        self._query = ""
        self.search_edit.clear()
        self._page = 1
        self._load_catalog()

    def _on_search_scope_toggled(self, checked: bool) -> None:
        self.search_scope_btn.setText("全源" if checked else "本站")
        if not checked:
            self._fast_maccms_only = False
        self.stop_hover_preview()

    def _switch_to_federated_search(self) -> None:
        self._fast_maccms_only = False
        self.search_scope_btn.setChecked(True)
        self._page = 1
        self._load_catalog()

    def _pick_fastest_maccms_key(self) -> str:
        """Select the lowest-latency enabled ``builtin_maccms`` (or direct fallback) source key."""
        bar_key = self.source_bar.fastest_maccms_key(self._sources)
        if bar_key:
            return bar_key
        available = set(self.source_bar.source_keys())
        for entry in self._sources:
            k = str(getattr(entry, "key", "") or "").strip()
            if k in available and not getattr(entry, "requires_webengine", False):
                return k
        return ""

    def _is_maccms_source_key(self, key: str) -> bool:
        k = str(key or "").strip()
        if not k:
            return False
        if k.lower().startswith("maccms_"):
            return True
        for entry in self._sources:
            if getattr(entry, "key", "") == k:
                return "maccms" in str(getattr(entry, "kind", "") or "").lower()
        return False

    def _is_web_source_blocked_error(self, error_text: str, *, item: Any = None) -> bool:
        site_key = str(getattr(item, "site_key", "") or self._current_key or "").strip()
        if self._is_maccms_source_key(site_key):
            return False
        low = str(error_text or "").lower()
        return any(tok in low for tok in ("403", "cloudflare", "challenge", "验证"))

    def _configure_fast_direct_cta(self, label: str, *, in_state_line: bool) -> None:
        clean_label = str(label or "切换最快直连源").strip()
        self.fast_direct_btn.setText(clean_label)
        self.fast_direct_btn.setAccessibleName(clean_label)
        self.fast_direct_btn.setVisible(bool(in_state_line))
        sec_btn = getattr(self.empty_state, "secondary_btn", None)
        if sec_btn is not None:
            sec_btn.setObjectName("vhubEmptyFastDirectBtn")
            sec_btn.setAccessibleName(clean_label)
            sec_btn.setToolTip("直连源搜同款或切最快源")
            self._apply_icons()

    def switch_to_fastest_maccms(self) -> str:
        """Switch directly to the lowest-latency enabled ``builtin_maccms`` source and reload."""
        if not self._sources:
            self._refresh_sources(preserve_current=True)
        self._close_gate_dialog()
        self._pending_challenge_url = ""
        self._pending_challenge_retry = None
        self._pending_challenge_keyword = ""
        self.verify_btn.hide()
        self.fast_direct_btn.hide()
        self.alt_source_btn.hide()
        self.clear_alternate_sources()
        best_key = self._pick_fastest_maccms_key()
        if not best_key:
            self.open_source_drawer()
            return ""
        self._first_enter = False
        self._interrupted_catalog_query = None
        self._select_source(best_key, force_reload=True)
        return best_key

    def search_across_fast_maccms(self, keyword: str, *, top_k: int = 8) -> str:
        """Switch to cross-site search mode and concurrently query Top-8 fast ``builtin_maccms`` sources."""
        kw = str(keyword or "").strip()
        if not kw:
            self.switch_to_fastest_maccms()
            return self._catalog_req_id
        if not self._sources:
            self._refresh_sources(preserve_current=True)
        self._first_enter = False
        self._interrupted_catalog_query = None
        self._close_gate_dialog()
        self._pending_challenge_url = ""
        self._pending_challenge_retry = None
        self._pending_challenge_keyword = ""
        self.stop_hover_preview()
        self._cancel_hover_preresolve(force=True)
        self._cancel_catalog_load()
        self._cancel_stream_resolve(silent=True)
        self.verify_btn.hide()
        self.fast_direct_btn.hide()
        self.alt_source_btn.hide()
        self.clear_alternate_sources()

        self._query = kw
        self.search_edit.blockSignals(True)
        self.search_edit.setText(kw)
        self.search_edit.blockSignals(False)
        self._search_history.record(kw)
        self._refresh_search_history_bar()

        self._page = 1
        self._fast_maccms_only = True
        self._fast_maccms_top_k = max(1, int(top_k or 8))
        self.search_scope_btn.setChecked(True)
        self._retry_action = lambda q=kw, k=self._fast_maccms_top_k: self.search_across_fast_maccms(q, top_k=k)
        self._load_federated_search(fast_maccms_only=True, top_k=self._fast_maccms_top_k)
        return self._catalog_req_id

    def trigger_fast_direct_fallback(self) -> str:
        """Execute the ``403`` web challenge fallback: cross-search same code or switch to fastest MacCMS."""
        kw = str(self._pending_challenge_keyword or self._query or "").strip()
        if kw:
            return self.search_across_fast_maccms(kw)
        return self.switch_to_fastest_maccms()

    def _on_challenge_fast_direct_clicked(self) -> None:
        self.trigger_fast_direct_fallback()

    def _on_bridge_fast_maccms_fallback(self, keyword: str) -> None:
        if self._db_section_shut:
            return
        kw = str(keyword or "").strip()
        if kw:
            self.search_across_fast_maccms(kw)
        else:
            self.switch_to_fastest_maccms()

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
        self.search_edit.setText(q)
        self._on_search()

    def _remove_search_history(self, query: str) -> None:
        self._search_history.remove(query)
        self._refresh_search_history_bar()

    def _clear_search_history(self) -> None:
        self._search_history.clear()
        self._refresh_search_history_bar()

    def _on_search(self) -> None:
        self.stop_hover_preview()
        self._fast_maccms_only = False
        kw = self.search_edit.text().strip()
        self._query = kw
        if kw:
            self._search_history.record(kw)
            self._refresh_search_history_bar()
        self._page = 1
        self._load_catalog()

    def _on_refresh(self) -> None:
        self.stop_hover_preview()
        self._load_catalog(force_refresh=True)

    def _on_page(self, page: int) -> None:
        self.stop_hover_preview()
        self._page = max(1, int(page or 1))
        self._load_catalog()

    def _on_preview_toggled(self, checked: bool) -> None:
        enabled = bool(checked)
        self.card_view.set_preview_enabled(enabled)
        if not enabled:
            self.stop_hover_preview()
        elif self.card_view.hovered_row() >= 0:
            self._hover_preview.on_hover_changed(self.card_view.hovered_row())
        self._apply_icons()

    def _on_retry(self) -> None:
        if callable(self._retry_action):
            self._retry_action()

    def _on_empty_primary(self) -> None:
        if callable(self._empty_action):
            self._empty_action()

    def _on_empty_secondary(self) -> None:
        if callable(self._empty_secondary_action):
            self._empty_secondary_action()

    # ------------------------------------------------------------------ catalog loading
    def _cancel_federated_search(self) -> None:
        ev = self._fed_cancel_ev
        self._fed_cancel_ev = None
        if ev is not None:
            ev.set()
        wk = self._fed_worker
        self._fed_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)

    def _cancel_append_load(self) -> None:
        self._append_gen += 1
        self._append_loader_gen = self._append_gen
        self._append_target_page = 0
        self._append_target_site = ""
        self._append_target_sig = None
        ev = self._append_cancel_ev
        self._append_cancel_ev = None
        if ev is not None:
            ev.set()
        wk = self._append_worker
        self._append_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)
        if self._append_req_id:
            req = self._append_req_id
            self._append_req_id = ""
            if self._append_loader is not None:
                try:
                    self._append_loader.cancel(req)
                except Exception:  # noqa: BLE001
                    pass

    def _cancel_catalog_load(self) -> None:
        self._catalog_watchdog.stop()
        self._cancel_federated_search()
        self._cancel_append_load()
        self._swr_active_key = None
        if self._catalog_req_id:
            req = self._catalog_req_id
            self._catalog_req_id = ""
            self._req_sig_map.pop(req, None)
            self._canceled_req_ids.add(req)
            try:
                self.catalog_loader.cancel(req)
            except Exception:  # noqa: BLE001
                pass

    def _show_no_sources_empty(self) -> None:
        self._empty_action = self.open_source_drawer
        self._empty_secondary_action = None
        self.empty_state.set_content(
            "未启用可用视频源",
            "点击下方「源管理」启用内置源或添加公开 MacCMS VOD JSON / XML / 网页源。",
            icon_name="sliders",
            action_text="打开源管理",
            secondary_text="",
        )
        self.pager.set(1, False)
        self.state.set("")
        self.body_stack.setCurrentWidget(self.empty_state)

    def _show_lite_source_notice(self, title: str) -> None:
        static_alt = self._pick_fastest_maccms_key() or next(
            (s.key for s in self._sources if not getattr(s, "requires_webengine", False)),
            "",
        )
        self._empty_secondary_action = None
        sec_text = ""
        if static_alt:
            self._empty_action = lambda k=static_alt: self._select_source(k, force_reload=True)
            act_text = "切换到直连源"
            if self._query:
                self._pending_challenge_keyword = self._query
                self._empty_secondary_action = self._on_challenge_fast_direct_clicked
                sec_text = "高速直连源搜同款"
        else:
            self._empty_action = self.open_source_drawer
            act_text = "打开源管理"
        self.empty_state.set_content(
            f"{title} 需要完整版组件",
            "当前 Lite 构建不含内置页面引擎；请切换其他直连视频源，或在源管理中添加公开 MacCMS VOD JSON / XML 源。",
            icon_name="shield",
            action_text=act_text,
            secondary_text=sec_text,
        )
        if sec_text:
            self._configure_fast_direct_cta(sec_text, in_state_line=False)
        self.pager.set(1, False)
        self.state.set("")
        self.body_stack.setCurrentWidget(self.empty_state)

    def _push_live_latency(self, site_key: str) -> None:
        key = str(site_key or "").strip()
        if not key:
            return
        lat = vhub_registry.health_tracker().latency_ms(key)
        if lat is not None and lat > 0:
            self.source_bar.set_latency(key, True, int(round(lat)))

    def _load_catalog(self, *, force_refresh: bool = False) -> None:
        self._interrupted_catalog_query = None
        self._empty_append_streak = 0
        self.stop_hover_preview()
        self._cancel_hover_preresolve(force=True)
        self._cancel_stale_covers(prune_caches=False)
        self._cancel_catalog_load()
        self._cancel_stream_resolve(silent=True)
        self.verify_btn.hide()
        self.fast_direct_btn.hide()
        self.alt_source_btn.hide()
        self.clear_alternate_sources()
        if self._fast_maccms_only and self.search_scope_btn.isChecked() and self._query:
            self._retry_action = lambda q=self._query, k=self._fast_maccms_top_k: self.search_across_fast_maccms(
                q, top_k=k
            )
            self._load_federated_search(fast_maccms_only=True, top_k=self._fast_maccms_top_k)
            return
        self._fast_maccms_only = False
        self._retry_action = self._load_catalog

        if self.search_scope_btn.isChecked() and self._query:
            self._load_federated_search()
            return

        self._federated_active = False
        cur_sig = self._current_query_sig()
        if self._displayed_query_sig != cur_sig:
            self._clear_displayed_cards()

        adapter = self._current_adapter()
        entry = self._current_entry()
        if adapter is None:
            if not self._sources:
                self._show_no_sources_empty()
            elif self._has_bound_cards_for_current_query():
                self.body_stack.setCurrentWidget(self.card_view)
                self.state.show()
                self.state.set("未找到该视频源适配器", retry=True)
            else:
                self._clear_displayed_cards()
                self._empty_action = self._load_catalog
                self._empty_secondary_action = None
                site_title = self._site_title_for(self._current_key)
                self.empty_state.set_content(
                    f"{site_title} 视频源不可用" if site_title else "视频源不可用",
                    "未找到该视频源适配器",
                    icon_name="alert",
                    action_text=f"重试 {site_title}" if site_title else "重试",
                    secondary_text="",
                )
                self.body_stack.setCurrentWidget(self.empty_state)
                self.state.set("未找到该视频源适配器", retry=False)
                self.state.hide()
            return

        if getattr(adapter, "requires_webengine_catalog", False) and not webengine_available():
            self._clear_displayed_cards()
            self._show_lite_source_notice(getattr(entry, "title", None) or adapter.title)
            return

        cache_key = self._catalog_cache_key(self._current_key, self._category, self._page, self._query)
        if force_refresh:
            self._catalog_cache.pop(cache_key, None)
            inv = getattr(self.catalog_loader, "invalidate_cache", None)
            if callable(inv):
                try:
                    inv(self._current_key, self._category, self._page, self._query)
                except Exception:  # noqa: BLE001
                    pass
            cached_entry = None
        else:
            cached_entry = self._get_cached_catalog_entry(cache_key)

        if cached_entry is not None and cached_entry[1].items:
            # Stale-While-Revalidate: populate cached cards in 0ms with ZERO skeleton flash,
            # while still revalidating silently through self.catalog_loader.load_async(...) below.
            wall_ts, cached_page = cached_entry
            if cached_page.categories:
                self._rebuild_categories(list(cached_page.categories), select_key=self._category)
            cache_key = self._catalog_cache_key(self._current_key, self._category, self._page, self._query)
            if cache_key not in self._catalog_cache:
                self._catalog_cache[cache_key] = (time.monotonic(), wall_ts, cached_page)
                self._catalog_cache.move_to_end(cache_key)
                while len(self._catalog_cache) > _CATALOG_CACHE_MAX:
                    self._catalog_cache.popitem(last=False)
            self._swr_active_key = cache_key
            self._displayed_query_sig = self._current_query_sig()
            self._displayed_cached_at = wall_ts
            self._has_next = bool(cached_page.has_next)
            self.card_model.set_items(list(cached_page.items))
            self.refresh_cache_badges()
            self.pager.set(cached_page.page, cached_page.has_next)
            self.body_stack.setCurrentWidget(self.card_view)
            self.card_view.scrollToTop()
            self.state.show()
            self.state.set(
                self._format_cache_state_text(len(cached_page.items), cached_page.page, self._current_key, wall_ts),
                retry=False,
            )
            self._want_covers()
        else:
            # Cache miss: clear any stale cards and show 16:9 loading skeleton immediately
            self._clear_displayed_cards()
            self._swr_active_key = None
            self._has_next = False
            self.body_stack.setCurrentWidget(self.skeleton)
            label = f"正在搜索「{self._query}」…" if self._query else "正在载入目录…"
            self.state.show()
            self.state.set(label, retry=False)

        profile: Any = None
        if getattr(adapter, "requires_webengine_catalog", False) or getattr(adapter, "requires_webengine_stream", False):
            profile, _ = self._ensure_web_context()
        elif self._profile is not None:
            profile = self._profile

        base_url = (
            adapter.build_search_url(self._query, page=self._page)
            if self._query
            else adapter.build_list_url(category=self._category, page=self._page)
        )
        cookies = self._cookies_for(base_url)

        self._catalog_seq += 1
        req_id = self.catalog_loader.load_async(
            adapter,
            category=self._category,
            page=self._page,
            query=self._query,
            profile=profile,
            cookies=cookies or None,
        )
        self._canceled_req_ids.discard(req_id)
        self._catalog_req_id = req_id
        self._req_sig_map[req_id] = self._current_query_sig()
        self._start_catalog_watchdog()

    def _collect_federated_targets(self, query: str) -> list[tuple[str, str, VhubSiteAdapter, dict[str, str] | None]]:
        lite_mode = not webengine_available()
        entries = list(vhub_registry.active_sources(lite_mode=lite_mode) or [])
        indexed_targets: list[tuple[int, str, str, VhubSiteAdapter, dict[str, str] | None]] = []
        seen_keys: set[str] = set()
        for idx, entry in enumerate(entries):
            key = str(getattr(entry, "key", "") or "").strip()
            if not key or key in seen_keys or not getattr(entry, "enabled", True):
                continue
            adapter = vhub_registry.get_adapter(key)
            if adapter is None:
                continue
            if lite_mode and (
                getattr(entry, "requires_webengine", False)
                or getattr(adapter, "requires_webengine_catalog", False)
                or getattr(adapter, "requires_webengine_stream", False)
                or not getattr(adapter, "lite_compatible", True)
            ):
                continue
            seen_keys.add(key)
            title = str(getattr(entry, "title", "") or getattr(adapter, "title", "") or key).strip()
            try:
                search_url = adapter.build_search_url(query, page=1)
            except Exception:  # noqa: BLE001
                search_url = getattr(adapter, "active_base", "")
            cookies = self._cookies_for(search_url)
            indexed_targets.append((idx, key, title, adapter, cookies or None))

        tracker = vhub_registry.health_tracker()

        def _wave_priority(row: tuple[int, str, str, VhubSiteAdapter, dict[str, str] | None]) -> tuple[int, int, int]:
            orig_idx, site_key, _title, ad, _cookies = row
            mirrors = tuple(getattr(ad, "mirrors", ()) or ())
            best_m = mirrors[0] if mirrors else ""
            in_cooldown = (
                1
                if (best_m and hasattr(tracker, "is_in_cooldown") and tracker.is_in_cooldown(site_key, best_m))
                else 0
            )
            lat = tracker.latency_ms(site_key) if hasattr(tracker, "latency_ms") else None
            is_webengine = 1 if getattr(ad, "requires_webengine_catalog", False) else 0
            eff_lat = int(lat) if (lat is not None and lat > 0) else (2500 if is_webengine else 800)
            return (in_cooldown, eff_lat, orig_idx)

        indexed_targets.sort(key=_wave_priority)
        return [(key, title, ad, cookies) for _idx, key, title, ad, cookies in indexed_targets]

    def _collect_fast_maccms_targets(
        self,
        query: str,
        *,
        top_k: int = 8,
    ) -> list[tuple[str, str, VhubSiteAdapter, dict[str, str] | None]]:
        cap = max(1, int(top_k or 8))
        pool = list(self._sources) if self._sources else list(vhub_registry.active_sources(lite_mode=True) or [])
        fast_entries = vhub_registry.top_fast_maccms_sources(limit=cap, sources=pool)
        targets: list[tuple[str, str, VhubSiteAdapter, dict[str, str] | None]] = []
        seen_keys: set[str] = set()
        for entry in fast_entries:
            key = str(getattr(entry, "key", "") or "").strip()
            if not key or key in seen_keys or not getattr(entry, "enabled", True):
                continue
            adapter = vhub_registry.get_adapter(key)
            if adapter is None:
                continue
            seen_keys.add(key)
            title = str(getattr(entry, "title", "") or getattr(adapter, "title", "") or key).strip()
            try:
                search_url = adapter.build_search_url(query, page=1)
            except Exception:  # noqa: BLE001
                search_url = getattr(adapter, "active_base", "")
            cookies = self._cookies_for(search_url)
            targets.append((key, title, adapter, cookies or None))
            if len(targets) >= cap:
                break
        if targets:
            return targets
        return self._collect_federated_targets(query)[:cap]

    def _load_federated_search(self, *, fast_maccms_only: bool = False, top_k: int = 8) -> None:
        query = self._query
        targets = (
            self._collect_fast_maccms_targets(query, top_k=top_k)
            if fast_maccms_only
            else self._collect_federated_targets(query)
        )
        if not targets:
            self._federated_active = False
            self._fast_maccms_only = False
            self._show_no_sources_empty()
            return

        self._federated_active = True
        self._fast_maccms_only = bool(fast_maccms_only)
        self._fed_items = []
        self._fed_seen_urls = set()
        self._fed_seen_keys = set()
        self._fed_site_titles = {key: title for key, title, _a, _c in targets}

        self._catalog_seq += 1
        req_id = f"vhub-fed-{self._catalog_seq}"
        self._canceled_req_ids.discard(req_id)
        self._catalog_req_id = req_id
        self._req_sig_map[req_id] = self._current_query_sig()
        cancel_ev = threading.Event()
        self._fed_cancel_ev = cancel_ev

        self._clear_displayed_cards()
        self.pager.set(1, False)
        self.body_stack.setCurrentWidget(self.skeleton)
        self.state.show()
        scope_prefix = "正在跨高速直连源搜索" if fast_maccms_only else "正在全源搜索"
        self.state.set(f"{scope_prefix}「{query}」…", retry=False)
        self._start_catalog_watchdog()

        wave_budget_s = max(0.05, float(self._federated_budget_s))
        if self._catalog_timeout_ms > 0:
            wave_budget_s = min(wave_budget_s, max(0.05, (self._catalog_timeout_ms - 80) / 1000.0))

        def _work(stop: Callable[[], bool]) -> dict[str, int]:
            total = len(targets)
            done_count = 0
            ok_sites = 0
            failed_sites = 0
            timed_out_sites = 0
            lock = threading.Lock()
            deadline = time.monotonic() + wave_budget_s

            def _stopped() -> bool:
                return bool(cancel_ev.is_set() or stop() or time.monotonic() >= deadline)

            def _query_one(
                site_key: str,
                site_title: str,
                adapter: VhubSiteAdapter,
                cookies: dict[str, str] | None,
            ) -> tuple[str, str, tuple[VhubVideoItem, ...] | None]:
                if _stopped():
                    return (site_key, site_title, None)
                tracker = vhub_registry.health_tracker()
                mirrors = tuple(getattr(adapter, "mirrors", ()) or ())
                best_base = (
                    tracker.best_mirror(site_key, mirrors)
                    if (mirrors and hasattr(tracker, "best_mirror"))
                    else ""
                ) or str(getattr(adapter, "active_base", "") or "")
                prev_ok = tracker.success_count(site_key) if hasattr(tracker, "success_count") else -1
                prev_fails = (
                    tracker.failure_count(site_key, best_base)
                    if (best_base and hasattr(tracker, "failure_count"))
                    else -1
                )
                t0 = time.perf_counter()
                try:
                    page_obj = adapter.fetch_catalog(
                        category="",
                        page=1,
                        query=query,
                        cookies=cookies,
                        stop=_stopped,
                    )
                    if (
                        prev_ok >= 0
                        and hasattr(tracker, "success_count")
                        and tracker.success_count(site_key) == prev_ok
                    ):
                        elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                        tracker.record_success(site_key, best_base, elapsed_ms)
                    items_tuple = tuple(getattr(page_obj, "items", ()) or ())
                    return (site_key, site_title, items_tuple)
                except Exception as exc:  # noqa: BLE001 - isolate failing site from peers
                    if (
                        not _stopped()
                        and best_base
                        and prev_fails >= 0
                        and hasattr(tracker, "failure_count")
                        and tracker.failure_count(site_key, best_base) == prev_fails
                    ):
                        tracker.record_failure(site_key, best_base, str(exc)[:120])
                    return (site_key, site_title, None)

            max_workers = max(1, min(_FEDERATED_MAX_WORKERS, total))
            pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="vhub-fed")
            futs = []
            try:
                futs = [pool.submit(_query_one, k, t, a, c) for k, t, a, c in targets]
                try:
                    for fut in as_completed(futs, timeout=wave_budget_s):
                        if cancel_ev.is_set() or stop():
                            break
                        try:
                            s_key, s_title, raw_items = fut.result(timeout=0)
                        except Exception:  # noqa: BLE001
                            s_key, s_title, raw_items = "", "", None
                        if cancel_ev.is_set() or stop():
                            break
                        with lock:
                            done_count += 1
                            cur_done = done_count
                            if raw_items is not None:
                                ok_sites += 1
                            else:
                                failed_sites += 1
                        if s_key:
                            self._fed_site_result.emit(req_id, s_key, s_title, raw_items, cur_done, total)
                        if time.monotonic() >= deadline:
                            break
                except FuturesTimeoutError:
                    pass
                finally:
                    cancel_ev.set()
                    for pending in futs:
                        if not pending.done():
                            pending.cancel()
                            timed_out_sites += 1
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            return {
                "ok_sites": ok_sites,
                "failed_sites": failed_sites,
                "timed_out_sites": timed_out_sites,
                "total": total,
            }

        worker = FnWorker(_work, abandon=True)
        self._fed_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, rid=req_id, wk=worker: self._on_fed_search_done(rid, wk, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_fed_site_result(
        self,
        req_id: str,
        site_key: str,
        site_title: str,
        raw_items: Any,
        done_count: int,
        total_count: int,
    ) -> None:
        if req_id != self._catalog_req_id or self._db_section_shut:
            return
        if site_key and site_title:
            self._fed_site_titles[site_key] = site_title
        if raw_items is not None:
            self._push_live_latency(site_key)
            added: list[VhubVideoItem] = []
            for item in raw_items:
                if item is None:
                    continue
                if not is_compliant_vhub_text(getattr(item, "title", "")) or not is_compliant_vhub_text(
                    getattr(item, "badge", "")
                ):
                    continue
                item_sk = str(getattr(item, "site_key", "") or "").strip()
                if not item_sk:
                    try:
                        item = replace(item, site_key=site_key)
                        item_sk = site_key
                    except Exception:  # noqa: BLE001
                        item_sk = site_key
                norm_url = _normalize_dedup_url(str(getattr(item, "url", "") or ""))
                vid = str(getattr(item, "video_id", "") or "").strip()
                pair_key = (item_sk, vid) if (item_sk and vid) else None
                if norm_url and norm_url in self._fed_seen_urls:
                    continue
                if pair_key is not None and pair_key in self._fed_seen_keys:
                    continue
                if norm_url:
                    self._fed_seen_urls.add(norm_url)
                if pair_key is not None:
                    self._fed_seen_keys.add(pair_key)
                added.append(item)

            if added:
                had_items = bool(self._fed_items)
                self._fed_items.extend(added)
                self._displayed_query_sig = self._current_query_sig()
                self._displayed_cached_at = None
                if not had_items:
                    self.card_model.set_items(added)
                    self.body_stack.setCurrentWidget(self.card_view)
                    self.card_view.scrollToTop()
                else:
                    self.card_model.append_items(added)
                self.refresh_cache_badges()
                QTimer.singleShot(0, self, self._want_covers)

        self.state.show()
        scope_label = "高速直连源搜索" if self._fast_maccms_only else "全源搜索"
        self.state.set(
            f"{scope_label}「{self._query}」：{len(self._fed_items)} 条（{done_count}/{total_count} 源）",
            retry=False,
        )

    def _on_fed_search_done(self, req_id: str, worker: FnWorker, result: Any, _err: Any) -> None:
        if self._fed_worker is worker:
            self._fed_worker = None
            disconnect_all(worker.done)
            release(worker)
        if req_id != self._catalog_req_id or self._db_section_shut:
            return
        self._catalog_watchdog.stop()
        self._req_sig_map.pop(req_id, None)
        self._catalog_req_id = ""
        self._fed_cancel_ev = None
        self.pager.set(1, False)

        ok_sites = int(result.get("ok_sites", 0)) if isinstance(result, dict) else 0
        timed_out_sites = int(result.get("timed_out_sites", 0)) if isinstance(result, dict) else 0
        total = int(result.get("total", 0)) if isinstance(result, dict) else 0

        if not self._fed_items:
            self.card_model.set_items(())
            self._displayed_query_sig = None
            self._displayed_cached_at = None
            self._empty_action = self._load_catalog
            self._empty_secondary_action = self._switch_to_federated_search if self._fast_maccms_only else None
            self.empty_state.set_content(
                "没有找到视频",
                "已搜索高速直连源，可改搜全部可用源或换个关键词。" if self._fast_maccms_only else "已搜索全部可用源，换个关键词试试。",
                icon_name="search",
                action_text="重新搜索",
                secondary_text="改搜全源" if self._fast_maccms_only else "",
            )
            self.body_stack.setCurrentWidget(self.empty_state)
            self.state.set("")
            return

        self.body_stack.setCurrentWidget(self.card_view)
        prefix = "高速直连源共" if self._fast_maccms_only else "全源共"
        if timed_out_sites > 0:
            self.state.set(
                f"{prefix} {len(self._fed_items)} 条（{ok_sites}/{total} 源，已跳过慢源）",
                retry=False,
            )
        else:
            self.state.set(f"{prefix} {len(self._fed_items)} 条（{ok_sites}/{total} 源）", retry=False)
        QTimer.singleShot(0, self, self._want_covers)

    def _on_catalog_loaded(self, req_id: str, page_obj: Any) -> None:
        if (
            not req_id
            or not self._catalog_req_id
            or req_id != self._catalog_req_id
            or req_id in self._canceled_req_ids
            or self._db_section_shut
        ):
            return
        expected_sig = self._req_sig_map.get(req_id)
        cur_sig = self._current_query_sig()
        if expected_sig is not None and expected_sig != cur_sig:
            return
        raw_site = str(getattr(page_obj, "site_key", "") or "").strip()
        target_site = expected_sig[0] if expected_sig is not None else str(self._current_key or "").strip()
        if raw_site and target_site and raw_site != target_site:
            return

        self._catalog_watchdog.stop()
        self._req_sig_map.pop(req_id, None)
        self._catalog_req_id = ""
        self.verify_btn.hide()
        self.fast_direct_btn.hide()
        self.alt_source_btn.hide()

        if not isinstance(page_obj, VhubCatalogPage):
            raw_page = VhubCatalogPage(
                site_key=target_site or raw_site,
                items=tuple(getattr(page_obj, "items", ()) or ()),
                page=int(getattr(page_obj, "page", self._page) or self._page),
                has_next=bool(getattr(page_obj, "has_next", False)),
                categories=tuple(getattr(page_obj, "categories", ()) or ()),
            )
        else:
            raw_page = page_obj

        filtered_page = filter_compliant_catalog_page(raw_page)
        loaded_site = target_site or str(filtered_page.site_key or self._current_key or "").strip()
        items: list[VhubVideoItem] = []
        for it in filtered_page.items:
            it_sk = str(getattr(it, "site_key", "") or "").strip()
            if not it_sk and loaded_site:
                try:
                    it = replace(it, site_key=loaded_site)
                except Exception:  # noqa: BLE001
                    pass
            elif it_sk and loaded_site and it_sk != loaded_site:
                continue
            items.append(it)
        page_num = expected_sig[2] if expected_sig is not None else int(filtered_page.page or self._page)
        has_next = bool(filtered_page.has_next)
        dyn_cats = list(filtered_page.categories)
        filtered_page = replace(filtered_page, site_key=loaded_site, items=tuple(items), page=page_num)

        prev_swr_key = self._swr_active_key
        pre_cache_key = self._catalog_cache_key(loaded_site, self._category, page_num, self._query)
        self._swr_active_key = None

        self._push_live_latency(loaded_site)

        if dyn_cats:
            self._rebuild_categories(dyn_cats, select_key=self._category)

        self._page = page_num
        self._has_next = has_next
        cache_key = self._catalog_cache_key(loaded_site, self._category, page_num, self._query)
        was_swr = bool(prev_swr_key is not None and prev_swr_key in (pre_cache_key, cache_key))
        if items:
            self._put_cached_catalog(cache_key, filtered_page)

        self.pager.set(page_num, has_next)

        if not items:
            self.card_model.set_items(())
            self._displayed_query_sig = None
            self._displayed_cached_at = None
            self._empty_secondary_action = None
            if self._query and not self.search_scope_btn.isChecked() and len(self._sources) > 1:
                self._empty_action = self._switch_to_federated_search
                self.empty_state.set_content(
                    "没有找到视频",
                    "当前站点无匹配结果，可改搜全部已启用源。",
                    icon_name="search",
                    action_text="改搜全源",
                    secondary_text="",
                )
            else:
                self._empty_action = self._load_catalog
                self.empty_state.set_content(
                    "没有找到视频",
                    "换个关键词、分类或切换到其他视频源试试。",
                    icon_name="search" if self._query else "tv",
                    action_text="重新加载",
                    secondary_text="",
                )
            self.body_stack.setCurrentWidget(self.empty_state)
            self.state.set("")
            return

        existing_sig = [
            (str(getattr(it, "site_key", "")), str(getattr(it, "video_id", "")), str(getattr(it, "url", "")))
            for it in self.card_model.items()
        ]
        incoming_sig = [
            (str(getattr(it, "site_key", "")), str(getattr(it, "video_id", "")), str(getattr(it, "url", "")))
            for it in items
        ]
        if not (was_swr and existing_sig == incoming_sig):
            self.card_model.set_items(items)
            if not was_swr:
                self.card_view.scrollToTop()
        self.refresh_cache_badges()
        self._displayed_query_sig = self._current_query_sig()
        self._displayed_cached_at = None
        self.body_stack.setCurrentWidget(self.card_view)
        self.state.show()
        self.state.set(f"{len(items)} 条 · 第 {page_num} 页", retry=False)
        self._want_covers()

    # ------------------------------------------------------------------ automatic infinite scroll
    def _maybe_trigger_infinite_scroll(self, *, force_at_boundary: bool = False) -> bool:
        if (
            self._db_section_shut
            or not self.isVisible()
            or self._federated_active
            or not self._has_next
            or self._catalog_req_id
            or self._append_worker is not None
            or self._append_req_id
            or self.body_stack.currentWidget() is not self.card_view
            or self.card_model.rowCount() <= 0
        ):
            return False
        if not force_at_boundary:
            sb = self.card_view.verticalScrollBar()
            maximum = int(sb.maximum())
            if maximum <= 0:
                return False
            if float(sb.value()) < float(maximum) * _INFINITE_SCROLL_THRESHOLD:
                return False
        return self._start_append_next_page()

    def _start_append_next_page(self) -> bool:
        if (
            self._db_section_shut
            or not self.isVisible()
            or self._federated_active
            or not self._has_next
            or self._catalog_req_id
            or self._append_worker is not None
            or self._append_req_id
            or self.body_stack.currentWidget() is not self.card_view
            or self.card_model.rowCount() <= 0
        ):
            return False

        adapter = self._current_adapter()
        if adapter is None:
            return False
        next_page = max(1, int(self._page or 1)) + 1
        site_key = self._current_key
        cat = self._category
        qry = self._query
        cache_key = self._catalog_cache_key(site_key, cat, next_page, qry)
        cached = self._get_cached_catalog(cache_key)
        if cached is not None and cached.items:
            self._append_target_page = next_page
            self._append_target_site = site_key
            self._append_target_sig = cache_key
            self._apply_appended_page(site_key, next_page, cached)
            return True

        if getattr(adapter, "requires_webengine_catalog", False) and not webengine_available():
            return False

        base_url = (
            adapter.build_search_url(qry, page=next_page)
            if qry
            else adapter.build_list_url(category=cat, page=next_page)
        )
        cookies = self._cookies_for(base_url) or None

        self._append_gen += 1
        gen = self._append_gen
        self._append_target_page = next_page
        self._append_target_site = site_key
        self._append_target_sig = cache_key
        self.state.show()
        self.state.set(f"正在加载第 {next_page} 页…", retry=False)

        if getattr(adapter, "requires_webengine_catalog", False) and not cookies:
            if self._append_loader is None:
                loader = VhubCatalogLoader(self)
                loader.loaded.connect(self._on_append_loader_loaded)
                loader.failed.connect(self._on_append_loader_failed)
                loader.challenge_required.connect(self._on_append_loader_challenge)
                self._append_loader = loader
            profile, _ = self._ensure_web_context()
            self._append_loader_gen = gen
            self._append_req_id = self._append_loader.load_async(
                adapter,
                category=cat,
                page=next_page,
                query=qry,
                profile=profile,
                cookies=cookies,
            )
            return True

        cancel_ev = threading.Event()
        self._append_cancel_ev = cancel_ev

        def _work(stop: Callable[[], bool]) -> VhubCatalogPage | None:
            def _is_stopped() -> bool:
                return bool(cancel_ev.is_set() or stop() or self._db_section_shut or gen != self._append_gen)

            if _is_stopped():
                return None
            return adapter.fetch_catalog(category=cat, page=next_page, query=qry, cookies=cookies, stop=_is_stopped)

        worker = FnWorker(_work, abandon=True)
        self._append_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=worker, sk=site_key, pg=next_page: self._on_append_worker_done(
                g, wk, sk, pg, res, err
            ),
            Qt.QueuedConnection,
        )
        worker.start()
        return True

    def _handle_append_failure(self, error: Any) -> None:
        self._append_target_page = 0
        self._append_target_site = ""
        self._append_target_sig = None
        if self._db_section_shut or self._federated_active or self.body_stack.currentWidget() is not self.card_view:
            return
        msg = redact_log_text(str(error or "加载下一页失败"))
        self._retry_action = self._start_append_next_page
        self.state.show()
        self.state.set(f"加载下一页失败：{msg}", retry=True)

    def _on_append_worker_done(
        self,
        gen: int,
        worker: FnWorker,
        site_key: str,
        expected_page: int,
        result: Any,
        error: Any,
    ) -> None:
        if self._append_worker is worker:
            self._append_worker = None
            self._append_cancel_ev = None
            disconnect_all(worker.done)
            release(worker)
        if gen != self._append_gen or self._db_section_shut:
            return
        if (
            self._federated_active
            or site_key != self._current_key
            or self.body_stack.currentWidget() is not self.card_view
            or (
                self._append_target_sig is not None
                and (
                    self._append_target_sig[0] != self._current_key
                    or self._append_target_sig[1] != self._category
                    or self._append_target_sig[3] != self._query
                )
            )
        ):
            return
        if error is not None or result is None:
            self._handle_append_failure(error)
            return
        self._apply_appended_page(site_key, expected_page, result)

    def _on_append_loader_loaded(self, req_id: str, page_obj: Any) -> None:
        if (
            not req_id
            or req_id != self._append_req_id
            or self._append_loader_gen != self._append_gen
            or self._db_section_shut
        ):
            return
        self._append_req_id = ""
        self._apply_appended_page(self._append_target_site, self._append_target_page, page_obj)

    def _on_append_loader_failed(self, req_id: str, *args) -> None:
        if (
            not req_id
            or req_id != self._append_req_id
            or self._append_loader_gen != self._append_gen
            or self._db_section_shut
        ):
            return
        self._append_req_id = ""
        self._handle_append_failure(args[0] if args else "加载下一页失败")

    def _on_append_loader_challenge(self, req_id: str, *_args) -> None:
        if (
            not req_id
            or req_id != self._append_req_id
            or self._append_loader_gen != self._append_gen
            or self._db_section_shut
        ):
            return
        self._append_req_id = ""
        self._handle_append_failure("需要完成站点验证")

    def _apply_appended_page(self, site_key: str, expected_page: int, page_obj: Any) -> None:
        if (
            self._db_section_shut
            or self._federated_active
            or site_key != self._current_key
            or self.body_stack.currentWidget() is not self.card_view
        ):
            return
        if self._append_target_sig is not None and (
            self._append_target_sig[0] != self._current_key
            or self._append_target_sig[1] != self._category
            or self._append_target_sig[3] != self._query
        ):
            return
        self._append_target_sig = None
        self._append_target_page = 0
        self._append_target_site = ""
        if not isinstance(page_obj, VhubCatalogPage):
            raw_page = VhubCatalogPage(
                site_key=str(getattr(page_obj, "site_key", "") or site_key).strip(),
                items=tuple(getattr(page_obj, "items", ()) or ()),
                page=int(getattr(page_obj, "page", expected_page) or expected_page),
                has_next=bool(getattr(page_obj, "has_next", False)),
                categories=tuple(getattr(page_obj, "categories", ()) or ()),
            )
        else:
            raw_page = page_obj

        filtered_page = filter_compliant_catalog_page(raw_page)
        actual_page = max(self._page + 1, int(filtered_page.page or expected_page))
        normalized_items: list[VhubVideoItem] = []
        for it in filtered_page.items:
            if it is None:
                continue
            it_sk = str(getattr(it, "site_key", "") or "").strip()
            if not it_sk and site_key:
                try:
                    it = replace(it, site_key=site_key)
                except Exception:  # noqa: BLE001
                    pass
            elif it_sk and site_key and it_sk != site_key:
                continue
            normalized_items.append(it)
        filtered_page = replace(filtered_page, site_key=site_key, items=tuple(normalized_items), page=actual_page)
        cache_key = self._catalog_cache_key(site_key, self._category, actual_page, self._query)
        if filtered_page.items:
            self._put_cached_catalog(cache_key, filtered_page)

        existing_items = self.card_model.items()
        seen_urls = {_normalize_dedup_url(str(getattr(it, "url", "") or "")) for it in existing_items}
        seen_urls.discard("")
        seen_keys = {
            (str(getattr(it, "site_key", "") or ""), str(getattr(it, "video_id", "") or ""))
            for it in existing_items
            if getattr(it, "video_id", "")
        }

        added: list[VhubVideoItem] = []
        for item in filtered_page.items:
            norm_u = _normalize_dedup_url(str(getattr(item, "url", "") or ""))
            pk = (str(getattr(item, "site_key", "") or site_key), str(getattr(item, "video_id", "") or ""))
            if norm_u and norm_u in seen_urls:
                continue
            if pk[1] and pk in seen_keys:
                continue
            if norm_u:
                seen_urls.add(norm_u)
            if pk[1]:
                seen_keys.add(pk)
            added.append(item)

        sb = self.card_view.verticalScrollBar()
        prev_scroll = int(sb.value())
        if added:
            self._empty_append_streak = 0
            self.card_model.append_items(added)
            if int(sb.value()) != prev_scroll:
                sb.setValue(prev_scroll)
            self.refresh_cache_badges()
        else:
            self._empty_append_streak += 1

        self._page = actual_page
        raw_has_next = bool(filtered_page.has_next)
        if not raw_page.items or self._empty_append_streak >= _MAX_EMPTY_APPEND_STREAK:
            self._has_next = False
        else:
            self._has_next = raw_has_next

        self._displayed_query_sig = self._current_query_sig()
        self._displayed_cached_at = None
        self._retry_action = self._load_catalog
        self.pager.set(self._page, self._has_next)
        total_loaded = self.card_model.rowCount()
        self.state.show()
        if self._has_next:
            self.state.set(f"已加载至第 {self._page} 页 · 当前 {total_loaded} 条", retry=False)
        else:
            self.state.set(f"已加载全部 {total_loaded} 条 · 第 {self._page} 页", retry=False)
        self._want_covers()

    def _on_catalog_challenge(self, req_id: str, url: str, kind: str) -> None:
        if (
            not req_id
            or not self._catalog_req_id
            or req_id != self._catalog_req_id
            or req_id in self._canceled_req_ids
            or self._db_section_shut
        ):
            return
        expected_sig = self._req_sig_map.pop(req_id, None)
        self._catalog_watchdog.stop()
        self._catalog_req_id = ""
        self._swr_active_key = None
        if expected_sig is not None and expected_sig != self._current_query_sig():
            return
        self._pending_challenge_url = str(url or "")
        self._pending_challenge_kind = str(kind or "cloudflare")
        self._pending_challenge_keyword = (self._query or extract_av_code(self._pending_challenge_url)).strip()
        self._pending_challenge_retry = self._load_catalog
        self._retry_action = self._load_catalog
        has_fast_alt = bool(self._pick_fastest_maccms_key())
        cta_label = "高速直连源搜同款" if self._pending_challenge_keyword else "切换最快直连源"
        if self._has_bound_cards_for_current_query():
            self.body_stack.setCurrentWidget(self.card_view)
            self.verify_btn.show()
            self._configure_fast_direct_cta(cta_label, in_state_line=has_fast_alt)
            self.state.show()
            self.state.set("该站点需要人工验证，通过后自动继续载入目录", retry=True)
        else:
            self.card_model.set_items(())
            self._displayed_query_sig = None
            self._displayed_cached_at = None
            self.verify_btn.hide()
            self.fast_direct_btn.hide()
            self.alt_source_btn.hide()
            self._empty_action = self._reopen_gate_dialog
            self._empty_secondary_action = self._on_challenge_fast_direct_clicked if has_fast_alt else None
            site_title = "" if self._federated_active else self._site_title_for(self._current_key)
            self.empty_state.set_content(
                f"{site_title} 需要完成站点验证" if site_title else "需要完成站点验证",
                "请点击下方按钮打开验证窗口，或直接切换至高速直连源。",
                icon_name="shield",
                action_text="站点验证",
                secondary_text=cta_label if has_fast_alt else "",
            )
            if has_fast_alt:
                self._configure_fast_direct_cta(cta_label, in_state_line=False)
            self.body_stack.setCurrentWidget(self.empty_state)
            self.state.set("该站点需要人工验证，通过后自动继续载入目录", retry=False)
            self.state.hide()
        self._open_gate_dialog(self._pending_challenge_url, self._pending_challenge_kind)

    def _on_catalog_failed(self, req_id: str, error_text: str) -> None:
        if (
            not req_id
            or not self._catalog_req_id
            or req_id != self._catalog_req_id
            or req_id in self._canceled_req_ids
            or self._db_section_shut
        ):
            return
        expected_sig = self._req_sig_map.pop(req_id, None)
        self._catalog_watchdog.stop()
        self._catalog_req_id = ""
        self._swr_active_key = None
        if expected_sig is not None and expected_sig != self._current_query_sig():
            return
        self._present_catalog_failure(error_text)

    def _present_catalog_failure(self, error_text: str) -> None:
        msg = str(error_text or "目录加载失败")
        self._retry_action = self._load_catalog
        cur_sig = self._current_query_sig()
        cached_entry = (
            None
            if cur_sig[0] in ("__federated__", "__fast_maccms__")
            else self._get_cached_catalog_entry(cur_sig)
        )
        if cached_entry is not None and cached_entry[1].items:
            wall_ts, cached_page = cached_entry
            if cached_page.categories:
                self._rebuild_categories(list(cached_page.categories), select_key=self._category)
            if not self._has_bound_cards_for_current_query():
                self.card_model.set_items(list(cached_page.items))
                self.pager.set(cached_page.page, cached_page.has_next)
            self._displayed_query_sig = self._current_query_sig()
            self._displayed_cached_at = wall_ts
            self.body_stack.setCurrentWidget(self.card_view)
            self.state.show()
            self.state.set(
                self._format_cache_state_text(
                    self.card_model.rowCount(),
                    cached_page.page,
                    cur_sig[0],
                    wall_ts,
                    error_msg=msg,
                ),
                retry=True,
            )
            return

        self._clear_displayed_cards()
        self.verify_btn.hide()
        self.fast_direct_btn.hide()
        self.alt_source_btn.hide()
        self._empty_action = self._load_catalog
        offer_fast_alt = self._is_web_source_blocked_error(msg) and bool(self._pick_fastest_maccms_key())
        if offer_fast_alt:
            self._pending_challenge_keyword = self._query.strip()
            cta_label = "高速直连源搜同款" if self._pending_challenge_keyword else "切换最快直连源"
            self._empty_secondary_action = self._on_challenge_fast_direct_clicked
        else:
            cta_label = ""
            self._empty_secondary_action = None
        site_title = "" if self._federated_active else self._site_title_for(self._current_key)
        self.empty_state.set_content(
            f"{site_title} 目录加载失败" if site_title else "目录加载失败",
            msg,
            icon_name="alert",
            action_text=f"重试 {site_title}" if site_title else "重试",
            secondary_text=cta_label,
        )
        if cta_label:
            self._configure_fast_direct_cta(cta_label, in_state_line=False)
        self.body_stack.setCurrentWidget(self.empty_state)
        self.state.set(msg, retry=True)
        self.state.hide()

    # ------------------------------------------------------------------ DPR-aware cover queue
    def _cancel_stale_covers(self, *, prune_caches: bool = False) -> None:
        """Cancel queued and in-flight cover decode jobs and optionally prune stale caches."""
        self._cover_gen += 1
        self._scroll_cover_timer.stop()
        want_fn = getattr(self.covers, "want", None)
        if callable(want_fn):
            try:
                want_fn([], keep=set())
            except Exception:  # noqa: BLE001
                pass
        if prune_caches:
            keep_urls = self.card_model.active_cover_urls()
            self.card_model.prune_covers(keep_urls)
            self.card_delegate.prune_pixmap_cache(keep_urls)

    def _fetch_cover(self, key: Any, stop: Callable[[], bool]) -> bytes:
        if isinstance(key, tuple) and len(key) == 2:
            url, hdr_pairs = key
            headers = {str(k): str(v) for k, v in hdr_pairs} if hdr_pairs else None
        else:
            url, headers = str(key), None
        return vhub_registry.fetch_cover_bytes(url, headers=headers, stop=stop)

    def _cover_key_for(self, item: Any) -> tuple[str, tuple[tuple[str, str], ...]] | None:
        curl = str(getattr(item, "cover_url", "") or "").strip()
        if not curl:
            return None
        hdrs = getattr(item, "cover_headers", ()) or ()
        if isinstance(hdrs, dict):
            hdr_tuple = tuple(sorted((str(k), str(v)) for k, v in hdrs.items()))
        else:
            hdr_tuple = tuple((str(k), str(v)) for k, v in hdrs)
        return (curl, hdr_tuple)

    def _want_covers(self, *_args) -> None:
        row_count = self.card_model.rowCount()
        if self._db_section_shut or row_count <= 0:
            return
        vis_rows = self.card_view.visible_rows()
        if not vis_rows:
            vis_rows = list(range(min(12, row_count)))
        vis_set = set(vis_rows)

        # Prioritize visible rows first, then 8 overscan items immediately ahead (or above), then the rest
        overscan_rows: list[int] = []
        if vis_rows:
            tail = max(vis_rows)
            for r in range(tail + 1, min(row_count, tail + 1 + _SCROLL_OVERSCAN_COUNT)):
                if r not in vis_set:
                    overscan_rows.append(r)
            if len(overscan_rows) < _SCROLL_OVERSCAN_COUNT:
                head = min(vis_rows)
                need = _SCROLL_OVERSCAN_COUNT - len(overscan_rows)
                for r in range(head - 1, max(-1, head - 1 - need), -1):
                    if r not in vis_set:
                        overscan_rows.append(r)

        prioritized_set = vis_set | set(overscan_rows)
        keys: list[Any] = []
        keep: set[Any] = set()
        for r in vis_rows:
            it = self.card_model.item_at(r)
            ck = self._cover_key_for(it) if it is not None else None
            if ck is not None:
                keys.append(ck)
                keep.add(ck)
        for r in overscan_rows:
            it = self.card_model.item_at(r)
            ck = self._cover_key_for(it) if it is not None else None
            if ck is not None:
                keys.append(ck)
        for r in range(row_count):
            if r in prioritized_set:
                continue
            it = self.card_model.item_at(r)
            ck = self._cover_key_for(it) if it is not None else None
            if ck is not None:
                keys.append(ck)
        if not keys:
            return
        self.covers.want(keys, keep=keep)
        for ck in keys:
            img = self.covers.image(ck)
            if img is not None:
                self.card_model.set_cover_image(ck[0], img, animate=False)

    # ------------------------------------------------------------------ hover Tier-1 stream pre-resolve
    def _is_hover_preresolve_enabled(self) -> bool:
        if self._hover_preresolve_enabled is not None:
            return bool(self._hover_preresolve_enabled)
        return not bool(os.environ.get("PYTEST_CURRENT_TEST"))

    def _normalize_resolved_stream(
        self,
        adapter: VhubSiteAdapter | None,
        item: VhubVideoItem,
        result: Any,
    ) -> VhubStreamResult | None:
        if result is None:
            return None
        raw_url = str(getattr(result, "url", "") or "").strip()
        if not raw_url.lower().startswith(("http://", "https://")):
            return None
        if should_block_vhub_request(raw_url):
            return None
        allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
        try:
            safe_url = validate_vhub_url(raw_url, allow_loopback_for_tests=allow_lb)
        except ValueError:
            return None
        hdrs_raw = getattr(result, "headers", None)
        hdrs = dict(hdrs_raw) if isinstance(hdrs_raw, dict) else {}
        if not hdrs and adapter is not None:
            try:
                hdrs = dict(adapter.stream_headers(safe_url, referer_url=str(getattr(item, "url", "") or "")) or {})
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub hover stream_headers fallback ignored: %s", redact_log_text(str(exc)))
                hdrs = {}
        if isinstance(result, VhubStreamResult):
            if safe_url != result.url or hdrs != dict(result.headers or {}):
                try:
                    return replace(result, url=safe_url, headers=hdrs)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("vhub stream result copy skipped: %s", redact_log_text(str(exc)))
            return result
        return VhubStreamResult(
            url=safe_url,
            headers=hdrs,
            is_hls=bool(getattr(result, "is_hls", ".m3u8" in safe_url.lower())),
            candidates=tuple(getattr(result, "candidates", ()) or ()),
            subtitles=tuple(getattr(result, "subtitles", ()) or ()),
            title=str(getattr(result, "title", "") or getattr(item, "title", "") or ""),
            code=str(getattr(result, "code", "") or getattr(item, "code", "") or ""),
        )

    def _on_card_hovered_for_preresolve(self, row: int) -> None:
        self._hover_preresolve_timer.stop()
        self._hover_preresolve_row = -1
        if (
            row < 0
            or self._db_section_shut
            or not self.isVisible()
            or not self._is_hover_preresolve_enabled()
        ):
            self._cancel_hover_preresolve()
            return
        if self._stream_req_id or self._resolving_item is not None or self._hover_preresolve_promoted is not None:
            return
        item = self.card_model.item_at(row)
        if item is None or self._get_cached_stream(item) is not None:
            return
        cache_key = self._stream_cache_key(item)
        if (
            cache_key is not None
            and self._hover_preresolve_worker is not None
            and self._hover_preresolve_key == cache_key
        ):
            return
        adapter = self._adapter_for_item(item)
        if (
            adapter is None
            or (
                getattr(adapter, "requires_webengine_stream", False)
                and not getattr(item, "direct_play_url", "")
            )
        ):
            return
        self._hover_preresolve_row = row
        self._hover_preresolve_timer.start(_HOVER_PRERESOLVE_DELAY_MS)

    def _on_hover_preresolve_timeout(self) -> None:
        row = self._hover_preresolve_row
        self._hover_preresolve_row = -1
        if self._db_section_shut or row < 0 or not self.isVisible():
            return
        if self.card_view.hovered_row() != row:
            return
        item = self.card_model.item_at(row)
        if item is not None:
            self._start_hover_preresolve_item(item)

    def _start_hover_preresolve_item(self, item: VhubVideoItem) -> None:
        if self._db_section_shut or item is None or self._get_cached_stream(item) is not None:
            return
        if self._hover_preresolve_promoted is not None:
            return
        adapter = self._adapter_for_item(item)
        if adapter is None or (
            getattr(adapter, "requires_webengine_stream", False)
            and not getattr(item, "direct_play_url", "")
        ):
            return
        cache_key = self._stream_cache_key(item)
        if (
            cache_key is not None
            and self._hover_preresolve_worker is not None
            and self._hover_preresolve_key == cache_key
        ):
            return
        self._cancel_hover_preresolve()
        self._hover_preresolve_gen += 1
        gen = self._hover_preresolve_gen
        self._hover_preresolve_key = cache_key
        self._hover_preresolve_item = item
        cookies = self._cookies_for(item.url) or None

        def _work(stop: Callable[[], bool]) -> VhubStreamResult | None:
            if stop() or self._db_section_shut or gen != self._hover_preresolve_gen:
                return None
            raw = adapter.resolve_stream_static(item, cookies=cookies, stop=stop)
            norm = self._normalize_resolved_stream(adapter, item, raw)
            if norm is not None and cache_key is not None and not self._db_section_shut:
                with self._hover_preresolve_lock:
                    self._hover_preresolve_ready[cache_key] = (item, norm)
            return norm

        worker = FnWorker(_work, abandon=True)
        self._hover_preresolve_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=worker, it=item, ck=cache_key: self._on_hover_preresolve_done(
                g, wk, it, ck, res, err
            ),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_hover_preresolve_done(
        self,
        gen: int,
        worker: FnWorker,
        item: VhubVideoItem,
        cache_key: tuple[str, str] | None,
        result: Any,
        error: Any,
    ) -> None:
        if self._hover_preresolve_worker is worker:
            self._hover_preresolve_worker = None
            self._hover_preresolve_key = None
            self._hover_preresolve_item = None
            disconnect_all(worker.done)
            release(worker)
        self._harvest_hover_preresolve_ready()
        if not self._db_section_shut and error is None and isinstance(result, VhubStreamResult) and result.url:
            self._put_cached_stream(item, result)

        promoted = self._hover_preresolve_promoted
        if promoted is None or gen != self._hover_preresolve_gen:
            return
        promoted_item, allow_cross_site, resume_ms = promoted
        if cache_key is not None and self._stream_cache_key(promoted_item) != cache_key:
            return
        self._hover_preresolve_promoted = None
        self._resolving_item = None
        self._resolving_started_at = 0.0
        self._resolving_cross_site = False
        self._resolving_resume_ms = 0
        self.card_model.set_resolving_url("")
        self.card_view.sync_animation_state()
        if self._db_section_shut:
            return

        cached = self._get_cached_stream(promoted_item)
        if cached is not None:
            started = self._play_stream_on_bridge(
                promoted_item,
                cached,
                queue=self.card_model.items(),
                resume_position_ms=resume_ms,
            )
            if started:
                short_title = (promoted_item.title or promoted_item.code or promoted_item.video_id)[:36]
                self.state.show()
                self.state.set(f"正在原生播放器中播放：{short_title}", retry=False)
                return
            key = self._stream_cache_key(promoted_item)
            if key is not None:
                self._stream_cache.pop(key, None)
        # Static hover pre-resolve returned empty/failed -> seamlessly continue with full resolver
        self._resolve_and_play(
            promoted_item,
            bypass_cache=True,
            allow_cross_site=allow_cross_site,
            resume_position_ms=resume_ms,
        )

    def _cancel_hover_preresolve(
        self,
        *,
        preserve_key: tuple[str, str] | None = None,
        force: bool = False,
    ) -> None:
        self._harvest_hover_preresolve_ready()
        self._hover_preresolve_timer.stop()
        self._hover_preresolve_row = -1
        if not force and self._hover_preresolve_promoted is not None:
            return
        if (
            not force
            and preserve_key is not None
            and self._hover_preresolve_worker is not None
            and self._hover_preresolve_key == preserve_key
        ):
            return
        self._hover_preresolve_gen += 1
        self._hover_preresolve_key = None
        self._hover_preresolve_item = None
        if force:
            self._hover_preresolve_promoted = None
        wk = self._hover_preresolve_worker
        self._hover_preresolve_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)

    def _on_cover_ready(self, key: Any) -> None:
        if self._db_section_shut:
            return
        cover_url = key[0] if isinstance(key, tuple) else str(key)
        if not self.card_model.has_cover_url(cover_url):
            return
        img = self.covers.image(key)
        if img is None:
            return
        self.card_model.set_cover_image(cover_url, img, animate=motion_enabled(self.card_view))
        self.card_view.notify_cover_arrived()

    # ------------------------------------------------------------------ card click & native player
    def _on_card_clicked(self, index: QModelIndex) -> None:
        self.stop_hover_preview(preserve_cache=True)
        if self.body_stack.currentWidget() is not self.card_view:
            return
        if not self._federated_active:
            cur_sig = self._current_query_sig()
            if self._displayed_query_sig is not None and self._displayed_query_sig != cur_sig:
                same_source = bool(self._current_key and self._displayed_query_sig[0] == self._current_key)
                if not same_source or (self._catalog_req_id and not self._swr_active_key):
                    return
            if self._displayed_query_sig is None and self._catalog_req_id:
                return
        if not index.isValid():
            return
        item = self.card_model.item_at(index.row())
        if item is None:
            return
        if not self._federated_active and self._current_key:
            item_site = str(getattr(item, "site_key", "") or "").strip()
            if item_site and item_site != self._current_key:
                return
        item_url = str(getattr(item, "url", "") or "")
        if item_url and self.card_model.resolving_url() == item_url:
            if (
                self._resolving_started_at > 0.0
                and (time.monotonic() - self._resolving_started_at) < _RESOLVE_CANCEL_DEBOUNCE_S
            ):
                return
            self._cancel_stream_resolve()
            return
        self._resolve_and_play(item)

    def _on_player_closed(self) -> None:
        self._cancel_stream_resolution()
        self._cancel_next_item_prewarm()

    def _cancel_stream_resolution(self) -> None:
        """Cancel active stream resolution cleanly when the standalone player closes."""
        self._cancel_stream_resolve(silent=True)

    def _cancel_stream_resolve(self, *, silent: bool = False) -> None:
        had_active = bool(
            self._stream_req_id
            or self._hover_preresolve_promoted is not None
            or self.card_model.resolving_url()
        )
        if self._hover_preresolve_promoted is not None:
            self._cancel_hover_preresolve(force=True)
        if self._stream_req_id:
            req = self._stream_req_id
            self._stream_req_id = ""
            try:
                self.stream_resolver.cancel(req)
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub stream_resolver cancel ignored: %s", redact_log_text(str(exc)))
        self._resolving_item = None
        self._resolving_started_at = 0.0
        self._resolving_cross_site = False
        self._resolving_resume_ms = 0
        self.card_model.set_resolving_url("")
        self.card_view.sync_animation_state()
        if had_active and not silent:
            self.state.set("已取消流解析", retry=False)

    def current_position_ms(self) -> int:
        """Return the standalone player's active playback timestamp in milliseconds (0 if idle)."""
        bridge = getattr(self, "player_bridge", None)
        if bridge is None:
            return 0
        pos_fn = getattr(bridge, "current_position_ms", None)
        if callable(pos_fn):
            try:
                pos = max(0, int(pos_fn() or 0))
                if pos > 0:
                    return pos
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub bridge current_position_ms ignored: %s", redact_log_text(str(exc)))
        win = getattr(bridge, "player_window", None) or getattr(bridge, "_window", None)
        if win is not None and _is_valid_qobject(win):
            player = getattr(win, "player", None)
            if player is not None and _is_valid_qobject(player):
                for attr in ("current_position_ms", "last_valid_position_ms"):
                    fn = getattr(player, attr, None)
                    if callable(fn):
                        try:
                            pos = max(0, int(fn() or 0))
                            if pos > 0:
                                return pos
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("vhub player %s ignored: %s", attr, redact_log_text(str(exc)))
            win_pos_fn = getattr(win, "_current_resume_pos_ms", None)
            if callable(win_pos_fn):
                try:
                    pos = max(0, int(win_pos_fn() or 0))
                    if pos > 0:
                        return pos
                except Exception as exc:  # noqa: BLE001
                    logger.debug("vhub window resume position ignored: %s", redact_log_text(str(exc)))
            last_pos = getattr(win, "_last_pos_ms", 0)
            try:
                pos = max(0, int(last_pos or 0))
                if pos > 0:
                    return pos
            except (TypeError, ValueError):
                pass
        return 0

    @staticmethod
    def _apply_bridge_resume_fallback(bridge: Any, position_ms: int) -> None:
        pos_ms = max(0, int(position_ms or 0))
        if pos_ms <= 0 or bridge is None:
            return
        win = getattr(bridge, "player_window", None) or getattr(bridge, "_window", None)
        if win is None or not _is_valid_qobject(win):
            return
        try:
            if hasattr(win, "_last_pos_ms"):
                win._last_pos_ms = pos_ms
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub resume window _last_pos_ms ignored: %s", redact_log_text(str(exc)))
        player = getattr(win, "player", None)
        if player is not None and _is_valid_qobject(player):
            try:
                if hasattr(player, "_pending_seek_ms"):
                    player._pending_seek_ms = pos_ms
                if hasattr(player, "_last_valid_pos_ms"):
                    player._last_valid_pos_ms = pos_ms
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub resume player pending seek ignored: %s", redact_log_text(str(exc)))
        set_pos_fn = getattr(win, "_set_position", None)
        if callable(set_pos_fn):
            try:
                set_pos_fn(pos_ms)
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub resume window _set_position ignored: %s", redact_log_text(str(exc)))

    def _play_stream_on_bridge(
        self,
        item: VhubVideoItem,
        stream: Any,
        *,
        queue: Sequence[Any] = (),
        resume_position_ms: int = 0,
    ) -> bool:
        bridge = self.player_bridge
        if bridge is None:
            return False
        pos_ms = max(0, int(resume_position_ms or 0))
        play_fn = bridge.play_stream
        try:
            params = inspect.signature(play_fn).parameters
        except (TypeError, ValueError):
            params = {}
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {"queue": queue}
        forwarded_kw = False
        if has_varkw or "resume_position_ms" in params:
            kwargs["resume_position_ms"] = pos_ms
            forwarded_kw = True
        elif "resume_ms" in params:
            kwargs["resume_ms"] = pos_ms
            forwarded_kw = True
        started = bool(play_fn(item, stream, **kwargs))
        self._bind_player_prewarm_signal()
        if started and pos_ms > 0 and not forwarded_kw:
            self._apply_bridge_resume_fallback(bridge, pos_ms)
        return started

    # ------------------------------------------------------------------ 85% queue background pre-resolve & prewarm
    def _on_bridge_playback_started(self, _item: Any = None) -> None:
        if not self._db_section_shut:
            self._bind_player_prewarm_signal()

    def _bind_player_prewarm_signal(self) -> bool:
        """Safely bind ``next_item_prewarm_requested`` on the standalone player window (or bridge) if present."""
        if self._db_section_shut:
            return False
        alive: list[tuple[weakref.ref[Any], Any]] = []
        bound_objs: list[Any] = []
        for ref, sig in self._prewarm_bound_signals:
            obj = ref()
            if obj is not None and (not isinstance(obj, QObject) or _is_valid_qobject(obj)):
                alive.append((ref, sig))
                bound_objs.append(obj)
        self._prewarm_bound_signals = alive

        bridge = getattr(self, "player_bridge", None)
        win = (
            getattr(bridge, "player_window", None) or getattr(bridge, "_window", None)
            if bridge is not None
            else None
        )
        for target in (bridge, win):
            if target is None:
                continue
            if isinstance(target, QObject) and not _is_valid_qobject(target):
                continue
            if any(existing is target for existing in bound_objs):
                continue
            sig = getattr(target, "next_item_prewarm_requested", None)
            if sig is None or not callable(getattr(sig, "connect", None)):
                continue
            try:
                sig.connect(self._on_next_item_prewarm_requested)
                self._prewarm_bound_signals.append((weakref.ref(target), sig))
                bound_objs.append(target)
            except (RuntimeError, TypeError, AttributeError) as exc:
                logger.debug("vhub prewarm signal connect skipped: %s", redact_log_text(str(exc)))
        return bool(self._prewarm_bound_signals)

    def _unbind_player_prewarm_signals(self) -> None:
        bound = list(self._prewarm_bound_signals)
        self._prewarm_bound_signals.clear()
        for ref, sig in bound:
            obj = ref()
            if obj is None or (isinstance(obj, QObject) and not _is_valid_qobject(obj)):
                continue
            _safe_disconnect(sig, self._on_next_item_prewarm_requested)

    def _cancel_next_item_prewarm(self) -> None:
        self._next_prewarm_gen += 1
        self._next_prewarm_inflight_key = None
        wk = self._next_prewarm_worker
        self._next_prewarm_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)

    def _resolve_vhub_item_for_prewarm(self, entry: Any = None, *extra: Any) -> VhubVideoItem | None:
        bridge = getattr(self, "player_bridge", None)
        win = (
            getattr(bridge, "player_window", None) or getattr(bridge, "_window", None)
            if bridge is not None
            else None
        )
        candidate = entry
        if isinstance(candidate, int):
            if extra and extra[0] is not None:
                candidate = extra[0]
            else:
                row_idx = candidate
                candidate = None
                if win is not None:
                    q = getattr(win, "_queue", None)
                    if isinstance(q, Sequence) and 0 <= row_idx < len(q):
                        candidate = q[row_idx]
                if candidate is None:
                    candidate = self.card_model.item_at(row_idx)
        elif candidate is None:
            if win is not None:
                q = getattr(win, "_queue", None)
                qpos = getattr(win, "_queue_pos", -1)
                if isinstance(q, Sequence) and 0 <= int(qpos) + 1 < len(q):
                    candidate = q[int(qpos) + 1]
            if candidate is None and bridge is not None:
                cur_it = getattr(bridge, "current_item", None)
                if cur_it is not None:
                    cur_key = self._stream_cache_key(cur_it)
                    items = self.card_model.items()
                    for idx, it in enumerate(items):
                        if it is cur_it or (cur_key is not None and self._stream_cache_key(it) == cur_key):
                            if idx + 1 < len(items):
                                candidate = items[idx + 1]
                            break

        if candidate is None:
            return None
        if isinstance(candidate, VhubVideoItem):
            return candidate
        if hasattr(candidate, "site_key") and hasattr(candidate, "url") and not hasattr(candidate, "detail_url"):
            return candidate  # duck-typed VhubVideoItem

        vod_id = str(getattr(candidate, "vod_id", "") or "").strip()
        cand_key = str(getattr(candidate, "key", "") or "").strip()
        detail_url = _normalize_dedup_url(str(getattr(candidate, "detail_url", "") or getattr(candidate, "url", "") or ""))
        item_map = getattr(bridge, "_item_by_vod_id", None) if bridge is not None else None
        if isinstance(item_map, dict) and vod_id:
            direct_hit = item_map.get(vod_id)
            if direct_hit is not None:
                return direct_hit

        search_pools: list[Any] = []
        if isinstance(item_map, dict):
            search_pools.extend(item_map.values())
        search_pools.extend(self.card_model.items())

        clean_key_fn = getattr(bridge, "_clean_cinema_key", None) if bridge is not None else None
        for item in search_pools:
            if item is None:
                continue
            it_url = _normalize_dedup_url(str(getattr(item, "url", "") or ""))
            if detail_url and it_url and it_url == detail_url:
                return item
            it_site = str(getattr(item, "site_key", "") or "").strip()
            it_vid = str(getattr(item, "video_id", "") or "").strip()
            if cand_key and it_site and it_vid and f"{it_site}:{it_vid}" == cand_key:
                return item
            if cand_key and callable(clean_key_fn):
                try:
                    if clean_key_fn(item) == cand_key:
                        return item
                except Exception as exc:  # noqa: BLE001
                    logger.debug("vhub prewarm key match skipped: %s", redact_log_text(str(exc)))
            it_code = str(getattr(item, "code", "") or "").strip()
            if vod_id and (it_vid == vod_id or (it_code and it_code == vod_id)):
                return item

        raw_detail = str(getattr(candidate, "detail_url", "") or getattr(candidate, "url", "") or "").strip()
        src_key = str(getattr(candidate, "source_id", "") or self._current_key or "").strip()
        if raw_detail.lower().startswith(("http://", "https://")) and src_key:
            return VhubVideoItem(
                site_key=src_key,
                video_id=vod_id or cand_key or raw_detail,
                title=str(getattr(candidate, "title", "") or vod_id or ""),
                url=raw_detail,
                cover_url=str(getattr(candidate, "poster_url", "") or ""),
                code=str(getattr(candidate, "remarks", "") or ""),
            )
        return None

    @staticmethod
    def _primary_playable_url_for_stream(stream: Any) -> str:
        raw_cands = getattr(stream, "candidates", None) or ()
        first_cand_url = ""
        seen: set[str] = set()
        for cand in raw_cands:
            cu = str(getattr(cand, "url", "") or "").strip()
            if not cu or cu in seen or should_block_vhub_request(cu):
                continue
            seen.add(cu)
            if not first_cand_url:
                first_cand_url = cu
        primary_url = str(getattr(stream, "url", "") or "").strip()
        if primary_url and primary_url not in seen and not should_block_vhub_request(primary_url):
            return primary_url
        return first_cand_url or primary_url

    @staticmethod
    def _invoke_prewarm_callable(
        fn: Callable[..., Any],
        stream_url: str,
        *,
        headers: dict[str, str],
        upstream_proxy: str | None,
    ) -> str:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_varkw or "headers" in params:
            kwargs["headers"] = dict(headers)
        if "background" in params:
            kwargs["background"] = True
        if "episode_name" in params:
            # Never disclose film title or site name in privacy player overlays
            kwargs["episode_name"] = ""
        if "proxy" in params:
            kwargs["proxy"] = upstream_proxy
        if "filter_ads" in params:
            kwargs["filter_ads"] = True
        if "ad_strip" in params:
            kwargs["ad_strip"] = True
        return str(fn(stream_url, **kwargs) or "")

    def _dispatch_proxy_prewarm(self, item: VhubVideoItem, stream: VhubStreamResult) -> str:
        if self._db_section_shut or item is None or stream is None:
            return ""
        stream_url = self._primary_playable_url_for_stream(stream)
        if not stream_url.lower().startswith(("http://", "https://")) or should_block_vhub_request(stream_url):
            return ""
        adapter = self._adapter_for_item(item)
        allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))
        try:
            safe_url = validate_vhub_url(stream_url, allow_loopback_for_tests=allow_lb)
        except ValueError:
            return ""

        headers = dict(getattr(stream, "headers", None) or {})
        if not any(k.lower() == "user-agent" for k in headers):
            headers["User-Agent"] = DEFAULT_DESKTOP_UA

        bridge = getattr(self, "player_bridge", None)
        win = (
            getattr(bridge, "player_window", None) or getattr(bridge, "_window", None)
            if bridge is not None
            else None
        )
        if isinstance(win, QObject) and not _is_valid_qobject(win):
            win = None
        player = getattr(win, "player", None) if win is not None else None
        if isinstance(player, QObject) and not _is_valid_qobject(player):
            player = None
        proxy = (
            getattr(player, "_proxy", None)
            or getattr(bridge, "_proxy", None)
            or getattr(win, "_proxy", None)
        )
        upstream = self._resolve_upstream_proxy()

        targets = (
            getattr(player, "prewarm_next_episode", None),
            getattr(proxy, "prewarm_next_stream", None),
            getattr(bridge, "prewarm_next_stream", None),
            getattr(win, "prewarm_next_stream", None),
        )
        for fn in targets:
            if not callable(fn):
                continue
            try:
                res_url = self._invoke_prewarm_callable(
                    fn,
                    safe_url,
                    headers=headers,
                    upstream_proxy=upstream,
                )
                self._next_prewarmed_key = self._stream_cache_key(item)
                self._next_prewarmed_url = safe_url
                logger.debug(
                    "vhub background queue prewarm dispatched url=%s",
                    redact_sensitive_url(safe_url),
                )
                return res_url
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub proxy prewarm target skipped: %s", redact_log_text(str(exc)))
        return ""

    def _on_next_item_prewarm_requested(self, entry: Any = None, *extra: Any) -> None:
        if self._db_section_shut:
            return
        vhub_item = self._resolve_vhub_item_for_prewarm(entry, *extra)
        if vhub_item is None:
            return
        self.prewarm_next_queued_item(vhub_item)

    def prewarm_next_queued_item(self, item: Any) -> bool:
        """Resolve (into RAM only) and background-prewarm the next queued video via ``prewarm_next_stream``."""
        if self._db_section_shut or item is None:
            return False
        vhub_item = item if isinstance(item, VhubVideoItem) else self._resolve_vhub_item_for_prewarm(item)
        if vhub_item is None:
            return False
        local_path = self._find_cached_path_for_item(vhub_item)
        if local_path is not None and local_path.is_file():
            return False

        cache_key = self._stream_cache_key(vhub_item)
        if cache_key is not None and self._next_prewarm_inflight_key == cache_key:
            return False

        cached = self._get_cached_stream(vhub_item)
        if cached is not None:
            cached_url = self._primary_playable_url_for_stream(cached)
            if cache_key is not None and self._next_prewarmed_key == cache_key and self._next_prewarmed_url == cached_url:
                return True
            self._dispatch_proxy_prewarm(vhub_item, cached)
            return True

        adapter = self._adapter_for_item(vhub_item)
        if adapter is None or (
            getattr(adapter, "requires_webengine_stream", False)
            and not getattr(vhub_item, "direct_play_url", "")
        ):
            return False

        self._cancel_next_item_prewarm()
        gen = self._next_prewarm_gen
        self._next_prewarm_inflight_key = cache_key
        cookies = self._cookies_for(vhub_item.url) or None

        def _work(stop: Callable[[], bool]) -> VhubStreamResult | None:
            if stop() or self._db_section_shut or gen != self._next_prewarm_gen:
                return None
            raw = adapter.resolve_stream_static(vhub_item, cookies=cookies, stop=stop)
            return self._normalize_resolved_stream(adapter, vhub_item, raw)

        worker = FnWorker(_work, abandon=True)
        self._next_prewarm_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=worker, it=vhub_item, ck=cache_key: self._on_next_item_prewarm_done(
                g, wk, it, ck, res, err
            ),
            Qt.QueuedConnection,
        )
        worker.start()
        return True

    def _on_next_item_prewarm_done(
        self,
        gen: int,
        worker: FnWorker,
        item: VhubVideoItem,
        cache_key: tuple[str, str] | None,
        result: Any,
        error: Any,
    ) -> None:
        if self._next_prewarm_worker is worker:
            self._next_prewarm_worker = None
            disconnect_all(worker.done)
            release(worker)
        if cache_key is not None and self._next_prewarm_inflight_key == cache_key:
            self._next_prewarm_inflight_key = None
        if self._db_section_shut or gen != self._next_prewarm_gen or error is not None:
            return
        if isinstance(result, VhubStreamResult) and result.url:
            self._put_cached_stream(item, result)
            self._dispatch_proxy_prewarm(item, result)

    # ------------------------------------------------------------------ cross-source quick line switcher
    def _cancel_alt_source_search(self) -> None:
        self._alt_gen += 1
        ev = self._alt_cancel_ev
        self._alt_cancel_ev = None
        if ev is not None:
            ev.set()
        wk = self._alt_worker
        self._alt_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)

    def clear_alternate_sources(self) -> None:
        """Clear in-memory alternate mirror results and hide the quick line switcher strip."""
        self._cancel_alt_source_search()
        self._alt_sources.clear()
        self._alt_target_item = None
        self._alt_resume_position_ms = 0
        if hasattr(self, "alt_source_strip"):
            self.alt_source_strip.clear()

    def apply_alternate_sources(
        self,
        item: VhubVideoItem | None,
        alternates: Sequence[VhubAlternateSource],
        *,
        resume_position_ms: int | None = None,
    ) -> None:
        """Populate the cross-source quick line switcher strip strictly in memory."""
        self._alt_target_item = item
        self._alt_sources = list(alternates or ())
        pos_ms = (
            max(0, int(resume_position_ms))
            if resume_position_ms is not None
            else (self.current_position_ms() or self._alt_resume_position_ms)
        )
        self._alt_resume_position_ms = pos_ms
        hint = ""
        if item is not None:
            hint = str(getattr(item, "code", "") or getattr(item, "title", "") or "").strip()
        self.alt_source_strip.set_alternates(hint, self._alt_sources, resume_position_ms=pos_ms)
        self.alternate_sources_ready.emit(item, list(self._alt_sources))

    def find_alternate_sources_async(
        self,
        item: VhubVideoItem,
        *,
        auto_switch: bool = False,
        max_sources: int = 12,
        max_results: int = 8,
        resume_position_ms: int | None = None,
    ) -> int:
        """Concurrently discover healthy alternate portal mirrors matching ``item`` by code or title."""
        if self._db_section_shut or item is None:
            return self._alt_gen
        captured_pos = (
            max(0, int(resume_position_ms))
            if resume_position_ms is not None
            else (self.current_position_ms() or self._alt_resume_position_ms)
        )
        self._cancel_alt_source_search()
        gen = self._alt_gen
        self._alt_target_item = item
        self._alt_resume_position_ms = captured_pos
        cancel_ev = threading.Event()
        self._alt_cancel_ev = cancel_ev
        sources_snap = list(self._sources) if self._sources else None
        lite = not webengine_available()
        exclude_key = str(getattr(item, "site_key", "") or self._current_key or "").strip()
        short_lbl = str(getattr(item, "code", "") or getattr(item, "title", "") or "")[:24]
        self.state.show()
        self.state.set(f"正在为「{short_lbl}」查找健康备用源…", retry=False)

        def _work(stop: Callable[[], bool]) -> list[VhubAlternateSource]:
            def _stopped() -> bool:
                return bool(cancel_ev.is_set() or stop() or self._db_section_shut or gen != self._alt_gen)

            if _stopped():
                return []
            return vhub_registry.find_alternate_vhub_sources(
                item,
                exclude_site_key=exclude_key,
                sources=sources_snap,
                lite_mode=lite,
                max_sources=max_sources,
                max_results=max_results,
                cookies_fn=self._cookies_for,
                stop=_stopped,
                prefer_healthy=True,
            )

        worker = FnWorker(_work, abandon=True)
        self._alt_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=worker, it=item, auto=auto_switch, pos=captured_pos: self._on_alt_sources_done(
                g, wk, it, auto, res, err, resume_position_ms=pos
            ),
            Qt.QueuedConnection,
        )
        worker.start()
        return gen

    def _on_alt_sources_done(
        self,
        gen: int,
        worker: FnWorker,
        item: VhubVideoItem,
        auto_switch: bool,
        result: Any,
        error: Any,
        *,
        resume_position_ms: int = 0,
    ) -> None:
        if self._alt_worker is worker:
            self._alt_worker = None
            self._alt_cancel_ev = None
            disconnect_all(worker.done)
            release(worker)
        if gen != self._alt_gen or self._db_section_shut:
            return
        if error is not None:
            self.state.show()
            self.state.set("查找备用源失败，可重试或手动换源", retry=self._has_visible_cards())
            return
        alts = list(result or ())
        eff_pos = self.current_position_ms() or max(0, int(resume_position_ms or self._alt_resume_position_ms or 0))
        self.apply_alternate_sources(item, alts, resume_position_ms=eff_pos)
        if not alts:
            self.state.show()
            self.state.set("未找到其他健康备用源", retry=self._has_visible_cards())
            return
        self.state.show()
        self.state.set(f"已找到 {len(alts)} 个健康备用源，点击下方线路立即切换", retry=False)
        if auto_switch:
            self.switch_to_alternate(alts[0], resume_position_ms=eff_pos)

    def switch_to_alternate(
        self,
        alt: VhubAlternateSource,
        *,
        resume_position_ms: int | None = None,
    ) -> bool:
        """Immediately switch playback to the selected healthy alternate mirror, keeping timestamp."""
        if self._db_section_shut or alt is None or getattr(alt, "item", None) is None:
            return False
        self.stop_hover_preview()
        pos_ms = (
            max(0, int(resume_position_ms))
            if resume_position_ms is not None
            else (self.current_position_ms() or self._alt_resume_position_ms)
        )
        alt_item = alt.item
        stitle = str(getattr(alt, "site_title", "") or getattr(alt, "site_key", "") or "备用源").strip()
        self.state.show()
        self.state.set(f"已切换备用源：{stitle}", retry=False)
        self._resolve_and_play(
            alt_item,
            bypass_cache=True,
            allow_cross_site=True,
            resume_position_ms=pos_ms,
        )
        return True

    def _on_alternate_selected(self, alt: Any, resume_position_ms: int | None = None) -> None:
        if isinstance(alt, VhubAlternateSource) or getattr(alt, "item", None) is not None:
            pos_ms = (
                max(0, int(resume_position_ms))
                if resume_position_ms is not None
                else self.alt_source_strip.current_position_ms()
            )
            self.switch_to_alternate(alt, resume_position_ms=pos_ms)

    def _on_alternate_selected_compat(self, alt: Any) -> None:
        if getattr(self.alt_source_strip, "_emitting_from_pill", False):
            return
        self._on_alternate_selected(alt, self.alt_source_strip.current_position_ms())

    def _on_alt_source_btn_clicked(self) -> None:
        pos_ms = self.current_position_ms() or self._alt_resume_position_ms
        target = self._alt_target_item or self._resolving_item
        if target is None and self.card_model.rowCount() > 0:
            target = self.card_model.item_at(0)
        if target is not None:
            self.find_alternate_sources_async(target, auto_switch=False, resume_position_ms=pos_ms)
        else:
            self.switch_to_fastest_maccms()

    def _resolve_and_play(
        self,
        item: VhubVideoItem,
        *,
        bypass_cache: bool = False,
        bypass_local_cache: bool = False,
        allow_cross_site: bool = False,
        resume_position_ms: int = 0,
    ) -> None:
        resume_ms = max(0, int(resume_position_ms or 0))
        self.stop_hover_preview(preserve_cache=True)
        self._harvest_hover_preresolve_ready()
        self.verify_btn.hide()
        self.fast_direct_btn.hide()
        self.alt_source_btn.hide()
        if not self._federated_active and not allow_cross_site:
            cur_key = str(self._current_key or "").strip()
            item_site = str(getattr(item, "site_key", "") or "").strip()
            if cur_key and item_site and item_site != cur_key:
                self._cancel_hover_preresolve(force=True)
                self._cancel_stream_resolve(silent=True)
                self.state.show()
                self.state.set("内容来源与当前选中源不一致，请刷新当前源", retry=self._has_visible_cards())
                return
            if cur_key and not item_site:
                try:
                    item = replace(item, site_key=cur_key)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("vhub item site_key fill skipped: %s", redact_log_text(str(exc)))

        target_key = self._stream_cache_key(item)
        if not bypass_local_cache:
            local_path = self._find_cached_path_for_item(item)
            if local_path is not None and local_path.is_file():
                self._cancel_hover_preresolve(preserve_key=target_key)
                self._cancel_stream_resolve(silent=True)
                if self._play_local_cached_item(item, local_path, resume_position_ms=resume_ms):
                    return
        if not bypass_cache:
            cached = self._get_cached_stream(item)
            if cached is not None:
                self._cancel_hover_preresolve(preserve_key=target_key)
                self._cancel_stream_resolve(silent=True)
                started = self._play_stream_on_bridge(
                    item,
                    cached,
                    queue=self.card_model.items(),
                    resume_position_ms=resume_ms,
                )
                if started:
                    short_title = (item.title or item.code or item.video_id)[:36]
                    self.state.show()
                    self.state.set(f"正在原生播放器中播放：{short_title}", retry=False)
                    return
                key = self._stream_cache_key(item)
                if key is not None:
                    self._stream_cache.pop(key, None)

            if (
                target_key is not None
                and self._hover_preresolve_worker is not None
                and self._hover_preresolve_key == target_key
            ):
                # Promote the already-running hover pre-resolve for this exact card instead of restarting it.
                if self._stream_req_id:
                    req = self._stream_req_id
                    self._stream_req_id = ""
                    try:
                        self.stream_resolver.cancel(req)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("vhub stream_resolver cancel ignored: %s", redact_log_text(str(exc)))
                self._hover_preresolve_promoted = (item, bool(allow_cross_site), resume_ms)
                self._resolving_item = item
                self._resolving_started_at = time.monotonic()
                self._resolving_cross_site = bool(allow_cross_site)
                self._resolving_resume_ms = resume_ms
                self._retry_action = lambda it=item, cs=allow_cross_site, pos=resume_ms: self._resolve_and_play(
                    it, bypass_cache=True, allow_cross_site=cs, resume_position_ms=pos
                )
                self.card_model.set_resolving_url(item.url)
                self.card_view.sync_animation_state()
                short_title = (item.title or item.code or item.video_id)[:30]
                self.state.set(f"正在解析「{short_title}」…", retry=False)
                return

        self._cancel_hover_preresolve(force=True)
        self._cancel_stream_resolve(silent=True)

        adapter = (
            self._current_adapter()
            if (not self._federated_active and not allow_cross_site and self._current_key)
            else self._adapter_for_item(item)
        )
        if (
            adapter is not None
            and getattr(adapter, "requires_webengine_stream", False)
            and not getattr(item, "direct_play_url", "")
            and not webengine_available()
        ):
            self._alt_target_item = item
            self._alt_resume_position_ms = max(resume_ms, self.current_position_ms())
            if self._has_visible_cards():
                self.alt_source_btn.show()
            self.state.set("当前 Lite 构建无法解析该动态站点流，请切换直连源", retry=False)
            return

        self._resolving_item = item
        self._resolving_started_at = time.monotonic()
        self._resolving_cross_site = bool(allow_cross_site)
        self._resolving_resume_ms = resume_ms
        self._retry_action = lambda it=item, cs=allow_cross_site, pos=resume_ms: self._resolve_and_play(
            it, bypass_cache=True, allow_cross_site=cs, resume_position_ms=pos
        )
        self.card_model.set_resolving_url(item.url)
        self.card_view.sync_animation_state()
        short_title = (item.title or item.code or item.video_id)[:30]
        self.state.set(f"正在解析「{short_title}」…", retry=False)

        profile: Any = None
        if adapter is not None and getattr(adapter, "requires_webengine_stream", False):
            profile, _ = self._ensure_web_context()
        elif self._profile is not None:
            profile = self._profile

        cookies = self._cookies_for(item.url)
        self._stream_req_id = self.stream_resolver.resolve_async(
            item,
            adapter=adapter,
            profile=profile,
            cookies=cookies or None,
        )

    def _on_stream_resolved(self, req_id: str, stream: Any) -> None:
        if req_id != self._stream_req_id or self._db_section_shut:
            return
        self._stream_req_id = ""
        item = self._resolving_item
        was_cross_site = self._resolving_cross_site
        resume_ms = self._resolving_resume_ms
        self._resolving_item = None
        self._resolving_started_at = 0.0
        self._resolving_cross_site = False
        self._resolving_resume_ms = 0
        self.card_model.set_resolving_url("")
        self.card_view.sync_animation_state()
        if (
            not self._federated_active
            and not was_cross_site
            and self._current_key
            and item is not None
            and str(getattr(item, "site_key", "") or self._current_key).strip() != self._current_key
        ):
            return
        if item is None or not isinstance(stream, VhubStreamResult) and not getattr(stream, "url", ""):
            self.state.set("未解析到可播放的媒体流", retry=self._has_visible_cards())
            return

        started = self._play_stream_on_bridge(
            item,
            stream,
            queue=self.card_model.items(),
            resume_position_ms=resume_ms,
        )
        if started:
            self._put_cached_stream(item, stream)
            short_title = (item.title or item.code or item.video_id)[:36]
            self.state.set(f"正在原生播放器中播放：{short_title}", retry=False)
        else:
            self.state.set("播放器未能启动该媒体流，可重试", retry=self._has_visible_cards())

    def _on_stream_challenge(self, req_id: str, url: str, kind: str) -> None:
        if req_id != self._stream_req_id or self._db_section_shut:
            return
        self._stream_req_id = ""
        item = self._resolving_item
        was_cross_site = self._resolving_cross_site
        saved_resume = max(self._resolving_resume_ms, self.current_position_ms())
        self._resolving_item = None
        self._resolving_started_at = 0.0
        self._resolving_cross_site = False
        self._resolving_resume_ms = 0
        self._alt_resume_position_ms = saved_resume
        self.card_model.set_resolving_url("")
        self.card_view.sync_animation_state()

        self._pending_challenge_url = str(url or (item.url if item is not None else ""))
        self._pending_challenge_kind = str(kind or "cloudflare")
        raw_kw = ""
        if item is not None:
            raw_kw = (
                str(getattr(item, "code", "") or "").strip()
                or extract_av_code(str(getattr(item, "title", "") or ""))
                or extract_av_code(self._pending_challenge_url)
                or self._query.strip()
                or str(getattr(item, "title", "") or "").strip()
            )
            self._pending_challenge_retry = (
                lambda it=item, cs=was_cross_site, pos=saved_resume: self._resolve_and_play(
                    it, bypass_cache=True, allow_cross_site=cs, resume_position_ms=pos
                )
            )
            self._retry_action = self._pending_challenge_retry
        else:
            raw_kw = (self._query or extract_av_code(self._pending_challenge_url)).strip()
        self._pending_challenge_keyword = raw_kw
        self._alt_target_item = item
        has_fast_alt = bool(self._pick_fastest_maccms_key())
        cta_label = "高速直连源搜同款" if raw_kw else "切换最快直连源"
        if self._has_visible_cards():
            self.verify_btn.show()
            self._configure_fast_direct_cta(cta_label, in_state_line=has_fast_alt)
            if item is not None:
                self.alt_source_btn.show()
            self.state.show()
            self.state.set("播放前需完成站点验证，通过后自动继续", retry=True)
        else:
            self.verify_btn.hide()
            self.fast_direct_btn.hide()
            self.alt_source_btn.hide()
            self.state.set("播放前需完成站点验证，通过后自动继续", retry=False)
            self.state.hide()
        site_title = self._site_title_for(getattr(item, "site_key", "")) if item is not None else ""
        self._open_gate_dialog(self._pending_challenge_url, self._pending_challenge_kind, site_title=site_title)

    def _on_stream_failed(self, req_id: str, error_text: str) -> None:
        if req_id != self._stream_req_id or self._db_section_shut:
            return
        self._stream_req_id = ""
        item = self._resolving_item
        was_cross_site = self._resolving_cross_site
        saved_resume = max(self._resolving_resume_ms, self.current_position_ms())
        self._resolving_item = None
        self._resolving_started_at = 0.0
        self._resolving_cross_site = False
        self._resolving_resume_ms = 0
        self._alt_resume_position_ms = saved_resume
        self.card_model.set_resolving_url("")
        self.card_view.sync_animation_state()
        if item is not None:
            self._alt_target_item = item
            self._retry_action = lambda it=item, cs=was_cross_site, pos=saved_resume: self._resolve_and_play(
                it, bypass_cache=True, allow_cross_site=cs, resume_position_ms=pos
            )
        msg = str(error_text or "媒体流解析失败")
        if self._has_visible_cards() and item is not None:
            self.alt_source_btn.show()
        if self._has_visible_cards() and self._is_web_source_blocked_error(msg, item=item) and self._pick_fastest_maccms_key():
            raw_kw = ""
            if item is not None:
                raw_kw = (
                    str(getattr(item, "code", "") or "").strip()
                    or extract_av_code(str(getattr(item, "title", "") or ""))
                    or extract_av_code(str(getattr(item, "url", "") or ""))
                    or self._query.strip()
                    or str(getattr(item, "title", "") or "").strip()
                )
            self._pending_challenge_keyword = raw_kw
            self._configure_fast_direct_cta(
                "高速直连源搜同款" if raw_kw else "切换最快直连源",
                in_state_line=True,
            )
            self.state.show()
        self.state.set(f"解析失败：{msg}", retry=self._has_visible_cards())

    def _on_player_resolve_next(self, item: Any) -> None:
        if self._db_section_shut or item is None:
            return
        self._resolve_and_play(item)

    # ------------------------------------------------------------------ verification gate dialog
    def _reopen_gate_dialog(self) -> None:
        if self._pending_challenge_url:
            self._open_gate_dialog(self._pending_challenge_url, self._pending_challenge_kind)

    def _open_gate_dialog(self, url: str, kind: str = "cloudflare", *, site_title: str = "") -> None:
        if self._db_section_shut or not url:
            return
        profile, _ = self._ensure_web_context()
        if not site_title:
            entry = self._current_entry()
            site_title = str(getattr(entry, "title", "") or self._current_key)
        if self._gate_dialog is None or not _is_valid_qobject(self._gate_dialog):
            dlg = VhubGateDialog(
                "",
                kind=kind,
                profile=profile,
                site_title=site_title,
                parent=self,
            )
            dlg.verified.connect(self._on_gate_verified)
            dlg.cancelled.connect(self._on_gate_cancelled)
            self._gate_dialog = dlg
        self._gate_dialog.load(url, kind=kind, site_title=site_title)
        self._gate_dialog.show()
        self._gate_dialog.raise_()
        self._gate_dialog.activateWindow()

    def _on_gate_verified(self, _url: str) -> None:
        if self._db_section_shut:
            return
        self._clear_stream_cache()
        self._clear_catalog_cache()
        clr = getattr(self.catalog_loader, "clear_cache", None)
        if callable(clr):
            try:
                clr()
            except Exception:  # noqa: BLE001
                pass
        self.verify_btn.hide()
        self.fast_direct_btn.hide()
        self.alt_source_btn.hide()
        retry = self._pending_challenge_retry
        self._pending_challenge_retry = None
        self._pending_challenge_url = ""
        self._pending_challenge_keyword = ""
        if callable(retry):
            retry()

    def _on_gate_cancelled(self) -> None:
        if self._db_section_shut:
            return
        if self._pending_challenge_url and self._has_visible_cards():
            self.verify_btn.show()
            if self._pick_fastest_maccms_key():
                cta_label = "高速直连源搜同款" if self._pending_challenge_keyword else "切换最快直连源"
                self._configure_fast_direct_cta(cta_label, in_state_line=True)
        else:
            self.verify_btn.hide()
            self.fast_direct_btn.hide()
            self.alt_source_btn.hide()

    # ------------------------------------------------------------------ source management drawer
    def open_source_drawer(self) -> VhubSourceDrawer:
        if self._source_drawer is None or not _is_valid_qobject(self._source_drawer):
            drawer = VhubSourceDrawer(self)
            drawer.sources_changed.connect(self._on_sources_changed)
            drawer.latency_updated.connect(self.source_bar.set_latency)
            self._source_drawer = drawer
        else:
            self._source_drawer.reload()
        self._source_drawer.show()
        self._source_drawer.raise_()
        self._source_drawer.activateWindow()
        return self._source_drawer

    def _on_sources_changed(self) -> None:
        prev = self._current_key
        self._refresh_sources(preserve_current=True)
        keys = self.source_bar.source_keys()
        if not keys:
            self._current_key = ""
            self._show_no_sources_empty()
            return
        if prev not in keys:
            self._select_source(self._pick_initial_source(), force_reload=True)

    # ------------------------------------------------------------------ local caching & offline playback
    def _cache_manager(self) -> Any | None:
        try:
            from ...core.db_cache_manager import shared_portal_cache_manager

            return shared_portal_cache_manager()
        except Exception:  # noqa: BLE001
            return None

    def _bind_cache_listener(self) -> None:
        if self._db_section_shut:
            return
        mgr = self._cache_manager()
        if mgr is None:
            return
        if self._cache_unbind is not None and self._cache_mgr_ref() is mgr:
            return
        old_unbind = self._cache_unbind
        self._cache_unbind = None
        self._cache_mgr_ref = lambda: None
        if callable(old_unbind):
            try:
                old_unbind()
            except Exception:  # noqa: BLE001
                pass
        ref = weakref.ref(self)

        def _on_event(event_name: str, _payload: Any = None) -> None:
            sec = ref()
            if sec is None or sec._db_section_shut:
                return
            try:
                sec._cache_event_signal.emit(str(event_name or ""))
            except RuntimeError:
                pass

        try:
            self._cache_unbind = mgr.add_listener(_on_event)
            self._cache_mgr_ref = weakref.ref(mgr)
        except Exception:  # noqa: BLE001
            self._cache_unbind = None
            self._cache_mgr_ref = lambda: None

    def _on_cache_event_queued(self, event_name: str) -> None:
        if self._db_section_shut:
            return
        if event_name == "settings_changed":
            self.refresh_cache_dir_hint()
        if not self._cache_badge_timer.isActive():
            self._cache_badge_timer.start()

    def _on_cache_badge_refresh_timeout(self) -> None:
        if not self._db_section_shut:
            self.refresh_cache_badges()

    def _cache_source_key_for(self, item: Any) -> str:
        return str(getattr(item, "site_key", "") or self._current_key or KEY).strip() or KEY

    def _cache_item_id_for(self, item: Any) -> str:
        return (
            str(getattr(item, "video_id", "") or "").strip()
            or str(getattr(item, "url", "") or "").strip()
            or str(getattr(item, "code", "") or "").strip()
        )

    def _find_cached_path_for_item(self, item: Any) -> Path | None:
        mgr = self._cache_manager()
        if mgr is None or item is None:
            return None
        source_key = self._cache_source_key_for(item)
        item_id = self._cache_item_id_for(item)
        if not item_id:
            return None
        try:
            return mgr.find_cached_path(KEY, source_key, item_id)
        except Exception:  # noqa: BLE001
            return None

    def refresh_cache_badges(self) -> None:
        """Refresh ``已缓存`` pill badges on the current card wall."""
        if self._db_section_shut:
            return
        mgr = self._cache_manager()
        if mgr is None:
            self.card_view.set_cached_keys(set())
            return
        cached_keys: set[str] = set()
        for item in self.card_model.items():
            source_key = self._cache_source_key_for(item)
            item_id = self._cache_item_id_for(item)
            if not item_id:
                continue
            try:
                if mgr.is_cached(KEY, source_key, item_id):
                    cached_keys.add(item_id)
                    if source_key:
                        cached_keys.add(f"{source_key}:{item_id}")
            except Exception:  # noqa: BLE001
                continue
        self.card_view.set_cached_keys(cached_keys)

    def refresh_cache_dir_hint(self) -> None:
        """Keep the toolbar cache-directory button tooltip concise and in sync."""
        if self._db_section_shut or not hasattr(self, "_cache_dir_btn"):
            return
        mgr = self._cache_manager()
        if mgr is None:
            self._cache_dir_btn.setToolTip("选择本地缓存目录")
            return
        try:
            out_dir = Path(mgr.effective_output_dir())
            leaf = out_dir.name or str(out_dir)
            self._cache_dir_btn.setToolTip(f"目录：{leaf[:14]}")
        except Exception:  # noqa: BLE001
            self._cache_dir_btn.setToolTip("选择本地缓存目录")

    def _on_pick_cache_dir(self) -> None:
        if self._db_section_shut:
            return
        try:
            from .db_cache_drawer import pick_portal_cache_directory

            chosen = str(pick_portal_cache_directory(self) or "").strip()
        except Exception as exc:  # noqa: BLE001
            self.state.show()
            self.state.set(f"无法打开目录选择器：{exc}", retry=False)
            return
        if chosen:
            self.refresh_cache_dir_hint()
            self.state.show()
            self.state.set(f"缓存目录已设为：{chosen}", retry=False)

    def _make_lazy_stream_resolver(self, item: VhubVideoItem) -> Callable[[], tuple[str, dict[str, str]]]:
        adapter = self._adapter_for_item(item)
        item_url = str(getattr(item, "url", "") or "").strip()
        cookies_snapshot = dict(self._cookies_for(item_url) or {})

        def _resolve() -> tuple[str, dict[str, str]]:
            direct = str(getattr(item, "direct_play_url", "") or "").strip()
            if direct.lower().startswith(("http://", "https://")):
                hdrs: dict[str, str] = {}
                if adapter is not None:
                    try:
                        hdrs = dict(adapter.stream_headers(direct, referer_url=item_url) or {})
                    except Exception:  # noqa: BLE001
                        hdrs = {}
                if not any(k.lower() == "user-agent" for k in hdrs):
                    hdrs["User-Agent"] = DEFAULT_DESKTOP_UA
                return (direct, hdrs)
            if adapter is None:
                raise RuntimeError("未找到视频源适配器，无法解析播放地址")
            res = adapter.resolve_stream_static(item, cookies=cookies_snapshot or None)
            if res is not None and str(getattr(res, "url", "") or "").strip():
                return (str(res.url).strip(), dict(getattr(res, "headers", None) or {}))
            raise RuntimeError("该视频需先在线播放完成页面解析后再缓存")

        return _resolve

    def _make_cover_fetcher(self, item: VhubVideoItem) -> Callable[[], bytes | None] | None:
        cover_url = str(getattr(item, "cover_url", "") or "").strip()
        if not cover_url:
            return None
        hdrs_raw = getattr(item, "cover_headers", ()) or ()
        hdrs = dict(hdrs_raw) if isinstance(hdrs_raw, dict) else {str(k): str(v) for k, v in hdrs_raw}

        def _fetch() -> bytes | None:
            return vhub_registry.fetch_cover_bytes(cover_url, headers=hdrs or None)

        return _fetch

    def _enqueue_item_cache(
        self,
        item: VhubVideoItem,
        *,
        custom_output_dir: str = "",
        silent: bool = False,
    ) -> str:
        mgr = self._cache_manager()
        if mgr is None or item is None:
            if not silent:
                self.state.show()
                self.state.set("本地缓存服务暂不可用", retry=False)
            return ""
        source_key = self._cache_source_key_for(item)
        item_id = self._cache_item_id_for(item)
        title = str(getattr(item, "title", "") or getattr(item, "code", "") or item_id or "视频").strip()
        cover_url = str(getattr(item, "cover_url", "") or "").strip()

        cached_stream = self._get_cached_stream(item)
        stream_url = ""
        headers: dict[str, str] = {}
        resolver: Callable[[], tuple[str, dict[str, str]]] | None = None
        if cached_stream is not None and str(getattr(cached_stream, "url", "") or "").strip():
            stream_url = str(cached_stream.url).strip()
            headers = dict(getattr(cached_stream, "headers", None) or {})
        else:
            resolver = self._make_lazy_stream_resolver(item)

        try:
            _task, outcome = mgr.enqueue_video(
                section_key=KEY,
                source_key=source_key,
                item_id=item_id,
                title=title,
                stream_url=stream_url,
                headers=headers,
                cover_url=cover_url,
                cover_fetcher=self._make_cover_fetcher(item),
                stream_resolver=resolver,
                custom_output_dir=str(custom_output_dir or "").strip(),
            )
        except Exception as exc:  # noqa: BLE001
            if not silent:
                self.state.show()
                self.state.set(f"加入缓存队列失败：{exc}", retry=False)
            return ""

        if not silent:
            self.state.show()
            if outcome == "already_cached":
                self.state.set("已缓存到本地", retry=False)
            elif outcome == "already_queued":
                self.state.set("已在缓存队列", retry=False)
            else:
                self.state.set("已加入缓存队列", retry=False)
            self.refresh_cache_badges()
        return str(outcome or "")

    def _on_card_download_requested(self, index: QModelIndex) -> None:
        if self._db_section_shut or not index.isValid():
            return
        self.stop_hover_preview()
        item = self.card_view.card_at_index(index)
        if item is not None:
            self._enqueue_item_cache(item)

    def _on_cache_current_page(self) -> None:
        if self._db_section_shut:
            return
        items = self.card_model.items()
        if not items:
            self.state.show()
            self.state.set("当前页暂无可缓存视频", retry=False)
            return
        queued = 0
        already_cached = 0
        already_queued = 0
        for item in items:
            outcome = self._enqueue_item_cache(item, silent=True)
            if outcome in ("queued", "requeued"):
                queued += 1
            elif outcome == "already_cached":
                already_cached += 1
            elif outcome == "already_queued":
                already_queued += 1
        self.state.show()
        if queued > 0:
            suffix = f"（已缓存 {already_cached} 部）" if already_cached > 0 else ""
            self.state.set(f"已将本页 {queued} 部视频加入缓存队列{suffix}", retry=False)
        elif already_cached == len(items):
            self.state.set("本页视频均已缓存到本地", retry=False)
        elif already_queued > 0:
            self.state.set("本页视频已在缓存队列", retry=False)
        else:
            self.state.set("未加入新的缓存任务", retry=False)
        self.refresh_cache_badges()

    def _play_local_cached_item(
        self,
        item: VhubVideoItem,
        local_path: Path,
        *,
        resume_position_ms: int = 0,
    ) -> bool:
        if self._db_section_shut or item is None or not local_path.is_file():
            return False
        play_local = getattr(self.player_bridge, "play_local_file", None)
        started = False
        pos_ms = max(0, int(resume_position_ms or 0))
        if callable(play_local):
            try:
                params = inspect.signature(play_local).parameters
            except (TypeError, ValueError):
                params = {}
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kwargs: dict[str, Any] = {"queue": self.card_model.items(), "section_key": KEY}
            forwarded_kw = False
            if has_varkw or "resume_position_ms" in params:
                kwargs["resume_position_ms"] = pos_ms
                forwarded_kw = True
            elif "resume_ms" in params:
                kwargs["resume_ms"] = pos_ms
                forwarded_kw = True
            started = bool(play_local(item, local_path, **kwargs))
            self._bind_player_prewarm_signal()
            if started and pos_ms > 0 and not forwarded_kw:
                self._apply_bridge_resume_fallback(self.player_bridge, pos_ms)
        if started:
            short_title = (
                str(getattr(item, "title", "") or getattr(item, "code", "") or getattr(item, "video_id", ""))[:36]
            )
            self.state.show()
            self.state.set(f"正在播放本地缓存：{short_title}", retry=False)
        return started

    def open_cached_item(self, source_key: str, item_id: str, output_path: str) -> bool:
        """Open a cached local video file directly in the standalone player window."""
        if self._db_section_shut:
            return False
        path_obj = Path(str(output_path or "").strip())
        if not path_obj.is_file():
            self.state.show()
            self.state.set("本地缓存文件不存在或已移动", retry=False)
            self.refresh_cache_badges()
            return False
        want_src = str(source_key or "").strip()
        want_id = str(item_id or "").strip()
        matched: VhubVideoItem | None = None
        for it in self.card_model.items():
            it_id = self._cache_item_id_for(it)
            it_src = self._cache_source_key_for(it)
            if it_id == want_id and (not want_src or it_src == want_src):
                matched = it
                break
        if matched is None:
            matched = VhubVideoItem(
                site_key=want_src or self._current_key or KEY,
                video_id=want_id or path_obj.stem,
                title=path_obj.stem,
                url="",
                cover_url="",
            )
        return self._play_local_cached_item(matched, path_obj)

    def _style_context_menu(self, menu: QMenu) -> None:
        menu_bg = studio_theme.color("menu")
        hov_bg = studio_theme.color("hover")
        border_tok = studio_theme.token("border")
        div_tok = studio_theme.token("divider")
        text_c = _ensure_wcag_contrast(studio_theme.color("text"), menu_bg, 4.5)
        muted_c = _ensure_wcag_contrast(studio_theme.color("muted"), menu_bg, 4.5)
        hov_text_c = _ensure_wcag_contrast(studio_theme.color("text"), hov_bg, 4.5)
        menu.setStyleSheet(
            f"QMenu {{ background: {menu_bg.name()}; color: {text_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 8px; padding: 4px; }}"
            f"QMenu::item {{ padding: 6px 14px; border-radius: 5px; }}"
            f"QMenu::item:selected {{ background: {hov_bg.name()}; color: {hov_text_c.name()}; }}"
            f"QMenu::item:disabled {{ color: {muted_c.name()}; }}"
            f"QMenu::separator {{ height: 1px; background: {div_tok}; margin: 4px 8px; }}"
        )

    def _close_context_menu(self) -> None:
        menu = self._ctx_menu
        self._ctx_menu = None
        if menu is not None:
            try:
                menu.close()
                menu.hide()
                menu.deleteLater()
            except RuntimeError:
                pass

    def _cache_item_to_picked_dir(self, item: VhubVideoItem) -> None:
        if self._db_section_shut or item is None:
            return
        try:
            from .db_cache_drawer import pick_portal_cache_directory

            chosen = str(pick_portal_cache_directory(self, persist=False) or "").strip()
        except Exception as exc:  # noqa: BLE001
            self.state.show()
            self.state.set(f"无法打开目录选择器：{exc}", retry=False)
            return
        if chosen:
            self._enqueue_item_cache(item, custom_output_dir=chosen)

    def _open_cached_dir(self, path: Path) -> None:
        try:
            from .db_cache_drawer import open_path_in_explorer

            open_path_in_explorer(path)
        except Exception as exc:  # noqa: BLE001
            self.state.show()
            self.state.set(f"无法打开目录：{exc}", retry=False)

    def _open_cache_dialog(self) -> None:
        try:
            from .db_cache_drawer import open_portal_cache_dialog

            open_portal_cache_dialog(self, section_key=KEY)
        except Exception as exc:  # noqa: BLE001
            self.state.show()
            self.state.set(f"无法打开缓存管理：{exc}", retry=False)

    def _on_card_context_menu(self, index: QModelIndex, global_pos: QPoint) -> None:
        if self._db_section_shut or not index.isValid():
            return
        self.stop_hover_preview()
        item = self.card_view.card_at_index(index)
        if item is None:
            return
        self._close_context_menu()
        cached_path = self._find_cached_path_for_item(item)
        has_local = cached_path is not None and cached_path.is_file()

        menu = QMenu(self)
        menu.setObjectName("vhubCardContextMenu")
        self._style_context_menu(menu)

        act_online = menu.addAction("在线播放")
        act_online.triggered.connect(lambda _c=False, it=item: self._resolve_and_play(it, bypass_local_cache=True))

        act_local = menu.addAction("播放本地缓存")
        act_local.setEnabled(has_local)
        if has_local and cached_path is not None:
            act_local.triggered.connect(lambda _c=False, it=item, p=cached_path: self._play_local_cached_item(it, p))

        act_alt = menu.addAction("切换备用源")
        act_alt.triggered.connect(lambda _c=False, it=item: self.find_alternate_sources_async(it))

        menu.addSeparator()

        act_cache = menu.addAction("缓存到本地")
        act_cache.triggered.connect(lambda _c=False, it=item: self._enqueue_item_cache(it))

        act_cache_dir = menu.addAction("选择目录并缓存…")
        act_cache_dir.triggered.connect(lambda _c=False, it=item: self._cache_item_to_picked_dir(it))

        menu.addSeparator()

        act_reveal = menu.addAction("打开所在目录")
        act_reveal.setEnabled(has_local)
        if has_local and cached_path is not None:
            act_reveal.triggered.connect(lambda _c=False, p=cached_path: self._open_cached_dir(p))

        act_mgr = menu.addAction("打开缓存管理")
        act_mgr.triggered.connect(self._open_cache_dialog)

        self._ctx_menu = menu
        menu.aboutToHide.connect(lambda m=menu: self._on_context_menu_hidden(m))
        menu.popup(global_pos)

    def _on_context_menu_hidden(self, menu: QMenu) -> None:
        if self._ctx_menu is menu:
            self._ctx_menu = None
        try:
            menu.deleteLater()
        except RuntimeError:
            pass


VhubSectionPage = VhubSection

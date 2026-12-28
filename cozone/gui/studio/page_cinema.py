"""COZONE Login-Free Online Cinema Workspace v2.0.

Key v2.0 upgrades:
- Pre-scaled HiDPI poster cache (0 UI-thread scaling) + pooled poster HTTP session + 10-min failure cache + 150MB disk LRU.
- Skeleton loading cards, hover play badge, watchlist star badge, and Continue Watching strip.
- Unified search / direct-URL bar (reclaims top height) + sub-second streaming search across all enabled sources.
- Monotonic _play_gen race guard, semantic episode alignment on route switch, non-destructive route cross-match,
  instant resume from history with background route hydration, widescreen & fullscreen episode drawer,
  and chunked/sortable/filterable episode selector for 50–1000+ episode series.
"""
from __future__ import annotations

import importlib
import inspect
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from PySide6.QtCore import SIGNAL, QEvent, QModelIndex, QObject, QPoint, QRectF, QSize, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_models import (
    CinemaCategory,
    CinemaItem,
    CinemaSource,
    PlayEpisode,
    PlayRoute,
    adjacent_episode_index,
    chronological_episode_indices,
    clean_cinema_title,
    detect_quality_badge,
    extract_episode_number,
    extract_search_queries,
    extract_year,
    is_direct_stream_url,
    make_item_key,
    match_episode_index,
    rank_backup_routes,
)
from ...core.cinema_metadata import (
    resolve_rating_badge,
    update_rating_cache,
    warm_rating_cache,
)
from ...core.cinema_sources import (
    CINEMA_VERTICALS,
    CinemaSourceStore,
    filter_items_for_vertical,
    match_vertical_provider_category,
)
from ...core.cinema_store import CinemaStore, WatchHistoryEntry, WatchlistEntry
from ...core.search_history_store import shared_search_history_store
from ...core.settings import app_dir
from ..qthreads import FnWorker, disconnect_all, release
from .cinema_poster_wall import (
    _CARD_H,
    _CARD_W,
    _POSTER_DRAW_H,
    _POSTER_DRAW_W,
    _POSTER_H as _POSTER_H,
    _AutoHeightPosterListView,
    _CinemaGridModel,
    _CinemaHeroBanner,
    _CinemaPosterDelegate,
    _PosterCache,
    _fmt_relative_time,
    _scale_crop_qimage,
    aggregate_cinema_search_results,
    cinema_search_group_key,
    format_poster_route_badge as format_poster_route_badge,
    format_poster_source_latency_badge as format_poster_source_latency_badge,
    format_resume_badge as format_resume_badge,
    merge_poster_card_item,
    normalize_cinema_media_type as normalize_cinema_media_type,
    normalize_cinema_search_title as normalize_cinema_search_title,
    resolve_poster_wall_palette as resolve_poster_wall_palette,
)
from .qt_utils import wcag_ensure_contrast
from .search_history_bar import SearchHistoryBar
from .theme import studio_theme
from .widgets import FlowLayout, StudioCard, _bind_theme_changed

if TYPE_CHECKING:
    import requests

    from .cinema_player import CinemaPlayerWidget as _CinemaPlayerWidgetType
    from .cinema_player_window import CinemaPlayerWindow as _CinemaPlayerWindowType
    from .cinema_sources_dialog import CinemaSourcesPanel

# Sunk lazily into _ensure_watch_view(); kept as module globals so tests can monkeypatch them cleanly.
CinemaPlayerWidget: type[_CinemaPlayerWidgetType] | None = None
CinemaPlayerWindow: type[_CinemaPlayerWindowType] | None = None

WEEKDAY_LABELS: tuple[tuple[int, str], ...] = (
    (1, "周一"),
    (2, "周二"),
    (3, "周三"),
    (4, "周四"),
    (5, "周五"),
    (6, "周六"),
    (7, "周日"),
)

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "requests": ("requests", ""),
    "HTTPAdapter": ("requests.adapters", "HTTPAdapter"),
    "fetch_cinema_detail": ("...core.cinema_providers", "fetch_cinema_detail"),
    "fetch_playable_catalog_page": ("...core.cinema_providers", "fetch_playable_catalog_page"),
    "get_source_latency_ms": ("...core.cinema_providers", "get_source_latency_ms"),
    "match_playable_routes": ("...core.cinema_providers", "match_playable_routes"),
    "search_cinema_sources": ("...core.cinema_providers", "search_cinema_sources"),
    "verify_stream_url": ("...core.cinema_providers", "verify_stream_url"),
    "get_curated_vertical_items": ("...core.cinema_curated", "get_curated_vertical_items"),
    "SUPPORTED_SUBTITLE_EXTS": ("...core.cinema_subtitles", "SUPPORTED_SUBTITLE_EXTS"),
    "download_online_subtitle": ("...core.cinema_subtitles", "download_online_subtitle"),
    "scan_local_subtitles": ("...core.cinema_subtitles", "scan_local_subtitles"),
    "search_online_subtitles": ("...core.cinema_subtitles", "search_online_subtitles"),
    "CinemaSourcesPanel": (".cinema_sources_dialog", "CinemaSourcesPanel"),
}
_LAZY_MODS: dict[str, Any] = {}


def _resolve_lazy_export(name: str) -> Any:
    g = globals()
    if name in g:
        return g[name]
    mod_name, attr_name = _LAZY_EXPORTS[name]
    mod = _LAZY_MODS.get(mod_name)
    if mod is None:
        mod = importlib.import_module(mod_name, __package__)
        _LAZY_MODS[mod_name] = mod
    return getattr(mod, attr_name) if attr_name else mod


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        return _resolve_lazy_export(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))


def _fmt_ms(ms: int) -> str:
    sec = max(0, int(ms or 0) // 1000)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

try:
    import shiboken6 as _shiboken6
except ImportError:  # pragma: no cover - PySide6 ships shiboken6
    _shiboken6 = None

_log = logging.getLogger("cozone.page_cinema")


def _qt_valid(obj: object) -> bool:
    """Return True when ``obj`` is a live Qt wrapper (or a non-Qt Python object)."""
    if obj is None:
        return False
    if _shiboken6 is not None:
        try:
            return bool(_shiboken6.isValid(obj))
        except TypeError:
            return True
    return True


def _stop_cache_recorder(rec: object) -> None:
    if rec is None:
        return
    try:
        rec.stop(cancel=True)  # type: ignore[attr-defined]
    except TypeError:
        try:
            rec.stop()  # type: ignore[attr-defined]
        except (OSError, RuntimeError, ValueError, AttributeError) as exc:
            _log.debug("cache recorder fallback stop failed: %s", exc)
    except (OSError, RuntimeError, ValueError, AttributeError) as exc:
        _log.debug("cache recorder cancel stop failed: %s", exc)


def _release_cache_proxy_url(proxy_obj: object, url: str, *, unpin: bool = True) -> None:
    if proxy_obj is None or not url:
        return
    try:
        if unpin and hasattr(proxy_obj, "unpin_stream"):
            proxy_obj.unpin_stream(url)
        if hasattr(proxy_obj, "cancel_stream"):
            proxy_obj.cancel_stream(url)
    except (OSError, RuntimeError, AttributeError, ValueError) as exc:
        _log.debug("release cache proxy stream %s failed: %s", url, exc)


@dataclass
class _ContinueCardSlot:
    item_key: str
    entry: WatchHistoryEntry
    card: QFrame
    thumb_lbl: QLabel
    go_btn: QPushButton
    prog_lbl: QLabel
    progress_bar: QProgressBar
    remove_btn: QPushButton
    poster_url: str = ""

try:
    from . import media_focus as media_focus_mod
    from .media_focus import claim_media_focus, release_media_focus
except ImportError:
    media_focus_mod = None  # type: ignore[assignment]

    def claim_media_focus(owner_key: str, pause_cb=None) -> None:
        return None

    def release_media_focus(owner_key: str) -> None:
        return None

_CINEMA_MEDIA_KEY_ACTIONS: dict[int, str] = {
    int(Qt.Key_MediaTogglePlayPause): "toggle_play",
    int(Qt.Key_MediaPlay): "play",
    int(Qt.Key_MediaPause): "pause",
    int(Qt.Key_MediaNext): "next",
    int(Qt.Key_MediaPrevious): "previous",
    int(Qt.Key_MediaStop): "stop",
    int(Qt.Key_VolumeMute): "toggle_mute",
}

_EP_CHUNK_SIZE = 30
_EP_FILTER_DEBOUNCE_MS = 80
_SCANDIR_CACHE_TTL_S = 5.0
_SUBTITLE_SUBDIRS: tuple[str, ...] = ("Subs", "subs", "Subtitles", "subtitles")
_SUBTITLE_HINT_RE = re.compile(r"[\W_]+")
_CACHE_TIMEOUT_SECONDS = 600.0
_SERIES_EP_RE = re.compile(
    r"(?:第\s*(\d{1,4})\s*[集话話期]|(?:^|[\s_\-.])(?:s\d{1,2})?e(?:p)?\s*(\d{1,4})(?:\b|$)|^\s*0*(\d{1,4})\s*$)",
    re.I,
)
_TRAILER_EP_MARKERS: tuple[str, ...] = ("预告", "先导", "花絮", "彩蛋", "特辑", "PV", "pv", "CM")


def _call_match_playable_routes(
    sources: Sequence[CinemaSource],
    title: str,
    *,
    year: str = "",
    proxy: str | None = None,
    timeout: float = 2.2,
    fast_mode: bool = False,
    stop=None,
) -> tuple[PlayRoute, ...]:
    """Invoke ``match_playable_routes`` safely across Wave-1/Wave-2/mock signatures via inspect."""
    fn = _resolve_lazy_export("match_playable_routes")
    kwargs: dict[str, object] = {
        "year": year,
        "proxy": proxy,
        "timeout": timeout,
        "stop": stop,
    }
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if fast_mode and (has_var_kw or "fast_mode" in params):
            kwargs["fast_mode"] = True
        if not has_var_kw:
            kwargs = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        if fast_mode:
            kwargs["fast_mode"] = True
    res = fn(sources, title, **kwargs)
    return tuple(res) if res else ()


def _poster_request_headers(url: str) -> dict[str, str]:
    headers = {"Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"}
    host = (urlsplit(url).hostname or "").lower()
    if host in {"douban.com", "doubanio.com"} or host.endswith((".douban.com", ".doubanio.com")):
        headers["Referer"] = "https://movie.douban.com/"
    elif host == "rrdynb.com" or host.endswith(".rrdynb.com"):
        headers["Referer"] = "https://www.rrdynb.com/"
    return headers


_MAX_POSTER_FETCH_BYTES = 2 * 1024 * 1024


def _read_bounded_response_bytes(resp: object, max_bytes: int = _MAX_POSTER_FETCH_BYTES) -> bytes:
    """Stream up to ``max_bytes`` from a requests.Response via iter_content(65536), falling back to .content."""
    limit = max(1, int(max_bytes))
    iter_fn = getattr(resp, "iter_content", None)
    if callable(iter_fn):
        buf = bytearray()
        for chunk in iter_fn(chunk_size=65536):
            if not chunk:
                continue
            rem = limit - len(buf)
            if rem <= 0:
                break
            if len(chunk) > rem:
                buf.extend(chunk[:rem])
                break
            buf.extend(chunk)
            if len(buf) >= limit:
                break
        return bytes(buf)
    raw = getattr(resp, "content", b"")
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw[:limit])
    return b""


class CinemaHubPage(QWidget):
    """Main stage for the Login-Free Online Cinema workspace v2.0."""

    download_links_requested = Signal(str)  # raw URLs sent to COZONE download queue
    search_4k_requested = Signal(str)       # 1-click "搜本片 4K 原盘（网盘/磁力）"
    watchlist_badge_changed = Signal(int)
    section_changed = Signal(str)
    watch_view_built = Signal()
    fullscreen_requested = Signal(bool)
    pip_requested = Signal()
    _poster_ready = Signal(str, object, bytes, float)  # (url, cropped_QImage, raw_bytes, dpr)
    _stream_cats_ready = Signal(int, object)  # (gen, list[CinemaCategory])
    _stream_item_ready = Signal(int, object, int, int)  # (gen, CinemaItem|None, done, total)
    _search_batch_ready = Signal(int, object, int, int)  # (gen, list[CinemaItem], done, total)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        base_dir = app_dir()
        self._base_dir = base_dir
        self._source_store = CinemaSourceStore(base_dir)
        self._store = CinemaStore(base_dir)
        self._startup_store_warmed = False
        self._watchlist_keys_loaded = False
        self._needs_viewport_repaint_on_show = False
        self._sources: list[CinemaSource] = self._source_store.load()
        self._current_section = "cinema_discover"
        self._current_vertical = "curated"
        self._current_weekday = 0  # 0 = all days, 1..7 = Mon..Sun
        self._curated_sub_feed = "all"
        self._provider_categories: list[CinemaCategory] = []
        self._vertical_buttons: dict[str, QPushButton] = {}
        self._weekday_buttons: dict[int, QPushButton] = {}
        self._curated_sub_buttons: dict[str, QPushButton] = {}
        self._active_ep_btn: QPushButton | None = None
        self._continue_thumb_labels: dict[str, list[tuple[QLabel, int, int]]] = {}
        self._continue_card_slots: list[_ContinueCardSlot] = []
        self._continue_card_by_key: dict[str, _ContinueCardSlot] = {}
        self._watchlist_thumb_labels: dict[str, list[tuple[QLabel, int, int]]] = {}
        self._current_category = "all"
        self._current_page = 1
        self._current_keyword = ""
        self._loaded_once = False
        self._watchlist_bg_checked = False
        self._loading_more = False
        self._has_more_pages = True
        self._req_gen = 0
        self._play_gen = 0
        self._catalog_worker: FnWorker | None = None
        self._streamed_count = 0
        self._active_workers: list[FnWorker] = []
        self._cur_item: CinemaItem | None = None
        self._cur_route_idx = 0
        self._cur_ep_idx = 0
        self._ep_reversed = False
        self._ep_chunk_idx = 0
        self._ep_filter_text = ""
        self._pending_ep_filter_text = ""
        self._widescreen_mode = True
        self._fullscreen = False
        self._fs_drawer_open = False
        self._pip_keep_alive = False
        self._playback_workers: list[FnWorker] = []
        self._cache_recorders: set[object] = set()
        self._cache_proxy_urls: set[str] = set()
        self._cache_cancel_events: set[threading.Event] = set()
        self._failed_routes_by_ep: dict[tuple[str, str], set[int]] = {}
        self._manual_switched_routes_by_ep: dict[tuple[str, str], set[int]] = {}
        self._cross_matched_by_ep: set[tuple[str, str]] = set()
        self._last_ep_pos_ms: int = 0
        self._last_ep_pos_key: tuple[str, str] = ("", "")
        self._active_resume_entry: WatchHistoryEntry | None = None
        self._raw_discover_items: list[CinemaItem] = []
        self._watchlist_keys_cache: set[str] = set()
        self._history_by_key: dict[str, WatchHistoryEntry] = {}
        self._history_by_title_key: dict[str, WatchHistoryEntry] = {}
        self._rating_mem_cache: dict[tuple[str, str], str] = {}
        self._scandir_cache: dict[str, tuple[float, int, dict[str, tuple[Path, int, bool]]]] = {}
        self._subtitle_session = None
        self._auto_sub_worker: FnWorker | None = None
        self._poster_cache = _PosterCache(disk_dir=base_dir / "cinema_posters")
        self._poster_inflight: set[str] = set()
        self._poster_pool: ThreadPoolExecutor | None = None
        self._poster_sessions: dict[str, requests.Session] = {}
        self._poster_sessions_lock = threading.Lock()
        self._hooked_mp = None

        self._poster_ready.connect(self._on_poster_loaded, Qt.QueuedConnection)
        self._stream_cats_ready.connect(self._on_stream_cats, Qt.QueuedConnection)
        self._stream_item_ready.connect(self._on_stream_item, Qt.QueuedConnection)
        self._search_batch_ready.connect(self._on_search_batch, Qt.QueuedConnection)

        self._root_lay = QVBoxLayout(self)
        self._root_lay.setContentsMargins(18, 10, 18, 10)
        self._root_lay.setSpacing(6)

        self.sub_stack = QStackedWidget(self)
        self._root_lay.addWidget(self.sub_stack, 1)

        self._watch_built = False
        self._watchlist_built = False
        self._watchlist_view_dirty = True
        self._sources_built = False

        self._build_discover_view()
        self._watch_placeholder_slot = QWidget(self.sub_stack)
        self.sub_stack.addWidget(self._watch_placeholder_slot)
        self._watchlist_placeholder_slot = QWidget(self.sub_stack)
        self.sub_stack.addWidget(self._watchlist_placeholder_slot)
        self._sources_placeholder_slot = QWidget(self.sub_stack)
        self.sub_stack.addWidget(self._sources_placeholder_slot)

        self._shut = False
        self._init_load_timer = QTimer(self)
        self._init_load_timer.setSingleShot(True)
        self._init_load_timer.setInterval(60)
        self._init_load_timer.timeout.connect(self._on_deferred_initial_load)

        self._watchlist_check_timer = QTimer(self)
        self._watchlist_check_timer.setSingleShot(True)
        self._watchlist_check_timer.setInterval(3500)
        self._watchlist_check_timer.timeout.connect(self._on_deferred_watchlist_check)

        # Lightweight 16ms single-shot coalescers so high-frequency poster loads & streaming never stall UI thread
        self._pending_poster_urls: set[str] = set()
        self._pending_item_keys: set[str] = set()
        self._pending_grid_full_repaint: bool = False
        self._pending_grid_height_sync: bool = False
        self._grid_repaint_timer = QTimer(self)
        self._grid_repaint_timer.setSingleShot(True)
        self._grid_repaint_timer.setInterval(16)
        self._grid_repaint_timer.timeout.connect(self._flush_grid_repaint)

        self._pending_stream_gen: int = -1
        self._pending_stream_items: list[CinemaItem] = []
        self._pending_stream_progress: tuple[int, int, int] | None = None
        self._pending_search_batch: tuple[int, list[CinemaItem], int, int] | None = None
        self._stream_flush_timer = QTimer(self)
        self._stream_flush_timer.setSingleShot(True)
        self._stream_flush_timer.setInterval(16)
        self._stream_flush_timer.timeout.connect(self._flush_stream_updates)

        self._pending_prefs: tuple[str, dict] | None = None
        self._prefs_save_timer = QTimer(self)
        self._prefs_save_timer.setSingleShot(True)
        self._prefs_save_timer.setInterval(400)
        self._prefs_save_timer.timeout.connect(self._flush_pending_prefs)

        self._ep_filter_timer = QTimer(self)
        self._ep_filter_timer.setSingleShot(True)
        self._ep_filter_timer.setInterval(_EP_FILTER_DEBOUNCE_MS)
        self._ep_filter_timer.timeout.connect(self._apply_ep_filter_debounced)

        self._sync_source_combo()
        _bind_theme_changed(self, "_on_theme_changed")
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            self._watchlist_check_timer.start()

    _LAZY_WATCH_ATTRS = frozenset({
        "_player_win",
        "player",
        "_watch_lay",
        "_watch_hdr",
        "_watch_side",
        "_fs_drawer",
        "watch_title_lbl",
        "route_pill_btn",
        "drawer_toggle_btn",
        "search_4k_btn",
        "watchlist_btn",
        "meta_lbl",
        "route_combo",
        "cross_match_btn",
        "local_cache_btn",
        "cancel_cache_btn",
        "batch_cache_btn",
        "send_pan_btn",
        "auto_sub_btn",
        "sub_minus_btn",
        "sub_offset_lbl",
        "sub_plus_btn",
        "ep_hint_lbl",
        "auto_next_btn",
        "ep_sort_btn",
        "ep_filter_edit",
        "_ep_chunk_bar",
        "_ep_chunk_flow",
        "_ep_scroll",
        "_ep_holder",
        "_ep_flow",
        "summary_box",
        "_watch_placeholder_title_lbl",
        "_watch_placeholder_sub_lbl",
        "pop_player_btn",
        "placeholder_back_btn",
        "_page_watch_placeholder",
        "_page_watch",
    })
    _LAZY_WATCHLIST_ATTRS = frozenset({
        "_page_watchlist",
        "wl_filter_edit",
        "check_upd_btn",
        "clear_hist_btn",
        "_watchlist_tabs",
        "_wl_wrap",
        "_wl_lay",
        "_hist_wrap",
        "_hist_lay",
    })
    _LAZY_SOURCES_ATTRS = frozenset({
        "sources_panel",
        "_page_sources",
    })

    def __getattr__(self, name: str):
        if name in self._LAZY_WATCH_ATTRS:
            self._ensure_watch_view()
            if name in self.__dict__:
                return self.__dict__[name]
        elif name in self._LAZY_WATCHLIST_ATTRS:
            self._ensure_watchlist_view()
            if name in self.__dict__:
                return self.__dict__[name]
        elif name in self._LAZY_SOURCES_ATTRS:
            self._ensure_sources_view()
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def _replace_stack_placeholder(self, slot_attr: str, real_widget: QWidget) -> None:
        slot = self.__dict__.get(slot_attr)
        if slot is not None:
            idx = self.sub_stack.indexOf(slot)
            if idx >= 0:
                self.sub_stack.insertWidget(idx, real_widget)
                self.sub_stack.removeWidget(slot)
                slot.deleteLater()
                self.__dict__[slot_attr] = None
                return
        if self.sub_stack.indexOf(real_widget) < 0:
            self.sub_stack.addWidget(real_widget)

    def _ensure_watch_view(self) -> QWidget:
        if not self._watch_built:
            self._watch_built = True
            self._build_watch_view()
            self.watch_view_built.emit()
        return self._page_watch

    def _ensure_watchlist_view(self) -> QWidget:
        if not self._watchlist_built:
            self._watchlist_built = True
            self._build_watchlist_view()
            if getattr(self, "_watchlist_view_dirty", False):
                self._watchlist_view_dirty = False
                self._refresh_watchlist_views(refresh_continue_bar=False)
        return self._page_watchlist

    def _ensure_sources_view(self) -> CinemaSourcesPanel:
        if not self._sources_built:
            self._sources_built = True
            self._build_sources_view()
        return self.sources_panel

    def _schedule_grid_repaint(
        self,
        *,
        full: bool = False,
        sync_height: bool = False,
        poster_url: str = "",
        item_key: str = "",
    ) -> None:
        if self._shut:
            return
        if poster_url:
            self._pending_poster_urls.add(poster_url)
        if item_key:
            self._pending_item_keys.add(item_key)
        if full:
            self._pending_grid_full_repaint = True
        if sync_height:
            self._pending_grid_height_sync = True
        if not self._grid_repaint_timer.isActive():
            self._grid_repaint_timer.start()

    def _flush_grid_repaint(self) -> None:
        if self._shut:
            self._pending_poster_urls.clear()
            self._pending_item_keys.clear()
            self._pending_grid_full_repaint = False
            self._pending_grid_height_sync = False
            return
        urls = self._pending_poster_urls
        keys = self._pending_item_keys
        full = self._pending_grid_full_repaint
        sync_h = self._pending_grid_height_sync
        self._pending_poster_urls = set()
        self._pending_item_keys = set()
        self._pending_grid_full_repaint = False
        self._pending_grid_height_sync = False
        try:
            if sync_h:
                self._sync_discover_grid_height()
            if full:
                self.grid_view.viewport().update()
            else:
                vp = self.grid_view.viewport()
                dirty_indices: list[QModelIndex] = []
                if urls:
                    dirty_indices.extend(self.grid_model.notify_urls_loaded(urls))
                if keys:
                    dirty_indices.extend(self.grid_model.notify_item_keys_changed(keys))
                seen_rows: set[int] = set()
                for idx in dirty_indices:
                    row = idx.row()
                    if row in seen_rows:
                        continue
                    seen_rows.add(row)
                    rect = self.grid_view.visualRect(idx)
                    if rect.isValid():
                        vp.update(rect.adjusted(-4, -4, 4, 4))
            if urls and hasattr(self, "hero_banner"):
                cur_hero = self.hero_banner.current_item()
                if cur_hero is not None and cur_hero.poster_url in urls:
                    self.hero_banner.update()
        except RuntimeError:
            pass

    def _clear_pending_stream_updates(self) -> None:
        self._pending_stream_gen = -1
        self._pending_stream_items.clear()
        self._pending_stream_progress = None
        self._pending_search_batch = None
        tmr = getattr(self, "_stream_flush_timer", None)
        if _qt_valid(tmr):
            try:
                tmr.stop()
            except RuntimeError as exc:
                _log.debug("stop stream flush timer failed: %s", exc)

    def _flush_stream_updates(self) -> None:
        if self._shut:
            self._clear_pending_stream_updates()
            return
        try:
            if self._pending_stream_progress is not None or self._pending_stream_items:
                s_gen = self._pending_stream_gen
                batch = self._pending_stream_items
                prog = self._pending_stream_progress
                self._pending_stream_items = []
                self._pending_stream_progress = None
                if s_gen == self._req_gen:
                    if batch:
                        self.apply_streaming_wave(batch, final_wave=False)
                        self._streamed_count = len(self.grid_model.all_items())
                    if prog is not None and prog[0] == self._req_gen:
                        _g, done_n, total_n = prog
                        self.catalog_status_lbl.setText(
                            f"正在加载 · 已就绪 {self._streamed_count} 部（{done_n}/{total_n}）"
                        )

            sb = self._pending_search_batch
            self._pending_search_batch = None
            if sb is not None:
                b_gen, b_items, done_n, total_n = sb
                if b_gen == self._req_gen:
                    if b_items:
                        agg_batch = aggregate_cinema_search_results(
                            b_items,
                            source_latencies=self._known_source_latencies(),
                        )
                        self.apply_streaming_wave(agg_batch, final_wave=False, aggregate_search=True)
                    shown_cnt = len(self.grid_model.all_items()) or len(b_items)
                    self.catalog_status_lbl.setText(
                        f"正在搜索「{self._current_keyword}」· 已找到 {shown_cnt} 部（{done_n}/{total_n}）"
                    )
        except RuntimeError:
            pass

    def _on_theme_changed(self, *_args) -> None:
        if self._shut:
            return
        try:
            self._schedule_grid_repaint(full=True)
            self._search_action.setIcon(studio_theme.icon("search", "subtle", 15))
            self._clear_search_action.setIcon(studio_theme.icon("x", "subtle", 13))
            if hasattr(self, "more_discover_btn"):
                self.more_discover_btn.setIcon(studio_theme.icon("settings", "text", 15))
            if getattr(self, "_watch_built", False):
                self._polish_player_transport_buttons()
                self._apply_watch_theme_styles()
            self._refresh_search_chips()
            self._refresh_continue_bar(force_restyle=True)
        except RuntimeError:
            pass

    def _ensure_startup_store_warmed(self, *, refresh_continue: bool = True) -> None:
        if self._shut:
            return
        if not self._startup_store_warmed:
            self._startup_store_warmed = True
            try:
                warm_rating_cache(self._store)
            except Exception as exc:
                _log.debug("warm_rating_cache skipped: %s", exc)
        if not self._watchlist_keys_loaded:
            self._watchlist_keys_loaded = True
            try:
                self._watchlist_keys_cache = {e.item_key for e in self._store.list_watchlist()}
            except Exception as exc:
                _log.debug("list_watchlist startup load failed: %s", exc)
        if refresh_continue:
            self._refresh_continue_bar()

    def _load_discover(self) -> None:
        if self._shut or self._current_section != "cinema_discover":
            return
        self._ensure_startup_store_warmed(refresh_continue=True)
        self._loaded_once = True
        if not self._raw_discover_items and not self._current_keyword:
            if self._current_vertical == "curated":
                self._load_curated_vertical("curated")
            else:
                self._reload_catalog()

    def _on_deferred_initial_load(self) -> None:
        if self._shut or self._current_section != "cinema_discover":
            return
        self._ensure_startup_store_warmed(refresh_continue=True)
        if (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("OG_BT_LOOPBACK") == "1") and os.environ.get("OG_CINEMA_AUTO_LOAD") != "1":
            return
        self._load_discover()

    # ------------------------------------------------------------------ UI Builders
    def _build_discover_view(self) -> None:
        page = QWidget(self.sub_stack)
        self._page_discover = page
        outer_lay = QVBoxLayout(page)
        outer_lay.setContentsMargins(0, 0, 0, 0)
        outer_lay.setSpacing(0)

        # Single full-page scroll container: Hero Banner + Filters + Continue Watching + Poster Grid scroll together!
        self._discover_scroll = QScrollArea(page)
        self._discover_scroll.setWidgetResizable(True)
        self._discover_scroll.setFrameShape(QFrame.NoFrame)
        self._discover_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._discover_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._discover_scroll.verticalScrollBar().valueChanged.connect(self._on_discover_scroll)
        outer_lay.addWidget(self._discover_scroll, 1)

        content = QWidget(self._discover_scroll)
        self._discover_scroll.setWidget(content)
        self._discover_content = content

        lay = QVBoxLayout(content)
        lay.setContentsMargins(14, 6, 12, 18)
        lay.setSpacing(8)
        self._discover_content_lay = lay

        # Design #02 Signature: Panoramic Cinematic Hero Stage (scrolls smoothly out of view as you browse!)
        self.hero_banner = _CinemaHeroBanner(
            self._poster_cache,
            self._request_poster,
            lambda: self._watchlist_keys_cache,
            content,
        )
        self.hero_banner.play_requested.connect(lambda it: self.open_item(it, auto_play=True))
        self.hero_banner.watchlist_requested.connect(self._toggle_item_watchlist)
        self.hero_banner.search_4k_requested.connect(self._emit_search_4k_for_item)
        lay.addWidget(self.hero_banner)

        # Sleek Monochrome Section Header + Site Switcher + Quick Search / Direct-URL + ⚙ menu
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self._discover_heading_lbl = QLabel(dict(CINEMA_VERTICALS).get(self._current_vertical, "精选热榜"), content)
        self._discover_heading_lbl.setProperty("role", "section")
        self._discover_heading_lbl.setTextFormat(Qt.PlainText)
        hdr.addWidget(self._discover_heading_lbl)

        self.src_combo = QComboBox(content)
        self.src_combo.setMinimumWidth(196)
        self.src_combo.setFixedHeight(32)
        self.src_combo.setToolTip("选择片源站")
        self.src_combo.currentIndexChanged.connect(self._on_source_combo_changed)
        hdr.addWidget(self.src_combo)

        self.search_box = QFrame(content)
        self.search_box.setObjectName("cinemaSearchBox")
        self.search_box.setFixedHeight(34)
        search_lay = QHBoxLayout(self.search_box)
        search_lay.setContentsMargins(2, 2, 2, 2)
        search_lay.setSpacing(2)
        self.search_edit = QLineEdit(self.search_box)
        self.search_edit.setFixedHeight(30)
        self.search_edit.setMinimumWidth(160)
        self.search_edit.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0 4px 0 9px; }")
        self.search_edit.setAccessibleName("搜索影片或粘贴视频直链")
        self._search_action = self.search_edit.addAction(studio_theme.icon("search", "subtle", 15), QLineEdit.LeadingPosition)
        self._clear_search_action = self.search_edit.addAction(studio_theme.icon("x", "subtle", 13), QLineEdit.TrailingPosition)
        self._clear_search_action.setVisible(False)
        self._clear_search_action.triggered.connect(self._clear_search)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.search_edit.returnPressed.connect(self._on_search_submitted)
        self.direct_edit = self.search_edit  # unified alias
        search_lay.addWidget(self.search_edit, 1)

        self.search_btn = QPushButton("搜索", self.search_box)
        self.search_btn.setProperty("tier", "primary")
        self.search_btn.setFixedSize(68, 30)
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.setToolTip("搜索影片或播放直链（Enter）")
        self.search_btn.clicked.connect(self._on_search_submitted)
        search_lay.addWidget(self.search_btn)
        hdr.addWidget(self.search_box, 1)

        self.more_discover_btn = QPushButton("", content)
        self.more_discover_btn.setIcon(studio_theme.icon("settings", "text", 15))
        self.more_discover_btn.setIconSize(QSize(15, 15))
        self.more_discover_btn.setProperty("pill", True)
        self.more_discover_btn.setFixedSize(34, 34)
        self.more_discover_btn.setStyleSheet("QPushButton { padding: 0px; }")
        self.more_discover_btn.setCursor(Qt.PointingHandCursor)
        self.more_discover_btn.setToolTip("刷新片单、片源与测速、诊断清缓存")
        self.more_discover_btn.clicked.connect(self._open_discover_more_menu)
        hdr.addWidget(self.more_discover_btn)
        lay.addLayout(hdr)

        # Clean Row 2: Category pills + subtle Year/Sort filters
        cat_row = QHBoxLayout()
        cat_row.setSpacing(6)
        cat_bar = QWidget(content)
        self._cat_scroll = QScrollArea(content)
        self._cat_scroll.setWidget(cat_bar)
        self._cat_scroll.setWidgetResizable(True)
        self._cat_scroll.setFixedHeight(40)
        self._cat_scroll.setFrameShape(QFrame.NoFrame)
        self._cat_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._cat_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._cat_scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollBar:horizontal { height: 6px; margin: 0; }"
            "QScrollBar::handle:horizontal { min-width: 24px; border-radius: 3px; }"
            "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }"
        )
        self.cat_flow = QHBoxLayout(cat_bar)
        self.cat_flow.setContentsMargins(2, 4, 2, 4)
        self.cat_flow.setSpacing(6)
        self.cat_flow.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._category_group = QButtonGroup(self)
        self._category_group.setExclusive(True)
        cat_row.addWidget(self._cat_scroll, 1)

        self.year_combo = QComboBox(content)
        self.year_combo.setFixedSize(112, 32)
        for lbl, val in (("全部年份", "all"), ("2026", "2026"), ("2025", "2025"), ("2024", "2024"), ("更早", "older")):
            self.year_combo.addItem(lbl, val)
        self.year_combo.currentIndexChanged.connect(self._apply_discover_filters)
        cat_row.addWidget(self.year_combo)

        self.sort_combo = QComboBox(content)
        self.sort_combo.setFixedSize(112, 32)
        for lbl, val in (("默认推荐", "default"), ("多线优先", "routes"), ("高清优先", "quality")):
            self.sort_combo.addItem(lbl, val)
        self.sort_combo.currentIndexChanged.connect(self._apply_discover_filters)
        cat_row.addWidget(self.sort_combo)

        self.reset_filters_btn = QPushButton("重置筛选", content)
        self.reset_filters_btn.setObjectName("cinemaResetFiltersBtn")
        self.reset_filters_btn.setProperty("tier", "ghost")
        self.reset_filters_btn.setProperty("pill", True)
        self.reset_filters_btn.setFixedHeight(32)
        self.reset_filters_btn.setCursor(Qt.PointingHandCursor)
        self.reset_filters_btn.setToolTip("恢复默认筛选条件")
        self.reset_filters_btn.clicked.connect(self.reset_discover_filters)
        self.reset_filters_btn.hide()
        cat_row.addWidget(self.reset_filters_btn)
        lay.addLayout(cat_row)

        # Render the 8 expanded Cinema verticals immediately (精选热榜 / 电影 / 剧集 / 动漫·新番周历 / 纪录片·人文 / 综艺·演唱会 / 体育·赛事 / 短剧专区)
        self._render_vertical_tabs()

        # Contextual Mon-Sun Anime Calendar selector (shown when 动漫·新番周历 is active)
        self._anime_weekday_bar = QWidget(content)
        wd_lay = QHBoxLayout(self._anime_weekday_bar)
        wd_lay.setContentsMargins(0, 0, 0, 0)
        wd_lay.setSpacing(6)
        wd_title = QLabel("新番周历：", self._anime_weekday_bar)
        wd_title.setProperty("role", "muted")
        wd_lay.addWidget(wd_title)
        self._weekday_group = QButtonGroup(self)
        self._weekday_group.setExclusive(True)
        for wd_val, wd_lbl in ((0, "全部新番"),) + WEEKDAY_LABELS:
            wb = QPushButton(wd_lbl, self._anime_weekday_bar)
            wb.setProperty("pill", True)
            wb.setCheckable(True)
            wb.setChecked(wd_val == self._current_weekday)
            wb.setFixedHeight(26)
            wb.setMinimumWidth(48 if wd_val > 0 else 70)
            wb.setCursor(Qt.PointingHandCursor)
            wb.clicked.connect(lambda _c=False, d=wd_val: self.select_anime_weekday(d))
            self._weekday_group.addButton(wb)
            self._weekday_buttons[wd_val] = wb
            wd_lay.addWidget(wb)
        wd_lay.addStretch(1)
        self._anime_weekday_bar.hide()
        lay.addWidget(self._anime_weekday_bar)

        # Contextual Douban Curated sub-strip (shown when 精选热榜 is active)
        self._curated_sub_bar = QWidget(content)
        cs_lay = QHBoxLayout(self._curated_sub_bar)
        cs_lay.setContentsMargins(0, 0, 0, 0)
        cs_lay.setSpacing(6)
        cs_lbl = QLabel("豆瓣榜单：", self._curated_sub_bar)
        cs_lbl.setProperty("role", "muted")
        self._curated_sub_lbl = cs_lbl
        cs_lay.addWidget(cs_lbl)
        self._curated_sub_group = QButtonGroup(self)
        self._curated_sub_group.setExclusive(True)
        for sf_id, sf_lbl in (
            ("all", "综合热榜"),
            ("movie_hot", "豆瓣热门电影"),
            ("movie_top", "豆瓣高分经典"),
            ("tv_hot", "豆瓣热门剧集"),
        ):
            sb = QPushButton(sf_lbl, self._curated_sub_bar)
            sb.setProperty("pill", True)
            sb.setCheckable(True)
            sb.setChecked(sf_id == self._curated_sub_feed)
            sb.setFixedHeight(26)
            sb.setCursor(Qt.PointingHandCursor)
            sb.clicked.connect(lambda _c=False, sf=sf_id: self._select_curated_sub_feed(sf))
            self._curated_sub_group.addButton(sb)
            self._curated_sub_buttons[sf_id] = sb
            cs_lay.addWidget(sb)
        cs_lay.addStretch(1)
        self._curated_sub_bar.setVisible(self._is_curated_douban_active())
        lay.addWidget(self._curated_sub_bar)

        # Compact quick search history / popular picks strip
        self._search_chips_bar = SearchHistoryBar(
            content,
            label_text="最近搜索：",
            max_visible=6,
        )
        self.search_history_bar = self._search_chips_bar
        self._search_chips_bar.bind_callbacks(
            load_fn=lambda: self._store.list_recent_searches(limit=6),
            on_select=self.search_keyword,
            remove_fn=self.delete_search_history_item,
            clear_fn=self.clear_search_history,
        )
        lay.addWidget(self._search_chips_bar)

        # Visual Continue Watching strip (poster thumb + progress bar + 1-click resume)
        self._continue_bar = QFrame(content)
        self._continue_bar.setFrameShape(QFrame.NoFrame)
        self._continue_bar.setStyleSheet("QFrame { background: transparent; border: none; }")
        cbl = QHBoxLayout(self._continue_bar)
        cbl.setContentsMargins(0, 2, 0, 2)
        cbl.setSpacing(8)
        cw_lbl = QLabel("继续观看", self._continue_bar)
        cw_lbl.setProperty("role", "section")
        cbl.addWidget(cw_lbl)
        self._continue_cards_lay = QHBoxLayout()
        self._continue_cards_lay.setSpacing(8)
        cbl.addLayout(self._continue_cards_lay, 1)
        self.manage_history_btn = QPushButton("管理历史", self._continue_bar)
        self.manage_history_btn.setObjectName("cinemaManageHistoryBtn")
        self.manage_history_btn.setProperty("tier", "ghost")
        self.manage_history_btn.setProperty("pill", True)
        self.manage_history_btn.setFixedHeight(26)
        self.manage_history_btn.setCursor(Qt.PointingHandCursor)
        self.manage_history_btn.setToolTip("管理观看历史")
        self.manage_history_btn.clicked.connect(self.open_history_manager)
        cbl.addWidget(self.manage_history_btn, 0, Qt.AlignVCenter)
        self._continue_bar.hide()
        lay.addWidget(self._continue_bar)

        # Slim status line
        self.catalog_status_lbl = QLabel("正在加载片单…", content)
        self.catalog_status_lbl.setProperty("role", "muted")
        self.catalog_status_lbl.setTextFormat(Qt.PlainText)
        lay.addWidget(self.catalog_status_lbl)

        # Auto-height Grid vs Empty state stack (expands seamlessly inside full-page QScrollArea)
        self._grid_stack = QStackedWidget(content)
        self.grid_model = _CinemaGridModel(content)
        self.grid_view = _AutoHeightPosterListView(content)
        self.grid_view.setModel(self.grid_model)
        self.grid_view.setViewMode(QListView.IconMode)
        self.grid_view.setResizeMode(QListView.Adjust)
        self.grid_view.setMovement(QListView.Static)
        self.grid_view.setUniformItemSizes(True)
        self.grid_view.setGridSize(QSize(_CARD_W + 6, _CARD_H + 6))
        self.grid_view.setSpacing(4)
        self.grid_view.setMouseTracking(True)
        self.grid_view.setFrameShape(QFrame.NoFrame)
        self.grid_view.setStyleSheet("QListView { background: transparent; border: none; }")
        self.grid_delegate = _CinemaPosterDelegate(
            self._poster_cache,
            self._request_poster,
            lambda: self._watchlist_keys_cache,
            self.grid_view,
            rating_lookup_fn=self._lookup_item_rating,
            progress_lookup_fn=self._lookup_card_progress,
        )
        self.grid_view.setItemDelegate(self.grid_delegate)
        self.grid_view.clicked.connect(self._on_grid_clicked)
        self.grid_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid_view.customContextMenuRequested.connect(self._on_grid_context_menu)
        self.grid_view.height_changed.connect(self._on_grid_height_changed)
        self.grid_view.verticalScrollBar().valueChanged.connect(self._on_grid_view_scroll)
        self.grid_model.modelReset.connect(self._sync_discover_grid_height)
        self.grid_model.rowsInserted.connect(self._sync_discover_grid_height)
        self._grid_stack.addWidget(self.grid_view)

        self._empty_card = QFrame(content)
        self._empty_card.setObjectName("studioEmptyState")
        self._empty_card.setFixedHeight(320)
        el = QVBoxLayout(self._empty_card)
        el.setAlignment(Qt.AlignCenter)
        el.setSpacing(8)
        self._empty_lbl = QLabel("正在加载片单…", self._empty_card)
        self._empty_lbl.setProperty("role", "muted")
        self._empty_lbl.setAlignment(Qt.AlignCenter)
        self._empty_lbl.setWordWrap(True)
        self._empty_lbl.setTextFormat(Qt.PlainText)
        el.addWidget(self._empty_lbl)
        self._grid_stack.addWidget(self._empty_card)

        lay.addWidget(self._grid_stack)

        # Subtle infinite-scroll status footer (auto-loads next page when scrolling near bottom!)
        self._infinite_foot_lbl = QLabel("向下滚动自动加载更多影片", content)
        self._infinite_foot_lbl.setProperty("role", "subtle")
        self._infinite_foot_lbl.setAlignment(Qt.AlignCenter)
        self._infinite_foot_lbl.setFixedHeight(34)
        lay.addWidget(self._infinite_foot_lbl)
        lay.addStretch(1)

        self._page_discover = page
        self.sub_stack.addWidget(page)

    def _build_watch_view(self) -> None:
        player_win_cls = globals().get("CinemaPlayerWindow")
        if player_win_cls is None:
            from .cinema_player_window import CinemaPlayerWindow as player_win_cls
        if globals().get("CinemaPlayerWidget") is None:
            from .cinema_player import CinemaPlayerWidget as _player_widget_cls
            _ = _player_widget_cls
        parent_win = self.window() if self.parentWidget() is not None else None
        self._player_win = player_win_cls(
            self._host,
            parent_window=parent_win,
            base_dir=self._base_dir,
        )
        self._player_win.closed_by_user.connect(self._on_player_window_closed)
        self._player_win.back_requested.connect(self._on_player_back_requested)
        self._player_win.drawer_toggle_requested.connect(self._toggle_fullscreen_drawer)
        self._player_win.drawer_close_requested.connect(lambda: self._set_drawer_open(False))
        self._player_win.set_media_key_handler(self._handle_cinema_media_key)

        # Direct attribute aliases for 100% compatibility with existing callers & tests.
        self._watch_lay = self._player_win._watch_lay
        self._watch_hdr = self._player_win._watch_hdr
        self.watch_title_lbl = self._player_win.watch_title_lbl
        self.drawer_toggle_btn = self._player_win.drawer_toggle_btn
        self.search_4k_btn = self._player_win.search_4k_btn
        self.watchlist_btn = self._player_win.watchlist_btn
        self.route_pill_btn = QPushButton("换源", self._watch_hdr)
        self.route_pill_btn.setObjectName("cinemaRoutePillBtn")
        self.route_pill_btn.setProperty("pill", True)
        self.route_pill_btn.setFixedHeight(28)
        self.route_pill_btn.setFocusPolicy(Qt.NoFocus)
        self.route_pill_btn.setCursor(Qt.PointingHandCursor)
        self.route_pill_btn.setToolTip("点击切换备用线路，右键选全部线路")
        self.route_pill_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.route_pill_btn.customContextMenuRequested.connect(self._open_route_pill_menu)
        self.route_pill_btn.clicked.connect(lambda _c=False: self.switch_to_next_healthy_route(search_more=True))
        hdr_lay = self._watch_hdr.layout()
        if hdr_lay is not None:
            ins_idx = hdr_lay.indexOf(self.drawer_toggle_btn)
            if ins_idx >= 0 and hasattr(hdr_lay, "insertWidget"):
                hdr_lay.insertWidget(ins_idx, self.route_pill_btn)
            else:
                hdr_lay.addWidget(self.route_pill_btn)
        self._player_win.route_pill_btn = self.route_pill_btn  # type: ignore[attr-defined]
        self.search_4k_btn.clicked.connect(self._emit_search_4k_current)
        self.watchlist_btn.clicked.connect(self._toggle_current_watchlist)

        self.player = self._player_win.player
        self.player.set_hidden_actions({"widescreen"})
        _orig_play_episode = self.player.play_episode

        def _play_episode_keep_cinema_actions(*args, **kwargs):
            ok = _orig_play_episode(*args, **kwargs)
            if not getattr(self, "_shut", False) and self._is_watch_active():
                owner_fn = getattr(media_focus_mod, "active_media_owner", None)
                if callable(owner_fn) and owner_fn() == "cinema":
                    self._register_cinema_media_actions()
            return ok

        self.player.play_episode = _play_episode_keep_cinema_actions  # type: ignore[method-assign]
        self.player.set_prefs_dir(self._base_dir)
        self.player.progress_snapshot.connect(self._on_progress_snapshot)
        self.player.episode_finished.connect(self._play_next_episode)
        self.player.prewarm_next_requested.connect(self._on_prewarm_next_requested)
        self.player.prev_episode_requested.connect(self._play_prev_episode)
        self.player.next_episode_requested.connect(self._play_next_episode)
        self.player.playback_failed.connect(self._on_player_failover)
        self.player.fullscreen_toggled.connect(self._on_player_fullscreen_toggled)
        self.player.fullscreen_drawer_requested.connect(self._toggle_fullscreen_drawer)
        self.player.widescreen_toggled.connect(self._set_widescreen_mode)
        self.player.prefs_changed.connect(self._on_player_prefs_changed)
        self.player.auto_next_changed.connect(self._sync_auto_next_pill)
        self.player.download_episode_requested.connect(self._on_download_episode)
        self.player.retry_other_source_requested.connect(self.retry_current_episode)
        self.player.search_alt_keyword_requested.connect(self._search_alt_keyword_current)
        self.player.search_4k_requested.connect(self._emit_search_4k_current)
        self.player.back_to_discover_requested.connect(self._on_player_back_requested)
        self.player.pip_requested.connect(self.pip_requested.emit)
        self.player.status_message.connect(self._flash_toast)
        self.player.playback_started.connect(self._on_cinema_playback_started)
        self.player.playback_generation_changed.connect(self._on_cinema_playback_generation)
        if hasattr(self.player, "top_back_btn"):
            self.player.top_back_btn.setVisible(False)
        self._polish_player_transport_buttons()

        side = self._player_win._watch_side
        self._watch_side = side
        self._fs_drawer = self._player_win._fs_drawer
        sl = side.body_layout()

        self.meta_lbl = QLabel("请从「影视发现」选择一部影片", side)
        self.meta_lbl.setWordWrap(True)
        self.meta_lbl.setTextFormat(Qt.PlainText)
        self.meta_lbl.setProperty("role", "muted")
        sl.addWidget(self.meta_lbl)

        route_row = QHBoxLayout()
        route_row.setSpacing(6)
        route_row.addWidget(QLabel("清晰线路", side))
        self.route_combo = QComboBox(side)
        self.route_combo.currentIndexChanged.connect(self._on_route_changed)
        route_row.addWidget(self.route_combo, 1)
        sl.addLayout(route_row)

        action_row = QHBoxLayout()
        action_row.setSpacing(6)
        self.cross_match_btn = QPushButton("换源", side)
        self.cross_match_btn.setProperty("pill", True)
        self.cross_match_btn.setFixedHeight(28)
        self.cross_match_btn.setCursor(Qt.PointingHandCursor)
        self.cross_match_btn.setToolTip("切换到下一条可用线路并搜索备用")
        self.cross_match_btn.clicked.connect(lambda _c=False: self.switch_to_next_healthy_route(search_more=True))
        action_row.addWidget(self.cross_match_btn, 1)

        self.local_cache_btn = QPushButton("缓存本集", side)
        self.local_cache_btn.setProperty("pill", True)
        self.local_cache_btn.setFixedHeight(28)
        self.local_cache_btn.setCursor(Qt.PointingHandCursor)
        self.local_cache_btn.setToolTip("缓存本集 MP4（右键可重缓）")
        self.local_cache_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.local_cache_btn.customContextMenuRequested.connect(self._open_local_cache_menu)
        self.local_cache_btn.clicked.connect(self._cache_current_episode_local)
        action_row.addWidget(self.local_cache_btn, 1)

        self.cancel_cache_btn = QPushButton("取消缓存", side)
        self.cancel_cache_btn.setProperty("pill", True)
        self.cancel_cache_btn.setFixedHeight(28)
        self.cancel_cache_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_cache_btn.setToolTip("取消当前本地缓存并保留原有缓存文件")
        self.cancel_cache_btn.clicked.connect(self.cancel_active_episode_cache)
        self.cancel_cache_btn.setEnabled(False)
        self.cancel_cache_btn.hide()
        action_row.addWidget(self.cancel_cache_btn, 0)

        self.batch_cache_btn = QPushButton("批量缓存", side)
        self.batch_cache_btn.setProperty("pill", True)
        self.batch_cache_btn.setFixedHeight(28)
        self.batch_cache_btn.setCursor(Qt.PointingHandCursor)
        self.batch_cache_btn.setToolTip("将本集及后续加入下载")
        self.batch_cache_btn.clicked.connect(self._batch_download_episodes)
        action_row.addWidget(self.batch_cache_btn, 1)
        sl.addLayout(action_row)

        self.send_pan_btn = QPushButton("网盘原盘下载", side)
        self.send_pan_btn.setProperty("pill", True)
        self.send_pan_btn.setFixedHeight(28)
        self.send_pan_btn.setCursor(Qt.PointingHandCursor)
        self.send_pan_btn.clicked.connect(self._send_download_links)
        self.send_pan_btn.hide()
        sl.addWidget(self.send_pan_btn)

        # Keyless open subtitle auto-match + +-500ms timeline sync strip
        sub_ctrl_row = QHBoxLayout()
        sub_ctrl_row.setSpacing(6)
        self.auto_sub_btn = QPushButton("匹配字幕", side)
        self.auto_sub_btn.setProperty("pill", True)
        self.auto_sub_btn.setFixedHeight(26)
        self.auto_sub_btn.setCursor(Qt.PointingHandCursor)
        self.auto_sub_btn.setToolTip("检索并挂载公开字幕")
        self.auto_sub_btn.clicked.connect(lambda _c=False: self.auto_mount_subtitles_for_current(allow_in_tests=True))
        sub_ctrl_row.addWidget(self.auto_sub_btn, 1)

        self.sub_minus_btn = QPushButton("-0.5s", side)
        self.sub_minus_btn.setProperty("pill", True)
        self.sub_minus_btn.setFixedHeight(26)
        self.sub_minus_btn.setCursor(Qt.PointingHandCursor)
        self.sub_minus_btn.setToolTip("字幕提前 0.5 秒")
        self.sub_minus_btn.clicked.connect(lambda _c=False: self.nudge_subtitle_offset(-500))
        sub_ctrl_row.addWidget(self.sub_minus_btn)

        self.sub_offset_lbl = QLabel("0.0s", side)
        self.sub_offset_lbl.setProperty("role", "muted")
        self.sub_offset_lbl.setAlignment(Qt.AlignCenter)
        self.sub_offset_lbl.setMinimumWidth(42)
        sub_ctrl_row.addWidget(self.sub_offset_lbl)

        self.sub_plus_btn = QPushButton("+0.5s", side)
        self.sub_plus_btn.setProperty("pill", True)
        self.sub_plus_btn.setFixedHeight(26)
        self.sub_plus_btn.setCursor(Qt.PointingHandCursor)
        self.sub_plus_btn.setToolTip("字幕延后 0.5 秒")
        self.sub_plus_btn.clicked.connect(lambda _c=False: self.nudge_subtitle_offset(500))
        sub_ctrl_row.addWidget(self.sub_plus_btn)
        sl.addLayout(sub_ctrl_row)

        # Episode header + auto-next toggle pill + reverse order + quick filter
        ep_hdr = QHBoxLayout()
        ep_hdr.setSpacing(6)
        self.ep_hint_lbl = QLabel("选集列表", side)
        self.ep_hint_lbl.setProperty("role", "section")
        ep_hdr.addWidget(self.ep_hint_lbl, 1)

        self.auto_next_btn = QPushButton("自动连播", side)
        self.auto_next_btn.setObjectName("cinemaAutoNextBtn")
        self.auto_next_btn.setProperty("pill", True)
        self.auto_next_btn.setCheckable(True)
        self.auto_next_btn.setChecked(bool(getattr(self.player, "_auto_next", True)))
        self.auto_next_btn.setFixedHeight(28)
        self.auto_next_btn.setCursor(Qt.PointingHandCursor)
        self.auto_next_btn.setToolTip("片尾自动连播下一集")
        self.auto_next_btn.toggled.connect(self._on_auto_next_pill_toggled)
        ep_hdr.addWidget(self.auto_next_btn)

        self.ep_sort_btn = QPushButton("正序", side)
        self.ep_sort_btn.setObjectName("cinemaEpSortBtn")
        self.ep_sort_btn.setProperty("tier", "ghost")
        self.ep_sort_btn.setFixedHeight(28)
        self.ep_sort_btn.setCursor(Qt.PointingHandCursor)
        self.ep_sort_btn.setToolTip("切换选集正序 / 倒序排列")
        self.ep_sort_btn.clicked.connect(self._toggle_ep_order)
        ep_hdr.addWidget(self.ep_sort_btn)
        sl.addLayout(ep_hdr)

        self.ep_filter_edit = QLineEdit(side)
        self.ep_filter_edit.setAccessibleName("筛选集数")
        self.ep_filter_edit.addAction(studio_theme.icon("search", "subtle", 15), QLineEdit.LeadingPosition)
        self.ep_filter_edit.setFixedHeight(28)
        self.ep_filter_edit.textChanged.connect(self._on_ep_filter_changed)
        self.ep_filter_edit.returnPressed.connect(self._flush_ep_filter_now)
        self.ep_filter_edit.hide()
        sl.addWidget(self.ep_filter_edit)

        self._ep_chunk_bar = QWidget(side)
        self._ep_chunk_flow = FlowLayout(self._ep_chunk_bar, margin=0, spacing=4)
        self._ep_chunk_bar.hide()
        sl.addWidget(self._ep_chunk_bar)

        self._ep_scroll = QScrollArea(side)
        self._ep_scroll.setObjectName("cinemaEpScroll")
        self._ep_scroll.setWidgetResizable(True)
        self._ep_scroll.setFrameShape(QFrame.NoFrame)
        self._ep_scroll.setStyleSheet(
            "QScrollArea#cinemaEpScroll { background: transparent; border: none; }"
            "QWidget#cinemaEpViewport { background: transparent; }"
            "QWidget#cinemaEpHolder { background: transparent; }"
        )
        self._ep_scroll.viewport().setObjectName("cinemaEpViewport")
        self._ep_holder = QWidget(self._ep_scroll)
        self._ep_holder.setObjectName("cinemaEpHolder")
        self._ep_flow = FlowLayout(self._ep_holder, margin=2, spacing=6)
        self._ep_scroll.setWidget(self._ep_holder)
        sl.addWidget(self._ep_scroll, 2)

        summary_lbl = QLabel("简介", side)
        summary_lbl.setProperty("role", "muted")
        sl.addWidget(summary_lbl)
        self.summary_box = QPlainTextEdit(side)
        self.summary_box.setReadOnly(True)
        self.summary_box.setFrameShape(QFrame.NoFrame)
        self.summary_box.setMaximumHeight(110)
        sl.addWidget(self.summary_box)
        self._apply_watch_theme_styles()
        self._watch_side.hide()

        # Lightweight placeholder mounted under "cinema_watch" in sub_stack while actual playback runs in _player_win.
        placeholder = QWidget(self.sub_stack)
        placeholder.setObjectName("cinemaWatchPlaceholder")
        ph_outer = QVBoxLayout(placeholder)
        ph_outer.setContentsMargins(24, 24, 24, 24)
        ph_outer.setAlignment(Qt.AlignCenter)

        ph_card = StudioCard(placeholder, padding=(28, 24, 28, 24), spacing=12)
        ph_card.setMaximumWidth(520)
        ph_lay = ph_card.body_layout()
        ph_lay.setAlignment(Qt.AlignCenter)

        ph_eyebrow = QLabel("独立播放窗口", ph_card)
        ph_eyebrow.setProperty("role", "subtle")
        ph_eyebrow.setAlignment(Qt.AlignCenter)
        ph_eyebrow.setTextFormat(Qt.PlainText)
        ph_lay.addWidget(ph_eyebrow)

        self._watch_placeholder_title_lbl = QLabel("未选择影片", ph_card)
        self._watch_placeholder_title_lbl.setProperty("role", "title")
        self._watch_placeholder_title_lbl.setAlignment(Qt.AlignCenter)
        self._watch_placeholder_title_lbl.setWordWrap(True)
        self._watch_placeholder_title_lbl.setTextFormat(Qt.PlainText)
        ph_lay.addWidget(self._watch_placeholder_title_lbl)

        self._watch_placeholder_sub_lbl = QLabel("影片将在独立宽屏播放窗口中放映，可继续浏览片库", ph_card)
        self._watch_placeholder_sub_lbl.setProperty("role", "muted")
        self._watch_placeholder_sub_lbl.setAlignment(Qt.AlignCenter)
        self._watch_placeholder_sub_lbl.setWordWrap(True)
        self._watch_placeholder_sub_lbl.setTextFormat(Qt.PlainText)
        ph_lay.addWidget(self._watch_placeholder_sub_lbl)

        ph_btns = QHBoxLayout()
        ph_btns.setAlignment(Qt.AlignCenter)
        ph_btns.setSpacing(10)
        self.pop_player_btn = QPushButton("弹出播放窗口", ph_card)
        self.pop_player_btn.setProperty("tier", "primary")
        self.pop_player_btn.setProperty("pill", True)
        self.pop_player_btn.setFixedHeight(32)
        self.pop_player_btn.setCursor(Qt.PointingHandCursor)
        self.pop_player_btn.setToolTip("显示独立播放窗口")
        self.pop_player_btn.clicked.connect(lambda _c=False: self.show_player_window())
        ph_btns.addWidget(self.pop_player_btn)

        self.placeholder_back_btn = QPushButton("返回海报墙", ph_card)
        self.placeholder_back_btn.setProperty("tier", "ghost")
        self.placeholder_back_btn.setFixedHeight(32)
        self.placeholder_back_btn.setCursor(Qt.PointingHandCursor)
        self.placeholder_back_btn.setToolTip("返回片库海报墙")
        self.placeholder_back_btn.clicked.connect(lambda _c=False: self.set_section("cinema_discover"))
        ph_btns.addWidget(self.placeholder_back_btn)
        ph_lay.addLayout(ph_btns)

        ph_outer.addWidget(ph_card)
        self._page_watch_placeholder = placeholder
        self._page_watch = placeholder
        self._replace_stack_placeholder("_watch_placeholder_slot", placeholder)
        self._sync_watch_placeholder()

    def _build_watchlist_view(self) -> None:
        page = QWidget(self.sub_stack)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(14, 6, 12, 12)
        lay.setSpacing(7)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        t_lbl = QLabel("追剧与历史", page)
        t_lbl.setProperty("role", "title")
        hdr.addWidget(t_lbl, 1)

        self.wl_filter_edit = QLineEdit(page)
        self.wl_filter_edit.setAccessibleName("筛选追剧与历史")
        self.wl_filter_edit.addAction(studio_theme.icon("search", "subtle", 15), QLineEdit.LeadingPosition)
        self.wl_filter_edit.setFixedWidth(200)
        self.wl_filter_edit.textChanged.connect(lambda _t: self._refresh_watchlist_views())
        hdr.addWidget(self.wl_filter_edit)

        self.check_upd_btn = QPushButton("检查追剧更新", page)
        self.check_upd_btn.setProperty("tier", "primary")
        self.check_upd_btn.setCursor(Qt.PointingHandCursor)
        self.check_upd_btn.clicked.connect(self._check_watchlist_updates)
        hdr.addWidget(self.check_upd_btn)

        self.clear_hist_btn = QPushButton("清空历史", page)
        self.clear_hist_btn.setProperty("tier", "ghost")
        self.clear_hist_btn.setCursor(Qt.PointingHandCursor)
        self.clear_hist_btn.clicked.connect(self._clear_all_history)
        hdr.addWidget(self.clear_hist_btn)
        lay.addLayout(hdr)

        tabs = QTabWidget(page)
        self._watchlist_tabs = tabs
        wl_scroll = QScrollArea(tabs)
        wl_scroll.setWidgetResizable(True)
        wl_scroll.setFrameShape(QFrame.NoFrame)
        self._wl_wrap = QWidget(wl_scroll)
        self._wl_lay = QVBoxLayout(self._wl_wrap)
        self._wl_lay.setContentsMargins(12, 8, 12, 8)
        self._wl_lay.setSpacing(8)
        wl_scroll.setWidget(self._wl_wrap)
        tabs.addTab(wl_scroll, "我的追剧单")

        hist_scroll = QScrollArea(tabs)
        hist_scroll.setWidgetResizable(True)
        hist_scroll.setFrameShape(QFrame.NoFrame)
        self._hist_wrap = QWidget(hist_scroll)
        self._hist_lay = QVBoxLayout(self._hist_wrap)
        self._hist_lay.setContentsMargins(12, 8, 12, 8)
        self._hist_lay.setSpacing(8)
        hist_scroll.setWidget(self._hist_wrap)
        tabs.addTab(hist_scroll, "观看历史（断点续播）")

        lay.addWidget(tabs, 1)
        self._page_watchlist = page
        self._replace_stack_placeholder("_watchlist_placeholder_slot", page)

    def _build_sources_view(self) -> None:
        panel_cls = _resolve_lazy_export("CinemaSourcesPanel")
        self.sources_panel = panel_cls(self._host, self.sub_stack)
        src_lay = self.sources_panel.layout()
        if src_lay is not None:
            src_lay.setContentsMargins(14, 6, 12, 12)
        self._page_sources = self.sources_panel
        self.sources_panel.sources_changed.connect(self._on_sources_updated)
        self.sources_panel.toast_requested.connect(self._flash_toast)
        self._replace_stack_placeholder("_sources_placeholder_slot", self.sources_panel)

    # ------------------------------------------------------------------ Navigation & Layout Modes
    def _is_pip_active(self) -> bool:
        if getattr(self, "_pip_keep_alive", False):
            return True
        if not _qt_valid(self):
            return False
        try:
            win = self.window()
        except RuntimeError:
            return False
        if win is not None and win is not self and _qt_valid(win):
            fn = getattr(win, "_is_pip_keeping", None)
            if callable(fn):
                try:
                    return bool(fn("cinema"))
                except (RuntimeError, AttributeError, TypeError) as exc:
                    _log.debug("_is_pip_keeping probe failed: %s", exc)
                    return False
        return False

    def _is_player_window_active(self) -> bool:
        if not getattr(self, "_watch_built", False) or getattr(self, "_shut", False):
            return False
        win = self.__dict__.get("_player_win")
        if win is None:
            return False
        try:
            return bool(win.isVisible()) and not bool(getattr(win, "_closing", False))
        except RuntimeError:
            return False

    def _is_watch_active(self) -> bool:
        return (
            self._current_section == "cinema_watch"
            or self._is_player_window_active()
            or self._is_pip_active()
        )

    def show_player_window(self, *, activate: bool | None = None) -> None:
        if getattr(self, "_shut", False):
            return
        self._ensure_watch_view()
        win = self.__dict__.get("_player_win")
        if win is None:
            return
        want_activate = (not bool(os.environ.get("PYTEST_CURRENT_TEST"))) if activate is None else bool(activate)
        win.present(activate=want_activate)

    def has_active_playback_or_item(self) -> bool:
        """Return True if Cinema currently has an active player window/session or loaded item."""
        if getattr(self, "_shut", False):
            return False
        if self._cur_item is not None:
            return True
        if self._is_player_window_active() or self._is_pip_active():
            return True
        if not getattr(self, "_watch_built", False):
            return False
        player = self.__dict__.get("player")
        if player is not None:
            try:
                if bool(player.is_playing()):
                    return True
            except RuntimeError:
                return False
        return False

    def activate_or_resume_playback(self) -> bool:
        """Raise standalone player window if active/loaded, else resume latest meaningful watch history."""
        if getattr(self, "_shut", False):
            return False
        if self.has_active_playback_or_item():
            self._sync_watch_placeholder()
            self.show_player_window(activate=not bool(os.environ.get("PYTEST_CURRENT_TEST")))
            return True
        all_hist = self._store.list_history(limit=80)
        self._rebuild_history_cache(all_hist)
        latest = self._latest_meaningful_history_entry(all_hist)
        if latest is None:
            return False
        self._resume_history_entry(latest)
        return True

    def open_history_manager(self) -> None:
        """Jump straight to the Watch History management tab."""
        self.set_section("cinema_watchlist")
        tabs = getattr(self, "_watchlist_tabs", None)
        if tabs is not None and tabs.count() > 1:
            tabs.setCurrentIndex(1)

    def _sync_watch_placeholder(self) -> None:
        if not getattr(self, "_watch_built", False) or "_watch_placeholder_title_lbl" not in self.__dict__:
            return
        item = self._cur_item
        if item is not None:
            self._watch_placeholder_title_lbl.setText(item.title)
            self._watch_placeholder_sub_lbl.setText(
                "正在独立宽屏播放窗口中放映，点击下方按钮可重新置前"
                if self._is_player_window_active()
                else "点击下方按钮打开独立宽屏播放窗口"
            )
            self.pop_player_btn.setEnabled(True)
        else:
            self._watch_placeholder_title_lbl.setText("未选择影片")
            self._watch_placeholder_sub_lbl.setText("影片将在独立宽屏播放窗口中放映，可继续浏览片库")
            self.pop_player_btn.setEnabled(False)

    def _on_player_back_requested(self) -> None:
        if getattr(self, "_shut", False):
            return
        prev_key = self._cur_item.key if self._cur_item is not None else ""
        if not self._is_pip_active():
            self.stop_and_cancel_playback()
        win = self.__dict__.get("_player_win") if getattr(self, "_watch_built", False) else None
        if win is not None and _qt_valid(win):
            win.hide_for_navigation()
        self.set_section("cinema_discover")
        self._refresh_continue_bar()
        try:
            self._refresh_watchlist_views(refresh_continue_bar=False)
        except TypeError:
            self._refresh_watchlist_views()
        self._sync_watch_placeholder()
        if prev_key:
            self._schedule_grid_repaint(item_key=prev_key)
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                main_win = self.window()
                if main_win is not None and main_win is not self and _qt_valid(main_win) and main_win.isVisible():
                    main_win.raise_()
                    main_win.activateWindow()
            except RuntimeError:
                pass

    def _on_player_window_closed(self) -> None:
        if getattr(self, "_shut", False):
            return
        prev_key = self._cur_item.key if self._cur_item is not None else ""
        if not self._is_pip_active():
            self.stop_and_cancel_playback()
        self._refresh_continue_bar()
        try:
            self._refresh_watchlist_views(refresh_continue_bar=False)
        except TypeError:
            self._refresh_watchlist_views()
        self._sync_watch_placeholder()
        if prev_key:
            self._schedule_grid_repaint(item_key=prev_key)

    def _can_auto_play_watch(self, gen: int, orig_key: str | None = None) -> bool:
        if getattr(self, "_shut", False) or gen != self._play_gen:
            return False
        if orig_key is not None and (self._cur_item is None or self._cur_item.key != orig_key):
            return False
        return self._is_watch_active()

    def _cancel_auto_sub_worker(self) -> None:
        sub_wk = getattr(self, "_auto_sub_worker", None)
        self._auto_sub_worker = None
        if sub_wk is not None:
            if sub_wk in self._active_workers:
                self._active_workers.remove(sub_wk)
            if _qt_valid(sub_wk):
                try:
                    sub_wk.cancel()
                except (RuntimeError, AttributeError) as exc:
                    _log.debug("cancel subtitle worker failed: %s", exc)
                try:
                    disconnect_all(sub_wk.done)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _log.debug("disconnect subtitle worker failed: %s", exc)
            release(sub_wk)

    def _cancel_playback_workers(self) -> None:
        self._cancel_auto_sub_worker()
        workers = list(getattr(self, "_playback_workers", ()))
        if hasattr(self, "_playback_workers"):
            self._playback_workers.clear()
        for w in workers:
            if w in self._active_workers:
                self._active_workers.remove(w)
            if _qt_valid(w):
                try:
                    w.cancel()
                except (RuntimeError, AttributeError) as exc:
                    _log.debug("cancel playback worker failed: %s", exc)
                try:
                    disconnect_all(w.done)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _log.debug("disconnect playback worker failed: %s", exc)
            release(w)

    def _disarm_player_timers(self) -> None:
        if not getattr(self, "_watch_built", False):
            return
        player = self.__dict__.get("player")
        if not _qt_valid(player):
            return
        for tname in ("_load_watchdog", "_stall_timer", "_save_timer", "_fs_hide_timer", "_boost_hold_timer"):
            tmr = getattr(player, tname, None)
            if _qt_valid(tmr):
                try:
                    tmr.stop()
                except RuntimeError as exc:
                    _log.debug("stop player timer %s failed: %s", tname, exc)

    def stop_and_cancel_playback(self) -> None:
        """Cancel pending playback resolution/failover work, stop the player, and release media focus."""
        self._play_gen += 1
        self._active_resume_entry = None
        self._cancel_playback_workers()
        self._disarm_player_timers()
        player = self.__dict__.get("player") if getattr(self, "_watch_built", False) else None
        if player is not None and not getattr(self, "_shut", False):
            try:
                if self._fullscreen or getattr(player, "is_fullscreen", False):
                    self.exit_fullscreen()
                stop_fn = getattr(player, "stop_playback", None)
                if callable(stop_fn):
                    stop_fn()
                elif player.is_playing():
                    player.toggle_play()
                rel_fn = getattr(player, "release_idle_memory", None)
                if callable(rel_fn):
                    rel_fn()
            except RuntimeError:
                pass
        release_media_focus("cinema")

    def set_section(self, section: str) -> None:
        sources_was_built = bool(getattr(self, "_sources_built", False))
        if section == "cinema_discover":
            target: QWidget | None = self._page_discover
        elif section == "cinema_watch":
            target = self._ensure_watch_view()
        elif section == "cinema_watchlist":
            target = self._ensure_watchlist_view()
        elif section == "cinema_sources":
            target = self._ensure_sources_view()
        else:
            target = None
        if target is None:
            return
        prev_section = self._current_section
        self._current_section = section
        in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        if section != "cinema_watch":
            should_stop = (
                (prev_section == "cinema_watch" or bool(self._playback_workers))
                and not self._is_pip_active()
                and (in_pytest or not self._is_player_window_active())
            )
            if should_stop:
                self.stop_and_cancel_playback()
                if in_pytest and getattr(self, "_watch_built", False) and self.__dict__.get("_player_win") is not None:
                    self._player_win.hide_for_navigation()
            elif in_pytest or not self._is_player_window_active():
                self.exit_fullscreen()
        self.sub_stack.setCurrentWidget(target)
        self.section_changed.emit(section)
        if section == "cinema_watch":
            self._sync_watch_placeholder()
            if (not in_pytest and self._cur_item is not None) or self.isVisible():
                self.show_player_window(activate=not in_pytest)
        elif section == "cinema_discover":
            if self._startup_store_warmed:
                self._refresh_continue_bar()
            if not self._loaded_once and not self._init_load_timer.isActive():
                self._init_load_timer.start()
        elif section == "cinema_watchlist":
            self._refresh_watchlist_views()
        elif section == "cinema_sources":
            if sources_was_built:
                self.sources_panel.reload()

    def search_keyword(self, keyword: str) -> None:
        kw = str(keyword or "").strip()
        self.set_section("cinema_discover")
        self.search_edit.setText(kw)
        if kw:
            self._on_search_submitted()

    def _pause_on_media_focus_preempted(self) -> None:
        """Pause cinema playback on external media-focus preemption without exiting fullscreen."""
        if getattr(self, "_shut", False) or not getattr(self, "_watch_built", False):
            return
        player = self.__dict__.get("player")
        if player is None:
            return
        self._play_gen += 1
        self._cancel_playback_workers()
        self._disarm_player_timers()
        try:
            pause_fn = getattr(player, "pause_if_playing", None)
            if callable(pause_fn):
                pause_fn()
            elif player.is_playing():
                player.toggle_play()
            rel_fn = getattr(player, "release_idle_memory", None)
            if callable(rel_fn):
                rel_fn()
        except RuntimeError:
            pass

    def pause_if_playing(self, *, force: bool = False) -> None:
        if getattr(self, "_shut", False) or not getattr(self, "_watch_built", False):
            return
        player = self.__dict__.get("player")
        if player is None:
            return
        is_fs = bool(getattr(self, "_fullscreen", False) or getattr(player, "is_fullscreen", False))
        if is_fs and not force:
            return
        self._play_gen += 1
        self._cancel_playback_workers()
        self._disarm_player_timers()
        try:
            if is_fs:
                player.exit_fullscreen()
            pause_fn = getattr(player, "pause_if_playing", None)
            if callable(pause_fn):
                pause_fn()
            elif player.is_playing():
                player.toggle_play()
            player.release_idle_memory()
        except RuntimeError:
            pass

    def _cinema_media_actions(self) -> dict[str, object]:
        return {
            "toggle_play": self._media_toggle_play,
            "play": self._media_play,
            "pause": self._media_pause,
            "next": self._play_next_episode,
            "previous": self._play_prev_episode,
            "toggle_mute": self._media_toggle_mute,
            "stop": self._media_stop_and_back,
        }

    def _register_cinema_media_actions(self) -> None:
        if getattr(self, "_shut", False):
            return
        reg_fn = getattr(media_focus_mod, "register_media_actions", None)
        if callable(reg_fn):
            reg_fn("cinema", self._cinema_media_actions())

    def _media_toggle_play(self) -> None:
        if getattr(self, "_shut", False) or not getattr(self, "_watch_built", False) or self.__dict__.get("player") is None:
            return
        self.player.toggle_play()

    def _media_play(self) -> None:
        if getattr(self, "_shut", False) or not getattr(self, "_watch_built", False) or self.__dict__.get("player") is None:
            return
        if not self.player.is_playing():
            self.player.toggle_play()

    def _media_pause(self) -> None:
        if getattr(self, "_shut", False) or not getattr(self, "_watch_built", False) or self.__dict__.get("player") is None:
            return
        pause_fn = getattr(self.player, "pause_if_playing", None)
        if callable(pause_fn):
            pause_fn()
        elif self.player.is_playing():
            self.player.toggle_play()

    def _media_toggle_mute(self) -> None:
        if getattr(self, "_shut", False) or not getattr(self, "_watch_built", False) or self.__dict__.get("player") is None:
            return
        toggle_fn = getattr(self.player, "toggle_mute", None)
        if callable(toggle_fn):
            toggle_fn()
            return
        mute_btn = getattr(self.player, "mute_btn", None)
        if mute_btn is not None and hasattr(mute_btn, "toggle"):
            mute_btn.toggle()

    def _media_stop_and_back(self) -> None:
        if getattr(self, "_shut", False):
            return
        self.stop_and_cancel_playback()
        if getattr(self, "_watch_built", False) and self.__dict__.get("_player_win") is not None:
            self._player_win.hide_for_navigation()
        if self._current_section != "cinema_discover":
            self.set_section("cinema_discover")

    def _handle_cinema_media_key(self, event) -> bool:
        action = _CINEMA_MEDIA_KEY_ACTIONS.get(int(event.key()))
        if not action:
            return False
        if event.isAutoRepeat():
            return True
        owner_fn = getattr(media_focus_mod, "active_media_owner", None)
        dispatch_fn = getattr(media_focus_mod, "dispatch_media_action", None)
        owner = owner_fn() if callable(owner_fn) else None
        if owner is not None:
            if callable(dispatch_fn):
                dispatch_fn(action)
            return True
        if not self._is_watch_active():
            return False
        local_map = self._cinema_media_actions()
        cb = local_map.get(action)
        if callable(cb):
            cb()
        return True

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._handle_cinema_media_key(event):
            event.accept()
            return
        super().keyPressEvent(event)

    def _claim_cinema_focus(self) -> None:
        if not getattr(self, "_shut", False):
            claim_media_focus("cinema", self._pause_on_media_focus_preempted)
            self._register_cinema_media_actions()

    def _on_cinema_playback_started(self) -> None:
        if self._is_watch_active():
            self._claim_cinema_focus()

    def _on_cinema_playback_generation(self, _gen: int = 0) -> None:
        if not getattr(self, "_shut", False):
            if self._is_watch_active():
                owner_fn = getattr(media_focus_mod, "active_media_owner", None)
                if callable(owner_fn) and owner_fn() == "cinema":
                    self._register_cinema_media_actions()
            QTimer.singleShot(0, self, self._hook_player_media_state)

    def _unhook_player_media_state(self) -> None:
        mp = getattr(self, "_hooked_mp", None)
        self._hooked_mp = None
        if mp is not None:
            for sig_name, slot in (
                ("playbackStateChanged", self._on_cinema_mp_state_changed),
                ("positionChanged", self._on_cinema_mp_position_changed),
            ):
                sig = getattr(mp, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass

    def _hook_player_media_state(self) -> None:
        if getattr(self, "_shut", False) or not getattr(self, "_watch_built", False) or self.__dict__.get("player") is None:
            return
        if self._is_watch_active():
            owner_fn = getattr(media_focus_mod, "active_media_owner", None)
            if callable(owner_fn) and owner_fn() == "cinema":
                self._register_cinema_media_actions()
        mp = getattr(self.player, "_mp", None)
        if mp is self._hooked_mp:
            return
        self._unhook_player_media_state()
        if mp is not None and hasattr(mp, "playbackStateChanged"):
            try:
                mp.playbackStateChanged.connect(self._on_cinema_mp_state_changed)
                if hasattr(mp, "positionChanged"):
                    mp.positionChanged.connect(self._on_cinema_mp_position_changed)
                self._hooked_mp = mp
            except (RuntimeError, TypeError):
                self._hooked_mp = None

    def _on_cinema_mp_position_changed(self, pos_ms: int) -> None:
        if getattr(self, "_shut", False) or self._cur_item is None:
            return
        pos_i = int(pos_ms or 0)
        if pos_i <= 0:
            return
        cur_ep = self._current_episode_obj()
        ep_key = self._episode_identity(self._cur_item, cur_ep, self._cur_ep_idx)
        resume_pending = False
        player_obj = self.__dict__.get("player") if getattr(self, "_watch_built", False) else None
        if player_obj is not None:
            player_ep = getattr(player_obj, "_cur_episode", None)
            if player_ep is not None and self._episode_identity(self._cur_item, player_ep, -1) != ep_key:
                return
            fn = getattr(player_obj, "_resume_unfinished", None)
            if callable(fn):
                try:
                    resume_pending = bool(fn())
                except (RuntimeError, AttributeError, TypeError) as exc:
                    _log.debug("_resume_unfinished check failed: %s", exc)
                    resume_pending = False
        if self._last_ep_pos_key == ep_key and resume_pending:
            self._last_ep_pos_ms = max(self._last_ep_pos_ms, pos_i)
        else:
            self._last_ep_pos_key = ep_key
            self._last_ep_pos_ms = pos_i

    _on_cinema_mp_pos_changed = _on_cinema_mp_position_changed

    def _on_cinema_mp_state_changed(self, state) -> None:
        if getattr(self, "_shut", False):
            return
        if self.player.is_playing() or getattr(state, "name", "") == "PlayingState":
            self._claim_cinema_focus()

    def _on_player_fullscreen_toggled(self, active: bool) -> None:
        self.set_fullscreen_mode(active)
        if os.environ.get("PYTEST_CURRENT_TEST"):
            self.fullscreen_requested.emit(active)

    def _set_drawer_open(self, open_flag: bool) -> None:
        want = bool(open_flag)
        self._fs_drawer_open = want
        pwin = self.__dict__.get("_player_win") if getattr(self, "_watch_built", False) else None
        if pwin is not None:
            pwin.set_drawer_open(want)
        elif getattr(self, "_watch_built", False) and "_watch_side" in self.__dict__:
            self._watch_side.setVisible(want)
        if want:
            QTimer.singleShot(0, self, self._scroll_active_episode_into_view)

    def _toggle_fullscreen_drawer(self) -> None:
        self._set_drawer_open(not self._fs_drawer_open)

    def _set_widescreen_mode(self, wide: bool) -> None:
        self._widescreen_mode = bool(wide)
        player = self.__dict__.get("player") if getattr(self, "_watch_built", False) else None
        if player is not None and not player.is_fullscreen and "_watch_side" in self.__dict__:
            self._set_drawer_open(not self._widescreen_mode)

    def set_fullscreen_mode(self, active: bool) -> None:
        fs = bool(active)
        self._fullscreen = fs
        self._set_drawer_open(False if fs else (not self._widescreen_mode))
        pwin = self.__dict__.get("_player_win") if getattr(self, "_watch_built", False) else None
        if pwin is not None:
            pwin.set_fullscreen(fs)
        elif getattr(self, "_watch_built", False) and "_watch_hdr" in self.__dict__:
            self._watch_hdr.setVisible(not fs)
        player = self.__dict__.get("player") if getattr(self, "_watch_built", False) else None
        if player is not None:
            if player.is_fullscreen != fs:
                player.set_fullscreen_state(fs)
            top_back = getattr(player, "top_back_btn", None)
            if top_back is not None:
                top_back.setVisible(fs)

    def exit_fullscreen(self) -> None:
        if getattr(self, "_watch_built", False):
            player = self.__dict__.get("player")
            if player is not None and player.is_fullscreen:
                player.exit_fullscreen()

    # ------------------------------------------------------------------ Selectable Site & Streaming Discovery
    def _proxy_addr(self) -> str | None:
        if self._host is not None and hasattr(self._host, "s"):
            try:
                return self._host.s.proxy_for("sites") or None
            except (RuntimeError, AttributeError, TypeError, ValueError) as exc:
                _log.debug("proxy lookup failed: %s", exc)
                return None
        return None

    def _sync_source_combo(self) -> None:
        cur_id = self.src_combo.currentData()
        self.src_combo.blockSignals(True)
        self.src_combo.clear()
        enabled = [s for s in self._sources if s.enabled and s.role in ("catalog", "both")]

        def _prio(s: CinemaSource) -> int:
            if s.id == "rrdynb_catalog":
                return 0
            if s.kind == "hot_aggregator":
                return 1
            if s.role == "catalog":
                return 2
            return 3

        enabled.sort(key=_prio)
        for s in enabled:
            self.src_combo.addItem(s.name, s.id)
        if cur_id:
            idx = self.src_combo.findData(cur_id)
            if idx >= 0:
                self.src_combo.setCurrentIndex(idx)
        self.src_combo.blockSignals(False)

    def _on_sources_updated(self) -> None:
        self._sources = self.sources_panel.current_sources()
        self._sync_source_combo()
        if self._loaded_once:
            self._reload_catalog()

    def _active_source(self) -> CinemaSource | None:
        sid = self.src_combo.currentData()
        for s in self._sources:
            if s.id == sid:
                return s
        return next((s for s in self._sources if s.enabled), None)

    def _on_source_combo_changed(self, _idx: int) -> None:
        self._current_category = "all"
        self._current_page = 1
        self._current_keyword = ""
        self.search_edit.clear()
        self._sync_discover_heading()
        self._sync_reset_filters_button()
        if self._loaded_once:
            self._reload_catalog()

    def _change_page(self, delta: int) -> None:
        self._current_page = max(1, self._current_page + delta)
        self._reload_catalog()

    def _lookup_item_rating(self, item: CinemaItem) -> str:
        if not self._startup_store_warmed:
            self._ensure_startup_store_warmed(refresh_continue=False)
        cache_key = (item.title, item.remarks)
        cached = self._rating_mem_cache.get(cache_key)
        if cached is not None:
            return cached
        rating = resolve_rating_badge(item.title, remarks=item.remarks, store=None) or ""
        if len(self._rating_mem_cache) >= 2048:
            self._rating_mem_cache.clear()
        self._rating_mem_cache[cache_key] = rating
        return rating

    def _rebuild_history_cache(self, entries: Sequence[WatchHistoryEntry] | None = None) -> None:
        rows = list(entries) if entries is not None else self._store.list_history(limit=80)
        by_key: dict[str, WatchHistoryEntry] = {}
        by_title: dict[str, WatchHistoryEntry] = {}
        for h in rows:
            if h.item_key and h.item_key not in by_key:
                by_key[h.item_key] = h
            t_key = make_item_key(h.title, "")
            if t_key and t_key not in by_title:
                by_title[t_key] = h
        self._history_by_key = by_key
        self._history_by_title_key = by_title

    def _lookup_card_progress(self, item: CinemaItem | None) -> WatchHistoryEntry | None:
        if item is None or item.key == "__skeleton__":
            return None
        direct = self._history_by_key.get(item.key)
        if direct is not None:
            return direct
        t_key = make_item_key(item.title, "")
        return self._history_by_title_key.get(t_key) if t_key else None

    @staticmethod
    def build_4k_search_title(item: CinemaItem | None) -> str:
        if item is None or not item.title:
            return ""
        queries = extract_search_queries(item.title)
        cleaned = queries[0] if queries else clean_cinema_title(item.title)
        return (cleaned or item.title).strip()

    def _emit_search_4k_for_item(self, item: CinemaItem | None) -> None:
        clean_title = self.build_4k_search_title(item)
        if not clean_title:
            self._flash_toast("选择影片后可搜索原盘")
            return
        self._flash_toast(f"正在检索《{clean_title}》4K 原盘（网盘 / 磁力）…")
        self.search_4k_requested.emit(clean_title)

    def _emit_search_4k_current(self) -> None:
        self._emit_search_4k_for_item(self._cur_item)

    def _render_vertical_tabs(self) -> None:
        while self.cat_flow.count():
            it = self.cat_flow.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._vertical_buttons.clear()
        parent_w = self._cat_scroll.widget() if hasattr(self, "_cat_scroll") and self._cat_scroll.widget() is not None else self
        for vid, label in CINEMA_VERTICALS:
            btn = QPushButton(label, parent_w)
            btn.setProperty("pill", True)
            btn.setCheckable(True)
            btn.setChecked(vid == self._current_vertical)
            btn.setFixedHeight(30)
            btn.setMinimumWidth(60)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _ch=False, v=vid: self.select_vertical(v))
            self._category_group.addButton(btn)
            self._vertical_buttons[vid] = btn
            self.cat_flow.addWidget(btn)
            btn.show()
        self.cat_flow.addStretch(1)

    def _is_curated_douban_active(self) -> bool:
        if getattr(self, "_current_keyword", ""):
            return False
        vid = str(getattr(self, "_current_vertical", "curated") or "").strip().lower()
        if vid in ("curated", "douban"):
            return True
        btn = getattr(self, "_vertical_buttons", {}).get(vid)
        if btn is not None and btn.text().strip() in ("精选热榜", "豆瓣榜单"):
            return True
        return False

    def _sync_discover_heading(self) -> None:
        lbl = getattr(self, "_discover_heading_lbl", None)
        if lbl is None:
            return
        if self._current_keyword:
            lbl.setText("搜索结果")
        else:
            lbl.setText(dict(CINEMA_VERTICALS).get(self._current_vertical, "精选热榜"))

    def _apply_watch_theme_styles(self) -> None:
        if getattr(self, "_watch_built", False) and "summary_box" in self.__dict__:
            muted = studio_theme.token("muted")
            self.summary_box.setStyleSheet(
                f"QPlainTextEdit {{ background: transparent; border: none; padding: 0px; color: {muted}; }}"
            )

    def _polish_player_transport_buttons(self) -> None:
        if not getattr(self, "_watch_built", False):
            return
        player = self.__dict__.get("player")
        if player is None:
            return
        zero_pad = "QPushButton { padding: 0px; }"
        icon_sz = QSize(14, 14)
        for attr in ("play_btn", "mute_btn", "next_ep_btn"):
            btn = getattr(player, attr, None)
            if btn is not None:
                btn.setStyleSheet(zero_pad)
                btn.setIconSize(icon_sz)
        next_btn = getattr(player, "next_ep_btn", None)
        if next_btn is not None:
            next_btn.setText("")
            next_btn.setIcon(studio_theme.icon("skip_forward", "text", 14))

    def select_vertical(self, vertical_id: str) -> None:
        vid = str(vertical_id or "curated").strip().lower()
        valid_ids = {v for v, _ in CINEMA_VERTICALS}
        if vid not in valid_ids:
            vid = "curated"
        self._current_vertical = vid
        self._current_page = 1
        self._current_keyword = ""
        if vid in ("curated", "anime"):
            self._current_category = "all"
        self._sync_discover_heading()
        btn = self._vertical_buttons.get(vid)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)
        if hasattr(self, "_anime_weekday_bar"):
            self._anime_weekday_bar.setVisible(vid == "anime")
        if hasattr(self, "_curated_sub_bar"):
            self._curated_sub_bar.setVisible(self._is_curated_douban_active())
        self._sync_reset_filters_button()

        if vid in ("curated", "anime"):
            self._load_curated_vertical(vid)
            return

        # For Movie/TV/Documentary/Variety/Sports/Short Drama: map to provider category if available, else curated vertical
        mapped_cat = match_vertical_provider_category(vid, self._provider_categories)
        if mapped_cat:
            self._current_category = mapped_cat
            self._sync_reset_filters_button()
            self._reload_catalog()
        else:
            self._load_curated_vertical(vid)

    def select_anime_weekday(self, weekday: int) -> None:
        wd = int(weekday or 0)
        if not (0 <= wd <= 7):
            wd = 0
        self._current_weekday = wd
        wb = self._weekday_buttons.get(wd)
        if wb is not None and not wb.isChecked():
            wb.setChecked(True)
        self._sync_reset_filters_button()
        if self._current_vertical != "anime":
            self.select_vertical("anime")
        else:
            self._load_curated_vertical("anime")

    def _select_curated_sub_feed(self, sub_feed: str) -> None:
        self._curated_sub_feed = str(sub_feed or "all")
        sb = self._curated_sub_buttons.get(self._curated_sub_feed)
        if sb is not None and not sb.isChecked():
            sb.setChecked(True)
        self._sync_reset_filters_button()
        if self._current_vertical != "curated":
            self.select_vertical("curated")
        else:
            self._load_curated_vertical("curated")

    def _load_curated_vertical(self, vertical_id: str) -> None:
        self._cancel_catalog_worker()
        self._clear_pending_stream_updates()
        self._req_gen += 1
        gen = self._req_gen
        self._loading_more = False
        self._has_more_pages = False
        wd = self._current_weekday
        sub_feed = self._curated_sub_feed
        proxy = self._proxy_addr()
        v_label = dict(CINEMA_VERTICALS).get(vertical_id, vertical_id)
        if os.environ.get("PYTEST_CURRENT_TEST"):
            items = _resolve_lazy_export("get_curated_vertical_items")(vertical_id, weekday=wd, sub_feed=sub_feed, proxy=proxy)
            self.catalog_status_lbl.setText(f"共 {len(items)} 部可播")
            self._show_grid_items(items, f"{v_label}暂无精选条目")
            return

        self.catalog_status_lbl.setText(f"正在加载「{v_label}」…")
        self._show_skeletons(10)
        w = FnWorker(
            lambda _stop: _resolve_lazy_export("get_curated_vertical_items")(
                vertical_id, weekday=wd, sub_feed=sub_feed, proxy=proxy, timeout=5.0
            ),
            abandon=True,
        )
        self._catalog_worker = w
        self._active_workers.append(w)

        def _done(res, err, wk=w, g=gen, vl=v_label):
            if wk is self._catalog_worker:
                self._catalog_worker = None
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or g != self._req_gen:
                return
            items = list(res) if (not err and res) else []
            self.catalog_status_lbl.setText(f"共 {len(items)} 部可播")
            self._show_grid_items(items, f"{vl}暂无精选条目")

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _render_categories(self, cats: list[CinemaCategory]) -> None:
        # Preserve the 8 curated vertical tabs while caching upstream provider categories for mapping
        if cats:
            self._provider_categories = list(cats)
        if not self._vertical_buttons:
            self._render_vertical_tabs()

    def _select_category(self, cid: str) -> None:
        self._current_category = cid
        self._current_page = 1
        self._current_keyword = ""
        self._sync_discover_heading()
        self._sync_reset_filters_button()
        self._reload_catalog()

    def _has_active_discover_filters(self) -> bool:
        yr = self.year_combo.currentData() if hasattr(self, "year_combo") else "all"
        sr = self.sort_combo.currentData() if hasattr(self, "sort_combo") else "default"
        kw = str(getattr(self, "_current_keyword", "") or "").strip()
        edit_kw = self.search_edit.text().strip() if hasattr(self, "search_edit") else ""
        return bool(
            (yr and yr != "all")
            or (sr and sr != "default")
            or self._current_vertical != "curated"
            or self._current_category != "all"
            or self._curated_sub_feed != "all"
            or self._current_weekday != 0
            or kw
            or edit_kw
        )

    def _sync_reset_filters_button(self) -> None:
        btn = getattr(self, "reset_filters_btn", None)
        if btn is not None:
            btn.setVisible(self._has_active_discover_filters())

    def reset_discover_filters(self) -> None:
        """Reset year, sort, category/vertical, sub-feed, weekday & search keyword back to defaults."""
        need_reload = bool(
            self._current_keyword
            or self._current_vertical != "curated"
            or self._current_category != "all"
            or self._curated_sub_feed != "all"
            or self._current_weekday != 0
        )
        if hasattr(self, "year_combo"):
            self.year_combo.blockSignals(True)
            idx_all = self.year_combo.findData("all")
            self.year_combo.setCurrentIndex(idx_all if idx_all >= 0 else 0)
            self.year_combo.blockSignals(False)
        if hasattr(self, "sort_combo"):
            self.sort_combo.blockSignals(True)
            idx_def = self.sort_combo.findData("default")
            self.sort_combo.setCurrentIndex(idx_def if idx_def >= 0 else 0)
            self.sort_combo.blockSignals(False)
        if hasattr(self, "search_edit"):
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)
            self._clear_search_action.setVisible(False)
            self.search_btn.setText("搜索")
            self.search_btn.setToolTip("搜索影片（Enter）")

        self._current_keyword = ""
        self._current_category = "all"
        self._current_vertical = "curated"
        self._curated_sub_feed = "all"
        self._current_weekday = 0
        self._current_page = 1

        curated_btn = self._vertical_buttons.get("curated")
        if curated_btn is not None:
            curated_btn.setChecked(True)
        sub_all = self._curated_sub_buttons.get("all")
        if sub_all is not None:
            sub_all.setChecked(True)
        wd_all = self._weekday_buttons.get(0)
        if wd_all is not None:
            wd_all.setChecked(True)
        if hasattr(self, "_anime_weekday_bar"):
            self._anime_weekday_bar.setVisible(False)
        if hasattr(self, "_curated_sub_bar"):
            self._curated_sub_bar.setVisible(self._is_curated_douban_active())
        self._sync_discover_heading()
        self._sync_reset_filters_button()

        if need_reload:
            self._load_curated_vertical("curated")
        else:
            self._apply_discover_filters()

    def _on_grid_height_changed(self, h: int) -> None:
        if hasattr(self, "_grid_stack") and self._grid_stack.currentWidget() is self.grid_view:
            self._grid_stack.setFixedHeight(max(320, int(h)))

    def _sync_discover_grid_height(self, *_args) -> None:
        if hasattr(self, "grid_view") and hasattr(self.grid_view, "sync_height"):
            h = self.grid_view.sync_height()
            if hasattr(self, "_grid_stack") and self._grid_stack.currentWidget() is self.grid_view:
                self._grid_stack.setFixedHeight(max(320, int(h)))

    def _on_discover_scroll(self, value: int) -> None:
        if (
            self._shut
            or self._current_keyword
            or not self._loaded_once
            or self._loading_more
            or not self._has_more_pages
            or not self._raw_discover_items
        ):
            return
        sb = self._discover_scroll.verticalScrollBar()
        if sb is not None and sb.maximum() > 0 and value >= sb.maximum() - 280:
            self._load_more_page()

    def _on_grid_view_scroll(self, value: int) -> None:
        if (
            self._shut
            or self._current_keyword
            or not self._loaded_once
            or self._loading_more
            or not self._has_more_pages
            or not self._raw_discover_items
        ):
            return
        sb = self.grid_view.verticalScrollBar()
        if sb is not None and sb.maximum() > 0 and value >= sb.maximum() - 280:
            self._load_more_page()

    def _show_empty_state(self, message: str) -> None:
        self._empty_lbl.setText(message)
        self._grid_stack.setCurrentWidget(self._empty_card)
        self._grid_stack.setFixedHeight(320)

    def _show_skeletons(self, count: int = 12) -> None:
        self.grid_model.set_skeletons(count)
        self._grid_stack.setCurrentWidget(self.grid_view)
        self._sync_discover_grid_height()
        self._schedule_grid_repaint(full=True)

    def _filter_sort_items(self, items: list[CinemaItem]) -> list[CinemaItem]:
        yr_mode = self.year_combo.currentData() if hasattr(self, "year_combo") else "all"
        sort_mode = self.sort_combo.currentData() if hasattr(self, "sort_combo") else "default"
        out = list(items)
        # Automatically filter 短剧/爽剧/微短剧 OUT of 电影/剧集/精选热榜 unless 短剧专区 is explicitly selected
        if not self._current_keyword:
            out = filter_items_for_vertical(out, self._current_vertical)
        if yr_mode and yr_mode != "all":
            if yr_mode == "older":
                out = [it for it in out if it.year and it.year.isdigit() and int(it.year) < 2024]
            else:
                out = [it for it in out if it.year == str(yr_mode)]
        if sort_mode == "routes":
            out.sort(key=lambda it: (len(it.routes), len(it.routes[0].episodes) if it.routes else 0), reverse=True)
        elif sort_mode == "quality":
            out.sort(
                key=lambda it: (
                    detect_quality_badge(f"{it.remarks} {it.routes[0].quality if it.routes else ''}")[0],
                    len(it.routes),
                ),
                reverse=True,
            )
        return out

    def _apply_discover_filters(self, *_args) -> None:
        self._sync_reset_filters_button()
        if not self._raw_discover_items:
            return
        filtered = self._filter_sort_items(self._raw_discover_items)
        self.grid_model.set_items(filtered)
        if filtered:
            self._grid_stack.setCurrentWidget(self.grid_view)
            self._sync_discover_grid_height()
            self._schedule_grid_repaint(full=True)
        else:
            self._show_empty_state("当前年份/筛选条件下暂无匹配影片，可切回「全部年份」。")

    def _known_source_latencies(self) -> dict[str, int]:
        out: dict[str, int] = {}
        latency_fn = _resolve_lazy_export("get_source_latency_ms")
        for src in self._sources:
            ms = latency_fn(src.id)
            if ms > 0:
                out[src.id] = ms
        return out

    def _upsert_raw_discover_items(
        self,
        items: Sequence[CinemaItem],
        *,
        aggregate_by_identity: bool = False,
    ) -> None:
        if not items:
            return
        key_to_idx = {cur.key: idx for idx, cur in enumerate(self._raw_discover_items) if cur.key}
        group_to_idx: dict[tuple[str, str, str], int] = {}
        title_to_idxs: dict[str, list[tuple[tuple[str, str, str], int]]] = {}
        if aggregate_by_identity:
            for idx, cur in enumerate(self._raw_discover_items):
                gk = cinema_search_group_key(cur)
                if gk[0]:
                    group_to_idx.setdefault(gk, idx)
                    title_to_idxs.setdefault(gk[0], []).append((gk, idx))

        def _find_agg_idx(gk: tuple[str, str, str]) -> int | None:
            exact = group_to_idx.get(gk)
            if exact is not None:
                return exact
            nt, ny, nm = gk
            cands = [
                idx
                for (ot, oy, om), idx in title_to_idxs.get(nt, ())
                if (not ny or not oy or ny == oy) and (not nm or not om or nm == om)
            ]
            return cands[0] if len(cands) == 1 else None

        for it in items:
            if it is None or it.key == "__skeleton__" or not it.key:
                continue
            existing_idx = key_to_idx.get(it.key)
            gkey = cinema_search_group_key(it) if aggregate_by_identity else ("", "", "")
            if existing_idx is None and aggregate_by_identity and gkey[0]:
                existing_idx = _find_agg_idx(gkey)
            if existing_idx is not None:
                merged, changed = merge_poster_card_item(
                    self._raw_discover_items[existing_idx],
                    it,
                    prefer_clean_title=aggregate_by_identity,
                )
                if changed:
                    self._raw_discover_items[existing_idx] = merged
                    if aggregate_by_identity:
                        new_gk = cinema_search_group_key(merged)
                        if new_gk[0]:
                            group_to_idx[new_gk] = existing_idx
            else:
                new_idx = len(self._raw_discover_items)
                key_to_idx[it.key] = new_idx
                if aggregate_by_identity and gkey[0]:
                    group_to_idx[gkey] = new_idx
                    title_to_idxs.setdefault(gkey[0], []).append((gkey, new_idx))
                self._raw_discover_items.append(it)

    def apply_streaming_wave(
        self,
        items: Sequence[CinemaItem],
        *,
        final_wave: bool = False,
        empty_hint: str = "",
        aggregate_search: bool | None = None,
    ) -> tuple[int, int]:
        """Incrementally merge a streaming wave of cards into the poster wall without reset or scroll bounce."""
        sb = self._discover_scroll.verticalScrollBar() if hasattr(self, "_discover_scroll") else None
        saved_scroll = int(sb.value()) if sb is not None else 0

        use_agg = bool(self._current_keyword) if aggregate_search is None else bool(aggregate_search)
        eff_items: Sequence[CinemaItem] = (
            aggregate_cinema_search_results(items, source_latencies=self._known_source_latencies())
            if (use_agg and items)
            else items
        )

        self._upsert_raw_discover_items(eff_items, aggregate_by_identity=use_agg)
        wave_filtered = self._filter_sort_items(list(eff_items))
        inserted, updated = self.grid_model.upsert_items(
            wave_filtered,
            trim_skeletons=final_wave,
            aggregate_by_identity=use_agg,
        )

        sort_mode = self.sort_combo.currentData() if hasattr(self, "sort_combo") else "default"
        if final_wave and sort_mode and sort_mode != "default" and self._raw_discover_items:
            sorted_all = self._filter_sort_items(self._raw_discover_items)
            self.grid_model.set_items(sorted_all)

        real_items = self.grid_model.all_items()
        if hasattr(self, "hero_banner"):
            if not self._current_keyword:
                for it in wave_filtered:
                    self.hero_banner.maybe_adopt_stream_item(it)
                self.hero_banner.setVisible(bool(real_items) or bool(self.hero_banner.current_item()))
            else:
                self.hero_banner.hide()

        if real_items or self.grid_model.rowCount() > 0:
            if self._grid_stack.currentWidget() is not self.grid_view:
                self._grid_stack.setCurrentWidget(self.grid_view)
            self._sync_discover_grid_height()
        elif final_wave:
            self._show_empty_state(empty_hint or "当前筛选条件下暂无影片")

        if hasattr(self, "_infinite_foot_lbl") and final_wave:
            if real_items and self.catalog_status_lbl.text().startswith("正在加载"):
                self.catalog_status_lbl.setText(f"共 {len(real_items)} 部可播")
            if self._current_keyword:
                self._infinite_foot_lbl.setText(f"已展示全部 {len(real_items)} 条搜索结果" if real_items else "")
            elif not real_items:
                self._infinite_foot_lbl.setText("")
            elif self._has_more_pages:
                self._infinite_foot_lbl.setText(f"已加载 {len(self._raw_discover_items)} 部可播影片 · 向下滚动自动加载更多")
            else:
                self._infinite_foot_lbl.setText(f"已加载全部 {len(self._raw_discover_items)} 部可播影片")

        if sb is not None and saved_scroll > 0 and sb.value() != saved_scroll:
            sb.setValue(min(saved_scroll, max(saved_scroll, sb.maximum())))

        return (inserted, updated)

    def _show_grid_items(self, items: list[CinemaItem], empty_hint: str) -> None:
        eff_items = (
            aggregate_cinema_search_results(items, source_latencies=self._known_source_latencies())
            if (self._current_keyword and items)
            else list(items)
        )
        self._raw_discover_items = list(eff_items)
        shown = self._filter_sort_items(eff_items)
        self.grid_model.set_items(shown)
        if hasattr(self, "hero_banner"):
            show_hero = (not bool(self._current_keyword)) and bool(shown)
            if shown and not self._current_keyword:
                self.hero_banner.set_items(shown)
            self.hero_banner.setVisible(show_hero or (not bool(self._current_keyword) and bool(self.hero_banner.current_item())))
        if shown:
            self._grid_stack.setCurrentWidget(self.grid_view)
            self._sync_discover_grid_height()
            self._schedule_grid_repaint(full=True)
        else:
            self._show_empty_state(empty_hint or "当前筛选条件下暂无影片")
        if hasattr(self, "_infinite_foot_lbl"):
            if self._current_keyword:
                self._infinite_foot_lbl.setText(f"已展示全部 {len(shown)} 条搜索结果" if shown else "")
            elif not shown:
                self._infinite_foot_lbl.setText("")
            elif self._has_more_pages:
                self._infinite_foot_lbl.setText(f"已加载 {len(self._raw_discover_items)} 部可播影片 · 向下滚动自动加载更多")
            else:
                self._infinite_foot_lbl.setText(f"已加载全部 {len(self._raw_discover_items)} 部可播影片")

    def _load_more_page(self) -> None:
        src = self._active_source()
        if src is None or self._loading_more or not self._has_more_pages:
            return
        self._loading_more = True
        self._current_page += 1
        proxy = self._proxy_addr()
        cat = self._current_category
        pg = self._current_page
        all_srcs = list(self._sources)
        gen = self._req_gen
        if hasattr(self, "_infinite_foot_lbl"):
            self._infinite_foot_lbl.setText(f"正在自动加载第 {pg} 页…")
        w = FnWorker(
            lambda stop: _resolve_lazy_export("fetch_playable_catalog_page")(
                src, all_srcs, category=cat, page=pg, proxy=proxy, timeout=8.0, stop=stop
            ),
            abandon=True,
        )
        self._active_workers.append(w)

        def _done(res, err, wk=w, g=gen, s_obj=src, page_n=pg):
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or g != self._req_gen:
                return
            self._loading_more = False
            if err or res is None:
                self._current_page = max(1, self._current_page - 1)
                if hasattr(self, "_infinite_foot_lbl"):
                    self._infinite_foot_lbl.setText("自动加载下一页失败，继续下滑可重试")
                return
            more_items, _cats, _f = res
            existing_keys = {x.key for x in self._raw_discover_items}
            added = [x for x in more_items if x.key not in existing_keys]
            if added:
                self._raw_discover_items.extend(added)
                self.grid_model.append_items(self._filter_sort_items(added))
                self._sync_discover_grid_height()
                self.catalog_status_lbl.setText(f"共 {len(self._raw_discover_items)} 部可播")
                if hasattr(self, "_infinite_foot_lbl"):
                    self._infinite_foot_lbl.setText(f"已加载 {len(self._raw_discover_items)} 部可播影片 · 向下滚动自动加载更多")
            else:
                self._has_more_pages = False
                if hasattr(self, "_infinite_foot_lbl"):
                    self._infinite_foot_lbl.setText(f"已加载当前分类全部 {len(self._raw_discover_items)} 部可播影片")

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _on_grid_context_menu(self, pos: QPoint) -> None:
        idx = self.grid_view.indexAt(pos)
        if not idx.isValid():
            return
        it = self.grid_model.item_at(idx.row())
        if it is None:
            return
        menu = QMenu(self)
        try:
            menu.addAction("播放").triggered.connect(lambda _c=False, item=it: self.open_item(item, auto_play=True))
            if not self._watchlist_keys_loaded:
                self._ensure_startup_store_warmed(refresh_continue=False)
            in_wl = it.key in self._watchlist_keys_cache
            menu.addAction("移出追剧单" if in_wl else "加入追剧单").triggered.connect(
                lambda _c=False, item=it: self._toggle_item_watchlist(item)
            )
            menu.addAction("复制片名").triggered.connect(lambda _c=False, title=it.title: self._copy_text(title, f"已复制片名：{title}"))
            menu.addAction("搜本片 4K 原盘（网盘/磁力）").triggered.connect(
                lambda _c=False, item=it: self._emit_search_4k_for_item(item)
            )
            if it.playable and it.routes[0].episodes:
                menu.addSeparator()
                menu.addAction("离线缓存首集").triggered.connect(
                    lambda _c=False, url=it.routes[0].episodes[0].url: self.download_links_requested.emit(url)
                )
            menu.exec(self.grid_view.viewport().mapToGlobal(pos))
        finally:
            menu.hide()
            menu.deleteLater()

    def _toggle_item_watchlist(self, item: CinemaItem) -> None:
        added = self._store.toggle_watchlist(item)
        if added:
            self._watchlist_keys_cache.add(item.key)
        else:
            self._watchlist_keys_cache.discard(item.key)
        self._schedule_grid_repaint(item_key=item.key)
        if hasattr(self, "hero_banner"):
            self.hero_banner.refresh_watchlist()
        self._flash_toast(f"已加入追剧单：{item.title}" if added else f"已移出追剧单：{item.title}")
        self.watchlist_badge_changed.emit(self._store.count_updates())

    def _copy_text(self, text: str, toast: str) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
            self._flash_toast(toast)

    def _cancel_catalog_worker(self) -> None:
        prev = self._catalog_worker
        if prev is not None:
            self._catalog_worker = None
            if prev in self._active_workers:
                self._active_workers.remove(prev)
            if _qt_valid(prev):
                try:
                    prev.cancel()
                except (RuntimeError, AttributeError) as exc:
                    _log.debug("cancel catalog worker failed: %s", exc)
                try:
                    disconnect_all(prev.done)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _log.debug("disconnect catalog worker failed: %s", exc)
            release(prev)

    def _on_stream_cats(self, gen: int, cats: list[CinemaCategory]) -> None:
        if gen != self._req_gen or not cats:
            return
        self._render_categories(cats)

    def _on_stream_item(self, gen: int, item: CinemaItem | None, done_n: int, total_n: int) -> None:
        if self._shut or gen != self._req_gen:
            return
        if self._pending_stream_gen != gen:
            self._pending_stream_items.clear()
            self._pending_stream_gen = gen
        if item is not None:
            self._pending_stream_items.append(item)
        self._pending_stream_progress = (gen, done_n, total_n)
        if not self._stream_flush_timer.isActive():
            self._stream_flush_timer.start()

    def _on_search_batch(self, gen: int, items: list[CinemaItem], done_n: int, total_n: int) -> None:
        if self._shut or gen != self._req_gen:
            return
        self._pending_search_batch = (gen, list(items) if items else [], done_n, total_n)
        if not self._stream_flush_timer.isActive():
            self._stream_flush_timer.start()

    def _reload_catalog(self) -> None:
        src = self._active_source()
        if src is None:
            self.catalog_status_lbl.setText("没有启用的片源站，可在「免登片源」启用")
            self._show_grid_items([], "没有启用的片源站，可在「免登片源」启用")
            return
        self._cancel_catalog_worker()
        self._clear_pending_stream_updates()
        self._req_gen += 1
        gen = self._req_gen
        self._streamed_count = 0
        self._raw_discover_items = []
        self._loading_more = False
        self._has_more_pages = True
        if hasattr(self, "_discover_scroll"):
            self._discover_scroll.verticalScrollBar().setValue(0)
        if hasattr(self, "_infinite_foot_lbl"):
            self._infinite_foot_lbl.setText("正在加载片单…")
        loading_msg = (
            f"正在加载 {src.name} 的片单…"
            if src.kind == "rrdynb_catalog"
            else f"正在加载 {src.name}…"
        )
        self.catalog_status_lbl.setText(loading_msg)
        self._show_skeletons(12)

        proxy = self._proxy_addr()
        cat = self._current_category
        pg = self._current_page
        all_srcs = list(self._sources)

        def _work(stop):
            fetch_fn = _resolve_lazy_export("fetch_playable_catalog_page")
            try:
                return fetch_fn(
                    src,
                    all_srcs,
                    category=cat,
                    page=pg,
                    proxy=proxy,
                    timeout=8.0,
                    on_categories=lambda cs, g=gen: self._stream_cats_ready.emit(g, cs),
                    on_item_resolved=lambda it, dn, tn, g=gen: self._stream_item_ready.emit(g, it, dn, tn),
                    stop=stop,
                )
            except TypeError:
                return fetch_fn(
                    src,
                    all_srcs,
                    category=cat,
                    page=pg,
                    proxy=proxy,
                    timeout=8.0,
                    stop=stop,
                )

        w = FnWorker(_work, abandon=True)
        self._catalog_worker = w
        self._active_workers.append(w)

        def _done(res, err, wk=w, g=gen, s_obj=src):
            if wk is self._catalog_worker:
                self._catalog_worker = None
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or g != self._req_gen:
                return
            self._clear_pending_stream_updates()
            if err or res is None:
                msg = f"加载失败（{s_obj.name}）：{str(err)[:90]}"
                self.catalog_status_lbl.setText(msg)
                self._show_empty_state(msg + "。可刷新或切换片源站")
                return
            items, cats, _filtered = res
            if cats:
                self._render_categories(cats)
            self.catalog_status_lbl.setText(f"共 {len(items)} 部可播")
            empty_msg = f"{s_obj.name} 本页暂无可播影片，可翻页、切换片源站或搜索片名"
            if self.grid_model.all_items():
                self.apply_streaming_wave(items, final_wave=True, empty_hint=empty_msg)
            else:
                self._show_grid_items(items, empty_msg)

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _open_discover_more_menu(self) -> None:
        menu = QMenu(self)
        try:
            menu.addAction("刷新当前片单").triggered.connect(self._reload_catalog)
            menu.addAction("高级：片源管理与测速").triggered.connect(lambda: self.set_section("cinema_sources"))
            menu.addSeparator()
            menu.addAction("诊断与清理影院缓存").triggered.connect(
                lambda _c=False: self._ensure_sources_view()._open_diagnostics()
            )
            menu.exec(self.more_discover_btn.mapToGlobal(QPoint(0, self.more_discover_btn.height())))
        finally:
            menu.hide()
            menu.deleteLater()

    def _refresh_search_chips(self) -> None:
        if hasattr(self, "_search_chips_bar"):
            self._search_chips_bar.refresh()

    def refresh_search_history(self) -> None:
        self._refresh_search_chips()

    def delete_search_history_item(self, keyword: str) -> None:
        try:
            self._store.delete_recent_search(keyword)
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            _log.debug("delete_recent_search failed: %s", exc)
        try:
            shared_search_history_store().remove("cinema", keyword)
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            _log.debug("shared search history remove failed: %s", exc)
        self._refresh_search_chips()

    def clear_search_history(self) -> None:
        try:
            self._store.clear_search_history()
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            _log.debug("clear_search_history failed: %s", exc)
        try:
            shared_search_history_store().clear("cinema")
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            _log.debug("shared search history clear failed: %s", exc)
        self._refresh_search_chips()

    def _clear_search(self) -> None:
        self.search_edit.clear()
        self.search_edit.setFocus()
        if self._current_keyword:
            self._current_keyword = ""
            self._sync_discover_heading()
            if hasattr(self, "_curated_sub_bar"):
                self._curated_sub_bar.setVisible(self._is_curated_douban_active())
            self._sync_reset_filters_button()
            if self._current_vertical == "curated":
                self._load_curated_vertical("curated")
            else:
                self._reload_catalog()
        else:
            self._sync_reset_filters_button()

    def _on_search_text_changed(self, text: str) -> None:
        has_text = bool(text.strip())
        self._clear_search_action.setVisible(has_text)
        if is_direct_stream_url(text.strip()):
            self.search_btn.setText("播放")
            self.search_btn.setToolTip("播放视频直链（Enter）")
        else:
            self.search_btn.setText("搜索")
            self.search_btn.setToolTip("搜索影片（Enter）")
        self._sync_reset_filters_button()

    def _on_search_submitted(self) -> None:
        kw = self.search_edit.text().strip()
        if not kw:
            self._current_keyword = ""
            self._sync_discover_heading()
            self._sync_reset_filters_button()
            if self._current_vertical == "curated":
                self._load_curated_vertical("curated")
            else:
                self._reload_catalog()
            return
        if is_direct_stream_url(kw):
            self._play_direct_url(kw)
            return
        try:
            self._store.record_search(kw)
            shared_search_history_store().record("cinema", kw)
            self._refresh_search_chips()
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            _log.debug("record search history failed: %s", exc)
        self._cancel_catalog_worker()
        self._clear_pending_stream_updates()
        self._current_keyword = kw
        self._raw_discover_items = []
        self._sync_discover_heading()
        self._sync_reset_filters_button()
        self._loading_more = False
        self._has_more_pages = False
        if hasattr(self, "_discover_scroll"):
            self._discover_scroll.verticalScrollBar().setValue(0)
        if hasattr(self, "hero_banner"):
            self.hero_banner.hide()
        if hasattr(self, "_curated_sub_bar"):
            self._curated_sub_bar.hide()
        self._req_gen += 1
        gen = self._req_gen
        msg = f"正在搜索「{kw}」…"
        self.catalog_status_lbl.setText(msg)
        self._show_skeletons(10)
        proxy = self._proxy_addr()
        srcs = list(self._sources)
        sel_site = self._active_source()

        def _work(stop):
            search_fn = _resolve_lazy_export("search_cinema_sources")
            try:
                return search_fn(
                    srcs,
                    kw,
                    selected_site=sel_site,
                    proxy=proxy,
                    timeout=6.0,
                    on_batch=lambda items_b, dn, tn, g=gen: self._search_batch_ready.emit(g, items_b, dn, tn),
                    stop=stop,
                )
            except TypeError:
                return search_fn(
                    srcs,
                    kw,
                    selected_site=sel_site,
                    proxy=proxy,
                    timeout=6.0,
                    stop=stop,
                )

        w = FnWorker(_work, abandon=True)
        self._catalog_worker = w
        self._active_workers.append(w)

        def _done(res, err, wk=w, g=gen, q=kw):
            if wk is self._catalog_worker:
                self._catalog_worker = None
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or g != self._req_gen:
                return
            self._clear_pending_stream_updates()
            if err or res is None:
                self.catalog_status_lbl.setText(f"搜索失败：{err}")
                self._show_empty_state(f"搜索失败：{err}")
                return
            items, _statuses, _filtered = res
            agg_items = aggregate_cinema_search_results(
                items,
                source_latencies=self._known_source_latencies(),
            )
            empty_msg = f"未找到「{q}」的可播资源\n\n可换简短片名重试，或在「免登片源」添加接口。"
            if self.grid_model.all_items():
                self.apply_streaming_wave(agg_items, final_wave=True, empty_hint=empty_msg, aggregate_search=True)
            else:
                self._show_grid_items(agg_items, empty_msg)
            shown_n = len(self.grid_model.all_items())
            self.catalog_status_lbl.setText(f"「{q}」共 {shown_n} 部可播")

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    # ------------------------------------------------------------------ Pooled Async Poster Loader (HiDPI Pre-Scale)
    def _get_poster_session(self, proxy: str | None) -> requests.Session:
        key = str(proxy or "")
        lock = getattr(self, "_poster_sessions_lock", None)
        if lock is not None:
            with lock:
                sess = self._poster_sessions.get(key)
                if sess is not None:
                    return sess
                sess = self._build_poster_session(proxy)
                self._poster_sessions[key] = sess
                return sess
        sess = self._poster_sessions.get(key)
        if sess is None:
            sess = self._build_poster_session(proxy)
            self._poster_sessions[key] = sess
        return sess

    @staticmethod
    def _build_poster_session(proxy: str | None) -> requests.Session:
        req_mod = _resolve_lazy_export("requests")
        adapter_cls = _resolve_lazy_export("HTTPAdapter")
        sess = req_mod.Session()
        sess.trust_env = False
        sess.headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
        )
        adapter = adapter_cls(pool_connections=12, pool_maxsize=24)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        if proxy:
            sess.proxies = {"http": proxy, "https": proxy}
        return sess

    def _ensure_poster_pool(self) -> ThreadPoolExecutor | None:
        if self._shut:
            return None
        pool = self._poster_pool
        if pool is None:
            pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="og-poster")
            self._poster_pool = pool
        return pool

    def _request_poster(self, url: str) -> None:
        if self._shut or not url or url in self._poster_inflight or self._poster_cache.is_failed(url):
            return
        dpr = max(1.0, min(2.0, float(self.devicePixelRatioF() if hasattr(self, "devicePixelRatioF") else 1.0)))
        if self._poster_cache.get(url, dpr=dpr) is not None:
            return
        self._poster_inflight.add(url)
        proxy = self._proxy_addr()
        tw = max(1, int(round(_POSTER_DRAW_W * dpr)))
        th = max(1, int(round(_POSTER_DRAW_H * dpr)))

        def _job():
            load_disk = getattr(self._poster_cache, "load_disk_image", None)
            if callable(load_disk):
                try:
                    cached_img = load_disk(url, dpr=dpr)
                    if cached_img is not None and not cached_img.isNull():
                        self._poster_ready.emit(url, cached_img, b"", dpr)
                        return
                except (OSError, ValueError, RuntimeError) as exc:
                    _log.debug("poster disk cache load failed for %s: %s", url, exc)
            try:
                sess = self._get_poster_session(proxy)
                r = sess.get(url, headers=_poster_request_headers(url), timeout=7.0, stream=True)
                try:
                    if r.status_code == 200:
                        data = _read_bounded_response_bytes(r, _MAX_POSTER_FETCH_BYTES)
                        img = QImage.fromData(data)
                        if not img.isNull():
                            cropped = _scale_crop_qimage(img, tw, th)
                            save_disk = getattr(self._poster_cache, "save_disk_bytes", None)
                            if callable(save_disk):
                                try:
                                    save_disk(url, data)
                                    self._poster_ready.emit(url, cropped, b"", dpr)
                                    return
                                except (OSError, ValueError, RuntimeError) as exc:
                                    _log.debug("poster disk cache save failed for %s: %s", url, exc)
                            self._poster_ready.emit(url, cropped, data, dpr)
                            return
                finally:
                    r.close()
            except (_resolve_lazy_export("requests").RequestException, OSError, ValueError, RuntimeError) as exc:
                _log.debug("poster fetch failed for %s: %s", url, exc)
            self._poster_ready.emit(url, QImage(), b"", dpr)

        try:
            pool = self._ensure_poster_pool()
            if pool is None:
                self._poster_inflight.discard(url)
                return
            pool.submit(_job)
        except (RuntimeError, OSError) as exc:
            _log.debug("poster pool submit failed for %s: %s", url, exc)
            self._poster_inflight.discard(url)

    def _on_poster_loaded(self, url: str, img: QImage, raw: bytes, dpr: float) -> None:
        self._poster_inflight.discard(url)
        if self._shut:
            return
        if not img.isNull():
            put_image = getattr(self._poster_cache, "put_image", None)
            if callable(put_image):
                put_image(url, img, dpr=dpr, raw_bytes=raw or None)
            else:
                pix = QPixmap.fromImage(img)
                pix.setDevicePixelRatio(max(1.0, min(2.0, float(dpr or 1.0))))
                self._poster_cache.put(url, pix, raw_bytes=raw)
            self._refresh_thumb_labels_for_url(url)
            self._schedule_grid_repaint(poster_url=url)
        else:
            self._poster_cache.mark_failed(url)

    # ------------------------------------------------------------------ Direct URL Quick Play & Item Detail
    def _play_direct_url(self, raw: str) -> None:
        if not is_direct_stream_url(raw):
            self._flash_toast("请输入有效的 http(s):// .m3u8 或 .mp4 直链地址")
            return
        ep = PlayEpisode(name="直链播放", url=raw, index=0)
        rt = PlayRoute(name="用户直链", source_id="direct", source_name="用户直链", episodes=(ep,))
        title = raw.rsplit("/", 1)[-1].split("?", 1)[0] or "直链视频"
        item = CinemaItem(
            key=make_item_key(title, "", raw),
            title=title,
            source_id="direct",
            source_name="用户直链",
            routes=(rt,),
        )
        self.search_edit.clear()
        self._claim_cinema_focus()
        self.open_item(item, auto_play=True)

    def _play_direct_input(self) -> None:
        self._play_direct_url(self.search_edit.text().strip())

    def _on_grid_clicked(self, index: QModelIndex) -> None:
        it = self.grid_model.item_at(index.row())
        if it is None:
            return
        hist = self._lookup_card_progress(it) or self._lookup_history_for_item(it)
        if hist is not None:
            if it.playable:
                self.open_item(it, auto_play=True, resume_entry=hist)
            elif hist.episode_url:
                self._resume_history_entry(hist)
            else:
                self.open_item(it, auto_play=True, resume_entry=hist)
            return
        self.open_item(it, auto_play=True)

    def _sync_route_pill(self) -> None:
        if not getattr(self, "_watch_built", False):
            return
        btn = self.__dict__.get("route_pill_btn")
        if not _qt_valid(btn):
            return
        item = self._cur_item
        if item is None or not item.routes:
            btn.setText("换源")
            btn.setEnabled(item is not None)
            return
        total = len(item.routes)
        if total == 1:
            btn.setText("换源 (1)")
        else:
            cur_num = min(total, max(1, int(self._cur_route_idx) + 1))
            btn.setText(f"换源 {cur_num}/{total}")
        btn.setEnabled(True)

    def _open_route_pill_menu(self, pos: QPoint) -> None:
        item = self._cur_item
        if item is None or getattr(self, "_shut", False):
            return
        menu = QMenu(self)
        try:
            for idx, rt in enumerate(item.routes):
                act = menu.addAction(self._format_route_label(rt))
                act.setCheckable(True)
                act.setChecked(idx == self._cur_route_idx)
                act.triggered.connect(lambda _c=False, r_i=idx: self._on_route_changed(r_i))
            if item.routes:
                menu.addSeparator()
            menu.addAction("搜索更多备用线路").triggered.connect(
                lambda _c=False: self._cross_match_current(silent=False)
            )
            menu.exec(self.route_pill_btn.mapToGlobal(pos))
        finally:
            menu.hide()
            menu.deleteLater()

    def _show_player_loading_stage(self, title: str, detail: str) -> None:
        player = self.__dict__.get("player") if getattr(self, "_watch_built", False) else None
        if not _qt_valid(player):
            return
        loading_fn = getattr(player, "show_loading_stage", None)
        if callable(loading_fn):
            try:
                sig = inspect.signature(loading_fn)
                params = list(sig.parameters.values())
                has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
                pos_params = [
                    p
                    for p in params
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                ]
                if has_var_pos or len(pos_params) >= 2:
                    loading_fn(title, detail)
                elif len(pos_params) == 1:
                    loading_fn(f"正在加载《{title}》\n{detail}" if detail else f"正在加载《{title}》")
                else:
                    loading_fn()
                return
            except (TypeError, ValueError, RuntimeError) as exc:
                _log.debug("show_loading_stage invocation failed, using fallback: %s", exc)
        try:
            now_lbl = getattr(player, "now_lbl", None)
            if _qt_valid(now_lbl):
                now_lbl.setText(f"{title} · 正在匹配线路…")
            badge = getattr(player, "state_badge", None)
            if _qt_valid(badge):
                badge.setText("匹配线路中…")
            time_lbl = getattr(player, "time_lbl", None)
            if _qt_valid(time_lbl):
                time_lbl.setText("加载中…")
            placeholder = getattr(player, "_placeholder", None)
            if _qt_valid(placeholder):
                placeholder.setText(f"正在加载《{title}》\n\n{detail}")
            stage_stack = getattr(player, "_stage_stack", None)
            if _qt_valid(stage_stack) and _qt_valid(placeholder):
                stage_stack.setCurrentWidget(placeholder)
        except RuntimeError as exc:
            _log.debug("loading stage fallback failed: %s", exc)

    def _pause_and_clear_stage_for_loading(self, item: CinemaItem) -> None:
        """Immediately halt & clear previous playback and show loading stage for unbound cards."""
        self._disarm_player_timers()
        player = self.__dict__.get("player") if getattr(self, "_watch_built", False) else None
        if _qt_valid(player):
            try:
                stop_fn = getattr(player, "stop_playback", None)
                if callable(stop_fn):
                    try:
                        stop_fn(keep_fullscreen=True)
                    except TypeError:
                        stop_fn()
                else:
                    pause_fn = getattr(player, "pause_if_playing", None)
                    if callable(pause_fn):
                        pause_fn()
                    elif callable(getattr(player, "is_playing", None)) and player.is_playing():
                        player.toggle_play()
                    mp = getattr(player, "_mp", None)
                    if mp is not None:
                        if hasattr(mp, "stop"):
                            mp.stop()
                        if hasattr(mp, "setSource"):
                            mp.setSource(QUrl())
            except (RuntimeError, AttributeError, TypeError) as exc:
                _log.debug("clear previous video stage failed: %s", exc)
        self.route_combo.blockSignals(True)
        self.route_combo.clear()
        self.route_combo.blockSignals(False)
        self._clear_episodes()
        self.ep_hint_lbl.setText("正在匹配线路…")
        self._sync_route_pill()
        self._show_player_loading_stage(item.title, "正在匹配可用播放线路…")

    def open_item(
        self,
        item: CinemaItem,
        *,
        auto_play: bool = True,
        resume_entry: WatchHistoryEntry | None = None,
        hydrate_routes_bg: bool = False,
    ) -> None:
        self._flush_pending_prefs()
        self._play_gen += 1
        self._cancel_playback_workers()
        self._cur_item = item
        self._cur_route_idx = 0
        self._cur_ep_idx = 0
        self._ep_reversed = False
        self._ep_chunk_idx = 0
        self._ep_filter_text = ""
        self._pending_ep_filter_text = ""
        if _qt_valid(self._ep_filter_timer):
            self._ep_filter_timer.stop()
        self.ep_sort_btn.setText("正序")
        self.ep_filter_edit.blockSignals(True)
        self.ep_filter_edit.clear()
        self.ep_filter_edit.blockSignals(False)
        self._failed_routes_by_ep.clear()
        self._manual_switched_routes_by_ep.clear()
        self._cross_matched_by_ep.clear()
        self._last_ep_pos_ms = 0
        self._last_ep_pos_key = ("", "")
        self._active_resume_entry = resume_entry
        if os.environ.get("PYTEST_CURRENT_TEST"):
            self.set_section("cinema_watch")
            self.show_player_window(activate=False)
        else:
            self.show_player_window(activate=True)
        self._store.clear_update_flag(item.key)
        self.watchlist_badge_changed.emit(self._store.count_updates())
        self._render_watch_meta(item)

        # Load per-series (or global) playback preferences (skip intro/outro, speed, aspect)
        if _qt_valid(self.player):
            try:
                self.player.apply_series_prefs(self._store.get_series_prefs(item.key))
            except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError) as exc:
                _log.debug("apply_series_prefs failed for %s: %s", item.key, exc)

        if item.playable:
            self._populate_routes(
                item,
                auto_play=auto_play,
                resume_entry=resume_entry,
                skip_cross_match=bool(hydrate_routes_bg),
            )
            if item.source_id == "rrdynb_catalog" and item.detail_url and not item.download_links:
                self._enrich_catalog_detail_async(item)
            if hydrate_routes_bg:
                self._hydrate_full_routes_async(item)
            return

        # Immediately pause/clear previous video and show loading stage while resolving unbound card routes
        self._pause_and_clear_stage_for_loading(item)

        src = next((s for s in self._sources if s.id == item.source_id), None)
        self.meta_lbl.setText(f"正在加载《{item.title}》详情与免登录播放线路…")
        proxy = self._proxy_addr()
        all_srcs = list(self._sources)
        pgen = self._play_gen

        def _work(stop):
            detailed = (
                _resolve_lazy_export("fetch_cinema_detail")(src, item, proxy=proxy, timeout=6.0, stop=stop)
                if src is not None
                else item
            )
            used_fast = False
            if not detailed.playable:
                matched = _call_match_playable_routes(
                    all_srcs,
                    detailed.title,
                    year=detailed.year,
                    proxy=proxy,
                    timeout=2.2,
                    fast_mode=True,
                    stop=stop,
                )
                if matched:
                    detailed = replace(detailed, routes=matched)
                    used_fast = True
                elif not self._is_worker_stopped(stop):
                    matched_full = _call_match_playable_routes(
                        all_srcs,
                        detailed.title,
                        year=detailed.year,
                        proxy=proxy,
                        timeout=6.0,
                        fast_mode=False,
                        stop=stop,
                    )
                    if matched_full:
                        detailed = replace(detailed, routes=matched_full)
            return (detailed, used_fast)

        w = FnWorker(_work, abandon=True)
        self._active_workers.append(w)
        self._playback_workers.append(w)

        def _done(res, err, wk=w, orig_key=item.key, g=pgen):
            if wk in self._playback_workers:
                self._playback_workers.remove(wk)
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or not self._can_auto_play_watch(g, orig_key):
                return
            if err or res is None:
                self.meta_lbl.setText(f"详情加载失败：{err}")
                return
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], CinemaItem):
                detailed_item, used_fast = res
            else:
                detailed_item, used_fast = res, False
            self._cur_item = detailed_item
            self._render_watch_meta(detailed_item)
            eff_resume = resume_entry
            if eff_resume is None:
                eff_resume = self._lookup_history_for_item(detailed_item) or self._lookup_history_for_item(item)
                self._active_resume_entry = eff_resume
            self._populate_routes(
                detailed_item,
                auto_play=auto_play,
                resume_entry=eff_resume,
                skip_cross_match=bool(used_fast),
            )
            if (
                used_fast
                and auto_play
                and detailed_item.playable
                and detailed_item.source_id != "direct"
                and self._can_auto_play_watch(self._play_gen, detailed_item.key)
            ):
                self._cross_match_current(silent=True)

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _hydrate_full_routes_async(self, item: CinemaItem) -> None:
        """Background full-route hydration after instant history resume (never interrupts current playback)."""
        pgen = self._play_gen
        if not self._can_auto_play_watch(pgen, item.key):
            return
        proxy = self._proxy_addr()
        srcs = list(self._sources)
        w = FnWorker(
            lambda stop: _call_match_playable_routes(
                srcs, item.title, year=item.year, proxy=proxy, timeout=7.0, fast_mode=False, stop=stop
            ),
            abandon=True,
        )
        self._active_workers.append(w)
        self._playback_workers.append(w)

        def _done(res, err, wk=w, orig_key=item.key, g=pgen):
            if wk in self._playback_workers:
                self._playback_workers.remove(wk)
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or err or not res or not self._can_auto_play_watch(g, orig_key):
                return
            self._upgrade_history_stub_route(res, play_gen=g)
            self._merge_extra_routes_preserving_playback(res, announce=False, play_gen=g)

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _upgrade_history_stub_route(self, new_routes: tuple[PlayRoute, ...], *, play_gen: int) -> bool:
        """Replace the one-episode history stub with the full route carrying the playing episode.

        Keeps the media untouched; only the route/episode list (and next/prev navigation) is restored.
        """
        item = self._cur_item
        if item is None or play_gen != self._play_gen or len(item.routes) != 1 or self._cur_route_idx != 0:
            return False
        stub = item.routes[0]
        if len(stub.episodes) != 1 or not stub.episodes[0].url:
            return False
        cur_url = stub.episodes[0].url
        full = next(
            (rt for rt in new_routes if len(rt.episodes) > 1 and any(ep.url == cur_url for ep in rt.episodes)),
            None,
        )
        if full is None:
            return False
        ep_idx = next(i for i, ep in enumerate(full.episodes) if ep.url == cur_url)
        self._cur_item = replace(item, routes=(full,))
        self._cur_ep_idx = ep_idx
        self.route_combo.blockSignals(True)
        self.route_combo.setItemText(0, self._format_route_label(full))
        self.route_combo.setCurrentIndex(0)
        self.route_combo.blockSignals(False)
        self._ep_chunk_idx = self._ep_chunk_for(full, ep_idx)
        self._render_episode_buttons(full, active_idx=ep_idx)
        self._sync_route_pill()
        self.player.adopt_route_metadata(self._cur_item, full, full.episodes[ep_idx])
        return True

    def _enrich_catalog_detail_async(self, item: CinemaItem) -> None:
        pgen = self._play_gen
        src = next((s for s in self._sources if s.id == item.source_id), None)
        if src is None or not self._can_auto_play_watch(pgen, item.key):
            return
        proxy = self._proxy_addr()
        w = FnWorker(
            lambda stop: _resolve_lazy_export("fetch_cinema_detail")(src, item, proxy=proxy, timeout=8.0, stop=stop),
            abandon=True,
        )
        self._active_workers.append(w)
        self._playback_workers.append(w)

        def _done(res, err, wk=w, orig_key=item.key, g=pgen):
            if wk in self._playback_workers:
                self._playback_workers.remove(wk)
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or err or res is None or not self._can_auto_play_watch(g, orig_key):
                return
            self._cur_item = replace(
                self._cur_item,
                summary=res.summary or self._cur_item.summary,
                download_links=res.download_links or self._cur_item.download_links,
            )
            self._render_watch_meta(self._cur_item)

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _on_player_prefs_changed(self, prefs: dict) -> None:
        if getattr(self, "_shut", False):
            return
        key = self._cur_item.key if self._cur_item is not None else "_global_"
        self._pending_prefs = (key, dict(prefs or {}))
        self._prefs_save_timer.start()

    def _flush_pending_prefs(self) -> None:
        tmr = getattr(self, "_prefs_save_timer", None)
        if tmr is not None and tmr.isActive():
            tmr.stop()
        pending, self._pending_prefs = getattr(self, "_pending_prefs", None), None
        if pending is None:
            return
        key, prefs = pending
        try:
            self._store.save_series_prefs(
                key,
                skip_intro_sec=int(prefs.get("skip_intro_sec", 0)),
                skip_outro_sec=int(prefs.get("skip_outro_sec", 0)),
                playback_rate=float(prefs.get("playback_rate", 1.0)),
                aspect_mode=str(prefs.get("aspect_mode", "fit")),
                volume=int(prefs.get("volume", 85)),
                muted=bool(prefs.get("muted", False)),
            )
            self._store.save_series_prefs(
                "_global_",
                playback_rate=float(prefs.get("playback_rate", 1.0)),
                aspect_mode=str(prefs.get("aspect_mode", "fit")),
                volume=int(prefs.get("volume", 85)),
                muted=bool(prefs.get("muted", False)),
            )
        except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError) as exc:
            _log.debug("flush pending series prefs failed for %s: %s", key, exc)

    def _format_route_label(self, rt: PlayRoute) -> str:
        # Clean consumer-friendly label without raw internal codec/m3u8 suffixes
        clean_name = (rt.source_name or rt.name).split("（")[0].strip()
        if not clean_name:
            clean_name = rt.name
        bits = [clean_name]
        if rt.quality:
            bits.append(rt.quality)
        lat_ms = int(getattr(rt, "latency_ms", 0) or 0)
        if lat_ms > 0:
            bits.append(f"{lat_ms}ms")
        return f"{' · '.join(bits)}（{len(rt.episodes)} 集）"

    def _local_cache_path(self, item: CinemaItem, ep: PlayEpisode) -> Path:
        from ...core.live_ffmpeg_bridge import make_cinema_cache_path

        out_dir = ""
        if self._host is not None and hasattr(self._host, "s"):
            out_dir = str(getattr(self._host.s, "out_dir", "") or "")
        return make_cinema_cache_path(out_dir, item.title, ep.name)

    def _scan_dir_cached(
        self,
        directory: Path,
        *,
        force_refresh: bool = False,
    ) -> dict[str, tuple[Path, int, bool]]:
        """Cache ``os.scandir`` snapshots keyed by directory path + mtime_ns + TTL."""
        dir_key = os.path.normcase(os.path.abspath(str(directory)))
        try:
            dir_mtime_ns = os.stat(directory).st_mtime_ns
        except OSError:
            self._scandir_cache.pop(dir_key, None)
            return {}
        now = time.monotonic()
        if not force_refresh:
            hit = self._scandir_cache.get(dir_key)
            if hit is not None and hit[1] == dir_mtime_ns and (now - hit[0]) < _SCANDIR_CACHE_TTL_S:
                return hit[2]
        entries: dict[str, tuple[Path, int, bool]] = {}
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    try:
                        is_f = entry.is_file()
                        sz = entry.stat().st_size if is_f else 0
                    except OSError:
                        continue
                    entries[entry.name.lower()] = (Path(entry.path), sz, is_f)
        except OSError:
            entries = {}
        if len(self._scandir_cache) >= 64:
            self._scandir_cache.clear()
        self._scandir_cache[dir_key] = (now, dir_mtime_ns, entries)
        return entries

    def _invalidate_scandir_cache(self, directory: Path | None = None) -> None:
        if directory is None:
            self._scandir_cache.clear()
            return
        dir_key = os.path.normcase(os.path.abspath(str(directory)))
        self._scandir_cache.pop(dir_key, None)

    def _scan_local_subtitles_cached(self, media_or_dir: str | Path, *, title_hint: str = "") -> list[Path]:
        """Scan local sidecar subtitle files using cached ``os.scandir`` directory snapshots."""
        target = Path(media_or_dir)
        target_parent = target.parent
        parent_entries = self._scan_dir_cached(target_parent) if target_parent != target else {}
        target_hit = parent_entries.get(target.name.lower())
        if target_hit is not None and target_hit[2]:
            base_dir = target_parent
            stem = target.stem.lower()
        elif target_hit is not None and not target_hit[2]:
            base_dir = target
            stem = str(title_hint or "").strip().lower()
        elif target.is_dir():
            base_dir = target
            stem = str(title_hint or "").strip().lower()
        elif target.is_file():
            base_dir = target_parent
            stem = target.stem.lower()
        else:
            return []

        hint_norm = _SUBTITLE_HINT_RE.sub("", str(title_hint or stem).lower())
        base_entries = self._scan_dir_cached(base_dir)
        search_folders: list[tuple[Path, dict[str, tuple[Path, int, bool]]]] = [(base_dir, base_entries)]
        for sub_name in _SUBTITLE_SUBDIRS:
            sub_hit = base_entries.get(sub_name.lower())
            if sub_hit is not None and not sub_hit[2]:
                sub_dir = sub_hit[0]
                search_folders.append((sub_dir, self._scan_dir_cached(sub_dir)))

        candidates: list[tuple[tuple[int, int, str], Path]] = []
        seen_paths: set[str] = set()
        supported_exts = _resolve_lazy_export("SUPPORTED_SUBTITLE_EXTS")
        for _folder, folder_entries in search_folders:
            for low_name, (entry_path, _sz, is_f) in folder_entries.items():
                if not is_f or entry_path.suffix.lower() not in supported_exts:
                    continue
                norm_p = os.path.normcase(os.path.abspath(str(entry_path)))
                if norm_p in seen_paths:
                    continue
                seen_paths.add(norm_p)
                low_stem = entry_path.stem.lower()
                compact_stem = _SUBTITLE_HINT_RE.sub("", low_stem)
                if stem and (low_stem == stem or low_stem.startswith(stem + ".")):
                    match_rank = 0
                elif hint_norm and len(hint_norm) >= 2 and hint_norm in compact_stem:
                    match_rank = 1
                elif not stem and not hint_norm:
                    match_rank = 2
                else:
                    continue

                if any(tag in low_stem for tag in ("zh", "chs", "chi", "zho", "cn", "sc", "简", "中")):
                    lang_rank = 0
                elif any(tag in low_stem for tag in ("cht", "tc", "tw", "hk", "繁")):
                    lang_rank = 1
                elif any(tag in low_stem for tag in ("en", "eng")):
                    lang_rank = 2
                else:
                    lang_rank = 3
                candidates.append(((match_rank, lang_rank, low_name), entry_path))

        candidates.sort(key=lambda row: row[0])
        return [p for _rk, p in candidates]

    def _has_local_cache(self, item: CinemaItem, ep: PlayEpisode) -> Path | None:
        fp = self._local_cache_path(item, ep)
        entries = self._scan_dir_cached(fp.parent)
        hit = entries.get(fp.name.lower())
        if hit is not None and hit[2] and hit[1] > 256 * 1024:
            return fp
        return None

    def delete_episode_cache(
        self,
        item: CinemaItem | None = None,
        ep: PlayEpisode | None = None,
        *,
        silent: bool = False,
    ) -> bool:
        """Delete a cached episode MP4 (and any leftover .mp4.part) from local disk."""
        target_item = item if item is not None else self._cur_item
        target_ep = ep if ep is not None else self._current_episode_obj()
        if target_item is None or target_ep is None:
            return False
        out_path = self._local_cache_path(target_item, target_ep)
        part_path = out_path.with_suffix(".mp4.part")
        removed = False
        for fp in (out_path, part_path):
            try:
                if fp.exists():
                    fp.unlink()
                    if fp == out_path:
                        removed = True
            except OSError:
                pass
        self._invalidate_scandir_cache(out_path.parent)
        if (
            self._cur_item is not None
            and self._cur_item.key == target_item.key
            and 0 <= self._cur_route_idx < len(self._cur_item.routes)
        ):
            self._render_episode_buttons(self._cur_item.routes[self._cur_route_idx], active_idx=self._cur_ep_idx)
        if not silent:
            self._flash_toast(f"已删除本地缓存：{target_ep.name}" if removed else "本集暂无本地缓存")
        return removed

    def cancel_active_episode_cache(self) -> None:
        """Cancel in-flight episode cache without touching any existing cached MP4."""
        for ev in list(self._cache_cancel_events):
            ev.set()
        for rec in list(self._cache_recorders):
            _stop_cache_recorder(rec)

    def recache_current_episode_local(self) -> None:
        """Atomically re-cache the current episode from upstream without pre-deleting existing MP4."""
        item = self._cur_item
        ep = self._current_episode_obj()
        if item is None or ep is None:
            self._flash_toast("选择剧集后可重新缓存")
            return
        self._cache_current_episode_local(force=True)

    def _open_local_cache_menu(self, pos: QPoint) -> None:
        item = self._cur_item
        ep = self._current_episode_obj()
        if item is None or ep is None:
            return
        existing = self._has_local_cache(item, ep)
        menu = QMenu(self)
        try:
            if existing is not None:
                menu.addAction("重新缓存本集").triggered.connect(self.recache_current_episode_local)
                menu.addAction("删除本集本地缓存").triggered.connect(lambda _c=False: self.delete_episode_cache())
            else:
                menu.addAction("缓存本集到本地 MP4").triggered.connect(lambda _c=False: self._cache_current_episode_local())
            menu.exec(self.local_cache_btn.mapToGlobal(pos))
        finally:
            menu.hide()
            menu.deleteLater()

    def _open_episode_button_menu(self, btn: QPushButton, ep_idx: int, pos: QPoint) -> None:
        item = self._cur_item
        if item is None or not (0 <= self._cur_route_idx < len(item.routes)):
            return
        eps = item.routes[self._cur_route_idx].episodes
        if not (0 <= ep_idx < len(eps)):
            return
        ep = eps[ep_idx]
        existing = self._has_local_cache(item, ep)
        if existing is None:
            return
        menu = QMenu(self)
        try:
            menu.addAction(f"重新缓存「{ep.name}」").triggered.connect(
                lambda _c=False, it=item, ei=ep_idx: self._cache_episode_local(
                    it, self._cur_route_idx, ei, force=True
                )
            )
            menu.addAction(f"删除「{ep.name}」本地缓存").triggered.connect(
                lambda _c=False, it=item, e=ep: self.delete_episode_cache(it, e)
            )
            menu.exec(btn.mapToGlobal(pos))
        finally:
            menu.hide()
            menu.deleteLater()

    def _cache_current_episode_local(self, _checked: bool = False, *, force: bool = False) -> None:
        item = self._cur_item
        if item is None:
            self._flash_toast("选择剧集后可缓存")
            return
        self._cache_episode_local(item, self._cur_route_idx, self._cur_ep_idx, force=force)

    def _cache_episode_local(
        self,
        item: CinemaItem,
        route_idx: int,
        ep_idx: int,
        *,
        force: bool = False,
    ) -> None:
        if not self.local_cache_btn.isEnabled():
            self._flash_toast("当前已有缓存任务进行中")
            return
        if item is None or not (0 <= route_idx < len(item.routes)):
            self._flash_toast("选择剧集后可缓存")
            return
        route = item.routes[route_idx]
        if not (0 <= ep_idx < len(route.episodes)):
            self._flash_toast("选择剧集后可缓存")
            return
        ep = route.episodes[ep_idx]
        if not ep.url:
            self._flash_toast("选择剧集后可缓存")
            return
        existing = self._has_local_cache(item, ep)
        if existing is not None and not force:
            self._flash_toast(f"本集已在本地缓存：{existing.name}（右键按钮可重新缓存）")
            return

        out_path = self._local_cache_path(item, ep)
        part_path = out_path.with_suffix(".mp4.part")
        src = next((s for s in self._sources if s.id == route.source_id), None)
        hdrs = dict(src.headers) if src is not None and src.headers else None
        proxy_addr = self._proxy_addr()
        dedicated_proxy_url = ""
        pinned = False
        try:
            dedicated_proxy_url = self.player._proxy.register_stream(
                ep.url,
                headers=hdrs,
                proxy=proxy_addr,
                filter_ads=getattr(self.player, "_filter_ads", True),
                ad_strip=getattr(self.player, "_filter_ads", True),
                clear_seg_cache=False,
                public_only=False,
            )
            if hasattr(self.player._proxy, "pin_stream"):
                pinned = True
                self.player._proxy.pin_stream(dedicated_proxy_url)
            self._cache_proxy_urls.add(dedicated_proxy_url)
        except Exception as exc:
            if dedicated_proxy_url:
                self._cache_proxy_urls.discard(dedicated_proxy_url)
                _release_cache_proxy_url(getattr(self.player, "_proxy", None), dedicated_proxy_url, unpin=pinned)
            self._flash_toast(f"本地缓存初始化失败：{exc}")
            return

        cancel_ev = threading.Event()
        self._cache_cancel_events.add(cancel_ev)
        self.local_cache_btn.setEnabled(False)
        self.local_cache_btn.setText("缓存中…")
        self.cancel_cache_btn.setEnabled(True)
        self.cancel_cache_btn.show()
        if not self._fs_drawer_open:
            self._set_drawer_open(True)
        if self.isVisible() and not self._is_player_window_active():
            self.show_player_window(activate=False)
        self._flash_toast(f"正在缓存《{item.title} · {ep.name}》…")

        def _stop_rec(recorder, *, is_cancel: bool) -> tuple[Path, int, float]:
            try:
                return recorder.stop(cancel=is_cancel)
            except TypeError:
                return recorder.stop()

        def _work(stop):
            from ...core.live_ffmpeg_bridge import LiveMP4Recorder

            rec = None
            reason = ""
            try:
                try:
                    part_path.unlink(missing_ok=True)
                except OSError:
                    pass
                rec = LiveMP4Recorder(dedicated_proxy_url, part_path)
                self._cache_recorders.add(rec)
                timeout_s = float(_CACHE_TIMEOUT_SECONDS)
                rec.start()
                deadline = time.monotonic() + max(0.0, timeout_s)
                if timeout_s <= 0:
                    reason = "timeout"
                    _stop_rec(rec, is_cancel=True)
                while rec.active:
                    if cancel_ev.is_set() or stop() or getattr(self, "_shut", False):
                        reason = "cancel"
                        _stop_rec(rec, is_cancel=True)
                        break
                    if time.monotonic() >= deadline:
                        reason = "timeout"
                        _stop_rec(rec, is_cancel=True)
                        break
                    time.sleep(0.05)
                _p, size, dur = _stop_rec(rec, is_cancel=bool(reason))
                rc = getattr(rec, "returncode", None)
                if not reason and (cancel_ev.is_set() or stop() or getattr(self, "_shut", False)):
                    reason = "cancel"
                elif not reason and timeout_s <= 0:
                    reason = "timeout"
                if reason or rc != 0 or size <= 256 * 1024:
                    try:
                        part_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return (out_path, 0, dur, reason or "incomplete", rc)
                verify_fn = getattr(rec, "verify_output", None)
                if callable(verify_fn):
                    probe = verify_fn()
                    if not getattr(probe, "ok", False):
                        try:
                            part_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        return (out_path, 0, dur, f"corrupt:{getattr(probe, 'error', 'invalid')}", rc)
                os.replace(part_path, out_path)
                self._invalidate_scandir_cache(out_path.parent)
                return (out_path, size, dur, "", rc)
            except BaseException:
                if rec is not None:
                    _stop_cache_recorder(rec)
                try:
                    part_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            finally:
                self._cache_cancel_events.discard(cancel_ev)
                if rec is not None:
                    self._cache_recorders.discard(rec)
                self._cache_proxy_urls.discard(dedicated_proxy_url)
                _release_cache_proxy_url(getattr(self.player, "_proxy", None), dedicated_proxy_url, unpin=True)

        w = FnWorker(_work, abandon=True)
        self._active_workers.append(w)

        def _done(res, err, wk=w, key=item.key, cache_dir=out_path.parent):
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self):
                return
            self._invalidate_scandir_cache(cache_dir)
            self.cancel_cache_btn.hide()
            self.cancel_cache_btn.setEnabled(False)
            self.local_cache_btn.setEnabled(True)
            self.local_cache_btn.setText("缓存本集")
            if (
                self._cur_item is not None
                and self._cur_item.key == key
                and 0 <= self._cur_route_idx < len(self._cur_item.routes)
            ):
                self._render_episode_buttons(
                    self._cur_item.routes[self._cur_route_idx],
                    active_idx=self._cur_ep_idx,
                )
            if err or not res:
                self._flash_toast(f"本地缓存失败：{err or '未知错误'}")
                return
            path, size, _dur, fail_reason, _rc = res
            if size > 256 * 1024 and not fail_reason:
                self._flash_toast(f"已缓存到本地（{size / (1024 * 1024):.1f} MB）：{path.name}")
            elif fail_reason == "cancel":
                self._flash_toast("本地缓存已取消")
            elif fail_reason == "timeout":
                self._flash_toast("本地缓存超时，请稍后重试")
            else:
                self._flash_toast("本地缓存未生成完整可播文件，请重试")

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _render_watch_meta(self, item: CinemaItem) -> None:
        if hasattr(self, "_player_win") and self._player_win is not None:
            self._player_win.set_title(item.title)
        else:
            self.watch_title_lbl.setText(item.title)
        self._sync_watch_placeholder()
        bits = [b for b in (item.year, item.area, item.category, item.remarks) if b]
        lines = [" · ".join(bits) if bits else item.source_name]
        if item.director:
            lines.append(f"导演：{item.director}")
        if item.actor:
            lines.append(f"主演：{item.actor[:80]}")
        self.meta_lbl.setText("\n".join(lines))
        self.summary_box.setPlainText(item.summary or "（暂无简介）")
        in_wl = self._store.is_in_watchlist(item.key)
        self.watchlist_btn.setText("已在追剧单" if in_wl else "加入追剧单")
        self.send_pan_btn.setVisible(bool(item.download_links))
        if item.download_links:
            self.send_pan_btn.setText(f"网盘原盘下载 ({len(item.download_links)})")
        # Apply per-series remembered skip intro/outro & playback rate
        if _qt_valid(self.player):
            try:
                prefs = self._store.get_series_prefs(item.key)
                if prefs and hasattr(self.player, "apply_prefs"):
                    self.player.apply_prefs(prefs)
            except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError) as exc:
                _log.debug("apply_prefs failed for %s: %s", item.key, exc)
        self._enrich_watch_meta_async(item)

    def _enrich_watch_meta_async(self, item: CinemaItem) -> None:
        import os
        from ...core.cinema_metadata import fetch_open_cinema_metadata, normalize_meta_title

        title_key = normalize_meta_title(item.title)
        if not title_key or item.source_id == "direct":
            return
        pgen = self._play_gen

        def _apply_meta(meta: dict, g: int = pgen) -> None:
            if not self._can_auto_play_watch(g, item.key):
                return
            rating = str(meta.get("rating") or "").strip()
            summary = str(meta.get("summary") or "").strip()
            if rating and f"★ {rating}" not in self.meta_lbl.text():
                self.meta_lbl.setText(f"★ {rating}  ·  {self.meta_lbl.text()}")
            if summary and (not item.summary or self.summary_box.toPlainText().strip() == "（暂无简介）"):
                self.summary_box.setPlainText(summary)

        cached = self._store.get_cached_metadata(title_key)
        if cached is not None:
            _apply_meta(cached)
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        proxy = self._proxy_addr()
        w = FnWorker(
            lambda _stop: fetch_open_cinema_metadata(item.title, year=item.year, proxy=proxy, timeout=3.5),
            abandon=True,
        )
        self._active_workers.append(w)
        self._playback_workers.append(w)

        def _done(res, err, wk=w, g=pgen):
            if wk in self._playback_workers:
                self._playback_workers.remove(wk)
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or err or res is None:
                return
            try:
                self._store.save_cached_metadata(
                    title_key,
                    rating=res.rating,
                    poster_url=res.poster_url,
                    summary=res.summary,
                    director=res.director,
                    actor=res.actor,
                )
                if res.rating:
                    update_rating_cache(item.title, res.rating, year=item.year)
                    stale_keys = [k for k in self._rating_mem_cache if k[0] == item.title]
                    for sk in stale_keys:
                        self._rating_mem_cache.pop(sk, None)
                    self._schedule_grid_repaint(item_key=item.key)
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                _log.debug("save_cached_metadata failed for %s: %s", title_key, exc)
            _apply_meta(
                {
                    "rating": res.rating,
                    "summary": res.summary,
                },
                g=g,
            )

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _lookup_history_for_item(self, item: CinemaItem | None) -> WatchHistoryEntry | None:
        if item is None:
            return None
        finder = getattr(self._store, "find_progress", None)
        if callable(finder):
            try:
                return finder(
                    item.key,
                    title=item.title,
                    year=item.year,
                    vod_id=item.vod_id,
                    source_id=item.source_id,
                )
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError) as exc:
                _log.debug("find_progress failed for %s: %s", item.key, exc)
        return self._store.get_progress(item.key)

    @staticmethod
    def _pick_lowest_ewma_route_index(routes: Sequence[PlayRoute]) -> int:
        best_idx = 0
        best_key: tuple[int, int, int] | None = None
        latency_fn = _resolve_lazy_export("get_source_latency_ms")
        for idx, rt in enumerate(routes):
            if not rt.episodes:
                continue
            ewma = latency_fn(rt.source_id) if rt.source_id else 0
            lat = ewma if ewma > 0 else int(getattr(rt, "latency_ms", 0) or 0)
            key = (0, lat, idx) if lat > 0 else (1, 0, idx)
            if best_key is None or key < best_key:
                best_key = key
                best_idx = idx
        return best_idx

    def _populate_routes(
        self,
        item: CinemaItem,
        *,
        auto_play: bool = True,
        resume_entry: WatchHistoryEntry | None = None,
        skip_cross_match: bool = False,
    ) -> None:
        self.route_combo.blockSignals(True)
        self.route_combo.clear()
        for rt in item.routes:
            self.route_combo.addItem(self._format_route_label(rt))
        self.route_combo.blockSignals(False)

        if not item.playable:
            self._clear_episodes()
            self.ep_hint_lbl.setText("暂无可播线路")
            self._sync_route_pill()
            self.player.show_friendly_error(
                f"暂未匹配到《{item.title}》的免登直连线路",
                "内置片源均不可用，可全源换词检索或搜索 4K 网盘原盘",
                no_routes=True,
            )
            self._flash_toast(f"《{item.title}》暂无直连线路，可尝试「全源换词检索」或「搜 4K 网盘原盘」")
            return

        self._failed_routes_by_ep.clear()
        self._manual_switched_routes_by_ep.clear()
        self._cross_matched_by_ep.clear()
        hist = resume_entry or self._lookup_history_for_item(item)
        if hist is not None and self._active_resume_entry is None:
            self._active_resume_entry = hist
        r_idx = self._pick_lowest_ewma_route_index(item.routes)
        e_idx = 0
        resume_ms = 0
        if hist is not None:
            for idx, rt in enumerate(item.routes):
                if rt.name == hist.route_name and rt.episodes:
                    r_idx = idx
                    break
            eps = item.routes[r_idx].episodes
            if hist.episode_name:
                e_idx = match_episode_index(
                    eps,
                    PlayEpisode(hist.episode_name, hist.episode_url, hist.episode_index),
                    hist.episode_index if 0 <= hist.episode_index < len(eps) else 0,
                )
                resume_ms = max(0, int(hist.position_ms or 0))
            elif 0 <= hist.episode_index < len(eps):
                e_idx = hist.episode_index
                resume_ms = max(0, int(hist.position_ms or 0))
            elif resume_entry is not None or len(eps) == 1:
                e_idx = 0
                resume_ms = max(0, int(hist.position_ms or 0))
            # Smart >95% watched auto-advance: if previous episode was finished, start next episode from 00:00!
            if hist.duration_ms > 60_000 and resume_ms >= int(hist.duration_ms * 0.95):
                nxt_e = self._next_episode_index_on_route(item.routes[r_idx], e_idx)
                if nxt_e is not None:
                    e_idx = nxt_e
                    resume_ms = 0
                    self._flash_toast(f"上一集已看完，自动从下一集「{eps[e_idx].name}」起播")

        self._cur_route_idx = r_idx
        self._cur_ep_idx = e_idx
        self._ep_chunk_idx = self._ep_chunk_for(item.routes[r_idx], e_idx)
        self.route_combo.blockSignals(True)
        self.route_combo.setCurrentIndex(r_idx)
        self.route_combo.blockSignals(False)
        self._render_episode_buttons(item.routes[r_idx], active_idx=e_idx)
        self._sync_route_pill()
        pgen = self._play_gen
        if auto_play and item.routes[r_idx].episodes and self._can_auto_play_watch(pgen, item.key):
            # Optimistically start lowest-EWMA route immediately without blocking preflight probes;
            # player error callbacks handle automatic failover to remaining healthy routes.
            self._start_episode(r_idx, e_idx, resume_ms=resume_ms, preflight=False)
            # Silently populate additional backup 1080P routes in background when <3 routes exist
            if not skip_cross_match and len(item.routes) < 3 and item.source_id != "direct":
                self._cross_match_current(silent=True)

    def _clear_layout_widgets(self, layout) -> None:
        while layout.count():
            it = layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
                continue
            sub_lay = it.layout()
            if sub_lay is not None:
                self._clear_layout_widgets(sub_lay)

    def _clear_episodes(self) -> None:
        self._active_ep_btn = None
        if _qt_valid(getattr(self, "_ep_filter_timer", None)):
            self._ep_filter_timer.stop()
        self._clear_layout_widgets(self._ep_flow)
        self._clear_layout_widgets(self._ep_chunk_flow)
        if hasattr(self, "_ep_holder"):
            self._ep_holder.setMinimumHeight(0)
        self._ep_chunk_bar.hide()
        self.ep_filter_edit.hide()

    def _scroll_active_episode_into_view(self) -> bool:
        if getattr(self, "_shut", False):
            return False
        btn = getattr(self, "_active_ep_btn", None)
        scroll = getattr(self, "_ep_scroll", None)
        if btn is None or scroll is None:
            return False
        try:
            holder = getattr(self, "_ep_holder", None)
            if holder is not None:
                vp = scroll.viewport()
                vp_w = vp.width() if (vp is not None and vp.width() > 0) else scroll.width()
                if vp_w > 0 and holder.layout() is not None:
                    holder.layout().activate()
                    want_h = holder.layout().heightForWidth(vp_w)
                    if want_h > 0:
                        holder.setMinimumHeight(want_h)
                        vp_h = vp.height() if vp is not None else 0
                        holder.resize(vp_w, max(vp_h, want_h))
                        holder.layout().activate()
            scroll.ensureWidgetVisible(btn, 12, 24)
            return True
        except RuntimeError:
            self._active_ep_btn = None
            return False

    def _toggle_ep_order(self) -> None:
        self._ep_reversed = not self._ep_reversed
        self.ep_sort_btn.setText("倒序" if self._ep_reversed else "正序")
        if self._cur_item and 0 <= self._cur_route_idx < len(self._cur_item.routes):
            self._ep_chunk_idx = self._ep_chunk_for(self._cur_item.routes[self._cur_route_idx], self._cur_ep_idx)
            self._render_episode_buttons(self._cur_item.routes[self._cur_route_idx], active_idx=self._cur_ep_idx)

    def _on_ep_filter_changed(self, text: str) -> None:
        self._pending_ep_filter_text = text.strip().lower()
        if _qt_valid(self._ep_filter_timer):
            self._ep_filter_timer.start(_EP_FILTER_DEBOUNCE_MS)
        else:
            self._apply_ep_filter_debounced()

    def _apply_ep_filter_debounced(self) -> None:
        if getattr(self, "_shut", False):
            return
        self._ep_filter_text = self._pending_ep_filter_text
        if self._cur_item and 0 <= self._cur_route_idx < len(self._cur_item.routes):
            route = self._cur_item.routes[self._cur_route_idx]
            if len(route.episodes) > 20:
                self._render_episode_buttons(route, active_idx=self._cur_ep_idx)

    def _flush_ep_filter_now(self) -> None:
        if _qt_valid(self._ep_filter_timer):
            self._ep_filter_timer.stop()
        self._pending_ep_filter_text = self.ep_filter_edit.text().strip().lower()
        self._apply_ep_filter_debounced()

    def _select_ep_chunk(self, chunk_idx: int) -> None:
        self._ep_chunk_idx = max(0, int(chunk_idx))
        if self._cur_item and 0 <= self._cur_route_idx < len(self._cur_item.routes):
            self._render_episode_buttons(self._cur_item.routes[self._cur_route_idx], active_idx=self._cur_ep_idx)

    def _ep_chunk_for(self, route: PlayRoute, ep_idx: int) -> int:
        """Chunk (page) holding ``ep_idx`` in the current display order."""
        total = len(route.episodes)
        if total <= 0:
            return 0
        pos = max(0, min(total - 1, int(ep_idx)))
        if self._ep_reversed:
            pos = total - 1 - pos
        return pos // _EP_CHUNK_SIZE

    def _render_episode_buttons(self, route: PlayRoute, *, active_idx: int) -> None:
        self._active_ep_btn = None
        self._clear_layout_widgets(self._ep_flow)
        self._clear_layout_widgets(self._ep_chunk_flow)
        if hasattr(self, "_ep_holder"):
            self._ep_holder.setMinimumHeight(0)
        total = len(route.episodes)
        self.ep_hint_lbl.setText(f"选集（共 {total} 集）")
        self.ep_filter_edit.setVisible(total > 20)

        ordered = list(enumerate(route.episodes))
        if self._ep_reversed:
            ordered.reverse()

        # The filter box is hidden for short routes; a stale query must not empty their list.
        flt = self._ep_filter_text if total > 20 else ""
        if flt:
            ordered = [(i, ep) for i, ep in ordered if flt in ep.name.lower() or flt == str(i + 1)]
            self._ep_chunk_bar.hide()
            visible_pairs = ordered[:120]
        elif len(ordered) > _EP_CHUNK_SIZE:
            n_chunks = (len(ordered) + _EP_CHUNK_SIZE - 1) // _EP_CHUNK_SIZE
            self._ep_chunk_idx = max(0, min(n_chunks - 1, self._ep_chunk_idx))
            for ci in range(n_chunks):
                s0 = ordered[ci * _EP_CHUNK_SIZE][0] + 1
                s1 = ordered[min(len(ordered), (ci + 1) * _EP_CHUNK_SIZE) - 1][0] + 1
                cb = QPushButton(f"{s0}-{s1}", self._ep_chunk_bar)
                cb.setProperty("pill", True)
                cb.setCheckable(True)
                cb.setChecked(ci == self._ep_chunk_idx)
                cb.setFixedHeight(24)
                cb.setCursor(Qt.PointingHandCursor)
                cb.clicked.connect(lambda _c=False, c_i=ci: self._select_ep_chunk(c_i))
                self._ep_chunk_flow.addWidget(cb)
                cb.show()
            self._ep_chunk_bar.show()
            start = self._ep_chunk_idx * _EP_CHUNK_SIZE
            visible_pairs = ordered[start : start + _EP_CHUNK_SIZE]
        else:
            self._ep_chunk_bar.hide()
            visible_pairs = ordered

        for idx, ep in visible_pairs:
            cached_fp = self._has_local_cache(self._cur_item, ep) if self._cur_item is not None else None
            label = ("✓ " if cached_fp is not None else "") + ep.name[:11]
            btn = QPushButton(label, self._ep_holder)
            is_active = idx == active_idx
            btn.setProperty("tier", "primary" if is_active else "ghost")
            btn.setProperty("pill", True)
            if is_active:
                btn.setObjectName("cinemaActiveEpBtn")
                self._active_ep_btn = btn
            btn.setMinimumWidth(68)
            btn.setFixedHeight(30)
            btn.setCursor(Qt.PointingHandCursor)
            if len(ep.name) > 12:
                btn.setToolTip(ep.name[:20])
            if cached_fp is not None:
                btn.setContextMenuPolicy(Qt.CustomContextMenu)
                btn.customContextMenuRequested.connect(
                    lambda p, b=btn, ei=idx: self._open_episode_button_menu(b, ei, p)
                )
            btn.clicked.connect(lambda _c=False, ei=idx: self._start_episode(self._cur_route_idx, ei, resume_ms=0))
            self._ep_flow.addWidget(btn)
            btn.show()
        if hasattr(self, "_ep_holder"):
            self._ep_holder.updateGeometry()
        if self._active_ep_btn is not None:
            if hasattr(self, "_ep_scroll") and self._ep_scroll.isVisible():
                self._scroll_active_episode_into_view()
            QTimer.singleShot(0, self, self._scroll_active_episode_into_view)

    def _sync_active_pip_title(self, title: str) -> None:
        if not title:
            return
        try:
            win = self.window()
        except RuntimeError:
            return
        pip = getattr(win, "_pip_window", None) if (win is not None and win is not self) else None
        if pip is not None and getattr(pip, "is_active", False) and getattr(pip, "owner_workspace", "") == "cinema":
            fn = getattr(pip, "set_title", None) or getattr(pip, "update_title", None)
            if callable(fn):
                fn(title)

    def nudge_subtitle_offset(self, delta_ms: int) -> int:
        """Fine-tune mounted subtitle timeline sync by ``delta_ms`` (e.g. ``-500`` or ``+500`` ms)."""
        new_off = self.player.adjust_subtitle_offset(int(delta_ms))
        if hasattr(self, "sub_offset_lbl"):
            self.sub_offset_lbl.setText(f"{new_off / 1000.0:+.1f}s" if new_off else "0.0s")
        return new_off

    def auto_mount_subtitles_for_current(
        self,
        *,
        allow_online: bool = True,
        allow_in_tests: bool = False,
        session=None,
    ) -> bool:
        """Scan local sidecar `.srt/.ass/.vtt` first, then search & mount keyless open subtitles."""
        item = self._cur_item
        ep = self._current_episode_obj()
        if item is None:
            self._flash_toast("选择影片后可匹配字幕")
            return False

        # 1. Local sidecar subtitle scan via cached os.scandir snapshots (cached MP4 folder + cinema_subtitles)
        local_candidates: list[Path] = []
        if ep is not None:
            cached_fp = self._has_local_cache(item, ep)
            if cached_fp is not None:
                local_candidates.extend(self._scan_local_subtitles_cached(cached_fp, title_hint=item.title))
            elif str(ep.url or "").startswith("file:"):
                lf = QUrl(ep.url).toLocalFile()
                if lf:
                    local_candidates.extend(self._scan_local_subtitles_cached(lf, title_hint=item.title))
        sub_cache_dir = self._base_dir / "cinema_subtitles"
        local_candidates.extend(self._scan_local_subtitles_cached(sub_cache_dir, title_hint=item.title))

        if local_candidates:
            if self.player.load_subtitle_file(str(local_candidates[0])):
                if hasattr(self, "sub_offset_lbl"):
                    self.sub_offset_lbl.setText("0.0s")
                return True

        # 2. Keyless multi-source open subtitle search & atomic cached download
        if not allow_online:
            return False
        eff_sess = session if session is not None else self._subtitle_session
        in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST")) or ("pytest" in sys.modules)
        if in_pytest and not allow_in_tests and eff_sess is None:
            return False

        self._cancel_auto_sub_worker()
        query = self.build_4k_search_title(item)
        if not query:
            return False
        proxy = self._proxy_addr()
        pgen = self._play_gen
        orig_key = item.key
        if hasattr(self, "auto_sub_btn"):
            self.auto_sub_btn.setEnabled(False)
            self.auto_sub_btn.setText("匹配中…")

        def _fetch_sub(_stop):
            hits = _resolve_lazy_export("search_online_subtitles")(query, proxy=proxy, session=eff_sess, limit=6)
            if not hits:
                return ([], None, None)
            top = hits[0]
            track = _resolve_lazy_export("download_online_subtitle")(
                top.download_url,
                fmt=top.format,
                source_name=top.title,
                proxy=proxy,
                session=eff_sess,
                cache_dir=sub_cache_dir,
            )
            return (hits, top, track)

        sub_wk = FnWorker(_fetch_sub, abandon=True)
        self._auto_sub_worker = sub_wk
        self._active_workers.append(sub_wk)

        def _done(res, err, wk=sub_wk, g=pgen, key=orig_key):
            if self._auto_sub_worker is wk:
                self._auto_sub_worker = None
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self):
                return
            if hasattr(self, "auto_sub_btn"):
                self.auto_sub_btn.setEnabled(True)
                self.auto_sub_btn.setText("匹配字幕")
            if not self._can_auto_play_watch(g, key):
                return
            if err or not res:
                self._flash_toast("暂未匹配到公开字幕，可加载本地字幕")
                return
            hits, top, track = res
            if not hits or top is None or track is None:
                self._flash_toast("暂未匹配到公开字幕，可加载本地字幕")
                return
            ext_tuples = [(h.language, f"{h.language} · {h.title}", h.download_url) for h in hits]
            self.player.set_external_subtitles(
                ext_tuples,
                fetcher=lambda u, source_name="", proxy=proxy: _resolve_lazy_export("download_online_subtitle")(
                    u,
                    source_name=source_name,
                    proxy=proxy,
                    session=eff_sess,
                    cache_dir=sub_cache_dir,
                ),
                proxy=proxy,
            )
            self.player.set_subtitle_track(track, top.title)
            if hasattr(self, "sub_offset_lbl"):
                self.sub_offset_lbl.setText("0.0s")

        QObject.connect(sub_wk, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        sub_wk.start()
        return True

    def _after_episode_started(
        self,
        item: CinemaItem,
        ep: PlayEpisode,
        *,
        preserve_sub_offset: bool = False,
    ) -> None:
        if hasattr(self, "sub_offset_lbl") and not preserve_sub_offset:
            self.sub_offset_lbl.setText("0.0s")
        disp_title = f"{item.title} · {ep.name}" if ep.name else item.title
        self._sync_active_pip_title(disp_title)
        if hasattr(self.player, "is_dlna_casting") and self.player.is_dlna_casting():
            self.player.push_current_to_dlna(ep.url, disp_title)
        if getattr(self.player, "_sub_track", None) is None:
            in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST")) or ("pytest" in sys.modules)
            self.auto_mount_subtitles_for_current(
                allow_online=(not in_pytest) or (self._subtitle_session is not None),
                allow_in_tests=False,
            )

    @staticmethod
    def _episode_identity(
        item: CinemaItem | None,
        ep: PlayEpisode | None,
        fallback_idx: int = 0,
    ) -> tuple[str, str]:
        item_key = item.key if item is not None else ""
        if ep is not None:
            num = extract_episode_number(ep.name)
            if num is not None:
                return (item_key, f"num:{num}")
            norm = str(ep.name or "").strip().lower()
            if norm:
                return (item_key, f"name:{norm}")
        return (item_key, f"idx:{int(fallback_idx)}")

    def _current_episode_identity(self) -> tuple[str, str]:
        return self._episode_identity(self._cur_item, self._current_episode_obj(), self._cur_ep_idx)

    @property
    def _failed_route_indices(self) -> set[int]:
        return self._failed_routes_by_ep.setdefault(self._current_episode_identity(), set())

    @_failed_route_indices.setter
    def _failed_route_indices(self, value: set[int]) -> None:
        self._failed_routes_by_ep[self._current_episode_identity()] = set(value)

    @property
    def _auto_failover_cross_matched(self) -> bool:
        return self._current_episode_identity() in self._cross_matched_by_ep

    @_auto_failover_cross_matched.setter
    def _auto_failover_cross_matched(self, value: bool) -> None:
        key = self._current_episode_identity()
        if value:
            self._cross_matched_by_ep.add(key)
        else:
            self._cross_matched_by_ep.discard(key)

    @staticmethod
    def _next_episode_index_on_route(route: PlayRoute, cur_idx: int) -> int | None:
        return adjacent_episode_index(route.episodes, cur_idx, 1)

    @staticmethod
    def _prev_episode_index_on_route(route: PlayRoute, cur_idx: int) -> int | None:
        return adjacent_episode_index(route.episodes, cur_idx, -1)

    def _capture_player_switch_state(self) -> dict[str, object]:
        """Snapshot playback rate, paused state, and external subtitle state before switching routes."""
        state: dict[str, object] = {
            "rate_idx": None,
            "rate_val": None,
            "was_paused": False,
            "sub_track": None,
            "ext_sub_path": "",
            "sub_offset_ms": 0,
            "ext_sub_tracks": [],
            "ext_sub_cache": {},
            "active_ext_sub_idx": -1,
            "ext_sub_fetcher": None,
            "ext_sub_proxy": None,
        }
        player = self.__dict__.get("player") if getattr(self, "_watch_built", False) else None
        if not _qt_valid(player):
            return state
        rates = getattr(player, "_RATES", None)
        rate_idx = getattr(player, "_rate_idx", None)
        if isinstance(rate_idx, int) and rates and 0 <= rate_idx < len(rates):
            state["rate_idx"] = rate_idx
            state["rate_val"] = float(rates[rate_idx])
        mp = getattr(player, "_mp", None)
        if mp is not None:
            pr_fn = getattr(mp, "playbackRate", None)
            if callable(pr_fn):
                try:
                    mp_rate = float(pr_fn())
                    if mp_rate > 0:
                        state["rate_val"] = mp_rate
                except (RuntimeError, ValueError, TypeError) as exc:
                    _log.debug("read playbackRate failed: %s", exc)
            is_playing_now = False
            try:
                is_playing_now = bool(player.is_playing())
            except (RuntimeError, AttributeError) as exc:
                _log.debug("read is_playing failed: %s", exc)
            if not is_playing_now:
                pb_state = None
                pb_fn = getattr(mp, "playbackState", None)
                if callable(pb_fn):
                    try:
                        pb_state = pb_fn()
                    except RuntimeError as exc:
                        _log.debug("read playbackState failed: %s", exc)
                pb_name = getattr(pb_state, "name", "")
                if pb_name == "PausedState":
                    state["was_paused"] = True
                elif bool(getattr(player, "_user_paused_or_stopped", False)) and pb_name != "StoppedState":
                    state["was_paused"] = True
                elif bool(getattr(mp, "paused", False)):
                    state["was_paused"] = True
        state["sub_track"] = getattr(player, "_sub_track", None)
        state["ext_sub_path"] = str(getattr(player, "_ext_sub_path", "") or "")
        state["sub_offset_ms"] = int(getattr(player, "_sub_offset_ms", 0) or 0)
        state["ext_sub_tracks"] = list(getattr(player, "_ext_sub_tracks", ()) or ())
        state["ext_sub_cache"] = dict(getattr(player, "_ext_sub_cache", {}) or {})
        state["active_ext_sub_idx"] = int(getattr(player, "_active_ext_sub_idx", -1))
        state["ext_sub_fetcher"] = getattr(player, "_ext_sub_fetcher", None)
        state["ext_sub_proxy"] = getattr(player, "_ext_sub_proxy", None)
        return state

    def _restore_player_switch_state(self, state: dict[str, object]) -> None:
        """Restore playback rate, external subtitle track/offset, and paused state after route switch."""
        player = self.__dict__.get("player") if getattr(self, "_watch_built", False) else None
        if not _qt_valid(player):
            return
        rate_idx = state.get("rate_idx")
        rate_val = state.get("rate_val")
        rates = getattr(player, "_RATES", None)
        if rate_val is not None and rates:
            best_idx = min(range(len(rates)), key=lambda i: abs(float(rates[i]) - float(rate_val)))
            if (
                isinstance(rate_idx, int)
                and 0 <= rate_idx < len(rates)
                and abs(float(rates[rate_idx]) - float(rate_val)) < 1e-6
            ):
                best_idx = rate_idx
            player._rate_idx = best_idx
            rate_btn = getattr(player, "rate_btn", None)
            if _qt_valid(rate_btn):
                rate_btn.setText(f"{float(rate_val):g}x")
        mp = getattr(player, "_mp", None)
        if rate_val is not None and mp is not None and hasattr(mp, "setPlaybackRate"):
            try:
                mp.setPlaybackRate(float(rate_val))
            except (RuntimeError, ValueError, TypeError) as exc:
                _log.debug("restore playbackRate failed: %s", exc)

        ext_tracks = list(state.get("ext_sub_tracks") or ())
        sub_track = state.get("sub_track")
        ext_sub_path = str(state.get("ext_sub_path") or "")
        sub_offset_ms = int(state.get("sub_offset_ms") or 0)
        if ext_tracks:
            player._ext_sub_tracks = list(ext_tracks)
            player._ext_sub_cache = dict(state.get("ext_sub_cache") or {})
            player._ext_sub_fetcher = state.get("ext_sub_fetcher")
            player._ext_sub_proxy = state.get("ext_sub_proxy")
        if ext_sub_path:
            player._ext_sub_path = ext_sub_path
        if sub_track is not None:
            player._active_ext_sub_idx = int(state.get("active_ext_sub_idx", -1))
            player._sub_track = sub_track
            player._sub_offset_ms = sub_offset_ms
            if hasattr(sub_track, "offset_ms"):
                sub_track.offset_ms = sub_offset_ms
            upd_fn = getattr(player, "_update_subtitle_overlay", None)
            if callable(upd_fn):
                try:
                    upd_fn(player.current_position_ms())
                except (RuntimeError, AttributeError, TypeError) as exc:
                    _log.debug("restore subtitle overlay failed: %s", exc)
            if hasattr(self, "sub_offset_lbl") and _qt_valid(self.sub_offset_lbl):
                self.sub_offset_lbl.setText(f"{sub_offset_ms / 1000.0:+.1f}s" if sub_offset_ms else "0.0s")

        if state.get("was_paused"):
            pause_fn = getattr(player, "pause_if_playing", None)
            if callable(pause_fn):
                try:
                    pause_fn()
                except (RuntimeError, AttributeError) as exc:
                    _log.debug("restore pause_if_playing failed: %s", exc)
            if mp is not None and hasattr(mp, "pause"):
                try:
                    if player.is_playing():
                        mp.pause()
                except (RuntimeError, AttributeError) as exc:
                    _log.debug("restore mp.pause failed: %s", exc)
            player._user_paused_or_stopped = True
            badge = getattr(player, "state_badge", None)
            if _qt_valid(badge):
                badge.setText("已暂停")

    def _start_episode(
        self,
        route_idx: int,
        ep_idx: int,
        *,
        resume_ms: int = 0,
        preflight: bool = False,
        _from_failover: bool = False,
        preserve_state: bool = False,
    ) -> None:
        item = self._cur_item
        if (
            getattr(self, "_shut", False)
            or (not self._is_watch_active())
            or item is None
            or not (0 <= route_idx < len(item.routes))
        ):
            return
        route = item.routes[route_idx]
        if not (0 <= ep_idx < len(route.episodes)):
            return
        self._cancel_playback_workers()
        saved_state = self._capture_player_switch_state() if preserve_state else None
        ep = route.episodes[ep_idx]
        ep_id = self._episode_identity(item, ep, ep_idx)
        if not _from_failover:
            self._failed_routes_by_ep.pop(ep_id, None)
            self._manual_switched_routes_by_ep.pop(ep_id, None)
            self._cross_matched_by_ep.discard(ep_id)
        self._play_gen += 1
        self._cur_route_idx = route_idx
        self._cur_ep_idx = ep_idx
        self._last_ep_pos_key = ep_id
        self._last_ep_pos_ms = max(0, int(resume_ms or 0))
        if len(route.episodes) > _EP_CHUNK_SIZE:
            self._ep_chunk_idx = self._ep_chunk_for(route, ep_idx)
        self.route_combo.blockSignals(True)
        self.route_combo.setCurrentIndex(route_idx)
        self.route_combo.blockSignals(False)
        self._render_episode_buttons(route, active_idx=ep_idx)
        self._sync_route_pill()
        cached_fp = self._has_local_cache(item, ep)
        if cached_fp is not None:
            local_ep = replace(ep, url=cached_fp.as_uri())
            self._claim_cinema_focus()
            self.player.play_episode(item, route, local_ep, resume_ms=resume_ms, raw_url=ep.url)
            if saved_state is not None:
                self._restore_player_switch_state(saved_state)
            self._register_cinema_media_actions()
            self._hook_player_media_state()
            self._after_episode_started(
                item,
                ep,
                preserve_sub_offset=bool(saved_state and saved_state.get("sub_track") is not None),
            )
            self.player.show_osd("正在播放本地缓存")
            return
        src = next((s for s in self._sources if s.id == route.source_id), None)
        hdrs = dict(src.headers) if src is not None and src.headers else None

        # Optimistic immediate playback (preflight param kept for signature compatibility only).
        _ = preflight
        self._claim_cinema_focus()
        self.player.play_episode(item, route, ep, resume_ms=resume_ms, headers=hdrs)
        if saved_state is not None:
            self._restore_player_switch_state(saved_state)
        self._register_cinema_media_actions()
        self._hook_player_media_state()
        self._after_episode_started(
            item,
            ep,
            preserve_sub_offset=bool(saved_state and saved_state.get("sub_track") is not None),
        )

    def _current_episode_obj(self) -> PlayEpisode | None:
        if self._cur_item is None or not (0 <= self._cur_route_idx < len(self._cur_item.routes)):
            return None
        eps = self._cur_item.routes[self._cur_route_idx].episodes
        if 0 <= self._cur_ep_idx < len(eps):
            return eps[self._cur_ep_idx]
        return None

    def _on_auto_next_pill_toggled(self, checked: bool) -> None:
        if hasattr(self, "player"):
            self.player.set_auto_next(bool(checked), announce=True)

    def _sync_auto_next_pill(self, enabled: bool) -> None:
        if hasattr(self, "auto_next_btn"):
            self.auto_next_btn.blockSignals(True)
            self.auto_next_btn.setChecked(bool(enabled))
            self.auto_next_btn.blockSignals(False)

    def _search_alt_keyword_current(self) -> None:
        if self._cur_item is None or not self._cur_item.title:
            self.set_section("cinema_discover")
            return
        raw_title = self._cur_item.title.strip()
        queries = extract_search_queries(raw_title)
        short_kw = queries[-1] if queries else clean_cinema_title(raw_title)
        if not short_kw:
            short_kw = raw_title
        self.search_keyword(short_kw)

    def _effective_failover_resume_ms(self, keep_ms: int | None = None) -> int:
        candidates = [0]
        if keep_ms is not None:
            candidates.append(max(0, int(keep_ms)))
        cur_ep = self._current_episode_obj()
        cur_id = self._episode_identity(self._cur_item, cur_ep, self._cur_ep_idx)
        player_tracks_ep = False
        if hasattr(self, "player") and self.player is not None:
            player_ep = getattr(self.player, "_cur_episode", None)
            player_item = getattr(self.player, "_cur_item", self._cur_item)
            same_ep = player_ep is not None and (
                player_ep is cur_ep
                or self._episode_identity(player_item, player_ep, -1) == cur_id
            )
            if same_ep and _qt_valid(self.player):
                player_tracks_ep = True
                try:
                    candidates.append(max(0, int(self.player.current_position_ms() or 0)))
                except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    _log.debug("read current_position_ms failed: %s", exc)
                for attr in ("_last_valid_pos_ms", "_pending_seek_ms"):
                    try:
                        candidates.append(max(0, int(getattr(self.player, attr, 0) or 0)))
                    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                        _log.debug("read player %s failed: %s", attr, exc)
        if self._cur_item is not None and self._last_ep_pos_key == cur_id:
            candidates.append(max(0, int(self._last_ep_pos_ms or 0)))
        # The saved history position is only a fallback until the player is tracking this episode:
        # once it is, its live progress (incl. a manual rewind) is authoritative.
        active_hist = None if player_tracks_ep else getattr(self, "_active_resume_entry", None)
        if active_hist is not None and self._cur_item is not None and active_hist.position_ms > 0:
            hist_ep = PlayEpisode(
                active_hist.episode_name or "",
                active_hist.episode_url or "",
                max(0, int(active_hist.episode_index or 0)),
            )
            cur_base = str(self._cur_item.key or "").split("|", 1)[0].strip().lower()
            hist_base = str(active_hist.item_key or "").split("|", 1)[0].strip().lower()
            same_item = active_hist.item_key == self._cur_item.key or (bool(cur_base) and cur_base == hist_base)
            cur_route_eps = (
                len(self._cur_item.routes[self._cur_route_idx].episodes)
                if 0 <= self._cur_route_idx < len(self._cur_item.routes)
                else 0
            )
            if same_item and (
                self._episode_identity(self._cur_item, hist_ep, hist_ep.index) == cur_id
                or (cur_ep is not None and cur_ep.url == active_hist.episode_url)
                or (cur_route_eps == 1 and hist_ep.index == 0)
            ):
                candidates.append(max(0, int(active_hist.position_ms)))
        return max(candidates)

    def retry_current_episode(self) -> None:
        """Manually reset failed routes for the current episode and perform a bounded retry pass."""
        item = self._cur_item
        if item is None or not item.routes:
            self._cross_match_current(silent=False)
            return
        cur_ep = self._current_episode_obj()
        cur_id = self._episode_identity(item, cur_ep, self._cur_ep_idx)
        pos = self._effective_failover_resume_ms()
        self._failed_routes_by_ep.pop(cur_id, None)
        self._cross_matched_by_ep.discard(cur_id)
        if self._sources and item.source_id != "direct":
            self._cross_match_current(silent=True)
        target_ep = match_episode_index(item.routes[0].episodes, cur_ep, fallback_idx=self._cur_ep_idx)
        self._flash_toast(f"正在重新尝试播放「{item.routes[0].episodes[target_ep].name}」…")
        self._start_episode(0, target_ep, resume_ms=pos, preflight=False, _from_failover=True)

    def _on_player_failover(self, reason: str, *, keep_ms: int | None = None, silent: bool = False) -> None:
        """Automatically fail over to the next healthy route with per-episode failed route tracking."""
        if not self._can_auto_play_watch(self._play_gen):
            return
        item = self._cur_item
        if item is None or not item.routes:
            return
        cur_ep = self._current_episode_obj()
        cur_id = self._episode_identity(item, cur_ep, self._cur_ep_idx)
        pos = self._effective_failover_resume_ms(keep_ms)
        failed_set = self._failed_routes_by_ep.setdefault(cur_id, set())
        failed_set.add(self._cur_route_idx)
        cur_route_eps = (
            len(item.routes[self._cur_route_idx].episodes) if 0 <= self._cur_route_idx < len(item.routes) else 0
        )
        ranked = rank_backup_routes(
            item.routes,
            cur_ep,
            exclude=failed_set,
            fallback_idx=self._cur_ep_idx,
            single_feature=cur_route_eps <= 1,
        )
        next_idx, target_ep = ranked[0] if ranked else (None, 0)
        if next_idx is None:
            if (
                len(item.routes) <= 1
                and item.source_id != "direct"
                and not self._auto_failover_cross_matched
            ):
                self._auto_failover_cross_matched = True
                self._flash_toast("播放失败，正在搜索备用线路…")
                self.player.show_osd("正在自动跨源匹配备用线路…", duration_ms=2000)
                self._cross_match_current(
                    silent=False,
                    auto_play_new=True,
                    resume_ms=pos,
                    fallback_ep=cur_ep,
                )
                return
            self._flash_toast("线路均不可用，可换源重搜或用外置播放器")
            self.player.show_friendly_error(
                "当前影片线路暂时拥堵或已失效",
                "可换源重搜或用外置播放器",
            )
            return
        if not silent:
            self._flash_toast(f"已自动切换至备用线路：{item.routes[next_idx].name}")
            self.player.show_osd(f"切线：{item.routes[next_idx].name}")
        self._start_episode(next_idx, target_ep, resume_ms=pos, preflight=False, _from_failover=True)

    def switch_to_next_healthy_route(self, *, search_more: bool = True) -> bool:
        """Immediately switch to the next healthy backup route while preserving playback state."""
        item = self._cur_item
        if item is None or getattr(self, "_shut", False) or not self._can_auto_play_watch(self._play_gen, item.key):
            return False
        cur_ep = self._current_episode_obj()
        cur_id = self._episode_identity(item, cur_ep, self._cur_ep_idx)
        pos_ms = self._effective_failover_resume_ms()
        if len(item.routes) > 1:
            failed_set = set(self._failed_routes_by_ep.get(cur_id, set()))
            visited = self._manual_switched_routes_by_ep.setdefault(cur_id, set())
            visited.add(self._cur_route_idx)
            cur_route_eps = (
                len(item.routes[self._cur_route_idx].episodes)
                if 0 <= self._cur_route_idx < len(item.routes)
                else 0
            )
            ranked = rank_backup_routes(
                item.routes,
                cur_ep,
                exclude=failed_set | visited,
                fallback_idx=self._cur_ep_idx,
                single_feature=cur_route_eps <= 1,
            )
            if not ranked:
                visited.clear()
                visited.add(self._cur_route_idx)
                ranked = rank_backup_routes(
                    item.routes,
                    cur_ep,
                    exclude=failed_set | {self._cur_route_idx},
                    fallback_idx=self._cur_ep_idx,
                    single_feature=cur_route_eps <= 1,
                )
            if ranked:
                next_idx, target_ep = ranked[0]
                visited.add(next_idx)
                self._start_episode(
                    next_idx,
                    target_ep,
                    resume_ms=pos_ms,
                    preflight=False,
                    _from_failover=True,
                    preserve_state=True,
                )
                rt_name = item.routes[next_idx].name
                self._flash_toast(f"已切换至线路：{rt_name}（保持进度）")
                self.player.show_osd(f"换源：{rt_name}")
                if search_more and item.source_id != "direct":
                    self._cross_match_current(silent=True)
                return True
        if item.source_id != "direct":
            self._cross_match_current(
                silent=False,
                auto_play_new=True,
                resume_ms=pos_ms,
                fallback_ep=cur_ep,
                preserve_state=True,
            )
        else:
            self._flash_toast("当前直链暂无其他备用线路")
        return False

    def _on_route_changed(self, new_idx: int) -> None:
        item = self._cur_item
        if item is None or not (0 <= new_idx < len(item.routes)) or new_idx == self._cur_route_idx:
            return
        cur_ep = self._current_episode_obj()
        keep_ms = self._effective_failover_resume_ms()
        target_ep = match_episode_index(item.routes[new_idx].episodes, cur_ep, fallback_idx=self._cur_ep_idx)
        self._failed_route_indices.discard(new_idx)
        self._start_episode(
            new_idx,
            target_ep,
            resume_ms=keep_ms,
            preflight=False,
            _from_failover=True,
            preserve_state=True,
        )
        self._flash_toast(f"已切换线路：{item.routes[new_idx].name}（保持进度）")
        self.player.show_osd(f"线路：{item.routes[new_idx].name}")

    def _play_prev_episode(self) -> None:
        item = self._cur_item
        if item is None or not (0 <= self._cur_route_idx < len(item.routes)):
            return
        route = item.routes[self._cur_route_idx]
        prv = self._prev_episode_index_on_route(route, self._cur_ep_idx)
        if prv is not None:
            self._start_episode(self._cur_route_idx, prv, resume_ms=0)
            self._flash_toast(f"切换到上一集：{route.episodes[prv].name}")
            self.player.show_osd(f"上一集：{route.episodes[prv].name}")
        else:
            self.player.show_osd("已是第一集")

    def _on_prewarm_next_requested(self) -> None:
        """Background-prewarm next episode 45s before end of current episode for 0s black-screen autoplay."""
        if not self._can_auto_play_watch(self._play_gen):
            return
        item = self._cur_item
        if item is None or not (0 <= self._cur_route_idx < len(item.routes)):
            return
        route = item.routes[self._cur_route_idx]
        nxt = self._next_episode_index_on_route(route, self._cur_ep_idx)
        if nxt is None:
            return
        next_ep = route.episodes[nxt]
        src = next((s for s in self._sources if s.id == route.source_id), None)
        hdrs = dict(src.headers) if src is not None and src.headers else None
        self.player.prewarm_next_episode(next_ep.url, headers=hdrs)
        self.player.show_next_episode_banner(next_ep.name)

    def _batch_download_episodes(self) -> None:
        """Push remaining episodes (from current episode onward, up to 12) to COZONE download queue."""
        item = self._cur_item
        if item is None or not (0 <= self._cur_route_idx < len(item.routes)):
            self._flash_toast("当前没有可离线缓存的线路")
            return
        eps = item.routes[self._cur_route_idx].episodes
        if not eps:
            return
        batch = [eps[i] for i in chronological_episode_indices(eps, self._cur_ep_idx)[:12]]
        urls = [ep.url for ep in batch if ep.url]
        if urls:
            self._flash_toast(f"已加入下载：{len(urls)} 集（从 {batch[0].name} 起）")
            self.download_links_requested.emit("\n".join(urls))

    def _play_next_episode(self) -> None:
        if not self._can_auto_play_watch(self._play_gen):
            return
        if hasattr(self.player, "consume_sleep_end_stop") and self.player.consume_sleep_end_stop():
            return
        item = self._cur_item
        if item is None or not (0 <= self._cur_route_idx < len(item.routes)):
            return
        route = item.routes[self._cur_route_idx]
        nxt = self._next_episode_index_on_route(route, self._cur_ep_idx)
        if nxt is not None:
            self._start_episode(self._cur_route_idx, nxt, resume_ms=0)
            self._flash_toast(f"自动连播下一集：{route.episodes[nxt].name}")
            self.player.show_osd(f"下一集：{route.episodes[nxt].name}")
        else:
            self.player.show_osd("已是最后一集")

    def _merge_extra_routes_preserving_playback(
        self,
        new_routes: tuple[PlayRoute, ...],
        *,
        announce: bool = True,
        play_gen: int | None = None,
        preserve_failed: bool = False,
    ) -> int:
        """Incrementally append newly matched routes without resetting the active playing route/episode."""
        if self._cur_item is None or getattr(self, "_shut", False):
            return 0
        if play_gen is not None and play_gen != self._play_gen:
            return 0
        old_routes = self._cur_item.routes
        seen = {ep.url for r in old_routes for ep in r.episodes}
        extra = tuple(r for r in new_routes if any(ep.url not in seen for ep in r.episodes))
        if not extra:
            if announce:
                self._flash_toast("当前已包含全部可用线路")
            return 0
        merged_routes = old_routes + extra
        if preserve_failed and self._failed_routes_by_ep:
            remapped: dict[tuple[str, str], set[int]] = {}
            for ep_key, idx_set in self._failed_routes_by_ep.items():
                if not idx_set:
                    continue
                failed_keys = {
                    (old_routes[i].source_id, old_routes[i].name)
                    for i in idx_set
                    if 0 <= i < len(old_routes)
                }
                remapped[ep_key] = {
                    i
                    for i, rt in enumerate(merged_routes)
                    if i < len(old_routes)
                    and (i in idx_set or (rt.source_id, rt.name) in failed_keys)
                }
            self._failed_routes_by_ep = remapped
        else:
            self._failed_routes_by_ep.clear()
        self._cur_item = replace(self._cur_item, routes=merged_routes)
        self.route_combo.blockSignals(True)
        for rt in extra:
            self.route_combo.addItem(self._format_route_label(rt))
        self.route_combo.setCurrentIndex(self._cur_route_idx)
        self.route_combo.blockSignals(False)
        self._sync_route_pill()
        if (
            not self.player.is_playing()
            and len(self._cur_item.routes) == len(extra)
            and self._can_auto_play_watch(self._play_gen if play_gen is None else play_gen, self._cur_item.key)
        ):
            self._populate_routes(self._cur_item, auto_play=True, resume_entry=self._active_resume_entry)
        elif announce:
            self._flash_toast(f"已补充 {len(extra)} 条免登录播放线路（不中断当前播放）")
        return len(extra)

    def _cross_match_current(
        self,
        *,
        silent: bool = False,
        auto_play_new: bool = False,
        resume_ms: int = 0,
        fallback_ep: PlayEpisode | None = None,
        preserve_state: bool = False,
    ) -> None:
        item = self._cur_item
        pgen = self._play_gen
        if item is None or not self._can_auto_play_watch(pgen, item.key):
            return
        if not silent and not auto_play_new:
            self._flash_toast(f"正在为《{item.title}》搜索更多高清备用线路…")
        elif not silent and auto_play_new:
            self._flash_toast(f"正在为《{item.title}》搜索可用备用线路…")
        proxy = self._proxy_addr()
        srcs = list(self._sources)

        w = FnWorker(
            lambda stop: _call_match_playable_routes(
                srcs, item.title, year=item.year, proxy=proxy, timeout=8.0, fast_mode=False, stop=stop
            ),
            abandon=True,
        )
        self._active_workers.append(w)
        self._playback_workers.append(w)

        def _done(
            res,
            err,
            wk=w,
            orig_key=item.key,
            is_silent=silent,
            do_play=auto_play_new,
            pos_ms=resume_ms,
            fb_ep=fallback_ep,
            keep_state=preserve_state,
            g=pgen,
        ):
            if wk in self._playback_workers:
                self._playback_workers.remove(wk)
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self) or not self._can_auto_play_watch(g, orig_key):
                return
            if err or not res:
                if do_play:
                    if keep_state and len(self._cur_item.routes) >= 1:
                        self._flash_toast("暂未发现更多可用备用线路")
                    else:
                        self._flash_toast("线路均不可用，可换源重搜或用外置播放器")
                        self.player.show_friendly_error(
                            "当前影片线路暂时拥堵或已失效",
                            "未找到备用线路，可换源重搜或用外置播放器",
                        )
                elif not is_silent:
                    self._flash_toast("暂未发现更多额外线路")
                return
            old_len = len(self._cur_item.routes)
            added = self._merge_extra_routes_preserving_playback(
                res,
                announce=not is_silent and not do_play,
                play_gen=g,
                preserve_failed=bool(do_play or is_silent),
            )
            if do_play:
                if not self._can_auto_play_watch(g, orig_key):
                    return
                if added > 0 and old_len < len(self._cur_item.routes):
                    target_ep = match_episode_index(
                        self._cur_item.routes[old_len].episodes,
                        fb_ep or self._current_episode_obj(),
                        fallback_idx=self._cur_ep_idx,
                    )
                    self._flash_toast(f"已自动跨源切换至备用线路：{self._cur_item.routes[old_len].name}")
                    self.player.show_osd(f"跨源切线：{self._cur_item.routes[old_len].name}")
                    self._start_episode(
                        old_len,
                        target_ep,
                        resume_ms=pos_ms,
                        preflight=False,
                        _from_failover=True,
                        preserve_state=keep_state,
                    )
                elif keep_state and len(self._cur_item.routes) >= 1:
                    self._flash_toast("当前已包含全部可用线路")
                else:
                    self._flash_toast("线路均不可用，可换源重搜或用外置播放器")
                    self.player.show_friendly_error(
                        "当前影片线路暂时拥堵或已失效",
                        "未找到新线路，可换源重搜或用外置播放器",
                    )

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    # ------------------------------------------------------------------ Continue Watching, Watchlist & History
    @staticmethod
    def _bind_card_click(card: QWidget, callback, *, ignore_widgets: tuple[QWidget, ...] = ()) -> None:
        """Make clicking anywhere on a history card (except excluded action buttons) invoke ``callback``."""

        class _CardClickFilter(QObject):
            def eventFilter(self, obj, event):  # noqa: N802
                if event.type() == QEvent.MouseButtonRelease and getattr(event, "button", lambda: None)() == Qt.LeftButton:
                    pos_fn = getattr(event, "position", None)
                    pt = pos_fn().toPoint() if callable(pos_fn) else event.pos()
                    gpos = obj.mapToGlobal(pt)
                    for ig in ignore_widgets:
                        if ig is not None and ig.isVisible():
                            local_ig = ig.mapFromGlobal(gpos)
                            if ig.rect().contains(local_ig):
                                return False
                    callback()
                    return True
                return False

        flt = _CardClickFilter(card)
        card._click_filter = flt  # type: ignore[attr-defined]
        card.setCursor(Qt.PointingHandCursor)
        card.installEventFilter(flt)
        for child in card.findChildren(QWidget):
            if child in ignore_widgets or isinstance(child, QPushButton):
                continue
            child.setCursor(Qt.PointingHandCursor)
            child.installEventFilter(flt)

    def _render_rounded_thumb(self, pix: QPixmap, w: int, h: int, radius: float = 6.0) -> QPixmap:
        dpr = max(1.0, min(2.0, float(self.devicePixelRatioF() if hasattr(self, "devicePixelRatioF") else 1.0)))
        tw = max(1, int(round(w * dpr)))
        th = max(1, int(round(h * dpr)))
        cropped = _scale_crop_qimage(pix.toImage(), tw, th)
        out = QPixmap(tw, th)
        out.fill(Qt.transparent)
        painter = QPainter(out)
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform, True)
        rect = QRectF(0.0, 0.0, float(tw), float(th))
        path = QPainterPath()
        path.addRoundedRect(rect, radius * dpr, radius * dpr)
        painter.setClipPath(path)
        painter.drawImage(rect, cropped)
        painter.setClipping(False)
        pen = QPen(studio_theme.color("border"), max(1.0, dpr * 0.75))
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        inset = max(0.5, dpr * 0.5)
        border_path = QPainterPath()
        border_path.addRoundedRect(rect.adjusted(inset, inset, -inset, -inset), radius * dpr, radius * dpr)
        painter.drawPath(border_path)
        painter.end()
        out.setDevicePixelRatio(dpr)
        return out

    def _apply_thumb_visual(self, lbl: QLabel, poster_url: str, w: int, h: int) -> bool:
        card2_bg = studio_theme.token("card2")
        muted_col = studio_theme.token("muted")
        border_col = studio_theme.token("border")
        pix = self._poster_cache.get(poster_url) if poster_url else None
        if pix is not None and not pix.isNull():
            rounded = self._render_rounded_thumb(pix, w, h, radius=6.0)
            lbl.setStyleSheet("QLabel { background: transparent; border: none; padding: 0px; }")
            lbl.setText("")
            lbl.setPixmap(rounded)
            lbl.setProperty("thumbState", "poster")
            return True
        lbl.setStyleSheet(
            f"QLabel {{ background: {card2_bg}; color: {muted_col}; border: 1px solid {border_col}; border-radius: 6px; }}"
        )
        icon_px = max(14, min(18, w // 2))
        emblem = studio_theme.icon("film", "muted", icon_px).pixmap(QSize(icon_px, icon_px))
        if not emblem.isNull():
            lbl.setText("")
            lbl.setPixmap(emblem)
        else:
            lbl.setPixmap(QPixmap())
            lbl.setText("影")
        lbl.setProperty("thumbState", "emblem")
        return False

    def _make_thumb_label(
        self,
        poster_url: str,
        parent: QWidget,
        w: int = 44,
        h: int = 60,
        *,
        bucket: str = "watchlist",
        object_name: str = "",
    ) -> QLabel:
        lbl = QLabel(parent)
        if object_name:
            lbl.setObjectName(object_name)
        lbl.setFixedSize(w, h)
        lbl.setAlignment(Qt.AlignCenter)
        clean_url = str(poster_url or "").strip()
        lbl.setProperty("posterUrl", clean_url)
        loaded = self._apply_thumb_visual(lbl, clean_url, w, h)
        if clean_url:
            reg = self._continue_thumb_labels if bucket == "continue" else self._watchlist_thumb_labels
            reg.setdefault(clean_url, []).append((lbl, w, h))
            if not loaded:
                self._request_poster(clean_url)
        return lbl

    def _refresh_thumb_labels_for_url(self, url: str) -> None:
        if not url or getattr(self, "_shut", False):
            return
        for reg in (self._continue_thumb_labels, self._watchlist_thumb_labels):
            entries = reg.get(url)
            if not entries:
                continue
            alive: list[tuple[QLabel, int, int]] = []
            for lbl, w, h in entries:
                try:
                    self._apply_thumb_visual(lbl, url, w, h)
                    alive.append((lbl, w, h))
                except RuntimeError:
                    continue
            if alive:
                reg[url] = alive
            else:
                reg.pop(url, None)

    @staticmethod
    def _is_low_signal_history_entry(entry: WatchHistoryEntry) -> bool:
        pos = max(0, int(entry.position_ms or 0))
        dur = max(0, int(entry.duration_ms or 0))
        _lbl, pct = format_resume_badge(entry.episode_name, pos, dur)
        return pos < 15_000 and pct < 2

    @classmethod
    def _latest_meaningful_history_entry(cls, entries: Sequence[WatchHistoryEntry]) -> WatchHistoryEntry | None:
        for h in entries:
            if not cls._is_low_signal_history_entry(h) and (h.title or h.episode_url):
                return h
        return None

    @classmethod
    def _select_continue_history(cls, entries: Sequence[WatchHistoryEntry], *, limit: int = 4) -> list[WatchHistoryEntry]:
        meaningful = [h for h in entries if not cls._is_low_signal_history_entry(h)]
        if meaningful:
            return meaningful[:limit]
        return list(entries[:limit])

    def _series_episode_number_for_entry(self, entry: WatchHistoryEntry) -> int | None:
        matched: CinemaItem | None = None
        if self._cur_item is not None and self._cur_item.key == entry.item_key:
            matched = self._cur_item
        else:
            for it in self._raw_discover_items:
                if it.key == entry.item_key:
                    matched = it
                    break
        max_eps = max((len(r.episodes) for r in matched.routes), default=0) if matched is not None else 0

        raw_name = str(entry.episode_name or "").strip()
        parsed_num: int | None = None
        if raw_name and not any(tok in raw_name for tok in _TRAILER_EP_MARKERS):
            m = _SERIES_EP_RE.search(raw_name)
            if m:
                for grp in m.groups():
                    if grp is not None:
                        try:
                            val = int(grp)
                            if val > 0:
                                parsed_num = val
                            break
                        except ValueError:
                            pass

        ep_idx = max(0, int(entry.episode_index or 0))
        if max_eps == 1 and ep_idx <= 0 and parsed_num is None:
            return None
        if max_eps > 1:
            if parsed_num is not None:
                if ep_idx + 1 < max_eps or parsed_num < max_eps:
                    return parsed_num
                return None
            if ep_idx + 1 < max_eps:
                return ep_idx + 1
            return None
        if parsed_num is not None:
            return parsed_num
        if ep_idx > 0:
            return ep_idx + 1
        return None

    def _format_continue_progress_label(self, entry: WatchHistoryEntry) -> tuple[str, int]:
        resume_lbl_txt, pct = format_resume_badge(entry.episode_name, entry.position_ms, entry.duration_ms)
        if pct >= 96:
            ep_num = self._series_episode_number_for_entry(entry)
            if ep_num is not None:
                return f"看至第{ep_num}集 · 可续下一集", pct
        if not resume_lbl_txt:
            ep_fallback = (entry.episode_name or "续播")[:10]
            resume_lbl_txt = f"{ep_fallback} · 已看 0%"
        return resume_lbl_txt, pct

    def _delete_history_item(self, item_key: str) -> None:
        self._store.delete_history(item_key)
        self._refresh_continue_bar()
        self._schedule_grid_repaint(item_key=item_key, full=True)

    def _continue_card_styles(self) -> tuple[str, str, str, str, str]:
        pal = resolve_poster_wall_palette()
        card_col = pal["card"]
        card2_col = pal["card2"]
        hover_col = studio_theme.color("hover")
        border_col = pal["border"]
        border_strong_col = pal["border_strong"]
        txt_col = wcag_ensure_contrast(studio_theme.color("text"), (card_col, hover_col), min_ratio=4.5, want_qcolor=True)
        muted_col = wcag_ensure_contrast(studio_theme.color("muted"), (card_col, hover_col), min_ratio=4.5, want_qcolor=True)
        accent_col = wcag_ensure_contrast(
            studio_theme.color("accent"),
            (card_col, hover_col, card2_col),
            min_ratio=4.5,
            want_qcolor=True,
        )
        card_qss = (
            f"QFrame#cinemaContinueCard {{ background: {card_col.name()}; border: 1px solid {border_col.name()}; border-radius: 8px; }}"
            f"QFrame#cinemaContinueCard:hover {{ background: {hover_col.name()}; border-color: {border_strong_col.name()}; }}"
        )
        go_qss = (
            f"QPushButton {{ padding: 0px 2px; border: none; background: transparent; color: {txt_col.name()}; "
            "text-align: left; font-size: 12px; font-weight: 600; } "
            f"QPushButton:hover {{ color: {accent_col.name()}; background: transparent; }}"
        )
        meta_qss = f"QLabel {{ color: {muted_col.name()}; background: transparent; font-size: 11px; padding: 0px 2px; }}"
        pb_qss = (
            f"QProgressBar {{ background: {card2_col.name()}; border: none; border-radius: 2px; }}"
            f"QProgressBar::chunk {{ background: {accent_col.name()}; border-radius: 2px; }}"
        )
        x_qss = (
            f"QPushButton {{ padding: 0px; border: none; background: transparent; color: {muted_col.name()}; "
            "font-size: 14px; border-radius: 6px; } "
            f"QPushButton:hover {{ background: {hover_col.name()}; color: {txt_col.name()}; }}"
        )
        return (card_qss, go_qss, meta_qss, pb_qss, x_qss)

    def _rebuild_continue_thumb_registry(self) -> None:
        reg: dict[str, list[tuple[QLabel, int, int]]] = {}
        for slot in self._continue_card_slots:
            if slot.poster_url and _qt_valid(slot.thumb_lbl):
                reg.setdefault(slot.poster_url, []).append((slot.thumb_lbl, 36, 52))
        self._continue_thumb_labels = reg

    def _retire_continue_slot(self, slot: _ContinueCardSlot) -> None:
        if _qt_valid(slot.card):
            try:
                self._continue_cards_lay.removeWidget(slot.card)
                slot.card.hide()
                slot.card.setParent(None)
                slot.card.deleteLater()
            except RuntimeError as exc:
                _log.debug("retire continue card failed: %s", exc)

    def _create_continue_slot(
        self,
        entry: WatchHistoryEntry,
        styles: tuple[str, str, str, str, str],
    ) -> _ContinueCardSlot:
        card_qss, go_qss, meta_qss, pb_qss, x_qss = styles
        card = QFrame(self._continue_bar)
        card.setObjectName("cinemaContinueCard")
        card.setStyleSheet(card_qss)
        card.setFixedHeight(66)
        card.setMinimumWidth(200)
        card.setMaximumWidth(276)
        cl = QHBoxLayout(card)
        cl.setContentsMargins(8, 6, 8, 6)
        cl.setSpacing(8)
        thumb_lbl = self._make_thumb_label(
            entry.poster_url,
            card,
            w=36,
            h=52,
            bucket="continue",
            object_name="cinemaContinueThumb",
        )
        cl.addWidget(thumb_lbl)

        resume_lbl_txt, pct = self._format_continue_progress_label(entry)
        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 1, 0, 1)
        info_col.setSpacing(2)
        t_txt = entry.title if len(entry.title) <= 12 else (entry.title[:11] + "…")
        go_btn = QPushButton(t_txt, card)
        go_btn.setProperty("tier", "ghost")
        go_btn.setStyleSheet(go_qss)
        go_btn.setFixedHeight(20)
        go_btn.setCursor(Qt.PointingHandCursor)
        go_btn.setToolTip("点击直达宽屏续播")
        info_col.addWidget(go_btn)

        prog_lbl = QLabel(resume_lbl_txt, card)
        prog_lbl.setObjectName("cinemaContinueProgressLbl")
        prog_lbl.setTextFormat(Qt.PlainText)
        prog_lbl.setStyleSheet(meta_qss)
        prog_lbl.setFixedHeight(16)
        info_col.addWidget(prog_lbl)

        pb = QProgressBar(card)
        pb.setRange(0, 100)
        pb.setValue(max(0, min(100, pct)))
        pb.setTextVisible(False)
        pb.setFixedHeight(5)
        pb.setStyleSheet(pb_qss)
        info_col.addWidget(pb)
        cl.addLayout(info_col, 1)

        x_btn = QPushButton("×", card)
        x_btn.setProperty("tier", "ghost")
        x_btn.setStyleSheet(x_qss)
        x_btn.setFixedSize(22, 22)
        x_btn.setCursor(Qt.PointingHandCursor)
        x_btn.setToolTip("从继续观看移除")
        cl.addWidget(x_btn)

        slot = _ContinueCardSlot(
            item_key=entry.item_key,
            entry=entry,
            card=card,
            thumb_lbl=thumb_lbl,
            go_btn=go_btn,
            prog_lbl=prog_lbl,
            progress_bar=pb,
            remove_btn=x_btn,
            poster_url=str(entry.poster_url or "").strip(),
        )
        go_btn.clicked.connect(lambda _c=False, s=slot: self._resume_history_entry(s.entry))
        x_btn.clicked.connect(lambda _c=False, s=slot: self._delete_history_item(s.item_key))
        self._bind_card_click(card, lambda s=slot: self._resume_history_entry(s.entry), ignore_widgets=(x_btn, go_btn))
        return slot

    def _apply_continue_slot_data(
        self,
        slot: _ContinueCardSlot,
        entry: WatchHistoryEntry,
        *,
        restyle_qss: tuple[str, str, str, str, str] | None = None,
    ) -> None:
        eff_poster = str(entry.poster_url or "").strip() or slot.poster_url
        if eff_poster != entry.poster_url:
            entry = replace(entry, poster_url=eff_poster)
        slot.entry = entry
        if restyle_qss is not None:
            card_qss, go_qss, meta_qss, pb_qss, x_qss = restyle_qss
            slot.card.setStyleSheet(card_qss)
            slot.go_btn.setStyleSheet(go_qss)
            slot.prog_lbl.setStyleSheet(meta_qss)
            slot.progress_bar.setStyleSheet(pb_qss)
            slot.remove_btn.setStyleSheet(x_qss)

        t_txt = entry.title if len(entry.title) <= 12 else (entry.title[:11] + "…")
        if slot.go_btn.text() != t_txt:
            slot.go_btn.setText(t_txt)

        resume_lbl_txt, pct = self._format_continue_progress_label(entry)
        if slot.prog_lbl.text() != resume_lbl_txt:
            slot.prog_lbl.setText(resume_lbl_txt)
        clamped_pct = max(0, min(100, pct))
        if slot.progress_bar.value() != clamped_pct:
            slot.progress_bar.setValue(clamped_pct)

        if eff_poster != slot.poster_url or restyle_qss is not None:
            slot.poster_url = eff_poster
            slot.thumb_lbl.setProperty("posterUrl", eff_poster)
            loaded = self._apply_thumb_visual(slot.thumb_lbl, eff_poster, 36, 52)
            self._rebuild_continue_thumb_registry()
            if eff_poster and not loaded:
                self._request_poster(eff_poster)

    def _update_continue_card_in_place(self, entry: WatchHistoryEntry) -> bool:
        """Update an existing Continue Watching card in-place (<50ms, zero flicker) on live progress events."""
        if self._shut or not hasattr(self, "_continue_cards_lay") or not _qt_valid(self._continue_bar):
            return False
        slot = self._continue_card_by_key.get(entry.item_key)
        if (
            slot is not None
            and _qt_valid(slot.card)
            and _qt_valid(slot.go_btn)
            and _qt_valid(slot.prog_lbl)
            and _qt_valid(slot.progress_bar)
            and _qt_valid(slot.thumb_lbl)
        ):
            self._apply_continue_slot_data(slot, entry)
            if self._continue_card_slots and self._continue_card_slots[0] is not slot and slot in self._continue_card_slots:
                self._continue_bar.setUpdatesEnabled(False)
                try:
                    self._continue_card_slots.remove(slot)
                    self._continue_card_slots.insert(0, slot)
                    self._continue_cards_lay.removeWidget(slot.card)
                    self._continue_cards_lay.insertWidget(0, slot.card)
                finally:
                    self._continue_bar.setUpdatesEnabled(True)
            if self._continue_bar.isHidden():
                self._continue_bar.show()
            return True
        if not self._is_low_signal_history_entry(entry) or not self._continue_card_slots:
            self._refresh_continue_bar()
            return entry.item_key in self._continue_card_by_key
        return False

    def _refresh_continue_bar(self, *, force_restyle: bool = False) -> None:
        if self._shut or not hasattr(self, "_continue_cards_lay") or not _qt_valid(self._continue_bar):
            return
        all_hist = self._store.list_history(limit=80)
        self._rebuild_history_cache(all_hist)
        hist = self._select_continue_history(all_hist, limit=4)
        if not hist:
            if self._continue_card_slots:
                for old_slot in self._continue_card_slots:
                    self._retire_continue_slot(old_slot)
                self._continue_card_slots.clear()
                self._continue_card_by_key.clear()
            self._continue_thumb_labels.clear()
            self._clear_layout_widgets(self._continue_cards_lay)
            self._continue_bar.hide()
            return

        # Prune any deleted Qt wrappers before fast-path comparison
        live_slots = [
            s
            for s in self._continue_card_slots
            if _qt_valid(s.card) and _qt_valid(s.go_btn) and _qt_valid(s.prog_lbl) and _qt_valid(s.progress_bar)
        ]
        if len(live_slots) != len(self._continue_card_slots):
            self._continue_card_slots = live_slots
            self._continue_card_by_key = {s.item_key: s for s in live_slots}

        target_keys = [h.item_key for h in hist]
        current_keys = [s.item_key for s in self._continue_card_slots]

        # Fast path: identical ordered card keys -> pure in-place updates (0 widget churn, 0 flicker)
        if current_keys == target_keys and len(live_slots) == len(hist):
            styles = self._continue_card_styles() if force_restyle else None
            for slot, h in zip(self._continue_card_slots, hist):
                self._apply_continue_slot_data(slot, h, restyle_qss=styles)
            if self._continue_bar.isHidden():
                self._continue_bar.show()
            return

        # Diff reconciliation path: reuse surviving card widgets, create only new cards, retire only removed cards
        styles = self._continue_card_styles()
        target_key_set = set(target_keys)
        self._continue_bar.setUpdatesEnabled(False)
        try:
            for old_slot in list(self._continue_card_slots):
                if old_slot.item_key not in target_key_set:
                    self._retire_continue_slot(old_slot)
                    self._continue_card_by_key.pop(old_slot.item_key, None)

            # Detach layout items (reused cards stay alive and parented to _continue_bar; stretches are removed)
            while self._continue_cards_lay.count():
                li = self._continue_cards_lay.takeAt(0)
                w = li.widget()
                if w is not None and not any(s.card is w for s in self._continue_card_by_key.values()):
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()

            new_slots: list[_ContinueCardSlot] = []
            new_by_key: dict[str, _ContinueCardSlot] = {}
            for h in hist:
                existing = self._continue_card_by_key.get(h.item_key)
                if existing is not None and _qt_valid(existing.card):
                    self._apply_continue_slot_data(existing, h, restyle_qss=styles if force_restyle else None)
                    slot = existing
                else:
                    slot = self._create_continue_slot(h, styles)
                new_slots.append(slot)
                new_by_key[h.item_key] = slot
                self._continue_cards_lay.addWidget(slot.card)
                slot.card.show()

            self._continue_cards_lay.addStretch(1)
            self._continue_card_slots = new_slots
            self._continue_card_by_key = new_by_key
            self._rebuild_continue_thumb_registry()
        finally:
            self._continue_bar.setUpdatesEnabled(True)
        self._continue_bar.show()

    def _on_progress_snapshot(
        self,
        item: CinemaItem,
        route_name: str,
        ep_index: int,
        ep_name: str,
        ep_url: str,
        pos_ms: int,
        dur_ms: int,
    ) -> None:
        if (
            pos_ms > 0
            and self._cur_item is not None
            and item is not None
            and item.key == self._cur_item.key
        ):
            snap_id = self._episode_identity(item, PlayEpisode(ep_name, ep_url, ep_index), ep_index)
            if snap_id == self._current_episode_identity():
                self._last_ep_pos_key = snap_id
                self._last_ep_pos_ms = max(self._last_ep_pos_ms, int(pos_ms))
        try:
            self._store.record_progress(
                item,
                route_name=route_name,
                episode_index=ep_index,
                episode_name=ep_name,
                episode_url=ep_url,
                position_ms=pos_ms,
                duration_ms=dur_ms,
            )
            if item is not None and item.key:
                prev_hist = self._history_by_key.get(item.key)
                eff_poster = item.poster_url or (prev_hist.poster_url if prev_hist is not None else "")
                snap_entry = WatchHistoryEntry(
                    item_key=item.key,
                    title=item.title,
                    poster_url=eff_poster,
                    source_id=item.source_id,
                    vod_id=item.vod_id,
                    detail_url=item.detail_url,
                    route_name=route_name,
                    episode_index=ep_index,
                    episode_name=ep_name,
                    episode_url=ep_url,
                    position_ms=int(pos_ms or 0),
                    duration_ms=int(dur_ms or 0),
                    updated_at=time.time(),
                )
                self._history_by_key[item.key] = snap_entry
                t_key = make_item_key(item.title, "")
                if t_key:
                    self._history_by_title_key[t_key] = snap_entry
                self._update_continue_card_in_place(snap_entry)
                self._schedule_grid_repaint(item_key=item.key)
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError) as exc:
            _log.debug("record progress snapshot failed for %s: %s", getattr(item, "key", ""), exc)

    def _toggle_current_watchlist(self) -> None:
        if self._cur_item is None:
            return
        added = self._store.toggle_watchlist(self._cur_item)
        self.watchlist_btn.setText("已在追剧单" if added else "加入追剧单")
        if added:
            self._watchlist_keys_cache.add(self._cur_item.key)
        else:
            self._watchlist_keys_cache.discard(self._cur_item.key)
        self._schedule_grid_repaint(item_key=self._cur_item.key)
        if hasattr(self, "hero_banner"):
            self.hero_banner.refresh_watchlist()
        self._flash_toast("已加入追剧单" if added else "已移出追剧单")
        self.watchlist_badge_changed.emit(self._store.count_updates())

    def _clear_all_history(self) -> None:
        self._store.clear_all_history()
        self._history_by_key.clear()
        self._history_by_title_key.clear()
        self._refresh_watchlist_views()
        self._refresh_continue_bar()
        self._schedule_grid_repaint(full=True)
        self._flash_toast("已清空观看历史")

    def _refresh_watchlist_views(self, *, refresh_continue_bar: bool = True) -> None:
        entries = self._store.list_watchlist()
        self._watchlist_keys_loaded = True
        self._watchlist_keys_cache = {e.item_key for e in entries}
        if not getattr(self, "_watchlist_built", False):
            self._watchlist_view_dirty = True
            if refresh_continue_bar:
                self._refresh_continue_bar()
            self.watchlist_badge_changed.emit(self._store.count_updates())
            return
        self._watchlist_view_dirty = False
        flt = self.wl_filter_edit.text().strip().lower() if "wl_filter_edit" in self.__dict__ else ""
        self._watchlist_thumb_labels.clear()
        self._clear_layout_widgets(self._wl_lay)
        shown_wl = [e for e in entries if not flt or flt in e.title.lower()]
        if not shown_wl:
            empty = QLabel(
                "暂无追剧，可在播放页添加" if not flt else "无匹配追剧条目。",
                self._wl_wrap,
            )
            empty.setProperty("role", "muted")
            self._wl_lay.addWidget(empty)
        for e in shown_wl:
            card = StudioCard(self._wl_wrap, padding=(10, 8, 10, 8), spacing=6)
            row = QHBoxLayout()
            row.setSpacing(10)
            row.addWidget(self._make_thumb_label(e.poster_url, card))
            badge = " · [有更新]" if e.has_update else ""
            lbl = QLabel(f"{e.title}  ({e.year or e.category or '影视'}){badge}", card)
            lbl.setProperty("role", "section")
            lbl.setTextFormat(Qt.PlainText)
            sub = QLabel(f"最新状态：{e.latest_remarks or e.last_remarks or '已收藏'}", card)
            sub.setProperty("role", "muted")
            sub.setTextFormat(Qt.PlainText)
            info = QVBoxLayout()
            info.setSpacing(3)
            info.addWidget(lbl)
            info.addWidget(sub)
            row.addLayout(info, 1)

            go_btn = QPushButton("继续观看", card)
            go_btn.setProperty("tier", "primary")
            go_btn.setCursor(Qt.PointingHandCursor)
            go_btn.clicked.connect(lambda _c=False, entry=e: self._resume_watchlist_entry(entry))
            row.addWidget(go_btn)

            rm_btn = QPushButton("移出", card)
            rm_btn.setProperty("tier", "ghost")
            rm_btn.clicked.connect(lambda _c=False, entry=e: self._remove_watchlist_entry(entry))
            row.addWidget(rm_btn)
            card.body_layout().addLayout(row)
            self._wl_lay.addWidget(card)
        self._wl_lay.addStretch(1)

        self._clear_layout_widgets(self._hist_lay)
        hist = self._store.list_history()
        shown_h = [h for h in hist if not flt or flt in h.title.lower()]
        if not shown_h:
            empty_h = QLabel(
                "暂无观看历史，播放进度保存在本机" if not flt else "无匹配观看历史。",
                self._hist_wrap,
            )
            empty_h.setProperty("role", "muted")
            self._hist_lay.addWidget(empty_h)
        for h in shown_h:
            card = StudioCard(self._hist_wrap, padding=(10, 8, 10, 8), spacing=6)
            row = QHBoxLayout()
            row.setSpacing(10)
            row.addWidget(self._make_thumb_label(h.poster_url, card))
            pct = int(round(h.position_ms * 100 / h.duration_ms)) if h.duration_ms > 0 else 0
            rel_t = _fmt_relative_time(h.updated_at)
            lbl = QLabel(f"{h.title} · {h.episode_name}", card)
            lbl.setProperty("role", "section")
            lbl.setTextFormat(Qt.PlainText)
            sub = QLabel(
                f"{_fmt_ms(h.position_ms)} / {_fmt_ms(h.duration_ms)} ({pct}%)  ·  {h.route_name}"
                + (f"  ·  {rel_t}" if rel_t else ""),
                card,
            )
            sub.setProperty("role", "muted")
            sub.setTextFormat(Qt.PlainText)
            pb = QProgressBar(card)
            pb.setRange(0, 100)
            pb.setValue(max(0, min(100, pct)))
            pb.setTextVisible(False)
            pb.setFixedHeight(5)

            info = QVBoxLayout()
            info.setSpacing(4)
            info.addWidget(lbl)
            info.addWidget(sub)
            info.addWidget(pb)
            row.addLayout(info, 1)

            go_btn = QPushButton("续播", card)
            go_btn.setProperty("tier", "primary")
            go_btn.setCursor(Qt.PointingHandCursor)
            go_btn.clicked.connect(lambda _c=False, entry=h: self._resume_history_entry(entry))
            row.addWidget(go_btn)

            del_btn = QPushButton("删除", card)
            del_btn.setProperty("tier", "ghost")
            del_btn.clicked.connect(
                lambda _c=False, key=h.item_key: (
                    self._store.delete_history(key),
                    self._refresh_watchlist_views(),
                    self._refresh_continue_bar(),
                )
            )
            row.addWidget(del_btn)
            card.body_layout().addLayout(row)
            self._bind_card_click(card, lambda entry=h: self._resume_history_entry(entry), ignore_widgets=(del_btn, go_btn))
            self._hist_lay.addWidget(card)
        self._hist_lay.addStretch(1)
        if refresh_continue_bar:
            self._refresh_continue_bar()
        self.watchlist_badge_changed.emit(self._store.count_updates())

    def _resume_watchlist_entry(self, entry: WatchlistEntry) -> None:
        item = CinemaItem(
            key=entry.item_key,
            title=entry.title,
            source_id=entry.source_id,
            source_name=entry.source_id,
            vod_id=entry.vod_id,
            poster_url=entry.poster_url,
            year=entry.year,
            category=entry.category,
            remarks=entry.latest_remarks or entry.last_remarks,
            detail_url=entry.detail_url,
        )
        self.open_item(item, auto_play=True)

    def _remove_watchlist_entry(self, entry: WatchlistEntry) -> None:
        dummy = CinemaItem(key=entry.item_key, title=entry.title, source_id=entry.source_id, source_name="")
        self._store.toggle_watchlist(dummy)
        self._refresh_watchlist_views()

    def _resolve_history_route_source_id(self, entry: WatchHistoryEntry) -> str:
        """Resolve actual playable source_id for a history route so custom headers survive instant resume."""
        raw_src_id = str(entry.source_id or "").strip()
        if any(s.id == raw_src_id and s.kind in ("maccms_json", "m3u_playlist") for s in self._sources):
            return raw_src_id
        rname = str(entry.route_name or "").strip().lower()
        if rname:
            prefix = rname.split("·", 1)[0].strip()
            for s in self._sources:
                sname = str(s.name or "").strip().lower()
                if sname and (rname.startswith(sname) or (prefix and prefix in sname)):
                    return s.id
        return raw_src_id

    def _resume_history_entry(self, entry: WatchHistoryEntry) -> None:
        """Instant resume using cached episode_url, while hydrating full routes & episodes in background!"""
        ep_idx = max(0, int(entry.episode_index or 0))
        ep = PlayEpisode(name=entry.episode_name or "续播", url=entry.episode_url, index=ep_idx)
        route_src_id = self._resolve_history_route_source_id(entry)
        key = str(entry.item_key or "")
        year = extract_year(key.rsplit("|", 1)[1]) if "|" in key else ""
        routes = (
            PlayRoute(name=entry.route_name or "上次线路", source_id=route_src_id, source_name=entry.route_name, episodes=(ep,)),
        ) if entry.episode_url else ()
        item = CinemaItem(
            key=entry.item_key,
            title=entry.title,
            source_id=entry.source_id,
            source_name=entry.source_id,
            vod_id=entry.vod_id,
            poster_url=entry.poster_url,
            detail_url=entry.detail_url,
            year=year,
            routes=routes,
        )
        self.open_item(item, auto_play=True, resume_entry=entry, hydrate_routes_bg=bool(routes))

    @staticmethod
    def _extract_ep_count(text: str) -> int:
        m = re.search(r"(\d{1,4})\s*[集话話期]", str(text or ""))
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return 0
        return 0

    def _on_deferred_watchlist_check(self) -> None:
        if self._shut or self._watchlist_bg_checked or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        self._watchlist_bg_checked = True
        self.check_watchlist_updates_background(allow_in_tests=False)

    @staticmethod
    def _is_worker_stopped(stop) -> bool:
        if stop is None:
            return False
        if callable(stop):
            return bool(stop())
        is_set = getattr(stop, "is_set", None)
        return bool(is_set()) if callable(is_set) else False

    def check_watchlist_updates_background(self, *, allow_in_tests: bool = False, route_fetcher=None) -> int:
        """Background episode-count update check for starred watchlist items; strictly guarded offline in pytest."""
        if not allow_in_tests and os.environ.get("PYTEST_CURRENT_TEST") and route_fetcher is None:
            return 0
        entries = self._store.list_watchlist()
        if not entries:
            return 0
        proxy = self._proxy_addr()
        all_srcs = list(self._sources)

        def _check_entries(stop=None) -> int:
            updated = 0
            for e in entries[:12]:
                if self._is_worker_stopped(stop) or getattr(self, "_shut", False):
                    break
                try:
                    if callable(route_fetcher):
                        routes = route_fetcher(e)
                    else:
                        routes = _call_match_playable_routes(
                            all_srcs, e.title, year=e.year, proxy=proxy, timeout=6.0, fast_mode=False, stop=stop
                        )
                    if not routes:
                        continue
                    new_cnt = max((len(r.episodes) for r in routes), default=0)
                    prev_cnt = self._extract_ep_count(e.latest_remarks or e.last_remarks)
                    if new_cnt > 0 and (prev_cnt == 0 or new_cnt > prev_cnt):
                        rem = f"更新至第{new_cnt}集 · {len(routes)} 线可播"
                        if self._store.mark_update(e.item_key, rem):
                            updated += 1
                except (_resolve_lazy_export("requests").RequestException, sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                    _log.debug("background watchlist check failed for %s: %s", e.title, exc)
                    continue
            return updated

        if callable(route_fetcher) and allow_in_tests:
            n = _check_entries()
            self._refresh_watchlist_views()
            return n

        w = FnWorker(_check_entries, abandon=True)
        self._active_workers.append(w)

        def _done(_res, _err, wk=w):
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self):
                return
            self.watchlist_badge_changed.emit(self._store.count_updates())

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()
        return 0

    def _check_watchlist_updates(self) -> None:
        entries = self._store.list_watchlist()
        if not entries:
            self._flash_toast("追剧单为空")
            return
        self._flash_toast(f"正在检查 {len(entries)} 部追剧更新…")
        proxy = self._proxy_addr()
        all_srcs = list(self._sources)

        def _work(stop):
            updated = 0
            for e in entries:
                if self._is_worker_stopped(stop) or getattr(self, "_shut", False):
                    break
                try:
                    routes = _call_match_playable_routes(
                        all_srcs, e.title, year=e.year, proxy=proxy, timeout=8.0, fast_mode=False, stop=stop
                    )
                    if not routes:
                        continue
                    new_cnt = max((len(r.episodes) for r in routes), default=0)
                    prev_cnt = self._extract_ep_count(e.latest_remarks or e.last_remarks)
                    if new_cnt > 0 and (prev_cnt == 0 or new_cnt > prev_cnt):
                        rem = f"更新至第{new_cnt}集 · {len(routes)} 线可播"
                        if self._store.mark_update(e.item_key, rem):
                            updated += 1
                except (_resolve_lazy_export("requests").RequestException, sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                    _log.debug("watchlist check failed for %s: %s", e.title, exc)
                    continue
            return updated

        w = FnWorker(_work, abandon=True)
        self._active_workers.append(w)

        def _done(res, err, wk=w):
            if wk in self._active_workers:
                self._active_workers.remove(wk)
            release(wk)
            if self._shut or not _qt_valid(self):
                return
            n = int(res or 0) if not err else 0
            self._refresh_watchlist_views()
            self._flash_toast(f"追更检查完成：发现 {n} 部有新剧集更新" if n > 0 else "追更检查完成：暂无新集更新")

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    # ------------------------------------------------------------------ Handoff to COZONE Download Queue
    def _on_download_episode(self, url: str, _title: str) -> None:
        if url:
            self.download_links_requested.emit(url)

    def _send_download_links(self) -> None:
        if self._cur_item is None or not self._cur_item.download_links:
            return
        self.download_links_requested.emit("\n".join(self._cur_item.download_links))

    def _flash_toast(self, text: str) -> None:
        if self._host is not None and hasattr(self._host, "toast_requested"):
            self._host.toast_requested.emit(text)
        pwin = self.__dict__.get("_player_win") if getattr(self, "_watch_built", False) else None
        if pwin is not None and not getattr(self, "_shut", False):
            try:
                if pwin.isVisible():
                    pwin.flash_toast(text)
            except RuntimeError:
                pass

    def _stop_timers(self) -> None:
        if (
            self._pending_poster_urls
            or self._pending_item_keys
            or self._pending_grid_full_repaint
        ):
            self._needs_viewport_repaint_on_show = True
        self._pending_poster_urls.clear()
        self._pending_item_keys.clear()
        self._pending_grid_full_repaint = False
        self._pending_grid_height_sync = False
        self._clear_pending_stream_updates()
        for timer_attr in (
            "_init_load_timer",
            "_watchlist_check_timer",
            "_grid_repaint_timer",
            "_stream_flush_timer",
            "_prefs_save_timer",
            "_ep_filter_timer",
        ):
            tmr = getattr(self, timer_attr, None)
            if _qt_valid(tmr):
                try:
                    tmr.stop()
                except RuntimeError as exc:
                    _log.debug("stop timer %s failed: %s", timer_attr, exc)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not getattr(self, "_shut", False):
            if getattr(self, "_needs_viewport_repaint_on_show", False):
                self._needs_viewport_repaint_on_show = False
                gv = self.__dict__.get("grid_view") or getattr(self, "grid_list", None)
                if gv is not None and _qt_valid(gv):
                    vp = gv.viewport() if hasattr(gv, "viewport") else None
                    if vp is not None and _qt_valid(vp):
                        vp.update()
            if (
                not self._loaded_once
                and self._current_section == "cinema_discover"
                and not self._init_load_timer.isActive()
            ):
                self._on_deferred_initial_load()
        hb = self.__dict__.get("hero_banner")
        if hb is not None and _qt_valid(hb):
            sync_fn = getattr(hb, "_sync_auto_timer", None)
            if callable(sync_fn):
                sync_fn()
        pwin = self.__dict__.get("_player_win") if getattr(self, "_watch_built", False) else None
        if (
            not getattr(self, "_shut", False)
            and self._current_section == "cinema_watch"
            and _qt_valid(pwin)
            and not pwin.isVisible()
        ):
            self.show_player_window(activate=not bool(os.environ.get("PYTEST_CURRENT_TEST")))

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event is not None and event.type() == QEvent.WindowStateChange:
            hb = self.__dict__.get("hero_banner")
            if hb is not None and _qt_valid(hb):
                sync_fn = getattr(hb, "_sync_auto_timer", None)
                if callable(sync_fn):
                    sync_fn()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._flush_pending_prefs()
        self._stop_timers()
        hb = self.__dict__.get("hero_banner")
        if hb is not None and _qt_valid(hb):
            pause_fn = getattr(hb, "pause_auto_advance", None)
            if callable(pause_fn):
                pause_fn()
            else:
                hb_tmr = getattr(hb, "_auto_timer", None)
                if _qt_valid(hb_tmr):
                    try:
                        hb_tmr.stop()
                    except RuntimeError as exc:
                        _log.debug("stop hero banner timer on hide failed: %s", exc)
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._flush_pending_prefs()
        self._stop_timers()
        hb = self.__dict__.get("hero_banner")
        if hb is not None and _qt_valid(hb):
            pause_fn = getattr(hb, "pause_auto_advance", None)
            if callable(pause_fn):
                pause_fn()
            else:
                hb_tmr = getattr(hb, "_auto_timer", None)
                if _qt_valid(hb_tmr):
                    try:
                        hb_tmr.stop()
                    except RuntimeError as exc:
                        _log.debug("stop hero banner timer on close failed: %s", exc)
        super().closeEvent(event)

    def shutdown(self) -> None:
        self._flush_pending_prefs()
        self._shut = True
        self._active_ep_btn = None
        self._continue_card_slots.clear()
        self._continue_card_by_key.clear()
        self._continue_thumb_labels.clear()
        self._watchlist_thumb_labels.clear()
        self._rating_mem_cache.clear()
        self._scandir_cache.clear()
        self._manual_switched_routes_by_ep.clear()
        release_media_focus("cinema")
        self._unhook_player_media_state()
        self._req_gen += 1
        self._play_gen += 1
        self._cancel_playback_workers()
        for ev in list(getattr(self, "_cache_cancel_events", ())):
            ev.set()
        self._cache_cancel_events.clear()
        for rec in list(getattr(self, "_cache_recorders", ())):
            _stop_cache_recorder(rec)
        self._cache_recorders.clear()
        if getattr(self, "_watch_built", False) and self.__dict__.get("player") is not None:
            proxy_obj = getattr(self.player, "_proxy", None)
            for purl in list(getattr(self, "_cache_proxy_urls", ())):
                _release_cache_proxy_url(proxy_obj, purl, unpin=True)
        self._cache_proxy_urls.clear()
        self._stop_timers()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        if hasattr(self, "hero_banner") and _qt_valid(self.hero_banner):
            self.hero_banner.shutdown()
        if hasattr(self, "grid_view") and _qt_valid(self.grid_view) and hasattr(self.grid_view, "shutdown"):
            self.grid_view.shutdown()
        sub_wk = getattr(self, "_auto_sub_worker", None)
        self._auto_sub_worker = None
        if sub_wk is not None:
            if sub_wk in self._active_workers:
                self._active_workers.remove(sub_wk)
            if _qt_valid(sub_wk):
                try:
                    sub_wk.cancel()
                except (RuntimeError, AttributeError) as exc:
                    _log.debug("cancel subtitle worker on shutdown failed: %s", exc)
                try:
                    disconnect_all(sub_wk.done)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _log.debug("disconnect subtitle worker on shutdown failed: %s", exc)
            release(sub_wk)
        for w in list(self._active_workers):
            if _qt_valid(w):
                try:
                    w.cancel()
                except (RuntimeError, AttributeError) as exc:
                    _log.debug("cancel active worker on shutdown failed: %s", exc)
                try:
                    disconnect_all(w.done)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _log.debug("disconnect active worker on shutdown failed: %s", exc)
            release(w)
        self._active_workers.clear()
        self._catalog_worker = None
        pool = getattr(self, "_poster_pool", None)
        self._poster_pool = None
        if pool is not None:
            pool_shutdown = getattr(pool, "shutdown", None)
            if callable(pool_shutdown):
                try:
                    pool_shutdown(wait=False, cancel_futures=True)
                except (RuntimeError, OSError) as exc:
                    _log.debug("poster pool shutdown failed: %s", exc)
        lock = getattr(self, "_poster_sessions_lock", None)
        if lock is not None:
            with lock:
                sessions = list(self._poster_sessions.values())
                self._poster_sessions.clear()
        else:
            sessions = list(self._poster_sessions.values())
            self._poster_sessions.clear()
        for s in sessions:
            try:
                s.close()
            except (OSError, RuntimeError) as exc:
                _log.debug("poster session close failed: %s", exc)
        if getattr(self, "_sources_built", False) and _qt_valid(self.__dict__.get("sources_panel")):
            self.sources_panel.shutdown()
        if getattr(self, "_watch_built", False):
            pwin = self.__dict__.get("_player_win")
            if _qt_valid(pwin):
                pwin.hide()
                pwin.shutdown()
            elif _qt_valid(self.__dict__.get("player")):
                self.player.shutdown()
        self._store.close()

"""Standalone widescreen Cinema player window (Qt6 zero-reparent D3D11 safe).

Top-level and parentless by design: ``CinemaPlayerWidget`` (and its ``QVideoWidget``)
is created inside this window from birth and is never reparented across top-level
windows. Closing the window hides it and stops playback without destroying the
video widget until :meth:`shutdown` runs.
"""
from __future__ import annotations

from collections.abc import Callable
import inspect
import json
import logging
from pathlib import Path
import sqlite3
import threading
import weakref

from PySide6.QtCore import SIGNAL, QEvent, QPoint, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QKeyEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...core import settings as _settings
from ..viewer_media import UI_STATE_FILE
from .cinema_player import CinemaPlayerWidget, _is_text_entry_widget
from .motion import attach_window_frame_clock
from .player_tools import (
    SKIP_MAX_SEC,
    SKIP_MIN_SEC,
    atomic_write_text,
    clamp_rect_to_available_screens,
    clamp_skip_seconds,
    clamp_widget_to_available_screens,
    sanitize_window_geometry_payload,
)
from .theme import studio_theme
from .widgets import StudioCard, ToastBanner, _bind_theme_changed, apply_studio_chrome

_log = logging.getLogger("cozone.cinema_player_window")

MIN_SIZE = QSize(760, 480)
DEFAULT_SIZE = QSize(1180, 720)
DRAWER_WIDTH = 352
WINDOW_STATE_FILE = "cinema_player_window.json"
_GEOMETRY_KEY = "cinema_player/geometry"
_ONTOP_KEY = "cinema_player/on_top"
_PROGRESS_SNAPSHOT_SIGNAL = "progress_snapshot(PyObject,QString,int,QString,QString,int,int)"
_PREFS_CHANGED_SIGNAL = "prefs_changed(QVariantMap)"
_SIGNIFICANT_MODIFIERS = Qt.ShiftModifier | Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier
_FORWARDED_PLAYER_KEYS: frozenset[Qt.Key] = frozenset(
    {
        Qt.Key_M,
        Qt.Key_B,
        Qt.Key_X,
        Qt.Key_C,
        Qt.Key_Z,
        Qt.Key_S,
        Qt.Key_A,
        Qt.Key_I,
        Qt.Key_N,
        Qt.Key_P,
        Qt.Key_Comma,
        Qt.Key_Period,
        Qt.Key_BracketLeft,
        Qt.Key_BracketRight,
        Qt.Key_Backslash,
    }
)
_NON_REPEAT_FORWARDED_KEYS: frozenset[Qt.Key] = frozenset(
    {
        Qt.Key_M,
        Qt.Key_B,
        Qt.Key_X,
        Qt.Key_C,
        Qt.Key_Z,
        Qt.Key_S,
        Qt.Key_A,
        Qt.Key_I,
        Qt.Key_N,
        Qt.Key_P,
        Qt.Key_Backslash,
    }
)
_SHIFT_SYNC_KEYS: frozenset[Qt.Key] = frozenset(
    {
        Qt.Key_BracketLeft,
        Qt.Key_BracketRight,
        Qt.Key_BraceLeft,
        Qt.Key_BraceRight,
    }
)
_CTRL_SYNC_KEYS: frozenset[Qt.Key] = frozenset(
    {
        Qt.Key_BracketLeft,
        Qt.Key_BracketRight,
        Qt.Key_Backslash,
    }
)
_WINDOW_SHORTCUT_OVERRIDE_KEYS: frozenset[Qt.Key] = (
    frozenset({Qt.Key_Space, Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down, Qt.Key_F})
    | _FORWARDED_PLAYER_KEYS
)
_COUNTDOWN_CANCEL_USER_KWARGS: tuple[str, ...] = (
    "by_user",
    "user",
    "user_cancelled",
    "user_initiated",
    "mark_cancelled",
    "mark_ep_cancelled",
    "suppress_episode",
    "suppress_current",
    "cancel_current",
    "cancel_episode",
    "remember_cancelled",
    "announce",
)


def _invoke_countdown_cancel(fn: Callable[..., object]) -> object:
    """Invoke a player's countdown-cancel hook, passing user-cancel bool kwargs when supported."""
    kwargs: dict[str, object] = {}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        for name, param in sig.parameters.items():
            if (
                name in _COUNTDOWN_CANCEL_USER_KWARGS
                and param.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                and isinstance(param.default, bool)
                and param.default is False
            ):
                kwargs[name] = True
    return fn(**kwargs)


class _AsyncProgressWriter:
    """Coalesced single-thread background SQLite writer for standalone watch-progress persistence.

    Periodic 5s watch-progress snapshots are enqueued in O(1) without touching SQLite on the
    Qt UI thread. Multiple updates for the same ``item_key`` coalesce into a single write of
    the latest state, and unchanged snapshots are deduplicated in memory.
    """

    def __init__(self, store_getter: Callable[[], object]) -> None:
        self._store_getter = store_getter
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._thread: threading.Thread | None = None
        self._pending_progress: dict[str, dict[str, object]] = {}
        self._pending_prefs: dict[str, dict[str, object]] = {}
        self._last_written_progress: dict[str, tuple[str, int, str, int, int]] = {}
        self._last_written_prefs: dict[str, tuple[int, int, float, str, int, bool]] = {}
        self._busy = False
        self._stopped = False
        self._writes_completed = 0
        self._write_thread_ids: set[int] = set()

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending_progress) + len(self._pending_prefs)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def writes_completed(self) -> int:
        with self._lock:
            return self._writes_completed

    @property
    def write_thread_ids(self) -> frozenset[int]:
        with self._lock:
            return frozenset(self._write_thread_ids)

    def _ensure_thread_locked(self) -> None:
        if self._stopped:
            return
        if self._thread is None or not self._thread.is_alive():
            th = threading.Thread(
                target=self._worker_loop,
                name="cozone-cinema-progress-writer",
                daemon=True,
            )
            self._thread = th
            th.start()

    def mark_external_progress(
        self,
        item_key: str,
        *,
        route_name: str,
        episode_index: int,
        episode_name: str,
        position_ms: int,
        duration_ms: int,
    ) -> None:
        """Record a snapshot already persisted by an external owner (e.g. CinemaHubPage)."""
        key = str(item_key or "").strip()
        if not key:
            return
        sig = (
            str(route_name or ""),
            max(0, int(episode_index or 0)),
            str(episode_name or ""),
            max(0, int(position_ms or 0)),
            max(0, int(duration_ms or 0)),
        )
        with self._lock:
            self._pending_progress.pop(key, None)
            self._last_written_progress[key] = sig

    def enqueue_progress(
        self,
        item: object,
        *,
        route_name: str,
        episode_index: int,
        episode_name: str,
        episode_url: str,
        position_ms: int,
        duration_ms: int,
    ) -> bool:
        """Coalesce and schedule a non-blocking background watch-progress write."""
        key = str(getattr(item, "key", "") or "").strip()
        pos_i = max(0, int(position_ms or 0))
        dur_i = max(0, int(duration_ms or 0))
        ep_i = max(0, int(episode_index or 0))
        route_s = str(route_name or "")
        ep_s = str(episode_name or "")
        url_s = str(episode_url or "")
        if not key or pos_i <= 0:
            return False
        sig = (route_s, ep_i, ep_s, pos_i, dur_i)
        with self._lock:
            if self._stopped:
                return False
            pending = self._pending_progress.get(key)
            if pending is not None and pending.get("sig") == sig:
                return False
            if pending is None and self._last_written_progress.get(key) == sig:
                return False
            self._pending_progress[key] = {
                "item": item,
                "route_name": route_s,
                "episode_index": ep_i,
                "episode_name": ep_s,
                "episode_url": url_s,
                "position_ms": pos_i,
                "duration_ms": dur_i,
                "sig": sig,
            }
            self._ensure_thread_locked()
            self._cond.notify_all()
            return True

    def enqueue_prefs(
        self,
        item_key: str,
        *,
        skip_intro_sec: int,
        skip_outro_sec: int,
        playback_rate: float,
        aspect_mode: str,
        volume: int,
        muted: bool,
    ) -> bool:
        """Coalesce and schedule a non-blocking background series-prefs write."""
        key = str(item_key or "").strip()
        if not key:
            return False
        sig = (
            int(skip_intro_sec),
            int(skip_outro_sec),
            round(float(playback_rate), 3),
            str(aspect_mode or "fit"),
            int(volume),
            bool(muted),
        )
        with self._lock:
            if self._stopped:
                return False
            pending = self._pending_prefs.get(key)
            if pending is not None and pending.get("sig") == sig:
                return False
            if pending is None and self._last_written_prefs.get(key) == sig:
                return False
            self._pending_prefs[key] = {
                "item_key": key,
                "skip_intro_sec": sig[0],
                "skip_outro_sec": sig[1],
                "playback_rate": sig[2],
                "aspect_mode": sig[3],
                "volume": sig[4],
                "muted": sig[5],
                "sig": sig,
            }
            self._ensure_thread_locked()
            self._cond.notify_all()
            return True

    def _commit_batch(
        self,
        progress_batch: dict[str, dict[str, object]],
        prefs_batch: dict[str, dict[str, object]],
    ) -> None:
        if not progress_batch and not prefs_batch:
            return
        try:
            store = self._store_getter()
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            _log.debug("[E_PROGRESS_WRITER_STORE] %s", exc)
            return
        if store is None:
            return
        tid = threading.get_ident()
        for key, rec in progress_batch.items():
            try:
                existing = store.get_progress(key)
                if (
                    existing is None
                    or existing.position_ms != rec["position_ms"]
                    or existing.episode_index != rec["episode_index"]
                    or existing.episode_name != rec["episode_name"]
                    or existing.route_name != rec["route_name"]
                ):
                    store.record_progress(
                        rec["item"],
                        route_name=rec["route_name"],
                        episode_index=rec["episode_index"],
                        episode_name=rec["episode_name"],
                        episode_url=rec["episode_url"],
                        position_ms=rec["position_ms"],
                        duration_ms=rec["duration_ms"],
                    )
                with self._lock:
                    self._last_written_progress[key] = rec["sig"]  # type: ignore[assignment]
                    self._writes_completed += 1
                    self._write_thread_ids.add(tid)
            except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError) as exc:
                _log.debug("[E_PROGRESS_WRITER_PROG] %s: %s", key, exc)

        for key, pref in prefs_batch.items():
            try:
                store.save_series_prefs(
                    key,
                    skip_intro_sec=pref["skip_intro_sec"],
                    skip_outro_sec=pref["skip_outro_sec"],
                    playback_rate=pref["playback_rate"],
                    aspect_mode=pref["aspect_mode"],
                    volume=pref["volume"],
                    muted=pref["muted"],
                )
                with self._lock:
                    self._last_written_prefs[key] = pref["sig"]  # type: ignore[assignment]
                    self._writes_completed += 1
                    self._write_thread_ids.add(tid)
            except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError) as exc:
                _log.debug("[E_PROGRESS_WRITER_PREFS] %s: %s", key, exc)

    def _worker_loop(self) -> None:
        while True:
            with self._lock:
                while not self._pending_progress and not self._pending_prefs and not self._stopped:
                    self._cond.wait(timeout=0.5)
                if not self._pending_progress and not self._pending_prefs and self._stopped:
                    return
                prog_batch = self._pending_progress
                pref_batch = self._pending_prefs
                self._pending_progress = {}
                self._pending_prefs = {}
                self._busy = True
            try:
                self._commit_batch(prog_batch, pref_batch)
            finally:
                with self._lock:
                    self._busy = False
                    self._cond.notify_all()

    def flush_sync(self, timeout: float = 3.0) -> bool:
        """Wait until all queued progress & prefs writes are committed on the writer thread."""
        with self._lock:
            has_work = bool(self._pending_progress or self._pending_prefs or self._busy)
            if not has_work:
                return True
            if self._stopped:
                prog_batch = self._pending_progress
                pref_batch = self._pending_prefs
                self._pending_progress = {}
                self._pending_prefs = {}
            else:
                self._ensure_thread_locked()
                self._cond.notify_all()
                import time as _time

                deadline = _time.monotonic() + max(0.1, float(timeout))
                while self._pending_progress or self._pending_prefs or self._busy:
                    rem = deadline - _time.monotonic()
                    if rem <= 0.0:
                        return False
                    self._cond.wait(timeout=rem)
                return True
        self._commit_batch(prog_batch, pref_batch)
        return True

    def shutdown(self, timeout: float = 3.0) -> None:
        """Drain pending writes and cleanly join the single background writer thread."""
        self.flush_sync(timeout=timeout)
        with self._lock:
            self._stopped = True
            self._cond.notify_all()
            th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(0.1, float(timeout)))
        with self._lock:
            self._thread = None

try:
    from .motion import _qt_valid as _qt_valid
except ImportError:  # pragma: no cover
    def _qt_valid(obj: object) -> bool:
        if obj is None:
            return False
        try:
            from shiboken6 import isValid

            return bool(isValid(obj))
        except (ImportError, TypeError):
            return True


def clamp_to_available_screen(
    rect: QRect,
    *,
    screens=None,
    primary_screen=None,
    min_size: QSize = MIN_SIZE,
    saved_dpr: float | None = None,
) -> QRect:
    """Clamp a window geometry rectangle cleanly inside a visible screen's ``availableGeometry()``."""
    return clamp_rect_to_available_screens(
        rect,
        screens=screens,
        primary_screen=primary_screen,
        min_size=min_size,
        default_size=DEFAULT_SIZE,
        saved_dpr=saved_dpr,
    )


def clamp_geometry_to_screen(
    rect: QRect,
    screen,
    *,
    min_size: QSize = MIN_SIZE,
    saved_dpr: float | None = None,
) -> QRect:
    """Clamp a window geometry rectangle cleanly inside ``screen.availableGeometry()``."""
    if screen is None:
        return QRect(rect)
    return clamp_to_available_screen(
        rect,
        screens=[screen],
        primary_screen=screen,
        min_size=min_size,
        saved_dpr=saved_dpr,
    )


class CinemaPlayerWindow(QWidget):
    """Standalone widescreen player window owning CinemaPlayerWidget & slide-over drawer."""

    _FORWARDED_PLAYER_KEYS: frozenset[Qt.Key] = _FORWARDED_PLAYER_KEYS
    _NON_REPEAT_FORWARDED_KEYS: frozenset[Qt.Key] = _NON_REPEAT_FORWARDED_KEYS
    _SHIFT_SYNC_KEYS: frozenset[Qt.Key] = _SHIFT_SYNC_KEYS
    _CTRL_SYNC_KEYS: frozenset[Qt.Key] = _CTRL_SYNC_KEYS

    closed_by_user = Signal()
    back_requested = Signal()
    drawer_toggle_requested = Signal()
    drawer_close_requested = Signal()
    fullscreen_changed = Signal(bool)

    def __init__(
        self,
        host_obj,
        parent_window: QWidget | None = None,
        *,
        base_dir: Path | None = None,
    ) -> None:
        super().__init__(None, Qt.Window)
        self.setObjectName("cinemaPlayerWindow")
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setMinimumSize(MIN_SIZE)
        self.resize(DEFAULT_SIZE)
        self.setWindowTitle("在线影院 · 播放窗口")

        self._host = host_obj
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self._parent_ref = weakref.ref(parent_window) if parent_window is not None else (lambda: None)
        self._media_key_handler: Callable[[object], bool] | None = None
        self._init_done = False
        self._placed = False
        self._user_geometry_dirty = False
        self._normal_geometry: QRect | None = None
        self._last_saved_state: dict[str, object] | None = None
        self._toggling_on_top = False
        self._key_filter_installed = False
        self._closing = False
        self._shut = False
        self._fullscreen = False
        self._was_maximized = False
        self._drawer_open = False
        self._progress_store = None
        self._progress_writer = _AsyncProgressWriter(self._ensure_progress_store)
        self._progress_signal_bound = False
        self._prefs_signal_bound = False
        self._top_bar_filter_installed = False
        self._syncing_skip_spins = False
        self._screen_signals_bound = False
        self._tracked_screen = None
        self._minimized_suspended = False
        self._minimized_sub_state: tuple[bool, str] = (False, "")
        self._minimized_tool_overlays: list[weakref.ReferenceType[QWidget]] = []

        attach_window_frame_clock(self, getattr(host_obj, "s", None))

        self._watch_lay = QHBoxLayout(self)
        self._watch_lay.setContentsMargins(10, 6, 10, 8)
        self._watch_lay.setSpacing(10)

        self._left_lay = QVBoxLayout()
        self._left_lay.setContentsMargins(0, 0, 0, 0)
        self._left_lay.setSpacing(4)

        self._watch_hdr = QWidget(self)
        self._watch_hdr.setObjectName("cinemaWatchHdr")
        self._watch_hdr.setAttribute(Qt.WA_StyledBackground, True)
        self._watch_hdr.setFixedHeight(32)
        hdr_lay = QHBoxLayout(self._watch_hdr)
        hdr_lay.setContentsMargins(2, 0, 2, 0)
        hdr_lay.setSpacing(8)

        self.back_btn = QPushButton("‹ 返回海报墙", self._watch_hdr)
        self.back_btn.setObjectName("cinemaWatchBackBtn")
        self.back_btn.setProperty("tier", "ghost")
        self.back_btn.setFixedHeight(28)
        self.back_btn.setFocusPolicy(Qt.NoFocus)
        self.back_btn.setCursor(Qt.PointingHandCursor)
        self.back_btn.setToolTip("停止并返回片库")
        self.back_btn.clicked.connect(self.back_requested.emit)
        hdr_lay.addWidget(self.back_btn)

        self.watch_title_lbl = QLabel("未选择影片", self._watch_hdr)
        self.watch_title_lbl.setProperty("role", "title")
        self.watch_title_lbl.setTextFormat(Qt.PlainText)
        self.watch_title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        hdr_lay.addWidget(self.watch_title_lbl, 1)

        self.drawer_toggle_btn = QPushButton("选集 / 线路", self._watch_hdr)
        self.drawer_toggle_btn.setObjectName("cinemaDrawerToggleBtn")
        self.drawer_toggle_btn.setProperty("tier", "primary")
        self.drawer_toggle_btn.setProperty("pill", True)
        self.drawer_toggle_btn.setCheckable(True)
        self.drawer_toggle_btn.setFixedHeight(28)
        self.drawer_toggle_btn.setFocusPolicy(Qt.NoFocus)
        self.drawer_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.drawer_toggle_btn.setIconSize(QSize(14, 14))
        self.drawer_toggle_btn.setToolTip("打开选集与线路面板")
        self.drawer_toggle_btn.clicked.connect(self._request_drawer_toggle)
        hdr_lay.addWidget(self.drawer_toggle_btn)

        self.watchlist_btn = QPushButton("加入追剧单", self._watch_hdr)
        self.watchlist_btn.setObjectName("cinemaWatchlistBtn")
        self.watchlist_btn.setProperty("pill", True)
        self.watchlist_btn.setFixedHeight(28)
        self.watchlist_btn.setFocusPolicy(Qt.NoFocus)
        self.watchlist_btn.setCursor(Qt.PointingHandCursor)
        self.watchlist_btn.setToolTip("加入或移出追剧单")
        hdr_lay.addWidget(self.watchlist_btn)

        self.search_4k_btn = QPushButton("搜 4K 原盘", self._watch_hdr)
        self.search_4k_btn.setObjectName("cinemaSearch4kBtn")
        self.search_4k_btn.setProperty("tier", "ghost")
        self.search_4k_btn.setProperty("pill", True)
        self.search_4k_btn.setFixedHeight(28)
        self.search_4k_btn.setFocusPolicy(Qt.NoFocus)
        self.search_4k_btn.setCursor(Qt.PointingHandCursor)
        self.search_4k_btn.setToolTip("搜索 4K 原盘（网盘或磁力）")
        hdr_lay.addWidget(self.search_4k_btn)

        self.pin_btn = QPushButton("", self._watch_hdr)
        self.pin_btn.setObjectName("cinemaWindowPinBtn")
        self.pin_btn.setProperty("chrome", "tool")
        self.pin_btn.setProperty("tier", "ghost")
        self.pin_btn.setProperty("iconOnly", True)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setFixedSize(28, 28)
        self.pin_btn.setIconSize(QSize(14, 14))
        self.pin_btn.setFocusPolicy(Qt.NoFocus)
        self.pin_btn.setCursor(Qt.PointingHandCursor)
        self.pin_btn.setToolTip("窗口置顶")
        self.pin_btn.setAccessibleName("窗口置顶")
        self.pin_btn.clicked.connect(lambda _c=False: self.set_on_top(self.pin_btn.isChecked()))
        hdr_lay.addWidget(self.pin_btn)

        self._left_lay.addWidget(self._watch_hdr)

        # Build CinemaPlayerWidget directly inside this top-level window from birth (zero reparent).
        self.player = CinemaPlayerWidget(host_obj, self)
        if self._base_dir is not None:
            self.player.set_prefs_dir(self._base_dir)
        self.player.set_hidden_actions({"widescreen"})
        top_bar = getattr(self.player, "_top_bar", None)
        if top_bar is not None and _qt_valid(top_bar):
            top_bar.installEventFilter(self)
            self._top_bar_filter_installed = True
        self._sync_single_header_chrome()
        self._left_lay.addWidget(self.player, 1)
        self._watch_lay.addLayout(self._left_lay, 1)

        # Slide-over right drawer for episodes, routes, caching & synopsis (hidden by default -> widescreen).
        self._watch_side = StudioCard(self, padding=(14, 12, 14, 12), spacing=8)
        self._watch_side.setObjectName("cinemaSideDrawer")
        self._watch_side.setFixedWidth(DRAWER_WIDTH)
        self._fs_drawer = self._watch_side

        drawer_hdr = QHBoxLayout()
        drawer_hdr.setContentsMargins(0, 0, 0, 2)
        drawer_hdr.setSpacing(6)
        self._drawer_title_lbl = QLabel("选集与线路", self._watch_side)
        self._drawer_title_lbl.setProperty("role", "section")
        self._drawer_title_lbl.setTextFormat(Qt.PlainText)
        drawer_hdr.addWidget(self._drawer_title_lbl, 1)

        self.drawer_close_btn = QPushButton("", self._watch_side)
        self.drawer_close_btn.setObjectName("cinemaDrawerCloseBtn")
        self.drawer_close_btn.setProperty("chrome", "tool")
        self.drawer_close_btn.setProperty("tier", "ghost")
        self.drawer_close_btn.setProperty("iconOnly", True)
        self.drawer_close_btn.setFixedSize(26, 26)
        self.drawer_close_btn.setIconSize(QSize(13, 13))
        self.drawer_close_btn.setFocusPolicy(Qt.NoFocus)
        self.drawer_close_btn.setCursor(Qt.PointingHandCursor)
        self.drawer_close_btn.setToolTip("收起面板")
        self.drawer_close_btn.setAccessibleName("收起面板")
        self.drawer_close_btn.clicked.connect(self._request_drawer_close)
        drawer_hdr.addWidget(self.drawer_close_btn)
        self._watch_side.body_layout().addLayout(drawer_hdr)

        skip_row = QHBoxLayout()
        skip_row.setContentsMargins(0, 0, 0, 2)
        skip_row.setSpacing(6)
        intro_lbl = QLabel("跳片头", self._watch_side)
        intro_lbl.setProperty("role", "muted")
        intro_lbl.setTextFormat(Qt.PlainText)
        skip_row.addWidget(intro_lbl)

        self.skip_intro_spin = QSpinBox(self._watch_side)
        self.skip_intro_spin.setObjectName("cinemaSkipIntroSpin")
        self.skip_intro_spin.setRange(SKIP_MIN_SEC, SKIP_MAX_SEC)
        self.skip_intro_spin.setSingleStep(5)
        self.skip_intro_spin.setSuffix("s")
        self.skip_intro_spin.setFixedHeight(26)
        self.skip_intro_spin.setToolTip("跳过片头秒数（0-180s）")
        self.skip_intro_spin.setAccessibleName("跳过片头秒数")
        self.skip_intro_spin.valueChanged.connect(self._on_drawer_skip_changed)
        skip_row.addWidget(self.skip_intro_spin, 1)

        outro_lbl = QLabel("跳片尾", self._watch_side)
        outro_lbl.setProperty("role", "muted")
        outro_lbl.setTextFormat(Qt.PlainText)
        skip_row.addWidget(outro_lbl)

        self.skip_outro_spin = QSpinBox(self._watch_side)
        self.skip_outro_spin.setObjectName("cinemaSkipOutroSpin")
        self.skip_outro_spin.setRange(SKIP_MIN_SEC, SKIP_MAX_SEC)
        self.skip_outro_spin.setSingleStep(5)
        self.skip_outro_spin.setSuffix("s")
        self.skip_outro_spin.setFixedHeight(26)
        self.skip_outro_spin.setToolTip("跳过片尾秒数（0-180s）")
        self.skip_outro_spin.setAccessibleName("跳过片尾秒数")
        self.skip_outro_spin.valueChanged.connect(self._on_drawer_skip_changed)
        skip_row.addWidget(self.skip_outro_spin, 1)
        self._watch_side.body_layout().addLayout(skip_row)

        self.player.prefs_changed.connect(self._sync_skip_spins_from_player)
        self._prefs_signal_bound = True
        self.player.progress_snapshot.connect(self._on_player_progress_snapshot)
        self._progress_signal_bound = True
        self.player.playback_generation_changed.connect(self._sync_skip_spins_from_player)
        self.player.fullscreen_toggled.connect(self._on_player_fullscreen_toggled)

        self._watch_side.hide()
        self._watch_lay.addWidget(self._watch_side)

        self.toast = ToastBanner(self)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        apply_studio_chrome(self, animate=False)
        self._load_window_state()
        self._bind_screen_signals()
        self._init_done = True

    # ------------------------------------------------------------------ state & geometry
    def _effective_base_dir(self) -> Path:
        return self._base_dir if self._base_dir is not None else _settings.app_dir()

    def _ui_settings(self) -> QSettings:
        root = self._effective_base_dir()
        return QSettings(str(Path(root) / UI_STATE_FILE), QSettings.IniFormat)

    def _window_state_path(self) -> Path:
        return Path(self._effective_base_dir()) / WINDOW_STATE_FILE

    def _bind_screen_signals(self) -> None:
        app = QGuiApplication.instance()
        if app is not None and not self._screen_signals_bound:
            self._screen_signals_bound = True
            for sig_name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
                sig = getattr(app, sig_name, None)
                if sig is not None:
                    try:
                        sig.connect(self._on_screens_changed)
                    except (RuntimeError, TypeError):
                        pass
        self._rebind_tracked_screen()

    def _rebind_tracked_screen(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        new_scr = self.screen() if hasattr(self, "screen") else None
        if new_scr is None:
            new_scr = QApplication.primaryScreen()
        if new_scr is self._tracked_screen:
            return
        self._unbind_tracked_screen()
        if new_scr is not None and _qt_valid(new_scr):
            self._tracked_screen = new_scr
            for sig_name in ("availableGeometryChanged", "logicalDotsPerInchChanged", "physicalDotsPerInchChanged"):
                sig = getattr(new_scr, sig_name, None)
                if sig is not None:
                    try:
                        sig.connect(self._on_screens_changed)
                    except (RuntimeError, TypeError):
                        pass

    def _unbind_tracked_screen(self) -> None:
        scr, self._tracked_screen = self._tracked_screen, None
        if scr is not None and _qt_valid(scr):
            for sig_name in ("availableGeometryChanged", "logicalDotsPerInchChanged", "physicalDotsPerInchChanged"):
                sig = getattr(scr, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(self._on_screens_changed)
                    except (RuntimeError, TypeError):
                        pass

    def _unbind_screen_signals(self) -> None:
        self._unbind_tracked_screen()
        if self._screen_signals_bound:
            self._screen_signals_bound = False
            app = QGuiApplication.instance()
            if app is not None and _qt_valid(app):
                for sig_name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
                    sig = getattr(app, sig_name, None)
                    if sig is not None:
                        try:
                            sig.disconnect(self._on_screens_changed)
                        except (RuntimeError, TypeError):
                            pass

    def _on_screens_changed(self, *_args) -> None:
        if self._shut or not _qt_valid(self):
            return
        self._rebind_tracked_screen()
        if self._fullscreen or self.isFullScreen() or self.isMinimized():
            return
        if self._placed or self.isVisible():
            self.clamp_to_available_screen()

    def clamp_to_available_screen(
        self,
        *,
        screens=None,
        primary_screen=None,
        rect: QRect | None = None,
        saved_dpr: float | None = None,
    ) -> QRect:
        """Clamp window size and position safely inside an available screen's geometry."""
        if not _qt_valid(self):
            return QRect()
        target_rect = QRect(rect) if rect is not None else QRect(self.geometry())
        prim = primary_screen if primary_screen is not None else self._target_screen(target_rect)
        apply_geo = not self._fullscreen and not self.isFullScreen() and not self.isMinimized()
        clamped = clamp_widget_to_available_screens(
            self,
            screens=screens,
            primary_screen=prim,
            rect=target_rect,
            min_size=MIN_SIZE,
            default_size=DEFAULT_SIZE,
            saved_dpr=saved_dpr,
            apply_geometry=apply_geo,
        )
        if apply_geo and not self.isMaximized() and clamped.isValid():
            self._normal_geometry = QRect(clamped)
        return clamped

    def prefetch_next_episode(self, *, background: bool = True) -> str:
        """Trigger low-priority background prefetch for the next episode on the current route."""
        if self._shut or not _qt_valid(self) or not hasattr(self, "player") or not _qt_valid(self.player):
            return ""
        return self.player.prefetch_next_episode(background=background)

    def cancel_next_episode_prefetch(self) -> int:
        """Cancel any pending or cached next-episode prefetch and release its proxy session."""
        if not hasattr(self, "player") or not _qt_valid(self.player):
            return 0
        return self.player.cancel_next_episode_prefetch(reset_emitted=True)

    def _ensure_progress_store(self):
        if self._progress_store is None:
            from ...core.cinema_store import CinemaStore

            self._progress_store = CinemaStore(self._effective_base_dir())
        return self._progress_store

    def _close_progress_store(self) -> None:
        store, self._progress_store = self._progress_store, None
        if store is not None:
            try:
                store.close()
            except (OSError, sqlite3.Error, RuntimeError) as exc:
                _log.debug("[E_PROGRESS_STORE_CLOSE] %s", exc)

    def _has_external_progress_owner(self) -> bool:
        """Return True when an owner (e.g. CinemaHubPage) already persists ``progress_snapshot``."""
        if not hasattr(self, "player") or not _qt_valid(self.player):
            return False
        try:
            count = int(self.player.receivers(SIGNAL(_PROGRESS_SNAPSHOT_SIGNAL)))
        except (RuntimeError, TypeError, ValueError):
            count = 0
        own = 1 if self._progress_signal_bound else 0
        return count > own

    def _has_external_prefs_owner(self) -> bool:
        """Return True when an owner (e.g. CinemaHubPage) already persists ``prefs_changed``."""
        if not hasattr(self, "player") or not _qt_valid(self.player):
            return False
        try:
            count = int(self.player.receivers(SIGNAL(_PREFS_CHANGED_SIGNAL)))
        except (RuntimeError, TypeError, ValueError):
            count = 0
        own = 1 if self._prefs_signal_bound else 0
        return count > own

    def _on_player_progress_snapshot(
        self,
        item: object,
        route_name: str,
        ep_index: int,
        ep_name: str,
        ep_url: str,
        pos_ms: int,
        dur_ms: int,
    ) -> None:
        """Offload periodic 5s standalone watch-progress writes to the coalesced background writer.

        When owned by CinemaHubPage (which already receives ``progress_snapshot`` and persists to
        its own ``CinemaStore``), duplicate SQLite writes on ``_progress_store`` are skipped.
        """
        if self._shut or not _qt_valid(self) or item is None:
            return
        pos_i = max(0, int(pos_ms or 0))
        dur_i = max(0, int(dur_ms or 0))
        if pos_i <= 0:
            return
        if self._has_external_progress_owner():
            self._progress_writer.mark_external_progress(
                str(getattr(item, "key", "") or ""),
                route_name=route_name,
                episode_index=ep_index,
                episode_name=ep_name,
                position_ms=pos_i,
                duration_ms=dur_i,
            )
            return
        self._progress_writer.enqueue_progress(
            item,
            route_name=route_name,
            episode_index=ep_index,
            episode_name=ep_name,
            episode_url=ep_url,
            position_ms=pos_i,
            duration_ms=dur_i,
        )

    def _sync_skip_spins_from_player(self, *_args) -> None:
        if self._shut or self._syncing_skip_spins or not _qt_valid(self) or not _qt_valid(self.player):
            return
        intro = clamp_skip_seconds(getattr(self.player, "_skip_intro_sec", 0))
        outro = clamp_skip_seconds(getattr(self.player, "_skip_outro_sec", 0))
        self._syncing_skip_spins = True
        try:
            if _qt_valid(self.skip_intro_spin) and self.skip_intro_spin.value() != intro:
                self.skip_intro_spin.setValue(intro)
            if _qt_valid(self.skip_outro_spin) and self.skip_outro_spin.value() != outro:
                self.skip_outro_spin.setValue(outro)
        finally:
            self._syncing_skip_spins = False

    def _on_drawer_skip_changed(self, _val: int = 0) -> None:
        if self._shut or self._syncing_skip_spins or not _qt_valid(self) or not _qt_valid(self.player):
            return
        self.player.set_series_skip_prefs(
            self.skip_intro_spin.value(),
            self.skip_outro_spin.value(),
            announce=False,
        )

    def flush_playback_progress(self) -> int:
        """Flush last valid watch progress & per-series skip prefs cleanly before close/shutdown.

        Deduplicates SQLite writes when an external owner (CinemaHubPage) already handles
        ``progress_snapshot``; otherwise drains the coalesced single-thread writer synchronously
        before returning so no playback position is lost on exit.
        """
        if not hasattr(self, "player") or not _qt_valid(self.player):
            return 0
        player = self.player
        if player.is_live_mode():
            return 0
        item = getattr(player, "_cur_item", None)
        route = getattr(player, "_cur_route", None)
        ep = getattr(player, "_cur_episode", None)
        if item is None or route is None or ep is None:
            return 0
        pos_ms = player.flush_progress(force=True)
        dur_ms = max(0, int(getattr(player, "_dur_ms", 0) or 0))
        if dur_ms <= 0 and hasattr(player, "_sync_mp_duration_if_needed"):
            try:
                dur_ms = max(0, int(player._sync_mp_duration_if_needed() or 0))
            except (RuntimeError, ValueError, TypeError) as exc:
                _log.debug("[E_PROGRESS_DUR_SYNC] %s", exc)
                dur_ms = 0
        if pos_ms <= 0 and dur_ms <= 0:
            return 0
        has_ext_progress = self._has_external_progress_owner()
        has_ext_prefs = self._has_external_prefs_owner()
        if not has_ext_progress and pos_ms > 0:
            self._progress_writer.enqueue_progress(
                item,
                route_name=route.name,
                episode_index=ep.index,
                episode_name=ep.name,
                episode_url=str(getattr(player, "_cur_raw_url", "") or ep.url),
                position_ms=pos_ms,
                duration_ms=dur_ms,
            )
        if not has_ext_prefs:
            intro_s = clamp_skip_seconds(getattr(player, "_skip_intro_sec", 0))
            outro_s = clamp_skip_seconds(getattr(player, "_skip_outro_sec", 0))
            if intro_s > 0 or outro_s > 0:
                rate = float(player._RATES[getattr(player, "_rate_idx", 2)])
                aspect = str(player._ASPECTS[getattr(player, "_aspect_idx", 0)][0])
                vol = int(player.vol_slider.value()) if _qt_valid(player.vol_slider) else 85
                muted = bool(player.mute_btn.isChecked()) if _qt_valid(player.mute_btn) else False
                self._progress_writer.enqueue_prefs(
                    item.key,
                    skip_intro_sec=intro_s,
                    skip_outro_sec=outro_s,
                    playback_rate=rate,
                    aspect_mode=aspect,
                    volume=vol,
                    muted=muted,
                )
        if not has_ext_progress or not has_ext_prefs:
            self._progress_writer.flush_sync()
        return pos_ms

    def _target_screen(self, preferred_rect: QRect | None = None):
        if preferred_rect is not None and preferred_rect.isValid():
            scr = QApplication.screenAt(preferred_rect.center())
            if scr is not None:
                return scr
        parent = self._parent_ref()
        if parent is not None and _qt_valid(parent):
            try:
                scr = parent.screen()
                if scr is not None:
                    return scr
            except RuntimeError:
                pass
        return self.screen() or QApplication.primaryScreen()

    def _load_window_state(self) -> None:
        loaded_geo = False
        loaded_ontop: bool | None = None
        try:
            fp = self._window_state_path()
            if fp.is_file():
                data = json.loads(fp.read_text(encoding="utf-8"))
                raw_rect, saved_dpr, parsed_ontop = sanitize_window_geometry_payload(data)
                if raw_rect is not None:
                    clamped = self.clamp_to_available_screen(rect=raw_rect, saved_dpr=saved_dpr)
                    self._normal_geometry = QRect(clamped)
                    self._placed = True
                    loaded_geo = True
                if parsed_ontop is not None:
                    loaded_ontop = parsed_ontop
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            _log.debug("[E_WIN_STATE_LOAD_JSON] %s", exc)
        try:
            st = self._ui_settings()
            if not loaded_geo:
                geo = st.value(_GEOMETRY_KEY)
                if geo is not None and self.restoreGeometry(geo):
                    clamped = self.clamp_to_available_screen()
                    self._normal_geometry = QRect(clamped)
                    self._placed = True
                    loaded_geo = True
            if loaded_ontop is None:
                loaded_ontop = str(st.value(_ONTOP_KEY, "")).lower() in ("1", "true")
            if loaded_ontop:
                self.pin_btn.setChecked(True)
                self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
                self._refresh_header_icons()
            if loaded_geo and self._normal_geometry is not None:
                g = self._normal_geometry
                scr = self._target_screen(g)
                dpr = round(float(scr.devicePixelRatio()), 3) if scr is not None else 1.0
                self._last_saved_state = {
                    "x": int(g.x()),
                    "y": int(g.y()),
                    "width": int(g.width()),
                    "height": int(g.height()),
                    "on_top": bool(self.on_top),
                    "dpr": dpr,
                }
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            _log.debug("[E_WIN_STATE_LOAD_INI] %s", exc)

    def _save_window_state(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        if not (self._placed or self._user_geometry_dirty or self.size() != DEFAULT_SIZE or self.on_top):
            return
        try:
            if not self._fullscreen and not self.isFullScreen() and not self.isMinimized() and not self.isMaximized():
                rect = QRect(self.geometry())
                self._normal_geometry = QRect(rect)
            elif self._normal_geometry is not None and self._normal_geometry.isValid():
                rect = QRect(self._normal_geometry)
            else:
                rect = QRect(self.geometry())
            scr = self._target_screen(rect)
            dpr = round(float(scr.devicePixelRatio()), 3) if scr is not None else 1.0
            payload: dict[str, object] = {
                "x": int(rect.x()),
                "y": int(rect.y()),
                "width": int(rect.width()),
                "height": int(rect.height()),
                "on_top": bool(self.on_top),
                "dpr": dpr,
            }
            fp = self._window_state_path()
            ini_fp = Path(self._effective_base_dir()) / UI_STATE_FILE
            if payload == self._last_saved_state and fp.is_file() and ini_fp.is_file():
                return
            atomic_write_text(
                fp,
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
                allow_overwrite=True,
                min_bytes=2,
            )
            st = self._ui_settings()
            if not self._fullscreen and self.isWindow() and not self.isMinimized():
                st.setValue(_GEOMETRY_KEY, self.saveGeometry())
            st.setValue(_ONTOP_KEY, "1" if self.on_top else "0")
            st.sync()
            self._last_saved_state = dict(payload)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            _log.debug("[E_WIN_STATE_SAVE] %s", exc)

    def _place(self) -> None:
        if self._placed:
            self.clamp_to_available_screen()
            return
        self._placed = True
        screen = self._target_screen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        parent = self._parent_ref()
        if self._user_geometry_dirty or self.size() != DEFAULT_SIZE:
            self.clamp_to_available_screen(primary_screen=screen)
            self._normal_geometry = QRect(self.geometry())
            return
        size = DEFAULT_SIZE.boundedTo(avail.size()).expandedTo(
            QSize(min(MIN_SIZE.width(), avail.width()), min(MIN_SIZE.height(), avail.height()))
        )
        center = (
            parent.frameGeometry().center()
            if (parent is not None and _qt_valid(parent) and parent.isVisible())
            else avail.center()
        )
        rect = QRect(0, 0, size.width(), size.height())
        rect.moveCenter(center)
        clamped = self.clamp_to_available_screen(primary_screen=screen, rect=rect)
        self._normal_geometry = QRect(clamped)

    # ------------------------------------------------------------------ presentation & chrome
    def set_media_key_handler(self, handler: Callable[[object], bool] | None) -> None:
        self._media_key_handler = handler

    def set_title(self, title: str) -> None:
        clean = str(title or "").strip()
        self.watch_title_lbl.setText(clean or "未选择影片")
        self.setWindowTitle(f"{clean} · 在线影院" if clean else "在线影院 · 播放窗口")

    def present(self, *, activate: bool = True) -> None:
        if self._shut:
            return
        self._place()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        if activate:
            self.activateWindow()
            self.player.setFocus()

    def hide_for_navigation(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        self._remove_key_filter()
        self._save_window_state()
        self.clear_toasts()
        if self._fullscreen:
            self.set_fullscreen(False)
        if hasattr(self, "player") and _qt_valid(self.player):
            self.player.cancel_next_episode_prefetch(reset_emitted=True)
            self.player.suspend_idle_timers(flush=True, remember_for_show=True)
        if not self.isHidden():
            self.hide()

    @property
    def on_top(self) -> bool:
        return bool(self.windowFlags() & Qt.WindowStaysOnTopHint)

    def set_on_top(self, on: bool) -> None:
        want = bool(on)
        self.pin_btn.blockSignals(True)
        self.pin_btn.setChecked(want)
        self.pin_btn.blockSignals(False)
        visible = self.isVisible()
        if self.on_top != want:
            self._toggling_on_top = True
            try:
                self.setWindowFlag(Qt.WindowStaysOnTopHint, want)
                if visible:
                    self.show()
                    self.raise_()
            finally:
                self._toggling_on_top = False
        self._refresh_header_icons()
        self._save_window_state()

    def _sync_single_header_chrome(self, *, fullscreen: bool | None = None) -> None:
        """Keep a single sleek top header in windowed mode without duplicating player._top_bar."""
        if self._shut or not _qt_valid(self):
            return
        player_fs = bool(hasattr(self, "player") and _qt_valid(self.player) and self.player.is_fullscreen)
        fs = bool(self._fullscreen or player_fs) if fullscreen is None else bool(fullscreen)
        if _qt_valid(self._watch_hdr):
            self._watch_hdr.setVisible(not fs)
        if hasattr(self, "player") and _qt_valid(self.player):
            top_bar = getattr(self.player, "_top_bar", None)
            top_back = getattr(self.player, "top_back_btn", None)
            root_lay = getattr(self.player, "_root_lay", None)
            if not fs:
                if top_bar is not None and _qt_valid(top_bar):
                    top_bar.setVisible(False)
                if top_back is not None and _qt_valid(top_back):
                    top_back.setVisible(False)
                if root_lay is not None and _qt_valid(root_lay):
                    root_lay.setContentsMargins(0, 0, 0, 0)

    def _sync_floating_overlays(self) -> None:
        """Immediately sync floating subtitle, OSD, and scrub-popup positions with the video stage."""
        if self._shut or not _qt_valid(self) or not hasattr(self, "player") or not _qt_valid(self.player):
            return
        player = self.player
        anchor = getattr(player, "_stage_stack", None)
        if anchor is None or not _qt_valid(anchor):
            anchor = player
        if not _qt_valid(anchor):
            return
        aw = max(1, int(anchor.width()))
        ah = max(1, int(anchor.height()))

        sub = getattr(player, "_subtitle_overlay", None)
        if sub is not None and _qt_valid(sub):
            sub_active = (not sub.isHidden()) or (
                bool(sub.text().strip()) and getattr(player, "_sub_track", None) is not None
            )
            if sub_active:
                try:
                    max_w = max(240, int(aw * 0.86))
                    if sub.maximumWidth() != max_w:
                        sub.setMaximumWidth(max_w)
                    bottom_inset = 28
                    if self._fullscreen or player.is_fullscreen:
                        inset_probe = getattr(player, "_subtitle_bottom_inset_px", None)
                        if callable(inset_probe):
                            try:
                                bottom_inset = max(16, int(inset_probe()))
                            except (RuntimeError, TypeError, ValueError):
                                bottom_inset = 28
                        elif isinstance(inset_probe, int) and not isinstance(inset_probe, bool):
                            bottom_inset = max(16, inset_probe)
                    bottom_center = anchor.mapToGlobal(QPoint(aw // 2, max(16, ah - bottom_inset)))
                    sub.move(bottom_center.x() - sub.width() // 2, bottom_center.y() - sub.height())
                    if not sub.isHidden():
                        sub.raise_()
                except RuntimeError:
                    pass

        osd = getattr(player, "_osd", None)
        if osd is not None and _qt_valid(osd):
            hide_tmr = getattr(osd, "_hide_timer", None)
            osd_active = (not osd.isHidden()) or (
                bool(osd.text().strip()) and _qt_valid(hide_tmr) and hide_tmr.isActive()
            )
            if osd_active:
                try:
                    top_center = anchor.mapToGlobal(QPoint(aw // 2, 26))
                    osd.move(top_center.x() - osd.width() // 2, top_center.y())
                    if not osd.isHidden():
                        osd.raise_()
                except RuntimeError:
                    pass

        popup = getattr(player, "_scrub_bubble_popup", None)
        bubble = getattr(player, "_scrub_bubble", None)
        if popup is not None and _qt_valid(popup) and not popup.isHidden() and _qt_valid(bubble):
            try:
                popup.move(player.mapToGlobal(bubble.pos()))
            except RuntimeError:
                pass

    def _request_drawer_toggle(self) -> None:
        has_owner = False
        try:
            has_owner = self.receivers(SIGNAL("drawer_toggle_requested()")) > 0
        except (RuntimeError, TypeError):
            has_owner = False
        self.drawer_toggle_requested.emit()
        if not has_owner:
            self.set_drawer_open(not self._drawer_open)

    def _request_drawer_close(self) -> None:
        has_owner = False
        try:
            has_owner = self.receivers(SIGNAL("drawer_close_requested()")) > 0
        except (RuntimeError, TypeError):
            has_owner = False
        self.drawer_close_requested.emit()
        if not has_owner or not self._watch_side.isHidden():
            self.set_drawer_open(False)

    def _on_player_fullscreen_toggled(self, active: bool) -> None:
        if not self._shut and _qt_valid(self):
            self.set_fullscreen(bool(active))

    @property
    def drawer_open(self) -> bool:
        return bool(self._drawer_open and not self._watch_side.isHidden())

    def set_drawer_open(self, open_flag: bool) -> None:
        want = bool(open_flag)
        self._drawer_open = want
        self._watch_side.setVisible(want)
        self.drawer_toggle_btn.blockSignals(True)
        self.drawer_toggle_btn.setChecked(want)
        self.drawer_toggle_btn.blockSignals(False)
        self._refresh_header_icons()

    def set_fullscreen(self, active: bool) -> None:
        fs = bool(active)
        if fs:
            self._watch_lay.setContentsMargins(0, 0, 0, 0)
            self._watch_lay.setSpacing(0)
        else:
            self._watch_lay.setContentsMargins(10, 6, 10, 8)
            self._watch_lay.setSpacing(10)
        self._sync_single_header_chrome(fullscreen=fs)
        if fs == self._fullscreen:
            return
        if fs and not self.isMinimized() and not self.isMaximized() and not self.isFullScreen():
            self._normal_geometry = QRect(self.geometry())
        self._fullscreen = fs
        if fs:
            if self.isVisible():
                self._was_maximized = self.isMaximized()
                self.showFullScreen()
        else:
            if not self._closing:
                if self.isVisible():
                    self.showMaximized() if self._was_maximized else self.showNormal()
                elif self.windowState() & Qt.WindowFullScreen:
                    self.setWindowState(self.windowState() & ~Qt.WindowFullScreen)
        self._sync_single_header_chrome(fullscreen=fs)
        self.fullscreen_changed.emit(fs)

    def flash_toast(self, text: str, *, duration_ms: int = 2800, level: str = "info") -> None:
        if self._shut or not text or not _qt_valid(self) or not _qt_valid(self.toast):
            return
        try:
            self.toast.flash(str(text), duration_ms=duration_ms, level=level)
        except RuntimeError:
            pass

    def clear_toasts(self) -> None:
        toast = getattr(self, "toast", None)
        if toast is None or not _qt_valid(toast):
            return
        clear_fn = getattr(toast, "clear", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except RuntimeError:
                pass

    # ------------------------------------------------------------------ theme
    def _refresh_header_icons(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        try:
            self.drawer_toggle_btn.setIcon(
                studio_theme.icon("sidebar", "accent" if self.drawer_toggle_btn.isChecked() else "accent_fg", 14)
            )
            self.pin_btn.setIcon(
                studio_theme.icon("pin", "accent" if self.pin_btn.isChecked() else "muted", 14)
            )
            self.drawer_close_btn.setIcon(studio_theme.icon("x", "muted", 13))
        except RuntimeError:
            pass

    def apply_theme(self, *_args) -> None:
        if self._shut or not _qt_valid(self):
            return
        try:
            t = studio_theme.token
            self.setStyleSheet(
                f"QWidget#cinemaPlayerWindow {{ background: {t('bg')}; }}"
                f"QWidget#cinemaWatchHdr {{ background: transparent; }}"
                f'QWidget#cinemaPlayerWindow QPushButton[chrome="tool"] {{'
                f"  background: transparent; color: {t('muted')}; border: none; border-radius: 6px; padding: 0 7px;"
                f"}}"
                f'QWidget#cinemaPlayerWindow QPushButton[chrome="tool"][iconOnly="true"] {{ padding: 0px; }}'
                f'QWidget#cinemaPlayerWindow QPushButton[chrome="tool"]:hover {{'
                f"  background: {t('hover')}; color: {t('text')};"
                f"}}"
                f'QWidget#cinemaPlayerWindow QPushButton[chrome="tool"]:pressed {{'
                f"  background: {t('pressed')}; color: {t('text')};"
                f"}}"
                f'QWidget#cinemaPlayerWindow QPushButton[chrome="tool"]:checked {{'
                f"  background: {t('accent_bg')}; color: {t('accent')}; font-weight: 600;"
                f"}}"
                f"QPushButton#cinemaDrawerToggleBtn {{"
                f"  background: {t('accent')}; color: {t('accent_fg')}; border: 1px solid {t('accent')};"
                f"  border-radius: 14px; padding: 0 12px; font-weight: 600;"
                f"}}"
                f"QPushButton#cinemaDrawerToggleBtn:hover {{"
                f"  background: {t('accent_hover')}; color: {t('accent_fg')}; border-color: {t('accent_hover')};"
                f"}}"
                f"QPushButton#cinemaDrawerToggleBtn:pressed {{"
                f"  background: {t('accent_pressed')}; color: {t('accent_fg')}; border-color: {t('accent_pressed')};"
                f"}}"
                f"QPushButton#cinemaDrawerToggleBtn:checked {{"
                f"  background: {t('accent_bg')}; color: {t('accent')}; border: 1px solid {t('accent')};"
                f"  border-radius: 14px; padding: 0 12px; font-weight: 600;"
                f"}}"
                f"QPushButton#cinemaWatchlistBtn {{"
                f"  background: transparent; color: {t('muted')}; border: 1px solid {t('qss_border')};"
                f"  border-radius: 14px; padding: 0 11px; font-weight: 500;"
                f"}}"
                f"QPushButton#cinemaWatchlistBtn:hover {{"
                f"  background: {t('hover')}; color: {t('text')}; border-color: {t('qss_border_strong')};"
                f"}}"
                f"QPushButton#cinemaSearch4kBtn {{"
                f"  background: transparent; color: {t('muted')}; border: 1px solid transparent;"
                f"  border-radius: 14px; padding: 0 10px; font-weight: 500;"
                f"}}"
                f"QPushButton#cinemaSearch4kBtn:hover {{"
                f"  background: {t('hover')}; color: {t('text')}; border-color: transparent;"
                f"}}"
                f"QPushButton#cinemaSearch4kBtn:pressed {{"
                f"  background: {t('pressed')}; color: {t('text')};"
                f"}}"
                f"QFrame#cinemaSideDrawer {{"
                f"  background: {t('surface')}; border: 1px solid {t('qss_border')}; border-radius: 12px;"
                f"}}"
            )
            self._refresh_header_icons()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ Qt events & focus-proof shortcuts
    def _install_key_filter(self) -> None:
        if self._shut or self._key_filter_installed or not _qt_valid(self):
            return
        app = QApplication.instance()
        if app is not None and _qt_valid(app):
            app.installEventFilter(self)
            self._key_filter_installed = True

    def _remove_key_filter(self) -> None:
        if not self._key_filter_installed:
            return
        self._key_filter_installed = False
        app = QApplication.instance()
        if app is not None and _qt_valid(app) and _qt_valid(self):
            try:
                app.removeEventFilter(self)
            except RuntimeError:
                pass

    def _is_player_next_countdown_active(self) -> bool:
        """Return True when the embedded CinemaPlayerWidget's 5s next-episode countdown is running."""
        if self._shut or not hasattr(self, "player") or not _qt_valid(self.player):
            return False
        player = self.player
        for attr in ("is_next_countdown_active", "next_countdown_active", "_is_next_countdown_active"):
            probe = getattr(player, attr, None)
            if callable(probe):
                try:
                    if bool(probe()):
                        return True
                except (RuntimeError, TypeError, ValueError):
                    pass
            elif isinstance(probe, bool) and probe:
                return True
        cd_timer = getattr(player, "_next_countdown_timer", None)
        if cd_timer is not None and _qt_valid(cd_timer):
            is_active = getattr(cd_timer, "isActive", None)
            if callable(is_active):
                try:
                    if bool(is_active()):
                        return True
                except (RuntimeError, TypeError, ValueError):
                    pass
        return False

    def _cancel_player_next_countdown(self) -> bool:
        """Cancel an active 5s next-episode countdown FIRST without mutating global auto_next."""
        if not self._is_player_next_countdown_active():
            return False
        player = self.player
        invoked = False
        for attr in (
            "cancel_next_episode_countdown",
            "cancel_next_countdown",
            "_cancel_next_episode_countdown",
            "_cancel_next_countdown",
            "_on_cancel_next_countdown",
            "_on_next_countdown_cancel",
            "_dismiss_next_countdown",
        ):
            cancel_fn = getattr(player, attr, None)
            if callable(cancel_fn):
                try:
                    _invoke_countdown_cancel(cancel_fn)
                    invoked = True
                    break
                except (RuntimeError, TypeError, ValueError) as exc:
                    _log.debug("[E_NEXT_COUNTDOWN_CANCEL] %s: %s", attr, exc)
        cd_timer = getattr(player, "_next_countdown_timer", None)
        if cd_timer is not None and _qt_valid(cd_timer):
            is_active = getattr(cd_timer, "isActive", None)
            stop_fn = getattr(cd_timer, "stop", None)
            if callable(is_active) and callable(stop_fn):
                try:
                    if is_active():
                        stop_fn()
                except RuntimeError:
                    pass
        if not invoked:
            banner = getattr(player, "_next_banner", None)
            if banner is not None and _qt_valid(banner) and not banner.isHidden():
                try:
                    banner.hide()
                except RuntimeError:
                    pass
        return True

    @classmethod
    def _is_window_shortcut_override(cls, key: int, clean_mods: Qt.KeyboardModifiers) -> bool:
        """Return True when (key, clean_mods) should bypass child QShortcuts and route via window key handler."""
        if clean_mods == Qt.NoModifier:
            return key in _WINDOW_SHORTCUT_OVERRIDE_KEYS
        if clean_mods == Qt.ShiftModifier:
            return key in cls._SHIFT_SYNC_KEYS
        if clean_mods == Qt.ControlModifier:
            return key in cls._CTRL_SYNC_KEYS
        return False

    def _forward_player_key(self, event, *, target_obj: object = None) -> bool:
        """Forward player hotkeys (M/B/X/C/Z/S/A/I/N/P/,/./[/]/\\ + Shift/Ctrl sync) to CinemaPlayerWidget."""
        key = event.key()
        clean_mods = event.modifiers() & _SIGNIFICANT_MODIFIERS
        if bool(self.player._handle_player_key_press(event, target_obj=target_obj)):
            return True
        if clean_mods == Qt.ShiftModifier and key in (Qt.Key_BraceLeft, Qt.Key_BraceRight):
            mapped = Qt.Key_BracketLeft if key == Qt.Key_BraceLeft else Qt.Key_BracketRight
            norm_ev = QKeyEvent(
                event.type(),
                mapped,
                event.modifiers(),
                "",
                event.isAutoRepeat(),
                event.count(),
            )
            if bool(self.player._handle_player_key_press(norm_ev, target_obj=target_obj)):
                event.accept()
                return True
        if event.isAutoRepeat() and (
            (clean_mods == Qt.NoModifier and key in self._NON_REPEAT_FORWARDED_KEYS)
            or (clean_mods == Qt.ControlModifier and key == Qt.Key_Backslash)
        ):
            event.accept()
            return True
        live = bool(self.player.is_live_mode())
        if clean_mods == Qt.ControlModifier:
            if live:
                return False
            if key == Qt.Key_BracketLeft:
                adj_audio = getattr(self.player, "adjust_audio_offset", None) or getattr(
                    self.player, "adjust_audio_delay", None
                )
                if callable(adj_audio):
                    adj_audio(-100)
                    event.accept()
                    return True
                return False
            if key == Qt.Key_BracketRight:
                adj_audio = getattr(self.player, "adjust_audio_offset", None) or getattr(
                    self.player, "adjust_audio_delay", None
                )
                if callable(adj_audio):
                    adj_audio(100)
                    event.accept()
                    return True
                return False
            if key == Qt.Key_Backslash:
                reset_audio = getattr(self.player, "reset_audio_offset", None) or getattr(
                    self.player, "reset_audio_delay", None
                )
                if callable(reset_audio):
                    reset_audio()
                    event.accept()
                    return True
                set_audio = getattr(self.player, "set_audio_offset", None) or getattr(
                    self.player, "set_audio_delay", None
                )
                if callable(set_audio):
                    set_audio(0)
                    event.accept()
                    return True
                adj_audio = getattr(self.player, "adjust_audio_offset", None) or getattr(
                    self.player, "adjust_audio_delay", None
                )
                if callable(adj_audio):
                    cur_audio = int(getattr(self.player, "_audio_offset_ms", 0) or 0)
                    adj_audio(-cur_audio)
                    event.accept()
                    return True
                return False
            return False
        if clean_mods == Qt.ShiftModifier:
            if live:
                return False
            if key in (Qt.Key_BracketLeft, Qt.Key_BraceLeft):
                self.player.adjust_subtitle_offset(-500)
                event.accept()
                return True
            if key in (Qt.Key_BracketRight, Qt.Key_BraceRight):
                self.player.adjust_subtitle_offset(500)
                event.accept()
                return True
            return False
        if clean_mods != Qt.NoModifier:
            return False
        if key == Qt.Key_M:
            if hasattr(self.player, "_on_m_hotkey"):
                self.player._on_m_hotkey()
            elif hasattr(self.player, "mute_btn") and _qt_valid(self.player.mute_btn):
                self.player.mute_btn.toggle()
            event.accept()
            return True
        if key == Qt.Key_S:
            cap_fn = getattr(self.player, "capture_screenshot", None)
            if callable(cap_fn):
                cap_fn()
                event.accept()
                return True
            return False
        if key == Qt.Key_A:
            aspect_fn = getattr(self.player, "cycle_aspect_mode", None) or getattr(
                self.player, "_cycle_aspect", None
            )
            if callable(aspect_fn):
                aspect_fn()
                event.accept()
                return True
            return False
        if key == Qt.Key_I:
            hud_fn = getattr(self.player, "_toggle_tech_hud", None)
            if callable(hud_fn):
                hud_fn()
                event.accept()
                return True
            return False
        if key == Qt.Key_N:
            next_fn = getattr(self.player, "_request_next_channel", None)
            if callable(next_fn):
                next_fn()
                event.accept()
                return True
            return False
        if key == Qt.Key_P:
            prev_fn = getattr(self.player, "_request_previous_channel", None)
            if callable(prev_fn):
                prev_fn()
                event.accept()
                return True
            return False
        if live:
            return False
        if key == Qt.Key_B:
            self.player.add_bookmark()
            event.accept()
            return True
        if key == Qt.Key_X:
            self.player._step_rate(-1)
            event.accept()
            return True
        if key == Qt.Key_C:
            self.player._step_rate(1)
            event.accept()
            return True
        if key == Qt.Key_Z:
            reset_fn = getattr(self.player, "_reset_rate", None)
            if callable(reset_fn):
                reset_fn()
            else:
                rates = getattr(self.player, "_RATES", (0.5, 0.75, 1.0, 1.25, 1.5, 2.0))
                try:
                    idx_one = list(rates).index(1.0)
                except ValueError:
                    idx_one = 2
                if getattr(self.player, "_rate_idx", idx_one) != idx_one:
                    self.player._rate_idx = idx_one
                self.player._apply_current_rate()
            event.accept()
            return True
        if key == Qt.Key_Comma:
            self.player.step_frame(-1)
            event.accept()
            return True
        if key == Qt.Key_Period:
            self.player.step_frame(1)
            event.accept()
            return True
        if key == Qt.Key_BracketLeft:
            self.player.adjust_subtitle_offset(-100)
            event.accept()
            return True
        if key == Qt.Key_BracketRight:
            self.player.adjust_subtitle_offset(100)
            event.accept()
            return True
        if key == Qt.Key_Backslash:
            reset_sub = getattr(self.player, "reset_subtitle_offset", None)
            if callable(reset_sub):
                reset_sub()
            else:
                cur_sub = int(getattr(self.player, "_sub_offset_ms", 0) or 0)
                self.player.adjust_subtitle_offset(-cur_sub)
            event.accept()
            return True
        return False

    def _handle_window_key_press(self, event, *, target_obj: object = None) -> bool:
        if self._shut or not _qt_valid(self) or not _qt_valid(self.player):
            return False
        handler = self._media_key_handler
        if callable(handler) and handler(event):
            event.accept()
            return True
        key = event.key()
        clean_mods = event.modifiers() & _SIGNIFICANT_MODIFIERS
        if key == Qt.Key_Escape:
            if self._cancel_player_next_countdown():
                event.accept()
                return True
            if self._fullscreen or self.player.is_fullscreen:
                self.player.exit_fullscreen()
                if self._fullscreen:
                    self.set_fullscreen(False)
                event.accept()
                return True
            if self._drawer_open or not self._watch_side.isHidden():
                self._request_drawer_close()
                event.accept()
                return True
            if target_obj is self:
                event.accept()
                return True
            return False
        if _is_text_entry_widget(target_obj) or _is_text_entry_widget(QApplication.focusWidget()):
            return False
        if clean_mods == Qt.NoModifier:
            if key == Qt.Key_Space:
                if not event.isAutoRepeat():
                    self.player.toggle_play()
                event.accept()
                return True
            if key == Qt.Key_Left:
                if not event.isAutoRepeat():
                    self.player._on_left_hotkey()
                event.accept()
                return True
            if key == Qt.Key_Right:
                return bool(self.player._handle_player_key_press(event, target_obj=target_obj))
            if key == Qt.Key_Up:
                self.player._step_volume(5)
                event.accept()
                return True
            if key == Qt.Key_Down:
                self.player._step_volume(-5)
                event.accept()
                return True
            if key == Qt.Key_F:
                if not event.isAutoRepeat():
                    self.player.toggle_fullscreen()
                event.accept()
                return True
            if key in self._FORWARDED_PLAYER_KEYS:
                return self._forward_player_key(event, target_obj=target_obj)
        elif (clean_mods == Qt.ShiftModifier and key in self._SHIFT_SYNC_KEYS) or (
            clean_mods == Qt.ControlModifier and key in self._CTRL_SYNC_KEYS
        ):
            return self._forward_player_key(event, target_obj=target_obj)
        return False

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if self._shut or not _qt_valid(self):
            return False
        etype = ev.type()
        if (
            etype == QEvent.Show
            and hasattr(self, "player")
            and _qt_valid(self.player)
            and obj is getattr(self.player, "_top_bar", None)
        ):
            if not self._fullscreen and not self.player.is_fullscreen:
                obj.hide()
                root_lay = getattr(self.player, "_root_lay", None)
                if root_lay is not None and _qt_valid(root_lay):
                    root_lay.setContentsMargins(0, 0, 0, 0)
                QTimer.singleShot(0, self, self._sync_single_header_chrome)
                return True
            return False
        if not self.isVisible():
            return False
        if etype not in (QEvent.ShortcutOverride, QEvent.KeyPress, QEvent.KeyRelease):
            return False
        if not isinstance(obj, QWidget) or obj.window() is not self:
            return False
        if QApplication.activePopupWidget() is not None or QApplication.activeModalWidget() is not None:
            return False
        if etype == QEvent.ShortcutOverride:
            key = ev.key()
            clean_mods = ev.modifiers() & _SIGNIFICANT_MODIFIERS
            if key == Qt.Key_Escape:
                if (
                    self._is_player_next_countdown_active()
                    or self._fullscreen
                    or (hasattr(self, "player") and _qt_valid(self.player) and self.player.is_fullscreen)
                    or self._drawer_open
                    or not self._watch_side.isHidden()
                ):
                    ev.accept()
                    return True
            elif (
                not _is_text_entry_widget(obj)
                and not _is_text_entry_widget(QApplication.focusWidget())
                and self._is_window_shortcut_override(key, clean_mods)
            ):
                ev.accept()
                return True
            return False
        if etype == QEvent.KeyPress:
            return self._handle_window_key_press(ev, target_obj=obj)
        if etype == QEvent.KeyRelease:
            if not _is_text_entry_widget(obj) and not _is_text_entry_widget(QApplication.focusWidget()):
                if ev.key() == Qt.Key_Right and hasattr(self, "player") and _qt_valid(self.player):
                    return bool(self.player._handle_player_key_release(ev, target_obj=obj))
                if ev.key() == Qt.Key_Space and ev.modifiers() == Qt.NoModifier and isinstance(obj, QAbstractButton):
                    ev.accept()
                    return True
        return False

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._shut or not _qt_valid(self):
            return
        self._placed = True
        self._rebind_tracked_screen()
        self._sync_single_header_chrome()
        if not self._fullscreen and not self.isFullScreen() and not self.isMinimized():
            cur = self.geometry()
            live_screens = list(QGuiApplication.screens() or ())
            visible_on_any = any(
                cur.intersects(scr.availableGeometry())
                for scr in live_screens
                if scr is not None and scr.availableGeometry().isValid()
            )
            if not visible_on_any:
                self.clamp_to_available_screen()
        self._install_key_filter()
        self._sync_floating_overlays()

    def hideEvent(self, event) -> None:  # noqa: N802
        if not self._toggling_on_top:
            self._remove_key_filter()
            if not self._closing and not self._shut:
                self._save_window_state()
                self.clear_toasts()
                if hasattr(self, "player") and _qt_valid(self.player):
                    self.player.suspend_idle_timers(flush=True, remember_for_show=True)
        super().hideEvent(event)

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        if self._shut or not _qt_valid(self):
            return
        if (
            self._init_done
            and not self._fullscreen
            and not self.isFullScreen()
            and not self.isMaximized()
            and not self.isMinimized()
        ):
            self._normal_geometry = QRect(self.geometry())
            self._user_geometry_dirty = True
        self._rebind_tracked_screen()
        self._sync_floating_overlays()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._shut or not _qt_valid(self):
            return
        if (
            self._init_done
            and not self._fullscreen
            and not self.isFullScreen()
            and not self.isMaximized()
            and not self.isMinimized()
        ):
            self._normal_geometry = QRect(self.geometry())
            self._user_geometry_dirty = True
        if hasattr(self, "toast") and _qt_valid(self.toast):
            self.toast.place()
        self._sync_floating_overlays()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._handle_window_key_press(event, target_obj=self):
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if (
            hasattr(self, "player")
            and _qt_valid(self.player)
            and self.player._handle_player_key_release(event, target_obj=self)
        ):
            return
        super().keyReleaseEvent(event)

    def _suspend_for_minimize(self) -> None:
        if self._shut or self._closing or not _qt_valid(self):
            return
        player = getattr(self, "player", None)
        sub = getattr(player, "_subtitle_overlay", None) if (player is not None and _qt_valid(player)) else None
        osd = getattr(player, "_osd", None) if (player is not None and _qt_valid(player)) else None
        scrub_popup = (
            getattr(player, "_scrub_bubble_popup", None) if (player is not None and _qt_valid(player)) else None
        )
        if not self._minimized_suspended:
            self._minimized_suspended = True
            if sub is not None and _qt_valid(sub):
                was_vis = (not sub.isHidden()) or bool(getattr(player, "_sub_was_visible_before_hide", False))
                if player is not None:
                    player._sub_was_visible_before_hide = False
                self._minimized_sub_state = (was_vis, sub.text().strip())
            else:
                self._minimized_sub_state = (False, "")
            self._minimized_tool_overlays.clear()
            for child in self.findChildren(QWidget):
                if child in (sub, osd, scrub_popup) or not _qt_valid(child):
                    continue
                if bool(child.windowFlags() & Qt.Tool) and not child.isHidden():
                    if not isinstance(child, QMenu):
                        self._minimized_tool_overlays.append(weakref.ref(child))
                    child.hide()
        else:
            for child in self.findChildren(QWidget):
                if child in (sub, osd, scrub_popup) or not _qt_valid(child):
                    continue
                if bool(child.windowFlags() & Qt.Tool) and not child.isHidden():
                    child.hide()
        if sub is not None and _qt_valid(sub):
            sub.hide()
        if osd is not None and _qt_valid(osd):
            stop_fn = getattr(osd, "stop_timer", None)
            if callable(stop_fn):
                stop_fn()
            osd.hide()
        if player is not None and _qt_valid(player):
            hide_scrub = getattr(player, "_hide_scrub_bubble", None)
            if callable(hide_scrub):
                hide_scrub()
            elif scrub_popup is not None and _qt_valid(scrub_popup):
                scrub_popup.hide()
            player.suspend_idle_timers(flush=True, remember_for_show=True)
        self.clear_toasts()

    def _restore_after_unminimize(self) -> None:
        if not self._minimized_suspended:
            return
        self._minimized_suspended = False
        had_sub_visible, had_sub_text = self._minimized_sub_state
        self._minimized_sub_state = (False, "")
        saved_overlays = list(self._minimized_tool_overlays)
        self._minimized_tool_overlays.clear()
        if self._shut or self._closing or not _qt_valid(self):
            return
        player = getattr(self, "player", None)
        if player is not None and _qt_valid(player):
            player.resume_idle_timers()
        for ref in saved_overlays:
            ov = ref()
            if ov is not None and _qt_valid(ov) and self.isVisible():
                ov.show()
                ov.raise_()
        if player is not None and _qt_valid(player):
            self._restore_subtitle_for_unminimize(had_sub_visible, had_sub_text)
            sub = getattr(player, "_subtitle_overlay", None)
            if (
                sub is not None
                and _qt_valid(sub)
                and sub.isHidden()
                and (getattr(player, "_sub_track", None) is not None or had_sub_text)
            ):
                QTimer.singleShot(
                    0,
                    self,
                    lambda vis=had_sub_visible, txt=had_sub_text: self._restore_subtitle_for_unminimize(vis, txt),
                )
        self._sync_floating_overlays()

    def _restore_subtitle_for_unminimize(self, had_sub_visible: bool, had_sub_text: str) -> None:
        if self._shut or self._closing or not _qt_valid(self) or self.isMinimized():
            return
        player = getattr(self, "player", None)
        if player is None or not _qt_valid(player):
            return
        sub = getattr(player, "_subtitle_overlay", None)
        anchor = getattr(player, "_stage_stack", None)
        if anchor is None or not _qt_valid(anchor):
            anchor = player
        if sub is None or not _qt_valid(sub) or not _qt_valid(anchor):
            return
        if getattr(player, "_sub_track", None) is not None:
            player._update_subtitle_overlay(player.current_position_ms())
            if had_sub_visible and sub.text().strip() and sub.isHidden() and sub._should_display_for_anchor(anchor):
                sub.show()
        elif had_sub_text:
            sub.set_cue(anchor, had_sub_text)
            if had_sub_visible and sub.isHidden() and sub._should_display_for_anchor(anchor):
                sub.show()
        self._sync_floating_overlays()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        etype = event.type()
        if etype == QEvent.WindowStateChange:
            if self.isMinimized():
                self._suspend_for_minimize()
                return
            if self._minimized_suspended:
                self._restore_after_unminimize()
            if (
                self._fullscreen
                and not self._closing
                and not self.isFullScreen()
                and not self.isMinimized()
            ):
                QTimer.singleShot(
                    0,
                    self,
                    lambda: self.player.exit_fullscreen() if (not self._shut and not self.isFullScreen()) else None,
                )
        elif etype in (
            getattr(QEvent, "ScreenChangeInternal", None),
            getattr(QEvent, "DevicePixelRatioChange", None),
        ):
            if not self._shut and not self._fullscreen and not self.isMinimized() and self.isWindow():
                self.clamp_to_available_screen()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._shut:
            event.accept()
            return
        if self._closing:
            event.accept()
            return
        self._closing = True
        try:
            self._remove_key_filter()
            self.flush_playback_progress()
            self.clear_toasts()
            if self._fullscreen or self.player.is_fullscreen:
                self.player.exit_fullscreen()
                self.set_fullscreen(False)
            self._save_window_state()
            if hasattr(self, "player") and _qt_valid(self.player):
                self.player.cancel_next_episode_prefetch(reset_emitted=True)
                self.player.suspend_idle_timers(flush=False, remember_for_show=False)
            self.hide()
            event.accept()
            has_close_owner = False
            try:
                has_close_owner = self.receivers(SIGNAL("closed_by_user()")) > 0
            except (RuntimeError, TypeError):
                has_close_owner = False
            self.closed_by_user.emit()
            if not has_close_owner and _qt_valid(self.player):
                try:
                    self.player.stop_playback()
                except RuntimeError:
                    pass
        finally:
            self._closing = False

    def shutdown(self) -> None:
        if self._shut:
            return
        self._remove_key_filter()
        self._unbind_screen_signals()
        self.flush_playback_progress()
        self._save_window_state()
        self.clear_toasts()
        if hasattr(self, "player") and _qt_valid(self.player):
            if self._top_bar_filter_installed:
                self._top_bar_filter_installed = False
                top_bar = getattr(self.player, "_top_bar", None)
                if top_bar is not None and _qt_valid(top_bar):
                    try:
                        top_bar.removeEventFilter(self)
                    except RuntimeError:
                        pass
            try:
                self.player.cancel_next_episode_prefetch(reset_emitted=True)
            except RuntimeError:
                pass
        self._shut = True
        self._media_key_handler = None
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except (RuntimeError, TypeError) as exc:
                _log.debug("[E_WIN_UNBIND_THEME] %s", exc)
        if hasattr(self, "player") and _qt_valid(self.player):
            for sig_name, slot in (
                ("prefs_changed", self._sync_skip_spins_from_player),
                ("progress_snapshot", self._on_player_progress_snapshot),
                ("playback_generation_changed", self._sync_skip_spins_from_player),
                ("fullscreen_toggled", self._on_player_fullscreen_toggled),
            ):
                sig = getattr(self.player, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass
            self._progress_signal_bound = False
            self._prefs_signal_bound = False
            try:
                self.player.shutdown()
            except RuntimeError:
                pass
        clk = getattr(self, "_og_frame_clock", None)
        if clk is not None and _qt_valid(clk):
            try:
                clk.close()
            except (RuntimeError, TypeError) as exc:
                _log.debug("[E_WIN_FRAME_CLOCK_CLOSE] %s", exc)
        pol = getattr(self, "_og_motion_policy", None)
        if pol is not None:
            self._og_motion_policy = None
            try:
                pol.close()
            except (RuntimeError, TypeError) as exc:
                _log.debug("[E_WIN_MOTION_CLOSE] %s", exc)
        self._progress_writer.shutdown()
        self._close_progress_store()
        try:
            self.hide()
            self.deleteLater()
        except RuntimeError:
            pass


__all__ = [
    "CinemaPlayerWindow",
    "MIN_SIZE",
    "DEFAULT_SIZE",
    "DRAWER_WIDTH",
    "WINDOW_STATE_FILE",
    "clamp_to_available_screen",
    "clamp_geometry_to_screen",
]

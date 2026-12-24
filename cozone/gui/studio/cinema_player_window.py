"""Standalone widescreen Cinema player window (Qt6 zero-reparent D3D11 safe).

Top-level and parentless by design: ``CinemaPlayerWidget`` (and its ``QVideoWidget``)
is created inside this window from birth and is never reparented across top-level
windows. Closing the window hides it and stops playback without destroying the
video widget until :meth:`shutdown` runs.
"""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import weakref

from PySide6.QtCore import SIGNAL, QEvent, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QHBoxLayout,
    QLabel,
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

MIN_SIZE = QSize(760, 480)
DEFAULT_SIZE = QSize(1180, 720)
DRAWER_WIDTH = 352
WINDOW_STATE_FILE = "cinema_player_window.json"
_GEOMETRY_KEY = "cinema_player/geometry"
_ONTOP_KEY = "cinema_player/on_top"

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
        self._syncing_skip_spins = False
        self._screen_signals_bound = False
        self._tracked_screen = None

        attach_window_frame_clock(self, getattr(host_obj, "s", None))

        self._watch_lay = QHBoxLayout(self)
        self._watch_lay.setContentsMargins(10, 8, 10, 8)
        self._watch_lay.setSpacing(10)

        self._left_lay = QVBoxLayout()
        self._left_lay.setContentsMargins(0, 0, 0, 0)
        self._left_lay.setSpacing(6)

        self._watch_hdr = QWidget(self)
        self._watch_hdr.setObjectName("cinemaWatchHdr")
        self._watch_hdr.setAttribute(Qt.WA_StyledBackground, True)
        hdr_lay = QHBoxLayout(self._watch_hdr)
        hdr_lay.setContentsMargins(2, 0, 2, 2)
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
        self.drawer_toggle_btn.setProperty("pill", True)
        self.drawer_toggle_btn.setCheckable(True)
        self.drawer_toggle_btn.setFixedHeight(28)
        self.drawer_toggle_btn.setFocusPolicy(Qt.NoFocus)
        self.drawer_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.drawer_toggle_btn.setIconSize(QSize(14, 14))
        self.drawer_toggle_btn.setToolTip("打开选集与线路面板")
        self.drawer_toggle_btn.clicked.connect(self._request_drawer_toggle)
        hdr_lay.addWidget(self.drawer_toggle_btn)

        self.search_4k_btn = QPushButton("搜 4K 原盘", self._watch_hdr)
        self.search_4k_btn.setProperty("tier", "primary")
        self.search_4k_btn.setProperty("pill", True)
        self.search_4k_btn.setFixedHeight(28)
        self.search_4k_btn.setFocusPolicy(Qt.NoFocus)
        self.search_4k_btn.setCursor(Qt.PointingHandCursor)
        self.search_4k_btn.setToolTip("搜索 4K 原盘（网盘或磁力）")
        hdr_lay.addWidget(self.search_4k_btn)

        self.watchlist_btn = QPushButton("加入追剧单", self._watch_hdr)
        self.watchlist_btn.setProperty("pill", True)
        self.watchlist_btn.setFixedHeight(28)
        self.watchlist_btn.setFocusPolicy(Qt.NoFocus)
        self.watchlist_btn.setCursor(Qt.PointingHandCursor)
        self.watchlist_btn.setToolTip("加入或移出追剧单")
        hdr_lay.addWidget(self.watchlist_btn)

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
        if hasattr(self.player, "top_back_btn"):
            self.player.top_back_btn.setVisible(False)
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
            except Exception:
                pass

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
        """Synchronously flush last valid watch progress & per-series skip prefs to disk before close/shutdown."""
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
            except Exception:
                dur_ms = 0
        if pos_ms <= 0 and dur_ms <= 0:
            return 0
        try:
            store = self._ensure_progress_store()
            if pos_ms > 0:
                existing = store.get_progress(item.key)
                if (
                    existing is None
                    or existing.position_ms != pos_ms
                    or existing.episode_index != ep.index
                    or existing.episode_name != ep.name
                    or existing.route_name != route.name
                ):
                    store.record_progress(
                        item,
                        route_name=route.name,
                        episode_index=ep.index,
                        episode_name=ep.name,
                        episode_url=str(getattr(player, "_cur_raw_url", "") or ep.url),
                        position_ms=pos_ms,
                        duration_ms=dur_ms,
                    )
            intro_s = clamp_skip_seconds(getattr(player, "_skip_intro_sec", 0))
            outro_s = clamp_skip_seconds(getattr(player, "_skip_outro_sec", 0))
            if intro_s > 0 or outro_s > 0:
                rate = float(player._RATES[getattr(player, "_rate_idx", 2)])
                aspect = str(player._ASPECTS[getattr(player, "_aspect_idx", 0)][0])
                vol = int(player.vol_slider.value()) if _qt_valid(player.vol_slider) else 85
                muted = bool(player.mute_btn.isChecked()) if _qt_valid(player.mute_btn) else False
                store.save_series_prefs(
                    item.key,
                    skip_intro_sec=intro_s,
                    skip_outro_sec=outro_s,
                    playback_rate=rate,
                    aspect_mode=aspect,
                    volume=vol,
                    muted=muted,
                )
        except Exception:
            pass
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
        except Exception:
            pass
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
        except Exception:
            pass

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
        except Exception:
            pass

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

    def _request_drawer_toggle(self) -> None:
        has_owner = False
        try:
            has_owner = self.receivers(SIGNAL("drawer_toggle_requested()")) > 0
        except Exception:
            has_owner = False
        self.drawer_toggle_requested.emit()
        if not has_owner:
            self.set_drawer_open(not self._drawer_open)

    def _request_drawer_close(self) -> None:
        has_owner = False
        try:
            has_owner = self.receivers(SIGNAL("drawer_close_requested()")) > 0
        except Exception:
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
        self._watch_hdr.setVisible(not fs)
        if fs:
            self._watch_lay.setContentsMargins(0, 0, 0, 0)
            self._watch_lay.setSpacing(0)
        else:
            self._watch_lay.setContentsMargins(10, 8, 10, 8)
            self._watch_lay.setSpacing(10)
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
                studio_theme.icon("sidebar", "accent" if self.drawer_toggle_btn.isChecked() else "text", 14)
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
                f"QPushButton#cinemaDrawerToggleBtn:checked {{"
                f"  background: {t('accent_bg')}; color: {t('accent')}; border-color: {t('accent')}; font-weight: 600;"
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

    def _handle_window_key_press(self, event, *, target_obj: object = None) -> bool:
        if self._shut or not _qt_valid(self) or not _qt_valid(self.player):
            return False
        handler = self._media_key_handler
        if callable(handler) and handler(event):
            event.accept()
            return True
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key_Escape:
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
        if mods == Qt.NoModifier:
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
            if key == Qt.Key_C:
                if not event.isAutoRepeat():
                    self.player._cycle_rate()
                event.accept()
                return True
        return False

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if self._shut or not _qt_valid(self) or not self.isVisible():
            return False
        etype = ev.type()
        if etype not in (QEvent.ShortcutOverride, QEvent.KeyPress, QEvent.KeyRelease):
            return False
        if not isinstance(obj, QWidget) or obj.window() is not self:
            return False
        if QApplication.activePopupWidget() is not None or QApplication.activeModalWidget() is not None:
            return False
        if etype == QEvent.ShortcutOverride:
            key = ev.key()
            mods = ev.modifiers()
            if key == Qt.Key_Escape:
                if (
                    self._fullscreen
                    or (hasattr(self, "player") and _qt_valid(self.player) and self.player.is_fullscreen)
                    or self._drawer_open
                    or not self._watch_side.isHidden()
                ):
                    ev.accept()
                    return True
            elif (
                mods == Qt.NoModifier
                and key in (Qt.Key_Space, Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down, Qt.Key_F, Qt.Key_C)
                and not _is_text_entry_widget(obj)
                and not _is_text_entry_widget(QApplication.focusWidget())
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
        if (
            self._init_done
            and not self._shut
            and not self._fullscreen
            and not self.isFullScreen()
            and not self.isMaximized()
            and not self.isMinimized()
        ):
            self._normal_geometry = QRect(self.geometry())
            self._user_geometry_dirty = True

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if (
            self._init_done
            and not self._shut
            and not self._fullscreen
            and not self.isFullScreen()
            and not self.isMaximized()
            and not self.isMinimized()
        ):
            self._normal_geometry = QRect(self.geometry())
            self._user_geometry_dirty = True
        if hasattr(self, "toast") and _qt_valid(self.toast):
            self.toast.place()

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

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        etype = event.type()
        if (
            etype == QEvent.WindowStateChange
            and self._fullscreen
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
            except Exception:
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
            except Exception:
                pass
        if hasattr(self, "player") and _qt_valid(self.player):
            for sig_name, slot in (
                ("prefs_changed", self._sync_skip_spins_from_player),
                ("playback_generation_changed", self._sync_skip_spins_from_player),
                ("fullscreen_toggled", self._on_player_fullscreen_toggled),
            ):
                sig = getattr(self.player, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass
            try:
                self.player.shutdown()
            except RuntimeError:
                pass
        clk = getattr(self, "_og_frame_clock", None)
        if clk is not None and _qt_valid(clk):
            try:
                clk.close()
            except Exception:
                pass
        pol = getattr(self, "_og_motion_policy", None)
        if pol is not None:
            self._og_motion_policy = None
            try:
                pol.close()
            except Exception:
                pass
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

"""Standalone widescreen Cinema player window (Qt6 zero-reparent D3D11 safe).

Top-level and parentless by design: ``CinemaPlayerWidget`` (and its ``QVideoWidget``)
is created inside this window from birth and is never reparented across top-level
windows. Closing the window hides it and stops playback without destroying the
video widget until :meth:`shutdown` runs.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import weakref

from PySide6.QtCore import SIGNAL, QEvent, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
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
from .cinema_player import CinemaPlayerWidget
from .motion import attach_window_frame_clock
from .player_tools import SKIP_MAX_SEC, SKIP_MIN_SEC, clamp_skip_seconds
from .theme import studio_theme
from .widgets import StudioCard, ToastBanner, _bind_theme_changed, apply_studio_chrome

MIN_SIZE = QSize(760, 480)
DEFAULT_SIZE = QSize(1180, 720)
DRAWER_WIDTH = 352
_GEOMETRY_KEY = "cinema_player/geometry"
_ONTOP_KEY = "cinema_player/on_top"


def _qt_valid(obj: object) -> bool:
    if obj is None:
        return False
    try:
        from shiboken6 import isValid

        return bool(isValid(obj))
    except (ImportError, TypeError):
        return True


def clamp_geometry_to_screen(
    rect: QRect,
    screen,
    *,
    min_size: QSize = MIN_SIZE,
) -> QRect:
    """Clamp a window geometry rectangle cleanly inside ``screen.availableGeometry()``."""
    if screen is None:
        return QRect(rect)
    avail = screen.availableGeometry()
    if not avail.isValid() or avail.width() <= 0 or avail.height() <= 0:
        return QRect(rect)
    min_w = min(min_size.width(), avail.width())
    min_h = min(min_size.height(), avail.height())
    w = max(min_w, min(int(rect.width()), avail.width()))
    h = max(min_h, min(int(rect.height()), avail.height()))
    max_x = max(avail.left(), avail.right() - w + 1)
    max_y = max(avail.top(), avail.bottom() - h + 1)
    x = max(avail.left(), min(int(rect.left()), max_x))
    y = max(avail.top(), min(int(rect.top()), max_y))
    return QRect(x, y, w, h)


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
        self._placed = False
        self._closing = False
        self._shut = False
        self._fullscreen = False
        self._was_maximized = False
        self._drawer_open = False
        self._progress_store = None
        self._syncing_skip_spins = False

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
        self.drawer_toggle_btn.clicked.connect(self.drawer_toggle_requested.emit)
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
        self.drawer_close_btn.clicked.connect(self.drawer_close_requested.emit)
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

        self._watch_side.hide()
        self._watch_lay.addWidget(self._watch_side)

        self.toast = ToastBanner(self)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        apply_studio_chrome(self, animate=False)
        self._load_window_state()

    # ------------------------------------------------------------------ state & geometry
    def _effective_base_dir(self) -> Path:
        return self._base_dir if self._base_dir is not None else _settings.app_dir()

    def _ui_settings(self) -> QSettings:
        root = self._effective_base_dir()
        return QSettings(str(Path(root) / UI_STATE_FILE), QSettings.IniFormat)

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
                        episode_url=ep.url,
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
        try:
            st = self._ui_settings()
            geo = st.value(_GEOMETRY_KEY)
            if geo is not None and self.restoreGeometry(geo):
                clamped = clamp_geometry_to_screen(self.geometry(), self._target_screen(self.geometry()))
                self.setGeometry(clamped)
                self._placed = True
            if str(st.value(_ONTOP_KEY, "")).lower() in ("1", "true"):
                self.pin_btn.setChecked(True)
                self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
                self._refresh_header_icons()
        except Exception:
            pass

    def _save_window_state(self) -> None:
        if not self._placed or self._shut:
            return
        try:
            st = self._ui_settings()
            if not self._fullscreen and self.isWindow() and not self.isMinimized():
                st.setValue(_GEOMETRY_KEY, self.saveGeometry())
            st.setValue(_ONTOP_KEY, "1" if self.on_top else "0")
            st.sync()
        except Exception:
            pass

    def _place(self) -> None:
        if self._placed:
            clamped = clamp_geometry_to_screen(self.geometry(), self._target_screen(self.geometry()))
            if clamped != self.geometry():
                self.setGeometry(clamped)
            return
        self._placed = True
        screen = self._target_screen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        parent = self._parent_ref()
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
        self.setGeometry(clamp_geometry_to_screen(rect, screen))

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
        self._save_window_state()
        self.clear_toasts()
        if self._fullscreen:
            self.set_fullscreen(False)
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
            self.setWindowFlag(Qt.WindowStaysOnTopHint, want)
            if visible:
                self.show()
                self.raise_()
        self._refresh_header_icons()
        self._save_window_state()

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

    # ------------------------------------------------------------------ Qt events
    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "toast") and _qt_valid(self.toast):
            self.toast.place()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key_Escape:
            if self._fullscreen or self.player.is_fullscreen:
                self.player.exit_fullscreen()
                event.accept()
                return
            if not self._watch_side.isHidden():
                self.drawer_close_requested.emit()
                event.accept()
                return
            event.accept()
            return
        handler = self._media_key_handler
        if callable(handler) and handler(event):
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if (
            event.type() == QEvent.WindowStateChange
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

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._shut:
            event.accept()
            return
        if self._closing:
            event.accept()
            return
        self._closing = True
        try:
            self.flush_playback_progress()
            self.clear_toasts()
            if self._fullscreen or self.player.is_fullscreen:
                self.player.exit_fullscreen()
                self.set_fullscreen(False)
            self._save_window_state()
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
        self.flush_playback_progress()
        self._save_window_state()
        self.clear_toasts()
        self._shut = True
        self._media_key_handler = None
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass
        if hasattr(self, "player") and _qt_valid(self.player):
            for sig_name in ("prefs_changed", "playback_generation_changed"):
                sig = getattr(self.player, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(self._sync_skip_spins_from_player)
                    except (RuntimeError, TypeError):
                        pass
            try:
                self.player.shutdown()
            except RuntimeError:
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
    "clamp_geometry_to_screen",
]

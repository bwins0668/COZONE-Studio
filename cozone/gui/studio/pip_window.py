"""Zero-reparent frameless always-on-top Mini Picture-in-Picture (PiP) floating player."""
from __future__ import annotations

import logging
import os
import time
import weakref

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPen, QTransform
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .media_focus import claim_media_focus, release_media_focus
from .theme import studio_theme
from .widgets import _bind_theme_changed

try:
    from .widgets import ClickJumpSlider, install_click_jump_behavior
except ImportError:  # Wave-1 standalone fallback before widgets.ClickJumpSlider merges
    from .player_tools import ClickJumpSlider, install_click_jump_behavior

_log = logging.getLogger("cozone.pip_window")
_DEFAULT_MIN_W = 300
_DEFAULT_MIN_H = 170


try:
    from .motion import _qt_valid as _qt_valid, stop_animations_for
except ImportError:  # pragma: no cover
    def _qt_valid(obj: object) -> bool:
        if obj is None:
            return False
        try:
            from shiboken6 import isValid

            return bool(isValid(obj))
        except (ImportError, TypeError):
            return True

    def stop_animations_for(_widget: object, *, recursive: bool = True) -> int:
        return 0


def _rgba_css(color: QColor, alpha: int) -> str:
    return f"rgba({color.red()},{color.green()},{color.blue()},{max(0, min(255, int(alpha)))})"


def _resolve_transform_source(player: object) -> tuple[object | None, object | None]:
    """Return ``(owner_obj, transform_changed_signal)`` for a player or its ``FrameTransform``."""
    if not _qt_valid(player):
        return None, None
    for attr in ("_frame_transform", "transform"):
        ft = getattr(player, attr, None)
        if ft is not None and _qt_valid(ft):
            sig = getattr(ft, "transform_changed", None)
            if sig is not None and hasattr(sig, "connect"):
                return ft, sig
    sig = getattr(player, "transform_changed", None)
    if sig is not None and hasattr(sig, "connect"):
        return player, sig
    return None, None


class MiniPiPWindow(QWidget):
    """Frameless 16:9 always-on-top floating PiP mirror driven by QVideoSink frames.

    Never reparents QVideoWidget (avoiding Direct3D11/DXGI HWND swapchain flicker or black screens).
    """

    restore_requested = Signal(str)   # workspace_id ("cinema" | "live")
    closed_by_user = Signal(str)      # workspace_id ("cinema" | "live")

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setMouseTracking(True)
        self.setMinimumSize(_DEFAULT_MIN_W, _DEFAULT_MIN_H)
        self.resize(420, 236)

        self._owner_ws: str = ""
        self._player = None
        self._sink = None
        self._mp_connected = None
        self._mute_btn_connected = None
        self._vol_slider_connected = None
        self._syncing_vol = False
        self._gen_player_connected = None
        self._transform_ref: weakref.ReferenceType | None = None
        self._transform_fallback = None
        self._transform_rotation: int = 0
        self._transform_mirrored: bool = False
        self._cached_display_key: tuple[int, int, bool] | None = None
        self._cached_display_img: QImage | None = None
        self._active = False
        self._pinned = True
        self._toggling_pin = False
        self._shut = False
        self._theme_bound = False
        self._applied_theme_sig: tuple[object, ...] | None = None
        self._screen_signals_bound = False
        self._tracked_screen = None
        self._last_frame_ts = 0.0
        self._last_frame_err_ts = 0.0
        self._min_frame_gap = 0.032
        self._frame_img: QImage | None = None
        self._drag_offset: QPoint | None = None
        self._resizing = False
        self._resize_origin: QPoint | None = None
        self._resize_start_size: QSize | None = None
        self._hovered = False

        self._resync_timer = QTimer(self)
        self._resync_timer.setSingleShot(True)
        self._resync_timer.timeout.connect(self._resync_player_bindings)

        self._title_sync_timer = QTimer(self)
        self._title_sync_timer.setSingleShot(True)
        self._title_sync_timer.timeout.connect(self._sync_title_from_player)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Top translucent HUD bar (hover-reveal)
        self._top_hud = QWidget(self)
        top_lay = QHBoxLayout(self._top_hud)
        top_lay.setContentsMargins(10, 6, 8, 10)
        top_lay.setSpacing(2)

        self.title_lbl = QLabel("小窗", self._top_hud)
        self.title_lbl.setTextFormat(Qt.PlainText)
        top_lay.addWidget(self.title_lbl, 1)

        ico_sz = QSize(15, 15)

        self.pin_btn = QPushButton("", self._top_hud)
        self.pin_btn.setIconSize(ico_sz)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(True)
        self.pin_btn.setFixedSize(28, 28)
        self.pin_btn.setFocusPolicy(Qt.NoFocus)
        self.pin_btn.setCursor(Qt.PointingHandCursor)
        self.pin_btn.setToolTip("置顶窗口")
        self.pin_btn.setAccessibleName("置顶窗口")
        self.pin_btn.toggled.connect(self._on_pin_toggled)
        top_lay.addWidget(self.pin_btn)

        self.restore_btn = QPushButton("", self._top_hud)
        self.restore_btn.setIconSize(ico_sz)
        self.restore_btn.setFixedSize(28, 28)
        self.restore_btn.setFocusPolicy(Qt.NoFocus)
        self.restore_btn.setCursor(Qt.PointingHandCursor)
        self.restore_btn.setToolTip("返回主窗口")
        self.restore_btn.setAccessibleName("返回主窗口")
        self.restore_btn.clicked.connect(self._emit_restore)
        top_lay.addWidget(self.restore_btn)

        self.close_btn = QPushButton("", self._top_hud)
        self.close_btn.setIconSize(ico_sz)
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setToolTip("关闭小窗并停止播放")
        self.close_btn.setAccessibleName("关闭小窗")
        self.close_btn.clicked.connect(self._emit_close)
        top_lay.addWidget(self.close_btn)
        root.addWidget(self._top_hud)

        root.addStretch(1)

        # Bottom translucent transport HUD
        self._bot_hud = QWidget(self)
        bot_lay = QHBoxLayout(self._bot_hud)
        bot_lay.setContentsMargins(10, 12, 10, 8)
        bot_lay.setSpacing(6)
        bot_lay.addStretch(1)

        self.prev_btn = QPushButton("", self._bot_hud)
        self.prev_btn.setIconSize(ico_sz)
        self.prev_btn.setFixedSize(28, 28)
        self.prev_btn.setFocusPolicy(Qt.NoFocus)
        self.prev_btn.setCursor(Qt.PointingHandCursor)
        self.prev_btn.setToolTip("上一频道 / 上一集")
        self.prev_btn.setAccessibleName("上一个")
        self.prev_btn.clicked.connect(self._on_prev)
        bot_lay.addWidget(self.prev_btn)

        self.play_btn = QPushButton("", self._bot_hud)
        self.play_btn.setIconSize(ico_sz)
        self.play_btn.setFixedSize(28, 28)
        self.play_btn.setFocusPolicy(Qt.NoFocus)
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setToolTip("播放 / 暂停")
        self.play_btn.setAccessibleName("播放或暂停")
        self.play_btn.clicked.connect(self._on_toggle_play)
        bot_lay.addWidget(self.play_btn)

        self.next_btn = QPushButton("", self._bot_hud)
        self.next_btn.setIconSize(ico_sz)
        self.next_btn.setFixedSize(28, 28)
        self.next_btn.setFocusPolicy(Qt.NoFocus)
        self.next_btn.setCursor(Qt.PointingHandCursor)
        self.next_btn.setToolTip("下一频道 / 下一集")
        self.next_btn.setAccessibleName("下一个")
        self.next_btn.clicked.connect(self._on_next)
        bot_lay.addWidget(self.next_btn)

        self.mute_btn = QPushButton("", self._bot_hud)
        self.mute_btn.setIconSize(ico_sz)
        self.mute_btn.setFixedSize(28, 28)
        self.mute_btn.setFocusPolicy(Qt.NoFocus)
        self.mute_btn.setCursor(Qt.PointingHandCursor)
        self.mute_btn.setToolTip("静音切换")
        self.mute_btn.setAccessibleName("静音切换")
        self.mute_btn.clicked.connect(self._on_mute)
        bot_lay.addWidget(self.mute_btn)

        self.vol_slider = ClickJumpSlider(Qt.Horizontal, self._bot_hud)
        self.vol_slider.setObjectName("pipVolSlider")
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(80)
        self.vol_slider.setSingleStep(5)
        self.vol_slider.setPageStep(10)
        self.vol_slider.setFixedWidth(74)
        self.vol_slider.setFixedHeight(20)
        self.vol_slider.setFocusPolicy(Qt.NoFocus)
        self.vol_slider.setToolTip("音量调节")
        self.vol_slider.setAccessibleName("小窗音量")
        self.vol_slider.valueChanged.connect(self._on_vol_slider_changed)
        bot_lay.addWidget(self.vol_slider)

        bot_lay.addStretch(1)
        root.addWidget(self._bot_hud)

        self._theme_bound = True
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._bind_screen_signals()

    def theme_tokens(self) -> dict[str, str]:
        """Return dynamic 4-theme colors for the PiP canvas and translucent HUD (WCAG >= 4.5:1)."""
        t = studio_theme.token
        return {
            "theme": studio_theme.name,
            "canvas_bg": t("bg"),
            "hud_bg": t("surface"),
            "title_fg": t("text"),
            "icon_fg": t("text"),
            "placeholder_fg": t("muted"),
            "rim": t("border_strong"),
            "hover_bg": t("hover"),
            "pressed_bg": t("pressed"),
            "checked_bg": t("accent_bg"),
            "accent": t("accent"),
            "track": t("track"),
        }

    def apply_theme(self) -> None:
        """Apply current 4-theme tokens across PiP HUD bars, buttons, title, icons, and painted canvas."""
        if self._shut or not _qt_valid(self):
            return
        toks = self.theme_tokens()
        theme_sig = (
            toks["theme"],
            toks["canvas_bg"],
            toks["hud_bg"],
            toks["title_fg"],
            toks["icon_fg"],
            toks["placeholder_fg"],
            toks["rim"],
            toks["hover_bg"],
            toks["pressed_bg"],
            toks["checked_bg"],
            toks["accent"],
            toks["track"],
        )
        if self._applied_theme_sig == theme_sig and bool(self._top_hud.styleSheet()):
            return
        self._applied_theme_sig = theme_sig
        hud_col = QColor(toks["hud_bg"])
        hover_col = QColor(toks["hover_bg"])
        pressed_col = QColor(toks["pressed_bg"])
        checked_col = QColor(toks["checked_bg"])
        self._top_hud.setStyleSheet(
            f"background: qlineargradient(x1:0,y1:0,x2:0,y2:1, "
            f"stop:0 {_rgba_css(hud_col, 232)}, stop:0.68 {_rgba_css(hud_col, 152)}, stop:1 {_rgba_css(hud_col, 0)});"
        )
        self._bot_hud.setStyleSheet(
            f"background: qlineargradient(x1:0,y1:0,x2:0,y2:1, "
            f"stop:0 {_rgba_css(hud_col, 0)}, stop:0.32 {_rgba_css(hud_col, 152)}, stop:1 {_rgba_css(hud_col, 236)});"
        )
        self.title_lbl.setStyleSheet(
            f"color: {toks['title_fg']}; font-size: 12px; font-weight: 600; background: transparent;"
        )
        btn_qss = (
            f"QPushButton {{ color: {toks['icon_fg']}; background: transparent; border: none; "
            f"border-radius: 6px; padding: 0px; }}"
            f"QPushButton:hover {{ color: {toks['title_fg']}; background: {_rgba_css(hover_col, 210)}; }}"
            f"QPushButton:pressed {{ background: {_rgba_css(pressed_col, 230)}; }}"
            f"QPushButton:checked {{ background: {_rgba_css(checked_col, 215)}; }}"
        )
        for btn, icon_name in (
            (self.pin_btn, "pin"),
            (self.restore_btn, "maximize_fit"),
            (self.close_btn, "x"),
            (self.prev_btn, "skip_back"),
            (self.next_btn, "skip_forward"),
        ):
            btn.setStyleSheet(btn_qss)
            btn.setIcon(studio_theme.icon(icon_name, "text", 15))
        self.play_btn.setStyleSheet(btn_qss)
        self.mute_btn.setStyleSheet(btn_qss)
        self.vol_slider.setStyleSheet(
            f"QSlider#pipVolSlider {{ background: transparent; }}"
            f"QSlider#pipVolSlider::groove:horizontal {{"
            f"  height: 4px; background: {toks['track']}; border-radius: 2px;"
            f"}}"
            f"QSlider#pipVolSlider::sub-page:horizontal {{"
            f"  height: 4px; background: {toks['accent']}; border-radius: 2px;"
            f"}}"
            f"QSlider#pipVolSlider::handle:horizontal {{"
            f"  width: 10px; height: 10px; margin: -3px 0; border-radius: 5px;"
            f"  background: {toks['title_fg']}; border: 1px solid {toks['accent']};"
            f"}}"
        )
        self._sync_play_icon(self._is_player_playing())
        self._sync_mute_icon()
        self.update()

    def _bind_screen_signals(self) -> None:
        app = QGuiApplication.instance()
        if app is not None and not self._screen_signals_bound:
            self._screen_signals_bound = True
            for sig_name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
                sig = getattr(app, sig_name, None)
                if sig is not None:
                    try:
                        sig.connect(self._on_screens_changed)
                    except (RuntimeError, TypeError) as exc:
                        _log.debug("[E_PIP_SCREEN_BIND] %s: %s", sig_name, exc)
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
                    except (RuntimeError, TypeError) as exc:
                        _log.debug("[E_PIP_SCREEN_BIND] %s: %s", sig_name, exc)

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
        self.clamp_to_available_screen()

    def clamp_to_available_screen(self, *, screens=None, primary_screen=None) -> QRect:
        """Clamp PiP size and position strictly inside a visible screen's ``availableGeometry``.

        Handles secondary monitor unplug and ``100% <-> 150% <-> 200%`` DPI scaling shifts.
        """
        if not _qt_valid(self):
            return QRect()
        live_screens = list(screens) if screens is not None else list(QGuiApplication.screens() or ())
        prim = primary_screen if primary_screen is not None else QApplication.primaryScreen()
        geos: list[QRect] = []
        for scr in live_screens:
            if scr is None:
                continue
            try:
                g = scr.availableGeometry()
            except Exception as exc:  # noqa: BLE001
                _log.debug("[E_PIP_SCREEN_GEO] %s", exc)
                continue
            if g.isValid() and g.width() > 0 and g.height() > 0:
                geos.append(QRect(g))
        prim_geo: QRect | None = None
        if prim is not None:
            try:
                pg = prim.availableGeometry()
                if pg.isValid() and pg.width() > 0 and pg.height() > 0:
                    prim_geo = QRect(pg)
            except Exception as exc:  # noqa: BLE001
                _log.debug("[E_PIP_SCREEN_GEO] %s", exc)
        if not geos and prim_geo is not None:
            geos.append(prim_geo)
        if not geos:
            return QRect(self.geometry())

        cur = QRect(self.pos(), self.size())
        target_geo: QRect | None = None
        best_area = 0
        for g in geos:
            inter = cur.intersected(g)
            area = max(0, inter.width()) * max(0, inter.height())
            if area > best_area:
                best_area = area
                target_geo = g
        if target_geo is None:
            target_geo = prim_geo if prim_geo is not None else geos[0]

        max_w = max(1, target_geo.width())
        max_h = max(1, target_geo.height())
        min_w = min(_DEFAULT_MIN_W, max_w)
        min_h = min(_DEFAULT_MIN_H, max_h)
        if self.minimumWidth() != min_w or self.minimumHeight() != min_h:
            self.setMinimumSize(min_w, min_h)

        w = max(min_w, self.width())
        h = max(min_h, self.height())
        if w > max_w or h > max_h:
            scale = min(max_w / float(w), max_h / float(h))
            w = max(min_w, min(max_w, int(w * scale)))
            h = max(min_h, min(max_h, int(round(w * 9 / 16))))
            if h > max_h:
                h = max_h
                w = max(min_w, min(max_w, int(round(h * 16 / 9))))
            self.resize(w, h)

        max_x = target_geo.left() + target_geo.width() - w
        max_y = target_geo.top() + target_geo.height() - h
        x = max(target_geo.left(), min(self.x(), max_x))
        y = max(target_geo.top(), min(self.y(), max_y))
        if (x, y) != (self.x(), self.y()):
            self.move(x, y)
        return QRect(x, y, w, h)

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def owner_workspace(self) -> str:
        return self._owner_ws

    def attach(self, workspace_id: str, player, title: str = "") -> None:
        if self._shut or not _qt_valid(self):
            return
        if self._active or self._player is not None or self._sink is not None:
            self.detach()
        self._owner_ws = str(workspace_id or "")
        self._player = player
        self._active = True
        self._frame_img = None
        self._cached_display_key = None
        self._cached_display_img = None
        self._transform_rotation = 0
        self._transform_mirrored = False
        fallback_title = "小窗"
        if _qt_valid(player):
            now_lbl = getattr(player, "now_lbl", None)
            if _qt_valid(now_lbl) and hasattr(now_lbl, "text"):
                try:
                    fallback_title = now_lbl.text() or "小窗"
                except RuntimeError:
                    fallback_title = "小窗"
        self.title_lbl.setText(title or fallback_title)
        self._bind_player_signals(player)
        self._pull_current_sink_frame()
        self._place_default_corner()
        self._sync_play_icon(self._is_player_playing())
        self._sync_mute_icon()
        self._sync_vol_from_player()
        if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            self.show()
            self.raise_()
        self.update()

    def _get_transform_owner(self):
        if self._transform_ref is not None:
            owner = self._transform_ref()
            if owner is not None and _qt_valid(owner):
                return owner
            return None
        owner = self._transform_fallback
        if owner is not None and _qt_valid(owner):
            return owner
        return None

    def _store_transform_owner(self, owner: object | None) -> None:
        self._transform_ref = None
        self._transform_fallback = None
        if owner is None:
            return
        try:
            self._transform_ref = weakref.ref(owner)
        except TypeError:
            self._transform_fallback = owner

    def _unbind_transform_signal(self) -> None:
        owner = self._get_transform_owner()
        self._transform_ref = None
        self._transform_fallback = None
        if owner is not None and _qt_valid(owner):
            sig = getattr(owner, "transform_changed", None)
            if sig is not None and hasattr(sig, "disconnect"):
                try:
                    sig.disconnect(self._on_player_transform_changed)
                except (RuntimeError, TypeError) as exc:
                    _log.debug("[E_PIP_DISCONNECT_TRANSFORM] %s", exc)

    def _pull_current_sink_frame(self) -> bool:
        """Pull an immediate frame from the currently bound sink so transform/rebind never shows stale pixels."""
        sink = self._sink
        if self._shut or not self._active or sink is None or not _qt_valid(sink):
            return False
        getter = getattr(sink, "videoFrame", None)
        if not callable(getter):
            return False
        try:
            frame = getter()
            if frame is not None and hasattr(frame, "isValid") and frame.isValid():
                img = frame.toImage()
                if not img.isNull():
                    self._frame_img = img
                    self._cached_display_key = None
                    self._cached_display_img = None
                    return True
        except Exception as exc:  # noqa: BLE001
            _log.debug("[E_PIP_PULL_FRAME] %s", exc)
        return False

    def _bind_player_signals(self, player) -> None:
        if self._shut or player is None or not _qt_valid(player):
            return
        sink = player.video_sink() if hasattr(player, "video_sink") else None
        if sink is not None and _qt_valid(sink) and sink is not self._sink and hasattr(sink, "videoFrameChanged"):
            if self._sink is not None and _qt_valid(self._sink):
                try:
                    self._sink.videoFrameChanged.disconnect(self._on_video_frame)
                except (RuntimeError, TypeError) as exc:
                    _log.debug("[E_PIP_DISCONNECT_SINK] %s", exc)
            try:
                sink.videoFrameChanged.connect(self._on_video_frame)
                self._sink = sink
            except Exception as exc:  # noqa: BLE001
                _log.warning("[E_PIP_BIND_SINK] failed to connect videoFrameChanged: %s", exc)
                self._sink = None
        mp = getattr(player, "_mp", None)
        if mp is not None and _qt_valid(mp) and mp is not self._mp_connected and hasattr(mp, "playbackStateChanged"):
            if self._mp_connected is not None and _qt_valid(self._mp_connected):
                try:
                    self._mp_connected.playbackStateChanged.disconnect(self._on_playback_state_changed)
                except (RuntimeError, TypeError) as exc:
                    _log.debug("[E_PIP_DISCONNECT_MP] %s", exc)
            try:
                mp.playbackStateChanged.connect(self._on_playback_state_changed)
                self._mp_connected = mp
            except Exception as exc:  # noqa: BLE001
                _log.warning("[E_PIP_BIND_MP] failed to connect playbackStateChanged: %s", exc)
                self._mp_connected = None
        mute_btn = getattr(player, "mute_btn", None)
        if mute_btn is not None and _qt_valid(mute_btn) and mute_btn is not self._mute_btn_connected and hasattr(mute_btn, "toggled"):
            if self._mute_btn_connected is not None and _qt_valid(self._mute_btn_connected):
                try:
                    self._mute_btn_connected.toggled.disconnect(self._sync_mute_icon)
                except (RuntimeError, TypeError) as exc:
                    _log.debug("[E_PIP_DISCONNECT_MUTE] %s", exc)
            try:
                mute_btn.toggled.connect(self._sync_mute_icon)
                self._mute_btn_connected = mute_btn
            except Exception as exc:  # noqa: BLE001
                _log.warning("[E_PIP_BIND_MUTE] failed to connect mute_btn.toggled: %s", exc)
                self._mute_btn_connected = None
        vol_slider = getattr(player, "vol_slider", None)
        if (
            vol_slider is not None
            and _qt_valid(vol_slider)
            and vol_slider is not self._vol_slider_connected
            and hasattr(vol_slider, "valueChanged")
        ):
            if self._vol_slider_connected is not None and _qt_valid(self._vol_slider_connected):
                try:
                    self._vol_slider_connected.valueChanged.disconnect(self._sync_vol_from_player)
                except (RuntimeError, TypeError) as exc:
                    _log.debug("[E_PIP_DISCONNECT_VOL] %s", exc)
            try:
                vol_slider.valueChanged.connect(self._sync_vol_from_player)
                self._vol_slider_connected = vol_slider
            except Exception as exc:  # noqa: BLE001
                _log.warning("[E_PIP_BIND_VOL] failed to connect vol_slider.valueChanged: %s", exc)
                self._vol_slider_connected = None
        gen_sig = getattr(player, "playback_generation_changed", None)
        if gen_sig is not None and player is not self._gen_player_connected:
            try:
                gen_sig.connect(self._on_player_generation_changed)
                self._gen_player_connected = player
            except Exception as exc:  # noqa: BLE001
                _log.warning("[E_PIP_BIND_GEN] failed to connect playback_generation_changed: %s", exc)
                self._gen_player_connected = None
        ft_owner, ft_sig = _resolve_transform_source(player)
        cur_ft = self._get_transform_owner()
        if ft_owner is not None and ft_sig is not None:
            if ft_owner is not cur_ft:
                self._unbind_transform_signal()
                try:
                    ft_sig.connect(self._on_player_transform_changed)
                    self._store_transform_owner(ft_owner)
                except Exception as exc:  # noqa: BLE001
                    _log.warning("[E_PIP_BIND_TRANSFORM] failed to connect transform_changed: %s", exc)
                    self._store_transform_owner(None)
            try:
                self._transform_rotation = int(getattr(ft_owner, "rotation", 0) or 0) % 360
                self._transform_mirrored = bool(getattr(ft_owner, "mirrored", False))
            except (TypeError, ValueError, RuntimeError):
                pass

    def _on_player_transform_changed(self, rotation: int = 0, mirrored: bool = False) -> None:
        """Immediately rebind to the active QVideoSink & refresh orientation on rotate/mirror."""
        if self._shut or not self._active or not _qt_valid(self) or not _qt_valid(self._player):
            return
        self._transform_rotation = int(rotation or 0) % 360
        self._transform_mirrored = bool(mirrored)
        self._cached_display_key = None
        self._cached_display_img = None
        self._last_frame_ts = 0.0
        self._bind_player_signals(self._player)
        if self._frame_img is None or self._frame_img.isNull():
            self._pull_current_sink_frame()
        if self._sink is None and self.isVisible() and _qt_valid(self._resync_timer):
            self._resync_timer.start(0)
        self.update()

    def _on_player_generation_changed(self, _gen: int = 0) -> None:
        if self._shut or not self._active or not _qt_valid(self) or not _qt_valid(self._player):
            return
        if _qt_valid(self._resync_timer):
            self._resync_timer.start(0)

    def _resync_player_bindings(self) -> None:
        if self._shut or not self._active or not _qt_valid(self) or not _qt_valid(self._player):
            return
        self._bind_player_signals(self._player)
        self._sync_title_from_player()
        self._sync_play_icon(self._is_player_playing())
        self._sync_mute_icon()
        self._sync_vol_from_player()

    def _sync_title_from_player(self) -> None:
        player = self._player
        if self._shut or not self._active or not _qt_valid(self) or not _qt_valid(player):
            return
        try:
            now_lbl = getattr(player, "now_lbl", None)
            txt = now_lbl.text().strip() if (_qt_valid(now_lbl) and hasattr(now_lbl, "text")) else ""
            if txt and txt != "未选择影片":
                self.set_title(txt)
        except RuntimeError:
            pass

    def _on_playback_state_changed(self, _state=None) -> None:
        if not self._shut and self._active and _qt_valid(self):
            self._sync_play_icon(self._is_player_playing())

    def _sync_mute_icon(self, muted: bool | None = None) -> None:
        if not _qt_valid(self):
            return
        if muted is None:
            player = self._player
            mute_btn = getattr(player, "mute_btn", None) if _qt_valid(player) else None
            try:
                if _qt_valid(mute_btn):
                    muted = bool(mute_btn.isChecked())
                else:
                    audio = (
                        getattr(player, "_audio_out", None) or getattr(player, "_audio", None)
                        if _qt_valid(player)
                        else None
                    )
                    muted = bool(audio.isMuted()) if (_qt_valid(audio) and callable(getattr(audio, "isMuted", None))) else False
            except RuntimeError:
                muted = False
        try:
            btn = getattr(self, "mute_btn", None)
            if _qt_valid(btn):
                btn.setIcon(studio_theme.icon("volume_mute" if muted else "volume", "text", 15))
        except RuntimeError:
            pass

    def _sync_vol_from_player(self, value: int | None = None) -> None:
        if self._shut or self._syncing_vol or not _qt_valid(self):
            return
        slider = getattr(self, "vol_slider", None)
        if not _qt_valid(slider):
            return
        target: int | None = None
        if value is not None:
            try:
                target = int(value)
            except (TypeError, ValueError):
                target = None
        if target is None:
            player = self._player
            if _qt_valid(player):
                p_vol = getattr(player, "vol_slider", None)
                if _qt_valid(p_vol) and hasattr(p_vol, "value"):
                    try:
                        target = int(p_vol.value())
                    except RuntimeError:
                        target = None
                if target is None:
                    audio = getattr(player, "_audio_out", None) or getattr(player, "_audio", None)
                    if _qt_valid(audio) and callable(getattr(audio, "volume", None)):
                        try:
                            target = int(round(float(audio.volume()) * 100.0))
                        except (RuntimeError, TypeError, ValueError):
                            target = None
        if target is None:
            return
        clamped = max(slider.minimum(), min(slider.maximum(), target))
        self._syncing_vol = True
        try:
            if slider.value() != clamped:
                slider.setValue(clamped)
        except RuntimeError:
            pass
        finally:
            self._syncing_vol = False

    def _on_vol_slider_changed(self, value: int) -> None:
        if self._shut or self._syncing_vol or not _qt_valid(self):
            return
        vol = max(0, min(100, int(value)))
        player = self._player
        self._syncing_vol = True
        try:
            if _qt_valid(player):
                p_vol = getattr(player, "vol_slider", None)
                if _qt_valid(p_vol) and hasattr(p_vol, "setValue"):
                    lo = p_vol.minimum() if hasattr(p_vol, "minimum") else 0
                    hi = p_vol.maximum() if hasattr(p_vol, "maximum") else 100
                    clamped = max(lo, min(hi, vol))
                    if not hasattr(p_vol, "value") or p_vol.value() != clamped:
                        p_vol.setValue(clamped)
                elif callable(getattr(player, "set_volume", None)):
                    player.set_volume(vol)
                else:
                    audio = getattr(player, "_audio_out", None) or getattr(player, "_audio", None)
                    if _qt_valid(audio) and callable(getattr(audio, "setVolume", None)):
                        audio.setVolume(vol / 100.0)
        except RuntimeError:
            pass
        finally:
            self._syncing_vol = False
        if not (_qt_valid(player) and _qt_valid(getattr(player, "mute_btn", None))):
            self._sync_mute_icon(vol == 0)

    def set_frame_cap(self, fps: int) -> None:
        """Upper bound of mirrored frames per second (default about 30)."""
        self._min_frame_gap = 0.96 / max(1, min(60, int(fps)))

    def set_title(self, title: str) -> None:
        if title and _qt_valid(self) and _qt_valid(self.title_lbl):
            self.title_lbl.setText(str(title))
            self.update()

    def update_title(self, title: str) -> None:
        self.set_title(title)

    def _is_player_playing(self) -> bool:
        player = self._player
        if player is None or not _qt_valid(player):
            return False
        try:
            is_playing_fn = getattr(player, "is_playing", None)
            if callable(is_playing_fn):
                return bool(is_playing_fn())
            playing_attr = getattr(player, "playing", None)
            if isinstance(playing_attr, bool):
                return playing_attr
        except RuntimeError:
            return False
        return False

    def _sync_play_icon(self, playing: bool) -> None:
        if not _qt_valid(self):
            return
        try:
            btn = getattr(self, "play_btn", None)
            if _qt_valid(btn):
                btn.setIcon(studio_theme.icon("pause" if playing else "play", "text", 15))
        except RuntimeError:
            pass

    def pause_if_playing(self) -> None:
        player = self._player
        if player is None or not _qt_valid(player):
            self._sync_play_icon(False)
            return
        try:
            pause_if_fn = getattr(player, "pause_if_playing", None)
            if callable(pause_if_fn):
                pause_if_fn()
            elif self._is_player_playing():
                pause_fn = getattr(player, "pause", None)
                toggle_fn = getattr(player, "toggle_play", None)
                inner = getattr(player, "_mp", None)
                if callable(pause_fn):
                    pause_fn()
                elif callable(toggle_fn):
                    toggle_fn()
                elif inner is not None and _qt_valid(inner) and callable(getattr(inner, "pause", None)):
                    inner.pause()
        except RuntimeError:
            pass
        self._sync_play_icon(False)

    def _stop_internal_timers(self) -> None:
        for timer in (self._resync_timer, self._title_sync_timer):
            if _qt_valid(timer):
                try:
                    timer.stop()
                except RuntimeError:
                    pass

    def detach(self) -> None:
        release_media_focus("pip")
        self._stop_internal_timers()
        self._unbind_transform_signal()
        if self._sink is not None and _qt_valid(self._sink):
            try:
                self._sink.videoFrameChanged.disconnect(self._on_video_frame)
            except (RuntimeError, TypeError) as exc:
                _log.debug("[E_PIP_DISCONNECT_SINK] %s", exc)
        if self._mp_connected is not None and _qt_valid(self._mp_connected):
            try:
                self._mp_connected.playbackStateChanged.disconnect(self._on_playback_state_changed)
            except (RuntimeError, TypeError) as exc:
                _log.debug("[E_PIP_DISCONNECT_MP] %s", exc)
        if self._mute_btn_connected is not None and _qt_valid(self._mute_btn_connected):
            try:
                self._mute_btn_connected.toggled.disconnect(self._sync_mute_icon)
            except (RuntimeError, TypeError) as exc:
                _log.debug("[E_PIP_DISCONNECT_MUTE] %s", exc)
        if self._vol_slider_connected is not None and _qt_valid(self._vol_slider_connected):
            try:
                self._vol_slider_connected.valueChanged.disconnect(self._sync_vol_from_player)
            except (RuntimeError, TypeError) as exc:
                _log.debug("[E_PIP_DISCONNECT_VOL] %s", exc)
        if self._gen_player_connected is not None and _qt_valid(self._gen_player_connected):
            try:
                self._gen_player_connected.playback_generation_changed.disconnect(self._on_player_generation_changed)
            except (RuntimeError, TypeError) as exc:
                _log.debug("[E_PIP_DISCONNECT_GEN] %s", exc)
        self._sink = None
        self._mp_connected = None
        self._mute_btn_connected = None
        self._vol_slider_connected = None
        self._gen_player_connected = None
        self._player = None
        self._owner_ws = ""
        self._active = False
        self._frame_img = None
        self._cached_display_key = None
        self._cached_display_img = None
        self._transform_rotation = 0
        self._transform_mirrored = False
        if _qt_valid(self):
            self._sync_play_icon(False)
            self._sync_mute_icon(False)
            try:
                self.hide()
            except RuntimeError:
                pass

    def _place_default_corner(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        self.move(geo.right() - self.width() - 24, geo.bottom() - self.height() - 28)
        self.clamp_to_available_screen()

    def _on_video_frame(self, frame) -> None:
        if self._shut or not self._active or frame is None or not _qt_valid(self):
            return
        now = time.monotonic()
        if now - self._last_frame_ts < self._min_frame_gap:  # ~30fps cap for ultra-low CPU
            return
        self._last_frame_ts = now
        try:
            if frame.isValid():
                img = frame.toImage()
                if not img.isNull():
                    self._frame_img = img
                    self._cached_display_key = None
                    self._cached_display_img = None
                    self.update()
        except Exception as exc:  # noqa: BLE001
            if now - self._last_frame_err_ts >= 5.0:
                self._last_frame_err_ts = now
                _log.warning("[E_PIP_FRAME] failed to mirror video frame: %s", exc)

    def _on_pin_toggled(self, checked: bool) -> None:
        self._pinned = bool(checked)
        was_visible = self.isVisible()
        self._toggling_pin = True
        try:
            self.setWindowFlag(Qt.WindowStaysOnTopHint, self._pinned)
            if was_visible and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
                self.show()
                self.raise_()
        finally:
            self._toggling_pin = False

    def _focus_alias_owner(self) -> str | None:
        ws = str(self._owner_ws or "").strip().lower()
        if ws == "cinema":
            return "cinema"
        if ws == "live":
            return "live"
        if ws in {"javdb", "portal"}:
            return "portal"
        return None

    def _on_toggle_play(self) -> None:
        player = self._player
        if player is None or not _qt_valid(player) or not hasattr(player, "toggle_play"):
            return
        was_playing = self._is_player_playing()
        has_state = callable(getattr(player, "is_playing", None)) or isinstance(
            getattr(player, "playing", None), bool
        )
        try:
            player.toggle_play()
        except RuntimeError:
            return
        now_playing = self._is_player_playing() if has_state else (not was_playing)
        self._sync_play_icon(now_playing)
        if now_playing:
            claim_media_focus(
                "pip",
                self.pause_if_playing,
                alias_of=self._focus_alias_owner(),
            )

    def _on_prev(self) -> None:
        if not _qt_valid(self._player):
            return
        if self._owner_ws == "live" and hasattr(self._player, "previous_channel_requested"):
            self._player.previous_channel_requested.emit()
        elif hasattr(self._player, "prev_episode_requested"):
            self._player.prev_episode_requested.emit()
        self._sync_title_from_player()
        if _qt_valid(self._title_sync_timer):
            self._title_sync_timer.start(0)

    def _on_next(self) -> None:
        if not _qt_valid(self._player):
            return
        if self._owner_ws == "live" and hasattr(self._player, "next_channel_requested"):
            self._player.next_channel_requested.emit()
        elif hasattr(self._player, "next_episode_requested"):
            self._player.next_episode_requested.emit()
        self._sync_title_from_player()
        if _qt_valid(self._title_sync_timer):
            self._title_sync_timer.start(0)

    def _on_mute(self) -> None:
        player = self._player
        if not _qt_valid(player):
            return
        mute_btn = getattr(player, "mute_btn", None)
        if _qt_valid(mute_btn):
            mute_btn.toggle()
            self._sync_mute_icon(bool(mute_btn.isChecked()))
            return
        toggle_fn = getattr(player, "toggle_mute", None)
        if callable(toggle_fn):
            toggle_fn()
            self._sync_mute_icon()
            return
        audio = getattr(player, "_audio_out", None) or getattr(player, "_audio", None)
        if _qt_valid(audio) and callable(getattr(audio, "isMuted", None)) and callable(getattr(audio, "setMuted", None)):
            try:
                new_muted = not bool(audio.isMuted())
                audio.setMuted(new_muted)
                self._sync_mute_icon(new_muted)
            except RuntimeError:
                pass

    def _emit_restore(self) -> None:
        ws = self._owner_ws
        self.detach()
        if ws:
            self.restore_requested.emit(ws)

    def _emit_close(self) -> None:
        ws = self._owner_ws
        self.detach()
        if ws:
            self.closed_by_user.emit(ws)

    def _display_frame_image(self) -> QImage | None:
        """Return the current mirrored/rotated QImage matching the host player's FrameTransform."""
        img = self._frame_img
        if img is None or img.isNull():
            return None
        rot = int(self._transform_rotation or 0) % 360
        mir = bool(self._transform_mirrored)
        if rot == 0 and not mir:
            return img
        key = (id(img), rot, mir)
        if self._cached_display_key == key and self._cached_display_img is not None:
            return self._cached_display_img
        xf = QTransform()
        if rot:
            xf.rotate(float(rot))
        if mir:
            xf.scale(-1.0, 1.0)
        transformed = img.transformed(xf, Qt.SmoothTransformation)
        self._cached_display_key = key
        self._cached_display_img = transformed
        return transformed

    def paintEvent(self, _event) -> None:  # noqa: N802
        toks = self.theme_tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.fillRect(self.rect(), QColor(toks["canvas_bg"]))
        display_img = self._display_frame_image()
        if display_img is not None and not display_img.isNull():
            target = display_img.size().scaled(self.size(), Qt.KeepAspectRatio)
            x = (self.width() - target.width()) // 2
            y = (self.height() - target.height()) // 2
            p.drawImage(QRect(x, y, target.width(), target.height()), display_img)
        else:
            p.setPen(QColor(toks["placeholder_fg"]))
            p.drawText(self.rect(), Qt.AlignCenter, self.title_lbl.text() or "小窗播放中")
        rim_col = QColor(toks["rim"])
        rim_col.setAlpha(165 if studio_theme.is_dark else 215)
        p.setPen(QPen(rim_col, 1.0))
        p.drawRect(0, 0, self.width() - 1, self.height() - 1)
        p.end()

    def hideEvent(self, event) -> None:  # noqa: N802
        if not self._toggling_pin:
            self._stop_internal_timers()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._shut and self.isWindow():
            self._rebind_tracked_screen()
            self.clamp_to_available_screen()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self._top_hud.show()
        self._bot_hud.show()
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        if self._frame_img is not None:
            self._top_hud.hide()
            self._bot_hud.hide()
        self.update()
        super().leaveEvent(event)

    def mouseDoubleClickEvent(self, _event) -> None:  # noqa: N802
        self._emit_restore()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            if pos.x() >= self.width() - 18 and pos.y() >= self.height() - 18:
                self._resizing = True
                self._resize_origin = event.globalPosition().toPoint()
                self._resize_start_size = self.size()
            else:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._resizing and self._resize_origin is not None and self._resize_start_size is not None:
            delta = event.globalPosition().toPoint() - self._resize_origin
            new_w = max(_DEFAULT_MIN_W, min(760, self._resize_start_size.width() + delta.x()))
            new_h = max(_DEFAULT_MIN_H, int(round(new_w * 9 / 16)))
            self.resize(new_w, new_h)
            event.accept()
            return
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        was_moved_or_resized = self._drag_offset is not None or self._resizing
        self._drag_offset = None
        self._resizing = False
        self._resize_origin = None
        self._resize_start_size = None
        if was_moved_or_resized and not self._shut and self.isWindow():
            self.clamp_to_available_screen()
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_internal_timers()
        ws = self._owner_ws
        if self._active or self._player is not None or self._sink is not None:
            self.detach()
            if ws:
                self.closed_by_user.emit(ws)
        super().closeEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        etype = event.type()
        if etype == QEvent.WindowStateChange and self.isMinimized():
            self.showNormal()
        elif etype in (
            getattr(QEvent, "ScreenChangeInternal", None),
            getattr(QEvent, "DevicePixelRatioChange", None),
        ):
            if not self._shut and self.isWindow():
                self._rebind_tracked_screen()
                self.clamp_to_available_screen()
        super().changeEvent(event)

    def shutdown(self) -> None:
        """Idempotent full teardown: stops timers, detaches player, unbinds theme & screen listeners."""
        if self._shut:
            return
        self._shut = True
        stop_animations_for(self)
        self._stop_internal_timers()
        for timer, slot in (
            (self._resync_timer, self._resync_player_bindings),
            (self._title_sync_timer, self._sync_title_from_player),
        ):
            if _qt_valid(timer):
                try:
                    timer.timeout.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        self.detach()
        self._unbind_screen_signals()
        if self._theme_bound:
            self._theme_bound = False
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()
        if _qt_valid(self):
            try:
                self.hide()
            except RuntimeError:
                pass


PipWindow = MiniPiPWindow

__all__ = ["ClickJumpSlider", "MiniPiPWindow", "PipWindow", "install_click_jump_behavior"]

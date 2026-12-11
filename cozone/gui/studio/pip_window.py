"""Zero-reparent frameless always-on-top Mini Picture-in-Picture (PiP) floating player."""
from __future__ import annotations

import os
import time

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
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
        self.setMinimumSize(300, 170)
        self.resize(420, 236)

        self._owner_ws: str = ""
        self._player = None
        self._sink = None
        self._mp_connected = None
        self._mute_btn_connected = None
        self._gen_player_connected = None
        self._active = False
        self._pinned = True
        self._last_frame_ts = 0.0
        self._min_frame_gap = 0.032
        self._frame_img: QImage | None = None
        self._drag_offset: QPoint | None = None
        self._resizing = False
        self._resize_origin: QPoint | None = None
        self._resize_start_size: QSize | None = None
        self._hovered = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Top translucent HUD bar (hover-reveal)
        self._top_hud = QWidget(self)
        self._top_hud.setStyleSheet(
            "background: qlineargradient(x1:0,y1:0,x2:0,y2:1, "
            "stop:0 rgba(8,8,10,196), stop:0.65 rgba(8,8,10,92), stop:1 rgba(8,8,10,0));"
        )
        top_lay = QHBoxLayout(self._top_hud)
        top_lay.setContentsMargins(10, 6, 8, 10)
        top_lay.setSpacing(2)

        self.title_lbl = QLabel("小窗", self._top_hud)
        self.title_lbl.setTextFormat(Qt.PlainText)
        self.title_lbl.setStyleSheet("color: #ffffff; font-size: 12px; font-weight: 600; background: transparent;")
        top_lay.addWidget(self.title_lbl, 1)

        btn_qss = (
            "QPushButton { color: #F4F4F6; background: transparent; border: none; "
            "border-radius: 6px; padding: 0px; }"
            "QPushButton:hover { color: #ffffff; background: rgba(255,255,255,0.16); }"
            "QPushButton:pressed { background: rgba(255,255,255,0.24); }"
            "QPushButton:checked { background: rgba(255,255,255,0.18); }"
        )
        ico_sz = QSize(15, 15)

        self.pin_btn = QPushButton("", self._top_hud)
        self.pin_btn.setIcon(studio_theme.icon("pin", size=15, color_override="#F4F4F6"))
        self.pin_btn.setIconSize(ico_sz)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(True)
        self.pin_btn.setFixedSize(28, 28)
        self.pin_btn.setFocusPolicy(Qt.NoFocus)
        self.pin_btn.setCursor(Qt.PointingHandCursor)
        self.pin_btn.setToolTip("置顶窗口")
        self.pin_btn.setAccessibleName("置顶窗口")
        self.pin_btn.setStyleSheet(btn_qss)
        self.pin_btn.toggled.connect(self._on_pin_toggled)
        top_lay.addWidget(self.pin_btn)

        self.restore_btn = QPushButton("", self._top_hud)
        self.restore_btn.setIcon(studio_theme.icon("maximize_fit", size=15, color_override="#F4F4F6"))
        self.restore_btn.setIconSize(ico_sz)
        self.restore_btn.setFixedSize(28, 28)
        self.restore_btn.setFocusPolicy(Qt.NoFocus)
        self.restore_btn.setCursor(Qt.PointingHandCursor)
        self.restore_btn.setToolTip("返回主窗口")
        self.restore_btn.setAccessibleName("返回主窗口")
        self.restore_btn.setStyleSheet(btn_qss)
        self.restore_btn.clicked.connect(self._emit_restore)
        top_lay.addWidget(self.restore_btn)

        self.close_btn = QPushButton("", self._top_hud)
        self.close_btn.setIcon(studio_theme.icon("x", size=15, color_override="#F4F4F6"))
        self.close_btn.setIconSize(ico_sz)
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setToolTip("关闭小窗并停止播放")
        self.close_btn.setAccessibleName("关闭小窗")
        self.close_btn.setStyleSheet(btn_qss)
        self.close_btn.clicked.connect(self._emit_close)
        top_lay.addWidget(self.close_btn)
        root.addWidget(self._top_hud)

        root.addStretch(1)

        # Bottom translucent transport HUD
        self._bot_hud = QWidget(self)
        self._bot_hud.setStyleSheet(
            "background: qlineargradient(x1:0,y1:0,x2:0,y2:1, "
            "stop:0 rgba(8,8,10,0), stop:0.35 rgba(8,8,10,92), stop:1 rgba(8,8,10,204));"
        )
        bot_lay = QHBoxLayout(self._bot_hud)
        bot_lay.setContentsMargins(10, 12, 10, 8)
        bot_lay.setSpacing(6)
        bot_lay.addStretch(1)

        self.prev_btn = QPushButton("", self._bot_hud)
        self.prev_btn.setIcon(studio_theme.icon("skip_back", size=15, color_override="#F4F4F6"))
        self.prev_btn.setIconSize(ico_sz)
        self.prev_btn.setFixedSize(28, 28)
        self.prev_btn.setFocusPolicy(Qt.NoFocus)
        self.prev_btn.setCursor(Qt.PointingHandCursor)
        self.prev_btn.setToolTip("上一频道 / 上一集")
        self.prev_btn.setAccessibleName("上一个")
        self.prev_btn.setStyleSheet(btn_qss)
        self.prev_btn.clicked.connect(self._on_prev)
        bot_lay.addWidget(self.prev_btn)

        self.play_btn = QPushButton("", self._bot_hud)
        self.play_btn.setIcon(studio_theme.icon("play", size=15, color_override="#F4F4F6"))
        self.play_btn.setIconSize(ico_sz)
        self.play_btn.setFixedSize(28, 28)
        self.play_btn.setFocusPolicy(Qt.NoFocus)
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setToolTip("播放 / 暂停")
        self.play_btn.setAccessibleName("播放或暂停")
        self.play_btn.setStyleSheet(btn_qss)
        self.play_btn.clicked.connect(self._on_toggle_play)
        bot_lay.addWidget(self.play_btn)

        self.next_btn = QPushButton("", self._bot_hud)
        self.next_btn.setIcon(studio_theme.icon("skip_forward", size=15, color_override="#F4F4F6"))
        self.next_btn.setIconSize(ico_sz)
        self.next_btn.setFixedSize(28, 28)
        self.next_btn.setFocusPolicy(Qt.NoFocus)
        self.next_btn.setCursor(Qt.PointingHandCursor)
        self.next_btn.setToolTip("下一频道 / 下一集")
        self.next_btn.setAccessibleName("下一个")
        self.next_btn.setStyleSheet(btn_qss)
        self.next_btn.clicked.connect(self._on_next)
        bot_lay.addWidget(self.next_btn)

        self.mute_btn = QPushButton("", self._bot_hud)
        self.mute_btn.setIcon(studio_theme.icon("volume", size=15, color_override="#F4F4F6"))
        self.mute_btn.setIconSize(ico_sz)
        self.mute_btn.setFixedSize(28, 28)
        self.mute_btn.setFocusPolicy(Qt.NoFocus)
        self.mute_btn.setCursor(Qt.PointingHandCursor)
        self.mute_btn.setToolTip("静音切换")
        self.mute_btn.setAccessibleName("静音切换")
        self.mute_btn.setStyleSheet(btn_qss)
        self.mute_btn.clicked.connect(self._on_mute)
        bot_lay.addWidget(self.mute_btn)

        bot_lay.addStretch(1)
        root.addWidget(self._bot_hud)

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def owner_workspace(self) -> str:
        return self._owner_ws

    def attach(self, workspace_id: str, player, title: str = "") -> None:
        if self._active or self._player is not None or self._sink is not None:
            self.detach()
        self._owner_ws = str(workspace_id or "")
        self._player = player
        self._active = True
        self._frame_img = None
        self.title_lbl.setText(title or getattr(getattr(player, "now_lbl", None), "text", lambda: "小窗")())
        self._bind_player_signals(player)
        self._place_default_corner()
        self._sync_play_icon(self._is_player_playing())
        self._sync_mute_icon()
        if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            self.show()
            self.raise_()
        self.update()

    def _bind_player_signals(self, player) -> None:
        if player is None:
            return
        sink = player.video_sink() if hasattr(player, "video_sink") else None
        if sink is not None and sink is not self._sink and hasattr(sink, "videoFrameChanged"):
            if self._sink is not None:
                try:
                    self._sink.videoFrameChanged.disconnect(self._on_video_frame)
                except Exception:
                    pass
            try:
                sink.videoFrameChanged.connect(self._on_video_frame)
                self._sink = sink
            except Exception:
                self._sink = None
        mp = getattr(player, "_mp", None)
        if mp is not None and mp is not self._mp_connected and hasattr(mp, "playbackStateChanged"):
            if self._mp_connected is not None:
                try:
                    self._mp_connected.playbackStateChanged.disconnect(self._on_playback_state_changed)
                except Exception:
                    pass
            try:
                mp.playbackStateChanged.connect(self._on_playback_state_changed)
                self._mp_connected = mp
            except Exception:
                self._mp_connected = None
        mute_btn = getattr(player, "mute_btn", None)
        if mute_btn is not None and mute_btn is not self._mute_btn_connected and hasattr(mute_btn, "toggled"):
            if self._mute_btn_connected is not None:
                try:
                    self._mute_btn_connected.toggled.disconnect(self._sync_mute_icon)
                except Exception:
                    pass
            try:
                mute_btn.toggled.connect(self._sync_mute_icon)
                self._mute_btn_connected = mute_btn
            except Exception:
                self._mute_btn_connected = None
        gen_sig = getattr(player, "playback_generation_changed", None)
        if gen_sig is not None and player is not self._gen_player_connected:
            try:
                gen_sig.connect(self._on_player_generation_changed)
                self._gen_player_connected = player
            except Exception:
                self._gen_player_connected = None

    def _on_player_generation_changed(self, _gen: int = 0) -> None:
        if self._active and self._player is not None:
            QTimer.singleShot(0, self, self._resync_player_bindings)

    def _resync_player_bindings(self) -> None:
        if not self._active or self._player is None:
            return
        self._bind_player_signals(self._player)
        self._sync_title_from_player()
        self._sync_play_icon(self._is_player_playing())
        self._sync_mute_icon()

    def _sync_title_from_player(self) -> None:
        player = self._player
        if not self._active or player is None:
            return
        try:
            now_lbl = getattr(player, "now_lbl", None)
            txt = now_lbl.text().strip() if (now_lbl is not None and hasattr(now_lbl, "text")) else ""
            if txt and txt != "未选择影片":
                self.set_title(txt)
        except RuntimeError:
            pass

    def _on_playback_state_changed(self, _state=None) -> None:
        if self._active:
            self._sync_play_icon(self._is_player_playing())

    def _sync_mute_icon(self, muted: bool | None = None) -> None:
        if muted is None:
            player = self._player
            mute_btn = getattr(player, "mute_btn", None) if player is not None else None
            try:
                muted = bool(mute_btn.isChecked()) if mute_btn is not None else False
            except RuntimeError:
                muted = False
        try:
            btn = getattr(self, "mute_btn", None)
            if btn is not None:
                btn.setIcon(
                    studio_theme.icon("volume_mute" if muted else "volume", size=15, color_override="#F4F4F6")
                )
        except RuntimeError:
            pass

    def set_frame_cap(self, fps: int) -> None:
        """Upper bound of mirrored frames per second (default about 30)."""
        self._min_frame_gap = 0.96 / max(1, min(60, int(fps)))

    def set_title(self, title: str) -> None:
        if title:
            self.title_lbl.setText(str(title))
            self.update()

    def update_title(self, title: str) -> None:
        self.set_title(title)

    def _is_player_playing(self) -> bool:
        player = self._player
        if player is None:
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
        try:
            btn = getattr(self, "play_btn", None)
            if btn is not None:
                btn.setIcon(
                    studio_theme.icon("pause" if playing else "play", size=15, color_override="#F4F4F6")
                )
        except RuntimeError:
            pass

    def pause_if_playing(self) -> None:
        player = self._player
        if player is None:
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
                elif inner is not None and callable(getattr(inner, "pause", None)):
                    inner.pause()
        except RuntimeError:
            pass
        self._sync_play_icon(False)

    def detach(self) -> None:
        release_media_focus("pip")
        if self._sink is not None:
            try:
                self._sink.videoFrameChanged.disconnect(self._on_video_frame)
            except Exception:
                pass
        if self._mp_connected is not None:
            try:
                self._mp_connected.playbackStateChanged.disconnect(self._on_playback_state_changed)
            except Exception:
                pass
        if self._mute_btn_connected is not None:
            try:
                self._mute_btn_connected.toggled.disconnect(self._sync_mute_icon)
            except Exception:
                pass
        if self._gen_player_connected is not None:
            try:
                self._gen_player_connected.playback_generation_changed.disconnect(self._on_player_generation_changed)
            except Exception:
                pass
        self._sink = None
        self._mp_connected = None
        self._mute_btn_connected = None
        self._gen_player_connected = None
        self._player = None
        self._owner_ws = ""
        self._active = False
        self._frame_img = None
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

    def _on_video_frame(self, frame) -> None:
        if not self._active or frame is None:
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
                    self.update()
        except Exception:
            pass

    def _on_pin_toggled(self, checked: bool) -> None:
        self._pinned = bool(checked)
        was_visible = self.isVisible()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, self._pinned)
        if was_visible and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            self.show()
            self.raise_()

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
        if player is None or not hasattr(player, "toggle_play"):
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
        if self._player is None:
            return
        if self._owner_ws == "live" and hasattr(self._player, "previous_channel_requested"):
            self._player.previous_channel_requested.emit()
        elif hasattr(self._player, "prev_episode_requested"):
            self._player.prev_episode_requested.emit()
        self._sync_title_from_player()
        QTimer.singleShot(0, self, self._sync_title_from_player)

    def _on_next(self) -> None:
        if self._player is None:
            return
        if self._owner_ws == "live" and hasattr(self._player, "next_channel_requested"):
            self._player.next_channel_requested.emit()
        elif hasattr(self._player, "next_episode_requested"):
            self._player.next_episode_requested.emit()
        self._sync_title_from_player()
        QTimer.singleShot(0, self, self._sync_title_from_player)

    def _on_mute(self) -> None:
        if self._player is not None and hasattr(self._player, "mute_btn"):
            self._player.mute_btn.toggle()
            self._sync_mute_icon(bool(self._player.mute_btn.isChecked()))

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

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.fillRect(self.rect(), QColor("#050507"))
        if self._frame_img is not None and not self._frame_img.isNull():
            target = self._frame_img.size().scaled(self.size(), Qt.KeepAspectRatio)
            x = (self.width() - target.width()) // 2
            y = (self.height() - target.height()) // 2
            p.drawImage(QRect(x, y, target.width(), target.height()), self._frame_img)
        else:
            p.setPen(QColor("#a1a1aa"))
            p.drawText(self.rect(), Qt.AlignCenter, self.title_lbl.text() or "小窗播放中")
        rim_col = QColor(255, 255, 255, 36)  # 1px rgba(255, 255, 255, 0.14)
        p.setPen(QPen(rim_col, 1.0))
        p.drawRect(0, 0, self.width() - 1, self.height() - 1)
        p.end()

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
            new_w = max(300, min(760, self._resize_start_size.width() + delta.x()))
            new_h = max(170, int(round(new_w * 9 / 16)))
            self.resize(new_w, new_h)
            event.accept()
            return
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_offset = None
        self._resizing = False
        self._resize_origin = None
        self._resize_start_size = None
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        ws = self._owner_ws
        if self._active or self._player is not None or self._sink is not None:
            self.detach()
            if ws:
                self.closed_by_user.emit(ws)
        super().closeEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        if event.type() == QEvent.WindowStateChange and self.isMinimized():
            self.showNormal()
        super().changeEvent(event)

"""Isolated CinemaPlayerWidget host for portal playback with evidence tracking and zero disk leakage."""
from __future__ import annotations

from dataclasses import dataclass
import inspect
import logging
from pathlib import Path
from typing import Callable
import weakref

from PySide6.QtCore import QEvent, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter, QPalette, QTransform
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from ...core.db_diag import log_step
from ...core.javdb_models import (
    JavdbPageState,
    JavdbStreamCandidate,
    access_state_ui_spec,
    state_label,
)
from ...core.javdb_session import redact_sensitive_text
from ...core.javdb_streams import classify_playback_error
from .cinema_player import CinemaPlayerWidget
from .theme import studio_theme
from .widgets import StatusBadge

_log = logging.getLogger("cozone.javdb_player_host")

_IDLE_COMPACT_TEXT = "尚未播放"
_IDLE_THEATER_TITLE = "尚未播放"
_COLLAPSED_MAX_HEIGHT = 44
_EXPANDED_MAX_HEIGHT = 16777215
_UI_PREF_GROUP = "db_player_ui"
_UI_PREF_VOLUME = f"{_UI_PREF_GROUP}/volume"
_UI_PREF_MUTED = f"{_UI_PREF_GROUP}/muted"
_UI_PREF_ASPECT = f"{_UI_PREF_GROUP}/aspect_mode"
_UI_PREF_RATE = f"{_UI_PREF_GROUP}/playback_rate"

PORTAL_ASPECT_MODES: tuple[tuple[str, str], ...] = (
    ("fit", "适应"),
    ("fill", "铺满裁切"),
    ("16:9", "16:9"),
    ("4:3", "4:3"),
    ("21:9", "21:9"),
)
_FIXED_ASPECT_RATIOS: dict[str, float] = {
    "16:9": 16.0 / 9.0,
    "4:3": 4.0 / 3.0,
    "21:9": 21.0 / 9.0,
}


def compute_portal_viewport_rect(
    container_w: int,
    container_h: int,
    mode: str,
    source_aspect: float = 16.0 / 9.0,
) -> QRect:
    """Compute exact child QVideoWidget geometry inside a zero-reparent viewport for all 5 modes."""
    try:
        from .video_viewport import compute_viewport_child_rect

        return compute_viewport_child_rect(container_w, container_h, mode, source_aspect=source_aspect)
    except ImportError:
        pass
    w = max(1, int(container_w))
    h = max(1, int(container_h))
    norm = str(mode or "fit").strip()
    if norm in _FIXED_ASPECT_RATIOS:
        target = _FIXED_ASPECT_RATIOS[norm]
        container_ar = w / float(h)
        if container_ar > target:
            box_h = h
            box_w = max(1, min(w, int(round(h * target))))
        else:
            box_w = w
            box_h = max(1, min(h, int(round(w / target))))
        return QRect((w - box_w) // 2, (h - box_h) // 2, box_w, box_h)
    return QRect(0, 0, w, h)


def apply_frame_transform_to_image(
    image: QImage,
    *,
    rotate_deg: int = 0,
    mirror_h: bool = False,
    mirror_v: bool = False,
) -> QImage:
    """Apply FrameTransform clockwise rotation and horizontal/vertical mirror onto a native QImage."""
    if image is None or image.isNull():
        return image
    try:
        from .video_viewport import apply_frame_transform_to_image as _vp_apply

        return _vp_apply(image, rotate_deg=rotate_deg, mirror_h=mirror_h, mirror_v=mirror_v)
    except ImportError:
        pass
    deg = int(rotate_deg or 0) % 360
    if deg == 0 and not mirror_h and not mirror_v:
        return image.copy()
    xf = QTransform()
    if deg:
        xf = xf * QTransform().rotate(float(deg))
    if mirror_h or mirror_v:
        xf = xf * QTransform().scale(-1.0 if mirror_h else 1.0, -1.0 if mirror_v else 1.0)
    return image.transformed(xf, Qt.SmoothTransformation)


class _PortalVideoViewport(QWidget):
    """Permanent black viewport container hosting QVideoWidget with zero reparenting across 5 aspect modes."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("portalVideoViewport")
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, Qt.black)
        self.setPalette(pal)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_Hover, True)
        self._child: QWidget | None = None
        self._aspect_mode: str = "fit"
        self._source_aspect: float = 16.0 / 9.0

    @property
    def aspect_mode(self) -> str:
        return self._aspect_mode

    def video_widget(self) -> QWidget | None:
        return self._child

    def set_video_widget(self, widget: QWidget | None) -> None:
        """Bind an already-parented child QVideoWidget without ever reparenting it."""
        self._child = widget
        if widget is not None:
            widget.setMinimumSize(0, 0)
            self._layout_child()

    def set_aspect_mode(self, mode: str) -> str:
        valid = {m for m, _lbl in PORTAL_ASPECT_MODES}
        norm = str(mode or "fit").strip()
        if norm not in valid:
            norm = "fit"
        self._aspect_mode = norm
        self._layout_child()
        return norm

    def set_source_aspect(self, aspect: float) -> None:
        try:
            val = float(aspect)
        except (TypeError, ValueError):
            return
        if 0.2 <= val <= 5.0:
            self._source_aspect = val
            self._layout_child()

    def _layout_child(self) -> None:
        child = self._child
        if child is None:
            return
        w = max(1, self.width())
        h = max(1, self.height())
        rect = compute_portal_viewport_rect(w, h, self._aspect_mode, source_aspect=self._source_aspect)
        try:
            child.setMinimumSize(0, 0)
            child.setGeometry(rect)
            if hasattr(child, "setAspectRatioMode"):
                if self._aspect_mode == "fill":
                    child.setAspectRatioMode(Qt.KeepAspectRatioByExpanding)
                elif self._aspect_mode in _FIXED_ASPECT_RATIOS:
                    child.setAspectRatioMode(Qt.IgnoreAspectRatio)
                else:
                    child.setAspectRatioMode(Qt.KeepAspectRatio)
        except RuntimeError as exc:
            log_step("player", "viewport_layout", False, type(exc).__name__)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._layout_child()


def _ui_state_path() -> Path:
    from ...core.settings import app_dir
    from ..viewer_media import UI_STATE_FILE

    return app_dir() / UI_STATE_FILE


class _ElidedLabel(QLabel):
    """Single-line plain-text label painting right-elided text while preserving full .text()."""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        color_role: str = "muted",
    ) -> None:
        super().__init__(text, parent)
        self._color_role = color_role
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(40)

    def set_color_role(self, role: str) -> None:
        if role != self._color_role:
            self._color_role = role
            self.update()

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self.update()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        fm = self.fontMetrics()
        return QSize(40, max(18, fm.height() + 4))

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        painter.setFont(self.font())
        painter.setPen(QColor(studio_theme.token(self._color_role)))
        rect = self.contentsRect()
        if rect.width() > 0:
            elided = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width())
            painter.drawText(rect, int(self.alignment() | Qt.TextSingleLine), elided)
        painter.end()


@dataclass(frozen=True)
class PlaybackEvidenceSnapshot:
    """Structured playback verification evidence captured from the embedded QtMultimedia player."""

    started: bool = False
    first_frame_observed: bool = False
    max_position_ms: int = 0
    duration_ms: int = 0
    clock_advances: int = 0
    is_preview: bool = False
    media_backend: str = "ffmpeg"
    last_error: str = ""


class _IsolatedSettingsAdapter:
    """Read-only settings facade isolating JavDB playback proxy resolution from global Settings."""

    def __init__(self, proxy_getter: Callable[[], str | None] | None) -> None:
        self._proxy_getter = proxy_getter
        self.out_dir: str = ""

    def proxy_for(self, _platform: str = "sites") -> str | None:
        if not callable(self._proxy_getter):
            return None
        return self._proxy_getter()

    def effective_proxy(self) -> str | None:
        return self.proxy_for("sites")


class _IsolatedHostAdapter:
    """Minimal host adapter exposing only isolated `.s` settings to CinemaPlayerWidget."""

    def __init__(self, proxy_getter: Callable[[], str | None] | None) -> None:
        self.s = _IsolatedSettingsAdapter(proxy_getter)


class _IsolatedCinemaPlayer(CinemaPlayerWidget):
    """Isolated CinemaPlayerWidget persisting only benign numeric/enum UI prefs in ui_state.ini."""

    _ASPECTS: tuple[tuple[str, str], ...] = PORTAL_ASPECT_MODES

    def __init__(
        self,
        host_obj: _IsolatedHostAdapter,
        parent: QWidget | None = None,
        *,
        on_media_player_ready: Callable[[object], None] | None = None,
        standalone: bool = False,
    ) -> None:
        self._on_media_player_ready = on_media_player_ready
        self._standalone = bool(standalone)
        self._loading_ui_prefs = True
        self._last_saved_ui_prefs: tuple[int, bool, str, float] | None = None
        self._has_queue_next: bool = False
        self._privacy_screenshot_handler: Callable[[], bool] | None = None
        self._audio_offset_ms: int = 0
        self._portal_viewport: QWidget | None = None
        super().__init__(host_obj, parent, live_mode=False)
        self._prefs_dir = None
        self._auto_next = False
        self._setup_portal_viewport()
        self._audio_offset_timer = QTimer(self)
        self._audio_offset_timer.setSingleShot(True)
        self._audio_offset_timer.setInterval(350)
        self._audio_offset_timer.timeout.connect(self._apply_audio_offset_debounced)
        self._ui_prefs_sync_timer = QTimer(self)
        self._ui_prefs_sync_timer.setSingleShot(True)
        self._ui_prefs_sync_timer.setInterval(400)
        self._ui_prefs_sync_timer.timeout.connect(self._save_ui_prefs)
        try:
            self._load_ui_prefs()
        finally:
            self._loading_ui_prefs = False
        self._last_saved_ui_prefs = self._current_ui_prefs()

    def _setup_portal_viewport(self) -> None:
        """Install permanent black viewport container eagerly when not yet attached."""
        if getattr(self, "_video_viewport", None) is not None:
            self._portal_viewport = self._video_viewport
            return
        viewport_cls = _PortalVideoViewport
        try:
            from .video_viewport import VideoViewportContainer

            if callable(getattr(VideoViewportContainer, "set_video_widget", None)):
                viewport_cls = VideoViewportContainer
        except ImportError:
            pass
        vp = viewport_cls(self._stage_stack)
        vp.setMinimumHeight(200 if self._standalone else 340)
        vp.setMouseTracking(True)
        vp.setAttribute(Qt.WA_Hover, True)
        vp.installEventFilter(self)
        self._stage_stack.addWidget(vp)
        self._portal_viewport = vp
        self._video_viewport = vp
        orig_set_cur = self._stage_stack.setCurrentWidget

        def _redirect_current(widget: QWidget) -> None:
            if (
                widget is self._video_widget
                and self._portal_viewport is not None
                and self._stage_stack.indexOf(widget) < 0
            ):
                orig_set_cur(self._portal_viewport)
                return
            orig_set_cur(widget)

        self._stage_stack.setCurrentWidget = _redirect_current  # type: ignore[method-assign]

    def set_queue_next_available(self, available: bool) -> None:
        """Keep next_ep_btn visibility synchronized with queue state in windowed and fullscreen modes."""
        self._has_queue_next = bool(available)
        self.next_ep_btn.setVisible(self._has_queue_next and not self._live_mode and not self._hides("episodes"))

    def _apply_hidden_actions(self) -> None:
        super()._apply_hidden_actions()
        self.widescreen_btn.hide()
        self.next_ep_btn.setVisible(self._has_queue_next and not self._live_mode and not self._hides("episodes"))

    def aspect_mode(self) -> str:
        return self._ASPECTS[self._aspect_idx][0]

    def aspect_label(self) -> str:
        return self._ASPECTS[self._aspect_idx][1]

    def set_aspect_mode(self, mode: str, *, announce: bool = True) -> str:
        want = str(mode or "fit").strip()
        target_idx = 0
        for idx, (m, _lbl) in enumerate(self._ASPECTS):
            if m == want:
                target_idx = idx
                break
        if announce:
            self._set_aspect_idx(target_idx)
        else:
            self._aspect_idx = target_idx
            self._apply_aspect_mode()
            self._emit_prefs()
        return self.aspect_mode()

    def cycle_aspect_mode(self) -> str:
        self._cycle_aspect()
        return self.aspect_mode()

    def _apply_aspect_mode(self) -> None:
        if len(CinemaPlayerWidget._ASPECTS) >= 5 and self._portal_viewport is None:
            super()._apply_aspect_mode()
            return
        mode, _label = self._ASPECTS[self._aspect_idx]
        if self._portal_viewport is not None and hasattr(self._portal_viewport, "set_aspect_mode"):
            self._portal_viewport.set_aspect_mode(mode)
            return
        if self._video_widget is None:
            return
        try:
            if mode == "fill":
                self._video_widget.setAspectRatioMode(Qt.KeepAspectRatioByExpanding)
            elif mode in _FIXED_ASPECT_RATIOS:
                self._video_widget.setAspectRatioMode(Qt.IgnoreAspectRatio)
            else:
                self._video_widget.setAspectRatioMode(Qt.KeepAspectRatio)
        except (AttributeError, RuntimeError) as exc:
            log_step("player", "aspect_apply", False, type(exc).__name__)

    def reset_subtitle_offset(self) -> int:
        if hasattr(CinemaPlayerWidget, "reset_subtitle_offset"):
            return int(super().reset_subtitle_offset())
        self._sub_offset_ms = 0
        if self._sub_track is not None:
            self._sub_track.offset_ms = 0
            self._update_subtitle_overlay(self.current_position_ms())
        self.show_osd("字幕偏移：+0.0s")
        return 0

    def audio_offset_ms(self) -> int:
        if hasattr(CinemaPlayerWidget, "audio_offset_ms"):
            raw = getattr(super(), "audio_offset_ms", self._audio_offset_ms)
            return int(raw() if callable(raw) else raw)
        return int(self._audio_offset_ms)

    def adjust_audio_offset(self, delta_ms: int) -> int:
        if hasattr(CinemaPlayerWidget, "adjust_audio_offset"):
            return int(super().adjust_audio_offset(delta_ms))
        self._audio_offset_ms = max(-10_000, min(10_000, int(self._audio_offset_ms) + int(delta_ms)))
        self.show_osd(f"音频偏移：{self._audio_offset_ms / 1000.0:+.1f}s")
        if not self._shut:
            self._audio_offset_timer.start(350)
        return self._audio_offset_ms

    def reset_audio_offset(self) -> int:
        if hasattr(CinemaPlayerWidget, "reset_audio_offset"):
            return int(super().reset_audio_offset())
        was_nonzero = int(self._audio_offset_ms) != 0
        self._audio_offset_ms = 0
        self.show_osd("音频偏移：+0.0s")
        if was_nonzero and not self._shut:
            self._audio_offset_timer.start(350)
        return 0

    def _apply_audio_offset_debounced(self) -> None:
        if self._shut or self._mp is None:
            return
        raw_url = str(getattr(self, "_cur_raw_url", "") or "").strip()
        if not raw_url:
            return
        reg_remux = getattr(self._proxy, "register_remux_stream", None)
        if not callable(reg_remux):
            return
        try:
            params = inspect.signature(reg_remux).parameters
        except (TypeError, ValueError):
            return
        if "audio_offset_ms" not in params:
            return
        pos_ms = self.current_position_ms()
        try:
            proxy_url = reg_remux(
                raw_url,
                headers=self._cur_headers,
                audio_offset_ms=int(self._audio_offset_ms),
                start_sec=max(0.0, pos_ms / 1000.0),
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            log_step("player", "audio_offset_remux", False, type(exc).__name__)
            return
        if proxy_url and hasattr(self._mp, "setSource"):
            from PySide6.QtCore import QUrl

            try:
                self._cur_proxy_url = str(proxy_url)
                self._mp.setSource(QUrl(self._cur_proxy_url))
                self._mp.play()
            except (AttributeError, RuntimeError) as exc:
                log_step("player", "audio_offset_play", False, type(exc).__name__)

    def grab_native_frame_image(self, *, rotate_deg: int = 0, mirror_h: bool = False) -> QImage | None:
        """Capture clean native video frame via videoSink().videoFrame().toImage() with FrameTransform."""
        img: QImage | None = None
        mp = getattr(self, "_mp", None)
        if mp is not None and hasattr(mp, "videoSink"):
            try:
                sink = mp.videoSink()
                if sink is not None and hasattr(sink, "videoFrame"):
                    vf = sink.videoFrame()
                    if vf is not None and (not hasattr(vf, "isValid") or vf.isValid()):
                        cand = vf.toImage()
                        if isinstance(cand, QImage) and not cand.isNull():
                            img = cand
            except (AttributeError, RuntimeError, TypeError) as exc:
                log_step("player", "native_frame_sink", False, type(exc).__name__)
        if img is None and self._video_widget is not None and hasattr(self._video_widget, "videoSink"):
            try:
                vw_sink = self._video_widget.videoSink()
                if vw_sink is not None and hasattr(vw_sink, "videoFrame"):
                    vf = vw_sink.videoFrame()
                    if vf is not None and (not hasattr(vf, "isValid") or vf.isValid()):
                        cand = vf.toImage()
                        if isinstance(cand, QImage) and not cand.isNull():
                            img = cand
            except (AttributeError, RuntimeError, TypeError) as exc:
                log_step("player", "native_frame_vw_sink", False, type(exc).__name__)
        if img is None and self._video_widget is not None:
            try:
                pix = self._video_widget.grab()
                if not pix.isNull():
                    cand = pix.toImage()
                    if not cand.isNull():
                        img = cand
            except (AttributeError, RuntimeError) as exc:
                log_step("player", "native_frame_grab", False, type(exc).__name__)
        if img is None or img.isNull():
            return None
        return apply_frame_transform_to_image(img, rotate_deg=rotate_deg, mirror_h=mirror_h)

    def capture_screenshot(self) -> str:
        """Privacy screenshot: native frame + FrameTransform to clipboard ONLY, zero dialog & zero disk file."""
        if self._shut:
            return ""
        if callable(self._privacy_screenshot_handler):
            self._privacy_screenshot_handler()
            return ""
        rot = int(getattr(self._frame_transform, "rotation", 0) or 0)
        mir = bool(getattr(self._frame_transform, "mirrored", False))
        img = self.grab_native_frame_image(rotate_deg=rot, mirror_h=mir)
        if img is None or img.isNull():
            self.show_osd("截图失败：画面尚未就绪")
            return ""
        cb = QGuiApplication.clipboard()
        if cb is None:
            self.show_osd("剪贴板不可用")
            return ""
        cb.setImage(img)
        self.show_osd("已复制截图到剪贴板", duration_ms=1600)
        return ""

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if self._portal_viewport is not None and obj is self._portal_viewport:
            etype = ev.type()
            if etype in (
                QEvent.MouseMove,
                QEvent.Wheel,
                QEvent.MouseButtonPress,
                QEvent.MouseButtonRelease,
                QEvent.MouseButtonDblClick,
            ):
                return super().eventFilter(self._stage_stack, ev)
        return super().eventFilter(obj, ev)

    def _load_toggle_prefs(self) -> None:
        return None

    def _save_toggle_prefs(self) -> None:
        return None

    def set_prefs_dir(self, base_dir: object = None) -> None:
        self._prefs_dir = None

    def _current_ui_prefs(self) -> tuple[int, bool, str, float]:
        vol = max(0, min(100, int(self.vol_slider.value())))
        muted = bool(self.mute_btn.isChecked())
        aspect = self._ASPECTS[self._aspect_idx][0]
        rate = float(self._RATES[self._rate_idx])
        return (vol, muted, aspect, rate)

    def _load_ui_prefs(self) -> None:
        try:
            ini_path = _ui_state_path()
            if not ini_path.is_file():
                return
            st = QSettings(str(ini_path), QSettings.IniFormat)
            raw_vol = st.value(_UI_PREF_VOLUME)
            if raw_vol is not None:
                try:
                    vol = max(0, min(100, int(float(str(raw_vol)))))
                    self.vol_slider.blockSignals(True)
                    self.vol_slider.setValue(vol)
                    self.vol_slider.blockSignals(False)
                except (TypeError, ValueError):
                    pass
            raw_muted = st.value(_UI_PREF_MUTED)
            if raw_muted is not None:
                muted = (
                    raw_muted
                    if isinstance(raw_muted, bool)
                    else str(raw_muted).strip().lower() in ("1", "true", "yes")
                )
                self.mute_btn.blockSignals(True)
                self.mute_btn.setChecked(bool(muted))
                self.mute_btn.blockSignals(False)
            raw_aspect = st.value(_UI_PREF_ASPECT)
            if raw_aspect is not None:
                want_aspect = str(raw_aspect).strip()
                for idx, (mode, _lbl) in enumerate(self._ASPECTS):
                    if mode == want_aspect:
                        self._aspect_idx = idx
                        break
            raw_rate = st.value(_UI_PREF_RATE)
            if raw_rate is not None:
                try:
                    want_rate = float(str(raw_rate))
                    best_idx = min(
                        range(len(self._RATES)),
                        key=lambda i: abs(self._RATES[i] - want_rate),
                    )
                    self._rate_idx = best_idx
                    self.rate_btn.setText(f"{self._RATES[best_idx]:g}x")
                except (TypeError, ValueError):
                    pass
            self._refresh_icons()
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            log_step("player", "ui_prefs_load", False, type(exc).__name__)

    def _save_ui_prefs(self) -> None:
        if self._loading_ui_prefs:
            return
        cur = self._current_ui_prefs()
        if cur == self._last_saved_ui_prefs:
            return
        vol, muted, aspect, rate = cur
        allowed_aspects = {mode for mode, _lbl in self._ASPECTS}
        if aspect not in allowed_aspects:
            aspect = "fit"
        rate = min(self._RATES, key=lambda r: abs(r - rate))
        try:
            ini_path = _ui_state_path()
            ini_path.parent.mkdir(parents=True, exist_ok=True)
            st = QSettings(str(ini_path), QSettings.IniFormat)
            st.setValue(_UI_PREF_VOLUME, int(vol))
            st.setValue(_UI_PREF_MUTED, "1" if muted else "0")
            st.setValue(_UI_PREF_ASPECT, str(aspect))
            st.setValue(_UI_PREF_RATE, f"{float(rate):g}")
            st.sync()
            self._last_saved_ui_prefs = (int(vol), bool(muted), str(aspect), float(rate))
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            log_step("player", "ui_prefs_save", False, type(exc).__name__)

    def _emit_prefs(self) -> None:
        super()._emit_prefs()
        if not self._loading_ui_prefs:
            self._ui_prefs_sync_timer.start(400)

    def flush_ui_prefs(self, *, only_if_pending: bool = False) -> None:
        pending = self._vol_save_timer.isActive() or self._ui_prefs_sync_timer.isActive()
        if self._vol_save_timer.isActive():
            self._vol_save_timer.stop()
        if self._ui_prefs_sync_timer.isActive():
            self._ui_prefs_sync_timer.stop()
        if only_if_pending and not pending:
            return
        self._save_ui_prefs()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.flush_ui_prefs(only_if_pending=True)
        super().closeEvent(event)

    def stop_playback(self) -> None:
        if hasattr(self, "_audio_offset_timer"):
            self._audio_offset_timer.stop()
        self._audio_offset_ms = 0
        super().stop_playback()

    def shutdown(self) -> None:
        if hasattr(self, "_audio_offset_timer"):
            self._audio_offset_timer.stop()
        self._audio_offset_ms = 0
        self.flush_ui_prefs()
        super().shutdown()

    def _ensure_player(self):
        if self._mp is None and self._portal_viewport is not None:
            from ..audio_routing import follow_default_audio_output
            from ..music_player import multimedia

            mm = multimedia()
            if mm is None:
                return None
            QMediaPlayer, QAudioOutput = mm
            try:
                mp = QMediaPlayer(self)
                ao = QAudioOutput(self)
                ao.setVolume(self.vol_slider.value() / 100.0)
                mp.setAudioOutput(ao)
                follow_default_audio_output(ao, player=mp)
                mp.positionChanged.connect(self._on_pos)
                mp.durationChanged.connect(self._on_dur)
                mp.playbackStateChanged.connect(self._on_state)
                mp.mediaStatusChanged.connect(self._on_media_status)
                mp.errorOccurred.connect(self._on_error)
                if hasattr(mp, "seekableChanged"):
                    mp.seekableChanged.connect(self._on_seekable_changed)
                if hasattr(mp, "bufferProgressChanged"):
                    mp.bufferProgressChanged.connect(self._on_buffer_progress)
                if hasattr(mp, "metaDataChanged"):
                    mp.metaDataChanged.connect(self._refresh_media_info)
                if hasattr(mp, "tracksChanged"):
                    mp.tracksChanged.connect(self._on_tracks_changed)
                self._mp = mp
                self._audio_out = ao
                try:
                    from PySide6.QtMultimediaWidgets import QVideoWidget

                    vw = QVideoWidget(self._portal_viewport)
                    vw.setMinimumSize(0, 0)
                    vw.setMouseTracking(True)
                    vw.setFocusPolicy(Qt.ClickFocus)
                    vw.setAspectRatioMode(Qt.KeepAspectRatio)
                    vw.installEventFilter(self)
                    self._video_widget = vw
                    self._portal_viewport.set_video_widget(vw)
                    mp.setVideoOutput(vw)
                    self._apply_aspect_mode()
                    if hasattr(self, "_scrub_bubble"):
                        self._scrub_bubble.raise_()
                except (ImportError, OSError, RuntimeError) as exc:
                    log_step("player", "video_widget_init", False, type(exc).__name__)
                    self._video_widget = None
            except (ImportError, OSError, RuntimeError) as exc:
                _log.warning("Failed to initialize isolated QMediaPlayer: %s", exc)
                self._mp = None
                self._audio_out = None
                return None
        else:
            mp = super()._ensure_player()
        mp = self._mp
        if self._audio_out is not None:
            try:
                self._audio_out.setVolume(max(0.0, min(1.0, self.vol_slider.value() / 100.0)))
                self._audio_out.setMuted(bool(self.mute_btn.isChecked()))
            except (AttributeError, RuntimeError, TypeError) as exc:
                log_step("player", "audio_init", False, type(exc).__name__)
        if mp is not None and hasattr(mp, "setPlaybackRate"):
            try:
                mp.setPlaybackRate(self._RATES[self._rate_idx])
            except (AttributeError, RuntimeError, TypeError) as exc:
                log_step("player", "rate_init", False, type(exc).__name__)
        self._apply_aspect_mode()
        if mp is not None and callable(self._on_media_player_ready):
            self._on_media_player_ready(mp)
        return mp

    def set_fullscreen_state(self, active: bool) -> None:
        super().set_fullscreen_state(active)
        self.widescreen_btn.hide()
        self.next_ep_btn.setVisible(self._has_queue_next and not self._live_mode and not self._hides("episodes"))
        if not self._is_fullscreen:
            self.fs_drawer_btn.hide()
            if not getattr(self, "_show_tech_hud", False):
                self._top_bar.hide()
            margin = 0 if self._standalone else 6
            self._root_lay.setContentsMargins(margin, margin, margin, margin)
        self._apply_aspect_mode()


class JavdbPlayerHost(QFrame):
    """Embedded JavDB video player host wrapping CinemaPlayerWidget with strict privacy isolation."""

    playback_verified = Signal(object)
    playback_error_classified = Signal(str, str)
    fullscreen_toggled = Signal(bool)
    stage_expanded_changed = Signal(bool)

    def __init__(
        self,
        proxy_getter: Callable[[], str | None],
        parent: QWidget | None = None,
        *,
        standalone: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("javdbPlayerHost")
        # v0.90: lives in its own window - always the theater, no compact strip to collapse into
        self._standalone = bool(standalone)
        self._host_adapter = _IsolatedHostAdapter(proxy_getter)

        self._started: bool = False
        self._first_frame_observed: bool = False
        self._max_position_ms: int = 0
        self._last_position_ms: int = -1
        self._duration_ms: int = 0
        self._clock_advances: int = 0
        self._is_preview: bool = False
        self._media_backend: str = "ffmpeg"
        self._last_error: str = ""
        self._verified_emitted: bool = False
        self._hooked_mp: object | None = None
        self._hooked_sink: object | None = None
        self._hooked_transform: object | None = None

        self._expanded: bool = False
        self._in_fullscreen: bool = False
        self._shut: bool = False
        self._current_title: str = ""
        self._badge_text: str = "待机"
        self._badge_role: str = "muted"
        self._theme_unbind: Callable[[], None] | None = None
        self._applied_frame_style_sig: tuple[object, ...] | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # --- Compact Idle / Collapsed Bar (fixed 40px) ---
        self._compact_bar = QFrame(self)
        self._compact_bar.setObjectName("studioSurfaceCard")
        self._compact_bar.setFixedHeight(40)
        compact_lay = QHBoxLayout(self._compact_bar)
        compact_lay.setContentsMargins(12, 0, 8, 0)
        compact_lay.setSpacing(8)

        self._compact_icon_lbl = QLabel(self._compact_bar)
        self._compact_icon_lbl.setFixedSize(16, 16)
        self._compact_icon_lbl.setAlignment(Qt.AlignCenter)
        compact_lay.addWidget(self._compact_icon_lbl)

        self._compact_status_lbl = _ElidedLabel(
            _IDLE_COMPACT_TEXT,
            self._compact_bar,
            color_role="muted",
        )
        self._compact_status_lbl.setObjectName("javdbCompactStatus")
        compact_lay.addWidget(self._compact_status_lbl, 1)

        self._compact_badge = StatusBadge("", role="muted", parent=self._compact_bar)
        self._compact_badge.setObjectName("javdbCompactBadge")
        self._compact_badge.hide()
        compact_lay.addWidget(self._compact_badge)

        self._expand_btn = QPushButton("展开舞台", self._compact_bar)
        self._expand_btn.setObjectName("javdbExpandStage")
        self._expand_btn.setProperty("tier", "ghost")
        self._expand_btn.setAutoDefault(False)
        self._expand_btn.setFixedHeight(28)
        self._expand_btn.setIconSize(QSize(14, 14))
        self._expand_btn.setCursor(Qt.PointingHandCursor)
        self._expand_btn.setToolTip("展开播放器")
        self._expand_btn.clicked.connect(self.expand_stage)
        compact_lay.addWidget(self._expand_btn)

        layout.addWidget(self._compact_bar)

        # --- Expanded Theater Stage Container ---
        self._theater_container = QFrame(self)
        self._theater_container.setObjectName("javdbTheaterContainer")
        theater_lay = QVBoxLayout(self._theater_container)
        theater_lay.setContentsMargins(0, 0, 0, 0)
        theater_lay.setSpacing(6)

        # Refined 34px theater header bar
        self._theater_header = QFrame(self._theater_container)
        self._theater_header.setObjectName("javdbTheaterHeader")
        self._theater_header.setFixedHeight(34)
        header_lay = QHBoxLayout(self._theater_header)
        header_lay.setContentsMargins(10, 0, 6, 0)
        header_lay.setSpacing(8)

        self._theater_icon_lbl = QLabel(self._theater_header)
        self._theater_icon_lbl.setFixedSize(16, 16)
        self._theater_icon_lbl.setAlignment(Qt.AlignCenter)
        header_lay.addWidget(self._theater_icon_lbl)

        self.now_playing_lbl = _ElidedLabel(
            _IDLE_THEATER_TITLE,
            self._theater_header,
            color_role="text",
        )
        self.now_playing_lbl.setObjectName("javdbNowPlaying")
        title_font = self.now_playing_lbl.font()
        title_font.setWeight(QFont.Weight.DemiBold)
        self.now_playing_lbl.setFont(title_font)
        header_lay.addWidget(self.now_playing_lbl, 1)

        self.status_badge = StatusBadge(
            self._badge_text,
            role=self._badge_role,
            parent=self._theater_header,
        )
        self.status_badge.setObjectName("javdbPlaybackBadge")
        header_lay.addWidget(self.status_badge)

        self._collapse_btn = QPushButton("收起舞台", self._theater_header)
        self._collapse_btn.setObjectName("javdbCollapseStage")
        self._collapse_btn.setProperty("tier", "ghost")
        self._collapse_btn.setProperty("pill", True)
        self._collapse_btn.setAutoDefault(False)
        self._collapse_btn.setFixedHeight(26)
        self._collapse_btn.setIconSize(QSize(13, 13))
        self._collapse_btn.setCursor(Qt.PointingHandCursor)
        self._collapse_btn.setToolTip("收起播放器")
        self._collapse_btn.clicked.connect(self.collapse_stage)
        header_lay.addWidget(self._collapse_btn)

        self._stop_btn = QPushButton("停止播放", self._theater_header)
        self._stop_btn.setObjectName("javdbStopPlayback")
        self._stop_btn.setProperty("tier", "danger")
        self._stop_btn.setProperty("pill", True)
        self._stop_btn.setAutoDefault(False)
        self._stop_btn.setFixedHeight(26)
        self._stop_btn.setIconSize(QSize(13, 13))
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.setToolTip("停止播放并关闭代理连接")
        self._stop_btn.clicked.connect(self._on_stop_clicked)
        header_lay.addWidget(self._stop_btn)

        theater_lay.addWidget(self._theater_header)

        self._notice_lbl = QLabel("", self._theater_container)
        self._notice_lbl.setObjectName("javdbPlayerNotice")
        self._notice_lbl.setTextFormat(Qt.PlainText)
        self._notice_lbl.setWordWrap(True)
        self._notice_lbl.setProperty("role", "subtle")
        self._notice_lbl.hide()
        theater_lay.addWidget(self._notice_lbl)

        self._player_frame = QFrame(self._theater_container)
        self._player_frame.setObjectName("javdbPlayerFrame")
        frame_lay = QVBoxLayout(self._player_frame)
        frame_lay.setContentsMargins(0, 0, 0, 0)
        frame_lay.setSpacing(0)

        self.player: CinemaPlayerWidget = _IsolatedCinemaPlayer(
            self._host_adapter,
            self._player_frame,
            on_media_player_ready=self._attach_media_player_hooks,
            standalone=self._standalone,
        )
        self.player._prefs_dir = None
        if self._standalone:
            self.player._root_lay.setContentsMargins(0, 0, 0, 0)
        else:
            self.player._root_lay.setContentsMargins(6, 6, 6, 6)
        self.player._top_bar.hide()
        self.player.widescreen_btn.hide()
        self.player.next_ep_btn.hide()
        self.player.now_lbl.setText("从影片详情开始播放")
        self.player._placeholder.setText(
            "从影片详情开始播放"
        )
        frame_lay.addWidget(self.player, 1)
        theater_lay.addWidget(self._player_frame, 1)

        layout.addWidget(self._theater_container, 1)

        # Initial collapsed default (no signal emitted during construction)
        self._expanded = self._standalone
        self._apply_expanded_layout(self._expanded)
        if self._standalone:
            self._theater_header.hide()
            self._collapse_btn.hide()
            self.player.setFocusPolicy(Qt.StrongFocus)
            self.player._stage_stack.setMinimumHeight(200)
            self.player.now_lbl.setText("")
            self.player._placeholder.setText("从影片详情开始播放")

        self.player.playback_started.connect(self._on_player_started)
        self.player.progress_snapshot.connect(self._on_progress_snapshot)
        self.player.playback_failed.connect(self._on_playback_failed)
        self.player.fullscreen_toggled.connect(self._on_player_fullscreen_toggled)
        self.player.playback_generation_changed.connect(self._on_generation_changed)

        self._bind_theme_listener()
        self._apply_theme()

    @property
    def is_expanded(self) -> bool:
        """Whether the collapsible Theater player stage is currently expanded."""
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        """Switch between compact 40px idle strip and full Theater player stage."""
        target = bool(expanded) or self._standalone
        changed = target != self._expanded
        self._expanded = target
        self._apply_expanded_layout(target)
        if changed:
            self.stage_expanded_changed.emit(target)

    def expand_stage(self) -> None:
        """Expand the Theater player stage."""
        self.set_expanded(True)

    def collapse_stage(self) -> None:
        """Collapse the Theater player stage down to the compact 40px strip."""
        self.set_expanded(False)

    def _apply_expanded_layout(self, expanded: bool) -> None:
        if expanded:
            self.setMaximumHeight(_EXPANDED_MAX_HEIGHT)
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            self._compact_bar.hide()
            self._theater_container.show()
        else:
            if getattr(self.player, "is_fullscreen", False):
                try:
                    self.player.exit_fullscreen()
                except (AttributeError, RuntimeError) as exc:
                    log_step("player", "collapse_exit_fs", False, type(exc).__name__)
            self._theater_container.hide()
            self._compact_bar.show()
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            self.setMaximumHeight(_COLLAPSED_MAX_HEIGHT)
        self.updateGeometry()

    def _bind_theme_listener(self) -> None:
        if self._theme_unbind is not None:
            return
        host_ref = weakref.ref(self)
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
            host = host_ref()
            if host is None or host._shut:
                _unbind()
                return
            try:
                _ = host.objectName()
                host._apply_theme()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass
        self._theme_unbind = _unbind

    def _apply_player_frame_style(self) -> None:
        if self._in_fullscreen:
            fs_bg = studio_theme.token("bg")
            sig: tuple[object, ...] = ("fullscreen", fs_bg)
            if self._applied_frame_style_sig == sig and bool(self._player_frame.styleSheet()):
                return
            self._applied_frame_style_sig = sig
            self._player_frame.setStyleSheet(
                f"QFrame#javdbPlayerFrame {{ background: {fs_bg}; border: none; border-radius: 0px; }}"
                "QFrame#javdbPlayerFrame > QFrame#studioSurfaceCard { background: transparent; border: none; }"
            )
            return
        if self._standalone:
            sig = ("standalone",)
            if self._applied_frame_style_sig == sig and bool(self._player_frame.styleSheet()):
                return
            self._applied_frame_style_sig = sig
            self._player_frame.setStyleSheet(
                "QFrame#javdbPlayerFrame { background: transparent; border: none; border-radius: 8px; }"
                "QFrame#javdbPlayerFrame > QFrame#studioSurfaceCard { background: transparent; border: none; }"
            )
            return
        card = studio_theme.token("card")
        border_strong = studio_theme.token("border_strong")
        sig = ("embedded", card, border_strong)
        if self._applied_frame_style_sig == sig and bool(self._player_frame.styleSheet()):
            return
        self._applied_frame_style_sig = sig
        self._player_frame.setStyleSheet(
            f"QFrame#javdbPlayerFrame {{ background: {card}; border: 1px solid {border_strong}; "
            f"border-radius: 12px; }}"
            "QFrame#javdbPlayerFrame > QFrame#studioSurfaceCard { background: transparent; border: none; }"
        )

    def _apply_theme(self) -> None:
        if self._shut:
            return
        surface = studio_theme.token("surface")
        qss_border = studio_theme.token("qss_border")
        qss_border_strong = studio_theme.token("qss_border_strong")
        hover = studio_theme.token("hover")
        pressed = studio_theme.token("pressed")
        text = studio_theme.token("text")
        muted = studio_theme.token("muted")
        err = studio_theme.token("err")
        err_bg = studio_theme.token("err_bg")
        stop_hover_fg = studio_theme.token("accent_fg")

        self._compact_icon_lbl.setPixmap(studio_theme.icon("film", "muted", 15).pixmap(QSize(15, 15)))
        self._theater_icon_lbl.setPixmap(studio_theme.icon("film", "muted", 14).pixmap(QSize(14, 14)))
        self._expand_btn.setIcon(studio_theme.icon("chevron_down", "muted", 14))
        self._collapse_btn.setIcon(studio_theme.icon("chevron_up", "muted", 13))
        self._stop_btn.setIcon(studio_theme.icon("x", "err", 13))

        self._compact_bar.setStyleSheet(
            f"QFrame#studioSurfaceCard {{ background: {surface}; border: 1px solid {qss_border}; "
            f"border-radius: 10px; }}"
            f"QPushButton#javdbExpandStage {{ background: transparent; color: {muted}; "
            f"border: 1px solid transparent; border-radius: 8px; padding: 0px 10px; font-weight: 500; }}"
            f"QPushButton#javdbExpandStage:hover {{ background: {hover}; color: {text}; "
            f"border-color: {qss_border}; }}"
            f"QPushButton#javdbExpandStage:pressed {{ background: {pressed}; color: {text}; }}"
        )
        self._theater_header.setStyleSheet(
            f"QFrame#javdbTheaterHeader {{ background: {surface}; border: 1px solid {qss_border}; "
            f"border-radius: 10px; }}"
            f"QPushButton#javdbCollapseStage {{ background: transparent; color: {muted}; "
            f"border: 1px solid {qss_border}; border-radius: 13px; padding: 0px 10px; font-weight: 500; }}"
            f"QPushButton#javdbCollapseStage:hover {{ background: {hover}; color: {text}; "
            f"border-color: {qss_border_strong}; }}"
            f"QPushButton#javdbCollapseStage:pressed {{ background: {pressed}; color: {text}; }}"
            f"QPushButton#javdbStopPlayback {{ background: {err_bg}; color: {err}; "
            f"border: 1px solid {err}; border-radius: 13px; padding: 0px 10px; font-weight: 500; }}"
            f"QPushButton#javdbStopPlayback:hover {{ background: {err}; color: {stop_hover_fg}; "
            f"border-color: {err}; }}"
            f"QPushButton#javdbStopPlayback:pressed {{ background: {err}; color: {stop_hover_fg}; }}"
        )
        self._apply_player_frame_style()
        self._compact_status_lbl.update()
        self.now_playing_lbl.update()

    def _has_active_proxy(self) -> bool:
        try:
            return bool(str(self._host_adapter.s.effective_proxy() or "").strip())
        except Exception:
            return False

    def _set_stage_status(self, text: str, role: str = "muted") -> None:
        clean = redact_sensitive_text(str(text or "").strip()) or "待机"
        self._badge_text = clean
        self._badge_role = role
        self.status_badge.set_badge(clean, role)
        if role == "muted" and clean in ("待机", "已停止", "就绪"):
            self._compact_badge.hide()
        else:
            self._compact_badge.set_badge(clean, role)
            self._compact_badge.show()

    def _sync_title_labels(self) -> None:
        if self._current_title:
            title_txt = (
                f"{self._current_title} · 预告片"
                if self._is_preview and "预告" not in self._current_title
                else self._current_title
            )
            self.now_playing_lbl.setText(title_txt)
            self.now_playing_lbl.setToolTip(title_txt)
            self._compact_status_lbl.set_color_role("text")
            self._compact_status_lbl.setText(title_txt)
            self._compact_status_lbl.setToolTip(title_txt)
        else:
            self.now_playing_lbl.setText(_IDLE_THEATER_TITLE)
            self.now_playing_lbl.setToolTip("")
            if self._last_error:
                self._compact_status_lbl.set_color_role("err")
                self._compact_status_lbl.setText(self._last_error)
                self._compact_status_lbl.setToolTip(self._last_error)
            else:
                self._compact_status_lbl.set_color_role("muted")
                self._compact_status_lbl.setText(_IDLE_COMPACT_TEXT)
                self._compact_status_lbl.setToolTip("")

    def _on_stop_clicked(self) -> None:
        self._last_error = ""
        self.stop_playback()

    def _on_player_fullscreen_toggled(self, entering: bool) -> None:
        is_fs = bool(entering)
        self._in_fullscreen = is_fs
        if is_fs and not self._expanded:
            self.set_expanded(True)
        self._theater_header.setVisible(not is_fs and not self._standalone)
        self._apply_player_frame_style()
        self.fullscreen_toggled.emit(is_fs)

    def _reset_evidence(self, *, is_preview: bool = False) -> None:
        self._started = False
        self._first_frame_observed = False
        self._max_position_ms = 0
        self._last_position_ms = -1
        self._duration_ms = 0
        self._clock_advances = 0
        self._is_preview = bool(is_preview)
        self._last_error = ""
        self._verified_emitted = False

    def _resolve_target(
        self,
        item: CinemaItem,
        candidate: JavdbStreamCandidate | PlayEpisode | PlayRoute | str | None,
        episode: PlayEpisode | JavdbStreamCandidate | str | None,
        route: PlayRoute | None,
        is_preview: bool,
    ) -> tuple[PlayRoute | None, PlayEpisode | None, bool]:
        effective_route = route
        effective_cand: JavdbStreamCandidate | PlayEpisode | str | None

        if isinstance(candidate, PlayRoute):
            if effective_route is None:
                effective_route = candidate
            effective_cand = episode
            if effective_cand is None and effective_route.episodes:
                effective_cand = effective_route.episodes[0]
        else:
            effective_cand = episode if (candidate is None and episode is not None) else candidate

        effective_preview = bool(is_preview)
        if isinstance(effective_cand, JavdbStreamCandidate) and effective_cand.kind == "preview":
            effective_preview = True
        if effective_route is not None and effective_route.source_id == "javdb_preview":
            effective_preview = True

        play_ep: PlayEpisode | None = None
        quality = "预告" if effective_preview else ""

        if isinstance(effective_cand, JavdbStreamCandidate):
            url = str(effective_cand.url or "").strip()
            if not url:
                return None, None, effective_preview
            label = str(effective_cand.label or "").strip() or ("预告片" if effective_preview else "正片")
            quality = str(effective_cand.quality or "").strip() or quality
            play_ep = PlayEpisode(name=label, url=url, index=0)
        elif isinstance(effective_cand, PlayEpisode):
            url = str(effective_cand.url or "").strip()
            if not url:
                return None, None, effective_preview
            play_ep = effective_cand
        elif isinstance(effective_cand, str):
            url = effective_cand.strip()
            if not url:
                return None, None, effective_preview
            play_ep = PlayEpisode(name="预告片" if effective_preview else "正片", url=url, index=0)
        elif effective_route is not None and effective_route.episodes:
            play_ep = effective_route.episodes[0]
        elif item.routes:
            for rt in item.routes:
                if rt.episodes:
                    effective_route = effective_route or rt
                    play_ep = rt.episodes[0]
                    if rt.source_id == "javdb_preview":
                        effective_preview = True
                    break

        if play_ep is None:
            return None, None, effective_preview

        if effective_route is None:
            for rt in item.routes:
                if any(ep.url == play_ep.url for ep in rt.episodes):
                    effective_route = rt
                    if rt.source_id == "javdb_preview":
                        effective_preview = True
                    break

        if effective_route is None:
            effective_route = PlayRoute(
                name="官方预告片（非正片）" if effective_preview else "官方在线正片",
                source_id="javdb_preview" if effective_preview else "javdb_full",
                source_name="在线预告" if effective_preview else "在线正片",
                episodes=(play_ep,),
                is_direct_stream=True,
                quality=quality,
            )

        return effective_route, play_ep, effective_preview

    def play_candidate(
        self,
        item: CinemaItem,
        candidate: JavdbStreamCandidate | PlayEpisode | PlayRoute | str | None = None,
        episode: PlayEpisode | JavdbStreamCandidate | str | None = None,
        *,
        route: PlayRoute | None = None,
        headers: dict[str, str] | None = None,
        is_preview: bool = False,
        resume_ms: int = 0,
    ) -> bool:
        """Play a JavDB stream candidate or route/episode inside the isolated CinemaPlayerWidget."""
        if item is None:
            return False

        resolved_route, resolved_ep, effective_preview = self._resolve_target(
            item,
            candidate,
            episode,
            route,
            is_preview,
        )
        self._reset_evidence(is_preview=effective_preview)
        if resolved_route is None or resolved_ep is None:
            self._record_and_emit_error(
                "",
                forced_state=JavdbPageState.NO_ONLINE_SOURCE,
            )
            return False

        raw_title = str(
            getattr(item, "title", "")
            or getattr(item, "vod_id", "")
            or resolved_ep.name
            or ""
        ).strip()
        self._current_title = redact_sensitive_text(raw_title) or "当前影片"
        self._sync_title_labels()

        if effective_preview:
            self._set_stage_status("预告 · 加载中", "warn")
            self._notice_lbl.setText("正在播放预告片")
            self._notice_lbl.show()
        else:
            self._set_stage_status("加载中 · 代理" if self._has_active_proxy() else "加载中", "accent")
            self._notice_lbl.setText("")
            self._notice_lbl.hide()

        self.set_expanded(True)

        safe_headers = dict(headers) if headers else None
        # play_episode flushes the previous title's progress first: that must not
        # count as playback evidence of this one.
        self._verified_emitted = True
        try:
            started = bool(
                self.player.play_episode(
                    item,
                    resolved_route,
                    resolved_ep,
                    resume_ms=max(0, int(resume_ms or 0)),
                    headers=safe_headers,
                )
            )
        except Exception as exc:
            self._record_and_emit_error(str(exc))
            return False

        self._attach_media_player_hooks(self.player._mp)
        if not started:
            self._record_and_emit_error(
                "无法启动内嵌视频播放器",
                forced_state=JavdbPageState.UNSUPPORTED_DRM_OR_CODEC,
            )
            return False
        last_error = self._last_error
        self._reset_evidence(is_preview=effective_preview)
        self._last_error = last_error
        return True

    def prewarm_next_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        episode_name: str = "",
    ) -> str:
        """Background-prewarm the next queued stream URL inside the isolated local proxy."""
        clean_url = str(url or "").strip()
        if not clean_url or self._shut:
            return ""
        prewarm_fn = getattr(self.player, "prewarm_next_episode", None)
        if callable(prewarm_fn):
            try:
                return str(
                    prewarm_fn(
                        clean_url,
                        headers=dict(headers) if headers else None,
                        background=True,
                        episode_name=str(episode_name or ""),
                    )
                    or ""
                )
            except (AttributeError, OSError, RuntimeError, TypeError) as exc:
                log_step("player", "prewarm_next", False, type(exc).__name__)
        return ""

    def flush_ui_prefs(self, *, only_if_pending: bool = False) -> None:
        """Flush any debounced UI preference writes to ui_state.ini synchronously."""
        flush_fn = getattr(self.player, "flush_ui_prefs", None)
        if callable(flush_fn):
            try:
                flush_fn(only_if_pending=only_if_pending)
            except (AttributeError, OSError, RuntimeError) as exc:
                log_step("player", "flush_ui_prefs", False, type(exc).__name__)

    def stop_playback(self) -> None:
        """Stop active playback and local HLS proxy cleanly without mutating global app state."""
        self.flush_ui_prefs(only_if_pending=True)
        try:
            self.player.stop_playback()
        except (AttributeError, RuntimeError) as exc:
            log_step("player", "stop_player", False, type(exc).__name__)
        try:
            self.player._proxy.stop()
        except (AttributeError, OSError, RuntimeError) as exc:
            log_step("player", "stop_proxy", False, type(exc).__name__)
        self._started = False
        self._current_title = ""
        self._is_preview = False
        if not self._last_error:
            self._notice_lbl.setText("")
            self._notice_lbl.hide()
            self._set_stage_status("待机", "muted")
        self._sync_title_labels()

    def evidence_snapshot(self) -> PlaybackEvidenceSnapshot:
        """Return an immutable snapshot of observed playback evidence."""
        return PlaybackEvidenceSnapshot(
            started=self._started,
            first_frame_observed=self._first_frame_observed,
            max_position_ms=self._max_position_ms,
            duration_ms=self._duration_ms,
            clock_advances=self._clock_advances,
            is_preview=self._is_preview,
            media_backend=self._media_backend,
            last_error=redact_sensitive_text(self._last_error),
        )

    def shutdown(self) -> None:
        """Idempotently stop QMediaPlayer, disconnect hooks, and stop the local HLS proxy."""
        self._shut = True
        unbind = self._theme_unbind
        self._theme_unbind = None
        if callable(unbind):
            unbind()
        self._detach_media_player_hooks()
        try:
            self.player.shutdown()
        except (AttributeError, RuntimeError) as exc:
            log_step("player", "shutdown_player", False, type(exc).__name__)
        try:
            self.player._proxy.stop()
        except (AttributeError, OSError, RuntimeError) as exc:
            log_step("player", "shutdown_proxy", False, type(exc).__name__)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def _on_generation_changed(self, _generation: int) -> None:
        if self._shut:
            return
        if self.player._mp is not None:
            self._attach_media_player_hooks(self.player._mp)

    def _detach_sink_hook(self) -> None:
        sink = self._hooked_sink
        self._hooked_sink = None
        if sink is not None:
            sig = getattr(sink, "videoFrameChanged", None)
            if sig is not None:
                try:
                    sig.disconnect(self._on_video_frame_changed)
                except (RuntimeError, TypeError):
                    pass

    def _detach_transform_hook(self) -> None:
        ft = self._hooked_transform
        self._hooked_transform = None
        if ft is not None:
            sig = getattr(ft, "transform_changed", None)
            if sig is not None:
                try:
                    sig.disconnect(self._on_frame_transform_changed)
                except (RuntimeError, TypeError):
                    pass

    def _sync_video_sink_hook(self) -> None:
        sink = self.player.video_sink() if hasattr(self.player, "video_sink") else None
        if sink is not self._hooked_sink:
            self._detach_sink_hook()
            if sink is not None and hasattr(sink, "videoFrameChanged"):
                try:
                    sink.videoFrameChanged.connect(self._on_video_frame_changed)
                    self._hooked_sink = sink
                except (RuntimeError, TypeError, AttributeError):
                    self._hooked_sink = None

    def _on_frame_transform_changed(self, _rotation: int = 0, _mirrored: bool = False) -> None:
        if self._shut:
            return
        mp = getattr(self.player, "_mp", None)
        if mp is not None:
            self._attach_media_player_hooks(mp)
        else:
            self._sync_video_sink_hook()

    def _attach_media_player_hooks(self, mp: object | None) -> None:
        if self._shut or mp is None:
            return
        if self._standalone:
            vp = getattr(self.player, "_portal_viewport", None) or getattr(self.player, "_video_viewport", None)
            if vp is not None:
                vp.setMinimumHeight(200)
            elif self.player._video_widget is not None:
                self.player._video_widget.setMinimumHeight(200)
        if mp is not self._hooked_mp:
            self._detach_media_player_hooks()
            try:
                if hasattr(mp, "positionChanged"):
                    mp.positionChanged.connect(self._on_mp_position_changed)
                if hasattr(mp, "durationChanged"):
                    mp.durationChanged.connect(self._on_mp_duration_changed)
                if hasattr(mp, "playbackStateChanged"):
                    mp.playbackStateChanged.connect(self._on_mp_playback_state_changed)
                if hasattr(mp, "hasVideoChanged"):
                    mp.hasVideoChanged.connect(self._on_mp_has_video_changed)
                self._hooked_mp = mp
            except (RuntimeError, TypeError, AttributeError):
                self._hooked_mp = None

        self._sync_video_sink_hook()

        ft = getattr(self.player, "_frame_transform", None)
        if ft is not self._hooked_transform:
            self._detach_transform_hook()
            if ft is not None and hasattr(ft, "transform_changed"):
                try:
                    ft.transform_changed.connect(self._on_frame_transform_changed)
                    self._hooked_transform = ft
                except (RuntimeError, TypeError, AttributeError):
                    self._hooked_transform = None

    def _detach_media_player_hooks(self) -> None:
        mp = self._hooked_mp
        self._hooked_mp = None
        if mp is not None:
            for sig_name, slot in (
                ("positionChanged", self._on_mp_position_changed),
                ("durationChanged", self._on_mp_duration_changed),
                ("playbackStateChanged", self._on_mp_playback_state_changed),
                ("hasVideoChanged", self._on_mp_has_video_changed),
            ):
                sig = getattr(mp, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass

        self._detach_sink_hook()
        self._detach_transform_hook()

    def _set_playing_status(self) -> None:
        if self._is_preview:
            self._set_stage_status("预告播放中", "warn")
        elif self._has_active_proxy():
            self._set_stage_status("播放中 · 代理", "ok")
        else:
            self._set_stage_status("播放中", "ok")

    def _on_player_started(self) -> None:
        self._started = True
        self._attach_media_player_hooks(self.player._mp)
        self._set_playing_status()
        self._maybe_emit_verified()

    def _on_progress_snapshot(
        self,
        _item: object,
        _route_name: str,
        _ep_index: int,
        _ep_name: str,
        _ep_url: str,
        pos_ms: int,
        dur_ms: int,
    ) -> None:
        dur = max(0, int(dur_ms or 0))
        if dur > self._duration_ms:
            self._duration_ms = dur
        pos = max(0, int(pos_ms or 0))
        if pos > 0:
            self._started = True
            if self._last_position_ms < 0 or pos > self._last_position_ms:
                self._clock_advances += 1
                self._last_position_ms = pos
            if pos > self._max_position_ms:
                self._max_position_ms = pos
        self._maybe_emit_verified()

    def _on_mp_position_changed(self, pos_ms: int) -> None:
        pos = max(0, int(pos_ms or 0))
        if pos > 0:
            self._started = True
        if self._last_position_ms >= 0 and pos > self._last_position_ms:
            self._clock_advances += 1
        elif self._last_position_ms < 0 and pos > 0:
            self._clock_advances += 1
        self._last_position_ms = pos
        if pos > self._max_position_ms:
            self._max_position_ms = pos
        if not self._first_frame_observed and self.player._mp is not None:
            try:
                if hasattr(self.player._mp, "hasVideo") and self.player._mp.hasVideo():
                    self._first_frame_observed = True
            except (AttributeError, RuntimeError) as exc:
                log_step("player", "has_video_pos", False, type(exc).__name__)
        self._maybe_emit_verified()

    def _on_mp_duration_changed(self, dur_ms: int) -> None:
        dur = max(0, int(dur_ms or 0))
        if dur > self._duration_ms:
            self._duration_ms = dur

    def _on_mp_playback_state_changed(self, state: object) -> None:
        if self.player.is_playing():
            self._started = True
            self._set_playing_status()
            if not self._first_frame_observed and self.player._mp is not None:
                try:
                    if hasattr(self.player._mp, "hasVideo") and self.player._mp.hasVideo():
                        self._first_frame_observed = True
                except (AttributeError, RuntimeError) as exc:
                    log_step("player", "has_video_state", False, type(exc).__name__)
            self._maybe_emit_verified()
        elif self._started and not self._last_error:
            state_name = str(getattr(state, "name", state) or "").lower()
            if "paused" in state_name:
                self._set_stage_status("已暂停", "muted")
            elif "stopped" in state_name:
                self._set_stage_status("已停止", "muted")

    def _on_mp_has_video_changed(self, has_video: bool) -> None:
        if bool(has_video):
            self._first_frame_observed = True
            self._maybe_emit_verified()

    def _on_video_frame_changed(self, frame: object) -> None:
        try:
            valid = frame is not None and (not hasattr(frame, "isValid") or bool(frame.isValid()))
        except Exception:
            valid = False
        if valid:
            self._first_frame_observed = True
            self._maybe_emit_verified()

    def _maybe_emit_verified(self) -> None:
        if self._verified_emitted:
            return
        if (
            self._first_frame_observed
            and self._clock_advances >= 2
            and self._max_position_ms > 0
        ):
            self._started = True
            self._verified_emitted = True
            self.playback_verified.emit(self.evidence_snapshot())

    def _on_playback_failed(self, raw_error: str) -> None:
        self._record_and_emit_error(raw_error)

    def _record_and_emit_error(
        self,
        raw_error: str,
        *,
        forced_state: JavdbPageState | None = None,
    ) -> None:
        raw_text = str(raw_error or "").strip()
        metrics: dict[str, object] = {}
        try:
            metrics = self.player.current_stream_metrics() or {}
        except Exception:
            metrics = {}
        manifest_status = int(metrics.get("manifest_http_status") or 0)
        manifest_err = str(metrics.get("last_manifest_error") or "").strip()

        if forced_state is not None:
            state = forced_state
        else:
            state = classify_playback_error(raw_text)
            if state == JavdbPageState.NETWORK_ERROR and (manifest_status or manifest_err):
                parts: list[str] = []
                if manifest_status:
                    parts.append(f"HTTP {manifest_status}")
                if manifest_err:
                    parts.append(manifest_err)
                alt_state = classify_playback_error(" ".join(parts))
                if alt_state != JavdbPageState.NETWORK_ERROR:
                    state = alt_state

        detail_src = raw_text or manifest_err or (f"HTTP {manifest_status}" if manifest_status else "")
        redacted_detail = redact_sensitive_text(detail_src).strip()
        display_msg = redact_sensitive_text(state_label(state, redacted_detail))
        self._last_error = display_msg

        self._notice_lbl.setText(display_msg)
        self._notice_lbl.show()
        badge_label, badge_tone, _icon_name, _subtitle = access_state_ui_spec(state)
        self._set_stage_status(badge_label, badge_tone)
        self._sync_title_labels()
        try:
            self.player._placeholder.setText(display_msg)
        except RuntimeError:
            pass

        self.playback_error_classified.emit(state.value, display_msg)

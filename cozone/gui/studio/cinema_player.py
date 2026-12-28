"""Embedded login-free Cinema video player built on QtMultimedia (FFmpeg backend) + LocalCinemaProxy.

Fullscreen & Stability architecture (v2.0):
- NEVER reparents QVideoWidget (reparenting destroys Windows D3D11/RHI swapchain causing black screen).
- Hover-safe fullscreen chrome + fullscreen episode/route drawer toggle + translucent floating OSD.
- Mid-playback stall auto-recovery watchdog (retries once at exact timestamp, then fails over seamlessly).
- Click-to-jump seek slider with buffered progress track & hover timestamp preview.
- Skip-intro / skip-outro, prev/next episode, aspect ratio modes, audio/subtitle tracks, mouse-wheel volume,
  and hold-Right temporary 3x fast-forward.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence

from collections import OrderedDict
import ctypes
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING
import warnings

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from PySide6.QtCore import SIGNAL, QBuffer, QByteArray, QEvent, QIODevice, QObject, QPoint, QPointF, QRect, QRectF, QSize, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QImage, QKeySequence, QPainter, QPalette, QPen, QShortcut, QTransform
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QTextEdit,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from ...core import dlna_cast
from ...core.cinema_models import (
    CinemaItem,
    PlayEpisode,
    PlayRoute,
    adjacent_episode_index,
    match_episode_index,
    rank_backup_routes,
)
from ...core.cinema_subtitles import (
    OnlineSubtitleHit,
    SubtitleTrack,
    download_online_subtitle,
    load_subtitle_file,
    search_online_subtitles,
)
from ...core.settings import app_dir
from ..qthreads import FnWorker, disconnect_all, release
from . import media_focus as _media_focus_mod
from .player_tools import (
    SKIP_MAX_SEC,
    SKIP_MIN_SEC,
    SKIP_TIMING_FILE,
    AbLoop,
    BookmarkList,
    FrameStepper,
    FrameTransform,
    IntroOutroMemory,
    PlayerToolsPanel,
    SleepTimer,
    atomic_write_bytes,
    atomic_write_text,
    clamp_skip_seconds,
    plan_nonconflicting_path,
    sanitize_storage_key,
)
from .theme import mono_font, studio_theme
from .widgets import _bind_theme_changed, polish_studio_dialog, style_dialog_buttons

_log = logging.getLogger("cozone.cinema_player")

CREATE_NO_WINDOW_FLAG = 0x08000000
DEFAULT_STALL_FAILOVER_MS = 4500
NEXT_EPISODE_PREFETCH_RATIO = 0.85
NEXT_EPISODE_PREFETCH_WINDOW_MS = 60_000
NEXT_EPISODE_PREFETCH_TTL_S = 600.0
NEXT_EPISODE_COUNTDOWN_SECONDS = 5
SUBTITLE_FINE_STEP_MS = 100
SUBTITLE_COARSE_STEP_MS = 500
AUDIO_SYNC_STEP_MS = 100
AUDIO_SYNC_DEBOUNCE_MS = 350
AUDIO_SYNC_LIMIT_MS = 10_000
_SEEK_STEP_MS = 5_000

_HW_DECODE_ERROR_TOKENS: tuple[str, ...] = (
    "d3d11va",
    "dxva",
    "dxva2",
    "nvdec",
    "cuvid",
    "cuda",
    "qsv",
    "vaapi",
    "vdpau",
    "videotoolbox",
    "mediacodec",
    "hwaccel",
    "hw_decode",
    "hwdevice",
    "hardware decod",
    "hardware accel",
    "gpu decod",
    "surface format",
    "pixel format",
    "unsupported profile",
    "exotic codec",
)
_EXOTIC_CODEC_TOKENS: tuple[str, ...] = (
    "av1",
    "av01",
    "hevc",
    "h265",
    "h.265",
    "main10",
    "10bit",
    "10-bit",
    "12bit",
    "vp9",
    "dolby",
    "dvhe",
    "dvh1",
    "hdr10",
    "prores",
    "dnxhd",
    "yuv420p10",
    "p010",
)
_DECODE_FAULT_HINTS: tuple[str, ...] = (
    "decod",
    "codec",
    "format",
    "profile",
    "unsupported",
    "fail",
    "error",
    "init",
    "hw",
    "hardware",
)


def is_hw_decode_failure(err: object, err_str: str, *, codec_hint: str = "") -> bool:
    """Return True when a playback error indicates hardware decode failure or an exotic codec fault."""
    msg = str(err_str or "").strip().lower()
    hint = str(codec_hint or "").strip().lower()
    if any(tok in msg for tok in _HW_DECODE_ERROR_TOKENS):
        return True
    err_name = str(getattr(err, "name", "") or err or "").lower()
    is_format_err = "formaterror" in err_name
    if any(tok in msg for tok in _EXOTIC_CODEC_TOKENS) and (
        is_format_err or any(fh in msg for fh in _DECODE_FAULT_HINTS)
    ):
        return True
    if hint and any(tok in hint for tok in _EXOTIC_CODEC_TOKENS) and (
        is_format_err or "decod" in msg or "unsupported" in msg or "pixel" in msg
    ):
        return True
    return False


def _lower_current_thread_priority() -> None:
    """Best-effort lower OS thread priority for background episode prefetch."""
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            handle = k32.GetCurrentThread()
            k32.SetThreadPriority(handle, -1)  # THREAD_PRIORITY_BELOW_NORMAL
            return
        except Exception as exc:
            _log.debug("[E_THREAD_PRIO] failed to lower prefetch thread priority: %s", exc)
    time.sleep(0)


def _extract_track_meta_str(md: object, key_name: str) -> str:
    """Safely extract a human-readable track metadata string from QMediaMetaData, dict, or mock."""
    if md is None:
        return ""
    if isinstance(md, dict):
        for k in (key_name, key_name.lower()):
            val = md.get(k)
            if val is not None and str(val).strip():
                return str(val).strip()
        return ""
    key_enum = getattr(md, "Key", None)
    key_obj = getattr(key_enum, key_name, None) if key_enum is not None else None
    if key_obj is not None:
        str_fn = getattr(md, "stringValue", None)
        if callable(str_fn):
            try:
                raw_s = str(str_fn(key_obj) or "").strip()
                if raw_s and raw_s.lower() not in ("anylanguage", "c", "none"):
                    return raw_s
            except Exception as exc:
                _log.debug("[E_TRACK_META] stringValue failed for %s: %s", key_name, exc)
        val_fn = getattr(md, "value", None)
        if callable(val_fn):
            try:
                raw_v = val_fn(key_obj)
                if raw_v is not None:
                    if hasattr(raw_v, "name"):
                        nm = str(raw_v.name or "").strip()
                        if nm and nm.lower() not in ("anylanguage", "c"):
                            return nm
                    txt = str(raw_v).strip()
                    if "." in txt and txt.split(".")[0].endswith("Language"):
                        txt = txt.rsplit(".", 1)[-1]
                    if txt and txt.lower() not in ("anylanguage", "c", "none"):
                        return txt
            except Exception as exc:
                _log.debug("[E_TRACK_META] value failed for %s: %s", key_name, exc)
    attr_val = getattr(md, key_name.lower(), None)
    return str(attr_val).strip() if attr_val is not None and str(attr_val).strip() else ""


def _describe_media_track(md: object, idx: int, *, kind: str) -> dict[str, object]:
    """Build a normalized descriptor dict for an embedded audio or subtitle track."""
    prefix = "音轨" if kind == "audio" else "字幕"
    title = _extract_track_meta_str(md, "Title")
    lang = _extract_track_meta_str(md, "Language")
    codec = _extract_track_meta_str(md, "AudioCodec" if kind == "audio" else "Description")
    parts: list[str] = []
    if title:
        parts.append(title)
    if lang and lang.lower() not in (title.lower() if title else ""):
        parts.append(lang)
    if codec and codec.lower() not in " ".join(parts).lower():
        parts.append(codec[:16])
    label = " · ".join(parts) if parts else f"{prefix} {idx + 1}"
    return {
        "index": int(idx),
        "label": label,
        "language": lang,
        "title": title,
        "codec": codec,
    }


def _win32_creationflags(flags: int = 0) -> int:
    """Bitwise-OR CREATE_NO_WINDOW (0x08000000) on Windows to prevent console window flashes."""
    base = int(flags or 0)
    if sys.platform == "win32" or os.name == "nt":
        return base | int(getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW_FLAG)) | CREATE_NO_WINDOW_FLAG
    return base


def _run_media_subprocess(
    cmd: Sequence[str],
    *,
    timeout: float = 8.0,
    creationflags: int = 0,
    **kwargs,
) -> subprocess.CompletedProcess:
    """Execute an ffmpeg/ffprobe media probe command headlessly with CREATE_NO_WINDOW on Windows."""
    kwargs["creationflags"] = _win32_creationflags(creationflags)
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    return subprocess.run(list(cmd), timeout=timeout, **kwargs)


def _popen_media_subprocess(
    cmd: Sequence[str],
    *,
    creationflags: int = 0,
    **kwargs,
) -> subprocess.Popen:
    """Spawn a media helper subprocess with CREATE_NO_WINDOW bitwise-ORed on Windows."""
    kwargs["creationflags"] = _win32_creationflags(creationflags)
    return subprocess.Popen(list(cmd), **kwargs)


def resolve_ffprobe_exe() -> str:
    """Locate bundled or system ffprobe executable without triggering network downloads."""
    from ...core.live_ffmpeg_bridge import resolve_ffmpeg_exe

    ff_exe = resolve_ffmpeg_exe()
    if ff_exe:
        ff_path = Path(ff_exe)
        probe_name = "ffprobe.exe" if (sys.platform == "win32" or ff_path.suffix.lower() == ".exe") else "ffprobe"
        sibling = ff_path.with_name(probe_name)
        try:
            if sibling.is_file():
                return str(sibling)
        except OSError:
            pass
    found = shutil.which("ffprobe.exe" if sys.platform == "win32" else "ffprobe") or shutil.which("ffprobe")
    if found and "\\windowsapps\\" not in found.lower():
        return found
    return ""


def probe_media_stream_info(
    source: str | Path,
    *,
    timeout: float = 5.0,
    headers: dict[str, str] | None = None,
    ffprobe_exe: str | None = None,
    ffmpeg_exe: str | None = None,
    creationflags: int = 0,
) -> dict[str, object]:
    """Headlessly probe video/audio stream metadata via ffprobe or ffmpeg with CREATE_NO_WINDOW."""
    from ...core.live_ffmpeg_bridge import _safe_headers_arg, resolve_ffmpeg_exe

    target = str(source or "").strip()
    if not target:
        return {}
    hdr_args = _safe_headers_arg(headers) if target.lower().startswith(("http://", "https://")) else []
    probe_bin = str(ffprobe_exe).strip() if ffprobe_exe is not None else resolve_ffprobe_exe()
    if probe_bin:
        cmd = [
            probe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            *hdr_args,
            target,
        ]
        res = _run_media_subprocess(cmd, timeout=timeout, creationflags=creationflags)
        if res.returncode == 0 and res.stdout:
            try:
                parsed = json.loads(res.stdout)
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict):
                streams = parsed.get("streams") or []
                fmt = parsed.get("format") or {}
                out: dict[str, object] = {"tool": "ffprobe"}
                for st in streams:
                    if isinstance(st, dict) and st.get("codec_type") == "video":
                        out["codec"] = str(st.get("codec_name") or "")
                        out["width"] = int(st.get("width") or 0)
                        out["height"] = int(st.get("height") or 0)
                        break
                if isinstance(fmt, dict) and fmt.get("duration"):
                    try:
                        out["duration_ms"] = max(0, int(round(float(fmt["duration"]) * 1000.0)))
                    except (TypeError, ValueError):
                        pass
                return out

    ff_bin = str(ffmpeg_exe).strip() if ffmpeg_exe is not None else resolve_ffmpeg_exe()
    if not ff_bin:
        return {}
    cmd = [
        ff_bin,
        "-nostdin",
        "-hide_banner",
        *hdr_args,
        "-i",
        target,
    ]
    res = _run_media_subprocess(cmd, timeout=timeout, creationflags=creationflags)
    stderr_txt = str(res.stderr or "")
    out = {"tool": "ffmpeg"}
    for line in stderr_txt.splitlines():
        if "Video:" in line and "codec" not in out:
            after = line.split("Video:", 1)[1].strip()
            codec_tok = after.split(",", 1)[0].split(" ", 1)[0].strip()
            if codec_tok:
                out["codec"] = codec_tok
            for part in after.split(","):
                tok = part.strip().split(" ", 1)[0]
                if "x" in tok:
                    halves = tok.split("x", 1)
                    if len(halves) == 2 and halves[0].isdigit() and halves[1].isdigit():
                        out["width"] = int(halves[0])
                        out["height"] = int(halves[1])
                        break
    return out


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


def _is_text_entry_widget(widget: object) -> bool:
    if widget is None:
        return False
    if isinstance(widget, (QLineEdit, QPlainTextEdit, QTextEdit, QAbstractSpinBox)):
        return True
    if isinstance(widget, QComboBox) and widget.isEditable():
        return True
    return False


def _diag_log(code: str, detail: object, *, warn: bool = True) -> None:
    if warn:
        _log.warning("[%s] %s", code, detail)
    else:
        _log.debug("[%s] %s", code, detail)


def _fmt_srt_ms(ms: int) -> str:
    clamped = max(0, int(ms or 0))
    hours, rem = divmod(clamped, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def _encode_qimage_png(img: QImage) -> bytes:
    if img is None or img.isNull():
        return b""
    ba = QByteArray()
    buf = QBuffer(ba)
    if not buf.open(QIODevice.WriteOnly):
        return b""
    try:
        ok = bool(img.save(buf, "PNG"))
    finally:
        buf.close()
    raw = bytes(ba)
    return raw if (ok and raw.startswith(b"\x89PNG\r\n\x1a\n")) else b""


def _connect_worker_done(worker: FnWorker, receiver: QObject, slot: Callable[..., object]) -> None:
    """Connect FnWorker.done with an explicit QObject receiver context and Qt.QueuedConnection."""
    if isinstance(worker, QObject) and isinstance(receiver, QObject):
        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), receiver, slot, Qt.QueuedConnection)
    else:
        worker.done.connect(slot, Qt.QueuedConnection)


def _fmt_ms(ms: int) -> str:
    sec = max(0, int(ms or 0) // 1000)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _fmt_scrub_ms(ms: int, dur_ms: int = 0) -> str:
    sec = max(0, int(ms or 0) // 1000)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0 or int(dur_ms or 0) >= 3_600_000:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class _ClickJumpSlider(QSlider):
    """Horizontal QSlider with direct click-jump, smooth drag, hover tracking & buffered progress bar."""

    jump_committed = Signal(int)
    hover_moved = Signal(float)
    hover_left = Signal()

    def __init__(self, orientation: Qt.Orientation, parent: QWidget | None = None, *, tooltip_fmt=None):
        super().__init__(orientation, parent)
        self._tooltip_fmt = tooltip_fmt
        self._press_dragging = False
        self._buffer_ratio = 0.0
        self._bookmark_positions: list[int] = []
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

    def set_buffer_progress(self, ratio: float) -> None:
        clamped = max(0.0, min(1.0, float(ratio or 0.0)))
        if abs(clamped - self._buffer_ratio) >= 0.005:
            self._buffer_ratio = clamped
            self.update()

    def set_bookmarks(self, positions: Sequence[int] | None) -> None:
        cleaned = sorted({max(0, int(p)) for p in (positions or ())})
        if cleaned != self._bookmark_positions:
            self._bookmark_positions = cleaned
            self.update()

    def bookmark_positions(self) -> list[int]:
        return list(self._bookmark_positions)

    def _value_for_x(self, x: float) -> int:
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
        span_min = groove.x() + handle.width() // 2
        span_len = max(1, groove.width() - handle.width())
        pos = max(0, min(span_len, int(round(x)) - span_min))
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), pos, span_len, opt.upsideDown)

    def _buffer_bar_color(self) -> QColor:
        if studio_theme.is_dark:
            col = studio_theme.color("text")
            col.setAlpha(92)
            return col
        col = studio_theme.color("muted")
        col.setAlpha(138)
        return col

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        span = self.maximum() - self.minimum()
        if span <= 0:
            return
        draw_buf = self._buffer_ratio > 0.01
        draw_marks = bool(self._bookmark_positions)
        if not draw_buf and not draw_marks:
            return
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        if groove.width() <= 4:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if draw_buf:
            played_ratio = (self.value() - self.minimum()) / max(1, span)
            if self._buffer_ratio > played_ratio:
                x0 = groove.x() + groove.width() * played_ratio
                x1 = groove.x() + groove.width() * self._buffer_ratio
                bar_h = max(3.0, min(5.0, float(groove.height())))
                y0 = groove.center().y() - bar_h / 2.0 + 0.5
                p.setPen(Qt.NoPen)
                p.setBrush(self._buffer_bar_color())
                p.drawRoundedRect(QRectF(x0, y0, max(2.0, x1 - x0), bar_h), 2.0, 2.0)
        if draw_marks:
            handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
            span_min = groove.x() + handle.width() / 2.0
            span_len = max(1.0, float(groove.width() - handle.width()))
            tick_col = QColor(studio_theme.token("text" if studio_theme.is_dark else "border_strong"))
            tick_col.setAlpha(235 if studio_theme.is_dark else 220)
            rim_col = QColor(studio_theme.token("bg"))
            rim_col.setAlpha(180)
            p.setPen(Qt.NoPen)
            cy = float(groove.center().y()) + 0.5
            for ms in self._bookmark_positions:
                if self.minimum() <= ms <= self.maximum():
                    ratio = (ms - self.minimum()) / float(span)
                    tx = span_min + span_len * ratio
                    p.setBrush(rim_col)
                    p.drawEllipse(QPointF(tx, cy), 4.0, 4.0)
                    p.setBrush(tick_col)
                    p.drawEllipse(QPointF(tx, cy), 2.8, 2.8)
        p.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.maximum() > self.minimum():
            x = event.position().x() if hasattr(event, "position") else float(event.x())
            val = self._value_for_x(x)
            self._press_dragging = True
            self.setValue(val)
            self.sliderPressed.emit()
            self.sliderMoved.emit(val)
            self.hover_moved.emit(float(x))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        x = event.position().x() if hasattr(event, "position") else float(event.x())
        self.hover_moved.emit(float(x))
        if self.maximum() > self.minimum():
            val = self._value_for_x(x)
            if self._press_dragging:
                self.setValue(val)
                self.sliderMoved.emit(val)
            if callable(self._tooltip_fmt):
                clamped_x = max(0, min(max(1, self.width()), int(round(x))))
                gpos = self.mapToGlobal(QPoint(clamped_x, -28))
                scr = self.screen() or QApplication.primaryScreen()
                if scr is not None:
                    avail = scr.availableGeometry()
                    if avail.isValid():
                        gpos = QPoint(
                            max(avail.left() + 4, min(avail.right() - 4, gpos.x())),
                            max(avail.top() + 4, min(avail.bottom() - 4, gpos.y())),
                        )
                QToolTip.showText(gpos, str(self._tooltip_fmt(val)), self)
        if self._press_dragging:
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._press_dragging:
            self._press_dragging = False
            x = event.position().x() if hasattr(event, "position") else float(event.x())
            val = self._value_for_x(x)
            self.setValue(val)
            self.sliderReleased.emit()
            self.jump_committed.emit(val)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        QToolTip.hideText()
        self.hover_left.emit()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        QToolTip.hideText()
        self.hover_left.emit()
        super().hideEvent(event)


class _FloatingOSD(QLabel):
    """Click-through translucent OSD pill that floats reliably above native D3D11 QVideoWidget."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._shut = False
        self.setWindowFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowDoesNotAcceptFocus
            | Qt.WindowTransparentForInput
            | Qt.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAlignment(Qt.AlignCenter)
        self.setTextFormat(Qt.PlainText)
        self.hide()
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(1200)
        self._hide_timer.timeout.connect(self.hide)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        t = studio_theme.token
        bg = QColor(t("card2"))
        bd = QColor(t("border_strong"))
        self.setStyleSheet(
            "QLabel {"
            f"  background: rgba({bg.red()}, {bg.green()}, {bg.blue()}, 236);"
            f"  color: {t('text')};"
            f"  border: 1px solid rgba({bd.red()}, {bd.green()}, {bd.blue()}, 190);"
            "  border-radius: 10px;"
            "  padding: 7px 16px;"
            "  font-size: 13px;"
            "  font-weight: 600;"
            "}"
        )

    def flash(self, anchor_widget: QWidget, text: str, *, duration_ms: int = 1200) -> None:
        if self._shut or not text or not _qt_valid(self) or not _qt_valid(anchor_widget) or not anchor_widget.isVisible():
            return
        self.setText(str(text))
        self.adjustSize()
        # Avoid spawning floating top-level tool windows under offscreen headless QPA tests
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            if _qt_valid(self._hide_timer):
                if duration_ms <= 0:
                    self._hide_timer.stop()
                else:
                    self._hide_timer.start(duration_ms)
            return
        win = anchor_widget.window()
        if win is not None and not win.isActiveWindow():
            return
        top_center = anchor_widget.mapToGlobal(QPoint(anchor_widget.width() // 2, 26))
        self.move(top_center.x() - self.width() // 2, top_center.y())
        self.show()
        self.raise_()
        if _qt_valid(self._hide_timer):
            if duration_ms <= 0:
                self._hide_timer.stop()
            else:
                self._hide_timer.start(duration_ms)

    def stop_timer(self) -> None:
        if _qt_valid(self._hide_timer):
            try:
                self._hide_timer.stop()
            except RuntimeError:
                pass
        if _qt_valid(self):
            try:
                self.hide()
            except RuntimeError:
                pass

    def hideEvent(self, event) -> None:  # noqa: N802
        if _qt_valid(self._hide_timer):
            try:
                self._hide_timer.stop()
            except RuntimeError:
                pass
        super().hideEvent(event)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        self.stop_timer()
        if _qt_valid(self._hide_timer):
            try:
                self._hide_timer.timeout.disconnect(self.hide)
            except (RuntimeError, TypeError):
                pass


class _SubtitleOverlay(QLabel):
    """Crisp monochrome subtitle overlay floating at bottom-center of the video stage."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._shut = False
        self._bottom_inset_px: int = 28
        self._last_geometry_sig: tuple[object, ...] | None = None
        self.setWindowFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowDoesNotAcceptFocus
            | Qt.WindowTransparentForInput
            | Qt.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAlignment(Qt.AlignHCenter | Qt.AlignBottom)
        self.setWordWrap(True)
        self.setTextFormat(Qt.PlainText)
        self.hide()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._shut or not _qt_valid(self) or not self.text().strip():
            return
        t = studio_theme.token
        bg = QColor(t("bg") if studio_theme.is_dark else t("text"))
        bg.setAlpha(224)
        bd = QColor(t("border_strong"))
        bd.setAlpha(150)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(bg)
        p.setPen(QPen(bd, 1.0))
        p.drawRoundedRect(rect, 7.0, 7.0)
        p.end()
        super().paintEvent(event)

    def hide(self) -> None:
        self._last_geometry_sig = None
        super().hide()

    def clear(self) -> None:
        self._last_geometry_sig = None
        super().clear()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._last_geometry_sig = None
        super().hideEvent(event)

    @property
    def bottom_inset_px(self) -> int:
        return int(self._bottom_inset_px)

    def set_bottom_inset(self, px: int) -> None:
        self._bottom_inset_px = max(16, int(px or 28))

    def reposition(self, anchor_widget: QWidget, *, bottom_inset_px: int | None = None) -> None:
        if self._shut or not _qt_valid(self) or not _qt_valid(anchor_widget):
            return
        if bottom_inset_px is not None:
            self.set_bottom_inset(bottom_inset_px)
        aw = int(anchor_widget.width())
        ah = int(anchor_widget.height())
        max_w = max(240, int(aw * 0.86))
        self.setMinimumWidth(0)
        if self.maximumWidth() != max_w:
            self.setMaximumWidth(max_w)
        clean = self.text().strip()
        if clean:
            self.resize(self.sizeHint().boundedTo(QSize(max_w, 400)))
            self.adjustSize()
        inset = max(16, int(self._bottom_inset_px or 28))
        anchor_origin = anchor_widget.mapToGlobal(QPoint(0, 0))
        bottom_center = QPoint(anchor_origin.x() + aw // 2, anchor_origin.y() + max(16, ah - inset))
        self.move(bottom_center.x() - self.width() // 2, bottom_center.y() - self.height())
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
        self._last_geometry_sig = (
            (clean, aw, ah, anchor_origin.x(), anchor_origin.y(), inset, is_offscreen) if clean else None
        )
        if not self.isHidden():
            self.raise_()

    def apply_theme(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        self._last_geometry_sig = None
        t = studio_theme.token
        bg = QColor(t("bg") if studio_theme.is_dark else t("text"))
        fg = t("text") if studio_theme.is_dark else t("surface")
        bd = QColor(t("border_strong"))
        self.setStyleSheet(
            "QLabel {"
            f"  background: rgba({bg.red()}, {bg.green()}, {bg.blue()}, 212);"
            f"  color: {fg};"
            f"  border: 1px solid rgba({bd.red()}, {bd.green()}, {bd.blue()}, 120);"
            "  border-radius: 6px;"
            "  padding: 5px 14px;"
            "  font-size: 16px;"
            "  font-weight: 700;"
            "}"
        )

    @staticmethod
    def _should_display_for_anchor(anchor_widget: QWidget) -> bool:
        """Keep floating subtitles visible on multi-monitor unfocused or always-on-top windows."""
        if not _qt_valid(anchor_widget) or not anchor_widget.isVisible():
            return False
        win = anchor_widget.window()
        if win is not None and _qt_valid(win):
            if win.isMinimized() or not win.isVisible():
                return False
        return True

    def set_cue(
        self,
        anchor_widget: QWidget,
        text: str,
        *,
        bottom_inset_px: int | None = None,
    ) -> None:
        if self._shut or not _qt_valid(self) or not _qt_valid(anchor_widget):
            return
        if bottom_inset_px is not None:
            self.set_bottom_inset(bottom_inset_px)
        clean = str(text or "").strip()
        if not clean:
            if self.text():
                self.setText("")
            self.hide()
            return
        if not self._should_display_for_anchor(anchor_widget):
            if clean != self.text():
                self.setText(clean)
            self.hide()
            return
        inset = max(16, int(self._bottom_inset_px or 28))
        aw = int(anchor_widget.width())
        ah = int(anchor_widget.height())
        anchor_origin = anchor_widget.mapToGlobal(QPoint(0, 0))
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
        geom_sig = (clean, aw, ah, anchor_origin.x(), anchor_origin.y(), inset, is_offscreen)
        if self._last_geometry_sig == geom_sig and self.text() == clean and (is_offscreen or not self.isHidden()):
            return
        if clean != self.text():
            self.setText(clean)
        max_w = max(240, int(aw * 0.86))
        self.setMinimumWidth(0)
        if self.maximumWidth() != max_w:
            self.setMaximumWidth(max_w)
        self.resize(self.sizeHint().boundedTo(QSize(max_w, 400)))
        self.adjustSize()
        bottom_center = QPoint(anchor_origin.x() + aw // 2, anchor_origin.y() + max(16, ah - inset))
        self.move(bottom_center.x() - self.width() // 2, bottom_center.y() - self.height())
        self._last_geometry_sig = geom_sig
        if is_offscreen:
            return
        if self.isHidden():
            self.show()
        self.raise_()

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        if _qt_valid(self):
            try:
                self.hide()
            except RuntimeError:
                pass


try:
    from .video_viewport import (
        ASPECT_MODES as _VV_ASPECT_MODES,
        VideoViewportContainer as _VideoViewportContainer,
        apply_frame_transform_to_image as _apply_frame_transform_to_image,
        compute_viewport_child_rect as _compute_viewport_child_rect,
    )
except ImportError:
    _VV_ASPECT_MODES: tuple[str, ...] = ("fit", "fill", "16:9", "4:3", "21:9")
    _VV_TARGET_RATIOS: dict[str, float] = {
        "16:9": 16.0 / 9.0,
        "4:3": 4.0 / 3.0,
        "21:9": 21.0 / 9.0,
    }

    def _compute_viewport_child_rect(
        container_w: int,
        container_h: int,
        mode: str,
        source_aspect: float = 16.0 / 9.0,
    ) -> QRect:
        w = max(1, int(container_w or 1))
        h = max(1, int(container_h or 1))
        norm = str(mode or "fit").strip().lower()
        if norm == "fill":
            src_ar = float(source_aspect) if (source_aspect and source_aspect > 0) else (16.0 / 9.0)
            if (w / h) > src_ar:
                target_h = max(h, int(round(w / src_ar)))
                return QRect(0, (h - target_h) // 2, w, target_h)
            target_w = max(w, int(round(h * src_ar)))
            return QRect((w - target_w) // 2, 0, target_w, h)
        target_ar = _VV_TARGET_RATIOS.get(norm)
        if target_ar is not None:
            if (w / h) > target_ar:
                box_h = h
                box_w = max(1, min(w, int(round(h * target_ar))))
                return QRect((w - box_w) // 2, 0, box_w, box_h)
            box_w = w
            box_h = max(1, min(h, int(round(w / target_ar))))
            return QRect(0, (h - box_h) // 2, box_w, box_h)
        return QRect(0, 0, w, h)

    def _apply_frame_transform_to_image(
        image: QImage,
        *,
        rotate_deg: int = 0,
        mirror_h: bool = False,
        mirror_v: bool = False,
    ) -> QImage:
        if image is None or image.isNull():
            return image
        deg = int(rotate_deg or 0) % 360
        if deg == 0 and not mirror_h and not mirror_v:
            return image
        out = image
        if deg:
            out = out.transformed(QTransform().rotate(float(deg)), Qt.FastTransformation)
        if mirror_h or mirror_v:
            sx = -1.0 if mirror_h else 1.0
            sy = -1.0 if mirror_v else 1.0
            out = out.transformed(QTransform().scale(sx, sy), Qt.FastTransformation)
        return out

    class _VideoViewportContainer(QWidget):
        """Permanent zero-reparenting black viewport hosting QVideoWidget with true 5-mode aspect sizing."""

        def __init__(self, parent: QWidget | None = None, *, video_widget: QWidget | None = None):
            super().__init__(parent)
            self.setObjectName("cinemaVideoViewport")
            self._video_widget: QWidget | None = None
            self._aspect_mode: str = "fit"
            self._source_aspect: float = 16.0 / 9.0
            self._syncing_bg: bool = False
            self._ensure_black_palette()
            self.setMouseTracking(True)
            self.setFocusPolicy(Qt.ClickFocus)
            if video_widget is not None:
                self.set_video_widget(video_widget)

        def _ensure_black_palette(self) -> None:
            if self._syncing_bg:
                return
            self._syncing_bg = True
            try:
                pal = self.palette()
                pal.setColor(QPalette.ColorRole.Window, Qt.GlobalColor.black)
                pal.setColor(QPalette.ColorRole.Base, Qt.GlobalColor.black)
                self.setPalette(pal)
                self.setAutoFillBackground(True)
            finally:
                self._syncing_bg = False

        def event(self, ev) -> bool:  # noqa: N802
            res = super().event(ev)
            if ev.type() in (QEvent.Polish, QEvent.StyleChange, QEvent.PaletteChange):
                self._ensure_black_palette()
            return res

        def changeEvent(self, event) -> None:  # noqa: N802
            super().changeEvent(event)
            if event.type() in (QEvent.StyleChange, QEvent.PaletteChange, QEvent.Polish):
                self._ensure_black_palette()

        def paintEvent(self, event) -> None:  # noqa: N802
            p = QPainter(self)
            p.fillRect(self.rect(), Qt.GlobalColor.black)
            p.end()
            super().paintEvent(event)

        def video_widget(self) -> QWidget | None:
            return self._video_widget

        def set_video_widget(self, widget: QWidget | None) -> None:
            self._video_widget = widget
            if widget is not None and _qt_valid(widget):
                if widget.parent() is not self:
                    widget.setParent(self)
                widget.show()
                self._relayout_child()

        @property
        def aspect_mode(self) -> str:
            return self._aspect_mode

        def set_aspect_mode(self, mode: str) -> str:
            norm = str(mode or "fit").strip().lower()
            if norm not in _VV_ASPECT_MODES:
                norm = "fit"
            self._aspect_mode = norm
            self._relayout_child()
            return self._aspect_mode

        def set_source_aspect(self, aspect: float) -> None:
            try:
                val = float(aspect)
            except (TypeError, ValueError):
                return
            if 0.2 <= val <= 8.0 and abs(val - self._source_aspect) >= 1e-3:
                self._source_aspect = val
                self._relayout_child()

        def _relayout_child(self) -> None:
            child = self._video_widget
            if child is None or not _qt_valid(child):
                return
            rect = _compute_viewport_child_rect(
                self.width(),
                self.height(),
                self._aspect_mode,
                source_aspect=self._source_aspect,
            )
            child.setGeometry(rect)
            set_ar = getattr(child, "setAspectRatioMode", None)
            if callable(set_ar):
                try:
                    if self._aspect_mode == "fill":
                        set_ar(Qt.KeepAspectRatioByExpanding)
                    elif self._aspect_mode in _VV_TARGET_RATIOS:
                        set_ar(Qt.IgnoreAspectRatio)
                    else:
                        set_ar(Qt.KeepAspectRatio)
                except Exception as exc:
                    _diag_log("E_VIEWPORT_ASPECT", exc, warn=False)

        def resizeEvent(self, event) -> None:  # noqa: N802
            super().resizeEvent(event)
            self._relayout_child()


def _measure_scrub_pill_size(label: QLabel, text: str) -> QSize:
    """Measure DPI-safe capsule size so tabular digits & CJK chapter hints never clip at 100%-200% DPI."""
    label.setMinimumSize(0, 0)
    label.setMaximumSize(16777215, 16777215)
    label.ensurePolished()
    fm = label.fontMetrics()
    clean = str(text or "")
    br = fm.boundingRect(clean)
    adv = fm.horizontalAdvance(clean)
    text_w = max(br.width(), adv)
    text_h = max(br.height(), fm.height(), fm.ascent() + fm.descent())
    pad_x = max(18, int(round(text_h * 0.95)))
    pad_y = max(10, int(round(text_h * 0.55)))
    hint = label.sizeHint()
    return QSize(
        max(hint.width(), text_w + pad_x, 56),
        max(hint.height(), text_h + pad_y, 24),
    )


class _FloatingScrubPopup(QLabel):
    """Click-through floating scrub timestamp pill that stays above native D3D11 QVideoWidget."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._shut = False
        self._size_cache: dict[str, QSize] = {}
        self._last_fixed_size: QSize | None = None
        self._last_pos: QPoint | None = None
        self.setObjectName("cinemaScrubBubblePopup")
        self.setWindowFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowDoesNotAcceptFocus
            | Qt.WindowTransparentForInput
            | Qt.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setAlignment(Qt.AlignCenter)
        self.setTextFormat(Qt.PlainText)
        self.setFont(mono_font(8.8, bold=True))
        self.hide()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def _clear_geometry_cache(self) -> None:
        self._size_cache.clear()
        self._last_fixed_size = None
        self._last_pos = None

    def setFont(self, font) -> None:  # noqa: N802
        self._size_cache.clear()
        self._last_fixed_size = None
        super().setFont(font)

    def _cached_pill_size(self, text: str) -> QSize:
        clean = str(text or "")
        cached = self._size_cache.get(clean)
        if cached is not None:
            return QSize(cached)
        if len(self._size_cache) >= 256:
            self._size_cache.clear()
        self.ensurePolished()
        fm = self.fontMetrics()
        br = fm.boundingRect(clean)
        adv = fm.horizontalAdvance(clean)
        text_w = max(br.width(), adv)
        text_h = max(br.height(), fm.height(), fm.ascent() + fm.descent())
        pad_x = max(18, int(round(text_h * 0.95)))
        pad_y = max(10, int(round(text_h * 0.55)))
        hint = self.sizeHint()
        sz = QSize(
            max(hint.width(), text_w + pad_x, 56),
            max(hint.height(), text_h + pad_y, 24),
        )
        self._size_cache[clean] = QSize(sz)
        return sz

    def apply_theme(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        self._clear_geometry_cache()
        t = studio_theme.token
        bg = QColor(t("surface3"))
        self.setFont(mono_font(8.8, bold=True))
        self.setStyleSheet(
            "QLabel#cinemaScrubBubblePopup {"
            f"  background: rgba({bg.red()}, {bg.green()}, {bg.blue()}, 244);"
            f"  color: {t('text')};"
            f"  border: 1px solid {t('border_strong')};"
            "  border-radius: 9px;"
            "  padding: 4px 10px;"
            "}"
        )
        if self.text():
            sz = self._cached_pill_size(self.text())
            if self._last_fixed_size != sz:
                self._last_fixed_size = QSize(sz)
                self.setFixedSize(sz)
        self.update()

    def hide(self) -> None:
        self._clear_geometry_cache()
        super().hide()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._clear_geometry_cache()
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        if self._shut or not _qt_valid(self):
            return
        t = studio_theme.token
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        bg = QColor(t("surface3"))
        bg.setAlpha(246)
        bd = QColor(t("border_strong"))
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(9.0, rect.height() / 2.0)
        p.setBrush(bg)
        p.setPen(QPen(bd, 1.0))
        p.drawRoundedRect(rect, radius, radius)
        if self.text():
            p.setFont(self.font())
            p.setPen(QColor(t("text")))
            p.drawText(self.rect(), Qt.AlignCenter, self.text())
        p.end()

    def show_at(self, text: str, global_pos: QPoint) -> None:
        if self._shut or not _qt_valid(self):
            return
        text_changed = self.text() != text
        if text_changed:
            self.setText(text)
        sz = self._cached_pill_size(text)
        if self._last_fixed_size != sz:
            self._last_fixed_size = QSize(sz)
            self.setFixedSize(sz)
        pos = QPoint(global_pos)
        scr = QApplication.screenAt(pos) or self.screen() or QApplication.primaryScreen()
        if scr is not None:
            avail = scr.availableGeometry()
            if avail.isValid() and avail.width() >= sz.width() and avail.height() >= sz.height():
                if not avail.contains(QRect(pos, sz)):
                    max_x = avail.left() + avail.width() - sz.width()
                    max_y = avail.top() + avail.height() - sz.height()
                    pos = QPoint(
                        max(avail.left(), min(max_x, pos.x())),
                        max(avail.top(), min(max_y, pos.y())),
                    )
        if self._last_pos != pos:
            self._last_pos = QPoint(pos)
            self.move(pos)
        was_hidden = self.isHidden()
        if was_hidden:
            self.show()
            self.raise_()
        if text_changed or was_hidden:
            self.update()

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        if _qt_valid(self):
            try:
                self.hide()
            except RuntimeError:
                pass


def find_external_video_player() -> tuple[str, str]:
    """Detect an installed desktop player (PotPlayer / MPV / VLC) on Windows/macOS/Linux."""
    candidates: list[tuple[str, list[str]]] = [
        ("PotPlayer", [
            r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini64.exe",
            r"C:\Program Files (x86)\DAUM\PotPlayer\PotPlayerMini.exe",
            "PotPlayerMini64.exe",
            "PotPlayerMini.exe",
        ]),
        ("MPV", [
            "mpv.exe" if sys.platform == "win32" else "mpv",
            r"C:\Program Files\mpv\mpv.exe",
        ]),
        ("VLC", [
            r"C:\Program Files\VideoLAN\VLC\vlc.exe",
            r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
            "vlc.exe" if sys.platform == "win32" else "vlc",
        ]),
    ]
    for label, paths in candidates:
        for p in paths:
            if os.path.isabs(p):
                if Path(p).is_file():
                    return label, p
            else:
                found = shutil.which(p)
                if found:
                    return label, found
    return "", ""


_AUTO_SEEK_TOLERANCE_MS = 3000
_AUTO_SEEK_KEYFRAME_TOLERANCE_MS = 15_000
_AUTO_SEEK_SETTLE_S = 0.4
_AUTO_SEEK_RETRY_S = 2.5
_AUTO_SEEK_RETRIES = 2


class CinemaPlayerWidget(QFrame):
    """Embedded theater player with HLS proxy 2.0, zero-reparent fullscreen, OSD, stall recovery & pro controls."""

    # (item, route_name, ep_index, ep_name, ep_url, pos_ms, dur_ms)
    progress_snapshot = Signal(object, str, int, str, str, int, int)
    episode_finished = Signal()
    prewarm_next_requested = Signal()
    next_episode_prefetched = Signal(str, str)  # (episode_url, proxy_url)
    software_decode_fallback_triggered = Signal(str, int)  # (reason, resume_ms)
    prev_episode_requested = Signal()
    next_episode_requested = Signal()
    playback_failed = Signal(str)
    route_failover_requested = Signal(str, int)
    fullscreen_toggled = Signal(bool)
    fullscreen_drawer_requested = Signal()
    widescreen_toggled = Signal(bool)
    prefs_changed = Signal(dict)
    download_episode_requested = Signal(str, str)  # (stream_url, suggested_title)
    retry_other_source_requested = Signal()
    search_alt_keyword_requested = Signal()
    search_4k_requested = Signal()
    auto_next_changed = Signal(bool)
    back_to_discover_requested = Signal()
    status_message = Signal(str)
    playback_started = Signal()
    media_info_changed = Signal(str)
    playback_generation_changed = Signal(int)
    live_playback_started = Signal(int)
    live_playback_failed = Signal(int, str)
    live_media_info_changed = Signal(int, str)
    previous_channel_requested = Signal()
    next_channel_requested = Signal()
    channel_list_requested = Signal()
    pip_requested = Signal()
    record_toggled = Signal(bool)
    live_line_selected = Signal(str)
    live_remux_started = Signal()
    route_switch_requested = Signal()
    route_selected = Signal(int)

    _RATES: tuple[float, ...] = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0)
    _ASPECTS: tuple[tuple[str, str], ...] = (
        ("fit", "适应"),
        ("fill", "铺满裁切"),
        ("16:9", "16:9"),
        ("4:3", "4:3"),
        ("21:9", "21:9"),
    )
    _LAST_DLNA_UDN: str = ""

    def __init__(
        self,
        host_obj,
        parent: QWidget | None = None,
        *,
        live_mode: bool = False,
        stall_failover_ms: int = DEFAULT_STALL_FAILOVER_MS,
    ):
        super().__init__(parent)
        self.setObjectName("studioSurfaceCard")
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self._host = host_obj
        from ...core.cinema_proxy import LocalCinemaProxy

        self._proxy = LocalCinemaProxy()
        self._live_mode = bool(live_mode)
        self._stall_failover_ms: int = max(50, int(stall_failover_ms))
        self._stall_failover_custom: bool = int(stall_failover_ms) != DEFAULT_STALL_FAILOVER_MS
        self._is_buffering_state: bool = False
        self._tried_failover_routes: set[int] = set()
        self._tried_failover_route_keys: set[tuple[str, str]] = set()
        self._auto_failover_seeking: bool = False
        self._loaded_preseek_issued: bool = False
        self._live_channel_title = "直播频道"
        self._live_channel_status = "LIVE"
        self._playback_started = False
        self._playback_started_at = 0.0
        self._playback_generation = 0
        self._accept_live_callbacks = False
        self._last_live_pos = -1
        self._last_live_pos_at = 0.0
        self._live_pos_advances = 0
        self._mp = None
        self._audio_out = None
        self._video_viewport = None
        self._video_widget = None
        self._subtitle_bottom_inset_px: int = 28
        self._privacy_mode: bool = False
        self.screenshot_clipboard_only: bool = False
        self._next_countdown_remaining: int = 0
        self._next_countdown_ep_name: str = ""
        self._next_countdown_from_outro: bool = False
        self._cancelled_auto_next_ep: str | None = None
        self._audio_offset_ms: int = 0
        self._applied_audio_offset_ms: int = 0
        self._audio_sync_remux_active: bool = False
        self._dur_ms = 0
        self._last_time_lbl_secs: tuple[int, int] | None = None
        self._dragging = False
        self._drag_origin_val: int = -1
        self._last_drag_preview_ts: float = 0.0
        self._pending_drag_preview_ms: int = -1
        self._seek_hold_until = 0.0
        self._seek_hold_target_ms: int = -1
        self._rate_idx = 2  # 1.0x
        self._aspect_idx = 0
        self._pending_seek_ms = 0
        # Automatic seek (resume / intro skip): armed once the duration is known, issued after real
        # playback progress.  The ffmpeg backend drops an HLS seek issued before the first position.
        self._auto_seek_target = 0
        self._auto_seek_kind = ""          # "" | "resume" | "intro"
        self._auto_seek_tries = 0
        self._auto_seek_issued_at = 0.0
        self._auto_seek_landed_pos = -1
        # Host customisation; the defaults change nothing (see set_hidden_actions).
        self.hidden_actions: set[str] = set()
        self.screenshot_name_for: Callable[[], str] | None = None
        self.screenshot_confirm: Callable[[str], bool] | None = None
        self._prefs_dir: Path | None = None
        self._auto_next = True
        self._filter_ads = True
        self._intro_outro = IntroOutroMemory(self)
        if not self._live_mode:
            self._load_toggle_prefs()
        self._show_tech_hud = False
        self._is_fullscreen = False
        self._widescreen = False
        self._skip_intro_sec = 0
        self._skip_outro_sec = 0
        self._outro_triggered = False
        self._intro_applied = False
        self._prewarm_next_emitted = False
        self._prewarm_lock = threading.Lock()
        self._prewarm_inflight: set[tuple[str, str]] = set()
        self._prewarmed_next: tuple[str, str] = ("", "")  # (episode_url, prewarmed_proxy_url)
        self._prewarmed_next_meta: tuple[int, float] = (0, 0.0)  # (prefetch_gen, created_ts)
        self._prefetch_gen: int = 0
        self._prefetch_future = None
        self._prefetch_target_url: str = ""
        self._prefetch_ep_name: str = ""
        self._prefetch_inflight: set[str] = set()
        self._prewarmed_pool: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()
        self._sw_decode_active: bool = False
        self._sw_decode_retried: bool = False
        self._sw_decode_retry_count: int = 0
        self._sw_decode_reason: str = ""
        self._saved_hw_decode_env: tuple[bool, str] | None = None
        self._active_embedded_audio_idx: int = -1
        self._active_embedded_sub_idx: int = -1
        self._preferred_audio_lang: str = ""
        self._preferred_sub_lang: str = ""
        self._tracks_syncing: bool = False
        self._shut = False
        self._shutdown_done = False
        self._last_diag_code = ""
        self._user_paused_or_stopped = False
        self._last_hud_refresh = 0.0
        self._last_stall_pos = -1
        self._stall_since = 0.0
        self._mid_retries = 0
        self._temp_boost_active = False
        self._pre_boost_rate = 1.0
        self._right_key_down = False
        self._right_key_down_ts: float = 0.0
        self._drawer_open_hint: bool = False
        self._last_click_ts: float = 0.0
        self._pre_click_playing: bool | None = None
        self._pre_click_paused_flag: bool = False
        self._pre_click_load_wd_rem: int = -1
        self._pre_click_stall_active: bool = False
        self._pre_click_stall_interval: int = 3000
        self._ignore_next_left_release = False
        self._dblclick_ts: float = 0.0
        self._ext_sub_path = ""
        self._sub_track: SubtitleTrack | None = None
        self._sub_offset_ms: int = 0
        self._ext_sub_tracks: list[tuple[str, str, str]] = []
        self._ext_sub_cache: dict[int, SubtitleTrack] = {}
        self._active_ext_sub_idx: int = -1
        self._ext_sub_worker: FnWorker | None = None
        self._ext_sub_gen: int = 0
        self._ext_sub_fetcher: Callable[..., SubtitleTrack] | None = None
        self._ext_sub_proxy: str | None = None
        self._ad_strip_notified_gen: int = -1
        self._timeshift_offset_sec: int = 0
        self._base_live_proxy_url: str = ""
        self._last_osd_text = ""
        self._cur_item: CinemaItem | None = None
        self._cur_route: PlayRoute | None = None
        self._cur_episode: PlayEpisode | None = None
        self._cur_headers: dict[str, str] | None = None
        self._cur_proxy_url: str = ""
        self._cur_raw_url: str = ""
        self._cur_cast_title: str = ""
        self._pinned_proxy_url: str = ""
        self._dlna_device: dlna_cast.DlnaDevice | None = None
        self._dlna_last_udn: str = CinemaPlayerWidget._LAST_DLNA_UDN
        self._dlna_workers: list[FnWorker] = []
        self._tools_shut: bool = False
        self._live_proxy: str | None = None
        self._live_audio_stage_hint: bool = False
        self._live_audio_subtitle: str = ""
        self._video_res_hint: str = ""
        self._video_raw_res: str = ""
        self._video_codec_hint: str = ""
        self._video_bitrate_bps: int = 0
        self._remux_retried = False
        self._last_valid_pos_ms: int = 0
        self._failover_pending: bool = False
        self._chapters: list[tuple[int, str]] = []
        self._last_scrub_hover_x: float | None = None
        self._suspended_timers: set[str] = set()
        self._suspended_load_rem_ms: int = 0
        self._focus_owner_override: str = ""
        self._claimed_focus_owner: str = ""
        self._recorder = None
        self._record_timer = QTimer(self)
        self._record_timer.setInterval(1000)
        self._record_timer.timeout.connect(self._tick_recording_label)

        self._root_lay = QVBoxLayout(self)
        self._root_lay.setContentsMargins(10, 10, 10, 10)
        self._root_lay.setSpacing(4)

        # Ultra-clean Top Bar: Back + Title + optional tech HUD (I key) + compact status + fullscreen drawer button
        self._top_bar = QWidget(self)
        self._top_bar.setObjectName("cinemaTopBar")
        self._top_bar.setAttribute(Qt.WA_StyledBackground, True)
        self._top_bar.setMouseTracking(True)
        top = QHBoxLayout(self._top_bar)
        top.setContentsMargins(2, 0, 2, 0)
        top.setSpacing(8)
        self.top_back_btn = QPushButton("‹ 返回", self._top_bar)
        self.top_back_btn.setObjectName("cinemaTopBackBtn")
        self.top_back_btn.setProperty("chrome", "tool")
        self.top_back_btn.setProperty("tier", "ghost")
        self.top_back_btn.setFixedHeight(26)
        self.top_back_btn.setFocusPolicy(Qt.NoFocus)
        self.top_back_btn.setCursor(Qt.PointingHandCursor)
        self.top_back_btn.setToolTip("停止并返回")
        self.top_back_btn.clicked.connect(self._on_top_back_clicked)
        top.addWidget(self.top_back_btn)
        self.now_lbl = QLabel("未选择影片", self._top_bar)
        self.now_lbl.setProperty("role", "section")
        self.now_lbl.setTextFormat(Qt.PlainText)
        self.now_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top.addWidget(self.now_lbl, 1)

        self._live_lines_wrap = QWidget(self._top_bar)
        self._live_lines_lay = QHBoxLayout(self._live_lines_wrap)
        self._live_lines_lay.setContentsMargins(0, 0, 0, 0)
        self._live_lines_lay.setSpacing(4)
        self._live_lines_wrap.hide()
        top.addWidget(self._live_lines_wrap)

        self.media_info_lbl = QLabel("", self._top_bar)
        self.media_info_lbl.setFont(mono_font(8.2))
        self.media_info_lbl.setProperty("role", "subtle")
        self.media_info_lbl.setTextFormat(Qt.PlainText)
        self.media_info_lbl.hide()
        top.addWidget(self.media_info_lbl)

        self.state_badge = QLabel("就绪", self._top_bar)
        self.state_badge.setProperty("role", "subtle")
        self.state_badge.setTextFormat(Qt.PlainText)
        top.addWidget(self.state_badge)

        self.fs_drawer_btn = QPushButton("选集与线路", self._top_bar)
        self.fs_drawer_btn.setProperty("tier", "primary")
        self.fs_drawer_btn.setFixedHeight(26)
        self.fs_drawer_btn.setCursor(Qt.PointingHandCursor)
        self.fs_drawer_btn.setToolTip("展开或收起选集与线路")
        self.fs_drawer_btn.clicked.connect(self.fullscreen_drawer_requested.emit)
        self.fs_drawer_btn.hide()
        top.addWidget(self.fs_drawer_btn)
        self._root_lay.addWidget(self._top_bar)

        # Stage stack (placeholder vs friendly error card vs QVideoWidget — NEVER reparented!)
        self._stage_stack = QStackedWidget(self)
        self._stage_stack.setMinimumHeight(340)
        self._stage_stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._stage_stack.setMouseTracking(True)

        self._placeholder = QLabel(
            "从「影视发现」选择影片",
            self._stage_stack,
        )
        self._placeholder.setAlignment(Qt.AlignCenter)
        self._placeholder.setWordWrap(True)
        self._placeholder.setTextFormat(Qt.PlainText)
        self._placeholder.setProperty("role", "muted")
        self._stage_stack.addWidget(self._placeholder)

        # Friendly recovery card when all routes fail (no raw scary stack traces!)
        self._error_card = QWidget(self._stage_stack)
        ec_lay = QVBoxLayout(self._error_card)
        ec_lay.setAlignment(Qt.AlignCenter)
        ec_lay.setSpacing(12)
        self._error_title_lbl = QLabel("当前线路暂时无法连接", self._error_card)
        self._error_title_lbl.setProperty("role", "title")
        self._error_title_lbl.setAlignment(Qt.AlignCenter)
        self._error_title_lbl.setTextFormat(Qt.PlainText)
        ec_lay.addWidget(self._error_title_lbl)

        self._error_desc_lbl = QLabel("已尝试换源，可重搜或用外置播放器", self._error_card)
        self._error_desc_lbl.setProperty("role", "muted")
        self._error_desc_lbl.setAlignment(Qt.AlignCenter)
        self._error_desc_lbl.setWordWrap(True)
        self._error_desc_lbl.setTextFormat(Qt.PlainText)
        ec_lay.addWidget(self._error_desc_lbl)

        ec_btns = QHBoxLayout()
        ec_btns.setSpacing(8)
        ec_btns.setAlignment(Qt.AlignCenter)
        self._error_retry_btn = QPushButton("换源重搜", self._error_card)
        self._error_retry_btn.setProperty("tier", "primary")
        self._error_retry_btn.setCursor(Qt.PointingHandCursor)
        self._error_retry_btn.clicked.connect(self._on_error_retry_requested)
        self._error_search_alt_btn = QPushButton("全源换词检索", self._error_card)
        self._error_search_alt_btn.setProperty("tier", "primary")
        self._error_search_alt_btn.setCursor(Qt.PointingHandCursor)
        self._error_search_alt_btn.clicked.connect(self.search_alt_keyword_requested.emit)
        self._error_search_alt_btn.hide()
        self._error_search_4k_btn = QPushButton("搜 4K 网盘原盘", self._error_card)
        self._error_search_4k_btn.setProperty("pill", True)
        self._error_search_4k_btn.setCursor(Qt.PointingHandCursor)
        self._error_search_4k_btn.clicked.connect(self.search_4k_requested.emit)
        self._error_search_4k_btn.hide()
        self._error_ext_btn = QPushButton("外置播放器打开", self._error_card)
        self._error_ext_btn.setProperty("pill", True)
        self._error_ext_btn.setCursor(Qt.PointingHandCursor)
        self._error_ext_btn.clicked.connect(self._open_in_external_player)
        self._error_list_btn = QPushButton("返回海报墙", self._error_card)
        self._error_list_btn.setProperty("tier", "ghost")
        self._error_list_btn.setCursor(Qt.PointingHandCursor)
        self._error_list_btn.clicked.connect(self._on_error_list_requested)
        ec_btns.addWidget(self._error_retry_btn)
        ec_btns.addWidget(self._error_search_alt_btn)
        ec_btns.addWidget(self._error_search_4k_btn)
        ec_btns.addWidget(self._error_ext_btn)
        ec_btns.addWidget(self._error_list_btn)
        ec_lay.addLayout(ec_btns)
        self._stage_stack.addWidget(self._error_card)

        # Clean audio-only / radio live stage (keeps bottom playback & volume controls active!)
        self._radio_stage_card = QFrame(self._stage_stack)
        self._radio_stage_card.setObjectName("studioLiveRadioStageCard")
        self._radio_stage_card.setStyleSheet(
            "QFrame#studioLiveRadioStageCard { background: transparent; border: none; }"
            "QFrame#studioLiveRadioInnerCard {"
            "  background: rgba(255, 255, 255, 0.04);"
            "  border: 1px solid rgba(255, 255, 255, 0.11);"
            "  border-radius: 16px;"
            "}"
            "QLabel#studioLiveRadioBadge {"
            "  background: rgba(255, 255, 255, 0.08);"
            "  border: 1px solid rgba(255, 255, 255, 0.14);"
            "  border-radius: 11px;"
            "  padding: 4px 14px;"
            "  font-size: 11px;"
            "  font-weight: 600;"
            "  letter-spacing: 0.8px;"
            "}"
            "QLabel#studioLiveRadioTitle {"
            "  background: transparent;"
            "  border: none;"
            "  padding: 2px 8px;"
            "  font-size: 20px;"
            "  font-weight: 700;"
            "}"
            "QLabel#studioLiveRadioSub {"
            "  background: transparent;"
            "  border: none;"
            "  padding: 0px 8px;"
            "  font-size: 13px;"
            "}"
            "QLabel#studioLiveRadioTech {"
            "  background: rgba(255, 255, 255, 0.06);"
            "  border: 1px solid rgba(255, 255, 255, 0.10);"
            "  border-radius: 10px;"
            "  padding: 3px 12px;"
            "}"
        )
        rs_outer = QVBoxLayout(self._radio_stage_card)
        rs_outer.setAlignment(Qt.AlignCenter)
        rs_outer.setContentsMargins(32, 24, 32, 24)
        self._radio_inner_card = QFrame(self._radio_stage_card)
        self._radio_inner_card.setObjectName("studioLiveRadioInnerCard")
        self._radio_inner_card.setMinimumWidth(340)
        self._radio_inner_card.setMaximumWidth(520)
        rs_lay = QVBoxLayout(self._radio_inner_card)
        rs_lay.setAlignment(Qt.AlignCenter)
        rs_lay.setContentsMargins(32, 28, 32, 28)
        rs_lay.setSpacing(12)
        self._radio_badge_lbl = QLabel("LIVE RADIO", self._radio_inner_card)
        self._radio_badge_lbl.setObjectName("studioLiveRadioBadge")
        self._radio_badge_lbl.setProperty("role", "subtle")
        self._radio_badge_lbl.setAlignment(Qt.AlignCenter)
        self._radio_badge_lbl.setTextFormat(Qt.PlainText)
        rs_lay.addWidget(self._radio_badge_lbl, 0, Qt.AlignHCenter)
        self._radio_title_lbl = QLabel("正在连接电台…", self._radio_inner_card)
        self._radio_title_lbl.setObjectName("studioLiveRadioTitle")
        self._radio_title_lbl.setProperty("role", "title")
        self._radio_title_lbl.setAlignment(Qt.AlignCenter)
        self._radio_title_lbl.setWordWrap(True)
        self._radio_title_lbl.setTextFormat(Qt.PlainText)
        rs_lay.addWidget(self._radio_title_lbl)
        self._radio_sub_lbl = QLabel("", self._radio_inner_card)
        self._radio_sub_lbl.setObjectName("studioLiveRadioSub")
        self._radio_sub_lbl.setProperty("role", "muted")
        self._radio_sub_lbl.setAlignment(Qt.AlignCenter)
        self._radio_sub_lbl.setWordWrap(True)
        self._radio_sub_lbl.setTextFormat(Qt.PlainText)
        rs_lay.addWidget(self._radio_sub_lbl)
        self._radio_tech_lbl = QLabel("", self._radio_inner_card)
        self._radio_tech_lbl.setObjectName("studioLiveRadioTech")
        self._radio_tech_lbl.setFont(mono_font(8.5))
        self._radio_tech_lbl.setProperty("role", "subtle")
        self._radio_tech_lbl.setAlignment(Qt.AlignCenter)
        self._radio_tech_lbl.setTextFormat(Qt.PlainText)
        self._radio_tech_lbl.setVisible(False)
        rs_lay.addWidget(self._radio_tech_lbl, 0, Qt.AlignHCenter)
        rs_outer.addWidget(self._radio_inner_card, 0, Qt.AlignCenter)
        self._stage_stack.addWidget(self._radio_stage_card)

        # Crisp loading stage overlay card for unbound films before first playable route resolves
        self._loading_stage_card = QFrame(self._stage_stack)
        self._loading_stage_card.setObjectName("cinemaLoadingStageCard")
        ls_outer = QVBoxLayout(self._loading_stage_card)
        ls_outer.setAlignment(Qt.AlignCenter)
        ls_outer.setContentsMargins(32, 24, 32, 24)
        self._loading_inner_card = QFrame(self._loading_stage_card)
        self._loading_inner_card.setObjectName("cinemaLoadingInnerCard")
        self._loading_inner_card.setMinimumWidth(380)
        self._loading_inner_card.setMaximumWidth(560)
        self._loading_inner_card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        ls_lay = QVBoxLayout(self._loading_inner_card)
        ls_lay.setAlignment(Qt.AlignCenter)
        ls_lay.setContentsMargins(32, 26, 32, 26)
        ls_lay.setSpacing(12)
        self._loading_badge_lbl = QLabel("正在匹配线路", self._loading_inner_card)
        self._loading_badge_lbl.setObjectName("cinemaLoadingBadge")
        self._loading_badge_lbl.setAlignment(Qt.AlignCenter)
        self._loading_badge_lbl.setTextFormat(Qt.PlainText)
        ls_lay.addWidget(self._loading_badge_lbl, 0, Qt.AlignHCenter)
        self._loading_title_lbl = QLabel("正在加载影片…", self._loading_inner_card)
        self._loading_title_lbl.setObjectName("cinemaLoadingTitle")
        self._loading_title_lbl.setProperty("role", "title")
        self._loading_title_lbl.setAlignment(Qt.AlignCenter)
        self._loading_title_lbl.setWordWrap(True)
        self._loading_title_lbl.setMinimumWidth(316)
        self._loading_title_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self._loading_title_lbl.setTextFormat(Qt.PlainText)
        ls_lay.addWidget(self._loading_title_lbl)
        self._loading_sub_lbl = QLabel("正在匹配可用播放线路，请稍候…", self._loading_inner_card)
        self._loading_sub_lbl.setObjectName("cinemaLoadingSub")
        self._loading_sub_lbl.setProperty("role", "muted")
        self._loading_sub_lbl.setAlignment(Qt.AlignCenter)
        self._loading_sub_lbl.setWordWrap(True)
        self._loading_sub_lbl.setMinimumWidth(316)
        self._loading_sub_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self._loading_sub_lbl.setTextFormat(Qt.PlainText)
        ls_lay.addWidget(self._loading_sub_lbl)
        ls_outer.addWidget(self._loading_inner_card, 0, Qt.AlignCenter)
        self._stage_stack.addWidget(self._loading_stage_card)

        self._root_lay.addWidget(self._stage_stack, 1)

        # Actionable banner shown for 85%/60s next-episode prewarm & 5s cancellable auto-next countdown
        self._next_banner = QFrame(self)
        self._next_banner.setObjectName("studioNextBanner")
        self._next_banner.setAttribute(Qt.WA_StyledBackground, True)
        self._next_banner.setMouseTracking(True)
        nb_lay = QHBoxLayout(self._next_banner)
        nb_lay.setContentsMargins(12, 5, 12, 5)
        nb_lay.setSpacing(8)
        self._next_banner_lbl = QLabel("片尾将连播下一集", self._next_banner)
        self._next_banner_lbl.setProperty("role", "muted")
        self._next_banner_lbl.setTextFormat(Qt.PlainText)
        nb_lay.addWidget(self._next_banner_lbl, 1)
        self._next_banner_go_btn = QPushButton("立即播放 (N)", self._next_banner)
        self._next_banner_go_btn.setProperty("tier", "primary")
        self._next_banner_go_btn.setFixedHeight(28)
        self._next_banner_go_btn.setCursor(Qt.PointingHandCursor)
        self._next_banner_go_btn.setFocusPolicy(Qt.NoFocus)
        self._next_banner_go_btn.clicked.connect(self._on_next_banner_play_now)
        self._next_banner_cancel_btn = QPushButton("取消连播 (Esc)", self._next_banner)
        self._next_banner_cancel_btn.setProperty("tier", "ghost")
        self._next_banner_cancel_btn.setFixedHeight(28)
        self._next_banner_cancel_btn.setCursor(Qt.PointingHandCursor)
        self._next_banner_cancel_btn.setFocusPolicy(Qt.NoFocus)
        self._next_banner_cancel_btn.clicked.connect(self._on_next_banner_cancel_clicked)
        nb_lay.addWidget(self._next_banner_go_btn)
        nb_lay.addWidget(self._next_banner_cancel_btn)
        self._next_banner.hide()
        self._root_lay.addWidget(self._next_banner)

        # On-stage Pearl-Platinum DLNA TV casting banner (click to stop TV cast & resume locally)
        self._dlna_banner = QPushButton("", self)
        self._dlna_banner.setObjectName("cinemaDlnaBanner")
        self._dlna_banner.setFixedHeight(30)
        self._dlna_banner.setCursor(Qt.PointingHandCursor)
        self._dlna_banner.setFocusPolicy(Qt.NoFocus)
        self._dlna_banner.clicked.connect(lambda: self.stop_dlna_cast(resume_local=True))
        self._dlna_banner.hide()
        self._root_lay.addWidget(self._dlna_banner)

        # Dual-Row Theater Bottom Control Bar: top row = full-width 26px seekbar, bottom row = theater controls
        self._ctrl_bar = QWidget(self)
        self._ctrl_bar.setObjectName("cinemaCtrlBar")
        self._ctrl_bar.setAttribute(Qt.WA_StyledBackground, True)
        self._ctrl_bar.setMouseTracking(True)
        self._ctrl_lay = QVBoxLayout(self._ctrl_bar)
        self._ctrl_lay.setContentsMargins(4, 4, 4, 2)
        self._ctrl_lay.setSpacing(2)

        self.seek_slider = _ClickJumpSlider(Qt.Horizontal, self._ctrl_bar, tooltip_fmt=None)
        self._pos_slider = self.seek_slider
        self.seek_slider.setFixedHeight(26)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.setSingleStep(5_000)
        self.seek_slider.setPageStep(10_000)
        self.seek_slider.sliderPressed.connect(self._on_seek_slider_pressed)
        self.seek_slider.sliderMoved.connect(self._preview_seek)
        self.seek_slider.jump_committed.connect(self._jump_to_ms)
        self.seek_slider.actionTriggered.connect(self._on_seek_slider_action)
        self.seek_slider.hover_moved.connect(self._on_seek_hover_moved)
        self.seek_slider.hover_left.connect(self._hide_scrub_bubble)
        self._ctrl_lay.addWidget(self.seek_slider)

        ctrl = QHBoxLayout()
        ctrl.setContentsMargins(0, 0, 0, 0)
        ctrl.setSpacing(4)
        self._ctrl_row_lay = ctrl

        self.play_btn = QPushButton("", self._ctrl_bar)
        self.play_btn.setProperty("tier", "primary")
        self.play_btn.setFixedSize(36, 30)
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setToolTip("播放 / 暂停 (空格)")
        self.play_btn.setAccessibleName("播放或暂停")
        self.play_btn.clicked.connect(self.toggle_play)
        ctrl.addWidget(self.play_btn)

        self.next_ep_btn = QPushButton("", self._ctrl_bar)
        self.next_ep_btn.setProperty("chrome", "tool")
        self.next_ep_btn.setProperty("tier", "ghost")
        self.next_ep_btn.setProperty("iconOnly", True)
        self.next_ep_btn.setIconSize(QSize(15, 15))
        self.next_ep_btn.setFixedSize(30, 30)
        self.next_ep_btn.setCursor(Qt.PointingHandCursor)
        self.next_ep_btn.setToolTip("下一集 (N) · 上一集 (P)")
        self.next_ep_btn.setAccessibleName("下一集")
        self.next_ep_btn.clicked.connect(self.next_episode_requested.emit)
        ctrl.addWidget(self.next_ep_btn)

        self.prev_channel_btn = QPushButton("上一频道", self._ctrl_bar)
        self.prev_channel_btn.setProperty("pill", True)
        self.prev_channel_btn.setFixedHeight(28)
        self.prev_channel_btn.setCursor(Qt.PointingHandCursor)
        self.prev_channel_btn.setToolTip("上一个频道 (P)")
        self.prev_channel_btn.clicked.connect(self.previous_channel_requested.emit)
        ctrl.addWidget(self.prev_channel_btn)

        self.channel_list_btn = QPushButton("频道列表", self._ctrl_bar)
        self.channel_list_btn.setProperty("pill", True)
        self.channel_list_btn.setFixedHeight(28)
        self.channel_list_btn.setCursor(Qt.PointingHandCursor)
        self.channel_list_btn.setToolTip("打开频道列表")
        self.channel_list_btn.clicked.connect(self.channel_list_requested.emit)
        ctrl.addWidget(self.channel_list_btn)

        self.next_channel_btn = QPushButton("下一频道", self._ctrl_bar)
        self.next_channel_btn.setProperty("pill", True)
        self.next_channel_btn.setFixedHeight(28)
        self.next_channel_btn.setCursor(Qt.PointingHandCursor)
        self.next_channel_btn.setToolTip("下一个频道 (N)")
        self.next_channel_btn.clicked.connect(self.next_channel_requested.emit)
        ctrl.addWidget(self.next_channel_btn)

        self.timeshift_btn = QPushButton("时移回看 -00:15 · 回到实时", self._ctrl_bar)
        self.timeshift_btn.setProperty("pill", True)
        self.timeshift_btn.setProperty("tier", "primary")
        self.timeshift_btn.setFixedHeight(28)
        self.timeshift_btn.setCursor(Qt.PointingHandCursor)
        self.timeshift_btn.setToolTip("回到实时（←/→ 15 秒）")
        self.timeshift_btn.clicked.connect(lambda: self.set_live_timeshift(0))
        self.timeshift_btn.hide()
        ctrl.addWidget(self.timeshift_btn)

        self.time_lbl = QLabel("00:00 / 00:00", self._ctrl_bar)
        self.time_lbl.setFont(mono_font(9.2))
        self.time_lbl.setProperty("role", "muted")
        ctrl.addWidget(self.time_lbl)

        self.route_pill_btn = QPushButton("线路", self._ctrl_bar)
        self.route_pill_btn.setObjectName("cinemaRoutePillBtn")
        self.route_pill_btn.setProperty("chrome", "tool")
        self.route_pill_btn.setProperty("tier", "ghost")
        self.route_pill_btn.setFixedHeight(28)
        self.route_pill_btn.setMaximumWidth(132)
        self.route_pill_btn.setCursor(Qt.PointingHandCursor)
        self.route_pill_btn.setToolTip("切换播放线路")
        self.route_pill_btn.setAccessibleName("切换播放线路")
        self.route_pill_btn.clicked.connect(self._on_route_pill_clicked)
        ctrl.addWidget(self.route_pill_btn)

        self._live_spacer = QWidget(self._ctrl_bar)
        self._live_spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        ctrl.addWidget(self._live_spacer, 1)

        ctrl.addStretch(1)

        self.mute_btn = QPushButton("", self._ctrl_bar)
        self.mute_btn.setProperty("chrome", "tool")
        self.mute_btn.setProperty("tier", "ghost")
        self.mute_btn.setProperty("iconOnly", True)
        self.mute_btn.setCheckable(True)
        self.mute_btn.setIconSize(QSize(15, 15))
        self.mute_btn.setFixedSize(30, 30)
        self.mute_btn.setCursor(Qt.PointingHandCursor)
        self.mute_btn.setToolTip("静音 / 取消静音 (M)")
        self.mute_btn.setAccessibleName("静音切换")
        self.mute_btn.toggled.connect(self._on_mute_toggled)
        ctrl.addWidget(self.mute_btn)

        self.vol_slider = _ClickJumpSlider(Qt.Horizontal, self._ctrl_bar, tooltip_fmt=lambda v: f"音量 {int(v)}%")
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(85)
        self.vol_slider.setFixedWidth(68)
        self.vol_slider.valueChanged.connect(self._on_volume_changed)
        ctrl.addWidget(self.vol_slider)

        self.rate_btn = QPushButton("1x", self._ctrl_bar)
        self.rate_btn.setProperty("chrome", "tool")
        self.rate_btn.setProperty("tier", "ghost")
        self.rate_btn.setFont(mono_font(9.0, bold=True))
        self.rate_btn.setFixedHeight(28)
        self.rate_btn.setCursor(Qt.PointingHandCursor)
        self.rate_btn.setToolTip("倍速（C 切换，长按三倍速）")
        self.rate_btn.setAccessibleName("播放倍速")
        self.rate_btn.clicked.connect(self._cycle_rate)
        ctrl.addWidget(self.rate_btn)

        self.subtitle_btn = QPushButton("", self._ctrl_bar)
        self.subtitle_btn.setObjectName("cinemaSubtitleBtn")
        self.subtitle_btn.setProperty("chrome", "tool")
        self.subtitle_btn.setProperty("tier", "ghost")
        self.subtitle_btn.setProperty("iconOnly", True)
        self.subtitle_btn.setIconSize(QSize(15, 15))
        self.subtitle_btn.setFixedSize(30, 30)
        self.subtitle_btn.setCursor(Qt.PointingHandCursor)
        self.subtitle_btn.setToolTip("字幕与音轨")
        self.subtitle_btn.setAccessibleName("字幕与音轨")
        self.subtitle_btn.clicked.connect(self._open_subtitle_quick_menu)
        ctrl.addWidget(self.subtitle_btn)

        self.settings_btn = QPushButton("", self._ctrl_bar)
        self.settings_btn.setProperty("chrome", "tool")
        self.settings_btn.setProperty("tier", "ghost")
        self.settings_btn.setProperty("iconOnly", True)
        self.settings_btn.setIconSize(QSize(15, 15))
        self.settings_btn.setFixedSize(30, 30)
        self.settings_btn.setCursor(Qt.PointingHandCursor)
        self.settings_btn.setToolTip("播放设置与工具")
        self.settings_btn.setAccessibleName("播放设置与工具")
        self.settings_btn.clicked.connect(self._open_player_settings_menu)
        ctrl.addWidget(self.settings_btn)

        self.widescreen_btn = QPushButton("宽屏", self._ctrl_bar)
        self.widescreen_btn.setProperty("chrome", "tool")
        self.widescreen_btn.setProperty("tier", "ghost")
        self.widescreen_btn.setCheckable(True)
        self.widescreen_btn.setFixedHeight(28)
        self.widescreen_btn.setCursor(Qt.PointingHandCursor)
        self.widescreen_btn.setToolTip("展开或收起选集栏")
        self.widescreen_btn.toggled.connect(self._on_widescreen_toggled)
        ctrl.addWidget(self.widescreen_btn)

        self.record_btn = QPushButton("录制", self._ctrl_bar)
        self.record_btn.setProperty("chrome", "tool")
        self.record_btn.setProperty("tier", "ghost")
        self.record_btn.setFixedHeight(28)
        self.record_btn.setCursor(Qt.PointingHandCursor)
        self.record_btn.setToolTip("录制 MP4 并保存到作品库")
        self.record_btn.clicked.connect(self.toggle_recording)
        ctrl.addWidget(self.record_btn)

        self.pip_btn = QPushButton("", self._ctrl_bar)
        self.pip_btn.setProperty("chrome", "tool")
        self.pip_btn.setProperty("tier", "ghost")
        self.pip_btn.setProperty("iconOnly", True)
        self.pip_btn.setIconSize(QSize(15, 15))
        self.pip_btn.setFixedSize(30, 30)
        self.pip_btn.setCursor(Qt.PointingHandCursor)
        self.pip_btn.setToolTip("小窗（Alt+P）")
        self.pip_btn.setAccessibleName("小窗播放")
        self.pip_btn.clicked.connect(self.pip_requested.emit)
        ctrl.addWidget(self.pip_btn)

        self.fs_btn = QPushButton("全屏", self._ctrl_bar)
        self.fs_btn.setProperty("chrome", "tool")
        self.fs_btn.setProperty("tier", "ghost")
        self.fs_btn.setIconSize(QSize(14, 14))
        self.fs_btn.setFixedHeight(28)
        self.fs_btn.setCursor(Qt.PointingHandCursor)
        self.fs_btn.setToolTip("全屏（F／双击，Esc 退出）")
        self.fs_btn.setAccessibleName("全屏切换")
        self.fs_btn.clicked.connect(self.toggle_fullscreen)
        ctrl.addWidget(self.fs_btn)

        self._ctrl_lay.addLayout(ctrl)
        self._root_lay.addWidget(self._ctrl_bar)

        # Debounce volume persistence timer
        self._vol_save_timer = QTimer(self)
        self._vol_save_timer.setSingleShot(True)
        self._vol_save_timer.setInterval(450)
        self._vol_save_timer.timeout.connect(self._emit_prefs)

        # Floating click-through OSD, scrub timecode pill & monochrome subtitle overlays
        self._osd = _FloatingOSD(self)
        self._subtitle_overlay = _SubtitleOverlay(self)
        self._scrub_bubble = QLabel("", self)
        self._scrub_bubble.setObjectName("cinemaScrubBubble")
        self._scrub_bubble.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._scrub_bubble.setAttribute(Qt.WA_StyledBackground, True)
        self._scrub_bubble.setFocusPolicy(Qt.NoFocus)
        self._scrub_bubble.setAlignment(Qt.AlignCenter)
        self._scrub_bubble.setTextFormat(Qt.PlainText)
        self._scrub_bubble.setFont(mono_font(8.8, bold=True))
        self._scrub_bubble.hide()
        self._scrub_bubble_popup = _FloatingScrubPopup(self)

        # Timers
        self._save_timer = QTimer(self)
        self._save_timer.setInterval(5000)
        self._save_timer.timeout.connect(self._emit_progress)

        self._load_watchdog = QTimer(self)
        self._load_watchdog.setSingleShot(True)
        self._load_watchdog.setInterval(12_000)
        self._load_watchdog.timeout.connect(self._on_load_timeout)

        # Non-paused buffering stall failover timer (configurable via stall_failover_ms, default 4500ms)
        self._buffer_stall_timer = QTimer(self)
        self._buffer_stall_timer.setSingleShot(True)
        self._buffer_stall_timer.setInterval(self._stall_failover_ms)
        self._buffer_stall_timer.timeout.connect(self._on_buffer_stall_timeout)

        # Mid-playback stall recovery watchdog (adaptive interval based on stall_failover_ms)
        self._stall_timer = QTimer(self)
        self._stall_timer.setInterval(self._vod_stall_poll_interval_ms())
        self._stall_timer.timeout.connect(self._check_mid_playback_stall)

        # Auto-hide chrome timer in fullscreen mode (hover-safe, 2600ms idle hide)
        self._fs_hide_timer = QTimer(self)
        self._fs_hide_timer.setSingleShot(True)
        self._fs_hide_timer.setInterval(2600)
        self._fs_hide_timer.timeout.connect(self._hide_fullscreen_chrome)

        # Hold-Right temporary fast-forward timer (280ms threshold prevents premature auto-repeat)
        self._boost_hold_timer = QTimer(self)
        self._boost_hold_timer.setSingleShot(True)
        self._boost_hold_timer.setInterval(280)
        self._boost_hold_timer.timeout.connect(self._begin_temp_boost)

        # 90ms-throttled live drag preview timer for local files and buffered seek ranges
        self._drag_preview_timer = QTimer(self)
        self._drag_preview_timer.setSingleShot(True)
        self._drag_preview_timer.setInterval(90)
        self._drag_preview_timer.timeout.connect(self._flush_drag_preview)

        # 180ms single-click debounce timer (cancelled on double-click so fullscreen never glitches)
        self._click_debounce_timer = QTimer(self)
        self._click_debounce_timer.setSingleShot(True)
        self._click_debounce_timer.setInterval(180)
        self._click_debounce_timer.timeout.connect(self._on_stage_single_click_commit)

        # 5s cancellable auto-next countdown timer (ticks 5..1 seconds without mutating global _auto_next)
        self._next_countdown_timer = QTimer(self)
        self._next_countdown_timer.setInterval(1000)
        self._next_countdown_timer.timeout.connect(self._on_next_countdown_tick)

        # 350ms debounced audio-sync remux batch timer for Ctrl+[/]/\ -itsoffset adjustments
        self._audio_sync_timer = QTimer(self)
        self._audio_sync_timer.setSingleShot(True)
        self._audio_sync_timer.setInterval(AUDIO_SYNC_DEBOUNCE_MS)
        self._audio_sync_timer.timeout.connect(self._apply_pending_audio_offset_remux)

        # Theater Pro Toolkit (sleep timer, A-B loop, bookmarks, frame stepping, rotation/mirror)
        self._sleep_timer = SleepTimer(self._on_sleep_timer_fired, self)
        self._ab_loop = AbLoop(self._ab_seek_to_ms, self)
        self._bookmarks = BookmarkList(self)
        self._frame_stepper = FrameStepper(lambda: self)
        self._frame_transform = FrameTransform(lambda: self, self)
        self._bookmarks.changed.connect(self._on_bookmarks_changed)
        self._bookmarks.io_error.connect(self._on_bookmarks_io_error)
        self._frame_transform.transform_changed.connect(self._on_frame_transform_changed)
        self._intro_outro.changed.connect(self._on_intro_outro_memory_changed)
        self.next_episode_prefetched.connect(self._on_prefetch_ready_ui, Qt.QueuedConnection)

        self._setup_shortcuts()
        for child_ctrl in (
            self._top_bar,
            self._ctrl_bar,
            self._stage_stack,
            self.seek_slider,
            self.vol_slider,
            self.play_btn,
            self.next_ep_btn,
            self.prev_channel_btn,
            self.channel_list_btn,
            self.next_channel_btn,
            self.timeshift_btn,
            self.route_pill_btn,
            self.rate_btn,
            self.mute_btn,
            self.subtitle_btn,
            self.settings_btn,
            self.widescreen_btn,
            self.record_btn,
            self.pip_btn,
            self.fs_btn,
            self.top_back_btn,
            self.fs_drawer_btn,
            self._next_banner,
            self._next_banner_go_btn,
            self._next_banner_cancel_btn,
            self._dlna_banner,
            self._error_retry_btn,
            self._error_search_alt_btn,
            self._error_search_4k_btn,
            self._error_ext_btn,
            self._error_list_btn,
        ):
            child_ctrl.installEventFilter(self)
        self._theme_bound = True
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self.set_live_mode(self._live_mode)

    def _setup_shortcuts(self) -> None:
        def _guard(fn):
            def _run():
                if not self.isVisible():
                    return
                if _is_text_entry_widget(QApplication.focusWidget()):
                    return
                fn()
            return _run

        for seq, fn in (
            (Qt.Key_Space, self.toggle_play),
            ("Shift+Left", lambda: self.seek_relative(-3_000)),
            ("Shift+Right", lambda: self.seek_relative(3_000)),
            (Qt.Key_Up, lambda: self._step_volume(5)),
            (Qt.Key_Down, lambda: self._step_volume(-5)),
            (Qt.Key_F, self.toggle_fullscreen),
            ("Alt+P", self.pip_requested.emit),
            (Qt.Key_PageUp, self._request_previous_channel),
            (Qt.Key_PageDown, self._request_next_channel),
            (Qt.Key_M, self._on_m_hotkey),
            ("Shift+M", lambda: self.mute_btn.toggle()),
            (Qt.Key_A, self._cycle_aspect),
            (Qt.Key_B, self.add_bookmark),
            (Qt.Key_N, self._request_next_channel),
            (Qt.Key_P, self._request_previous_channel),
            (Qt.Key_S, self.capture_screenshot),
            (Qt.Key_I, self._toggle_tech_hud),
            (Qt.Key_X, lambda: self._step_rate(-1)),
            (Qt.Key_C, lambda: self._step_rate(1)),
            (Qt.Key_Z, self._reset_rate),
            (Qt.Key_BracketLeft, lambda: self.adjust_subtitle_offset(-SUBTITLE_FINE_STEP_MS)),
            (Qt.Key_BracketRight, lambda: self.adjust_subtitle_offset(SUBTITLE_FINE_STEP_MS)),
            ("Shift+[", lambda: self.adjust_subtitle_offset(-SUBTITLE_COARSE_STEP_MS)),
            ("Shift+]", lambda: self.adjust_subtitle_offset(SUBTITLE_COARSE_STEP_MS)),
            (Qt.Key_Backslash, self.reset_subtitle_offset),
            ("Ctrl+[", lambda: self.adjust_audio_offset(-AUDIO_SYNC_STEP_MS)),
            ("Ctrl+]", lambda: self.adjust_audio_offset(AUDIO_SYNC_STEP_MS)),
            ("Ctrl+\\", self.reset_audio_offset),
        ):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(_guard(fn))

    def _on_m_hotkey(self) -> None:
        self.mute_btn.toggle()

    def set_hidden_actions(self, actions: set[str]) -> None:
        """Hide host-inapplicable actions everywhere (menus, buttons, error card, shortcuts).

        Keys: online_subtitle, copy_url, download, retry_sources, episodes, record, widescreen.
        """
        self.hidden_actions = set(actions or ())
        self._apply_hidden_actions()

    def _hides(self, key: str) -> bool:
        return key in self.hidden_actions

    def _apply_hidden_actions(self) -> None:
        vod = not self._live_mode
        self.next_ep_btn.setVisible(vod and not self._hides("episodes"))
        self.route_pill_btn.setVisible(vod and not self._hides("retry_sources"))
        self.subtitle_btn.setVisible(vod)
        self.widescreen_btn.setVisible(vod and not self._is_fullscreen and not self._hides("widescreen"))
        self.record_btn.setVisible(not vod and not self._hides("record"))
        self.fs_drawer_btn.setVisible(self._is_fullscreen and not self._hides("episodes"))
        self._hide_error_actions()

    def _hide_error_actions(self) -> None:
        if not self._hides("retry_sources"):
            return
        for btn in (
            self._error_retry_btn,
            self._error_search_alt_btn,
            self._error_search_4k_btn,
            self._error_list_btn,
        ):
            btn.hide()

    def set_live_mode(self, enabled: bool) -> None:
        self._live_mode = bool(enabled)
        self._last_valid_pos_ms = 0
        self._failover_pending = False
        self._hide_scrub_bubble()
        self._playback_started = False
        self._playback_started_at = 0.0
        self._last_live_pos = -1
        self._last_live_pos_at = 0.0
        self._live_pos_advances = 0
        for widget in (
            self.seek_slider,
            self.time_lbl,
            self.route_pill_btn,
            self.rate_btn,
            self.subtitle_btn,
            self.next_ep_btn,
            self.widescreen_btn,
        ):
            widget.setVisible(not self._live_mode)
        for widget in (self.prev_channel_btn, self.channel_list_btn, self.next_channel_btn, self._live_spacer, self.record_btn):
            widget.setVisible(self._live_mode)
        if not self._live_mode:
            self._live_lines_wrap.hide()
            self._timeshift_offset_sec = 0
            self.timeshift_btn.hide()
        elif self._timeshift_offset_sec <= 0:
            self.timeshift_btn.hide()
        min_h = 220 if self._live_mode else 340
        self._stage_stack.setMinimumHeight(min_h)
        if self._video_viewport is not None and _qt_valid(self._video_viewport):
            self._video_viewport.setMinimumHeight(min_h)
        elif self._video_widget is not None and _qt_valid(self._video_widget):
            self._video_widget.setMinimumHeight(min_h)
        self.mute_btn.setToolTip("静音 / 取消静音 (M)")
        if self._live_mode:
            self._cancel_next_countdown(suppress_episode=False, announce=False)
            self._next_banner.hide()
            self.seek_slider.set_bookmarks(())
            self.fs_drawer_btn.setText("频道列表")
            self.fs_drawer_btn.setToolTip("展开或收起频道列表")
            self.settings_btn.setToolTip("播放设置与工具")
            self.now_lbl.setText(self._live_channel_title)
            if not self.is_playing():
                self.state_badge.setText(self._live_channel_status or "LIVE")
            self._placeholder.setText("选择频道开始播放")
        else:
            self.fs_drawer_btn.setText("选集与线路")
            self.fs_drawer_btn.setToolTip("展开或收起选集与线路")
            self.settings_btn.setToolTip("播放设置与工具")
            self.now_lbl.setText("未选择影片")
            self.state_badge.setText("就绪")
            self._placeholder.setText("从「影视发现」选择影片")
        self._refresh_error_card_text()
        if self.hidden_actions:
            self._apply_hidden_actions()
        if self._is_fullscreen:
            self._position_fullscreen_overlays()

    def is_live_mode(self) -> bool:
        return self._live_mode

    @property
    def timeshift_offset_sec(self) -> int:
        return self._timeshift_offset_sec

    def _on_left_hotkey(self) -> None:
        if self._live_mode:
            self.step_live_timeshift(15)
        else:
            self.seek_relative(-_SEEK_STEP_MS)

    def _on_right_hotkey(self) -> None:
        if self._live_mode:
            self.step_live_timeshift(-15)
        else:
            self.seek_relative(_SEEK_STEP_MS)

    def _build_timeshift_url(self, base_url: str, offset_sec: int) -> str:
        sp = urlsplit(str(base_url or ""))
        pairs = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True) if k != "timeshift"]
        if offset_sec > 0:
            pairs.append(("timeshift", str(int(offset_sec))))
        return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(pairs), sp.fragment))

    def step_live_timeshift(self, delta_back_sec: int) -> int:
        """Step live timeshift backwards (+15s) or forward toward live (-15s), clamped to 0..180s."""
        if not self._live_mode or not (self._base_live_proxy_url or self._cur_proxy_url):
            return 0
        target = self._timeshift_offset_sec + int(delta_back_sec)
        if target < 15:
            target = 0
        else:
            target = min(180, target)
        return self.set_live_timeshift(target)

    def set_live_timeshift(self, offset_sec: int) -> int:
        """Switch live playback between real-time edge (0s) and RAM ring-buffer timeshift (15..180s)."""
        if not self._live_mode:
            self._timeshift_offset_sec = 0
            self.timeshift_btn.hide()
            return 0
        clamped = 0 if int(offset_sec) < 15 else max(15, min(180, int(offset_sec)))
        base_u = self._base_live_proxy_url or self._cur_proxy_url
        if not base_u:
            self._timeshift_offset_sec = 0
            self.timeshift_btn.hide()
            return 0
        if clamped == self._timeshift_offset_sec:
            return clamped
        self._timeshift_offset_sec = clamped
        if clamped > 0:
            m, s = divmod(clamped, 60)
            self.timeshift_btn.setText(f"时移回看 -{m:02d}:{s:02d} · 回到实时")
            self.timeshift_btn.show()
            self.show_osd(f"时移回看 -{m:02d}:{s:02d}")
        else:
            self.timeshift_btn.hide()
            self.show_osd("已回到实时直播")
        target_u = self._build_timeshift_url(base_u, clamped)
        self._cur_proxy_url = target_u
        if self._mp is not None:
            abort_fn = getattr(self._proxy, "abort_stream_sockets", None)
            if callable(abort_fn):
                try:
                    abort_fn(base_u, cancel_stream=False)
                except TypeError:
                    try:
                        abort_fn(base_u)
                    except Exception as exc:
                        _diag_log("E_LIVE_TIMESHIFT_ABORT", exc, warn=False)
                except Exception as exc:
                    _diag_log("E_LIVE_TIMESHIFT_ABORT", exc, warn=False)
            try:
                self._mp.stop()
                self._mp.setSource(QUrl(target_u))
                self._mp.play()
            except Exception as exc:
                self._last_diag_code = "E_LIVE_TIMESHIFT_SEEK"
                _diag_log("E_LIVE_TIMESHIFT_SEEK", exc)
                self.show_osd("时移切换失败")
                self.status_message.emit(f"时移切换失败（E_LIVE_TIMESHIFT_SEEK）：{exc}")
        return clamped

    def set_live_proxy(self, proxy_url: str | None) -> None:
        """Opt-in egress proxy for live channels (from user settings, never channel data).

        Public-target SSRF validation stays on: the proxy session re-checks every hop.
        """
        self._live_proxy = str(proxy_url).strip() or None if proxy_url else None

    def set_live_channel(self, title: str, status: str = "LIVE") -> None:
        self._live_channel_title = str(title or "").strip() or "直播频道"
        self._live_channel_status = str(status or "").strip() or "LIVE"
        if self._live_mode:
            self.now_lbl.setText(self._live_channel_title)
            self.state_badge.setText(self._live_channel_status)
            if hasattr(self, "_radio_title_lbl"):
                self._radio_title_lbl.setText(self._live_channel_title)

    def set_live_audio_stage(self, enabled: bool, subtitle: str = "") -> None:
        """Hint that the active live channel is an audio-only / radio stream."""
        self._live_audio_stage_hint = bool(enabled)
        self._live_audio_subtitle = str(subtitle or "").strip()
        if not hasattr(self, "_radio_stage_card"):
            return
        if self._live_audio_stage_hint:
            self._radio_badge_lbl.setText("LIVE RADIO · 正在连接…")
            self._radio_title_lbl.setText(self._live_channel_title or "直播电台")
            self._radio_sub_lbl.setText(self._live_audio_subtitle)
            self._radio_sub_lbl.setVisible(bool(self._live_audio_subtitle))
            self._radio_tech_lbl.setText("")
            self._radio_tech_lbl.hide()
            self._stage_stack.setCurrentWidget(self._radio_stage_card)
        elif self._stage_stack.currentWidget() is self._radio_stage_card and (
            self._video_viewport is not None or self._video_widget is not None
        ):
            self._show_video_stage()

    def is_actively_loading_or_buffering(self) -> bool:
        """Return True if a live stream is genuinely making network/decode progress.

        Used by LiveHubPage's failover watchdog so healthy slow-buffering radio/TV
        streams or an active FFmpeg remux fallback aren't prematurely aborted at 3.5s.
        """
        if self._shut or self._user_paused_or_stopped:
            return False
        if self._remux_retried:
            return True
        if self._mp is not None and _qt_valid(self._mp):
            try:
                from PySide6.QtMultimedia import QMediaPlayer as _QMP

                status = self._mp.mediaStatus()
                if status in (
                    _QMP.MediaStatus.LoadedMedia,
                    _QMP.MediaStatus.BufferingMedia,
                    _QMP.MediaStatus.BufferedMedia,
                ):
                    return True
            except Exception as exc:
                _diag_log("E_LIVE_STATUS_QUERY", exc, warn=False)
        if self._cur_proxy_url and hasattr(self._proxy, "has_recent_stream_activity"):
            try:
                if self._proxy.has_recent_stream_activity(self._cur_proxy_url, max_age_sec=4.5):
                    return True
            except Exception as exc:
                _diag_log("E_LIVE_ACTIVITY_QUERY", exc, warn=False)
        return False

    def set_live_lines(self, lines: list[tuple[str, str]], active_key: str = "") -> None:
        """Display compact multi-line pills (e.g. 线路1 / 线路2 / 线路3) in the top bar."""
        while self._live_lines_lay.count():
            it = self._live_lines_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        if not self._live_mode or len(lines) < 2:
            self._live_lines_wrap.hide()
            return
        for key, label in lines[:5]:
            btn = QPushButton(label, self._live_lines_wrap)
            btn.setProperty("pill", True)
            btn.setProperty("tier", "primary" if key == active_key else "ghost")
            btn.setFixedHeight(22)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet("padding: 0px 8px; font-size: 11px;")
            btn.clicked.connect(lambda _c=False, k=key: self.live_line_selected.emit(k))
            self._live_lines_lay.addWidget(btn)
        self._live_lines_wrap.show()

    def video_sink(self):
        if self._mp is not None and _qt_valid(self._mp) and hasattr(self._mp, "videoSink"):
            try:
                return self._mp.videoSink()
            except Exception as exc:
                _diag_log("E_VIDEO_SINK", exc, warn=False)
                return None
        return None

    def is_recording(self) -> bool:
        return self._recorder is not None and self._recorder.active

    def _tick_recording_label(self) -> None:
        if not self.is_recording():
            self._record_timer.stop()
            self.record_btn.setText("录制")
            return
        secs = int(self._recorder.elapsed_seconds)
        self.record_btn.setText(f"■ {secs // 60:02d}:{secs % 60:02d}")

    def toggle_recording(self) -> bool:
        if self.is_recording():
            self.stop_recording()
            return False
        if not self._cur_proxy_url or self._cur_item is None:
            self.show_osd("播放频道后才能录制")
            return False
        from ...core.live_ffmpeg_bridge import LiveMP4Recorder, make_live_recording_path

        out_dir = ""
        if self._host is not None and hasattr(self._host, "s"):
            out_dir = str(getattr(self._host.s, "out_dir", "") or "")
        out_path = make_live_recording_path(out_dir, self._cur_item.title)
        try:
            rec = LiveMP4Recorder(self._cur_proxy_url, out_path)
            rec.start()
        except Exception as exc:
            self.show_osd(f"无法启动录制：{exc}")
            self.status_message.emit(f"直播录制启动失败：{exc}")
            return False
        self._recorder = rec
        self._record_timer.start()
        self.record_btn.setText("■ 00:00")
        self.show_osd(f"开始录制「{self._cur_item.title}」")
        self.status_message.emit(f"正在录制「{self._cur_item.title}」→ {out_path.name}")
        self.record_toggled.emit(True)
        return True

    def stop_recording(self) -> str:
        rec = self._recorder
        self._recorder = None
        self._record_timer.stop()
        self.record_btn.setText("录制")
        if rec is None:
            return ""
        path, size, dur = rec.stop()
        self.record_toggled.emit(False)
        if size > 0:
            mb = size / (1024 * 1024)
            msg = f"录制已保存：{path.name}（{mb:.1f} MB · {int(dur)}s）"
            self.show_osd(f"已保存：{path.name}", duration_ms=2200)
            self.status_message.emit(msg)
            return str(path)
        self.status_message.emit("录制已停止（时长过短，未生成文件）")
        return ""

    def _request_previous_channel(self) -> None:
        if self._live_mode:
            self.previous_channel_requested.emit()
        elif not self._hides("episodes"):
            self.prev_episode_requested.emit()

    def _request_next_channel(self) -> None:
        if self._live_mode:
            self.next_channel_requested.emit()
        elif not self._hides("episodes"):
            self.next_episode_requested.emit()

    def _mp_has_audio(self) -> bool:
        mp = self._mp
        if mp is None or not _qt_valid(mp):
            return False
        fn = getattr(mp, "hasAudio", None)
        if not callable(fn):
            return False
        try:
            return bool(fn())
        except Exception:
            return False

    def _mark_live_playback_started(self) -> None:
        if not self._live_mode or not self._accept_live_callbacks or not self.is_playing():
            return
        if self._playback_started:
            self.state_badge.setText("播放中")
            if self._live_audio_stage_hint and hasattr(self, "_radio_badge_lbl"):
                self._radio_badge_lbl.setText("LIVE RADIO · 正在收听")
            return
        self._playback_started = True
        self._playback_started_at = time.monotonic()
        self._stall_since = self._playback_started_at
        self._last_stall_pos = self.current_position_ms()
        self._load_watchdog.stop()
        self.state_badge.setText("播放中")
        has_video = bool(self._mp is not None and _qt_valid(self._mp) and self._mp.hasVideo())
        has_audio = self._mp_has_audio()
        if hasattr(self, "_radio_stage_card") and (self._live_audio_stage_hint or (has_audio and not has_video)):
            self._radio_badge_lbl.setText("LIVE RADIO · 正在收听")
            self._stage_stack.setCurrentWidget(self._radio_stage_card)
        elif has_video and (self._video_viewport is not None or self._video_widget is not None):
            self._show_video_stage()
        self._refresh_media_info()
        self._sync_player_media_focus()
        self.playback_started.emit()
        self.live_playback_started.emit(self._playback_generation)

    def _refresh_error_card_text(self) -> None:
        if self._live_mode:
            self._error_title_lbl.setText("当前频道暂时无法连接")
            self._error_desc_lbl.setText("可重试、换频道或用外置播放器")
            self._error_retry_btn.setText("重试")
            self._error_retry_btn.setVisible(True)
            self._error_search_alt_btn.setVisible(False)
            self._error_search_4k_btn.setVisible(False)
            self._error_ext_btn.setVisible(True)
            self._error_list_btn.setText("频道列表")
        else:
            self._error_title_lbl.setText("当前线路暂时无法连接")
            self._error_desc_lbl.setText("已尝试换源，可重搜或用外置播放器")
            self._error_retry_btn.setText("换源重搜")
            self._error_retry_btn.setVisible(True)
            self._error_search_alt_btn.setVisible(False)
            self._error_search_4k_btn.setVisible(True)
            self._error_ext_btn.setVisible(True)
            self._error_list_btn.setText("返回海报墙")

    def _on_error_retry_requested(self) -> None:
        if self._live_mode and self._cur_item and self._cur_route and self._cur_episode:
            self._mid_retries = 0
            self.play_episode(
                self._cur_item,
                self._cur_route,
                self._cur_episode,
                headers=self._cur_headers,
                _is_retry=True,
            )
        else:
            self.retry_other_source_requested.emit()

    def _on_top_back_clicked(self) -> None:
        if self._is_fullscreen:
            self.exit_fullscreen()
        self.back_to_discover_requested.emit()

    def _cancel_proxy_stream(self, proxy_url: str = "") -> None:
        if self._proxy is None:
            return
        url = str(proxy_url or "").strip()
        if url:
            self._unpin_proxy_stream(url)
        cancel_fn = getattr(self._proxy, "cancel_stream", None)
        if callable(cancel_fn):
            try:
                cancel_fn(url)
            except Exception as exc:
                _diag_log("E_PROXY_CANCEL", exc, warn=False)

    def _pin_proxy_stream(self, proxy_url: str) -> None:
        if self._proxy is None:
            return
        url = str(proxy_url or "").strip()
        if not url or not url.startswith("http://127.0.0.1:"):
            return
        pin_fn = getattr(self._proxy, "pin_stream", None)
        if callable(pin_fn):
            try:
                pin_fn(url)
                self._pinned_proxy_url = url
            except Exception as exc:
                _diag_log("E_PROXY_PIN", exc, warn=False)

    def _unpin_proxy_stream(self, proxy_url: str = "") -> None:
        if self._proxy is None:
            return
        url = str(proxy_url or self._pinned_proxy_url or "").strip()
        if not url:
            return
        if url == self._pinned_proxy_url:
            self._pinned_proxy_url = ""
        unpin_fn = getattr(self._proxy, "unpin_stream", None)
        if callable(unpin_fn):
            try:
                unpin_fn(url)
            except Exception as exc:
                _diag_log("E_PROXY_UNPIN", exc, warn=False)

    # ------------------------------------------------------------------ Theater Pro Toolkit
    def _has_db_player_window_ancestor(self) -> bool:
        p = self.parentWidget()
        while p is not None:
            if p.objectName() == "dbPlayerWindow":
                return True
            p = p.parentWidget()
        return False

    def set_sleep_timer(self, value: float | int | str) -> str:
        """Configure sleep timer: 0/'off' to disable, minutes (15/30/60/90), or 'end' (stop after episode)."""
        if self._shut:
            return "off"
        val: float | str
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("", "0", "off", "none", "false"):
                val = 0
            elif low == "end":
                val = "end"
            else:
                try:
                    val = float(low)
                except ValueError:
                    val = 0
        else:
            val = float(value or 0)
        self._sleep_timer.set(val)
        mode = self._sleep_timer.mode
        if mode == "end":
            self._next_banner.hide()
            self.cancel_next_episode_prefetch(reset_emitted=True)
            self.show_osd("定时休眠：播完本集自动停播")
            self.status_message.emit("定时休眠已设为：播完本集自动停播")
        elif mode == "timer":
            mins = max(1, int(round(self._sleep_timer.remaining() / 60.0)))
            self.show_osd(f"定时休眠：{mins} 分钟后自动停播")
            self.status_message.emit(f"定时休眠已开启：{mins} 分钟后自动暂停")
        else:
            self.show_osd("定时休眠：已关闭")
        return mode

    def consume_sleep_end_stop(self) -> bool:
        """Consume end-of-episode sleep timer if armed; True suppresses auto-next advance."""
        return bool(self._sleep_timer.notify_finished())

    def _on_sleep_timer_fired(self) -> None:
        self._next_banner.hide()
        self.pause_if_playing()
        if self._dlna_device is not None:
            self.stop_dlna_cast(resume_local=False)
        self.show_osd("定时休眠已触发，已自动停播", duration_ms=2200)
        self.status_message.emit("定时休眠已触发，已自动暂停播放")

    def set_video_rotation(self, degrees: int) -> int:
        deg = int(degrees) % 360
        if deg not in (0, 90, 180, 270):
            deg = (round(deg / 90) * 90) % 360
        self._frame_transform._set(deg, self._frame_transform.mirrored)
        return self._frame_transform.rotation

    def toggle_video_mirror(self) -> bool:
        return bool(self._frame_transform.toggle_mirror())

    def reset_video_transform(self) -> None:
        self._frame_transform.reset()

    def _on_frame_transform_changed(self, rotation: int, mirrored: bool) -> None:
        if rotation == 0 and not mirrored:
            self.show_osd("画面变换：已恢复正常")
        else:
            parts = []
            if rotation:
                parts.append(f"旋转 {rotation}°")
            if mirrored:
                parts.append("水平镜像")
            self.show_osd("画面变换：" + " · ".join(parts))

    def _ab_seek_to_ms(self, target_ms: int) -> None:
        if self._live_mode or self._mp is None:
            return
        clamped = max(0, min(self._dur_ms, int(target_ms))) if self._dur_ms > 0 else max(0, int(target_ms))
        self._last_valid_pos_ms = clamped
        self._seek_hold_target_ms = clamped
        self._seek_hold_until = time.monotonic() + 1.8
        self._last_stall_pos = clamped
        self._stall_since = time.monotonic()
        self.seek_slider.blockSignals(True)
        self.seek_slider.setValue(clamped)
        self.seek_slider.blockSignals(False)
        self._set_time_label_ms(clamped)
        try:
            self._mp.setPosition(clamped)
        except Exception as exc:
            self._last_diag_code = "E_AB_SEEK"
            _diag_log("E_AB_SEEK", exc)
            self.status_message.emit(f"A-B 循环回跳失败（E_AB_SEEK）：{exc}")

    def set_ab_point_a(self, pos_ms: int | None = None) -> str:
        if self._live_mode:
            return "none"
        pos = self.current_position_ms() if pos_ms is None else max(0, int(pos_ms))
        if self._ab_loop.state != "none":
            self._ab_loop.clear()
        state = self._ab_loop.mark(pos)
        self.show_osd(f"A-B 循环：已设 A 点 {_fmt_ms(pos)}")
        return state

    def set_ab_point_b(self, pos_ms: int | None = None) -> str:
        if self._live_mode:
            return "none"
        pos = self.current_position_ms() if pos_ms is None else max(0, int(pos_ms))
        a, _b = self._ab_loop.points
        if a is None:
            self._ab_loop.mark(0)
            a = 0
        elif self._ab_loop.state == "ab":
            self._ab_loop.clear()
            self._ab_loop.mark(a)
        state = self._ab_loop.mark(pos)
        if state == "ab":
            pa, pb = self._ab_loop.points
            self.show_osd(f"A-B 循环：{_fmt_ms(pa or 0)} → {_fmt_ms(pb or 0)}")
        else:
            self.show_osd("B 点需与 A 点间隔至少 0.5 秒")
        return state

    def clear_ab_loop(self) -> None:
        self._ab_loop.clear()
        self.show_osd("已清除 A-B 循环")

    def toggle_ab_loop(self, pos_ms: int | None = None) -> str:
        if self._live_mode:
            return "none"
        pos = self.current_position_ms() if pos_ms is None else max(0, int(pos_ms))
        state = self._ab_loop.mark(pos)
        if state == "a":
            self.show_osd(f"A-B 循环：已设 A 点 {_fmt_ms(pos)}")
        elif state == "ab":
            pa, pb = self._ab_loop.points
            self.show_osd(f"A-B 循环：{_fmt_ms(pa or 0)} → {_fmt_ms(pb or 0)}")
        else:
            self.show_osd("已清除 A-B 循环")
        return state

    def step_frame(self, direction: int = 1) -> int:
        if self._live_mode or self._shut:
            return -1
        pos = self._frame_stepper.step(direction)
        if pos >= 0:
            self._user_paused_or_stopped = True
            self._disarm_playback_watchdogs()
            self._last_valid_pos_ms = pos
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(pos)
            self.seek_slider.blockSignals(False)
            self._set_time_label_ms(pos)
            self._refresh_icons()
            self.show_osd(f"逐帧{'前进' if direction >= 0 else '后退'} · {_fmt_ms(pos)}", duration_ms=900)
        return pos

    def _current_bookmark_key(self) -> str:
        if self._live_mode:
            return ""
        if self._cur_item is not None:
            ep_idx = getattr(self._cur_episode, "index", 0) if self._cur_episode is not None else 0
            return sanitize_storage_key(f"{self._cur_item.key}:ep{ep_idx}", fallback_prefix="cinema")
        if self._dur_ms > 0 or self._cur_proxy_url or self._mp is not None:
            return "cinema:current"
        return ""

    def add_bookmark(self, pos_ms: int | None = None) -> bool:
        if self._live_mode or self._shut:
            return False
        key = self._current_bookmark_key()
        if not key:
            return False
        pos = self.current_position_ms() if pos_ms is None else max(0, int(pos_ms))
        ok = self._bookmarks.add(key, pos)
        if ok:
            self.show_osd(f"已添加进度书签：{_fmt_ms(pos)}")
        else:
            self.show_osd("当前位置附近已有书签")
        return ok

    def list_bookmarks(self) -> list[int]:
        key = self._current_bookmark_key()
        return self._bookmarks.list(key) if key else []

    def remove_bookmark(self, ms: int) -> bool:
        key = self._current_bookmark_key()
        return bool(self._bookmarks.remove(key, ms)) if key else False

    def clear_bookmarks(self) -> None:
        key = self._current_bookmark_key()
        if not key:
            return
        for ms in list(self._bookmarks.list(key)):
            self._bookmarks.remove(key, ms)
        self._sync_slider_bookmarks()
        self.show_osd("已清空本集书签")

    def _on_bookmarks_changed(self, _key: str = "") -> None:
        if self._shut or not _qt_valid(self):
            return
        self._sync_slider_bookmarks()

    def _on_bookmarks_io_error(self, code: str, detail: str) -> None:
        if self._shut or not _qt_valid(self):
            return
        self._last_diag_code = str(code or "E_BOOKMARKS_SAVE")
        self.status_message.emit(f"书签存取失败（{self._last_diag_code}）：{detail}")

    def export_bookmarks(self, dest_path: Path | str) -> str:
        """Atomically export current item's bookmarks (or all bookmarks) without overwriting existing files."""
        if self._shut or not _qt_valid(self):
            return ""
        key = self._current_bookmark_key() or None
        try:
            out_path = self._bookmarks.export_json(dest_path, key=key, allow_overwrite=False)
        except Exception as exc:
            self._last_diag_code = "E_BOOKMARK_EXPORT"
            _diag_log("E_BOOKMARK_EXPORT", exc)
            self.show_osd("导出书签失败")
            self.status_message.emit(f"导出书签失败（E_BOOKMARK_EXPORT）：{exc}")
            return ""
        self.show_osd(f"已导出书签：{out_path.name}", duration_ms=1800)
        self.status_message.emit(f"书签已导出：{out_path}")
        return str(out_path)

    def _sync_slider_bookmarks(self) -> None:
        if self._live_mode:
            self.seek_slider.set_bookmarks(())
            return
        self.seek_slider.set_bookmarks(self.list_bookmarks())

    # ------------------------------------------------------------------ DLNA / UPnP Smart-TV Casting
    def is_dlna_casting(self) -> bool:
        return self._dlna_device is not None

    def active_dlna_device(self) -> dlna_cast.DlnaDevice | None:
        return self._dlna_device

    def _cleanup_dlna_workers(self) -> None:
        for wk in list(self._dlna_workers):
            try:
                wk.cancel()
                disconnect_all(wk.done)
                release(wk)
            except Exception as exc:
                _diag_log("E_DLNA_CLEANUP", exc, warn=False)
        self._dlna_workers.clear()

    def _update_dlna_banner(self) -> None:
        dev = self._dlna_device
        if dev is None:
            self._dlna_banner.hide()
            return
        self._dlna_banner.setText(f"正在投屏至 {dev.friendly_name} · 点击切回本机播放")
        self._dlna_banner.show()

    def _validate_dlna_media_url(self, raw_url: str) -> str:
        from ...core import dlna_cast, live_catalog

        cleaned = dlna_cast.validate_media_url(raw_url)
        live_catalog.validate_public_http_url(cleaned, resolve_dns=False)
        return cleaned

    def cast_to_dlna_device(
        self,
        device: dlna_cast.DlnaDevice,
        raw_url: str = "",
        title: str = "",
    ) -> bool:
        """Validate the raw upstream public HTTP(S) URL and push it to ``device`` off-thread."""
        if self._shut or device is None:
            return False
        from ...core import dlna_cast

        target_url = str(raw_url or self._cur_raw_url or "").strip()
        cast_title = str(
            title or self._cur_cast_title or (self._cur_item.title if self._cur_item is not None else "媒体播放")
        ).strip()
        try:
            safe_url = self._validate_dlna_media_url(target_url)
        except Exception as exc:
            self.show_osd("当前媒体不支持电视投屏（需公网 HTTP/HTTPS 流）", duration_ms=2000)
            self.status_message.emit(f"无法投屏到电视：{exc}")
            return False

        if device.udn:
            self._dlna_last_udn = device.udn
            CinemaPlayerWidget._LAST_DLNA_UDN = device.udn

        self.show_osd(f"正在投屏至 {device.friendly_name}…", duration_ms=1600)
        worker = FnWorker(
            lambda _stop, d=device, u=safe_url, t=cast_title: dlna_cast.cast_media_url(d, u, title=t),
            abandon=True,
        )
        self._dlna_workers.append(worker)

        def _on_cast_done(res: object, err: object, wk: FnWorker = worker, dev: dlna_cast.DlnaDevice = device) -> None:
            disconnect_all(wk.done)
            release(wk)
            if self._shut or not _qt_valid(self):
                return
            if wk in self._dlna_workers:
                self._dlna_workers.remove(wk)
            if err or not res:
                self.show_osd(f"投屏失败：{err or '连接电视失败'}", duration_ms=2200)
                self.status_message.emit(f"DLNA 投屏失败：{err or '未知错误'}")
                return
            self._dlna_device = dev
            self.pause_if_playing()
            self._update_dlna_banner()
            self.show_osd(f"正在投屏至 {dev.friendly_name}", duration_ms=2000)
            self.status_message.emit(f"已投屏至 {dev.friendly_name}：{cast_title}")

        _connect_worker_done(worker, self, _on_cast_done)
        worker.start()
        return True

    def push_current_to_dlna(self, raw_url: str = "", title: str = "") -> bool:
        """Push the current (or newly switched) episode/channel URL to the active DLNA TV."""
        dev = self._dlna_device
        if dev is None:
            return False
        return self.cast_to_dlna_device(dev, raw_url=raw_url or self._cur_raw_url, title=title or self._cur_cast_title)

    def stop_dlna_cast(self, *, resume_local: bool = True) -> None:
        """Send SOAP Stop to the active DLNA TV, dismiss banner, and optionally resume local playback."""
        dev = self._dlna_device
        self._dlna_device = None
        self._update_dlna_banner()
        if dev is not None:
            from ...core import dlna_cast

            worker = FnWorker(lambda _stop, d=dev: dlna_cast.stop_cast(d), abandon=True)
            self._dlna_workers.append(worker)

            def _on_stop_done(_res: object, _err: object, wk: FnWorker = worker) -> None:
                disconnect_all(wk.done)
                release(wk)
                if not self._shut and _qt_valid(self) and wk in self._dlna_workers:
                    self._dlna_workers.remove(wk)

            _connect_worker_done(worker, self, _on_stop_done)
            worker.start()
            self.status_message.emit(f"已停止投屏至 {dev.friendly_name}")
        if resume_local and not self._shut and _qt_valid(self) and self._mp is not None and _qt_valid(self._mp) and not self.is_playing():
            self._user_paused_or_stopped = False
            try:
                self._mp.play()
            except Exception as exc:
                self._last_diag_code = "E_DLNA_RESUME_LOCAL"
                _diag_log("E_DLNA_RESUME_LOCAL", exc)
                self.show_osd("切回本机播放失败")
                self.status_message.emit(f"切回本机播放失败（E_DLNA_RESUME_LOCAL）：{exc}")
                return
            self._sync_player_media_focus()
            self._arm_playback_watchdogs_on_resume()
            self._refresh_icons()
            self.show_osd("已切回本机播放")

    def open_dlna_cast_dialog(self) -> None:
        """Open Pearl-Platinum DLNA / UPnP TV picker dialog with async SSDP discovery & session UDN memory."""
        if not self._cur_raw_url:
            self.show_osd("请先播放影片或直播频道后再投屏")
            self.status_message.emit("当前没有可投屏的媒体流")
            return
        try:
            self._validate_dlna_media_url(self._cur_raw_url)
        except Exception as exc:
            self.show_osd("当前流地址不支持电视投屏（需公网 HTTP/HTTPS 流）", duration_ms=2000)
            self.status_message.emit(f"当前地址无法投屏：{exc}")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("DLNA 电视投屏")
        dlg.resize(460, 340)
        lay = QVBoxLayout(dlg)

        status_lbl = QLabel("正在扫描局域网 DLNA / UPnP 电视设备…", dlg)
        status_lbl.setProperty("role", "muted")
        status_lbl.setWordWrap(True)
        lay.addWidget(status_lbl)

        dev_list = QListWidget(dlg)
        lay.addWidget(dev_list, 1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        rescan_btn = QPushButton("重新扫描", dlg)
        foot.addWidget(rescan_btn)
        foot.addStretch(1)
        close_btn = QPushButton("关闭", dlg)
        close_btn.clicked.connect(dlg.reject)
        cast_btn = QPushButton("投屏到此设备", dlg)
        cast_btn.setEnabled(False)
        foot.addWidget(close_btn)
        foot.addWidget(cast_btn)
        lay.addLayout(foot)

        polish_studio_dialog(dlg, lay, "DLNA 电视投屏", "选择同一局域网内支持 UPnP / DLNA 的电视或机顶盒")
        style_dialog_buttons(primary=(cast_btn,), pill=(rescan_btn,), ghost=(close_btn,))

        devices_ref: list[dlna_cast.DlnaDevice] = []
        scan_slot: list[FnWorker | None] = [None]
        closed_flag = [False]

        def _release_scan() -> None:
            w = scan_slot[0]
            scan_slot[0] = None
            if w is not None:
                w.cancel()
                disconnect_all(w.done)
                release(w)

        def _cleanup(*_args) -> None:
            closed_flag[0] = True
            _release_scan()

        def _on_scan_done(found: object, err: object, wk: FnWorker) -> None:
            if scan_slot[0] is wk:
                scan_slot[0] = None
            disconnect_all(wk.done)
            release(wk)
            if closed_flag[0] or self._shut or not _qt_valid(self) or not _qt_valid(dlg):
                return
            rescan_btn.setEnabled(True)
            if err:
                status_lbl.setText(f"扫描失败：{err}")
                return
            devs = list(found or []) if isinstance(found, (list, tuple)) else []
            devices_ref.clear()
            devices_ref.extend(devs)
            dev_list.clear()
            remembered_udn = self._dlna_last_udn or CinemaPlayerWidget._LAST_DLNA_UDN
            select_row = 0 if devs else -1
            for idx, d in enumerate(devs):
                meta = " · ".join(p for p in (d.host, d.manufacturer, d.model_name) if p)
                label = f"{d.friendly_name}  ({meta})" if meta else d.friendly_name
                dev_list.addItem(QListWidgetItem(label))
                if remembered_udn and d.udn == remembered_udn:
                    select_row = idx
            if select_row >= 0:
                dev_list.setCurrentRow(select_row)
                cast_btn.setEnabled(True)
                status_lbl.setText(f"发现 {len(devs)} 台局域网设备，双击或点击「投屏到此设备」开始播放。")
            else:
                cast_btn.setEnabled(False)
                status_lbl.setText("未发现局域网 DLNA 设备，请确认电视与电脑在同一网络并开启投屏功能，可点击「重新扫描」。")

        def _start_scan() -> None:
            if closed_flag[0]:
                return
            _release_scan()
            rescan_btn.setEnabled(False)
            cast_btn.setEnabled(False)
            status_lbl.setText("正在扫描局域网 DLNA / UPnP 电视设备…")
            from ...core import dlna_cast

            wk = FnWorker(lambda _stop: dlna_cast.discover_dlna_devices(timeout=2.0), abandon=True)
            scan_slot[0] = wk
            _connect_worker_done(wk, dlg, lambda res, err, w=wk: _on_scan_done(res, err, w))
            wk.start()

        def _do_cast() -> None:
            row = dev_list.currentRow()
            if row < 0 or row >= len(devices_ref):
                return
            chosen = devices_ref[row]
            dlg.accept()
            self.cast_to_dlna_device(chosen)

        rescan_btn.clicked.connect(_start_scan)
        cast_btn.clicked.connect(_do_cast)
        dev_list.itemDoubleClicked.connect(lambda _it: _do_cast())
        dev_list.currentRowChanged.connect(lambda row: cast_btn.setEnabled(0 <= row < len(devices_ref)))
        dlg.finished.connect(_cleanup)

        _start_scan()
        try:
            dlg.exec()
        finally:
            _cleanup()
            if _qt_valid(dlg):
                dlg.deleteLater()

    def _populate_pro_tools_menus(self, menu: QMenu) -> None:
        # Sleep timer submenu
        cur_sleep = self._sleep_timer.mode
        if cur_sleep == "end":
            sleep_title = "定时休眠（播完本集停播）"
        elif cur_sleep == "timer":
            mins_left = max(1, int(round(self._sleep_timer.remaining() / 60.0)))
            sleep_title = f"定时休眠（剩余 {mins_left} 分钟）"
        else:
            sleep_title = "定时休眠（关闭）"
        sleep_sub = menu.addMenu(sleep_title)
        sleep_opts: list[tuple[str, float | str]] = [
            ("关闭", 0),
            ("15 分钟", 15),
            ("30 分钟", 30),
            ("60 分钟", 60),
            ("90 分钟", 90),
        ]
        if not self._live_mode:
            sleep_opts.append(("播完本集自动停播", "end"))
        for lbl, val in sleep_opts:
            act = sleep_sub.addAction(lbl)
            act.setCheckable(True)
            if val == 0:
                act.setChecked(cur_sleep == "off")
            elif val == "end":
                act.setChecked(cur_sleep == "end")
            else:
                act.setChecked(
                    cur_sleep == "timer" and abs(self._sleep_timer.remaining() - float(val) * 60.0) <= 60.0
                )
            act.triggered.connect(lambda _c=False, v=val: self.set_sleep_timer(v))

        # Rotation & mirror submenu
        rot = self._frame_transform.rotation
        mir = self._frame_transform.mirrored
        xform_label = (
            f"画面旋转与镜像（{rot}°{' · 镜像' if mir else ''}）"
            if (rot or mir)
            else "画面旋转与镜像"
        )
        xform_sub = menu.addMenu(xform_label)
        for deg in (0, 90, 180, 270):
            act = xform_sub.addAction("0°（正常）" if deg == 0 else f"{deg}°")
            act.setCheckable(True)
            act.setChecked(rot == deg)
            act.triggered.connect(lambda _c=False, d=deg: self.set_video_rotation(d))
        xform_sub.addSeparator()
        act_mir = xform_sub.addAction("水平镜像")
        act_mir.setCheckable(True)
        act_mir.setChecked(mir)
        act_mir.triggered.connect(lambda _c=False: self.toggle_video_mirror())
        xform_sub.addAction("重置画面变换").triggered.connect(self.reset_video_transform)

        if not self._live_mode:
            pa, pb = self._ab_loop.points
            ab_title = (
                f"A-B 片段循环（{_fmt_ms(pa or 0)} → {_fmt_ms(pb or 0)}）"
                if self._ab_loop.state == "ab"
                else (f"A-B 片段循环（A: {_fmt_ms(pa or 0)}）" if self._ab_loop.state == "a" else "A-B 片段循环")
            )
            ab_sub = menu.addMenu(ab_title)
            ab_sub.addAction("设置 A 点").triggered.connect(lambda _c=False: self.set_ab_point_a())
            ab_sub.addAction("设置 B 点").triggered.connect(lambda _c=False: self.set_ab_point_b())
            clr_ab = ab_sub.addAction("清除循环")
            clr_ab.setEnabled(self._ab_loop.state != "none")
            clr_ab.triggered.connect(self.clear_ab_loop)

            marks = self.list_bookmarks()
            bm_sub = menu.addMenu(f"进度书签 ({len(marks)})" if marks else "进度书签 (B)")
            bm_sub.addAction("在当前位置打标 (B)").triggered.connect(lambda _c=False: self.add_bookmark())
            if marks:
                bm_sub.addSeparator()
                for ms in marks[:20]:
                    bm_sub.addAction(f"跳转至 {_fmt_ms(ms)}").triggered.connect(
                        lambda _c=False, t=ms: self._jump_to_ms(t)
                    )
                bm_sub.addSeparator()
                bm_sub.addAction("清空本集书签").triggered.connect(self.clear_bookmarks)

            step_sub = menu.addMenu("逐帧步进 (, / .)")
            step_sub.addAction("后退一帧 (,)").triggered.connect(lambda _c=False: self.step_frame(-1))
            step_sub.addAction("前进一帧 (.)").triggered.connect(lambda _c=False: self.step_frame(1))

    def _populate_dlna_menu_actions(self, menu: QMenu) -> None:
        menu.addAction("DLNA 电视投屏…").triggered.connect(self.open_dlna_cast_dialog)
        act_stop_cast = menu.addAction("停止电视投屏")
        act_stop_cast.setEnabled(self._dlna_device is not None)
        act_stop_cast.triggered.connect(lambda _c=False: self.stop_dlna_cast(resume_local=True))

    def _disarm_playback_watchdogs(self) -> None:
        self._load_watchdog.stop()
        self._buffer_stall_timer.stop()
        self._is_buffering_state = False
        self._stall_timer.stop()
        cancel_cd = getattr(self, "_cancel_next_countdown", None)
        if callable(cancel_cd):
            cancel_cd()
        cd_timer = getattr(self, "_next_countdown_timer", None)
        if cd_timer is not None and hasattr(cd_timer, "stop"):
            cd_timer.stop()

    def _vod_stall_poll_interval_ms(self) -> int:
        return max(25, min(3000, self._stall_failover_ms // 2))

    @property
    def stall_failover_ms(self) -> int:
        return self._stall_failover_ms

    def set_stall_failover_ms(self, ms: int) -> int:
        """Configure stall/load auto-failover timeout in milliseconds (default 4500ms; shortenable in tests)."""
        self._stall_failover_ms = max(50, int(ms))
        self._stall_failover_custom = True
        self._buffer_stall_timer.setInterval(self._stall_failover_ms)
        if not self._live_mode:
            if self._buffer_stall_timer.isActive():
                self._buffer_stall_timer.start(self._stall_failover_ms)
            if self._load_watchdog.isActive():
                self._load_watchdog.start(self._effective_load_timeout_ms())
            if self._stall_timer.isActive():
                self._stall_timer.start(self._vod_stall_poll_interval_ms())
        return self._stall_failover_ms

    def probe_stream_metadata(
        self,
        source: str | Path | None = None,
        *,
        timeout: float = 5.0,
        creationflags: int = 0,
    ) -> dict[str, object]:
        """Headlessly probe active or specified stream metadata via ffprobe/ffmpeg with CREATE_NO_WINDOW."""
        target = str(source if source is not None else (self._cur_proxy_url or self._cur_raw_url) or "").strip()
        if not target:
            return {}
        return probe_media_stream_info(
            target,
            timeout=timeout,
            headers=self._cur_headers,
            creationflags=creationflags,
        )

    def _arm_playback_watchdogs_on_resume(self) -> None:
        if not self._cur_proxy_url and self._cur_episode is None and not self.is_playing():
            return
        self._stall_since = time.monotonic()
        self._last_stall_pos = self.current_position_ms()
        self._stall_timer.start(1000 if self._live_mode else self._vod_stall_poll_interval_ms())

    def _on_error_list_requested(self) -> None:
        if self._live_mode:
            self.channel_list_requested.emit()
        else:
            self.back_to_discover_requested.emit()

    def _toggle_tech_hud(self) -> None:
        self._show_tech_hud = not self._show_tech_hud
        if self._show_tech_hud:
            self._last_hud_refresh = time.monotonic()
            self._refresh_media_info()
            self.show_osd("已显示播放统计信息 (再按 I 隐藏)")
        else:
            self.media_info_lbl.hide()
            self.show_osd("已隐藏播放统计信息")

    def show_osd(self, text: str, *, duration_ms: int = 1200) -> None:
        self._last_osd_text = str(text or "")
        self._osd.flash(self._stage_stack, self._last_osd_text, duration_ms=duration_ms)

    def _prefs_file_path(self) -> Path:
        base = self._prefs_dir if self._prefs_dir is not None else app_dir()
        return Path(base) / "cinema_player_prefs.json"

    def _skip_prefs_file_path(self) -> Path:
        base = self._prefs_dir if self._prefs_dir is not None else app_dir()
        return Path(base) / SKIP_TIMING_FILE

    def set_prefs_dir(self, base_dir: Path | str | None) -> None:
        self._prefs_dir = Path(base_dir) if base_dir is not None else None
        if not self._live_mode:
            self._load_toggle_prefs()

    def _load_toggle_prefs(self) -> None:
        if hasattr(self, "_intro_outro") and _qt_valid(self._intro_outro):
            self._intro_outro.attach_file(self._skip_prefs_file_path())
        try:
            fp = self._prefs_file_path()
            if not fp.is_file():
                return
            data = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if "auto_next" in data:
                    self._auto_next = bool(data["auto_next"])
                if "filter_ads" in data:
                    self._filter_ads = bool(data["filter_ads"])
        except Exception as exc:
            self._last_diag_code = "E_PREFS_LOAD"
            _diag_log("E_PREFS_LOAD", exc)

    def _save_toggle_prefs(self) -> None:
        try:
            fp = self._prefs_file_path()
            payload = {
                "auto_next": bool(self._auto_next),
                "filter_ads": bool(self._filter_ads),
            }
            atomic_write_text(
                fp,
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
                allow_overwrite=True,
                min_bytes=2,
            )
        except Exception as exc:
            self._last_diag_code = "E_PREFS_SAVE"
            _diag_log("E_PREFS_SAVE", exc)
            if not self._shut and _qt_valid(self):
                self.status_message.emit(f"保存播放偏好失败（E_PREFS_SAVE）：{exc}")

    def set_auto_next(self, enabled: bool, *, announce: bool = True) -> None:
        val = bool(enabled)
        if val == self._auto_next:
            return
        self._auto_next = val
        if not val:
            self._next_banner.hide()
            self.cancel_next_episode_prefetch(reset_emitted=True)
        self._save_toggle_prefs()
        self._emit_prefs()
        self.auto_next_changed.emit(val)
        if announce:
            self.show_osd("自动连播下一集：开" if val else "自动连播下一集：关")

    def _current_series_skip_key(self, series_key: str | None = None) -> str:
        if series_key is not None and str(series_key).strip():
            return IntroOutroMemory.normalize_key(series_key)
        if self._cur_item is not None and self._cur_item.key:
            return IntroOutroMemory.normalize_key(self._cur_item.key)
        return "series:default"

    def _on_intro_outro_memory_changed(self, norm_key: str, intro_sec: int, outro_sec: int) -> None:
        if self._shut or not _qt_valid(self) or self._live_mode:
            return
        if norm_key == self._current_series_skip_key():
            changed = False
            clamped_i = clamp_skip_seconds(intro_sec)
            clamped_o = clamp_skip_seconds(outro_sec)
            if self._skip_intro_sec != clamped_i:
                self._skip_intro_sec = clamped_i
                changed = True
            if self._skip_outro_sec != clamped_o:
                self._skip_outro_sec = clamped_o
                self._outro_triggered = False
                changed = True
            if changed:
                self._emit_prefs()

    def create_tools_panel(self, parent: QWidget | None = None) -> PlayerToolsPanel:
        """Create a 4-theme PlayerToolsPanel bound to this player's A-B loop, bookmarks, skip memory, transform & sleep."""
        panel = PlayerToolsPanel(
            ab_loop=self._ab_loop,
            bookmarks=self._bookmarks,
            frame_transform=self._frame_transform,
            sleep_timer=self._sleep_timer,
            intro_outro=self._intro_outro,
            series_key=self._current_series_skip_key(),
            parent=parent,
        )
        panel.set_skip_timings(self._skip_intro_sec, self._skip_outro_sec, emit_change=False)
        panel.skip_timings_changed.connect(
            lambda i, o: self.set_series_skip_prefs(i, o, announce=False)
        )
        return panel

    def get_series_skip_prefs(self, series_key: str | None = None) -> tuple[int, int]:
        key = self._current_series_skip_key(series_key)
        if hasattr(self, "_intro_outro") and _qt_valid(self._intro_outro) and self._intro_outro.has_entry(key):
            return self._intro_outro.get(key)
        if series_key is None or key == self._current_series_skip_key():
            return (clamp_skip_seconds(self._skip_intro_sec), clamp_skip_seconds(self._skip_outro_sec))
        return (0, 0)

    def set_series_skip_prefs(
        self,
        intro_sec: int,
        outro_sec: int,
        *,
        series_key: str | None = None,
        announce: bool = False,
    ) -> tuple[int, int]:
        clamped_i = clamp_skip_seconds(intro_sec)
        clamped_o = clamp_skip_seconds(outro_sec)
        target_key = self._current_series_skip_key(series_key)
        cur_key = self._current_series_skip_key()
        if target_key == cur_key:
            self._skip_intro_sec = clamped_i
            self._skip_outro_sec = clamped_o
            self._outro_triggered = False
            eff_end = self._effective_episode_end_ms()
            if eff_end > 0 and not self._should_prewarm_next(self.current_position_ms(), eff_end):
                self.cancel_next_episode_prefetch(reset_emitted=True)
        if hasattr(self, "_intro_outro") and _qt_valid(self._intro_outro):
            self._intro_outro.set_timings(target_key, clamped_i, clamped_o)
        if target_key == cur_key:
            self._emit_prefs()
            if announce:
                self.show_osd(f"片头跳过 {clamped_i}s · 片尾跳过 {clamped_o}s")
        return (clamped_i, clamped_o)

    def set_skip_intro(
        self,
        sec: int,
        *,
        series_key: str | None = None,
        announce: bool = True,
    ) -> int:
        clamped = clamp_skip_seconds(sec)
        target_key = self._current_series_skip_key(series_key)
        cur_key = self._current_series_skip_key()
        if target_key == cur_key:
            self._skip_intro_sec = clamped
        if hasattr(self, "_intro_outro") and _qt_valid(self._intro_outro):
            self._intro_outro.set_intro(target_key, clamped)
        if target_key == cur_key:
            self._emit_prefs()
            if announce:
                self.show_osd(f"跳过片头：{'关闭' if clamped == 0 else f'{clamped} 秒'}")
        return clamped

    def set_skip_outro(
        self,
        sec: int,
        *,
        series_key: str | None = None,
        announce: bool = True,
    ) -> int:
        clamped = clamp_skip_seconds(sec)
        target_key = self._current_series_skip_key(series_key)
        cur_key = self._current_series_skip_key()
        if target_key == cur_key:
            self._skip_outro_sec = clamped
            self._outro_triggered = False
            eff_end = self._effective_episode_end_ms()
            if eff_end > 0 and not self._should_prewarm_next(self.current_position_ms(), eff_end):
                self.cancel_next_episode_prefetch(reset_emitted=True)
        if hasattr(self, "_intro_outro") and _qt_valid(self._intro_outro):
            self._intro_outro.set_outro(target_key, clamped)
        if target_key == cur_key:
            self._emit_prefs()
            if announce:
                self.show_osd(f"跳过片尾：{'关闭' if clamped == 0 else f'提前 {clamped} 秒'}")
        return clamped

    def apply_series_prefs(self, prefs: dict[str, object]) -> None:
        self._skip_intro_sec = clamp_skip_seconds(prefs.get("skip_intro_sec") or 0)
        self._skip_outro_sec = clamp_skip_seconds(prefs.get("skip_outro_sec") or 0)
        if self._cur_item is not None and hasattr(self, "_intro_outro") and _qt_valid(self._intro_outro):
            self._intro_outro.set_timings(self._cur_item.key, self._skip_intro_sec, self._skip_outro_sec)
        if "auto_next" in prefs:
            self._auto_next = bool(prefs.get("auto_next"))
            self.auto_next_changed.emit(self._auto_next)
        if "filter_ads" in prefs:
            self._filter_ads = bool(prefs.get("filter_ads"))
        want_rate = float(prefs.get("playback_rate") or 1.0)
        best_idx = min(range(len(self._RATES)), key=lambda i: abs(self._RATES[i] - want_rate))
        self._rate_idx = best_idx
        self.rate_btn.setText(f"{self._RATES[best_idx]:g}x")
        if not self._live_mode and self._mp is not None and hasattr(self._mp, "setPlaybackRate"):
            try:
                self._mp.setPlaybackRate(self._RATES[best_idx])
            except Exception as exc:
                _diag_log("E_PREFS_APPLY_RATE", exc, warn=False)
        want_aspect = str(prefs.get("aspect_mode") or "fit")
        for idx, (mode, _lbl) in enumerate(self._ASPECTS):
            if mode == want_aspect:
                self._aspect_idx = idx
                self._apply_aspect_mode()
                break
        if "volume" in prefs:
            vol = max(0, min(100, int(prefs.get("volume") or 85)))
            self.vol_slider.blockSignals(True)
            self.vol_slider.setValue(vol)
            self.vol_slider.blockSignals(False)
            if self._audio_out is not None:
                try:
                    self._audio_out.setVolume(vol / 100.0)
                except Exception as exc:
                    _diag_log("E_PREFS_APPLY_VOL", exc, warn=False)
        if "muted" in prefs:
            is_m = bool(prefs.get("muted"))
            self.mute_btn.blockSignals(True)
            self.mute_btn.setChecked(is_m)
            self.mute_btn.blockSignals(False)
            if self._audio_out is not None:
                try:
                    self._audio_out.setMuted(is_m)
                except Exception as exc:
                    _diag_log("E_PREFS_APPLY_MUTE", exc, warn=False)
            self._refresh_icons()

    def _emit_prefs(self) -> None:
        self.prefs_changed.emit({
            "skip_intro_sec": self._skip_intro_sec,
            "skip_outro_sec": self._skip_outro_sec,
            "playback_rate": self._RATES[self._rate_idx],
            "aspect_mode": self._ASPECTS[self._aspect_idx][0],
            "volume": int(self.vol_slider.value()),
            "muted": bool(self.mute_btn.isChecked()),
            "auto_next": bool(self._auto_next),
            "filter_ads": bool(self._filter_ads),
        })

    def _populate_skip_submenu(self, menu: QMenu) -> None:
        intro_menu = menu.addMenu(f"跳过片头（当前 {self._skip_intro_sec}s）")
        for sec in (0, 30, 60, 90, 120, 150, 180):
            lbl = "关闭" if sec == 0 else f"跳过前 {sec} 秒"
            act = intro_menu.addAction(lbl)
            act.setCheckable(True)
            act.setChecked(self._skip_intro_sec == sec)
            act.triggered.connect(lambda _c=False, v=sec: self._set_skip_intro(v))
        if self.current_position_ms() >= 5000:
            cur_s = clamp_skip_seconds(self.current_position_ms() // 1000)
            intro_menu.addSeparator()
            intro_menu.addAction(f"设为当前位置（{_fmt_ms(cur_s * 1000)}）").triggered.connect(
                lambda _c=False, v=cur_s: self._set_skip_intro(v)
            )

        outro_menu = menu.addMenu(f"跳过片尾（当前 {self._skip_outro_sec}s）")
        for sec in (0, 30, 60, 90, 120, 150, 180):
            lbl = "关闭" if sec == 0 else f"提前 {sec} 秒切下集"
            act = outro_menu.addAction(lbl)
            act.setCheckable(True)
            act.setChecked(self._skip_outro_sec == sec)
            act.triggered.connect(lambda _c=False, v=sec: self._set_skip_outro(v))
        if self._dur_ms > 60_000 and self.current_position_ms() > 30_000:
            rem_s = max(0, (self._dur_ms - self.current_position_ms()) // 1000)
            if 5 <= rem_s <= SKIP_MAX_SEC:
                outro_menu.addSeparator()
                outro_menu.addAction(f"设为当前剩余时长（{rem_s}s）").triggered.connect(
                    lambda _c=False, v=rem_s: self._set_skip_outro(v)
                )

        menu.addAction("片头和片尾各跳过 90 秒").triggered.connect(
            lambda _c=False: (self._set_skip_intro(90), self._set_skip_outro(90))
        )
        menu.addAction("自定义跳过秒数（0-180s）…").triggered.connect(self._open_skip_timing_dialog)

    def _open_skip_timing_dialog(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("片头与片尾跳过设置")
        dlg.resize(360, 210)
        lay = QVBoxLayout(dlg)

        row_intro = QHBoxLayout()
        row_intro.addWidget(QLabel("跳过片头（0-180 秒）", dlg), 1)
        intro_sp = QSpinBox(dlg)
        intro_sp.setRange(SKIP_MIN_SEC, SKIP_MAX_SEC)
        intro_sp.setSingleStep(5)
        intro_sp.setSuffix(" 秒")
        intro_sp.setValue(clamp_skip_seconds(self._skip_intro_sec))
        row_intro.addWidget(intro_sp)
        lay.addLayout(row_intro)

        row_outro = QHBoxLayout()
        row_outro.addWidget(QLabel("跳过片尾（0-180 秒）", dlg), 1)
        outro_sp = QSpinBox(dlg)
        outro_sp.setRange(SKIP_MIN_SEC, SKIP_MAX_SEC)
        outro_sp.setSingleStep(5)
        outro_sp.setSuffix(" 秒")
        outro_sp.setValue(clamp_skip_seconds(self._skip_outro_sec))
        row_outro.addWidget(outro_sp)
        lay.addLayout(row_outro)

        foot = QHBoxLayout()
        foot.addStretch(1)
        cancel_btn = QPushButton("取消", dlg)
        cancel_btn.clicked.connect(dlg.reject)
        ok_btn = QPushButton("保存", dlg)
        ok_btn.clicked.connect(
            lambda: (
                self.set_series_skip_prefs(intro_sp.value(), outro_sp.value(), announce=True),
                dlg.accept(),
            )
        )
        foot.addWidget(cancel_btn)
        foot.addWidget(ok_btn)
        lay.addLayout(foot)

        polish_studio_dialog(dlg, lay, "片头与片尾跳过设置", "按剧集记忆片头和片尾自动跳过秒数")
        style_dialog_buttons(primary=(ok_btn,), ghost=(cancel_btn,))
        try:
            dlg.exec()
        finally:
            if _qt_valid(dlg):
                dlg.deleteLater()

    def embedded_audio_tracks(self) -> list[dict[str, object]]:
        """Safely enumerate embedded audio tracks from the active media player."""
        mp = self._mp
        if self._shut or mp is None or not _qt_valid(mp) or not hasattr(mp, "audioTracks"):
            return []
        try:
            raw = list(mp.audioTracks() or ())
        except Exception as exc:
            _diag_log("E_TRACKS_ENUM", exc, warn=False)
            return []
        return [_describe_media_track(md, idx, kind="audio") for idx, md in enumerate(raw)]

    def embedded_subtitle_tracks(self) -> list[dict[str, object]]:
        """Safely enumerate embedded subtitle tracks from the active media player."""
        mp = self._mp
        if self._shut or mp is None or not _qt_valid(mp) or not hasattr(mp, "subtitleTracks"):
            return []
        try:
            raw = list(mp.subtitleTracks() or ())
        except Exception as exc:
            _diag_log("E_TRACKS_ENUM", exc, warn=False)
            return []
        return [_describe_media_track(md, idx, kind="subtitle") for idx, md in enumerate(raw)]

    def active_audio_track(self) -> int:
        mp = self._mp
        if self._shut or mp is None or not _qt_valid(mp) or not hasattr(mp, "activeAudioTrack"):
            return self._active_embedded_audio_idx
        try:
            return int(mp.activeAudioTrack())
        except Exception as exc:
            _diag_log("E_TRACKS_ENUM", exc, warn=False)
            return self._active_embedded_audio_idx

    def active_subtitle_track(self) -> int:
        mp = self._mp
        if self._shut or mp is None or not _qt_valid(mp) or not hasattr(mp, "activeSubtitleTrack"):
            return self._active_embedded_sub_idx
        try:
            return int(mp.activeSubtitleTrack())
        except Exception as exc:
            _diag_log("E_TRACKS_ENUM", exc, warn=False)
            return self._active_embedded_sub_idx

    def track_selection_state(self) -> dict[str, object]:
        return {
            "audio_tracks": self.embedded_audio_tracks(),
            "subtitle_tracks": self.embedded_subtitle_tracks(),
            "active_audio": self.active_audio_track(),
            "active_subtitle": self.active_subtitle_track(),
            "preferred_audio_lang": self._preferred_audio_lang,
            "preferred_subtitle_lang": self._preferred_sub_lang,
            "active_external_subtitle": self._active_ext_sub_idx,
        }

    def _on_tracks_changed(self) -> None:
        if self._shut or self._tracks_syncing or not _qt_valid(self) or self._mp is None or not _qt_valid(self._mp):
            return
        self._tracks_syncing = True
        try:
            audio_tracks = self.embedded_audio_tracks()
            if audio_tracks:
                cur_a = self.active_audio_track()
                if cur_a < 0 or cur_a >= len(audio_tracks):
                    fallback_a = 0
                    if self._preferred_audio_lang:
                        want = self._preferred_audio_lang.lower()
                        for tr in audio_tracks:
                            if want in str(tr.get("language") or "").lower():
                                fallback_a = int(tr["index"])
                                break
                    self.select_audio_track(fallback_a, str(audio_tracks[fallback_a]["label"]), announce=False)
                else:
                    self._active_embedded_audio_idx = cur_a

            sub_tracks = self.embedded_subtitle_tracks()
            cur_s = self.active_subtitle_track()
            if cur_s >= len(sub_tracks):
                matched_s = -1
                if sub_tracks and self._sub_track is None and self._preferred_sub_lang:
                    want_s = self._preferred_sub_lang.lower()
                    for tr in sub_tracks:
                        if want_s in str(tr.get("language") or "").lower():
                            matched_s = int(tr["index"])
                            break
                if matched_s >= 0:
                    self.select_subtitle_track(matched_s, str(sub_tracks[matched_s]["label"]), announce=False)
                else:
                    self.select_subtitle_track(-1, "关闭", announce=False, update_preferred=False)
            elif sub_tracks and cur_s < 0 and self._sub_track is None and self._preferred_sub_lang:
                want_s = self._preferred_sub_lang.lower()
                for tr in sub_tracks:
                    if want_s in str(tr.get("language") or "").lower():
                        self.select_subtitle_track(int(tr["index"]), str(tr["label"]), announce=False)
                        break
            else:
                self._active_embedded_sub_idx = cur_s
        finally:
            self._tracks_syncing = False

    def _populate_tracks_submenu(self, menu: QMenu) -> None:
        if self._mp is not None and _qt_valid(self._mp):
            audio_tracks = self.embedded_audio_tracks()
            cur_a = self.active_audio_track()
            if audio_tracks:
                am = menu.addMenu(f"音轨 ({len(audio_tracks)})")
                for tr in audio_tracks:
                    idx = int(tr["index"])
                    t_lbl = str(tr["label"])
                    act = am.addAction(t_lbl)
                    act.setCheckable(True)
                    act.setChecked(idx == cur_a)
                    act.triggered.connect(lambda _c=False, i=idx, name=t_lbl: self._select_audio_track(i, name))
            sub_tracks = self.embedded_subtitle_tracks()
            cur_s = self.active_subtitle_track()
            if sub_tracks:
                sm = menu.addMenu(f"内嵌字幕 ({len(sub_tracks)})")
                off_act = sm.addAction("关闭字幕")
                off_act.setCheckable(True)
                off_act.setChecked(cur_s < 0)
                off_act.triggered.connect(lambda _c=False: self._select_subtitle_track(-1, "关闭"))
                for tr in sub_tracks:
                    idx = int(tr["index"])
                    s_lbl = str(tr["label"])
                    act = sm.addAction(s_lbl)
                    act.setCheckable(True)
                    act.setChecked(idx == cur_s)
                    act.triggered.connect(lambda _c=False, i=idx, name=s_lbl: self._select_subtitle_track(i, name))
        if self._ext_sub_tracks:
            em = menu.addMenu(f"外挂字幕 ({len(self._ext_sub_tracks)})")
            off_ext = em.addAction("关闭外挂字幕")
            off_ext.setCheckable(True)
            off_ext.setChecked(self._active_ext_sub_idx < 0 and self._sub_track is None)
            off_ext.triggered.connect(lambda _c=False: self.select_external_subtitle(-1))
            for idx, (lang, label, _url) in enumerate(self._ext_sub_tracks):
                disp = label or lang or f"字幕 {idx + 1}"
                if lang and label and lang.lower() not in label.lower():
                    disp = f"{label} ({lang})"
                act = em.addAction(disp)
                act.setCheckable(True)
                act.setChecked(idx == self._active_ext_sub_idx)
                act.triggered.connect(lambda _c=False, i=idx: self.select_external_subtitle(i))
        if not self._hides("online_subtitle"):
            menu.addAction("加载/搜索字幕…").triggered.connect(self._open_subtitle_dialog)
        menu.addAction("载入本地字幕文件（.srt / .ass / .vtt）…").triggered.connect(self._pick_external_subtitle)
        off_s = self._sub_offset_ms / 1000.0
        off_disp = "0.0s" if self._sub_offset_ms == 0 else f"{off_s:+.1f}s"
        menu.addAction(f"字幕提前 -0.1s ([)（当前 {off_disp}）").triggered.connect(
            lambda _c=False: self.adjust_subtitle_offset(-SUBTITLE_FINE_STEP_MS)
        )
        menu.addAction(f"字幕延后 +0.1s (])（当前 {off_disp}）").triggered.connect(
            lambda _c=False: self.adjust_subtitle_offset(SUBTITLE_FINE_STEP_MS)
        )
        menu.addAction("字幕粗调 -0.5s (Shift+[)").triggered.connect(
            lambda _c=False: self.adjust_subtitle_offset(-SUBTITLE_COARSE_STEP_MS)
        )
        menu.addAction("字幕粗调 +0.5s (Shift+])").triggered.connect(
            lambda _c=False: self.adjust_subtitle_offset(SUBTITLE_COARSE_STEP_MS)
        )
        if self._sub_offset_ms != 0:
            menu.addAction("重置字幕偏移 (\\)").triggered.connect(lambda _c=False: self.reset_subtitle_offset())
        a_off_s = self._audio_offset_ms / 1000.0
        a_disp = "0.0s" if self._audio_offset_ms == 0 else f"{a_off_s:+.1f}s"
        av_sub = menu.addMenu(f"音画同步（当前 {a_disp}）")
        av_sub.addAction("音频提前 -0.1s (Ctrl+[)").triggered.connect(
            lambda _c=False: self.adjust_audio_offset(-AUDIO_SYNC_STEP_MS)
        )
        av_sub.addAction("音频延后 +0.1s (Ctrl+])").triggered.connect(
            lambda _c=False: self.adjust_audio_offset(AUDIO_SYNC_STEP_MS)
        )
        av_sub.addAction("重置音画同步 (Ctrl+\\)").triggered.connect(lambda _c=False: self.reset_audio_offset())
        if self._ext_sub_path or self._sub_track is not None:
            sub_name = (
                Path(self._ext_sub_path).name
                if self._ext_sub_path
                else (self._sub_track.source_name if self._sub_track else "外挂字幕")
            )
            menu.addAction(f"清除外挂字幕：{sub_name}").triggered.connect(self._clear_ext_sub)

    def _open_player_settings_menu(self) -> None:
        """Unified clean settings popover housing all secondary player controls without toolbar clutter."""
        menu = QMenu(self)

        # Group 1: Binge-watch toggles
        if not self._live_mode:
            act_next = menu.addAction("自动连播下一集")
            act_next.setCheckable(True)
            act_next.setChecked(self._auto_next)
            act_next.triggered.connect(self._on_auto_next_toggled)

            skip_sub = menu.addMenu(
                f"跳过片头 / 片尾（{self._skip_intro_sec}s / {self._skip_outro_sec}s）"
                if (self._skip_intro_sec or self._skip_outro_sec)
                else "跳过片头 / 片尾（未开启）"
            )
            self._populate_skip_submenu(skip_sub)
            menu.addSeparator()

        act_ad = menu.addAction("去广告")
        act_ad.setCheckable(True)
        act_ad.setChecked(self._filter_ads)
        act_ad.triggered.connect(self._on_ad_filter_toggled)

        menu.addSeparator()

        # Group 2: Picture & Tracks
        aspect_sub = menu.addMenu(f"画面比例 (A)（{self._ASPECTS[self._aspect_idx][1]}）")
        for idx, (_mode, lbl) in enumerate(self._ASPECTS):
            a = aspect_sub.addAction(lbl)
            a.setCheckable(True)
            a.setChecked(idx == self._aspect_idx)
            a.triggered.connect(lambda _c=False, i=idx: self._set_aspect_idx(i))

        tracks_sub = menu.addMenu("字幕与音轨")
        self._populate_tracks_submenu(tracks_sub)

        self._populate_pro_tools_menus(menu)

        menu.addSeparator()

        # Group 3: Quick actions
        if self._live_mode:
            ctrl_visible = not self._ctrl_bar.isHidden()
            if not (ctrl_visible and not self.prev_channel_btn.isHidden()):
                menu.addAction("上一个频道 (P)").triggered.connect(self.previous_channel_requested.emit)
            if not (ctrl_visible and not self.next_channel_btn.isHidden()):
                menu.addAction("下一个频道 (N)").triggered.connect(self.next_channel_requested.emit)
            if not (ctrl_visible and not self.channel_list_btn.isHidden()):
                menu.addAction("频道列表").triggered.connect(self.channel_list_requested.emit)
            cache_label = "将当前频道加入下载"
        else:
            if not self._hides("episodes"):
                menu.addAction("上一集 (P)").triggered.connect(self.prev_episode_requested.emit)
            cache_label = "将本集加入下载"
        menu.addAction("截取当前画面 (S)").triggered.connect(self.capture_screenshot)
        self._populate_dlna_menu_actions(menu)
        if not self._hides("download"):
            menu.addAction(cache_label).triggered.connect(self._emit_download_current)
        menu.addAction("用外置播放器打开（PotPlayer / MPV / VLC）").triggered.connect(self._open_in_external_player)
        menu.addSeparator()

        act_hud = menu.addAction("显示播放技术统计 (I)")
        act_hud.setCheckable(True)
        act_hud.setChecked(self._show_tech_hud)
        act_hud.triggered.connect(lambda _c=False: self._toggle_tech_hud())

        try:
            menu.exec(self.settings_btn.mapToGlobal(QPoint(0, -menu.sizeHint().height())))
        finally:
            if _qt_valid(menu):
                menu.deleteLater()

    def _open_subtitle_quick_menu(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        menu = QMenu(self)
        self._populate_tracks_submenu(menu)
        try:
            menu.exec(self.subtitle_btn.mapToGlobal(QPoint(0, -menu.sizeHint().height())))
        finally:
            if _qt_valid(menu):
                menu.deleteLater()

    def _sync_route_pill(self) -> None:
        if self._shut or not _qt_valid(self) or not hasattr(self, "route_pill_btn"):
            return
        rt = self._cur_route
        if rt is None:
            self.route_pill_btn.setText("线路")
            return
        rname = str(rt.name or rt.source_name or "线路").strip()
        qtag = str(rt.quality or "").strip()
        if qtag and qtag.lower() not in rname.lower() and len(rname) <= 6:
            lbl = f"{rname} · {qtag}"
        else:
            lbl = rname
        if len(lbl) > 12:
            lbl = lbl[:11] + "…"
        self.route_pill_btn.setText(lbl)

    def _on_route_pill_clicked(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        item = self._cur_item
        if item is not None and len(item.routes) > 1 and not self._live_mode:
            menu = QMenu(self)
            cur_rt = self._cur_route
            for idx, rt in enumerate(item.routes):
                qtag = f" · {rt.quality}" if rt.quality else ""
                lat_tag = f" ({rt.latency_ms}ms)" if rt.latency_ms else ""
                act = menu.addAction(f"{rt.name}{qtag}{lat_tag}")
                act.setCheckable(True)
                is_cur = (
                    cur_rt is not None
                    and (rt is cur_rt or (rt.source_id == cur_rt.source_id and rt.name == cur_rt.name))
                )
                act.setChecked(is_cur)
                act.triggered.connect(lambda _c=False, r_idx=idx: self._switch_to_route_index(r_idx))
            try:
                menu.exec(self.route_pill_btn.mapToGlobal(QPoint(0, -menu.sizeHint().height())))
            finally:
                if _qt_valid(menu):
                    menu.deleteLater()
            return
        has_handler = False
        try:
            has_handler = self.receivers(SIGNAL("route_switch_requested()")) > 0
        except Exception:
            has_handler = False
        self.route_switch_requested.emit()
        if not has_handler:
            if not self._hides("retry_sources"):
                self.retry_other_source_requested.emit()
            else:
                self.show_osd("当前仅有一条可用线路")

    def _switch_to_route_index(self, route_idx: int) -> None:
        if self._shut or not _qt_valid(self) or self._live_mode or self._cur_item is None:
            return
        routes = self._cur_item.routes
        if not (0 <= int(route_idx) < len(routes)):
            return
        has_sel_handler = False
        try:
            has_sel_handler = self.receivers(SIGNAL("route_selected(int)")) > 0
        except Exception:
            has_sel_handler = False
        self.route_selected.emit(int(route_idx))
        if has_sel_handler:
            return
        target_rt = routes[int(route_idx)]
        if not target_rt.episodes:
            return
        ep_idx = (
            match_episode_index(
                target_rt.episodes,
                self._cur_episode,
                fallback_idx=max(0, int(getattr(self._cur_episode, "index", 0) or 0)),
            )
            if self._cur_episode is not None
            else 0
        )
        keep_ms = self._vod_failover_pos_ms(self.current_position_ms())
        self.play_episode(
            self._cur_item,
            target_rt,
            target_rt.episodes[ep_idx],
            resume_ms=keep_ms,
            headers=self._cur_headers,
        )
        self.show_osd(f"线路：{target_rt.name}")

    def _set_skip_intro(self, sec: int) -> None:
        self.set_skip_intro(sec, announce=True)

    def _set_skip_outro(self, sec: int) -> None:
        self.set_skip_outro(sec, announce=True)

    @property
    def aspect_mode(self) -> str:
        return self._ASPECTS[self._aspect_idx][0]

    def set_aspect_mode(self, mode: str, *, announce: bool = True) -> str:
        want = str(mode or "fit").strip().lower()
        target_idx = 0
        for idx, (m, _lbl) in enumerate(self._ASPECTS):
            if m == want:
                target_idx = idx
                break
        self._aspect_idx = target_idx
        self._apply_aspect_mode()
        self._emit_prefs()
        if announce:
            self.show_osd(f"画面：{self._ASPECTS[self._aspect_idx][1]}")
        return self._ASPECTS[self._aspect_idx][0]

    def cycle_aspect_mode(self) -> str:
        self._cycle_aspect()
        return self._ASPECTS[self._aspect_idx][0]

    def _set_aspect_idx(self, idx: int) -> None:
        self._aspect_idx = max(0, min(len(self._ASPECTS) - 1, int(idx)))
        self._apply_aspect_mode()
        self._emit_prefs()
        self.show_osd(f"画面：{self._ASPECTS[self._aspect_idx][1]}")

    def _cycle_aspect(self) -> None:
        self._set_aspect_idx((self._aspect_idx + 1) % len(self._ASPECTS))

    def _apply_aspect_mode(self) -> None:
        mode, _label = self._ASPECTS[self._aspect_idx]
        if self._video_viewport is not None and _qt_valid(self._video_viewport):
            try:
                self._video_viewport.set_aspect_mode(mode)
                return
            except Exception as exc:
                _diag_log("E_ASPECT_APPLY", exc, warn=False)
        if self._video_widget is None or not _qt_valid(self._video_widget):
            return
        try:
            if mode == "fill":
                self._video_widget.setAspectRatioMode(Qt.KeepAspectRatioByExpanding)
            elif mode in ("16:9", "4:3", "21:9"):
                if hasattr(self, "_stage_stack") and _qt_valid(self._stage_stack):
                    rect = _compute_viewport_child_rect(
                        self._stage_stack.width(),
                        self._stage_stack.height(),
                        mode,
                    )
                    self._video_widget.setGeometry(rect)
                self._video_widget.setAspectRatioMode(Qt.IgnoreAspectRatio)
            else:
                self._video_widget.setAspectRatioMode(Qt.KeepAspectRatio)
        except Exception as exc:
            _diag_log("E_ASPECT_APPLY", exc, warn=False)

    def select_audio_track(self, idx: int, name: str = "", *, announce: bool = True) -> bool:
        """Hardened embedded audio track switch with bounds validation and safe rollback."""
        if self._shut or self._mp is None or not _qt_valid(self._mp) or not hasattr(self._mp, "setActiveAudioTrack"):
            return False
        try:
            target_idx = int(idx)
        except (TypeError, ValueError):
            self._last_diag_code = "E_AUDIO_TRACK_SELECT"
            _diag_log("E_AUDIO_TRACK_SELECT", f"invalid audio track index: {idx!r}")
            if announce:
                self.show_osd("音轨不可用")
            self.status_message.emit("切换音轨失败（E_AUDIO_TRACK_SELECT）：无效音轨编号")
            return False

        has_enum = hasattr(self._mp, "audioTracks")
        tracks = self.embedded_audio_tracks() if has_enum else []
        if target_idx < -1 or (has_enum and target_idx >= 0 and target_idx >= len(tracks)):
            self._last_diag_code = "E_AUDIO_TRACK_SELECT"
            _diag_log("E_AUDIO_TRACK_SELECT", f"audio track index {target_idx} out of range (count={len(tracks)})")
            if announce:
                self.show_osd("音轨不可用")
            self.status_message.emit(f"切换音轨失败（E_AUDIO_TRACK_SELECT）：音轨 {target_idx} 不存在")
            return False

        prev_idx = self.active_audio_track()
        label = str(name or "").strip()
        if not label:
            if target_idx < 0:
                label = "关闭"
            elif 0 <= target_idx < len(tracks):
                label = str(tracks[target_idx]["label"])
            else:
                label = f"音轨 {target_idx + 1}"

        try:
            self._mp.setActiveAudioTrack(target_idx)
        except Exception as exc:
            self._last_diag_code = "E_AUDIO_TRACK_SELECT"
            _diag_log("E_AUDIO_TRACK_SELECT", exc)
            fallback = (
                prev_idx
                if (has_enum and 0 <= prev_idx < len(tracks) and prev_idx != target_idx)
                else (0 if (has_enum and tracks and target_idx != 0) else -1)
            )
            if fallback >= 0:
                try:
                    self._mp.setActiveAudioTrack(fallback)
                    self._active_embedded_audio_idx = fallback
                except Exception as rb_exc:
                    _diag_log("E_AUDIO_TRACK_ROLLBACK", rb_exc, warn=False)
            if announce:
                self.show_osd("切换音轨失败")
            self.status_message.emit(f"切换音轨失败（E_AUDIO_TRACK_SELECT）：{exc}")
            return False

        if has_enum and target_idx >= 0 and tracks and hasattr(self._mp, "activeAudioTrack"):
            actual = self.active_audio_track()
            if actual < 0:
                fallback = prev_idx if (0 <= prev_idx < len(tracks) and prev_idx != target_idx) else 0
                try:
                    self._mp.setActiveAudioTrack(fallback)
                    self._active_embedded_audio_idx = fallback
                except Exception as rb_exc:
                    _diag_log("E_AUDIO_TRACK_ROLLBACK", rb_exc, warn=False)
                self._last_diag_code = "E_AUDIO_TRACK_SELECT"
                _diag_log("E_AUDIO_TRACK_SELECT", f"backend dropped audio track {target_idx}, restored {fallback}")
                if announce:
                    self.show_osd("音轨不可用，已恢复默认音轨")
                self.status_message.emit(f"切换音轨失败（E_AUDIO_TRACK_SELECT）：已恢复音轨 {fallback + 1}")
                return False

        self._active_embedded_audio_idx = target_idx
        if 0 <= target_idx < len(tracks):
            lang = str(tracks[target_idx].get("language") or "").strip()
            if lang:
                self._preferred_audio_lang = lang
        if announce:
            self.show_osd(f"音轨：{label}")
        return True

    def _select_audio_track(self, idx: int, name: str) -> None:
        self.select_audio_track(idx, name, announce=True)

    def select_subtitle_track(
        self,
        idx: int,
        name: str = "",
        *,
        announce: bool = True,
        update_preferred: bool = True,
    ) -> bool:
        """Hardened embedded subtitle track switch with bounds validation, rollback & overlay dedup."""
        if self._shut or self._mp is None or not _qt_valid(self._mp) or not hasattr(self._mp, "setActiveSubtitleTrack"):
            return False
        try:
            target_idx = int(idx)
        except (TypeError, ValueError):
            self._last_diag_code = "E_SUBTITLE_TRACK_SELECT"
            _diag_log("E_SUBTITLE_TRACK_SELECT", f"invalid subtitle track index: {idx!r}")
            if announce:
                self.show_osd("字幕轨道不可用")
            self.status_message.emit("切换字幕轨道失败（E_SUBTITLE_TRACK_SELECT）：无效轨道编号")
            return False

        has_enum = hasattr(self._mp, "subtitleTracks")
        tracks = self.embedded_subtitle_tracks() if has_enum else []
        if target_idx < -1 or (has_enum and target_idx >= 0 and target_idx >= len(tracks)):
            self._last_diag_code = "E_SUBTITLE_TRACK_SELECT"
            _diag_log("E_SUBTITLE_TRACK_SELECT", f"subtitle track index {target_idx} out of range (count={len(tracks)})")
            if announce:
                self.show_osd("字幕轨道不可用")
            self.status_message.emit(f"切换字幕轨道失败（E_SUBTITLE_TRACK_SELECT）：字幕轨 {target_idx} 不存在")
            return False

        prev_idx = self.active_subtitle_track()
        label = str(name or "").strip()
        if not label:
            if target_idx < 0:
                label = "关闭"
            elif 0 <= target_idx < len(tracks):
                label = str(tracks[target_idx]["label"])
            else:
                label = f"字幕 {target_idx + 1}"

        try:
            self._mp.setActiveSubtitleTrack(target_idx)
        except Exception as exc:
            self._last_diag_code = "E_SUBTITLE_TRACK_SELECT"
            _diag_log("E_SUBTITLE_TRACK_SELECT", exc)
            fallback = (
                prev_idx
                if (has_enum and -1 <= prev_idx < len(tracks) and prev_idx != target_idx)
                else -1
            )
            if fallback != target_idx:
                try:
                    self._mp.setActiveSubtitleTrack(fallback)
                    self._active_embedded_sub_idx = fallback
                except Exception as rb_exc:
                    _diag_log("E_SUBTITLE_TRACK_ROLLBACK", rb_exc, warn=False)
            if announce:
                self.show_osd("切换字幕轨道失败")
            self.status_message.emit(f"切换字幕轨道失败（E_SUBTITLE_TRACK_SELECT）：{exc}")
            return False

        self._active_embedded_sub_idx = target_idx
        if target_idx >= 0:
            # Prevent double-rendered captions when switching from an external overlay to an embedded track.
            if self._sub_track is not None or self._active_ext_sub_idx >= 0:
                self._active_ext_sub_idx = -1
                self._sub_track = None
                self._subtitle_overlay.set_cue(self._stage_stack, "")
            if update_preferred and 0 <= target_idx < len(tracks):
                lang = str(tracks[target_idx].get("language") or "").strip()
                if lang:
                    self._preferred_sub_lang = lang
        elif update_preferred:
            self._preferred_sub_lang = ""
        if announce:
            self.show_osd(f"字幕：{label}")
        self._refresh_icons()
        return True

    def _select_subtitle_track(self, idx: int, name: str) -> None:
        self.select_subtitle_track(idx, name, announce=True)

    @property
    def external_subtitles(self) -> list[tuple[str, str, str]]:
        """Read-only copy of registered external subtitle tracks ``(lang, label, url_or_path)``."""
        return list(self._ext_sub_tracks)

    @property
    def active_external_subtitle_index(self) -> int:
        return self._active_ext_sub_idx

    def _cancel_ext_sub_worker(self) -> None:
        self._ext_sub_gen += 1
        worker = self._ext_sub_worker
        self._ext_sub_worker = None
        if worker is not None:
            worker.cancel()
            disconnect_all(worker.done)
            release(worker)

    def _sites_proxy_addr(self) -> str | None:
        if self._host is not None and hasattr(self._host, "s"):
            try:
                return self._host.s.proxy_for("sites") or None
            except Exception as exc:
                _diag_log("E_PROXY_ADDR", exc, warn=False)
                return None
        return None

    def set_external_subtitles(
        self,
        tracks: Sequence[tuple[str, str, str] | object],
        *,
        auto_select_index: int = -1,
        fetcher: Callable[..., SubtitleTrack] | None = None,
        proxy: str | None = None,
    ) -> None:
        """Register multi-language external subtitle tracks into 「字幕与音轨」 and optionally auto-select one."""
        self._cancel_ext_sub_worker()
        self._ext_sub_cache.clear()
        self._active_ext_sub_idx = -1
        self._ext_sub_fetcher = fetcher
        self._ext_sub_proxy = proxy

        normalized: list[tuple[str, str, str]] = []
        seen_urls: set[str] = set()
        mapped_auto = -1
        for orig_idx, entry in enumerate(tracks or ()):
            if isinstance(entry, (tuple, list)):
                if len(entry) >= 3:
                    lang = str(entry[0] or "").strip()
                    label = str(entry[1] or "").strip()
                    url = str(entry[2] or "").strip()
                elif len(entry) == 2:
                    lang = ""
                    label = str(entry[0] or "").strip()
                    url = str(entry[1] or "").strip()
                else:
                    continue
            else:
                lang = str(getattr(entry, "lang", "") or "").strip()
                label = str(getattr(entry, "label", "") or "").strip()
                url = str(getattr(entry, "url", "") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            if orig_idx == auto_select_index:
                mapped_auto = len(normalized)
            normalized.append((lang, label, url))

        self._ext_sub_tracks = normalized
        if not normalized:
            self._ext_sub_path = ""
            self.set_subtitle_track(None)
            return
        if 0 <= mapped_auto < len(normalized):
            self.select_external_subtitle(mapped_auto)

    def select_external_subtitle(self, index: int) -> bool:
        """Select a registered external subtitle track by index, or ``-1`` to turn off the overlay."""
        self._cancel_ext_sub_worker()
        idx = int(index)
        if idx < 0:
            self._active_ext_sub_idx = -1
            self._ext_sub_path = ""
            self.set_subtitle_track(None)
            self.show_osd("已关闭外挂字幕")
            return True
        if idx >= len(self._ext_sub_tracks):
            return False

        lang, label, url = self._ext_sub_tracks[idx]
        disp = label or lang or f"字幕 {idx + 1}"
        cached = self._ext_sub_cache.get(idx)
        if cached is not None:
            self._active_ext_sub_idx = idx
            self.set_subtitle_track(cached, disp)
            return True

        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme in ("", "file") or (len(scheme) == 1 and ":" in url):
            local_path = QUrl(url).toLocalFile() if scheme == "file" else url
            if not local_path or not Path(local_path).is_file():
                self.status_message.emit(f"字幕文件不存在：{disp}")
                return False
            try:
                track = load_subtitle_file(local_path)
            except Exception as exc:
                self._last_diag_code = "E_SUBTITLE_LOAD"
                _diag_log("E_SUBTITLE_LOAD", exc)
                self.show_osd(f"字幕加载失败：{exc}")
                self.status_message.emit(f"字幕加载失败（E_SUBTITLE_LOAD）：{exc}")
                return False
            self._ext_sub_path = str(local_path)
            self._active_ext_sub_idx = idx
            self._ext_sub_cache[idx] = track
            self.set_subtitle_track(track, disp)
            return True

        if scheme != "https":
            return False

        fetcher = self._ext_sub_fetcher or download_online_subtitle
        proxy_addr = self._ext_sub_proxy if self._ext_sub_proxy is not None else self._sites_proxy_addr()
        sub_gen = self._ext_sub_gen
        play_gen = self._playback_generation

        def _fetch(_stop, u: str = url, n: str = disp, p: str | None = proxy_addr, fn=fetcher) -> SubtitleTrack:
            return fn(u, source_name=n, proxy=p)

        worker = FnWorker(_fetch, abandon=True)
        _connect_worker_done(
            worker,
            self,
            lambda track, err, i=idx, name=disp, g=sub_gen, pg=play_gen, w=worker: self._on_ext_sub_loaded(
                track, err, idx=i, name=name, sub_gen=g, play_gen=pg, worker=w
            ),
        )
        self._ext_sub_worker = worker
        worker.start()
        return True

    def _on_ext_sub_loaded(
        self,
        track: SubtitleTrack | None,
        err: object,
        *,
        idx: int,
        name: str,
        sub_gen: int,
        play_gen: int,
        worker: FnWorker,
    ) -> None:
        if self._ext_sub_worker is worker:
            self._ext_sub_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._shut or not _qt_valid(self):
            return
        if sub_gen != self._ext_sub_gen or play_gen != self._playback_generation:
            return
        if err or track is None:
            self._last_diag_code = "E_SUBTITLE_REMOTE"
            _diag_log("E_SUBTITLE_REMOTE", err or "empty subtitle")
            self.show_osd("外挂字幕加载失败")
            self.status_message.emit(f"字幕加载失败（E_SUBTITLE_REMOTE）：{err or '无有效字幕内容'}")
            return
        self._ext_sub_path = ""
        self._active_ext_sub_idx = idx
        self._ext_sub_cache[idx] = track
        self.set_subtitle_track(track, name)

    def load_subtitle_file(self, path: str) -> bool:
        """Load and mount a local .srt / .ass / .vtt subtitle track onto the video stage."""
        try:
            track = load_subtitle_file(path)
        except Exception as exc:
            self._last_diag_code = "E_SUBTITLE_LOAD"
            _diag_log("E_SUBTITLE_LOAD", exc)
            self.show_osd(f"字幕加载失败：{exc}")
            self.status_message.emit(f"字幕加载失败（E_SUBTITLE_LOAD）：{exc}")
            return False
        self._ext_sub_path = str(path)
        self.set_subtitle_track(track, Path(path).name)
        return True

    def export_subtitle(self, dest_path: Path | str) -> str:
        """Atomically export the mounted subtitle track as UTF-8 SRT without overwriting existing files."""
        if self._shut or not _qt_valid(self):
            return ""
        track = self._sub_track
        cues = list(getattr(track, "cues", ()) or ()) if track is not None else []
        if not cues:
            self._last_diag_code = "E_SUBTITLE_EXPORT"
            _diag_log("E_SUBTITLE_EXPORT", "no mounted subtitle cues")
            self.show_osd("当前没有可导出的字幕")
            self.status_message.emit("导出字幕失败（E_SUBTITLE_EXPORT）：当前未挂载字幕")
            return ""
        offset = int(self._sub_offset_ms or 0)
        blocks: list[str] = []
        for idx, cue in enumerate(cues, 1):
            start = max(0, int(cue.start_ms) + offset)
            end = max(start + 1, int(cue.end_ms) + offset)
            blocks.append(f"{idx}\n{_fmt_srt_ms(start)} --> {_fmt_srt_ms(end)}\n{cue.text}\n")
        payload = "\n".join(blocks)
        try:
            out_path = atomic_write_text(dest_path, payload, encoding="utf-8", allow_overwrite=False, min_bytes=1)
        except Exception as exc:
            self._last_diag_code = "E_SUBTITLE_EXPORT"
            _diag_log("E_SUBTITLE_EXPORT", exc)
            self.show_osd("导出字幕失败")
            self.status_message.emit(f"导出字幕失败（E_SUBTITLE_EXPORT）：{exc}")
            return ""
        self.show_osd(f"已导出字幕：{out_path.name}", duration_ms=1800)
        self.status_message.emit(f"字幕已导出：{out_path}")
        return str(out_path)

    def set_subtitle_track(self, track: SubtitleTrack | None, name: str = "") -> None:
        self._sub_track = track
        self._sub_offset_ms = 0
        if track is None:
            self._active_ext_sub_idx = -1
            self._subtitle_overlay.set_cue(self._stage_stack, "")
            return
        if (
            self._mp is not None
            and _qt_valid(self._mp)
            and hasattr(self._mp, "setActiveSubtitleTrack")
            and self.active_subtitle_track() >= 0
        ):
            try:
                self._mp.setActiveSubtitleTrack(-1)
                self._active_embedded_sub_idx = -1
            except Exception as exc:
                _diag_log("E_SUBTITLE_TRACK_DISABLE", exc, warn=False)
        track.offset_ms = 0
        label = str(name or track.source_name or "外挂字幕").strip()
        if self._active_ext_sub_idx < 0 and self._ext_sub_tracks and label:
            low_label = label.lower()
            matched_idx = -1
            for idx, (lang, lbl, u) in enumerate(self._ext_sub_tracks):
                if label == lbl or label == lang or label == u:
                    matched_idx = idx
                    break
            if matched_idx < 0:
                for idx, (lang, lbl, u) in enumerate(self._ext_sub_tracks):
                    low_lbl = (lbl or "").lower()
                    if low_lbl and (low_label == low_lbl or low_lbl.endswith(f" · {low_label}") or low_label in low_lbl):
                        matched_idx = idx
                        break
                    if u and Path(urlsplit(u).path).name.lower() == low_label:
                        matched_idx = idx
                        break
            if matched_idx >= 0:
                self._active_ext_sub_idx = matched_idx
                self._ext_sub_cache[matched_idx] = track
        self._update_subtitle_overlay(self.current_position_ms())
        self._refresh_icons()
        self.show_osd(f"已挂载字幕：{label}（{len(track)} 条）")
        self.status_message.emit(f"已挂载字幕：{label}（共 {len(track)} 条，[ / ] ±0.1s，\\ 归零）")

    @property
    def subtitle_offset_ms(self) -> int:
        return int(self._sub_offset_ms)

    def adjust_subtitle_offset(self, delta_ms: int) -> int:
        self._sub_offset_ms = max(-60_000, min(60_000, self._sub_offset_ms + int(delta_ms)))
        if self._sub_track is not None:
            self._sub_track.offset_ms = self._sub_offset_ms
            self._update_subtitle_overlay(self.current_position_ms())
        off_txt = "0.0s" if self._sub_offset_ms == 0 else f"{self._sub_offset_ms / 1000.0:+.1f}s"
        self.show_osd(f"字幕偏移：{off_txt}")
        return self._sub_offset_ms

    def reset_subtitle_offset(self) -> int:
        self._sub_offset_ms = 0
        if self._sub_track is not None:
            self._sub_track.offset_ms = 0
            self._update_subtitle_overlay(self.current_position_ms())
        self.show_osd("字幕偏移：0.0s")
        return 0

    @property
    def audio_offset_ms(self) -> int:
        return int(self._audio_offset_ms)

    def adjust_audio_offset(self, delta_ms: int) -> int:
        """Adjust audio sync offset in ms (Ctrl+[/] ±100ms) with 350ms debounced FFmpeg -itsoffset remux."""
        if self._shut or not _qt_valid(self):
            return int(self._audio_offset_ms)
        self._audio_offset_ms = max(
            -AUDIO_SYNC_LIMIT_MS,
            min(AUDIO_SYNC_LIMIT_MS, self._audio_offset_ms + int(delta_ms)),
        )
        off_txt = "0.0s" if self._audio_offset_ms == 0 else f"{self._audio_offset_ms / 1000.0:+.1f}s"
        self.show_osd(f"音画同步：{off_txt}")
        if _qt_valid(self._audio_sync_timer):
            self._audio_sync_timer.start(AUDIO_SYNC_DEBOUNCE_MS)
        return self._audio_offset_ms

    def reset_audio_offset(self) -> int:
        """Reset audio sync offset to 0ms (Ctrl+\\) with 350ms debounced stream restoration."""
        if self._shut or not _qt_valid(self):
            return 0
        self._audio_offset_ms = 0
        self.show_osd("音画同步：0.0s")
        if _qt_valid(self._audio_sync_timer):
            if self._audio_sync_remux_active or self._applied_audio_offset_ms != 0:
                self._audio_sync_timer.start(AUDIO_SYNC_DEBOUNCE_MS)
            else:
                self._audio_sync_timer.stop()
        return 0

    def _apply_pending_audio_offset_remux(self) -> bool:
        """Apply debounced audio offset via zero-transcode FFmpeg -itsoffset stream-copy proxy remux."""
        if (
            self._shut
            or not _qt_valid(self)
            or self._mp is None
            or not _qt_valid(self._mp)
            or self._cur_episode is None
        ):
            return False
        target_ms = int(self._audio_offset_ms)
        if target_ms == self._applied_audio_offset_ms and (
            (target_ms == 0 and not self._audio_sync_remux_active)
            or (target_ms != 0 and self._audio_sync_remux_active)
        ):
            return False
        ep_url = str(self._cur_raw_url or getattr(self._cur_episode, "url", "") or "").strip()
        if not ep_url:
            return False
        was_playing = self.is_playing()
        saved_pos = 0 if self._live_mode else self._vod_failover_pos_ms(self.current_position_ms())
        is_local_file = ep_url.lower().startswith("file:")
        trusted_proxy = self._live_proxy if self._live_mode else None
        proxy_addr = None
        if not self._live_mode and self._host is not None and hasattr(self._host, "s"):
            try:
                proxy_addr = self._host.s.proxy_for("sites") or None
                trusted_proxy = proxy_addr
            except Exception as exc:
                _diag_log("E_AUDIO_SYNC_PROXY", exc, warn=False)
                proxy_addr = None
                trusted_proxy = None

        prev_proxy_url = self._cur_proxy_url
        prev_base_url = self._base_live_proxy_url
        try:
            if target_ms == 0:
                if is_local_file:
                    new_url = ep_url
                else:
                    new_url = self._proxy.register_stream(
                        ep_url,
                        headers=self._cur_headers,
                        proxy=proxy_addr,
                        filter_ads=self._filter_ads,
                        ad_strip=self._filter_ads,
                        public_only=self._live_mode,
                        trusted_proxy=trusted_proxy,
                    )
                self._audio_sync_remux_active = False
            else:
                remux_src = QUrl(ep_url).toLocalFile() if is_local_file else ep_url
                remux_start_sec = 0.0 if self._live_mode else max(0.0, saved_pos / 1000.0)
                try:
                    new_url = self._proxy.register_remux_stream(
                        remux_src,
                        headers=self._cur_headers,
                        public_only=self._live_mode and not is_local_file,
                        trusted_proxy=trusted_proxy,
                        start_sec=remux_start_sec,
                        audio_offset_ms=target_ms,
                    )
                except TypeError:
                    new_url = self._proxy.register_remux_stream(
                        remux_src,
                        headers=self._cur_headers,
                        public_only=self._live_mode and not is_local_file,
                        trusted_proxy=trusted_proxy,
                        start_sec=remux_start_sec,
                    )
                self._audio_sync_remux_active = True
        except Exception as exc:
            self._last_diag_code = "E_AUDIO_SYNC_REMUX"
            _diag_log("E_AUDIO_SYNC_REMUX", exc)
            self.show_osd("音画同步切换失败", duration_ms=1800)
            self.status_message.emit(f"音画同步切换失败（E_AUDIO_SYNC_REMUX）：{exc}")
            return False

        self._applied_audio_offset_ms = target_ms
        self._cur_proxy_url = new_url
        if self._live_mode:
            self._base_live_proxy_url = new_url
        self._pin_proxy_stream(new_url)
        if prev_proxy_url and prev_proxy_url != new_url:
            self._cancel_proxy_stream(prev_proxy_url)
        if prev_base_url and prev_base_url not in (prev_proxy_url, new_url):
            self._cancel_proxy_stream(prev_base_url)

        if not self._live_mode:
            self._last_valid_pos_ms = saved_pos
            self._cancel_auto_seek()
            if saved_pos > 0 and target_ms == 0:
                self._pending_seek_ms = saved_pos
                self._auto_failover_seeking = True
            self._seek_hold_target_ms = saved_pos
            self._seek_hold_until = time.monotonic() + 1.8
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(saved_pos)
            self.seek_slider.blockSignals(False)
            self._set_time_label_ms(saved_pos)

        try:
            self._mp.stop()
            if prev_proxy_url:
                self._mp.setSource(QUrl())
            self._mp.setSource(QUrl(new_url))
            if hasattr(self._mp, "setPlaybackRate"):
                try:
                    self._mp.setPlaybackRate(1.0 if self._live_mode else self._RATES[self._rate_idx])
                except Exception as r_exc:
                    _diag_log("E_PLAYBACK_RATE", r_exc, warn=False)
            if was_playing or not self._user_paused_or_stopped:
                self._mp.play()
        except Exception as exc:
            self._last_diag_code = "E_AUDIO_SYNC_REMUX"
            _diag_log("E_AUDIO_SYNC_REMUX", exc)
            self.show_osd("音画同步切换失败", duration_ms=1800)
            self.status_message.emit(f"音画同步切换失败（E_AUDIO_SYNC_REMUX）：{exc}")
            return False

        off_txt = "0.0s" if target_ms == 0 else f"{target_ms / 1000.0:+.1f}s"
        self.show_osd(f"音画同步已生效：{off_txt}", duration_ms=1600)
        self.status_message.emit(f"音画同步已调整为 {off_txt}（保留位置 {_fmt_ms(saved_pos)}）")
        return True

    def _update_subtitle_overlay(self, pos_ms: int) -> None:
        inset = self._compute_subtitle_bottom_inset_px()
        self._subtitle_bottom_inset_px = inset
        if self._sub_track is None:
            self._subtitle_overlay.set_cue(self._stage_stack, "", bottom_inset_px=inset)
            return
        cue = self._sub_track.cue_at(int(pos_ms), offset_ms=self._sub_offset_ms)
        self._subtitle_overlay.set_cue(self._stage_stack, cue, bottom_inset_px=inset)
        if self._is_fullscreen and not self._next_banner.isHidden():
            self._position_next_banner_fullscreen()

    def _open_subtitle_dialog(self) -> None:
        if self._hides("online_subtitle"):  # no online lookup here: local files only
            self._pick_external_subtitle()
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("加载 / 搜索字幕")
        dlg.resize(500, 380)
        lay = QVBoxLayout(dlg)

        row_local = QHBoxLayout()
        row_local.setSpacing(8)
        local_btn = QPushButton("选择本地字幕 (.srt / .ass / .vtt)…", dlg)
        local_btn.setProperty("tier", "subtle")
        local_btn.setIcon(studio_theme.icon("subtitles", "text", 14))
        local_btn.setCursor(Qt.PointingHandCursor)
        local_btn.clicked.connect(lambda: (dlg.accept(), self._pick_external_subtitle()))
        row_local.addWidget(local_btn)
        clr_btn: QPushButton | None = None
        if self._sub_track is not None or self._ext_sub_path:
            clr_btn = QPushButton("清除当前字幕", dlg)
            clr_btn.clicked.connect(lambda: (self._clear_ext_sub(), dlg.accept()))
            row_local.addWidget(clr_btn)
        row_local.addStretch(1)
        lay.addLayout(row_local)

        row_search = QHBoxLayout()
        row_search.setSpacing(8)
        q_edit = QLineEdit(dlg)
        q_edit.setPlaceholderText("")
        q_edit.setAccessibleName("搜索公开在线字幕")
        q_edit.addAction(studio_theme.icon("search", "subtle", 15), QLineEdit.LeadingPosition)
        if self._cur_item is not None and self._cur_item.title:
            q_edit.setText(self._cur_item.title)
        search_btn = QPushButton("搜索在线字幕", dlg)
        search_btn.setProperty("tier", "subtle")
        search_btn.setCursor(Qt.PointingHandCursor)
        row_search.addWidget(q_edit, 1)
        row_search.addWidget(search_btn)
        lay.addLayout(row_search)

        status_lbl = QLabel("仅搜索公开字幕（HTTPS）", dlg)
        status_lbl.setProperty("role", "muted")
        lay.addWidget(status_lbl)

        hit_list = QListWidget(dlg)
        lay.addWidget(hit_list, 1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        foot.addStretch(1)
        close_btn = QPushButton("关闭", dlg)
        close_btn.clicked.connect(dlg.reject)
        mount_btn = QPushButton("挂载选中字幕", dlg)
        foot.addWidget(close_btn)
        foot.addWidget(mount_btn)
        lay.addLayout(foot)

        polish_studio_dialog(dlg, lay, "加载 / 搜索字幕", "选择本地字幕文件或检索公开在线字幕")
        style_dialog_buttons(
            primary=(mount_btn,),
            ghost=(close_btn, clr_btn) if clr_btn is not None else (close_btn,),
        )

        hits_ref: list[OnlineSubtitleHit] = []
        search_slot: list[FnWorker | None] = [None]
        dl_slot: list[FnWorker | None] = [None]
        closed_flag = [False]

        def _release_slot(slot: list[FnWorker | None]) -> None:
            w = slot[0]
            slot[0] = None
            if w is not None:
                w.cancel()
                disconnect_all(w.done)
                release(w)

        def _cleanup_workers(*_args) -> None:
            closed_flag[0] = True
            _release_slot(search_slot)
            _release_slot(dl_slot)

        def _on_search_done(found: object, err: object, worker: FnWorker) -> None:
            if search_slot[0] is worker:
                search_slot[0] = None
            disconnect_all(worker.done)
            release(worker)
            if closed_flag[0] or self._shut or not _qt_valid(self) or not _qt_valid(dlg):
                return
            search_btn.setEnabled(True)
            if err:
                status_lbl.setText(f"搜索失败：{err}")
                return
            found_list = list(found or []) if isinstance(found, (list, tuple)) else []
            hits_ref.clear()
            hits_ref.extend(found_list)
            hit_list.clear()
            for h in found_list:
                item = QListWidgetItem(f"[{h.language} · {h.format.upper()}] {h.title}")
                hit_list.addItem(item)
            status_lbl.setText(
                f"找到 {len(found_list)} 条字幕，双击挂载" if found_list else "未找到匹配字幕，可换关键词或选择本地文件。"
            )

        def _do_search() -> None:
            if closed_flag[0] or not search_btn.isEnabled():
                return
            q = q_edit.text().strip()
            if not q:
                return
            _release_slot(search_slot)
            search_btn.setEnabled(False)
            status_lbl.setText("正在搜索在线字幕…")
            proxy_addr = self._sites_proxy_addr()
            worker = FnWorker(
                lambda _stop, query=q, pxy=proxy_addr: search_online_subtitles(query, proxy=pxy),
                abandon=True,
            )
            search_slot[0] = worker
            _connect_worker_done(worker, dlg, lambda res, err, w=worker: _on_search_done(res, err, w))
            worker.start()

        def _on_download_done(track: object, err: object, hit: OnlineSubtitleHit, worker: FnWorker) -> None:
            if dl_slot[0] is worker:
                dl_slot[0] = None
            disconnect_all(worker.done)
            release(worker)
            if closed_flag[0] or self._shut or not _qt_valid(self) or not _qt_valid(dlg):
                return
            mount_btn.setEnabled(True)
            hit_list.setEnabled(True)
            if err or track is None:
                status_lbl.setText(f"下载失败：{err or '空字幕内容'}")
                return
            self._ext_sub_path = ""
            self._active_ext_sub_idx = -1
            self.set_subtitle_track(track, hit.title)
            dlg.accept()

        def _mount_selected() -> None:
            if closed_flag[0] or dl_slot[0] is not None:
                return
            row = hit_list.currentRow()
            if row < 0 or row >= len(hits_ref):
                return
            hit = hits_ref[row]
            mount_btn.setEnabled(False)
            hit_list.setEnabled(False)
            status_lbl.setText(f"正在下载字幕：{hit.title}…")
            proxy_addr = self._sites_proxy_addr()
            worker = FnWorker(
                lambda _stop, h=hit, pxy=proxy_addr: download_online_subtitle(
                    h.download_url, fmt=h.format, source_name=h.title, proxy=pxy
                ),
                abandon=True,
            )
            dl_slot[0] = worker
            _connect_worker_done(worker, dlg, lambda res, err, h=hit, w=worker: _on_download_done(res, err, h, w))
            worker.start()

        search_btn.clicked.connect(_do_search)
        q_edit.returnPressed.connect(_do_search)
        hit_list.itemDoubleClicked.connect(lambda _it: _mount_selected())
        mount_btn.clicked.connect(_mount_selected)
        dlg.finished.connect(_cleanup_workers)

        try:
            dlg.exec()
        finally:
            _cleanup_workers()
            if _qt_valid(dlg):
                dlg.deleteLater()

    def _pick_external_subtitle(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择本地外挂字幕文件",
            "",
            "字幕文件 (*.srt *.ass *.ssa *.vtt);;所有文件 (*)",
        )
        if not path:
            return
        self.load_subtitle_file(path)

    def _clear_ext_sub(self) -> None:
        self._cancel_ext_sub_worker()
        self._active_ext_sub_idx = -1
        self._ext_sub_path = ""
        self._sub_track = None
        self._sub_offset_ms = 0
        self._subtitle_overlay.set_cue(self._stage_stack, "")
        self._refresh_icons()
        self.show_osd("已清除外挂字幕")

    def _on_widescreen_toggled(self, checked: bool) -> None:
        self._widescreen = bool(checked)
        self.widescreen_btn.setText("退出宽屏" if self._widescreen else "宽屏")
        self.widescreen_toggled.emit(self._widescreen)

    def apply_theme(self) -> None:
        """Apply current 4-theme tokens across player chrome, overlays, stage, and icons."""
        self._refresh_icons()

    def _refresh_icons(self, *_args) -> None:
        if self._shut or not _qt_valid(self):
            return
        try:
            playing = self.is_playing()
            t = studio_theme.token
            play_fg = t("bg") if studio_theme.is_dark else t("surface")
            self.play_btn.setIcon(
                studio_theme.icon("pause" if playing else "play", "accent_fg", 14, color_override=play_fg)
            )
            self.next_ep_btn.setIcon(studio_theme.icon("skip_forward", "text", 15))
            self.mute_btn.setIcon(studio_theme.icon("volume_mute" if self.mute_btn.isChecked() else "volume", "text", 15))
            if hasattr(self, "subtitle_btn") and _qt_valid(self.subtitle_btn):
                sub_active = self._sub_track is not None or self._active_embedded_sub_idx >= 0
                self.subtitle_btn.setIcon(studio_theme.icon("subtitles", "accent" if sub_active else "text", 15))
            self.settings_btn.setIcon(studio_theme.icon("sliders", "text", 15))
            self.pip_btn.setIcon(studio_theme.icon("pip", "text", 15))
            self.fs_btn.setIcon(studio_theme.icon("minimize" if self._is_fullscreen else "maximize", "text", 14))
            if hasattr(self, "_stage_stack") and _qt_valid(self._stage_stack):
                if self._is_fullscreen:
                    self._stage_stack.setStyleSheet(f"background: {t('bg')}; border-radius: 0px;")
                else:
                    self._stage_stack.setStyleSheet(
                        f"background: {t('surface')}; border: 1px solid {t('qss_border')}; border-radius: 10px;"
                    )
            if hasattr(self, "_loading_stage_card") and _qt_valid(self._loading_stage_card):
                self._loading_stage_card.setStyleSheet(
                    "QFrame#cinemaLoadingStageCard { background: transparent; border: none; }"
                    f"QFrame#cinemaLoadingInnerCard {{"
                    f"  background: {t('card2')};"
                    f"  border: 1px solid {t('border_strong')};"
                    f"  border-radius: 14px;"
                    f"}}"
                    f"QLabel#cinemaLoadingBadge {{"
                    f"  background: {t('accent_bg')};"
                    f"  color: {t('accent')};"
                    f"  border: 1px solid {t('qss_border')};"
                    f"  border-radius: 10px;"
                    f"  padding: 3px 12px;"
                    f"  font-size: 11px;"
                    f"  font-weight: 600;"
                    f"}}"
                    f"QLabel#cinemaLoadingTitle {{"
                    f"  background: transparent; border: none; padding: 2px 4px; color: {t('text')}; font-size: 18px; font-weight: 700;"
                    f"}}"
                    f"QLabel#cinemaLoadingSub {{"
                    f"  background: transparent; border: none; padding: 2px 4px; color: {t('muted')}; font-size: 13px;"
                    f"}}"
                )
            if hasattr(self, "_osd") and _qt_valid(self._osd):
                self._osd.apply_theme()
            if hasattr(self, "_subtitle_overlay") and _qt_valid(self._subtitle_overlay):
                self._subtitle_overlay.apply_theme()
            self._refresh_chrome_bar_styles()
            self._refresh_next_banner_style()
            if hasattr(self, "_dlna_banner"):
                self._dlna_banner.setStyleSheet(
                    f"QPushButton#cinemaDlnaBanner {{"
                    f"  background: {t('card2')};"
                    f"  color: {t('text')};"
                    f"  border: 1px solid {t('border_strong')};"
                    f"  border-radius: 8px;"
                    f"  padding: 0 12px;"
                    f"  font-weight: 600;"
                    f"  font-size: 12px;"
                    f"}}"
                    f"QPushButton#cinemaDlnaBanner:hover {{"
                    f"  background: {t('hover')};"
                    f"  border-color: {t('text')};"
                    f"}}"
                )
            if hasattr(self, "_scrub_bubble"):
                self._scrub_bubble.setFont(mono_font(8.8, bold=True))
                self._scrub_bubble.setStyleSheet(
                    f"QLabel#cinemaScrubBubble {{"
                    f"  background: {t('surface3')};"
                    f"  color: {t('text')};"
                    f"  border: 1px solid {t('border_strong')};"
                    f"  border-radius: 9px;"
                    f"  padding: 4px 10px;"
                    f"}}"
                )
                if self._scrub_bubble.text():
                    self._scrub_bubble.setFixedSize(_measure_scrub_pill_size(self._scrub_bubble, self._scrub_bubble.text()))
            if hasattr(self, "_scrub_bubble_popup") and _qt_valid(self._scrub_bubble_popup):
                self._scrub_bubble_popup.apply_theme()
        except RuntimeError:
            pass

    def _refresh_next_banner_style(self) -> None:
        if self._shut or not _qt_valid(self) or not hasattr(self, "_next_banner") or not _qt_valid(self._next_banner):
            return
        t = studio_theme.token
        btn_css = (
            "QFrame#studioNextBanner QPushButton {"
            "  padding: 2px 12px;"
            "  font-size: 12px;"
            "}"
        )
        if self._is_fullscreen:
            bg = studio_theme.color("card2")
            bd = studio_theme.color("border_strong")
            alpha = 232 if studio_theme.is_dark else 244
            self._next_banner.setStyleSheet(
                "QFrame#studioNextBanner {"
                f"  background: rgba({bg.red()}, {bg.green()}, {bg.blue()}, {alpha});"
                f"  border: 1px solid rgba({bd.red()}, {bd.green()}, {bd.blue()}, 190);"
                "  border-radius: 10px;"
                "}"
                + btn_css
            )
        else:
            self._next_banner.setStyleSheet(
                f"QFrame#studioNextBanner {{ background: {t('card2')}; border: 1px solid {t('qss_border')}; border-radius: 8px; }}"
                + btn_css
            )

    def _refresh_chrome_bar_styles(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        t = studio_theme.token
        if self._is_fullscreen:
            bg = studio_theme.color("bg")
            bd = studio_theme.color("border_strong")
            top_alpha = 212 if studio_theme.is_dark else 232
            ctrl_alpha = 220 if studio_theme.is_dark else 236
            top_bg = f"rgba({bg.red()}, {bg.green()}, {bg.blue()}, {top_alpha})"
            ctrl_bg = f"rgba({bg.red()}, {bg.green()}, {bg.blue()}, {ctrl_alpha})"
            bd_rgba = f"rgba({bd.red()}, {bd.green()}, {bd.blue()}, 120)"
            self._top_bar.setStyleSheet(
                f"QWidget#cinemaTopBar {{ background: {top_bg}; border-bottom: 1px solid {bd_rgba}; }}"
            )
            ctrl_head = f"QWidget#cinemaCtrlBar {{ background: {ctrl_bg}; border-top: 1px solid {bd_rgba}; }}"
        else:
            self._top_bar.setStyleSheet(f"QWidget#cinemaTopBar {{ background: {t('bg')}; border: none; }}")
            ctrl_head = f"QWidget#cinemaCtrlBar {{ background: {t('bg')}; border: none; }}"
        self._ctrl_bar.setStyleSheet(
            ctrl_head
            + 'QWidget#cinemaCtrlBar QPushButton[chrome="tool"] {'
            + f"  background: transparent; color: {t('muted')}; border: none; border-radius: 6px; padding: 0 7px;"
            + "}"
            + 'QWidget#cinemaCtrlBar QPushButton[chrome="tool"][iconOnly="true"] { padding: 0px; }'
            + f'QWidget#cinemaCtrlBar QPushButton[chrome="tool"]:hover {{ background: {t("hover")}; color: {t("text")}; }}'
            + f'QWidget#cinemaCtrlBar QPushButton[chrome="tool"]:pressed {{ background: {t("pressed")}; }}'
            + 'QWidget#cinemaCtrlBar QPushButton[chrome="tool"]:checked {'
            + f"  background: {t('accent_bg')}; color: {t('accent')}; font-weight: 600;"
            + "}"
        )

    def _effective_duration_ms(self) -> int:
        if self._live_mode:
            return 0
        dur = int(self._dur_ms or 0)
        if dur <= 0:
            dur = max(0, int(self.seek_slider.maximum()) - int(self.seek_slider.minimum()))
        return max(0, dur)

    def _hover_ms_at_x(self, x: float | int) -> int:
        dur = self._effective_duration_ms()
        if dur <= 0:
            return 0
        slider = self.seek_slider
        opt = QStyleOptionSlider()
        slider.initStyleOption(opt)
        groove = slider.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, slider)
        handle = slider.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, slider)
        if groove.width() > handle.width() and groove.width() > 4:
            span_min = groove.x() + handle.width() // 2
            span_len = max(1, groove.width() - handle.width())
        else:
            span_min = 0
            span_len = max(1, slider.width())
        pos = max(0, min(span_len, int(round(float(x))) - span_min))
        if slider.maximum() > slider.minimum():
            raw = QStyle.sliderValueFromPosition(
                slider.minimum(), slider.maximum(), pos, span_len, opt.upsideDown
            )
        else:
            raw = QStyle.sliderValueFromPosition(0, dur, pos, span_len, opt.upsideDown)
        return max(0, min(dur, int(raw)))

    def set_chapters(self, chapters: Sequence[tuple[int, str]] | None) -> None:
        cleaned: list[tuple[int, str]] = []
        for start_ms, title in chapters or ():
            lbl = str(title or "").strip()
            if lbl:
                cleaned.append((max(0, int(start_ms)), lbl))
        cleaned.sort(key=lambda item: item[0])
        self._chapters = cleaned

    def _scrub_hint_for_ms(self, ms: int, dur: int) -> str:
        if self._chapters:
            matched = ""
            for start_ms, title in self._chapters:
                if ms >= start_ms:
                    matched = title
                else:
                    break
            if matched:
                return matched
        if self._skip_intro_sec > 0 and dur > self._skip_intro_sec * 1000 and ms < self._skip_intro_sec * 1000:
            return "片头"
        if (
            self._skip_outro_sec > 0
            and dur > self._skip_outro_sec * 1000
            and ms >= dur - self._skip_outro_sec * 1000
        ):
            return "片尾"
        return ""

    def scrub_preview_text_at(self, x: int) -> str:
        dur = self._effective_duration_ms()
        if dur <= 0:
            return ""
        ms = self._hover_ms_at_x(x)
        tc = _fmt_scrub_ms(ms, dur)
        hint = self._scrub_hint_for_ms(ms, dur)
        return f"{tc} · {hint}" if hint else tc

    def seek_handle_rect(self) -> QRect:
        """Return the visual seek-slider handle rectangle in CinemaPlayerWidget coordinates."""
        opt = QStyleOptionSlider()
        self.seek_slider.initStyleOption(opt)
        handle = self.seek_slider.style().subControlRect(
            QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self.seek_slider
        )
        tl = self.seek_slider.mapTo(self, handle.topLeft())
        return QRect(tl, handle.size()).adjusted(-2, -2, 2, 2)

    def scrub_bubble_rect(self) -> QRect:
        """Return the hover timecode preview capsule rectangle in CinemaPlayerWidget coordinates."""
        return QRect(self._scrub_bubble.geometry())

    def _horizontal_scrub_bounds(self, bw: int) -> tuple[int, int]:
        if (
            hasattr(self, "_stage_stack")
            and _qt_valid(self._stage_stack)
            and not self._stage_stack.isHidden()
            and self._stage_stack.width() >= bw + 8
        ):
            stage_geo = self._stage_stack.geometry()
            min_bx = max(4, stage_geo.left() + 4)
            max_bx = max(min_bx, min(self.width() - bw - 4, stage_geo.right() + 1 - bw - 4))
            return min_bx, max_bx
        pad_x = 4 if self.width() >= bw + 8 else 0
        return pad_x, max(pad_x, self.width() - bw - pad_x)

    def _vertical_scrub_ceiling(self, bh: int) -> int:
        slider_top = self.seek_slider.mapTo(self, QPoint(0, 0)).y()
        handle_top = self.seek_handle_rect().top()
        ceil_y = min(slider_top, handle_top)
        if (
            hasattr(self, "_ctrl_bar")
            and _qt_valid(self._ctrl_bar)
            and not self._ctrl_bar.isHidden()
            and self._ctrl_bar.geometry().top() >= bh + 6
        ):
            ceil_y = min(ceil_y, self._ctrl_bar.geometry().top() + 2)
        if (
            hasattr(self, "_next_banner")
            and _qt_valid(self._next_banner)
            and not self._next_banner.isHidden()
            and self._next_banner.geometry().top() >= bh + 6
        ):
            ceil_y = min(ceil_y, self._next_banner.geometry().top() + 2)
        return ceil_y

    def _vertical_scrub_floor(self, bh: int, ceil_y: int) -> int:
        pad_y = 4 if self.height() >= bh + 8 else 0
        if (
            hasattr(self, "_stage_stack")
            and _qt_valid(self._stage_stack)
            and not self._stage_stack.isHidden()
        ):
            stage_top = self._stage_stack.geometry().top() + 4
            if stage_top + bh <= ceil_y - 4:
                return max(pad_y, stage_top)
        return pad_y

    def _raise_scrub_bubble_if_active(self) -> None:
        if hasattr(self, "_scrub_bubble") and _qt_valid(self._scrub_bubble):
            self._scrub_bubble.raise_()
        if (
            hasattr(self, "_scrub_bubble_popup")
            and _qt_valid(self._scrub_bubble_popup)
            and not self._scrub_bubble_popup.isHidden()
        ):
            self._scrub_bubble_popup.raise_()

    def _position_scrub_bubble_for_x(self, x: float | int) -> QPoint:
        bw = max(1, self._scrub_bubble.width())
        bh = max(1, self._scrub_bubble.height())
        slider_w = max(1, self.seek_slider.width())
        clamped_x = max(0, min(slider_w, int(round(float(x)))))
        anchor = self.seek_slider.mapTo(self, QPoint(clamped_x, 0))
        min_bx, max_bx = self._horizontal_scrub_bounds(bw)
        ceil_y = self._vertical_scrub_ceiling(bh)
        min_by = self._vertical_scrub_floor(bh, ceil_y)
        pad_y = 4 if self.height() >= bh + 8 else 0
        max_by = max(min_by, self.height() - bh - pad_y)
        bx = max(min_bx, min(max_bx, anchor.x() - bw // 2))
        by = max(min_by, min(max_by, ceil_y - bh - 6))
        self._scrub_bubble.move(bx, by)
        self._scrub_bubble.raise_()
        return QPoint(bx, by)

    def _on_seek_hover_moved(self, x: float) -> None:
        if self._shut or self._live_mode:
            self._hide_scrub_bubble()
            return
        text = self.scrub_preview_text_at(int(round(x)))
        if not text:
            self._hide_scrub_bubble()
            return
        self._last_scrub_hover_x = float(x)
        if self._scrub_bubble.text() != text:
            self._scrub_bubble.setText(text)
        self._scrub_bubble.setFixedSize(_measure_scrub_pill_size(self._scrub_bubble, text))
        pos = self._position_scrub_bubble_for_x(x)
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
        if is_offscreen:
            if hasattr(self, "_scrub_bubble_popup") and _qt_valid(self._scrub_bubble_popup) and not self._scrub_bubble_popup.isHidden():
                self._scrub_bubble_popup.hide()
            if self._scrub_bubble.isHidden():
                self._scrub_bubble.show()
            self._scrub_bubble.raise_()
        else:
            if not self._scrub_bubble.isHidden():
                self._scrub_bubble.hide()
            if hasattr(self, "_scrub_bubble_popup") and _qt_valid(self._scrub_bubble_popup):
                if self.isVisible() and self.seek_slider.isVisible():
                    self._scrub_bubble_popup.show_at(text, self.mapToGlobal(pos))
                    self._scrub_bubble_popup.raise_()
                elif not self._scrub_bubble_popup.isHidden():
                    self._scrub_bubble_popup.hide()
        if self._is_fullscreen:
            self._reveal_fullscreen_chrome()
        self._raise_scrub_bubble_if_active()

    def _hide_scrub_bubble(self) -> None:
        self._last_scrub_hover_x = None
        if hasattr(self, "_scrub_bubble") and _qt_valid(self._scrub_bubble) and not self._scrub_bubble.isHidden():
            self._scrub_bubble.hide()
        if (
            hasattr(self, "_scrub_bubble_popup")
            and _qt_valid(self._scrub_bubble_popup)
            and not self._scrub_bubble_popup.isHidden()
        ):
            self._scrub_bubble_popup.hide()

    def set_media_focus_owner(self, owner_key: str) -> None:
        self._focus_owner_override = str(owner_key or "").strip()

    def _media_focus_owner_key(self) -> str:
        if self._focus_owner_override:
            return self._focus_owner_override
        if self._live_mode:
            return "live"
        if getattr(self, "_standalone", False):
            return "portal"
        return "cinema"

    def _has_host_focus_manager(self) -> bool:
        p = self.parentWidget()
        while p is not None:
            if (
                hasattr(p, "_claim_cinema_focus")
                or hasattr(p, "_register_cinema_media_actions")
                or hasattr(p, "_claim_portal_media_focus")
                or hasattr(p, "_register_portal_media_actions")
                or hasattr(p, "_play_channel")
                or p.objectName() in ("dbPlayerWindow", "cinemaPlayerWindow")
            ):
                return True
            p = p.parentWidget()
        return False

    def toggle_mute(self) -> bool:
        self.mute_btn.toggle()
        return bool(self.mute_btn.isChecked())

    def _media_action_play(self) -> None:
        if self._mp is not None and not self.is_playing():
            self.toggle_play()

    def _media_action_stop(self) -> None:
        if self._live_mode and self.receivers(SIGNAL("back_to_discover_requested()")) > 0:
            self.back_to_discover_requested.emit()
            if not self._user_paused_or_stopped:
                self.stop_playback()
            return
        self.stop_playback()

    def media_action_callbacks(self) -> dict[str, Callable[[], object]]:
        return {
            "toggle_play": self.toggle_play,
            "play": self._media_action_play,
            "pause": self.pause_if_playing,
            "next": self._request_next_channel,
            "previous": self._request_previous_channel,
            "toggle_mute": self.toggle_mute,
            "stop": self._media_action_stop,
        }

    def register_player_media_actions(self, owner_key: str | None = None) -> str:
        if self._shut:
            return ""
        key = str(owner_key or "").strip() or self._media_focus_owner_key()
        if not key:
            return ""
        reg_fn = getattr(_media_focus_mod, "register_media_actions", None)
        if callable(reg_fn):
            reg_fn(key, self.media_action_callbacks())
        return key

    def claim_player_media_focus(self, owner_key: str | None = None) -> str:
        if self._shut:
            return ""
        key = str(owner_key or "").strip() or self._media_focus_owner_key()
        if not key:
            return ""
        claim_fn = getattr(_media_focus_mod, "claim_media_focus", None)
        if callable(claim_fn):
            claim_fn(key, self.pause_if_playing)
            self._claimed_focus_owner = key
        self.register_player_media_actions(key)
        return key

    def _sync_player_media_focus(self, *, register_on_start: bool = False) -> None:
        del register_on_start
        if self._shut:
            return
        key = self._media_focus_owner_key()
        if not key:
            return
        if not self._has_host_focus_manager():
            self.claim_player_media_focus(key)
            return
        if key == "live":
            self.register_player_media_actions("live")

    def _release_player_media_focus(self) -> None:
        owner = self._claimed_focus_owner
        self._claimed_focus_owner = ""
        if owner and not self._has_host_focus_manager():
            rel_fn = getattr(_media_focus_mod, "release_media_focus", None)
            if callable(rel_fn):
                rel_fn(owner)

    def _show_video_stage(self) -> None:
        if (
            self._video_viewport is not None
            and _qt_valid(self._video_viewport)
            and self._stage_stack.indexOf(self._video_viewport) >= 0
        ):
            self._stage_stack.setCurrentWidget(self._video_viewport)
        elif (
            self._video_widget is not None
            and _qt_valid(self._video_widget)
            and self._stage_stack.indexOf(self._video_widget) >= 0
        ):
            self._stage_stack.setCurrentWidget(self._video_widget)

    def _create_video_viewport_and_widget(self, video_widget_cls):
        try:
            vp = _VideoViewportContainer(parent=self._stage_stack)
            vw = video_widget_cls(vp)
            attach_fn = (
                getattr(vp, "set_video_widget", None)
                or getattr(vp, "attach_video_widget", None)
                or getattr(vp, "set_child", None)
            )
            if callable(attach_fn):
                attach_fn(vw)
        except TypeError:
            vw = video_widget_cls()
            vp = _VideoViewportContainer(vw, self._stage_stack)
        vp.setMinimumHeight(220 if self._live_mode else 340)
        vp.setMouseTracking(True)
        vp.installEventFilter(self)
        vw.setMouseTracking(True)
        vw.setFocusPolicy(Qt.ClickFocus)
        vw.setAspectRatioMode(Qt.KeepAspectRatio)
        vw.installEventFilter(self)
        return vp, vw

    def _ensure_player(self):
        if self._mp is not None:
            return self._mp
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

                vp, vw = self._create_video_viewport_and_widget(QVideoWidget)
                self._stage_stack.addWidget(vp)
                self._video_viewport = vp
                self._video_widget = vw
                mp.setVideoOutput(vw)
                self._apply_aspect_mode()
                if hasattr(self, "_scrub_bubble") and _qt_valid(self._scrub_bubble):
                    self._scrub_bubble.raise_()
            except Exception as exc:
                self._last_diag_code = "E_VIDEO_WIDGET_INIT"
                _diag_log("E_VIDEO_WIDGET_INIT", exc)
                self._video_viewport = None
                self._video_widget = None
            return mp
        except Exception as exc:
            logging.getLogger(__name__).warning("Failed to initialize embedded QMediaPlayer: %s", exc)
            self._mp = None
            self._audio_out = None
            return None

    def is_software_decode_active(self) -> bool:
        return bool(self._sw_decode_active)

    def software_decode_state(self) -> dict[str, object]:
        return {
            "active": bool(self._sw_decode_active),
            "retried": bool(self._sw_decode_retried),
            "retry_count": int(self._sw_decode_retry_count),
            "reason": str(self._sw_decode_reason),
        }

    def _enable_software_decode_env(self) -> None:
        key = "QT_FFMPEG_DECODING_HW_DEVICE_TYPES"
        if self._saved_hw_decode_env is None:
            self._saved_hw_decode_env = (key in os.environ, os.environ.get(key, ""))
        os.environ[key] = ""

    def _restore_software_decode_env(self) -> None:
        saved, self._saved_hw_decode_env = self._saved_hw_decode_env, None
        if saved is None:
            return
        was_present, orig_val = saved
        key = "QT_FFMPEG_DECODING_HW_DEVICE_TYPES"
        if was_present:
            os.environ[key] = orig_val
        else:
            os.environ.pop(key, None)

    def _rebuild_media_player_for_sw_decode(self):
        """Recreate real QMediaPlayer under CPU software decoding without reparenting QVideoWidget."""
        cur_mp = self._mp
        if cur_mp is None or not _qt_valid(cur_mp):
            mp = self._ensure_player()
            if mp is not None and mp is not cur_mp:
                self._playback_generation += 1
                self.playback_generation_changed.emit(self._playback_generation)
            return mp
        from ..audio_routing import follow_default_audio_output, unfollow_default_audio_output
        from ..music_player import multimedia

        mm = multimedia()
        if mm is None:
            return cur_mp
        QMediaPlayer, QAudioOutput = mm
        if not isinstance(cur_mp, QMediaPlayer):
            return cur_mp

        self._disconnect_media_player_signals()
        old_ao = self._audio_out
        try:
            cur_mp.stop()
            cur_mp.setSource(QUrl())
        except Exception as exc:
            _diag_log("E_SW_DECODE_REBUILD", exc, warn=False)
        if old_ao is not None and _qt_valid(old_ao):
            try:
                unfollow_default_audio_output(old_ao)
            except Exception as exc:
                _diag_log("E_AUDIO_UNFOLLOW", exc, warn=False)
        try:
            cur_mp.deleteLater()
        except RuntimeError:
            pass
        if old_ao is not None and _qt_valid(old_ao):
            try:
                old_ao.deleteLater()
            except RuntimeError:
                pass

        try:
            mp = QMediaPlayer(self)
            ao = QAudioOutput(self)
            ao.setVolume(self.vol_slider.value() / 100.0)
            ao.setMuted(bool(self.mute_btn.isChecked()))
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
            if self._video_widget is not None and _qt_valid(self._video_widget):
                mp.setVideoOutput(self._video_widget)
                self._apply_aspect_mode()
            if self._frame_transform.active:
                self._frame_transform.sync()
            self._playback_generation += 1
            self.playback_generation_changed.emit(self._playback_generation)
            return mp
        except Exception as exc:
            _diag_log("E_SW_DECODE_REBUILD", exc)
            self._mp = None
            self._audio_out = None
            return None

    def _attempt_software_decode_retry(self, *, reason: str, resume_ms: int = 0) -> bool:
        """Bounded single-attempt automatic fallback to CPU software decoding on HW/exotic codec errors."""
        if (
            self._shut
            or not _qt_valid(self)
            or self._sw_decode_retried
            or self._user_paused_or_stopped
            or self._cur_episode is None
            or self._mp is None
        ):
            return False
        target_url = str(self._cur_proxy_url or getattr(self._cur_episode, "url", "") or "").strip()
        if not target_url:
            return False

        self._sw_decode_retried = True
        self._sw_decode_active = True
        self._sw_decode_retry_count += 1
        self._sw_decode_reason = str(reason or "hardware decode failed").strip()
        self._last_diag_code = "E_HW_DECODE_FALLBACK"
        _diag_log("E_HW_DECODE_FALLBACK", f"reason={self._sw_decode_reason} resume_ms={resume_ms}")

        prev_mp = self._mp
        prev_gen = self._playback_generation
        self._enable_software_decode_env()
        try:
            mp = self._rebuild_media_player_for_sw_decode()
        finally:
            self._restore_software_decode_env()
        if mp is None or not _qt_valid(mp):
            return False
        if mp is not prev_mp and self._playback_generation == prev_gen:
            self._playback_generation += 1
            self.playback_generation_changed.emit(self._playback_generation)

        saved = 0 if self._live_mode else max(0, int(resume_ms or 0))
        if not self._live_mode:
            self._dur_ms = 0
            self._intro_applied = False
            self._cancel_auto_seek()
            self._pending_seek_ms = saved
            self._auto_failover_seeking = saved > 0
            self._last_valid_pos_ms = saved

        self._load_watchdog.stop()
        self._buffer_stall_timer.stop()
        self._is_buffering_state = False
        try:
            mp.stop()
            mp.setSource(QUrl())
            mp.setSource(QUrl(target_url))
            if hasattr(mp, "setPlaybackRate"):
                try:
                    mp.setPlaybackRate(1.0 if self._live_mode else self._RATES[self._rate_idx])
                except Exception as r_exc:
                    _diag_log("E_PLAYBACK_RATE", r_exc, warn=False)
            mp.play()
        except Exception as exc:
            _diag_log("E_SW_DECODE_RETRY", exc)
            return False

        self._load_watchdog.start(self._effective_load_timeout_ms(_is_retry=True))
        self._stall_since = time.monotonic()
        self._last_stall_pos = saved
        self._stall_timer.start(1000 if self._live_mode else self._vod_stall_poll_interval_ms())
        self.state_badge.setText("软解兼容")
        self.show_osd("硬件解码失败，已切换软件解码重试", duration_ms=2200)
        self.status_message.emit("硬件解码失败，已自动切换软件解码重试（E_HW_DECODE_FALLBACK）")
        self.software_decode_fallback_triggered.emit(self._sw_decode_reason, saved)
        return True

    def _begin_temp_boost(self) -> None:
        if self._mp is None or not self.is_playing():
            return
        self._temp_boost_active = True
        self._pre_boost_rate = self._RATES[self._rate_idx]
        boost_rate = 2.5 if self._pre_boost_rate < 2.5 else 3.0
        if hasattr(self._mp, "setPlaybackRate"):
            try:
                self._mp.setPlaybackRate(boost_rate)
            except Exception as exc:
                self._last_diag_code = "E_PLAYBACK_RATE"
                _diag_log("E_PLAYBACK_RATE", exc)
                self._temp_boost_active = False
                self.status_message.emit(f"临时快进失败（E_PLAYBACK_RATE）：{exc}")
                return
        self.show_osd(f"{boost_rate:g}x 倍速快进中", duration_ms=0)

    def _end_temp_boost(self) -> None:
        self._boost_hold_timer.stop()
        self._right_key_down = False
        self._right_key_down_ts = 0.0
        if not self._temp_boost_active:
            return
        self._temp_boost_active = False
        if self._mp is not None and _qt_valid(self._mp) and hasattr(self._mp, "setPlaybackRate"):
            try:
                self._mp.setPlaybackRate(self._pre_boost_rate)
            except Exception as exc:
                self._last_diag_code = "E_PLAYBACK_RATE"
                _diag_log("E_PLAYBACK_RATE", exc)
                self.status_message.emit(f"恢复倍速失败（E_PLAYBACK_RATE）：{exc}")
                return
        self.show_osd(f"恢复 {self._pre_boost_rate:g}x")

    def _handle_player_key_press(self, ev, *, target_obj: object = None) -> bool:
        if self._handle_media_key_event(ev):
            return True
        if not self.isVisible():
            return False
        key = ev.key()
        mods = ev.modifiers()
        if key == Qt.Key_Escape:
            if self.is_next_countdown_active():
                self.cancel_next_episode_countdown(suppress_episode=True, announce=True)
                ev.accept()
                return True
            if self._is_fullscreen:
                self.exit_fullscreen()
                ev.accept()
                return True
        if _is_text_entry_widget(target_obj) or _is_text_entry_widget(QApplication.focusWidget()):
            return False
        has_ctrl = bool(mods & Qt.ControlModifier)
        has_shift = bool(mods & Qt.ShiftModifier)
        has_alt = bool(mods & Qt.AltModifier)
        if has_ctrl and not has_alt and not has_shift:
            if key == Qt.Key_BracketLeft:
                self.adjust_audio_offset(-AUDIO_SYNC_STEP_MS)
                ev.accept()
                return True
            if key == Qt.Key_BracketRight:
                self.adjust_audio_offset(AUDIO_SYNC_STEP_MS)
                ev.accept()
                return True
            if key == Qt.Key_Backslash:
                self.reset_audio_offset()
                ev.accept()
                return True
        if not has_ctrl and not has_alt and (
            key in (Qt.Key_BraceLeft, Qt.Key_BraceRight)
            or (has_shift and key in (Qt.Key_BracketLeft, Qt.Key_BracketRight))
        ):
            delta = -SUBTITLE_COARSE_STEP_MS if key in (Qt.Key_BracketLeft, Qt.Key_BraceLeft) else SUBTITLE_COARSE_STEP_MS
            self.adjust_subtitle_offset(delta)
            ev.accept()
            return True
        if key == Qt.Key_Space and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self.toggle_play()
            ev.accept()
            return True
        if key == Qt.Key_Right and mods == Qt.NoModifier:
            if self._live_mode:
                if not ev.isAutoRepeat():
                    self.step_live_timeshift(-15)
                ev.accept()
                return True
            if ev.isAutoRepeat():
                if (
                    self._right_key_down
                    and not self._temp_boost_active
                    and self._right_key_down_ts > 0.0
                    and (time.monotonic() - self._right_key_down_ts) >= 0.28
                ):
                    self._boost_hold_timer.stop()
                    self._begin_temp_boost()
                ev.accept()
                return True
            self._right_key_down = True
            self._right_key_down_ts = time.monotonic()
            self._boost_hold_timer.start()
            ev.accept()
            return True
        if key == Qt.Key_Left and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self._on_left_hotkey()
            ev.accept()
            return True
        if key == Qt.Key_Up and mods == Qt.NoModifier:
            self._step_volume(5)
            ev.accept()
            return True
        if key == Qt.Key_Down and mods == Qt.NoModifier:
            self._step_volume(-5)
            ev.accept()
            return True
        if key == Qt.Key_F and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self.toggle_fullscreen()
            ev.accept()
            return True
        if key == Qt.Key_A and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self._cycle_aspect()
            ev.accept()
            return True
        if key == Qt.Key_S and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self.capture_screenshot()
            ev.accept()
            return True
        if key == Qt.Key_I and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self._toggle_tech_hud()
            ev.accept()
            return True
        if key == Qt.Key_N and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self._request_next_channel()
            ev.accept()
            return True
        if key == Qt.Key_P and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self._request_previous_channel()
            ev.accept()
            return True
        if key == Qt.Key_BracketLeft and mods == Qt.NoModifier:
            self.adjust_subtitle_offset(-SUBTITLE_FINE_STEP_MS)
            ev.accept()
            return True
        if key == Qt.Key_BracketRight and mods == Qt.NoModifier:
            self.adjust_subtitle_offset(SUBTITLE_FINE_STEP_MS)
            ev.accept()
            return True
        if key == Qt.Key_Backslash and mods == Qt.NoModifier:
            if self._live_mode:
                return False
            self.reset_subtitle_offset()
            ev.accept()
            return True
        if key == Qt.Key_X and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self._step_rate(-1)
            ev.accept()
            return True
        if key == Qt.Key_C and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self._step_rate(1)
            ev.accept()
            return True
        if key == Qt.Key_Z and mods == Qt.NoModifier:
            if not ev.isAutoRepeat():
                self._reset_rate()
            ev.accept()
            return True
        if not self._live_mode and mods == Qt.NoModifier and not self._has_db_player_window_ancestor():
            if key == Qt.Key_Comma:
                self.step_frame(-1)
                ev.accept()
                return True
            if key == Qt.Key_Period:
                self.step_frame(1)
                ev.accept()
                return True
        if key == Qt.Key_M and mods == Qt.NoModifier and not ev.isAutoRepeat():
            self._on_m_hotkey()
            ev.accept()
            return True
        if key == Qt.Key_B and mods == Qt.NoModifier and not ev.isAutoRepeat():
            if not self._live_mode:
                self.add_bookmark()
            ev.accept()
            return True
        return False

    def _handle_player_key_release(self, ev, *, target_obj: object = None) -> bool:
        if ev.key() == Qt.Key_Right and not ev.isAutoRepeat():
            if self._live_mode:
                self._right_key_down = False
                self._right_key_down_ts = 0.0
                ev.accept()
                return True
            if self._temp_boost_active:
                self._end_temp_boost()
            elif self._right_key_down:
                self._boost_hold_timer.stop()
                self.seek_relative(_SEEK_STEP_MS)
            self._right_key_down = False
            self._right_key_down_ts = 0.0
            ev.accept()
            return True
        if (
            ev.key() == Qt.Key_Space
            and ev.modifiers() == Qt.NoModifier
            and isinstance(target_obj, QAbstractButton)
            and not _is_text_entry_widget(QApplication.focusWidget())
        ):
            ev.accept()
            return True
        return False

    def _on_stage_single_click_commit(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        self.toggle_play()
        if self._is_fullscreen:
            self._reveal_fullscreen_chrome()

    def _is_player_shortcut_override(self, ev) -> bool:
        key = ev.key()
        mods = ev.modifiers()
        if key == Qt.Key_Escape and (self.is_next_countdown_active() or self._is_fullscreen):
            return True
        if mods == Qt.NoModifier and key in (
            Qt.Key_Space,
            Qt.Key_Right,
            Qt.Key_Left,
            Qt.Key_Up,
            Qt.Key_Down,
            Qt.Key_F,
            Qt.Key_A,
            Qt.Key_S,
            Qt.Key_I,
            Qt.Key_N,
            Qt.Key_P,
            Qt.Key_X,
            Qt.Key_C,
            Qt.Key_Z,
            Qt.Key_M,
            Qt.Key_B,
            Qt.Key_BracketLeft,
            Qt.Key_BracketRight,
        ):
            return True
        if mods == Qt.NoModifier and key == Qt.Key_Backslash and not self._live_mode:
            return True
        has_ctrl = bool(mods & Qt.ControlModifier)
        has_shift = bool(mods & Qt.ShiftModifier)
        has_alt = bool(mods & Qt.AltModifier)
        if has_ctrl and not has_alt and not has_shift and key in (
            Qt.Key_BracketLeft,
            Qt.Key_BracketRight,
        ):
            return True
        if mods == Qt.NoModifier and key == Qt.Key_Backslash and not self._live_mode:
            return True
        if not has_ctrl and not has_alt and (
            key in (Qt.Key_BraceLeft, Qt.Key_BraceRight)
            or (has_shift and key in (Qt.Key_BracketLeft, Qt.Key_BracketRight))
        ):
            return True
        return False

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        etype = ev.type()
        if obj in (self._top_bar, self._ctrl_bar, self._next_banner):
            if etype == QEvent.MouseMove and self._is_fullscreen:
                self._reveal_fullscreen_chrome()
        is_stage_surface = (
            (obj is self._video_widget and self._video_widget is not None)
            or (obj is self._video_viewport and self._video_viewport is not None)
            or (obj is self._stage_stack)
        )
        if is_stage_surface:
            interactive_stage = not (
                obj is self._stage_stack and self._stage_stack.currentWidget() is self._error_card
            )
            if etype == QEvent.MouseMove and self._is_fullscreen:
                self._reveal_fullscreen_chrome()
            elif etype == QEvent.Wheel:
                dy = ev.angleDelta().y() if hasattr(ev, "angleDelta") else 0
                if dy == 0 and hasattr(ev, "pixelDelta"):
                    dy = ev.pixelDelta().y()
                if dy != 0:
                    notches = int(dy / 120) if abs(dy) >= 120 else (1 if dy > 0 else -1)
                    self._step_volume(notches * 5)
                    ev.accept()
                    return True
            elif interactive_stage and etype == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
                self._ignore_next_left_release = False
                if not _is_text_entry_widget(QApplication.focusWidget()):
                    self.setFocus(Qt.MouseFocusReason)
            elif interactive_stage and etype == QEvent.MouseButtonDblClick and ev.button() == Qt.LeftButton:
                self._click_debounce_timer.stop()
                self._ignore_next_left_release = True
                self._dblclick_ts = time.monotonic()
                self.toggle_fullscreen()
                ev.accept()
                return True
            elif interactive_stage and etype == QEvent.MouseButtonRelease and ev.button() == Qt.RightButton:
                gpos = ev.globalPosition().toPoint() if hasattr(ev, "globalPosition") else QCursor.pos()
                self._open_video_context_menu(gpos)
                return True
            elif interactive_stage and etype == QEvent.MouseButtonRelease and ev.button() == Qt.LeftButton:
                now = time.monotonic()
                if self._ignore_next_left_release:
                    self._ignore_next_left_release = False
                    if (now - self._dblclick_ts) <= 0.5:
                        return True
                self._last_click_ts = now
                self._click_debounce_timer.start(180)
                if self._is_fullscreen:
                    self._reveal_fullscreen_chrome()
                return True
        if etype == QEvent.ShortcutOverride:
            if not _is_text_entry_widget(obj) and not _is_text_entry_widget(QApplication.focusWidget()):
                if self._is_player_shortcut_override(ev):
                    ev.accept()
                    return True
        elif etype == QEvent.KeyPress:
            if self._handle_player_key_press(ev, target_obj=obj):
                return True
        elif etype == QEvent.KeyRelease:
            if self._handle_player_key_release(ev, target_obj=obj):
                return True
        elif etype == QEvent.FocusOut:
            if self._temp_boost_active or self._right_key_down:
                self._end_temp_boost()
        return super().eventFilter(obj, ev)

    def event(self, ev) -> bool:  # noqa: N802
        if ev.type() == QEvent.ShortcutOverride:
            if not _is_text_entry_widget(QApplication.focusWidget()):
                if self._is_player_shortcut_override(ev):
                    ev.accept()
                    return True
        return super().event(ev)

    _MEDIA_KEY_ACTIONS: dict[object, str] = {
        Qt.Key_MediaTogglePlayPause: "toggle_play",
        Qt.Key_MediaPlay: "play",
        Qt.Key_MediaPause: "pause",
        Qt.Key_MediaNext: "next",
        Qt.Key_MediaPrevious: "previous",
        Qt.Key_MediaStop: "stop",
        Qt.Key_VolumeMute: "toggle_mute",
    }

    def _handle_media_key_event(self, event) -> bool:
        action = self._MEDIA_KEY_ACTIONS.get(event.key())
        if not action:
            return False
        owner_fn = getattr(_media_focus_mod, "active_media_owner", None)
        dispatch_fn = getattr(_media_focus_mod, "dispatch_media_action", None)
        cur_owner = owner_fn() if callable(owner_fn) else None
        my_owner = self._media_focus_owner_key()
        if cur_owner is not None:
            if cur_owner != my_owner or self._has_host_focus_manager():
                if callable(dispatch_fn) and dispatch_fn(action):
                    event.accept()
                    return True
                if cur_owner != my_owner:
                    event.accept()
                    return True
        if action == "toggle_play":
            self.toggle_play()
        elif action == "play":
            self._media_action_play()
        elif action == "pause":
            self.pause_if_playing()
        elif action == "next":
            self._request_next_channel()
        elif action == "previous":
            self._request_previous_channel()
        elif action == "stop":
            self._media_action_stop()
        elif action == "toggle_mute":
            self.toggle_mute()
        event.accept()
        return True

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._handle_player_key_press(event):
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if self._handle_player_key_release(event):
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event) -> None:  # noqa: N802
        if self._temp_boost_active or self._right_key_down:
            self._end_temp_boost()
        super().focusOutEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._is_fullscreen:
            self._reveal_fullscreen_chrome()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hide_scrub_bubble()
        super().leaveEvent(event)

    def suspend_idle_timers(self, *, flush: bool = True, remember_for_show: bool = True) -> None:
        """Stop all 9 internal QTimers + 2 player_tools QTimers on hide/close/shutdown (0% idle CPU)."""
        if not remember_for_show:
            self._suspended_timers.clear()
            self._suspended_load_rem_ms = 0
        if _qt_valid(self._vol_save_timer) and self._vol_save_timer.isActive():
            self._vol_save_timer.stop()
            if flush and not self._shut and _qt_valid(self):
                self._emit_prefs()
        if _qt_valid(self._save_timer) and self._save_timer.isActive():
            if remember_for_show:
                self._suspended_timers.add("save")
            self._save_timer.stop()
            if flush and not self._shut and _qt_valid(self):
                self._emit_progress()
        if _qt_valid(self._load_watchdog) and self._load_watchdog.isActive():
            if remember_for_show:
                rem = self._load_watchdog.remainingTime()
                self._suspended_load_rem_ms = rem if rem > 0 else self._effective_load_timeout_ms()
                self._suspended_timers.add("load")
            self._load_watchdog.stop()
        if _qt_valid(self._buffer_stall_timer) and self._buffer_stall_timer.isActive():
            if remember_for_show:
                self._suspended_timers.add("buffer_stall")
            self._buffer_stall_timer.stop()
        if _qt_valid(self._stall_timer) and self._stall_timer.isActive():
            if remember_for_show:
                self._suspended_timers.add("stall")
            self._stall_timer.stop()
        if _qt_valid(self._fs_hide_timer) and self._fs_hide_timer.isActive():
            if remember_for_show:
                self._suspended_timers.add("fs_hide")
            self._fs_hide_timer.stop()
        if _qt_valid(self._boost_hold_timer) and (
            self._boost_hold_timer.isActive() or self._temp_boost_active or self._right_key_down
        ):
            self._end_temp_boost()
        if hasattr(self, "_drag_preview_timer") and _qt_valid(self._drag_preview_timer):
            self._drag_preview_timer.stop()
        self._pending_drag_preview_ms = -1
        if hasattr(self, "_click_debounce_timer") and _qt_valid(self._click_debounce_timer):
            self._click_debounce_timer.stop()
        if hasattr(self, "_audio_sync_timer") and _qt_valid(self._audio_sync_timer):
            self._audio_sync_timer.stop()
        if _qt_valid(self._record_timer) and self._record_timer.isActive():
            if remember_for_show:
                self._suspended_timers.add("record")
            self._record_timer.stop()
        cd_timer = getattr(self, "_next_countdown_timer", None)
        if cd_timer is not None and _qt_valid(cd_timer) and hasattr(cd_timer, "stop"):
            try:
                cd_timer.stop()
            except RuntimeError:
                pass
        if hasattr(self, "_osd") and _qt_valid(self._osd):
            self._osd.stop_timer()
        if hasattr(self, "_frame_transform") and _qt_valid(self._frame_transform):
            self._frame_transform.stop_timers()
        if hasattr(self, "_sleep_timer") and _qt_valid(self._sleep_timer):
            st_tmr = getattr(self._sleep_timer, "_timer", None)
            if remember_for_show and _qt_valid(st_tmr) and st_tmr.isActive():
                self._suspended_timers.add("sleep")
            self._sleep_timer.pause_timer()

    def resume_idle_timers(self) -> None:
        """Resume suspended playback/recording/sleep timers when the player becomes visible again."""
        if self._shut or not _qt_valid(self):
            self._suspended_timers.clear()
            return
        suspended = set(self._suspended_timers)
        load_rem = self._suspended_load_rem_ms
        self._suspended_timers.clear()
        self._suspended_load_rem_ms = 0
        if not suspended:
            return
        active_stream = bool(self._cur_proxy_url or self._cur_episode is not None or self.is_playing())
        if "save" in suspended and not self._user_paused_or_stopped and active_stream:
            if _qt_valid(self._save_timer):
                self._save_timer.start()
        if "load" in suspended and not self._user_paused_or_stopped and active_stream and self._dur_ms <= 0:
            if _qt_valid(self._load_watchdog):
                self._load_watchdog.start(max(50, load_rem or self._effective_load_timeout_ms()))
        if "buffer_stall" in suspended and not self._user_paused_or_stopped and self._is_buffering_state and not self._live_mode:
            if _qt_valid(self._buffer_stall_timer):
                self._buffer_stall_timer.start(self._stall_failover_ms)
        if "stall" in suspended and not self._user_paused_or_stopped and active_stream:
            self._arm_playback_watchdogs_on_resume()
        if "fs_hide" in suspended and self._is_fullscreen and self.is_playing():
            if _qt_valid(self._fs_hide_timer):
                self._fs_hide_timer.start()
        if "record" in suspended and self.is_recording():
            self._tick_recording_label()
            if _qt_valid(self._record_timer):
                self._record_timer.start()
        if "sleep" in suspended and hasattr(self, "_sleep_timer") and _qt_valid(self._sleep_timer):
            self._sleep_timer.resume_timer()
        if hasattr(self, "_frame_transform") and _qt_valid(self._frame_transform) and self._frame_transform.active:
            self._frame_transform.sync()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._shut:
            self.resume_idle_timers()
            if self._is_fullscreen:
                self._position_fullscreen_overlays()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._hide_scrub_bubble()
        if hasattr(self, "_subtitle_overlay") and _qt_valid(self._subtitle_overlay):
            self._sub_was_visible_before_hide = not self._subtitle_overlay.isHidden()
            self._subtitle_overlay.hide()
        self.suspend_idle_timers(flush=True, remember_for_show=True)
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._is_fullscreen:
            self._position_fullscreen_overlays()
        popup_vis = (
            hasattr(self, "_scrub_bubble_popup")
            and _qt_valid(self._scrub_bubble_popup)
            and not self._scrub_bubble_popup.isHidden()
        )
        if not self._scrub_bubble.isHidden() or popup_vis:
            if self._last_scrub_hover_x is not None:
                pos = self._position_scrub_bubble_for_x(self._last_scrub_hover_x)
                bx, by = pos.x(), pos.y()
            else:
                bw = max(1, self._scrub_bubble.width())
                bh = max(1, self._scrub_bubble.height())
                min_bx, max_bx = self._horizontal_scrub_bounds(bw)
                ceil_y = self._vertical_scrub_ceiling(bh)
                min_by = self._vertical_scrub_floor(bh, ceil_y)
                pad_y = 4 if self.height() >= bh + 8 else 0
                max_by = max(min_by, self.height() - bh - pad_y)
                bx = max(min_bx, min(max_bx, self._scrub_bubble.x()))
                by = max(min_by, min(max_by, ceil_y - bh - 6))
                self._scrub_bubble.move(bx, by)
                self._scrub_bubble.raise_()
            if popup_vis:
                self._scrub_bubble_popup.show_at(self._scrub_bubble.text(), self.mapToGlobal(QPoint(bx, by)))
                self._scrub_bubble_popup.raise_()
        if self._sub_track is not None:
            self._update_subtitle_overlay(self.current_position_ms())

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        if (
            hasattr(self, "_scrub_bubble_popup")
            and _qt_valid(self._scrub_bubble_popup)
            and not self._scrub_bubble_popup.isHidden()
        ):
            self._scrub_bubble_popup.move(self.mapToGlobal(self._scrub_bubble.pos()))
        if self._sub_track is not None:
            self._update_subtitle_overlay(self.current_position_ms())

    @property
    def is_fullscreen(self) -> bool:
        return self._is_fullscreen

    def set_drawer_open_hint(self, open_flag: bool) -> None:
        self._drawer_open_hint = bool(open_flag)

    def _is_episode_drawer_open(self) -> bool:
        if self._drawer_open_hint:
            return True
        p = self.parentWidget()
        while p is not None and _qt_valid(p):
            if getattr(p, "drawer_open", False) or getattr(p, "_fs_drawer_open", False):
                return True
            drawer = getattr(p, "_fs_drawer", None) or getattr(p, "_watch_side", None)
            if drawer is not None and _qt_valid(drawer) and not drawer.isHidden():
                return True
            p = p.parentWidget()
        win = self.window()
        if win is not None and win is not self and _qt_valid(win):
            if getattr(win, "drawer_open", False):
                return True
            drawer = getattr(win, "_fs_drawer", None) or getattr(win, "_watch_side", None)
            if drawer is not None and _qt_valid(drawer) and not drawer.isHidden():
                return True
        return False

    def _should_block_fullscreen_autohide(self) -> bool:
        if self._dragging or self._cursor_over_chrome():
            return True
        if QApplication.activePopupWidget() is not None:
            return True
        if QApplication.activeModalWidget() is not None:
            return True
        if self._is_episode_drawer_open():
            return True
        return False

    def _compute_subtitle_bottom_inset_px(self) -> int:
        base_inset = 28
        if (
            self._is_fullscreen
            and hasattr(self, "_ctrl_bar")
            and _qt_valid(self._ctrl_bar)
            and not self._ctrl_bar.isHidden()
        ):
            ctrl_h = max(
                int(self._ctrl_bar.height() or 0),
                int(self._ctrl_bar.sizeHint().height() or 0),
                40 if self._live_mode else 62,
            )
            return max(base_inset, ctrl_h + 16)
        return base_inset

    def _sync_subtitle_bottom_inset(self) -> int:
        inset = self._compute_subtitle_bottom_inset_px()
        self._subtitle_bottom_inset_px = inset
        if hasattr(self, "_subtitle_overlay") and _qt_valid(self._subtitle_overlay):
            self._subtitle_overlay.set_bottom_inset(inset)
            if self._sub_track is not None or self._subtitle_overlay.text().strip():
                self._subtitle_overlay.reposition(self._stage_stack, bottom_inset_px=inset)
        return inset

    def _position_next_banner_fullscreen(self) -> None:
        if (
            not self._is_fullscreen
            or self._shut
            or not _qt_valid(self)
            or not hasattr(self, "_next_banner")
            or not _qt_valid(self._next_banner)
        ):
            return
        rect = self._stage_stack.geometry()
        if not rect.isValid() or rect.width() <= 0 or rect.height() <= 0:
            rect = self.rect()
        w = max(1, rect.width())
        h = max(1, rect.height())
        self._next_banner.ensurePolished()
        nb_hint = self._next_banner.sizeHint()
        nb_w = min(max(240, w - 32), max(410, nb_hint.width() + 12))
        nb_h = max(40, nb_hint.height())
        ctrl_visible = hasattr(self, "_ctrl_bar") and _qt_valid(self._ctrl_bar) and not self._ctrl_bar.isHidden()
        bottom_clearance = (max(40 if self._live_mode else 62, self._ctrl_bar.height()) + 14) if ctrl_visible else 20
        has_active_sub = bool(
            hasattr(self, "_subtitle_overlay")
            and _qt_valid(self._subtitle_overlay)
            and self._subtitle_overlay.text().strip()
        )
        if has_active_sub:
            sub_h = max(34, self._subtitle_overlay.height() or self._subtitle_overlay.sizeHint().height())
            bottom_clearance = max(bottom_clearance, self._subtitle_bottom_inset_px + sub_h + 10)
        top_min = rect.y() + (self._top_bar.height() + 8 if not self._top_bar.isHidden() else 12)
        nb_x = max(rect.x() + 16, rect.x() + w - nb_w - 18)
        nb_y = max(top_min, rect.y() + h - bottom_clearance - nb_h)
        self._next_banner.setGeometry(nb_x, nb_y, nb_w, nb_h)
        if not self._next_banner.isHidden():
            self._next_banner.raise_()

    def _position_fullscreen_overlays(self) -> None:
        if not self._is_fullscreen or self._shut or not _qt_valid(self):
            return
        rect = self._stage_stack.geometry()
        if not rect.isValid() or rect.width() <= 0 or rect.height() <= 0:
            rect = self.rect()
        w = max(1, rect.width())
        h = max(1, rect.height())
        top_h = min(h, max(36, self._top_bar.sizeHint().height()))
        min_ctrl_h = 40 if self._live_mode else 62
        ctrl_h = min(h, max(min_ctrl_h, self._ctrl_bar.sizeHint().height()))
        self._top_bar.setGeometry(rect.x(), rect.y(), w, top_h)
        self._ctrl_bar.setGeometry(rect.x(), max(rect.y(), rect.y() + h - ctrl_h), w, ctrl_h)
        self._top_bar.raise_()
        self._ctrl_bar.raise_()
        self._sync_subtitle_bottom_inset()
        self._position_next_banner_fullscreen()
        self._raise_scrub_bubble_if_active()

    def set_fullscreen_state(self, active: bool) -> None:
        """Apply zero-jump fullscreen overlay state WITHOUT touching QVideoWidget's parent/HWND."""
        self._is_fullscreen = bool(active)
        self.fs_btn.setText("退出全屏" if self._is_fullscreen else "全屏")
        self.fs_btn.setIcon(studio_theme.icon("minimize" if self._is_fullscreen else "maximize", "text", 14))
        self.top_back_btn.setToolTip("退出全屏并返回" if self._is_fullscreen else "停止并返回")
        self.fs_drawer_btn.setVisible(self._is_fullscreen and not self._hides("episodes"))
        self.widescreen_btn.setVisible(
            not self._is_fullscreen and not self._live_mode and not self._hides("widescreen")
        )
        t = studio_theme.token
        if self._is_fullscreen:
            if self._root_lay.indexOf(self._top_bar) >= 0:
                self._root_lay.removeWidget(self._top_bar)
            if self._root_lay.indexOf(self._next_banner) >= 0:
                self._root_lay.removeWidget(self._next_banner)
            if self._root_lay.indexOf(self._ctrl_bar) >= 0:
                self._root_lay.removeWidget(self._ctrl_bar)
            top_lay = self._top_bar.layout()
            if top_lay is not None:
                top_lay.setContentsMargins(12, 5, 12, 5)
            self._ctrl_lay.setContentsMargins(14, 4, 14, 8)
            self._root_lay.setContentsMargins(0, 0, 0, 0)
            self._root_lay.setSpacing(0)
            self._stage_stack.setStyleSheet(f"background: {t('bg')}; border-radius: 0px;")
            self._refresh_chrome_bar_styles()
            self._refresh_next_banner_style()
            self._root_lay.activate()
            self._position_fullscreen_overlays()
            self._reveal_fullscreen_chrome()
        else:
            self._fs_hide_timer.stop()
            if self._video_widget is not None:
                self._video_widget.unsetCursor()
            if self._video_viewport is not None and _qt_valid(self._video_viewport):
                self._video_viewport.unsetCursor()
            self._stage_stack.unsetCursor()
            top_lay = self._top_bar.layout()
            if top_lay is not None:
                top_lay.setContentsMargins(2, 0, 2, 0)
            self._ctrl_lay.setContentsMargins(4, 4, 4, 2)
            if self._root_lay.indexOf(self._top_bar) < 0:
                self._root_lay.insertWidget(0, self._top_bar)
            if self._root_lay.indexOf(self._next_banner) < 0:
                stage_idx = self._root_lay.indexOf(self._stage_stack)
                self._root_lay.insertWidget(stage_idx + 1 if stage_idx >= 0 else 1, self._next_banner)
            if self._root_lay.indexOf(self._ctrl_bar) < 0:
                self._root_lay.addWidget(self._ctrl_bar)
            self._top_bar.show()
            self._ctrl_bar.show()
            self._root_lay.setContentsMargins(10, 10, 10, 10)
            self._root_lay.setSpacing(4)
            self._stage_stack.setStyleSheet(
                f"background: {t('surface')}; border: 1px solid {t('qss_border')}; border-radius: 10px;"
            )
            self._refresh_chrome_bar_styles()
            self._refresh_next_banner_style()
            self._root_lay.activate()
            self._sync_subtitle_bottom_inset()

    def _cursor_over_chrome(self) -> bool:
        try:
            gpos = QCursor.pos()
            for bar in (self._top_bar, self._ctrl_bar, self._next_banner):
                if bar.isVisible() and bar.rect().contains(bar.mapFromGlobal(gpos)):
                    return True
        except Exception as exc:
            _diag_log("E_CURSOR_CHECK", exc, warn=False)
        return False

    def _reveal_fullscreen_chrome(self) -> None:
        if not self._is_fullscreen:
            return
        if self._video_widget is not None:
            self._video_widget.unsetCursor()
        if self._video_viewport is not None and _qt_valid(self._video_viewport):
            self._video_viewport.unsetCursor()
        self._stage_stack.unsetCursor()
        self._top_bar.show()
        self._ctrl_bar.show()
        self._position_fullscreen_overlays()
        self._top_bar.raise_()
        self._ctrl_bar.raise_()
        if not self._next_banner.isHidden():
            self._next_banner.raise_()
        self._raise_scrub_bubble_if_active()
        if self.is_playing():
            self._fs_hide_timer.start(2600)
        else:
            self._fs_hide_timer.stop()

    def _hide_fullscreen_chrome(self) -> None:
        if not self._is_fullscreen or not self.is_playing() or self._dragging:
            return
        if self._should_block_fullscreen_autohide():
            self._fs_hide_timer.start(2600)
            return
        self._hide_scrub_bubble()
        self._top_bar.hide()
        self._ctrl_bar.hide()
        self._sync_subtitle_bottom_inset()
        self._position_next_banner_fullscreen()
        if self._video_widget is not None:
            self._video_widget.setCursor(Qt.BlankCursor)
        if self._video_viewport is not None and _qt_valid(self._video_viewport):
            self._video_viewport.setCursor(Qt.BlankCursor)
        self._stage_stack.setCursor(Qt.BlankCursor)

    def toggle_fullscreen(self) -> None:
        target = not self._is_fullscreen
        self.set_fullscreen_state(target)
        self.fullscreen_toggled.emit(target)

    def exit_fullscreen(self) -> None:
        if not self._is_fullscreen:
            return
        self.set_fullscreen_state(False)
        self.fullscreen_toggled.emit(False)

    def last_valid_position_ms(self) -> int:
        return 0 if self._live_mode else max(0, int(self._last_valid_pos_ms or 0))

    def _raw_mp_position_ms(self) -> int:
        if self._mp is None or not _qt_valid(self._mp):
            return 0
        try:
            return max(0, int(self._mp.position()))
        except Exception as exc:
            _diag_log("E_PLAYBACK_QUERY", exc, warn=False)
            return 0

    def current_position_ms(self) -> int:
        raw = self._raw_mp_position_ms()
        if raw > 0:
            return raw
        if not self._live_mode and self._last_valid_pos_ms > 0 and (
            self._failover_pending or self._auto_failover_seeking
        ):
            return int(self._last_valid_pos_ms)
        return 0

    def _vod_failover_pos_ms(self, resume_ms: int = 0) -> int:
        if self._live_mode:
            return 0
        raw_pos = self._raw_mp_position_ms()
        mp_cand = self._pending_seek_ms if self._resume_unfinished() else raw_pos
        pending_cand = (
            int(self._pending_seek_ms or 0)
            if (self._dur_ms <= 0 or self._resume_unfinished())
            else 0
        )
        return max(
            0,
            int(resume_ms or 0),
            int(self._last_valid_pos_ms or 0),
            pending_cand,
            int(mp_cand or 0),
        )

    def is_playing(self) -> bool:
        if self._mp is None or not _qt_valid(self._mp):
            return False
        from ..music_player import multimedia

        mm = multimedia()
        if mm is None:
            return False
        QMediaPlayer, _ = mm
        try:
            return self._mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        except Exception as exc:
            _diag_log("E_PLAYBACK_QUERY", exc, warn=False)
            return False

    def _open_video_context_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("暂停" if self.is_playing() else "播放").triggered.connect(self.toggle_play)
        menu.addAction("截取当前画面 (S)").triggered.connect(self.capture_screenshot)
        menu.addAction(f"切换画面比例 (A)（当前：{self._ASPECTS[self._aspect_idx][1]}）").triggered.connect(self._cycle_aspect)
        self._populate_pro_tools_menus(menu)
        menu.addSeparator()
        self._populate_dlna_menu_actions(menu)
        menu.addSeparator()
        if self._live_mode:
            menu.addAction("上一个频道 (P)").triggered.connect(self.previous_channel_requested.emit)
            menu.addAction("下一个频道 (N)").triggered.connect(self.next_channel_requested.emit)
            menu.addAction("频道列表").triggered.connect(self.channel_list_requested.emit)
        elif not self._hides("episodes"):
            menu.addAction("上一集 (P)").triggered.connect(self.prev_episode_requested.emit)
            menu.addAction("下一集 (N)").triggered.connect(self.next_episode_requested.emit)
        menu.addSeparator()
        if self._cur_episode is not None:
            if not self._hides("copy_url"):
                menu.addAction("复制源流地址").triggered.connect(self._copy_stream_url)
            if not self._hides("download"):
                menu.addAction("离线缓存当前频道" if self._live_mode else "离线缓存本集").triggered.connect(
                    self._emit_download_current
                )
        menu.addAction("外置播放器打开").triggered.connect(self._open_in_external_player)
        menu.addAction("退出全屏 (Esc)" if self._is_fullscreen else "全屏播放 (F)").triggered.connect(self.toggle_fullscreen)
        try:
            menu.exec(global_pos)
        finally:
            if _qt_valid(menu):
                menu.deleteLater()

    def _copy_stream_url(self) -> None:
        if self._cur_episode is None or self._hides("copy_url"):
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._cur_episode.url)
            self.show_osd("已复制视频流地址")
            self.status_message.emit("已复制当前视频流地址到剪贴板")

    @property
    def privacy_mode(self) -> bool:
        return self._is_screenshot_privacy_mode()

    def set_privacy_mode(self, enabled: bool) -> None:
        self._privacy_mode = bool(enabled)

    def _is_screenshot_privacy_mode(self) -> bool:
        if self._privacy_mode or getattr(self, "screenshot_clipboard_only", False):
            return True
        if self._has_db_player_window_ancestor():
            return True
        return False

    def _grab_current_frame_image(self, *, apply_transform: bool = True) -> QImage | None:
        img = None
        from_sink = False
        try:
            if (
                self._mp is not None
                and _qt_valid(self._mp)
                and hasattr(self._mp, "videoSink")
                and self._mp.videoSink() is not None
            ):
                vf = self._mp.videoSink().videoFrame()
                if vf is not None and vf.isValid():
                    cand = vf.toImage()
                    if not cand.isNull():
                        img = cand
                        from_sink = True
        except Exception as exc:
            _diag_log("E_SCREENSHOT_SINK", exc)
            img = None
        if img is None:
            grab_target = (
                self._video_widget
                if (self._video_widget is not None and _qt_valid(self._video_widget))
                else (self._video_viewport if (self._video_viewport is not None and _qt_valid(self._video_viewport)) else None)
            )
            if grab_target is not None:
                try:
                    pix = grab_target.grab()
                    if not pix.isNull():
                        img = pix.toImage()
                except Exception as exc:
                    _diag_log("E_SCREENSHOT_GRAB", exc)
                    img = None
        if img is not None and not img.isNull() and apply_transform and self._frame_transform.active:
            already_widget_transformed = (
                not from_sink
                and getattr(self._frame_transform, "_mp", None) is not None
                and getattr(self._frame_transform, "_target", None) is not None
            )
            if not already_widget_transformed:
                img = _apply_frame_transform_to_image(
                    img,
                    rotate_deg=self._frame_transform.rotation,
                    mirror_h=self._frame_transform.mirrored,
                    mirror_v=False,
                )
        return img

    def capture_screenshot(self, *, clipboard_only: bool | None = None) -> str:
        """Capture native transformed frame to clipboard and atomically save (clipboard-only in privacy mode)."""
        if self._shut or not _qt_valid(self):
            return ""
        has_surface = self._video_widget is not None or self._video_viewport is not None or (
            self._mp is not None and _qt_valid(self._mp) and hasattr(self._mp, "videoSink") and self._mp.videoSink() is not None
        )
        if self._cur_item is None or not has_surface:
            self._last_diag_code = "E_SCREENSHOT_EMPTY"
            _diag_log("E_SCREENSHOT_EMPTY", "no active video item or video widget")
            self.show_osd("当前没有可截图的视频画面")
            self.status_message.emit("截图失败（E_SCREENSHOT_EMPTY）：当前没有可截图的视频画面")
            return ""
        img = self._grab_current_frame_image(apply_transform=True)
        if img is None or img.isNull():
            self._last_diag_code = "E_SCREENSHOT_EMPTY"
            _diag_log("E_SCREENSHOT_EMPTY", "video frame not ready")
            self.show_osd("截图失败：画面尚未就绪")
            self.status_message.emit("截图失败（E_SCREENSHOT_EMPTY）：画面尚未就绪")
            return ""

        cb = QGuiApplication.clipboard()
        if cb is not None:
            try:
                cb.setImage(img)
            except Exception as exc:
                _diag_log("E_SCREENSHOT_CLIPBOARD", exc, warn=False)

        is_privacy = bool(clipboard_only) if clipboard_only is not None else self._is_screenshot_privacy_mode()
        if is_privacy:
            self.show_osd("已复制截图到剪贴板", duration_ms=1600)
            self.status_message.emit("截图已复制到剪贴板（隐私模式）")
            return "clipboard"

        png_bytes = _encode_qimage_png(img)
        if not png_bytes:
            self._last_diag_code = "E_SCREENSHOT_ENCODE"
            _diag_log("E_SCREENSHOT_ENCODE", "QImage PNG encoding returned empty bytes")
            self.show_osd("截图保存失败")
            self.status_message.emit("保存截图失败（E_SCREENSHOT_ENCODE）：无法编码 PNG 图像")
            return ""
        base_out = None
        if self._host is not None and hasattr(self._host, "s") and getattr(self._host.s, "out_dir", ""):
            base_out = Path(str(self._host.s.out_dir)) / "CinemaScreenshots"
        if base_out is None:
            base_out = Path.home() / "Pictures" / "COZONE"
        try:
            safe_title = (
                "".join(c if c.isalnum() or "\u4e00" <= c <= "\u9fff" else "_" for c in self._cur_item.title)[:32]
                .strip("_")
                or "cinema"
            )
            ts_str = _fmt_ms(self.current_position_ms()).replace(":", "-")
            if self.screenshot_name_for is not None:
                raw_name = str(self.screenshot_name_for() or "")
                safe_title = "".join(c if c.isalnum() or c in "-_" else "_" for c in raw_name)[:64].strip("_") or "shot"
            raw_fp = base_out / f"{safe_title}_{ts_str}_{int(time.time()) % 10000}.png"
            planned_fp = plan_nonconflicting_path(raw_fp)
            if self.screenshot_confirm is not None and not self.screenshot_confirm(str(planned_fp)):
                return ""
            final_fp = atomic_write_bytes(planned_fp, png_bytes, allow_overwrite=False, min_bytes=8)
            self.show_osd(f"已复制并保存截图：{final_fp.name}", duration_ms=1800)
            self.status_message.emit(f"截图已复制并保存：{final_fp}")
            return str(final_fp)
        except Exception as exc:
            self._last_diag_code = "E_SCREENSHOT_SAVE"
            _diag_log("E_SCREENSHOT_SAVE", exc)
            self.show_osd("保存截图失败")
            self.status_message.emit(f"保存截图失败（E_SCREENSHOT_SAVE）：{exc}")
        return ""

    def export_contact_sheet(
        self,
        dest_path: Path | str,
        frames: Sequence[QImage] | None = None,
        *,
        cols: int = 3,
    ) -> str:
        """Atomically render and export a contact-sheet PNG without overwriting existing files."""
        if self._shut or not _qt_valid(self):
            return ""
        imgs = [im for im in (frames or ()) if isinstance(im, QImage) and not im.isNull()]
        if not imgs:
            cur = self._grab_current_frame_image()
            if cur is not None and not cur.isNull():
                imgs = [cur]
        if not imgs:
            self._last_diag_code = "E_CONTACT_SHEET_EXPORT"
            _diag_log("E_CONTACT_SHEET_EXPORT", "no valid frames available")
            self.show_osd("导出缩略图失败：无有效画面")
            self.status_message.emit("导出缩略图失败（E_CONTACT_SHEET_EXPORT）：无有效画面")
            return ""
        col_n = max(1, min(6, int(cols or 3)))
        row_n = (len(imgs) + col_n - 1) // col_n
        cell_w = max(80, min(480, imgs[0].width()))
        cell_h = max(45, min(270, imgs[0].height()))
        gap = 8
        sheet_w = col_n * cell_w + (col_n + 1) * gap
        sheet_h = row_n * cell_h + (row_n + 1) * gap
        sheet = QImage(sheet_w, sheet_h, QImage.Format_ARGB32)
        sheet.fill(QColor(studio_theme.token("bg")))
        p = QPainter(sheet)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        for idx, frame_img in enumerate(imgs):
            r, c = divmod(idx, col_n)
            x = gap + c * (cell_w + gap)
            y = gap + r * (cell_h + gap)
            scaled = frame_img.scaled(cell_w, cell_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            ox = x + (cell_w - scaled.width()) // 2
            oy = y + (cell_h - scaled.height()) // 2
            p.drawImage(ox, oy, scaled)
        p.end()
        png_bytes = _encode_qimage_png(sheet)
        if not png_bytes:
            self._last_diag_code = "E_CONTACT_SHEET_EXPORT"
            _diag_log("E_CONTACT_SHEET_EXPORT", "failed to encode contact sheet PNG")
            self.show_osd("导出缩略图失败")
            self.status_message.emit("导出缩略图失败（E_CONTACT_SHEET_EXPORT）：PNG 编码失败")
            return ""
        try:
            out_path = atomic_write_bytes(dest_path, png_bytes, allow_overwrite=False, min_bytes=8)
        except Exception as exc:
            self._last_diag_code = "E_CONTACT_SHEET_EXPORT"
            _diag_log("E_CONTACT_SHEET_EXPORT", exc)
            self.show_osd("导出缩略图失败")
            self.status_message.emit(f"导出缩略图失败（E_CONTACT_SHEET_EXPORT）：{exc}")
            return ""
        self.show_osd(f"已导出缩略图：{out_path.name}", duration_ms=1800)
        self.status_message.emit(f"缩略图已导出：{out_path}")
        return str(out_path)

    @property
    def prefetch_generation(self) -> int:
        with self._prewarm_lock:
            return int(self._prefetch_gen)

    def prewarmed_next_info(self) -> dict[str, object]:
        with self._prewarm_lock:
            ep_u, p_u = self._prewarmed_next
            gen, ts = self._prewarmed_next_meta
            return {
                "episode_url": ep_u,
                "proxy_url": p_u,
                "episode_name": self._prefetch_ep_name,
                "target_url": self._prefetch_target_url,
                "generation": int(self._prefetch_gen),
                "cached_generation": int(gen),
                "created_at": float(ts),
                "inflight": bool(self._prefetch_inflight),
            }

    def _effective_episode_end_ms(self) -> int:
        if self._live_mode or self._dur_ms <= 0:
            return 0
        outro_ms = int(self._skip_outro_sec) * 1000
        intro_ms = int(self._skip_intro_sec) * 1000
        if outro_ms > 0 and self._dur_ms > outro_ms + max(5_000, intro_ms):
            return self._dur_ms - outro_ms
        return self._dur_ms

    def _should_prewarm_next(self, pos_ms: int, eff_end_ms: int) -> bool:
        if eff_end_ms <= 0 or pos_ms <= 0:
            return False
        return (
            pos_ms >= int(eff_end_ms * NEXT_EPISODE_PREFETCH_RATIO)
            or (eff_end_ms - pos_ms) <= NEXT_EPISODE_PREFETCH_WINDOW_MS
        )

    def _current_episode_auto_next_key(self) -> str:
        item_k = str(getattr(self._cur_item, "key", "") or "")
        ep = self._cur_episode
        ep_u = str(getattr(ep, "url", "") or "")
        ep_idx = int(getattr(ep, "index", -1) if ep is not None else -1)
        ep_name = str(getattr(ep, "name", "") or "")
        if not (item_k or ep_u or ep_name):
            return ""
        return f"{item_k}|{ep_idx}|{ep_name}|{ep_u}"

    def _is_auto_next_cancelled_for_current_ep(self) -> bool:
        cur_key = self._current_episode_auto_next_key()
        return bool(cur_key and self._cancelled_auto_next_ep == cur_key)

    def is_next_countdown_active(self) -> bool:
        if self._shut or not _qt_valid(self):
            return False
        tmr = getattr(self, "_next_countdown_timer", None)
        return bool(self._next_countdown_remaining > 0 or (tmr is not None and _qt_valid(tmr) and tmr.isActive()))

    def _render_next_countdown_banner(self) -> None:
        if self._shut or not _qt_valid(self) or not hasattr(self, "_next_banner") or not _qt_valid(self._next_banner):
            return
        with self._prewarm_lock:
            warm_ready = bool(self._prewarmed_next[1])
            ep_name = self._next_countdown_ep_name or self._prefetch_ep_name
        if not ep_name:
            next_ep = self._find_next_episode_on_current_route()
            ep_name = next_ep.name if next_ep is not None else "下一集"
        suffix = "（已预热）" if warm_ready else ""
        if self._next_countdown_remaining > 0:
            self._next_banner_lbl.setText(
                f"{self._next_countdown_remaining} 秒后自动连播「{ep_name}」{suffix}"
            )
        else:
            self._next_banner_lbl.setText(f"片尾将连播「{ep_name}」{suffix}")
        self._next_banner_go_btn.setText("立即播放 (N)")
        self._next_banner_cancel_btn.setText("取消连播 (Esc)")
        self._refresh_next_banner_style()
        self._next_banner.show()
        if self._is_fullscreen:
            self._position_next_banner_fullscreen()

    def start_next_episode_countdown(
        self,
        next_ep_name: str = "",
        *,
        seconds: int = NEXT_EPISODE_COUNTDOWN_SECONDS,
        from_outro: bool = False,
    ) -> bool:
        """Start the 5..1s cancellable auto-next countdown banner (floating cleanly in fullscreen)."""
        if (
            self._shut
            or not _qt_valid(self)
            or self._live_mode
            or not self._auto_next
            or self._sleep_timer.mode == "end"
            or self._is_auto_next_cancelled_for_current_ep()
        ):
            return False
        ep_name = str(next_ep_name or "").strip()
        if not ep_name:
            nxt = self._find_next_episode_on_current_route()
            ep_name = nxt.name if nxt is not None else self._prefetch_ep_name
        if not ep_name:
            return False
        self._next_countdown_ep_name = ep_name
        self._next_countdown_remaining = max(1, int(seconds or NEXT_EPISODE_COUNTDOWN_SECONDS))
        self._next_countdown_from_outro = bool(from_outro)
        self._render_next_countdown_banner()
        if _qt_valid(self._next_countdown_timer):
            self._next_countdown_timer.start(1000)
        return True

    def _cancel_next_countdown(self, *, suppress_episode: bool = False, announce: bool = False) -> bool:
        was_active = self.is_next_countdown_active()
        if hasattr(self, "_next_countdown_timer") and _qt_valid(self._next_countdown_timer):
            self._next_countdown_timer.stop()
        self._next_countdown_remaining = 0
        self._next_countdown_ep_name = ""
        self._next_countdown_from_outro = False
        if suppress_episode:
            cur_key = self._current_episode_auto_next_key()
            if cur_key:
                self._cancelled_auto_next_ep = cur_key
        if not self._shut and _qt_valid(self) and hasattr(self, "_next_banner") and _qt_valid(self._next_banner):
            self._next_banner.hide()
        if announce and not self._shut and _qt_valid(self):
            self.show_osd("已取消本集自动连播", duration_ms=1600)
        return was_active or suppress_episode

    def cancel_next_episode_countdown(self, *, suppress_episode: bool = True, announce: bool = True) -> bool:
        """Cancel the 5s auto-next countdown for THIS episode only without mutating global _auto_next."""
        banner_visible = (
            hasattr(self, "_next_banner")
            and _qt_valid(self._next_banner)
            and not self._next_banner.isHidden()
        )
        if not self.is_next_countdown_active() and not banner_visible:
            return False
        return self._cancel_next_countdown(suppress_episode=suppress_episode, announce=announce)

    def _on_next_countdown_tick(self) -> None:
        if (
            self._shut
            or not _qt_valid(self)
            or self._live_mode
            or self._user_paused_or_stopped
            or not self._auto_next
            or self._sleep_timer.mode == "end"
            or self._is_auto_next_cancelled_for_current_ep()
        ):
            self._cancel_next_countdown(suppress_episode=False, announce=False)
            return
        self._next_countdown_remaining -= 1
        if self._next_countdown_remaining > 0:
            self._render_next_countdown_banner()
            return
        from_outro = self._next_countdown_from_outro
        self._cancel_next_countdown(suppress_episode=False, announce=False)
        if from_outro:
            self._outro_triggered = True
        self._advance_to_next_episode_or_emit(from_outro=from_outro)

    def _on_next_banner_play_now(self) -> None:
        from_outro = self._next_countdown_from_outro
        self._cancel_next_countdown(suppress_episode=False, announce=False)
        has_handler = False
        try:
            has_handler = self.receivers(SIGNAL("next_episode_requested()")) > 0
        except Exception as exc:
            _diag_log("E_NEXT_SIGNAL_CHECK", exc, warn=False)
            has_handler = False
        self.next_episode_requested.emit()
        if not has_handler:
            self._advance_to_next_episode_or_emit(from_outro=from_outro)

    def _on_next_banner_cancel_clicked(self) -> None:
        self.cancel_next_episode_countdown(suppress_episode=True, announce=True)

    def cancel_next_episode_prefetch(self, *, reset_emitted: bool = True) -> int:
        """Invalidate pending/cached next-episode prefetch via generation token & release proxy session."""
        with self._prewarm_lock:
            self._prefetch_gen += 1
            new_gen = self._prefetch_gen
            stale_url = self._prewarmed_next[1]
            fut = self._prefetch_future
            self._prefetch_future = None
            self._prewarmed_next = ("", "")
            self._prewarmed_next_meta = (0, 0.0)
            self._prefetch_target_url = ""
            self._prefetch_ep_name = ""
            self._prefetch_inflight.clear()
        if reset_emitted:
            self._prewarm_next_emitted = False
            try:
                self._cancel_next_countdown(suppress_episode=False, announce=False)
            except TypeError:
                self._cancel_next_countdown(by_user=False)
        if fut is not None:
            try:
                fut.cancel()
            except Exception as exc:
                _diag_log("E_PREFETCH_CANCEL", exc, warn=False)
        if stale_url:
            self._cancel_proxy_stream(stale_url)
        return new_gen

    def _on_prefetch_ready_ui(self, ep_url: str, proxy_url: str) -> None:
        if self._shut or not _qt_valid(self) or self._live_mode or not proxy_url:
            return
        with self._prewarm_lock:
            cur_ep_u, cur_p_u = self._prewarmed_next
            ep_name = self._prefetch_ep_name
        if cur_ep_u != ep_url or cur_p_u != proxy_url:
            return
        if (
            self._auto_next
            and self._sleep_timer.mode != "end"
            and not self._is_auto_next_cancelled_for_current_ep()
            and ep_name
        ):
            self._render_next_countdown_banner()

    def prewarm_next_episode(
        self,
        ep_url: str,
        *,
        headers: dict[str, str] | None = None,
        background: bool = True,
        episode_name: str = "",
    ) -> str:
        """Low-priority background prefetch of next episode's M3U8 manifest & proxy session with generation cancellation."""
        u = str(ep_url or "").strip()
        if not u or self._shut or u.lower().startswith("file:"):
            return ""
        now = time.monotonic()
        stale_to_cancel = ""
        old_fut = None
        with self._prewarm_lock:
            cur_ep_u, cur_p_u = self._prewarmed_next
            _meta_gen, meta_ts = self._prewarmed_next_meta
            if (
                cur_ep_u == u
                and cur_p_u
                and (meta_ts <= 0.0 or (now - meta_ts) < NEXT_EPISODE_PREFETCH_TTL_S)
            ):
                if episode_name and not self._prefetch_ep_name:
                    self._prefetch_ep_name = str(episode_name)
                return cur_p_u
            if u in self._prefetch_inflight and self._prefetch_target_url == u:
                if episode_name and not self._prefetch_ep_name:
                    self._prefetch_ep_name = str(episode_name)
                return ""
            if cur_p_u and cur_ep_u != u:
                stale_to_cancel = cur_p_u
                self._prewarmed_next = ("", "")
                self._prewarmed_next_meta = (0, 0.0)
            if self._prefetch_target_url and self._prefetch_target_url != u:
                old_fut = self._prefetch_future
                self._prefetch_future = None
            self._prefetch_gen += 1
            gen = self._prefetch_gen
            self._prefetch_target_url = u
            self._prefetch_ep_name = str(episode_name or self._prefetch_ep_name or "")
            self._prefetch_inflight.add(u)

        if old_fut is not None:
            try:
                old_fut.cancel()
            except Exception as exc:
                _diag_log("E_PREFETCH_CANCEL", exc, warn=False)
        if stale_to_cancel:
            self._cancel_proxy_stream(stale_to_cancel)

        proxy_addr = None
        trusted_proxy = None
        is_live = bool(self._live_mode)
        filter_ads = bool(self._filter_ads)
        hdrs_copy = dict(headers) if headers else None
        if is_live:
            trusted_proxy = self._live_proxy
        elif self._host is not None and hasattr(self._host, "s"):
            try:
                proxy_addr = self._host.s.proxy_for("sites") or None
            except Exception as exc:
                _diag_log("E_PREWARM_PROXY", exc, warn=False)
                proxy_addr = None

        result_box: list[str] = [""]

        def _bg_prewarm() -> None:
            if background:
                _lower_current_thread_priority()
            created_purl = ""
            stale_old = ""
            accepted = False
            try:
                with self._prewarm_lock:
                    if self._shut or gen != self._prefetch_gen:
                        return
                created_purl = self._proxy.prewarm_next_stream(
                    u,
                    headers=hdrs_copy,
                    proxy=proxy_addr,
                    filter_ads=filter_ads,
                    ad_strip=filter_ads,
                    public_only=is_live,
                    trusted_proxy=trusted_proxy,
                )
                with self._prewarm_lock:
                    if self._shut or gen != self._prefetch_gen or not created_purl:
                        return
                    prev_p = self._prewarmed_next[1]
                    if prev_p and prev_p != created_purl:
                        stale_old = prev_p
                    self._prewarmed_next = (u, created_purl)
                    self._prewarmed_next_meta = (gen, time.monotonic())
                    result_box[0] = created_purl
                    accepted = True
            except Exception as exc:
                _diag_log("E_PREWARM_BG", exc, warn=False)
            finally:
                with self._prewarm_lock:
                    self._prefetch_inflight.discard(u)
                    if not accepted and self._prefetch_target_url == u and gen == self._prefetch_gen:
                        self._prefetch_target_url = ""
                if not accepted and created_purl:
                    self._cancel_proxy_stream(created_purl)
                if stale_old:
                    self._cancel_proxy_stream(stale_old)
                if accepted and created_purl and not self._shut and _qt_valid(self):
                    try:
                        self.next_episode_prefetched.emit(u, created_purl)
                    except RuntimeError:
                        pass

        if not background:
            _bg_prewarm()
            return result_box[0]

        pool = getattr(self._proxy, "_prefetch_pool", None)
        if pool is not None:
            try:
                fut = pool.submit(_bg_prewarm)
                with self._prewarm_lock:
                    if gen == self._prefetch_gen:
                        self._prefetch_future = fut
                return result_box[0]
            except RuntimeError:
                pass
        th = threading.Thread(target=_bg_prewarm, name="cozone-ep-prefetch", daemon=True)
        th.start()
        return result_box[0]

    def prefetch_next_episode(self, *, background: bool = True) -> str:
        """Prefetch the next episode on the current route in the background."""
        if self._live_mode or self._shut:
            return ""
        next_ep = self._find_next_episode_on_current_route()
        if next_ep is None or not next_ep.url:
            return ""
        self.show_next_episode_banner(next_ep.name)
        return self.prewarm_next_episode(
            next_ep.url,
            headers=self._cur_headers,
            background=background,
            episode_name=next_ep.name,
        )

    def _maybe_schedule_self_next_prefetch(self) -> None:
        if self._live_mode or self._shut or not self._auto_next or self._sleep_timer.mode == "end":
            return
        next_ep = self._find_next_episode_on_current_route()
        if next_ep is None or not next_ep.url or next_ep.url.lower().startswith("file:"):
            return
        with self._prewarm_lock:
            if self._prefetch_target_url == next_ep.url or self._prewarmed_next[0] == next_ep.url:
                if next_ep.name and not self._prefetch_ep_name:
                    self._prefetch_ep_name = next_ep.name
                return
        self.show_next_episode_banner(next_ep.name)
        self.prewarm_next_episode(
            next_ep.url,
            headers=self._cur_headers,
            background=True,
            episode_name=next_ep.name,
        )

    def prewarm_live_channel(self, url: str, *, headers: dict[str, str] | None = None) -> str:
        """Background-prewarm a live channel's manifest + edge segments off the GUI thread (TTL 18s)."""
        u = str(url or "").strip()
        if not u or self._shut:
            return ""
        trusted_proxy = self._live_proxy
        pool_key = (u, str(trusted_proxy or ""))
        now = time.monotonic()
        with self._prewarm_lock:
            cached = self._prewarmed_pool.get(pool_key)
            if cached is not None and (now - cached[1]) < 18.0:
                self._prewarmed_pool.move_to_end(pool_key)
                return cached[0]
            if pool_key in self._prewarm_inflight:
                return ""
            self._prewarm_inflight.add(pool_key)

        hdrs_copy = dict(headers) if headers else None
        filter_ads = self._filter_ads
        result_box: list[str] = [""]

        def _bg_prewarm() -> None:
            try:
                if self._shut:
                    return
                purl = self._proxy.prewarm_next_stream(
                    u,
                    headers=hdrs_copy,
                    proxy=None,
                    filter_ads=filter_ads,
                    public_only=True,
                    trusted_proxy=trusted_proxy,
                )
                if not purl or self._shut:
                    return
                ts = time.monotonic()
                with self._prewarm_lock:
                    self._prewarmed_pool[pool_key] = (purl, ts)
                    self._prewarmed_pool.move_to_end(pool_key)
                    while len(self._prewarmed_pool) > 4:
                        self._prewarmed_pool.popitem(last=False)
                    self._prewarmed_next = (u, purl)
                result_box[0] = purl
            except Exception as exc:
                _diag_log("E_PREWARM_BG", exc, warn=False)
            finally:
                with self._prewarm_lock:
                    self._prewarm_inflight.discard(pool_key)

        pool = getattr(self._proxy, "_prefetch_pool", None)
        if pool is not None:
            try:
                pool.submit(_bg_prewarm)
            except RuntimeError:
                with self._prewarm_lock:
                    self._prewarm_inflight.discard(pool_key)
        else:
            th = threading.Thread(target=_bg_prewarm, name="og-live-prewarm", daemon=True)
            th.start()
        return result_box[0]

    def _mark_route_tried(self, item: CinemaItem | None, route: PlayRoute | None) -> None:
        if item is None or route is None:
            return
        self._tried_failover_route_keys.add((str(route.source_id or ""), str(route.name or "")))
        for idx, rt in enumerate(item.routes):
            if rt is route or (rt.source_id == route.source_id and rt.name == route.name):
                self._tried_failover_routes.add(idx)

    def _find_next_untried_backup_route(self) -> tuple[int, PlayRoute, PlayEpisode] | None:
        if self._live_mode or self._cur_item is None or self._cur_episode is None:
            return None
        routes = self._cur_item.routes
        if len(routes) <= 1:
            return None
        if self._cur_route is not None:
            self._mark_route_tried(self._cur_item, self._cur_route)
        exclude = set(self._tried_failover_routes)
        exclude.update(
            idx
            for idx, rt in enumerate(routes)
            if (str(rt.source_id or ""), str(rt.name or "")) in self._tried_failover_route_keys
        )
        cur_route_eps = len(self._cur_route.episodes) if self._cur_route is not None else 0
        ranked = rank_backup_routes(
            routes,
            self._cur_episode,
            exclude=exclude,
            fallback_idx=max(0, int(getattr(self._cur_episode, "index", 0) or 0)),
            single_feature=cur_route_eps <= 1,
        )
        if not ranked:
            return None
        best_idx, ep_idx = ranked[0]
        best_rt = routes[best_idx]
        return (best_idx, best_rt, best_rt.episodes[ep_idx])

    def adopt_route_metadata(self, item: CinemaItem, route: PlayRoute, episode: PlayEpisode) -> None:
        """Swap in richer item/route metadata for the episode already playing, without touching the media."""
        if self._live_mode or self._cur_episode is None or episode.url != self._cur_episode.url:
            return
        self._cur_item = item
        self._cur_route = route
        self._cur_episode = episode
        self._sync_route_pill()

    def _has_untried_backup_route(self) -> bool:
        return self._find_next_untried_backup_route() is not None

    def _find_next_episode_on_current_route(self) -> PlayEpisode | None:
        if self._live_mode or self._cur_route is None or self._cur_episode is None:
            return None
        eps = self._cur_route.episodes
        if len(eps) <= 1:
            return None
        cur_idx = -1
        for idx, ep in enumerate(eps):
            if ep is self._cur_episode or (ep.url and ep.url == self._cur_episode.url and ep.name == self._cur_episode.name):
                cur_idx = idx
                break
        if cur_idx < 0:
            cur_idx = match_episode_index(eps, self._cur_episode, fallback_idx=max(0, int(self._cur_episode.index or 0)))
        if not (0 <= cur_idx < len(eps)):
            return None
        nxt = adjacent_episode_index(eps, cur_idx, 1)
        return eps[nxt] if nxt is not None else None

    def _effective_load_timeout_ms(self, *, _is_retry: bool = False) -> int:
        if self._live_mode:
            return 4000 if _is_retry else (12_000 if self._live_proxy else 8_000)
        if self._has_untried_backup_route() or self._stall_failover_custom:
            return self._stall_failover_ms
        return 12_000

    def _effective_stall_threshold_sec(self) -> float:
        if not self._live_mode:
            if self._has_untried_backup_route() or self._stall_failover_custom:
                return max(0.05, self._stall_failover_ms / 1000.0)
            return 15.0
        hint = self._proxy.stream_health_hint(self._cur_proxy_url) if hasattr(self._proxy, "stream_health_hint") else {}
        td = float(hint.get("target_duration") or 0.0)
        seg_errs = int(hint.get("consecutive_seg_errors") or 0)
        if seg_errs >= 2:
            return max(3.0, min(5.5, td * 1.5 if td > 0 else 4.0))
        if td > 0:
            return max(6.5, min(22.0, td * 2.4))
        return 15.0

    def release_idle_memory(self) -> None:
        """Trim proxy TS prefetch cache when Cinema is paused or backgrounded."""
        self._proxy.trim_caches()

    def proxy_stats(self) -> dict[str, int]:
        return self._proxy.stats()

    def current_stream_metrics(self) -> dict[str, object]:
        """Return structured resolution, codec, and bitrate (bps) for the active stream."""
        hint = (
            self._proxy.stream_health_hint(self._cur_proxy_url)
            if self._cur_proxy_url and hasattr(self._proxy, "stream_health_hint")
            else {}
        )
        audio_bitrate_bps = 0
        audio_codec_hint = ""
        if self._live_mode and self._mp_has_audio() and not (
            self._mp is not None and _qt_valid(self._mp) and self._mp.hasVideo()
        ):
            try:
                from PySide6.QtMultimedia import QMediaMetaData

                md = self._mp.metaData()
                br = md.value(QMediaMetaData.Key.AudioBitRate) if md is not None else None
                if isinstance(br, (int, float)) and br > 0:
                    audio_bitrate_bps = int(br)
                ac = md.value(QMediaMetaData.Key.AudioCodec) if md is not None else None
                if ac is not None:
                    ac_s = str(ac).split(".")[-1].upper()
                    for tok in ("MP3", "AAC", "OPUS", "FLAC", "VORBIS", "OGG", "AC3"):
                        if tok in ac_s:
                            audio_codec_hint = tok
                            break
            except Exception as exc:
                _diag_log("E_AUDIO_METRICS", exc, warn=False)
        bitrate_bps = (
            audio_bitrate_bps
            or int(self._video_bitrate_bps or 0)
            or int(hint.get("selected_bandwidth_bps") or 0)
            or int(hint.get("measured_bitrate_bps") or 0)
        )
        return {
            "resolution": self._video_raw_res or self._video_res_hint,
            "resolution_label": self._video_res_hint,
            "codec": self._video_codec_hint or audio_codec_hint,
            "bitrate_bps": bitrate_bps,
            "selected_bandwidth_bps": int(hint.get("selected_bandwidth_bps") or 0),
            "measured_bitrate_bps": int(hint.get("measured_bitrate_bps") or 0),
            "manifest_http_status": int(hint.get("manifest_http_status") or 0),
            "last_manifest_error": str(hint.get("last_manifest_error") or ""),
        }

    def play_episode(
        self,
        item: CinemaItem,
        route: PlayRoute,
        episode: PlayEpisode,
        *,
        resume_ms: int = 0,
        headers: dict[str, str] | None = None,
        raw_url: str | None = None,
        _is_retry: bool = False,
        _is_auto_failover: bool = False,
    ) -> bool:
        if self._shut or not _qt_valid(self):
            return False
        prev_item_key = self._cur_item.key if self._cur_item is not None else ""
        same_vod_episode = (
            not self._live_mode
            and self._cur_item is not None
            and item is not None
            and self._cur_item.key == item.key
            and self._cur_episode is not None
            and episode is not None
            and (
                self._cur_episode.index == episode.index
                or (bool(self._cur_episode.name) and self._cur_episode.name == episode.name)
            )
        )
        preserve_failover_pos = not self._live_mode and (
            _is_retry
            or _is_auto_failover
            or ((self._failover_pending or self._auto_failover_seeking) and same_vod_episode)
        )
        if preserve_failover_pos:
            resume_ms = self._vod_failover_pos_ms(resume_ms)
        is_same_episode_route_switch = (
            same_vod_episode
            and self._cur_route is not None
            and route is not None
            and (route.source_id != self._cur_route.source_id or route.name != self._cur_route.name)
        )
        if not _is_retry and not _is_auto_failover:
            if not preserve_failover_pos:
                self._emit_progress()
                self._tried_failover_routes.clear()
                self._tried_failover_route_keys.clear()
                self._auto_failover_seeking = False
            self._mid_retries = 0
            self._remux_retried = False
            self._sw_decode_retried = False
            self._sw_decode_active = False
            self._sw_decode_reason = ""
            self._restore_software_decode_env()
            self._active_embedded_audio_idx = -1
            self._active_embedded_sub_idx = -1
            if not is_same_episode_route_switch:
                self._cancelled_auto_next_ep = None
                self._audio_offset_ms = 0
                self._applied_audio_offset_ms = 0
                self._audio_sync_remux_active = False
                if hasattr(self, "_audio_sync_timer") and _qt_valid(self._audio_sync_timer):
                    self._audio_sync_timer.stop()
                self._cancel_ext_sub_worker()
                self._ext_sub_tracks.clear()
                self._ext_sub_cache.clear()
                self._ext_sub_fetcher = None
                self._ext_sub_proxy = None
                self._active_ext_sub_idx = -1
                self._ext_sub_path = ""
                self._sub_track = None
                self._sub_offset_ms = 0
                self._subtitle_overlay.set_cue(self._stage_stack, "")
        elif _is_auto_failover:
            self._mid_retries = 0
            self._remux_retried = False
            self._sw_decode_active = False
            self._restore_software_decode_env()
        if not self._live_mode and item is not None:
            self._mark_route_tried(item, route)
            if hasattr(self, "_intro_outro") and _qt_valid(self._intro_outro):
                if self._intro_outro.has_entry(item.key):
                    mem_i, mem_o = self._intro_outro.get(item.key)
                    self._skip_intro_sec = mem_i
                    self._skip_outro_sec = mem_o
                elif prev_item_key and prev_item_key != item.key:
                    self._skip_intro_sec = 0
                    self._skip_outro_sec = 0
        self.stop_recording()
        self._hide_scrub_bubble()
        self._buffer_stall_timer.stop()
        self._is_buffering_state = False
        self._failover_pending = False
        prev_proxy_url = self._cur_proxy_url
        prev_base_url = self._base_live_proxy_url
        prev_pinned_url = self._pinned_proxy_url
        self._user_paused_or_stopped = False
        self._accept_live_callbacks = False
        self._playback_generation += 1
        self.playback_generation_changed.emit(self._playback_generation)
        self._cur_item = item
        self._cur_route = route
        self._cur_episode = episode
        self._cur_headers = dict(headers) if headers else None
        self._cur_raw_url = str(raw_url if raw_url is not None else getattr(episode, "url", "") or "").strip()
        if self._live_mode:
            self._cur_cast_title = self._live_channel_title or (item.title if item is not None else "直播频道")
        else:
            self._cur_cast_title = (
                f"{item.title} · {episode.name}"
                if (item is not None and episode is not None and episode.name)
                else (item.title if item is not None else "媒体播放")
            )
        self._ab_loop.clear()
        self._dur_ms = 0
        self._dragging = False
        self._drag_origin_val = -1
        self._pending_drag_preview_ms = -1
        self._drag_preview_timer.stop()
        self._click_debounce_timer.stop()
        self._audio_sync_timer.stop()
        self._audio_offset_ms = 0
        self._applied_audio_offset_ms = 0
        self._audio_sync_remux_active = False
        self._cancelled_auto_next_ep = None
        self._seek_hold_until = 0.0
        self._seek_hold_target_ms = -1
        self._cancel_auto_seek()
        self._pending_seek_ms = 0 if self._live_mode else max(0, int(resume_ms or 0))
        self._auto_failover_seeking = bool(
            not self._live_mode and self._pending_seek_ms > 0 and (_is_auto_failover or preserve_failover_pos)
        )
        self._last_valid_pos_ms = self._pending_seek_ms
        self._outro_triggered = False
        self._intro_applied = False
        self._prewarm_next_emitted = False
        self._last_stall_pos = -1
        self._stall_since = 0.0
        self._video_res_hint = ""
        self._video_raw_res = ""
        self._video_codec_hint = ""
        self._video_bitrate_bps = 0
        self._playback_started = False
        self._playback_started_at = 0.0
        self._last_live_pos = -1
        self._last_live_pos_at = 0.0
        self._live_pos_advances = 0
        self._timeshift_offset_sec = 0
        self._base_live_proxy_url = ""
        self.timeshift_btn.hide()
        self._cancel_next_countdown(suppress_episode=False, announce=False)
        self._next_banner.hide()
        self.media_info_lbl.hide()
        self.seek_slider.setRange(0, 0)
        self.seek_slider.set_buffer_progress(0.0)
        self._last_time_lbl_secs = None
        self.time_lbl.setText("LIVE" if self._live_mode else "缓冲中…")
        self.state_badge.setText("缓冲中…")
        self._sync_route_pill()
        if self._live_mode:
            self.now_lbl.setText(self._live_channel_title or item.title)
        else:
            qtag = f" · {route.quality}" if route.quality else ""
            self.now_lbl.setText(f"{item.title} · {episode.name}（{route.name}{qtag}）")

        proxy_addr = None
        trusted_proxy = None
        if self._live_mode:
            trusted_proxy = self._live_proxy
        elif self._host is not None and hasattr(self._host, "s"):
            try:
                proxy_addr = self._host.s.proxy_for("sites") or None
            except Exception as exc:
                _diag_log("E_PREWARM_PROXY", exc, warn=False)
                proxy_addr = None

        # Local cached MP4 fast-path: bypass HTTP proxy completely for 0ms local playback
        pool_reused = False
        stale_prewarm_url = ""
        stale_prewarm_fut = None
        if not self._live_mode and str(episode.url or "").lower().startswith("file:"):
            with self._prewarm_lock:
                self._prefetch_gen += 1
                stale_prewarm_url = self._prewarmed_next[1]
                stale_prewarm_fut = self._prefetch_future
                self._prefetch_future = None
                self._prewarmed_next = ("", "")
                self._prewarmed_next_meta = (0, 0.0)
                self._prefetch_target_url = ""
                self._prefetch_ep_name = ""
                self._prefetch_inflight.clear()
            self._cur_proxy_url = episode.url
        else:
            now_mono = time.monotonic()
            with self._prewarm_lock:
                if not _is_retry and self._live_mode:
                    pool_key = (episode.url, str(trusted_proxy or ""))
                    pooled = self._prewarmed_pool.pop(pool_key, None)
                    if pooled is not None:
                        if (now_mono - pooled[1]) < 18.0 and pooled[0]:
                            self._cur_proxy_url = pooled[0]
                            if self._prewarmed_next[0] == episode.url:
                                self._prewarmed_next = ("", "")
                                self._prewarmed_next_meta = (0, 0.0)
                            pool_reused = True
                        elif self._prewarmed_next[0] == episode.url:
                            stale_prewarm_url = self._prewarmed_next[1]
                            self._prewarmed_next = ("", "")
                            self._prewarmed_next_meta = (0, 0.0)
                if not pool_reused:
                    # Reuse prewarmed proxy stream if this episode was pre-fetched and still fresh!
                    pw_ep_u, pw_proxy_u = self._prewarmed_next
                    _pw_gen, pw_ts = self._prewarmed_next_meta
                    pw_fresh = pw_ts <= 0.0 or (now_mono - pw_ts) < NEXT_EPISODE_PREFETCH_TTL_S
                    if not _is_retry and pw_ep_u == episode.url and pw_proxy_u and pw_fresh:
                        self._cur_proxy_url = pw_proxy_u
                        self._prewarmed_next = ("", "")
                        self._prewarmed_next_meta = (0, 0.0)
                        pool_reused = True
                    else:
                        if pw_proxy_u:
                            stale_prewarm_url = pw_proxy_u
                        self._prewarmed_next = ("", "")
                        self._prewarmed_next_meta = (0, 0.0)
                self._prefetch_gen += 1
                stale_prewarm_fut = self._prefetch_future
                self._prefetch_future = None
                self._prefetch_target_url = ""
                self._prefetch_ep_name = ""
                self._prefetch_inflight.clear()
            if stale_prewarm_fut is not None:
                try:
                    stale_prewarm_fut.cancel()
                except Exception as exc:
                    _diag_log("E_PREFETCH_CANCEL", exc, warn=False)
            if stale_prewarm_url and stale_prewarm_url != self._cur_proxy_url:
                self._cancel_proxy_stream(stale_prewarm_url)
            if not pool_reused:
                try:
                    self._cur_proxy_url = self._proxy.register_stream(
                        episode.url,
                        headers=headers,
                        proxy=proxy_addr,
                        filter_ads=self._filter_ads,
                        ad_strip=self._filter_ads,
                        public_only=self._live_mode,
                        trusted_proxy=trusted_proxy,
                    )
                except Exception as exc:
                    if prev_proxy_url:
                        self._cancel_proxy_stream(prev_proxy_url)
                    if prev_base_url and prev_base_url != prev_proxy_url:
                        self._cancel_proxy_stream(prev_base_url)
                    if not self._live_mode:
                        raise
                    self._cur_proxy_url = ""
                    self.state_badge.setText("失败")
                    self._placeholder.setText(
                        f"当前频道地址无法播放：{exc}\n\n请确认频道为可访问的公开 HTTP(S) 直播地址。"
                    )
                    self._stage_stack.setCurrentWidget(self._placeholder)
                    self.status_message.emit(f"当前频道地址不受支持：{exc}")
                    return False
        if stale_prewarm_fut is not None and str(episode.url or "").lower().startswith("file:"):
            try:
                stale_prewarm_fut.cancel()
            except Exception as exc:
                _diag_log("E_PREFETCH_CANCEL", exc, warn=False)
        if stale_prewarm_url and str(episode.url or "").lower().startswith("file:"):
            self._cancel_proxy_stream(stale_prewarm_url)

        if self._live_mode:
            self._base_live_proxy_url = self._cur_proxy_url
        self._pin_proxy_stream(self._cur_proxy_url)

        if prev_proxy_url and prev_proxy_url != self._cur_proxy_url:
            self._cancel_proxy_stream(prev_proxy_url)
        if prev_base_url and prev_base_url not in (prev_proxy_url, self._cur_proxy_url):
            self._cancel_proxy_stream(prev_base_url)
        if prev_pinned_url and prev_pinned_url not in (prev_proxy_url, prev_base_url, self._cur_proxy_url):
            self._cancel_proxy_stream(prev_pinned_url)

        mp = self._ensure_player()
        if mp is None:
            if self._live_mode:
                self._placeholder.setText(
                    "当前环境无法初始化内嵌视频解码器\n\n可点击「外置播放器」直接播放当前频道。"
                )
            else:
                self._placeholder.setText(
                    f"当前环境无法初始化内嵌视频解码器\n\n可点击右上角「外置播放器」直接播放：\n{item.title} · {episode.name}"
                )
            self._stage_stack.setCurrentWidget(self._placeholder)
            return False

        if self._live_mode and self._live_audio_stage_hint and hasattr(self, "_radio_stage_card"):
            self._stage_stack.setCurrentWidget(self._radio_stage_card)
        elif self._video_viewport is not None or self._video_widget is not None:
            self._show_video_stage()
            self._raise_scrub_bubble_if_active()
        if self._is_fullscreen:
            self._position_fullscreen_overlays()
        if self._frame_transform.active:
            self._frame_transform.sync()
        self._suspended_timers.clear()
        self._suspended_load_rem_ms = 0
        if hasattr(self, "_sleep_timer") and _qt_valid(self._sleep_timer) and self._sleep_timer.mode == "timer":
            self._sleep_timer.resume_timer()
        self._sync_slider_bookmarks()
        mp.stop()
        if prev_proxy_url:
            mp.setSource(QUrl())
        mp.setSource(QUrl(self._cur_proxy_url))
        if hasattr(mp, "setPlaybackRate"):
            try:
                mp.setPlaybackRate(1.0 if self._live_mode else self._RATES[self._rate_idx])
            except Exception as exc:
                _diag_log("E_PLAYBACK_RATE", exc, warn=False)
        self._accept_live_callbacks = self._live_mode
        mp.play()
        self._sync_player_media_focus(register_on_start=True)
        self._save_timer.start()
        self._load_watchdog.start(self._effective_load_timeout_ms(_is_retry=_is_retry))
        self._stall_timer.start(1000 if self._live_mode else self._vod_stall_poll_interval_ms())
        return True

    def show_loading_stage(self, title: str = "", subtitle: str = "") -> None:
        """Immediately clear old media and display a crisp loading overlay on the main video stage."""
        if self._shut or not _qt_valid(self):
            return
        keep_fs = self._is_fullscreen
        self.stop_playback(keep_fullscreen=keep_fs)
        self._cur_item = None
        self._cur_episode = None
        self._cur_route = None
        self._cur_headers = None
        self._user_paused_or_stopped = False
        clean_title = str(title or "").strip()
        clean_sub = str(subtitle or "").strip()
        self.now_lbl.setText(clean_title or "正在加载影片…")
        self.state_badge.setText("加载中…")
        self._last_time_lbl_secs = None
        self.time_lbl.setText("LIVE" if self._live_mode else "缓冲中…")
        self._loading_badge_lbl.setText("正在匹配线路")
        self._loading_title_lbl.setText(clean_title or "正在加载影片…")
        self._loading_sub_lbl.setText(clean_sub or "正在匹配可用播放线路，请稍候…")
        self._loading_sub_lbl.setVisible(True)
        self._stage_stack.setCurrentWidget(self._loading_stage_card)
        self._sync_route_pill()
        if self._is_fullscreen:
            self._position_fullscreen_overlays()

    def stop_playback(self, *, keep_fullscreen: bool = False) -> None:
        self.stop_recording()
        self._hide_scrub_bubble()
        self.flush_progress(force=False)
        self._user_paused_or_stopped = True
        self._accept_live_callbacks = False
        self._playback_generation += 1
        self.playback_generation_changed.emit(self._playback_generation)
        if self._vol_save_timer.isActive():
            self._vol_save_timer.stop()
            self._emit_prefs()
        self._last_valid_pos_ms = 0
        self._failover_pending = False
        self._auto_failover_seeking = False
        self._tried_failover_routes.clear()
        self._tried_failover_route_keys.clear()
        self._sw_decode_retried = False
        self._sw_decode_active = False
        self._sw_decode_reason = ""
        self._restore_software_decode_env()
        self._active_embedded_audio_idx = -1
        self._active_embedded_sub_idx = -1
        self._dragging = False
        self._drag_origin_val = -1
        self._pending_drag_preview_ms = -1
        self._drag_preview_timer.stop()
        self._click_debounce_timer.stop()
        self._audio_sync_timer.stop()
        self._audio_offset_ms = 0
        self._applied_audio_offset_ms = 0
        self._audio_sync_remux_active = False
        self._cancelled_auto_next_ep = None
        self._seek_hold_until = 0.0
        self._seek_hold_target_ms = -1
        self.cancel_next_episode_prefetch(reset_emitted=True)
        self._cancel_auto_seek()
        self._save_timer.stop()
        self._disarm_playback_watchdogs()
        self._fs_hide_timer.stop()
        self._end_temp_boost()
        self._suspended_timers.clear()
        self._suspended_load_rem_ms = 0
        if hasattr(self, "_frame_transform") and _qt_valid(self._frame_transform):
            self._frame_transform.stop_timers()
        if hasattr(self, "_sleep_timer") and _qt_valid(self._sleep_timer):
            self._sleep_timer.pause_timer()
        self._cancel_ext_sub_worker()
        self._ext_sub_tracks.clear()
        self._ext_sub_cache.clear()
        self._active_ext_sub_idx = -1
        self._ext_sub_fetcher = None
        self._ext_sub_proxy = None
        self._ext_sub_path = ""
        self._sub_track = None
        self._sub_offset_ms = 0
        self._pre_click_playing = None
        self._last_click_ts = 0.0
        self._ignore_next_left_release = False
        self._osd._hide_timer.stop()
        self._osd.hide()
        self._subtitle_overlay.set_cue(self._stage_stack, "")
        self._subtitle_overlay.hide()
        prev_base_url = self._base_live_proxy_url
        self._timeshift_offset_sec = 0
        self._base_live_proxy_url = ""
        self.timeshift_btn.hide()
        if self._is_fullscreen and not keep_fullscreen:
            self.exit_fullscreen()
        prev_proxy_url = self._cur_proxy_url
        prev_pinned_url = self._pinned_proxy_url
        self._cur_proxy_url = ""
        self._cur_raw_url = ""
        self._ab_loop.clear()
        self.seek_slider.set_bookmarks(())
        self._unpin_proxy_stream(prev_proxy_url)
        if prev_proxy_url:
            self._cancel_proxy_stream(prev_proxy_url)
        if prev_base_url and prev_base_url != prev_proxy_url:
            self._cancel_proxy_stream(prev_base_url)
        if prev_pinned_url and prev_pinned_url not in (prev_proxy_url, prev_base_url):
            self._cancel_proxy_stream(prev_pinned_url)
        if self._mp is not None and _qt_valid(self._mp):
            try:
                self._mp.stop()
                self._mp.setSource(QUrl())
            except Exception as exc:
                _diag_log("E_PLAYBACK_STOP", exc, warn=False)
        self._release_player_media_focus()
        self._dur_ms = 0
        self._video_res_hint = ""
        self._video_raw_res = ""
        self._video_codec_hint = ""
        self._video_bitrate_bps = 0
        self._cur_route = None
        self.seek_slider.setRange(0, 0)
        self.seek_slider.set_buffer_progress(0.0)
        self._last_time_lbl_secs = None
        self.time_lbl.setText("00:00 / 00:00")
        self.state_badge.setText("已停止")
        self.media_info_lbl.hide()
        self._sync_route_pill()
        self._stage_stack.setCurrentWidget(self._placeholder)
        if self._is_fullscreen:
            self._position_fullscreen_overlays()
        self._refresh_icons()

    def pause_if_playing(self) -> None:
        """Pause active playback and immediately disarm load/stall/countdown watchdogs."""
        self._user_paused_or_stopped = True
        self._disarm_playback_watchdogs()
        self._fs_hide_timer.stop()
        if self._mp is None:
            return
        try:
            if self.is_playing():
                self._mp.pause()
                self._emit_progress()
                self._refresh_icons()
                if self._dur_ms > 0 or self._live_mode:
                    self.state_badge.setText("已暂停")
            else:
                if not hasattr(self._mp, "playbackState") and hasattr(self._mp, "pause"):
                    if not getattr(self._mp, "paused", False):
                        self._mp.pause()
                if not self._live_mode and self._cur_item is not None and self._last_valid_pos_ms > 0:
                    self._emit_progress()
        except Exception as exc:
            _diag_log("E_PLAYBACK_PAUSE", exc, warn=False)

    def toggle_play(self) -> None:
        if self._mp is None:
            return
        if self.is_playing():
            self._user_paused_or_stopped = True
            self._disarm_playback_watchdogs()
            self._mp.pause()
            self._emit_progress()
            self.show_osd("已暂停")
            if self._is_fullscreen:
                self._reveal_fullscreen_chrome()
        else:
            self._user_paused_or_stopped = False
            self._mp.play()
            self._sync_player_media_focus()
            self._arm_playback_watchdogs_on_resume()
            self.show_osd("继续播放")
            if self._is_fullscreen:
                self._fs_hide_timer.start()

    def seek_relative(self, delta_ms: int) -> None:
        if self._live_mode or self._mp is None or self._dur_ms <= 0:
            return
        target = max(0, min(self._dur_ms, self.current_position_ms() + int(delta_ms)))
        self._jump_to_ms(target)
        sec = abs(int(delta_ms)) // 1000
        self.show_osd(f"{'+' if delta_ms >= 0 else '-'}{sec}s · {_fmt_ms(target)}")

    def _on_seek_slider_pressed(self) -> None:
        self._dragging = True
        self._drag_origin_val = int(self.seek_slider.value())

    def _on_seek_slider_action(self, action: int) -> None:
        if self._shut or self._live_mode or self._dragging:
            return
        act_val = int(getattr(action, "value", action))
        step_actions = (
            int(QSlider.SliderAction.SliderSingleStepAdd.value),
            int(QSlider.SliderAction.SliderSingleStepSub.value),
            int(QSlider.SliderAction.SliderPageStepAdd.value),
            int(QSlider.SliderAction.SliderPageStepSub.value),
            int(QSlider.SliderAction.SliderToMinimum.value),
            int(QSlider.SliderAction.SliderToMaximum.value),
        )
        if act_val in step_actions:
            self._jump_to_ms(int(self.seek_slider.sliderPosition()))

    def _can_live_drag_preview(self, target_ms: int) -> bool:
        if self._live_mode or self._shut or self._mp is None or not _qt_valid(self._mp):
            return False
        if self._dur_ms <= 0:
            return False
        raw_u = str(self._cur_proxy_url or self._cur_raw_url or "").strip()
        low_u = raw_u.lower()
        if low_u.startswith("file:"):
            return True
        if raw_u and not low_u.startswith(("http://", "https://")):
            try:
                if Path(raw_u).is_file():
                    return True
            except OSError:
                pass
        buf_ratio = float(getattr(self.seek_slider, "_buffer_ratio", 0.0) or 0.0)
        if buf_ratio > 0.01:
            buffered_ms = int(self._dur_ms * buf_ratio)
            if 0 <= int(target_ms) <= buffered_ms:
                return True
        return False

    def _apply_drag_preview(self, target_ms: int) -> None:
        if self._shut or not _qt_valid(self) or self._mp is None or not _qt_valid(self._mp):
            return
        self._last_drag_preview_ts = time.monotonic()
        try:
            self._mp.setPosition(target_ms)
        except Exception as exc:
            _diag_log("E_DRAG_PREVIEW_SEEK", exc, warn=False)
        if self._sub_track is not None:
            self._update_subtitle_overlay(target_ms)

    def _flush_drag_preview(self) -> None:
        if not self._dragging or self._pending_drag_preview_ms < 0:
            self._pending_drag_preview_ms = -1
            return
        target = self._pending_drag_preview_ms
        self._pending_drag_preview_ms = -1
        if self._can_live_drag_preview(target):
            self._apply_drag_preview(target)

    def _preview_seek(self, val: int) -> None:
        self._set_time_label_ms(val)
        if not self._dragging or not self._can_live_drag_preview(val):
            return
        clamped = max(0, min(self._dur_ms, int(val)))
        if self._drag_origin_val >= 0 and clamped == self._drag_origin_val:
            return
        self._drag_origin_val = -1
        now = time.monotonic()
        if (now - self._last_drag_preview_ts) >= 0.090:
            self._drag_preview_timer.stop()
            self._pending_drag_preview_ms = -1
            self._apply_drag_preview(clamped)
        else:
            self._pending_drag_preview_ms = clamped
            if not self._drag_preview_timer.isActive():
                rem_ms = max(1, int(round((0.090 - (now - self._last_drag_preview_ts)) * 1000.0)))
                self._drag_preview_timer.start(rem_ms)

    def _resume_unfinished(self) -> bool:
        """A wanted resume position has not been reached yet (so the current position is not progress)."""
        min_resume = 1 if self._auto_failover_seeking else 2000
        return (
            not self._live_mode
            and self._pending_seek_ms > min_resume
            and (self._dur_ms <= 0 or self._dur_ms > self._pending_seek_ms + 1000)
            and self._raw_mp_position_ms() < self._pending_seek_ms - _AUTO_SEEK_TOLERANCE_MS
        )

    def _cancel_auto_seek(self) -> None:
        self._pending_seek_ms = 0
        self._auto_failover_seeking = False
        self._loaded_preseek_issued = False
        self._auto_seek_target = 0
        self._auto_seek_kind = ""
        self._auto_seek_tries = 0
        self._auto_seek_issued_at = 0.0
        self._auto_seek_landed_pos = -1

    def _arm_auto_seek(self, kind: str, target: int) -> None:
        if self._auto_seek_kind == kind and self._auto_seek_target == target:
            return
        self._auto_seek_kind = kind
        self._auto_seek_target = int(target)
        self._auto_seek_tries = 0
        self._loaded_preseek_issued = False
        self._auto_seek_issued_at = 0.0
        self._auto_seek_landed_pos = -1
        self._drive_auto_seek(self._raw_mp_position_ms())

    def _sync_mp_duration_if_needed(self) -> int:
        dur = int(self._dur_ms or 0)
        if dur <= 0 and self._mp is not None and hasattr(self._mp, "duration"):
            try:
                dur = max(0, int(self._mp.duration() or 0))
            except Exception:
                dur = 0
            if dur > 0:
                self._dur_ms = dur
                self.seek_slider.setRange(0, self._dur_ms)
        return dur

    def _maybe_arm_pending_resume(self, *, immediate_on_loaded: bool = False) -> None:
        if self._live_mode or self._mp is None:
            return
        min_resume = 0 if self._auto_failover_seeking else 2000
        if self._pending_seek_ms <= min_resume:
            return
        dur = self._sync_mp_duration_if_needed()
        target = int(self._pending_seek_ms)
        can_arm = (dur > target + 1000) if self._auto_failover_seeking else (dur > target + 3000)
        if immediate_on_loaded and dur <= 0:
            can_arm = True
        if not can_arm:
            return
        self._intro_applied = True
        if not self._auto_seek_kind:
            self._arm_auto_seek("resume", target)
        if immediate_on_loaded and not self._loaded_preseek_issued:
            self._loaded_preseek_issued = True
            self._issue_immediate_loaded_seek(target, kind="resume")

    def _maybe_arm_intro_skip(self, *, immediate_on_loaded: bool = False) -> None:
        if self._live_mode or self._mp is None or self._pending_seek_ms > 0 or self._skip_intro_sec <= 0:
            return
        if self._intro_applied:
            if (
                immediate_on_loaded
                and not self._loaded_preseek_issued
                and self._auto_seek_kind == "intro"
                and self._auto_seek_target > 0
            ):
                self._loaded_preseek_issued = True
                self._issue_immediate_loaded_seek(self._auto_seek_target, kind="intro")
            return
        dur = self._sync_mp_duration_if_needed()
        intro_ms = int(self._skip_intro_sec) * 1000
        if dur <= intro_ms + 5_000:
            return
        self._intro_applied = True
        self._arm_auto_seek("intro", intro_ms)
        if immediate_on_loaded and not self._loaded_preseek_issued:
            self._loaded_preseek_issued = True
            self._issue_immediate_loaded_seek(intro_ms, kind="intro")

    def _issue_immediate_loaded_seek(self, target: int, *, kind: str) -> None:
        if self._mp is None or not _qt_valid(self._mp):
            return
        now = time.monotonic()
        self._last_stall_pos = target
        self._stall_since = now
        try:
            self._mp.setPosition(target)
        except Exception as exc:
            self._last_diag_code = "E_AUTO_SEEK"
            _diag_log("E_AUTO_SEEK", exc)
            self.status_message.emit(f"自动定位失败（E_AUTO_SEEK）：{exc}")
            return
        landed = self._raw_mp_position_ms()
        if landed >= target - _AUTO_SEEK_TOLERANCE_MS:
            self._last_valid_pos_ms = landed
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(landed)
            self.seek_slider.blockSignals(False)
            if self._dur_ms > 0:
                self._set_time_label_ms(landed)
            if kind == "intro":
                self.show_osd(f"已跳过片头 {_fmt_ms(landed)}")

    def _on_seekable_changed(self, seekable: bool) -> None:
        if self._shut or not _qt_valid(self) or self._live_mode or not seekable:
            return
        self._maybe_arm_pending_resume()
        if self._auto_seek_kind and self._auto_seek_tries == 0:
            self._drive_auto_seek(self.current_position_ms())

    def _drive_auto_seek(self, pos: int) -> None:
        """Issue / verify / retry the armed automatic seek; runs on every position update."""
        target, kind = self._auto_seek_target, self._auto_seek_kind
        if not kind or self._live_mode or self._mp is None:
            return
        # Before the first seek, wait for real playback progress (ffmpeg drops HLS seeks at pos=0).
        # Once a seek has been issued, do NOT ignore pos=0 (a dropped seek may reset position to 0).
        if self._auto_seek_tries == 0 and pos <= 0:
            return
        now = time.monotonic()
        elapsed = now - self._auto_seek_issued_at
        if pos >= target - _AUTO_SEEK_TOLERANCE_MS and (
            (self._auto_seek_tries == 0 and kind != "resume")
            or (self._auto_seek_tries > 0 and elapsed >= _AUTO_SEEK_SETTLE_S)
        ):
            # the backend may echo the requested position before dropping the seek: settle first
            landed = self._auto_seek_tries > 0
            self._cancel_auto_seek()
            if not landed:
                return
            if kind == "resume":
                self.status_message.emit(f"已自动续播至 {_fmt_ms(target)}")
                self.show_osd(f"已续播至 {_fmt_ms(target)}")
            else:
                self.show_osd(f"已跳过片头 {_fmt_ms(target)}")
            return
        # HLS streams with 5s–12s TS segments may land on the preceding segment keyframe; once
        # real playback advances from that keyframe past the settle window, accept it instead of
        # fighting the demuxer in a retry loop.
        kf_floor = max(target - _AUTO_SEEK_KEYFRAME_TOLERANCE_MS, int(target * 0.5))
        if (
            self._auto_seek_tries > 0
            and target > 20_000
            and kf_floor <= pos < target - _AUTO_SEEK_TOLERANCE_MS
            and elapsed >= _AUTO_SEEK_SETTLE_S
        ):
            if self._auto_seek_landed_pos < 0:
                self._auto_seek_landed_pos = pos
                return
            if pos >= self._auto_seek_landed_pos + 250:
                self._cancel_auto_seek()
                if kind == "resume":
                    self.status_message.emit(f"已自动续播至 {_fmt_ms(pos)}")
                    self.show_osd(f"已续播至 {_fmt_ms(pos)}")
                else:
                    self.show_osd(f"已跳过片头 {_fmt_ms(pos)}")
                return
            return
        if self._auto_seek_tries and pos < kf_floor:
            self._auto_seek_landed_pos = -1
        if self._auto_seek_tries and elapsed < _AUTO_SEEK_RETRY_S:
            return
        if self._auto_seek_tries > _AUTO_SEEK_RETRIES:
            self._cancel_auto_seek()
            what = "续播" if kind == "resume" else "跳过片头"
            self.status_message.emit(f"自动{what}至 {_fmt_ms(target)} 未成功，可手动拖动进度条")
            return
        self._auto_seek_tries += 1
        self._auto_seek_issued_at = now
        self._auto_seek_landed_pos = -1
        self._last_stall_pos = pos
        self._stall_since = now
        try:
            self._mp.setPosition(target)
        except Exception as exc:
            self._last_diag_code = "E_AUTO_SEEK"
            _diag_log("E_AUTO_SEEK", exc)
            self.status_message.emit(f"自动定位失败（E_AUTO_SEEK）：{exc}")

    def _jump_to_ms(self, target_ms: int) -> None:
        if self._shut or not _qt_valid(self):
            return
        self._cancel_auto_seek()  # the user's own seek wins over a pending resume
        self._failover_pending = False
        self._dragging = False
        self._drag_origin_val = -1
        self._pending_drag_preview_ms = -1
        self._drag_preview_timer.stop()
        clamped = max(0, min(self._dur_ms, int(target_ms))) if self._dur_ms > 0 else max(0, int(target_ms))
        if not self._live_mode:
            prev_pos = self.current_position_ms()
            self._last_valid_pos_ms = clamped
            eff_end_ms = self._effective_episode_end_ms()
            if self.is_next_countdown_active() and (
                clamped < prev_pos
                or (eff_end_ms > 0 and (eff_end_ms - clamped) > NEXT_EPISODE_COUNTDOWN_SECONDS * 1000)
            ):
                self.cancel_next_episode_countdown(suppress_episode=True, announce=True)
            if (
                self._prewarm_next_emitted
                or self._prefetch_target_url
                or self._prewarmed_next[1]
            ) and (
                eff_end_ms <= 0
                or not self._should_prewarm_next(clamped, eff_end_ms)
                or clamped <= 1000
            ):
                self.cancel_next_episode_prefetch(reset_emitted=True)
        self._seek_hold_target_ms = clamped
        self._seek_hold_until = time.monotonic() + 1.8
        self._last_stall_pos = clamped
        self._stall_since = time.monotonic()
        self.seek_slider.blockSignals(True)
        self.seek_slider.setValue(clamped)
        self.seek_slider.blockSignals(False)
        self._set_time_label_ms(clamped)
        seek_ok = True
        if self._mp is not None and _qt_valid(self._mp):
            try:
                self._mp.setPosition(clamped)
            except Exception as exc:
                seek_ok = False
                self._last_diag_code = "E_PLAYBACK_SEEK"
                _diag_log("E_PLAYBACK_SEEK", exc)
                self.show_osd("跳转进度失败")
                self.status_message.emit(f"跳转进度失败（E_PLAYBACK_SEEK）：{exc}")
        if seek_ok:
            self.show_osd(f"跳转至 {_fmt_ms(clamped)}", duration_ms=900)
        if self._is_fullscreen:
            self._reveal_fullscreen_chrome()

    def _commit_seek(self) -> None:
        self._jump_to_ms(int(self.seek_slider.value()))

    def _on_buffer_progress(self, progress: float) -> None:
        if self._shut or not _qt_valid(self):
            return
        self.seek_slider.set_buffer_progress(float(progress or 0.0))

    def _set_time_label_ms(self, pos_ms: int, dur_ms: int | None = None) -> None:
        dur = self._dur_ms if dur_ms is None else int(dur_ms)
        key = (max(0, int(pos_ms)) // 1000, max(0, int(dur)) // 1000)
        if key == self._last_time_lbl_secs:
            return
        self._last_time_lbl_secs = key
        self.time_lbl.setText(f"{_fmt_ms(pos_ms)} / {_fmt_ms(dur)}")

    def _should_poll_media_info_on_tick(self) -> bool:
        return bool(self._show_tech_hud or not self._video_res_hint)

    def _refresh_media_info(self) -> None:
        if self._shut or not _qt_valid(self) or self._mp is None or not _qt_valid(self._mp) or (self._live_mode and not self._accept_live_callbacks):
            return
        bits: list[str] = []
        try:
            md = self._mp.metaData()
            if hasattr(md, "Key"):
                res = md.value(md.Key.Resolution)
                if res is not None and hasattr(res, "height") and int(res.height()) > 0:
                    w = int(res.width()) if hasattr(res, "width") else 0
                    h = int(res.height())
                    self._video_res_hint = "4K" if h >= 2000 else f"{h}P"
                    self._video_raw_res = f"{w}x{h}" if w > 0 else self._video_res_hint
                    if w > 0 and h > 0 and self._video_viewport is not None and _qt_valid(self._video_viewport):
                        set_src_ar = getattr(self._video_viewport, "set_source_aspect", None)
                        if callable(set_src_ar):
                            set_src_ar(w / float(h))
                if hasattr(md.Key, "VideoCodec"):
                    raw_codec = str(md.stringValue(md.Key.VideoCodec) or md.value(md.Key.VideoCodec) or "").strip()
                    low_c = raw_codec.lower()
                    if "h264" in low_c or "h.264" in low_c or "avc" in low_c:
                        self._video_codec_hint = "H.264"
                    elif "h265" in low_c or "h.265" in low_c or "hevc" in low_c or "hvc" in low_c:
                        self._video_codec_hint = "H.265"
                    elif "vp9" in low_c:
                        self._video_codec_hint = "VP9"
                    elif "av1" in low_c or "av01" in low_c:
                        self._video_codec_hint = "AV1"
                    elif raw_codec and not raw_codec.isdigit():
                        self._video_codec_hint = raw_codec[:12]
                if hasattr(md.Key, "VideoBitRate"):
                    raw_br = md.value(md.Key.VideoBitRate)
                    try:
                        br_val = int(raw_br or 0)
                        if br_val > 0:
                            self._video_bitrate_bps = br_val
                    except (TypeError, ValueError):
                        pass
        except Exception as exc:
            _diag_log("E_MEDIA_METADATA", exc, warn=False)
        if self._video_res_hint:
            bits.append(self._video_res_hint)
        elif self._cur_route and self._cur_route.quality:
            bits.append(self._cur_route.quality)
        elif self._live_mode and self._mp_has_audio() and not (self._mp is not None and _qt_valid(self._mp) and self._mp.hasVideo()):
            audio_bits: list[str] = []
            try:
                md = self._mp.metaData()
                if hasattr(md, "Key"):
                    if hasattr(md.Key, "AudioCodec"):
                        ac = str(md.stringValue(md.Key.AudioCodec) or md.value(md.Key.AudioCodec) or "").strip()
                        ac_low = ac.lower()
                        if "mp3" in ac_low or "mpeg" in ac_low:
                            audio_bits.append("MP3")
                        elif "aac" in ac_low:
                            audio_bits.append("AAC")
                        elif "opus" in ac_low:
                            audio_bits.append("Opus")
                        elif "flac" in ac_low:
                            audio_bits.append("FLAC")
                        elif "vorbis" in ac_low or "ogg" in ac_low:
                            audio_bits.append("OGG")
                        elif ac and not ac.isdigit():
                            audio_bits.append(ac[:12])
                    if hasattr(md.Key, "AudioBitRate"):
                        raw_abr = md.value(md.Key.AudioBitRate)
                        try:
                            abr = int(raw_abr or 0)
                            if abr >= 1000:
                                audio_bits.append(f"{abr // 1000} kbps")
                        except (TypeError, ValueError):
                            pass
            except Exception as exc:
                _diag_log("E_AUDIO_METADATA", exc, warn=False)
            if not audio_bits:
                audio_bits.append("音频流")
            bits.extend(audio_bits)
            if hasattr(self, "_radio_tech_lbl"):
                txt = " · ".join(audio_bits)
                self._radio_tech_lbl.setText(txt)
                self._radio_tech_lbl.setVisible(bool(txt))
                self._radio_tech_lbl.show()
        st = self._proxy.stats()
        tot_seg = st["seg_hits"] + st["seg_misses"]
        if tot_seg >= 1:
            pct = int(round(st["seg_hits"] * 100 / tot_seg))
            bits.append(f"预取 {pct}%")
        bps = int(st.get("speed_bps") or 0)
        if bps >= 1024 * 1024:
            bits.append(f"{bps / (1024 * 1024):.1f} MB/s")
        elif bps >= 8 * 1024:
            bits.append(f"{bps // 1024} KB/s")
        if not self._live_mode and self._cur_proxy_url and hasattr(self._proxy, "stream_health_hint"):
            hint = self._proxy.stream_health_hint(self._cur_proxy_url) or {}
            stripped_segs = int(hint.get("ads_stripped_segments") or 0)
            if stripped_segs > 0 and self._ad_strip_notified_gen != self._playback_generation:
                self._ad_strip_notified_gen = self._playback_generation
                self.status_message.emit("已跳过插播广告")
                self.show_osd("已跳过插播广告", duration_ms=1800)
        if bits:
            text = " · ".join(bits)
            self.media_info_lbl.setText(text)
            self.media_info_lbl.setVisible(self._show_tech_hud)
            self.media_info_changed.emit(text)
            if self._live_mode and self._accept_live_callbacks:
                self.live_media_info_changed.emit(self._playback_generation, text)

    def show_next_episode_banner(self, next_ep_name: str) -> None:
        if self._live_mode or self._sleep_timer.mode == "end" or self._is_auto_next_cancelled_for_current_ep():
            return
        if self._auto_next and next_ep_name:
            with self._prewarm_lock:
                self._prefetch_ep_name = str(next_ep_name)
            self._render_next_countdown_banner()

    def show_friendly_error(self, title: str, detail: str = "", *, no_routes: bool = False) -> None:
        self._next_banner.hide()
        if self._live_mode:
            self.state_badge.setText("失败")
            self._error_title_lbl.setText(title or "当前频道暂时无法连接")
            self._error_desc_lbl.setText(detail or "可重试、换频道或用外置播放器")
            self._error_retry_btn.setVisible(True)
            self._error_search_alt_btn.setVisible(False)
            self._error_search_4k_btn.setVisible(False)
            self._error_ext_btn.setVisible(True)
        elif no_routes:
            self.state_badge.setText("暂无直连")
            self._error_title_lbl.setText(title or "暂未匹配到免登直连线路")
            self._error_desc_lbl.setText(detail or "可全源换词检索或搜索 4K 网盘原盘")
            self._error_retry_btn.setVisible(False)
            self._error_search_alt_btn.setVisible(True)
            self._error_search_4k_btn.setVisible(True)
            self._error_ext_btn.setVisible(False)
        else:
            self._error_title_lbl.setText(title or "当前影片所有线路暂时无法连接")
            self._error_desc_lbl.setText(detail or "可换源重搜或用外置播放器")
            self._error_retry_btn.setVisible(True)
            self._error_search_alt_btn.setVisible(False)
            self._error_search_4k_btn.setVisible(True)
            self._error_ext_btn.setVisible(True)
        self._hide_error_actions()
        self._stage_stack.setCurrentWidget(self._error_card)
        if self._is_fullscreen:
            self._position_fullscreen_overlays()

    def _on_pos(self, pos: int) -> None:
        if self._shut or not _qt_valid(self):
            return
        if self._live_mode and not self._accept_live_callbacks:
            return
        now = time.monotonic()
        pos_i = int(pos)
        seek_hold_active = False
        if not self._live_mode and self._seek_hold_target_ms >= 0:
            if now >= self._seek_hold_until or abs(pos_i - self._seek_hold_target_ms) <= 12_000:
                self._seek_hold_target_ms = -1
                self._seek_hold_until = 0.0
            else:
                seek_hold_active = True
        if not self._live_mode and not self._user_paused_or_stopped and pos_i > 0:
            if self._resume_unfinished():
                self._last_valid_pos_ms = max(self._last_valid_pos_ms, self._pending_seek_ms)
            elif not seek_hold_active:
                self._last_valid_pos_ms = pos_i
                self._failover_pending = False
        if self._sub_track is not None:
            self._update_subtitle_overlay(pos_i)
        if not self._live_mode and not self._dragging and self._ab_loop.on_position(pos_i):
            return
        if not self._live_mode and not self._auto_seek_kind and self._pending_seek_ms > 2000:
            self._maybe_arm_pending_resume()
        if self._auto_seek_kind:
            self._drive_auto_seek(pos_i)
        if pos_i != self._last_stall_pos:
            self._last_stall_pos = pos_i
            self._stall_since = now
            if self._is_buffering_state and not self._live_mode and pos_i > 0:
                self._buffer_stall_timer.start(self._stall_failover_ms)
        if self._live_mode and not self._playback_started:
            if self._last_live_pos < 0:
                self._live_pos_advances = 0
            elif pos_i > self._last_live_pos and now - self._last_live_pos_at <= 5.0:
                self._live_pos_advances += 1
            else:
                self._live_pos_advances = 0
            self._last_live_pos = pos_i
            self._last_live_pos_at = now
            if self._live_pos_advances >= 2:
                self._mark_live_playback_started()
        if not self._live_mode and not self._dragging and not seek_hold_active:
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(pos_i)
            self.seek_slider.blockSignals(False)
            self._set_time_label_ms(pos_i)
        # Throttled live HUD refresh every 2s so prefetch hit % & throughput stay accurate
        if (
            self._should_poll_media_info_on_tick()
            and now - self._last_hud_refresh >= 2.0
            and (self._live_mode or self._dur_ms > 0)
        ):
            self._last_hud_refresh = now
            self._refresh_media_info()
        # Skip outro automation (checked before prefetch so hitting outro directly advances cleanly)
        outro_ms = int(self._skip_outro_sec) * 1000
        intro_ms = int(self._skip_intro_sec) * 1000
        if (
            not self._live_mode
            and self._auto_next
            and not self._is_auto_next_cancelled_for_current_ep()
            and not self._outro_triggered
            and outro_ms > 0
            and self._dur_ms > outro_ms + max(5_000, intro_ms)
            and pos_i >= self._dur_ms - outro_ms
            and pos_i > max(1_000, intro_ms)
        ):
            self._outro_triggered = True
            self._cancel_next_countdown(suppress_episode=False, announce=False)
            self._advance_to_next_episode_or_emit(from_outro=True)
            return
        # Low-priority background next-episode prefetch at >=85% progress OR <=60s remaining
        eff_end_ms = self._effective_episode_end_ms()
        if (
            not self._live_mode
            and self._auto_next
            and self._sleep_timer.mode != "end"
            and not self._is_auto_next_cancelled_for_current_ep()
            and not self._user_paused_or_stopped
            and not self._resume_unfinished()
            and not self._auto_seek_kind
            and not self._prewarm_next_emitted
            and self._should_prewarm_next(pos_i, eff_end_ms)
        ):
            self._prewarm_next_emitted = True
            self.prewarm_next_requested.emit()
            self._maybe_schedule_self_next_prefetch()
        # Trigger full 5s cancellable auto-next countdown during final 5s before effective end
        if (
            not self._live_mode
            and self._auto_next
            and self._sleep_timer.mode != "end"
            and not self._is_auto_next_cancelled_for_current_ep()
            and not self._user_paused_or_stopped
            and not self._resume_unfinished()
            and not self._auto_seek_kind
            and not self.is_next_countdown_active()
            and eff_end_ms > 10_000
            and pos_i > 0
            and 0 < (eff_end_ms - pos_i) <= NEXT_EPISODE_COUNTDOWN_SECONDS * 1000
        ):
            next_ep = self._find_next_episode_on_current_route()
            next_name = next_ep.name if next_ep is not None else self._prefetch_ep_name
            if next_name:
                self.start_next_episode_countdown(
                    next_name,
                    seconds=NEXT_EPISODE_COUNTDOWN_SECONDS,
                    from_outro=bool(outro_ms > 0),
                )

    def _advance_to_next_episode_or_emit(self, *, from_outro: bool = False) -> None:
        self._emit_progress()
        self._failover_pending = False
        self._auto_failover_seeking = False
        if self._sleep_timer.notify_finished():
            return
        if from_outro:
            self.show_osd("已跳过片尾，连播下一集")
        gen_before = self._playback_generation
        self.episode_finished.emit()
        if self._shut or not _qt_valid(self) or self._playback_generation != gen_before:
            return
        next_ep = self._find_next_episode_on_current_route()
        if next_ep is not None and self._cur_item is not None and self._cur_route is not None:
            self.play_episode(
                self._cur_item,
                self._cur_route,
                next_ep,
                resume_ms=0,
                headers=self._cur_headers,
            )
            if from_outro:
                self.show_osd(f"已跳过片尾，连播「{next_ep.name}」")
            else:
                self.show_osd(f"自动连播：{next_ep.name}")

    def _on_dur(self, dur: int) -> None:
        if self._shut or not _qt_valid(self):
            return
        if self._live_mode and not self._accept_live_callbacks:
            return
        self._dur_ms = max(0, int(dur))
        if self._live_mode:
            if self._dur_ms > 0:
                self._refresh_media_info()
            return
        if self._dur_ms > 0:
            self._load_watchdog.stop()
            self.state_badge.setText("播放中")
            if self._video_viewport is not None or self._video_widget is not None:
                self._show_video_stage()
                if self._is_fullscreen:
                    self._position_fullscreen_overlays()
                self._raise_scrub_bubble_if_active()
            self._refresh_media_info()
        self.seek_slider.setRange(0, self._dur_ms)
        min_resume = 0 if self._auto_failover_seeking else 2000
        min_margin = 1000 if self._auto_failover_seeking else 3000
        if self._pending_seek_ms > min_resume and self._dur_ms > self._pending_seek_ms + min_margin and self._mp is not None:
            self._intro_applied = True
            self._arm_auto_seek("resume", self._pending_seek_ms)
        else:
            self._maybe_arm_intro_skip(immediate_on_loaded=False)

    def _on_state(self, _state) -> None:
        if self._shut or not _qt_valid(self):
            return
        if self._live_mode and not self._accept_live_callbacks:
            return
        self._refresh_icons()
        if self.is_playing():
            self._stall_since = time.monotonic()
            self._sync_player_media_focus()
            if self._live_mode:
                self.state_badge.setText("播放中" if self._playback_started else "缓冲中…")
            else:
                self.state_badge.setText("播放中")
            if self._is_fullscreen:
                self._fs_hide_timer.start()
        elif self._dur_ms > 0 or self._live_mode:
            self.state_badge.setText("已暂停")

    def _on_media_status(self, status) -> None:
        if self._shut or not _qt_valid(self):
            return
        from ..music_player import multimedia

        if self._live_mode and not self._accept_live_callbacks:
            return
        mm = multimedia()
        if mm is None:
            return
        QMediaPlayer, _ = mm
        stalled_status = getattr(QMediaPlayer.MediaStatus, "StalledMedia", None)
        invalid_status = getattr(QMediaPlayer.MediaStatus, "InvalidMedia", None)
        if status == QMediaPlayer.MediaStatus.BufferingMedia or (stalled_status is not None and status == stalled_status):
            if not self._user_paused_or_stopped:
                self.state_badge.setText("缓冲中…")
                if not self._live_mode:
                    self._is_buffering_state = True
                    if not self._buffer_stall_timer.isActive():
                        self._buffer_stall_timer.start(self._stall_failover_ms)
        elif invalid_status is not None and status == invalid_status:
            self._is_buffering_state = False
            self._buffer_stall_timer.stop()
            if not self._user_paused_or_stopped:
                self._on_error(object(), "无效媒体流")
                return
        elif status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            self._is_buffering_state = False
            self._buffer_stall_timer.stop()
            if self._user_paused_or_stopped:
                if self._mp is not None and self.is_playing():
                    try:
                        self._mp.pause()
                    except Exception as exc:
                        _diag_log("E_PLAYBACK_PAUSE", exc, warn=False)
                return
            has_video = self._mp is not None and self._mp.hasVideo()
            has_audio = self._mp_has_audio()
            if self._live_mode:
                if has_video:
                    self._live_audio_stage_hint = False
                    self._mark_live_playback_started()
                    if self._video_viewport is not None or self._video_widget is not None:
                        self._show_video_stage()
                elif has_audio and (status == QMediaPlayer.MediaStatus.BufferedMedia or self.is_playing()):
                    self._mark_live_playback_started()
                    if hasattr(self, "_radio_stage_card"):
                        self._radio_badge_lbl.setText("LIVE RADIO · 正在收听")
                        self._stage_stack.setCurrentWidget(self._radio_stage_card)
            elif self._mp is not None and (has_video or self._dur_ms > 0 or self._sync_mp_duration_if_needed() > 0):
                self._load_watchdog.stop()
                self.state_badge.setText("播放中")
                self._refresh_media_info()
                if self._video_viewport is not None or self._video_widget is not None:
                    self._show_video_stage()
                    if self._is_fullscreen:
                        self._position_fullscreen_overlays()
                    self._raise_scrub_bubble_if_active()
                self._maybe_arm_pending_resume(immediate_on_loaded=True)
                self._maybe_arm_intro_skip(immediate_on_loaded=True)
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._is_buffering_state = False
            self._buffer_stall_timer.stop()
            self._cancel_next_countdown(suppress_episode=False, announce=False)
            if self._user_paused_or_stopped:
                return
            if self._live_mode:
                if (
            self._mid_retries < 1
            and len(self._tried_failover_routes) <= 1
            and self._cur_item
            and self._cur_route
            and self._cur_episode
        ):
                    self._mid_retries += 1
                    self.show_osd("直播流中断，正在同线重连…", duration_ms=1800)
                    self.status_message.emit("直播中断，正在重连…")
                    self.play_episode(
                        self._cur_item,
                        self._cur_route,
                        self._cur_episode,
                        resume_ms=0,
                        headers=self._cur_headers,
                        _is_retry=True,
                    )
                    return
                self._on_error(None, "直播流已结束")
                return
            if self._auto_next and not self._is_auto_next_cancelled_for_current_ep():
                self._advance_to_next_episode_or_emit(from_outro=False)
            else:
                self._emit_progress()
                self._failover_pending = False
                self._sleep_timer.notify_finished()

    def _execute_seamless_route_failover(self, reason: str, saved_pos: int) -> bool:
        """Switch seamlessly to the fastest untried backup route at saved_pos (at most 1 attempt per route)."""
        if self._live_mode or self._shut or not _qt_valid(self) or self._user_paused_or_stopped:
            return False
        if self._cur_item is not None and self._cur_route is not None:
            self._mark_route_tried(self._cur_item, self._cur_route)
        nxt = self._find_next_untried_backup_route()
        if nxt is None:
            return False
        _next_idx, next_route, next_ep = nxt
        self._load_watchdog.stop()
        self._buffer_stall_timer.stop()
        self._is_buffering_state = False
        self._failover_pending = True
        self._last_valid_pos_ms = max(0, int(saved_pos or 0))
        self._restore_software_decode_env()
        msg = str(reason or "线路缓冲超时")
        host_took_over = False
        try:
            host_took_over = self.receivers(SIGNAL("playback_failed(QString)")) > 0
        except Exception:
            host_took_over = False
        gen_before = self._playback_generation
        self.route_failover_requested.emit(msg, self._last_valid_pos_ms)
        self.playback_failed.emit(msg)
        if self._shut or not _qt_valid(self) or self._user_paused_or_stopped:
            return True
        if host_took_over:
            if self._playback_generation != gen_before:
                if self._cur_item is not None and self._cur_route is not None:
                    self._mark_route_tried(self._cur_item, self._cur_route)
                if self._pending_seek_ms > 0:
                    self._auto_failover_seeking = True
            return True
        if self._playback_generation == gen_before:
            self._mark_route_tried(self._cur_item, next_route)
            self.play_episode(
                self._cur_item,
                next_route,
                next_ep,
                resume_ms=self._last_valid_pos_ms,
                headers=self._cur_headers,
                _is_auto_failover=True,
            )
            active_route_name = next_route.name or next_route.source_name or "备用线路"
        else:
            if self._cur_item is not None and self._cur_route is not None:
                self._mark_route_tried(self._cur_item, self._cur_route)
            if self._pending_seek_ms > 0:
                self._auto_failover_seeking = True
            active_route_name = (
                (self._cur_route.name or self._cur_route.source_name)
                if self._cur_route is not None
                else (next_route.name or next_route.source_name or "备用线路")
            )
        osd_msg = f"当前线路卡顿，已自动切换至「{active_route_name}」续播"
        self.show_osd(osd_msg, duration_ms=2200)
        self.status_message.emit(osd_msg)
        return True

    def _on_buffer_stall_timeout(self) -> None:
        if (
            self._shut
            or not _qt_valid(self)
            or self._mp is None
            or not _qt_valid(self._mp)
            or self._user_paused_or_stopped
            or self._live_mode
            or self._dragging
        ):
            return
        try:
            from ..music_player import multimedia

            mm = multimedia()
            if mm is not None and hasattr(self._mp, "playbackState"):
                QMediaPlayer, _ = mm
                if self._mp.playbackState() == QMediaPlayer.PlaybackState.PausedState:
                    return
        except Exception as exc:
            _diag_log("E_STALL_TIMEOUT_CHECK", exc, warn=False)
        saved_pos = self._vod_failover_pos_ms(self.current_position_ms())
        self._last_valid_pos_ms = saved_pos
        if self._execute_seamless_route_failover("当前线路缓冲超时", saved_pos):
            return
        self._on_error(None, "线路缓冲超时")

    def _check_mid_playback_stall(self) -> None:
        """Detect dead initial live manifests (<=2s fast-fail) and silent mid-stream freezes."""
        if self._shut or not _qt_valid(self) or self._mp is None or not _qt_valid(self._mp) or self._dragging or self._user_paused_or_stopped:
            return
        if self._live_mode and not self._accept_live_callbacks:
            return
        now = time.monotonic()
        if self._live_mode and not self._playback_started:
            if self._cur_proxy_url and hasattr(self._proxy, "stream_health_hint"):
                hint = self._proxy.stream_health_hint(self._cur_proxy_url) or {}
                m_status = int(hint.get("manifest_http_status") or 0)
                m_err = str(hint.get("last_manifest_error") or "").strip()
                if m_status in (403, 404, 410, 500, 502, 503, 504) or m_err:
                    self._on_error(None, m_err or f"HTTP {m_status}")
            return
        if not self.is_playing():
            return
        if self._live_mode:
            if now - self._playback_started_at < 5.0:
                return
        elif self._dur_ms <= 0:
            return
        if self._should_poll_media_info_on_tick():
            self._refresh_media_info()
        if self._stall_since <= 0.0:
            self._stall_since = now
            return
        stalled_sec = now - self._stall_since
        threshold = self._effective_stall_threshold_sec()
        if (
            not self._live_mode
            and not self._stall_failover_custom
            and not self._has_untried_backup_route()
            and self._auto_seek_kind == "resume"
            and self._auto_seek_tries > 0
        ):
            threshold = max(threshold, 18.0)
        if stalled_sec < threshold:
            return
        cur_pos = self.current_position_ms()
        if self._live_mode:
            if cur_pos != self._last_stall_pos:
                self._last_stall_pos = cur_pos
                self._stall_since = now
                return
        elif cur_pos >= self._dur_ms - 2500:
            return
        vod_resume_ms = 0 if self._live_mode else self._vod_failover_pos_ms(cur_pos)
        if not self._live_mode:
            self._last_valid_pos_ms = vod_resume_ms
            if self._has_untried_backup_route() and (
                self._is_buffering_state
                or self._stall_failover_custom
                or self._raw_mp_position_ms() > 0
                or self._mid_retries >= 1
            ):
                self._stall_since = now
                if self._execute_seamless_route_failover("当前线路卡顿", vod_resume_ms):
                    return
        if (
            self._mid_retries < 1
            and len(self._tried_failover_routes) <= 1
            and self._cur_item
            and self._cur_route
            and self._cur_episode
        ):
            self._mid_retries += 1
            self._stall_since = now
            self.show_osd("节点卡顿，正在同线重连…", duration_ms=1800)
            self.status_message.emit("播放卡顿，正在重连…")
            self.play_episode(
                self._cur_item,
                self._cur_route,
                self._cur_episode,
                resume_ms=0 if self._live_mode else vod_resume_ms,
                headers=self._cur_headers,
                _is_retry=True,
            )
        else:
            self._stall_since = now
            self._on_error(None, "播中节点缓冲超时")

    def _on_load_timeout(self) -> None:
        if self._shut or not _qt_valid(self) or self._mp is None or not _qt_valid(self._mp) or self._user_paused_or_stopped or (self._live_mode and not self._accept_live_callbacks):
            return
        try:
            from ..music_player import multimedia

            mm = multimedia()
            if mm is not None and hasattr(self._mp, "playbackState"):
                QMediaPlayer, _ = mm
                if self._mp.playbackState() == QMediaPlayer.PlaybackState.PausedState:
                    return
        except Exception as exc:
            _diag_log("E_LOAD_TIMEOUT_CHECK", exc, warn=False)
        if self._live_mode:
            if self._playback_started:
                return
            self._on_error(None, "线路缓冲超时")
            return
        try:
            if self._mp.hasVideo() and (self._dur_ms > 0 or self._mp.position() > 0):
                return
        except Exception as exc:
            _diag_log("E_LOAD_TIMEOUT_CHECK", exc, warn=False)
        self._last_valid_pos_ms = self._vod_failover_pos_ms()
        self._on_error(None, "线路缓冲超时")

    def _on_error(self, _err, err_str: str = "") -> None:
        if self._shut or not _qt_valid(self) or self._user_paused_or_stopped:
            return
        if self._live_mode and not self._accept_live_callbacks:
            return
        saved_pos = 0 if self._live_mode else self._vod_failover_pos_ms()
        if (
            not self._sw_decode_retried
            and self._cur_episode is not None
            and self._mp is not None
            and is_hw_decode_failure(_err, str(err_str or ""), codec_hint=self._video_codec_hint)
        ):
            if self._attempt_software_decode_retry(reason=str(err_str or ""), resume_ms=saved_pos):
                return
        if not self._live_mode:
            self._last_valid_pos_ms = saved_pos
            if self._execute_seamless_route_failover(str(err_str or "线路加载失败"), saved_pos):
                return
        if (
            not self._live_mode
            and self._mid_retries < 1
            and len(self._tried_failover_routes) <= 1
            and saved_pos > 0
            and self._cur_item is not None
            and self._cur_route is not None
            and self._cur_episode is not None
        ):
            self._mid_retries += 1
            self.show_osd("连接异常，正在原位重连…", duration_ms=1800)
            self.status_message.emit("连接中断，正在重连…")
            self.play_episode(
                self._cur_item,
                self._cur_route,
                self._cur_episode,
                resume_ms=saved_pos,
                headers=self._cur_headers,
                _is_retry=True,
            )
            return
        ep_url = str(self._cur_episode.url or "") if self._cur_episode is not None else ""
        if (
            not self._remux_retried
            and (self._live_mode or len(self._tried_failover_routes) <= 1)
            and self._cur_episode is not None
            and ep_url
            and not ep_url.lower().startswith("file:")
            and self._mp is not None
            and (_err is not None or self._mid_retries >= 1)
        ):
            from ...core.live_ffmpeg_bridge import resolve_ffmpeg_exe

            if resolve_ffmpeg_exe():
                try:
                    trusted_proxy = self._live_proxy if self._live_mode else None
                    if not self._live_mode and self._host is not None and hasattr(self._host, "s"):
                        try:
                            trusted_proxy = self._host.s.proxy_for("sites") or None
                        except Exception as exc:
                            _diag_log("E_PROXY_ADDR", exc, warn=False)
                            trusted_proxy = None
                    if not self._live_mode:
                        self._dur_ms = 0
                        self._intro_applied = False
                        self._cancel_auto_seek()
                        self._last_valid_pos_ms = saved_pos
                        if saved_pos > 0:
                            self._pending_seek_ms = saved_pos
                    prev_proxy_url = self._cur_proxy_url
                    prev_base_url = self._base_live_proxy_url
                    remux_start_sec = 0.0 if self._live_mode else max(0.0, saved_pos / 1000.0)
                    try:
                        remux_url = self._proxy.register_remux_stream(
                            ep_url,
                            headers=self._cur_headers,
                            public_only=self._live_mode,
                            trusted_proxy=trusted_proxy,
                            start_sec=remux_start_sec,
                        )
                    except TypeError:
                        remux_url = self._proxy.register_remux_stream(
                            ep_url,
                            headers=self._cur_headers,
                            public_only=self._live_mode,
                            trusted_proxy=trusted_proxy,
                        )
                    self._remux_retried = True
                    self._cur_proxy_url = remux_url
                    if self._live_mode:
                        self._base_live_proxy_url = remux_url
                    self._pin_proxy_stream(remux_url)
                    if prev_proxy_url and prev_proxy_url != remux_url:
                        self._cancel_proxy_stream(prev_proxy_url)
                    if prev_base_url and prev_base_url not in (prev_proxy_url, remux_url):
                        self._cancel_proxy_stream(prev_base_url)
                    self._mp.stop()
                    if prev_proxy_url:
                        self._mp.setSource(QUrl())
                    self._mp.setSource(QUrl(remux_url))
                    self._mp.play()
                    self._load_watchdog.start(6000 if self._live_mode else 8000)
                    self.state_badge.setText("兼容解码中…")
                    self.show_osd("正在切换兼容解码…", duration_ms=1800)
                    self.status_message.emit("解码失败，正在切换兼容模式…")
                    if self._live_mode:
                        self.live_remux_started.emit()
                    return
                except Exception as exc:
                    _diag_log("E_REMUX_FALLBACK", exc)
                    self._remux_retried = True
        gen = self._playback_generation
        self._load_watchdog.stop()
        self._buffer_stall_timer.stop()
        self._is_buffering_state = False
        if self._live_mode:
            self._accept_live_callbacks = False
            self._stall_timer.stop()
            self._save_timer.stop()
            prev_proxy_url = self._cur_proxy_url
            prev_base_url = self._base_live_proxy_url
            self._cur_proxy_url = ""
            self._base_live_proxy_url = ""
            if prev_proxy_url:
                self._cancel_proxy_stream(prev_proxy_url)
            if prev_base_url and prev_base_url != prev_proxy_url:
                self._cancel_proxy_stream(prev_base_url)
            if self._mp is not None and _qt_valid(self._mp):
                try:
                    self._mp.stop()
                    self._mp.setSource(QUrl())
                except Exception as exc:
                    _diag_log("E_LIVE_STOP", exc, warn=False)
        else:
            self._stall_timer.stop()
            self._failover_pending = True
            self._last_valid_pos_ms = saved_pos
        self._last_time_lbl_secs = None
        self.time_lbl.setText("00:00 / 00:00")
        self.state_badge.setText("失败" if self._live_mode else "切线中…")
        msg = str(err_str or "线路连接失败或编码不受支持")
        if self._live_mode:
            self._placeholder.setText(
                f"当前频道播放失败：{msg}\n\n可重试、换频道或用外置播放器"
            )
        else:
            self._placeholder.setText(
                f"当前线路播放失败：{msg}\n\n正在换源，仍无法播放时可用外置播放器"
            )
        self._stage_stack.setCurrentWidget(self._placeholder)
        if self._is_fullscreen:
            self._position_fullscreen_overlays()
        if not self._live_mode:
            self.route_failover_requested.emit(msg, saved_pos)
        self.playback_failed.emit(msg)
        if self._live_mode:
            self.live_playback_failed.emit(gen, msg)

    def _step_rate(self, delta: int) -> None:
        if self._live_mode:
            return
        nxt = max(0, min(len(self._RATES) - 1, self._rate_idx + delta))
        if nxt == self._rate_idx:
            self.show_osd(f"倍速：{self._RATES[self._rate_idx]:g}x")
            return
        self._rate_idx = nxt
        self._apply_current_rate()

    def _reset_rate(self) -> None:
        if self._live_mode:
            return
        default_idx = self._RATES.index(1.0)
        if self._rate_idx != default_idx:
            self._step_rate(default_idx - self._rate_idx)
        else:
            self._apply_current_rate()

    def _cycle_rate(self) -> None:
        if self._live_mode:
            return
        self._rate_idx = (self._rate_idx + 1) % len(self._RATES)
        self._apply_current_rate()

    def _apply_current_rate(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        rate = self._RATES[self._rate_idx]
        self.rate_btn.setText(f"{rate:g}x")
        rate_ok = True
        if self._mp is not None and _qt_valid(self._mp) and hasattr(self._mp, "setPlaybackRate"):
            try:
                self._mp.setPlaybackRate(rate)
            except Exception as exc:
                rate_ok = False
                self._last_diag_code = "E_PLAYBACK_RATE"
                _diag_log("E_PLAYBACK_RATE", exc)
                self.show_osd("切换倍速失败")
                self.status_message.emit(f"切换倍速失败（E_PLAYBACK_RATE）：{exc}")
        self._emit_prefs()
        if rate_ok:
            self.show_osd(f"倍速：{rate:g}x")

    def _step_volume(self, delta: int) -> None:
        nxt = max(0, min(100, self.vol_slider.value() + int(delta)))
        self.vol_slider.setValue(nxt)
        if delta > 0 and nxt > 0 and self.mute_btn.isChecked():
            self.mute_btn.blockSignals(True)
            self.mute_btn.setChecked(False)
            self.mute_btn.blockSignals(False)
            if self._audio_out is not None and _qt_valid(self._audio_out):
                try:
                    self._audio_out.setMuted(False)
                except Exception as exc:
                    _diag_log("E_AUDIO_OUT", exc, warn=False)
            self._refresh_icons()
            self._emit_prefs()
        self.show_osd(f"音量 {nxt}%")

    def _on_mute_toggled(self, muted: bool) -> None:
        self._refresh_icons()
        if self._audio_out is not None and _qt_valid(self._audio_out):
            try:
                self._audio_out.setMuted(bool(muted))
            except Exception as exc:
                _diag_log("E_AUDIO_OUT", exc, warn=False)
        self._emit_prefs()
        self.show_osd("已静音" if muted else f"音量 {self.vol_slider.value()}%")

    def _on_volume_changed(self, val: int) -> None:
        if self._audio_out is not None and _qt_valid(self._audio_out):
            try:
                self._audio_out.setVolume(max(0.0, min(1.0, val / 100.0)))
            except Exception as exc:
                _diag_log("E_AUDIO_OUT", exc, warn=False)
        self._vol_save_timer.start()

    def _on_ad_filter_toggled(self, checked: bool) -> None:
        self._filter_ads = bool(checked)
        self._save_toggle_prefs()
        self._emit_prefs()
        self.show_osd("去广告：开" if checked else "去广告：关")

    def _on_auto_next_toggled(self, checked: bool) -> None:
        self._auto_next = bool(checked)
        if not checked:
            self._next_banner.hide()
            self.cancel_next_episode_prefetch(reset_emitted=True)
        self._save_toggle_prefs()
        self._emit_prefs()
        self.auto_next_changed.emit(self._auto_next)
        self.show_osd("自动连播下一集：开" if checked else "自动连播下一集：关")

    def flush_progress(self, *, force: bool = True) -> int:
        """Synchronously emit the latest valid playback position snapshot and return emitted position_ms."""
        if self._live_mode or self._cur_item is None or self._cur_route is None or self._cur_episode is None:
            return 0
        raw_pos = self._raw_mp_position_ms()
        if self._resume_unfinished():
            if not force:
                return 0
            pos = max(int(self._last_valid_pos_ms or 0), int(self._pending_seek_ms or 0), raw_pos)
        else:
            pos = raw_pos if raw_pos > 0 else int(self._last_valid_pos_ms or 0)
            if pos > 0:
                self._last_valid_pos_ms = pos
        dur = int(self._dur_ms or 0)
        if dur <= 0 and self._mp is not None and _qt_valid(self._mp) and hasattr(self._mp, "duration"):
            try:
                dur = max(0, int(self._mp.duration() or 0))
            except Exception:
                dur = 0
        if pos <= 0 and dur <= 0:
            return 0
        self.progress_snapshot.emit(
            self._cur_item,
            self._cur_route.name,
            self._cur_episode.index,
            self._cur_episode.name,
            # A local-cache playback records the original remote URL so resume still works after cache removal.
            self._cur_raw_url or self._cur_episode.url,
            pos,
            dur,
        )
        return pos

    def _emit_progress(self) -> None:
        self.flush_progress(force=False)

    def _emit_download_current(self) -> None:
        if self._hides("download"):
            return
        if self._cur_episode is None:
            self.status_message.emit("当前没有正在播放的视频流")
            return
        title = f"{self._cur_item.title} {self._cur_episode.name}" if self._cur_item else self._cur_episode.name
        self.download_episode_requested.emit(self._cur_episode.url, title)

    def _open_in_external_player(self) -> None:
        if not self._cur_proxy_url:
            self.status_message.emit(
                "播放频道后可用外置播放器打开"
                if self._live_mode
                else "播放剧集后可用外置播放器打开"
            )
            return
        label, exe = find_external_video_player()
        if not exe:
            self.status_message.emit("找不到外置播放器，安装 PotPlayer、MPV 或 VLC 后重试")
            return
        try:
            cmd = [exe, self._cur_proxy_url]
            if self._ext_sub_path and Path(self._ext_sub_path).is_file():
                if label == "MPV":
                    cmd.append(f"--sub-file={self._ext_sub_path}")
                elif label == "VLC":
                    cmd.append(f"--sub-file={self._ext_sub_path}")
                elif label == "PotPlayer":
                    cmd.extend(["/sub", self._ext_sub_path])
            _popen_media_subprocess(cmd)
            if self.is_playing() and self._mp is not None:
                self.pause_if_playing()
            self.status_message.emit(f"已通过 {label} 打开本地代理流")
        except Exception as exc:
            self.status_message.emit(f"启动外部播放器失败：{exc}")

    def _disconnect_media_player_signals(self) -> None:
        mp = self._mp
        if mp is None or not _qt_valid(mp):
            return
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for sig_name, slot in (
                ("positionChanged", self._on_pos),
                ("durationChanged", self._on_dur),
                ("playbackStateChanged", self._on_state),
                ("mediaStatusChanged", self._on_media_status),
                ("errorOccurred", self._on_error),
                ("seekableChanged", self._on_seekable_changed),
                ("bufferProgressChanged", self._on_buffer_progress),
                ("metaDataChanged", self._refresh_media_info),
                ("tracksChanged", self._on_tracks_changed),
            ):
                sig = getattr(mp, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def shutdown(self) -> None:
        if self._shutdown_done:
            return
        if _qt_valid(self):
            self.flush_progress(force=True)
        self._shut = True
        self._shutdown_done = True
        if _qt_valid(self):
            self._hide_scrub_bubble()
        self._cleanup_dlna_workers()
        self._dlna_device = None
        if hasattr(self, "_dlna_banner") and _qt_valid(self._dlna_banner):
            try:
                self._dlna_banner.hide()
            except RuntimeError:
                pass
        self._disconnect_media_player_signals()
        if not self._tools_shut:
            self._tools_shut = True
            for obj, sig_name, slot in (
                (self._bookmarks, "changed", self._on_bookmarks_changed),
                (self._bookmarks, "io_error", self._on_bookmarks_io_error),
                (self._frame_transform, "transform_changed", self._on_frame_transform_changed),
                (self._intro_outro, "changed", self._on_intro_outro_memory_changed),
            ):
                if _qt_valid(obj):
                    sig = getattr(obj, sig_name, None)
                    if sig is not None:
                        try:
                            sig.disconnect(slot)
                        except (RuntimeError, TypeError):
                            pass
            for tool in (
                self._sleep_timer,
                self._ab_loop,
                self._bookmarks,
                self._frame_stepper,
                self._frame_transform,
                self._intro_outro,
            ):
                try:
                    tool.shutdown()
                except RuntimeError:
                    pass
        if getattr(self, "_theme_bound", False):
            self._theme_bound = False
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()
            else:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    try:
                        studio_theme.theme_changed.disconnect(self._refresh_icons)
                    except (RuntimeError, TypeError):
                        pass
        self.suspend_idle_timers(flush=False, remember_for_show=False)
        for overlay in (
            getattr(self, "_osd", None),
            getattr(self, "_subtitle_overlay", None),
            getattr(self, "_scrub_bubble_popup", None),
        ):
            if _qt_valid(overlay):
                try:
                    overlay.shutdown()
                except RuntimeError:
                    pass
        self.cancel_next_episode_prefetch(reset_emitted=True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            try:
                self.next_episode_prefetched.disconnect(self._on_prefetch_ready_ui)
            except (RuntimeError, TypeError):
                pass
        with self._prewarm_lock:
            self._prewarmed_pool.clear()
            self._prewarm_inflight.clear()
            self._prewarmed_next = ("", "")
            self._prewarmed_next_meta = (0, 0.0)
            self._prefetch_target_url = ""
            self._prefetch_ep_name = ""
            self._prefetch_inflight.clear()
        if _qt_valid(self):
            self.stop_playback()
        self._restore_software_decode_env()
        if self._audio_out is not None and _qt_valid(self._audio_out):
            from ..audio_routing import unfollow_default_audio_output

            unfollow_default_audio_output(self._audio_out)
        self._release_player_media_focus()
        self._cancel_proxy_stream()
        if self._proxy is not None:
            stop_fn = getattr(self._proxy, "stop", None)
            if callable(stop_fn):
                stop_fn()

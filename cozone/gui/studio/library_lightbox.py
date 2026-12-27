"""Embedded Library Lightbox stage & filmstrip overlay."""
from __future__ import annotations

import concurrent.futures
import logging
import os
from pathlib import Path
import re
import threading
import time
import weakref
import xml.etree.ElementTree as ET
import zipfile

from PySide6.QtCore import QBuffer, QByteArray, QEvent, QIODevice, QPoint, QPointF, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication, QImage, QImageReader, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ...core.library import author_label
from ..library_presentation import _fmt_date, _label_platform, src_label, tag_list, type_badge
from ..task_model import fmt_bytes
from .motion import _CrossfadeVeil, animate_property, motion_enabled
from .qt_utils import safe_disconnect
from .theme import ensure_wcag_contrast, mono_font, studio_theme
from .widgets import FlowLayout, StudioCard, _bind_theme_changed

_LOG = logging.getLogger(__name__)


_IMAGE_EXTS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif", ".heic", ".heif", ".jfif", ".ico"}
)
_VIDEO_EXTS: frozenset[str] = frozenset({".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"})
_AUDIO_EXTS: frozenset[str] = frozenset({".mp3", ".flac", ".wav", ".m4a", ".ogg", ".aac", ".opus", ".ape", ".dsf"})
_TEXT_DOC_EXTS: frozenset[str] = frozenset({".txt", ".md", ".nfo", ".csv", ".log", ".json"})
_BOOK_DOC_EXTS: frozenset[str] = frozenset({".epub", ".pdf"})
_SYNC_DECODE_GRACE_BYTES = 512 * 1024
_PLAYBACK_RATES: tuple[float, ...] = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0)
_DEFAULT_RATE_IDX = 2  # 1.0x
_SEEK_STEP_MS = 5000
_FINE_SEEK_STEP_MS = 3000
_TEMP_BOOST_RATE = 2.5
_TEMP_BOOST_HOLD_MS = 280
_TEMP_BOOST_OSD_TEXT = "2.5x 倍速快进中"
_STAGE_CLICK_DEBOUNCE_MS = 180
_ASPECT_MODES: tuple[tuple[str, str, float | None], ...] = (
    ("fit", "适应", None),
    ("fill", "铺满裁切", None),
    ("16:9", "16:9", 16.0 / 9.0),
    ("4:3", "4:3", 4.0 / 3.0),
    ("21:9", "21:9", 21.0 / 9.0),
)


def _encode_qimage_png(img: QImage) -> bytes:
    """Encode a QImage to verified PNG bytes in memory."""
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


def _media_status_name(status: object) -> str:
    """Extract normalized QMediaPlayer.MediaStatus enum name without importing QtMultimedia."""
    name = getattr(status, "name", None)
    if isinstance(name, str) and name:
        return name
    txt = str(status or "")
    if "." in txt:
        txt = txt.rsplit(".", 1)[-1]
    return txt


def _playback_state_is_playing(state: object) -> bool:
    """Return True when a QMediaPlayer.PlaybackState value represents PlayingState."""
    name = getattr(state, "name", None)
    if isinstance(name, str) and name:
        return name == "PlayingState"
    txt = str(state or "")
    if "." in txt:
        txt = txt.rsplit(".", 1)[-1]
    return txt == "PlayingState"


try:
    from .section_kit import is_qt_valid as _is_qt_valid
except ImportError:
    from .library_model import _is_qt_valid as _is_qt_valid


def extract_document_preview(path: str, *, max_chars: int = 12000) -> str:
    """Extract safe bounded text or structural outline preview for .txt/.md/.epub/.pdf documents."""
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext in _TEXT_DOC_EXTS:
        with open(path, "r", encoding="utf-8", errors="replace") as fp:
            txt = fp.read(max_chars + 1)
        return (txt[:max_chars] + "\n\n…（内容已截断预览，点击外部打开完整查看）") if len(txt) > max_chars else txt

    if ext == ".epub":
        lines: list[str] = ["[EPUB 电子书目录结构预览]"]
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = zf.namelist()
                opf = next((n for n in names if n.lower().endswith(".opf")), "")
                if opf:
                    opf_txt = zf.read(opf).decode("utf-8", errors="ignore")
                    try:
                        root = ET.fromstring(opf_txt)
                        for el in root.iter():
                            tag = el.tag.rsplit("}", 1)[-1].lower()
                            if tag in ("title", "creator") and el.text and el.text.strip():
                                lbl = "书名" if tag == "title" else "作者"
                                lines.append(f"{lbl}：{el.text.strip()}")
                    except ET.ParseError:
                        for tag, lbl in (("title", "书名"), ("creator", "作者")):
                            m = re.search(rf"<(?:\w+:)?{tag}\b[^>]*>([^<]+)</", opf_txt, re.I)
                            if m:
                                lines.append(f"{lbl}：{m.group(1).strip()}")
                ncx = next((n for n in names if n.lower().endswith((".ncx", "nav.xhtml", "toc.xhtml"))), "")
                if ncx:
                    lines.append("")
                    lines.append("目录章节：")
                    troot = ET.fromstring(zf.read(ncx))
                    chapters: list[str] = []
                    for el in troot.iter():
                        tag = el.tag.rsplit("}", 1)[-1].lower()
                        if tag in ("text", "a") and el.text and el.text.strip():
                            c = el.text.strip()
                            if c not in chapters:
                                chapters.append(c)
                        if len(chapters) >= 40:
                            break
                    for i, ch in enumerate(chapters, 1):
                        lines.append(f"  {i}. {ch}")
                htmls = [n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))]
                if htmls and len(lines) < 5:
                    lines.append(f"正文章节文件数：{len(htmls)}")
        except Exception as exc:
            lines.append(f"（解析 EPUB 元数据受限：{exc}）")
        return "\n".join(lines)[:max_chars]

    if ext == ".pdf":
        lines = ["[PDF 文档摘要预览]"]
        try:
            with open(path, "rb") as fp:
                raw = fp.read(256 * 1024)
            text_head = raw.decode("latin-1", errors="ignore")
            pages = len(re.findall(r"/Type\s*/Page\b", text_head))
            if pages:
                lines.append(f"检测页面引用：约 {pages} 页（前 256KB 扫描）")
            titles = re.findall(r"/Title\s*\(([^)]{2,120})\)", text_head)
            if titles:
                lines.append(f"文档标题：{titles[0]}")
            lines.append("提示：点击右下角「外部打开 / 播放」可使用默认 PDF 阅读器完整阅读。")
        except Exception as exc:
            lines.append(f"（无法读取 PDF 头部信息：{exc}）")
        return "\n".join(lines)

    return ""


def _fmt_media_ms(ms: int) -> str:
    sec = max(0, int(ms or 0) // 1000)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class _LightboxImageStage(QLabel):
    """Zoom/pan-capable image preview stage keeping QLabel compatibility for text fallbacks & transitions."""

    zoom_changed = Signal(float)

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumHeight(320)
        self._orig_pix: QPixmap | None = None
        self._zoom: float = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._dragging = False
        self._drag_pos = QPointF()

    @property
    def has_image(self) -> bool:
        return self._orig_pix is not None and not self._orig_pix.isNull()

    @property
    def zoom_factor(self) -> float:
        return self._zoom

    def source_pixmap(self) -> QPixmap | None:
        return self._orig_pix

    def setPixmap(self, pix: QPixmap) -> None:  # noqa: N802
        if pix is None or pix.isNull():
            self._orig_pix = None
            self._zoom = 1.0
            self._pan = QPointF(0.0, 0.0)
            self._dragging = False
            self.setCursor(Qt.ArrowCursor)
            super().setPixmap(QPixmap())
            self.zoom_changed.emit(1.0)
            self.update()
            return
        self.set_source_pixmap(pix)

    def set_source_pixmap(self, pix: QPixmap) -> None:
        self.setText("")
        self._orig_pix = pix
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._dragging = False
        self.setCursor(Qt.ArrowCursor)
        self.zoom_changed.emit(1.0)
        self.update()

    def _fit_rect(self) -> QRectF:
        area = QRectF(self.rect()).adjusted(8.0, 8.0, -8.0, -8.0)
        if area.width() <= 4.0 or area.height() <= 4.0 or not self.has_image:
            return area
        pw = max(1.0, float(self._orig_pix.width()))
        ph = max(1.0, float(self._orig_pix.height()))
        scale = min(area.width() / pw, area.height() / ph)
        dw, dh = pw * scale, ph * scale
        return QRectF(area.center().x() - dw / 2.0, area.center().y() - dh / 2.0, dw, dh)

    def fit_1to1_factor(self) -> float:
        fr = self._fit_rect()
        if not self.has_image or fr.width() <= 1.0:
            return 1.0
        return max(0.25, min(4.0, float(self._orig_pix.width()) / float(fr.width())))

    def _clamp_pan(self, pan: QPointF) -> QPointF:
        fr = self._fit_rect()
        dw = fr.width() * self._zoom
        dh = fr.height() * self._zoom
        vw = max(1.0, float(self.width()) - 16.0)
        vh = max(1.0, float(self.height()) - 16.0)
        max_x = max(0.0, (dw - vw) / 2.0 + 24.0) if dw > vw else 0.0
        max_y = max(0.0, (dh - vh) / 2.0 + 24.0) if dh > vh else 0.0
        return QPointF(max(-max_x, min(max_x, pan.x())), max(-max_y, min(max_y, pan.y())))

    def set_zoom(self, zoom: float) -> None:
        self._zoom = max(0.25, min(4.0, float(zoom)))
        if self._zoom <= 1.01:
            self._pan = QPointF(0.0, 0.0)
        else:
            self._pan = self._clamp_pan(self._pan)
        self.setCursor(Qt.OpenHandCursor if (self.has_image and self._zoom > 1.01) else Qt.ArrowCursor)
        self.zoom_changed.emit(self._zoom)
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        if not self.has_image:
            super().wheelEvent(event)
            return
        dy = event.angleDelta().y()
        if dy == 0:
            return
        step = 1.15 if dy > 0 else (1.0 / 1.15)
        self.set_zoom(self._zoom * step)
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self.has_image and self._zoom > 1.01 and event.button() == Qt.LeftButton:
            self._dragging = True
            self._drag_pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._dragging and self.has_image:
            pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
            self._pan = self._clamp_pan(self._pan + (pos - self._drag_pos))
            self._drag_pos = pos
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._dragging and event.button() == Qt.LeftButton:
            self._dragging = False
            self.setCursor(Qt.OpenHandCursor if self._zoom > 1.01 else Qt.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if self.has_image and event.button() == Qt.LeftButton:
            target = 1.0 if self._zoom > 1.05 else max(1.8, self.fit_1to1_factor())
            self.set_zoom(target)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def apply_theme(self) -> None:
        if not _is_qt_valid(self):
            return
        stage_bg = studio_theme.token("surface0" if studio_theme.is_dark else "card2")
        border = studio_theme.token("border")
        muted = studio_theme.token("muted")
        self.setStyleSheet(
            f"QLabel {{ background: {stage_bg}; color: {muted}; "
            f"border: 1px solid {border}; border-radius: 10px; }}"
        )
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        if not self.has_image:
            super().paintEvent(event)
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        stage_bg = QColor(studio_theme.token("surface0" if studio_theme.is_dark else "card2"))
        p.setPen(Qt.NoPen)
        p.setBrush(stage_bg)
        p.drawRoundedRect(QRectF(self.rect()), 10.0, 10.0)
        fr = self._fit_rect()
        dw = fr.width() * self._zoom
        dh = fr.height() * self._zoom
        self._pan = self._clamp_pan(self._pan)
        cx = self.width() / 2.0 + self._pan.x()
        cy = self.height() / 2.0 + self._pan.y()
        dst = QRectF(cx - dw / 2.0, cy - dh / 2.0, dw, dh)
        p.drawPixmap(dst, self._orig_pix, QRectF(self._orig_pix.rect()))
        p.end()


class _LightboxSeekSlider(QSlider):
    """Click-to-jump horizontal seek slider with smooth drag & hover timestamp tracking."""

    jump_requested = Signal(int)
    jump_committed = Signal(int)
    hover_changed = Signal(int, float)
    hover_left = Signal()

    def __init__(self, orientation: Qt.Orientation, parent: QWidget | None = None):
        super().__init__(orientation, parent)
        self._press_dragging = False
        self._hover_value_ms: int | None = None
        self._hover_text: str = ""
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

    @property
    def hover_timestamp_text(self) -> str:
        return self._hover_text

    def value_for_x(self, x: float) -> int:
        lo, hi = self.minimum(), self.maximum()
        if hi <= lo:
            return lo
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
        if groove.width() > max(4, handle.width()):
            span_min = groove.x() + handle.width() // 2
            span_len = max(1, groove.width() - handle.width())
        else:
            span_min = 0
            span_len = max(1, self.width() - 1)
        pos = max(0, min(span_len, int(round(x)) - span_min))
        return int(QStyle.sliderValueFromPosition(lo, hi, pos, span_len, opt.upsideDown))

    def _emit_hover_preview(self, x: float) -> int:
        val = self.value_for_x(x)
        txt = _fmt_media_ms(val)
        self._hover_value_ms = val
        self._hover_text = txt
        self.hover_changed.emit(val, float(x))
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
        QToolTip.showText(gpos, txt, self)
        return val

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.maximum() > self.minimum():
            x = event.position().x() if hasattr(event, "position") else float(event.x())
            val = self._emit_hover_preview(x)
            self._press_dragging = True
            self.setValue(val)
            self.sliderPressed.emit()
            self.sliderMoved.emit(val)
            self.jump_requested.emit(val)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        x = event.position().x() if hasattr(event, "position") else float(event.x())
        if self.maximum() > self.minimum():
            val = self._emit_hover_preview(x)
            if self._press_dragging:
                self.setValue(val)
                self.sliderMoved.emit(val)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._press_dragging:
            self._press_dragging = False
            x = event.position().x() if hasattr(event, "position") else float(event.x())
            val = self.value_for_x(x)
            self.setValue(val)
            self.sliderReleased.emit()
            self.jump_committed.emit(val)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_value_ms = None
        self._hover_text = ""
        QToolTip.hideText()
        self.hover_left.emit()
        super().leaveEvent(event)


class _SeekHoverPill(QLabel):
    """Floating theme-adaptive timestamp preview pill anchored above the Lightbox seekbar."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self.setObjectName("lightboxSeekHoverPill")
        self.setAlignment(Qt.AlignCenter)
        self.setFont(mono_font(10))
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.hide()
        self.apply_theme()

    def apply_theme(self) -> None:
        if not _is_qt_valid(self):
            return
        bg = studio_theme.token("menu" if studio_theme.is_dark else "card2")
        border = studio_theme.token("border_strong" if studio_theme.is_dark else "border")
        fg = ensure_wcag_contrast(studio_theme.token("text"), bg, min_ratio=4.5)
        self.setStyleSheet(
            f"QLabel#lightboxSeekHoverPill {{ background: {bg}; color: {fg}; "
            f"border: 1px solid {border}; border-radius: 6px; padding: 2px 7px; }}"
        )
        self.update()


class _LightboxStageOsd(QLabel):
    """Crisp click-through floating OSD pill anchored over the Lightbox video stage."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self._shut = False
        self._persistent = False
        self._use_tool_window = os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
        self.setObjectName("lightboxStageOsd")
        self.setAlignment(Qt.AlignCenter)
        self.setTextFormat(Qt.PlainText)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        if self._use_tool_window:
            self.setWindowFlags(
                Qt.Tool
                | Qt.FramelessWindowHint
                | Qt.WindowDoesNotAcceptFocus
                | Qt.WindowTransparentForInput
                | Qt.WindowStaysOnTopHint
            )
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(1200)
        self._hide_timer.timeout.connect(self._on_timeout)
        self.hide()
        self.apply_theme()

    @property
    def is_persistent(self) -> bool:
        return self._persistent and self.isVisible()

    def osd_fill_color(self) -> QColor:
        base = QColor(studio_theme.token("menu" if studio_theme.is_dark else "card2"))
        base.setAlpha(240 if studio_theme.is_dark else 244)
        return base

    def osd_border_color(self) -> QColor:
        edge = QColor(studio_theme.token("border_strong" if studio_theme.is_dark else "border"))
        edge.setAlpha(215)
        return edge

    def osd_text_color(self) -> QColor:
        card_col = QColor(studio_theme.token("surface0" if studio_theme.is_dark else "card"))
        fill = self.osd_fill_color()
        a = fill.alphaF()
        eff_bg = QColor(
            int(round(fill.red() * a + card_col.red() * (1.0 - a))),
            int(round(fill.green() * a + card_col.green() * (1.0 - a))),
            int(round(fill.blue() * a + card_col.blue() * (1.0 - a))),
        ).name()
        return QColor(ensure_wcag_contrast(studio_theme.token("text"), eff_bg, min_ratio=4.5))

    def apply_theme(self) -> None:
        if self._shut or not _is_qt_valid(self):
            return
        fill = self.osd_fill_color()
        border = self.osd_border_color()
        fg = self.osd_text_color().name()
        self.setStyleSheet(
            "QLabel#lightboxStageOsd {"
            f"  background: rgba({fill.red()}, {fill.green()}, {fill.blue()}, {fill.alpha()});"
            f"  color: {fg};"
            f"  border: 1px solid rgba({border.red()}, {border.green()}, {border.blue()}, {border.alpha()});"
            "  border-radius: 10px;"
            "  padding: 6px 14px;"
            "  font-size: 13px;"
            "  font-weight: 600;"
            "}"
        )
        self.update()

    def reposition(self, anchor_widget: QWidget) -> None:
        if self._shut or not _is_qt_valid(self) or not _is_qt_valid(anchor_widget):
            return
        self.adjustSize()
        if self._use_tool_window:
            top_center = anchor_widget.mapToGlobal(QPoint(anchor_widget.width() // 2, 20))
            self.move(top_center.x() - self.width() // 2, top_center.y())
            return
        host = self.parentWidget()
        if host is None or not _is_qt_valid(host):
            return
        top_center = anchor_widget.mapTo(host, QPoint(anchor_widget.width() // 2, 20))
        px = max(8, min(max(8, host.width() - self.width() - 8), top_center.x() - self.width() // 2))
        py = max(8, min(max(8, host.height() - self.height() - 8), top_center.y()))
        self.move(px, py)

    def flash(self, anchor_widget: QWidget, text: str, *, duration_ms: int = 1200) -> None:
        if self._shut or not text or not _is_qt_valid(self) or not _is_qt_valid(anchor_widget):
            return
        self._persistent = duration_ms <= 0
        self.setText(str(text))
        self.reposition(anchor_widget)
        if self._use_tool_window:
            win = anchor_widget.window()
            if win is not None and _is_qt_valid(win) and not win.isActiveWindow():
                if _is_qt_valid(self._hide_timer):
                    self._hide_timer.stop()
                return
        self.show()
        self.raise_()
        if _is_qt_valid(self._hide_timer):
            if duration_ms <= 0:
                self._hide_timer.stop()
            else:
                self._hide_timer.start(int(duration_ms))

    def _on_timeout(self) -> None:
        self._persistent = False
        if _is_qt_valid(self):
            self.hide()

    def dismiss(self) -> None:
        self._persistent = False
        if _is_qt_valid(self._hide_timer):
            try:
                self._hide_timer.stop()
            except RuntimeError as exc:
                _LOG.debug("Lightbox OSD timer stop skipped: %s", exc)
        if _is_qt_valid(self):
            try:
                self.hide()
            except RuntimeError as exc:
                _LOG.debug("Lightbox OSD hide skipped: %s", exc)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._persistent = False
        if _is_qt_valid(self._hide_timer):
            try:
                self._hide_timer.stop()
            except RuntimeError as exc:
                _LOG.debug("Lightbox OSD hideEvent timer stop skipped: %s", exc)
        super().hideEvent(event)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self.dismiss()


class _LightboxHudBar(QFrame):
    """4-theme adaptive HUD bar for Lightbox media transport and image inspection tools."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("lightboxHudBar")
        self.setFrameShape(QFrame.NoFrame)

    def hud_fill_color(self) -> QColor:
        base = QColor(studio_theme.token("menu" if studio_theme.is_dark else "card2"))
        base.setAlpha(234 if studio_theme.is_dark else 242)
        return base

    def hud_border_color(self) -> QColor:
        edge = QColor(studio_theme.token("border_strong" if studio_theme.is_dark else "border"))
        edge.setAlpha(210)
        return edge

    def apply_theme(self) -> None:
        if not _is_qt_valid(self):
            return
        card_col = QColor(studio_theme.token("card"))
        fill = self.hud_fill_color()
        a = fill.alphaF()
        eff_bg = QColor(
            int(round(fill.red() * a + card_col.red() * (1.0 - a))),
            int(round(fill.green() * a + card_col.green() * (1.0 - a))),
            int(round(fill.blue() * a + card_col.blue() * (1.0 - a))),
        ).name()
        txt = ensure_wcag_contrast(studio_theme.token("text"), eff_bg, min_ratio=4.5)
        muted = ensure_wcag_contrast(studio_theme.token("muted"), eff_bg, min_ratio=4.5)
        hover = studio_theme.token("hover")
        pressed = studio_theme.token("pressed")
        accent = studio_theme.token("accent")
        track = studio_theme.token("track")
        self.setStyleSheet(
            f"#lightboxHudBar QLabel {{ color: {muted}; background: transparent; }}"
            f"#lightboxHudBar QPushButton[tier='ghost'] {{ color: {txt}; background: transparent; border-radius: 6px; padding: 2px 8px; }}"
            f"#lightboxHudBar QPushButton[tier='ghost']:hover {{ background: {hover}; }}"
            f"#lightboxHudBar QPushButton[tier='ghost']:pressed, #lightboxHudBar QPushButton[tier='ghost']:checked {{ background: {pressed}; }}"
            f"#lightboxHudBar QSlider::groove:horizontal {{ background: {track}; height: 4px; border-radius: 2px; }}"
            f"#lightboxHudBar QSlider::sub-page:horizontal {{ background: {accent}; height: 4px; border-radius: 2px; }}"
            f"#lightboxHudBar QSlider::handle:horizontal {{ background: {accent}; width: 10px; height: 10px; margin: -3px 0; border-radius: 5px; }}"
        )
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(self.hud_border_color(), 1.0))
        p.setBrush(self.hud_fill_color())
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 12.0, 12.0)
        p.end()


class LightboxOverlay(QWidget):
    """Embedded in-page Lightbox stage supporting image preview, multi-file strip, tags, favorite & navigation."""

    closed = Signal()
    prev_requested = Signal()
    next_requested = Signal()
    favorite_toggled = Signal(object)
    tag_added = Signal(object, str)
    tag_removed = Signal(object, str)
    reveal_requested = Signal(object, str)
    trash_requested = Signal(object)
    popout_viewer_requested = Signal(object)
    frame_captured = Signal(str)
    about_to_change_file = Signal(str)
    file_changed = Signal(str)
    open_in_cinema_requested = Signal(str)
    enqueue_in_music_requested = Signal(object)
    media_backend_created = Signal(object)
    volume_changed = Signal(float)
    fullscreen_toggled = Signal(bool)
    aspect_mode_changed = Signal(str)
    _image_decoded = Signal(int, str, object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self._shut: bool = False
        self._row: dict | None = None
        self._files: list[dict] = []
        self._file_idx = 0
        self._decode_gen: int = 0
        self._decode_lock = threading.Lock()
        self._decode_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._decode_futures: set[concurrent.futures.Future] = set()
        self._active_cancel_events: set[threading.Event] = set()
        self._decode_image_fn = self._default_decode_image
        self._decode_grace_sec: float = 0.03
        self._filmstrip_active_btn_ref: weakref.ReferenceType[QPushButton] | None = None
        self._filmstrip_scroll_timer = QTimer(self)
        self._filmstrip_scroll_timer.setSingleShot(True)
        self._filmstrip_scroll_timer.timeout.connect(self._center_active_filmstrip_btn)
        self._image_decoded.connect(self._on_image_decoded, Qt.QueuedConnection)

        # Pro video interaction & playback state
        self._is_fullscreen: bool = False
        self._active_media_is_video: bool = False
        self._out_dir_override: str = ""
        self._connected_mp_id: int | None = None
        self._filtered_vw_id: int | None = None
        self._media_status_loaded: bool = False
        self._pending_resume_ms: int = 0
        self._pending_resume_path: str = ""
        self._pending_autoplay: bool = False
        self._default_video_autoplay: bool = True
        self._right_key_down: bool = False
        self._right_key_down_ts: float = 0.0
        self._temp_boost_active: bool = False
        self._pre_boost_rate: float = 1.0
        self._boost_hold_timer = QTimer(self)
        self._boost_hold_timer.setSingleShot(True)
        self._boost_hold_timer.setInterval(_TEMP_BOOST_HOLD_MS)
        self._boost_hold_timer.timeout.connect(self._begin_temp_boost)
        self._click_debounce_timer = QTimer(self)
        self._click_debounce_timer.setSingleShot(True)
        self._click_debounce_timer.setInterval(_STAGE_CLICK_DEBOUNCE_MS)
        self._click_debounce_timer.timeout.connect(self._on_stage_single_click_commit)
        self._ignore_next_left_release: bool = False
        self._dblclick_ts: float = 0.0
        self._aspect_modes = _ASPECT_MODES
        self._aspect_idx: int = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)
        self._root_layout = root

        # Top toolbar
        self._top_bar_widget = QWidget(self)
        top = QHBoxLayout(self._top_bar_widget)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)
        self.back_btn = QPushButton("返回作品库", self._top_bar_widget)
        self.back_btn.setProperty("tier", "ghost")
        self.back_btn.setIcon(studio_theme.icon("chevron_left", "text", 14))
        self.back_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.back_btn.setFocusPolicy(Qt.NoFocus)
        self.back_btn.setCursor(Qt.PointingHandCursor)
        self.back_btn.clicked.connect(self._handle_close_click)
        top.addWidget(self.back_btn)

        self.title_lbl = QLabel("", self._top_bar_widget)
        self.title_lbl.setProperty("role", "section")
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top.addWidget(self.title_lbl, 1)

        self.prev_btn = QPushButton("上一条", self._top_bar_widget)
        self.prev_btn.setProperty("tier", "ghost")
        self.prev_btn.setIcon(studio_theme.icon("chevron_left", "text", 14))
        self.prev_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.prev_btn.setFocusPolicy(Qt.NoFocus)
        self.prev_btn.setCursor(Qt.PointingHandCursor)
        self.prev_btn.setToolTip("上一条（Alt+←）")
        self.prev_btn.clicked.connect(self.prev_requested.emit)
        self.next_btn = QPushButton("下一条", self._top_bar_widget)
        self.next_btn.setProperty("tier", "ghost")
        self.next_btn.setIcon(studio_theme.icon("chevron_right", "text", 14))
        self.next_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.next_btn.setFocusPolicy(Qt.NoFocus)
        self.next_btn.setCursor(Qt.PointingHandCursor)
        self.next_btn.setToolTip("下一条（Alt+→）")
        self.next_btn.clicked.connect(self.next_requested.emit)
        self.popout_btn = QPushButton("独立窗口", self._top_bar_widget)
        self.popout_btn.setProperty("tier", "ghost")
        self.popout_btn.setIcon(studio_theme.icon("external", "muted", 14))
        self.popout_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.popout_btn.setFocusPolicy(Qt.NoFocus)
        self.popout_btn.setCursor(Qt.PointingHandCursor)
        self.popout_btn.clicked.connect(lambda: self.popout_viewer_requested.emit(self._row) if self._row else None)
        top.addWidget(self.prev_btn)
        top.addWidget(self.next_btn)
        top.addWidget(self.popout_btn)
        root.addWidget(self._top_bar_widget)

        # Center split: Stage + Metadata Inspector
        body = QHBoxLayout()
        body.setSpacing(16)
        self._body_layout = body

        stage_wrap = StudioCard(self, padding=(12, 12, 12, 12), spacing=8)
        self._stage_wrap = stage_wrap
        sl = stage_wrap.body_layout()
        self._stage_stack = QStackedWidget(stage_wrap)
        self._stage_stack.setObjectName("lightboxStageStack")
        self._stage_stack.setMinimumHeight(320)
        self._stage_stack.installEventFilter(self)
        self.preview_lbl = _LightboxImageStage(stage_wrap)
        self.preview_lbl.installEventFilter(self)
        self.preview_lbl.zoom_changed.connect(self._on_zoom_changed)
        self._stage_stack.addWidget(self.preview_lbl)
        self.doc_preview = QPlainTextEdit(stage_wrap)
        self.doc_preview.setReadOnly(True)
        self.doc_preview.setObjectName("lightboxDocPreview")
        self._stage_stack.addWidget(self.doc_preview)
        sl.addWidget(self._stage_stack, 1)

        self._stage_osd = _LightboxStageOsd(stage_wrap)

        self._mp = None
        self._audio_out = None
        self._video_widget = None
        self._media_backend_ready: bool = False
        self._media_volume: float = 1.0
        self._media_dur_ms: int = 0
        self._media_slider_dragging: bool = False
        self._rates: tuple[float, ...] = _PLAYBACK_RATES
        self._rate_idx: int = _DEFAULT_RATE_IDX

        self._media_bar = _LightboxHudBar(stage_wrap)
        self._media_bar.installEventFilter(self)
        mb_lay = QHBoxLayout(self._media_bar)
        mb_lay.setContentsMargins(10, 6, 10, 6)
        mb_lay.setSpacing(6)
        self._play_btn = QPushButton("", self._media_bar)
        self._play_btn.setObjectName("lightboxPlayBtn")
        self._play_btn.setProperty("tier", "primary")
        self._play_btn.setProperty("roundIcon", True)
        self._play_btn.setFixedSize(32, 26)
        self._play_btn.setFocusPolicy(Qt.NoFocus)
        self._play_btn.setIcon(studio_theme.icon("play", "accent_fg", 14))
        self._play_btn.setToolTip("播放或暂停（空格）")
        self._play_btn.setCursor(Qt.PointingHandCursor)
        self._play_btn.clicked.connect(self._toggle_media_play)
        self._seek_slider = _LightboxSeekSlider(Qt.Horizontal, self._media_bar)
        self._seek_slider.setObjectName("lightboxMediaSeek")
        self._seek_slider.setFocusPolicy(Qt.NoFocus)
        self._seek_slider.setRange(0, 0)
        self._seek_slider.setToolTip("点击或拖拽跳转进度")
        self._seek_slider.sliderPressed.connect(lambda: setattr(self, "_media_slider_dragging", True))
        self._seek_slider.jump_requested.connect(self._on_seek_jump_requested)
        self._seek_slider.sliderReleased.connect(self._commit_media_seek)
        self._seek_slider.sliderMoved.connect(self._preview_media_seek)
        self._seek_slider.hover_changed.connect(self._on_seek_hover_changed)
        self._seek_slider.hover_left.connect(self._hide_seek_hover_pill)
        self._seek_hover_pill = _SeekHoverPill(stage_wrap)
        self._media_time_lbl = QLabel("00:00 / 00:00", self._media_bar)
        self._media_time_lbl.setProperty("role", "muted")
        self._media_time_lbl.setFont(mono_font(11))
        self._rate_btn = QPushButton("1x", self._media_bar)
        self._rate_btn.setObjectName("lightboxRateBtn")
        self._rate_btn.setProperty("tier", "ghost")
        self._rate_btn.setFocusPolicy(Qt.NoFocus)
        self._rate_btn.setIcon(studio_theme.icon("gauge", "text", 13))
        self._rate_btn.setFixedHeight(26)
        self._rate_btn.setCursor(Qt.PointingHandCursor)
        self._rate_btn.setToolTip("切换倍速（Z/X/C）")
        self._rate_btn.clicked.connect(self._cycle_media_rate)
        self._aspect_btn = QPushButton("适应", self._media_bar)
        self._aspect_btn.setObjectName("lightboxAspectBtn")
        self._aspect_btn.setProperty("tier", "ghost")
        self._aspect_btn.setFocusPolicy(Qt.NoFocus)
        self._aspect_btn.setIcon(studio_theme.icon("maximize_fit", "text", 13))
        self._aspect_btn.setFixedHeight(26)
        self._aspect_btn.setCursor(Qt.PointingHandCursor)
        self._aspect_btn.setToolTip("画面比例（A）")
        self._aspect_btn.clicked.connect(self.cycle_aspect_mode)
        self._shot_btn = QPushButton("截图", self._media_bar)
        self._shot_btn.setObjectName("lightboxShotBtn")
        self._shot_btn.setProperty("tier", "ghost")
        self._shot_btn.setFocusPolicy(Qt.NoFocus)
        self._shot_btn.setIcon(studio_theme.icon("copy", "text", 13))
        self._shot_btn.setFixedHeight(26)
        self._shot_btn.setCursor(Qt.PointingHandCursor)
        self._shot_btn.setToolTip("截帧并复制（S）")
        self._shot_btn.clicked.connect(self.capture_current_frame)
        self._mute_btn = QPushButton("", self._media_bar)
        self._mute_btn.setObjectName("lightboxMuteBtn")
        self._mute_btn.setProperty("tier", "ghost")
        self._mute_btn.setProperty("roundIcon", True)
        self._mute_btn.setCheckable(True)
        self._mute_btn.setFocusPolicy(Qt.NoFocus)
        self._mute_btn.setFixedSize(28, 26)
        self._mute_btn.setIcon(studio_theme.icon("volume", "text", 14))
        self._mute_btn.setToolTip("静音切换（M）")
        self._mute_btn.setCursor(Qt.PointingHandCursor)
        self._mute_btn.toggled.connect(self._toggle_media_mute)
        self._media_vol_lbl = QLabel("100%", self._media_bar)
        self._media_vol_lbl.setObjectName("lightboxMediaVolLbl")
        self._media_vol_lbl.setProperty("role", "muted")
        self._media_vol_lbl.setFont(mono_font(11))
        self._media_vol_lbl.setToolTip("滚轮调节音量")
        self._fs_btn = QPushButton("", self._media_bar)
        self._fs_btn.setObjectName("lightboxFullscreenBtn")
        self._fs_btn.setProperty("tier", "ghost")
        self._fs_btn.setProperty("roundIcon", True)
        self._fs_btn.setFocusPolicy(Qt.NoFocus)
        self._fs_btn.setFixedSize(28, 26)
        self._fs_btn.setIcon(studio_theme.icon("maximize", "text", 14))
        self._fs_btn.setToolTip("全屏切换（F）")
        self._fs_btn.setCursor(Qt.PointingHandCursor)
        self._fs_btn.clicked.connect(self.toggle_fullscreen)
        mb_lay.addWidget(self._play_btn)
        mb_lay.addWidget(self._seek_slider, 1)
        mb_lay.addWidget(self._media_time_lbl)
        mb_lay.addWidget(self._rate_btn)
        mb_lay.addWidget(self._aspect_btn)
        mb_lay.addWidget(self._shot_btn)
        mb_lay.addWidget(self._mute_btn)
        mb_lay.addWidget(self._media_vol_lbl)
        mb_lay.addWidget(self._fs_btn)
        self._media_bar.hide()
        sl.addWidget(self._media_bar)

        self._strip_row_widget = QWidget(stage_wrap)
        strip_row = QHBoxLayout(self._strip_row_widget)
        strip_row.setContentsMargins(0, 0, 0, 0)
        strip_row.setSpacing(6)
        self.file_info_lbl = QLabel("", self._strip_row_widget)
        self.file_info_lbl.setProperty("role", "muted")

        self._img_tools_bar = _LightboxHudBar(stage_wrap)
        itb_lay = QHBoxLayout(self._img_tools_bar)
        itb_lay.setContentsMargins(10, 5, 10, 5)
        itb_lay.setSpacing(4)
        self.zoom_out_btn = QPushButton("", self._img_tools_bar)
        self.zoom_out_btn.setProperty("tier", "ghost")
        self.zoom_out_btn.setProperty("roundIcon", True)
        self.zoom_out_btn.setFixedSize(28, 26)
        self.zoom_out_btn.setIcon(studio_theme.icon("zoom_out", "text", 14))
        self.zoom_out_btn.setToolTip("缩小图片")
        self.zoom_out_btn.setCursor(Qt.PointingHandCursor)
        self.zoom_out_btn.clicked.connect(lambda: self.preview_lbl.set_zoom(self.preview_lbl.zoom_factor / 1.2))
        self.zoom_reset_btn = QPushButton("适应", self._img_tools_bar)
        self.zoom_reset_btn.setProperty("tier", "ghost")
        self.zoom_reset_btn.setFixedHeight(26)
        self.zoom_reset_btn.setToolTip("适应窗口")
        self.zoom_reset_btn.setCursor(Qt.PointingHandCursor)
        self.zoom_reset_btn.clicked.connect(lambda: self.preview_lbl.set_zoom(1.0))
        self.zoom_1to1_btn = QPushButton("1:1", self._img_tools_bar)
        self.zoom_1to1_btn.setProperty("tier", "ghost")
        self.zoom_1to1_btn.setFixedHeight(26)
        self.zoom_1to1_btn.setToolTip("原始尺寸（Z）")
        self.zoom_1to1_btn.setCursor(Qt.PointingHandCursor)
        self.zoom_1to1_btn.clicked.connect(self._toggle_1to1_zoom)
        self.zoom_in_btn = QPushButton("", self._img_tools_bar)
        self.zoom_in_btn.setProperty("tier", "ghost")
        self.zoom_in_btn.setProperty("roundIcon", True)
        self.zoom_in_btn.setFixedSize(28, 26)
        self.zoom_in_btn.setIcon(studio_theme.icon("zoom_in", "text", 14))
        self.zoom_in_btn.setToolTip("放大图片")
        self.zoom_in_btn.setCursor(Qt.PointingHandCursor)
        self.zoom_in_btn.clicked.connect(lambda: self.preview_lbl.set_zoom(self.preview_lbl.zoom_factor * 1.2))
        self.copy_img_btn = QPushButton("复制图片", self._img_tools_bar)
        self.copy_img_btn.setProperty("tier", "ghost")
        self.copy_img_btn.setIcon(studio_theme.icon("copy", "text", 13))
        self.copy_img_btn.setFixedHeight(26)
        self.copy_img_btn.setToolTip("复制原图")
        self.copy_img_btn.setCursor(Qt.PointingHandCursor)
        self.copy_img_btn.clicked.connect(self._copy_current_image)
        self.compare_btn = QPushButton("双图对比", self._img_tools_bar)
        self.compare_btn.setProperty("tier", "ghost")
        self.compare_btn.setCheckable(True)
        self.compare_btn.setFixedHeight(26)
        self.compare_btn.setToolTip("并排比较下一张")
        self.compare_btn.setCursor(Qt.PointingHandCursor)
        self.compare_btn.toggled.connect(self._toggle_compare_next)
        itb_lay.addStretch(1)
        self._img_tools = (
            self.zoom_out_btn,
            self.zoom_reset_btn,
            self.zoom_1to1_btn,
            self.zoom_in_btn,
            self.copy_img_btn,
            self.compare_btn,
        )
        for btn in self._img_tools:
            btn.setFocusPolicy(Qt.NoFocus)
            itb_lay.addWidget(btn)
        itb_lay.addStretch(1)
        sl.addWidget(self._img_tools_bar)
        self._set_image_tools_visible(False)

        self.file_info_lbl.setMinimumWidth(0)
        # A long filename must not become the stage's minimum width and push
        # fixed navigation/open actions beyond a compact Lightbox viewport.
        self.file_info_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.prev_file_btn = QPushButton("‹ 上一个", self._strip_row_widget)
        self.prev_file_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.prev_file_btn.setFocusPolicy(Qt.NoFocus)
        self.prev_file_btn.setToolTip("上一个文件")
        self.prev_file_btn.clicked.connect(self._prev_file)
        self.next_file_btn = QPushButton("下一个 ›", self._strip_row_widget)
        self.next_file_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.next_file_btn.setFocusPolicy(Qt.NoFocus)
        self.next_file_btn.setToolTip("下一个文件")
        self.next_file_btn.clicked.connect(self._next_file)
        self.open_cinema_btn = QPushButton("影院打开", self._strip_row_widget)
        self.open_cinema_btn.setObjectName("lightboxOpenCinemaBtn")
        self.open_cinema_btn.setProperty("tier", "secondary")
        self.open_cinema_btn.setIcon(studio_theme.icon("film", "text", 13))
        self.open_cinema_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.open_cinema_btn.setFocusPolicy(Qt.NoFocus)
        self.open_cinema_btn.setCursor(Qt.PointingHandCursor)
        self.open_cinema_btn.setToolTip("在影院中打开视频")
        self.open_cinema_btn.clicked.connect(self._emit_open_in_cinema)
        self.open_cinema_btn.hide()
        self.enqueue_music_btn = QPushButton("加入音乐队列", self._strip_row_widget)
        self.enqueue_music_btn.setObjectName("lightboxEnqueueMusicBtn")
        self.enqueue_music_btn.setProperty("tier", "secondary")
        self.enqueue_music_btn.setIcon(studio_theme.icon("music", "text", 13))
        self.enqueue_music_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.enqueue_music_btn.setFocusPolicy(Qt.NoFocus)
        self.enqueue_music_btn.setCursor(Qt.PointingHandCursor)
        self.enqueue_music_btn.setToolTip("将本地音频加入音乐工作区播放队列")
        self.enqueue_music_btn.clicked.connect(self._emit_enqueue_in_music)
        self.enqueue_music_btn.hide()
        self.open_sys_btn = QPushButton("外部打开 / 播放", self._strip_row_widget)
        self.open_sys_btn.setProperty("tier", "primary")
        self.open_sys_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.open_sys_btn.setFocusPolicy(Qt.NoFocus)
        self.open_sys_btn.setToolTip("用系统默认应用打开")
        self.open_sys_btn.clicked.connect(self._open_current_file)
        strip_row.addWidget(self.file_info_lbl, 1)
        strip_row.addWidget(self.prev_file_btn)
        strip_row.addWidget(self.next_file_btn)
        strip_row.addWidget(self.open_cinema_btn)
        strip_row.addWidget(self.enqueue_music_btn)
        strip_row.addWidget(self.open_sys_btn)
        sl.addWidget(self._strip_row_widget)

        # Lightbox 2.0 Scrollable Horizontal Filmstrip (shown for multi-file posts)
        self._filmstrip_scroll = QScrollArea(stage_wrap)
        self._filmstrip_scroll.setWidgetResizable(True)
        self._filmstrip_scroll.setFrameShape(QFrame.NoFrame)
        self._filmstrip_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._filmstrip_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._filmstrip_scroll.setFixedHeight(38)
        self._filmstrip_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._filmstrip_wrap = QWidget(self._filmstrip_scroll)
        self._filmstrip_lay = QHBoxLayout(self._filmstrip_wrap)
        self._filmstrip_lay.setContentsMargins(0, 2, 0, 0)
        self._filmstrip_lay.setSpacing(6)
        self._filmstrip_scroll.setWidget(self._filmstrip_wrap)
        self._filmstrip_scroll.hide()
        sl.addWidget(self._filmstrip_scroll)
        body.addWidget(stage_wrap, 2)

        # Metadata sidebar
        side = StudioCard(self, padding=(16, 16, 16, 16), spacing=10)
        side.setFixedWidth(340)
        self._side_panel = side
        ml = side.body_layout()

        self.meta_lbl = QLabel("", side)
        self.meta_lbl.setWordWrap(True)
        ml.addWidget(self.meta_lbl)

        self.caption_box = QPlainTextEdit(side)
        self.caption_box.setReadOnly(True)
        self.caption_box.setMaximumHeight(160)
        ml.addWidget(self.caption_box)

        ml.addWidget(QLabel("标签", side))
        tags_holder = QWidget(side)
        self.tags_flow = FlowLayout(tags_holder, margin=0, spacing=6)
        ml.addWidget(tags_holder)

        add_tag_row = QHBoxLayout()
        self.tag_edit = QLineEdit(side)
        self.tag_edit.setAccessibleName("标签")
        self.tag_edit.setToolTip("输入标签后按回车")
        self.tag_edit.returnPressed.connect(self._submit_tag)
        add_tag_btn = QPushButton("添加", side)
        add_tag_btn.setFocusPolicy(Qt.NoFocus)
        add_tag_btn.clicked.connect(self._submit_tag)
        add_tag_row.addWidget(self.tag_edit, 1)
        add_tag_row.addWidget(add_tag_btn)
        ml.addLayout(add_tag_row)

        ml.addStretch(1)
        act_row = QHBoxLayout()
        self.fav_btn = QPushButton("收藏", side)
        self.fav_btn.setFocusPolicy(Qt.NoFocus)
        self.fav_btn.setIcon(studio_theme.icon("star", "muted", 14))
        self.fav_btn.clicked.connect(lambda: self.favorite_toggled.emit(self._row) if self._row else None)
        self.folder_btn = QPushButton("定位文件", side)
        self.folder_btn.setFocusPolicy(Qt.NoFocus)
        self.folder_btn.clicked.connect(
            lambda: self.reveal_requested.emit(self._row, self._current_file_path()) if self._row else None
        )
        act_row.addWidget(self.fav_btn)
        act_row.addWidget(self.folder_btn)
        ml.addLayout(act_row)

        self.trash_btn = QPushButton("移入回收站…", side)
        self.trash_btn.setFocusPolicy(Qt.NoFocus)
        self.trash_btn.setProperty("tier", "danger")
        self.trash_btn.clicked.connect(lambda: self.trash_requested.emit(self._row) if self._row else None)
        ml.addWidget(self.trash_btn)

        self._kb_hint_lbl = QLabel("← → 切换 · 空格 关闭 · Esc 返回", side)
        self._kb_hint_lbl.setProperty("role", "subtle")
        self._kb_hint_lbl.setWordWrap(True)
        self._kb_hint_lbl.setAlignment(Qt.AlignCenter)
        ml.addWidget(self._kb_hint_lbl)

        body.addWidget(side, 0)
        root.addLayout(body, 1)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def show_row(
        self,
        row: dict,
        files: list[dict],
        *,
        has_prev: bool,
        has_next: bool,
        autoplay: bool = True,
        resume_ms: int | None = None,
    ) -> None:
        self._row = row
        self._files = list(files or [])
        self._file_idx = 0
        self.prev_btn.setEnabled(has_prev)
        self.next_btn.setEnabled(has_next)
        self.refresh_meta()
        self._render_current_file(autoplay=bool(autoplay), resume_ms=resume_ms)

    def refresh_meta(self) -> None:
        r = self._row
        if not r:
            return
        author = author_label(r) or r.get("work_id") or "未命名作品"
        plat = _label_platform(r.get("platform") or "")
        self.title_lbl.setText(f"{plat} · {author}")
        src = src_label(r.get("new_src") or "") if r.get("new_src") else ""
        meta_lines = [
            f"平台：{plat}",
            f"作者：{author}",
            f"发布日期：{_fmt_date(r.get('date') or '') or '未知'}",
            f"总大小：{r.get('n_files', 0)} 个文件 · {fmt_bytes(int(r.get('size') or 0))}",
        ]
        if src:
            meta_lines.append(f"来源订阅：{src}")
        self.meta_lbl.setText("\n".join(meta_lines))
        self.caption_box.setPlainText(r.get("caption") or "（无正文文案）")
        fav = bool(r.get("favorite"))
        self.fav_btn.setText("已收藏" if fav else "收藏")
        self.fav_btn.setIcon(studio_theme.icon("star", "warn" if fav else "muted", 14))

        while self.tags_flow.count():
            it = self.tags_flow.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        for t in tag_list(r):
            btn = QPushButton(f"#{t} ×", self)
            btn.setProperty("pill", True)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip("移除标签")
            btn.clicked.connect(lambda _c=False, tag=t: self.tag_removed.emit(r, tag))
            self.tags_flow.addWidget(btn)
            btn.show()

    def _current_file_path(self) -> str:
        if 0 <= self._file_idx < len(self._files):
            return str(self._files[self._file_idx].get("path") or "")
        return str((self._row or {}).get("first_file") or "")

    @staticmethod
    def _default_decode_image(path: str, cancel_evt: threading.Event) -> QImage:
        if cancel_evt.is_set():
            return QImage()
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        img = reader.read()
        if cancel_evt.is_set():
            return QImage()
        if img.isNull():
            img = QImage(path)
        return QImage() if cancel_evt.is_set() else img

    def _next_decode_generation(self) -> int:
        with self._decode_lock:
            self._decode_gen += 1
            gen = self._decode_gen
            cancels = list(self._active_cancel_events)
            self._active_cancel_events.clear()
            futures = list(self._decode_futures)
            self._decode_futures.clear()
        for evt in cancels:
            evt.set()
        for fut in futures:
            fut.cancel()
        return gen

    def cancel_pending_decode(self) -> int:
        """Invalidate in-flight image decodes by advancing the generation token and signalling cancellation."""
        return self._next_decode_generation()

    def _stop_animations(self) -> None:
        veil = getattr(self, "_preview_veil", None)
        if veil is not None and _is_qt_valid(veil):
            try:
                veil.cancel()
            except RuntimeError:
                pass
        scroll = getattr(self, "_filmstrip_scroll", None)
        if scroll is not None and _is_qt_valid(scroll):
            try:
                sb = scroll.horizontalScrollBar()
                anims = getattr(sb, "_og_prop_anims", None)
                if isinstance(anims, dict):
                    for anim in list(anims.values()):
                        if not _is_qt_valid(anim):
                            continue
                        try:
                            anim.stop()
                            anim.deleteLater()
                        except (RuntimeError, AttributeError) as exc:
                            _LOG.debug("Lightbox animation stop skipped: %s", exc)
                    anims.clear()
            except RuntimeError:
                pass

    def cancel_pending_work(self, *, stop_media: bool = False) -> None:
        """Deterministically cancel background decodes, pending timers, and transition animations."""
        self.cancel_pending_decode()
        self._hide_seek_hover_pill()
        self._end_temp_boost(announce=False)
        for timer_name in ("_filmstrip_scroll_timer", "_boost_hold_timer", "_click_debounce_timer"):
            timer = getattr(self, timer_name, None)
            if timer is not None and _is_qt_valid(timer):
                try:
                    timer.stop()
                except RuntimeError as exc:
                    _LOG.debug("Lightbox timer %s stop skipped: %s", timer_name, exc)
        self._ignore_next_left_release = False
        self._filmstrip_active_btn_ref = None
        self.hide_osd()
        self._stop_animations()
        if stop_media:
            self.stop_media()

    def shutdown(self) -> None:
        """Idempotent teardown: stop timers/animations/media, cancel decodes, shut down pool, unbind theme."""
        self._shut = True
        self.cancel_pending_work(stop_media=True)
        osd = getattr(self, "_stage_osd", None)
        if osd is not None and _is_qt_valid(osd):
            osd.shutdown()
        unbind_fn = getattr(self, "_unbind_theme", None)
        if callable(unbind_fn):
            try:
                unbind_fn()
            except (RuntimeError, TypeError, AttributeError) as exc:
                _LOG.debug("Lightbox theme unbind skipped: %s", exc)
        with self._decode_lock:
            executor = self._decode_executor
            self._decode_executor = None
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except (RuntimeError, OSError) as exc:
                _LOG.debug("Lightbox decode executor shutdown skipped: %s", exc)
        mp = getattr(self, "_mp", None)
        if mp is not None and _is_qt_valid(mp):
            for sig_name, slot in (
                ("positionChanged", self._on_media_pos),
                ("durationChanged", self._on_media_dur),
                ("playbackStateChanged", self._on_media_state),
                ("mediaStatusChanged", self._on_media_status),
                ("errorOccurred", self._on_media_error),
            ):
                sig = getattr(mp, sig_name, None)
                if sig is not None:
                    safe_disconnect(sig, slot)
        self._connected_mp_id = None

    def hideEvent(self, event) -> None:  # noqa: N802
        self.cancel_pending_work(stop_media=True)
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def _handle_close_click(self) -> None:
        self.cancel_pending_work(stop_media=True)
        self.closed.emit()

    def show_osd(self, text: str, *, duration_ms: int = 1200) -> None:
        """Display a floating stage OSD message (``duration_ms <= 0`` stays persistent until dismissed)."""
        osd = getattr(self, "_stage_osd", None)
        anchor = getattr(self, "_stage_stack", None)
        if osd is None or anchor is None or self._shut or not _is_qt_valid(osd) or not _is_qt_valid(anchor):
            return
        osd.flash(anchor, str(text), duration_ms=duration_ms)

    def hide_osd(self) -> None:
        osd = getattr(self, "_stage_osd", None)
        if osd is not None and _is_qt_valid(osd):
            osd.dismiss()

    def _update_kb_hint(self, *, media: bool) -> None:
        lbl = getattr(self, "_kb_hint_lbl", None)
        if lbl is None or not _is_qt_valid(lbl):
            return
        if media:
            lbl.setText("←/→ 快退进 · 长按→ 2.5x · F 全屏 · S 截图 · Alt+←/→ 切条")
        else:
            lbl.setText("← → 切换 · 空格 关闭 · Esc 返回")

    def stop_media(self, *, preserve_fullscreen: bool = False) -> None:
        """Stop any inline audio/video playback and release source handle cleanly."""
        self._end_temp_boost(announce=False)
        if hasattr(self, "_click_debounce_timer") and _is_qt_valid(self._click_debounce_timer):
            try:
                self._click_debounce_timer.stop()
            except RuntimeError as exc:
                _LOG.debug("Lightbox click debounce stop skipped: %s", exc)
        self._ignore_next_left_release = False
        self._media_dur_ms = 0
        self._media_status_loaded = False
        self._pending_resume_ms = 0
        self._pending_resume_path = ""
        self._pending_autoplay = False
        self._active_media_is_video = False
        self._media_slider_dragging = False
        self._hide_seek_hover_pill()
        self.hide_osd()
        if not preserve_fullscreen and self._is_fullscreen:
            self.set_fullscreen_state(False, announce=False)
        if hasattr(self, "_seek_slider") and _is_qt_valid(self._seek_slider):
            self._seek_slider.setRange(0, 0)
        if hasattr(self, "_media_time_lbl") and _is_qt_valid(self._media_time_lbl):
            self._media_time_lbl.setText("00:00 / 00:00")
        if hasattr(self, "_play_btn") and _is_qt_valid(self._play_btn):
            self._play_btn.setIcon(studio_theme.icon("play", "accent_fg", 14))
        if hasattr(self, "_stage_stack") and _is_qt_valid(self._stage_stack):
            self._stage_stack.setContentsMargins(0, 0, 0, 0)
            self._stage_stack.setCurrentWidget(self.preview_lbl)
        if hasattr(self, "_media_bar") and _is_qt_valid(self._media_bar):
            self._media_bar.hide()
        self._update_kb_hint(media=False)
        mp = getattr(self, "_mp", None)
        if mp is not None and _is_qt_valid(mp):
            try:
                mp.stop()
                mp.setSource(QUrl())
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox media stop skipped: %s", exc)

    def _connect_player_signals(self, mp: object) -> None:
        if mp is None or not _is_qt_valid(mp) or self._connected_mp_id == id(mp):
            return
        self._connected_mp_id = id(mp)
        for sig_name, slot in (
            ("positionChanged", self._on_media_pos),
            ("durationChanged", self._on_media_dur),
            ("playbackStateChanged", self._on_media_state),
            ("mediaStatusChanged", self._on_media_status),
            ("errorOccurred", self._on_media_error),
        ):
            sig = getattr(mp, sig_name, None)
            if sig is not None and hasattr(sig, "connect"):
                try:
                    sig.connect(slot)
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _LOG.debug("Lightbox signal hook %s skipped: %s", sig_name, exc)

    def _ensure_media_backend(self, *, need_video: bool = True) -> tuple[object | None, object | None, object | None]:
        """Lazily import QtMultimedia / QtMultimediaWidgets and construct QMediaPlayer, QAudioOutput & QVideoWidget.

        Only invoked when an audio or video item is opened in the lightbox (never during LibraryPage/LightboxOverlay
        construction or image/document preview).
        """
        created_mp = False
        if self._mp is None or not _is_qt_valid(self._mp):
            from ..music_player import multimedia

            mm = multimedia()
            if mm is None:
                return (None, None, None)
            QMediaPlayer, QAudioOutput = mm
            try:
                mp = QMediaPlayer(self)
                ao = QAudioOutput(self)
                mp.setAudioOutput(ao)
                self._connect_player_signals(mp)
                ao.setVolume(float(self._media_volume))
                if self._mute_btn.isChecked() or self._media_volume <= 0.001:
                    ao.setMuted(True)
                self._mp = mp
                self._audio_out = ao
                created_mp = True
                from ..audio_routing import follow_default_audio_output

                follow_default_audio_output(ao, player=mp)
            except (ImportError, RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox media backend init skipped: %s", exc)
                self._mp = None
                self._audio_out = None
                self._media_backend_ready = False
                return (None, None, None)

        if need_video and self._mp is not None and (self._video_widget is None or not _is_qt_valid(self._video_widget)):
            try:
                from PySide6.QtMultimediaWidgets import QVideoWidget

                vw = QVideoWidget(self._stage_stack)
                vw.setMinimumHeight(0)
                vw.setFocusPolicy(Qt.NoFocus)
                vw.installEventFilter(self)
                self._filtered_vw_id = id(vw)
                self._stage_stack.addWidget(vw)
                self._video_widget = vw
            except (ImportError, RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox video widget init skipped: %s", exc)
                self._video_widget = None

        self._media_backend_ready = bool(self._mp is not None)
        if created_mp and self._mp is not None:
            self.media_backend_created.emit(self._mp)
        return (self._mp, self._audio_out, self._video_widget)

    def _ensure_player(self):
        mp, _ao, _vw = self._ensure_media_backend(need_video=False)
        return mp

    def _is_media_stage_active(self) -> bool:
        if hasattr(self, "_media_bar") and _is_qt_valid(self._media_bar) and not self._media_bar.isHidden():
            return True
        vw = getattr(self, "_video_widget", None)
        return bool(vw is not None and _is_qt_valid(vw) and self._stage_stack.currentWidget() is vw)

    @property
    def is_fullscreen(self) -> bool:
        return bool(self._is_fullscreen)

    def set_fullscreen_state(self, active: bool, *, announce: bool = True) -> None:
        """Toggle zero-reparenting Lightbox stage fullscreen without touching ``QVideoWidget.parent()``."""
        want = bool(active)
        if want == self._is_fullscreen:
            return
        self._is_fullscreen = want
        if hasattr(self, "_top_bar_widget") and _is_qt_valid(self._top_bar_widget):
            self._top_bar_widget.setVisible(not want)
        if hasattr(self, "_side_panel") and _is_qt_valid(self._side_panel):
            self._side_panel.setVisible(not want)
        if hasattr(self, "_strip_row_widget") and _is_qt_valid(self._strip_row_widget):
            self._strip_row_widget.setVisible(not want)
        if hasattr(self, "_filmstrip_scroll") and _is_qt_valid(self._filmstrip_scroll):
            self._filmstrip_scroll.setVisible((not want) and len(self._files) >= 2)
        if want:
            self._set_image_tools_visible(False)
            self._root_layout.setContentsMargins(0, 0, 0, 0)
            self._root_layout.setSpacing(0)
            self._body_layout.setSpacing(0)
            self._stage_wrap.body_layout().setContentsMargins(0, 0, 0, 0)
            self._stage_wrap.body_layout().setSpacing(0)
        else:
            self._root_layout.setContentsMargins(20, 16, 20, 16)
            self._root_layout.setSpacing(12)
            self._body_layout.setSpacing(16)
            self._stage_wrap.body_layout().setContentsMargins(12, 12, 12, 12)
            self._stage_wrap.body_layout().setSpacing(8)
            if self.preview_lbl.has_image and not self._is_media_stage_active():
                self._set_image_tools_visible(True)
        if hasattr(self, "_fs_btn") and _is_qt_valid(self._fs_btn):
            self._fs_btn.setIcon(studio_theme.icon("minimize" if want else "maximize", "text", 14))
            self._fs_btn.setToolTip("退出全屏（Esc）" if want else "全屏切换（F）")
        self._apply_stage_stack_theme()
        self._root_layout.activate()
        self._apply_aspect_mode()
        self.fullscreen_toggled.emit(want)
        if announce and not self._shut:
            self.show_osd("全屏模式" if want else "退出全屏", duration_ms=1000)

    def toggle_fullscreen(self) -> None:
        self.set_fullscreen_state(not self._is_fullscreen, announce=True)

    def exit_fullscreen(self) -> None:
        if self._is_fullscreen:
            self.set_fullscreen_state(False, announce=True)

    def aspect_mode(self) -> str:
        return self._aspect_modes[self._aspect_idx][0]

    def aspect_label(self) -> str:
        return self._aspect_modes[self._aspect_idx][1]

    def set_aspect_mode(self, mode_or_idx: int | str, *, announce: bool = True) -> str:
        """Select one of the 5 aspect-ratio modes (``适应 / 铺满裁切 / 16:9 / 4:3 / 21:9``)."""
        if isinstance(mode_or_idx, int):
            self._aspect_idx = int(mode_or_idx) % len(self._aspect_modes)
        else:
            key = str(mode_or_idx or "").strip()
            for idx, (m_key, m_lbl, _ratio) in enumerate(self._aspect_modes):
                if key in (m_key, m_lbl):
                    self._aspect_idx = idx
                    break
        self._apply_aspect_mode()
        key, label, _ratio = self._aspect_modes[self._aspect_idx]
        self.aspect_mode_changed.emit(key)
        if announce and not self._shut:
            self.show_osd(f"画面：{label}", duration_ms=1200)
        return label

    def cycle_aspect_mode(self) -> str:
        return self.set_aspect_mode((self._aspect_idx + 1) % len(self._aspect_modes), announce=True)

    def _apply_aspect_mode(self) -> None:
        if self._shut or not _is_qt_valid(self) or not _is_qt_valid(self._stage_stack):
            return
        mode_key, label, target_ratio = self._aspect_modes[self._aspect_idx]
        if hasattr(self, "_aspect_btn") and _is_qt_valid(self._aspect_btn):
            self._aspect_btn.setText(label)
        vw = getattr(self, "_video_widget", None)
        if vw is None or not _is_qt_valid(vw) or self._stage_stack.currentWidget() is not vw:
            self._stage_stack.setContentsMargins(0, 0, 0, 0)
            return
        if target_ratio is None:
            self._stage_stack.setContentsMargins(0, 0, 0, 0)
            qt_mode = Qt.KeepAspectRatioByExpanding if mode_key == "fill" else Qt.KeepAspectRatio
        else:
            sw = max(1, self._stage_stack.width())
            sh = max(1, self._stage_stack.height())
            if (sw / float(sh)) > target_ratio:
                th = sh
                tw = max(1, min(sw, int(round(sh * target_ratio))))
            else:
                tw = sw
                th = max(1, min(sh, int(round(sw / target_ratio))))
            left = max(0, (sw - tw) // 2)
            top = max(0, (sh - th) // 2)
            right = max(0, sw - tw - left)
            bottom = max(0, sh - th - top)
            self._stage_stack.setContentsMargins(left, top, right, bottom)
            qt_mode = Qt.IgnoreAspectRatio
        if hasattr(vw, "setAspectRatioMode"):
            try:
                vw.setAspectRatioMode(qt_mode)
            except (RuntimeError, TypeError, AttributeError) as exc:
                _LOG.debug("Lightbox aspect ratio update skipped: %s", exc)

    def media_volume(self) -> float:
        ao = getattr(self, "_audio_out", None)
        if ao is not None and _is_qt_valid(ao) and hasattr(ao, "volume"):
            try:
                return max(0.0, min(1.0, float(ao.volume())))
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox audio volume query skipped: %s", exc)
        return float(self._media_volume)

    def _sync_volume_indicator(self) -> None:
        if hasattr(self, "_media_vol_lbl") and _is_qt_valid(self._media_vol_lbl):
            muted = bool(hasattr(self, "_mute_btn") and _is_qt_valid(self._mute_btn) and self._mute_btn.isChecked())
            pct = 0 if muted else int(round(self._media_volume * 100.0))
            self._media_vol_lbl.setText(f"{pct}%")

    def set_media_volume(self, volume: float, *, announce: bool = False) -> float:
        clamped = round(max(0.0, min(1.0, float(volume))), 2)
        self._media_volume = clamped
        ao = getattr(self, "_audio_out", None)
        if ao is not None and _is_qt_valid(ao) and hasattr(ao, "setVolume"):
            try:
                ao.setVolume(clamped)
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox volume update skipped: %s", exc)
        if hasattr(self, "_mute_btn") and _is_qt_valid(self._mute_btn):
            want_muted = clamped <= 0.001
            if self._mute_btn.isChecked() != want_muted:
                self._mute_btn.setChecked(want_muted)
        self._sync_volume_indicator()
        self.volume_changed.emit(clamped)
        if announce:
            self.show_osd("已静音" if clamped <= 0.001 else f"音量 {int(round(clamped * 100))}%", duration_ms=900)
        return clamped

    def adjust_media_volume(self, wheel_steps: float, *, announce: bool = True) -> float:
        step = float(wheel_steps) * 0.05
        return self.set_media_volume(self._media_volume + step, announce=announce)

    def _on_seek_hover_changed(self, val_ms: int, local_x: float) -> None:
        pill = getattr(self, "_seek_hover_pill", None)
        stage_wrap = getattr(self, "_stage_wrap", None)
        if pill is None or stage_wrap is None or not _is_qt_valid(pill) or not _is_qt_valid(stage_wrap):
            return
        if self._seek_slider.maximum() <= self._seek_slider.minimum():
            pill.hide()
            return
        pill.setText(_fmt_media_ms(val_ms))
        pill.adjustSize()
        slider_pt = self._seek_slider.mapTo(stage_wrap, QPoint(int(round(local_x)), 0))
        bar_top = self._media_bar.mapTo(stage_wrap, QPoint(0, 0)).y()
        px = max(8, min(max(8, stage_wrap.width() - pill.width() - 8), slider_pt.x() - pill.width() // 2))
        py = max(4, bar_top - pill.height() - 6)
        pill.move(px, py)
        pill.raise_()
        pill.show()

    def _hide_seek_hover_pill(self) -> None:
        pill = getattr(self, "_seek_hover_pill", None)
        if pill is not None and _is_qt_valid(pill):
            pill.hide()

    def _on_seek_jump_requested(self, val: int) -> None:
        self._pending_resume_ms = 0
        self._preview_media_seek(val)
        if self._mp is not None and _is_qt_valid(self._mp):
            try:
                self._mp.setPosition(int(val))
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox immediate seek jump skipped: %s", exc)

    def _is_video_click_surface(self, watched: object) -> bool:
        if not self._is_media_stage_active():
            return False
        vw = getattr(self, "_video_widget", None)
        if vw is not None and _is_qt_valid(vw) and watched is vw:
            return True
        if watched is self._stage_stack:
            return self._stage_stack.currentWidget() is not self.doc_preview
        if watched is self.preview_lbl and not self.preview_lbl.has_image:
            return True
        return False

    def _on_stage_single_click_commit(self) -> None:
        if self._shut or not _is_qt_valid(self) or not self._is_media_stage_active():
            return
        self._toggle_media_play()

    def _should_claim_shortcut_override(self, event) -> bool:
        if self.tag_edit.hasFocus():
            return False
        key = event.key()
        if key == Qt.Key_Escape:
            return True
        mods = event.modifiers()
        if mods == Qt.AltModifier and key in (Qt.Key_Left, Qt.Key_Right):
            return True
        if self._is_media_stage_active():
            if mods == Qt.ShiftModifier and key in (Qt.Key_Left, Qt.Key_Right):
                return True
            if mods == Qt.NoModifier and key in (
                Qt.Key_Left,
                Qt.Key_Right,
                Qt.Key_Up,
                Qt.Key_Down,
                Qt.Key_Space,
                Qt.Key_F,
                Qt.Key_M,
                Qt.Key_Z,
                Qt.Key_X,
                Qt.Key_C,
                Qt.Key_A,
                Qt.Key_S,
                Qt.Key_J,
                Qt.Key_K,
                Qt.Key_L,
            ):
                return True
            return False
        if mods == Qt.ShiftModifier and key in (Qt.Key_Left, Qt.Key_Right):
            return True
        return mods == Qt.NoModifier and key in (
            Qt.Key_Left,
            Qt.Key_Right,
            Qt.Key_Space,
            Qt.Key_F,
            Qt.Key_Z,
            Qt.Key_S,
            Qt.Key_Delete,
        )

    def event(self, ev) -> bool:  # noqa: N802
        if ev is not None and ev.type() == QEvent.Type.ShortcutOverride:
            if self._should_claim_shortcut_override(ev):
                ev.accept()
                return True
        return super().event(ev)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event is None:
            return super().eventFilter(watched, event)
        etype = event.type()
        if etype == QEvent.Type.Wheel and self._is_media_stage_active():
            if watched is self.preview_lbl and self.preview_lbl.has_image:
                return False
            dy = event.angleDelta().y()
            if dy == 0:
                dy = event.pixelDelta().y()
            if dy != 0:
                self.adjust_media_volume(dy / 120.0)
                event.accept()
                return True
        if self._is_video_click_surface(watched):
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.LeftButton:
                self._ignore_next_left_release = False
                if not self.tag_edit.hasFocus():
                    self.setFocus(Qt.MouseFocusReason)
                event.accept()
                return True
            if etype == QEvent.Type.MouseButtonDblClick and event.button() == Qt.LeftButton:
                self._click_debounce_timer.stop()
                self._ignore_next_left_release = True
                self._dblclick_ts = time.monotonic()
                self.toggle_fullscreen()
                event.accept()
                return True
            if etype == QEvent.Type.MouseButtonRelease and event.button() == Qt.LeftButton:
                if self._ignore_next_left_release:
                    self._ignore_next_left_release = False
                    if (time.monotonic() - self._dblclick_ts) <= 0.6:
                        event.accept()
                        return True
                self._click_debounce_timer.start(_STAGE_CLICK_DEBOUNCE_MS)
                event.accept()
                return True
        if etype == QEvent.Type.ShortcutOverride and self._should_claim_shortcut_override(event):
            event.accept()
            return True
        if etype == QEvent.Type.KeyPress:
            if self._handle_key_press(event):
                return True
        elif etype == QEvent.Type.KeyRelease:
            if self._handle_key_release(event):
                return True
        elif etype == QEvent.Type.FocusOut:
            if self._temp_boost_active or self._right_key_down:
                self._end_temp_boost(announce=False)
        return super().eventFilter(watched, event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        if self._is_media_stage_active() and not self.preview_lbl.has_image:
            dy = event.angleDelta().y()
            if dy == 0:
                dy = event.pixelDelta().y()
            if dy != 0:
                self.adjust_media_volume(dy / 120.0)
                event.accept()
                return
        super().wheelEvent(event)

    def _is_media_playing(self) -> bool:
        mp = getattr(self, "_mp", None)
        if mp is None or not _is_qt_valid(mp) or not hasattr(mp, "playbackState"):
            return False
        try:
            return _playback_state_is_playing(mp.playbackState())
        except (RuntimeError, TypeError, AttributeError) as exc:
            _LOG.debug("Lightbox playback state query skipped: %s", exc)
            return False

    def _toggle_media_play(self) -> None:
        mp = self._mp
        if mp is None or not _is_qt_valid(mp):
            return
        self._pending_autoplay = False
        try:
            if self._is_media_playing():
                if hasattr(mp, "pause"):
                    mp.pause()
                self.show_osd("已暂停", duration_ms=900)
            else:
                if hasattr(mp, "play"):
                    mp.play()
                self.show_osd("播放", duration_ms=900)
        except (RuntimeError, AttributeError) as exc:
            _LOG.debug("Lightbox play/pause toggle skipped: %s", exc)

    def toggle_media_mute(self, *, announce: bool = True) -> bool:
        if not hasattr(self, "_mute_btn") or not _is_qt_valid(self._mute_btn):
            return False
        target = not self._mute_btn.isChecked()
        self._mute_btn.setChecked(target)
        if announce:
            if target:
                self.show_osd("已静音", duration_ms=1000)
            else:
                self.show_osd(f"取消静音 · {int(round(self._media_volume * 100))}%", duration_ms=1000)
        return target

    def _toggle_media_mute(self, muted: bool) -> None:
        self._mute_btn.setIcon(studio_theme.icon("volume_mute" if muted else "volume", "text", 14))
        self._mute_btn.setProperty("bridge", "active" if muted else "")
        self._mute_btn.style().unpolish(self._mute_btn)
        self._mute_btn.style().polish(self._mute_btn)
        if self._audio_out is not None and _is_qt_valid(self._audio_out):
            try:
                self._audio_out.setMuted(bool(muted))
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox mute update skipped: %s", exc)
        self._sync_volume_indicator()

    def _preview_media_seek(self, val: int) -> None:
        self._media_time_lbl.setText(f"{_fmt_media_ms(val)} / {_fmt_media_ms(self._media_dur_ms)}")

    def _commit_media_seek(self) -> None:
        self._media_slider_dragging = False
        self._pending_resume_ms = 0
        if self._mp is not None and _is_qt_valid(self._mp):
            try:
                self._mp.setPosition(int(self._seek_slider.value()))
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox seek commit skipped: %s", exc)

    def _on_media_pos(self, pos: int) -> None:
        if not self._media_slider_dragging:
            self._seek_slider.blockSignals(True)
            self._seek_slider.setValue(int(pos))
            self._seek_slider.blockSignals(False)
            self._media_time_lbl.setText(f"{_fmt_media_ms(pos)} / {_fmt_media_ms(self._media_dur_ms)}")

    def _on_media_dur(self, dur: int) -> None:
        self._media_dur_ms = max(0, int(dur))
        self._seek_slider.setRange(0, self._media_dur_ms)
        self._media_time_lbl.setText(
            f"{_fmt_media_ms(self._seek_slider.value())} / {_fmt_media_ms(self._media_dur_ms)}"
        )
        self._try_apply_pending_resume()

    def _on_media_status(self, status) -> None:
        if self._shut or not _is_qt_valid(self):
            return
        sname = _media_status_name(status)
        if sname in ("LoadedMedia", "BufferedMedia"):
            self._media_status_loaded = True
            self._try_apply_pending_resume()
            if self._pending_autoplay and self._mp is not None and _is_qt_valid(self._mp):
                self._pending_autoplay = False
                if not self._is_media_playing() and hasattr(self._mp, "play"):
                    try:
                        self._mp.play()
                    except (RuntimeError, AttributeError) as exc:
                        _LOG.debug("Lightbox deferred autoplay start skipped: %s", exc)
        elif sname in ("NoMedia", "LoadingMedia", "InvalidMedia"):
            self._media_status_loaded = False

    def set_pending_resume_ms(self, resume_ms: int) -> None:
        """Schedule a deferred resume seek applied once LoadedMedia/BufferedMedia & duration > resume_ms + 1000."""
        self._pending_resume_ms = max(0, int(resume_ms or 0))
        self._pending_resume_path = self._current_file_path() if self._pending_resume_ms > 0 else ""
        self._try_apply_pending_resume()

    def _lookup_saved_resume_ms(self, path: str) -> int:
        node = self.parentWidget()
        visited: set[int] = set()
        while node is not None and _is_qt_valid(node) and id(node) not in visited:
            visited.add(id(node))
            store = getattr(node, "_playback_store", None)
            if store is not None and hasattr(store, "get_resume_ms"):
                try:
                    return max(0, int(store.get_resume_ms(path) or 0))
                except (RuntimeError, TypeError, ValueError, OSError) as exc:
                    _LOG.debug("Lightbox saved resume lookup skipped: %s", exc)
                    return 0
            node = node.parentWidget()
        return 0

    def _try_apply_pending_resume(self) -> bool:
        if self._shut or not _is_qt_valid(self):
            return False
        target_ms = int(self._pending_resume_ms or 0)
        if target_ms <= 0 or not self._media_status_loaded:
            return False
        mp = getattr(self, "_mp", None)
        if mp is None or not _is_qt_valid(mp):
            return False
        dur_ms = int(self._media_dur_ms or 0)
        if dur_ms <= 0 and hasattr(mp, "duration") and callable(mp.duration):
            try:
                dur_ms = max(0, int(mp.duration() or 0))
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox resume duration read skipped: %s", exc)
                dur_ms = 0
        if dur_ms <= 0:
            return False
        if dur_ms <= target_ms + 1000:
            self._pending_resume_ms = 0
            self._pending_resume_path = ""
            return False
        self._pending_resume_ms = 0
        self._pending_resume_path = ""
        try:
            mp.setPosition(target_ms)
            self._on_media_pos(target_ms)
            self.show_osd(f"已从 {_fmt_media_ms(target_ms)} 续播", duration_ms=1600)
            return True
        except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
            _LOG.debug("Lightbox deferred resume seek skipped: %s", exc)
            return False

    def _on_media_state(self, state) -> None:
        playing = _playback_state_is_playing(state)
        self._play_btn.setIcon(studio_theme.icon("pause" if playing else "play", "accent_fg", 14))

    def _on_media_error(self, *_args) -> None:
        p = self._current_file_path()
        fname = os.path.basename(p) if p else "媒体文件"
        self.stop_media()
        self.preview_lbl.setPixmap(QPixmap())
        self.preview_lbl.setText(
            f"[媒体文件]\n{fname}\n\n（内嵌解码器暂不支持此编码，可点击右下角「系统程序打开 / 播放」直接观看）"
        )

    def _load_inline_media(
        self,
        path: str,
        *,
        is_video: bool,
        fname: str,
        autoplay: bool | None = None,
        resume_ms: int | None = None,
    ) -> bool:
        if "_ensure_player" in self.__dict__:
            mp = self._ensure_player()
            vw = self._video_widget
            if mp is not None and is_video and (vw is None or not _is_qt_valid(vw)):
                try:
                    from PySide6.QtMultimediaWidgets import QVideoWidget

                    vw = QVideoWidget(self._stage_stack)
                    vw.setMinimumHeight(0)
                    vw.setFocusPolicy(Qt.NoFocus)
                    vw.installEventFilter(self)
                    self._filtered_vw_id = id(vw)
                    self._stage_stack.addWidget(vw)
                    self._video_widget = vw
                except (ImportError, RuntimeError, AttributeError) as exc:
                    _LOG.debug("Lightbox monkeypatched player video widget init skipped: %s", exc)
                    vw = None
        else:
            mp, _ao, vw = self._ensure_media_backend(need_video=is_video)
        if mp is None:
            return False
        self._connect_player_signals(mp)
        self._media_dur_ms = 0
        self._media_status_loaded = False
        self._active_media_is_video = bool(is_video)
        effective_resume_ms = (
            max(0, int(resume_ms))
            if resume_ms is not None
            else (self._lookup_saved_resume_ms(path) if is_video else 0)
        )
        self._pending_resume_ms = effective_resume_ms
        self._pending_resume_path = path if effective_resume_ms > 0 else ""

        using_video = False
        if is_video and vw is not None and _is_qt_valid(vw):
            if self._filtered_vw_id != id(vw):
                vw.installEventFilter(self)
                self._filtered_vw_id = id(vw)
            try:
                mp.setVideoOutput(vw)
                self._stage_stack.setCurrentWidget(vw)
                using_video = True
            except (RuntimeError, TypeError, AttributeError) as exc:
                _LOG.debug("Lightbox video output bind skipped: %s", exc)
                using_video = False
        if not using_video and _is_qt_valid(mp):
            try:
                mp.setVideoOutput(None)
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox clear video output skipped: %s", exc)
            self._stage_stack.setContentsMargins(0, 0, 0, 0)
            self._stage_stack.setCurrentWidget(self.preview_lbl)
            self.preview_lbl.setPixmap(QPixmap())
            tag = "视频（仅音频轨预览）" if is_video else "音频试听"
            self.preview_lbl.setText(f"[{tag}]\n\n{fname}\n\n按空格播放 · 滚轮调音量")
        if hasattr(self, "_aspect_btn") and _is_qt_valid(self._aspect_btn):
            self._aspect_btn.setVisible(using_video)
        if hasattr(self, "_shot_btn") and _is_qt_valid(self._shot_btn):
            self._shot_btn.setVisible(using_video)
        if hasattr(self, "_fs_btn") and _is_qt_valid(self._fs_btn):
            self._fs_btn.setVisible(using_video)

        mp.setSource(QUrl.fromLocalFile(path))
        if hasattr(mp, "setPlaybackRate") and _is_qt_valid(mp):
            try:
                mp.setPlaybackRate(self._rates[self._rate_idx])
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox playback rate init skipped: %s", exc)
        self._sync_volume_indicator()
        self._media_bar.show()
        self._set_image_tools_visible(False)
        self._update_kb_hint(media=True)
        if using_video:
            self._apply_aspect_mode()

        want_autoplay = bool(self._default_video_autoplay if autoplay is None else autoplay) and bool(is_video)
        self._pending_autoplay = want_autoplay
        if want_autoplay and hasattr(mp, "play") and callable(mp.play):
            try:
                mp.play()
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("Lightbox video autoplay skipped: %s", exc)

        if hasattr(mp, "mediaStatus") and callable(mp.mediaStatus):
            try:
                cur_status = mp.mediaStatus()
                if _media_status_name(cur_status) in ("LoadedMedia", "BufferedMedia"):
                    self._media_status_loaded = True
                    self._try_apply_pending_resume()
            except (RuntimeError, TypeError, AttributeError) as exc:
                _LOG.debug("Lightbox initial mediaStatus check skipped: %s", exc)
        return True

    def _set_image_tools_visible(self, visible: bool) -> None:
        if hasattr(self, "_img_tools_bar"):
            self._img_tools_bar.setVisible(bool(visible))
        for btn in getattr(self, "_img_tools", ()):
            btn.setVisible(bool(visible))

    def _apply_stage_stack_theme(self) -> None:
        if self._shut or not hasattr(self, "_stage_stack") or not _is_qt_valid(self._stage_stack):
            return
        stage_bg = studio_theme.token("bg" if self._is_fullscreen else ("surface0" if studio_theme.is_dark else "card2"))
        radius = "0px" if self._is_fullscreen else "10px"
        self._stage_stack.setStyleSheet(
            f"QStackedWidget#lightboxStageStack {{ background: {stage_bg}; border-radius: {radius}; }}"
        )

    def apply_theme(self) -> None:
        """Apply 4-theme HUD, stage, document preview, and vector icon styling."""
        if self._shut or not _is_qt_valid(self):
            return
        try:
            self._apply_stage_stack_theme()
            if hasattr(self, "preview_lbl") and _is_qt_valid(self.preview_lbl):
                self.preview_lbl.apply_theme()
            if hasattr(self, "_media_bar") and _is_qt_valid(self._media_bar):
                self._media_bar.apply_theme()
            if hasattr(self, "_seek_hover_pill") and _is_qt_valid(self._seek_hover_pill):
                self._seek_hover_pill.apply_theme()
            if hasattr(self, "_stage_osd") and _is_qt_valid(self._stage_osd):
                self._stage_osd.apply_theme()
            if hasattr(self, "_img_tools_bar") and _is_qt_valid(self._img_tools_bar):
                self._img_tools_bar.apply_theme()
            if hasattr(self, "doc_preview") and _is_qt_valid(self.doc_preview):
                self.doc_preview.setStyleSheet(
                    f"QPlainTextEdit#lightboxDocPreview {{ "
                    f"background: {studio_theme.token('input')}; "
                    f"color: {studio_theme.token('text')}; "
                    f"border: 1px solid {studio_theme.token('border')}; "
                    f"border-radius: 8px; padding: 8px; }}"
                )
            if hasattr(self, "back_btn") and _is_qt_valid(self.back_btn):
                self.back_btn.setIcon(studio_theme.icon("chevron_left", "text", 14))
                self.prev_btn.setIcon(studio_theme.icon("chevron_left", "text", 14))
                self.next_btn.setIcon(studio_theme.icon("chevron_right", "text", 14))
                self.popout_btn.setIcon(studio_theme.icon("external", "muted", 14))
            if hasattr(self, "zoom_out_btn") and _is_qt_valid(self.zoom_out_btn):
                self.zoom_out_btn.setIcon(studio_theme.icon("zoom_out", "text", 14))
                self.zoom_in_btn.setIcon(studio_theme.icon("zoom_in", "text", 14))
                self.copy_img_btn.setIcon(studio_theme.icon("copy", "text", 13))
                self._rate_btn.setIcon(studio_theme.icon("gauge", "text", 13))
                self._aspect_btn.setIcon(studio_theme.icon("maximize_fit", "text", 13))
                self._shot_btn.setIcon(studio_theme.icon("copy", "text", 13))
                self._mute_btn.setIcon(
                    studio_theme.icon("volume_mute" if self._mute_btn.isChecked() else "volume", "text", 14)
                )
                self._fs_btn.setIcon(
                    studio_theme.icon("minimize" if self._is_fullscreen else "maximize", "text", 14)
                )
            if hasattr(self, "_play_btn") and _is_qt_valid(self._play_btn):
                self._play_btn.setIcon(
                    studio_theme.icon("pause" if self._is_media_playing() else "play", "accent_fg", 14)
                )
            if hasattr(self, "fav_btn") and _is_qt_valid(self.fav_btn):
                fav = bool((self._row or {}).get("favorite"))
                self.fav_btn.setIcon(studio_theme.icon("star", "warn" if fav else "muted", 14))
            if hasattr(self, "open_cinema_btn") and _is_qt_valid(self.open_cinema_btn):
                self.open_cinema_btn.setIcon(studio_theme.icon("film", "text", 13))
            if hasattr(self, "enqueue_music_btn") and _is_qt_valid(self.enqueue_music_btn):
                self.enqueue_music_btn.setIcon(studio_theme.icon("music", "text", 13))
        except RuntimeError:
            return

    def _refresh_stage_icons(self) -> None:
        self.apply_theme()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.StyleChange):
            self.apply_theme()
        elif event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            if self._temp_boost_active or self._right_key_down:
                self._end_temp_boost(announce=False)

    def _on_zoom_changed(self, z: float) -> None:
        if hasattr(self, "zoom_reset_btn"):
            self.zoom_reset_btn.setText("适应" if abs(z - 1.0) <= 0.02 else f"{int(round(z * 100))}%")

    def _toggle_1to1_zoom(self) -> None:
        if not self.preview_lbl.has_image:
            return
        if abs(self.preview_lbl.zoom_factor - 1.0) <= 0.05:
            self.preview_lbl.set_zoom(self.preview_lbl.fit_1to1_factor())
        else:
            self.preview_lbl.set_zoom(1.0)

    def _copy_current_image(self) -> None:
        pix = self.preview_lbl.source_pixmap()
        if pix is not None and not pix.isNull():
            QGuiApplication.clipboard().setPixmap(pix)
            w = self.window()
            if w is not None and hasattr(w, "toast"):
                w.toast.flash("已复制高清原图到剪贴板", level="ok")

    def playback_rate(self) -> float:
        return float(_TEMP_BOOST_RATE if self._temp_boost_active else self._rates[self._rate_idx])

    def _apply_media_rate(self, rate: float) -> None:
        if hasattr(self, "_rate_btn") and _is_qt_valid(self._rate_btn):
            self._rate_btn.setText(f"{rate:g}x")
        if self._mp is not None and _is_qt_valid(self._mp) and hasattr(self._mp, "setPlaybackRate"):
            try:
                self._mp.setPlaybackRate(float(rate))
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                _LOG.debug("Lightbox playback rate update skipped: %s", exc)

    def set_media_rate(self, rate: float, *, announce: bool = True) -> float:
        if self._temp_boost_active:
            self._end_temp_boost(announce=False)
        target = float(rate)
        best_idx = min(range(len(self._rates)), key=lambda i: abs(self._rates[i] - target))
        self._rate_idx = best_idx
        chosen = float(self._rates[self._rate_idx])
        self._apply_media_rate(chosen)
        if announce:
            self.show_osd(f"倍速 {chosen:g}x", duration_ms=1000)
        return chosen

    def step_media_rate(self, delta: int) -> float:
        if self._temp_boost_active:
            self._end_temp_boost(announce=False)
        self._rate_idx = max(0, min(len(self._rates) - 1, self._rate_idx + int(delta)))
        chosen = float(self._rates[self._rate_idx])
        self._apply_media_rate(chosen)
        self.show_osd(f"倍速 {chosen:g}x", duration_ms=1000)
        return chosen

    def reset_media_rate(self) -> float:
        return self.set_media_rate(1.0, announce=True)

    def _cycle_media_rate(self) -> None:
        if self._temp_boost_active:
            self._end_temp_boost(announce=False)
        self._rate_idx = (self._rate_idx + 1) % len(self._rates)
        rate = float(self._rates[self._rate_idx])
        self._apply_media_rate(rate)
        self.show_osd(f"倍速 {rate:g}x", duration_ms=1000)

    def _begin_temp_boost(self) -> None:
        if (
            self._shut
            or not _is_qt_valid(self)
            or not self._right_key_down
            or self._temp_boost_active
            or not self._is_media_stage_active()
        ):
            return
        self._pre_boost_rate = float(self._rates[self._rate_idx])
        self._temp_boost_active = True
        self._apply_media_rate(_TEMP_BOOST_RATE)
        self.show_osd(_TEMP_BOOST_OSD_TEXT, duration_ms=0)

    def _end_temp_boost(self, *, announce: bool = True) -> None:
        timer = getattr(self, "_boost_hold_timer", None)
        if timer is not None and _is_qt_valid(timer):
            try:
                timer.stop()
            except RuntimeError as exc:
                _LOG.debug("Lightbox boost hold timer stop skipped: %s", exc)
        self._right_key_down = False
        self._right_key_down_ts = 0.0
        if not self._temp_boost_active:
            return
        self._temp_boost_active = False
        prior = float(self._pre_boost_rate or self._rates[self._rate_idx])
        self._apply_media_rate(prior)
        if announce and not self._shut and self.isVisible() and self._is_media_stage_active():
            self.show_osd(f"恢复 {prior:g}x", duration_ms=900)
        else:
            self.hide_osd()

    def _reset_compare_btn(self, *, enabled: bool) -> None:
        if hasattr(self, "compare_btn") and _is_qt_valid(self.compare_btn):
            self.compare_btn.setEnabled(bool(enabled))
            self.compare_btn.blockSignals(True)
            self.compare_btn.setChecked(False)
            self.compare_btn.blockSignals(False)
            self.compare_btn.setProperty("bridge", "")
            self.compare_btn.style().unpolish(self.compare_btn)
            self.compare_btn.style().polish(self.compare_btn)

    def _show_non_image_or_fallback(
        self,
        path: str,
        *,
        fname: str,
        autoplay: bool = True,
        resume_ms: int | None = None,
    ) -> None:
        ext = os.path.splitext(path)[1].lower() if path else ""
        file_exists = bool(path and os.path.isfile(path))
        if file_exists:
            if ext in _TEXT_DOC_EXTS or ext in _BOOK_DOC_EXTS:
                self._set_image_tools_visible(False)
                self.doc_preview.setPlainText(extract_document_preview(path))
                self._stage_stack.setCurrentWidget(self.doc_preview)
                return
            if (ext in _VIDEO_EXTS or ext in _AUDIO_EXTS) and self._load_inline_media(
                path,
                is_video=(ext in _VIDEO_EXTS),
                fname=fname,
                autoplay=autoplay,
                resume_ms=resume_ms,
            ):
                return
        self._set_image_tools_visible(False)
        self._stage_stack.setCurrentWidget(self.preview_lbl)
        self.preview_lbl.setPixmap(QPixmap())
        kind_txt = type_badge(self._row or {}) or "多媒体文件"
        self.preview_lbl.setText(f"[{kind_txt}]\n{fname}\n\n可用系统应用打开")

    def _apply_decoded_image(self, gen: int, path: str, img: object) -> None:
        if self._shut or not _is_qt_valid(self) or not _is_qt_valid(self.preview_lbl):
            return
        with self._decode_lock:
            if gen != self._decode_gen:
                return
        if isinstance(img, QImage) and not img.isNull():
            pix = QPixmap.fromImage(img)
            self._stage_stack.setCurrentWidget(self.preview_lbl)
            self.preview_lbl.set_source_pixmap(pix)
            self._set_image_tools_visible(True)
            self._reset_compare_btn(enabled=len(self._files) >= 2)
            return
        fname = os.path.basename(path) if path else "未找到文件"
        self._show_non_image_or_fallback(path, fname=fname)

    def _on_image_decoded(self, gen: int, path: str, img: object) -> None:
        self._apply_decoded_image(gen, path, img)

    def _schedule_image_decode(self, path: str, gen: int) -> None:
        if self._shut:
            return
        cancel_evt = threading.Event()
        consumed_sync = [False]
        with self._decode_lock:
            if gen != self._decode_gen or self._shut:
                return
            had_in_flight = bool(self._active_cancel_events)
            self._active_cancel_events.add(cancel_evt)
            if self._decode_executor is None:
                self._decode_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=2,
                    thread_name_prefix="cozone-lightbox-decode",
                )
            executor = self._decode_executor

        def _worker() -> QImage:
            try:
                img = self._decode_image_fn(path, cancel_evt)
            except Exception:
                img = QImage()
            stale = cancel_evt.is_set() or self._shut
            with self._decode_lock:
                self._active_cancel_events.discard(cancel_evt)
                stale = stale or (gen != self._decode_gen)
            if stale:
                return QImage()
            if not consumed_sync[0] and _is_qt_valid(self):
                try:
                    self._image_decoded.emit(gen, path, img)
                except RuntimeError:
                    pass
            return img

        fut = executor.submit(_worker)
        with self._decode_lock:
            self._decode_futures.add(fut)
        fut.add_done_callback(lambda f: self._decode_futures.discard(f))

        grace = max(0.0, float(getattr(self, "_decode_grace_sec", 0.0) or 0.0))
        if grace > 0.0 and not had_in_flight:
            try:
                small_enough = os.path.getsize(path) <= _SYNC_DECODE_GRACE_BYTES
            except OSError:
                small_enough = False
            if small_enough:
                try:
                    img = fut.result(timeout=grace)
                    consumed_sync[0] = True
                    self._apply_decoded_image(gen, path, img)
                except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
                    pass

    def _render_current_file(self, *, autoplay: bool = True, resume_ms: int | None = None) -> None:
        if self._shut or not _is_qt_valid(self):
            return
        self._stop_animations()
        gen = self._next_decode_generation()
        p = self._current_file_path()
        ext_cur = os.path.splitext(p)[1].lower() if p else ""
        if ext_cur in _VIDEO_EXTS and getattr(self, "_is_fullscreen", False):
            try:
                self.stop_media(preserve_fullscreen=True)
            except TypeError:
                self.stop_media()
        else:
            self.stop_media()
        total = len(self._files)
        self.prev_file_btn.setEnabled(self._file_idx > 0)
        self.next_file_btn.setEnabled(self._file_idx + 1 < total)
        self._rebuild_filmstrip()
        fname = os.path.basename(p) if p else "未找到文件"
        self.file_info_lbl.setText(f"第 {self._file_idx + 1}/{max(1, total)} 个：{fname}")
        file_exists = bool(p and os.path.isfile(p))
        if hasattr(self, "open_cinema_btn"):
            self.open_cinema_btn.setVisible(file_exists and ext_cur in _VIDEO_EXTS)
        if hasattr(self, "enqueue_music_btn"):
            self.enqueue_music_btn.setVisible(file_exists and ext_cur in _AUDIO_EXTS)
        if file_exists:
            if ext_cur in _TEXT_DOC_EXTS or ext_cur in _BOOK_DOC_EXTS or ext_cur in _VIDEO_EXTS or ext_cur in _AUDIO_EXTS:
                self._show_non_image_or_fallback(p, fname=fname, autoplay=autoplay, resume_ms=resume_ms)
                return
            self._stage_stack.setCurrentWidget(self.preview_lbl)
            self.preview_lbl.setPixmap(QPixmap())
            self.preview_lbl.setText("加载中…")
            if ext_cur in _IMAGE_EXTS:
                self._set_image_tools_visible(True)
                self._reset_compare_btn(enabled=total >= 2)
            else:
                self._set_image_tools_visible(False)
            self._schedule_image_decode(p, gen)
            return
        self._show_non_image_or_fallback(p, fname=fname, autoplay=autoplay, resume_ms=resume_ms)

    def _toggle_compare_next(self, on: bool) -> None:
        self.compare_btn.setProperty("bridge", "active" if on else "")
        self.compare_btn.style().unpolish(self.compare_btn)
        self.compare_btn.style().polish(self.compare_btn)
        if not on or len(self._files) < 2:
            self._render_current_file()
            return
        self._next_decode_generation()
        cur_p = self._current_file_path()
        nxt_idx = (self._file_idx + 1) % len(self._files)
        nxt_p = str((self._files[nxt_idx] or {}).get("path") or "")
        if not cur_p or not nxt_p:
            return
        img1, img2 = QImage(cur_p), QImage(nxt_p)
        if img1.isNull() or img2.isNull():
            return
        h = max(320, min(900, max(img1.height(), img2.height())))
        s1 = QPixmap.fromImage(img1).scaledToHeight(h, Qt.SmoothTransformation)
        s2 = QPixmap.fromImage(img2).scaledToHeight(h, Qt.SmoothTransformation)
        canvas = QPixmap(s1.width() + 6 + s2.width(), h)
        canvas.fill(Qt.transparent)
        p = QPainter(canvas)
        p.drawPixmap(0, 0, s1)
        p.drawPixmap(s1.width() + 6, 0, s2)
        p.end()
        self.preview_lbl.set_source_pixmap(canvas)

    def _shuttle_media(self, delta_ms: int) -> None:
        mp = getattr(self, "_mp", None)
        if mp is None or not _is_qt_valid(mp) or not self._is_media_stage_active():
            return
        try:
            cur = int(mp.position() or 0)
            dur = int(self._media_dur_ms or (mp.duration() if hasattr(mp, "duration") else 0) or 0)
            upper = dur if dur > 0 else max(0, cur + max(0, int(delta_ms)))
            nxt = max(0, min(upper, cur + int(delta_ms)))
            self._pending_resume_ms = 0
            mp.setPosition(nxt)
            self._on_media_pos(nxt)
            sec = max(1, abs(int(delta_ms)) // 1000)
            arrow = "快进" if delta_ms >= 0 else "快退"
            self.show_osd(f"{arrow} {sec}s · {_fmt_media_ms(nxt)}", duration_ms=1000)
        except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
            _LOG.debug("Lightbox media shuttle skipped: %s", exc)

    def set_out_dir(self, out_dir: str | os.PathLike | None) -> None:
        """Configure the output root whose ``Screenshots/`` subfolder stores captured frames."""
        self._out_dir_override = str(out_dir).strip() if out_dir else ""

    def _resolve_screenshots_dir(self) -> Path:
        """Resolve ``<out_dir>/Screenshots`` so captures never pollute the video source directory."""
        out_dir = str(getattr(self, "_out_dir_override", "") or "").strip()
        if not out_dir:
            node = self.parentWidget()
            visited: set[int] = set()
            while node is not None and _is_qt_valid(node) and id(node) not in visited:
                visited.add(id(node))
                s_obj = getattr(node, "s", None)
                cand = str(getattr(s_obj, "out_dir", "") or "").strip() if s_obj is not None else ""
                if not cand:
                    host = getattr(node, "_host", None)
                    hs = getattr(host, "s", None) if host is not None else None
                    cand = str(getattr(hs, "out_dir", "") or "").strip() if hs is not None else ""
                if cand:
                    out_dir = cand
                    break
                node = node.parentWidget()
        if not out_dir:
            try:
                from ...core.settings import Settings, app_dir

                loaded = Settings.load()
                cand = str(getattr(loaded, "out_dir", "") or "").strip()
                out_dir = cand or str(app_dir())
            except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
                _LOG.debug("Lightbox out_dir lookup skipped: %s", exc)
                out_dir = str(Path.home() / "Pictures")
        return Path(out_dir) / "Screenshots"

    def _grab_current_frame_image(self) -> QImage | None:
        """Grab clean native-resolution QImage via ``videoSink().videoFrame().toImage()`` with stage fallback."""
        is_video_stage = bool(
            self._active_media_is_video
            or (
                self._video_widget is not None
                and _is_qt_valid(self._video_widget)
                and self._stage_stack.currentWidget() is self._video_widget
            )
        )
        if is_video_stage:
            mp = getattr(self, "_mp", None)
            if mp is not None and _is_qt_valid(mp) and hasattr(mp, "videoSink"):
                try:
                    sink = mp.videoSink()
                    if sink is not None and hasattr(sink, "videoFrame"):
                        vf = sink.videoFrame()
                        if vf is not None and (not hasattr(vf, "isValid") or vf.isValid()):
                            cand = vf.toImage()
                            if isinstance(cand, QImage) and not cand.isNull():
                                return cand
                except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                    _LOG.debug("Lightbox native videoSink frame capture skipped: %s", exc)
            vw = getattr(self, "_video_widget", None)
            if vw is not None and _is_qt_valid(vw):
                try:
                    sz = vw.size()
                    if sz.width() > 0 and sz.height() > 0:
                        cand = QImage(sz, QImage.Format_ARGB32_Premultiplied)
                        cand.fill(Qt.black)
                        vw.render(cand)
                        if not cand.isNull():
                            return cand
                except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                    _LOG.debug("Lightbox video widget render fallback skipped: %s", exc)
            return None
        if self.preview_lbl.has_image:
            pix = self.preview_lbl.source_pixmap()
            if pix is not None and not pix.isNull():
                img = pix.toImage()
                return img if not img.isNull() else None
        return None

    def capture_current_frame(self) -> str:
        """Grab a clean native frame, copy it to clipboard, and atomically save PNG to ``<out_dir>/Screenshots/``."""
        p = self._current_file_path()
        if not p and not self._is_media_stage_active() and not self.preview_lbl.has_image:
            return ""
        img = self._grab_current_frame_image()
        if img is None or img.isNull():
            self.show_osd("截图失败：画面尚未就绪", duration_ms=1200)
            return ""
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setImage(img)
        png_bytes = _encode_qimage_png(img)
        if not png_bytes:
            self.show_osd("截图编码失败", duration_ms=1200)
            return ""
        try:
            from .player_tools import atomic_write_bytes, plan_nonconflicting_path

            shots_dir = self._resolve_screenshots_dir()
            raw_stem = os.path.splitext(os.path.basename(p))[0] if p else "frame"
            safe_stem = "".join(c if (c.isalnum() or c in "-_" or "\u4e00" <= c <= "\u9fff") else "_" for c in raw_stem)
            safe_stem = safe_stem[:48].strip("_") or "frame"
            pos_ms = 0
            if self._mp is not None and _is_qt_valid(self._mp) and hasattr(self._mp, "position"):
                try:
                    pos_ms = max(0, int(self._mp.position() or 0))
                except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                    _LOG.debug("Lightbox screenshot position query skipped: %s", exc)
            planned = plan_nonconflicting_path(shots_dir / f"{safe_stem}_frame_{pos_ms}.png")
            final_fp = atomic_write_bytes(planned, png_bytes, allow_overwrite=False, min_bytes=8)
        except (OSError, RuntimeError, ValueError, ImportError) as exc:
            _LOG.warning("Lightbox frame capture save failed: %s", exc)
            self.show_osd("保存截图失败", duration_ms=1400)
            return ""
        out_p = str(final_fp)
        self.frame_captured.emit(out_p)
        self.show_osd(f"已截图并复制：{final_fp.name}", duration_ms=1800)
        w = self.window()
        if w is not None and hasattr(w, "toast"):
            w.toast.flash(f"已截取当前帧：{final_fp.name}", level="ok")
        return out_p

    def _center_active_filmstrip_btn(self) -> None:
        if self._shut or not _is_qt_valid(self):
            return
        scroll = getattr(self, "_filmstrip_scroll", None)
        ref = self._filmstrip_active_btn_ref
        btn_ref = ref() if ref is not None else None
        if scroll is None or btn_ref is None or not _is_qt_valid(scroll) or not _is_qt_valid(btn_ref):
            return
        try:
            sb = scroll.horizontalScrollBar()
            center_x = btn_ref.geometry().center().x() - scroll.viewport().width() // 2
            target_val = max(sb.minimum(), min(sb.maximum(), center_x))
            if motion_enabled(scroll):
                animate_property(sb, b"value", sb.value(), target_val, duration=150)
            else:
                sb.setValue(target_val)
        except RuntimeError:
            return

    def _rebuild_filmstrip(self) -> None:
        if not hasattr(self, "_filmstrip_lay"):
            return
        if hasattr(self, "_filmstrip_scroll_timer") and _is_qt_valid(self._filmstrip_scroll_timer):
            self._filmstrip_scroll_timer.stop()
        self._filmstrip_active_btn_ref = None
        while self._filmstrip_lay.count():
            it = self._filmstrip_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        total = len(self._files)
        if total < 2:
            if hasattr(self, "_filmstrip_scroll"):
                self._filmstrip_scroll.hide()
            else:
                self._filmstrip_wrap.hide()
            return
        active_btn: QPushButton | None = None
        for idx, fobj in enumerate(self._files[:24]):
            name = os.path.basename(str(fobj.get("path") or "")) or f"#{idx + 1}"
            short_lbl = f"{idx + 1}" if total > 6 else f"{idx + 1} · {name[:10]}"
            btn = QPushButton(short_lbl, self._filmstrip_wrap)
            btn.setProperty("pill", True)
            btn.setCheckable(True)
            btn.setChecked(idx == self._file_idx)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(name)
            btn.clicked.connect(lambda _c=False, i=idx: self._jump_file(i))
            self._filmstrip_lay.addWidget(btn)
            if idx == self._file_idx:
                active_btn = btn
        if total > 24:
            more = QLabel(f"+{total - 24}", self._filmstrip_wrap)
            more.setProperty("role", "subtle")
            self._filmstrip_lay.addWidget(more)
        self._filmstrip_lay.addStretch(1)
        if hasattr(self, "_filmstrip_scroll"):
            if not self._is_fullscreen:
                self._filmstrip_scroll.show()
            if active_btn is not None:
                self._filmstrip_active_btn_ref = weakref.ref(active_btn)
                self._filmstrip_scroll_timer.start(0)
        self._filmstrip_wrap.show()

    def _jump_file(self, idx: int) -> None:
        if 0 <= idx < len(self._files) and idx != self._file_idx:
            old_path = self._current_file_path()
            direction = 1 if idx > self._file_idx else -1
            self.about_to_change_file.emit(old_path)
            self._animate_preview_switch(direction, lambda: (setattr(self, "_file_idx", idx), self._render_current_file()))
            self.file_changed.emit(self._current_file_path())

    def _prev_file(self) -> None:
        if self._file_idx > 0:
            old_path = self._current_file_path()
            self.about_to_change_file.emit(old_path)
            self._animate_preview_switch(-1, lambda: (setattr(self, "_file_idx", self._file_idx - 1), self._render_current_file()))
            self.file_changed.emit(self._current_file_path())

    def _next_file(self) -> None:
        if self._file_idx + 1 < len(self._files):
            old_path = self._current_file_path()
            self.about_to_change_file.emit(old_path)
            self._animate_preview_switch(1, lambda: (setattr(self, "_file_idx", self._file_idx + 1), self._render_current_file()))
            self.file_changed.emit(self._current_file_path())

    def _emit_open_in_cinema(self) -> None:
        p = self._current_file_path()
        if p and os.path.isfile(p) and os.path.splitext(p)[1].lower() in _VIDEO_EXTS:
            self.open_in_cinema_requested.emit(p)

    def _emit_enqueue_in_music(self) -> None:
        cur = self._current_file_path()
        if not cur or not os.path.isfile(cur) or os.path.splitext(cur)[1].lower() not in _AUDIO_EXTS:
            return
        paths: list[str] = [cur]
        for fobj in self._files:
            fp = str((fobj or {}).get("path") or "")
            if fp and fp != cur and os.path.isfile(fp) and os.path.splitext(fp)[1].lower() in _AUDIO_EXTS:
                paths.append(fp)
        self.enqueue_in_music_requested.emit(paths)

    def _animate_preview_switch(self, direction: int, update_fn) -> None:
        can_anim = motion_enabled(self.preview_lbl) and self.preview_lbl.width() > 60 and self.preview_lbl.height() > 60
        old_pm: QPixmap | None = None
        if can_anim:
            old_pm = self.preview_lbl.source_pixmap()
            if old_pm is None or old_pm.isNull():
                cand = self.preview_lbl.pixmap()
                old_pm = cand if (cand is not None and not cand.isNull()) else None
        update_fn()
        if not can_anim or not _is_qt_valid(self.preview_lbl):
            return
        veil = getattr(self, "_preview_veil", None)
        if veil is None or not _is_qt_valid(veil):
            veil = _CrossfadeVeil(self.preview_lbl)
            self._preview_veil = veil
        if old_pm is not None and not old_pm.isNull():
            w = max(1, int(self.preview_lbl.width()))
            h = max(1, int(self.preview_lbl.height()))
            stage_pm = QPixmap(w, h)
            stage_bg = QColor(studio_theme.token("surface0" if studio_theme.is_dark else "card2"))
            stage_pm.fill(stage_bg)
            p = QPainter(stage_pm)
            p.setRenderHint(QPainter.SmoothPixmapTransform, True)
            avail_w = max(1.0, float(w) - 16.0)
            avail_h = max(1.0, float(h) - 16.0)
            pw = max(1.0, float(old_pm.width()))
            ph = max(1.0, float(old_pm.height()))
            scale = min(avail_w / pw, avail_h / ph)
            dw, dh = pw * scale, ph * scale
            dst = QRectF((w - dw) / 2.0, (h - dh) / 2.0, dw, dh)
            p.drawPixmap(dst, old_pm, QRectF(old_pm.rect()))
            p.end()
            veil.start_transition(stage_pm, None, direction=direction)
        else:
            veil.start_surface_veil(direction=direction)

    def _open_current_file(self) -> None:
        p = self._current_file_path()
        if p and os.path.exists(p):
            QDesktopServices.openUrl(QUrl.fromLocalFile(p))

    def _submit_tag(self) -> None:
        if not self._row:
            return
        text = self.tag_edit.text().strip()
        if not text:
            return
        self.tag_edit.clear()
        self.tag_added.emit(self._row, text)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "preview_lbl") and self.preview_lbl.has_image:
            self.preview_lbl.update()
        if self._active_media_is_video:
            self._apply_aspect_mode()
        osd = getattr(self, "_stage_osd", None)
        if osd is not None and _is_qt_valid(osd) and osd.isVisible():
            osd.reposition(self._stage_stack)

    def focusOutEvent(self, event) -> None:  # noqa: N802
        if self._temp_boost_active or self._right_key_down:
            self._end_temp_boost(announce=False)
        super().focusOutEvent(event)

    def _handle_key_press(self, event) -> bool:
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key_Escape:
            if self._is_fullscreen:
                self.exit_fullscreen()
            else:
                self._handle_close_click()
            event.accept()
            return True
        if self.tag_edit.hasFocus():
            return False
        if mods == Qt.AltModifier and key == Qt.Key_Left:
            if not event.isAutoRepeat():
                self.prev_requested.emit()
            event.accept()
            return True
        if mods == Qt.AltModifier and key == Qt.Key_Right:
            if not event.isAutoRepeat():
                self.next_requested.emit()
            event.accept()
            return True

        if self._is_media_stage_active():
            if key == Qt.Key_Left:
                if not event.isAutoRepeat():
                    step = -_FINE_SEEK_STEP_MS if (mods & Qt.ShiftModifier) else -_SEEK_STEP_MS
                    self._shuttle_media(step)
                event.accept()
                return True
            if key == Qt.Key_Right:
                if mods & Qt.ShiftModifier:
                    if not event.isAutoRepeat():
                        self._shuttle_media(_FINE_SEEK_STEP_MS)
                    event.accept()
                    return True
                if mods == Qt.NoModifier:
                    if event.isAutoRepeat():
                        if (
                            self._right_key_down
                            and not self._temp_boost_active
                            and self._right_key_down_ts > 0.0
                            and (time.monotonic() - self._right_key_down_ts) >= (_TEMP_BOOST_HOLD_MS / 1000.0)
                        ):
                            self._boost_hold_timer.stop()
                            self._begin_temp_boost()
                        event.accept()
                        return True
                    self._right_key_down = True
                    self._right_key_down_ts = time.monotonic()
                    self._boost_hold_timer.start(_TEMP_BOOST_HOLD_MS)
                    event.accept()
                    return True
            if key == Qt.Key_Space and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self._toggle_media_play()
                event.accept()
                return True
            if key == Qt.Key_F and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self.toggle_fullscreen()
                event.accept()
                return True
            if key == Qt.Key_M and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self.toggle_media_mute()
                event.accept()
                return True
            if key == Qt.Key_Z and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self.reset_media_rate()
                event.accept()
                return True
            if key == Qt.Key_X and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self.step_media_rate(-1)
                event.accept()
                return True
            if key == Qt.Key_C and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self.step_media_rate(1)
                event.accept()
                return True
            if key == Qt.Key_A and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self.cycle_aspect_mode()
                event.accept()
                return True
            if key == Qt.Key_S and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self.capture_current_frame()
                event.accept()
                return True
            if key == Qt.Key_K and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self._toggle_media_play()
                event.accept()
                return True
            if key == Qt.Key_J and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self._shuttle_media(-_SEEK_STEP_MS)
                event.accept()
                return True
            if key == Qt.Key_L and mods == Qt.NoModifier:
                if not event.isAutoRepeat():
                    self._shuttle_media(_SEEK_STEP_MS)
                event.accept()
                return True
            if key == Qt.Key_Up and mods == Qt.NoModifier:
                self.adjust_media_volume(1.0)
                event.accept()
                return True
            if key == Qt.Key_Down and mods == Qt.NoModifier:
                self.adjust_media_volume(-1.0)
                event.accept()
                return True
            if key == Qt.Key_Delete and self._row is not None:
                self.trash_requested.emit(self._row)
                event.accept()
                return True
            return False

        # Non-media (image / document) stage shortcuts
        if key == Qt.Key_Left:
            if mods & Qt.ShiftModifier:
                self._prev_file()
            else:
                self.prev_requested.emit()
            event.accept()
            return True
        if key == Qt.Key_Right:
            if mods & Qt.ShiftModifier:
                self._next_file()
            else:
                self.next_requested.emit()
            event.accept()
            return True
        if key == Qt.Key_Space:
            self._handle_close_click()
            event.accept()
            return True
        if key == Qt.Key_Z and self.preview_lbl.has_image:
            self._toggle_1to1_zoom()
            event.accept()
            return True
        if key == Qt.Key_S:
            if self.capture_current_frame():
                event.accept()
                return True
        if key == Qt.Key_F and self._row is not None:
            self.favorite_toggled.emit(self._row)
            event.accept()
            return True
        if key == Qt.Key_Delete and self._row is not None:
            self.trash_requested.emit(self._row)
            event.accept()
            return True
        return False

    def _handle_key_release(self, event) -> bool:
        if event.key() == Qt.Key_Right:
            if event.isAutoRepeat():
                if self._right_key_down or self._temp_boost_active:
                    event.accept()
                    return True
                return False
            if self._temp_boost_active:
                self._end_temp_boost(announce=True)
                event.accept()
                return True
            if self._right_key_down:
                self._boost_hold_timer.stop()
                self._right_key_down = False
                self._right_key_down_ts = 0.0
                if self._is_media_stage_active():
                    self._shuttle_media(_SEEK_STEP_MS)
                event.accept()
                return True
        return False

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._handle_key_press(event):
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if self._handle_key_release(event):
            return
        super().keyReleaseEvent(event)

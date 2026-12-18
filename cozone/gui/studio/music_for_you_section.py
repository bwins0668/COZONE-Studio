"""Personalized '猜你喜欢' HiFi smart shelf: Personal Radar FM, Daily 30, Hi-Res Reference Stage & 3x3 track rail."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
import hashlib
import math
from typing import Any

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QBoxLayout,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .motion import MOTION_STANDARD, attach_console_hover, motion_enabled
from .theme import (
    DARK_THEMES,
    TOKENS,
    ensure_wcag_contrast,
    resolve_studio_theme,
    resolved_tokens,
    studio_icon,
    studio_theme,
)
from .widgets import _bind_theme_changed

_DEFAULT_TASTE_SUMMARY = "基于你的听歌口味与无损偏好实时生成"
_NARROW_BREAKPOINT_W = 980
_DESKTOP_PAGE_LIMIT = 9
_NARROW_PAGE_LIMIT = 6
_PIXMAP_CACHE_LIMIT = 96

TASTE_FILTER_MODES: tuple[tuple[str, str, str], ...] = (
    ("balanced", "综合推荐", "综合口味推荐"),
    ("audiophile", "发烧试音", "发烧试音曲目"),
    ("ambient", "舒缓氛围", "舒缓氛围音乐"),
    ("nostalgia", "经典怀旧", "经典怀旧金曲"),
)

_TASTE_MODE_ALIASES: dict[str, str] = {
    "balanced": "balanced",
    "default": "balanced",
    "smart": "balanced",
    "all": "balanced",
    "audiophile": "audiophile",
    "hifi": "audiophile",
    "stage": "audiophile",
    "ambient": "ambient",
    "chill": "ambient",
    "relax": "ambient",
    "nostalgia": "nostalgia",
    "classic": "nostalgia",
    "retro": "nostalgia",
}


@dataclass
class _TrackRecord:
    """Normalized internal representation for a recommended track tile."""

    track_id: str
    title: str
    artist: str
    quality_badge: str
    reason_tag: str
    cover_url: str
    is_favorite: bool
    payload: Any


def _font_line_h(fm: QFontMetrics) -> int:
    """Return safe vertical glyph height covering ascent, descent and leading."""
    return max(fm.height(), fm.lineSpacing())


def _resolve_tokens_for(theme_key: str | None) -> tuple[str, dict[str, str], bool]:
    """Resolve theme key, semantic token dictionary, and dark-mode flag."""
    if theme_key is None or not str(theme_key).strip():
        resolved = studio_theme.name
    else:
        raw = str(theme_key).strip().lower()
        resolved = raw if raw in TOKENS else resolve_studio_theme(raw)
    accent = studio_theme.accent_key if resolved == studio_theme.name else "cobalt"
    return resolved, resolved_tokens(resolved, accent), resolved in DARK_THEMES


def _normalize_quality_badge(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return "FLAC"
    upper = text.upper()
    if any(k in upper for k in ("DSD256", "DSD128", "DSD64", "DSD", "SACD")):
        return "DSD" if "DSD" not in text else text[:10]
    if "MASTER" in upper or "母带" in text:
        return "Master"
    if any(k in upper for k in ("HI-RES", "HIRES", "24BIT", "24 BIT", "96KHZ", "192KHZ")):
        return "Hi-Res"
    if any(k in upper for k in ("FLAC", "WAV", "ALAC", "LOSSLESS", "SQ", "无损")):
        return "FLAC"
    if any(k in upper for k in ("320", "EXHIGH", "HQ")):
        return "320k"
    return text[:10]


def _quality_pill_colors(badge: str, tokens: dict[str, str]) -> tuple[str, str, str]:
    """Return (fg, bg, border) semantic colors with guaranteed WCAG >= 4.5:1 contrast."""
    upper = str(badge or "").upper()
    if any(k in upper for k in ("MASTER", "DSD", "母带")):
        bg = tokens["warn_bg"]
        fg = ensure_wcag_contrast(tokens["warn"], bg, min_ratio=4.6)
        border = tokens["border_strong"]
        return fg, bg, border
    if any(k in upper for k in ("HI-RES", "HIRES", "24BIT")):
        bg = tokens["accent_bg"]
        fg = ensure_wcag_contrast(tokens["accent"], bg, min_ratio=4.6)
        border = tokens["border_strong"]
        return fg, bg, border
    if any(k in upper for k in ("FLAC", "无损", "LOSSLESS", "SQ", "WAV")):
        bg = tokens["ok_bg"]
        fg = ensure_wcag_contrast(tokens["ok"], bg, min_ratio=4.6)
        border = tokens["border"]
        return fg, bg, border
    bg = tokens["card2"]
    fg = ensure_wcag_contrast(tokens["muted"], bg, min_ratio=4.6)
    border = tokens["border"]
    return fg, bg, border


def _normalize_track_item(item: Any, index: int) -> _TrackRecord | None:
    """Accept RecommendedTrackItem (with .candidate), dict/Mapping, or flat track objects."""
    if item is None:
        return None
    if isinstance(item, Mapping):
        track_id = str(item.get("track_id") or item.get("id") or f"rec_{index}").strip()
        title = str(item.get("title") or item.get("name") or "").strip()
        artist = str(item.get("artist") or item.get("singer") or "").strip()
        quality_raw = str(item.get("quality_badge") or item.get("quality_hint") or item.get("quality") or "FLAC")
        reason_tag = str(item.get("reason_tag") or item.get("reason") or item.get("genre_label") or "高匹配推荐").strip()
        cover_url = str(item.get("cover_url") or item.get("pic") or "").strip()
        is_fav = bool(item.get("is_favorite", False))
        payload = item.get("payload") if "payload" in item and item.get("payload") is not None else item
    else:
        cand = getattr(item, "candidate", None)
        src = cand if cand is not None else item
        track_id = str(getattr(src, "track_id", "") or getattr(item, "track_id", "") or f"rec_{index}").strip()
        title = str(getattr(src, "title", "") or getattr(item, "title", "") or "").strip()
        artist = str(getattr(src, "artist", "") or getattr(item, "artist", "") or "").strip()
        quality_raw = str(
            getattr(item, "quality_badge", "")
            or getattr(src, "quality_hint", "")
            or getattr(item, "quality_hint", "")
            or "FLAC"
        )
        reason_tag = str(
            getattr(item, "reason_tag", "")
            or getattr(item, "genre_label", "")
            or "高匹配推荐"
        ).strip()
        cover_url = str(getattr(src, "cover_url", "") or getattr(item, "cover_url", "") or "").strip()
        is_fav = bool(getattr(item, "is_favorite", False) or getattr(src, "is_favorite", False))
        raw_payload = getattr(item, "payload", None)
        payload = raw_payload if raw_payload is not None else item

    if not title:
        return None
    return _TrackRecord(
        track_id=track_id or f"rec_{index}",
        title=title,
        artist=artist or "未知歌手",
        quality_badge=_normalize_quality_badge(quality_raw),
        reason_tag=reason_tag or "口味精选",
        cover_url=cover_url,
        is_favorite=is_fav,
        payload=payload,
    )


class _ElidedTextLabel(QLabel):
    """Single-line plain-text label with dynamic QFontMetrics height and clean right elision."""

    def __init__(self, text: str = "", parent: QWidget | None = None, *, horizontal_inset: int = 4):
        super().__init__("", parent)
        self._full_text = str(text or "")
        self._horizontal_inset = max(2, int(horizontal_inset))
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumWidth(24)
        self._sync_metrics()
        self._elide_now()

    def full_text(self) -> str:
        return self._full_text

    def set_full_text(self, text: str) -> None:
        self._full_text = str(text or "")
        self._sync_metrics()
        self._elide_now()

    def _sync_metrics(self) -> None:
        fm = QFontMetrics(self.font())
        min_h = max(16, _font_line_h(fm) + 3)
        if self.minimumHeight() != min_h:
            self.setMinimumHeight(min_h)

    def _elide_now(self) -> None:
        fm = QFontMetrics(self.font())
        avail = max(24, self.contentsRect().width() - self._horizontal_inset)
        if self.width() <= 24:
            self.setText(self._full_text)
        else:
            self.setText(fm.elidedText(self._full_text, Qt.ElideRight, avail))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._elide_now()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._sync_metrics()
            self._elide_now()


class _RadarVinylEmblem(QWidget):
    """Custom painted vinyl record + HiFi acoustic radar emblem for Personal Radar FM."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(64, 64)
        self._playing: bool = False
        self._angle: float = 0.0
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark
        self._timer: QTimer | None = None

    def set_theme_tokens(self, tokens: dict[str, str], is_dark: bool) -> None:
        self._tokens = dict(tokens)
        self._is_dark = bool(is_dark)
        self.update()

    def set_playing(self, playing: bool) -> None:
        want = bool(playing)
        if self._playing == want:
            self._sync_timer()
            return
        self._playing = want
        self._sync_timer()
        self.update()

    def is_playing(self) -> bool:
        return self._playing

    def has_active_timer(self) -> bool:
        return self._timer is not None and self._timer.isActive()

    def _sync_timer(self) -> None:
        should_spin = self._playing and self.isVisible() and motion_enabled(self)
        if should_spin:
            if self._timer is None:
                self._timer = QTimer(self)
                self._timer.setInterval(40)
                self._timer.timeout.connect(self._tick)
            if not self._timer.isActive():
                self._timer.start()
        elif self._timer is not None and self._timer.isActive():
            self._timer.stop()

    def _tick(self) -> None:
        if not self._playing or not self.isVisible() or not motion_enabled(self):
            self._sync_timer()
            return
        self._angle = (self._angle + 3.2) % 360.0
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:  # noqa: N802
        if self._timer is not None and self._timer.isActive():
            self._timer.stop()
        super().hideEvent(event)

    def shutdown(self) -> None:
        self._playing = False
        if self._timer is not None:
            self._timer.stop()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        rect = QRectF(1.0, 1.0, w - 2.0, h - 2.0)

        clip = QPainterPath()
        clip.addRoundedRect(rect, 12.0, 12.0)
        p.setClipPath(clip)

        t = self._tokens
        c_top = QColor(t["card2"])
        c_bot = QColor(t["surface"])
        grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        grad.setColorAt(0.0, c_top)
        grad.setColorAt(1.0, c_bot)
        p.fillRect(rect, grad)

        cx, cy = rect.center().x(), rect.center().y()
        accent_col = QColor(t["accent"])
        text_col = QColor(t["text"])
        muted_col = QColor(t["muted"])

        # Outer subtle acoustic radar wave arcs
        for idx, rad_ratio in enumerate((0.46, 0.39)):
            arc_c = QColor(accent_col)
            arc_c.setAlpha((130 if self._playing else 65) - idx * 20)
            p.setPen(QPen(arc_c, 1.3, Qt.SolidLine, Qt.RoundCap))
            p.setBrush(Qt.NoBrush)
            r_arc = min(w, h) * rad_ratio
            arc_rect = QRectF(cx - r_arc, cy - r_arc, r_arc * 2.0, r_arc * 2.0)
            p.drawArc(arc_rect, int((25 + self._angle) * 16), 55 * 16)
            p.drawArc(arc_rect, int((205 + self._angle) * 16), 55 * 16)

        # Vinyl disc body
        disc_r = min(w, h) * 0.31
        disc_fill = QColor(t["bg"]) if self._is_dark else QColor(t["text"])
        disc_edge = QColor(text_col)
        disc_edge.setAlpha(75)
        p.setPen(QPen(disc_edge, 1.0))
        p.setBrush(disc_fill)
        p.drawEllipse(QPointF(cx, cy), disc_r, disc_r)

        # Vinyl grooves
        groove = QColor(muted_col)
        groove.setAlpha(70)
        p.setPen(QPen(groove, 0.9))
        p.setBrush(Qt.NoBrush)
        for ratio in (0.76, 0.54):
            p.drawEllipse(QPointF(cx, cy), disc_r * ratio, disc_r * ratio)

        # Specular rotating highlight dot on vinyl groove
        rad = math.radians(self._angle - 35.0)
        hl_x = cx + math.cos(rad) * (disc_r * 0.65)
        hl_y = cy + math.sin(rad) * (disc_r * 0.65)
        hl_col = QColor(accent_col)
        hl_col.setAlpha(185 if self._playing else 115)
        p.setPen(Qt.NoPen)
        p.setBrush(hl_col)
        p.drawEllipse(QPointF(hl_x, hl_y), 2.1, 2.1)

        # Center hub + spindle hole
        hub_r = max(5.5, disc_r * 0.32)
        p.setBrush(accent_col)
        p.drawEllipse(QPointF(cx, cy), hub_r, hub_r)
        p.setBrush(disc_fill)
        p.drawEllipse(QPointF(cx, cy), max(2.0, hub_r * 0.36), max(2.0, hub_r * 0.36))

        # Crisp border rim
        p.setClipping(False)
        p.setPen(QPen(QColor(t["border_strong"]), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, 12.0, 12.0)
        p.end()


class _CalendarDateBadge(QWidget):
    """Crisp custom-painted calendar icon badge showing current month and day numeral."""

    def __init__(self, day: int, month: int, parent: QWidget | None = None):
        super().__init__(parent)
        self._day = max(1, min(31, int(day)))
        self._month = max(1, min(12, int(month)))
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark
        self.setFixedSize(52, 52)

    def set_date(self, day: int, month: int) -> None:
        self._day = max(1, min(31, int(day)))
        self._month = max(1, min(12, int(month)))
        self.update()

    def set_theme_tokens(self, tokens: dict[str, str], is_dark: bool) -> None:
        self._tokens = dict(tokens)
        self._is_dark = bool(is_dark)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        t = self._tokens
        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)

        clip = QPainterPath()
        clip.addRoundedRect(rect, 10.0, 10.0)
        p.setClipPath(clip)

        # Card body
        body_bg = t["card2"]
        p.fillRect(rect, QColor(body_bg))

        # Top month strip
        top_h = rect.height() * 0.34
        top_rect = QRectF(rect.x(), rect.y(), rect.width(), top_h)
        header_bg = t["text"]
        header_fg = ensure_wcag_contrast(t["bg"], header_bg, min_ratio=4.6)
        p.fillRect(top_rect, QColor(header_bg))

        f_mon = QFont(self.font())
        f_mon.setPointSizeF(7.2)
        f_mon.setWeight(QFont.Weight.Bold)
        p.setFont(f_mon)
        p.setPen(QColor(header_fg))
        p.drawText(top_rect, Qt.AlignCenter, f"{self._month}月")

        # Day numeral
        day_rect = QRectF(rect.x(), rect.y() + top_h, rect.width(), rect.height() - top_h)
        day_fg = ensure_wcag_contrast(t["text"], body_bg, min_ratio=4.6)
        f_day = QFont(self.font())
        f_day.setPointSizeF(14.0)
        f_day.setWeight(QFont.Weight.Bold)
        p.setFont(f_day)
        p.setPen(QColor(day_fg))
        p.drawText(day_rect, Qt.AlignCenter, f"{self._day:02d}")

        # Outer border
        p.setClipping(False)
        p.setPen(QPen(QColor(t["border_strong"]), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, 10.0, 10.0)
        p.end()


class _AcousticStageEmblem(QWidget):
    """Custom painted open-back soundstage + headphone emblem for high-resolution reference bench."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark
        self.setFixedSize(52, 52)

    def set_theme_tokens(self, tokens: dict[str, str], is_dark: bool) -> None:
        self._tokens = dict(tokens)
        self._is_dark = bool(is_dark)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        t = self._tokens
        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)

        clip = QPainterPath()
        clip.addRoundedRect(rect, 10.0, 10.0)
        p.setClipPath(clip)

        bg_hex = t["warn_bg"]
        fg_hex = ensure_wcag_contrast(t["warn"], bg_hex, min_ratio=4.6)
        p.fillRect(rect, QColor(bg_hex))

        cx, cy = rect.center().x(), rect.center().y() + 1.0
        arc_col = QColor(fg_hex)
        arc_col.setAlpha(70)
        p.setPen(QPen(arc_col, 1.1))
        p.setBrush(Qt.NoBrush)
        for rad in (18.0, 13.0):
            p.drawArc(QRectF(cx - rad, cy - rad, rad * 2.0, rad * 2.0), 25 * 16, 130 * 16)

        # Open-back headphone silhouette
        p.setPen(QPen(QColor(fg_hex), 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawArc(QRectF(cx - 10.5, cy - 10.0, 21.0, 20.0), 0, 180 * 16)
        p.setBrush(QColor(fg_hex))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(QRectF(cx - 12.5, cy - 0.5, 4.6, 10.5), 2.2, 2.2)
        p.drawRoundedRect(QRectF(cx + 7.9, cy - 0.5, 4.6, 10.5), 2.2, 2.2)

        p.setClipping(False)
        p.setPen(QPen(QColor(t["border_strong"]), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, 10.0, 10.0)
        p.end()


class _TrackCoverThumb(QWidget):
    """Rounded square HD track cover with refined minimalist vinyl disc + emblem placeholder."""

    clicked = Signal()

    def __init__(self, size_px: int = 52, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(size_px, size_px)
        self.setCursor(Qt.PointingHandCursor)
        self._pixmap: QPixmap | None = None
        self._scaled_cache_key: tuple[int, int, int, float] | None = None
        self._scaled_cache_pm: QPixmap | None = None
        self._seed_key: str = ""
        self._hovered: bool = False
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark

    def set_theme_tokens(self, tokens: dict[str, str], is_dark: bool) -> None:
        self._tokens = dict(tokens)
        self._is_dark = bool(is_dark)
        self.update()

    def set_track_identity(self, track_id: str, title: str, pixmap: QPixmap | None = None) -> None:
        self._seed_key = f"{track_id}:{title}"
        new_pm = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        if new_pm is not self._pixmap:
            self._pixmap = new_pm
            self._scaled_cache_key = None
            self._scaled_cache_pm = None
        self.update()

    def set_pixmap(self, pixmap: QPixmap | None) -> None:
        new_pm = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        if new_pm is not self._pixmap:
            self._pixmap = new_pm
            self._scaled_cache_key = None
            self._scaled_cache_pm = None
        self.update()

    def has_pixmap(self) -> bool:
        return self._pixmap is not None and not self._pixmap.isNull()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        t = self._tokens

        clip = QPainterPath()
        clip.addRoundedRect(rect, 8.0, 8.0)
        p.setClipPath(clip)

        if self._pixmap is not None and not self._pixmap.isNull():
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
            tw = max(1, int(round(rect.width() * dpr)))
            th = max(1, int(round(rect.height() * dpr)))
            cache_key = (id(self._pixmap), tw, th, dpr)
            scaled = self._scaled_cache_pm if self._scaled_cache_key == cache_key else None
            if scaled is None or scaled.isNull():
                scaled = self._pixmap.scaled(tw, th, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                scaled.setDevicePixelRatio(dpr)
                self._scaled_cache_key = cache_key
                self._scaled_cache_pm = scaled
            sx = (scaled.width() / dpr - rect.width()) / 2.0
            sy = (scaled.height() / dpr - rect.height()) / 2.0
            p.drawPixmap(QPointF(rect.x() - sx, rect.y() - sy), scaled)
        else:
            digest = hashlib.sha1(self._seed_key.encode("utf-8", errors="ignore")).digest()
            slot = digest[0] % 3
            palette = (
                (t["card2"], t["accent_bg"], t["accent"]),
                (t["card2"], t["ok_bg"], t["ok"]),
                (t["card2"], t["warn_bg"], t["warn"]),
            )[slot]
            sleeve_top, sleeve_bot, hub_tok = palette

            # Soft gradient album sleeve backdrop
            grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
            grad.setColorAt(0.0, QColor(sleeve_top))
            grad.setColorAt(1.0, QColor(sleeve_bot))
            p.fillRect(rect, grad)

            # Subtle diagonal ambient highlight across sleeve corner
            sheen = QLinearGradient(rect.topLeft(), QPointF(rect.center().x(), rect.bottom()))
            sheen_c = QColor(t["text"] if self._is_dark else t["bg"])
            sheen_c.setAlpha(18 if self._is_dark else 36)
            sheen_clear = QColor(sheen_c)
            sheen_clear.setAlpha(0)
            sheen.setColorAt(0.0, sheen_c)
            sheen.setColorAt(1.0, sheen_clear)
            p.fillRect(rect, sheen)

            cx, cy = rect.center().x(), rect.center().y()
            disc_r = min(rect.width(), rect.height()) * 0.37

            # Minimalist vinyl record disc body
            disc_fill = QColor(t["bg"]) if self._is_dark else QColor(t["text"])
            disc_fill.setAlpha(232 if self._is_dark else 212)
            disc_rim = QColor(t["border_strong"])
            disc_rim.setAlpha(170)
            p.setPen(QPen(disc_rim, 1.0))
            p.setBrush(disc_fill)
            p.drawEllipse(QPointF(cx, cy), disc_r, disc_r)

            # Concentric vinyl micro-grooves
            groove = QColor(t["muted"])
            groove.setAlpha(82 if self._is_dark else 72)
            p.setPen(QPen(groove, 0.85))
            p.setBrush(Qt.NoBrush)
            for ratio in (0.79, 0.59):
                p.drawEllipse(QPointF(cx, cy), disc_r * ratio, disc_r * ratio)

            # Rotating specular sheen arcs on the vinyl surface
            angle_offset = int(digest[1] % 50)
            spec = QColor(t["text"] if self._is_dark else t["bg"])
            spec.setAlpha(74 if self._is_dark else 86)
            p.setPen(QPen(spec, 1.15, Qt.SolidLine, Qt.RoundCap))
            arc_r = disc_r * 0.69
            arc_box = QRectF(cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0)
            p.drawArc(arc_box, (28 + angle_offset) * 16, 42 * 16)
            p.drawArc(arc_box, (208 + angle_offset) * 16, 42 * 16)

            # Center label hub + subtle emblem ring + spindle hole
            hub_r = max(5.8, disc_r * 0.37)
            hub_col = QColor(ensure_wcag_contrast(hub_tok, disc_fill.name(), min_ratio=4.6))
            hub_col.setAlpha(228)
            p.setPen(Qt.NoPen)
            p.setBrush(hub_col)
            p.drawEllipse(QPointF(cx, cy), hub_r, hub_r)

            inner_ring = QColor(t["bg"] if self._is_dark else t["surface"])
            inner_ring.setAlpha(155)
            p.setPen(QPen(inner_ring, 0.85))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPointF(cx, cy), hub_r * 0.66, hub_r * 0.66)

            spindle_r = max(1.9, hub_r * 0.30)
            p.setPen(Qt.NoPen)
            p.setBrush(disc_fill)
            p.drawEllipse(QPointF(cx, cy), spindle_r, spindle_r)

            # Crisp minimalist tonearm accent in top-right sleeve corner
            pivot = QPointF(rect.right() - 7.5, rect.top() + 7.5)
            stylus = QPointF(cx + disc_r * 0.56, cy + disc_r * 0.24)
            arm_col = QColor(t["muted"])
            arm_col.setAlpha(165)
            p.setPen(QPen(arm_col, 1.25, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(pivot, stylus)
            p.setPen(Qt.NoPen)
            p.setBrush(arm_col)
            p.drawEllipse(pivot, 2.0, 2.0)

        if self._hovered:
            scrim = QColor(t["bg"])
            scrim.setAlpha(150)
            p.fillRect(rect, scrim)
            tri_fg = ensure_wcag_contrast(t["text"], t["bg"], min_ratio=4.6)
            p.setBrush(QColor(tri_fg))
            p.setPen(Qt.NoPen)
            cx, cy = rect.center().x(), rect.center().y()
            tri = QPainterPath()
            tri.moveTo(cx - 4.0, cy - 6.0)
            tri.lineTo(cx + 6.5, cy)
            tri.lineTo(cx - 4.0, cy + 6.0)
            tri.closeSubpath()
            p.drawPath(tri)

        p.setClipping(False)
        p.setPen(QPen(QColor(t["border"]), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, 8.0, 8.0)
        p.end()


class _AnchorCardFrame(QFrame):
    """Clickable anchor feature card with subtle console hover specular highlight."""

    activated = Signal()

    def __init__(self, obj_name: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName(obj_name)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._console_hover = attach_console_hover(self, radius=12.0)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            child = self.childAt(event.position().toPoint())
            if not isinstance(child, QPushButton):
                self.activated.emit()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        ch = getattr(self, "_console_hover", None)
        if ch is not None:
            ch.deactivate()
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        ch = getattr(self, "_console_hover", None)
        if ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            ch.paint(p, QRectF(self.rect()), radius=12.0)
            p.end()


class _ForYouTrackTile(QFrame):
    """Compact recommended track card with HD cover, quality/reason pills, Play, Heart & Dislike."""

    play_clicked = Signal(object)
    favorite_clicked = Signal(str, object)
    dislike_clicked = Signal(str, object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("forYouTrackTile")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._record: _TrackRecord | None = None
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark
        self._swap_flash: float = 0.0
        self._swap_anim: QVariantAnimation | None = None
        self._console_hover = attach_console_hover(self, radius=10.0)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 9, 10, 9)
        root.setSpacing(7)

        # Top row: Cover + Title/Artist + Play & Heart actions
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(9)

        self.cover = _TrackCoverThumb(52, self)
        self.cover.setToolTip("播放此曲")
        self.cover.clicked.connect(self._emit_play)
        top.addWidget(self.cover, 0, Qt.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.title_lbl = _ElidedTextLabel("", self)
        self.title_lbl.setObjectName("forYouTrackTitle")
        f_title = QFont(self.font())
        f_title.setPointSizeF(9.8)
        f_title.setWeight(QFont.Weight.DemiBold)
        self.title_lbl.setFont(f_title)
        text_col.addWidget(self.title_lbl)

        self.artist_lbl = _ElidedTextLabel("", self)
        self.artist_lbl.setObjectName("forYouTrackArtist")
        f_artist = QFont(self.font())
        f_artist.setPointSizeF(8.6)
        self.artist_lbl.setFont(f_artist)
        text_col.addWidget(self.artist_lbl)

        top.addLayout(text_col, 1)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(4)

        self.play_btn = QPushButton("", self)
        self.play_btn.setObjectName("forYouTilePlayBtn")
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setFixedSize(28, 28)
        self.play_btn.setIconSize(QSize(13, 13))
        self.play_btn.setToolTip("立即播放")
        self.play_btn.setAccessibleName("立即播放")
        self.play_btn.setAutoDefault(False)
        self.play_btn.clicked.connect(self._emit_play)
        action_row.addWidget(self.play_btn)

        self.heart_btn = QPushButton("", self)
        self.heart_btn.setObjectName("forYouTileHeartBtn")
        self.heart_btn.setCheckable(True)
        self.heart_btn.setCursor(Qt.PointingHandCursor)
        self.heart_btn.setFixedSize(26, 26)
        self.heart_btn.setIconSize(QSize(13, 13))
        self.heart_btn.setToolTip("收藏曲目")
        self.heart_btn.setAccessibleName("收藏曲目")
        self.heart_btn.setAutoDefault(False)
        self.heart_btn.clicked.connect(self._emit_favorite)
        action_row.addWidget(self.heart_btn)

        top.addLayout(action_row, 0)
        root.addLayout(top)

        # Bottom row: Quality pill + Reason tag pill + Dislike '×' button
        meta = QHBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(6)

        self.quality_pill = QLabel("FLAC", self)
        self.quality_pill.setObjectName("forYouQualityPill")
        self.quality_pill.setTextFormat(Qt.PlainText)
        self.quality_pill.setAlignment(Qt.AlignCenter)
        f_badge = QFont(self.font())
        f_badge.setPointSizeF(8.0)
        f_badge.setWeight(QFont.Weight.DemiBold)
        self.quality_pill.setFont(f_badge)
        self.quality_pill.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        meta.addWidget(self.quality_pill, 0, Qt.AlignVCenter)

        self.reason_pill = _ElidedTextLabel("", self, horizontal_inset=16)
        self.reason_pill.setObjectName("forYouReasonPill")
        f_reason = QFont(self.font())
        f_reason.setPointSizeF(8.0)
        self.reason_pill.setFont(f_reason)
        meta.addWidget(self.reason_pill, 1, Qt.AlignVCenter)

        self.dislike_btn = QPushButton("", self)
        self.dislike_btn.setObjectName("forYouTileDislikeBtn")
        self.dislike_btn.setCursor(Qt.PointingHandCursor)
        self.dislike_btn.setFixedSize(24, 24)
        self.dislike_btn.setIconSize(QSize(12, 12))
        self.dislike_btn.setToolTip("不感兴趣")
        self.dislike_btn.setAccessibleName("不感兴趣")
        self.dislike_btn.setAutoDefault(False)
        self.dislike_btn.clicked.connect(self._emit_dislike)
        meta.addWidget(self.dislike_btn, 0, Qt.AlignVCenter)

        root.addLayout(meta)
        self._sync_heights()

    def track_id(self) -> str:
        return self._record.track_id if self._record is not None else ""

    def record(self) -> _TrackRecord | None:
        return self._record

    def set_record(self, rec: _TrackRecord, pixmap: QPixmap | None = None) -> None:
        self._record = rec
        self.title_lbl.set_full_text(rec.title)
        self.artist_lbl.set_full_text(rec.artist)
        self.quality_pill.setText(rec.quality_badge)
        self.reason_pill.set_full_text(rec.reason_tag)
        self.cover.set_track_identity(rec.track_id, rec.title, pixmap)
        self.heart_btn.blockSignals(True)
        self.heart_btn.setChecked(bool(rec.is_favorite))
        self.heart_btn.blockSignals(False)
        self._apply_dynamic_pill_styles()
        self._sync_heights()

    def set_pixmap(self, pixmap: QPixmap | None) -> None:
        self.cover.set_pixmap(pixmap)

    def set_favorite(self, is_favorite: bool) -> None:
        if self._record is not None:
            self._record.is_favorite = bool(is_favorite)
        self.heart_btn.blockSignals(True)
        self.heart_btn.setChecked(bool(is_favorite))
        self.heart_btn.blockSignals(False)
        self._apply_heart_style()

    def pulse_swapped(self) -> None:
        """Brief visual rim highlight when a disliked tile swaps in a fresh recommendation."""
        if not self.isVisible() or not motion_enabled(self):
            self._swap_flash = 0.0
            self.update()
            return
        if self._swap_anim is not None:
            self._swap_anim.stop()
        anim = QVariantAnimation(self)
        anim.setStartValue(1.0)
        anim.setEndValue(0.0)
        anim.setDuration(MOTION_STANDARD)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.valueChanged.connect(self._on_swap_flash)
        anim.start()
        self._swap_anim = anim

    def _on_swap_flash(self, val: Any) -> None:
        self._swap_flash = max(0.0, min(1.0, float(val or 0.0)))
        self.update()

    def stop_animations(self) -> None:
        if self._swap_anim is not None:
            self._swap_anim.stop()
            self._swap_anim = None
        self._swap_flash = 0.0

    def _emit_play(self) -> None:
        if self._record is not None:
            self.play_clicked.emit(self._record.payload)

    def _emit_favorite(self) -> None:
        if self._record is None:
            return
        self._record.is_favorite = bool(self.heart_btn.isChecked())
        self._apply_heart_style()
        self.favorite_clicked.emit(self._record.track_id, self._record.payload)

    def _emit_dislike(self) -> None:
        if self._record is not None:
            self.dislike_clicked.emit(self._record.track_id, self._record.payload)

    def _sync_heights(self) -> None:
        raw_pt = float(self.font().pointSizeF())
        base_pt = max(8.5, raw_pt if raw_pt > 0.0 else 9.5)
        scale = base_pt / 9.5

        f_title = QFont(self.font())
        f_title.setPointSizeF(round(9.8 * scale, 1))
        f_title.setWeight(QFont.Weight.DemiBold)
        self.title_lbl.setFont(f_title)

        f_artist = QFont(self.font())
        f_artist.setPointSizeF(round(8.6 * scale, 1))
        self.artist_lbl.setFont(f_artist)

        f_badge = QFont(self.font())
        f_badge.setPointSizeF(round(8.0 * scale, 1))
        f_badge.setWeight(QFont.Weight.DemiBold)
        self.quality_pill.setFont(f_badge)

        f_reason = QFont(self.font())
        f_reason.setPointSizeF(round(8.0 * scale, 1))
        self.reason_pill.setFont(f_reason)

        fm_title = QFontMetrics(f_title)
        fm_artist = QFontMetrics(f_artist)
        fm_badge = QFontMetrics(f_badge)
        fm_reason = QFontMetrics(f_reason)

        title_h = max(18, _font_line_h(fm_title) + 3)
        artist_h = max(16, _font_line_h(fm_artist) + 2)
        pill_h = max(22, max(_font_line_h(fm_badge), _font_line_h(fm_reason)) + 7)

        self.title_lbl.setMinimumHeight(title_h)
        self.artist_lbl.setMinimumHeight(artist_h)
        self.quality_pill.setMinimumHeight(pill_h)
        self.reason_pill.setMinimumHeight(pill_h)

        top_h = max(self.cover.height(), title_h + artist_h + 2)
        bottom_h = max(self.dislike_btn.height(), pill_h)
        total_h = top_h + bottom_h + 27  # 18 margins + 2 border + 7 spacing
        lay = self.layout()
        if lay is not None:
            lay.invalidate()
            total_h = max(total_h, lay.minimumSize().height() + 2)
        target_h = max(103, total_h)
        if self.minimumHeight() != target_h:
            self.setMinimumHeight(target_h)
            self.updateGeometry()

    def _apply_heart_style(self) -> None:
        t = self._tokens
        checked = self.heart_btn.isChecked()
        if checked:
            bg = t["err_bg"]
            fg = ensure_wcag_contrast(t["err"], bg, min_ratio=4.6)
            border = fg
        else:
            bg = t["card2"]
            fg = ensure_wcag_contrast(t["muted"], bg, min_ratio=4.6)
            border = t["border"]
        hover_bg = t["hover"]
        hover_border = t["border_strong"]
        self.heart_btn.setIcon(studio_icon("heart", fg, 13))
        self.heart_btn.setStyleSheet(
            f"QPushButton#forYouTileHeartBtn {{"
            f" background: {bg}; color: {fg}; border: 1px solid {border};"
            f" border-radius: 13px; padding: 0px;"
            f"}}"
            f"QPushButton#forYouTileHeartBtn:hover {{"
            f" background: {hover_bg}; border-color: {hover_border};"
            f"}}"
        )

    def _apply_dynamic_pill_styles(self) -> None:
        t = self._tokens
        badge = self._record.quality_badge if self._record is not None else self.quality_pill.text()
        q_fg, q_bg, q_border = _quality_pill_colors(badge, t)
        self.quality_pill.setStyleSheet(
            f"QLabel#forYouQualityPill {{"
            f" background: {q_bg}; color: {q_fg};"
            f" border: 1px solid {q_border}; border-radius: 6px;"
            f" padding: 1px 6px;"
            f"}}"
        )

        r_bg = t["card2"]
        r_fg = ensure_wcag_contrast(t["muted"], r_bg, min_ratio=4.6)
        r_border = t["border"]
        self.reason_pill.setStyleSheet(
            f"QLabel#forYouReasonPill {{"
            f" background: {r_bg}; color: {r_fg};"
            f" border: 1px solid {r_border}; border-radius: 6px;"
            f" padding: 1px 6px;"
            f"}}"
        )
        self._apply_heart_style()

    def apply_theme_tokens(self, tokens: dict[str, str], is_dark: bool) -> None:
        self._tokens = dict(tokens)
        self._is_dark = bool(is_dark)
        t = self._tokens
        self.cover.set_theme_tokens(t, is_dark)

        tile_bg = t["card"]
        tile_hover = t["hover"]
        tile_border = t["border"]
        tile_border_hover = t["border_strong"]
        title_fg = ensure_wcag_contrast(t["text"], tile_bg, min_ratio=4.6)
        artist_fg = ensure_wcag_contrast(t["muted"], tile_bg, min_ratio=4.6)

        play_bg = t["text"]
        play_fg = ensure_wcag_contrast(t["bg"], play_bg, min_ratio=4.6)
        play_hover = t["accent_hover"] if is_dark else t["accent_hover"]
        play_hover_fg = ensure_wcag_contrast(t["bg"], play_hover, min_ratio=4.6)

        dis_bg = t["card2"]
        dis_fg = ensure_wcag_contrast(t["muted"], dis_bg, min_ratio=4.6)
        dis_hover_bg = t["err_bg"]
        dis_hover_fg = ensure_wcag_contrast(t["err"], dis_hover_bg, min_ratio=4.6)

        self.setStyleSheet(
            f"QFrame#forYouTrackTile {{"
            f" background: {tile_bg}; border: 1px solid {tile_border}; border-radius: 10px;"
            f"}}"
            f"QFrame#forYouTrackTile:hover {{"
            f" background: {tile_hover}; border-color: {tile_border_hover};"
            f"}}"
            f"QLabel#forYouTrackTitle {{ color: {title_fg}; background: transparent; border: none; }}"
            f"QLabel#forYouTrackArtist {{ color: {artist_fg}; background: transparent; border: none; }}"
            f"QPushButton#forYouTilePlayBtn {{"
            f" background: {play_bg}; color: {play_fg}; border: 1px solid {play_bg};"
            f" border-radius: 14px; padding: 0px;"
            f"}}"
            f"QPushButton#forYouTilePlayBtn:hover {{"
            f" background: {play_hover}; color: {play_hover_fg}; border-color: {play_hover};"
            f"}}"
            f"QPushButton#forYouTileDislikeBtn {{"
            f" background: {dis_bg}; color: {dis_fg}; border: 1px solid {tile_border};"
            f" border-radius: 12px; padding: 0px;"
            f"}}"
            f"QPushButton#forYouTileDislikeBtn:hover {{"
            f" background: {dis_hover_bg}; color: {dis_hover_fg}; border-color: {dis_hover_fg};"
            f"}}"
        )
        self.play_btn.setIcon(studio_icon("play", play_fg, 12))
        self.dislike_btn.setIcon(studio_icon("x", dis_fg, 11))
        self._apply_dynamic_pill_styles()
        self._sync_heights()

    def hideEvent(self, event) -> None:  # noqa: N802
        self.stop_animations()
        ch = getattr(self, "_console_hover", None)
        if ch is not None:
            ch.deactivate()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            self._sync_heights()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        ch = getattr(self, "_console_hover", None)
        has_hover = ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused)
        if not has_hover and self._swap_flash <= 0.01:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self._swap_flash > 0.01:
            ring = QColor(self._tokens["accent"])
            ring.setAlpha(int(round(165 * self._swap_flash)))
            p.setPen(QPen(ring, 1.8))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0), 10.0, 10.0)
        if has_hover:
            ch.paint(p, QRectF(self.rect()), radius=10.0)
        p.end()


class MusicForYouSection(QFrame):
    """Personalized '猜你喜欢' HiFi Shelf with Anchor Radio/Mix Cards + Responsive 3x3 / 2x3 Track Rail."""

    start_personal_fm_requested = Signal()
    open_daily_mix_requested = Signal()
    open_audiophile_bench_requested = Signal()
    reference_bench_requested = Signal()
    hd490_bench_requested = Signal()
    track_play_requested = Signal(object)
    track_favorite_toggled = Signal(object)
    track_disliked = Signal(object)
    refresh_recommendations_requested = Signal()
    taste_mode_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("musicForYouSection")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

        self._theme_key: str = studio_theme.name
        self._tokens: dict[str, str] = resolved_tokens(self._theme_key, studio_theme.accent_key)
        self._is_dark: bool = self._theme_key in DARK_THEMES

        self._active_taste_mode: str = TASTE_FILTER_MODES[0][0]
        self._radar_playing: bool = False
        self._grid_cols: int = 3
        self._narrow_mode: bool = False

        self._page_records: list[_TrackRecord] = []
        self._reserve_queue: list[_TrackRecord] = []
        self._dismissed_ids: set[str] = set()
        self._pixmap_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._tiles: list[_ForYouTrackTile] = []

        today = date.today()
        self._badge_day: int = today.day
        self._badge_month: int = today.month

        self.open_audiophile_bench_requested.connect(self.reference_bench_requested.emit)
        self.open_audiophile_bench_requested.connect(self.hd490_bench_requested.emit)

        self._build_ui()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)
        self._root_layout = root

        # 1. Section Header
        self._header_wrap = QWidget(self)
        self._header_box = QBoxLayout(QBoxLayout.LeftToRight, self._header_wrap)
        self._header_box.setContentsMargins(0, 0, 0, 0)
        self._header_box.setSpacing(10)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        self.title_lbl = QLabel("猜你喜欢", self._header_wrap)
        self.title_lbl.setObjectName("forYouSectionTitle")
        self.title_lbl.setTextFormat(Qt.PlainText)
        title_col.addWidget(self.title_lbl)

        self.subtitle_lbl = QLabel(_DEFAULT_TASTE_SUMMARY, self._header_wrap)
        self.subtitle_lbl.setObjectName("forYouSectionSubtitle")
        self.subtitle_lbl.setTextFormat(Qt.PlainText)
        self.subtitle_lbl.setWordWrap(True)
        title_col.addWidget(self.subtitle_lbl)
        self._header_box.addLayout(title_col, 1)

        controls_wrap = QWidget(self._header_wrap)
        controls_lay = QHBoxLayout(controls_wrap)
        controls_lay.setContentsMargins(0, 0, 0, 0)
        controls_lay.setSpacing(8)

        self._chips_host = QWidget(controls_wrap)
        self._chips_row = QHBoxLayout(self._chips_host)
        self._chips_row.setContentsMargins(0, 0, 0, 0)
        self._chips_row.setSpacing(6)
        self._taste_group = QButtonGroup(self)
        self._taste_group.setExclusive(True)
        self._taste_buttons: dict[str, QPushButton] = {}
        for idx, (mode_key, label, tip) in enumerate(TASTE_FILTER_MODES):
            btn = QPushButton(label, self._chips_host)
            btn.setObjectName(f"forYouTasteChip_{mode_key}")
            btn.setProperty("tasteChip", True)
            btn.setCheckable(True)
            btn.setAutoDefault(False)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            btn.setToolTip(tip)
            btn.setAccessibleName(label)
            if idx == 0:
                btn.setChecked(True)
            btn.clicked.connect(lambda _checked=False, k=mode_key: self._on_taste_chip_clicked(k))
            self._taste_group.addButton(btn)
            self._chips_row.addWidget(btn)
            self._taste_buttons[mode_key] = btn
        controls_lay.addWidget(self._chips_host, 0, Qt.AlignVCenter)
        controls_lay.addStretch(1)

        self.refresh_btn = QPushButton("换一批", controls_wrap)
        self.refresh_btn.setObjectName("forYouRefreshBtn")
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.setAutoDefault(False)
        self.refresh_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.refresh_btn.setIconSize(QSize(13, 13))
        self.refresh_btn.setToolTip("换一批推荐曲目")
        self.refresh_btn.setAccessibleName("换一批推荐曲目")
        self.refresh_btn.clicked.connect(self.refresh_recommendations_requested.emit)
        controls_lay.addWidget(self.refresh_btn, 0, Qt.AlignVCenter)

        self._controls_wrap = controls_wrap
        self._header_box.addWidget(controls_wrap, 0)
        root.addWidget(self._header_wrap)

        # 2. Main Responsive Body: Left Anchor Feature Cards + Right Quick-Play Track Grid
        self._body_host = QWidget(self)
        self._body_box = QBoxLayout(QBoxLayout.LeftToRight, self._body_host)
        self._body_box.setContentsMargins(0, 0, 0, 0)
        self._body_box.setSpacing(12)

        # Left Anchor Cards container (vertical on desktop, horizontal 3-card strip on narrow)
        self._anchors_host = QWidget(self._body_host)
        self._anchors_host.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self._anchors_box = QBoxLayout(QBoxLayout.TopToBottom, self._anchors_host)
        self._anchors_box.setContentsMargins(0, 0, 0, 0)
        self._anchors_box.setSpacing(10)

        self._build_radar_card()
        self._build_daily_mix_card()
        self._build_audiophile_bench_card()

        self._anchors_box.addWidget(self.radar_card, 3)
        self._anchors_box.addWidget(self.daily_mix_card, 2)
        self._anchors_box.addWidget(self.audiophile_card, 2)
        self._body_box.addWidget(self._anchors_host, 0)

        # Right Quick-Play Recommended Track Grid
        self._grid_host = QWidget(self._body_host)
        self._grid_host.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        grid_wrap = QVBoxLayout(self._grid_host)
        grid_wrap.setContentsMargins(0, 0, 0, 0)
        grid_wrap.setSpacing(0)

        self._track_grid = QGridLayout()
        self._track_grid.setContentsMargins(0, 0, 0, 0)
        self._track_grid.setHorizontalSpacing(10)
        self._track_grid.setVerticalSpacing(10)
        grid_wrap.addLayout(self._track_grid)

        self.empty_lbl = QLabel("暂无推荐曲目，点击「换一批」重新生成", self._grid_host)
        self.empty_lbl.setObjectName("forYouEmptyLabel")
        self.empty_lbl.setTextFormat(Qt.PlainText)
        self.empty_lbl.setAlignment(Qt.AlignCenter)
        self.empty_lbl.setWordWrap(True)
        self.empty_lbl.setMinimumHeight(110)
        grid_wrap.addWidget(self.empty_lbl)

        self._grid_wrap = grid_wrap
        self._body_box.addWidget(self._grid_host, 1)
        root.addWidget(self._body_host)

        # Pre-allocate 9 reusable track tile widgets
        for _ in range(_DESKTOP_PAGE_LIMIT):
            tile = _ForYouTrackTile(self._grid_host)
            tile.play_clicked.connect(self.track_play_requested.emit)
            tile.favorite_clicked.connect(self._on_tile_favorite_clicked)
            tile.dislike_clicked.connect(self._on_tile_dislike_clicked)
            tile.setVisible(False)
            self._tiles.append(tile)

        self._apply_responsive_geometry(narrow=False)
        self._refresh_grid()

    def _build_radar_card(self) -> None:
        card = _AnchorCardFrame("forYouRadarCard", self._anchors_host)
        card.setToolTip("播放私人雷达 FM")
        card.activated.connect(self.start_personal_fm_requested.emit)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(9)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(10)

        self.radar_emblem = _RadarVinylEmblem(card)
        top.addWidget(self.radar_emblem, 0, Qt.AlignVCenter)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(3)

        self.radar_status_pill = QLabel("雷达待机", card)
        self.radar_status_pill.setObjectName("forYouAnchorBadge")
        self.radar_status_pill.setTextFormat(Qt.PlainText)
        self.radar_status_pill.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        info.addWidget(self.radar_status_pill, 0, Qt.AlignLeft)

        self.radar_title_lbl = _ElidedTextLabel("私人 HiFi 雷达 FM", card)
        self.radar_title_lbl.setObjectName("forYouAnchorTitle")
        info.addWidget(self.radar_title_lbl)

        self.radar_sub_lbl = _ElidedTextLabel("无限续航 · 无损优先", card)
        self.radar_sub_lbl.setObjectName("forYouAnchorSub")
        info.addWidget(self.radar_sub_lbl)
        top.addLayout(info, 1)
        lay.addLayout(top)

        self.radar_play_btn = QPushButton("立即播放雷达", card)
        self.radar_play_btn.setObjectName("forYouRadarPlayBtn")
        self.radar_play_btn.setCursor(Qt.PointingHandCursor)
        self.radar_play_btn.setAutoDefault(False)
        self.radar_play_btn.setIconSize(QSize(13, 13))
        self.radar_play_btn.setToolTip("播放私人雷达 FM")
        self.radar_play_btn.setAccessibleName("播放私人雷达 FM")
        self.radar_play_btn.clicked.connect(self.start_personal_fm_requested.emit)
        lay.addWidget(self.radar_play_btn)

        self.radar_card = card

    def _build_daily_mix_card(self) -> None:
        card = _AnchorCardFrame("forYouDailyCard", self._anchors_host)
        card.setToolTip("打开每日私享 30 首")
        card.activated.connect(self.open_daily_mix_requested.emit)
        lay = QHBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(10)

        self.daily_calendar_badge = _CalendarDateBadge(self._badge_day, self._badge_month, card)
        lay.addWidget(self.daily_calendar_badge, 0, Qt.AlignVCenter)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(3)
        info.addStretch(1)

        self.daily_date_pill = QLabel(f"{self._badge_day} 日精选", card)
        self.daily_date_pill.setObjectName("forYouDailyPill")
        self.daily_date_pill.setTextFormat(Qt.PlainText)
        self.daily_date_pill.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        info.addWidget(self.daily_date_pill, 0, Qt.AlignLeft)

        self.daily_title_lbl = _ElidedTextLabel("每日私享 30 首", card)
        self.daily_title_lbl.setObjectName("forYouAnchorTitle")
        info.addWidget(self.daily_title_lbl)

        self.daily_sub_lbl = _ElidedTextLabel("每日更新 · 高匹配度", card)
        self.daily_sub_lbl.setObjectName("forYouAnchorSub")
        info.addWidget(self.daily_sub_lbl)
        info.addStretch(1)
        lay.addLayout(info, 1)

        self.daily_open_btn = QPushButton("", card)
        self.daily_open_btn.setObjectName("forYouAnchorGoBtn")
        self.daily_open_btn.setCursor(Qt.PointingHandCursor)
        self.daily_open_btn.setAutoDefault(False)
        self.daily_open_btn.setFixedSize(28, 28)
        self.daily_open_btn.setIconSize(QSize(13, 13))
        self.daily_open_btn.setToolTip("打开每日私享 30 首")
        self.daily_open_btn.setAccessibleName("打开每日私享 30 首")
        self.daily_open_btn.clicked.connect(self.open_daily_mix_requested.emit)
        lay.addWidget(self.daily_open_btn, 0, Qt.AlignVCenter)

        self.daily_mix_card = card

    def _build_audiophile_bench_card(self) -> None:
        card = _AnchorCardFrame("forYouBenchCard", self._anchors_host)
        card.setToolTip("打开声场试音歌单")
        card.activated.connect(self.open_audiophile_bench_requested.emit)
        lay = QHBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(10)

        self.bench_emblem = _AcousticStageEmblem(card)
        lay.addWidget(self.bench_emblem, 0, Qt.AlignVCenter)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(3)
        info.addStretch(1)

        self.bench_tag_pill = QLabel("24bit 声场", card)
        self.bench_tag_pill.setObjectName("forYouBenchPill")
        self.bench_tag_pill.setTextFormat(Qt.PlainText)
        self.bench_tag_pill.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        info.addWidget(self.bench_tag_pill, 0, Qt.AlignLeft)

        self.bench_title_lbl = _ElidedTextLabel("高解析声场试音", card)
        self.bench_title_lbl.setObjectName("forYouAnchorTitle")
        info.addWidget(self.bench_title_lbl)

        self.bench_sub_lbl = _ElidedTextLabel("空间结像 · 高动态无损参考", card)
        self.bench_sub_lbl.setObjectName("forYouAnchorSub")
        info.addWidget(self.bench_sub_lbl)
        info.addStretch(1)
        lay.addLayout(info, 1)

        self.bench_open_btn = QPushButton("", card)
        self.bench_open_btn.setObjectName("forYouAnchorGoBtn")
        self.bench_open_btn.setCursor(Qt.PointingHandCursor)
        self.bench_open_btn.setAutoDefault(False)
        self.bench_open_btn.setFixedSize(28, 28)
        self.bench_open_btn.setIconSize(QSize(13, 13))
        self.bench_open_btn.setToolTip("打开声场试音歌单")
        self.bench_open_btn.setAccessibleName("打开声场试音歌单")
        self.bench_open_btn.clicked.connect(self.open_audiophile_bench_requested.emit)
        lay.addWidget(self.bench_open_btn, 0, Qt.AlignVCenter)

        self.audiophile_card = card

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def set_recommendations(self, items: Sequence[Any]) -> None:
        """Populate up to 9 page tiles plus reserve queue for instant dislike swaps."""
        normalized: list[_TrackRecord] = []
        seen: set[str] = set()
        for idx, raw in enumerate(items or ()):
            rec = _normalize_track_item(raw, idx)
            if rec is None or rec.track_id in seen:
                continue
            seen.add(rec.track_id)
            normalized.append(rec)

        self._dismissed_ids.clear()
        self._page_records = normalized[:_DESKTOP_PAGE_LIMIT]
        self._reserve_queue = normalized[_DESKTOP_PAGE_LIMIT:]
        self._refresh_grid()

    def set_track_cover_pixmap(self, track_id: str, pixmap: QPixmap | None) -> None:
        """Bind or update live HD rounded cover artwork for a recommended track."""
        key = str(track_id or "").strip()
        if not key:
            return
        valid_pm = pixmap if (isinstance(pixmap, QPixmap) and not pixmap.isNull()) else None
        if valid_pm is not None:
            self._pixmap_cache[key] = valid_pm
            self._pixmap_cache.move_to_end(key)
            while len(self._pixmap_cache) > _PIXMAP_CACHE_LIMIT:
                self._pixmap_cache.popitem(last=False)
        else:
            self._pixmap_cache.pop(key, None)

        matched = False
        for tile in self._tiles:
            if tile.track_id() == key:
                tile.set_pixmap(valid_pm)
                matched = True

        # Fallback: if caller passed a cover_url instead of track_id, bind matching record tiles
        if not matched and key.startswith(("http://", "https://")):
            for rec in (*self._page_records, *self._reserve_queue):
                if rec.cover_url == key:
                    if valid_pm is not None:
                        self._pixmap_cache[rec.track_id] = valid_pm
                        self._pixmap_cache.move_to_end(rec.track_id)
                        while len(self._pixmap_cache) > _PIXMAP_CACHE_LIMIT:
                            self._pixmap_cache.popitem(last=False)
                    else:
                        self._pixmap_cache.pop(rec.track_id, None)
            for tile in self._tiles:
                rec = tile.record()
                if rec is not None and rec.cover_url == key:
                    tile.set_pixmap(valid_pm)

    def set_track_pixmap(self, track_id: str, pixmap: QPixmap | None) -> None:
        """Backward-compatible alias for set_track_cover_pixmap."""
        self.set_track_cover_pixmap(track_id, pixmap)

    def set_taste_summary(self, text: str) -> None:
        """Update the live taste status subtitle in the header."""
        clean = str(text or "").strip()
        self.subtitle_lbl.setText(clean or _DEFAULT_TASTE_SUMMARY)
        self._sync_typography_and_heights()

    def set_radar_playing(self, playing: bool) -> None:
        """Reflect Personal HiFi Radar FM live playback state."""
        self._radar_playing = bool(playing)
        self.radar_emblem.set_playing(self._radar_playing)
        if self._radar_playing:
            self.radar_status_pill.setText("正在播送")
            self.radar_play_btn.setText("雷达播送中")
        else:
            self.radar_status_pill.setText("雷达待机")
            self.radar_play_btn.setText("立即播放雷达")
        self._apply_radar_button_theme()

    def set_date_badge(self, day: int | None = None, month: int | None = None) -> None:
        """Update calendar badge day/month for '每日私享 30 首'."""
        today = date.today()
        self._badge_day = max(1, min(31, int(today.day if day is None else day)))
        self._badge_month = max(1, min(12, int(today.month if month is None else month)))
        self.daily_calendar_badge.set_date(self._badge_day, self._badge_month)
        self.daily_date_pill.setText(f"{self._badge_day} 日精选")

    def set_taste_mode(self, mode_key: str, *, emit: bool = False) -> None:
        """Select a quick taste filter chip by key or alias."""
        canonical = _TASTE_MODE_ALIASES.get(str(mode_key or "").strip().lower(), "")
        if canonical not in self._taste_buttons:
            return
        changed = canonical != self._active_taste_mode
        self._active_taste_mode = canonical
        btn = self._taste_buttons[canonical]
        btn.blockSignals(True)
        btn.setChecked(True)
        btn.blockSignals(False)
        if emit and changed:
            self.taste_mode_changed.emit(canonical)

    def active_taste_mode(self) -> str:
        return self._active_taste_mode

    def set_track_favorite(self, track_id: str, is_favorite: bool) -> None:
        """Sync a track's heart state from external playback/library updates."""
        key = str(track_id or "").strip()
        if not key:
            return
        for rec in self._page_records:
            if rec.track_id == key:
                rec.is_favorite = bool(is_favorite)
        for rec in self._reserve_queue:
            if rec.track_id == key:
                rec.is_favorite = bool(is_favorite)
        for tile in self._tiles:
            if tile.track_id() == key:
                tile.set_favorite(bool(is_favorite))

    def grid_columns(self) -> int:
        return self._grid_cols

    def visible_track_ids(self) -> list[str]:
        return [tile.track_id() for tile in self._tiles if tile.isVisible() and tile.track_id()]

    def visible_tiles(self) -> list[_ForYouTrackTile]:
        return [tile for tile in self._tiles if tile.isVisible()]

    def queued_replacement_count(self) -> int:
        extra_page = max(0, len(self._page_records) - self._visible_cap())
        return extra_page + len(self._reserve_queue)

    def shutdown(self) -> None:
        """Stop all animation/radar timers cleanly before disposal."""
        self.radar_emblem.shutdown()
        for tile in self._tiles:
            tile.stop_animations()

    # ------------------------------------------------------------------
    # Theme & Typography
    # ------------------------------------------------------------------
    def apply_theme(self, theme_key: str | None = None) -> None:
        """Apply semantic Studio theme tokens with WCAG 2.1 >= 4.5:1 contrast across all 4 themes."""
        resolved, tokens, is_dark = _resolve_tokens_for(theme_key)
        self._theme_key = resolved
        self._tokens = tokens
        self._is_dark = is_dark
        t = self._tokens

        sec_bg = t["surface"]
        sec_border = t["border"]
        card_bg = t["card"]
        card2_bg = t["card2"]
        hover_bg = t["hover"]
        border_strong = t["border_strong"]

        title_fg = ensure_wcag_contrast(t["text"], sec_bg, min_ratio=4.6)
        sub_fg = ensure_wcag_contrast(t["muted"], sec_bg, min_ratio=4.6)
        empty_fg = ensure_wcag_contrast(t["muted"], card_bg, min_ratio=4.6)

        chip_bg = card2_bg
        chip_fg = ensure_wcag_contrast(t["muted"], chip_bg, min_ratio=4.6)
        chip_hover_fg = ensure_wcag_contrast(t["text"], hover_bg, min_ratio=4.6)
        chip_checked_bg = t["text"]
        chip_checked_fg = ensure_wcag_contrast(t["bg"], chip_checked_bg, min_ratio=4.6)

        refresh_bg = card2_bg
        refresh_fg = ensure_wcag_contrast(t["text"], refresh_bg, min_ratio=4.6)

        anchor_title_fg = ensure_wcag_contrast(t["text"], card_bg, min_ratio=4.6)
        anchor_sub_fg = ensure_wcag_contrast(t["muted"], card_bg, min_ratio=4.6)

        radar_pill_bg = t["accent_bg"]
        radar_pill_fg = ensure_wcag_contrast(t["accent"], radar_pill_bg, min_ratio=4.6)

        daily_pill_bg = t["ok_bg"]
        daily_pill_fg = ensure_wcag_contrast(t["ok"], daily_pill_bg, min_ratio=4.6)

        bench_pill_bg = t["warn_bg"]
        bench_pill_fg = ensure_wcag_contrast(t["warn"], bench_pill_bg, min_ratio=4.6)

        go_bg = card2_bg
        go_fg = ensure_wcag_contrast(t["text"], go_bg, min_ratio=4.6)

        self.setStyleSheet(
            f"QFrame#musicForYouSection {{"
            f" background: {sec_bg}; border: 1px solid {sec_border}; border-radius: 14px;"
            f"}}"
            f"QLabel#forYouSectionTitle {{ color: {title_fg}; background: transparent; border: none; }}"
            f"QLabel#forYouSectionSubtitle {{ color: {sub_fg}; background: transparent; border: none; }}"
            f"QLabel#forYouEmptyLabel {{"
            f" color: {empty_fg}; background: {card_bg};"
            f" border: 1px dashed {border_strong}; border-radius: 10px; padding: 16px;"
            f"}}"
            f"QPushButton[tasteChip='true'] {{"
            f" background: {chip_bg}; color: {chip_fg};"
            f" border: 1px solid {sec_border}; border-radius: 13px; padding: 3px 10px; font-weight: 500;"
            f"}}"
            f"QPushButton[tasteChip='true']:hover {{"
            f" background: {hover_bg}; color: {chip_hover_fg}; border-color: {border_strong};"
            f"}}"
            f"QPushButton[tasteChip='true']:checked {{"
            f" background: {chip_checked_bg}; color: {chip_checked_fg};"
            f" border-color: {chip_checked_bg}; font-weight: 600;"
            f"}}"
            f"QPushButton#forYouRefreshBtn {{"
            f" background: {refresh_bg}; color: {refresh_fg};"
            f" border: 1px solid {border_strong}; border-radius: 13px; padding: 3px 11px; font-weight: 500;"
            f"}}"
            f"QPushButton#forYouRefreshBtn:hover {{"
            f" background: {hover_bg}; border-color: {t['accent']};"
            f"}}"
            f"QFrame#forYouRadarCard, QFrame#forYouDailyCard, QFrame#forYouBenchCard {{"
            f" background: {card_bg}; border: 1px solid {sec_border}; border-radius: 12px;"
            f"}}"
            f"QFrame#forYouRadarCard:hover, QFrame#forYouDailyCard:hover, QFrame#forYouBenchCard:hover {{"
            f" background: {hover_bg}; border-color: {border_strong};"
            f"}}"
            f"QLabel#forYouAnchorTitle {{ color: {anchor_title_fg}; background: transparent; border: none; }}"
            f"QLabel#forYouAnchorSub {{ color: {anchor_sub_fg}; background: transparent; border: none; }}"
            f"QLabel#forYouAnchorBadge {{"
            f" background: {radar_pill_bg}; color: {radar_pill_fg};"
            f" border: 1px solid {border_strong}; border-radius: 6px; padding: 1px 7px;"
            f"}}"
            f"QLabel#forYouDailyPill {{"
            f" background: {daily_pill_bg}; color: {daily_pill_fg};"
            f" border: 1px solid {sec_border}; border-radius: 6px; padding: 1px 7px;"
            f"}}"
            f"QLabel#forYouBenchPill {{"
            f" background: {bench_pill_bg}; color: {bench_pill_fg};"
            f" border: 1px solid {border_strong}; border-radius: 6px; padding: 1px 7px;"
            f"}}"
            f"QPushButton#forYouAnchorGoBtn {{"
            f" background: {go_bg}; color: {go_fg};"
            f" border: 1px solid {sec_border}; border-radius: 14px; padding: 0px;"
            f"}}"
            f"QPushButton#forYouAnchorGoBtn:hover {{"
            f" background: {hover_bg}; border-color: {border_strong};"
            f"}}"
        )

        self.refresh_btn.setIcon(studio_icon("sync", refresh_fg, 13))
        self.daily_open_btn.setIcon(studio_icon("chevron_right", go_fg, 13))
        self.bench_open_btn.setIcon(studio_icon("chevron_right", go_fg, 13))

        self.radar_emblem.set_theme_tokens(t, is_dark)
        self.daily_calendar_badge.set_theme_tokens(t, is_dark)
        self.bench_emblem.set_theme_tokens(t, is_dark)
        self._apply_radar_button_theme()

        for tile in self._tiles:
            tile.apply_theme_tokens(t, is_dark)

        self._sync_typography_and_heights()

    def _apply_radar_button_theme(self) -> None:
        t = self._tokens
        if self._radar_playing:
            bg = t["ok_bg"]
            fg = ensure_wcag_contrast(t["ok"], bg, min_ratio=4.6)
            border = fg
            icon_name = "pause"
        else:
            bg = t["text"]
            fg = ensure_wcag_contrast(t["bg"], bg, min_ratio=4.6)
            border = bg
            icon_name = "play"
        hover_bg = t["hover"] if self._radar_playing else t["accent_hover"]
        hover_fg = ensure_wcag_contrast(fg, hover_bg, min_ratio=4.6)
        self.radar_play_btn.setIcon(studio_icon(icon_name, fg, 12))
        self.radar_play_btn.setStyleSheet(
            f"QPushButton#forYouRadarPlayBtn {{"
            f" background: {bg}; color: {fg}; border: 1px solid {border};"
            f" border-radius: 9px; padding: 5px 12px; font-weight: 600;"
            f"}}"
            f"QPushButton#forYouRadarPlayBtn:hover {{"
            f" background: {hover_bg}; color: {hover_fg}; border-color: {hover_bg};"
            f"}}"
        )

    def _sync_typography_and_heights(self, *, force_relayout: bool = False) -> None:
        raw_pt = float(self.font().pointSizeF())
        base_pt = max(8.5, raw_pt if raw_pt > 0.0 else 9.5)
        scale = base_pt / 9.5

        f_sec = QFont(self.font())
        f_sec.setPointSizeF(round(14.0 * scale, 1))
        f_sec.setWeight(QFont.Weight.Bold)
        self.title_lbl.setFont(f_sec)
        sec_title_h = max(24, _font_line_h(QFontMetrics(f_sec)) + 4)
        self.title_lbl.setMinimumHeight(sec_title_h)

        f_sub = QFont(self.font())
        f_sub.setPointSizeF(round(8.8 * scale, 1))
        self.subtitle_lbl.setFont(f_sub)
        sec_sub_h = max(18, _font_line_h(QFontMetrics(f_sub)) + 3)
        self.subtitle_lbl.setMinimumHeight(sec_sub_h)

        f_chip = QFont(self.font())
        f_chip.setPointSizeF(round(8.6 * scale, 1))
        chip_h = max(28, _font_line_h(QFontMetrics(f_chip)) + 10)
        for btn in self._taste_buttons.values():
            btn.setFont(f_chip)
            btn.setMinimumHeight(chip_h)
        self.refresh_btn.setFont(f_chip)
        self.refresh_btn.setMinimumHeight(chip_h)

        f_atitle = QFont(self.font())
        f_atitle.setPointSizeF(round(10.4 * scale, 1))
        f_atitle.setWeight(QFont.Weight.Bold)

        f_asub = QFont(self.font())
        f_asub.setPointSizeF(round(8.5 * scale, 1))

        f_apill = QFont(self.font())
        f_apill.setPointSizeF(round(7.8 * scale, 1))
        f_apill.setWeight(QFont.Weight.DemiBold)

        fm_atitle = QFontMetrics(f_atitle)
        fm_asub = QFontMetrics(f_asub)
        fm_apill = QFontMetrics(f_apill)
        pill_h = max(21, _font_line_h(fm_apill) + 7)
        atitle_h = max(19, _font_line_h(fm_atitle) + 3)
        asub_h = max(16, _font_line_h(fm_asub) + 2)

        for lbl in (self.radar_title_lbl, self.daily_title_lbl, self.bench_title_lbl):
            lbl.setFont(f_atitle)
            lbl.setMinimumHeight(atitle_h)
        for lbl in (self.radar_sub_lbl, self.daily_sub_lbl, self.bench_sub_lbl):
            lbl.setFont(f_asub)
            lbl.setMinimumHeight(asub_h)
        for pill in (self.radar_status_pill, self.daily_date_pill, self.bench_tag_pill):
            pill.setFont(f_apill)
            pill.setMinimumHeight(pill_h)

        f_rbtn = QFont(self.font())
        f_rbtn.setPointSizeF(round(9.0 * scale, 1))
        f_rbtn.setWeight(QFont.Weight.DemiBold)
        self.radar_play_btn.setFont(f_rbtn)
        rbtn_h = max(32, _font_line_h(QFontMetrics(f_rbtn)) + 12)
        self.radar_play_btn.setMinimumHeight(rbtn_h)

        # Ensure every track tile updates its font metrics before column harmonization
        for tile in self._tiles:
            tile._sync_heights()

        info_h = pill_h + atitle_h + asub_h + 6  # 2 x 3px spacing inside info vbox
        compact_anchor_h = max(88, 22 + max(52, info_h) + 2)
        radar_anchor_h = max(132, 26 + max(64, info_h) + 9 + rbtn_h + 2)

        # Verify against real Qt layout minimum sizes (margins + border + pill padding)
        for card in (self.radar_card, self.daily_mix_card, self.audiophile_card):
            clay = card.layout()
            if clay is not None:
                clay.invalidate()
        if self.radar_card.layout() is not None:
            radar_anchor_h = max(radar_anchor_h, self.radar_card.layout().minimumSize().height() + 2)
        if self.daily_mix_card.layout() is not None:
            compact_anchor_h = max(compact_anchor_h, self.daily_mix_card.layout().minimumSize().height() + 2)
        if self.audiophile_card.layout() is not None:
            compact_anchor_h = max(compact_anchor_h, self.audiophile_card.layout().minimumSize().height() + 2)

        self._radar_min_h = radar_anchor_h
        self._compact_min_h = compact_anchor_h
        self._header_min_h_hint = (
            sec_title_h + 2 + sec_sub_h + self._header_box.spacing() + chip_h
            if self._narrow_mode
            else max(sec_title_h + 2 + sec_sub_h, chip_h)
        )
        self._sync_section_heights(force_relayout=force_relayout)

    def _sync_section_heights(self, *, force_relayout: bool = False) -> None:
        """Harmonize left anchor column and right track grid minimum heights to prevent clipping."""
        radar_h = getattr(self, "_radar_min_h", 132)
        compact_h = getattr(self, "_compact_min_h", 88)

        cap = self._visible_cap()
        vis_n = min(len(self._page_records), cap)
        cols = max(1, self._grid_cols)
        if vis_n > 0:
            active_rows = (vis_n + cols - 1) // cols
            tile_min_h = max((tile.minimumHeight() for tile in self._tiles[:vis_n]), default=103)
            grid_min_h = active_rows * tile_min_h + max(0, active_rows - 1) * self._track_grid.verticalSpacing()
        else:
            grid_min_h = max(110, self.empty_lbl.minimumHeight())

        if self._narrow_mode:
            row_anchor_h = max(radar_h, compact_h)
            self.radar_card.setMinimumHeight(row_anchor_h)
            self.daily_mix_card.setMinimumHeight(row_anchor_h)
            self.audiophile_card.setMinimumHeight(row_anchor_h)
            self._anchors_host.setMinimumHeight(row_anchor_h)
            self._grid_host.setMinimumHeight(grid_min_h)
            body_min_h = row_anchor_h + self._body_box.spacing() + grid_min_h
            self._body_host.setMinimumHeight(body_min_h)
        else:
            self.radar_card.setMinimumHeight(radar_h)
            self.daily_mix_card.setMinimumHeight(compact_h)
            self.audiophile_card.setMinimumHeight(compact_h)
            left_total = radar_h + compact_h * 2 + self._anchors_box.spacing() * 2
            body_min_h = max(left_total, grid_min_h)
            self._anchors_host.setMinimumHeight(body_min_h)
            self._grid_host.setMinimumHeight(body_min_h)
            self._body_host.setMinimumHeight(body_min_h)

        # Header vertical requirement (including word-wrapped subtitle at current width)
        margins = self._root_layout.contentsMargins()
        header_h = max(
            getattr(self, "_header_min_h_hint", 46),
            self._header_wrap.minimumSizeHint().height(),
            self._header_wrap.sizeHint().height(),
        )
        avail_w = self.width() - (margins.left() + margins.right() + 2)
        if avail_w > 120 and self._header_wrap.hasHeightForWidth():
            header_h = max(header_h, self._header_wrap.heightForWidth(avail_w))

        sec_min_h = margins.top() + margins.bottom() + 2 + header_h + self._root_layout.spacing() + body_min_h
        changed = sec_min_h != self.minimumHeight()
        if changed:
            self.setMinimumHeight(sec_min_h)

        if changed or force_relayout:
            for lay in (
                self._header_box,
                self._anchors_box,
                self._track_grid,
                self._grid_wrap,
                self._body_box,
                self._root_layout,
            ):
                lay.invalidate()
            self._header_wrap.updateGeometry()
            self._anchors_host.updateGeometry()
            self._grid_host.updateGeometry()
            self._body_host.updateGeometry()
            self.updateGeometry()
            parent = self.parentWidget()
            if parent is not None:
                parent.updateGeometry()

    def sizeHint(self) -> QSize:  # noqa: N802
        sh = super().sizeHint()
        return QSize(sh.width(), max(sh.height(), self.minimumHeight()))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        msh = super().minimumSizeHint()
        return QSize(msh.width(), max(msh.height(), self.minimumHeight()))

    # ------------------------------------------------------------------
    # Responsive Reflow & Grid Management
    # ------------------------------------------------------------------
    def _visible_cap(self) -> int:
        return _NARROW_PAGE_LIMIT if self._grid_cols <= 2 else _DESKTOP_PAGE_LIMIT

    def _apply_responsive_geometry(self, *, narrow: bool) -> None:
        self._narrow_mode = bool(narrow)
        self._grid_cols = 2 if narrow else 3

        if narrow:
            self._root_layout.setContentsMargins(14, 12, 14, 12)
            self._root_layout.setSpacing(10)
            self._header_box.setDirection(QBoxLayout.TopToBottom)
            self._header_box.setSpacing(8)
            self._body_box.setDirection(QBoxLayout.TopToBottom)
            self._body_box.setSpacing(10)
            self._anchors_box.setDirection(QBoxLayout.LeftToRight)
            self._anchors_host.setMinimumWidth(0)
            self._anchors_host.setMaximumWidth(16777215)
            self._anchors_box.setStretch(0, 1)
            self._anchors_box.setStretch(1, 1)
            self._anchors_box.setStretch(2, 1)
        else:
            self._root_layout.setContentsMargins(16, 14, 16, 14)
            self._root_layout.setSpacing(12)
            self._header_box.setDirection(QBoxLayout.LeftToRight)
            self._header_box.setSpacing(10)
            self._body_box.setDirection(QBoxLayout.LeftToRight)
            self._body_box.setSpacing(12)
            self._anchors_box.setDirection(QBoxLayout.TopToBottom)
            self._anchors_host.setMinimumWidth(298)
            self._anchors_host.setMaximumWidth(324)
            self._anchors_box.setStretch(0, 3)
            self._anchors_box.setStretch(1, 2)
            self._anchors_box.setStretch(2, 2)
        self._sync_typography_and_heights(force_relayout=True)

    def _update_responsive_for_width(self, width: int) -> None:
        if width <= 0:
            return
        want_narrow = width < _NARROW_BREAKPOINT_W
        if want_narrow != self._narrow_mode:
            self._apply_responsive_geometry(narrow=want_narrow)
            self._refresh_grid()
        else:
            self._sync_section_heights()

    def _refresh_grid(self) -> None:
        # Detach all tiles cleanly before re-laying into active column count
        while self._track_grid.count():
            self._track_grid.takeAt(0)

        cap = self._visible_cap()
        visible_records = self._page_records[:cap]
        has_items = bool(visible_records)
        self.empty_lbl.setVisible(not has_items)

        cols = max(1, self._grid_cols)
        for col in range(3):
            self._track_grid.setColumnStretch(col, 1 if col < cols else 0)

        active_rows = (len(visible_records) + cols - 1) // cols if visible_records else 0
        for row in range(3):
            self._track_grid.setRowStretch(row, 1 if (active_rows >= 3 and row < active_rows) else 0)

        for idx, tile in enumerate(self._tiles):
            if idx < len(visible_records):
                rec = visible_records[idx]
                tile.set_record(rec, self._pixmap_cache.get(rec.track_id))
                tile.setVisible(True)
                self._track_grid.addWidget(tile, idx // cols, idx % cols)
            else:
                tile.setVisible(False)
        self._sync_section_heights(force_relayout=True)

    # ------------------------------------------------------------------
    # Interaction Handlers
    # ------------------------------------------------------------------
    def _on_taste_chip_clicked(self, mode_key: str) -> None:
        if mode_key == self._active_taste_mode:
            return
        self._active_taste_mode = mode_key
        self.taste_mode_changed.emit(mode_key)

    def _on_tile_favorite_clicked(self, track_id: str, payload: Any) -> None:
        self.track_favorite_toggled.emit(payload)

    def _pop_next_replacement(self) -> _TrackRecord | None:
        while self._reserve_queue:
            cand = self._reserve_queue.pop(0)
            if cand.track_id not in self._dismissed_ids:
                return cand
        return None

    def _on_tile_dislike_clicked(self, track_id: str, payload: Any) -> None:
        self.track_disliked.emit(payload)
        self._dismissed_ids.add(track_id)

        slot_idx = -1
        for i, rec in enumerate(self._page_records):
            if rec.track_id == track_id:
                slot_idx = i
                break
        if slot_idx < 0:
            return

        cap = self._visible_cap()
        replacement: _TrackRecord | None = None
        if len(self._page_records) > cap:
            # Promote the first queued page overflow record into the visible slot
            while len(self._page_records) > cap:
                cand = self._page_records.pop(cap)
                if cand.track_id not in self._dismissed_ids:
                    replacement = cand
                    break
            # Replenish the 9-item page buffer from the reserve queue if available
            refill = self._pop_next_replacement()
            if refill is not None:
                self._page_records.append(refill)
        if replacement is None:
            replacement = self._pop_next_replacement()

        if replacement is not None:
            self._page_records[slot_idx] = replacement
            if 0 <= slot_idx < len(self._tiles) and slot_idx < cap:
                tile = self._tiles[slot_idx]
                tile.set_record(replacement, self._pixmap_cache.get(replacement.track_id))
                tile.pulse_swapped()
            else:
                self._refresh_grid()
        else:
            self._page_records.pop(slot_idx)
            self._refresh_grid()

    # ------------------------------------------------------------------
    # Qt Lifecycle Events
    # ------------------------------------------------------------------
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._update_responsive_for_width(self.width())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_responsive_for_width(event.size().width())

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            for tile in self._tiles:
                tile.setFont(self.font())
            self._sync_typography_and_heights(force_relayout=True)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)


__all__ = ["MusicForYouSection", "TASTE_FILTER_MODES"]

"""电子书高分封面组件、有界异步封面池与书城/书架复用富卡片。"""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import asdict, is_dataclass
import hashlib
import inspect
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable
import weakref

from PySide6.QtCore import QObject, QPointF, QRectF, QSize, Qt, SIGNAL, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
import shiboken6

from ...core.ebook_ast import (
    CATEGORY_LABELS,
    BookDocument,
    BookMetadata,
    normalize_category_key,
)
from ..qthreads import FnWorker, disconnect_all, release
from . import theme as _theme_mod
from .motion import attach_console_hover
from .qt_utils import wcag_contrast, wcag_rel_luminance
from .theme import resolved_tokens, studio_theme
from .widgets import StatusBadge, _bind_theme_changed

try:
    from .widgets import ClickJumpSlider, install_click_jump_behavior
except ImportError:  # Wave-1 standalone fallback before widgets.ClickJumpSlider merges
    from .player_tools import ClickJumpSlider, install_click_jump_behavior

_log = logging.getLogger("cozone.ebook_widgets")

# Editorial hardcover jacket palettes: (top_rgb, bottom_rgb, rule_rgb, title_rgb, author_rgb)
# Strictly monochrome / warm editorial tones — zero electric cyan or blue, WCAG >= 5.2:1 text contrast.
_RgbTriplet = tuple[int, int, int]
_JACKET_PALETTES: tuple[tuple[_RgbTriplet, _RgbTriplet, _RgbTriplet, _RgbTriplet, _RgbTriplet], ...] = (
    ((23, 23, 28), (13, 13, 17), (212, 212, 216), (244, 244, 246), (161, 161, 170)),  # Obsidian Pearl
    ((33, 30, 27), (19, 17, 16), (214, 206, 194), (245, 242, 236), (172, 163, 151)),  # Warm Slate
    ((37, 28, 18), (21, 16, 10), (201, 166, 107), (247, 239, 226), (191, 169, 133)),  # Muted Gold
    ((39, 20, 24), (22, 11, 14), (198, 143, 150), (247, 236, 238), (186, 152, 157)),  # Editorial Burgundy
    ((24, 30, 25), (15, 19, 16), (163, 181, 164), (238, 243, 238), (155, 169, 156)),  # Sage Charcoal
    ((36, 24, 19), (21, 14, 11), (197, 149, 122), (246, 237, 232), (184, 156, 141)),  # Warm Umber
)


def is_qt_valid(obj: Any) -> bool:
    """Return True when ``obj`` is a live Python & Shiboken C++ QObject/QWidget."""
    return obj is not None and bool(shiboken6.isValid(obj))


def retire_child_widget(w: QWidget | None, layout: QLayout | None = None) -> None:
    """Safely detach ``w`` from ``layout`` and schedule C++ deletion without promoting it to a top-level window."""
    if w is None or not shiboken6.isValid(w):
        return
    if layout is not None and shiboken6.isValid(layout):
        layout.removeWidget(w)
    w.blockSignals(True)
    w.hide()
    w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    w.setObjectName("")
    w.deleteLater()


def _srgb_luminance(c: QColor | str) -> float:
    """Compute WCAG 2.1 relative luminance, delegating to shared theme helpers when available."""
    return wcag_rel_luminance(c, theme_mod=_theme_mod)


def _wcag_contrast(a: QColor | str, b: QColor | str) -> float:
    """Compute WCAG 2.1 contrast ratio between two colors."""
    return wcag_contrast(a, b, theme_mod=_theme_mod)


def contrast_ratio(fg_hex: QColor | str, bg_hex: QColor | str) -> float:
    """Compute WCAG 2.1 contrast ratio between two color strings or QColors."""
    return _wcag_contrast(fg_hex, bg_hex)


def _ensure_min_contrast(
    fg_hex: str,
    bg_hex: str,
    fallback_hex: str,
    *,
    min_ratio: float = 4.5,
) -> str:
    """Return ``fg_hex`` when its contrast against ``bg_hex`` meets ``min_ratio``, else ``fallback_hex``."""
    if _wcag_contrast(fg_hex, bg_hex) >= min_ratio:
        return fg_hex
    return fallback_hex


def _best_contrast_fg(bg_color_str: str, tokens: dict[str, str]) -> str:
    """Select the theme foreground token achieving maximum WCAG contrast against ``bg_color_str``."""
    bg_c = QColor(bg_color_str)
    candidates = (
        tokens["accent_fg"],
        tokens["bg"],
        tokens["surface"],
        tokens["card"],
        tokens["text"],
    )
    return max(candidates, key=lambda cand: _wcag_contrast(QColor(cand), bg_c))

_KNOWN_FORMAT_BADGES: dict[str, str] = {
    "epub": "EPUB",
    "epub3": "EPUB",
    "pdf": "PDF",
    "txt": "TXT",
    "mobi": "MOBI",
    "azw3": "AZW3",
    "kf8": "AZW3",
    "md": "MD",
    "markdown": "MD",
    "html": "HTML",
    "htm": "HTML",
    "fb2": "FB2",
    "stream": "在线",
    "online": "在线",
    "legado": "在线",
}

_OFFLINE_STATUSES: frozenset[str] = frozenset({"offline", "local", "downloaded", "cached"})
_WS_COLLAPSE_RE = re.compile(r"\s+")


def _clean_display_token(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return _WS_COLLAPSE_RE.sub(" ", text).strip()


def _infer_format_badge(data: dict[str, Any]) -> str:
    for key in ("format_badge", "format", "format_name", "format_hint"):
        val = str(data.get(key) or "").strip()
        if not val:
            continue
        mapped = _KNOWN_FORMAT_BADGES.get(val.lower().lstrip("."))
        if mapped:
            return mapped
        up = _clean_display_token(val).upper()
        if 1 <= len(up) <= 6:
            return up
    file_path = str(data.get("file_path") or "").strip()
    if file_path:
        ext = Path(file_path).suffix.lower().lstrip(".")
        if ext in _KNOWN_FORMAT_BADGES:
            return _KNOWN_FORMAT_BADGES[ext]
    formats = data.get("formats")
    if isinstance(formats, (list, tuple)):
        for entry in formats:
            token = str(entry or "").strip()
            low = token.lower().lstrip(".")
            if low in _KNOWN_FORMAT_BADGES:
                return _KNOWN_FORMAT_BADGES[low]
            if "在线" in token:
                return "在线"
            for k, badge in _KNOWN_FORMAT_BADGES.items():
                if k != "online" and k in low:
                    return badge
    if data.get("book_url") or data.get("source_type") == "online" or data.get("kind") == "legado":
        return "在线"
    return "EPUB"


def _resolve_category_display(raw_cat: str) -> tuple[str, str]:
    raw = str(raw_cat or "").strip()
    if not raw:
        return "", ""
    low = raw.lower()
    if low in CATEGORY_LABELS:
        if low == "all":
            return "all", ""
        return low, CATEGORY_LABELS[low]
    cat_key = normalize_category_key(raw)
    if len(raw) <= 8 and any("\u4e00" <= ch <= "\u9fff" for ch in raw):
        return cat_key, _clean_display_token(raw)
    return cat_key, CATEGORY_LABELS.get(cat_key, _clean_display_token(raw))


def normalize_book_card_dict(item: dict[str, Any] | Any | None) -> dict[str, Any]:
    """Normalize a dict, BookDocument, BookMetadata, or hit object into a card payload dict."""
    if item is None:
        base: dict[str, Any] = {}
    elif isinstance(item, dict):
        base = dict(item)
    elif isinstance(item, BookDocument):
        meta = item.metadata
        base = asdict(meta)
        base["book_id"] = meta.stable_book_id()
        base["author"] = meta.authors_display
        base["total_chapters"] = len(item.chapters)
        base["word_count"] = item.total_words()
    elif isinstance(item, BookMetadata):
        base = asdict(item)
        base["book_id"] = item.stable_book_id()
        base["author"] = item.authors_display
    elif is_dataclass(item):
        base = asdict(item)
    else:
        base = {
            k: getattr(item, k)
            for k in (
                "book_id",
                "title",
                "author",
                "authors",
                "category",
                "kind",
                "intro",
                "description",
                "source_id",
                "source_name",
                "source_url",
                "book_url",
                "cover_url",
                "cover_path",
                "cover_bytes",
                "file_path",
                "format",
                "format_name",
                "format_hint",
                "formats",
                "status",
                "offline",
                "progress_pct",
                "total_chapters",
                "pub_year",
                "language",
            )
            if hasattr(item, k)
        }

    title = _clean_display_token(str(base.get("title") or base.get("name") or "")) or "未命名书籍"

    authors_val = base.get("authors")
    authors_tuple: tuple[str, ...] = ()
    if isinstance(authors_val, (list, tuple)):
        authors_tuple = tuple(str(a).strip() for a in authors_val if str(a).strip())
    elif isinstance(authors_val, str) and authors_val.strip():
        authors_tuple = (authors_val.strip(),)

    if not authors_tuple:
        authors_json = base.get("authors_json")
        if isinstance(authors_json, str) and authors_json.startswith("["):
            try:
                import json

                parsed = json.loads(authors_json)
                if isinstance(parsed, list):
                    authors_tuple = tuple(str(a).strip() for a in parsed if str(a).strip())
            except ValueError:
                pass

    author = _clean_display_token(str(base.get("author") or ""))
    if not author:
        author = "、".join(authors_tuple) if authors_tuple else "佚名"
    if not authors_tuple and author and author != "佚名":
        authors_tuple = (author,)

    raw_cat = str(base.get("category") or "")
    if not raw_cat and str(base.get("kind") or "").lower() not in {"", "legado", "online", "local"}:
        raw_cat = str(base.get("kind") or "")
    cat_key, cat_label = _resolve_category_display(raw_cat)

    source_name = _clean_display_token(str(base.get("source_name") or base.get("provider_name") or ""))
    source_id = str(base.get("source_id") or base.get("provider_id") or "").strip()
    if not source_name:
        if base.get("source_type") == "local" or (base.get("file_path") and not base.get("book_url")):
            source_name = "本地书库"
        elif source_id:
            source_name = source_id

    file_path = str(base.get("file_path") or "").strip()
    status = str(base.get("status") or "").strip().lower()
    offline_flag = bool(base.get("offline")) or status in _OFFLINE_STATUSES
    if not offline_flag and file_path:
        try:
            offline_flag = Path(file_path).is_file()
        except OSError:
            offline_flag = False

    format_badge = _infer_format_badge(base)
    raw_formats = base.get("formats")
    chips: list[str] = []
    if isinstance(raw_formats, (list, tuple)):
        for f in raw_formats:
            cleaned = _clean_display_token(str(f or ""))
            if cleaned and cleaned not in chips:
                chips.append(cleaned)
    if not chips and format_badge:
        chips.append(format_badge)

    intro = _clean_display_token(str(base.get("intro") or base.get("description") or ""))
    book_url = str(base.get("book_url") or base.get("source_url") or "").strip()
    cover_url = str(base.get("cover_url") or "").strip()
    cover_path = str(base.get("cover_path") or "").strip()
    raw_cover_bytes = base.get("cover_bytes")
    cover_bytes = bytes(raw_cover_bytes) if isinstance(raw_cover_bytes, (bytes, bytearray, memoryview)) else b""

    book_id = str(base.get("book_id") or "").strip()
    if not book_id:
        meta_tmp = BookMetadata(
            title=title,
            authors=authors_tuple,
            isbn=str(base.get("isbn") or ""),
            source_id=source_id,
            source_url=book_url,
            format_hint=format_badge.lower(),
        )
        book_id = meta_tmp.stable_book_id()

    try:
        progress_pct = max(0.0, min(100.0, float(base.get("progress_pct") or 0.0)))
    except (TypeError, ValueError):
        progress_pct = 0.0

    try:
        total_chapters = max(0, int(base.get("total_chapters") or 0))
    except (TypeError, ValueError):
        total_chapters = 0

    base.update(
        {
            "book_id": book_id,
            "title": title,
            "author": author,
            "authors": authors_tuple,
            "category": cat_label,
            "category_key": cat_key,
            "source_id": source_id,
            "source_name": source_name,
            "book_url": book_url,
            "source_url": str(base.get("source_url") or book_url),
            "cover_url": cover_url,
            "cover_path": cover_path,
            "cover_bytes": cover_bytes,
            "file_path": file_path,
            "intro": intro,
            "format_badge": format_badge,
            "formats": chips,
            "offline": offline_flag,
            "status": status or ("offline" if offline_flag else "ready"),
            "progress_pct": progress_pct,
            "total_chapters": total_chapters,
        }
    )
    return base


def _to_book_metadata(item: dict[str, Any] | BookMetadata | BookDocument | Any) -> BookMetadata:
    if isinstance(item, BookMetadata):
        return item
    if isinstance(item, BookDocument):
        return item.metadata
    norm = normalize_book_card_dict(item)
    return BookMetadata(
        title=norm["title"],
        authors=norm["authors"],
        book_id=norm["book_id"],
        isbn=str(norm.get("isbn") or ""),
        language=str(norm.get("language") or "zh"),
        publisher=str(norm.get("publisher") or ""),
        pub_year=str(norm.get("pub_year") or ""),
        category=str(norm.get("category") or ""),
        description=str(norm.get("intro") or ""),
        source_id=str(norm.get("source_id") or ""),
        source_name=str(norm.get("source_name") or ""),
        source_url=str(norm.get("book_url") or norm.get("source_url") or ""),
        cover_url=str(norm.get("cover_url") or ""),
        cover_bytes=norm.get("cover_bytes") or b"",
        format_hint=str(norm.get("format_badge") or "epub").lower(),
    )


class EbookCoverWidget(QWidget):
    """High-DPI rounded book cover with center-crop scaling and editorial hardcover fallback."""

    clicked = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        title: str = "",
        author: str = "",
        format_badge: str = "",
        offline: bool = False,
        size: tuple[int, int] | QSize | None = None,
        radius: float = 8.0,
    ) -> None:
        super().__init__(parent)
        self._title = _clean_display_token(title)
        self._author = _clean_display_token(author)
        self._format_badge = _clean_display_token(format_badge).upper()
        self._offline = bool(offline)
        self._radius = max(4.0, float(radius))
        self._source_pixmap: QPixmap | None = None
        self._cropped_cache: tuple[tuple[int, int, int], QPixmap] | None = None
        self._cover_key: str = ""
        self._pool_ref: weakref.ReferenceType[AsyncCoverPool] | None = None

        self.setAttribute(Qt.WA_OpaquePaintEvent, False)
        if size is not None:
            if isinstance(size, QSize):
                self.setFixedSize(size)
            else:
                self.setFixedSize(int(size[0]), int(size[1]))
        else:
            self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        _bind_theme_changed(self, "apply_theme")

    def apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        self.update()

    _on_theme_updated = apply_theme

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(112, 156)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(40, 56)

    @property
    def cover_key(self) -> str:
        return self._cover_key

    def set_cover_key(self, key: str, pool: AsyncCoverPool | None = None) -> None:
        self._cover_key = str(key or "")
        self._pool_ref = weakref.ref(pool) if pool is not None else None

    def has_real_cover(self) -> bool:
        return self._source_pixmap is not None and not self._source_pixmap.isNull()

    def set_book_meta(
        self,
        title: str = "",
        author: str = "",
        *,
        format_badge: str | None = None,
        offline: bool | None = None,
    ) -> None:
        if not shiboken6.isValid(self):
            return
        self._title = _clean_display_token(title)
        self._author = _clean_display_token(author)
        if format_badge is not None:
            self._format_badge = _clean_display_token(format_badge).upper()
        if offline is not None:
            self._offline = bool(offline)
        self.update()

    def set_title(self, title: str) -> None:
        if not shiboken6.isValid(self):
            return
        self._title = _clean_display_token(title)
        self.update()

    def set_author(self, author: str) -> None:
        if not shiboken6.isValid(self):
            return
        self._author = _clean_display_token(author)
        self.update()

    def set_format_badge(self, badge: str) -> None:
        if not shiboken6.isValid(self):
            return
        self._format_badge = _clean_display_token(badge).upper()
        self.update()

    def set_offline(self, offline: bool) -> None:
        if not shiboken6.isValid(self):
            return
        self._offline = bool(offline)
        self.update()

    def clear_cover(self) -> None:
        if not shiboken6.isValid(self):
            return
        self._source_pixmap = None
        self._cropped_cache = None
        self.update()

    def set_cover_pixmap(self, pm: QPixmap | QImage | None) -> bool:
        if not shiboken6.isValid(self):
            return False
        if pm is None:
            self.clear_cover()
            return False
        pix = QPixmap.fromImage(pm) if isinstance(pm, QImage) else QPixmap(pm)
        if pix.isNull() or pix.width() <= 1 or pix.height() <= 1:
            self.clear_cover()
            return False
        self._source_pixmap = pix
        self._cropped_cache = None
        self.update()
        return True

    def set_cover_path(self, path: Path | str | None) -> bool:
        if not shiboken6.isValid(self):
            return False
        raw = str(path or "").strip()
        if not raw:
            self.clear_cover()
            return False
        p = Path(raw)
        try:
            exists = p.is_file()
        except OSError:
            exists = False
        if not exists:
            self.clear_cover()
            return False
        img = QImage(str(p))
        if img.isNull():
            self.clear_cover()
            return False
        return self.set_cover_pixmap(img)

    def set_cover_bytes(self, raw: bytes | bytearray | memoryview | None) -> bool:
        if not shiboken6.isValid(self):
            return False
        if not raw:
            self.clear_cover()
            return False
        data = bytes(raw)
        if len(data) < 32:
            self.clear_cover()
            return False
        img = QImage.fromData(data)
        if img.isNull():
            self.clear_cover()
            return False
        return self.set_cover_pixmap(img)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self.has_real_cover() and self._pool_ref is not None:
            pool = self._pool_ref()
            if pool is not None:
                pool.prioritize_widget(self)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def _scaled_cropped_pixmap(self, w: int, h: int) -> QPixmap | None:
        src = self._source_pixmap
        if src is None or src.isNull() or w <= 1 or h <= 1:
            return None
        dpr = max(1.0, float(self.devicePixelRatioF()))
        tw = max(1, int(round(w * dpr)))
        th = max(1, int(round(h * dpr)))
        dpr_key = int(round(dpr * 100))
        key = (tw, th, dpr_key)
        if self._cropped_cache is not None and self._cropped_cache[0] == key:
            return self._cropped_cache[1]

        raw_src = QPixmap(src)
        raw_src.setDevicePixelRatio(1.0)
        scaled = raw_src.scaled(QSize(tw, th), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        cx = max(0, (scaled.width() - tw) // 2)
        cy = max(0, (scaled.height() - th) // 2)
        cropped = scaled.copy(cx, cy, min(tw, scaled.width()), min(th, scaled.height()))
        cropped.setDevicePixelRatio(dpr)
        self._cropped_cache = (key, cropped)
        return cropped

    def _seed_bytes(self) -> bytes:
        seed_str = (self._title or "book") + "\x1f" + (self._author or "")
        return hashlib.sha256(seed_str.encode("utf-8", errors="replace")).digest()

    def _paint_hardcover_jacket(self, p: QPainter, rect: QRectF) -> None:
        seed = self._seed_bytes()
        top_rgb, bot_rgb, rule_rgb, title_rgb, author_rgb = _JACKET_PALETTES[seed[0] % len(_JACKET_PALETTES)]
        motif = seed[1] % 5

        grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        grad.setColorAt(0.0, QColor(*top_rgb))
        grad.setColorAt(1.0, QColor(*bot_rgb))
        p.fillRect(rect, grad)

        w, h = rect.width(), rect.height()
        accent_c = QColor(*rule_rgb)

        # Subtle geometric book-cover motifs (zero cyan/blue)
        p.save()
        if motif == 0:
            # Concentric orbital ellipses
            c_pen = QPen(QColor(accent_c.red(), accent_c.green(), accent_c.blue(), 46), 1.0)
            p.setPen(c_pen)
            p.setBrush(Qt.NoBrush)
            cx, cy = rect.left() + w * 0.54, rect.top() + h * 0.36
            rx, ry = w * 0.28, h * 0.13
            p.translate(cx, cy)
            p.rotate(-18.0)
            p.drawEllipse(QPointF(0.0, 0.0), rx, ry)
            p.rotate(36.0)
            p.drawEllipse(QPointF(0.0, 0.0), rx * 0.92, ry * 0.92)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(accent_c.red(), accent_c.green(), accent_c.blue(), 135))
            p.drawEllipse(QPointF(0.0, 0.0), max(2.0, w * 0.032), max(2.0, w * 0.032))
        elif motif == 1:
            # Warm horizon dune curve + celestial disc
            p.setPen(Qt.NoPen)
            disc_c = QColor(accent_c.red(), accent_c.green(), accent_c.blue(), 110)
            p.setBrush(disc_c)
            r_disc = max(5.0, min(w, h) * 0.11)
            p.drawEllipse(QPointF(rect.left() + w * 0.60, rect.top() + h * 0.30), r_disc, r_disc)
            horizon = QPainterPath()
            y_mid = rect.top() + h * 0.56
            horizon.moveTo(rect.left(), y_mid)
            horizon.quadTo(rect.left() + w * 0.48, y_mid - h * 0.08, rect.right(), y_mid + h * 0.03)
            horizon.lineTo(rect.right(), rect.bottom())
            horizon.lineTo(rect.left(), rect.bottom())
            horizon.closeSubpath()
            p.setBrush(QColor(accent_c.red(), accent_c.green(), accent_c.blue(), 26))
            p.drawPath(horizon)
        elif motif == 2:
            # Editorial inset double frame
            inset = max(6.0, min(w, h) * 0.09)
            inner = rect.adjusted(inset + 3.0, inset, -inset, -inset)
            if inner.width() > 12.0 and inner.height() > 16.0:
                p.setPen(QPen(QColor(accent_c.red(), accent_c.green(), accent_c.blue(), 44), 0.9))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(inner, 3.0, 3.0)
                emblem_r = max(4.0, min(w, h) * 0.12)
                p.drawEllipse(QPointF(inner.center().x(), rect.top() + h * 0.34), emblem_r, emblem_r)
        elif motif == 3:
            # Classical stitched binding + subtle right title cartouche line
            stitch_x = rect.left() + max(9.0, w * 0.13)
            p.setPen(QPen(QColor(accent_c.red(), accent_c.green(), accent_c.blue(), 48), 0.9))
            p.drawLine(QPointF(stitch_x, rect.top() + 6.0), QPointF(stitch_x, rect.bottom() - 6.0))
            for frac in (0.20, 0.40, 0.60, 0.80):
                yy = rect.top() + h * frac
                p.drawLine(QPointF(rect.left() + 2.0, yy), QPointF(stitch_x, yy))
        else:
            # Architectural grid lines
            p.setPen(QPen(QColor(accent_c.red(), accent_c.green(), accent_c.blue(), 34), 0.8))
            for frac in (0.28, 0.50):
                yy = rect.top() + h * frac
                p.drawLine(QPointF(rect.left() + 8.0, yy), QPointF(rect.right() - 8.0, yy))
            vx = rect.left() + w * 0.24
            p.drawLine(QPointF(vx, rect.top() + 8.0), QPointF(vx, rect.bottom() - 8.0))
        p.restore()

        # Typography: wrapped book title & primary author
        if w < 38.0 or h < 48.0:
            return

        has_top_pills = bool(self._format_badge or self._offline) and w >= 56.0
        top_pad = (24.0 if h >= 92.0 else 17.0) if has_top_pills else max(8.0, h * 0.12)
        left_pad = max(9.0, w * 0.13)
        right_pad = max(6.0, w * 0.09)
        bot_pad = max(7.0, h * 0.08)

        # Scale font smoothly with cover width
        title_px = max(9, min(15, int(round(w * 0.135))))
        author_px = max(8, min(11, int(round(w * 0.095))))

        title_font = QFont(self.font())
        title_font.setPixelSize(title_px)
        title_font.setWeight(QFont.Weight.DemiBold)

        author_font = QFont(self.font())
        author_font.setPixelSize(author_px)
        author_font.setWeight(QFont.Weight.Normal)

        author_fm = QFontMetrics(author_font)
        show_author = bool(self._author) and h >= 76.0 and w >= 56.0
        author_h = (author_fm.height() + 4.0) if show_author else 0.0

        # Editorial rule above author / below title
        avail_w = max(16.0, w - left_pad - right_pad)
        title_top = rect.top() + (h * 0.44 if h >= 115.0 and has_top_pills else top_pad + 2.0)
        title_bottom = rect.bottom() - bot_pad - author_h - 4.0
        if title_bottom - title_top < title_px * 1.6:
            title_top = rect.top() + top_pad

        title_rect = QRectF(rect.left() + left_pad, title_top, avail_w, max(title_px + 4.0, title_bottom - title_top))
        display_title = self._title or "未命名"
        t_fm = QFontMetrics(title_font)
        max_lines = max(1, min(3, int(title_rect.height() // max(1, t_fm.lineSpacing()))))
        wrapped_lines = self._wrap_cover_title(display_title, t_fm, int(avail_w), max_lines)

        p.setFont(title_font)
        p.setPen(QColor(*title_rgb))
        opt = QTextOption(Qt.AlignLeft | Qt.AlignBottom if h >= 104.0 else Qt.AlignLeft | Qt.AlignVCenter)
        opt.setWrapMode(QTextOption.NoWrap)
        p.drawText(title_rect, "\n".join(wrapped_lines), opt)

        if show_author:
            rule_y = rect.bottom() - bot_pad - author_h
            p.setPen(QPen(QColor(accent_c.red(), accent_c.green(), accent_c.blue(), 80), 0.9))
            p.drawLine(
                QPointF(rect.left() + left_pad, rule_y),
                QPointF(rect.left() + left_pad + min(avail_w * 0.55, 36.0), rule_y),
            )
            p.setFont(author_font)
            p.setPen(QColor(*author_rgb))
            elided_author = author_fm.elidedText(self._author, Qt.ElideRight, int(avail_w))
            author_rect = QRectF(
                rect.left() + left_pad,
                rect.bottom() - bot_pad - author_fm.height(),
                avail_w,
                float(author_fm.height() + 2),
            )
            p.drawText(author_rect, Qt.AlignLeft | Qt.AlignVCenter, elided_author)

    @staticmethod
    def _wrap_cover_title(text: str, fm: QFontMetrics, max_px: int, max_lines: int) -> list[str]:
        cleaned = str(text or "").strip()
        if not cleaned or max_px <= 8 or max_lines <= 1:
            return [fm.elidedText(cleaned, Qt.ElideRight, max(8, max_px))]
        lines: list[str] = []
        buf = ""
        idx = 0
        n = len(cleaned)
        while idx < n:
            ch = cleaned[idx]
            candidate = buf + ch
            if buf and fm.horizontalAdvance(candidate) > max_px:
                if len(lines) + 1 >= max_lines:
                    lines.append(fm.elidedText(buf + cleaned[idx:], Qt.ElideRight, max_px))
                    return lines
                lines.append(buf)
                buf = ch.lstrip()
            else:
                buf = candidate
            idx += 1
        if buf:
            lines.append(buf)
        return lines[:max_lines]

    def _paint_spine_and_badges(self, p: QPainter, rect: QRectF) -> None:
        w, h = rect.width(), rect.height()
        # Left book-spine highlight & subtle hardcover groove
        spine_w = min(10.0, max(5.0, w * 0.11))
        spine_grad = QLinearGradient(rect.left(), rect.top(), rect.left() + spine_w, rect.top())
        spine_grad.setColorAt(0.0, QColor(255, 255, 255, 42))
        spine_grad.setColorAt(0.28, QColor(255, 255, 255, 14))
        spine_grad.setColorAt(0.62, QColor(0, 0, 0, 82))
        spine_grad.setColorAt(0.82, QColor(255, 255, 255, 22))
        spine_grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(QRectF(rect.left(), rect.top(), spine_w, h), spine_grad)

        # Top subtle specular rim
        top_hi = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.top() + 10.0)
        top_hi.setColorAt(0.0, QColor(255, 255, 255, 24))
        top_hi.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(QRectF(rect.left(), rect.top(), w, min(10.0, h)), top_hi)

        if w < 54.0 or h < 64.0:
            return

        pill_font = QFont(self.font())
        pill_font.setPixelSize(9 if w < 90.0 else 10)
        pill_font.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetrics(pill_font)
        p.setFont(pill_font)
        pill_h = float(max(15, fm.height() + 3))
        pad_y = 5.0

        toks = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        left_edge = rect.left() + 6.0
        if self._format_badge:
            txt = self._format_badge[:6]
            pw = min(w - 12.0, float(fm.horizontalAdvance(txt) + 10))
            pr = QRectF(left_edge, rect.top() + pad_y, pw, pill_h)
            fmt_bg = QColor(toks["card2"])
            fmt_bg.setAlpha(248)
            fmt_border = QColor(toks["border_strong"])
            fmt_border.setAlpha(185)
            p.setPen(QPen(fmt_border, 0.85))
            p.setBrush(fmt_bg)
            p.drawRoundedRect(pr, 4.0, 4.0)
            p.setPen(QColor(toks["text"]))
            p.drawText(pr, Qt.AlignCenter, txt)
            left_edge = pr.right() + 4.0

        if self._offline and w >= 70.0:
            off_txt = "已离线"
            ow = float(fm.horizontalAdvance(off_txt) + 10)
            ox = rect.right() - 5.0 - ow
            if ox >= left_edge - 1.0:
                or_rect = QRectF(ox, rect.top() + pad_y, ow, pill_h)
                off_bg_solid = QColor(toks["ok_bg"])
                off_fg = QColor(toks["ok"])
                if _wcag_contrast(off_fg, off_bg_solid) < 4.5:
                    off_fg = QColor(toks["text"])
                off_bg = QColor(off_bg_solid)
                off_bg.setAlpha(250)
                off_border = QColor(off_fg.red(), off_fg.green(), off_fg.blue(), 110)
                p.setPen(QPen(off_border, 0.85))
                p.setBrush(off_bg)
                p.drawRoundedRect(or_rect, 4.0, 4.0)
                p.setPen(off_fg)
                p.drawText(or_rect, Qt.AlignCenter, off_txt)

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = self.width(), self.height()
        if w <= 2 or h <= 2:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        rect = QRectF(0.5, 0.5, float(w) - 1.0, float(h) - 1.0)
        clip = QPainterPath()
        clip.addRoundedRect(rect, self._radius, self._radius)

        p.save()
        p.setClipPath(clip)
        cropped = self._scaled_cropped_pixmap(w, h)
        if cropped is not None and not cropped.isNull():
            p.drawPixmap(0, 0, cropped)
        else:
            self._paint_hardcover_jacket(p, QRectF(0.0, 0.0, float(w), float(h)))
        self._paint_spine_and_badges(p, QRectF(0.0, 0.0, float(w), float(h)))
        p.restore()

        # Crisp 1px outer border synced with active Studio theme
        toks = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        border_color = QColor(toks["border_strong"])
        border_color.setAlpha(155 if studio_theme.is_dark else 135)
        p.setPen(QPen(border_color, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, self._radius, self._radius)
        p.end()


def _invoke_resolve_and_cache_cover(
    meta: BookMetadata,
    *,
    referer: str = "",
    fallback_cover_finder: Callable[..., Any] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> Path | None:
    """Invoke core resolve_and_cache_cover off the GUI thread with signature adaptation."""
    try:
        from ...core.ebook_stream_reader import resolve_and_cache_cover
    except ImportError:
        return None

    sig = inspect.signature(resolve_and_cache_cover)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    candidate_kwargs: dict[str, Any] = {
        "referer": referer,
        "fallback_cover_finder": fallback_cover_finder,
        "cancel": cancel,
    }
    filtered_kwargs = (
        candidate_kwargs
        if accepts_var_kw
        else {k: v for k, v in candidate_kwargs.items() if k in params and v is not None}
    )
    res = resolve_and_cache_cover(meta, **filtered_kwargs)
    if res is None:
        return None
    path = Path(res)
    try:
        return path if path.is_file() else None
    except OSError:
        return None


class AsyncCoverPool(QObject):
    """Shared bounded async cover loader fetching & caching covers via resolve_and_cache_cover."""

    cover_loaded = Signal(str, str)
    _MAX_FAILED_KEYS: int = 512
    _FAILED_KEY_TTL_SEC: float = 60.0

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        max_workers: int = 4,
        max_cache_entries: int = 160,
        max_failed_keys: int = _MAX_FAILED_KEYS,
        failed_ttl_sec: float = _FAILED_KEY_TTL_SEC,
    ) -> None:
        super().__init__(parent)
        self._max_workers = max(1, int(max_workers))
        self._max_cache_entries = max(16, int(max_cache_entries))
        self._max_failed_keys = max(1, int(max_failed_keys))
        self._failed_ttl_sec = max(0.0, float(failed_ttl_sec))
        self._pixmap_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._path_cache: dict[str, str] = {}
        self._failed_keys: OrderedDict[str, float] = OrderedDict()
        self._subscribers: dict[str, list[weakref.ReferenceType[EbookCoverWidget]]] = {}
        self._pending_payloads: dict[str, tuple[BookMetadata, str, Any, Any, str]] = {}
        self._queue: deque[str] = deque()
        self._inflight: dict[str, FnWorker] = {}
        self._shut = False
        inflight_ref = self._inflight

        def _cleanup_on_destroy(*_args, _inflight=inflight_ref) -> None:
            for worker in list(_inflight.values()):
                worker.cancel()
                disconnect_all(worker.done)
                release(worker)
            _inflight.clear()

        self.destroyed.connect(_cleanup_on_destroy)

    @staticmethod
    def compute_key(item: dict[str, Any] | Any) -> str:
        norm = normalize_book_card_dict(item)
        raw = "\x1f".join(
            (
                str(norm.get("book_id") or ""),
                str(norm.get("cover_path") or ""),
                str(norm.get("cover_url") or ""),
                str(norm.get("title") or ""),
                str(norm.get("author") or ""),
            )
        )
        return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]

    def _remember_pixmap(self, key: str, pix: QPixmap, path_str: str = "") -> None:
        if pix.isNull():
            return
        self._pixmap_cache[key] = pix
        self._pixmap_cache.move_to_end(key)
        if path_str:
            self._path_cache[key] = path_str
        while len(self._pixmap_cache) > self._max_cache_entries:
            old_k, _ = self._pixmap_cache.popitem(last=False)
            self._path_cache.pop(old_k, None)

    def _is_failed_key_active(self, key: str) -> bool:
        failed_at = self._failed_keys.get(key)
        if failed_at is None:
            return False
        if (time.monotonic() - float(failed_at)) >= self._failed_ttl_sec:
            self._failed_keys.pop(key, None)
            return False
        return True

    def _record_failed_key(self, key: str) -> None:
        if not key or self._shut:
            return
        self._failed_keys[key] = time.monotonic()
        self._failed_keys.move_to_end(key)
        max_failed = max(1, int(self._max_failed_keys))
        while len(self._failed_keys) > max_failed:
            self._failed_keys.popitem(last=False)

    def get_cached_pixmap(self, key: str) -> QPixmap | None:
        pix = self._pixmap_cache.get(key)
        if pix is not None and not pix.isNull():
            self._pixmap_cache.move_to_end(key)
            return pix
        return None

    def bind_widget(
        self,
        widget: EbookCoverWidget,
        item: dict[str, Any] | Any,
        *,
        fallback_cover_finder: Callable[..., Any] | None = None,
        store: Any | None = None,
    ) -> str:
        """Bind widget metadata and schedule non-blocking cover resolution if needed."""
        if widget is None or not shiboken6.isValid(widget):
            return ""
        norm = normalize_book_card_dict(item)
        widget.set_book_meta(
            norm["title"],
            norm["author"],
            format_badge=norm["format_badge"],
            offline=norm["offline"],
        )
        key = self.compute_key(norm)
        widget.set_cover_key(key, self)

        cached = self.get_cached_pixmap(key)
        if cached is not None:
            widget.set_cover_pixmap(cached)
            return key

        # Fast path 1: existing local cover file
        cover_path = norm.get("cover_path") or ""
        if cover_path and widget.set_cover_path(cover_path):
            if widget._source_pixmap is not None:
                self._remember_pixmap(key, widget._source_pixmap, cover_path)
            return key

        # Fast path 2: inline cover bytes already in memory
        cover_bytes = norm.get("cover_bytes") or b""
        if cover_bytes and widget.set_cover_bytes(cover_bytes):
            if widget._source_pixmap is not None:
                self._remember_pixmap(key, widget._source_pixmap)
            # Still allow background caching to disk if cover_path wasn't saved yet
            if not norm.get("book_id"):
                return key

        if not cover_bytes:
            widget.clear_cover()

        has_remote_or_bytes = bool(norm.get("cover_url") or cover_bytes or fallback_cover_finder is not None)
        if self._shut or not has_remote_or_bytes or self._is_failed_key_active(key):
            return key

        # Subscribe widget via weakref, pruning any deleted C++ wrappers
        refs: list[weakref.ReferenceType[EbookCoverWidget]] = []
        for r in self._subscribers.get(key, ()):
            w = r()
            if w is not None and shiboken6.isValid(w) and w is not widget:
                refs.append(r)
        refs.append(weakref.ref(widget))
        self._subscribers[key] = refs

        meta = _to_book_metadata(norm)
        referer = str(norm.get("book_url") or norm.get("source_url") or "")
        book_id = str(norm.get("book_id") or "")
        self._pending_payloads[key] = (meta, referer, fallback_cover_finder, store, book_id)

        if key not in self._inflight:
            if key in self._queue:
                if widget.isVisible():
                    self._queue.remove(key)
                    self._queue.appendleft(key)
            else:
                if widget.isVisible():
                    self._queue.appendleft(key)
                else:
                    self._queue.append(key)
        self._pump()
        return key

    request_cover = bind_widget

    def prioritize_widget(self, widget: EbookCoverWidget) -> None:
        if self._shut or widget is None or not shiboken6.isValid(widget):
            return
        key = widget.cover_key
        if not key or key in self._inflight or key not in self._pending_payloads:
            return
        live_refs = [
            r
            for r in self._subscribers.get(key, ())
            if (w := r()) is not None and shiboken6.isValid(w)
        ]
        if not live_refs:
            self._subscribers.pop(key, None)
            self._pending_payloads.pop(key, None)
            if key in self._queue:
                self._queue.remove(key)
            return
        self._subscribers[key] = live_refs
        if key in self._queue:
            self._queue.remove(key)
        self._queue.appendleft(key)
        self._pump()

    def _pump(self) -> None:
        if self._shut or not shiboken6.isValid(self):
            return
        while len(self._inflight) < self._max_workers and self._queue:
            key = self._queue.popleft()
            payload = self._pending_payloads.get(key)
            if payload is None:
                continue
            # Skip keys whose widgets were garbage-collected or C++-deleted via deleteLater()
            live_refs = [
                r
                for r in self._subscribers.get(key, ())
                if (w := r()) is not None and shiboken6.isValid(w)
            ]
            if not live_refs:
                self._subscribers.pop(key, None)
                self._pending_payloads.pop(key, None)
                continue
            self._subscribers[key] = live_refs

            meta, referer, finder, _store, _book_id = payload

            def _job(stop: Callable[[], bool], m=meta, ref=referer, fn=finder):
                if stop():
                    return None
                path = _invoke_resolve_and_cache_cover(
                    m,
                    referer=ref,
                    fallback_cover_finder=fn,
                    cancel=stop,
                )
                if path is None or stop():
                    return None
                img = QImage(str(path))
                if img.isNull():
                    return None
                return (str(path), img)

            worker = FnWorker(_job, parent=None, abandon=True)
            self._inflight[key] = worker
            QObject.connect(
                worker,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda res, err, k=key, w=worker: self._on_worker_done(k, w, res, err),
                Qt.QueuedConnection,
            )
            worker.start()

    def _on_worker_done(self, key: str, worker: FnWorker, result: Any, error: Any) -> None:
        release(worker)
        disconnect_all(worker.done)
        if not shiboken6.isValid(self):
            return
        if self._inflight.get(key) is worker:
            self._inflight.pop(key, None)
        payload = self._pending_payloads.pop(key, None)
        refs = self._subscribers.pop(key, [])

        if not self._shut and error is None and isinstance(result, tuple) and len(result) == 2:
            path_str, img = result
            pix = QPixmap.fromImage(img) if isinstance(img, QImage) else QPixmap()
            if not pix.isNull():
                self._failed_keys.pop(key, None)
                self._remember_pixmap(key, pix, path_str)
                if payload is not None:
                    _meta, _ref, _finder, store, book_id = payload
                    if store is not None and book_id and hasattr(store, "set_book_cover_path"):
                        try:
                            store.set_book_cover_path(book_id, path_str)
                        except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError) as exc:
                            _log.debug("set_book_cover_path skipped: %s", exc)
                for ref in refs:
                    w = ref()
                    if w is not None and shiboken6.isValid(w) and w.cover_key == key:
                        w.set_cover_pixmap(pix)
                self.cover_loaded.emit(key, path_str)
            else:
                self._record_failed_key(key)
        elif not self._shut and (error is not None or result is None):
            self._record_failed_key(key)

        self._pump()

    def clear_failures(self) -> None:
        self._failed_keys.clear()

    def cancel_all(self) -> None:
        self._queue.clear()
        self._pending_payloads.clear()
        self._subscribers.clear()
        for worker in list(self._inflight.values()):
            worker.cancel()
            disconnect_all(worker.done)
            release(worker)
        self._inflight.clear()

    def shutdown(self) -> None:
        self._shut = True
        self.cancel_all()
        self._failed_keys.clear()


_SHARED_COVER_POOL: AsyncCoverPool | None = None


def shared_cover_pool() -> AsyncCoverPool:
    """Return the shared GUI-thread bounded AsyncCoverPool instance."""
    global _SHARED_COVER_POOL
    if _SHARED_COVER_POOL is None or _SHARED_COVER_POOL._shut:
        _SHARED_COVER_POOL = AsyncCoverPool()
    return _SHARED_COVER_POOL


class EbookCatalogCard(QFrame):
    """Reusable book card supporting horizontal federated mode (方案 05) and vertical grid mode."""

    read_requested = Signal(dict)
    cache_requested = Signal(dict)
    export_requested = Signal(dict)
    selected = Signal(dict)

    def __init__(
        self,
        item: dict[str, Any] | Any | None = None,
        parent: QWidget | None = None,
        *,
        mode: str = "horizontal",
        cover_pool: AsyncCoverPool | None = None,
        store: Any | None = None,
    ) -> None:
        if isinstance(item, QWidget) and parent is None:
            parent = item
            item = None
        super().__init__(parent)
        self.setObjectName("studioCard")
        self.setProperty("card", True)
        self._mode = "grid" if str(mode or "").strip().lower() in {"grid", "vertical"} else "horizontal"
        self._cover_pool = cover_pool
        self._store = store
        self._selected = False
        self._item: dict[str, Any] = normalize_book_card_dict(item)
        self._console_hover = attach_console_hover(self, radius=12.0)

        self.cover_widget = EbookCoverWidget(self)
        self.title_label = QLabel(self)
        self.author_label = QLabel(self)
        self.intro_label = QLabel(self)
        self.category_badge = StatusBadge("", role="muted", parent=self)
        self.source_badge = StatusBadge("", role="muted", parent=self)
        self._chips_host = QWidget(self)
        self._chips_layout = QHBoxLayout(self._chips_host)
        self._chips_layout.setContentsMargins(0, 0, 0, 0)
        self._chips_layout.setSpacing(6)
        self._chip_widgets: list[QWidget] = []

        self.read_btn = QPushButton("在线阅读", self)
        self.read_btn.setProperty("tier", "primary")
        self.read_btn.setCursor(Qt.PointingHandCursor)
        self.read_btn.setToolTip("打开阅读器")
        self.read_btn.clicked.connect(self._emit_read)

        self.cache_btn = QPushButton("离线缓存", self)
        self.cache_btn.setProperty("pill", True)
        self.cache_btn.setCursor(Qt.PointingHandCursor)
        self.cache_btn.setToolTip("离线缓存整书")
        self.cache_btn.clicked.connect(self._emit_cache)

        self.export_btn = QPushButton("导出格式", self)
        self.export_btn.setProperty("tier", "ghost")
        self.export_btn.setCursor(Qt.PointingHandCursor)
        self.export_btn.setToolTip("转换导出格式")
        self.export_btn.clicked.connect(self._emit_export)

        self._configure_typography()
        self._rebuild_mode_layout()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._apply_item_to_views()

    def _configure_typography(self) -> None:
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setProperty("role", "strong")
        tf = QFont(self.title_label.font())
        tf.setPointSizeF(max(10.2, tf.pointSizeF() + 0.6))
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_label.setFont(tf)

        self.author_label.setTextFormat(Qt.PlainText)
        self.author_label.setProperty("role", "muted")

        self.intro_label.setTextFormat(Qt.PlainText)
        self.intro_label.setProperty("role", "muted")
        self.intro_label.setWordWrap(True)

    def _sync_icons(self) -> None:
        if not shiboken6.isValid(self):
            return
        is_grid = self._mode == "grid"
        sz = 12 if is_grid else 13
        t = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        pri_fg = _best_contrast_fg(t["accent"], t)
        self.read_btn.setIcon(studio_theme.icon("play", "accent_fg", sz, color_override=pri_fg))
        self.cache_btn.setIcon(studio_theme.icon("download", "text", sz))
        self.export_btn.setIcon(studio_theme.icon("layers", "muted", sz))
        self.update()

    def apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        t = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        pri_bg = t["accent"]
        pri_fg = _best_contrast_fg(pri_bg, t)
        pri_hover = t["accent_hover"]
        pri_hover_fg = _best_contrast_fg(pri_hover, t)
        pri_pressed = t["accent_pressed"]
        pri_pressed_fg = _best_contrast_fg(pri_pressed, t)
        border_col = t["accent"] if self._selected else t["border"]
        border_w = "1.5px" if self._selected else "1px"
        card_r = int(studio_theme.metric("card_r"))
        self.setStyleSheet(
            f"QFrame#studioCard {{ background: {t['card']}; border: {border_w} solid {border_col}; "
            f"border-radius: {card_r}px; }}"
            f" QFrame#studioCard QLabel[role=\"strong\"] {{ color: {t['text']}; background: transparent; }}"
            f" QFrame#studioCard QLabel[role=\"muted\"] {{ color: {t['muted']}; background: transparent; }}"
            f" QFrame#studioCard QPushButton[tier=\"primary\"] {{ background: {pri_bg}; color: {pri_fg}; "
            f"border: 1px solid {pri_bg}; border-radius: 8px; font-weight: 600; }}"
            f" QFrame#studioCard QPushButton[tier=\"primary\"]:hover {{ background: {pri_hover}; "
            f"color: {pri_hover_fg}; border-color: {pri_hover}; }}"
            f" QFrame#studioCard QPushButton[tier=\"primary\"]:pressed {{ background: {pri_pressed}; "
            f"color: {pri_pressed_fg}; border-color: {pri_pressed}; }}"
            f" QFrame#studioCard QPushButton[pill=\"true\"] {{ background: {t['card2']}; color: {t['text']}; "
            f"border: 1px solid {t['border_strong']}; border-radius: 13px; }}"
            f" QFrame#studioCard QPushButton[pill=\"true\"]:hover {{ background: {t['hover']}; }}"
            f" QFrame#studioCard QPushButton[tier=\"ghost\"] {{ background: transparent; color: {t['muted']}; "
            f"border: 1px solid transparent; border-radius: 8px; }}"
            f" QFrame#studioCard QPushButton[tier=\"ghost\"]:hover {{ background: {t['hover']}; color: {t['text']}; }}"
        )
        self._sync_icons()
        self.cover_widget.update()
        self.category_badge.update()
        self.source_badge.update()
        for chip in self._chip_widgets:
            if shiboken6.isValid(chip):
                chip.update()
        self._refresh_elided_labels()
        self.update()

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        normalized = "grid" if str(mode or "").strip().lower() in {"grid", "vertical"} else "horizontal"
        if normalized == self._mode:
            return
        self._mode = normalized
        self._rebuild_mode_layout()
        self._sync_icons()
        self._apply_item_to_views()

    def _clear_current_layout(self) -> None:
        old = self.layout()
        if old is None:
            return

        def _drain_layout(lay: QLayout) -> None:
            while lay.count():
                li = lay.takeAt(0)
                if li is None:
                    continue
                sub = li.layout()
                if sub is not None:
                    _drain_layout(sub)
                    if shiboken6.isValid(sub):
                        shiboken6.delete(sub)

        _drain_layout(old)
        if shiboken6.isValid(old):
            shiboken6.delete(old)

    def _rebuild_mode_layout(self) -> None:
        self._clear_current_layout()
        if self._mode == "grid":
            self.cover_widget.setFixedSize(124, 172)
            self.setMinimumWidth(176)
            self.setMaximumWidth(232)
            root = QVBoxLayout(self)
            root.setContentsMargins(12, 12, 12, 12)
            root.setSpacing(8)

            cov_row = QHBoxLayout()
            cov_row.setContentsMargins(0, 0, 0, 0)
            cov_row.addStretch(1)
            cov_row.addWidget(self.cover_widget)
            cov_row.addStretch(1)
            root.addLayout(cov_row)

            self.title_label.setWordWrap(False)
            root.addWidget(self.title_label)
            root.addWidget(self.author_label)

            badge_row = QHBoxLayout()
            badge_row.setContentsMargins(0, 0, 0, 0)
            badge_row.setSpacing(4)
            badge_row.addWidget(self.category_badge)
            badge_row.addWidget(self.source_badge)
            badge_row.addStretch(1)
            root.addLayout(badge_row)

            self.intro_label.setVisible(False)
            self._chips_host.setVisible(False)

            act_row = QHBoxLayout()
            act_row.setContentsMargins(0, 2, 0, 0)
            act_row.setSpacing(4)
            self.read_btn.setMinimumHeight(28)
            self.cache_btn.setMinimumHeight(28)
            self.export_btn.setMinimumHeight(28)
            act_row.addWidget(self.read_btn, 1)
            act_row.addWidget(self.cache_btn)
            act_row.addWidget(self.export_btn)
            root.addLayout(act_row)
        else:
            # 方案 05: Left 74x104 EbookCoverWidget + rich metadata + chips + 3 crisp buttons
            self.cover_widget.setFixedSize(74, 104)
            self.setMinimumWidth(320)
            self.setMaximumWidth(16777215)
            root = QHBoxLayout(self)
            root.setContentsMargins(14, 14, 14, 14)
            root.setSpacing(14)

            left_col = QVBoxLayout()
            left_col.setContentsMargins(0, 0, 0, 0)
            left_col.addWidget(self.cover_widget, 0, Qt.AlignTop)
            left_col.addStretch(1)
            root.addLayout(left_col)

            right_col = QVBoxLayout()
            right_col.setContentsMargins(0, 0, 0, 0)
            right_col.setSpacing(6)

            top_row = QHBoxLayout()
            top_row.setContentsMargins(0, 0, 0, 0)
            top_row.setSpacing(6)
            self.title_label.setWordWrap(False)
            top_row.addWidget(self.title_label, 1)
            top_row.addWidget(self.category_badge, 0, Qt.AlignRight | Qt.AlignVCenter)
            top_row.addWidget(self.source_badge, 0, Qt.AlignRight | Qt.AlignVCenter)
            right_col.addLayout(top_row)

            right_col.addWidget(self.author_label)
            right_col.addWidget(self.intro_label)
            self._chips_host.setVisible(True)
            right_col.addWidget(self._chips_host)
            right_col.addStretch(1)

            btn_row = QHBoxLayout()
            btn_row.setContentsMargins(0, 2, 0, 0)
            btn_row.setSpacing(8)
            self.read_btn.setMinimumHeight(30)
            self.cache_btn.setMinimumHeight(30)
            self.export_btn.setMinimumHeight(30)
            btn_row.addWidget(self.read_btn)
            btn_row.addWidget(self.cache_btn)
            btn_row.addWidget(self.export_btn)
            btn_row.addStretch(1)
            right_col.addLayout(btn_row)

            root.addLayout(right_col, 1)

    def item(self) -> dict[str, Any]:
        return dict(self._item)

    def set_item(self, item: dict[str, Any] | Any) -> None:
        self._item = normalize_book_card_dict(item)
        self._apply_item_to_views()

    def is_selected(self) -> bool:
        return self._selected

    def set_selected(self, selected: bool) -> None:
        flag = bool(selected)
        if flag == self._selected:
            return
        self._selected = flag
        self.setProperty("search_hit", flag)
        self.apply_theme()
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

    def set_offline_cached(self, cached: bool) -> None:
        self._item["offline"] = bool(cached)
        if cached:
            self._item["status"] = "offline"
        self.cover_widget.set_offline(bool(cached))
        self._rebuild_chips()

    def _rebuild_chips(self) -> None:
        if not shiboken6.isValid(self):
            return
        if self._mode == "grid":
            for w in self._chip_widgets:
                retire_child_widget(w, self._chips_layout)
            self._chip_widgets.clear()
            while self._chips_layout.count():
                self._chips_layout.takeAt(0)
            self._chips_host.setVisible(False)
            return

        chips_spec: list[tuple[str, str]] = []
        seen: set[str] = set()

        for fmt in self._item.get("formats") or ():
            label = _clean_display_token(str(fmt))
            if label and label not in seen and len(chips_spec) < 3:
                seen.add(label)
                role = "accent" if len(chips_spec) == 0 else "muted"
                chips_spec.append((label, role))

        total_ch = int(self._item.get("total_chapters") or 0)
        if total_ch > 0 and len(chips_spec) < 4:
            ch_txt = f"共 {total_ch} 章"
            if ch_txt not in seen:
                seen.add(ch_txt)
                chips_spec.append((ch_txt, "muted"))

        if self._item.get("offline"):
            if "已离线" not in seen:
                seen.add("已离线")
                chips_spec.append(("已离线", "ok"))

        prog = float(self._item.get("progress_pct") or 0.0)
        if prog > 0.4:
            prog_txt = f"已读 {int(round(prog))}%"
            chips_spec.append((prog_txt, "accent"))

        target_specs = chips_spec[:5]
        live_existing = [w for w in self._chip_widgets if isinstance(w, StatusBadge) and shiboken6.isValid(w)]
        while self._chips_layout.count():
            self._chips_layout.takeAt(0)

        new_widgets: list[QWidget] = []
        for idx, (text, role) in enumerate(target_specs):
            if idx < len(live_existing):
                badge = live_existing[idx]
                badge.set_badge(text, role)
                if badge.isHidden():
                    badge.show()
            else:
                badge = StatusBadge(text, role=role, parent=self._chips_host)
            self._chips_layout.addWidget(badge)
            new_widgets.append(badge)

        for surplus in live_existing[len(target_specs) :]:
            retire_child_widget(surplus)

        self._chip_widgets = new_widgets
        self._chips_layout.addStretch(1)
        self._chips_host.setVisible(bool(self._chip_widgets))

    def _refresh_elided_labels(self) -> None:
        if not hasattr(self, "_item") or not self._item:
            return
        title = self._item["title"]
        author = self._item["author"]
        pub_year = _clean_display_token(str(self._item.get("pub_year") or ""))
        lang = _clean_display_token(str(self._item.get("language") or ""))
        meta_parts = [author]
        if pub_year:
            meta_parts.append(pub_year)
        if lang and lang.lower() not in {"zh", "zh-cn"}:
            meta_parts.append(lang.upper())
        elif lang:
            meta_parts.append("中文")

        if self._mode == "grid":
            avail_w = max(140, self.width() - 28) if self.width() > 120 else 152
            max_title_px = avail_w
            max_intro_px = avail_w
        else:
            avail_right = max(220, self.width() - 130) if self.width() > 260 else 360
            max_title_px = max(180, avail_right - 120) if self.width() > 360 else 340
            max_intro_px = max(240, avail_right) if self.width() > 360 else 460

        t_fm = self.title_label.fontMetrics()
        self.title_label.setText(t_fm.elidedText(title, Qt.ElideRight, max_title_px))

        a_fm = self.author_label.fontMetrics()
        meta_line = " · ".join(p for p in meta_parts if p)
        self.author_label.setText(a_fm.elidedText(meta_line, Qt.ElideRight, max_title_px))

        intro = self._item.get("intro") or ""
        if intro and self._mode != "grid":
            i_fm = self.intro_label.fontMetrics()
            self.intro_label.setText(i_fm.elidedText(intro, Qt.ElideRight, max_intro_px))
            self.intro_label.setVisible(True)
        else:
            self.intro_label.setText("")
            self.intro_label.setVisible(False)

    def _apply_item_to_views(self) -> None:
        self._refresh_elided_labels()

        cat = self._item.get("category") or ""
        if cat:
            self.category_badge.set_badge(cat, "muted")
            self.category_badge.setVisible(True)
        else:
            self.category_badge.setVisible(False)

        src = self._item.get("source_name") or ""
        if src:
            self.source_badge.set_badge(src, "muted")
            self.source_badge.setVisible(True)
        else:
            self.source_badge.setVisible(False)

        self._rebuild_chips()

        pool = self._cover_pool if self._cover_pool is not None else shared_cover_pool()
        pool.bind_widget(self.cover_widget, self._item, store=self._store)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._refresh_elided_labels()

    def _emit_read(self) -> None:
        self.selected.emit(dict(self._item))
        self.read_requested.emit(dict(self._item))

    def _emit_cache(self) -> None:
        self.selected.emit(dict(self._item))
        self.cache_requested.emit(dict(self._item))

    def _emit_export(self) -> None:
        self.selected.emit(dict(self._item))
        self.export_requested.emit(dict(self._item))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.selected.emit(dict(self._item))
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._emit_read()
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        w, h = float(self.width()), float(self.height())
        if w < 40.0 or h < 24.0:
            return
        ch = getattr(self, "_console_hover", None)
        has_hover_fx = ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused)
        if not studio_theme.is_dark and not has_hover_fx:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if studio_theme.is_dark:
            hi_g = QLinearGradient(16.0, 0.0, w - 16.0, 0.0)
            hi_g.setColorAt(0.0, QColor(255, 255, 255, 0))
            hi_g.setColorAt(0.5, QColor(255, 255, 255, 18))
            hi_g.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setPen(QPen(hi_g, 1.0))
            p.drawLine(QPointF(14.0, 1.0), QPointF(w - 14.0, 1.0))
        if has_hover_fx:
            card_r = float(studio_theme.metric("card_r"))
            ch.paint(p, QRectF(0.0, 0.0, w, h), radius=card_r)
        p.end()


def ebook_slider_stylesheet() -> str:
    """Return 4-theme dynamic stylesheet for ebook click-to-jump horizontal sliders (zero hardcoded hex)."""
    t = resolved_tokens(studio_theme.name, studio_theme.accent_key)
    handle_bg = _best_contrast_fg(t["accent"], t)
    return (
        f"QSlider#ebookProgressSlider {{ background: transparent; }}"
        f"QSlider#ebookProgressSlider::groove:horizontal {{"
        f"  height: 4px; background: {t['track']}; border-radius: 2px;"
        f"}}"
        f"QSlider#ebookProgressSlider::sub-page:horizontal {{"
        f"  height: 4px; background: {t['accent']}; border-radius: 2px;"
        f"}}"
        f"QSlider#ebookProgressSlider::handle:horizontal {{"
        f"  width: 12px; height: 12px; margin: -4px 0; border-radius: 6px;"
        f"  background: {handle_bg}; border: 2px solid {t['accent']};"
        f"}}"
    )


class EbookProgressSlider(ClickJumpSlider):
    """4-theme click-to-jump + wheel fine-step horizontal progress/page slider for ebook views."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Horizontal, parent)
        self.setObjectName("ebookProgressSlider")
        self.setFixedHeight(22)
        self.setSingleStep(1)
        self.setPageStep(10)
        self.setToolTip("拖动或点击跳转阅读进度")
        self.setAccessibleName("阅读进度滑块")
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        self.setStyleSheet(ebook_slider_stylesheet())
        self.update()


__all__ = [
    "AsyncCoverPool",
    "ClickJumpSlider",
    "EbookCatalogCard",
    "EbookCoverWidget",
    "EbookProgressSlider",
    "ebook_slider_stylesheet",
    "install_click_jump_behavior",
    "is_qt_valid",
    "normalize_book_card_dict",
    "retire_child_widget",
    "shared_cover_pool",
]

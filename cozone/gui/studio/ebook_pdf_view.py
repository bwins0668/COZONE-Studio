"""原生 PDFium 矢量精读 + 暗夜护眼反色 + 流式纯文本重排双视图阅读器（方案 09）。"""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable
import errno
import os
from pathlib import Path
import re
import time

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QEvent,
    QIODevice,
    QMetaMethod,
    QModelIndex,
    QObject,
    QPoint,
    QRectF,
    QSize,
    Qt,
    QTimer,
    SIGNAL,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QIcon,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QTextEdit,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

try:
    from PySide6.QtPdf import QPdfBookmarkModel, QPdfDocument, QPdfSearchModel

    HAS_QTPDF = True
except ImportError:  # pragma: no cover - minimal environment without QtPdf
    QPdfBookmarkModel = None  # type: ignore[assignment]
    QPdfDocument = None  # type: ignore[assignment]
    QPdfSearchModel = None  # type: ignore[assignment]
    HAS_QTPDF = False

from ...core import settings as _settings
from ...core.ebook_pdf_exporter import (
    ExportWriteError,
    atomic_write_export_bytes,
    validate_utf8_text_file,
)
from ..qthreads import FnWorker, disconnect_all, release
from .ebook_widgets import (
    _ensure_min_contrast,
    _srgb_luminance as _srgb_luminance,
    _wcag_contrast as _wcag_contrast,
    contrast_ratio,
    is_qt_valid as _qt_valid,
)
from .motion import LoadingPulseBar, ShimmerSkeleton
from .theme import DARK_THEMES, STUDIO_THEMES, TOKENS, mono_font, resolved_tokens, studio_theme
from .widgets import PillSegment, StatusBadge, _bind_theme_changed

try:
    from .ebook_page_curl import (
        DEFAULT_PAGE_TURN_STYLE,
        PAGE_TURN_STYLES,
        PageCurlOverlay,
        normalize_page_turn_style,
    )
except ImportError:
    PAGE_TURN_STYLES: tuple[tuple[str, str], ...] = (
        ("curl", "仿真翻页"),
        ("slide", "平滑滑动"),
        ("none", "无动画"),
    )
    DEFAULT_PAGE_TURN_STYLE = "curl"

    def normalize_page_turn_style(raw: str | None) -> str:
        val = str(raw or "").strip().lower()
        if val in ("curl", "slide", "none"):
            return val
        return DEFAULT_PAGE_TURN_STYLE

    class PageCurlOverlay(QWidget):  # type: ignore[no-redef]
        """Minimal no-op fallback overlay used before ``ebook_page_curl`` is merged."""

        turn_finished = Signal()

        def __init__(self, parent: QWidget | None = None):
            super().__init__(parent)
            self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self._is_active: bool = False
            self._progress: float = 0.0
            self._style_mode: str = DEFAULT_PAGE_TURN_STYLE
            self._before_pm: QPixmap | None = None
            self._after_pm: QPixmap | None = None
            self.hide()

        @property
        def is_active(self) -> bool:
            return self._is_active

        @property
        def progress(self) -> float:
            return self._progress

        @property
        def style_mode(self) -> str:
            return self._style_mode

        def start_turn(
            self,
            before_pm,
            after_pm,
            book_rect,
            *,
            direction: int = 1,
            style: str = DEFAULT_PAGE_TURN_STYLE,
            is_dual_spread: bool = True,
            touch_y_ratio: float = 0.78,
            paper_bg: str = "",
            paper_border: str = "",
            is_dark_paper: bool = False,
            duration_ms: int = 280,
        ) -> bool:
            _ = (
                before_pm,
                after_pm,
                book_rect,
                direction,
                is_dual_spread,
                touch_y_ratio,
                paper_bg,
                paper_border,
                is_dark_paper,
                duration_ms,
            )
            norm = normalize_page_turn_style(style)
            self._style_mode = norm
            if norm == "none":
                self.finish_immediately()
                return False
            self._progress = 1.0
            self._is_active = False
            self.hide()
            self.turn_finished.emit()
            return True

        def begin_drag(
            self,
            before_pm,
            after_pm,
            book_rect,
            *,
            direction: int = 1,
            is_dual_spread: bool = True,
            touch_y_ratio: float = 0.78,
            paper_bg: str = "",
            paper_border: str = "",
            is_dark_paper: bool = False,
        ) -> None:
            _ = (
                book_rect,
                direction,
                is_dual_spread,
                touch_y_ratio,
                paper_bg,
                paper_border,
                is_dark_paper,
            )
            self._before_pm = before_pm
            self._after_pm = after_pm
            self._is_active = True
            self._progress = 0.0

        def update_drag(self, progress: float, touch_y_ratio: float = 0.78) -> None:
            _ = touch_y_ratio
            self._progress = max(0.0, min(1.0, float(progress)))

        def end_drag(self, commit: bool, *, on_revert=None) -> None:
            self._is_active = False
            self._progress = 1.0 if commit else 0.0
            self._before_pm = None
            self._after_pm = None
            self.hide()
            if not commit and callable(on_revert):
                on_revert()
            self.turn_finished.emit()

        def finish_immediately(self) -> None:
            was_active = self._is_active
            self._is_active = False
            self._progress = 0.0
            self._before_pm = None
            self._after_pm = None
            self.hide()
            if was_active:
                self.turn_finished.emit()

        def render_frame_image(self, progress: float | None = None) -> QImage:
            _ = progress
            img = QImage(max(1, self.width()), max(1, self.height()), QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(Qt.transparent)
            return img

PDF_CACHE_BUDGET_BYTES = 128 * 1024 * 1024  # 128 MB LRU pixmap cache
_MAX_PAGE_TEXT_CACHE_PAGES = 128
PROGRESS_DEBOUNCE_MS = 800
LEFT_DOCK_WIDTH = 190
MIN_ZOOM = 0.40
MAX_ZOOM = 3.50
LARGE_PDF_PAGE_THRESHOLD = 16
LARGE_PDF_BYTES_THRESHOLD = 2 * 1024 * 1024
HIGH_ZOOM_LOADING_THRESHOLD = 1.75


def _format_file_size(num_bytes: int) -> str:
    val = max(0, int(num_bytes or 0))
    if val < 1024:
        return f"{val} B"
    if val < 1024 * 1024:
        return f"{val / 1024.0:.1f} KB"
    return f"{val / (1024.0 * 1024.0):.1f} MB"


def pdf_reader_palette(theme_key: str | None = None, accent_key: str | None = None) -> dict[str, str]:
    """Resolve dynamic PDF reader chrome and companion-pane color roles for a theme."""
    th = theme_key if theme_key in STUDIO_THEMES else studio_theme.name
    if th not in TOKENS:
        th = "obsidian"
    acc = accent_key if accent_key is not None else studio_theme.accent_key
    t = resolved_tokens(th, acc)
    is_dark = th in DARK_THEMES

    chrome_bg = t["surface"]
    chrome_text = t["text"]
    chrome_muted = _ensure_min_contrast(t["muted"], chrome_bg, chrome_text)

    dock_bg = t["surface"]
    dock_text = t["text"]
    dock_muted = _ensure_min_contrast(t["muted"], dock_bg, dock_text)

    sel_bg = t["sel"]
    sel_text = _ensure_min_contrast(t["text"], sel_bg, t["accent_fg"])
    hover_text = _ensure_min_contrast(t["text"], t["hover"], chrome_text)

    input_bg = t["input"]
    input_text = _ensure_min_contrast(t["text"], input_bg, chrome_text)
    seg_muted = _ensure_min_contrast(t["muted"], input_bg, input_text)
    seg_active_bg = t["card2"] if is_dark else t["card"]
    seg_active_text = _ensure_min_contrast(t["text"], seg_active_bg, chrome_text)

    reflow_bg = t["card"]
    reflow_text = _ensure_min_contrast(t["text"], reflow_bg, chrome_text)
    reflow_muted = _ensure_min_contrast(t["muted"], reflow_bg, reflow_text)

    loading_bg = t["card"]
    loading_text = _ensure_min_contrast(t["text"], loading_bg, chrome_text)
    loading_muted = _ensure_min_contrast(t["muted"], loading_bg, loading_text)

    canvas_bg = t["bg"] if is_dark else t["card2"]
    canvas_hint = _ensure_min_contrast(t["muted"], canvas_bg, t["text"])

    pri_bg = t["text"]
    pri_fg = t["bg"] if contrast_ratio(t["bg"], pri_bg) >= 4.5 else t["accent_fg"]
    pri_hover = t["muted"] if is_dark else t["accent_hover"]
    if contrast_ratio(pri_fg, pri_hover) < 4.5:
        pri_hover = pri_bg

    return {
        "theme": th,
        "is_dark": "1" if is_dark else "0",
        "chrome_bg": chrome_bg,
        "chrome_text": chrome_text,
        "chrome_muted": chrome_muted,
        "border": t["border"],
        "border_strong": t["border_strong"],
        "divider": t["divider"],
        "dock_bg": dock_bg,
        "dock_text": dock_text,
        "dock_muted": dock_muted,
        "hover_bg": t["hover"],
        "hover_text": hover_text,
        "pressed_bg": t["pressed"],
        "sel_bg": sel_bg,
        "sel_text": sel_text,
        "accent": t["accent"],
        "accent_fg": t["accent_fg"],
        "pri_bg": pri_bg,
        "pri_fg": pri_fg,
        "pri_hover": pri_hover,
        "disabled_fg": t["disabled"],
        "track": t["track"],
        "input_bg": input_bg,
        "input_text": input_text,
        "seg_muted": seg_muted,
        "seg_active_bg": seg_active_bg,
        "seg_active_text": seg_active_text,
        "status_bg": t["surface"],
        "reflow_bg": reflow_bg,
        "reflow_text": reflow_text,
        "reflow_muted": reflow_muted,
        "loading_bg": loading_bg,
        "loading_text": loading_text,
        "loading_muted": loading_muted,
        "canvas_bg": canvas_bg,
        "canvas_hint": canvas_hint,
        "page_border": t["border_strong"],
        "thumb_placeholder": t["card2"],
    }


def apply_eyecare_dark_inversion(raw_img: QImage, *, invert: bool) -> QImage:
    """Composite transparent PDFium QImage onto white paper, then apply warm eye-care dark inversion."""
    if raw_img.isNull():
        return raw_img
    paper = QImage(raw_img.size(), QImage.Format.Format_RGB32)
    paper.fill(QColor(255, 255, 255))
    qp = QPainter(paper)
    qp.drawImage(0, 0, raw_img)
    if invert:
        qp.end()
        paper.invertPixels(QImage.InvertMode.InvertRgb)
        qp2 = QPainter(paper)
        # Lift pure RGB(0, 0, 0) backdrop to warm obsidian RGB(21, 20, 25) & soften RGB(255, 255, 255) ink to warm cream RGB(232, 228, 218)
        qp2.setCompositionMode(QPainter.CompositionMode.CompositionMode_Screen)
        qp2.fillRect(paper.rect(), QColor(21, 20, 25))
        qp2.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
        qp2.fillRect(paper.rect(), QColor(232, 228, 218))
        qp2.end()
    else:
        qp.end()
    return paper


def normalize_reflow_paragraphs(raw_text: str) -> list[str]:
    """Reflow hard-wrapped PDF lines into clean readable paragraphs."""
    if not raw_text or not raw_text.strip():
        return []
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = [ln.strip() for ln in cleaned.split("\n")]

    paragraphs: list[str] = []
    buf: list[str] = []
    sentence_end = ("。", "！", "？", "；", "：", ".", "!", "?", "”", "」", "』", "）", ")")

    for ln in raw_lines:
        if not ln:
            if buf:
                paragraphs.append("".join(buf))
                buf = []
            continue
        # Join hyphenated English word breaks across lines
        if buf and buf[-1].endswith("-") and ln[:1].isascii() and ln[:1].islower():
            buf[-1] = buf[-1][:-1] + ln
            continue
        if buf:
            prev = buf[-1]
            # Insert space between two ASCII words, none between CJK characters
            need_space = prev[-1:].isascii() and prev[-1:].isalnum() and ln[:1].isascii() and ln[:1].isalnum()
            buf.append((" " + ln) if need_space else ln)
        else:
            buf.append(ln)
        if ln.endswith(sentence_end) and sum(len(x) for x in buf) >= 42:
            paragraphs.append("".join(buf))
            buf = []

    if buf:
        paragraphs.append("".join(buf))
    return [p.strip() for p in paragraphs if p.strip()]


class _LruPixmapCache:
    """Bounded 128 MB LRU cache for HiDPI rendered PDF page pixmaps."""

    def __init__(self, max_bytes: int = PDF_CACHE_BUDGET_BYTES):
        self.max_bytes = max(8 * 1024 * 1024, int(max_bytes))
        self._store: OrderedDict[tuple[int, int, int, bool], tuple[QPixmap, int]] = OrderedDict()
        self._used_bytes: int = 0
        self.hits: int = 0
        self.misses: int = 0

    @property
    def used_bytes(self) -> int:
        return self._used_bytes

    def reset_stats(self) -> None:
        self.hits = 0
        self.misses = 0

    def contains(self, key: tuple[int, int, int, bool]) -> bool:
        return key in self._store

    def cached_page_indices(self) -> list[int]:
        return sorted({int(k[0]) for k in self._store.keys()})

    def clear(self) -> None:
        self._store.clear()
        self._used_bytes = 0
        self.hits = 0
        self.misses = 0

    def get(self, key: tuple[int, int, int, bool]) -> QPixmap | None:
        hit = self._store.get(key)
        if hit is None:
            self.misses += 1
            return None
        self.hits += 1
        self._store.move_to_end(key)
        return hit[0]

    def put(self, key: tuple[int, int, int, bool], pm: QPixmap) -> None:
        cost = max(1, pm.width() * pm.height() * 4)
        old = self._store.pop(key, None)
        if old is not None:
            self._used_bytes = max(0, self._used_bytes - old[1])
        while self._store and (self._used_bytes + cost > self.max_bytes):
            _k, (_old_pm, old_cost) = self._store.popitem(last=False)
            self._used_bytes = max(0, self._used_bytes - old_cost)
        self._store[key] = (pm, cost)
        self._used_bytes += cost


class PdfVectorCanvas(QAbstractScrollArea):
    """HiDPI vector PDF page canvas supporting single-page and side-by-side facing spread rendering."""

    page_step_requested = Signal(int)  # -1 prev, +1 next
    zoom_delta_requested = Signal(float)  # multiplicative factor
    viewport_resized = Signal()

    def __init__(self, cache: _LruPixmapCache, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFrameShape(QFrame.NoFrame)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("PDF 矢量阅读画布")
        self._cache = cache
        self._pdf_doc = None
        self._page_idx: int = 0
        self._facing_mode: bool = False
        self._fit_width: bool = True
        self._zoom: float = 1.0
        self._dark_invert: bool = False
        self._defer_miss_render: bool = False
        self._highlight_rects: dict[int, list[QRectF]] = {}

        self._panning: bool = False
        self._pan_origin = QPoint()
        self._pan_scroll_start = QPoint()
        self._wheel_overscroll: int = 0

        pal = pdf_reader_palette()
        self._backdrop_color = QColor(pal["canvas_bg"])
        self._hint_color = QColor(pal["canvas_hint"])
        self._page_border_color = QColor(pal["page_border"])
        self._is_dark_chrome: bool = pal["is_dark"] == "1"

        self.horizontalScrollBar().valueChanged.connect(lambda _v: self.viewport().update())
        self.verticalScrollBar().valueChanged.connect(lambda _v: self.viewport().update())

    def backdrop_color(self) -> QColor:
        return QColor(self._backdrop_color)

    def apply_palette(self, pal: dict[str, str]) -> None:
        self._backdrop_color = QColor(pal["canvas_bg"])
        self._hint_color = QColor(pal["canvas_hint"])
        self._page_border_color = QColor(pal["page_border"])
        self._is_dark_chrome = pal.get("is_dark", "1") == "1"
        self.viewport().update()

    @property
    def zoom_factor(self) -> float:
        return self._zoom

    @property
    def fit_width(self) -> bool:
        return self._fit_width

    @property
    def dark_invert(self) -> bool:
        return self._dark_invert

    @property
    def defer_miss_render(self) -> bool:
        return self._defer_miss_render

    def set_defer_miss_render(self, defer: bool) -> None:
        self._defer_miss_render = bool(defer)

    def bind_document(self, pdf_doc) -> None:
        self._pdf_doc = pdf_doc
        self._page_idx = 0
        self._highlight_rects.clear()
        self._update_scrollbars()
        self.viewport().update()

    def set_state(
        self,
        *,
        page_idx: int | None = None,
        facing: bool | None = None,
        fit_width: bool | None = None,
        zoom: float | None = None,
        dark_invert: bool | None = None,
    ) -> None:
        reset_vscroll = False
        if page_idx is not None and int(page_idx) != self._page_idx:
            self._page_idx = max(0, int(page_idx))
            reset_vscroll = True
        if facing is not None:
            self._facing_mode = bool(facing)
        if fit_width is not None:
            self._fit_width = bool(fit_width)
        if zoom is not None:
            self._zoom = max(MIN_ZOOM, min(MAX_ZOOM, float(zoom)))
        if dark_invert is not None:
            self._dark_invert = bool(dark_invert)
        self._update_scrollbars()
        if reset_vscroll:
            self.verticalScrollBar().setValue(0)
        self.viewport().update()

    def set_search_highlights(self, page_rects: dict[int, list[QRectF]]) -> None:
        self._highlight_rects = dict(page_rects or {})
        self.viewport().update()

    def _visible_pages(self) -> list[int]:
        if self._pdf_doc is None or not HAS_QTPDF:
            return []
        count = int(self._pdf_doc.pageCount())
        if count <= 0:
            return []
        p0 = max(0, min(self._page_idx, count - 1))
        if self._facing_mode:
            even = p0 - (p0 % 2)
            pages = [even]
            if even + 1 < count:
                pages.append(even + 1)
            return pages
        return [p0]

    def visible_page_indices(self) -> list[int]:
        return self._visible_pages()

    def neighbor_page_indices(self) -> list[int]:
        if self._pdf_doc is None or not HAS_QTPDF:
            return []
        count = int(self._pdf_doc.pageCount())
        if count <= 1:
            return []
        p0 = max(0, min(self._page_idx, count - 1))
        if self._facing_mode:
            even = p0 - (p0 % 2)
            candidates = (even + 2, even + 3, even - 2, even - 1)
        else:
            candidates = (p0 + 1, p0 - 1)
        visible = set(self._visible_pages())
        out: list[int] = []
        for idx in candidates:
            if 0 <= idx < count and idx not in visible and idx not in out:
                out.append(idx)
        return out

    def _page_logical_size_for(self, page_idx: int, *, use_page_spread: bool = False) -> tuple[float, float]:
        pt_w, pt_h = 595.0, 842.0
        count = 0
        if self._pdf_doc is not None and HAS_QTPDF:
            try:
                count = int(self._pdf_doc.pageCount())
                sz = self._pdf_doc.pagePointSize(page_idx)
                if sz.width() > 10 and sz.height() > 10:
                    pt_w, pt_h = float(sz.width()), float(sz.height())
            except Exception:
                pass
        vw = max(200.0, float(self.viewport().width()) - 36.0)
        if self._facing_mode:
            if use_page_spread and count > 0:
                even = page_idx - (page_idx % 2)
                cols = 2 if (even + 1 < count) else 1
            else:
                pages = self._visible_pages()
                cols = 2 if len(pages) == 2 else 1
        else:
            cols = 1
        gutter = 16.0 if cols == 2 else 0.0
        if self._fit_width:
            target_w = max(140.0, (vw - gutter) / cols)
            scale = (target_w / pt_w) * self._zoom
        else:
            # 96 DPI base logical points -> pixels (96/72 = 1.333)
            scale = (96.0 / 72.0) * self._zoom
        return max(80.0, pt_w * scale), max(100.0, pt_h * scale)

    def _page_logical_size(self, page_idx: int) -> tuple[float, float]:
        return self._page_logical_size_for(page_idx, use_page_spread=False)

    def page_cache_key(self, page_idx: int, *, for_neighbor: bool = False) -> tuple[int, int, int, bool] | None:
        if self._pdf_doc is None or not HAS_QTPDF:
            return None
        count = int(self._pdf_doc.pageCount())
        if page_idx < 0 or page_idx >= count:
            return None
        logical_w, logical_h = self._page_logical_size_for(page_idx, use_page_spread=for_neighbor)
        dpr = max(1.0, float(self.devicePixelRatioF()))
        px_w = max(32, min(4800, int(round(logical_w * dpr))))
        px_h = max(32, min(6400, int(round(logical_h * dpr))))
        return (page_idx, px_w, px_h, self._dark_invert)

    def is_page_cached(self, page_idx: int, *, for_neighbor: bool = False) -> bool:
        key = self.page_cache_key(page_idx, for_neighbor=for_neighbor)
        return bool(key is not None and self._cache.contains(key))

    def are_visible_pages_cached(self) -> bool:
        vis = self._visible_pages()
        if not vis:
            return True
        return all(self.is_page_cached(p_idx, for_neighbor=False) for p_idx in vis)

    def prewarm_page(self, page_idx: int, *, for_neighbor: bool = True) -> bool:
        if self._pdf_doc is None or not HAS_QTPDF:
            return False
        count = int(self._pdf_doc.pageCount())
        if page_idx < 0 or page_idx >= count:
            return False
        logical_w, logical_h = self._page_logical_size_for(page_idx, use_page_spread=for_neighbor)
        dpr = max(1.0, float(self.devicePixelRatioF()))
        px_w = max(32, min(4800, int(round(logical_w * dpr))))
        px_h = max(32, min(6400, int(round(logical_h * dpr))))
        key = (page_idx, px_w, px_h, self._dark_invert)
        if self._cache.contains(key):
            return True
        return self._rasterize_into_cache(page_idx, px_w, px_h, dpr) is not None

    def prewarm_visible_pages(self) -> bool:
        ok = True
        for p_idx in self._visible_pages():
            if not self.prewarm_page(p_idx, for_neighbor=False):
                ok = False
        return ok

    def _layout_page_rects(self) -> list[tuple[int, QRectF]]:
        pages = self._visible_pages()
        if not pages:
            return []
        sizes = [self._page_logical_size(p) for p in pages]
        gutter = 16.0 if len(pages) == 2 else 0.0
        total_w = sum(s[0] for s in sizes) + gutter * (len(sizes) - 1)
        max_h = max(s[1] for s in sizes)
        vw = float(self.viewport().width())
        vh = float(self.viewport().height())

        content_w = max(vw, total_w + 32.0)
        content_h = max(vh, max_h + 32.0)
        start_x = (content_w - total_w) * 0.5
        start_y = (content_h - max_h) * 0.5

        out: list[tuple[int, QRectF]] = []
        x = start_x
        for p_idx, (w, h) in zip(pages, sizes, strict=False):
            out.append((p_idx, QRectF(x, start_y + (max_h - h) * 0.5, w, h)))
            x += w + gutter
        return out

    def _update_scrollbars(self) -> None:
        rects = self._layout_page_rects()
        vw = self.viewport().width()
        vh = self.viewport().height()
        if not rects:
            self.horizontalScrollBar().setRange(0, 0)
            self.verticalScrollBar().setRange(0, 0)
            return
        max_r = max(r.right() for _i, r in rects) + 16.0
        max_b = max(r.bottom() for _i, r in rects) + 16.0
        hbar = self.horizontalScrollBar()
        vbar = self.verticalScrollBar()
        hbar.setRange(0, max(0, int(round(max_r - vw))))
        hbar.setPageStep(max(1, vw))
        vbar.setRange(0, max(0, int(round(max_b - vh))))
        vbar.setPageStep(max(1, vh))
        vbar.setSingleStep(48)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_scrollbars()
        self.viewport_resized.emit()

    def _rasterize_into_cache(self, page_idx: int, px_w: int, px_h: int, dpr: float) -> QPixmap | None:
        if self._pdf_doc is None or not HAS_QTPDF:
            return None
        key = (page_idx, px_w, px_h, self._dark_invert)
        try:
            raw_img = self._pdf_doc.render(page_idx, QSize(px_w, px_h))
        except Exception:
            return None
        if raw_img.isNull():
            return None
        processed = apply_eyecare_dark_inversion(raw_img, invert=self._dark_invert)
        pm = QPixmap.fromImage(processed)
        pm.setDevicePixelRatio(dpr)
        self._cache.put(key, pm)
        return pm

    def _render_cached_pixmap(self, page_idx: int, logical_w: float, logical_h: float) -> QPixmap | None:
        if self._pdf_doc is None or not HAS_QTPDF:
            return None
        dpr = max(1.0, float(self.devicePixelRatioF()))
        px_w = max(32, min(4800, int(round(logical_w * dpr))))
        px_h = max(32, min(6400, int(round(logical_h * dpr))))
        key = (page_idx, px_w, px_h, self._dark_invert)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        if self._defer_miss_render:
            return None
        return self._rasterize_into_cache(page_idx, px_w, px_h, dpr)

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self.viewport())
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        p.fillRect(self.viewport().rect(), self._backdrop_color)

        if not HAS_QTPDF:
            p.setPen(self._hint_color)
            p.drawText(
                self.viewport().rect(),
                Qt.AlignCenter,
                "当前运行环境未启用 PDF 矢量渲染模块，右侧可查看纯文本重排或导出其他格式。",
            )
            p.end()
            return

        if self._pdf_doc is None or self._pdf_doc.pageCount() <= 0:
            p.setPen(self._hint_color)
            p.drawText(self.viewport().rect(), Qt.AlignCenter, "未打开 PDF 文档")
            p.end()
            return

        ox = float(self.horizontalScrollBar().value())
        oy = float(self.verticalScrollBar().value())
        border_col = self._page_border_color
        shadow_alpha = 110 if self._is_dark_chrome else 42

        for p_idx, rect in self._layout_page_rects():
            draw_r = rect.translated(-ox, -oy)
            # Outer soft shadow rim
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, shadow_alpha))
            p.drawRoundedRect(draw_r.adjusted(-1.5, 2.0, 2.5, 4.5), 4.0, 4.0)

            pm = self._render_cached_pixmap(p_idx, draw_r.width(), draw_r.height())
            if pm is not None:
                p.drawPixmap(draw_r.topLeft(), pm)
            else:
                p.setBrush(QColor(21, 20, 25) if self._dark_invert else QColor(255, 255, 255))
                p.drawRect(draw_r)

            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(border_col, 1.0))
            p.drawRect(draw_r)

            # Paint keyword search match highlights in warm sand-gold (zero electric cyan/blue)
            hl_list = self._highlight_rects.get(p_idx)
            if hl_list:
                pt_sz = self._pdf_doc.pagePointSize(p_idx)
                sx = draw_r.width() / max(1.0, float(pt_sz.width()))
                sy = draw_r.height() / max(1.0, float(pt_sz.height()))
                hl_fill = QColor(231, 216, 185, 110 if self._dark_invert else 145)
                hl_pen = QPen(QColor(214, 185, 130), 1.1)
                p.setBrush(hl_fill)
                p.setPen(hl_pen)
                for pt_rect in hl_list:
                    hr = QRectF(
                        draw_r.left() + pt_rect.left() * sx - 1.5,
                        draw_r.top() + pt_rect.top() * sy - 1.0,
                        max(6.0, pt_rect.width() * sx + 3.0),
                        max(8.0, pt_rect.height() * sy + 2.0),
                    )
                    p.drawRoundedRect(hr, 2.5, 2.5)

        p.end()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            if delta > 0:
                self.zoom_delta_requested.emit(1.12)
            elif delta < 0:
                self.zoom_delta_requested.emit(1.0 / 1.12)
            event.accept()
            return

        vbar = self.verticalScrollBar()
        dy = event.angleDelta().y()
        if dy < 0:
            if vbar.value() < vbar.maximum():
                self._wheel_overscroll = 0
                super().wheelEvent(event)
            else:
                self._wheel_overscroll += 1
                if self._wheel_overscroll >= 1:
                    self._wheel_overscroll = 0
                    self.page_step_requested.emit(1)
                event.accept()
            return
        if dy > 0:
            if vbar.value() > vbar.minimum():
                self._wheel_overscroll = 0
                super().wheelEvent(event)
            else:
                self._wheel_overscroll += 1
                if self._wheel_overscroll >= 1:
                    self._wheel_overscroll = 0
                    self.page_step_requested.emit(-1)
                event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.modifiers() & Qt.AltModifier:
            super().keyPressEvent(event)
            return
        key = event.key()
        if key in (Qt.Key_Right, Qt.Key_PageDown) or (
            key == Qt.Key_Space and not (event.modifiers() & Qt.ShiftModifier)
        ):
            self.page_step_requested.emit(1)
            event.accept()
            return
        if key in (Qt.Key_Left, Qt.Key_PageUp) or (
            key == Qt.Key_Space and (event.modifiers() & Qt.ShiftModifier)
        ):
            self.page_step_requested.emit(-1)
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.setFocus()
            self._panning = True
            self._pan_origin = event.position().toPoint()
            self._pan_scroll_start = QPoint(
                self.horizontalScrollBar().value(),
                self.verticalScrollBar().value(),
            )
            self.viewport().setCursor(Qt.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._panning and (event.buttons() & Qt.LeftButton):
            delta = event.position().toPoint() - self._pan_origin
            self.horizontalScrollBar().setValue(self._pan_scroll_start.x() - delta.x())
            self.verticalScrollBar().setValue(self._pan_scroll_start.y() - delta.y())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._panning:
            self._panning = False
            self.viewport().unsetCursor()
        super().mouseReleaseEvent(event)


class EbookPdfView(QWidget):
    """方案 09 · 原生 PDFium 矢量精读 + 暗夜护眼反色 + 流式纯文本重排双视图。"""

    back_requested = Signal()
    export_requested = Signal(str)
    page_changed = Signal(int)
    progress_changed = Signal(float)
    loading_state_changed = Signal(bool)
    _MAX_PAGE_TEXT_CACHE_PAGES: int = _MAX_PAGE_TEXT_CACHE_PAGES

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ebookPdfView")

        self._pixmap_cache = _LruPixmapCache(PDF_CACHE_BUDGET_BYTES)
        self._pdf_raw: QByteArray | None = None
        self._pdf_buf: QBuffer | None = None
        self._pdf_doc = QPdfDocument(self) if HAS_QTPDF else None
        self._bookmark_model = QPdfBookmarkModel(self) if HAS_QTPDF else None
        if self._bookmark_model is not None and self._pdf_doc is not None:
            self._bookmark_model.setDocument(self._pdf_doc)
        self._search_model = QPdfSearchModel(self) if HAS_QTPDF else None
        if self._search_model is not None and self._pdf_doc is not None:
            self._search_model.setDocument(self._pdf_doc)

        self._file_path: Path | None = None
        self._file_size: int = 0
        self._book_id: str = ""
        self._book_title: str = "未打开 PDF"
        self._store = None

        self._page_count: int = 0
        self._current_page: int = 0
        self._view_mode: str = "dual_reflow"
        self._zoom: float = 1.0
        self._fit_width: bool = True
        self._dark_invert: bool = False
        self._reflow_font_px: int = 17

        self._page_text_cache: OrderedDict[int, str] = OrderedDict()
        self._search_matches: list[tuple[int, int]] = []  # (page_idx, match_idx_on_page)
        self._search_cursor: int = -1
        self._search_gen: int = 0
        self._search_pending_keyword: str = ""
        self._search_active_keyword: str = ""
        self._search_scan_page: int = 0
        self._search_rects_by_page: dict[int, list[QRectF]] = {}
        self._search_pending_jump_dir: int = 0
        self._search_debounce_ms: int = 220
        self._search_chunk_pages: int = 16
        self._jump_back_stack: list[int] = []

        self._search_debounce_timer = QTimer(self)
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.setInterval(self._search_debounce_ms)
        self._search_debounce_timer.timeout.connect(self._on_search_debounce_timeout)

        self._search_scan_timer = QTimer(self)
        self._search_scan_timer.setSingleShot(True)
        self._search_scan_timer.setInterval(0)
        self._search_scan_timer.timeout.connect(self._run_search_scan_slice)

        self._thumb_rendered: set[int] = set()
        self._thumb_queue: deque[int] = deque()
        self._last_thumb_top_idx: int = -1
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setInterval(12)
        self._thumb_timer.timeout.connect(self._render_next_thumbnail_batch)
        self._cached_turn_style: tuple[int, str] | None = None
        self._cached_turn_style_rev: int = -1

        self._render_gen: int = 0
        self._loading_active: bool = False
        self._opening_large_pdf: bool = False
        self._async_render_gen: int = 0
        self._async_render_timer = QTimer(self)
        self._async_render_timer.setSingleShot(True)
        self._async_render_timer.setInterval(0)
        self._async_render_timer.timeout.connect(self._complete_async_page_render)

        self._neighbor_prefetch_queue: list[tuple[int, int]] = []
        self._neighbor_prefetch_timer = QTimer(self)
        self._neighbor_prefetch_timer.setInterval(6)
        self._neighbor_prefetch_timer.timeout.connect(self._run_next_neighbor_prefetch_step)

        self._export_worker: FnWorker | None = None
        self._live_workers: set[FnWorker] = set()
        live_workers_ref = self._live_workers

        def _cleanup_workers_on_destroy(*_args, _workers=live_workers_ref) -> None:
            for w in list(_workers):
                w.cancel()
                disconnect_all(w.done)
                release(w)
            _workers.clear()

        self.destroyed.connect(_cleanup_workers_on_destroy)
        self._last_export_error: str = ""
        self._last_flush_ts: float = time.monotonic()
        self._syncing_ui: bool = False
        self._theme_key: str = studio_theme.name
        self._palette: dict[str, str] = pdf_reader_palette(self._theme_key)
        self._toolbar_narrow: bool | None = None

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(PROGRESS_DEBOUNCE_MS)
        self._save_timer.timeout.connect(self.flush_progress)

        self._build_ui()
        self.apply_theme()
        _bind_theme_changed(self, "apply_theme")

    # ------------------------------------------------------------------ UI Construction
    def _build_ui(self) -> None:
        self.setAttribute(Qt.WA_StyledBackground, True)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1. Top PDF Toolbar (adapts to two clean rows on narrow viewports)
        self.toolbar_card = QFrame(self)
        self.toolbar_card.setObjectName("ebookPdfToolbar")
        self.toolbar_card.setAttribute(Qt.WA_StyledBackground, True)
        self.toolbar_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        tb_outer = QVBoxLayout(self.toolbar_card)
        tb_outer.setContentsMargins(10, 6, 10, 6)
        tb_outer.setSpacing(6)

        self._tb_row1 = QHBoxLayout()
        self._tb_row1.setContentsMargins(0, 0, 0, 0)
        self._tb_row1.setSpacing(6)

        self.btn_back = QPushButton("< 返回书架", self.toolbar_card)
        self.btn_back.setProperty("pill", True)
        self.btn_back.setCursor(Qt.PointingHandCursor)
        self.btn_back.setToolTip("返回书架")
        self.btn_back.clicked.connect(self._on_back_clicked)
        self._tb_row1.addWidget(self.btn_back)

        self.btn_dock_toggle = QPushButton("目录栏", self.toolbar_card)
        self.btn_dock_toggle.setProperty("pill", True)
        self.btn_dock_toggle.setCheckable(True)
        self.btn_dock_toggle.setChecked(True)
        self.btn_dock_toggle.setCursor(Qt.PointingHandCursor)
        self.btn_dock_toggle.setToolTip("收起或展开侧栏")
        self.btn_dock_toggle.toggled.connect(self._on_dock_toggled)
        self._tb_row1.addWidget(self.btn_dock_toggle)

        self.title_lbl = QLabel("未打开 PDF", self.toolbar_card)
        self.title_lbl.setObjectName("ebookPdfTitle")
        self.title_lbl.setTextFormat(Qt.PlainText)
        tf = QFont(self.title_lbl.font())
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_lbl.setFont(tf)
        self.title_lbl.setMinimumWidth(40)
        self.title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._tb_row1.addWidget(self.title_lbl, 1)

        self.size_badge = StatusBadge("0 KB", "muted", self.toolbar_card)
        self._tb_row1.addWidget(self.size_badge)

        # Collapsible/relocatable tools cluster: zoom, view mode, night invert, search
        self._tb_tools_cluster = QWidget(self.toolbar_card)
        self._tb_tools_cluster.setObjectName("ebookPdfToolsCluster")
        tc = QHBoxLayout(self._tb_tools_cluster)
        tc.setContentsMargins(0, 0, 0, 0)
        tc.setSpacing(5)

        # Zoom controls: -, 100%, +, 适合宽度
        self.btn_zoom_out = QPushButton("-", self._tb_tools_cluster)
        self.btn_zoom_out.setProperty("pill", True)
        self.btn_zoom_out.setMinimumWidth(30)
        self.btn_zoom_out.setCursor(Qt.PointingHandCursor)
        self.btn_zoom_out.setToolTip("缩小页面")
        self.btn_zoom_out.clicked.connect(lambda: self.set_zoom(self._zoom / 1.15, fit_width=False))
        tc.addWidget(self.btn_zoom_out)

        self.btn_zoom_reset = QPushButton("100%", self._tb_tools_cluster)
        self.btn_zoom_reset.setProperty("pill", True)
        self.btn_zoom_reset.setFont(mono_font(8.8, bold=True))
        self.btn_zoom_reset.setMinimumWidth(52)
        self.btn_zoom_reset.setCursor(Qt.PointingHandCursor)
        self.btn_zoom_reset.setToolTip("重置缩放比例")
        self.btn_zoom_reset.clicked.connect(lambda: self.set_zoom(1.0, fit_width=False))
        tc.addWidget(self.btn_zoom_reset)

        self.btn_zoom_in = QPushButton("+", self._tb_tools_cluster)
        self.btn_zoom_in.setProperty("pill", True)
        self.btn_zoom_in.setMinimumWidth(30)
        self.btn_zoom_in.setCursor(Qt.PointingHandCursor)
        self.btn_zoom_in.setToolTip("放大页面")
        self.btn_zoom_in.clicked.connect(lambda: self.set_zoom(self._zoom * 1.15, fit_width=False))
        tc.addWidget(self.btn_zoom_in)

        self.btn_fit_width = QPushButton("适合宽度", self._tb_tools_cluster)
        self.btn_fit_width.setProperty("pill", True)
        self.btn_fit_width.setCheckable(True)
        self.btn_fit_width.setChecked(True)
        self.btn_fit_width.setCursor(Qt.PointingHandCursor)
        self.btn_fit_width.setToolTip("自适应页面宽度")
        self.btn_fit_width.clicked.connect(self._on_fit_width_clicked)
        tc.addWidget(self.btn_fit_width)

        # View Mode PillSegment (Plan 09 default: dual_reflow)
        self.view_mode_segment = PillSegment(
            [
                ("dual_reflow", "原版+重排对照"),
                ("pdf_only", "原版单页"),
                ("facing", "双页并排"),
            ],
            self._tb_tools_cluster,
        )
        self.view_mode_segment.changed.connect(self.set_view_mode)
        tc.addWidget(self.view_mode_segment)

        # Eye-care dark luminance inversion toggle
        self.btn_dark_invert = QPushButton("暗夜反色", self._tb_tools_cluster)
        self.btn_dark_invert.setProperty("pill", True)
        self.btn_dark_invert.setCheckable(True)
        self.btn_dark_invert.setCursor(Qt.PointingHandCursor)
        self.btn_dark_invert.setToolTip("护眼暗色反相渲染")
        self.btn_dark_invert.toggled.connect(self.set_dark_invert)
        tc.addWidget(self.btn_dark_invert)

        # In-document keyword search QLineEdit + prev/next match
        self.search_edit = QLineEdit(self._tb_tools_cluster)
        self.search_edit.setObjectName("ebookPdfSearch")
        self.search_edit.setPlaceholderText("")
        self.search_edit.setAccessibleName("搜索 PDF 全文")
        self.search_edit.setFixedWidth(124)
        self.search_edit.returnPressed.connect(self.find_next_match)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        tc.addWidget(self.search_edit)

        self.search_match_lbl = QLabel("", self._tb_tools_cluster)
        self.search_match_lbl.setObjectName("ebookPdfSearchMatch")
        self.search_match_lbl.setFont(mono_font(8.5))
        self.search_match_lbl.hide()
        tc.addWidget(self.search_match_lbl)

        self.btn_search_prev = QPushButton("‹", self._tb_tools_cluster)
        self.btn_search_prev.setProperty("pill", True)
        self.btn_search_prev.setMinimumWidth(30)
        self.btn_search_prev.setCursor(Qt.PointingHandCursor)
        self.btn_search_prev.setToolTip("上一处匹配")
        self.btn_search_prev.clicked.connect(self.find_prev_match)
        tc.addWidget(self.btn_search_prev)

        self.btn_search_next = QPushButton("›", self._tb_tools_cluster)
        self.btn_search_next.setProperty("pill", True)
        self.btn_search_next.setMinimumWidth(30)
        self.btn_search_next.setCursor(Qt.PointingHandCursor)
        self.btn_search_next.setToolTip("下一处匹配")
        self.btn_search_next.clicked.connect(self.find_next_match)
        tc.addWidget(self.btn_search_next)

        self._tb_row1.addWidget(self._tb_tools_cluster)

        self.btn_export = QPushButton("导出格式", self.toolbar_card)
        self.btn_export.setProperty("tier", "primary")
        self.btn_export.setCursor(Qt.PointingHandCursor)
        self.btn_export.setToolTip("TXT / EPUB / MD / PDF")
        self.btn_export.clicked.connect(self._on_top_export_clicked)
        self._tb_row1.addWidget(self.btn_export)

        tb_outer.addLayout(self._tb_row1)

        self._tb_row2_host = QWidget(self.toolbar_card)
        self._tb_row2_host.setObjectName("ebookPdfToolbarRow2")
        self._tb_row2 = QHBoxLayout(self._tb_row2_host)
        self._tb_row2.setContentsMargins(0, 0, 0, 0)
        self._tb_row2.setSpacing(6)
        self._tb_row2.addStretch(1)
        self._tb_row2_host.hide()
        tb_outer.addWidget(self._tb_row2_host)

        root.addWidget(self.toolbar_card, 0)

        # 1b. Non-blocking loading banner with indeterminate pulse bar (hidden when idle)
        self.loading_banner = QFrame(self)
        self.loading_banner.setObjectName("ebookPdfLoadingBanner")
        self.loading_banner.setAttribute(Qt.WA_StyledBackground, True)
        lb_outer = QVBoxLayout(self.loading_banner)
        lb_outer.setContentsMargins(0, 0, 0, 0)
        lb_outer.setSpacing(0)
        lb_row = QHBoxLayout()
        lb_row.setContentsMargins(12, 4, 12, 3)
        lb_row.setSpacing(8)
        self.loading_lbl = QLabel("正在加载 PDF 页面…", self.loading_banner)
        self.loading_lbl.setObjectName("ebookPdfLoadingLabel")
        self.loading_lbl.setTextFormat(Qt.PlainText)
        lb_row.addWidget(self.loading_lbl, 0)
        lb_row.addStretch(1)
        self.loading_meta_lbl = QLabel("", self.loading_banner)
        self.loading_meta_lbl.setObjectName("ebookPdfLoadingMeta")
        self.loading_meta_lbl.setFont(mono_font(8.5))
        self.loading_meta_lbl.setTextFormat(Qt.PlainText)
        lb_row.addWidget(self.loading_meta_lbl, 0)
        lb_outer.addLayout(lb_row)
        self.loading_pulse = LoadingPulseBar(self.loading_banner, height=3)
        lb_outer.addWidget(self.loading_pulse)
        self.loading_banner.hide()
        root.addWidget(self.loading_banner, 0)

        # 2. Main workspace row: Left Collapsible Dock (190px) + Center QSplitter (Vector PDF | Reflow Text)
        body_row = QHBoxLayout()
        body_row.setContentsMargins(0, 0, 0, 0)
        body_row.setSpacing(0)

        # Left Collapsible Dock (190px): 缩略图 | 大纲
        self.left_dock = QFrame(self)
        self.left_dock.setObjectName("ebookPdfLeftDock")
        self.left_dock.setAttribute(Qt.WA_StyledBackground, True)
        self.left_dock.setFixedWidth(LEFT_DOCK_WIDTH)
        dk_lay = QVBoxLayout(self.left_dock)
        dk_lay.setContentsMargins(8, 8, 8, 8)
        dk_lay.setSpacing(8)

        self.dock_tabs = PillSegment([("thumbs", "缩略图"), ("outline", "大纲")], self.left_dock)
        self.dock_tabs.changed.connect(self._on_dock_tab_changed)
        dk_lay.addWidget(self.dock_tabs)

        self.dock_stack = QStackedWidget(self.left_dock)

        self.thumb_list = QListWidget(self.dock_stack)
        self.thumb_list.setObjectName("ebookPdfThumbs")
        self.thumb_list.setAccessibleName("PDF 页面缩略图")
        self.thumb_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.thumb_list.setIconSize(QSize(88, 120))
        self.thumb_list.setSpacing(6)
        self.thumb_list.currentRowChanged.connect(self._on_thumb_row_selected)
        self.thumb_list.verticalScrollBar().valueChanged.connect(lambda _v: self._prioritize_visible_thumbnails())
        self.dock_stack.addWidget(self.thumb_list)

        outline_wrap = QStackedWidget(self.dock_stack)
        self.outline_tree = QTreeView(outline_wrap)
        self.outline_tree.setObjectName("ebookPdfOutline")
        self.outline_tree.setAccessibleName("PDF 目录大纲")
        self.outline_tree.setHeaderHidden(True)
        if self._bookmark_model is not None:
            self.outline_tree.setModel(self._bookmark_model)
        self.outline_tree.clicked.connect(self._on_outline_index_clicked)
        outline_wrap.addWidget(self.outline_tree)

        self.outline_empty_lbl = QLabel("该文档未包含目录大纲", outline_wrap)
        self.outline_empty_lbl.setObjectName("ebookPdfOutlineEmpty")
        self.outline_empty_lbl.setAlignment(Qt.AlignCenter)
        self.outline_empty_lbl.setWordWrap(True)
        self.outline_empty_lbl.setProperty("role", "muted")
        outline_wrap.addWidget(self.outline_empty_lbl)
        self.outline_stack = outline_wrap
        self.dock_stack.addWidget(outline_wrap)

        dk_lay.addWidget(self.dock_stack, 1)
        self.left_dock.installEventFilter(self)
        body_row.addWidget(self.left_dock, 0)

        # Center Split Panes: Center-Left Vector PDF Canvas + Center-Right Streamed Plain-Text Reflow Companion
        self.center_splitter = QSplitter(Qt.Horizontal, self)
        self.center_splitter.setChildrenCollapsible(False)

        self.canvas = PdfVectorCanvas(self._pixmap_cache, self.center_splitter)
        self.canvas.page_step_requested.connect(self._on_canvas_page_step)
        self.canvas.zoom_delta_requested.connect(lambda factor: self.set_zoom(self._zoom * factor, fit_width=False))
        self.canvas.viewport_resized.connect(self._on_canvas_viewport_resized)
        self.center_splitter.addWidget(self.canvas)

        # Non-blocking shimmer skeleton card floating inset inside canvas viewport (hidden when idle)
        self.loading_skeleton_card = QFrame(self.canvas.viewport())
        self.loading_skeleton_card.setObjectName("ebookPdfSkeletonCard")
        self.loading_skeleton_card.setAttribute(Qt.WA_StyledBackground, True)
        self.loading_skeleton_card.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        sk_lay = QVBoxLayout(self.loading_skeleton_card)
        sk_lay.setContentsMargins(12, 10, 12, 10)
        sk_lay.setSpacing(6)
        self.loading_skeleton = ShimmerSkeleton(self.loading_skeleton_card, rows=4, card_height=52)
        self.loading_skeleton.setObjectName("ebookPdfShimmerSkeleton")
        self.loading_skeleton.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        sk_lay.addWidget(self.loading_skeleton)
        self.loading_skeleton_card.hide()

        self.page_curl_overlay = PageCurlOverlay(self.canvas.viewport())
        self.page_curl_overlay.setGeometry(self.canvas.viewport().rect())

        # Center-Right Pane (Signature Plan 09 feature): 流式纯文本重排对照面板
        self.reflow_pane = QFrame(self.center_splitter)
        self.reflow_pane.setObjectName("ebookPdfReflowPane")
        self.reflow_pane.setAttribute(Qt.WA_StyledBackground, True)
        self.reflow_pane.setMinimumWidth(280)
        rf_lay = QVBoxLayout(self.reflow_pane)
        rf_lay.setContentsMargins(14, 12, 14, 10)
        rf_lay.setSpacing(10)

        rf_hdr = QHBoxLayout()
        rf_hdr.setSpacing(8)
        self.reflow_title_lbl = QLabel("纯文本重排对照", self.reflow_pane)
        self.reflow_title_lbl.setObjectName("ebookPdfReflowTitle")
        rtf = QFont(self.reflow_title_lbl.font())
        rtf.setWeight(QFont.Weight.DemiBold)
        self.reflow_title_lbl.setFont(rtf)
        rf_hdr.addWidget(self.reflow_title_lbl)

        self.reflow_page_badge = StatusBadge("第 0 页", "muted", self.reflow_pane)
        rf_hdr.addWidget(self.reflow_page_badge)
        rf_hdr.addStretch(1)

        self.btn_rf_dec = QPushButton("A-", self.reflow_pane)
        self.btn_rf_dec.setProperty("pill", True)
        self.btn_rf_dec.setMinimumWidth(40)
        self.btn_rf_dec.setCursor(Qt.PointingHandCursor)
        self.btn_rf_dec.setToolTip("减小重排字号")
        self.btn_rf_dec.clicked.connect(lambda: self.set_reflow_font_size(self._reflow_font_px - 1))
        rf_hdr.addWidget(self.btn_rf_dec)

        self.btn_rf_inc = QPushButton("A+", self.reflow_pane)
        self.btn_rf_inc.setProperty("pill", True)
        self.btn_rf_inc.setMinimumWidth(40)
        self.btn_rf_inc.setCursor(Qt.PointingHandCursor)
        self.btn_rf_inc.setToolTip("增大重排字号")
        self.btn_rf_inc.clicked.connect(lambda: self.set_reflow_font_size(self._reflow_font_px + 1))
        rf_hdr.addWidget(self.btn_rf_inc)
        rf_lay.addLayout(rf_hdr)

        self.reflow_browser = QTextBrowser(self.reflow_pane)
        self.reflow_browser.setReadOnly(True)
        self.reflow_browser.setOpenExternalLinks(False)
        self.reflow_browser.setFrameShape(QFrame.NoFrame)
        self.reflow_browser.setAccessibleName("PDF 纯文本重排正文")
        rf_lay.addWidget(self.reflow_browser, 1)

        self.reflow_status_lbl = QLabel("", self.reflow_pane)
        self.reflow_status_lbl.setObjectName("ebookPdfReflowStatus")
        self.reflow_status_lbl.setProperty("role", "muted")
        self.reflow_status_lbl.hide()
        rf_lay.addWidget(self.reflow_status_lbl)

        # Bottom quick export row inside Reflow Companion Pane
        rf_actions = QHBoxLayout()
        rf_actions.setSpacing(6)

        self.btn_export_txt = QPushButton("导出整书 TXT", self.reflow_pane)
        self.btn_export_txt.setProperty("pill", True)
        self.btn_export_txt.setProperty("compact", True)
        self.btn_export_txt.setCursor(Qt.PointingHandCursor)
        self.btn_export_txt.setToolTip("提取全书纯文本")
        self.btn_export_txt.clicked.connect(lambda: self._trigger_quick_export("txt"))
        rf_actions.addWidget(self.btn_export_txt)

        self.btn_export_epub = QPushButton("重排导出 EPUB", self.reflow_pane)
        self.btn_export_epub.setProperty("pill", True)
        self.btn_export_epub.setProperty("compact", True)
        self.btn_export_epub.setCursor(Qt.PointingHandCursor)
        self.btn_export_epub.setToolTip("重排转换为电子书")
        self.btn_export_epub.clicked.connect(lambda: self._trigger_quick_export("epub"))
        rf_actions.addWidget(self.btn_export_epub)

        self.btn_export_page_md = QPushButton("导出当前页 MD", self.reflow_pane)
        self.btn_export_page_md.setProperty("pill", True)
        self.btn_export_page_md.setProperty("compact", True)
        self.btn_export_page_md.setCursor(Qt.PointingHandCursor)
        self.btn_export_page_md.setToolTip("保存本页为笔记")
        self.btn_export_page_md.clicked.connect(lambda: self.export_current_page_md())
        rf_actions.addWidget(self.btn_export_page_md)
        rf_actions.addStretch(1)

        rf_lay.addLayout(rf_actions)
        self.center_splitter.addWidget(self.reflow_pane)
        self.center_splitter.setStretchFactor(0, 6)
        self.center_splitter.setStretchFactor(1, 5)

        body_row.addWidget(self.center_splitter, 1)
        root.addLayout(body_row, 1)

        # 3. Bottom Page Navigation Scrubber Bar
        self.bottom_bar = QFrame(self)
        self.bottom_bar.setObjectName("ebookPdfBottomBar")
        self.bottom_bar.setAttribute(Qt.WA_StyledBackground, True)
        self.bottom_bar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        bb = QHBoxLayout(self.bottom_bar)
        bb.setContentsMargins(14, 7, 14, 7)
        bb.setSpacing(10)

        self.btn_prev_page = QPushButton("上一页", self.bottom_bar)
        self.btn_prev_page.setProperty("pill", True)
        self.btn_prev_page.setCursor(Qt.PointingHandCursor)
        self.btn_prev_page.setToolTip("上一页")
        self.btn_prev_page.clicked.connect(self.prev_page)
        bb.addWidget(self.btn_prev_page)

        self.btn_next_page = QPushButton("下一页", self.bottom_bar)
        self.btn_next_page.setProperty("pill", True)
        self.btn_next_page.setCursor(Qt.PointingHandCursor)
        self.btn_next_page.setToolTip("下一页")
        self.btn_next_page.clicked.connect(self.next_page)
        bb.addWidget(self.btn_next_page)

        self.btn_jump_back = QPushButton("回到上次页码", self.bottom_bar)
        self.btn_jump_back.setObjectName("ebookPdfJumpBackBtn")
        self.btn_jump_back.setProperty("pill", True)
        self.btn_jump_back.setCursor(Qt.PointingHandCursor)
        self.btn_jump_back.setToolTip("返回跳转前页码")
        self.btn_jump_back.clicked.connect(self.jump_back_to_last_page)
        self.btn_jump_back.hide()
        bb.addWidget(self.btn_jump_back)

        self.act_jump_back = QAction("回到上次页码", self)
        self.act_jump_back.setShortcut("Alt+Left")
        self.act_jump_back.setShortcutContext(Qt.WidgetWithChildrenShortcut)
        self.act_jump_back.setEnabled(False)
        self.act_jump_back.triggered.connect(lambda _c=False: self.jump_back_to_last_page())
        self.addAction(self.act_jump_back)

        self.page_slider = QSlider(Qt.Horizontal, self.bottom_bar)
        self.page_slider.setAccessibleName("PDF 页码进度")
        self.page_slider.setRange(0, 0)
        self.page_slider.valueChanged.connect(self._on_page_slider_changed)
        bb.addWidget(self.page_slider, 1)

        self.page_lbl = QLabel("第 0 / 0 页", self.bottom_bar)
        self.page_lbl.setObjectName("ebookPdfPageLabel")
        self.page_lbl.setFont(mono_font(9.0))
        self.page_lbl.setMinimumWidth(118)
        bb.addWidget(self.page_lbl)

        root.addWidget(self.bottom_bar, 0)
        self._sync_toolbar_layout()

    def _sync_toolbar_layout(self) -> None:
        narrow = self.width() > 0 and self.width() < 1160
        if narrow == self._toolbar_narrow:
            return
        self._toolbar_narrow = narrow
        if narrow:
            self._tb_row1.removeWidget(self._tb_tools_cluster)
            self._tb_row2.insertWidget(0, self._tb_tools_cluster)
            self._tb_row2_host.show()
        else:
            self._tb_row2.removeWidget(self._tb_tools_cluster)
            idx = max(0, self._tb_row1.indexOf(self.btn_export))
            self._tb_row1.insertWidget(idx, self._tb_tools_cluster)
            self._tb_row2_host.hide()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_toolbar_layout()

    # ------------------------------------------------------------------ Four-Theme Live Styling
    @property
    def theme_key(self) -> str:
        return self._theme_key

    @property
    def last_export_error(self) -> str:
        return self._last_export_error

    def apply_theme(self, theme_key: str | None = None) -> None:
        """Apply dynamic four-theme tokens to toolbar, dock, outline, thumbs, reflow and status bar."""
        th = theme_key if theme_key in STUDIO_THEMES else studio_theme.name
        if th not in TOKENS:
            th = "obsidian"
        self._theme_key = th
        pal = pdf_reader_palette(th, studio_theme.accent_key)
        self._palette = pal

        qss = (
            f"QWidget#ebookPdfView {{"
            f" background: {pal['chrome_bg']}; color: {pal['chrome_text']};"
            f" }}"
            f"QWidget#ebookPdfToolsCluster, QWidget#ebookPdfToolbarRow2 {{"
            f" background: transparent;"
            f" }}"
            f"QFrame#ebookPdfToolbar {{"
            f" background: {pal['chrome_bg']}; border-bottom: 1px solid {pal['border']};"
            f" }}"
            f"QFrame#ebookPdfLoadingBanner {{"
            f" background: {pal['loading_bg']}; border-bottom: 1px solid {pal['border']};"
            f" }}"
            f"QLabel#ebookPdfLoadingLabel {{"
            f" color: {pal['loading_text']}; background: transparent;"
            f" }}"
            f"QLabel#ebookPdfLoadingMeta {{"
            f" color: {pal['loading_muted']}; background: transparent;"
            f" }}"
            f"QFrame#ebookPdfSkeletonCard {{"
            f" background: {pal['loading_bg']}; border: 1px solid {pal['border']}; border-radius: 12px;"
            f" }}"
            f"QFrame#ebookPdfLeftDock {{"
            f" background: {pal['dock_bg']}; border-right: 1px solid {pal['border']};"
            f" }}"
            f"QFrame#ebookPdfBottomBar {{"
            f" background: {pal['status_bg']}; border-top: 1px solid {pal['border']};"
            f" }}"
            f"QLabel#ebookPdfTitle, QLabel#ebookPdfPageLabel {{"
            f" color: {pal['chrome_text']}; background: transparent;"
            f" }}"
            f"QLabel#ebookPdfReflowTitle {{"
            f" color: {pal['reflow_text']}; background: transparent;"
            f" }}"
            f"QLabel#ebookPdfSearchMatch {{"
            f" color: {pal['chrome_muted']}; background: transparent;"
            f" }}"
            f"QLabel#ebookPdfOutlineEmpty {{"
            f" color: {pal['dock_muted']}; background: transparent;"
            f" }}"
            f"QLabel#ebookPdfReflowStatus {{"
            f" color: {pal['reflow_muted']}; background: transparent;"
            f" }}"
            f"QLineEdit#ebookPdfSearch {{"
            f" background: {pal['input_bg']}; color: {pal['input_text']};"
            f" border: 1px solid {pal['border_strong']}; border-radius: 8px;"
            f" padding: 4px 8px;"
            f" selection-background-color: {pal['sel_bg']}; selection-color: {pal['sel_text']};"
            f" }}"
            f"QLineEdit#ebookPdfSearch:focus {{"
            f" border: 1px solid {pal['accent']};"
            f" }}"
            f"QListWidget#ebookPdfThumbs, QTreeView#ebookPdfOutline {{"
            f" background: {pal['dock_bg']}; color: {pal['dock_text']};"
            f" border: none; outline: none;"
            f" }}"
            f"QListWidget#ebookPdfThumbs::item, QTreeView#ebookPdfOutline::item {{"
            f" color: {pal['dock_text']}; padding: 4px 6px; border-radius: 6px;"
            f" }}"
            f"QListWidget#ebookPdfThumbs::item:hover, QTreeView#ebookPdfOutline::item:hover {{"
            f" background: {pal['hover_bg']}; color: {pal['dock_text']};"
            f" }}"
            f"QListWidget#ebookPdfThumbs::item:selected, QTreeView#ebookPdfOutline::item:selected {{"
            f" background: {pal['sel_bg']}; color: {pal['sel_text']};"
            f" }}"
            f"QWidget#ebookPdfView QPushButton[pill=\"true\"] {{"
            f" background: transparent; color: {pal['chrome_muted']};"
            f" border: 1px solid {pal['border']}; border-radius: 12px;"
            f" padding: 4px 10px; font-weight: 500;"
            f" }}"
            f"QWidget#ebookPdfView QPushButton[pill=\"true\"][compact=\"true\"] {{"
            f" padding: 4px 8px;"
            f" }}"
            f"QWidget#ebookPdfView QPushButton[pill=\"true\"]:hover {{"
            f" background: {pal['hover_bg']}; color: {pal['chrome_text']};"
            f" border-color: {pal['border_strong']};"
            f" }}"
            f"QWidget#ebookPdfView QPushButton[pill=\"true\"]:checked {{"
            f" background: {pal['pri_bg']}; color: {pal['pri_fg']};"
            f" border-color: {pal['pri_bg']}; font-weight: 600;"
            f" }}"
            f"QWidget#ebookPdfView QPushButton[pill=\"true\"]:disabled {{"
            f" color: {pal['disabled_fg']}; border-color: {pal['border']};"
            f" }}"
            f"QFrame#ebookPdfBottomBar QPushButton#ebookPdfJumpBackBtn {{"
            f" background: {pal['hover_bg']}; color: {pal['hover_text']};"
            f" border: 1px solid {pal['border_strong']}; border-radius: 12px;"
            f" padding: 4px 10px; font-weight: 500;"
            f" }}"
            f"QFrame#ebookPdfBottomBar QPushButton#ebookPdfJumpBackBtn:hover {{"
            f" background: {pal['pressed_bg']}; color: {pal['chrome_text']};"
            f" border-color: {pal['accent']};"
            f" }}"
            f"QFrame#ebookPdfReflowPane QPushButton[pill=\"true\"] {{"
            f" color: {pal['reflow_muted']};"
            f" }}"
            f"QFrame#ebookPdfReflowPane QPushButton[pill=\"true\"]:hover {{"
            f" color: {pal['reflow_text']};"
            f" }}"
            f"QWidget#ebookPdfView QPushButton[tier=\"primary\"] {{"
            f" background: {pal['pri_bg']}; color: {pal['pri_fg']};"
            f" border: 1px solid {pal['pri_bg']}; border-radius: 8px;"
            f" padding: 5px 12px; font-weight: 600;"
            f" }}"
            f"QWidget#ebookPdfView QPushButton[tier=\"primary\"]:hover {{"
            f" background: {pal['pri_hover']}; border-color: {pal['pri_hover']};"
            f" }}"
            f"QWidget#ebookPdfView QFrame#studioSegmentBox {{"
            f" background: {pal['input_bg']}; border: 1px solid {pal['border']}; border-radius: 8px;"
            f" }}"
            f"QWidget#ebookPdfView QFrame#studioSegmentBox QPushButton {{"
            f" background: transparent; color: {pal['seg_muted']}; border: none; padding: 4px 10px;"
            f" }}"
            f"QWidget#ebookPdfView QFrame#studioSegmentBox QPushButton:hover {{"
            f" color: {pal['input_text']};"
            f" }}"
            f"QWidget#ebookPdfView QFrame#studioSegmentBox QPushButton:checked {{"
            f" background: {pal['seg_active_bg']}; color: {pal['seg_active_text']}; border-radius: 6px;"
            f" }}"
            f"QWidget#ebookPdfView QSplitter::handle {{"
            f" background: {pal['divider']}; width: 1px;"
            f" }}"
            f"QWidget#ebookPdfView QSplitter::handle:hover {{"
            f" background: {pal['border_strong']};"
            f" }}"
            f"QWidget#ebookPdfView QSlider::groove:horizontal {{"
            f" height: 4px; background: {pal['track']}; border-radius: 2px;"
            f" }}"
            f"QWidget#ebookPdfView QSlider::sub-page:horizontal {{"
            f" height: 4px; background: {pal['accent']}; border-radius: 2px;"
            f" }}"
            f"QWidget#ebookPdfView QSlider::handle:horizontal {{"
            f" width: 12px; height: 12px; margin: -4px 0; border-radius: 6px;"
            f" background: {pal['pri_bg']}; border: 2px solid {pal['accent']};"
            f" }}"
        )
        self.setStyleSheet(qss)
        self.canvas.apply_palette(pal)
        self._apply_reflow_style()
        self._refresh_unrendered_thumb_placeholders()
        if self._page_count > 0:
            vscroll = self.reflow_browser.verticalScrollBar().value()
            self._refresh_reflow_pane()
            self.reflow_browser.verticalScrollBar().setValue(vscroll)
        self.update()

    def _refresh_unrendered_thumb_placeholders(self) -> None:
        if self.thumb_list.count() <= 0:
            return
        pm = QPixmap(84, 116)
        pm.fill(QColor(self._palette["thumb_placeholder"]))
        placeholder_icon = QIcon(pm)
        for i in range(self.thumb_list.count()):
            if i not in self._thumb_rendered:
                item = self.thumb_list.item(i)
                if item is not None:
                    item.setIcon(placeholder_icon)

    # ------------------------------------------------------------------ Properties
    @property
    def current_book_id(self) -> str:
        return self._book_id

    @property
    def current_page_index(self) -> int:
        return self._current_page

    @property
    def page_count(self) -> int:
        return self._page_count

    @property
    def can_jump_back(self) -> bool:
        return bool(self._jump_back_stack) and self._page_count > 0

    @property
    def last_jump_origin_page(self) -> int | None:
        return self._jump_back_stack[-1] if self._jump_back_stack else None

    @property
    def view_mode(self) -> str:
        return self._view_mode

    @property
    def dark_invert(self) -> bool:
        return self._dark_invert

    @property
    def is_loading(self) -> bool:
        return self._loading_active

    @property
    def zoom_factor(self) -> float:
        return self._zoom

    @property
    def pixmap_cache_used_bytes(self) -> int:
        return self._pixmap_cache.used_bytes

    @property
    def pixmap_cache_hits(self) -> int:
        return self._pixmap_cache.hits

    @property
    def pixmap_cache_misses(self) -> int:
        return self._pixmap_cache.misses

    @property
    def cached_page_indices(self) -> list[int]:
        return self._pixmap_cache.cached_page_indices()

    def reset_pixmap_cache_stats(self) -> None:
        self._pixmap_cache.reset_stats()

    def is_page_cached(self, page_idx: int, *, for_neighbor: bool | None = None) -> bool:
        if for_neighbor is None:
            vis = set(self.canvas.visible_page_indices())
            for_neighbor = int(page_idx) not in vis
        return self.canvas.is_page_cached(int(page_idx), for_neighbor=bool(for_neighbor))

    # ------------------------------------------------------------------ Non-Blocking Skeleton & Neighbor Page Cache
    def _reposition_loading_skeleton(self) -> None:
        vp = self.canvas.viewport()
        vw = max(0, vp.width())
        vh = max(0, vp.height())
        inset = 24
        card_w = min(500, max(160, vw - inset * 2))
        card_h = min(296, max(120, vh - inset * 2))
        left = max(inset, (vw - card_w) // 2)
        top = max(inset, (vh - card_h) // 2)
        self.loading_skeleton_card.setGeometry(left, top, card_w, card_h)

    def _on_canvas_viewport_resized(self) -> None:
        self._reposition_loading_skeleton()
        if hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
            self.page_curl_overlay.setGeometry(self.canvas.viewport().rect())
        if self._page_count > 0 and not self._loading_active:
            self._render_gen += 1
            self._schedule_adjacent_page_prefetch()

    def set_loading(self, active: bool, label: str = "正在加载 PDF 页面…", meta: str = "") -> None:
        """Toggle non-blocking loading banner and canvas shimmer skeleton."""
        want = bool(active)
        changed = want != self._loading_active
        self._loading_active = want
        if want:
            if hasattr(self, "page_curl_overlay"):
                self.page_curl_overlay.finish_immediately()
            if label:
                self.loading_lbl.setText(label)
            self.loading_meta_lbl.setText(meta)
            self.loading_meta_lbl.setVisible(bool(meta))
            self._reposition_loading_skeleton()
            self.loading_pulse.set_loading(True)
            self.loading_banner.show()
            self.loading_skeleton.show()
            self.loading_skeleton_card.show()
            self.loading_skeleton_card.raise_()
        else:
            self.canvas.set_defer_miss_render(False)
            self.loading_pulse.set_loading(False)
            self.loading_banner.hide()
            self.loading_skeleton_card.hide()
            self.loading_skeleton.hide()
        if changed:
            self.loading_state_changed.emit(want)

    def _cancel_async_page_render(self) -> None:
        self._async_render_timer.stop()
        self.canvas.set_defer_miss_render(False)
        if self._loading_active:
            self.set_loading(False)

    def _begin_async_page_render(self, label: str, *, meta: str = "") -> None:
        self._neighbor_prefetch_timer.stop()
        self._neighbor_prefetch_queue.clear()
        self._async_render_gen = self._render_gen
        self.canvas.set_defer_miss_render(True)
        self.set_loading(True, label=label, meta=meta)
        self._async_render_timer.start(0)

    def _complete_async_page_render(self) -> None:
        if self._async_render_gen != self._render_gen or self._pdf_doc is None or self._page_count <= 0:
            self.set_loading(False)
            return
        self.canvas.set_defer_miss_render(False)
        self.canvas.prewarm_visible_pages()
        self.set_loading(False)
        self.canvas.viewport().update()
        self._schedule_adjacent_page_prefetch()

    def _schedule_adjacent_page_prefetch(self) -> None:
        self._neighbor_prefetch_timer.stop()
        self._neighbor_prefetch_queue.clear()
        if self._pdf_doc is None or not HAS_QTPDF or self._page_count <= 1:
            return
        gen = self._render_gen
        for n_idx in self.canvas.neighbor_page_indices():
            need_pix = not self.canvas.is_page_cached(n_idx, for_neighbor=True)
            need_txt = n_idx not in self._page_text_cache
            if need_pix or need_txt:
                self._neighbor_prefetch_queue.append((gen, n_idx))
        if self._neighbor_prefetch_queue:
            self._neighbor_prefetch_timer.start()

    def _run_next_neighbor_prefetch_step(self) -> None:
        if not self._neighbor_prefetch_queue or self._pdf_doc is None or not HAS_QTPDF or self._page_count <= 0:
            self._neighbor_prefetch_timer.stop()
            self._neighbor_prefetch_queue.clear()
            return
        gen, page_idx = self._neighbor_prefetch_queue.pop(0)
        if gen != self._render_gen:
            self._neighbor_prefetch_timer.stop()
            self._neighbor_prefetch_queue.clear()
            return
        if 0 <= page_idx < self._page_count:
            self.canvas.prewarm_page(page_idx, for_neighbor=True)
            self.extract_page_text(page_idx)
        if not self._neighbor_prefetch_queue:
            self._neighbor_prefetch_timer.stop()

    # ------------------------------------------------------------------ Opening PDF Documents
    def open_file(
        self,
        path: Path | str,
        *,
        book_id: str = "",
        title: str = "",
        store=None,
        initial_page: int | None = None,
    ) -> bool:
        return self.open_pdf(path, book_id=book_id, title=title, store=store, initial_page=initial_page)

    def open_pdf(
        self,
        path: Path | str,
        *,
        book_id: str = "",
        title: str = "",
        store=None,
        initial_page: int | None = None,
    ) -> bool:
        """Load a local PDF file into QPdfDocument, populate thumbnails & outline, and sync reflow pane."""
        self.close_book()
        p = Path(path)
        if not p.is_file():
            self.title_lbl.setText("文件不存在")
            self.size_badge.set_badge("未找到", "err")
            return False

        self._file_path = p
        try:
            self._file_size = p.stat().st_size
        except OSError:
            self._file_size = 0
        self._store = store
        self._refresh_cached_page_turn_style()
        self._book_id = str(book_id or "").strip()
        self._book_title = str(title or p.stem or "PDF 文档").strip()
        self.title_lbl.setText(self._book_title)

        if not HAS_QTPDF:
            self._page_count = 1
            self.size_badge.set_badge(_format_file_size(self._file_size), "warn")
            self._refresh_reflow_pane()
            return False

        if self._pdf_doc is None:
            self._pdf_doc = QPdfDocument(self)
        if 0 < self._file_size <= 64 * 1024 * 1024:
            try:
                self._pdf_raw = QByteArray(p.read_bytes())
                self._pdf_buf = QBuffer(self._pdf_raw, self)
                self._pdf_buf.open(QIODevice.OpenModeFlag.ReadOnly)
                self._pdf_doc.load(self._pdf_buf)
                err = self._pdf_doc.error()
            except OSError:
                err = self._pdf_doc.load(str(p))
        else:
            err = self._pdf_doc.load(str(p))
        if self._pdf_doc.pageCount() <= 0 and err != QPdfDocument.Error.None_:
            self.size_badge.set_badge("解析失败", "err")
            return False

        # Try reading embedded PDF title if none passed explicitly
        if not title:
            try:
                emb_title = str(self._pdf_doc.metaData(QPdfDocument.MetaDataField.Title) or "").strip()
                if emb_title:
                    self._book_title = emb_title
                    self.title_lbl.setText(self._book_title)
            except Exception:
                pass

        self._page_count = max(0, int(self._pdf_doc.pageCount()))
        self.size_badge.set_badge(f"{_format_file_size(self._file_size)} · {self._page_count} 页", "accent")

        if self._bookmark_model is not None:
            self._bookmark_model.setDocument(self._pdf_doc)
            has_outline = self._bookmark_model.rowCount(QModelIndex()) > 0
            self.outline_stack.setCurrentIndex(0 if has_outline else 1)
            if has_outline:
                self.outline_tree.expandToDepth(1)
        if self._search_model is not None:
            self._search_model.setDocument(self._pdf_doc)

        self.canvas.bind_document(self._pdf_doc)
        self._init_thumbnail_placeholders()

        start_page = 0 if initial_page is None else int(initial_page)
        if initial_page is None and self._store is not None and self._book_id:
            get_prog = getattr(self._store, "get_progress", None)
            if callable(get_prog):
                try:
                    row = get_prog(self._book_id)
                    if isinstance(row, dict):
                        start_page = int(row.get("page_index", 0) or 0)
                        saved_zoom = float(row.get("zoom_factor", 0.0) or 0.0)
                        if MIN_ZOOM <= saved_zoom <= MAX_ZOOM and abs(saved_zoom - 1.0) > 0.02:
                            self._zoom = saved_zoom
                        saved_mode = str(row.get("layout_mode", "") or "")
                        if saved_mode in ("dual_reflow", "pdf_only", "facing"):
                            self.set_view_mode(saved_mode)
                except Exception:
                    pass

        self._opening_large_pdf = bool(
            self._page_count >= LARGE_PDF_PAGE_THRESHOLD or self._file_size >= LARGE_PDF_BYTES_THRESHOLD
        )
        self._last_flush_ts = time.monotonic()
        self.go_to_page(start_page)
        return True

    # ------------------------------------------------------------------ Thumbnails & Bookmarks Outline
    def _is_thumbs_visible(self) -> bool:
        return (
            hasattr(self, "left_dock")
            and not self.left_dock.isHidden()
            and hasattr(self, "dock_stack")
            and self.dock_stack.currentIndex() == 0
        )

    def _sync_thumb_timer_state(self, *, prioritize: bool = False) -> None:
        if not self._is_thumbs_visible():
            if self._thumb_timer.isActive():
                self._thumb_timer.stop()
            return
        if prioritize:
            self._prioritize_visible_thumbnails(force=True)
        elif self._thumb_queue and not self._thumb_timer.isActive():
            self._thumb_timer.start()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is getattr(self, "left_dock", None) and event is not None:
            et = event.type()
            if et in (QEvent.Type.Hide, QEvent.Type.HideToParent):
                if self.left_dock.isHidden() and self._thumb_timer.isActive():
                    self._thumb_timer.stop()
            elif et in (QEvent.Type.Show, QEvent.Type.ShowToParent):
                if not self.left_dock.isHidden():
                    self._sync_thumb_timer_state(prioritize=True)
        return super().eventFilter(watched, event)

    def _on_dock_toggled(self, checked: bool) -> None:
        self.left_dock.setVisible(bool(checked))
        self._sync_thumb_timer_state(prioritize=bool(checked))

    def _on_dock_tab_changed(self, key: str) -> None:
        self.dock_stack.setCurrentIndex(0 if key == "thumbs" else 1)
        self._sync_thumb_timer_state(prioritize=(key == "thumbs"))

    def _init_thumbnail_placeholders(self) -> None:
        self._thumb_timer.stop()
        self._thumb_rendered.clear()
        self._thumb_queue.clear()
        self._last_thumb_top_idx = -1
        self.thumb_list.clear()

        pm = QPixmap(84, 116)
        pm.fill(QColor(self._palette["thumb_placeholder"]))
        placeholder_icon = QIcon(pm)

        self._syncing_ui = True
        for i in range(self._page_count):
            item = QListWidgetItem(placeholder_icon, f"第 {i + 1} 页")
            item.setData(Qt.UserRole, i)
            self.thumb_list.addItem(item)
        self._syncing_ui = False

        self._thumb_queue = deque(range(self._page_count))
        if self._thumb_queue and self._is_thumbs_visible():
            self._thumb_timer.start()

    def _prioritize_visible_thumbnails(self, *, force: bool = False) -> None:
        if self._page_count <= 0:
            return
        if not self._is_thumbs_visible():
            if self._thumb_timer.isActive():
                self._thumb_timer.stop()
            return
        if len(self._thumb_rendered) >= self._page_count:
            self._thumb_queue.clear()
            if self._thumb_timer.isActive():
                self._thumb_timer.stop()
            return
        top_idx = self.thumb_list.indexAt(QPoint(10, 10)).row()
        if top_idx < 0:
            top_idx = self._current_page
        if not force and top_idx == self._last_thumb_top_idx:
            if self._thumb_queue and not self._thumb_timer.isActive():
                self._thumb_timer.start()
            return
        self._last_thumb_top_idx = top_idx
        rendered = self._thumb_rendered
        window = [
            i
            for i in range(max(0, top_idx - 2), min(self._page_count, top_idx + 14))
            if i not in rendered
        ]
        if window:
            window_set = set(window)
            rest = [i for i in self._thumb_queue if i not in window_set and i not in rendered]
            self._thumb_queue = deque(window)
            self._thumb_queue.extend(rest)
        if self._thumb_queue and not self._thumb_timer.isActive():
            self._thumb_timer.start()

    def _render_next_thumbnail_batch(self) -> None:
        if (
            self._pdf_doc is None
            or not HAS_QTPDF
            or not self._thumb_queue
            or not self._is_thumbs_visible()
        ):
            self._thumb_timer.stop()
            return
        rendered_now = 0
        while self._thumb_queue and rendered_now < 2:
            idx = self._thumb_queue.popleft()
            if idx in self._thumb_rendered or idx < 0 or idx >= self.thumb_list.count():
                continue
            self._thumb_rendered.add(idx)
            try:
                pt = self._pdf_doc.pagePointSize(idx)
                ratio = float(pt.height()) / max(1.0, float(pt.width()))
                tw = 96
                th = max(68, min(160, int(round(tw * ratio))))
                raw = self._pdf_doc.render(idx, QSize(tw, th))
                if not raw.isNull():
                    img = apply_eyecare_dark_inversion(raw, invert=self._dark_invert)
                    item = self.thumb_list.item(idx)
                    if item is not None:
                        item.setIcon(QIcon(QPixmap.fromImage(img)))
            except Exception:
                pass
            rendered_now += 1
        if not self._thumb_queue:
            self._thumb_timer.stop()

    def _record_jump_origin(self, origin_page: int) -> None:
        if self._page_count <= 0:
            return
        origin = max(0, min(int(origin_page), self._page_count - 1))
        if not self._jump_back_stack or self._jump_back_stack[-1] != origin:
            self._jump_back_stack.append(origin)
            if len(self._jump_back_stack) > 20:
                del self._jump_back_stack[:-20]
        self._sync_jump_back_ui()

    def _sync_jump_back_ui(self) -> None:
        if not hasattr(self, "btn_jump_back"):
            return
        has_origin = bool(self._jump_back_stack) and self._page_count > 0
        self.btn_jump_back.setVisible(has_origin)
        if hasattr(self, "act_jump_back"):
            self.act_jump_back.setEnabled(has_origin)
        if has_origin:
            origin = self._jump_back_stack[-1]
            self.btn_jump_back.setToolTip(f"返回第 {origin + 1} 页")
        else:
            self.btn_jump_back.setToolTip("返回跳转前页码")

    def jump_to_toc_page(self, page_idx: int) -> None:
        """Jump to a TOC/bookmark page while recording the previous page for quick return."""
        self.go_to_page(page_idx, record_jump_origin=True)

    jump_to_bookmark_page = jump_to_toc_page

    def jump_back_to_last_page(self) -> bool:
        """Return to the page before the most recent TOC/bookmark jump."""
        if self._page_count <= 0:
            self._jump_back_stack.clear()
            self._sync_jump_back_ui()
            return False
        target: int | None = None
        while self._jump_back_stack:
            cand = max(0, min(int(self._jump_back_stack.pop()), self._page_count - 1))
            if cand != self._current_page:
                target = cand
                break
        self._sync_jump_back_ui()
        if target is None:
            return False
        self.go_to_page(target, record_jump_origin=False)
        return True

    jump_back = jump_back_to_last_page

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key_Left and (event.modifiers() & Qt.AltModifier):
            if self.jump_back_to_last_page():
                event.accept()
                return
        super().keyPressEvent(event)

    def _on_thumb_row_selected(self, row: int) -> None:
        if self._syncing_ui or row < 0 or row >= self._page_count:
            return
        self.go_to_page(row, record_jump_origin=(abs(row - self._current_page) >= 2))

    def _on_outline_index_clicked(self, index: QModelIndex) -> None:
        if not index.isValid() or self._bookmark_model is None or not HAS_QTPDF:
            return
        page_val = index.data(QPdfBookmarkModel.Role.Page)
        if isinstance(page_val, int) and 0 <= page_val < self._page_count:
            self.jump_to_toc_page(page_val)

    # ------------------------------------------------------------------ Page Navigation, Modes & Zoom
    def _refresh_cached_page_turn_style(self) -> str:
        style = DEFAULT_PAGE_TURN_STYLE
        store = self._store
        store_id = id(store) if store is not None else 0
        if store is not None:
            get_pref = getattr(store, "get_pref", None)
            if callable(get_pref):
                try:
                    raw = get_pref("reader_turn_style", DEFAULT_PAGE_TURN_STYLE)
                    style = normalize_page_turn_style(raw)
                except Exception:
                    style = DEFAULT_PAGE_TURN_STYLE
        self._cached_turn_style = (store_id, style)
        self._cached_turn_style_rev = int(getattr(store, "_prefs_rev", 0)) if store is not None else 0
        return style

    def invalidate_page_turn_style_cache(self) -> None:
        self._cached_turn_style = None
        self._cached_turn_style_rev = -1

    def set_page_turn_style(self, style: str, *, persist: bool = True) -> str:
        norm = normalize_page_turn_style(style)
        store = self._store
        store_id = id(store) if store is not None else 0
        if norm == "none" and hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
        if persist and store is not None:
            set_pref = getattr(store, "set_pref", None)
            if callable(set_pref):
                try:
                    set_pref("reader_turn_style", norm)
                except Exception:
                    pass
        self._cached_turn_style = (store_id, norm)
        self._cached_turn_style_rev = int(getattr(store, "_prefs_rev", 0)) if store is not None else 0
        return norm

    def _resolve_page_turn_style(self) -> str:
        store = self._store
        store_id = id(store) if store is not None else 0
        store_rev = int(getattr(store, "_prefs_rev", 0)) if store is not None else 0
        cached = self._cached_turn_style
        if cached is not None and cached[0] == store_id and self._cached_turn_style_rev == store_rev:
            return cached[1]
        return self._refresh_cached_page_turn_style()

    def _visible_pdf_book_rect(self) -> QRectF:
        vp_rect = QRectF(self.canvas.viewport().rect())
        rects = self.canvas._layout_page_rects()
        if not rects:
            return vp_rect
        ox = float(self.canvas.horizontalScrollBar().value())
        oy = float(self.canvas.verticalScrollBar().value())
        union = QRectF()
        for _p_idx, rect in rects:
            dr = rect.translated(-ox, -oy)
            union = dr if union.isNull() else union.united(dr)
        clipped = union.intersected(vp_rect)
        if clipped.width() < 40.0 or clipped.height() < 40.0:
            return vp_rect
        return clipped

    @staticmethod
    def _render_viewport_offscreen(vp: QWidget) -> QPixmap:
        w = max(1, int(vp.width()))
        h = max(1, int(vp.height()))
        dpr = max(1.0, float(vp.devicePixelRatioF()))
        pm = QPixmap(max(1, int(round(w * dpr))), max(1, int(round(h * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        vp.render(pm)
        return pm

    def _step_page_with_curl(self, target_page: int, *, direction: int) -> None:
        if self._page_count <= 0:
            self.go_to_page(target_page)
            return
        clamped = max(0, min(int(target_page), self._page_count - 1))
        if clamped == self._current_page:
            return
        vp = self.canvas.viewport()
        style = self._resolve_page_turn_style()
        can_animate = bool(
            self._view_mode in ("pdf_only", "facing")
            and style != "none"
            and self.isVisible()
            and vp.width() >= 120
            and not self._loading_active
        )
        if not can_animate:
            self.go_to_page(clamped)
            return

        self.page_curl_overlay.finish_immediately()
        before_pm = self._render_viewport_offscreen(vp)
        self.go_to_page(clamped)
        if self._loading_active:
            return
        after_pm = self._render_viewport_offscreen(vp)
        book_rect = self._visible_pdf_book_rect()
        self.page_curl_overlay.setGeometry(vp.rect())
        self.page_curl_overlay.raise_()
        paper_bg = QColor(21, 20, 25).name() if self._dark_invert else QColor(250, 248, 244).name()
        paper_border = self._palette["border_strong"] if self._dark_invert else self._palette["page_border"]
        self.page_curl_overlay.start_turn(
            before_pm,
            after_pm,
            book_rect,
            direction=(1 if direction >= 0 else -1),
            style=style,
            is_dual_spread=(self._view_mode == "facing"),
            touch_y_ratio=0.78,
            paper_bg=paper_bg,
            paper_border=paper_border,
            is_dark_paper=self._dark_invert,
        )

    def _on_canvas_page_step(self, delta: int) -> None:
        if delta == 0:
            return
        step = 2 if self._view_mode == "facing" else 1
        self._step_page_with_curl(self._current_page + delta * step, direction=(1 if delta > 0 else -1))

    def prev_page(self) -> bool:
        step = 2 if self._view_mode == "facing" else 1
        if self._current_page > 0:
            self._step_page_with_curl(max(0, self._current_page - step), direction=-1)
            return True
        return False

    def next_page(self) -> bool:
        step = 2 if self._view_mode == "facing" else 1
        if self._current_page + step < self._page_count:
            self._step_page_with_curl(self._current_page + step, direction=1)
            return True
        if self._current_page + 1 < self._page_count:
            self._step_page_with_curl(self._page_count - 1, direction=1)
            return True
        return False

    def go_to_page(self, page_idx: int, *, record_jump_origin: bool = False) -> None:
        if hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
        if self._page_count <= 0:
            self._current_page = 0
            self.page_lbl.setText("第 0 / 0 页")
            self._sync_jump_back_ui()
            return
        clamped = max(0, min(int(page_idx), self._page_count - 1))
        prev_page = self._current_page
        changed = clamped != prev_page
        if record_jump_origin and changed:
            self._record_jump_origin(prev_page)
        self._current_page = clamped
        self._render_gen += 1

        use_large_open_feedback = self._opening_large_pdf
        self._opening_large_pdf = False
        if not use_large_open_feedback and self._loading_active:
            self._cancel_async_page_render()

        self.canvas.set_state(
            page_idx=clamped,
            facing=(self._view_mode == "facing"),
            fit_width=self._fit_width,
            zoom=self._zoom,
            dark_invert=self._dark_invert,
        )

        self._syncing_ui = True
        self.page_slider.setRange(0, max(0, self._page_count - 1))
        self.page_slider.setValue(clamped)
        if 0 <= clamped < self.thumb_list.count():
            self.thumb_list.setCurrentRow(clamped)
        self._syncing_ui = False

        pct = round(((clamped + 1) / max(1, self._page_count)) * 100.0, 1)
        self.page_lbl.setText(f"第 {clamped + 1} / {self._page_count} 页 · {pct:.0f}%")
        self.btn_prev_page.setEnabled(clamped > 0)
        self.btn_next_page.setEnabled(clamped + 1 < self._page_count)

        self._prioritize_visible_thumbnails()
        self._refresh_reflow_pane()
        if use_large_open_feedback and not self.canvas.are_visible_pages_cached():
            self._begin_async_page_render(
                "正在加载大型 PDF 文档…",
                meta=f"{self._page_count} 页 · {_format_file_size(self._file_size)}",
            )
        else:
            self._schedule_adjacent_page_prefetch()
        self._schedule_progress_save()
        if changed:
            self.page_changed.emit(clamped)
        self.progress_changed.emit(pct)

    def _on_page_slider_changed(self, val: int) -> None:
        if self._syncing_ui or self._page_count <= 0:
            return
        self.go_to_page(val)

    def set_view_mode(self, mode: str) -> None:
        if mode not in ("dual_reflow", "pdf_only", "facing"):
            return
        if hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
        self._view_mode = mode
        self._render_gen += 1
        if self._loading_active:
            self._cancel_async_page_render()
        self._syncing_ui = True
        self.view_mode_segment.set_current(mode, emit=False)
        self._syncing_ui = False

        self.reflow_pane.setVisible(mode == "dual_reflow")
        self.canvas.set_state(
            page_idx=self._current_page,
            facing=(mode == "facing"),
        )
        if mode == "dual_reflow":
            self._refresh_reflow_pane()
        self._schedule_adjacent_page_prefetch()
        self._schedule_progress_save()

    def set_zoom(self, factor: float, *, fit_width: bool = False) -> None:
        if hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
        self._zoom = max(MIN_ZOOM, min(MAX_ZOOM, float(factor)))
        self._fit_width = bool(fit_width)
        self._render_gen += 1
        self.btn_fit_width.setChecked(self._fit_width)
        self.btn_zoom_reset.setText(f"{int(round(self._zoom * 100))}%")
        self.canvas.set_state(fit_width=self._fit_width, zoom=self._zoom)
        if (
            self._page_count > 0
            and self._zoom >= HIGH_ZOOM_LOADING_THRESHOLD
            and not self.canvas.are_visible_pages_cached()
        ):
            self._begin_async_page_render(
                "正在渲染高倍率矢量页面…",
                meta=f"{int(round(self._zoom * 100))}%",
            )
        else:
            if self._loading_active:
                self._cancel_async_page_render()
            self._schedule_adjacent_page_prefetch()
        self._schedule_progress_save()

    def _on_fit_width_clicked(self, checked: bool) -> None:
        self.set_zoom(1.0 if checked else self._zoom, fit_width=bool(checked))

    def set_dark_invert(self, enabled: bool) -> None:
        if hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
        self._dark_invert = bool(enabled)
        self._render_gen += 1
        if self._loading_active:
            self._cancel_async_page_render()
        if self.btn_dark_invert.isChecked() != self._dark_invert:
            self.btn_dark_invert.setChecked(self._dark_invert)
        self.canvas.set_state(dark_invert=self._dark_invert)
        self._apply_reflow_style()
        self._refresh_reflow_pane()
        # Re-tint thumbnails lazily to match current dark_invert state
        self._thumb_rendered.clear()
        self._last_thumb_top_idx = -1
        self._thumb_queue = deque(range(self._page_count))
        self._prioritize_visible_thumbnails(force=True)
        self._schedule_adjacent_page_prefetch()

    # ------------------------------------------------------------------ Reflowed Plain-Text Companion Pane (Plan 09)
    def set_reflow_font_size(self, px: int) -> None:
        self._reflow_font_px = max(13, min(28, int(px)))
        self._refresh_reflow_pane()

    def _apply_reflow_style(self) -> None:
        pal = self._palette
        bg = pal["reflow_bg"]
        fg = pal["reflow_text"]
        border = pal["border"]
        self.reflow_pane.setStyleSheet(
            f"QFrame#ebookPdfReflowPane {{ background: {bg}; border-left: 1px solid {border}; }}"
        )
        self.reflow_browser.setStyleSheet(
            f"QTextBrowser {{ background: {bg}; color: {fg}; border: none; }}"
        )

    def extract_page_text(self, page_idx: int) -> str:
        """Extract plain text for ``page_idx`` via ``QPdfDocument.getAllText(page_idx)`` with bounded LRU caching."""
        if page_idx in self._page_text_cache:
            if hasattr(self._page_text_cache, "move_to_end"):
                self._page_text_cache.move_to_end(page_idx)
            return self._page_text_cache[page_idx]
        text = ""
        if self._pdf_doc is not None and HAS_QTPDF and 0 <= page_idx < self._page_count:
            try:
                sel = self._pdf_doc.getAllText(page_idx)
                if sel is not None:
                    text = str(sel.text() or "")
            except Exception:
                text = ""
        self._page_text_cache[page_idx] = text
        if hasattr(self._page_text_cache, "move_to_end"):
            self._page_text_cache.move_to_end(page_idx)
        max_pages = max(1, int(self._MAX_PAGE_TEXT_CACHE_PAGES))
        while len(self._page_text_cache) > max_pages:
            self._page_text_cache.popitem(last=False)
        return text

    def current_page_reflow_paragraphs(self) -> list[str]:
        return normalize_reflow_paragraphs(self.extract_page_text(self._current_page))

    def _refresh_reflow_pane(self) -> None:
        if self._page_count <= 0:
            self.reflow_page_badge.set_badge("第 0 页", "muted")
            self.reflow_browser.setPlainText("打开 PDF 后，此处自动同步提取当前页可重排正文。")
            return

        self.reflow_page_badge.set_badge(f"第 {self._current_page + 1} 页", "accent")
        raw_txt = self.extract_page_text(self._current_page)
        paragraphs = normalize_reflow_paragraphs(raw_txt)

        doc = self.reflow_browser.document()
        doc.clear()
        doc.setDocumentMargin(4.0)

        base_font = QFont("Microsoft YaHei")
        base_font.setPixelSize(self._reflow_font_px)
        doc.setDefaultFont(base_font)

        cur = QTextCursor(doc)
        cur.beginEditBlock()

        if not paragraphs:
            m_fmt = QTextCharFormat()
            m_fmt.setFont(base_font)
            m_fmt.setForeground(QColor(self._palette["reflow_muted"]))
            cur.setCharFormat(m_fmt)
            cur.insertText("当前页未提取到可重排文本（可能为扫描图片页或空白页）。")
        else:
            b_fmt = QTextBlockFormat()
            b_fmt.setTextIndent(float(self._reflow_font_px * 2.0))
            b_fmt.setBottomMargin(float(max(10, int(self._reflow_font_px * 0.65))))
            b_fmt.setLineHeight(178.0, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            c_fmt = QTextCharFormat()
            c_fmt.setFont(base_font)
            c_fmt.setForeground(QColor(self._palette["reflow_text"]))

            for idx, para in enumerate(paragraphs):
                if idx > 0:
                    cur.insertBlock()
                cur.setBlockFormat(b_fmt)
                cur.setCharFormat(c_fmt)
                cur.insertText(para)

        cur.endEditBlock()
        self.reflow_browser.verticalScrollBar().setValue(0)
        self._highlight_keyword_in_reflow()

    def _highlight_keyword_in_reflow(self) -> None:
        kw = self.search_edit.text().strip()
        if not kw:
            self.reflow_browser.setExtraSelections([])
            return
        doc = self.reflow_browser.document()
        plain = doc.toPlainText()
        kw_low = kw.lower()
        plain_low = plain.lower()
        sels: list[QTextEdit.ExtraSelection] = []
        pos = plain_low.find(kw_low)
        while pos >= 0 and len(sels) < 120:
            es = QTextEdit.ExtraSelection()
            c = QTextCursor(doc)
            c.setPosition(pos)
            c.setPosition(pos + len(kw), QTextCursor.MoveMode.KeepAnchor)
            es.cursor = c
            fmt = QTextCharFormat()
            bg = QColor(231, 216, 185, 95 if self._palette.get("is_dark") == "1" else 160)
            fmt.setBackground(bg)
            es.format = fmt
            sels.append(es)
            pos = plain_low.find(kw_low, pos + max(1, len(kw)))
        self.reflow_browser.setExtraSelections(sels)

    # ------------------------------------------------------------------ In-Document Keyword Search
    def _cancel_search_jobs(self) -> None:
        self._search_gen += 1
        if hasattr(self, "_search_debounce_timer") and _qt_valid(self._search_debounce_timer):
            self._search_debounce_timer.stop()
        if hasattr(self, "_search_scan_timer") and _qt_valid(self._search_scan_timer):
            self._search_scan_timer.stop()
        self._search_pending_jump_dir = 0

    def _on_search_text_changed(self, text: str) -> None:
        kw = text.strip()
        self._cancel_search_jobs()
        if not kw:
            self._search_pending_keyword = ""
            self._search_active_keyword = ""
            self._search_scan_page = 0
            self._search_matches.clear()
            self._search_rects_by_page.clear()
            self._search_cursor = -1
            self.search_match_lbl.hide()
            self.canvas.set_search_highlights({})
            if self._search_model is not None and HAS_QTPDF:
                try:
                    self._search_model.setSearchString("")
                except Exception:
                    pass
            self._highlight_keyword_in_reflow()
            return
        self._search_pending_keyword = kw
        self._highlight_keyword_in_reflow()
        self._search_debounce_timer.start(self._search_debounce_ms)

    def _on_search_debounce_timeout(self) -> None:
        if not _qt_valid(self):
            return
        kw = self._search_pending_keyword or self.search_edit.text().strip()
        if not kw:
            return
        self._rebuild_search_matches(kw)

    def _rebuild_search_matches(self, keyword: str) -> None:
        self._cancel_search_jobs()
        self._search_matches.clear()
        self._search_rects_by_page.clear()
        self._search_cursor = -1
        self._search_scan_page = 0
        self._search_active_keyword = keyword
        if self._page_count <= 0 or not keyword:
            self.canvas.set_search_highlights({})
            return

        if self._search_model is not None and HAS_QTPDF:
            try:
                self._search_model.setSearchString(keyword)
            except Exception:
                pass

        self._run_search_scan_slice(self._search_gen)

    def _run_search_scan_slice(self, expected_gen: int | None = None) -> None:
        if not _qt_valid(self):
            return
        gen = self._search_gen if expected_gen is None else expected_gen
        if gen != self._search_gen or self._page_count <= 0 or not self._search_active_keyword:
            if _qt_valid(self._search_scan_timer):
                self._search_scan_timer.stop()
            return

        kw_low = self._search_active_keyword.lower()
        start_p = self._search_scan_page
        end_p = min(self._page_count, start_p + max(1, int(self._search_chunk_pages)))
        prev_match_count = len(self._search_matches)
        rects_added = False

        for p_idx in range(start_p, end_p):
            page_rects: list[QRectF] = []
            if self._search_model is not None and HAS_QTPDF:
                try:
                    links = self._search_model.resultsOnPage(p_idx) or []
                    for lnk in links:
                        for r in lnk.rectangles():
                            page_rects.append(QRectF(r))
                except Exception:
                    page_rects = []
            if page_rects:
                self._search_rects_by_page[p_idx] = page_rects
                rects_added = True
                for m_i in range(len(page_rects)):
                    self._search_matches.append((p_idx, m_i))
            else:
                txt = self.extract_page_text(p_idx).lower()
                cnt = txt.count(kw_low)
                for m_i in range(cnt):
                    self._search_matches.append((p_idx, m_i))

        self._search_scan_page = end_p
        finished = self._search_scan_page >= self._page_count

        if rects_added or finished:
            self.canvas.set_search_highlights(dict(self._search_rects_by_page))

        if finished:
            self._highlight_keyword_in_reflow()
            if self._search_matches:
                if self._search_cursor < 0:
                    self._search_cursor = 0
                if self._search_pending_jump_dir != 0 and prev_match_count == 0:
                    target_page, _m = self._search_matches[self._search_cursor]
                    self._search_pending_jump_dir = 0
                    self.search_match_lbl.setText(f"{self._search_cursor + 1}/{len(self._search_matches)}")
                    self.search_match_lbl.show()
                    self.go_to_page(target_page, record_jump_origin=(abs(target_page - self._current_page) >= 2))
                else:
                    self.search_match_lbl.setText(f"{self._search_cursor + 1}/{len(self._search_matches)}")
                    self.search_match_lbl.show()
            else:
                self.search_match_lbl.setText("0/0")
                self.search_match_lbl.show()
            self._search_pending_jump_dir = 0
            return

        if len(self._search_matches) > prev_match_count:
            if self._search_pending_jump_dir != 0 and prev_match_count == 0:
                self._search_cursor = 0
                target_page, _m = self._search_matches[0]
                self._search_pending_jump_dir = 0
                self.search_match_lbl.setText(f"1/{len(self._search_matches)}…")
                self.search_match_lbl.show()
                self.go_to_page(target_page, record_jump_origin=(abs(target_page - self._current_page) >= 2))
            else:
                cur_disp = (self._search_cursor + 1) if self._search_cursor >= 0 else 1
                self.search_match_lbl.setText(f"{cur_disp}/{len(self._search_matches)}…")
                self.search_match_lbl.show()

        self._search_scan_timer.start(0)

    def find_next_match(self) -> bool:
        kw = self.search_edit.text().strip()
        if not kw:
            return False
        if self._search_debounce_timer.isActive() or self._search_active_keyword != kw:
            self._rebuild_search_matches(kw)
        elif not self._search_matches and not self._search_scan_timer.isActive():
            self._rebuild_search_matches(kw)
        if not self._search_matches:
            if self._search_scan_timer.isActive():
                self._search_pending_jump_dir = 1
            return False
        self._search_cursor = (self._search_cursor + 1) % len(self._search_matches)
        target_page, _m = self._search_matches[self._search_cursor]
        suffix = "…" if self._search_scan_timer.isActive() else ""
        self.search_match_lbl.setText(f"{self._search_cursor + 1}/{len(self._search_matches)}{suffix}")
        self.search_match_lbl.show()
        self.go_to_page(target_page, record_jump_origin=(abs(target_page - self._current_page) >= 2))
        return True

    def find_prev_match(self) -> bool:
        kw = self.search_edit.text().strip()
        if not kw:
            return False
        if self._search_debounce_timer.isActive() or self._search_active_keyword != kw:
            self._rebuild_search_matches(kw)
        elif not self._search_matches and not self._search_scan_timer.isActive():
            self._rebuild_search_matches(kw)
        if not self._search_matches:
            if self._search_scan_timer.isActive():
                self._search_pending_jump_dir = -1
            return False
        self._search_cursor = (self._search_cursor - 1) % len(self._search_matches)
        target_page, _m = self._search_matches[self._search_cursor]
        suffix = "…" if self._search_scan_timer.isActive() else ""
        self.search_match_lbl.setText(f"{self._search_cursor + 1}/{len(self._search_matches)}{suffix}")
        self.search_match_lbl.show()
        self.go_to_page(target_page, record_jump_origin=(abs(target_page - self._current_page) >= 2))
        return True

    # ------------------------------------------------------------------ Reflow Exports (TXT / EPUB / Current Page MD)
    def build_reflow_book_document(self):
        """Assemble a complete ``BookDocument`` from all PDF pages' reflowed plain text."""
        from ...core.ebook_ast import BookDocument, BookMetadata, ChapterNode

        chapters: list[ChapterNode] = []
        chunk_size = 10
        total = max(1, self._page_count)
        for start_p in range(0, total, chunk_size):
            end_p = min(total, start_p + chunk_size)
            paras: list[str] = []
            for p_i in range(start_p, end_p):
                p_paras = normalize_reflow_paragraphs(self.extract_page_text(p_i))
                if p_paras:
                    paras.extend(p_paras)
            title = f"第 {start_p + 1} 页" if end_p - start_p == 1 else f"第 {start_p + 1}–{end_p} 页"
            chapters.append(
                ChapterNode(
                    index=len(chapters),
                    title=title,
                    content_text="\n\n".join(paras),
                )
            )
        meta = BookMetadata(
            title=self._book_title,
            book_id=self._book_id,
            format_hint="pdf",
        )
        return BookDocument(metadata=meta, chapters=chapters)

    def _on_top_export_clicked(self) -> None:
        if self.isSignalConnected(QMetaMethod.fromSignal(self.export_requested)):
            self.export_requested.emit("pdf")
            return
        menu = QMenu(self)
        try:
            for fmt, label in (
                ("txt", "导出为 TXT 纯文本"),
                ("epub", "重排导出为 EPUB"),
                ("md", "导出为 Markdown"),
                ("pdf", "另存或重排导出 PDF"),
            ):
                act = menu.addAction(label)
                act.triggered.connect(lambda _c=False, f=fmt: self._trigger_quick_export(f))
            menu.exec(self.btn_export.mapToGlobal(QPoint(0, self.btn_export.height() + 4)))
        finally:
            menu.deleteLater()

    def _trigger_quick_export(self, fmt: str) -> None:
        if fmt == "txt":
            self.export_whole_txt()
        elif fmt == "epub":
            self.export_reflow_epub()
        elif fmt == "md":
            self.export_current_page_md()
        else:
            self.export_requested.emit(fmt)

    def _protected_export_paths(
        self,
        extra: Iterable[Path | str | None] | None = None,
    ) -> list[Path]:
        paths: list[Path] = []
        if self._file_path is not None:
            paths.append(self._file_path)
        for item in extra or ():
            if item:
                paths.append(Path(os.fspath(item)))
        return paths

    @staticmethod
    def _format_export_error(exc: BaseException) -> str:
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", None)):
            if isinstance(exc, ExportWriteError) and exc.strerror:
                return str(exc.strerror)
            return "磁盘空间不足，导出未完成；已清理临时文件，原有文件未改动"
        if isinstance(exc, ExportWriteError) and exc.strerror:
            return str(exc.strerror)
        return str(exc) or exc.__class__.__name__

    def export_current_page_md(
        self,
        out_path: Path | str | None = None,
        *,
        protected_paths: Iterable[Path | str | None] | None = None,
    ) -> Path | None:
        """Export the current PDF page's reflowed text atomically to a clean Markdown file."""
        target: Path
        if out_path is not None:
            target = Path(out_path)
        else:
            default_dir = _settings.default_download_dir() / "Ebooks"
            default_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r'[<>:"/\\|?*]+', "_", self._book_title).strip() or "PDF文档"
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                "导出当前页 Markdown",
                str(default_dir / f"{safe}-第{self._current_page + 1}页.md"),
                "Markdown (*.md)",
            )
            if not chosen:
                return None
            target = Path(chosen)

        paras = self.current_page_reflow_paragraphs()
        lines = [
            f"# {self._book_title} · 第 {self._current_page + 1} 页",
            "",
        ]
        if paras:
            for p in paras:
                lines.append(p)
                lines.append("")
        else:
            lines.append("> 当前页未提取到可重排文本。")
            lines.append("")
        payload = "\n".join(lines).encode("utf-8")
        try:
            saved = atomic_write_export_bytes(
                payload,
                target,
                protected_paths=self._protected_export_paths(protected_paths),
                validator=validate_utf8_text_file,
            )
        except (ExportWriteError, OSError, ValueError) as exc:
            msg = self._format_export_error(exc)
            self._last_export_error = msg
            self.reflow_status_lbl.setText(f"导出失败：{msg}")
            self.reflow_status_lbl.show()
            return None
        self._last_export_error = ""
        self.reflow_status_lbl.setText(f"已导出：{saved.name}")
        self.reflow_status_lbl.show()
        return saved

    export_current_page_markdown = export_current_page_md

    def export_whole_txt(
        self,
        out_path: Path | str | None = None,
        *,
        protected_paths: Iterable[Path | str | None] | None = None,
    ) -> Path | None:
        """Export the entire PDF's reflowed text atomically to UTF-8 TXT."""
        target: Path
        if out_path is not None:
            target = Path(out_path)
            doc = self.build_reflow_book_document()
            try:
                saved = self._write_doc_export_sync(doc, target, "txt", protected_paths=protected_paths)
            except (ExportWriteError, OSError, ValueError) as exc:
                msg = self._format_export_error(exc)
                self._last_export_error = msg
                self.reflow_status_lbl.setText(f"导出失败：{msg}")
                self.reflow_status_lbl.show()
                return None
            self._last_export_error = ""
            self.reflow_status_lbl.setText(f"已导出：{saved.name}")
            self.reflow_status_lbl.show()
            return saved

        default_dir = _settings.default_download_dir() / "Ebooks"
        default_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r'[<>:"/\\|?*]+', "_", self._book_title).strip() or "PDF文档"
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "导出整书 TXT",
            str(default_dir / f"{safe}.txt"),
            "纯文本 (*.txt)",
        )
        if not chosen:
            return None
        target = Path(chosen)
        self._run_async_doc_export(target, "txt", protected_paths=protected_paths)
        return target

    def export_reflow_epub(
        self,
        out_path: Path | str | None = None,
        *,
        protected_paths: Iterable[Path | str | None] | None = None,
    ) -> Path | None:
        """Reflow and export the entire PDF into a standard EPUB 3 package."""
        target: Path
        if out_path is not None:
            target = Path(out_path)
            doc = self.build_reflow_book_document()
            try:
                saved = self._write_doc_export_sync(doc, target, "epub", protected_paths=protected_paths)
            except (ExportWriteError, OSError, ValueError) as exc:
                msg = self._format_export_error(exc)
                self._last_export_error = msg
                self.reflow_status_lbl.setText(f"导出失败：{msg}")
                self.reflow_status_lbl.show()
                return None
            self._last_export_error = ""
            self.reflow_status_lbl.setText(f"已导出：{saved.name}")
            self.reflow_status_lbl.show()
            return saved

        default_dir = _settings.default_download_dir() / "Ebooks"
        default_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r'[<>:"/\\|?*]+', "_", self._book_title).strip() or "PDF文档"
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "重排导出 EPUB",
            str(default_dir / f"{safe}.epub"),
            "EPUB 电子书 (*.epub)",
        )
        if not chosen:
            return None
        target = Path(chosen)
        self._run_async_doc_export(target, "epub", protected_paths=protected_paths)
        return target

    def _write_doc_export_sync(
        self,
        doc,
        target: Path,
        fmt: str,
        *,
        protected_paths: Iterable[Path | str | None] | None = None,
    ) -> Path:
        protected = self._protected_export_paths(protected_paths)
        try:
            from ...core.ebook_ast import ExportOptions
            from ...core.ebook_exporter import export_book

            opts = ExportOptions(fmt=fmt)
            return export_book(doc, target, options=opts, protected_paths=protected)
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", None)):
                raise ExportWriteError(
                    errno.ENOSPC,
                    "磁盘空间不足，导出未完成；已清理临时文件，原有文件未改动",
                    os.fspath(target),
                ) from exc
            raise
        except Exception:
            if fmt != "txt":
                raise
            chunks = [f"《{self._book_title}》", ""]
            for ch in getattr(doc, "chapters", None) or []:
                chunks.append(str(getattr(ch, "title", "")))
                chunks.append(str(getattr(ch, "content_text", "")))
                chunks.append("")
            payload = "\n".join(chunks).encode("utf-8")
            return atomic_write_export_bytes(
                payload,
                target,
                protected_paths=protected,
                validator=validate_utf8_text_file,
            )

    def _run_async_doc_export(
        self,
        target: Path,
        fmt: str,
        *,
        protected_paths: Iterable[Path | str | None] | None = None,
    ) -> None:
        if self._export_worker is not None:
            return
        # Extract text on the QPdfDocument-owning thread first, then write EPUB/TXT off the GUI thread
        doc = self.build_reflow_book_document()
        protected = self._protected_export_paths(protected_paths)
        self.reflow_status_lbl.setText(f"正在导出 {target.name} …")
        self.reflow_status_lbl.show()

        def _job(_stop):
            return self._write_doc_export_sync(doc, target, fmt, protected_paths=protected)

        worker = FnWorker(_job, parent=None)
        self._live_workers.add(worker)

        def _on_done(res, err, w: FnWorker = worker) -> None:
            release(w)
            if not _qt_valid(self) or not _qt_valid(self.reflow_status_lbl):
                return
            self._live_workers.discard(w)
            if self._export_worker is w:
                self._export_worker = None
            if err:
                msg = self._format_export_error(err) if isinstance(err, BaseException) else str(err)
                self._last_export_error = msg
                self.reflow_status_lbl.setText(f"导出失败：{msg[:60]}")
            elif res is not None:
                self._last_export_error = ""
                self.reflow_status_lbl.setText(f"已导出：{Path(res).name}")

        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            _on_done,
            Qt.QueuedConnection,
        )
        self._export_worker = worker
        worker.start()

    # ------------------------------------------------------------------ Debounced Progress & Resource Cleanup
    def _schedule_progress_save(self) -> None:
        if self._store is not None and self._book_id:
            self._save_timer.start(PROGRESS_DEBOUNCE_MS)

    def flush_progress(self) -> None:
        """Immediately flush current page, zoom, and elapsed reading seconds to ``EbookStore``."""
        self._save_timer.stop()
        if self._store is None or not self._book_id or self._page_count <= 0:
            return
        save_fn = getattr(self._store, "save_progress", None)
        if not callable(save_fn):
            return
        now = time.monotonic()
        elapsed = max(0, min(300, int(now - self._last_flush_ts)))
        self._last_flush_ts = now
        pct = round(((self._current_page + 1) / max(1, self._page_count)) * 100.0, 1)
        try:
            save_fn(
                self._book_id,
                chapter_index=0,
                page_index=self._current_page,
                total_pages=self._page_count,
                char_offset=0,
                scroll_ratio=0.0,
                progress_pct=pct,
                layout_mode=self._view_mode,
                zoom_factor=self._zoom,
                add_reading_seconds=elapsed,
            )
        except Exception:
            pass

    def _on_back_clicked(self) -> None:
        self.flush_progress()
        self.back_requested.emit()

    def close_book(self) -> None:
        """Flush progress, stop thumbnail timer, cancel export worker, and release QPdfDocument file lock."""
        self.flush_progress()
        if hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
        self._render_gen += 1
        self._opening_large_pdf = False
        self._cancel_async_page_render()
        self._cancel_search_jobs()
        self._search_pending_keyword = ""
        self._search_active_keyword = ""
        self._search_scan_page = 0
        self._search_rects_by_page.clear()
        self._neighbor_prefetch_timer.stop()
        self._neighbor_prefetch_queue.clear()
        self._thumb_timer.stop()
        self._thumb_queue.clear()
        self._thumb_rendered.clear()
        self._last_thumb_top_idx = -1
        self._cached_turn_style = None
        self._cached_turn_style_rev = -1
        if self._export_worker is not None:
            self._live_workers.discard(self._export_worker)
            self._export_worker.cancel()
            disconnect_all(self._export_worker.done)
            release(self._export_worker)
            self._export_worker = None
        if self._search_model is not None and HAS_QTPDF:
            try:
                self._search_model.setSearchString("")
            except Exception:
                pass
        if self._pdf_doc is not None and HAS_QTPDF:
            try:
                self._pdf_doc.close()
            except Exception:
                pass
        if self._pdf_buf is not None:
            try:
                self._pdf_buf.close()
                self._pdf_buf.deleteLater()
            except Exception:
                pass
            self._pdf_buf = None
        self._pdf_raw = None
        self._pixmap_cache.clear()
        self._page_text_cache.clear()
        self._search_matches.clear()
        self._search_cursor = -1
        self._jump_back_stack.clear()
        self._page_count = 0
        self._current_page = 0
        self._file_path = None
        self._book_id = ""
        self.thumb_list.clear()
        self._sync_jump_back_ui()

    close_pdf = close_book

    def shutdown(self) -> None:
        self.close_book()
        if hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
        self.loading_pulse.shutdown()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.close_book()
        if hasattr(self, "page_curl_overlay"):
            self.page_curl_overlay.finish_immediately()
        self.loading_pulse.shutdown()
        super().closeEvent(event)


__all__ = [
    "HAS_QTPDF",
    "HIGH_ZOOM_LOADING_THRESHOLD",
    "LARGE_PDF_BYTES_THRESHOLD",
    "LARGE_PDF_PAGE_THRESHOLD",
    "PDF_CACHE_BUDGET_BYTES",
    "apply_eyecare_dark_inversion",
    "contrast_ratio",
    "normalize_reflow_paragraphs",
    "pdf_reader_palette",
    "PdfVectorCanvas",
    "EbookPdfView",
]

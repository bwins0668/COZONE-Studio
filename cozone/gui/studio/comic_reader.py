"""The comic reader (v0.93): one page, two pages, or a continuous strip.  Decodes only what is near the screen."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import time

from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...core.comic_models import ComicError, PageRef
from ..qthreads import disconnect_all
from .section_kit import ElidedLabel, PictureQueue, StateLine
from .theme import _SVG_PATHS, mono_font, studio_theme
from .widgets import _bind_theme_changed

MODES = (("single", "单页"), ("double", "双页"), ("strip", "连续滚动"))
FITS = (("width", "适合宽度"), ("height", "适合高度"), ("original", "原始大小"))
BUDGET = 128 << 20
TEXTURE_CACHE_MAX_PAGES = 16
TEXTURE_CACHE_MAX_BYTES = BUDGET
PREFETCH_BEHIND_PAGES = 1
PREFETCH_AHEAD_PAGES = 4
PREFETCH_CONCURRENCY = 6
SAVE_MS = 800
END_AGAIN_S = (0.6, 8.0)                  # (one spin of the wheel must not skip a chapter)
_GAP = 8
STRIP_W = 860.0
_HOVER_SHOW_Y = 36
_HOVER_HIDE_Y = 56


def _relative_luminance(color: QColor) -> float:
    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(color.redF()) + 0.7152 * _lin(color.greenF()) + 0.0722 * _lin(color.blueF())


def _contrast_ratio(fg: QColor, bg: QColor) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_wcag_contrast(fg: QColor, bg: QColor, min_ratio: float = 4.5) -> QColor:
    out = QColor(fg)
    if _contrast_ratio(out, bg) >= min_ratio:
        return out
    bg_lum = _relative_luminance(bg)
    target = QColor(0, 0, 0) if bg_lum >= 0.179 else QColor(255, 255, 255)
    lo, hi = 0.0, 1.0
    for _ in range(14):
        mid = (lo + hi) * 0.5
        cand = QColor(
            int(round(out.red() + (target.red() - out.red()) * mid)),
            int(round(out.green() + (target.green() - out.green()) * mid)),
            int(round(out.blue() + (target.blue() - out.blue()) * mid)),
            out.alpha(),
        )
        if _contrast_ratio(cand, bg) >= min_ratio:
            hi = mid
        else:
            lo = mid
    return QColor(
        int(round(out.red() + (target.red() - out.red()) * hi)),
        int(round(out.green() + (target.green() - out.green()) * hi)),
        int(round(out.blue() + (target.blue() - out.blue()) * hi)),
        out.alpha(),
    )


def _placeholder_text_color() -> QColor:
    return _ensure_wcag_contrast(studio_theme.color("muted"), studio_theme.color("card2"), 4.5)


@dataclass(slots=True)
class _CachedPageTexture:
    pixmap: QPixmap
    image: QImage
    size_bytes: int
    decode_size: tuple[int, int]


class _PageTextureCache:
    """Bounded LRU page texture cache (QPixmap + QImage) with viewport/prefetch window eviction."""

    def __init__(
        self,
        *,
        max_pages: int = TEXTURE_CACHE_MAX_PAGES,
        max_bytes: int = TEXTURE_CACHE_MAX_BYTES,
    ) -> None:
        self._entries: OrderedDict[int, _CachedPageTexture] = OrderedDict()
        self._max_pages = max(2, int(max_pages))
        self._max_bytes = max(1 << 20, int(max_bytes))
        self._bytes = 0

    @property
    def max_pages(self) -> int:
        return self._max_pages

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def bytes_used(self) -> int:
        return self._bytes

    def __len__(self) -> int:
        return len(self._entries)

    def set_limits(self, *, max_pages: int | None = None, max_bytes: int | None = None) -> list[int]:
        if max_pages is not None:
            self._max_pages = max(2, int(max_pages))
        if max_bytes is not None:
            self._max_bytes = max(1 << 20, int(max_bytes))
        return self.evict(keep=set())

    def peek(self, index: int) -> _CachedPageTexture | None:
        return self._entries.get(index)

    def get(self, index: int) -> _CachedPageTexture | None:
        entry = self._entries.get(index)
        if entry is not None:
            self._entries.move_to_end(index)
        return entry

    def put(
        self,
        index: int,
        image: QImage,
        decode_size: tuple[int, int],
        *,
        keep: set[int],
        window: set[int] | None = None,
    ) -> list[int]:
        if image.isNull():
            return []
        old = self._entries.pop(index, None)
        if old is not None:
            self._bytes -= old.size_bytes
        pm = QPixmap.fromImage(image)
        nbytes = max(1, int(image.sizeInBytes()))
        self._entries[index] = _CachedPageTexture(pm, image, nbytes, decode_size)
        self._entries.move_to_end(index)
        self._bytes += nbytes
        return self.evict(keep=keep | {index}, window=window)

    def evict(self, *, keep: set[int], window: set[int] | None = None) -> list[int]:
        evicted: list[int] = []
        if window is not None:
            protected = keep | window
            for k in list(self._entries.keys()):
                if k not in protected:
                    ent = self._entries.pop(k)
                    self._bytes -= ent.size_bytes
                    evicted.append(k)
        for k in list(self._entries.keys()):
            if len(self._entries) <= self._max_pages and self._bytes <= self._max_bytes:
                break
            if k in keep:
                continue
            ent = self._entries.pop(k)
            self._bytes -= ent.size_bytes
            evicted.append(k)
        return evicted

    def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0


class ComicCanvas(QAbstractScrollArea):
    """Lays the pages out and paints them.  ``current`` is the page at the top of the view."""

    page_changed = Signal(int)
    end_reached = Signal(int)                # +1 past the last page, -1 before the first

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFrameShape(QAbstractScrollArea.NoFrame)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("漫画页面")
        self.mode, self.fit, self.rtl, self.zoom = "single", "height", False, 1.0
        self.spread_offset = False
        self.pages: list[PageRef] = []
        self.current = 0
        self._sizes: dict[int, tuple[int, int]] = {}
        self._rects: list[tuple[int, QRectF]] = []
        self._queue: PictureQueue | None = None
        self._textures = _PageTextureCache()
        self._chapter_gen = 0
        self._shut = False
        self._unbind_theme: Callable[[], None] | None = None
        self._decode_size = (0, 0)
        self._busy = False
        self.verticalScrollBar().valueChanged.connect(self._scrolled)
        self.horizontalScrollBar().valueChanged.connect(lambda _v: self.viewport().update())
        self._resized = QTimer(self)
        self._resized.setSingleShot(True)
        self._resized.setInterval(150)
        self._resized.timeout.connect(self._redecode)
        _bind_theme_changed(self, "apply_theme")

    # ------------------------------------------------------------ theme & cache api
    def apply_theme(self) -> None:
        if self._shut:
            return
        self.viewport().update()
        self.update()

    @property
    def chapter_generation(self) -> int:
        return self._chapter_gen

    @property
    def texture_cache_max_pages(self) -> int:
        return self._textures.max_pages

    @property
    def texture_cache_max_bytes(self) -> int:
        return self._textures.max_bytes

    def texture_cache_count(self) -> int:
        return len(self._textures)

    def texture_cache_bytes(self) -> int:
        return self._textures.bytes_used

    def cached_pixmap(self, index: int) -> QPixmap | None:
        ent = self._textures.peek(index)
        return ent.pixmap if ent is not None else None

    def cached_image(self, index: int) -> QImage | None:
        ent = self._textures.peek(index)
        return ent.image if ent is not None else None

    def set_texture_cache_limits(self, *, max_pages: int | None = None, max_bytes: int | None = None) -> None:
        self._textures.set_limits(max_pages=max_pages, max_bytes=max_bytes)
        if self._queue is not None and max_bytes is not None:
            self._queue._budget = self._textures.max_bytes
        if self.pages:
            shown, _near, retain_window = self._compute_window()
            self._evict_far_pages(shown, retain_window)

    # ------------------------------------------------------------ content
    def open(self, pages: list[PageRef], read: Callable, start: int = 0) -> None:
        self._shut = False
        if self._unbind_theme is None:
            _bind_theme_changed(self, "apply_theme")
        self.close_pages()
        self._chapter_gen += 1
        gen = self._chapter_gen
        self.pages = list(pages)
        self._sizes.clear()
        self.current = max(0, min(int(start), len(self.pages) - 1)) if self.pages else 0
        page_tuple = tuple(self.pages)

        def _guarded_read(idx: int, stop, p=page_tuple, expected_gen=gen) -> bytes:
            if stop() or self._shut or expected_gen != self._chapter_gen:
                raise ComicError("已切换章节", "cancelled")
            return read(p[idx], stop)

        queue = PictureQueue(
            _guarded_read,
            limit=PREFETCH_CONCURRENCY,
            budget=self._textures.max_bytes,
            raw_budget=64 << 20,
            parent=self,
        )
        self._queue = queue
        queue.ready.connect(lambda idx, g=gen, src_q=queue: self._loaded(idx, chapter_gen=g, source_queue=src_q))
        queue.failed.connect(lambda idx, txt, g=gen, src_q=queue: self._on_page_failed(idx, txt, chapter_gen=g, source_queue=src_q))
        self._decode_size = self._target_size()
        queue.size = self._decode_size
        self._relayout()
        self._go(self.current)

    def close_pages(self) -> None:
        self._chapter_gen += 1
        self._resized.stop()
        q = self._queue
        self._queue = None
        if q is not None:
            disconnect_all(q.ready)
            disconnect_all(q.failed)
            q.close()
            q.deleteLater()
        self._textures.clear()
        self._sizes.clear()
        self.pages, self._rects = [], []

    def shutdown(self) -> None:
        self._shut = True
        self.close_pages()
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()

    def configure(
        self,
        *,
        mode: str | None = None,
        fit: str | None = None,
        rtl: bool | None = None,
        spread_offset: bool | None = None,
    ) -> None:
        self.mode = mode if mode in dict(MODES) else self.mode
        self.fit = fit if fit in dict(FITS) else self.fit
        self.rtl = self.rtl if rtl is None else bool(rtl)
        self.spread_offset = self.spread_offset if spread_offset is None else bool(spread_offset)
        self.zoom = 1.0
        self._redecode()
        self._go(self.current)

    def _spread(self, index: int) -> list[int]:
        """Two pages: default cover standalone [0], [1,2], [3,4]; with spread_offset [0,1], [2,3], [4,5]."""
        if self.mode != "double":
            return [index]
        if self.spread_offset:
            first = index - (index % 2)
            return [i for i in (first, first + 1) if i < len(self.pages)]
        if index == 0:
            return [0]
        first = index if index % 2 else index - 1
        return [i for i in (first, first + 1) if i < len(self.pages)]

    # ------------------------------------------------------------ layout
    def _page_size(self, i: int) -> tuple[float, float]:
        w, h = self._sizes.get(i, (800, 1200))
        view = self.viewport().size()
        share = 2 if self.mode == "double" and len(self._spread(i)) == 2 else 1
        room_w = max(40.0, (view.width() - (_GAP if share == 2 else 0)) / share)
        if self.fit == "original":
            scale = 1.0 / max(1.0, self.devicePixelRatioF())
        elif self.mode == "strip" or self.fit == "width":
            scale = min(room_w, STRIP_W if self.mode == "strip" else room_w) / w
        else:
            scale = min(room_w / w, max(40.0, view.height()) / h)
        scale *= self.zoom
        return w * scale, h * scale

    def _relayout(self) -> None:
        self._busy = True
        view = self.viewport().size()
        rects: list[tuple[int, QRectF]] = []
        if self.pages:
            if self.mode == "strip":
                y = 0.0
                for i in range(len(self.pages)):
                    w, h = self._page_size(i)
                    w, h = round(w), max(1, round(h))             # (whole pixels: no seams between the pieces)
                    rects.append((i, QRectF((view.width() - w) // 2, y, w, h)))
                    y += h
            else:
                spread = self._spread(self.current)
                sizes = [self._page_size(i) for i in spread]
                total = sum(s[0] for s in sizes) + _GAP * (len(sizes) - 1)
                x = max(0.0, (view.width() - total) / 2)
                order = list(zip(spread, sizes))
                for i, (w, h) in (reversed(order) if self.rtl else order):
                    rects.append((i, QRectF(x, max(0.0, (view.height() - h) / 2), w, h)))
                    x += w + _GAP
        width = max((r.right() for _i, r in rects), default=0.0)
        left = min((r.left() for _i, r in rects), default=0.0)
        if left < 0:                       # wider than the view: the whole page must stay reachable
            rects = [(i, r.translated(-left, 0)) for i, r in rects]
            width -= left
        height = max((r.bottom() for _i, r in rects), default=0.0)
        self._rects = rects
        bar = self.verticalScrollBar()
        bar.setRange(0, max(0, int(height - view.height())))
        bar.setPageStep(max(1, view.height()))
        bar.setSingleStep(60)
        side = self.horizontalScrollBar()
        side.setRange(0, max(0, int(width - view.width())))
        side.setPageStep(max(1, view.width()))
        self._busy = False
        self.viewport().update()

    def _visible(self) -> list[int]:
        top = self.verticalScrollBar().value()
        area = QRectF(0, top, 1e9, self.viewport().height())
        return [i for i, r in self._rects if r.bottom() > area.top() and r.top() < area.bottom()]

    def prefetch_window(self) -> list[int]:
        """Return ordered page indices in the active viewport + [page-1 .. page+4] prefetch window."""
        return self._compute_window()[1]

    def _compute_window(self) -> tuple[list[int], list[int], set[int]]:
        n = len(self.pages)
        if n <= 0:
            return [], [], set()
        shown = self._visible() or self._spread(self.current)
        shown_set = set(shown)
        lo = min(min(shown), self.current)
        hi = max(max(shown), self.current)
        budget_rem = max(0, self._textures.max_pages - len(shown))
        ahead_want = PREFETCH_AHEAD_PAGES
        behind_want = 2 if self.mode == "double" else PREFETCH_BEHIND_PAGES
        if self.mode == "strip" and budget_rem >= (PREFETCH_AHEAD_PAGES + PREFETCH_BEHIND_PAGES + 2):
            ahead_want = min(6, budget_rem - 2)
            behind_want = 2
        ahead_n = min(ahead_want, budget_rem)
        behind_n = min(behind_want, max(0, budget_rem - ahead_n))
        ahead = [i for i in range(self.current + 1, min(n, hi + 1 + ahead_n)) if i not in shown_set]
        behind = [i for i in range(max(0, lo - behind_n), lo) if i not in shown_set]
        cap = max(len(shown), self._textures.max_pages)
        near = list(dict.fromkeys([*shown, *ahead, *behind]))[:cap]
        return shown, near, set(near)

    def _evict_far_pages(self, shown: list[int], retain_window: set[int]) -> None:
        keep = set(shown)
        evicted = self._textures.evict(keep=keep, window=retain_window)
        q = self._queue
        if q is None:
            return
        protected = keep | retain_window
        for k in list(q._images.keys()):
            if k not in protected:
                q._images.pop(k, None)
        for k in evicted:
            if k not in keep:
                q._images.pop(k, None)
        while len(q._images) > self._textures.max_pages:
            drop = next((k for k in q._images if k not in keep), None)
            if drop is None:
                break
            q._images.pop(drop, None)

    def _request(self) -> None:
        if self._shut or self._queue is None or not self.pages:
            return
        shown, near, retain_window = self._compute_window()
        self._evict_far_pages(shown, retain_window)
        self._queue.want(near, keep=set(shown))
        for idx in near:
            if self._textures.peek(idx) is None:
                img = self._queue.image(idx)
                if img is not None:
                    self._textures.put(idx, img, self._decode_size, keep=set(shown), window=retain_window)

    def _on_page_failed(
        self,
        _i: int,
        _text: str,
        *,
        chapter_gen: int | None = None,
        source_queue: PictureQueue | None = None,
    ) -> None:
        if self._shut:
            return
        if chapter_gen is not None and chapter_gen != self._chapter_gen:
            return
        if source_queue is not None and source_queue is not self._queue:
            return
        self.viewport().update()

    def _loaded(
        self,
        i: int,
        *,
        chapter_gen: int | None = None,
        source_queue: PictureQueue | None = None,
    ) -> None:
        if self._shut:
            return
        if chapter_gen is not None and chapter_gen != self._chapter_gen:
            return
        if source_queue is not None and source_queue is not self._queue:
            return
        if self._queue is None or not (0 <= i < len(self.pages)):
            return
        image = self._queue.image(i)
        if image is None:
            return
        shown, _near, retain_window = self._compute_window()
        if i not in retain_window and i not in shown:
            self._queue._images.pop(i, None)
            return
        self._textures.put(i, image, self._decode_size, keep=set(shown), window=retain_window)
        self._evict_far_pages(shown, retain_window)
        if i not in self._sizes:
            anchor = self._anchor()
            # the decoded picture may be scaled; only its shape matters except for "original"
            self._sizes[i] = (image.width(), image.height())
            self._relayout()
            self._restore(anchor)
            self._request()
        self.viewport().update()

    def _anchor(self) -> tuple[int, float]:
        rect = next((r for i, r in self._rects if i == self.current), None)
        if rect is None or rect.height() <= 0:
            return self.current, 0.0
        return self.current, (self.verticalScrollBar().value() - rect.top()) / rect.height()

    def _restore(self, anchor: tuple[int, float]) -> None:
        rect = next((r for i, r in self._rects if i == anchor[0]), None)
        if rect is None:
            return
        if self.mode == "strip":
            self._busy = True
            self.verticalScrollBar().setValue(int(rect.top() + anchor[1] * rect.height()))
            self._busy = False
        elif self.verticalScrollBar().maximum() > 0 and anchor[1] > 0.0:
            self._busy = True
            self.verticalScrollBar().setValue(max(0, int(rect.top() + anchor[1] * rect.height())))
            self._busy = False

    def _target_size(self) -> tuple[int, int]:
        if self.fit == "original":
            return 0, 0
        ratio = self.devicePixelRatioF()
        view = self.viewport().size()
        w = int(max(64, view.width()) * ratio * self.zoom)
        if self.mode == "strip":
            w = min(w, int(STRIP_W * ratio * self.zoom))
        elif self.mode == "double":
            w //= 2
        return w, int(max(64, view.height()) * ratio * self.zoom) if self.mode != "strip" and self.fit == "height" else 0

    def _redecode(self) -> None:
        target = self._target_size()
        anchor = self._anchor()
        if self._queue is not None and target != self._decode_size:
            self._decode_size = self._queue.size = target
            self._textures.clear()
            self._queue.forget_images()
            if self.fit == "original":
                self._sizes.clear()
        self._relayout()
        self._restore(anchor)
        self._request()

    # ------------------------------------------------------------ moving
    def _set_current(self, i: int) -> None:
        if i != self.current:
            self.current = i
            self.page_changed.emit(i)

    def _go(self, i: int, *, bottom: bool = False) -> None:
        if not self.pages:
            return
        i = max(0, min(i, len(self.pages) - 1))
        self._set_current(self._spread(i)[0])
        self._relayout()
        self._busy = True
        if self.mode == "strip":
            rect = next(r for n, r in self._rects if n == i)
            self.verticalScrollBar().setValue(int(rect.top()) + (1 if i else 0))
        else:
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum() if bottom else 0)
            side = self.horizontalScrollBar()
            side.setValue(side.maximum() if self.rtl else 0)
        self._busy = False
        self._request()

    def goto(self, i: int) -> None:
        self._go(i)

    def step(self, delta: int) -> None:
        if not self.pages:
            return
        spread = self._spread(self.current)
        target = (spread[-1] + 1) if delta > 0 else (spread[0] - 1)
        if not 0 <= target < len(self.pages):
            self.end_reached.emit(1 if delta > 0 else -1)
            return
        self._go(target, bottom=False)

    def _scrolled(self, _value: int) -> None:
        if self._busy:
            return
        if self.mode == "strip" and self._rects:
            line = self.verticalScrollBar().value() + 2
            bar = self.verticalScrollBar()
            if bar.maximum() > 0 and bar.value() >= bar.maximum():
                self._set_current(len(self.pages) - 1)
            else:
                self._set_current(next((i for i, r in self._rects if r.top() <= line < r.bottom()), self.current))
        self._request()
        self.viewport().update()

    def turn(self, down: bool) -> None:
        """Space / wheel: scroll inside the page first, then turn it."""
        bar = self.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() if down else bar.value() <= 0
        if self.mode != "strip" and at_end:
            before = self.current
            self.step(1 if down else -1)
            if not down and before != self.current:
                bar.setValue(bar.maximum())
        elif at_end:
            self.end_reached.emit(1 if down else -1)
        else:
            bar.setValue(bar.value() + (1 if down else -1) * int(self.viewport().height() * 0.9))

    # ------------------------------------------------------------ events
    def keyPressEvent(self, e) -> None:  # noqa: N802
        key = e.key()
        if e.modifiers() & (Qt.ControlModifier | Qt.AltModifier):
            e.ignore()
        elif key in (Qt.Key_Left, Qt.Key_Right):
            forward = (key == Qt.Key_Right) != (self.rtl and self.mode != "strip")
            self.step(1 if forward else -1)
        elif key in (Qt.Key_Space, Qt.Key_PageDown):
            self.turn(not (key == Qt.Key_Space and e.modifiers() & Qt.ShiftModifier))
        elif key == Qt.Key_PageUp:
            self.turn(False)
        elif key == Qt.Key_Home:
            self.goto(0)
        elif key == Qt.Key_End:
            self.goto(len(self.pages) - 1)
        elif key in (Qt.Key_Up, Qt.Key_Down):
            bar = self.verticalScrollBar()
            bar.setValue(bar.value() + (60 if key == Qt.Key_Down else -60))
        else:
            e.ignore()

    def wheelEvent(self, e) -> None:  # noqa: N802
        dy = e.angleDelta().y()
        if not dy:
            e.ignore()
            return
        if e.modifiers() & Qt.ControlModifier:
            anchor = self._anchor()
            self.zoom = max(0.5, min(3.0, self.zoom * (1.15 if dy > 0 else 1 / 1.15)))
            self._relayout()
            self._restore(anchor)
            self._resized.start()
        elif self.mode == "strip" or self.verticalScrollBar().maximum() > 0 and not (
                self.verticalScrollBar().value() >= self.verticalScrollBar().maximum() if dy < 0
                else self.verticalScrollBar().value() <= 0):
            bar = self.verticalScrollBar()
            if self.mode == "strip" and (bar.value() >= bar.maximum() if dy < 0 else bar.value() <= 0):
                self.end_reached.emit(1 if dy < 0 else -1)
            bar.setValue(bar.value() - dy)
        else:
            self.step(1 if dy < 0 else -1)
        e.accept()

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self.setFocus()
        if e.button() != Qt.LeftButton or self._queue is None:
            return
        at = e.position()
        point = (at.x() + self.horizontalScrollBar().value(), at.y() + self.verticalScrollBar().value())
        for i, r in self._rects:
            if r.contains(*point) and self._queue.error(i):
                self._queue.retry(i)
                self.viewport().update()
                return
        if self.mode != "strip" and not e.modifiers():
            third = self.viewport().width() / 3
            if at.x() < third:
                self.step(1 if self.rtl else -1)
            elif at.x() > 2 * third:
                self.step(-1 if self.rtl else 1)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        if self._shut:
            return
        anchor = self._anchor()
        self._relayout()
        self._restore(anchor)
        if self.isVisible() and self.pages:
            self._resized.start()

    def hideEvent(self, e) -> None:  # noqa: N802
        self._resized.stop()
        super().hideEvent(e)

    def scrollContentsBy(self, _dx, _dy) -> None:  # noqa: N802
        self.viewport().update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self.viewport())
        p.fillRect(self.viewport().rect(), studio_theme.color("bg"))
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        dx, dy = self.horizontalScrollBar().value(), self.verticalScrollBar().value()
        shown = self._visible()
        shown_set = set(shown)
        placeholder_bg = studio_theme.color("card2")
        placeholder_fg = _placeholder_text_color()
        for i in shown:
            rect = next(r for n, r in self._rects if n == i).translated(-dx, -dy)
            tex = self._textures.get(i)
            if tex is not None and not tex.pixmap.isNull():
                p.drawPixmap(rect, tex.pixmap, QRectF(0.0, 0.0, float(tex.pixmap.width()), float(tex.pixmap.height())))
                continue
            image = self._queue.image(i) if self._queue is not None else None
            if image is not None:
                self._textures.put(i, image, self._decode_size, keep=shown_set)
                tex = self._textures.get(i)
                if tex is not None and not tex.pixmap.isNull():
                    p.drawPixmap(rect, tex.pixmap, QRectF(0.0, 0.0, float(tex.pixmap.width()), float(tex.pixmap.height())))
                else:
                    p.drawImage(rect, image)
                continue
            p.fillRect(rect, placeholder_bg)
            error = self._queue.error(i) if self._queue is not None else ""
            p.setPen(placeholder_fg)
            p.drawText(rect.intersected(QRectF(self.viewport().rect())), Qt.AlignCenter | Qt.TextWordWrap,
                       f"第 {i + 1} 页\n{error}\n点击重试" if error else f"第 {i + 1} 页")
        p.end()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(120, 120)


class ComicReader(QWidget):
    back_requested = Signal()
    chapter_requested = Signal(int)          # +1 / -1
    progress = Signal(int, int, str, bool)   # page, pages, mode, rtl
    fullscreen_requested = Signal(bool)
    page_changed = Signal(int, int)          # current (0-based), total
    spread_offset_changed = Signal(bool)     # double-page spread pairing toggle
    cache_chapter_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._full = False
        self._chapter_gen = 0
        self._last_end = (0, 0.0)
        self._syncing_scrubber = False
        self._cache_available = True
        self._cache_cached = False
        self._cache_busy = False
        self._jump_popup: QFrame | None = None
        self._jump_spin: QSpinBox | None = None
        self._jump_total: QLabel | None = None
        self._jump_go: QPushButton | None = None
        self._unbind_theme: Callable[[], None] | None = None
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._root = root
        self.bar = QFrame(self)
        self.bar.setObjectName("comicReaderBar")
        self.bar.setFrameShape(QFrame.NoFrame)
        self.bar.setAttribute(Qt.WA_StyledBackground, True)
        self.bar.setFixedHeight(42)
        row = QHBoxLayout(self.bar)
        row.setContentsMargins(10, 4, 10, 4)
        row.setSpacing(6)
        self.back = self._button("返回", "返回章节列表", self.back_requested.emit)
        row.addWidget(self.back)
        self.title = ElidedLabel(self.bar)
        row.addWidget(self.title, 1)
        self.prev_chapter = self._button("上一话", "上一话", lambda: self.chapter_requested.emit(-1))
        self.next_chapter = self._button("下一话", "下一话", lambda: self.chapter_requested.emit(1))
        self.next_chapter.setLayoutDirection(Qt.RightToLeft)
        row.addWidget(self.prev_chapter)
        row.addWidget(self.next_chapter)
        self.mode = self._combo(MODES, "阅读模式", lambda: self._configure(mode=self.mode.currentData()))
        self.fit = self._combo(FITS, "页面大小", lambda: self._configure(fit=self.fit.currentData()))
        self.direction = self._combo((("ltr", "从左到右"), ("rtl", "从右到左")), "翻页方向",
                                     lambda: self._configure(rtl=self.direction.currentData() == "rtl"))
        for w in (self.mode, self.fit, self.direction):
            row.addWidget(w)
        self.spread_offset_btn = self._button("首页单列", "切换首页单列 / 双页偏移（O）", self.toggle_spread_offset)
        self.spread_offset_btn.setObjectName("comicSpreadOffsetBtn")
        self.spread_offset_btn.setCheckable(True)
        self.spread_offset_btn.setChecked(False)
        row.addWidget(self.spread_offset_btn)
        self.cache_chapter_btn = self._button("缓存本章", "缓存当前章节到本地", self.cache_chapter_requested.emit)
        self.cache_chapter_btn.setObjectName("comicReaderCacheBtn")
        self.cache_chapter_btn.setProperty("cacheState", "idle")
        row.addWidget(self.cache_chapter_btn)
        self.full = self._button("全屏", "全屏（F）", self.toggle_fullscreen)
        row.addWidget(self.full)
        self.counter = QPushButton("", self.bar)
        self.counter.setObjectName("comicReaderCounter")
        self.counter.setProperty("tier", "ghost")
        self.counter.setAutoDefault(False)
        self.counter.setCursor(Qt.PointingHandCursor)
        self.counter.setFixedHeight(30)
        self.counter.setFont(mono_font(9.0, bold=True))
        self.counter.setProperty("mono", True)
        self.counter.setProperty("role", "muted")
        self.counter.setMinimumWidth(68)
        self.counter.setAccessibleName("跳转页码")
        self.counter.setToolTip("跳转页码（G）")
        self.counter.clicked.connect(self.open_page_jump)
        row.addWidget(self.counter)
        root.addWidget(self.bar)
        self.state = StateLine(self)                 # (loading the next chapter; the old one stays readable)
        root.addWidget(self.state)
        self.notice = QLabel("", self)
        self.notice.setTextFormat(Qt.PlainText)
        self.notice.setContentsMargins(12, 4, 12, 4)
        self.notice.hide()
        root.addWidget(self.notice)
        self.canvas = ComicCanvas(self)
        self.fit.setCurrentIndex(self.fit.findData(self.canvas.fit))
        self.canvas.page_changed.connect(self._page_changed)
        self.canvas.end_reached.connect(self._end)
        root.addWidget(self.canvas, 1)
        self.scrubber_bar = QFrame(self)
        self.scrubber_bar.setObjectName("comicScrubberBar")
        self.scrubber_bar.setFrameShape(QFrame.NoFrame)
        self.scrubber_bar.setAttribute(Qt.WA_StyledBackground, True)
        self.scrubber_bar.setFixedHeight(36)
        scrub_row = QHBoxLayout(self.scrubber_bar)
        scrub_row.setContentsMargins(14, 4, 14, 4)
        scrub_row.setSpacing(10)
        self.scrubber_start = QLabel("", self.scrubber_bar)
        self.scrubber_start.setFont(mono_font(8.5))
        self.scrubber_start.setProperty("role", "muted")
        self.scrubber_start.setMinimumWidth(28)
        self.scrubber_start.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        scrub_row.addWidget(self.scrubber_start)
        self.scrubber = QSlider(Qt.Horizontal, self.scrubber_bar)
        self.scrubber.setObjectName("comicReaderScrubber")
        self.scrubber.setAccessibleName("阅读进度滑块")
        self.scrubber.setToolTip("拖动跳转页码")
        self.scrubber.setCursor(Qt.PointingHandCursor)
        self.scrubber.setRange(0, 0)
        self.scrubber.setEnabled(False)
        self.scrubber.valueChanged.connect(self._on_scrubber_changed)
        scrub_row.addWidget(self.scrubber, 1)
        self.scrubber_end = QLabel("", self.scrubber_bar)
        self.scrubber_end.setFont(mono_font(8.5))
        self.scrubber_end.setProperty("role", "muted")
        self.scrubber_end.setMinimumWidth(28)
        self.scrubber_end.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        scrub_row.addWidget(self.scrubber_end)
        root.addWidget(self.scrubber_bar)
        self.credit = QLabel("", self)
        self.credit.setTextFormat(Qt.PlainText)
        self.credit.setProperty("role", "muted")
        self.credit.setContentsMargins(12, 2, 12, 2)
        root.addWidget(self.credit)
        self._save = QTimer(self)
        self._save.setSingleShot(True)
        self._save.setInterval(SAVE_MS)
        self._save.timeout.connect(self._emit_progress)
        self.setFocusProxy(self.canvas)
        self.setMouseTracking(True)
        self.bar.setMouseTracking(True)
        self.scrubber_bar.setMouseTracking(True)
        self.canvas.setMouseTracking(True)
        self.canvas.viewport().setMouseTracking(True)
        self.canvas.viewport().installEventFilter(self)
        self.bar.installEventFilter(self)
        self.scrubber_bar.installEventFilter(self)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._sync_fit()

    @property
    def chapter_generation(self) -> int:
        return self._chapter_gen

    def apply_theme(self) -> None:
        bg_c = studio_theme.color("bg")
        surface_c = studio_theme.color("surface")
        input_c = studio_theme.color("input")
        hover_c = studio_theme.color("hover")
        accent_c = studio_theme.color("accent")
        accent_hover_c = studio_theme.color("accent_hover")
        accent_bg_c = studio_theme.color("accent_bg")
        ok_bg_c = studio_theme.color("ok_bg")
        menu_c = studio_theme.color("menu")
        divider = studio_theme.token("divider")
        track = studio_theme.token("track")
        border_strong = studio_theme.token("border_strong")
        disabled = studio_theme.token("disabled")

        bar_text = _ensure_wcag_contrast(studio_theme.color("text"), surface_c, 4.5).name()
        bar_muted = _ensure_wcag_contrast(studio_theme.color("muted"), surface_c, 4.5).name()
        hover_text = _ensure_wcag_contrast(studio_theme.color("text"), hover_c, 4.5).name()
        checked_fg = _ensure_wcag_contrast(studio_theme.color("accent_fg"), accent_c, 4.5).name()
        checked_hover_fg = _ensure_wcag_contrast(studio_theme.color("accent_fg"), accent_hover_c, 4.5).name()
        ok_fg = _ensure_wcag_contrast(studio_theme.color("ok"), ok_bg_c, 4.5).name()
        accent_bg_fg = _ensure_wcag_contrast(studio_theme.color("text"), accent_bg_c, 4.5).name()
        combo_fg = _ensure_wcag_contrast(studio_theme.color("text"), input_c, 4.5).name()
        menu_text = _ensure_wcag_contrast(studio_theme.color("text"), menu_c, 4.5).name()
        bg_text = _ensure_wcag_contrast(studio_theme.color("text"), bg_c, 4.5).name()
        bg_muted = _ensure_wcag_contrast(studio_theme.color("muted"), bg_c, 4.5).name()

        self.bar.setStyleSheet(
            f"#comicReaderBar {{ background: {surface_c.name()}; border: none; border-bottom: 1px solid {divider}; color: {bar_text}; }}"
            f"#comicReaderBar QLabel {{ color: {bar_text}; background: transparent; }}"
            f"#comicReaderBar QPushButton {{ color: {bar_text}; background: transparent; border: none; border-radius: 6px; padding: 0px 8px; }}"
            f"#comicReaderBar QPushButton:hover {{ background: {hover_c.name()}; color: {hover_text}; }}"
            f"#comicReaderBar QPushButton:checked {{ background: {accent_c.name()}; color: {checked_fg}; }}"
            f"#comicReaderBar QPushButton:checked:hover {{ background: {accent_hover_c.name()}; color: {checked_hover_fg}; }}"
            f"#comicReaderBar QPushButton:disabled {{ color: {disabled}; }}"
            f"#comicReaderBar QPushButton#comicReaderCounter {{ color: {bar_muted}; }}"
            f"#comicReaderBar QPushButton#comicReaderCounter:hover {{ color: {hover_text}; }}"
            f"#comicReaderBar QPushButton#comicReaderCacheBtn {{ color: {bar_text}; border: 1px solid {border_strong}; padding: 0px 9px; }}"
            f"#comicReaderBar QPushButton#comicReaderCacheBtn:hover {{ background: {hover_c.name()}; color: {hover_text}; }}"
            f"#comicReaderBar QPushButton#comicReaderCacheBtn[cacheState='cached'] {{ background: {ok_bg_c.name()}; color: {ok_fg}; border: 1px solid {border_strong}; }}"
            f"#comicReaderBar QPushButton#comicReaderCacheBtn[cacheState='busy'] {{ background: {accent_bg_c.name()}; color: {accent_bg_fg}; border: 1px solid {border_strong}; }}"
            f"#comicReaderBar QComboBox {{ background: {input_c.name()}; color: {combo_fg}; "
            f"border: 1px solid {border_strong}; border-radius: 6px; padding: 0px 8px; }}"
        )
        self.scrubber_bar.setStyleSheet(
            f"#comicScrubberBar {{ background: {surface_c.name()}; border: none; border-top: 1px solid {divider}; }}"
            f"#comicScrubberBar QLabel {{ color: {bar_muted}; background: transparent; }}"
            f"#comicReaderScrubber::groove:horizontal {{ height: 4px; background: {track}; border-radius: 2px; }}"
            f"#comicReaderScrubber::sub-page:horizontal {{ background: {accent_c.name()}; border-radius: 2px; }}"
            f"#comicReaderScrubber::add-page:horizontal {{ background: {track}; border-radius: 2px; }}"
            f"#comicReaderScrubber::handle:horizontal {{ width: 12px; height: 12px; margin: -4px 0; "
            f"background: {accent_c.name()}; border: 1px solid {border_strong}; border-radius: 6px; }}"
            f"#comicReaderScrubber::handle:horizontal:hover {{ background: {bar_text}; }}"
        )
        self.notice.setStyleSheet(
            f"QLabel {{ background: {surface_c.name()}; color: {bar_text}; border-bottom: 1px solid {divider}; }}"
        )
        self.credit.setStyleSheet(
            f"QLabel {{ background: {bg_c.name()}; color: {bg_muted}; }}"
        )
        if self._jump_popup is not None:
            self._jump_popup.setStyleSheet(
                f"#comicPageJumpPopup {{ background: {menu_c.name()}; border: 1px solid {border_strong}; border-radius: 10px; }}"
                f"#comicPageJumpPopup QLabel {{ color: {menu_text}; background: transparent; }}"
                f"#comicPageJumpPopup QSpinBox {{ background: {input_c.name()}; color: {combo_fg}; "
                f"border: 1px solid {border_strong}; border-radius: 6px; padding: 2px 6px; }}"
                f"#comicPageJumpPopup QPushButton#comicPageJumpGo {{ background: {accent_c.name()}; color: {checked_fg}; "
                f"border: none; border-radius: 6px; padding: 0px 10px; }}"
                f"#comicPageJumpPopup QPushButton#comicPageJumpGo:hover {{ background: {accent_hover_c.name()}; color: {checked_hover_fg}; }}"
            )
        self.back.setIcon(studio_theme.icon("chevron_left", "muted", 14, color_override=bar_muted))
        self.prev_chapter.setIcon(studio_theme.icon("skip_back", "muted", 13, color_override=bar_muted))
        self.next_chapter.setIcon(studio_theme.icon("skip_forward", "muted", 13, color_override=bar_muted))
        self._sync_cache_icon()
        self._sync_full_icon(bar_muted)
        self.canvas.apply_theme()

    _apply_theme_styles = apply_theme

    def _sync_cache_icon(self, color_override: str | None = None) -> None:
        icon_name = "check" if self._cache_cached else "download"
        if icon_name not in _SVG_PATHS:
            return
        if color_override is None:
            if self._cache_cached:
                ok_bg_c = studio_theme.color("ok_bg")
                color_override = _ensure_wcag_contrast(studio_theme.color("ok"), ok_bg_c, 4.5).name()
            else:
                surface_c = studio_theme.color("surface")
                color_override = _ensure_wcag_contrast(studio_theme.color("muted"), surface_c, 4.5).name()
        self.cache_chapter_btn.setIcon(studio_theme.icon(icon_name, "muted", 13, color_override=color_override))

    def set_cache_state(self, *, available: bool = True, cached: bool = False, in_progress: bool = False) -> None:
        self._cache_available = bool(available)
        self._cache_cached = bool(cached)
        self._cache_busy = bool(in_progress)
        self.cache_chapter_btn.setVisible(self._cache_available)
        self.cache_chapter_btn.setEnabled(self._cache_available)
        if not self._cache_available:
            self.cache_chapter_btn.setText("缓存本章")
            self.cache_chapter_btn.setToolTip("当前已是本地文件")
            self.cache_chapter_btn.setProperty("cacheState", "local")
        elif self._cache_cached:
            self.cache_chapter_btn.setText("已缓存")
            self.cache_chapter_btn.setToolTip("当前章节已缓存到本地")
            self.cache_chapter_btn.setProperty("cacheState", "cached")
        elif self._cache_busy:
            self.cache_chapter_btn.setText("缓存中")
            self.cache_chapter_btn.setToolTip("正在缓存当前章节")
            self.cache_chapter_btn.setProperty("cacheState", "busy")
        else:
            self.cache_chapter_btn.setText("缓存本章")
            self.cache_chapter_btn.setToolTip("缓存当前章节到本地")
            self.cache_chapter_btn.setProperty("cacheState", "idle")
        self._sync_cache_icon()
        st = self.cache_chapter_btn.style()
        if st is not None:
            st.unpolish(self.cache_chapter_btn)
            st.polish(self.cache_chapter_btn)

    def show_notice(self, text: str) -> None:
        msg = str(text or "").strip()
        if msg:
            self.notice.setText(msg)
            self.notice.show()
        else:
            self.notice.hide()

    def _sync_full_icon(self, color_override: str | None = None) -> None:
        if self._full:
            icon_name = "minimize" if "minimize" in _SVG_PATHS else "maximize_fit"
        else:
            icon_name = "maximize" if "maximize" in _SVG_PATHS else "maximize_fit"
        if color_override is None:
            surface_c = studio_theme.color("surface")
            color_override = _ensure_wcag_contrast(studio_theme.color("muted"), surface_c, 4.5).name()
        self.full.setIcon(studio_theme.icon(icon_name, "muted", 14, color_override=color_override))

    def _button(self, text: str, name: str, slot) -> QPushButton:
        b = QPushButton(text, self.bar)
        b.setProperty("tier", "ghost")
        b.setAutoDefault(False)
        b.setCursor(Qt.PointingHandCursor)
        b.setFixedHeight(30)
        b.setIconSize(QSize(14, 14))
        b.setAccessibleName(name)
        b.setToolTip(name)
        b.clicked.connect(lambda: slot())
        return b

    def _combo(self, items, name: str, slot) -> QComboBox:
        c = QComboBox(self.bar)
        for key, text in items:
            c.addItem(text, key)
        c.setFixedHeight(30)
        c.setStyleSheet("QComboBox { padding-top: 0px; padding-bottom: 0px; }")
        c.setAccessibleName(name)
        c.setToolTip(name)
        c.activated.connect(lambda _i: slot())
        return c

    def open(self, title: str, pages: list[PageRef], read, *, start: int = 0, mode: str = "", rtl: bool = False,
             credit: str = "", has_prev: bool = False, has_next: bool = False, spread_offset: bool = False,
             can_cache: bool = True, is_cached: bool = False, is_caching: bool = False) -> None:
        if self._unbind_theme is None:
            _bind_theme_changed(self, "apply_theme")
            self.apply_theme()
        self.flush()
        self._chapter_gen += 1
        self._hide_jump_popup()
        self.title.set_full(title)
        self.credit.setText(credit)
        self.credit.setVisible(not self._full and bool(credit))
        self.notice.hide()
        self._last_end = (0, 0.0)
        self.prev_chapter.setEnabled(has_prev)
        self.next_chapter.setEnabled(has_next)
        self.set_cache_state(available=can_cache, cached=is_cached, in_progress=is_caching)
        c = self.canvas
        c.mode = mode if mode in dict(MODES) else c.mode
        c.rtl = rtl
        c.spread_offset = bool(spread_offset)
        self.mode.setCurrentIndex(self.mode.findData(c.mode))
        self.direction.setCurrentIndex(self.direction.findData("rtl" if rtl else "ltr"))
        self._sync_fit()
        c.open(pages, read, start)
        self._sync_page_counter(c.current)
        if c.pages:
            self.page_changed.emit(int(c.current), len(c.pages))
        c.setFocus()

    def _configure(self, **kw) -> None:
        self.canvas.configure(**kw)
        self._sync_fit()
        self._sync_page_counter(self.canvas.current)
        self._save.start()
        self.canvas.setFocus()

    def _sync_fit(self) -> None:
        self.fit.setEnabled(self.canvas.mode != "strip")           # (a strip always fits the width)
        self.spread_offset_btn.setEnabled(self.canvas.mode == "double")
        self.spread_offset_btn.setChecked(self.canvas.spread_offset)
        self.spread_offset_btn.setText("双页偏移" if self.canvas.spread_offset else "首页单列")

    def toggle_spread_offset(self) -> None:
        new_val = not self.canvas.spread_offset
        self._configure(spread_offset=new_val)
        self.spread_offset_changed.emit(new_val)

    def _sync_scrubber(self) -> None:
        n = len(self.canvas.pages)
        rtl_slider = bool(self.canvas.rtl and self.canvas.mode != "strip")
        self._syncing_scrubber = True
        try:
            self.scrubber.setInvertedAppearance(rtl_slider)
            self.scrubber.setInvertedControls(rtl_slider)
            self.scrubber.setEnabled(n > 1)
            self.scrubber.setRange(0, max(0, n - 1))
            if n:
                val = self.canvas.current
                if self.canvas.mode == "double":
                    spread = self.canvas._spread(val)
                    if spread and spread[-1] == n - 1:
                        val = n - 1
                self.scrubber.setValue(val)
                self.scrubber_start.setText(str(n) if rtl_slider else "1")
                self.scrubber_end.setText("1" if rtl_slider else str(n))
            else:
                self.scrubber.setValue(0)
                self.scrubber_start.setText("")
                self.scrubber_end.setText("")
        finally:
            self._syncing_scrubber = False

    def _on_scrubber_changed(self, value: int) -> None:
        if self._syncing_scrubber or not self.canvas.pages:
            return
        self.canvas.goto(int(value))

    def _sync_page_counter(self, i: int) -> None:
        self.notice.hide()
        n = len(self.canvas.pages)
        if not n:
            self.counter.setText("")
        elif self.canvas.mode == "double":
            spread = self.canvas._spread(i)
            if len(spread) == 2:
                self.counter.setText(f"{spread[0] + 1}-{spread[-1] + 1} / {n}")
            else:
                self.counter.setText(f"{spread[0] + 1} / {n}")
        else:
            self.counter.setText(f"{i + 1} / {n}")
        self._sync_scrubber()
        if n:
            self._save.start()

    def _page_changed(self, i: int) -> None:
        self._sync_page_counter(i)
        self.page_changed.emit(int(i), len(self.canvas.pages))

    def _emit_progress(self) -> None:
        if self.canvas.pages:
            n = len(self.canvas.pages)
            page = self.canvas.current
            if self.canvas.mode == "double":
                spread = self.canvas._spread(page)
                if spread and spread[-1] == n - 1:
                    page = n - 1
            self.progress.emit(page, n, self.canvas.mode, self.canvas.rtl)

    def _ensure_jump_popup(self) -> QFrame:
        if self._jump_popup is not None:
            return self._jump_popup
        popup = QFrame(self, Qt.Popup | Qt.FramelessWindowHint)
        popup.setObjectName("comicPageJumpPopup")
        popup.setAttribute(Qt.WA_StyledBackground, True)
        lay = QHBoxLayout(popup)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)
        lbl = QLabel("跳至第", popup)
        lay.addWidget(lbl)
        spin = QSpinBox(popup)
        spin.setObjectName("comicPageJumpSpin")
        spin.setAccessibleName("目标页码")
        spin.setRange(1, 1)
        spin.setFixedHeight(28)
        spin.setMinimumWidth(68)
        spin.installEventFilter(self)
        lay.addWidget(spin)
        total = QLabel("/ 1 页", popup)
        lay.addWidget(total)
        go = QPushButton("跳转", popup)
        go.setObjectName("comicPageJumpGo")
        go.setProperty("tier", "primary")
        go.setAutoDefault(False)
        go.setCursor(Qt.PointingHandCursor)
        go.setFixedHeight(28)
        go.setAccessibleName("确认跳转页码")
        go.clicked.connect(self._commit_page_jump)
        lay.addWidget(go)
        self._jump_popup = popup
        self._jump_spin = spin
        self._jump_total = total
        self._jump_go = go
        self.apply_theme()
        return popup

    def _jump_popup_visible(self) -> bool:
        return self._jump_popup is not None and self._jump_popup.isVisible()

    def _hide_jump_popup(self) -> None:
        if self._jump_popup is not None:
            self._jump_popup.hide()

    def _destroy_jump_popup(self) -> None:
        popup = self._jump_popup
        self._jump_popup = None
        self._jump_spin = None
        self._jump_total = None
        self._jump_go = None
        if popup is not None:
            try:
                popup.hide()
                popup.close()
                popup.deleteLater()
            except RuntimeError:
                pass

    def open_page_jump(self) -> None:
        n = len(self.canvas.pages)
        if n <= 0:
            return
        popup = self._ensure_jump_popup()
        assert self._jump_spin is not None and self._jump_total is not None
        self._jump_spin.setRange(1, n)
        self._jump_spin.setValue(max(1, min(n, self.canvas.current + 1)))
        self._jump_total.setText(f"/ {n} 页")
        popup.adjustSize()
        if self.bar.isVisible():
            anchor = self.counter.mapToGlobal(QPoint(self.counter.width() - popup.width(), self.counter.height() + 4))
        else:
            anchor = self.mapToGlobal(QPoint(max(8, (self.width() - popup.width()) // 2), 18))
        popup.move(anchor)
        popup.show()
        self._jump_spin.setFocus()
        self._jump_spin.selectAll()

    def _commit_page_jump(self) -> None:
        if self._jump_spin is None or not self.canvas.pages:
            self._hide_jump_popup()
            return
        target = self._jump_spin.value() - 1
        self._hide_jump_popup()
        self.canvas.goto(target)
        self.canvas.setFocus()

    def flush(self) -> None:
        if self._save.isActive():
            self._save.stop()
            self._emit_progress()

    def _end(self, side: int) -> None:
        more = self.next_chapter.isEnabled() if side > 0 else self.prev_chapter.isEnabled()
        text = ("已是最后一页" if side > 0 else "已是第一页") + (("，再翻一次看下一话" if side > 0 else "，可点「上一话」") if more else "")
        before, at = self._last_end
        now = time.monotonic()
        if side > 0 and more and before == side and END_AGAIN_S[0] <= now - at <= END_AGAIN_S[1]:
            self._last_end = (0, 0.0)
            self.chapter_requested.emit(1)
            return
        if before != side or now - at > END_AGAIN_S[1]:
            self._last_end = (side, now)
        self.notice.setText(text)
        self.notice.show()

    def toggle_fullscreen(self) -> None:
        self.set_fullscreen(not self._full)

    def _position_fullscreen_overlays(self) -> None:
        w = max(0, self.width())
        h = max(0, self.height())
        self.bar.setGeometry(0, 0, w, self.bar.height())
        sh = self.scrubber_bar.height()
        self.scrubber_bar.setGeometry(0, max(0, h - sh), w, sh)

    def set_fullscreen(self, on: bool) -> None:
        if on == self._full:
            return
        self._full = on
        self._hide_jump_popup()
        if on:
            # Detach chrome from QVBoxLayout into floating overlays over canvas so hover never resizes ComicCanvas.
            self._root.removeWidget(self.bar)
            self._root.removeWidget(self.scrubber_bar)
            self.bar.hide()
            self.scrubber_bar.hide()
            self._position_fullscreen_overlays()
        else:
            if self._root.indexOf(self.bar) < 0:
                self._root.insertWidget(0, self.bar)
            if self._root.indexOf(self.scrubber_bar) < 0:
                idx = self._root.indexOf(self.credit)
                self._root.insertWidget(idx if idx >= 0 else self._root.count(), self.scrubber_bar)
            self.bar.show()
            self.scrubber_bar.show()
        self.full.setText("退出全屏" if on else "全屏")
        self._sync_full_icon()
        self.credit.setVisible(not on and bool(self.credit.text()))
        self.fullscreen_requested.emit(on)
        self.canvas.setFocus()

    def _sync_fullscreen_bar(self, y: float, *, on_bar: bool = False, on_scrubber: bool = False) -> None:
        if not self._full:
            return
        popup_open = QApplication.activePopupWidget() is not None or self._jump_popup_visible()
        self._position_fullscreen_overlays()
        if on_bar or y <= _HOVER_SHOW_Y:
            if not self.bar.isVisible():
                self.bar.raise_()
                self.bar.show()
        elif y > _HOVER_HIDE_Y and not popup_open:
            if self.bar.isVisible():
                self.bar.hide()
        bottom_dist = self.height() - y
        if on_scrubber or bottom_dist <= _HOVER_SHOW_Y:
            if not self.scrubber_bar.isVisible():
                self.scrubber_bar.raise_()
                self.scrubber_bar.show()
        elif bottom_dist > _HOVER_HIDE_Y and not popup_open:
            if self.scrubber_bar.isVisible():
                self.scrubber_bar.hide()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self._jump_spin and event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self._commit_page_jump()
                return True
            if event.key() == Qt.Key_Escape:
                self._hide_jump_popup()
                self.canvas.setFocus()
                return True
        if self._full and event.type() == QEvent.MouseMove and watched in (
            self.canvas.viewport(),
            self.bar,
            self.scrubber_bar,
        ):
            was_bar = self.bar.isVisible()
            was_scrub = self.scrubber_bar.isVisible()
            pt = watched.mapTo(self, event.position().toPoint())
            self._sync_fullscreen_bar(
                pt.y(),
                on_bar=(watched is self.bar),
                on_scrubber=(watched is self.scrubber_bar),
            )
            if self.bar.isVisible() != was_bar or self.scrubber_bar.isVisible() != was_scrub:
                return True
        return super().eventFilter(watched, event)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        if self._full:
            self._position_fullscreen_overlays()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._full:
            self._sync_fullscreen_bar(e.position().y())
        super().mouseMoveEvent(e)

    def leaveEvent(self, e) -> None:  # noqa: N802
        if self._full and QApplication.activePopupWidget() is None and not self._jump_popup_visible():
            if self.bar.isVisible():
                self.bar.hide()
            if self.scrubber_bar.isVisible():
                self.scrubber_bar.hide()
        super().leaveEvent(e)

    def handle_escape(self) -> bool:
        if self._jump_popup_visible():
            self._hide_jump_popup()
            self.canvas.setFocus()
            return True
        if not self._full:
            return False
        self.set_fullscreen(False)
        return True

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() == Qt.Key_F and not e.modifiers():
            self.toggle_fullscreen()
        elif e.key() == Qt.Key_M and not e.modifiers():
            self.mode.setCurrentIndex((self.mode.currentIndex() + 1) % self.mode.count())
            self._configure(mode=self.mode.currentData())
        elif e.key() == Qt.Key_G and not e.modifiers():
            self.open_page_jump()
        elif e.key() == Qt.Key_O and not e.modifiers():
            self.toggle_spread_offset()
        else:
            super().keyPressEvent(e)

    def hideEvent(self, e) -> None:  # noqa: N802
        self._hide_jump_popup()
        self.flush()
        self._save.stop()
        self.canvas._resized.stop()
        super().hideEvent(e)

    def closeEvent(self, e) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(e)

    def shut(self) -> None:
        self._chapter_gen += 1
        self._destroy_jump_popup()
        self.flush()
        self._save.stop()
        self.set_fullscreen(False)
        self.canvas.shutdown()
        self.canvas._resized.stop()
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()

    def shutdown(self) -> None:
        self.shut()

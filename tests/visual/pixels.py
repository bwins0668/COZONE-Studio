"""Pixel tools for the visual tests and the screenshot checks (v0.16 C15): paint at a device pixel ratio (1.0 / 1.5)
into a QImage, then measure what was painted - filled columns and rows, colour classes, edge contrast, two frames
some time apart.  Qt only, no image library; nothing here imports PySide6 widgets at module level beyond QtGui."""
from __future__ import annotations

import colorsys
from typing import Callable, Iterable

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter

DPRS = (1.0, 1.5)


# ====================================================================== rendering
def render(paint: Callable[[QPainter, QRect], None], size: tuple[int, int], *, dpr: float = 1.0,
           bg: QColor | str = "#ffffff") -> QImage:
    """``paint(painter, logical_rect)`` on a ``size`` (logical px) image at ``dpr`` filled with ``bg``; the result
    has ``size * dpr`` device pixels."""
    w, h = size
    img = QImage(max(1, round(w * dpr)), max(1, round(h * dpr)), QImage.Format_ARGB32)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(bg))
    p = QPainter(img)
    try:
        paint(p, QRect(0, 0, w, h))
    finally:
        p.end()
    return img


def render_widget(widget, *, dpr: float = 1.0, bg: QColor | str | None = None) -> QImage:
    """The widget (and its children) as it paints itself, at ``dpr``, on ``bg`` (default: its window colour)."""
    from PySide6.QtGui import QPalette

    size = widget.size()
    colour = QColor(bg) if bg is not None else widget.palette().color(QPalette.Window)
    img = QImage(max(1, round(size.width() * dpr)), max(1, round(size.height() * dpr)), QImage.Format_ARGB32)
    img.setDevicePixelRatio(dpr)
    img.fill(colour)
    p = QPainter(img)
    try:
        widget.render(p, QPoint(0, 0))
    finally:
        p.end()
    return img


def frames(paint_at: Callable[[QPainter, QRect, float], None], size: tuple[int, int], t0: float,
           dt: float = 0.4, **kw) -> tuple[QImage, QImage]:
    """Two frames ``dt`` seconds apart: ``paint_at(painter, rect, t)`` at ``t0`` and ``t0 + dt``."""
    a = render(lambda p, r: paint_at(p, r, t0), size, **kw)
    b = render(lambda p, r: paint_at(p, r, t0 + dt), size, **kw)
    return a, b


def differing_pixels(a: QImage, b: QImage) -> int:
    """How many device pixels differ between two images of one size."""
    if a.size() != b.size():
        raise ValueError("images of different sizes")
    n = 0
    for y in range(a.height()):
        for x in range(a.width()):
            if a.pixel(x, y) != b.pixel(x, y):
                n += 1
    return n


# ====================================================================== colours
def color_at(img: QImage, x: int, y: int) -> QColor:
    """The colour of device pixel (x, y)."""
    return QColor.fromRgba(img.pixel(x, y))


def distance(a: QColor, b: QColor) -> int:
    """The largest channel difference of two colours (0..255)."""
    return max(abs(a.red() - b.red()), abs(a.green() - b.green()), abs(a.blue() - b.blue()))


def near(a: QColor, b: QColor, tol: int = 12) -> bool:
    return distance(a, b) <= tol


def luminance(c: QColor) -> float:
    def ch(v: float) -> float:
        v /= 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(c.red()) + 0.7152 * ch(c.green()) + 0.0722 * ch(c.blue())


def contrast(a: QColor, b: QColor) -> float:
    la, lb = luminance(a), luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def hsv(c: QColor) -> tuple[float, float, float]:
    """(hue in degrees, saturation 0..1, value 0..1)."""
    h, s, v = colorsys.rgb_to_hsv(c.red() / 255, c.green() / 255, c.blue() / 255)
    return h * 360.0, s, v


def hue_class(c: QColor) -> str:
    """'gray' for an unsaturated colour, else red / amber / yellow / green / cyan / blue / violet / magenta."""
    h, s, v = hsv(c)
    if s < 0.22 or v < 0.15:
        return "gray"
    if h < 18 or h >= 345:
        return "red"
    if h < 50:
        return "amber"
    if h < 75:
        return "yellow"
    if h < 165:
        return "green"
    if h < 195:
        return "cyan"
    if h < 255:
        return "blue"
    if h < 290:
        return "violet"
    return "magenta"


def dominant_class(colors: Iterable[QColor]) -> str:
    """The most frequent non-gray hue class ('' when every colour is gray)."""
    counts: dict[str, int] = {}
    for c in colors:
        k = hue_class(c)
        if k != "gray":
            counts[k] = counts.get(k, 0) + 1
    return max(counts, key=counts.get) if counts else ""


# ====================================================================== geometry
def matching(img: QImage, pred: Callable[[QColor], bool], rect: QRect | None = None) -> list[tuple[int, int]]:
    """Device pixels (x, y) inside ``rect`` (device px; default all) whose colour satisfies ``pred``."""
    r = rect or QRect(0, 0, img.width(), img.height())
    out = []
    for y in range(max(0, r.top()), min(img.height(), r.bottom() + 1)):
        for x in range(max(0, r.left()), min(img.width(), r.right() + 1)):
            if pred(color_at(img, x, y)):
                out.append((x, y))
    return out


def filled_columns(img: QImage, pred: Callable[[QColor], bool], y: int) -> list[int]:
    """The x of every device pixel in row ``y`` whose colour satisfies ``pred``."""
    return [x for x in range(img.width()) if pred(color_at(img, x, y))]


def full_rows(img: QImage, pred: Callable[[QColor], bool], x0: int = 0, x1: int | None = None) -> list[int]:
    """The rows y where every pixel from x0 to x1 (device px, inclusive; default the whole width) satisfies
    ``pred``."""
    x1 = img.width() - 1 if x1 is None else x1
    return [y for y in range(img.height()) if all(pred(color_at(img, x, y)) for x in range(x0, x1 + 1))]


def column_rows(img: QImage, pred: Callable[[QColor], bool], x: int) -> list[int]:
    """The y of every device pixel in column ``x`` whose colour satisfies ``pred``."""
    return [y for y in range(img.height()) if pred(color_at(img, x, y))]


def runs(xs: list[int]) -> list[tuple[int, int]]:
    """Sorted integers -> maximal runs (first, last)."""
    out: list[tuple[int, int]] = []
    for x in sorted(xs):
        if out and out[-1][1] == x - 1:
            out[-1] = (out[-1][0], x)
        else:
            out.append((x, x))
    return out


def ring(rect: QRect, width: int = 2) -> list[tuple[int, int]]:
    """The device pixels of the ``width`` px wide border ring just inside ``rect``."""
    out = []
    for y in range(rect.top(), rect.bottom() + 1):
        for x in range(rect.left(), rect.right() + 1):
            if (x - rect.left() < width or rect.right() - x < width or y - rect.top() < width
                    or rect.bottom() - y < width):
                out.append((x, y))
    return out


def strongest_contrast(img: QImage, points: Iterable[tuple[int, int]], bg: QColor) -> float:
    """The largest contrast of any of the given device pixels against ``bg`` (1.0 for none)."""
    best = 1.0
    for x, y in points:
        if 0 <= x < img.width() and 0 <= y < img.height():
            best = max(best, contrast(color_at(img, x, y), bg))
    return best


def device_rect(rect: QRect, dpr: float) -> QRect:
    """A logical rect in device pixels."""
    return QRect(round(rect.x() * dpr), round(rect.y() * dpr), max(1, round(rect.width() * dpr)),
                 max(1, round(rect.height() * dpr)))


def composite_icon(icon, size: int, bg: QColor, *, dpr: float = 1.0, mode=None) -> QImage:
    """``icon`` painted at ``size`` logical px over ``bg`` (what the screen shows of it)."""
    from PySide6.QtGui import QIcon

    def paint(p, r):
        icon.paint(p, r, Qt.AlignCenter, mode if mode is not None else QIcon.Normal)
    return render(paint, (size, size), dpr=dpr, bg=bg)

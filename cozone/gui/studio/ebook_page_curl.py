"""2.5D physical skeuomorphic page-curl and smooth slide transition engine for e-book readers."""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import os
from typing import Callable
import weakref

from PySide6.QtCore import QEasingCurve, QEvent, QPointF, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QTransform,
)
from PySide6.QtWidgets import QWidget

try:
    import shiboken6 as _shiboken6
except ImportError:  # pragma: no cover - PySide6 ships shiboken6
    _shiboken6 = None

from . import motion as _motion_mod
from . import theme as _theme_mod
from .qt_utils import wcag_rel_luminance as _wcag_rel_luminance
from .theme import DARK_THEMES, resolved_tokens, studio_theme

_log = logging.getLogger("cozone.ebook_page_curl")

PAGE_TURN_STYLES: tuple[tuple[str, str], ...] = (
    ("curl", "仿真翻页"),
    ("slide", "平滑滑动"),
    ("none", "无动画"),
)
DEFAULT_PAGE_TURN_STYLE: str = "curl"

_STYLE_ALIASES: dict[str, str] = {
    "curl": "curl",
    "realistic": "curl",
    "skeuomorphic": "curl",
    "仿真": "curl",
    "仿真翻页": "curl",
    "slide": "slide",
    "smooth": "slide",
    "滑动": "slide",
    "平滑滑动": "slide",
    "none": "none",
    "off": "none",
    "instant": "none",
    "无": "none",
    "无动画": "none",
}

_TRUTHY_ENV: frozenset[str] = frozenset(("1", "true", "yes", "on"))


def _active_theme_tokens(*, is_dark_override: bool | None = None) -> dict[str, str]:
    """Resolve active theme tokens dynamically from ``studio_theme`` (and optional ``studio_theme.colors``)."""
    active_name = str(getattr(studio_theme, "name", "obsidian") or "obsidian")
    accent_key = str(getattr(studio_theme, "accent_key", "cobalt") or "cobalt")
    target_name = active_name
    if is_dark_override is not None:
        want_dark = bool(is_dark_override)
        if want_dark != (active_name in DARK_THEMES):
            target_name = "obsidian" if want_dark else "alabaster"
    toks = dict(resolved_tokens(target_name, accent_key))
    if target_name == active_name:
        ext_colors = getattr(studio_theme, "colors", None)
        if isinstance(ext_colors, dict):
            for k, v in ext_colors.items():
                if isinstance(k, str) and isinstance(v, (str, QColor)):
                    toks[k] = v.name() if isinstance(v, QColor) else v
    return toks


def _theme_qcolor(toks: dict[str, str], role: str, fallback_role: str = "card") -> QColor:
    raw = toks.get(role) or toks.get(fallback_role) or studio_theme.token(fallback_role)
    col = QColor(raw) if isinstance(raw, str) else QColor(raw)
    if col.isValid():
        return col
    return studio_theme.color(fallback_role)


def _clamp_u8(val: float) -> int:
    return max(0, min(255, int(round(val))))


def _mix_rgb(a: QColor, b: QColor, weight_b: float, *, alpha: int = 255) -> QColor:
    w = max(0.0, min(1.0, float(weight_b)))
    inv = 1.0 - w
    return QColor(
        _clamp_u8(a.red() * inv + b.red() * w),
        _clamp_u8(a.green() * inv + b.green() * w),
        _clamp_u8(a.blue() * inv + b.blue() * w),
        _clamp_u8(alpha),
    )


def _scale_rgb(col: QColor, factor: float, *, alpha: int = 255) -> QColor:
    f = max(0.0, float(factor))
    return QColor(
        _clamp_u8(col.red() * f),
        _clamp_u8(col.green() * f),
        _clamp_u8(col.blue() * f),
        _clamp_u8(alpha),
    )


def _with_alpha(col: QColor, alpha: float) -> QColor:
    return QColor(col.red(), col.green(), col.blue(), _clamp_u8(alpha))


def _color_luminance(col: QColor) -> float:
    return max(0.0, min(1.0, float(_wcag_rel_luminance(col, theme_mod=_theme_mod))))


@dataclass(frozen=True)
class PageCurlShading:
    """Theme- and paper-derived 2.5D shading palette for seamless dark and Soft Sand curls."""

    paper_bg: QColor
    paper_border: QColor
    is_dark_paper: bool
    backside_color: QColor
    shadow_color: QColor
    highlight_color: QColor
    outline_color: QColor
    cast_shadow_alpha: int
    drop_shadow_alpha: int
    slide_shadow_alpha: int
    spine_shadow_alpha: int
    spine_highlight_alpha: int
    cyl_highlight_alpha: int
    cyl_crease_alpha: int
    bleed_opacity: float


def derive_page_curl_shading(
    paper_bg: QColor | str | None = None,
    paper_border: QColor | str | None = None,
    *,
    is_dark_paper: bool | None = None,
) -> PageCurlShading:
    """Derive page-curl backside tint, crease specular highlight, and shadow alphas dynamically."""
    explicit_bg = _try_qcolor(paper_bg)
    if explicit_bg is not None:
        bg_col = explicit_bg
        dark = bool(is_dark_paper) if is_dark_paper is not None else (_color_luminance(bg_col) < 0.25)
    else:
        dark = bool(is_dark_paper) if is_dark_paper is not None else bool(studio_theme.is_dark)
        toks_for_bg = _active_theme_tokens(is_dark_override=dark)
        bg_col = _theme_qcolor(toks_for_bg, "card", "bg")

    toks = _active_theme_tokens(is_dark_override=dark)
    theme_bg = _theme_qcolor(toks, "bg", "surface")
    theme_text = _theme_qcolor(toks, "text", "fg" if "fg" in toks else "text")
    theme_border = _theme_qcolor(toks, "border", "border_strong")

    explicit_border = _try_qcolor(paper_border)
    if explicit_border is not None:
        border_col = explicit_border
    else:
        border_col = _mix_rgb(bg_col, theme_border, 0.72) if explicit_bg is not None else theme_border

    bg_lum = _color_luminance(bg_col)
    border_lum = _color_luminance(border_col)

    if dark:
        lift_anchor = (
            _mix_rgb(border_col, theme_text, 0.14)
            if abs(border_lum - bg_lum) >= 0.015
            else _mix_rgb(bg_col, theme_text, 0.18)
        )
        backside = _mix_rgb(bg_col, lift_anchor, 0.30)
        if backside == bg_col:
            backside = _mix_rgb(bg_col, theme_text, 0.08)

        shadow_col = _scale_rgb(_mix_rgb(theme_bg, bg_col, 0.25), 0.35)
        highlight_col = _mix_rgb(bg_col, theme_text, 0.70)
        outline_col = _with_alpha(_mix_rgb(border_col, theme_text, 0.08), 192)

        lum_k = max(0.0, min(1.0, bg_lum / 0.25))
        cast_alpha = _clamp_u8(188 - 14 * lum_k)
        drop_alpha = _clamp_u8(74 - 8 * lum_k)
        slide_alpha = _clamp_u8(114 - 10 * lum_k)
        spine_shadow_alpha = _clamp_u8(134 - 12 * lum_k)
        spine_hi_alpha = _clamp_u8(20 + 6 * lum_k)
        cyl_hi_alpha = _clamp_u8(38 + 8 * lum_k)
        cyl_crease_alpha = _clamp_u8(134 - 10 * lum_k)
        bleed = 0.08
    else:
        shade_anchor = (
            _mix_rgb(border_col, bg_col, 0.15)
            if abs(bg_lum - border_lum) >= 0.03
            else _scale_rgb(bg_col, 0.86)
        )
        backside = _mix_rgb(bg_col, shade_anchor, 0.32)

        paper_deep = _scale_rgb(bg_col, 0.24)
        shadow_col = _scale_rgb(_mix_rgb(_mix_rgb(theme_text, border_col, 0.12), paper_deep, 0.25), 0.62)

        # Glare-free soft specular sheen derived from the active paper (strictly below pure white)
        highlight_col = QColor(
            min(250, max(bg_col.red(), bg_col.red() + 9)),
            min(250, max(bg_col.green(), bg_col.green() + 9)),
            min(250, max(bg_col.blue(), bg_col.blue() + 9)),
            255,
        )
        outline_col = _with_alpha(_mix_rgb(border_col, shadow_col, 0.10), 208)

        cast_alpha = _clamp_u8(104 + 32 * bg_lum)
        drop_alpha = _clamp_u8(34 + 16 * bg_lum)
        slide_alpha = _clamp_u8(50 + 18 * bg_lum)
        spine_shadow_alpha = _clamp_u8(58 + 20 * bg_lum)
        spine_hi_alpha = _clamp_u8(52 + 28 * bg_lum)
        cyl_hi_alpha = _clamp_u8(88 + 38 * bg_lum)
        cyl_crease_alpha = _clamp_u8(68 + 24 * bg_lum)
        bleed = 0.11

    return PageCurlShading(
        paper_bg=QColor(bg_col.red(), bg_col.green(), bg_col.blue(), 255),
        paper_border=QColor(border_col.red(), border_col.green(), border_col.blue(), 255),
        is_dark_paper=dark,
        backside_color=backside,
        shadow_color=shadow_col,
        highlight_color=highlight_col,
        outline_color=outline_col,
        cast_shadow_alpha=cast_alpha,
        drop_shadow_alpha=drop_alpha,
        slide_shadow_alpha=slide_alpha,
        spine_shadow_alpha=spine_shadow_alpha,
        spine_highlight_alpha=spine_hi_alpha,
        cyl_highlight_alpha=cyl_hi_alpha,
        cyl_crease_alpha=cyl_crease_alpha,
        bleed_opacity=bleed,
    )


def normalize_page_turn_style(raw: str | None) -> str:
    """Normalize user or preference page-turn style names into ``'curl'``, ``'slide'``, or ``'none'``."""
    if raw is None:
        return DEFAULT_PAGE_TURN_STYLE
    key = str(raw).strip().lower()
    if not key:
        return DEFAULT_PAGE_TURN_STYLE
    return _STYLE_ALIASES.get(key, DEFAULT_PAGE_TURN_STYLE)


def _qt_valid(obj: object | None) -> bool:
    """Return True when ``obj`` is a live, non-deleted Qt C++ object."""
    if obj is None:
        return False
    if _shiboken6 is not None:
        try:
            return bool(_shiboken6.isValid(obj))
        except TypeError:
            return True
    return True


def _try_qcolor(val: QColor | str | None) -> QColor | None:
    if isinstance(val, QColor):
        return QColor(val) if val.isValid() else None
    if isinstance(val, str) and val.strip():
        col = QColor(val.strip())
        if col.isValid():
            return col
    return None


def _as_qcolor(val: QColor | str | None, fallback: QColor) -> QColor:
    parsed = _try_qcolor(val)
    return parsed if parsed is not None else QColor(fallback)


def _clamp_touch_y(ratio: float) -> float:
    try:
        v = float(ratio)
    except (TypeError, ValueError):
        v = 0.78
    if not math.isfinite(v):
        v = 0.78
    return max(0.05, min(0.95, v))


def _is_reduced_motion(widget: QWidget | None = None) -> bool:
    """Check reduced-motion preferences without treating offscreen Qt test runs as reduced."""
    for attr in ("is_reduced_motion", "_is_reduced_motion"):
        fn = getattr(_motion_mod, attr, None)
        if callable(fn):
            try:
                if bool(fn()):
                    return True
            except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
                _log.debug("motion reduced check %s skipped: %s", attr, exc)
    try:
        from ..motion_policy import _FORCE_PROPERTY, _reduce_motion_env

        if str(_reduce_motion_env() or "").strip().lower() in _TRUTHY_ENV:
            return True
        app = QGuiApplication.instance()
        if app is not None and _qt_valid(app):
            prop = app.property(_FORCE_PROPERTY)
            if isinstance(prop, str):
                if prop.strip().lower() in _TRUTHY_ENV:
                    return True
            elif prop is True or (type(prop) is int and prop == 1):
                return True
    except (ImportError, AttributeError, RuntimeError, TypeError):
        env_raw = os.environ.get("COZONE_REDUCE_MOTION", "")
        if env_raw.strip().lower() in _TRUTHY_ENV:
            return True
    if widget is not None and _qt_valid(widget):
        try:
            clk = _motion_mod.window_frame_clock(widget)
            pol = getattr(clk, "policy", None) if clk is not None else None
            if pol is not None and bool(getattr(pol, "reduced", False)):
                return True
        except (AttributeError, RuntimeError, TypeError) as exc:
            _log.debug("window_frame_clock policy check skipped: %s", exc)
    return False


def _scaled_turn_duration(duration_ms: int) -> int:
    try:
        dur = int(duration_ms)
    except (TypeError, ValueError):
        dur = 280
    if dur <= 0:
        return 0
    fn = getattr(_motion_mod, "scaled_duration", None)
    if callable(fn):
        try:
            return int(fn(dur))
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            _log.debug("scaled_duration fallback: %s", exc)
    return max(55, dur)


@dataclass(frozen=True)
class PageCurlGeometry:
    """Exact 2.5D diagonal/cylindrical page-fold geometry for one animation frame."""

    book_rect: QRectF
    progress: float
    direction: int
    touch_y_ratio: float
    is_dual_spread: bool
    corner_origin: QPointF
    corner_peeled: QPointF
    fold_p1: QPointF
    fold_p2: QPointF
    fold_normal: QPointF
    uncurled_path: QPainterPath
    revealed_path: QPainterPath
    back_flap_poly: QPolygonF
    back_flap_path: QPainterPath
    reflect_transform: QTransform
    cast_shadow_width: float
    flap_shadow_width: float


def _dedup_points(pts: list[QPointF], eps: float = 1e-4) -> list[QPointF]:
    out: list[QPointF] = []
    for p in pts:
        if not out or math.hypot(p.x() - out[-1].x(), p.y() - out[-1].y()) > eps:
            out.append(p)
    if len(out) > 1 and math.hypot(out[0].x() - out[-1].x(), out[0].y() - out[-1].y()) <= eps:
        out.pop()
    return out


def _clip_polygon_half_plane(
    vertices: list[QPointF],
    line_point: QPointF,
    normal: QPointF,
    *,
    keep_positive: bool,
) -> list[QPointF]:
    """Sutherland-Hodgman clip of a convex polygon against ``(P - line_point) · normal >= 0`` (or ``<= 0``)."""
    if not vertices:
        return []
    sign = 1.0 if keep_positive else -1.0
    mx, my = line_point.x(), line_point.y()
    nx, ny = normal.x(), normal.y()

    def _signed(pt: QPointF) -> float:
        return sign * ((pt.x() - mx) * nx + (pt.y() - my) * ny)

    out: list[QPointF] = []
    n = len(vertices)
    for i in range(n):
        a = vertices[i]
        b = vertices[(i + 1) % n]
        da = _signed(a)
        db = _signed(b)
        a_in = da >= -1e-7
        b_in = db >= -1e-7
        if a_in and b_in:
            out.append(b)
        elif a_in and not b_in:
            denom = da - db
            t = 0.0 if abs(denom) < 1e-12 else max(0.0, min(1.0, da / denom))
            out.append(QPointF(a.x() + (b.x() - a.x()) * t, a.y() + (b.y() - a.y()) * t))
        elif not a_in and b_in:
            denom = da - db
            t = 0.0 if abs(denom) < 1e-12 else max(0.0, min(1.0, da / denom))
            out.append(QPointF(a.x() + (b.x() - a.x()) * t, a.y() + (b.y() - a.y()) * t))
            out.append(b)
    return _dedup_points(out)


def _line_rect_intersections(
    rect: QRectF,
    line_point: QPointF,
    normal: QPointF,
) -> tuple[QPointF, QPointF]:
    """Return the two intersection endpoints of line ``(P - line_point) · normal = 0`` with ``rect``."""
    x0, y0, x1, y1 = rect.left(), rect.top(), rect.right(), rect.bottom()
    mx, my = line_point.x(), line_point.y()
    nx, ny = normal.x(), normal.y()
    eps = 1e-5
    hits: list[QPointF] = []

    if abs(ny) > 1e-9:
        for x in (x0, x1):
            y = my - nx * (x - mx) / ny
            if y0 - eps <= y <= y1 + eps:
                hits.append(QPointF(x, max(y0, min(y1, y))))
    if abs(nx) > 1e-9:
        for y in (y0, y1):
            x = mx - ny * (y - my) / nx
            if x0 - eps <= x <= x1 + eps:
                hits.append(QPointF(max(x0, min(x1, x)), y))

    unique: list[QPointF] = []
    for p in hits:
        if all(math.hypot(p.x() - q.x(), p.y() - q.y()) > 1e-3 for q in unique):
            unique.append(p)

    if len(unique) >= 2:
        # Tangent vector along fold line; choose extreme endpoints sorted top-to-bottom.
        tx, ty = -ny, nx
        unique.sort(key=lambda p: (p.x() - mx) * tx + (p.y() - my) * ty)
        p1, p2 = unique[0], unique[-1]
        if p1.y() > p2.y() or (abs(p1.y() - p2.y()) <= 1e-6 and p1.x() > p2.x()):
            p1, p2 = p2, p1
        return p1, p2

    # Fallback vertical segment through clamped midpoint (never degenerate).
    cx = max(x0, min(x1, mx))
    return QPointF(cx, y0), QPointF(cx, y1)


def _polygon_to_path(points: list[QPointF]) -> QPainterPath:
    path = QPainterPath()
    path.setFillRule(Qt.OddEvenFill)
    if len(points) >= 3:
        path.addPolygon(QPolygonF(points))
        path.closeSubpath()
    return path


def _reflection_transform(line_point: QPointF, normal: QPointF) -> QTransform:
    """Build exact 2D isometric reflection ``QTransform`` across ``(Q - line_point) · normal = 0``."""
    nx, ny = normal.x(), normal.y()
    d0 = line_point.x() * nx + line_point.y() * ny
    m11 = 1.0 - 2.0 * nx * nx
    m12 = -2.0 * nx * ny
    m21 = m12
    m22 = 1.0 - 2.0 * ny * ny
    dx = 2.0 * d0 * nx
    dy = 2.0 * d0 * ny
    return QTransform(m11, m12, m21, m22, dx, dy)


def _corner_bias_for_touch_y(ty: float) -> float:
    """Smooth corner peel bias: gentle cylindrical roll in ``[0.42..0.58]``, pronounced diagonal near corners."""
    dist = abs(ty - 0.5)
    if dist <= 0.08:
        return 0.12 + 0.16 * (dist / 0.08)
    u = min(1.0, (dist - 0.08) / 0.37)
    return 0.28 + 1.57 * (u ** 0.85)


def compute_page_curl_geometry(
    book_rect: QRectF,
    progress: float,
    *,
    direction: int = 1,
    touch_y_ratio: float = 0.78,
    is_dual_spread: bool = True,
) -> PageCurlGeometry:
    """Compute exact perpendicular-bisector fold geometry, clipped regions, and reflection matrix."""
    rect = QRectF(book_rect).normalized()
    if rect.width() < 2.0:
        rect.setWidth(2.0)
    if rect.height() < 2.0:
        rect.setHeight(2.0)

    try:
        raw_p = float(progress)
    except (TypeError, ValueError):
        raw_p = 0.001
    if not math.isfinite(raw_p):
        raw_p = 0.001
    t = max(0.001, min(0.999, raw_p))
    d = 1 if int(direction) >= 0 else -1
    ty = _clamp_touch_y(touch_y_ratio)
    dual = bool(is_dual_spread)

    x0, y0, x1, y1 = rect.left(), rect.top(), rect.right(), rect.bottom()
    w = rect.width()
    h = rect.height()

    # Origin corner on turning edge biased by touch_y_ratio.
    from_bottom = ty >= 0.5
    origin_x = x1 if d > 0 else x0
    origin_y = y1 if from_bottom else y0
    corner_origin = QPointF(origin_x, origin_y)

    # Sweep peeled corner across 2*W so fold bisector travels smoothly from turning edge to opposite edge.
    horiz_travel = 2.0 * w * t
    arch = math.sin(math.pi * t)
    corner_bias = _corner_bias_for_touch_y(ty)
    raw_lift = 0.085 * h * arch * corner_bias
    # Bound lift so opposite spine/edge corners always remain strictly inside the uncurled half-plane.
    max_safe_lift = min(0.42 * h, 1.70 * w * math.sqrt(t * (1.0 - t)))
    lift = max(0.0, min(raw_lift, max_safe_lift))

    peeled_x = (x1 - horiz_travel) if d > 0 else (x0 + horiz_travel)
    peeled_y = (y1 - lift) if from_bottom else (y0 + lift)
    corner_peeled = QPointF(peeled_x, peeled_y)

    # Perpendicular bisector of segment (corner_origin -> corner_peeled).
    vx = corner_peeled.x() - corner_origin.x()
    vy = corner_peeled.y() - corner_origin.y()
    vlen = math.hypot(vx, vy)
    if vlen < 1e-9:
        fold_normal = QPointF(-1.0 if d > 0 else 1.0, 0.0)
    else:
        fold_normal = QPointF(vx / vlen, vy / vlen)

    midpoint = QPointF(
        0.5 * (corner_origin.x() + corner_peeled.x()),
        0.5 * (corner_origin.y() + corner_peeled.y()),
    )
    fold_p1, fold_p2 = _line_rect_intersections(rect, midpoint, fold_normal)
    reflect = _reflection_transform(midpoint, fold_normal)

    # Exact Sutherland-Hodgman half-plane clipping of book rectangle against the fold line.
    book_verts = [
        QPointF(x0, y0),
        QPointF(x1, y0),
        QPointF(x1, y1),
        QPointF(x0, y1),
    ]
    uncurled_verts = _clip_polygon_half_plane(book_verts, midpoint, fold_normal, keep_positive=True)
    peeled_verts = _clip_polygon_half_plane(book_verts, midpoint, fold_normal, keep_positive=False)

    # Ensure non-degenerate polygons even at extreme progress clamps.
    if len(peeled_verts) < 3:
        peeled_verts = [fold_p1, fold_p2, corner_origin]
    if len(uncurled_verts) < 3:
        opp_x = x0 if d > 0 else x1
        uncurled_verts = [fold_p1, fold_p2, QPointF(opp_x, y1), QPointF(opp_x, y0)]

    back_flap_pts = [reflect.map(pt) for pt in peeled_verts]
    back_flap_poly = QPolygonF(back_flap_pts)

    # Rounded page book clip (matches DualSpreadCanvas 10.0px radius).
    radius = min(10.0 if dual else 8.0, w * 0.25, h * 0.25)
    book_clip = QPainterPath()
    book_clip.setFillRule(Qt.OddEvenFill)
    book_clip.addRoundedRect(rect, radius, radius)

    uncurled_raw = _polygon_to_path(uncurled_verts)
    revealed_raw = _polygon_to_path(peeled_verts)
    uncurled_path = uncurled_raw.intersected(book_clip)
    uncurled_path.setFillRule(Qt.OddEvenFill)
    revealed_path = revealed_raw.intersected(book_clip)
    revealed_path.setFillRule(Qt.OddEvenFill)

    # Reflect the rounded revealed sheet so the curling corner preserves rounded page geometry,
    # then bound horizontally to book_rect with subtle vertical lift overhang.
    overhang = min(6.0 if dual else 3.0, h * 0.08)
    flap_bound = QPainterPath()
    flap_bound.setFillRule(Qt.OddEvenFill)
    flap_bound.addRoundedRect(
        rect.adjusted(0.0, -overhang, 0.0, overhang),
        radius,
        radius,
    )

    if not revealed_path.isEmpty():
        reflected_sheet = reflect.map(revealed_path)
        reflected_sheet.setFillRule(Qt.OddEvenFill)
        back_flap_path = reflected_sheet.intersected(flap_bound)
    else:
        raw_flap = _polygon_to_path(back_flap_pts)
        back_flap_path = raw_flap.intersected(flap_bound)
    back_flap_path.setFillRule(Qt.OddEvenFill)

    cast_shadow_width = max(8.0, min(w * 0.16, 14.0 + 0.11 * w * arch))
    flap_shadow_width = max(6.0, min(w * 0.12, 10.0 + 0.085 * w * arch))

    return PageCurlGeometry(
        book_rect=rect,
        progress=t,
        direction=d,
        touch_y_ratio=ty,
        is_dual_spread=dual,
        corner_origin=corner_origin,
        corner_peeled=corner_peeled,
        fold_p1=fold_p1,
        fold_p2=fold_p2,
        fold_normal=fold_normal,
        uncurled_path=uncurled_path,
        revealed_path=revealed_path,
        back_flap_poly=back_flap_poly,
        back_flap_path=back_flap_path,
        reflect_transform=reflect,
        cast_shadow_width=cast_shadow_width,
        flap_shadow_width=flap_shadow_width,
    )


def _draw_pixmap_hidpi(painter: QPainter, target_rect: QRectF, pm: QPixmap) -> None:
    """Draw ``pm`` into logical ``target_rect`` with exact physical-pixel source bounds (HiDPI safe)."""
    if pm.isNull() or target_rect.isEmpty():
        return
    src = QRectF(0.0, 0.0, float(pm.width()), float(pm.height()))
    painter.drawPixmap(target_rect, pm, src)


def _paper_backside_color(paper_bg: QColor, *, is_dark_paper: bool) -> QColor:
    return derive_page_curl_shading(paper_bg, is_dark_paper=is_dark_paper).backside_color


def _draw_center_spine_crease(
    painter: QPainter,
    book_rect: QRectF,
    book_clip: QPainterPath,
    *,
    shading: PageCurlShading,
    opacity: float = 0.55,
) -> None:
    """Blend a subtle open-book center-spine crease across ``book_rect``."""
    cx = book_rect.center().x()
    spine_half = max(14.0, min(32.0, book_rect.width() * 0.032))
    grad = QLinearGradient(cx - spine_half, book_rect.top(), cx + spine_half, book_rect.top())
    scale = max(0.0, min(1.0, float(opacity)))
    sh = shading.shadow_color
    hi = shading.highlight_color
    sa = float(shading.spine_shadow_alpha) * scale
    ha = float(shading.spine_highlight_alpha) * scale

    grad.setColorAt(0.0, _with_alpha(sh, 0))
    grad.setColorAt(0.36, _with_alpha(sh, sa * 0.34))
    grad.setColorAt(0.488, _with_alpha(sh, sa))
    grad.setColorAt(0.50, _with_alpha(hi, ha))
    grad.setColorAt(0.512, _with_alpha(sh, sa * 0.90))
    grad.setColorAt(0.64, _with_alpha(sh, sa * 0.29))
    grad.setColorAt(1.0, _with_alpha(sh, 0))

    painter.save()
    painter.setClipPath(book_clip)
    painter.setPen(Qt.NoPen)
    painter.fillRect(
        QRectF(cx - spine_half, book_rect.top(), spine_half * 2.0, book_rect.height()),
        grad,
    )
    painter.restore()


def _render_slide_frame(
    painter: QPainter,
    stage_rect: QRectF,
    before_pm: QPixmap,
    after_pm: QPixmap,
    book_rect: QRectF,
    *,
    progress: float,
    direction: int,
    is_dual_spread: bool,
    shading: PageCurlShading,
) -> None:
    """Paint smooth horizontal card glide with leading-edge seam shadow inside ``book_rect``."""
    rect = QRectF(book_rect).normalized()
    w = max(2.0, rect.width())
    h = max(2.0, rect.height())
    u = max(0.0, min(1.0, float(progress)))
    d = 1 if int(direction) >= 0 else -1
    arch = math.sin(math.pi * u)

    _draw_pixmap_hidpi(painter, stage_rect, after_pm)

    radius = min(10.0 if is_dual_spread else 8.0, w * 0.25, h * 0.25)
    book_clip = QPainterPath()
    book_clip.setFillRule(Qt.OddEvenFill)
    book_clip.addRoundedRect(rect, radius, radius)

    dx_before = -d * u * w
    dx_after = d * (1.0 - u) * w
    seam_x = (rect.right() - u * w) if d > 0 else (rect.left() + u * w)

    painter.save()
    painter.setClipPath(book_clip)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

    if d > 0:
        before_clip = QRectF(rect.left(), rect.top(), max(0.0, seam_x - rect.left()), h)
        after_clip = QRectF(seam_x, rect.top(), max(0.0, rect.right() - seam_x), h)
    else:
        after_clip = QRectF(rect.left(), rect.top(), max(0.0, seam_x - rect.left()), h)
        before_clip = QRectF(seam_x, rect.top(), max(0.0, rect.right() - seam_x), h)

    # Outgoing card sliding away (strictly clipped to its side of the seam so stage margins never bleed).
    if before_clip.width() > 0.25:
        painter.save()
        painter.setClipRect(before_clip, Qt.IntersectClip)
        painter.translate(dx_before, 0.0)
        _draw_pixmap_hidpi(painter, stage_rect, before_pm)
        painter.restore()

    # Incoming card gliding in (strictly clipped to its side of the seam).
    if after_clip.width() > 0.25:
        painter.save()
        painter.setClipRect(after_clip, Qt.IntersectClip)
        painter.translate(dx_after, 0.0)
        _draw_pixmap_hidpi(painter, stage_rect, after_pm)
        painter.restore()

    # Leading-edge shadow cast across the seam.
    shadow_w = max(14.0, min(42.0, w * 0.055))
    if d > 0:
        s_rect = QRectF(seam_x, rect.top(), shadow_w, h)
        s_grad = QLinearGradient(seam_x, rect.top(), seam_x + shadow_w, rect.top())
    else:
        s_rect = QRectF(seam_x - shadow_w, rect.top(), shadow_w, h)
        s_grad = QLinearGradient(seam_x, rect.top(), seam_x - shadow_w, rect.top())

    sh = shading.shadow_color
    peak = float(shading.slide_shadow_alpha) * (0.25 + 0.75 * arch)
    mid = float(shading.slide_shadow_alpha) * 0.37 * arch
    s_grad.setColorAt(0.0, _with_alpha(sh, peak))
    s_grad.setColorAt(0.38, _with_alpha(sh, mid))
    s_grad.setColorAt(1.0, _with_alpha(sh, 0))
    painter.setPen(Qt.NoPen)
    painter.fillRect(s_rect, s_grad)

    # Crisp 1px separator edge on sliding sheet.
    edge_col = _with_alpha(shading.paper_border, 190 * (0.3 + 0.7 * arch))
    painter.setPen(QPen(edge_col, 1.0))
    painter.drawLine(QPointF(seam_x, rect.top()), QPointF(seam_x, rect.bottom()))

    painter.restore()


def render_page_curl_frame(
    painter: QPainter,
    stage_rect: QRectF,
    before_pm: QPixmap,
    after_pm: QPixmap,
    book_rect: QRectF,
    *,
    progress: float,
    direction: int = 1,
    touch_y_ratio: float = 0.78,
    is_dual_spread: bool = True,
    paper_bg: QColor | str | None = None,
    paper_border: QColor | str | None = None,
    is_dark_paper: bool | None = None,
    style: str = DEFAULT_PAGE_TURN_STYLE,
) -> None:
    """Render one frame of physical 2.5D page-curl or smooth slide transition onto ``painter``."""
    stage = QRectF(stage_rect)
    if stage.isEmpty() or before_pm.isNull() or after_pm.isNull():
        return

    norm_style = normalize_page_turn_style(style)
    try:
        raw_p = float(progress)
    except (TypeError, ValueError):
        raw_p = 0.0
    if not math.isfinite(raw_p):
        raw_p = 0.0

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setClipRect(stage)

    if norm_style == "none" or raw_p >= 1.0:
        _draw_pixmap_hidpi(painter, stage, after_pm)
        painter.restore()
        return
    if raw_p <= 0.0:
        _draw_pixmap_hidpi(painter, stage, before_pm)
        painter.restore()
        return

    shading = derive_page_curl_shading(
        paper_bg,
        paper_border,
        is_dark_paper=is_dark_paper,
    )

    if norm_style == "slide":
        _render_slide_frame(
            painter,
            stage,
            before_pm,
            after_pm,
            book_rect,
            progress=raw_p,
            direction=direction,
            is_dual_spread=is_dual_spread,
            shading=shading,
        )
        painter.restore()
        return

    geom = compute_page_curl_geometry(
        book_rect,
        raw_p,
        direction=direction,
        touch_y_ratio=touch_y_ratio,
        is_dual_spread=is_dual_spread,
    )
    rect = geom.book_rect
    arch = math.sin(math.pi * geom.progress)
    nx, ny = geom.fold_normal.x(), geom.fold_normal.y()
    fold_mid = QPointF(
        0.5 * (geom.fold_p1.x() + geom.fold_p2.x()),
        0.5 * (geom.fold_p1.y() + geom.fold_p2.y()),
    )
    radius = min(10.0 if geom.is_dual_spread else 8.0, rect.width() * 0.25, rect.height() * 0.25)
    book_clip = QPainterPath()
    book_clip.setFillRule(Qt.OddEvenFill)
    book_clip.addRoundedRect(rect, radius, radius)

    sh = shading.shadow_color
    hi = shading.highlight_color

    # Background outside book_rect: clean target stage snapshot.
    _draw_pixmap_hidpi(painter, stage, after_pm)

    # Layer 1: Uncurled portion of the current page.
    if not geom.uncurled_path.isEmpty():
        painter.save()
        painter.setClipPath(geom.uncurled_path)
        _draw_pixmap_hidpi(painter, stage, before_pm)
        painter.restore()

    # Layer 2: Revealed portion of the target page + deep cast shadow under the fold.
    if not geom.revealed_path.isEmpty():
        painter.save()
        painter.setClipPath(geom.revealed_path)
        _draw_pixmap_hidpi(painter, stage, after_pm)

        s_end = QPointF(
            fold_mid.x() - nx * geom.cast_shadow_width,
            fold_mid.y() - ny * geom.cast_shadow_width,
        )
        cast_grad = QLinearGradient(fold_mid, s_end)
        strength = 0.35 + 0.65 * arch
        cast_peak = float(shading.cast_shadow_alpha)
        cast_grad.setColorAt(0.0, _with_alpha(sh, cast_peak * strength))
        cast_grad.setColorAt(0.19, _with_alpha(sh, cast_peak * 0.60 * strength))
        cast_grad.setColorAt(0.54, _with_alpha(sh, cast_peak * 0.22 * arch))
        cast_grad.setColorAt(1.0, _with_alpha(sh, 0))
        painter.setPen(Qt.NoPen)
        painter.fillRect(rect, cast_grad)
        painter.restore()

    # Subtle open-book center-spine crease blended on the open spread beneath the hovering curl.
    if geom.is_dual_spread:
        _draw_center_spine_crease(painter, rect, book_clip, shading=shading, opacity=0.45)

    # Layer 3: Soft multi-pass floating drop shadow under the curled flap's free edge.
    if not geom.back_flap_path.isEmpty() and not geom.uncurled_path.isEmpty():
        painter.save()
        painter.setClipPath(geom.uncurled_path)
        painter.setPen(Qt.NoPen)
        base_shift = 4.5 + 10.5 * arch
        base_drop_y = 2.0 + 4.5 * arch
        drop_peak = float(shading.drop_shadow_alpha)
        passes = (
            (1.35, drop_peak * 0.29 * arch),
            (0.85, drop_peak * 0.60 * arch),
            (0.45, drop_peak * (0.35 + 0.65 * arch)),
        )
        for mult, alpha_f in passes:
            alpha = _clamp_u8(alpha_f)
            if alpha <= 0:
                continue
            dx = nx * base_shift * mult
            dy = ny * base_shift * mult + base_drop_y * mult
            painter.save()
            painter.translate(dx, dy)
            painter.setBrush(_with_alpha(sh, alpha))
            painter.drawPath(geom.back_flap_path)
            painter.restore()
        painter.restore()

    # Layer 4: Curled back-of-paper flap with reverse ink bleed-through & cylindrical highlight.
    if not geom.back_flap_path.isEmpty():
        painter.save()
        painter.setClipPath(geom.back_flap_path)

        # 4a. Shaded paper backside fill derived dynamically from active paper.
        painter.setPen(Qt.NoPen)
        painter.fillPath(geom.back_flap_path, shading.backside_color)

        # 4b. Mirrored reverse-side ink bleed-through from the turning page.
        painter.save()
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.setTransform(geom.reflect_transform, combine=True)
        painter.setOpacity(shading.bleed_opacity)
        _draw_pixmap_hidpi(painter, stage, before_pm)
        painter.restore()

        # 4c. 3D cylindrical roll specular highlight & fold crease gradient.
        max_proj = 0.0
        for i in range(geom.back_flap_poly.count()):
            pt = geom.back_flap_poly.at(i)
            proj = (pt.x() - fold_mid.x()) * nx + (pt.y() - fold_mid.y()) * ny
            if proj > max_proj:
                max_proj = proj
        cyl_span = max(
            max(16.0, geom.flap_shadow_width),
            min(max_proj if max_proj > 1.0 else geom.flap_shadow_width, rect.width() * 0.68),
        )
        cyl_end = QPointF(fold_mid.x() + nx * cyl_span, fold_mid.y() + ny * cyl_span)
        cyl_grad = QLinearGradient(fold_mid, cyl_end)
        shade_k = 0.42 + 0.58 * arch
        crease_a = float(shading.cyl_crease_alpha)
        hi_a = float(shading.cyl_highlight_alpha)
        cyl_grad.setColorAt(0.0, _with_alpha(sh, crease_a * shade_k))
        cyl_grad.setColorAt(0.085, _with_alpha(sh, crease_a * 0.25 * shade_k))
        cyl_grad.setColorAt(0.24, _with_alpha(hi, hi_a * shade_k))
        cyl_grad.setColorAt(0.47, _with_alpha(hi, hi_a * 0.24 * arch))
        cyl_grad.setColorAt(0.77, _with_alpha(sh, crease_a * 0.18 * shade_k))
        cyl_grad.setColorAt(1.0, _with_alpha(sh, crease_a * 0.44 * shade_k))
        painter.fillPath(geom.back_flap_path, cyl_grad)
        painter.restore()

        # 4d. Crisp 1.0px paper-border outline around the curled sheet.
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(shading.outline_color, 1.0))
        painter.drawPath(geom.back_flap_path)

    painter.restore()


class PageCurlOverlay(QWidget):
    """Transparent QPainter overlay rendering animated and interactive 2.5D page turns."""

    turn_finished = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ebookPageCurlOverlay")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, False)
        self.setFocusPolicy(Qt.NoFocus)

        self._active: bool = False
        self._dragging: bool = False
        self._reverting: bool = False
        self._progress: float = 0.0
        self._style_mode: str = DEFAULT_PAGE_TURN_STYLE
        self._direction: int = 1
        self._is_dual_spread: bool = True
        self._touch_y_ratio: float = 0.78
        self._book_rect: QRectF = QRectF()
        self._before_pm: QPixmap | None = None
        self._after_pm: QPixmap | None = None
        init_shading = derive_page_curl_shading()
        self._paper_bg: QColor = QColor(init_shading.paper_bg)
        self._paper_border: QColor = QColor(init_shading.paper_border)
        self._is_dark_paper: bool = bool(init_shading.is_dark_paper)
        self._pending_on_revert: Callable[[], None] | None = None
        self._anim: QVariantAnimation | None = None
        self._anim_gen: int = 0

        self.hide()

    @property
    def is_active(self) -> bool:
        return bool(self._active) and _qt_valid(self)

    @property
    def progress(self) -> float:
        return float(self._progress)

    @property
    def style_mode(self) -> str:
        return str(self._style_mode)

    def _sync_parent_geometry(self) -> None:
        if not _qt_valid(self):
            return
        parent = self.parentWidget()
        if parent is not None and _qt_valid(parent):
            prect = parent.rect()
            if not prect.isEmpty() and self.geometry() != prect:
                self.setGeometry(prect)

    def _cancel_anim(self) -> None:
        self._anim_gen += 1
        anim = self._anim
        self._anim = None
        if anim is not None and _qt_valid(anim):
            try:
                anim.blockSignals(True)
                anim.stop()
                anim.deleteLater()
            except RuntimeError as exc:
                _log.debug("page-curl animation teardown skipped: %s", exc)

    def _start_progress_anim(self, start: float, end: float, duration_ms: int) -> None:
        self._cancel_anim()
        if not _qt_valid(self):
            return
        gen = self._anim_gen
        anim = QVariantAnimation(self)
        anim.setStartValue(float(start))
        anim.setEndValue(float(end))
        anim.setDuration(max(16, int(duration_ms)))
        anim.setEasingCurve(QEasingCurve.OutCubic)
        self_ref = weakref.ref(self)

        def _on_value(val: object) -> None:
            ov = self_ref()
            if ov is None or not _qt_valid(ov) or ov._anim_gen != gen or not ov._active:
                return
            try:
                ov._progress = max(0.0, min(1.0, float(val)))
            except (TypeError, ValueError):
                return
            ov.update()

        def _on_done() -> None:
            ov = self_ref()
            if ov is None or not _qt_valid(ov) or ov._anim_gen != gen:
                return
            ov._complete_transition(final_progress=float(end))

        anim.valueChanged.connect(_on_value)
        anim.finished.connect(_on_done)
        self._anim = anim
        anim.start()

    def _complete_transition(self, *, final_progress: float) -> None:
        self._cancel_anim()
        was_active = self._active
        pending_revert = self._pending_on_revert
        self._active = False
        self._dragging = False
        self._reverting = False
        self._pending_on_revert = None
        self._progress = max(0.0, min(1.0, float(final_progress)))
        self._before_pm = None
        self._after_pm = None

        if callable(pending_revert):
            try:
                pending_revert()
            except (RuntimeError, ValueError, TypeError, AttributeError, LookupError, OSError) as exc:
                _log.debug("page-curl revert callback error: %s", exc)
        if _qt_valid(self):
            self.hide()
            if was_active:
                self.turn_finished.emit()

    def start_turn(
        self,
        before_pm: QPixmap,
        after_pm: QPixmap,
        book_rect: QRectF,
        *,
        direction: int = 1,
        style: str = DEFAULT_PAGE_TURN_STYLE,
        is_dual_spread: bool = True,
        touch_y_ratio: float = 0.78,
        paper_bg: QColor | str | None = None,
        paper_border: QColor | str | None = None,
        is_dark_paper: bool | None = None,
        duration_ms: int = 280,
    ) -> bool:
        """Start an animated page turn from ``before_pm`` to ``after_pm``; returns ``False`` if bypassed."""
        if not _qt_valid(self):
            return False
        if self._active:
            self.finish_immediately()

        norm_style = normalize_page_turn_style(style)
        self._style_mode = norm_style
        if norm_style == "none" or _is_reduced_motion(self):
            self.hide()
            return False

        rect = QRectF(book_rect).normalized()
        if (
            before_pm is None
            or before_pm.isNull()
            or after_pm is None
            or after_pm.isNull()
            or rect.width() < 8.0
            or rect.height() < 8.0
        ):
            self.hide()
            return False

        eff_dur = _scaled_turn_duration(duration_ms)
        if eff_dur <= 0:
            self.hide()
            return False

        shading = derive_page_curl_shading(paper_bg, paper_border, is_dark_paper=is_dark_paper)
        self._sync_parent_geometry()
        self._before_pm = before_pm
        self._after_pm = after_pm
        self._book_rect = rect
        self._direction = 1 if int(direction) >= 0 else -1
        self._is_dual_spread = bool(is_dual_spread)
        self._touch_y_ratio = _clamp_touch_y(touch_y_ratio)
        self._paper_bg = QColor(shading.paper_bg)
        self._paper_border = QColor(shading.paper_border)
        self._is_dark_paper = bool(shading.is_dark_paper)
        self._active = True
        self._dragging = False
        self._reverting = False
        self._pending_on_revert = None
        self._progress = 0.001

        self.show()
        self.raise_()
        self.update()
        self._start_progress_anim(0.001, 1.0, eff_dur)
        return True

    def begin_drag(
        self,
        before_pm: QPixmap,
        after_pm: QPixmap,
        book_rect: QRectF,
        *,
        direction: int = 1,
        is_dual_spread: bool = True,
        touch_y_ratio: float = 0.78,
        paper_bg: QColor | str | None = None,
        paper_border: QColor | str | None = None,
        is_dark_paper: bool | None = None,
    ) -> None:
        """Enter interactive edge-drag page-curl mode."""
        if not _qt_valid(self):
            return
        if self._active:
            self.finish_immediately()

        rect = QRectF(book_rect).normalized()
        if (
            before_pm is None
            or before_pm.isNull()
            or after_pm is None
            or after_pm.isNull()
            or rect.width() < 8.0
            or rect.height() < 8.0
        ):
            return

        shading = derive_page_curl_shading(paper_bg, paper_border, is_dark_paper=is_dark_paper)
        self._sync_parent_geometry()
        self._style_mode = "curl"
        self._before_pm = before_pm
        self._after_pm = after_pm
        self._book_rect = rect
        self._direction = 1 if int(direction) >= 0 else -1
        self._is_dual_spread = bool(is_dual_spread)
        self._touch_y_ratio = _clamp_touch_y(touch_y_ratio)
        self._paper_bg = QColor(shading.paper_bg)
        self._paper_border = QColor(shading.paper_border)
        self._is_dark_paper = bool(shading.is_dark_paper)
        self._active = True
        self._dragging = True
        self._reverting = False
        self._pending_on_revert = None
        self._progress = 0.02

        self.show()
        self.raise_()
        self.update()

    def update_drag(self, progress: float, touch_y_ratio: float = 0.78) -> None:
        """Update interactive drag curl progress and vertical touch bias."""
        if not _qt_valid(self) or not self._active or not self._dragging:
            return
        try:
            p = float(progress)
        except (TypeError, ValueError):
            p = self._progress
        if not math.isfinite(p):
            p = self._progress
        self._sync_parent_geometry()
        self._progress = max(0.001, min(0.999, p))
        self._touch_y_ratio = _clamp_touch_y(touch_y_ratio)
        self.update()

    def end_drag(
        self,
        commit: bool,
        *,
        on_revert: Callable[[], None] | None = None,
    ) -> None:
        """Finish interactive drag by animating to commit (1.0) or spring-back revert (0.0)."""
        if not _qt_valid(self):
            return
        want_commit = bool(commit)
        revert_cb = on_revert if (not want_commit and callable(on_revert)) else None

        if not self._active:
            if revert_cb is not None:
                revert_cb()
            return

        self._dragging = False
        target = 1.0 if want_commit else 0.0
        self._reverting = not want_commit
        self._pending_on_revert = revert_cb

        if _is_reduced_motion(self) or self._style_mode == "none":
            self._complete_transition(final_progress=target)
            return

        rem = abs(target - self._progress)
        base_ms = int(round(max(90.0, min(260.0, 240.0 * rem + 55.0))))
        eff_dur = _scaled_turn_duration(base_ms)
        if eff_dur <= 0 or rem <= 1e-4:
            self._complete_transition(final_progress=target)
            return

        self._start_progress_anim(self._progress, target, eff_dur)

    def finish_immediately(self) -> None:
        """Immediately stop any active turn or drag, restore/hide cleanly, and emit ``turn_finished`` if active."""
        if not _qt_valid(self):
            self._cancel_anim()
            self._active = False
            self._dragging = False
            self._reverting = False
            self._pending_on_revert = None
            self._before_pm = None
            self._after_pm = None
            return
        final_p = 0.0 if self._reverting else 1.0
        self._complete_transition(final_progress=final_p)

    def render_frame_image(self, progress: float | None = None) -> QImage:
        """Render the current (or overridden ``progress``) overlay frame deterministically to a ``QImage``."""
        w = self.width() if _qt_valid(self) else 0
        h = self.height() if _qt_valid(self) else 0
        if (w <= 0 or h <= 0) and _qt_valid(self):
            parent = self.parentWidget()
            if parent is not None and _qt_valid(parent):
                w = max(w, parent.width())
                h = max(h, parent.height())
        if (w <= 0 or h <= 0) and self._before_pm is not None and not self._before_pm.isNull():
            dpr = max(1.0, float(self._before_pm.devicePixelRatio() or 1.0))
            w = max(1, int(round(self._before_pm.width() / dpr)))
            h = max(1, int(round(self._before_pm.height() / dpr)))
        if (w <= 0 or h <= 0) and not self._book_rect.isEmpty():
            w = max(1, int(math.ceil(self._book_rect.right())))
            h = max(1, int(math.ceil(self._book_rect.bottom())))

        size = QSize(max(1, int(w)), max(1, int(h)))
        img = QImage(size, QImage.Format_ARGB32_Premultiplied)
        img.fill(Qt.transparent)

        if (
            self._before_pm is None
            or self._before_pm.isNull()
            or self._after_pm is None
            or self._after_pm.isNull()
            or self._book_rect.isEmpty()
        ):
            return img

        p_val = self._progress if progress is None else float(progress)
        stage = QRectF(0.0, 0.0, float(size.width()), float(size.height()))
        painter = QPainter(img)
        try:
            render_page_curl_frame(
                painter,
                stage,
                self._before_pm,
                self._after_pm,
                self._book_rect,
                progress=p_val,
                direction=self._direction,
                touch_y_ratio=self._touch_y_ratio,
                is_dual_spread=self._is_dual_spread,
                paper_bg=self._paper_bg,
                paper_border=self._paper_border,
                is_dark_paper=self._is_dark_paper,
                style=self._style_mode,
            )
        finally:
            painter.end()
        return img

    def paintEvent(self, _event) -> None:  # noqa: N802
        if (
            not _qt_valid(self)
            or not self._active
            or self._before_pm is None
            or self._before_pm.isNull()
            or self._after_pm is None
            or self._after_pm.isNull()
            or self._book_rect.isEmpty()
        ):
            return
        w = self.width()
        h = self.height()
        if w <= 0 or h <= 0:
            return
        painter = QPainter(self)
        try:
            render_page_curl_frame(
                painter,
                QRectF(0.0, 0.0, float(w), float(h)),
                self._before_pm,
                self._after_pm,
                self._book_rect,
                progress=self._progress,
                direction=self._direction,
                touch_y_ratio=self._touch_y_ratio,
                is_dual_spread=self._is_dual_spread,
                paper_bg=self._paper_bg,
                paper_border=self._paper_border,
                is_dark_paper=self._is_dark_paper,
                style=self._style_mode,
            )
        finally:
            painter.end()

    def event(self, ev) -> bool:  # noqa: N802
        if ev is not None and ev.type() == QEvent.DeferredDelete:
            self._cancel_anim()
            self._active = False
            self._dragging = False
            self._pending_on_revert = None
            self._before_pm = None
            self._after_pm = None
        return super().event(ev)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._cancel_anim()
        self._active = False
        self._dragging = False
        self._pending_on_revert = None
        super().closeEvent(event)


__all__ = [
    "DEFAULT_PAGE_TURN_STYLE",
    "PAGE_TURN_STYLES",
    "PageCurlGeometry",
    "PageCurlOverlay",
    "PageCurlShading",
    "compute_page_curl_geometry",
    "derive_page_curl_shading",
    "normalize_page_turn_style",
    "render_page_curl_frame",
]

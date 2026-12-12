"""Library gallery virtual model and thumbnail card delegate."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import math
import os
import subprocess
import sys
import time

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QPointF, QRect, QRectF, QSize, Qt, QUrl, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QAbstractItemView, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QWidget

from ...core.library import author_label
from ..library_presentation import _fmt_date, _label_platform, tag_list, thumb_source, type_badge
from ..task_model import fmt_bytes
from ..thumbs import ThumbLoader
from .motion import motion_enabled
from .theme import mono_font, platform_accent, studio_theme
from .widgets import _bind_theme_changed, paint_checkbox_indicator


_PAGE_SIZE = 160
_TILE_W = 196
_TILE_IMG_H = 148
_TILE_H = 212
_ROLE_ROW = Qt.UserRole
_ROLE_THUMB_STATE = Qt.UserRole + 1


def _reveal_file_or_folder(path: str) -> bool:
    p = os.path.normpath(str(path or ""))
    if not p:
        return False
    if sys.platform == "win32" and os.path.isfile(p):
        try:
            exe = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "explorer.exe")
            subprocess.Popen(f'"{exe}" /select,"{p}"')
            return True
        except OSError:
            pass
    folder = p if os.path.isdir(p) else os.path.dirname(p)
    if folder and os.path.isdir(folder):
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        return True
    return False


class StudioLibraryModel(QAbstractListModel):
    """Virtual paged model over Library rows with async ThumbLoader integration."""

    more_requested = Signal()

    def __init__(self, loader: ThumbLoader, parent: QWidget | None = None):
        super().__init__(parent)
        self._loader = loader
        self._loader.ready.connect(self._on_thumb_ready)
        self.rows: list[dict] = []
        self._id_to_row: dict[int, int] = {}
        self._pix: dict[str, QPixmap] = {}
        self._pix_loaded_at: dict[str, float] = {}
        self._pending: set[str] = set()
        self._failed: set[str] = set()
        self._has_more = False

    def _rebuild_id_index(self) -> None:
        self._id_to_row = {int(r.get("id") or 0): i for i, r in enumerate(self.rows)}

    def reset_rows(self, rows: list[dict], *, has_more: bool = False) -> None:
        self.beginResetModel()
        self.rows = list(rows or [])
        self._rebuild_id_index()
        self._has_more = bool(has_more)
        self._loader.cancel_all()
        self._pending.clear()
        self.endResetModel()

    def sync_rows(self, rows: list[dict], *, has_more: bool = False) -> bool:
        """Incrementally sync library rows without discarding loaded thumbs or scroll position when IDs match."""
        items = list(rows or [])
        old_ids = [int(r.get("id") or 0) for r in self.rows]
        new_ids = [int(r.get("id") or 0) for r in items]
        if old_ids == new_ids:
            self._has_more = bool(has_more)
            changed_start: int | None = None
            for i, (old_r, new_r) in enumerate(zip(self.rows, items)):
                if old_r != new_r:
                    self.rows[i] = new_r
                    if changed_start is None:
                        changed_start = i
                elif changed_start is not None:
                    self.dataChanged.emit(self.index(changed_start, 0), self.index(i - 1, 0))
                    changed_start = None
            if changed_start is not None and items:
                self.dataChanged.emit(self.index(changed_start, 0), self.index(len(items) - 1, 0))
            return False
        if old_ids and len(new_ids) > len(old_ids) and new_ids[: len(old_ids)] == old_ids:
            for i in range(len(old_ids)):
                if self.rows[i] != items[i]:
                    self.rows[i] = items[i]
                    mi = self.index(i, 0)
                    self.dataChanged.emit(mi, mi)
            self.append_rows(items[len(old_ids) :], has_more=has_more)
            return False
        self.reset_rows(items, has_more=has_more)
        return True

    def append_rows(self, rows: list[dict], *, has_more: bool = False) -> None:
        items = list(rows or [])
        self._has_more = bool(has_more)
        if not items:
            return
        start = len(self.rows)
        self.beginInsertRows(QModelIndex(), start, start + len(items) - 1)
        self.rows.extend(items)
        for offset, row in enumerate(items):
            self._id_to_row[int(row.get("id") or 0)] = start + offset
        self.endInsertRows()

    def notify_ids(self, item_ids: set[int]) -> None:
        if not item_ids:
            return
        if len(self._id_to_row) == len(self.rows):
            for iid in item_ids:
                idx = self.index_of_id(int(iid))
                if idx >= 0:
                    mi = self.index(idx, 0)
                    self.dataChanged.emit(mi, mi)
            return
        for idx, row in enumerate(self.rows):
            if int(row.get("id") or 0) in item_ids:
                mi = self.index(idx, 0)
                self.dataChanged.emit(mi, mi)

    def clear_cache(self) -> None:
        self._pix.clear()
        self._pending.clear()
        self._failed.clear()

    def canFetchMore(self, parent: QModelIndex = QModelIndex()) -> bool:
        if parent.isValid():
            return False
        return self._has_more

    def fetchMore(self, parent: QModelIndex = QModelIndex()) -> None:
        if parent.isValid() or not self._has_more:
            return
        self._has_more = False
        self.more_requested.emit()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def row_at(self, row_idx: int) -> dict | None:
        if 0 <= row_idx < len(self.rows):
            return self.rows[row_idx]
        return None

    def index_of_id(self, item_id: int) -> int:
        target = int(item_id)
        idx = self._id_to_row.get(target)
        if idx is not None and 0 <= idx < len(self.rows):
            if int(self.rows[idx].get("id") or 0) == target:
                return idx
        self._rebuild_id_index()
        return self._id_to_row.get(target, -1)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        r = self.rows[index.row()]
        if role == _ROLE_ROW:
            return r
        if role == Qt.DisplayRole:
            return r.get("caption") or author_label(r) or r.get("work_id") or ""
        if role == Qt.DecorationRole:
            key = str(r.get("id") or "")
            if key in self._pix:
                return self._pix[key]
            src = thumb_source(r)
            if src and key not in self._pending and key not in self._failed:
                self._pending.add(key)
                self._loader.request(key, src)
            return None
        if role == _ROLE_THUMB_STATE:
            key = str(r.get("id") or "")
            if key in self._pix:
                return "ok"
            if key in self._pending:
                return "pending"
            if key in self._failed:
                return "failed"
            return "none"
        if role == Qt.ToolTipRole:
            author = author_label(r)
            plat = _label_platform(r.get("platform") or "")
            dt = _fmt_date(r.get("date") or "")
            cap = (r.get("caption") or "")[:180]
            return "\n".join(x for x in (f"{plat} · {author} · {dt}", cap) if x)
        return None

    def _on_thumb_ready(self, key: str, image: object) -> None:
        self._pending.discard(key)
        if isinstance(image, QImage) and not image.isNull():
            self._pix[key] = QPixmap.fromImage(image)
            self._pix_loaded_at[key] = time.perf_counter()
            # Keep memory bounded for very large libraries
            if len(self._pix) > 500:
                oldest = next(iter(self._pix))
                if oldest != key:
                    self._pix.pop(oldest, None)
                    self._pix_loaded_at.pop(oldest, None)
        else:
            self._failed.add(key)
        try:
            idx = self.index_of_id(int(key))
        except ValueError:
            idx = -1
        if idx >= 0:
            mi = self.index(idx, 0)
            self.dataChanged.emit(mi, mi, [Qt.DecorationRole, _ROLE_THUMB_STATE])


def _is_qt_valid(obj: object) -> bool:
    if obj is None:
        return False
    try:
        from shiboken6 import isValid

        return bool(isValid(obj))
    except (ImportError, TypeError):
        return True


def _srgb_channel(channel_8bit: int) -> float:
    c = max(0.0, min(1.0, float(channel_8bit) / 255.0))
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def _relative_luminance(color: QColor) -> float:
    return (
        0.2126 * _srgb_channel(color.red())
        + 0.7152 * _srgb_channel(color.green())
        + 0.0722 * _srgb_channel(color.blue())
    )


def contrast_ratio(fg: QColor, bg: QColor) -> float:
    """Return WCAG 2.1 contrast ratio between two opaque colors (1.0 .. 21.0)."""
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _with_alpha(color: QColor, alpha: int) -> QColor:
    out = QColor(color)
    out.setAlpha(max(0, min(255, int(alpha))))
    return out


def _composite_over(fg: QColor, backdrop: QColor) -> QColor:
    a = max(0.0, min(1.0, fg.alphaF()))
    r = int(round(fg.red() * a + backdrop.red() * (1.0 - a)))
    g = int(round(fg.green() * a + backdrop.green() * (1.0 - a)))
    b = int(round(fg.blue() * a + backdrop.blue() * (1.0 - a)))
    return QColor(r, g, b)


def _blend_color(src: QColor, dst: QColor, t: float) -> QColor:
    u = max(0.0, min(1.0, float(t)))
    r = int(round(src.red() + (dst.red() - src.red()) * u))
    g = int(round(src.green() + (dst.green() - src.green()) * u))
    b = int(round(src.blue() + (dst.blue() - src.blue()) * u))
    return QColor(r, g, b)


def _ensure_contrast(
    fg: QColor,
    backgrounds: tuple[QColor, ...],
    *,
    fallback_target: QColor,
    min_ratio: float = 4.5,
) -> QColor:
    """Nudge ``fg`` minimally toward ``fallback_target`` until WCAG contrast >= ``min_ratio`` on all ``backgrounds``."""
    base = QColor(fg)
    base.setAlpha(255)
    if not backgrounds or all(contrast_ratio(base, bg) >= min_ratio for bg in backgrounds):
        return base
    target = QColor(fallback_target)
    target.setAlpha(255)
    lo, hi = 0.0, 1.0
    best = target
    for _ in range(14):
        mid = (lo + hi) * 0.5
        cand = _blend_color(base, target, mid)
        if all(contrast_ratio(cand, bg) >= min_ratio for bg in backgrounds):
            best = cand
            hi = mid
        else:
            lo = mid
    if all(contrast_ratio(best, bg) >= min_ratio for bg in backgrounds):
        return best
    # Fallback to whichever theme extreme (dark/light) maximizes minimum contrast
    dark_ext = QColor(Qt.GlobalColor.black)
    light_ext = QColor(Qt.GlobalColor.white)
    dark_min = min(contrast_ratio(dark_ext, bg) for bg in backgrounds)
    light_min = min(contrast_ratio(light_ext, bg) for bg in backgrounds)
    return dark_ext if dark_min >= light_min else light_ext


def _pick_contrast_fg(bg: QColor, candidates: tuple[QColor, ...], *, min_ratio: float = 4.5) -> QColor:
    best = max(candidates, key=lambda c: contrast_ratio(c, bg))
    if contrast_ratio(best, bg) >= min_ratio:
        out = QColor(best)
        out.setAlpha(255)
        return out
    dark_ext = QColor(Qt.GlobalColor.black)
    light_ext = QColor(Qt.GlobalColor.white)
    target = dark_ext if contrast_ratio(dark_ext, bg) >= contrast_ratio(light_ext, bg) else light_ext
    return _ensure_contrast(best, (bg,), fallback_target=target, min_ratio=min_ratio)


def _fmt_duration_badge(row: dict) -> str:
    raw = row.get("duration")
    if raw is None:
        raw = row.get("duration_sec")
    if raw is None and row.get("duration_ms"):
        try:
            raw = float(row.get("duration_ms") or 0) / 1000.0
        except (TypeError, ValueError):
            raw = None
    if raw is None:
        return ""
    try:
        total_sec = int(round(float(raw)))
    except (TypeError, ValueError):
        return ""
    if total_sec <= 0:
        return ""
    m, s = divmod(total_sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _format_media_badge(row: dict) -> str:
    kind_badge = type_badge(row)
    dur_badge = _fmt_duration_badge(row)
    fmt_badge = str(row.get("format") or "").strip().upper()[:6]
    parts = [p for p in (kind_badge, fmt_badge if fmt_badge and fmt_badge != kind_badge.upper() else "", dur_badge) if p]
    return " · ".join(parts)


@dataclass(frozen=True)
class _LibraryThemePalette:
    """Theme-keyed cached colors, brushes, and pens derived exclusively from ``studio_theme.token(...)``."""

    theme_name: str
    accent_key: str
    is_dark: bool
    card_bg: QColor
    card_hover_bg: QColor
    card_sel_bg: QColor
    border: QColor
    border_hover: QColor
    border_sel: QColor
    top_hairline: QColor
    top_hairline_hover: QColor
    stage_bg: QColor
    list_thumb_bg: QColor
    skeleton_bg: QColor
    text: QColor
    muted: QColor
    tag_fg: QColor
    placeholder_fg: QColor
    badge_bg: QColor
    badge_border: QColor
    badge_fg: QColor
    star_fav_grid: QColor
    star_unfav_grid: QColor
    star_fav_list: QColor
    star_unfav_list: QColor
    new_bg: QColor
    new_fg: QColor
    vignette_top: QColor
    vignette_bot: QColor
    folder_icon_hex: str
    card_brush: QBrush
    card_hover_brush: QBrush
    card_sel_brush: QBrush
    stage_brush: QBrush
    list_thumb_brush: QBrush
    skeleton_brush: QBrush
    badge_brush: QBrush
    new_brush: QBrush
    border_pen: QPen
    border_hover_pen: QPen
    border_sel_pen: QPen
    badge_border_pen: QPen
    top_hairline_pen: QPen
    top_hairline_hover_pen: QPen


def _build_library_palette(theme_name: str, accent_key: str) -> _LibraryThemePalette:
    is_dark = studio_theme.is_dark
    bg_tok = QColor(studio_theme.token("bg"))
    surface_tok = QColor(studio_theme.token("surface"))
    surface0_tok = QColor(studio_theme.token("surface0"))
    card_bg = QColor(studio_theme.token("card"))
    card_hover_bg = QColor(studio_theme.token("hover"))
    card_sel_bg = QColor(studio_theme.token("sel"))
    card2_tok = QColor(studio_theme.token("card2"))
    pressed_tok = QColor(studio_theme.token("pressed"))
    menu_tok = QColor(studio_theme.token("menu"))
    border = QColor(studio_theme.token("border"))
    border_strong = QColor(studio_theme.token("border_strong"))
    accent_tok = QColor(studio_theme.token("accent"))
    accent_fg_tok = QColor(studio_theme.token("accent_fg"))
    text_tok = QColor(studio_theme.token("text"))
    muted_tok = QColor(studio_theme.token("muted"))
    warn_tok = QColor(studio_theme.token("warn"))
    err_tok = QColor(studio_theme.token("err"))

    card_bgs = (card_bg, card_hover_bg, card_sel_bg)
    text = _ensure_contrast(text_tok, card_bgs, fallback_target=text_tok)
    muted = _ensure_contrast(muted_tok, card_bgs, fallback_target=text)
    tag_fg = _ensure_contrast(accent_tok, card_bgs, fallback_target=text)

    stage_bg = QColor(surface0_tok if is_dark else card2_tok)
    list_thumb_bg = QColor(card2_tok)
    skeleton_bg = QColor(card2_tok if is_dark else pressed_tok)
    placeholder_fg = _ensure_contrast(muted_tok, (stage_bg, skeleton_bg, list_thumb_bg), fallback_target=text)

    badge_bg = _with_alpha(menu_tok, 232 if is_dark else 238)
    badge_border = _with_alpha(border_strong, 210)
    worst_badge_bgs = (
        _composite_over(badge_bg, QColor(Qt.GlobalColor.black)),
        _composite_over(badge_bg, QColor(Qt.GlobalColor.white)),
        _composite_over(badge_bg, stage_bg),
    )
    badge_fg = _ensure_contrast(text_tok, worst_badge_bgs, fallback_target=text_tok)
    star_fav_grid = _ensure_contrast(warn_tok, worst_badge_bgs, fallback_target=badge_fg)
    star_unfav_grid = _ensure_contrast(muted_tok, worst_badge_bgs, fallback_target=badge_fg)
    star_fav_list = _ensure_contrast(warn_tok, card_bgs, fallback_target=text)
    star_unfav_list = _ensure_contrast(muted_tok, card_bgs, fallback_target=text)

    new_bg = QColor(err_tok)
    new_fg = _pick_contrast_fg(new_bg, (bg_tok, surface_tok, text_tok, accent_fg_tok))

    border_hover = _with_alpha(accent_tok, 175)
    border_sel = QColor(accent_tok)
    top_hairline = _with_alpha(text_tok, 14)
    top_hairline_hover = _with_alpha(text_tok, 32)
    vignette_top = _with_alpha(bg_tok, 80 if is_dark else 42)
    vignette_bot = _with_alpha(bg_tok, 0)

    return _LibraryThemePalette(
        theme_name=theme_name,
        accent_key=accent_key,
        is_dark=is_dark,
        card_bg=card_bg,
        card_hover_bg=card_hover_bg,
        card_sel_bg=card_sel_bg,
        border=border,
        border_hover=border_hover,
        border_sel=border_sel,
        top_hairline=top_hairline,
        top_hairline_hover=top_hairline_hover,
        stage_bg=stage_bg,
        list_thumb_bg=list_thumb_bg,
        skeleton_bg=skeleton_bg,
        text=text,
        muted=muted,
        tag_fg=tag_fg,
        placeholder_fg=placeholder_fg,
        badge_bg=badge_bg,
        badge_border=badge_border,
        badge_fg=badge_fg,
        star_fav_grid=star_fav_grid,
        star_unfav_grid=star_unfav_grid,
        star_fav_list=star_fav_list,
        star_unfav_list=star_unfav_list,
        new_bg=new_bg,
        new_fg=new_fg,
        vignette_top=vignette_top,
        vignette_bot=vignette_bot,
        folder_icon_hex=badge_fg.name(),
        card_brush=QBrush(card_bg),
        card_hover_brush=QBrush(card_hover_bg),
        card_sel_brush=QBrush(card_sel_bg),
        stage_brush=QBrush(stage_bg),
        list_thumb_brush=QBrush(list_thumb_bg),
        skeleton_brush=QBrush(skeleton_bg),
        badge_brush=QBrush(badge_bg),
        new_brush=QBrush(new_bg),
        border_pen=QPen(border, 1.0),
        border_hover_pen=QPen(border_hover, 1.2),
        border_sel_pen=QPen(border_sel, 1.5),
        badge_border_pen=QPen(badge_border, 1.0),
        top_hairline_pen=QPen(top_hairline, 1.0),
        top_hairline_hover_pen=QPen(top_hairline_hover, 1.0),
    )


def _paint_vector_star(painter: QPainter, rect: QRectF, *, filled: bool, color: QColor) -> None:
    """Draw a sharp dpi-independent 5-point vector star without ASCII fallback glyphs."""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    cx, cy = rect.center().x(), rect.center().y() + 0.5
    outer_r = min(rect.width(), rect.height()) * 0.36
    inner_r = outer_r * 0.44
    path = QPainterPath()
    for i in range(10):
        ang = -math.pi / 2.0 + i * (math.pi / 5.0)
        rad = outer_r if (i % 2 == 0) else inner_r
        pt = QPointF(cx + math.cos(ang) * rad, cy + math.sin(ang) * rad)
        if i == 0:
            path.moveTo(pt)
        else:
            path.lineTo(pt)
    path.closeSubpath()
    painter.setPen(QPen(color, 1.35, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(color if filled else Qt.NoBrush)
    painter.drawPath(path)
    painter.restore()


class StudioLibraryDelegate(QStyledItemDelegate):
    """Paints scalable Studio thumbnail cards or compact list rows with checkbox, skeleton loading, star toggle & badges."""

    star_clicked = Signal(int)
    folder_clicked = Signal(int)
    toggle_select_triggered = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tile_w: int = _TILE_W
        self._view_mode: str = "grid"  # "grid" | "list"
        self._multi_select: bool = False
        self._scaled_cache: OrderedDict[tuple[int, int, int, int], QPixmap] = OrderedDict()
        self._scaled_cache_max: int = 256
        self._theme_cache_key: tuple[str, str] | None = None
        self._theme_palette: _LibraryThemePalette | None = None
        self._platform_brush_cache: dict[tuple[str, str, str], QBrush] = {}
        _bind_theme_changed(self, "apply_theme")

    def invalidate_theme_cache(self) -> None:
        """Clear cached theme palette and platform accent brushes."""
        self._theme_cache_key = None
        self._theme_palette = None
        self._platform_brush_cache.clear()

    def apply_theme(self) -> None:
        """Invalidate theme cache on theme/accent switch and schedule a clean repaint."""
        self.invalidate_theme_cache()
        parent = self.parent()
        if isinstance(parent, QAbstractItemView) and _is_qt_valid(parent):
            vp = parent.viewport()
            if vp is not None and _is_qt_valid(vp):
                vp.update()

    def theme_palette(self) -> _LibraryThemePalette:
        """Return the cached palette for the active ``(studio_theme.name, studio_theme.accent_key)``."""
        key = (studio_theme.name, studio_theme.accent_key)
        if self._theme_palette is None or self._theme_cache_key != key:
            self._platform_brush_cache.clear()
            self._theme_palette = _build_library_palette(key[0], key[1])
            self._theme_cache_key = key
        return self._theme_palette

    def _platform_brush(self, plat: str, pal: _LibraryThemePalette) -> QBrush:
        pkey = (pal.theme_name, pal.accent_key, plat)
        brush = self._platform_brush_cache.get(pkey)
        if brush is None:
            brush = QBrush(QColor(platform_accent(plat, pal.theme_name)))
            if len(self._platform_brush_cache) > 64:
                self._platform_brush_cache.clear()
            self._platform_brush_cache[pkey] = brush
        return brush

    def clear_scaled_cache(self) -> None:
        self._scaled_cache.clear()

    def _get_scaled_pixmap(
        self,
        pix: QPixmap,
        target_w: int,
        target_h: int,
        dpr: float = 1.0,
    ) -> QPixmap:
        w = max(1, int(target_w))
        h = max(1, int(target_h))
        hi_dpr = max(1.0, float(dpr or 1.0))
        key = (int(pix.cacheKey()), w, h, int(round(hi_dpr * 100)))
        cached = self._scaled_cache.get(key)
        if cached is not None and not cached.isNull():
            self._scaled_cache.move_to_end(key)
            return cached
        pw = max(1, int(round(w * hi_dpr)))
        ph = max(1, int(round(h * hi_dpr)))
        scaled = pix.scaled(pw, ph, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        sx = max(0, (scaled.width() - pw) // 2)
        sy = max(0, (scaled.height() - ph) // 2)
        cropped = scaled.copy(sx, sy, min(pw, scaled.width()), min(ph, scaled.height()))
        if hi_dpr > 1.0:
            cropped.setDevicePixelRatio(hi_dpr)
        self._scaled_cache[key] = cropped
        self._scaled_cache.move_to_end(key)
        while len(self._scaled_cache) > self._scaled_cache_max:
            self._scaled_cache.popitem(last=False)
        return cropped

    def set_multi_select(self, on: bool) -> None:
        self._multi_select = bool(on)

    def set_tile_width(self, width: int) -> None:
        self._tile_w = max(140, min(280, int(width)))

    def set_view_mode(self, mode: str) -> None:
        self._view_mode = "list" if mode == "list" else "grid"

    def _tile_img_h(self) -> int:
        return max(106, int(self._tile_w * 0.75))

    def _tile_h(self) -> int:
        return self._tile_img_h() + 66

    def _star_rect(self, card_rect: QRect) -> QRect:
        if self._view_mode == "list":
            return QRect(card_rect.right() - 36, card_rect.center().y() - 12, 28, 24)
        return QRect(card_rect.left() + 8, card_rect.top() + 8, 28, 24)

    def _folder_rect(self, card_rect: QRect) -> QRect:
        img_h = self._tile_img_h()
        return QRect(card_rect.left() + 8, card_rect.top() + img_h - 28, 28, 22)

    def _check_rect(self, card_rect: QRect) -> QRect:
        if self._view_mode == "list":
            return QRect(card_rect.left() + 10, card_rect.center().y() - 9, 18, 18)
        return QRect(card_rect.right() - 26, card_rect.top() + 8, 18, 18)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        if self._view_mode == "list":
            return QSize(max(420, option.rect.width()), 66)
        return QSize(self._tile_w + 10, self._tile_h() + 10)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        r = index.data(_ROLE_ROW)
        if not isinstance(r, dict):
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        pal = self.theme_palette()
        dark = pal.is_dark
        card = option.rect.adjusted(5, 4, -5, -4)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        painter.setBrush(pal.card_sel_brush if selected else (pal.card_hover_brush if hovered else pal.card_brush))
        painter.setPen(pal.border_sel_pen if selected else (pal.border_hover_pen if hovered else pal.border_pen))
        painter.drawRoundedRect(QRectF(card), 12, 12)
        if dark:
            painter.setPen(pal.top_hairline_hover_pen if hovered else pal.top_hairline_pen)
            painter.drawLine(card.left() + 12, card.top() + 1, card.right() - 12, card.top() + 1)

        pix = index.data(Qt.DecorationRole)
        thumb_state = index.data(_ROLE_THUMB_STATE)
        plat = str(r.get("platform") or "")
        accent_brush = self._platform_brush(plat, pal)
        fm = QFontMetrics(option.font)
        dpr = float(option.widget.devicePixelRatioF()) if option.widget is not None else 1.0

        if self._view_mode == "list":
            chk_r = self._check_rect(card)
            paint_checkbox_indicator(painter, QRectF(chk_r), checked=selected, hovered=hovered)
            thumb_r = QRect(chk_r.right() + 10, card.top() + 5, 48, 48)
            painter.save()
            painter.setBrush(pal.list_thumb_brush)
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(QRectF(thumb_r), 8, 8)
            if isinstance(pix, QPixmap) and not pix.isNull():
                scaled = self._get_scaled_pixmap(pix, thumb_r.width(), thumb_r.height(), dpr)
                painter.setClipRect(thumb_r)
                painter.drawPixmap(thumb_r, scaled)
            else:
                painter.setPen(pal.placeholder_fg)
                painter.drawText(thumb_r, Qt.AlignCenter, (type_badge(r) or "MEDIA")[:4])
            painter.restore()

            tx = thumb_r.right() + 12
            tw = max(80, card.right() - tx - 46)
            painter.setBrush(accent_brush)
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(tx, card.top() + 13, 8, 8)

            tf = QFont(option.font)
            tf.setWeight(QFont.DemiBold)
            painter.setFont(tf)
            painter.setPen(pal.text)
            author = author_label(r) or r.get("work_id") or "未命名"
            cap = (r.get("caption") or "").replace("\n", " ").strip()
            headline = f"{author} — {cap}" if cap else author
            painter.drawText(
                QRect(tx + 14, card.top() + 7, tw - 14, 20),
                Qt.AlignVCenter | Qt.AlignLeft,
                QFontMetrics(tf).elidedText(headline, Qt.ElideRight, tw - 14),
            )

            painter.setFont(mono_font(8.3))
            painter.setPen(pal.muted)
            sub_txt = f"{_label_platform(plat)} · {r.get('n_files', 0)} 文件 · {fmt_bytes(int(r.get('size') or 0))}"
            tags = tag_list(r)
            if tags:
                sub_txt += "  " + " ".join(f"#{t}" for t in tags[:3])
            painter.drawText(
                QRect(tx, card.top() + 30, tw, 18),
                Qt.AlignVCenter | Qt.AlignLeft,
                fm.elidedText(sub_txt, Qt.ElideRight, tw),
            )

            srect = self._star_rect(card)
            fav = bool(r.get("favorite"))
            _paint_vector_star(
                painter,
                QRectF(srect),
                filled=fav,
                color=pal.star_fav_list if fav else pal.star_unfav_list,
            )
            painter.restore()
            return

        # Thumbnail stage (Grid mode with crisp rounded clip path corners & async alpha fade-in)
        img_h = self._tile_img_h()
        img_rect = QRect(card.left() + 1, card.top() + 1, card.width() - 2, img_h)
        painter.save()
        clip_path = QPainterPath()
        clip_path.addRoundedRect(QRectF(img_rect), 11.0, 11.0)
        painter.setClipPath(clip_path)
        painter.setBrush(pal.stage_brush)
        painter.setPen(Qt.NoPen)
        painter.drawRect(img_rect)
        if isinstance(pix, QPixmap) and not pix.isNull():
            mdl = index.model()
            loaded_map = getattr(mdl, "_pix_loaded_at", None)
            alpha = 1.0
            if isinstance(loaded_map, dict) and motion_enabled(option.widget):
                loaded_at = loaded_map.get(str(r.get("id") or ""))
                if loaded_at is not None:
                    age = time.perf_counter() - float(loaded_at)
                    if 0.0 <= age < 0.22:
                        u = max(0.0, min(1.0, age / 0.22))
                        alpha = 1.0 - (1.0 - u) ** 3
            if alpha < 0.99:
                painter.setOpacity(alpha)
            scaled = self._get_scaled_pixmap(pix, img_rect.width(), img_rect.height(), dpr)
            painter.drawPixmap(img_rect, scaled)
            painter.setOpacity(1.0)
            if hovered:
                vig = QLinearGradient(0.0, float(img_rect.top()), 0.0, float(img_rect.top() + 44))
                vig.setColorAt(0.0, pal.vignette_top)
                vig.setColorAt(1.0, pal.vignette_bot)
                painter.setBrush(vig)
                painter.drawRect(QRectF(img_rect.left(), img_rect.top(), img_rect.width(), 44.0))
        else:
            if thumb_state == "pending":
                painter.setBrush(pal.skeleton_brush)
                painter.drawRoundedRect(QRectF(img_rect.adjusted(18, 28, -18, -36)), 8, 8)
            badge_txt = type_badge(r) or (_label_platform(plat)[:4] or "MEDIA")
            painter.setPen(pal.placeholder_fg)
            f = QFont(option.font)
            f.setBold(True)
            painter.setFont(f)
            painter.drawText(img_rect, Qt.AlignCenter, badge_txt)
        painter.restore()

        # Bottom-right media duration/format pill on thumbnail
        m_badge = _format_media_badge(r)
        if m_badge:
            mb_f = mono_font(7.6, bold=True)
            mb_fm = QFontMetrics(mb_f)
            max_mb_w = max(36, img_rect.width() - 16)
            mb_w = min(max_mb_w, max(32, mb_fm.horizontalAdvance(m_badge) + 12))
            mb_r = QRect(img_rect.right() - mb_w - 6, img_rect.bottom() - 24, mb_w, 18)
            painter.setPen(pal.badge_border_pen)
            painter.setBrush(pal.badge_brush)
            painter.drawRoundedRect(QRectF(mb_r), 6, 6)
            painter.setPen(pal.badge_fg)
            painter.setFont(mb_f)
            painter.drawText(mb_r, Qt.AlignCenter, mb_fm.elidedText(m_badge, Qt.ElideRight, max(20, mb_w - 8)))

        # Top-left vector star pill
        srect = self._star_rect(card)
        fav = bool(r.get("favorite"))
        painter.setPen(pal.badge_border_pen)
        painter.setBrush(pal.badge_brush)
        painter.drawRoundedRect(QRectF(srect), 8, 8)
        _paint_vector_star(
            painter,
            QRectF(srect),
            filled=fav,
            color=pal.star_fav_grid if fav else pal.star_unfav_grid,
        )

        # Bottom-left quick folder action pill revealed on card hover (never collides with m_badge bottom-right)
        if hovered:
            frect = self._folder_rect(card)
            painter.setPen(pal.badge_border_pen)
            painter.setBrush(pal.badge_brush)
            painter.drawRoundedRect(QRectF(frect), 7, 7)
            fpix = studio_theme.pixmap("folder", color_override=pal.folder_icon_hex, size=13)
            if not fpix.isNull():
                painter.drawPixmap(frect.center().x() - 6, frect.center().y() - 6, 13, 13, fpix)

        # Top-right Checkbox + shifted 新 pill
        show_chk = bool(selected or hovered or self._multi_select)
        if r.get("is_new"):
            nrect = QRect(card.right() - (56 if show_chk else 34), card.top() + 8, 26, 20)
            painter.setBrush(pal.new_brush)
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(QRectF(nrect), 8, 8)
            painter.setPen(pal.new_fg)
            nf = QFont(option.font)
            nf.setBold(True)
            nf.setPointSizeF(8.0)
            painter.setFont(nf)
            painter.drawText(nrect, Qt.AlignCenter, "新")
        if show_chk:
            paint_checkbox_indicator(
                painter,
                QRectF(self._check_rect(card)),
                checked=selected,
                hovered=hovered,
                dark_backdrop=dark,
            )

        # Bottom metadata
        meta = QRect(card.left() + 10, card.top() + img_h + 8, card.width() - 20, card.height() - img_h - 14)
        painter.setBrush(accent_brush)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(meta.left(), meta.top() + 4, 8, 8)

        painter.setPen(pal.text)
        tf = QFont(option.font)
        tf.setWeight(QFont.DemiBold)
        painter.setFont(tf)
        author = author_label(r) or r.get("work_id") or "未命名"
        title_r = QRect(meta.left() + 14, meta.top(), meta.width() - 14, 20)
        painter.drawText(title_r, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(author, Qt.ElideRight, title_r.width()))

        painter.setFont(mono_font(8.2))
        painter.setPen(pal.muted)
        sub_txt = f"{_label_platform(plat)} · {r.get('n_files', 0)} 文件 · {fmt_bytes(int(r.get('size') or 0))}"
        sub_r = QRect(meta.left(), meta.top() + 23, meta.width(), 18)
        painter.drawText(sub_r, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(sub_txt, Qt.ElideRight, sub_r.width()))

        tags = tag_list(r)
        if tags:
            painter.setFont(option.font)
            painter.setPen(pal.tag_fg)
            tag_line = " ".join(f"#{t}" for t in tags[:3])
            tr = QRect(meta.left(), meta.top() + 42, meta.width(), 16)
            painter.drawText(tr, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(tag_line, Qt.ElideRight, tr.width()))
        painter.restore()

    def editorEvent(self, event, model, option, index):
        ev_type = event.type()
        if ev_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease) and event.button() == Qt.LeftButton:
            card = option.rect.adjusted(5, 4, -5, -4)
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            in_star = self._star_rect(card).contains(pos)
            in_folder = self._view_mode == "grid" and self._folder_rect(card).contains(pos)
            chk_hit = self._check_rect(card).adjusted(-4, -4, 4, 4)
            if (chk_hit.contains(pos) or (self._multi_select and not in_star and not in_folder)):
                if ev_type == QEvent.Type.MouseButtonPress:
                    self.toggle_select_triggered.emit(index)
                return True
            if ev_type == QEvent.Type.MouseButtonRelease and in_star:
                self.star_clicked.emit(index.row())
                return True
            if ev_type == QEvent.Type.MouseButtonRelease and in_folder:
                self.folder_clicked.emit(index.row())
                return True
        return super().editorEvent(event, model, option, index)

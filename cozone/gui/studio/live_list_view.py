"""Virtualized live channel list."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import re
import time

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QListView, QStyle, QStyledItemDelegate, QWidget

from ...core.live_health import LOCAL_MEASURED_LABEL, UNPROBED_LABEL, format_latency_badge
from .theme import mono_font, relative_luminance, studio_theme, wcag_contrast_ratio
from .widgets import _bind_theme_changed

try:
    from .motion import paint_console_hover as _paint_console_hover
except Exception:  # pragma: no cover - optional when motion.py lacks console hover
    _paint_console_hover = None

ROLE_CHANNEL = Qt.UserRole + 1
ROLE_STATUS_TEXT = Qt.UserRole + 2
ROLE_STATUS_KEY = Qt.UserRole + 3
ROLE_FAVORITE = Qt.UserRole + 4
ROLE_RESOLUTION = Qt.UserRole + 5
ROLE_TOOLTIP = Qt.UserRole + 6
ROLE_ACTIVE = Qt.UserRole + 7


@dataclass(frozen=True)
class VirtualChannelRow:
    channel: object
    status_key: str
    status_label: str
    resolution: str
    is_favorite: bool
    is_active: bool
    tooltip: str
    epg_now: str = ""
    epg_progress: float = -1.0
    epg_start_ts: float = 0.0
    epg_stop_ts: float = 0.0
    logo_bytes: bytes | None = None
    requires_proxy: bool = False
    line_count: int = 1
    category_label: str = ""
    latency_ms: int = 0
    tested_at: float = 0.0

    @property
    def display_text(self) -> str:
        base = f"[{self.status_label}] {self.channel.name} · {self.channel.country}"
        extras: list[str] = []
        line_cnt = int(getattr(self, "line_count", 1) or 1)
        if line_cnt > 1:
            extras.append(f"{line_cnt}源")
        lat = int(getattr(self, "latency_ms", 0) or 0)
        tested = float(getattr(self, "tested_at", 0.0) or 0.0)
        if tested > 0.0 and lat > 0:
            extras.append(f"{lat}ms")
        if extras:
            return f"{base} ({' · '.join(extras)})"
        return base


def contrast_ratio(fg: QColor, bg: QColor) -> float:
    """Compute WCAG 2.1 contrast ratio between ``fg`` and ``bg`` using shared theme math."""
    return wcag_contrast_ratio(fg, bg)


def _ensure_min_contrast(fg: QColor, bg: QColor, min_ratio: float = 4.6) -> QColor:
    """Adjust ``fg`` lightness along its hue until WCAG contrast against ``bg`` >= ``min_ratio``."""
    if contrast_ratio(fg, bg) >= min_ratio:
        return QColor(fg)
    bg_lum = relative_luminance(bg)
    go_lighter = bg_lum < 0.5
    h = fg.hslHueF()
    s = max(0.0, fg.hslSaturationF())
    cur_l = max(0.0, min(1.0, fg.lightnessF()))
    lo, hi = (cur_l, 1.0) if go_lighter else (0.0, cur_l)
    best: QColor | None = None
    for _ in range(18):
        mid = (lo + hi) * 0.5
        cand = QColor.fromHslF(h if h >= 0.0 else 0.0, s if h >= 0.0 else 0.0, mid)
        if contrast_ratio(cand, bg) >= min_ratio:
            best = cand
            if go_lighter:
                hi = mid
            else:
                lo = mid
        else:
            if go_lighter:
                lo = mid
            else:
                hi = mid
    if best is not None:
        return best
    extreme = QColor(255, 255, 255) if go_lighter else QColor(0, 0, 0)
    if contrast_ratio(extreme, bg) >= min_ratio:
        return extreme
    return QColor(0, 0, 0) if go_lighter else QColor(255, 255, 255)


def _ensure_min_contrast_all(fg: QColor, backgrounds: tuple[QColor, ...], min_ratio: float = 4.6) -> QColor:
    if not backgrounds:
        return QColor(fg)
    adjusted = QColor(fg)
    for _ in range(len(backgrounds) + 1):
        worst_bg = min(backgrounds, key=lambda bg: contrast_ratio(adjusted, bg))
        if contrast_ratio(adjusted, worst_bg) >= min_ratio:
            return adjusted
        adjusted = _ensure_min_contrast(adjusted, worst_bg, min_ratio)
    return adjusted


@dataclass(frozen=True)
class RowLayoutMetrics:
    row_height: int
    min_width: int
    pad_v: int
    line_gap: int
    title_height: int
    epg_height: int
    badge_height: int
    top_slot_height: int
    badge_pad_x: int
    badge_pad_y: int
    title_top: int
    epg_top: int
    progress_top: int
    progress_height: int
    star_width: int
    num_width: int
    tile_width: int
    tile_height: int
    text_left_offset: int
    title_font: QFont
    epg_font: QFont
    badge_font: QFont
    num_font: QFont
    star_font: QFont


class _VirtualItemProxy:
    """Lightweight QListWidgetItem-compatible adapter for VirtualChannelListView."""

    def __init__(self, row_index: int, row: VirtualChannelRow) -> None:
        self._row_index = row_index
        self._row = row

    def data(self, role: int = Qt.UserRole):
        if role == Qt.UserRole:
            return self._row.channel.key
        if role == Qt.DisplayRole:
            return self._row.display_text
        if role == Qt.ToolTipRole:
            return self._row.tooltip
        return None


def _row_visual_equal(a: VirtualChannelRow, b: VirtualChannelRow) -> bool:
    """Compare painted row fields without triggering lazy tooltip evaluation."""
    return (
        getattr(a.channel, "key", None) == getattr(b.channel, "key", None)
        and a.status_key == b.status_key
        and a.status_label == b.status_label
        and a.resolution == b.resolution
        and a.is_favorite == b.is_favorite
        and a.is_active == b.is_active
        and a.epg_now == b.epg_now
        and a.epg_progress == b.epg_progress
        and getattr(a, "epg_start_ts", 0.0) == getattr(b, "epg_start_ts", 0.0)
        and getattr(a, "epg_stop_ts", 0.0) == getattr(b, "epg_stop_ts", 0.0)
        and a.logo_bytes == b.logo_bytes
        and a.requires_proxy == b.requires_proxy
        and a.line_count == b.line_count
        and a.category_label == b.category_label
        and getattr(a, "latency_ms", 0) == getattr(b, "latency_ms", 0)
        and getattr(a, "tested_at", 0.0) == getattr(b, "tested_at", 0.0)
    )


class LiveChannelListModel(QAbstractListModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._rows: list[VirtualChannelRow] = []

    def set_rows(self, rows: list[VirtualChannelRow]) -> bool:
        """Replace model rows. Returns True if a structural model reset occurred, False if updated in place."""
        new_rows = list(rows)
        old_rows = self._rows
        if len(new_rows) == len(old_rows):
            same_order = all(
                getattr(o.channel, "key", None) == getattr(n.channel, "key", None)
                for o, n in zip(old_rows, new_rows)
            )
            if same_order:
                first_changed = -1
                last_changed = -1
                for idx, (o, n) in enumerate(zip(old_rows, new_rows)):
                    if not _row_visual_equal(o, n):
                        if first_changed < 0:
                            first_changed = idx
                        last_changed = idx
                self._rows = new_rows
                if first_changed >= 0:
                    self.dataChanged.emit(self.index(first_changed, 0), self.index(last_changed, 0))
                return False
        self.beginResetModel()
        self._rows = new_rows
        self.endResetModel()
        return True

    def row_at(self, idx: int) -> VirtualChannelRow | None:
        if 0 <= idx < len(self._rows):
            return self._rows[idx]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        row = self._rows[index.row()]
        if role == Qt.DisplayRole:
            return row.display_text
        if role == Qt.UserRole:
            return row.channel.key
        if role == Qt.ToolTipRole or role == ROLE_TOOLTIP:
            return row.tooltip
        if role == ROLE_CHANNEL:
            return row.channel
        if role == ROLE_STATUS_TEXT:
            return row.status_label
        if role == ROLE_STATUS_KEY:
            return row.status_key
        if role == ROLE_FAVORITE:
            return row.is_favorite
        if role == ROLE_RESOLUTION:
            return row.resolution
        if role == ROLE_ACTIVE:
            return row.is_active
        return None


class LiveChannelDelegate(QStyledItemDelegate):
    """4-theme WCAG-safe and HiDPI-aware custom row renderer (zero QWidget allocations)."""

    ROW_HEIGHT = 48
    STAR_WIDTH = 30
    MAX_LOGO_CACHE = 128

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._logo_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._palette_sig: tuple[str, str] | None = None
        self._palette_cache: dict[str, QColor] = {}
        self._metrics_key: tuple[str, float, int] | None = None
        self._metrics_cache: RowLayoutMetrics | None = None

    def invalidate_theme_cache(self) -> None:
        self._palette_sig = None
        self._palette_cache = {}
        self._metrics_key = None
        self._metrics_cache = None

    @staticmethod
    def _semantic_badge_pair(
        fg_token: str,
        bg_token: str,
        fallback_hue_deg: float,
        is_dark: bool,
    ) -> tuple[QColor, QColor]:
        tok_fg = studio_theme.color(fg_token)
        tok_bg = studio_theme.color(bg_token)
        if tok_fg.hslSaturationF() < 0.18:
            hue = (fallback_hue_deg % 360.0) / 360.0
            if is_dark:
                fg = QColor.fromHslF(hue, 0.72, 0.68)
                bg = QColor.fromHslF(hue, 0.48, 0.14)
            else:
                fg = QColor.fromHslF(hue, 0.78, 0.27)
                bg = QColor.fromHslF(hue, 0.58, 0.93)
        else:
            fg = QColor(tok_fg)
            bg = QColor(tok_bg)
        fg = _ensure_min_contrast(fg, bg, 4.7)
        return fg, bg

    def resolved_palette(self) -> dict[str, QColor]:
        """Resolve all painted row/badge colors dynamically from ``studio_theme`` with WCAG >= 4.5:1."""
        sig = (studio_theme.name, studio_theme.accent_key)
        if self._palette_sig == sig and self._palette_cache:
            return self._palette_cache

        is_dark = bool(studio_theme.is_dark)
        row_bg = studio_theme.color("card")
        hover_bg = studio_theme.color("hover")
        selected_bg = studio_theme.color("sel")
        active_bg = studio_theme.color("accent_bg")
        card2_bg = studio_theme.color("card2")
        all_row_bgs = (row_bg, hover_bg, selected_bg, active_bg)

        title_fg = _ensure_min_contrast_all(studio_theme.color("text"), all_row_bgs, 4.6)
        dead_title_fg = _ensure_min_contrast_all(studio_theme.color("muted"), all_row_bgs, 4.6)
        epg_fg = _ensure_min_contrast_all(studio_theme.color("muted"), all_row_bgs, 4.6)
        epg_empty_fg = _ensure_min_contrast_all(studio_theme.color("subtle"), all_row_bgs, 4.6)
        accent_fg = _ensure_min_contrast_all(studio_theme.color("accent"), all_row_bgs, 4.6)
        num_fg = _ensure_min_contrast_all(studio_theme.color("subtle"), all_row_bgs, 4.6)
        monogram_fg = _ensure_min_contrast(studio_theme.color("muted"), card2_bg, 4.6)

        fast_fg, fast_bg = self._semantic_badge_pair("ok", "ok_bg", 148.0, is_dark)
        medium_fg, medium_bg = self._semantic_badge_pair("warn", "warn_bg", 36.0, is_dark)
        slow_fg, slow_bg = self._semantic_badge_pair("err", "err_bg", 354.0, is_dark)
        unprobed_bg = QColor(card2_bg)
        unprobed_fg = _ensure_min_contrast(studio_theme.color("muted"), unprobed_bg, 4.6)
        badge_4k_bg = QColor(active_bg)
        badge_4k_fg = _ensure_min_contrast(studio_theme.color("accent"), badge_4k_bg, 4.6)
        sources_bg = QColor(active_bg if not is_dark else card2_bg)
        sources_fg = _ensure_min_contrast(studio_theme.color("accent"), sources_bg, 4.7)
        track_col = studio_theme.color("track")
        epg_progress_fill = _ensure_min_contrast_all(
            studio_theme.color("accent"),
            (*all_row_bgs, track_col),
            4.6,
        )

        pal = {
            "row_bg": row_bg,
            "hover_bg": hover_bg,
            "selected_bg": selected_bg,
            "active_bg": active_bg,
            "card2_bg": card2_bg,
            "border_strong": studio_theme.color("border_strong"),
            "accent": studio_theme.color("accent"),
            "accent_fg": accent_fg,
            "title_fg": title_fg,
            "dead_title_fg": dead_title_fg,
            "epg_fg": epg_fg,
            "epg_empty_fg": epg_empty_fg,
            "num_fg": num_fg,
            "monogram_fg": monogram_fg,
            "star_inactive_fg": epg_empty_fg,
            "track": track_col,
            "epg_progress_track": track_col,
            "epg_progress_fill": epg_progress_fill,
            "dot_ok": fast_fg,
            "dot_reachable": epg_fg,
            "dot_dead": slow_fg,
            "dot_unknown": epg_empty_fg,
            "latency_fast_fg": fast_fg,
            "latency_fast_bg": fast_bg,
            "latency_medium_fg": medium_fg,
            "latency_medium_bg": medium_bg,
            "latency_slow_fg": slow_fg,
            "latency_slow_bg": slow_bg,
            "latency_unprobed_fg": unprobed_fg,
            "latency_unprobed_bg": unprobed_bg,
            "badge_4k_fg": badge_4k_fg,
            "badge_4k_bg": badge_4k_bg,
            "badge_sources_fg": sources_fg,
            "badge_sources_bg": sources_bg,
        }
        self._palette_sig = sig
        self._palette_cache = pal
        return pal

    def source_badge_spec(
        self,
        row: VirtualChannelRow,
        palette: dict[str, QColor] | None = None,
    ) -> tuple[str, QColor, QColor] | None:
        """Return ``(label, fg_color, bg_color)`` for multi-source channels (e.g. ``'3源'``), or None."""
        line_cnt = int(getattr(row, "line_count", 1) or 1)
        if line_cnt <= 1:
            return None
        pal = palette if palette is not None else self.resolved_palette()
        return f"{line_cnt}源", pal["badge_sources_fg"], pal["badge_sources_bg"]

    def latency_badge_spec(
        self,
        row: VirtualChannelRow,
        palette: dict[str, QColor] | None = None,
    ) -> tuple[str, str, QColor, QColor] | None:
        """Return ``(label, tier, fg_color, bg_color)`` for a row's latency badge, or None if not shown."""
        pal = palette if palette is not None else self.resolved_palette()
        lat = int(getattr(row, "latency_ms", 0) or 0)
        tested = float(getattr(row, "tested_at", 0.0) or 0.0)
        if tested > 0.0 and lat > 0:
            text, tier = format_latency_badge(lat, tested)
            if tier == "fast":
                return text, tier, pal["latency_fast_fg"], pal["latency_fast_bg"]
            if tier == "medium":
                return text, tier, pal["latency_medium_fg"], pal["latency_medium_bg"]
            return text, tier, pal["latency_slow_fg"], pal["latency_slow_bg"]
        if row.status_key in {"unknown", "checking"}:
            return UNPROBED_LABEL, "unprobed", pal["latency_unprobed_fg"], pal["latency_unprobed_bg"]
        return None

    def compute_metrics(self, base_font: QFont | None = None) -> RowLayoutMetrics:
        """Compute HiDPI-safe vertical & horizontal layout metrics directly from ``QFontMetrics``."""
        src_font = QFont(base_font) if isinstance(base_font, QFont) else QFont(QApplication.font())
        base_pt = src_font.pointSizeF()
        if base_pt <= 0:
            px_sz = src_font.pixelSize()
            base_pt = (px_sz * 72.0 / 96.0) if px_sz > 0 else 9.5
            src_font.setPointSizeF(base_pt)
        key = (src_font.family(), round(base_pt, 2), src_font.pixelSize())
        if self._metrics_key == key and self._metrics_cache is not None:
            return self._metrics_cache

        title_font = QFont(src_font)
        title_font.setPointSizeF(base_pt)
        title_fm = QFontMetrics(title_font)

        epg_font = QFont(src_font)
        epg_font.setPointSizeF(max(7.8, round(base_pt * 0.88, 2)))
        epg_fm = QFontMetrics(epg_font)

        badge_font = QFont(src_font)
        badge_font.setPointSizeF(max(7.5, round(base_pt * 0.82, 2)))
        badge_font.setWeight(QFont.DemiBold)
        badge_fm = QFontMetrics(badge_font)

        num_font = mono_font(max(7.8, round(base_pt * 0.82, 2)))
        num_fm = QFontMetrics(num_font)

        star_font = QFont(src_font)
        star_font.setPointSizeF(max(10.0, round(base_pt + 1.0, 2)))
        star_fm = QFontMetrics(star_font)

        title_h = max(title_fm.height(), title_fm.boundingRect("中央电视台综合频道·中国Ag").height()) + 2
        epg_h = max(epg_fm.height(), epg_fm.boundingRect("新闻资讯 · 3源 · 本机实测 · 跨夜报道Ag").height()) + 2
        badge_pad_y = max(2, round(badge_fm.height() * 0.16))
        badge_pad_x = max(6, round(badge_fm.height() * 0.42))
        badge_glyph_h = max(badge_fm.height(), badge_fm.boundingRect("未测速1450ms3源4K").height())
        badge_h = badge_glyph_h + 2 * badge_pad_y
        top_slot_h = max(title_h, badge_h)

        pad_v = max(4, round(title_fm.height() * 0.20))
        line_gap = max(2, round(epg_fm.height() * 0.14))
        progress_gap = max(3, round(epg_fm.height() * 0.18))
        progress_h = 2
        bottom_pad = max(3, pad_v - 1)

        # Coordinates relative to inner rect (option.rect.adjusted(2, 1, -2, -1))
        title_top = 1 + pad_v
        epg_top = title_top + top_slot_h + line_gap
        progress_top = epg_top + epg_h + progress_gap
        row_height = max(self.ROW_HEIGHT, progress_top + progress_h + bottom_pad + 1)

        num_width = max(26, num_fm.horizontalAdvance("000") + 6)
        tile_width = max(26, round(title_fm.height() * 1.45))
        tile_height = max(18, min(top_slot_h + epg_h - 4, round(title_fm.height() * 1.05)))
        star_width = max(self.STAR_WIDTH, star_fm.horizontalAdvance("★") + 14)
        text_left_offset = 14 + num_width + 4 + tile_width + 6

        metrics = RowLayoutMetrics(
            row_height=row_height,
            min_width=max(260, text_left_offset + star_width + 120),
            pad_v=pad_v,
            line_gap=line_gap,
            title_height=title_h,
            epg_height=epg_h,
            badge_height=badge_h,
            top_slot_height=top_slot_h,
            badge_pad_x=badge_pad_x,
            badge_pad_y=badge_pad_y,
            title_top=title_top,
            epg_top=epg_top,
            progress_top=progress_top,
            progress_height=progress_h,
            star_width=star_width,
            num_width=num_width,
            tile_width=tile_width,
            tile_height=tile_height,
            text_left_offset=text_left_offset,
            title_font=title_font,
            epg_font=epg_font,
            badge_font=badge_font,
            num_font=num_font,
            star_font=star_font,
        )
        self._metrics_key = key
        self._metrics_cache = metrics
        return metrics

    def _resolve_logo_pixmap(self, key: str, raw: bytes | None) -> QPixmap | None:
        if not key:
            return None
        cached = self._logo_cache.get(key)
        if cached is not None:
            self._logo_cache.move_to_end(key)
            return None if cached.isNull() else cached
        if not raw:
            return None
        pm = QPixmap()
        ok = pm.loadFromData(raw)
        stored = pm if (ok and not pm.isNull()) else QPixmap()
        self._logo_cache[key] = stored
        self._logo_cache.move_to_end(key)
        while len(self._logo_cache) > self.MAX_LOGO_CACHE:
            self._logo_cache.popitem(last=False)
        return None if stored.isNull() else stored

    @staticmethod
    def resolve_epg_progress(row: VirtualChannelRow, *, now_ts: float | None = None) -> float:
        """Compute elapsed EPG progress in [0.0, 1.0] from start/end timestamps or explicit ratio, else -1.0."""
        start_ts = float(getattr(row, "epg_start_ts", 0.0) or 0.0)
        stop_ts = float(getattr(row, "epg_stop_ts", 0.0) or 0.0)
        if start_ts > 0.0 and stop_ts > start_ts:
            now = time.time() if now_ts is None else float(now_ts)
            return max(0.0, min(1.0, (now - start_ts) / (stop_ts - start_ts)))
        explicit = float(getattr(row, "epg_progress", -1.0))
        if 0.0 <= explicit <= 1.0:
            return explicit
        return -1.0

    @staticmethod
    def epg_progress_bar_rect(option_rect: QRect, metrics: RowLayoutMetrics) -> QRect:
        """Return the bottom 2px EPG progress bar geometry aligned with the channel text column."""
        inner = option_rect.adjusted(2, 1, -2, -1)
        star_left = inner.right() - metrics.star_width
        num_right = inner.left() + 14 + metrics.num_width - 1
        tile_right = num_right + 4 + metrics.tile_width - 1
        text_left = tile_right + 6
        bar_w = max(40, star_left - 6 - text_left)
        bar_y = option_rect.top() + metrics.progress_top
        return QRect(text_left, bar_y, bar_w, metrics.progress_height)

    def sizeHint(self, option, _index) -> QSize:  # noqa: N802
        font = option.font if option is not None else None
        metrics = self.compute_metrics(font)
        return QSize(metrics.min_width, metrics.row_height)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        row: VirtualChannelRow | None = index.model().row_at(index.row()) if hasattr(index.model(), "row_at") else None
        if row is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        pal = self.resolved_palette()
        metrics = self.compute_metrics(option.font)

        rect = option.rect.adjusted(2, 1, -2, -1)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        is_dead_row = row.status_key in {"failed", "restricted", "auth_required"}

        if row.is_active or selected:
            bg = QColor(pal["active_bg"] if row.is_active else pal["selected_bg"])
            border = QColor(pal["accent"] if row.is_active else pal["border_strong"])
            border.setAlpha(72 if row.is_active else 96)
            painter.setBrush(bg)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(rect, 6, 6)
            if row.is_active:
                painter.setBrush(pal["accent"])
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(
                    QRectF(rect.left() + 1.0, rect.top() + 8.0, 2.0, max(12.0, rect.height() - 16.0)),
                    1.0,
                    1.0,
                )
            if _paint_console_hover is not None:
                try:
                    _paint_console_hover(
                        painter,
                        QRectF(rect),
                        0.85 if hovered else 0.45,
                        None,
                        pressed=False,
                        focused=selected,
                        radius=6.0,
                    )
                except Exception:
                    pass
        elif hovered:
            painter.setBrush(pal["hover_bg"])
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(rect, 6, 6)
            if _paint_console_hover is not None:
                try:
                    _paint_console_hover(
                        painter,
                        QRectF(rect),
                        1.0,
                        None,
                        pressed=False,
                        focused=False,
                        radius=6.0,
                    )
                except Exception:
                    pass

        # Theme-aware status dot
        dot_cx = rect.left() + 8
        dot_cy = rect.center().y()
        if row.status_key in {"verified", "youtube_live"}:
            painter.setBrush(pal["dot_ok"])
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 3.0, 3.0)
        elif row.status_key == "reachable":
            painter.setBrush(pal["dot_reachable"])
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 3.0, 3.0)
        elif row.status_key in {"unstable", "failed", "restricted", "auth_required"}:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(pal["dot_dead"], 1.2))
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 2.8, 2.8)
        else:
            painter.setBrush(pal["dot_unknown"])
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 2.8, 2.8)

        # Tabular 3-digit channel number (001..999)
        num_idx = index.row() + 1
        num_text = f"{num_idx:03d}" if num_idx <= 999 else str(num_idx)
        num_rect = QRect(rect.left() + 14, rect.top(), metrics.num_width, rect.height())
        nf = QFont(metrics.num_font)
        nf.setWeight(QFont.DemiBold if row.is_active else QFont.Normal)
        painter.setFont(nf)
        painter.setPen(pal["accent_fg"] if row.is_active else pal["num_fg"])
        painter.drawText(num_rect, Qt.AlignCenter, num_text)

        # Tonal station logo tile scaled to font metrics
        tile_x = num_rect.right() + 4
        tile_y = rect.center().y() - metrics.tile_height // 2
        tile_rect = QRect(tile_x, tile_y, metrics.tile_width, metrics.tile_height)
        painter.setBrush(pal["card2_bg"])
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(tile_rect, 4, 4)
        pm = self._resolve_logo_pixmap(str(getattr(row.channel, "key", "") or ""), row.logo_bytes)
        if pm is not None:
            scaled = pm.scaled(
                max(12, metrics.tile_width - 2),
                max(10, metrics.tile_height - 2),
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
            px = tile_rect.x() + (tile_rect.width() - scaled.width()) // 2
            py = tile_rect.y() + (tile_rect.height() - scaled.height()) // 2
            painter.drawPixmap(px, py, scaled)
        else:
            monogram = re.sub(r"\s+", "", str(getattr(row.channel, "name", "") or ""))[:2].upper() or "TV"
            mf = QFont(metrics.badge_font)
            painter.setFont(mf)
            painter.setPen(pal["monogram_fg"])
            painter.drawText(tile_rect, Qt.AlignCenter, monogram)

        # Star hit-zone on far right
        star_rect = QRect(rect.right() - metrics.star_width, rect.top(), metrics.star_width, rect.height())
        painter.setFont(metrics.star_font)
        painter.setPen(pal["accent_fg"] if row.is_favorite else pal["star_inactive_fg"])
        painter.drawText(star_rect, Qt.AlignCenter, "★" if row.is_favorite else "☆")

        right_edge = star_rect.left() - 4
        top_y = option.rect.top() + metrics.title_top
        badge_y = top_y + max(0, (metrics.top_slot_height - metrics.badge_height) // 2)
        badge_fm = QFontMetrics(metrics.badge_font)

        # Semantic green/amber/red measured latency badge or unprobed pill
        lat_spec = self.latency_badge_spec(row, pal)
        if lat_spec is not None and rect.width() >= 220:
            lat_text, _tier, lat_fg, lat_bg = lat_spec
            lat_w = badge_fm.horizontalAdvance(lat_text) + 2 * metrics.badge_pad_x
            if right_edge - lat_w > tile_rect.right() + 68:
                lat_rect = QRect(right_edge - lat_w, badge_y, lat_w, metrics.badge_height)
                painter.setBrush(lat_bg)
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(lat_rect, 4, 4)
                painter.setFont(metrics.badge_font)
                painter.setPen(lat_fg)
                painter.drawText(lat_rect, Qt.AlignCenter, lat_text)
                right_edge = lat_rect.left() - 5

        # Multi-source corner pill badge (e.g. "3源") before latency badge
        src_spec = self.source_badge_spec(row, pal)
        if src_spec is not None and rect.width() >= 210:
            src_text, src_fg, src_bg = src_spec
            sw = badge_fm.horizontalAdvance(src_text) + 2 * metrics.badge_pad_x
            if right_edge - sw > tile_rect.right() + 56:
                srect = QRect(right_edge - sw, badge_y, sw, metrics.badge_height)
                painter.setBrush(src_bg)
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(srect, 4, 4)
                painter.setFont(metrics.badge_font)
                painter.setPen(src_fg)
                painter.drawText(srect, Qt.AlignCenter, src_text)
                right_edge = srect.left() - 5

        # Optional 4K badge before source/latency badges
        res_low = str(row.resolution or "").lower()
        if "2160" in res_low or "4k" in res_low:
            bw = badge_fm.horizontalAdvance("4K") + 2 * metrics.badge_pad_x
            if right_edge - bw > tile_rect.right() + 56:
                brect = QRect(right_edge - bw, badge_y, bw, metrics.badge_height)
                painter.setBrush(pal["badge_4k_bg"])
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(brect, 4, 4)
                painter.setFont(metrics.badge_font)
                painter.setPen(pal["badge_4k_fg"])
                painter.drawText(brect, Qt.AlignCenter, "4K")
                right_edge = brect.left() - 5

        text_left = tile_rect.right() + 6
        text_width = max(40, right_edge - text_left)

        # Top text line: channel name + country (HiDPI-sized, never clips CJK glyphs)
        top_rect = QRect(text_left, top_y, text_width, metrics.top_slot_height)
        tf = QFont(metrics.title_font)
        tf.setWeight(QFont.DemiBold if row.is_active else QFont.Normal)
        painter.setFont(tf)
        painter.setPen(pal["dead_title_fg"] if (is_dead_row and not row.is_active) else pal["title_fg"])
        title_str = f"{row.channel.name} · {row.channel.country}" if row.channel.country else str(row.channel.name)
        elided_title = QFontMetrics(tf).elidedText(title_str, Qt.ElideRight, top_rect.width())
        painter.drawText(top_rect, Qt.AlignVCenter | Qt.AlignLeft, elided_title)

        # Second text line: dot-separated WCAG-safe metadata (分类 · 3源 · 本机实测 · EPG)
        meta_bits: list[str] = []
        cat_txt = str(row.category_label or "").strip()
        if cat_txt:
            meta_bits.append(cat_txt)
        if int(getattr(row, "line_count", 1) or 1) > 1:
            meta_bits.append(f"{int(row.line_count)}源")
        if int(getattr(row, "latency_ms", 0) or 0) > 0 and float(getattr(row, "tested_at", 0.0) or 0.0) > 0.0:
            meta_bits.append(LOCAL_MEASURED_LABEL)
        if row.requires_proxy:
            meta_bits.append("需代理")
        elif row.status_key == "youtube_live":
            meta_bits.append("原生直连")
        has_epg = bool(row.epg_now and row.epg_now != "暂无节目单")
        if has_epg:
            meta_bits.append(row.epg_now)
        sub_text = " · ".join(meta_bits) if meta_bits else "暂无节目单"

        epg_y = option.rect.top() + metrics.epg_top
        epg_rect = QRect(text_left, epg_y, max(40, star_rect.left() - 6 - text_left), metrics.epg_height)
        painter.setFont(metrics.epg_font)
        painter.setPen(pal["epg_fg"] if (has_epg or meta_bits) else pal["epg_empty_fg"])
        elided_sub = QFontMetrics(metrics.epg_font).elidedText(sub_text, Qt.ElideRight, epg_rect.width())
        painter.drawText(epg_rect, Qt.AlignVCenter | Qt.AlignLeft, elided_sub)

        # Bottom subtle 2px elapsed EPG program progress bar when start/end timestamps or progress are available
        epg_prog = self.resolve_epg_progress(row)
        if 0.0 <= epg_prog <= 1.0:
            bar_rect = self.epg_progress_bar_rect(option.rect, metrics)
            painter.setPen(Qt.NoPen)
            painter.setBrush(pal["epg_progress_track"])
            painter.drawRoundedRect(bar_rect, 1, 1)
            fill_w = int(round(bar_rect.width() * epg_prog))
            if fill_w > 0:
                painter.setBrush(pal["epg_progress_fill"])
                painter.drawRoundedRect(
                    QRect(bar_rect.x(), bar_rect.y(), min(bar_rect.width(), max(2, fill_w)), bar_rect.height()),
                    1,
                    1,
                )

        painter.restore()


class VirtualChannelListView(QListView):
    """Drop-in virtualized QListView with QListWidget-compatible helper API and star click hit-test."""

    itemClicked = Signal(object)
    itemDoubleClicked = Signal(object)
    favorite_toggled = Signal(object)  # LiveChannel
    channel_hovered = Signal(object)   # LiveChannel
    channel_focused = Signal(object)   # LiveChannel

    def __init__(self, parent: QWidget | None = None, *, shared_model: LiveChannelListModel | None = None) -> None:
        super().__init__(parent)
        self._suppress_auto_scroll = False
        self._programmatic_scroll = False
        self._last_user_scroll_ts = 0.0
        self._compat_widgets: dict[int, QWidget] = {}
        self._last_hover_row = -1
        self._model = shared_model if shared_model is not None else LiveChannelListModel(self)
        self.setModel(self._model)
        self._delegate = LiveChannelDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.setSelectionMode(QListView.SingleSelection)
        self.verticalScrollBar().sliderPressed.connect(self._mark_user_scroll)
        self.verticalScrollBar().sliderMoved.connect(self._mark_user_scroll)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def current_row_height(self) -> int:
        return self._delegate.compute_metrics(self.font()).row_height

    def apply_theme(self) -> None:
        self._theme_dirty = False
        self._applied_theme_sig = (studio_theme.name, studio_theme.accent_key)
        self._delegate.invalidate_theme_cache()
        row_h = self.current_row_height()
        vbar = self.verticalScrollBar()
        if vbar is not None:
            vbar.setSingleStep(row_h)
        self.scheduleDelayedItemsLayout()
        if self.viewport() is not None:
            self.viewport().update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if getattr(self, "_theme_dirty", False):
            self.apply_theme()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event is None:
            return
        et = event.type()
        if et == QEvent.Type.FontChange:
            if self.isVisible():
                self.apply_theme()
            else:
                self._theme_dirty = True
                self._delegate.invalidate_theme_cache()
        elif et in (QEvent.Type.StyleChange, QEvent.Type.PaletteChange):
            cur_sig = (studio_theme.name, studio_theme.accent_key)
            if cur_sig != getattr(self, "_applied_theme_sig", None):
                if self.isVisible():
                    self._applied_theme_sig = cur_sig
                    self._delegate.invalidate_theme_cache()
                    if self.viewport() is not None:
                        self.viewport().update()
                else:
                    self._theme_dirty = True
                    self._delegate.invalidate_theme_cache()

    @property
    def channel_model(self) -> LiveChannelListModel:
        return self._model

    def _mark_user_scroll(self, *_args) -> None:
        self._last_user_scroll_ts = time.monotonic()

    def is_user_browsing(self, *, window_sec: float = 4.0) -> bool:
        """True while the user has scrolled away from the top, is dragging the scrollbar, or just scrolled."""
        vbar = self.verticalScrollBar()
        if vbar is not None and (vbar.value() > 0 or vbar.isSliderDown()):
            return True
        return self._last_user_scroll_ts > 0.0 and (time.monotonic() - self._last_user_scroll_ts) < window_sec

    def reset_browsing_anchor(self) -> None:
        """Explicitly return scroll to top (used on user filter/region changes)."""
        self._last_user_scroll_ts = 0.0
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        self._programmatic_scroll = True
        prev_block = vbar.blockSignals(True)
        try:
            vbar.setValue(0)
        finally:
            vbar.blockSignals(prev_block)
            self._programmatic_scroll = False

    def scrollTo(self, index: QModelIndex, hint=QListView.EnsureVisible) -> None:  # noqa: N802
        if getattr(self, "_suppress_auto_scroll", False):
            return
        super().scrollTo(index, hint)

    def wheelEvent(self, event) -> None:  # noqa: N802
        self._last_user_scroll_ts = time.monotonic()
        super().wheelEvent(event)

    def _clear_compat_widgets(self) -> None:
        if not self._compat_widgets:
            return
        widgets = list(self._compat_widgets.values())
        self._compat_widgets.clear()
        for w in widgets:
            try:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            except RuntimeError:
                pass

    def _effective_row_pitch(self) -> int:
        if self._model.rowCount() >= 2:
            r0 = self.visualRect(self._model.index(0, 0))
            r1 = self.visualRect(self._model.index(1, 0))
            if r0.isValid() and r1.isValid() and r1.top() > r0.top():
                return int(r1.top() - r0.top())
        return self.current_row_height()

    def snapshot_scroll_state(self) -> tuple[int, str, int, int]:
        """Capture (vbar_px, top_visible_channel_key, top_row_y_offset, top_row_index) prior to a list update."""
        vbar = self.verticalScrollBar()
        val = int(vbar.value()) if vbar is not None else 0
        first_idx = self.indexAt(QPoint(4, 4))
        if first_idx.isValid():
            row_idx = int(first_idx.row())
            row = self._model.row_at(row_idx)
            anchor_key = str(getattr(row.channel, "key", "") or "") if row is not None else ""
            top_offset = int(self.visualRect(first_idx).top())
            return (val, anchor_key, top_offset, row_idx)
        return (val, "", 0, -1)

    def restore_scroll_state(self, state: tuple[int, str, int] | tuple[int, str, int, int]) -> None:
        """Restore vertical scroll position anchored to the previously top-visible channel."""
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        if vbar.maximum() == 0 and self._model.rowCount() > 0:
            self.doItemsLayout()
        if len(state) >= 4:
            saved_val, anchor_key, top_offset, saved_idx = state[0], state[1], state[2], state[3]
        else:
            saved_val, anchor_key, top_offset = state[0], state[1], state[2]
            saved_idx = -1
        pitch = self._effective_row_pitch()
        target_val = 0
        if saved_val > 0:
            if anchor_key:
                for idx, row in enumerate(self._model._rows):
                    if str(getattr(row.channel, "key", "") or "") == anchor_key:
                        if self.verticalScrollMode() == QListView.ScrollPerPixel:
                            if saved_idx >= 0:
                                if idx == saved_idx:
                                    target_val = saved_val
                                else:
                                    target_val = max(0, saved_val + (idx - saved_idx) * pitch)
                            else:
                                target_val = max(0, idx * pitch - top_offset)
                        else:
                            target_val = idx
                        break
                else:
                    target_val = saved_val
            else:
                target_val = saved_val
            target_val = max(0, min(target_val, int(vbar.maximum())))
        self._programmatic_scroll = True
        prev_block = vbar.blockSignals(True)
        try:
            if vbar.value() != target_val:
                vbar.setValue(target_val)
        finally:
            vbar.blockSignals(prev_block)
            self._programmatic_scroll = False

    def set_rows(
        self,
        rows: list[VirtualChannelRow],
        selected_key: str = "",
        *,
        preserve_scroll: bool = True,
        scroll_to_selected: bool = False,
        update_model: bool = True,
    ) -> None:
        self._clear_compat_widgets()
        scroll_state = self.snapshot_scroll_state() if preserve_scroll else (0, "", 0, -1)
        saved_vbar_val = scroll_state[0]
        prev_item = self.currentItem()
        prev_current_key = str(prev_item.data(Qt.UserRole) or "") if prev_item is not None else ""

        reset_occurred = False
        vbar = self.verticalScrollBar()
        lock_in_place = bool(preserve_scroll and not scroll_to_selected and vbar is not None)
        self._suppress_auto_scroll = not scroll_to_selected
        try:
            if update_model:
                reset_occurred = bool(self._model.set_rows(rows))
            if reset_occurred or not preserve_scroll:
                self._last_hover_row = -1

            target_key = selected_key or (prev_current_key if preserve_scroll else "")
            matched_idx = -1
            if target_key:
                for idx, r in enumerate(self._model._rows):
                    if r.channel.key == target_key:
                        matched_idx = idx
                        break

            if matched_idx >= 0:
                if reset_occurred or self.currentRow() != matched_idx:
                    self.setCurrentRow(matched_idx)
            elif self._model._rows:
                at_top = vbar is None or (saved_vbar_val == 0 and not vbar.isSliderDown())
                if not preserve_scroll or (at_top and self.currentRow() < 0):
                    self.setCurrentRow(0)
        finally:
            self._suppress_auto_scroll = False

        if scroll_to_selected and selected_key:
            for idx, r in enumerate(self._model._rows):
                if r.channel.key == selected_key:
                    self.scrollTo(self._model.index(idx, 0), QListView.PositionAtCenter)
                    break
        elif preserve_scroll:
            if not reset_occurred and lock_in_place and vbar is not None:
                if vbar.value() != saved_vbar_val:
                    self._programmatic_scroll = True
                    prev_block = vbar.blockSignals(True)
                    try:
                        vbar.setValue(max(0, min(saved_vbar_val, int(vbar.maximum()))))
                    finally:
                        vbar.blockSignals(prev_block)
                        self._programmatic_scroll = False
            elif reset_occurred or (vbar is not None and vbar.value() != saved_vbar_val):
                self.restore_scroll_state(scroll_state)
        else:
            self.reset_browsing_anchor()

    def clear(self) -> None:
        self._clear_compat_widgets()
        self._last_hover_row = -1
        self._model.set_rows([])

    def count(self) -> int:
        return self._model.rowCount()

    def currentRow(self) -> int:  # noqa: N802
        idx = self.currentIndex()
        return idx.row() if idx.isValid() else -1

    def setCurrentRow(self, row: int) -> None:  # noqa: N802
        if 0 <= row < self.count():
            self.setCurrentIndex(self._model.index(row, 0))
        else:
            self.clearSelection()

    def item(self, row: int) -> _VirtualItemProxy | None:
        r = self._model.row_at(row)
        return _VirtualItemProxy(row, r) if r is not None else None

    def currentItem(self) -> _VirtualItemProxy | None:  # noqa: N802
        return self.item(self.currentRow())

    def setCurrentItem(self, proxy: _VirtualItemProxy | None) -> None:  # noqa: N802
        if proxy is not None:
            self.setCurrentRow(proxy._row_index)

    def itemWidget(self, proxy: _VirtualItemProxy | None) -> QWidget | None:  # noqa: N802
        """On-demand compatibility shim for tests inspecting QLabel text/toolTip."""
        if proxy is None:
            return None
        w = self._compat_widgets.get(proxy._row_index)
        if w is None:
            w = QWidget(self)
            w.hide()
            lbl = QLabel(proxy._row.display_text, w)
            lbl.setToolTip(proxy._row.tooltip)
            self._compat_widgets[proxy._row_index] = w
        return w

    def _is_star_hit(self, pos: QPoint, index: QModelIndex) -> bool:
        rect = self.visualRect(index)
        star_w = self._delegate.compute_metrics(self.font()).star_width
        return pos.x() >= rect.right() - star_w - 4

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        idx = self.indexAt(pos)
        if idx.isValid():
            if idx.row() != self._last_hover_row:
                self._last_hover_row = idx.row()
                row = self._model.row_at(idx.row())
                if row is not None:
                    self.channel_hovered.emit(row.channel)
        else:
            self._last_hover_row = -1
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._last_hover_row = -1
        super().leaveEvent(event)

    def currentChanged(self, current: QModelIndex, previous: QModelIndex) -> None:  # noqa: N802
        super().currentChanged(current, previous)
        if current.isValid():
            row = self._model.row_at(current.row())
            if row is not None:
                self.channel_focused.emit(row.channel)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid():
                row = self._model.row_at(idx.row())
                if row is not None and self._is_star_hit(pos, idx):
                    self.setCurrentRow(idx.row())
                    self.favorite_toggled.emit(row.channel)
                    event.accept()
                    return
                super().mousePressEvent(event)
                proxy = self.item(idx.row())
                if proxy is not None:
                    self.itemClicked.emit(proxy)
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid() and not self._is_star_hit(pos, idx):
                proxy = self.item(idx.row())
                if proxy is not None:
                    self.itemDoubleClicked.emit(proxy)
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)

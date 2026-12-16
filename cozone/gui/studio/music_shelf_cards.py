"""Zero-clip high-DPI shelf card metrics, painter delegate, and responsive grid/strip section."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QFontMetricsF,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListView,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from . import section_kit as _section_kit
from .music_detail_view import _safe_paint_console_hover
from .theme import (
    DARK_THEMES,
    ensure_wcag_contrast,
    resolve_studio_theme,
    resolved_tokens,
    studio_font,
    studio_theme,
)
from .widgets import PillSegment, _bind_theme_changed

DEFAULT_COVER_SIDE = 186
CARD_PAD_X = 10
CARD_PAD_TOP = 10
COVER_TO_TITLE_GAP = 10
TITLE_TO_SUB_GAP = 5
CARD_BOTTOM_MARGIN = 10
ROW_GAP = 20
COL_GAP = 16
BADGE_PAD_X = 10
BADGE_MIN_H = 24
TAG_PAD_X = 9
TAG_MIN_H = 22
CARD_RADIUS = 12.0
COVER_RADIUS = 9.0

CARD_ITEM_ROLE = int(Qt.UserRole) + 1
CARD_PIXMAP_ROLE = int(Qt.UserRole) + 2

_SOURCE_TAG_LABELS: dict[str, str] = {
    "qq": "QQ音乐",
    "tx": "QQ音乐",
    "wy": "网易云",
    "netease": "网易云",
    "kw": "酷我",
    "kg": "酷狗",
    "cnhifi": "Hi-Res",
    "cnhires": "Hi-Res",
    "hires": "Hi-Res",
    "dsd": "DSD",
    "flac": "FLAC",
    "local": "本地无损",
    "podcast": "播客",
    "ia_lma": "现场无损",
    "deezer": "Deezer",
    "itunes": "iTunes",
    "all": "聚合",
}

_CJK_METRIC_PROBE = "QQ音乐热歌榜 · Hi-Res 母带 gpjy"


@dataclass(frozen=True)
class CardLayoutMetrics:
    """Font-metric-derived zero-clip geometry for a square-cover music shelf card."""

    card_w: int
    card_h: int
    cover_rect: QRect
    badge_height: int
    title_rect: QRect
    subtitle_rect: QRect
    row_gap: int = ROW_GAP
    col_gap: int = COL_GAP
    badge_pad_x: int = BADGE_PAD_X
    tag_height: int = TAG_MIN_H
    tag_pad_x: int = TAG_PAD_X
    play_button_diameter: int = 40
    card_radius: float = CARD_RADIUS
    cover_radius: float = COVER_RADIUS
    title_line_spacing: int = 18
    sub_line_spacing: int = 15
    bottom_margin: int = CARD_BOTTOM_MARGIN


def _font_point_size(font: QFont, fallback: float = 9.5) -> float:
    pt = float(font.pointSizeF())
    if pt > 0.0:
        return pt
    px = int(font.pixelSize())
    if px > 0:
        return round(px * 0.75, 2)
    return float(fallback)


def _base_app_font(base_font: QFont | None = None) -> QFont:
    if base_font is not None:
        return QFont(base_font)
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return QFont(app.font())
    return studio_font(studio_theme.scale_pct)


def resolve_card_fonts(
    *,
    base_font: QFont | None = None,
    title_font: QFont | None = None,
    sub_font: QFont | None = None,
    badge_font: QFont | None = None,
) -> tuple[QFont, QFont, QFont]:
    """Resolve consistent (title_font, sub_font, badge_font) scaled cleanly to DPI/base font."""
    ref = _base_app_font(base_font)
    ref_pt = _font_point_size(ref, fallback=9.5)

    if title_font is not None:
        tf = QFont(title_font)
    else:
        tf = QFont(ref)
        tf.setPointSizeF(round(max(9.5, ref_pt), 2))
        tf.setWeight(QFont.Weight.DemiBold)

    t_pt = _font_point_size(tf, fallback=ref_pt)

    if sub_font is not None:
        sf = QFont(sub_font)
    else:
        sf = QFont(tf if title_font is not None else ref)
        sf.setBold(False)
        sf.setWeight(QFont.Weight.Normal)
        sf.setPointSizeF(round(max(8.2, t_pt * 0.86), 2))

    if badge_font is not None:
        bf = QFont(badge_font)
    else:
        bf = QFont(tf if title_font is not None else ref)
        bf.setWeight(QFont.Weight.DemiBold)
        bf.setPointSizeF(round(max(7.6, t_pt * 0.78), 2))

    return tf, sf, bf


def compute_card_metrics(
    cover_side: int = DEFAULT_COVER_SIDE,
    *,
    title_font: QFont | None = None,
    sub_font: QFont | None = None,
    badge_font: QFont | None = None,
) -> CardLayoutMetrics:
    """Compute zero-clip shelf card layout geometry purely from font metrics.

    Guarantees across 100% / 125% / 150% / 200% DPI fonts:
    - ``badge_height >= max(24, fm_badge.height() + 10)``
    - ``title_rect.height() >= 2 * fm_title.lineSpacing() + 6`` (extra descender room)
    - ``subtitle_rect.height() >= fm_sub.lineSpacing() + 4``
    - ``subtitle_rect.bottom() <= card_h - 8`` (actually ``>= 10px`` bottom breathing margin)
    - ``row_gap == 20`` and ``col_gap == 16``
    """
    side = max(120, int(round(cover_side)))
    tf, sf, bf = resolve_card_fonts(
        title_font=title_font,
        sub_font=sub_font,
        badge_font=badge_font,
    )

    fm_title = QFontMetrics(tf)
    fm_sub = QFontMetrics(sf)
    fm_badge = QFontMetrics(bf)

    title_probe_h = fm_title.boundingRect(_CJK_METRIC_PROBE).height()
    title_line_step = max(int(fm_title.lineSpacing()), int(fm_title.height()), int(title_probe_h), 14)
    title_desc = max(0, int(fm_title.descent()))
    title_h = 2 * title_line_step + max(6, title_desc + 3)

    sub_probe_h = fm_sub.boundingRect(_CJK_METRIC_PROBE).height()
    sub_line_step = max(int(fm_sub.lineSpacing()), int(fm_sub.height()), int(sub_probe_h), 12)
    sub_desc = max(0, int(fm_sub.descent()))
    sub_h = sub_line_step + max(4, min(8, sub_desc + 2))

    badge_probe_h = fm_badge.boundingRect(_CJK_METRIC_PROBE).height()
    badge_text_h = max(int(fm_badge.height()), int(badge_probe_h))
    badge_h = max(BADGE_MIN_H, badge_text_h + 10)
    tag_h = max(TAG_MIN_H, badge_text_h + 8)

    card_w = side + CARD_PAD_X * 2
    cover_rect = QRect(CARD_PAD_X, CARD_PAD_TOP, side, side)

    text_x = CARD_PAD_X
    text_w = side
    title_y = cover_rect.y() + cover_rect.height() + COVER_TO_TITLE_GAP
    title_rect = QRect(text_x, title_y, text_w, title_h)

    sub_y = title_y + title_h + TITLE_TO_SUB_GAP
    subtitle_rect = QRect(text_x, sub_y, text_w, sub_h)

    card_h = sub_y + sub_h + CARD_BOTTOM_MARGIN
    play_d = max(36, min(48, int(round(side * 0.22))))

    return CardLayoutMetrics(
        card_w=card_w,
        card_h=card_h,
        cover_rect=cover_rect,
        badge_height=badge_h,
        title_rect=title_rect,
        subtitle_rect=subtitle_rect,
        row_gap=ROW_GAP,
        col_gap=COL_GAP,
        badge_pad_x=BADGE_PAD_X,
        tag_height=tag_h,
        tag_pad_x=TAG_PAD_X,
        play_button_diameter=play_d,
        card_radius=CARD_RADIUS,
        cover_radius=COVER_RADIUS,
        title_line_spacing=title_line_step,
        sub_line_spacing=sub_line_step,
        bottom_margin=CARD_BOTTOM_MARGIN,
    )


def _alpha_composite_color(fg: QColor, bg: QColor) -> QColor:
    a = max(0.0, min(1.0, fg.alpha() / 255.0))
    return QColor(
        int(round(fg.red() * a + bg.red() * (1.0 - a))),
        int(round(fg.green() * a + bg.green() * (1.0 - a))),
        int(round(fg.blue() * a + bg.blue() * (1.0 - a))),
        255,
    )


def card_surface_palette(
    theme_name: str | None = None,
    *,
    hovered: bool = False,
    play_hovered: bool = False,
) -> dict[str, QColor]:
    """Build WCAG-verified semantic QColor palette for shelf cards across all 4 themes."""
    tname = theme_name if theme_name else studio_theme.name
    tok = resolved_tokens(tname, studio_theme.accent_key)
    is_dark = tname in DARK_THEMES

    card_bg = QColor(tok["card2" if hovered else "card"])
    card_border = QColor(tok["border_strong" if hovered else "border"])
    cover_border = QColor(tok["border_strong" if is_dark else "border"])

    title_fg = ensure_wcag_contrast(QColor(tok["text"]), card_bg, min_ratio=4.5)
    sub_fg = ensure_wcag_contrast(QColor(tok["muted"]), card_bg, min_ratio=4.5)

    # Semi-opaque scrims backed to keep >= 4.5:1 over ANY cover image (black..white).
    black_cover = QColor(0, 0, 0)
    white_cover = QColor(255, 255, 255)

    badge_bg = QColor(tok["card"])
    badge_bg.setAlpha(236)
    badge_bgs = (
        _alpha_composite_color(badge_bg, black_cover),
        _alpha_composite_color(badge_bg, white_cover),
    )
    badge_fg = ensure_wcag_contrast(QColor(tok["text"]), badge_bgs, min_ratio=4.5)
    badge_border = QColor(tok["border_strong"])
    badge_border.setAlpha(220)

    tag_bg = QColor(tok["card2"])
    tag_bg.setAlpha(236)
    tag_bgs = (
        _alpha_composite_color(tag_bg, black_cover),
        _alpha_composite_color(tag_bg, white_cover),
    )
    tag_fg = ensure_wcag_contrast(QColor(tok["text"]), tag_bgs, min_ratio=4.5)
    tag_border = QColor(tok["border_strong"])
    tag_border.setAlpha(200)

    play_bg = QColor(tok["accent_hover" if play_hovered else "accent"])
    play_bg.setAlpha(248)
    play_fg = ensure_wcag_contrast(QColor(tok["accent_fg"]), play_bg, min_ratio=4.5)
    play_border = QColor(tok["border_strong"])
    play_border.setAlpha(140)

    return {
        "card_bg": card_bg,
        "card_border": card_border,
        "cover_border": cover_border,
        "title_fg": title_fg,
        "sub_fg": sub_fg,
        "badge_bg": badge_bg,
        "badge_fg": badge_fg,
        "badge_border": badge_border,
        "tag_bg": tag_bg,
        "tag_fg": tag_fg,
        "tag_border": tag_border,
        "play_bg": play_bg,
        "play_fg": play_fg,
        "play_border": play_border,
    }


def _read_attr_or_key(obj: Any, *names: str, default: Any = "") -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            val = obj.get(name)
            if val is not None and val != "":
                return val
        return default
    for name in names:
        val = getattr(obj, name, None)
        if val is not None and val != "":
            return val
    return default


def extract_card_fields(item: Any, index: QModelIndex | None = None) -> dict[str, Any]:
    """Normalize dataclass card objects, standalone dicts, or QListView item roles."""
    if item is None and index is not None and index.isValid():
        for role in (CARD_ITEM_ROLE, int(Qt.UserRole), int(Qt.DisplayRole)):
            cand = index.data(role)
            if cand is not None:
                item = cand
                break

    if isinstance(item, str):
        title = item.strip() or "推荐歌单"
        return {
            "card_id": title,
            "title": title,
            "subtitle": "",
            "badge": "",
            "tag": "",
            "source": "",
            "cover_url": "",
            "pixmap": None,
        }

    title = str(_read_attr_or_key(item, "title", "name", default="") or "").strip()
    if not title and index is not None and index.isValid():
        title = str(index.data(Qt.DisplayRole) or "").strip()
    if not title:
        title = "推荐歌单"

    card_id = str(_read_attr_or_key(item, "card_id", "id", "key", default="") or "").strip() or title
    subtitle = str(_read_attr_or_key(item, "subtitle", "artist", "description", "desc", default="") or "").strip()
    badge = str(_read_attr_or_key(item, "badge", "badge_text", default="") or "").strip()
    source = str(_read_attr_or_key(item, "source", default="") or "").strip().lower()
    explicit_tag = str(
        _read_attr_or_key(item, "tag", "spec_badge", "quality_tag", "quality_hint", "source_label", default="") or ""
    ).strip()
    tag = explicit_tag or _SOURCE_TAG_LABELS.get(source, "")
    cover_url = str(_read_attr_or_key(item, "cover_url", "cover", "image_url", default="") or "").strip()
    raw_pix = _read_attr_or_key(item, "pixmap", "cover_pixmap", default=None)
    pixmap = raw_pix if isinstance(raw_pix, QPixmap) and not raw_pix.isNull() else None

    return {
        "card_id": card_id,
        "title": title,
        "subtitle": subtitle,
        "badge": badge,
        "tag": tag,
        "source": source,
        "cover_url": cover_url,
        "pixmap": pixmap,
    }


def layout_two_line_text(text: str, font: QFont, max_width: float) -> tuple[str, str]:
    """Wrap text cleanly into at most 2 lines, eliding only line 2 when overflowing."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return ("", "")
    width = max(16.0, float(max_width))
    fm_f = QFontMetricsF(font)
    if fm_f.horizontalAdvance(cleaned) <= width:
        return (cleaned, "")

    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    layout = QTextLayout(cleaned, font)
    layout.setTextOption(opt)
    layout.beginLayout()
    line1 = layout.createLine()
    if not line1.isValid():
        layout.endLayout()
        elided = QFontMetrics(font).elidedText(cleaned, Qt.ElideRight, max(1, int(math.floor(width))))
        return (elided, "")
    line1.setLineWidth(width)
    start1 = line1.textStart()
    len1 = line1.textLength()
    layout.endLayout()

    part1 = cleaned[start1 : start1 + len1].rstrip()
    rem = cleaned[start1 + len1 :].lstrip()
    if not rem:
        return (part1, "")
    if fm_f.horizontalAdvance(rem) <= width:
        return (part1, rem)
    part2 = QFontMetrics(font).elidedText(rem, Qt.ElideRight, max(1, int(math.floor(width))))
    return (part1, part2)


def _paint_pearl_cover_placeholder(
    painter: QPainter,
    rect: QRectF,
    *,
    seed: str = "",
    theme_name: str | None = None,
) -> None:
    """Paint a theme-adaptive monochrome vinyl cover placeholder (zero hardcoded hex)."""
    tname = resolve_studio_theme(theme_name) if theme_name else studio_theme.name
    tok = resolved_tokens(tname, studio_theme.accent_key)
    is_dark = tname in DARK_THEMES
    h_val = sum(ord(c) for c in seed) % 4
    base_top = QColor(tok["card2"])
    base_mid = QColor(tok["card"])
    base_bot = QColor(tok["surface"])
    shift = (100, 105, 96, 103)[h_val]
    c0 = base_top.lighter(shift) if is_dark else base_top.darker(shift)
    grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    grad.setColorAt(0.0, c0)
    grad.setColorAt(0.55, base_mid)
    grad.setColorAt(1.0, base_bot)
    painter.fillRect(rect, grad)

    cx, cy = rect.center().x(), rect.center().y()
    rad = min(rect.width(), rect.height()) * 0.33
    text_col = QColor(tok["text"])
    muted_col = QColor(tok["muted"])
    disc_fill = (
        QColor(tok["bg"])
        if is_dark
        else QColor(tok["card2"]).darker(110)
    )
    outer_pen = QColor(text_col)
    outer_pen.setAlpha(40 if is_dark else 54)
    painter.setPen(QPen(outer_pen, 1.0))
    painter.setBrush(disc_fill)
    painter.drawEllipse(QPointF(cx, cy), rad, rad)

    painter.setBrush(Qt.NoBrush)
    groove_pen = QColor(muted_col)
    groove_pen.setAlpha(34 if is_dark else 48)
    painter.setPen(QPen(groove_pen, 0.9))
    for ratio in (0.78, 0.56, 0.36):
        painter.drawEllipse(QPointF(cx, cy), rad * ratio, rad * ratio)

    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(tok["console_rim"]))
    painter.drawEllipse(QPointF(cx, cy), max(3.5, rad * 0.15), max(3.5, rad * 0.15))
    painter.setBrush(disc_fill)
    painter.drawEllipse(QPointF(cx, cy), max(1.4, rad * 0.055), max(1.4, rad * 0.055))


def _draw_cover_pixmap(painter: QPainter, target: QRectF, pixmap: QPixmap) -> None:
    """Draw ``pixmap`` center-cropped into ``target`` without aspect-ratio distortion."""
    pw = float(pixmap.width())
    ph = float(pixmap.height())
    if pw <= 0.0 or ph <= 0.0:
        return
    side = min(pw, ph)
    sx = (pw - side) * 0.5
    sy = (ph - side) * 0.5
    painter.drawPixmap(target, pixmap, QRectF(sx, sy, side, side))


def _draw_cover_edge_scrims(painter: QPainter, cover_rect: QRectF) -> None:
    """Subtle top and bottom vignette scrims anchoring cover badges on bright art."""
    top_h = min(40.0, cover_rect.height() * 0.24)
    top_grad = QLinearGradient(cover_rect.left(), cover_rect.top(), cover_rect.left(), cover_rect.top() + top_h)
    top_grad.setColorAt(0.0, QColor(0, 0, 0, 56))
    top_grad.setColorAt(1.0, QColor(0, 0, 0, 0))
    painter.fillRect(QRectF(cover_rect.left(), cover_rect.top(), cover_rect.width(), top_h), top_grad)

    bot_h = min(48.0, cover_rect.height() * 0.28)
    bot_y = cover_rect.bottom() - bot_h
    bot_grad = QLinearGradient(cover_rect.left(), bot_y, cover_rect.left(), cover_rect.bottom())
    bot_grad.setColorAt(0.0, QColor(0, 0, 0, 0))
    bot_grad.setColorAt(1.0, QColor(0, 0, 0, 68))
    painter.fillRect(QRectF(cover_rect.left(), bot_y, cover_rect.width(), bot_h), bot_grad)


def _draw_play_circle_button(
    painter: QPainter,
    play_rect: QRectF,
    *,
    bg: QColor,
    fg: QColor,
    border: QColor,
) -> None:
    """Paint the crisp floating hover Play circle button with optical triangle centering."""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    shadow = QColor(0, 0, 0, 92)
    painter.setPen(Qt.NoPen)
    painter.setBrush(shadow)
    painter.drawEllipse(play_rect.translated(0.0, 2.0))

    painter.setBrush(bg)
    painter.setPen(QPen(border, 1.0))
    painter.drawEllipse(play_rect)

    cx = play_rect.center().x()
    cy = play_rect.center().y()
    r = play_rect.width() * 0.22
    opt_shift = r * 0.16
    tri = QPolygonF(
        [
            QPointF(cx - r * 0.65 + opt_shift, cy - r * 0.88),
            QPointF(cx + r * 1.05 + opt_shift, cy),
            QPointF(cx - r * 0.65 + opt_shift, cy + r * 0.88),
        ]
    )
    painter.setPen(Qt.NoPen)
    painter.setBrush(fg)
    painter.drawPolygon(tri)
    painter.restore()


class MusicShelfCardDelegate(QStyledItemDelegate):
    """Zero-clip high-DPI shelf card delegate for QListView models and standalone card dicts."""

    def __init__(
        self,
        cover_cache: Any = None,
        *,
        cover_side: int = DEFAULT_COVER_SIDE,
        item_role: int = CARD_ITEM_ROLE,
        pixmap_resolver: Callable[[Any, float], QPixmap | None] | None = None,
        title_font: QFont | None = None,
        sub_font: QFont | None = None,
        badge_font: QFont | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._cache = cover_cache
        self._cover_side = max(120, int(round(cover_side)))
        self._item_role = int(item_role)
        self._pixmap_resolver = pixmap_resolver
        self._title_font = QFont(title_font) if title_font is not None else None
        self._sub_font = QFont(sub_font) if sub_font is not None else None
        self._badge_font = QFont(badge_font) if badge_font is not None else None
        self._hovered_row: int = -1
        self._cursor_pos: QPointF | None = None
        self._play_hovered: bool = False
        self._theme_name: str | None = None
        self._pixmaps: dict[str, QPixmap] = {}
        self._metrics_cache: dict[tuple[Any, ...], tuple[CardLayoutMetrics, QFont, QFont, QFont]] = {}

    @property
    def cover_side(self) -> int:
        return self._cover_side

    def set_theme_name(self, theme_name: str | None) -> None:
        clean = str(theme_name or "").strip()
        self._theme_name = resolve_studio_theme(clean) if clean else None

    def set_cover_side(self, cover_side: int) -> None:
        nxt = max(120, int(round(cover_side)))
        if nxt != self._cover_side:
            self._cover_side = nxt
            self._metrics_cache.clear()

    def set_hover_state(
        self,
        row: int,
        pos: QPointF | None = None,
        *,
        play_hovered: bool = False,
    ) -> None:
        self._hovered_row = int(row)
        self._cursor_pos = QPointF(pos) if pos is not None else None
        self._play_hovered = bool(play_hovered) and self._hovered_row >= 0

    def set_card_pixmap(self, card_id: str, pixmap: QPixmap | None) -> None:
        key = str(card_id or "").strip()
        if not key:
            return
        if pixmap is None or pixmap.isNull():
            self._pixmaps.pop(key, None)
        else:
            self._pixmaps[key] = pixmap

    def _resolved_bundle(
        self,
        base_font: QFont | None = None,
        *,
        cover_side: int | None = None,
    ) -> tuple[CardLayoutMetrics, QFont, QFont, QFont]:
        side = self._cover_side if cover_side is None else max(120, int(round(cover_side)))
        tf, sf, bf = resolve_card_fonts(
            base_font=base_font,
            title_font=self._title_font,
            sub_font=self._sub_font,
            badge_font=self._badge_font,
        )
        key = (
            side,
            tf.family(),
            round(_font_point_size(tf), 2),
            int(tf.weight()),
            sf.family(),
            round(_font_point_size(sf), 2),
            bf.family(),
            round(_font_point_size(bf), 2),
        )
        cached = self._metrics_cache.get(key)
        if cached is not None:
            return cached
        metrics = compute_card_metrics(side, title_font=tf, sub_font=sf, badge_font=bf)
        bundle = (metrics, tf, sf, bf)
        if len(self._metrics_cache) > 32:
            self._metrics_cache.clear()
        self._metrics_cache[key] = bundle
        return bundle

    def metrics_for_font(self, base_font: QFont | None = None) -> CardLayoutMetrics:
        return self._resolved_bundle(base_font)[0]

    def _geometry_for_option_rect(
        self,
        option_rect: QRect | QRectF,
        base_font: QFont | None = None,
    ) -> tuple[QRectF, CardLayoutMetrics, QFont, QFont, QFont]:
        outer = QRectF(option_rect)
        metrics, tf, sf, bf = self._resolved_bundle(base_font)
        if outer.width() > 0.0 and outer.width() < float(metrics.card_w) - 1.0:
            fitted_side = max(120, int(math.floor(outer.width())) - CARD_PAD_X * 2)
            metrics, tf, sf, bf = self._resolved_bundle(base_font, cover_side=fitted_side)

        if outer.width() >= float(metrics.card_w) + 2.0:
            dx = (outer.width() - float(metrics.card_w)) * 0.5
        else:
            dx = 0.0
        if outer.height() >= float(metrics.card_h) + 2.0:
            dy = min((outer.height() - float(metrics.card_h)) * 0.5, 4.0)
        else:
            dy = 0.0

        card_w = min(outer.width(), float(metrics.card_w)) if outer.width() > 0.0 else float(metrics.card_w)
        card_h = min(outer.height(), float(metrics.card_h)) if outer.height() > 0.0 else float(metrics.card_h)
        card_rect = QRectF(outer.x() + dx, outer.y() + dy, card_w, card_h)
        return card_rect, metrics, tf, sf, bf

    def play_hit_rect(
        self,
        option_rect: QRect | QRectF,
        *,
        font: QFont | None = None,
    ) -> QRectF:
        """Return the floating Play circle button rect in viewport coordinates for 1-click play."""
        card_rect, metrics, _tf, _sf, _bf = self._geometry_for_option_rect(option_rect, font)
        cover_rect = QRectF(metrics.cover_rect).translated(card_rect.topLeft())
        d = float(metrics.play_button_diameter)
        margin = 10.0
        return QRectF(
            cover_rect.right() - d - margin,
            cover_rect.bottom() - d - margin,
            d,
            d,
        )

    def sizeHint(self, option, index: QModelIndex) -> QSize:  # noqa: N802
        _ = index
        base_font = getattr(option, "font", None) if option is not None else None
        metrics = self.metrics_for_font(base_font)
        return QSize(metrics.card_w, metrics.card_h)

    def _resolve_pixmap(
        self,
        item: Any,
        fields: dict[str, Any],
        index: QModelIndex | None,
        dpr: float,
    ) -> QPixmap | None:
        direct = fields.get("pixmap")
        if isinstance(direct, QPixmap) and not direct.isNull():
            return direct

        card_id = str(fields.get("card_id") or "")
        cover_url = str(fields.get("cover_url") or "")

        for lookup in (card_id, cover_url):
            if lookup and lookup in self._pixmaps:
                pix = self._pixmaps[lookup]
                if not pix.isNull():
                    return pix

        if index is not None and index.isValid():
            role_pix = index.data(CARD_PIXMAP_ROLE)
            if isinstance(role_pix, QPixmap) and not role_pix.isNull():
                return role_pix
            dec = index.data(Qt.DecorationRole)
            if isinstance(dec, QPixmap) and not dec.isNull():
                return dec
            if isinstance(dec, QIcon) and not dec.isNull():
                pix = dec.pixmap(self._cover_side, self._cover_side)
                if not pix.isNull():
                    return pix

        if callable(self._pixmap_resolver):
            try:
                pix = self._pixmap_resolver(item, dpr)
                if isinstance(pix, QPixmap) and not pix.isNull():
                    return pix
            except Exception:
                pass

        cache = self._cache
        if cache is not None:
            if isinstance(cache, Mapping):
                for lookup in (card_id, cover_url):
                    if lookup and lookup in cache:
                        cand = cache[lookup]
                        if isinstance(cand, QPixmap) and not cand.isNull():
                            return cand
            else:
                getter = getattr(cache, "get", None)
                if callable(getter):
                    for lookup in (cover_url, card_id):
                        if not lookup:
                            continue
                        try:
                            cand = getter(lookup, dpr=dpr)
                        except TypeError:
                            cand = getter(lookup)
                        if isinstance(cand, QPixmap) and not cand.isNull():
                            return cand
        return None

    def paint_card(
        self,
        painter: QPainter,
        option_rect: QRect | QRectF,
        item: Any,
        *,
        font: QFont | None = None,
        hovered: bool = False,
        play_hovered: bool = False,
        selected: bool = False,
        cursor_pos: QPointF | None = None,
        index: QModelIndex | None = None,
    ) -> None:
        """Paint a single shelf card (works for QListView delegates and standalone card dicts)."""
        fields = extract_card_fields(item, index=index)
        card_rect, metrics, tf, sf, bf = self._geometry_for_option_rect(option_rect, font)
        if card_rect.width() <= 8.0 or card_rect.height() <= 8.0:
            return

        pal = card_surface_palette(
            self._theme_name,
            hovered=hovered,
            play_hovered=play_hovered,
        )

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        # Card surface with subtle crisp hairline border
        surface_rect = card_rect.adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(pal["card_border"], 1.0))
        painter.setBrush(pal["card_bg"])
        painter.drawRoundedRect(surface_rect, metrics.card_radius, metrics.card_radius)

        # Rounded cover square
        cover_rect = QRectF(metrics.cover_rect).translated(card_rect.topLeft())
        clip_path = QPainterPath()
        clip_path.addRoundedRect(cover_rect, metrics.cover_radius, metrics.cover_radius)

        painter.save()
        painter.setClipPath(clip_path)

        dev = painter.device()
        dpr = float(dev.devicePixelRatioF()) if dev is not None and hasattr(dev, "devicePixelRatioF") else 1.0
        pix = self._resolve_pixmap(item, fields, index=index, dpr=dpr)
        if pix is not None and not pix.isNull():
            _draw_cover_pixmap(painter, cover_rect, pix)
        else:
            _paint_pearl_cover_placeholder(
                painter,
                cover_rect,
                seed=fields["title"],
                theme_name=self._theme_name,
            )

        _draw_cover_edge_scrims(painter, cover_rect)

        play_rect = self.play_hit_rect(option_rect, font=font)

        # Top-left unclipped badge pill (badge_h >= max(24, fm_badge.height() + 10), 10px x-padding)
        badge_txt = fields["badge"]
        if badge_txt:
            painter.setFont(bf)
            fm_b = QFontMetrics(bf)
            raw_bw = max(fm_b.horizontalAdvance(badge_txt), fm_b.boundingRect(badge_txt).width())
            max_bw = max(32.0, cover_rect.width() - 16.0)
            pill_w = min(max_bw, float(raw_bw) + float(metrics.badge_pad_x * 2))
            pill_h = float(metrics.badge_height)
            avail_txt_w = max(12, int(math.floor(pill_w - float(metrics.badge_pad_x * 2))))
            shown_badge = (
                badge_txt
                if raw_bw <= avail_txt_w
                else fm_b.elidedText(badge_txt, Qt.ElideRight, avail_txt_w)
            )
            brect = QRectF(cover_rect.left() + 8.0, cover_rect.top() + 8.0, pill_w, pill_h)
            pill_r = min(pill_h * 0.5, 8.0)
            painter.setPen(QPen(pal["badge_border"], 0.9))
            painter.setBrush(pal["badge_bg"])
            painter.drawRoundedRect(brect, pill_r, pill_r)
            painter.setPen(pal["badge_fg"])
            painter.drawText(brect, Qt.AlignCenter | Qt.TextSingleLine, shown_badge)

        # Bottom-right (or bottom-left on hover to avoid play circle overlap) source / Hi-Res tag pill
        tag_txt = fields["tag"]
        if tag_txt:
            painter.setFont(bf)
            fm_t = QFontMetrics(bf)
            raw_tw = max(fm_t.horizontalAdvance(tag_txt), fm_t.boundingRect(tag_txt).width())
            tag_h = float(metrics.tag_height)
            if hovered:
                max_tw = max(0.0, play_rect.left() - cover_rect.left() - 14.0)
            else:
                max_tw = max(32.0, cover_rect.width() - 16.0)
            if max_tw >= 36.0:
                tag_w = min(max_tw, float(raw_tw) + float(metrics.tag_pad_x * 2))
                avail_tw = max(12, int(math.floor(tag_w - float(metrics.tag_pad_x * 2))))
                shown_tag = (
                    tag_txt
                    if raw_tw <= avail_tw
                    else fm_t.elidedText(tag_txt, Qt.ElideRight, avail_tw)
                )
                tx = (cover_rect.left() + 8.0) if hovered else (cover_rect.right() - tag_w - 8.0)
                ty = cover_rect.bottom() - tag_h - 8.0
                trect = QRectF(tx, ty, tag_w, tag_h)
                tag_r = min(tag_h * 0.5, 7.0)
                painter.setPen(QPen(pal["tag_border"], 0.85))
                painter.setBrush(pal["tag_bg"])
                painter.drawRoundedRect(trect, tag_r, tag_r)
                painter.setPen(pal["tag_fg"])
                painter.drawText(trect, Qt.AlignCenter | Qt.TextSingleLine, shown_tag)

        # Hover floating Play circle button
        if hovered:
            _draw_play_circle_button(
                painter,
                play_rect,
                bg=pal["play_bg"],
                fg=pal["play_fg"],
                border=pal["play_border"],
            )

        painter.restore()

        # Crisp 1px cover hairline separating light cover art from light card surfaces
        painter.setPen(QPen(pal["cover_border"], 0.9))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(cover_rect.adjusted(0.45, 0.45, -0.45, -0.45), metrics.cover_radius, metrics.cover_radius)

        # Unclipped 2-line title (safe elision ONLY on line 2, full descender room)
        title_rect = QRectF(metrics.title_rect).translated(card_rect.topLeft())
        painter.setFont(tf)
        painter.setPen(pal["title_fg"])
        line1, line2 = layout_two_line_text(fields["title"], tf, title_rect.width())
        line_step = float(metrics.title_line_spacing)
        if line1:
            r1 = QRectF(title_rect.x(), title_rect.y(), title_rect.width(), line_step + 4.0)
            painter.drawText(r1, Qt.AlignLeft | Qt.AlignTop | Qt.TextSingleLine, line1)
        if line2:
            y2 = title_rect.y() + line_step
            r2 = QRectF(title_rect.x(), y2, title_rect.width(), max(line_step + 4.0, title_rect.bottom() - y2))
            painter.drawText(r2, Qt.AlignLeft | Qt.AlignTop | Qt.TextSingleLine, line2)

        # Unclipped 1-line subtitle with >= 8px bottom breathing margin
        sub_txt = fields["subtitle"]
        if sub_txt:
            sub_rect = QRectF(metrics.subtitle_rect).translated(card_rect.topLeft())
            painter.setFont(sf)
            painter.setPen(pal["sub_fg"])
            elided_sub = QFontMetrics(sf).elidedText(sub_txt, Qt.ElideRight, max(1, int(math.floor(sub_rect.width()))))
            painter.drawText(sub_rect, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, elided_sub)

        if hovered or selected:
            _safe_paint_console_hover(
                painter,
                surface_rect,
                1.0 if hovered else 0.65,
                cursor_pos if hovered else None,
                focused=selected,
                radius=metrics.card_radius,
            )

        painter.restore()

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        item = index.data(self._item_role)
        if item is None:
            item = index.data(Qt.UserRole)
        if item is None:
            item = index.data(Qt.DisplayRole)
        if item is None:
            return
        state = getattr(option, "state", QStyle.State_None)
        hovered = (index.row() == self._hovered_row) or bool(state & QStyle.State_MouseOver)
        selected = bool(state & QStyle.State_Selected)
        play_hov = self._play_hovered and (index.row() == self._hovered_row)
        self.paint_card(
            painter,
            option.rect,
            item,
            font=getattr(option, "font", None),
            hovered=hovered,
            play_hovered=play_hov,
            selected=selected,
            cursor_pos=self._cursor_pos,
            index=index,
        )


class MusicCardListModel(QAbstractListModel):
    """Lightweight QListView model storing FreePlaylistCard objects or standalone dicts."""

    ITEM_ROLE = CARD_ITEM_ROLE
    PIXMAP_ROLE = CARD_PIXMAP_ROLE

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cards: list[Any] = []
        self._pixmaps: dict[str, QPixmap] = {}
        self._id_to_rows: dict[str, list[int]] = {}

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._cards)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._cards)):
            return None
        card = self._cards[index.row()]
        if role in (self.ITEM_ROLE, int(Qt.UserRole)):
            return card
        fields = extract_card_fields(card)
        if role == Qt.DisplayRole:
            return fields["title"]
        if role == self.PIXMAP_ROLE:
            cid = fields["card_id"]
            if cid in self._pixmaps:
                return self._pixmaps[cid]
            curl = fields["cover_url"]
            if curl and curl in self._pixmaps:
                return self._pixmaps[curl]
            return fields["pixmap"]
        return None

    def set_cards(self, cards: Iterable[Any]) -> None:
        self.beginResetModel()
        self._cards = list(cards)
        self._rebuild_index()
        self.endResetModel()

    def cards(self) -> list[Any]:
        return list(self._cards)

    def card_at(self, row: int) -> Any | None:
        if 0 <= row < len(self._cards):
            return self._cards[row]
        return None

    def _rebuild_index(self) -> None:
        idx_map: dict[str, list[int]] = {}
        for row, card in enumerate(self._cards):
            fields = extract_card_fields(card)
            for key in (fields["card_id"], fields["cover_url"]):
                if key:
                    idx_map.setdefault(key, []).append(row)
        self._id_to_rows = idx_map

    def set_card_pixmap(self, card_id: str, pixmap: QPixmap | None) -> bool:
        key = str(card_id or "").strip()
        if not key:
            return False
        if pixmap is None or pixmap.isNull():
            self._pixmaps.pop(key, None)
        else:
            self._pixmaps[key] = pixmap
        rows = self._id_to_rows.get(key, ())
        for row in rows:
            idx = self.index(row, 0)
            self.dataChanged.emit(idx, idx, [self.PIXMAP_ROLE])
        return bool(rows)


class MusicCardGridSection(QFrame):
    """Reusable responsive shelf section supporting auto-height grids and horizontal strips."""

    card_clicked = Signal(object)
    card_play_clicked = Signal(object)
    view_all_clicked = Signal()
    filter_changed = Signal(str)

    def __init__(
        self,
        title: str = "",
        subtitle: str = "",
        *,
        show_view_all: bool = False,
        view_all_text: str = "查看全部",
        filters: Sequence[tuple[str, str]] | None = None,
        layout_mode: str = "grid",
        cover_side: int = DEFAULT_COVER_SIDE,
        cover_cache: Any = None,
        auto_height: bool = True,
        max_rows: int = 0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("musicCardGridSection")
        self.setFrameShape(QFrame.NoFrame)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)

        self._layout_mode = self._normalize_mode(layout_mode)
        self._auto_height = bool(auto_height)
        self._max_rows = max(0, int(max_rows))
        self._pressed_row: int = -1
        self._pressed_play: bool = False
        self._hovered_row: int = -1

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)
        self._root_layout = root

        # Header container (left-aligned to card 0 left inset = col_gap // 2)
        self.header_widget = QWidget(self)
        self.header_widget.setObjectName("musicShelfHeader")
        self.header_widget.setMinimumWidth(0)
        self.header_widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        h_lay = QHBoxLayout(self.header_widget)
        side_inset = COL_GAP // 2
        h_lay.setContentsMargins(side_inset, 0, side_inset, 0)
        h_lay.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        self.title_label = QLabel(str(title or ""), self.header_widget)
        self.title_label.setObjectName("musicShelfTitle")
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        tf = QFont(self.font())
        tf.setPointSizeF(max(12.0, _font_point_size(tf, 9.5) + 2.5))
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_label.setFont(tf)
        self.title_label.setVisible(bool(title))
        title_col.addWidget(self.title_label)

        self.subtitle_label = QLabel(str(subtitle or ""), self.header_widget)
        self.subtitle_label.setObjectName("musicShelfSubtitle")
        self.subtitle_label.setMinimumWidth(0)
        self.subtitle_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        sf = QFont(self.font())
        sf.setPointSizeF(max(8.8, _font_point_size(sf, 9.5) - 0.5))
        self.subtitle_label.setFont(sf)
        self.subtitle_label.setVisible(bool(subtitle))
        title_col.addWidget(self.subtitle_label)

        h_lay.addLayout(title_col, 1)

        self.filter_bar: PillSegment | None = None
        if filters:
            self.filter_bar = PillSegment(list(filters), self.header_widget)
            self.filter_bar.setObjectName("musicShelfFilterBar")
            self.filter_bar.changed.connect(self.filter_changed.emit)
            h_lay.addWidget(self.filter_bar, 0, Qt.AlignVCenter)

        self.strip_prev_btn = QPushButton("", self.header_widget)
        self.strip_prev_btn.setObjectName("musicShelfStripPrev")
        self.strip_prev_btn.setCursor(Qt.PointingHandCursor)
        self.strip_prev_btn.setFixedSize(28, 28)
        self.strip_prev_btn.setToolTip("向左滚动")
        self.strip_prev_btn.clicked.connect(lambda: self._scroll_strip(-1))
        h_lay.addWidget(self.strip_prev_btn, 0, Qt.AlignVCenter)

        self.strip_next_btn = QPushButton("", self.header_widget)
        self.strip_next_btn.setObjectName("musicShelfStripNext")
        self.strip_next_btn.setCursor(Qt.PointingHandCursor)
        self.strip_next_btn.setFixedSize(28, 28)
        self.strip_next_btn.setToolTip("向右滚动")
        self.strip_next_btn.clicked.connect(lambda: self._scroll_strip(1))
        h_lay.addWidget(self.strip_next_btn, 0, Qt.AlignVCenter)

        self.view_all_btn = QPushButton(str(view_all_text or "查看全部"), self.header_widget)
        self.view_all_btn.setObjectName("musicShelfViewAll")
        self.view_all_btn.setCursor(Qt.PointingHandCursor)
        self.view_all_btn.setToolTip("查看全部内容")
        self.view_all_btn.setVisible(bool(show_view_all))
        self.view_all_btn.clicked.connect(self.view_all_clicked.emit)
        h_lay.addWidget(self.view_all_btn, 0, Qt.AlignVCenter)

        root.addWidget(self.header_widget)

        # Card list view
        self.model = MusicCardListModel(self)
        self.delegate = MusicShelfCardDelegate(
            cover_cache=cover_cache,
            cover_side=cover_side,
            item_role=MusicCardListModel.ITEM_ROLE,
            parent=self,
        )
        self.view = QListView(self)
        self.view.setObjectName("musicShelfListView")
        self.view.setProperty("chromeless", True)
        self.view.setModel(self.model)
        self.view.setItemDelegate(self.delegate)
        self.view.setViewMode(QListView.IconMode)
        self.view.setResizeMode(QListView.Adjust)
        self.view.setMovement(QListView.Static)
        self.view.setUniformItemSizes(True)
        self.view.setSpacing(0)
        self.view.setFrameShape(QFrame.NoFrame)
        self.view.setSelectionMode(QListView.SingleSelection)
        self.view.setMouseTracking(True)
        self.view.viewport().setMouseTracking(True)
        self.view.viewport().setAutoFillBackground(False)
        self.view.setViewportMargins(0, 4, 0, 4)
        self.view.viewport().installEventFilter(self)
        self.view.installEventFilter(self)
        self.view.activated.connect(self._on_view_activated)
        self.view.clicked.connect(self._on_view_clicked)
        root.addWidget(self.view)

        self._sync_header_visibility()
        self._sync_layout_metrics()
        self.apply_theme()
        _bind_theme_changed(self, "apply_theme")

    @staticmethod
    def _normalize_mode(mode: str) -> str:
        low = str(mode or "grid").strip().lower()
        return "strip" if low in ("strip", "horizontal", "row") else "grid"

    @property
    def layout_mode(self) -> str:
        return self._layout_mode

    def set_layout_mode(self, mode: str) -> None:
        nxt = self._normalize_mode(mode)
        if nxt != self._layout_mode:
            self._layout_mode = nxt
            self._sync_header_visibility()
            self._sync_layout_metrics()

    def set_header(self, title: str, subtitle: str = "") -> None:
        t = str(title or "").strip()
        s = str(subtitle or "").strip()
        self.title_label.setText(t)
        self.title_label.setVisible(bool(t))
        self.subtitle_label.setText(s)
        self.subtitle_label.setVisible(bool(s))
        self._sync_header_visibility()

    def set_cover_side(self, cover_side: int) -> None:
        self.delegate.set_cover_side(cover_side)
        self._sync_layout_metrics()
        self.view.doItemsLayout()
        self.view.viewport().update()

    def current_metrics(self) -> CardLayoutMetrics:
        return self.delegate.metrics_for_font(self.view.font())

    def set_cards(self, cards: Iterable[Any]) -> None:
        self._hovered_row = -1
        self._pressed_row = -1
        self._pressed_play = False
        self.delegate.set_hover_state(-1, None, play_hovered=False)
        self.model.set_cards(cards)
        self._sync_layout_metrics()
        self.view.doItemsLayout()
        self.view.viewport().update()

    def cards(self) -> list[Any]:
        return self.model.cards()

    def set_card_pixmap(self, card_id: str, pixmap: QPixmap | None) -> bool:
        self.delegate.set_card_pixmap(card_id, pixmap)
        matched = self.model.set_card_pixmap(card_id, pixmap)
        self.view.viewport().update()
        return matched

    def _sync_header_visibility(self) -> None:
        is_strip = self._layout_mode == "strip"
        self.strip_prev_btn.setVisible(is_strip)
        self.strip_next_btn.setVisible(is_strip)
        has_header = (
            bool(self.title_label.text().strip())
            or bool(self.subtitle_label.text().strip())
            or self.filter_bar is not None
            or not self.view_all_btn.isHidden()
            or is_strip
        )
        self.header_widget.setVisible(has_header)

    def _scroll_strip(self, direction: int) -> None:
        sb = self.view.horizontalScrollBar()
        if sb is None:
            return
        m = self.current_metrics()
        step = max(m.card_w + m.col_gap, 160)
        sb.setValue(sb.value() + int(direction) * step)

    def _sync_layout_metrics(self) -> None:
        m = self.current_metrics()
        self.title_label.setMinimumHeight(QFontMetrics(self.title_label.font()).height() + 2)
        self.subtitle_label.setMinimumHeight(QFontMetrics(self.subtitle_label.font()).height() + 2)
        btn_fm = QFontMetrics(self.view_all_btn.font())
        self.view_all_btn.setMinimumHeight(max(28, btn_fm.height() + 10))
        cell_w = m.card_w + m.col_gap
        if self._layout_mode == "strip":
            self.view.setWrapping(False)
            self.view.setFlow(QListView.LeftToRight)
            self.view.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            self.view.setGridSize(QSize(cell_w, m.card_h + 8))
            self.view.setFixedHeight(m.card_h + 20)
            self.view.updateGeometry()
            self.updateGeometry()
            return

        self.view.setWrapping(True)
        self.view.setFlow(QListView.LeftToRight)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.view.setVerticalScrollBarPolicy(
            Qt.ScrollBarAlwaysOff if self._auto_height else Qt.ScrollBarAsNeeded
        )
        self.view.setGridSize(QSize(cell_w, m.card_h + m.row_gap))

        if not self._auto_height:
            self.view.setMinimumHeight(m.card_h + 16)
            self.view.setMaximumHeight(16777215)
            self.view.updateGeometry()
            self.updateGeometry()
            return

        count = self.model.rowCount()
        if count <= 0:
            self.view.setFixedHeight(0)
            self.view.updateGeometry()
            self.updateGeometry()
            return

        vp_w = self.view.viewport().width()
        if vp_w >= cell_w:
            avail_w = vp_w
        elif self.width() >= cell_w:
            avail_w = self.width()
        else:
            avail_w = max(cell_w, min(count, 4) * cell_w)
        cols = max(1, avail_w // cell_w)
        rows = int(math.ceil(count / float(cols)))
        if self._max_rows > 0:
            rows = min(rows, self._max_rows)
        target_h = rows * (m.card_h + m.row_gap) - m.row_gap + 16
        self.view.setFixedHeight(max(m.card_h + 16, target_h))
        self.view.updateGeometry()
        self.updateGeometry()

    def apply_theme(self, theme_name: str = "") -> None:
        """Apply token-driven QSS with zero hardcoded hex colors and >= 4.5:1 contrast."""
        explicit = str(theme_name or "").strip()
        tname = resolve_studio_theme(explicit) if explicit else studio_theme.name
        tok = resolved_tokens(tname, studio_theme.accent_key)
        self.delegate.set_theme_name(tname if explicit else None)

        bg = tok["bg"]
        card2 = tok["card2"]
        hover = tok["hover"]
        border = tok["border"]
        border_strong = tok["border_strong"]

        title_fg = ensure_wcag_contrast(tok["text"], bg, min_ratio=4.5)
        sub_fg = ensure_wcag_contrast(tok["muted"], bg, min_ratio=4.5)
        btn_fg = ensure_wcag_contrast(tok["text"], (card2, hover), min_ratio=4.5)

        self.setStyleSheet(
            "QFrame#musicCardGridSection { background: transparent; border: none; }"
        )
        self.title_label.setStyleSheet(
            f"QLabel#musicShelfTitle {{ color: {title_fg}; background: transparent; border: none; }}"
        )
        self.subtitle_label.setStyleSheet(
            f"QLabel#musicShelfSubtitle {{ color: {sub_fg}; background: transparent; border: none; }}"
        )

        pill_btn_qss = (
            f"QPushButton {{ background: {card2}; color: {btn_fg}; "
            f"border: 1px solid {border}; border-radius: 13px; padding: 4px 12px; }}\n"
            f"QPushButton:hover {{ background: {hover}; border-color: {border_strong}; }}"
        )
        self.view_all_btn.setStyleSheet(pill_btn_qss)

        nav_btn_qss = (
            f"QPushButton {{ background: {card2}; color: {btn_fg}; "
            f"border: 1px solid {border}; border-radius: 14px; padding: 0px; }}\n"
            f"QPushButton:hover {{ background: {hover}; border-color: {border_strong}; }}"
        )
        self.strip_prev_btn.setStyleSheet(nav_btn_qss)
        self.strip_next_btn.setStyleSheet(nav_btn_qss)
        self.strip_prev_btn.setIcon(studio_theme.icon("chevron_left", color_override=btn_fg, size=14))
        self.strip_next_btn.setIcon(studio_theme.icon("chevron_right", color_override=btn_fg, size=14))

        sb_qss = _section_kit.build_thin_scrollbar_qss(tok, scope="QListView#musicShelfListView")
        self.view.setStyleSheet(
            "QListView#musicShelfListView { background: transparent; border: none; outline: none; }\n"
            "QListView#musicShelfListView::item { background: transparent; border: none; }\n"
            "QListView#musicShelfListView::item:selected { background: transparent; }\n"
            + sb_qss
        )
        self.view.viewport().update()

    def _update_row_rect(self, row: int) -> None:
        if 0 <= row < self.model.rowCount():
            r = self.view.visualRect(self.model.index(row, 0))
            if r.isValid():
                self.view.viewport().update(r.adjusted(-4, -4, 4, 4))

    def _on_view_activated(self, index: QModelIndex) -> None:
        card = self.model.card_at(index.row())
        if card is not None:
            self.card_clicked.emit(card)

    def _on_view_clicked(self, index: QModelIndex) -> None:
        card = self.model.card_at(index.row())
        if card is not None:
            self.card_clicked.emit(card)

    def _point_from_event(self, event: QEvent) -> QPoint:
        pos_fn = getattr(event, "position", None)
        if callable(pos_fn):
            pt_f = pos_fn()
            return QPoint(int(round(pt_f.x())), int(round(pt_f.y())))
        return event.pos()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        etype = event.type()
        if obj is self.view.viewport():
            if etype == QEvent.MouseMove:
                pos = self._point_from_event(event)
                idx = self.view.indexAt(pos)
                prev_row = self._hovered_row
                if idx.isValid():
                    item_rect = self.view.visualRect(idx)
                    play_rect = self.delegate.play_hit_rect(item_rect, font=self.view.font())
                    play_hov = play_rect.contains(QPointF(pos))
                    self._hovered_row = idx.row()
                    self.delegate.set_hover_state(idx.row(), QPointF(pos), play_hovered=play_hov)
                    self.view.viewport().setCursor(Qt.PointingHandCursor)
                else:
                    self._hovered_row = -1
                    self.delegate.set_hover_state(-1, None, play_hovered=False)
                    self.view.viewport().setCursor(Qt.ArrowCursor)
                if prev_row != self._hovered_row:
                    self._update_row_rect(prev_row)
                self._update_row_rect(self._hovered_row)
                return False

            if etype == QEvent.Leave:
                prev_row = self._hovered_row
                self._hovered_row = -1
                self.delegate.set_hover_state(-1, None, play_hovered=False)
                self.view.viewport().setCursor(Qt.ArrowCursor)
                self._update_row_rect(prev_row)
                return False

            if etype == QEvent.MouseButtonPress and getattr(event, "button", lambda: None)() == Qt.LeftButton:
                pos = self._point_from_event(event)
                idx = self.view.indexAt(pos)
                if idx.isValid():
                    item_rect = self.view.visualRect(idx)
                    play_rect = self.delegate.play_hit_rect(item_rect, font=self.view.font())
                    self._pressed_row = idx.row()
                    self._pressed_play = play_rect.contains(QPointF(pos))
                    self.view.setCurrentIndex(idx)
                    self.view.setFocus()
                    return True
                self._pressed_row = -1
                self._pressed_play = False
                return False

            if etype == QEvent.MouseButtonRelease and getattr(event, "button", lambda: None)() == Qt.LeftButton:
                pos = self._point_from_event(event)
                idx = self.view.indexAt(pos)
                pressed_row = self._pressed_row
                pressed_play = self._pressed_play
                self._pressed_row = -1
                self._pressed_play = False
                if idx.isValid() and idx.row() == pressed_row:
                    card = self.model.card_at(idx.row())
                    if card is not None:
                        item_rect = self.view.visualRect(idx)
                        play_rect = self.delegate.play_hit_rect(item_rect, font=self.view.font())
                        if pressed_play and play_rect.contains(QPointF(pos)):
                            self.card_play_clicked.emit(card)
                        else:
                            self.card_clicked.emit(card)
                        return True
                return False

        if obj is self.view and etype in (QEvent.Resize, QEvent.FontChange):
            self._sync_layout_metrics()
        return super().eventFilter(obj, event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_layout_metrics()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_layout_metrics()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            self._sync_layout_metrics()


__all__ = [
    "BADGE_MIN_H",
    "BADGE_PAD_X",
    "CARD_ITEM_ROLE",
    "CARD_PIXMAP_ROLE",
    "COL_GAP",
    "DEFAULT_COVER_SIDE",
    "ROW_GAP",
    "CardLayoutMetrics",
    "MusicCardGridSection",
    "MusicCardListModel",
    "MusicShelfCardDelegate",
    "card_surface_palette",
    "compute_card_metrics",
    "extract_card_fields",
    "layout_two_line_text",
    "resolve_card_fonts",
]

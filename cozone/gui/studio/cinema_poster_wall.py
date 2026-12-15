"""Virtualized 60fps Cinema Poster Wall model, HiDPI pre-scaled cache & custom card painter."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import re
import struct
import tempfile
import threading
import time

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QPersistentModelIndex,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
    QRegion,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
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

from ...core.cinema_metadata import resolve_rating_badge
from ...core.cinema_models import CinemaItem, detect_quality_badge
from .theme import ACCENT_PRESETS, DARK_THEMES, TOKENS, mono_font, resolved_tokens, studio_theme
from .widgets import _bind_theme_changed

try:
    from .motion import (
        bind_frame_clock as _bind_frame_clock,
        motion_enabled as _motion_enabled,
        paint_console_hover as _motion_paint_console_hover,
        window_frame_clock as _window_frame_clock,
    )
except Exception:
    _motion_paint_console_hover = None
    _bind_frame_clock = None
    _motion_enabled = None
    _window_frame_clock = None


try:
    from .theme import (
        ensure_wcag_contrast as _theme_ensure_wcag_contrast,
        relative_luminance as _theme_relative_luminance,
        wcag_contrast_ratio as _theme_wcag_contrast_ratio,
    )
except ImportError:
    _theme_relative_luminance = None
    _theme_wcag_contrast_ratio = None
    _theme_ensure_wcag_contrast = None


def _alpha_composite(fg: QColor, bg: QColor) -> QColor:
    a = max(0.0, min(1.0, fg.alpha() / 255.0))
    return QColor(
        int(round(fg.red() * a + bg.red() * (1.0 - a))),
        int(round(fg.green() * a + bg.green() * (1.0 - a))),
        int(round(fg.blue() * a + bg.blue() * (1.0 - a))),
        255,
    )


def _relative_luminance(col: QColor | str) -> float:
    if _theme_relative_luminance is not None:
        return float(_theme_relative_luminance(col))
    c = col if isinstance(col, QColor) else QColor(col)
    rgb = (c.red(), c.green(), c.blue())
    lin = tuple(
        v / 12.92 if (v := max(0, min(255, int(ch))) / 255.0) <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
        for ch in rgb
    )
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _wcag_contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    c_fg = fg if isinstance(fg, QColor) else QColor(fg)
    c_bg = bg if isinstance(bg, QColor) else QColor(bg)
    eff_bg = c_bg if c_bg.alpha() == 255 else _alpha_composite(c_bg, QColor(255, 255, 255))
    eff_fg = c_fg if c_fg.alpha() == 255 else _alpha_composite(c_fg, eff_bg)
    if _theme_wcag_contrast_ratio is not None:
        return float(_theme_wcag_contrast_ratio(eff_fg, eff_bg))
    l1, l2 = _relative_luminance(eff_fg), _relative_luminance(eff_bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_wcag_contrast(
    fg: QColor | str,
    backgrounds: tuple[QColor, ...] | QColor | str,
    *,
    min_ratio: float = 4.5,
) -> QColor:
    """Guarantee ``fg`` achieves >= ``min_ratio`` WCAG contrast against every background in ``backgrounds``."""
    base = QColor(fg)
    base.setAlpha(255)
    raw_bgs = backgrounds if isinstance(backgrounds, tuple) else (backgrounds,)
    bgs = tuple(b if isinstance(b, QColor) else QColor(b) for b in raw_bgs) if raw_bgs else (QColor(0, 0, 0),)
    if _theme_ensure_wcag_contrast is not None:
        res = _theme_ensure_wcag_contrast(base, bgs, min_ratio=min_ratio)
        cand = res if isinstance(res, QColor) else QColor(res)
        if cand.isValid() and min(_wcag_contrast_ratio(cand, b) for b in bgs) >= min_ratio:
            return cand
    if min(_wcag_contrast_ratio(base, b) for b in bgs) >= min_ratio:
        return base
    avg_lum = sum(
        _relative_luminance(b if b.alpha() == 255 else _alpha_composite(b, QColor(255, 255, 255)))
        for b in bgs
    ) / len(bgs)
    target = QColor(9, 9, 11) if avg_lum >= 0.35 else QColor(245, 245, 247)
    for step in range(1, 21):
        t = step / 20.0
        cand = QColor(
            int(round(base.red() * (1.0 - t) + target.red() * t)),
            int(round(base.green() * (1.0 - t) + target.green() * t)),
            int(round(base.blue() * (1.0 - t) + target.blue() * t)),
            255,
        )
        if min(_wcag_contrast_ratio(cand, b) for b in bgs) >= min_ratio:
            return cand
    return target


def _with_alpha(col: QColor, alpha: int) -> QColor:
    out = QColor(col)
    out.setAlpha(max(0, min(255, int(alpha))))
    return out


def _qss_rgba(col: QColor) -> str:
    return f"rgba({col.red()}, {col.green()}, {col.blue()}, {col.alpha()})"


def resolve_poster_wall_palette(theme_name: str | None = None) -> dict[str, QColor]:
    """Build a token-driven palette for poster cards & hero banner with WCAG >= 4.5:1 contrast guarantees."""
    th = str(theme_name or studio_theme.name or "obsidian")
    if th not in TOKENS:
        th = "obsidian"
    is_dark = th in DARK_THEMES
    toks = resolved_tokens(th, studio_theme.accent_key if th == studio_theme.name else "cobalt")
    dark_stage = TOKENS["obsidian"]

    bg = QColor(toks["bg"])
    surface = QColor(toks["surface"])
    card = QColor(toks["card"])
    card2 = QColor(toks["card2"])
    border = QColor(toks["border"])
    border_strong = QColor(toks["border_strong"])
    text = QColor(toks["text"])
    muted = QColor(toks["muted"])
    accent = QColor(toks["accent"])
    accent_fg = QColor(toks["accent_fg"])
    console_rim = QColor(toks["console_rim"])

    worst_poster_bgs = (QColor(0, 0, 0), QColor(255, 255, 255), bg, card2)
    title_fg = _ensure_wcag_contrast(text, (bg, surface, card))
    subtitle_fg = _ensure_wcag_contrast(muted, (bg, surface, card))
    placeholder_fg = _ensure_wcag_contrast(muted, (card2, surface))

    def _pill_fg(fg_col: QColor, pill_bg: QColor) -> QColor:
        return _ensure_wcag_contrast(fg_col, tuple(_alpha_composite(pill_bg, wb) for wb in worst_poster_bgs))

    if is_dark:
        pill_base = surface
        badge_bg = _with_alpha(pill_base, 232)
        badge_fg = _pill_fg(text, badge_bg)
        badge_border = _with_alpha(console_rim, 44)

        rating_bg = _with_alpha(pill_base, 236)
        rating_fg = _pill_fg(text, rating_bg)
        rating_bg_high = _with_alpha(pill_base, 238)
        amber_dark = QColor(ACCENT_PRESETS["amber"]["dark"]["accent"])
        rating_fg_high = _pill_fg(amber_dark, rating_bg_high)

        tag_bg = _with_alpha(pill_base, 228)
        tag_fg = _pill_fg(text, tag_bg)
        tag_border = _with_alpha(console_rim, 36)

        scrim_top = _with_alpha(bg, 0)
        scrim_bot = _with_alpha(bg, 220)
        hover_scrim = _with_alpha(bg, 76)
        play_fill = _with_alpha(surface, 222)
        play_ring = _with_alpha(console_rim, 185)
        play_glyph = _ensure_wcag_contrast(text, (_alpha_composite(play_fill, QColor(255, 255, 255)), play_fill))
        sheen_hi = console_rim
        sheen_mid = text
    else:
        pill_base = card
        badge_bg = _with_alpha(pill_base, 240)
        badge_fg = _pill_fg(text, badge_bg)
        badge_border = _with_alpha(border_strong, 210)

        rating_bg = _with_alpha(pill_base, 242)
        rating_fg = _pill_fg(text, rating_bg)

        warn_surface = QColor(toks["warn_bg"])
        rating_bg_high = _with_alpha(warn_surface, 244)
        amber_light = QColor(ACCENT_PRESETS["amber"]["light"]["accent_pressed"])
        rating_fg_high = _pill_fg(amber_light, rating_bg_high)

        tag_bg = _with_alpha(pill_base, 238)
        tag_fg = _pill_fg(text, tag_bg)
        tag_border = _with_alpha(border_strong, 195)

        scrim_top = _with_alpha(text, 0)
        scrim_bot = _with_alpha(text, 118)
        hover_scrim = _with_alpha(text, 44)
        play_fill = _with_alpha(card, 238)
        play_ring = _with_alpha(border_strong, 225)
        play_glyph = _ensure_wcag_contrast(text, (_alpha_composite(play_fill, QColor(0, 0, 0)), play_fill))
        sheen_hi = console_rim
        sheen_mid = border_strong

    watchlist_bg = _with_alpha(accent, 242)
    watchlist_fg = _pill_fg(accent_fg, watchlist_bg)

    resume_bg = _with_alpha(pill_base, 242 if is_dark else 248)
    resume_fg = _pill_fg(text, resume_bg)
    resume_border = badge_border

    progress_track_bg = QColor(18, 18, 22, 226)
    progress_fill = _pill_fg(QColor(248, 250, 252), progress_track_bg)

    # Panoramic Hero Stage keeps its dark cinema theater canvas across themes so editorial text & artwork pop.
    hero_bg = QColor(toks["surface0"] if is_dark else dark_stage["surface0"])
    hero_title_fg = _ensure_wcag_contrast(QColor(toks["text"] if is_dark else dark_stage["text"]), (hero_bg,))
    hero_desc_fg = _ensure_wcag_contrast(
        QColor(toks["muted"] if is_dark else dark_stage["accent_pressed"]),
        (hero_bg,),
    )
    hero_eyebrow_raw = QColor(toks["accent"] if is_dark else dark_stage["accent"])
    hero_eyebrow_fg = _ensure_wcag_contrast(hero_eyebrow_raw, (hero_bg,))
    hero_play_bg = QColor(dark_stage["accent_hover"])
    hero_play_fg = _ensure_wcag_contrast(QColor(dark_stage["accent_fg"]), (hero_play_bg,))
    hero_play_hover = QColor(dark_stage["ok"])
    hero_play_pressed = QColor(dark_stage["accent_pressed"])
    hero_wl_bg = _with_alpha(QColor(dark_stage["card2"]), 205)
    hero_wl_hover = _with_alpha(QColor(dark_stage["accent_hover"]), 36)
    hero_wl_fg = _ensure_wcag_contrast(QColor(dark_stage["text"]), (_alpha_composite(hero_wl_bg, hero_bg), hero_bg))
    hero_wl_border = _with_alpha(QColor(dark_stage["accent_hover"]), 64)
    hero_nav_bg = _with_alpha(QColor(dark_stage["card"]), 212)
    hero_nav_fg = _ensure_wcag_contrast(QColor(dark_stage["ok"]), (_alpha_composite(hero_nav_bg, hero_bg), hero_bg))
    hero_nav_border = _with_alpha(QColor(dark_stage["accent_hover"]), 54)
    hero_spot = QColor(dark_stage["accent_hover"])
    hero_dot_inactive = _with_alpha(QColor(dark_stage["accent_hover"]), 72)

    return {
        "bg": bg,
        "surface": surface,
        "card": card,
        "card2": card2,
        "border": border,
        "border_strong": border_strong,
        "console_rim": console_rim,
        "title_fg": title_fg,
        "subtitle_fg": subtitle_fg,
        "placeholder_fg": placeholder_fg,
        "badge_bg": badge_bg,
        "badge_fg": badge_fg,
        "badge_border": badge_border,
        "rating_bg": rating_bg,
        "rating_fg": rating_fg,
        "rating_bg_high": rating_bg_high,
        "rating_fg_high": rating_fg_high,
        "watchlist_bg": watchlist_bg,
        "watchlist_fg": watchlist_fg,
        "resume_bg": resume_bg,
        "resume_fg": resume_fg,
        "resume_border": resume_border,
        "progress_track_bg": progress_track_bg,
        "progress_fill": progress_fill,
        "tag_bg": tag_bg,
        "tag_fg": tag_fg,
        "tag_border": tag_border,
        "scrim_top": scrim_top,
        "scrim_bot": scrim_bot,
        "hover_scrim": hover_scrim,
        "play_fill": play_fill,
        "play_ring": play_ring,
        "play_glyph": play_glyph,
        "sheen_hi": sheen_hi,
        "sheen_mid": sheen_mid,
        "hero_bg": hero_bg,
        "hero_title_fg": hero_title_fg,
        "hero_desc_fg": hero_desc_fg,
        "hero_eyebrow_fg": hero_eyebrow_fg,
        "hero_play_bg": hero_play_bg,
        "hero_play_fg": hero_play_fg,
        "hero_play_hover": hero_play_hover,
        "hero_play_pressed": hero_play_pressed,
        "hero_wl_bg": hero_wl_bg,
        "hero_wl_hover": hero_wl_hover,
        "hero_wl_fg": hero_wl_fg,
        "hero_wl_border": hero_wl_border,
        "hero_nav_bg": hero_nav_bg,
        "hero_nav_fg": hero_nav_fg,
        "hero_nav_border": hero_nav_border,
        "hero_spot": hero_spot,
        "hero_dot_inactive": hero_dot_inactive,
    }


def _is_valid_png_bytes(data: bytes) -> bool:
    if len(data) < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    if data[12:16] != b"IHDR":
        return False
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    if ihdr_len < 13 or 8 + 12 + ihdr_len > len(data):
        return False
    width, height = struct.unpack(">II", data[16:24])
    if not (1 <= width <= 32768 and 1 <= height <= 32768):
        return False
    pos = 8
    saw_iend = False
    while pos + 12 <= len(data):
        clen = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        next_pos = pos + 12 + clen
        if next_pos > len(data):
            return False
        if ctype == b"IEND":
            saw_iend = True
            break
        pos = next_pos
    return saw_iend


def _is_valid_jpeg_bytes(data: bytes) -> bool:
    if len(data) < 16 or not data.startswith(b"\xff\xd8\xff"):
        return False
    if not (0xC0 <= data[3] <= 0xFE):
        return False
    trimmed = data.rstrip(b"\x00 \t\r\n")
    return len(trimmed) >= 16 and trimmed.endswith(b"\xff\xd9")


def _is_valid_gif_bytes(data: bytes) -> bool:
    if len(data) < 14 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return False
    width, height = struct.unpack("<HH", data[6:10])
    if width == 0 or height == 0:
        return False
    trimmed = data.rstrip(b"\x00")
    return len(trimmed) >= 14 and trimmed.endswith(b"\x3b")


def _is_valid_webp_bytes(data: bytes) -> bool:
    if len(data) < 20 or not data.startswith(b"RIFF") or data[8:12] != b"WEBP":
        return False
    riff_size = struct.unpack("<I", data[4:8])[0]
    if riff_size < 12 or len(data) < riff_size + 8:
        return False
    return data[12:16] in (b"VP8 ", b"VP8L", b"VP8X")


def _is_valid_bmp_bytes(data: bytes) -> bool:
    if len(data) < 26 or not data.startswith(b"BM"):
        return False
    bf_size = struct.unpack("<I", data[2:6])[0]
    if bf_size < 26 or len(data) < bf_size:
        return False
    dib_size = struct.unpack("<I", data[14:18])[0]
    if dib_size >= 40 and len(data) >= 26:
        width, height = struct.unpack("<ii", data[18:26])
        return width != 0 and height != 0
    return True


def _is_valid_isobmff_image_bytes(data: bytes) -> bool:
    if len(data) < 24 or data[4:8] != b"ftyp":
        return False
    box_size = struct.unpack(">I", data[0:4])[0]
    if box_size < 16 or box_size > len(data):
        return False
    brands_blob = data[8:box_size]
    valid_brands = (b"avif", b"avis", b"mif1", b"msf1", b"heic", b"heix")
    if not any(b in brands_blob for b in valid_brands):
        return False
    return b"mdat" in data[box_size:]


def is_valid_cover_image_bytes(raw_bytes: bytes) -> bool:
    """Validate magic bytes, structural headers & completeness so HTML errors or truncated payloads never cache."""
    if not raw_bytes or not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        return False
    data = bytes(raw_bytes)
    if len(data) < 12:
        return False
    head_stripped = data[:64].lstrip(b" \t\r\n\xef\xbb\xbf")
    if not head_stripped or head_stripped[:1] in (b"<", b"{", b"["):
        return False
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return _is_valid_png_bytes(data)
    if data.startswith(b"\xff\xd8\xff"):
        return _is_valid_jpeg_bytes(data)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return _is_valid_gif_bytes(data)
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return _is_valid_webp_bytes(data)
    if data.startswith(b"BM"):
        return _is_valid_bmp_bytes(data)
    if data[4:8] == b"ftyp":
        return _is_valid_isobmff_image_bytes(data)
    return False


def _paint_console_hover(
    painter: QPainter,
    rect: QRectF,
    hover_t: float,
    cursor_pos: QPointF | None = None,
    *,
    pressed: bool = False,
    focused: bool = False,
    radius: float = 12.0,
) -> None:
    """Delegate to motion.paint_console_hover when available, else render matching 1.5px specular rim + 6% sheen."""
    fn = _motion_paint_console_hover
    if fn is None:
        try:
            from . import motion as _motion_mod
            fn = getattr(_motion_mod, "paint_console_hover", None)
        except Exception:
            fn = None
    if callable(fn):
        try:
            fn(painter, rect, hover_t, cursor_pos, pressed=pressed, focused=focused, radius=radius)
            return
        except Exception:
            pass

    t = max(0.0, min(1.0, float(hover_t)))
    if t <= 0.01 and not focused:
        return
    painter.save()
    painter.setRenderHints(
        QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
        True,
    )
    path = QPainterPath()
    path.addRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

    # 6% alpha cursor-tracking radial spotlight sheen inside card
    pal = resolve_poster_wall_palette()
    if t > 0.01:
        painter.save()
        painter.setClipPath(path)
        cx = cursor_pos.x() if cursor_pos is not None else rect.center().x()
        cy = cursor_pos.y() if cursor_pos is not None else (rect.top() + rect.height() * 0.28)
        rad = max(rect.width(), rect.height()) * 0.72
        rg = QRadialGradient(QPointF(cx, cy), rad)
        rg.setColorAt(0.0, _with_alpha(pal["sheen_hi"], int(round(16 * t))))
        rg.setColorAt(0.55, _with_alpha(pal["sheen_mid"], int(round(10 * t))))
        rg.setColorAt(1.0, _with_alpha(pal["sheen_hi"], 0))
        painter.fillRect(rect, rg)
        painter.restore()

    # 1.0px crisp specular rim using neutral Studio console_rim token
    rim_base = studio_theme.color("console_rim")
    rim_grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    rim_top = QColor(rim_base)
    rim_top.setAlpha(int(round(88 * max(t, 0.6 if focused else 0.0))))
    rim_mid = QColor(rim_base)
    rim_mid.setAlpha(int(round(46 * max(t, 0.75 if focused else 0.0))))
    rim_bot = QColor(rim_base)
    rim_bot.setAlpha(int(round(20 * t)))
    rim_grad.setColorAt(0.0, rim_top)
    rim_grad.setColorAt(0.5, rim_mid)
    rim_grad.setColorAt(1.0, rim_bot)
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(rim_grad, 1.0))
    painter.drawPath(path)

    if focused:
        focus_col = QColor(rim_base)
        focus_col.setAlpha(225 if studio_theme.is_dark else 210)
        painter.setPen(QPen(focus_col, 2.0))
        painter.drawPath(path)
    painter.restore()

_POSTER_H = 232
_CARD_W = 180
_CARD_H = 294
_POSTER_DRAW_W = _CARD_W - 12
_POSTER_DRAW_H = _POSTER_H
_MAX_POSTER_DISK_BYTES = 150 * 1024 * 1024


def format_poster_route_badge(it: CinemaItem) -> str:
    """Format the top-left poster card route-count & quality corner badge (e.g. ``6条线路`` or ``4K · 6条线路``)."""
    if it.playable and it.routes:
        route_cnt = len(it.routes)
        route_txt = f"{route_cnt}条线路"
        best_rank = -1
        best_q = ""
        for rt in it.routes:
            q_cand = str(rt.quality or "").strip()
            if not q_cand:
                continue
            q_rank, q_norm = detect_quality_badge(q_cand)
            lbl = q_norm or q_cand
            if q_rank > best_rank:
                best_rank = q_rank
                best_q = lbl
        if best_q:
            return f"{best_q} · {route_txt}"
        return route_txt
    return (it.category or it.remarks or "影视")[:10]


def _norm_badge_token(text: str) -> str:
    return "".join(str(text or "").strip().lower().split())


def format_poster_bottom_tag(it: CinemaItem, top_badge_txt: str | None = None) -> str:
    """Format the bottom-right poster corner pill without repeating ``top_badge_txt`` (e.g. duplicate ``电影``)."""
    top_raw = format_poster_route_badge(it) if top_badge_txt is None else str(top_badge_txt or "")
    top_norm = _norm_badge_token(top_raw)
    top_parts = {
        tok
        for seg in re.split(r"[·/|]+", top_raw)
        if (tok := _norm_badge_token(seg))
    }
    _, top_qual = detect_quality_badge(top_raw)
    top_qual_norm = _norm_badge_token(top_qual)

    def _overlaps_top(val: str) -> bool:
        vn = _norm_badge_token(val)
        if not vn:
            return True
        if not top_norm:
            return False
        if vn == top_norm or vn in top_parts or vn in top_norm:
            return True
        if len(top_norm) >= 8 and vn.startswith(top_norm):
            return True
        return False

    year = str(getattr(it, "year", "") or "").strip()
    category = str(getattr(it, "category", "") or "").strip()
    remarks = str(getattr(it, "remarks", "") or "").strip()
    area_raw = str(getattr(it, "area", "") or "").strip()
    area = re.split(r"[/,，、|]+", area_raw, maxsplit=1)[0].strip() if area_raw else ""
    _, qual = detect_quality_badge(remarks)
    if top_qual_norm and _norm_badge_token(qual) == top_qual_norm:
        qual = ""

    cat_overlaps = bool(category) and _overlaps_top(category)

    parts: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        clean = str(val or "").strip()
        if not clean or len(parts) >= 2 or _overlaps_top(clean):
            return
        norm = _norm_badge_token(clean)
        if not norm or norm in seen:
            return
        seen.add(norm)
        parts.append(clean)

    if year:
        _add(year)
    if category and not cat_overlaps:
        _add(category)
    else:
        for alt in (qual, area):
            _add(alt)

    if not parts:
        for fallback in (qual, area):
            _add(fallback)

    tag_txt = " · ".join(parts)[:14].strip(" ·")
    if not tag_txt or _overlaps_top(tag_txt):
        return ""
    return tag_txt


def format_resume_badge(episode_name: str, position_ms: int, duration_ms: int) -> tuple[str, int]:
    """Format resume progress text & clamped percentage (e.g. ``('第03集 · 已看 64%', 64)``)."""
    pos = max(0, int(position_ms or 0))
    dur = max(0, int(duration_ms or 0))
    if pos <= 0 and dur <= 0:
        return "", 0
    if dur > 0 and pos > 0:
        pct = max(1, min(100, int(round(pos * 100.0 / dur))))
    elif pos > 0:
        pct = 1
    else:
        return "", 0
    ep = str(episode_name or "").strip()
    if ep:
        return f"{ep} · 已看 {pct}%", pct
    return f"已看 {pct}%", pct


def merge_poster_card_item(existing: CinemaItem, incoming: CinemaItem) -> tuple[CinemaItem, bool]:
    """Merge newly streamed routes & metadata into an existing poster card item without resetting identity."""
    seen_urls = {ep.url for r in existing.routes for ep in r.episodes if ep.url}
    seen_route_keys = {(r.source_id, r.name) for r in existing.routes}
    extra_routes = []
    for rt in incoming.routes:
        if not rt.episodes:
            continue
        has_new_url = any(ep.url and ep.url not in seen_urls for ep in rt.episodes)
        is_new_source_route = (rt.source_id, rt.name) not in seen_route_keys and has_new_url
        if has_new_url or is_new_source_route:
            extra_routes.append(rt)
            for ep in rt.episodes:
                if ep.url:
                    seen_urls.add(ep.url)
            seen_route_keys.add((rt.source_id, rt.name))

    all_routes = existing.routes + tuple(extra_routes)
    dl_links = tuple(dict.fromkeys((*existing.download_links, *incoming.download_links)))
    new_poster = existing.poster_url or incoming.poster_url
    new_year = existing.year or incoming.year
    new_area = existing.area or incoming.area
    new_cat = existing.category or incoming.category
    new_remarks = existing.remarks or incoming.remarks
    new_actor = existing.actor or incoming.actor
    new_director = existing.director or incoming.director
    new_summary = existing.summary if len(existing.summary) >= len(incoming.summary) else incoming.summary
    new_detail = existing.detail_url or incoming.detail_url

    changed = bool(
        extra_routes
        or len(dl_links) != len(existing.download_links)
        or new_poster != existing.poster_url
        or new_year != existing.year
        or new_area != existing.area
        or new_cat != existing.category
        or new_remarks != existing.remarks
        or new_summary != existing.summary
        or new_detail != existing.detail_url
    )
    if not changed:
        return existing, False
    return (
        replace(
            existing,
            poster_url=new_poster,
            year=new_year,
            area=new_area,
            category=new_cat,
            remarks=new_remarks,
            actor=new_actor,
            director=new_director,
            summary=new_summary,
            detail_url=new_detail,
            routes=all_routes,
            download_links=dl_links,
        ),
        True,
    )


def _fmt_relative_time(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    diff = max(0.0, time.time() - float(ts))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{int(diff // 60)} 分钟前"
    if diff < 86400:
        return f"{int(diff // 3600)} 小时前"
    days = int(diff // 86400)
    return "昨天" if days == 1 else f"{days} 天前"


def _scale_crop_qimage(img: QImage, target_w: int, target_h: int) -> QImage:
    """Center-crop and smoothly scale a QImage off the UI thread so paint() is a zero-cost blit."""
    if img.isNull() or target_w <= 0 or target_h <= 0:
        return img
    scaled = img.scaled(target_w, target_h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    sx = max(0, (scaled.width() - target_w) // 2)
    sy = max(0, (scaled.height() - target_h) // 2)
    return scaled.copy(sx, sy, min(target_w, scaled.width()), min(target_h, scaled.height()))


class _PosterCache:
    """Bounded in-memory + worker-safe disk LRU cache with pre-scaled HiDPI pixmaps & 10-min negative failure cache."""

    def __init__(self, disk_dir: Path | None = None, max_items: int = 240):
        self._max = max_items
        self._disk = disk_dir
        self._data: OrderedDict[str, QPixmap] = OrderedDict()
        self._mem = self._data
        self._failed: dict[str, float] = {}
        self._writes_since_prune = 0
        self._disk_lock = threading.Lock()

    def _disk_path(self, url: str) -> Path | None:
        if self._disk is None or not url:
            return None
        h = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()
        return self._disk / f"{h}.img"

    def has_disk_dir(self) -> bool:
        return self._disk is not None and self._disk.is_dir()

    def has_mem(self, url: str) -> bool:
        """Pure O(1) in-memory membership check (zero disk I/O)."""
        if not url:
            return True
        return url in self._data

    def is_failed(self, url: str) -> bool:
        ts = self._failed.get(url)
        if ts is None:
            return False
        if time.monotonic() - ts > 600.0:
            self._failed.pop(url, None)
            return False
        return True

    def mark_failed(self, url: str) -> None:
        if url:
            if len(self._failed) > 400:
                self._failed.clear()
            self._failed[url] = time.monotonic()

    def clear_memory(self) -> None:
        self._data.clear()
        self._failed.clear()

    def get(self, url: str, *, dpr: float = 1.0) -> QPixmap | None:
        """Pure O(1) RAM LRU lookup — never performs disk I/O or QImage scaling on the GUI thread."""
        _ = dpr
        if not url:
            return None
        pix = self._data.get(url)
        if pix is not None:
            self._data.move_to_end(url)
            return pix
        return None

    def decode_image_bytes(self, raw_bytes: bytes, *, dpr: float = 1.0) -> QImage | None:
        """Worker-safe decode and HiDPI crop-scaling from raw poster bytes."""
        if not raw_bytes:
            return None
        img = QImage.fromData(raw_bytes)
        if img.isNull():
            return None
        hi_dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        tw = max(1, int(round(_POSTER_DRAW_W * hi_dpr)))
        th = max(1, int(round(_POSTER_DRAW_H * hi_dpr)))
        return _scale_crop_qimage(img, tw, th)

    def load_disk_image(self, url: str, *, dpr: float = 1.0) -> QImage | None:
        """Worker-safe disk cache lookup and HiDPI QImage crop-scaling (safe off GUI thread)."""
        dp = self._disk_path(url)
        if dp is None or not dp.is_file():
            return None
        try:
            raw = dp.read_bytes()
        except OSError:
            return None
        if not is_valid_cover_image_bytes(raw):
            return None
        return self.decode_image_bytes(raw, dpr=dpr)

    def save_disk_bytes(self, url: str, raw_bytes: bytes) -> bool:
        """Worker-safe atomic write of validated image bytes via same-dir owned temp file + os.replace."""
        if not url or not raw_bytes or self._disk is None:
            return False
        data = bytes(raw_bytes)
        if not is_valid_cover_image_bytes(data):
            return False
        dp = self._disk_path(url)
        if dp is None:
            return False
        tmp_path: Path | None = None
        fd_owned = False
        fd = -1
        try:
            self._disk.mkdir(parents=True, exist_ok=True)
            if dp.is_file():
                try:
                    existing = dp.read_bytes()
                except OSError:
                    existing = b""
                if is_valid_cover_image_bytes(existing):
                    return True
            fd, tmp_name = tempfile.mkstemp(prefix=f".{dp.name}.", suffix=".tmp", dir=str(dp.parent))
            tmp_path = Path(tmp_name)
            fd_owned = True
            with os.fdopen(fd, "wb") as fh:
                fd_owned = False
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if tmp_path.stat().st_size != len(data):
                raise OSError("Poster cache temp file size mismatch")
            with tmp_path.open("rb") as verify_fh:
                head = verify_fh.read(min(len(data), 64))
            if head != data[: len(head)]:
                raise OSError("Poster cache temp header verification failed")
            os.replace(tmp_path, dp)
            tmp_path = None
            with self._disk_lock:
                self._writes_since_prune += 1
                should_prune = self._writes_since_prune >= 25
                if should_prune:
                    self._writes_since_prune = 0
            if should_prune:
                self._prune_disk()
            return True
        except OSError:
            if fd_owned and fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return False

    def put_image(
        self,
        url: str,
        img: QImage | None,
        *,
        dpr: float = 1.0,
        raw_bytes: bytes | None = None,
    ) -> QPixmap | None:
        """Store a pre-scaled QImage into the in-memory QPixmap LRU cache (GUI thread)."""
        if not url or img is None or img.isNull():
            return None
        hi_dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        pix = QPixmap.fromImage(img)
        if pix.isNull():
            return None
        pix.setDevicePixelRatio(hi_dpr)
        self.put(url, pix, raw_bytes=raw_bytes)
        return pix

    def put(self, url: str, pix: QPixmap, raw_bytes: bytes | None = None) -> None:
        if not url or pix.isNull():
            return
        self._failed.pop(url, None)
        self._data[url] = pix
        self._data.move_to_end(url)
        while len(self._data) > self._max:
            self._data.popitem(last=False)
        if raw_bytes and self._disk is not None:
            self.save_disk_bytes(url, raw_bytes)

    def _prune_disk(self) -> None:
        if self._disk is None or not self._disk.is_dir():
            return
        try:
            files = [p for p in self._disk.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
            entries: list[tuple[float, int, Path]] = []
            total = 0
            for p in files:
                st = p.stat()
                total += st.st_size
                entries.append((st.st_mtime, st.st_size, p))
            if total <= _MAX_POSTER_DISK_BYTES:
                return
            entries.sort(key=lambda x: x[0])
            for _mt, sz, p in entries:
                try:
                    p.unlink(missing_ok=True)
                    total -= sz
                except OSError:
                    pass
                if total <= int(_MAX_POSTER_DISK_BYTES * 0.8):
                    break
        except OSError:
            pass


class _CinemaGridModel(QAbstractListModel):
    """Virtualized list model backing the Cinema poster wall (supports skeleton, streaming & append)."""

    ITEM_ROLE = Qt.UserRole + 1

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._items: list[CinemaItem] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):  # noqa: N802
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        it = self._items[index.row()]
        if role == Qt.DisplayRole:
            return it.title
        if role == self.ITEM_ROLE:
            return it
        return None

    def all_items(self) -> list[CinemaItem]:
        return [it for it in self._items if it.key != "__skeleton__"]

    def set_items(self, items: list[CinemaItem]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def skeleton_count(self) -> int:
        return sum(1 for it in self._items if it.key == "__skeleton__")

    def has_skeletons(self) -> bool:
        return any(it.key == "__skeleton__" for it in self._items)

    def set_skeletons(self, count: int = 12) -> None:
        n = int(count)
        if n <= 0:
            self.set_items([])
            return
        skels = [
            CinemaItem(key="__skeleton__", title="", source_id="__skeleton__", source_name="")
            for _ in range(n)
        ]
        self.set_items(skels)

    def append_item(self, item: CinemaItem) -> None:
        if item.key == "__skeleton__":
            return
        self.upsert_items((item,), trim_skeletons=False)

    def append_items(self, items: Sequence[CinemaItem]) -> None:
        self.upsert_items(items, trim_skeletons=False)

    def trim_skeletons(self) -> int:
        """Remove leftover trailing/inline ``__skeleton__`` placeholders without resetting displayed cards."""
        skel_rows = [row for row, cur in enumerate(self._items) if cur.key == "__skeleton__"]
        if not skel_rows:
            return 0
        ranges: list[tuple[int, int]] = []
        start = skel_rows[0]
        prev = skel_rows[0]
        for r in skel_rows[1:]:
            if r == prev + 1:
                prev = r
            else:
                ranges.append((start, prev))
                start = prev = r
        ranges.append((start, prev))
        for r0, r1 in reversed(ranges):
            self.beginRemoveRows(QModelIndex(), r0, r1)
            del self._items[r0 : r1 + 1]
            self.endRemoveRows()
        return len(skel_rows)

    def upsert_items(
        self,
        items: Sequence[CinemaItem],
        *,
        trim_skeletons: bool = False,
    ) -> tuple[int, int]:
        """In-place flicker-free multi-source card merge + incremental append.

        Existing cards with matching ``key`` merge newly discovered routes in-place and emit targeted
        ``dataChanged`` signals (zero ``beginResetModel``, zero card teardown); genuinely new cards fill
        skeleton slots first and then append to the tail via ``beginInsertRows``.
        Returns ``(inserted_count, updated_count)``.
        """
        if not items:
            if trim_skeletons:
                self.trim_skeletons()
            return (0, 0)

        key_to_row: dict[str, int] = {
            cur.key: row for row, cur in enumerate(self._items) if cur.key != "__skeleton__"
        }
        updated_rows: set[int] = set()
        fresh: list[CinemaItem] = []
        fresh_by_key: dict[str, int] = {}

        for item in items:
            if item is None or item.key == "__skeleton__" or not item.key:
                continue
            existing_row = key_to_row.get(item.key)
            if existing_row is not None:
                merged, changed = merge_poster_card_item(self._items[existing_row], item)
                if changed:
                    self._items[existing_row] = merged
                    updated_rows.add(existing_row)
                continue
            fresh_idx = fresh_by_key.get(item.key)
            if fresh_idx is not None:
                merged_fresh, _ = merge_poster_card_item(fresh[fresh_idx], item)
                fresh[fresh_idx] = merged_fresh
                continue
            fresh_by_key[item.key] = len(fresh)
            fresh.append(item)

        if updated_rows:
            ordered_upd = sorted(updated_rows)
            r_start = ordered_upd[0]
            r_prev = ordered_upd[0]
            for r in ordered_upd[1:]:
                if r == r_prev + 1:
                    r_prev = r
                else:
                    self.dataChanged.emit(self.index(r_start, 0), self.index(r_prev, 0))
                    r_start = r_prev = r
            self.dataChanged.emit(self.index(r_start, 0), self.index(r_prev, 0))

        first_replaced = -1
        last_replaced = -1
        it_idx = 0
        if fresh:
            for row, cur in enumerate(self._items):
                if it_idx >= len(fresh):
                    break
                if cur.key == "__skeleton__":
                    self._items[row] = fresh[it_idx]
                    if first_replaced < 0:
                        first_replaced = row
                    last_replaced = row
                    it_idx += 1
            if first_replaced >= 0:
                self.dataChanged.emit(self.index(first_replaced, 0), self.index(last_replaced, 0))

            tail = fresh[it_idx:]
            if tail:
                start = len(self._items)
                self.beginInsertRows(QModelIndex(), start, start + len(tail) - 1)
                self._items.extend(tail)
                self.endInsertRows()

        if trim_skeletons:
            self.trim_skeletons()

        return (len(fresh), len(updated_rows))

    def item_at(self, row: int) -> CinemaItem | None:
        if 0 <= row < len(self._items):
            it = self._items[row]
            return None if it.key == "__skeleton__" else it
        return None

    def notify_url_loaded(self, url: str) -> None:
        if url:
            self.notify_urls_loaded({url})

    def notify_urls_loaded(
        self,
        urls: set[str] | list[str],
        *,
        visible_rows: set[int] | None = None,
    ) -> list[QModelIndex]:
        url_set = urls if isinstance(urls, set) else set(urls)
        if not url_set:
            return []
        matched: list[QModelIndex] = []
        for row, it in enumerate(self._items):
            if visible_rows is not None and row not in visible_rows:
                continue
            if it.poster_url in url_set:
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx, [Qt.DecorationRole])
                matched.append(idx)
        return matched

    def notify_item_keys_changed(
        self,
        keys: set[str] | list[str],
        *,
        visible_rows: set[int] | None = None,
    ) -> list[QModelIndex]:
        key_set = keys if isinstance(keys, set) else set(keys)
        if not key_set:
            return []
        matched: list[QModelIndex] = []
        for row, it in enumerate(self._items):
            if visible_rows is not None and row not in visible_rows:
                continue
            if it.key in key_set:
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx)
                matched.append(idx)
        return matched


class _CinemaPosterDelegate(QStyledItemDelegate):
    """60fps zero-scale custom painter for Cinema poster cards + Douban rating badges & Console Hover."""

    def __init__(
        self,
        cache: _PosterCache,
        request_poster_fn,
        watchlist_keys_fn,
        parent: QWidget | None = None,
        *,
        rating_lookup_fn=None,
        progress_lookup_fn=None,
    ):
        super().__init__(parent)
        self._cache = cache
        self._request_poster = request_poster_fn
        self._watchlist_keys = watchlist_keys_fn
        self._rating_lookup = rating_lookup_fn
        self._progress_lookup = progress_lookup_fn
        self._hover_pos: QPointF | None = None
        self._forced_hover_row: int = -1
        self._shimmer_phase: float = -0.35
        self._shimmer_enabled: bool = False
        self._palette_cache: tuple[str, str, dict[str, QColor]] | None = None
        _bind_theme_changed(self, "apply_theme")

    def apply_theme(self) -> None:
        self._palette_cache = None
        parent = self.parent()
        if parent is not None and hasattr(parent, "viewport"):
            try:
                vp = parent.viewport()
                if vp is not None:
                    vis_fn = getattr(parent, "visible_viewport_rect", None)
                    vis_rect = vis_fn() if callable(vis_fn) else QRect()
                    if vis_rect.isValid() and not vis_rect.isEmpty():
                        vp.update(vis_rect)
                    else:
                        vp.update()
            except RuntimeError:
                pass

    def _palette(self) -> dict[str, QColor]:
        th = studio_theme.name
        acc = studio_theme.accent_key
        cached = self._palette_cache
        if cached is not None and cached[0] == th and cached[1] == acc:
            return cached[2]
        pal = resolve_poster_wall_palette(th)
        self._palette_cache = (th, acc, pal)
        return pal

    def set_hover_pos(self, pos: QPointF | None) -> None:
        self._hover_pos = pos

    def set_forced_hover_row(self, row: int) -> None:
        self._forced_hover_row = int(row)

    @property
    def shimmer_phase(self) -> float:
        return self._shimmer_phase

    @property
    def shimmer_enabled(self) -> bool:
        return self._shimmer_enabled

    def set_shimmer_phase(self, phase: float, *, animate: bool = True) -> None:
        self._shimmer_phase = float(phase)
        self._shimmer_enabled = bool(animate)

    def _resolve_rating(self, it: CinemaItem) -> str:
        direct = str(getattr(it, "rating", "") or "").strip()
        if direct:
            return direct
        if callable(self._rating_lookup):
            try:
                got = str(self._rating_lookup(it) or "").strip()
                if got:
                    return got
            except Exception:
                pass
        return resolve_rating_badge(it.title, remarks=it.remarks)

    def _resolve_progress(self, it: CinemaItem) -> tuple[str, int]:
        if not callable(self._progress_lookup):
            return "", 0
        try:
            info = self._progress_lookup(it)
        except Exception:
            return "", 0
        if info is None:
            return "", 0
        if isinstance(info, tuple) and len(info) == 2:
            lbl = str(info[0] or "").strip()
            pct = max(0, min(100, int(info[1] or 0)))
            return (lbl, pct) if (lbl and pct > 0) else ("", 0)
        if isinstance(info, dict):
            return format_resume_badge(
                str(info.get("episode_name") or ""),
                int(info.get("position_ms") or 0),
                int(info.get("duration_ms") or 0),
            )
        return format_resume_badge(
            str(getattr(info, "episode_name", "") or ""),
            int(getattr(info, "position_ms", 0) or 0),
            int(getattr(info, "duration_ms", 0) or 0),
        )

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(_CARD_W, _CARD_H)

    @staticmethod
    def _paint_dark_specular_top_rim(
        painter: QPainter,
        rf: QRectF,
        *,
        radius: float = 12.0,
        alpha: int = 44,
    ) -> None:
        """Render a crisp 1px neutral specular top rim matching StudioCard on dark surfaces."""
        if not studio_theme.is_dark or rf.width() <= radius * 2.0 + 4.0:
            return
        spec = studio_theme.color("console_rim")
        c_zero = QColor(spec)
        c_zero.setAlpha(0)
        c_hi = QColor(spec)
        c_hi.setAlpha(max(0, min(255, int(alpha))))
        x0 = rf.left() + radius
        x1 = rf.right() - radius
        y = rf.top()
        top_g = QLinearGradient(x0, y, x1, y)
        top_g.setColorAt(0.0, c_zero)
        top_g.setColorAt(0.22, c_hi)
        top_g.setColorAt(0.78, c_hi)
        top_g.setColorAt(1.0, c_zero)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(top_g, 1.0))
        painter.drawLine(QPointF(x0, y), QPointF(x1, y))

    def _paint_skeleton(self, painter: QPainter, r: QRect) -> None:
        poster_rect = QRectF(r.left(), r.top(), r.width(), _POSTER_H)
        p_path = QPainterPath()
        p_path.addRoundedRect(poster_rect.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        base_col = studio_theme.color("card2")
        bar_col = studio_theme.color("surface" if studio_theme.is_dark else "card2")
        chip_col = studio_theme.color("surface" if studio_theme.is_dark else "border")
        edge_col = studio_theme.color("border")
        painter.fillPath(p_path, base_col)

        badge_path = QPainterPath()
        badge_path.addRoundedRect(QRectF(poster_rect.left() + 8.0, poster_rect.top() + 8.0, 52.0, 18.0), 5.0, 5.0)
        painter.fillPath(badge_path, chip_col)

        bar1 = QPainterPath()
        bar1.addRoundedRect(QRectF(r.left() + 2, poster_rect.bottom() + 9, r.width() * 0.74, 12), 4.0, 4.0)
        painter.fillPath(bar1, bar_col)
        bar2 = QPainterPath()
        bar2.addRoundedRect(QRectF(r.left() + 2, poster_rect.bottom() + 27, r.width() * 0.48, 10), 4.0, 4.0)
        painter.fillPath(bar2, bar_col)

        if self._shimmer_enabled:
            card_w = max(120.0, float(r.width()))
            cx = float(r.left()) + self._shimmer_phase * card_w
            span = max(56.0, card_w * 0.42)
            hi = QColor(255, 255, 255, 36 if studio_theme.is_dark else 165)
            trans = QColor(hi)
            trans.setAlpha(0)
            sweep = QLinearGradient(cx - span, poster_rect.top(), cx + span, poster_rect.top() + 44.0)
            sweep.setColorAt(0.0, trans)
            sweep.setColorAt(0.5, hi)
            sweep.setColorAt(1.0, trans)
            painter.fillPath(p_path, sweep)
            painter.fillPath(bar1, sweep)
            painter.fillPath(bar2, sweep)

        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(edge_col, 1.0))
        painter.drawPath(p_path)

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802
        it: CinemaItem | None = index.data(_CinemaGridModel.ITEM_ROLE)
        if it is None:
            return
        painter.save()
        painter.setRenderHints(
            QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
            True,
        )
        r = option.rect.adjusted(6, 6, -6, -6)
        if it.key == "__skeleton__":
            self._paint_skeleton(painter, r)
            painter.restore()
            return

        hovered = bool(option.state & QStyle.State_MouseOver) or (index.row() == self._forced_hover_row)
        selected = bool(option.state & QStyle.State_Selected)
        has_focus = bool(option.state & QStyle.State_HasFocus)
        if hovered or has_focus:
            r = r.translated(0, -2)

        poster_rect = QRect(r.left(), r.top(), r.width(), _POSTER_H)
        poster_rf = QRectF(poster_rect)
        p_path = QPainterPath()
        p_path.addRoundedRect(poster_rf, 10.0, 10.0)
        painter.save()
        painter.setClipPath(p_path)

        pal = self._palette()
        dpr = float(painter.device().devicePixelRatioF()) if hasattr(painter.device(), "devicePixelRatioF") else 1.0
        pix = self._cache.get(it.poster_url, dpr=dpr) if it.poster_url else None
        if pix is not None and not pix.isNull():
            painter.drawPixmap(poster_rf, pix, QRectF(pix.rect()))
        else:
            grad = QLinearGradient(poster_rf.topLeft(), poster_rf.bottomRight())
            grad.setColorAt(0.0, pal["card2"])
            grad.setColorAt(1.0, pal["surface"])
            painter.fillRect(poster_rf, grad)
            painter.setPen(pal["placeholder_fg"])
            f_ph = QFont(painter.font())
            f_ph.setPointSizeF(9.5)
            f_ph.setBold(True)
            painter.setFont(f_ph)
            painter.drawText(
                poster_rf.adjusted(10.0, 12.0, -10.0, -12.0),
                Qt.AlignCenter | Qt.TextWordWrap,
                it.title[:28],
            )
            if it.poster_url:
                self._request_poster(it.poster_url)

        scrim_h = 48
        scrim_rect = QRect(poster_rect.left(), poster_rect.bottom() - scrim_h + 1, poster_rect.width(), scrim_h)
        scrim = QLinearGradient(scrim_rect.topLeft(), scrim_rect.bottomLeft())
        scrim.setColorAt(0.0, pal["scrim_top"])
        scrim.setColorAt(1.0, pal["scrim_bot"])
        painter.fillRect(scrim_rect, scrim)

        if hovered:
            painter.fillRect(poster_rect, pal["hover_scrim"])
            cx = float(poster_rect.center().x())
            cy = float(poster_rect.center().y())
            rad = 21.0
            painter.setPen(QPen(pal["play_ring"], 1.5))
            painter.setBrush(pal["play_fill"])
            painter.drawEllipse(QPointF(cx, cy), rad, rad)
            tri = QPolygonF([
                QPointF(cx - 5.0, cy - 8.0),
                QPointF(cx - 5.0, cy + 8.0),
                QPointF(cx + 8.8, cy),
            ])
            painter.setPen(Qt.NoPen)
            painter.setBrush(pal["play_glyph"])
            painter.drawPolygon(tri)

        rating_val = self._resolve_rating(it)
        in_watchlist = it.key in self._watchlist_keys()
        badge_txt = format_poster_route_badge(it)

        # High-contrast theme-aware corner badges (WCAG >= 4.5:1 in dark & light themes)
        f_small = QFont(painter.font())
        f_small.setPointSizeF(7.8)
        f_small.setBold(True)
        painter.setFont(f_small)
        fm_small = painter.fontMetrics()
        pill_pad_x = 7
        pill_h = max(20, fm_small.height() + 4)

        rw = 0
        rating_txt = ""
        if rating_val:
            rating_txt = f"★ {rating_val}"
            rating_tw = max(fm_small.horizontalAdvance(rating_txt), fm_small.boundingRect(rating_txt).width())
            rw = max(46, rating_tw + pill_pad_x * 2)

        right_reserve = (rw + 18) if rating_val else (38 if in_watchlist else 14)
        max_left_bw = max(36, poster_rect.width() - right_reserve)
        badge_tw = max(fm_small.horizontalAdvance(badge_txt), fm_small.boundingRect(badge_txt).width())
        if it.playable and it.routes and badge_tw + pill_pad_x * 2 > max_left_bw:
            badge_txt = f"{len(it.routes)}条线路"
            badge_tw = max(fm_small.horizontalAdvance(badge_txt), fm_small.boundingRect(badge_txt).width())
        bw = max(36, min(max_left_bw, badge_tw + pill_pad_x * 2))
        br = QRect(poster_rect.left() + 7, poster_rect.top() + 7, bw, pill_h)
        br_f = QRectF(br)
        bp = QPainterPath()
        bp.addRoundedRect(br_f, 5.0, 5.0)
        painter.fillPath(bp, pal["badge_bg"])
        painter.setPen(QPen(pal["badge_border"], 0.8))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(bp)
        painter.setPen(pal["badge_fg"])
        avail_badge_w = max(8, bw - pill_pad_x * 2)
        shown_badge = (
            badge_txt
            if badge_tw <= avail_badge_w
            else fm_small.elidedText(badge_txt, Qt.ElideRight, avail_badge_w)
        )
        painter.drawText(br_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, shown_badge)

        if rating_val:
            rr = QRect(poster_rect.left() + poster_rect.width() - rw - 7, poster_rect.top() + 7, rw, pill_h)
            rr_f = QRectF(rr)
            rp = QPainterPath()
            rp.addRoundedRect(rr_f, 5.0, 5.0)
            try:
                is_high_score = float(rating_val) >= 8.0
            except ValueError:
                is_high_score = False
            painter.fillPath(rp, pal["rating_bg_high"] if is_high_score else pal["rating_bg"])
            painter.setPen(QPen(pal["badge_border"], 0.8))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(rp)
            painter.setPen(pal["rating_fg_high"] if is_high_score else pal["rating_fg"])
            painter.drawText(rr_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, rating_txt)

        if in_watchlist:
            star_top = poster_rect.top() + (7 + pill_h + 5 if rating_val else 7)
            sr = QRect(poster_rect.left() + poster_rect.width() - 27, star_top, 20, 20)
            sr_f = QRectF(sr)
            sp = QPainterPath()
            sp.addRoundedRect(sr_f, 5.0, 5.0)
            painter.fillPath(sp, pal["watchlist_bg"])
            painter.setPen(pal["watchlist_fg"])
            painter.drawText(sr_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, "★")

        resume_txt, resume_pct = self._resolve_progress(it)
        if resume_txt and resume_pct > 0:
            bar_rf = QRectF(
                poster_rect.left() + 6.0,
                poster_rect.bottom() - 6.0,
                max(20.0, poster_rect.width() - 12.0),
                4.0,
            )
            track_path = QPainterPath()
            track_path.addRoundedRect(bar_rf, 2.0, 2.0)
            painter.fillPath(track_path, pal["progress_track_bg"])

            fill_w = max(4.0, min(bar_rf.width(), bar_rf.width() * (resume_pct / 100.0)))
            fill_rf = QRectF(bar_rf.left(), bar_rf.top(), fill_w, bar_rf.height())
            fill_path = QPainterPath()
            fill_path.addRoundedRect(fill_rf, 2.0, 2.0)
            painter.fillPath(fill_path, pal["progress_fill"])

            res_tw = max(fm_small.horizontalAdvance(resume_txt), fm_small.boundingRect(resume_txt).width())
            res_w = min(poster_rect.width() - 12, res_tw + pill_pad_x * 2)
            res_h = max(18, fm_small.height() + 2)
            res_rf = QRectF(
                poster_rect.left() + 6.0,
                bar_rf.top() - res_h - 4.0,
                res_w,
                res_h,
            )
            res_p = QPainterPath()
            res_p.addRoundedRect(res_rf, 4.5, 4.5)
            painter.fillPath(res_p, pal["resume_bg"])
            painter.setPen(QPen(pal["resume_border"], 0.8))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(res_p)
            painter.setPen(pal["resume_fg"])
            avail_res_w = max(8, int(res_w) - pill_pad_x * 2)
            shown_res = (
                resume_txt
                if res_tw <= avail_res_w
                else fm_small.elidedText(resume_txt, Qt.ElideLeft, avail_res_w)
            )
            painter.drawText(res_rf, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, shown_res)
        else:
            tag_txt = format_poster_bottom_tag(it, badge_txt)
            if tag_txt:
                tag_tw = max(fm_small.horizontalAdvance(tag_txt), fm_small.boundingRect(tag_txt).width())
                tag_w = min(poster_rect.width() - 14, tag_tw + pill_pad_x * 2)
                tag_h = max(18, fm_small.height() + 2)
                tr_f = QRectF(
                    poster_rect.right() - tag_w - 6,
                    poster_rect.bottom() - tag_h - 6,
                    tag_w,
                    tag_h,
                )
                tp = QPainterPath()
                tp.addRoundedRect(tr_f, 4.5, 4.5)
                painter.fillPath(tp, pal["tag_bg"])
                painter.setPen(QPen(pal["tag_border"], 0.8))
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(tp)
                painter.setPen(pal["tag_fg"])
                avail_tag_w = max(8, int(tag_w) - pill_pad_x * 2)
                shown_tag = tag_txt if tag_tw <= avail_tag_w else fm_small.elidedText(tag_txt, Qt.ElideRight, avail_tag_w)
                painter.drawText(tr_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, shown_tag)
        painter.restore()

        # Subtle 1px hairline seals rounded poster corners cleanly across 100%-200% DPI
        poster_rim_path = QPainterPath()
        poster_rim_path.addRoundedRect(poster_rf.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        poster_rim = _with_alpha(
            pal["console_rim"] if studio_theme.is_dark else pal["border_strong"],
            30 if studio_theme.is_dark else 160,
        )
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(poster_rim, 1.0))
        painter.drawPath(poster_rim_path)

        # Hover / focus highlight hugs the full-bleed poster artwork directly
        if hovered or selected or has_focus:
            cpos = (
                self._hover_pos
                if (hovered and self._hover_pos is not None and poster_rf.contains(self._hover_pos))
                else None
            )
            _paint_console_hover(
                painter,
                poster_rf,
                1.0 if hovered else 0.72,
                cpos,
                pressed=False,
                focused=(selected or has_focus),
                radius=10.0,
            )

        title_rect = QRectF(r.left() + 2, poster_rect.bottom() + 8, r.width() - 4, 20)
        f_title = QFont(painter.font())
        f_title.setPointSizeF(9.5)
        f_title.setWeight(QFont.Weight.DemiBold)
        painter.setFont(f_title)
        painter.setPen(pal["title_fg"])
        elided_title = painter.fontMetrics().elidedText(it.title, Qt.ElideRight, int(title_rect.width()))
        painter.drawText(title_rect, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, elided_title)

        if resume_txt and resume_pct > 0:
            sub_txt = resume_txt
        else:
            sub_bits = [b for b in (it.remarks, it.area) if b]
            sub_txt = " · ".join(sub_bits) or it.source_name
        sub_rect = QRectF(r.left() + 2, title_rect.bottom() + 2, r.width() - 4, 18)
        f_sub = QFont(painter.font())
        f_sub.setPointSizeF(8.2)
        f_sub.setBold(False)
        painter.setFont(f_sub)
        painter.setPen(pal["subtitle_fg"])
        elided_sub = painter.fontMetrics().elidedText(sub_txt, Qt.ElideRight, int(sub_rect.width()))
        painter.drawText(sub_rect, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, elided_sub)
        painter.restore()


class _CinemaHeroBanner(QFrame):
    """Design #02 Panoramic Cinematic Hero Stage — monochrome theater banner with Glacier-Cyan motion accents."""

    play_requested = Signal(object)       # CinemaItem
    watchlist_requested = Signal(object)  # CinemaItem
    search_4k_requested = Signal(object)  # CinemaItem

    def __init__(self, cache: _PosterCache, request_poster_fn, watchlist_keys_fn, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("cozoneHeroBanner")
        self.setFixedHeight(232)
        self._cache = cache
        self._request_poster = request_poster_fn
        self._watchlist_keys = watchlist_keys_fn
        self._items: list[CinemaItem] = []
        self._idx = 0
        self._scaled_backdrop_cache: OrderedDict[tuple[tuple[int, int], float, int], QPixmap] = OrderedDict()

        root = QHBoxLayout(self)
        root.setContentsMargins(28, 22, 24, 20)
        root.setSpacing(12)

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(8)
        left.addStretch(1)

        self.eyebrow_lbl = QLabel(self)
        self.eyebrow_lbl.hide()
        self.eyebrow_lbl.setFont(mono_font(8.4, bold=True))
        self.eyebrow_lbl.setTextFormat(Qt.PlainText)
        left.addWidget(self.eyebrow_lbl)

        self.title_lbl = QLabel("影院", self)
        self.title_lbl.setTextFormat(Qt.PlainText)
        tf = QFont(self.title_lbl.font())
        tf.setPointSize(22)
        tf.setWeight(QFont.Bold)
        self.title_lbl.setFont(tf)
        left.addWidget(self.title_lbl)

        self.desc_lbl = QLabel("正在加载", self)
        self.desc_lbl.setWordWrap(True)
        self.desc_lbl.setMaximumWidth(560)
        self.desc_lbl.setTextFormat(Qt.PlainText)
        left.addWidget(self.desc_lbl)

        left.addSpacing(6)
        cta_row = QHBoxLayout()
        cta_row.setContentsMargins(0, 0, 0, 0)
        cta_row.setSpacing(12)

        self.play_btn = QPushButton("播放", self)
        self.play_btn.setFixedHeight(38)
        self.play_btn.setMinimumWidth(134)
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.clicked.connect(self._on_play)
        cta_row.addWidget(self.play_btn)

        self.wl_btn = QPushButton("加入追剧", self)
        self.wl_btn.setFixedHeight(38)
        self.wl_btn.setMinimumWidth(118)
        self.wl_btn.setCursor(Qt.PointingHandCursor)
        self.wl_btn.clicked.connect(self._on_wl)
        cta_row.addWidget(self.wl_btn)

        self.search_4k_btn = QPushButton("搜 4K 原盘", self)
        self.search_4k_btn.setFixedHeight(38)
        self.search_4k_btn.setMinimumWidth(118)
        self.search_4k_btn.setCursor(Qt.PointingHandCursor)
        self.search_4k_btn.setToolTip("搜索本片 4K 原盘")
        self.search_4k_btn.clicked.connect(self._on_search_4k)
        cta_row.addWidget(self.search_4k_btn)
        cta_row.addStretch(1)
        left.addLayout(cta_row)
        left.addSpacing(4)
        root.addLayout(left, 1)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.addStretch(1)
        nav_row = QHBoxLayout()
        nav_row.setSpacing(6)
        self._prev_btn = QPushButton("‹", self)
        self._prev_btn.setFixedSize(30, 30)
        self._prev_btn.setCursor(Qt.PointingHandCursor)
        self._prev_btn.setToolTip("上一部影片")
        self._prev_btn.clicked.connect(lambda: self.step(-1))
        self._next_btn = QPushButton("›", self)
        self._next_btn.setFixedSize(30, 30)
        self._next_btn.setCursor(Qt.PointingHandCursor)
        self._next_btn.setToolTip("下一部影片")
        self._next_btn.clicked.connect(lambda: self.step(1))
        nav_row.addWidget(self._prev_btn)
        nav_row.addWidget(self._next_btn)
        right.addLayout(nav_row)
        root.addLayout(right)

        self._shut = False
        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(12_000)
        self._auto_timer.timeout.connect(self._auto_advance)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self, *_args) -> None:
        if self._shut:
            return
        try:
            pal = resolve_poster_wall_palette()
            acc = pal["hero_eyebrow_fg"].name()
            self.eyebrow_lbl.setStyleSheet(f"color: {acc}; background: transparent; letter-spacing: 0.6px;")
            self.title_lbl.setStyleSheet(f"color: {pal['hero_title_fg'].name()}; background: transparent;")
            self.desc_lbl.setStyleSheet(
                f"color: {pal['hero_desc_fg'].name()}; background: transparent; font-size: 12.5px;"
            )
            self.play_btn.setStyleSheet(
                f"QPushButton {{ background: {pal['hero_play_bg'].name()}; color: {pal['hero_play_fg'].name()}; "
                f"border: 1px solid {pal['hero_play_bg'].name()}; "
                f"border-radius: 19px; padding: 0 22px; font-weight: 700; font-size: 13px; }} "
                f"QPushButton:hover {{ background: {pal['hero_play_hover'].name()}; border-color: {acc}; }} "
                f"QPushButton:pressed {{ background: {pal['hero_play_pressed'].name()}; }}"
            )
            sec_qss = (
                f"QPushButton {{ background: {_qss_rgba(pal['hero_wl_bg'])}; color: {pal['hero_wl_fg'].name()}; "
                f"border: 1px solid {_qss_rgba(pal['hero_wl_border'])}; border-radius: 19px; padding: 0 18px; "
                f"font-weight: 600; font-size: 12.5px; }} "
                f"QPushButton:hover {{ background: {_qss_rgba(pal['hero_wl_hover'])}; border-color: {acc}; }}"
            )
            self.wl_btn.setStyleSheet(sec_qss)
            self.search_4k_btn.setStyleSheet(sec_qss)
            nav_qss = (
                f"QPushButton {{ background: {_qss_rgba(pal['hero_nav_bg'])}; color: {pal['hero_nav_fg'].name()}; "
                f"border: 1px solid {_qss_rgba(pal['hero_nav_border'])}; border-radius: 15px; padding: 0px; font-size: 15px; }} "
                f"QPushButton:hover {{ border-color: {acc}; color: {pal['hero_title_fg'].name()}; }}"
            )
            self._prev_btn.setStyleSheet(nav_qss)
            self._next_btn.setStyleSheet(nav_qss)
            self.update()
        except RuntimeError:
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()

    def _apply_styles(self, *_args) -> None:
        self.apply_theme(*_args)

    def current_item(self) -> CinemaItem | None:
        if 0 <= self._idx < len(self._items):
            return self._items[self._idx]
        return None

    def set_items(self, items: list[CinemaItem]) -> None:
        picks = [it for it in items if it.key != "__skeleton__" and it.title][:5]
        if not picks:
            return
        cur = self.current_item()
        self._items = picks
        if cur is not None:
            for i, it in enumerate(picks):
                if it.key == cur.key:
                    self._idx = i
                    break
            else:
                self._idx = 0
        else:
            self._idx = 0
        self._sync_ui()

    def maybe_adopt_stream_item(self, item: CinemaItem) -> None:
        if item.key == "__skeleton__" or not item.title:
            return
        for i, existing in enumerate(self._items):
            if existing.key == item.key:
                merged, changed = merge_poster_card_item(existing, item)
                if changed:
                    self._items[i] = merged
                    if i == self._idx:
                        self._sync_ui()
                return
        if len(self._items) < 5:
            self._items.append(item)
            if len(self._items) == 1:
                self._idx = 0
                self._sync_ui()
            else:
                self._prev_btn.setVisible(len(self._items) > 1)
                self._next_btn.setVisible(len(self._items) > 1)
                self.update()

    def step(self, delta: int) -> None:
        if len(self._items) <= 1:
            return
        self._idx = (self._idx + int(delta)) % len(self._items)
        self._sync_ui()

    def _auto_advance(self) -> None:
        if self.isVisible() and len(self._items) > 1 and not self.underMouse():
            self.step(1)

    def shutdown(self) -> None:
        self._shut = True
        self._scaled_backdrop_cache.clear()
        try:
            self._auto_timer.stop()
        except Exception:
            pass
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._shut and not self._auto_timer.isActive():
            self._auto_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        try:
            self._auto_timer.stop()
        except Exception:
            pass
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        try:
            self._auto_timer.stop()
        except Exception:
            pass
        super().closeEvent(event)

    def refresh_watchlist(self) -> None:
        it = self.current_item()
        in_wl = bool(it is not None and it.key in self._watchlist_keys())
        self.wl_btn.setText("已在追剧" if in_wl else "加入追剧")

    def notify_poster_loaded(self, url: str) -> None:
        it = self.current_item()
        if it is not None and it.poster_url == url:
            self.update()

    def _sync_ui(self) -> None:
        it = self.current_item()
        has_multi = len(self._items) > 1
        self._prev_btn.setVisible(has_multi)
        self._next_btn.setVisible(has_multi)
        if it is None:
            self.play_btn.setEnabled(False)
            self.wl_btn.setEnabled(False)
            self.search_4k_btn.setEnabled(False)
            self.update()
            return
        self.play_btn.setEnabled(True)
        self.wl_btn.setEnabled(True)
        self.search_4k_btn.setEnabled(True)
        q_lbl = ""
        if it.playable and it.routes:
            q_lbl = it.routes[0].quality or detect_quality_badge(it.remarks)[1] or "1080P"
        bits = []
        hero_rating = resolve_rating_badge(it.title, remarks=it.remarks)
        if hero_rating:
            bits.append(f"★ {hero_rating}")
        if it.year:
            bits.append(it.year)
        if q_lbl:
            bits.append(q_lbl)
        if it.playable:
            bits.append(f"{len(it.routes)} 条线路")
        self.eyebrow_lbl.setText("  ·  ".join(bits))
        self.eyebrow_lbl.setVisible(bool(bits))
        self.title_lbl.setText(it.title if len(it.title) <= 26 else (it.title[:25] + "…"))

        summary_bits = [b for b in (it.category, it.area, it.remarks) if b]
        if it.playable and it.routes:
            episode_count = len(it.routes[0].episodes)
            summary_bits.append(f"共 {episode_count} 集" if episode_count > 1 else "正片直连")
        desc = (it.summary or "").strip()
        if desc:
            self.desc_lbl.setText(desc[:96] + ("…" if len(desc) > 96 else ""))
        else:
            self.desc_lbl.setText(" · ".join(summary_bits))
        self.desc_lbl.setVisible(bool(self.desc_lbl.text()))
        self.refresh_watchlist()
        if it.poster_url:
            self._request_poster(it.poster_url)
        self.update()

    def _on_play(self) -> None:
        it = self.current_item()
        if it is not None:
            self.play_requested.emit(it)

    def _on_wl(self) -> None:
        it = self.current_item()
        if it is not None:
            self.watchlist_requested.emit(it)
            self.refresh_watchlist()

    def _on_search_4k(self) -> None:
        it = self.current_item()
        if it is not None:
            self.search_4k_requested.emit(it)

    def _get_scaled_backdrop(self, pix: QPixmap, target_pw: int, target_ph: int, hi_dpr: float) -> QPixmap:
        key = ((target_pw, target_ph), round(hi_dpr, 2), int(pix.cacheKey()))
        cached = self._scaled_backdrop_cache.get(key)
        if cached is not None and not cached.isNull():
            self._scaled_backdrop_cache.move_to_end(key)
            return cached
        scaled = pix.scaled(target_pw, target_ph, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        src_w = min(target_pw, scaled.width())
        src_h = min(target_ph, scaled.height())
        sx = max(0, int(round((scaled.width() - src_w) * 0.5)))
        sy = max(0, int(round((scaled.height() - src_h) * 0.25)))
        cropped = scaled.copy(sx, sy, max(1, src_w), max(1, src_h))
        cropped.setDevicePixelRatio(hi_dpr)
        self._scaled_backdrop_cache[key] = cropped
        self._scaled_backdrop_cache.move_to_end(key)
        while len(self._scaled_backdrop_cache) > 12:
            self._scaled_backdrop_cache.popitem(last=False)
        return cropped

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHints(
            QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
            True,
        )
        rf = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(rf, 16.0, 16.0)
        p.setClipPath(clip)

        # Pure obsidian cinema canvas driven by Studio theme tokens
        pal = resolve_poster_wall_palette()
        hero_bg = pal["hero_bg"]
        p.fillRect(rf, hero_bg)

        # Right-side atmospheric widescreen poster backdrop or noir eclipse art
        it = self.current_item()
        dpr = float(self.devicePixelRatioF() or 1.0)
        pix = self._cache.get(it.poster_url, dpr=dpr) if (it is not None and it.poster_url) else None
        if pix is not None and not pix.isNull():
            # Draw full-bleed HiDPI-scaled poster across the right 62% of the Hero (cached per size/dpr/key)
            art_w = max(360.0, rf.width() * 0.62)
            art_r = QRectF(rf.right() - art_w, rf.top(), art_w, rf.height())
            hi_dpr = max(1.0, min(2.0, dpr))
            target_pw = max(1, int(round(art_w * hi_dpr)))
            target_ph = max(1, int(round(rf.height() * hi_dpr)))
            cropped = self._get_scaled_backdrop(pix, target_pw, target_ph, hi_dpr)
            p.save()
            p.setOpacity(0.52)
            p.drawPixmap(art_r, cropped, QRectF(cropped.rect()))
            p.restore()
        else:
            # Signature monochrome celestial spotlight backdrop
            cx = rf.right() - rf.width() * 0.24
            cy = rf.top() + rf.height() * 0.36
            rad = min(rf.height() * 0.68, 170.0)
            rg = QRadialGradient(QPointF(cx, cy), rad * 1.45)
            rg.setColorAt(0.0, _with_alpha(pal["hero_spot"], 115))
            rg.setColorAt(0.55, _with_alpha(pal["hero_spot"], 28))
            rg.setColorAt(1.0, _with_alpha(hero_bg, 0))
            p.fillRect(rf, rg)

        # Seamless horizontal & bottom cinema vignette blending backdrop into left editorial text
        hg = QLinearGradient(rf.left(), 0.0, rf.right(), 0.0)
        hg.setColorAt(0.0, _with_alpha(hero_bg, 252))
        hg.setColorAt(0.42, _with_alpha(hero_bg, 232))
        hg.setColorAt(0.72, _with_alpha(hero_bg, 115))
        hg.setColorAt(1.0, _with_alpha(hero_bg, 165))
        p.fillRect(rf, hg)

        vg = QLinearGradient(0.0, rf.top(), 0.0, rf.bottom())
        vg.setColorAt(0.0, _with_alpha(hero_bg, 70))
        vg.setColorAt(0.65, _with_alpha(hero_bg, 10))
        vg.setColorAt(1.0, _with_alpha(hero_bg, 225))
        p.fillRect(rf, vg)

        # Subtle slide dots in bottom-right beside ‹ › buttons (always on dark obsidian hero canvas)
        acc = pal["hero_eyebrow_fg"]
        n = len(self._items)
        if n > 1:
            dot_x = rf.right() - 104.0 - n * 16.0
            dot_y = rf.bottom() - 36.0
            p.setPen(Qt.NoPen)
            for i in range(n):
                active = i == self._idx
                dw = 18.0 if active else 6.0
                p.setBrush(acc if active else pal["hero_dot_inactive"])
                p.drawRoundedRect(QRectF(dot_x, dot_y, dw, 5.0), 2.5, 2.5)
                dot_x += dw + 6.0

        # Hairline outer rim + dark specular top rim using neutral Studio tokens
        p.setClipping(False)
        outer_rim = QColor(studio_theme.color("border_strong" if studio_theme.is_dark else "border"))
        outer_rim.setAlpha(185 if studio_theme.is_dark else 210)
        p.setPen(QPen(outer_rim, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(clip)
        if studio_theme.is_dark:
            _CinemaPosterDelegate._paint_dark_specular_top_rim(p, rf, radius=16.0, alpha=48)
        p.end()


class _AutoHeightPosterListView(QListView):
    """Poster grid QListView that auto-expands to full content height and bubbles wheel events to outer QScrollArea."""

    height_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._last_height = 0
        self._last_hover_index = QPersistentModelIndex()
        self._shut = False
        self._shimmer_clock = None
        self._shimmer_active = False
        self._shimmer_phase = -0.35
        self._shimmer_model_conns: list[tuple[object, object]] = []
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    @property
    def shimmer_active(self) -> bool:
        clk = self._shimmer_clock
        return bool(self._shimmer_active and clk is not None and getattr(clk, "active", False))

    @property
    def shimmer_phase(self) -> float:
        return self._shimmer_phase

    def skeleton_count(self) -> int:
        m = self.model()
        if m is None:
            return 0
        fn = getattr(m, "skeleton_count", None)
        if callable(fn):
            try:
                return int(fn())
            except Exception:
                return 0
        cnt = 0
        for row in range(m.rowCount()):
            it = m.data(m.index(row, 0), _CinemaGridModel.ITEM_ROLE)
            if it is not None and getattr(it, "key", "") == "__skeleton__":
                cnt += 1
        return cnt

    def set_skeletons(self, count: int = 12) -> None:
        m = self.model()
        if m is not None and hasattr(m, "set_skeletons"):
            m.set_skeletons(count)
            self.sync_height()
        self._sync_shimmer_state()

    def _motion_allowed(self) -> bool:
        if callable(_motion_enabled):
            try:
                return bool(_motion_enabled(self))
            except Exception:
                return False
        return False

    def _disconnect_shimmer_model(self) -> None:
        for sig, slot in self._shimmer_model_conns:
            try:
                sig.disconnect(slot)
            except Exception:
                pass
        self._shimmer_model_conns.clear()

    def setModel(self, model) -> None:  # noqa: N802
        self._disconnect_shimmer_model()
        super().setModel(model)
        if model is not None:
            cb = self._sync_shimmer_state
            for sig_name in ("modelReset", "dataChanged", "rowsInserted", "rowsRemoved", "layoutChanged"):
                sig = getattr(model, sig_name, None)
                if sig is not None:
                    try:
                        sig.connect(cb)
                        self._shimmer_model_conns.append((sig, cb))
                    except Exception:
                        pass
        self._sync_shimmer_state()

    def setItemDelegate(self, delegate) -> None:  # noqa: N802
        super().setItemDelegate(delegate)
        self._push_delegate_shimmer()

    def _push_delegate_shimmer(self) -> None:
        dlg = self.itemDelegate()
        fn = getattr(dlg, "set_shimmer_phase", None)
        if callable(fn):
            fn(self._shimmer_phase, animate=self._shimmer_active)

    def _skeleton_rows(self) -> list[int]:
        m = self.model()
        if m is None:
            return []
        rows: list[int] = []
        for row in range(m.rowCount()):
            it = m.data(m.index(row, 0), _CinemaGridModel.ITEM_ROLE)
            if it is not None and getattr(it, "key", "") == "__skeleton__":
                rows.append(row)
        return rows

    def visible_viewport_rect(self) -> QRect:
        """Return the portion of ``viewport()`` currently visible (clipped by enclosing scroll areas)."""
        vp = self.viewport()
        if vp is None:
            return QRect()
        vp_rect = vp.rect()
        if not vp_rect.isValid() or vp_rect.isEmpty():
            return QRect()
        vis = QRect(vp_rect)
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, QAbstractScrollArea):
                p_vp = parent.viewport()
                if p_vp is not None and p_vp.rect().isValid() and not p_vp.rect().isEmpty():
                    tl = vp.mapFrom(p_vp, p_vp.rect().topLeft())
                    br = vp.mapFrom(p_vp, p_vp.rect().bottomRight())
                    vis = vis.intersected(QRect(tl, br))
            parent = parent.parentWidget()
        if self.isVisible():
            vr = vp.visibleRegion().boundingRect()
            if vr.isValid() and not vr.isEmpty():
                vis = vis.intersected(vr)
        return vis

    def visible_row_indices(
        self,
        rows: Sequence[int] | Sequence[QModelIndex] | None = None,
    ) -> list[int]:
        """Return model row indices whose ``visualRect`` intersects the visible viewport."""
        m = self.model()
        if m is None:
            return []
        vis_rect = self.visible_viewport_rect()
        if not vis_rect.isValid() or vis_rect.isEmpty():
            return []
        total = m.rowCount()
        if total <= 0:
            return []
        candidates = range(total) if rows is None else rows
        seen: set[int] = set()
        visible: list[int] = []
        for entry in candidates:
            if isinstance(entry, QModelIndex):
                if not entry.isValid():
                    continue
                row = entry.row()
                idx = entry
            else:
                row = int(entry)
                if not (0 <= row < total):
                    continue
                idx = m.index(row, 0)
            if row in seen:
                continue
            seen.add(row)
            rect = self.visualRect(idx)
            if rect.isValid() and rect.intersects(vis_rect):
                visible.append(row)
        return visible

    def repaint_visible_rows(
        self,
        rows: Sequence[int] | Sequence[QModelIndex] | None = None,
        *,
        pad: int = 4,
    ) -> list[int]:
        """Repaint only model rows whose ``visualRect`` intersects the visible viewport."""
        vp = self.viewport()
        m = self.model()
        if vp is None or m is None:
            return []
        vis_rect = self.visible_viewport_rect()
        if not vis_rect.isValid() or vis_rect.isEmpty():
            return []
        total = m.rowCount()
        if total <= 0:
            return []
        candidates = range(total) if rows is None else rows
        seen: set[int] = set()
        repainted: list[int] = []
        dirty_rects: list[QRect] = []
        for entry in candidates:
            if isinstance(entry, QModelIndex):
                if not entry.isValid():
                    continue
                row = entry.row()
                idx = entry
            else:
                row = int(entry)
                if not (0 <= row < total):
                    continue
                idx = m.index(row, 0)
            if row in seen:
                continue
            seen.add(row)
            rect = self.visualRect(idx)
            if rect.isValid() and rect.intersects(vis_rect):
                clipped = rect.adjusted(-pad, -pad, pad, pad).intersected(vis_rect)
                if clipped.isValid() and not clipped.isEmpty():
                    dirty_rects.append(clipped)
                    repainted.append(row)
        if not dirty_rects:
            return []
        if len(dirty_rects) == 1:
            vp.update(dirty_rects[0])
        else:
            region = QRegion()
            for dr in dirty_rects:
                region = region.united(dr)
            vp.update(region)
        return repainted

    def dataChanged(self, topLeft: QModelIndex, bottomRight: QModelIndex, roles=()) -> None:  # noqa: N802
        """Skip off-viewport repaints for fixed-size poster cells whose ``visualRect`` does not intersect viewport."""
        m = self.model()
        if m is None or not topLeft.isValid() or not bottomRight.isValid():
            super().dataChanged(topLeft, bottomRight, roles)
            return
        if not self.uniformItemSizes() and roles and Qt.SizeHintRole in roles:
            super().dataChanged(topLeft, bottomRight, roles)
            return
        r0 = max(0, min(topLeft.row(), bottomRight.row()))
        r1 = min(m.rowCount() - 1, max(topLeft.row(), bottomRight.row()))
        if r0 <= r1:
            self.repaint_visible_rows(range(r0, r1 + 1), pad=4)

    def _stop_shimmer(self) -> None:
        was_active = self._shimmer_active
        self._shimmer_active = False
        clk = self._shimmer_clock
        if clk is not None:
            try:
                clk.set_active(False)
            except Exception:
                pass
        self._push_delegate_shimmer()
        if was_active:
            try:
                vp = self.viewport()
                if vp is not None:
                    vis_rect = self.visible_viewport_rect()
                    if vis_rect.isValid() and not vis_rect.isEmpty():
                        vp.update(vis_rect)
                    else:
                        vp.update()
            except RuntimeError:
                pass

    def _sync_shimmer_state(self, *_args) -> None:
        if self._shut:
            self._stop_shimmer()
            return
        should_run = (
            self.isVisible()
            and self.skeleton_count() > 0
            and self._motion_allowed()
            and callable(_bind_frame_clock)
        )
        if not should_run:
            self._stop_shimmer()
            return
        # Re-resolve window_frame_clock if widget was recently mounted into a window.
        if self._shimmer_clock is None:
            self._shimmer_clock = _bind_frame_clock(self, self._on_shimmer_frame)
        elif callable(_window_frame_clock):
            win_clk = _window_frame_clock(self)
            cur_clk = getattr(self._shimmer_clock, "_clock", None)
            if win_clk is not None and win_clk is not cur_clk:
                self._shimmer_clock.close()
                self._shimmer_clock = _bind_frame_clock(self, self._on_shimmer_frame)
        self._shimmer_active = True
        self._push_delegate_shimmer()
        self._shimmer_clock.set_active(True)

    def _on_shimmer_frame(self, now: float) -> None:
        if self._shut or not self.isVisible() or not self._motion_allowed():
            self._stop_shimmer()
            return
        skel_rows = self._skeleton_rows()
        if not skel_rows:
            self._stop_shimmer()
            return
        self._shimmer_phase = -0.35 + ((float(now) / 1.35) % 1.0) * 1.70
        self._push_delegate_shimmer()
        try:
            self.repaint_visible_rows(skel_rows, pad=2)
        except RuntimeError:
            self._stop_shimmer()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_shimmer_state()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_shimmer()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_shimmer()
        super().closeEvent(event)

    def shutdown(self) -> None:
        self._shut = True
        self._stop_shimmer()
        clk = self._shimmer_clock
        self._shimmer_clock = None
        if clk is not None:
            try:
                clk.close()
            except Exception:
                pass
        self._disconnect_shimmer_model()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass

    def apply_theme(self) -> None:
        if getattr(self, "_shut", False):
            return
        try:
            dlg = self.itemDelegate()
            if dlg is not None and hasattr(dlg, "apply_theme"):
                dlg.apply_theme()
            self._sync_shimmer_state()
            vp = self.viewport()
            if vp is not None:
                vis_rect = self.visible_viewport_rect()
                if vis_rect.isValid() and not vis_rect.isEmpty():
                    vp.update(vis_rect)
                else:
                    vp.update()
            self.update()
        except RuntimeError:
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()

    def wheelEvent(self, event) -> None:  # noqa: N802
        # Never trap mouse wheel inside the grid; let the full-page QScrollArea scroll smoothly!
        event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        super().mouseMoveEvent(event)
        dlg = self.itemDelegate()
        if hasattr(dlg, "set_hover_pos"):
            pos = event.position()
            dlg.set_hover_pos(pos)
            idx = self.indexAt(pos.toPoint())
            dirty: list[QModelIndex] = []
            if self._last_hover_index.isValid():
                prev_idx = QModelIndex(self._last_hover_index)
                if prev_idx != idx:
                    dirty.append(prev_idx)
            if idx.isValid():
                dirty.append(idx)
            if dirty:
                self.repaint_visible_rows(dirty, pad=4)
            self._last_hover_index = QPersistentModelIndex(idx) if idx.isValid() else QPersistentModelIndex()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        dlg = self.itemDelegate()
        if hasattr(dlg, "set_hover_pos"):
            dlg.set_hover_pos(None)
            if self._last_hover_index.isValid():
                prev_idx = QModelIndex(self._last_hover_index)
                self._last_hover_index = QPersistentModelIndex()
                self.repaint_visible_rows((prev_idx,), pad=4)
                return
            vp = self.viewport()
            if vp is not None:
                vis_rect = self.visible_viewport_rect()
                if vis_rect.isValid() and not vis_rect.isEmpty():
                    vp.update(vis_rect)

    def sync_height(self) -> int:
        m = self.model()
        cnt = m.rowCount() if m is not None else 0
        gs = self.gridSize()
        cell_w = max(120, gs.width() if gs.isValid() and gs.width() > 0 else (_CARD_W + 6))
        cell_h = max(160, gs.height() if gs.isValid() and gs.height() > 0 else (_CARD_H + 6))
        avail_w = max(cell_w, self.viewport().width() or self.width() or (cell_w * 5))
        cols = max(1, avail_w // cell_w)
        rows = max(1, (cnt + cols - 1) // cols) if cnt > 0 else 1
        needed = max(320, rows * cell_h + 16)
        if needed != self._last_height:
            self._last_height = needed
            self.setFixedHeight(needed)
            self.updateGeometry()
            self.height_changed.emit(needed)
        return needed

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.sync_height()


CinemaPosterWall = _AutoHeightPosterListView

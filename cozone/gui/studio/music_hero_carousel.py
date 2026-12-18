"""QQ Music-inspired 3D peek cover hero banner carousel for the music workspace."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import math
from typing import Any

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QPointF,
    QRect,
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
    QFontMetricsF,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .motion import lerp_color, scaled_duration
from .theme import (
    DARK_THEMES,
    ensure_wcag_contrast,
    mono_font,
    relative_luminance,
    resolve_studio_theme,
    resolved_tokens,
    studio_icon,
    studio_theme,
    wcag_contrast_ratio,
)
from .widgets import _bind_theme_changed

AUTO_ROTATE_INTERVAL_MS: int = 5500
TRANSITION_DURATION_MS: int = 280
PEEK_HEIGHT_RATIO: float = 0.84
MIN_CONTRAST_RATIO: float = 4.5
_SAFE_TITLE_RATIO: float = 7.0
_SAFE_SUBTITLE_RATIO: float = 4.7
_DOT_INACTIVE_W: int = 8
_DOT_ACTIVE_W: int = 26
_DOT_H: int = 8

# Curated audiophile HSL accent seeds used only before a real HD cover/mosaic arrives.
_FALLBACK_SEED_HSL: tuple[tuple[float, float, float], ...] = (
    (0.61, 0.54, 0.46),  # deep sapphire cobalt
    (0.09, 0.56, 0.48),  # warm champagne amber
    (0.95, 0.50, 0.46),  # velvet crimson rose
    (0.45, 0.50, 0.42),  # acoustic emerald jade
    (0.74, 0.48, 0.48),  # smoked amethyst violet
    (0.53, 0.52, 0.44),  # oceanic teal slate
    (0.06, 0.50, 0.45),  # burnished studio copper
    (0.58, 0.46, 0.46),  # evening indigo steel
)


def _seed_digest(seed_key: str) -> bytes:
    clean = str(seed_key or "hero_acoustic_default").strip() or "hero_acoustic_default"
    return hashlib.sha256(clean.encode("utf-8")).digest()


def _seed_fallback_color(seed_key: str) -> QColor:
    """Return a deterministic tasteful chromatic seed color for banners without live art yet."""
    digest = _seed_digest(seed_key)
    hue, sat, light = _FALLBACK_SEED_HSL[digest[0] % len(_FALLBACK_SEED_HSL)]
    hue_jitter = ((digest[1] / 255.0) - 0.5) * 0.04
    out = QColor.fromHslF((hue + hue_jitter) % 1.0, sat, light, 1.0)
    return QColor(out.red(), out.green(), out.blue(), 255)


@dataclass
class HeroBannerItem:
    """Data payload for one hero carousel slide."""

    banner_id: str
    title: str
    subtitle: str
    badge_text: str
    cta_play_text: str = "立即无损播放"
    cta_open_text: str = "查看专题"
    cover_url: str = ""
    accent_hint: str = ""
    payload: Any = None


def _rgb_css(color: QColor) -> str:
    return f"rgb({color.red()}, {color.green()}, {color.blue()})"


def _rgba_css(color: QColor, alpha: float) -> str:
    a = max(0.0, min(1.0, float(alpha)))
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {a:.3f})"


def _blend_colors(base: QColor, tint: QColor, weight: float) -> QColor:
    w = max(0.0, min(1.0, float(weight)))
    inv = 1.0 - w
    return QColor(
        max(0, min(255, int(round(base.red() * inv + tint.red() * w)))),
        max(0, min(255, int(round(base.green() * inv + tint.green() * w)))),
        max(0, min(255, int(round(base.blue() * inv + tint.blue() * w)))),
        255,
    )


def _alpha_over(fg: QColor, bg: QColor) -> QColor:
    a = max(0.0, min(1.0, fg.alpha() / 255.0))
    inv = 1.0 - a
    return QColor(
        max(0, min(255, int(round(fg.red() * a + bg.red() * inv)))),
        max(0, min(255, int(round(fg.green() * a + bg.green() * inv)))),
        max(0, min(255, int(round(fg.blue() * a + bg.blue() * inv)))),
        255,
    )


def extract_average_color(
    source: QImage | QPixmap | None,
    *,
    fallback_hint: str = "",
    fallback_color: QColor | None = None,
) -> QColor:
    """Extract a stable dominant accent color from a cover/mosaic QImage or QPixmap."""
    img: QImage | None = None
    if isinstance(source, QPixmap) and not source.isNull():
        img = source.toImage()
    elif isinstance(source, QImage) and not source.isNull():
        img = source

    if img is not None and not img.isNull() and img.width() > 0 and img.height() > 0:
        sample = img.scaled(16, 16, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        if sample.format() != QImage.Format_RGBA8888:
            sample = sample.convertToFormat(QImage.Format_RGBA8888)
        w, h = sample.width(), sample.height()
        buckets_r = [0.0] * 12
        buckets_g = [0.0] * 12
        buckets_b = [0.0] * 12
        buckets_w = [0.0] * 12
        chromatic_n = 0.0
        plain_r = 0.0
        plain_g = 0.0
        plain_b = 0.0
        plain_n = 0.0
        for y in range(h):
            for x in range(w):
                c = sample.pixelColor(x, y)
                if c.alpha() < 24:
                    continue
                r, g, b = float(c.red()), float(c.green()), float(c.blue())
                plain_r += r
                plain_g += g
                plain_b += b
                plain_n += 1.0
                mx = max(r, g, b)
                mn = min(r, g, b)
                chroma = (mx - mn) / 255.0
                if chroma < 0.08:
                    continue
                hue_f = c.hslHueF()
                if hue_f < 0.0:
                    continue
                sector = int(hue_f * 12.0) % 12
                luma = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
                mid_pref = max(0.35, 1.0 - 0.55 * abs(luma - 0.48))
                wt = (0.25 + chroma * 2.2) * mid_pref
                buckets_r[sector] += r * wt
                buckets_g[sector] += g * wt
                buckets_b[sector] += b * wt
                buckets_w[sector] += wt
                chromatic_n += 1.0

        # Use dominant hue family when the artwork carries meaningful chroma (avoids mosaic gray cancel)
        if plain_n > 0.0 and chromatic_n >= max(1.0, plain_n * 0.06):
            best_s = max(
                range(12),
                key=lambda s: buckets_w[s] + 0.35 * (buckets_w[(s - 1) % 12] + buckets_w[(s + 1) % 12]),
            )
            pool_r = 0.0
            pool_g = 0.0
            pool_b = 0.0
            pool_w = 0.0
            for offset, scale in ((0, 1.0), (-1, 0.45), (1, 0.45)):
                idx = (best_s + offset) % 12
                bw = buckets_w[idx]
                if bw > 1e-6:
                    pool_r += buckets_r[idx] * scale
                    pool_g += buckets_g[idx] * scale
                    pool_b += buckets_b[idx] * scale
                    pool_w += bw * scale
            if pool_w > 1e-6:
                return QColor(
                    max(0, min(255, int(round(pool_r / pool_w)))),
                    max(0, min(255, int(round(pool_g / pool_w)))),
                    max(0, min(255, int(round(pool_b / pool_w)))),
                    255,
                )

        if plain_n > 0.0:
            return QColor(
                max(0, min(255, int(round(plain_r / plain_n)))),
                max(0, min(255, int(round(plain_g / plain_n)))),
                max(0, min(255, int(round(plain_b / plain_n)))),
                255,
            )

    if fallback_hint:
        hint_c = QColor(str(fallback_hint).strip())
        if hint_c.isValid():
            return QColor(hint_c.red(), hint_c.green(), hint_c.blue(), 255)

    if fallback_color is not None and fallback_color.isValid():
        return QColor(fallback_color.red(), fallback_color.green(), fallback_color.blue(), 255)

    return QColor(studio_theme.token("accent"))


def _calibrate_tint_for_theme(raw_color: QColor, *, is_dark: bool) -> QColor:
    """Clamp raw cover color lightness/saturation to a refined glass range per theme polarity."""
    c = QColor(raw_color)
    if not c.isValid():
        c = QColor(studio_theme.token("accent"))
    h, s, l, _a = c.getHslF()
    if h < 0.0:
        h = 0.62
        s = 0.14
    if is_dark:
        s_clamped = min(0.64, max(0.14, s))
        l_clamped = min(0.42, max(0.19, l))
    else:
        s_clamped = min(0.50, max(0.10, s))
        l_clamped = min(0.92, max(0.77, l))
    out = QColor.fromHslF(h, s_clamped, l_clamped, 1.0)
    return QColor(out.red(), out.green(), out.blue(), 255)


def _safe_ambient_stop(
    base_surface: QColor,
    tint_color: QColor,
    initial_weight: float,
    text_fg: QColor,
    muted_fg: QColor,
) -> QColor:
    """Blend ``tint_color`` over ``base_surface`` while preserving >= 4.5:1 text & muted contrast."""
    cand = _blend_colors(base_surface, tint_color, initial_weight)
    if (
        wcag_contrast_ratio(text_fg, cand) >= _SAFE_TITLE_RATIO
        and wcag_contrast_ratio(muted_fg, cand) >= _SAFE_SUBTITLE_RATIO
    ):
        return cand

    lo = 0.0
    hi = max(0.0, min(1.0, float(initial_weight)))
    best = QColor(base_surface)
    for _ in range(14):
        mid = (lo + hi) * 0.5
        probe = _blend_colors(base_surface, tint_color, mid)
        if (
            wcag_contrast_ratio(text_fg, probe) >= _SAFE_TITLE_RATIO
            and wcag_contrast_ratio(muted_fg, probe) >= _SAFE_SUBTITLE_RATIO
        ):
            best = probe
            lo = mid
        else:
            hi = mid
    return best


def compute_ambient_palette(
    cover_color: QColor,
    *,
    theme_key: str | None = None,
    accent_key: str | None = None,
) -> dict[str, QColor]:
    """Compute WCAG-verified ambient gradient stops, glow, badge, and text colors for a hero card."""
    resolved = resolve_studio_theme(theme_key) if theme_key else studio_theme.name
    acc = accent_key if accent_key is not None else studio_theme.accent_key
    t = resolved_tokens(resolved, acc)
    is_dark = resolved in DARK_THEMES

    base_surface = QColor(t["surface"])
    base_card = QColor(t["card"])
    # Subtle card lift over surface while staying faithful to theme surface
    anchor = _blend_colors(base_surface, base_card, 0.45)
    raw_text = QColor(t["text"])
    raw_muted = QColor(t["muted"])
    calibrated = _calibrate_tint_for_theme(cover_color, is_dark=is_dark)

    stop_left = _safe_ambient_stop(anchor, calibrated, 0.38 if is_dark else 0.32, raw_text, raw_muted)
    stop_mid = _safe_ambient_stop(anchor, calibrated, 0.22 if is_dark else 0.18, raw_text, raw_muted)
    stop_right = _safe_ambient_stop(anchor, calibrated, 0.09 if is_dark else 0.07, raw_text, raw_muted)

    # Radial glow sits under the album cover on the left, softly fading before text
    glow_color = QColor(calibrated)
    glow_color.setAlpha(64 if is_dark else 46)
    worst_glow_bg = _alpha_over(glow_color, stop_left)

    all_bgs = (stop_left, stop_mid, stop_right, worst_glow_bg)
    title_fg = ensure_wcag_contrast(raw_text, all_bgs, min_ratio=7.0, fallback_hex=t["text"])
    subtitle_fg = ensure_wcag_contrast(raw_muted, all_bgs, min_ratio=4.6, fallback_hex=t["text"])
    counter_fg = ensure_wcag_contrast(QColor(t["subtle"]), all_bgs, min_ratio=4.6, fallback_hex=t["text"])

    badge_bg = _blend_colors(QColor(t["card2"]), calibrated, 0.28 if is_dark else 0.22)
    badge_fg = ensure_wcag_contrast(QColor(t["text"]), badge_bg, min_ratio=5.2, fallback_hex=t["text"])
    badge_border = _blend_colors(QColor(t["border_strong"]), calibrated, 0.35)

    border_col = _blend_colors(QColor(t["border_strong"]), calibrated, 0.30 if is_dark else 0.24)

    pri_bg, pri_hov, pri_prs, pri_fg = _primary_button_colors(t)
    sec_bg = _blend_colors(QColor(t["card2"]), stop_mid, 0.36)
    sec_hov = QColor(t["hover"])
    sec_prs = QColor(t["pressed"])
    sec_fg = ensure_wcag_contrast(QColor(t["text"]), (sec_bg, sec_hov, sec_prs), min_ratio=4.8)
    sec_border = _blend_colors(QColor(t["border_strong"]), calibrated, 0.20)

    return {
        "stop_left": stop_left,
        "stop_mid": stop_mid,
        "stop_right": stop_right,
        "glow": glow_color,
        "worst_glow_bg": worst_glow_bg,
        "title_fg": title_fg,
        "subtitle_fg": subtitle_fg,
        "counter_fg": counter_fg,
        "badge_bg": badge_bg,
        "badge_fg": badge_fg,
        "badge_border": badge_border,
        "border": border_col,
        "tint": calibrated,
        "cta_primary_bg": pri_bg,
        "cta_primary_hover": pri_hov,
        "cta_primary_pressed": pri_prs,
        "cta_primary_fg": pri_fg,
        "cta_secondary_bg": sec_bg,
        "cta_secondary_hover": sec_hov,
        "cta_secondary_pressed": sec_prs,
        "cta_secondary_fg": sec_fg,
        "cta_secondary_border": sec_border,
    }


def _nudge_bg_for_contrast(bg: QColor, fg: QColor, target: QColor, *, min_ratio: float = 4.8) -> QColor:
    """Gently nudge ``bg`` toward ``target`` (or away from ``fg``) until contrast >= ``min_ratio``."""
    if wcag_contrast_ratio(fg, bg) >= min_ratio:
        return bg
    anchor = QColor(target)
    if wcag_contrast_ratio(fg, anchor) < min_ratio:
        anchor = QColor(255, 255, 255) if relative_luminance(fg) < 0.25 else QColor(0, 0, 0)
    lo, hi = 0.0, 1.0
    best = anchor
    for _ in range(14):
        mid = (lo + hi) * 0.5
        probe = _blend_colors(bg, anchor, mid)
        if wcag_contrast_ratio(fg, probe) >= min_ratio:
            best = probe
            hi = mid
        else:
            lo = mid
    return best


def _primary_button_colors(tokens: dict[str, str]) -> tuple[QColor, QColor, QColor, QColor]:
    """Return (bg, hover_bg, pressed_bg, contrast_verified_fg) for primary CTA across all 4 themes."""
    bg = QColor(tokens["accent"])
    hov = QColor(tokens["accent_hover"])
    prs = QColor(tokens["accent_pressed"])
    dark_cand = ensure_wcag_contrast(QColor(tokens["bg"]), bg, min_ratio=4.8)
    light_cand = ensure_wcag_contrast(QColor(tokens["card"]), bg, min_ratio=4.8)
    dark_score = min(wcag_contrast_ratio(dark_cand, c) for c in (bg, hov, prs))
    light_score = min(wcag_contrast_ratio(light_cand, c) for c in (bg, hov, prs))
    fg = dark_cand if dark_score >= light_score else light_cand
    bg = _nudge_bg_for_contrast(bg, fg, bg, min_ratio=4.8)
    hov = _nudge_bg_for_contrast(hov, fg, bg, min_ratio=4.8)
    prs = _nudge_bg_for_contrast(prs, fg, bg, min_ratio=4.8)
    return bg, hov, prs, fg


def _wrap_elide_lines(text: str, font: QFont, max_width: int, max_lines: int = 2) -> str:
    """Wrap and elide ``text`` cleanly into at most ``max_lines`` lines without clipping."""
    clean = " ".join(str(text or "").split())
    if not clean or max_width <= 24:
        return clean
    fm = QFontMetrics(font)
    if fm.horizontalAdvance(clean) <= max_width or max_lines <= 1:
        return fm.elidedText(clean, Qt.ElideRight, max_width)

    lines: list[str] = []
    remaining = clean
    while remaining and len(lines) < max_lines:
        if len(lines) == max_lines - 1:
            lines.append(fm.elidedText(remaining, Qt.ElideRight, max_width))
            break
        if fm.horizontalAdvance(remaining) <= max_width:
            lines.append(remaining)
            break
        # Find longest prefix fitting within max_width
        lo, hi = 1, len(remaining)
        fit = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if fm.horizontalAdvance(remaining[:mid]) <= max_width:
                fit = mid
                lo = mid + 1
            else:
                hi = mid - 1
        # Only backtrack to whitespace if splitting the middle of an ASCII word/number
        cut = fit
        if (
            cut < len(remaining)
            and remaining[cut - 1].isascii()
            and remaining[cut - 1].isalnum()
            and remaining[cut].isascii()
            and remaining[cut].isalnum()
        ):
            sp = remaining.rfind(" ", 0, cut)
            if sp >= max(1, cut // 2):
                cut = sp
        lines.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return "\n".join(lines)


def _analogous_tint(tint: QColor, *, shift: float, is_dark: bool) -> QColor:
    """Derive a harmonious analogous prism accent color from ``tint``."""
    h, s, l, _a = tint.getHslF()
    if h < 0.0:
        h = 0.62
        s = 0.28
    h2 = (h + shift) % 1.0
    s2 = min(0.72, max(0.24, s + 0.08))
    l2 = min(0.66, max(0.36, l + 0.12)) if is_dark else min(0.62, max(0.34, l - 0.28))
    out = QColor.fromHslF(h2, s2, l2, 1.0)
    return QColor(out.red(), out.green(), out.blue(), 255)


def _paint_textfree_acoustic_cover(
    painter: QPainter,
    rect: QRectF,
    *,
    seed_key: str,
    tint: QColor,
    tokens: dict[str, str],
    is_dark: bool,
) -> None:
    """Paint pure text-free vinyl, concentric acoustic prism, and waveform artwork.

    Strictly renders geometric/painterly visuals only — zero text glyphs, zero repeated
    banner titles or subtitles inside the cover artwork.
    """
    side = min(rect.width(), rect.height())
    if side < 8.0:
        return

    digest = _seed_digest(seed_key)
    motif = digest[0] % 3
    hue_shift = 0.09 if (digest[2] % 2 == 0) else -0.09
    prism_col = _analogous_tint(tint, shift=hue_shift, is_dark=is_dark)

    # 1) Theme-aware multi-stop studio lacquer / frosted gallery backdrop
    if is_dark:
        c_top = _blend_colors(QColor(tokens["card2"]), tint, 0.52)
        c_mid = _blend_colors(QColor(tokens["card"]), prism_col, 0.34)
        c_bot = _blend_colors(QColor(tokens["bg"]), tint, 0.22)
        ink_col = QColor(tokens["text"])
        hi_col = _blend_colors(QColor(tokens["text"]), tint, 0.28)
    else:
        c_top = _blend_colors(QColor(tokens["card"]), tint, 0.36)
        c_mid = _blend_colors(QColor(tokens["surface"]), prism_col, 0.24)
        c_bot = _blend_colors(QColor(tokens["card2"]), tint, 0.32)
        ink_col = _blend_colors(QColor(tokens["text"]), tint, 0.34)
        hi_col = QColor(tokens["card"])

    bg_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    bg_grad.setColorAt(0.0, c_top)
    bg_grad.setColorAt(0.54, c_mid)
    bg_grad.setColorAt(1.0, c_bot)
    painter.fillRect(rect, bg_grad)

    # 2) Dual prismatic radial blooms for atmospheric depth
    b1_x = rect.x() + rect.width() * (0.24 + (digest[3] % 20) * 0.01)
    b1_y = rect.y() + rect.height() * (0.22 + (digest[4] % 18) * 0.01)
    rg1 = QRadialGradient(QPointF(b1_x, b1_y), side * 0.74)
    g1_0 = QColor(tint)
    g1_0.setAlpha(96 if is_dark else 72)
    g1_1 = QColor(g1_0)
    g1_1.setAlpha(0)
    rg1.setColorAt(0.0, g1_0)
    rg1.setColorAt(1.0, g1_1)
    painter.setPen(Qt.NoPen)
    painter.setBrush(rg1)
    painter.drawRect(rect)

    b2_x = rect.x() + rect.width() * (0.76 - (digest[5] % 16) * 0.01)
    b2_y = rect.y() + rect.height() * (0.78 - (digest[6] % 16) * 0.01)
    rg2 = QRadialGradient(QPointF(b2_x, b2_y), side * 0.68)
    g2_0 = QColor(prism_col)
    g2_0.setAlpha(86 if is_dark else 62)
    g2_1 = QColor(g2_0)
    g2_1.setAlpha(0)
    rg2.setColorAt(0.0, g2_0)
    rg2.setColorAt(1.0, g2_1)
    painter.setBrush(rg2)
    painter.drawRect(rect)

    cx = rect.center().x()
    cy = rect.center().y()

    if motif == 0:
        # Motif 0: Precision Vinyl Disc + Anisotropic Sheen + Minimalist Tonearm + Micro Spectrum
        disc_cx = cx - side * 0.03
        disc_cy = rect.y() + rect.height() * 0.45
        disc_r = side * 0.37

        # Soft ambient shadow under vinyl disc
        sh_col = QColor(tokens["bg"] if is_dark else tokens["text"])
        sh_col.setAlpha(95 if is_dark else 36)
        painter.setPen(Qt.NoPen)
        painter.setBrush(sh_col)
        painter.drawEllipse(QPointF(disc_cx + 1.5, disc_cy + 2.5), disc_r * 1.02, disc_r * 1.02)

        # Vinyl body
        vinyl_base = _blend_colors(QColor(tokens["bg"]), tint, 0.16) if is_dark else _blend_colors(QColor(tokens["text"]), tint, 0.24)
        vinyl_edge = _blend_colors(vinyl_base, prism_col, 0.22)
        v_grad = QRadialGradient(QPointF(disc_cx - disc_r * 0.28, disc_cy - disc_r * 0.28), disc_r * 1.35)
        v_grad.setColorAt(0.0, vinyl_edge)
        v_grad.setColorAt(1.0, vinyl_base)
        painter.setBrush(v_grad)
        painter.drawEllipse(QPointF(disc_cx, disc_cy), disc_r, disc_r)

        # Anisotropic diagonal sheen across vinyl grooves
        painter.save()
        disc_clip = QPainterPath()
        disc_clip.addEllipse(QPointF(disc_cx, disc_cy), disc_r, disc_r)
        painter.setClipPath(disc_clip, Qt.IntersectClip)
        sheen = QLinearGradient(
            QPointF(disc_cx - disc_r, disc_cy - disc_r),
            QPointF(disc_cx + disc_r, disc_cy + disc_r),
        )
        sh_clear = QColor(hi_col)
        sh_clear.setAlpha(0)
        sh_peak = QColor(hi_col)
        sh_peak.setAlpha(68 if is_dark else 84)
        sheen.setColorAt(0.0, sh_clear)
        sheen.setColorAt(0.38, sh_clear)
        sheen.setColorAt(0.50, sh_peak)
        sheen.setColorAt(0.62, sh_clear)
        sheen.setColorAt(1.0, sh_clear)
        painter.fillRect(QRectF(disc_cx - disc_r, disc_cy - disc_r, disc_r * 2.0, disc_r * 2.0), sheen)
        painter.restore()

        # Fine concentric micro-grooves
        painter.setBrush(Qt.NoBrush)
        for idx, ratio in enumerate((0.92, 0.82, 0.72, 0.62, 0.52, 0.42)):
            g_col = QColor(hi_col if idx % 2 == 0 else ink_col)
            g_col.setAlpha((46 if is_dark else 58) - idx * 4)
            painter.setPen(QPen(g_col, max(0.75, side * 0.0055)))
            painter.drawEllipse(QPointF(disc_cx, disc_cy), disc_r * ratio, disc_r * ratio)

        # Brushed accent center label + crisp spindle hole (zero text!)
        lbl_r = disc_r * 0.30
        lbl_grad = QLinearGradient(
            QPointF(disc_cx - lbl_r, disc_cy - lbl_r),
            QPointF(disc_cx + lbl_r, disc_cy + lbl_r),
        )
        lbl_grad.setColorAt(0.0, _blend_colors(tint, hi_col, 0.24))
        lbl_grad.setColorAt(1.0, prism_col)
        painter.setPen(Qt.NoPen)
        painter.setBrush(lbl_grad)
        painter.drawEllipse(QPointF(disc_cx, disc_cy), lbl_r, lbl_r)

        ring_col = QColor(hi_col)
        ring_col.setAlpha(155 if is_dark else 190)
        painter.setPen(QPen(ring_col, max(0.9, side * 0.007)))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(QPointF(disc_cx, disc_cy), lbl_r * 0.68, lbl_r * 0.68)

        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(tokens["surface"]))
        painter.drawEllipse(QPointF(disc_cx, disc_cy), max(2.4, disc_r * 0.075), max(2.4, disc_r * 0.075))

        # Precision tonearm silhouette in upper-right corner
        piv_x = rect.right() - side * 0.16
        piv_y = rect.top() + side * 0.18
        tip_x = disc_cx + disc_r * 0.62
        tip_y = disc_cy + disc_r * 0.34
        arm_col = QColor(hi_col if is_dark else ink_col)
        arm_col.setAlpha(165 if is_dark else 150)
        painter.setPen(QPen(arm_col, max(1.6, side * 0.014), Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(QPointF(piv_x, piv_y), QPointF(tip_x, tip_y))
        painter.setPen(Qt.NoPen)
        painter.setBrush(arm_col)
        painter.drawEllipse(QPointF(piv_x, piv_y), max(3.6, side * 0.036), max(3.6, side * 0.036))
        painter.setBrush(QColor(tokens["surface"]))
        painter.drawEllipse(QPointF(piv_x, piv_y), max(1.6, side * 0.015), max(1.6, side * 0.015))

        # Subtle micro acoustic waveform bars along the lower margin
        bar_n = 11
        bar_span = rect.width() * 0.62
        bar_x0 = cx - bar_span * 0.5
        bar_step = bar_span / float(bar_n)
        bar_w = max(2.0, bar_step * 0.44)
        base_y = rect.bottom() - side * 0.095
        for bi in range(bar_n):
            u = (bi + 0.5) / float(bar_n)
            env = math.sin(u * math.pi)
            h_frac = 0.028 + 0.064 * env * (0.45 + 0.55 * abs(math.sin(u * math.pi * 2.3 + digest[7] * 0.05)))
            bh = max(3.0, side * h_frac)
            bx = bar_x0 + bi * bar_step + (bar_step - bar_w) * 0.5
            bc = QColor(hi_col if is_dark else ink_col)
            bc.setAlpha(int(88 + 90 * env))
            painter.setBrush(bc)
            painter.drawRoundedRect(QRectF(bx, base_y - bh, bar_w, bh), bar_w * 0.5, bar_w * 0.5)

    elif motif == 1:
        # Motif 1: Concentric Acoustic Prism + Multi-Harmonic Studio Waveforms
        focal_x = rect.x() + rect.width() * (0.48 + ((digest[7] % 11) - 5) * 0.015)
        focal_y = rect.y() + rect.height() * 0.42

        # Layered translucent geometric prism diamonds
        for p_idx, (scale, angle_deg, alpha_d, alpha_l) in enumerate((
            (0.36, 14.0, 48, 38),
            (0.25, -18.0, 62, 52),
            (0.15, 28.0, 80, 68),
        )):
            rad = side * scale
            ang = math.radians(angle_deg + (digest[8] % 24) - 12.0)
            pts = []
            for k in range(4):
                theta = ang + k * (math.pi * 0.5)
                rx = rad * (1.0 if k % 2 == 0 else 0.72)
                pts.append(QPointF(focal_x + math.cos(theta) * rx, focal_y + math.sin(theta) * rx))
            poly = QPolygonF(pts)
            p_grad = QLinearGradient(pts[0], pts[2])
            pc0 = QColor(tint if p_idx % 2 == 0 else prism_col)
            pc0.setAlpha(alpha_d if is_dark else alpha_l)
            pc1 = QColor(hi_col)
            pc1.setAlpha((alpha_d // 2) if is_dark else (alpha_l // 2))
            p_grad.setColorAt(0.0, pc0)
            p_grad.setColorAt(1.0, pc1)
            painter.setBrush(p_grad)
            edge_c = QColor(hi_col if is_dark else ink_col)
            edge_c.setAlpha(64 if is_dark else 54)
            painter.setPen(QPen(edge_c, max(0.85, side * 0.006)))
            painter.drawPolygon(poly)

        # Concentric acoustic resonance rings
        painter.setBrush(Qt.NoBrush)
        for idx, frac in enumerate((0.16, 0.26, 0.37, 0.49)):
            rc = QColor(hi_col if idx % 2 == 0 else prism_col)
            rc.setAlpha((62 if is_dark else 58) - idx * 9)
            painter.setPen(QPen(rc, max(0.85, side * 0.006)))
            painter.drawEllipse(QPointF(focal_x, focal_y), side * frac, side * frac)

        # Central luminous acoustic prism orb
        painter.setPen(Qt.NoPen)
        orb_r = max(5.0, side * 0.075)
        orb_g = QRadialGradient(QPointF(focal_x - orb_r * 0.3, focal_y - orb_r * 0.3), orb_r * 1.4)
        o0 = QColor(hi_col)
        o0.setAlpha(215 if is_dark else 230)
        o1 = QColor(tint)
        o1.setAlpha(180 if is_dark else 150)
        orb_g.setColorAt(0.0, o0)
        orb_g.setColorAt(1.0, o1)
        painter.setBrush(orb_g)
        painter.drawEllipse(QPointF(focal_x, focal_y), orb_r, orb_r)

        # 3 layered smooth multi-harmonic studio waveforms across lower-mid stage
        phase0 = (digest[9] / 255.0) * math.tau
        freq = 1.85 + (digest[10] % 7) * 0.16
        samples = 44
        wave_y0 = rect.y() + rect.height() * 0.68
        for w_idx, (amp_f, y_off, lw_f, alpha_d, alpha_l) in enumerate((
            (0.095, -0.03, 0.010, 74, 62),
            (0.075, 0.01, 0.014, 172, 152),
            (0.048, 0.05, 0.009, 96, 82),
        )):
            path = QPainterPath()
            amp = side * amp_f
            yc = wave_y0 + side * y_off
            ph = phase0 + w_idx * 1.15
            for si in range(samples + 1):
                u = si / float(samples)
                x = rect.x() + u * rect.width()
                env = math.sin(u * math.pi) ** 0.75
                y = (
                    yc
                    + math.sin(u * math.tau * freq + ph) * amp * env
                    + math.cos(u * math.tau * (freq * 0.5) - ph * 0.65) * (amp * 0.38) * env
                )
                if si == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)
            if w_idx == 1:
                fill_path = QPainterPath(path)
                fill_path.lineTo(rect.right(), rect.bottom())
                fill_path.lineTo(rect.left(), rect.bottom())
                fill_path.closeSubpath()
                wf_grad = QLinearGradient(0.0, yc - amp, 0.0, rect.bottom())
                wf0 = QColor(tint)
                wf0.setAlpha(68 if is_dark else 52)
                wf1 = QColor(tint)
                wf1.setAlpha(0)
                wf_grad.setColorAt(0.0, wf0)
                wf_grad.setColorAt(1.0, wf1)
                painter.setPen(Qt.NoPen)
                painter.setBrush(wf_grad)
                painter.drawPath(fill_path)
            wc = QColor(hi_col if w_idx == 1 else (prism_col if w_idx == 0 else ink_col))
            wc.setAlpha(alpha_d if is_dark else alpha_l)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(wc, max(1.0, side * lw_f), Qt.SolidLine, Qt.RoundCap))
            painter.drawPath(path)

    else:
        # Motif 2: Acoustic Horizon Equalizer + Floating Concentric Prism Halo
        halo_cx = cx
        halo_cy = rect.y() + rect.height() * 0.36
        halo_r = side * 0.25

        # Subtle floating concentric rings behind equalizer
        painter.setBrush(Qt.NoBrush)
        for idx, ratio in enumerate((1.36, 1.05, 0.76, 0.46)):
            rc = QColor(prism_col if idx % 2 == 0 else hi_col)
            rc.setAlpha((56 if is_dark else 52) - idx * 8)
            painter.setPen(QPen(rc, max(0.85, side * 0.006)))
            painter.drawEllipse(QPointF(halo_cx, halo_cy), halo_r * ratio, halo_r * ratio)

        # Accent arc highlight on outer halo
        arc_col = QColor(hi_col if is_dark else ink_col)
        arc_col.setAlpha(142 if is_dark else 120)
        painter.setPen(QPen(arc_col, max(1.4, side * 0.011), Qt.SolidLine, Qt.RoundCap))
        arc_rect = QRectF(halo_cx - halo_r, halo_cy - halo_r, halo_r * 2.0, halo_r * 2.0)
        start_deg = int((digest[11] % 180) + 15) * 16
        painter.drawArc(arc_rect, start_deg, 118 * 16)

        # Hairline acoustic horizon
        horizon_y = rect.y() + rect.height() * 0.62
        hz_grad = QLinearGradient(rect.left() + side * 0.08, horizon_y, rect.right() - side * 0.08, horizon_y)
        hz0 = QColor(hi_col if is_dark else ink_col)
        hz0.setAlpha(0)
        hz1 = QColor(hi_col if is_dark else ink_col)
        hz1.setAlpha(92 if is_dark else 80)
        hz_grad.setColorAt(0.0, hz0)
        hz_grad.setColorAt(0.5, hz1)
        hz_grad.setColorAt(1.0, hz0)
        painter.setPen(QPen(hz_grad, 1.0))
        painter.drawLine(
            QPointF(rect.left() + side * 0.08, horizon_y),
            QPointF(rect.right() - side * 0.08, horizon_y),
        )

        # Symmetric 15-bar studio spectrum waveform + mirrored soft reflection
        bars = 15
        span = rect.width() * 0.76
        x0 = cx - span * 0.5
        step = span / float(bars)
        bw = max(2.2, step * 0.48)
        phase = (digest[12] / 255.0) * math.tau
        painter.setPen(Qt.NoPen)
        for bi in range(bars):
            u = (bi + 0.5) / float(bars)
            env = math.sin(u * math.pi) ** 0.85
            mod = 0.35 + 0.65 * abs(math.sin(u * math.pi * 3.1 + phase))
            up_h = max(4.0, side * (0.045 + 0.22 * env * mod))
            dn_h = max(2.5, up_h * 0.44)
            bx = x0 + bi * step + (step - bw) * 0.5

            bar_grad = QLinearGradient(bx, horizon_y - up_h, bx, horizon_y)
            bc_top = QColor(hi_col if is_dark else ink_col)
            bc_top.setAlpha(int(140 + 95 * env))
            bc_bot = QColor(tint if bi % 2 == 0 else prism_col)
            bc_bot.setAlpha(int(120 + 95 * env))
            bar_grad.setColorAt(0.0, bc_top)
            bar_grad.setColorAt(1.0, bc_bot)
            painter.setBrush(bar_grad)
            painter.drawRoundedRect(QRectF(bx, horizon_y - up_h - 1.5, bw, up_h), bw * 0.5, bw * 0.5)

            refl_c = QColor(bc_bot)
            refl_c.setAlpha(int((54 if is_dark else 44) * env + 18))
            painter.setBrush(refl_c)
            painter.drawRoundedRect(QRectF(bx, horizon_y + 2.0, bw, dn_h), bw * 0.5, bw * 0.5)

    # 3) Delicate top inner glass specular catchlight across cover sleeve
    catch = QLinearGradient(rect.left() + 8.0, rect.top() + 1.0, rect.right() - 8.0, rect.top() + 1.0)
    cc0 = QColor(hi_col)
    cc0.setAlpha(0)
    cc1 = QColor(hi_col)
    cc1.setAlpha(82 if is_dark else 165)
    catch.setColorAt(0.0, cc0)
    catch.setColorAt(0.5, cc1)
    catch.setColorAt(1.0, cc0)
    painter.setPen(QPen(catch, 1.0))
    painter.drawLine(
        QPointF(rect.left() + 8.0, rect.top() + 1.0),
        QPointF(rect.right() - 8.0, rect.top() + 1.0),
    )


def render_textfree_hero_artwork(
    size: int = 320,
    *,
    seed_key: str = "",
    tint: QColor | None = None,
    theme_key: str | None = None,
    accent_key: str | None = None,
) -> QPixmap:
    """Render standalone high-craft text-free acoustic hero artwork as a square QPixmap."""
    side = max(48, int(size or 320))
    resolved = resolve_studio_theme(theme_key) if theme_key else studio_theme.name
    acc = accent_key if accent_key is not None else studio_theme.accent_key
    tokens = resolved_tokens(resolved, acc)
    is_dark = resolved in DARK_THEMES
    raw_tint = QColor(tint) if (tint is not None and tint.isValid()) else _seed_fallback_color(seed_key)
    calibrated = _calibrate_tint_for_theme(raw_tint, is_dark=is_dark)

    pm = QPixmap(side, side)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    _paint_textfree_acoustic_cover(
        p,
        QRectF(0.0, 0.0, float(side), float(side)),
        seed_key=seed_key,
        tint=calibrated,
        tokens=tokens,
        is_dark=is_dark,
    )
    p.end()
    return pm


def _draw_cover_art(
    painter: QPainter,
    rect: QRectF,
    pixmap: QPixmap | None,
    *,
    tint: QColor,
    title: str = "",
    seed_key: str = "",
    tokens: dict[str, str],
    is_dark: bool,
    radius: float,
    dpr: float,
) -> None:
    """Draw rounded HD album/mosaic artwork or pure text-free acoustic fallback artwork."""
    _ = title  # Never render banner title text inside the cover artwork
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

    clip = QPainterPath()
    clip.addRoundedRect(rect, radius, radius)
    painter.setClipPath(clip)

    if pixmap is not None and not pixmap.isNull():
        eff_dpr = max(1.0, float(dpr or 1.0))
        tw = max(1, int(round(rect.width() * eff_dpr)))
        th = max(1, int(round(rect.height() * eff_dpr)))
        scaled = pixmap.scaled(tw, th, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        scaled.setDevicePixelRatio(eff_dpr)
        sx = (scaled.width() / eff_dpr - rect.width()) * 0.5
        sy = (scaled.height() / eff_dpr - rect.height()) * 0.5
        painter.drawPixmap(QPointF(rect.x() - sx, rect.y() - sy), scaled)

        # Subtle top glass catchlight so real HD covers feel seated in the hero frame
        hi_line = QLinearGradient(rect.left() + 8.0, rect.top() + 0.8, rect.right() - 8.0, rect.top() + 0.8)
        hc0 = QColor(tokens["card"] if not is_dark else tokens["text"])
        hc0.setAlpha(0)
        hc1 = QColor(hc0)
        hc1.setAlpha(52 if is_dark else 96)
        hi_line.setColorAt(0.0, hc0)
        hi_line.setColorAt(0.5, hc1)
        hi_line.setColorAt(1.0, hc0)
        painter.setPen(QPen(hi_line, 1.0))
        painter.drawLine(QPointF(rect.left() + 8.0, rect.top() + 0.8), QPointF(rect.right() - 8.0, rect.top() + 0.8))
    else:
        _paint_textfree_acoustic_cover(
            painter,
            rect,
            seed_key=seed_key or "hero_acoustic_default",
            tint=tint,
            tokens=tokens,
            is_dark=is_dark,
        )

    painter.setClipping(False)
    rim = QColor(tokens["text"])
    rim.setAlpha(38 if is_dark else 28)
    painter.setPen(QPen(rim, 1.0))
    painter.setBrush(Qt.NoBrush)
    painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
    painter.restore()


class _HeroCoverSleeve(QWidget):
    """Rounded album cover artwork with a subtle vinyl disc peeking from the right edge."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._cover_side: int = 158
        self._vinyl_peek: int = 18
        self.setFixedSize(self._cover_side + self._vinyl_peek, self._cover_side)
        self._pixmap: QPixmap | None = None
        self._title: str = ""
        self._seed_key: str = ""
        self._tint: QColor = QColor(studio_theme.token("accent"))
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark

    def has_real_pixmap(self) -> bool:
        """True when displaying a real loaded album/mosaic QPixmap rather than fallback art."""
        return self._pixmap is not None and not self._pixmap.isNull()

    def set_metrics(self, cover_side: int, vinyl_peek: int = 18) -> None:
        side = max(112, int(cover_side))
        peek = max(10, int(vinyl_peek))
        if side != self._cover_side or peek != self._vinyl_peek:
            self._cover_side = side
            self._vinyl_peek = peek
            self.setFixedSize(side + peek, side)
            self.update()

    def set_content(
        self,
        pixmap: QPixmap | None,
        *,
        title: str = "",
        seed_key: str = "",
        tint: QColor,
        tokens: dict[str, str],
        is_dark: bool,
    ) -> None:
        self._pixmap = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        self._title = str(title or "")
        self._seed_key = str(seed_key or "")
        self._tint = QColor(tint)
        self._tokens = tokens
        self._is_dark = bool(is_dark)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        side = float(self._cover_side)
        cover_rect = QRectF(1.0, 1.0, side - 2.0, side - 2.0)

        # Peeking vinyl disc tucked behind the right edge of the cover sleeve
        disc_r = side * 0.44
        disc_cx = cover_rect.right() - disc_r + float(self._vinyl_peek) - 1.5
        disc_cy = cover_rect.center().y()
        disc_fill = QColor(self._tokens["bg"]) if self._is_dark else QColor(self._tokens["text"])
        disc_fill = _blend_colors(disc_fill, self._tint, 0.16)
        p.setPen(Qt.NoPen)
        p.setBrush(disc_fill)
        p.drawEllipse(QPointF(disc_cx, disc_cy), disc_r, disc_r)

        # Subtle lacquer sheen on peeking vinyl edge
        p.save()
        v_clip = QPainterPath()
        v_clip.addEllipse(QPointF(disc_cx, disc_cy), disc_r, disc_r)
        p.setClipPath(v_clip)
        sheen = QLinearGradient(
            QPointF(disc_cx - disc_r * 0.3, disc_cy - disc_r),
            QPointF(disc_cx + disc_r, disc_cy + disc_r * 0.6),
        )
        sc0 = QColor(self._tokens["card"] if not self._is_dark else self._tokens["text"])
        sc0.setAlpha(0)
        sc1 = QColor(sc0)
        sc1.setAlpha(42 if self._is_dark else 58)
        sheen.setColorAt(0.0, sc0)
        sheen.setColorAt(0.48, sc1)
        sheen.setColorAt(1.0, sc0)
        p.fillRect(QRectF(disc_cx - disc_r, disc_cy - disc_r, disc_r * 2.0, disc_r * 2.0), sheen)
        p.restore()

        groove_col = QColor(self._tokens["card"] if not self._is_dark else self._tokens["text"])
        groove_col.setAlpha(48 if self._is_dark else 56)
        p.setPen(QPen(groove_col, 0.9))
        p.setBrush(Qt.NoBrush)
        for ratio in (0.90, 0.78, 0.66, 0.54):
            p.drawEllipse(QPointF(disc_cx, disc_cy), disc_r * ratio, disc_r * ratio)

        # Vinyl center label
        p.setPen(Qt.NoPen)
        p.setBrush(self._tint)
        p.drawEllipse(QPointF(disc_cx, disc_cy), disc_r * 0.28, disc_r * 0.28)
        p.setBrush(QColor(self._tokens["surface"]))
        p.drawEllipse(QPointF(disc_cx, disc_cy), max(2.5, disc_r * 0.07), max(2.5, disc_r * 0.07))

        # Subtle contact shadow cast by cover sleeve strictly onto the peeking vinyl disc
        p.save()
        p.setClipPath(v_clip)
        sh_rect = QRectF(cover_rect.right() - 2.0, cover_rect.top(), 9.0, cover_rect.height())
        sh_grad = QLinearGradient(sh_rect.topLeft(), sh_rect.topRight())
        sh0 = QColor(self._tokens["bg"] if self._is_dark else self._tokens["text"])
        sh0.setAlpha(120 if self._is_dark else 58)
        sh1 = QColor(sh0)
        sh1.setAlpha(0)
        sh_grad.setColorAt(0.0, sh0)
        sh_grad.setColorAt(1.0, sh1)
        p.setPen(Qt.NoPen)
        p.setBrush(sh_grad)
        p.drawRect(sh_rect)
        p.restore()

        # Main rounded album cover sleeve in front
        _draw_cover_art(
            p,
            cover_rect,
            self._pixmap,
            tint=self._tint,
            seed_key=self._seed_key,
            tokens=self._tokens,
            is_dark=self._is_dark,
            radius=12.0,
            dpr=self.devicePixelRatioF(),
        )
        p.end()


class _PeekBannerCard(QFrame):
    """Clickable 0.84x flanking peek preview card with cover art and depth dimming."""

    clicked = Signal()

    def __init__(self, side: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._side = "left" if side == "left" else "right"
        self.setObjectName("heroLeftPeek" if self._side == "left" else "heroRightPeek")
        self.setProperty("ignore_overlap", True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setToolTip("切换上一张" if self._side == "left" else "切换下一张")
        self.setAccessibleName("上一张专题预览" if self._side == "left" else "下一张专题预览")
        self._item: HeroBannerItem | None = None
        self._pixmap: QPixmap | None = None
        self._scaled_cache_key: tuple[int, int, int, float] | None = None
        self._scaled_cache_pm: QPixmap | None = None
        self._ambient: dict[str, QColor] = compute_ambient_palette(QColor(studio_theme.token("accent")))
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark
        self._hovered: bool = False
        self._visible_strip_px: int = 110

    def set_visible_strip(self, px: int) -> None:
        self._visible_strip_px = max(48, int(px))

    def set_banner(
        self,
        item: HeroBannerItem | None,
        pixmap: QPixmap | None,
        ambient: dict[str, QColor],
        tokens: dict[str, str],
        *,
        is_dark: bool,
    ) -> None:
        self._item = item
        new_pm = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        if new_pm is not self._pixmap:
            self._pixmap = new_pm
            self._scaled_cache_key = None
            self._scaled_cache_pm = None
        self._ambient = ambient
        self._tokens = tokens
        self._is_dark = bool(is_dark)
        self.update()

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
        if self._item is None or self.width() < 20 or self.height() < 20:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        rect = QRectF(0.5, 0.5, float(self.width()) - 1.0, float(self.height()) - 1.0)
        radius = 14.0
        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)
        p.setClipPath(clip)

        # Cover artwork or themed ambient card fill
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
            sx = (scaled.width() / dpr - rect.width()) * 0.5
            sy = (scaled.height() / dpr - rect.height()) * 0.5
            p.drawPixmap(QPointF(rect.x() - sx, rect.y() - sy), scaled)
        else:
            _paint_textfree_acoustic_cover(
                p,
                rect,
                seed_key=self._item.banner_id,
                tint=self._ambient["tint"],
                tokens=self._tokens,
                is_dark=self._is_dark,
            )

        # Depth dimming veil so central hero pops forward in 3D hierarchy
        veil_base = QColor(self._tokens["bg"]) if self._is_dark else QColor(self._tokens["surface"])
        veil_alpha = (76 if self._hovered else 112) if self._is_dark else (58 if self._hovered else 92)
        veil = QColor(veil_base)
        veil.setAlpha(veil_alpha)
        p.fillRect(rect, veil)

        # Directional fade toward the center card edge to accentuate recession
        fade_grad = QLinearGradient(
            rect.left(), 0.0, rect.right(), 0.0
        )
        edge_scrim = QColor(self._tokens["bg"])
        edge_scrim.setAlpha(125 if self._is_dark else 65)
        edge_clear = QColor(edge_scrim)
        edge_clear.setAlpha(0)
        if self._side == "left":
            fade_grad.setColorAt(0.0, edge_clear)
            fade_grad.setColorAt(1.0, edge_scrim)
        else:
            fade_grad.setColorAt(0.0, edge_scrim)
            fade_grad.setColorAt(1.0, edge_clear)
        p.fillRect(rect, fade_grad)

        # Bottom caption band confined to the visible outer peek strip
        strip_w = min(float(self._visible_strip_px) - 14.0, rect.width() - 16.0)
        if strip_w >= 44.0:
            band_h = 56.0
            band_rect = QRectF(rect.left(), rect.bottom() - band_h, rect.width(), band_h)
            cap_bg = QColor(self._tokens["surface"])
            cap_bg.setAlpha(238 if self._is_dark else 242)
            band_grad = QLinearGradient(band_rect.topLeft(), band_rect.bottomLeft())
            cap_top = QColor(cap_bg)
            cap_top.setAlpha(0)
            band_grad.setColorAt(0.0, cap_top)
            band_grad.setColorAt(0.42, cap_bg)
            band_grad.setColorAt(1.0, cap_bg)
            p.fillRect(band_rect, band_grad)

            tx = rect.left() + 10.0 if self._side == "left" else rect.right() - 10.0 - strip_w
            text_rect = QRectF(tx, rect.bottom() - 27.0, strip_w, 19.0)
            f = QFont(self.font())
            f.setPointSizeF(8.6)
            f.setWeight(QFont.Weight.DemiBold)
            p.setFont(f)
            fm = QFontMetricsF(f)
            elided = fm.elidedText(self._item.title, Qt.ElideRight, strip_w)
            eff_bg = _alpha_over(cap_bg, veil_base)
            fg = ensure_wcag_contrast(QColor(self._tokens["text"]), eff_bg, min_ratio=4.6)
            p.setPen(fg)
            align = Qt.AlignLeft | Qt.AlignVCenter if self._side == "left" else Qt.AlignRight | Qt.AlignVCenter
            p.drawText(text_rect, align, elided)

        p.setClipping(False)
        border_tok = "accent" if self._hovered else "border_strong"
        bcol = QColor(self._tokens[border_tok])
        bcol.setAlpha(185 if self._hovered else (110 if self._is_dark else 135))
        p.setPen(QPen(bcol, 1.2 if self._hovered else 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, radius, radius)
        p.end()


class _HeroCenterCard(QFrame):
    """Central hero banner card with ambient cover tint, artwork, badge, copy, and CTAs."""

    play_clicked = Signal()
    open_clicked = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("heroCenterCard")
        self._item: HeroBannerItem | None = None
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark
        self._ambient: dict[str, QColor] = compute_ambient_palette(QColor(studio_theme.token("accent")))
        self._compact: bool = False

        root = QHBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(20)
        self._root_layout = root

        self.cover_widget = _HeroCoverSleeve(self)
        root.addWidget(self.cover_widget, 0, Qt.AlignVCenter)

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 2, 0, 2)
        info_col.setSpacing(7)
        self._info_layout = info_col

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)
        self.badge_label = QLabel("", self)
        self.badge_label.setObjectName("heroBadgeLabel")
        self.badge_label.setFixedHeight(22)
        self.badge_label.setAlignment(Qt.AlignCenter)
        self.badge_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.index_label = QLabel("", self)
        self.index_label.setObjectName("heroIndexLabel")
        self.index_label.setFont(mono_font(8.5, bold=True))
        self.index_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        top_row.addWidget(self.badge_label, 0, Qt.AlignVCenter)
        top_row.addStretch(1)
        top_row.addWidget(self.index_label, 0, Qt.AlignVCenter)
        info_col.addLayout(top_row)

        self.title_label = QLabel("", self)
        self.title_label.setObjectName("heroTitleLabel")
        self.title_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.title_label.setWordWrap(False)
        info_col.addWidget(self.title_label)

        self.subtitle_label = QLabel("", self)
        self.subtitle_label.setObjectName("heroSubtitleLabel")
        self.subtitle_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.subtitle_label.setWordWrap(True)
        info_col.addWidget(self.subtitle_label)

        info_col.addStretch(1)

        cta_row = QHBoxLayout()
        cta_row.setContentsMargins(0, 2, 0, 0)
        cta_row.setSpacing(10)

        self.play_btn = QPushButton("立即无损播放", self)
        self.play_btn.setObjectName("heroPlayBtn")
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setFixedHeight(34)
        self.play_btn.setIconSize(QSize(13, 13))
        self.play_btn.setToolTip("播放当前专题")
        self.play_btn.setAccessibleName("立即无损播放")
        self.play_btn.clicked.connect(self.play_clicked.emit)

        self.open_btn = QPushButton("查看专题", self)
        self.open_btn.setObjectName("heroOpenBtn")
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.open_btn.setFixedHeight(34)
        self.open_btn.setIconSize(QSize(13, 13))
        self.open_btn.setToolTip("打开当前专题")
        self.open_btn.setAccessibleName("查看专题")
        self.open_btn.clicked.connect(self.open_clicked.emit)

        cta_row.addWidget(self.play_btn, 0, Qt.AlignLeft | Qt.AlignVCenter)
        cta_row.addWidget(self.open_btn, 0, Qt.AlignLeft | Qt.AlignVCenter)
        cta_row.addStretch(1)
        info_col.addLayout(cta_row)

        root.addLayout(info_col, 1)

    def set_compact(self, compact: bool) -> None:
        want = bool(compact)
        if want == self._compact:
            return
        self._compact = want
        if want:
            self._root_layout.setContentsMargins(16, 14, 16, 14)
            self._root_layout.setSpacing(14)
            self.cover_widget.set_metrics(138, 14)
        else:
            self._root_layout.setContentsMargins(22, 18, 22, 18)
            self._root_layout.setSpacing(20)
            self.cover_widget.set_metrics(158, 18)
        self._apply_typography()
        self._reflow_copy()

    def set_content(
        self,
        item: HeroBannerItem | None,
        pixmap: QPixmap | None,
        *,
        slide_index: int,
        total_slides: int,
        ambient: dict[str, QColor],
        tokens: dict[str, str],
        is_dark: bool,
    ) -> None:
        self._item = item
        self._ambient = ambient
        self._tokens = tokens
        self._is_dark = bool(is_dark)

        if item is None:
            self.badge_label.setVisible(False)
            self.index_label.setText("")
            self.title_label.setText("暂无精选专题")
            self.subtitle_label.setText("添加音乐专题或榜单横幅后将在此呈现")
            self.play_btn.setEnabled(False)
            self.open_btn.setEnabled(False)
            self.cover_widget.set_content(
                None,
                seed_key="",
                tint=ambient["tint"],
                tokens=tokens,
                is_dark=is_dark,
            )
        else:
            badge_txt = str(item.badge_text or "").strip()
            self.badge_label.setVisible(bool(badge_txt))
            self.badge_label.setText(badge_txt)
            self.index_label.setText(f"{slide_index + 1:02d} / {max(1, total_slides):02d}")
            play_txt = str(item.cta_play_text or "立即无损播放").strip() or "立即无损播放"
            open_txt = str(item.cta_open_text or "查看专题").strip() or "查看专题"
            self.play_btn.setText(play_txt)
            self.play_btn.setAccessibleName(play_txt)
            self.play_btn.setEnabled(True)
            self.open_btn.setText(open_txt)
            self.open_btn.setAccessibleName(open_txt)
            self.open_btn.setEnabled(True)
            self.cover_widget.set_content(
                pixmap,
                seed_key=item.banner_id,
                tint=ambient["tint"],
                tokens=tokens,
                is_dark=is_dark,
            )

        self._apply_styles()
        self._apply_typography()
        self._reflow_copy()
        self.update()

    def update_ambient_visuals(self, ambient: dict[str, QColor]) -> None:
        """Update painted ambient backdrop smoothly during slide cross-fade without resetting text."""
        self._ambient = ambient
        self.update()

    def _apply_typography(self) -> None:
        title_f = QFont(self.font())
        title_f.setPointSizeF(14.5 if self._compact else 16.5)
        title_f.setWeight(QFont.Weight.Bold)
        self.title_label.setFont(title_f)

        sub_f = QFont(self.font())
        sub_f.setPointSizeF(9.2 if self._compact else 9.8)
        sub_f.setWeight(QFont.Weight.Normal)
        self.subtitle_label.setFont(sub_f)

        badge_f = QFont(self.font())
        badge_f.setPointSizeF(8.3)
        badge_f.setWeight(QFont.Weight.DemiBold)
        self.badge_label.setFont(badge_f)

    def _apply_styles(self) -> None:
        t = self._tokens
        amb = self._ambient

        self.title_label.setStyleSheet(
            f"color: {_rgb_css(amb['title_fg'])}; background: transparent; border: none;"
        )
        self.subtitle_label.setStyleSheet(
            f"color: {_rgb_css(amb['subtitle_fg'])}; background: transparent; border: none;"
        )
        self.index_label.setStyleSheet(
            f"color: {_rgb_css(amb['counter_fg'])}; background: transparent; border: none;"
        )
        self.badge_label.setStyleSheet(
            f"QLabel#heroBadgeLabel {{"
            f" background: {_rgb_css(amb['badge_bg'])};"
            f" color: {_rgb_css(amb['badge_fg'])};"
            f" border: 1px solid {_rgb_css(amb['badge_border'])};"
            f" border-radius: 11px;"
            f" padding: 0px 10px;"
            f"}}"
        )

        pri_bg = amb.get("cta_primary_bg")
        pri_hov = amb.get("cta_primary_hover")
        pri_prs = amb.get("cta_primary_pressed")
        pri_fg = amb.get("cta_primary_fg")
        if pri_bg is None or pri_hov is None or pri_prs is None or pri_fg is None:
            pri_bg, pri_hov, pri_prs, pri_fg = _primary_button_colors(t)
        self.play_btn.setIcon(studio_icon("play", pri_fg.name(), 13))
        self.play_btn.setStyleSheet(
            f"QPushButton#heroPlayBtn {{"
            f" background: {_rgb_css(pri_bg)};"
            f" color: {_rgb_css(pri_fg)};"
            f" border: 1px solid {_rgb_css(pri_bg)};"
            f" border-radius: 17px;"
            f" padding: 0px 15px;"
            f" font-weight: 600;"
            f"}}"
            f"QPushButton#heroPlayBtn:hover {{"
            f" background: {_rgb_css(pri_hov)};"
            f" border-color: {_rgb_css(pri_hov)};"
            f"}}"
            f"QPushButton#heroPlayBtn:pressed {{"
            f" background: {_rgb_css(pri_prs)};"
            f" border-color: {_rgb_css(pri_prs)};"
            f"}}"
        )

        sec_bg = amb.get("cta_secondary_bg") or _blend_colors(QColor(t["card2"]), amb["stop_mid"], 0.36)
        sec_hov = amb.get("cta_secondary_hover") or QColor(t["hover"])
        sec_prs = amb.get("cta_secondary_pressed") or QColor(t["pressed"])
        sec_fg = amb.get("cta_secondary_fg") or ensure_wcag_contrast(QColor(t["text"]), (sec_bg, sec_hov, sec_prs), min_ratio=4.8)
        sec_border = amb.get("cta_secondary_border") or QColor(t["border_strong"])
        self.open_btn.setIcon(studio_icon("chevron_right", sec_fg.name(), 13))
        self.open_btn.setStyleSheet(
            f"QPushButton#heroOpenBtn {{"
            f" background: {_rgb_css(sec_bg)};"
            f" color: {_rgb_css(sec_fg)};"
            f" border: 1px solid {_rgb_css(sec_border)};"
            f" border-radius: 17px;"
            f" padding: 0px 14px;"
            f" font-weight: 500;"
            f"}}"
            f"QPushButton#heroOpenBtn:hover {{"
            f" background: {_rgb_css(sec_hov)};"
            f" border-color: {_rgb_css(QColor(t['accent']))};"
            f"}}"
            f"QPushButton#heroOpenBtn:pressed {{"
            f" background: {_rgb_css(sec_prs)};"
            f"}}"
        )

    def _reflow_copy(self) -> None:
        if self._item is None:
            return
        m = self._root_layout.contentsMargins()
        avail = max(
            120,
            self.width() - m.left() - m.right() - self.cover_widget.width() - self._root_layout.spacing() - 4,
        )
        title_fm = QFontMetrics(self.title_label.font())
        self.title_label.setText(title_fm.elidedText(str(self._item.title or ""), Qt.ElideRight, avail))
        self.subtitle_label.setText(
            _wrap_elide_lines(str(self._item.subtitle or ""), self.subtitle_label.font(), avail, max_lines=2)
        )

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._reflow_copy()

    def paintEvent(self, event) -> None:  # noqa: N802
        w, h = float(self.width()), float(self.height())
        if w < 24.0 or h < 24.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        rect = QRectF(0.75, 0.75, w - 1.5, h - 1.5)
        radius = 16.0
        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)
        p.setClipPath(clip)

        # Cover-derived ambient gradient backdrop blended cleanly with theme surface
        grad = QLinearGradient(rect.topLeft(), QPointF(rect.right(), rect.bottom()))
        grad.setColorAt(0.0, self._ambient["stop_left"])
        grad.setColorAt(0.52, self._ambient["stop_mid"])
        grad.setColorAt(1.0, self._ambient["stop_right"])
        p.fillRect(rect, grad)

        # Focused radial ambient bloom behind album cover sleeve
        bloom_cx = float(self.cover_widget.x() + self.cover_widget.width() * 0.45)
        bloom_cy = h * 0.52
        bloom_r = max(140.0, min(w * 0.42, 260.0))
        rg = QRadialGradient(QPointF(bloom_cx, bloom_cy), bloom_r)
        g0 = QColor(self._ambient["glow"])
        g1 = QColor(g0)
        g1.setAlpha(0)
        rg.setColorAt(0.0, g0)
        rg.setColorAt(1.0, g1)
        p.setPen(Qt.NoPen)
        p.setBrush(rg)
        p.drawRect(rect)

        # Seamless upper-left glass catchlight fading smoothly to zero before the text column
        sheen_r = max(160.0, min(w * 0.46, 290.0))
        sheen = QRadialGradient(QPointF(rect.left() + 24.0, rect.top() + 14.0), sheen_r)
        c_sh0 = QColor(self._tokens["text"] if self._is_dark else self._tokens["card"])
        c_sh0.setAlpha(16 if self._is_dark else 64)
        c_sh1 = QColor(c_sh0)
        c_sh1.setAlpha(0)
        sheen.setColorAt(0.0, c_sh0)
        sheen.setColorAt(1.0, c_sh1)
        p.setPen(Qt.NoPen)
        p.setBrush(sheen)
        p.drawRect(rect)

        hi = QLinearGradient(rect.left() + 20.0, rect.top(), rect.right() - 20.0, rect.top())
        c_hi = QColor(self._tokens["text"] if self._is_dark else self._tokens["card"])
        c_zero = QColor(c_hi)
        c_zero.setAlpha(0)
        c_mid = QColor(c_hi)
        c_mid.setAlpha(38 if self._is_dark else 185)
        hi.setColorAt(0.0, c_zero)
        hi.setColorAt(0.5, c_mid)
        hi.setColorAt(1.0, c_zero)
        p.setPen(QPen(hi, 1.0))
        p.drawLine(QPointF(rect.left() + 18.0, rect.top() + 0.9), QPointF(rect.right() - 18.0, rect.top() + 0.9))

        p.setClipping(False)
        p.setPen(QPen(self._ambient["border"], 1.15))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, radius, radius)
        p.end()


class _PillDotButton(QPushButton):
    """Elongated pill-dot indicator button for carousel pagination."""

    def __init__(self, index: int, parent: QWidget | None = None):
        super().__init__(parent)
        self._index = int(index)
        self._active = False
        self._active_t = 0.0
        self._active_color = QColor(studio_theme.token("accent"))
        self._inactive_color = QColor(studio_theme.token("border_strong"))
        self.setObjectName(f"heroDotBtn_{self._index}")
        self.setCursor(Qt.PointingHandCursor)
        self.setFlat(True)
        self.setToolTip(f"切换第{self._index + 1}张")
        self.setAccessibleName(f"第{self._index + 1}张轮播")
        self.setFixedSize(_DOT_INACTIVE_W, _DOT_H)

    @property
    def is_active(self) -> bool:
        return self._active

    def set_state(self, active: bool, active_t: float | None = None) -> None:
        self._active = bool(active)
        t = (1.0 if self._active else 0.0) if active_t is None else max(0.0, min(1.0, float(active_t)))
        self._active_t = t
        w = int(round(_DOT_INACTIVE_W + (_DOT_ACTIVE_W - _DOT_INACTIVE_W) * t))
        if self.width() != w or self.height() != _DOT_H:
            self.setFixedSize(w, _DOT_H)
        self.update()

    def set_palette_colors(self, active_col: QColor, inactive_col: QColor) -> None:
        self._active_color = QColor(active_col)
        self._inactive_color = QColor(inactive_col)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        fill = lerp_color(self._inactive_color, self._active_color, self._active_t)
        p.setPen(Qt.NoPen)
        p.setBrush(fill)
        r = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
        rad = r.height() * 0.5
        p.drawRoundedRect(r, rad, rad)
        p.end()


class MusicHeroCarousel(QFrame):
    """QQ Music-inspired 3D peek cover hero banner carousel with WCAG-safe ambient tint."""

    banner_play_requested = Signal(object)
    banner_open_requested = Signal(object)
    current_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("musicHeroCarousel")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumHeight(252)
        self.setMaximumHeight(272)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)

        self._banners: list[HeroBannerItem] = []
        self._pixmaps: dict[str, QPixmap] = {}
        self._avg_colors: dict[str, QColor] = {}
        self._current_index: int = -1
        self._prev_index: int = -1
        self._theme_key: str = studio_theme.name
        self._is_dark: bool = studio_theme.is_dark
        self._tokens: dict[str, str] = resolved_tokens(self._theme_key, studio_theme.accent_key)

        self._hovered: bool = False
        self._shut_down: bool = False
        self._transition_dir: int = 1
        self._transition_progress: float = 1.0
        self._from_ambient: dict[str, QColor] | None = None
        self._target_ambient: dict[str, QColor] | None = None
        self._slide_anim: QVariantAnimation | None = None

        self._rotate_timer = QTimer(self)
        self._rotate_timer.setInterval(AUTO_ROTATE_INTERVAL_MS)
        self._rotate_timer.timeout.connect(self._on_auto_rotate_tick)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 4, 6, 4)
        outer.setSpacing(8)

        # Stage hosting 3D overlapping left peek, right peek, center hero card, and floating arrows
        self._stage = QWidget(self)
        self._stage.setObjectName("heroCarouselStage")
        self._stage.setFixedHeight(216)
        self._stage.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        outer.addWidget(self._stage)

        self._left_peek = _PeekBannerCard("left", self._stage)
        self._right_peek = _PeekBannerCard("right", self._stage)
        self._center_card = _HeroCenterCard(self._stage)

        self._left_peek.clicked.connect(self.go_prev)
        self._right_peek.clicked.connect(self.go_next)
        self._center_card.play_clicked.connect(self._emit_play_requested)
        self._center_card.open_clicked.connect(self._emit_open_requested)

        self._prev_btn = QPushButton("", self._stage)
        self._prev_btn.setObjectName("heroPrevBtn")
        self._prev_btn.setProperty("ignore_overlap", True)
        self._prev_btn.setCursor(Qt.PointingHandCursor)
        self._prev_btn.setFixedSize(34, 34)
        self._prev_btn.setIconSize(QSize(16, 16))
        self._prev_btn.setToolTip("上一张")
        self._prev_btn.setAccessibleName("上一张轮播")
        self._prev_btn.clicked.connect(self.go_prev)

        self._next_btn = QPushButton("", self._stage)
        self._next_btn.setObjectName("heroNextBtn")
        self._next_btn.setProperty("ignore_overlap", True)
        self._next_btn.setCursor(Qt.PointingHandCursor)
        self._next_btn.setFixedSize(34, 34)
        self._next_btn.setIconSize(QSize(16, 16))
        self._next_btn.setToolTip("下一张")
        self._next_btn.setAccessibleName("下一张轮播")
        self._next_btn.clicked.connect(self.go_next)

        # Bottom pill-dot indicator bar
        self._dots_host = QWidget(self)
        self._dots_host.setObjectName("heroDotsBar")
        self._dots_host.setFixedHeight(20)
        self._dots_layout = QHBoxLayout(self._dots_host)
        self._dots_layout.setContentsMargins(0, 0, 0, 0)
        self._dots_layout.setSpacing(6)
        self._dots_layout.setAlignment(Qt.AlignCenter)
        self._dot_buttons: list[_PillDotButton] = []
        outer.addWidget(self._dots_host, 0, Qt.AlignHCenter)

        self._center_card.raise_()
        self._prev_btn.raise_()
        self._next_btn.raise_()

        _bind_theme_changed(self, "_on_studio_theme_changed")
        self.apply_theme(self._theme_key)
        self._refresh_all_cards()
        self._layout_stage_cards()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def set_banners(self, items: Sequence[HeroBannerItem]) -> None:
        """Replace banner items and reset to slide 0."""
        self._stop_transition(snap=True)
        self._banners = list(items)
        prev_idx = self._current_index
        self._prev_index = -1
        self._current_index = 0 if self._banners else -1

        # Recompute fallback accent colors for items without loaded pixmaps
        for stale in list(self._avg_colors.keys()):
            if stale not in self._pixmaps:
                self._avg_colors.pop(stale, None)

        self._rebuild_dots()
        self._refresh_all_cards()
        self._layout_stage_cards()
        self._sync_rotate_timer()
        if self._current_index >= 0 and self._current_index != prev_idx:
            self.current_changed.emit(self._current_index)

    def set_banner_pixmap(self, banner_id: str, pixmap: QPixmap | None) -> None:
        """Attach or replace cover artwork for ``banner_id`` and refresh ambient backdrop."""
        bid = str(banner_id or "").strip()
        if not bid:
            return
        if pixmap is None or pixmap.isNull():
            self._pixmaps.pop(bid, None)
            self._avg_colors.pop(bid, None)
        else:
            self._pixmaps[bid] = QPixmap(pixmap)
            hint = ""
            for b in self._banners:
                if b.banner_id == bid:
                    hint = b.accent_hint
                    break
            self._avg_colors[bid] = extract_average_color(
                pixmap,
                fallback_hint=hint,
                fallback_color=_seed_fallback_color(bid),
            )
        if not self._banners or self._current_index < 0:
            return
        n = len(self._banners)
        cur_id = self._banners[self._current_index].banner_id
        left_id = self._banners[(self._current_index - 1) % n].banner_id if n > 1 else ""
        right_id = self._banners[(self._current_index + 1) % n].banner_id if n > 1 else ""
        if bid in (cur_id, left_id, right_id):
            self._refresh_all_cards()

    def clear_banner_pixmap(self, banner_id: str) -> None:
        """Remove any loaded cover pixmap for ``banner_id`` and revert to text-free artwork."""
        self.set_banner_pixmap(banner_id, None)

    def has_banner_pixmap(self, banner_id: str) -> bool:
        """Return True when ``banner_id`` currently holds a non-null cover/mosaic QPixmap."""
        bid = str(banner_id or "").strip()
        pm = self._pixmaps.get(bid)
        return pm is not None and not pm.isNull()

    def go_next(self) -> None:
        """Advance to the next banner (wrapping around)."""
        if len(self._banners) <= 1:
            return
        self._navigate_to((self._current_index + 1) % len(self._banners), direction=1)

    def go_prev(self) -> None:
        """Move to the previous banner (wrapping around)."""
        if len(self._banners) <= 1:
            return
        self._navigate_to((self._current_index - 1) % len(self._banners), direction=-1)

    def go_to(self, index: int) -> None:
        """Jump or slide to ``index`` (wrapped modulo banner count)."""
        if not self._banners:
            return
        n = len(self._banners)
        target = int(index) % n
        if target == self._current_index:
            return
        direction = 1 if target > self._current_index else -1
        self._navigate_to(target, direction=direction)

    def current_index(self) -> int:
        """Return currently selected banner index, or -1 when empty."""
        return self._current_index

    def apply_theme(self, theme_key: str | None = None) -> None:
        """Re-apply semantic tokens, arrow icons, pill dots, and WCAG-safe ambient tint."""
        resolved = resolve_studio_theme(theme_key) if theme_key else studio_theme.name
        self._theme_key = resolved
        self._is_dark = resolved in DARK_THEMES
        self._tokens = resolved_tokens(resolved, studio_theme.accent_key)
        t = self._tokens

        self.setStyleSheet("QFrame#musicHeroCarousel { background: transparent; border: none; }")

        # Floating circular prev/next buttons
        nav_bg = QColor(t["card2"])
        nav_hov = QColor(t["hover"])
        nav_prs = QColor(t["pressed"])
        nav_border = QColor(t["border_strong"])
        nav_acc = QColor(t["accent"])
        nav_fg = ensure_wcag_contrast(QColor(t["text"]), (nav_bg, nav_hov, nav_prs), min_ratio=4.8)

        nav_qss = (
            f"QPushButton {{"
            f" background: {_rgba_css(nav_bg, 0.92)};"
            f" color: {_rgb_css(nav_fg)};"
            f" border: 1px solid {_rgb_css(nav_border)};"
            f" border-radius: 17px;"
            f" padding: 0px;"
            f"}}"
            f"QPushButton:hover {{"
            f" background: {_rgb_css(nav_hov)};"
            f" border-color: {_rgb_css(nav_acc)};"
            f"}}"
            f"QPushButton:pressed {{"
            f" background: {_rgb_css(nav_prs)};"
            f"}}"
        )
        self._prev_btn.setStyleSheet(nav_qss)
        self._next_btn.setStyleSheet(nav_qss)
        self._prev_btn.setIcon(studio_icon("chevron_left", nav_fg.name(), 16))
        self._next_btn.setIcon(studio_icon("chevron_right", nav_fg.name(), 16))

        # Pill-dot colors calibrated against surface/bg
        dot_active = ensure_wcag_contrast(QColor(t["accent"]), QColor(t["bg"]), min_ratio=3.2)
        dot_inactive = QColor(t["border_strong"])
        for btn in self._dot_buttons:
            btn.set_palette_colors(dot_active, dot_inactive)

        self._refresh_all_cards()

    def shutdown(self) -> None:
        """Stop timers, animations, and detach theme signal subscriptions cleanly."""
        if self._shut_down:
            return
        self._shut_down = True
        self._rotate_timer.stop()
        self._stop_transition(snap=True)
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Inspection helpers (useful for layout & WCAG verification)
    # ------------------------------------------------------------------
    def ambient_palette_for(self, index: int | None = None) -> dict[str, QColor]:
        """Return computed WCAG-safe ambient palette for ``index`` (defaults to active slide)."""
        idx = self._current_index if index is None else int(index)
        if not self._banners or idx < 0 or idx >= len(self._banners):
            return compute_ambient_palette(
                QColor(self._tokens["accent"]),
                theme_key=self._theme_key,
                accent_key=studio_theme.accent_key,
            )
        item = self._banners[idx]
        avg = self._cover_average_color(item)
        return compute_ambient_palette(
            avg,
            theme_key=self._theme_key,
            accent_key=studio_theme.accent_key,
        )

    def is_auto_rotating(self) -> bool:
        """True when the 5500ms auto-rotation QTimer is currently active."""
        return bool(self._rotate_timer.isActive())

    def is_animating(self) -> bool:
        """True when a QVariantAnimation slide transition is currently running."""
        return self._slide_anim is not None and self._slide_anim.state() == QAbstractAnimation.Running

    # ------------------------------------------------------------------
    # Internal navigation, motion & layout
    # ------------------------------------------------------------------
    def _on_studio_theme_changed(self) -> None:
        if not self._shut_down:
            self.apply_theme(None)

    def _is_reduced_motion(self) -> bool:
        feel = str(getattr(studio_theme, "motion_feel", "fluid") or "fluid").strip().lower()
        return bool(getattr(studio_theme, "reduced_motion", False)) or feel == "reduced"

    def _cover_average_color(self, item: HeroBannerItem) -> QColor:
        cached = self._avg_colors.get(item.banner_id)
        if cached is not None and cached.isValid():
            return cached
        pm = self._pixmaps.get(item.banner_id)
        col = extract_average_color(
            pm,
            fallback_hint=item.accent_hint,
            fallback_color=_seed_fallback_color(item.banner_id),
        )
        self._avg_colors[item.banner_id] = col
        return col

    def _navigate_to(self, target: int, *, direction: int) -> None:
        if self._shut_down or not self._banners:
            return
        prev_idx = self._current_index
        prev_amb = self.ambient_palette_for(prev_idx) if prev_idx >= 0 else None

        self._stop_transition(snap=False)
        self._prev_index = prev_idx
        self._current_index = target
        self._transition_dir = 1 if direction >= 0 else -1

        target_amb = self.ambient_palette_for(target)
        self._from_ambient = prev_amb
        self._target_ambient = target_amb

        self._refresh_all_cards()
        self.current_changed.emit(target)

        if self._rotate_timer.isActive():
            self._rotate_timer.start(AUTO_ROTATE_INTERVAL_MS)

        if self._is_reduced_motion() or not self.isVisible():
            self._transition_progress = 1.0
            self._sync_dot_states(progress=1.0)
            self._layout_stage_cards()
            return

        dur = scaled_duration(TRANSITION_DURATION_MS)
        if dur <= 0:
            self._transition_progress = 1.0
            self._sync_dot_states(progress=1.0)
            self._layout_stage_cards()
            return

        self._transition_progress = 0.0
        anim = QVariantAnimation(self)
        anim.setDuration(dur)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.valueChanged.connect(self._on_transition_step)
        anim.finished.connect(self._on_transition_finished)
        self._slide_anim = anim
        self._on_transition_step(0.0)
        anim.start()

    def _on_transition_step(self, value: Any) -> None:
        if self._shut_down:
            self._stop_transition(snap=True)
            return
        if self._is_reduced_motion():
            self._stop_transition(snap=True)
            return
        t = max(0.0, min(1.0, float(value)))
        self._transition_progress = t
        if self._from_ambient is not None and self._target_ambient is not None:
            blended = {
                k: lerp_color(self._from_ambient[k], self._target_ambient[k], t)
                for k in self._target_ambient
            }
            self._center_card.update_ambient_visuals(blended)
        self._sync_dot_states(progress=t)
        self._layout_stage_cards()

    def _on_transition_finished(self) -> None:
        anim = self._slide_anim
        self._slide_anim = None
        if anim is not None:
            anim.deleteLater()
        self._transition_progress = 1.0
        self._from_ambient = None
        if self._target_ambient is not None:
            self._center_card.update_ambient_visuals(self._target_ambient)
        self._sync_dot_states(progress=1.0)
        self._layout_stage_cards()

    def _stop_transition(self, *, snap: bool) -> None:
        anim = self._slide_anim
        self._slide_anim = None
        if anim is not None:
            try:
                anim.valueChanged.disconnect(self._on_transition_step)
            except (RuntimeError, TypeError):
                pass
            try:
                anim.finished.disconnect(self._on_transition_finished)
            except (RuntimeError, TypeError):
                pass
            anim.stop()
            anim.deleteLater()
        if snap:
            self._transition_progress = 1.0
            self._from_ambient = None
            if self._target_ambient is not None:
                self._center_card.update_ambient_visuals(self._target_ambient)
            self._sync_dot_states(progress=1.0)
            self._layout_stage_cards()

    def _rebuild_dots(self) -> None:
        while self._dots_layout.count():
            child = self._dots_layout.takeAt(0)
            w = child.widget() if child is not None else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._dot_buttons.clear()

        dot_active = ensure_wcag_contrast(QColor(self._tokens["accent"]), QColor(self._tokens["bg"]), min_ratio=3.2)
        dot_inactive = QColor(self._tokens["border_strong"])
        for idx in range(len(self._banners)):
            btn = _PillDotButton(idx, self._dots_host)
            btn.set_palette_colors(dot_active, dot_inactive)
            btn.clicked.connect(lambda _c=False, i=idx: self.go_to(i))
            self._dots_layout.addWidget(btn)
            self._dot_buttons.append(btn)
        self._dots_host.setVisible(len(self._banners) > 1)
        self._sync_dot_states(progress=1.0)

    def _sync_dot_states(self, *, progress: float) -> None:
        u = max(0.0, min(1.0, float(progress)))
        for idx, btn in enumerate(self._dot_buttons):
            if idx == self._current_index:
                btn.set_state(True, active_t=u)
            elif idx == self._prev_index and u < 1.0:
                btn.set_state(False, active_t=1.0 - u)
            else:
                btn.set_state(False, active_t=0.0)

    def _refresh_all_cards(self) -> None:
        n = len(self._banners)
        if n == 0 or self._current_index < 0:
            amb = self.ambient_palette_for(-1)
            self._target_ambient = amb
            self._center_card.set_content(
                None,
                None,
                slide_index=0,
                total_slides=0,
                ambient=amb,
                tokens=self._tokens,
                is_dark=self._is_dark,
            )
            self._left_peek.setVisible(False)
            self._right_peek.setVisible(False)
            self._prev_btn.setVisible(False)
            self._next_btn.setVisible(False)
            return

        cur_item = self._banners[self._current_index]
        cur_amb = self.ambient_palette_for(self._current_index)
        self._target_ambient = cur_amb
        self._center_card.set_content(
            cur_item,
            self._pixmaps.get(cur_item.banner_id),
            slide_index=self._current_index,
            total_slides=n,
            ambient=cur_amb,
            tokens=self._tokens,
            is_dark=self._is_dark,
        )

        show_nav = n > 1
        self._prev_btn.setVisible(show_nav)
        self._next_btn.setVisible(show_nav)
        if show_nav:
            left_idx = (self._current_index - 1) % n
            right_idx = (self._current_index + 1) % n
            left_item = self._banners[left_idx]
            right_item = self._banners[right_idx]
            self._left_peek.set_banner(
                left_item,
                self._pixmaps.get(left_item.banner_id),
                self.ambient_palette_for(left_idx),
                self._tokens,
                is_dark=self._is_dark,
            )
            self._right_peek.set_banner(
                right_item,
                self._pixmaps.get(right_item.banner_id),
                self.ambient_palette_for(right_idx),
                self._tokens,
                is_dark=self._is_dark,
            )

    def _layout_stage_cards(self) -> None:
        sw = max(320, self._stage.width())
        sh = max(180, self._stage.height())
        ch = sh - 8
        cy = 4

        show_peeks = len(self._banners) > 1 and sw >= 620
        compact = sw < 920
        self._center_card.set_compact(compact)

        if show_peeks:
            if sw <= 900:
                cw = min(sw - 180, max(520, int(round(sw * 0.68))))
            else:
                cw = min(840, max(560, int(round(sw * 0.64))))
            cw = max(360, min(cw, sw - 120))
        else:
            cw = max(300, sw - 16)

        cx = (sw - cw) // 2

        # Smooth 3D glide offset during OutCubic QVariantAnimation
        rem = 1.0 - self._transition_progress
        slide_shift = int(round(float(self._transition_dir) * rem * min(68.0, cw * 0.10)))
        scale_drop = int(round(rem * 8.0))
        anim_ch = max(140, ch - scale_drop)
        anim_cy = cy + (ch - anim_ch) // 2
        center_rect = QRect(cx + slide_shift, anim_cy, cw, anim_ch)
        self._center_card.setGeometry(center_rect)

        if show_peeks:
            ph = int(round(ch * PEEK_HEIGHT_RATIO))
            py = cy + (ch - ph) // 2
            overlap = min(64, max(28, int(round(cw * 0.09))))
            margin_x = 4
            left_visible = max(56, cx - margin_x)
            right_visible = max(56, (sw - margin_x) - (cx + cw))
            left_w = left_visible + overlap
            right_w = right_visible + overlap
            peek_shift = int(round(float(self._transition_dir) * rem * 22.0))

            self._left_peek.set_visible_strip(left_visible)
            self._right_peek.set_visible_strip(right_visible)
            self._left_peek.setGeometry(QRect(margin_x + peek_shift, py, left_w, ph))
            self._right_peek.setGeometry(QRect(cx + cw - overlap + peek_shift, py, right_w, ph))
            self._left_peek.setVisible(True)
            self._right_peek.setVisible(True)
        else:
            self._left_peek.setVisible(False)
            self._right_peek.setVisible(False)

        # Floating circular arrows positioned cleanly over outer peek strips
        if len(self._banners) > 1:
            ay = cy + (ch - self._prev_btn.height()) // 2
            arrow_inset = 14 if show_peeks else 10
            self._prev_btn.move(arrow_inset, ay)
            self._next_btn.move(max(arrow_inset, sw - arrow_inset - self._next_btn.width()), ay)

        self._center_card.raise_()
        self._prev_btn.raise_()
        self._next_btn.raise_()

    def _window_minimized(self) -> bool:
        try:
            win = self.window()
            if win is not None:
                return bool(win.windowState() & Qt.WindowMinimized)
        except RuntimeError:
            return False
        return False

    def _sync_rotate_timer(self) -> None:
        can_run = (
            not self._shut_down
            and len(self._banners) > 1
            and self.isVisible()
            and not self._hovered
            and not self._window_minimized()
        )
        if can_run:
            if not self._rotate_timer.isActive():
                self._rotate_timer.start(AUTO_ROTATE_INTERVAL_MS)
        else:
            if self._rotate_timer.isActive():
                self._rotate_timer.stop()

    def _on_auto_rotate_tick(self) -> None:
        if self._shut_down or not self.isVisible() or self._hovered or self._window_minimized():
            self._rotate_timer.stop()
            return
        self.go_next()

    def _emit_play_requested(self) -> None:
        if 0 <= self._current_index < len(self._banners):
            self.banner_play_requested.emit(self._banners[self._current_index])

    def _emit_open_requested(self) -> None:
        if 0 <= self._current_index < len(self._banners):
            self.banner_open_requested.emit(self._banners[self._current_index])

    # ------------------------------------------------------------------
    # Qt Event Handlers
    # ------------------------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._layout_stage_cards()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._layout_stage_cards()
        self._center_card._reflow_copy()
        self._sync_rotate_timer()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._rotate_timer.stop()
        self._stop_transition(snap=True)
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._rotate_timer.stop()
        self._stop_transition(snap=True)
        super().closeEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self._rotate_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._sync_rotate_timer()
        super().leaveEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key_Left:
            self.go_prev()
            event.accept()
            return
        if key == Qt.Key_Right:
            self.go_next()
            event.accept()
            return
        super().keyPressEvent(event)

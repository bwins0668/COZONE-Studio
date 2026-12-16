"""QQ Music-inspired 3D peek cover hero banner carousel for the music workspace."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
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
    """Extract a stable representative average color from a cover QImage/QPixmap."""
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
        sum_r = 0.0
        sum_g = 0.0
        sum_b = 0.0
        sum_w = 0.0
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
                # Mildly emphasize chromatic pixels so album covers with dark borders keep hue.
                mx = max(r, g, b)
                mn = min(r, g, b)
                chroma = (mx - mn) / 255.0
                wt = 0.35 + chroma * 1.4
                sum_r += r * wt
                sum_g += g * wt
                sum_b += b * wt
                sum_w += wt
        if sum_w > 1e-6:
            return QColor(
                max(0, min(255, int(round(sum_r / sum_w)))),
                max(0, min(255, int(round(sum_g / sum_w)))),
                max(0, min(255, int(round(sum_b / sum_w)))),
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
    """Clamp raw cover color lightness/saturation to a refined ambient range per theme polarity."""
    c = QColor(raw_color)
    if not c.isValid():
        c = QColor(studio_theme.token("accent"))
    h, s, l, _a = c.getHslF()
    if h < 0.0:
        h = 0.62
        s = 0.14
    if is_dark:
        s_clamped = min(0.62, max(0.10, s))
        l_clamped = min(0.42, max(0.18, l))
    else:
        s_clamped = min(0.46, max(0.08, s))
        l_clamped = min(0.92, max(0.76, l))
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

    stop_left = _safe_ambient_stop(anchor, calibrated, 0.34 if is_dark else 0.28, raw_text, raw_muted)
    stop_mid = _safe_ambient_stop(anchor, calibrated, 0.20 if is_dark else 0.16, raw_text, raw_muted)
    stop_right = _safe_ambient_stop(anchor, calibrated, 0.08 if is_dark else 0.06, raw_text, raw_muted)

    # Radial glow sits under the album cover on the left, softly fading before text
    glow_color = QColor(calibrated)
    glow_color.setAlpha(58 if is_dark else 42)
    worst_glow_bg = _alpha_over(glow_color, stop_left)

    all_bgs = (stop_left, stop_mid, stop_right, worst_glow_bg)
    title_fg = ensure_wcag_contrast(raw_text, all_bgs, min_ratio=7.0, fallback_hex=t["text"])
    subtitle_fg = ensure_wcag_contrast(raw_muted, all_bgs, min_ratio=4.6, fallback_hex=t["text"])
    counter_fg = ensure_wcag_contrast(QColor(t["subtle"]), all_bgs, min_ratio=4.6, fallback_hex=t["text"])

    badge_bg = _blend_colors(QColor(t["card2"]), calibrated, 0.28 if is_dark else 0.22)
    badge_fg = ensure_wcag_contrast(QColor(t["text"]), badge_bg, min_ratio=5.2, fallback_hex=t["text"])
    badge_border = _blend_colors(QColor(t["border_strong"]), calibrated, 0.35)

    border_col = _blend_colors(QColor(t["border_strong"]), calibrated, 0.26)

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
    }


def _primary_button_colors(tokens: dict[str, str]) -> tuple[QColor, QColor, QColor, QColor]:
    """Return (bg, hover_bg, pressed_bg, contrast_verified_fg) for primary CTA across all 4 themes."""
    bg = QColor(tokens["accent"])
    hov = QColor(tokens["accent_hover"])
    prs = QColor(tokens["accent_pressed"])
    cand = QColor(tokens["bg"]) if relative_luminance(bg) > 0.35 else QColor(tokens["card"])
    fg = ensure_wcag_contrast(cand, (bg, hov, prs), min_ratio=4.8)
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


def _draw_cover_art(
    painter: QPainter,
    rect: QRectF,
    pixmap: QPixmap | None,
    *,
    tint: QColor,
    title: str,
    tokens: dict[str, str],
    is_dark: bool,
    radius: float,
    dpr: float,
) -> None:
    """Draw rounded album cover artwork or a crisp vinyl-disc fallback placeholder."""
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
    else:
        c_top = _blend_colors(QColor(tokens["card2"]), tint, 0.45 if is_dark else 0.34)
        c_bot = _blend_colors(QColor(tokens["surface"]), tint, 0.24 if is_dark else 0.16)
        grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        grad.setColorAt(0.0, c_top)
        grad.setColorAt(1.0, c_bot)
        painter.fillRect(rect, grad)

        # Subtle stylized vinyl grooves inside placeholder cover
        side = min(rect.width(), rect.height())
        cx, cy = rect.center().x(), rect.center().y()
        ring_col = ensure_wcag_contrast(QColor(tokens["text"]), c_top, min_ratio=4.5)
        for ratio, alpha in ((0.38, 42), (0.28, 34), (0.18, 28)):
            rc = QColor(ring_col)
            rc.setAlpha(alpha)
            painter.setPen(QPen(rc, 1.1))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), side * ratio, side * ratio)
        hub_c = QColor(tint)
        hub_c.setAlpha(210)
        painter.setPen(Qt.NoPen)
        painter.setBrush(hub_c)
        painter.drawEllipse(QPointF(cx, cy), max(6.0, side * 0.10), max(6.0, side * 0.10))
        if title:
            glyph = title.strip()[:1].upper()
            gf = QFont()
            gf.setPointSizeF(max(9.0, side * 0.11))
            gf.setWeight(QFont.Weight.Bold)
            painter.setFont(gf)
            gcol = ensure_wcag_contrast(QColor(tokens["text"]), hub_c, min_ratio=4.5)
            painter.setPen(gcol)
            painter.drawText(rect, Qt.AlignCenter, glyph)

    painter.setClipping(False)
    rim = QColor(tokens["text"])
    rim.setAlpha(34 if is_dark else 26)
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
        self._tint: QColor = QColor(studio_theme.token("accent"))
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark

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
        title: str,
        tint: QColor,
        tokens: dict[str, str],
        is_dark: bool,
    ) -> None:
        self._pixmap = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        self._title = str(title or "")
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
        disc_fill = _blend_colors(disc_fill, self._tint, 0.14)
        p.setPen(Qt.NoPen)
        p.setBrush(disc_fill)
        p.drawEllipse(QPointF(disc_cx, disc_cy), disc_r, disc_r)

        groove_col = QColor(self._tokens["card"] if not self._is_dark else self._tokens["text"])
        groove_col.setAlpha(44 if self._is_dark else 52)
        p.setPen(QPen(groove_col, 0.9))
        p.setBrush(Qt.NoBrush)
        for ratio in (0.86, 0.72, 0.58):
            p.drawEllipse(QPointF(disc_cx, disc_cy), disc_r * ratio, disc_r * ratio)

        # Vinyl center label
        p.setPen(Qt.NoPen)
        p.setBrush(self._tint)
        p.drawEllipse(QPointF(disc_cx, disc_cy), disc_r * 0.28, disc_r * 0.28)
        p.setBrush(QColor(self._tokens["surface"]))
        p.drawEllipse(QPointF(disc_cx, disc_cy), max(2.5, disc_r * 0.07), max(2.5, disc_r * 0.07))

        # Main rounded album cover sleeve in front
        _draw_cover_art(
            p,
            cover_rect,
            self._pixmap,
            tint=self._tint,
            title=self._title,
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
        self._pixmap = pixmap if (pixmap is not None and not pixmap.isNull()) else None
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
            scaled = self._pixmap.scaled(tw, th, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            scaled.setDevicePixelRatio(dpr)
            sx = (scaled.width() / dpr - rect.width()) * 0.5
            sy = (scaled.height() / dpr - rect.height()) * 0.5
            p.drawPixmap(QPointF(rect.x() - sx, rect.y() - sy), scaled)
        else:
            grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
            grad.setColorAt(0.0, self._ambient["stop_left"])
            grad.setColorAt(1.0, self._ambient["stop_right"])
            p.fillRect(rect, grad)
            # Subtle decorative vinyl silhouette inside peek card
            side = min(rect.width(), rect.height())
            cx = rect.left() + min(self._visible_strip_px * 0.52, rect.width() * 0.45) if self._side == "left" else rect.right() - min(self._visible_strip_px * 0.52, rect.width() * 0.45)
            cy = rect.center().y() - 8.0
            ring_c = QColor(self._ambient["tint"])
            ring_c.setAlpha(68 if self._is_dark else 58)
            p.setPen(QPen(ring_c, 1.3))
            p.setBrush(Qt.NoBrush)
            for frac in (0.32, 0.22, 0.12):
                p.drawEllipse(QPointF(cx, cy), side * frac, side * frac)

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
            self.cover_widget.set_content(None, title="", tint=ambient["tint"], tokens=tokens, is_dark=is_dark)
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
                title=item.title,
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

        sec_bg = _blend_colors(QColor(t["card2"]), amb["stop_mid"], 0.35)
        sec_hov = QColor(t["hover"])
        sec_prs = QColor(t["pressed"])
        sec_fg = ensure_wcag_contrast(QColor(t["text"]), (sec_bg, sec_hov, sec_prs), min_ratio=4.8)
        sec_border = QColor(t["border_strong"])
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

        # Subtle top specular edge for tactile depth on dark themes
        if self._is_dark:
            hi = QLinearGradient(rect.left() + 20.0, rect.top(), rect.right() - 20.0, rect.top())
            c_hi = QColor(self._tokens["text"])
            c_zero = QColor(c_hi)
            c_zero.setAlpha(0)
            c_mid = QColor(c_hi)
            c_mid.setAlpha(34)
            hi.setColorAt(0.0, c_zero)
            hi.setColorAt(0.5, c_mid)
            hi.setColorAt(1.0, c_zero)
            p.setPen(QPen(hi, 1.0))
            p.drawLine(QPointF(rect.left() + 18.0, rect.top() + 0.8), QPointF(rect.right() - 18.0, rect.top() + 0.8))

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
        valid_ids = {b.banner_id for b in self._banners}
        for stale in list(self._avg_colors.keys()):
            if stale not in valid_ids and stale not in self._pixmaps:
                self._avg_colors.pop(stale, None)

        self._rebuild_dots()
        self._refresh_all_cards()
        self._layout_stage_cards()
        self._sync_rotate_timer()
        if self._current_index >= 0 and self._current_index != prev_idx:
            self.current_changed.emit(self._current_index)

    def set_banner_pixmap(self, banner_id: str, pixmap: QPixmap) -> None:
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
                fallback_color=QColor(self._tokens["accent"]),
            )
        if not self._banners or self._current_index < 0:
            return
        n = len(self._banners)
        cur_id = self._banners[self._current_index].banner_id
        left_id = self._banners[(self._current_index - 1) % n].banner_id if n > 1 else ""
        right_id = self._banners[(self._current_index + 1) % n].banner_id if n > 1 else ""
        if bid in (cur_id, left_id, right_id):
            self._refresh_all_cards()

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
            fallback_color=QColor(self._tokens["accent"]),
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

"""In-app Hi-Res album detail view."""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .motion import ShimmerSkeleton
from .skeleton_views import retire_layout_widget
from . import theme as _theme_mod
from .theme import TOKENS, mono_font, studio_theme
from .widgets import FlowLayout, PillSegment, StatusBadge, StudioCard, _bind_theme_changed

_TRACK_FIRST_WAVE_BATCH = 24
_TRACK_NEXT_WAVE_BATCH = 24

CNHIFI_QUALITY_TIERS: tuple[tuple[str, str], ...] = (
    ("exhigh", "试听流畅"),
    ("lossless", "无损 FLAC"),
    ("hires", "母带原盘最高码流"),
)
_VALID_QUALITY_TIERS: frozenset[str] = frozenset(k for k, _ in CNHIFI_QUALITY_TIERS)

# Backward-compatible token-backed aliases imported by page_cnhifi cover scrim painter.
_ART_SCRIM_PEARL: str = TOKENS["obsidian"]["accent"]
_ART_SCRIM_PLATINUM: str = TOKENS["obsidian"]["accent_pressed"]


def _qss_label(color: str) -> str:
    return f"color: {color}; background: transparent; border: none;"


def _ensure_fg_contrast(fg: str, bg: str, *, min_ratio: float = 4.5) -> str:
    fn = getattr(_theme_mod, "ensure_wcag_contrast", None)
    if callable(fn):
        try:
            res = fn(fg, bg, min_ratio=min_ratio)
            return res.name() if isinstance(res, QColor) else str(res)
        except Exception:
            pass
    return fg


def _primary_fg() -> str:
    """Foreground color matching theme.py QPushButton[tier='primary'] across all 4 themes."""
    bg = studio_theme.token("text")
    fg = studio_theme.token("bg") if studio_theme.is_dark else studio_theme.token("card")
    return _ensure_fg_contrast(fg, bg, min_ratio=4.5)


def _normalize_quality_tier(tier: str) -> str:
    clean = str(tier or "").strip().lower()
    if clean in _VALID_QUALITY_TIERS:
        return clean
    if clean in ("standard", "preview", "mp3", "aac"):
        return "exhigh"
    if clean in ("flac", "wav", "sq"):
        return "lossless"
    return "lossless"


def _safe_paint_console_hover(
    painter: QPainter,
    rect: QRectF,
    hover_t: float,
    cursor_pos: QPointF | None = None,
    *,
    pressed: bool = False,
    focused: bool = False,
    radius: float = 12.0,
) -> None:
    """Safely invoke Console Hover specular rim painter when available in motion.py."""
    if hover_t <= 0.001 and not focused and not pressed:
        return
    try:
        from . import motion as _motion

        fn = getattr(_motion, "paint_console_hover", None)
        if callable(fn):
            fn(painter, rect, hover_t, cursor_pos, pressed=pressed, focused=focused, radius=radius)
            return
    except Exception:
        pass
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    rim = QColor(studio_theme.token("console_rim"))
    rim.setAlpha(int(round(95 * max(0.0, min(1.0, hover_t)))))
    painter.setPen(QPen(rim, 1.4))
    painter.setBrush(Qt.NoBrush)
    painter.drawRoundedRect(rect.adjusted(0.75, 0.75, -0.75, -0.75), radius, radius)
    painter.restore()


def _fmt_duration(sec: float | int) -> str:
    total = max(0, int(round(float(sec or 0))))
    if total <= 0:
        return "--:--"
    m, s = divmod(total, 60)
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _quality_telemetry_fields(detail: Any) -> dict[str, str]:
    """Extract crisp Audio Spec Telemetry fields from HiResAlbumDetail."""
    quality = getattr(detail, "quality", None)
    spec_badge = str(getattr(detail, "spec_badge", "") or "").strip()
    codec = ""
    bit_depth = ""
    sample_rate = ""
    bitrate = ""

    if quality is not None:
        raw_codec = str(getattr(quality, "codec", "") or getattr(quality, "container", "") or "").upper()
        if raw_codec:
            codec = raw_codec
        bd = getattr(quality, "bit_depth", None)
        if bd:
            bit_depth = f"{int(bd)} bit"
        sr = getattr(quality, "sample_rate", None)
        if sr:
            sr_i = int(sr)
            if sr_i >= 1000000:
                sample_rate = f"{sr_i / 1000000.0:.2f} MHz"
            else:
                khz = sr_i / 1000.0
                sample_rate = f"{int(khz)} kHz" if abs(khz - round(khz)) < 0.05 else f"{khz:.1f} kHz"
        br = getattr(quality, "bitrate", None)
        if br:
            bitrate = f"{int(round(int(br) / 1000.0))} kbps"
        elif sr and bd:
            est = int(round(int(sr) * int(bd) * 2 * 0.65 / 1000.0))
            if est > 0:
                bitrate = f"~{est} kbps"

    upper_badge = spec_badge.upper()
    if not codec:
        for tok in ("DSD256", "DSD128", "DSD64", "DSD", "FLAC", "WAV", "APE", "ALAC", "MP3"):
            if tok in upper_badge:
                codec = tok
                break
    if not bit_depth:
        if "24BIT" in upper_badge or "24 BIT" in upper_badge:
            bit_depth = "24 bit"
        elif "16BIT" in upper_badge or "16 BIT" in upper_badge:
            bit_depth = "16 bit"
        elif "DSD" in upper_badge:
            bit_depth = "1 bit"
    if not sample_rate:
        for khz_s in ("384", "352.8", "192", "176.4", "96", "88.2", "48", "44.1"):
            if f"{khz_s}KHZ" in upper_badge or f"{khz_s} KHZ" in upper_badge:
                sample_rate = f"{khz_s} kHz"
                break
    if not bitrate:
        if "DSD" in (codec or upper_badge):
            bitrate = "5644 kbps" if "128" in upper_badge else "2822 kbps"
        elif "24" in bit_depth and "192" in sample_rate:
            bitrate = "~5800 kbps"
        elif "24" in bit_depth and "96" in sample_rate:
            bitrate = "~3100 kbps"
        elif codec in ("FLAC", "WAV", "APE", "ALAC"):
            bitrate = "无损母带"
        else:
            bitrate = "原盘规格"

    site_id = str(getattr(detail, "site_id", "") or "cnhires").lower()
    source_name = "CNHiRes (cnhires.com)" if site_id in ("cnhires", "cnhifi") else site_id.upper()
    return {
        "format": codec or "HI-RES",
        "bit_depth": bit_depth or "24 bit",
        "sample_rate": sample_rate or "96 kHz",
        "bitrate": bitrate,
        "source": source_name,
    }


def _badge_palette(spec_text: str) -> tuple[QColor, QColor]:
    upper = str(spec_text or "").upper()
    if any(tok in upper for tok in ("DSD", "DSF", "DFF", "SACD")):
        fg = QColor(studio_theme.token("warn"))
        bg = QColor(studio_theme.token("warn_bg"))
        bg.setAlpha(240)
        return fg, bg
    if any(tok in upper for tok in ("24BIT", "24 BIT", "96KHZ", "192KHZ", "HI-RES")):
        fg = QColor(studio_theme.token("text"))
        bg = QColor(studio_theme.token("card2"))
        bg.setAlpha(240)
        return fg, bg
    fg = QColor(studio_theme.token("text"))
    bg = QColor(studio_theme.token("card"))
    bg.setAlpha(240)
    return fg, bg


class _AlbumCoverFrame(QWidget):
    """Crisp Hi-Res album cover artwork widget with theme-adaptive vinyl disc & spec badge."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(220, 220)
        self._pixmap: QPixmap | None = None
        self._title: str = ""
        self._artist: str = ""
        self._badge: str = ""

    def set_cover_size(self, px: int) -> None:
        side = max(128, int(px))
        if self.width() != side or self.height() != side:
            self.setFixedSize(side, side)
            self.update()

    def set_artwork(self, pixmap: QPixmap | None, *, title: str = "", artist: str = "", badge: str = "") -> None:
        self._pixmap = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        self._title = title
        self._artist = artist
        self._badge = badge
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)

        clip = QPainterPath()
        clip.addRoundedRect(rect, 14.0, 14.0)
        p.setClipPath(clip)

        if self._pixmap is not None and not self._pixmap.isNull():
            scaled = self._pixmap.scaled(
                int(rect.width() * self.devicePixelRatioF()),
                int(rect.height() * self.devicePixelRatioF()),
                Qt.KeepAspectRatioByExpanding,
                Qt.SmoothTransformation,
            )
            scaled.setDevicePixelRatio(self.devicePixelRatioF())
            sx = (scaled.width() / self.devicePixelRatioF() - rect.width()) / 2.0
            sy = (scaled.height() / self.devicePixelRatioF() - rect.height()) / 2.0
            p.drawPixmap(QPointF(rect.x() - sx, rect.y() - sy), scaled)
        else:
            c_top = QColor(studio_theme.token("card2"))
            c_mid = QColor(studio_theme.token("card"))
            c_bot = QColor(studio_theme.token("surface"))
            grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
            grad.setColorAt(0.0, c_top)
            grad.setColorAt(0.55, c_mid)
            grad.setColorAt(1.0, c_bot)
            p.fillRect(rect, grad)

            # Theme-adaptive monochrome vinyl disc motif (zero hardcoded hex / zero cyan)
            side = min(rect.width(), rect.height())
            disc_r = side * 0.285
            cx, cy = rect.center().x(), rect.center().y() - side * 0.055
            text_col = QColor(studio_theme.token("text"))
            muted_col = QColor(studio_theme.token("muted"))
            rim_col = QColor(studio_theme.token("console_rim"))
            disc_fill = (
                QColor(studio_theme.token("bg"))
                if studio_theme.is_dark
                else QColor(studio_theme.token("card2")).darker(108)
            )
            outer_pen = QColor(text_col)
            outer_pen.setAlpha(44 if studio_theme.is_dark else 58)
            p.setPen(QPen(outer_pen, 1.0))
            p.setBrush(disc_fill)
            p.drawEllipse(QPointF(cx, cy), disc_r, disc_r)
            groove_pen = QColor(muted_col)
            groove_pen.setAlpha(40 if studio_theme.is_dark else 54)
            p.setPen(QPen(groove_pen, 1.0))
            p.setBrush(Qt.NoBrush)
            for ratio in (0.75, 0.56, 0.375):
                p.drawEllipse(QPointF(cx, cy), disc_r * ratio, disc_r * ratio)
            hub_pen = QColor(text_col)
            hub_pen.setAlpha(140)
            p.setPen(QPen(hub_pen, 1.0))
            p.setBrush(rim_col)
            p.drawEllipse(QPointF(cx, cy), max(6.0, disc_r * 0.16), max(6.0, disc_r * 0.16))
            p.setPen(Qt.NoPen)
            p.setBrush(disc_fill)
            p.drawEllipse(QPointF(cx, cy), max(2.2, disc_r * 0.05), max(2.2, disc_r * 0.05))

            p.setPen(text_col)
            f = QFont(self.font())
            f.setPointSizeF(9.8 if side >= 190 else 8.8)
            f.setBold(True)
            p.setFont(f)
            fm = p.fontMetrics()
            title_box = QRectF(12, rect.bottom() - 46, rect.width() - 24, 22)
            p.drawText(
                title_box,
                Qt.AlignCenter,
                fm.elidedText(self._title or "Hi-Res Master", Qt.ElideRight, int(title_box.width())),
            )
            p.setPen(muted_col)
            f2 = QFont(self.font())
            f2.setPointSizeF(8.3 if side >= 190 else 7.8)
            p.setFont(f2)
            fm2 = p.fontMetrics()
            art_box = QRectF(12, rect.bottom() - 24, rect.width() - 24, 18)
            p.drawText(
                art_box,
                Qt.AlignCenter,
                fm2.elidedText(self._artist or "Lossless Audio", Qt.ElideRight, int(art_box.width())),
            )

        if self._badge:
            badge_text = self._badge[:20]
            bf = mono_font(7.8, bold=True)
            p.setFont(bf)
            fm = p.fontMetrics()
            bw = min(rect.width() - 20, fm.horizontalAdvance(badge_text) + 16)
            bh = 22.0
            brect = QRectF(rect.x() + 10, rect.y() + 10, bw, bh)
            fg_col, bg_col = _badge_palette(badge_text)
            border_col = QColor(studio_theme.token("border_strong"))
            p.setPen(QPen(border_col, 0.9))
            p.setBrush(bg_col)
            p.drawRoundedRect(brect, 6.0, 6.0)
            p.setPen(fg_col)
            p.drawText(brect, Qt.AlignCenter, badge_text)

        p.setClipping(False)
        p.setPen(QPen(QColor(studio_theme.token("border")), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, 14.0, 14.0)
        p.end()


class _TrackRowButton(QFrame):
    """Interactive tracklist row with Console Hover feedback and direct play trigger."""

    clicked = Signal(int)

    def __init__(self, index: int, number_label: str, title: str, spec: str, duration: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._index = index
        self._raw_title = str(title or "")
        self._hovered = False
        self._pressed = False
        self._cursor: QPointF | None = None
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setFixedHeight(42)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 12, 4)
        lay.setSpacing(8)

        self._num_lbl = QLabel(number_label, self)
        self._num_lbl.setFont(mono_font(8.8, bold=True))
        self._num_lbl.setProperty("role", "muted")
        self._num_lbl.setFixedWidth(26)
        lay.addWidget(self._num_lbl)

        self._title_lbl = QLabel(self._raw_title, self)
        self._title_lbl.setMinimumWidth(0)
        self._title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        lay.addWidget(self._title_lbl, 1)

        self._spec_lbl: QLabel | None = None
        if spec:
            sp_lbl = QLabel(spec, self)
            sp_lbl.setFont(mono_font(7.8, bold=True))
            self._spec_lbl = sp_lbl
            lay.addWidget(sp_lbl)

        self._dur_lbl = QLabel(duration, self)
        self._dur_lbl.setFont(mono_font(8.5))
        self._dur_lbl.setProperty("role", "muted")
        self._dur_lbl.setFixedWidth(44)
        self._dur_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self._dur_lbl)

        self._play_btn = QPushButton("播放", self)
        self._play_btn.setProperty("tier", "ghost")
        self._play_btn.setFixedHeight(26)
        self._play_btn.setCursor(Qt.PointingHandCursor)
        self._play_btn.clicked.connect(lambda: self.clicked.emit(self._index))
        lay.addWidget(self._play_btn)
        self.refresh_theme()

    def _elide_title(self) -> None:
        avail = max(48, self._title_lbl.width())
        self._title_lbl.setText(QFontMetrics(self._title_lbl.font()).elidedText(self._raw_title, Qt.ElideRight, avail))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._spec_lbl is not None:
            self._spec_lbl.setVisible(self.width() >= 340)
        self._elide_title()

    def refresh_theme(self) -> None:
        text_c = studio_theme.token("text")
        muted_c = studio_theme.token("muted")
        self._title_lbl.setStyleSheet(_qss_label(text_c))
        muted_qss = _qss_label(muted_c)
        self._num_lbl.setStyleSheet(muted_qss)
        self._dur_lbl.setStyleSheet(muted_qss)
        if self._spec_lbl is not None:
            self._spec_lbl.setStyleSheet(
                f"color: {text_c}; "
                f"background: {studio_theme.token('card2')}; "
                f"border: 1px solid {studio_theme.token('border')}; "
                "padding: 2px 7px; border-radius: 5px;"
            )
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._pressed = False
        self._cursor = None
        self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self._cursor = event.position()
        if self._hovered:
            self.update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._pressed:
            self._pressed = False
            self.update()
            if self.rect().contains(event.position().toPoint()):
                self.clicked.emit(self._index)
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        if self._hovered:
            bg = QColor(studio_theme.token("hover"))
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(rect, 8.0, 8.0)
            _safe_paint_console_hover(p, rect, 1.0, self._cursor, pressed=self._pressed, radius=8.0)
        else:
            p.setPen(QPen(QColor(studio_theme.token("divider")), 1.0))
            p.drawLine(QPointF(12.0, self.height() - 0.5), QPointF(self.width() - 12.0, self.height() - 0.5))
        p.end()


class AlbumDetailView(QWidget):
    """Rich web-like in-app Hi-Res album detail view with quality selector, telemetry, tracklist & netdisk mirrors."""

    back_requested = Signal()
    play_highest_requested = Signal(object, int)        # (detail, track_index)
    play_mirror_requested = Signal(object, object)      # (detail, mirror)
    download_auto_requested = Signal(object)            # (detail,)
    download_mirror_requested = Signal(object, object)  # (detail, mirror)
    download_requested = Signal(str, str)               # (share_url, passcode_or_empty)
    audition_requested = Signal(object)                 # (detail,)
    quality_changed = Signal(str)                       # "exhigh" | "lossless" | "hires"
    open_accounts_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._detail: Any = None
        self._is_loading: bool = False
        self._quality_tier: str = "lossless"
        self._status_tone: str = "muted"
        self._netdisk_auth_map: dict[str, bool] = {}
        self._track_rows: list[_TrackRowButton] = []
        self._pending_tracks: list[Any] = []
        self._pending_default_spec: str = ""
        self._track_render_offset: int = 0
        self._track_batch_timer = QTimer(self)
        self._track_batch_timer.setSingleShot(True)
        self._track_batch_timer.setInterval(0)
        self._track_batch_timer.timeout.connect(self._append_next_track_batch)
        self._mirror_cards: list[QWidget] = []
        self._mirror_style_refs: list[tuple[QFrame, QLabel | None, QLabel | None, QLabel | None]] = []
        self._telemetry_cells: list[QWidget] = []
        self._telemetry_captions: list[QLabel] = []
        self._compact_layout: bool | None = None
        self._unbind_theme: Any = None

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 6, 12, 8)
        root.setSpacing(10)

        # Top navigation strip
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(10)

        self.back_btn = QPushButton("返回母带库", self)
        self.back_btn.setProperty("pill", True)
        self.back_btn.setIconSize(QSize(14, 14))
        self.back_btn.setCursor(Qt.PointingHandCursor)
        self.back_btn.clicked.connect(self.back_requested.emit)
        top_bar.addWidget(self.back_btn)

        self.breadcrumb_lbl = QLabel("CNHiRes / CNHiFi · 专辑详情", self)
        self.breadcrumb_lbl.setProperty("role", "muted")
        self.breadcrumb_lbl.setMinimumWidth(0)
        top_bar.addWidget(self.breadcrumb_lbl, 1)

        self.copy_source_btn = QPushButton("复制专辑链接", self)
        self.copy_source_btn.setProperty("tier", "ghost")
        self.copy_source_btn.setCursor(Qt.PointingHandCursor)
        self.copy_source_btn.clicked.connect(self._copy_source_url)
        top_bar.addWidget(self.copy_source_btn)
        root.addLayout(top_bar)

        # Scrollable content area
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.viewport().setAutoFillBackground(False)
        self._scroll = scroll

        body = QWidget(scroll)
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(0, 2, 6, 16)
        body_lay.setSpacing(12)

        # Hero Card
        hero_card = StudioCard(body, padding=(16, 14, 16, 14), spacing=12)
        self._hero_card = hero_card
        hero_row = QBoxLayout(QBoxLayout.LeftToRight)
        hero_row.setSpacing(16)
        self._hero_row = hero_row

        self.cover_frame = _AlbumCoverFrame(hero_card)
        hero_row.addWidget(self.cover_frame, 0, Qt.AlignTop)

        meta_col = QVBoxLayout()
        meta_col.setSpacing(8)

        badge_row = FlowLayout(spacing=6)
        self.site_badge = StatusBadge("CNHiRes · 会员库", "muted", hero_card)
        self.spec_badge_widget = StatusBadge("FLAC 24bit/192kHz", "muted", hero_card)
        self.mirror_count_badge = StatusBadge("0 个原盘镜像", "muted", hero_card)
        badge_row.addWidget(self.site_badge)
        badge_row.addWidget(self.spec_badge_widget)
        badge_row.addWidget(self.mirror_count_badge)
        meta_col.addLayout(badge_row)

        self.title_lbl = QLabel("专辑名称", hero_card)
        tf = QFont(self.font())
        tf.setPointSizeF(16.5)
        tf.setBold(True)
        self.title_lbl.setFont(tf)
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.setWordWrap(True)
        meta_col.addWidget(self.title_lbl)

        self.artist_lbl = QLabel("歌手 · 发行信息", hero_card)
        self.artist_lbl.setProperty("role", "muted")
        self.artist_lbl.setMinimumWidth(0)
        self.artist_lbl.setWordWrap(True)
        meta_col.addWidget(self.artist_lbl)

        # Audio Spec Telemetry Card (responsive grid: 1x5 wide, 3+2 compact)
        self.telemetry_frame = QFrame(hero_card)
        self._telemetry_grid = QGridLayout(self.telemetry_frame)
        self._telemetry_grid.setContentsMargins(12, 8, 12, 8)
        self._telemetry_grid.setHorizontalSpacing(14)
        self._telemetry_grid.setVerticalSpacing(6)
        self._telemetry_labels: dict[str, QLabel] = {}
        for key, caption in (
            ("format", "格式"),
            ("bit_depth", "位深"),
            ("sample_rate", "采样率"),
            ("bitrate", "码率"),
            ("source", "来源"),
        ):
            cell = QWidget(self.telemetry_frame)
            col = QVBoxLayout(cell)
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(2)
            cap = QLabel(caption, cell)
            cap.setProperty("role", "muted")
            cap.setStyleSheet("border: none; background: transparent;")
            val = QLabel("--", cell)
            val.setFont(mono_font(9.2, bold=True))
            val.setMinimumWidth(0)
            col.addWidget(cap)
            col.addWidget(val)
            self._telemetry_cells.append(cell)
            self._telemetry_captions.append(cap)
            self._telemetry_labels[key] = val
        meta_col.addWidget(self.telemetry_frame)

        # CNHiFi Quality Tier Selector
        q_row = QBoxLayout(QBoxLayout.LeftToRight)
        q_row.setSpacing(8)
        self._q_row = q_row
        self._q_lbl = QLabel("音质档位", hero_card)
        self._q_lbl.setProperty("role", "muted")
        q_row.addWidget(self._q_lbl)
        self.quality_segment = PillSegment(list(CNHIFI_QUALITY_TIERS), hero_card)
        self.quality_segment.set_current(self._quality_tier, emit=False)
        self.quality_segment.changed.connect(self._on_quality_segment_changed)
        q_row.addWidget(self.quality_segment)
        q_row.addStretch(1)
        meta_col.addLayout(q_row)

        # Primary CTA Buttons (responsive flow so narrow viewports never clip/overlap)
        cta_row = FlowLayout(spacing=8)

        self.play_highest_btn = QPushButton("播放最高码率", hero_card)
        self.play_highest_btn.setProperty("tier", "primary")
        self.play_highest_btn.setIconSize(QSize(14, 14))
        self.play_highest_btn.setCursor(Qt.PointingHandCursor)
        self.play_highest_btn.setMinimumHeight(36)
        self.play_highest_btn.clicked.connect(self._on_play_highest)
        cta_row.addWidget(self.play_highest_btn)

        self.download_auto_btn = QPushButton("自动获取提取码并下载", hero_card)
        self.download_auto_btn.setProperty("pill", True)
        self.download_auto_btn.setCursor(Qt.PointingHandCursor)
        self.download_auto_btn.setMinimumHeight(36)
        self.download_auto_btn.clicked.connect(self._on_download_auto)
        cta_row.addWidget(self.download_auto_btn)

        self.audition_btn = QPushButton("站内试听", hero_card)
        self.audition_btn.setProperty("tier", "ghost")
        self.audition_btn.setCursor(Qt.PointingHandCursor)
        self.audition_btn.setMinimumHeight(36)
        self.audition_btn.clicked.connect(self._on_audition)
        cta_row.addWidget(self.audition_btn)
        meta_col.addLayout(cta_row)

        self.status_lbl = QLabel("", hero_card)
        self.status_lbl.setProperty("role", "muted")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.hide()
        meta_col.addWidget(self.status_lbl)

        hero_row.addLayout(meta_col, 1)
        hero_card.body_layout().addLayout(hero_row)
        body_lay.addWidget(hero_card)

        # Lower two-column section (stacks vertically when narrow): Tracklist + Netdisk Mirrors
        lower = QBoxLayout(QBoxLayout.LeftToRight)
        lower.setSpacing(12)
        self._lower_layout = lower

        # Left: Tracklist card
        tracks_card = StudioCard(body, padding=(14, 12, 14, 12), spacing=8)
        tr_head = QHBoxLayout()
        tr_title = QLabel("曲目", tracks_card)
        tr_title.setProperty("role", "section")
        tr_head.addWidget(tr_title)
        self.track_count_lbl = QLabel("0 首", tracks_card)
        self.track_count_lbl.setProperty("role", "muted")
        tr_head.addWidget(self.track_count_lbl)
        tr_head.addStretch(1)
        tracks_card.body_layout().addLayout(tr_head)

        self._tracks_box = QVBoxLayout()
        self._tracks_box.setSpacing(4)
        tracks_card.body_layout().addLayout(self._tracks_box)
        tracks_card.body_layout().addStretch(1)
        lower.addWidget(tracks_card, 6)

        # Right: Netdisk Mirrors card
        mirrors_card = StudioCard(body, padding=(14, 12, 14, 12), spacing=8)
        mr_head = QHBoxLayout()
        mr_title = QLabel("网盘原盘", mirrors_card)
        mr_title.setProperty("role", "section")
        mr_head.addWidget(mr_title)
        mr_head.addStretch(1)
        mirrors_card.body_layout().addLayout(mr_head)

        self._mirrors_box = QVBoxLayout()
        self._mirrors_box.setSpacing(8)
        mirrors_card.body_layout().addLayout(self._mirrors_box)

        self.desc_lbl = QLabel("", mirrors_card)
        self.desc_lbl.setProperty("role", "muted")
        self.desc_lbl.setWordWrap(True)
        self.desc_lbl.hide()
        mirrors_card.body_layout().addWidget(self.desc_lbl)
        mirrors_card.body_layout().addStretch(1)
        lower.addWidget(mirrors_card, 4)

        body_lay.addLayout(lower, 1)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)
        self._sync_quality_cta_copy()
        self._apply_responsive_layout()
        self.apply_theme()
        _bind_theme_changed(self, "apply_theme")

    def _apply_responsive_layout(self) -> None:
        w = int(self.width() or 0)
        compact = 0 < w < 820
        if self._compact_layout == compact:
            return
        self._compact_layout = compact
        self.cover_frame.set_cover_size(156 if compact else 220)
        self._hero_row.setSpacing(12 if compact else 18)
        self._q_row.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)
        self._lower_layout.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)

        # Re-place telemetry cells: 1x5 wide, 3+2 compact
        while self._telemetry_grid.count():
            self._telemetry_grid.takeAt(0)
        if compact:
            positions = ((0, 0), (0, 1), (0, 2), (1, 0), (1, 1))
            for idx, cell in enumerate(self._telemetry_cells):
                r, c = positions[idx]
                span = 2 if idx == 4 else 1
                self._telemetry_grid.addWidget(cell, r, c, 1, span)
            self._telemetry_grid.setColumnStretch(0, 1)
            self._telemetry_grid.setColumnStretch(1, 1)
            self._telemetry_grid.setColumnStretch(2, 1)
        else:
            for idx, cell in enumerate(self._telemetry_cells):
                self._telemetry_grid.addWidget(cell, 0, idx)
                self._telemetry_grid.setColumnStretch(idx, 1 if idx == 4 else 0)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def shutdown(self) -> None:
        try:
            if self._track_batch_timer.isActive():
                self._track_batch_timer.stop()
        except RuntimeError:
            pass
        self._pending_tracks.clear()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        self._unbind_theme = None
        try:
            self._clear_layout(self._tracks_box)
            self._clear_layout(self._mirrors_box)
        except RuntimeError:
            pass
        self._track_rows.clear()
        self._mirror_cards.clear()
        self._mirror_style_refs.clear()

    def _apply_status_theme(self) -> None:
        if self._status_tone == "accent":
            self.status_lbl.setStyleSheet(f"color: {studio_theme.token('text')};")
        elif self._status_tone == "err":
            self.status_lbl.setStyleSheet(f"color: {studio_theme.token('err')};")
        else:
            self.status_lbl.setStyleSheet(f"color: {studio_theme.token('muted')};")
            self.status_lbl.setProperty("role", "muted")

    def _apply_mirror_card_theme(
        self,
        card: QFrame,
        code_lbl: QLabel | None,
        unzip_lbl: QLabel | None,
        url_lbl: QLabel | None = None,
    ) -> None:
        text_c = studio_theme.token("text")
        muted_c = studio_theme.token("muted")
        card.setStyleSheet(
            f"QFrame {{ background: {studio_theme.token('input')}; "
            f"border: 1px solid {studio_theme.token('border')}; border-radius: 10px; }}"
        )
        chip_qss = (
            f"border: none; background: {studio_theme.token('card2')}; "
            f"color: {text_c}; padding: 2px 7px; border-radius: 5px;"
        )
        if code_lbl is not None:
            code_lbl.setStyleSheet(chip_qss)
        if unzip_lbl is not None:
            unzip_lbl.setStyleSheet(chip_qss)
        if url_lbl is not None:
            url_lbl.setStyleSheet(f"border: none; background: transparent; color: {muted_c};")

    def apply_theme(self, *_args) -> None:
        text_c = studio_theme.token("text")
        muted_c = studio_theme.token("muted")
        text_qss = _qss_label(text_c)
        muted_qss = _qss_label(muted_c)
        self.back_btn.setIcon(studio_theme.icon("chevron_left", "text", 14))
        self.play_highest_btn.setIcon(
            studio_theme.icon("play", size=14, color_override=_primary_fg())
        )
        self.title_lbl.setStyleSheet(text_qss)
        for lbl in (self.artist_lbl, self.breadcrumb_lbl, self.track_count_lbl):
            lbl.setStyleSheet(muted_qss)
        self.telemetry_frame.setStyleSheet(
            f"QFrame {{ background: {studio_theme.token('input')}; "
            f"border: 1px solid {studio_theme.token('border')}; border-radius: 10px; }}"
        )
        for cap_lbl in self._telemetry_captions:
            cap_lbl.setStyleSheet(muted_qss)
        for val_lbl in self._telemetry_labels.values():
            val_lbl.setStyleSheet(text_qss)
        self._apply_status_theme()
        for row in self._track_rows:
            try:
                row.refresh_theme()
            except RuntimeError:
                pass
        for card, c_lbl, u_lbl, url_lbl in self._mirror_style_refs:
            try:
                self._apply_mirror_card_theme(card, c_lbl, u_lbl, url_lbl)
            except RuntimeError:
                pass
        self.cover_frame.update()
        self.update()

    _apply_theme = apply_theme

    def current_detail(self) -> Any:
        return self._detail

    def selected_quality(self) -> str:
        return self._quality_tier

    def set_quality(self, tier: str, *, emit: bool = False) -> None:
        normalized = _normalize_quality_tier(tier)
        changed = normalized != self._quality_tier
        self._quality_tier = normalized
        self.quality_segment.set_current(normalized, emit=False)
        self._sync_quality_cta_copy()
        if emit and changed:
            self.quality_changed.emit(normalized)

    def _on_quality_segment_changed(self, tier: str) -> None:
        self._quality_tier = _normalize_quality_tier(tier)
        self._sync_quality_cta_copy()
        self.quality_changed.emit(self._quality_tier)

    def _sync_quality_cta_copy(self) -> None:
        if self._quality_tier == "exhigh":
            self.play_highest_btn.setText("播放试听音质")
        elif self._quality_tier == "lossless":
            self.play_highest_btn.setText("播放无损 FLAC")
        else:
            self.play_highest_btn.setText("播放最高码率")

    def set_cover_pixmap(self, pixmap: QPixmap | None) -> None:
        if self._detail is None:
            return
        self.cover_frame.set_artwork(
            pixmap,
            title=str(getattr(self._detail, "title", "") or ""),
            artist=str(getattr(self._detail, "artist", "") or ""),
            badge=str(getattr(self._detail, "spec_badge", "") or ""),
        )

    def set_status(self, text: str, *, tone: str = "subtle") -> None:
        self._status_tone = str(tone or "subtle")
        self.status_lbl.setText(str(text or ""))
        self.status_lbl.setVisible(bool(text))
        self._apply_status_theme()

    def set_detail(self, detail: Any, *, cover_pixmap: QPixmap | None = None, loading: bool = False) -> None:
        """Populate the in-app album detail view from a HiResAlbumDetail instance."""
        self._detail = detail
        self._is_loading = bool(loading)
        title = str(getattr(detail, "title", "") or "未命名专辑")
        artist = str(getattr(detail, "artist", "") or "未知歌手")
        release = str(getattr(detail, "release_info", "") or "").strip()
        spec_badge = str(getattr(detail, "spec_badge", "") or "HI-RES").strip()
        mirrors = list(getattr(detail, "mirrors", ()) or ())
        tracks = list(getattr(detail, "tracks", ()) or ())
        audition_url = str(getattr(detail, "audition_url", "") or "").strip()
        desc = str(getattr(detail, "description", "") or "").strip()

        self.cover_frame.set_artwork(cover_pixmap, title=title, artist=artist, badge=spec_badge)
        self.title_lbl.setText(title)
        sub_parts = [artist]
        if release:
            sub_parts.append(release)
        self.artist_lbl.setText(" · ".join(p for p in sub_parts if p))

        tel = _quality_telemetry_fields(detail)
        for k, lbl in self._telemetry_labels.items():
            lbl.setText(tel.get(k, "--"))
        self.breadcrumb_lbl.setText(f"{tel['source']} · 专辑详情")
        self.spec_badge_widget.setText(spec_badge)
        self.mirror_count_badge.setText(f"{len(mirrors)} 个原盘镜像")

        self.audition_btn.setEnabled(bool(audition_url))
        self.audition_btn.setToolTip(
            "播放站内试听" if audition_url else "暂无试听，可试其他音质"
        )
        self.download_auto_btn.setEnabled(bool(mirrors))
        self.play_highest_btn.setEnabled(bool(mirrors or audition_url))

        if loading:
            self.set_status("正在加载曲目、提取码和解压密码…", tone="accent")
        elif mirrors:
            codes = sum(1 for m in mirrors if getattr(m, "access_code", ""))
            unzips = sum(1 for m in mirrors if getattr(m, "unzip_password", ""))
            self.set_status(
                f"{len(mirrors)} 个网盘镜像，{codes} 个提取码，{unzips} 个解压密码",
                tone="subtle",
            )
        else:
            self.set_status("")

        self._rebuild_tracks(tracks, spec_badge)
        self._rebuild_mirrors(mirrors)

        if desc:
            self.desc_lbl.setText(f"专辑简介：{desc[:360]}")
            self.desc_lbl.show()
        else:
            self.desc_lbl.hide()

    def _clear_layout(self, lay: QBoxLayout) -> None:
        try:
            from shiboken6 import isValid

            if not isValid(lay):
                return
        except Exception:
            pass
        try:
            while lay.count():
                item = lay.takeAt(0)
                if item is None:
                    continue
                w = item.widget()
                if w is not None:
                    cb = getattr(w, "_clock_binding", None)
                    if cb is not None and hasattr(cb, "close"):
                        try:
                            cb.close()
                        except Exception:
                            pass
                    retire_layout_widget(w, None)
                    continue
                sub = item.layout()
                if sub is not None:
                    if isinstance(sub, QBoxLayout):
                        self._clear_layout(sub)
                    sub.deleteLater()
        except RuntimeError:
            return

    def _append_track_slice(self, start: int, end: int) -> None:
        for idx in range(start, min(end, len(self._pending_tracks))):
            tr = self._pending_tracks[idx]
            t_idx = int(getattr(tr, "index", idx + 1) or (idx + 1))
            t_title = str(getattr(tr, "title", "") or f"Track {t_idx:02d}")
            t_spec = str(getattr(tr, "spec", "") or self._pending_default_spec or "")
            t_dur = _fmt_duration(getattr(tr, "duration_sec", 0))
            row = _TrackRowButton(idx, f"{t_idx:02d}", t_title, t_spec, t_dur, self)
            row.clicked.connect(self._on_track_clicked)
            self._tracks_box.addWidget(row)
            self._track_rows.append(row)
        self._track_render_offset = min(end, len(self._pending_tracks))

    def _append_next_track_batch(self) -> None:
        if self._track_render_offset >= len(self._pending_tracks):
            return
        nxt_end = min(len(self._pending_tracks), self._track_render_offset + _TRACK_NEXT_WAVE_BATCH)
        self._append_track_slice(self._track_render_offset, nxt_end)
        if self._track_render_offset < len(self._pending_tracks):
            self._track_batch_timer.start()

    def flush_pending_tracks(self) -> None:
        """Synchronously complete any remaining incremental track rows."""
        if self._track_batch_timer.isActive():
            self._track_batch_timer.stop()
        if self._track_render_offset < len(self._pending_tracks):
            self._append_track_slice(self._track_render_offset, len(self._pending_tracks))

    def _rebuild_tracks(self, tracks: list[Any], default_spec: str) -> None:
        if self._track_batch_timer.isActive():
            self._track_batch_timer.stop()
        self._pending_tracks = []
        self._pending_default_spec = ""
        self._track_render_offset = 0
        self._clear_layout(self._tracks_box)
        self._track_rows.clear()
        if not tracks:
            if self._is_loading:
                self.track_count_lbl.setText("加载中…")
                skel = ShimmerSkeleton(self, rows=4, card_height=40)
                skel.setObjectName("albumDetailTracksSkeleton")
                self._tracks_box.addWidget(skel)
                return
            self.track_count_lbl.setText("0 首")
            empty = QLabel("暂无曲目列表，可试播首曲。", self)
            empty.setProperty("role", "muted")
            empty.setWordWrap(True)
            self._tracks_box.addWidget(empty)
            return
        self.track_count_lbl.setText(f"{len(tracks)} 首")
        self._pending_tracks = list(tracks)
        self._pending_default_spec = str(default_spec or "")
        self._append_track_slice(0, min(len(self._pending_tracks), _TRACK_FIRST_WAVE_BATCH))
        if self._track_render_offset < len(self._pending_tracks):
            self._track_batch_timer.start()

    def set_netdisk_auth_map(self, auth_map: dict[str, bool] | None) -> None:
        """Update per-platform netdisk login connectivity badges and mirror card actions."""
        self._netdisk_auth_map = {str(k).strip().lower(): bool(v) for k, v in (auth_map or {}).items()}
        if self._detail is not None:
            self._rebuild_mirrors(list(getattr(self._detail, "mirrors", ()) or ()))

    def _rebuild_mirrors(self, mirrors: list[Any]) -> None:
        self._clear_layout(self._mirrors_box)
        self._mirror_cards.clear()
        self._mirror_style_refs.clear()
        if not mirrors:
            if self._is_loading:
                skel = ShimmerSkeleton(self, rows=2, card_height=68)
                skel.setObjectName("albumDetailMirrorsSkeleton")
                self._mirrors_box.addWidget(skel)
                return
            empty = QLabel("暂无网盘镜像，登录 CNHiRes 会员可访问夸克、百度、115、123 原盘。", self)
            empty.setProperty("role", "muted")
            empty.setWordWrap(True)
            self._mirrors_box.addWidget(empty)
            return

        _LOGIN_FREE_PLATS = frozenset(("pan123", "lanzou", "ctfile"))
        for m in mirrors:
            card = QFrame(self)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(12, 10, 12, 10)
            cl.setSpacing(6)

            top = QHBoxLayout()
            plat = str(getattr(m, "platform", "") or "").strip().lower()
            plat_label = str(getattr(m, "platform_label", "") or plat or "网盘")
            top.addWidget(StatusBadge(plat_label, "muted", card))

            is_login_free = plat in _LOGIN_FREE_PLATS
            is_connected = is_login_free or bool(self._netdisk_auth_map.get(plat, False))
            if is_connected:
                top.addWidget(StatusBadge("已连通 · 滚动防爆", "ok", card))
            else:
                top.addWidget(StatusBadge("未登录网盘", "warn", card))

            top.addStretch(1)
            cl.addLayout(top)

            c_lbl: QLabel | None = None
            u_lbl: QLabel | None = None
            code = str(getattr(m, "access_code", "") or "").strip()
            unzip = str(getattr(m, "unzip_password", "") or "").strip()
            if code or unzip:
                meta_row = QHBoxLayout()
                meta_row.setSpacing(6)
                if code:
                    c_lbl = QLabel(f"提取码 {code}", card)
                    c_lbl.setFont(mono_font(8.3, bold=True))
                    meta_row.addWidget(c_lbl)
                if unzip:
                    u_lbl = QLabel(f"解压密码 {unzip}", card)
                    u_lbl.setFont(mono_font(8.1, bold=True))
                    meta_row.addWidget(u_lbl)
                meta_row.addStretch(1)
                cl.addLayout(meta_row)

            url_str = str(getattr(m, "url", "") or "")
            url_lbl = QLabel(card)
            url_lbl.setProperty("role", "muted")
            url_lbl.setMinimumWidth(0)
            url_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            url_lbl.setText(QFontMetrics(url_lbl.font()).elidedText(url_str, Qt.ElideMiddle, 240))
            url_lbl.setToolTip(url_str)
            cl.addWidget(url_lbl)

            self._apply_mirror_card_theme(card, c_lbl, u_lbl, url_lbl)
            self._mirror_style_refs.append((card, c_lbl, u_lbl, url_lbl))

            btn_flow = FlowLayout(spacing=6)
            play_btn = QPushButton("滚动防爆播放", card)
            if is_connected:
                play_btn.setProperty("tier", "primary")
            else:
                play_btn.setProperty("pill", True)
            play_btn.setFixedHeight(28)
            play_btn.setCursor(Qt.PointingHandCursor)
            play_btn.clicked.connect(lambda _c=False, mir=m: self._on_play_mirror(mir))
            btn_flow.addWidget(play_btn)

            if not is_connected and plat:
                login_nd_btn = QPushButton("登录此网盘", card)
                login_nd_btn.setProperty("tier", "primary")
                login_nd_btn.setFixedHeight(28)
                login_nd_btn.setCursor(Qt.PointingHandCursor)
                login_nd_btn.clicked.connect(lambda _c=False, pp=plat: self.open_accounts_requested.emit(pp))
                btn_flow.addWidget(login_nd_btn)

            dl_btn = QPushButton("取码下载", card)
            dl_btn.setProperty("pill", True)
            dl_btn.setFixedHeight(28)
            dl_btn.setCursor(Qt.PointingHandCursor)
            dl_btn.clicked.connect(lambda _c=False, mir=m: self._on_download_mirror(mir))
            btn_flow.addWidget(dl_btn)

            cp_btn = QPushButton("复制链+码", card)
            cp_btn.setProperty("tier", "ghost")
            cp_btn.setFixedHeight(28)
            cp_btn.setCursor(Qt.PointingHandCursor)
            cp_btn.clicked.connect(lambda _c=False, mir=m: self._copy_mirror(mir))
            btn_flow.addWidget(cp_btn)

            cl.addLayout(btn_flow)

            self._mirrors_box.addWidget(card)
            self._mirror_cards.append(card)

    def _on_play_mirror(self, mirror: Any) -> None:
        if self._detail is not None:
            self.play_mirror_requested.emit(self._detail, mirror)

    def _on_play_highest(self) -> None:
        if self._detail is not None:
            self.play_highest_requested.emit(self._detail, 0)

    def _on_track_clicked(self, idx: int) -> None:
        if self._detail is not None:
            self.play_highest_requested.emit(self._detail, int(idx))

    def _on_download_auto(self) -> None:
        if self._detail is None:
            return
        self.download_auto_requested.emit(self._detail)
        mirrors = list(getattr(self._detail, "mirrors", ()) or ())
        if mirrors:
            m = mirrors[0]
            url = str(getattr(m, "url", "") or "").strip()
            code = str(getattr(m, "access_code", "") or "").strip()
            if url:
                self.download_requested.emit(url, code)

    def _on_download_mirror(self, mirror: Any) -> None:
        if self._detail is None:
            return
        self.download_mirror_requested.emit(self._detail, mirror)
        url = str(getattr(mirror, "url", "") or "").strip()
        code = str(getattr(mirror, "access_code", "") or "").strip()
        if url:
            self.download_requested.emit(url, code)

    def _on_audition(self) -> None:
        if self._detail is not None:
            self.audition_requested.emit(self._detail)

    def _copy_mirror(self, mirror: Any) -> None:
        url = str(getattr(mirror, "url", "") or "")
        code = str(getattr(mirror, "access_code", "") or "").strip()
        unzip = str(getattr(mirror, "unzip_password", "") or "").strip()
        parts = [url]
        if code:
            parts.append(f"提取码: {code}")
        if unzip:
            parts.append(f"解压密码: {unzip}")
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(" ".join(p for p in parts if p))
        self.set_status("已复制网盘镜像链接、提取码与解压密码到剪贴板", tone="accent")

    def _copy_source_url(self) -> None:
        if self._detail is None:
            return
        url = str(getattr(self._detail, "source_url", "") or "")
        if url:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(url)
            self.set_status("已复制专辑页面链接到剪贴板", tone="accent")

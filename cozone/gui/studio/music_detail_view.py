"""In-app Hi-Res album detail view."""
from __future__ import annotations

from typing import Any
import weakref

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .theme import mono_font, studio_theme
from .widgets import PillSegment, StatusBadge, StudioCard

CNHIFI_QUALITY_TIERS: tuple[tuple[str, str], ...] = (
    ("exhigh", "试听流畅"),
    ("lossless", "无损 FLAC"),
    ("hires", "母带原盘最高码流"),
)
_VALID_QUALITY_TIERS: frozenset[str] = frozenset(k for k, _ in CNHIFI_QUALITY_TIERS)

# Dark-scrim overlay pigments used exclusively over album artwork / dark vinyl discs.
_ART_SCRIM_PEARL = "#F4F4F6"
_ART_SCRIM_PLATINUM = "#D4D4D8"
_ART_SCRIM_MUTED = "#A1A1AA"
_ART_SCRIM_CHAMPAGNE = "#E7D8B9"


def _primary_fg() -> str:
    """Foreground color matching theme.py QPushButton[tier='primary'] across all 4 themes."""
    return "#09090b" if studio_theme.is_dark else "#ffffff"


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
        return QColor(_ART_SCRIM_CHAMPAGNE), QColor(24, 22, 18, 220)
    if any(tok in upper for tok in ("24BIT", "24 BIT", "96KHZ", "192KHZ", "HI-RES")):
        return QColor(_ART_SCRIM_PEARL), QColor(12, 12, 16, 220)
    return QColor(_ART_SCRIM_PLATINUM), QColor(14, 14, 18, 220)


class _AlbumCoverFrame(QWidget):
    """Crisp 220x220 Hi-Res album cover artwork widget with monochrome pearl disc & platinum badge."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(220, 220)
        self._pixmap: QPixmap | None = None
        self._title: str = ""
        self._artist: str = ""
        self._badge: str = ""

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
            grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
            grad.setColorAt(0.0, QColor("#1b1b20"))
            grad.setColorAt(0.55, QColor("#111115"))
            grad.setColorAt(1.0, QColor("#0a0a0d"))
            p.fillRect(rect, grad)

            # Monochrome pearl-platinum vinyl disc motif (zero cyan)
            cx, cy = rect.center().x(), rect.center().y() - 10
            p.setPen(QPen(QColor(244, 244, 246, 26), 1.0))
            p.setBrush(QColor("#0a0a0d"))
            p.drawEllipse(QPointF(cx, cy), 64, 64)
            p.setPen(QPen(QColor(212, 212, 216, 18), 1.0))
            p.setBrush(Qt.NoBrush)
            for r in (48, 36, 24):
                p.drawEllipse(QPointF(cx, cy), r, r)
            p.setPen(QPen(QColor(244, 244, 246, 130), 1.0))
            p.setBrush(QColor(_ART_SCRIM_PLATINUM))
            p.drawEllipse(QPointF(cx, cy), 10, 10)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#09090b"))
            p.drawEllipse(QPointF(cx, cy), 3.2, 3.2)

            p.setPen(QColor(_ART_SCRIM_PEARL))
            f = QFont(self.font())
            f.setPointSizeF(10.0)
            f.setBold(True)
            p.setFont(f)
            fm = p.fontMetrics()
            title_box = QRectF(14, rect.bottom() - 48, rect.width() - 28, 22)
            p.drawText(
                title_box,
                Qt.AlignCenter,
                fm.elidedText(self._title or "Hi-Res Master", Qt.ElideRight, int(title_box.width())),
            )
            p.setPen(QColor(_ART_SCRIM_MUTED))
            f2 = QFont(self.font())
            f2.setPointSizeF(8.5)
            p.setFont(f2)
            fm2 = p.fontMetrics()
            art_box = QRectF(14, rect.bottom() - 26, rect.width() - 28, 18)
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
            p.setPen(QPen(fg_col, 0.9))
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
        self._hovered = False
        self._pressed = False
        self._cursor: QPointF | None = None
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setFixedHeight(42)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 12, 4)
        lay.setSpacing(10)

        num_lbl = QLabel(number_label, self)
        num_lbl.setFont(mono_font(8.8, bold=True))
        num_lbl.setProperty("role", "subtle")
        num_lbl.setFixedWidth(28)
        lay.addWidget(num_lbl)

        title_lbl = QLabel(title, self)
        title_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay.addWidget(title_lbl, 1)

        self._spec_lbl: QLabel | None = None
        if spec:
            sp_lbl = QLabel(spec, self)
            sp_lbl.setFont(mono_font(7.8, bold=True))
            self._spec_lbl = sp_lbl
            lay.addWidget(sp_lbl)

        dur_lbl = QLabel(duration, self)
        dur_lbl.setFont(mono_font(8.5))
        dur_lbl.setProperty("role", "muted")
        dur_lbl.setFixedWidth(48)
        dur_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(dur_lbl)

        play_btn = QPushButton("播放", self)
        play_btn.setProperty("tier", "ghost")
        play_btn.setFixedHeight(26)
        play_btn.setCursor(Qt.PointingHandCursor)
        play_btn.clicked.connect(lambda: self.clicked.emit(self._index))
        lay.addWidget(play_btn)
        self.refresh_theme()

    def refresh_theme(self) -> None:
        if self._spec_lbl is not None:
            self._spec_lbl.setStyleSheet(
                f"color: {studio_theme.token('text')}; "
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
        self._quality_tier: str = "lossless"
        self._status_tone: str = "subtle"
        self._netdisk_auth_map: dict[str, bool] = {}
        self._track_rows: list[_TrackRowButton] = []
        self._mirror_cards: list[QWidget] = []
        self._mirror_style_refs: list[tuple[QFrame, QLabel | None, QLabel | None]] = []
        self._theme_unbind: Any = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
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
        top_bar.addWidget(self.breadcrumb_lbl)
        top_bar.addStretch(1)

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
        body_lay.setContentsMargins(0, 0, 4, 16)
        body_lay.setSpacing(12)

        # Hero Card
        hero_card = StudioCard(body, padding=(18, 16, 18, 16), spacing=12)
        hero_row = QHBoxLayout()
        hero_row.setSpacing(20)

        self.cover_frame = _AlbumCoverFrame(hero_card)
        hero_row.addWidget(self.cover_frame, 0, Qt.AlignTop)

        meta_col = QVBoxLayout()
        meta_col.setSpacing(8)

        badge_row = QHBoxLayout()
        badge_row.setSpacing(8)
        self.site_badge = StatusBadge("CNHiRes · 会员库", "muted", hero_card)
        self.spec_badge_widget = StatusBadge("FLAC 24bit/192kHz", "ok", hero_card)
        self.mirror_count_badge = StatusBadge("0 个原盘镜像", "muted", hero_card)
        badge_row.addWidget(self.site_badge)
        badge_row.addWidget(self.spec_badge_widget)
        badge_row.addWidget(self.mirror_count_badge)
        badge_row.addStretch(1)
        meta_col.addLayout(badge_row)

        self.title_lbl = QLabel("专辑名称", hero_card)
        tf = QFont(self.font())
        tf.setPointSizeF(17.5)
        tf.setBold(True)
        self.title_lbl.setFont(tf)
        self.title_lbl.setWordWrap(True)
        meta_col.addWidget(self.title_lbl)

        self.artist_lbl = QLabel("歌手 · 发行信息", hero_card)
        self.artist_lbl.setProperty("role", "muted")
        self.artist_lbl.setWordWrap(True)
        meta_col.addWidget(self.artist_lbl)

        # Audio Spec Telemetry Card
        self.telemetry_frame = QFrame(hero_card)
        tel_lay = QHBoxLayout(self.telemetry_frame)
        tel_lay.setContentsMargins(14, 10, 14, 10)
        tel_lay.setSpacing(18)
        self._telemetry_labels: dict[str, QLabel] = {}
        for key, caption in (
            ("format", "格式"),
            ("bit_depth", "位深"),
            ("sample_rate", "采样率"),
            ("bitrate", "码率"),
            ("source", "来源"),
        ):
            col = QVBoxLayout()
            col.setSpacing(2)
            cap = QLabel(caption, self.telemetry_frame)
            cap.setProperty("role", "subtle")
            cap.setStyleSheet("border: none; background: transparent;")
            val = QLabel("--", self.telemetry_frame)
            val.setFont(mono_font(9.5, bold=True))
            col.addWidget(cap)
            col.addWidget(val)
            tel_lay.addLayout(col)
            self._telemetry_labels[key] = val
        tel_lay.addStretch(1)
        meta_col.addWidget(self.telemetry_frame)

        # CNHiFi Quality Tier Selector
        q_row = QHBoxLayout()
        q_row.setSpacing(10)
        q_lbl = QLabel("音质档位", hero_card)
        q_lbl.setProperty("role", "muted")
        q_row.addWidget(q_lbl)
        self.quality_segment = PillSegment(list(CNHIFI_QUALITY_TIERS), hero_card)
        self.quality_segment.set_current(self._quality_tier, emit=False)
        self.quality_segment.changed.connect(self._on_quality_segment_changed)
        q_row.addWidget(self.quality_segment)
        q_row.addStretch(1)
        meta_col.addLayout(q_row)

        # Primary CTA Buttons
        cta_row = QHBoxLayout()
        cta_row.setSpacing(10)

        self.play_highest_btn = QPushButton("播放最高码率", hero_card)
        self.play_highest_btn.setProperty("tier", "primary")
        self.play_highest_btn.setIconSize(QSize(14, 14))
        self.play_highest_btn.setCursor(Qt.PointingHandCursor)
        self.play_highest_btn.setMinimumHeight(38)
        self.play_highest_btn.clicked.connect(self._on_play_highest)
        cta_row.addWidget(self.play_highest_btn)

        self.download_auto_btn = QPushButton("自动获取提取码并下载", hero_card)
        self.download_auto_btn.setProperty("pill", True)
        self.download_auto_btn.setCursor(Qt.PointingHandCursor)
        self.download_auto_btn.setMinimumHeight(38)
        self.download_auto_btn.clicked.connect(self._on_download_auto)
        cta_row.addWidget(self.download_auto_btn)

        self.audition_btn = QPushButton("站内试听", hero_card)
        self.audition_btn.setProperty("tier", "ghost")
        self.audition_btn.setCursor(Qt.PointingHandCursor)
        self.audition_btn.setMinimumHeight(38)
        self.audition_btn.clicked.connect(self._on_audition)
        cta_row.addWidget(self.audition_btn)
        cta_row.addStretch(1)
        meta_col.addLayout(cta_row)

        self.status_lbl = QLabel("", hero_card)
        self.status_lbl.setProperty("role", "subtle")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.hide()
        meta_col.addWidget(self.status_lbl)

        hero_row.addLayout(meta_col, 1)
        hero_card.body_layout().addLayout(hero_row)
        body_lay.addWidget(hero_card)

        # Lower two-column section: Tracklist + Netdisk Mirrors
        lower = QHBoxLayout()
        lower.setSpacing(12)

        # Left: Tracklist card
        tracks_card = StudioCard(body, padding=(14, 12, 14, 12), spacing=8)
        tr_head = QHBoxLayout()
        tr_title = QLabel("曲目", tracks_card)
        tr_title.setProperty("role", "section")
        tr_head.addWidget(tr_title)
        self.track_count_lbl = QLabel("0 首", tracks_card)
        self.track_count_lbl.setProperty("role", "subtle")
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
        self._apply_theme()
        self._bind_theme()

    def _bind_theme(self) -> None:
        if self._theme_unbind is not None:
            return
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._apply_theme()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        self._theme_unbind = _unbind
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def shutdown(self) -> None:
        unbind = getattr(self, "_theme_unbind", None)
        if callable(unbind):
            unbind()
        self._theme_unbind = None

    def _apply_status_theme(self) -> None:
        if self._status_tone == "accent":
            self.status_lbl.setStyleSheet(f"color: {studio_theme.token('text')};")
        elif self._status_tone == "err":
            self.status_lbl.setStyleSheet(f"color: {studio_theme.token('err')};")
        else:
            self.status_lbl.setStyleSheet("")
            self.status_lbl.setProperty("role", "subtle")

    def _apply_mirror_card_theme(
        self,
        card: QFrame,
        code_lbl: QLabel | None,
        unzip_lbl: QLabel | None,
    ) -> None:
        card.setStyleSheet(
            f"QFrame {{ background: {studio_theme.token('input')}; "
            f"border: 1px solid {studio_theme.token('border')}; border-radius: 10px; }}"
        )
        chip_qss = (
            f"border: none; background: {studio_theme.token('card2')}; "
            f"color: {studio_theme.token('text')}; padding: 2px 7px; border-radius: 5px;"
        )
        if code_lbl is not None:
            code_lbl.setStyleSheet(chip_qss)
        if unzip_lbl is not None:
            unzip_lbl.setStyleSheet(chip_qss)

    def _apply_theme(self, *_args) -> None:
        self.back_btn.setIcon(studio_theme.icon("chevron_left", "text", 14))
        self.play_highest_btn.setIcon(
            studio_theme.icon("play", size=14, color_override=_primary_fg())
        )
        self.telemetry_frame.setStyleSheet(
            f"QFrame {{ background: {studio_theme.token('input')}; "
            f"border: 1px solid {studio_theme.token('border')}; border-radius: 10px; }}"
        )
        val_qss = f"border: none; background: transparent; color: {studio_theme.token('text')};"
        for val_lbl in self._telemetry_labels.values():
            val_lbl.setStyleSheet(val_qss)
        self._apply_status_theme()
        for row in self._track_rows:
            try:
                row.refresh_theme()
            except RuntimeError:
                pass
        for card, c_lbl, u_lbl in self._mirror_style_refs:
            try:
                self._apply_mirror_card_theme(card, c_lbl, u_lbl)
            except RuntimeError:
                pass
        self.cover_frame.update()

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

    def _clear_layout(self, lay: QVBoxLayout) -> None:
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _rebuild_tracks(self, tracks: list[Any], default_spec: str) -> None:
        self._clear_layout(self._tracks_box)
        self._track_rows.clear()
        self.track_count_lbl.setText(f"{len(tracks)} 首")
        if not tracks:
            empty = QLabel("暂无曲目列表，可试播首曲。", self)
            empty.setProperty("role", "muted")
            empty.setWordWrap(True)
            self._tracks_box.addWidget(empty)
            return
        for idx, tr in enumerate(tracks):
            t_idx = int(getattr(tr, "index", idx + 1) or (idx + 1))
            t_title = str(getattr(tr, "title", "") or f"Track {t_idx:02d}")
            t_spec = str(getattr(tr, "spec", "") or default_spec or "")
            t_dur = _fmt_duration(getattr(tr, "duration_sec", 0))
            row = _TrackRowButton(idx, f"{t_idx:02d}", t_title, t_spec, t_dur, self)
            row.clicked.connect(self._on_track_clicked)
            self._tracks_box.addWidget(row)
            self._track_rows.append(row)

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

            self._apply_mirror_card_theme(card, c_lbl, u_lbl)
            self._mirror_style_refs.append((card, c_lbl, u_lbl))

            url_str = str(getattr(m, "url", "") or "")
            url_lbl = QLabel(card)
            url_lbl.setProperty("role", "subtle")
            url_lbl.setStyleSheet("border: none; background: transparent;")
            url_lbl.setMinimumWidth(0)
            url_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            url_lbl.setText(QFontMetrics(url_lbl.font()).elidedText(url_str, Qt.ElideMiddle, 280))
            url_lbl.setToolTip(url_str)
            cl.addWidget(url_lbl)

            btn_row1 = QHBoxLayout()
            btn_row1.setSpacing(6)
            play_btn = QPushButton("滚动防爆播放", card)
            if is_connected:
                play_btn.setProperty("tier", "primary")
            else:
                play_btn.setProperty("pill", True)
            play_btn.setFixedHeight(28)
            play_btn.setCursor(Qt.PointingHandCursor)
            play_btn.clicked.connect(lambda _c=False, mir=m: self._on_play_mirror(mir))
            btn_row1.addWidget(play_btn)

            if not is_connected and plat:
                login_nd_btn = QPushButton("登录此网盘", card)
                login_nd_btn.setProperty("tier", "primary")
                login_nd_btn.setFixedHeight(28)
                login_nd_btn.setCursor(Qt.PointingHandCursor)
                login_nd_btn.clicked.connect(lambda _c=False, pp=plat: self.open_accounts_requested.emit(pp))
                btn_row1.addWidget(login_nd_btn)

            dl_btn = QPushButton("取码下载", card)
            dl_btn.setProperty("pill", True)
            dl_btn.setFixedHeight(28)
            dl_btn.setCursor(Qt.PointingHandCursor)
            dl_btn.clicked.connect(lambda _c=False, mir=m: self._on_download_mirror(mir))

            cp_btn = QPushButton("复制链+码", card)
            cp_btn.setProperty("tier", "ghost")
            cp_btn.setFixedHeight(28)
            cp_btn.setCursor(Qt.PointingHandCursor)
            cp_btn.clicked.connect(lambda _c=False, mir=m: self._copy_mirror(mir))

            if not is_connected and plat:
                btn_row1.addStretch(1)
                cl.addLayout(btn_row1)
                btn_row2 = QHBoxLayout()
                btn_row2.setSpacing(6)
                btn_row2.addWidget(dl_btn)
                btn_row2.addWidget(cp_btn)
                btn_row2.addStretch(1)
                cl.addLayout(btn_row2)
            else:
                btn_row1.addWidget(dl_btn)
                btn_row1.addWidget(cp_btn)
                btn_row1.addStretch(1)
                cl.addLayout(btn_row1)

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

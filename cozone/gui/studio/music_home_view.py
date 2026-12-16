"""5-layer scrollable dynamic music home container with progressive hydration and HiFi showcase."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
from typing import Any

from PySide6.QtCore import QCoreApplication, QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtWidgets import (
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

from .motion import ShimmerSkeleton, attach_console_hover, lerp_color
from .music_detail_view import _safe_paint_console_hover
from .section_kit import build_thin_scrollbar_qss, is_qt_valid
from .theme import (
    DARK_THEMES,
    TOKENS,
    ensure_wcag_contrast,
    resolve_studio_theme,
    resolved_tokens,
    studio_icon,
    studio_pixmap,
    studio_theme,
)
from .widgets import _bind_theme_changed

HOME_SECTION_SPACING: int = 22
_NARROW_HEADER_BREAKPOINT: int = 860
_NARROW_CHARTS_BREAKPOINT: int = 720
_THREE_COL_BREAKPOINT: int = 960
_TWO_COL_BREAKPOINT: int = 620

__all__ = [
    "HOME_SECTION_SPACING",
    "HiFiShowcaseItem",
    "MusicDynamicHomeView",
]


@dataclass(frozen=True)
class HiFiShowcaseItem:
    """Normalized showcase entry rendered inside Layer 4 (HiFi & CNHiFi zone)."""

    card_id: str
    title: str
    subtitle: str = ""
    badge: str = "Hi-Res"
    spec_text: str = ""
    source: str = "cnhifi"
    cover_pixmap: QPixmap | None = None
    accent_seed: str = ""
    payload: Any = None


_DEFAULT_HIFI_SHOWCASE_CARDS: tuple[HiFiShowcaseItem, ...] = (
    HiFiShowcaseItem(
        card_id="hifi_symphony_master",
        title="古典交响母带试音辑",
        subtitle="高动态大编制交响与厅堂声场参考",
        badge="24bit / 192kHz",
        spec_text="FLAC · DR14",
        source="cnhifi",
        accent_seed="symphony-master-192k",
    ),
    HiFiShowcaseItem(
        card_id="hifi_vocal_reference",
        title="开放式耳机人声试音精选",
        subtitle="近场口型定位与乐器分离度检验",
        badge="DSD64",
        spec_text="SACD · 无损",
        source="cnhifi",
        accent_seed="vocal-reference-dsd",
    ),
    HiFiShowcaseItem(
        card_id="hifi_jazz_live_trio",
        title="爵士三重奏现场母带录",
        subtitle="低频弹性与铜管泛音细节回放",
        badge="24bit / 96kHz",
        spec_text="PCM · 母带",
        source="cnhifi",
        accent_seed="jazz-live-96k",
    ),
)


def _resolve_theme_state(theme_key: str | None = None) -> tuple[str, dict[str, str], bool]:
    """Resolve active theme name, semantic token dict, and dark-mode flag without hardcoded hex colors."""
    if theme_key is None or not str(theme_key).strip():
        name = studio_theme.name if studio_theme.name in TOKENS else "obsidian"
        accent = studio_theme.accent_key
    else:
        raw = str(theme_key).strip().lower()
        name = raw if raw in TOKENS else resolve_studio_theme(raw)
        accent = studio_theme.accent_key if name == studio_theme.name else "cobalt"
    tokens = resolved_tokens(name, accent)
    return name, tokens, name in DARK_THEMES


def _wcag_fg(fg: str, bg: str, *, min_ratio: float = 4.5) -> str:
    """Return a WCAG-verified foreground token string against ``bg``."""
    return str(ensure_wcag_contrast(fg, bg, min_ratio=min_ratio))


def _primary_button_palette(tokens: dict[str, str], is_dark: bool) -> tuple[str, str, str, str]:
    """Derive primary CTA (bg, fg, hover_bg, pressed_bg) purely from semantic tokens with >= 4.5:1 contrast."""
    bg = tokens["text"]
    fg_seed = tokens["bg"] if is_dark else tokens["card"]
    fg = _wcag_fg(fg_seed, bg, min_ratio=4.5)
    hover_col = lerp_color(QColor(bg), QColor(tokens["muted"]), 0.16 if is_dark else 0.14)
    pressed_col = lerp_color(QColor(bg), QColor(tokens["muted"]), 0.28 if is_dark else 0.24)
    return bg, fg, hover_col.name(), pressed_col.name()


def _normalize_showcase_card(raw: Any, index: int) -> tuple[HiFiShowcaseItem, Any]:
    """Normalize dict / dataclass / FreePlaylistCard entries into (HiFiShowcaseItem, signal_payload)."""
    if isinstance(raw, HiFiShowcaseItem):
        payload = raw.payload if raw.payload is not None else raw
        return raw, payload

    if isinstance(raw, Mapping):
        cid = str(raw.get("card_id") or raw.get("id") or f"hifi_card_{index}").strip()
        title = str(raw.get("title") or raw.get("name") or f"母带试音辑 {index + 1}").strip()
        subtitle = str(raw.get("subtitle") or raw.get("desc") or raw.get("artist") or "").strip()
        badge = str(raw.get("badge") or raw.get("quality") or raw.get("spec_badge") or "Hi-Res").strip()
        spec_text = str(raw.get("spec_text") or raw.get("spec") or raw.get("format") or "").strip()
        source = str(raw.get("source") or "cnhifi").strip()
        pm = raw.get("cover_pixmap") if isinstance(raw.get("cover_pixmap"), QPixmap) else None
        seed = str(raw.get("accent_seed") or cid or title)
        payload = raw.get("payload") if raw.get("payload") is not None else raw
        item = HiFiShowcaseItem(
            card_id=cid,
            title=title,
            subtitle=subtitle,
            badge=badge,
            spec_text=spec_text,
            source=source,
            cover_pixmap=pm,
            accent_seed=seed,
            payload=payload,
        )
        return item, payload

    cid = str(getattr(raw, "card_id", "") or getattr(raw, "id", "") or f"hifi_card_{index}").strip()
    title = str(getattr(raw, "title", "") or getattr(raw, "name", "") or f"母带试音辑 {index + 1}").strip()
    subtitle = str(getattr(raw, "subtitle", "") or getattr(raw, "desc", "") or "").strip()
    badge = str(getattr(raw, "badge", "") or getattr(raw, "spec_badge", "") or "Hi-Res").strip()
    spec_text = str(getattr(raw, "spec_text", "") or getattr(raw, "spec", "") or "").strip()
    source = str(getattr(raw, "source", "") or "cnhifi").strip()
    pm_raw = getattr(raw, "cover_pixmap", None)
    pm = pm_raw if isinstance(pm_raw, QPixmap) else None
    seed = str(getattr(raw, "accent_seed", "") or cid or title)
    payload_attr = getattr(raw, "payload", None)
    payload = payload_attr if payload_attr is not None else raw
    item = HiFiShowcaseItem(
        card_id=cid,
        title=title,
        subtitle=subtitle,
        badge=badge,
        spec_text=spec_text,
        source=source,
        cover_pixmap=pm,
        accent_seed=seed,
        payload=payload,
    )
    return item, payload


def _detach_child_safely(widget: QWidget | None, layout: QVBoxLayout | None) -> None:
    """Detach a previously mounted slot widget without triggering orphan top-level OS popup windows."""
    if not is_qt_valid(widget):
        return
    assert widget is not None
    if layout is not None and is_qt_valid(layout):
        try:
            layout.removeWidget(widget)
        except RuntimeError:
            pass
    show_req_type = int(getattr(QEvent.Type, "ShowWindowRequest", 73))
    try:
        widget.hide()
        QCoreApplication.removePostedEvents(widget, show_req_type)
        if widget.parentWidget() is not None:
            widget.setParent(None)
        QCoreApplication.removePostedEvents(widget, show_req_type)
    except RuntimeError:
        pass


class _LayerSlotHost(QWidget):
    """Zero-margin full-width slot host that collapses cleanly when empty and prevents orphan popups."""

    def __init__(self, object_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self._layout = lay
        self._widget: QWidget | None = None
        self.setVisible(False)

    @property
    def mounted_widget(self) -> QWidget | None:
        if self._widget is not None and not is_qt_valid(self._widget):
            self._widget = None
        return self._widget

    def set_widget(self, widget: QWidget | None) -> None:
        old = self.mounted_widget
        if widget is old:
            self.setVisible(widget is not None)
            return
        if old is not None:
            _detach_child_safely(old, self._layout)
        self._widget = None
        if widget is not None and is_qt_valid(widget):
            widget.setParent(self)
            widget.setMinimumWidth(0)
            self._layout.addWidget(widget)
            widget.show()
            self._widget = widget
            self.setVisible(True)
        else:
            self.setVisible(False)
        self.updateGeometry()


class _AcousticEmblemTile(QWidget):
    """52x52 rounded cover / acoustic vinyl emblem painted purely from theme tokens."""

    def __init__(
        self,
        seed: str,
        pixmap: QPixmap | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("musicHomeHiFiEmblem")
        self.setFixedSize(52, 52)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._seed = str(seed or "hifi")
        self._pixmap = pixmap if (isinstance(pixmap, QPixmap) and not pixmap.isNull()) else None
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark

    def set_theme_tokens(self, tokens: dict[str, str], is_dark: bool) -> None:
        self._tokens = dict(tokens)
        self._is_dark = bool(is_dark)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(0.5, 0.5, float(self.width()) - 1.0, float(self.height()) - 1.0)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 10.0, 10.0)
        p.setClipPath(clip)

        if self._pixmap is not None and not self._pixmap.isNull():
            scaled = self._pixmap.scaled(
                self.size(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            sx = max(0, (scaled.width() - self.width()) // 2)
            sy = max(0, (scaled.height() - self.height()) // 2)
            p.drawPixmap(0, 0, scaled, sx, sy, self.width(), self.height())
        else:
            digest = hashlib.sha1(self._seed.encode("utf-8")).digest()
            mix = 0.20 + (digest[0] / 255.0) * 0.28
            c_base = QColor(self._tokens["card"])
            c_hi = QColor(self._tokens["accent_bg"])
            c_acc = QColor(self._tokens["accent"])
            top_col = lerp_color(c_base, c_hi, 0.65)
            bot_col = lerp_color(c_hi, c_acc, mix * (0.32 if self._is_dark else 0.18))
            grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
            grad.setColorAt(0.0, top_col)
            grad.setColorAt(1.0, bot_col)
            p.fillRect(rect, grad)

            fg_hex = _wcag_fg(self._tokens["text"], bot_col.name(), min_ratio=4.5)
            fg_col = QColor(fg_hex)
            ring_col = QColor(fg_col)
            ring_col.setAlpha(46 if self._is_dark else 38)
            p.setPen(QPen(ring_col, 1.2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            cx, cy = rect.center().x(), rect.center().y()
            p.drawEllipse(QPointF(cx, cy), 17.5, 17.5)
            p.drawEllipse(QPointF(cx, cy), 11.5, 11.5)

            bar_col = QColor(fg_col)
            bar_col.setAlpha(218)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bar_col)
            heights = (
                8.0 + (digest[1] % 6),
                14.0 + (digest[2] % 8),
                20.0 + (digest[3] % 7),
                12.0 + (digest[4] % 9),
                9.0 + (digest[5] % 6),
            )
            bar_w = 3.0
            gap = 2.6
            total_w = len(heights) * bar_w + (len(heights) - 1) * gap
            start_x = cx - total_w * 0.5
            for idx, bh in enumerate(heights):
                bx = start_x + idx * (bar_w + gap)
                by = cy - bh * 0.5
                p.drawRoundedRect(QRectF(bx, by, bar_w, bh), 1.5, 1.5)

        p.setClipping(False)
        p.setPen(QPen(QColor(self._tokens["border_strong"]), 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 10.0, 10.0)
        p.end()


class _HiFiShowcaseCard(QFrame):
    """Clickable audiophile showcase card inside Layer 4."""

    clicked = Signal(object)

    def __init__(
        self,
        item: HiFiShowcaseItem,
        payload: Any,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("musicHomeHiFiCard")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self.setToolTip("查看试音专辑")
        self.setAccessibleName(f"试音推荐 {item.title}")

        self._item = item
        self._payload = payload
        self._pressed = False
        self._console_hover = attach_console_hover(self, radius=12.0)

        root = QHBoxLayout(self)
        root.setContentsMargins(12, 11, 12, 11)
        root.setSpacing(12)

        self._emblem = _AcousticEmblemTile(
            item.accent_seed or item.card_id,
            item.cover_pixmap,
            self,
        )
        root.addWidget(self._emblem, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(4)

        pills_row = QHBoxLayout()
        pills_row.setContentsMargins(0, 0, 0, 0)
        pills_row.setSpacing(6)

        self.badge_label = QLabel(item.badge or "Hi-Res", self)
        self.badge_label.setObjectName("musicHomeHiFiBadge")
        b_font = QFont(self.font())
        b_font.setPointSizeF(8.4)
        b_font.setWeight(QFont.Weight.DemiBold)
        self.badge_label.setFont(b_font)
        pills_row.addWidget(self.badge_label, 0, Qt.AlignmentFlag.AlignLeft)

        self.spec_label = QLabel(item.spec_text, self)
        self.spec_label.setObjectName("musicHomeHiFiSpec")
        s_font = QFont(self.font())
        s_font.setPointSizeF(8.2)
        self.spec_label.setFont(s_font)
        self.spec_label.setVisible(bool(item.spec_text))
        pills_row.addWidget(self.spec_label, 0, Qt.AlignmentFlag.AlignLeft)
        pills_row.addStretch(1)
        col.addLayout(pills_row)

        self.title_label = QLabel(item.title, self)
        self.title_label.setObjectName("musicHomeHiFiCardTitle")
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        t_font = QFont(self.font())
        t_font.setPointSizeF(10.2)
        t_font.setWeight(QFont.Weight.DemiBold)
        self.title_label.setFont(t_font)
        col.addWidget(self.title_label)

        self.subtitle_label = QLabel(item.subtitle, self)
        self.subtitle_label.setObjectName("musicHomeHiFiCardSub")
        self.subtitle_label.setMinimumWidth(0)
        self.subtitle_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        sub_font = QFont(self.font())
        sub_font.setPointSizeF(8.8)
        self.subtitle_label.setFont(sub_font)
        self.subtitle_label.setVisible(bool(item.subtitle))
        col.addWidget(self.subtitle_label)

        root.addLayout(col, 1)

        self._chevron = QLabel(self)
        self._chevron.setObjectName("musicHomeHiFiChevron")
        self._chevron.setFixedSize(16, 16)
        self._chevron.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        root.addWidget(self._chevron, 0, Qt.AlignmentFlag.AlignVCenter)

        self._sync_metrics()

    @property
    def item(self) -> HiFiShowcaseItem:
        return self._item

    @property
    def payload(self) -> Any:
        return self._payload

    def _sync_metrics(self) -> None:
        fm_b = QFontMetrics(self.badge_label.font())
        fm_t = QFontMetrics(self.title_label.font())
        fm_s = QFontMetrics(self.subtitle_label.font())
        self.badge_label.setMinimumHeight(max(20, fm_b.height() + 6))
        if self.spec_label.isVisible():
            self.spec_label.setMinimumHeight(max(20, fm_b.height() + 6))
        self.title_label.setFixedHeight(fm_t.lineSpacing() + 4)
        self.subtitle_label.setFixedHeight(fm_s.lineSpacing() + 4)
        min_h = max(
            78,
            24 + self.badge_label.minimumHeight() + self.title_label.height() + self.subtitle_label.height() + 10,
        )
        self.setMinimumHeight(min_h)
        self._update_elided_copy()

    def _update_elided_copy(self) -> None:
        raw_w = self.width()
        avail = max(96, raw_w - 108) if raw_w > 120 else 220
        fm_t = QFontMetrics(self.title_label.font())
        fm_s = QFontMetrics(self.subtitle_label.font())
        self.title_label.setText(fm_t.elidedText(self._item.title, Qt.TextElideMode.ElideRight, avail))
        if self._item.subtitle:
            self.subtitle_label.setText(fm_s.elidedText(self._item.subtitle, Qt.TextElideMode.ElideRight, avail))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._update_elided_copy()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_elided_copy()

    def apply_theme(self, tokens: dict[str, str], is_dark: bool) -> None:
        card_bg = tokens["card2"]
        hover_bg = tokens["hover"]
        pressed_bg = tokens["pressed"]
        border = tokens["border"]
        border_strong = tokens["border_strong"]
        title_fg = _wcag_fg(tokens["text"], card_bg, min_ratio=4.5)
        sub_fg = _wcag_fg(tokens["muted"], card_bg, min_ratio=4.5)
        badge_bg = tokens["accent_bg"]
        badge_fg = _wcag_fg(tokens["accent"], badge_bg, min_ratio=4.5)
        spec_bg = tokens["card"]
        spec_fg = _wcag_fg(tokens["muted"], spec_bg, min_ratio=4.5)

        self.setStyleSheet(
            f"QFrame#musicHomeHiFiCard {{"
            f"  background: {card_bg};"
            f"  border: 1px solid {border};"
            f"  border-radius: 12px;"
            f"}}"
            f"QFrame#musicHomeHiFiCard:hover {{"
            f"  background: {hover_bg};"
            f"  border-color: {border_strong};"
            f"}}"
            f"QFrame#musicHomeHiFiCard[pressed=\"true\"] {{"
            f"  background: {pressed_bg};"
            f"}}"
            f"QLabel#musicHomeHiFiBadge {{"
            f"  background: {badge_bg};"
            f"  color: {badge_fg};"
            f"  border: 1px solid {border_strong};"
            f"  border-radius: 9px;"
            f"  padding: 2px 8px;"
            f"}}"
            f"QLabel#musicHomeHiFiSpec {{"
            f"  background: {spec_bg};"
            f"  color: {spec_fg};"
            f"  border: 1px solid {border};"
            f"  border-radius: 9px;"
            f"  padding: 2px 7px;"
            f"}}"
            f"QLabel#musicHomeHiFiCardTitle {{"
            f"  color: {title_fg};"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QLabel#musicHomeHiFiCardSub {{"
            f"  color: {sub_fg};"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QLabel#musicHomeHiFiChevron {{"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
        )
        self._chevron.setPixmap(studio_pixmap("chevron_right", sub_fg, size=15))
        self._emblem.set_theme_tokens(tokens, is_dark)
        self._sync_metrics()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.setProperty("pressed", True)
            self.style().unpolish(self)
            self.style().polish(self)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        was_pressed = self._pressed
        self._pressed = False
        self.setProperty("pressed", False)
        self.style().unpolish(self)
        self.style().polish(self)
        if was_pressed and event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit(self._payload)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit(self._payload)
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        ch = self._console_hover
        if ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused):
            p = QPainter(self)
            _safe_paint_console_hover(
                p,
                QRectF(0.0, 0.0, float(self.width()), float(self.height())),
                ch.hover_t,
                ch.cursor_pos,
                pressed=ch.pressed,
                focused=ch.focused,
                radius=12.0,
            )
            p.end()


class _HiFiShowcaseSection(QFrame):
    """Layer 4 built-in HiFi master & CNHiFi audition showcase banner + responsive cards or custom slot."""

    open_hifi_console_requested = Signal()
    open_cnhifi_requested = Signal()
    showcase_card_clicked = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("musicHomeHiFiSection")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark
        self._cards_data: list[tuple[HiFiShowcaseItem, Any]] = [
            (item, item) for item in _DEFAULT_HIFI_SHOWCASE_CARDS
        ]
        self._card_widgets: list[_HiFiShowcaseCard] = []
        self._grid_cols: int = 3

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 18)
        outer.setSpacing(14)

        self._header_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._header_layout.setContentsMargins(0, 0, 0, 0)
        self._header_layout.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(5)

        eyebrow_row = QHBoxLayout()
        eyebrow_row.setContentsMargins(0, 0, 0, 0)
        eyebrow_row.setSpacing(8)
        self.eyebrow_label = QLabel("Hi-Res · DSD · 臻品母带", self)
        self.eyebrow_label.setObjectName("musicHomeHiFiEyebrow")
        ey_font = QFont(self.font())
        ey_font.setPointSizeF(8.4)
        ey_font.setWeight(QFont.Weight.DemiBold)
        self.eyebrow_label.setFont(ey_font)
        eyebrow_row.addWidget(self.eyebrow_label, 0, Qt.AlignmentFlag.AlignLeft)
        eyebrow_row.addStretch(1)
        text_col.addLayout(eyebrow_row)

        self.title_label = QLabel("HiFi 臻品母带 · CNHiFi 试音甄选", self)
        self.title_label.setObjectName("musicHomeHiFiTitle")
        self.title_label.setMinimumWidth(0)
        self.title_label.setWordWrap(True)
        title_font = QFont(self.font())
        title_font.setPointSizeF(13.2)
        title_font.setWeight(QFont.Weight.Bold)
        self.title_label.setFont(title_font)
        text_col.addWidget(self.title_label)

        self.status_summary_label = QLabel(
            "WASAPI 独占通道就绪 · 支持 24bit/192kHz 与 DSD 母带回放",
            self,
        )
        self.status_summary_label.setObjectName("musicHomeHiFiSummary")
        self.status_summary_label.setMinimumWidth(0)
        self.status_summary_label.setWordWrap(True)
        sum_font = QFont(self.font())
        sum_font.setPointSizeF(9.2)
        self.status_summary_label.setFont(sum_font)
        text_col.addWidget(self.status_summary_label)

        self._header_layout.addLayout(text_col, 1)

        actions_wrap = QWidget(self)
        actions_wrap.setObjectName("musicHomeHiFiActions")
        actions_wrap.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        actions_row = QHBoxLayout(actions_wrap)
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(10)

        self.hifi_console_btn = QPushButton("打开 HiFi 声学控制台", actions_wrap)
        self.hifi_console_btn.setObjectName("musicHomeOpenHiFiBtn")
        self.hifi_console_btn.setProperty("tier", "primary")
        self.hifi_console_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.hifi_console_btn.setToolTip("打开 HiFi 声学控制台")
        self.hifi_console_btn.setIconSize(QSize(15, 15))
        self.hifi_console_btn.clicked.connect(self.open_hifi_console_requested.emit)
        actions_row.addWidget(self.hifi_console_btn)

        self.cnhifi_btn = QPushButton("进入 CNHiFi 母带库", actions_wrap)
        self.cnhifi_btn.setObjectName("musicHomeOpenCnHifiBtn")
        self.cnhifi_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cnhifi_btn.setToolTip("进入 CNHiFi 母带库")
        self.cnhifi_btn.setIconSize(QSize(15, 15))
        self.cnhifi_btn.clicked.connect(self.open_cnhifi_requested.emit)
        actions_row.addWidget(self.cnhifi_btn)

        self._header_layout.addWidget(actions_wrap, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(self._header_layout)

        self._cards_host = QWidget(self)
        self._cards_host.setObjectName("musicHomeHiFiCardsHost")
        self._cards_host.setMinimumWidth(0)
        self._cards_layout = QGridLayout(self._cards_host)
        self._cards_layout.setContentsMargins(0, 0, 0, 0)
        self._cards_layout.setHorizontalSpacing(12)
        self._cards_layout.setVerticalSpacing(12)
        outer.addWidget(self._cards_host)

        self._custom_slot = _LayerSlotHost("musicHomeHiFiCustomSlot", self)
        outer.addWidget(self._custom_slot)

        self._rebuild_cards()

    @property
    def showcase_cards(self) -> list[_HiFiShowcaseCard]:
        return list(self._card_widgets)

    @property
    def custom_widget(self) -> QWidget | None:
        return self._custom_slot.mounted_widget

    def set_status_summary(self, text: str) -> None:
        clean = str(text or "").strip()
        if not clean:
            clean = "WASAPI 独占通道就绪 · 支持 24bit/192kHz 与 DSD 母带回放"
        self.status_summary_label.setText(clean)

    def set_custom_widget(self, widget: QWidget | None) -> None:
        self._custom_slot.set_widget(widget)
        use_custom = self._custom_slot.mounted_widget is not None
        self._cards_host.setVisible((not use_custom) and bool(self._card_widgets))

    def set_showcase_cards(self, cards: Sequence[Any]) -> None:
        normalized: list[tuple[HiFiShowcaseItem, Any]] = [
            _normalize_showcase_card(raw, idx) for idx, raw in enumerate(cards or ())
        ]
        self._cards_data = normalized
        self._rebuild_cards()

    def _columns_for_width(self, width: int) -> int:
        if width >= _THREE_COL_BREAKPOINT:
            return 3
        if width >= _TWO_COL_BREAKPOINT:
            return 2
        return 1

    def _clear_card_widgets(self) -> None:
        while self._cards_layout.count() > 0:
            item = self._cards_layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None and is_qt_valid(w):
                _detach_child_safely(w, None)
                w.deleteLater()
        self._card_widgets.clear()

    def _place_cards_in_grid(self, cols: int) -> None:
        cols = max(1, min(3, int(cols)))
        self._grid_cols = cols
        for idx in range(3):
            self._cards_layout.setColumnStretch(idx, 1 if idx < cols else 0)
        for idx, card in enumerate(self._card_widgets):
            self._cards_layout.removeWidget(card)
            self._cards_layout.addWidget(card, idx // cols, idx % cols)

    def _rebuild_cards(self) -> None:
        self._clear_card_widgets()
        cols = self._columns_for_width(self.width() or 1120)
        self._grid_cols = cols
        for idx, (item, payload) in enumerate(self._cards_data):
            card = _HiFiShowcaseCard(item, payload, self._cards_host)
            card.apply_theme(self._tokens, self._is_dark)
            card.clicked.connect(self.showcase_card_clicked.emit)
            self._card_widgets.append(card)
            self._cards_layout.addWidget(card, idx // cols, idx % cols)
        for col in range(3):
            self._cards_layout.setColumnStretch(col, 1 if col < cols else 0)
        use_custom = self._custom_slot.mounted_widget is not None
        self._cards_host.setVisible((not use_custom) and bool(self._card_widgets))

    def update_responsive_width(self, available_width: int) -> None:
        want_dir = (
            QBoxLayout.Direction.TopToBottom
            if available_width < _NARROW_HEADER_BREAKPOINT
            else QBoxLayout.Direction.LeftToRight
        )
        if self._header_layout.direction() != want_dir:
            self._header_layout.setDirection(want_dir)
        cols = self._columns_for_width(available_width)
        if cols != self._grid_cols and self._card_widgets:
            self._place_cards_in_grid(cols)

    def apply_theme(self, tokens: dict[str, str], is_dark: bool) -> None:
        self._tokens = dict(tokens)
        self._is_dark = bool(is_dark)

        sec_bg = tokens["card"]
        border = tokens["border"]
        border_strong = tokens["border_strong"]
        title_fg = _wcag_fg(tokens["text"], sec_bg, min_ratio=4.5)
        summary_fg = _wcag_fg(tokens["muted"], sec_bg, min_ratio=4.5)
        eyebrow_bg = tokens["accent_bg"]
        eyebrow_fg = _wcag_fg(tokens["accent"], eyebrow_bg, min_ratio=4.5)

        pri_bg, pri_fg, pri_hover, pri_pressed = _primary_button_palette(tokens, is_dark)
        sec_btn_bg = tokens["card2"]
        sec_btn_hover = tokens["hover"]
        sec_btn_pressed = tokens["pressed"]
        sec_btn_fg = _wcag_fg(tokens["text"], sec_btn_bg, min_ratio=4.5)

        self.setStyleSheet(
            f"QFrame#musicHomeHiFiSection {{"
            f"  background: {sec_bg};"
            f"  border: 1px solid {border};"
            f"  border-radius: 14px;"
            f"}}"
            f"QWidget#musicHomeHiFiActions, QWidget#musicHomeHiFiCardsHost {{"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QLabel#musicHomeHiFiEyebrow {{"
            f"  background: {eyebrow_bg};"
            f"  color: {eyebrow_fg};"
            f"  border: 1px solid {border_strong};"
            f"  border-radius: 10px;"
            f"  padding: 2px 10px;"
            f"}}"
            f"QLabel#musicHomeHiFiTitle {{"
            f"  color: {title_fg};"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QLabel#musicHomeHiFiSummary {{"
            f"  color: {summary_fg};"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QPushButton#musicHomeOpenHiFiBtn {{"
            f"  background: {pri_bg};"
            f"  color: {pri_fg};"
            f"  border: 1px solid {pri_bg};"
            f"  border-radius: 9px;"
            f"  padding: 7px 14px;"
            f"  font-weight: 600;"
            f"}}"
            f"QPushButton#musicHomeOpenHiFiBtn:hover {{"
            f"  background: {pri_hover};"
            f"  border-color: {pri_hover};"
            f"}}"
            f"QPushButton#musicHomeOpenHiFiBtn:pressed {{"
            f"  background: {pri_pressed};"
            f"  border-color: {pri_pressed};"
            f"}}"
            f"QPushButton#musicHomeOpenCnHifiBtn {{"
            f"  background: {sec_btn_bg};"
            f"  color: {sec_btn_fg};"
            f"  border: 1px solid {border_strong};"
            f"  border-radius: 9px;"
            f"  padding: 7px 14px;"
            f"  font-weight: 600;"
            f"}}"
            f"QPushButton#musicHomeOpenCnHifiBtn:hover {{"
            f"  background: {sec_btn_hover};"
            f"}}"
            f"QPushButton#musicHomeOpenCnHifiBtn:pressed {{"
            f"  background: {sec_btn_pressed};"
            f"}}"
        )

        self.hifi_console_btn.setIcon(studio_icon("sliders", pri_fg, size=15))
        self.cnhifi_btn.setIcon(studio_icon("disc", sec_btn_fg, size=15))

        fm_btn = QFontMetrics(self.hifi_console_btn.font())
        btn_min_h = max(34, fm_btn.height() + 14)
        self.hifi_console_btn.setMinimumHeight(btn_min_h)
        self.cnhifi_btn.setMinimumHeight(btn_min_h)
        fm_ey = QFontMetrics(self.eyebrow_label.font())
        self.eyebrow_label.setMinimumHeight(max(22, fm_ey.height() + 6))

        for card in self._card_widgets:
            if is_qt_valid(card):
                card.apply_theme(tokens, is_dark)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        w = float(self.width())
        h = float(self.height())
        if w < 60.0 or h < 40.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        acc = QColor(self._tokens["accent"])
        top_line = QLinearGradient(20.0, 0.0, w - 20.0, 0.0)
        edge = QColor(acc)
        edge.setAlpha(0)
        peak = QColor(acc)
        peak.setAlpha(58 if self._is_dark else 36)
        top_line.setColorAt(0.0, edge)
        top_line.setColorAt(0.5, peak)
        top_line.setColorAt(1.0, edge)
        p.setPen(QPen(top_line, 1.2))
        p.drawLine(QPointF(16.0, 1.0), QPointF(w - 16.0, 1.0))
        p.end()


class _ChartsSectionHeader(QFrame):
    """Layer 5 dynamic title + active genre filter indicator & clear-filter pill."""

    clear_genre_filter_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("musicHomeChartsHeader")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._base_title: str = "巅峰榜单 · 精选歌单"
        self._base_subtitle: str = "多源热榜与无损精选歌单聚合"
        self._active_genre_label: str = ""

        self._layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._layout.setContentsMargins(2, 0, 2, 0)
        self._layout.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(3)

        self.charts_title_label = QLabel(self._base_title, self)
        self.charts_title_label.setObjectName("musicHomeChartsTitle")
        self.charts_title_label.setMinimumWidth(0)
        self.charts_title_label.setWordWrap(True)
        t_font = QFont(self.font())
        t_font.setPointSizeF(13.2)
        t_font.setWeight(QFont.Weight.Bold)
        self.charts_title_label.setFont(t_font)
        text_col.addWidget(self.charts_title_label)

        self.charts_subtitle_label = QLabel(self._base_subtitle, self)
        self.charts_subtitle_label.setObjectName("musicHomeChartsSubtitle")
        self.charts_subtitle_label.setMinimumWidth(0)
        self.charts_subtitle_label.setWordWrap(True)
        s_font = QFont(self.font())
        s_font.setPointSizeF(9.0)
        self.charts_subtitle_label.setFont(s_font)
        text_col.addWidget(self.charts_subtitle_label)

        self._layout.addLayout(text_col, 1)

        self.genre_filter_bar = QWidget(self)
        self.genre_filter_bar.setObjectName("musicHomeGenreFilterBar")
        self.genre_filter_bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        fb_lay = QHBoxLayout(self.genre_filter_bar)
        fb_lay.setContentsMargins(0, 0, 0, 0)
        fb_lay.setSpacing(8)

        self.active_genre_pill = QLabel("", self.genre_filter_bar)
        self.active_genre_pill.setObjectName("musicHomeActiveGenrePill")
        p_font = QFont(self.font())
        p_font.setPointSizeF(8.8)
        p_font.setWeight(QFont.Weight.DemiBold)
        self.active_genre_pill.setFont(p_font)
        fb_lay.addWidget(self.active_genre_pill)

        self.clear_filter_btn = QPushButton("清除筛选", self.genre_filter_bar)
        self.clear_filter_btn.setObjectName("musicHomeClearFilterBtn")
        self.clear_filter_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_filter_btn.setToolTip("清除曲风筛选")
        self.clear_filter_btn.setIconSize(QSize(13, 13))
        self.clear_filter_btn.clicked.connect(self.clear_genre_filter_requested.emit)
        fb_lay.addWidget(self.clear_filter_btn)

        self.genre_filter_bar.setVisible(False)
        self._layout.addWidget(self.genre_filter_bar, 0, Qt.AlignmentFlag.AlignVCenter)

    @property
    def active_genre_label(self) -> str:
        return self._active_genre_label

    def set_titles(self, title: str, subtitle: str = "") -> None:
        clean_title = str(title or "").strip() or "巅峰榜单 · 精选歌单"
        self._base_title = clean_title
        if subtitle is not None and str(subtitle).strip():
            self._base_subtitle = str(subtitle).strip()
        self._sync_copy()

    def set_active_genre(self, genre_label: str) -> None:
        self._active_genre_label = str(genre_label or "").strip()
        self._sync_copy()

    def _sync_copy(self) -> None:
        if self._active_genre_label:
            self.charts_title_label.setText(f"{self._active_genre_label} · 精选榜单与歌单")
            self.charts_subtitle_label.setText(f"已按曲风筛选「{self._active_genre_label}」相关榜单与无损歌单")
            self.active_genre_pill.setText(f"曲风：{self._active_genre_label}")
            self.genre_filter_bar.setVisible(True)
        else:
            self.charts_title_label.setText(self._base_title)
            self.charts_subtitle_label.setText(self._base_subtitle)
            self.active_genre_pill.setText("")
            self.genre_filter_bar.setVisible(False)

    def update_responsive_width(self, available_width: int) -> None:
        want_dir = (
            QBoxLayout.Direction.TopToBottom
            if available_width < _NARROW_CHARTS_BREAKPOINT
            else QBoxLayout.Direction.LeftToRight
        )
        if self._layout.direction() != want_dir:
            self._layout.setDirection(want_dir)

    def apply_theme(self, tokens: dict[str, str], _is_dark: bool) -> None:
        bg = tokens["bg"]
        title_fg = _wcag_fg(tokens["text"], bg, min_ratio=4.5)
        sub_fg = _wcag_fg(tokens["muted"], bg, min_ratio=4.5)
        pill_bg = tokens["accent_bg"]
        pill_fg = _wcag_fg(tokens["accent"], pill_bg, min_ratio=4.5)
        btn_bg = tokens["card2"]
        btn_hover = tokens["hover"]
        btn_pressed = tokens["pressed"]
        btn_fg = _wcag_fg(tokens["text"], btn_bg, min_ratio=4.5)
        border = tokens["border_strong"]

        self.setStyleSheet(
            f"QFrame#musicHomeChartsHeader, QWidget#musicHomeGenreFilterBar {{"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QLabel#musicHomeChartsTitle {{"
            f"  color: {title_fg};"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QLabel#musicHomeChartsSubtitle {{"
            f"  color: {sub_fg};"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QLabel#musicHomeActiveGenrePill {{"
            f"  background: {pill_bg};"
            f"  color: {pill_fg};"
            f"  border: 1px solid {border};"
            f"  border-radius: 13px;"
            f"  padding: 4px 12px;"
            f"}}"
            f"QPushButton#musicHomeClearFilterBtn {{"
            f"  background: {btn_bg};"
            f"  color: {btn_fg};"
            f"  border: 1px solid {border};"
            f"  border-radius: 13px;"
            f"  padding: 4px 12px;"
            f"  font-weight: 600;"
            f"}}"
            f"QPushButton#musicHomeClearFilterBtn:hover {{"
            f"  background: {btn_hover};"
            f"}}"
            f"QPushButton#musicHomeClearFilterBtn:pressed {{"
            f"  background: {btn_pressed};"
            f"}}"
        )
        self.clear_filter_btn.setIcon(studio_icon("x", btn_fg, size=13))
        fm_p = QFontMetrics(self.active_genre_pill.font())
        pill_h = max(28, fm_p.height() + 10)
        self.active_genre_pill.setMinimumHeight(pill_h)
        self.clear_filter_btn.setMinimumHeight(pill_h)


class _HomeHydrationSkeleton(QFrame):
    """Non-blocking ShimmerSkeleton hydration band with zero idle CPU when hidden."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("musicHomeSkeletonBand")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        self.status_label = QLabel("正在载入首页推荐与无损榜单…", self)
        self.status_label.setObjectName("musicHomeLoadingLabel")
        st_font = QFont(self.font())
        st_font.setPointSizeF(9.0)
        st_font.setWeight(QFont.Weight.Medium)
        self.status_label.setFont(st_font)
        status_row.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignLeft)
        status_row.addStretch(1)
        lay.addLayout(status_row)

        hero_skel = ShimmerSkeleton(self, rows=1, card_height=156)
        hero_skel.setObjectName("musicHomeHeroSkeleton")
        shelf_skel = ShimmerSkeleton(self, rows=2, card_height=68)
        shelf_skel.setObjectName("musicHomeShelfSkeleton")
        charts_skel = ShimmerSkeleton(self, rows=2, card_height=76)
        charts_skel.setObjectName("musicHomeChartsSkeleton")

        self.skeletons: list[ShimmerSkeleton] = [hero_skel, shelf_skel, charts_skel]
        for sk in self.skeletons:
            sk.setMinimumWidth(0)
            sk.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            lay.addWidget(sk)

    def apply_theme(self, tokens: dict[str, str], _is_dark: bool) -> None:
        pill_bg = tokens["card"]
        border = tokens["border"]
        fg = _wcag_fg(tokens["muted"], pill_bg, min_ratio=4.5)
        self.setStyleSheet(
            f"QFrame#musicHomeSkeletonBand {{"
            f"  background: transparent;"
            f"  border: none;"
            f"}}"
            f"QLabel#musicHomeLoadingLabel {{"
            f"  background: {pill_bg};"
            f"  color: {fg};"
            f"  border: 1px solid {border};"
            f"  border-radius: 12px;"
            f"  padding: 5px 12px;"
            f"}}"
        )
        fm = QFontMetrics(self.status_label.font())
        self.status_label.setMinimumHeight(max(26, fm.height() + 10))
        for sk in self.skeletons:
            if is_qt_valid(sk):
                sk.update()

    def shutdown(self) -> None:
        for sk in self.skeletons:
            if is_qt_valid(sk):
                try:
                    sk.shutdown()
                except Exception:
                    pass


class MusicDynamicHomeView(QWidget):
    """5-layer dynamic scrollable music discovery home container.

    Layers (stacked with 22px vertical rhythm):
      1. Hero Banner Stage Slot (``set_hero_widget``)
      2. 「猜你喜欢」 Smart Shelf Slot (``set_for_you_widget``)
      3. 6 大谱系 · 24 全曲风矩阵 Slot (``set_genre_widget``)
      4. HiFi 臻品母带 & CNHiFi 试音甄选专区 (built-in banner + cards or ``set_hifi_showcase_widget``)
      5. 巅峰榜单 & 精选歌单矩阵 Slot (dynamic header + genre filter pill + ``set_charts_widget``)
    """

    open_hifi_console_requested = Signal()
    open_cnhifi_requested = Signal()
    clear_genre_filter_requested = Signal()
    showcase_card_clicked = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("musicDynamicHomeView")
        self.setAccessibleName("音乐发现首页")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._loading: bool = False
        self._theme_name: str = studio_theme.name
        self._tokens: dict[str, str] = resolved_tokens(studio_theme.name, studio_theme.accent_key)
        self._is_dark: bool = studio_theme.is_dark

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setObjectName("musicHomeScrollArea")
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll_area.viewport().setObjectName("musicHomeScrollViewport")
        self.scroll_area.viewport().installEventFilter(self)
        root.addWidget(self.scroll_area, 1)

        self._scroll_content = QWidget(self.scroll_area)
        self._scroll_content.setObjectName("musicHomeScrollContent")
        self._scroll_content.setMinimumWidth(0)
        self._scroll_content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._content_layout = QVBoxLayout(self._scroll_content)
        self._content_layout.setContentsMargins(20, 18, 20, 28)
        self._content_layout.setSpacing(HOME_SECTION_SPACING)

        self._skeleton_band = _HomeHydrationSkeleton(self._scroll_content)
        self._skeleton_band.setVisible(False)
        self._content_layout.addWidget(self._skeleton_band)

        self._layers_host = QWidget(self._scroll_content)
        self._layers_host.setObjectName("musicHomeLayersHost")
        self._layers_host.setMinimumWidth(0)
        self._layers_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._layers_layout = QVBoxLayout(self._layers_host)
        self._layers_layout.setContentsMargins(0, 0, 0, 0)
        self._layers_layout.setSpacing(HOME_SECTION_SPACING)

        # Layer 1 — Hero Banner Stage Slot
        self._hero_slot = _LayerSlotHost("musicHomeHeroSlot", self._layers_host)
        self._layers_layout.addWidget(self._hero_slot)

        # Layer 2 — 「猜你喜欢」 Smart Shelf Slot
        self._for_you_slot = _LayerSlotHost("musicHomeForYouSlot", self._layers_host)
        self._layers_layout.addWidget(self._for_you_slot)

        # Layer 3 — 6 大谱系 · 24 全曲风矩阵 Slot
        self._genre_slot = _LayerSlotHost("musicHomeGenreSlot", self._layers_host)
        self._layers_layout.addWidget(self._genre_slot)

        # Layer 4 — HiFi 臻品母带 & CNHiFi 试音甄选专区
        self._hifi_section = _HiFiShowcaseSection(self._layers_host)
        self._hifi_section.open_hifi_console_requested.connect(self.open_hifi_console_requested.emit)
        self._hifi_section.open_cnhifi_requested.connect(self.open_cnhifi_requested.emit)
        self._hifi_section.showcase_card_clicked.connect(self.showcase_card_clicked.emit)
        self._layers_layout.addWidget(self._hifi_section)

        # Layer 5 — 巅峰榜单 & 精选歌单矩阵 Slot
        self._charts_section = QFrame(self._layers_host)
        self._charts_section.setObjectName("musicHomeChartsSection")
        self._charts_section.setFrameShape(QFrame.Shape.NoFrame)
        self._charts_section.setMinimumWidth(0)
        self._charts_section.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        charts_lay = QVBoxLayout(self._charts_section)
        charts_lay.setContentsMargins(0, 0, 0, 0)
        charts_lay.setSpacing(12)

        self._charts_header = _ChartsSectionHeader(self._charts_section)
        self._charts_header.clear_genre_filter_requested.connect(self.clear_genre_filter_requested.emit)
        charts_lay.addWidget(self._charts_header)

        self._charts_slot = _LayerSlotHost("musicHomeChartsSlot", self._charts_section)
        charts_lay.addWidget(self._charts_slot)

        self._layers_layout.addWidget(self._charts_section)
        self._layers_layout.addStretch(1)

        self._content_layout.addWidget(self._layers_host, 1)
        self.scroll_area.setWidget(self._scroll_content)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._sync_responsive_layout()

    # ------------------------------------------------------------------
    # Read-only properties for integration & inspection
    # ------------------------------------------------------------------
    @property
    def hero_widget(self) -> QWidget | None:
        return self._hero_slot.mounted_widget

    @property
    def for_you_widget(self) -> QWidget | None:
        return self._for_you_slot.mounted_widget

    @property
    def genre_widget(self) -> QWidget | None:
        return self._genre_slot.mounted_widget

    @property
    def hifi_showcase_widget(self) -> QWidget | None:
        return self._hifi_section.custom_widget

    @property
    def charts_widget(self) -> QWidget | None:
        return self._charts_slot.mounted_widget

    @property
    def hifi_section(self) -> _HiFiShowcaseSection:
        return self._hifi_section

    @property
    def charts_header(self) -> _ChartsSectionHeader:
        return self._charts_header

    @property
    def skeleton_band(self) -> _HomeHydrationSkeleton:
        return self._skeleton_band

    @property
    def active_genre_label(self) -> str:
        return self._charts_header.active_genre_label

    def is_loading(self) -> bool:
        return bool(self._loading)

    def section_spacing(self) -> int:
        return int(self._layers_layout.spacing())

    # ------------------------------------------------------------------
    # Public Slot Mount API
    # ------------------------------------------------------------------
    def set_hero_widget(self, widget: QWidget | None) -> None:
        """Mount or replace Layer 1 (Hero Banner Carousel) at full content width."""
        self._hero_slot.set_widget(widget)

    def set_for_you_widget(self, widget: QWidget | None) -> None:
        """Mount or replace Layer 2 (「猜你喜欢」 Smart Shelf) at full content width."""
        self._for_you_slot.set_widget(widget)

    def set_genre_widget(self, widget: QWidget | None) -> None:
        """Mount or replace Layer 3 (6 大谱系 · 24 全曲风矩阵) at full content width."""
        self._genre_slot.set_widget(widget)

    def set_hifi_showcase_widget(self, widget: QWidget | None) -> None:
        """Mount a custom showcase body widget in Layer 4, or pass None to restore built-in showcase cards."""
        self._hifi_section.set_custom_widget(widget)

    def set_charts_widget(self, widget: QWidget | None) -> None:
        """Mount or replace Layer 5 (巅峰榜单 & 精选歌单矩阵) beneath the dynamic charts header."""
        self._charts_slot.set_widget(widget)

    # ------------------------------------------------------------------
    # Public HiFi Showcase, Filter Banner, Hydration & Scroll Controls
    # ------------------------------------------------------------------
    def set_hifi_showcase_cards(self, cards: Sequence[Any]) -> None:
        """Update the built-in HiFi & CNHiFi showcase cards in Layer 4."""
        self._hifi_section.set_showcase_cards(cards)
        self._sync_responsive_layout()

    def set_hifi_status_summary(self, text: str) -> None:
        """Update the live HiFi acoustic path summary shown in Layer 4."""
        self._hifi_section.set_status_summary(text)

    def set_active_genre_banner(self, genre_label: str) -> None:
        """Show or clear the active genre filter indicator & clear-filter pill in Layer 5."""
        self._charts_header.set_active_genre(genre_label)

    def set_charts_title(self, title: str, subtitle: str = "") -> None:
        """Customize the Layer 5 default section title and subtitle."""
        self._charts_header.set_titles(title, subtitle)

    def set_loading(self, loading: bool) -> None:
        """Toggle non-blocking ShimmerSkeleton hydration band without freezing mounted widgets."""
        want = bool(loading)
        self._loading = want
        self._skeleton_band.setVisible(want)
        self._layers_host.setVisible(not want)
        if not want:
            self._sync_responsive_layout()

    def scroll_to_top(self) -> None:
        """Reset vertical scroll position cleanly back to the top of the dynamic home."""
        sb = self.scroll_area.verticalScrollBar()
        if sb is not None:
            sb.setValue(0)

    def apply_theme(self, theme_key: str | None = None) -> None:
        """Apply token-driven, WCAG >= 4.5:1 styling for obsidian/midnight/alabaster/paper."""
        name, tokens, is_dark = _resolve_theme_state(theme_key)
        self._theme_name = name
        self._tokens = tokens
        self._is_dark = is_dark

        bg = tokens["bg"]
        fg = _wcag_fg(tokens["text"], bg, min_ratio=4.5)
        scrollbar_qss = build_thin_scrollbar_qss(tokens, thickness=6, scope="QScrollArea#musicHomeScrollArea")

        self.setStyleSheet(
            f"QWidget#musicDynamicHomeView {{"
            f"  background: {bg};"
            f"  color: {fg};"
            f"}}"
            f"QScrollArea#musicHomeScrollArea {{"
            f"  background: {bg};"
            f"  border: none;"
            f"}}"
            f"QWidget#musicHomeScrollViewport, QWidget#musicHomeScrollContent, "
            f"QWidget#musicHomeLayersHost, QFrame#musicHomeChartsSection {{"
            f"  background: {bg};"
            f"  border: none;"
            f"}}"
            f"\n{scrollbar_qss}"
        )

        self._hifi_section.apply_theme(tokens, is_dark)
        self._charts_header.apply_theme(tokens, is_dark)
        self._skeleton_band.apply_theme(tokens, is_dark)

        if theme_key is not None:
            for child in (
                self.hero_widget,
                self.for_you_widget,
                self.genre_widget,
                self.hifi_showcase_widget,
                self.charts_widget,
            ):
                if child is not None and is_qt_valid(child):
                    fn = getattr(child, "apply_theme", None)
                    if callable(fn):
                        try:
                            fn(name)
                        except TypeError:
                            fn()

    def shutdown(self) -> None:
        """Stop skeleton animations and disconnect theme listeners safely."""
        if is_qt_valid(self._skeleton_band):
            self._skeleton_band.shutdown()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Responsive geometry tracking (940x620 .. 1440x900, zero overflow)
    # ------------------------------------------------------------------
    def _sync_responsive_layout(self) -> None:
        vp_w = self.scroll_area.viewport().width()
        if vp_w <= 0:
            vp_w = self.width() or 1120
        pad_x = 14 if vp_w < 1000 else 20
        pad_top = 14 if vp_w < 1000 else 18
        if self._content_layout.contentsMargins().left() != pad_x:
            self._content_layout.setContentsMargins(pad_x, pad_top, pad_x, 28)
        inner_w = max(300, vp_w - pad_x * 2)
        self._hifi_section.update_responsive_width(inner_w)
        self._charts_header.update_responsive_width(inner_w)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_responsive_layout()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_responsive_layout()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.scroll_area.viewport() and event.type() == QEvent.Type.Resize:
            self._sync_responsive_layout()
        return super().eventFilter(watched, event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

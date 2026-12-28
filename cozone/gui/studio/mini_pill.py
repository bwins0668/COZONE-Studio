"""Studio 4.0 Floating Glass Mini Download Pill & Animated Single-Page Keyboard Shortcuts Quick Help Overlay."""
from __future__ import annotations

from pathlib import Path
import re
import time
from urllib.parse import urlparse
import weakref

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...core.global_resume_hub import ResumeEntry, is_private_portal_entry
from .qt_utils import fmt_bytes
from .motion import (
    AnimatedProgressTracker,
    _ensure_contrast,
    _qt_valid,
    _rel_luminance,  # noqa: F401
    _wcag_contrast,  # noqa: F401
    animate_property,
    animate_variant,
    motion_enabled,
    schedule_guarded_delay,
    spring_curve,
    stop_animations_for,
)
from .theme import mono_font, studio_theme
from .widgets import _BackdropScrim, _bind_theme_changed, attach_elevation


_RAW_PLAYBACK_ERROR_RE = re.compile(
    r"(?:PlaybackError|QingGatewayError|MusicProviderError|MediaTransportError|PlaylistError|"
    r"RuntimeError|ValueError|OSError|TimeoutError|ConnectionError)\s*:",
    re.IGNORECASE,
)
_FAILED_PLAYBACK_TEXT_RE = re.compile(
    r"(?:播放解析失败|播放异常|切歌解析失败|暂无可用音源|PlaybackError)",
    re.IGNORECASE,
)
_STALE_PLAYING_SEG_RE = re.compile(
    r"(?:^|\s*[·|]\s*)(?:♪\s*)?(?:正在播放|播放中|音乐播放)(?=$|\s*[·|]\s*)"
)


def _is_raw_playback_error(text: str) -> bool:
    txt = str(text or "").strip()
    if not txt:
        return False
    return bool(_RAW_PLAYBACK_ERROR_RE.search(txt) or _FAILED_PLAYBACK_TEXT_RE.search(txt))


def _set_qss_if_changed(widget: QWidget, qss: str) -> bool:
    if widget.styleSheet() != qss:
        widget.setStyleSheet(qss)
        return True
    return False


def _ui_font_sig(widget: QWidget) -> tuple[str, float, int]:
    app = QApplication.instance()
    f = app.font() if isinstance(app, QApplication) else widget.font()
    return (str(f.family()), round(float(f.pointSizeF()), 2), int(f.pixelSize()))


def _theme_state_sig() -> tuple[str, str, str, int]:
    return (
        str(studio_theme.name),
        str(studio_theme.accent_key),
        str(studio_theme.density),
        int(getattr(studio_theme, "scale_pct", 100) or 100),
    )


def _sanitize_pill_copy(text: str) -> str:
    txt = " ".join(str(text or "").split()).strip()
    if not txt or _is_raw_playback_error(txt):
        return ""
    cleaned = _STALE_PLAYING_SEG_RE.sub("", txt).strip(" ·|-:：")
    return cleaned.lstrip("♪").strip()


def _is_music_download_resume(entry: ResumeEntry) -> bool:
    if not isinstance(entry, ResumeEntry) or entry.workspace != "music":
        return False
    payload = entry.payload if isinstance(entry.payload, dict) else {}
    if str(payload.get("kind") or "").strip().lower() == "music_download_queue":
        return True
    if str(payload.get("target_page") or "").strip().lower() == "music_discover":
        return True
    return any(k in payload for k in ("active", "queued", "done", "active_downloads", "done_downloads"))


def _is_invalid_resume_hint(entry: ResumeEntry) -> bool:
    payload = entry.payload if isinstance(entry.payload, dict) else {}
    if (
        bool(payload.get("playback_invalid"))
        or bool(payload.get("invalid"))
        or bool(payload.get("failed"))
        or str(payload.get("status") or "").strip().lower() in ("error", "failed", "invalid")
    ):
        return True
    if any(
        _is_raw_playback_error(field)
        for field in (entry.title, entry.subtitle, entry.progress_label)
    ):
        return True
    return not bool(_sanitize_pill_copy(entry.title))


def _measure_text_height(font: QFont, sample: str = "中文下载Agqy0123456789") -> int:
    fm = QFontMetrics(font)
    return max(int(fm.height()), int(fm.boundingRect(sample).height()))


def _scaled_mono_font(widget: QWidget, ratio: float = 0.96, *, bold: bool = False) -> QFont:
    app = QApplication.instance()
    base_pt = float(app.font().pointSizeF()) if isinstance(app, QApplication) and app.font().pointSizeF() > 0 else float(widget.font().pointSizeF())
    if base_pt <= 0:
        base_pt = 9.5 * max(85, min(130, int(getattr(studio_theme, "scale_pct", 100) or 100))) / 100.0
    return mono_font(round(max(8.0, base_pt * ratio), 2), bold=bold)


class _RingGauge(QWidget):
    """Circular progress ring indicator with smooth damped arc interpolation."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._pct: float = 0.0
        self._display_pct: float = 0.0
        self._active: bool = False
        self._paused: bool = False
        self._drag_hover: bool = False
        self.setAccessibleName("下载进度环")
        self.setFixedSize(32, 32)

    def set_drag_hover(self, hovering: bool) -> None:
        want = bool(hovering)
        if want != self._drag_hover:
            self._drag_hover = want
            if _qt_valid(self):
                self.update()

    def set_state(self, pct: float, *, active: bool, paused: bool) -> None:
        if not _qt_valid(self):
            return
        target = max(0.0, min(100.0, float(pct or 0.0)))
        self._active = bool(active)
        self._paused = bool(paused)
        if abs(target - self._pct) < 0.2:
            self._pct = target
            self._display_pct = target
            self.update()
            return
        self._pct = target
        if motion_enabled(self):
            def _apply_pct(v) -> None:
                if _qt_valid(self):
                    self._display_pct = float(v)
                    self.update()

            animate_variant(
                self,
                "ring_pct",
                self._display_pct,
                target,
                _apply_pct,
                duration=240,
                curve=QEasingCurve.OutCubic,
            )
        else:
            stop_animations_for(self, recursive=False)
            self._display_pct = target
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        side = max(16.0, min(w, h))
        stroke = max(2.8, min(4.2, side * 0.095))
        inset = stroke * 0.5 + 2.0
        r = QRectF(inset, inset, max(4.0, w - inset * 2.0), max(4.0, h - inset * 2.0))
        track_col = QColor(studio_theme.token("accent" if self._drag_hover else "track"))
        if self._drag_hover:
            track_col.setAlpha(155)
        p.setPen(QPen(track_col, stroke))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(r)

        if self._drag_hover:
            pen = QPen(QColor(studio_theme.token("accent")), stroke + 0.3)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            p.drawArc(r, 90 * 16, -270 * 16)
        elif self._active or self._display_pct > 0.2:
            col_key = "warn" if self._paused else ("ok" if self._display_pct >= 99.5 else "accent")
            pen = QPen(QColor(studio_theme.token(col_key)), stroke + 0.2)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            span = int(-max(10.0, self._display_pct) * 3.6 * 16)
            p.drawArc(r, 90 * 16, span)

        dot_tok = "accent" if self._drag_hover else ("warn" if self._paused else ("ok" if self._active else "muted"))
        dot_col = QColor(studio_theme.token(dot_tok))
        p.setPen(Qt.NoPen)
        p.setBrush(dot_col)
        dot_d = max(6.0, min(10.0, side * 0.22))
        p.drawEllipse(QRectF((w - dot_d) * 0.5, (h - dot_d) * 0.5, dot_d, dot_d))
        p.end()


class MiniFloatingPill(QFrame):
    """True rounded-capsule always-on-top floating pill with live ring gauge & glowing drag-to-download target."""

    restore_requested = Signal()
    toggle_pause_requested = Signal()
    text_dropped = Signal(str)
    files_dropped = Signal(object)
    resume_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setObjectName("studioMiniPill")
        self.setAccessibleName("迷你下载浮条")
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)
        self.setFixedSize(348, 56)
        self._drag_offset: QPoint | None = None
        self._press_global_pos: QPoint | None = None
        self._drag_moved: bool = False
        self._suppress_next_release_click: bool = False
        self._drag_hover: bool = False
        self._drop_feedback_active: bool = False
        self._hover_peek: bool = False
        self._paused: bool = False
        # Legacy music-player compatibility slots (retired in v1.2.5+; inactive by default)
        self._music_title: str = ""
        self._music_playing: bool = False
        self._hifi_badge_text: str = ""
        self._hifi_bit_perfect: bool = False
        # Active / recent Aggregate Music Downloader queue shortcut state
        self._music_dl_active: int = 0
        self._music_dl_queued: int = 0
        self._music_dl_done: int = 0
        self._music_dl_failed: int = 0
        self._music_dl_speed_bps: float = 0.0
        self._music_dl_title: str = ""
        self._music_dl_quality: str = ""
        self._status_ready: bool = False
        self._speed_bps: float = 0.0
        self._running: int = 0
        self._queued: int = 0
        self._avg_pct: float = 0.0
        self._icon_sz: int = 13
        self._badge_tone: str = "muted"
        self._resume_hint: ResumeEntry | None = None
        self._tracker = AnimatedProgressTracker(0.26)
        self._applied_theme_sig: tuple | None = None
        self._metrics_sig: tuple | None = None
        self._badge_style_sig: tuple | None = None
        self._badge_size_cached: tuple[int, int] = (40, 20)
        self._hifi_style_sig: tuple | None = None
        self._hifi_size_cached: tuple[int, int] = (0, 0)
        self._btn_style_sig: tuple | None = None
        self._icons_sig: tuple | None = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 7, 10, 7)
        lay.setSpacing(8)
        self._root_lay = lay

        self.ring = _RingGauge(self)
        lay.addWidget(self.ring)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(2)
        self._info_lay = info
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        self._top_info_row = top_row
        self.speed_lbl = QLabel("空闲", self)
        self.speed_lbl.setProperty("role", "strong")
        self.speed_lbl.setAccessibleName("当前下载速度")
        self.speed_lbl.setFont(_scaled_mono_font(self, 0.97, bold=True))
        self.state_badge = QLabel("待命", self)
        self.state_badge.setObjectName("studioMiniPillBadge")
        self.state_badge.setAccessibleName("浮条状态徽章")
        self.state_badge.setAlignment(Qt.AlignCenter)
        top_row.addWidget(self.speed_lbl)
        top_row.addWidget(self.state_badge, 0, Qt.AlignVCenter)
        top_row.addStretch(1)
        self.sub_lbl = QLabel("拖拽链接至此下载", self)
        self.sub_lbl.setProperty("role", "muted")
        self.sub_lbl.setAccessibleName("当前队列状态")
        self.hifi_badge = QLabel("", self)
        self.hifi_badge.setObjectName("studioMiniPillHifiBadge")
        self.hifi_badge.setAccessibleName("HiFi 音质徽章")
        self.hifi_badge.setAlignment(Qt.AlignCenter)
        self.hifi_badge.setTextFormat(Qt.PlainText)
        self.hifi_badge.setProperty("bitPerfect", False)
        self.hifi_badge.hide()

        bot_row = QHBoxLayout()
        bot_row.setContentsMargins(0, 0, 0, 0)
        bot_row.setSpacing(6)
        self._bottom_info_row = bot_row
        bot_row.addWidget(self.sub_lbl, 0, Qt.AlignVCenter)
        bot_row.addWidget(self.hifi_badge, 0, Qt.AlignVCenter)
        bot_row.addStretch(1)

        info.addLayout(top_row)
        info.addLayout(bot_row)
        lay.addLayout(info, 1)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(4)
        self._btn_row = btn_row

        self.resume_btn = QPushButton("", self)
        self.resume_btn.setObjectName("studioMiniPillResumeBtn")
        self.resume_btn.setProperty("tier", "ghost")
        self.resume_btn.setProperty("roundIcon", True)
        self.resume_btn.setFocusPolicy(Qt.StrongFocus)
        self.resume_btn.setFixedSize(28, 28)
        self.resume_btn.setIconSize(QSize(13, 13))
        self.resume_btn.setCursor(Qt.PointingHandCursor)
        self.resume_btn.setToolTip("继续上次进度")
        self.resume_btn.setAccessibleName("继续上次进度")
        self.resume_btn.clicked.connect(self.trigger_resume)
        self.resume_btn.hide()
        btn_row.addWidget(self.resume_btn)

        self.pause_btn = QPushButton("", self)
        self.pause_btn.setProperty("tier", "ghost")
        self.pause_btn.setProperty("roundIcon", True)
        self.pause_btn.setFocusPolicy(Qt.StrongFocus)
        self.pause_btn.setFixedSize(28, 28)
        self.pause_btn.setIconSize(QSize(13, 13))
        self.pause_btn.setCursor(Qt.PointingHandCursor)
        self.pause_btn.setToolTip("暂停 / 继续全局队列")
        self.pause_btn.setAccessibleName("暂停或继续队列")
        self.pause_btn.clicked.connect(self.toggle_pause_requested.emit)
        btn_row.addWidget(self.pause_btn)

        self.restore_btn = QPushButton("", self)
        self.restore_btn.setProperty("tier", "ghost")
        self.restore_btn.setProperty("roundIcon", True)
        self.restore_btn.setFocusPolicy(Qt.StrongFocus)
        self.restore_btn.setFixedSize(28, 28)
        self.restore_btn.setIconSize(QSize(13, 13))
        self.restore_btn.setCursor(Qt.PointingHandCursor)
        self.restore_btn.setToolTip("返回主窗口")
        self.restore_btn.setAccessibleName("返回主窗口")
        self.restore_btn.clicked.connect(self.restore_requested.emit)
        btn_row.addWidget(self.restore_btn)

        self._close_btn = QPushButton("", self)
        self._close_btn.setProperty("tier", "ghost")
        self._close_btn.setProperty("roundIcon", True)
        self._close_btn.setFocusPolicy(Qt.StrongFocus)
        self._close_btn.setFixedSize(28, 28)
        self._close_btn.setIconSize(QSize(13, 13))
        self._close_btn.setCursor(Qt.PointingHandCursor)
        self._close_btn.setToolTip("关闭迷你浮条")
        self._close_btn.setAccessibleName("关闭迷你浮条")
        self._close_btn.clicked.connect(self.hide)
        btn_row.addWidget(self._close_btn)
        lay.addLayout(btn_row)

        QWidget.setTabOrder(self.resume_btn, self.pause_btn)
        QWidget.setTabOrder(self.pause_btn, self.restore_btn)
        QWidget.setTabOrder(self.restore_btn, self._close_btn)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self) -> None:
        if not _qt_valid(self):
            return
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_sig = (dpr, _theme_state_sig(), bool(self._drag_hover), _ui_font_sig(self))
        if theme_sig == self._applied_theme_sig:
            return
        card_hex = studio_theme.token("accent_bg" if self._drag_hover else "card")
        text_fg = _ensure_contrast(studio_theme.token("text"), card_hex)
        muted_fg = _ensure_contrast(studio_theme.token("muted"), card_hex, fallback_hex=text_fg)
        hover_hex = studio_theme.token("hover")
        pressed_hex = studio_theme.token("pressed")
        accent_hex = studio_theme.token("accent")

        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(card_hex))
        pal.setColor(QPalette.WindowText, QColor(text_fg))
        self.setPalette(pal)

        _set_qss_if_changed(self.speed_lbl, f"color: {text_fg}; background: transparent; border: none;")
        _set_qss_if_changed(self.sub_lbl, f"color: {muted_fg}; background: transparent; border: none;")
        self._applied_theme_sig = theme_sig
        self._sync_metrics_layout(
            text_fg=text_fg,
            hover_hex=hover_hex,
            pressed_hex=pressed_hex,
            accent_hex=accent_hex,
        )
        self._sync_pill_icons()
        if _qt_valid(self.ring):
            self.ring.update()
        self.update()

    def _set_badge(self, text: str, tone: str = "muted") -> None:
        if not _qt_valid(self):
            return
        clean = str(text or "待命").strip() or "待命"
        self._badge_tone = tone if tone in ("muted", "ok", "warn", "err", "accent") else "muted"
        if self.state_badge.text() != clean:
            self.state_badge.setText(clean)

    def _apply_badge_style(self, ui_font: QFont | None = None) -> tuple[int, int]:
        if not _qt_valid(self) or not _qt_valid(self.state_badge):
            return (0, 0)
        lbl_txt = self.state_badge.text().strip() or "待命"
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        f_sig = (str(ui_font.family()), round(float(ui_font.pointSizeF()), 2), int(ui_font.pixelSize())) if ui_font is not None else _ui_font_sig(self)
        sig = (dpr, _theme_state_sig(), lbl_txt, self._badge_tone, bool(self._drag_hover), f_sig)
        if sig == self._badge_style_sig:
            return self._badge_size_cached
        tone_map = {
            "ok": ("ok_bg", "ok", "border_strong"),
            "warn": ("warn_bg", "warn", "border_strong"),
            "err": ("err_bg", "err", "border_strong"),
            "accent": ("accent_bg", "accent", "border_strong"),
            "muted": ("card2", "muted", "border"),
        }
        bg_tok, fg_tok, brd_tok = tone_map.get(self._badge_tone, tone_map["muted"])
        bg_hex = studio_theme.token("card" if self._drag_hover else bg_tok)
        brd_hex = studio_theme.token("accent" if self._drag_hover else brd_tok)
        fg_hex = _ensure_contrast(
            studio_theme.token(fg_tok),
            bg_hex,
            min_ratio=4.5,
            fallback_hex=studio_theme.token("text"),
        )

        if ui_font is None:
            app = QApplication.instance()
            ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else 9.5
        badge_pt = round(max(8.0, base_pt * 0.86), 1)
        badge_font = QFont(ui_font)
        badge_font.setPointSizeF(badge_pt)
        badge_font.setWeight(QFont.Weight.DemiBold)
        self.state_badge.setFont(badge_font)

        badge_fm = QFontMetrics(badge_font)
        badge_th = _measure_text_height(badge_font, f"{lbl_txt}准备中100%Agqy")
        badge_py = max(1, round(badge_th * 0.14))
        badge_px = max(7, round(badge_th * 0.44))
        badge_h = max(20, badge_th + 2 * badge_py + 4)
        rad = badge_h // 2
        badge_txt_w = max(badge_fm.horizontalAdvance(lbl_txt), badge_fm.boundingRect(lbl_txt).width())
        badge_w = max(40, badge_txt_w + 2 * badge_px + 8)
        _set_qss_if_changed(
            self.state_badge,
            f"QLabel#studioMiniPillBadge {{ color: {fg_hex}; background: {bg_hex}; "
            f"border: 1px solid {brd_hex}; border-radius: {rad}px; "
            f"padding: {badge_py}px {badge_px}px; }}",
        )
        self.state_badge.setFont(badge_font)
        self.state_badge.setFixedSize(badge_w, badge_h)
        self._badge_style_sig = sig
        self._badge_size_cached = (badge_w, badge_h)
        return (badge_w, badge_h)

    @property
    def hifi_badge_text(self) -> str:
        return self._hifi_badge_text

    @property
    def hifi_bit_perfect(self) -> bool:
        return self._hifi_bit_perfect

    def _hifi_badge_active(self) -> bool:
        return bool(self._hifi_badge_text) and not self._drag_hover

    def set_hifi_badge(self, badge_text: str = "", bit_perfect: bool = False) -> None:
        """Display or clear the compact audiophile telemetry pill when lossless audio is playing."""
        if not _qt_valid(self):
            return
        clean = " ".join(str(badge_text or "").split()).strip()
        if _is_raw_playback_error(clean):
            clean = ""
            bit_perfect = False
        if len(clean) > 28:
            clean = clean[:27].rstrip() + "…"
        self._hifi_badge_text = clean
        self._hifi_bit_perfect = bool(bit_perfect) and bool(clean)
        if _qt_valid(self.hifi_badge):
            self.hifi_badge.setText(clean)
            self.hifi_badge.setProperty("bitPerfect", self._hifi_bit_perfect)
            if clean:
                self.hifi_badge.setToolTip(
                    "HiFi 独占直通" if self._hifi_bit_perfect else "HiFi 无损音频输出"
                )
            else:
                self.hifi_badge.setToolTip("")
                self.hifi_badge.hide()
        self._sync_metrics_layout()
        self.update()

    def _apply_hifi_badge_style(self, ui_font: QFont | None = None) -> tuple[int, int]:
        if not _qt_valid(self) or not _qt_valid(self.hifi_badge):
            return (0, 0)
        if not self._hifi_badge_active():
            self.hifi_badge.hide()
            self._hifi_style_sig = None
            self._hifi_size_cached = (0, 0)
            return (0, 0)

        lbl_txt = self._hifi_badge_text
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        f_sig = (str(ui_font.family()), round(float(ui_font.pointSizeF()), 2), int(ui_font.pixelSize())) if ui_font is not None else _ui_font_sig(self)
        sig = (dpr, _theme_state_sig(), lbl_txt, bool(self._hifi_bit_perfect), f_sig)
        if sig == self._hifi_style_sig:
            self.hifi_badge.show()
            return self._hifi_size_cached
        upper = lbl_txt.upper()
        if self._hifi_bit_perfect:
            bg_tok, fg_tok, brd_tok = ("ok_bg", "ok", "ok")
        elif "DSD" in upper or "SACD" in upper:
            bg_tok, fg_tok, brd_tok = ("warn_bg", "warn", "border_strong")
        else:
            bg_tok, fg_tok, brd_tok = ("accent_bg", "accent", "border_strong")

        bg_hex = studio_theme.token(bg_tok)
        brd_hex = studio_theme.token(brd_tok)
        fg_hex = _ensure_contrast(
            studio_theme.token(fg_tok),
            bg_hex,
            min_ratio=4.5,
            fallback_hex=studio_theme.token("text"),
        )

        if ui_font is None:
            app = QApplication.instance()
            ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else 9.5
        hifi_pt = round(max(8.0, base_pt * 0.84), 1)
        hifi_font = QFont(ui_font)
        hifi_font.setPointSizeF(hifi_pt)
        hifi_font.setWeight(QFont.Weight.DemiBold)
        self.hifi_badge.setFont(hifi_font)

        hifi_fm = QFontMetrics(hifi_font)
        hifi_th = _measure_text_height(hifi_font, f"{lbl_txt} 独占直通无损母带96k/24bAgqy")
        hifi_py = max(1, round(hifi_th * 0.14))
        hifi_px = max(7, round(hifi_th * 0.44))
        hifi_h = max(20, hifi_th + 2 * hifi_py + 4)
        rad = hifi_h // 2
        hifi_txt_w = max(hifi_fm.horizontalAdvance(lbl_txt), hifi_fm.boundingRect(lbl_txt).width())
        hifi_w = max(52, hifi_txt_w + 2 * hifi_px + 8)
        _set_qss_if_changed(
            self.hifi_badge,
            f"QLabel#studioMiniPillHifiBadge {{ color: {fg_hex}; background: {bg_hex}; "
            f"border: 1px solid {brd_hex}; border-radius: {rad}px; "
            f"padding: {hifi_py}px {hifi_px}px; }}",
        )
        self.hifi_badge.setFont(hifi_font)
        self.hifi_badge.setFixedSize(hifi_w, hifi_h)
        self.hifi_badge.show()
        self._hifi_style_sig = sig
        self._hifi_size_cached = (hifi_w, hifi_h)
        return (hifi_w, hifi_h)

    def _sync_metrics_layout(
        self,
        *,
        text_fg: str | None = None,
        hover_hex: str | None = None,
        pressed_hex: str | None = None,
        accent_hex: str | None = None,
    ) -> None:
        if not _qt_valid(self):
            return
        cur_speed = self.speed_lbl.text().strip() or "↓ 99.9 MB/s"
        cur_sub = self.sub_lbl.text().strip() or "2 进行 · 9 排队 · 99%"
        resume_btn_vis = (self.current_resume_target() is not None) and not self._drag_hover
        avail = self._target_screen_geometry()
        width_bucket = (avail.width() // 64) if (avail is not None and not avail.isEmpty()) else 12
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_key = _theme_state_sig()
        font_sig = _ui_font_sig(self)
        mode = (
            cur_speed,
            cur_sub,
            self.state_badge.text().strip(),
            self._badge_tone,
            self._hifi_badge_text,
            bool(self._hifi_bit_perfect),
            bool(self._drag_hover),
            bool(resume_btn_vis),
            font_sig,
        )
        sig = (width_bucket, dpr, theme_key, mode)
        if sig == self._metrics_sig:
            return

        app = QApplication.instance()
        ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        speed_font = _scaled_mono_font(self, 0.97, bold=True)
        self.speed_lbl.setFont(speed_font)
        self.sub_lbl.setFont(ui_font)
        badge_w, badge_h = self._apply_badge_style(ui_font)
        hifi_w, hifi_h = self._apply_hifi_badge_style(ui_font)
        hifi_visible = hifi_w > 0 and hifi_h > 0

        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else 9.5
        dpi_k = max(1.0, min(2.2, base_pt / 9.5))

        speed_h = _measure_text_height(speed_font, f"{cur_speed} ↓ 999.9 MB/s 空闲解析准备中Agqy")
        sub_h = _measure_text_height(ui_font, f"{cur_sub} 拖拽链接至此下载 99% Agqy")
        self.speed_lbl.setMinimumHeight(speed_h + 2)
        self.sub_lbl.setMinimumHeight(sub_h + 2)

        top_row_h = max(speed_h + 2, badge_h)
        bot_row_h = max(sub_h + 2, hifi_h if hifi_visible else 0)
        v_pad = max(7, round(max(top_row_h, bot_row_h) * 0.34))
        left_pad = max(12, round(12.0 * (1.0 + (dpi_k - 1.0) * 0.72)))
        right_pad = max(10, round(10.0 * (1.0 + (dpi_k - 1.0) * 0.80)))
        root_gap = max(8, round(8.0 * (1.0 + (dpi_k - 1.0) * 0.72)))
        top_gap = max(6, round(6.0 * (1.0 + (dpi_k - 1.0) * 0.70)))
        btn_gap = max(4, round(4.0 * (1.0 + (dpi_k - 1.0) * 0.85)))
        info_gap = max(2, round(sub_h * 0.16))

        self._info_lay.setSpacing(info_gap)
        self._top_info_row.setSpacing(top_gap)
        self._bottom_info_row.setSpacing(top_gap)
        self._btn_row.setSpacing(btn_gap)
        self._root_lay.setSpacing(root_gap)
        self._root_lay.setContentsMargins(left_pad, v_pad, right_pad, v_pad)

        pill_h = max(56, top_row_h + bot_row_h + info_gap + 2 * v_pad + 8)
        ring_sz = max(32, min(50, pill_h - 2 * v_pad))
        self.ring.setFixedSize(ring_sz, ring_sz)

        btn_sz = max(28, min(44, round(pill_h * 0.50)))
        self._icon_sz = max(13, round(btn_sz * 0.46))
        rad = btn_sz // 2
        self.resume_btn.setVisible(resume_btn_vis)
        btn_style_sig = (dpr, theme_key, bool(self._drag_hover), btn_sz, self._icon_sz)
        if btn_style_sig != self._btn_style_sig:
            surface_hex = studio_theme.token("accent_bg" if self._drag_hover else "card")
            fg_c = text_fg or _ensure_contrast(studio_theme.token("text"), surface_hex)
            hov_c = hover_hex or studio_theme.token("hover")
            prs_c = pressed_hex or studio_theme.token("pressed")
            acc_c = accent_hex or studio_theme.token("accent")
            btn_qss = (
                f"QPushButton {{ background: transparent; color: {fg_c}; border: 1px solid transparent; "
                f"border-radius: {rad}px; padding: 0px; }}"
                f"QPushButton:hover {{ background: {hov_c}; }}"
                f"QPushButton:pressed {{ background: {prs_c}; }}"
                f"QPushButton:focus {{ border: 1.5px solid {acc_c}; }}"
            )
            for btn in (self.resume_btn, self.pause_btn, self.restore_btn, self._close_btn):
                btn.setFixedSize(btn_sz, btn_sz)
                btn.setIconSize(QSize(self._icon_sz, self._icon_sz))
                _set_qss_if_changed(btn, btn_qss)
            self._btn_style_sig = btn_style_sig

        speed_fm = QFontMetrics(speed_font)
        sub_fm = QFontMetrics(ui_font)
        speed_w = max(
            speed_fm.horizontalAdvance(cur_speed),
            speed_fm.boundingRect(cur_speed).width(),
            speed_fm.horizontalAdvance("↓ 99.9 MB/s"),
        )
        top_w = speed_w + top_gap + badge_w + 4
        cur_sub_w = max(
            sub_fm.horizontalAdvance(cur_sub),
            sub_fm.boundingRect(cur_sub).width(),
        )
        sub_w_floor = sub_fm.horizontalAdvance("2 进行 · 9 排队 · 99%")
        bot_w = (
            max(sub_w_floor, cur_sub_w + top_gap + hifi_w + 4)
            if hifi_visible
            else max(cur_sub_w, sub_w_floor)
        )
        text_w = max(top_w, bot_w)
        text_to_btn_gap = max(12, round(14.0 * dpi_k))
        btn_count = 4 if resume_btn_vis else 3
        btns_total_w = btn_count * btn_sz + max(0, btn_count - 1) * btn_gap
        needed_w = left_pad + ring_sz + root_gap + text_w + text_to_btn_gap + btns_total_w + right_pad
        max_cap_w = max(360, avail.width() - 16) if (avail is not None and not avail.isEmpty()) else 760
        pill_w = max(348, min(max_cap_w, needed_w))
        if self.width() != pill_w or self.height() != pill_h:
            self.setFixedSize(pill_w, pill_h)
            if self.isVisible():
                self.clamp_to_screen(margin=8)
        self._metrics_sig = sig

    def verify_layout_fit(self) -> dict[str, bool]:
        """Verify zero vertical/horizontal text clipping, non-overlap & child containment at current DPI."""
        if self.layout() is not None:
            self.layout().activate()
        checks: dict[str, bool] = {}
        label_pairs: list[tuple[str, QLabel]] = [
            ("speed_lbl", self.speed_lbl),
            ("state_badge", self.state_badge),
            ("sub_lbl", self.sub_lbl),
        ]
        hifi_shown = _qt_valid(self.hifi_badge) and not self.hifi_badge.isHidden() and bool(self.hifi_badge.text().strip())
        if hifi_shown:
            label_pairs.append(("hifi_badge", self.hifi_badge))
        for key, lbl in label_pairs:
            txt = lbl.text().strip()
            fm = QFontMetrics(lbl.font())
            req_h = max(fm.height(), fm.boundingRect(txt or "Ag").height())
            req_w = fm.horizontalAdvance(txt)
            checks[f"{key}_no_v_clip"] = lbl.contentsRect().height() >= req_h
            checks[f"{key}_no_h_clip"] = lbl.width() >= req_w
        all_widgets: list[QWidget] = [
            self.ring,
            self.speed_lbl,
            self.state_badge,
            self.sub_lbl,
            self.pause_btn,
            self.restore_btn,
            self._close_btn,
        ]
        if _qt_valid(self.resume_btn) and not self.resume_btn.isHidden():
            all_widgets.append(self.resume_btn)
        if hifi_shown:
            all_widgets.append(self.hifi_badge)
        checks["children_contained"] = all(self.rect().contains(w.geometry()) for w in all_widgets)
        non_overlap = True
        for i, a in enumerate(all_widgets):
            for b in all_widgets[i + 1 :]:
                if a.geometry().intersects(b.geometry()):
                    non_overlap = False
                    break
            if not non_overlap:
                break
        checks["controls_non_overlapping"] = non_overlap
        return checks

    def _sync_pill_icons(self, _name: str = "") -> None:
        if not _qt_valid(self):
            return
        sz = self._icon_sz
        target = self.current_resume_target()
        effective_paused = self._paused and (self._queued > 0 or self._running > 0)
        target_sig = (
            (target.workspace, target.title, _is_music_download_resume(target))
            if target is not None
            else None
        )
        icons_sig = (
            studio_theme.name,
            studio_theme.accent_key,
            bool(self._drag_hover),
            int(sz),
            target_sig,
            bool(effective_paused),
        )
        if icons_sig == self._icons_sig:
            return
        card_hex = studio_theme.token("accent_bg" if self._drag_hover else "card")
        muted_col = _ensure_contrast(studio_theme.token("muted"), card_hex)
        text_col = _ensure_contrast(studio_theme.token("text"), card_hex)
        warn_col = _ensure_contrast(studio_theme.token("warn"), card_hex, fallback_hex=text_col)
        if target is not None:
            icon_key = {
                "cinema": "film",
                "live": "tv",
                "ebook": "book",
                "music": "download" if _is_music_download_resume(target) else "music",
            }.get(target.workspace, "play")
            accent_col = _ensure_contrast(studio_theme.token("accent"), card_hex, fallback_hex=text_col)
            self.resume_btn.setIcon(studio_theme.icon(icon_key, "accent", sz, color_override=accent_col))
            clean_t = _sanitize_pill_copy(target.title) or "上次进度"
            prefix = {
                "cinema": "继续影院",
                "live": "切换直播",
                "ebook": "继续阅读",
                "music": "打开音乐下载",
            }.get(target.workspace, "继续上次")
            raw_tip = f"{prefix}：{clean_t}"
            self.resume_btn.setToolTip(raw_tip if len(raw_tip) <= 18 else f"{raw_tip[:17]}…")
            self.resume_btn.setAccessibleName(f"{prefix} {clean_t}")
            self.sub_lbl.setCursor(Qt.PointingHandCursor)
            self.state_badge.setCursor(Qt.PointingHandCursor)
        else:
            self.resume_btn.setIcon(studio_theme.icon("play", "accent", sz, color_override=text_col))
            self.resume_btn.setToolTip("继续上次进度")
            self.resume_btn.setAccessibleName("继续上次进度")
            self.sub_lbl.setCursor(Qt.ArrowCursor)
            self.state_badge.setCursor(Qt.ArrowCursor)
        self._close_btn.setIcon(studio_theme.icon("x", "muted", sz, color_override=muted_col))
        self.restore_btn.setIcon(studio_theme.icon("win_restore", "muted", sz, color_override=muted_col))
        self.pause_btn.setIcon(
            studio_theme.icon(
                "play" if effective_paused else "pause",
                "warn" if effective_paused else "text",
                sz,
                color_override=warn_col if effective_paused else text_col,
            )
        )
        self._icons_sig = icons_sig

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        et = event.type()
        dpr_ev = getattr(QEvent, "DevicePixelRatioChange", None)
        if et in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange) or (dpr_ev is not None and et == dpr_ev):
            self._sync_metrics_layout()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_metrics_layout()
        self.clamp_to_screen(margin=8)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._drag_hover = False
        self._drop_feedback_active = False
        if _qt_valid(self.ring):
            self.ring.set_drag_hover(False)
        stop_animations_for(self)
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._drag_hover = False
        self._drop_feedback_active = False
        if _qt_valid(self.ring):
            self.ring.set_drag_hover(False)
        stop_animations_for(self)
        super().closeEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        rad = r.height() / 2.0

        # Capsule fill with soft glass sheen & crisp drag-target drop ring
        bg = QColor(studio_theme.token("card"))
        bg.setAlpha(246 if studio_theme.is_dark else 250)
        edge = QColor(studio_theme.token("accent" if self._drag_hover else "border_strong"))
        if self._drag_hover:
            glow = QColor(studio_theme.token("accent_bg"))
            glow.setAlpha(252)
            p.setBrush(glow)
            p.setPen(QPen(edge, 1.8))
            p.drawRoundedRect(r, rad, rad)
            inner = r.adjusted(3.5, 3.5, -3.5, -3.5)
            inner_rad = max(4.0, inner.height() / 2.0)
            dash_col = QColor(edge)
            dash_col.setAlpha(135 if studio_theme.is_dark else 150)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(dash_col, 1.0, Qt.DashLine))
            p.drawRoundedRect(inner, inner_rad, inner_rad)
        else:
            p.setBrush(bg)
            p.setPen(QPen(edge, 1.1))
            p.drawRoundedRect(r, rad, rad)

        if studio_theme.is_dark and not self._drag_hover:
            sheen = QColor(studio_theme.token("text"))
            s_zero = QColor(sheen)
            s_zero.setAlpha(0)
            s_mid = QColor(sheen)
            s_mid.setAlpha(32)
            hi = QLinearGradient(rad, 0.0, r.width() - rad, 0.0)
            hi.setColorAt(0.0, s_zero)
            hi.setColorAt(0.5, s_mid)
            hi.setColorAt(1.0, s_zero)
            p.setPen(QPen(hi, 1.0))
            p.drawLine(QPointF(rad, 1.6), QPointF(r.width() - rad, 1.6))
        p.end()

    def _clear_hifi_badge_internal(self) -> None:
        self._hifi_badge_text = ""
        self._hifi_bit_perfect = False
        if _qt_valid(self.hifi_badge):
            self.hifi_badge.setText("")
            self.hifi_badge.setProperty("bitPerfect", False)
            self.hifi_badge.setToolTip("")
            self.hifi_badge.hide()

    def set_now_playing_hint(self, title: str = "", *, playing: bool | None = None, error: bool = False) -> None:
        """Legacy music-player compatibility shim (Music Player retired in v1.2.5+).

        Kept strictly backward-compatible for legacy callers/tests. Production v1.2.5+
        surfaces use ``set_music_download_hint`` and ``set_resume_hint`` instead.
        Stopping/failing always clears any stale HiFi badge.
        """
        if not _qt_valid(self):
            return
        clean = " ".join(str(title or "").split()).strip()
        if error or _is_raw_playback_error(clean):
            playing = False
            clean = ""
        if playing is None:
            playing = bool(clean)
        self._music_playing = bool(playing) and bool(clean)
        self._music_title = clean if self._music_playing else ""
        if not self._music_playing:
            self._clear_hifi_badge_internal()
            if self._resume_hint is not None and _is_invalid_resume_hint(self._resume_hint):
                self._resume_hint = None
        self._status_ready = True
        self._refresh_status()

    def set_music_standby(self, *, clear_music_resume: bool = False) -> None:
        """Immediately return the pill's music surface to calm standby without stale badges."""
        if not _qt_valid(self):
            return
        self._music_playing = False
        self._music_title = ""
        self._clear_hifi_badge_internal()
        if clear_music_resume:
            self._music_dl_active = 0
            self._music_dl_queued = 0
            self._music_dl_done = 0
            self._music_dl_failed = 0
            self._music_dl_speed_bps = 0.0
            self._music_dl_title = ""
            self._music_dl_quality = ""
        if self._resume_hint is not None:
            if (clear_music_resume and self._resume_hint.workspace == "music") or _is_invalid_resume_hint(
                self._resume_hint
            ):
                self._resume_hint = None
        self._status_ready = True
        self._refresh_status()

    def active_resume_hint(self) -> ResumeEntry | None:
        return self._resume_hint

    def _build_music_download_resume_entry(self) -> ResumeEntry | None:
        if not (self._has_active_music_downloads() or self._has_recent_music_downloads()):
            return None
        act = self._music_dl_active
        que = self._music_dl_queued
        fin = self._music_dl_done
        err = self._music_dl_failed
        spd = self._music_dl_speed_bps
        raw_title = _sanitize_pill_copy(self._music_dl_title)
        qual = _sanitize_pill_copy(self._music_dl_quality)
        title = raw_title or ("并发下载队列" if (act > 0 or que > 0) else "最近下载记录")
        subtitle = f"{qual} · 聚合下载" if qual else "聚合下载"
        if act > 0 and spd > 0.0:
            prog = f"下载中 {act} · {fmt_bytes(spd)}/s"
        elif act > 0 and que > 0:
            prog = f"下载中 {act} · 排队 {que}"
        elif act > 0:
            prog = f"下载中 {act} 首"
        elif que > 0:
            prog = f"排队 {que} 首"
        elif fin > 0 and err > 0:
            prog = f"已下载 {fin} · 失败 {err}"
        elif fin > 0:
            prog = f"已下载 {fin} 首"
        elif err > 0:
            prog = f"失败 {err} 首"
        else:
            prog = "最近下载"
        entry = ResumeEntry(
            workspace="music",
            item_id="music:download_queue",
            title=title,
            subtitle=subtitle,
            progress_label=prog,
            position_value=float(act + que) if (act + que) > 0 else float(fin),
            updated_at=time.time(),
            payload={
                "kind": "music_download_queue",
                "target_page": "music_discover",
                "active": act,
                "queued": que,
                "done": fin,
                "failed": err,
                "speed_bps": round(spd, 2),
                "quality_label": qual,
                "recent_title": raw_title,
            },
        )
        if is_private_portal_entry(entry) or _is_invalid_resume_hint(entry):
            return None
        return entry

    def current_resume_target(self) -> ResumeEntry | None:
        """Return the safe current resume target payload for click-to-resume, or None."""
        main_busy = (
            (self._paused and (self._queued > 0 or self._running > 0))
            or self._speed_bps > 0
            or self._running > 0
        )
        if self._has_active_music_downloads() and not main_busy:
            dl_entry = self._build_music_download_resume_entry()
            if dl_entry is not None:
                return dl_entry
        if (
            self._resume_hint is not None
            and isinstance(self._resume_hint, ResumeEntry)
            and not is_private_portal_entry(self._resume_hint)
            and not _is_invalid_resume_hint(self._resume_hint)
        ):
            return self._resume_hint
        if self._has_recent_music_downloads() or self._has_active_music_downloads():
            return self._build_music_download_resume_entry()
        return None

    def trigger_resume(self) -> bool:
        """Emit resume_requested with the active safe resume target payload when present."""
        target = self.current_resume_target()
        if target is None or is_private_portal_entry(target) or _is_invalid_resume_hint(target):
            return False
        self.resume_requested.emit(target)
        return True

    def music_download_state(self) -> dict[str, object]:
        return {
            "active": self._music_dl_active,
            "queued": self._music_dl_queued,
            "done": self._music_dl_done,
            "failed": self._music_dl_failed,
            "speed_bps": self._music_dl_speed_bps,
            "recent_title": self._music_dl_title,
            "quality_label": self._music_dl_quality,
        }

    def _has_active_music_downloads(self) -> bool:
        return self._music_dl_active > 0 or self._music_dl_queued > 0

    def _has_recent_music_downloads(self) -> bool:
        return self._music_dl_done > 0 or self._music_dl_failed > 0 or bool(self._music_dl_title)

    def set_music_download_hint(
        self,
        *,
        active: int = 0,
        queued: int = 0,
        done: int = 0,
        failed: int = 0,
        speed_bps: float = 0.0,
        recent_title: str = "",
        quality_label: str = "",
    ) -> bool:
        """Bind active or recent Aggregate Music Downloader queue status (retires playback state)."""
        if not _qt_valid(self):
            return False
        act = max(0, int(active or 0))
        que = max(0, int(queued or 0))
        fin = max(0, int(done or 0))
        err = max(0, int(failed or 0))
        spd = max(0.0, float(speed_bps or 0.0))
        clean_title = _sanitize_pill_copy(recent_title)
        clean_qual = _sanitize_pill_copy(quality_label)

        # Always clear retired music-player playback state when Music Downloader state is pushed.
        self._music_playing = False
        self._music_title = ""
        self._clear_hifi_badge_internal()

        self._music_dl_active = act
        self._music_dl_queued = que
        self._music_dl_done = fin
        self._music_dl_failed = err
        self._music_dl_speed_bps = spd
        self._music_dl_title = clean_title
        self._music_dl_quality = clean_qual
        self._status_ready = True
        if self._running == 0 and self._speed_bps <= 0 and not self._paused:
            if act > 0 or que > 0:
                total = max(1, act + que + fin)
                pct = min(99.0, max(12.0, (fin / total) * 100.0))
                self.ring.set_state(pct, active=True, paused=False)
            else:
                self.ring.set_state(0.0, active=False, paused=False)
        self._refresh_status()
        return self._has_active_music_downloads() or self._has_recent_music_downloads()

    def clear_music_download_hint(self) -> None:
        """Clear active/recent Music Downloader status from the floating pill."""
        self.set_music_download_hint()

    def set_resume_hint(self, entry: ResumeEntry | None) -> bool:
        """Bind an active-surface resume entry for idle pill hint (rejects private portals & errors)."""
        if (
            entry is None
            or not isinstance(entry, ResumeEntry)
            or is_private_portal_entry(entry)
            or _is_invalid_resume_hint(entry)
        ):
            self._resume_hint = None
            self._status_ready = True
            self._refresh_status()
            return False
        self._resume_hint = entry
        self._status_ready = True
        self._refresh_status()
        return True

    def _apply_resume_hint_display(self, rh: ResumeEntry) -> None:
        clean_title = _sanitize_pill_copy(rh.title) or rh.title[:16]
        clean_prog = _sanitize_pill_copy(rh.progress_label)
        ws = rh.workspace
        if ws == "cinema":
            self.speed_lbl.setText("空闲")
            if self._hover_peek and clean_prog:
                short_prog = clean_prog.split("/", 1)[0].strip()[:10]
                self.sub_lbl.setText(f"续看：{clean_title[:10]} · {short_prog}")
            else:
                self.sub_lbl.setText(f"续看：{clean_title[:14]}")
            self._set_badge("影院", "accent")
        elif ws == "live":
            self.speed_lbl.setText("空闲")
            self.sub_lbl.setText(f"频道：{clean_title[:14]}")
            self._set_badge("直播", "accent")
        elif ws == "ebook":
            self.speed_lbl.setText("空闲")
            if self._hover_peek and clean_prog:
                short_prog = clean_prog.split("·")[-1].strip()[:10]
                self.sub_lbl.setText(f"续读：{clean_title[:10]} · {short_prog}")
            else:
                self.sub_lbl.setText(f"续读：{clean_title[:14]}")
            self._set_badge("电子书", "accent")
        elif ws == "music":
            payload = rh.payload if isinstance(rh.payload, dict) else {}
            act = int(payload.get("active") or 0) if _is_music_download_resume(rh) else 0
            que = int(payload.get("queued") or 0) if _is_music_download_resume(rh) else 0
            spd = float(payload.get("speed_bps") or 0.0) if _is_music_download_resume(rh) else 0.0
            if act > 0 or que > 0:
                self.speed_lbl.setText(f"↓ {fmt_bytes(spd)}/s" if (act > 0 and spd > 0) else ("音乐下载中" if act > 0 else "音乐排队中"))
                self.sub_lbl.setText(f"音乐 · {act} 进行 · {que} 排队" if (act > 0 and que > 0) else f"音乐 · {act or que} 首任务")
                self._set_badge("音乐下载", "ok" if act > 0 else "accent")
            else:
                self.speed_lbl.setText("空闲")
                self.sub_lbl.setText(f"音乐下载：{clean_title[:12]}")
                self._set_badge("音乐下载", "accent")
        else:
            self.speed_lbl.setText("空闲")
            self.sub_lbl.setText(f"上次：{clean_title[:16]}")
            self._set_badge(rh.workspace_label, "accent")

    def _refresh_status(self, *, force: bool = False) -> None:
        """Single explicit status state machine (download > music download > legacy compat > resume hint > idle)."""
        if self._drag_hover and not force:
            return
        if not self._status_ready and not force:
            return
        if self._drop_feedback_active and not force:
            if not (self._paused or self._speed_bps > 0 or self._running > 0):
                return
            self._drop_feedback_active = False
        if self._paused and (self._queued > 0 or self._running > 0):
            self.speed_lbl.setText("队列已暂停")
            self.sub_lbl.setText(f"等待 {self._queued} · 点击继续下载")
            self._set_badge("已暂停", "warn")
        elif self._speed_bps > 0:
            self.speed_lbl.setText(f"↓ {fmt_bytes(self._speed_bps)}/s")
            self.sub_lbl.setText(f"{self._running} 进行 · {self._queued} 排队 · {int(self._avg_pct)}%")
            pct_txt = f"{int(round(self._avg_pct))}%" if self._avg_pct > 0 else "下载中"
            self._set_badge(pct_txt, "ok")
        elif self._running > 0:
            self.speed_lbl.setText("解析 / 准备中…")
            self.sub_lbl.setText(f"{self._running} 活跃 · {self._queued} 排队")
            self._set_badge("准备中", "accent")
        elif self._has_active_music_downloads():
            act = self._music_dl_active
            que = self._music_dl_queued
            if act > 0 and self._music_dl_speed_bps > 0:
                self.speed_lbl.setText(f"↓ {fmt_bytes(self._music_dl_speed_bps)}/s")
            elif act > 0:
                self.speed_lbl.setText("音乐下载中")
            else:
                self.speed_lbl.setText("音乐排队中")
            if self._hover_peek and self._music_dl_title:
                self.sub_lbl.setText(f"音乐下载 · {self._music_dl_title[:12]}")
            elif act > 0 and que > 0:
                self.sub_lbl.setText(f"音乐 · {act} 进行 · {que} 排队")
            elif act > 0:
                qual_s = f" · {self._music_dl_quality[:8]}" if self._music_dl_quality else ""
                self.sub_lbl.setText(f"音乐 · {act} 首下载中{qual_s}")
            else:
                self.sub_lbl.setText(f"音乐 · {que} 首排队中")
            self._set_badge("音乐下载", "ok" if act > 0 else "accent")
        elif self._music_playing and self._music_title:
            if self._hover_peek:
                self.speed_lbl.setText("♪ 正在播放音乐")
                self.sub_lbl.setText(self._music_title[:24])
            else:
                self.speed_lbl.setText(f"♪ {self._music_title[:16]}")
                self.sub_lbl.setText("正在播放")
            self._set_badge("播放中", "accent")
        elif self._resume_hint is not None:
            self._apply_resume_hint_display(self._resume_hint)
        elif self._has_recent_music_downloads():
            self.speed_lbl.setText("空闲")
            if self._music_dl_title:
                self.sub_lbl.setText(f"音乐下载：{self._music_dl_title[:12]}")
            elif self._music_dl_done > 0 and self._music_dl_failed > 0:
                self.sub_lbl.setText(f"音乐已下 {self._music_dl_done} · 失败 {self._music_dl_failed}")
            elif self._music_dl_done > 0:
                self.sub_lbl.setText(f"音乐已下载 {self._music_dl_done} 首")
            else:
                self.sub_lbl.setText(f"音乐失败 {self._music_dl_failed} 首")
            self._set_badge("音乐下载", "accent")
        else:
            self.speed_lbl.setText("空闲")
            self.sub_lbl.setText("拖拽链接至此下载")
            self._set_badge("待命", "muted")
        self._sync_metrics_layout()
        self._sync_pill_icons()

    def update_metrics(self, *, speed_bps: float, running: int, queued: int, avg_pct: float, paused: bool) -> None:
        self._paused = bool(paused)
        self._speed_bps = float(speed_bps or 0.0)
        self._running = int(running or 0)
        self._queued = int(queued or 0)
        self._avg_pct = float(avg_pct or 0.0)
        self._status_ready = True
        smooth_pct = self._tracker.value_for("pill", self._avg_pct, animate=motion_enabled(self))
        effective_paused = self._paused and (self._queued > 0 or self._running > 0)
        self.ring.set_state(smooth_pct, active=self._running > 0, paused=effective_paused)
        self._sync_pill_icons()
        self._refresh_status()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover_peek = True
        self._refresh_status()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_peek = False
        self._refresh_status()
        super().leaveEvent(event)

    def _target_screen_geometry(self, center: QPoint | None = None) -> QRect | None:
        pt = center if center is not None else self.frameGeometry().center()
        scr = QGuiApplication.screenAt(pt) or QGuiApplication.primaryScreen()
        if scr is None:
            try:
                scr = self.screen()
            except Exception:
                scr = None
        if scr is None:
            screens = QGuiApplication.screens()
            scr = screens[0] if screens else None
        if scr is None:
            return None
        return scr.availableGeometry()

    def clamp_to_screen(self, pos: QPoint | None = None, *, margin: int = 8) -> QPoint:
        """Clamp pill geometry strictly within the active screen's ``availableGeometry``."""
        cur = QPoint(pos) if pos is not None else self.pos()
        avail = self._target_screen_geometry(
            QPoint(cur.x() + self.width() // 2, cur.y() + self.height() // 2)
        )
        if avail is None or avail.isEmpty():
            return cur
        eff_mx = max(0, min(int(margin), max(0, (avail.width() - self.width()) // 2)))
        eff_my = max(0, min(int(margin), max(0, (avail.height() - self.height()) // 2)))
        min_x = avail.left() + eff_mx
        max_x = max(min_x, avail.right() + 1 - self.width() - eff_mx)
        min_y = avail.top() + eff_my
        max_y = max(min_y, avail.bottom() + 1 - self.height() - eff_my)
        clamped = QPoint(
            max(min_x, min(max_x, cur.x())),
            max(min_y, min(max_y, cur.y())),
        )
        if clamped != self.pos():
            self.move(clamped)
        return clamped

    def snap_to_screen_edge(self, *, margin: int = 8, threshold: int = 24) -> None:
        avail = self._target_screen_geometry()
        if avail is None or avail.isEmpty():
            return
        eff_mx = max(0, min(int(margin), max(0, (avail.width() - self.width()) // 2)))
        eff_my = max(0, min(int(margin), max(0, (avail.height() - self.height()) // 2)))
        x, y = self.x(), self.y()
        if abs(x - avail.left()) <= threshold:
            x = avail.left() + eff_mx
        elif abs((avail.right() + 1) - (x + self.width())) <= threshold:
            x = avail.right() + 1 - self.width() - eff_mx
        if abs(y - avail.top()) <= threshold:
            y = avail.top() + eff_my
        elif abs((avail.bottom() + 1) - (y + self.height())) <= threshold:
            y = avail.bottom() + 1 - self.height() - eff_my
        self.clamp_to_screen(QPoint(x, y), margin=eff_mx if eff_mx == eff_my else margin)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key_Escape:
            self.hide()
            event.accept()
            return
        if key == Qt.Key_Space:
            self.toggle_pause_requested.emit()
            event.accept()
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            self.restore_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            self._press_global_pos = QPoint(gp)
            self._drag_moved = False
            self._suppress_next_release_click = False
            self._drag_offset = gp - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            if not self._drag_moved and self._press_global_pos is not None:
                threshold = max(4, int(QApplication.startDragDistance() or 4))
                if (gp - self._press_global_pos).manhattanLength() >= threshold:
                    self._drag_moved = True
            if self._drag_moved:
                target = gp - self._drag_offset
                self.clamp_to_screen(target, margin=0)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        was_left = event.button() == Qt.LeftButton
        was_pressed = self._drag_offset is not None
        was_moved = self._drag_moved
        suppressed = self._suppress_next_release_click
        self._drag_offset = None
        self._press_global_pos = None
        self._drag_moved = False
        self._suppress_next_release_click = False
        if was_pressed and was_moved:
            self.snap_to_screen_edge()
        elif was_left and was_pressed and not suppressed:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            if self.rect().contains(pos):
                self.trigger_resume()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self._suppress_next_release_click = True
        self.restore_requested.emit()
        event.accept()

    @staticmethod
    def _extract_drop_payload(md) -> tuple[list[str], str, str, int]:
        """Extract (local_paths, combined_text_payload, host_hint, url_count) from QMimeData."""
        if md is None:
            return ([], "", "", 0)
        local_paths: list[str] = []
        remote_urls: list[str] = []
        seen_paths: set[str] = set()
        seen_urls: set[str] = set()
        if md.hasUrls():
            for u in md.urls():
                if u.isLocalFile():
                    lp = u.toLocalFile()
                    if lp and lp not in seen_paths:
                        seen_paths.add(lp)
                        local_paths.append(lp)
                else:
                    raw_u = u.toString().strip()
                    if raw_u and raw_u not in seen_urls:
                        seen_urls.add(raw_u)
                        remote_urls.append(raw_u)
        raw_text = md.text().strip() if md.hasText() else ""
        lines: list[str] = list(remote_urls)
        if raw_text:
            for ln in raw_text.splitlines():
                s = ln.strip()
                if s and s not in seen_urls:
                    seen_urls.add(s)
                    lines.append(s)
        combined_text = "\n".join(lines).strip()
        url_items = [
            s
            for s in lines
            if s.lower().startswith(("http://", "https://", "magnet:", "ftp://", "ed2k://", "thunder://"))
        ]
        host_hint = ""
        if url_items:
            first_u = url_items[0]
            if first_u.lower().startswith("magnet:"):
                host_hint = "磁力链接"
            else:
                parsed = urlparse(first_u)
                host_hint = (parsed.netloc or parsed.scheme or "").strip()
        return (local_paths, combined_text, host_hint, len(url_items))

    def _clear_drop_feedback(self) -> None:
        if not _qt_valid(self):
            return
        self._drop_feedback_active = False
        self._refresh_status(force=True)
        self.apply_theme()

    def _show_drop_confirmation(self, title_txt: str, sub_txt: str) -> None:
        if not _qt_valid(self):
            return
        self._drop_feedback_active = True
        self.speed_lbl.setText(title_txt)
        self.sub_lbl.setText(sub_txt)
        self._set_badge("已接收", "ok")
        self.apply_theme()
        if motion_enabled(self):
            schedule_guarded_delay(self, 900, self._clear_drop_feedback, key="pill_drop_feedback")

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        paths, text_payload, host_hint, url_count = self._extract_drop_payload(event.mimeData())
        if paths or text_payload:
            self._drag_hover = True
            self._drop_feedback_active = False
            if _qt_valid(self.ring):
                self.ring.set_drag_hover(True)
            if paths:
                self.speed_lbl.setText("松手导入本地文件")
                sub = f"已选 {len(paths)} 个文件" if len(paths) > 1 else Path(paths[0]).name[:22]
                self.sub_lbl.setText(sub or "松手加入下载队列")
                self._set_badge("文件", "accent")
            else:
                self.speed_lbl.setText("松手立即加入下载")
                if url_count > 1:
                    sub = f"识别 {url_count} 条链接 · {host_hint[:14]}" if host_hint else f"识别 {url_count} 条下载链接"
                elif host_hint:
                    sub = f"识别链接 · {host_hint[:20]}"
                else:
                    sub = "松手解析并加入队列"
                self.sub_lbl.setText(sub)
                self._set_badge("投放", "accent")
            self.apply_theme()
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if self._drag_hover:
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._drag_hover = False
        if _qt_valid(self.ring):
            self.ring.set_drag_hover(False)
        self._refresh_status(force=True)
        self.apply_theme()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self._drag_hover = False
        if _qt_valid(self.ring):
            self.ring.set_drag_hover(False)
        paths, text_payload, host_hint, url_count = self._extract_drop_payload(event.mimeData())
        if paths:
            self.files_dropped.emit(paths)
            title = f"已导入 {len(paths)} 个文件" if len(paths) > 1 else "已接收本地文件"
            sub = Path(paths[0]).name[:22] if paths else "已加入下载队列"
            self._show_drop_confirmation(title, sub)
            event.acceptProposedAction()
            return
        if text_payload:
            self.text_dropped.emit(text_payload)
            if url_count > 1:
                sub = f"已接收 {url_count} 条链接"
            elif host_hint:
                sub = f"已接收 · {host_hint[:20]}"
            else:
                sub = "已接收下载链接"
            self._show_drop_confirmation("已加入下载队列", sub)
            event.acceptProposedAction()
            return
        self._refresh_status(force=True)
        self.apply_theme()
        super().dropEvent(event)


MiniPill = MiniFloatingPill


_WORKSPACE_HELP_CONTEXT: dict[str, tuple[str, str, str]] = {
    "cinema": (
        "当前工作台：影院（Ctrl+Shift+1）",
        "子导航：Ctrl+1 热映片库 · Ctrl+2 在线播放（需先选片） · Ctrl+3 追剧与历史 · Ctrl+4 免登片源",
        "首次操作示例：按 Ctrl+F 搜片点选播放；播放时支持 M 静音、B 书签、X/C/Z 倍速调节。",
    ),
    "live": (
        "当前工作台：直播（Ctrl+Shift+2）",
        "子导航：Ctrl+1 频道热播 · Ctrl+2 我的收藏 · Ctrl+3 源管理",
        "首次操作示例：左侧选择公开频道或按 Ctrl+3 导入 M3U 播放列表，播放时可按 M 静音。",
    ),
    "music": (
        "当前工作台：音乐（Ctrl+Shift+3）",
        "子导航：Ctrl+1 音乐下载（聚合多平台搜索与多档音质本地下载）",
        "首次操作示例：输入歌名、歌手或粘贴网易云 / QQ 音乐歌单链接，选好音质后点击下载即可。",
    ),
    "grab": (
        "当前工作台：采集（Ctrl+Shift+4）",
        "子导航：Ctrl+1 采集 · Ctrl+2 全网搜源 · Ctrl+3 网页嗅探 · Ctrl+4 传输 · Ctrl+5 订阅追更 · Ctrl+6 作品库",
        "首次操作示例：粘贴视频/网盘/磁力链接到采集框（自动识别提取码），点击开始加入传输队列。",
    ),
    "ebook": (
        "当前工作台：电子书（Ctrl+Shift+5）",
        "子导航：Ctrl+1 聚合书城 · Ctrl+2 离线书架 · Ctrl+3 正在阅读 · Ctrl+4 书源与导出",
        "首次操作示例：在离线书架导入 TXT/EPUB/PDF，阅读时可按 B 添加或切换书签。",
    ),
}


class QuickHelpOverlay(QFrame):
    """Animated single-page keyboard shortcuts & workspace-aware quick guide (F1)."""

    def __init__(self, host: QWidget):
        super().__init__(host)
        self.setObjectName("studioModalCard")
        self.setAccessibleName("快捷键与操作指引")
        self.setFocusPolicy(Qt.StrongFocus)
        self._host_ref = weakref.ref(host)
        self._prior_focus_ref: weakref.ReferenceType[QWidget] | None = None
        self._scrim = _BackdropScrim(host)
        self._scrim.clicked.connect(self.dismiss)
        attach_elevation(self, blur=32, y_offset=10, alpha=125)

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 14, 22, 14)
        root.setSpacing(8)

        head = QHBoxLayout()
        t = QLabel("快捷键与操作指引", self)
        t.setProperty("role", "title")
        self._title_lbl = t
        close_b = QPushButton("关闭 (Esc)", self)
        close_b.setProperty("tier", "ghost")
        close_b.setFocusPolicy(Qt.StrongFocus)
        close_b.setAccessibleName("关闭快捷键指引")
        close_b.setToolTip("关闭快捷键指引")
        close_b.setCursor(Qt.PointingHandCursor)
        close_b.clicked.connect(self.dismiss)
        self._close_btn = close_b
        head.addWidget(t, 1)
        head.addWidget(close_b)
        root.addLayout(head)

        ctx_box = QFrame(self)
        ctx_box.setObjectName("studioHelpContextBox")
        self._ctx_box = ctx_box
        ctx_lay = QVBoxLayout(ctx_box)
        ctx_lay.setContentsMargins(12, 8, 12, 8)
        ctx_lay.setSpacing(3)
        self._ws_title_lbl = QLabel("", ctx_box)
        self._ws_title_lbl.setProperty("role", "section")
        self._ws_sub_lbl = QLabel("", ctx_box)
        self._ws_sub_lbl.setProperty("role", "muted")
        self._ws_sub_lbl.setWordWrap(True)
        self._ws_tip_lbl = QLabel("", ctx_box)
        self._ws_tip_lbl.setProperty("role", "muted")
        self._ws_tip_lbl.setWordWrap(True)
        ctx_lay.addWidget(self._ws_title_lbl)
        ctx_lay.addWidget(self._ws_sub_lbl)
        ctx_lay.addWidget(self._ws_tip_lbl)
        root.addWidget(ctx_box)

        scroll = QScrollArea(self)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFocusPolicy(Qt.NoFocus)
        scroll.setStyleSheet("background: transparent; border: none;")
        self._scroll = scroll

        body = QWidget(scroll)
        body.setStyleSheet("background: transparent;")
        grid = QGridLayout(body)
        grid.setContentsMargins(0, 2, 4, 2)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(5)
        grid.setColumnStretch(1, 1)
        shortcuts = [
            ("Ctrl + Shift + 1 ~ 5", "切换五工作台（影院 / 直播 / 音乐 / 采集 / 电子书）"),
            ("Ctrl + 1 ~ 7", "切换当前工作台子导航（Ctrl+7 打开控制中心）"),
            ("Ctrl + K / Ctrl + F", "命令面板（>命令 @任务 #作品 !设置）/ 聚焦页内搜索"),
            ("M", "静音 / 取消静音（影院与直播播放器）"),
            ("B", "书签切换（影院时间点 / 电子书阅读书签）"),
            ("X / C / Z", "倍速调节（X 减速 · C 加速 · Z 重置 1.0x）"),
            ("F1 / Esc", "显示或关闭本快捷键帮助 / 关闭浮层、抽屉与大图"),
            ("F / Delete", "在作品库收藏 / 移入回收站"),
            ("双击网盘行", "加入传输队列，单击提取码可复制"),
        ]
        self._key_lbls: list[QLabel] = []
        self._desc_lbls: list[QLabel] = []
        for row, (k, desc) in enumerate(shortcuts):
            kl = QLabel(k, body)
            kl.setFont(_scaled_mono_font(self, 0.95, bold=True))
            kl.setProperty("role", "section")
            dl = QLabel(desc, body)
            dl.setProperty("role", "muted")
            dl.setWordWrap(True)
            grid.addWidget(kl, row, 0, Qt.AlignTop)
            grid.addWidget(dl, row, 1)
            self._key_lbls.append(kl)
            self._desc_lbls.append(dl)
        scroll.setWidget(body)
        self._grid_body = body
        root.addWidget(scroll, 1)

        foot = QLabel("提示：随时按 F1 或在 Ctrl+K 命令面板输入“快捷键”即可查看当前工作台指引。", self)
        foot.setProperty("role", "muted")
        foot.setWordWrap(True)
        self._foot_lbl = foot
        root.addWidget(foot)

        self._applied_theme_sig: tuple | None = None
        self._metrics_sig: tuple | None = None
        _bind_theme_changed(self, "apply_theme")
        self.refresh_context()
        self.apply_theme()
        self.hide()

    def apply_theme(self) -> None:
        if not _qt_valid(self):
            return
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_sig = (dpr, _theme_state_sig(), _ui_font_sig(self))
        if theme_sig == self._applied_theme_sig:
            return
        card_hex = studio_theme.token("card")
        card2_hex = studio_theme.token("card2")
        border_hex = studio_theme.token("border")
        hover_hex = studio_theme.token("hover")
        accent_hex = studio_theme.token("accent")

        card_text = _ensure_contrast(studio_theme.token("text"), card_hex)
        card_muted = _ensure_contrast(studio_theme.token("muted"), card_hex, fallback_hex=card_text)
        ctx_text = _ensure_contrast(studio_theme.token("text"), card2_hex)
        ctx_muted = _ensure_contrast(studio_theme.token("muted"), card2_hex, fallback_hex=ctx_text)

        _set_qss_if_changed(
            self._ctx_box,
            f"QFrame#studioHelpContextBox {{ background: {card2_hex}; border: 1px solid {border_hex}; border-radius: 10px; }}",
        )
        _set_qss_if_changed(self._title_lbl, f"color: {card_text}; background: transparent;")
        _set_qss_if_changed(self._ws_title_lbl, f"color: {ctx_text}; background: transparent;")
        _set_qss_if_changed(self._ws_sub_lbl, f"color: {ctx_muted}; background: transparent;")
        _set_qss_if_changed(self._ws_tip_lbl, f"color: {ctx_muted}; background: transparent;")
        _set_qss_if_changed(self._foot_lbl, f"color: {card_muted}; background: transparent;")

        btn_py = max(4, studio_theme.metric("btn_py"))
        btn_px = max(10, studio_theme.metric("btn_px"))
        _set_qss_if_changed(
            self._close_btn,
            f"QPushButton {{ background: transparent; color: {card_muted}; border: 1px solid transparent; "
            f"border-radius: 8px; padding: {btn_py}px {btn_px}px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {hover_hex}; color: {card_text}; }}"
            f"QPushButton:focus {{ border: 1.5px solid {accent_hex}; color: {card_text}; }}",
        )

        key_font = _scaled_mono_font(self, 0.95, bold=True)
        for kl in self._key_lbls:
            kl.setFont(key_font)
            _set_qss_if_changed(kl, f"color: {card_text}; background: transparent;")
        for dl in self._desc_lbls:
            _set_qss_if_changed(dl, f"color: {card_muted}; background: transparent;")

        self._applied_theme_sig = theme_sig
        self._sync_metrics_layout()
        if self.isVisible():
            self.place()
        self.update()

    def _sync_metrics_layout(self) -> None:
        if not _qt_valid(self):
            return
        self._title_lbl.ensurePolished()
        width_bucket = max(0, int(self.width()) // 64)
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        sig = (
            width_bucket,
            dpr,
            _theme_state_sig(),
            (round(float(self._title_lbl.font().pointSizeF()), 2), _ui_font_sig(self)),
        )
        if sig == self._metrics_sig:
            return
        btn_py = max(4, studio_theme.metric("btn_py"))
        close_h = _measure_text_height(self._close_btn.font(), self._close_btn.text())
        self._close_btn.setMinimumHeight(max(30, close_h + 2 * btn_py + 6))
        title_h = _measure_text_height(self._title_lbl.font(), self._title_lbl.text())
        self._title_lbl.setMinimumHeight(title_h + 2)
        for kl in self._key_lbls:
            kh = _measure_text_height(kl.font(), kl.text())
            kl.setMinimumHeight(kh + 2)
        self._metrics_sig = sig

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        et = event.type()
        dpr_ev = getattr(QEvent, "DevicePixelRatioChange", None)
        if et in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange) or (dpr_ev is not None and et == dpr_ev):
            self._sync_metrics_layout()
            if self.isVisible():
                self.place()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.dismiss()
            event.accept()
            return
        super().keyPressEvent(event)

    def refresh_context(self) -> None:
        host = self._host_ref()
        owner = host
        if owner is not None and _qt_valid(owner) and not hasattr(owner, "_current_workspace"):
            owner = owner.window()
        ws = str(getattr(owner, "_current_workspace", "cinema") or "cinema") if owner is not None else "cinema"
        title_txt, sub_txt, tip_txt = _WORKSPACE_HELP_CONTEXT.get(ws, _WORKSPACE_HELP_CONTEXT["cinema"])
        self._ws_title_lbl.setText(title_txt)
        self._ws_sub_lbl.setText(sub_txt)
        self._ws_tip_lbl.setText(tip_txt)

    def popup(self) -> None:
        if not _qt_valid(self):
            return
        fw = QApplication.focusWidget()
        if fw is not None and _qt_valid(fw) and fw is not self and not self.isAncestorOf(fw) and fw.isVisible():
            self._prior_focus_ref = weakref.ref(fw)
        self.refresh_context()
        self._sync_metrics_layout()
        self.place()
        self._scrim.fade_in()
        if motion_enabled(self.parentWidget()):
            end_r = self.geometry()
            start_r = QRect(end_r.x(), max(20, end_r.y() - 14), end_r.width(), end_r.height())
            self.setGeometry(start_r)
            self.show()
            self.raise_()
            animate_property(self, b"geometry", start_r, end_r, duration=195, curve=spring_curve(0.65))
        else:
            self.show()
            self.raise_()
        if _qt_valid(self._close_btn):
            self._close_btn.setFocus(Qt.OtherFocusReason)

    def toggle(self) -> None:
        if self.isVisible():
            self.dismiss()
        else:
            self.popup()

    def dismiss(self) -> None:
        if not _qt_valid(self):
            return
        if _qt_valid(self._scrim):
            self._scrim.fade_out()
        if motion_enabled(self) and self.isVisible():
            cur = self.geometry()
            end_r = QRect(cur.x(), max(16, cur.y() - 10), cur.width(), cur.height())

            def _hide_self() -> None:
                if _qt_valid(self):
                    self.hide()

            animate_property(self, b"geometry", cur, end_r, duration=115, curve=QEasingCurve.InCubic, on_finished=_hide_self)
        else:
            stop_animations_for(self)
            self.hide()
        ref = self._prior_focus_ref
        self._prior_focus_ref = None
        if ref is not None:
            prev = ref()
            try:
                if prev is not None and _qt_valid(prev) and prev.isVisible() and prev.isEnabled():
                    prev.setFocus(Qt.OtherFocusReason)
            except RuntimeError:
                pass

    def closeEvent(self, event) -> None:  # noqa: N802
        stop_animations_for(self)
        super().closeEvent(event)

    def place(self) -> None:
        p = self.parentWidget()
        if not _qt_valid(p):
            return
        if _qt_valid(self._scrim):
            self._scrim.setGeometry(0, 0, p.width(), p.height())
        max_w = max(280, p.width() - 32)
        w = min(660, max(min(440, max_w), p.width() - 72))
        w = min(w, max_w)
        self._grid_body.adjustSize()
        self.adjustSize()
        max_h = max(240, p.height() - 40)
        ideal_h = (
            self._title_lbl.sizeHint().height()
            + self._ctx_box.sizeHint().height()
            + self._grid_body.sizeHint().height()
            + self._foot_lbl.sizeHint().height()
            + 78
        )
        h = min(max_h, max(min(320, max_h), max(self.sizeHint().height(), ideal_h)))
        x = max(16, (p.width() - w) // 2)
        y = max(20, min((p.height() - h) // 2, max(20, p.height() - h - 16)))
        self.setGeometry(x, y, w, h)

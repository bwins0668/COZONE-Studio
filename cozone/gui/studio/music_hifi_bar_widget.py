"""Bottom player bar HiFi signal-purity telemetry capsule widget."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPalette, QPen
from PySide6.QtWidgets import QApplication, QPushButton, QSizePolicy, QWidget

from .motion import _qt_valid
from .theme import DARK_THEMES, STUDIO_THEMES, ensure_wcag_contrast, resolve_studio_theme, resolved_tokens, studio_theme
from .widgets import _bind_theme_changed

DEFAULT_HIFI_PILL_TOOLTIP = "打开 HiFi 声学控制台"
IDLE_HIFI_PILL_TEXT = "HiFi 控制台"
STANDBY_HIFI_PILL_TEXT = "HiFi 待机"
_BYPASS_DSP_LABELS = frozenset({"", "bypass", "bit_perfect_bypass", "off", "none"})
_IDLE_MODES = frozenset({"", "idle", "stopped", "none"})
_STANDBY_MODES = frozenset({"standby", "stopped", "paused"})
_RESOLVING_MODES = frozenset({"resolving", "loading", "buffering", "connecting"})
_ERROR_MODES = frozenset({"error", "failed", "retry"})
_DOP_MODES = frozenset({"dop", "dsd", "wasapi_dop"})
_SHARED_HIFI_MODES = frozenset({"wasapi_shared_hifi", "wasapi_shared", "shared", "hires"})


def _pick_telemetry_field(obj: Any, *keys: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for k in keys:
            if k in obj and obj[k] is not None:
                return obj[k]
        return default
    for k in keys:
        val = getattr(obj, k, None)
        if val is not None:
            return val
    return default


def format_rate_depth(sample_rate: int = 0, bit_depth: int = 0) -> str:
    """Format audio sample rate and bit depth into compact audiophile notation (e.g. ``96k/24b``)."""
    try:
        sr = max(0, int(sample_rate or 0))
    except (TypeError, ValueError):
        sr = 0
    try:
        bd = max(0, int(bit_depth or 0))
    except (TypeError, ValueError):
        bd = 0

    sr_part = ""
    if sr >= 1_000_000:
        sr_part = f"{sr / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    elif sr >= 1000:
        if sr % 1000 == 0:
            sr_part = f"{sr // 1000}k"
        else:
            sr_part = f"{sr / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    elif sr > 0:
        sr_part = f"{sr}Hz"

    bd_part = f"{bd}b" if bd > 0 else ""
    if sr_part and bd_part:
        return f"{sr_part}/{bd_part}"
    return sr_part or bd_part


def format_hifi_pill_state(
    mode: str,
    bit_perfect: bool,
    sample_rate: int = 0,
    bit_depth: int = 0,
    dsd_label: str = "",
    dsp_preset_label: str = "",
) -> tuple[str, str]:
    """Resolve ``(signal_kind, display_text)`` for the HiFi bottom bar pill."""
    norm_mode = str(mode or "").strip().lower()
    dsd_clean = str(dsd_label or "").strip()
    dsp_clean = str(dsp_preset_label or "").strip()
    dsp_active = bool(dsp_clean) and dsp_clean.lower() not in _BYPASS_DSP_LABELS
    spec = format_rate_depth(sample_rate, bit_depth)

    try:
        sr = max(0, int(sample_rate or 0))
    except (TypeError, ValueError):
        sr = 0
    try:
        bd = max(0, int(bit_depth or 0))
    except (TypeError, ValueError):
        bd = 0

    if norm_mode in _ERROR_MODES:
        return ("error", "待重试")

    if norm_mode in _RESOLVING_MODES:
        return ("standby", "音源解析中")

    if norm_mode in _STANDBY_MODES:
        return ("standby", STANDBY_HIFI_PILL_TEXT)

    if dsd_clean or norm_mode in _DOP_MODES:
        dsd_text = dsd_clean.upper() if dsd_clean.lower().startswith("dsd") else (dsd_clean or "DSD64")
        return ("dop", f"● DoP · {dsd_text}")

    if norm_mode == "idle" and not bit_perfect and not dsp_active:
        return ("idle", IDLE_HIFI_PILL_TEXT)

    if norm_mode in _IDLE_MODES and not bit_perfect and not dsp_active and not spec:
        return ("idle", IDLE_HIFI_PILL_TEXT)

    if dsp_active:
        short_dsp = dsp_clean if len(dsp_clean) <= 14 else (dsp_clean[:13].rstrip() + "…")
        if spec:
            return ("dsp", f"● DSP · {short_dsp} · {spec}")
        return ("dsp", f"● DSP · {short_dsp}")

    if bool(bit_perfect):
        if spec:
            return ("bit_perfect", f"● Bit-Perfect · {spec}")
        return ("bit_perfect", "● Bit-Perfect")

    if sr > 48000 or bd > 16 or norm_mode in _SHARED_HIFI_MODES:
        if spec:
            return ("shared_hires", f"● Hi-Res · {spec}")
        return ("shared_hires", "● Hi-Res")

    if spec:
        return ("pcm", f"● PCM · {spec}")

    if norm_mode in ("qt_multimedia", "qt"):
        return ("pcm", "● 标准输出")

    return ("idle", IDLE_HIFI_PILL_TEXT)


def _rgba_css(color_spec: str, alpha_0_255: int) -> str:
    col = QColor(color_spec)
    if not col.isValid():
        return "transparent"
    a = max(0, min(255, int(alpha_0_255)))
    return f"rgba({col.red()}, {col.green()}, {col.blue()}, {a})"


class HiFiStatusBarPill(QPushButton):
    """Compact audiophile signal-purity telemetry capsule for the bottom playback bar."""

    console_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(IDLE_HIFI_PILL_TEXT, parent)
        self.setObjectName("hifiStatusBarPill")
        self.setAccessibleName("HiFi 声学状态")
        self.setToolTip(DEFAULT_HIFI_PILL_TOOLTIP)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

        self._using_explicit_font: bool = False
        self._in_change_sync: bool = False
        self._last_qss: str = ""
        self._compact: bool = False
        self._theme_override: str | None = None
        self._signal_kind: str = "idle"
        self._display_text: str = IDLE_HIFI_PILL_TEXT
        self._signal_state: dict[str, Any] = {
            "mode": "idle",
            "bit_perfect": False,
            "sample_rate": 0,
            "bit_depth": 0,
            "dsd_label": "",
            "dsp_preset_label": "",
            "active": False,
            "playing": False,
            "error": False,
        }
        self._colors: dict[str, Any] = {}
        self._text_h: int = 16
        self._min_h: int = 30
        self._h_pad: int = 11
        self._v_pad: int = 5
        self._pref_w: int = 104
        self._min_w: int = 84

        self.clicked.connect(self.console_requested.emit)
        self._apply_default_font()
        _bind_theme_changed(self, "_on_studio_theme_changed")
        self.apply_theme()

    def _on_studio_theme_changed(self) -> None:
        self._theme_override = None
        self.apply_theme(None)

    @property
    def signal_kind(self) -> str:
        return self._signal_kind

    @property
    def signal_state(self) -> dict[str, Any]:
        return dict(self._signal_state)

    def resolved_colors(self) -> dict[str, Any]:
        """Return a copy of the currently resolved WCAG-checked semantic colors."""
        return dict(self._colors)

    def set_compact(self, compact: bool) -> None:
        """Toggle tighter horizontal padding for narrow bottom player bars."""
        want = bool(compact)
        if want != self._compact:
            self._compact = want
            self._sync_metrics()
            self._apply_qss()
            self.update()

    def setFont(self, font: QFont) -> None:  # noqa: N802
        self._using_explicit_font = True
        prev = self._in_change_sync
        self._in_change_sync = True
        try:
            super().setFont(font)
            self._sync_metrics()
            self._apply_qss()
            self.update()
        finally:
            self._in_change_sync = prev

    def _apply_default_font(self) -> None:
        app = QApplication.instance()
        base = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        pt = base.pointSizeF()
        if pt <= 0:
            pt = 9.0
        f = QFont(base)
        f.setPointSizeF(round(max(8.5, pt * 0.94), 2))
        f.setWeight(QFont.Weight.DemiBold)
        prev = self._in_change_sync
        self._in_change_sync = True
        try:
            super().setFont(f)
        finally:
            self._in_change_sync = prev

    def set_standby_state(self, text: str = "HiFi 待机", *, error: bool = False) -> None:
        """Immediately clear any active Bit-Perfect badge and enter a calm standby/resolving/retry state."""
        if not _qt_valid(self):
            return
        is_error = bool(error)
        clean_text = str(text or "").strip() or ("待重试" if is_error else STANDBY_HIFI_PILL_TEXT)
        self._signal_kind = "error" if is_error else "standby"
        self._display_text = clean_text
        self._signal_state = {
            "mode": "error" if is_error else "standby",
            "bit_perfect": False,
            "sample_rate": 0,
            "bit_depth": 0,
            "dsd_label": "",
            "dsp_preset_label": "",
            "active": False,
            "playing": False,
            "error": is_error,
        }
        self.setText(clean_text)
        self.setAccessibleDescription(clean_text)
        self._render_theme(self._theme_override)

    def set_signal_state(
        self,
        mode: str,
        bit_perfect: bool,
        sample_rate: int = 0,
        bit_depth: int = 0,
        dsd_label: str = "",
        dsp_preset_label: str = "",
        *,
        active: bool | None = None,
        playing: bool | None = None,
        error: bool = False,
        standby_text: str = "",
    ) -> None:
        """Update live signal telemetry label, semantic status tone, and DPI-safe geometry."""
        if not _qt_valid(self):
            return
        if error:
            self.set_standby_state(standby_text or "待重试", error=True)
            return
        if active is False or playing is False:
            self.set_standby_state(standby_text or STANDBY_HIFI_PILL_TEXT, error=False)
            return

        kind, text = format_hifi_pill_state(
            mode,
            bit_perfect,
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            dsd_label=dsd_label,
            dsp_preset_label=dsp_preset_label,
        )
        if kind in ("standby", "error"):
            self.set_standby_state(standby_text or text, error=(kind == "error"))
            return

        norm_mode = str(mode or "").strip().lower() or "idle"
        is_live = kind not in ("idle", "standby", "error")
        self._signal_state = {
            "mode": norm_mode,
            "bit_perfect": bool(bit_perfect) and kind == "bit_perfect",
            "sample_rate": int(sample_rate or 0) if is_live else 0,
            "bit_depth": int(bit_depth or 0) if is_live else 0,
            "dsd_label": str(dsd_label or "").strip() if is_live else "",
            "dsp_preset_label": str(dsp_preset_label or "").strip() if is_live else "",
            "active": is_live if active is None else bool(active),
            "playing": is_live if playing is None else bool(playing),
            "error": False,
        }
        self._signal_kind = kind
        self._display_text = text
        self.setText(text)
        self.setAccessibleDescription(text)
        self._render_theme(self._theme_override)

    def update_telemetry(
        self,
        telemetry: Any = None,
        *,
        mode: str | None = None,
        transport_mode: str | None = None,
        bit_perfect: bool | None = None,
        sample_rate: int | None = None,
        bit_depth: int | None = None,
        dsd_label: str | None = None,
        dsp_preset_label: str | None = None,
        active: bool | None = None,
        playing: bool | None = None,
        error: bool | None = None,
        standby_text: str | None = None,
        text: str | None = None,
    ) -> None:
        """Update pill from a telemetry dict/object or keyword args, clearing stale badges when inactive."""
        if not _qt_valid(self):
            return
        raw_error = error if error is not None else _pick_telemetry_field(telemetry, "error", "is_error", "failed")
        raw_active = active if active is not None else _pick_telemetry_field(telemetry, "active", "is_active")
        raw_playing = playing if playing is not None else _pick_telemetry_field(telemetry, "playing", "is_playing")
        raw_text = (
            standby_text
            if standby_text is not None
            else (
                text
                if text is not None
                else _pick_telemetry_field(telemetry, "standby_text", "status_text", "text", "error_text")
            )
        )
        state_str = str(_pick_telemetry_field(telemetry, "state", "playback_state", default="") or "").strip().lower()

        if bool(raw_error) or state_str in _ERROR_MODES:
            self.set_standby_state(str(raw_text or "").strip() or "待重试", error=True)
            return

        if raw_active is False or raw_playing is False or state_str in _STANDBY_MODES or state_str in _RESOLVING_MODES:
            fallback_txt = "音源解析中" if state_str in _RESOLVING_MODES else STANDBY_HIFI_PILL_TEXT
            self.set_standby_state(str(raw_text or "").strip() or fallback_txt, error=False)
            return

        if state_str == "idle":
            if raw_text:
                self.set_standby_state(str(raw_text).strip(), error=False)
            else:
                self.set_signal_state("idle", False)
            return

        raw_mode = (
            mode
            if mode is not None
            else (
                transport_mode
                if transport_mode is not None
                else _pick_telemetry_field(telemetry, "mode", "transport_mode")
            )
        )
        raw_bp = bit_perfect if bit_perfect is not None else _pick_telemetry_field(telemetry, "bit_perfect")
        raw_sr = (
            sample_rate
            if sample_rate is not None
            else _pick_telemetry_field(telemetry, "output_sample_rate", "source_sample_rate", "sample_rate")
        )
        raw_bd = bit_depth if bit_depth is not None else _pick_telemetry_field(telemetry, "bit_depth")
        raw_dsd = dsd_label if dsd_label is not None else _pick_telemetry_field(telemetry, "dsd_label")
        if not raw_dsd and bool(_pick_telemetry_field(telemetry, "dop_active", default=False)):
            src_fmt = str(_pick_telemetry_field(telemetry, "source_format", default="") or "").strip()
            raw_dsd = src_fmt.split()[0] if src_fmt.lower().startswith("dsd") else "DSD64"
        raw_dsp = (
            dsp_preset_label
            if dsp_preset_label is not None
            else _pick_telemetry_field(telemetry, "dsp_preset_label", "dsp_label")
        )

        norm_mode = str(raw_mode or "").strip().lower()
        sr_i = int(raw_sr or 0)
        bd_i = int(raw_bd or 0)
        dsd_s = str(raw_dsd or "").strip()
        dsp_s = str(raw_dsp or "").strip()
        dsp_active = bool(dsp_s) and dsp_s.lower() not in _BYPASS_DSP_LABELS

        if norm_mode in _ERROR_MODES:
            self.set_standby_state(str(raw_text or "").strip() or "待重试", error=True)
            return
        if norm_mode in _RESOLVING_MODES:
            self.set_standby_state(str(raw_text or "").strip() or "音源解析中", error=False)
            return
        if norm_mode in _STANDBY_MODES:
            self.set_standby_state(str(raw_text or "").strip() or STANDBY_HIFI_PILL_TEXT, error=False)
            return

        # Empty update or explicit bit_perfect=False with no active stream parameters clears stale Bit-Perfect.
        no_live_stream = sr_i <= 0 and bd_i <= 0 and not dsd_s and not dsp_active and norm_mode not in ("qt_multimedia", "qt")
        if (telemetry is None and raw_mode is None and raw_bp is None and no_live_stream) or (
            raw_bp is False and no_live_stream
        ):
            if norm_mode == "idle" and not raw_text:
                self.set_signal_state("idle", False)
            else:
                self.set_standby_state(str(raw_text or "").strip() or STANDBY_HIFI_PILL_TEXT, error=False)
            return

        self.set_signal_state(
            norm_mode or "idle",
            bool(raw_bp),
            sample_rate=sr_i,
            bit_depth=bd_i,
            dsd_label=dsd_s,
            dsp_preset_label=dsp_s,
            active=raw_active,
            playing=raw_playing,
            standby_text=str(raw_text or "").strip(),
        )

    def apply_theme(self, theme_key: str | None = None) -> None:
        """Apply semantic studio theme tokens with WCAG 2.1 >= 4.5:1 foreground contrast."""
        if not _qt_valid(self):
            return
        if theme_key is not None:
            raw = str(theme_key).strip().lower()
            norm = resolve_studio_theme(raw) if raw in ("dark", "light", "obsidian", "alabaster", "midnight", "paper", "warm_paper", "warm") else raw
            self._theme_override = norm if norm in STUDIO_THEMES else None
        else:
            self._theme_override = None
        self._render_theme(self._theme_override)

    def _render_theme(self, theme_key: str | None = None) -> None:
        if not _qt_valid(self):
            return
        th = theme_key or (studio_theme.name if studio_theme.name in STUDIO_THEMES else "obsidian")
        tokens = resolved_tokens(th, studio_theme.accent_key)

        role_map: dict[str, tuple[str, str, str, str]] = {
            "bit_perfect": ("ok_bg", "ok", "ok", "ok"),
            "dop": ("warn_bg", "warn", "warn", "warn"),
            "dsp": ("accent_bg", "accent", "accent", "accent"),
            "shared_hires": ("accent_bg", "text", "accent", "border_strong"),
            "pcm": ("card2", "text", "accent", "border_strong"),
            "standby": ("card2", "muted", "muted", "border_strong"),
            "error": ("err_bg", "err", "err", "err"),
            "idle": ("card2", "muted", "muted", "border_strong"),
        }
        bg_role, fg_role, dot_role, brd_role = role_map.get(self._signal_kind, role_map["idle"])
        bg_col = tokens[bg_role]
        hover_bg = tokens["hover"]
        pressed_bg = tokens["pressed"]
        fg_col = ensure_wcag_contrast(
            tokens[fg_role],
            (bg_col, hover_bg, pressed_bg),
            min_ratio=4.5,
            fallback_hex=tokens["text"],
        )
        dot_col = ensure_wcag_contrast(
            tokens[dot_role],
            (bg_col, hover_bg, pressed_bg),
            min_ratio=4.5,
            fallback_hex=fg_col,
        )
        border_base = tokens[brd_role]
        border_alpha = 165 if self._signal_kind in ("bit_perfect", "dop", "dsp") else 225
        border_css = _rgba_css(border_base, border_alpha)

        self._colors = {
            "theme": th,
            "is_dark": th in DARK_THEMES,
            "bg": bg_col,
            "fg": fg_col,
            "dot": dot_col,
            "border": border_base,
            "border_css": border_css,
            "hover_bg": hover_bg,
            "pressed_bg": pressed_bg,
            "hover_border": tokens["border_strong"],
            "focus_border": tokens["accent"],
            "sheen": tokens["text"],
        }

        pal = self.palette()
        pal.setColor(QPalette.Button, QColor(bg_col))
        pal.setColor(QPalette.ButtonText, QColor(fg_col))
        self.setPalette(pal)

        self._sync_metrics()
        self._apply_qss()
        self.update()

    def _body_text(self) -> str:
        txt = self.text() or self._display_text or IDLE_HIFI_PILL_TEXT
        if self._signal_kind not in ("idle", "standby", "error") and txt.startswith("● "):
            return txt[2:]
        return txt

    def _sync_metrics(self) -> None:
        if not _qt_valid(self):
            return
        fm = QFontMetrics(self.font())
        body = self._body_text()
        sample = f"{body} Bit-Perfect · 96k/24b HiFi 控制台 Agqy"
        text_h = max(int(fm.height()), int(fm.boundingRect(sample).height()))
        v_pad = max(5, round(text_h * 0.28))
        min_h = max(32, text_h + max(10, 2 * v_pad + 2))
        h_pad = max(8, round(text_h * (0.48 if self._compact else 0.64)))

        lead_w = max(7, round(text_h * 0.44))
        lead_gap = max(5, round(lead_w * 0.85))
        body_w = max(int(fm.horizontalAdvance(body)), int(fm.boundingRect(body).width()))
        pref_w = max(88, int(2 * h_pad + lead_w + lead_gap + body_w + 6))
        min_w = min(pref_w, max(78, int(2 * h_pad + lead_w + lead_gap + fm.horizontalAdvance("HiFi…") + 6)))

        self._text_h = text_h
        self._v_pad = v_pad
        self._h_pad = h_pad
        self._min_h = min_h
        self._pref_w = pref_w
        self._min_w = min_w

        if self.minimumHeight() != min_h:
            self.setMinimumHeight(min_h)
        if self.minimumWidth() != min_w:
            self.setMinimumWidth(min_w)
        self.updateGeometry()

    def _apply_qss(self) -> None:
        if not _qt_valid(self) or not self._colors:
            return
        c = self._colors
        rad = max(12, self._min_h // 2)
        qss = (
            f"QPushButton#hifiStatusBarPill {{ "
            f"background-color: {c['bg']}; "
            f"color: {c['fg']}; "
            f"border: 1px solid {c['border_css']}; "
            f"border-radius: {rad}px; "
            f"padding: {self._v_pad}px {self._h_pad}px; "
            f"text-align: center; "
            f"}}"
            f"QPushButton#hifiStatusBarPill:hover {{ "
            f"background-color: {c['hover_bg']}; "
            f"border-color: {c['hover_border']}; "
            f"}}"
            f"QPushButton#hifiStatusBarPill:pressed {{ "
            f"background-color: {c['pressed_bg']}; "
            f"border-color: {c['focus_border']}; "
            f"}}"
            f"QPushButton#hifiStatusBarPill:focus {{ "
            f"border: 1.5px solid {c['focus_border']}; "
            f"}}"
        )
        if qss == self._last_qss:
            return
        self._last_qss = qss
        prev = self._in_change_sync
        self._in_change_sync = True
        try:
            self.setStyleSheet(qss)
        finally:
            self._in_change_sync = prev

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._pref_w, self._min_h)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._min_w, self._min_h)

    def verify_no_clip(self) -> dict[str, bool]:
        """Verify DPI-safe vertical breathing room and non-empty horizontal layout."""
        fm = QFontMetrics(self.font())
        req_min_h = int(fm.height()) + 10
        cur_h = max(self.height(), self.minimumHeight())
        return {
            "min_height_ok": self.minimumHeight() >= req_min_h,
            "size_hint_height_ok": self.sizeHint().height() >= req_min_h,
            "rendered_height_ok": cur_h >= req_min_h,
            "tooltip_len_ok": len("".join(self.toolTip().split())) <= 20,
        }

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if self._in_change_sync:
            return
        et = event.type()
        dpr_ev = getattr(QEvent, "DevicePixelRatioChange", None)
        if et == QEvent.ApplicationFontChange and not self._using_explicit_font:
            self._apply_default_font()
        if et in (QEvent.FontChange, QEvent.ApplicationFontChange) or (
            dpr_ev is not None and et == dpr_ev
        ):
            self._in_change_sync = True
            try:
                self._sync_metrics()
                self._apply_qss()
                self.update()
            finally:
                self._in_change_sync = False
        elif et == QEvent.StyleChange:
            self._in_change_sync = True
            try:
                self._sync_metrics()
                self.update()
            finally:
                self._in_change_sync = False

    def paintEvent(self, event) -> None:  # noqa: N802
        if not self._colors:
            self.apply_theme()
        c = self._colors
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        w = float(self.width())
        h = float(self.height())
        inset = 1.0
        rect = QRectF(inset, inset, max(2.0, w - 2.0 * inset), max(2.0, h - 2.0 * inset))
        rad = rect.height() / 2.0

        is_pressed = self.isDown()
        is_hover = self.underMouse() and self.isEnabled()
        is_focus = self.hasFocus()

        bg_hex = c["pressed_bg"] if is_pressed else (c["hover_bg"] if is_hover else c["bg"])
        if is_focus:
            border_col = QColor(c["focus_border"])
            border_w = 1.5
        elif is_hover or is_pressed:
            border_col = QColor(c["hover_border"])
            border_w = 1.15
        else:
            border_col = QColor(c["border"])
            border_col.setAlpha(170 if self._signal_kind in ("bit_perfect", "dop", "dsp") else 185)
            border_w = 1.0

        p.setBrush(QColor(bg_hex))
        p.setPen(QPen(border_col, border_w))
        p.drawRoundedRect(rect, rad, rad)

        if c.get("is_dark") and not is_pressed:
            sheen = QColor(c["sheen"])
            s0 = QColor(sheen)
            s0.setAlpha(0)
            s1 = QColor(sheen)
            s1.setAlpha(28 if is_hover else 18)
            hi = QLinearGradient(rad, 0.0, max(rad + 1.0, w - rad), 0.0)
            hi.setColorAt(0.0, s0)
            hi.setColorAt(0.5, s1)
            hi.setColorAt(1.0, s0)
            p.setPen(QPen(hi, 1.0))
            p.drawLine(QPointF(rad, 1.6), QPointF(max(rad + 1.0, w - rad), 1.6))

        fm = QFontMetrics(self.font())
        p.setFont(self.font())
        body = self._body_text()
        pad_x = float(self._h_pad)
        lead_w = max(6.5, min(10.0, float(self._text_h) * 0.42))
        lead_gap = max(5.0, round(lead_w * 0.85))
        avail_w = max(8.0, w - 2.0 * pad_x)
        max_text_w = max(4.0, avail_w - lead_w - lead_gap)
        drawn_text = fm.elidedText(body, Qt.ElideRight, int(max_text_w))
        drawn_text_w = float(fm.horizontalAdvance(drawn_text))
        total_w = lead_w + lead_gap + drawn_text_w
        start_x = max(pad_x, (w - total_w) * 0.5)
        cy = h * 0.5

        if self._signal_kind in ("idle", "standby"):
            # Minimal 3-bar acoustic equalizer mark
            bar_col = QColor(c["fg"])
            p.setPen(Qt.NoPen)
            p.setBrush(bar_col)
            bw = max(1.4, lead_w * 0.22)
            step = max(2.2, lead_w * 0.36)
            heights = (lead_w * 0.52, lead_w * 0.96, lead_w * 0.68)
            for idx, bh in enumerate(heights):
                bx = start_x + idx * step
                p.drawRoundedRect(QRectF(bx, cy - bh * 0.5, bw, bh), bw * 0.5, bw * 0.5)
        else:
            dot_col = QColor(c["dot"])
            if self._signal_kind in ("bit_perfect", "dop"):
                halo = QColor(dot_col)
                halo.setAlpha(58 if c.get("is_dark") else 46)
                halo_d = lead_w + 4.0
                p.setPen(Qt.NoPen)
                p.setBrush(halo)
                p.drawEllipse(QRectF(start_x - 2.0, cy - halo_d * 0.5, halo_d, halo_d))
            p.setPen(Qt.NoPen)
            p.setBrush(dot_col)
            p.drawEllipse(QRectF(start_x, cy - lead_w * 0.5, lead_w, lead_w))

        text_x = start_x + lead_w + lead_gap
        text_rect = QRectF(text_x, 0.0, max(4.0, w - text_x - pad_x + 2.0), h)
        p.setPen(QColor(c["fg"]))
        p.drawText(text_rect, int(Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine), drawn_text)
        p.end()


__all__ = [
    "DEFAULT_HIFI_PILL_TOOLTIP",
    "HiFiStatusBarPill",
    "IDLE_HIFI_PILL_TEXT",
    "STANDBY_HIFI_PILL_TEXT",
    "format_hifi_pill_state",
    "format_rate_depth",
]

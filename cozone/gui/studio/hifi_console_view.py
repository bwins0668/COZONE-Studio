"""Audiophile HiFi Acoustic Console Drawer and Dialog for universal WASAPI/DoP/PEQ playback.

Provides:
* :class:`SignalPathGraphWidget`: custom QPainter 6-node horizontal signal-path topology
  with live spec subtitles and glowing Bit-Perfect passthrough indicator pill.
* :class:`PeqResponseCanvas`: live 20Hz-20kHz logarithmic Audio-EQ-Cookbook biquad
  frequency-response plot with 0dB baseline, interactive band handles, and safe negative
  preamp headroom readout.
* :class:`SpectralCutoffBar`: painted cutoff-frequency indicator (16kHz / 22kHz / 40kHz+).
* :class:`HiFiConsoleDrawer`: embeddable QFrame console hosting signal-path topology,
  hardware endpoint & transport controls, universal studio acoustic presets + 10-band
  PEQ sliders, and true lossless spectral authenticity card.
* :class:`HiFiConsoleDialog`: modal/popup QDialog wrapper forwarding all signals and APIs.
"""
from __future__ import annotations

import cmath
from dataclasses import dataclass
import math
from typing import Any, Mapping, Sequence

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QFontMetricsF,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .section_kit import build_thin_scrollbar_qss
from .theme import (
    DARK_THEMES,
    STUDIO_THEMES,
    _qss_svg_url,
    ensure_wcag_contrast,
    mono_font,
    resolve_studio_theme,
    resolved_tokens,
    studio_theme,
)
from .widgets import FlowLayout, _bind_theme_changed, apply_studio_chrome

__all__ = [
    "DEFAULT_PEQ_FREQS_HZ",
    "HIFI_CONSOLE_PRESETS",
    "TRANSPORT_MODES",
    "HiFiConsoleDialog",
    "HiFiConsoleDrawer",
    "PeqResponseCanvas",
    "SignalPathGraphWidget",
    "SpectralCutoffBar",
    "compute_peq_response_curve",
    "compute_safe_preamp_db",
]

DEFAULT_PEQ_FREQS_HZ: tuple[int, ...] = (31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)
_PEQ_FREQ_LABELS: tuple[str, ...] = ("31", "62", "125", "250", "500", "1k", "2k", "4k", "8k", "16k")

TRANSPORT_MODES: tuple[tuple[str, str], ...] = (
    ("wasapi_exclusive", "WASAPI 独占直通 (Bit-Perfect)"),
    ("wasapi_shared_hifi", "WASAPI 共享高解析"),
    ("qt_multimedia", "标准兼容模式"),
)
_VALID_TRANSPORT_MODES: frozenset[str] = frozenset(k for k, _ in TRANSPORT_MODES)

_USB_DAC_HINTS: tuple[str, ...] = (
    "xduoo",
    "ta-22",
    "ta22",
    "xmos",
    "usb audio",
    "dac",
    "es9038",
    "fiio",
    "topping",
    "smsl",
    "ifi",
    "chord",
    "rme",
    "cayin",
    "questyle",
)


@dataclass(frozen=True)
class _ConsolePresetSpec:
    preset_id: str
    label: str
    short_label: str
    subtitle: str
    bypass_dsp: bool
    recommended_unity_0db: bool
    crossfeed_enabled: bool
    crossfeed_strength: float
    gains_db: tuple[float, ...]


HIFI_CONSOLE_PRESETS: tuple[_ConsolePresetSpec, ...] = (
    _ConsolePresetSpec(
        preset_id="bit_perfect_bypass",
        label="原音直通",
        short_label="原音直通",
        subtitle="跳过全部 DSP 处理，原始码流直达 DAC 硬件，推荐配合功放旋钮 0dB 直通。",
        bypass_dsp=True,
        recommended_unity_0db=True,
        crossfeed_enabled=False,
        crossfeed_strength=0.0,
        gains_db=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    ),
    _ConsolePresetSpec(
        preset_id="hd490_producing_ref",
        label="开放式 · 天鹅绒校准",
        short_label="天鹅绒校准",
        subtitle="天鹅绒耳罩声学校准：补足极低频下潜，收敛 125Hz 驻波，增强 2kHz 人声清晰度与高频空气感。",
        bypass_dsp=False,
        recommended_unity_0db=False,
        crossfeed_enabled=False,
        crossfeed_strength=0.18,
        gains_db=(2.2, 0.8, -2.4, -0.8, 0.0, 0.4, 1.8, -0.4, -1.5, 1.1),
    ),
    _ConsolePresetSpec(
        preset_id="hd490_mixing_pleasure",
        label="开放式 · 织物监听",
        short_label="织物监听",
        subtitle="织物监听耳罩校准：保持平直中频与精准结像，补偿开放式大耳 31–62Hz 极低频滚降。",
        bypass_dsp=False,
        recommended_unity_0db=False,
        crossfeed_enabled=False,
        crossfeed_strength=0.18,
        gains_db=(4.2, 2.2, 0.8, 0.0, 0.0, 0.0, -0.3, -0.9, -1.0, 0.6),
    ),
    _ConsolePresetSpec(
        preset_id="hd490_ta22_tube_synergy",
        label="胆味 · 电子管协同",
        short_label="胆味协同",
        subtitle="电子管前级协同校准：整理 125–250Hz 暖厚叠加，拉开高频声场并启用轻度交叉馈送。",
        bypass_dsp=False,
        recommended_unity_0db=True,
        crossfeed_enabled=True,
        crossfeed_strength=0.22,
        gains_db=(1.2, 0.5, -1.7, -0.6, 0.3, 0.6, 0.9, 0.2, -0.6, 1.4),
    ),
    _ConsolePresetSpec(
        preset_id="classical_wide_stage",
        label="古典宽声场",
        short_label="古典宽声场",
        subtitle="突出大编制厅堂纵深与极高频泛音，低频保持克制，配合轻度交叉馈送改善头中效应。",
        bypass_dsp=False,
        recommended_unity_0db=False,
        crossfeed_enabled=True,
        crossfeed_strength=0.28,
        gains_db=(1.8, 1.0, -0.8, -0.4, 0.0, 0.2, 0.8, 1.2, 1.0, 1.8),
    ),
    _ConsolePresetSpec(
        preset_id="audiophile_vocal_intimate",
        label="发烧人声",
        short_label="发烧人声",
        subtitle="温和修饰 500Hz–2kHz 喉韵与口型密度，柔化 8kHz 齿音尖峰，突出近场人声质感。",
        bypass_dsp=False,
        recommended_unity_0db=False,
        crossfeed_enabled=False,
        crossfeed_strength=0.15,
        gains_db=(-0.5, 0.0, -1.0, 0.6, 1.2, 1.6, 1.8, 0.6, -0.8, 0.4),
    ),
    _ConsolePresetSpec(
        preset_id="custom_peq",
        label="自定义 10 段 PEQ",
        short_label="自定义 PEQ",
        subtitle="手动拖动 10 段频点推子或在频响曲线上直接微调，自动计算防削波安全前置增益。",
        bypass_dsp=False,
        recommended_unity_0db=False,
        crossfeed_enabled=False,
        crossfeed_strength=0.22,
        gains_db=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    ),
)

_PRESET_MAP: dict[str, _ConsolePresetSpec] = {p.preset_id: p for p in HIFI_CONSOLE_PRESETS}
_PRESET_ALIASES: dict[str, str] = {
    "open_velour_ref": "hd490_producing_ref",
    "open_fabric_studio": "hd490_mixing_pleasure",
    "tube_hybrid_synergy": "hd490_ta22_tube_synergy",
}
_PAD_MODES: tuple[tuple[str, str, str], ...] = (
    ("producing", "天鹅绒耳罩", "切换天鹅绒耳罩耦合"),
    ("mixing", "织物监听耳罩", "切换织物监听耳罩耦合"),
)
_VALID_PAD_MODES: frozenset[str] = frozenset(k for k, _, _ in _PAD_MODES)


def _pick_field(obj: Any, *keys: str, default: Any = None) -> Any:
    """Read the first present field from a dict or dataclass/object."""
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


def _looks_like_usb_dac(name: str) -> bool:
    low = str(name or "").strip().lower()
    if not low:
        return False
    return any(hint in low for hint in _USB_DAC_HINTS)


def _short_device_label(name: str, fallback: str = "系统默认 DAC") -> str:
    clean = str(name or "").strip()
    if not clean:
        return fallback
    if len(clean) > 22:
        return clean[:21].rstrip() + "…"
    return clean


def _format_rate_khz(sample_rate: int) -> str:
    sr = int(sample_rate or 0)
    if sr <= 0:
        return ""
    if sr >= 1_000_000:
        return f"{sr / 1_000_000.0:.1f}MHz"
    khz = sr / 1000.0
    if abs(khz - round(khz)) < 0.05:
        return f"{int(round(khz))}kHz"
    return f"{khz:.1f}kHz"


def _theme_tokens(theme_key: str | None) -> tuple[str, dict[str, str]]:
    if theme_key:
        name = theme_key if theme_key in STUDIO_THEMES else resolve_studio_theme(theme_key)
    else:
        name = studio_theme.name
    accent = studio_theme.accent_key if name == studio_theme.name else "cobalt"
    return name, resolved_tokens(name, accent)


def _safe_fg(fg: str, bg: str, *, min_ratio: float = 4.5) -> str:
    return ensure_wcag_contrast(fg, bg, min_ratio=min_ratio)


def _biquad_band_mag_db(
    center_hz: float,
    gain_db: float,
    freq_hz: float,
    *,
    q: float = 1.41,
    filter_type: str = "peaking",
    sample_rate: int = 96000,
) -> float:
    """Compute exact Audio-EQ-Cookbook biquad magnitude response in dB."""
    if abs(gain_db) < 1e-4:
        return 0.0
    fs = max(44100.0, float(sample_rate))
    f0 = max(10.0, min(fs * 0.45, float(center_hz)))
    f = max(10.0, min(fs * 0.49, float(freq_hz)))
    qv = max(0.35, float(q))
    a_lin = 10.0 ** (float(gain_db) / 40.0)
    w0 = 2.0 * math.pi * f0 / fs
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * qv)

    if filter_type == "lowshelf":
        sq = 2.0 * math.sqrt(a_lin) * alpha
        b0 = a_lin * ((a_lin + 1.0) - (a_lin - 1.0) * cos_w0 + sq)
        b1 = 2.0 * a_lin * ((a_lin - 1.0) - (a_lin + 1.0) * cos_w0)
        b2 = a_lin * ((a_lin + 1.0) - (a_lin - 1.0) * cos_w0 - sq)
        a0 = (a_lin + 1.0) + (a_lin - 1.0) * cos_w0 + sq
        a1 = -2.0 * ((a_lin - 1.0) + (a_lin + 1.0) * cos_w0)
        a2 = (a_lin + 1.0) + (a_lin - 1.0) * cos_w0 - sq
    elif filter_type == "highshelf":
        sq = 2.0 * math.sqrt(a_lin) * alpha
        b0 = a_lin * ((a_lin + 1.0) + (a_lin - 1.0) * cos_w0 + sq)
        b1 = -2.0 * a_lin * ((a_lin - 1.0) + (a_lin + 1.0) * cos_w0)
        b2 = a_lin * ((a_lin + 1.0) + (a_lin - 1.0) * cos_w0 - sq)
        a0 = (a_lin + 1.0) - (a_lin - 1.0) * cos_w0 + sq
        a1 = 2.0 * ((a_lin - 1.0) - (a_lin + 1.0) * cos_w0)
        a2 = (a_lin + 1.0) - (a_lin - 1.0) * cos_w0 - sq
    else:
        b0 = 1.0 + alpha * a_lin
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * a_lin
        a0 = 1.0 + alpha / a_lin
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / a_lin

    w = 2.0 * math.pi * f / fs
    z1 = cmath.exp(-1j * w)
    z2 = z1 * z1
    denom = a0 + a1 * z1 + a2 * z2
    if abs(denom) < 1e-12:
        return 0.0
    h = (b0 + b1 * z1 + b2 * z2) / denom
    return 20.0 * math.log10(max(1e-12, abs(h)))


def compute_peq_response_curve(
    gains_db: Sequence[float],
    *,
    freqs_hz: Sequence[int] = DEFAULT_PEQ_FREQS_HZ,
    points: int = 96,
    sample_rate: int = 96000,
) -> list[tuple[float, float]]:
    """Compute log-spaced 20Hz-20kHz composite PEQ frequency response curve."""
    n = max(16, int(points))
    log_min = math.log10(20.0)
    log_max = math.log10(20000.0)
    sample_freqs = [
        10.0 ** (log_min + (log_max - log_min) * (i / float(n - 1)))
        for i in range(n)
    ]
    active_bands: list[tuple[float, float, float, str]] = []
    total = min(len(freqs_hz), len(gains_db))
    for idx in range(total):
        g = float(gains_db[idx] or 0.0)
        if abs(g) < 1e-4:
            continue
        ftype = "lowshelf" if idx == 0 else ("highshelf" if idx == total - 1 else "peaking")
        q = 0.72 if ftype != "peaking" else 1.41
        active_bands.append((float(freqs_hz[idx]), g, q, ftype))

    if not active_bands:
        return [(f, 0.0) for f in sample_freqs]

    out: list[tuple[float, float]] = []
    for f in sample_freqs:
        total_db = 0.0
        for f0, g, q, ftype in active_bands:
            total_db += _biquad_band_mag_db(f0, g, f, q=q, filter_type=ftype, sample_rate=sample_rate)
        out.append((f, total_db))
    return out


def compute_safe_preamp_db(
    gains_db: Sequence[float],
    *,
    freqs_hz: Sequence[int] = DEFAULT_PEQ_FREQS_HZ,
    margin_db: float = 0.5,
) -> float:
    """Compute non-positive digital headroom preamp preventing inter-sample clipping."""
    curve = compute_peq_response_curve(gains_db, freqs_hz=freqs_hz, points=64)
    peak = max((db for _, db in curve), default=0.0)
    if peak <= 0.05:
        return 0.0
    return round(-(peak + max(0.0, float(margin_db))), 1)


class _ConsoleBadge(QLabel):
    """Token-driven WCAG-safe painted pill badge that respects explicit theme overrides."""

    def __init__(self, text: str = "", role: str = "accent", parent: QWidget | None = None):
        super().__init__(text, parent)
        self._role = role
        self._theme_key: str | None = None
        self._glow = False
        self.setAlignment(Qt.AlignCenter)
        self.setAttribute(Qt.WA_StyledBackground, False)
        f = QFont(self.font())
        f.setPointSizeF(8.5)
        f.setWeight(QFont.Weight.DemiBold)
        self.setFont(f)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)

    def set_badge(self, text: str, role: str | None = None, *, glow: bool | None = None) -> None:
        self.setText(str(text))
        if role is not None:
            self._role = role
        if glow is not None:
            self._glow = bool(glow)
        self.updateGeometry()
        self.update()

    def set_theme_key(self, theme_key: str | None) -> None:
        self._theme_key = theme_key
        self.update()

    def resolved_colors(self) -> tuple[str, str]:
        _name, t = _theme_tokens(self._theme_key)
        fg_map = {"ok": "ok", "warn": "warn", "err": "err", "accent": "accent", "muted": "muted"}
        bg_map = {"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg", "muted": "card2"}
        bg_hex = t[bg_map.get(self._role, "accent_bg")]
        fg_hex = _safe_fg(t[fg_map.get(self._role, "accent")], bg_hex, min_ratio=4.5)
        return fg_hex, bg_hex

    def sizeHint(self) -> QSize:  # noqa: N802
        fm = self.fontMetrics()
        extra = 28 if self._glow else 20
        w = fm.horizontalAdvance(self.text()) + extra
        h = max(22, fm.height() + 6)
        return QSize(max(36, w), h)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def paintEvent(self, _event) -> None:  # noqa: N802
        name, _t = _theme_tokens(self._theme_key)
        is_dark = name in DARK_THEMES
        fg_hex, bg_hex = self.resolved_colors()
        fg = QColor(fg_hex)
        bg = QColor(bg_hex)
        border = QColor(fg.red(), fg.green(), fg.blue(), 110 if self._glow else (64 if is_dark else 48))

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        rad = min(11.0, rect.height() * 0.5)
        p.setBrush(bg)
        p.setPen(QPen(border, 1.15 if self._glow else 0.9))
        p.drawRoundedRect(rect, rad, rad)

        if self._glow:
            dot_x = rect.left() + 10.0
            dot_y = rect.center().y()
            halo = QColor(fg)
            halo.setAlpha(65 if is_dark else 45)
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(QPointF(dot_x, dot_y), 5.2, 5.2)
            p.setBrush(fg)
            p.drawEllipse(QPointF(dot_x, dot_y), 2.7, 2.7)
            text_rect = rect.adjusted(16.0, 0.0, -6.0, 0.0)
        else:
            text_rect = rect.adjusted(6.0, 0.0, -6.0, 0.0)

        p.setPen(fg)
        p.setFont(self.font())
        elided = QFontMetrics(self.font()).elidedText(self.text(), Qt.ElideRight, max(12, int(text_rect.width())))
        p.drawText(text_rect, Qt.AlignCenter, elided)
        p.end()


class SignalPathGraphWidget(QWidget):
    """Custom QPainter 6-node horizontal signal-path purity topology graph."""

    NODE_TITLES: tuple[str, ...] = (
        "音源母带",
        "64-bit 解码",
        "DSP 直通/校准",
        "WASAPI 独占/共享",
        "DAC 硬件",
        "耳机终端",
    )

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._theme_key: str | None = None
        self._bit_perfect: bool = True
        self._dsp_active: bool = False
        self._dop_active: bool = False
        self._transport_mode: str = "wasapi_exclusive"
        self._status_pill_text: str = "Bit-Perfect 纯净直通"
        self._fallback_reason: str = ""
        self._nodes: list[dict[str, str]] = [
            {"title": "音源母带", "spec": "24bit/96kHz", "state": "pure"},
            {"title": "64-bit 解码", "spec": "64-bit Float", "state": "pure"},
            {"title": "DSP 直通/校准", "spec": "Bit-Perfect", "state": "pure"},
            {"title": "WASAPI 独占/共享", "spec": "WASAPI 独占", "state": "pure"},
            {"title": "DAC 硬件", "spec": "系统默认 DAC", "state": "pure"},
            {"title": "耳机终端", "spec": "参考监听终端", "state": "pure"},
        ]
        self.setMinimumHeight(104)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAccessibleName("音频信号链路拓扑图")

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(820, 110)

    def set_theme_key(self, theme_key: str | None) -> None:
        self._theme_key = theme_key
        self.update()

    @property
    def is_bit_perfect(self) -> bool:
        return self._bit_perfect

    @property
    def status_pill_text(self) -> str:
        return self._status_pill_text

    def nodes(self) -> list[dict[str, str]]:
        return [dict(n) for n in self._nodes]

    def set_path_state(
        self,
        *,
        source_spec: str = "24bit/96kHz",
        decode_spec: str = "64-bit Float",
        dsp_spec: str = "Bit-Perfect",
        transport_mode: str = "wasapi_exclusive",
        dac_label: str = "系统默认 DAC",
        headphone_label: str = "参考监听终端",
        bit_perfect: bool = True,
        dsp_active: bool = False,
        dop_active: bool = False,
        fallback_reason: str = "",
    ) -> None:
        self._transport_mode = (
            transport_mode if transport_mode in _VALID_TRANSPORT_MODES else "wasapi_exclusive"
        )
        self._bit_perfect = bool(bit_perfect)
        self._dsp_active = bool(dsp_active)
        self._dop_active = bool(dop_active)
        self._fallback_reason = str(fallback_reason or "").strip()

        if self._transport_mode == "wasapi_exclusive":
            transport_sub = "WASAPI 独占"
            transport_state = "pure" if self._bit_perfect else "active"
        elif self._transport_mode == "wasapi_shared_hifi":
            transport_sub = "WASAPI 共享"
            transport_state = "active"
        else:
            transport_sub = "标准兼容"
            transport_state = "muted"

        if self._bit_perfect:
            self._status_pill_text = "Bit-Perfect 纯净直通"
        elif self._transport_mode == "wasapi_exclusive" and self._dsp_active:
            self._status_pill_text = "高解析 DSP 校准"
        elif self._transport_mode == "wasapi_shared_hifi":
            self._status_pill_text = "WASAPI 共享高解析"
        else:
            self._status_pill_text = "标准兼容模式"

        base_state = "pure" if self._bit_perfect else ("active" if self._transport_mode != "qt_multimedia" else "muted")
        dsp_state = "pure" if not self._dsp_active and self._bit_perfect else ("dsp" if self._dsp_active else base_state)

        self._nodes = [
            {"title": self.NODE_TITLES[0], "spec": str(source_spec or "24bit/96kHz"), "state": base_state},
            {
                "title": self.NODE_TITLES[1],
                "spec": "DoP 1.1 直包" if self._dop_active else str(decode_spec or "64-bit Float"),
                "state": base_state,
            },
            {"title": self.NODE_TITLES[2], "spec": str(dsp_spec or "Bit-Perfect"), "state": dsp_state},
            {"title": self.NODE_TITLES[3], "spec": transport_sub, "state": transport_state},
            {"title": self.NODE_TITLES[4], "spec": str(dac_label or "系统默认 DAC"), "state": base_state},
            {"title": self.NODE_TITLES[5], "spec": str(headphone_label or "参考监听终端"), "state": base_state},
        ]
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        name, t = _theme_tokens(self._theme_key)
        is_dark = name in DARK_THEMES
        w, h = float(self.width()), float(self.height())
        if w < 120.0 or h < 60.0:
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        card_bg = t["card"]
        node_bg = t["card2"]
        border_col = QColor(t["border_strong"] if self._bit_perfect else t["border"])
        text_fg = QColor(_safe_fg(t["text"], node_bg, min_ratio=4.5))
        card_text_fg = QColor(_safe_fg(t["text"], card_bg, min_ratio=4.5))
        muted_fg = QColor(_safe_fg(t["muted"], node_bg, min_ratio=4.5))
        eyebrow_fg = QColor(_safe_fg(t["muted"], card_bg, min_ratio=4.5))
        accent_col = QColor(t["accent"])
        ok_col = QColor(t["ok"])
        warn_col = QColor(t["warn"])

        # Outer panel
        outer = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        p.setBrush(QColor(card_bg))
        p.setPen(QPen(border_col, 1.0))
        p.drawRoundedRect(outer, 12.0, 12.0)

        # Subtle Bit-Perfect ambient top sheen
        if self._bit_perfect:
            clip = QPainterPath()
            clip.addRoundedRect(outer.adjusted(1.0, 1.0, -1.0, -1.0), 11.0, 11.0)
            p.save()
            p.setClipPath(clip)
            glow = QRadialGradient(QPointF(w - 110.0, 14.0), max(160.0, w * 0.28))
            g0 = QColor(ok_col)
            g0.setAlpha(34 if is_dark else 20)
            g1 = QColor(ok_col)
            g1.setAlpha(0)
            glow.setColorAt(0.0, g0)
            glow.setColorAt(1.0, g1)
            p.setPen(Qt.NoPen)
            p.setBrush(glow)
            p.drawRect(QRectF(0.0, 0.0, w, 42.0))
            p.restore()

        # Header row: eyebrow on left, glowing status pill on right
        eyebrow_f = QFont(self.font())
        eyebrow_f.setPointSizeF(8.3)
        eyebrow_f.setWeight(QFont.Weight.DemiBold)
        p.setFont(eyebrow_f)
        p.setPen(eyebrow_fg)
        header_txt = "信号链路拓扑 · SIGNAL PATH"
        if self._fallback_reason:
            header_txt = f"信号链路 · {self._fallback_reason}"

        pill_f = QFont(self.font())
        pill_f.setPointSizeF(8.2)
        pill_f.setWeight(QFont.Weight.DemiBold)
        pill_fm = QFontMetricsF(pill_f)
        pill_w = min(w * 0.45, max(126.0, pill_fm.horizontalAdvance(self._status_pill_text) + 34.0))
        pill_h = 22.0
        pill_r = QRectF(w - pill_w - 12.0, 8.0, pill_w, pill_h)

        left_avail = max(40.0, pill_r.left() - 22.0)
        elided_hdr = QFontMetricsF(eyebrow_f).elidedText(header_txt, Qt.ElideRight, left_avail)
        p.drawText(QRectF(14.0, 8.0, left_avail, 22.0), Qt.AlignLeft | Qt.AlignVCenter, elided_hdr)

        # Draw status pill with Bit-Perfect glow
        if self._bit_perfect:
            pill_bg_hex = t["ok_bg"]
            pill_fg_hex = _safe_fg(t["ok"], pill_bg_hex, min_ratio=4.5)
            halo_c = QColor(t["ok"])
        elif self._dsp_active:
            pill_bg_hex = t["accent_bg"]
            pill_fg_hex = _safe_fg(t["accent"], pill_bg_hex, min_ratio=4.5)
            halo_c = QColor(t["accent"])
        else:
            pill_bg_hex = t["card2"]
            pill_fg_hex = _safe_fg(t["muted"], pill_bg_hex, min_ratio=4.5)
            halo_c = QColor(t["muted"])

        if self._bit_perfect:
            for expand, alpha in ((3.2, 34 if is_dark else 20), (1.6, 56 if is_dark else 34)):
                hc = QColor(halo_c)
                hc.setAlpha(alpha)
                p.setPen(Qt.NoPen)
                p.setBrush(hc)
                p.drawRoundedRect(
                    pill_r.adjusted(-expand, -expand, expand, expand),
                    (pill_h + expand * 2.0) * 0.5,
                    (pill_h + expand * 2.0) * 0.5,
                )

        p.setBrush(QColor(pill_bg_hex))
        pill_border = QColor(pill_fg_hex)
        pill_border.setAlpha(128 if self._bit_perfect else 72)
        p.setPen(QPen(pill_border, 1.1 if self._bit_perfect else 0.9))
        p.drawRoundedRect(pill_r, pill_h * 0.5, pill_h * 0.5)

        dot_c = QColor(pill_fg_hex)
        p.setPen(Qt.NoPen)
        p.setBrush(dot_c)
        p.drawEllipse(QPointF(pill_r.left() + 11.0, pill_r.center().y()), 3.0, 3.0)
        p.setPen(dot_c)
        p.setFont(pill_f)
        p.drawText(
            pill_r.adjusted(18.0, 0.0, -8.0, 0.0),
            Qt.AlignCenter,
            pill_fm.elidedText(self._status_pill_text, Qt.ElideRight, max(20.0, pill_r.width() - 26.0)),
        )

        # 6-node horizontal chain
        count = len(self._nodes)
        pad_x = 12.0
        top_y = 37.0
        node_h = max(50.0, h - top_y - 10.0)
        gap = 12.0 if w >= 720.0 else 8.0
        node_w = max(54.0, (w - 2.0 * pad_x - gap * (count - 1)) / float(count))

        title_f = QFont(self.font())
        title_f.setPointSizeF(8.3 if w >= 760.0 else 7.8)
        title_f.setWeight(QFont.Weight.DemiBold)
        title_fm = QFontMetricsF(title_f)

        spec_f = mono_font(7.8 if w >= 760.0 else 7.2, bold=False)
        spec_fm = QFontMetricsF(spec_f)

        for idx, node in enumerate(self._nodes):
            nx = pad_x + idx * (node_w + gap)
            nr = QRectF(nx, top_y, node_w, node_h)
            state = node.get("state", "pure")

            if state == "pure":
                edge_c = QColor(ok_col)
                edge_c.setAlpha(155 if is_dark else 135)
                dot_col = QColor(_safe_fg(t["ok"], node_bg, min_ratio=4.5))
            elif state == "dsp":
                edge_c = QColor(accent_col)
                edge_c.setAlpha(185 if is_dark else 160)
                dot_col = QColor(_safe_fg(t["accent"], node_bg, min_ratio=4.5))
            elif state == "active":
                edge_c = QColor(accent_col)
                edge_c.setAlpha(115 if is_dark else 105)
                dot_col = QColor(_safe_fg(t["accent"], node_bg, min_ratio=4.5))
            else:
                edge_c = QColor(t["border"])
                dot_col = QColor(_safe_fg(t["muted"], node_bg, min_ratio=4.5))

            p.setBrush(QColor(node_bg))
            p.setPen(QPen(edge_c, 1.15 if state in ("pure", "dsp") else 0.9))
            p.drawRoundedRect(nr, 8.0, 8.0)

            # Top accent bar + status dot
            p.setPen(Qt.NoPen)
            p.setBrush(dot_col)
            p.drawEllipse(QPointF(nr.left() + 9.5, nr.top() + 14.5), 2.8, 2.8)

            # Title line
            p.setFont(title_f)
            p.setPen(text_fg)
            title_avail = max(16.0, node_w - 22.0)
            t_txt = title_fm.elidedText(node["title"], Qt.ElideRight, title_avail)
            p.drawText(QRectF(nr.left() + 16.0, nr.top() + 6.0, title_avail, 18.0), Qt.AlignLeft | Qt.AlignVCenter, t_txt)

            # Spec subtitle
            p.setFont(spec_f)
            spec_col = dot_col if state == "dsp" else (card_text_fg if state == "pure" else muted_fg)
            spec_col = QColor(_safe_fg(spec_col.name(), node_bg, min_ratio=4.5))
            p.setPen(spec_col)
            spec_avail = max(16.0, node_w - 14.0)
            s_txt = spec_fm.elidedText(node["spec"], Qt.ElideRight, spec_avail)
            p.drawText(
                QRectF(nr.left() + 7.0, nr.top() + 25.0, spec_avail, max(16.0, node_h - 30.0)),
                Qt.AlignLeft | Qt.AlignVCenter,
                s_txt,
            )

            # Connector arrow to next node
            if idx < count - 1:
                x1 = nr.right() + 1.5
                x2 = nr.right() + gap - 1.5
                ym = nr.center().y()
                line_c = QColor(ok_col if self._bit_perfect else (accent_col if self._dsp_active else warn_col))
                line_c.setAlpha(185 if self._bit_perfect else 125)
                p.setPen(QPen(line_c, 1.5, Qt.SolidLine, Qt.RoundCap))
                p.drawLine(QPointF(x1, ym), QPointF(x2, ym))
                # Compact directional arrowhead
                p.drawLine(QPointF(x2 - 3.2, ym - 2.6), QPointF(x2, ym))
                p.drawLine(QPointF(x2 - 3.2, ym + 2.6), QPointF(x2, ym))

        p.end()


class PeqResponseCanvas(QWidget):
    """Interactive 20Hz-20kHz smooth PEQ frequency-response canvas with 0dB baseline & Preamp HUD."""

    band_dragged = Signal(int, float)

    _GRID_FREQS: tuple[tuple[int, str], ...] = (
        (20, "20"),
        (50, "50"),
        (100, "100"),
        (200, "200"),
        (500, "500"),
        (1000, "1k"),
        (2000, "2k"),
        (5000, "5k"),
        (10000, "10k"),
        (20000, "20k"),
    )

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._theme_key: str | None = None
        self._freqs_hz: tuple[int, ...] = DEFAULT_PEQ_FREQS_HZ
        self._gains_db: list[float] = [0.0] * len(DEFAULT_PEQ_FREQS_HZ)
        self._preamp_db: float = 0.0
        self._bypass: bool = True
        self._curve: list[tuple[float, float]] = compute_peq_response_curve(self._gains_db)
        self._dragging_band: int = -1
        self.setMinimumHeight(122)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setCursor(Qt.CrossCursor)
        self.setAccessibleName("PEQ 频响曲线画布")
        self.setToolTip("拖动频点调整增益")

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(780, 128)

    def set_theme_key(self, theme_key: str | None) -> None:
        self._theme_key = theme_key
        self.update()

    def set_response(
        self,
        gains_db: Sequence[float],
        *,
        preamp_db: float | None = None,
        bypass: bool = False,
    ) -> None:
        clean = [max(-12.0, min(12.0, float(v))) for v in gains_db][: len(self._freqs_hz)]
        while len(clean) < len(self._freqs_hz):
            clean.append(0.0)
        self._gains_db = clean
        self._bypass = bool(bypass)
        if self._bypass:
            self._curve = compute_peq_response_curve([0.0] * len(self._freqs_hz))
            self._preamp_db = 0.0
        else:
            self._curve = compute_peq_response_curve(self._gains_db, freqs_hz=self._freqs_hz)
            self._preamp_db = (
                float(preamp_db)
                if preamp_db is not None
                else compute_safe_preamp_db(self._gains_db, freqs_hz=self._freqs_hz)
            )
        self.update()

    @property
    def preamp_db(self) -> float:
        return self._preamp_db

    @property
    def curve_points(self) -> list[tuple[float, float]]:
        return list(self._curve)

    def _plot_rect(self) -> QRectF:
        return QRectF(40.0, 14.0, max(60.0, float(self.width()) - 56.0), max(40.0, float(self.height()) - 34.0))

    def _freq_to_x(self, freq_hz: float, pr: QRectF) -> float:
        lo = math.log10(20.0)
        hi = math.log10(20000.0)
        norm = (math.log10(max(20.0, min(20000.0, freq_hz))) - lo) / (hi - lo)
        return pr.left() + norm * pr.width()

    def _db_to_y(self, db: float, pr: QRectF) -> float:
        clamped = max(-12.0, min(12.0, float(db)))
        return pr.center().y() - (clamped / 12.0) * (pr.height() * 0.46)

    def _y_to_db(self, y: float, pr: QRectF) -> float:
        half = max(1.0, pr.height() * 0.46)
        raw = ((pr.center().y() - y) / half) * 12.0
        return round(max(-12.0, min(12.0, raw)), 1)

    def _nearest_band(self, pos: QPointF) -> int:
        pr = self._plot_rect()
        best_i = 0
        best_dx = 1e9
        for i, f0 in enumerate(self._freqs_hz):
            dx = abs(pos.x() - self._freq_to_x(float(f0), pr))
            if dx < best_dx:
                best_dx = dx
                best_i = i
        return best_i

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pr = self._plot_rect()
            if pr.adjusted(-8.0, -8.0, 8.0, 8.0).contains(event.position()):
                self._dragging_band = self._nearest_band(event.position())
                new_db = self._y_to_db(event.position().y(), pr)
                self.band_dragged.emit(self._dragging_band, new_db)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._dragging_band >= 0 and (event.buttons() & Qt.LeftButton):
            pr = self._plot_rect()
            new_db = self._y_to_db(event.position().y(), pr)
            self.band_dragged.emit(self._dragging_band, new_db)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._dragging_band = -1
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        name, t = _theme_tokens(self._theme_key)
        is_dark = name in DARK_THEMES
        w, h = float(self.width()), float(self.height())
        if w < 100.0 or h < 60.0:
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        bg_hex = t["input"]
        p.setBrush(QColor(bg_hex))
        p.setPen(QPen(QColor(t["border"]), 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), 10.0, 10.0)

        pr = self._plot_rect()
        axis_fg = QColor(_safe_fg(t["muted"], bg_hex, min_ratio=4.5))
        grid_c = QColor(t["divider"])
        grid_c.setAlpha(210 if is_dark else 190)
        axis_f = mono_font(7.4)
        p.setFont(axis_f)

        # Horizontal dB grid lines + 0dB baseline
        for db in (-12, -6, 0, 6, 12):
            y = self._db_to_y(float(db), pr)
            if db == 0:
                zero_c = QColor(t["border_strong"])
                p.setPen(QPen(zero_c, 1.25, Qt.DashLine))
                p.drawLine(QPointF(pr.left(), y), QPointF(pr.right(), y))
            else:
                p.setPen(QPen(grid_c, 0.8))
                p.drawLine(QPointF(pr.left(), y), QPointF(pr.right(), y))
            p.setPen(axis_fg)
            lbl = f"{db:+d}" if db != 0 else "0dB"
            p.drawText(QRectF(2.0, y - 8.0, 30.0, 16.0), Qt.AlignRight | Qt.AlignVCenter, lbl)

        # Vertical logarithmic frequency grid lines
        for f_hz, lbl in self._GRID_FREQS:
            x = self._freq_to_x(float(f_hz), pr)
            p.setPen(QPen(grid_c, 0.8))
            p.drawLine(QPointF(x, pr.top()), QPointF(x, pr.bottom()))
            p.setPen(axis_fg)
            p.drawText(QRectF(x - 18.0, pr.bottom() + 2.0, 36.0, 14.0), Qt.AlignCenter, lbl)

        # Frequency response curve & translucent fill to 0dB baseline
        zero_y = self._db_to_y(0.0, pr)
        curve_col = QColor(t["ok"] if self._bypass else t["accent"])
        curve_col = QColor(_safe_fg(curve_col.name(), bg_hex, min_ratio=4.5))

        if self._curve:
            line_path = QPainterPath()
            fill_path = QPainterPath()
            first_x = self._freq_to_x(self._curve[0][0], pr)
            first_y = self._db_to_y(self._curve[0][1], pr)
            line_path.moveTo(first_x, first_y)
            fill_path.moveTo(first_x, zero_y)
            fill_path.lineTo(first_x, first_y)

            for freq, db in self._curve[1:]:
                px = self._freq_to_x(freq, pr)
                py = self._db_to_y(db, pr)
                line_path.lineTo(px, py)
                fill_path.lineTo(px, py)

            last_x = self._freq_to_x(self._curve[-1][0], pr)
            fill_path.lineTo(last_x, zero_y)
            fill_path.closeSubpath()

            grad = QLinearGradient(0.0, pr.top(), 0.0, pr.bottom())
            c_top = QColor(curve_col)
            c_top.setAlpha(46 if is_dark else 34)
            c_mid = QColor(curve_col)
            c_mid.setAlpha(10)
            c_bot = QColor(curve_col)
            c_bot.setAlpha(36 if is_dark else 26)
            grad.setColorAt(0.0, c_top)
            grad.setColorAt(0.5, c_mid)
            grad.setColorAt(1.0, c_bot)
            p.setPen(Qt.NoPen)
            p.setBrush(grad)
            p.drawPath(fill_path)

            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(curve_col, 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(line_path)

        # Band node dots on the 10 PEQ centers
        for idx, f0 in enumerate(self._freqs_hz):
            g = 0.0 if self._bypass else self._gains_db[idx]
            bx = self._freq_to_x(float(f0), pr)
            by = self._db_to_y(g, pr)
            p.setPen(QPen(QColor(bg_hex), 1.4))
            p.setBrush(curve_col)
            p.drawEllipse(QPointF(bx, by), 3.3, 3.3)

        # Top-right HUD chip for Preamp / Bypass readout
        hud_txt = (
            "Bit-Perfect 旁路 · Preamp: 0.0 dB"
            if self._bypass
            else f"防削波 Preamp: {self._preamp_db:+.1f} dB"
        )
        hud_f = mono_font(7.8, bold=True)
        hud_fm = QFontMetricsF(hud_f)
        hud_w = min(pr.width() * 0.72, hud_fm.horizontalAdvance(hud_txt) + 18.0)
        hud_r = QRectF(pr.right() - hud_w - 4.0, pr.top() + 2.0, hud_w, 20.0)
        hud_bg = t["card"]
        hud_fg = _safe_fg(t["ok"] if self._bypass else t["text"], hud_bg, min_ratio=4.5)
        p.setBrush(QColor(hud_bg))
        p.setPen(QPen(QColor(t["border_strong"]), 0.9))
        p.drawRoundedRect(hud_r, 6.0, 6.0)
        p.setFont(hud_f)
        p.setPen(QColor(hud_fg))
        p.drawText(hud_r, Qt.AlignCenter, hud_fm.elidedText(hud_txt, Qt.ElideRight, max(20.0, hud_w - 10.0)))

        p.end()


class SpectralCutoffBar(QWidget):
    """Visual spectral cutoff meter marking 16kHz / 22kHz / 40kHz+ authenticity zones."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._theme_key: str | None = None
        self._cutoff_khz: float = 0.0
        self._verdict: str = "UNVERIFIED"
        self.setMinimumHeight(42)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAccessibleName("真无损频谱截止频率刻度")

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(420, 44)

    def set_theme_key(self, theme_key: str | None) -> None:
        self._theme_key = theme_key
        self.update()

    def set_measurement(self, cutoff_khz: float, verdict: str = "UNVERIFIED") -> None:
        self._cutoff_khz = max(0.0, float(cutoff_khz or 0.0))
        self._verdict = str(verdict or "UNVERIFIED").upper()
        self.update()

    @property
    def cutoff_khz(self) -> float:
        return self._cutoff_khz

    def cutoff_label(self) -> str:
        if self._cutoff_khz <= 0.1:
            return "未检测"
        if self._cutoff_khz >= 39.5:
            return f"40kHz+ ({self._cutoff_khz:.1f}kHz)"
        return f"{self._cutoff_khz:.1f}kHz"

    def paintEvent(self, _event) -> None:  # noqa: N802
        _name, t = _theme_tokens(self._theme_key)
        w, h = float(self.width()), float(self.height())
        if w < 100.0 or h < 28.0:
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        card_bg = t["card"]
        bar_r = QRectF(2.0, 6.0, w - 4.0, 12.0)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["track"]))
        p.drawRoundedRect(bar_r, 6.0, 6.0)

        # Fill proportional to cutoff up to 44kHz
        if self._cutoff_khz > 0.1:
            frac = max(0.05, min(1.0, self._cutoff_khz / 44.0))
            if self._verdict in ("TRUE_HIRES_MASTER", "TRUE_CD_LOSSLESS"):
                fill_tok = "ok"
            elif self._verdict in ("SUSPECT_TRANSCODED_LOSSY", "LOSSY_SOURCE"):
                fill_tok = "err"
            elif self._verdict == "UPSAMPLED_CD_IN_HIRES":
                fill_tok = "warn"
            else:
                fill_tok = "accent"
            p.setBrush(QColor(t[fill_tok]))
            p.drawRoundedRect(QRectF(bar_r.left(), bar_r.top(), bar_r.width() * frac, bar_r.height()), 6.0, 6.0)

        # Landmark ticks: 16kHz / 22kHz / 40kHz+
        f = mono_font(7.6)
        p.setFont(f)
        fm = QFontMetricsF(f)
        lbl_col = QColor(_safe_fg(t["muted"], card_bg, min_ratio=4.5))
        tick_col = QColor(t["border_strong"])
        landmarks = (
            (16.0 / 44.0, "16kHz 有损线"),
            (22.0 / 44.0, "22kHz CD"),
            (40.0 / 44.0, "40kHz+ Hi-Res"),
        )
        for idx, (frac, text) in enumerate(landmarks):
            tx = bar_r.left() + bar_r.width() * frac
            p.setPen(QPen(tick_col, 1.1))
            p.drawLine(QPointF(tx, bar_r.top() - 2.0), QPointF(tx, bar_r.bottom() + 2.0))
            p.setPen(lbl_col)
            box_w = max(72.0, fm.horizontalAdvance(text) + 8.0)
            if idx == len(landmarks) - 1:
                bx = max(0.0, min(w - box_w - 2.0, tx - box_w * 0.72))
                align = Qt.AlignRight | Qt.AlignVCenter
            else:
                bx = max(2.0, min(w - box_w - 2.0, tx - box_w * 0.5))
                align = Qt.AlignCenter
            p.drawText(QRectF(bx, bar_r.bottom() + 4.0, box_w, 16.0), align, text)

        p.end()


class HiFiConsoleDrawer(QFrame):
    """Audiophile Acoustic Console usable standalone or embedded in a Studio drawer."""

    config_changed = Signal(dict)
    device_selected = Signal(str)
    transport_mode_changed = Signal(str)
    verify_track_requested = Signal()
    open_reference_bench_requested = Signal()
    close_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("hifiConsoleRoot")
        self.setProperty("studioModal", True)

        self._active_theme: str | None = None
        self._syncing: bool = False
        self._endpoints: list[dict[str, Any]] = []
        self._selected_device_id: str = ""
        self._selected_device_name: str = "系统默认 DAC"
        self._transport_mode: str = "wasapi_exclusive"
        self._preset_id: str = "bit_perfect_bypass"
        self._pad_mode: str = "producing"
        self._band_gains_db: list[float] = [0.0] * len(DEFAULT_PEQ_FREQS_HZ)
        self._preamp_db: float = 0.0
        self._crossfeed_strength: float = 0.22
        self._telemetry: dict[str, Any] = {
            "source_format": "24bit/96kHz",
            "sample_rate": 96000,
            "bit_depth": 24,
            "device_label": "系统默认 DAC",
            "headphone_label": "参考监听终端",
            "decode_precision": "64-bit Float",
            "fallback_reason": "",
        }
        self._authenticity_report: dict[str, Any] = {}

        self._build_ui()
        _bind_theme_changed(self, "_on_studio_theme_changed")
        self.apply_theme(None)
        self._refresh_signal_path()
        self._refresh_peq_visuals()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header Bar
        self._header = QFrame(self)
        self._header.setObjectName("hifiConsoleHeader")
        hlay = QHBoxLayout(self._header)
        hlay.setContentsMargins(16, 12, 16, 10)
        hlay.setSpacing(10)

        self._icon_lbl = QLabel(self._header)
        self._icon_lbl.setFixedSize(30, 30)
        self._icon_lbl.setAlignment(Qt.AlignCenter)
        self._icon_lbl.setObjectName("hifiHeaderIcon")
        hlay.addWidget(self._icon_lbl)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(1)
        self.title_lbl = QLabel("HiFi 纯净声学控制台", self._header)
        self.title_lbl.setObjectName("hifiTitleLabel")
        title_col.addWidget(self.title_lbl)
        self.subtitle_lbl = QLabel("WASAPI 独占直通 · DoP 原生母带 · 64-bit 参数均衡", self._header)
        self.subtitle_lbl.setObjectName("hifiMutedLabel")
        title_col.addWidget(self.subtitle_lbl)
        hlay.addLayout(title_col, 1)

        self.header_status_badge = _ConsoleBadge("Bit-Perfect 纯净直通", "ok", self._header)
        self.header_status_badge.set_badge("Bit-Perfect 纯净直通", "ok", glow=True)
        hlay.addWidget(self.header_status_badge)

        self.reference_bench_btn = QPushButton("参考校验音轨", self._header)
        self.reference_bench_btn.setObjectName("hifiSecondaryBtn")
        self.reference_bench_btn.setCursor(Qt.PointingHandCursor)
        self.reference_bench_btn.setToolTip("打开声学参考校验音轨")
        self.reference_bench_btn.clicked.connect(self.open_reference_bench_requested.emit)
        hlay.addWidget(self.reference_bench_btn)

        self.close_btn = QPushButton("关闭", self._header)
        self.close_btn.setObjectName("hifiGhostBtn")
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setToolTip("关闭声学控制台")
        self.close_btn.clicked.connect(self.close_requested.emit)
        hlay.addWidget(self.close_btn)

        root.addWidget(self._header)

        # Scrollable Body
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("hifiConsoleScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self._body_host = QWidget(self._scroll)
        self._body_host.setObjectName("hifiConsoleBody")
        body = QVBoxLayout(self._body_host)
        body.setContentsMargins(16, 12, 16, 16)
        body.setSpacing(12)

        # 1. Signal-Path Purity Topology
        self.signal_path_graph = SignalPathGraphWidget(self._body_host)
        body.addWidget(self.signal_path_graph)

        # 2. Hardware Endpoint & Transport Section
        body.addWidget(self._build_hardware_card(self._body_host))

        # 3. Universal Acoustic Tuning & 10-Band PEQ Canvas
        body.addWidget(self._build_peq_card(self._body_host))

        # 4. True Lossless Spectral Authenticity Card
        body.addWidget(self._build_authenticity_card(self._body_host))

        body.addStretch(1)
        self._scroll.setWidget(self._body_host)
        root.addWidget(self._scroll, 1)

    def _make_card(self, parent: QWidget) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame(parent)
        card.setObjectName("hifiSectionCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)
        return card, lay

    def _build_hardware_card(self, parent: QWidget) -> QFrame:
        card, lay = self._make_card(parent)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        sec_lbl = QLabel("硬件端点与传输模式", card)
        sec_lbl.setObjectName("hifiSectionTitle")
        top.addWidget(sec_lbl)
        top.addStretch(1)

        self.usb_dac_badge = _ConsoleBadge("检测到外置 USB DAC · 推荐开启独占直通", "accent", card)
        self.usb_dac_badge.hide()
        top.addWidget(self.usb_dac_badge)
        lay.addLayout(top)

        # Output device row
        dev_row = QHBoxLayout()
        dev_row.setContentsMargins(0, 0, 0, 0)
        dev_row.setSpacing(10)
        dev_lbl = QLabel("输出设备", card)
        dev_lbl.setObjectName("hifiMutedLabel")
        dev_row.addWidget(dev_lbl)

        self.device_combo = QComboBox(card)
        self.device_combo.setObjectName("hifiCombo")
        self.device_combo.setAccessibleName("音频输出设备")
        self.device_combo.setToolTip("选择音频输出设备")
        self.device_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.device_combo.setMinimumHeight(32)
        self.device_combo.addItem("跟随系统默认输出", "")
        self.device_combo.currentIndexChanged.connect(self._on_device_combo_changed)
        dev_row.addWidget(self.device_combo, 1)

        self.device_spec_lbl = QLabel("24/32-bit · 最高 384kHz", card)
        self.device_spec_lbl.setObjectName("hifiMonoMuted")
        self.device_spec_lbl.setFont(mono_font(8.2))
        dev_row.addWidget(self.device_spec_lbl)
        lay.addLayout(dev_row)

        # Transport mode segmented row
        mode_wrap = QFrame(card)
        mode_wrap.setObjectName("hifiModeBar")
        mode_lay = QHBoxLayout(mode_wrap)
        mode_lay.setContentsMargins(4, 4, 4, 4)
        mode_lay.setSpacing(4)
        self._transport_group = QButtonGroup(self)
        self._transport_group.setExclusive(True)
        self.transport_buttons: dict[str, QPushButton] = {}
        mode_tips = {
            "wasapi_exclusive": "独占设备绕过系统混音",
            "wasapi_shared_hifi": "共享高解析输出不独占",
            "qt_multimedia": "标准系统混音兼容输出",
        }
        for key, label in TRANSPORT_MODES:
            btn = QPushButton(label, mode_wrap)
            btn.setObjectName("hifiModeBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(30)
            btn.setToolTip(mode_tips[key])
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            if key == self._transport_mode:
                btn.setChecked(True)
            self._transport_group.addButton(btn)
            btn.clicked.connect(lambda _c=False, k=key: self._on_transport_mode_clicked(k))
            mode_lay.addWidget(btn)
            self.transport_buttons[key] = btn
        lay.addWidget(mode_wrap)

        # Switches (FlowLayout prevents narrow/150% DPI clipping)
        sw_host = QWidget(card)
        sw_flow = FlowLayout(sw_host, margin=0, spacing=14)

        self.dop_switch = QCheckBox("DoP 原生 DSD 直出", sw_host)
        self.dop_switch.setObjectName("hifiCheck")
        self.dop_switch.setChecked(True)
        self.dop_switch.setCursor(Qt.PointingHandCursor)
        self.dop_switch.setToolTip("通过DoP封装直出DSD")
        self.dop_switch.toggled.connect(self._on_switch_toggled)
        sw_flow.addWidget(self.dop_switch)

        self.unity_volume_switch = QCheckBox("0dB 硬件音量直通（由功放旋钮控音）", sw_host)
        self.unity_volume_switch.setObjectName("hifiCheck")
        self.unity_volume_switch.setChecked(True)
        self.unity_volume_switch.setCursor(Qt.PointingHandCursor)
        self.unity_volume_switch.setToolTip("锁定0dB由功放旋钮调音")
        self.unity_volume_switch.toggled.connect(self._on_switch_toggled)
        sw_flow.addWidget(self.unity_volume_switch)

        self.gapless_switch = QCheckBox("无损无间隙连播 (Gapless)", sw_host)
        self.gapless_switch.setObjectName("hifiCheck")
        self.gapless_switch.setChecked(True)
        self.gapless_switch.setCursor(Qt.PointingHandCursor)
        self.gapless_switch.setToolTip("曲目间零停顿连续播放")
        self.gapless_switch.toggled.connect(self._on_switch_toggled)
        sw_flow.addWidget(self.gapless_switch)

        lay.addWidget(sw_host)
        return card

    def _build_peq_card(self, parent: QWidget) -> QFrame:
        card, lay = self._make_card(parent)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        sec_lbl = QLabel("声学校准与 10 段参数均衡 (PEQ)", card)
        sec_lbl.setObjectName("hifiSectionTitle")
        top.addWidget(sec_lbl)
        top.addStretch(1)

        self.preamp_label = QLabel("防削波 Preamp: 0.0 dB", card)
        self.preamp_label.setObjectName("hifiPreampBadge")
        self.preamp_label.setFont(mono_font(8.3, bold=True))
        top.addWidget(self.preamp_label)

        self.reset_eq_btn = QPushButton("归零复位", card)
        self.reset_eq_btn.setObjectName("hifiSecondaryBtn")
        self.reset_eq_btn.setCursor(Qt.PointingHandCursor)
        self.reset_eq_btn.setToolTip("恢复全部频点为0dB")
        self.reset_eq_btn.clicked.connect(self._on_reset_peq_clicked)
        top.addWidget(self.reset_eq_btn)
        lay.addLayout(top)

        # Preset pills in FlowLayout
        pill_host = QWidget(card)
        pill_flow = FlowLayout(pill_host, margin=0, spacing=6)
        self._preset_group = QButtonGroup(self)
        self._preset_group.setExclusive(True)
        self.preset_buttons: dict[str, QPushButton] = {}
        for spec in HIFI_CONSOLE_PRESETS:
            btn = QPushButton(spec.label, pill_host)
            btn.setObjectName("hifiPresetPill")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(28)
            btn.setToolTip(f"切换{spec.short_label}预设")
            if spec.preset_id == self._preset_id:
                btn.setChecked(True)
            self._preset_group.addButton(btn)
            btn.clicked.connect(lambda _c=False, pid=spec.preset_id: self._on_preset_clicked(pid))
            pill_flow.addWidget(btn)
            self.preset_buttons[spec.preset_id] = btn
        lay.addWidget(pill_host)

        # Pad acoustic coupling toggle row
        pad_host = QWidget(card)
        pad_flow = FlowLayout(pad_host, margin=0, spacing=6)
        self.pad_coupling_lbl = QLabel("耳罩声学耦合：", pad_host)
        self.pad_coupling_lbl.setObjectName("hifiMutedLabel")
        pad_flow.addWidget(self.pad_coupling_lbl)
        self._pad_group = QButtonGroup(self)
        self._pad_group.setExclusive(True)
        self.pad_buttons: dict[str, QPushButton] = {}
        for pad_key, pad_label, pad_tip in _PAD_MODES:
            pbtn = QPushButton(pad_label, pad_host)
            pbtn.setObjectName("hifiPresetPill")
            pbtn.setCheckable(True)
            pbtn.setCursor(Qt.PointingHandCursor)
            pbtn.setMinimumHeight(26)
            pbtn.setToolTip(pad_tip)
            if pad_key == self._pad_mode:
                pbtn.setChecked(True)
            self._pad_group.addButton(pbtn)
            pbtn.clicked.connect(lambda _c=False, pk=pad_key: self._on_pad_mode_clicked(pk))
            pad_flow.addWidget(pbtn)
            self.pad_buttons[pad_key] = pbtn
        lay.addWidget(pad_host)

        self.preset_note_lbl = QLabel(_PRESET_MAP[self._preset_id].subtitle, card)
        self.preset_note_lbl.setObjectName("hifiMutedLabel")
        self.preset_note_lbl.setWordWrap(True)
        lay.addWidget(self.preset_note_lbl)

        # Live painted 20Hz-20kHz PEQ Canvas
        self.peq_canvas = PeqResponseCanvas(card)
        self.peq_canvas.band_dragged.connect(self._on_canvas_band_dragged)
        lay.addWidget(self.peq_canvas)

        # 10 interactive compact band sliders
        sliders_frame = QFrame(card)
        sliders_frame.setObjectName("hifiSlidersStrip")
        s_row = QHBoxLayout(sliders_frame)
        s_row.setContentsMargins(8, 8, 8, 6)
        s_row.setSpacing(4)

        self.band_sliders: list[QSlider] = []
        self.band_value_labels: list[QLabel] = []
        self.band_freq_labels: list[QLabel] = []
        for idx, (freq_hz, freq_lbl) in enumerate(zip(DEFAULT_PEQ_FREQS_HZ, _PEQ_FREQ_LABELS)):
            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(3)
            col.setAlignment(Qt.AlignHCenter)

            val_lbl = QLabel("0.0", sliders_frame)
            val_lbl.setObjectName("hifiBandValue")
            val_lbl.setFont(mono_font(7.8))
            val_lbl.setAlignment(Qt.AlignCenter)
            val_lbl.setMinimumWidth(36)
            col.addWidget(val_lbl, 0, Qt.AlignHCenter)

            slider = QSlider(Qt.Vertical, sliders_frame)
            slider.setObjectName("hifiBandSlider")
            slider.setRange(-120, 120)
            slider.setSingleStep(1)
            slider.setPageStep(10)
            slider.setValue(0)
            slider.setFixedHeight(68)
            slider.setCursor(Qt.PointingHandCursor)
            slider.setAccessibleName(f"{freq_hz}Hz 增益")
            slider.setToolTip(f"调节{freq_lbl}Hz频段增益")
            slider.valueChanged.connect(lambda val, b_idx=idx: self._on_band_slider_changed(b_idx, val))
            col.addWidget(slider, 0, Qt.AlignHCenter)

            flbl = QLabel(freq_lbl, sliders_frame)
            flbl.setObjectName("hifiBandFreq")
            flbl.setFont(mono_font(7.8, bold=True))
            flbl.setAlignment(Qt.AlignCenter)
            col.addWidget(flbl, 0, Qt.AlignHCenter)

            s_row.addLayout(col, 1)
            self.band_sliders.append(slider)
            self.band_value_labels.append(val_lbl)
            self.band_freq_labels.append(flbl)
        lay.addWidget(sliders_frame)

        # Crossfeed + ReplayGain toggles
        dsp_sw_host = QWidget(card)
        dsp_flow = FlowLayout(dsp_sw_host, margin=0, spacing=16)

        self.crossfeed_switch = QCheckBox("音箱交叉馈送 (Crossfeed)", dsp_sw_host)
        self.crossfeed_switch.setObjectName("hifiCheck")
        self.crossfeed_switch.setChecked(False)
        self.crossfeed_switch.setCursor(Qt.PointingHandCursor)
        self.crossfeed_switch.setToolTip("模拟近场音箱自然声场")
        self.crossfeed_switch.toggled.connect(self._on_dsp_toggle_changed)
        dsp_flow.addWidget(self.crossfeed_switch)

        self.replaygain_switch = QCheckBox("EBU R128 响度对齐 (ReplayGain)", dsp_sw_host)
        self.replaygain_switch.setObjectName("hifiCheck")
        self.replaygain_switch.setChecked(False)
        self.replaygain_switch.setCursor(Qt.PointingHandCursor)
        self.replaygain_switch.setToolTip("按R128标准平衡曲目响度")
        self.replaygain_switch.toggled.connect(self._on_dsp_toggle_changed)
        dsp_flow.addWidget(self.replaygain_switch)

        lay.addWidget(dsp_sw_host)
        return card

    def _build_authenticity_card(self, parent: QWidget) -> QFrame:
        card, lay = self._make_card(parent)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        sec_lbl = QLabel("真无损频谱验真", card)
        sec_lbl.setObjectName("hifiSectionTitle")
        top.addWidget(sec_lbl)

        self.verdict_badge = _ConsoleBadge("待检测", "muted", card)
        top.addWidget(self.verdict_badge)
        top.addStretch(1)

        self.verify_btn = QPushButton("检测当前曲目真无损", card)
        self.verify_btn.setObjectName("hifiPrimaryBtn")
        self.verify_btn.setCursor(Qt.PointingHandCursor)
        self.verify_btn.setToolTip("分析当前曲目频谱与响度")
        self.verify_btn.clicked.connect(self.verify_track_requested.emit)
        top.addWidget(self.verify_btn)
        lay.addLayout(top)

        self.cutoff_bar = SpectralCutoffBar(card)
        lay.addWidget(self.cutoff_bar)

        badges_host = QWidget(card)
        badges_flow = FlowLayout(badges_host, margin=0, spacing=8)
        self.cutoff_badge = _ConsoleBadge("截止频率: --", "muted", badges_host)
        self.lufs_badge = _ConsoleBadge("LUFS: --", "muted", badges_host)
        self.dr_badge = _ConsoleBadge("DR: --", "muted", badges_host)
        self.true_peak_badge = _ConsoleBadge("True Peak: --", "muted", badges_host)
        for b in (self.cutoff_badge, self.lufs_badge, self.dr_badge, self.true_peak_badge):
            badges_flow.addWidget(b)
        lay.addWidget(badges_host)

        self.auth_summary_lbl = QLabel("点击「检测当前曲目真无损」可分析高频截止线（16kHz / 22kHz / 40kHz+）与 EBU R128 响度。", card)
        self.auth_summary_lbl.setObjectName("hifiMutedLabel")
        self.auth_summary_lbl.setWordWrap(True)
        lay.addWidget(self.auth_summary_lbl)

        return card

    # ------------------------------------------------------------------
    # Theme Styling (100% token-driven, ZERO #hex literals, WCAG >= 4.5:1)
    # ------------------------------------------------------------------
    def _on_studio_theme_changed(self) -> None:
        self.apply_theme(None)

    def apply_theme(self, theme_key: str | None = None) -> None:
        """Apply one of the 4 Studio themes ('obsidian', 'midnight', 'alabaster', 'paper') or active theme."""
        resolved_name, t = _theme_tokens(theme_key)
        self._active_theme = resolved_name

        bg = t["bg"]
        surface = t["surface"]
        card = t["card"]
        card2 = t["card2"]
        inp = t["input"]
        border = t["border"]
        border_strong = t["border_strong"]
        divider = t["divider"]
        hover = t["hover"]
        pressed = t["pressed"]
        sel = t["sel"]
        accent = t["accent"]
        accent_bg = t["accent_bg"]
        track = t["track"]
        menu_bg = t["menu"]

        text_on_surface = _safe_fg(t["text"], surface, min_ratio=4.5)
        text_on_card = _safe_fg(t["text"], card, min_ratio=4.5)
        text_on_card2 = _safe_fg(t["text"], card2, min_ratio=4.5)
        text_on_inp = _safe_fg(t["text"], inp, min_ratio=4.5)
        muted_on_surface = _safe_fg(t["muted"], surface, min_ratio=4.5)
        muted_on_card = _safe_fg(t["muted"], card, min_ratio=4.5)
        muted_on_inp = _safe_fg(t["muted"], inp, min_ratio=4.5)
        accent_fg_safe = _safe_fg(t["accent_fg"], accent, min_ratio=4.5)
        accent_on_card = _safe_fg(accent, card, min_ratio=4.5)
        preamp_fg = _safe_fg(t["text"], accent_bg, min_ratio=4.5)

        scroll_qss = build_thin_scrollbar_qss(resolved_name, thickness=6, scope="QScrollArea#hifiConsoleScroll")
        check_url = _qss_svg_url("check", accent_fg_safe, stroke=2.8)
        chev_url = _qss_svg_url("chevron_down", muted_on_inp, stroke=2.2)
        chk_img_qss = f' image: url("{check_url}");' if check_url else ""
        combo_arrow_qss = (
            f'QComboBox#hifiCombo::drop-down {{ subcontrol-origin: padding; subcontrol-position: top right; border: none; width: 24px; background: transparent; }}\n'
            f'QComboBox#hifiCombo::down-arrow {{ image: url("{chev_url}"); width: 12px; height: 12px; }}\n'
            if chev_url else ""
        )
        qss = (
            f"QFrame#hifiConsoleRoot {{ background: {bg}; color: {text_on_card}; border: none; }}\n"
            f"QWidget#hifiConsoleBody {{ background: {bg}; }}\n"
            f"QFrame#hifiConsoleHeader {{ background: {surface}; border-bottom: 1px solid {divider}; }}\n"
            f"QLabel#hifiHeaderIcon {{ background: {card2}; border: 1px solid {border_strong}; border-radius: 8px; }}\n"
            f"QLabel#hifiTitleLabel {{ color: {text_on_surface}; font-size: 13pt; font-weight: 700; background: transparent; }}\n"
            f"QLabel#hifiSectionTitle {{ color: {text_on_card}; font-size: 10.2pt; font-weight: 600; background: transparent; }}\n"
            f"QLabel#hifiMutedLabel {{ color: {muted_on_card}; font-size: 8.8pt; background: transparent; }}\n"
            f"QFrame#hifiConsoleHeader QLabel#hifiMutedLabel {{ color: {muted_on_surface}; }}\n"
            f"QLabel#hifiMonoMuted {{ color: {muted_on_card}; background: transparent; }}\n"
            f"QLabel#hifiPreampBadge {{ background: {accent_bg}; color: {preamp_fg}; border: 1px solid {border_strong}; border-radius: 7px; padding: 3px 9px; }}\n"
            f"QFrame#hifiSectionCard {{ background: {card}; border: 1px solid {border}; border-radius: 12px; }}\n"
            f"QFrame#hifiModeBar {{ background: {inp}; border: 1px solid {border}; border-radius: 9px; }}\n"
            f"QPushButton#hifiModeBtn {{ background: transparent; color: {muted_on_inp}; border: 1px solid transparent; border-radius: 7px; padding: 5px 10px; font-weight: 500; }}\n"
            f"QPushButton#hifiModeBtn:hover {{ background: {hover}; color: {text_on_card2}; }}\n"
            f"QPushButton#hifiModeBtn:checked {{ background: {accent}; color: {accent_fg_safe}; border: 1px solid {accent}; font-weight: 600; }}\n"
            f"QPushButton#hifiPresetPill {{ background: {card2}; color: {text_on_card2}; border: 1px solid {border}; border-radius: 13px; padding: 4px 14px; font-size: 8.8pt; font-weight: 600; }}\n"
            f"QPushButton#hifiPresetPill:hover {{ background: {hover}; border-color: {border_strong}; }}\n"
            f"QPushButton#hifiPresetPill:checked {{ background: {accent}; color: {accent_fg_safe}; border-color: {accent}; font-weight: 600; }}\n"
            f"QPushButton#hifiPrimaryBtn {{ background: {accent}; color: {accent_fg_safe}; border: 1px solid {accent}; border-radius: 8px; padding: 6px 14px; font-weight: 600; }}\n"
            f"QPushButton#hifiPrimaryBtn:hover {{ background: {t['accent_hover']}; border-color: {t['accent_hover']}; }}\n"
            f"QPushButton#hifiPrimaryBtn:pressed {{ background: {t['accent_pressed']}; }}\n"
            f"QPushButton#hifiSecondaryBtn {{ background: {card2}; color: {text_on_card2}; border: 1px solid {border_strong}; border-radius: 8px; padding: 5px 11px; font-weight: 500; }}\n"
            f"QPushButton#hifiSecondaryBtn:hover {{ background: {hover}; border-color: {accent_on_card}; }}\n"
            f"QPushButton#hifiGhostBtn {{ background: transparent; color: {muted_on_surface}; border: 1px solid transparent; border-radius: 8px; padding: 5px 10px; font-weight: 500; }}\n"
            f"QPushButton#hifiGhostBtn:hover {{ background: {hover}; color: {text_on_surface}; }}\n"
            f"QComboBox#hifiCombo {{ background: {inp}; color: {text_on_inp}; border: 1px solid {border_strong}; border-radius: 8px; padding: 5px 28px 5px 10px; }}\n"
            f"QComboBox#hifiCombo:focus {{ border-color: {accent}; }}\n"
            f"{combo_arrow_qss}"
            f"QComboBox#hifiCombo QAbstractItemView {{ background: {menu_bg}; color: {text_on_card}; border: 1px solid {border_strong}; selection-background-color: {sel}; selection-color: {text_on_card}; }}\n"
            f"QCheckBox#hifiCheck {{ color: {text_on_card}; spacing: 7px; background: transparent; font-size: 9pt; }}\n"
            f"QCheckBox#hifiCheck::indicator {{ width: 15px; height: 15px; border-radius: 4px; border: 1.5px solid {border_strong}; background: {inp}; }}\n"
            f"QCheckBox#hifiCheck::indicator:checked {{ background: {accent}; border-color: {accent};{chk_img_qss} }}\n"
            f"QFrame#hifiSlidersStrip {{ background: {inp}; border: 1px solid {border}; border-radius: 10px; }}\n"
            f"QLabel#hifiBandValue {{ color: {muted_on_inp}; background: transparent; }}\n"
            f"QLabel#hifiBandFreq {{ color: {text_on_inp}; background: transparent; }}\n"
            f"QSlider#hifiBandSlider::groove:vertical {{ width: 4px; background: {track}; border-radius: 2px; }}\n"
            f"QSlider#hifiBandSlider::add-page:vertical {{ width: 4px; background: {accent}; border-radius: 2px; }}\n"
            f"QSlider#hifiBandSlider::sub-page:vertical {{ width: 4px; background: {track}; border-radius: 2px; }}\n"
            f"QSlider#hifiBandSlider::handle:vertical {{ height: 11px; width: 14px; margin: 0 -5px; border-radius: 5px; background: {card}; border: 2px solid {accent}; }}\n"
            f"QSlider#hifiBandSlider::handle:vertical:hover {{ background: {pressed}; }}\n"
            f"{scroll_qss}"
        )
        self.setStyleSheet(qss)

        # Update header icon & custom painted widgets
        self._icon_lbl.setPixmap(studio_theme.pixmap("headphones", color_override=accent_on_card, size=17))
        self.signal_path_graph.set_theme_key(resolved_name)
        self.peq_canvas.set_theme_key(resolved_name)
        self.cutoff_bar.set_theme_key(resolved_name)
        for badge in (
            self.header_status_badge,
            self.usb_dac_badge,
            self.verdict_badge,
            self.cutoff_badge,
            self.lufs_badge,
            self.dr_badge,
            self.true_peak_badge,
        ):
            badge.set_theme_key(resolved_name)

    def resolved_theme_palette(self) -> dict[str, str]:
        """Return resolved semantic foreground/background pairs for contrast auditing."""
        _name, t = _theme_tokens(self._active_theme)
        return {
            "surface_bg": t["surface"],
            "surface_text": _safe_fg(t["text"], t["surface"], min_ratio=4.5),
            "surface_muted": _safe_fg(t["muted"], t["surface"], min_ratio=4.5),
            "card_bg": t["card"],
            "card_text": _safe_fg(t["text"], t["card"], min_ratio=4.5),
            "card_muted": _safe_fg(t["muted"], t["card"], min_ratio=4.5),
            "card2_bg": t["card2"],
            "card2_text": _safe_fg(t["text"], t["card2"], min_ratio=4.5),
            "input_bg": t["input"],
            "input_text": _safe_fg(t["text"], t["input"], min_ratio=4.5),
            "accent_bg": t["accent"],
            "accent_fg": _safe_fg(t["accent_fg"], t["accent"], min_ratio=4.5),
            "ok_bg": t["ok_bg"],
            "ok_fg": _safe_fg(t["ok"], t["ok_bg"], min_ratio=4.5),
            "warn_bg": t["warn_bg"],
            "warn_fg": _safe_fg(t["warn"], t["warn_bg"], min_ratio=4.5),
            "err_bg": t["err_bg"],
            "err_fg": _safe_fg(t["err"], t["err_bg"], min_ratio=4.5),
        }

    # ------------------------------------------------------------------
    # Public Setters & Getters
    # ------------------------------------------------------------------
    def set_endpoints(self, endpoints: Sequence[Any]) -> None:
        """Populate hardware output devices and auto-show USB DAC badge when detected."""
        normalized: list[dict[str, Any]] = []
        for ep in endpoints or ():
            dev_id = str(_pick_field(ep, "device_id", "id", default="") or "")
            name = str(_pick_field(ep, "display_name", "name", "label", default="") or "").strip()
            if not name:
                continue
            is_def = bool(_pick_field(ep, "is_default", default=False))
            usb_flag = _pick_field(ep, "is_usb_dac", default=None)
            is_usb = bool(usb_flag) if usb_flag is not None else _looks_like_usb_dac(name)
            rates = tuple(int(r) for r in (_pick_field(ep, "native_sample_rates", default=()) or ()) if int(r) > 0)
            max_bits = int(_pick_field(ep, "max_bit_depth", default=24) or 24)
            excl = bool(_pick_field(ep, "supports_exclusive", default=True))
            normalized.append(
                {
                    "device_id": dev_id,
                    "display_name": name,
                    "is_default": is_def,
                    "is_usb_dac": is_usb,
                    "native_sample_rates": rates,
                    "max_bit_depth": max_bits,
                    "supports_exclusive": excl,
                }
            )

        self._endpoints = normalized
        prev_id = self._selected_device_id

        self._syncing = True
        try:
            self.device_combo.clear()
            if not normalized:
                self.device_combo.addItem("跟随系统默认输出", "")
                self._selected_device_id = ""
                self._selected_device_name = "系统默认 DAC"
            else:
                matched_prev = -1
                usb_idx = -1
                default_idx = -1
                for idx, item in enumerate(normalized):
                    tag = " [USB DAC]" if item["is_usb_dac"] else (" [默认]" if item["is_default"] else "")
                    self.device_combo.addItem(f"{item['display_name']}{tag}", item["device_id"])
                    if prev_id and item["device_id"] == prev_id and matched_prev < 0:
                        matched_prev = idx
                    if item["is_usb_dac"] and usb_idx < 0:
                        usb_idx = idx
                    if item["is_default"] and default_idx < 0:
                        default_idx = idx
                if matched_prev >= 0:
                    target_idx = matched_prev
                elif usb_idx >= 0:
                    target_idx = usb_idx
                elif default_idx >= 0:
                    target_idx = default_idx
                else:
                    target_idx = 0
                self.device_combo.setCurrentIndex(target_idx)
                chosen = normalized[target_idx]
                self._selected_device_id = chosen["device_id"]
                self._selected_device_name = chosen["display_name"]
                self._telemetry["device_label"] = chosen["display_name"]
        finally:
            self._syncing = False

        self._refresh_endpoint_badges()
        self._refresh_signal_path()

    def set_telemetry(self, telemetry_dict: Any) -> None:
        """Update live signal-path topology from WASAPI / pipeline telemetry dict or dataclass."""
        if telemetry_dict is None:
            return
        mode = str(_pick_field(telemetry_dict, "transport_mode", "mode", default=self._transport_mode) or "")
        if mode in _VALID_TRANSPORT_MODES:
            self._transport_mode = mode
            self._syncing = True
            try:
                btn = self.transport_buttons.get(mode)
                if btn is not None:
                    btn.setChecked(True)
            finally:
                self._syncing = False

        sr = int(_pick_field(telemetry_dict, "output_sample_rate", "source_sample_rate", "sample_rate", default=0) or 0)
        bd = int(_pick_field(telemetry_dict, "bit_depth", default=0) or 0)
        fmt = str(_pick_field(telemetry_dict, "source_format", "codec", default="") or "").strip()
        if not fmt and sr > 0:
            bits_txt = f"{bd}bit/" if bd > 0 else ""
            fmt = f"{bits_txt}{_format_rate_khz(sr)}"
        if fmt:
            self._telemetry["source_format"] = fmt
        if sr > 0:
            self._telemetry["sample_rate"] = sr
        if bd > 0:
            self._telemetry["bit_depth"] = bd

        dev_lbl = str(_pick_field(telemetry_dict, "device_label", "device_name", default="") or "").strip()
        if dev_lbl:
            self._telemetry["device_label"] = dev_lbl
        hp_lbl = str(_pick_field(telemetry_dict, "headphone_label", default="") or "").strip()
        if hp_lbl:
            self._telemetry["headphone_label"] = hp_lbl

        dec = str(_pick_field(telemetry_dict, "decode_precision", default="") or "").strip()
        if dec:
            self._telemetry["decode_precision"] = dec

        fallback = str(_pick_field(telemetry_dict, "fallback_reason", default="") or "").strip()
        self._telemetry["fallback_reason"] = fallback

        dop_act = _pick_field(telemetry_dict, "dop_active", default=None)
        if dop_act is not None:
            self._telemetry["dop_active"] = bool(dop_act)
        dsp_act = _pick_field(telemetry_dict, "dsp_active", default=None)
        if dsp_act is not None:
            self._telemetry["dsp_active_override"] = bool(dsp_act)
        bp = _pick_field(telemetry_dict, "bit_perfect", default=None)
        if bp is not None:
            self._telemetry["bit_perfect_override"] = bool(bp)

        self._refresh_signal_path()

    def set_config(self, config_dict: Any) -> None:
        """Apply a saved or live acoustic configuration dict/dataclass without emitting feedback loops."""
        if config_dict is None:
            return
        self._syncing = True
        try:
            dev_id = _pick_field(config_dict, "device_id", "preferred_device_id", default=None)
            if dev_id is not None:
                dev_id_s = str(dev_id)
                idx = self.device_combo.findData(dev_id_s)
                if idx >= 0:
                    self.device_combo.setCurrentIndex(idx)
                    self._selected_device_id = dev_id_s
                    if 0 <= idx < len(self._endpoints):
                        self._selected_device_name = self._endpoints[idx]["display_name"]

            mode = _pick_field(config_dict, "transport_mode", "mode", default=None)
            if mode is not None and str(mode) in _VALID_TRANSPORT_MODES:
                self._transport_mode = str(mode)
                btn = self.transport_buttons.get(self._transport_mode)
                if btn is not None:
                    btn.setChecked(True)

            dop = _pick_field(config_dict, "dop_enabled", default=None)
            if dop is not None:
                self.dop_switch.setChecked(bool(dop))

            unity = _pick_field(config_dict, "unity_volume_0db", default=None)
            if unity is not None:
                self.unity_volume_switch.setChecked(bool(unity))

            gapless = _pick_field(config_dict, "gapless_enabled", default=None)
            if gapless is not None:
                self.gapless_switch.setChecked(bool(gapless))

            pid = _pick_field(config_dict, "preset_id", default=None)
            if pid is not None:
                pid_norm = _PRESET_ALIASES.get(str(pid), str(pid))
                if pid_norm in _PRESET_MAP:
                    self._preset_id = pid_norm
                    pbtn = self.preset_buttons.get(self._preset_id)
                    if pbtn is not None:
                        pbtn.setChecked(True)
                    preset = _PRESET_MAP[self._preset_id]
                    self._band_gains_db = list(preset.gains_db)
                    self._crossfeed_strength = preset.crossfeed_strength
                    self.crossfeed_switch.setChecked(preset.crossfeed_enabled)
                    if self._preset_id == "hd490_producing_ref":
                        self._pad_mode = "producing"
                        self.pad_buttons["producing"].setChecked(True)
                    elif self._preset_id == "hd490_mixing_pleasure":
                        self._pad_mode = "mixing"
                        self.pad_buttons["mixing"].setChecked(True)

            pad_m = _pick_field(config_dict, "pad_mode", "earpad_mode", "hd490_pad_mode", default=None)
            if pad_m is not None:
                pad_norm = str(pad_m).strip().lower()
                if pad_norm in _VALID_PAD_MODES:
                    self._pad_mode = pad_norm
                    p_btn = self.pad_buttons.get(pad_norm)
                    if p_btn is not None:
                        p_btn.setChecked(True)

            gains = _pick_field(config_dict, "band_gains_db", default=None)
            if isinstance(gains, Sequence) and not isinstance(gains, (str, bytes)):
                clean = [max(-12.0, min(12.0, float(v))) for v in gains][: len(DEFAULT_PEQ_FREQS_HZ)]
                while len(clean) < len(DEFAULT_PEQ_FREQS_HZ):
                    clean.append(0.0)
                self._band_gains_db = clean

            cf = _pick_field(config_dict, "crossfeed_enabled", default=None)
            if cf is not None:
                self.crossfeed_switch.setChecked(bool(cf))
            cf_s = _pick_field(config_dict, "crossfeed_strength", default=None)
            if cf_s is not None:
                self._crossfeed_strength = max(0.0, min(1.0, float(cf_s)))

            rg = _pick_field(config_dict, "replaygain_enabled", default=None)
            if rg is not None:
                self.replaygain_switch.setChecked(bool(rg))

            for idx, gain in enumerate(self._band_gains_db):
                self.band_sliders[idx].setValue(int(round(gain * 10.0)))
                self.band_value_labels[idx].setText(f"{gain:+.1f}" if abs(gain) >= 0.05 else "0.0")
        finally:
            self._syncing = False

        self._telemetry.pop("bit_perfect_override", None)
        self._telemetry.pop("dsp_active_override", None)
        self._refresh_endpoint_badges()
        self._refresh_peq_visuals()
        self._refresh_signal_path()

    def set_authenticity_report(self, report_dict: Any) -> None:
        """Display spectral cutoff frequency and EBU R128 loudness badges from M05 report."""
        if report_dict is None:
            return
        verdict = str(_pick_field(report_dict, "verdict", default="UNVERIFIED") or "UNVERIFIED").upper()
        verdict_zh = str(_pick_field(report_dict, "verdict_zh", default="") or "").strip()
        cutoff_khz = float(_pick_field(report_dict, "cutoff_khz", default=0.0) or 0.0)
        lufs = _pick_field(report_dict, "integrated_lufs", "lufs", default=None)
        dr = _pick_field(report_dict, "dynamic_range_lra", "dr", default=None)
        true_peak = _pick_field(report_dict, "true_peak_dbtp", "true_peak", default=None)
        summary = str(_pick_field(report_dict, "summary_zh", "summary", default="") or "").strip()

        verdict_meta = {
            "TRUE_HIRES_MASTER": ("真 Hi-Res 母带", "ok"),
            "TRUE_CD_LOSSLESS": ("真 CD 无损", "ok"),
            "UPSAMPLED_CD_IN_HIRES": ("疑似升频母带", "warn"),
            "SUSPECT_TRANSCODED_LOSSY": ("疑似有损转码", "err"),
            "LOSSY_SOURCE": ("有损音源", "warn"),
            "UNVERIFIED": ("待检测", "muted"),
        }
        default_zh, role = verdict_meta.get(verdict, ("已检测", "accent"))
        shown_verdict = verdict_zh or default_zh

        self._authenticity_report = {
            "verdict": verdict,
            "verdict_zh": shown_verdict,
            "cutoff_khz": cutoff_khz,
            "integrated_lufs": lufs,
            "dynamic_range_lra": dr,
            "true_peak_dbtp": true_peak,
            "summary_zh": summary,
        }

        self.verdict_badge.set_badge(shown_verdict, role, glow=(role == "ok"))
        self.cutoff_bar.set_measurement(cutoff_khz, verdict)

        if cutoff_khz >= 39.5:
            cutoff_txt = f"截止频率: 40kHz+ ({cutoff_khz:.1f}kHz)"
            cutoff_role = "ok"
        elif cutoff_khz >= 19.5:
            cutoff_txt = f"截止频率: 22kHz ({cutoff_khz:.1f}kHz)"
            cutoff_role = "ok" if verdict == "TRUE_CD_LOSSLESS" else "warn"
        elif cutoff_khz > 0.1:
            cutoff_txt = f"截止频率: {cutoff_khz:.1f}kHz"
            cutoff_role = "err" if cutoff_khz <= 17.5 else "warn"
        else:
            cutoff_txt = "截止频率: --"
            cutoff_role = "muted"
        self.cutoff_badge.set_badge(cutoff_txt, cutoff_role)

        self.lufs_badge.set_badge(
            f"LUFS: {float(lufs):.1f}" if lufs is not None else "LUFS: --",
            "accent" if lufs is not None else "muted",
        )
        self.dr_badge.set_badge(
            f"DR: {float(dr):.1f} LU" if dr is not None else "DR: --",
            "ok" if (dr is not None and float(dr) >= 8.0) else ("accent" if dr is not None else "muted"),
        )
        tp_role = "muted"
        if true_peak is not None:
            tp_f = float(true_peak)
            tp_role = "err" if tp_f > -0.1 else "ok"
            tp_txt = f"True Peak: {tp_f:+.1f} dBTP"
        else:
            tp_txt = "True Peak: --"
        self.true_peak_badge.set_badge(tp_txt, tp_role)

        if summary:
            self.auth_summary_lbl.setText(summary)
        else:
            self.auth_summary_lbl.setText(f"验真结果：{shown_verdict} · 有效高频延伸至 {self.cutoff_bar.cutoff_label()}。")

    def current_config(self) -> dict[str, Any]:
        """Return a serializable snapshot of the active acoustic & hardware configuration."""
        dsp_active = self._is_dsp_active()
        bit_perfect = (self._transport_mode == "wasapi_exclusive") and (not dsp_active)
        return {
            "device_id": self._selected_device_id,
            "device_name": self._selected_device_name,
            "transport_mode": self._transport_mode,
            "dop_enabled": bool(self.dop_switch.isChecked()),
            "unity_volume_0db": bool(self.unity_volume_switch.isChecked()),
            "gapless_enabled": bool(self.gapless_switch.isChecked()),
            "preset_id": self._preset_id,
            "pad_mode": self._pad_mode,
            "earpad_mode": self._pad_mode,
            "hd490_pad_mode": self._pad_mode,
            "bypass_dsp": not dsp_active,
            "bit_perfect": bit_perfect,
            "preamp_db": 0.0 if not dsp_active else float(self._preamp_db),
            "crossfeed_enabled": bool(self.crossfeed_switch.isChecked()),
            "crossfeed_strength": float(self._crossfeed_strength),
            "replaygain_enabled": bool(self.replaygain_switch.isChecked()),
            "band_gains_db": [round(float(g), 1) for g in self._band_gains_db],
            "band_freqs_hz": list(DEFAULT_PEQ_FREQS_HZ),
        }

    # ------------------------------------------------------------------
    # Internal State Sync & Signal Handlers
    # ------------------------------------------------------------------
    def _is_dsp_active(self) -> bool:
        has_eq_gain = any(abs(g) >= 0.05 for g in self._band_gains_db)
        preset = _PRESET_MAP.get(self._preset_id)
        if preset is not None and preset.bypass_dsp:
            return bool(self.crossfeed_switch.isChecked() or self.replaygain_switch.isChecked() or has_eq_gain)
        return bool(has_eq_gain or self.crossfeed_switch.isChecked() or self.replaygain_switch.isChecked())

    def _refresh_endpoint_badges(self) -> None:
        selected = None
        for ep in self._endpoints:
            if ep["device_id"] == self._selected_device_id:
                selected = ep
                break
        any_usb = any(ep["is_usb_dac"] for ep in self._endpoints)
        if any_usb:
            is_excl = self._transport_mode == "wasapi_exclusive"
            self.usb_dac_badge.set_badge(
                "检测到外置 USB DAC · 推荐开启独占直通",
                "ok" if is_excl else "accent",
                glow=is_excl,
            )
            self.usb_dac_badge.show()
        else:
            self.usb_dac_badge.hide()

        if selected is not None:
            rates = selected.get("native_sample_rates") or ()
            max_rate = _format_rate_khz(max(rates)) if rates else "192kHz"
            bits = int(selected.get("max_bit_depth") or 24)
            excl_txt = "支持独占" if selected.get("supports_exclusive", True) else "共享模式"
            self.device_spec_lbl.setText(f"{bits}-bit · 最高 {max_rate} · {excl_txt}")
        else:
            self.device_spec_lbl.setText("24/32-bit · 最高 384kHz")

    def _refresh_peq_visuals(self) -> None:
        preset = _PRESET_MAP.get(self._preset_id)
        is_bypass = (preset is not None and preset.bypass_dsp) and not any(abs(g) >= 0.05 for g in self._band_gains_db)
        if is_bypass:
            self._preamp_db = 0.0
            self.preamp_label.setText("防削波 Preamp: 0.0 dB")
        else:
            self._preamp_db = compute_safe_preamp_db(self._band_gains_db, freqs_hz=DEFAULT_PEQ_FREQS_HZ)
            self.preamp_label.setText(f"防削波 Preamp: {self._preamp_db:+.1f} dB")

        if preset is not None:
            self.preset_note_lbl.setText(preset.subtitle)
        self.peq_canvas.set_response(self._band_gains_db, preamp_db=self._preamp_db, bypass=is_bypass)

    def _refresh_signal_path(self) -> None:
        dsp_active = self._telemetry.get("dsp_active_override")
        if dsp_active is None:
            dsp_active = self._is_dsp_active()
        else:
            dsp_active = bool(dsp_active)

        bp_override = self._telemetry.get("bit_perfect_override")
        if bp_override is not None:
            bit_perfect = bool(bp_override)
        else:
            bit_perfect = (self._transport_mode == "wasapi_exclusive") and (not dsp_active)

        preset = _PRESET_MAP.get(self._preset_id)
        if not dsp_active:
            dsp_spec = "Bit-Perfect"
        elif preset is not None and not preset.bypass_dsp:
            dsp_spec = f"{preset.short_label} {self._preamp_db:+.1f}dB"
        else:
            tags: list[str] = []
            if self.crossfeed_switch.isChecked():
                tags.append("Crossfeed")
            if self.replaygain_switch.isChecked():
                tags.append("R128")
            dsp_spec = " + ".join(tags) if tags else f"PEQ {self._preamp_db:+.1f}dB"

        dac_lbl = _short_device_label(
            self._telemetry.get("device_label") or self._selected_device_name or "系统默认 DAC",
            fallback="系统默认 DAC",
        )
        dop_active = bool(self._telemetry.get("dop_active", False)) and bool(self.dop_switch.isChecked())

        self.signal_path_graph.set_path_state(
            source_spec=str(self._telemetry.get("source_format", "24bit/96kHz")),
            decode_spec=str(self._telemetry.get("decode_precision", "64-bit Float")),
            dsp_spec=dsp_spec,
            transport_mode=self._transport_mode,
            dac_label=dac_lbl,
            headphone_label=str(self._telemetry.get("headphone_label") or "参考监听终端"),
            bit_perfect=bit_perfect,
            dsp_active=dsp_active,
            dop_active=dop_active,
            fallback_reason=str(self._telemetry.get("fallback_reason", "")),
        )

        if bit_perfect:
            self.header_status_badge.set_badge("Bit-Perfect 纯净直通", "ok", glow=True)
        elif self._transport_mode == "wasapi_exclusive" and dsp_active:
            self.header_status_badge.set_badge("高解析 DSP 校准", "accent", glow=False)
        elif self._transport_mode == "wasapi_shared_hifi":
            self.header_status_badge.set_badge("WASAPI 共享高解析", "accent", glow=False)
        else:
            self.header_status_badge.set_badge("标准兼容模式", "muted", glow=False)

    def _emit_config(self) -> None:
        if not self._syncing:
            self.config_changed.emit(self.current_config())

    def _on_device_combo_changed(self, index: int) -> None:
        if self._syncing:
            return
        dev_id = str(self.device_combo.itemData(index) or "")
        self._selected_device_id = dev_id
        if 0 <= index < len(self._endpoints):
            self._selected_device_name = self._endpoints[index]["display_name"]
        else:
            self._selected_device_name = self.device_combo.currentText()
        self._telemetry["device_label"] = self._selected_device_name
        self._refresh_endpoint_badges()
        self._refresh_signal_path()
        self.device_selected.emit(dev_id)
        self._emit_config()

    def _on_transport_mode_clicked(self, mode_key: str) -> None:
        if self._syncing or mode_key not in _VALID_TRANSPORT_MODES:
            return
        changed = mode_key != self._transport_mode
        self._transport_mode = mode_key
        self._telemetry.pop("bit_perfect_override", None)
        self._telemetry.pop("dsp_active_override", None)
        self._telemetry["fallback_reason"] = ""
        self._refresh_endpoint_badges()
        self._refresh_signal_path()
        if changed:
            self.transport_mode_changed.emit(mode_key)
        self._emit_config()

    def _on_switch_toggled(self, _checked: bool) -> None:
        if self._syncing:
            return
        self._refresh_signal_path()
        self._emit_config()

    def _on_preset_clicked(self, preset_id: str) -> None:
        if self._syncing or preset_id not in _PRESET_MAP:
            return
        preset = _PRESET_MAP[preset_id]
        self._preset_id = preset_id
        self._telemetry.pop("bit_perfect_override", None)
        self._telemetry.pop("dsp_active_override", None)

        self._syncing = True
        try:
            if preset_id != "custom_peq":
                self._band_gains_db = list(preset.gains_db)
                for idx, g in enumerate(self._band_gains_db):
                    self.band_sliders[idx].setValue(int(round(g * 10.0)))
                    self.band_value_labels[idx].setText(f"{g:+.1f}" if abs(g) >= 0.05 else "0.0")
                self.crossfeed_switch.setChecked(preset.crossfeed_enabled)
                self._crossfeed_strength = preset.crossfeed_strength
                if preset.bypass_dsp:
                    self.replaygain_switch.setChecked(False)
                    self.unity_volume_switch.setChecked(True)
            if preset_id == "hd490_producing_ref":
                self._pad_mode = "producing"
                self.pad_buttons["producing"].setChecked(True)
            elif preset_id == "hd490_mixing_pleasure":
                self._pad_mode = "mixing"
                self.pad_buttons["mixing"].setChecked(True)
        finally:
            self._syncing = False

        self._refresh_peq_visuals()
        self._refresh_signal_path()
        self._emit_config()

    def _on_pad_mode_clicked(self, pad_key: str) -> None:
        if self._syncing or pad_key not in _VALID_PAD_MODES:
            return
        self._pad_mode = pad_key
        target_preset = "hd490_producing_ref" if pad_key == "producing" else "hd490_mixing_pleasure"
        if self._preset_id in ("hd490_producing_ref", "hd490_mixing_pleasure") and self._preset_id != target_preset:
            self._syncing = True
            try:
                pbtn = self.preset_buttons.get(target_preset)
                if pbtn is not None:
                    pbtn.setChecked(True)
            finally:
                self._syncing = False
            self._on_preset_clicked(target_preset)
            return
        self._emit_config()

    def _on_band_slider_changed(self, band_index: int, raw_val: int) -> None:
        if self._syncing or not (0 <= band_index < len(self._band_gains_db)):
            return
        gain = round(float(raw_val) / 10.0, 1)
        self._band_gains_db[band_index] = gain
        self.band_value_labels[band_index].setText(f"{gain:+.1f}" if abs(gain) >= 0.05 else "0.0")
        self._telemetry.pop("bit_perfect_override", None)
        self._telemetry.pop("dsp_active_override", None)
        if self._preset_id != "custom_peq":
            self._preset_id = "custom_peq"
            self._syncing = True
            try:
                self.preset_buttons["custom_peq"].setChecked(True)
            finally:
                self._syncing = False
        self._refresh_peq_visuals()
        self._refresh_signal_path()
        self._emit_config()

    def _on_canvas_band_dragged(self, band_index: int, gain_db: float) -> None:
        if 0 <= band_index < len(self.band_sliders):
            self.band_sliders[band_index].setValue(int(round(gain_db * 10.0)))

    def _on_dsp_toggle_changed(self, _checked: bool) -> None:
        if self._syncing:
            return
        self._telemetry.pop("bit_perfect_override", None)
        self._telemetry.pop("dsp_active_override", None)
        self._refresh_peq_visuals()
        self._refresh_signal_path()
        self._emit_config()

    def _on_reset_peq_clicked(self) -> None:
        self._syncing = True
        try:
            self._preset_id = "bit_perfect_bypass"
            self.preset_buttons["bit_perfect_bypass"].setChecked(True)
            self._band_gains_db = [0.0] * len(DEFAULT_PEQ_FREQS_HZ)
            for idx, sl in enumerate(self.band_sliders):
                sl.setValue(0)
                self.band_value_labels[idx].setText("0.0")
            self.crossfeed_switch.setChecked(False)
            self.replaygain_switch.setChecked(False)
        finally:
            self._syncing = False
        self._telemetry.pop("bit_perfect_override", None)
        self._telemetry.pop("dsp_active_override", None)
        self._refresh_peq_visuals()
        self._refresh_signal_path()
        self._emit_config()


class HiFiConsoleDialog(QDialog):
    """Popup dialog host wrapping :class:`HiFiConsoleDrawer` with 1:1 signal & method forwarding."""

    config_changed = Signal(dict)
    device_selected = Signal(str)
    transport_mode_changed = Signal(str)
    verify_track_requested = Signal()
    open_reference_bench_requested = Signal()
    close_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("HiFi 纯净声学控制台")
        self.resize(940, 660)
        self.setMinimumSize(780, 520)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self.console = HiFiConsoleDrawer(self)
        lay.addWidget(self.console, 1)

        self.console.config_changed.connect(self.config_changed.emit)
        self.console.device_selected.connect(self.device_selected.emit)
        self.console.transport_mode_changed.connect(self.transport_mode_changed.emit)
        self.console.verify_track_requested.connect(self.verify_track_requested.emit)
        self.console.open_reference_bench_requested.connect(self.open_reference_bench_requested.emit)
        self.console.close_requested.connect(self._handle_close_requested)

        apply_studio_chrome(self, animate=False)

    def _handle_close_requested(self) -> None:
        self.close_requested.emit()
        self.close()

    def apply_theme(self, theme_key: str | None = None) -> None:
        self.console.apply_theme(theme_key)

    def set_endpoints(self, endpoints: Sequence[Any]) -> None:
        self.console.set_endpoints(endpoints)

    def set_telemetry(self, telemetry_dict: Any) -> None:
        self.console.set_telemetry(telemetry_dict)

    def set_config(self, config_dict: Any) -> None:
        self.console.set_config(config_dict)

    def set_authenticity_report(self, report_dict: Any) -> None:
        self.console.set_authenticity_report(report_dict)

    def current_config(self) -> dict[str, Any]:
        return self.console.current_config()

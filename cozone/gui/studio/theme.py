"""COZONE Studio design tokens, palette/QSS compiler, Windows 11 DWM chrome sync & crisp SVG icon engine."""
from __future__ import annotations

import ctypes
from functools import lru_cache
import hashlib
import re
import sys
import tempfile
from pathlib import Path
from typing import Callable, Iterable, overload

from PySide6.QtCore import QByteArray, QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QIcon, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QProxyStyle, QStyle, QToolTip, QWidget

from ...core import platforms as _platforms

try:
    from PySide6.QtSvg import QSvgRenderer as _QSvgRenderer
except Exception:  # pragma: no cover - fallback painter when QtSvg unavailable
    _QSvgRenderer = None

STUDIO_THEMES = ("obsidian", "alabaster")
DARK_THEMES = frozenset({"obsidian"})
_WIN_FONT_FAMILIES: tuple[str, ...] = (
    "Segoe UI Variable Text",
    "HarmonyOS Sans SC",
    "PingFang SC",
    "Microsoft YaHei UI",
    "Segoe UI",
    "SimHei",
)
_MAC_FONT_PREFIX: tuple[str, ...] = (".AppleSystemUIFont", "SF Pro Text", "PingFang SC")
_WIN_MONO_FONT_FAMILIES: tuple[str, ...] = ("Cascadia Mono", "JetBrains Mono", "Consolas", "Courier New")
_MAC_MONO_FONT_PREFIX: tuple[str, ...] = ("SF Mono", "Menlo")
_DARWIN_SHORTCUT_MODS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z])Ctrl\+", re.IGNORECASE), "⌘"),
    (re.compile(r"(?<![A-Za-z])Alt\+", re.IGNORECASE), "⌥"),
    (re.compile(r"(?<![A-Za-z])Shift\+", re.IGNORECASE), "⇧"),
)


def font_families_for_platform(platform: str | None = None) -> tuple[str, ...]:
    """Return ordered UI font fallback stack for ``platform`` (defaults to ``sys.platform``)."""
    plat = sys.platform if platform is None else str(platform)
    if plat == "darwin":
        return _MAC_FONT_PREFIX + tuple(f for f in _WIN_FONT_FAMILIES if f not in _MAC_FONT_PREFIX)
    return _WIN_FONT_FAMILIES


def mono_font_families_for_platform(platform: str | None = None) -> tuple[str, ...]:
    """Return ordered monospace font fallback stack for ``platform`` (defaults to ``sys.platform``)."""
    plat = sys.platform if platform is None else str(platform)
    if plat == "darwin":
        return _MAC_MONO_FONT_PREFIX + tuple(f for f in _WIN_MONO_FONT_FAMILIES if f not in _MAC_MONO_FONT_PREFIX)
    return _WIN_MONO_FONT_FAMILIES


def format_shortcut_display(seq: str, *, platform: str | None = None) -> str:
    """Format shortcut display text for labels and tooltips (⌘/⌥/⇧ on macOS, unchanged on Windows)."""
    text = seq if isinstance(seq, str) else str(seq or "")
    plat = sys.platform if platform is None else str(platform)
    if plat != "darwin" or not text:
        return text
    out = text
    for pat, sym in _DARWIN_SHORTCUT_MODS:
        out = pat.sub(sym, out)
    return out


FONT_FAMILIES: tuple[str, ...] = font_families_for_platform()
MONO_FONT_FAMILIES: tuple[str, ...] = mono_font_families_for_platform()

THEME_LABELS: dict[str, str] = {
    "system": "跟随系统",
    "obsidian": "深色（默认）",
    "alabaster": "浅色（磨砂暖砂）",
}

ACCENT_LABELS: dict[str, str] = {
    "cobalt": "珍珠白灰（默认）",
    "teal": "暖银铂灰",
    "violet": "烟熏紫灰",
    "emerald": "雾苔青灰",
    "amber": "香槟暖金",
    "coral": "钛金岩灰",
}

DENSITY_LABELS: dict[str, str] = {
    "compact": "紧凑（同屏更多）",
    "comfortable": "舒适（推荐）",
    "relaxed": "宽松（呼吸感）",
}

UI_SCALES: tuple[int, ...] = (90, 100, 110, 120)

TOKENS: dict[str, dict[str, str]] = {
    "obsidian": {
        "bg": "#060608",
        "surface": "#0a0a0c",
        "card": "#0f0f12",
        "card2": "#16161b",
        "input": "#0d0d10",
        "border": "#202026",
        "border_strong": "#32323b",
        "divider": "#18181d",
        "text": "#f5f5f7",
        "muted": "#a1a1aa",
        "subtle": "#858590",
        "disabled": "#52525b",
        "hover": "#19191f",
        "pressed": "#222229",
        "sel": "#17171c",
        "accent": "#f4f4f6",
        "accent_hover": "#ffffff",
        "accent_pressed": "#d4d4d8",
        "accent_fg": "#09090b",
        "ok": "#e4e4e7",
        "warn": "#d4d4d8",
        "err": "#f87171",
        "ok_bg": "#1b1b20",
        "warn_bg": "#232328",
        "err_bg": "#2b1418",
        "accent_bg": "#1c1c22",
        "track": "#222228",
        "scroll": "#2c2c34",
        "scroll_hover": "#464652",
        "menu": "#111114",
        "scrim": "rgba(4, 4, 6, 165)",
        "qss_border": "rgba(255, 255, 255, 0.08)",
        "qss_border_strong": "rgba(255, 255, 255, 0.16)",
        "qss_hi": "rgba(255, 255, 255, 0.10)",
        "qss_card_top": "#121216",
        "qss_card_bot": "#0c0c0f",
        "surface0": "#060608",
        "surface1": "#0a0a0c",
        "surface2": "#0f0f12",
        "surface3": "#16161b",
        "top_highlight": "rgba(255, 255, 255, 0.08)",
        "rim_light": "rgba(255, 255, 255, 0.13)",
        "console_rim": "#e4e4e7",
        "seek_track": "#222228",
        "seek_buffer": "#767684",
        "player_overlay_bg": "rgba(10, 10, 14, 0.84)",
        "player_overlay_border": "rgba(255, 255, 255, 0.14)",
    },
    "alabaster": {
        "bg": "#e4e1db",
        "surface": "#ebe8e2",
        "card": "#f1eee9",
        "card2": "#dbd7cf",
        "input": "#dfdbd3",
        "border": "#ccc7bd",
        "border_strong": "#b6b0a4",
        "divider": "#d7d2c9",
        "text": "#35322e",
        "muted": "#5c5750",
        "subtle": "#615c55",
        "disabled": "#8a857d",
        "hover": "#dfdbd3",
        "pressed": "#d3cec4",
        "sel": "#d9d5cc",
        "accent": "#4e5258",
        "accent_hover": "#5d6269",
        "accent_pressed": "#3f4348",
        "accent_fg": "#f3f1ed",
        "ok": "#2c5f43",
        "warn": "#7d5114",
        "err": "#a33c37",
        "ok_bg": "#dce8e0",
        "warn_bg": "#ece3d2",
        "err_bg": "#ede0de",
        "accent_bg": "#ddd9d1",
        "track": "#d2cdc3",
        "scroll": "#bdb7ac",
        "scroll_hover": "#9d978c",
        "menu": "#f1eee9",
        "scrim": "rgba(42, 39, 34, 82)",
        "qss_border": "rgba(53, 50, 46, 0.14)",
        "qss_border_strong": "rgba(53, 50, 46, 0.24)",
        "qss_hi": "rgba(241, 238, 233, 0.85)",
        "qss_card_top": "#f3f0eb",
        "qss_card_bot": "#eeeae4",
        "surface0": "#e4e1db",
        "surface1": "#ebe8e2",
        "surface2": "#f1eee9",
        "surface3": "#dbd7cf",
        "top_highlight": "rgba(241, 238, 233, 0.85)",
        "rim_light": "rgba(53, 50, 46, 0.10)",
        "console_rim": "#5c5750",
        "seek_track": "#d2cdc3",
        "seek_buffer": "#6e685f",
        "player_overlay_bg": "rgba(241, 238, 233, 0.90)",
        "player_overlay_border": "rgba(53, 50, 46, 0.18)",
    },
}

ACCENT_PRESETS: dict[str, dict[str, dict[str, str]]] = {
    "cobalt": {
        "dark": {"accent": "#f4f4f6", "accent_hover": "#ffffff", "accent_pressed": "#d4d4d8", "accent_bg": "#1c1c22", "sel": "#18181e"},
        "light": {"accent": "#4e5258", "accent_hover": "#5d6269", "accent_pressed": "#3f4348", "accent_bg": "#ddd9d1", "sel": "#d9d5cc"},
    },
    "teal": {
        "dark": {"accent": "#d4d4d8", "accent_hover": "#e4e4e7", "accent_pressed": "#a1a1aa", "accent_bg": "#1b1b20", "sel": "#18181e"},
        "light": {"accent": "#4b5459", "accent_hover": "#596369", "accent_pressed": "#3d454a", "accent_bg": "#d9dede", "sel": "#d7dbd9"},
    },
    "violet": {
        "dark": {"accent": "#c4b5fd", "accent_hover": "#ddd6fe", "accent_pressed": "#a78bfa", "accent_bg": "#1d1a26", "sel": "#18181e"},
        "light": {"accent": "#5b5173", "accent_hover": "#695e85", "accent_pressed": "#4b4260", "accent_bg": "#dfdbe6", "sel": "#dcd8e0"},
    },
    "emerald": {
        "dark": {"accent": "#a7b8b0", "accent_hover": "#c4d2cb", "accent_pressed": "#869a91", "accent_bg": "#181e1c", "sel": "#18181e"},
        "light": {"accent": "#3e594a", "accent_hover": "#4b6a59", "accent_pressed": "#32493c", "accent_bg": "#d8e0d9", "sel": "#d5ddd5"},
    },
    "amber": {
        "dark": {"accent": "#e7d8b9", "accent_hover": "#f2e7cf", "accent_pressed": "#d1be96", "accent_bg": "#221f19", "sel": "#18181e"},
        "light": {"accent": "#705939", "accent_hover": "#806643", "accent_pressed": "#5d492e", "accent_bg": "#e4dccd", "sel": "#dfd8ca"},
    },
    "coral": {
        "dark": {"accent": "#a1a1aa", "accent_hover": "#d4d4d8", "accent_pressed": "#71717a", "accent_bg": "#1a1a1f", "sel": "#18181e"},
        "light": {"accent": "#5c534c", "accent_hover": "#6b6159", "accent_pressed": "#4c443e", "accent_bg": "#e0dad4", "sel": "#dcd6cf"},
    },
}

DENSITY_METRICS: dict[str, dict[str, int]] = {
    "compact": {
        "btn_py": 4,
        "btn_px": 10,
        "pill_py": 3,
        "pill_px": 10,
        "cell_py": 2,
        "cell_px": 6,
        "task_row_h": 68,
        "nav_h": 34,
        "card_r": 12,
    },
    "comfortable": {
        "btn_py": 6,
        "btn_px": 12,
        "pill_py": 4,
        "pill_px": 12,
        "cell_py": 4,
        "cell_px": 8,
        "task_row_h": 78,
        "nav_h": 38,
        "card_r": 12,
    },
    "relaxed": {
        "btn_py": 8,
        "btn_px": 14,
        "pill_py": 5,
        "pill_px": 14,
        "cell_py": 6,
        "cell_px": 10,
        "task_row_h": 88,
        "nav_h": 42,
        "card_r": 12,
    },
}

_SVG_PATHS: dict[str, str] = {
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "search": '<circle cx="11" cy="11" r="7.5"/><path d="m20.5 20.5-4.2-4.2"/>',
    "globe": '<circle cx="12" cy="12" r="9.5"/><path d="M2.5 12h19M12 2.5a14.5 14.5 0 0 1 0 19 14.5 14.5 0 0 1 0-19Z"/>',
    "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
    "sync": '<path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/>',
    "grid": '<rect x="3" y="3" width="7.5" height="7.5" rx="1.8"/><rect x="13.5" y="3" width="7.5" height="7.5" rx="1.8"/><rect x="3" y="13.5" width="7.5" height="7.5" rx="1.8"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.8"/>',
    "list": '<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>',
    "user": '<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z"/>',
    "bell": '<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>',
    "sidebar": '<rect x="3" y="3" width="18" height="18" rx="3"/><line x1="9" y1="3" x2="9" y2="21"/>',
    "link": '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    "pause": '<rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/>',
    "play": '<polygon points="6 4 20 12 6 20 6 4"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
    "moon": '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79Z"/>',
    "folder": '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2Z"/>',
    "trash": '<polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
    "star": '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/>',
    "terminal": '<polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/>',
    "music": '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
    "book": '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2Z"/>',
    "magnet": '<path d="m6 15-4-4 6.75-6.77a7.79 7.79 0 0 1 11 11L13 22l-4-4 6.39-6.36a2.14 2.14 0 0 0-3-3L6 15"/>',
    "x": '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
    "check": '<polyline points="20 6 9 17 4 12"/>',
    "chevron_right": '<polyline points="9 18 15 12 9 6"/>',
    "chevron_left": '<polyline points="15 18 9 12 15 6"/>',
    "sliders": '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>',
    "external": '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/>',
    "heart": '<path d="M12 21s-7-4.35-9.33-8.36A5.46 5.46 0 0 1 12 6.09a5.46 5.46 0 0 1 9.33 6.55C19 16.65 12 21 12 21Z"/>',
    "paste": '<rect x="5" y="4" width="14" height="17" rx="2"/><rect x="9" y="2" width="6" height="4" rx="1"/><path d="M8 11h8m-8 4h8"/>',
    "copy": '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    "bolt": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    "pin": '<path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/>',
    "sparkles": '<path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z"/>',
    "keyboard": '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M6 13h.01M10 13h.01M14 13h.01M18 13h.01M8 16h8"/>',
    "inbox": '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
    "alert": '<circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>',
    "info": '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
    "layers": '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
    "help": '<circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
    "chevron_down": '<polyline points="6 9 12 15 18 9"/>',
    "chevron_up": '<polyline points="18 15 12 9 6 15"/>',
    "more": '<circle cx="12" cy="12" r="1.4"/><circle cx="19" cy="12" r="1.4"/><circle cx="5" cy="12" r="1.4"/>',
    "qr": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 14h3v3h-3zM18 18h3v3h-3zM14 20h2"/>',
    "win_min": '<line x1="5" y1="12" x2="19" y2="12"/>',
    "win_max": '<rect x="5" y="5" width="14" height="14" rx="2"/>',
    "win_restore": '<rect x="7" y="7" width="11" height="11" rx="1.8"/><path d="M5 14V6a1 1 0 0 1 1-1h8"/>',
    "win_close": '<line x1="6" y1="6" x2="18" y2="18"/><line x1="18" y1="6" x2="6" y2="18"/>',
    "film": '<rect x="2" y="4" width="20" height="16" rx="2"/><line x1="7" y1="4" x2="7" y2="20"/><line x1="17" y1="4" x2="17" y2="20"/><line x1="2" y1="12" x2="22" y2="12"/><line x1="2" y1="8" x2="7" y2="8"/><line x1="2" y1="16" x2="7" y2="16"/><line x1="17" y1="8" x2="22" y2="8"/><line x1="17" y1="16" x2="22" y2="16"/>',
    "volume": '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/>',
    "volume_mute": '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="22" y1="9" x2="16" y2="15"/><line x1="16" y1="9" x2="22" y2="15"/>',
    "skip_back": '<polygon points="19 20 9 12 19 4 19 20"/><line x1="5" y1="19" x2="5" y2="5"/>',
    "skip_forward": '<polygon points="5 4 15 12 5 20 5 4"/><line x1="19" y1="5" x2="19" y2="19"/>',
    "repeat": '<polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/>',
    "shuffle": '<polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/>',
    "zoom_in": '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/>',
    "zoom_out": '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="8" y1="11" x2="14" y2="11"/>',
    "gauge": '<path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/>',
    "maximize_fit": '<path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/>',
    "tv": '<rect x="2" y="7" width="20" height="15" rx="2"/><polyline points="17 2 12 7 7 2"/>',
    "upgrade": '<path d="M12 16V4"/><polyline points="7 9 12 4 17 9"/><path d="M20 16v2a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-2"/>',
    "radio": '<circle cx="12" cy="12" r="2"/><path d="M16.24 7.76a6 6 0 0 1 0 8.49m-8.48-.01a6 6 0 0 1 0-8.49m11.31-2.82a10 10 0 0 1 0 14.14m-14.14 0a10 10 0 0 1 0-14.14"/>',
    "disc": '<circle cx="12" cy="12" r="9.5"/><circle cx="12" cy="12" r="2.8"/><path d="M12 6.5a5.5 5.5 0 0 1 3.89 1.61"/>',
    "headphones": '<path d="M3 18v-6a9 9 0 0 1 18 0v6"/><path d="M21 19a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3Z"/><path d="M3 19a2 2 0 0 0 2 2h1a2 2 0 0 0 2-2v-3a2 2 0 0 0-2-2H3Z"/>',
    "lyrics": '<line x1="4" y1="6" x2="15" y2="6"/><line x1="4" y1="12" x2="12" y2="12"/><line x1="4" y1="18" x2="10" y2="18"/><path d="M16 18V9l5-1.5V16"/><circle cx="14.5" cy="18" r="1.5"/><circle cx="19.5" cy="16" r="1.5"/>',
    "quality": '<rect x="2.5" y="5" width="19" height="14" rx="3"/><path d="M7 14.5v-5M10.3 15.5v-7M13.7 13.5v-3M17 15v-6"/>',
    "rotate_cw": '<path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><polyline points="21 3 21 8 16 8"/>',
    "flip_h": '<line x1="12" y1="3" x2="12" y2="21"/><polygon points="8 7 3 12 8 17 8 7"/><polygon points="16 7 21 12 16 17 16 7"/>',
    "timer": '<line x1="10" y1="2" x2="14" y2="2"/><line x1="12" y1="14" x2="15" y2="11"/><circle cx="12" cy="14" r="8"/>',
    "bookmark": '<path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2Z"/>',
    "pip": '<rect x="2" y="4" width="20" height="16" rx="2"/><rect x="12" y="11" width="7" height="6" rx="1"/>',
    "maximize": '<polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/>',
    "minimize": '<polyline points="4 14 10 14 10 20"/><polyline points="20 10 14 10 14 4"/><line x1="14" y1="10" x2="21" y2="3"/><line x1="3" y1="21" x2="10" y2="14"/>',
    "step_back": '<line x1="18" y1="20" x2="18" y2="4"/><polygon points="14 20 4 12 14 4 14 20"/>',
    "step_forward": '<line x1="6" y1="4" x2="6" y2="20"/><polygon points="10 4 20 12 10 20 10 4"/>',
    "subtitles": '<rect x="2" y="5" width="20" height="14" rx="2"/><line x1="7" y1="15" x2="11" y2="15"/><line x1="15" y1="15" x2="17" y2="15"/><line x1="7" y1="11" x2="9" y2="11"/><line x1="13" y1="11" x2="17" y2="11"/>',
    "file": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><polyline points="14 2 14 8 20 8"/>',
    "history": '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><polyline points="3 3 3 8 8 8"/><polyline points="12 7 12 12 16 14"/>',
}

_ICON_CACHE: dict[tuple[str, str, int, int], QPixmap] = {}
_QSS_SVG_CACHE: dict[tuple[str, str], str] = {}
_QSS_SVG_VERIFIED: set[str] = set()


def _qss_svg_url(name: str, hex_color: str, *, stroke: float = 2.1) -> str:
    """Return a cached vector SVG path for QSS subcontrols with zero repeated disk stat/write IO."""
    key = (name, hex_color.lower())
    cached = _QSS_SVG_CACHE.get(key)
    if cached and cached in _QSS_SVG_VERIFIED:
        try:
            still_present = Path(cached).is_file()
        except OSError:
            still_present = False
        if still_present:
            return cached
        # A temp-file cleaner may remove %TEMP%\cozone_studio_svg between theme switches;
        # invalidate the stale cache entry and rebuild the SVG below instead of emitting a
        # dead file:// path into QSS (which silently drops the control image).
        _QSS_SVG_VERIFIED.discard(cached)
        _QSS_SVG_CACHE.pop(key, None)
    body = _SVG_PATHS.get(name, "")
    if not body:
        return ""
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{hex_color}" stroke-width="{stroke}" stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
    )
    h = hashlib.sha1(f"{name}:{hex_color}:{stroke}".encode("utf-8")).hexdigest()[:12]
    cache_dir = Path(tempfile.gettempdir()) / "cozone_studio_svg"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        fp = cache_dir / f"{name}_{h}.svg"
        if not fp.is_file():
            fp.write_text(svg, encoding="utf-8")
        path_str = str(fp).replace("\\", "/")
        _QSS_SVG_CACHE[key] = path_str
        _QSS_SVG_VERIFIED.add(path_str)
        return path_str
    except OSError:
        return ""


def hi_res_badge_spec(spec_text: str) -> tuple[str, str, str] | None:
    """Classify an audio spec/format string into (short_badge, fg_hex, bg_hex) for Studio Hi-Res chips."""
    s = str(spec_text or "").strip().upper()
    if not s:
        return None
    is_dark = bool(studio_theme.is_dark)
    if any(k in s for k in ("DSD", "DSF", "DFF", "SACD")):
        return ("DSD", "#E7D8B9", "rgba(231,216,185,0.14)") if is_dark else ("DSD", "#705320", "rgba(112,83,32,0.12)")
    if "24BIT" in s or "32BIT" in s or "96KHZ" in s or "192KHZ" in s or "HI-RES" in s or "HIRES" in s:
        return ("Hi-Res", "#F4F4F6", "rgba(244,244,246,0.14)") if is_dark else ("Hi-Res", "#35322E", "rgba(53,50,46,0.10)")
    if any(k in s for k in ("FLAC", "WAV", "APE", "ALAC", "LOSSLESS", "无损")):
        return ("无损", "#D4D4D8", "rgba(212,212,216,0.12)") if is_dark else ("无损", "#3E3B36", "rgba(62,59,54,0.09)")
    if any(k in s for k in ("320K", "EXHIGH", "高品")):
        return ("320k", "#A1A1AA", "rgba(161,161,170,0.12)") if is_dark else ("320k", "#5C5750", "rgba(92,87,80,0.10)")
    if "VIP" in s:
        return ("VIP", "#E4E4E7", "rgba(228,228,231,0.14)") if is_dark else ("VIP", "#4E5258", "rgba(78,82,88,0.11)")
    return None


def resolved_tokens(theme_name: str, accent_key: str = "cobalt") -> dict[str, str]:
    """Return merged theme + accent token dict with guaranteed WCAG AA accent_fg contrast."""
    th = theme_name if theme_name in TOKENS else resolve_studio_theme(theme_name)
    base = dict(TOKENS[th])
    preset = ACCENT_PRESETS.get(accent_key)
    if preset:
        mode = "dark" if th in DARK_THEMES else "light"
        base.update(preset[mode])
    accent_val = base.get("accent", "")
    accent_fg = base.get("accent_fg", "")
    acc_rgba = _color_to_rgba(accent_val) if accent_val else None
    if acc_rgba is not None:
        fg_rgba = _color_to_rgba(accent_fg) if accent_fg else None
        if fg_rgba is None or _wcag_contrast_rgba(fg_rgba, acc_rgba) < 4.5:
            acc_lum = _relative_luminance_rgb(acc_rgba[0], acc_rgba[1], acc_rgba[2])
            if th in DARK_THEMES:
                base["accent_fg"] = "#09090b" if acc_lum > _WCAG_LUMINANCE_CROSSOVER else "#ffffff"
            else:
                base["accent_fg"] = "#35322e" if acc_lum > _WCAG_LUMINANCE_CROSSOVER else "#f3f1ed"
    return base


# ---------------------------------------------------------------------------
# Canonical cached WCAG 2.1 color math & contrast guarantees
# ---------------------------------------------------------------------------
_SRGB_LINEAR_LUT: tuple[float, ...] = tuple(
    (c / 255.0) / 12.92 if (c / 255.0) <= 0.04045 else (((c / 255.0) + 0.055) / 1.055) ** 2.4
    for c in range(256)
)
_WCAG_RGBA_RE = re.compile(r"^\s*rgba?\(\s*([^)]+?)\s*\)\s*$", re.IGNORECASE)
_WCAG_HEX_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_WCAG_LUMINANCE_CROSSOVER = 0.179128784747792  # sqrt(0.0525) - 0.05


def srgb_channel_to_linear(channel: int) -> float:
    """Convert an 8-bit sRGB channel (0..255) to WCAG 2.1 linear light intensity (0.0..1.0)."""
    idx = int(channel)
    if idx <= 0:
        return 0.0
    if idx >= 255:
        return 1.0
    return _SRGB_LINEAR_LUT[idx]


def _parse_rgba_channel(token: str) -> int:
    s = token.strip()
    if s.endswith("%"):
        return max(0, min(255, int(round(max(0.0, min(100.0, float(s[:-1]))) * 2.55))))
    return max(0, min(255, int(round(float(s)))))


def _parse_rgba_alpha(token: str) -> int:
    s = token.strip()
    if s.endswith("%"):
        return max(0, min(255, int(round(max(0.0, min(100.0, float(s[:-1]))) * 2.55))))
    val = float(s)
    if "." in s or (0.0 <= val <= 1.0 and s != "255"):
        return max(0, min(255, int(round(max(0.0, min(1.0, val)) * 255.0))))
    return max(0, min(255, int(round(val))))


@lru_cache(maxsize=2048)
def _parse_str_rgba(raw: str) -> tuple[int, int, int, int] | None:
    s = raw.strip()
    if not s:
        return None
    low = s.lower()
    if low in ("transparent", "none"):
        return (0, 0, 0, 0)
    m_hex = _WCAG_HEX_RE.match(s)
    if m_hex:
        hx = m_hex.group(1)
        n = len(hx)
        if n == 6:
            return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), 255)
        if n == 3:
            return (int(hx[0] * 2, 16), int(hx[1] * 2, 16), int(hx[2] * 2, 16), 255)
        if n == 8:
            # Qt QSS 8-digit hex uses #AARRGGBB
            return (int(hx[2:4], 16), int(hx[4:6], 16), int(hx[6:8], 16), int(hx[0:2], 16))
        if n == 4:
            # Qt QSS 4-digit hex uses #ARGB
            return (int(hx[1] * 2, 16), int(hx[2] * 2, 16), int(hx[3] * 2, 16), int(hx[0] * 2, 16))
    m_rgba = _WCAG_RGBA_RE.match(s)
    if m_rgba:
        parts = [p.strip() for p in m_rgba.group(1).split(",") if p.strip()]
        try:
            if len(parts) == 3:
                return (
                    _parse_rgba_channel(parts[0]),
                    _parse_rgba_channel(parts[1]),
                    _parse_rgba_channel(parts[2]),
                    255,
                )
            if len(parts) == 4:
                return (
                    _parse_rgba_channel(parts[0]),
                    _parse_rgba_channel(parts[1]),
                    _parse_rgba_channel(parts[2]),
                    _parse_rgba_alpha(parts[3]),
                )
        except ValueError:
            return None
    qc = QColor(s)
    if qc.isValid():
        return (qc.red(), qc.green(), qc.blue(), qc.alpha())
    return None


def _color_to_rgba(color: str | QColor) -> tuple[int, int, int, int] | None:
    if isinstance(color, QColor):
        if not color.isValid():
            return None
        return (color.red(), color.green(), color.blue(), color.alpha())
    if isinstance(color, str):
        return _parse_str_rgba(color)
    return None


@lru_cache(maxsize=4096)
def _relative_luminance_rgb(r: int, g: int, b: int) -> float:
    return (
        0.2126 * _SRGB_LINEAR_LUT[r]
        + 0.7152 * _SRGB_LINEAR_LUT[g]
        + 0.0722 * _SRGB_LINEAR_LUT[b]
    )


def _alpha_composite_rgba(
    fg: tuple[int, int, int, int],
    bg: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    """Alpha-composite ``fg`` over opaque ``bg`` returning an opaque (r, g, b, 255) tuple."""
    fa = fg[3]
    if fa >= 255:
        return (fg[0], fg[1], fg[2], 255)
    if fa <= 0:
        return (bg[0], bg[1], bg[2], 255)
    a = fa / 255.0
    inv = 1.0 - a
    return (
        max(0, min(255, int(round(fg[0] * a + bg[0] * inv)))),
        max(0, min(255, int(round(fg[1] * a + bg[1] * inv)))),
        max(0, min(255, int(round(fg[2] * a + bg[2] * inv)))),
        255,
    )


def _opaque_bg_rgba(bg: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    if bg[3] >= 255:
        return (bg[0], bg[1], bg[2], 255)
    return _alpha_composite_rgba(bg, (255, 255, 255, 255))


@lru_cache(maxsize=4096)
def _wcag_contrast_rgba(
    fg: tuple[int, int, int, int],
    bg: tuple[int, int, int, int],
) -> float:
    eff_bg = _opaque_bg_rgba(bg)
    eff_fg = _alpha_composite_rgba(fg, eff_bg)
    l1 = _relative_luminance_rgb(eff_fg[0], eff_fg[1], eff_fg[2])
    l2 = _relative_luminance_rgb(eff_bg[0], eff_bg[1], eff_bg[2])
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def relative_luminance(color: str | QColor) -> float:
    """Compute cached WCAG 2.1 relative luminance (0.0..1.0) for a hex/rgba string or QColor."""
    rgba = _color_to_rgba(color)
    if rgba is None:
        return 0.0
    return _relative_luminance_rgb(rgba[0], rgba[1], rgba[2])


def wcag_contrast_ratio(fg: str | QColor, bg: str | QColor) -> float:
    """Compute cached WCAG 2.1 contrast ratio between ``fg`` and ``bg`` with accurate alpha compositing."""
    fg_rgba = _color_to_rgba(fg)
    bg_rgba = _color_to_rgba(bg)
    if fg_rgba is None or bg_rgba is None:
        return 1.0
    return _wcag_contrast_rgba(fg_rgba, bg_rgba)


def _lerp_rgb(
    start: tuple[int, int, int],
    end: tuple[int, int, int],
    t: float,
) -> tuple[int, int, int, int]:
    inv = 1.0 - t
    return (
        max(0, min(255, int(round(start[0] * inv + end[0] * t)))),
        max(0, min(255, int(round(start[1] * inv + end[1] * t)))),
        max(0, min(255, int(round(start[2] * inv + end[2] * t)))),
        255,
    )


def _min_contrast_against(
    cand: tuple[int, int, int, int],
    bgs: tuple[tuple[int, int, int, int], ...],
) -> float:
    return min(_wcag_contrast_rgba(cand, b) for b in bgs)


def _search_segment_for_contrast(
    start: tuple[int, int, int],
    end: tuple[int, int, int],
    bgs: tuple[tuple[int, int, int, int], ...],
    min_ratio: float,
) -> tuple[int, int, int, int] | None:
    end_rgba = (end[0], end[1], end[2], 255)
    if _min_contrast_against(end_rgba, bgs) >= min_ratio:
        lo, hi = 0.0, 1.0
        best = end_rgba
        for _ in range(16):
            mid = (lo + hi) * 0.5
            cand = _lerp_rgb(start, end, mid)
            if _min_contrast_against(cand, bgs) >= min_ratio:
                best = cand
                hi = mid
            else:
                lo = mid
        return best
    for step in range(1, 33):
        cand = _lerp_rgb(start, end, step / 32.0)
        if _min_contrast_against(cand, bgs) >= min_ratio:
            return cand
    return None


@lru_cache(maxsize=4096)
def _ensure_wcag_contrast_core(
    fg_rgba: tuple[int, int, int, int] | None,
    bg_rgbas: tuple[tuple[int, int, int, int], ...],
    min_ratio: float,
    fallback_rgba: tuple[int, int, int, int] | None,
    preserve_alpha_if_passing: bool,
) -> tuple[int, int, int, int]:
    if not bg_rgbas:
        if fg_rgba is not None:
            return fg_rgba if preserve_alpha_if_passing else (fg_rgba[0], fg_rgba[1], fg_rgba[2], 255)
        if fallback_rgba is not None:
            return (fallback_rgba[0], fallback_rgba[1], fallback_rgba[2], 255)
        return (0, 0, 0, 255)

    avg_lum = sum(_relative_luminance_rgb(b[0], b[1], b[2]) for b in bg_rgbas) / len(bg_rgbas)
    primary_extreme = (0, 0, 0) if avg_lum >= _WCAG_LUMINANCE_CROSSOVER else (255, 255, 255)
    secondary_extreme = (255, 255, 255) if primary_extreme == (0, 0, 0) else (0, 0, 0)

    if fg_rgba is None:
        if fallback_rgba is not None:
            fb_opaque = _opaque_bg_rgba(fallback_rgba)
            return (fb_opaque[0], fb_opaque[1], fb_opaque[2], 255)
        return (primary_extreme[0], primary_extreme[1], primary_extreme[2], 255)

    if _min_contrast_against(fg_rgba, bg_rgbas) >= min_ratio:
        if preserve_alpha_if_passing or fg_rgba[3] >= 255:
            return fg_rgba
        comp = _alpha_composite_rgba(fg_rgba, bg_rgbas[0])
        if _min_contrast_against(comp, bg_rgbas) >= min_ratio:
            return comp

    if fg_rgba[3] < 255:
        start_comp = _alpha_composite_rgba(fg_rgba, bg_rgbas[0])
        opaque_fg = (fg_rgba[0], fg_rgba[1], fg_rgba[2])
        found = _search_segment_for_contrast(start_comp[:3], opaque_fg, bg_rgbas, min_ratio)
        if found is not None:
            return found
        start_rgb = opaque_fg
    else:
        start_rgb = (fg_rgba[0], fg_rgba[1], fg_rgba[2])

    targets: list[tuple[int, int, int]] = []
    if fallback_rgba is not None:
        fb_opaque = _opaque_bg_rgba(fallback_rgba)[:3]
        if _min_contrast_against((fb_opaque[0], fb_opaque[1], fb_opaque[2], 255), bg_rgbas) >= min_ratio:
            targets.append(fb_opaque)
    targets.extend([primary_extreme, secondary_extreme, (118, 118, 118)])

    for target in targets:
        found = _search_segment_for_contrast(start_rgb, target, bg_rgbas, min_ratio)
        if found is not None:
            return found

    if fallback_rgba is not None:
        fb_opaque = _opaque_bg_rgba(fallback_rgba)
        return (fb_opaque[0], fb_opaque[1], fb_opaque[2], 255)

    candidates = (
        (primary_extreme[0], primary_extreme[1], primary_extreme[2], 255),
        (secondary_extreme[0], secondary_extreme[1], secondary_extreme[2], 255),
        (118, 118, 118, 255),
    )
    return max(candidates, key=lambda c: _min_contrast_against(c, bg_rgbas))


@overload
def ensure_wcag_contrast(
    fg: str,
    backgrounds: str | QColor | tuple[str | QColor, ...],
    *,
    min_ratio: float = 4.5,
    fallback_hex: str | None = None,
) -> str: ...


@overload
def ensure_wcag_contrast(
    fg: QColor,
    backgrounds: str | QColor | tuple[str | QColor, ...],
    *,
    min_ratio: float = 4.5,
    fallback_hex: str | None = None,
) -> QColor: ...


def ensure_wcag_contrast(
    fg: str | QColor,
    backgrounds: str | QColor | tuple[str | QColor, ...] | Iterable[str | QColor],
    *,
    min_ratio: float = 4.5,
    fallback_hex: str | None = None,
) -> str | QColor:
    """Guarantee ``fg`` achieves >= ``min_ratio`` WCAG 2.1 contrast against every background.

    Accurately alpha-composites translucent foregrounds and backgrounds before measuring contrast.
    Returns a ``#rrggbb`` string when ``fg`` is ``str``, or a ``QColor`` when ``fg`` is ``QColor``.
    """
    want_qcolor = isinstance(fg, QColor)
    fg_rgba = _color_to_rgba(fg)
    raw_bgs: tuple[str | QColor, ...]
    if isinstance(backgrounds, (str, QColor)):
        raw_bgs = (backgrounds,)
    else:
        raw_bgs = tuple(backgrounds)
    bg_rgbas = tuple(
        _opaque_bg_rgba(parsed)
        for bg in raw_bgs
        if (parsed := _color_to_rgba(bg)) is not None
    )
    fb_rgba = _color_to_rgba(fallback_hex) if fallback_hex is not None else None
    ratio = max(1.0, float(min_ratio))
    r, g, b, a = _ensure_wcag_contrast_core(
        fg_rgba,
        bg_rgbas,
        ratio,
        fb_rgba,
        want_qcolor,
    )
    if want_qcolor:
        return QColor(r, g, b, a)
    return f"#{r:02x}{g:02x}{b:02x}"


def platform_accent(platform_key: str, theme_name: str) -> str:
    """Return a clean platform hue calibrated for the active Studio theme."""
    dark = theme_name in DARK_THEMES
    try:
        if _platforms.is_known(platform_key):
            cols = _platforms.info(platform_key).colors
            if cols and len(cols) >= 2:
                return str(cols[0] if dark else cols[1])
    except Exception:
        pass
    return resolved_tokens(theme_name, studio_theme.accent_key)["accent"]


def resolve_studio_theme(pref: str | None) -> str:
    """Resolve user setting ('dark'/'light'/'obsidian'/'alabaster'/'system' + legacy aliases) -> 2-theme key."""
    v = str(pref or "").strip().lower()
    if v in ("dark", "obsidian", "midnight"):
        return "obsidian"
    if v in ("light", "alabaster", "paper", "warm_paper", "warm", "sand", "soft_sand"):
        return "alabaster"
    app = QGuiApplication.instance()
    if app is not None:
        try:
            scheme = app.styleHints().colorScheme()
            if scheme == Qt.ColorScheme.Dark:
                return "obsidian"
            if scheme == Qt.ColorScheme.Light:
                return "alabaster"
        except Exception:
            pass
    return "obsidian"


_AVAILABLE_FONT_FAMILIES: frozenset[str] | None = None
_FONT_PRIMARY_CACHE: dict[tuple[str, tuple[str, ...]], str] = {}
_FONT_PROTO_CACHE: dict[tuple[str, tuple[str, ...], float, int, bool, bool], QFont] = {}
_MAX_FONT_PROTO_CACHE = 256


def invalidate_font_cache() -> None:
    """Clear cached system font-table enumeration and QFont prototypes."""
    global _AVAILABLE_FONT_FAMILIES
    _AVAILABLE_FONT_FAMILIES = None
    _FONT_PRIMARY_CACHE.clear()
    _FONT_PROTO_CACHE.clear()


def _cached_available_font_families() -> frozenset[str]:
    global _AVAILABLE_FONT_FAMILIES
    if QGuiApplication.instance() is None:
        return frozenset()
    cached = _AVAILABLE_FONT_FAMILIES
    if cached is not None:
        return cached
    try:
        resolved = frozenset(QFontDatabase.families())
    except Exception:
        return frozenset()
    _AVAILABLE_FONT_FAMILIES = resolved
    return resolved


def _resolve_primary_font_family(fams: tuple[str, ...], fallback: str) -> str:
    if QGuiApplication.instance() is None:
        return fallback
    key = (fallback, fams)
    cached = _FONT_PRIMARY_CACHE.get(key)
    if cached is not None:
        return cached
    available = _cached_available_font_families()
    chosen = fallback
    for fam in fams:
        if fam in available:
            chosen = fam
            break
    _FONT_PRIMARY_CACHE[key] = chosen
    return chosen


def _copy_cached_font(
    family: str,
    fams: tuple[str, ...],
    point_size: float,
    *,
    weight: int | None = None,
    italic: bool = False,
    monospace: bool = False,
) -> QFont:
    w_key = int(weight) if weight is not None else -1
    key = (family, fams, float(point_size), w_key, bool(italic), bool(monospace))
    proto = _FONT_PROTO_CACHE.get(key)
    if proto is None:
        proto = QFont(family)
        proto.setFamilies(list(fams))
        if monospace:
            proto.setStyleHint(QFont.Monospace)
        proto.setPointSizeF(float(point_size))
        if weight is not None:
            proto.setWeight(QFont.Weight(weight))
        if italic:
            proto.setItalic(True)
        if len(_FONT_PROTO_CACHE) >= _MAX_FONT_PROTO_CACHE:
            _FONT_PROTO_CACHE.clear()
        _FONT_PROTO_CACHE[key] = proto
    return QFont(proto)


def studio_font(scale_pct: int = 100) -> QFont:
    """Select the crispest modern system font available on desktop with user scale."""
    fams = (
        font_families_for_platform("darwin")
        if (sys.platform == "darwin" and FONT_FAMILIES[:1] != (".AppleSystemUIFont",))
        else FONT_FAMILIES
    )
    fallback = ".AppleSystemUIFont" if sys.platform == "darwin" else "Microsoft YaHei UI"
    chosen = _resolve_primary_font_family(fams, fallback)
    base_pt = round(9.5 * max(85, min(130, int(scale_pct or 100))) / 100.0, 2)
    return _copy_cached_font(chosen, fams, base_pt, weight=None, italic=False, monospace=False)


def mono_font(point_size: float | None = None, *, bold: bool = False) -> QFont:
    """Return crisp monospace font for tabular speeds, sizes, codes, and SHA-256 hashes."""
    fams = (
        mono_font_families_for_platform("darwin")
        if (sys.platform == "darwin" and MONO_FONT_FAMILIES[:1] != ("SF Mono",))
        else MONO_FONT_FAMILIES
    )
    fallback = "SF Mono" if sys.platform == "darwin" else "Consolas"
    chosen = _resolve_primary_font_family(fams, fallback)
    if point_size is not None:
        pt = float(point_size)
    else:
        scale = max(85, min(130, int(getattr(studio_theme, "scale_pct", 100) or 100)))
        pt = round(9.0 * scale / 100.0, 2)
    weight = int(QFont.Weight.DemiBold) if bold else None
    return _copy_cached_font(chosen, fams, pt, weight=weight, italic=False, monospace=True)


def _hex_to_colorref(hex_color: str) -> int:
    c = QColor(hex_color)
    return (c.blue() << 16) | (c.green() << 8) | c.red()


def apply_windows_titlebar(widget: QWidget, theme_name: str | None = None) -> bool:
    """Sync Windows 10/11 DWM immersive dark mode, caption color & border color with active Studio theme."""
    if sys.platform != "win32" or widget is None:
        return False
    try:
        app = QGuiApplication.instance()
        if app is not None and app.platformName().lower() in ("offscreen", "minimal"):
            return False
        hwnd = int(widget.winId())
        if not hwnd:
            return False
        dwmapi = ctypes.windll.dwmapi
        th = theme_name or studio_theme.name
        is_dark = 1 if th in DARK_THEMES else 0
        t = resolved_tokens(th, studio_theme.accent_key)
        dark_val = ctypes.c_int(is_dark)
        # DWMWA_USE_IMMERSIVE_DARK_MODE (20, fallback 19)
        res = dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        if res != 0:
            dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        # DWMWA_CAPTION_COLOR (35), DWMWA_BORDER_COLOR (34) & DWMWA_WINDOW_CORNER_PREFERENCE (33 = DWMWCP_ROUND)
        cap_color = ctypes.c_uint32(_hex_to_colorref(t["surface"]))
        border_color = ctypes.c_uint32(_hex_to_colorref(t["border"]))
        corner_pref = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap_color), ctypes.sizeof(cap_color))
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border_color), ctypes.sizeof(border_color))
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner_pref), ctypes.sizeof(corner_pref))
        return True
    except Exception:
        return False


def _resolve_icon_dpr(dpr: float | None = None) -> float:
    """Resolve effective icon DPR (clamped to [1.0, 3.0], fallback 2.0)."""
    if dpr is not None:
        return max(1.0, min(3.0, float(dpr)))
    try:
        app = QGuiApplication.instance()
        screen = app.primaryScreen() if isinstance(app, QGuiApplication) else None
        if screen is not None:
            val = float(screen.devicePixelRatio())
            if val > 0:
                return max(1.0, min(3.0, val))
    except Exception:
        pass
    return 2.0


def studio_pixmap(name: str, color_hex: str, size: int = 16, dpr: float | None = None) -> QPixmap:
    """Render an inline Lucide-style SVG icon sharply into a HiDPI-aware cached QPixmap."""
    logical_size = max(1, int(size))
    dpr_f = _resolve_icon_dpr(dpr)
    px = max(8, int(round(float(logical_size) * dpr_f)))
    key = (name, color_hex.lower(), logical_size, px)
    pm = _ICON_CACHE.get(key)
    if pm is not None and not pm.isNull():
        return pm
    pm = QPixmap(px, px)
    pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(px / float(logical_size))
    body = _SVG_PATHS.get(name, _SVG_PATHS["bolt"])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="{px}" height="{px}" '
        f'fill="none" stroke="{color_hex}" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round">'
        f'{body}</svg>'
    ).encode("utf-8")
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    if _QSvgRenderer is not None:
        renderer = _QSvgRenderer(QByteArray(svg))
        if renderer.isValid():
            renderer.render(p, QRectF(0, 0, float(logical_size), float(logical_size)))
        else:
            p.setPen(QColor(color_hex))
            p.drawEllipse(QRectF(3, 3, max(1.0, logical_size - 6), max(1.0, logical_size - 6)))
    else:
        p.setPen(QColor(color_hex))
        p.drawEllipse(QRectF(3, 3, max(1.0, logical_size - 6), max(1.0, logical_size - 6)))
    p.end()
    if len(_ICON_CACHE) > 512:
        _ICON_CACHE.clear()
    _ICON_CACHE[key] = pm
    return pm


def studio_icon(name: str, color_hex: str, size: int = 16, dpr: float | None = None) -> QIcon:
    return QIcon(studio_pixmap(name, color_hex, size=size, dpr=dpr))


_COMPILED_QSS_CACHE: dict[tuple[str, str, str, int], str] = {}


def _build_music_downloader_qss_from_tokens(t: dict[str, str]) -> str:
    return f"""
    /* Aggregate Music Downloader Page (hoisted global rules) */
    QWidget#musicDownloaderPage {{
        background: {t['bg']};
        color: {t['text']};
    }}
    QFrame#musicDlSearchCard, QFrame#musicDlQueueDock,
    QFrame#musicDlEmptyPanel, QFrame#musicDlBatchToolbar {{
        background: {t['card']};
        border: 1px solid {t['border']};
        border-radius: 12px;
    }}
    QFrame#musicDlHistoryPanel {{
        background: transparent;
        border: none;
    }}
    QLabel#musicDlPageTitle, QLabel#musicDlEmptyTitle,
    QLabel#musicDlRowTitle, QLabel#musicDlHistoryTitle {{
        color: {t['text']};
        background: transparent;
    }}
    QLabel#musicDlPageSub, QLabel#musicDlStatusLbl, QLabel#musicDlEmptyHint,
    QLabel#musicDlChipHdr, QLabel#musicDlRowSub, QLabel#musicDlRowIdx,
    QLabel#musicDlRowDur, QLabel#musicDlPrefLbl, QLabel#musicDlBatchSummary,
    QLabel#musicDlHistoryDetail, QLabel#musicDlHistoryEmpty, QLabel#musicDlHistoryCap {{
        color: {t['muted']};
        background: transparent;
    }}
    QLineEdit#musicDlSearchEdit {{
        background: {t['input']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 8px;
        padding: 4px 12px;
        selection-background-color: {t['accent']};
        selection-color: {t['accent_fg']};
    }}
    QLineEdit#musicDlSearchEdit:focus {{
        border: 1px solid {t['accent']};
    }}
    QComboBox#musicDlQualityCombo, QComboBox#musicDlRowQuality,
    QComboBox#musicDlTemplateCombo {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 8px;
        padding: 3px 10px;
    }}
    QComboBox#musicDlQualityCombo:hover, QComboBox#musicDlRowQuality:hover,
    QComboBox#musicDlTemplateCombo:hover {{
        border-color: {t['accent']};
    }}
    QComboBox#musicDlQualityCombo QAbstractItemView,
    QComboBox#musicDlRowQuality QAbstractItemView,
    QComboBox#musicDlTemplateCombo QAbstractItemView {{
        background: {t['card']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        selection-background-color: {t['accent_bg']};
        selection-color: {t['accent']};
    }}
    QPushButton#musicDlSearchBtn, QPushButton#musicDlBatchBtn {{
        background: {t['accent']};
        color: {t['accent_fg']};
        border: none;
        border-radius: 8px;
        padding: 4px 12px;
        font-weight: 600;
    }}
    QPushButton#musicDlSearchBtn:hover, QPushButton#musicDlBatchBtn:hover {{
        background: {t['accent_hover']};
    }}
    QPushButton#musicDlSourcesBtn, QPushButton#musicDlDirBtn, QPushButton#musicDlOpenDirBtn,
    QPushButton#musicDlUtilBtn, QPushButton#musicDlQuickChip, QPushButton#musicDlQueueActionBtn,
    QPushButton#musicDlHistoryToggleBtn, QPushButton#musicDlQueueToggleBtn {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 8px;
        padding: 4px 10px;
    }}
    QPushButton#musicDlSourcesBtn:hover, QPushButton#musicDlDirBtn:hover,
    QPushButton#musicDlOpenDirBtn:hover, QPushButton#musicDlUtilBtn:hover,
    QPushButton#musicDlQuickChip:hover, QPushButton#musicDlQueueActionBtn:hover,
    QPushButton#musicDlHistoryToggleBtn:hover, QPushButton#musicDlQueueToggleBtn:hover {{
        border-color: {t['accent']};
        color: {t['text']};
    }}
    QPushButton#musicDlHistoryToggleBtn:checked, QPushButton#musicDlQueueToggleBtn:checked {{
        background: {t['accent_bg']};
        color: {t['accent']};
        border-color: {t['accent']};
        font-weight: 600;
    }}
    QPushButton#musicDlFilterPill {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 13px;
        padding: 2px 10px;
    }}
    QPushButton#musicDlFilterPill:checked {{
        background: {t['accent_bg']};
        color: {t['accent']};
        border-color: {t['accent']};
        font-weight: 600;
    }}
    QCheckBox#musicDlArtistDirChk, QCheckBox#musicDlLrcSidecarChk,
    QCheckBox#musicDlEmbedLyricsChk {{
        color: {t['text']};
        spacing: 6px;
    }}
    QScrollArea#musicDlResultsScroll, QWidget#musicDlResultsContainer,
    QScrollArea#musicDlHistoryScroll, QWidget#musicDlHistoryContainer {{
        background: transparent;
        border: none;
    }}
    QFrame#musicDlTrackRow {{
        background: {t['card']};
        border: 1px solid {t['border']};
        border-radius: 8px;
    }}
    QFrame#musicDlTrackRow:hover {{
        border-color: {t['accent']};
        background: {t['card2']};
    }}
    QFrame#musicDlHistoryRow {{
        background: {t['card2']};
        border: 1px solid {t['border']};
        border-radius: 8px;
    }}
    QLabel#musicDlQualityBadge {{
        background: {t['card2']};
        color: {t['muted']};
        border: 1px solid {t['border_strong']};
        border-radius: 6px;
        padding: 2px 7px;
        font-weight: 600;
    }}
    QLabel#musicDlQualityBadge[lossless="true"] {{
        background: {t['accent_bg']};
        color: {t['accent']};
        border: 1px solid {t['accent']};
    }}
    QLabel#musicDlHistoryBadge {{
        background: {t['accent_bg']};
        color: {t['accent']};
        border-radius: 6px;
        padding: 2px 7px;
        font-weight: 600;
    }}
    QLabel#musicDlHistoryBadge[tone="ok"] {{
        background: {t['ok_bg']};
        color: {t['ok']};
    }}
    QLabel#musicDlHistoryBadge[tone="danger"] {{
        background: {t['err_bg']};
        color: {t['err']};
    }}
    QLabel#musicDlRowStateLbl[tone="accent"] {{
        color: {t['accent']};
        background: transparent;
    }}
    QLabel#musicDlRowStateLbl[tone="ok"] {{
        color: {t['ok']};
        background: transparent;
    }}
    QLabel#musicDlRowStateLbl[tone="warn"] {{
        color: {t['warn']};
        background: transparent;
    }}
    QLabel#musicDlRowStateLbl[tone="danger"] {{
        color: {t['err']};
        background: transparent;
    }}
    QLabel#musicDlRowStateLbl[tone="muted"] {{
        color: {t['muted']};
        background: transparent;
    }}
    QPushButton#musicDlRowBtn, QPushButton#musicDlHistoryRowBtn {{
        background: {t['accent_bg']};
        color: {t['accent']};
        border: 1px solid {t['accent']};
        border-radius: 8px;
        padding: 3px 10px;
        font-weight: 600;
    }}
    QPushButton#musicDlRowBtn:hover, QPushButton#musicDlHistoryRowBtn:hover {{
        background: {t['accent']};
        color: {t['accent_fg']};
    }}
    QPushButton#musicDlRowBtn[tone="done"], QPushButton#musicDlHistoryRowBtn[tone="done"] {{
        background: {t['ok_bg']};
        color: {t['ok']};
        border: 1px solid {t['ok']};
    }}
    QPushButton#musicDlRowBtn[tone="done"]:hover, QPushButton#musicDlHistoryRowBtn[tone="done"]:hover {{
        background: {t['ok']};
        color: {t['accent_fg']};
    }}
    QPushButton#musicDlRowBtn[tone="cancel"], QPushButton#musicDlQueueCancelBtn {{
        background: {t['err_bg']};
        color: {t['err']};
        border: 1px solid {t['err']};
        border-radius: 8px;
        padding: 3px 10px;
        font-weight: 600;
    }}
    QPushButton#musicDlRowBtn[tone="cancel"]:hover, QPushButton#musicDlQueueCancelBtn:hover {{
        background: {t['err']};
        color: {t['accent_fg']};
    }}
    QPushButton#musicDlRowBtn[tone="retry"], QPushButton#musicDlHistoryRowBtn[tone="retry"] {{
        background: {t['card2']};
        color: {t['warn']};
        border: 1px solid {t['warn']};
    }}
    QPushButton#musicDlRowBtn[tone="retry"]:hover, QPushButton#musicDlHistoryRowBtn[tone="retry"]:hover {{
        background: {t['warn']};
        color: {t['accent_fg']};
    }}
    QProgressBar#musicDlRowProgress, QProgressBar#musicDlQueueProgress {{
        background: {t['track']};
        border: 1px solid {t['border_strong']};
        border-radius: 4px;
    }}
    QProgressBar#musicDlRowProgress::chunk, QProgressBar#musicDlQueueProgress::chunk {{
        background: {t['accent']};
        border-radius: 4px;
    }}
    QLabel#musicDlQueueTitle {{
        color: {t['text']};
        font-weight: 600;
        background: transparent;
    }}
    QLabel#musicDlQueueSpeed {{
        color: {t['accent']};
        background: transparent;
    }}
    """


def build_music_downloader_qss(th: str, *, accent_key: str = "cobalt") -> str:
    """Compile standalone fallback stylesheet for MusicHubPage when global ogStudio QSS is inactive."""
    return _build_music_downloader_qss_from_tokens(resolved_tokens(th, accent_key))


def _build_transfers_page_qss_from_tokens(t: dict[str, str], m: dict[str, int], *, is_dark: bool) -> str:
    bg_hex = t["bg"]
    surface_hex = t["surface"]
    card_hex = t["card"]
    card2_hex = t["card2"]
    input_hex = t["input"]
    hover_hex = t["hover"]
    pressed_hex = t["pressed"]
    sel_hex = t["sel"]
    divider_hex = t["divider"]
    border_hex = t["qss_border"]
    border_strong_hex = t["qss_border_strong"]
    border_solid_hex = t["border_strong"]
    accent_hex = t["accent"]
    err_bg_hex = t["err_bg"]

    pri_bg = t["accent"]
    pri_hover = t["accent_hover"]
    pri_pressed = t["accent_pressed"]
    pri_fg = ensure_wcag_contrast(t["accent_fg"], (pri_bg, pri_hover, pri_pressed), min_ratio=4.5)

    all_surfaces = (bg_hex, surface_hex, card_hex, card2_hex, input_hex, hover_hex, sel_hex)
    text_fg = ensure_wcag_contrast(t["text"], all_surfaces, min_ratio=4.5)
    muted_fg = ensure_wcag_contrast(t["muted"], all_surfaces, min_ratio=4.5)
    subtle_fg = ensure_wcag_contrast(
        t["subtle"], (bg_hex, surface_hex, card_hex, card2_hex, input_hex), min_ratio=4.5
    )
    disabled_fg = t["disabled"]

    seg_pill_bg = card2_hex if is_dark else card_hex
    seg_idle_fg = ensure_wcag_contrast(t["muted"], (input_hex, hover_hex), min_ratio=4.5)
    seg_active_fg = ensure_wcag_contrast(t["text"], (seg_pill_bg, input_hex), min_ratio=4.5)

    btn_fg = ensure_wcag_contrast(t["text"], (card2_hex, hover_hex, pressed_hex), min_ratio=4.5)
    ghost_fg = ensure_wcag_contrast(
        t["muted"], (bg_hex, surface_hex, card_hex, card2_hex, hover_hex), min_ratio=4.5
    )
    pill_idle_fg = ensure_wcag_contrast(
        t["muted"], (bg_hex, surface_hex, card_hex, card2_hex), min_ratio=4.5
    )

    ok_on_surface = ensure_wcag_contrast(t["ok"], (surface_hex, card_hex), min_ratio=4.5)
    warn_on_surface = ensure_wcag_contrast(t["warn"], (surface_hex, card_hex), min_ratio=4.5)
    err_on_surface = ensure_wcag_contrast(t["err"], (surface_hex, card_hex), min_ratio=4.5)
    err_on_badge = ensure_wcag_contrast(t["err"], (err_bg_hex,), min_ratio=4.5)

    card_r = int(m["card_r"])
    btn_py = int(m["btn_py"])
    btn_px = int(m["btn_px"])
    pill_py = int(m["pill_py"])
    pill_px = int(m["pill_px"])

    return f"""
    /* Transfers Hub Page (hoisted global WCAG AA rules) */
    QWidget#studioTransfersPage {{
        background: {bg_hex};
        color: {text_fg};
    }}
    QWidget#studioTransfersPage QLabel {{
        background: transparent;
        color: {text_fg};
    }}
    QWidget#studioTransfersPage QLabel[role="title"],
    QWidget#studioTransfersPage QLabel[role="section"],
    QWidget#studioTransfersPage QLabel[role="strong"] {{
        color: {text_fg};
    }}
    QWidget#studioTransfersPage QLabel[role="muted"] {{
        color: {muted_fg};
    }}
    QWidget#studioTransfersPage QLabel[role="subtle"] {{
        color: {subtle_fg};
    }}
    QWidget#studioTransfersPage QLabel[role="ok"] {{
        color: {ok_on_surface};
    }}
    QWidget#studioTransfersPage QLabel[role="warn"] {{
        color: {warn_on_surface};
    }}
    QWidget#studioTransfersPage QLabel[role="err"],
    QWidget#studioTransfersPage QLabel[role="danger"] {{
        color: {err_on_surface};
    }}
    QWidget#studioTransfersPage QFrame#studioSegmentBox {{
        background: {input_hex};
        border: 1px solid {border_hex};
        border-radius: 8px;
    }}
    QWidget#studioTransfersPage QFrame#studioSegmentBox QPushButton {{
        background: transparent;
        color: {seg_idle_fg};
        border: none;
        border-radius: 6px;
        padding: 5px 12px;
        font-weight: 500;
    }}
    QWidget#studioTransfersPage QFrame#studioSegmentBox QPushButton:hover {{
        color: {text_fg};
    }}
    QWidget#studioTransfersPage QFrame#studioSegmentBox QPushButton:checked {{
        background: transparent;
        color: {seg_active_fg};
        font-weight: 600;
    }}
    QWidget#studioTransfersPage QFrame#studioCard,
    QWidget#studioTransfersPage QFrame[card="true"] {{
        background: {card_hex};
        border: 1px solid {border_hex};
        border-radius: {card_r}px;
    }}
    QWidget#studioTransfersPage QFrame#studioSurfaceCard {{
        background: {surface_hex};
        border: 1px solid {border_hex};
        border-radius: {card_r}px;
    }}
    QWidget#studioTransfersPage QFrame#studioKpiCard {{
        background: {surface_hex};
        border: 1px solid {border_hex};
        border-radius: 12px;
    }}
    QWidget#studioTransfersPage QFrame#studioSplitInspector {{
        background: {surface_hex};
        border: 1px solid {border_strong_hex};
        border-radius: {card_r}px;
    }}
    QWidget#studioTransfersPage QFrame#studioInlineCodeBar,
    QWidget#studioTransfersPage QFrame#studioBulkBar {{
        background: {card2_hex};
        border: 1px solid {accent_hex};
        border-radius: 12px;
    }}
    QWidget#studioTransfersPage QFrame#studioEmptyState {{
        background: transparent;
        border: 1px solid {border_hex};
        border-radius: 12px;
    }}
    QWidget#studioTransfersPage QFrame#studioDialogDivider {{
        background: {divider_hex};
        border: none;
    }}
    QWidget#studioTransfersPage QLineEdit,
    QWidget#studioTransfersPage QPlainTextEdit,
    QWidget#studioTransfersPage QComboBox {{
        background: {input_hex};
        color: {text_fg};
        border: 1px solid {border_hex};
        border-radius: 8px;
        padding: 6px 10px;
        selection-background-color: {sel_hex};
        selection-color: {text_fg};
    }}
    QWidget#studioTransfersPage QLineEdit:focus,
    QWidget#studioTransfersPage QPlainTextEdit:focus,
    QWidget#studioTransfersPage QComboBox:focus {{
        border: 1px solid {accent_hex};
    }}
    QWidget#studioTransfersPage QCheckBox {{
        color: {text_fg};
        spacing: 8px;
    }}
    QWidget#studioTransfersPage QPushButton {{
        background: {card2_hex};
        color: {btn_fg};
        border: 1px solid {border_hex};
        border-radius: 8px;
        padding: {btn_py}px {btn_px}px;
        font-weight: 500;
    }}
    QWidget#studioTransfersPage QPushButton:hover {{
        background: {hover_hex};
        color: {text_fg};
        border-color: {border_strong_hex};
    }}
    QWidget#studioTransfersPage QPushButton:pressed {{
        background: {pressed_hex};
        color: {text_fg};
    }}
    QWidget#studioTransfersPage QPushButton:disabled {{
        background: {card_hex};
        color: {disabled_fg};
        border-color: {border_hex};
    }}
    QWidget#studioTransfersPage QPushButton[tier="primary"] {{
        background: {pri_bg};
        color: {pri_fg};
        border: 1px solid {pri_bg};
        border-radius: 8px;
        font-weight: 600;
    }}
    QWidget#studioTransfersPage QPushButton[tier="primary"]:hover {{
        background: {pri_hover};
        color: {pri_fg};
        border-color: {pri_hover};
    }}
    QWidget#studioTransfersPage QPushButton[tier="primary"]:pressed {{
        background: {pri_pressed};
        color: {pri_fg};
        border-color: {pri_pressed};
    }}
    QWidget#studioTransfersPage QPushButton[tier="ghost"] {{
        background: transparent;
        color: {ghost_fg};
        border: 1px solid transparent;
    }}
    QWidget#studioTransfersPage QPushButton[tier="ghost"]:hover {{
        background: {hover_hex};
        color: {text_fg};
    }}
    QWidget#studioTransfersPage QPushButton[tier="danger"] {{
        background: {err_bg_hex};
        color: {err_on_badge};
        border: 1px solid {err_on_badge};
        font-weight: 600;
    }}
    QWidget#studioTransfersPage QPushButton[pill="true"] {{
        border-radius: 13px;
        padding: {pill_py}px {pill_px}px;
        background: transparent;
        color: {pill_idle_fg};
        border: 1px solid {border_solid_hex};
        font-weight: 500;
    }}
    QWidget#studioTransfersPage QPushButton[pill="true"]:hover {{
        background: {hover_hex};
        color: {text_fg};
        border-color: {accent_hex};
    }}
    QWidget#studioTransfersPage QPushButton[pill="true"]:checked {{
        background: {pri_bg};
        color: {pri_fg};
        border-color: {pri_bg};
        font-weight: 600;
    }}
    QWidget#studioTransfersPage QPushButton[tier="primary"][pill="true"] {{
        background: {pri_bg};
        color: {pri_fg};
        border: 1px solid {pri_bg};
        border-radius: 13px;
        padding: {pill_py}px {pill_px}px;
        font-weight: 600;
    }}
    QWidget#studioTransfersPage QPushButton[tier="primary"][pill="true"]:hover {{
        background: {pri_hover};
        color: {pri_fg};
        border-color: {pri_hover};
    }}
    QWidget#studioTransfersPage QPushButton[tier="primary"][pill="true"]:pressed {{
        background: {pri_pressed};
        color: {pri_fg};
        border-color: {pri_pressed};
    }}
    QWidget#studioTransfersPage QPushButton[bridge="active"] {{
        color: {btn_fg};
        background: {card2_hex};
        border: 1px solid {border_strong_hex};
        font-weight: 600;
    }}
    QWidget#studioTransfersPage QListView {{
        background: transparent;
        border: none;
        outline: none;
    }}
    """


def build_transfers_page_qss(
    th: str,
    *,
    accent_key: str = "cobalt",
    density: str = "comfortable",
) -> str:
    """Compile standalone fallback stylesheet for TransfersPage when global ogStudio QSS is inactive."""
    resolved_th = th if th in TOKENS else resolve_studio_theme(th)
    t = resolved_tokens(resolved_th, accent_key)
    m = DENSITY_METRICS.get(density, DENSITY_METRICS["comfortable"])
    return _build_transfers_page_qss_from_tokens(t, m, is_dark=(resolved_th in DARK_THEMES))


def _build_live_stage_qss_from_tokens(t: dict[str, str]) -> str:
    return f"""
    /* Live Hub Stage, Transport & Overlays (hoisted global rules) */
    #studioLiveEpgPanel, #studioLiveDetailCard {{
        background: transparent;
        border: none;
        border-top: 1px solid {t['divider']};
        border-radius: 0px;
    }}
    #studioLiveStageCtrlBar {{
        background: {t['card']};
        border: 1px solid {t['border']};
        border-radius: 8px;
    }}
    #studioLiveStageVolSlider::groove:horizontal {{
        height: 4px;
        background: {t['track']};
        border-radius: 2px;
    }}
    #studioLiveStageVolSlider::sub-page:horizontal {{
        height: 4px;
        background: {t['accent']};
        border-radius: 2px;
    }}
    #studioLiveStageVolSlider::handle:horizontal {{
        width: 12px;
        height: 12px;
        margin: -4px 0px;
        border-radius: 6px;
        background: {t['accent']};
        border: 1px solid {t['border_strong']};
    }}
    #studioLiveStageRecallPill, #studioLiveStageRoutePill {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 13px;
        padding: 3px 8px;
        font-weight: 500;
    }}
    #studioLiveStageRecallPill:hover, #studioLiveStageRoutePill:hover {{
        background: {t['hover']};
        border-color: {t['border_strong']};
    }}
    #studioLiveStageRecallPill:disabled {{
        color: {t['disabled']};
    }}
    #studioLivePolicyPanel {{
        background: {t['card2']};
        border: 1px solid {t['divider']};
        border-radius: 8px;
    }}
    #studioLiveFailoverBanner {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 8px;
    }}
    #studioLiveFailoverBanner[state="err"] {{
        background: {t['err_bg']};
        border: 1px solid {t['err']};
    }}
    #studioLiveFailoverBanner QLabel {{
        color: {t['text']};
        background: transparent;
        border: none;
    }}
    #studioLiveRecentPill, #studioLiveFavPill {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 13px;
        padding: 4px 10px;
        font-weight: 500;
    }}
    #studioLiveRecentPill:hover, #studioLiveFavPill:hover {{
        background: {t['hover']};
        border-color: {t['border_strong']};
    }}
    #studioLiveRecentPill:checked, #studioLiveFavPill:checked {{
        background: {t['accent_bg']};
        color: {t['accent']};
        border: 1px solid {t['accent']};
        font-weight: 600;
    }}
    #studioLiveRecentStrip, #studioLiveRecentStripScroll, #studioLiveRecentStripBar {{
        background: transparent;
        border: none;
    }}
    QPushButton[liveRecentChip="true"] {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 12px;
        padding: 2px 9px;
        font-weight: 500;
    }}
    QPushButton[liveRecentChip="true"]:hover {{
        background: {t['hover']};
        border-color: {t['border_strong']};
    }}
    QPushButton[liveRecentChip="true"][liveRecentActive="true"] {{
        background: {t['accent']};
        color: {t['accent_fg']};
        border: 1px solid {t['accent']};
        font-weight: 600;
    }}
    #studioLiveModeBar {{
        background: {t['card2']};
        border: 1px solid {t['border']};
        border-radius: 8px;
    }}
    QPushButton[liveModeBtn="true"] {{
        background: transparent;
        color: {t['text']};
        border: none;
        border-radius: 6px;
        padding: 3px 6px;
        font-weight: 500;
    }}
    QPushButton[liveModeBtn="true"]:hover {{
        background: {t['hover']};
    }}
    QPushButton[liveModeBtn="true"]:checked {{
        background: {t['accent']};
        color: {t['accent_fg']};
        font-weight: 600;
    }}
    QPushButton[liveCatChip="true"] {{
        background: {t['surface3']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 6px;
        padding: 3px 8px;
        font-size: 12px;
        text-align: left;
    }}
    QPushButton[liveCatChip="true"]:hover {{
        background: {t['hover']};
        border-color: {t['accent']};
    }}
    #studioLiveKeypadOsd {{
        background: {t['surface3']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 12px;
        padding: 6px 16px;
        font-weight: 700;
    }}
    #studioLiveStageOsd {{
        background: {t['surface3']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 12px;
        padding: 6px 14px;
        font-weight: 600;
    }}
    #studioLiveFsEpgBar {{
        background: {t['surface3']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 8px;
    }}
    #studioLiveFsEpgTitle {{
        color: {t['text']};
        background: transparent;
        border: none;
        font-weight: 600;
    }}
    #studioLiveFsDrawer {{
        background: {t['surface']};
        border-right: 1px solid {t['border_strong']};
    }}
    """


def build_live_stage_qss(th: str, *, accent_key: str = "cobalt") -> str:
    """Compile standalone fallback stylesheet for LiveHubPage stage controls."""
    return _build_live_stage_qss_from_tokens(resolved_tokens(th, accent_key))


def build_studio_qss(th: str, *, accent_key: str = "cobalt", density: str = "comfortable", scale_pct: int = 100) -> str:
    """Cohesive Linear / Raycast inspired Studio 8.0 stylesheet supporting 4 themes, 6 accents, 3 densities & scaling."""
    cache_key = (str(th), str(accent_key), str(density), int(scale_pct or 100))
    cached_qss = _COMPILED_QSS_CACHE.get(cache_key)
    if cached_qss is not None:
        return cached_qss
    t = resolved_tokens(th, accent_key)
    m = DENSITY_METRICS.get(density, DENSITY_METRICS["comfortable"])
    k = max(85, min(130, int(scale_pct or 100))) / 100.0
    display_pt = round(20.5 * k, 1)
    title_pt = round(16.5 * k, 1)
    sec_pt = round(11.8 * k, 1)
    brand_pt = round(10.6 * k, 1)
    chip_pt = round(8.8 * k, 1)
    head_pt = round(8.5 * k, 1)
    omni_pt = round(9.8 * k, 1)
    is_dark = th in DARK_THEMES
    pri_bg = "#ffffff" if is_dark else t["accent"]
    pri_fg = "#09090b" if is_dark else t["accent_fg"]
    pri_hover = "#e4e4e7" if is_dark else t["accent_hover"]
    pri_pressed = "#d4d4d8" if is_dark else t["accent_pressed"]
    chev_down_url = _qss_svg_url("chevron_down", t["muted"], stroke=2.2)
    chev_up_url = _qss_svg_url("chevron_up", t["muted"], stroke=2.2)
    check_url = _qss_svg_url("check", t["accent_fg"], stroke=2.8)
    combo_arrow_qss = (
        f'QComboBox::down-arrow {{ image: url("{chev_down_url}"); width: 12px; height: 12px; }}'
        if chev_down_url else ""
    )
    spin_arrow_qss = (
        f'QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url("{chev_up_url}"); width: 10px; height: 10px; }}\n'
        f'    QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url("{chev_down_url}"); width: 10px; height: 10px; }}'
        if (chev_up_url and chev_down_url) else ""
    )
    chk_img_qss = f'image: url("{check_url}");' if check_url else ""
    qss = f"""
    QMainWindow#ogStudio, QDialog#ogStudioModal, QDialog[studioModal="true"], QWidget#ogStudioRoot, QWidget[studioModal="true"] {{
        background: {t['bg']};
        color: {t['text']};
    }}
    QLabel {{
        background: transparent;
    }}
    QLabel[role="body"] {{ font-weight: 400; color: {t['text']}; }}
    QLabel[role="muted"] {{ color: {t['muted']}; }}
    QLabel[role="subtle"] {{ color: {t['subtle']}; }}
    QLabel[role="strong"] {{ font-weight: 600; color: {t['text']}; }}
    QLabel[role="display"], QLabel[role="h1"] {{ font-size: {display_pt}pt; font-weight: 700; color: {t['text']}; }}
    QLabel[role="title"] {{ font-size: {title_pt}pt; font-weight: 700; color: {t['text']}; }}
    QLabel[role="h2"], QLabel[role="section"] {{ font-size: {sec_pt}pt; font-weight: 600; color: {t['text']}; }}
    QLabel[role="heading"] {{ font-size: {head_pt}pt; font-weight: 600; color: {t['subtle']}; }}
    QLabel[role="eyebrow"] {{ font-size: {head_pt}pt; font-weight: 600; color: {t['accent']}; }}
    QLabel[role="ok"] {{ color: {t['ok']}; }}
    QLabel[role="warn"] {{ color: {t['warn']}; }}
    QLabel[role="err"] {{ color: {t['err']}; }}
    QLabel[role="danger"] {{ color: {t['err']}; font-weight: 600; }}
    QLabel[role="err_strong"] {{ color: {t['err']}; font-weight: 600; }}
    QLabel[role="warn_strong"] {{ color: {t['warn']}; font-weight: 600; }}
    QLabel#studioBrandTitle {{ font-size: {brand_pt}pt; font-weight: 700; color: {t['text']}; }}
    QLabel#studioBrandDot {{
        background: {t['accent']};
        color: {t['accent_fg']};
        border-radius: 6px;
        font-weight: 700;
        font-size: {brand_pt}pt;
    }}
    QPushButton#studioWorkspaceBtn {{
        background: transparent;
        border: 1px solid transparent;
        border-radius: 8px;
        padding: 3px 8px 3px 4px;
    }}
    QPushButton#studioWorkspaceBtn:hover {{
        background: {t['hover']};
        border: 1px solid {t['qss_border']};
    }}
    QPushButton#studioWorkspaceBtn:checked, QPushButton#studioWorkspaceBtn:pressed {{
        background: {t['card2']};
        border: 1px solid {t['qss_border_strong']};
    }}
    QFrame#studioWorkspacePopover {{
        background: {t['card']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: 12px;
    }}
    QPushButton#studioWorkspaceItem {{
        background: transparent;
        border: 1px solid transparent;
        border-radius: 8px;
        text-align: left;
        padding: 8px 10px;
    }}
    QPushButton#studioWorkspaceItem:hover {{
        background: {t['hover']};
        border: 1px solid {t['qss_border']};
    }}
    QPushButton#studioWorkspaceItem[active="true"] {{
        background: {t['sel']};
        border: 1px solid {t['accent']};
    }}
    QLabel#studioPlatformChip {{
        background: {t['card2']};
        color: {t['muted']};
        border: 1px solid {t['qss_border']};
        border-radius: 12px;
        padding: 3px 10px;
        font-size: {chip_pt}pt;
    }}
    QLabel[mono="true"] {{ font-family: "Cascadia Mono", "JetBrains Mono", "Consolas", monospace; }}

    /* Linear / Raycast Calm Tonal Surfaces */
    QWidget#studioTopBar {{
        background: {t['surface']};
        border-bottom: 1px solid {t['qss_border']};
    }}
    QWidget#studioNavRail {{
        background: {t['surface']};
        border-right: 1px solid {t['qss_border']};
    }}
    QFrame#studioCard, QFrame[card="true"] {{
        background: {t['card']};
        border: 1px solid {t['qss_border']};
        border-radius: {m['card_r']}px;
    }}
    QFrame#studioCard[search_hit="true"], QFrame[card="true"][search_hit="true"] {{
        border: 1.5px solid {t['accent']};
    }}
    QFrame#studioSplitInspector {{
        background: {t['surface']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: {m['card_r']}px;
    }}
    QFrame#studioInlineCodeBar {{
        background: {t['card2']};
        border: 1px solid {t['accent']};
        border-radius: 12px;
    }}
    QFrame#studioHeroCard {{
        background: {t['card']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: 12px;
    }}
    QFrame#studioSurfaceCard {{
        background: {t['surface']};
        border: 1px solid {t['qss_border']};
        border-radius: {m['card_r']}px;
    }}
    QFrame#studioEmptyState {{
        background: transparent;
        border: 1px solid {t['qss_border']};
        border-radius: 12px;
    }}
    QFrame#studioNextBanner {{
        background: {t['card']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: 12px;
    }}
    QFrame#studioDropOverlay {{
        background: {t['scrim']};
        border: none;
    }}
    QFrame#studioDropCard {{
        background: {t['card']};
        border: 1.5px dashed {t['accent']};
        border-radius: 12px;
    }}
    QFrame#studioDrawer {{
        background: {t['surface']};
        border-left: 1px solid {t['qss_border_strong']};
    }}
    QFrame#studioPopover {{
        background: {t['card']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: 12px;
    }}
    QFrame#studioMiniPlayer, QFrame#studioMiniPill {{
        background: {t['card']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: 12px;
    }}
    QFrame#studioModalCard {{
        background: {t['card']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: 12px;
    }}
    QFrame#studioToast, QFrame#studioToastCard {{
        background: {t['card']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: 12px;
    }}
    QFrame#studioBulkBar, QFrame#studioDirtyBar, QFrame#studioFloatingDock {{
        background: {t['card2']};
        border: 1px solid {t['accent']};
        border-radius: 12px;
    }}
    QFrame#studioKpiCard {{
        background: {t['surface']};
        border: 1px solid {t['qss_border']};
        border-radius: 12px;
    }}
    QFrame#studioFilterDrawer {{
        background: {t['surface']};
        border: 1px solid {t['qss_border']};
        border-radius: 12px;
    }}
    QFrame#studioDialogDivider {{
        background: {t['divider']};
        border: none;
    }}
    QFrame[focusActive="true"] {{
        border: 1.5px solid {t['accent']};
        border-radius: 12px;
    }}
    QPushButton[roundIcon="true"] {{
        padding: 0px;
        border-radius: 13px;
    }}

    /* Navigation Rail Buttons (animated background & sliding accent rail painted in code) */
    QPushButton[nav="true"] {{
        background: transparent;
        color: {t['muted']};
        border: none;
        border-radius: 8px;
        text-align: left;
        padding: 0 11px;
        font-weight: 500;
    }}
    QPushButton[nav="true"]:hover {{
        color: {t['text']};
    }}
    QPushButton[nav="true"]:checked {{
        color: {t['text']};
        font-weight: 600;
    }}

    /* Standard & Tiered Buttons */
    QPushButton {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['qss_border']};
        border-radius: 8px;
        padding: {m['btn_py']}px {m['btn_px']}px;
        font-weight: 500;
    }}
    QPushButton:hover {{
        background: {t['hover']};
        border-color: {t['qss_border_strong']};
    }}
    QPushButton:pressed {{
        background: {t['pressed']};
    }}
    QPushButton:disabled {{
        color: {t['disabled']};
        background: {t['card']};
        border-color: {t['qss_border']};
    }}
    QPushButton[tier="primary"], QToolButton[tier="primary"] {{
        background: {pri_bg};
        color: {pri_fg};
        border: 1px solid {pri_bg};
        border-radius: 8px;
        font-weight: 600;
    }}
    QPushButton[tier="primary"]:hover, QToolButton[tier="primary"]:hover {{
        background: {pri_hover};
        border-color: {pri_hover};
    }}
    QPushButton[tier="primary"]:pressed, QToolButton[tier="primary"]:pressed {{
        background: {pri_pressed};
        border-color: {pri_pressed};
    }}
    QToolButton#musicPlayButton {{
        border-radius: 19px;
        padding: 0px;
    }}
    QPushButton[tier="ghost"] {{
        background: transparent;
        color: {t['muted']};
        border: 1px solid transparent;
    }}
    QPushButton[tier="ghost"]:hover {{
        background: {t['hover']};
        color: {t['text']};
    }}
    QPushButton[tier="win"] {{
        background: transparent;
        color: {t['muted']};
        border: none;
        border-radius: 6px;
        padding: 0px;
    }}
    QPushButton[tier="win"]:hover {{
        background: {t['hover']};
        color: {t['text']};
    }}
    QPushButton[tier="win_close"] {{
        background: transparent;
        color: {t['muted']};
        border: none;
        border-radius: 6px;
        padding: 0px;
    }}
    QPushButton[tier="win_close"]:hover {{
        background: #dc2626;
        color: #ffffff;
    }}
    QPushButton[tier="danger"] {{
        background: {t['err_bg']};
        color: {t['err']};
        border: 1px solid {t['err']};
    }}
    QPushButton[pill="true"], QToolButton[pill="true"] {{
        border-radius: 13px;
        padding: {m['pill_py']}px {m['pill_px']}px;
        background: transparent;
        color: {t['muted']};
        border: 1px solid {t['qss_border']};
        font-weight: 500;
    }}
    QPushButton[pill="true"]:hover, QToolButton[pill="true"]:hover {{
        background: {t['hover']};
        color: {t['text']};
        border-color: {t['qss_border_strong']};
    }}
    QPushButton[pill="true"]:checked, QToolButton[pill="true"]:checked {{
        background: {pri_bg};
        color: {pri_fg};
        border-color: {pri_bg};
        font-weight: 600;
    }}
    QPushButton[tier="primary"][pill="true"], QToolButton[tier="primary"][pill="true"] {{
        background: {pri_bg};
        color: {pri_fg};
        border: 1px solid {pri_bg};
        border-radius: 13px;
        padding: {m['pill_py']}px {m['pill_px']}px;
        font-weight: 600;
    }}
    QPushButton[tier="primary"][pill="true"]:hover, QToolButton[tier="primary"][pill="true"]:hover {{
        background: {pri_hover};
        color: {pri_fg};
        border-color: {pri_hover};
    }}
    QPushButton[tier="primary"][pill="true"]:pressed, QToolButton[tier="primary"][pill="true"]:pressed {{
        background: {pri_pressed};
        color: {pri_fg};
        border-color: {pri_pressed};
    }}
    QPushButton[tier="primary"][pill="true"]:disabled, QToolButton[tier="primary"][pill="true"]:disabled {{
        background: {t['card']};
        color: {t['disabled']};
        border-color: {t['qss_border']};
    }}
    QPushButton[tier="ghost"][pill="true"], QToolButton[tier="ghost"][pill="true"] {{
        background: transparent;
        color: {t['muted']};
        border: 1px solid transparent;
        border-radius: 13px;
        padding: {m['pill_py']}px {m['pill_px']}px;
        font-weight: 500;
    }}
    QPushButton[tier="ghost"][pill="true"]:hover, QToolButton[tier="ghost"][pill="true"]:hover {{
        background: {t['hover']};
        color: {t['text']};
        border-color: transparent;
    }}
    QPushButton[tier="ghost"][pill="true"]:checked, QToolButton[tier="ghost"][pill="true"]:checked {{
        background: {t['accent_bg']};
        color: {t['accent']};
        border-color: transparent;
        font-weight: 600;
    }}
    QPushButton[chrome="tool"], QToolButton[chrome="tool"] {{
        background: transparent;
        color: {t['muted']};
        border: none;
        border-radius: 6px;
        padding: 4px;
        font-weight: 500;
    }}
    QPushButton[chrome="tool"]:hover, QToolButton[chrome="tool"]:hover {{
        background: {t['hover']};
        color: {t['text']};
    }}
    QPushButton[chrome="tool"]:pressed, QToolButton[chrome="tool"]:pressed {{
        background: {t['pressed']};
        color: {t['text']};
    }}
    QPushButton[chrome="tool"]:checked, QToolButton[chrome="tool"]:checked {{
        background: {t['accent_bg']};
        color: {t['accent']};
        font-weight: 600;
    }}
    QPushButton[tier="subtle"], QToolButton[tier="subtle"] {{
        background: transparent;
        color: {t['muted']};
        border: none;
        border-radius: 8px;
        padding: {m['btn_py']}px {m['btn_px']}px;
        font-weight: 500;
    }}
    QPushButton[tier="subtle"]:hover, QToolButton[tier="subtle"]:hover {{
        background: {t['hover']};
        color: {t['text']};
    }}
    QPushButton[tier="subtle"]:pressed, QToolButton[tier="subtle"]:pressed {{
        background: {t['pressed']};
        color: {t['text']};
    }}
    QPushButton[tier="subtle"]:checked, QToolButton[tier="subtle"]:checked {{
        background: {t['accent_bg']};
        color: {t['accent']};
        font-weight: 600;
    }}
    QToolButton::menu-indicator {{
        image: none;
        width: 0px;
    }}
    QPushButton[bridge="active"] {{
        color: {t['text']};
        background: {t['card2']};
        border: 1px solid {t['qss_border_strong']};
        font-weight: 600;
    }}
    QPushButton[bridge="active"]:hover {{
        border-color: {t['accent']};
        color: {t['accent']};
    }}

    /* Segmented Container (gliding pill background painted by PillSegment) */
    QFrame#studioSegmentBox {{
        background: {t['input']};
        border: 1px solid {t['qss_border']};
        border-radius: 8px;
    }}
    QFrame#studioSegmentBox QPushButton {{
        background: transparent;
        color: {t['muted']};
        border: none;
        border-radius: 6px;
        padding: 5px 12px;
        font-weight: 500;
    }}
    QFrame#studioSegmentBox QPushButton:hover {{
        color: {t['text']};
    }}
    QFrame#studioSegmentBox QPushButton:checked {{
        background: transparent;
        color: {t['text']};
        font-weight: 600;
    }}

    QFrame#cinemaSearchBox {{
        background: {t['input']};
        border: 1px solid {t['qss_border']};
        border-radius: 8px;
    }}
    QFrame#cinemaSearchBox QLineEdit {{
        background: transparent;
        border: none;
    }}

    /* Inputs */
    QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit, QTimeEdit {{
        background: {t['input']};
        color: {t['text']};
        border: 1px solid {t['qss_border']};
        border-radius: 8px;
        padding: 6px 10px;
        selection-background-color: {t['sel']};
        selection-color: {t['text']};
    }}
    QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
        border: 1px solid {t['accent']};
    }}
    QPlainTextEdit[captureDragOver="true"], QPlainTextEdit[captureDragOver="true"]:focus {{
        border: 1.5px dashed {t['accent']};
        background: {t['accent_bg']};
    }}
    QComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: top right;
        border: none;
        width: 26px;
        background: transparent;
    }}
    {combo_arrow_qss}
    QComboBox QAbstractItemView {{
        background: {t['menu']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 8px;
        padding: 4px;
        selection-background-color: {t['sel']};
        selection-color: {t['text']};
        outline: none;
    }}
    QComboBox QAbstractItemView::item {{
        min-height: 26px;
        padding: 4px 10px;
        border-radius: 6px;
    }}
    QSpinBox::up-button, QDoubleSpinBox::up-button {{
        subcontrol-origin: border;
        subcontrol-position: top right;
        background: transparent;
        border: none;
        width: 22px;
        margin-top: 2px;
        margin-right: 3px;
    }}
    QSpinBox::down-button, QDoubleSpinBox::down-button {{
        subcontrol-origin: border;
        subcontrol-position: bottom right;
        background: transparent;
        border: none;
        width: 22px;
        margin-bottom: 2px;
        margin-right: 3px;
    }}
    QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover, QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
        background: {t['hover']};
        border-radius: 4px;
    }}
    {spin_arrow_qss}
    QLineEdit#studioOmniInput {{
        background: {t['input']};
        border: 1px solid {t['qss_border_strong']};
        border-radius: 17px;
        padding: 0 14px;
        font-size: {omni_pt}pt;
    }}
    QLineEdit#studioOmniInput:hover {{
        border-color: {t['border_strong']};
    }}
    QLineEdit#studioOmniInput:focus {{
        background: {t['card']};
        border: 1.5px solid {t['accent']};
    }}

    /* ScrollArea & Scrollbars */
    QScrollArea {{
        background: transparent;
        border: none;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 8px;
        margin: 2px;
    }}
    QScrollBar::handle:vertical {{
        background: {t['scroll']};
        border-radius: 4px;
        min-height: 28px;
    }}
    QScrollBar::handle:vertical:hover {{ background: {t['scroll_hover']}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 8px;
        margin: 2px;
    }}
    QScrollBar::handle:horizontal {{
        background: {t['scroll']};
        border-radius: 4px;
        min-width: 28px;
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; }}

    /* Tables / Lists inside embedded workbenches */
    QTableView, QTableWidget, QListView, QListWidget, QTreeWidget {{
        background: {t['card']};
        alternate-background-color: {t['surface']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: {m['card_r']}px;
        gridline-color: transparent;
        outline: none;
    }}
    QTableView[chromeless="true"], QTableWidget[chromeless="true"], QListView[chromeless="true"], QListWidget[chromeless="true"], QTreeWidget[chromeless="true"] {{
        background: transparent;
        border: none;
        border-radius: 0px;
    }}
    QTableView#netdiskFlatTable, QTableWidget#netdiskFlatTable {{
        border: none;
        border-top: 1px solid {t['divider']};
        border-radius: 0px;
    }}
    QTableView::item, QTableWidget::item, QListView::item, QListWidget::item {{
        padding: {m['cell_py']}px {m['cell_px']}px;
        color: {t['text']};
        border: none;
    }}
    QTableView::item:hover, QTableWidget::item:hover, QListView::item:hover, QListWidget::item:hover {{
        background: {t['hover']};
        color: {t['text']};
    }}
    QTableView::item:selected, QTableWidget::item:selected, QListView::item:selected, QListWidget::item:selected {{
        background: {t['sel']};
        color: {t['text']};
    }}
    QTableView::item:disabled, QTableWidget::item:disabled, QListView::item:disabled, QListWidget::item:disabled {{
        color: {t['disabled']};
    }}
    QTableView:focus, QTableWidget:focus {{
        border: 1px solid {t['border_strong']};
    }}
    QTableCornerButton::section, QHeaderView::section {{
        background: {t['surface']};
        color: {t['muted']};
        border: none;
        border-bottom: 1px solid {t['border']};
        padding: 7px 10px;
        font-weight: 600;
    }}

    /* Menus & Tooltips */
    QMenu {{
        background: {t['menu']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 12px;
        padding: 4px;
    }}
    QMenu::item {{
        padding: 6px 14px;
        border-radius: 6px;
    }}
    QMenu::item:selected {{
        background: {t['sel']};
        color: {t['text']};
    }}
    QToolTip {{
        background: {t['card2']};
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        min-height: 0px;
        padding: 4px 8px;
        border-radius: 6px;
        font-size: 9pt;
        margin: 0px;
        qproperty-margin: 0;
    }}
    QCheckBox {{
        color: {t['text']};
        spacing: 8px;
    }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border-radius: 4px;
        border: 1.5px solid {t['border_strong']};
        background: {t['input']};
    }}
    QCheckBox::indicator:hover {{
        border-color: {t['accent']};
    }}
    QCheckBox::indicator:checked {{
        border-color: {t['accent']};
        background: {t['accent']};
        {chk_img_qss}
    }}
    QProgressBar {{
        background: {t['track']};
        border: none;
        border-radius: 4px;
        text-align: center;
    }}
    QProgressBar::chunk {{
        background: {t['accent']};
        border-radius: 4px;
    }}
    QSlider::groove:horizontal {{
        height: 4px;
        background: {t['track']};
        border-radius: 2px;
    }}
    QSlider::sub-page:horizontal {{
        height: 4px;
        background: {t['accent']};
        border-radius: 2px;
    }}
    QSlider::handle:horizontal {{
        width: 12px;
        height: 12px;
        margin: -4px 0;
        border-radius: 6px;
        background: {pri_bg};
        border: 2px solid {t['accent']};
    }}

    /* Splitters & Tabs */
    QSplitter::handle {{
        background: {t['divider']};
    }}
    QSplitter::handle:horizontal {{
        width: 1px;
    }}
    QSplitter::handle:vertical {{
        height: 1px;
    }}
    QSplitter::handle:hover {{
        background: {t['border_strong']};
    }}
    QTabWidget::pane {{
        border: 1px solid {t['qss_border']};
        border-radius: {m['card_r']}px;
        background: {t['surface']};
        top: -1px;
    }}
    QTabWidget[chromeless="true"]::pane {{
        border: none;
        background: transparent;
        top: 0px;
    }}
    QTabBar::tab {{
        background: transparent;
        color: {t['muted']};
        border: none;
        border-bottom: 2px solid transparent;
        padding: 6px 14px;
        font-weight: 500;
    }}
    QTabBar::tab:hover {{
        color: {t['text']};
    }}
    QTabBar::tab:selected {{
        color: {t['text']};
        border-bottom: 2px solid {t['accent']};
        font-weight: 600;
    }}
    """ + (
        _build_music_downloader_qss_from_tokens(t)
        + _build_transfers_page_qss_from_tokens(t, m, is_dark=is_dark)
        + _build_live_stage_qss_from_tokens(t)
    )
    _COMPILED_QSS_CACHE[cache_key] = qss
    return qss


def build_studio_palette(th: str, *, accent_key: str = "cobalt") -> QPalette:
    t = resolved_tokens(th, accent_key)
    p = QPalette()
    bg = QColor(t["bg"])
    surf = QColor(t["surface"])
    card = QColor(t["card"])
    text = QColor(t["text"])
    muted = QColor(t["muted"])
    accent = QColor(t["accent"])
    p.setColor(QPalette.Window, bg)
    p.setColor(QPalette.WindowText, text)
    p.setColor(QPalette.Base, card)
    p.setColor(QPalette.AlternateBase, surf)
    p.setColor(QPalette.Text, text)
    p.setColor(QPalette.Button, QColor(t["card2"]))
    p.setColor(QPalette.ButtonText, text)
    p.setColor(QPalette.ToolTipBase, QColor(t["card2"]))
    p.setColor(QPalette.ToolTipText, text)
    p.setColor(QPalette.Highlight, accent)
    p.setColor(QPalette.HighlightedText, QColor(t["accent_fg"]))
    p.setColor(QPalette.PlaceholderText, muted)
    p.setColor(QPalette.Link, accent)
    return p


class StudioProxyStyle(QProxyStyle):
    """Studio 4.0 vector control renderer replacing dated Fusion checkboxes, combo/spin arrows & dotted focus."""

    def __init__(self) -> None:
        super().__init__("Fusion")

    def _draw_chevron(self, painter: QPainter, rect: QRectF, *, direction: str, color: QColor, size: float = 3.6) -> None:
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(color, 1.55, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        cx, cy = rect.center().x(), rect.center().y()
        s = max(2.4, min(size, rect.width() * 0.28, rect.height() * 0.28))
        if direction == "up":
            painter.drawPolyline([QPointF(cx - s, cy + s * 0.45), QPointF(cx, cy - s * 0.55), QPointF(cx + s, cy + s * 0.45)])
        else:
            painter.drawPolyline([QPointF(cx - s, cy - s * 0.45), QPointF(cx, cy + s * 0.55), QPointF(cx + s, cy - s * 0.45)])
        painter.restore()

    def drawPrimitive(self, element, option, painter: QPainter, widget=None) -> None:  # noqa: N802
        if element == QStyle.PE_FrameFocusRect:
            return
        if element == QStyle.PE_IndicatorCheckBox:
            painter.save()
            painter.setRenderHint(QPainter.Antialiasing, True)
            sz = 15.0
            cx, cy = option.rect.center().x(), option.rect.center().y()
            r = QRectF(cx - sz / 2.0 + 0.5, cy - sz / 2.0 + 0.5, sz, sz)
            enabled = bool(option.state & QStyle.State_Enabled)
            hovered = bool(option.state & QStyle.State_MouseOver)
            checked = bool(option.state & QStyle.State_On)
            partial = bool(option.state & QStyle.State_NoChange)
            if checked or partial:
                fill = QColor(studio_theme.token("accent" if enabled else "disabled"))
                painter.setBrush(fill)
                painter.setPen(QPen(fill, 1.2))
                painter.drawRoundedRect(r, 4.0, 4.0)
                fg = QColor(studio_theme.token("accent_fg"))
                painter.setPen(QPen(fg, 1.85, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                if checked:
                    painter.drawPolyline(
                        [
                            QPointF(r.left() + 3.4, r.center().y() + 0.4),
                            QPointF(r.center().x() - 1.0, r.bottom() - 3.6),
                            QPointF(r.right() - 3.2, r.top() + 3.8),
                        ]
                    )
                else:
                    painter.drawLine(QPointF(r.left() + 3.5, r.center().y()), QPointF(r.right() - 3.5, r.center().y()))
            else:
                bg = QColor(studio_theme.token("input"))
                edge = QColor(studio_theme.token("disabled" if not enabled else ("accent" if hovered else "border_strong")))
                painter.setBrush(bg)
                painter.setPen(QPen(edge, 1.35))
                painter.drawRoundedRect(r, 4.0, 4.0)
            painter.restore()
            return
        if element in (
            QStyle.PE_IndicatorArrowDown,
            QStyle.PE_IndicatorArrowUp,
            QStyle.PE_IndicatorSpinDown,
            QStyle.PE_IndicatorSpinUp,
        ):
            enabled = bool(option.state & QStyle.State_Enabled)
            active = bool(option.state & (QStyle.State_MouseOver | QStyle.State_Sunken))
            tok = "disabled" if not enabled else ("accent" if active else "muted")
            up = element in (QStyle.PE_IndicatorArrowUp, QStyle.PE_IndicatorSpinUp)
            sz = 2.9 if element in (QStyle.PE_IndicatorSpinUp, QStyle.PE_IndicatorSpinDown) else 3.8
            self._draw_chevron(painter, QRectF(option.rect), direction="up" if up else "down", color=QColor(studio_theme.token(tok)), size=sz)
            return
        super().drawPrimitive(element, option, painter, widget)


class StudioTheme(QObject):
    """Process-wide Studio 4.0 theme controller supporting 4 themes, 6 accents, 3 densities, UI scaling & motion feel."""

    theme_changed = Signal(str)

    def __init__(self):
        super().__init__()
        self._pref = "system"
        self._resolved = "obsidian"
        self._accent = "cobalt"
        self._density = "comfortable"
        self._scale = 100
        self._reduced_motion = False
        self._motion_feel = "fluid"
        self._proxy_style: StudioProxyStyle | None = None
        self._proxy_app_id: int = 0
        self._hooks: list[Callable[[str], None]] = []
        self._last_qss_signature: tuple[str, str, str, int] | None = None
        self._last_qss_app_id: int = 0
        self._last_applied_qss: str = ""

    @property
    def name(self) -> str:
        return self._resolved

    @property
    def is_dark(self) -> bool:
        return self._resolved in DARK_THEMES

    @property
    def preference(self) -> str:
        return self._pref

    @property
    def accent_key(self) -> str:
        return self._accent

    @property
    def density(self) -> str:
        return self._density

    @property
    def scale_pct(self) -> int:
        return self._scale

    @property
    def reduced_motion(self) -> bool:
        return self._reduced_motion

    @property
    def motion_feel(self) -> str:
        return self._motion_feel

    @property
    def colors(self) -> dict[str, str]:
        return resolved_tokens(self._resolved, self._accent)

    def token(self, role: str) -> str:
        return resolved_tokens(self._resolved, self._accent)[role]

    def metric(self, key: str) -> int:
        return DENSITY_METRICS.get(self._density, DENSITY_METRICS["comfortable"])[key]

    def color(self, role: str) -> QColor:
        raw = self.token(role)
        col = QColor(raw)
        if col.isValid():
            return col
        rgba = _parse_str_rgba(raw)
        if rgba is not None:
            return QColor(*rgba)
        return col

    def icon(
        self,
        name: str,
        role: str = "text",
        size: int = 16,
        color_override: str | None = None,
        dpr: float | None = None,
    ) -> QIcon:
        return studio_icon(name, color_override or self.token(role), size=size, dpr=dpr)

    def pixmap(
        self,
        name: str,
        role: str = "text",
        size: int = 16,
        color_override: str | None = None,
        dpr: float | None = None,
    ) -> QPixmap:
        return studio_pixmap(name, color_override or self.token(role), size=size, dpr=dpr)

    def _ensure_proxy_style(self, qapp: QApplication) -> None:
        if self._proxy_style is not None and self._proxy_app_id == id(qapp):
            return
        self._proxy_style = StudioProxyStyle()
        self._proxy_app_id = id(qapp)
        qapp.setStyle(self._proxy_style)

    def build_stylesheet(
        self,
        th: str | None = None,
        *,
        accent_key: str | None = None,
        density: str | None = None,
        scale_pct: int | None = None,
    ) -> str:
        resolved_th = self._resolved if th is None else (th if th in TOKENS else resolve_studio_theme(th))
        return build_studio_qss(
            resolved_th,
            accent_key=self._accent if accent_key is None else accent_key,
            density=self._density if density is None else density,
            scale_pct=self._scale if scale_pct is None else scale_pct,
        )

    def bootstrap(self, app: QApplication, preference: str = "system") -> str:
        self._ensure_proxy_style(app)
        app.setFont(studio_font(self._scale))
        return self.apply(preference, app=app)

    def apply(
        self,
        preference: str,
        *,
        app: QApplication | None = None,
        accent: str | None = None,
        density: str | None = None,
        scale: int | None = None,
        reduced_motion: bool | None = None,
        motion_feel: str | None = None,
    ) -> str:
        prev_sig = self._last_qss_signature
        self._pref = str(preference or "system")
        resolved = resolve_studio_theme(self._pref)
        self._resolved = resolved
        if accent is not None and accent in ACCENT_PRESETS:
            self._accent = accent
        if density is not None and density in DENSITY_METRICS:
            self._density = density
        if scale is not None and int(scale) in UI_SCALES:
            self._scale = int(scale)
        if motion_feel is not None and motion_feel in ("fluid", "snappy", "reduced"):
            self._motion_feel = motion_feel
            if reduced_motion is None:
                self._reduced_motion = (motion_feel == "reduced")
        if reduced_motion is not None:
            self._reduced_motion = bool(reduced_motion)
            if self._reduced_motion:
                self._motion_feel = "reduced"
            elif self._motion_feel == "reduced":
                self._motion_feel = "fluid"
        new_sig = (self._resolved, self._accent, self._density, self._scale)
        qapp = app or QApplication.instance()
        qapp_id = id(qapp) if isinstance(qapp, QApplication) else 0
        if (
            prev_sig is not None
            and new_sig == prev_sig
            and qapp_id == self._last_qss_app_id
            and (
                not isinstance(qapp, QApplication)
                or (
                    bool(self._last_applied_qss)
                    and qapp.styleSheet() == self._last_applied_qss
                    and self._proxy_style is not None
                )
            )
        ):
            return resolved
        if isinstance(qapp, QApplication):
            self._ensure_proxy_style(qapp)
            next_font = studio_font(self._scale)
            if qapp.font() != next_font:
                qapp.setFont(next_font)
            next_pal = build_studio_palette(resolved, accent_key=self._accent)
            if qapp.palette() != next_pal:
                qapp.setPalette(next_pal)
            QToolTip.setPalette(next_pal)
            next_qss = self.build_stylesheet(
                resolved,
                accent_key=self._accent,
                density=self._density,
                scale_pct=self._scale,
            )
            if qapp.styleSheet() != next_qss:
                qapp.setStyleSheet(next_qss)
            self._last_applied_qss = next_qss
            self._last_qss_app_id = qapp_id
        else:
            self._last_applied_qss = ""
            self._last_qss_app_id = 0
        self._last_qss_signature = new_sig
        self.theme_changed.emit(resolved)
        return resolved


studio_theme = StudioTheme()


def build_stylesheet(
    th: str | None = None,
    *,
    accent_key: str | None = None,
    density: str | None = None,
    scale_pct: int | None = None,
) -> str:
    """Return the globally cached Studio stylesheet (delegating to ``studio_theme.build_stylesheet``)."""
    return studio_theme.build_stylesheet(
        th,
        accent_key=accent_key,
        density=density,
        scale_pct=scale_pct,
    )

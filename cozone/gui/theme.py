"""v0.42 direction A (an Apple-inspired macOS / iOS look): design tokens for both themes, the palette, the one generated style
sheet and the small painters every table shares.

* ``TOKENS[theme][role]``: colour roles (bg, surface, text, muted, accent, ok, warn, error, ...) plus one
  ``'platform:<key>'`` role per platform, each in a hue of its own.  ``token(role)`` / ``token_hex(role)`` resolve a
  role for the theme the application shows now (``current()``).
* Sizes: ``RADIUS``, ``SPACE``, ``TYPE`` (pt), ``ROW_H``, ``BAR_H``.
* ``bootstrap(app, theme)``: Fusion + palette + style sheet + font + the wheel guard - the one start-up path of the app,
  the screenshot scripts, the pixel tests and the GUI tests.  ``apply(theme)`` re-themes a running application and keeps
  following the OS while the setting is 「跟随系统」.  ``stylesheet(theme)`` is the generated sheet.
* ``register_qss(name, builder)``: a window adds rules scoped by objectName without editing this module.
* ``set_tier(button, tier)``: primary / secondary / quiet / danger.  ``style_table(view)``: 32 px rows, no grid, the
  whole row tinted under the mouse, a soft selection with a 3 px accent bar at its left, headers left-aligned, not bold.
* ``paint_progress`` (left to right on a 6 px track, a sliding block while busy), ``paint_pill``, ``paint_dot``;
  ``STATUS_ROLE``: display status -> colour role.
* v0.17: a platform added since then takes its token and its ``SEMANTIC_COLORS`` entry from the platform registry
  (``PlatformInfo.colors``; none = the neutral grey, ``NEUTRAL_PLATFORMS``); ``toolbar_ext_style(toolbar)`` gives one
  toolbar an overflow button wide enough to hit.
* v0.18: the ``SEMANTIC_COLORS`` entry of every platform, the ten older ones too, is its ``platform:<key>`` token.

The colours used before v0.16 (``ACCENT``, ``SEMANTIC_COLORS``, ``ui_color`` ...) live here too; ``gui.app`` re-exports
them.  Fonts and icon glyphs are Windows system fonts referenced by name.  Nothing here is copied from a third-party UI
library.
"""
from __future__ import annotations

import json
import re
import tempfile
import time
from pathlib import Path
from typing import Callable

import shiboken6
from PySide6.QtCore import QEvent, QObject, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetricsF, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import QAbstractItemView, QApplication, QHeaderView, QProxyStyle, QStyle, QTableView, QToolBar

from ..core import platforms as _platforms

# ====================================================================== sizes
RADIUS = {"small": 4, "control": 6, "card": 8}
SPACE = (4, 8, 12, 16, 24)
TYPE = {"caption": 9.0, "body": 10.5, "title": 13.0, "display": 18.0}          # pt
ROW_H = {"compact": 28, "standard": 32}
BAR_H = 6                       # progress track height (px)
BUSY_BLOCK = 0.22               # the sliding block of a busy bar: this share of the track
BUSY_PERIOD = 1.6               # seconds for the block to go over and back (busy_phase)
PILL_H = 20                     # status pill height (px), smaller when the cell is lower
PILL_PAD = 9                    # text padding left and right inside a pill
DOT_D = 8.0                     # platform dot diameter (px)
SEL_BAR_W = 3                   # the accent bar at the left of a selected row (px)
FONT_FAMILIES = ("Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI")
FALLBACK_FAMILY = "Microsoft YaHei UI"
THEMES = ("light", "dark")
TIERS = ("primary", "secondary", "quiet", "danger")
SURFACE_ROLES = ("card", "inset", "transparent")

# ====================================================================== tokens
TOKENS: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#09090b", "surface": "#18181b", "surface2": "#27272a", "input": "#18181b", "btn": "#27272a",
        "btn_hover": "#3f3f46", "border": "#27272a", "border_strong": "#3f3f46", "border_hover": "#52525b",
        "divider": "#27272a", "text": "#fafafa", "muted": "#a1a1aa", "subtle": "#8a8a90", "disabled": "#808086",
        "hover": "#27272a", "pressed": "#3f3f46", "sel": "#172554", "sel_line": "#3b82f6", "track": "#2e2e33",
        "scroll": "#3f3f46", "scroll_hover": "#52525b", "menu": "#18181b", "accent": "#2563eb",
        "accent_hover": "#3b82f6", "accent_pressed": "#1d4ed8", "accent_border": "#3b82f6", "accent_text": "#60a5fa",
        "on_accent": "#ffffff", "ok": "#4ade80", "warn": "#fbbf24", "error": "#f87171", "info": "#60a5fa",
        "error_fill": "#dc2626", "tooltip": "#27272a", "box": "#71717a", "edge": "#71717a", "stage": "#09090b",
        # one hue per platform (a dot / chip colour; also readable as text on every surface)
        "platform:instagram": "#e57ad4", "platform:x": "#d5d8de", "platform:threads": "#a99bff",
        "platform:weibo": "#ffa04d", "platform:bilibili": "#5aa9ff", "platform:douyin": "#3fd6e4",
        "platform:tiktok": "#5ad69a", "platform:xiaohongshu": "#ff6f91", "platform:youtube": "#ff6b5e",
        "platform:bt": "#c9d65a",
    },
    "light": {
        "bg": "#fafafa", "surface": "#ffffff", "surface2": "#f4f4f5", "input": "#ffffff", "btn": "#ffffff",
        "btn_hover": "#f4f4f5", "border": "#e4e4e7", "border_strong": "#d4d4d8", "border_hover": "#a1a1aa",
        "divider": "#e5e5ea", "text": "#18181b", "muted": "#71717a", "subtle": "#7a7a80", "disabled": "#7a7a80",
        "hover": "#f4f4f5", "pressed": "#e4e4e7", "sel": "#eff6ff", "sel_line": "#2563eb", "track": "#e4e4e7",
        "scroll": "#d4d4d8", "scroll_hover": "#a1a1aa", "menu": "#ffffff", "accent": "#2563eb",
        "accent_hover": "#1d4ed8", "accent_pressed": "#1e40af", "accent_border": "#2563eb", "accent_text": "#2563eb",
        "on_accent": "#ffffff", "ok": "#15803d", "warn": "#b45309", "error": "#dc2626", "info": "#2563eb",
        "error_fill": "#dc2626", "tooltip": "#ffffff", "box": "#71717a", "edge": "#71717a", "stage": "#18181b",
        "platform:instagram": "#b8338f", "platform:x": "#3b3e45", "platform:threads": "#6c55d8",
        "platform:weibo": "#b45f0c", "platform:bilibili": "#1d74d0", "platform:douyin": "#0b8c97",
        "platform:tiktok": "#1b8a4f", "platform:xiaohongshu": "#d12a5a", "platform:youtube": "#c42b1c",
        "platform:bt": "#6a7700",
    },
}


def _add_registry_platforms() -> frozenset:
    """v0.17: every platform added since then gets its ``platform:<key>`` token from the registry - the colours of its
    descriptor (``PlatformInfo.colors`` = (dark, light)), or the neutral grey (the muted text colour of each theme)
    when it has none (其他网站).  The ten older platforms keep the values written above.  Returns the keys that
    are shown in the neutral grey."""
    neutral = set()
    for p in _platforms.REGISTRY:
        if p.since < 17:
            continue
        c = p.colors
        if c and len(c) == 2 and all(QColor(str(x)).isValid() for x in c):
            dark, light = str(c[0]), str(c[1])
        else:
            dark, light = TOKENS["dark"]["muted"], TOKENS["light"]["muted"]
            neutral.add(p.key)
        TOKENS["dark"].setdefault(f"platform:{p.key}", dark)
        TOKENS["light"].setdefault(f"platform:{p.key}", light)
    return frozenset(neutral)


NEUTRAL_PLATFORMS: frozenset = _add_registry_platforms()

# display status (core.task_display) -> colour role
STATUS_ROLE: dict[str, str] = {
    "queued": "muted", "running": "accent", "fetching": "accent", "done": "ok", "incomplete": "warn",
    "partial": "warn", "failed": "error", "need_login": "warn", "need_verify": "warn", "paused": "muted",
    "canceled": "muted",
}

# ====================================================================== colours of v0.5 - v0.15 (gui.app re-exports)
ACCENT = "#2563eb"
ACCENT_HOVER = QColor(ACCENT).darker(118).name()
ACCENT_PRESSED = QColor(ACCENT).darker(140).name()
ACCENT_DARK = "#60a5fa"           # the accent as text / highlight on dark backgrounds

# Every colour the windows ask for by meaning, as (light, dark) pairs (``ui_color`` resolves them at paint time).  The
# status entries follow the tokens above.  v0.18: every platform's entry is its ``platform:<key>`` token - one colour
# per platform in every window (v0.5 - v0.17 gave the ten older ones brand-near tints of their own here).
SEMANTIC_COLORS: dict[str, tuple[str, str]] = {
    "ok": (TOKENS["light"]["ok"], TOKENS["dark"]["ok"]),
    "error": (TOKENS["light"]["error"], TOKENS["dark"]["error"]),
    "warn": (TOKENS["light"]["warn"], TOKENS["dark"]["warn"]),
    "running": (TOKENS["light"]["accent_text"], TOKENS["dark"]["accent_text"]),
    "muted": (TOKENS["light"]["muted"], TOKENS["dark"]["muted"]),
    "badge_bg": ("#2b2d31", "#2b2d31"),      # grid file-count badge: a neutral translucent plate (alpha at paint)
    "badge_fg": ("#ffffff", "#ffffff"),
    "thumb_bg": ("#e4e6ea", "#3a3c41"),      # grid placeholder tile
    "thumb_fg": ("#6f737b", "#9a9ea6"),
    "video_mark": ("#000000", "#000000"),    # translucent disc behind the ▶ on video thumbnails
}
# the platforms in registry order (the ten of v0.16 first, as before): each one its token, here as (light, dark)
for _p in _platforms.REGISTRY:
    SEMANTIC_COLORS.setdefault(_p.key, (TOKENS["light"][f"platform:{_p.key}"],
                                        TOKENS["dark"][f"platform:{_p.key}"]))
# the edge of an unchecked check box (light, dark)
BOX_BORDER = (TOKENS["light"]["box"], TOKENS["dark"]["box"])

_requested = "system"         # what apply() was last asked for (system | light | dark)
_applied = ""                 # the theme whose sheet the application carries now ('' = never applied)
_scheme_hooked = False        # colorSchemeChanged connected (once per process)
_fusion_applied = False       # setStyle("Fusion") done once
_EXTRA: dict[str, Callable[[str], str]] = {}       # register_qss builders, in registration order


# ====================================================================== colour helpers
def _luminance(c: QColor) -> float:
    """Relative luminance (WCAG) of an opaque colour."""
    def ch(v: float) -> float:
        v /= 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(c.red()) + 0.7152 * ch(c.green()) + 0.0722 * ch(c.blue())


def contrast(a: QColor, b: QColor) -> float:
    """WCAG contrast ratio between two colours (1..21)."""
    la, lb = _luminance(QColor(a)), _luminance(QColor(b))
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def mix(a: QColor, b: QColor, t: float) -> QColor:
    """``t`` of ``a`` over ``1 - t`` of ``b`` (opaque)."""
    a, b = QColor(a), QColor(b)
    return QColor(round(a.red() * t + b.red() * (1 - t)), round(a.green() * t + b.green() * (1 - t)),
                  round(a.blue() * t + b.blue() * (1 - t)))


def alpha(c: QColor, a: float) -> QColor:
    c = QColor(c)
    c.setAlphaF(max(0.0, min(1.0, a)))
    return c


def tabular(font: QFont) -> QFont:
    """``font`` with tabular digits (columns of numbers line up)."""
    f = QFont(font)
    try:
        f.setFeature(QFont.Tag("tnum"), 1)
    except Exception:  # noqa: BLE001 - an older Qt without font features: proportional digits
        pass
    return f


def palette_is_dark(p: QPalette | None = None) -> bool:
    """True when the (application) palette has a dark window background."""
    if p is None:
        app = QApplication.instance()
        if app is None:
            return False
        p = app.palette()
    return _luminance(p.color(QPalette.Active, QPalette.Window)) < 0.3


def is_dark() -> bool:
    """Whether the GUI shows the dark theme now (from the applied palette, so right for 「跟随系统」 too)."""
    return palette_is_dark()


def current() -> str:
    """'dark' or 'light': the theme the application shows now."""
    return "dark" if is_dark() else "light"


def current_theme() -> str:
    """The theme setting apply() was last asked for: system | light | dark."""
    return _requested


def _theme(theme: str | None) -> str:
    if theme in THEMES:
        return theme
    return current()


def token_hex(role: str, theme: str | None = None) -> str:
    """The colour of ``role`` ('#rrggbb'); an unknown platform falls back to the muted text colour."""
    t = TOKENS[_theme(theme)]
    v = t.get(role)
    if v is None:
        if str(role).startswith("platform:"):
            return t["muted"]
        raise KeyError(f"unknown colour role {role!r}")
    return v


def token(role: str, theme: str | None = None) -> QColor:
    """The colour of ``role`` for ``theme`` (default: the theme shown now)."""
    return QColor(token_hex(role, theme))


def ui_color(name: str, dark: bool | None = None) -> QColor:
    """Theme-aware colour by meaning (:data:`SEMANTIC_COLORS`); an unknown name gives an invalid QColor so callers can
    fall back to the palette."""
    pair = SEMANTIC_COLORS.get(name)
    if pair is None:
        return QColor()
    d = is_dark() if dark is None else dark
    return QColor(pair[1] if d else pair[0])


def ui_hex(name: str, dark: bool | None = None) -> str:
    """``ui_color(name).name()`` - for style sheets."""
    return ui_color(name, dark).name()


def role_color(role: str, theme: str | None = None) -> QColor:
    """A meaning role ('accent', 'ok', 'warn', 'error', 'muted' or any token) as a colour for text and marks: 'accent'
    is the readable accent text colour."""
    if role in ("accent", "running", "info"):
        return token("accent_text", theme)
    return token(role, theme)


# ====================================================================== palette
def palette(theme: str) -> QPalette:
    """The QPalette of ``theme`` ('light' | 'dark')."""
    t = TOKENS[theme]
    c = QColor
    p = QPalette()
    dark = theme == "dark"
    p.setColor(QPalette.Window, c(t["bg"]))
    p.setColor(QPalette.WindowText, c(t["text"]))
    p.setColor(QPalette.Base, c(t["surface"]))
    p.setColor(QPalette.AlternateBase, c(t["surface"]))
    p.setColor(QPalette.Text, c(t["text"]))
    p.setColor(QPalette.Button, c(t["btn"]))
    p.setColor(QPalette.ButtonText, c(t["text"]))
    p.setColor(QPalette.BrightText, c("#ffffff"))
    p.setColor(QPalette.ToolTipBase, c(t["tooltip"]))
    p.setColor(QPalette.ToolTipText, c(t["text"]))
    p.setColor(QPalette.Highlight, c(t["accent"]))
    p.setColor(QPalette.HighlightedText, c(t["on_accent"]))
    p.setColor(QPalette.PlaceholderText, c(t["subtle"]))
    p.setColor(QPalette.Link, c(t["accent_text"]))
    p.setColor(QPalette.LinkVisited, c(t["accent_text"]))
    # 3D roles: Fusion draws frames, grooves and separators from these
    p.setColor(QPalette.Light, c(t["border"]) if dark else c(t["surface"]))
    p.setColor(QPalette.Midlight, c(t["border"]))
    p.setColor(QPalette.Mid, c(t["border_strong"]))
    p.setColor(QPalette.Dark, c("#141517") if dark else c("#8f939b"))
    p.setColor(QPalette.Shadow, c("#000000") if dark else c("#777a80"))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, c(t["disabled"]))
    p.setColor(QPalette.Disabled, QPalette.Highlight, c(t["pressed"]))
    p.setColor(QPalette.Disabled, QPalette.HighlightedText, c(t["disabled"]))
    p.setColor(QPalette.Disabled, QPalette.Base, c(t["bg"]))
    p.setColor(QPalette.Disabled, QPalette.Button, c(t["bg"]))
    return p


# ====================================================================== style sheet assets (tiny SVGs next to settings)
_CHEVRON = ('<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
            '<path d="{d}" fill="none" stroke="{c}" stroke-width="1.4" stroke-linecap="round" '
            'stroke-linejoin="round"/></svg>')
_CHECK = ('<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
          '<path d="M3.8 8.4l2.7 2.7 5.7-5.9" fill="none" stroke="{c}" stroke-width="1.8" '
          'stroke-linecap="round" stroke-linejoin="round"/></svg>')
_DASH = ('<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
         '<path d="M4.5 8h7" fill="none" stroke="{c}" stroke-width="1.8" stroke-linecap="round"/></svg>')
_DOWN, _UP, _RIGHT = "M3 4.6L6 7.6l3-3", "M3 7.4L6 4.4l3 3", "M4.6 3L7.6 6l-3 3"
_EXT = "M1.6 2.4L5.2 6l-3.6 3.6M6.4 2.4L10 6l-3.6 3.6"          # 「»」 of the toolbar overflow button (its 12 px)


_asset_root: Path | None = None   # where the sheet's pictures were written first (kept while it exists)


def _asset_dir() -> Path:
    global _asset_root
    if _asset_root is not None and _asset_root.is_dir():
        return _asset_root
    try:
        from ..core.settings import app_dir

        d = Path(app_dir()) / "theme"
        d.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001 - no settings folder: the temp folder still gives the sheet its pictures
        d = Path(tempfile.gettempdir()) / "cozone_theme"
        d.mkdir(parents=True, exist_ok=True)
    _asset_root = d
    return d


def _write(path: Path, text: str) -> None:
    try:
        if not path.exists() or path.read_text("utf-8") != text:
            path.write_text(text, "utf-8")
    except OSError:
        pass                            # a missing picture only blanks an arrow / tick, never the sheet


def _assets(theme: str) -> dict[str, str]:
    """Paths (forward slashes) of the pictures the sheet of ``theme`` names."""
    t = TOKENS[theme]
    d = _asset_dir()
    files = {
        "check": ("check.svg", _CHECK.format(c="#ffffff")),
        "dash": ("dash.svg", _DASH.format(c="#ffffff")),
        "down": (f"chev_down_{theme}.svg", _CHEVRON.format(d=_DOWN, c=t["muted"])),
        "up": (f"chev_up_{theme}.svg", _CHEVRON.format(d=_UP, c=t["muted"])),
        "downd": (f"chev_down_off_{theme}.svg", _CHEVRON.format(d=_DOWN, c=t["border_strong"])),
        "upd": (f"chev_up_off_{theme}.svg", _CHEVRON.format(d=_UP, c=t["border_strong"])),
        "right": (f"chev_right_{theme}.svg", _CHEVRON.format(d=_RIGHT, c=t["muted"])),
        "menucheck": (f"menu_check_{theme}.svg", _CHECK.format(c=t["text"])),
        "ext": (f"toolbar_more_{theme}.svg", _CHEVRON.format(d=_EXT, c=t["text"])),
    }
    out = {}
    for key, (name, svg) in files.items():
        p = d / name
        _write(p, svg)
        out[key] = p.as_posix()
    return out


# ====================================================================== the style sheet
_BASE = """
QMainWindow, QDialog {{ background: {bg}; }}
QToolTip {{ background: {tooltip}; color: {text}; border: 1px solid {border_strong}; border-radius: {rs}px;
            padding: 6px 10px; }}
QStatusBar {{ background: {bg}; border-top: 1px solid {border}; }}
QStatusBar::item {{ border: none; }}
QSplitter::handle {{ background: transparent; }}
QSplitter::handle:hover {{ background: {divider}; }}
QLabel#muted, QLabel#caption {{ color: {muted}; }}
QLabel[ogTextRole="caption"] {{ color: {muted}; }}
QLabel[ogTextRole="title"], QLabel[ogTextRole="display"] {{ color: {text}; }}
QFrame#card {{ background: {surface}; border: 1px solid {border}; border-radius: {rc}px; }}
QWidget[ogSurface="card"] {{ background: {surface}; border: 1px solid {border}; border-radius: {rc}px; }}
QWidget[ogSurface="inset"] {{ background: {surface2}; border: 1px solid {border}; border-radius: {r}px; }}
QWidget[ogSurface="transparent"] {{ background: transparent; border: none; }}
QFrame#captureTaskCard {{ background: {surface2}; border: 1px solid {border}; border-radius: {r}px; }}
QLabel#sectionTitle {{ color: {muted}; font-weight: 600; }}
QFrame#hline {{ background: {divider}; border: none; max-height: 1px; }}
QFrame#noticeBar {{ background: {surface}; border: 1px solid {border}; border-radius: {r}px; }}
QFrame#noticeBar QLabel {{ background: transparent; }}
QAbstractScrollArea::corner {{ background: transparent; border: none; }}

/* command bar */
QToolBar {{ background: {surface}; border: none; border-bottom: 1px solid {border}; padding: 4px 6px; spacing: 4px; }}
QToolBar::separator {{ width: 1px; background: {border}; margin: 6px 3px; }}
QToolBar QToolButton {{ padding: 3px 3px; border: 1px solid transparent; border-radius: {r}px;
                        background: transparent; color: {text}; }}
QToolBar QToolButton:hover {{ background: {hover}; }}
QToolBar QToolButton:pressed {{ background: {pressed}; }}
QToolBar QToolButton:checked {{ background: {sel}; }}
QToolBar QToolButton:disabled {{ color: {disabled}; }}
QToolBar QToolButton::menu-indicator {{ image: none; width: 0px; }}
QToolBar QToolButton[popupMode="2"], QToolBar QToolButton[popupMode="1"] {{ padding-right: 3px; }}
QToolButton#qt_toolbar_ext_button {{ qproperty-icon: url({ext}); padding: 0px; border: none; }}
QToolButton#qt_toolbar_ext_button:hover {{ background: {hover}; }}

/* tool buttons: framed like a secondary button, flat when auto-raised */
QToolButton {{ background: {btn}; color: {text}; border: 1px solid {border_strong}; border-radius: {r}px;
               padding: 2px 6px; }}
QToolButton:hover {{ background: {btn_hover}; border-color: {border_hover}; }}
QToolButton:pressed {{ background: {pressed}; }}
QToolButton:checked {{ background: {sel}; border-color: {sel_line}; }}
QToolButton:disabled {{ color: {disabled}; border-color: {border}; background: transparent; }}
QToolButton:focus {{ border-color: {accent_text}; }}
QToolButton[autoRaise="true"] {{ background: transparent; border: 1px solid transparent; padding: 2px 5px; }}
QToolBar QToolButton[autoRaise="true"] {{ padding: 3px 2px; }}
QToolButton[autoRaise="true"]:hover {{ background: {hover}; }}
QToolButton[autoRaise="true"]:pressed {{ background: {pressed}; }}
QToolButton[autoRaise="true"]:checked {{ background: {sel}; border-color: transparent; }}
QToolButton#noticesButton[unread="false"] {{ color: {muted}; }}
QToolButton[autoRaise="true"]:focus {{ border-color: {accent_text}; }}
QToolButton::menu-indicator {{ image: url({down}); subcontrol-origin: padding; subcontrol-position: center right;
                               width: 10px; height: 10px; }}
QToolButton[popupMode="2"] {{ padding-right: 18px; }}
QToolButton[popupMode="1"] {{ padding-right: 20px; }}
QToolButton::menu-button {{ border: none; width: 16px; }}
QToolButton::menu-arrow {{ image: url({down}); width: 10px; height: 10px; }}
QToolButton[tier="primary"] {{ background: {accent}; color: {on_accent}; border: 1px solid {accent_border}; }}
QToolButton[tier="primary"]:hover {{ background: {primary_hover}; border-color: {accent_text}; }}
QToolButton[tier="primary"]:pressed {{ background: {accent_pressed}; color: {on_accent}; }}
QToolButton[tier="primary"]:focus {{ border-color: {on_accent}; }}
QToolButton[tier="primary"]:disabled {{ background: {btn}; color: {disabled}; border-color: {border}; }}
QToolButton[tier="quiet"] {{ background: transparent; border: 1px solid transparent; }}
QToolButton[tier="quiet"]:hover {{ background: {hover}; }}
QToolButton[tier="danger"] {{ background: transparent; color: {error}; border: 1px solid {err_line}; }}
QToolButton[tier="danger"]:hover {{ background: {error_fill}; color: {on_accent}; border-color: {error_fill}; }}
QToolButton#mediaSwitch {{ padding: 2px 6px; border: 1px solid {border_strong}; border-radius: {rs}px;
                           background: {btn}; color: {text}; }}
QToolButton#mediaSwitch:hover {{ background: {btn_hover}; border-color: {accent}; }}
QToolButton#mediaSwitch:pressed {{ background: {pressed}; }}
QToolButton#mediaSwitch:checked {{ background: {accent}; color: {on_accent}; border-color: {accent}; }}
QToolButton#mediaSwitch:checked:hover {{ background: {primary_hover}; border-color: {accent_text}; }}
QToolButton#mediaSwitch:checked:pressed {{ background: {accent_pressed}; border-color: {accent_pressed}; }}

/* push buttons: secondary (default), primary, quiet, danger */
QPushButton {{ background: {btn}; color: {text}; border: 1px solid {border_strong}; border-radius: {r}px;
               padding: 4px 12px; min-height: 20px; }}
QPushButton:hover {{ background: {btn_hover}; border-color: {border_hover}; }}
QPushButton:pressed {{ background: {pressed}; color: {text}; }}
QPushButton:checked {{ background: {sel}; border-color: {sel_line}; }}
QPushButton:default {{ border-color: {accent}; }}
QPushButton:focus {{ border-color: {accent_text}; }}
QPushButton:disabled {{ background: transparent; color: {disabled}; border-color: {border}; }}
QPushButton::menu-indicator {{ image: url({down}); subcontrol-origin: padding; subcontrol-position: center right;
                               width: 10px; height: 10px; }}
QPushButton#primary, QPushButton[tier="primary"] {{ background: {accent}; color: {on_accent};
                                                    border: 1px solid {accent_border}; font-weight: 600; }}
QPushButton#primary:hover, QPushButton[tier="primary"]:hover {{ background: {primary_hover};
                                                              border-color: {accent_text}; }}
QPushButton#primary:pressed, QPushButton[tier="primary"]:pressed {{ background: {accent_pressed}; color: {on_accent}; }}
QPushButton#primary:focus, QPushButton[tier="primary"]:focus {{ border: 2px solid {on_accent}; padding: 3px 11px; }}
QPushButton#primary:disabled, QPushButton[tier="primary"]:disabled {{ background: {btn}; color: {disabled};
                                                                      border: 1px solid {border}; }}
QPushButton[tier="quiet"] {{ background: transparent; border: 1px solid transparent; }}
QPushButton[tier="quiet"]:hover {{ background: {hover}; }}
QPushButton[tier="quiet"]:pressed {{ background: {pressed}; }}
QPushButton[tier="quiet"]:focus {{ border-color: {accent_text}; }}
QPushButton[tier="danger"] {{ background: transparent; color: {error}; border: 1px solid {err_line}; }}
QPushButton[tier="danger"]:hover {{ background: {error_fill}; color: {on_accent}; border-color: {error_fill}; }}
QPushButton[tier="danger"]:pressed {{ background: {error_fill}; color: {on_accent}; }}
QPushButton[tier="danger"]:disabled {{ color: {disabled}; border-color: {border}; background: transparent; }}

/* text inputs: a soft frame, a stronger bottom edge (>= 3:1 on the window), the accent while focused */
QLineEdit, QPlainTextEdit, QTextEdit {{ background: {input}; color: {text}; border: 1px solid {border_strong};
                                        border-bottom-color: {edge}; border-radius: {r}px;
                                        selection-background-color: {accent}; selection-color: {on_accent}; }}
QLineEdit {{ padding: 4px 8px; min-height: 18px; }}
QPlainTextEdit, QTextEdit {{ padding: 2px 4px; }}
QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover {{ border-color: {border_hover}; border-bottom-color: {edge}; }}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {accent_text}; }}
QLineEdit:disabled, QPlainTextEdit:disabled, QTextEdit:disabled {{ background: transparent; color: {disabled};
                                                                   border-color: {border}; }}
QLineEdit:read-only {{ background: {surface2}; }}

/* drop-down lists */
QComboBox {{ background: {btn}; color: {text}; border: 1px solid {border_strong}; border-radius: {r}px;
             padding: 4px 4px 4px 8px; min-height: 18px; }}
QComboBox:hover {{ background: {btn_hover}; border-color: {border_hover}; }}
QComboBox:focus, QComboBox:on {{ border-color: {accent_text}; }}
QComboBox:editable {{ background: {input}; border-bottom-color: {edge}; }}
QComboBox:disabled {{ background: transparent; color: {disabled}; border-color: {border}; }}
QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: center right; width: 20px; border: none; }}
QComboBox::down-arrow {{ image: url({down}); width: 10px; height: 10px; }}
QComboBox::down-arrow:disabled {{ image: url({downd}); }}
QComboBox QAbstractItemView {{ background: {menu}; color: {text}; border: 1px solid {border_strong}; padding: 2px;
                               outline: 0; selection-background-color: {sel}; selection-color: {text}; }}

/* number, date and time boxes */
QAbstractSpinBox {{ background: {input}; color: {text}; border: 1px solid {border_strong};
                    border-bottom-color: {edge}; border-radius: {r}px; padding: 3px 2px 3px 2px; min-height: 16px;
                    selection-background-color: {accent}; selection-color: {on_accent}; }}
QAbstractSpinBox:hover {{ border-color: {border_hover}; border-bottom-color: {edge}; }}
QAbstractSpinBox:focus {{ border-color: {accent_text}; }}
QAbstractSpinBox:disabled {{ background: transparent; color: {disabled}; border-color: {border}; }}
QAbstractSpinBox::up-button {{ subcontrol-origin: border; subcontrol-position: top right; width: 16px;
                               border: none; background: transparent; margin: 2px 2px 0px 0px; }}
QAbstractSpinBox::down-button {{ subcontrol-origin: border; subcontrol-position: bottom right; width: 16px;
                                 border: none; background: transparent; margin: 0px 2px 2px 0px; }}
QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover {{ background: {hover}; border-radius: 3px; }}
QAbstractSpinBox::up-arrow {{ image: url({up}); width: 8px; height: 8px; }}
QAbstractSpinBox::down-arrow {{ image: url({down}); width: 8px; height: 8px; }}
QAbstractSpinBox::up-arrow:disabled, QAbstractSpinBox::up-arrow:off {{ image: url({upd}); }}
QAbstractSpinBox::down-arrow:disabled, QAbstractSpinBox::down-arrow:off {{ image: url({downd}); }}
QDateTimeEdit::drop-down {{ subcontrol-origin: padding; subcontrol-position: center right; width: 20px;
                            border: none; }}
QDateTimeEdit::down-arrow {{ image: url({down}); width: 10px; height: 10px; }}
QAbstractSpinBox QLineEdit, QComboBox QLineEdit {{ border: none; border-radius: 0px; padding: 0px;
                                                    min-height: 0px; background: transparent; }}
QAbstractSpinBox QLineEdit {{ padding: 0px 0px 0px 4px; }}
/* controls inside table cells (cell widgets): compact, the columns were sized for them */
QAbstractItemView QPushButton {{ padding: 2px 6px; min-height: 0px; }}
QAbstractItemView QComboBox {{ padding: 1px 0px 1px 4px; min-height: 0px; }}
QAbstractItemView QComboBox::drop-down {{ width: 16px; }}
QAbstractItemView QPushButton#primary:focus,
QAbstractItemView QPushButton[tier="primary"]:focus {{ padding: 1px 5px; }}

/* check boxes (also of checkable group boxes and item views) */
QCheckBox {{ spacing: 7px; }}
QCheckBox::indicator, QGroupBox::indicator {{ width: 14px; height: 14px; border: 1px solid {box};
                                              border-radius: {rs}px; background: {input}; }}
QAbstractItemView::indicator {{ width: 13px; height: 13px; border: 1px solid {box}; border-radius: {rs}px;
                                background: {input}; }}
QCheckBox::indicator:hover, QGroupBox::indicator:hover {{ border-color: {accent_text}; }}
/* checked border is accent_text, not accent: the edge probe reads this ring, and dark accent on a card is under 3:1 */
QCheckBox::indicator:checked, QGroupBox::indicator:checked, QAbstractItemView::indicator:checked {{
    background: {accent}; border-color: {accent_text}; image: url({check}); }}
QCheckBox::indicator:indeterminate, QAbstractItemView::indicator:indeterminate {{
    background: {accent}; border-color: {accent}; image: url({dash}); }}
QCheckBox::indicator:disabled, QGroupBox::indicator:disabled, QAbstractItemView::indicator:disabled {{
    background: transparent; border-color: {border_strong}; }}
QCheckBox::indicator:checked:disabled, QGroupBox::indicator:checked:disabled,
QAbstractItemView::indicator:checked:disabled {{ background: {border_strong}; border-color: {border_strong}; }}

/* lists and tables: no grid, no stripes, a soft selection, muted left-aligned headers */
QAbstractItemView {{ background: {surface}; alternate-background-color: {surface}; color: {text};
                     border: 1px solid {border}; selection-background-color: {sel}; selection-color: {text};
                     outline: 0; }}
QTableView {{ gridline-color: {divider}; qproperty-showGrid: false; }}
QTableView::item, QTreeView::item {{ border: none; }}
QTableView::item:selected, QTreeView::item:selected, QListView::item:selected {{ background: {sel}; color: {text}; }}
QTableView[ogTable="true"] {{ selection-background-color: transparent; }}
QTableView[ogTable="true"]::item:selected, QTableView[ogTable="true"]::item:hover {{ background: transparent; }}
QHeaderView {{ background: {surface2}; border: none; qproperty-highlightSections: false; }}
QHeaderView::section {{ background: {surface2}; color: {muted}; padding: 6px 8px; border: none; font-weight: 600;
                        border-bottom: 1px solid {border}; }}
QHeaderView::section:vertical {{ border-bottom: none; border-right: 1px solid {border}; }}
QHeaderView::section:hover {{ background: {hover}; color: {text}; }}
QHeaderView::up-arrow {{ image: url({up}); width: 10px; height: 10px; subcontrol-position: center right; }}
QHeaderView::down-arrow {{ image: url({down}); width: 10px; height: 10px; subcontrol-position: center right; }}
QTableCornerButton::section {{ background: {surface}; border: none; }}

/* scroll bars: thin, no arrows */
QScrollBar:vertical {{ background: transparent; width: 12px; margin: 2px 1px 2px 1px; border: none; }}
QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 1px 2px 1px 2px; border: none; }}
QScrollBar::handle:vertical {{ background: {scroll}; min-height: 28px; border-radius: 3px; margin: 0px 2px; }}
QScrollBar::handle:horizontal {{ background: {scroll}; min-width: 28px; border-radius: 3px; margin: 2px 0px; }}
QScrollBar::handle:hover {{ background: {scroll_hover}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0px; height: 0px; border: none; background: none; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

/* tabs, group boxes, menus, progress bars */
QTabWidget::pane {{ background: {surface}; border: 1px solid {border}; border-radius: {r}px; top: -1px; }}
QTabBar::tab {{ background: transparent; color: {muted}; padding: 7px 14px; border: none;
                border-bottom: 2px solid transparent; }}
QTabBar::tab:hover {{ color: {text}; background: {hover}; }}
QTabBar::tab:selected {{ color: {text}; border-bottom-color: {accent}; font-weight: 600; }}
QTabBar::tab:disabled {{ color: {disabled}; }}
QGroupBox {{ background: {surface2}; border: 1px solid {border}; border-radius: {r}px;
             margin-top: 22px; padding-top: 6px; }}
QGroupBox::title {{ subcontrol-origin: margin; subcontrol-position: top left; left: 10px; padding: 0px 4px;
                    color: {text}; font-weight: 600; }}
QMenu {{ background: {menu}; color: {text}; border: 1px solid {border_strong}; border-radius: {r}px; padding: 5px; }}
QMenu::item {{ padding: 5px 24px 5px 24px; border-radius: {rs}px; color: {text}; background: transparent; }}
QMenu::item:selected {{ background: {sel}; border: 1px solid {sel_line}; padding: 4px 23px; }}
QMenu::item:disabled {{ color: {disabled}; }}
QMenu::separator {{ height: 1px; background: {border}; margin: 4px 8px; }}
QMenu::indicator {{ width: 14px; height: 14px; left: 5px; }}
QMenu::indicator:checked {{ image: url({menucheck}); }}
QMenu::right-arrow {{ image: url({right}); width: 10px; height: 10px; }}
QProgressBar {{ background: {track}; border: none; border-radius: {rs}px; color: {text}; text-align: center; }}
QProgressBar::chunk {{ background: {accent}; border-radius: {rs}px; }}
"""


def _sheet_values(theme: str) -> dict:
    t = {k: v for k, v in TOKENS[theme].items() if ":" not in k}
    t.update(r=RADIUS["control"], rc=RADIUS["card"], rs=RADIUS["small"])
    t["err_line"] = alpha(QColor(t["error"]), 0.6).name(QColor.HexArgb)
    # Brightening the existing dark accent would lower white text below 4.5:1.
    # Use a palette token with adequate contrast; retain the historical colour table.
    t["primary_hover"] = (t["accent_hover"] if contrast(QColor(t["accent_hover"]), QColor(t["on_accent"])) >= 4.5
                          else t["accent_pressed"])
    t.update(_assets(theme))
    return t


def _check_scoped(name: str, css: str) -> None:
    """A registered builder may only add rules scoped by an objectName ('#name')."""
    body = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for block in body.split("}"):
        if "{" not in block:
            continue
        for sel in block.split("{", 1)[0].split(","):
            sel = sel.strip()
            if sel and "#" not in sel:
                raise ValueError(f"register_qss({name!r}): the rule {sel!r} is not scoped by an objectName")


def register_qss(name: str, builder: Callable[[str], str]) -> None:
    """Add the rules ``builder(theme)`` returns (every selector scoped by an objectName, '#name') to the sheet of both
    themes; registering a name again replaces its rules.  A themed application gets the new sheet at once."""
    if not callable(builder):
        raise TypeError("register_qss needs a builder(theme) -> str")
    for th in THEMES:
        _check_scoped(name, str(builder(th) or ""))
    old = _EXTRA.get(name)
    _EXTRA[name] = builder
    app = QApplication.instance()
    if _applied and app is not None:
        if old is not None and str(old(_applied)) == str(builder(_applied)):
            return
        app.setStyleSheet(stylesheet(_applied))


def stylesheet(theme: str) -> str:
    """The generated application style sheet of ``theme`` ('light' | 'dark'), registered extras included."""
    theme = theme if theme in THEMES else "light"
    css = _BASE.format(**_sheet_values(theme))
    for name, builder in _EXTRA.items():
        extra = str(builder(theme) or "")
        if extra.strip():
            css += f"\n/* {name} */\n{extra}\n"
    return css


def rule_count(css: str) -> int:
    """How many rule blocks a sheet has."""
    return len(re.findall(r"\{[^{}]*\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S)))


# ====================================================================== applying
def _system_is_dark() -> bool:
    """Does the OS currently ask for a dark colour scheme?  (Qt >= 6.5 style hint; False when unknown.)"""
    app = QApplication.instance()
    if app is None:
        return False
    try:
        return app.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except Exception:  # noqa: BLE001 - very old Qt without the hint
        return False


def resolve_dark(theme: str) -> bool:
    """``theme`` (system | light | dark) -> use the dark palette?"""
    return theme == "dark" or (theme == "system" and _system_is_dark())


def _on_scheme_changed(*_a) -> None:
    """The OS switched light / dark while the setting follows the system: re-apply palette and sheet."""
    if _requested == "system":
        apply("system")


def _hook_scheme_changes(app: QApplication) -> None:
    global _scheme_hooked
    if _scheme_hooked:
        return
    sig = getattr(app.styleHints(), "colorSchemeChanged", None)
    if sig is None:
        return
    try:
        sig.connect(_on_scheme_changed)
        _scheme_hooked = True
    except Exception:  # noqa: BLE001
        pass


def apply(theme: str) -> None:
    """Fusion + the palette + the style sheet of ``theme`` (system | light | dark); with "system" the application keeps
    following the OS (``colorSchemeChanged``).  The old ``apply_theme``.  A palette or a style sheet the application
    already has is not set again: setting one re-polishes every widget, also when nothing changes."""
    global _requested, _applied, _fusion_applied
    app = QApplication.instance()
    if app is None:
        return
    theme = theme if theme in ("system", "light", "dark") else "system"
    _requested = theme
    if not _fusion_applied:
        app.setStyle("Fusion")
        _fusion_applied = True
    name = "dark" if resolve_dark(theme) else "light"
    pal, css = palette(name), stylesheet(name)
    if app.palette() != pal:
        app.setPalette(pal)
    if app.styleSheet() != css:
        app.setStyleSheet(css)
    _applied = name
    # A toolbar carries its own proxy style (toolbar_ext_style), which bypasses the application sheet and keeps a
    # stale palette from its last polish; re-apply a themed chrome palette so the bar follows light/dark and sits
    # on the surface tone rather than the window tone.
    chrome = QPalette(pal)
    chrome.setColor(QPalette.Window, QColor(TOKENS[name]["surface"]))
    chrome.setColor(QPalette.Button, QColor(TOKENS[name]["surface"]))
    for widget in app.allWidgets():
        if isinstance(widget, QToolBar):
            widget.setPalette(chrome)
    _hook_scheme_changes(app)


apply_theme = apply


def apply_font(app: QApplication | None = None) -> QFont:
    """The application font: Segoe UI Variable Text for Latin letters and digits, Microsoft YaHei UI for Chinese
    (system fonts, by name), at least ``TYPE['body']`` pt.  Without any of them (an offscreen platform without fonts)
    the font stays as it is.  Returns it."""
    app = app or QApplication.instance()
    f = QFont(app.font()) if app is not None else QFont()
    have = [x for x in FONT_FAMILIES if QFontDatabase.hasFamily(x)]
    if not have:                    # no UI font at all (an offscreen test platform): keep the font as it is
        return f
    f.setFamilies(have)
    f.setPointSizeF(max(f.pointSizeF(), TYPE["body"]))
    if app is not None:
        app.setFont(f)
    return f


def bootstrap(app: QApplication | None = None, theme: str = "system") -> None:
    """The one start-up path for every themed process: Fusion, palette and style sheet (:func:`apply`), the font, and
    the wheel guard (unfocused drop-down lists and number boxes ignore the mouse wheel)."""
    from . import guards

    app = app or QApplication.instance()
    if app is None:
        return
    apply(theme)
    apply_font(app)
    guards.install_wheel_guard(app)


def _repolish(w) -> None:
    st = w.style()
    st.unpolish(w)
    st.polish(w)
    w.update()


def set_tier(button, tier: str) -> None:
    """The look of a button: 'primary' (accent fill), 'secondary' (the default framed button), 'quiet' (flat) or
    'danger' (red, for removing things)."""
    if tier not in TIERS:
        raise ValueError(f"unknown button tier {tier!r} (one of {', '.join(TIERS)})")
    button.setProperty("tier", "" if tier == "secondary" else tier)
    _repolish(button)


def tier_of(button) -> str:
    v = str(button.property("tier") or "")
    if not v and button.objectName() == "primary":
        return "primary"
    return v if v in TIERS else "secondary"


def set_surface(widget, role: str = "card") -> None:
    """Give one explicitly chosen panel a theme-backed surface, without an effect or global polish."""
    if role not in SURFACE_ROLES:
        raise ValueError(f"unknown surface role {role!r}")
    if widget.property("ogSurface") == role:
        return
    widget.setProperty("ogSurface", role)
    widget.setAttribute(Qt.WA_StyledBackground, True)
    _repolish(widget)


def set_text_role(label, role: str = "body") -> None:
    """Apply the shared text hierarchy to one label; repeat calls do not trigger another polish."""
    if role not in TYPE:
        raise ValueError(f"unknown text role {role!r}")
    if label.property("ogTextRole") == role:
        return
    label.setProperty("ogTextRole", role)
    font = QFont(label.font())
    font.setPointSizeF(TYPE[role])
    font.setWeight(QFont.DemiBold if role in ("title", "display") else QFont.Normal)
    label.setFont(font)
    _repolish(label)


# ====================================================================== the toolbar overflow button
TOOLBAR_EXT_EXTENT = 24         # its width in logical px (Fusion: 12 - at 150 % too narrow to hit, its arrow cut off)
_ext_style = None               # the style toolbar_ext_style hands out (one, as long as the application lives)


class _ToolBarExtStyle(QProxyStyle):
    """Fusion with a wider toolbar overflow button; every other metric and all painting are Fusion's."""

    def pixelMetric(self, metric, option=None, widget=None):  # noqa: N802 - Qt override
        if metric == QStyle.PM_ToolBarExtensionExtent:
            return TOOLBAR_EXT_EXTENT
        return super().pixelMetric(metric, option, widget)


def toolbar_ext_style(tb) -> None:
    """The overflow (») button of the toolbar ``tb`` becomes ``TOOLBAR_EXT_EXTENT`` px wide.  The toolbar places that
    button by a style metric, so a style sheet rule cannot widen it (the button then runs out of the toolbar): ``tb``
    alone gets a style of its own - Fusion with that one metric changed.  The application style is not touched (a
    proxy there has no name and every widget would go through it).  The style object is shared by the toolbars and
    belongs to the application: it outlives every toolbar that uses it."""
    global _ext_style
    if tb is None or tb.property("ogExtStyle"):
        return
    if _ext_style is None or not shiboken6.isValid(_ext_style):
        _ext_style = _ToolBarExtStyle("Fusion")
        app = QApplication.instance()
        if app is not None:
            _ext_style.setParent(app)
    tb.setProperty("ogExtStyle", True)
    tb.setStyle(_ext_style)
    app = QApplication.instance()
    if app is not None:
        nm = "dark" if palette_is_dark(app.palette()) else "light"
        chrome = QPalette(app.palette())
        chrome.setColor(QPalette.Window, QColor(TOKENS[nm]["surface"]))
        chrome.setColor(QPalette.Button, QColor(TOKENS[nm]["surface"]))
        tb.setPalette(chrome)   # the proxy's polish would otherwise leave Fusion's light palette on the chrome


# ====================================================================== tables
class _RowPainter(QObject):
    """Paints the row backgrounds of a :func:`style_table` view under its items: the whole row under the mouse, and a
    selected row with the soft selection colour plus a short accent bar at its left edge."""

    def __init__(self, view: QAbstractItemView):
        super().__init__(view)
        self.hover = -1
        vp = view.viewport()
        vp.setMouseTracking(True)
        vp.installEventFilter(self)

    @property
    def view(self) -> QAbstractItemView:
        # (the Qt parent, not a stored reference: a Python wrapper cycle could be collected on another thread)
        return self.parent()

    def _row_rect(self, row: int) -> QRect:
        v = self.view
        model = v.model()
        if model is None or row < 0 or row >= model.rowCount(v.rootIndex()):
            return QRect()
        cols = model.columnCount(v.rootIndex())
        first = v.visualRect(model.index(row, 0, v.rootIndex()))
        last = v.visualRect(model.index(row, max(0, cols - 1), v.rootIndex()))
        r = first.united(last)
        return QRect(0, r.top(), v.viewport().width(), r.height())

    def _row_at(self, y: int) -> int:
        idx = self.view.indexAt(QPointF(4, y).toPoint())
        return idx.row() if idx.isValid() else -1

    def _set_hover(self, row: int) -> None:
        if row == self.hover:
            return
        vp = self.view.viewport()
        for r in (self.hover, row):
            rect = self._row_rect(r)
            if not rect.isEmpty():
                vp.update(rect)
        self.hover = row

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        t = ev.type()
        if t == QEvent.MouseMove:
            self._set_hover(self._row_at(int(ev.position().y())))
        elif t in (QEvent.Leave, QEvent.Hide):
            self._set_hover(-1)
        elif t == QEvent.Paint:
            self._paint(ev.rect())
        return False

    def _paint(self, area: QRect) -> None:
        v = self.view
        model, sm = v.model(), v.selectionModel()
        if model is None:
            return
        vp = v.viewport()
        root = v.rootIndex()
        rows = model.rowCount(root)
        if rows <= 0:
            return
        top = self._row_at(area.top())
        top = 0 if top < 0 else top
        bottom = self._row_at(area.bottom())
        bottom = rows - 1 if bottom < 0 else bottom
        whole = v.selectionBehavior() == QAbstractItemView.SelectRows
        p = QPainter(vp)
        try:
            hover, sel, bar = token("hover"), token("sel"), token("sel_line")
            for row in range(top, bottom + 1):
                if isinstance(v, QTableView) and v.isRowHidden(row):
                    continue
                rect = self._row_rect(row)
                if rect.isEmpty() or not rect.intersects(area):
                    continue
                selected = sm is not None and (sm.isRowSelected(row, root) if whole else False)
                if selected:
                    p.fillRect(rect, sel)
                    h = max(10, rect.height() - 16)
                    p.setRenderHint(QPainter.Antialiasing, True)
                    p.setPen(Qt.NoPen)
                    p.setBrush(bar)
                    p.drawRoundedRect(QRectF(2, rect.center().y() - h / 2 + 0.5, SEL_BAR_W, h), 1.5, 1.5)
                    p.setRenderHint(QPainter.Antialiasing, False)
                elif row == self.hover:
                    p.fillRect(rect, hover)
                if sm is not None and not whole and not selected:
                    for col in range(model.columnCount(root)):
                        idx = model.index(row, col, root)
                        if sm.isSelected(idx):
                            p.fillRect(v.visualRect(idx), sel)
        finally:
            p.end()


def style_table(view: QAbstractItemView, *, density: str = "standard") -> None:
    """Direction A table: ``ROW_H[density]`` px rows, no grid, the whole row tinted under the mouse, a soft selection
    with a 3 px accent bar at its left, headers left-aligned and not bold.  The row backgrounds are painted under the
    items, so delegates only paint their content."""
    h = ROW_H.get(density, ROW_H["standard"])
    view.setProperty("ogTable", True)
    view.setAlternatingRowColors(False)
    view.setMouseTracking(True)
    if isinstance(view, QTableView):
        view.setShowGrid(False)
        vh = view.verticalHeader()
        vh.setMinimumSectionSize(min(vh.minimumSectionSize(), h))
        vh.setDefaultSectionSize(h)
        hh = view.horizontalHeader()
        hh.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        hh.setHighlightSections(False)
    header = getattr(view, "header", None)
    if callable(header):
        hh = header()
        if isinstance(hh, QHeaderView):
            hh.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            hh.setHighlightSections(False)
    if not any(isinstance(c, _RowPainter) for c in view.children()):
        _RowPainter(view)
    _repolish(view)


# ====================================================================== cell painters
def _snap(v: float, dpr: float) -> float:
    return round(v * dpr) / dpr


def _dpr(p: QPainter) -> float:
    dev = p.device()
    try:
        return float(dev.devicePixelRatioF()) if dev is not None else 1.0
    except Exception:  # noqa: BLE001
        return 1.0


def bar_track(rect, dpr: float = 1.0) -> QRectF:
    """The 6 px track :func:`paint_progress` draws inside ``rect``: the full width, centred vertically, on whole device
    pixels."""
    r = QRectF(rect)
    hh = _snap(BAR_H, dpr)
    top = _snap(r.center().y() - hh / 2, dpr)
    left, right = _snap(r.left(), dpr), _snap(r.right(), dpr)
    return QRectF(left, top, max(hh, right - left), hh)


def busy_phase(now: float | None = None) -> float:
    """The busy-bar phase (0..1), using the high-resolution presentation clock when ``now`` is omitted.

    All bars share ``time.perf_counter()`` and one go over and back per ``BUSY_PERIOD``. Explicit times keep
    deterministic painting possible; this clock never controls download deadlines or business cooldowns.
    """
    t = time.perf_counter() if now is None else float(now)
    return (t / BUSY_PERIOD) % 1.0


def progress_fill(role: str, selected: bool = False, theme: str | None = None) -> QColor:
    """The fill colour of a progress bar for a colour role (>= 3:1 on the track and on the selected row)."""
    th = _theme(theme)
    if role in ("accent", "running", "info", "accent_text"):
        return token("accent_text" if th == "dark" else "accent", th)
    if role in ("muted", "subtle", "disabled", "queued", "paused", "canceled"):
        return token("subtle", th)
    return token(role, th)


def track_color(selected: bool = False, theme: str | None = None) -> QColor:
    """The empty track.  On a selected row a shade darker than the selection, so every fill keeps >= 3:1 against
    it (a lighter shade left the red and grey fills of the dark theme at 2.5 - 2.7:1)."""
    th = _theme(theme)
    if selected:
        if th == "dark":
            return mix(token("stage", th), token("sel", th), 0.10)
        return mix(token("text", th), token("sel", th), 0.04)
    return token("track", th)


def paint_progress(p: QPainter, rect, *, value: float | None, role: str, phase: float | None = None,
                   selected: bool = False) -> QRectF:
    """A progress bar that fills LEFT to RIGHT: a 6 px rounded track across ``rect``, centred vertically; ``value``
    0..1 fills that share in the colour of ``role``.  ``value`` None with a ``phase`` (0..1, wrapping) draws a block of
    22 % of the track sliding back and forth (busy: the total is not known); neither: the track alone.  Returns the
    track rect."""
    dpr = _dpr(p)
    track = bar_track(rect, dpr)
    radius = track.height() / 2
    p.save()
    try:
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(track_color(selected))
        p.drawRoundedRect(track, radius, radius)
        fill = progress_fill(role, selected)
        if value is not None:
            v = max(0.0, min(1.0, float(value)))
            if v > 0:
                w = min(track.width(), max(track.height(), _snap(track.width() * v, dpr)))
                p.setBrush(fill)
                p.drawRoundedRect(QRectF(track.left(), track.top(), w, track.height()), radius, radius)
        elif phase is not None:
            bw = _snap(track.width() * BUSY_BLOCK, dpr)
            t = float(phase) % 1.0
            t = t * 2 if t < 0.5 else 2 - t * 2
            x = _snap(track.left() + t * (track.width() - bw), dpr)
            p.setBrush(fill)
            p.drawRoundedRect(QRectF(x, track.top(), bw, track.height()), radius, radius)
    finally:
        p.restore()
    return track


def pill_colors(role: str, selected: bool = False, theme: str | None = None) -> tuple[QColor, QColor]:
    """(text, background) of a status pill: the role's colour as text on a tint of it, over the row colour."""
    th = _theme(theme)
    dark = th == "dark"
    base = role_color(role, th)
    row = token("sel" if selected else "surface", th)
    bg = mix(base, row, (0.22 if selected else 0.16) if dark else (0.16 if selected else 0.11))
    fg = QColor(base)
    if dark:
        fg = mix(QColor("#ffffff"), base, 0.30 if selected else 0.12)
    elif selected:
        fg = mix(QColor("#000000"), base, 0.18)
    return fg, bg


def paint_pill(p: QPainter, rect, text: str, role: str, *, font: QFont, selected: bool = False) -> QRectF:
    """A status pill (text in the colour of ``role`` on a tint of it) at the left of ``rect``, centred vertically, as
    wide as the text (never wider than ``rect``).  Returns the pill's rect."""
    r = QRectF(rect)
    dpr = _dpr(p)
    fm = QFontMetricsF(font)
    h = _snap(min(r.height(), float(PILL_H)), dpr)
    w = min(r.width(), fm.horizontalAdvance(text) + 2 * PILL_PAD)
    pill = QRectF(_snap(r.left(), dpr), _snap(r.center().y() - h / 2, dpr), _snap(w, dpr), h)
    fg, bg = pill_colors(role, selected)
    p.save()
    try:
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(pill, h / 2, h / 2)
        p.setPen(fg)
        p.setFont(font)
        shown = fm.elidedText(text, Qt.ElideRight, max(0.0, pill.width() - 2 * PILL_PAD + 2))
        p.drawText(pill, Qt.AlignCenter, shown)
    finally:
        p.restore()
    return pill


def dot_color(platform: str, theme: str | None = None) -> QColor:
    return token(f"platform:{platform}", theme)


def paint_dot(p: QPainter, center, platform: str, *, d: float = DOT_D) -> QRectF:
    """The platform's colour dot (``d`` px) centred on ``center``.  Returns its rect."""
    c = QPointF(center)
    r = QRectF(c.x() - d / 2, c.y() - d / 2, d, d)
    p.save()
    try:
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(dot_color(platform))
        p.drawEllipse(r)
    finally:
        p.restore()
    return r


# ====================================================================== v0.18 platform marks
# A platform's mark: a solid rounded block in its token colour with its short name on it (the 「+N」 menu, the 「平台」
# page, the 「我使用的平台」 boxes, the 其他网站 rows); where a name is written next to it the dot stays.
MARK_SIZE = 16                  # px at 1.0
MARK_RADIUS = 4
MARK_PT_TWO, MARK_PT_ONE = 7.0, 8.0          # two Latin letters (demi-bold) / one letter or one CJK character
MARK_MIN_CONTRAST = 4.5
MARK_MAX_DARKEN = 0.08          # the light theme may darken a block this much so its text stays readable
MARK_LIGHT_TEXT, MARK_DARK_TEXT = "#ffffff", "#141518"
UNKNOWN_MARK = "?"
_mark_icons: dict = {}


def mark_text(key) -> str:
    """The text of ``key``'s mark: the descriptor's ``short`` (「其」 for 其他网站), '?' for anything else."""
    return _platforms.short(key) if _platforms.is_known(key) else UNKNOWN_MARK


def mark_colors(key, theme: str | None = None) -> tuple[QColor, QColor]:
    """(block, text) of ``key``'s mark: the platform's token and white or near-black text, whichever contrasts more;
    in the light theme the block is darkened by at most MARK_MAX_DARKEN until white text reaches MARK_MIN_CONTRAST.
    An unknown key is drawn in the muted grey."""
    th = _theme(theme)
    base = token(f"platform:{key}", th) if _platforms.is_known(key) else token("muted", th)
    light, dark = QColor(MARK_LIGHT_TEXT), QColor(MARK_DARK_TEXT)

    def best(bg: QColor) -> QColor:
        return QColor(light) if contrast(light, bg) >= contrast(dark, bg) else QColor(dark)

    fg = best(base)
    if th != "light" or contrast(fg, base) >= MARK_MIN_CONTRAST:
        return base, fg
    for step in range(1, 9):
        bg = mix(QColor("#000000"), base, MARK_MAX_DARKEN * step / 8)
        if contrast(light, bg) >= MARK_MIN_CONTRAST:
            return bg, QColor(light)
    bg = mix(QColor("#000000"), base, MARK_MAX_DARKEN)
    return bg, best(bg)


def mark_font(text: str, side: float = MARK_SIZE, base: QFont | None = None) -> QFont:
    """The font of a mark ``side`` px wide: 7 pt demi-bold for two Latin letters, 8 pt for one letter or a CJK
    character (scaled with the block)."""
    app = QApplication.instance()
    f = QFont(base) if base is not None else (QFont(app.font()) if app is not None else QFont())
    text = str(text or "")
    latin = all(c.isascii() for c in text)
    pt = MARK_PT_TWO if (latin and len(text) >= 2) else MARK_PT_ONE
    f.setPointSizeF(max(1.0, pt * float(side) / MARK_SIZE))
    f.setWeight(QFont.DemiBold if latin else QFont.Normal)
    f.setKerning(True)
    return f


def mark_rect(rect) -> QRectF:
    """The square block :func:`paint_mark` draws in ``rect``: as large as ``rect``'s shorter side, centred."""
    r = QRectF(rect)
    side = max(0.0, min(r.width(), r.height()))
    return QRectF(r.center().x() - side / 2, r.center().y() - side / 2, side, side)


def paint_mark(p: QPainter, rect, key, *, theme: str | None = None) -> QRectF:
    """``key``'s mark in ``rect`` (a square, MARK_SIZE px at 1.0 when ``rect`` is that size; the corners and the text
    scale with it).  Returns the block's rect."""
    dpr = _dpr(p)
    r = mark_rect(rect)
    block = QRectF(_snap(r.left(), dpr), _snap(r.top(), dpr), _snap(r.width(), dpr), _snap(r.height(), dpr))
    if block.width() <= 0:
        return block
    bg, fg = mark_colors(key, theme)
    text = mark_text(key)
    radius = MARK_RADIUS * block.width() / MARK_SIZE
    p.save()
    try:
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(block, radius, radius)
        p.setFont(mark_font(text, block.width()))
        p.setPen(fg)
        p.drawText(block, Qt.AlignCenter, text)
    finally:
        p.restore()
    return block


def mark_pixmap(key, size: int = MARK_SIZE, *, dpr: float = 1.0, theme: str | None = None) -> QPixmap:
    """``key``'s mark on a transparent pixmap ``size`` logical px square at ``dpr``."""
    dpr = max(0.5, float(dpr or 1.0))
    side = max(1, int(round(size * dpr)))
    pm = QPixmap(side, side)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    try:
        paint_mark(p, QRectF(0, 0, side / dpr, side / dpr), key, theme=theme)
    finally:
        p.end()
    return pm


def _app_dpr() -> float:
    app = QApplication.instance()
    try:
        return float(app.devicePixelRatio()) if app is not None else 1.0
    except Exception:  # noqa: BLE001
        return 1.0


def mark_icon(key, size: int = MARK_SIZE, *, dpr: float | None = None, theme: str | None = None) -> QIcon:
    """``key``'s mark as a QIcon (``size`` logical px), kept per theme × device pixel ratio × key × size."""
    th = _theme(theme)
    d = _app_dpr() if dpr is None else max(0.5, float(dpr))
    k = (th, round(d, 3), str(key), int(size))
    icon = _mark_icons.get(k)
    if icon is None:
        icon = QIcon(mark_pixmap(key, size, dpr=d, theme=th))
        _mark_icons[k] = icon
    return icon


def describe() -> str:
    """A short JSON summary of the theme state (for logs and diagnostics)."""
    return json.dumps({"requested": _requested, "applied": _applied, "extra": list(_EXTRA)}, ensure_ascii=False)

"""COZONE Studio Automated Dual-Theme x 4-Size x 4-DPI Visual Contrast, Clipping, Hex-Leak & Rogue Popup Audit Engine 2.1.

Pure stdlib + PySide6 audit harness that drives a real offscreen ``StudioWindow``
(plus standalone ``CinemaPlayerWindow``) across v1.2.3+ Dual-Theme (``obsidian``
Dark + ``alabaster`` Soft Sand Light, cold-start + runtime hot-switch), 4 responsive
window sizes (``940x620``, ``1100x700``, ``1260x830``, ``1440x900``), 4 DPI scales
(``1.0``, ``1.25``, ``1.5``, ``2.0``), and all core Studio pages/overlays (Pure
Aggregate Music Downloader, Live Hub, Cinema, Ebook, Capture/Transfers/Library, and
Control Center) while enforcing WCAG 2.1 >= 4.5:1 contrast, zero text clip, zero
cross-theme hex leaks, and zero unauthorized top-level popups via ``UnauthorizedPopupSpy``.

CLI:
    python -B -X utf8 tools/studio_visual_audit.py --out-dir <dir> [--fail-on-rogue-popups] [--fail-on-hex-leaks]
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from functools import lru_cache
import html
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable, Mapping, Sequence
import weakref

_LOG = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
ALL_THEMES: tuple[str, ...] = ("obsidian", "alabaster")
DUAL_THEMES: tuple[str, ...] = ALL_THEMES
ALL_SIZES: tuple[str, ...] = ("940x620", "1100x700", "1260x830", "1440x900")
ALL_DPI_SCALES: tuple[float, ...] = (1.0, 1.25, 1.5, 2.0)

CORE_WORKBENCH_PAGES: tuple[str, ...] = (
    "cinema",
    "live",
    "music",
    "ebook_discover",
    "ebook_shelf",
    "ebook_reader_reflow",
    "ebook_reader_pdf",
    "ebook_sources",
    "capture",
    "transfers",
    "library",
    "control",
)

ALL_PAGES: tuple[str, ...] = (
    "capture",
    "transfers",
    "sniff",
    "subscriptions",
    "discover",
    "library",
    "cinema",
    "live",
    "music",
    "ebook_discover",
    "ebook_shelf",
    "ebook_reader_reflow",
    "ebook_reader_pdf",
    "ebook_sources",
    "control",
    "command_palette",
    "quick_help",
)

DPI_PROBE_PAGES: tuple[str, ...] = (
    "capture",
    "transfers",
    "library",
    "music",
    "live",
    "ebook_sources",
    "control",
)

WCAG_NORMAL_MIN_RATIO = 4.5
WCAG_LARGE_MIN_RATIO = 3.0


# ---------------------------------------------------------------------------
# Mandatory Sandbox Double-Lock (runs BEFORE importing/creating StudioWindow)
# ---------------------------------------------------------------------------
class SandboxViolationError(RuntimeError):
    """Raised when APPDATA or LOCALAPPDATA resolves outside an isolated sandbox."""


def _norm_path(raw: str | Path) -> str:
    expanded = os.path.expandvars(os.path.expanduser(str(raw)))
    resolved = Path(expanded).resolve(strict=False)
    return os.path.normcase(os.path.normpath(str(resolved)))


def _windows_shell_folder(csidl: int) -> str | None:
    if sys.platform != "win32":
        return None
    try:
        buf = ctypes.create_unicode_buffer(260)
        rc = ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf)
        if rc == 0 and buf.value:
            return _norm_path(buf.value)
    except (OSError, AttributeError, ValueError) as exc:
        _LOG.debug("SHGetFolderPathW(%s) lookup failed: %s", csidl, exc)
        return None
    return None


def _real_user_appdata_roots(env: Mapping[str, str]) -> tuple[set[str], set[str]]:
    roaming: set[str] = set()
    local: set[str] = set()

    for candidate_home in (
        Path.home(),
        Path(env["USERPROFILE"]) if env.get("USERPROFILE") else None,
        Path(os.environ["USERPROFILE"]) if os.environ.get("USERPROFILE") else None,
    ):
        if candidate_home is None:
            continue
        roaming.add(_norm_path(candidate_home / "AppData" / "Roaming"))
        local.add(_norm_path(candidate_home / "AppData" / "Local"))

    sh_roaming = _windows_shell_folder(26)  # CSIDL_APPDATA
    sh_local = _windows_shell_folder(28)  # CSIDL_LOCAL_APPDATA
    if sh_roaming:
        roaming.add(sh_roaming)
    if sh_local:
        local.add(sh_local)
    return roaming, local


def _is_under_root(path_norm: str, root_norm: str) -> bool:
    if path_norm == root_norm:
        return True
    sep = os.sep
    prefix = root_norm if root_norm.endswith(sep) else root_norm + sep
    return path_norm.startswith(prefix)


def _has_sandbox_marker(parts_lower: Sequence[str]) -> bool:
    for part in parts_lower:
        if any(tok in part for tok in ("sandbox", "pytest", "tmp", "temp", "audit")):
            return True
    return False


def _validate_single_sandbox_dir(var_name: str, raw_val: str | None, env: Mapping[str, str]) -> str:
    val = str(raw_val or "").strip()
    if not val:
        raise SandboxViolationError(
            f"Sandbox double-lock refused startup: {var_name} is missing or empty."
        )

    resolved_path = Path(os.path.expandvars(os.path.expanduser(val))).resolve(strict=False)
    norm = _norm_path(resolved_path)
    parts_lower = [p.lower().rstrip("\\/") for p in resolved_path.parts]

    # Never touch real production repo/profile D:\cz93
    prod_root = _norm_path(r"D:\cz93")
    if _is_under_root(norm, prod_root):
        raise SandboxViolationError(
            f"Sandbox double-lock refused startup: {var_name} points inside forbidden workspace root ({resolved_path})."
        )

    # Reject any generic ...\AppData\Roaming or ...\AppData\Local target (or COZONE/OmniGrab/Programs inside it)
    for idx in range(len(parts_lower) - 1):
        if parts_lower[idx] == "appdata" and parts_lower[idx + 1] in ("roaming", "local"):
            tail = parts_lower[idx + 2 :]
            if not tail:
                raise SandboxViolationError(
                    f"Sandbox double-lock refused startup: {var_name} resolves to user AppData ({resolved_path})."
                )
            if tail[0] in ("cozone", "omnigrab", "programs"):
                raise SandboxViolationError(
                    f"Sandbox double-lock refused startup: {var_name} targets real application data ({resolved_path})."
                )
            if parts_lower[idx + 1] == "roaming" and not _has_sandbox_marker(tail):
                raise SandboxViolationError(
                    f"Sandbox double-lock refused startup: {var_name} is inside AppData\\Roaming without sandbox isolation ({resolved_path})."
                )
            if parts_lower[idx + 1] == "local":
                # Only allow inside AppData\Local\Temp\<subdir> or an explicit sandbox subdir
                if tail[0] == "temp":
                    if len(tail) < 2:
                        raise SandboxViolationError(
                            f"Sandbox double-lock refused startup: {var_name} must use a subdirectory inside Temp ({resolved_path})."
                        )
                elif not _has_sandbox_marker(tail):
                    raise SandboxViolationError(
                        f"Sandbox double-lock refused startup: {var_name} is inside AppData\\Local outside a temp/sandbox path ({resolved_path})."
                    )

    roaming_roots, local_roots = _real_user_appdata_roots(env)
    for r_root in roaming_roots:
        if _is_under_root(norm, r_root):
            rel = os.path.relpath(norm, r_root)
            rel_parts = [p.lower() for p in Path(rel).parts if p not in (".", "")]
            if not rel_parts or not _has_sandbox_marker(rel_parts):
                raise SandboxViolationError(
                    f"Sandbox double-lock refused startup: {var_name} resolves to real user AppData\\Roaming ({resolved_path})."
                )

    for l_root in local_roots:
        if _is_under_root(norm, l_root):
            rel = os.path.relpath(norm, l_root)
            rel_parts = [p.lower() for p in Path(rel).parts if p not in (".", "")]
            if not rel_parts:
                raise SandboxViolationError(
                    f"Sandbox double-lock refused startup: {var_name} resolves to real user AppData\\Local ({resolved_path})."
                )
            if rel_parts[0] == "temp":
                if len(rel_parts) < 2:
                    raise SandboxViolationError(
                        f"Sandbox double-lock refused startup: {var_name} must point inside a Temp subdirectory ({resolved_path})."
                    )
            elif not _has_sandbox_marker(rel_parts):
                raise SandboxViolationError(
                    f"Sandbox double-lock refused startup: {var_name} resolves inside real user AppData\\Local ({resolved_path})."
                )

    return str(resolved_path)


def assert_sandbox_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Enforce mandatory sandbox isolation for APPDATA and LOCALAPPDATA."""
    target_env = os.environ if env is None else env
    checked_appdata = _validate_single_sandbox_dir("APPDATA", target_env.get("APPDATA"), target_env)
    checked_local = _validate_single_sandbox_dir(
        "LOCALAPPDATA", target_env.get("LOCALAPPDATA"), target_env
    )
    return {"APPDATA": checked_appdata, "LOCALAPPDATA": checked_local}


# ---------------------------------------------------------------------------
# Qt / WCAG 2.1 Color Math & QSS Cascade Resolver
# ---------------------------------------------------------------------------
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QMouseEvent, QPalette  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QAbstractScrollArea,
    QApplication,
    QComboBox,
    QGraphicsOpacityEffect,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QScrollBar,
    QSizeGrip,
    QSlider,
    QSplitter,
    QStackedLayout,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QTableView,
    QTabWidget,
    QToolButton,
    QToolTip,
    QWidget,
)


def _srgb_channel_to_linear(channel_255: int) -> float:
    s = max(0.0, min(1.0, float(channel_255) / 255.0))
    if s <= 0.04045:
        return s / 12.92
    return ((s + 0.055) / 1.055) ** 2.4


def relative_luminance(color: QColor) -> float:
    """Compute exact WCAG 2.1 relative luminance for an opaque sRGB QColor."""
    r = _srgb_channel_to_linear(color.red())
    g = _srgb_channel_to_linear(color.green())
    b = _srgb_channel_to_linear(color.blue())
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def composite_over(fg: QColor, bg: QColor) -> QColor:
    """Alpha-composite ``fg`` over opaque ``bg`` returning an opaque QColor."""
    if not fg.isValid():
        return QColor(bg)
    if fg.alpha() >= 255:
        return QColor(fg.red(), fg.green(), fg.blue(), 255)
    if fg.alpha() <= 0:
        return QColor(bg.red(), bg.green(), bg.blue(), 255)
    a = fg.alpha() / 255.0
    inv = 1.0 - a
    r = int(round(fg.red() * a + bg.red() * inv))
    g = int(round(fg.green() * a + bg.green() * inv))
    b = int(round(fg.blue() * a + bg.blue() * inv))
    return QColor(max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)), 255)


def contrast_ratio(fg: QColor, bg: QColor) -> float:
    """Compute WCAG 2.1 contrast ratio between ``fg`` and opaque ``bg``."""
    opaque_bg = QColor(bg.red(), bg.green(), bg.blue(), 255)
    eff_fg = composite_over(fg, opaque_bg)
    l1 = relative_luminance(eff_fg)
    l2 = relative_luminance(opaque_bg)
    hi = max(l1, l2)
    lo = min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def color_to_hex(color: QColor) -> str:
    return f"#{color.red():02x}{color.green():02x}{color.blue():02x}"


_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_RGBA_RE = re.compile(r"rgba?\(\s*([^)]+?)\s*\)", re.IGNORECASE)
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_GRADIENT_STOP_RE = re.compile(
    r"stop\s*:\s*[0-9.]+\s+(#[0-9a-fA-F]{3,8}|rgba?\([^)]+\)|transparent|[a-zA-Z]+)",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_COLOR_STYLE_RE = re.compile(
    r"""(?:style\s*=\s*["'][^"']*\bcolor\s*:\s*([^;"']+)[^"']*["']|color\s*=\s*["']([^"']+)["'])""",
    re.IGNORECASE,
)


def _parse_channel_value(token: str) -> int:
    s = token.strip()
    if s.endswith("%"):
        return int(round(max(0.0, min(100.0, float(s[:-1]))) * 2.55))
    return int(round(max(0.0, min(255.0, float(s)))))


def _parse_alpha_value(token: str) -> int:
    s = token.strip()
    if s.endswith("%"):
        return int(round(max(0.0, min(100.0, float(s[:-1]))) * 2.55))
    val = float(s)
    # Qt QSS accepts 0.0..1.0 float OR 0..255 int
    if "." in s or (0.0 <= val <= 1.0 and s != "255"):
        return int(round(max(0.0, min(1.0, val)) * 255.0))
    return int(round(max(0.0, min(255.0, val))))


def parse_qss_color(raw: str) -> QColor | None:
    """Parse a Qt QSS color expression (#hex, #AARRGGBB, rgb/rgba, gradient, transparent, named)."""
    val = str(raw or "").strip()
    if not val:
        return None
    val = re.sub(r"\s*!important\s*$", "", val, flags=re.IGNORECASE).strip()
    low = val.lower()

    if low in ("transparent", "none"):
        return QColor(0, 0, 0, 0)

    if "gradient(" in low:
        stops = [parse_qss_color(m.group(1)) for m in _GRADIENT_STOP_RE.finditer(val)]
        valid = [c for c in stops if c is not None and c.isValid()]
        if valid:
            n = len(valid)
            r = int(round(sum(c.red() for c in valid) / n))
            g = int(round(sum(c.green() for c in valid) / n))
            b = int(round(sum(c.blue() for c in valid) / n))
            a = int(round(sum(c.alpha() for c in valid) / n))
            return QColor(r, g, b, a)
        return None

    m_rgba = _RGBA_RE.search(val)
    if m_rgba:
        parts = [p.strip() for p in m_rgba.group(1).split(",") if p.strip()]
        try:
            if len(parts) == 3:
                return QColor(
                    _parse_channel_value(parts[0]),
                    _parse_channel_value(parts[1]),
                    _parse_channel_value(parts[2]),
                    255,
                )
            if len(parts) == 4:
                return QColor(
                    _parse_channel_value(parts[0]),
                    _parse_channel_value(parts[1]),
                    _parse_channel_value(parts[2]),
                    _parse_alpha_value(parts[3]),
                )
        except ValueError:
            return None

    m_hex = _HEX_RE.search(val)
    if m_hex:
        hx = m_hex.group(0)
        if len(hx) == 9:
            # Qt QSS uses #AARRGGBB
            a = int(hx[1:3], 16)
            r = int(hx[3:5], 16)
            g = int(hx[5:7], 16)
            b = int(hx[7:9], 16)
            return QColor(r, g, b, a)
        qc = QColor(hx)
        return qc if qc.isValid() else None

    # Shorthand background: might contain tokens like "no-repeat center white"
    for tok in re.split(r"\s+", val):
        tl = tok.lower()
        if tl == "transparent":
            return QColor(0, 0, 0, 0)
        if tl.startswith("url(") or tl in ("none", "no-repeat", "repeat", "center", "top", "bottom", "left", "right"):
            continue
        qc = QColor(tok)
        if qc.isValid():
            return qc
    return None


# Simple, fast, cached QSS rule parser & matcher
_SIMPLE_SEL_RE = re.compile(
    r"""
    (?P<exact>\.)?(?P<type>[A-Za-z_][A-Za-z0-9_]*|\*)?
    (?P<rest>(?:
        \#[A-Za-z0-9_\-]+
        |\[[^\]]+\]
        |::[A-Za-z0-9_\-]+
        |:[A-Za-z0-9_\-]+
    )*)
    """,
    re.VERBOSE,
)
_ATTR_RE = re.compile(r"""\[\s*([A-Za-z0-9_\-]+)\s*(?:=\s*["']?([^"'\]]*)["']?)?\s*\]""")


class _SimpleSelector:
    __slots__ = (
        "type_name",
        "exact_type",
        "obj_id",
        "attrs",
        "pseudos",
        "subcontrol",
        "specificity",
    )

    def __init__(self, raw: str) -> None:
        token = raw.strip()
        self.type_name: str = ""
        self.exact_type: bool = False
        self.obj_id: str = ""
        self.attrs: list[tuple[str, str | None]] = []
        self.pseudos: list[str] = []
        self.subcontrol: str = ""

        # Split subcontrol (::section etc.)
        if "::" in token:
            head, sub = token.split("::", 1)
            # sub may still carry pseudo states like ::section:checked
            if ":" in sub:
                sub_name, sub_rest = sub.split(":", 1)
                self.subcontrol = sub_name.strip().lower()
                for p in sub_rest.split(":"):
                    if p.strip():
                        self.pseudos.append(p.strip().lower())
            else:
                self.subcontrol = sub.strip().lower()
            token = head

        # Extract attributes [...]
        for m in _ATTR_RE.finditer(token):
            self.attrs.append((m.group(1), m.group(2)))
        token_no_attr = _ATTR_RE.sub("", token)

        # Extract pseudo states :checked :disabled ...
        if ":" in token_no_attr:
            parts = token_no_attr.split(":")
            token_no_attr = parts[0]
            for p in parts[1:]:
                if p.strip():
                    self.pseudos.append(p.strip().lower())

        # Extract #id
        if "#" in token_no_attr:
            t_part, id_part = token_no_attr.split("#", 1)
            token_no_attr = t_part
            self.obj_id = id_part.strip()

        t_clean = token_no_attr.strip()
        if t_clean.startswith("."):
            self.exact_type = True
            t_clean = t_clean[1:]
        if t_clean and t_clean != "*":
            self.type_name = t_clean

        id_cnt = 1 if self.obj_id else 0
        attr_cnt = len(self.attrs) + len(self.pseudos)
        type_cnt = 1 if self.type_name else 0
        self.specificity = (id_cnt, attr_cnt, type_cnt)


class _ParsedRule:
    __slots__ = ("chain", "decls", "specificity", "order", "is_bare")

    def __init__(
        self,
        chain: list[tuple[str, _SimpleSelector]],
        decls: dict[str, str],
        order: int,
        is_bare: bool = False,
    ) -> None:
        self.chain = chain  # [(combinator "" | " " | ">", SimpleSelector), ...]
        self.decls = decls
        self.order = order
        self.is_bare = is_bare
        if is_bare:
            self.specificity = (10, 0, 0)
        else:
            s0 = sum(s.specificity[0] for _, s in chain)
            s1 = sum(s.specificity[1] for _, s in chain)
            s2 = sum(s.specificity[2] for _, s in chain)
            self.specificity = (s0, s1, s2)


def _parse_declarations(body: str) -> dict[str, str]:
    decls: dict[str, str] = {}
    for stmt in body.split(";"):
        stmt = stmt.strip()
        if not stmt or ":" not in stmt:
            continue
        k, v = stmt.split(":", 1)
        kl = k.strip().lower()
        if kl in ("color", "background", "background-color"):
            decls[kl] = v.strip()
    return decls


def _parse_selector_chain(sel: str) -> list[tuple[str, _SimpleSelector]] | None:
    s = sel.strip()
    if not s:
        return None
    # Normalize spaces around '>' combinator
    s = re.sub(r"\s*>\s*", " > ", s)
    parts = [p for p in re.split(r"\s+", s) if p]
    if not parts:
        return None
    chain: list[tuple[str, _SimpleSelector]] = []
    comb = ""
    for part in parts:
        if part == ">":
            comb = ">"
            continue
        chain.append((comb, _SimpleSelector(part)))
        comb = " "
    return chain if chain else None


@lru_cache(maxsize=512)
def _parse_stylesheet_cached(css: str) -> tuple[_ParsedRule, ...]:
    if not css or not css.strip():
        return ()
    cleaned = _CSS_COMMENT_RE.sub("", css)
    rules: list[_ParsedRule] = []
    order = 0

    if "{" not in cleaned:
        decls = _parse_declarations(cleaned)
        if decls:
            rules.append(_ParsedRule([], decls, order, is_bare=True))
        return tuple(rules)

    pos = 0
    n = len(cleaned)
    while pos < n:
        brace = cleaned.find("{", pos)
        if brace < 0:
            tail = cleaned[pos:].strip()
            if tail and ":" in tail:
                decls = _parse_declarations(tail)
                if decls:
                    rules.append(_ParsedRule([], decls, order, is_bare=True))
                    order += 1
            break
        end_brace = cleaned.find("}", brace + 1)
        if end_brace < 0:
            break
        header = cleaned[pos:brace].strip()
        body = cleaned[brace + 1 : end_brace]
        pos = end_brace + 1
        decls = _parse_declarations(body)
        if not decls:
            continue
        if not header:
            rules.append(_ParsedRule([], decls, order, is_bare=True))
            order += 1
            continue
        for raw_sel in header.split(","):
            chain = _parse_selector_chain(raw_sel)
            if chain:
                rules.append(_ParsedRule(chain, decls, order, is_bare=False))
                order += 1
    return tuple(rules)


@lru_cache(maxsize=512)
def _qt_class_hierarchy(cls: type) -> tuple[str, ...]:
    names: list[str] = []
    for base in cls.__mro__:
        n = base.__name__
        if n not in names:
            names.append(n)
    return tuple(names)


def _widget_class_names(widget: QWidget) -> tuple[str, ...]:
    py_names = _qt_class_hierarchy(type(widget))
    mo = widget.metaObject()
    if mo is None:
        return py_names
    qt_names = list(py_names)
    cur = mo
    while cur is not None:
        cname = cur.className()
        if cname and cname not in qt_names:
            qt_names.append(cname)
        cur = cur.superClass()
    return tuple(qt_names)


def _prop_matches(widget: QWidget, prop_name: str, expected: str | None) -> bool:
    val = widget.property(prop_name)
    if val is None:
        return False
    if expected is None:
        return bool(val)
    if isinstance(val, bool):
        return ("true" if val else "false") == expected.lower()
    return str(val) == expected


def _pseudo_matches(widget: QWidget, pseudo: str) -> bool:
    p = pseudo.lower()
    if p == "disabled":
        return not widget.isEnabled()
    if p == "enabled":
        return widget.isEnabled()
    if p == "checked":
        fn = getattr(widget, "isChecked", None)
        return bool(fn()) if callable(fn) else False
    if p == "unchecked":
        fn = getattr(widget, "isChecked", None)
        return (not bool(fn())) if callable(fn) else False
    if p == "flat":
        fn = getattr(widget, "isFlat", None)
        return bool(fn()) if callable(fn) else False
    if p == "read-only":
        fn = getattr(widget, "isReadOnly", None)
        return bool(fn()) if callable(fn) else False
    if p in ("horizontal", "vertical"):
        fn = getattr(widget, "orientation", None)
        if callable(fn):
            return (fn() == Qt.Horizontal) if p == "horizontal" else (fn() == Qt.Vertical)
        return False
    # Interactive transient states are NOT active in static visual audit rest state
    if p in ("hover", "pressed", "focus", "selected", "active", "open", "on", "off", "indeterminate"):
        return False
    if p.startswith("!"):
        return not _pseudo_matches(widget, p[1:])
    return False


def _match_simple_selector(widget: QWidget, sel: _SimpleSelector, *, subcontrol: str = "") -> bool:
    if sel.subcontrol != subcontrol:
        return False
    if sel.obj_id and widget.objectName() != sel.obj_id:
        return False
    if sel.type_name:
        cls_names = _widget_class_names(widget)
        if sel.exact_type:
            if type(widget).__name__ != sel.type_name and widget.metaObject().className() != sel.type_name:
                return False
        else:
            if sel.type_name not in cls_names:
                return False
    for prop_name, expected in sel.attrs:
        if not _prop_matches(widget, prop_name, expected):
            return False
    for pseudo in sel.pseudos:
        if not _pseudo_matches(widget, pseudo):
            return False
    return True


def _match_chain(
    widget: QWidget,
    ancestors: Sequence[QWidget],
    chain: Sequence[tuple[str, _SimpleSelector]],
    *,
    subcontrol: str = "",
) -> bool:
    if not chain:
        return True
    # Match target widget against last element of selector chain
    if not _match_simple_selector(widget, chain[-1][1], subcontrol=subcontrol):
        return False
    if len(chain) == 1:
        return True

    # Walk backwards through chain & ancestors (ancestors ordered root -> ... -> parent)
    anc_idx = len(ancestors) - 1
    for c_idx in range(len(chain) - 2, -1, -1):
        comb_to_child = chain[c_idx + 1][0]
        sel = chain[c_idx][1]
        if comb_to_child == ">":
            if anc_idx < 0 or not _match_simple_selector(ancestors[anc_idx], sel, subcontrol=""):
                return False
            anc_idx -= 1
        else:
            found = False
            while anc_idx >= 0:
                if _match_simple_selector(ancestors[anc_idx], sel, subcontrol=""):
                    found = True
                    anc_idx -= 1
                    break
                anc_idx -= 1
            if not found:
                return False
    return True


def _ancestor_chain(widget: QWidget) -> list[QWidget]:
    """Return [top_window, ..., parent, widget]."""
    chain: list[QWidget] = []
    cur: QWidget | None = widget
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.parentWidget()
    chain.reverse()
    return chain


def _resolve_widget_qss_decls(
    widget: QWidget,
    chain: Sequence[QWidget],
    *,
    subcontrol: str = "",
) -> dict[str, str]:
    """Resolve effective QSS color & background declarations matching ``widget``."""
    app = QApplication.instance()
    app_qss = app.styleSheet() if isinstance(app, QApplication) else ""

    sources: list[tuple[int, str, bool]] = []
    if app_qss:
        sources.append((0, app_qss, False))
    for depth, w in enumerate(chain, start=1):
        ws = w.styleSheet()
        if ws:
            sources.append((depth, ws, w is widget))

    ancestors = chain[:-1]
    best: dict[str, tuple[tuple[int, tuple[int, int, int], int], str]] = {}

    for src_rank, css, is_self in sources:
        for rule in _parse_stylesheet_cached(css):
            if rule.is_bare:
                if not is_self or subcontrol:
                    continue
                matched = True
            else:
                matched = _match_chain(widget, ancestors, rule.chain, subcontrol=subcontrol)
            if not matched:
                continue
            prio = (src_rank, rule.specificity, rule.order)
            for prop, val in rule.decls.items():
                prev = best.get(prop)
                if prev is None or prio >= prev[0]:
                    best[prop] = (prio, val)

    return {k: v for k, (_, v) in best.items()}


def _has_custom_paint_event(widget: QWidget) -> bool:
    for cls in type(widget).__mro__:
        if cls.__module__.startswith("PySide6."):
            break
        if "paintEvent" in cls.__dict__:
            return True
    return False


def _sample_widget_pixmap_bg(
    widget: QWidget,
    *,
    sub_rect: QRect | None = None,
    grab_cache: dict[int, QImage] | None = None,
    root: QWidget | None = None,
    target_widget: QWidget | None = None,
) -> QColor | None:
    """Sample dominant interior background color from rendered opaque composite pixmap."""
    sample_host = widget
    sample_rect = sub_rect

    # Prefer sampling from the opaque top-level window grab when target is on-screen,
    # because transparent widgets' standalone .grab() has alpha=0 background and only
    # opaque text glyphs.
    ref_widget = target_widget or widget
    if root is not None and root.isVisible() and ref_widget.isVisible() and not ref_widget.visibleRegion().isEmpty():
        try:
            tl = ref_widget.mapTo(root, ref_widget.rect().topLeft())
            mapped = QRect(tl, ref_widget.size())
            if root.rect().contains(mapped) and mapped.width() >= 6 and mapped.height() >= 6:
                sample_host = root
                sample_rect = mapped
        except (RuntimeError, TypeError, ValueError) as exc:
            _LOG.debug("mapTo(root) skipped for %s: %s", type(ref_widget).__name__, exc)

    if sample_host.width() < 6 or sample_host.height() < 6:
        return None
    wid = id(sample_host)
    img: QImage | None = grab_cache.get(wid) if grab_cache is not None else None
    if img is None:
        try:
            pm = sample_host.grab()
            if pm.isNull():
                return None
            img = pm.toImage().convertToFormat(QImage.Format.Format_ARGB32)
            if grab_cache is not None:
                grab_cache[wid] = img
        except (RuntimeError, ValueError) as exc:
            _LOG.debug("pixmap grab failed for %s: %s", type(sample_host).__name__, exc)
            return None

    w = img.width()
    h = img.height()
    if w < 6 or h < 6:
        return None

    dpr = float(img.devicePixelRatio() or 1.0)
    if sample_rect is not None and sample_rect.isValid():
        x0 = max(0, int(round(sample_rect.left() * dpr)))
        y0 = max(0, int(round(sample_rect.top() * dpr)))
        x1 = min(w, int(round((sample_rect.right() + 1) * dpr)))
        y1 = min(h, int(round((sample_rect.bottom() + 1) * dpr)))
        if (x1 - x0) < 4 or (y1 - y0) < 4:
            x0, y0, x1, y1 = 0, 0, w, h
    else:
        x0, y0, x1, y1 = 0, 0, w, h

    rw = x1 - x0
    rh = y1 - y0
    inset_x = min(3, max(1, rw // 10))
    inset_y = min(3, max(1, rh // 10))
    sx0, sx1 = x0 + inset_x, max(x0 + inset_x + 1, x1 - inset_x)
    sy0, sy1 = y0 + inset_y, max(y0 + inset_y + 1, y1 - inset_y)
    step_x = max(1, (sx1 - sx0) // 24)
    step_y = max(1, (sy1 - sy0) // 16)
    counts: Counter[tuple[int, int, int]] = Counter()
    total_samples = 0
    opaque_samples = 0
    for y in range(sy0, sy1, step_y):
        for x in range(sx0, sx1, step_x):
            total_samples += 1
            c = img.pixelColor(x, y)
            if c.alpha() >= 220:
                opaque_samples += 1
                counts[(c.red() & ~1, c.green() & ~1, c.blue() & ~1)] += 1
    if not counts or total_samples == 0:
        return None
    # Require >=65% opaque pixel coverage so transparent widgets never return glyph ink as bg
    if (opaque_samples / float(total_samples)) < 0.65:
        return None
    (r, g, b), _ = counts.most_common(1)[0]
    return QColor(r, g, b, 255)


def _custom_studio_widget_colors(widget: QWidget) -> tuple[QColor | None, QColor | None]:
    """Return exact (fg, bg) for known QPainter-drawn COZONE Studio widgets."""
    cls_name = type(widget).__name__
    if cls_name == "StatusBadge":
        try:
            from cozone.gui.studio.theme import studio_theme

            role = str(getattr(widget, "_role", "accent") or "accent")
            fg_map = {"ok": "ok", "warn": "warn", "err": "err", "accent": "accent", "muted": "muted"}
            bg_map = {"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg", "muted": "card2"}
            return (
                QColor(studio_theme.token(fg_map.get(role, "accent"))),
                QColor(studio_theme.token(bg_map.get(role, "accent_bg"))),
            )
        except (ImportError, KeyError, RuntimeError, ValueError) as exc:
            _LOG.debug("StatusBadge token lookup failed: %s", exc)
            return None, None
    if cls_name == "_HealthCell":
        try:
            from cozone.gui.studio.theme import studio_theme

            return None, QColor(studio_theme.token("card2"))
        except (ImportError, KeyError, RuntimeError, ValueError) as exc:
            _LOG.debug("_HealthCell token lookup failed: %s", exc)
            return None, None
    return None, None


def _extract_label_html_color(text: str) -> QColor | None:
    if "<" not in text:
        return None
    m = _HTML_COLOR_STYLE_RE.search(text)
    if not m:
        return None
    raw = m.group(1) or m.group(2) or ""
    return parse_qss_color(raw)


def _strip_html(text: str) -> str:
    if "<" not in text:
        return text.strip()
    return html.unescape(_HTML_TAG_RE.sub("", text)).strip()


def resolve_effective_background(
    widget: QWidget,
    *,
    subcontrol: str = "",
    grab_cache: dict[int, QImage] | None = None,
) -> QColor:
    """Resolve upward-composited opaque background color for ``widget``."""
    chain = _ancestor_chain(widget)
    root = chain[0]

    # Seed opaque backdrop from root window palette or active StudioTheme bg token
    backdrop = root.palette().color(QPalette.ColorRole.Window)
    if not backdrop.isValid() or backdrop.alpha() < 255:
        backdrop = QColor("#060608")
    else:
        backdrop = QColor(backdrop.red(), backdrop.green(), backdrop.blue(), 255)

    for idx, node in enumerate(chain):
        is_target = idx == len(chain) - 1
        sc = subcontrol if is_target else ""

        # Known custom-painted COZONE Studio widgets (e.g. StatusBadge) paint their own pill bg
        _, custom_bg = _custom_studio_widget_colors(node)
        if custom_bg is not None and custom_bg.isValid() and custom_bg.alpha() > 0:
            backdrop = composite_over(custom_bg, backdrop)
            continue

        decls = _resolve_widget_qss_decls(node, chain[: idx + 1], subcontrol=sc)
        bg_raw = decls.get("background-color") or decls.get("background")
        node_bg = parse_qss_color(bg_raw) if bg_raw is not None else None
        has_opaque_qss = node_bg is not None and node_bg.isValid() and node_bg.alpha() > 0

        # Custom QPainter panel/banner (e.g. _CinemaHeroBanner, GlobalCommandPalette) overrides
        # paintEvent directly and may draw its own surface regardless of inherited QWidget QSS.
        if (
            _has_custom_paint_event(node)
            and node.isVisible()
            and node.objectName() not in ("studioCard", "studioHeroCard", "studioSurfaceCard")
            and not isinstance(node, (QLabel, QPushButton, QToolButton, QLineEdit, QComboBox, QHeaderView))
        ):
            sub_rect: QRect | None = None
            if not is_target:
                try:
                    tl = widget.mapTo(node, widget.rect().topLeft())
                    sub_rect = QRect(tl, widget.size())
                except (RuntimeError, TypeError, ValueError) as exc:
                    _LOG.debug("custom paint mapTo failed for %s: %s", type(node).__name__, exc)
                    sub_rect = None
            sampled = _sample_widget_pixmap_bg(
                node,
                sub_rect=sub_rect,
                grab_cache=grab_cache,
                root=root,
                target_widget=widget,
            )
            if sampled is not None:
                backdrop = composite_over(sampled, backdrop)
                continue

        if not has_opaque_qss:
            if node.autoFillBackground():
                pcol = node.palette().color(node.backgroundRole())
                if pcol.isValid() and pcol.alpha() > 0:
                    node_bg = pcol
            elif is_target and isinstance(node, QPushButton) and node.isChecked():
                parent = node.parentWidget()
                if (
                    (parent is not None and type(parent).__name__ == "PillSegment")
                    or type(node).__name__ == "NavRailButton"
                ):
                    sampled = _sample_widget_pixmap_bg(
                        node,
                        grab_cache=grab_cache,
                        root=root,
                        target_widget=node,
                    )
                    if sampled is not None:
                        node_bg = sampled

        if node_bg is not None and node_bg.isValid() and node_bg.alpha() > 0:
            backdrop = composite_over(node_bg, backdrop)

    return backdrop


def resolve_effective_foreground(
    widget: QWidget,
    opaque_bg: QColor,
    *,
    subcontrol: str = "",
) -> QColor:
    """Resolve effective opaque foreground text color for ``widget``."""
    custom_fg, _ = _custom_studio_widget_colors(widget)
    if custom_fg is not None and custom_fg.isValid():
        return composite_over(custom_fg, opaque_bg)

    if isinstance(widget, QLabel):
        html_col = _extract_label_html_color(widget.text())
        if html_col is not None and html_col.isValid() and html_col.alpha() > 0:
            return composite_over(html_col, opaque_bg)

    chain = _ancestor_chain(widget)
    # Check widget's own matched QSS `color`, walking up ancestors for inherited QSS `color`
    for idx in range(len(chain) - 1, -1, -1):
        node = chain[idx]
        sc = subcontrol if idx == len(chain) - 1 else ""
        decls = _resolve_widget_qss_decls(node, chain[: idx + 1], subcontrol=sc)
        fg_raw = decls.get("color")
        if fg_raw is not None:
            col = parse_qss_color(fg_raw)
            if col is not None and col.isValid() and col.alpha() > 0:
                return composite_over(col, opaque_bg)

    # Fallback to widget palette role
    if isinstance(widget, (QPushButton, QToolButton)):
        role = QPalette.ColorRole.ButtonText
    elif isinstance(widget, (QLineEdit, QComboBox)):
        role = QPalette.ColorRole.Text
    else:
        role = QPalette.ColorRole.WindowText

    group = QPalette.ColorGroup.Active if widget.isEnabled() else QPalette.ColorGroup.Disabled
    pcol = widget.palette().color(group, role)
    if not pcol.isValid():
        pcol = widget.palette().color(role)
    return composite_over(pcol, opaque_bg)


# ---------------------------------------------------------------------------
# Widget Tree Audit Detectors (Contrast, Geometric Overlap, Vertical Clipping)
# ---------------------------------------------------------------------------
TEXT_WIDGET_TYPES = (QLabel, QPushButton, QToolButton, QLineEdit, QComboBox, QHeaderView)

_INTENTIONAL_OVERLAP_CONTAINER_TYPES = (
    QStackedWidget,
    QTabWidget,
    QSplitter,
    QAbstractScrollArea,
    QMainWindow,
    QComboBox,
)

_OVERLAY_CLASS_TOKENS = (
    "overlay",
    "toast",
    "scrim",
    "veil",
    "drawer",
    "popover",
    "backdrop",
    "watermark",
    "splash",
    "floating",
    "minipill",
    "minifloating",
    "commandpalette",
    "quickhelp",
    "clipboardbar",
    "mininowplaying",
)

_OVERLAY_NAME_TOKENS = (
    "overlay",
    "toast",
    "scrim",
    "veil",
    "drawer",
    "popover",
    "backdrop",
    "minipill",
    "miniplayer",
    "dropoverlay",
    "commandpalette",
    "quickhelp",
    "floatingdock",
    "bulkbar",
    "dirtybar",
)


def _is_effectively_visible(widget: QWidget) -> bool:
    if not widget.isVisible():
        return False
    if widget.width() <= 0 or widget.height() <= 0:
        return False
    cur: QWidget | None = widget
    while cur is not None:
        eff = cur.graphicsEffect()
        if isinstance(eff, QGraphicsOpacityEffect) and eff.opacity() <= 0.01:
            return False
        cur = cur.parentWidget()
    return True


def _is_intentional_overlay_widget(widget: QWidget) -> bool:
    if isinstance(widget, (QScrollBar, QSizeGrip, QHeaderView, QMenu)):
        return True
    obj_name = widget.objectName()
    if obj_name.startswith("qt_"):
        return True
    if bool(widget.property("overlay")) or bool(widget.property("ignore_overlap")):
        return True
    cls_low = type(widget).__name__.lower()
    if any(tok in cls_low for tok in _OVERLAY_CLASS_TOKENS):
        return True
    name_low = obj_name.lower()
    if any(tok in name_low for tok in _OVERLAY_NAME_TOKENS):
        return True
    if widget.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents):
        # Decorative translucent hover/shimmer/rim helpers laid over cards
        if not isinstance(widget, TEXT_WIDGET_TYPES):
            return True
    return False


def _widget_readable_text(widget: QWidget) -> str:
    if isinstance(widget, QLabel):
        return _strip_html(widget.text())
    if isinstance(widget, (QPushButton, QToolButton)):
        return widget.text().strip()
    if isinstance(widget, QLineEdit):
        return (widget.text() or widget.placeholderText()).strip()
    if isinstance(widget, QComboBox):
        cur = widget.currentText().strip()
        if cur:
            return cur
        if widget.count() > 0:
            return widget.itemText(0).strip()
        return ""
    if isinstance(widget, QHeaderView):
        model = widget.model()
        if model is None:
            return ""
        labels: list[str] = []
        for idx in range(widget.count()):
            if widget.isSectionHidden(idx) or widget.sectionSize(idx) <= 0:
                continue
            data = model.headerData(idx, widget.orientation(), Qt.ItemDataRole.DisplayRole)
            s = str(data or "").strip()
            if s:
                labels.append(s)
        return " | ".join(labels[:6])
    return ""


def _widget_font_pt(widget: QWidget) -> tuple[float, bool]:
    f = widget.font()
    pt = float(f.pointSizeF())
    if pt <= 0.0:
        px = f.pixelSize()
        pt = (float(px) * 72.0 / 96.0) if px > 0 else 9.5
    is_bold = int(f.weight()) >= int(QFont.Weight.Bold)
    return pt, is_bold


def _widget_object_label(widget: QWidget) -> str:
    name = widget.objectName().strip()
    if name:
        return name
    parent = widget.parentWidget()
    p_name = parent.objectName().strip() if parent is not None else ""
    return f"<{type(widget).__name__}@{p_name or 'unnamed'}>"


def _walk_visible_widgets(root: QWidget) -> list[QWidget]:
    out: list[QWidget] = []
    stack: list[QWidget] = [root]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        cid = id(cur)
        if cid in seen:
            continue
        seen.add(cid)
        if not _is_effectively_visible(cur):
            continue
        out.append(cur)
        children = [c for c in cur.children() if isinstance(c, QWidget)]
        for child in reversed(children):
            stack.append(child)
    return out


def _nearest_scroll_viewport(widget: QWidget) -> tuple[QAbstractScrollArea, QWidget] | None:
    """Return the nearest enclosing ``(QAbstractScrollArea, viewport)`` containing ``widget``."""
    cur = widget.parentWidget()
    while cur is not None:
        parent = cur.parentWidget()
        if isinstance(parent, QAbstractScrollArea):
            vp = parent.viewport()
            if vp is not None and cur is vp:
                return parent, vp
        cur = parent
    return None


def audit_left_edge_clipping(
    root: QWidget,
    *,
    page: str,
    theme: str,
    theme_mode: str,
    size_label: str,
    dpi_scale: float,
    visible_widgets: Sequence[QWidget] | None = None,
) -> list[dict[str, Any]]:
    """Verify visible QLabel controls inside scroll viewports have ``mapTo(viewport, QPoint(0, 0)).x() >= 0``."""
    widgets = list(visible_widgets) if visible_widgets is not None else _walk_visible_widgets(root)
    violations: list[dict[str, Any]] = []
    for w in widgets:
        if not isinstance(w, QLabel):
            continue
        if not _is_effectively_visible(w):
            continue
        text = _widget_readable_text(w)
        if not text:
            continue
        scroll_pair = _nearest_scroll_viewport(w)
        if scroll_pair is None:
            continue
        scroll_area, viewport = scroll_pair
        hbar = scroll_area.horizontalScrollBar()
        if hbar is not None and hbar.value() > 0:
            continue
        try:
            pos = w.mapTo(viewport, QPoint(0, 0))
        except (RuntimeError, TypeError, ValueError) as exc:
            _LOG.debug("left-edge mapTo skipped for %s: %s", type(w).__name__, exc)
            continue
        if int(pos.x()) < 0:
            violations.append(
                {
                    "kind": "left_edge_clip",
                    "page": page,
                    "theme": theme,
                    "theme_mode": theme_mode,
                    "size": size_label,
                    "dpi_scale": float(dpi_scale),
                    "widget_class": type(w).__name__,
                    "objectName": _widget_object_label(w),
                    "viewport_objectName": _widget_object_label(scroll_area),
                    "text": text[:80],
                    "viewport_x": int(pos.x()),
                    "viewport_y": int(pos.y()),
                    "width": int(w.width()),
                    "height": int(w.height()),
                }
            )
    return violations


def check_omnibar_workspace_dedup(win: QWidget) -> dict[str, Any]:
    """Verify ``omnibar.workspace_btn.isHidden() is True`` whenever ``nav_rail.isVisible() is True``."""
    omnibar = getattr(win, "omnibar", None)
    nav_rail = getattr(win, "nav_rail", None)
    ws_btn = getattr(omnibar, "workspace_btn", None) if omnibar is not None else None
    nav_visible = bool(nav_rail is not None and nav_rail.isVisible())
    ws_hidden = bool(ws_btn is None or ws_btn.isHidden())
    if omnibar is None or nav_rail is None or ws_btn is None:
        return {
            "checked": False,
            "ok": True,
            "nav_rail_visible": nav_visible,
            "workspace_btn_hidden": ws_hidden,
        }
    return {
        "checked": True,
        "ok": bool((not nav_visible) or ws_hidden),
        "nav_rail_visible": nav_visible,
        "workspace_btn_hidden": ws_hidden,
    }


def check_library_stats_badge_clipping(
    win: QWidget,
    *,
    theme: str = "obsidian",
    theme_mode: str = "hot_switch",
    size_label: str = "1260x830",
    dpi_scale: float = 1.0,
) -> dict[str, Any]:
    """Verify ``page_library.stats_badge`` has zero horizontal right-edge text clipping."""
    page_lib = getattr(win, "page_library", None) or getattr(win, "_page_library", None)
    if page_lib is None and hasattr(win, "stats_badge"):
        page_lib = win
    badge = getattr(page_lib, "stats_badge", None) if page_lib is not None else None
    if not isinstance(badge, QWidget) or not _is_effectively_visible(badge):
        return {
            "kind": "library_stats_badge_clip",
            "checked": False,
            "ok": True,
            "clipped": False,
            "page": "library",
            "theme": theme,
            "theme_mode": theme_mode,
            "size": size_label,
            "dpi_scale": float(dpi_scale),
            "right_clip_px": 0,
        }

    text = _widget_readable_text(badge)
    fm = badge.fontMetrics()
    fmf = QFontMetricsF(badge.font())
    text_w = max(
        int(math.ceil(fmf.horizontalAdvance(text))),
        int(fm.horizontalAdvance(text)),
        int(fm.boundingRect(text).width()),
    ) if text else 0
    contents_w = int(badge.contentsRect().width())
    widget_w = int(badge.width())
    hint_w = int(badge.sizeHint().width())

    # Internal horizontal clipping: widget interior cannot fit rendered text width
    internal_clip_px = max(0, text_w - contents_w, text_w - widget_w)

    # Enclosing container right-edge clipping: badge right edge pushed past parent/header/page/window
    parent_overflow_px = 0
    containers: list[QWidget] = []
    for cand in (
        getattr(page_lib, "page_header", None),
        badge.parentWidget(),
        page_lib if isinstance(page_lib, QWidget) else None,
        win if isinstance(win, QWidget) else None,
    ):
        if isinstance(cand, QWidget) and cand is not badge and cand.isVisible() and cand not in containers:
            containers.append(cand)
    for anc in containers:
        if not anc.isAncestorOf(badge):
            continue
        try:
            right_pt = badge.mapTo(anc, QPoint(max(0, widget_w - 1), 0))
            overflow = int(right_pt.x()) - int(anc.rect().right())
            if overflow > parent_overflow_px:
                parent_overflow_px = overflow
        except (RuntimeError, TypeError, ValueError) as exc:
            _LOG.debug("stats_badge mapTo(%s) skipped: %s", type(anc).__name__, exc)

    # Right-side sibling overlap clipping inside the badge's immediate parent container
    sibling_overlap_px = 0
    parent_box = badge.parentWidget()
    if parent_box is not None:
        b_rect = badge.geometry()
        for child in parent_box.children():
            if child is badge or not isinstance(child, QWidget):
                continue
            if not _is_effectively_visible(child) or _is_intentional_overlay_widget(child):
                continue
            inter = b_rect.intersected(child.geometry())
            if inter.width() >= 2 and inter.height() >= 2:
                sibling_overlap_px = max(sibling_overlap_px, int(inter.width()))

    right_clip_px = max(internal_clip_px, parent_overflow_px, sibling_overlap_px)
    clipped = bool(right_clip_px > 0)
    return {
        "kind": "library_stats_badge_clip",
        "checked": True,
        "ok": not clipped,
        "clipped": clipped,
        "page": "library",
        "theme": theme,
        "theme_mode": theme_mode,
        "size": size_label,
        "dpi_scale": float(dpi_scale),
        "widget_class": type(badge).__name__,
        "objectName": _widget_object_label(badge),
        "text": text[:120],
        "text_width_px": text_w,
        "contents_width_px": contents_w,
        "widget_width_px": widget_w,
        "size_hint_width_px": hint_w,
        "internal_clip_px": internal_clip_px,
        "parent_overflow_px": parent_overflow_px,
        "sibling_overlap_px": sibling_overlap_px,
        "right_clip_px": right_clip_px,
    }


def check_omnibar_cmd_btn_compact_restore(
    win: QWidget,
    app: QApplication | None = None,
    *,
    theme: str = "obsidian",
    theme_mode: str = "hot_switch",
    size_label: str = "1260x830",
    dpi_scale: float = 1.0,
) -> dict[str, Any]:
    """Verify ``OmniBar.cmd_btn`` (Ctrl+K) becomes visible after ``set_compact(True)`` -> ``set_compact(False)``."""
    omnibar = getattr(win, "omnibar", None)
    if omnibar is None and hasattr(win, "cmd_btn") and hasattr(win, "set_compact"):
        omnibar = win
    cmd_btn = getattr(omnibar, "cmd_btn", None) if omnibar is not None else None
    set_compact = getattr(omnibar, "set_compact", None) if omnibar is not None else None
    if not isinstance(omnibar, QWidget) or not isinstance(cmd_btn, QWidget) or not callable(set_compact):
        return {
            "kind": "omnibar_cmd_btn_restore",
            "checked": False,
            "ok": True,
            "theme": theme,
            "theme_mode": theme_mode,
            "size": size_label,
            "dpi_scale": float(dpi_scale),
            "hidden_in_compact": False,
            "visible_after_restore": True,
            "is_hidden_after_restore": False,
        }

    qapp = app or QApplication.instance()
    prev_compact = bool(getattr(omnibar, "_compact", False))
    prev_cmd_hidden = bool(cmd_btn.isHidden())
    try:
        set_compact(True)
        if isinstance(qapp, QApplication):
            _flush_events(qapp, 3)
        hidden_in_compact = bool(cmd_btn.isHidden())

        set_compact(False)
        if isinstance(qapp, QApplication):
            _flush_events(qapp, 3)
        is_hidden_after_restore = bool(cmd_btn.isHidden())
        visible_after_restore = (
            bool(cmd_btn.isVisible()) if omnibar.isVisible() else (not is_hidden_after_restore)
        )
        ok = bool((not is_hidden_after_restore) and visible_after_restore)
        cmd_text = _widget_readable_text(cmd_btn)
    finally:
        try:
            set_compact(prev_compact)
            if bool(cmd_btn.isHidden()) != prev_cmd_hidden:
                cmd_btn.setVisible(not prev_cmd_hidden)
            if isinstance(qapp, QApplication):
                _flush_events(qapp, 2)
        except (RuntimeError, TypeError, AttributeError) as exc:
            _LOG.debug("OmniBar compact restore cleanup skipped: %s", exc)

    return {
        "kind": "omnibar_cmd_btn_restore",
        "checked": True,
        "ok": ok,
        "theme": theme,
        "theme_mode": theme_mode,
        "size": size_label,
        "dpi_scale": float(dpi_scale),
        "widget_class": type(cmd_btn).__name__,
        "objectName": _widget_object_label(cmd_btn),
        "cmd_btn_text": cmd_text,
        "hidden_in_compact": hidden_in_compact,
        "visible_after_restore": visible_after_restore,
        "is_hidden_after_restore": is_hidden_after_restore,
    }


SLIDER_AUDIT_PAGES: tuple[str, ...] = (
    "live",
    "library",
    "cinema",
    "music",
    "ebook_reader_reflow",
    "ebook_reader_pdf",
    "capture",
    "transfers",
    "control",
)

_LIVE_DUPLICATE_PLAY_STOP_TEXTS: frozenset[str] = frozenset(
    {
        "播放",
        "停止",
        "暂停",
        "立即播放",
        "停止播放",
        "播放 / 暂停",
        "播放/暂停",
        "play",
        "stop",
    }
)


def _probe_single_horizontal_slider_click_jump(
    slider: QSlider,
    app: QApplication | None,
    *,
    page: str,
    theme: str,
    theme_mode: str,
    size_label: str,
    dpi_scale: float,
    target_ratio: float = 0.70,
    tolerance_ratio: float = 0.15,
) -> dict[str, Any] | None:
    """Synthesize a left-button click at ``target_ratio`` of groove width and verify jump accuracy."""
    if slider.orientation() != Qt.Orientation.Horizontal:
        return None
    if not _is_effectively_visible(slider) or not slider.isEnabled():
        return None
    lo = int(slider.minimum())
    hi = int(slider.maximum())
    span = hi - lo
    if span <= 0 or slider.width() < 12 or slider.height() < 4:
        return None

    qapp = app or QApplication.instance()
    ratio = max(0.05, min(0.95, float(target_ratio)))
    tol_ratio = max(0.01, float(tolerance_ratio))

    opt = QStyleOptionSlider()
    slider.initStyleOption(opt)
    groove = slider.style().subControlRect(
        QStyle.ComplexControl.CC_Slider,
        opt,
        QStyle.SubControl.SC_SliderGroove,
        slider,
    )
    if groove.isValid() and groove.width() >= 6:
        click_x = float(groove.x()) + float(max(1, groove.width() - 1)) * ratio
        click_y = float(groove.center().y())
    else:
        click_x = float(max(1, slider.width() - 1)) * ratio
        click_y = float(slider.height()) / 2.0

    expected_ratio = (1.0 - ratio) if opt.upsideDown else ratio
    expected_val = float(lo) + float(span) * expected_ratio
    start_val = hi if expected_ratio < 0.5 else lo

    prev_val = int(slider.value())
    prev_blocked = bool(slider.signalsBlocked())
    after_val = prev_val
    try:
        slider.blockSignals(True)
        slider.setValue(start_val)
        slider.blockSignals(prev_blocked)
        if isinstance(qapp, QApplication):
            _flush_events(qapp, 2)

        local_pt = QPointF(click_x, click_y)
        global_pt = QPointF(slider.mapToGlobal(QPoint(int(round(click_x)), int(round(click_y)))))
        press_ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            local_pt,
            local_pt,
            global_pt,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        release_ev = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            local_pt,
            local_pt,
            global_pt,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QCoreApplication.sendEvent(slider, press_ev)
        if isinstance(qapp, QApplication):
            _flush_events(qapp, 2)
        after_press_val = int(slider.value())
        QCoreApplication.sendEvent(slider, release_ev)
        if isinstance(qapp, QApplication):
            _flush_events(qapp, 2)
        after_val = int(slider.value())
        if after_val == start_val and after_press_val != start_val:
            after_val = after_press_val
    finally:
        try:
            slider.setSliderDown(False)
            slider.blockSignals(prev_blocked)
            slider.setValue(prev_val)
            QToolTip.hideText()
            if isinstance(qapp, QApplication):
                _flush_events(qapp, 2)
        except (RuntimeError, TypeError, AttributeError) as exc:
            _LOG.debug("Slider click-jump restore skipped for %s: %s", type(slider).__name__, exc)

    delta_val = abs(float(after_val) - expected_val)
    error_ratio = delta_val / float(span)
    tolerance_val = max(1.0, float(span) * tol_ratio)
    ok = bool(delta_val <= tolerance_val)
    actual_ratio = (float(after_val) - float(lo)) / float(span)
    return {
        "kind": "slider_click_jump",
        "ok": ok,
        "page": page or "widget",
        "theme": theme,
        "theme_mode": theme_mode,
        "size": size_label,
        "dpi_scale": float(dpi_scale),
        "widget_class": type(slider).__name__,
        "objectName": _widget_object_label(slider),
        "raw_objectName": slider.objectName().strip(),
        "minimum": lo,
        "maximum": hi,
        "span": span,
        "page_step": int(slider.pageStep()),
        "start_value": start_val,
        "after_value": after_val,
        "expected_value": round(expected_val, 2),
        "target_ratio": round(ratio, 3),
        "actual_ratio": round(actual_ratio, 4),
        "error_ratio": round(error_ratio, 4),
        "tolerance_ratio": round(tol_ratio, 3),
        "click_x": round(click_x, 2),
        "slider_width": int(slider.width()),
        "groove_width": int(groove.width()) if groove.isValid() else 0,
    }


def check_horizontal_sliders_click_to_jump(
    window: QWidget,
    app: QApplication | None = None,
    *,
    page: str = "",
    theme: str = "obsidian",
    theme_mode: str = "hot_switch",
    size_label: str = "1260x830",
    dpi_scale: float = 1.0,
    target_ratio: float = 0.70,
    tolerance_ratio: float = 0.15,
    pages: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Walk visible horizontal QSlider widgets across Studio pages and verify 70% click-to-jump."""
    qapp = app or QApplication.instance()
    samples: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    seen_slider_keys: set[tuple[str, int]] = set()
    pages_checked: list[str] = []

    def _inspect_root(root_w: QWidget, pg_label: str) -> None:
        if pg_label and pg_label not in pages_checked:
            pages_checked.append(pg_label)
        for w in _walk_visible_widgets(root_w):
            if not isinstance(w, QSlider):
                continue
            dedup_id = (pg_label, id(w))
            if dedup_id in seen_slider_keys:
                continue
            seen_slider_keys.add(dedup_id)
            sample = _probe_single_horizontal_slider_click_jump(
                w,
                qapp if isinstance(qapp, QApplication) else None,
                page=pg_label,
                theme=theme,
                theme_mode=theme_mode,
                size_label=size_label,
                dpi_scale=dpi_scale,
                target_ratio=target_ratio,
                tolerance_ratio=tolerance_ratio,
            )
            if sample is None:
                continue
            samples.append(sample)
            if not sample["ok"]:
                violations.append(sample)

    can_navigate = callable(getattr(window, "switch_page", None))
    if page:
        _inspect_root(window, page)
    elif can_navigate:
        target_pages = tuple(pages) if pages is not None else SLIDER_AUDIT_PAGES
        prev_page = getattr(window, "_current_page", None)
        try:
            for pg_key in target_pages:
                if isinstance(qapp, QApplication):
                    target_root = _navigate_to_page(window, qapp, pg_key)
                else:
                    window.switch_page(pg_key)
                    target_root = window
                _inspect_root(target_root, pg_key)
        finally:
            if isinstance(prev_page, str) and prev_page:
                try:
                    window.switch_page(prev_page)
                    _quiesce_page_timers(window)
                    if isinstance(qapp, QApplication):
                        _flush_events(qapp, 3)
                except (RuntimeError, AttributeError, ValueError) as exc:
                    _LOG.debug("Slider click-jump page restore skipped: %s", exc)
    else:
        _inspect_root(window, page or _widget_object_label(window))

    return {
        "kind": "slider_click_jump",
        "checked": len(samples) > 0,
        "ok": len(violations) == 0,
        "checked_sliders": len(samples),
        "violation_count": len(violations),
        "page": page or (",".join(pages_checked) if pages_checked else "widget"),
        "pages_checked": pages_checked,
        "theme": theme,
        "theme_mode": theme_mode,
        "size": size_label,
        "dpi_scale": float(dpi_scale),
        "target_ratio": float(target_ratio),
        "tolerance_ratio": float(tolerance_ratio),
        "samples": samples,
        "violations": violations,
    }


def check_live_left_bottom_no_duplicate_play_stop(
    window: QWidget,
    app: QApplication | None = None,
    *,
    theme: str = "obsidian",
    theme_mode: str = "hot_switch",
    size_label: str = "1260x830",
    dpi_scale: float = 1.0,
) -> dict[str, Any]:
    """Verify LiveHubPage left channel-list bottom bar has no duplicate primary Play/Stop buttons."""
    qapp = app or QApplication.instance()
    can_navigate = callable(getattr(window, "switch_page", None))
    prev_page: str | None = None
    navigated = False

    def _resolve_live_page(host: QWidget) -> QWidget | None:
        pl = getattr(host, "page_live", None) or getattr(host, "_page_live", None)
        if isinstance(pl, QWidget):
            return pl
        if (
            hasattr(host, "_directory")
            or hasattr(host, "channel_list")
            or hasattr(host, "stage_ctrl_bar")
            or (hasattr(host, "play_btn") and hasattr(host, "stop_btn"))
        ):
            return host
        return None

    live_page = _resolve_live_page(window)
    try:
        if (live_page is None or not _is_effectively_visible(live_page)) and can_navigate:
            prev_page = getattr(window, "_current_page", None)
            if isinstance(qapp, QApplication):
                _navigate_to_page(window, qapp, "live")
            else:
                window.switch_page("live")
            navigated = True
            live_page = _resolve_live_page(window)

        if not isinstance(live_page, QWidget) or not _is_effectively_visible(live_page):
            return {
                "kind": "live_left_bottom_duplicate_play_stop",
                "checked": False,
                "ok": True,
                "page": "live",
                "theme": theme,
                "theme_mode": theme_mode,
                "size": size_label,
                "dpi_scale": float(dpi_scale),
                "right_stage_ctrl_bar_visible": False,
                "duplicate_buttons_count": 0,
                "duplicate_buttons": [],
                "violations": [],
            }

        stage_ctrl_bar = getattr(live_page, "stage_ctrl_bar", None)
        stage_play_btn = getattr(live_page, "stage_play_btn", None)
        right_stage_bar_visible = bool(
            (isinstance(stage_ctrl_bar, QWidget) and _is_effectively_visible(stage_ctrl_bar))
            or (isinstance(stage_play_btn, QWidget) and _is_effectively_visible(stage_play_btn))
        )

        side_stack = getattr(live_page, "_side_stack", None)
        prev_side_idx: int | None = None
        if isinstance(side_stack, QStackedWidget) and side_stack.count() > 0 and side_stack.currentIndex() != 0:
            prev_side_idx = side_stack.currentIndex()
            side_stack.setCurrentIndex(0)
            if isinstance(qapp, QApplication):
                _flush_events(qapp, 2)

        try:
            left_root: QWidget | None = None
            for cand in (
                getattr(live_page, "_directory", None),
                getattr(live_page, "left_panel", None),
                side_stack,
                live_page,
            ):
                if isinstance(cand, QWidget) and _is_effectively_visible(cand):
                    left_root = cand
                    break
            assert left_root is not None

            legacy_play_btn = getattr(live_page, "play_btn", None)
            legacy_stop_btn = getattr(live_page, "stop_btn", None)

            duplicates: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            for w in _walk_visible_widgets(left_root):
                if not isinstance(w, QAbstractButton):
                    continue
                if id(w) in seen_ids:
                    continue
                if isinstance(stage_ctrl_bar, QWidget) and (w is stage_ctrl_bar or stage_ctrl_bar.isAncestorOf(w)):
                    continue
                if w is stage_play_btn:
                    continue

                raw_text = _widget_readable_text(w).strip()
                cleaned_text = raw_text.lstrip("\u25b6\u25b8\u25a0\u23f9\u25ba\u25cf\u2022 ").strip()
                norm_text = cleaned_text.lower()
                attr_match = ""
                if isinstance(legacy_play_btn, QWidget) and w is legacy_play_btn:
                    attr_match = "play_btn"
                elif isinstance(legacy_stop_btn, QWidget) and w is legacy_stop_btn:
                    attr_match = "stop_btn"

                text_match = (cleaned_text in _LIVE_DUPLICATE_PLAY_STOP_TEXTS) or (
                    norm_text in _LIVE_DUPLICATE_PLAY_STOP_TEXTS
                )
                if not (attr_match or text_match):
                    continue

                seen_ids.add(id(w))
                try:
                    rel_y = int(w.mapTo(left_root, QPoint(0, 0)).y())
                except (RuntimeError, TypeError, ValueError) as exc:
                    _LOG.debug("Live left-column mapTo skipped: %s", exc)
                    rel_y = 0
                duplicates.append(
                    {
                        "kind": "live_left_bottom_duplicate_play_stop",
                        "page": "live",
                        "theme": theme,
                        "theme_mode": theme_mode,
                        "size": size_label,
                        "dpi_scale": float(dpi_scale),
                        "widget_class": type(w).__name__,
                        "objectName": _widget_object_label(w),
                        "attr_name": attr_match,
                        "text": raw_text[:60],
                        "tier": str(w.property("tier") or ""),
                        "y_in_left_column": rel_y,
                        "left_column_height": int(left_root.height()),
                        "in_bottom_half": bool(rel_y >= left_root.height() * 0.5),
                        "right_stage_ctrl_bar_visible": right_stage_bar_visible,
                    }
                )
        finally:
            if prev_side_idx is not None and isinstance(side_stack, QStackedWidget):
                try:
                    side_stack.setCurrentIndex(prev_side_idx)
                    if isinstance(qapp, QApplication):
                        _flush_events(qapp, 2)
                except (RuntimeError, ValueError) as exc:
                    _LOG.debug("Live side stack restore skipped: %s", exc)
    finally:
        if navigated and isinstance(prev_page, str) and prev_page:
            try:
                window.switch_page(prev_page)
                _quiesce_page_timers(window)
                if isinstance(qapp, QApplication):
                    _flush_events(qapp, 3)
            except (RuntimeError, AttributeError, ValueError) as exc:
                _LOG.debug("Live dedup page restore skipped: %s", exc)

    return {
        "kind": "live_left_bottom_duplicate_play_stop",
        "checked": True,
        "ok": len(duplicates) == 0,
        "page": "live",
        "theme": theme,
        "theme_mode": theme_mode,
        "size": size_label,
        "dpi_scale": float(dpi_scale),
        "right_stage_ctrl_bar_visible": right_stage_bar_visible,
        "duplicate_buttons_count": len(duplicates),
        "duplicate_buttons": duplicates,
        "violations": list(duplicates),
    }


def tooltip_max_height_for_dpi(dpi_scale: float) -> int:
    """Compact single-line QToolTip height budget (<=48px @ 100% DPI, <=68px @ 150% DPI)."""
    scale = max(1.0, float(dpi_scale))
    if scale <= 1.01:
        return 48
    if abs(scale - 1.5) <= 0.02:
        return 68
    return int(round(48.0 * scale))


def _find_active_tooltip_widget(app: QApplication) -> QWidget | None:
    for tw in app.topLevelWidgets():
        if tw.objectName() == "qtooltip_label":
            return tw
        mo = tw.metaObject()
        if mo is not None and mo.className() == "QTipLabel":
            return tw
    return None


def check_tooltip_size(
    anchor: QWidget,
    app: QApplication | None = None,
    *,
    sample_text: str = "选择片源站",
    dpi_scale: float | None = None,
) -> dict[str, Any]:
    """Render a compact single-line QToolTip and assert its height stays within the DPI budget."""
    qapp = app or QApplication.instance()
    if not isinstance(qapp, QApplication):
        return {
            "checked": False,
            "ok": True,
            "dpi_scale": float(dpi_scale or 1.0),
            "max_height_px": tooltip_max_height_for_dpi(float(dpi_scale or 1.0)),
            "logical_height_px": 0,
            "physical_height_px": 0,
            "measured_height_px": 0,
        }
    try:
        QToolTip.hideText()
        _flush_events(qapp, 2)
        pos = anchor.mapToGlobal(QPoint(24, 24))
        # Reset cached QTipLabel layout before measuring sample_text under current QSS
        QToolTip.showText(pos, " ", anchor)
        _flush_events(qapp, 2)
        QToolTip.showText(pos, sample_text, anchor)
        _flush_events(qapp, 4)
        tip = _find_active_tooltip_widget(qapp)
        if tip is None:
            eff_scale = float(dpi_scale if dpi_scale is not None else (anchor.devicePixelRatioF() or 1.0))
            return {
                "checked": False,
                "ok": True,
                "dpi_scale": round(eff_scale, 3),
                "max_height_px": tooltip_max_height_for_dpi(eff_scale),
                "logical_height_px": 0,
                "physical_height_px": 0,
                "measured_height_px": 0,
                "sample_text": sample_text,
            }
        actual_dpr = float(tip.devicePixelRatioF() or anchor.devicePixelRatioF() or 1.0)
        eff_scale = max(float(dpi_scale), actual_dpr) if dpi_scale is not None else actual_dpr
        hint_h = int(tip.sizeHint().height())
        cur_h = int(tip.height())
        logical_h = cur_h if cur_h > 0 else hint_h
        physical_h = int(round(logical_h * eff_scale))
        measured_h = logical_h
        max_h = tooltip_max_height_for_dpi(eff_scale)
        return {
            "checked": True,
            "ok": bool(measured_h <= max_h),
            "dpi_scale": round(eff_scale, 3),
            "actual_dpr": round(actual_dpr, 3),
            "logical_height_px": logical_h,
            "size_hint_height_px": hint_h,
            "physical_height_px": physical_h,
            "measured_height_px": measured_h,
            "max_height_px": max_h,
            "width_px": int(tip.width()),
            "sample_text": sample_text,
        }
    finally:
        QToolTip.hideText()
        _flush_events(qapp, 2)


WORKSPACE_SWITCH_SEQUENCE: tuple[str, ...] = ("cinema", "live", "music", "grab", "ebook", "cinema")


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * max(0.0, min(100.0, float(pct))) / 100.0
    lo = int(rank)
    hi = min(len(ordered) - 1, lo + 1)
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def measure_workspace_switch_latency(
    win: Any,
    app: QApplication,
    *,
    sequence: Sequence[str] = WORKSPACE_SWITCH_SEQUENCE,
    rounds: int = 3,
    spy: UnauthorizedPopupSpy | None = None,
) -> dict[str, Any]:
    """Measure warm round-trip switch latency across ``cinema -> live -> music -> grab -> ebook -> cinema``."""
    seq = tuple(str(ws).strip().lower() for ws in sequence if str(ws).strip())
    if len(seq) < 2 or not hasattr(win, "switch_workspace"):
        return {
            "measured": False,
            "sequence": list(seq),
            "rounds": 0,
            "sample_count": 0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "min_ms": 0.0,
            "max_ms": 0.0,
            "mean_ms": 0.0,
            "samples_ms": [],
            "transitions": [],
        }

    # Warm-up pass hydrates lazy workspace pages before timing steady-state switches
    for ws in seq:
        if spy is not None:
            spy.set_context(view=f"workspace_warmup:{ws}")
        win.switch_workspace(ws)
        _quiesce_page_timers(win)
        _flush_events(app, 3)

    samples_ms: list[float] = []
    transitions: list[dict[str, Any]] = []
    n_rounds = max(1, int(rounds))
    for _ in range(n_rounds):
        for idx in range(1, len(seq)):
            src_ws = seq[idx - 1]
            dst_ws = seq[idx]
            if spy is not None:
                spy.set_context(view=f"workspace_switch:{src_ws}->{dst_ws}")
            t0 = time.perf_counter()
            win.switch_workspace(dst_ws)
            _quiesce_page_timers(win)
            app.processEvents()
            dt_ms = (time.perf_counter() - t0) * 1000.0
            samples_ms.append(dt_ms)
            transitions.append({"from": src_ws, "to": dst_ws, "ms": round(dt_ms, 2)})

    return {
        "measured": True,
        "sequence": list(seq),
        "rounds": n_rounds,
        "sample_count": len(samples_ms),
        "p50_ms": round(_percentile(samples_ms, 50.0), 2),
        "p95_ms": round(_percentile(samples_ms, 95.0), 2),
        "min_ms": round(min(samples_ms), 2) if samples_ms else 0.0,
        "max_ms": round(max(samples_ms), 2) if samples_ms else 0.0,
        "mean_ms": round(sum(samples_ms) / len(samples_ms), 2) if samples_ms else 0.0,
        "samples_ms": [round(v, 2) for v in samples_ms],
        "transitions": transitions,
    }


_STRICT_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{8}\b")
_QSS_TEXT_LEAK_RE = re.compile(r"(?:color|background(?:-color)?)\s*:\s*#[0-9a-fA-F]{3,8}\b", re.IGNORECASE)
# Always-dark cinematic poster backdrop overlays that intentionally paint a dark scrim in all themes.
_DARK_MEDIA_BACKDROP_NAMES: frozenset[str] = frozenset({"cozoneHeroBanner"})


def _is_hex_leak_exempt(widget: QWidget) -> bool:
    cur: QWidget | None = widget
    while cur is not None:
        if bool(cur.property("ignore_hex_leak")):
            return True
        if cur.objectName() in _DARK_MEDIA_BACKDROP_NAMES:
            return True
        cur = cur.parentWidget()
    return False


@lru_cache(maxsize=8)
def _cross_theme_forbidden_hexes(active_theme: str) -> frozenset[str]:
    """Return opposite-theme exclusive palette hex literals for dual-theme hex-leak auditing."""
    theme_key = str(active_theme or "").strip().lower()
    if theme_key not in ALL_THEMES:
        return frozenset()
    try:
        from cozone.gui.studio.theme import TOKENS
    except ImportError:
        return frozenset()
    obs = {
        v.lower()
        for v in TOKENS.get("obsidian", {}).values()
        if isinstance(v, str) and _STRICT_HEX_LITERAL_RE.fullmatch(v.strip())
    }
    alb = {
        v.lower()
        for v in TOKENS.get("alabaster", {}).values()
        if isinstance(v, str) and _STRICT_HEX_LITERAL_RE.fullmatch(v.strip())
    }
    neutral = {"#ffffff", "#000000"}
    if theme_key == "alabaster":
        return frozenset(obs - alb - neutral)
    if theme_key == "obsidian":
        return frozenset(alb - obs - neutral)
    return frozenset()


def audit_widget_hex_leaks(
    root: QWidget,
    *,
    page: str,
    theme: str,
    theme_mode: str,
    size_label: str,
    dpi_scale: float,
    visible_widgets: Sequence[QWidget] | None = None,
) -> list[dict[str, Any]]:
    """Detect cross-theme inline QSS hex leaks and raw QSS color strings leaked into visible widgets."""
    widgets = list(visible_widgets) if visible_widgets is not None else _walk_visible_widgets(root)
    forbidden_hexes = _cross_theme_forbidden_hexes(theme)
    violations: list[dict[str, Any]] = []

    for w in widgets:
        if not _is_hex_leak_exempt(w):
            raw_qss = w.styleSheet()
            if raw_qss and forbidden_hexes:
                cleaned = _CSS_COMMENT_RE.sub("", raw_qss)
                found_hexes = sorted({m.group(0).lower() for m in _STRICT_HEX_LITERAL_RE.finditer(cleaned)})
                leaked = [hx for hx in found_hexes if hx in forbidden_hexes]
                for hx in leaked:
                    violations.append(
                        {
                            "kind": "hex_leak",
                            "source": "stylesheet",
                            "page": page,
                            "theme": theme,
                            "theme_mode": theme_mode,
                            "size": size_label,
                            "dpi_scale": float(dpi_scale),
                            "widget_class": type(w).__name__,
                            "objectName": _widget_object_label(w),
                            "leaked_hex": hx,
                        }
                    )
        if isinstance(w, (QLabel, QPushButton, QToolButton)):
            text = _widget_readable_text(w)
            if text and _QSS_TEXT_LEAK_RE.search(text):
                violations.append(
                    {
                        "kind": "hex_leak",
                        "source": "text",
                        "page": page,
                        "theme": theme,
                        "theme_mode": theme_mode,
                        "size": size_label,
                        "dpi_scale": float(dpi_scale),
                        "widget_class": type(w).__name__,
                        "objectName": _widget_object_label(w),
                        "leaked_hex": text[:80],
                    }
                )
    return violations


def scan_studio_hex_leaks(paths: Sequence[Path] | None = None) -> list[dict[str, Any]]:
    """Static AST check confirming Studio page modules contain zero hardcoded ``#RRGGBB``/``#AARRGGBB`` literals."""
    studio_dir = REPO_ROOT / "cozone" / "gui" / "studio"
    targets = list(paths) if paths is not None else sorted(studio_dir.glob("page_*.py"))
    findings: list[dict[str, Any]] = []
    for path in targets:
        resolved = Path(path).resolve()
        if not resolved.is_file() or resolved.name == "theme.py":
            continue
        source = resolved.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=str(resolved))
        doc_nodes = {
            stmt.value
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(stmt := node.body[0], ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        }
        try:
            rel_label = resolved.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            rel_label = resolved.name
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node not in doc_nodes
            ):
                for m in _STRICT_HEX_LITERAL_RE.finditer(node.value):
                    findings.append(
                        {
                            "file": rel_label,
                            "line": int(getattr(node, "lineno", 0) or 0),
                            "hex": m.group(0).lower(),
                            "snippet": node.value[:80],
                        }
                    )
    return findings


def evaluate_v115_regressions(report: Mapping[str, Any]) -> list[str]:
    """Return human-readable failure reasons for v1.1.5 visual regression gates."""
    failures: list[str] = []
    if report.get("omnibar_workspace_dedup") is False:
        failures.append("omnibar_workspace_dedup failed (omnibar.workspace_btn visible while nav_rail visible)")
    left_edge_cnt = int(report.get("left_edge_clip_violations") or 0)
    if left_edge_cnt > 0:
        failures.append(f"left_edge_clip_violations={left_edge_cnt}")
    if report.get("tooltip_size_ok") is False:
        failures.append("tooltip_size_ok failed (QToolTip exceeded DPI height budget)")
    return failures


def evaluate_v140_regressions(report: Mapping[str, Any]) -> list[str]:
    """Return human-readable failure reasons for v1.4.0 visual regression gates."""
    failures: list[str] = []
    badge_clips = int(report.get("library_stats_badge_clip_violations") or 0)
    if badge_clips > 0 or report.get("library_stats_badge_ok") is False:
        failures.append(f"library_stats_badge_clip_violations={badge_clips}")
    if report.get("omnibar_cmd_btn_restore_ok") is False:
        failures.append(
            "omnibar_cmd_btn_restore_ok failed (OmniBar.cmd_btn stayed hidden after set_compact(True) -> set_compact(False))"
        )
    return failures


def evaluate_v150_regressions(report: Mapping[str, Any]) -> list[str]:
    """Return human-readable failure reasons for v1.5.0 visual & interaction regression gates."""
    failures: list[str] = []
    slider_viol = int(report.get("slider_click_jump_violations") or 0)
    if slider_viol > 0 or report.get("slider_click_jump_ok") is False:
        failures.append(f"slider_click_jump_violations={slider_viol}")
    live_dup_viol = int(report.get("live_left_bottom_dedup_violations") or 0)
    if live_dup_viol > 0 or report.get("live_left_bottom_dedup_ok") is False:
        failures.append(f"live_left_bottom_dedup_violations={live_dup_viol}")
    return failures


def audit_widget_tree(
    root: QWidget,
    *,
    page: str,
    theme: str,
    theme_mode: str,
    size_label: str,
    dpi_scale: float,
) -> dict[str, Any]:
    """Run contrast, disabled classification, sibling overlap, vertical clipping, and left-edge clipping checks."""
    contrast_violations: list[dict[str, Any]] = []
    disabled_contrast_items: list[dict[str, Any]] = []
    overlap_violations: list[dict[str, Any]] = []
    clip_violations: list[dict[str, Any]] = []

    visible_widgets = _walk_visible_widgets(root)
    inspected_text_widgets = 0
    grab_cache: dict[int, QImage] = {}

    # 1. Contrast & vertical glyph clipping on visible text controls
    for w in visible_widgets:
        if not isinstance(w, TEXT_WIDGET_TYPES):
            continue
        # Skip QLineEdit internal to QComboBox/QSpinBox to avoid duplicate reporting
        if isinstance(w, QLineEdit) and w.objectName().startswith("qt_"):
            continue
        text = _widget_readable_text(w)
        if not text:
            continue
        inspected_text_widgets += 1

        subcontrol = "section" if isinstance(w, QHeaderView) else ""
        bg = resolve_effective_background(w, subcontrol=subcontrol, grab_cache=grab_cache)
        fg = resolve_effective_foreground(w, bg, subcontrol=subcontrol)
        ratio = round(contrast_ratio(fg, bg), 2)
        font_pt, is_bold = _widget_font_pt(w)
        is_large = font_pt >= 18.0 or (is_bold and font_pt >= 14.0)
        threshold = WCAG_LARGE_MIN_RATIO if is_large else WCAG_NORMAL_MIN_RATIO
        enabled = bool(w.isEnabled())
        obj_name = _widget_object_label(w)
        w_class = type(w).__name__
        text_preview = text[:80]

        if ratio < threshold:
            entry = {
                "kind": "contrast",
                "page": page,
                "theme": theme,
                "theme_mode": theme_mode,
                "size": size_label,
                "dpi_scale": dpi_scale,
                "widget_class": w_class,
                "objectName": obj_name,
                "text": text_preview,
                "fg": color_to_hex(fg),
                "bg": color_to_hex(bg),
                "ratio": ratio,
                "threshold": threshold,
                "font_pt": round(font_pt, 1),
                "is_large_text": is_large,
                "enabled": enabled,
            }
            if enabled:
                contrast_violations.append(entry)
            else:
                entry["kind"] = "contrast_disabled"
                disabled_contrast_items.append(entry)

        # Vertical glyph clipping: contentsRect().height() < fontMetrics().height()
        contents_h = int(w.contentsRect().height())
        fm_h = int(w.fontMetrics().height())
        if contents_h < fm_h:
            clip_violations.append(
                {
                    "kind": "clip",
                    "page": page,
                    "theme": theme,
                    "theme_mode": theme_mode,
                    "size": size_label,
                    "dpi_scale": dpi_scale,
                    "widget_class": w_class,
                    "objectName": obj_name,
                    "text": text_preview,
                    "contents_height": contents_h,
                    "font_height": fm_h,
                    "deficit_px": fm_h - contents_h,
                    "enabled": enabled,
                }
            )

    # 2. Illegal sibling widget geometric overlap
    for container in visible_widgets:
        if isinstance(container, _INTENTIONAL_OVERLAP_CONTAINER_TYPES):
            continue
        lay = container.layout()
        if isinstance(lay, QStackedLayout):
            continue
        direct_kids = [
            c
            for c in container.children()
            if isinstance(c, QWidget)
            and _is_effectively_visible(c)
            and not _is_intentional_overlay_widget(c)
        ]
        if len(direct_kids) < 2:
            continue

        # Check pairs of sibling widgets inside this container
        n_kids = len(direct_kids)
        for i in range(n_kids):
            a = direct_kids[i]
            ra: QRect = a.geometry()
            for j in range(i + 1, n_kids):
                b = direct_kids[j]
                rb: QRect = b.geometry()
                inter = ra.intersected(rb)
                if inter.width() >= 2 and inter.height() >= 2:
                    overlap_violations.append(
                        {
                            "kind": "overlap",
                            "page": page,
                            "theme": theme,
                            "theme_mode": theme_mode,
                            "size": size_label,
                            "dpi_scale": dpi_scale,
                            "container_class": type(container).__name__,
                            "container_objectName": _widget_object_label(container),
                            "widget_class": type(a).__name__,
                            "objectName": _widget_object_label(a),
                            "other_widget_class": type(b).__name__,
                            "other_objectName": _widget_object_label(b),
                            "rect_a": [ra.x(), ra.y(), ra.width(), ra.height()],
                            "rect_b": [rb.x(), rb.y(), rb.width(), rb.height()],
                            "overlap_rect": [inter.x(), inter.y(), inter.width(), inter.height()],
                            "overlap_area": int(inter.width() * inter.height()),
                        }
                    )

    left_edge_clip_violations = audit_left_edge_clipping(
        root,
        page=page,
        theme=theme,
        theme_mode=theme_mode,
        size_label=size_label,
        dpi_scale=dpi_scale,
        visible_widgets=visible_widgets,
    )
    hex_leak_violations = audit_widget_hex_leaks(
        root,
        page=page,
        theme=theme,
        theme_mode=theme_mode,
        size_label=size_label,
        dpi_scale=dpi_scale,
        visible_widgets=visible_widgets,
    )

    return {
        "inspected_widgets": len(visible_widgets),
        "inspected_text_widgets": inspected_text_widgets,
        "contrast_violations": contrast_violations,
        "disabled_contrast_items": disabled_contrast_items,
        "overlap_violations": overlap_violations,
        "clip_violations": clip_violations,
        "left_edge_clip_violations": left_edge_clip_violations,
        "hex_leak_violations": hex_leak_violations,
    }


# ---------------------------------------------------------------------------
# Unauthorized Top-Level Popup Zero-Tolerance Probe (Engine 2.0)
# ---------------------------------------------------------------------------
AUTHORIZED_TOP_LEVEL_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "StudioWindow",
        "CinemaPlayerWindow",
        "MiniPiPWindow",
        "MiniFloatingPill",
        "WorkspaceSwitcherPopover",
        "GlobalCommandPalette",
        "QuickHelpOverlay",
        "QMenu",
        "QToolTip",
        "QTipLabel",
        "QComboBoxPrivateContainer",
        "_FloatingScrubPopup",
        "QDesktopWidget",
        "QShapedPixmapWidget",
    }
)

AUTHORIZED_TOP_LEVEL_OBJECT_NAMES: frozenset[str] = frozenset(
    {
        "ogStudio",
        "cinemaPlayerWindow",
        "studio_audit_qss_anchor",
        "qtooltip_label",
    }
)


class UnauthorizedPopupSpy(QObject):
    """Real-time QApplication eventFilter catching unauthorized top-level window popups.

    Intercepts ``QEvent.Type.Show`` and ``QEvent.Type.ShowWindowRequest`` on any
    ``QWidget`` with ``isWindow() == True`` that is not in the authorized window
    whitelist (for example an orphan ``EbookCatalogCard`` or ``QPushButton``
    accidentally promoted to a top-level OS window by a ``setParent(None)`` race).
    """

    def __init__(
        self,
        app: QCoreApplication | None = None,
        *,
        allowed_classes: Iterable[str] | None = None,
        allowed_object_names: Iterable[str] | None = None,
        auto_install: bool = True,
    ) -> None:
        super().__init__()
        self._app: QCoreApplication | None = None
        self._allowed_classes: set[str] = set(
            AUTHORIZED_TOP_LEVEL_WINDOW_CLASSES if allowed_classes is None else allowed_classes
        )
        self._allowed_object_names: set[str] = set(
            AUTHORIZED_TOP_LEVEL_OBJECT_NAMES if allowed_object_names is None else allowed_object_names
        )
        self._allowed_windows: dict[int, weakref.ReferenceType[QWidget]] = {}
        self._captured_refs: list[weakref.ReferenceType[QWidget]] = []
        self._violations: list[dict[str, Any]] = []
        self._index_by_key: dict[tuple[Any, ...], int] = {}

        self._current_view: str = "init"
        self._current_theme: str = "obsidian"
        self._current_theme_mode: str = "cold_start"
        self._current_size: str = "1260x830"
        self._current_dpi_scale: float = 1.0

        target_app = app if app is not None else QApplication.instance()
        if auto_install and target_app is not None:
            self.install(target_app)

    def install(self, app: QCoreApplication | None = None) -> "UnauthorizedPopupSpy":
        target = app if app is not None else QApplication.instance()
        if target is not None and self._app is not target:
            self.uninstall()
            target.installEventFilter(self)
            self._app = target
        return self

    def uninstall(self) -> None:
        if self._app is not None:
            try:
                self._app.removeEventFilter(self)
            except RuntimeError:
                pass
            self._app = None

    def __enter__(self) -> "UnauthorizedPopupSpy":
        if self._app is None:
            self.install()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.uninstall()

    def set_context(
        self,
        *,
        view: str | None = None,
        theme: str | None = None,
        theme_mode: str | None = None,
        size: str | None = None,
        dpi_scale: float | None = None,
    ) -> None:
        if view is not None:
            self._current_view = str(view)
        if theme is not None:
            self._current_theme = str(theme)
        if theme_mode is not None:
            self._current_theme_mode = str(theme_mode)
        if size is not None:
            self._current_size = str(size)
        if dpi_scale is not None:
            self._current_dpi_scale = float(dpi_scale)

    def allow_window(self, widget: QWidget | None) -> None:
        if widget is None:
            return
        self._allowed_windows[id(widget)] = weakref.ref(widget)

    def revoke_window(self, widget: QWidget | None) -> None:
        if widget is None:
            return
        self._allowed_windows.pop(id(widget), None)

    def is_authorized_window(self, widget: QWidget) -> bool:
        ref = self._allowed_windows.get(id(widget))
        if ref is not None and ref() is widget:
            return True
        cls_name = type(widget).__name__
        if cls_name in self._allowed_classes:
            return True
        mo = widget.metaObject()
        if mo is not None and mo.className() in self._allowed_classes:
            return True
        obj_name = widget.objectName().strip()
        if obj_name and obj_name in self._allowed_object_names:
            return True
        return False

    @property
    def violations(self) -> list[dict[str, Any]]:
        return list(self._violations)

    @property
    def count(self) -> int:
        return len(self._violations)

    def clear(self) -> None:
        self._violations.clear()
        self._index_by_key.clear()
        self._captured_refs.clear()

    def close_captured_popups(self) -> int:
        closed = 0
        for ref in list(self._captured_refs):
            w = ref()
            if w is None:
                continue
            try:
                if w.isWindow():
                    w.hide()
                    w.close()
                    closed += 1
            except RuntimeError:
                pass
        self._captured_refs.clear()
        return closed

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        etype = event.type()
        if etype not in (QEvent.Type.Show, QEvent.Type.ShowWindowRequest):
            return False
        if not isinstance(obj, QWidget):
            return False
        try:
            is_top_window = bool(obj.isWindow() and obj.parentWidget() is None)
        except RuntimeError:
            return False
        if not is_top_window:
            return False
        if self.is_authorized_window(obj):
            return False

        cls_name = type(obj).__name__
        raw_obj_name = obj.objectName().strip()
        obj_label = raw_obj_name or _widget_object_label(obj)
        win_title = str(obj.windowTitle() or "").strip()
        ev_name = "Show" if etype == QEvent.Type.Show else "ShowWindowRequest"

        dedup_key = (
            id(obj),
            cls_name,
            obj_label,
            self._current_view,
            self._current_theme,
            self._current_theme_mode,
            self._current_size,
            self._current_dpi_scale,
        )
        existing_idx = self._index_by_key.get(dedup_key)
        if existing_idx is not None:
            if ev_name == "Show":
                self._violations[existing_idx]["event"] = "Show"
            if win_title and not self._violations[existing_idx].get("window_title"):
                self._violations[existing_idx]["window_title"] = win_title
            return False

        entry: dict[str, Any] = {
            "kind": "rogue_popup",
            "event": ev_name,
            "widget_class": cls_name,
            "class_name": cls_name,
            "objectName": obj_label,
            "raw_objectName": raw_obj_name,
            "window_title": win_title,
            "view": self._current_view,
            "page": self._current_view,
            "theme": self._current_theme,
            "theme_mode": self._current_theme_mode,
            "size": self._current_size,
            "dpi_scale": float(self._current_dpi_scale),
        }
        self._index_by_key[dedup_key] = len(self._violations)
        self._violations.append(entry)
        try:
            self._captured_refs.append(weakref.ref(obj))
        except TypeError:
            pass
        return False


# ---------------------------------------------------------------------------
# StudioWindow Offscreen Driver
# ---------------------------------------------------------------------------
_KEEP_ANCHOR: QWidget | None = None
_OFFSCREEN_FONTS_LOADED: bool = False


def _ensure_offscreen_system_fonts() -> None:
    """Register core Windows CJK + Latin UI fonts so offscreen renders real glyphs and metrics."""
    global _OFFSCREEN_FONTS_LOADED
    if _OFFSCREEN_FONTS_LOADED or sys.platform != "win32":
        return
    _OFFSCREEN_FONTS_LOADED = True
    try:
        from PySide6.QtGui import QFontDatabase

        fonts_dir = Path(os.environ.get("WINDIR") or r"C:\Windows") / "Fonts"
        for fname in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "segoeuib.ttf", "consola.ttf"):
            fpath = fonts_dir / fname
            if fpath.is_file():
                QFontDatabase.addApplicationFont(str(fpath))
    except (ImportError, OSError, RuntimeError) as exc:
        _LOG.debug("Offscreen Windows font registration skipped: %s", exc)


def _ensure_qss_cache_anchor() -> None:
    """Keep Qt stylesheet caches alive across theme switches and window teardown."""
    global _KEEP_ANCHOR
    if _KEEP_ANCHOR is None:
        w = QWidget()
        w.setObjectName("studio_audit_qss_anchor")
        w.setStyleSheet("#studio_audit_qss_anchor { }")
        _KEEP_ANCHOR = w


def _flush_events(app: QApplication, ticks: int = 5) -> None:
    for _ in range(ticks):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _silence_studio_modals() -> None:
    from PySide6.QtWidgets import QMessageBox

    QMessageBox.information = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
    QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
    QMessageBox.critical = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)

    try:
        from cozone.gui.studio import widgets as studio_widgets

        studio_widgets.studio_alert = lambda *a, **k: None
        studio_widgets.studio_confirm = lambda *a, **k: True
    except (ImportError, AttributeError) as exc:
        _LOG.debug("Studio modal silencing skipped: %s", exc)


def _quiesce_page_timers(win: Any) -> None:
    """Stop deferred background network/probe timers so offscreen audit stays deterministic."""
    timer_attrs = (
        "_init_load_timer",
        "_watchlist_check_timer",
        "_probe_timer",
        "_hover_prewarm_timer",
        "_bg_health_timer",
        "_viewport_probe_timer",
        "_epg_refresh_timer",
        "_net_recovery_timer",
        "_seed_load_timer",
        "_failover_watchdog",
        "_failover_banner_timer",
    )
    targets = [
        win,
        getattr(win, "page_cinema", None),
        getattr(win, "page_live", None),
        getattr(win, "page_music", None),
        getattr(win, "_page_ebook", None),
        getattr(win, "_page_capture", None),
        getattr(win, "_page_transfers", None),
        getattr(win, "_page_library", None),
        getattr(win, "_page_discover", None),
        getattr(win, "_page_control", None),
    ]
    for obj in targets:
        if obj is None:
            continue
        if hasattr(obj, "_auto_probe"):
            try:
                obj._auto_probe = False
            except (AttributeError, RuntimeError, TypeError) as exc:
                _LOG.debug("Failed to disable _auto_probe on %s: %s", type(obj).__name__, exc)
        for attr in timer_attrs:
            tmr = getattr(obj, attr, None)
            if tmr is not None and hasattr(tmr, "stop"):
                try:
                    tmr.stop()
                except (AttributeError, RuntimeError) as exc:
                    _LOG.debug("Failed to stop timer %s on %s: %s", attr, type(obj).__name__, exc)


def _create_studio_window(app: QApplication, *, theme: str, sandbox_downloads: Path) -> Any:
    """Double-locked instantiation of a real offscreen StudioWindow."""
    # Second lock immediately before instantiating Settings / StudioWindow
    assert_sandbox_env()
    _ensure_offscreen_system_fonts()
    _ensure_qss_cache_anchor()
    _silence_studio_modals()

    from cozone.core.settings import Settings, tasks_file
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.window import StudioWindow

    # Ensure cold-start always reapplies both QPalette and QSS even if an outer
    # test harness reset QApplication.palette() or bootstrapped legacy gui.theme.
    studio_theme._last_qss_signature = None
    _legacy_gui_theme = sys.modules.get("cozone.gui.theme")
    if _legacy_gui_theme is not None and getattr(_legacy_gui_theme, "_applied", None) is not None:
        _legacy_gui_theme._applied = None

    sandbox_downloads.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)

    settings = Settings.load()
    settings.out_dir = str(sandbox_downloads)
    settings.theme = theme
    settings.motion_mode = "reduced"
    settings.check_updates = False
    settings.auto_update_kernel = False
    settings.watch_clipboard = False
    settings.minimize_to_tray = False
    settings.restore_tasks = False

    win = StudioWindow(settings)
    win.host.set_paused(True)
    _quiesce_page_timers(win)
    win.show()
    _flush_events(app, 6)
    return win


def _shutdown_studio_window(app: QApplication, win: Any) -> None:
    try:
        win.shutdown()
    finally:
        try:
            win.close()
            win.deleteLater()
        except RuntimeError as exc:
            _LOG.debug("StudioWindow close/deleteLater already finalized: %s", exc)
        _flush_events(app, 6)
        try:
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        except RuntimeError as exc:
            _LOG.debug("DeferredDelete flush skipped during window teardown: %s", exc)


def _dismiss_overlays(win: Any, app: QApplication) -> None:
    cmd = getattr(win, "_cmd_palette", None)
    if cmd is not None and cmd.isVisible():
        cmd.dismiss()
    qh = getattr(win, "_quick_help", None)
    if qh is not None and qh.isVisible():
        qh.dismiss()
    _flush_events(app, 3)


def _navigate_to_page(win: Any, app: QApplication, page_key: str) -> QWidget:
    """Switch StudioWindow to ``page_key`` and return the widget root to audit."""
    _dismiss_overlays(win, app)

    if page_key == "command_palette":
        win.cmd_palette.popup()
        _flush_events(app, 5)
        return win.cmd_palette

    if page_key == "quick_help":
        if not win.quick_help.isVisible():
            win.quick_help.toggle()
        _flush_events(app, 5)
        return win.quick_help

    page_map = {
        "capture": "capture",
        "transfers": "transfers",
        "transfers_queue": "transfers",
        "transfers_bulk": "transfers",
        "transfers_archive": "transfers",
        "sniff": "sniff",
        "subscriptions": "subscriptions",
        "discover": "discover",
        "library": "library",
        "cinema": "cinema_discover",
        "live": "live_home",
        "music": "music_discover",
        "ebook_discover": "ebook_discover",
        "ebook_shelf": "ebook_shelf",
        "ebook_reader_reflow": "ebook_reader",
        "ebook_reader_pdf": "ebook_reader",
        "ebook_sources": "ebook_sources",
        "control": "control",
        "control_health": "control",
    }
    target = page_map.get(page_key, page_key)
    win.switch_page(target)
    _quiesce_page_timers(win)
    _flush_events(app, 6)

    if page_key == "ebook_reader_reflow":
        pe = win.page_ebook
        pe.reader_stack.setCurrentWidget(pe.reflow_view)
        _flush_events(app, 5)
    elif page_key == "ebook_reader_pdf":
        pe = win.page_ebook
        pe.reader_stack.setCurrentWidget(pe.pdf_view)
        _flush_events(app, 5)
    elif page_key in ("transfers_queue", "transfers_bulk", "transfers_archive"):
        pt = getattr(win, "page_transfers", None)
        sub_seg = getattr(pt, "sub_seg", None)
        if sub_seg is not None:
            sub_key = page_key.split("_", 1)[1]
            sub_seg.set_current(sub_key, emit=True)
            _flush_events(app, 5)
    elif page_key == "control_health":
        pc = getattr(win, "page_control", None)
        if pc is not None and hasattr(pc, "select_tab"):
            pc.select_tab("health")
            _flush_events(app, 5)

    return win


def _audit_transfers_substates(
    win: Any,
    app: QApplication,
    *,
    theme: str,
    theme_mode: str,
    size_label: str,
    dpi_scale: float,
    spy: UnauthorizedPopupSpy | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Audit Bulk Batches and Archive sub-views of TransfersPage, then restore Queue."""
    out: dict[str, list[dict[str, Any]]] = {
        "contrast_violations": [],
        "disabled_contrast_items": [],
        "overlap_violations": [],
        "clip_violations": [],
        "left_edge_clip_violations": [],
        "hex_leak_violations": [],
    }
    pt = getattr(win, "page_transfers", None)
    sub_seg = getattr(pt, "sub_seg", None)
    if pt is None or sub_seg is None:
        return out
    prev_sub = getattr(sub_seg, "current", "queue") or "queue"
    try:
        for sub_key in ("bulk", "archive"):
            view_name = f"transfers:{sub_key}"
            if spy is not None:
                spy.set_context(
                    view=view_name,
                    theme=theme,
                    theme_mode=theme_mode,
                    size=size_label,
                    dpi_scale=dpi_scale,
                )
            sub_seg.set_current(sub_key, emit=True)
            _flush_events(app, 4)
            res = audit_widget_tree(
                win,
                page=view_name,
                theme=theme,
                theme_mode=theme_mode,
                size_label=size_label,
                dpi_scale=dpi_scale,
            )
            out["contrast_violations"].extend(res["contrast_violations"])
            out["disabled_contrast_items"].extend(res["disabled_contrast_items"])
            out["overlap_violations"].extend(res["overlap_violations"])
            out["clip_violations"].extend(res["clip_violations"])
            out["left_edge_clip_violations"].extend(res.get("left_edge_clip_violations", ()))
            out["hex_leak_violations"].extend(res.get("hex_leak_violations", ()))
    finally:
        sub_seg.set_current(prev_sub, emit=True)
        _flush_events(app, 3)
    return out


def _audit_control_substates(
    win: Any,
    app: QApplication,
    *,
    theme: str,
    theme_mode: str,
    size_label: str,
    dpi_scale: float,
    spy: UnauthorizedPopupSpy | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Audit Network, Engines, and Health/Circuit-Breaker sub-tabs of ControlCenterPage, then restore General."""
    out: dict[str, list[dict[str, Any]]] = {
        "contrast_violations": [],
        "disabled_contrast_items": [],
        "overlap_violations": [],
        "clip_violations": [],
        "left_edge_clip_violations": [],
        "hex_leak_violations": [],
    }
    pc = getattr(win, "page_control", None)
    sub_seg = getattr(pc, "sub_seg", None)
    if pc is None or sub_seg is None or not hasattr(pc, "select_tab"):
        return out
    prev_sub = getattr(sub_seg, "current", "general") or "general"
    try:
        for sub_key in ("network", "engines", "health"):
            view_name = f"control:{sub_key}"
            if spy is not None:
                spy.set_context(
                    view=view_name,
                    theme=theme,
                    theme_mode=theme_mode,
                    size=size_label,
                    dpi_scale=dpi_scale,
                )
            pc.select_tab(sub_key)
            _flush_events(app, 4)
            res = audit_widget_tree(
                win,
                page=view_name,
                theme=theme,
                theme_mode=theme_mode,
                size_label=size_label,
                dpi_scale=dpi_scale,
            )
            out["contrast_violations"].extend(res["contrast_violations"])
            out["disabled_contrast_items"].extend(res["disabled_contrast_items"])
            out["overlap_violations"].extend(res["overlap_violations"])
            out["clip_violations"].extend(res["clip_violations"])
            out["left_edge_clip_violations"].extend(res.get("left_edge_clip_violations", ()))
            out["hex_leak_violations"].extend(res.get("hex_leak_violations", ()))
    finally:
        pc.select_tab(prev_sub)
        _flush_events(app, 3)
    return out


def audit_cinema_player_window(
    app: QApplication,
    host_obj: Any,
    *,
    themes: Sequence[str] = ALL_THEMES,
    base_dir: Path | None = None,
    parent_window: QWidget | None = None,
    size_label: str = "1180x720",
    spy: UnauthorizedPopupSpy | None = None,
) -> dict[str, Any]:
    """Offline Dual-Theme visual contrast, clipping, hex-leak & overlap audit for standalone CinemaPlayerWindow."""
    from cozone.gui.studio.theme import studio_theme

    contrast_items: list[dict[str, Any]] = []
    disabled_items: list[dict[str, Any]] = []
    overlap_items: list[dict[str, Any]] = []
    clip_items: list[dict[str, Any]] = []
    hex_leak_items: list[dict[str, Any]] = []

    try:
        from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

        cpw = CinemaPlayerWindow(host_obj, parent_window, base_dir=base_dir)
    except Exception as exc:
        _LOG.warning("CinemaPlayerWindow audit instantiation skipped: %s", exc)
        return {
            "window_class": "CinemaPlayerWindow",
            "instantiated": False,
            "reason": str(exc)[:200],
            "themes_audited": [],
            "inspected_widgets": 0,
            "contrast_violations": [],
            "disabled_contrast_items": [],
            "overlap_violations": [],
            "clip_violations": [],
            "hex_leak_violations": [],
        }

    if spy is not None:
        spy.allow_window(cpw)

    w_px, h_px = _parse_size_label(size_label)
    total_widgets = 0
    themes_audited: list[str] = []
    try:
        cpw.resize(w_px, h_px)
        cpw.show()
        _flush_events(app, 6)

        for theme_name in themes:
            if spy is not None:
                spy.set_context(
                    view="cinema_player_window",
                    theme=theme_name,
                    theme_mode="secondary_window",
                    size=size_label,
                    dpi_scale=1.0,
                )
            studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=app)
            _flush_events(app, 5)
            themes_audited.append(theme_name)

            res_main = audit_widget_tree(
                cpw,
                page="cinema_player_window",
                theme=theme_name,
                theme_mode="secondary_window",
                size_label=size_label,
                dpi_scale=1.0,
            )
            total_widgets += int(res_main["inspected_widgets"])
            contrast_items.extend(res_main["contrast_violations"])
            disabled_items.extend(res_main["disabled_contrast_items"])
            overlap_items.extend(res_main["overlap_violations"])
            clip_items.extend(res_main["clip_violations"])
            hex_leak_items.extend(res_main.get("hex_leak_violations", ()))

            drawer = getattr(cpw, "_watch_side", None)
            if isinstance(drawer, QWidget):
                if spy is not None:
                    spy.set_context(view="cinema_player_window:drawer", theme=theme_name)
                drawer.show()
                _flush_events(app, 4)
                res_drawer = audit_widget_tree(
                    cpw,
                    page="cinema_player_window:drawer",
                    theme=theme_name,
                    theme_mode="secondary_window",
                    size_label=size_label,
                    dpi_scale=1.0,
                )
                total_widgets += int(res_drawer["inspected_widgets"])
                contrast_items.extend(res_drawer["contrast_violations"])
                disabled_items.extend(res_drawer["disabled_contrast_items"])
                overlap_items.extend(res_drawer["overlap_violations"])
                clip_items.extend(res_drawer["clip_violations"])
                hex_leak_items.extend(res_drawer.get("hex_leak_violations", ()))
                drawer.hide()
                _flush_events(app, 2)
    finally:
        try:
            if hasattr(cpw, "shutdown"):
                cpw.shutdown()
        except (RuntimeError, OSError, AttributeError) as exc:
            _LOG.debug("CinemaPlayerWindow.shutdown cleanup ignored: %s", exc)
        try:
            cpw.close()
            cpw.deleteLater()
        except RuntimeError as exc:
            _LOG.debug("CinemaPlayerWindow close/deleteLater already finalized: %s", exc)
        if spy is not None:
            spy.revoke_window(cpw)
        _flush_events(app, 4)

    return {
        "window_class": "CinemaPlayerWindow",
        "instantiated": True,
        "themes_audited": themes_audited,
        "size": size_label,
        "inspected_widgets": total_widgets,
        "contrast_violations": contrast_items,
        "disabled_contrast_items": disabled_items,
        "overlap_violations": overlap_items,
        "clip_violations": clip_items,
        "hex_leak_violations": hex_leak_items,
    }


def _capture_screenshot(win: QWidget, dest: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    pm = win.grab()
    if pm.isNull():
        return False
    return bool(pm.save(str(dest), "PNG"))


def _parse_size_label(size_label: str) -> tuple[int, int]:
    w_s, h_s = size_label.lower().split("x", 1)
    return int(w_s), int(h_s)


def _collect_dpi_metrics(win: Any, app: QApplication, dpi_scale: float) -> dict[str, Any]:
    """Sample topbar, nav rail, table header/row heights, and font metrics at current DPI."""
    dpr = float(win.devicePixelRatioF())
    topbar = getattr(win, "omnibar", None)
    topbar_h = int(topbar.height()) if topbar is not None else 0
    topbar_fm_h = int(topbar.fontMetrics().height()) if topbar is not None else 0

    nav_samples: list[dict[str, Any]] = []
    for key, btn in getattr(win, "_nav_buttons", {}).items():
        if _is_effectively_visible(btn):
            nav_samples.append(
                {
                    "key": key,
                    "height": int(btn.height()),
                    "contents_height": int(btn.contentsRect().height()),
                    "font_height": int(btn.fontMetrics().height()),
                    "clipped": int(btn.contentsRect().height()) < int(btn.fontMetrics().height()),
                }
            )

    table_samples: list[dict[str, Any]] = []
    for pg_key in ("transfers", "ebook_sources"):
        _navigate_to_page(win, app, pg_key)
        for tbl in win.findChildren(QTableView):
            if not _is_effectively_visible(tbl):
                continue
            hh = tbl.horizontalHeader()
            vh = tbl.verticalHeader()
            hh_h = int(hh.height()) if hh is not None and hh.isVisible() else 0
            hh_fm = int(hh.fontMetrics().height()) if hh is not None else 0
            row_h = int(vh.defaultSectionSize()) if vh is not None else 0
            tbl_fm = int(tbl.fontMetrics().height())
            table_samples.append(
                {
                    "page": pg_key,
                    "table_objectName": _widget_object_label(tbl),
                    "header_height": hh_h,
                    "header_font_height": hh_fm,
                    "default_row_height": row_h,
                    "table_font_height": tbl_fm,
                    "header_clipped": hh_h > 0 and hh_h < hh_fm,
                    "row_clipped": row_h > 0 and row_h < tbl_fm,
                }
            )

    return {
        "requested_scale": float(dpi_scale),
        "actual_dpr": round(dpr, 3),
        "topbar_height": topbar_h,
        "topbar_font_height": topbar_fm_h,
        "topbar_clipped": topbar_h > 0 and topbar_h < topbar_fm_h,
        "nav_buttons": nav_samples,
        "tables": table_samples,
    }


def _run_dpi_worker_in_process(
    dpi_scale: float,
    *,
    theme: str,
    size_label: str,
    pages: Sequence[str],
    result_path: Path,
    sizes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run inside a dedicated DPI worker subprocess with QT_SCALE_FACTOR=<dpi_scale>."""
    assert_sandbox_env()
    app = QApplication.instance() or QApplication(["studio_visual_audit_dpi"])
    assert isinstance(app, QApplication)

    dl_dir = Path(os.environ["TEMP"]) / f"s23_dpi_{str(dpi_scale).replace('.', '_')}" / "downloads"
    w_px, h_px = _parse_size_label(size_label)
    badge_sizes = [s.strip().lower() for s in (sizes or (size_label,)) if str(s).strip()] or [size_label]

    spy = UnauthorizedPopupSpy(app)
    spy.set_context(
        view="dpi_init",
        theme=theme,
        theme_mode="dpi_cold_start",
        size=size_label,
        dpi_scale=dpi_scale,
    )
    win = _create_studio_window(app, theme=theme, sandbox_downloads=dl_dir)
    spy.allow_window(win)
    all_contrast: list[dict[str, Any]] = []
    all_disabled: list[dict[str, Any]] = []
    all_overlap: list[dict[str, Any]] = []
    all_clip: list[dict[str, Any]] = []
    all_left_edge_clip: list[dict[str, Any]] = []
    all_hex_leaks: list[dict[str, Any]] = []
    all_stats_badge_samples: list[dict[str, Any]] = []
    all_stats_badge_clips: list[dict[str, Any]] = []
    tooltip_check: dict[str, Any] = {}
    try:
        win.resize(w_px, h_px)
        _flush_events(app, 6)
        dpi_metrics = _collect_dpi_metrics(win, app, dpi_scale)
        spy.set_context(view="tooltip_size_probe")
        tooltip_check = check_tooltip_size(win, app, dpi_scale=dpi_scale)
        dpi_metrics["tooltip_size"] = tooltip_check

        for pg in pages:
            if pg == "cinema_player_window":
                continue
            spy.set_context(view=pg)
            target = _navigate_to_page(win, app, pg)
            res = audit_widget_tree(
                target,
                page=pg,
                theme=theme,
                theme_mode="dpi_cold_start",
                size_label=size_label,
                dpi_scale=dpi_scale,
            )
            all_contrast.extend(res["contrast_violations"])
            all_disabled.extend(res["disabled_contrast_items"])
            all_overlap.extend(res["overlap_violations"])
            all_clip.extend(res["clip_violations"])
            all_left_edge_clip.extend(res.get("left_edge_clip_violations", ()))
            all_hex_leaks.extend(res.get("hex_leak_violations", ()))

            if pg == "library":
                for b_sz in badge_sizes:
                    bw, bh = _parse_size_label(b_sz)
                    spy.set_context(view="library:stats_badge", size=b_sz)
                    win.resize(bw, bh)
                    _flush_events(app, 4)
                    b_res = check_library_stats_badge_clipping(
                        win,
                        theme=theme,
                        theme_mode="dpi_cold_start",
                        size_label=b_sz,
                        dpi_scale=dpi_scale,
                    )
                    all_stats_badge_samples.append(b_res)
                    if b_res.get("checked") and not b_res.get("ok", True):
                        all_stats_badge_clips.append(b_res)
                win.resize(w_px, h_px)
                _flush_events(app, 3)
    finally:
        _dismiss_overlays(win, app)
        _shutdown_studio_window(app, win)
        spy.close_captured_popups()
        spy.uninstall()

    payload = {
        "dpi_scale": float(dpi_scale),
        "metrics": dpi_metrics,
        "tooltip_size": tooltip_check,
        "contrast_violations": all_contrast,
        "disabled_contrast_items": all_disabled,
        "overlap_violations": all_overlap,
        "clip_violations": all_clip,
        "left_edge_clip_violations": all_left_edge_clip,
        "hex_leak_violations": all_hex_leaks,
        "library_stats_badge_samples": all_stats_badge_samples,
        "library_stats_badge_clip_violations": all_stats_badge_clips,
        "rogue_popup_violations": spy.violations,
    }
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _spawn_dpi_subprocess(
    dpi_scale: float,
    *,
    theme: str,
    size_label: str,
    pages: Sequence[str],
    work_dir: Path,
    sizes: Sequence[str] | None = None,
) -> dict[str, Any]:
    tag = str(dpi_scale).replace(".", "_")
    res_file = work_dir / f"dpi_{tag}.json"
    sb_base = work_dir / f"dpi_sb_{tag}"
    sb_app = sb_base / "appdata"
    sb_loc = sb_base / "localappdata"
    sb_tmp = sb_base / "tmp"
    for d in (sb_app, sb_loc, sb_tmp):
        d.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["APPDATA"] = str(sb_app)
    env["LOCALAPPDATA"] = str(sb_loc)
    env["TEMP"] = str(sb_tmp)
    env["TMP"] = str(sb_tmp)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_SCALE_FACTOR"] = str(dpi_scale)
    env["QT_SCALE_FACTOR_ROUNDING_POLICY"] = "PassThrough"

    sizes_arg = ",".join(sizes) if sizes else size_label
    cmd = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(Path(__file__).resolve()),
        "--dpi-worker",
        str(dpi_scale),
        "--dpi-result",
        str(res_file),
        "--themes",
        theme,
        "--sizes",
        sizes_arg,
        "--pages",
        ",".join(pages),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0 or not res_file.is_file():
        raise RuntimeError(
            f"DPI worker {dpi_scale} failed (rc={proc.returncode}): {proc.stderr[-600:] or proc.stdout[-600:]}"
        )
    return json.loads(res_file.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Main Orchestrator
# ---------------------------------------------------------------------------
def _dedupe_violations(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    out: list[dict[str, Any]] = []
    for it in items:
        kind = it.get("kind", "")
        if kind in ("contrast", "contrast_disabled"):
            key = (
                kind,
                it.get("page"),
                it.get("theme"),
                it.get("theme_mode"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("widget_class"),
                it.get("objectName"),
                it.get("fg"),
                it.get("bg"),
            )
        elif kind == "overlap":
            pair = tuple(sorted((str(it.get("objectName")), str(it.get("other_objectName")))))
            key = (
                kind,
                it.get("page"),
                it.get("theme"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("container_objectName"),
                pair,
            )
        elif kind == "rogue_popup":
            key = (
                kind,
                it.get("view") or it.get("page"),
                it.get("theme"),
                it.get("theme_mode"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("widget_class"),
                it.get("objectName"),
                it.get("window_title"),
            )
        elif kind == "left_edge_clip":
            key = (
                kind,
                it.get("page"),
                it.get("theme"),
                it.get("theme_mode"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("widget_class"),
                it.get("objectName"),
                it.get("viewport_objectName"),
                it.get("viewport_x"),
            )
        elif kind == "hex_leak":
            key = (
                kind,
                it.get("source"),
                it.get("page"),
                it.get("theme"),
                it.get("theme_mode"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("widget_class"),
                it.get("objectName"),
                it.get("leaked_hex"),
            )
        elif kind == "library_stats_badge_clip":
            key = (
                kind,
                it.get("page"),
                it.get("theme"),
                it.get("theme_mode"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("widget_class"),
                it.get("objectName"),
                it.get("right_clip_px"),
            )
        elif kind == "slider_click_jump":
            key = (
                kind,
                it.get("page"),
                it.get("theme"),
                it.get("theme_mode"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("widget_class"),
                it.get("objectName"),
                it.get("after_value"),
            )
        elif kind == "live_left_bottom_duplicate_play_stop":
            key = (
                kind,
                it.get("page"),
                it.get("theme"),
                it.get("theme_mode"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("widget_class"),
                it.get("objectName"),
                it.get("attr_name"),
                it.get("text"),
            )
        else:
            key = (
                kind,
                it.get("page"),
                it.get("theme"),
                it.get("theme_mode"),
                it.get("size"),
                it.get("dpi_scale"),
                it.get("widget_class"),
                it.get("objectName"),
                it.get("contents_height"),
                it.get("font_height"),
            )
        if key not in seen:
            seen.add(key)
            out.append(it)
    return out


def run_visual_audit(
    *,
    out_dir: Path,
    screens_dir: Path | None = None,
    themes: Sequence[str] = ALL_THEMES,
    sizes: Sequence[str] = ALL_SIZES,
    dpi_scales: Sequence[float] = ALL_DPI_SCALES,
    pages: Sequence[str] = ALL_PAGES,
    run_dpi_subprocesses: bool = True,
    audit_secondary_windows: bool = True,
    fail_on_rogue_popups: bool = False,
    fail_on_v115_regressions: bool = False,
    fail_on_v140_regressions: bool = False,
    fail_on_v150_regressions: bool = False,
    fail_on_hex_leaks: bool = False,
    measure_workspace_switch: bool = True,
    app: QApplication | None = None,
) -> dict[str, Any]:
    """Execute the full Dual-Theme x 4-Size x 4-DPI visual contrast, overlap, clipping, hex-leak, and popup audit matrix."""
    started = time.monotonic()
    assert_sandbox_env()

    out_path = Path(out_dir).resolve(strict=False)
    out_path.mkdir(parents=True, exist_ok=True)
    if screens_dir is not None:
        Path(screens_dir).mkdir(parents=True, exist_ok=True)

    qapp = app or QApplication.instance() or QApplication(["studio_visual_audit"])
    assert isinstance(qapp, QApplication)

    from cozone.gui.studio.theme import studio_theme

    themes_list = [t.strip().lower() for t in themes if t.strip()]
    sizes_list = [s.strip().lower() for s in sizes if s.strip()]
    dpi_list = [float(d) for d in dpi_scales]
    pages_list = [p.strip() for p in pages if p.strip()]
    base_size = "1260x830" if "1260x830" in sizes_list else sizes_list[0]
    base_w, base_h = _parse_size_label(base_size)

    contrast_items: list[dict[str, Any]] = []
    disabled_items: list[dict[str, Any]] = []
    overlap_items: list[dict[str, Any]] = []
    clip_items: list[dict[str, Any]] = []
    left_edge_clip_items: list[dict[str, Any]] = []
    hex_leak_items: list[dict[str, Any]] = []
    stats_badge_samples: list[dict[str, Any]] = []
    stats_badge_clip_items: list[dict[str, Any]] = []
    cmd_restore_samples: list[dict[str, Any]] = []
    slider_jump_samples: list[dict[str, Any]] = []
    slider_jump_violation_items: list[dict[str, Any]] = []
    live_dedup_samples: list[dict[str, Any]] = []
    live_dedup_violation_items: list[dict[str, Any]] = []
    rogue_items: list[dict[str, Any]] = []
    dedup_samples: list[dict[str, Any]] = []
    tooltip_samples: list[dict[str, Any]] = []
    ws_perf: dict[str, Any] = {
        "measured": False,
        "sequence": list(WORKSPACE_SWITCH_SEQUENCE),
        "rounds": 0,
        "sample_count": 0,
        "p50_ms": 0.0,
        "p95_ms": 0.0,
        "min_ms": 0.0,
        "max_ms": 0.0,
        "mean_ms": 0.0,
        "samples_ms": [],
        "transitions": [],
    }
    screenshots: list[str] = []
    page_coverage: dict[str, int] = {}
    secondary_windows_report: dict[str, Any] = {}

    dl_base = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "s23_audit_downloads"

    spy = UnauthorizedPopupSpy(qapp)
    try:
        # ------------------------------------------------------------------
        # Phase 1: Cold-Start Direct Instantiation across ALL themes
        # ------------------------------------------------------------------
        main_pages_list = [p for p in pages_list if p != "cinema_player_window"]
        cold_pages = [
            p for p in ("cinema", "live", "music", "capture", "transfers", "library", "control")
            if p in main_pages_list
        ] or main_pages_list[:3]
        for theme_name in themes_list:
            spy.set_context(
                view="cold_start:init",
                theme=theme_name,
                theme_mode="cold_start",
                size=base_size,
                dpi_scale=1.0,
            )
            win = _create_studio_window(qapp, theme=theme_name, sandbox_downloads=dl_base / f"cold_{theme_name}")
            spy.allow_window(win)
            try:
                assert studio_theme.name == theme_name, f"Cold-start theme mismatch: {studio_theme.name} != {theme_name}"
                win.resize(base_w, base_h)
                _flush_events(qapp, 6)
                for pg in cold_pages:
                    spy.set_context(view=pg, theme=theme_name, theme_mode="cold_start", size=base_size, dpi_scale=1.0)
                    target = _navigate_to_page(win, qapp, pg)
                    res = audit_widget_tree(
                        target,
                        page=pg,
                        theme=theme_name,
                        theme_mode="cold_start",
                        size_label=base_size,
                        dpi_scale=1.0,
                    )
                    contrast_items.extend(res["contrast_violations"])
                    disabled_items.extend(res["disabled_contrast_items"])
                    overlap_items.extend(res["overlap_violations"])
                    clip_items.extend(res["clip_violations"])
                    left_edge_clip_items.extend(res.get("left_edge_clip_violations", ()))
                    hex_leak_items.extend(res.get("hex_leak_violations", ()))
                    if pg == "library":
                        b_res = check_library_stats_badge_clipping(
                            win,
                            theme=theme_name,
                            theme_mode="cold_start",
                            size_label=base_size,
                            dpi_scale=1.0,
                        )
                        stats_badge_samples.append(b_res)
                        if b_res.get("checked") and not b_res.get("ok", True):
                            stats_badge_clip_items.append(b_res)
                    sj_res = check_horizontal_sliders_click_to_jump(
                        target,
                        qapp,
                        page=pg,
                        theme=theme_name,
                        theme_mode="cold_start",
                        size_label=base_size,
                        dpi_scale=1.0,
                    )
                    if sj_res.get("checked"):
                        slider_jump_samples.extend(sj_res.get("samples", ()))
                        slider_jump_violation_items.extend(sj_res.get("violations", ()))
                    if pg == "live":
                        ld_res = check_live_left_bottom_no_duplicate_play_stop(
                            win,
                            qapp,
                            theme=theme_name,
                            theme_mode="cold_start",
                            size_label=base_size,
                            dpi_scale=1.0,
                        )
                        live_dedup_samples.append(ld_res)
                        live_dedup_violation_items.extend(ld_res.get("violations", ()))
                    page_coverage[pg] = page_coverage.get(pg, 0) + 1

                dedup_res = check_omnibar_workspace_dedup(win)
                dedup_res["theme"] = theme_name
                dedup_res["theme_mode"] = "cold_start"
                dedup_res["size"] = base_size
                dedup_samples.append(dedup_res)

                spy.set_context(
                    view="omnibar_cmd_btn_restore",
                    theme=theme_name,
                    theme_mode="cold_start",
                    size=base_size,
                    dpi_scale=1.0,
                )
                cmd_restore_samples.append(
                    check_omnibar_cmd_btn_compact_restore(
                        win,
                        qapp,
                        theme=theme_name,
                        theme_mode="cold_start",
                        size_label=base_size,
                        dpi_scale=1.0,
                    )
                )

                # Capture cold-start representative screenshot per theme
                shot_name = f"S23_theme_{theme_name}_{base_size}.png"
                shot_path = out_path / shot_name
                if _capture_screenshot(win, shot_path):
                    screenshots.append(str(shot_path))
                    if screens_dir is not None:
                        shutil.copy2(shot_path, Path(screens_dir) / shot_name)
            finally:
                _dismiss_overlays(win, qapp)
                _shutdown_studio_window(qapp, win)
                spy.revoke_window(win)

        # ------------------------------------------------------------------
        # Phase 2: Runtime Hot-Switch across Dual Themes x ALL pages + ALL 4 sizes
        #          + Standalone Secondary Window (CinemaPlayerWindow) Dual-Theme audit
        # ------------------------------------------------------------------
        primary_theme = themes_list[0]
        spy.set_context(
            view="hot_switch:init",
            theme=primary_theme,
            theme_mode="hot_switch",
            size=base_size,
            dpi_scale=1.0,
        )
        win = _create_studio_window(qapp, theme=primary_theme, sandbox_downloads=dl_base / "hot_matrix")
        spy.allow_window(win)
        try:
            win.resize(base_w, base_h)
            _flush_events(qapp, 6)

            # Hydrate & audit every core page across every theme via runtime studio_theme.apply(...)
            for theme_name in themes_list:
                spy.set_context(view="theme_switch", theme=theme_name, theme_mode="hot_switch", size=base_size, dpi_scale=1.0)
                studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=qapp)
                _flush_events(qapp, 6)
                assert studio_theme.name == theme_name, f"Hot-switch theme mismatch: {studio_theme.name} != {theme_name}"

                for pg in main_pages_list:
                    spy.set_context(view=pg, theme=theme_name, theme_mode="hot_switch", size=base_size, dpi_scale=1.0)
                    target = _navigate_to_page(win, qapp, pg)
                    res = audit_widget_tree(
                        target,
                        page=pg,
                        theme=theme_name,
                        theme_mode="hot_switch",
                        size_label=base_size,
                        dpi_scale=1.0,
                    )
                    contrast_items.extend(res["contrast_violations"])
                    disabled_items.extend(res["disabled_contrast_items"])
                    overlap_items.extend(res["overlap_violations"])
                    clip_items.extend(res["clip_violations"])
                    left_edge_clip_items.extend(res.get("left_edge_clip_violations", ()))
                    hex_leak_items.extend(res.get("hex_leak_violations", ()))
                    if pg == "library":
                        b_res = check_library_stats_badge_clipping(
                            win,
                            theme=theme_name,
                            theme_mode="hot_switch",
                            size_label=base_size,
                            dpi_scale=1.0,
                        )
                        stats_badge_samples.append(b_res)
                        if b_res.get("checked") and not b_res.get("ok", True):
                            stats_badge_clip_items.append(b_res)
                    sj_res = check_horizontal_sliders_click_to_jump(
                        target,
                        qapp,
                        page=pg,
                        theme=theme_name,
                        theme_mode="hot_switch",
                        size_label=base_size,
                        dpi_scale=1.0,
                    )
                    if sj_res.get("checked"):
                        slider_jump_samples.extend(sj_res.get("samples", ()))
                        slider_jump_violation_items.extend(sj_res.get("violations", ()))
                    if pg == "live":
                        ld_res = check_live_left_bottom_no_duplicate_play_stop(
                            win,
                            qapp,
                            theme=theme_name,
                            theme_mode="hot_switch",
                            size_label=base_size,
                            dpi_scale=1.0,
                        )
                        live_dedup_samples.append(ld_res)
                        live_dedup_violation_items.extend(ld_res.get("violations", ()))
                    page_coverage[pg] = page_coverage.get(pg, 0) + 1

                    if pg == "transfers":
                        sub_res = _audit_transfers_substates(
                            win,
                            qapp,
                            theme=theme_name,
                            theme_mode="hot_switch",
                            size_label=base_size,
                            dpi_scale=1.0,
                            spy=spy,
                        )
                        contrast_items.extend(sub_res["contrast_violations"])
                        disabled_items.extend(sub_res["disabled_contrast_items"])
                        overlap_items.extend(sub_res["overlap_violations"])
                        clip_items.extend(sub_res["clip_violations"])
                        left_edge_clip_items.extend(sub_res.get("left_edge_clip_violations", ()))
                        hex_leak_items.extend(sub_res.get("hex_leak_violations", ()))
                        spy.set_context(view=pg, theme=theme_name)
                    elif pg == "control":
                        ctrl_res = _audit_control_substates(
                            win,
                            qapp,
                            theme=theme_name,
                            theme_mode="hot_switch",
                            size_label=base_size,
                            dpi_scale=1.0,
                            spy=spy,
                        )
                        contrast_items.extend(ctrl_res["contrast_violations"])
                        disabled_items.extend(ctrl_res["disabled_contrast_items"])
                        overlap_items.extend(ctrl_res["overlap_violations"])
                        clip_items.extend(ctrl_res["clip_violations"])
                        left_edge_clip_items.extend(ctrl_res.get("left_edge_clip_violations", ()))
                        hex_leak_items.extend(ctrl_res.get("hex_leak_violations", ()))
                        spy.set_context(view=pg, theme=theme_name)

                    # Save representative screenshots of key views on obsidian & alabaster
                    if theme_name in ("obsidian", "alabaster") and pg in (
                        "capture",
                        "transfers",
                        "library",
                        "cinema",
                        "live",
                        "music",
                        "ebook_shelf",
                        "ebook_reader_reflow",
                        "ebook_reader_pdf",
                        "control",
                        "command_palette",
                        "quick_help",
                    ):
                        sname = f"S23_{theme_name}_{pg}_{base_size}.png"
                        spath = out_path / sname
                        if _capture_screenshot(win, spath):
                            screenshots.append(str(spath))
                            if screens_dir is not None:
                                shutil.copy2(spath, Path(screens_dir) / sname)

            # v1.1.5 top-bar workspace dedup, compact QToolTip height, and warm workspace switch latency
            studio_theme.apply(primary_theme, reduced_motion=True, motion_feel="reduced", app=qapp)
            _flush_events(qapp, 4)
            dedup_hot = check_omnibar_workspace_dedup(win)
            dedup_hot["theme"] = primary_theme
            dedup_hot["theme_mode"] = "hot_switch"
            dedup_hot["size"] = base_size
            dedup_samples.append(dedup_hot)

            spy.set_context(
                view="omnibar_cmd_btn_restore",
                theme=primary_theme,
                theme_mode="hot_switch",
                size=base_size,
                dpi_scale=1.0,
            )
            cmd_restore_samples.append(
                check_omnibar_cmd_btn_compact_restore(
                    win,
                    qapp,
                    theme=primary_theme,
                    theme_mode="hot_switch",
                    size_label=base_size,
                    dpi_scale=1.0,
                )
            )

            spy.set_context(view="tooltip_size_probe", theme=primary_theme, theme_mode="hot_switch", size=base_size, dpi_scale=1.0)
            tip_res = check_tooltip_size(win, qapp, dpi_scale=1.0)
            tip_res["theme"] = primary_theme
            tooltip_samples.append(tip_res)

            if measure_workspace_switch:
                ws_perf = measure_workspace_switch_latency(win, qapp, spy=spy)

            # Secondary standalone window Dual-Theme audit (CinemaPlayerWindow)
            if audit_secondary_windows or "cinema_player_window" in pages_list:
                cpw_res = audit_cinema_player_window(
                    qapp,
                    win.host,
                    themes=themes_list,
                    base_dir=dl_base / "cpw_state",
                    parent_window=win,
                    spy=spy,
                )
                secondary_windows_report["CinemaPlayerWindow"] = {
                    "instantiated": bool(cpw_res["instantiated"]),
                    "themes_audited": cpw_res["themes_audited"],
                    "inspected_widgets": cpw_res["inspected_widgets"],
                    "contrast_violations": len(cpw_res["contrast_violations"]),
                    "overlap_violations": len(cpw_res["overlap_violations"]),
                    "clip_violations": len(cpw_res["clip_violations"]),
                    "hex_leak_violations": len(cpw_res.get("hex_leak_violations", ())),
                }
                if not cpw_res["instantiated"]:
                    secondary_windows_report["CinemaPlayerWindow"]["reason"] = cpw_res.get("reason", "")
                else:
                    page_coverage["cinema_player_window"] = len(cpw_res["themes_audited"])
                contrast_items.extend(cpw_res["contrast_violations"])
                disabled_items.extend(cpw_res["disabled_contrast_items"])
                overlap_items.extend(cpw_res["overlap_violations"])
                clip_items.extend(cpw_res["clip_violations"])
                hex_leak_items.extend(cpw_res.get("hex_leak_violations", ()))

            # Audit ALL 4 responsive window sizes across representative multi-density pages
            size_pages = [
                p
                for p in ("capture", "transfers", "library", "discover", "cinema", "live", "music", "ebook_shelf", "ebook_sources", "control")
                if p in main_pages_list
            ] or main_pages_list[:4]
            studio_theme.apply(primary_theme, reduced_motion=True, motion_feel="reduced", app=qapp)
            _flush_events(qapp, 5)
            for sz in sizes_list:
                if sz == base_size:
                    continue
                sw, sh = _parse_size_label(sz)
                spy.set_context(view="resize", theme=primary_theme, theme_mode="hot_switch", size=sz, dpi_scale=1.0)
                win.resize(sw, sh)
                _flush_events(qapp, 6)
                for pg in size_pages:
                    spy.set_context(view=pg, theme=primary_theme, theme_mode="hot_switch", size=sz, dpi_scale=1.0)
                    target = _navigate_to_page(win, qapp, pg)
                    res = audit_widget_tree(
                        target,
                        page=pg,
                        theme=primary_theme,
                        theme_mode="hot_switch",
                        size_label=sz,
                        dpi_scale=1.0,
                    )
                    contrast_items.extend(res["contrast_violations"])
                    disabled_items.extend(res["disabled_contrast_items"])
                    overlap_items.extend(res["overlap_violations"])
                    clip_items.extend(res["clip_violations"])
                    left_edge_clip_items.extend(res.get("left_edge_clip_violations", ()))
                    hex_leak_items.extend(res.get("hex_leak_violations", ()))
                    if pg == "library":
                        b_res = check_library_stats_badge_clipping(
                            win,
                            theme=primary_theme,
                            theme_mode="hot_switch",
                            size_label=sz,
                            dpi_scale=1.0,
                        )
                        stats_badge_samples.append(b_res)
                        if b_res.get("checked") and not b_res.get("ok", True):
                            stats_badge_clip_items.append(b_res)
                    page_coverage[pg] = page_coverage.get(pg, 0) + 1

                sname = f"S23_size_{sz}_{primary_theme}.png"
                spath = out_path / sname
                if _capture_screenshot(win, spath):
                    screenshots.append(str(spath))
                    if screens_dir is not None:
                        shutil.copy2(spath, Path(screens_dir) / sname)
        finally:
            _dismiss_overlays(win, qapp)
            _shutdown_studio_window(qapp, win)
            spy.revoke_window(win)
    finally:
        rogue_items.extend(spy.violations)
        spy.close_captured_popups()
        spy.uninstall()

    # ------------------------------------------------------------------
    # Phase 3: Multi-DPI Scale Sampling (1.0, 1.25, 1.5, 2.0) in parallel workers
    # ------------------------------------------------------------------
    dpi_checks: list[dict[str, Any]] = []
    if run_dpi_subprocesses and dpi_list:
        dpi_work = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "s23_dpi_workers"
        dpi_work.mkdir(parents=True, exist_ok=True)
        main_for_dpi = [p for p in pages_list if p != "cinema_player_window"]
        dpi_pages = [p for p in DPI_PROBE_PAGES if p in main_for_dpi] or main_for_dpi[:3]
        with ThreadPoolExecutor(max_workers=min(4, len(dpi_list))) as pool:
            futs = {
                pool.submit(
                    _spawn_dpi_subprocess,
                    sc,
                    theme=primary_theme,
                    size_label=base_size,
                    pages=dpi_pages,
                    work_dir=dpi_work,
                    sizes=sizes_list,
                ): sc
                for sc in dpi_list
            }
            for fut in as_completed(futs):
                worker_res = fut.result()
                dpi_checks.append(worker_res["metrics"])
                contrast_items.extend(worker_res["contrast_violations"])
                disabled_items.extend(worker_res["disabled_contrast_items"])
                overlap_items.extend(worker_res["overlap_violations"])
                clip_items.extend(worker_res["clip_violations"])
                left_edge_clip_items.extend(worker_res.get("left_edge_clip_violations", ()))
                hex_leak_items.extend(worker_res.get("hex_leak_violations", ()))
                stats_badge_samples.extend(worker_res.get("library_stats_badge_samples", ()))
                stats_badge_clip_items.extend(worker_res.get("library_stats_badge_clip_violations", ()))
                rogue_items.extend(worker_res.get("rogue_popup_violations", ()))
                if isinstance(worker_res.get("tooltip_size"), dict) and worker_res["tooltip_size"]:
                    tooltip_samples.append(worker_res["tooltip_size"])
        dpi_checks.sort(key=lambda item: float(item["requested_scale"]))
    else:
        for sc in dpi_list:
            dpi_checks.append({"requested_scale": float(sc), "actual_dpr": float(sc), "skipped_subprocess": True})

    contrast_dedup = _dedupe_violations(contrast_items)
    disabled_dedup = _dedupe_violations(disabled_items)
    overlap_dedup = _dedupe_violations(overlap_items)
    clip_dedup = _dedupe_violations(clip_items)
    left_edge_dedup = _dedupe_violations(left_edge_clip_items)
    hex_leak_dedup = _dedupe_violations(hex_leak_items)
    stats_badge_clip_dedup = _dedupe_violations(stats_badge_clip_items)
    slider_jump_dedup = _dedupe_violations(slider_jump_violation_items)
    live_dedup_dedup = _dedupe_violations(live_dedup_violation_items)
    rogue_dedup = _dedupe_violations(rogue_items)
    all_violations = contrast_dedup + overlap_dedup + clip_dedup + hex_leak_dedup + rogue_dedup

    checked_dedup = [s for s in dedup_samples if s.get("checked")]
    omnibar_dedup_ok = all(bool(s.get("ok")) for s in checked_dedup) if checked_dedup else True
    checked_tooltips = [s for s in tooltip_samples if s.get("checked")]
    tooltip_size_ok = all(bool(s.get("ok")) for s in checked_tooltips) if checked_tooltips else True
    checked_stats_badge = [s for s in stats_badge_samples if s.get("checked")]
    library_stats_badge_ok = (
        len(stats_badge_clip_dedup) == 0 and all(bool(s.get("ok")) for s in checked_stats_badge)
        if checked_stats_badge
        else True
    )
    checked_cmd_restore = [s for s in cmd_restore_samples if s.get("checked")]
    omnibar_cmd_btn_restore_ok = (
        all(bool(s.get("ok")) for s in checked_cmd_restore) if checked_cmd_restore else True
    )
    slider_click_jump_ok = (
        len(slider_jump_dedup) == 0 and all(bool(s.get("ok")) for s in slider_jump_samples)
        if slider_jump_samples
        else True
    )
    checked_live_dedup = [s for s in live_dedup_samples if s.get("checked")]
    live_left_bottom_dedup_ok = (
        len(live_dedup_dedup) == 0 and all(bool(s.get("ok")) for s in checked_live_dedup)
        if checked_live_dedup
        else True
    )

    summary: dict[str, Any] = {
        "contrast_violations": len(contrast_dedup),
        "overlap_violations": len(overlap_dedup),
        "clip_violations": len(clip_dedup),
        "left_edge_clip_violations": len(left_edge_dedup),
        "hex_leak_violations": len(hex_leak_dedup),
        "library_stats_badge_clip_violations": len(stats_badge_clip_dedup),
        "library_stats_badge_ok": library_stats_badge_ok,
        "omnibar_cmd_btn_restore_ok": omnibar_cmd_btn_restore_ok,
        "slider_click_jump_violations": len(slider_jump_dedup),
        "slider_click_jump_ok": slider_click_jump_ok,
        "live_left_bottom_dedup_violations": len(live_dedup_dedup),
        "live_left_bottom_dedup_ok": live_left_bottom_dedup_ok,
        "disabled_contrast_count": len(disabled_dedup),
        "rogue_popups": len(rogue_dedup),
        "rogue_top_level_popups": len(rogue_dedup),
        "total_violations": len(all_violations),
        "omnibar_workspace_dedup": omnibar_dedup_ok,
        "tooltip_size_ok": tooltip_size_ok,
        "workspace_switch_p50_ms": float(ws_perf["p50_ms"]),
        "workspace_switch_p95_ms": float(ws_perf["p95_ms"]),
    }

    report: dict[str, Any] = {
        "schema_version": 2,
        "engine_version": "2.1",
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "themes": themes_list,
        "theme_modes_tested": ["cold_start", "hot_switch"],
        "sizes": sizes_list,
        "dpi_scales": dpi_list,
        "pages_audited": pages_list,
        "page_visit_counts": page_coverage,
        "secondary_windows": secondary_windows_report,
        "summary": summary,
        "contrast_violations": len(contrast_dedup),
        "overlap_violations": len(overlap_dedup),
        "clip_violations": len(clip_dedup),
        "left_edge_clip_violations": len(left_edge_dedup),
        "left_edge_clip_items": left_edge_dedup,
        "hex_leak_violations": len(hex_leak_dedup),
        "hex_leak_items": hex_leak_dedup,
        "library_stats_badge_clip_violations": len(stats_badge_clip_dedup),
        "library_stats_badge_clip_items": stats_badge_clip_dedup,
        "library_stats_badge_ok": library_stats_badge_ok,
        "library_stats_badge_details": {
            "ok": library_stats_badge_ok,
            "checked_count": len(checked_stats_badge),
            "sizes_checked": sorted({str(s.get("size", "")) for s in checked_stats_badge if s.get("size")}),
            "dpi_scales_checked": sorted({float(s.get("dpi_scale", 1.0)) for s in checked_stats_badge}),
            "samples": stats_badge_samples,
        },
        "omnibar_cmd_btn_restore_ok": omnibar_cmd_btn_restore_ok,
        "omnibar_cmd_btn_restore_details": {
            "ok": omnibar_cmd_btn_restore_ok,
            "checked_count": len(checked_cmd_restore),
            "samples": cmd_restore_samples,
        },
        "slider_click_jump_violations": len(slider_jump_dedup),
        "slider_click_jump_items": slider_jump_dedup,
        "slider_click_jump_ok": slider_click_jump_ok,
        "slider_click_jump_details": {
            "ok": slider_click_jump_ok,
            "checked_count": len(slider_jump_samples),
            "pages_checked": sorted({str(s.get("page", "")) for s in slider_jump_samples if s.get("page")}),
            "samples": slider_jump_samples,
        },
        "live_left_bottom_dedup_violations": len(live_dedup_dedup),
        "live_left_bottom_dedup_items": live_dedup_dedup,
        "live_left_bottom_dedup_ok": live_left_bottom_dedup_ok,
        "live_left_bottom_dedup_details": {
            "ok": live_left_bottom_dedup_ok,
            "checked_count": len(checked_live_dedup),
            "samples": live_dedup_samples,
        },
        "omnibar_workspace_dedup": omnibar_dedup_ok,
        "omnibar_workspace_dedup_details": {
            "ok": omnibar_dedup_ok,
            "checked_count": len(checked_dedup),
            "samples": dedup_samples,
        },
        "tooltip_size_ok": tooltip_size_ok,
        "tooltip_size_details": {
            "ok": tooltip_size_ok,
            "samples": tooltip_samples,
        },
        "workspace_switch_p50_ms": float(ws_perf["p50_ms"]),
        "workspace_switch_p95_ms": float(ws_perf["p95_ms"]),
        "workspace_switch_metrics": ws_perf,
        "rogue_top_level_popups": len(rogue_dedup),
        "rogue_popups": len(rogue_dedup),
        "disabled_contrast_count": len(disabled_dedup),
        "rogue_popup_violations": rogue_dedup,
        "violations": all_violations,
        "disabled_contrast_items": disabled_dedup,
        "dpi_checks": dpi_checks,
        "screenshots": screenshots,
        "fail_on_rogue_popups": bool(fail_on_rogue_popups),
        "fail_on_v115_regressions": bool(fail_on_v115_regressions),
        "fail_on_v140_regressions": bool(fail_on_v140_regressions),
        "fail_on_v150_regressions": bool(fail_on_v150_regressions),
        "fail_on_hex_leaks": bool(fail_on_hex_leaks),
    }

    report_file = out_path / "visual-audit-report.json"
    report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# Safe Process Exit (avoids Windows QtWebEngine DLL detach crash after clean shutdown)
# ---------------------------------------------------------------------------
def _safe_exit(code: int) -> None:
    sys.stdout.flush()
    sys.stderr.flush()
    has_webengine = any(
        mod_name in sys.modules
        for mod_name in ("PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets")
    )
    if sys.platform == "win32" and has_webengine:
        try:
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        except RuntimeError as exc:
            _LOG.debug("DeferredDelete flush skipped during safe exit: %s", exc)
        try:
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
            k32.TerminateProcess(k32.GetCurrentProcess(), int(code) & 0xFFFFFFFF)
        except (OSError, AttributeError, ValueError) as exc:
            _LOG.debug("TerminateProcess failed, falling back to os._exit: %s", exc)
        os._exit(code)
    raise SystemExit(code)


def _build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="COZONE Studio Dual-Theme x 4-Size x 4-DPI Automated Visual Contrast, Clipping & Hex-Leak Audit Engine"
    )
    ap.add_argument("--out-dir", type=Path, help="Output directory for visual-audit-report.json and PNG screenshots.")
    ap.add_argument("--screens-dir", type=Path, default=None, help="Optional extra directory to mirror S23_*.png screenshots.")
    ap.add_argument("--themes", type=str, default=",".join(ALL_THEMES), help="Comma-separated themes to audit.")
    ap.add_argument("--sizes", type=str, default=",".join(ALL_SIZES), help="Comma-separated WxH sizes to audit.")
    ap.add_argument("--dpi-scales", type=str, default=",".join(str(x) for x in ALL_DPI_SCALES), help="Comma-separated DPI scales.")
    ap.add_argument("--pages", type=str, default=",".join(ALL_PAGES), help="Comma-separated studio pages to audit.")
    ap.add_argument("--no-dpi-subprocesses", action="store_true", help="Skip spawning per-DPI child processes.")
    ap.add_argument(
        "--fail-on-rogue-popups",
        action="store_true",
        help="Return non-zero exit code if any unauthorized top-level popup is detected.",
    )
    ap.add_argument(
        "--fail-on-v115-regressions",
        action="store_true",
        help="Return non-zero exit code if omnibar_workspace_dedup, left_edge_clip_violations, or tooltip_size_ok fails.",
    )
    ap.add_argument(
        "--fail-on-v140-regressions",
        action="store_true",
        help="Return non-zero exit code if page_library.stats_badge clips horizontally or OmniBar.cmd_btn fails compact restore.",
    )
    ap.add_argument(
        "--fail-on-v150-regressions",
        action="store_true",
        help="Return non-zero exit code if any visible horizontal QSlider lacks 70% click-to-jump or LiveHubPage renders duplicate left-bottom Play/Stop buttons.",
    )
    ap.add_argument(
        "--fail-on-hex-leaks",
        action="store_true",
        help="Return non-zero exit code if any cross-theme QSS/text hex leak is detected.",
    )
    ap.add_argument("--dpi-worker", type=float, default=None, help=argparse.SUPPRESS)
    ap.add_argument("--dpi-result", type=Path, default=None, help=argparse.SUPPRESS)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    # FIRST LOCK: refuse real user APPDATA / LOCALAPPDATA before touching Qt or StudioWindow
    try:
        assert_sandbox_env()
    except SandboxViolationError as exc:
        print(f"[S23 SANDBOX BLOCKED] {exc}", file=sys.stderr)
        return 2

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    args = _build_arg_parser().parse_args(argv)

    themes = [s.strip() for s in args.themes.split(",") if s.strip()]
    sizes = [s.strip() for s in args.sizes.split(",") if s.strip()]
    dpi_scales = [float(s.strip()) for s in args.dpi_scales.split(",") if s.strip()]
    pages = [s.strip() for s in args.pages.split(",") if s.strip()]

    if args.dpi_worker is not None:
        if args.dpi_result is None:
            print("--dpi-result is required with --dpi-worker", file=sys.stderr)
            return 2
        worker_base_size = "1260x830" if "1260x830" in sizes else (sizes[0] if sizes else "1260x830")
        _run_dpi_worker_in_process(
            args.dpi_worker,
            theme=themes[0] if themes else "obsidian",
            size_label=worker_base_size,
            pages=pages,
            result_path=args.dpi_result,
            sizes=sizes or [worker_base_size],
        )
        return 0

    if args.out_dir is None:
        print("--out-dir is required", file=sys.stderr)
        return 2

    report = run_visual_audit(
        out_dir=args.out_dir,
        screens_dir=args.screens_dir,
        themes=themes,
        sizes=sizes,
        dpi_scales=dpi_scales,
        pages=pages,
        run_dpi_subprocesses=not args.no_dpi_subprocesses,
        fail_on_rogue_popups=bool(args.fail_on_rogue_popups),
        fail_on_v115_regressions=bool(args.fail_on_v115_regressions),
        fail_on_v140_regressions=bool(args.fail_on_v140_regressions),
        fail_on_v150_regressions=bool(args.fail_on_v150_regressions),
        fail_on_hex_leaks=bool(args.fail_on_hex_leaks),
    )
    rogue_cnt = int(report.get("summary", {}).get("rogue_popups", 0))
    left_edge_cnt = int(report.get("left_edge_clip_violations", 0))
    hex_leak_cnt = int(report.get("hex_leak_violations", 0))
    stats_badge_clip_cnt = int(report.get("library_stats_badge_clip_violations", 0))
    cmd_restore_ok = report.get("omnibar_cmd_btn_restore_ok", True)
    slider_jump_cnt = int(report.get("slider_click_jump_violations", 0))
    live_dedup_cnt = int(report.get("live_left_bottom_dedup_violations", 0))
    dedup_ok = report.get("omnibar_workspace_dedup", True)
    tip_ok = report.get("tooltip_size_ok", True)
    ws_p95 = report.get("workspace_switch_p95_ms", 0.0)
    print(
        f"[S23 AUDIT 2.1] themes={len(report['themes'])} sizes={len(report['sizes'])} "
        f"dpi={len(report['dpi_scales'])} pages={len(report['pages_audited'])} "
        f"contrast={report['contrast_violations']} overlap={report['overlap_violations']} "
        f"clip={report['clip_violations']} left_edge_clip={left_edge_cnt} "
        f"hex_leaks={hex_leak_cnt} stats_badge_clip={stats_badge_clip_cnt} "
        f"cmd_btn_restore={cmd_restore_ok} slider_jump_viol={slider_jump_cnt} "
        f"live_dedup_viol={live_dedup_cnt} omnibar_dedup={dedup_ok} tooltip_ok={tip_ok} "
        f"ws_p95_ms={ws_p95} rogue_popups={rogue_cnt} "
        f"disabled_low_contrast={report['disabled_contrast_count']} "
        f"screenshots={len(report['screenshots'])} elapsed={report['elapsed_seconds']}s"
    )
    if args.fail_on_rogue_popups and rogue_cnt > 0:
        print(
            f"[S08 ROGUE POPUP GATE FAILED] {rogue_cnt} unauthorized top-level popup(s) captured.",
            file=sys.stderr,
        )
        return 1
    if args.fail_on_hex_leaks and hex_leak_cnt > 0:
        print(
            f"[S24 HEX LEAK GATE FAILED] {hex_leak_cnt} cross-theme hex leak(s) detected.",
            file=sys.stderr,
        )
        return 1
    if args.fail_on_v115_regressions:
        v115_failures = evaluate_v115_regressions(report)
        if v115_failures:
            print(
                "[S30 V1.1.5 REGRESSION GATE FAILED] " + "; ".join(v115_failures),
                file=sys.stderr,
            )
            return 1
    if args.fail_on_v140_regressions:
        v140_failures = evaluate_v140_regressions(report)
        if v140_failures:
            print(
                "[D23 V1.4.0 REGRESSION GATE FAILED] " + "; ".join(v140_failures),
                file=sys.stderr,
            )
            return 1
    if args.fail_on_v150_regressions:
        v150_failures = evaluate_v150_regressions(report)
        if v150_failures:
            print(
                "[E23 V1.5.0 REGRESSION GATE FAILED] " + "; ".join(v150_failures),
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    _safe_exit(main())

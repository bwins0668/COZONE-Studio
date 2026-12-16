"""COZONE Studio v1.1.6 Music Hall, HiFi Console & Read-Only Hardware Audit Harness.

Drives a real offscreen ``StudioWindow`` navigated to the Music workspace
(``MusicHubPage`` 5-layer Dynamic Music Hall, HiFi Acoustic Console, Immersive
Album Detail View with bilingual synced lyrics, and Now-Playing Stage) across:

- 4 themes: ``obsidian``, ``midnight``, ``alabaster``, ``paper``
- 4 window sizes: ``940x620``, ``1100x700``, ``1260x830``, ``1440x900``
- 4 DPI scales: ``1.0``, ``1.25``, ``1.5``, ``2.0`` (dedicated ``QT_SCALE_FACTOR``
  subprocesses + scaled font-metric zero-clip checks)

Also provides a strictly **100% read-only** Windows CoreAudio / WASAPI endpoint
capability probe (``IAudioClient::IsFormatSupported`` + ``GetMixFormat`` only;
never initializes or starts an audible render stream) paired with a pure-Python
DoP v1.1 DSD64/DSD128 framing self-verification.

CLI:
    python -B -X utf8 tools/music_hifi_visual_audit.py --out-dir <dir>
    python -B -X utf8 tools/music_hifi_visual_audit.py --probe-hardware <json_out>
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import studio_visual_audit as sva  # noqa: E402
from tools.studio_visual_audit import (  # noqa: E402
    ALL_DPI_SCALES,
    ALL_SIZES,
    ALL_THEMES,
    WCAG_LARGE_MIN_RATIO,
    WCAG_NORMAL_MIN_RATIO,
    SandboxViolationError,
    UnauthorizedPopupSpy,
    assert_sandbox_env,
    color_to_hex,
    contrast_ratio,
)

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QLinearGradient, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QHeaderView,
    QLineEdit,
    QStackedLayout,
    QWidget,
)

# ---------------------------------------------------------------------------
# Constants & Static Music Module Inventory
# ---------------------------------------------------------------------------
MUSIC_STUDIO_MODULES: tuple[str, ...] = (
    "cozone/gui/studio/page_music.py",
    "cozone/gui/studio/music_home_view.py",
    "cozone/gui/studio/music_hero_carousel.py",
    "cozone/gui/studio/music_for_you_section.py",
    "cozone/gui/studio/music_genre_matrix.py",
    "cozone/gui/studio/music_shelf_cards.py",
    "cozone/gui/studio/music_hifi_bar_widget.py",
    "cozone/gui/studio/music_detail_view.py",
    "cozone/gui/studio/hifi_console_view.py",
    "cozone/gui/studio/page_cnhifi.py",
)

SCREENSHOT_SIZE: str = "1280x820"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")

# Intentional 3D layered cover-flow overlap pairs inside heroCarouselStage
_INTENTIONAL_HERO_STAGE_PAIRS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"heroLeftPeek", "heroCenterCard"}),
        frozenset({"heroRightPeek", "heroCenterCard"}),
        frozenset({"heroLeftPeek", "heroPrevBtn"}),
        frozenset({"heroRightPeek", "heroNextBtn"}),
    }
)


# ---------------------------------------------------------------------------
# Static Guards: Zero #hex QSS Literals & Tooltip <= 20 Non-Whitespace Chars
# ---------------------------------------------------------------------------
def _docstring_nodes(tree: ast.Module) -> set[ast.AST]:
    docs: set[ast.AST] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            docs.add(node.body[0].value)
    return docs


def _authored_tooltip_text(node: ast.AST, str_vars: Mapping[str, ast.AST]) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_authored_tooltip_text(part, str_vars) for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _authored_tooltip_text(node.left, str_vars) + _authored_tooltip_text(node.right, str_vars)
    if isinstance(node, ast.Name) and node.id in str_vars:
        return _authored_tooltip_text(str_vars[node.id], {})
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return re.sub(r"\{[^{}]*\}", "", _authored_tooltip_text(node.func.value, str_vars))
    return ""


def audit_static_music_guards(
    repo_root: Path = REPO_ROOT,
    modules: Sequence[str] = MUSIC_STUDIO_MODULES,
) -> dict[str, Any]:
    """Verify 0 hardcoded #hex literals and all tooltips <= 20 non-whitespace chars across Studio music modules."""
    hex_violations: list[dict[str, Any]] = []
    tooltip_violations: list[dict[str, Any]] = []
    files_checked: list[str] = []

    for rel in modules:
        path = Path(repo_root) / rel
        if not path.is_file():
            continue
        files_checked.append(rel)
        src = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(src)
        docs = _docstring_nodes(tree)

        # 1. Zero #hex string literals
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docs:
                m = HEX_LITERAL_RE.search(node.value)
                if m:
                    hex_violations.append(
                        {
                            "kind": "static_hex_literal",
                            "file": rel,
                            "line": int(getattr(node, "lineno", 0)),
                            "match": m.group(0),
                            "snippet": node.value[:80],
                        }
                    )

        # 2. All setToolTip(...) / QToolTip.showText(...) <= 20 non-whitespace chars
        str_vars: dict[str, ast.AST] = {
            target.id: n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Assign)
            for target in n.targets
            if isinstance(target, ast.Name)
            and isinstance(n.value, ast.Constant)
            and isinstance(n.value.value, str)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            method = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
            if method == "setToolTip":
                expr = node.args[-1]
            elif (
                method == "showText"
                and isinstance(func, ast.Attribute)
                and ast.unparse(func.value) == "QToolTip"
                and len(node.args) >= 2
            ):
                expr = node.args[1]
            else:
                continue
            raw_text = _authored_tooltip_text(expr, str_vars)
            visible = re.sub(r"<[^<>]*>", "", raw_text)
            compact = re.sub(r"\s+", "", visible)
            if len(compact) > 20:
                tooltip_violations.append(
                    {
                        "kind": "tooltip_too_long",
                        "file": rel,
                        "line": int(getattr(node, "lineno", 0)),
                        "length": len(compact),
                        "text": raw_text[:80],
                    }
                )

    return {
        "files_checked": files_checked,
        "hex_violations": hex_violations,
        "tooltip_violations": tooltip_violations,
        "hex_violation_count": len(hex_violations),
        "tooltip_violation_count": len(tooltip_violations),
    }


def audit_runtime_tooltips(
    root: QWidget,
    *,
    page: str,
    visible_widgets: Sequence[QWidget] | None = None,
) -> list[dict[str, Any]]:
    """Verify every visible widget's authored UI tooltip stays <= 20 non-whitespace chars.

    Dynamic data previews on elided data labels (full ``http(s)://`` URLs) are
    excluded here, mirroring ``tests/test_v091_copy_guard.py``'s authored-copy contract.
    """
    from PySide6.QtWidgets import QLabel

    widgets = list(visible_widgets) if visible_widgets is not None else sva._walk_visible_widgets(root)
    violations: list[dict[str, Any]] = []
    for w in widgets:
        try:
            tip = str(w.toolTip() or "").strip()
        except RuntimeError:
            continue
        if not tip:
            continue
        if isinstance(w, QLabel) and tip.lower().startswith(("http://", "https://")):
            continue
        visible = re.sub(r"<[^<>]*>", "", tip)
        compact = re.sub(r"\s+", "", visible)
        if len(compact) > 20:
            violations.append(
                {
                    "kind": "runtime_tooltip_too_long",
                    "page": page,
                    "widget_class": type(w).__name__,
                    "objectName": sva._widget_object_label(w),
                    "length": len(compact),
                    "text": tip[:80],
                }
            )
    return violations


# ---------------------------------------------------------------------------
# Curated Card Cover Uniqueness & Anti-Stale Audit
# ---------------------------------------------------------------------------
def _pixmap_fingerprint(pix: QPixmap) -> str:
    img = pix.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    if img.isNull() or img.width() <= 0 or img.height() <= 0:
        return ""
    small = img.scaled(24, 24, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    ptr = small.constBits()
    raw = bytes(ptr[: small.sizeInBytes()])
    import hashlib

    return hashlib.sha256(raw).hexdigest()


def audit_curated_covers(page_music: Any | None = None) -> dict[str, Any]:
    """Verify 0 duplicate/stale chart cover URLs across all curated cards and unique rendered covers."""
    from cozone.core import free_music_hub as fmh
    from cozone.core.music_artwork import is_stale_duplicate_chart_cover

    stale_violations: list[dict[str, Any]] = []
    duplicate_violations: list[dict[str, Any]] = []
    cards: list[tuple[str, Any]] = []

    for c in getattr(fmh, "_CURATED_CARDS", ()):
        cards.append(("curated_cards", c))
    for c in getattr(fmh, "_CURATED_PODCASTS", ()):
        cards.append(("curated_podcasts", c))

    if page_music is not None:
        model = getattr(page_music, "album_model", None)
        if model is not None and hasattr(model, "rowCount"):
            for row in range(int(model.rowCount())):
                idx = model.index(row, 0)
                item = idx.data(int(Qt.ItemDataRole.UserRole) + 1) or idx.data(int(Qt.ItemDataRole.UserRole))
                if item is not None:
                    cards.append(("music_hub_model", item))

    seen_url_to_card: dict[str, tuple[str, str]] = {}
    unique_card_ids: set[str] = set()
    non_empty_url_count = 0

    for origin, card in cards:
        cid = str(getattr(card, "card_id", "") or getattr(card, "title", "") or "").strip()
        if cid:
            unique_card_ids.add(cid)
        url = str(getattr(card, "cover_url", "") or "").strip()
        if not url:
            continue
        non_empty_url_count += 1
        if is_stale_duplicate_chart_cover(url):
            stale_violations.append(
                {
                    "kind": "stale_cover_url",
                    "origin": origin,
                    "card_id": cid,
                    "cover_url": url[:160],
                }
            )
        prev = seen_url_to_card.get(url)
        if prev is not None and prev[1] != cid:
            duplicate_violations.append(
                {
                    "kind": "duplicate_cover_url",
                    "origin": origin,
                    "card_id": cid,
                    "duplicate_of_card_id": prev[1],
                    "cover_url": url[:160],
                }
            )
        else:
            seen_url_to_card[url] = (origin, cid)

    # Also verify that live MusicHubPage editorial fallback produces unique artwork per card
    rendered_duplicates: list[dict[str, Any]] = []
    rendered_checked = 0
    if page_music is not None and callable(getattr(page_music, "_resolve_shelf_card_pixmap", None)):
        seen_fp: dict[str, str] = {}
        seen_ids: set[str] = set()
        for origin, card in cards:
            if origin != "curated_cards":
                continue
            cid = str(getattr(card, "card_id", "") or "").strip()
            if not cid or cid in seen_ids:
                continue
            seen_ids.add(cid)
            if len(seen_ids) > 16:
                break
            pm = page_music._resolve_shelf_card_pixmap(card, dpr=1.0)
            if pm is None or pm.isNull():
                rendered_duplicates.append(
                    {
                        "kind": "blank_rendered_cover",
                        "card_id": cid,
                    }
                )
                continue
            rendered_checked += 1
            fp = _pixmap_fingerprint(pm)
            if fp in seen_fp:
                rendered_duplicates.append(
                    {
                        "kind": "duplicate_rendered_cover",
                        "card_id": cid,
                        "duplicate_of_card_id": seen_fp[fp],
                    }
                )
            else:
                seen_fp[fp] = cid

    all_cover_violations = stale_violations + duplicate_violations + rendered_duplicates
    return {
        "curated_cards_checked": len(unique_card_ids),
        "non_empty_cover_urls": non_empty_url_count,
        "rendered_editorial_checked": rendered_checked,
        "stale_cover_violations": stale_violations,
        "duplicate_cover_violations": duplicate_violations,
        "rendered_cover_violations": rendered_duplicates,
        "violations": all_cover_violations,
        "violation_count": len(all_cover_violations),
    }


# ---------------------------------------------------------------------------
# Gradient-Aware & 3D-Stage-Aware Music Widget Tree Auditor
# ---------------------------------------------------------------------------
def _enclosing_hero_center_card(widget: QWidget) -> QWidget | None:
    cur: QWidget | None = widget.parentWidget()
    while cur is not None:
        if type(cur).__name__ == "_HeroCenterCard" or cur.objectName() == "heroCenterCard":
            return cur
        cur = cur.parentWidget()
    return None


def _resolve_music_effective_backgrounds(
    widget: QWidget,
    *,
    subcontrol: str = "",
    grab_cache: dict[int, QImage] | None = None,
) -> list[QColor]:
    """Resolve effective background color(s) for ``widget``.

    For transparent labels laid over a custom-painted ambient gradient card
    (``_HeroCenterCard``), evaluates ALL rendered gradient stops so WCAG contrast
    is strictly verified against the worst-case stop without sparse-sampling
    glyph ink as background.
    """
    hero_card = _enclosing_hero_center_card(widget)
    if hero_card is not None:
        chain = sva._ancestor_chain(widget)
        own_decls = sva._resolve_widget_qss_decls(widget, chain, subcontrol=subcontrol)
        own_bg_raw = own_decls.get("background-color") or own_decls.get("background")
        own_bg = sva.parse_qss_color(own_bg_raw) if own_bg_raw is not None else None
        if own_bg is None or not own_bg.isValid() or own_bg.alpha() <= 0:
            amb = getattr(hero_card, "_ambient", None)
            if isinstance(amb, Mapping):
                stops = [
                    amb[k]
                    for k in ("stop_left", "stop_mid", "stop_right", "worst_glow_bg")
                    if k in amb and isinstance(amb[k], QColor) and amb[k].isValid()
                ]
                if stops:
                    return [QColor(c.red(), c.green(), c.blue(), 255) for c in stops]

    bg = sva.resolve_effective_background(widget, subcontrol=subcontrol, grab_cache=grab_cache)
    return [bg]


def _audit_hero_stage_invariants(
    root: QWidget,
    *,
    page: str,
    theme: str,
    theme_mode: str,
    size_label: str,
    dpi_scale: float,
) -> list[dict[str, Any]]:
    """Verify geometric invariants inside the intentional 3D cover-flow ``heroCarouselStage``."""
    violations: list[dict[str, Any]] = []
    for stage in root.findChildren(QWidget, "heroCarouselStage"):
        if not sva._is_effectively_visible(stage):
            continue
        stage_rect = stage.rect()
        center = stage.findChild(QWidget, "heroCenterCard")
        left_peek = stage.findChild(QWidget, "heroLeftPeek")
        right_peek = stage.findChild(QWidget, "heroRightPeek")
        prev_btn = stage.findChild(QWidget, "heroPrevBtn")
        next_btn = stage.findChild(QWidget, "heroNextBtn")

        if center is not None and sva._is_effectively_visible(center):
            cr = center.geometry()
            if cr.left() < -2 or cr.right() > stage_rect.right() + 2 or cr.top() < -2 or cr.bottom() > stage_rect.bottom() + 2:
                violations.append(
                    {
                        "kind": "overlap",
                        "page": page,
                        "theme": theme,
                        "theme_mode": theme_mode,
                        "size": size_label,
                        "dpi_scale": dpi_scale,
                        "container_class": type(stage).__name__,
                        "container_objectName": "heroCarouselStage",
                        "widget_class": type(center).__name__,
                        "objectName": "heroCenterCard",
                        "other_widget_class": "QWidget",
                        "other_objectName": "heroCarouselStage:bounds",
                        "rect_a": [cr.x(), cr.y(), cr.width(), cr.height()],
                        "rect_b": [0, 0, stage_rect.width(), stage_rect.height()],
                        "overlap_rect": [cr.x(), cr.y(), cr.width(), cr.height()],
                        "overlap_area": 0,
                    }
                )
            # Nav arrows must never obscure hero copy or CTA buttons inside center card
            for nav in (prev_btn, next_btn):
                if nav is None or not sva._is_effectively_visible(nav):
                    continue
                nr = nav.geometry()
                for child_name in ("heroTitleLabel", "heroSubtitleLabel", "heroPlayBtn", "heroOpenBtn"):
                    sub = center.findChild(QWidget, child_name)
                    if sub is None or not sva._is_effectively_visible(sub):
                        continue
                    sub_tl = sub.mapTo(stage, QPoint(0, 0))
                    sr = QRect(sub_tl, sub.size())
                    inter = nr.intersected(sr)
                    if inter.width() >= 2 and inter.height() >= 2:
                        violations.append(
                            {
                                "kind": "overlap",
                                "page": page,
                                "theme": theme,
                                "theme_mode": theme_mode,
                                "size": size_label,
                                "dpi_scale": dpi_scale,
                                "container_class": type(stage).__name__,
                                "container_objectName": "heroCarouselStage",
                                "widget_class": type(nav).__name__,
                                "objectName": nav.objectName(),
                                "other_widget_class": type(sub).__name__,
                                "other_objectName": child_name,
                                "rect_a": [nr.x(), nr.y(), nr.width(), nr.height()],
                                "rect_b": [sr.x(), sr.y(), sr.width(), sr.height()],
                                "overlap_rect": [inter.x(), inter.y(), inter.width(), inter.height()],
                                "overlap_area": int(inter.width() * inter.height()),
                            }
                        )

        # Left peek and right peek must never collide with each other
        if (
            left_peek is not None
            and right_peek is not None
            and sva._is_effectively_visible(left_peek)
            and sva._is_effectively_visible(right_peek)
        ):
            inter_lr = left_peek.geometry().intersected(right_peek.geometry())
            if inter_lr.width() >= 2 and inter_lr.height() >= 2:
                violations.append(
                    {
                        "kind": "overlap",
                        "page": page,
                        "theme": theme,
                        "theme_mode": theme_mode,
                        "size": size_label,
                        "dpi_scale": dpi_scale,
                        "container_class": type(stage).__name__,
                        "container_objectName": "heroCarouselStage",
                        "widget_class": type(left_peek).__name__,
                        "objectName": "heroLeftPeek",
                        "other_widget_class": type(right_peek).__name__,
                        "other_objectName": "heroRightPeek",
                        "rect_a": list(left_peek.geometry().getRect()),
                        "rect_b": list(right_peek.geometry().getRect()),
                        "overlap_rect": list(inter_lr.getRect()),
                        "overlap_area": int(inter_lr.width() * inter_lr.height()),
                    }
                )
    return violations


def audit_music_widget_tree(
    root: QWidget,
    *,
    page: str,
    theme: str,
    theme_mode: str,
    size_label: str,
    dpi_scale: float,
) -> dict[str, Any]:
    """Audit contrast, vertical clipping, sibling overlaps, left-edge clipping, and tooltips on ``root``."""
    contrast_violations: list[dict[str, Any]] = []
    disabled_contrast_items: list[dict[str, Any]] = []
    overlap_violations: list[dict[str, Any]] = []
    clip_violations: list[dict[str, Any]] = []

    visible_widgets = sva._walk_visible_widgets(root)
    inspected_text_widgets = 0
    grab_cache: dict[int, QImage] = {}

    for w in visible_widgets:
        if not isinstance(w, sva.TEXT_WIDGET_TYPES):
            continue
        if isinstance(w, QLineEdit) and w.objectName().startswith("qt_"):
            continue
        text = sva._widget_readable_text(w)
        if not text:
            continue
        inspected_text_widgets += 1

        subcontrol = "section" if isinstance(w, QHeaderView) else ""
        bgs = _resolve_music_effective_backgrounds(w, subcontrol=subcontrol, grab_cache=grab_cache)

        # Evaluate WCAG 2.1 contrast against the worst-case background stop
        worst_ratio = 999.0
        worst_fg = QColor("#ffffff")
        worst_bg = bgs[0]
        for cand_bg in bgs:
            cand_fg = sva.resolve_effective_foreground(w, cand_bg, subcontrol=subcontrol)
            r = contrast_ratio(cand_fg, cand_bg)
            if r < worst_ratio:
                worst_ratio = r
                worst_fg = cand_fg
                worst_bg = cand_bg

        ratio = round(worst_ratio, 2)
        font_pt, is_bold = sva._widget_font_pt(w)
        is_large = font_pt >= 18.0 or (is_bold and font_pt >= 14.0)
        threshold = WCAG_LARGE_MIN_RATIO if is_large else WCAG_NORMAL_MIN_RATIO
        enabled = bool(w.isEnabled())
        obj_name = sva._widget_object_label(w)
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
                "fg": color_to_hex(worst_fg),
                "bg": color_to_hex(worst_bg),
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

    # Sibling overlap detection (strict everywhere; explicit geometric invariants for 3D heroCarouselStage)
    for container in visible_widgets:
        if isinstance(container, sva._INTENTIONAL_OVERLAP_CONTAINER_TYPES):
            continue
        lay = container.layout()
        if isinstance(lay, QStackedLayout):
            continue
        c_name = container.objectName().strip()
        direct_kids = [
            c
            for c in container.children()
            if isinstance(c, QWidget)
            and sva._is_effectively_visible(c)
            and not sva._is_intentional_overlay_widget(c)
        ]
        if len(direct_kids) < 2:
            continue

        n_kids = len(direct_kids)
        for i in range(n_kids):
            a = direct_kids[i]
            ra: QRect = a.geometry()
            for j in range(i + 1, n_kids):
                b = direct_kids[j]
                if c_name == "heroCarouselStage":
                    pair_names = frozenset({a.objectName().strip(), b.objectName().strip()})
                    if pair_names in _INTENTIONAL_HERO_STAGE_PAIRS:
                        continue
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
                            "container_objectName": sva._widget_object_label(container),
                            "widget_class": type(a).__name__,
                            "objectName": sva._widget_object_label(a),
                            "other_widget_class": type(b).__name__,
                            "other_objectName": sva._widget_object_label(b),
                            "rect_a": [ra.x(), ra.y(), ra.width(), ra.height()],
                            "rect_b": [rb.x(), rb.y(), rb.width(), rb.height()],
                            "overlap_rect": [inter.x(), inter.y(), inter.width(), inter.height()],
                            "overlap_area": int(inter.width() * inter.height()),
                        }
                    )

    overlap_violations.extend(
        _audit_hero_stage_invariants(
            root,
            page=page,
            theme=theme,
            theme_mode=theme_mode,
            size_label=size_label,
            dpi_scale=dpi_scale,
        )
    )

    left_edge_clip_violations = sva.audit_left_edge_clipping(
        root,
        page=page,
        theme=theme,
        theme_mode=theme_mode,
        size_label=size_label,
        dpi_scale=dpi_scale,
        visible_widgets=visible_widgets,
    )

    tooltip_violations = audit_runtime_tooltips(root, page=page, visible_widgets=visible_widgets)

    return {
        "inspected_widgets": len(visible_widgets),
        "inspected_text_widgets": inspected_text_widgets,
        "contrast_violations": contrast_violations,
        "disabled_contrast_items": disabled_contrast_items,
        "overlap_violations": overlap_violations,
        "clip_violations": clip_violations,
        "left_edge_clip_violations": left_edge_clip_violations,
        "tooltip_violations": tooltip_violations,
    }


# ---------------------------------------------------------------------------
# Scaled Font-Metric Checks (100% / 125% / 150% / 200%)
# ---------------------------------------------------------------------------
def audit_scaled_font_metrics(
    page_music: Any,
    app: QApplication,
    scales: Sequence[float] = ALL_DPI_SCALES,
) -> dict[str, Any]:
    """Verify shelf cards, bottom HiFi pill, and genre cards remain zero-clip at 100%-200% font scales."""
    from cozone.gui.studio.music_shelf_cards import compute_card_metrics

    pill = getattr(page_music, "hifi_pill", None)
    orig_pill_font = QFont(pill.font()) if pill is not None else None
    orig_pill_state = dict(pill.signal_state) if pill is not None and hasattr(pill, "signal_state") else None
    samples: list[dict[str, Any]] = []
    clip_violations: list[dict[str, Any]] = []

    try:
        for sc in scales:
            pt = round(9.5 * float(sc), 2)
            f = QFont(app.font())
            f.setPointSizeF(pt)
            metrics = compute_card_metrics(176, title_font=f)
            card_ok = (
                metrics.badge_height >= 24
                and metrics.title_rect.height() >= 2 * metrics.title_line_spacing + 6
                and metrics.subtitle_rect.height() >= metrics.sub_line_spacing + 4
                and metrics.subtitle_rect.bottom() <= metrics.card_h - 8
            )
            if not card_ok:
                clip_violations.append(
                    {
                        "kind": "clip",
                        "page": "music_shelf_card_metrics",
                        "theme": "all",
                        "theme_mode": "font_scale",
                        "size": "card_176",
                        "dpi_scale": float(sc),
                        "widget_class": "MusicShelfCardDelegate",
                        "objectName": "musicShelfCard",
                        "text": f"pt={pt}",
                        "contents_height": int(metrics.title_rect.height()),
                        "font_height": int(metrics.title_line_spacing * 2 + 6),
                        "deficit_px": max(0, int(metrics.title_line_spacing * 2 + 6 - metrics.title_rect.height())),
                        "enabled": True,
                    }
                )

            pill_ok = True
            pill_details: dict[str, Any] = {}
            if pill is not None:
                pill.setFont(f)
                pill.set_signal_state("wasapi_exclusive", True, sample_rate=192000, bit_depth=24)
                sva._flush_events(app, 2)
                pill_details = dict(pill.verify_no_clip())
                pill_ok = all(bool(v) for v in pill_details.values())
                if not pill_ok:
                    fm = QFontMetrics(pill.font())
                    clip_violations.append(
                        {
                            "kind": "clip",
                            "page": "hifi_status_pill_font_scale",
                            "theme": "all",
                            "theme_mode": "font_scale",
                            "size": "bottom_bar",
                            "dpi_scale": float(sc),
                            "widget_class": type(pill).__name__,
                            "objectName": pill.objectName() or "hifiStatusBarPill",
                            "text": pill.text()[:80],
                            "contents_height": int(pill.minimumHeight()),
                            "font_height": int(fm.height()) + 10,
                            "deficit_px": max(0, int(fm.height()) + 10 - int(pill.minimumHeight())),
                            "enabled": True,
                        }
                    )

            samples.append(
                {
                    "scale": float(sc),
                    "font_pt": pt,
                    "card_w": int(metrics.card_w),
                    "card_h": int(metrics.card_h),
                    "badge_height": int(metrics.badge_height),
                    "title_rect_h": int(metrics.title_rect.height()),
                    "subtitle_rect_h": int(metrics.subtitle_rect.height()),
                    "shelf_card_ok": bool(card_ok),
                    "hifi_pill_ok": bool(pill_ok),
                    "hifi_pill_details": pill_details,
                }
            )
    finally:
        if pill is not None and orig_pill_font is not None:
            pill.setFont(orig_pill_font)
            if orig_pill_state is not None:
                pill.set_signal_state(
                    str(orig_pill_state.get("mode") or "idle"),
                    bool(orig_pill_state.get("bit_perfect", False)),
                    sample_rate=int(orig_pill_state.get("sample_rate") or 0),
                    bit_depth=int(orig_pill_state.get("bit_depth") or 0),
                    dsd_label=str(orig_pill_state.get("dsd_label") or ""),
                    dsp_preset_label=str(orig_pill_state.get("dsp_preset_label") or ""),
                )
            sva._flush_events(app, 2)

    return {
        "samples": samples,
        "clip_violations": clip_violations,
        "all_ok": len(clip_violations) == 0,
    }


# ---------------------------------------------------------------------------
# Read-Only Hardware & DoP v1.1 Framing Self-Verification (100% Hearing-Safe)
# ---------------------------------------------------------------------------
def _build_synthetic_dsf_header(sampling_freq: int, *, channels: int = 2, block_size: int = 4096) -> bytes:
    """Build a minimal valid Sony DSF v1.01 header in memory for DoP parser self-testing."""
    sample_count = sampling_freq // 100  # 10 ms worth of 1-bit samples
    data_per_ch = max(block_size, ((sample_count + 7) // 8 + block_size - 1) // block_size * block_size)
    data_bytes = data_per_ch * channels
    fmt_size = 52
    data_chunk_size = 12 + data_bytes
    total_file_size = 28 + fmt_size + data_chunk_size

    dsd_chunk = b"DSD " + struct.pack("<QQQ", 28, total_file_size, 0)
    fmt_chunk = (
        b"fmt "
        + struct.pack("<Q", fmt_size)
        + struct.pack(
            "<IIIIIIQII",
            1,  # format_version
            0,  # format_id (DSD raw)
            2 if channels == 2 else 1,  # stereo channel_type
            channels,
            sampling_freq,
            1,  # bits_per_sample (1 = LSB-first)
            sample_count,
            block_size,
            0,
        )
    )
    data_hdr = b"data" + struct.pack("<Q", data_chunk_size)
    return dsd_chunk + fmt_chunk + data_hdr


def verify_dop_v11_framing() -> dict[str, Any]:
    """Pure-Python DoP v1.1 DSD64 (176.4kHz) & DSD128 (352.8kHz) framing self-verification."""
    from cozone.core.hifi_dop_packer import (
        BIT_REVERSE_LUT,
        DOP_MARKER_0,
        DOP_MARKER_1,
        DSD_RATE_MAP,
        inspect_dsd_source,
        pack_dsd_to_dop24_le,
    )

    # 1. DSF header inspection for DSD64 (2.8224 MHz -> 176.4 kHz DoP) & DSD128 (5.6448 MHz -> 352.8 kHz DoP)
    dsd64_info = inspect_dsd_source(_build_synthetic_dsf_header(2_822_400))
    dsd128_info = inspect_dsd_source(_build_synthetic_dsf_header(5_644_800))

    dsd64_header_ok = bool(
        dsd64_info is not None
        and dsd64_info.dsd_rate_label == "DSD64"
        and dsd64_info.dop_pcm_rate_hz == 176_400
        and dsd64_info.supports_native_dop
    )
    dsd128_header_ok = bool(
        dsd128_info is not None
        and dsd128_info.dsd_rate_label == "DSD128"
        and dsd128_info.dop_pcm_rate_hz == 352_800
        and dsd128_info.supports_native_dop
    )

    # 2. Pack deterministic stereo test bytes into 24-in-32 LE and 24-bit packed LE DoP frames
    left_raw = bytes([0xA1, 0x5C, 0x33, 0xCC, 0x0F, 0xF0, 0x81, 0x18])
    right_raw = bytes([0x1A, 0xC5, 0x66, 0x99, 0xF0, 0x0F, 0x42, 0x24])

    packed_32, next_toggle_32 = pack_dsd_to_dop24_le(
        left_raw,
        right_raw,
        lsb_first=True,
        marker_toggle=False,
        container_32bit=True,
    )
    packed_24, next_toggle_24 = pack_dsd_to_dop24_le(
        left_raw,
        right_raw,
        lsb_first=False,
        marker_toggle=False,
        container_32bit=False,
    )

    n_frames = len(left_raw) // 2
    # Check 24-in-32 LE layout: [0x00, L_lo, L_hi, marker, 0x00, R_lo, R_hi, marker]
    container_24in32_ok = len(packed_32) == n_frames * 8 and next_toggle_32 is False
    marker_alternation_ok = True
    bit_reversal_ok = True
    for fi in range(n_frames):
        off = fi * 8
        expected_marker = DOP_MARKER_0 if (fi % 2 == 0) else DOP_MARKER_1
        if packed_32[off] != 0x00 or packed_32[off + 4] != 0x00:
            container_24in32_ok = False
        if packed_32[off + 3] != expected_marker or packed_32[off + 7] != expected_marker:
            marker_alternation_ok = False
        exp_l_hi = BIT_REVERSE_LUT[left_raw[fi * 2]]
        exp_l_lo = BIT_REVERSE_LUT[left_raw[fi * 2 + 1]]
        exp_r_hi = BIT_REVERSE_LUT[right_raw[fi * 2]]
        exp_r_lo = BIT_REVERSE_LUT[right_raw[fi * 2 + 1]]
        if (
            packed_32[off + 1] != exp_l_lo
            or packed_32[off + 2] != exp_l_hi
            or packed_32[off + 5] != exp_r_lo
            or packed_32[off + 6] != exp_r_hi
        ):
            bit_reversal_ok = False

    # Check 24-bit packed LE layout: [L_lo, L_hi, marker, R_lo, R_hi, marker]
    container_24packed_ok = len(packed_24) == n_frames * 6 and next_toggle_24 is False
    for fi in range(n_frames):
        off = fi * 6
        expected_marker = DOP_MARKER_0 if (fi % 2 == 0) else DOP_MARKER_1
        if (
            packed_24[off] != left_raw[fi * 2 + 1]
            or packed_24[off + 1] != left_raw[fi * 2]
            or packed_24[off + 2] != expected_marker
            or packed_24[off + 3] != right_raw[fi * 2 + 1]
            or packed_24[off + 4] != right_raw[fi * 2]
            or packed_24[off + 5] != expected_marker
        ):
            container_24packed_ok = False

    passed = all(
        (
            dsd64_header_ok,
            dsd128_header_ok,
            marker_alternation_ok,
            bit_reversal_ok,
            container_24in32_ok,
            container_24packed_ok,
        )
    )
    return {
        "passed": passed,
        "dsd64_header_ok": dsd64_header_ok,
        "dsd128_header_ok": dsd128_header_ok,
        "dsd64_dop_rate_hz": DSD_RATE_MAP[2_822_400][1],
        "dsd128_dop_rate_hz": DSD_RATE_MAP[5_644_800][1],
        "marker_alternation_ok": marker_alternation_ok,
        "bit_reversal_ok": bit_reversal_ok,
        "container_24in32_ok": container_24in32_ok,
        "container_24packed_ok": container_24packed_ok,
        "frames_verified": n_frames,
    }


def probe_hifi_hardware_readonly(
    out_json: Path | None = None,
    *,
    backend: Any = None,
    include_endpoint_label: bool = True,
) -> dict[str, Any]:
    """Run strictly READ-ONLY WASAPI endpoint capability probing + DoP v1.1 self-test.

    HEARING & HARDWARE SAFETY:
    Only invokes ``enumerate_hifi_endpoints(probe_exclusive_rates=True)`` which
    calls ``IAudioClient::IsFormatSupported`` / ``GetMixFormat`` and immediately
    releases the COM client. NEVER initializes, opens, or writes samples to any
    render stream.
    """
    from cozone.core.hifi_wasapi_engine import (
        enumerate_hifi_endpoints,
        redact_device_id,
        select_preferred_hifi_endpoint,
    )

    t0 = time.monotonic()
    endpoints = enumerate_hifi_endpoints(probe_exclusive_rates=True, backend=backend)
    preferred = select_preferred_hifi_endpoint(endpoints=endpoints)
    dop_selftest = verify_dop_v11_framing()

    serialized_eps: list[dict[str, Any]] = []
    for ep in endpoints:
        rates = [int(r) for r in ep.native_sample_rates]
        entry: dict[str, Any] = {
            "redacted_device_id": redact_device_id(ep.device_id),
            "is_default": bool(ep.is_default),
            "is_usb_dac": bool(ep.is_usb_dac),
            "supports_exclusive": bool(ep.supports_exclusive),
            "max_bit_depth": int(ep.max_bit_depth),
            "native_sample_rates": rates,
            "dop_dsd64_176k4_ready": bool(ep.supports_exclusive and 176400 in rates and ep.max_bit_depth >= 24),
            "dop_dsd128_352k8_ready": bool(ep.supports_exclusive and 352800 in rates and ep.max_bit_depth >= 24),
        }
        if include_endpoint_label:
            entry["endpoint_label"] = str(ep.display_name or "")
        serialized_eps.append(entry)

    usb_dacs = [e for e in serialized_eps if e["is_usb_dac"]]
    pref_entry: dict[str, Any] | None = None
    if preferred is not None:
        pref_rates = [int(r) for r in preferred.native_sample_rates]
        pref_entry = {
            "redacted_device_id": redact_device_id(preferred.device_id),
            "is_default": bool(preferred.is_default),
            "is_usb_dac": bool(preferred.is_usb_dac),
            "supports_exclusive": bool(preferred.supports_exclusive),
            "max_bit_depth": int(preferred.max_bit_depth),
            "native_sample_rates": pref_rates,
            "dop_dsd64_176k4_ready": bool(
                preferred.supports_exclusive and 176400 in pref_rates and preferred.max_bit_depth >= 24
            ),
            "dop_dsd128_352k8_ready": bool(
                preferred.supports_exclusive and 352800 in pref_rates and preferred.max_bit_depth >= 24
            ),
        }
        if include_endpoint_label:
            pref_entry["endpoint_label"] = str(preferred.display_name or "")

    payload: dict[str, Any] = {
        "schema_version": 1,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": sys.platform,
        "probe_mode": "readonly_wasapi_is_format_supported",
        "read_only_probe": True,
        "audible_output_emitted": False,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "endpoint_count": len(serialized_eps),
        "usb_dac_detected": len(usb_dacs) > 0,
        "usb_dac_count": len(usb_dacs),
        "preferred_endpoint": pref_entry,
        "supported_exclusive_rates_hz": list(pref_entry["native_sample_rates"]) if pref_entry else [],
        "max_bit_depth": int(pref_entry["max_bit_depth"]) if pref_entry else 0,
        "dop_176k4_ready": bool(pref_entry["dop_dsd64_176k4_ready"]) if pref_entry else False,
        "dop_352k8_ready": bool(pref_entry["dop_dsd128_352k8_ready"]) if pref_entry else False,
        "dop_v11_selftest": dop_selftest,
        "endpoints": serialized_eps,
    }

    if out_json is not None:
        dest = Path(out_json)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


# ---------------------------------------------------------------------------
# Offscreen StudioWindow Music Fixtures (Strictly Offline & Silent)
# ---------------------------------------------------------------------------
def _make_demo_cover_pixmap(side: int = 320) -> QPixmap:
    pix = QPixmap(side, side)
    pix.fill(QColor(22, 26, 38))
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    grad = QLinearGradient(0, 0, side, side)
    grad.setColorAt(0.0, QColor(28, 36, 56))
    grad.setColorAt(0.5, QColor(68, 52, 90))
    grad.setColorAt(1.0, QColor(190, 140, 76))
    p.fillRect(0, 0, side, side, grad)
    p.setPen(QColor(244, 240, 232, 220))
    f = QFont("Segoe UI", 16, QFont.Weight.Bold)
    p.setFont(f)
    p.drawText(QRect(16, int(side * 0.42), side - 32, 34), Qt.AlignmentFlag.AlignCenter, "HI-RES MASTER")
    p.end()
    return pix


def _seed_music_visual_state(page_music: Any) -> None:
    """Populate realistic in-memory Hi-Res track metadata for visual inspection (never plays audio)."""
    from cozone.gui.studio import page_music as PM

    # Quiesce background cover/lyrics fetchers so offscreen runs stay deterministic & offline
    page_music._prefetch_track_covers = lambda *_a, **_kw: None
    page_music._prefetch_covers = lambda *_a, **_kw: None
    page_music._fetch_online_lyrics_if_needed = lambda *_a, **_kw: None
    if hasattr(page_music, "_hero_carousel") and hasattr(page_music._hero_carousel, "_rotate_timer"):
        page_music._hero_carousel._rotate_timer.stop()

    tr = PM._MusicQueueTrack(
        track_id="audit:hires_ref_01",
        title="Merry Christmas Mr. Lawrence (24bit/96kHz)",
        artist="坂本龙一",
        album="12",
        source="qq",
        source_label="QQ音乐",
        spec_badge="24bit / 96kHz FLAC",
        codec="FLAC",
        bit_depth=24,
        sample_rate=96000,
        duration_s=286,
        verified_header=True,
    )
    page_music._queue = [tr]
    page_music._queue_index = 0
    page_music._hifi_telemetry.update(
        {
            "transport_mode": "wasapi_exclusive",
            "bit_perfect": True,
            "sample_rate": 96000,
            "bit_depth": 24,
            "source_format": "24bit / 96kHz FLAC",
        }
    )
    page_music._update_now_playing_metadata(tr)
    page_music._sync_hifi_pill_from_state()


def _populate_demo_detail_view(page_music: Any) -> Any:
    """Populate CNHiFi AlbumDetailView with a rich offline Hi-Res master + bilingual lyrics."""
    from cozone.core.audio_quality import AudioQuality
    from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack

    cn = page_music.cnhifi_page
    detail = HiResAlbumDetail(
        site_id="cnhires",
        item_id="m28_audit_master",
        source_url="https://www.cnhires.com/album/m28_audit.html",
        title="Random Access Memories (24bit / 96kHz 母带版)",
        artist="Daft Punk",
        release_info="2013 · Hi-Res Studio Master",
        spec_badge="FLAC 24bit/96kHz",
        quality=AudioQuality(codec="FLAC", bit_depth=24, sample_rate=96000, bitrate=2864000),
        tracks=(
            HiResTrack(index=1, title="Give Life Back to Music", duration_sec=274, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=2, title="Instant Crush", duration_sec=337, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=3, title="Giorgio by Moroder", duration_sec=544, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=4, title="Get Lucky", duration_sec=369, spec="FLAC 24bit/96kHz"),
        ),
        mirrors=(
            HiResNetdiskMirror(
                platform="quark",
                platform_label="夸克网盘",
                url="https://pan.quark.cn/s/m28hires96k",
                access_code="hifi",
                unzip_password="cnhires.com",
            ),
        ),
        audition_url="https://cdn.example.invalid/audition/m28.mp3",
        description="原盘 24bit / 96kHz 模拟母带转录，保留完整动态范围（DR13）。",
    )
    cn.detail_view.set_detail(detail, cover_pixmap=_make_demo_cover_pixmap(320))
    cn.detail_view.set_bilingual_lyrics(
        "[00:05.00] Look at the stars shining over the bay\n"
        "[00:11.00] Give life back to music tonight\n"
        "[00:17.50] Analog warmth in studio master clarity",
        "[00:05.00] 仰望海湾上空璀璨星河\n"
        "[00:11.00] 今夜将生命重新赋予音乐\n"
        "[00:17.50] 模拟母带的温暖与通透细节",
    )
    cn.detail_view.set_active_lyric_time(11500)
    if hasattr(cn, "_sync_album_action_bar"):
        try:
            cn._sync_album_action_bar(detail)
        except Exception:
            pass
    if hasattr(cn, "_stack"):
        cn._stack.setCurrentIndex(1)
    elif hasattr(cn, "stack"):
        cn.stack.setCurrentIndex(1)
    return cn.detail_view


def _open_audited_hifi_console(page_music: Any, app: QApplication, spy: UnauthorizedPopupSpy | None = None) -> Any:
    """Open HiFiConsoleDialog cleanly offline with representative verified report (read-only)."""
    from cozone.core.audio_authenticity import AuthenticityReport
    from cozone.core.hifi_wasapi_engine import HiFiAudioEndpoint

    dlg = page_music.ensure_hifi_console()
    if spy is not None:
        spy.allow_window(dlg)
    dlg.set_endpoints(
        [
            HiFiAudioEndpoint(
                device_id="{0.0.0.00000000}.{audit-usb-dac}",
                display_name="USB HiFi DAC (Exclusive Ready)",
                is_default=True,
                is_usb_dac=True,
                native_sample_rates=(44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000),
                max_bit_depth=32,
                supports_exclusive=True,
            ),
            HiFiAudioEndpoint(
                device_id="{0.0.0.00000000}.{audit-sys-out}",
                display_name="System Speakers",
                is_default=False,
                is_usb_dac=False,
                native_sample_rates=(44100, 48000),
                max_bit_depth=24,
                supports_exclusive=True,
            ),
        ]
    )
    dlg.set_telemetry(
        {
            "transport_mode": "wasapi_exclusive",
            "bit_perfect": True,
            "sample_rate": 96000,
            "bit_depth": 24,
            "source_format": "24bit / 96kHz FLAC",
        }
    )
    dlg.set_authenticity_report(
        AuthenticityReport(
            verdict="TRUE_HIRES_MASTER",
            verdict_zh="真 Hi-Res 母带",
            confidence=0.97,
            sample_rate=96000,
            bit_depth=24,
            cutoff_khz=44.2,
            band_db={"20k-24k": -41.5, "24k-40k": -53.2},
            integrated_lufs=-14.0,
            true_peak_dbtp=-0.6,
            dynamic_range_lra=12.1,
            replaygain_track_db=-4.0,
            summary_zh="高频有效延伸至 44.2kHz，确认为真 Hi-Res 母带。",
        )
    )
    dlg.resize(960, 680)
    dlg.show()
    dlg.raise_()
    sva._flush_events(app, 5)
    return dlg


def _save_mirrored_screenshot(
    widget: QWidget,
    filename: str,
    *,
    out_dir: Path,
    screens_dir: Path | None = None,
    brain_dir: Path | None = None,
) -> list[str]:
    saved: list[str] = []
    targets: list[Path] = [out_dir / filename]
    if screens_dir is not None:
        targets.append(Path(screens_dir) / filename)
    if brain_dir is not None:
        targets.append(Path(brain_dir) / filename)

    pm = widget.grab()
    if pm.isNull():
        return saved
    for dest in targets:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if pm.save(str(dest), "PNG"):
            saved.append(str(dest))
    return saved


# ---------------------------------------------------------------------------
# Multi-DPI Subprocess Worker (1.0 / 1.25 / 1.5 / 2.0)
# ---------------------------------------------------------------------------
def _run_dpi_worker_in_process(
    dpi_scale: float,
    *,
    theme: str,
    size_label: str,
    result_path: Path,
) -> dict[str, Any]:
    assert_sandbox_env()
    app = QApplication.instance() or QApplication(["music_hifi_visual_audit_dpi"])
    assert isinstance(app, QApplication)

    dl_dir = Path(os.environ["TEMP"]) / f"m28_dpi_{str(dpi_scale).replace('.', '_')}" / "downloads"
    w_px, h_px = sva._parse_size_label(size_label)

    spy = UnauthorizedPopupSpy(app)
    spy.set_context(view="music_dpi_init", theme=theme, theme_mode="dpi_cold_start", size=size_label, dpi_scale=dpi_scale)
    win = sva._create_studio_window(app, theme=theme, sandbox_downloads=dl_dir)
    spy.allow_window(win)

    all_contrast: list[dict[str, Any]] = []
    all_disabled: list[dict[str, Any]] = []
    all_overlap: list[dict[str, Any]] = []
    all_clip: list[dict[str, Any]] = []
    all_left_edge: list[dict[str, Any]] = []
    all_tooltips: list[dict[str, Any]] = []
    actual_dpr = float(dpi_scale)

    try:
        win.resize(w_px, h_px)
        sva._navigate_to_page(win, app, "music")
        pm = win.page_music
        _seed_music_visual_state(pm)
        sva._flush_events(app, 6)
        actual_dpr = round(float(win.devicePixelRatioF()), 3)

        # 1. Music Hall top
        spy.set_context(view="music_hall_top")
        r_top = audit_music_widget_tree(
            win,
            page="music_hall_top",
            theme=theme,
            theme_mode="dpi_cold_start",
            size_label=size_label,
            dpi_scale=dpi_scale,
        )
        all_contrast.extend(r_top["contrast_violations"])
        all_disabled.extend(r_top["disabled_contrast_items"])
        all_overlap.extend(r_top["overlap_violations"])
        all_clip.extend(r_top["clip_violations"])
        all_left_edge.extend(r_top["left_edge_clip_violations"])
        all_tooltips.extend(r_top["tooltip_violations"])

        # 2. Music Hall scrolled lower view
        sb = pm.dynamic_home_view.scroll_area.verticalScrollBar()
        if sb is not None:
            sb.setValue(int(sb.maximum() * 0.55))
            sva._flush_events(app, 4)
            spy.set_context(view="music_hall_lower")
            r_low = audit_music_widget_tree(
                win,
                page="music_hall_lower",
                theme=theme,
                theme_mode="dpi_cold_start",
                size_label=size_label,
                dpi_scale=dpi_scale,
            )
            all_contrast.extend(r_low["contrast_violations"])
            all_disabled.extend(r_low["disabled_contrast_items"])
            all_overlap.extend(r_low["overlap_violations"])
            all_clip.extend(r_low["clip_violations"])
            all_left_edge.extend(r_low["left_edge_clip_violations"])
            all_tooltips.extend(r_low["tooltip_violations"])
            sb.setValue(0)

        # 3. HiFi Console
        spy.set_context(view="hifi_console")
        dlg = _open_audited_hifi_console(pm, app, spy=spy)
        r_con = audit_music_widget_tree(
            dlg,
            page="hifi_console",
            theme=theme,
            theme_mode="dpi_cold_start",
            size_label="960x680",
            dpi_scale=dpi_scale,
        )
        all_contrast.extend(r_con["contrast_violations"])
        all_disabled.extend(r_con["disabled_contrast_items"])
        all_overlap.extend(r_con["overlap_violations"])
        all_clip.extend(r_con["clip_violations"])
        all_left_edge.extend(r_con["left_edge_clip_violations"])
        all_tooltips.extend(r_con["tooltip_violations"])
        dlg.close()
        sva._flush_events(app, 3)

        # 4. Immersive Detail View
        spy.set_context(view="music_detail_view")
        sva._navigate_to_page(win, app, "cnhifi")
        _populate_demo_detail_view(pm)
        sva._flush_events(app, 5)
        r_det = audit_music_widget_tree(
            win,
            page="music_detail_view",
            theme=theme,
            theme_mode="dpi_cold_start",
            size_label=size_label,
            dpi_scale=dpi_scale,
        )
        all_contrast.extend(r_det["contrast_violations"])
        all_disabled.extend(r_det["disabled_contrast_items"])
        all_overlap.extend(r_det["overlap_violations"])
        all_clip.extend(r_det["clip_violations"])
        all_left_edge.extend(r_det["left_edge_clip_violations"])
        all_tooltips.extend(r_det["tooltip_violations"])
    finally:
        sva._dismiss_overlays(win, app)
        sva._shutdown_studio_window(app, win)
        spy.close_captured_popups()
        spy.uninstall()

    payload = {
        "dpi_scale": float(dpi_scale),
        "actual_dpr": actual_dpr,
        "theme": theme,
        "size": size_label,
        "contrast_violations": all_contrast,
        "disabled_contrast_items": all_disabled,
        "overlap_violations": all_overlap,
        "clip_violations": all_clip,
        "left_edge_clip_violations": all_left_edge,
        "tooltip_violations": all_tooltips,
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
    work_dir: Path,
) -> dict[str, Any]:
    tag = str(dpi_scale).replace(".", "_")
    res_file = work_dir / f"m28_dpi_{tag}.json"
    sb_base = work_dir / f"m28_dpi_sb_{tag}"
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
    env["COZONE_NO_DESKTOP_SHORTCUT"] = "1"
    env["QT_SCALE_FACTOR"] = str(dpi_scale)
    env["QT_SCALE_FACTOR_ROUNDING_POLICY"] = "PassThrough"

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
        size_label,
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
            f"M28 DPI worker {dpi_scale} failed (rc={proc.returncode}): {proc.stderr[-600:] or proc.stdout[-600:]}"
        )
    return json.loads(res_file.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Main Visual Audit Orchestrator
# ---------------------------------------------------------------------------
def _dedupe(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for it in items:
        key = json.dumps(
            {k: v for k, v in it.items() if k != "text"},
            sort_keys=True,
            ensure_ascii=False,
        )
        if key not in seen:
            seen.add(key)
            out.append(it)
    return out


def run_music_hifi_visual_audit(
    *,
    out_dir: Path,
    report_json: Path | None = None,
    screens_dir: Path | None = None,
    brain_dir: Path | None = None,
    themes: Sequence[str] = ALL_THEMES,
    sizes: Sequence[str] = ALL_SIZES,
    dpi_scales: Sequence[float] = ALL_DPI_SCALES,
    run_dpi_subprocesses: bool = True,
    capture_screenshots: bool = True,
    app: QApplication | None = None,
) -> dict[str, Any]:
    """Execute full 4-theme x 4-size x 4-DPI Music Hall + HiFi Console + Detail View audit."""
    started = time.monotonic()
    assert_sandbox_env()

    out_path = Path(out_dir).resolve(strict=False)
    out_path.mkdir(parents=True, exist_ok=True)
    if screens_dir is not None:
        Path(screens_dir).mkdir(parents=True, exist_ok=True)
    if brain_dir is not None:
        Path(brain_dir).mkdir(parents=True, exist_ok=True)

    qapp = app or QApplication.instance() or QApplication(["music_hifi_visual_audit"])
    assert isinstance(qapp, QApplication)

    from cozone.gui.studio.theme import studio_theme

    themes_list = [t.strip().lower() for t in themes if t.strip()]
    sizes_list = [s.strip().lower() for s in sizes if s.strip()]
    dpi_list = [float(d) for d in dpi_scales]
    primary_theme = themes_list[0] if themes_list else "obsidian"

    static_guards = audit_static_music_guards()
    contrast_items: list[dict[str, Any]] = []
    disabled_items: list[dict[str, Any]] = []
    overlap_items: list[dict[str, Any]] = []
    clip_items: list[dict[str, Any]] = []
    left_edge_items: list[dict[str, Any]] = []
    runtime_tooltip_items: list[dict[str, Any]] = []
    rogue_items: list[dict[str, Any]] = []
    screenshots: list[str] = []
    views_audited: Counter[str] = Counter()
    cover_report: dict[str, Any] = {}
    font_scale_report: dict[str, Any] = {}

    dl_base = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "m28_audit_downloads"

    spy = UnauthorizedPopupSpy(qapp)
    try:
        spy.set_context(view="music_init", theme=primary_theme, theme_mode="hot_switch", size="1260x830", dpi_scale=1.0)
        win = sva._create_studio_window(qapp, theme=primary_theme, sandbox_downloads=dl_base / "matrix")
        spy.allow_window(win)
        try:
            sva._navigate_to_page(win, qapp, "music")
            pm = win.page_music
            _seed_music_visual_state(pm)
            sva._flush_events(qapp, 6)

            # Curated cover uniqueness & anti-stale audit
            cover_report = audit_curated_covers(pm)

            # Scaled font-metric zero-clip checks across 100% / 125% / 150% / 200%
            font_scale_report = audit_scaled_font_metrics(pm, qapp, scales=dpi_list or ALL_DPI_SCALES)
            clip_items.extend(font_scale_report["clip_violations"])

            # Full 4-theme x 4-size matrix on Music Hall (top + scrolled lower) + HiFi Console + Detail + Player
            for theme_name in themes_list:
                studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=qapp)
                sva._flush_events(qapp, 6)
                assert studio_theme.name == theme_name

                sva._navigate_to_page(win, qapp, "music")
                sva._flush_events(qapp, 5)

                for sz in sizes_list:
                    sw, sh = sva._parse_size_label(sz)
                    spy.set_context(view="music_hall_top", theme=theme_name, theme_mode="hot_switch", size=sz, dpi_scale=1.0)
                    win.resize(sw, sh)
                    sb = pm.dynamic_home_view.scroll_area.verticalScrollBar()
                    if sb is not None:
                        sb.setValue(0)
                    sva._flush_events(qapp, 5)
                    res_top = audit_music_widget_tree(
                        win,
                        page="music_hall_top",
                        theme=theme_name,
                        theme_mode="hot_switch",
                        size_label=sz,
                        dpi_scale=1.0,
                    )
                    contrast_items.extend(res_top["contrast_violations"])
                    disabled_items.extend(res_top["disabled_contrast_items"])
                    overlap_items.extend(res_top["overlap_violations"])
                    clip_items.extend(res_top["clip_violations"])
                    left_edge_items.extend(res_top["left_edge_clip_violations"])
                    runtime_tooltip_items.extend(res_top["tooltip_violations"])
                    views_audited["music_hall_top"] += 1

                    # Scrolled lower view (Genre Matrix + HiFi Showcase + Shelf Cards)
                    if sb is not None:
                        spy.set_context(view="music_hall_lower", theme=theme_name, size=sz)
                        sb.setValue(int(sb.maximum() * 0.55))
                        sva._flush_events(qapp, 4)
                        res_low = audit_music_widget_tree(
                            win,
                            page="music_hall_lower",
                            theme=theme_name,
                            theme_mode="hot_switch",
                            size_label=sz,
                            dpi_scale=1.0,
                        )
                        contrast_items.extend(res_low["contrast_violations"])
                        disabled_items.extend(res_low["disabled_contrast_items"])
                        overlap_items.extend(res_low["overlap_violations"])
                        clip_items.extend(res_low["clip_violations"])
                        left_edge_items.extend(res_low["left_edge_clip_violations"])
                        runtime_tooltip_items.extend(res_low["tooltip_violations"])
                        views_audited["music_hall_lower"] += 1
                        sb.setValue(0)

                # Capture crisp 1280x820 StudioWindow screenshots for obsidian and alabaster
                if capture_screenshots and theme_name in ("obsidian", "alabaster"):
                    sc_w, sc_h = sva._parse_size_label(SCREENSHOT_SIZE)
                    win.resize(sc_w, sc_h)
                    sb = pm.dynamic_home_view.scroll_area.verticalScrollBar()
                    if sb is not None:
                        sb.setValue(0)
                    sva._flush_events(qapp, 5)
                    screenshots.extend(
                        _save_mirrored_screenshot(
                            win,
                            f"M28_studio_music_hall_{theme_name}.png",
                            out_dir=out_path,
                            screens_dir=screens_dir,
                            brain_dir=brain_dir,
                        )
                    )
                    if sb is not None:
                        sb.setValue(int(sb.maximum() * 0.28))
                        sva._flush_events(qapp, 4)
                        screenshots.extend(
                            _save_mirrored_screenshot(
                                win,
                                f"M28_studio_music_hall_mid_{theme_name}.png",
                                out_dir=out_path,
                                screens_dir=screens_dir,
                                brain_dir=brain_dir,
                            )
                        )
                        sb.setValue(int(sb.maximum() * 0.55))
                        sva._flush_events(qapp, 4)
                        screenshots.extend(
                            _save_mirrored_screenshot(
                                win,
                                f"M28_studio_music_hall_lower_{theme_name}.png",
                                out_dir=out_path,
                                screens_dir=screens_dir,
                                brain_dir=brain_dir,
                            )
                        )
                        sb.setValue(0)

                # Audit HiFi Console open
                spy.set_context(view="hifi_console", theme=theme_name, size="960x680")
                dlg = _open_audited_hifi_console(pm, qapp, spy=spy)
                res_con = audit_music_widget_tree(
                    dlg,
                    page="hifi_console",
                    theme=theme_name,
                    theme_mode="hot_switch",
                    size_label="960x680",
                    dpi_scale=1.0,
                )
                contrast_items.extend(res_con["contrast_violations"])
                disabled_items.extend(res_con["disabled_contrast_items"])
                overlap_items.extend(res_con["overlap_violations"])
                clip_items.extend(res_con["clip_violations"])
                left_edge_items.extend(res_con["left_edge_clip_violations"])
                runtime_tooltip_items.extend(res_con["tooltip_violations"])
                views_audited["hifi_console"] += 1
                if capture_screenshots and theme_name in ("obsidian", "alabaster"):
                    screenshots.extend(
                        _save_mirrored_screenshot(
                            dlg,
                            f"M28_studio_hifi_console_{theme_name}.png",
                            out_dir=out_path,
                            screens_dir=screens_dir,
                            brain_dir=brain_dir,
                        )
                    )
                dlg.close()
                sva._flush_events(qapp, 3)

                # Audit Immersive Detail View (AlbumDetailView + HiFiSpecRibbon + Vinyl + Bilingual Lyrics)
                spy.set_context(view="music_detail_view", theme=theme_name, size="1260x830")
                sva._navigate_to_page(win, qapp, "cnhifi")
                _populate_demo_detail_view(pm)
                win.resize(1260, 830)
                sva._flush_events(qapp, 5)
                res_det = audit_music_widget_tree(
                    win,
                    page="music_detail_view",
                    theme=theme_name,
                    theme_mode="hot_switch",
                    size_label="1260x830",
                    dpi_scale=1.0,
                )
                contrast_items.extend(res_det["contrast_violations"])
                disabled_items.extend(res_det["disabled_contrast_items"])
                overlap_items.extend(res_det["overlap_violations"])
                clip_items.extend(res_det["clip_violations"])
                left_edge_items.extend(res_det["left_edge_clip_violations"])
                runtime_tooltip_items.extend(res_det["tooltip_violations"])
                views_audited["music_detail_view"] += 1
                if capture_screenshots and theme_name in ("obsidian", "alabaster"):
                    sc_w, sc_h = sva._parse_size_label(SCREENSHOT_SIZE)
                    win.resize(sc_w, sc_h)
                    sva._flush_events(qapp, 4)
                    screenshots.extend(
                        _save_mirrored_screenshot(
                            win,
                            f"M28_studio_music_detail_{theme_name}.png",
                            out_dir=out_path,
                            screens_dir=screens_dir,
                            brain_dir=brain_dir,
                        )
                    )

                # Audit Music Player Stage
                spy.set_context(view="music_player", theme=theme_name, size="1260x830")
                win.switch_page("music_player")
                win.resize(1260, 830)
                sva._flush_events(qapp, 5)
                res_pl = audit_music_widget_tree(
                    win,
                    page="music_player",
                    theme=theme_name,
                    theme_mode="hot_switch",
                    size_label="1260x830",
                    dpi_scale=1.0,
                )
                contrast_items.extend(res_pl["contrast_violations"])
                disabled_items.extend(res_pl["disabled_contrast_items"])
                overlap_items.extend(res_pl["overlap_violations"])
                clip_items.extend(res_pl["clip_violations"])
                left_edge_items.extend(res_pl["left_edge_clip_violations"])
                runtime_tooltip_items.extend(res_pl["tooltip_violations"])
                views_audited["music_player"] += 1
        finally:
            studio_theme.apply("obsidian", reduced_motion=True, motion_feel="reduced", app=qapp)
            sva._dismiss_overlays(win, qapp)
            sva._shutdown_studio_window(qapp, win)
            spy.revoke_window(win)
    finally:
        rogue_items.extend(spy.violations)
        spy.close_captured_popups()
        spy.uninstall()

    # Multi-DPI subprocess verification (1.0, 1.25, 1.5, 2.0)
    dpi_checks: list[dict[str, Any]] = []
    if run_dpi_subprocesses and dpi_list:
        dpi_work = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "m28_dpi_workers"
        dpi_work.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=min(4, len(dpi_list))) as pool:
            futs = {
                pool.submit(
                    _spawn_dpi_subprocess,
                    sc,
                    theme=primary_theme,
                    size_label="1260x830",
                    work_dir=dpi_work,
                ): sc
                for sc in dpi_list
            }
            for fut in as_completed(futs):
                wres = fut.result()
                dpi_checks.append(
                    {
                        "dpi_scale": float(wres["dpi_scale"]),
                        "actual_dpr": float(wres["actual_dpr"]),
                        "theme": wres["theme"],
                        "size": wres["size"],
                        "contrast_violations": len(wres["contrast_violations"]),
                        "overlap_violations": len(wres["overlap_violations"]),
                        "clip_violations": len(wres["clip_violations"]),
                        "left_edge_clip_violations": len(wres["left_edge_clip_violations"]),
                        "rogue_popup_violations": len(wres["rogue_popup_violations"]),
                    }
                )
                contrast_items.extend(wres["contrast_violations"])
                disabled_items.extend(wres["disabled_contrast_items"])
                overlap_items.extend(wres["overlap_violations"])
                clip_items.extend(wres["clip_violations"])
                left_edge_items.extend(wres["left_edge_clip_violations"])
                runtime_tooltip_items.extend(wres.get("tooltip_violations", ()))
                rogue_items.extend(wres["rogue_popup_violations"])
        dpi_checks.sort(key=lambda item: float(item["dpi_scale"]))
    else:
        for sc in dpi_list:
            dpi_checks.append({"dpi_scale": float(sc), "actual_dpr": float(sc), "skipped_subprocess": True})

    contrast_dedup = _dedupe(contrast_items)
    disabled_dedup = _dedupe(disabled_items)
    overlap_dedup = _dedupe(overlap_items)
    clip_dedup = _dedupe(clip_items)
    left_edge_dedup = _dedupe(left_edge_items)
    rogue_dedup = _dedupe(rogue_items)
    cover_violations = list(cover_report.get("violations", ()))
    hex_violations = list(static_guards.get("hex_violations", ()))
    tooltip_violations = _dedupe(list(static_guards.get("tooltip_violations", ())) + runtime_tooltip_items)

    all_violations = (
        contrast_dedup
        + overlap_dedup
        + clip_dedup
        + left_edge_dedup
        + cover_violations
        + rogue_dedup
        + hex_violations
        + tooltip_violations
    )

    summary = {
        "contrast_violations": len(contrast_dedup),
        "overlap_violations": len(overlap_dedup),
        "clip_violations": len(clip_dedup),
        "left_edge_clip_violations": len(left_edge_dedup),
        "duplicate_or_stale_cover_violations": len(cover_violations),
        "rogue_popup_violations": len(rogue_dedup),
        "static_qss_hex_violations": len(hex_violations),
        "tooltip_length_violations": len(tooltip_violations),
        "disabled_contrast_count": len(disabled_dedup),
        "total_violations": len(all_violations),
        "all_zero_violations": len(all_violations) == 0,
    }

    report: dict[str, Any] = {
        "schema_version": 1,
        "audit_name": "cozone_v116_m28_music_hifi_visual_audit",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "themes": themes_list,
        "sizes": sizes_list,
        "dpi_scales": dpi_list,
        "views_audited": dict(views_audited),
        "summary": summary,
        "contrast_violations": len(contrast_dedup),
        "overlap_violations": len(overlap_dedup),
        "clip_violations": len(clip_dedup),
        "left_edge_clip_violations": len(left_edge_dedup),
        "duplicate_or_stale_cover_violations": len(cover_violations),
        "rogue_popup_violations": len(rogue_dedup),
        "static_qss_hex_violations": len(hex_violations),
        "tooltip_length_violations": len(tooltip_violations),
        "total_violations": len(all_violations),
        "static_guards": static_guards,
        "cover_audit": cover_report,
        "font_scale_checks": font_scale_report,
        "dpi_checks": dpi_checks,
        "violations": all_violations,
        "disabled_contrast_items": disabled_dedup,
        "screenshots": screenshots,
    }

    default_json = out_path / "music-hifi-visual-audit.json"
    default_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if report_json is not None:
        rj = Path(report_json).resolve(strict=False)
        if rj != default_json.resolve(strict=False):
            rj.parent.mkdir(parents=True, exist_ok=True)
            rj.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def _build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="COZONE Studio v1.1.6 Music Hall + HiFi Console Visual Audit & Read-Only Hardware Probe"
    )
    ap.add_argument("--out-dir", type=Path, default=None, help="Output directory for report JSON and PNG screenshots.")
    ap.add_argument("--report-json", type=Path, default=None, help="Optional extra JSON path for music-hifi-visual-audit.json.")
    ap.add_argument("--screens-dir", type=Path, default=None, help="Optional directory to mirror M28_*.png screenshots.")
    ap.add_argument("--brain-dir", type=Path, default=None, help="Optional brain artifact directory to mirror M28_*.png screenshots.")
    ap.add_argument("--themes", type=str, default=",".join(ALL_THEMES), help="Comma-separated themes.")
    ap.add_argument("--sizes", type=str, default=",".join(ALL_SIZES), help="Comma-separated WxH window sizes.")
    ap.add_argument("--dpi-scales", type=str, default=",".join(str(x) for x in ALL_DPI_SCALES), help="Comma-separated DPI scales.")
    ap.add_argument("--no-dpi-subprocesses", action="store_true", help="Skip spawning per-DPI child processes.")
    ap.add_argument("--no-screenshots", action="store_true", help="Skip saving PNG screenshots.")
    ap.add_argument(
        "--probe-hardware",
        type=Path,
        default=None,
        help="Run strictly READ-ONLY WASAPI endpoint + DoP v1.1 self-test and write handshake JSON to this path.",
    )
    ap.add_argument("--dpi-worker", type=float, default=None, help=argparse.SUPPRESS)
    ap.add_argument("--dpi-result", type=Path, default=None, help=argparse.SUPPRESS)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    # MANDATORY SANDBOX LOCK before touching Qt, Settings, or StudioWindow
    try:
        assert_sandbox_env()
    except SandboxViolationError as exc:
        print(f"[M28 SANDBOX BLOCKED] {exc}", file=sys.stderr)
        return 2

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("COZONE_NO_DESKTOP_SHORTCUT", "1")
    args = _build_arg_parser().parse_args(argv)

    if args.dpi_worker is not None:
        if args.dpi_result is None:
            print("--dpi-result is required with --dpi-worker", file=sys.stderr)
            return 2
        themes = [s.strip() for s in args.themes.split(",") if s.strip()]
        sizes = [s.strip() for s in args.sizes.split(",") if s.strip()]
        _run_dpi_worker_in_process(
            args.dpi_worker,
            theme=themes[0] if themes else "obsidian",
            size_label=sizes[0] if sizes else "1260x830",
            result_path=args.dpi_result,
        )
        return 0

    exit_code = 0

    if args.probe_hardware is not None:
        hw = probe_hifi_hardware_readonly(args.probe_hardware)
        rates_str = ",".join(str(r) for r in hw.get("supported_exclusive_rates_hz", ()))
        print(
            f"[M28 HARDWARE READONLY] endpoints={hw['endpoint_count']} "
            f"usb_dac={hw['usb_dac_detected']} max_bits={hw['max_bit_depth']} "
            f"rates=[{rates_str}] dop_176k4={hw['dop_176k4_ready']} "
            f"dop_352k8={hw['dop_352k8_ready']} dop_selftest={hw['dop_v11_selftest']['passed']} "
            f"audible_output_emitted={hw['audible_output_emitted']}"
        )
        if not hw["dop_v11_selftest"]["passed"]:
            exit_code = 1

    if args.out_dir is not None:
        themes = [s.strip() for s in args.themes.split(",") if s.strip()]
        sizes = [s.strip() for s in args.sizes.split(",") if s.strip()]
        dpi_scales = [float(s.strip()) for s in args.dpi_scales.split(",") if s.strip()]
        report = run_music_hifi_visual_audit(
            out_dir=args.out_dir,
            report_json=args.report_json,
            screens_dir=args.screens_dir,
            brain_dir=args.brain_dir,
            themes=themes,
            sizes=sizes,
            dpi_scales=dpi_scales,
            run_dpi_subprocesses=not args.no_dpi_subprocesses,
            capture_screenshots=not args.no_screenshots,
        )
        s = report["summary"]
        print(
            f"[M28 VISUAL AUDIT] themes={len(report['themes'])} sizes={len(report['sizes'])} "
            f"dpi={len(report['dpi_scales'])} contrast={s['contrast_violations']} "
            f"overlap={s['overlap_violations']} clip={s['clip_violations']} "
            f"left_edge={s['left_edge_clip_violations']} covers={s['duplicate_or_stale_cover_violations']} "
            f"rogue_popups={s['rogue_popup_violations']} hex={s['static_qss_hex_violations']} "
            f"tooltips={s['tooltip_length_violations']} total={s['total_violations']} "
            f"screenshots={len(report['screenshots'])} elapsed={report['elapsed_seconds']}s"
        )
        if int(s["total_violations"]) > 0:
            exit_code = 1
    elif args.probe_hardware is None:
        print("Specify --out-dir and/or --probe-hardware", file=sys.stderr)
        return 2

    return exit_code


if __name__ == "__main__":
    sva._safe_exit(main())

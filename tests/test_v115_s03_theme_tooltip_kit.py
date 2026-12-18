"""v1.1.5 S03 tests: HiDPI QToolTip fix, canonical cached WCAG utilities & section_kit helpers."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QMenu,
    QScrollArea,
    QToolTip,
    QWidget,
)

from cozone.gui.qthreads import FnWorker, disconnect_all, wait_orphans
from cozone.gui.studio import section_kit, theme
from cozone.gui.studio.section_kit import (
    ElidedLabel,
    Pager,
    PictureQueue,
    StateLine,
    build_menu_qss,
    build_thin_scrollbar_qss,
    cancel_and_release_workers,
    decode,
    error_text,
    is_qt_valid,
    safe_disconnect,
)
from cozone.gui.studio.theme import (
    ACCENT_PRESETS,
    STUDIO_THEMES,
    TOKENS,
    build_studio_palette,
    build_studio_qss,
    ensure_wcag_contrast,
    relative_luminance,
    resolved_tokens,
    srgb_channel_to_linear,
    studio_theme,
    wcag_contrast_ratio,
)
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 3) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        qapp.processEvents()


def _find_tip_label(qapp: QApplication):
    for tl in qapp.topLevelWidgets():
        if "Tip" in tl.metaObject().className():
            return tl
    return None


# ---------------------------------------------------------------------------
# 1. QToolTip HiDPI compactness & token-driven QSS across all 4 themes & DPIs
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_qtooltip_qss_and_palette_are_token_driven_and_high_contrast(theme_name: str) -> None:
    qss = build_studio_qss(theme_name)
    m = re.search(r"QToolTip\s*\{([^}]*)\}", qss)
    assert m is not None, f"Missing QToolTip QSS block for {theme_name!r}"
    block = m.group(1)

    t = resolved_tokens(theme_name)
    assert f"background: {t['card2']};" in block
    assert f"color: {t['text']};" in block
    assert f"border: 1px solid {t['border_strong']};" in block
    assert "min-height: 0px;" in block
    assert "padding: 4px 8px;" in block
    assert "border-radius: 6px;" in block
    assert "font-size: 9pt;" in block
    assert "margin: 0px;" in block
    assert "qproperty-margin: 0;" in block
    # min-width: 0px must NOT be set on QToolTip because Qt wraps rich-text <qt> tips to 1-char columns.
    assert "min-width:" not in block

    assert wcag_contrast_ratio(t["text"], t["card2"]) >= 4.5

    pal = build_studio_palette(theme_name)
    assert pal.color(QPalette.ToolTipBase).name() == QColor(t["card2"]).name()
    assert pal.color(QPalette.ToolTipText).name() == QColor(t["text"]).name()


def test_qtooltip_template_source_has_zero_hex_literals() -> None:
    src = (REPO_ROOT / "cozone" / "gui" / "studio" / "theme.py").read_text(encoding="utf-8")
    m = re.search(r"QToolTip\s*\{\{(.*?)\}\}", src, re.DOTALL)
    assert m is not None
    assert not HEX_LITERAL_RE.search(m.group(1)), f"Hardcoded #hex literal in QToolTip template: {m.group(1)!r}"


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_qtooltip_runtime_geometry_is_compact_and_preserves_rich_text(app, theme_name: str) -> None:
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct

    host = QWidget()
    cb = QComboBox(host)
    cb.addItem("默认片源")
    cb.setMinimumWidth(196)
    cb.setFixedHeight(32)
    cb.setToolTip("选择片源站")
    host.resize(400, 180)

    try:
        studio_theme.apply(theme_name, app=app, accent="cobalt", density="comfortable", scale=100)
        host.show()
        _flush(app)

        # Single-line tooltip ("选择片源站") must be compact, not an oversized rectangle.
        QToolTip.showText(QPoint(40, 40), "选择片源站", cb)
        _flush(app)
        tip = _find_tip_label(app)
        assert tip is not None
        assert tip.margin() == 0
        assert 16 <= tip.height() <= 32, f"Oversized single-line tooltip in {theme_name}: {tip.size()}"
        assert 40 <= tip.width() <= 130, f"Unexpected single-line tooltip width in {theme_name}: {tip.size()}"

        # Multi-line plain tooltip grows moderately.
        QToolTip.showText(QPoint(40, 40), "第一行说明\n第二行说明", cb)
        _flush(app)
        tip = _find_tip_label(app)
        assert tip is not None
        assert 28 <= tip.height() <= 56

        # Rich-text tooltip must stay horizontal (never collapsed to a narrow tall strip).
        QToolTip.showText(QPoint(40, 40), "<qt>来源：内置片源站<br>状态：可用</qt>", cb)
        _flush(app)
        tip = _find_tip_label(app)
        assert tip is not None
        assert tip.width() > tip.height(), f"Rich-text tooltip collapsed vertically: {tip.size()}"
        assert tip.height() <= 60

        # Reusing singleton QTipLabel back to single-line shrinks cleanly.
        QToolTip.showText(QPoint(40, 40), "选择片源站", cb)
        _flush(app)
        tip = _find_tip_label(app)
        assert tip is not None
        assert tip.height() <= 32

        # Palette stays synced with active theme.
        t = resolved_tokens(theme_name)
        assert QToolTip.palette().color(QPalette.ToolTipBase).name() == QColor(t["card2"]).name()
        assert QToolTip.palette().color(QPalette.ToolTipText).name() == QColor(t["text"]).name()
    finally:
        QToolTip.hideText()
        host.close()
        host.deleteLater()
        studio_theme.apply(
            prev_pref,
            app=app,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
        )
        _flush(app)


@pytest.mark.parametrize("dpi_scale", ["1.0", "1.25", "1.5", "2.0"])
def test_qtooltip_compact_across_100_to_200_dpi(tmp_path: Path, dpi_scale: str) -> None:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_SCALE_FACTOR"] = dpi_scale
    env["APPDATA"] = str(tmp_path / "roaming")
    env["LOCALAPPDATA"] = str(tmp_path / "local")
    env["TEMP"] = str(tmp_path / "temp")
    env["TMP"] = str(tmp_path / "temp")
    for key in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        Path(env[key]).mkdir(parents=True, exist_ok=True)

    probe = """
import json, sys
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication, QComboBox, QToolTip, QWidget
from cozone.gui.studio.theme import studio_theme

app = QApplication([])
studio_theme.bootstrap(app, "obsidian")
w = QWidget()
cb = QComboBox(w)
cb.setMinimumWidth(196)
cb.setFixedHeight(32)
cb.setToolTip("选择片源站")
w.resize(360, 160)
w.show()
app.processEvents()

QToolTip.showText(QPoint(30, 30), "选择片源站", cb)
app.processEvents()
tip = next(tl for tl in app.topLevelWidgets() if "Tip" in tl.metaObject().className())
single = {"w": tip.width(), "h": tip.height(), "margin": tip.margin(), "dpr": tip.devicePixelRatioF()}

QToolTip.showText(QPoint(30, 30), "<qt>来源：内置片源站<br>状态：可用</qt>", cb)
app.processEvents()
rich = {"w": tip.width(), "h": tip.height(), "margin": tip.margin()}

QToolTip.hideText()
w.close()
print(json.dumps({"single": single, "rich": rich}))
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", probe],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    import json

    data = json.loads(proc.stdout.strip().splitlines()[-1])
    single = data["single"]
    rich = data["rich"]
    assert single["margin"] == 0
    assert 16 <= single["h"] <= 32, f"DPI {dpi_scale} single-line height too big: {single}"
    assert 40 <= single["w"] <= 130, f"DPI {dpi_scale} single-line width unexpected: {single}"
    assert rich["w"] > rich["h"] and rich["h"] <= 60, f"DPI {dpi_scale} rich-text collapsed: {rich}"


# ---------------------------------------------------------------------------
# 2. Canonical cached WCAG 2.1 color math & contrast guarantees
# ---------------------------------------------------------------------------
def test_srgb_channel_to_linear_exact_and_clamped() -> None:
    assert srgb_channel_to_linear(0) == 0.0
    assert srgb_channel_to_linear(-50) == 0.0
    assert srgb_channel_to_linear(255) == pytest.approx(1.0, abs=1e-12)
    assert srgb_channel_to_linear(999) == pytest.approx(1.0, abs=1e-12)

    for ch in range(256):
        s = ch / 255.0
        expected = s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
        assert srgb_channel_to_linear(ch) == pytest.approx(expected, abs=1e-12)


def test_relative_luminance_and_wcag_contrast_ratio_precision_and_alpha() -> None:
    assert relative_luminance("#000000") == pytest.approx(0.0, abs=1e-9)
    assert relative_luminance(QColor("#ffffff")) == pytest.approx(1.0, abs=1e-9)
    assert relative_luminance("#ff0000") == pytest.approx(0.2126, abs=1e-6)
    assert relative_luminance("#00ff00") == pytest.approx(0.7152, abs=1e-6)
    assert relative_luminance("#0000ff") == pytest.approx(0.0722, abs=1e-6)
    assert relative_luminance("#fff") == pytest.approx(1.0, abs=1e-9)
    assert relative_luminance("rgb(255, 255, 255)") == pytest.approx(1.0, abs=1e-9)
    assert relative_luminance("not-a-color") == 0.0
    assert relative_luminance(QColor()) == 0.0

    # W3C WCAG 2.1 canonical reference pairs
    assert wcag_contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0, rel=1e-6)
    assert wcag_contrast_ratio(QColor("#ffffff"), "#000000") == pytest.approx(21.0, rel=1e-6)
    assert wcag_contrast_ratio("#336699", QColor("#336699")) == pytest.approx(1.0, abs=1e-9)
    assert wcag_contrast_ratio("#767676", "#ffffff") == pytest.approx(4.54, abs=0.02)
    assert wcag_contrast_ratio("#777777", "#ffffff") == pytest.approx(4.48, abs=0.02)
    assert wcag_contrast_ratio("#ff0000", "#ffffff") == pytest.approx(4.00, abs=0.02)
    assert wcag_contrast_ratio("#0000ff", "#ffffff") == pytest.approx(8.59, abs=0.02)

    # Alpha-compositing accuracy: 50% white over black == #808080 over #000000 (~5.32:1)
    expected_half_white = wcag_contrast_ratio("#808080", "#000000")
    assert wcag_contrast_ratio(QColor(255, 255, 255, 128), QColor("#000000")) == pytest.approx(
        expected_half_white, abs=0.05
    )
    assert wcag_contrast_ratio("rgba(255, 255, 255, 0.5)", "#000000") == pytest.approx(
        expected_half_white, abs=0.05
    )
    assert wcag_contrast_ratio("rgba(255, 255, 255, 128)", "#000000") == pytest.approx(
        expected_half_white, abs=0.05
    )
    assert wcag_contrast_ratio("#80ffffff", "#000000") == pytest.approx(expected_half_white, abs=0.05)
    assert wcag_contrast_ratio(QColor(255, 255, 255, 0), "#000000") == pytest.approx(1.0, abs=1e-6)
    assert wcag_contrast_ratio("transparent", "#000000") == pytest.approx(1.0, abs=1e-6)

    # Cache hit verification
    theme._wcag_contrast_rgba.cache_clear()
    _ = wcag_contrast_ratio("#f5f5f7", "#060608")
    _ = wcag_contrast_ratio("#f5f5f7", "#060608")
    info = theme._wcag_contrast_rgba.cache_info()
    assert info.hits >= 1


def test_ensure_wcag_contrast_return_types_alpha_multi_bg_and_fallback() -> None:
    # Return type strictly matches fg type (str -> #rrggbb, QColor -> QColor).
    s_pass = ensure_wcag_contrast("#f5f5f7", "#060608", min_ratio=4.5)
    assert isinstance(s_pass, str) and s_pass == "#f5f5f7"

    c_pass = ensure_wcag_contrast(QColor("#f5f5f7"), QColor("#060608"), min_ratio=4.5)
    assert isinstance(c_pass, QColor) and c_pass.name() == "#f5f5f7"

    # Dark-on-dark and light-on-light nudged minimally above min_ratio.
    fixed_dark = ensure_wcag_contrast("#2c2c34", "#060608", min_ratio=4.5)
    assert isinstance(fixed_dark, str) and re.fullmatch(r"#[0-9a-f]{6}", fixed_dark)
    assert wcag_contrast_ratio(fixed_dark, "#060608") >= 4.5

    fixed_light = ensure_wcag_contrast(QColor("#c4c4cc"), QColor("#fafafa"), min_ratio=4.5)
    assert isinstance(fixed_light, QColor)
    assert wcag_contrast_ratio(fixed_light, QColor("#fafafa")) >= 4.5

    # Alpha-compositing detection: 25% white over #060608 (~2.14:1) MUST be adjusted!
    low_alpha_q = QColor(255, 255, 255, 64)
    assert wcag_contrast_ratio(low_alpha_q, "#060608") < 4.5
    adj_q = ensure_wcag_contrast(low_alpha_q, "#060608", min_ratio=4.5)
    assert isinstance(adj_q, QColor)
    assert wcag_contrast_ratio(adj_q, "#060608") >= 4.5

    adj_s = ensure_wcag_contrast("rgba(255, 255, 255, 0.25)", "#060608", min_ratio=4.5)
    assert isinstance(adj_s, str) and re.fullmatch(r"#[0-9a-f]{6}", adj_s)
    assert wcag_contrast_ratio(adj_s, "#060608") >= 4.5

    # Passing translucent QColor preserves its alpha; passing translucent str returns opaque #rrggbb.
    hi_alpha_q = QColor(255, 255, 255, 204)
    kept_q = ensure_wcag_contrast(hi_alpha_q, "#060608", min_ratio=4.5)
    assert isinstance(kept_q, QColor) and kept_q.alpha() == 204
    assert wcag_contrast_ratio(kept_q, "#060608") >= 4.5

    kept_s = ensure_wcag_contrast("rgba(255, 255, 255, 0.8)", "#060608", min_ratio=4.5)
    assert isinstance(kept_s, str) and re.fullmatch(r"#[0-9a-f]{6}", kept_s)
    assert wcag_contrast_ratio(kept_s, "#060608") >= 4.5

    # Multiple backgrounds: must pass ALL of them simultaneously.
    dark_bgs = ("#060608", "#0f0f12", QColor("#16161b"))
    multi_res = ensure_wcag_contrast("#686872", dark_bgs, min_ratio=4.5)
    assert isinstance(multi_res, str)
    for bg in dark_bgs:
        assert wcag_contrast_ratio(multi_res, bg) >= 4.5

    # Knife-edge simultaneous black & white backgrounds at 4.5:1 (#767676 achieves 4.54:1 & 4.62:1).
    both_bw = ensure_wcag_contrast("#222222", ("#000000", "#ffffff"), min_ratio=4.5)
    assert wcag_contrast_ratio(both_bw, "#000000") >= 4.5
    assert wcag_contrast_ratio(both_bw, "#ffffff") >= 4.5

    # Mathematically unreachable simultaneous 7.0:1 on black+white falls back to fallback_hex.
    fb_str = ensure_wcag_contrast("#808080", ("#000000", "#ffffff"), min_ratio=7.0, fallback_hex="#f5f5f7")
    assert fb_str == "#f5f5f7"
    fb_qc = ensure_wcag_contrast(QColor("#808080"), ("#000000", "#ffffff"), min_ratio=7.0, fallback_hex="#f5f5f7")
    assert isinstance(fb_qc, QColor) and fb_qc.name() == "#f5f5f7"

    # Invalid fg falls back cleanly to fallback_hex.
    assert ensure_wcag_contrast("invalid", "#060608", fallback_hex="#f5f5f7") == "#f5f5f7"


# ---------------------------------------------------------------------------
# 3. Canonical section_kit.py lifecycle & QSS helpers
# ---------------------------------------------------------------------------
def test_is_qt_valid_covers_none_live_deleted_and_python_objects(app) -> None:
    assert is_qt_valid(None) is False
    assert is_qt_valid(object()) is True
    assert is_qt_valid({"plain": 1}) is True

    obj = QObject()
    assert is_qt_valid(obj) is True
    shiboken6.delete(obj)
    assert is_qt_valid(obj) is False


def test_safe_disconnect_handles_live_missing_none_and_deleted_signals(app) -> None:
    class _Emitter(QObject):
        fired = Signal(int)

    emitter = _Emitter()
    seen: list[int] = []
    other: list[int] = []

    def slot_a(val: int) -> None:
        seen.append(val)

    def slot_b(val: int) -> None:
        other.append(val)

    emitter.fired.connect(slot_a)
    emitter.fired.connect(slot_b)
    emitter.fired.emit(1)
    assert seen == [1] and other == [1]

    # Disconnect specific slot only.
    safe_disconnect(emitter.fired, slot_a)
    emitter.fired.emit(2)
    assert seen == [1] and other == [1, 2]

    # Disconnecting already-disconnected slot is a quiet no-op.
    safe_disconnect(emitter.fired, slot_a)

    # Disconnect all remaining slots.
    safe_disconnect(emitter.fired)
    emitter.fired.emit(3)
    assert other == [1, 2]

    # Disconnecting an empty signal, None, stub, or deleted C++ sender never raises.
    safe_disconnect(emitter.fired)
    safe_disconnect(None)
    safe_disconnect(object())
    shiboken6.delete(emitter)
    safe_disconnect(emitter)


def test_cancel_and_release_workers_clears_cancels_disconnects_and_isolates_errors(app) -> None:
    assert cancel_and_release_workers([]) == 0

    events: list[str] = []

    class _FakeSig:
        def __init__(self, name: str) -> None:
            self.name = name

        def disconnect(self) -> None:
            events.append(f"disconnect:{self.name}")

    class _FakeWorker:
        def __init__(self, name: str, *, fail_cancel: bool = False) -> None:
            self.name = name
            self.done = _FakeSig(name)
            self._fail_cancel = fail_cancel

        def cancel(self) -> None:
            events.append(f"cancel:{self.name}")
            if self._fail_cancel:
                raise RuntimeError("boom")

    class _PlainThreadStub:
        def __init__(self, name: str) -> None:
            self.name = name

        def requestInterruption(self) -> None:  # noqa: N802
            events.append(f"interrupt:{self.name}")

    w1 = _FakeWorker("w1", fail_cancel=True)
    w2 = _FakeWorker("w2")
    w3 = _PlainThreadStub("w3")
    released: list[str] = []
    workers: list = [None, w1, w2, w3]

    def _rec_release(w) -> None:
        # workers list MUST already be cleared before callbacks run.
        assert workers == []
        released.append(w.name)

    processed = cancel_and_release_workers(workers, release_fn=_rec_release)
    assert processed == 3
    assert workers == []
    assert released == ["w1", "w2", "w3"]
    assert "disconnect:w1" in events and "cancel:w1" in events
    assert "disconnect:w2" in events and "cancel:w2" in events
    assert "interrupt:w3" in events

    # Custom disconnect_fn receiving worker AND direct disconnect_all compatibility.
    custom_seen: list[str] = []
    w4 = _FakeWorker("w4")
    w_list = [w4]
    assert cancel_and_release_workers(
        w_list,
        disconnect_fn=lambda wk: custom_seen.append(wk.name),
        release_fn=lambda _wk: None,
    ) == 1
    assert custom_seen == ["w4"]

    w5 = _FakeWorker("w5")
    assert cancel_and_release_workers(
        [w5],
        disconnect_fn=disconnect_all,
        release_fn=lambda _wk: None,
    ) == 1
    assert "disconnect:w5" in events

    # Real FnWorker lifecycle integration (non-blocking release without crash).
    real_wk = FnWorker(lambda stop: "ok" if not stop() else "cancelled")
    real_workers = [real_wk]
    assert cancel_and_release_workers(real_workers) == 1
    assert real_workers == []
    assert real_wk.cancelled is True
    assert wait_orphans(2000) is True
    _flush(app)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_build_menu_and_thin_scrollbar_qss_all_themes(app, theme_name: str) -> None:
    t = resolved_tokens(theme_name)

    menu_qss = build_menu_qss(theme_name)
    for selector in ("QMenu {", "QMenu::item {", "QMenu::item:selected {", "QMenu::item:disabled {", "QMenu::separator {"):
        assert selector in menu_qss
    assert t["menu"] in menu_qss
    assert t["hover"] in menu_qss
    assert t["border_strong"] in menu_qss
    assert t["divider"] in menu_qss

    # Extract resolved foreground/background from QMenu block and verify WCAG >= 4.5:1.
    bg_m = re.search(r"QMenu\s*\{[^}]*background:\s*([^;]+);", menu_qss)
    fg_m = re.search(r"QMenu\s*\{[^}]*color:\s*([^;]+);", menu_qss)
    sel_bg_m = re.search(r"QMenu::item:selected\s*\{[^}]*background:\s*([^;]+);", menu_qss)
    sel_fg_m = re.search(r"QMenu::item:selected\s*\{[^}]*color:\s*([^;]+);", menu_qss)
    assert bg_m and fg_m and sel_bg_m and sel_fg_m
    assert wcag_contrast_ratio(fg_m.group(1), bg_m.group(1)) >= 4.5
    assert wcag_contrast_ratio(sel_fg_m.group(1), sel_bg_m.group(1)) >= 4.5

    sb_qss = build_thin_scrollbar_qss(theme_name)
    for selector in (
        "QScrollBar:vertical",
        "QScrollBar::handle:vertical",
        "QScrollBar::handle:vertical:hover",
        "QScrollBar:horizontal",
        "QScrollBar::handle:horizontal",
        "QScrollBar::handle:horizontal:hover",
    ):
        assert selector in sb_qss
    assert t["scroll"] in sb_qss
    assert t["scroll_hover"] in sb_qss

    # Also verify theme=None, studio_theme object, and custom token dict overrides.
    assert "QMenu {" in build_menu_qss()
    assert "QMenu {" in build_menu_qss(studio_theme)
    custom_menu = build_menu_qss({"menu": t["card"], "hover": t["card2"]})
    assert t["card"] in custom_menu
    assert "QScrollArea#demo QScrollBar:vertical" in build_thin_scrollbar_qss(theme_name, thickness=4, scope="QScrollArea#demo")

    # Apply to real QMenu & QScrollArea offscreen cleanly.
    menu = QMenu()
    menu.setStyleSheet(menu_qss)
    menu.addAction("播放")
    area = QScrollArea()
    area.setStyleSheet(sb_qss)
    menu.deleteLater()
    area.deleteLater()
    _flush(app)


def test_section_kit_source_has_zero_hex_literals() -> None:
    src = (REPO_ROOT / "cozone" / "gui" / "studio" / "section_kit.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    hex_hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if HEX_LITERAL_RE.search(node.value):
                hex_hits.append((node.lineno, node.value))
    assert not hex_hits, f"Found hardcoded #hex literals in section_kit.py: {hex_hits}"


# ---------------------------------------------------------------------------
# 4. Backward compatibility: existing tokens & section_kit APIs preserved 100%
# ---------------------------------------------------------------------------
def test_existing_theme_tokens_and_section_kit_apis_unchanged() -> None:
    assert STUDIO_THEMES == ("obsidian", "alabaster")
    assert TOKENS["obsidian"]["bg"] == "#060608"
    assert TOKENS["obsidian"]["accent"] == "#f4f4f6"
    assert TOKENS["obsidian"]["text"] == "#f5f5f7"
    assert TOKENS["obsidian"]["console_rim"] == "#e4e4e7"
    assert TOKENS["alabaster"]["bg"] == "#e4e1db"
    assert TOKENS["alabaster"]["surface"] == "#ebe8e2"
    assert TOKENS["alabaster"]["card"] == "#f1eee9"
    assert TOKENS["alabaster"]["text"] == "#35322e"
    assert TOKENS["alabaster"]["accent"] == "#4e5258"
    assert TOKENS["alabaster"]["accent_fg"] == "#f3f1ed"
    assert theme.resolve_studio_theme("midnight") == "obsidian"
    assert theme.resolve_studio_theme("paper") == "alabaster"
    assert ACCENT_PRESETS["cobalt"]["dark"]["accent"] == "#f4f4f6"

    for sym in (error_text, decode, PictureQueue, ElidedLabel, StateLine, Pager):
        assert sym is not None
    assert hasattr(section_kit, "disconnect_all")

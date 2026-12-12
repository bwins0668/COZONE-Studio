"""S23 Full-Station 4-Theme x 4-Size x Multi-DPI Visual Contrast & Clipping Audit tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIT_SCRIPT = REPO_ROOT / "tools" / "studio_visual_audit.py"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def _import_audit_module():
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import studio_visual_audit  # type: ignore[import-not-found]

    return studio_visual_audit


# ---------------------------------------------------------------------------
# 1. WCAG 2.1 relative-luminance & contrast ratio math precision
# ---------------------------------------------------------------------------
def test_wcag21_relative_luminance_and_contrast_math():
    mod = _import_audit_module()

    assert mod.relative_luminance(QColor("#000000")) == pytest.approx(0.0, abs=1e-6)
    assert mod.relative_luminance(QColor("#ffffff")) == pytest.approx(1.0, abs=1e-6)

    assert mod.contrast_ratio(QColor("#000000"), QColor("#ffffff")) == pytest.approx(21.0, rel=1e-4)
    assert mod.contrast_ratio(QColor("#ffffff"), QColor("#000000")) == pytest.approx(21.0, rel=1e-4)
    assert mod.contrast_ratio(QColor("#336699"), QColor("#336699")) == pytest.approx(1.0, abs=1e-6)

    # Known W3C WCAG 2.1 boundary reference pairs on #ffffff
    # #767676 on #ffffff is the lightest neutral gray passing 4.5:1 (~4.54:1)
    assert mod.contrast_ratio(QColor("#767676"), QColor("#ffffff")) == pytest.approx(4.54, abs=0.02)
    # #777777 on #ffffff falls just below 4.5:1 (~4.48:1)
    assert mod.contrast_ratio(QColor("#777777"), QColor("#ffffff")) == pytest.approx(4.48, abs=0.02)
    # Primary sRGB channels on white
    assert mod.contrast_ratio(QColor("#ff0000"), QColor("#ffffff")) == pytest.approx(4.00, abs=0.02)
    assert mod.contrast_ratio(QColor("#0000ff"), QColor("#ffffff")) == pytest.approx(8.59, abs=0.02)

    # Alpha compositing: 50% white over black yields mid-gray (~#808080)
    blended = mod.composite_over(QColor(255, 255, 255, 128), QColor(0, 0, 0, 255))
    assert blended.alpha() == 255
    assert 126 <= blended.red() <= 130
    assert 126 <= blended.green() <= 130
    assert 126 <= blended.blue() <= 130


def test_qss_color_parsing_hex_rgba_and_gradient():
    mod = _import_audit_module()

    c_hex = mod.parse_qss_color("#1a2944")
    assert c_hex is not None and (c_hex.red(), c_hex.green(), c_hex.blue(), c_hex.alpha()) == (0x1A, 0x29, 0x44, 255)

    # Qt QSS 8-digit hex is #AARRGGBB
    c_argb = mod.parse_qss_color("#80102030")
    assert c_argb is not None and (c_argb.alpha(), c_argb.red(), c_argb.green(), c_argb.blue()) == (
        0x80,
        0x10,
        0x20,
        0x30,
    )

    # Qt QSS rgba supports both float 0..1 alpha and integer 0..255 alpha
    c_rgba_float = mod.parse_qss_color("rgba(255, 255, 255, 0.5)")
    assert c_rgba_float is not None and 126 <= c_rgba_float.alpha() <= 129

    c_rgba_int = mod.parse_qss_color("rgba(4, 4, 6, 165)")
    assert c_rgba_int is not None and (c_rgba_int.red(), c_rgba_int.green(), c_rgba_int.blue(), c_rgba_int.alpha()) == (
        4,
        4,
        6,
        165,
    )

    c_trans = mod.parse_qss_color("transparent")
    assert c_trans is not None and c_trans.alpha() == 0

    c_grad = mod.parse_qss_color("qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #101010, stop:1 #303030)")
    assert c_grad is not None and 0x1E <= c_grad.red() <= 0x22


# ---------------------------------------------------------------------------
# 2. Mandatory Sandbox Double-Lock guard
# ---------------------------------------------------------------------------
def test_sandbox_double_lock_refuses_real_appdata_and_allows_sandbox(tmp_path):
    mod = _import_audit_module()

    real_roaming = str(Path.home() / "AppData" / "Roaming")
    real_local = str(Path.home() / "AppData" / "Local")
    safe_roaming = str(tmp_path / "sandbox" / "appdata")
    safe_local = str(tmp_path / "sandbox" / "localappdata")

    # Reject real user AppData\Roaming
    with pytest.raises(mod.SandboxViolationError):
        mod.assert_sandbox_env({"APPDATA": real_roaming, "LOCALAPPDATA": safe_local})

    # Reject real user AppData\Local
    with pytest.raises(mod.SandboxViolationError):
        mod.assert_sandbox_env({"APPDATA": safe_roaming, "LOCALAPPDATA": real_local})

    # Reject synthetic generic user AppData\Roaming / AppData\Local
    with pytest.raises(mod.SandboxViolationError):
        mod.assert_sandbox_env(
            {
                "APPDATA": r"C:\Users\example_user\AppData\Roaming",
                "LOCALAPPDATA": safe_local,
            }
        )
    with pytest.raises(mod.SandboxViolationError):
        mod.assert_sandbox_env(
            {
                "APPDATA": safe_roaming,
                "LOCALAPPDATA": r"C:\Users\example_user\AppData\Local",
            }
        )

    # Reject missing env vars
    with pytest.raises(mod.SandboxViolationError):
        mod.assert_sandbox_env({"APPDATA": "", "LOCALAPPDATA": safe_local})
    with pytest.raises(mod.SandboxViolationError):
        mod.assert_sandbox_env({"APPDATA": safe_roaming, "LOCALAPPDATA": ""})

    # Reject real workspace profile D:\cz93
    with pytest.raises(mod.SandboxViolationError):
        mod.assert_sandbox_env({"APPDATA": r"D:\cz93\appdata", "LOCALAPPDATA": safe_local})

    # Accept isolated sandbox directories
    checked = mod.assert_sandbox_env({"APPDATA": safe_roaming, "LOCALAPPDATA": safe_local})
    assert checked["APPDATA"] == str(Path(safe_roaming).resolve(strict=False))
    assert checked["LOCALAPPDATA"] == str(Path(safe_local).resolve(strict=False))


def test_cli_refuses_real_appdata_with_nonzero_exit(tmp_path):
    assert AUDIT_SCRIPT.is_file(), f"Missing audit script: {AUDIT_SCRIPT}"
    env = dict(os.environ)
    env["APPDATA"] = str(Path.home() / "AppData" / "Roaming")
    env["LOCALAPPDATA"] = str(Path.home() / "AppData" / "Local")
    env["QT_QPA_PLATFORM"] = "offscreen"

    out_dir = tmp_path / "should_not_succeed"
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(AUDIT_SCRIPT), "--out-dir", str(out_dir)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    combined = (proc.stdout + "\n" + proc.stderr).lower()
    assert "sandbox" in combined or "appdata" in combined
    assert not (out_dir / "visual-audit-report.json").exists()


# ---------------------------------------------------------------------------
# 3. Synthetic positive & negative detectors (contrast, disabled, overlap, clip)
# ---------------------------------------------------------------------------
def test_synthetic_contrast_and_disabled_detectors(app):
    mod = _import_audit_module()

    root = QWidget()
    root.setObjectName("syntheticContrastRoot")
    root.setStyleSheet("QWidget#syntheticContrastRoot { background: #101014; color: #f5f5f7; }")
    root.resize(480, 320)
    lay = QVBoxLayout(root)

    # Positive: low-contrast enabled QLabel on dark ancestor via transparent bg
    low_lbl = QLabel("Hard To Read", root)
    low_lbl.setObjectName("lowContrastLbl")
    low_lbl.setStyleSheet("color: #2c2c34; background: transparent;")
    lay.addWidget(low_lbl)

    # Negative: high-contrast enabled QLabel inheriting upward dark bg
    good_lbl = QLabel("Crisp Readable Label", root)
    good_lbl.setObjectName("goodContrastLbl")
    good_lbl.setStyleSheet("color: #f5f5f7; background: transparent;")
    lay.addWidget(good_lbl)

    # Disabled low-contrast button -> must be classified separately from enabled violations
    dis_btn = QPushButton("Disabled Action", root)
    dis_btn.setObjectName("disabledLowBtn")
    dis_btn.setEnabled(False)
    dis_btn.setStyleSheet("QPushButton { background: #16161b; color: #3a3a42; }")
    lay.addWidget(dis_btn)

    # High-contrast button, toolbutton, lineedit, combobox, table header
    good_btn = QPushButton("Primary Action", root)
    good_btn.setObjectName("goodBtn")
    good_btn.setStyleSheet("QPushButton { background: #ffffff; color: #09090b; }")
    lay.addWidget(good_btn)

    good_tb = QToolButton(root)
    good_tb.setObjectName("goodToolBtn")
    good_tb.setText("Tools")
    good_tb.setStyleSheet("QToolButton { background: #16161b; color: #f5f5f7; }")
    lay.addWidget(good_tb)

    low_edit = QLineEdit("Low Input", root)
    low_edit.setObjectName("lowLineEdit")
    low_edit.setStyleSheet("QLineEdit { background: #141418; color: #2a2a30; }")
    lay.addWidget(low_edit)

    good_combo = QComboBox(root)
    good_combo.setObjectName("goodCombo")
    good_combo.addItems(["Alpha", "Beta"])
    good_combo.setStyleSheet("QComboBox { background: #16161b; color: #f5f5f7; }")
    lay.addWidget(good_combo)

    tbl = QTableWidget(1, 2, root)
    tbl.setObjectName("syntheticTable")
    tbl.setHorizontalHeaderLabels(["Name", "Status"])
    tbl.setItem(0, 0, QTableWidgetItem("Item 1"))
    tbl.setItem(0, 1, QTableWidgetItem("OK"))
    tbl.horizontalHeader().setStyleSheet("QHeaderView::section { background: #121216; color: #2b2b33; }")
    lay.addWidget(tbl)

    root.show()
    _flush(app)
    try:
        res = mod.audit_widget_tree(
            root,
            page="synthetic_contrast",
            theme="obsidian",
            theme_mode="synthetic",
            size_label="480x320",
            dpi_scale=1.0,
        )
        contrast_names = {v["objectName"] for v in res["contrast_violations"]}
        disabled_names = {v["objectName"] for v in res["disabled_contrast_items"]}

        assert "lowContrastLbl" in contrast_names
        assert "lowLineEdit" in contrast_names
        assert any(v["widget_class"] == "QHeaderView" for v in res["contrast_violations"])

        assert "goodContrastLbl" not in contrast_names
        assert "goodBtn" not in contrast_names
        assert "goodToolBtn" not in contrast_names
        assert "goodCombo" not in contrast_names

        # Disabled low-contrast button is classified separately, not mixed into enabled contrast violations
        assert "disabledLowBtn" not in contrast_names
        assert "disabledLowBtn" in disabled_names
    finally:
        root.close()
        root.deleteLater()
        _flush(app)


def test_synthetic_upward_alpha_composited_background(app):
    mod = _import_audit_module()

    outer = QFrame()
    outer.setObjectName("outerBg")
    outer.setStyleSheet("QFrame#outerBg { background: #ffffff; }")
    outer.resize(300, 120)
    olay = QVBoxLayout(outer)

    mid = QFrame(outer)
    mid.setObjectName("midOverlay")
    # Dark semi-transparent tint over pure white -> resolves to mid-dark gray (~#404040)
    mid.setStyleSheet("QFrame#midOverlay { background: rgba(0, 0, 0, 192); }")
    mlay = QVBoxLayout(mid)
    olay.addWidget(mid)

    lbl = QLabel("White On Tinted Glass", mid)
    lbl.setObjectName("glassLbl")
    lbl.setStyleSheet("color: #ffffff; background: transparent;")
    mlay.addWidget(lbl)

    outer.show()
    _flush(app)
    try:
        bg = mod.resolve_effective_background(lbl)
        assert bg.alpha() == 255
        assert 55 <= bg.red() <= 72
        ratio = mod.contrast_ratio(QColor("#ffffff"), bg)
        assert ratio >= 9.0
    finally:
        outer.close()
        outer.deleteLater()
        _flush(app)


def test_custom_painted_dark_banner_in_light_window_and_status_badge(app):
    mod = _import_audit_module()
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.widgets import StatusBadge

    studio_theme.apply("paper", app=app)
    _flush(app)

    class _DarkHeroBanner(QWidget):
        def paintEvent(self, _event) -> None:  # noqa: N802
            p = QPainter(self)
            p.fillRect(self.rect(), QColor("#08080b"))
            p.end()

    root = QWidget()
    root.setStyleSheet("QWidget { background: #fafafa; } QLabel { background: transparent; }")
    root.resize(360, 140)
    rlay = QVBoxLayout(root)

    hero = _DarkHeroBanner(root)
    hero.setObjectName("syntheticHeroBanner")
    hero.setFixedHeight(72)
    hlay = QVBoxLayout(hero)
    title = QLabel("Hero Title", hero)
    title.setObjectName("heroTitle")
    title.setStyleSheet("color: #ffffff;")
    hlay.addWidget(title)
    rlay.addWidget(hero)

    badge = StatusBadge("已就绪", "ok", root)
    badge.setObjectName("syntheticOkBadge")
    rlay.addWidget(badge)

    root.show()
    _flush(app)
    try:
        hero_bg = mod.resolve_effective_background(title)
        assert hero_bg.red() <= 16 and hero_bg.green() <= 16 and hero_bg.blue() <= 20
        assert mod.contrast_ratio(QColor("#ffffff"), hero_bg) >= 18.0

        badge_bg = mod.resolve_effective_background(badge)
        assert mod.color_to_hex(badge_bg) == studio_theme.token("ok_bg").lower()
        badge_fg = mod.resolve_effective_foreground(badge, badge_bg)
        assert mod.color_to_hex(badge_fg) == studio_theme.token("ok").lower()
        assert mod.contrast_ratio(badge_fg, badge_bg) == pytest.approx(
            mod.contrast_ratio(QColor(studio_theme.token("ok")), QColor(studio_theme.token("ok_bg"))),
            abs=1e-4,
        )
    finally:
        root.close()
        root.deleteLater()
        _flush(app)


def test_synthetic_overlap_positive_and_negative_detectors(app):
    mod = _import_audit_module()

    # Positive: illegal manual geometric overlap between two visible sibling buttons
    bad_host = QWidget()
    bad_host.setObjectName("overlapHost")
    bad_host.resize(300, 120)
    b1 = QPushButton("Left", bad_host)
    b1.setObjectName("overlapA")
    b1.setGeometry(10, 10, 120, 34)
    b2 = QPushButton("Right", bad_host)
    b2.setObjectName("overlapB")
    b2.setGeometry(70, 18, 120, 34)
    bad_host.show()

    # Negative: properly laid out siblings + intentional QStackedWidget + 0-size helper
    good_host = QWidget()
    good_host.setObjectName("cleanHost")
    good_host.resize(360, 160)
    glay = QVBoxLayout(good_host)
    row = QHBoxLayout()
    c1 = QPushButton("One", good_host)
    c2 = QPushButton("Two", good_host)
    row.addWidget(c1)
    row.addWidget(c2)
    glay.addLayout(row)

    stack = QStackedWidget(good_host)
    p1 = QLabel("Page 1", stack)
    p2 = QLabel("Page 2", stack)
    stack.addWidget(p1)
    stack.addWidget(p2)
    stack.setCurrentWidget(p1)
    glay.addWidget(stack)

    zero_helper = QWidget(good_host)
    zero_helper.setObjectName("zeroHelper")
    zero_helper.setGeometry(10, 10, 0, 0)

    good_host.show()
    _flush(app)
    try:
        bad_res = mod.audit_widget_tree(
            bad_host,
            page="overlap_pos",
            theme="obsidian",
            theme_mode="synthetic",
            size_label="300x120",
            dpi_scale=1.0,
        )
        assert len(bad_res["overlap_violations"]) >= 1
        pair_names = {
            (v["objectName"], v["other_objectName"]) for v in bad_res["overlap_violations"]
        }
        assert ("overlapA", "overlapB") in pair_names or ("overlapB", "overlapA") in pair_names

        good_res = mod.audit_widget_tree(
            good_host,
            page="overlap_neg",
            theme="obsidian",
            theme_mode="synthetic",
            size_label="360x160",
            dpi_scale=1.0,
        )
        assert len(good_res["overlap_violations"]) == 0
    finally:
        bad_host.close()
        bad_host.deleteLater()
        good_host.close()
        good_host.deleteLater()
        _flush(app)


def test_synthetic_clip_positive_and_negative_detectors(app):
    mod = _import_audit_module()

    host = QWidget()
    host.setObjectName("clipHost")
    host.resize(320, 220)
    lay = QVBoxLayout(host)

    # Positive: text label squeezed shorter than fontMetrics().height()
    clipped = QLabel("Clipped Vertical Text", host)
    clipped.setObjectName("clippedLbl")
    clipped.setFixedHeight(6)
    lay.addWidget(clipped)

    # Negative: normal height text label
    ok_lbl = QLabel("Normal Text Height", host)
    ok_lbl.setObjectName("okLbl")
    ok_lbl.setMinimumHeight(28)
    lay.addWidget(ok_lbl)

    # Negative: icon-only button (empty text) with compact height -> excluded
    icon_btn = QPushButton("", host)
    icon_btn.setObjectName("iconOnlyBtn")
    icon_btn.setFixedSize(10, 10)
    lay.addWidget(icon_btn)

    # Negative: 0-text divider label -> excluded
    empty_lbl = QLabel("", host)
    empty_lbl.setObjectName("emptyDividerLbl")
    empty_lbl.setFixedHeight(2)
    lay.addWidget(empty_lbl)

    host.show()
    _flush(app)
    try:
        res = mod.audit_widget_tree(
            host,
            page="clip_test",
            theme="obsidian",
            theme_mode="synthetic",
            size_label="320x220",
            dpi_scale=1.0,
        )
        clip_names = {v["objectName"] for v in res["clip_violations"]}
        assert "clippedLbl" in clip_names
        assert "okLbl" not in clip_names
        assert "iconOnlyBtn" not in clip_names
        assert "emptyDividerLbl" not in clip_names
    finally:
        host.close()
        host.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Real StudioWindow core shell 4-theme audit (cold-start + hot-switch)
# ---------------------------------------------------------------------------
def test_core_shell_four_theme_audit_and_report_schema(app, tmp_path, monkeypatch):
    mod = _import_audit_module()

    sb_appdata = tmp_path / "sandbox" / "appdata"
    sb_local = tmp_path / "sandbox" / "localappdata"
    out_dir = tmp_path / "audit_out"
    sb_appdata.mkdir(parents=True, exist_ok=True)
    sb_local.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(sb_appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_local))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    report = mod.run_visual_audit(
        out_dir=out_dir,
        themes=("obsidian", "midnight", "alabaster", "paper"),
        sizes=("1260x830",),
        dpi_scales=(1.0,),
        pages=("capture", "transfers", "control", "command_palette", "quick_help"),
        run_dpi_subprocesses=False,
        app=app,
    )

    report_path = out_dir / "visual-audit-report.json"
    assert report_path.is_file()
    loaded = json.loads(report_path.read_text(encoding="utf-8"))

    for key in (
        "themes",
        "sizes",
        "dpi_scales",
        "contrast_violations",
        "overlap_violations",
        "clip_violations",
        "violations",
    ):
        assert key in loaded, f"Missing required summary key: {key}"

    assert set(loaded["themes"]) == {"obsidian", "midnight", "alabaster", "paper"}
    assert loaded["sizes"] == ["1260x830"]
    assert loaded["dpi_scales"] == [1.0]
    assert isinstance(loaded["contrast_violations"], int)
    assert isinstance(loaded["overlap_violations"], int)
    assert isinstance(loaded["clip_violations"], int)
    assert isinstance(loaded["violations"], list)
    assert report["theme_modes_tested"] == ["cold_start", "hot_switch"]

    # Screenshots exist and are non-blank valid PNGs
    pngs = list(out_dir.glob("*.png"))
    assert len(pngs) >= 4
    sample_img = QImage(str(pngs[0]))
    assert not sample_img.isNull()
    assert sample_img.width() >= 940 and sample_img.height() >= 620

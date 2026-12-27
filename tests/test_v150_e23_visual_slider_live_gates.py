"""v1.5.0 E23 Visual & Interaction Audit Gates: Horizontal Click-Jump Sliders & Live Left-Bottom Dedup."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sys

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)

from cozone.gui.studio import page_library as page_library_mod
from cozone.gui.studio.cinema_player import _ClickJumpSlider
from tests import qt_helpers
from tools import release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIT_PATH = REPO_ROOT / "tools" / "studio_visual_audit.py"
THIS_TEST_PATH = Path(__file__).resolve()

E23_OWNED_FILES = (
    AUDIT_PATH,
    THIS_TEST_PATH,
)


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        qapp.processEvents()


def _import_audit_module():
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import studio_visual_audit  # type: ignore[import-not-found]

    return studio_visual_audit


class _CompliantClickJumpSlider(QSlider):
    """Minimal compliant horizontal click-to-jump slider for negative-control testing."""

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            groove = self.style().subControlRect(
                QStyle.ComplexControl.CC_Slider,
                opt,
                QStyle.SubControl.SC_SliderGroove,
                self,
            )
            handle = self.style().subControlRect(
                QStyle.ComplexControl.CC_Slider,
                opt,
                QStyle.SubControl.SC_SliderHandle,
                self,
            )
            x = event.position().x()
            if groove.isValid() and groove.width() > max(4, handle.width()):
                span_min = groove.x() + handle.width() // 2
                span_len = max(1, groove.width() - handle.width())
            else:
                span_min = 0
                span_len = max(1, self.width() - 1)
            pos = max(0, min(span_len, int(round(x)) - span_min))
            val = QStyle.sliderValueFromPosition(
                self.minimum(),
                self.maximum(),
                pos,
                span_len,
                opt.upsideDown,
            )
            self.setValue(int(val))
            self.setSliderDown(True)
            self.sliderPressed.emit()
            self.sliderMoved.emit(int(val))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self.setSliderDown(False)
            self.sliderReleased.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


# ---------------------------------------------------------------------------
# 1. Static Hygiene: LF, No BOM, Zero Disclosure, Zero Bare Except, Backward Compat
# ---------------------------------------------------------------------------
def test_e23_files_lf_encoding_zero_disclosure_and_zero_bare_except() -> None:
    for path in E23_OWNED_FILES:
        assert path.is_file(), f"Missing E23 file: {path}"
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path.name}"
        if path != THIS_TEST_PATH:
            text = raw.decode("utf-8")
            hits = release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text)
            assert hits == [], f"Forbidden disclosure hit(s) in {path.name}: {hits}"

    source = AUDIT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(AUDIT_PATH))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        is_bare = node.type is None
        is_broad = isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
        is_pass = len(node.body) == 1 and (
            isinstance(node.body[0], ast.Pass)
            or (
                isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and node.body[0].value.value is Ellipsis
            )
        )
        if is_bare:
            offenders.append(f"L{node.lineno}: bare except:")
        elif is_broad and is_pass:
            offenders.append(f"L{node.lineno}: except {node.type.id}: pass")
    assert offenders == [], "Forbidden except handler(s) in studio_visual_audit.py:\n" + "\n".join(offenders)


# ---------------------------------------------------------------------------
# 2. Unit Controls: check_horizontal_sliders_click_to_jump (Positive & Negative)
# ---------------------------------------------------------------------------
def test_check_horizontal_sliders_click_to_jump_detects_plain_qslider_and_passes_compliant(
    app: QApplication,
) -> None:
    mod = _import_audit_module()

    # Positive control: plain QSlider widgets mirroring pre-E15 Live volume (0..100, val=85)
    # and pre-E05 Library zoom (150..260, val=196) MUST both be detected as violations!
    bad_host = QWidget()
    bad_host.setObjectName("badSliderHost")
    bad_host.resize(420, 120)
    bad_lay = QHBoxLayout(bad_host)

    plain_vol = QSlider(Qt.Orientation.Horizontal, bad_host)
    plain_vol.setObjectName("studioLiveStageVolSlider")
    plain_vol.setRange(0, 100)
    plain_vol.setValue(85)
    plain_vol.setFixedWidth(84)
    bad_lay.addWidget(plain_vol)

    plain_zoom = QSlider(Qt.Orientation.Horizontal, bad_host)
    plain_zoom.setObjectName("libraryTileSlider")
    plain_zoom.setRange(150, 260)
    plain_zoom.setValue(196)
    plain_zoom.setFixedWidth(72)
    bad_lay.addWidget(plain_zoom)

    # Non-applicable sliders that MUST be skipped cleanly (vertical, 0-span, disabled, hidden)
    vert_slider = QSlider(Qt.Orientation.Vertical, bad_host)
    vert_slider.setRange(0, 100)
    vert_slider.setFixedHeight(60)
    bad_lay.addWidget(vert_slider)

    zero_span = QSlider(Qt.Orientation.Horizontal, bad_host)
    zero_span.setRange(0, 0)
    zero_span.setFixedWidth(80)
    bad_lay.addWidget(zero_span)

    disabled_slider = QSlider(Qt.Orientation.Horizontal, bad_host)
    disabled_slider.setRange(0, 100)
    disabled_slider.setEnabled(False)
    disabled_slider.setFixedWidth(80)
    bad_lay.addWidget(disabled_slider)

    hidden_slider = QSlider(Qt.Orientation.Horizontal, bad_host)
    hidden_slider.setRange(0, 100)
    hidden_slider.setFixedWidth(80)
    hidden_slider.hide()
    bad_lay.addWidget(hidden_slider)

    bad_host.show()
    _flush(app)
    try:
        bad_res = mod.check_horizontal_sliders_click_to_jump(bad_host, app)
        assert bad_res["checked"] is True
        assert bad_res["ok"] is False
        assert bad_res["checked_sliders"] == 2
        assert bad_res["violation_count"] == 2
        viol_names = {v["objectName"] for v in bad_res["violations"]}
        assert viol_names == {"studioLiveStageVolSlider", "libraryTileSlider"}
        for v in bad_res["violations"]:
            assert v["ok"] is False
            assert v["error_ratio"] > 0.15
        # Original values MUST be restored after synthetic click probe
        assert plain_vol.value() == 85
        assert plain_zoom.value() == 196
    finally:
        bad_host.close()
        bad_host.deleteLater()
        _flush(app)

    # Negative control: compliant click-to-jump sliders (both shipped _ClickJumpSlider and
    # _CompliantClickJumpSlider across 0..100, 150..260, and inverted appearance) pass with 0 violations!
    good_host = QWidget()
    good_host.setObjectName("goodSliderHost")
    good_host.resize(460, 120)
    good_lay = QHBoxLayout(good_host)

    good_vol = _ClickJumpSlider(Qt.Orientation.Horizontal, good_host)
    good_vol.setObjectName("studioLiveStageVolSlider")
    good_vol.setRange(0, 100)
    good_vol.setValue(85)
    good_vol.setFixedWidth(84)
    good_lay.addWidget(good_vol)

    good_zoom = _CompliantClickJumpSlider(Qt.Orientation.Horizontal, good_host)
    good_zoom.setObjectName("libraryTileSlider")
    good_zoom.setRange(150, 260)
    good_zoom.setValue(196)
    good_zoom.setFixedWidth(72)
    good_lay.addWidget(good_zoom)

    good_inverted = _CompliantClickJumpSlider(Qt.Orientation.Horizontal, good_host)
    good_inverted.setObjectName("invertedJumpSlider")
    good_inverted.setRange(0, 100)
    good_inverted.setInvertedAppearance(True)
    good_inverted.setValue(80)
    good_inverted.setFixedWidth(100)
    good_lay.addWidget(good_inverted)

    good_host.show()
    _flush(app)
    try:
        good_res = mod.check_horizontal_sliders_click_to_jump(good_host, app)
        assert good_res["checked"] is True
        assert good_res["ok"] is True
        assert good_res["checked_sliders"] == 3
        assert good_res["violation_count"] == 0
        assert good_res["violations"] == []
        for s in good_res["samples"]:
            assert s["ok"] is True
            assert s["error_ratio"] <= 0.15
        assert good_vol.value() == 85
        assert good_zoom.value() == 196
        assert good_inverted.value() == 80
    finally:
        good_host.close()
        good_host.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 3. Unit Controls: check_live_left_bottom_no_duplicate_play_stop
# ---------------------------------------------------------------------------
def _make_synthetic_live_page(*, mode: str) -> QWidget:
    """Build a synthetic LiveHubPage matching either baseline defect or compliant E15 modes."""
    host = QWidget()
    host.setObjectName(f"syntheticLive_{mode}")
    host.resize(960, 560)
    root_lay = QVBoxLayout(host)
    splitter = QSplitter(Qt.Orientation.Horizontal, host)
    root_lay.addWidget(splitter, 1)

    directory = QWidget(splitter)
    host._directory = directory
    left_lay = QVBoxLayout(directory)
    side_stack = QStackedWidget(directory)
    host._side_stack = side_stack
    left_lay.addWidget(side_stack, 1)

    epg_page = QWidget(side_stack)
    epg_lay = QVBoxLayout(epg_page)
    epg_lay.addWidget(QLabel("频道列表占位", epg_page), 1)

    bottom_row = QHBoxLayout()
    policy_btn = QPushButton("播放策略", epg_page)
    policy_btn.setProperty("pill", True)
    host._policy_toggle_btn = policy_btn
    bottom_row.addWidget(policy_btn)
    bottom_row.addStretch(1)

    if mode == "baseline_duplicate":
        play_btn = QPushButton("播放", epg_page)
        play_btn.setProperty("tier", "primary")
        stop_btn = QPushButton("停止", epg_page)
        host.play_btn = play_btn
        host.stop_btn = stop_btn
        bottom_row.addWidget(play_btn)
        bottom_row.addWidget(stop_btn)
    elif mode == "compliant_hidden_stubs":
        play_btn = QPushButton("播放", epg_page)
        play_btn.setProperty("tier", "primary")
        play_btn.hide()
        stop_btn = QPushButton("停止", epg_page)
        stop_btn.hide()
        host.play_btn = play_btn
        host.stop_btn = stop_btn
        summary_lbl = QLabel("自动换台已开启", epg_page)
        bottom_row.addWidget(summary_lbl)
    elif mode in ("compliant_removed", "compliant_aliased_stage"):
        summary_lbl = QLabel("自动换台已开启", epg_page)
        bottom_row.addWidget(summary_lbl)

    epg_lay.addLayout(bottom_row)
    side_stack.addWidget(epg_page)

    right_panel = QWidget(splitter)
    right_lay = QVBoxLayout(right_panel)
    right_lay.addWidget(QLabel("播放器舞台", right_panel), 1)
    stage_ctrl_bar = QFrame(right_panel)
    stage_ctrl_bar.setObjectName("studioLiveStageCtrlBar")
    scb_lay = QHBoxLayout(stage_ctrl_bar)
    stage_play_btn = QPushButton("播放", stage_ctrl_bar)
    stage_play_btn.setObjectName("studioLiveStagePlayBtn")
    stage_play_btn.setProperty("tier", "primary")
    recall_btn = QPushButton("回看", stage_ctrl_bar)
    scb_lay.addWidget(stage_play_btn)
    scb_lay.addWidget(recall_btn)
    scb_lay.addStretch(1)
    right_lay.addWidget(stage_ctrl_bar)

    host.stage_ctrl_bar = stage_ctrl_bar
    host.stage_play_btn = stage_play_btn
    if mode == "compliant_aliased_stage":
        host.play_btn = stage_play_btn

    return host


def test_check_live_left_bottom_no_duplicate_play_stop_positive_and_negative(
    app: QApplication,
) -> None:
    mod = _import_audit_module()

    bad = _make_synthetic_live_page(mode="baseline_duplicate")
    bad.show()
    _flush(app)
    try:
        res_bad = mod.check_live_left_bottom_no_duplicate_play_stop(bad, app)
        assert res_bad["checked"] is True
        assert res_bad["ok"] is False
        assert res_bad["right_stage_ctrl_bar_visible"] is True
        assert res_bad["duplicate_buttons_count"] == 2
        dup_texts = {item["text"] for item in res_bad["duplicate_buttons"]}
        assert dup_texts == {"播放", "停止"}
        # Legitimate "播放策略" button and right-stage "播放" button must NOT be flagged
        assert "播放策略" not in dup_texts
        assert all(item["objectName"] != "studioLiveStagePlayBtn" for item in res_bad["duplicate_buttons"])
    finally:
        bad.close()
        bad.deleteLater()
        _flush(app)

    for compliant_mode in ("compliant_removed", "compliant_hidden_stubs", "compliant_aliased_stage"):
        good = _make_synthetic_live_page(mode=compliant_mode)
        good.show()
        _flush(app)
        try:
            res_good = mod.check_live_left_bottom_no_duplicate_play_stop(good, app)
            assert res_good["checked"] is True, compliant_mode
            assert res_good["ok"] is True, f"{compliant_mode}: {res_good['violations']}"
            assert res_good["right_stage_ctrl_bar_visible"] is True, compliant_mode
            assert res_good["duplicate_buttons_count"] == 0, compliant_mode
            assert res_good["violations"] == [], compliant_mode
        finally:
            good.close()
            good.deleteLater()
            _flush(app)


# ---------------------------------------------------------------------------
# 4. CLI Gate --fail-on-v150-regressions & evaluate_v150_regressions
# ---------------------------------------------------------------------------
def test_evaluate_v150_regressions_and_cli_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _import_audit_module()

    parser = mod._build_arg_parser()
    default_ns = parser.parse_args(["--out-dir", str(tmp_path)])
    assert default_ns.fail_on_v150_regressions is False
    assert default_ns.fail_on_v140_regressions is False
    assert default_ns.fail_on_v115_regressions is False
    assert (
        parser.parse_args(["--out-dir", str(tmp_path), "--fail-on-v150-regressions"]).fail_on_v150_regressions
        is True
    )

    sb_app = tmp_path / "sandbox" / "appdata"
    sb_loc = tmp_path / "sandbox" / "localappdata"
    out_dir = tmp_path / "v150_cli_out"
    sb_app.mkdir(parents=True, exist_ok=True)
    sb_loc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))

    base_clean = {
        "themes": ["obsidian", "alabaster"],
        "sizes": ["1260x830"],
        "dpi_scales": [1.0],
        "pages_audited": ["live", "library"],
        "contrast_violations": 0,
        "overlap_violations": 0,
        "clip_violations": 0,
        "left_edge_clip_violations": 0,
        "hex_leak_violations": 0,
        "library_stats_badge_clip_violations": 0,
        "library_stats_badge_ok": True,
        "omnibar_cmd_btn_restore_ok": True,
        "slider_click_jump_violations": 0,
        "slider_click_jump_ok": True,
        "live_left_bottom_dedup_violations": 0,
        "live_left_bottom_dedup_ok": True,
        "omnibar_workspace_dedup": True,
        "tooltip_size_ok": True,
        "workspace_switch_p95_ms": 18.0,
        "disabled_contrast_count": 0,
        "screenshots": [],
        "elapsed_seconds": 0.1,
        "summary": {
            "rogue_popups": 0,
            "slider_click_jump_violations": 0,
            "slider_click_jump_ok": True,
            "live_left_bottom_dedup_violations": 0,
            "live_left_bottom_dedup_ok": True,
        },
    }
    assert mod.evaluate_v150_regressions(base_clean) == []
    monkeypatch.setattr(mod, "run_visual_audit", lambda **_kw: base_clean)
    assert mod.main(["--out-dir", str(out_dir), "--fail-on-v150-regressions"]) == 0

    for patch in (
        {"slider_click_jump_violations": 2, "slider_click_jump_ok": False},
        {"live_left_bottom_dedup_violations": 2, "live_left_bottom_dedup_ok": False},
        {
            "slider_click_jump_violations": 2,
            "slider_click_jump_ok": False,
            "live_left_bottom_dedup_violations": 2,
            "live_left_bottom_dedup_ok": False,
        },
    ):
        dirty = {**base_clean, **patch}
        reasons = mod.evaluate_v150_regressions(dirty)
        assert len(reasons) >= 1
        monkeypatch.setattr(mod, "run_visual_audit", lambda _d=dirty, **_kw: _d)
        assert mod.main(["--out-dir", str(out_dir), "--fail-on-v150-regressions"]) == 1
        # Backward compatibility: without --fail-on-v150-regressions, v1.3.0/v1.4.0 CLI callers still pass
        assert mod.main(["--out-dir", str(out_dir), "--fail-on-v140-regressions"]) == 0
        assert mod.main(["--out-dir", str(out_dir)]) == 0


# ---------------------------------------------------------------------------
# 5. Real Offscreen StudioWindow Verification (Wave-1 Baseline Detection + Wave-2 Compliance)
# ---------------------------------------------------------------------------
def test_real_studio_window_v150_slider_and_live_dedup_gates(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _import_audit_module()

    sb_app = tmp_path / "sandbox" / "appdata"
    sb_loc = tmp_path / "sandbox" / "localappdata"
    out_dir = tmp_path / "e23_real_audit"
    sb_app.mkdir(parents=True, exist_ok=True)
    sb_loc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    # 5a. Direct single-argument checks against a real offscreen StudioWindow
    win = mod._create_studio_window(app, theme="obsidian", sandbox_downloads=tmp_path / "dl")
    try:
        win.resize(1260, 830)
        mod._flush_events(app, 6)

        slider_res = mod.check_horizontal_sliders_click_to_jump(win, app, pages=("live", "library"))
        live_res = mod.check_live_left_bottom_no_duplicate_play_stop(win, app)

        assert slider_res["checked"] is True
        assert slider_res["checked_sliders"] >= 2
        assert {"live", "library"} <= set(slider_res["pages_checked"])
        assert live_res["checked"] is True
        assert live_res["right_stage_ctrl_bar_visible"] is True

        e05_merged = hasattr(page_library_mod, "collect_sibling_video_episodes")
        e15_merged = hasattr(win.page_live, "_epg_tick_timer")

        live_slider_samples = [
            s for s in slider_res["samples"] if s["raw_objectName"] == "studioLiveStageVolSlider"
        ]
        lib_slider_samples = [s for s in slider_res["samples"] if s["page"] == "library"]
        assert len(live_slider_samples) == 1
        assert len(lib_slider_samples) == 1

        if not e15_merged:
            # Wave-1 unmerged v1.4.0 baseline: MUST detect both Live volume pageStep drift AND duplicate Play/Stop!
            assert live_slider_samples[0]["ok"] is False, live_slider_samples[0]
            assert live_slider_samples[0]["error_ratio"] > 0.15
            assert live_res["ok"] is False
            assert live_res["duplicate_buttons_count"] >= 2
            assert {"播放", "停止"} <= {b["text"] for b in live_res["duplicate_buttons"]}
        else:
            # Wave-2 post-E15 merge: MUST pass with 0 violations!
            assert live_slider_samples[0]["ok"] is True, live_slider_samples[0]
            assert live_res["ok"] is True, live_res["violations"]
            assert live_res["duplicate_buttons_count"] == 0

        if not e05_merged:
            # Wave-1 unmerged v1.4.0 baseline: MUST detect Library zoom slider pageStep drift!
            assert lib_slider_samples[0]["ok"] is False, lib_slider_samples[0]
            assert lib_slider_samples[0]["error_ratio"] > 0.15
        else:
            # Wave-2 post-E05 merge: MUST pass with 0 violations!
            assert lib_slider_samples[0]["ok"] is True, lib_slider_samples[0]
    finally:
        mod._dismiss_overlays(win, app)
        mod._shutdown_studio_window(app, win)

    # 5b. Full Dual-Theme run_visual_audit integration preserves v1.3.0/v1.4.0 gates & populates v1.5.0 schema
    report = mod.run_visual_audit(
        out_dir=out_dir,
        themes=mod.ALL_THEMES,
        sizes=("1260x830",),
        dpi_scales=(1.0,),
        pages=("live", "library", "control"),
        run_dpi_subprocesses=False,
        audit_secondary_windows=False,
        fail_on_rogue_popups=True,
        fail_on_hex_leaks=True,
        fail_on_v140_regressions=True,
        measure_workspace_switch=False,
        app=app,
    )

    loaded = json.loads((out_dir / "visual-audit-report.json").read_text(encoding="utf-8"))
    assert report["engine_version"] == "2.1"
    assert loaded["contrast_violations"] == 0, loaded["violations"]
    assert loaded["overlap_violations"] == 0, loaded["violations"]
    assert loaded["clip_violations"] == 0, loaded["violations"]
    assert loaded["left_edge_clip_violations"] == 0, loaded["left_edge_clip_items"]
    assert loaded["hex_leak_violations"] == 0, loaded["hex_leak_items"]
    assert loaded["library_stats_badge_clip_violations"] == 0, loaded["library_stats_badge_clip_items"]
    assert loaded["summary"]["rogue_popups"] == 0

    assert loaded["slider_click_jump_details"]["checked_count"] >= 4
    assert {"live", "library"} <= set(loaded["slider_click_jump_details"]["pages_checked"])
    assert loaded["live_left_bottom_dedup_details"]["checked_count"] >= 2

    e05_merged = hasattr(page_library_mod, "collect_sibling_video_episodes")
    v150_failures = mod.evaluate_v150_regressions(loaded)
    if not e05_merged:
        assert loaded["slider_click_jump_ok"] is False
        assert loaded["slider_click_jump_violations"] >= 2
        assert loaded["live_left_bottom_dedup_ok"] is False
        assert loaded["live_left_bottom_dedup_violations"] >= 2
        assert len(v150_failures) == 2
    else:
        assert loaded["slider_click_jump_ok"] is True, loaded["slider_click_jump_items"]
        assert loaded["live_left_bottom_dedup_ok"] is True, loaded["live_left_bottom_dedup_items"]
        assert v150_failures == []

    for theme_name in ("obsidian", "alabaster"):
        shot = out_dir / f"S23_theme_{theme_name}_1260x830.png"
        assert shot.is_file(), f"Missing screenshot: {shot}"
        img = QImage(str(shot))
        assert not img.isNull() and img.width() == 1260 and img.height() == 830

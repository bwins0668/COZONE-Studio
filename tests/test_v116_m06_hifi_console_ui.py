"""v1.1.6 M06 GUI tests: Universal Audiophile HiFi Acoustic Console Drawer/Dialog."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QRect
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QPushButton,
    QSlider,
    QWidget,
)

from cozone.gui.studio.hifi_console_view import (
    DEFAULT_PEQ_FREQS_HZ,
    HIFI_CONSOLE_PRESETS,
    HiFiConsoleDialog,
    HiFiConsoleDrawer,
    PeqResponseCanvas,
    SignalPathGraphWidget,
    SpectralCutoffBar,
    _looks_like_usb_dac,
    compute_peq_response_curve,
    compute_safe_preamp_db,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme, wcag_contrast_ratio
from tests import qt_helpers
from tests.test_v091_copy_guard import brand_violations, hype_violations, tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEW_SOURCE = REPO_ROOT / "cozone" / "gui" / "studio" / "hifi_console_view.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _flush(qapp: QApplication, ticks: int = 3) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        qapp.processEvents()


def _sample_endpoints() -> list[dict]:
    return [
        {
            "device_id": "mmdev-xduoo-ta22",
            "display_name": "2- xDuoo USB Audio",
            "is_default": False,
            "is_usb_dac": True,
            "native_sample_rates": (44100, 48000, 88200, 96000, 176400, 192000, 384000),
            "max_bit_depth": 32,
            "supports_exclusive": True,
        },
        {
            "device_id": "mmdev-realtek-spk",
            "display_name": "Realtek High Definition Audio",
            "is_default": True,
            "is_usb_dac": False,
            "native_sample_rates": (44100, 48000),
            "max_bit_depth": 24,
            "supports_exclusive": False,
        },
    ]


def _sample_hires_report() -> dict:
    return {
        "verdict": "TRUE_HIRES_MASTER",
        "verdict_zh": "真 Hi-Res 母带",
        "confidence": 0.96,
        "sample_rate": 96000,
        "bit_depth": 24,
        "cutoff_khz": 42.4,
        "integrated_lufs": -14.2,
        "true_peak_dbtp": -0.8,
        "dynamic_range_lra": 11.4,
        "replaygain_track_db": -3.8,
        "summary_zh": "24bit/96kHz 有效超声频谱延展至 40kHz+，确认为真 Hi-Res 母带。",
    }


def _avg_luma(img: QImage) -> float:
    scaled = img.scaled(96, 72)
    total = 0.0
    count = scaled.width() * scaled.height()
    for y in range(scaled.height()):
        for x in range(scaled.width()):
            c = scaled.pixelColor(x, y)
            total += 0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()
    return total / max(1, count)


def _assert_no_horizontal_clipping(drawer: HiFiConsoleDrawer) -> None:
    vp = drawer._scroll.viewport()
    vp_w = vp.width()
    body_w = drawer._body_host.width()
    assert body_w <= vp_w + 2, f"Console body overflows viewport horizontally: body={body_w} > vp={vp_w}"
    assert drawer._scroll.horizontalScrollBar().maximum() == 0

    for child in drawer._body_host.findChildren(QWidget):
        if not child.isVisible() or child.width() <= 0 or child.height() <= 0:
            continue
        if isinstance(child, (QPushButton, QComboBox, QCheckBox, QSlider, SignalPathGraphWidget, PeqResponseCanvas, SpectralCutoffBar)):
            tl = child.mapTo(vp, child.rect().topLeft())
            rect = QRect(tl, child.size())
            assert rect.left() >= -1, f"Left clip on {child.objectName() or type(child).__name__}: {rect}"
            assert rect.right() <= vp_w + 2, f"Right clip on {child.objectName() or type(child).__name__}: {rect} > {vp_w}"


# ---------------------------------------------------------------------------
# 1. Static Source Guards (Zero #hex QSS, Tooltips <= 20, Copy Guard)
# ---------------------------------------------------------------------------
def test_zero_hex_literals_in_hifi_console_source() -> None:
    src = VIEW_SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(src)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if HEX_LITERAL_RE.search(node.value):
                hits.append((node.lineno, node.value))
    assert not hits, f"Found hardcoded #hex color literal(s) in hifi_console_view.py: {hits}"


def test_tooltips_and_copy_guard_compliance(app: QApplication) -> None:
    src = VIEW_SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(src)
    assert hype_violations("studio/hifi_console_view.py", tree) == []
    assert brand_violations("studio/hifi_console_view.py", tree) == []
    assert tooltip_violations("studio/hifi_console_view.py", tree) == []

    drawer = HiFiConsoleDrawer()
    try:
        for widget in drawer.findChildren(QWidget):
            tip = widget.toolTip()
            if tip:
                compact = re.sub(r"\s+", "", tip)
                assert len(compact) <= 20, f"Tooltip exceeds 20 chars on {widget.objectName()}: {tip!r}"
    finally:
        drawer.deleteLater()
        _flush(app)


def test_universal_labels_and_zero_hardcoded_model_copy(app: QApplication) -> None:
    """All user-visible titles, presets, pad toggles, and defaults use universal audiophile labels."""
    forbidden_ui = re.compile(r"HD\s*490|490\s*PRO|HD490|TA-22|xDuoo|Sennheiser")
    src = VIEW_SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Exact user-visible model names must never appear anywhere in hifi_console_view.py literals.
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not forbidden_ui.search(node.value), (
                f"User-visible hardware model string found at line {node.lineno}: {node.value!r}"
            )

    # Passive lowercase USB DAC detection helper still recognizes OS-reported DAC strings.
    assert _looks_like_usb_dac("2- xDuoo USB Audio") is True
    assert _looks_like_usb_dac("Realtek High Definition Audio") is False

    dlg = HiFiConsoleDialog()
    drawer = dlg.console
    try:
        assert dlg.windowTitle() == "HiFi 纯净声学控制台"
        assert drawer.title_lbl.text() == "HiFi 纯净声学控制台"
        assert drawer.subtitle_lbl.text() == "WASAPI 独占直通 · DoP 原生母带 · 64-bit 参数均衡"

        preset_labels = {p.preset_id: (p.label, p.short_label) for p in HIFI_CONSOLE_PRESETS}
        assert preset_labels["bit_perfect_bypass"] == ("原音直通", "原音直通")
        assert preset_labels["hd490_producing_ref"] == ("开放式 · 天鹅绒校准", "天鹅绒校准")
        assert preset_labels["hd490_mixing_pleasure"] == ("开放式 · 织物监听", "织物监听")
        assert preset_labels["hd490_ta22_tube_synergy"] == ("胆味 · 电子管协同", "胆味协同")

        assert drawer.pad_coupling_lbl.text() == "耳罩声学耦合："
        assert drawer.pad_buttons["producing"].text() == "天鹅绒耳罩"
        assert drawer.pad_buttons["mixing"].text() == "织物监听耳罩"

        # Verify every visible label, button, checkbox, tooltip, and signal-path node is model-free
        for widget in drawer.findChildren(QWidget):
            for attr in ("text", "toolTip", "accessibleName"):
                fn = getattr(widget, attr, None)
                if callable(fn):
                    val = str(fn() or "")
                    assert not forbidden_ui.search(val), f"Model string leaked in {widget.objectName()}.{attr}(): {val!r}"
        for node in drawer.signal_path_graph.nodes():
            assert not forbidden_ui.search(node["title"])
            assert not forbidden_ui.search(node["spec"])

        # Pad toggle stays synchronized with producing/mixing presets
        drawer.preset_buttons["hd490_producing_ref"].click()
        assert drawer.pad_buttons["producing"].isChecked()
        assert drawer.current_config()["pad_mode"] == "producing"

        drawer.pad_buttons["mixing"].click()
        assert drawer.pad_buttons["mixing"].isChecked()
        assert drawer.current_config()["pad_mode"] == "mixing"
        assert drawer.current_config()["preset_id"] == "hd490_mixing_pleasure"
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 2. WCAG 2.1 Contrast >= 4.5:1 Across All 4 Themes
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_wcag_contrast_across_all_four_themes(app: QApplication, theme_name: str) -> None:
    drawer = HiFiConsoleDrawer()
    try:
        drawer.apply_theme(theme_name)
        drawer.set_endpoints(_sample_endpoints())
        drawer.set_authenticity_report(_sample_hires_report())
        _flush(app)

        pal = drawer.resolved_theme_palette()
        pairs = (
            ("surface_text", "surface_bg"),
            ("surface_muted", "surface_bg"),
            ("card_text", "card_bg"),
            ("card_muted", "card_bg"),
            ("card2_text", "card2_bg"),
            ("input_text", "input_bg"),
            ("accent_fg", "accent_bg"),
            ("ok_fg", "ok_bg"),
            ("warn_fg", "warn_bg"),
            ("err_fg", "err_bg"),
        )
        for fg_k, bg_k in pairs:
            ratio = wcag_contrast_ratio(pal[fg_k], pal[bg_k])
            assert ratio >= 4.5, f"{theme_name} {fg_k} on {bg_k} contrast {ratio:.2f} < 4.5"

        for badge in (
            drawer.header_status_badge,
            drawer.usb_dac_badge,
            drawer.verdict_badge,
            drawer.cutoff_badge,
            drawer.lufs_badge,
            drawer.dr_badge,
            drawer.true_peak_badge,
        ):
            fg_hex, bg_hex = badge.resolved_colors()
            ratio = wcag_contrast_ratio(fg_hex, bg_hex)
            assert ratio >= 4.5, f"{theme_name} badge {badge.text()!r} contrast {ratio:.2f} < 4.5"
    finally:
        drawer.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 3. Signal Path Purity Topology Transitions & Telemetry
# ---------------------------------------------------------------------------
def test_signal_path_bit_perfect_to_dsp_mode_transitions(app: QApplication) -> None:
    drawer = HiFiConsoleDrawer()
    try:
        drawer.set_endpoints(_sample_endpoints())
        graph = drawer.signal_path_graph
        nodes = graph.nodes()
        assert len(nodes) == 6
        assert tuple(n["title"] for n in nodes) == (
            "音源母带",
            "64-bit 解码",
            "DSP 直通/校准",
            "WASAPI 独占/共享",
            "DAC 硬件",
            "耳机终端",
        )
        assert graph.is_bit_perfect is True
        assert graph.status_pill_text == "Bit-Perfect 纯净直通"
        assert nodes[2]["spec"] == "Bit-Perfect"
        assert nodes[3]["spec"] == "WASAPI 独占"
        assert nodes[5]["spec"] == "参考监听终端"

        # Switch to Velour Acoustic Calibration preset -> DSP active
        drawer.preset_buttons["hd490_producing_ref"].click()
        assert graph.is_bit_perfect is False
        assert graph.status_pill_text == "高解析 DSP 校准"
        assert "天鹅绒校准" in graph.nodes()[2]["spec"]

        # Reset back to Bit-Perfect bypass
        drawer.reset_eq_btn.click()
        assert graph.is_bit_perfect is True
        assert graph.status_pill_text == "Bit-Perfect 纯净直通"
        assert graph.nodes()[2]["spec"] == "Bit-Perfect"
    finally:
        drawer.deleteLater()
        _flush(app)


def test_transport_mode_toggle_and_telemetry_updates(app: QApplication) -> None:
    drawer = HiFiConsoleDrawer()
    seen_modes: list[str] = []
    drawer.transport_mode_changed.connect(seen_modes.append)
    try:
        drawer.transport_buttons["wasapi_shared_hifi"].click()
        assert seen_modes == ["wasapi_shared_hifi"]
        assert drawer.signal_path_graph.is_bit_perfect is False
        assert drawer.signal_path_graph.status_pill_text == "WASAPI 共享高解析"
        assert drawer.signal_path_graph.nodes()[3]["spec"] == "WASAPI 共享"

        drawer.transport_buttons["qt_multimedia"].click()
        assert seen_modes == ["wasapi_shared_hifi", "qt_multimedia"]
        assert drawer.signal_path_graph.status_pill_text == "标准兼容模式"
        assert drawer.signal_path_graph.nodes()[3]["spec"] == "标准兼容"

        drawer.transport_buttons["wasapi_exclusive"].click()
        assert seen_modes[-1] == "wasapi_exclusive"
        assert drawer.signal_path_graph.is_bit_perfect is True

        # Live telemetry update with DSD64 DoP & external USB DAC
        drawer.set_telemetry(
            {
                "transport_mode": "wasapi_exclusive",
                "bit_perfect": True,
                "source_format": "DSD64 2.8MHz",
                "device_label": "Studio USB DAC",
                "headphone_label": "开放式参考监听",
                "dop_active": True,
                "dsp_active": False,
            }
        )
        nodes = drawer.signal_path_graph.nodes()
        assert nodes[0]["spec"] == "DSD64 2.8MHz"
        assert nodes[1]["spec"] == "DoP 1.1 直包"
        assert nodes[4]["spec"] == "Studio USB DAC"
        assert nodes[5]["spec"] == "开放式参考监听"
    finally:
        drawer.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Hardware Endpoints, USB DAC Badge & Device Selection Signal
# ---------------------------------------------------------------------------
def test_endpoints_usb_dac_badge_and_device_selection_signal(app: QApplication) -> None:
    drawer = HiFiConsoleDrawer()
    selected_ids: list[str] = []
    drawer.device_selected.connect(selected_ids.append)
    try:
        drawer.resize(940, 620)
        drawer.show()
        _flush(app)

        # Initially empty -> USB DAC badge hidden
        assert drawer.usb_dac_badge.isHidden()

        # Populate with xDuoo USB DAC + onboard audio
        drawer.set_endpoints(_sample_endpoints())
        _flush(app)
        assert not drawer.usb_dac_badge.isHidden()
        assert drawer.usb_dac_badge.text() == "检测到外置 USB DAC · 推荐开启独占直通"
        assert drawer.current_config()["device_id"] == "mmdev-xduoo-ta22"
        assert "384kHz" in drawer.device_spec_lbl.text()

        # Switch combo to Realtek -> emits device_selected
        drawer.device_combo.setCurrentIndex(1)
        assert selected_ids == ["mmdev-realtek-spk"]
        assert drawer.current_config()["device_id"] == "mmdev-realtek-spk"

        # Endpoints without USB DAC hide USB DAC badge
        drawer.set_endpoints([_sample_endpoints()[1]])
        assert drawer.usb_dac_badge.isHidden()
    finally:
        drawer.close()
        drawer.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 5. HD 490 PRO x TA-22 Presets, Interactive PEQ Curve & Preamp Headroom
# ---------------------------------------------------------------------------
def test_hd490_presets_update_peq_curve_and_negative_preamp(app: QApplication) -> None:
    drawer = HiFiConsoleDrawer()
    emitted: list[dict] = []
    drawer.config_changed.connect(emitted.append)
    try:
        assert len(HIFI_CONSOLE_PRESETS) == 7
        assert len(drawer.band_sliders) == 10

        # Producing (Velour) pads preset
        drawer.preset_buttons["hd490_producing_ref"].click()
        cfg_velour = drawer.current_config()
        assert cfg_velour["preset_id"] == "hd490_producing_ref"
        assert cfg_velour["bypass_dsp"] is False
        assert cfg_velour["preamp_db"] < 0.0
        assert f"{cfg_velour['preamp_db']:+.1f} dB" in drawer.preamp_label.text()
        velour_curve = drawer.peq_canvas.curve_points
        assert any(abs(db) > 1.5 for _, db in velour_curve)

        # Mixing (Fabric) pads preset has stronger sub-bass compensation -> deeper negative preamp
        drawer.preset_buttons["hd490_mixing_pleasure"].click()
        cfg_fabric = drawer.current_config()
        assert cfg_fabric["preset_id"] == "hd490_mixing_pleasure"
        assert cfg_fabric["band_gains_db"][0] > cfg_velour["band_gains_db"][0]
        assert cfg_fabric["preamp_db"] < cfg_velour["preamp_db"]
        assert drawer.peq_canvas.preamp_db == pytest.approx(cfg_fabric["preamp_db"], abs=0.05)

        # TA-22 12AU7 tube synergy enables crossfeed
        drawer.preset_buttons["hd490_ta22_tube_synergy"].click()
        cfg_tube = drawer.current_config()
        assert cfg_tube["crossfeed_enabled"] is True
        assert cfg_tube["preamp_db"] < 0.0

        # Back to Bit-Perfect bypass -> flat 0dB curve and 0.0 dB preamp
        drawer.preset_buttons["bit_perfect_bypass"].click()
        cfg_bp = drawer.current_config()
        assert cfg_bp["bypass_dsp"] is True
        assert cfg_bp["bit_perfect"] is True
        assert cfg_bp["preamp_db"] == 0.0
        assert all(abs(db) < 1e-6 for _, db in drawer.peq_canvas.curve_points)
        assert len(emitted) >= 4
    finally:
        drawer.deleteLater()
        _flush(app)


def test_band_sliders_and_canvas_drag_switch_to_custom_peq(app: QApplication) -> None:
    drawer = HiFiConsoleDrawer()
    configs: list[dict] = []
    drawer.config_changed.connect(configs.append)
    try:
        # Drag 2kHz slider (index 6) to +3.5 dB
        drawer.band_sliders[6].setValue(35)
        cfg = drawer.current_config()
        assert cfg["preset_id"] == "custom_peq"
        assert drawer.preset_buttons["custom_peq"].isChecked()
        assert cfg["band_gains_db"][6] == pytest.approx(3.5, abs=0.05)
        assert cfg["preamp_db"] <= -3.5
        assert drawer.band_value_labels[6].text() == "+3.5"

        # Canvas drag signal updates slider and config in lockstep
        drawer.peq_canvas.band_dragged.emit(0, 4.0)
        cfg2 = drawer.current_config()
        assert drawer.band_sliders[0].value() == 40
        assert cfg2["band_gains_db"][0] == pytest.approx(4.0, abs=0.05)
        assert cfg2["preamp_db"] <= -4.0
        assert len(configs) >= 2
    finally:
        drawer.deleteLater()
        _flush(app)


def test_switches_and_config_roundtrip_without_feedback_loop(app: QApplication) -> None:
    drawer = HiFiConsoleDrawer()
    emitted: list[dict] = []
    drawer.config_changed.connect(emitted.append)
    try:
        drawer.set_endpoints(_sample_endpoints())
        drawer.dop_switch.setChecked(False)
        drawer.unity_volume_switch.setChecked(False)
        drawer.gapless_switch.setChecked(False)
        drawer.crossfeed_switch.setChecked(True)
        drawer.replaygain_switch.setChecked(True)

        snap = drawer.current_config()
        assert snap["dop_enabled"] is False
        assert snap["unity_volume_0db"] is False
        assert snap["gapless_enabled"] is False
        assert snap["crossfeed_enabled"] is True
        assert snap["replaygain_enabled"] is True
        assert snap["bit_perfect"] is False

        # set_config restores everything silently (no feedback emit)
        before_count = len(emitted)
        drawer.set_config(
            {
                "device_id": "mmdev-xduoo-ta22",
                "transport_mode": "wasapi_exclusive",
                "dop_enabled": True,
                "unity_volume_0db": True,
                "gapless_enabled": True,
                "preset_id": "hd490_producing_ref",
                "crossfeed_enabled": False,
                "replaygain_enabled": False,
            }
        )
        assert len(emitted) == before_count
        restored = drawer.current_config()
        assert restored["preset_id"] == "hd490_producing_ref"
        assert restored["dop_enabled"] is True
        assert restored["unity_volume_0db"] is True
        assert restored["gapless_enabled"] is True
    finally:
        drawer.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 6. True Lossless Spectral Authenticity Card
# ---------------------------------------------------------------------------
def test_authenticity_card_verify_signal_and_report_rendering(app: QApplication) -> None:
    drawer = HiFiConsoleDrawer()
    verify_clicks: list[bool] = []
    drawer.verify_track_requested.connect(lambda: verify_clicks.append(True))
    try:
        drawer.verify_btn.click()
        assert verify_clicks == [True]

        # True Hi-Res 40kHz+
        drawer.set_authenticity_report(_sample_hires_report())
        assert drawer.verdict_badge.text() == "真 Hi-Res 母带"
        assert "40kHz+" in drawer.cutoff_badge.text()
        assert "-14.2" in drawer.lufs_badge.text()
        assert "11.4" in drawer.dr_badge.text()
        assert "-0.8" in drawer.true_peak_badge.text()
        assert drawer.cutoff_bar.cutoff_khz == pytest.approx(42.4, abs=0.05)

        # Suspect transcoded lossy (16kHz brickwall)
        drawer.set_authenticity_report(
            {
                "verdict": "SUSPECT_TRANSCODED_LOSSY",
                "cutoff_khz": 16.0,
                "integrated_lufs": -9.5,
                "dynamic_range_lra": 4.2,
                "true_peak_dbtp": 0.2,
            }
        )
        assert drawer.verdict_badge.text() == "疑似有损转码"
        assert "16.0kHz" in drawer.cutoff_badge.text()
        assert "+0.2" in drawer.true_peak_badge.text()
    finally:
        drawer.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 7. HiFiConsoleDialog Popup Host Forwarding
# ---------------------------------------------------------------------------
def test_dialog_host_forwards_all_public_signals_and_methods(app: QApplication) -> None:
    dlg = HiFiConsoleDialog()
    events: list[tuple[str, object]] = []
    dlg.config_changed.connect(lambda c: events.append(("config", c["preset_id"])))
    dlg.device_selected.connect(lambda d: events.append(("device", d)))
    dlg.transport_mode_changed.connect(lambda m: events.append(("mode", m)))
    dlg.verify_track_requested.connect(lambda: events.append(("verify", True)))
    dlg.open_reference_bench_requested.connect(lambda: events.append(("bench", True)))
    dlg.close_requested.connect(lambda: events.append(("close", True)))
    try:
        dlg.apply_theme("midnight")
        dlg.set_endpoints(_sample_endpoints())
        dlg.set_telemetry({"source_format": "24bit/192kHz", "device_label": "USB Audio DAC"})
        dlg.set_config({"preset_id": "hd490_producing_ref"})
        dlg.set_authenticity_report(_sample_hires_report())
        assert dlg.current_config()["preset_id"] == "hd490_producing_ref"

        dlg.console.device_combo.setCurrentIndex(1)
        dlg.console.transport_buttons["wasapi_shared_hifi"].click()
        dlg.console.verify_btn.click()
        dlg.console.reference_bench_btn.click()
        dlg.console.close_btn.click()

        kinds = [k for k, _ in events]
        assert "device" in kinds
        assert "mode" in kinds
        assert "config" in kinds
        assert "verify" in kinds
        assert "bench" in kinds
        assert "close" in kinds
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 8. Pure Biquad PEQ Math & Safe Preamp Accuracy
# ---------------------------------------------------------------------------
def test_peq_biquad_curve_and_safe_preamp_math() -> None:
    flat = compute_peq_response_curve([0.0] * 10)
    assert len(flat) == 96
    assert all(abs(db) < 1e-9 for _, db in flat)
    assert compute_safe_preamp_db([0.0] * 10) == 0.0

    # Boost 1kHz (index 5) by +4.0 dB
    gains = [0.0] * 10
    gains[5] = 4.0
    boosted = compute_peq_response_curve(gains, points=120)
    at_1k = min(boosted, key=lambda pair: abs(pair[0] - 1000.0))[1]
    assert at_1k == pytest.approx(4.0, abs=0.2)
    preamp = compute_safe_preamp_db(gains)
    assert preamp <= -4.4
    assert max(db for _, db in boosted) + preamp <= 0.0


# ---------------------------------------------------------------------------
# 9. Narrow 900x600 & 940x620 Zero-Clipping Layout Across All 4 Themes
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
@pytest.mark.parametrize("size", [(900, 600), (940, 620)])
def test_zero_horizontal_clipping_narrow_and_standard_sizes(
    app: QApplication,
    theme_name: str,
    size: tuple[int, int],
) -> None:
    drawer = HiFiConsoleDrawer()
    try:
        drawer.apply_theme(theme_name)
        drawer.set_endpoints(_sample_endpoints())
        drawer.set_config({"preset_id": "hd490_producing_ref"})
        drawer.set_authenticity_report(_sample_hires_report())
        drawer.resize(*size)
        drawer.show()
        _flush(app, 4)

        _assert_no_horizontal_clipping(drawer)
        pm = drawer.grab()
        assert not pm.isNull()
        assert pm.width() >= size[0] and pm.height() >= size[1]
    finally:
        drawer.close()
        drawer.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 10. 150% HiDPI Subprocess Zero-Clipping Gate
# ---------------------------------------------------------------------------
def test_150_dpi_layout_zero_horizontal_clipping(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_SCALE_FACTOR"] = "1.5"
    env["APPDATA"] = str(tmp_path / "appdata")
    env["LOCALAPPDATA"] = str(tmp_path / "localappdata")
    env["TEMP"] = str(tmp_path / "tmp")
    env["TMP"] = str(tmp_path / "tmp")
    for k in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        Path(env[k]).mkdir(parents=True, exist_ok=True)

    probe = """
import json
from PySide6.QtWidgets import QApplication
from cozone.gui.studio.hifi_console_view import HiFiConsoleDrawer
from cozone.gui.studio.theme import studio_theme

app = QApplication([])
studio_theme.bootstrap(app, "obsidian")
w = HiFiConsoleDrawer()
w.set_endpoints([
    {"device_id": "xduoo", "display_name": "2- xDuoo USB Audio", "is_usb_dac": True, "native_sample_rates": [96000, 192000], "max_bit_depth": 32},
])
w.set_config({"preset_id": "hd490_producing_ref"})
w.set_authenticity_report({"verdict": "TRUE_HIRES_MASTER", "cutoff_khz": 42.4, "integrated_lufs": -14.2, "dynamic_range_lra": 11.4, "true_peak_dbtp": -0.8})
w.resize(940, 620)
w.show()
for _ in range(4):
    app.processEvents()
vp = w._scroll.viewport()
res = {
    "dpr": w.devicePixelRatioF(),
    "vp_w": vp.width(),
    "body_w": w._body_host.width(),
    "hbar_max": w._scroll.horizontalScrollBar().maximum(),
    "graph_w": w.signal_path_graph.width(),
    "canvas_w": w.peq_canvas.width(),
}
w.close()
print(json.dumps(res))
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
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["dpr"] >= 1.49
    assert data["body_w"] <= data["vp_w"] + 2
    assert data["hbar_max"] == 0
    assert data["graph_w"] <= data["vp_w"]
    assert data["canvas_w"] <= data["vp_w"]


# ---------------------------------------------------------------------------
# 11. Full-Widget Offscreen Render Verification (Obsidian vs Alabaster)
# ---------------------------------------------------------------------------
def test_offscreen_render_obsidian_and_alabaster_screenshots(app: QApplication, tmp_path: Path) -> None:
    lumas: dict[str, float] = {}
    for theme_name in ("obsidian", "alabaster"):
        studio_theme.apply(theme_name, app=app)
        drawer = HiFiConsoleDrawer()
        try:
            drawer.apply_theme(theme_name)
            drawer.set_endpoints(_sample_endpoints())
            drawer.set_telemetry(
                {
                    "transport_mode": "wasapi_exclusive",
                    "source_format": "24bit/96kHz",
                    "device_label": "USB Audio DAC",
                    "headphone_label": "参考监听终端",
                    "bit_perfect": theme_name == "obsidian",
                }
            )
            if theme_name == "alabaster":
                drawer.set_config({"preset_id": "hd490_producing_ref"})
            drawer.set_authenticity_report(_sample_hires_report())
            drawer.resize(980, 820)
            drawer.show()
            _flush(app, 4)

            pm = drawer.grab()
            out_png = tmp_path / f"M06_hifi_console_{theme_name}.png"
            assert pm.save(str(out_png), "PNG")
            assert out_png.stat().st_size > 15_000
            lumas[theme_name] = _avg_luma(pm.toImage())
        finally:
            drawer.close()
            drawer.deleteLater()
            _flush(app)

    studio_theme.apply("obsidian", app=app)
    assert lumas["obsidian"] < 55.0, f"Obsidian dark render too bright: {lumas['obsidian']:.1f}"
    assert lumas["alabaster"] > 200.0, f"Alabaster light render too dark: {lumas['alabaster']:.1f}"

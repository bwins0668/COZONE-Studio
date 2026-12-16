"""COZONE Studio v1.1.6 M28: Music Hall Visual Audit & Read-Only Hardware Verification Suite.

Covers:
- Mandatory sandbox double-lock rejecting real %APPDATA% / %LOCALAPPDATA% / production workspace.
- Static Studio music QSS zero-#hex guard & tooltip <= 20 non-whitespace chars guard.
- Curated playlist/chart zero duplicate/stale cover URL guard & unique editorial covers.
- Full 4-theme (obsidian, midnight, alabaster, paper) Music Hall top + scrolled lower audit.
- HiFi Acoustic Console Drawer/Dialog 4-theme zero-violation audit.
- Immersive Album Detail View (+ HiFiSpecRibbon + Vinyl + Bilingual Lyrics) & Player Stage 4-theme audit.
- 940x620 narrow fit & all 4 responsive sizes (940x620, 1100x700, 1260x830, 1440x900).
- 100% / 125% / 150% / 200% font-scale zero-clip checks + real QT_SCALE_FACTOR DPI workers.
- Negative detector tests confirming injected contrast/overlap defects are caught.
- Strictly 100% READ-ONLY WASAPI endpoint capability probe & DoP v1.1 DSD64/DSD128 framing self-test
  (hearing-safe: never initializes or opens an audible hardware render stream).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import sys

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QColor, QFont, QImage
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from cozone.core.hifi_wasapi_engine import (
    AUDCLNT_E_UNSUPPORTED_FORMAT,
    AUDCLNT_SHAREMODE_EXCLUSIVE,
    S_OK,
    build_wave_format_extensible,
)
from cozone.gui.studio.music_shelf_cards import compute_card_metrics
from cozone.gui.studio.theme import STUDIO_THEMES, relative_luminance, studio_theme
from tests import qt_helpers
from tools import music_hifi_visual_audit as m28
from tools import studio_visual_audit as sva

REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIT_SCRIPT = REPO_ROOT / "tools" / "music_hifi_visual_audit.py"


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", reduced_motion=True, motion_feel="reduced", app=qapp)
    return qapp


@pytest.fixture(scope="function")
def studio_music_window(app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Per-test isolated offscreen StudioWindow navigated to Music workspace."""
    sb_root = tmp_path / "m28_studio_sandbox"
    sb_app = sb_root / "appdata"
    sb_loc = sb_root / "localappdata"
    sb_tmp = sb_root / "tmp"
    sb_dl = sb_root / "downloads"
    for d in (sb_app, sb_loc, sb_tmp, sb_dl):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))
    monkeypatch.setenv("TEMP", str(sb_tmp))
    monkeypatch.setenv("TMP", str(sb_tmp))
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")

    spy = sva.UnauthorizedPopupSpy(app)
    win = sva._create_studio_window(app, theme="obsidian", sandbox_downloads=sb_dl)
    spy.allow_window(win)
    sva._navigate_to_page(win, app, "music")
    m28._seed_music_visual_state(win.page_music)
    sva._flush_events(app, 6)

    yield win, spy

    studio_theme.apply("obsidian", reduced_motion=True, motion_feel="reduced", app=app)
    sva._dismiss_overlays(win, app)
    sva._shutdown_studio_window(app, win)
    spy.close_captured_popups()
    spy.uninstall()


# ---------------------------------------------------------------------------
# 1. Mandatory Sandbox Guard
# ---------------------------------------------------------------------------
def test_m28_01_sandbox_guard_rejects_real_appdata_and_prod_root(tmp_path: Path) -> None:
    """Both in-process assert_sandbox_env and CLI subprocess must refuse real %APPDATA% and D:\\cz93."""
    home = Path.home()
    real_roaming = str(home / "AppData" / "Roaming")
    real_local = str(home / "AppData" / "Local")
    safe_dir = str(tmp_path / "sandbox" / "isolated_app")

    bad_envs = (
        {"APPDATA": real_roaming, "LOCALAPPDATA": safe_dir},
        {"APPDATA": safe_dir, "LOCALAPPDATA": real_local},
        {"APPDATA": "", "LOCALAPPDATA": safe_dir},
        {"APPDATA": r"D:\cz93\appdata", "LOCALAPPDATA": safe_dir},
    )
    for bad in bad_envs:
        with pytest.raises(m28.SandboxViolationError):
            m28.assert_sandbox_env(bad)

    # Verify CLI entrypoint refuses startup with exit code 2 before creating Qt/StudioWindow
    env = dict(os.environ)
    env["APPDATA"] = real_roaming
    env["LOCALAPPDATA"] = real_local
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(AUDIT_SCRIPT), "--out-dir", str(tmp_path / "blocked")],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 2
    assert "SANDBOX BLOCKED" in proc.stderr
    assert not (tmp_path / "blocked" / "music-hifi-visual-audit.json").exists()


# ---------------------------------------------------------------------------
# 2. Static Music QSS & Tooltip Guards + Curated Cover Uniqueness
# ---------------------------------------------------------------------------
def test_m28_02_static_music_qss_zero_hex_and_short_tooltips() -> None:
    """All 10 Studio music modules must have 0 hardcoded #hex literals and tooltips <= 20 chars."""
    res = m28.audit_static_music_guards(REPO_ROOT)
    assert len(res["files_checked"]) == len(m28.MUSIC_STUDIO_MODULES)
    assert res["hex_violation_count"] == 0, f"Found #hex literals: {res['hex_violations']}"
    assert res["tooltip_violation_count"] == 0, f"Found long tooltips: {res['tooltip_violations']}"


def test_m28_03_curated_cards_zero_duplicate_or_stale_covers_and_unique_editorial(
    studio_music_window,
) -> None:
    """All curated playlist/chart cards must have 0 stale/duplicate cover URLs and unique editorial covers."""
    win, _spy = studio_music_window
    report = m28.audit_curated_covers(win.page_music)
    assert report["curated_cards_checked"] >= 24
    assert report["rendered_editorial_checked"] >= 8
    assert report["stale_cover_violations"] == []
    assert report["duplicate_cover_violations"] == []
    assert report["rendered_cover_violations"] == []
    assert report["violation_count"] == 0


# ---------------------------------------------------------------------------
# 3. Four-Theme Music Hall, Lower Scrolled View, HiFi Console, Detail & Player
# ---------------------------------------------------------------------------
def test_m28_04_music_hall_four_theme_zero_violations(app: QApplication, studio_music_window) -> None:
    """Real StudioWindow Music Hall passes 4-theme contrast, overlap, clip, left-edge, tooltip & popup gates."""
    win, spy = studio_music_window
    spy.clear()
    sva._navigate_to_page(win, app, "music")
    win.resize(1260, 830)
    lums: dict[str, float] = {}

    for theme_name in STUDIO_THEMES:
        spy.set_context(view="music_hall_top", theme=theme_name, size="1260x830")
        studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=app)
        sb = win.page_music.dynamic_home_view.scroll_area.verticalScrollBar()
        if sb is not None:
            sb.setValue(0)
        sva._flush_events(app, 5)

        res = m28.audit_music_widget_tree(
            win,
            page="music_hall_top",
            theme=theme_name,
            theme_mode="hot_switch",
            size_label="1260x830",
            dpi_scale=1.0,
        )
        assert res["inspected_text_widgets"] >= 20
        assert res["contrast_violations"] == [], f"{theme_name} contrast: {res['contrast_violations']}"
        assert res["overlap_violations"] == [], f"{theme_name} overlap: {res['overlap_violations']}"
        assert res["clip_violations"] == [], f"{theme_name} clip: {res['clip_violations']}"
        assert res["left_edge_clip_violations"] == [], f"{theme_name} left_edge: {res['left_edge_clip_violations']}"
        assert res["tooltip_violations"] == [], f"{theme_name} tooltips: {res['tooltip_violations']}"

        img = win.page_music.grab().toImage()
        assert not img.isNull()
        lums[theme_name] = relative_luminance(img.pixelColor(6, 6))

    assert lums["obsidian"] < 0.15 and lums["midnight"] < 0.15
    assert lums["alabaster"] > 0.72 and lums["paper"] > 0.68
    assert spy.violations == [], f"Rogue top-level popups: {spy.violations}"


def test_m28_05_music_hall_scrolled_lower_four_theme_zero_violations(app: QApplication, studio_music_window) -> None:
    """Scrolled lower Music Hall (24-Genre Matrix + HiFi Showcase + Charts Shelf) has 0 violations in all 4 themes."""
    win, spy = studio_music_window
    spy.clear()
    sva._navigate_to_page(win, app, "music")
    win.resize(1260, 830)
    sb = win.page_music.dynamic_home_view.scroll_area.verticalScrollBar()
    assert sb is not None

    try:
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=app)
            sva._flush_events(app, 4)
            sb.setValue(int(sb.maximum() * 0.55))
            sva._flush_events(app, 4)

            res = m28.audit_music_widget_tree(
                win,
                page="music_hall_lower",
                theme=theme_name,
                theme_mode="hot_switch",
                size_label="1260x830",
                dpi_scale=1.0,
            )
            assert res["contrast_violations"] == [], f"{theme_name} lower contrast: {res['contrast_violations']}"
            assert res["overlap_violations"] == [], f"{theme_name} lower overlap: {res['overlap_violations']}"
            assert res["clip_violations"] == [], f"{theme_name} lower clip: {res['clip_violations']}"
            assert res["left_edge_clip_violations"] == [], f"{theme_name} lower left_edge: {res['left_edge_clip_violations']}"
        assert spy.violations == []
    finally:
        sb.setValue(0)


def test_m28_06_hifi_console_drawer_and_dialog_four_theme_zero_violations(
    app: QApplication,
    studio_music_window,
) -> None:
    """HiFi Acoustic Console Dialog & Drawer pass 0 contrast/overlap/clip/popup violations across all 4 themes."""
    win, spy = studio_music_window
    spy.clear()
    dlg = m28._open_audited_hifi_console(win.page_music, app, spy=spy)
    try:
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=app)
            sva._flush_events(app, 5)
            res = m28.audit_music_widget_tree(
                dlg,
                page="hifi_console",
                theme=theme_name,
                theme_mode="hot_switch",
                size_label="960x680",
                dpi_scale=1.0,
            )
            assert res["inspected_text_widgets"] >= 15
            assert res["contrast_violations"] == [], f"{theme_name} console contrast: {res['contrast_violations']}"
            assert res["overlap_violations"] == [], f"{theme_name} console overlap: {res['overlap_violations']}"
            assert res["clip_violations"] == [], f"{theme_name} console clip: {res['clip_violations']}"
            assert res["left_edge_clip_violations"] == [], f"{theme_name} console left_edge: {res['left_edge_clip_violations']}"
            assert res["tooltip_violations"] == [], f"{theme_name} console tooltips: {res['tooltip_violations']}"
        assert spy.violations == []
    finally:
        dlg.close()
        sva._flush_events(app, 3)


def test_m28_07_immersive_detail_view_and_bilingual_lyrics_four_theme_zero_violations(
    app: QApplication,
    studio_music_window,
) -> None:
    """Immersive AlbumDetailView (HiFiSpecRibbon, Vinyl Cover, Tracklist, Mirrors, Bilingual Lyrics) has 0 violations."""
    win, spy = studio_music_window
    spy.clear()
    sva._navigate_to_page(win, app, "cnhifi")
    detail_view = m28._populate_demo_detail_view(win.page_music)
    win.resize(1260, 830)
    sva._flush_events(app, 5)

    assert detail_view.isVisible()
    assert detail_view.lyrics_panel.isVisible()

    for theme_name in STUDIO_THEMES:
        studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=app)
        sva._flush_events(app, 5)
        res = m28.audit_music_widget_tree(
            win,
            page="music_detail_view",
            theme=theme_name,
            theme_mode="hot_switch",
            size_label="1260x830",
            dpi_scale=1.0,
        )
        assert res["contrast_violations"] == [], f"{theme_name} detail contrast: {res['contrast_violations']}"
        assert res["overlap_violations"] == [], f"{theme_name} detail overlap: {res['overlap_violations']}"
        assert res["clip_violations"] == [], f"{theme_name} detail clip: {res['clip_violations']}"
        assert res["left_edge_clip_violations"] == [], f"{theme_name} detail left_edge: {res['left_edge_clip_violations']}"
        assert res["tooltip_violations"] == []
    assert spy.violations == []


def test_m28_08_music_player_stage_four_theme_zero_violations(app: QApplication, studio_music_window) -> None:
    """Music Player now-playing stage inside StudioWindow has 0 violations across all 4 themes."""
    win, spy = studio_music_window
    spy.clear()
    win.switch_page("music_player")
    win.resize(1260, 830)
    sva._flush_events(app, 5)

    for theme_name in STUDIO_THEMES:
        studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=app)
        sva._flush_events(app, 5)
        res = m28.audit_music_widget_tree(
            win,
            page="music_player",
            theme=theme_name,
            theme_mode="hot_switch",
            size_label="1260x830",
            dpi_scale=1.0,
        )
        assert res["contrast_violations"] == [], f"{theme_name} player contrast: {res['contrast_violations']}"
        assert res["overlap_violations"] == [], f"{theme_name} player overlap: {res['overlap_violations']}"
        assert res["clip_violations"] == [], f"{theme_name} player clip: {res['clip_violations']}"
        assert res["left_edge_clip_violations"] == []
    assert spy.violations == []


# ---------------------------------------------------------------------------
# 4. Responsive 940x620 Narrow Fit, 4 Window Sizes & High-DPI 125%-200% Checks
# ---------------------------------------------------------------------------
def test_m28_09_narrow_940x620_and_all_four_responsive_sizes_zero_violations(
    app: QApplication,
    studio_music_window,
) -> None:
    """Music Hall & bottom player bar (HiFiStatusBarPill + quality_combo) fit cleanly from 940x620 to 1440x900."""
    win, spy = studio_music_window
    spy.clear()
    studio_theme.apply("obsidian", reduced_motion=True, motion_feel="reduced", app=app)
    sva._navigate_to_page(win, app, "music")
    pm = win.page_music

    for size_label in m28.ALL_SIZES:
        sw, sh = sva._parse_size_label(size_label)
        win.resize(sw, sh)
        sva._flush_events(app, 5)
        res = m28.audit_music_widget_tree(
            win,
            page="music_hall_top",
            theme="obsidian",
            theme_mode="hot_switch",
            size_label=size_label,
            dpi_scale=1.0,
        )
        assert res["contrast_violations"] == [], f"{size_label} contrast: {res['contrast_violations']}"
        assert res["overlap_violations"] == [], f"{size_label} overlap: {res['overlap_violations']}"
        assert res["clip_violations"] == [], f"{size_label} clip: {res['clip_violations']}"
        assert res["left_edge_clip_violations"] == [], f"{size_label} left_edge: {res['left_edge_clip_violations']}"

        # Explicit bottom-bar bounds check at 940x620..1440x900
        b_rect = pm.bottom_bar.rect()
        for ctrl in (pm.quality_combo, pm.hifi_pill, pm.play_btn, pm.stage_btn):
            if ctrl.isVisible():
                tl = ctrl.mapTo(pm.bottom_bar, QPoint(0, 0))
                r = QRect(tl, ctrl.size())
                assert r.left() >= b_rect.left() - 2
                assert r.right() <= b_rect.right() + 2
                assert r.top() >= b_rect.top() - 2 and r.bottom() <= b_rect.bottom() + 2
    assert spy.violations == []


def test_m28_10_high_dpi_150_and_200_font_scale_zero_clip(app: QApplication, studio_music_window) -> None:
    """100%, 125%, 150%, and 200% font scales maintain zero CJK/descender clipping on shelf cards and HiFi pill."""
    win, _spy = studio_music_window
    sva._navigate_to_page(win, app, "music")
    pm = win.page_music

    fs_report = m28.audit_scaled_font_metrics(pm, app, scales=(1.0, 1.25, 1.5, 2.0))
    assert fs_report["all_ok"] is True, f"Font scale clipping detected: {fs_report['clip_violations']}"
    assert len(fs_report["samples"]) == 4
    for sample in fs_report["samples"]:
        assert sample["shelf_card_ok"] is True
        assert sample["hifi_pill_ok"] is True

    # Double-check explicit 150% (14.25pt) and 200% (19.0pt) shelf card geometry directly
    for pt in (14.25, 19.0):
        f = QFont(app.font())
        f.setPointSizeF(pt)
        m = compute_card_metrics(176, title_font=f)
        assert m.badge_height >= 24
        assert m.title_rect.height() >= 2 * m.title_line_spacing + 6
        assert m.subtitle_rect.height() >= m.sub_line_spacing + 4
        assert m.subtitle_rect.bottom() <= m.card_h - 8


def test_m28_11_dpi_subprocess_worker_125_150_200_zero_violations(tmp_path: Path) -> None:
    """Real QT_SCALE_FACTOR subprocess workers at 1.25x, 1.5x, and 2.0x report 0 visual violations."""
    work_dir = tmp_path / "sandbox_dpi"
    work_dir.mkdir(parents=True, exist_ok=True)
    for scale in (1.25, 1.5, 2.0):
        res = m28._spawn_dpi_subprocess(
            scale,
            theme="obsidian",
            size_label="1260x830",
            work_dir=work_dir,
        )
        assert abs(float(res["actual_dpr"]) - scale) < 0.06, f"Expected DPR ~{scale}, got {res['actual_dpr']}"
        assert res["contrast_violations"] == []
        assert res["overlap_violations"] == []
        assert res["clip_violations"] == []
        assert res["left_edge_clip_violations"] == []
        assert res["rogue_popup_violations"] == []


# ---------------------------------------------------------------------------
# 5. Detector Integrity (Proves Assertions Are Genuine & Never Rubber-Stamped)
# ---------------------------------------------------------------------------
def test_m28_12_detectors_catch_injected_contrast_clip_and_overlap_defects(app: QApplication) -> None:
    """Verify audit_music_widget_tree reliably detects injected low contrast, vertical clip, and sibling overlap."""
    host = QWidget()
    host.setObjectName("m28DefectProbeHost")
    host.setStyleSheet("QWidget#m28DefectProbeHost { background-color: #ffffff; }")
    host.resize(360, 180)

    low_contrast = QLabel("Low Contrast Probe", host)
    low_contrast.setObjectName("injectedLowContrast")
    low_contrast.setStyleSheet("color: #ededed; background: transparent;")
    low_contrast.setGeometry(10, 10, 180, 28)

    clipped = QLabel("Clipped CJK 高度测试", host)
    clipped.setObjectName("injectedClipped")
    clipped.setStyleSheet("color: #111111; background: transparent;")
    clipped.setGeometry(10, 50, 180, 6)  # < fontMetrics().height()

    overlap_a = QLabel("Overlap A", host)
    overlap_a.setObjectName("injectedOverlapA")
    overlap_a.setStyleSheet("color: #111111; background: transparent;")
    overlap_a.setGeometry(10, 100, 120, 28)

    overlap_b = QLabel("Overlap B", host)
    overlap_b.setObjectName("injectedOverlapB")
    overlap_b.setStyleSheet("color: #111111; background: transparent;")
    overlap_b.setGeometry(60, 105, 120, 28)

    host.show()
    sva._flush_events(app, 4)
    try:
        res = m28.audit_music_widget_tree(
            host,
            page="defect_probe",
            theme="alabaster",
            theme_mode="probe",
            size_label="360x180",
            dpi_scale=1.0,
        )
        assert any(v["objectName"] == "injectedLowContrast" for v in res["contrast_violations"])
        assert any(v["objectName"] == "injectedClipped" for v in res["clip_violations"])
        assert any(
            {v["objectName"], v["other_objectName"]} == {"injectedOverlapA", "injectedOverlapB"}
            for v in res["overlap_violations"]
        )
    finally:
        host.close()
        host.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ---------------------------------------------------------------------------
# 6. Strictly Read-Only WASAPI Hardware Probe & DoP v1.1 Self-Verification
# ---------------------------------------------------------------------------
def test_m28_13_readonly_wasapi_endpoint_probe_never_opens_render_stream(tmp_path: Path) -> None:
    """Injected spy COM backend verifies hardware probe calls ONLY IsFormatSupported/GetMixFormat, never Start/Initialize."""
    forbidden_calls: list[str] = []
    readonly_queries: list[tuple[int, int, int]] = []
    supported_rates = {44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000}

    class _SpyAudioClient:
        def is_format_supported(self, share_mode, wf):
            assert share_mode == AUDCLNT_SHAREMODE_EXCLUSIVE
            readonly_queries.append((wf.sample_rate, wf.valid_bits, wf.container_bits))
            if wf.sample_rate in supported_rates and wf.valid_bits <= 32:
                return S_OK
            return AUDCLNT_E_UNSUPPORTED_FORMAT

        def get_mix_format(self):
            return (S_OK, build_wave_format_extensible(48000, 32, 2, container_bits=32, is_float=True))

        def initialize(self, *a, **kw):
            forbidden_calls.append("initialize")
            raise AssertionError("FORBIDDEN: read-only probe called initialize()!")

        def start(self):
            forbidden_calls.append("start")
            raise AssertionError("FORBIDDEN: read-only probe called start()!")

        def get_render_client(self):
            forbidden_calls.append("get_render_client")
            raise AssertionError("FORBIDDEN: read-only probe called get_render_client()!")

        def release(self):
            return 0

    class _SpyPropStore:
        def __init__(self, name: str):
            self._name = name

        def get_friendly_name(self) -> str:
            return self._name

        def release(self):
            return 0

    class _SpyDevice:
        def __init__(self, dev_id: str, name: str):
            self._id = dev_id
            self._name = name

        def get_id(self) -> str:
            return self._id

        def open_property_store(self, _access=0):
            return _SpyPropStore(self._name)

        def activate_audio_client(self):
            return (S_OK, _SpyAudioClient())

        def release(self):
            return 0

    class _SpyCollection:
        def __init__(self, devs):
            self._devs = devs

        def get_count(self):
            return len(self._devs)

        def item(self, idx):
            return self._devs[idx]

        def release(self):
            return 0

    class _SpyEnumerator:
        def __init__(self):
            self._devs = [
                _SpyDevice("{0.0.0.00000000}.{mock-usb-dac}", "USB Audio DAC Reference"),
                _SpyDevice("{0.0.0.00000000}.{mock-sys-spk}", "System Integrated Audio"),
            ]

        def get_default_audio_endpoint(self, _flow, _role):
            return self._devs[0]

        def enum_audio_endpoints(self, _flow, _mask):
            return _SpyCollection(self._devs)

        def release(self):
            return 0

    class _SpyBackend:
        is_available = True

        def co_initialize(self):
            return (S_OK, True)

        def co_uninitialize(self):
            pass

        def create_device_enumerator(self):
            return _SpyEnumerator()

    out_file = tmp_path / "readonly-handshake.json"
    res = m28.probe_hifi_hardware_readonly(out_file, backend=_SpyBackend())

    assert forbidden_calls == []
    assert len(readonly_queries) >= 8
    assert res["read_only_probe"] is True
    assert res["audible_output_emitted"] is False
    assert res["endpoint_count"] == 2
    assert res["usb_dac_detected"] is True
    assert res["max_bit_depth"] == 32
    assert res["supported_exclusive_rates_hz"] == [44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000]
    assert res["dop_176k4_ready"] is True
    assert res["dop_352k8_ready"] is True
    assert res["dop_v11_selftest"]["passed"] is True
    assert out_file.is_file()


def test_m28_14_dop_v11_dsd64_dsd128_framing_selftest_and_live_readonly_probe(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DoP v1.1 DSD64/DSD128 self-test passes and live read-only host probe emits zero audio and zero raw device logs."""
    dop = m28.verify_dop_v11_framing()
    assert dop["passed"] is True
    assert dop["dsd64_header_ok"] is True
    assert dop["dsd128_header_ok"] is True
    assert dop["dsd64_dop_rate_hz"] == 176_400
    assert dop["dsd128_dop_rate_hz"] == 352_800
    assert dop["marker_alternation_ok"] is True
    assert dop["bit_reversal_ok"] is True
    assert dop["container_24in32_ok"] is True
    assert dop["container_24packed_ok"] is True

    out_file = tmp_path / "live-readonly-probe.json"
    with caplog.at_level(logging.DEBUG):
        hw = m28.probe_hifi_hardware_readonly(out_file)

    assert hw["read_only_probe"] is True
    assert hw["audible_output_emitted"] is False
    assert hw["dop_v11_selftest"]["passed"] is True
    assert out_file.is_file()
    disk_data = json.loads(out_file.read_text(encoding="utf-8"))
    assert disk_data["audible_output_emitted"] is False

    # Privacy: raw endpoint labels from the OS must never be written into Python logging
    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records).lower()
    for ep in hw.get("endpoints", ()):
        lbl = str(ep.get("endpoint_label") or "").strip().lower()
        if lbl and len(lbl) >= 6:
            assert lbl not in joined_logs


# ---------------------------------------------------------------------------
# 7. End-to-End Visual Audit Report & Screenshot Artifact Contract
# ---------------------------------------------------------------------------
def test_m28_15_run_music_hifi_visual_audit_generates_json_and_1280x820_screenshots(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_music_hifi_visual_audit produces zero-violation JSON report and crisp 1280x820 obsidian/alabaster PNGs."""
    sb = tmp_path / "sandbox_e2e"
    for sub in ("appdata", "localappdata", "tmp", "out", "screens"):
        (sb / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(sb / "localappdata"))
    monkeypatch.setenv("TEMP", str(sb / "tmp"))
    monkeypatch.setenv("TMP", str(sb / "tmp"))
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")

    report = m28.run_music_hifi_visual_audit(
        out_dir=sb / "out",
        screens_dir=sb / "screens",
        themes=("obsidian", "alabaster"),
        sizes=("940x620", "1260x830"),
        dpi_scales=(1.0, 1.5),
        run_dpi_subprocesses=False,
        capture_screenshots=True,
        app=app,
    )

    assert report["total_violations"] == 0, f"Unexpected violations: {report['violations']}"
    assert report["summary"]["all_zero_violations"] is True
    assert report["contrast_violations"] == 0
    assert report["overlap_violations"] == 0
    assert report["clip_violations"] == 0
    assert report["duplicate_or_stale_cover_violations"] == 0
    assert report["rogue_popup_violations"] == 0
    assert report["static_qss_hex_violations"] == 0
    assert report["tooltip_length_violations"] == 0

    report_file = sb / "out" / "music-hifi-visual-audit.json"
    assert report_file.is_file()
    loaded = json.loads(report_file.read_text(encoding="utf-8"))
    assert loaded["total_violations"] == 0

    for fname in (
        "M28_studio_music_hall_obsidian.png",
        "M28_studio_music_hall_alabaster.png",
        "M28_studio_music_hall_lower_obsidian.png",
        "M28_studio_music_hall_lower_alabaster.png",
        "M28_studio_hifi_console_obsidian.png",
        "M28_studio_hifi_console_alabaster.png",
    ):
        shot = sb / "screens" / fname
        assert shot.is_file() and shot.stat().st_size > 10_000, f"Missing or tiny screenshot: {shot}"
        if "music_hall" in fname:
            img = QImage(str(shot))
            assert img.width() == 1280 and img.height() == 820

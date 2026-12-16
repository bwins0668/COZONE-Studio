"""COZONE Studio v1.1.7 R23: 4-Theme Visual, Zero Model Branding, For-You Clip & Playback State Gate.

Enforces all v1.1.7 visual & UX guarantees:
1. Source-wide UI & core no-brand AST scan (``cozone/gui/**/*.py`` +
   ``hifi_dsp_profiles.py`` + ``music_hires_open_sources.py`` + ``music_smart_radio.py``)
   asserting zero user-facing ``HD 490``, ``490 PRO``, ``HD490``, ``TA-22``, ``xDuoo``,
   ``cnhires1001demo``, or ``CNHiRes (cnhires.com)``.
2. Full-package zero ``cnhires1001demo`` / fake Quark & 115 demo links scan.
3. Static Studio music QSS zero-``#hex`` & tooltip <= 20 chars guard.
4. Runtime widget tree zero-brand audit across ``MusicPage``, ``MusicDynamicHomeView``,
   ``MusicHeroCarousel`` (all slides), ``MusicForYouSection``, ``HiFiConsoleDialog``,
   ``CnHifiStandalonePage`` (catalog + detail), and ``AlbumDetailView``.
5. Zero ``猜你喜欢`` left-column anchor card and right 3x3 track grid clipping
   (``bottom <= section.height()`` across ``940x620`` .. ``1440x900`` & 4 themes).
6. 24-Genre rich playlist count: clicking ``kpop`` (``K-Pop 韩流``) and sampling
   all 24 genres shows ``>= 4`` distinct playlists each.
7. Zero stale ``Bit-Perfect`` HiFi pill and zero stale ``1:19 / 0:18`` progress bar
   state upon track switching or playback error/standby.
8. Negative detector integrity proofs + ``--brain-screens-dir`` full-window ``1260x830``
   Swarm timeline screenshot mirroring.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QLabel,
    QPushButton,
    QToolButton,
    QWidget,
)

from cozone.gui.studio.music_hifi_bar_widget import HiFiStatusBarPill
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests import qt_helpers
from tools import music_hifi_visual_audit as v117_audit
from tools import studio_visual_audit as sva

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", reduced_motion=True, motion_feel="reduced", app=qapp)
    return qapp


@pytest.fixture(scope="function")
def studio_music_window(app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Per-test sandboxed offscreen StudioWindow navigated to the Music workspace."""
    sb_root = tmp_path / "r23_studio_sandbox"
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
    v117_audit._seed_music_visual_state(win.page_music)
    sva._flush_events(app, 6)

    yield win, spy

    studio_theme.apply("obsidian", reduced_motion=True, motion_feel="reduced", app=app)
    sva._dismiss_overlays(win, app)
    sva._shutdown_studio_window(app, win)
    spy.close_captured_popups()
    spy.uninstall()


# ---------------------------------------------------------------------------
# 1. Source-Wide UI & HiFi Core No-Brand + Zero Fake Demo Links Gates
# ---------------------------------------------------------------------------
def test_r23_01_source_wide_ui_and_core_zero_hardcoded_brand_strings() -> None:
    """cozone/gui/**/*.py + hifi_dsp_profiles + music_hires_open_sources + music_smart_radio have 0 brand leaks."""
    res = v117_audit.audit_source_no_brand_strings(REPO_ROOT)
    assert res["files_checked_count"] >= 20
    assert res["brand_violations"] == [], f"Hardcoded brand strings in source: {res['brand_violations'][:12]}"

    # Also verify runtime user-facing DSP preset metadata, reference specs, and radio station names
    from cozone.core import hifi_dsp_profiles as dsp
    from cozone.core import music_hires_open_sources as mhos
    from cozone.core import music_smart_radio as msr

    presets = dsp.list_dsp_presets() if callable(getattr(dsp, "list_dsp_presets", None)) else tuple(
        getattr(dsp, "HIFI_DSP_PRESETS", {}).values()
    )
    assert len(presets) >= 4
    for preset in presets:
        for attr in ("name_zh", "name_en", "subtitle_zh", "headphone_model", "dac_amp_model", "notes"):
            val = str(getattr(preset, attr, "") or "")
            hits = v117_audit.find_forbidden_brand_matches(val)
            assert not hits, f"DSP preset {getattr(preset, 'preset_id', '')}.{attr} leaked {hits}: {val!r}"

    specs = getattr(mhos, "ACOUSTIC_REFERENCE_SPECS", None) or getattr(mhos, "HD490_REFERENCE_SPECS", ())
    assert len(specs) >= 4
    for spec in specs:
        for attr in ("title", "purpose", "artist", "album", "notes"):
            val = str(getattr(spec, attr, "") or "")
            hits = v117_audit.find_forbidden_brand_matches(val)
            assert not hits, f"Reference spec {getattr(spec, 'track_id', '')}.{attr} leaked {hits}: {val!r}"

    for attr_name in ("RADIO_STATIONS", "BUILTIN_STATIONS", "STATION_DEFINITIONS"):
        stations = getattr(msr, attr_name, None)
        if stations:
            items = stations.values() if isinstance(stations, dict) else stations
            for st in items:
                text_blob = " ".join(
                    str(getattr(st, k, "") or "")
                    for k in ("title", "title_zh", "name", "subtitle", "description")
                ) if not isinstance(st, dict) else " ".join(str(v) for v in st.values() if isinstance(v, str))
                hits = v117_audit.find_forbidden_brand_matches(text_blob)
                assert not hits, f"SmartRadio station leaked {hits}: {text_blob!r}"


def test_r23_02_package_wide_zero_cnhires1001demo_and_legacy_cnhires_label() -> None:
    """Entire cozone/**/*.py package must contain zero cnhires1001demo links or 'CNHiRes (cnhires.com)'."""
    res = v117_audit.audit_source_no_brand_strings(REPO_ROOT)
    assert res["demo_mirror_violations"] == [], (
        f"Legacy fake demo mirrors / CNHiRes branding found: {res['demo_mirror_violations'][:12]}"
    )


def test_r23_03_static_music_studio_qss_zero_hex_and_short_tooltips() -> None:
    """All Studio music modules must keep 0 hardcoded #hex literals and tooltips <= 20 non-whitespace chars."""
    res = v117_audit.audit_static_music_guards(REPO_ROOT)
    assert len(res["files_checked"]) == len(v117_audit.MUSIC_STUDIO_MODULES)
    assert res["hex_violation_count"] == 0, f"Found #hex literals: {res['hex_violations']}"
    assert res["tooltip_violation_count"] == 0, f"Found long tooltips: {res['tooltip_violations']}"


# ---------------------------------------------------------------------------
# 2. Runtime Widget Tree Zero Brand Strings Across All 7 Music Surfaces
# ---------------------------------------------------------------------------
def test_r23_04_runtime_zero_brand_strings_across_all_music_surfaces(
    app: QApplication,
    studio_music_window,
) -> None:
    """Walk all visible QLabel/QPushButton/QToolButton/QComboBox/QWidget texts across all 7 music surfaces."""
    win, spy = studio_music_window
    pm = win.page_music
    win.resize(1260, 830)
    sva._flush_events(app, 5)

    # 1-4. MusicPage, MusicDynamicHomeView, MusicHeroCarousel (ALL slides), MusicForYouSection
    v_music = v117_audit.audit_runtime_brand_strings(
        win.page_music,
        page="MusicPage",
        extra_hero_carousel=getattr(pm, "_hero_carousel", None),
    )
    assert v_music == [], f"MusicPage / Home / Carousel / ForYou brand leaks: {v_music}"

    for label, sub in (
        ("MusicDynamicHomeView", getattr(pm, "dynamic_home_view", None)),
        ("MusicHeroCarousel", getattr(pm, "_hero_carousel", None)),
        ("MusicForYouSection", getattr(pm, "_for_you_section", None)),
    ):
        assert sub is not None, f"Missing expected widget surface {label}"
        sub_v = v117_audit.audit_runtime_brand_strings(
            sub,
            page=label,
            extra_hero_carousel=sub if label == "MusicHeroCarousel" else None,
        )
        assert sub_v == [], f"{label} brand leaks: {sub_v}"

    # 5. HiFiAcousticConsoleDialog (with neutral synthetic endpoints)
    dlg = v117_audit._open_audited_hifi_console(pm, app, spy=spy)
    try:
        v_con = v117_audit.audit_runtime_brand_strings(dlg, page="HiFiAcousticConsoleDialog")
        assert v_con == [], f"HiFiAcousticConsoleDialog brand leaks: {v_con}"
    finally:
        dlg.close()
        sva._flush_events(app, 3)

    # 6. CnHifiStandalonePage (catalog index 0)
    sva._navigate_to_page(win, app, "cnhifi")
    cn = pm.cnhifi_page
    if hasattr(cn, "_stack"):
        cn._stack.setCurrentIndex(0)
    sva._flush_events(app, 4)
    v_cat = v117_audit.audit_runtime_brand_strings(cn, page="CnHifiStandalonePage")
    assert v_cat == [], f"CnHifiStandalonePage catalog brand leaks: {v_cat}"

    # 7. AlbumDetailView (detail index 1)
    detail_view = v117_audit._populate_demo_detail_view(pm)
    sva._flush_events(app, 4)
    v_det = v117_audit.audit_runtime_brand_strings(detail_view, page="AlbumDetailView")
    assert v_det == [], f"AlbumDetailView brand leaks: {v_det}"


# ---------------------------------------------------------------------------
# 3. Zero '猜你喜欢' Left-Column & Track Grid Clipping (940x620 & 1260x830 + 4 Themes)
# ---------------------------------------------------------------------------
def test_r23_05_for_you_section_zero_clipping_across_sizes_and_themes(
    app: QApplication,
    studio_music_window,
) -> None:
    """Every anchor card and visible right track tile in 猜你喜欢 has bottom <= section.height()."""
    win, _spy = studio_music_window
    sva._navigate_to_page(win, app, "music")
    pm = win.page_music

    for theme_name in STUDIO_THEMES:
        studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced", app=app)
        sva._flush_events(app, 4)
        for sz in ("940x620", "1100x700", "1260x830", "1440x900"):
            w, h = sva._parse_size_label(sz)
            win.resize(w, h)
            sva._flush_events(app, 5)
            clips = v117_audit.audit_for_you_section_geometry(pm, theme=theme_name, size_label=sz)
            assert clips == [], f"猜你喜欢 clipping at {theme_name} {sz}: {clips}"

    # Verify desktop 1260x830 specifically renders all 9 right track tiles cleanly
    win.resize(1260, 830)
    sva._flush_events(app, 4)
    sec = pm._for_you_section
    assert len(sec.visible_tiles()) == 9, f"Expected 9 desktop track tiles, got {len(sec.visible_tiles())}"


# ---------------------------------------------------------------------------
# 4. 24-Genre Rich Playlist Count (kpop + all 24 genres >= 4 playlists)
# ---------------------------------------------------------------------------
def test_r23_06_24_genre_kpop_and_all_genres_show_at_least_4_playlists(
    app: QApplication,
    studio_music_window,
) -> None:
    """Clicking kpop (K-Pop 韩流) and sampling all 24 genres shows >= 4 distinct playlists each."""
    win, _spy = studio_music_window
    sva._navigate_to_page(win, app, "music")
    win.resize(1260, 830)
    sva._flush_events(app, 5)

    res = v117_audit.audit_24_genre_playlist_richness(win.page_music, app, min_playlists=4)
    assert res["genres_checked"] == 24
    assert res["kpop_count"] >= 4, f"K-Pop playlist count < 4: {res}"
    assert res["violations"] == [], f"24-genre playlist richness failures: {res['violations']}"


# ---------------------------------------------------------------------------
# 5. Zero Stale 'Bit-Perfect' Pill & Zero Stale '0:18' Progress Bar State
# ---------------------------------------------------------------------------
def test_r23_07_zero_stale_bit_perfect_pill_and_018_progress_bar_state(
    app: QApplication,
    studio_music_window,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching tracks or hitting playback error immediately clears stale Bit-Perfect pill and 1:19 / 0:18 labels."""
    from cozone.core.free_music_hub import FreeMusicTrack
    from cozone.gui.studio import page_music as PM

    # Part A: HiFiStatusBarPill standby API contract
    pill = HiFiStatusBarPill()
    try:
        pill.set_signal_state("wasapi_exclusive", True, sample_rate=44100, bit_depth=16)
        assert "Bit-Perfect" in pill.text()
        assert callable(getattr(pill, "set_standby_state", None)), "HiFiStatusBarPill.set_standby_state() missing"
        pill.set_standby_state("HiFi 待机", error=True)
        assert "Bit-Perfect" not in pill.text(), f"Stale Bit-Perfect remained after error standby: {pill.text()!r}"
        assert pill.signal_state.get("bit_perfect") is False

        pill.set_signal_state("wasapi_exclusive", True, sample_rate=96000, bit_depth=24)
        pill.set_standby_state("音源解析中…", error=False)
        assert "Bit-Perfect" not in pill.text(), f"Stale Bit-Perfect remained after resolving standby: {pill.text()!r}"
        assert pill.signal_state.get("bit_perfect") is False
    finally:
        pill.close()
        pill.deleteLater()
        qt_helpers.flush_deferred_deletes()

    # Part B: MusicHubPage track switch immediately wipes stale 1:19 / 0:18 and stale Bit-Perfect telemetry
    win, _spy = studio_music_window
    pm = win.page_music
    monkeypatch.setattr(pm, "_resolve_and_play_queue_index", lambda *a, **kw: None)
    monkeypatch.setattr(pm, "_start_media_source", lambda *a, **kw: None)
    monkeypatch.setattr(pm, "_fetch_online_lyrics_if_needed", lambda *a, **kw: None)

    tr_known = PM._MusicQueueTrack(
        track_id="r23:track_known",
        title="Ditto",
        artist="NewJeans",
        album="OMG",
        source="wy",
        source_label="网易云",
        duration_s=185,
        free_track=FreeMusicTrack(
            track_id="wy:2008949940",
            source="wy",
            rid="2008949940",
            title="Ditto",
            artist="NewJeans",
            duration_s=185,
        ),
    )
    tr_unknown_dur = PM._MusicQueueTrack(
        track_id="r23:track_unknown",
        title="大鱼",
        artist="周深",
        album="大鱼海棠",
        source="wy",
        source_label="网易云",
        duration_s=0,
        free_track=FreeMusicTrack(
            track_id="wy:413812448",
            source="wy",
            rid="413812448",
            title="大鱼",
            artist="周深",
            duration_s=0,
        ),
    )
    pm._queue = [tr_known, tr_unknown_dur]
    pm._queue_index = -1

    # Inject stale 1:19 / 0:18 and active Bit-Perfect pill from a dead 18s trial clip
    pm.pos_lbl.setText("1:19")
    pm.dur_lbl.setText("0:18")
    pm.pos_slider.setRange(0, 18_000)
    pm.pos_slider.setValue(18_000)
    if hasattr(pm, "stage_pos_lbl"):
        pm.stage_pos_lbl.setText("1:19")
    if hasattr(pm, "stage_dur_lbl"):
        pm.stage_dur_lbl.setText("0:18")
    if hasattr(pm, "stage_pos_slider"):
        pm.stage_pos_slider.setRange(0, 18_000)
        pm.stage_pos_slider.setValue(18_000)
    pm.hifi_pill.set_signal_state("wasapi_exclusive", True, sample_rate=44100, bit_depth=16)
    assert "Bit-Perfect" in pm.hifi_pill.text()

    # Switch to tr_known (185s -> 3:05)
    pm._play_queue_index(0)
    sva._flush_events(app, 3)
    assert pm.pos_lbl.text() == "0:00", f"Stale pos_lbl leaked: {pm.pos_lbl.text()!r}"
    assert pm.pos_slider.value() == 0, f"Stale pos_slider leaked: {pm.pos_slider.value()}"
    assert pm.dur_lbl.text() != "0:18", f"Stale 0:18 dur_lbl leaked: {pm.dur_lbl.text()!r}"
    assert pm.dur_lbl.text() == "3:05", f"Expected 3:05 for 185s track, got {pm.dur_lbl.text()!r}"
    assert "Bit-Perfect" not in pm.hifi_pill.text(), f"Stale Bit-Perfect leaked on switch: {pm.hifi_pill.text()!r}"
    if hasattr(pm, "stage_pos_lbl"):
        assert pm.stage_pos_lbl.text() == "0:00"
    if hasattr(pm, "stage_dur_lbl"):
        assert pm.stage_dur_lbl.text() != "0:18"

    # Re-inject stale 0:18 + Bit-Perfect, then switch to tr_unknown_dur (duration_s == 0 -> 0:00)
    pm.pos_lbl.setText("3:40")
    pm.dur_lbl.setText("0:18")
    pm.pos_slider.setValue(18_000)
    pm.hifi_pill.set_signal_state("wasapi_exclusive", True, sample_rate=44100, bit_depth=16)

    pm._play_queue_index(1)
    sva._flush_events(app, 3)
    assert pm.pos_lbl.text() == "0:00"
    assert pm.pos_slider.value() == 0
    assert pm.dur_lbl.text() == "0:00", f"Expected 0:00 for unknown duration, got {pm.dur_lbl.text()!r}"
    assert "Bit-Perfect" not in pm.hifi_pill.text()


# ---------------------------------------------------------------------------
# 6. Detector Integrity & CLI --brain-screens-dir Proofs
# ---------------------------------------------------------------------------
def test_r23_08_detector_integrity_catches_injected_brands_clipping_and_parses_cli(
    app: QApplication,
    tmp_path: Path,
) -> None:
    """Prove runtime brand detector, AST source scanner, For-You clip detector, and CLI args are genuine."""
    # A. Runtime brand detector catches all 7 forbidden strings across all target widget classes & metadata
    host = QWidget()
    host.setObjectName("r23BrandProbeHost")
    host.resize(520, 260)

    lbl = QLabel("HD 490 PRO 声场试音", host)
    lbl.setObjectName("probeLbl")
    lbl.setGeometry(8, 8, 220, 28)

    pbtn = QPushButton("TA-22 胆味协同", host)
    pbtn.setObjectName("probePush")
    pbtn.setGeometry(8, 44, 220, 28)

    tbtn = QToolButton(host)
    tbtn.setObjectName("probeTool")
    tbtn.setText("普通按钮")
    tbtn.setToolTip("xDuoo DAC")
    tbtn.setGeometry(8, 80, 120, 28)

    combo = QComboBox(host)
    combo.setObjectName("probeCombo")
    combo.addItems(["标准输出", "CNHiRes (cnhires.com)"])
    combo.setGeometry(8, 116, 260, 28)

    acc_w = QWidget(host)
    acc_w.setObjectName("probeAcc")
    acc_w.setAccessibleName("HD490 demo https://pan.quark.cn/s/cnhires1001demo")
    acc_w.setGeometry(8, 152, 200, 28)

    host.show()
    sva._flush_events(app, 4)
    try:
        found = v117_audit.audit_runtime_brand_strings(host, page="brand_probe")
        rules_hit = {item["rule"] for item in found}
        for expected_rule in (
            "HD 490",
            "490 PRO",
            "HD490",
            "TA-22",
            "xDuoo",
            "cnhires1001demo",
            "CNHiRes (cnhires.com)",
        ):
            assert expected_rule in rules_hit, f"Detector missed injected rule {expected_rule!r}: {found}"
    finally:
        host.close()
        host.deleteLater()
        qt_helpers.flush_deferred_deletes()

    # B. AST source scanner catches user-facing brand strings while allowing internal snake_case IDs & passive needles
    fake_repo = tmp_path / "fake_repo"
    gui_f = fake_repo / "cozone" / "gui" / "sample_panel.py"
    gui_f.parent.mkdir(parents=True, exist_ok=True)
    gui_f.write_text(
        '"""Docstring mentioning HD 490 PRO is ignored."""\n'
        'USB_HINTS = ("xduoo", "ta-22")\n'
        'PRESET_ID = "hd490_producing_ref"\n'
        'BAD_LABEL = "HD 490 PRO 声场试音"\n'
        'BAD_URL = "https://pan.quark.cn/s/cnhires1001demo"\n',
        encoding="utf-8",
    )
    src_res = v117_audit.audit_source_no_brand_strings(fake_repo)
    assert src_res["violation_count"] >= 2
    assert any(v["rule"] == "HD 490" for v in src_res["brand_violations"])
    assert any(v["rule"] == "cnhires1001demo" for v in src_res["demo_mirror_violations"])
    # Verify allowed internal tokens were NOT flagged
    flagged_snippets = [v["snippet"] for v in src_res["brand_violations"]]
    assert "hd490_producing_ref" not in flagged_snippets
    assert "xduoo" not in flagged_snippets
    assert "ta-22" not in flagged_snippets

    # C. For-You geometry detector catches an overflowed anchor card (bottom > section.height())
    fake_sec = QFrame()
    fake_sec.setObjectName("musicForYouSection")
    fake_sec.resize(400, 200)
    c1 = QFrame(fake_sec)
    c1.setObjectName("forYouRadarCard")
    c1.setGeometry(10, 10, 120, 60)
    c2 = QFrame(fake_sec)
    c2.setObjectName("forYouDailyCard")
    c2.setGeometry(10, 80, 120, 60)
    c3 = QFrame(fake_sec)
    c3.setObjectName("forYouBenchCard")
    c3.setGeometry(10, 160, 120, 80)  # bottom=240 > section.height()=200!
    fake_sec.radar_card = c1
    fake_sec.daily_mix_card = c2
    fake_sec.audiophile_card = c3
    fake_sec.visible_tiles = lambda: []
    fake_sec._page_records = []
    fake_sec.show()
    sva._flush_events(app, 3)
    try:
        fake_page = type("_FakePage", (), {"_for_you_section": fake_sec})()
        clips = v117_audit.audit_for_you_section_geometry(fake_page, theme="obsidian", size_label="940x620")
        assert any(v["objectName"] == "forYouBenchCard" and v["overflow_px"] == 40 for v in clips), clips
    finally:
        fake_sec.close()
        fake_sec.deleteLater()
        qt_helpers.flush_deferred_deletes()

    # D. CLI parser supports --out-dir and --brain-screens-dir
    ap = v117_audit._build_arg_parser()
    parsed = ap.parse_args(
        [
            "--out-dir",
            str(tmp_path / "out"),
            "--brain-screens-dir",
            str(tmp_path / "brain"),
            "--no-dpi-subprocesses",
        ]
    )
    assert parsed.out_dir == tmp_path / "out"
    assert parsed.brain_screens_dir == tmp_path / "brain"
    assert parsed.no_dpi_subprocesses is True


# ---------------------------------------------------------------------------
# 7. End-to-End 4-Theme Matrix + Full-Window 1260x830 Brain Screenshots Gate
# ---------------------------------------------------------------------------
def test_r23_09_full_4theme_visual_audit_zero_violations_and_1260x830_brain_screens(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full 4-theme audit reports 0 violations and mirrors full-window 1260x830 PNGs to brain-screens-dir."""
    sb = tmp_path / "sandbox_v117_e2e"
    for sub in ("appdata", "localappdata", "tmp", "out", "brain_screens"):
        (sb / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(sb / "localappdata"))
    monkeypatch.setenv("TEMP", str(sb / "tmp"))
    monkeypatch.setenv("TMP", str(sb / "tmp"))
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")

    report = v117_audit.run_music_hifi_visual_audit(
        out_dir=sb / "out",
        brain_screens_dir=sb / "brain_screens",
        themes=STUDIO_THEMES,
        sizes=("940x620", "1260x830"),
        dpi_scales=(1.0,),
        run_dpi_subprocesses=False,
        capture_screenshots=True,
        app=app,
    )

    s = report["summary"]
    assert report["total_violations"] == 0, f"v1.1.7 visual/no-brand violations: {report['violations'][:12]}"
    assert s["all_zero_violations"] is True
    assert s["contrast_violations"] == 0
    assert s["overlap_violations"] == 0
    assert s["clip_violations"] == 0
    assert s["for_you_clip_violations"] == 0
    assert s["brand_string_violations"] == 0
    assert s["source_brand_violations"] == 0
    assert s["genre_playlist_violations"] == 0
    assert s["static_qss_hex_violations"] == 0
    assert s["rogue_popup_violations"] == 0

    report_file = sb / "out" / "music-hifi-visual-audit.json"
    assert report_file.is_file()
    loaded = json.loads(report_file.read_text(encoding="utf-8"))
    assert loaded["total_violations"] == 0

    for theme_name in ("obsidian", "alabaster"):
        for fname in (
            f"V117_studio_music_hall_top_{theme_name}.png",
            f"V117_studio_music_hall_mid_{theme_name}.png",
            f"V117_studio_music_hall_kpop_{theme_name}.png",
            f"V117_studio_cnhifi_catalog_{theme_name}.png",
            f"V117_studio_music_detail_{theme_name}.png",
            f"V117_studio_hifi_console_{theme_name}.png",
        ):
            out_png = sb / "out" / fname
            brain_png = sb / "brain_screens" / fname
            assert out_png.is_file() and out_png.stat().st_size > 10_000, f"Missing out PNG: {out_png}"
            assert brain_png.is_file() and brain_png.stat().st_size > 10_000, f"Missing brain PNG: {brain_png}"
            img = QImage(str(brain_png))
            assert img.width() == 1260 and img.height() == 830, (
                f"Expected full-window 1260x830 for {fname}, got {img.width()}x{img.height()}"
            )

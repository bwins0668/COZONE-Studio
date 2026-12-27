"""v1.4.0 D23 Theme Buffer-Bar & Fullscreen Overlay Tokens + Visual Audit Gates."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sys

import pytest
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from cozone.gui.studio.theme import (
    ACCENT_PRESETS,
    STUDIO_THEMES,
    TOKENS,
    _alpha_composite_rgba,
    _parse_str_rgba,
    build_studio_qss,
    resolved_tokens,
    studio_theme,
    wcag_contrast_ratio,
)
from cozone.gui.studio.widgets import StatusBadge, StudioPageHeader
from tests import qt_helpers
from tools import release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
THEME_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "theme.py"
AUDIT_PATH = REPO_ROOT / "tools" / "studio_visual_audit.py"
THIS_TEST_PATH = Path(__file__).resolve()

D23_OWNED_FILES = (
    THEME_PATH,
    AUDIT_PATH,
    THIS_TEST_PATH,
)

NEW_V140_TOKENS = (
    "seek_track",
    "seek_buffer",
    "player_overlay_bg",
    "player_overlay_border",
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


# ---------------------------------------------------------------------------
# 1. Theme Tokens: seek_buffer / seek_track & player_overlay_bg / border
# ---------------------------------------------------------------------------
def test_v140_theme_seek_and_overlay_tokens_present_and_valid(app: QApplication) -> None:
    prev_pref = studio_theme.preference
    try:
        for theme_name in STUDIO_THEMES:
            tok = TOKENS[theme_name]
            for key in NEW_V140_TOKENS:
                assert key in tok and isinstance(tok[key], str) and tok[key].strip(), (
                    f"Missing or empty token {key!r} in {theme_name!r}"
                )

            # All 6 accents inherit the new v1.4.0 tokens cleanly
            for accent_key in ACCENT_PRESETS:
                rt = resolved_tokens(theme_name, accent_key)
                for key in NEW_V140_TOKENS:
                    assert rt[key] == tok[key], f"{theme_name}/{accent_key} lost token {key}"

            studio_theme.apply(theme_name, app=app)
            _flush(app, 2)
            assert studio_theme.name == theme_name
            colors_map = studio_theme.colors
            for key in NEW_V140_TOKENS:
                assert studio_theme.token(key) == tok[key]
                assert colors_map[key] == tok[key]
                qc = studio_theme.color(key)
                assert isinstance(qc, QColor) and qc.isValid(), f"Invalid QColor for {theme_name}.{key}"

            # Overlay scrim & border must be translucent (0 < alpha < 255)
            ov_bg = studio_theme.color("player_overlay_bg")
            ov_bd = studio_theme.color("player_overlay_border")
            assert 0 < ov_bg.alpha() < 255, f"{theme_name} player_overlay_bg must be translucent"
            assert 0 < ov_bd.alpha() < 255, f"{theme_name} player_overlay_border must be translucent"

        # Soft Sand alabaster must remain glare-free (no pure white on new seek/overlay tokens)
        alb = TOKENS["alabaster"]
        for key in ("seek_track", "seek_buffer"):
            assert alb[key].lower() not in {"#ffffff", "#fafafa", "#fefefe", "#fdfdfd"}
    finally:
        studio_theme.apply(prev_pref, app=app)
        _flush(app, 2)


def test_v140_seek_buffer_meets_wcag_3_to_1_graphical_contrast_in_both_themes() -> None:
    mod = _import_audit_module()
    obs = TOKENS["obsidian"]
    alb = TOKENS["alabaster"]

    # Soft Sand Light: >= 3.0:1 graphical contrast against seek_track (and against primary surfaces)
    alb_ratio = wcag_contrast_ratio(alb["seek_buffer"], alb["seek_track"])
    assert alb_ratio >= 3.0, f"alabaster seek_buffer/seek_track contrast {alb_ratio:.2f} < 3.0"
    for surf in ("bg", "surface", "card"):
        surf_ratio = wcag_contrast_ratio(alb["seek_buffer"], alb[surf])
        assert surf_ratio >= 3.0, f"alabaster seek_buffer/{surf} contrast {surf_ratio:.2f} < 3.0"
    assert alb["seek_buffer"].lower() != alb["accent"].lower()

    # Obsidian Dark: >= 3.0:1 graphical contrast against seek_track, and distinct from played accent
    obs_ratio = wcag_contrast_ratio(obs["seek_buffer"], obs["seek_track"])
    assert obs_ratio >= 3.0, f"obsidian seek_buffer/seek_track contrast {obs_ratio:.2f} < 3.0"
    obs_played_sep = wcag_contrast_ratio(obs["accent"], obs["seek_buffer"])
    assert obs_played_sep >= 3.0, f"obsidian accent/seek_buffer separation {obs_played_sep:.2f} < 3.0"

    # Both hex strings parse cleanly via studio_visual_audit QSS parser and have no cross-theme clash
    for theme_name in STUDIO_THEMES:
        for key in NEW_V140_TOKENS:
            qc = mod.parse_qss_color(TOKENS[theme_name][key])
            assert qc is not None and qc.isValid(), f"parse_qss_color failed on {theme_name}.{key}"
    assert obs["seek_buffer"].lower() != alb["seek_buffer"].lower()
    assert obs["seek_track"].lower() != alb["seek_track"].lower()


def test_v140_player_overlay_scrim_maintains_wcag_aa_over_black_and_white_video() -> None:
    for theme_name in STUDIO_THEMES:
        tok = TOKENS[theme_name]
        ov_rgba = _parse_str_rgba(tok["player_overlay_bg"])
        assert ov_rgba is not None and 0 < ov_rgba[3] < 255
        bd_rgba = _parse_str_rgba(tok["player_overlay_border"])
        assert bd_rgba is not None and 0 < bd_rgba[3] < 255

        for backdrop_name, backdrop_rgba in (("black_video", (0, 0, 0, 255)), ("white_video", (255, 255, 255, 255))):
            comp = _alpha_composite_rgba(ov_rgba, backdrop_rgba)
            comp_hex = f"#{comp[0]:02x}{comp[1]:02x}{comp[2]:02x}"
            text_ratio = wcag_contrast_ratio(tok["text"], comp_hex)
            muted_ratio = wcag_contrast_ratio(tok["muted"], comp_hex)
            assert text_ratio >= 4.5, f"{theme_name} text on overlay over {backdrop_name}: {text_ratio:.2f} < 4.5"
            assert muted_ratio >= 4.5, f"{theme_name} muted on overlay over {backdrop_name}: {muted_ratio:.2f} < 4.5"

    # Existing QSS compiler continues compiling cleanly for both themes
    for theme_name in STUDIO_THEMES:
        qss = build_studio_qss(theme_name)
        assert "QSlider::groove:horizontal" in qss
        assert "QMainWindow#ogStudio" in qss


# ---------------------------------------------------------------------------
# 2. Static Hygiene: LF, No BOM, Zero Disclosure, Zero Bare Except
# ---------------------------------------------------------------------------
def test_d23_files_lf_encoding_zero_disclosure_and_zero_bare_except() -> None:
    for path in D23_OWNED_FILES:
        assert path.is_file(), f"Missing D23 file: {path}"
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

    mod = _import_audit_module()
    assert "library" in mod.DPI_PROBE_PAGES


# ---------------------------------------------------------------------------
# 3. v1.4.0 Visual Audit Detectors: stats_badge Clipping & OmniBar cmd_btn Restore
# ---------------------------------------------------------------------------
def test_library_stats_badge_clipping_detector_positive_and_negative(app: QApplication) -> None:
    mod = _import_audit_module()

    class _FakeLibraryHost(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.resize(940, 220)
            lay = QVBoxLayout(self)
            lay.setContentsMargins(16, 12, 16, 12)
            self.stats_badge = StatusBadge("128 条作品 · 456 文件 · 1.24 GB", "accent", self)
            self.stats_badge.setObjectName("libraryStatsBadge")
            self.page_header = StudioPageHeader("作品库", badge=self.stats_badge, parent=self)
            lay.addWidget(self.page_header)
            lay.addStretch(1)

    host = _FakeLibraryHost()
    host.show()
    _flush(app)
    try:
        # Negative control: properly sized StatusBadge -> zero clipping
        clean = mod.check_library_stats_badge_clipping(
            host,
            theme="alabaster",
            theme_mode="synthetic",
            size_label="940x620",
            dpi_scale=1.5,
        )
        assert clean["checked"] is True
        assert clean["ok"] is True
        assert clean["clipped"] is False
        assert clean["right_clip_px"] == 0
        assert clean["contents_width_px"] >= clean["text_width_px"]

        # Positive control 1: internal right-edge text clipping (widget narrower than rendered text)
        host.stats_badge.setFixedWidth(48)
        _flush(app)
        clipped_internal = mod.check_library_stats_badge_clipping(
            host,
            theme="alabaster",
            theme_mode="synthetic",
            size_label="940x620",
            dpi_scale=1.5,
        )
        assert clipped_internal["checked"] is True
        assert clipped_internal["ok"] is False
        assert clipped_internal["clipped"] is True
        assert clipped_internal["internal_clip_px"] > 0
        assert clipped_internal["right_clip_px"] > 0

        # Positive control 2: badge overflowing past enclosing header/container right edge
        overflow_host = QWidget()
        overflow_host.resize(160, 80)
        overflow_hdr = QWidget(overflow_host)
        overflow_hdr.setGeometry(0, 0, 140, 48)
        overflow_badge = StatusBadge("128 条作品 · 456 文件 · 1.24 GB", "accent", overflow_hdr)
        overflow_badge.setObjectName("overflowStatsBadge")
        hint_sz = overflow_badge.sizeHint()
        overflow_badge.setGeometry(80, 8, hint_sz.width(), hint_sz.height())
        overflow_host.page_header = overflow_hdr
        overflow_host.stats_badge = overflow_badge
        overflow_host.show()
        _flush(app)
        try:
            clipped_overflow = mod.check_library_stats_badge_clipping(
                overflow_host,
                theme="obsidian",
                theme_mode="synthetic",
                size_label="940x620",
                dpi_scale=1.0,
            )
            assert clipped_overflow["checked"] is True
            assert clipped_overflow["ok"] is False
            assert clipped_overflow["clipped"] is True
            assert clipped_overflow["parent_overflow_px"] > 0
            assert clipped_overflow["right_clip_px"] > 0

            # Positive control 3: sibling overlapping badge on right edge
            overflow_host.resize(500, 80)
            overflow_hdr.setGeometry(0, 0, 480, 48)
            overflow_badge.setGeometry(10, 8, hint_sz.width(), hint_sz.height())
            blocker = QPushButton("遮挡按钮", overflow_hdr)
            blocker.setGeometry(10 + hint_sz.width() - 18, 6, 80, 28)
            blocker.show()
            _flush(app)
            clipped_sibling = mod.check_library_stats_badge_clipping(
                overflow_host,
                theme="obsidian",
                theme_mode="synthetic",
                size_label="940x620",
                dpi_scale=1.0,
            )
            assert clipped_sibling["checked"] is True
            assert clipped_sibling["ok"] is False
            assert clipped_sibling["clipped"] is True
            assert clipped_sibling["sibling_overlap_px"] >= 2
            assert clipped_sibling["right_clip_px"] >= 2
        finally:
            overflow_host.close()
            overflow_host.deleteLater()
            _flush(app)
    finally:
        host.close()
        host.deleteLater()
        _flush(app)


def test_omnibar_cmd_btn_compact_restore_detector_positive_and_negative(app: QApplication) -> None:
    mod = _import_audit_module()

    class _SyntheticOmniBar(QWidget):
        def __init__(self, *, buggy: bool, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self._compact = False
            self._buggy = buggy
            lay = QHBoxLayout(self)
            lay.setContentsMargins(8, 4, 8, 4)
            self.title = QLabel("工作台", self)
            self.cmd_btn = QPushButton("Ctrl K", self)
            self.cmd_btn.setObjectName("studioCmdBtn")
            lay.addWidget(self.title)
            lay.addWidget(self.cmd_btn)

        def set_compact(self, compact: bool) -> None:
            self._compact = bool(compact)
            if self._buggy:
                self.cmd_btn.hide()
            else:
                self.cmd_btn.setVisible(not self._compact)

    class _FakeShell(QWidget):
        def __init__(self, *, buggy: bool) -> None:
            super().__init__()
            self.resize(640, 120)
            lay = QVBoxLayout(self)
            self.omnibar = _SyntheticOmniBar(buggy=buggy, parent=self)
            lay.addWidget(self.omnibar)

    fixed_shell = _FakeShell(buggy=False)
    buggy_shell = _FakeShell(buggy=True)
    fixed_shell.show()
    buggy_shell.show()
    _flush(app)
    try:
        # Passing v1.4.0 behavior: set_compact(True) hides cmd_btn, set_compact(False) restores visibility
        ok_res = mod.check_omnibar_cmd_btn_compact_restore(
            fixed_shell,
            app,
            theme="obsidian",
            theme_mode="synthetic",
            size_label="1260x830",
            dpi_scale=1.0,
        )
        assert ok_res["checked"] is True
        assert ok_res["ok"] is True
        assert ok_res["hidden_in_compact"] is True
        assert ok_res["visible_after_restore"] is True
        assert ok_res["is_hidden_after_restore"] is False
        assert ok_res["cmd_btn_text"] == "Ctrl K"
        assert fixed_shell.omnibar._compact is False
        assert not fixed_shell.omnibar.cmd_btn.isHidden()

        # Failing regression: set_compact(False) leaves cmd_btn hidden
        bad_res = mod.check_omnibar_cmd_btn_compact_restore(
            buggy_shell,
            app,
            theme="alabaster",
            theme_mode="synthetic",
            size_label="1260x830",
            dpi_scale=1.0,
        )
        assert bad_res["checked"] is True
        assert bad_res["ok"] is False
        assert bad_res["hidden_in_compact"] is True
        assert bad_res["visible_after_restore"] is False
        assert bad_res["is_hidden_after_restore"] is True
    finally:
        for w in (fixed_shell, buggy_shell):
            w.close()
            w.deleteLater()
        _flush(app)


def test_evaluate_v140_regressions_and_cli_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _import_audit_module()

    parser = mod._build_arg_parser()
    assert parser.parse_args(["--out-dir", str(tmp_path)]).fail_on_v140_regressions is False
    assert (
        parser.parse_args(["--out-dir", str(tmp_path), "--fail-on-v140-regressions"]).fail_on_v140_regressions is True
    )

    sb_app = tmp_path / "sandbox" / "appdata"
    sb_loc = tmp_path / "sandbox" / "localappdata"
    out_dir = tmp_path / "v140_cli_out"
    sb_app.mkdir(parents=True, exist_ok=True)
    sb_loc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))

    base_clean = {
        "themes": ["obsidian", "alabaster"],
        "sizes": ["940x620", "1100x700", "1260x830", "1440x900"],
        "dpi_scales": [1.0, 1.25, 1.5, 2.0],
        "pages_audited": ["library"],
        "contrast_violations": 0,
        "overlap_violations": 0,
        "clip_violations": 0,
        "left_edge_clip_violations": 0,
        "hex_leak_violations": 0,
        "library_stats_badge_clip_violations": 0,
        "library_stats_badge_ok": True,
        "omnibar_cmd_btn_restore_ok": True,
        "omnibar_workspace_dedup": True,
        "tooltip_size_ok": True,
        "workspace_switch_p95_ms": 20.0,
        "disabled_contrast_count": 0,
        "screenshots": [],
        "elapsed_seconds": 0.1,
        "summary": {
            "rogue_popups": 0,
            "library_stats_badge_clip_violations": 0,
            "library_stats_badge_ok": True,
            "omnibar_cmd_btn_restore_ok": True,
        },
    }
    assert mod.evaluate_v140_regressions(base_clean) == []
    monkeypatch.setattr(mod, "run_visual_audit", lambda **_kw: base_clean)
    assert mod.main(["--out-dir", str(out_dir), "--fail-on-v140-regressions"]) == 0

    for patch in (
        {"library_stats_badge_clip_violations": 1, "library_stats_badge_ok": False},
        {"omnibar_cmd_btn_restore_ok": False},
    ):
        dirty = {**base_clean, **patch}
        assert len(mod.evaluate_v140_regressions(dirty)) >= 1
        monkeypatch.setattr(mod, "run_visual_audit", lambda _d=dirty, **_kw: _d)
        assert mod.main(["--out-dir", str(out_dir), "--fail-on-v140-regressions"]) == 1
        assert mod.main(["--out-dir", str(out_dir)]) == 0


# ---------------------------------------------------------------------------
# 4. Real Offscreen StudioWindow Dual-Theme x 4-Size Audit Integration
# ---------------------------------------------------------------------------
def test_real_dual_theme_four_sizes_library_stats_badge_and_visual_audit(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _import_audit_module()

    sb_app = tmp_path / "sandbox" / "appdata"
    sb_loc = tmp_path / "sandbox" / "localappdata"
    out_dir = tmp_path / "d23_real_audit"
    sb_app.mkdir(parents=True, exist_ok=True)
    sb_loc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    report = mod.run_visual_audit(
        out_dir=out_dir,
        themes=mod.ALL_THEMES,
        sizes=mod.ALL_SIZES,
        dpi_scales=(1.0,),
        pages=("capture", "library", "control"),
        run_dpi_subprocesses=False,
        audit_secondary_windows=False,
        fail_on_rogue_popups=True,
        fail_on_hex_leaks=True,
        measure_workspace_switch=False,
        app=app,
    )

    loaded = json.loads((out_dir / "visual-audit-report.json").read_text(encoding="utf-8"))
    assert loaded["contrast_violations"] == 0, loaded["violations"]
    assert loaded["overlap_violations"] == 0, loaded["violations"]
    assert loaded["clip_violations"] == 0, loaded["violations"]
    assert loaded["left_edge_clip_violations"] == 0, loaded["left_edge_clip_items"]
    assert loaded["hex_leak_violations"] == 0, loaded["hex_leak_items"]
    assert loaded["summary"]["rogue_popups"] == 0

    # page_library.stats_badge checked across all 4 responsive sizes with zero right-edge clipping
    assert loaded["library_stats_badge_clip_violations"] == 0, loaded["library_stats_badge_clip_items"]
    assert loaded["library_stats_badge_ok"] is True
    assert loaded["summary"]["library_stats_badge_clip_violations"] == 0
    assert loaded["summary"]["library_stats_badge_ok"] is True
    assert set(loaded["library_stats_badge_details"]["sizes_checked"]) == set(mod.ALL_SIZES)

    # OmniBar.cmd_btn compact restore check ran in both themes and reported structured boolean result
    assert isinstance(loaded["omnibar_cmd_btn_restore_ok"], bool)
    assert loaded["omnibar_cmd_btn_restore_details"]["checked_count"] >= 2

    # Valid Dual-Theme 1260x830 screenshots captured
    for theme_name in ("obsidian", "alabaster"):
        shot = out_dir / f"S23_theme_{theme_name}_1260x830.png"
        assert shot.is_file(), f"Missing screenshot: {shot}"
        img = QImage(str(shot))
        assert not img.isNull() and img.width() == 1260 and img.height() == 830
    assert report["engine_version"] == "2.1"

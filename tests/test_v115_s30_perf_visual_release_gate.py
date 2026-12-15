"""v1.1.5 S30 regression suite: visual audit v1.1.5 checks, workspace switch latency, --max-setup-mb release gate, and v115 external test doc."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import zipfile

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from cozone.core import app_updater
from tests import qt_helpers
from tests.test_v091_copy_guard import HYPE
from tools import release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _import_audit_module():
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import studio_visual_audit  # type: ignore[import-not-found]

    return studio_visual_audit


# =====================================================================
# 1. tools/studio_visual_audit.py — v1.1.5 Detectors & CLI Gate
# =====================================================================


def test_omnibar_workspace_dedup_positive_negative_and_hidden_rail_fallback(app):
    mod = _import_audit_module()

    class _FakeOmniBar(QWidget):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.workspace_btn = QPushButton("影院", self)

    class _FakeShell(QWidget):
        def __init__(self):
            super().__init__()
            self.resize(640, 420)
            lay = QVBoxLayout(self)
            self.omnibar = _FakeOmniBar(self)
            self.nav_rail = QFrame(self)
            self.nav_rail.setFixedSize(68, 300)
            lay.addWidget(self.omnibar)
            lay.addWidget(self.nav_rail)

    shell = _FakeShell()
    shell.show()
    _flush(app)
    try:
        # Violation: nav_rail visible AND omnibar.workspace_btn visible
        shell.nav_rail.setVisible(True)
        shell.omnibar.workspace_btn.setVisible(True)
        _flush(app, 2)
        bad = mod.check_omnibar_workspace_dedup(shell)
        assert bad["checked"] is True
        assert bad["nav_rail_visible"] is True
        assert bad["workspace_btn_hidden"] is False
        assert bad["ok"] is False

        # Passing v1.1.5 state: nav_rail visible AND omnibar.workspace_btn hidden
        shell.omnibar.workspace_btn.setVisible(False)
        _flush(app, 2)
        good = mod.check_omnibar_workspace_dedup(shell)
        assert good["checked"] is True
        assert good["nav_rail_visible"] is True
        assert good["workspace_btn_hidden"] is True
        assert good["ok"] is True

        # Passing fallback state: nav_rail hidden -> workspace_btn allowed visible
        shell.nav_rail.setVisible(False)
        shell.omnibar.workspace_btn.setVisible(True)
        _flush(app, 2)
        fallback = mod.check_omnibar_workspace_dedup(shell)
        assert fallback["checked"] is True
        assert fallback["nav_rail_visible"] is False
        assert fallback["workspace_btn_hidden"] is False
        assert fallback["ok"] is True
    finally:
        shell.close()
        shell.deleteLater()
        _flush(app)


def test_left_edge_clip_violations_positive_and_negative(app):
    mod = _import_audit_module()

    host = QWidget()
    host.setObjectName("leftEdgeAuditHost")
    host.resize(420, 260)
    hlay = QVBoxLayout(host)

    sa = QScrollArea(host)
    sa.setObjectName("testScrollViewport")
    sa.setWidgetResizable(False)
    hlay.addWidget(sa)

    content = QWidget()
    content.setFixedSize(380, 220)
    sa.setWidget(content)

    # Positive: label positioned at x = -14 inside scroll viewport -> MUST be flagged
    clipped_lbl = QLabel("左侧被裁切文字", content)
    clipped_lbl.setObjectName("negEdgeLabel")
    clipped_lbl.setGeometry(-14, 16, 160, 28)

    # Negative: label cleanly inside viewport at x = 16 -> MUST NOT be flagged
    clean_lbl = QLabel("正常对齐文字", content)
    clean_lbl.setObjectName("cleanEdgeLabel")
    clean_lbl.setGeometry(16, 56, 160, 28)

    host.show()
    _flush(app)
    try:
        res = mod.audit_widget_tree(
            host,
            page="left_edge_synthetic",
            theme="obsidian",
            theme_mode="synthetic",
            size_label="420x260",
            dpi_scale=1.0,
        )
        left_items = res["left_edge_clip_violations"]
        flagged_names = {item["objectName"] for item in left_items}
        assert "negEdgeLabel" in flagged_names
        assert "cleanEdgeLabel" not in flagged_names
        neg_entry = next(item for item in left_items if item["objectName"] == "negEdgeLabel")
        assert neg_entry["kind"] == "left_edge_clip"
        assert neg_entry["viewport_x"] < 0
        assert neg_entry["viewport_objectName"] == "testScrollViewport"

        # Fixing x >= 0 clears left_edge_clip_violations completely
        clipped_lbl.setGeometry(12, 16, 160, 28)
        _flush(app)
        res_ok = mod.audit_widget_tree(
            host,
            page="left_edge_synthetic",
            theme="obsidian",
            theme_mode="synthetic",
            size_label="420x260",
            dpi_scale=1.0,
        )
        assert res_ok["left_edge_clip_violations"] == []
    finally:
        host.close()
        host.deleteLater()
        _flush(app)


def test_tooltip_size_ok_positive_negative_and_popup_spy_compat(app):
    mod = _import_audit_module()

    assert mod.tooltip_max_height_for_dpi(1.0) == 48
    assert mod.tooltip_max_height_for_dpi(1.5) == 68

    orig_qss = app.styleSheet()
    anchor = QWidget()
    anchor.setObjectName("tooltipAnchorWin")
    anchor.resize(320, 200)
    anchor.show()
    _flush(app)

    try:
        with mod.UnauthorizedPopupSpy(app) as spy:
            spy.allow_window(anchor)

            # Compact v1.1.5 single-line QToolTip QSS passes at both 100% (<=48px) and 150% (<=68px) DPI
            app.setStyleSheet(
                "QToolTip { background: #18181f; color: #f4f4f6; border: 1px solid #30303a; "
                "min-height: 0px; min-width: 0px; padding: 4px 8px; border-radius: 5px; font-size: 9pt; margin: 0px; }"
            )
            _flush(app, 2)
            res_100 = mod.check_tooltip_size(anchor, app, sample_text="选择片源站", dpi_scale=1.0)
            assert res_100["checked"] is True
            assert res_100["max_height_px"] == 48
            assert res_100["measured_height_px"] <= 48
            assert res_100["ok"] is True

            res_150 = mod.check_tooltip_size(anchor, app, sample_text="选择片源站", dpi_scale=1.5)
            assert res_150["checked"] is True
            assert res_150["max_height_px"] == 68
            assert res_150["measured_height_px"] <= 68
            assert res_150["ok"] is True

            # Bloated QToolTip QSS (reproducing oversized HiDPI rectangle) MUST fail both 100% and 150%
            app.setStyleSheet(
                "QToolTip { background: #18181f; color: #f4f4f6; border: 1px solid #30303a; "
                "min-height: 84px; padding: 14px 20px; font-size: 9pt; }"
            )
            _flush(app, 2)
            bad_100 = mod.check_tooltip_size(anchor, app, sample_text="选择片源站", dpi_scale=1.0)
            assert bad_100["checked"] is True
            assert bad_100["measured_height_px"] > 48
            assert bad_100["ok"] is False

            bad_150 = mod.check_tooltip_size(anchor, app, sample_text="选择片源站", dpi_scale=1.5)
            assert bad_150["checked"] is True
            assert bad_150["measured_height_px"] > 68
            assert bad_150["ok"] is False

            # Showing Qt's built-in QTipLabel must never trigger UnauthorizedPopupSpy
            assert spy.count == 0
    finally:
        app.setStyleSheet(orig_qss)
        anchor.close()
        anchor.deleteLater()
        _flush(app)


def test_workspace_switch_latency_helper_and_percentile_math(app):
    mod = _import_audit_module()

    assert mod._percentile([10.0, 20.0, 30.0, 40.0, 50.0], 50.0) == pytest.approx(30.0)
    assert mod._percentile([10.0, 20.0, 30.0, 40.0, 50.0], 95.0) == pytest.approx(48.0)

    visited: list[str] = []

    class _FakeSwitchWindow:
        def switch_workspace(self, ws: str) -> None:
            visited.append(ws)

    perf = mod.measure_workspace_switch_latency(_FakeSwitchWindow(), app, rounds=2)
    assert perf["measured"] is True
    assert perf["sequence"] == ["cinema", "live", "music", "grab", "ebook", "cinema"]
    assert perf["rounds"] == 2
    assert perf["sample_count"] == 10
    assert perf["p50_ms"] >= 0.0
    assert perf["p95_ms"] >= perf["p50_ms"]
    assert len(perf["samples_ms"]) == 10
    assert len(perf["transitions"]) == 10
    # Warm-up pass (6) + 2 measured rounds (10) = 16 calls
    assert len(visited) == 16


def test_real_studio_window_v115_audit_report_metrics_and_cli_gate(app, tmp_path, monkeypatch):
    mod = _import_audit_module()

    parser = mod._build_arg_parser()
    default_args = parser.parse_args(["--out-dir", str(tmp_path)])
    assert default_args.fail_on_v115_regressions is False
    strict_args = parser.parse_args(["--out-dir", str(tmp_path), "--fail-on-v115-regressions"])
    assert strict_args.fail_on_v115_regressions is True

    sb_app = tmp_path / "sandbox" / "appdata"
    sb_loc = tmp_path / "sandbox" / "localappdata"
    out_dir = tmp_path / "audit_v115_out"
    sb_app.mkdir(parents=True, exist_ok=True)
    sb_loc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    report = mod.run_visual_audit(
        out_dir=out_dir,
        themes=("obsidian",),
        sizes=("1260x830",),
        dpi_scales=(1.0,),
        pages=("cinema", "capture", "control"),
        run_dpi_subprocesses=False,
        audit_secondary_windows=False,
        fail_on_rogue_popups=True,
        app=app,
    )
    loaded = json.loads((out_dir / "visual-audit-report.json").read_text(encoding="utf-8"))

    # All v1.1.5 keys must be present at both top-level and summary
    assert isinstance(loaded["omnibar_workspace_dedup"], bool)
    assert isinstance(loaded["left_edge_clip_violations"], int)
    assert loaded["left_edge_clip_violations"] == 0
    assert isinstance(loaded["tooltip_size_ok"], bool)
    assert loaded["tooltip_size_ok"] is True
    assert isinstance(loaded["workspace_switch_p50_ms"], (int, float))
    assert isinstance(loaded["workspace_switch_p95_ms"], (int, float))
    assert loaded["workspace_switch_p95_ms"] >= loaded["workspace_switch_p50_ms"] >= 0.0
    assert loaded["workspace_switch_metrics"]["measured"] is True
    assert loaded["workspace_switch_metrics"]["sequence"] == ["cinema", "live", "music", "grab", "ebook", "cinema"]
    assert loaded["workspace_switch_metrics"]["sample_count"] == 15
    assert loaded["summary"]["omnibar_workspace_dedup"] == loaded["omnibar_workspace_dedup"]
    assert loaded["summary"]["left_edge_clip_violations"] == 0
    assert loaded["summary"]["tooltip_size_ok"] is True
    assert loaded["summary"]["workspace_switch_p95_ms"] == loaded["workspace_switch_p95_ms"]
    assert loaded["summary"]["rogue_popups"] == 0
    assert report["workspace_switch_p95_ms"] == loaded["workspace_switch_p95_ms"]

    # CLI --fail-on-v115-regressions gate positive & negative enforcement
    base_clean = {
        "themes": ["obsidian"],
        "sizes": ["1260x830"],
        "dpi_scales": [1.0],
        "pages_audited": ["cinema"],
        "contrast_violations": 0,
        "overlap_violations": 0,
        "clip_violations": 0,
        "left_edge_clip_violations": 0,
        "omnibar_workspace_dedup": True,
        "tooltip_size_ok": True,
        "workspace_switch_p50_ms": 18.0,
        "workspace_switch_p95_ms": 28.5,
        "disabled_contrast_count": 0,
        "screenshots": [],
        "elapsed_seconds": 0.2,
        "summary": {"rogue_popups": 0},
    }
    monkeypatch.setattr(mod, "run_visual_audit", lambda **_kw: base_clean)
    assert mod.main(["--out-dir", str(out_dir), "--fail-on-v115-regressions"]) == 0

    for bad_patch in (
        {"omnibar_workspace_dedup": False},
        {"left_edge_clip_violations": 1},
        {"tooltip_size_ok": False},
    ):
        dirty = {**base_clean, **bad_patch}
        monkeypatch.setattr(mod, "run_visual_audit", lambda _d=dirty, **_kw: _d)
        assert mod.main(["--out-dir", str(out_dir), "--fail-on-v115-regressions"]) == 1
        # Opt-in flag preserves backward-compatible exit code 0 when omitted
        assert mod.main(["--out-dir", str(out_dir)]) == 0


# =====================================================================
# 2. tools/release_gate.py — --max-setup-mb Slimming Gate & v1.1.5 Doc
# =====================================================================


def _make_v115_readme() -> str:
    return (
        "# COZONE v1.1.5（Windows / macOS）\n\n"
        "当前版本：**v1.1.5**。\n\n"
        "内置 `obsidian`、`midnight`、`alabaster`、`paper` 四套深浅主题。\n\n"
        "### 五大主工作台\n"
        "- **影院**（`Ctrl+Shift+1`）\n"
        "- **直播**（`Ctrl+Shift+2`）\n"
        "- **音乐**（`Ctrl+Shift+3`）\n"
        "- **采集**（`Ctrl+Shift+4`）\n"
        "- **电子书**（`Ctrl+Shift+5`）\n\n"
        "快捷键：`Ctrl+Shift+1 / 2 / 3 / 4 / 5`，隔离启动：`Start-COZONE-Test.cmd` / `--test-profile`。\n"
        "Windows 安装程序：`COZONE-Setup-win64-v1.1.5.exe`（配 `SHA256SUMS-win64.txt`）。\n\n"
        "---\n\n"
        "## 历史版本记录\n\n"
        "### v1.1.5\n\n- 界面瘦身与安装包固实压缩优化。\n\n"
        "### v1.0.0\n\n- 跨平台支持。\n\n"
        "### v0.99.0\n\n- 视觉与代理优化。\n\n"
        "### v0.98.0\n\n- 断流与存储优化。\n"
    )


def _stage_synthetic_v115_release(root: Path, *, payload_pad_bytes: int = 1_500_000) -> dict[str, object]:
    ver = "1.1.5"
    fake_repo = root / "repo"
    (fake_repo / "docs").mkdir(parents=True, exist_ok=True)
    (fake_repo / "assets" / "portable").mkdir(parents=True, exist_ok=True)
    (fake_repo / "cozone").mkdir(parents=True, exist_ok=True)
    (fake_repo / "cozone" / "__init__.py").write_text(f'__version__ = "{ver}"\n', encoding="utf-8", newline="\n")
    (fake_repo / "README.md").write_text(_make_v115_readme(), encoding="utf-8", newline="\n")
    (fake_repo / "LICENSE").write_text("GPL-2.0\n", encoding="utf-8", newline="\n")
    (fake_repo / "THIRD_PARTY_NOTICES.md").write_text("# Third Party Notices\n", encoding="utf-8", newline="\n")
    (fake_repo / "assets" / "portable" / "Start-COZONE-Test.cmd").write_text(
        "@echo off\nCOZONE.exe --test-profile\n", encoding="utf-8", newline="\n"
    )
    real_ext = REPO_ROOT / "docs" / "v115-external-test.md"
    shutil.copy2(real_ext, fake_repo / "docs" / "v115-external-test.md")

    source_root = root / "out"
    release_dir = source_root / "release"
    dist_dir = source_root / "dist-full" / "COZONE"
    release_dir.mkdir(parents=True, exist_ok=True)
    dist_dir.mkdir(parents=True, exist_ok=True)

    runtime_entries: dict[str, bytes] = {
        "COZONE.exe": release_gate._make_minimal_pe_bytes(b"COZONE-115-APP"),
        "_internal/cozone_variant.txt": b"full\n",
        "_internal/imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v7.1.exe": app_updater.make_minimal_pe_bytes(b"FFMPEG"),
        "_internal/deno/deno.exe": app_updater.make_minimal_pe_bytes(b"DENO"),
        "_internal/PySide6/QtWebEngineProcess.exe": app_updater.make_minimal_pe_bytes(b"QWEP"),
        "_internal/PySide6/resources/v8_context_snapshot.bin": b"V8SNAP",
    }
    for rel, data in runtime_entries.items():
        dst = dist_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)

    release_gate.prepare_bundle_docs(fake_repo, dist_dir, ver)

    setup_name = release_gate.expected_windows_name(ver, "full")
    setup_exe = release_dir / setup_name
    setup_bytes = app_updater.make_minimal_pe_bytes(b"INNO-SOLID-V115" + (b"\x00" * payload_pad_bytes))
    setup_exe.write_bytes(setup_bytes)

    man_res = release_gate.write_release_manifest(source_root, ver, ["full"])
    setup_sha = str(man_res["hashes"][setup_name])  # type: ignore[index]

    pack_dir = root / "pack" / f"v{ver}"
    pack_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(setup_exe, pack_dir / setup_name)
    shutil.copy2(real_ext, pack_dir / "外测说明.md")
    (pack_dir / release_gate.PACK_MANIFEST_NAME).write_text(
        f"{setup_sha}  {setup_name}\n", encoding="utf-8", newline="\n"
    )
    (pack_dir / "测试说明.txt").write_text(
        f"COZONE v{ver} 向导安装说明\n安装包：{setup_name}\n校验清单：SHA256SUMS.txt\n",
        encoding="utf-8",
        newline="\n",
    )

    install_root = root / "programs"
    installed_dir = install_root / "COZONE"
    shutil.copytree(dist_dir, installed_dir)
    licenses_dir = installed_dir / "licenses"
    licenses_dir.mkdir(parents=True, exist_ok=True)
    comp_path = licenses_dir / release_gate.COMPANION_NAME
    with zipfile.ZipFile(comp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", "synthetic companion\n")
    comp_sha = release_gate.sha256_file(comp_path)

    return {
        "version": ver,
        "fake_repo": fake_repo,
        "source_root": source_root,
        "release_dir": release_dir,
        "pack_dir": pack_dir,
        "setup_name": setup_name,
        "setup_exe": setup_exe,
        "companion_sha": comp_sha,
    }


def test_release_gate_max_setup_mb_cli_and_enforcement(tmp_path: Path) -> None:
    parser = release_gate._build_parser()
    # Preserve all existing subcommands & optional --max-setup-mb defaults
    vm_default = parser.parse_args(["verify-manifest", "--root", str(tmp_path), "--version", "1.1.5"])
    assert vm_default.max_setup_mb is None
    vm_custom = parser.parse_args(
        ["verify-manifest", "--root", str(tmp_path), "--version", "1.1.5", "--max-setup-mb", "330"]
    )
    assert vm_custom.max_setup_mb == 330.0

    vd_default = parser.parse_args(
        ["verify-delivery", "--version", "1.1.5", "--source-root", str(tmp_path), "--pack-dir", str(tmp_path)]
    )
    assert vd_default.max_setup_mb is None
    vd_custom = parser.parse_args(
        [
            "verify-delivery",
            "--version",
            "1.1.5",
            "--source-root",
            str(tmp_path),
            "--pack-dir",
            str(tmp_path),
            "--max-setup-mb",
            "330",
        ]
    )
    assert vd_custom.max_setup_mb == 330.0

    # Build ~1.5 MiB synthetic v1.1.5 Windows Setup EXE
    env = _stage_synthetic_v115_release(tmp_path / "v115_size_gate", payload_pad_bytes=1_572_864)
    source_root = Path(env["source_root"])  # type: ignore[arg-type]
    pack_dir = Path(env["pack_dir"])  # type: ignore[arg-type]
    setup_exe = Path(env["setup_exe"])  # type: ignore[arg-type]

    # Direct helper checks
    ok_info = release_gate.verify_setup_size_limit(setup_exe, 330.0)
    assert ok_info is not None and ok_info["within_limit"] is True and ok_info["max_setup_mb"] == 330.0
    with pytest.raises(release_gate.ReleaseGateError, match="体积超限"):
        release_gate.verify_setup_size_limit(setup_exe, 1.0)
    with pytest.raises(release_gate.ReleaseGateError, match="正数"):
        release_gate.verify_setup_size_limit(setup_exe, 0.0)
    with pytest.raises(release_gate.ReleaseGateError, match="正数"):
        release_gate.verify_setup_size_limit(setup_exe, -5.0)

    # CLI verify-manifest positive (<= 330 MB), default (omitted), and negative (> 1.0 MB)
    assert (
        release_gate.main(["verify-manifest", "--root", str(source_root), "--version", "1.1.5"]) == 0
    )
    vm_report = tmp_path / "vm_330.json"
    assert (
        release_gate.main(
            [
                "--report",
                str(vm_report),
                "verify-manifest",
                "--root",
                str(source_root),
                "--version",
                "1.1.5",
                "--max-setup-mb",
                "330",
            ]
        )
        == 0
    )
    assert json.loads(vm_report.read_text(encoding="utf-8"))["max_setup_mb"] == 330.0

    assert (
        release_gate.main(
            [
                "verify-manifest",
                "--root",
                str(source_root),
                "--version",
                "1.1.5",
                "--max-setup-mb",
                "1.0",
            ]
        )
        != 0
    )

    # CLI verify-delivery positive (<= 330 MB) & negative (> 1.0 MB)
    vd_ok_report = tmp_path / "vd_ok.json"
    assert (
        release_gate.main(
            [
                "verify-delivery",
                "--version",
                "1.1.5",
                "--source-root",
                str(source_root),
                "--pack-dir",
                str(pack_dir),
                "--no-install",
                "--max-setup-mb",
                "330",
                "--report",
                str(vd_ok_report),
            ]
        )
        == 0
    )
    vd_ok_data = json.loads(vd_ok_report.read_text(encoding="utf-8"))
    assert vd_ok_data["ok"] is True
    assert vd_ok_data["max_setup_mb"] == 330.0
    assert vd_ok_data["installer_size_mb"] >= 1.5

    vd_fail_report = tmp_path / "vd_fail.json"
    assert (
        release_gate.main(
            [
                "verify-delivery",
                "--version",
                "1.1.5",
                "--source-root",
                str(source_root),
                "--pack-dir",
                str(pack_dir),
                "--no-install",
                "--max-setup-mb",
                "1.0",
                "--report",
                str(vd_fail_report),
            ]
        )
        != 0
    )
    vd_fail_data = json.loads(vd_fail_report.read_text(encoding="utf-8"))
    assert vd_fail_data["ok"] is False
    assert "体积超限" in vd_fail_data["error"]

    # Self-test for 1.1.5 runs positive & negative --max-setup-mb assertions cleanly
    st = release_gate.run_self_test("1.1.5")
    assert st["ok"] is True
    case_names = {c["name"] for c in st["cases"]}  # type: ignore[union-attr]
    assert {"positive_setup_size_within_limit", "negative_oversized_setup_exe"}.issubset(case_names)


def test_v115_external_test_doc_contract_zero_hype_zero_disclosure() -> None:
    doc_path = release_gate.resolve_external_test_doc(REPO_ROOT, "1.1.5")
    assert doc_path == REPO_ROOT / "docs" / "v115-external-test.md"
    text = doc_path.read_text(encoding="utf-8")

    # Passes all standard external test doc gates
    release_gate.verify_external_test_doc_content(text, "1.1.5")
    assert release_gate.find_broken_markdown_links(REPO_ROOT, [doc_path]) == []
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == []
    assert HYPE.findall(text) == [], f"Hype words found in v115-external-test.md: {HYPE.findall(text)}"
    assert ".zip" not in text.lower()
    assert "1.1.4" not in text
    assert "1.0.9" not in text

    for required_kw in (
        "v1.1.5",
        "COZONE-Setup-win64-v1.1.5.exe",
        "SHA256SUMS.txt",
        "SHA256SUMS-win64.txt",
        "510 MB",
        "--max-setup-mb",
        "`1.1.5`",
        '"1.1.5"',
        "COZONE 最新版",
        "Start-COZONE-Test.cmd",
        "--test-profile",
        "--selfcheck",
        "顶栏去重",
        "双层左侧导航栏",
        "48px",
        "68px",
        "Ctrl+Shift+1 / 2 / 3 / 4 / 5",
        "影院",
        "直播",
        "音乐",
        "采集",
        "电子书",
        "tasks.json",
        "只读保护",
        "同一目录",
        "obsidian",
        "midnight",
        "alabaster",
        "paper",
    ):
        assert required_kw in text, f"docs/v115-external-test.md missing required keyword: {required_kw}"

    # Verify stale v1.1.4 leak is caught by release_gate for v1.1.5
    with pytest.raises(release_gate.ReleaseGateError, match="1.1.4"):
        release_gate.verify_external_test_doc_content(
            text + "\n残留旧包：COZONE-Setup-win64-v1.1.4.exe\n", "1.1.5"
        )


@pytest.mark.parametrize(
    "rel_path",
    [
        "tools/studio_visual_audit.py",
        "tools/release_gate.py",
        "docs/v115-external-test.md",
        "tests/test_v115_s30_perf_visual_release_gate.py",
    ],
)
def test_s30_owned_files_are_pure_utf8_lf_zero_bom(rel_path: str) -> None:
    path = REPO_ROOT / rel_path
    assert path.is_file(), f"Missing S30 owned file: {path}"
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel_path} must not contain UTF-8 BOM"
    assert b"\r" not in raw, f"{rel_path} must use pure LF line endings"
    text = raw.decode("utf-8")
    if rel_path != "tools/release_gate.py":
        assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == []

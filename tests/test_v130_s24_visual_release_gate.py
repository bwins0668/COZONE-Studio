"""v1.3.0 S24 Dual-Theme Visual Audit Engine, Release/Privacy Gate Hardening & v1.3.0 External Test Guide suite."""
from __future__ import annotations

import ast
import importlib.util
import json
import marshal
import os
from pathlib import Path
import struct
import subprocess
import sys
import zipfile
import zlib

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout, QWidget

from tests import qt_helpers
from tools import privacy_gate, release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIT_PATH = REPO_ROOT / "tools" / "studio_visual_audit.py"
RELEASE_GATE_PATH = REPO_ROOT / "tools" / "release_gate.py"
PRIVACY_GATE_PATH = REPO_ROOT / "tools" / "privacy_gate.py"
V130_EXT_DOC_PATH = REPO_ROOT / "docs" / "v130-external-test.md"
THIS_TEST_PATH = Path(__file__).resolve()

C24_OWNED_FILES = (
    AUDIT_PATH,
    RELEASE_GATE_PATH,
    PRIVACY_GATE_PATH,
    V130_EXT_DOC_PATH,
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


def _build_synthetic_pyz_bytes(module_names: list[str]) -> bytes:
    """Build a valid PyInstaller-format PYZ archive payload containing ``module_names`` in its marshaled TOC."""
    toc = {name: (0, 16, 4) for name in module_names}
    toc_bytes = marshal.dumps(toc)
    body = b"\x00" * 16
    toc_offset = 12 + len(body)
    header = b"PYZ\x00" + importlib.util.MAGIC_NUMBER + struct.pack("!i", toc_offset)
    return header + body + toc_bytes


# ---------------------------------------------------------------------------
# 1. Static Hygiene: Zero bare `except Exception: pass`, pure LF, zero disclosure
# ---------------------------------------------------------------------------
def test_c24_owned_files_encoding_lf_and_zero_forbidden_disclosure() -> None:
    for path in C24_OWNED_FILES:
        assert path.is_file(), f"Missing C24 owned file: {path}"
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path.name}"
        text = raw.decode("utf-8")
        # Exclude test source itself from matching the literal regex string definitions
        if path != THIS_TEST_PATH and path != RELEASE_GATE_PATH:
            hits = release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text)
            assert hits == [], f"Forbidden disclosure hit(s) in {path.name}: {hits}"


def test_studio_visual_audit_has_zero_bare_except_exception_pass() -> None:
    source = AUDIT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(AUDIT_PATH))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        is_bare = node.type is None
        is_broad_exc = isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
        is_pass_body = len(node.body) == 1 and (
            isinstance(node.body[0], ast.Pass)
            or (
                isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and node.body[0].value.value is Ellipsis
            )
        )
        if is_bare:
            offenders.append(f"L{node.lineno}: bare except:")
        elif is_broad_exc and is_pass_body:
            offenders.append(f"L{node.lineno}: except {node.type.id}: pass")
    assert offenders == [], "Forbidden bare/silent except handler(s) in studio_visual_audit.py:\n" + "\n".join(offenders)


# ---------------------------------------------------------------------------
# 2. Dual-Theme Matrix Alignment & Hex-Leak Detectors (Static + Runtime)
# ---------------------------------------------------------------------------
def test_dual_theme_matrix_constants_and_static_studio_hex_scan(tmp_path: Path) -> None:
    mod = _import_audit_module()

    assert mod.ALL_THEMES == ("obsidian", "alabaster")
    assert mod.DUAL_THEMES == ("obsidian", "alabaster")
    assert mod.ALL_SIZES == ("940x620", "1100x700", "1260x830", "1440x900")
    assert mod.ALL_DPI_SCALES == (1.0, 1.25, 1.5, 2.0)

    expected_core = {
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
    }
    assert expected_core <= set(mod.ALL_PAGES)
    assert expected_core <= set(mod.CORE_WORKBENCH_PAGES)

    # All shipped Studio page_*.py modules contain zero hardcoded #RRGGBB/#AARRGGBB hex literals
    assert mod.scan_studio_hex_leaks() == []

    # Positive control: synthetic page file with a hardcoded hex literal is caught
    dirty_page = tmp_path / "page_synthetic_dirty.py"
    dirty_page.write_text(
        '"""Docstring #060608 ignored."""\n'
        'def paint():\n'
        '    return "background: #1a2b3c;"\n',
        encoding="utf-8",
    )
    findings = mod.scan_studio_hex_leaks([dirty_page])
    assert len(findings) == 1
    assert findings[0]["hex"] == "#1a2b3c"
    assert findings[0]["line"] == 3


def test_runtime_widget_hex_leak_positive_and_negative_controls(app: QApplication, tmp_path: Path, monkeypatch) -> None:
    mod = _import_audit_module()

    host = QWidget()
    host.setObjectName("hexLeakHost")
    host.resize(360, 200)
    lay = QVBoxLayout(host)

    # Obsidian dark token leaked into alabaster light mode
    dark_leak = QFrame(host)
    dark_leak.setObjectName("darkLeakCard")
    dark_leak.setStyleSheet("QFrame#darkLeakCard { background: #0f0f12; border: 1px solid #202026; }")
    dark_leak.setFixedHeight(40)
    lay.addWidget(dark_leak)

    # Alabaster soft-sand token (valid in alabaster, leaked in obsidian)
    light_card = QFrame(host)
    light_card.setObjectName("softSandCard")
    light_card.setStyleSheet("QFrame#softSandCard { background: #e4e1db; color: #35322e; }")
    light_card.setFixedHeight(40)
    lay.addWidget(light_card)

    # Raw QSS leaked into user-facing label text
    text_leak = QLabel("Error style color: #060608 leaked", host)
    text_leak.setObjectName("qssTextLeakLbl")
    lay.addWidget(text_leak)

    # Clean label
    clean_lbl = QLabel("正常中文标题", host)
    clean_lbl.setObjectName("cleanHexLbl")
    lay.addWidget(clean_lbl)

    host.show()
    _flush(app)
    try:
        alb_hits = mod.audit_widget_hex_leaks(
            host,
            page="synthetic_hex",
            theme="alabaster",
            theme_mode="synthetic",
            size_label="360x200",
            dpi_scale=1.0,
        )
        alb_by_obj = {(h["objectName"], h["source"], h["leaked_hex"]) for h in alb_hits}
        assert ("darkLeakCard", "stylesheet", "#0f0f12") in alb_by_obj
        assert ("darkLeakCard", "stylesheet", "#202026") in alb_by_obj
        assert any(h["objectName"] == "qssTextLeakLbl" and h["source"] == "text" for h in alb_hits)
        assert not any(h["objectName"] == "softSandCard" for h in alb_hits)
        assert not any(h["objectName"] == "cleanHexLbl" for h in alb_hits)

        obs_hits = mod.audit_widget_hex_leaks(
            host,
            page="synthetic_hex",
            theme="obsidian",
            theme_mode="synthetic",
            size_label="360x200",
            dpi_scale=1.0,
        )
        obs_by_obj = {(h["objectName"], h["source"], h["leaked_hex"]) for h in obs_hits}
        assert ("softSandCard", "stylesheet", "#e4e1db") in obs_by_obj
        assert ("softSandCard", "stylesheet", "#35322e") in obs_by_obj
        assert not any(h["objectName"] == "darkLeakCard" for h in obs_hits)
    finally:
        host.close()
        host.deleteLater()
        _flush(app)

    # CLI --fail-on-hex-leaks gating
    sb_app = tmp_path / "sandbox" / "appdata"
    sb_loc = tmp_path / "sandbox" / "localappdata"
    out_dir = tmp_path / "hex_cli_out"
    sb_app.mkdir(parents=True, exist_ok=True)
    sb_loc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))

    fake_clean = {
        "themes": ["obsidian", "alabaster"],
        "sizes": ["1260x830"],
        "dpi_scales": [1.0],
        "pages_audited": ["music"],
        "contrast_violations": 0,
        "overlap_violations": 0,
        "clip_violations": 0,
        "hex_leak_violations": 0,
        "disabled_contrast_count": 0,
        "screenshots": [],
        "elapsed_seconds": 0.1,
        "summary": {"rogue_popups": 0, "hex_leak_violations": 0},
    }
    fake_leaked = {**fake_clean, "hex_leak_violations": 2, "summary": {"rogue_popups": 0, "hex_leak_violations": 2}}

    monkeypatch.setattr(mod, "run_visual_audit", lambda **_kw: fake_clean)
    assert mod.main(["--out-dir", str(out_dir), "--fail-on-hex-leaks"]) == 0

    monkeypatch.setattr(mod, "run_visual_audit", lambda **_kw: fake_leaked)
    assert mod.main(["--out-dir", str(out_dir), "--fail-on-hex-leaks"]) == 1
    assert mod.main(["--out-dir", str(out_dir)]) == 0


def test_real_dual_theme_core_workbench_audit_zero_contrast_clip_hex_and_popups(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _import_audit_module()

    sb_app = tmp_path / "sandbox" / "appdata"
    sb_loc = tmp_path / "sandbox" / "localappdata"
    out_dir = tmp_path / "dual_theme_audit"
    sb_app.mkdir(parents=True, exist_ok=True)
    sb_loc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(sb_app))
    monkeypatch.setenv("LOCALAPPDATA", str(sb_loc))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    report = mod.run_visual_audit(
        out_dir=out_dir,
        themes=mod.ALL_THEMES,
        sizes=("1260x830",),
        dpi_scales=(1.0,),
        pages=mod.CORE_WORKBENCH_PAGES,
        run_dpi_subprocesses=False,
        audit_secondary_windows=False,
        fail_on_rogue_popups=True,
        fail_on_hex_leaks=True,
        measure_workspace_switch=False,
        app=app,
    )

    loaded = json.loads((out_dir / "visual-audit-report.json").read_text(encoding="utf-8"))
    assert loaded["themes"] == ["obsidian", "alabaster"]
    assert loaded["contrast_violations"] == 0, loaded["violations"]
    assert loaded["overlap_violations"] == 0, loaded["violations"]
    assert loaded["clip_violations"] == 0, loaded["violations"]
    assert loaded["left_edge_clip_violations"] == 0, loaded["left_edge_clip_items"]
    assert loaded["hex_leak_violations"] == 0, loaded["hex_leak_items"]
    assert loaded["summary"]["hex_leak_violations"] == 0
    assert loaded["summary"]["rogue_popups"] == 0
    assert loaded["omnibar_workspace_dedup"] is True
    assert loaded["tooltip_size_ok"] is True

    for pg in ("music", "live", "cinema", "ebook_discover", "ebook_shelf", "capture", "transfers", "library", "control"):
        assert loaded["page_visit_counts"].get(pg, 0) >= 2, f"Page {pg} not visited in both themes"

    for theme_name in ("obsidian", "alabaster"):
        shot = out_dir / f"S23_theme_{theme_name}_1260x830.png"
        assert shot.is_file(), f"Missing screenshot: {shot}"
        img = QImage(str(shot))
        assert not img.isNull() and img.width() == 1260 and img.height() == 830
    assert report["engine_version"] == "2.1"


# ---------------------------------------------------------------------------
# 3. Release Gate: Optional PYZ Retired-Module Leak Check
# ---------------------------------------------------------------------------
def test_release_gate_pyz_retired_module_check_positive_and_negative(tmp_path: Path) -> None:
    retired = release_gate.load_spec_retired_modules(REPO_ROOT / "COZONE.spec", include_dead=True)
    assert len(retired) >= 33
    assert "cozone.gui.main_window" in retired
    assert "cozone.core.shuge_provider" in retired

    # Positive: clean standalone .pyz, embedded PE COZONE.exe, dist folder, and ZIP archive
    clean_mods = [
        "cozone",
        "cozone.__main__",
        "cozone.gui.studio.window",
        "cozone.gui.studio.page_music",
        "cozone.core.music_downloader",
    ]
    clean_pyz = tmp_path / "clean.pyz"
    clean_pyz.write_bytes(_build_synthetic_pyz_bytes(clean_mods))
    res_pyz = release_gate.verify_pyz_no_retired_modules(clean_pyz)
    assert res_pyz["ok"] is True
    assert res_pyz["total_pyz_modules"] == len(clean_mods)
    assert res_pyz["leaked_modules"] == []

    dist_dir = tmp_path / "dist-full" / "COZONE"
    dist_dir.mkdir(parents=True)
    clean_exe = dist_dir / "COZONE.exe"
    clean_exe.write_bytes(release_gate._make_minimal_pe_bytes(clean_pyz.read_bytes()))
    res_dir = release_gate.verify_pyz_no_retired_modules(dist_dir)
    assert res_dir["ok"] is True and res_dir["leaked_modules"] == []

    clean_zip = tmp_path / "clean_bundle.zip"
    with zipfile.ZipFile(clean_zip, "w") as zf:
        zf.writestr("COZONE/COZONE.exe", clean_exe.read_bytes())
    res_zip = release_gate.verify_pyz_no_retired_modules(clean_zip)
    assert res_zip["ok"] is True and res_zip["leaked_modules"] == []

    # Negative 1: retired UI module leaked into PYZ
    leaked_ui = tmp_path / "leaked_ui.exe"
    leaked_ui.write_bytes(
        release_gate._make_minimal_pe_bytes(
            _build_synthetic_pyz_bytes(clean_mods + ["cozone.gui.main_window", "cozone.gui.mw_tasks"])
        )
    )
    with pytest.raises(release_gate.ReleaseGateError, match="已退役模块"):
        release_gate.verify_pyz_no_retired_modules(leaked_ui)

    # Negative 2: dead runtime module leaked into PYZ
    leaked_dead = tmp_path / "leaked_dead.pyz"
    leaked_dead.write_bytes(_build_synthetic_pyz_bytes(clean_mods + ["cozone.core.shuge_provider"]))
    with pytest.raises(release_gate.ReleaseGateError, match="已退役模块"):
        release_gate.verify_pyz_no_retired_modules(leaked_dead)

    # Negative 3: dev tool module leaked when include_dev=True
    leaked_dev = tmp_path / "leaked_dev.pyz"
    leaked_dev.write_bytes(_build_synthetic_pyz_bytes(clean_mods + ["yt_dlp.__pyinstaller.hook"]))
    assert release_gate.verify_pyz_no_retired_modules(leaked_dev, include_dev=False)["ok"] is True
    with pytest.raises(release_gate.ReleaseGateError, match="已退役模块"):
        release_gate.verify_pyz_no_retired_modules(leaked_dev, include_dev=True)

    # Negative 4: non-PYZ stub binary fails closed
    stub_exe = tmp_path / "stub_no_pyz.exe"
    stub_exe.write_bytes(release_gate._make_minimal_pe_bytes(b"NO-PYZ-HERE"))
    with pytest.raises(release_gate.ReleaseGateError, match="PYZ"):
        release_gate.verify_pyz_no_retired_modules(stub_exe)

    # CLI check-pyz subcommand
    assert release_gate.main(["check-pyz", "--target", str(clean_exe)]) == 0
    assert release_gate.main(["check-pyz", "--target", str(leaked_ui)]) == 1


# ---------------------------------------------------------------------------
# 4. Release Gate & Privacy Gate: Windows-Only Workflow/Doc Hygiene & EXE PYZ Scan
# ---------------------------------------------------------------------------
def test_windows_only_workflow_and_doc_hygiene_helpers(tmp_path: Path) -> None:
    # Current repo workflows pass Windows-only gate
    wf_res = release_gate.verify_windows_only_workflows(REPO_ROOT)
    assert wf_res["ok"] is True and wf_res["violations"] == []

    # Current v1.3.0 external test doc passes Windows-only doc hygiene (README checked in Wave 2)
    doc_res = release_gate.verify_windows_only_doc_hygiene(REPO_ROOT, "1.3.0", check_readme=False)
    assert doc_res["ok"] is True and doc_res["external_test_doc"] == "v130-external-test.md"
    assert release_gate.main(["check-windows-only", "--repo", str(REPO_ROOT), "--version", "1.3.0", "--skip-readme"]) == 0

    # Synthetic clean Windows-only repo passes full check (workflows + README + ext doc)
    repo = tmp_path / "win_only_repo"
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / "docs").mkdir(parents=True)
    (repo / ".github" / "workflows" / "test-win.yml").write_text(
        "name: Windows CI\njobs:\n  test:\n    runs-on: windows-latest\n    steps:\n      - run: pytest\n",
        encoding="utf-8",
    )
    (repo / "docs" / "v130-external-test.md").write_text(
        V130_EXT_DOC_PATH.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (repo / "README.md").write_text(
        "# COZONE v1.3.0（Windows x64）\n\n"
        "当前版本：**v1.3.0**。\n\n"
        "内置 `obsidian`、`alabaster` 双主题。\n"
        "### 五大主工作台\n"
        "- **影院** - **直播** - **音乐** - **采集** - **电子书**\n"
        "快捷键 `Ctrl+Shift+1 / 2 / 3 / 4 / 5`，隔离启动 `Start-COZONE-Test.cmd` / `--test-profile`。\n"
        "安装包：`COZONE-Setup-win64-v1.3.0.exe`。\n\n"
        "## 历史版本记录\n\n### v1.0.0\n\n### v0.99.0\n\n### v0.98.0\n",
        encoding="utf-8",
    )
    assert release_gate.verify_windows_only_hygiene(repo, "1.3.0")["ok"] is True
    assert privacy_gate.scan_windows_only_workflows(repo) == []

    # Negative workflow 1: macOS runner in CI workflow
    (repo / ".github" / "workflows" / "bad-ci.yml").write_text(
        "name: Bad\njobs:\n  mac:\n    runs-on: macos-14\n    steps:\n      - run: echo hi\n",
        encoding="utf-8",
    )
    with pytest.raises(release_gate.ReleaseGateError, match="macOS"):
        release_gate.verify_windows_only_workflows(repo)
    assert len(privacy_gate.scan_windows_only_workflows(repo)) == 1
    (repo / ".github" / "workflows" / "bad-ci.yml").unlink()

    # Negative workflow 2: resurrected build-macos-dmg.yml
    (repo / ".github" / "workflows" / "build-macos-dmg.yml").write_text("name: mac\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="build-macos-dmg.yml"):
        release_gate.verify_windows_only_workflows(repo)
    (repo / ".github" / "workflows" / "build-macos-dmg.yml").unlink()

    # Negative doc: macOS DMG asset leaked in v1.3.0 external test doc
    ext_copy = repo / "docs" / "v130-external-test.md"
    orig_ext = ext_copy.read_text(encoding="utf-8")
    ext_copy.write_text(orig_ext + "\n安装包：COZONE-macos-arm64-v1.3.0.dmg\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="macOS"):
        release_gate.verify_windows_only_doc_hygiene(repo, "1.3.0")
    ext_copy.write_text(orig_ext, encoding="utf-8")


def test_privacy_gate_exe_and_tree_pyz_scan_and_zero_hits_on_c24_files(tmp_path: Path) -> None:
    needles = [b"fixture-owner"]

    # Standalone COZONE.exe with compressed private word in PYZ is caught by both scan_exe and scan_tree
    dist = tmp_path / "dist"
    dist.mkdir()
    exe = dist / "COZONE.exe"
    exe.write_bytes(b"MZ" + zlib.compress(b"leaked fixture-owner path inside pyz", 9))
    assert privacy_gate.scan_exe(exe, needles) == ["COZONE.exe!PYZ"]
    assert privacy_gate.scan_tree(dist, needles) == ["COZONE.exe!PYZ"]

    # Clean COZONE.exe passes both
    exe.write_bytes(b"MZ" + zlib.compress(b"clean frozen runtime module bytes", 9))
    assert privacy_gate.scan_exe(exe, needles) == []
    assert privacy_gate.scan_tree(dist, needles) == []

    # Stage all C24 owned files and run real privacy_gate.py CLI -> 0 hits
    staged = tmp_path / "c24_privacy_stage"
    staged.mkdir()
    for src in C24_OWNED_FILES:
        rel = src.relative_to(REPO_ROOT)
        dst = staged / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())

    real_needles = privacy_gate.words() or [b"localownercheck"]
    assert privacy_gate.scan_tree(staged, real_needles) == []

    words_file = tmp_path / "private_words.txt"
    extra = [w.decode("utf-8") for w in real_needles]
    user_word = os.environ.get("USERNAME", "")
    if len(user_word) >= 4:
        extra.append(user_word)
    words_file.write_text("\n".join(sorted(set(extra or ["localownercheck"]))) + "\n", encoding="utf-8")
    env = dict(os.environ, COZONE_PRIVATE_WORDS=str(words_file))
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            str(PRIVACY_GATE_PATH),
            "--tree",
            str(staged),
            "--windows-only-root",
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "privacy gate: 0 hits" in proc.stdout


# ---------------------------------------------------------------------------
# 5. docs/v130-external-test.md Full Contract & Highlight Coverage
# ---------------------------------------------------------------------------
def test_v130_external_test_doc_contract_and_highlights() -> None:
    ver = "1.3.0"
    doc_path = release_gate.resolve_external_test_doc(REPO_ROOT, ver)
    assert doc_path == V130_EXT_DOC_PATH
    text = doc_path.read_text(encoding="utf-8")

    # Passes all release_gate checks & zero disclosure/link/retired-asset leaks
    release_gate.verify_external_test_doc_content(text, ver)
    assert release_gate.find_broken_markdown_links(REPO_ROOT, [doc_path]) == []
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == []
    assert f"COZONE-win64-v{ver}.zip" not in text
    assert f"COZONE-win64-lite-v{ver}.zip" not in text
    assert "COZONE-macos-" not in text
    assert "COZONE-Setup-win64-v1.2.6.exe" not in text

    # Every mandatory release_gate + test_v105_s24_release_gate keyword
    required_keywords = (
        "v1.3.0",
        "COZONE-Setup-win64-v1.3.0.exe",
        "SHA256SUMS-win64.txt",
        "1.3.0",
        "`1.3.0`",
        '"1.3.0"',
        "COZONE 最新版",
        "电子书",
        "Ctrl+Shift+1 / 2 / 3 / 4 / 5",
        "Start-COZONE-Test.cmd",
        "--test-profile",
        "tasks.json",
        "只读保护",
        "同一目录",
        "obsidian",
        "midnight",
        "alabaster",
        "paper",
        "自动重启",
        "离线缓存",
        "510 MB",
        "MP4",
        "CBZ",
    )
    for kw in required_keywords:
        assert kw in text, f"docs/v130-external-test.md missing required keyword: {kw}"

    # All 7 v1.3.0 highlights documented clearly
    highlight_tokens = (
        "瘦身",
        "模板",
        "历史",
        "LRC",
        "52",
        "TS",
        "预取",
        "37,702",
        "16ms",
        "实景",
        "fragmented MP4",
        "换源",
        "全本缓存",
        "Soft Sand",
        "卷页",
        "有效性预检",
        "4 路并发",
        "HLS",
    )
    for tok in highlight_tokens:
        assert tok in text, f"docs/v130-external-test.md missing v1.3.0 highlight token: {tok}"

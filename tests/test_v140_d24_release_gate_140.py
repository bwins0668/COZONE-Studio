"""v1.4.0 D24 External Test Guide, Privacy, Link Integrity & <495 MB Installer Gate Readiness suite."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core import app_updater
from tools import privacy_gate, release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_GATE_PATH = REPO_ROOT / "tools" / "release_gate.py"
PRIVACY_GATE_PATH = REPO_ROOT / "tools" / "privacy_gate.py"
V140_EXT_DOC_PATH = REPO_ROOT / "docs" / "v140-external-test.md"
THIS_TEST_PATH = Path(__file__).resolve()

D24_OWNED_FILES = (
    RELEASE_GATE_PATH,
    V140_EXT_DOC_PATH,
    THIS_TEST_PATH,
)

V140_VERSION = "1.4.0"
V140_MAX_SETUP_MB = 495.0


def _make_clean_v140_readme(extra_current: str = "") -> str:
    setup_name = release_gate.expected_windows_name(V140_VERSION, "full")
    return (
        f"# COZONE v{V140_VERSION}（Windows x64）\n\n"
        f"当前版本：**v{V140_VERSION}**。\n\n"
        "内置 `obsidian`、`alabaster` 双主题（平滑兼容旧版 `midnight` / `paper` 配置迁移）。\n\n"
        "### 五大主工作台\n"
        "- **影院**（`Ctrl+Shift+1`）\n"
        "- **直播**（`Ctrl+Shift+2`）\n"
        "- **音乐**（`Ctrl+Shift+3`）\n"
        "- **采集**（`Ctrl+Shift+4`）\n"
        "- **电子书**（`Ctrl+Shift+5`）\n\n"
        "快捷键：`Ctrl+Shift+1 / 2 / 3 / 4 / 5`，隔离启动：`Start-COZONE-Test.cmd` / `--test-profile`。\n"
        f"安装程序：`{setup_name}`（`<495 MB`）。\n"
        "详细外测核对见 [docs/v140-external-test.md](docs/v140-external-test.md)。\n"
        f"{extra_current}\n"
        "---\n\n"
        "## 历史版本记录\n\n"
        f"### v{V140_VERSION}\n\n"
        "- 影院即时乐观起播、直播亚 1.5s 备线容灾、作品库亚 50ms 灯箱与 <495 MB 安装包。\n\n"
        "### v1.3.0\n\n- 打包瘦身与纯聚合音乐下载器 2.0。\n\n"
        "### v1.0.0\n\n- 跨平台支持。\n\n"
        "### v0.99.0\n\n- 视觉与代理优化。\n\n"
        "### v0.98.0\n\n- 断流与存储优化。\n"
    )


def _build_synthetic_v140_release(root: Path, *, extra_payload_bytes: bytes = b"") -> dict[str, object]:
    """Construct an isolated synthetic v1.4.0 Windows Setup EXE release tree using the real v140 doc."""
    ver = V140_VERSION
    source_root = root / "source"
    release_dir = source_root / "release"
    release_dir.mkdir(parents=True, exist_ok=True)
    dist_dir = source_root / "dist-full" / "COZONE"
    dist_dir.mkdir(parents=True, exist_ok=True)
    pack_dir = root / "pack" / f"v{ver}"
    pack_dir.mkdir(parents=True, exist_ok=True)

    setup_name = release_gate.expected_windows_name(ver, "full")
    setup_exe = release_dir / setup_name
    ext_doc = V140_EXT_DOC_PATH.read_text(encoding="utf-8")
    readme = _make_clean_v140_readme()

    entries: dict[str, bytes] = {
        "COZONE.exe": release_gate._make_minimal_pe_bytes(b"SYNTHETIC-COZONE-V140"),
        "README.md": readme.encode("utf-8"),
        "外测说明.md": ext_doc.encode("utf-8"),
        "docs/v140-external-test.md": ext_doc.encode("utf-8"),
        "Start-COZONE-Test.cmd": b"@echo off\r\nCOZONE.exe --test-profile\r\n",
        "LICENSE": b"GPL-2.0\n",
        "THIRD_PARTY_NOTICES.md": b"# Third Party Notices\n",
        "_internal/cozone_variant.txt": b"full\n",
        "_internal/imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v7.1.exe": app_updater.make_minimal_pe_bytes(b"FFMPEG"),
        "_internal/deno/deno.exe": app_updater.make_minimal_pe_bytes(b"DENO"),
        "_internal/PySide6/QtWebEngineProcess.exe": app_updater.make_minimal_pe_bytes(b"QWEP"),
        "_internal/PySide6/resources/v8_context_snapshot.bin": b"V8SNAP",
    }
    for rel, data in sorted(entries.items()):
        dst = dist_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)

    payload_bytes = app_updater.make_minimal_pe_bytes(
        b"SYNTHETIC-INNO-SETUP-v1.4.0" + extra_payload_bytes
    )
    setup_exe.write_bytes(payload_bytes)
    man_info = release_gate.write_release_manifest(
        source_root,
        ver,
        ["full"],
        max_setup_mb=V140_MAX_SETUP_MB,
    )
    setup_sha = str(man_info["hashes"][setup_name])  # type: ignore[index]

    shutil.copy2(setup_exe, pack_dir / setup_name)
    (pack_dir / release_gate.PACK_MANIFEST_NAME).write_text(
        f"{setup_sha}  {setup_name}\n",
        encoding="utf-8",
        newline="\n",
    )
    (pack_dir / "外测说明.md").write_text(ext_doc, encoding="utf-8", newline="\n")
    (pack_dir / "测试说明.txt").write_text(
        f"COZONE v{ver} 向导安装说明\n"
        f"安装包：{setup_name}\n"
        f"隔离启动：Start-COZONE-Test.cmd\n"
        f"校验清单：SHA256SUMS.txt\n",
        encoding="utf-8",
        newline="\n",
    )
    receipt = {
        "version": ver,
        "installer": setup_name,
        "sha256": setup_sha,
        "size": len(payload_bytes),
        "files": [setup_name, release_gate.PACK_MANIFEST_NAME, "外测说明.md", "测试说明.txt"],
    }
    (pack_dir / release_gate.DELIVERY_RECEIPT_NAME).write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return {
        "version": ver,
        "source_root": source_root,
        "release_dir": release_dir,
        "dist_dir": dist_dir,
        "pack_dir": pack_dir,
        "setup_name": setup_name,
        "setup_exe": setup_exe,
        "setup_sha256": setup_sha,
        "manifest_info": man_info,
    }


# ---------------------------------------------------------------------------
# 1. Static File Hygiene: UTF-8 no BOM, pure LF, zero disclosure leaks
# ---------------------------------------------------------------------------
def test_d24_owned_files_encoding_lf_and_zero_forbidden_disclosure() -> None:
    for path in D24_OWNED_FILES:
        assert path.is_file(), f"Missing D24 owned file: {path}"
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path.name}"
        text = raw.decode("utf-8")
        if path == V140_EXT_DOC_PATH:
            hits = release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text)
            assert hits == [], f"Forbidden disclosure hit(s) in {path.name}: {hits}"


# ---------------------------------------------------------------------------
# 2. docs/v140-external-test.md Completeness, Links & Windows-Only Contract
# ---------------------------------------------------------------------------
def test_v140_external_test_doc_contract_keywords_and_highlights() -> None:
    doc_path = release_gate.resolve_external_test_doc(REPO_ROOT, V140_VERSION)
    assert doc_path == V140_EXT_DOC_PATH
    text = doc_path.read_text(encoding="utf-8")

    # Release gate verification + link integrity + zero disclosure + Windows-only hygiene
    release_gate.verify_external_test_doc_content(text, V140_VERSION)
    assert release_gate.find_broken_markdown_links(REPO_ROOT, [doc_path]) == []
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == []

    win_doc = release_gate.verify_windows_only_doc_hygiene(REPO_ROOT, V140_VERSION, check_readme=False)
    assert win_doc["ok"] is True
    assert win_doc["external_test_doc"] == "v140-external-test.md"
    assert release_gate.verify_windows_only_workflows(REPO_ROOT)["ok"] is True
    assert (
        release_gate.main(
            ["check-windows-only", "--repo", str(REPO_ROOT), "--version", V140_VERSION, "--skip-readme"]
        )
        == 0
    )

    # Zero retired Windows ZIP, macOS, or stale previous version leaks
    assert f"COZONE-win64-v{V140_VERSION}.zip" not in text
    assert f"COZONE-win64-lite-v{V140_VERSION}.zip" not in text
    assert "COZONE-macos-" not in text
    assert "SHA256SUMS-macos" not in text
    assert "build_macos.sh" not in text
    assert "COZONE.app" not in text
    for stale_ver in ("1.3.0", "1.2.6", "1.1.4", "1.0.9"):
        assert f"COZONE-Setup-win64-v{stale_ver}.exe" not in text

    # Every mandatory keyword required by release_gate & test_v105_s24_release_gate
    required_keywords = (
        "v1.4.0",
        "COZONE-Setup-win64-v1.4.0.exe",
        "SHA256SUMS-win64.txt",
        "1.4.0",
        "`1.4.0`",
        '"1.4.0"',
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
        assert kw in text, f"docs/v140-external-test.md missing required keyword: {kw}"

    # Every v1.4.0 feature & slimming highlight must be covered
    v140_highlights = (
        "495 MB",
        "<495 MB",
        "PYINSTALLER_ZLIB_COMPRESSION_LEVEL=0",
        "乐观起播",
        "加载舞台",
        "loading stage",
        "一键切线",
        "零跳变",
        "全屏浮层",
        "双行影院进度条",
        "M / B / X / C / Z",
        "180ms",
        "虚拟化海报墙",
        "1.5s",
        "备线容灾",
        "原生控制栏",
        "异步停止录制",
        "tool_row",
        "池化悬停预览",
        "50ms",
        "Lightbox",
        "惰性",
        "OmniBar",
        "续播",
        "画中画",
        "auto-PiP",
        "跨平台",
        "LRC",
        "pool=96",
        "SAN",
        "IDNA",
    )
    for tok in v140_highlights:
        assert tok in text, f"docs/v140-external-test.md missing v1.4.0 highlight token: {tok}"


def test_release_gate_rejects_stale_v130_leaks_in_v140_external_test_doc() -> None:
    clean_v140 = V140_EXT_DOC_PATH.read_text(encoding="utf-8")
    release_gate.verify_external_test_doc_content(clean_v140, V140_VERSION)

    for leak in (
        "确认当前显示的版本号为 `1.3.0`",
        '输出 JSON 中版本为 `"1.3.0"`',
        "版本号（`1.3.0`）",
        "COZONE-Setup-win64-v1.3.0.exe",
    ):
        with pytest.raises(release_gate.ReleaseGateError, match="1.3.0"):
            release_gate.verify_external_test_doc_content(clean_v140 + f"\n{leak}\n", V140_VERSION)


# ---------------------------------------------------------------------------
# 3. <495 MB Installer Gate Readiness (Boundary + Manifest + Delivery + Self-Test)
# ---------------------------------------------------------------------------
def test_setup_size_limit_495_mb_exact_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert release_gate.V140_MAX_SETUP_MB == 495.0

    fake_exe = tmp_path / "COZONE-Setup-win64-v1.4.0.exe"
    fake_exe.write_bytes(release_gate._make_minimal_pe_bytes(b"SIZE-BOUNDARY-CHECK"))

    exact_495_mib = 495 * 1024 * 1024
    real_stat = Path.stat
    target_norm = os.path.normcase(os.path.abspath(str(fake_exe)))

    def _mock_size(size_bytes: int):
        def _fake_stat(self: Path, *args, **kwargs):
            if os.path.normcase(os.path.abspath(os.fspath(self))) == target_norm:
                st = real_stat(self, *args, **kwargs)
                return SimpleNamespace(st_mode=st.st_mode, st_size=size_bytes)
            return real_stat(self, *args, **kwargs)

        return _fake_stat

    # 494.5 MiB -> PASS
    monkeypatch.setattr(Path, "stat", _mock_size(int(494.5 * 1024 * 1024)))
    ok_under = release_gate.verify_setup_size_limit(fake_exe, V140_MAX_SETUP_MB)
    assert ok_under is not None
    assert ok_under["within_limit"] is True
    assert ok_under["max_setup_mb"] == 495.0
    assert ok_under["size_mb"] == 494.5

    # Exact 495.0 MiB ceiling -> PASS
    monkeypatch.setattr(Path, "stat", _mock_size(exact_495_mib))
    ok_exact = release_gate.verify_setup_size_limit(fake_exe, V140_MAX_SETUP_MB)
    assert ok_exact is not None and ok_exact["within_limit"] is True

    # 495 MiB + 1 byte -> FAIL
    monkeypatch.setattr(Path, "stat", _mock_size(exact_495_mib + 1))
    with pytest.raises(release_gate.ReleaseGateError, match="体积超限"):
        release_gate.verify_setup_size_limit(fake_exe, V140_MAX_SETUP_MB)

    # 500 MiB (would pass old 510 MB gate, MUST fail new 495 MB gate) -> FAIL
    monkeypatch.setattr(Path, "stat", _mock_size(500 * 1024 * 1024))
    assert release_gate.verify_setup_size_limit(fake_exe, 510.0)["within_limit"] is True  # type: ignore[index]
    with pytest.raises(release_gate.ReleaseGateError, match="体积超限"):
        release_gate.verify_setup_size_limit(fake_exe, V140_MAX_SETUP_MB)


def test_v140_end_to_end_manifest_delivery_bundle_docs_and_selftest(tmp_path: Path) -> None:
    # 1. End-to-end synthetic v1.4.0 manifest + verify-manifest + verify-delivery with --max-setup-mb 495
    env = _build_synthetic_v140_release(tmp_path / "v140_rel", extra_payload_bytes=b"X" * 1024)
    source_root = Path(env["source_root"])  # type: ignore[arg-type]
    pack_dir = Path(env["pack_dir"])  # type: ignore[arg-type]
    man_info = env["manifest_info"]  # type: ignore[assignment]
    assert man_info["version"] == V140_VERSION  # type: ignore[index]
    assert man_info["max_setup_mb"] == V140_MAX_SETUP_MB  # type: ignore[index]

    assert (
        release_gate.main(
            [
                "manifest",
                "--root",
                str(source_root),
                "--version",
                V140_VERSION,
                "--variant",
                "full",
                "--max-setup-mb",
                "495",
            ]
        )
        == 0
    )
    assert (
        release_gate.main(
            [
                "verify-manifest",
                "--root",
                str(source_root),
                "--version",
                V140_VERSION,
                "--variant",
                "full",
                "--max-setup-mb",
                "495",
            ]
        )
        == 0
    )
    report_ok = tmp_path / "v140_delivery_ok.json"
    assert (
        release_gate.main(
            [
                "verify-delivery",
                "--version",
                V140_VERSION,
                "--source-root",
                str(source_root),
                "--pack-dir",
                str(pack_dir),
                "--no-install",
                "--strict-payload",
                "--max-setup-mb",
                "495",
                "--report",
                str(report_ok),
            ]
        )
        == 0
    )
    rep = json.loads(report_ok.read_text(encoding="utf-8"))
    assert rep["ok"] is True
    assert rep["version"] == V140_VERSION
    assert rep["installer"] == "COZONE-Setup-win64-v1.4.0.exe"
    assert rep["max_setup_mb"] == 495.0
    assert rep["forbidden_state_hits"] == 0
    assert rep["forbidden_disclosure_hits"] == 0

    # Negative: tiny ceiling triggers failure across manifest / verify-manifest / verify-delivery
    assert (
        release_gate.main(
            [
                "manifest",
                "--root",
                str(source_root),
                "--version",
                V140_VERSION,
                "--variant",
                "full",
                "--max-setup-mb",
                "0.0001",
            ]
        )
        == 1
    )
    assert (
        release_gate.main(
            [
                "verify-manifest",
                "--root",
                str(source_root),
                "--version",
                V140_VERSION,
                "--max-setup-mb",
                "0.0001",
            ]
        )
        == 1
    )
    assert (
        release_gate.main(
            [
                "verify-delivery",
                "--version",
                V140_VERSION,
                "--source-root",
                str(source_root),
                "--pack-dir",
                str(pack_dir),
                "--no-install",
                "--max-setup-mb",
                "0.0001",
            ]
        )
        == 1
    )

    # 2. prepare_bundle_docs in a synthetic v1.4.0 repo produces zero broken links
    fake_repo = tmp_path / "fake_v140_repo"
    (fake_repo / "cozone").mkdir(parents=True)
    (fake_repo / "docs").mkdir(parents=True)
    (fake_repo / "assets" / "portable").mkdir(parents=True)
    (fake_repo / "cozone" / "__init__.py").write_text('__version__ = "1.4.0"\n', encoding="utf-8")
    (fake_repo / "README.md").write_text(_make_clean_v140_readme(), encoding="utf-8")
    (fake_repo / "LICENSE").write_text("GPL-2.0\n", encoding="utf-8")
    (fake_repo / "THIRD_PARTY_NOTICES.md").write_text("# Notices\n", encoding="utf-8")
    shutil.copy2(REPO_ROOT / "assets" / "portable" / "Start-COZONE-Test.cmd", fake_repo / "assets" / "portable" / "Start-COZONE-Test.cmd")
    shutil.copy2(V140_EXT_DOC_PATH, fake_repo / "docs" / "v140-external-test.md")

    assert release_gate.verify_repo_docs(fake_repo, V140_VERSION)["broken_links"] == 0
    bundle = tmp_path / "bundle_v140"
    bundle.mkdir()
    prep = release_gate.prepare_bundle_docs(fake_repo, bundle, V140_VERSION)
    assert prep["version"] == V140_VERSION
    assert prep["external_test_doc"] == "v140-external-test.md"
    assert release_gate.find_broken_markdown_links(bundle) == []

    # 3. Built-in release_gate self-test passes cleanly for version 1.4.0
    st = release_gate.run_self_test(version=V140_VERSION)
    assert st["ok"] is True
    assert st["version"] == V140_VERSION
    assert st["installer"] == "COZONE-Setup-win64-v1.4.0.exe"
    assert all(c["passed"] for c in st["cases"])  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 4. Privacy Gate Readiness (0 hits across D24 files + Windows-only workflows)
# ---------------------------------------------------------------------------
def test_privacy_gate_zero_hits_on_d24_files(tmp_path: Path) -> None:
    staged = tmp_path / "d24_privacy_stage"
    staged.mkdir()
    for src in D24_OWNED_FILES:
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

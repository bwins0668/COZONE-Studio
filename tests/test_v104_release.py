"""D01 + D02 release verification, shared manifest, documentation links, and simulated Setup EXE delivery tests."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import cozone
from cozone.core import app_updater
from tools import release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]


def _compile_stub_cozone_exe(out_exe: Path, *, version: str = "1.0.9", variant: str = "full", exit_code: int = 0) -> None:
    """Compile a tiny native Windows console executable responding to --selfcheck and --version."""
    out_exe.parent.mkdir(parents=True, exist_ok=True)
    webengine_literal = "true" if variant == "full" else "false"
    cs_code = (
        "using System;\n"
        "public static class StubApp {\n"
        "    public static int Main(string[] args) {\n"
        "        foreach (string a in args) {\n"
        "            if (a == \"--selfcheck\") {\n"
        f"                Console.WriteLine(\"{{\\\"version\\\":\\\"{version}\\\",\\\"variant\\\":\\\"{variant}\\\",\\\"webengine\\\":{webengine_literal}}}\");\n"
        f"                return {int(exit_code)};\n"
        "            }\n"
        "            if (a == \"--version\") {\n"
        f"                Console.WriteLine(\"COZONE {version}\");\n"
        f"                return {int(exit_code)};\n"
        "            }\n"
        "        }\n"
        f"        return {int(exit_code)};\n"
        "    }\n"
        "}\n"
    )
    cs_file = out_exe.with_suffix(".cs")
    cs_file.write_text(cs_code, encoding="utf-8")
    ps_cmd = (
        "$ErrorActionPreference = 'Stop'; "
        "$src = [IO.File]::ReadAllText($env:CZ_CS_FILE); "
        "Add-Type -TypeDefinition $src -OutputAssembly $env:CZ_OUT_EXE -OutputType ConsoleApplication"
    )
    env = os.environ.copy()
    env["CZ_CS_FILE"] = str(cs_file.resolve())
    env["CZ_OUT_EXE"] = str(out_exe.resolve())
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
        check=False,
    )
    cs_file.unlink(missing_ok=True)
    assert proc.returncode == 0 and out_exe.is_file(), f"Failed to compile stub exe: {proc.stderr or proc.stdout}"


def _build_simulated_bundle(
    out_root: Path,
    *,
    version: str = "1.0.9",
    variant: str = "full",
    exe_version: str | None = None,
    exe_exit_code: int = 0,
    tag: str = "",
) -> tuple[Path, Path]:
    """Create a realistic simulated dist-<variant>/COZONE folder + Windows Setup EXE with full release_gate docs."""
    suffix = f"-{tag}" if tag else ""
    folder = out_root / f"dist-{variant}{suffix}" / "COZONE"
    folder.mkdir(parents=True, exist_ok=True)
    _compile_stub_cozone_exe(
        folder / "COZONE.exe",
        version=exe_version or version,
        variant=variant,
        exit_code=exe_exit_code,
    )
    # Populate required full-build runtime executables + additional files matching real release gate
    internal = folder / "_internal"
    internal.mkdir(parents=True, exist_ok=True)
    (internal / "cozone_variant.txt").write_text(f"{variant}\n", encoding="utf-8")
    runtime_files = {
        internal / "imageio_ffmpeg" / "binaries" / "ffmpeg-win-x86_64-v7.1.exe": app_updater.make_minimal_pe_bytes(
            b"FFMPEG"
        ),
        internal / "deno" / "deno.exe": app_updater.make_minimal_pe_bytes(b"DENO"),
        internal / "PySide6" / "QtWebEngineProcess.exe": app_updater.make_minimal_pe_bytes(b"QWEP"),
        internal / "PySide6" / "resources" / "v8_context_snapshot.bin": b"V8SNAP",
    }
    for rpath, rbytes in runtime_files.items():
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_bytes(rbytes)
    for idx in range(12):
        (internal / f"runtime_mod_{idx:02d}.dat").write_text(f"payload-{variant}-{idx}\n", encoding="utf-8")

    release_gate.prepare_bundle_docs(REPO_ROOT, folder, version)

    release_dir = out_root / "release"
    release_dir.mkdir(parents=True, exist_ok=True)
    setup_name = release_gate.expected_windows_name(version, "full")
    setup_path = release_dir / setup_name
    setup_path.write_bytes(
        app_updater.make_minimal_pe_bytes(f"SIMULATED-INNO-SETUP-{version}-{variant}{suffix}".encode("ascii"))
    )
    return folder, setup_path


def _locate_real_companion() -> Path:
    candidates = [
        Path(os.environ.get("OG_NATIVE_COMPANION", "")) if os.environ.get("OG_NATIVE_COMPANION") else None,
        Path("D:/cozone-build") / release_gate.COMPANION_NAME,
        REPO_ROOT / "OmniGrab-release-materials" / "v0.26.0" / release_gate.COMPANION_NAME,
        REPO_ROOT.parent / "OmniGrab-release-materials" / "v0.26.0" / release_gate.COMPANION_NAME,
    ]
    for c in candidates:
        if c is not None and c.is_file():
            return c
    pytest.skip("Real GPL companion archive not found in standard build locations")


def _write_shortcut(lnk_path: Path, target: Path, workdir: Path, args: str = "") -> None:
    release_gate._create_windows_shortcut(lnk_path, target, workdir, args=args)


def test_d01_manifest_generation_app_updater_roundtrip_and_historical_preservation(tmp_path: Path) -> None:
    ver = cozone.__version__
    assert ver == "1.10.0"
    out_root = tmp_path / "build_root"
    rel_dir = out_root / "release"
    rel_dir.mkdir(parents=True, exist_ok=True)

    # Seed pre-1.0.9 historical packages + stale v1.0.1 manifest (exact baseline D01 defect)
    historical_names = [
        "COZONE-win64-v0.99.0.zip",
        "COZONE-win64-v1.0.1.zip",
        "COZONE-win64-v1.0.3.zip",
    ]
    for hname in historical_names:
        (rel_dir / hname).write_bytes(f"historical-{hname}".encode("utf-8"))

    manifest_path = rel_dir / "SHA256SUMS-win64.txt"
    manifest_path.write_text(
        "8cb93e8e9df1441cb8f883d2b093fcdda5cd0a9ff425fa3d1c4e1df1ca62afff  COZONE-win64-v1.0.1.zip\n"
        "1a502204658a67237df052a243ed17db5ecc2097a0c6e954d67979399bc481c4  COZONE-win64-lite-v1.0.1.zip\n",
        encoding="utf-8",
    )

    _folder, full_setup = _build_simulated_bundle(out_root, version=ver, variant="full")

    # Stale v1.0.1 manifest MUST fail verification before regenerating manifest
    with pytest.raises(release_gate.ReleaseGateError, match="漏项或版本过期"):
        release_gate.verify_manifest_with_app_updater(
            manifest_path,
            release_dir=rel_dir,
            version=ver,
            variants=["full"],
        )

    # Regenerate manifest via CLI (exact build.ps1 hook)
    rc = release_gate.main(["manifest", "--root", str(out_root), "--version", ver, "--variant", "full"])
    assert rc == 0

    # Pre-1.0.9 historical packages MUST all remain untouched!
    for hname in historical_names:
        assert (rel_dir / hname).read_bytes() == f"historical-{hname}".encode("utf-8")

    # Manifest must list ONLY COZONE-Setup-win64-v1.0.9.exe and parse via app_updater
    parsed = app_updater._parse_sha256sums(manifest_path.read_text(encoding="utf-8"))
    expected_setup_name = f"COZONE-Setup-win64-v{ver}.exe"
    assert {k.lower() for k in parsed} == {expected_setup_name.lower()}
    assert parsed[expected_setup_name] == hashlib.sha256(full_setup.read_bytes()).hexdigest()
    assert (out_root / "installer-build.json").is_file()

    # Lite variant on v1.0.9+ Windows Setup EXE MUST be rejected
    rc_lite = release_gate.main(
        ["manifest", "--root", str(out_root), "--version", ver, "--variant", "full", "--variant", "lite"]
    )
    assert rc_lite != 0

    # Stray same-version Windows .zip in release/ MUST be rejected
    stray_zip = rel_dir / f"COZONE-win64-v{ver}.zip"
    stray_zip.write_bytes(b"PK\x03\x04retired-zip")
    try:
        assert release_gate.main(["verify-manifest", "--root", str(out_root), "--version", ver]) != 0
    finally:
        stray_zip.unlink()


def test_d01_negative_cases_wrong_hash_missing_item_extra_item_non_pe_and_parity(tmp_path: Path) -> None:
    ver = cozone.__version__
    out_root = tmp_path / "neg_root"
    folder, full_setup = _build_simulated_bundle(out_root, version=ver, variant="full")
    rel_dir = out_root / "release"
    manifest_path = rel_dir / "SHA256SUMS-win64.txt"
    release_gate.write_release_manifest(out_root, ver, ["full"])
    good_manifest = manifest_path.read_text(encoding="utf-8")
    setup_name = f"COZONE-Setup-win64-v{ver}.exe"

    # 1. Wrong hash
    manifest_path.write_text("0" * 64 + f"  {setup_name}\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="SHA-256 哈希不匹配"):
        release_gate.verify_manifest_with_app_updater(manifest_path, release_dir=rel_dir, version=ver, variants=["full"])

    # 2. Missing expected Setup EXE item (stale old version only)
    manifest_path.write_text("0" * 64 + "  COZONE-Setup-win64-v1.0.8.exe\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="漏项"):
        release_gate.verify_manifest_with_app_updater(manifest_path, release_dir=rel_dir, version=ver, variants=["full"])

    # 3. Extra/stale item in manifest
    manifest_path.write_text(
        good_manifest + ("1" * 64) + "  COZONE-win64-v1.0.1.zip\n",
        encoding="utf-8",
    )
    with pytest.raises(release_gate.ReleaseGateError, match="非本轮实际包型或过期版本"):
        release_gate.verify_manifest_with_app_updater(manifest_path, release_dir=rel_dir, version=ver, variants=["full"])
    manifest_path.write_text(good_manifest, encoding="utf-8")

    # 4. Corrupt / non-PE .exe payload (even when SHA-256 matches manifest)
    orig_setup_bytes = full_setup.read_bytes()
    bad_pe_bytes = b"PK\x03\x04NOT-A-PE-SETUP-INSTALLER" + (b"\x00" * 64)
    full_setup.write_bytes(bad_pe_bytes)
    manifest_path.write_text(f"{hashlib.sha256(bad_pe_bytes).hexdigest()}  {setup_name}\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="PE"):
        release_gate.verify_manifest_with_app_updater(manifest_path, release_dir=rel_dir, version=ver, variants=["full"])
    full_setup.write_bytes(orig_setup_bytes)
    manifest_path.write_text(good_manifest, encoding="utf-8")

    # 5. Folder vs installer-build.json payload parity mismatch (extra file added to dist folder after manifest)
    recorded = json.loads((out_root / "installer-build.json").read_text(encoding="utf-8"))
    extra_file = folder / "_internal" / "unpacked_only.dat"
    extra_file.write_text("drift", encoding="utf-8")
    try:
        current_payload = release_gate._installer_payload(folder, ver)
        assert current_payload != recorded["files"]
    finally:
        extra_file.unlink()


def test_d01_deliver_and_install_positive_and_negative_simulations(tmp_path: Path) -> None:
    ver = cozone.__version__
    real_companion = _locate_real_companion()

    out_root = tmp_path / "sim_out"
    sim_desktop = tmp_path / "sim_desktop"
    sim_programs = tmp_path / "sim_programs"
    sim_desktop.mkdir()
    sim_programs.mkdir()

    # Seed historical pre-1.0.9 zip in release/ to prove deliver.ps1 preserves it
    (out_root / "release").mkdir(parents=True)
    old_zip = out_root / "release" / "COZONE-win64-v1.0.3.zip"
    old_zip.write_bytes(b"keep-old-103-release")

    _folder, full_setup = _build_simulated_bundle(out_root, version=ver, variant="full")
    release_gate.write_release_manifest(out_root, ver, ["full"])
    setup_name = full_setup.name
    setup_sha = release_gate.sha256_file(full_setup)

    # Seed an older v1.0.3 installed copy + custom aggregation_sources.json + shortcut
    prev_install = sim_programs / "COZONE"
    _compile_stub_cozone_exe(prev_install / "COZONE.exe", version="1.0.3", variant="full", exit_code=0)
    (prev_install / "sentinel_103.txt").write_text("installed-103", encoding="utf-8")
    custom_sources_payload = '{"schema": 1, "sources": [{"id": "user-custom", "name": "Keep Me"}]}'
    (prev_install / "aggregation_sources.json").write_text(custom_sources_payload, encoding="utf-8")
    lnk_path = sim_desktop / "COZONE 最新版.lnk"
    _write_shortcut(lnk_path, prev_install / "COZONE.exe", prev_install)

    def _run_deliver(extra_args: list[str]) -> subprocess.CompletedProcess[str]:
        cmd = [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(REPO_ROOT / "deliver.ps1"),
            "-Version",
            ver,
            "-SourceRoot",
            str(out_root),
            "-DesktopDir",
            str(sim_desktop),
            "-InstallRoot",
            str(sim_programs),
            "-Python",
            sys.executable,
            *extra_args,
        ]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )

    # Negative 1: Missing/nonexistent GPL companion -> blocked, previous install untouched
    bad_comp = tmp_path / "missing-companion.zip"
    res_no_comp = _run_deliver(["-NativeSourceCompanion", str(bad_comp)])
    assert res_no_comp.returncode != 0
    assert "GPL source companion is missing" in (res_no_comp.stderr + res_no_comp.stdout)
    assert (prev_install / "sentinel_103.txt").is_file()
    assert not (sim_desktop / "COZONE 便携测试包" / f"v{ver}").exists()

    # Negative 2: Wrong GPL companion hash -> blocked
    fake_comp = tmp_path / release_gate.COMPANION_NAME
    fake_comp.write_bytes(b"not-the-real-gpl-companion")
    res_bad_comp = _run_deliver(["-NativeSourceCompanion", str(fake_comp)])
    assert res_bad_comp.returncode != 0
    assert "GPL source companion hash mismatch" in (res_bad_comp.stderr + res_bad_comp.stdout)
    assert (prev_install / "sentinel_103.txt").is_file()

    # Negative 3: Stale manifest in release/ -> blocked BEFORE touching desktop or install
    manifest_path = out_root / "release" / "SHA256SUMS-win64.txt"
    good_manifest = manifest_path.read_text(encoding="utf-8")
    manifest_path.write_text("0" * 64 + "  COZONE-win64-v1.0.1.zip\n", encoding="utf-8")
    res_stale = _run_deliver(["-NativeSourceCompanion", str(real_companion)])
    assert res_stale.returncode != 0
    assert "release manifest verification failed" in (res_stale.stderr + res_stale.stdout)
    assert (prev_install / "sentinel_103.txt").is_file()
    assert not (sim_desktop / "COZONE 便携测试包" / f"v{ver}").exists()
    manifest_path.write_text(good_manifest, encoding="utf-8")

    # Negative 4: Non-PE fake Setup EXE -> blocked BEFORE touching desktop or install
    good_setup_bytes = full_setup.read_bytes()
    full_setup.write_bytes(b"NOT-A-VALID-PE-INSTALLER" + b"\x00" * 64)
    res_bad_pe = _run_deliver(["-NativeSourceCompanion", str(real_companion)])
    assert res_bad_pe.returncode != 0
    assert "PE" in (res_bad_pe.stderr + res_bad_pe.stdout)
    assert (prev_install / "sentinel_103.txt").is_file()
    assert not (sim_desktop / "COZONE 便携测试包" / f"v{ver}").exists()
    full_setup.write_bytes(good_setup_bytes)

    # Negative 5: Broken candidate binary (fails --selfcheck) -> install_latest.ps1 preserves v1.0.3 + custom sources + shortcut!
    bad_out = tmp_path / "bad_out"
    bad_folder, bad_setup = _build_simulated_bundle(
        bad_out, version=ver, variant="full", exe_version=ver, exe_exit_code=1
    )
    inst_proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(REPO_ROOT / "tools" / "install_latest.ps1"),
            "-Installer",
            str(bad_setup),
            "-Version",
            ver,
            "-SourceFolder",
            str(bad_folder),
            "-ExpectedHash",
            release_gate.sha256_file(bad_setup),
            "-InstallRoot",
            str(sim_programs),
            "-DesktopDir",
            str(sim_desktop),
            "-NativeSourceCompanion",
            str(real_companion),
            "-IsolatedCopy",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    assert inst_proc.returncode != 0
    assert (prev_install / "sentinel_103.txt").read_text(encoding="utf-8") == "installed-103"
    assert (prev_install / "aggregation_sources.json").read_text(encoding="utf-8") == custom_sources_payload
    sc_rollback = release_gate.read_windows_shortcut(lnk_path)
    assert os.path.normcase(sc_rollback["target"]) == os.path.normcase(str(prev_install / "COZONE.exe"))

    # Positive: Full end-to-end simulated ZIP-free Setup EXE deliver.ps1!
    res_ok = _run_deliver(["-NativeSourceCompanion", str(real_companion)])
    assert res_ok.returncode == 0, f"deliver.ps1 failed:\nSTDOUT:\n{res_ok.stdout}\nSTDERR:\n{res_ok.stderr}"
    assert "delivery verified" in res_ok.stdout
    assert old_zip.read_bytes() == b"keep-old-103-release"

    pack_dir = sim_desktop / "COZONE 便携测试包" / f"v{ver}"
    assert (pack_dir / setup_name).is_file()
    assert release_gate.sha256_file(pack_dir / setup_name) == setup_sha
    assert list(pack_dir.rglob("*.zip")) == []
    receipt_path = pack_dir / "交付回执.json"
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["version"] == ver
    assert receipt["exe"] == setup_name
    assert receipt["sha256"] == setup_sha
    assert receipt["zip_files"] == []
    assert receipt["zero_zip_files"] is True
    assert not (prev_install / "sentinel_103.txt").exists()
    assert (prev_install / "aggregation_sources.json").read_text(encoding="utf-8") == custom_sources_payload

    # Verify shortcut target & workdir read-back
    sc_after = release_gate.read_windows_shortcut(lnk_path)
    assert os.path.normcase(sc_after["target"]) == os.path.normcase(str(prev_install / "COZONE.exe"))
    assert os.path.normcase(sc_after["workdir"]) == os.path.normcase(str(prev_install))
    assert sc_after["args"] == ""

    # Negative 6: Re-running deliver.ps1 when same-version desktop package dir already exists -> blocked!
    res_dup = _run_deliver(["-NativeSourceCompanion", str(real_companion)])
    assert res_dup.returncode != 0
    assert "Desktop test package directory already exists" in (res_dup.stderr + res_dup.stdout)
    assert (pack_dir / "交付回执.json").is_file()

    # Negative 7: Corrupting shortcut target or working directory -> verify_delivery_package blocks!
    wrong_target = tmp_path / "wrong" / "COZONE.exe"
    wrong_target.parent.mkdir(parents=True, exist_ok=True)
    wrong_target.write_bytes(release_gate._make_minimal_pe_bytes(b"WRONG"))
    _write_shortcut(lnk_path, wrong_target, prev_install)
    with pytest.raises(release_gate.ReleaseGateError, match="TargetPath 错误"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=out_root,
            pack_dir=pack_dir,
            install_root=sim_programs,
            desktop_dir=sim_desktop,
        )

    _write_shortcut(lnk_path, prev_install / "COZONE.exe", wrong_target.parent)
    with pytest.raises(release_gate.ReleaseGateError, match="WorkingDirectory 错误"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=out_root,
            pack_dir=pack_dir,
            install_root=sim_programs,
            desktop_dir=sim_desktop,
        )


def test_d02_version_docs_five_workspaces_history_preservation_and_zero_broken_links(tmp_path: Path) -> None:
    ver = cozone.__version__
    assert ver == "1.10.0"

    # 1. Repo README.md and docs/v1100-external-test.md checks
    repo_readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    release_gate.verify_readme_content(repo_readme, ver, check_history_preserved=True)

    ext_doc_path = release_gate.resolve_external_test_doc(REPO_ROOT, ver)
    assert ext_doc_path.name == "v1100-external-test.md"
    ext_text = ext_doc_path.read_text(encoding="utf-8")
    release_gate.verify_external_test_doc_content(ext_text, ver)
    assert release_gate.find_broken_markdown_links(REPO_ROOT, [REPO_ROOT / "README.md", ext_doc_path]) == []

    # 2. Bundle doc preparation checks (every packaged .md including historical notes has zero broken relative links)
    bundle = tmp_path / "COZONE"
    bundle.mkdir()
    info = release_gate.prepare_bundle_docs(REPO_ROOT, bundle, ver)
    assert info["version"] == ver
    assert info["external_test_doc"] == "v1100-external-test.md"
    assert int(info["markdown_files"]) >= 15
    assert release_gate.find_broken_markdown_links(bundle) == []

    # 3. Negative doc checks: dangling relative link, stale 4-workspace text, or broken history version
    (bundle / "docs" / "dangling-check.md").write_text(
        "# Test\nSee [missing](../not-shipped/secret.md) for details.\n",
        encoding="utf-8",
    )
    with pytest.raises(release_gate.ReleaseGateError, match="失效本地相对链接"):
        release_gate.verify_bundle_docs(bundle, ver)
    (bundle / "docs" / "dangling-check.md").unlink()

    bad_readme = repo_readme.replace("### 五大主工作台", "### 四大主工作台", 1)
    with pytest.raises(release_gate.ReleaseGateError, match="四大主工作台|五大主工作台"):
        release_gate.verify_readme_content(bad_readme, ver)

    wiped_history = repo_readme.replace("### v1.0.0", "### v1.0.4-replaced", 1)
    with pytest.raises(release_gate.ReleaseGateError, match="历史版本记录被破坏"):
        release_gate.verify_readme_content(wiped_history, ver)

    stale_ext = ext_text + "\n确认当前版本显示为 `1.0.0`\n"
    with pytest.raises(release_gate.ReleaseGateError, match="1.0.0"):
        release_gate.verify_external_test_doc_content(stale_ext, ver)

    retired_zip_readme = repo_readme.replace(f"COZONE-Setup-win64-v{ver}.exe", f"COZONE-win64-v{ver}.zip", 1)
    with pytest.raises(release_gate.ReleaseGateError, match="ZIP|Setup"):
        release_gate.verify_readme_content(retired_zip_readme, ver)

    retired_zip_ext = ext_text + f"\n旧包：COZONE-win64-v{ver}.zip\n"
    with pytest.raises(release_gate.ReleaseGateError, match="ZIP"):
        release_gate.verify_external_test_doc_content(retired_zip_ext, ver)

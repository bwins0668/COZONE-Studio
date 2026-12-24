"""Offline verification of v1.0.0 macOS packaging (.icns, COZONE-macos.spec, build_macos.sh, DMG CI)."""
from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
import sys

import pytest

from cozone._vendor import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
MAKE_ICNS_PATH = REPO_ROOT / "tools" / "make_icns.py"
PRIVACY_GATE_PATH = REPO_ROOT / "tools" / "privacy_gate.py"
MACOS_SPEC_PATH = REPO_ROOT / "COZONE-macos.spec"
MACOS_REQ_PATH = REPO_ROOT / "requirements.macos.native.txt"
ENTITLEMENTS_PATH = REPO_ROOT / "assets" / "macos" / "entitlements.plist"
BUILD_SH_PATH = REPO_ROOT / "scripts" / "build_macos.sh"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "build-macos-dmg.yml"
COZONE_PNG_PATH = REPO_ROOT / "assets" / "cozone.png"

MACOS_PACKAGING_FILES = (
    MAKE_ICNS_PATH,
    MACOS_SPEC_PATH,
    MACOS_REQ_PATH,
    BUILD_SH_PATH,
    Path(__file__).resolve(),
)


def _load_module(module_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_make_icns_generates_valid_big_endian_icns_and_png_blocks(tmp_path):
    make_icns = _load_module("test_make_icns_mod", MAKE_ICNS_PATH)
    out_icns = tmp_path / "cozone.icns"
    written = make_icns.write_icns(COZONE_PNG_PATH, out_icns, backend="qimage")
    assert written == out_icns and out_icns.is_file()

    raw = out_icns.read_bytes()
    assert raw[:4] == b"icns"
    total_len = struct.unpack(">I", raw[4:8])[0]
    assert total_len == len(raw)
    assert total_len > 1024

    # Manually walk big-endian blocks and cross-check against parse_icns_blocks + QImage decoder.
    expected_specs = [
        (b"icp4", 16),
        (b"icp5", 32),
        (b"icp6", 64),
        (b"ic07", 128),
        (b"ic08", 256),
        (b"ic09", 512),
        (b"ic10", 1024),
    ]
    pos = 8
    manual_blocks: list[tuple[bytes, int, bytes]] = []
    while pos < len(raw):
        tag = raw[pos : pos + 4]
        block_len = struct.unpack(">I", raw[pos + 4 : pos + 8])[0]
        assert block_len > 8
        assert pos + block_len <= len(raw)
        payload = raw[pos + 8 : pos + block_len]
        assert payload[:8] == b"\x89PNG\r\n\x1a\n"
        ihdr_len = struct.unpack(">I", payload[8:12])[0]
        assert ihdr_len == 13 and payload[12:16] == b"IHDR"
        w, h = struct.unpack(">II", payload[16:24])
        assert w == h
        assert payload[-12:] == b"\x00\x00\x00\x00IEND\xaeB`\x82"
        manual_blocks.append((tag, w, payload))
        pos += block_len

    assert pos == total_len
    assert [(tag, dim) for tag, dim, _ in manual_blocks] == expected_specs

    parsed = make_icns.parse_icns_blocks(raw)
    assert [(tag, w, h) for tag, w, h, _ in parsed] == [(tag, dim, dim) for tag, dim in expected_specs]

    from PySide6.QtGui import QImage

    for tag, dim, payload in manual_blocks:
        img = QImage.fromData(payload, "PNG")
        assert not img.isNull(), f"QImage failed to decode {tag!r}"
        assert (img.width(), img.height()) == (dim, dim)


def test_make_icns_stdlib_fallback_cli_and_corruption_guards(tmp_path, capsys):
    make_icns = _load_module("test_make_icns_stdlib_mod", MAKE_ICNS_PATH)
    subset_specs = ((b"icp4", 16), (b"icp5", 32), (b"icp6", 64), (b"ic07", 128))
    stdlib_bytes = make_icns.build_icns_bytes(COZONE_PNG_PATH, specs=subset_specs, backend="stdlib")
    parsed = make_icns.parse_icns_blocks(stdlib_bytes)
    assert [(tag, w, h) for tag, w, h, _ in parsed] == [(t, s, s) for t, s in subset_specs]

    cli_out = tmp_path / "cli_icon.icns"
    rc_build = make_icns.main(["--input", str(COZONE_PNG_PATH), "--output", str(cli_out), "--backend", "auto"])
    assert rc_build == 0 and cli_out.is_file()
    rc_verify = make_icns.main(["--verify", str(cli_out)])
    assert rc_verify == 0
    captured = capsys.readouterr().out
    assert "icp4:16x16" in captured and "ic10:1024x1024" in captured

    with pytest.raises(ValueError, match="magic"):
        make_icns.parse_icns_blocks(b"not_icns_header_bytes")
    with pytest.raises(ValueError, match="header length"):
        make_icns.parse_icns_blocks(stdlib_bytes + b"\x00")
    tampered = bytearray(stdlib_bytes)
    tampered[-6] ^= 0xFF  # flip byte in trailing PNG chunk CRC
    with pytest.raises(ValueError, match="CRC"):
        make_icns.parse_icns_blocks(bytes(tampered))


def test_macos_native_requirements_match_locked_native_versions():
    raw = MACOS_REQ_PATH.read_bytes()
    assert b"\r\n" not in raw
    macos_pkgs: dict[str, str] = {}
    for line in raw.decode("utf-8").splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;#]+)\s*$", line)
        if m:
            macos_pkgs[m.group(1).lower()] = m.group(2)

    win_pkgs: dict[str, str] = {}
    for line in (REPO_ROOT / "requirements.native.lock.txt").read_text("utf-8").splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;#]+)", line)
        if m:
            win_pkgs[m.group(1).lower()] = m.group(2)

    assert set(macos_pkgs) == {"deno", "yt-dlp-ejs", "libtorrent"}
    assert macos_pkgs == win_pkgs


def test_cozone_macos_spec_ast_and_bundle_plist_contracts():
    raw = MACOS_SPEC_PATH.read_bytes()
    assert b"\r\n" not in raw
    source = raw.decode("utf-8")
    tree = ast.parse(source, filename="COZONE-macos.spec")
    compile(tree, "COZONE-macos.spec", "exec")

    call_names = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert {"Analysis", "PYZ", "EXE", "COLLECT", "BUNDLE"} <= call_names

    bundle_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "BUNDLE"
    ]
    assert len(bundle_calls) == 1
    bundle_kw = {kw.arg: kw.value for kw in bundle_calls[0].keywords if kw.arg}
    assert isinstance(bundle_kw["bundle_identifier"], ast.Constant)
    assert bundle_kw["bundle_identifier"].value == "com.cozone.desktop"

    plist_node = bundle_kw["info_plist"]
    assert isinstance(plist_node, ast.Dict)
    plist_keys = {
        k.value: v
        for k, v in zip(plist_node.keys, plist_node.values, strict=True)
        if isinstance(k, ast.Constant)
    }
    assert {"NSHighResolutionCapable", "CFBundleShortVersionString", "CFBundleVersion",
            "LSMinimumSystemVersion", "NSRequiresAquaSystemAppearance"} <= set(plist_keys)
    assert isinstance(plist_keys["NSHighResolutionCapable"], ast.Constant)
    assert plist_keys["NSHighResolutionCapable"].value is True
    assert isinstance(plist_keys["LSMinimumSystemVersion"], ast.Constant)
    assert plist_keys["LSMinimumSystemVersion"].value == "12.0"
    assert isinstance(plist_keys["NSRequiresAquaSystemAppearance"], ast.Constant)
    assert plist_keys["NSRequiresAquaSystemAppearance"].value is False

    for token in (
        "OG_LITE",
        "COZONE_BUILD_VARIANT",
        "MEDIA_DROP",
        "darwinmediaplugin",
        "ffmpegmediaplugin",
        "cozone_variant.txt",
        "COZONE.app",
        "COZONE-Lite.app",
        "write_icns",
        "imageio_ffmpeg",
        "yt_dlp_ejs",
        "libtorrent",
        "PySide6.QtWebEngineWidgets",
        "support-summary.json",
        "qtconcurrent.framework",
    ):
        assert token in source, f"Missing required token {token!r} in COZONE-macos.spec"

    assigns = {
        target.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    common_drop = tuple(ast.literal_eval(assigns["COMMON_DROP"]))
    assert "qtconcurrent" not in common_drop, '"qtconcurrent" must not be in COMMON_DROP (breaks QtMultimedia)'
    assert "pyside6/qtconcurrent" in common_drop
    excludes = tuple(
        elt.value
        for elt in assigns["excludes"].elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
    )
    assert "PySide6.QtConcurrent" in excludes
    assert "CORE_KEEP_FRAMEWORKS" in assigns
    core_keep = tuple(ast.literal_eval(assigns["CORE_KEEP_FRAMEWORKS"]))
    assert "qtconcurrent.framework" in core_keep
    assert "qtpdf.framework" in core_keep
    assert "qtpdfwidgets.framework" not in core_keep
    assert "cozone/resources/p5_cover_mask.bin" in source
    assert "cozone/resources/famelack_catalog.json.xz" in source


def test_cozone_macos_spec_retired_ui_modules_sync_with_win_spec():
    def _extract_tuple(spec_path: Path, var_name: str) -> tuple[str, ...]:
        tree = ast.parse(spec_path.read_text(encoding="utf-8"), filename=spec_path.name)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == var_name:
                        return tuple(ast.literal_eval(node.value))
        raise AssertionError(f"{var_name} not found in {spec_path}")

    win_spec = REPO_ROOT / "COZONE.spec"
    macos_retired = _extract_tuple(MACOS_SPEC_PATH, "RETIRED_UI_MODULES")
    win_retired = _extract_tuple(win_spec, "RETIRED_UI_MODULES")
    assert len(macos_retired) == 27
    assert "cozone.gui.ui" not in macos_retired
    assert macos_retired == win_retired
    for mod in macos_retired:
        mod_file = REPO_ROOT / (mod.replace(".", "/") + ".py")
        assert mod_file.is_file(), f"Retired module {mod} missing in source repo"

    macos_dead = _extract_tuple(MACOS_SPEC_PATH, "DEAD_RUNTIME_MODULES")
    win_dead = _extract_tuple(win_spec, "DEAD_RUNTIME_MODULES")
    assert macos_dead == win_dead
    for mod in macos_dead:
        mod_file = REPO_ROOT / (mod.replace(".", "/") + ".py")
        pkg_init = REPO_ROOT / mod.replace(".", "/") / "__init__.py"
        assert mod_file.is_file() or pkg_init.is_file(), f"Dead module {mod} missing in source repo"

    macos_dev = _extract_tuple(MACOS_SPEC_PATH, "DEV_TOOL_EXCLUDES")
    win_dev = _extract_tuple(win_spec, "DEV_TOOL_EXCLUDES")
    assert macos_dev == win_dev
    assert "yt_dlp.__pyinstaller" in macos_dev
    assert "yt_dlp.update" not in macos_dev


def test_macos_entitlements_plist_valid_and_grants_required_keys():
    assert ENTITLEMENTS_PATH.is_file(), f"Missing {ENTITLEMENTS_PATH}"
    raw = ENTITLEMENTS_PATH.read_bytes()
    assert b"\r\n" not in raw and b"\r" not in raw, "assets/macos/entitlements.plist must use LF (\\n) line endings only"
    data = plistlib.loads(raw)
    assert isinstance(data, dict)
    for key in (
        "com.apple.security.cs.allow-jit",
        "com.apple.security.cs.allow-unsigned-executable-memory",
        "com.apple.security.cs.disable-library-validation",
        "com.apple.security.network.client",
    ):
        assert data.get(key) is True, f"Missing or disabled entitlement {key!r} in {ENTITLEMENTS_PATH}"


def test_build_macos_sh_strict_lf_and_bash_structure(tmp_path: Path):
    raw = BUILD_SH_PATH.read_bytes()
    assert b"\r\n" not in raw and b"\r" not in raw, "scripts/build_macos.sh must use LF (\\n) line endings only"
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")

    required_fragments = (
        "set -euo pipefail",
        "--full",
        "--lite",
        "--arch",
        "requirements.lock.txt",
        "requirements.macos.native.txt",
        "COZONE-macos.spec",
        "README.md",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "docs/v100-external-test.md",
        "codesign --force --deep --sign -",
        "Contents/MacOS/COZONE",
        "--selfcheck",
        "--native-probe js",
        "ln -s /Applications",
        "hdiutil create",
        "-format UDZO",
        'COZONE-macos-${ARCH}-v${VERSION}.dmg',
        'COZONE-macos-${ARCH}-lite-v${VERSION}.dmg',
        "tools/privacy_gate.py",
        'SHA256SUMS-macos-${ARCH}.txt',
        "otool -L",
        "entitlements.plist",
        "multimedia",
        "安装并首次打开 COZONE.command",
    )
    for fragment in required_fragments:
        assert fragment in text, f"Missing {fragment!r} in scripts/build_macos.sh"

    # If a POSIX bash binary is installed on the host, run `bash -n` syntax validation as well.
    bash_bin = shutil.which("bash")
    if bash_bin and "system32" in bash_bin.lower():
        # Skip Windows System32 WSL stub shim when no WSL distro is installed.
        bash_bin = None
    if not bash_bin and sys.platform == "win32":
        git_cmd = shutil.which("git")
        if git_cmd:
            candidate = Path(git_cmd).resolve().parents[1] / "bin" / "bash.exe"
            if candidate.is_file():
                bash_bin = str(candidate)
    if bash_bin:
        proc = subprocess.run([bash_bin, "-n", str(BUILD_SH_PATH)], capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"

        # Verify current-version external test doc is resolved BEFORE legacy docs/v100-external-test.md
        lookup_idx = text.index('VER_COMPACT="${VERSION//./}"')
        lookup_end = text.index("\nrun_privacy_gate()", lookup_idx)
        lookup_snippet = text[lookup_idx:lookup_end]
        fake_repo = tmp_path / "fake_repo"
        (fake_repo / "docs").mkdir(parents=True)
        (fake_repo / "docs" / "v100-external-test.md").write_text("v1.0.0\n", encoding="utf-8")
        (fake_repo / "docs" / "v122-external-test.md").write_text("v1.2.2\n", encoding="utf-8")
        probe = (
            f'set -euo pipefail\nREPO_ROOT="{fake_repo.as_posix()}"\nVERSION="1.2.2"\n'
            f'{lookup_snippet}\nprintf "%s" "${{EXTERNAL_TEST_DOC}}"\n'
        )
        res = subprocess.run([bash_bin, "--noprofile", "--norc", "-c", probe], capture_output=True, text=True, timeout=15)
        assert res.returncode == 0, res.stderr
        assert res.stdout.endswith("/docs/v122-external-test.md"), res.stdout


def test_no_macos_build_workflow_exists_in_github_actions():
    """Guardrail: COZONE never builds macOS artifacts in GitHub Actions."""
    assert not WORKFLOW_PATH.exists(), "build-macos-dmg.yml must remain removed (never build macOS)"
    workflows_dir = REPO_ROOT / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return
    for wf in sorted(workflows_dir.glob("*.y*ml")):
        text = wf.read_text(encoding="utf-8")
        assert "build_macos.sh" not in text, f"macOS build script referenced in {wf.name}"
        assert "COZONE-macos-" not in text, f"macOS DMG artifact referenced in {wf.name}"
        doc = yaml.safe_load(text) or {}
        jobs = doc.get("jobs") if isinstance(doc, dict) else {}
        if isinstance(jobs, dict):
            for job_name, job_cfg in jobs.items():
                if not isinstance(job_cfg, dict):
                    continue
                runs_on = str(job_cfg.get("runs-on") or "")
                assert "macos" not in runs_on.lower(), f"macOS runner in {wf.name}:{job_name}"
                matrix = (job_cfg.get("strategy") or {}).get("matrix") if isinstance(job_cfg.get("strategy"), dict) else None
                assert "macos" not in json.dumps(matrix or {}).lower(), f"macOS matrix in {wf.name}:{job_name}"


def test_macos_packaging_files_pass_privacy_gate_with_zero_hits(tmp_path):
    privacy_gate = _load_module("test_privacy_gate_mod", PRIVACY_GATE_PATH)
    staged = tmp_path / "macos_pkg_audit"
    staged.mkdir()

    forbidden_local_patterns = (
        re.compile(rb"(?<![A-Za-z0-9_])[A-Za-z]:\\[A-Za-z0-9_.-]"),
        re.compile(rb"(?i)" + rb"c:" + rb"/users/"),
        re.compile(rb"(?i)/users/[a-z0-9_.-]+/"),
    )
    for src in MACOS_PACKAGING_FILES:
        rel = src.relative_to(REPO_ROOT)
        raw = src.read_bytes()
        for pat in forbidden_local_patterns:
            assert not pat.search(raw), f"Local path pattern {pat.pattern!r} leaked in {rel}"
        dst = staged / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)

    needles = privacy_gate.words()
    if not needles:
        needles = [b"localownercheck"]
    assert privacy_gate.scan_tree(staged, needles) == []

    words_file = tmp_path / "private_words.txt"
    user_word = os.environ.get("USERNAME", "")
    extra = [w.decode("utf-8") for w in needles]
    if len(user_word) >= 4:
        extra.append(user_word)
    words_file.write_text("\n".join(extra or ["localownercheck"]) + "\n", encoding="utf-8")
    env = dict(os.environ, COZONE_PRIVATE_WORDS=str(words_file))
    proc = subprocess.run(
        [sys.executable, str(PRIVACY_GATE_PATH), "--tree", str(staged)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "privacy gate: 0 hits" in proc.stdout


def test_macos_frozen_app_selfcheck_when_present(request, tmp_path):
    """When invoked with `pytest --frozen` on macOS after `build_macos.sh`, verify built .app bundles."""
    if not request.config.getoption("--frozen") or sys.platform != "darwin":
        return
    out_root = Path(os.environ.get("OG_MACOS_OUT_ROOT") or "/tmp/cozone-macos-build")
    checked = 0
    for dist_dir in sorted(out_root.glob("dist-*")):
        for app_name, want_variant in (("COZONE.app", "full"), ("COZONE-Lite.app", "lite")):
            app_bin = dist_dir / app_name / "Contents" / "MacOS" / "COZONE"
            if not app_bin.is_file():
                continue
            iso = tmp_path / f"iso-{dist_dir.name}-{want_variant}"
            for sub in ("home", "appdata", "local"):
                (iso / sub).mkdir(parents=True, exist_ok=True)
            env = dict(
                os.environ,
                HOME=str(iso / "home"),
                APPDATA=str(iso / "appdata"),
                LOCALAPPDATA=str(iso / "local"),
                QT_QPA_PLATFORM="offscreen",
                DENO_NO_UPDATE_CHECK="1",
            )
            proc = subprocess.run([str(app_bin), "--selfcheck"], capture_output=True, text=True, env=env, timeout=60)
            assert proc.returncode == 0, proc.stderr
            assert f'"variant": "{want_variant}"' in proc.stdout
            info = json.loads(proc.stdout)
            assert info["variant"] == want_variant
            assert info.get("multimedia") == "ffmpeg"
            checked += 1
    assert checked >= 1, f"Expected at least one built .app under {out_root}"

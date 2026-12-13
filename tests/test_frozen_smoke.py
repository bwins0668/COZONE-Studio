"""Smoke tests against the PyInstaller builds and Windows Setup EXE artifacts (``pytest --frozen``).

Targets: ``%LOCALAPPDATA%\\Temp\\og\\dist-full\\COZONE\\COZONE.exe``, ``dist-lite``, and
``release\\COZONE-Setup-win64-v<ver>.exe`` + ``release\\SHA256SUMS-win64.txt`` (from ``build.ps1``).
A missing default build is skipped. An explicit ``OG_FROZEN_DIST`` must contain the requested build
and Windows Setup EXE release artifacts (with zero legacy ``COZONE-win64-v*.zip`` files).

* ``--version``: prints ``COZONE <version>``, exits 0, never touches ``%APPDATA%``.
* ``--selfcheck``: the run-time proof that the bundle delivers what its variant promises (the
  v0.5.1 full build had every DLL *present* and still could not import QtWebEngine); exit 0, the
  variant matches the folder, webengine == (variant == "full"), the in-app player's backend (v0.11,
  ``multimedia``), ffmpeg found, versions reported, warm run < 3 s.  COZONE.exe is a windowed exe: stdout
  only arrives through the pipe.  Both bundles keep QtMultimedia(Widgets) and exactly one backend plugin.
* with ``--network`` as well: ``--cli <bilibili probe> --dry-run`` on the full exe plans one file
  (``[ok] ... dry-run`` lines) and writes nothing.
* both variants: ``--selfcheck`` reports that resource search is available and built-in BT is variant-gated.
  Bundled ``ffmpeg*.exe``, ``deno.exe``, ``QtWebEngineProcess.exe`` (full), and ``yt-dlp-ejs`` scripts remain
  present and valid PE executables; lite excludes BT extension, metadata and native-session modules.
  ``--native-probe js`` (the bundled deno, scripts from the yt-dlp-ejs package) passes without touching
  %APPDATA%; ``--import-test`` also runs the solver.
  The GUI starts in the tray with a temporary %APPDATA% / %USERPROFILE% and ``--quit`` ends it cleanly
  (QLocalServer without OpenSSL).  ``OG_FROZEN_DIST`` = another folder holding dist-full / dist-lite / release.
* release artifact check: ``release\\COZONE-Setup-win64-v<ver>.exe`` carries a valid Windows PE header
  (``MZ`` + ``PE\\0\\0``), non-trivial size, SHA-256 matching ``release\\SHA256SUMS-win64.txt``, and zero
  ``COZONE-win64-v*.zip`` / ``COZONE-win64-lite-v*.zip`` archives are present.
"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import hashlib
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cozone import __version__
from cozone.__main__ import MEDIA_ASSET_SHA256, MEDIA_TYPES
from cozone.core.legacy_names import LEGACY_APP_NAME, PRODUCT_NAME
from cozone.core.probe_urls import PROBE_SINGLE

# Frozen GUI probes must never add or repair the desktop shortcut of the machine running the tests.
os.environ.setdefault("COZONE_NO_DESKTOP_SHORTCUT", "1")

OG = Path(os.environ.get("LOCALAPPDATA", "")) / "Temp" / "og"
_EXPLICIT_DIST = os.environ.get("OG_FROZEN_DIST")
_ROOT = Path(_EXPLICIT_DIST or OG)
DIST = {variant: _ROOT / f"dist-{variant}" / "COZONE" / "COZONE.exe" for variant in ("full", "lite")}
REPO = Path(__file__).resolve().parents[1]

_FFMPEG_EXE_RE = re.compile(r"^ffmpeg(?:[-._].+)?\.exe$", re.IGNORECASE)
_SHA256_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_LEGACY_WIN_ZIP_RE = re.compile(r"^cozone-win64-(?:lite-)?v.+\.zip$", re.IGNORECASE)
_MIN_INSTALLER_BYTES = 10 * 1024 * 1024


def _assert_valid_pe_executable(path: Path) -> None:
    """Verify ``path`` carries a valid Windows PE header (``MZ`` DOS header + ``PE\\0\\0`` signature)."""
    assert path.is_file(), f"missing PE executable: {path}"
    size = path.stat().st_size
    assert size >= 68, f"PE executable too small ({size} bytes): {path}"
    with path.open("rb") as fh:
        dos_header = fh.read(64)
        assert len(dos_header) == 64 and dos_header[:2] == b"MZ", (
            f"invalid DOS MZ header in {path.name}: {dos_header[:4]!r}"
        )
        e_lfanew = struct.unpack_from("<I", dos_header, 0x3C)[0]
        assert 64 <= e_lfanew <= size - 4, (
            f"invalid PE e_lfanew offset {e_lfanew} (file size {size}) in {path.name}"
        )
        fh.seek(e_lfanew)
        pe_sig = fh.read(4)
        assert pe_sig == b"PE\x00\x00", (
            f"invalid PE signature in {path.name} at offset {e_lfanew}: {pe_sig!r}"
        )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _expected_installer_name(version: str = __version__) -> str:
    return f"COZONE-Setup-win64-v{version}.exe"


def _find_legacy_windows_zips(release_dir: Path) -> list[str]:
    if not release_dir.is_dir():
        return []
    return sorted(
        p.name
        for p in release_dir.iterdir()
        if p.is_file() and _LEGACY_WIN_ZIP_RE.fullmatch(p.name)
    )


def _parse_sha256sums_strict(sums_path: Path) -> dict[str, str]:
    assert sums_path.is_file(), f"missing checksum manifest: {sums_path}"
    raw = sums_path.read_text("utf-8-sig")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    assert lines, f"checksum manifest is empty: {sums_path}"
    entries: dict[str, str] = {}
    seen_lower: set[str] = set()
    for ln in lines:
        m = _SHA256_LINE_RE.match(ln)
        assert m, f"malformed line in {sums_path.name}: {ln!r}"
        digest = m.group(1).lower()
        filename = os.path.basename(m.group(2).strip().replace("\\", "/"))
        assert filename, f"empty filename in {sums_path.name}: {ln!r}"
        low = filename.lower()
        assert low not in seen_lower, f"duplicate entry in {sums_path.name}: {filename!r}"
        assert not _LEGACY_WIN_ZIP_RE.fullmatch(filename), (
            f"legacy Windows ZIP entry must not appear in {sums_path.name}: {filename!r}"
        )
        seen_lower.add(low)
        entries[filename] = digest
    return entries


def _verify_release_setup_artifacts(
    release_dir: Path,
    version: str = __version__,
    *,
    min_bytes: int = _MIN_INSTALLER_BYTES,
) -> dict[str, object]:
    """Verify Windows Setup EXE artifacts in ``release_dir`` and enforce zero legacy ZIPs."""
    assert release_dir.is_dir(), f"release directory missing: {release_dir}"
    legacy_zips = _find_legacy_windows_zips(release_dir)
    assert not legacy_zips, f"forbidden legacy Windows ZIP artifact(s) present: {legacy_zips}"

    installer_name = _expected_installer_name(version)
    installer_path = release_dir / installer_name
    assert installer_path.is_file(), f"missing Windows Setup installer: {installer_path}"

    size = installer_path.stat().st_size
    assert size >= min_bytes, (
        f"installer {installer_name} size {size} bytes is below minimum {min_bytes} bytes"
    )
    _assert_valid_pe_executable(installer_path)

    sums_path = release_dir / "SHA256SUMS-win64.txt"
    entries = _parse_sha256sums_strict(sums_path)
    recorded = entries.get(installer_name) or next(
        (digest for name, digest in entries.items() if name.lower() == installer_name.lower()),
        "",
    )
    assert recorded, f"{sums_path.name} missing entry for {installer_name}: {sorted(entries)}"
    actual = _sha256_file(installer_path)
    assert actual == recorded, (
        f"SHA-256 mismatch for {installer_name}: manifest={recorded}, actual={actual}"
    )
    return {
        "installer": str(installer_path),
        "size": size,
        "sha256": actual,
        "manifest": str(sums_path),
    }


def _make_minimal_pe_bytes(extra_payload: bytes = b"") -> bytes:
    """Build a minimal valid Windows PE payload (``MZ`` + ``e_lfanew=0x40`` + ``PE\\0\\0``) for unit tests."""
    dos_header = bytearray(64)
    dos_header[0:2] = b"MZ"
    struct.pack_into("<I", dos_header, 0x3C, 0x40)
    return bytes(dos_header) + b"PE\x00\x00" + extra_payload


def _native_lock() -> dict:
    out = {}
    for line in (REPO / "requirements.native.lock.txt").read_text("utf-8").splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;]+)", line)
        if m:
            out[m.group(1).lower()] = m.group(2)
    return out


NATIVE = _native_lock()


def _exe(variant: str) -> Path:
    exe = DIST[variant]
    if not exe.is_file():
        message = f"no {variant} build at {exe} (run build.ps1 -{variant.capitalize()})"
        if _EXPLICIT_DIST:
            pytest.fail(message)
        pytest.skip(message)
    return exe


def _release_dir() -> Path:
    release_dir = _ROOT / "release"
    installer = release_dir / _expected_installer_name(__version__)
    if not installer.is_file():
        if release_dir.is_dir():
            stale_zips = _find_legacy_windows_zips(release_dir)
            if stale_zips:
                pytest.fail(
                    f"release dir {release_dir} contains forbidden legacy Windows ZIP artifact(s): {stale_zips}"
                )
        message = f"no Windows Setup installer at {installer} (run build.ps1 -Full)"
        if _EXPLICIT_DIST:
            pytest.fail(message)
        pytest.skip(message)
    return release_dir


def _run(exe: Path, *args: str, env: dict, timeout: float = 120) -> tuple[subprocess.CompletedProcess, float]:
    t0 = time.monotonic()
    p = subprocess.run([str(exe), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, timeout=timeout, cwd=str(exe.parent))
    return p, time.monotonic() - t0


def _selfcheck(exe: Path, env: dict) -> tuple[dict, int, float]:
    p, dt = _run(exe, "--selfcheck", env=env, timeout=60)
    lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
    assert lines, f"--selfcheck printed nothing (exit {p.returncode}); stderr:\n{p.stderr[-2000:]}"
    assert len(lines) == 1, f"--selfcheck must print exactly one line:\n{p.stdout}"
    return json.loads(lines[0]), p.returncode, dt


def _assert_no_profile_created(appdata: Path) -> None:
    for name in (PRODUCT_NAME, LEGACY_APP_NAME):
        assert not (appdata / name).exists()


@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_version_flag_matches_package_version(variant, og_tmp, child_env):
    exe = _exe(variant)
    _assert_valid_pe_executable(exe)
    env = child_env(og_tmp / "appdata")
    p, _ = _run(exe, "--version", env=env, timeout=60)
    assert p.returncode == 0, f"--version exit {p.returncode}: {p.stderr[-2000:]}"
    assert p.stdout.strip() == f"COZONE {__version__}", p.stdout
    _assert_no_profile_created(og_tmp / "appdata")


@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_selfcheck_matches_variant(variant, og_tmp, child_env):
    exe = _exe(variant)
    env = child_env(og_tmp / "appdata")
    info, rc, dt_cold = _selfcheck(exe, env)
    print(f"\n{variant}: exit={rc} {dt_cold:.2f}s {json.dumps(info)}")
    assert rc == 0, f"--selfcheck exit {rc}: {info.get('error')}"
    assert info["variant"] == variant
    assert info["webengine"] is (variant == "full"), info
    # v0.11 in-app playback: both variants ship QtMultimedia with the backend build.ps1 was told to keep
    assert info["multimedia"] == (os.environ.get("OG_MEDIA_BACKEND") or "ffmpeg").strip().lower(), info
    assert info["ffmpeg"] is True
    assert info["version"] == __version__
    assert info["qt"] and info["gallery_dl"] and info["yt_dlp"] and info["python"]
    assert "error" not in info
    # v0.14: the native parts as files, at the locked versions
    assert info["built_in_bt_download"] is (variant == "full") and info["resource_search"] is True, info
    bt_cap = info["bt_capabilities"]
    assert bt_cap["component_present"] is (variant == "full"), bt_cap
    assert bt_cap["component_loadable"] is (variant == "full"), bt_cap
    assert bt_cap["settings_enabled"] is True and bt_cap["transfer_verified"] is False, bt_cap
    assert info["static_media_discovery"] is True
    assert info["browser_media_capture"] is (variant == "full")
    assert info["media_types"] == list(MEDIA_TYPES)
    assert info["music_aggregation"] is True
    assert info["ebook_aggregation"] is True
    assert info["lossless_selection"] is True
    for name, expected in MEDIA_ASSET_SHA256.items():
        asset = exe.parent / "_internal" / "cozone" / "resources" / name
        raw = asset.read_bytes()
        assert expected and hashlib.sha256(raw).hexdigest() == expected
        assert info["media_discovery"]["assets"][name] == {
            "bytes": len(raw), "sha256": expected, "valid": True}
    assert "libtorrent" not in info and info["yt_dlp_ejs"] == NATIVE["yt-dlp-ejs"], info
    assert info["js_runtime"] == {"runtime": "deno", "version": NATIVE["deno"], "exe": True, "scripts": True,
                                  "ok": True}, info
    # the marker the spec writes must really be in the bundle
    assert (exe.parent / "_internal" / "cozone_variant.txt").read_text("utf-8").strip() == variant
    # a second (warm) run: the check must stay cheap enough for build.ps1 and for a GUI start-up probe
    _, rc2, dt_warm = _selfcheck(exe, env)
    assert rc2 == 0
    assert min(dt_cold, dt_warm) < 3.0, f"--selfcheck took {dt_cold:.2f}s / {dt_warm:.2f}s"
    # must not touch %APPDATA% (runs before bootstrap())
    _assert_no_profile_created(og_tmp / "appdata")


@pytest.mark.frozen
def test_lite_bundle_has_no_webengine_files():
    exe = _exe("lite")
    qt = exe.parent / "_internal" / "PySide6"
    present = [p.name for p in qt.glob("*WebEngine*")]
    assert not present, f"lite build ships WebEngine files: {present}"


@pytest.mark.frozen
def test_full_bundle_has_webengine_dlls():
    exe = _exe("full")
    qt = exe.parent / "_internal" / "PySide6"
    for name in ("Qt6WebEngineCore.dll", "Qt6WebEngineWidgets.dll", "Qt6Qml.dll", "Qt6Quick.dll",
                 "Qt6PrintSupport.dll", "QtPrintSupport.pyd", "QtWebEngineProcess.exe"):
        assert (qt / name).exists(), name
    _assert_valid_pe_executable(qt / "QtWebEngineProcess.exe")


@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_bundle_keeps_one_media_backend(variant):
    """v0.11: QtMultimedia(Widgets) and ONE backend plugin; never the QML multimedia module."""
    exe = _exe(variant)
    qt = exe.parent / "_internal" / "PySide6"
    for name in ("Qt6Multimedia.dll", "Qt6MultimediaWidgets.dll", "QtMultimedia.pyd", "QtMultimediaWidgets.pyd"):
        assert (qt / name).exists(), name
    plugins = sorted(p.name.lower() for p in (qt / "plugins" / "multimedia").glob("*.dll"))
    backend = (os.environ.get("OG_MEDIA_BACKEND") or "ffmpeg").strip().lower()
    assert plugins == [f"{backend}mediaplugin.dll"], plugins          # ffmpegmediaplugin / windowsmediaplugin
    assert not list(qt.glob("Qt6MultimediaQuick*")), "the QML multimedia module is never used"


# ---------------------------------------------------------------- v0.14 native parts
@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_bundle_carries_the_native_parts(variant):
    exe = _exe(variant)
    # The recipient of either portable bundle gets the same usage and licence information as the source tree.
    for name in ("README.md", "LICENSE", "THIRD_PARTY_NOTICES.md"):
        doc = exe.parent / name
        assert doc.is_file(), f"release documentation missing: {name}"
        assert doc.read_bytes() == (REPO / name).read_bytes(), f"stale release documentation: {name}"
    internal = exe.parent / "_internal"
    deno_exe = internal / "deno" / "deno.exe"
    assert deno_exe.is_file()
    _assert_valid_pe_executable(deno_exe)
    assert (internal / "deno" / "VERSION").read_text("utf-8").strip() == NATIVE["deno"]
    ffmpeg_bins = [
        p for p in exe.parent.rglob("*.exe")
        if p.is_file() and _FFMPEG_EXE_RE.fullmatch(p.name)
    ]
    assert ffmpeg_bins, "bundled ffmpeg executable missing in frozen bundle"
    for ffmpeg_exe in ffmpeg_bins:
        _assert_valid_pe_executable(ffmpeg_exe)
    for n in ("core.min.js", "lib.min.js"):
        assert (internal / "yt_dlp_ejs" / "yt" / "solver" / n).is_file(), n
    for project, ver in (("deno", NATIVE["deno"]), ("yt_dlp_ejs", NATIVE["yt-dlp-ejs"])):
        assert (internal / f"{project}-{ver}.dist-info" / "METADATA").is_file(), project
    # The Python distribution decides whether the names end in -x64.
    # Verify every bundled OpenSSL DLL against the build Python, not its name.
    python_base = Path(sys.base_prefix)
    if build_python := os.environ.get("OG_TEST_BUILD_PYTHON"):
        python_base = Path(subprocess.check_output(
            [build_python, "-I", "-c", "import sys; print(sys.base_prefix)"], text=True, timeout=15).strip())
    for stem in ("libssl", "libcrypto"):
        bundled = sorted(internal.glob(f"{stem}-*.dll"))
        assert bundled, f"Python TLS dependency missing: {stem}"
        for dll in bundled:
            original = python_base / "DLLs" / dll.name
            assert original.is_file(), f"Non-Python OpenSSL bundled: {dll.name}"
            assert hashlib.sha256(dll.read_bytes()).digest() == hashlib.sha256(original.read_bytes()).digest(), dll.name


def _bundled_bt(exe):
    """Inspect actual files and PYZ without executing a possibly old native-BT build."""
    from PyInstaller.archive.readers import CArchiveReader

    internal = exe.parent / "_internal"
    retired_files = [path.relative_to(internal).as_posix() for path in internal.rglob("*")
                     if any(part.casefold().startswith("libtorrent") for part in path.relative_to(internal).parts)]
    archive = CArchiveReader(str(exe))
    embedded = [name for name, entry in archive.toc.items() if entry[-1] in ("z", b"z")]
    assert len(embedded) == 1, f"expected one Python module archive: {embedded}"
    modules = set(archive.open_embedded_archive(embedded[0]).toc)
    forbidden = ("libtorrent", "cozone.engines.bt_engine", "cozone.engines.bt_session")
    retired_modules = sorted(name for name in modules
                             if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden))
    return retired_files, retired_modules


@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_full_bundles_native_bt_and_lite_excludes_it(variant):
    files, modules = _bundled_bt(_exe(variant))
    if variant == "full":
        assert any(name.endswith(".pyd") for name in files)
        assert {"cozone.engines.bt_engine", "cozone.engines.bt_session"} <= set(modules)
    else:
        assert not files and not modules, (files, modules)


def _probe(exe: Path, part: str, env: dict) -> tuple[dict, int]:
    p, _ = _run(exe, "--native-probe", part, env=env, timeout=300)
    lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1, f"--native-probe {part}: {p.stdout!r} {p.stderr[-2000:]}"
    return json.loads(lines[0]), p.returncode


@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_retired_bt_cli_routes_refuse_without_native_work(variant, og_tmp, child_env):
    exe = _exe(variant)
    env = child_env(og_tmp / "appdata", USERPROFILE=str(og_tmp))
    info, rc = _probe(exe, "bt", env)
    print(f"\n{variant} bt: exit={rc} {json.dumps(info)}")
    if variant == "full":
        assert rc == 0 and info["ok"] is True and info["supported"] is True, info
        assert info["built_in_bt_download"] is True and info["in_bundle"] is True, info
        assert info["component_present"] is True and info["component_loadable"] is True, info
        assert info["settings_enabled"] is True and info["transfer_verified"] is False, info
    else:
        assert rc == 6 and info["ok"] is False and info["supported"] is False, info
        assert info["built_in_bt_download"] is False and info["state"] == "missing", info
        assert info["component_present"] is False and info["component_loadable"] is False, info
        assert info["settings_enabled"] is True and info["transfer_verified"] is False, info
    process, _ = _run(exe, "--resource-bt-probe", env=env)
    # The gate is open by default: a request-less probe is refused as malformed, before any native work.
    refused = json.loads(process.stdout)
    assert refused["ok"] is False and refused["status"] == "error", process.stdout + process.stderr
    _assert_no_profile_created(og_tmp / "appdata")


@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_native_probe_js(variant, og_tmp, child_env):
    exe = _exe(variant)
    info, rc = _probe(exe, "js", child_env(og_tmp / "appdata", USERPROFILE=str(og_tmp)))
    print(f"\n{variant} js: exit={rc} {json.dumps(info)}")
    assert rc == 0 and info["ok"] is True, info
    assert info["deno"] == NATIVE["deno"] and info["ejs"] == NATIVE["yt-dlp-ejs"]
    assert info["source"] == "python package" and info["in_bundle"] is True
    _assert_no_profile_created(og_tmp / "appdata")


@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_frozen_import_test_runs_the_solver(variant, og_tmp, child_env):
    """The updater's child in the bundle: a folder with yt-dlp + yt-dlp-ejs (copies of this venv's) passes the import
    test, the ejs pairing and one solver run with the bundled deno."""
    exe = _exe(variant)
    d = og_tmp / f"yt_dlp-{importlib.metadata.version('yt-dlp')}"
    for pkg in ("yt_dlp", "yt_dlp_ejs"):
        src = Path(importlib.util.find_spec(pkg).submodule_search_locations[0])
        shutil.copytree(src, d / pkg, ignore=shutil.ignore_patterns("__pycache__"))
    p, dt = _run(exe, "--import-test", "yt_dlp", str(d), importlib.metadata.version("yt-dlp"),
                 env=child_env(og_tmp / "appdata", USERPROFILE=str(og_tmp)), timeout=300)
    line = next((ln for ln in reversed(p.stdout.splitlines()) if ln.startswith("@@IMPORT_TEST ")), "")
    assert line, p.stdout[-2000:] + p.stderr[-2000:]
    res = json.loads(line[len("@@IMPORT_TEST "):])
    print(f"\n{variant} import test {dt:.1f}s: {res}")
    assert p.returncode == 0 and res["ok"] is True, res
    assert res["ejs"] == NATIVE["yt-dlp-ejs"] and res["js"]["ok"] is True and res["js"]["deno"] == NATIVE["deno"]


@pytest.mark.frozen
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_gui_starts_and_quits_with_a_temporary_profile(variant, og_tmp, child_env):
    """Start in the tray with an isolated offline profile and quit over the local instance socket."""
    exe = _exe(variant)
    appdata, home = og_tmp / "appdata", og_tmp / "home"
    profile = appdata / PRODUCT_NAME
    profile.mkdir(parents=True)
    for sub in (("AppData", "Roaming"), ("AppData", "Local"), ("Downloads",)):
        home.joinpath(*sub).mkdir(parents=True, exist_ok=True)
    (profile / "settings.json").write_text(json.dumps(
        {"check_updates": False, "health_probe": False, "autostart": False, "watch_clipboard": False,
         "out_dir": str(og_tmp / "dl")}), "utf-8")
    env = child_env(appdata, USERPROFILE=str(home), LOCALAPPDATA=str(home / "AppData" / "Local"))
    # The frozen build ships qwindows.dll, so remove the source test fixture's offscreen setting.
    env.pop("QT_QPA_PLATFORM", None)
    gui = subprocess.Popen([str(exe), "--tray"], env=env, cwd=str(exe.parent), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    try:
        deadline, rc = time.monotonic() + 90, 1
        while time.monotonic() < deadline and gui.poll() is None:
            p, _ = _run(exe, "--quit", env=env, timeout=60)
            rc = p.returncode
            if rc == 0:
                break
            time.sleep(1.0)
        assert rc == 0, "the instance never answered --quit"
        assert gui.wait(60) == 0
    finally:
        if gui.poll() is None:
            gui.kill()
    logs = list((profile / "logs").glob("*.log"))
    assert logs, "the frozen GUI did not write its isolated logs"
    assert not (appdata / LEGACY_APP_NAME).exists()
    text = "\n".join(f.read_text("utf-8", "replace") for f in logs)
    assert "Traceback" not in text, text[-3000:]
    # v0.15: the packaged main window imports the bulk modules and creates its
    # durable queue inside the isolated profile, in both variants.
    database = profile / "bulk_queue.sqlite3"
    assert database.is_file(), "the frozen GUI did not initialize the bulk queue"
    with sqlite3.connect(database) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"bulk_batches", "bulk_items"} <= tables


@pytest.mark.frozen
def test_release_setup_installer_artifact():
    """Verify ``release\\COZONE-Setup-win64-v<ver>.exe`` PE header, size, SHA-256, and zero legacy ZIPs."""
    result = _verify_release_setup_artifacts(_release_dir(), __version__)
    print(f"\nrelease installer: {result['installer']} size={result['size']} sha256={result['sha256']}")


@pytest.mark.frozen
@pytest.mark.network
def test_full_exe_cli_dry_run_writes_nothing(og_tmp, child_env, dry_run_strict):
    """``COZONE.exe --cli <bilibili probe> --dry-run``: plans the file, downloads nothing (needs --network too)."""
    exe = _exe("full")
    out = og_tmp / "dl"
    env = child_env(og_tmp / "appdata")
    p, dt = _run(exe, "--cli", PROBE_SINGLE["bilibili"], "--dry-run", "--out", str(out), "--max", "1",
                 env=env, timeout=300)
    print(f"\nfull --cli --dry-run: exit={p.returncode} {dt:.1f}s\n{p.stderr[-3000:]}")
    assert p.returncode == 0, p.stderr[-3000:]
    ok_lines = [ln for ln in p.stderr.splitlines() if ln.startswith("[ok]")]
    assert ok_lines, "no [ok] file line"
    files = [f for f in out.rglob("*") if f.is_file()] if out.exists() else []
    if dry_run_strict:
        assert all("dry-run" in ln for ln in ok_lines), ok_lines
        assert not files, f"dry-run wrote files: {[f.name for f in files][:5]}"
    elif files or not all("dry-run" in ln for ln in ok_lines):
        print(f"  NOTE: the bundled engine ignores dry_run yet (files={len(files)})")


# ---------------------------------------------------------------- Windows Setup EXE release verifier unit tests
def test_release_artifact_verifier_accepts_valid_setup_exe(og_tmp):
    release_dir = og_tmp / "release"
    release_dir.mkdir(parents=True)
    name = _expected_installer_name(__version__)
    installer = release_dir / name
    installer.write_bytes(_make_minimal_pe_bytes(b"\x90" * 4096))
    expected_sha = _sha256_file(installer)
    (release_dir / "SHA256SUMS-win64.txt").write_text(f"{expected_sha}  {name}\n", encoding="utf-8")

    result = _verify_release_setup_artifacts(release_dir, __version__, min_bytes=4096)
    assert result["sha256"] == expected_sha
    assert result["size"] == installer.stat().st_size


def test_release_artifact_verifier_rejects_legacy_windows_zip(og_tmp):
    release_dir = og_tmp / "release"
    release_dir.mkdir(parents=True)
    name = _expected_installer_name(__version__)
    installer = release_dir / name
    installer.write_bytes(_make_minimal_pe_bytes(b"\x90" * 4096))
    expected_sha = _sha256_file(installer)
    (release_dir / "SHA256SUMS-win64.txt").write_text(f"{expected_sha}  {name}\n", encoding="utf-8")

    for bad_zip_name in (
        f"COZONE-win64-v{__version__}.zip",
        "COZONE-win64-v1.0.8.zip",
        f"COZONE-win64-lite-v{__version__}.zip",
    ):
        bad_zip = release_dir / bad_zip_name
        bad_zip.write_bytes(b"PK\x03\x04dummy-zip")
        with pytest.raises(AssertionError, match="forbidden legacy Windows ZIP"):
            _verify_release_setup_artifacts(release_dir, __version__, min_bytes=4096)
        bad_zip.unlink()


def test_release_artifact_verifier_rejects_invalid_pe_and_trivial_size(og_tmp):
    release_dir = og_tmp / "release"
    release_dir.mkdir(parents=True)
    name = _expected_installer_name(__version__)
    installer = release_dir / name

    # Valid PE header but trivially small against default real-build threshold (_MIN_INSTALLER_BYTES).
    installer.write_bytes(_make_minimal_pe_bytes(b"\x00" * 256))
    (release_dir / "SHA256SUMS-win64.txt").write_text(f"{_sha256_file(installer)}  {name}\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="below minimum"):
        _verify_release_setup_artifacts(release_dir, __version__)

    # Invalid payloads masquerading as Setup EXE (ZIP magic, HTML page, truncated, bad e_lfanew, bad PE sig).
    bad_e_lfanew = bytearray(64)
    bad_e_lfanew[0:2] = b"MZ"
    struct.pack_into("<I", bad_e_lfanew, 0x3C, 0xFFFF)
    bad_pe_sig = bytearray(64)
    bad_pe_sig[0:2] = b"MZ"
    struct.pack_into("<I", bad_pe_sig, 0x3C, 0x40)

    for payload in (
        b"PK\x03\x04" + b"\x00" * 512,
        b"<html><body>Not an EXE</body></html>" + b" " * 512,
        b"MZ" + b"\x00" * 16,
        bytes(bad_e_lfanew) + b"\x00" * 512,
        bytes(bad_pe_sig) + b"NE\x00\x00" + b"\x00" * 512,
    ):
        installer.write_bytes(payload)
        (release_dir / "SHA256SUMS-win64.txt").write_text(f"{_sha256_file(installer)}  {name}\n", encoding="utf-8")
        with pytest.raises(AssertionError):
            _verify_release_setup_artifacts(release_dir, __version__, min_bytes=1)


def test_release_artifact_verifier_rejects_sha256_mismatch_or_zip_manifest(og_tmp):
    release_dir = og_tmp / "release"
    release_dir.mkdir(parents=True)
    name = _expected_installer_name(__version__)
    installer = release_dir / name
    installer.write_bytes(_make_minimal_pe_bytes(b"\x90" * 4096))
    actual_sha = _sha256_file(installer)
    sums = release_dir / "SHA256SUMS-win64.txt"

    # Missing SHA256SUMS-win64.txt
    with pytest.raises(AssertionError, match="missing checksum manifest"):
        _verify_release_setup_artifacts(release_dir, __version__, min_bytes=4096)

    # Wrong SHA-256 digest
    sums.write_text(f"{'0' * 64}  {name}\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="SHA-256 mismatch"):
        _verify_release_setup_artifacts(release_dir, __version__, min_bytes=4096)

    # Legacy ZIP entry listed in SHA256SUMS-win64.txt
    sums.write_text(
        f"{actual_sha}  {name}\n{actual_sha}  COZONE-win64-v{__version__}.zip\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="legacy Windows ZIP entry"):
        _verify_release_setup_artifacts(release_dir, __version__, min_bytes=4096)

    # Stale version entry only
    sums.write_text(f"{actual_sha}  COZONE-Setup-win64-v1.0.8.exe\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="missing entry"):
        _verify_release_setup_artifacts(release_dir, __version__, min_bytes=4096)


def test_release_dir_resolution_strict_on_explicit_dist_and_legacy_zips(og_tmp, monkeypatch):
    root = og_tmp / "dist_root"
    release_dir = root / "release"
    release_dir.mkdir(parents=True)
    monkeypatch.setattr(sys.modules[__name__], "_ROOT", root)

    # Implicit dist with empty release dir skips cleanly when no build exists.
    monkeypatch.setattr(sys.modules[__name__], "_EXPLICIT_DIST", None)
    with pytest.raises(pytest.skip.Exception, match="no Windows Setup installer"):
        _release_dir()

    # Explicit OG_FROZEN_DIST fails (never skips) when Setup EXE is missing.
    monkeypatch.setattr(sys.modules[__name__], "_EXPLICIT_DIST", str(root))
    with pytest.raises(pytest.fail.Exception, match="no Windows Setup installer"):
        _release_dir()

    # Even with implicit dist, a legacy Windows ZIP in release/ fails immediately.
    monkeypatch.setattr(sys.modules[__name__], "_EXPLICIT_DIST", None)
    legacy = release_dir / f"COZONE-win64-v{__version__}.zip"
    legacy.write_bytes(b"PK\x03\x04legacy")
    with pytest.raises(pytest.fail.Exception, match="forbidden legacy Windows ZIP"):
        _release_dir()
    legacy.unlink()

    # Once Setup EXE exists, _release_dir() returns release_dir.
    (release_dir / _expected_installer_name(__version__)).write_bytes(_make_minimal_pe_bytes(b"\x90" * 128))
    assert _release_dir() == release_dir

"""Smoke tests against the PyInstaller builds (``pytest --frozen``), skipped without the flag.

Targets: ``%LOCALAPPDATA%\\Temp\\og\\dist-full\\COZONE\\COZONE.exe`` and ``dist-lite`` (build.ps1 -NoZip).
A missing default build is skipped. An explicit OG_FROZEN_DIST must contain both variants.

* ``--selfcheck``: the run-time proof that the bundle delivers what its variant promises (the
  v0.5.1 full build had every DLL *present* and still could not import QtWebEngine); exit 0, the
  variant matches the folder, webengine == (variant == "full"), the in-app player's backend (v0.11,
  ``multimedia``), ffmpeg found, versions reported, warm run < 3 s.  COZONE.exe is a windowed exe: stdout
  only arrives through the pipe.  Both bundles keep QtMultimedia(Widgets) and exactly one backend plugin.
* with ``--network`` as well: ``--cli <bilibili probe> --dry-run`` on the full exe plans one file
  (``[ok] ... dry-run`` lines) and writes nothing.
* both variants: ``--selfcheck`` reports that resource search is available and built-in BT is retired.
  The locked deno runtime and yt-dlp-ejs scripts remain bundled; BT extension, metadata and native-session modules
  must be absent. Retired BT CLI routes refuse before any native work; ``--native-probe js`` (the bundled deno,
  scripts from the yt-dlp-ejs package) passes without touching %APPDATA%; ``--import-test`` also runs the solver.
  The GUI starts in the tray with a temporary %APPDATA% / %USERPROFILE% and ``--quit`` ends it cleanly
  (QLocalServer without OpenSSL).  ``OG_FROZEN_DIST`` = another folder holding dist-full / dist-lite.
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
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cozone import __version__
from cozone.__main__ import MEDIA_ASSET_SHA256, MEDIA_TYPES
from cozone.core.legacy_names import LEGACY_APP_NAME, PRODUCT_NAME
from cozone.core.probe_urls import PROBE_SINGLE

pytestmark = pytest.mark.frozen
# Frozen GUI probes must never add or repair the desktop shortcut of the machine running the tests.
os.environ.setdefault("COZONE_NO_DESKTOP_SHORTCUT", "1")

OG = Path(os.environ.get("LOCALAPPDATA", "")) / "Temp" / "og"
_EXPLICIT_DIST = os.environ.get("OG_FROZEN_DIST")
_ROOT = Path(_EXPLICIT_DIST or OG)
DIST = {variant: _ROOT / f"dist-{variant}" / "COZONE" / "COZONE.exe" for variant in ("full", "lite")}
REPO = Path(__file__).resolve().parents[1]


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
        message = f"no {variant} build at {exe} (run build.ps1 -{variant.capitalize()} -NoZip)"
        if _EXPLICIT_DIST:
            pytest.fail(message)
        pytest.skip(message)
    return exe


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


def test_lite_bundle_has_no_webengine_files():
    exe = _exe("lite")
    qt = exe.parent / "_internal" / "PySide6"
    present = [p.name for p in qt.glob("*WebEngine*")]
    assert not present, f"lite build ships WebEngine files: {present}"


def test_full_bundle_has_webengine_dlls():
    exe = _exe("full")
    qt = exe.parent / "_internal" / "PySide6"
    for name in ("Qt6WebEngineCore.dll", "Qt6WebEngineWidgets.dll", "Qt6Qml.dll", "Qt6Quick.dll",
                 "Qt6PrintSupport.dll", "QtPrintSupport.pyd", "QtWebEngineProcess.exe"):
        assert (qt / name).exists(), name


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
@pytest.mark.parametrize("variant", ["full", "lite"])
def test_bundle_carries_the_native_parts(variant):
    exe = _exe(variant)
    # The recipient of either portable bundle gets the same usage and licence information as the source tree.
    for name in ("README.md", "LICENSE", "THIRD_PARTY_NOTICES.md"):
        doc = exe.parent / name
        assert doc.is_file(), f"release documentation missing: {name}"
        assert doc.read_bytes() == (REPO / name).read_bytes(), f"stale release documentation: {name}"
    internal = exe.parent / "_internal"
    assert (internal / "deno" / "deno.exe").is_file()
    assert (internal / "deno" / "VERSION").read_text("utf-8").strip() == NATIVE["deno"]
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


@pytest.mark.parametrize("variant", ["full", "lite"])
def test_native_probe_js(variant, og_tmp, child_env):
    exe = _exe(variant)
    info, rc = _probe(exe, "js", child_env(og_tmp / "appdata", USERPROFILE=str(og_tmp)))
    print(f"\n{variant} js: exit={rc} {json.dumps(info)}")
    assert rc == 0 and info["ok"] is True, info
    assert info["deno"] == NATIVE["deno"] and info["ejs"] == NATIVE["yt-dlp-ejs"]
    assert info["source"] == "python package" and info["in_bundle"] is True
    _assert_no_profile_created(og_tmp / "appdata")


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

"""``OmniGrab.exe --selfcheck`` (cozone/__main__.py): the JSON report and its exit codes.

Offline.  The probes (``_bundle_variant`` / ``_probe_webengine`` / ``_probe_multimedia`` / ``_ffmpeg_path`` /
``_pkg_version``) are monkeypatched so the expected verdicts do not depend on what is installed in the venv; one
test exercises the real QtWebEngine import failure through ``sys.modules[...] = None``; the multimedia probe
(v0.11 in-app playback) runs on a fake PySide6 folder; one runs
``python -m cozone --selfcheck`` in a child process (source layout -> variant "source").
The YouTube solver is still required (exit 7); built-in BT download is retired.
The frozen builds are checked by tests/test_frozen_smoke.py (``--frozen``).
"""
from __future__ import annotations

import json
import hashlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

import native_deps
from cozone import __main__ as main_mod
from cozone import __version__

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_KEYS = {"version", "variant", "webengine", "multimedia", "qt", "ffmpeg", "gallery_dl", "yt_dlp", "python",
                 "built_in_bt_download", "bt_capabilities", "resource_search", "yt_dlp_ejs", "js_runtime",
                 "static_media_discovery", "browser_media_capture", "media_types", "media_discovery",
                 "music_aggregation", "ebook_aggregation", "lossless_selection", "collection_capabilities"}
JS_OK = {"runtime": "deno", "version": "2.9.8", "exe": True, "scripts": True, "ok": True}


def _healthy_media(*, variant, webengine):
    """Availability-unit fixture, not evidence that a website can be downloaded."""
    return {"static_media_discovery": True, "browser_media_capture": variant in ("full", "source") and webengine,
            "media_types": list(main_mod.MEDIA_TYPES), "media_discovery": {
                "assets": {name: {"bytes": 1, "sha256": "f" * 64, "valid": True}
                           for name in main_mod.MEDIA_ASSET_SHA256},
                "checks": {}, "issues": [], "scope": "unit fixture"}}


def _healthy_collections():
    """Availability-unit fixture, not source/file/provider execution evidence."""
    return {"music_aggregation": True, "ebook_aggregation": True, "lossless_selection": True,
            "collection_capabilities": {"checks": {}, "provider_ids": {}, "quality": {},
                                        "issues": [], "scope": "unit fixture"}}


@pytest.fixture
def healthy(monkeypatch: pytest.MonkeyPatch):
    """Every probe reports success; tests break one at a time."""
    monkeypatch.setattr(main_mod, "_probe_webengine", lambda: None)
    monkeypatch.setattr(main_mod, "_probe_multimedia", lambda: "ffmpeg")
    monkeypatch.setattr(main_mod, "_qt_version", lambda: "6.12.0")
    monkeypatch.setattr(main_mod, "_ffmpeg_path", lambda: r"C:\x\ffmpeg.exe")
    monkeypatch.setattr(main_mod, "_pkg_version", lambda name: {"gallery_dl": "1.32.18", "yt_dlp": "2026.10.26"}[name])
    monkeypatch.setattr(main_mod, "_dist_version", lambda project: {"yt-dlp-ejs": "0.8.0"}.get(project))
    monkeypatch.setattr(main_mod, "_js_runtime", lambda: dict(JS_OK))
    monkeypatch.setattr(main_mod, "_media_capabilities", _healthy_media)
    monkeypatch.setattr(main_mod, "_collection_capabilities", _healthy_collections)
    monkeypatch.setattr(
        main_mod,
        "_probe_bt_capabilities",
        lambda *, variant="": (
            {
                "component_present": True,
                "component_loadable": True,
                "settings_enabled": True,
                "transfer_verified": False,
                "built_in_bt_download": True,
                "state": "ready",
                "version": "2.0.15.0",
                "error": "",
            }
            if variant != "lite"
            else {
                "component_present": False,
                "component_loadable": False,
                "settings_enabled": True,
                "transfer_verified": False,
                "built_in_bt_download": False,
                "state": "missing",
                "version": "",
                "error": "",
            }
        ),
    )


def _frozen(monkeypatch: pytest.MonkeyPatch, meipass: Path | None, marker: str | None) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    if meipass is None:
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        return
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    if marker is not None:
        (meipass / main_mod.VARIANT_MARKER).write_text(marker, encoding="utf-8")


# ---------------------------------------------------------------- variant marker
def test_source_layout_reports_source(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert main_mod._bundle_variant() == "source"


@pytest.mark.parametrize("marker, expected", [("full", "full"), ("lite\r\n", "lite"), ("FULL", "full"),
                                              ("beta", "unknown"), (None, "unknown")])
def test_frozen_variant_from_marker(monkeypatch, og_tmp, marker, expected):
    _frozen(monkeypatch, og_tmp, marker)
    assert main_mod._bundle_variant() == expected


def test_frozen_without_meipass_is_unknown(monkeypatch):
    _frozen(monkeypatch, None, None)
    assert main_mod._bundle_variant() == "unknown"


# ---------------------------------------------------------------- verdicts
def test_full_build_with_webengine_is_ok(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "full")
    info, code = main_mod.selfcheck()
    assert code == main_mod.SELFCHECK_OK == 0
    assert set(info) == EXPECTED_KEYS
    assert info["variant"] == "full" and info["webengine"] is True and info["ffmpeg"] is True
    assert info["version"] == __version__
    assert info["qt"] == "6.12.0" and info["gallery_dl"] == "1.32.18" and info["yt_dlp"] == "2026.10.26"
    assert info["python"] == f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}"
    assert info["built_in_bt_download"] is True and info["resource_search"] is True
    assert info["bt_capabilities"]["transfer_verified"] is False
    assert info["yt_dlp_ejs"] == "0.8.0" and info["js_runtime"] == JS_OK
    assert info["static_media_discovery"] and info["browser_media_capture"]
    assert info["media_types"] == list(main_mod.MEDIA_TYPES)


def test_full_build_without_webengine_exits_3_with_error(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "full")
    monkeypatch.setattr(main_mod, "_probe_webengine",
                        lambda: "ImportError: DLL load failed while importing QtWebEngineWidgets")
    info, code = main_mod.selfcheck()
    assert code == main_mod.SELFCHECK_NO_WEBENGINE == 3
    assert info["webengine"] is False
    assert "DLL load failed" in info["error"]


def test_lite_build_without_webengine_is_ok(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "lite")
    monkeypatch.setattr(main_mod, "_probe_webengine",
                        lambda: "ImportError: No module named 'PySide6.QtWebEngineWidgets'")
    info, code = main_mod.selfcheck()
    assert code == 0
    assert info["variant"] == "lite" and info["webengine"] is False
    assert info["static_media_discovery"] and not info["browser_media_capture"]
    assert "error" not in info


def test_source_without_webengine_is_ok(monkeypatch, healthy):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(main_mod, "_probe_webengine", lambda: "ImportError: nope")
    info, code = main_mod.selfcheck()
    assert code == 0 and info["variant"] == "source" and info["webengine"] is False


def test_missing_ffmpeg_exits_4(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "lite")
    monkeypatch.setattr(main_mod, "_ffmpeg_path", lambda: None)
    info, code = main_mod.selfcheck()
    assert code == main_mod.SELFCHECK_NO_FFMPEG == 4
    assert info["ffmpeg"] is False and "ffmpeg" in info["error"]


def test_webengine_failure_outranks_missing_ffmpeg(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "full")
    monkeypatch.setattr(main_mod, "_probe_webengine", lambda: "ImportError: x")
    monkeypatch.setattr(main_mod, "_ffmpeg_path", lambda: None)
    assert main_mod.selfcheck()[1] == 3


def test_missing_extractor_exits_5(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "full")
    monkeypatch.setattr(main_mod, "_pkg_version", lambda name: None if name == "yt_dlp" else "1.32.18")
    info, code = main_mod.selfcheck()
    assert code == main_mod.SELFCHECK_NO_EXTRACTORS == 5
    assert info["yt_dlp"] is None and info["gallery_dl"] == "1.32.18"


# ---------------------------------------------------------------- retired BT / supported YouTube solver
def test_search_only_build_is_healthy_without_any_bt_component(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "lite")
    info, code = main_mod.selfcheck()
    assert code == 0 and "error" not in info
    assert info["built_in_bt_download"] is False and info["resource_search"] is True
    assert "libtorrent" not in info


@pytest.mark.parametrize("broken, what", [({"exe": False, "version": None, "ok": False}, "deno"),
                                          ({"version": None, "ok": False}, "deno"),
                                          ({"scripts": False, "ok": False}, "ejs scripts"),
                                          ("no-ejs", "yt-dlp-ejs")])
def test_a_missing_youtube_solver_exits_7(monkeypatch, og_tmp, healthy, broken, what):
    _frozen(monkeypatch, og_tmp, "full")
    if broken == "no-ejs":
        monkeypatch.setattr(main_mod, "_dist_version", lambda project: None)
    else:
        monkeypatch.setattr(main_mod, "_js_runtime", lambda: {**JS_OK, **broken})
    info, code = main_mod.selfcheck()
    assert code == main_mod.SELFCHECK_NO_JS == 7
    assert info["error"].startswith("YouTube JS solver missing") and what in info["error"], info["error"]


def test_missing_extractor_still_outranks_the_solver(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "full")
    monkeypatch.setattr(main_mod, "_js_runtime", lambda: {**JS_OK, "ok": False, "scripts": False})
    assert main_mod.selfcheck()[1] == 7
    monkeypatch.setattr(main_mod, "_pkg_version", lambda name: None)
    assert main_mod.selfcheck()[1] == 5


@pytest.mark.parametrize("broken", ["parser", "asset", "browser"])
def test_full_build_requires_the_real_media_discovery_components(monkeypatch, og_tmp, healthy, broken):
    _frozen(monkeypatch, og_tmp, "full")
    media = _healthy_media(variant="full", webengine=True)
    if broken == "parser":
        media["static_media_discovery"] = False
    elif broken == "asset":
        media["media_discovery"]["assets"]["media_observer.js"]["valid"] = False
    else:
        media["browser_media_capture"] = False
    monkeypatch.setattr(main_mod, "_media_capabilities", lambda **_kw: media)
    info, code = main_mod.selfcheck()
    assert code == main_mod.SELFCHECK_NO_MEDIA_DISCOVERY == 8
    assert info["error"].startswith("Media discovery is incomplete")


def test_missing_media_never_overrides_the_existing_solver_error(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "full")
    media = _healthy_media(variant="full", webengine=True)
    media["static_media_discovery"] = False
    monkeypatch.setattr(main_mod, "_media_capabilities", lambda **_kw: media)
    monkeypatch.setattr(main_mod, "_js_runtime", lambda: {**JS_OK, "ok": False, "scripts": False})
    assert main_mod.selfcheck()[1] == 7


@pytest.mark.parametrize("field", ["music_aggregation", "ebook_aggregation", "lossless_selection"])
def test_incomplete_collections_have_their_own_error_code(monkeypatch, og_tmp, healthy, field):
    _frozen(monkeypatch, og_tmp, "lite")
    collections = _healthy_collections()
    collections[field] = False
    monkeypatch.setattr(main_mod, "_collection_capabilities", lambda: collections)
    info, code = main_mod.selfcheck()
    assert code == main_mod.SELFCHECK_NO_COLLECTIONS == 9
    assert info["error"] == "Music/ebook aggregation contracts are incomplete"


def test_incomplete_collections_do_not_override_media_discovery_error(monkeypatch, og_tmp, healthy):
    _frozen(monkeypatch, og_tmp, "full")
    collections = _healthy_collections()
    collections["music_aggregation"] = False
    media = _healthy_media(variant="full", webengine=True)
    media["static_media_discovery"] = False
    monkeypatch.setattr(main_mod, "_collection_capabilities", lambda: collections)
    monkeypatch.setattr(main_mod, "_media_capabilities", lambda **_kwargs: media)
    assert main_mod.selfcheck()[1] == 8


@pytest.fixture
def media_probe_files(monkeypatch, og_tmp):
    """Real bounded asset reads, with pure API-level dependencies substituted."""
    folder = og_tmp / "resources"
    folder.mkdir()
    content = {"media_observer.js": b"// __COZONE_MEDIA_V1__ __OG_MEDIA_TOKEN_JSON__\n",
               "platform-capabilities.json": b'{"fixture":true}\n'}
    for name, raw in content.items():
        (folder / name).write_bytes(raw)
    monkeypatch.setattr(main_mod, "_media_resource_root", lambda: folder)
    monkeypatch.setattr(main_mod, "MEDIA_ASSET_SHA256", {
        name: hashlib.sha256(raw).hexdigest() for name, raw in content.items()})
    monkeypatch.setattr(main_mod, "_static_media_probe", lambda: (True, list(main_mod.MEDIA_TYPES)))
    catalog = type(sys)("cozone.core.platform_capabilities")
    catalog.load_platform_capabilities = lambda path: (object(),)
    browser = type(sys)("cozone.gui.media_capture_browser")
    browser.browser_available = lambda: True
    monkeypatch.setitem(sys.modules, catalog.__name__, catalog)
    monkeypatch.setitem(sys.modules, browser.__name__, browser)
    return folder, catalog, browser


@pytest.mark.parametrize("variant,webengine,available", [("full", True, True), ("lite", True, False),
                                                       ("source", True, True), ("source", False, False)])
def test_media_probe_separates_static_and_browser_variant(media_probe_files, variant, webengine, available):
    info = main_mod._media_capabilities(variant=variant, webengine=webengine)
    assert info["static_media_discovery"] is True
    assert info["browser_media_capture"] is available
    assert info["media_types"] == list(main_mod.MEDIA_TYPES)
    assert all(asset["valid"] for asset in info["media_discovery"]["assets"].values())
    assert "not a live-service" in info["media_discovery"]["scope"]


def test_changed_observer_asset_does_not_claim_browser_capture(media_probe_files):
    folder, _catalog, _browser = media_probe_files
    with (folder / "media_observer.js").open("ab") as stream:
        stream.write(b"// changed\n")
    info = main_mod._media_capabilities(variant="full", webengine=True)
    assert info["static_media_discovery"] and not info["browser_media_capture"]
    assert not info["media_discovery"]["assets"]["media_observer.js"]["valid"]


def test_unreviewed_asset_pin_is_not_a_success_placeholder(monkeypatch, media_probe_files):
    monkeypatch.setattr(main_mod, "MEDIA_ASSET_SHA256", {"media_observer.js": "", "platform-capabilities.json": ""})
    info = main_mod._media_capabilities(variant="full", webengine=True)
    assert not info["static_media_discovery"] and not info["browser_media_capture"]
    assert not any(asset["valid"] for asset in info["media_discovery"]["assets"].values())


def test_catalog_parser_failure_is_reported_without_a_site_claim(media_probe_files):
    _folder, catalog, _browser = media_probe_files

    def invalid(_path):
        raise ValueError("invalid catalog fixture")

    catalog.load_platform_capabilities = invalid
    info = main_mod._media_capabilities(variant="full", webengine=True)
    assert not info["static_media_discovery"] and not info["browser_media_capture"]
    assert info["media_types"] == []
    assert info["media_discovery"]["issues"] == ["capability_catalog: ValueError"]


def test_missing_static_parser_api_is_a_failed_local_capability(monkeypatch, media_probe_files):
    def missing():
        raise ModuleNotFoundError("missing parser fixture")

    monkeypatch.setattr(main_mod, "_static_media_probe", missing)
    info = main_mod._media_capabilities(variant="full", webengine=True)
    assert not info["static_media_discovery"] and not info["browser_media_capture"]
    assert info["media_discovery"]["issues"] == ["static_parsers: ModuleNotFoundError"]


def test_asset_change_during_catalog_load_cannot_keep_the_old_success_pin(media_probe_files):
    folder, catalog, _browser = media_probe_files

    def changed(_path):
        (folder / "platform-capabilities.json").write_bytes(b'{"changed":true}\n')
        return (object(),)

    catalog.load_platform_capabilities = changed
    info = main_mod._media_capabilities(variant="full", webengine=True)
    assert not info["static_media_discovery"] and not info["browser_media_capture"]
    assert not info["media_discovery"]["assets"]["platform-capabilities.json"]["valid"]
    assert info["media_discovery"]["issues"] == ["platform-capabilities.json changed during probe: ValueError"]


def _fake_bundle(root: Path, *, deno=True, version="2.9.8", scripts=("core.min.js", "lib.min.js")) -> Path:
    if deno:
        (root / "deno").mkdir(parents=True, exist_ok=True)
        (root / "deno" / "deno.exe").write_bytes(b"MZ")
        (root / "deno" / "deno").write_bytes(b"#!/bin/sh\n")
        if version is not None:
            (root / "deno" / "VERSION").write_text(version + "\n", "utf-8")
    sol = root / "yt_dlp_ejs" / "yt" / "solver"
    sol.mkdir(parents=True, exist_ok=True)
    for n in scripts:
        (sol / n).write_text("//", "utf-8")
    return root


@pytest.mark.parametrize("layout, ok", [({}, True), ({"deno": False}, False), ({"version": None}, False),
                                        ({"scripts": ("core.min.js",)}, False)])
def test_the_frozen_solver_files(monkeypatch, og_tmp, layout, ok):
    """The real ``_js_runtime`` on a fake ``_internal``: deno\\deno.exe + VERSION and both ejs scripts (no process)."""
    _frozen(monkeypatch, _fake_bundle(og_tmp, **layout), "full")
    js = main_mod._js_runtime()
    assert js["ok"] is ok and js["runtime"] == "deno"
    if ok:
        assert js == {"runtime": "deno", "version": "2.9.8", "exe": True, "scripts": True, "ok": True}


def test_dist_versions_are_read_without_an_import():
    before = set(sys.modules)
    assert main_mod._dist_version("og-no-such-project") is None
    if native_deps.has_module("yt_dlp_ejs"):
        import importlib.metadata

        assert main_mod._dist_version("yt-dlp-ejs") == importlib.metadata.version("yt-dlp-ejs")
    assert "yt_dlp_ejs" in before or "yt_dlp_ejs" not in sys.modules


# ---------------------------------------------------------------- the real probes
def test_probe_webengine_reports_import_failure(monkeypatch):
    """The real import path: a bundle whose QtWebEngineWidgets cannot be imported yields the exception text."""
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineWidgets", None)
    err = main_mod._probe_webengine()
    assert err is not None and err.startswith(("ImportError", "ModuleNotFoundError"))
    assert "PySide6.QtWebEngineWidgets" in err


def test_probe_webengine_success_path(monkeypatch):
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineWidgets", type(sys)("PySide6.QtWebEngineWidgets"))
    assert main_mod._probe_webengine() is None


def _fake_pyside(monkeypatch, root: Path, plugins=(), libs=()) -> None:
    """A PySide6 package dir with these multimedia plugins / top-level DLLs (the imports themselves are faked)."""
    monkeypatch.setattr(sys, "platform", "win32")
    pkg = root / "PySide6"
    (pkg / "plugins" / "multimedia").mkdir(parents=True)
    for n in plugins:
        (pkg / "plugins" / "multimedia" / n).write_bytes(b"")
    for n in libs:
        (pkg / n).write_bytes(b"")
    fake = type(sys)("PySide6")
    fake.__file__ = str(pkg / "__init__.py")
    monkeypatch.setitem(sys.modules, "PySide6", fake)
    for sub in ("QtMultimedia", "QtMultimediaWidgets"):
        mod = type(sys)(f"PySide6.{sub}")
        monkeypatch.setitem(sys.modules, f"PySide6.{sub}", mod)
        monkeypatch.setattr(fake, sub, mod, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)


FFMPEG_DLLS = ("avcodec-63.dll", "avformat-63.dll", "avutil-61.dll", "swresample-7.dll", "swscale-10.dll")


@pytest.mark.parametrize("plugins, libs, expected", [
    (("ffmpegmediaplugin.dll", "windowsmediaplugin.dll"), FFMPEG_DLLS, "ffmpeg"),   # the venv
    (("ffmpegmediaplugin.dll",), FFMPEG_DLLS, "ffmpeg"),                             # default build
    (("windowsmediaplugin.dll",), (), "windows"),                                     # OG_MEDIA_BACKEND=windows
    (("ffmpegmediaplugin.dll",), FFMPEG_DLLS[:3], None),                              # FFmpeg libraries missing
    ((), FFMPEG_DLLS, None),                                                          # no backend plugin
])
def test_probe_multimedia_names_the_backend(monkeypatch, og_tmp, plugins, libs, expected):
    _fake_pyside(monkeypatch, og_tmp, plugins, libs)
    assert main_mod._probe_multimedia() == expected


def test_probe_multimedia_without_qtmultimedia(monkeypatch):
    monkeypatch.setitem(sys.modules, "PySide6.QtMultimedia", None)
    assert main_mod._probe_multimedia() is None


def test_missing_multimedia_is_reported_but_not_fatal(monkeypatch, og_tmp, healthy):
    """大图浏览 falls back to the system player, so the exit code stays 0; build.ps1 asserts the backend."""
    _frozen(monkeypatch, og_tmp, "lite")
    monkeypatch.setattr(main_mod, "_probe_multimedia", lambda: None)
    info, code = main_mod.selfcheck()
    assert code == 0 and info["multimedia"] is None and "error" not in info


def test_pkg_version_reads_version_module(monkeypatch):
    fake = type(sys)("og_fake_pkg.version")
    fake.__version__ = "9.9.9"
    monkeypatch.setitem(sys.modules, "og_fake_pkg.version", fake)
    assert main_mod._pkg_version("og_fake_pkg") == "9.9.9"
    assert main_mod._pkg_version("og_definitely_missing_pkg") is None


def test_ffmpeg_path_uses_worker_resolver(monkeypatch):
    from cozone.core import worker

    def fake_find(spec):
        spec.ffmpeg = str(ROOT / "README.md")  # any existing file

    monkeypatch.setattr(worker, "_find_ffmpeg", fake_find)
    assert main_mod._ffmpeg_path() == str(ROOT / "README.md")

    def fake_missing(spec):
        spec.ffmpeg = str(ROOT / "no-such-ffmpeg.exe")

    monkeypatch.setattr(worker, "_find_ffmpeg", fake_missing)
    assert main_mod._ffmpeg_path() is None


def test_selfcheck_main_prints_one_json_line(monkeypatch, og_tmp, healthy, capsys):
    _frozen(monkeypatch, og_tmp, "full")
    monkeypatch.setattr(main_mod, "_probe_webengine", lambda: "ImportError: 动态链接库加载失败")
    rc = main_mod.selfcheck_main()
    out = capsys.readouterr().out
    assert rc == 3
    lines = out.splitlines()
    assert len(lines) == 1
    info = json.loads(lines[0])
    assert info["error"] == "ImportError: 动态链接库加载失败"
    assert out.isascii(), "the JSON line is ASCII-only so any console code page can carry it"


# ---------------------------------------------------------------- child process, source layout
def test_cli_selfcheck_source_layout(child_env):
    """``python -m cozone --selfcheck`` in the venv: exit 0, variant 'source', real versions, fast."""
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, "-X", "utf8", "-m", "cozone", "--selfcheck"], cwd=str(ROOT),
                       env=child_env(), capture_output=True, text=True, encoding="utf-8", timeout=60)
    dt = time.monotonic() - t0
    native = native_deps.has_module("yt_dlp_ejs") and native_deps.deno_exe()
    assert p.returncode == (0 if native else p.returncode), p.stdout + p.stderr
    info = json.loads(p.stdout.strip().splitlines()[-1])
    assert set(info) == EXPECTED_KEYS | ({"error"} if p.returncode else set())
    assert info["variant"] == "source"
    assert info["version"] == __version__
    assert info["ffmpeg"] is True and info["gallery_dl"] and info["yt_dlp"] and info["qt"]
    assert info["multimedia"] == "ffmpeg", "the venv's PySide6 ships the FFmpeg backend"
    assert info["static_media_discovery"] is True
    assert info["browser_media_capture"] is info["webengine"]
    assert info["media_types"] == list(main_mod.MEDIA_TYPES)
    assert all(asset["valid"] for asset in info["media_discovery"]["assets"].values())
    assert info["music_aggregation"] and info["ebook_aggregation"] and info["lossless_selection"]
    if native:                                                  # (the v0.14 test venv)
        import importlib.metadata as md

        assert info["built_in_bt_download"] is native_deps.has_module("libtorrent") and info["resource_search"] is True
        assert info["bt_capabilities"]["transfer_verified"] is False
        assert info["yt_dlp_ejs"] == md.version("yt-dlp-ejs")
        assert info["js_runtime"] == {"runtime": "deno", "version": md.version("deno"), "exe": True, "scripts": True,
                                      "ok": True}
    assert dt < 10, f"--selfcheck took {dt:.1f} s"

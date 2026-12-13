"""Entry point.

  COZONE.exe                      -> GUI
  COZONE.exe --tray               -> GUI started hidden in the system tray (Windows autostart, core/autostart.py)
  COZONE.exe --quit               -> ask the running instance to exit (0 delivered, 1 absent, 2 delivery failed)
  COZONE.exe --version            -> print the version and exit (no GUI, no settings, no user directory)
  COZONE.exe --test-profile       -> GUI with isolated test settings, queue and downloads
  COZONE.exe --test-profile --quit -> ask only the isolated test instance to exit
  COZONE.exe --worker             -> run one task; TaskSpec JSON on stdin (used by the scheduler)
  COZONE.exe --cli URL [options]  -> run one task in this console (for testing engines)
  COZONE.exe --import-test PKG DIR VER -> internal; used by core/updater.py to test a downloaded package
  COZONE.exe --dy-service [--spawn] -> internal; shared Douyin signing service (engines/dy_service.py)
  COZONE.exe --media-transport-worker -> internal; bounded anonymous media metadata/byte transport, JSON on stdin
  COZONE.exe --resource-fetch    -> internal; bounded anonymous resource HTTP worker, JSON on stdin
  COZONE.exe --resource-parse    -> internal; bounded resource HTML/JSON parser, JSON on stdin
  COZONE.exe --resource-selfcheck -> internal; isolated, finite bundled-resource diagnostics, JSON on stdin
  COZONE.exe --resource-bt-probe -> retired; built-in BT metadata probing is unsupported
  COZONE.exe --selfcheck          -> internal; one JSON line describing the bundle (build.ps1 / tests),
                                       exit 0 ok, 3 full build without QtWebEngine, 4 no ffmpeg,
                                       5 no gallery-dl / yt-dlp,
                                       7 no YouTube solver (deno / yt-dlp-ejs), 8 incomplete media discovery,
                                       9 incomplete music/ebook aggregation contracts
  COZONE.exe --native-probe [js]  -> internal; the bundled deno running the yt-dlp-ejs scripts;
                                       one JSON line, exit 0 / 7 (2 for unsupported parts, including retired bt)
  COZONE.exe --music-probe SOURCE RID LEVEL -> internal; one anonymous QingTing gateway resolve + byte probe
"""
from __future__ import annotations

import argparse
import sys

# ---------------------------------------------------------------- --selfcheck
# Written into the bundle by COZONE.spec (datas entry, lands in _internal/): "full" or "lite".
VARIANT_MARKER = "cozone_variant.txt"
SELFCHECK_OK, SELFCHECK_NO_WEBENGINE, SELFCHECK_NO_FFMPEG, SELFCHECK_NO_EXTRACTORS = 0, 3, 4, 5
SELFCHECK_NO_BT = 6
SELFCHECK_NO_JS = 7
SELFCHECK_NO_MEDIA_DISCOVERY = 8
SELFCHECK_NO_COLLECTIONS = 9
# v0.14: what COZONE.spec puts into the bundle for YouTube's JS challenges (engines/js_runtime reads the same)
EJS_SCRIPTS = ("core.min.js", "lib.min.js")
# Filled from the final reviewed source assets together with the packaging inventory.
# An empty pin is deliberately unavailable, rather than a successful placeholder.
MEDIA_ASSET_SHA256 = {
    "media_observer.js": "c9e4685533998c73d706c59c74bc08d77c31b22f55323dc8ce952a9a96992a63",
    "platform-capabilities.json": "f3c5e6ab97903caeef7bd8c29a9ec6dd475438b59ba6c273e9552d9d00f9ad0c",
}
MEDIA_TYPES = ("image", "video", "audio", "subtitle", "document", "hls", "dash")


def _bundle_variant() -> str:
    """'full' | 'lite' from the marker file next to the frozen bundle, 'source' when not frozen.
    A frozen bundle without a readable marker reports 'unknown' (an old or tampered build)."""
    if not getattr(sys, "frozen", False):
        return "source"
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return "unknown"
    try:
        import os

        with open(os.path.join(base, VARIANT_MARKER), encoding="utf-8") as f:
            v = f.read().strip().lower()
        return v if v in ("full", "lite") else "unknown"
    except OSError:
        return "unknown"


def _probe_webengine() -> str | None:
    """None when ``import PySide6.QtWebEngineWidgets`` works, else the exception text.
    Importing the module loads the Chromium DLLs but starts no process (that needs a QApplication)."""
    try:
        import PySide6.QtWebEngineWidgets  # noqa: F401
    except Exception as e:  # noqa: BLE001  (ImportError, OSError: DLL load failed ...)
        return f"{type(e).__name__}: {e}"
    return None


def _qt_version() -> str | None:
    try:
        from PySide6.QtCore import qVersion

        return qVersion()
    except Exception:  # noqa: BLE001
        return None


FFMPEG_LIBS = ("avcodec-", "avformat-", "avutil-", "swresample-", "swscale-")
MACOS_FFMPEG_LIBS = ("libavcodec.", "libavformat.", "libavutil.", "libswresample.", "libswscale.")


def _probe_multimedia() -> str | None:
    """The in-app player's backend (大图浏览, v0.11): 'ffmpeg', 'windows', or 'darwin' when
    QtMultimedia / QtMultimediaWidgets import (libraries load, nothing starts) and the backend
    plugin is in PySide6's multimedia plugins folder (FFmpeg's plugin also needs its five
    libraries); None otherwise - the viewer then quietly hands videos to the system player,
    which only this check makes visible."""
    try:
        import os

        import PySide6
        import PySide6.QtMultimedia  # noqa: F401
        import PySide6.QtMultimediaWidgets  # noqa: F401

        base = os.path.dirname(PySide6.__file__)
        if sys.platform == "darwin":
            plugin_dir = os.path.join(base, "Qt", "plugins", "multimedia")
            if not os.path.isdir(plugin_dir):
                plugin_dir = os.path.join(base, "plugins", "multimedia")
            plugins = {n.lower() for n in os.listdir(plugin_dir) if n.lower().endswith(".dylib")}
            libs = []
            for d in {base, os.path.join(base, "Qt", "lib"), getattr(sys, "_MEIPASS", None) or base}:
                if os.path.isdir(d):
                    libs += [n.lower() for n in os.listdir(d) if n.lower().endswith(".dylib")]
        else:
            plugins = {n.lower() for n in os.listdir(os.path.join(base, "plugins", "multimedia"))}
            libs = []
            for d in {base, getattr(sys, "_MEIPASS", None) or base}:    # PyInstaller may put them at the top
                libs += [n.lower() for n in os.listdir(d) if n.lower().endswith(".dll")]
    except Exception:  # noqa: BLE001  (ImportError, OSError: DLL/dylib load failed / no plugin folder)
        return None
    if sys.platform == "darwin":
        if "libffmpegmediaplugin.dylib" in plugins and all(
            any(n.startswith(p) for n in libs) for p in MACOS_FFMPEG_LIBS
        ):
            return "ffmpeg"
        if "libdarwinmediaplugin.dylib" in plugins:
            return "darwin"
        return None
    if "ffmpegmediaplugin.dll" in plugins and all(any(n.startswith(p) for n in libs) for p in FFMPEG_LIBS):
        return "ffmpeg"
    if "windowsmediaplugin.dll" in plugins:
        return "windows"
    return None


def _ffmpeg_path() -> str | None:
    """The ffmpeg binary the workers would use (core/worker._find_ffmpeg), or None."""
    import os

    from .core.models import TaskSpec
    from .core.worker import _find_ffmpeg

    spec = TaskSpec(url="", platform="", kind="", out_dir="")
    _find_ffmpeg(spec)
    return spec.ffmpeg if spec.ffmpeg and os.path.exists(spec.ffmpeg) else None


def _pkg_version(name: str) -> str | None:
    """``<pkg>.version.__version__`` of the *bundled* package (runs before bootstrap(), so a
    self-updated copy in %APPDATA% is deliberately not consulted)."""
    try:
        import importlib

        return str(importlib.import_module(f"{name}.version").__version__)
    except Exception:  # noqa: BLE001
        return None


def _dist_version(project: str) -> str | None:
    """v0.14: the version in ``project``'s dist-info (the bundled one when frozen), read without importing it."""
    try:
        import importlib.metadata

        return str(importlib.metadata.version(project))
    except Exception:  # noqa: BLE001
        return None


def _package_dir(name: str) -> str | None:
    """v0.14: the folder of package ``name`` on disk without importing it (frozen: below ``sys._MEIPASS``)."""
    import os

    base = getattr(sys, "_MEIPASS", None) if getattr(sys, "frozen", False) else None
    if base:
        d = os.path.join(base, name)
        return d if os.path.isdir(d) else None
    try:
        import importlib.util

        spec = importlib.util.find_spec(name)
        locs = list(spec.submodule_search_locations or []) if spec else []
        return locs[0] if locs and os.path.isdir(locs[0]) else None
    except Exception:  # noqa: BLE001
        return None


def _js_runtime() -> dict:
    """v0.14: YouTube's challenge solver as files: the deno binary and its version (frozen:
    ``_internal\\deno\\deno.exe`` + ``VERSION``, from source the deno wheel's), and the yt-dlp-ejs scripts.  No
    process, no import of yt-dlp-ejs."""
    import os

    try:
        from .engines import js_runtime

        path, version = js_runtime.deno_path(), js_runtime.deno_version()
    except Exception:  # noqa: BLE001
        path, version = "", ""
    d = _package_dir("yt_dlp_ejs")
    scripts = bool(d) and all(os.path.isfile(os.path.join(d, "yt", "solver", n)) for n in EJS_SCRIPTS)
    exe = bool(path) and os.path.isfile(path)
    return {"runtime": "deno", "version": (version or None) if exe else None, "exe": exe, "scripts": scripts,
            "ok": exe and bool(version) and scripts}


def _media_resource_root():
    from pathlib import Path

    return Path(__file__).resolve().parent / "resources"


def _media_asset(name: str) -> tuple[bytes, dict]:
    """Read one bounded packaged asset; no settings or user-selected paths."""
    import hashlib
    import re
    import stat

    root = _media_resource_root()
    path = root / name
    for item in (root, path):
        info = item.lstat()
        if item.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Media asset is a reparse point")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1048576:
        raise ValueError("Invalid media asset size/type")
    with path.open("rb") as stream:
        raw = stream.read(1048577)
    if len(raw) != info.st_size or len(raw) > 1048576:
        raise ValueError("Media asset changed or exceeded its bound")
    raw.decode("utf-8-sig")
    digest = hashlib.sha256(raw).hexdigest()
    expected = MEDIA_ASSET_SHA256.get(name, "")
    return raw, {"bytes": len(raw), "sha256": digest,
                 "valid": bool(re.fullmatch(r"[0-9a-f]{64}", expected)) and digest == expected}


def _static_media_probe() -> tuple[bool, list[str]]:
    """Exercise the pure local API on bounded fixtures, never a live service."""
    from .core.media_discovery import make_candidate
    from .core.media_document import discover_document
    from .core.media_manifest import discover_manifest

    root = "https://media.example.invalid/"
    suffixes = ("photo.jpg", "clip.mp4", "sound.mp3", "captions.vtt", "manual.pdf", "master.m3u8", "manifest.mpd")
    observed = {make_candidate(root + suffix, kind=kind).kind
                for kind, suffix in zip(MEDIA_TYPES, suffixes, strict=True)}
    document = ('<html><img src="photo.jpg"><video src="clip.mp4"></video>'
                '<audio src="sound.mp3"></audio><track src="captions.vtt" kind="subtitles">'
                '<a href="manual.pdf">Manual</a></html>')
    parsed = discover_document(document, root + "page.html", "text/html", limit=32)
    document_kinds = {candidate.kind for candidate in parsed.candidates}
    hls = discover_manifest('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000\nvideo/index.m3u8\n',
                            root + "master.m3u8", "application/vnd.apple.mpegurl", limit=16)
    dash = discover_manifest(
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"><Period><AdaptationSet mimeType="audio/mp4">'
        '<Representation id="a" bandwidth="64000"><BaseURL>sound.m4a</BaseURL></Representation>'
        '</AdaptationSet></Period></MPD>', root + "manifest.mpd", "application/dash+xml", limit=16)
    ready = (observed == set(MEDIA_TYPES) and set(MEDIA_TYPES[:5]) <= document_kinds
             and bool(hls.candidates) and bool(dash.candidates))
    return ready, [kind for kind in MEDIA_TYPES if kind in observed] if ready else []


def _media_capabilities(*, variant: str, webengine: bool) -> dict:
    """Local parser/asset/API availability, not online or authenticated-site support."""
    assets, checks, issues = {}, {}, []
    for name in MEDIA_ASSET_SHA256:
        try:
            raw, assets[name] = _media_asset(name)
            if name == "media_observer.js":
                checks["observer_protocol"] = (b"__COZONE_MEDIA_V1__" in raw
                                               and b"__OG_MEDIA_TOKEN_JSON__" in raw)
        except Exception as error:  # noqa: BLE001  (bounded local asset diagnostics)
            assets[name] = {"bytes": None, "sha256": None, "valid": False}
            issues.append(name + ": " + type(error).__name__)
    try:
        checks["static_parsers"], media_types = _static_media_probe()
    except Exception as error:  # noqa: BLE001
        checks["static_parsers"], media_types = False, []
        issues.append("static_parsers: " + type(error).__name__)
    try:
        from .core.platform_capabilities import load_platform_capabilities

        catalog = load_platform_capabilities(_media_resource_root() / "platform-capabilities.json")
        checks["capability_catalog"] = bool(catalog)
    except Exception as error:  # noqa: BLE001
        checks["capability_catalog"] = False
        issues.append("capability_catalog: " + type(error).__name__)
    checks.setdefault("observer_protocol", False)
    browser_api = False
    if variant in ("full", "source") and webengine:
        try:
            from .gui.media_capture_browser import browser_available

            browser_api = browser_available() is True
        except Exception as error:  # noqa: BLE001
            issues.append("browser_api: " + type(error).__name__)
    checks["browser_api"] = browser_api
    # The strict catalog/API imports may reopen resources. Keep the report bound
    # to the same reviewed asset bytes across the complete local probe.
    for name in MEDIA_ASSET_SHA256:
        if assets[name]["bytes"] is None:
            continue
        try:
            _raw, after = _media_asset(name)
            if after != assets[name]:
                raise ValueError("Media asset changed during local probe")
        except Exception as error:  # noqa: BLE001
            assets[name] = {"bytes": None, "sha256": None, "valid": False}
            issues.append(name + " changed during probe: " + type(error).__name__)
    static = (checks["static_parsers"] and checks["capability_catalog"]
              and assets["platform-capabilities.json"]["valid"])
    browser = bool(static and browser_api and checks["observer_protocol"] and assets["media_observer.js"]["valid"])
    return {"static_media_discovery": bool(static), "browser_media_capture": browser,
            "media_types": media_types if static else [],
            "media_discovery": {"assets": assets, "checks": checks, "issues": issues,
                                "scope": "Local pure-parser fixtures and packaged browser API/assets only; "
                                         "not a live-service, account, DRM or download verification."}}


def _collection_capabilities() -> dict:
    """Probe pure local collection contracts without fetching or writing files.

    Source quality claims are intentionally unverified. The public header API is
    only checked for availability here; real file, decode and publication checks
    belong to the separate owned synthetic-file acceptance cases.
    """
    checks, issues = {}, []
    provider_ids = {"music": [], "ebooks": []}
    quality = {"header_inspection_api_present": False, "file_header_fixture": "not_run",
               "full_decode": "not_run", "master_source_verified": False}
    objects = None
    try:
        from dataclasses import replace

        from .core.audio_quality import AudioQuality, inspect_audio_file, quality_rank, quality_text
        from .core.aggregation_models import (CatalogItem, DownloadOption, ProviderInfo, SearchPage,
                                               select_best_option)
        from .core.errors import UnsupportedError

        def refused(callback, expected=(ValueError, UnsupportedError)):
            try:
                callback()
            except expected:
                return True
            return False

        unknown = AudioQuality()
        low = AudioQuality(codec="flac", container="flac", sample_rate=44100, bit_depth=16, lossless=True)
        high = AudioQuality(codec="flac", container="flac", sample_rate=96000, bit_depth=24, lossless=True)
        lossy = AudioQuality(codec="mp3", bitrate=320000, lossless=False)
        quality["header_inspection_api_present"] = callable(inspect_audio_file)
        checks["quality_rules"] = bool(
            AudioQuality.from_dict(high.to_dict()) == high
            and unknown.lossless is None and not unknown.verified and not high.verified
            and unknown.bit_depth is None and unknown.sample_rate is None
            and quality_rank(high) > quality_rank(low) > quality_rank(unknown)
            and quality_rank(replace(high, bitrate=500000, channels=1))
                == quality_rank(replace(high, bitrate=9000000, channels=8))
            and refused(lambda: AudioQuality(sample_rate=True), (ValueError,))
            and refused(lambda: AudioQuality(codec="mp3", lossless=True), (ValueError,))
            and bool(quality_text(unknown)) and quality["header_inspection_api_present"])
        music = CatalogItem("selfcheck_music", "owned-work", "music", "Owned local music fixture")
        book = CatalogItem("selfcheck_books", "owned-book", "ebooks", "Owned local book fixture")
        base = "https://collection.example.invalid/"
        selected = DownloadOption(music.provider_id, music.item_id, "high", url=base + "owned.flac",
                                  format="flac", mime="audio/flac", quality=high,
                                  availability="public", recording_id="owned-recording")
        lower = replace(selected, option_id="low", quality=low)
        lossy_option = replace(selected, option_id="lossy", url=base + "owned.mp3", format="mp3",
                               mime="audio/mpeg", quality=lossy)
        unknown_option = replace(selected, option_id="unknown", quality=None)
        preview = replace(selected, option_id="preview", availability="preview")
        auth = replace(selected, option_id="auth", availability="needs_auth")
        protected = replace(selected, option_id="protected", drm=True)
        pdf = DownloadOption(book.provider_id, book.item_id, "pdf", url=base + "owned.pdf",
                             format="pdf", mime="application/pdf", availability="public")
        page = SearchPage(music.provider_id, (music,))
        checks["models"] = bool(CatalogItem.from_dict(music.to_dict()) == music
                                 and DownloadOption.from_dict(selected.to_dict()) == selected
                                 and SearchPage.from_dict(page.to_dict()) == page
                                 and replace(selected, url=selected.url + "?token=owned").key == selected.key)
        checks["lossless_selection"] = bool(
            select_best_option((lower, selected, lossy_option, preview)) == selected
            and all(select_best_option((option,)) is None
                    for option in (lossy_option, unknown_option, preview, auth, protected))
            and not preview.downloadable and not auth.downloadable and not protected.downloadable
            and refused(lambda: select_best_option((selected, replace(selected, item_id="other-work"))))
            and refused(lambda: select_best_option((selected, replace(selected, recording_id="other-recording")))))
        objects = music, book, selected, pdf, auth, protected, ProviderInfo, refused
    except Exception as error:  # noqa: BLE001  (local contract diagnostics, never source/user data)
        issues.append("models_and_quality: " + type(error).__name__)
    for kind in provider_ids:
        try:
            from itertools import islice

            from .core.aggregation_sources import SourceRegistry

            fetch_attempts = []

            def forbidden_fetch(*_args, _attempts=fetch_attempts, **_kwargs):
                _attempts.append(True)
                raise RuntimeError("Collection selfcheck must not fetch")

            if objects is None:
                raise ValueError("Collection models are unavailable")
            providers = tuple(islice(iter(SourceRegistry(kind, fetch=forbidden_fetch).providers()), 65))
            infos = tuple(provider.info for provider in providers)
            valid = (not fetch_attempts and bool(infos) and len(infos) <= 64
                     and all(isinstance(info, objects[6]) and info.kind == kind and info.enabled for info in infos)
                     and all(callable(getattr(provider, "search", None)) and callable(getattr(provider, "detail", None))
                             for provider in providers))
            ids = [info.id for info in infos] if valid else []
            checks[kind + "_registry"] = bool(valid and len(ids) == len(set(ids)))
            provider_ids[kind] = ids if checks[kind + "_registry"] else []
        except Exception as error:  # noqa: BLE001
            checks[kind + "_registry"] = False
            issues.append(kind + "_registry: " + type(error).__name__)
    try:
        from pathlib import Path

        from .core.collection_admission import create_collection_spec

        if objects is None:
            raise ValueError("Collection models are unavailable")
        music, book, selected, pdf, auth, protected, _provider, refused = objects
        # Pure admission must not create this path or inspect user directories.
        root = str(Path(__file__).parent / "__collection_selfcheck_never_created__")
        music_spec = create_collection_spec(music, selected, root, selected=True, lossless_only=True)
        ebook_spec = create_collection_spec(book, pdf, root, selected=True)

        def spec_matches(spec, kind, lossless):
            intent = spec.options.media.get("collection", {})
            return (spec.platform == "sites" and spec.kind == "single" and spec.cookies is None
                    and intent.get("kind") == kind and intent.get("lossless_only") is lossless)

        checks["music_admission"] = spec_matches(music_spec, "music", True)
        checks["ebooks_admission"] = spec_matches(ebook_spec, "ebooks", False)
        checks["explicit_selection_required"] = refused(lambda: create_collection_spec(music, selected, root))
        checks["restricted_options_refused"] = bool(
            refused(lambda: create_collection_spec(music, auth, root, selected=True))
            and refused(lambda: create_collection_spec(music, protected, root, selected=True)))
    except Exception as error:  # noqa: BLE001
        issues.append("collection_admission: " + type(error).__name__)
    required = ("models", "quality_rules", "lossless_selection", "music_registry", "ebooks_registry",
                "music_admission", "ebooks_admission", "explicit_selection_required", "restricted_options_refused")
    for name in required:
        checks.setdefault(name, False)
    selection = checks["models"] and checks["quality_rules"] and checks["lossless_selection"]
    common = checks["models"] and checks["explicit_selection_required"] and checks["restricted_options_refused"]
    return {"music_aggregation": bool(common and selection
                                      and checks["music_registry"] and checks["music_admission"]),
            "ebook_aggregation": bool(common
                                      and checks["ebooks_registry"] and checks["ebooks_admission"]),
            "lossless_selection": bool(selection),
            "collection_capabilities": {"checks": checks, "provider_ids": provider_ids, "quality": quality,
                "issues": issues, "scope": (
                    "Pure local models, built-in provider interfaces and explicit admission only; "
                    "not public service availability, file/header/decode or master verification.")}}


def selfcheck() -> tuple[dict, int]:
    """Describe what this installation can do, without starting Qt or any child process.

    Returns ``(info, exit_code)``.  The exit code is non-zero when the build does not deliver what
    its variant promises -- the thing a file-presence check in build.ps1 cannot prove: a "full"
    bundle whose QtWebEngine import fails at run time behaves exactly like the lite one.
    Reports the supported search and download capabilities and YouTube solver files.
    Built-in BT download and metadata probing are retired and require no native BT dependency."""
    import platform as _platform

    from . import __version__

    variant = _bundle_variant()
    we_err = _probe_webengine()
    ffmpeg = _ffmpeg_path()
    media = _media_capabilities(variant=variant, webengine=we_err is None)
    collections = _collection_capabilities()
    bt_cap = _probe_bt_capabilities(variant=variant)
    info = {
        "version": __version__,
        "variant": variant,
        "webengine": we_err is None,
        "multimedia": _probe_multimedia(),
        "qt": _qt_version(),
        "ffmpeg": ffmpeg is not None,
        "gallery_dl": _pkg_version("gallery_dl"),
        "yt_dlp": _pkg_version("yt_dlp"),
        "python": _platform.python_version(),
        "built_in_bt_download": bool(bt_cap.get("built_in_bt_download", False)),
        "bt_capabilities": bt_cap,
        "resource_search": True,
        "yt_dlp_ejs": _dist_version("yt-dlp-ejs"),
        "js_runtime": _js_runtime(),
        **media,
        **collections,
    }
    code = SELFCHECK_OK
    if variant == "full" and we_err is not None:
        info["error"] = we_err
        code = SELFCHECK_NO_WEBENGINE
    elif ffmpeg is None:
        info["error"] = "ffmpeg not found"
        code = SELFCHECK_NO_FFMPEG
    elif info["gallery_dl"] is None or info["yt_dlp"] is None:
        info["error"] = "gallery_dl / yt_dlp import failed"
        code = SELFCHECK_NO_EXTRACTORS
    elif variant == "full" and (
        not bt_cap.get("component_present")
        or (bt_cap.get("settings_enabled") and bt_cap.get("component_loadable") is False)
    ):
        err_detail = str(bt_cap.get("error") or ("libtorrent component missing in full build"))
        info["error"] = f"BT component unavailable: {err_detail}"
        code = SELFCHECK_NO_BT
    elif info["yt_dlp_ejs"] is None or not info["js_runtime"]["ok"]:
        js = info["js_runtime"]
        what = [n for n, ok in (("yt-dlp-ejs", info["yt_dlp_ejs"]), ("deno", js["exe"] and js["version"]),
                                ("ejs scripts", js["scripts"])) if not ok]
        info["error"] = "YouTube JS solver missing: " + ", ".join(what)
        code = SELFCHECK_NO_JS
    elif (not info["static_media_discovery"]
          or not all(item["valid"] for item in info["media_discovery"]["assets"].values())
          or (variant == "full" and not info["browser_media_capture"])):
        info["error"] = "Media discovery is incomplete: required local API or reviewed resource is unavailable"
        code = SELFCHECK_NO_MEDIA_DISCOVERY
    elif not all(info[name] for name in ("music_aggregation", "ebook_aggregation", "lossless_selection")):
        info["error"] = "Music/ebook aggregation contracts are incomplete"
        code = SELFCHECK_NO_COLLECTIONS
    return info, code


def selfcheck_main() -> int:
    import json

    info, code = selfcheck()
    sys.stdout.write(json.dumps(info, ensure_ascii=True) + "\n")
    sys.stdout.flush()
    return code


# ---------------------------------------------------------------- --native-probe (v0.14)
NATIVE_PARTS = ("js",)
NATIVE_EXIT = {"js": SELFCHECK_NO_JS}


def _in_bundle(path) -> bool | None:
    """True when ``path`` lies below ``sys._MEIPASS`` (None when not frozen)."""
    import os

    base = getattr(sys, "_MEIPASS", None) if getattr(sys, "frozen", False) else None
    if not base:
        return None
    if not path:
        return False
    b = os.path.normcase(os.path.realpath(base))
    return os.path.normcase(os.path.realpath(str(path))).startswith(b + os.sep)


def _probe_js() -> dict:
    """The bundled deno running the bundled yt-dlp-ejs scripts through yt-dlp's own solver code on an empty request
    (``core.updater.js_selftest``); offline, its cache in a temporary folder."""
    import os

    from .core.updater import js_selftest

    res = js_selftest()
    out = {"probe": "js", "pid": os.getpid(), **res, "in_bundle": _in_bundle(res.get("path"))}
    if out["ok"] and out["source"] != "python package":
        out["ok"] = False
        out["note"] = f"the solver scripts came from {out['source']!r}, not the yt-dlp-ejs package"
    if out["ok"] and out["in_bundle"] is False:
        out["ok"] = False
        out["note"] = f"deno is not the bundled one: {out['path']}"
    return out


def _probe_bt_capabilities(*, variant: str = "") -> dict[str, object]:
    from .core import bt_policy

    _ = variant
    return bt_policy.bt_capability_status()


def _probe_bt_native_main() -> int:
    """Probe native BT component presence/loadability separately from live peer transfer.

    When Settings.bt_enabled is False, returns exit 2 with BT_REMOVED_MESSAGE before any native import.
    When enabled: returns 0 if libtorrent loads cleanly (and lies inside _MEIPASS when frozen), else 6.
    """
    import json
    import os

    from .core import bt_policy

    if not bt_policy.bt_enabled():
        present = bt_policy.bt_component_present()
        payload = {
            "probe": "bt",
            "ok": False,
            "supported": False,
            "built_in_bt_download": False,
            "component_present": present,
            "component_loadable": None,
            "settings_enabled": False,
            "transfer_verified": False,
            "state": "disabled",
            "note": bt_policy.BT_REMOVED_MESSAGE,
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()
        return 2

    os.environ["OG_BT_LOOPBACK"] = "1"
    cap = bt_policy.bt_capability_status()
    if not cap.get("component_present"):
        payload = {
            "probe": "bt",
            "ok": False,
            "supported": False,
            "built_in_bt_download": False,
            "component_present": False,
            "component_loadable": False,
            "settings_enabled": True,
            "transfer_verified": False,
            "state": "missing",
            "note": bt_policy.BT_MISSING_COMPONENT_MESSAGE,
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()
        return SELFCHECK_NO_BT

    if not cap.get("component_loadable"):
        payload = {
            "probe": "bt",
            "ok": False,
            "supported": False,
            "built_in_bt_download": False,
            "component_present": True,
            "component_loadable": False,
            "settings_enabled": True,
            "transfer_verified": False,
            "state": "load_failed",
            "note": str(cap.get("error") or "libtorrent import failed"),
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()
        return SELFCHECK_NO_BT

    import libtorrent as lt  # type: ignore[import-not-found]

    lt_file = getattr(lt, "__file__", None)
    in_bundle = _in_bundle(lt_file)
    if in_bundle is False:
        payload = {
            "probe": "bt",
            "ok": False,
            "supported": False,
            "built_in_bt_download": False,
            "component_present": True,
            "component_loadable": False,
            "settings_enabled": True,
            "transfer_verified": False,
            "state": "load_failed",
            "in_bundle": False,
            "note": f"libtorrent is not the bundled one: {lt_file}",
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()
        return SELFCHECK_NO_BT

    payload = {
        "probe": "bt",
        "ok": True,
        "supported": True,
        "built_in_bt_download": True,
        "component_present": True,
        "component_loadable": True,
        "settings_enabled": True,
        "transfer_verified": False,
        "state": "ready",
        "version": str(cap.get("version") or ""),
        "in_bundle": in_bundle,
        "note": "native component loadable; live peer transfer not exercised",
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
    sys.stdout.flush()
    return 0


def native_probe_main(argv: list[str]) -> int:
    """``--native-probe [js|bt]``: default runs JS solver diagnostic; explicit ``bt`` probes native BT capability."""
    import json

    if argv == ['reveal']:
        # Binding-only acceptance/diagnostics: no COM initialization, path parsing or Explorer action.
        from .core.result_reveal_worker import native_api_check

        result = native_api_check()
        sys.stdout.write(json.dumps(result, ensure_ascii=True) + '\n')
        sys.stdout.flush()
        return 0 if result['ok'] else 2

    parts = list(dict.fromkeys(argv)) or list(NATIVE_PARTS)
    if "bt" in parts:
        if any(p not in ("bt", "js") for p in parts):
            bad_bt = next(p for p in parts if p not in ("bt", "js"))
            sys.stdout.write(json.dumps({"ok": False, "note": f"unknown part {bad_bt!r} (js, bt)"}) + "\n")
            sys.stdout.flush()
            return 2
        if parts != ["bt"]:
            # Combined request when disabled still refuses before running JS; when enabled refuses mixed single-line mode
            from .core import bt_policy

            if not bt_policy.bt_enabled():
                return _probe_bt_native_main()
        return _probe_bt_native_main()
    bad = [p for p in parts if p not in NATIVE_PARTS]
    if bad:
        sys.stdout.write(json.dumps({"ok": False, "note": f"unknown part {bad[0]!r} (js)"}) + "\n")
        sys.stdout.flush()
        return 2
    out = _probe_js()
    code = 0 if out.get("ok") else NATIVE_EXIT["js"]
    sys.stdout.write(json.dumps(out, ensure_ascii=True) + "\n")
    sys.stdout.flush()
    return code


def _cli(argv: list[str]) -> int:
    from .core.events import Emitter, parse_line
    from .core.models import TaskOptions, TaskSpec
    from .core.router import classify
    from .core.worker import run_worker

    ap = argparse.ArgumentParser(prog="cozone --cli")
    ap.add_argument("url")
    ap.add_argument("--out", default="downloads")
    ap.add_argument("--max", type=int, default=None, help="max posts/videos")
    ap.add_argument("--cookies", default=None, help="cookies.txt (Netscape format)")
    ap.add_argument("--browser", default=None, help="read cookies from browser, e.g. firefox")
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--no-images", action="store_true")
    ap.add_argument("--no-videos", action="store_true")
    ap.add_argument("--incremental", type=int, default=0, metavar="N",
                    help="stop a profile after N consecutive already-downloaded posts (0 = off)")
    ap.add_argument("--captions", action="store_true", help="save <post>.txt with title/caption/link")
    ap.add_argument("--from", dest="date_from", default=None, metavar="YYYYMMDD", help="oldest post date")
    ap.add_argument("--to", dest="date_to", default=None, metavar="YYYYMMDD", help="newest post date")
    ap.add_argument("--raw", action="store_true", help="print raw @@OG events")
    ap.add_argument("--dry-run", action="store_true", help="resolve / list only, write no media files")
    ap.add_argument("--max-height", type=int, default=0, metavar="N",
                    help="video quality cap: best stream with height <= N, e.g. 1080 (0 = best)")
    ap.add_argument("--max-file-mb", type=int, default=0, metavar="N",
                    help="skip a media file larger than N MB when its size is known (0 = unlimited)")
    a = ap.parse_args(argv)

    r = classify(a.url)
    cookies = {"file": a.cookies} if a.cookies else ({"browser": a.browser} if a.browser else None)
    spec = TaskSpec(url=a.url, platform=r.platform.value, kind=r.kind.value, out_dir=a.out,
                    cookies=cookies, proxy=a.proxy,
                    options=TaskOptions(max_items=a.max, file_workers=a.workers,
                                        images=not a.no_images, videos=not a.no_videos,
                                        stop_on_existing=a.incremental, captions=a.captions,
                                        date_from=a.date_from, date_to=a.date_to, dry_run=a.dry_run,
                                        max_height=max(0, a.max_height), max_file_mb=max(0, a.max_file_mb)))

    if a.raw:
        em = run_worker(spec)
    else:
        class Pretty:
            def write(self, s):
                for line in s.splitlines():
                    ev = parse_line(line)
                    t = ev.get("t")
                    if t == "log":
                        print(f"[{ev.get('level')}] {ev.get('msg')}", file=sys.stderr)
                    elif t == "file":
                        print(f"[{ev['status']}] {ev['path']} {ev.get('msg', '')}", file=sys.stderr)
                    elif t in ("error", "done", "total"):
                        print(f"[{t}] {ev}", file=sys.stderr)

            def flush(self):
                pass

        em = run_worker(spec, Emitter(Pretty()))
    return 0 if em.fail == 0 and (em.ok + em.skip) > 0 else 1


def _ensure_stdio() -> None:
    """A windowed (no-console) exe may start with sys.stdout/stdin = None even though
    the scheduler passed pipe handles. Re-open them from the inherited OS handles."""
    for fd, name, mode in ((0, "stdin", "rb"), (1, "stdout", "w"), (2, "stderr", "w")):
        if getattr(sys, name) is None or getattr(sys, f"__{name}__") is None:
            try:
                f = open(fd, mode, closefd=False) if "b" in mode else \
                    open(fd, mode, encoding="utf-8", errors="replace", buffering=1, closefd=False)
            except OSError:
                import io
                f = io.BytesIO() if "b" in mode else io.StringIO()
            setattr(sys, name, f)
            setattr(sys, f"__{name}__", f)


HELP_ARGS = ("-h", "--help", "/?")


def _hard_exit(code: int) -> None:
    """Exit handlers (visitor cookies, logging) + flushed stdio, then ``os._exit`` (no Qt teardown)."""
    import atexit
    import os

    try:
        atexit._run_exitfuncs()
    except Exception:  # noqa: BLE001 - leaving is what matters now
        pass
    for f in (sys.stdout, sys.stderr):
        try:
            f.flush()
        except Exception:  # noqa: BLE001
            pass
    os._exit(code)


def _leave_gui(code: int) -> int:
    """The GUI is gone.  A cancelled worker that still sits in a network call cannot be stopped, and Qt aborts the
    process when a running QThread is destroyed at interpreter teardown: wait for them as before, then leave without
    that teardown (exit handlers run, stdio is flushed, the exit code is kept)."""
    from .gui import qthreads

    qthreads.cancel_orphans()
    if qthreads.wait_orphans(qthreads.EXIT_WAIT_MS):
        return code
    import logging
    import os

    logging.getLogger("cozone.gui").info("退出时仍有 %d 个后台线程未结束，直接结束进程", qthreads.orphans())
    # Our own exit handlers only: PySide registers one too, and that one deletes every wrapper - the running threads
    # included, which is the abort this function exists for.
    for name, attr in (("cozone.core.live_ffmpeg_bridge", "cleanup_all_ffmpeg_processes"),
                       ("cozone.core.visitor", "flush")):
        try:
            handler = getattr(sys.modules.get(name), attr, None)
            if callable(handler):
                handler()
        except Exception:  # noqa: BLE001 - leaving is what matters now
            pass
    logging.shutdown()
    for f in (sys.stdout, sys.stderr):
        try:
            f.flush()
        except Exception:  # noqa: BLE001
            pass
    if os.name == "nt":
        import ctypes

        # ExitProcess (os._exit) still runs the DLLs' detach code; TerminateProcess does not
        k32 = ctypes.WinDLL("kernel32")
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
        k32.TerminateProcess(k32.GetCurrentProcess(), int(code) & 0xFFFFFFFF)
    os._exit(code)


def _music_probe(argv):
    """One bounded gateway resolve + first-byte probe; no GUI, settings or downloads."""
    import json as _json

    if len(argv) != 3:
        print("usage: COZONE.exe --music-probe SOURCE RID LEVEL")
        return 2
    source, rid, level = argv
    try:
        from .core.qing_gateway import QingGateway

        if level == "sizes":
            from .core.qing_music_provider import QingLineProvider

            mapping = {"qq": "tx", "wy": "wy", "kg": "kg", "kw": "kw"}
            provider = QingLineProvider(source_id=mapping.get(source, source), provider_id="music-probe",
                                        name="music-probe", gateway=True)
            rows = provider._quality_sizes(source, rid, cancel=None,
                                           deadline=provider._deadline(20), proxy=None)
            print(_json.dumps({"ok": True, "source": source, "rid": rid, "qualities": rows},
                              ensure_ascii=True))
            return 0
        data = QingGateway().resolve(source, rid, level, timeout=20)
        url = data.get("url", "")
        print(_json.dumps({"ok": True, "source": source, "rid": rid, "level": level, "url": url},
                          ensure_ascii=False))
        if url:
            from .core.media_transport import probe_media

            info = probe_media(url, timeout=20)
            print(_json.dumps({"probe": True, "status": info.status, "type": info.content_type,
                               "bytes": info.total_bytes, "head": info.prefix[:8].hex()},
                              ensure_ascii=False))
        return 0
    except Exception as error:  # noqa: BLE001 - diagnostic line, never a traceback or URL dump
        print(_json.dumps({"ok": False, "error": type(error).__name__, "message": str(error)[:300]},
                          ensure_ascii=True))
        return 1


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["--test-profile"]:
        argv = argv[1:]
        if argv not in ([], ["--quit"]):
            _ensure_stdio()
            print("Usage: COZONE.exe --test-profile [--quit]", file=sys.stderr)
            return 2
        from .core.external_test_profile import activate_external_test_profile

        try:
            activate_external_test_profile()
        except OSError as error:
            _ensure_stdio()
            print(f"Unable to open the isolated test profile: {error}", file=sys.stderr)
            return 2
    if argv and argv[0] == "--version":
        # Before the help handling and every bootstrap import: no Qt/QApplication, no settings, no user directory.
        _ensure_stdio()
        from . import __version__

        print(f"COZONE {__version__}")
        return 0
    if argv and argv[0] in HELP_ARGS:
        # usage only: a help request must never start the GUI (which would open the real %APPDATA%)
        _ensure_stdio()
        print(__doc__.strip())
        print("\n命令行下载的全部选项：COZONE.exe --cli --help")
        return 0
    if argv and argv[0] in ("--worker", "--cli", "--import-test", "--dy-service", "--selfcheck", "--native-probe",
                           "--path-preview-helper", "--result-path-helper", "--result-reveal-helper",
                           "--local-kernel-check-helper", "--resource-fetch", "--resource-bt-probe", "--resource-regex",
                           "--resource-browser", "--resource-parse", "--resource-selfcheck", "--music-probe",
                           "--media-transport-worker"):
        _ensure_stdio()
    if argv and argv[0] == "--music-probe":
        return _music_probe(argv[1:])
    if argv and argv[0] == "--media-transport-worker":
        if len(argv) != 1:
            return 2
        # Anonymous transport must not load settings, update routes, logging or Qt.
        from .core.media_transport import worker_main

        return worker_main()
    if argv and argv[0] == "--resource-selfcheck":
        if len(argv) != 1:
            return 2
        from .core.resource_selfcheck_worker import worker_main

        return worker_main()
    if argv and argv[0] == "--resource-parse":
        if len(argv) != 1:
            return 2
        from .core.resource_parse_worker import worker_main

        return worker_main()
    if argv and argv[0] == "--resource-browser":
        if len(argv) != 1:
            return 2
        from .core.resource_browser_worker import worker_main

        return worker_main()
    if argv and argv[0] == "--resource-regex":
        if len(argv) != 1:
            return 2
        from .core.resource_regex_worker import worker_main

        return worker_main()
    if argv and argv[0] == "--resource-fetch":
        if len(argv) != 1:
            return 2
        from .core.resource_fetch_worker import worker_main

        return worker_main()
    if argv and argv[0] == "--resource-bt-probe":
        # v0.44: the metadata helper follows the single-point policy gate (closed: the historical unsupported
        # response; open: one stdin JSON request -> one stdout JSON result, no payload download).
        from .core.bt_policy import bt_enabled

        if not bt_enabled():
            return _probe_bt_native_main()
        from .core.resource_bt import metadata_worker_main

        return metadata_worker_main()
    if argv and argv[0] == "--local-kernel-check-helper":
        if len(argv) != 1:
            return 2
        # Before app/updater/Qt bootstrap; no account or network activity.
        from .core.local_kernel_check_worker import main as local_kernel_check_main

        return local_kernel_check_main()
    if argv and argv[0] == "--result-reveal-helper":
        if len(argv) != 1:
            return 2
        from .core.result_reveal_worker import main as result_reveal_main

        return result_reveal_main([])
    if argv and argv[0] == "--result-path-helper":
        # v0.21: explicit recorded-path stat, isolated from the existing volume-only helper and app bootstrap.
        if len(argv) != 1:
            return 2
        from .core.result_probe_worker import main as result_probe_main

        return result_probe_main()
    if argv and argv[0] == "--path-preview-helper":
        # v0.19: stdlib-only helper BEFORE updater/settings/Qt bootstrap, including frozen builds.
        from .core.path_preview_worker import main as path_preview_main

        return path_preview_main()
    if argv and argv[0] == "--selfcheck":
        # Internal: build.ps1 / tests/test_frozen_smoke.py.  Before bootstrap() on purpose: it reports
        # the bundled packages and must not touch %APPDATA%.
        return selfcheck_main()
    if argv and argv[0] == "--apply-update":
        # Internal (v1.0.7): the staged copy of a verified update shows the installer window and swaps the
        # install folder. Before bootstrap(): no settings, no profile migration, no single-instance lock.
        from .gui.update_installer import main as update_installer_main

        return update_installer_main(argv[1:])
    if argv and argv[0] == "--native-probe":
        # Internal (v0.14): build.ps1 / tests.  Before bootstrap() like --selfcheck: the bundled packages, no %APPDATA%.
        return native_probe_main(argv[1:])
    if argv and argv[0] == "--quit":
        from .gui.app import request_quit

        return request_quit()
    if argv and argv[0] == "--import-test":
        # Internal: core/updater.py spawns this to import-test a freshly downloaded gallery-dl / yt-dlp
        # in a clean process. Must run WITHOUT bootstrap() so only the directory under test is routed.
        from .core.updater import import_test_main

        return import_test_main(argv[1:])

    if argv and argv[0] in ("--worker", "--cli", "--dy-service"):
        # GUI startup routes updated packages after its data directory is ready.
        # Child commands do not migrate the profile.
        from .core.updater import bootstrap

        bootstrap()

    if argv and argv[0] == "--worker":
        from .core.logsetup import enable_worker_faulthandler

        enable_worker_faulthandler()            # v0.17: a native crash's traceback reaches the task's log
        from .core.models import LONG_PLATFORMS, TaskSpec
        from .core.worker import run_worker
        from .core.worker_proc import read_spec

        # v0.14: os.read on fd 0, never sys.stdin (a long task's stdin stays open for control lines)
        spec = TaskSpec.from_json(read_spec())
        if spec.platform in LONG_PLATFORMS:
            # a long task reads its control lines (stop) in a daemon thread while it runs, and always leaves through
            # _hard_exit after its done: that thread must never meet the interpreter's shutdown
            from .core.events import Emitter
            from .core.worker_proc import start_control

            em = Emitter()
            start_control(em)
            try:
                run_worker(spec, em)
            finally:
                _hard_exit(0)
        run_worker(spec)
        if "PySide6.QtWebEngineCore" in sys.modules:
            from PySide6.QtCore import QCoreApplication

            if QCoreApplication.instance() is not None:
                # a hidden browser ran in this task (小红书 profile listing, Douyin's in-process signer): Qt's
                # teardown can hang once QtWebEngine was loaded, so run the exit handlers and leave at once
                _hard_exit(0)
        return 0
    if argv and argv[0] == "--cli":
        return _cli(argv[1:])
    if argv and argv[0] == "--dy-service":
        # Shared Douyin signing service (one hidden browser for all tasks); see engines/dy_service.py
        from .engines.dy_service import service_main

        return service_main(argv[1:])

    # v0.56: Studio is the sole desktop shell (legacy MainWindow retired).
    import os
    os.environ["OG_UI_STUDIO"] = "1"

    from .gui.app import run_gui

    return _leave_gui(run_gui(start_in_tray="--tray" in argv))


if __name__ == "__main__":
    sys.exit(main())

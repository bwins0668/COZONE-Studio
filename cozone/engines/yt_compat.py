"""The yt-dlp internals the YouTube engine relies on (v0.14; the contract's table, kept by the YouTube group).

``NAMES`` uses the format of ``engines/gdl_compat.py`` (``"Class.attr"`` paths inside a module, checked with
``hasattr``; nothing of yt-dlp is copied here).  ``TEXTS`` are words the engine depends on that are no attribute -
an extractor argument it passes, messages it reads in yt-dlp's log - checked in the module's source where the source
can be read (a downloaded kernel; the frozen bundle has none, so there they are not checked).
``gdl_compat`` merges ``NAMES`` into ``TABLES["yt_dlp"]`` and :func:`missing_texts` into ``missing("yt_dlp")``, so
``core.updater``'s import test refuses a yt-dlp version that lacks one - for B站 as well: only what the code really
uses is listed.

What they are for:
* listing (``yt_listing``): ``extract_info(url, process=False)`` hands back the lazy flat entries of a channel tab /
  playlist (``YoutubeTabBaseInfoExtractor._entries`` pages them; ``_real_extract`` would be a weak check, it is
  inherited), ``youtube:raise_incomplete_data`` turns a page without continuation into an error
  (``_extract_response``), the 「feed looping」 end is caught by wrapping the tab extractor instance's ``write_debug``;
* videos (``youtube_engine``): ``extract_info(process=False)`` / ``process_ie_result`` / ``prepare_filename`` of the
  ``YoutubeIE`` result, the per-video solve-failure warnings (``TEXTS``, through ``report_warning``), yt-dlp's own
  look at deno before the first request (``YoutubeDL._js_runtimes`` -> ``JsRuntimeInfo.supported``);
* the solver (``js_runtime``): ``DenoJsRuntime.MIN_SUPPORTED_VERSION``, the ejs pairing (``vendor._info.VERSION`` /
  ``HASHES``, ``yt_dlp.dependencies.yt_dlp_ejs``), ``version_tuple``, the deno provider's environment
  (``DenoJCP._get_env_options`` passes DENO_DIR on) and the jsc director the kernel update's offline solver run
  starts (``core.updater.js_selftest``; ``gdl_compat.JS_SELFTEST`` lists everything that run uses).

Also here (contract C5): where YouTube runs keep their caches - yt-dlp's ``cachedir`` and deno's ``DENO_DIR`` in
``%APPDATA%\\COZONE\\cache`` (never ``%USERPROFILE%\\.cache``) - and deno's environment (no update check).  The
engine applies them to YouTube runs only (it is the worker process of one task).  ``pace_file``: the record of the
last video extraction every YouTube worker shares (the wait between videos across tasks).
"""
from __future__ import annotations

import importlib
import os

NAMES: dict[str, tuple[str, ...]] = {
    "yt_dlp": ("YoutubeDL.extract_info", "YoutubeDL.process_ie_result", "YoutubeDL.prepare_filename",
               "YoutubeDL.get_info_extractor", "YoutubeDL._js_runtimes"),
    "yt_dlp.utils": ("version_tuple",),
    "yt_dlp.utils._jsruntime": ("DenoJsRuntime", "DenoJsRuntime.MIN_SUPPORTED_VERSION", "JsRuntimeInfo.supported"),
    "yt_dlp.dependencies": ("yt_dlp_ejs",),
    "yt_dlp.extractor.common": ("InfoExtractor.write_debug", "InfoExtractor.report_warning"),
    "yt_dlp.extractor.youtube": ("YoutubeIE", "YoutubeTabIE", "YoutubeTabBaseInfoExtractor._entries",
                                 "YoutubeBaseInfoExtractor._extract_response"),
    "yt_dlp.extractor.youtube.jsc._director": ("initialize_jsc_director",),
    "yt_dlp.extractor.youtube.jsc._builtin.deno": ("DenoJCP", "DenoJCP._get_env_options"),
    "yt_dlp.extractor.youtube.jsc._builtin.vendor._info": ("VERSION", "HASHES"),
}

TEXTS: dict[str, tuple[str, ...]] = {
    "yt_dlp.extractor.youtube._base": ("raise_incomplete_data",),
    "yt_dlp.extractor.youtube._tab": ("feed looping",),
    "yt_dlp.extractor.youtube._video": ("n challenge solving failed", "Signature solving failed"),
}


def _source(mod_name: str):
    """The source text of an importable module, None when it cannot be read (frozen, no .py) or imported."""
    try:
        mod = importlib.import_module(mod_name)
        path = getattr(mod, "__file__", "") or ""
        if not path.endswith(".py") or not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:  # noqa: BLE001 - an unreadable source is not checked
        return None


def missing_texts() -> list[str]:
    """``module: text`` entries of ``TEXTS`` whose module source is readable and lacks the text."""
    out: list[str] = []
    for mod_name, texts in TEXTS.items():
        src = _source(mod_name)
        if src is not None:
            out += [f"{mod_name}: {t}" for t in texts if t not in src]
    return out


def missing() -> list[str]:
    """Every name and text of this table the running yt-dlp lacks ([] = compatible)."""
    from .gdl_compat import missing_names

    return missing_names(NAMES) + missing_texts()


# ---------------------------------------------------------------------- caches (contract C5)
CACHE_DIR = "cache"
YTDLP_CACHE = "yt-dlp"
DENO_CACHE = "deno"


def cache_dir(name: str):
    """``%APPDATA%\\COZONE\\cache\\<name>`` (created)."""
    from ..core.settings import app_dir

    p = app_dir() / CACHE_DIR / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def ytdlp_cachedir() -> str:
    """yt-dlp's ``cachedir`` for YouTube runs (player JS, solver scripts): ``%APPDATA%\\COZONE\\cache\\yt-dlp``."""
    return str(cache_dir(YTDLP_CACHE))


PACE_FILE = "yt_pace.json"


def pace_file():
    """``%APPDATA%\\COZONE\\cache\\yt_pace.json``: when a YouTube video was last extracted (``{"at": unix time,
    "pid"}``, written by every YouTube worker; a listing run's next video waits for its pace after it)."""
    from ..core.settings import app_dir

    p = app_dir() / CACHE_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p / PACE_FILE


def deno_env() -> dict[str, str]:
    """The environment a YouTube run puts into its worker process before yt-dlp starts deno (the deno provider passes
    ``os.environ`` on): its cache in ``%APPDATA%\\COZONE\\cache\\deno``, no update check."""
    return {"DENO_DIR": str(cache_dir(DENO_CACHE)), "DENO_NO_UPDATE_CHECK": "1"}

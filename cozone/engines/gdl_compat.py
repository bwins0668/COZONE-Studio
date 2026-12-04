"""Contract table (v0.11): the internal names of gallery-dl and yt-dlp that COZONE's runtime wrappers call,
subclass or replace (``engines/gdl_runner.py``, ``engines/bilibili_engine.py``, ``engines/ytdl_runner.py``).

Names only -- every entry is checked with ``hasattr`` at run time; nothing of either library is copied here.

* ``core.updater.import_test_main`` checks a freshly downloaded version inside its import-test process: one
  missing name and the version is refused (``current.json`` is not written)
* ``gdl_runner`` checks the gallery-dl it runs with on every task (module names + the attributes of its own
  job): a missing name -> gallery-dl's own download path (the native download path and the TikTok helpers
  stay off) and a log line

Entries are ``"Class.attr"`` paths inside a module.  ``JOB_ATTRS`` / ``PATH_ATTRS`` are set by the
constructors, so they are checked on an instance (the import test builds both offline for a public Instagram
profile URL: neither constructor makes a request).

v0.14 (contract C1): ``TABLES["yt_dlp"]`` also holds what the YouTube engine relies on (``engines/yt_compat.py``,
kept by the YouTube group), and ``missing("yt_dlp")`` adds its texts (``yt_compat.missing_texts``).  ``YT_DLP`` stays
the B站 part.

v0.16: ``IG_SECTIONS`` - what gdl_runner's Instagram profile runs rely on (the Reels list answered from disk, one
streak per section, the highlights of an update, the stop at a redirect).  A missing name only turns those off for the
run (``ig_sections_missing``, a log line; the run goes on as in v0.15); the import test refuses such a version, as for
every other name.
"""
from __future__ import annotations

import importlib
from typing import Optional

from ..core import platforms as _platforms
from . import yt_compat

GALLERY_DL: dict[str, tuple[str, ...]] = {
    "gallery_dl.config": ("clear", "set", "get"),
    "gallery_dl.exception": ("StopExtraction", "ControlException", "TerminateExtraction", "RestartExtraction"),
    "gallery_dl.formatter": ("parse",),
    "gallery_dl.job": ("DownloadJob", "DownloadJob.run", "DownloadJob.dispatch", "DownloadJob.handle_url",
                       "DownloadJob.handle_directory", "DownloadJob.handle_finalize", "DownloadJob._init"),
    "gallery_dl.output": ("NullOutput", "NullOutput.start", "NullOutput.skip", "NullOutput.success",
                          "NullOutput.progress", "initialize_logging"),
    # PathFormat.exists: gdl_runner.skip_deleted_works wraps it so works deleted from the library are skipped
    # on gallery-dl's own download path too (without it they could come back through that path)
    "gallery_dl.path": ("PathFormat", "PathFormat.set_directory", "PathFormat.set_filename", "PathFormat.build_path",
                        "PathFormat.build_filename", "PathFormat.exists"),
    "gallery_dl.util": ("predicate_filter",),
    "gallery_dl.extractor": ("find",),
    "gallery_dl.extractor.common": ("Message.Directory", "Message.Url", "Message.Queue", "Extractor.session",
                                    "Extractor.root", "Extractor.config"),
    # quality cap (gdl_runner.quality_patches)
    "gallery_dl.extractor.twitter": ("TwitterExtractor._extract_media",),
    # quality cap, subscription checks (TiktokListing), 「列出 N / 共 M」 (TiktokStats)
    "gallery_dl.extractor.tiktok": ("TiktokExtractor.items", "TiktokExtractor._extract_video_urls",
                                    "TiktokExtractor._extract_rehydration_data",
                                    "TiktokExtractor._extract_rehydration_data_user",
                                    "TiktokExtractor.rehydration_data_cache",
                                    "TiktokItemListRequest.exit_early", "TiktokItemListRequest._matches_filters",
                                    "TiktokPaginationRequest.execute"),
}
# v0.16: Instagram profile runs (gdl_runner.ig_sections): the Reels list (user_reels) whose posts need a detail request
# each (media), the highlights tray, the section a job belongs to (subcategory) and the job's queue step (the stop after
# a redirect); never needed for another platform
IG_SECTIONS: dict[str, tuple[str, ...]] = {
    "gallery_dl.extractor.instagram": ("InstagramReelsExtractor.posts", "InstagramHighlightsExtractor.posts",
                                       "InstagramAPI.user_reels", "InstagramAPI.media", "InstagramAPI.highlights_tray"),
    "gallery_dl.extractor.common": ("Extractor.subcategory",),
    "gallery_dl.job": ("DownloadJob.handle_queue",),
}
# set by DownloadJob(url) / PathFormat(extractor): checked on instances
JOB_ATTRS = ("extractor", "pathfmt", "hooks", "archive", "metadata_http", "out", "status")
PATH_ATTRS = ("extension", "realpath", "path", "realdirectory", "directory", "clean_segment")
PROBE_URL = "https://www.instagram.com/instagram/"

YT_DLP: dict[str, tuple[str, ...]] = {
    "yt_dlp": ("YoutubeDL", "YoutubeDL.extract_info", "YoutubeDL.process_ie_result", "YoutubeDL.prepare_filename",
               "YoutubeDL.add_post_processor", "YoutubeDL.close", "YoutubeDL.cookiejar"),
    "yt_dlp.postprocessor.common": ("PostProcessor",),
    # CDN mirrors (bilibili_engine._patch_ytdlp_mirrors)
    "yt_dlp.extractor.bilibili": ("BilibiliBaseIE.extract_formats",),
}


# v0.14: what the import test's offline solver run and the ejs pairing check use (core.updater.js_selftest /
# ejs_pairing / deno_gate): a yt-dlp without one of them is refused with that name instead of a solver error
JS_SELFTEST: dict[str, tuple[str, ...]] = {
    "yt_dlp.extractor.youtube.jsc._director": ("initialize_jsc_director",),
    "yt_dlp.extractor.youtube.jsc._builtin.ejs": ("EJSBaseJCP._construct_stdin", "EJSBaseJCP._run_js_runtime",
                                                   "EJSBaseJCP._lib_script", "EJSBaseJCP._core_script",
                                                   "EJSBaseJCP.runtime_info", "ScriptSource.PYPACKAGE"),
    "yt_dlp.extractor.youtube.jsc._builtin.vendor._info": ("VERSION",),
    "yt_dlp.utils._jsruntime": ("DenoJsRuntime.MIN_SUPPORTED_VERSION",),
}


def _merged(*tables: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    for t in tables:
        for mod_name, names in t.items():
            out[mod_name] = tuple(dict.fromkeys(out.get(mod_name, ()) + tuple(names)))
    return out


TABLES = {"gallery_dl": GALLERY_DL, "yt_dlp": _merged(YT_DLP, yt_compat.NAMES, JS_SELFTEST)}


def _has(obj, dotted: str) -> bool:
    for part in dotted.split("."):
        try:
            obj = getattr(obj, part)
        except Exception:  # noqa: BLE001  (a property that raises counts as missing)
            return False
    return True


def missing_names(table: dict[str, tuple[str, ...]]) -> list[str]:
    """``module.Class.attr`` entries of ``table`` that the imported package does not have."""
    out: list[str] = []
    for mod_name, names in table.items():
        try:
            mod = importlib.import_module(mod_name)
        except Exception as e:  # noqa: BLE001
            out.append(f"{mod_name}（无法导入：{type(e).__name__}）")
            continue
        out += [f"{mod_name}.{n}" for n in names if not _has(mod, n)]
    return out


def missing_instance_attrs(obj, names) -> list[str]:
    return [n for n in names if not _has(obj, n)]


def missing_gallery_dl(instances: bool = True) -> list[str]:
    """Every missing name of the running gallery-dl (``instances``: also build a DownloadJob / PathFormat; v0.16: the
    Instagram section names too)."""
    out = missing_names(GALLERY_DL)
    out += [m for m in missing_names(IG_SECTIONS) if m not in out]
    if instances and not any(m.startswith(("gallery_dl.job.DownloadJob", "gallery_dl.path.PathFormat",
                                           "gallery_dl.extractor.find")) for m in out):
        try:
            from gallery_dl import extractor, job, path

            j = job.DownloadJob(PROBE_URL)
            out += [f"DownloadJob().{n}" for n in missing_instance_attrs(j, JOB_ATTRS)]
            out += [f"PathFormat().{n}" for n in missing_instance_attrs(path.PathFormat(extractor.find(PROBE_URL)),
                                                                      PATH_ATTRS)]
        except Exception as e:  # noqa: BLE001
            out.append(f"DownloadJob / PathFormat（无法构造：{type(e).__name__}: {e}）")
    return out


def missing(pkg: str) -> list[str]:
    """Missing names of ``pkg`` ("gallery_dl" | "yt_dlp"); [] for an unknown package (import test).  v0.14: for
    yt_dlp also the YouTube engine's texts (``yt_compat.missing_texts``)."""
    if pkg == "gallery_dl":
        return missing_gallery_dl()
    table = TABLES.get(pkg)
    out = missing_names(table) if table else []
    return out + yt_compat.missing_texts() if pkg == "yt_dlp" else out


# extractor modules only one platform's tasks use (a TikTok task does not import / check the X extractor)
PLATFORM_MODULES = {"gallery_dl.extractor.twitter": "x", "gallery_dl.extractor.tiktok": "tiktok",
                    "gallery_dl.extractor.instagram": "instagram"}
# v0.17: the gallery-dl platforms added since name their modules in the registry (``gdl_modules``)
PLATFORM_MODULES.update({f"gallery_dl.extractor.{m}": p.key for p in _platforms.REGISTRY
                         if p.since >= 17 and p.kernel == "gallery-dl" for m in p.gdl_modules})

# v0.17: what the 「其他网站」 matcher (core/sites.py) calls.  Not in TABLES on purpose: a kernel version without one
# of these names still passes the updater's import test - sites.py then answers 'undecided' - so 其他网站 never
# refuses a kernel update
SITES_NAMES: dict[str, tuple[str, ...]] = {
    "gallery_dl.extractor": ("find",),
    "gallery_dl.extractor.common": ("Extractor.category", "Extractor.subcategory"),
    "yt_dlp.extractor": ("gen_extractor_classes",),
    "yt_dlp.extractor.common": ("InfoExtractor.suitable", "InfoExtractor.working", "InfoExtractor.ie_key",
                                "InfoExtractor.IE_NAME"),
    # (a lazy extractor class says where its real class lives)
    "yt_dlp.extractor.lazy_extractors": ("GenericIE._module",),
}


def runtime_missing(job=None, platform: str = "") -> list[str]:
    """What gdl_runner checks before a task: the module names (the other platforms' extractor modules left out
    when ``platform`` is given), plus ``JOB_ATTRS`` on its own ``job``."""
    try:
        table = {m: n for m, n in GALLERY_DL.items() if not platform or PLATFORM_MODULES.get(m, platform) == platform}
        out = missing_names(table)
        if job is not None:
            out += [f"DownloadJob().{n}" for n in missing_instance_attrs(job, JOB_ATTRS)]
        return out
    except Exception as e:  # noqa: BLE001  (a broken check must never stop a task)
        return [f"检查失败：{type(e).__name__}: {e}"]


def ig_sections_missing() -> list[str]:
    """v0.16: the ``IG_SECTIONS`` names the running gallery-dl lacks (checked before an Instagram profile run); never
    raises."""
    try:
        return missing_names(IG_SECTIONS)
    except Exception as e:  # noqa: BLE001  (a broken check turns the helpers off, never stops a task)
        return [f"检查失败：{type(e).__name__}: {e}"]


def describe(names: list[str], limit: int = 6) -> Optional[str]:
    if not names:
        return None
    more = f" 等 {len(names)} 项" if len(names) > limit else ""
    return "、".join(names[:limit]) + more

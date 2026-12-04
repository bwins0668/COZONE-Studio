"""Shared data types passed between the GUI, the scheduler and worker processes.

v0.14 (contract C1): two more platforms, YouTube and BT (magnet links / .torrent files).  BT is a long task
(``LONG_PLATFORMS``) and never a platform folder of the download dir: ``LIBRARY_PLATFORMS`` / ``platform_folder_of``
are the platform-folder rules of the library, 文件夹改名 and 一键恢复 (they used to be derived from the enum).
v0.14 (contract C4): ``TaskOptions.bt`` / ``TaskOptions.yt``, a BT / YouTube task's own options; left out of the
spec's JSON while None (``TaskSpec.to_dict``), so an old-platform task's tasks.json entry and worker spec stay as in
v0.13, and v0.13 drops them when it reads a newer file (unknown keys).
v0.16 (contract C1): ``PLATFORM_LABELS`` / ``LONG_PLATFORMS`` / ``LIBRARY_PLATFORMS`` come from the platform registry
(core/platforms.py), with the same contents and order.
v0.17 (contract C3): ``Platform`` has the registry's new keys after BT (``SITES``; ``BLUESKY`` while the registry has
it), so the tables above end with them.  ``platform_folder_of(parts, root=None)``: a platform folder added since v0.17
(sites / bluesky) counts only as the first level below the download dir ``root``; without ``root``, and for every
other path, the answer is v0.16's.
v0.18 (contract C2): ``Platform`` is made from the registry (the platforms of v0.18 come before ``SITES``; a platform
switched off has no member).  The folder rules stay v0.17's: every platform added since v0.17 is a platform folder
only right below the download dir.
"""
from __future__ import annotations

import copy
import json
import os
import uuid
from dataclasses import asdict, dataclass, field, fields, replace
from enum import Enum
from typing import Any, Iterable, Optional

from . import platforms as _registry


# v0.18 (contract C2): one member per registry entry, in its order (NAME = key upper-cased), then UNKNOWN - the same
# class a ``class Platform(str, Enum)`` with those members is (tests/test_contracts_v018_platforms.py compares the two)
Platform = Enum("Platform", [(p.key.upper(), p.key) for p in _registry.REGISTRY] + [("UNKNOWN", "unknown")],
                type=str, module=__name__, qualname="Platform")


PLATFORM_LABELS = {Platform(p.key): p.label for p in _registry.REGISTRY}
PLATFORM_LABELS[Platform.UNKNOWN] = _registry.UNKNOWN_LABEL

# tasks that run for hours (a torrent): their own slots, no 「平台多次失败」 (the scheduler's rules, contract C3)
LONG_PLATFORMS = _registry.keys(long=True)                         # ("bt",)
# the first-level folder of the download dir that holds BT downloads by default (bt_dir ''): never indexed or
# cleaned, whatever bt_dir says now
BT_FOLDER = "bt"
# the platform folders of the download dir: the 8 platforms of v0.13, then youtube (bt is never one); v0.17: then the
# platforms added since (sites, bluesky)
LIBRARY_PLATFORMS = _registry.keys(library=True)
_V013_FOLDERS = frozenset(p.key for p in _registry.REGISTRY if p.library and p.since == 13)
# v0.17: platform folders only right below the download dir (an older folder may hold an author of that name)
NEW_FOLDERS = frozenset(p.key for p in _registry.REGISTRY if p.library and p.since >= 17)


def _root_parts(root) -> list[str]:
    """The path components of the download dir ``root``, lower case (a drive root is its drive alone)."""
    parts = os.path.normpath(os.path.abspath(str(root))).lower().split(os.sep)
    while parts and not parts[-1]:
        parts.pop()
    return parts


def platform_folder_of(parts: Iterable[str], root=None) -> str:
    """The platform folder among the path components ``parts`` (outermost first; pass the folders that hold an item):
    the nearest of the 8 v0.13 platform folders, as v0.13 judged it (``x\\youtube`` is X's author 「youtube」,
    ``bilibili\\bt`` B站's author 「bt」); ``youtube`` only when none of those 8 is among ``parts``; never ``bt``.
    Lower case; '' = none.

    v0.17 ``root`` (the download dir; ``parts`` are then the components of an absolute, normalised path): when
    ``parts`` start with it (any case) and the first folder below it is a platform folder added since v0.17
    (``NEW_FOLDERS``: sites, bluesky), that folder is the answer - ``<root>\\sites\\tumblr.com\\x`` is 其他网站, not
    X.  Without ``root`` such a folder never counts and every answer is v0.16's."""
    low = [str(p).lower() for p in parts]
    if root and NEW_FOLDERS:
        base = _root_parts(root)
        if base and len(low) > len(base) and low[:len(base)] == base and low[len(base)] in NEW_FOLDERS:
            return low[len(base)]
    for p in reversed(low):
        if p in _V013_FOLDERS:
            return p
    return "youtube" if "youtube" in low else ""


class LinkKind(str, Enum):
    PROFILE = "profile"        # a user's homepage: download everything
    SINGLE = "single"          # one post / video
    COLLECTION = "collection"  # playlist, favourites, highlights, album ...
    SHORT = "short"            # share short-link, resolved in the worker
    UNKNOWN = "unknown"


KIND_LABELS = {
    LinkKind.PROFILE: "主页",
    LinkKind.SINGLE: "单个",
    LinkKind.COLLECTION: "合集",
    LinkKind.SHORT: "短链接",
    LinkKind.UNKNOWN: "未知",
}

# v0.14 TaskOptions.bt (contract C4).  Kept from start to start: ``torrent`` (the stored .torrent of a task added
# from a file, torrent_meta.torrent_path; '' or missing for a magnet), ``root`` / ``incomplete`` (the save root and
# its .incomplete folder, pinned at the first start), ``files`` (the selection: indices into TorrentInfo.files, the
# format of the state file; None = every file), ``peers`` (tests only: "127.0.0.1:port" to connect to).  The BT
# settings the torrent runs with, refreshed before each start (settings.refresh_bt_spec): ``down_kb`` / ``up_kb``
# (KB/s, 0 = unlimited), ``port`` (0 = random), ``upnp`` / ``dht`` / ``pex`` / ``lsd`` (bool), ``encryption``
# (enabled | forced | disabled), ``connections``, ``meta_minutes``, ``stall_minutes`` (0 = wait), ``keep_awake``.
BT_KEPT = ("torrent", "root", "incomplete", "files", "peers", "resource_down_kb")
BT_LIMIT_KEYS = ("down_kb", "up_kb", "port", "upnp", "dht", "pex", "lsd", "encryption", "connections", "meta_minutes",
                 "stall_minutes", "keep_awake")
# v0.14 TaskOptions.yt: ``codec`` (compat | best) and ``pace`` (safe | fast: settings.YT_PACE_WAIT)
YT_KEYS = ("codec", "pace")
# options a task has only when they are set: left out of the spec's JSON while None
OPTIONAL_OPTIONS = ("bt", "yt", "youtube_subtitles")


@dataclass
class TaskOptions:
    max_items: Optional[int] = None  # stop after N posts/videos (None = all)
    images: bool = True
    videos: bool = True
    file_workers: int = 4            # parallel file downloads inside one task
    # split one big file (>= 8 MB, server honours Range) into this many byte ranges fetched in
    # parallel; 1 = single connection per file (total connections per task stay capped at 16)
    chunks: int = 4
    sleep: float = 0.0               # seconds to wait between API requests
    timeout: float = 30.0
    # incremental update: stop paging a profile after this many consecutive posts
    # whose files all exist already (0 = scan everything, skip file by file)
    stop_on_existing: int = 0
    # save a <stem>.txt next to each post's media with title / caption / date / link
    captions: bool = False
    # only posts published within [date_from, date_to], both "YYYYMMDD" inclusive, None = open
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    # download speed limit for this task in KB/s (shared by all its parallel files / chunks); 0 = unlimited
    speed_limit_kb: int = 0
    # probe mode: resolve the link / list the profile and emit the usual events, but write no media
    # files (platform health probes, --network parse-only tests).  Engines report planned files as
    # ``file`` events with status "ok" and ``dry_run: true``.
    dry_run: bool = False
    # quality / size policy (v0.8).  max_height: pick the best video stream whose height is <= this
    # (0 = best available; if no stream fits, the smallest one is taken, never nothing).  max_file_mb:
    # skip a media file whose size is known up front (format filesize / Content-Length) and larger than
    # this, reported as ``file`` status "skip" with msg "超过大小上限 N MB" (0 = no limit).
    max_height: int = 0
    max_file_mb: int = 0
    # v0.12 保留空间: free space (MB) the downloader keeps on the download drive (0 = no check); filled from the
    # settings (min_free_gb) right before the task starts (gui/main_window._refresh_spec)
    min_free_mb: int = 0
    # v0.13 final review: set (with stop_on_existing 0) on the attempt after an interrupted one only - the scheduler's
    # one full scan of the video part, not the user's 「只补新内容」 off: the B站 图文 phase keeps its own incremental
    # walk.  Runtime only: never in tasks.json (``TaskState.to_dict``)
    rescan: bool = False
    # v0.14: a BT task's own options (BT_KEPT + BT_LIMIT_KEYS), a YouTube task's (YT_KEYS); None for every other task
    bt: Optional[dict] = None
    yt: Optional[dict] = None
    # Explicit single-video subtitle language/source intent; never signed URLs.
    youtube_subtitles: Optional[dict] = None
    # v0.27 final-resource intent; appended to preserve every older positional call.
    audios: bool = True
    documents: bool = True
    # Explicit observed candidate data only; no Cookie/Auth state. Empty for ordinary tasks.
    media: dict = field(default_factory=dict)


@dataclass
class TaskSpec:
    url: str
    platform: str
    kind: str
    out_dir: str                         # root download dir; engines add <platform>/<user>/
    cookies: Optional[dict] = None       # None | {"file": path} | {"browser": "firefox"}
    proxy: Optional[str] = None          # e.g. "http://127.0.0.1:7890"
    options: TaskOptions = field(default_factory=TaskOptions)
    ffmpeg: Optional[str] = None         # path to ffmpeg.exe
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    # v0.12: a subscription update's automatic name ("作者", a collection's "作者 / 列表"; '' = none): helps
    # engines/accounts.py find an author / list folder made before v0.12 when the name cannot be read
    folder_hint: str = ""

    def to_dict(self) -> dict:
        """The spec as JSON values; v0.14: ``OPTIONAL_OPTIONS`` only while set."""
        from .media_options import clean_media_payload

        safe_options = replace(self.options, media=clean_media_payload(getattr(self.options, "media", {})))
        d = asdict(replace(self, options=safe_options))
        if d["options"].get("youtube_subtitles") is not None:
            from .youtube_subtitles import clean_intent

            d["options"]["youtube_subtitles"] = clean_intent(d["options"]["youtube_subtitles"])
        for k in OPTIONAL_OPTIONS:
            if d["options"].get(k) is None:
                d["options"].pop(k, None)
        for key, default in (("audios", True), ("documents", True), ("media", {})):
            if d["options"].get(key) == default:
                d["options"].pop(key, None)  # default old-platform JSON remains byte-for-byte shaped as before
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TaskSpec":
        """Tolerant of unknown keys (a tasks.json written by a newer / older version must never lose
        a task because of one extra field): only known dataclass fields are passed on."""
        d = _known(cls, d)
        opts = d.get("options")
        known = _known(TaskOptions, opts if isinstance(opts, dict) else {})
        if "min_free_mb" in known:
            known["min_free_mb"] = _mb(known["min_free_mb"])       # (hand-edited: null / text / negative -> 0)
        for k in OPTIONAL_OPTIONS:                                  # (hand-edited: a list / text -> None)
            if k in known:
                known[k] = copy.deepcopy(known[k]) if isinstance(known[k], dict) else None
        if known.get("youtube_subtitles") is not None:
            from .youtube_subtitles import clean_intent

            known["youtube_subtitles"] = clean_intent(known["youtube_subtitles"])
        from .media_options import clean_media_payload

        if "media" in known:
            known["media"] = clean_media_payload(known["media"])
        for key in ("audios", "documents"):
            if key in known and not isinstance(known[key], bool):
                known[key] = True
        d["options"] = TaskOptions(**known)
        if "folder_hint" in d:
            d["folder_hint"] = str(d["folder_hint"] or "")      # (hand-edited: null / a number)
        return cls(**d)

    @classmethod
    def from_json(cls, s: str) -> "TaskSpec":
        return cls.from_dict(json.loads(s))


def _known(cls, d: Any) -> dict[str, Any]:
    """The entries of ``d`` whose keys are fields of dataclass ``cls``."""
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in (d or {}).items() if k in names} if isinstance(d, dict) else {}


def _mb(v: Any) -> int:
    """A size in MB as a non-negative int (junk -> 0 = no check)."""
    if isinstance(v, bool):
        return 0
    try:
        n = int(float(v))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, n)

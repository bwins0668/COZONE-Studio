"""YouTube listings (v0.14): the lazy flat listing of a channel / channel tab / playlist, the per-folder id ledger
and how a listing that stopped early is judged.

yt-dlp only lists: ``extract_info(url, process=False)`` hands back the channel's tab(s) with unconsumed entry
generators, and every further page is one request made only when the caller asks for the next entry
(``YoutubeTabBaseInfoExtractor._entries``).  COZONE decides how far to go (the 「连续已有」 streak, 「最多 N 条」 per
tab, the date range), records how deep it got (``common.ListDepth``) and whether the tab ran to its end
(``common.finish_listing``).

* :func:`open_listing` -> :class:`Listing` (``meta`` = the channel / playlist, :meth:`Listing.tabs`): a channel link
  without a tab gives its videos, live replays and Shorts tabs (yt-dlp's order, each its own :class:`Tab`), a tab link
  or a playlist one tab.  A tab whose paging loops (yt-dlp's 「feed looping」 debug line, caught by wrapping the
  extractor instance's ``write_debug``: it is no log line otherwise) has ``looped`` set; an error while paging comes
  out of the iteration (with ``youtube:raise_incomplete_data`` a page without continuation data is one).
* :class:`Ledger`: ``.og_done.txt`` (one real video id per line with its file count) and ``.og_ytskip.txt`` (the
  videos an anonymous run can never fetch: members-only, age-restricted, private, Premium, DRM, deleted - never
  requested again).  A video counts as there when a media file of it is in the folder - found by its ``og_id`` in the
  name, so a retitled video is not fetched again - or was deleted to the recycle bin from the library.
* cut judgement: a paging loop is a cut the first time; the same tab looping at the same depth after the same last
  video on the next run is the real end (:func:`loop_note` / :func:`earlier_loops`, kept in the marker's reason).
* :func:`coarse_date`: the date range against yt-dlp's approximate dates (「3 weeks ago」): only what is surely
  outside the range is skipped without a request; the video's own date decides the rest.
"""
from __future__ import annotations

import os
import re
import time
from datetime import date
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import urlparse

from ..core import media_options as _media_options
from ..core.cleanup import is_part_file
from . import base as _base
from .common import INTERRUPTED, IncompleteMarker, day_str, og_id

TAB_VIDEOS, TAB_SHORTS, TAB_STREAMS, TAB_LIST = "videos", "shorts", "streams", ""
TAB_LABELS = {TAB_VIDEOS: "视频", TAB_SHORTS: "Shorts", TAB_STREAMS: "直播回放", TAB_LIST: "播放列表"}
MAX_HOPS = 4                    # url results followed while opening a listing (album -> playlist, regional redirect)
VIDEO_ID = re.compile(r"[0-9A-Za-z_-]{11}")
DONE_FILE = ".og_done.txt"
SKIP_FILE = ".og_ytskip.txt"
MEDIA_EXTS = tuple('.' + ext for ext in sorted(_media_options.VIDEO_EXTS | _media_options.AUDIO_EXTS))
IMAGE_EXTS = (".jpg", ".jpeg", ".webp", ".png")
TEMP_TAILS = (".part", ".part.json", ".ytdl", ".temp", ".tmp", ".ogstream")
# what an anonymous run can never fetch (the skip ledger's keys) -> the reason shown
SKIP_WHYS = {"members": "会员专享", "age": "年龄限制", "private": "私享视频", "premium": "Premium / 付费内容",
             "drm": "受 DRM 保护", "gone": "视频已删除或不可用"}
# youtube-8: members-only / private can end (members-first videos go public): ``<id> <why> <YYYYMMDD> [<n>]`` - asked
# again RECHECK_FIRST days after it was recorded, then every RECHECK_EVERY days (``n``: how often it was asked again)
DATED_WHYS = ("members", "private")
RECHECK_FIRST, RECHECK_EVERY = 7, 30
# youtube-3: lasting skips that hold while their condition does - ``<id> capped <MB>/<画质上限>/<编码偏好>`` (over the
# size cap with these settings) and ``<id> geo <proxy> <YYYYMMDD>`` (blocked in this region with this proxy setting,
# asked again after GEO_DAYS); they count toward the 「连续已有」 streak like the records above
COND_WHYS = ("capped", "geo")
GEO_DAYS = 30
OLDER_STREAK = 3                # newest-first tab: stop after this many videos surely older than the range
DAY = 86400.0


class ListingError(Exception):
    """The listing could not be opened; ``text`` is yt-dlp's error (or ours)."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = str(text or "")


def tab_of(url: str) -> str:
    """The channel tab a listing URL names (videos / shorts / streams), '' for anything else."""
    try:
        last = urlparse(str(url or "")).path.rstrip("/").rsplit("/", 1)[-1].lower()
    except ValueError:
        return ""
    return last if last in (TAB_VIDEOS, TAB_SHORTS, TAB_STREAMS) else ""


class Tab:
    """One listed tab: iterate it for the flat video entries (url results with ``id``), in yt-dlp's order (newest
    first for a channel tab).  ``listed`` / ``last_id`` count what was handed out, ``looped`` tells a paging loop."""

    def __init__(self, listing: "Listing", name: str, info: dict, newest_first: bool):
        self.listing, self.name, self.info, self.newest_first = listing, name, info, newest_first
        self.looped = False
        self.listed = 0
        self.last_id = ""

    @property
    def label(self) -> str:
        return TAB_LABELS.get(self.name, self.name)

    def __iter__(self) -> Iterator[dict]:
        entries = self.info.get("entries") or ()
        self.listing.current = self
        try:
            for e in entries:                  # (a page request may raise here: the caller judges it)
                if not isinstance(e, dict) or e.get("_type") == "playlist":
                    continue
                vid = str(e.get("id") or "")
                if not VIDEO_ID.fullmatch(vid):
                    continue
                self.listed += 1
                self.last_id = vid
                yield e
        finally:
            if self.listing.current is self:
                self.listing.current = None


class Listing:
    """What :func:`open_listing` opened: ``meta`` (the channel / playlist dict without its entries) and the tabs."""

    def __init__(self, info: dict, section: str = ""):
        self.info = info
        self.section = section
        self.meta = {k: v for k, v in info.items() if k != "entries"}
        self.current: Optional[Tab] = None

    def tabs(self) -> list[Tab]:
        entries = self.info.get("entries")
        if isinstance(entries, list) and entries and all(
                isinstance(e, dict) and e.get("_type") == "playlist" for e in entries):
            return [Tab(self, tab_of(e.get("webpage_url")) or TAB_VIDEOS, e, True) for e in entries]
        channel = bool(tab_of(self.info.get("webpage_url"))) or self.section in (TAB_VIDEOS, TAB_SHORTS, TAB_STREAMS)
        name = tab_of(self.info.get("webpage_url")) or self.section or (TAB_VIDEOS if channel else TAB_LIST)
        return [Tab(self, name, self.info, channel)]

    def on_debug(self, msg) -> None:
        if "feed looping" in str(msg) and self.current is not None:
            self.current.looped = True


def watch_debug(ydl) -> None:
    """Route the tab extractors' ``write_debug`` through the listing being iterated (``ydl._og_listing``): the
    feed-loop line is a debug line, which yt-dlp drops unless verbose.  Once per YoutubeDL."""
    for key in ("YoutubeTab", "YoutubePlaylist"):
        try:
            ie = ydl.get_info_extractor(key)
        except Exception:  # noqa: BLE001 - an extractor yt-dlp no longer has
            continue
        if getattr(ie, "_og_debug_orig", None) is not None:
            continue
        orig = ie.write_debug

        def debug(msg, *a, _orig=orig, **k):
            listing = getattr(ydl, "_og_listing", None)
            if listing is not None:
                listing.on_debug(msg)
            return _orig(msg, *a, **k)

        ie._og_debug_orig = orig
        ie.write_debug = debug


def open_listing(ydl, url: str, errors: list, section: str = "") -> Listing:
    """``extract_info(url, process=False)`` of a channel / tab / playlist link, following url results (a music
    album resolves to its playlist).  ``errors``: the runner's yt-dlp error list (what it says when nothing came
    back).  Raises :class:`ListingError`."""
    watch_debug(ydl)
    for _hop in range(MAX_HOPS):
        n = len(errors)
        info = ydl.extract_info(url, download=False, process=False)
        if not info:
            raise ListingError((errors[n:] or ["获取 YouTube 列表失败"])[-1])
        typ = info.get("_type") or "video"
        if typ in ("url", "url_transparent") and info.get("url"):
            url = info["url"]
            continue
        if typ != "playlist":
            raise ListingError("这个链接没有列出任何视频（不是频道或播放列表）")
        listing = Listing(info, section)
        ydl._og_listing = listing
        return listing
    raise ListingError("YouTube 列表跳转次数太多")


# ---------------------------------------------------------------------- the id ledger
def _day_num(text: str) -> Optional[int]:
    """The day number (``date.toordinal``) of ``YYYYMMDD``, None for anything else."""
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:8])).toordinal() if (
            len(text) == 8 and text.isdigit()) else None
    except ValueError:
        return None


class Ledger:
    """``.og_done.txt`` / ``.og_ytskip.txt`` of one folder (``folder`` None: nothing on record, nothing written).
    Dry runs read only.  v0.14 review: ``conds`` - this run's conditions of the records that hold only while they do
    (``COND_WHYS``: ``"capped"`` = the size cap / 画质上限 / 编码偏好 text, ``"geo"`` = the proxy's), ``now`` - the
    time the dated records are judged by (``DATED_WHYS``, ``GEO_DAYS``)."""

    def __init__(self, folder: Optional[Path], dry_run: bool = False, conds: Optional[dict] = None,
                 now: Optional[float] = None, *, media_options=None):
        self.folder = Path(folder) if folder is not None else None
        self.dry_run = dry_run
        self.media_options = media_options
        self.conds = {k: " ".join(str(v).split()) for k, v in dict(conds or {}).items()}
        self.now = time.time() if now is None else float(now)
        self.done: dict[str, int] = {}
        self.skips: dict[str, str] = {}             # id -> why (SKIP_WHYS / COND_WHYS); the file's last line wins
        self.extra: dict[str, str] = {}             # id -> the rest of its line: a date, a condition
        self._names: Optional[dict] = None          # og_id -> finished media names in the folder
        self._gone: Optional[dict] = None           # og_id -> names deleted from the library
        if self.folder is None:
            return
        for path, into in ((self.folder / DONE_FILE, self.done), (self.folder / SKIP_FILE, self.skips)):
            try:
                text = path.read_text("utf-8-sig", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                k, _, v = line.strip().partition(" ")
                if not VIDEO_ID.fullmatch(k):
                    continue
                if into is self.done:
                    into[k] = int(v) if v.strip().isdigit() else 1
                    continue
                why, _, rest = v.strip().partition(" ")
                if why in COND_WHYS or why in DATED_WHYS or (why in SKIP_WHYS and not rest.strip()):
                    self.skips[k], self.extra[k] = why, " ".join(rest.split())
                else:
                    self.skips[k], self.extra[k] = "gone", ""      # (anything else: never asked again, as before)

    @staticmethod
    def _kind(name: str) -> str:
        """A finished audio/video/image kind; no partial files or DASH halves."""
        low = name.lower()
        # Titles may end in .f137 or .f251-drc. Native streams carry .ogstream;
        # fallback halves live under .ogtmp, outside this folder scan.
        if is_part_file(low):
            return ""
        kind = _media_options.kind_for_extension(low)
        if kind in ('video', 'audio'):
            return kind
        return "image" if low.endswith(IMAGE_EXTS) else ""

    @staticmethod
    def token_of(name: str) -> str:
        """The ``og_id`` in an engine-made name ``<YYYYMMDD>_<og_id>_<title>.<ext>`` ('' for other names)."""
        parts = Path(name).stem.split("_", 2)
        if len(parts) >= 2 and len(parts[0]) == 8 and parts[0].isdigit() and VIDEO_ID.fullmatch(
                parts[1].replace("~", "_")):
            return parts[1]
        return ""

    @classmethod
    def _index(cls, names) -> dict:
        idx: dict[str, list[str]] = {}
        for n in names:
            tok = cls.token_of(n)
            if tok and cls._kind(n):
                idx.setdefault(tok, []).append(n)
        return idx

    def _files(self) -> dict:
        if self._names is None:
            try:
                names = [e.name for e in os.scandir(self.folder) if e.is_file()] if self.folder else []
            except OSError:
                names = []
            self._names = self._index(names)
        return self._names

    def saw(self, path) -> None:
        """A file written into the folder since the ledger was read."""
        name = Path(str(path)).name
        tok = self.token_of(name)
        if self._names is not None and tok and self._kind(name):
            self._names.setdefault(tok, []).append(name)

    def _of(self, idx: dict, vid: str, kind: str) -> list[Path]:
        if self.folder is None:
            return []
        return [self.folder / n for n in idx.get(og_id(vid), ()) if self._kind(n) == kind]

    def files_for(self, vid: str) -> list[Path]:
        """Finished selected media, whatever their titles say (legacy: A/V)."""
        return [path for kind in self._completion_kinds() for path in self._of(self._files(), vid, kind)]

    def _completion_kinds(self) -> tuple[str, ...]:
        options = getattr(self, 'media_options', None)
        return tuple(kind for kind in ('video', 'audio')
                     if options is None or _media_options.kind_enabled(options, kind))

    def covers_for(self, vid: str) -> list[Path]:
        """The video's saved thumbnails (「仅图片」), on disk or deleted from the library."""
        return self._of(self._files(), vid, "image") or self._of(self._deleted(), vid, "image")

    def _deleted(self) -> dict:
        if self.folder is None or _base.IGNORE_DELETED:
            return {}
        if self._gone is None:
            try:
                text = (self.folder / _base.DELETED_FILE).read_text("utf-8-sig", errors="replace")
            except OSError:
                text = ""
            self._gone = self._index(n for n, _ in _base.parse_deleted(text))
        return self._gone

    def deleted_for(self, vid: str) -> list[Path]:
        """Media files of ``vid`` the user deleted to the recycle bin from the library (``.og_deleted.txt``), except
        in a task that downloads deleted works again (``base.IGNORE_DELETED``)."""
        return [path for kind in self._completion_kinds() for path in self._of(self._deleted(), vid, kind)]

    def known(self, vid: str) -> list[Path]:
        """The files that make ``vid`` count as downloaded (on disk, else deleted from the library); [] = new."""
        return self.files_for(vid) or self.deleted_for(vid)

    def add(self, vid: str, n: int = 1) -> None:
        if self.folder is None or self.dry_run or n <= 0 or self.done.get(vid) == n:
            return
        self.done[vid] = n
        self._append(DONE_FILE, f"{vid} {n}")

    def skipped(self, vid: str) -> str:
        """Why ``vid`` is not asked for this run ('' = ask): its record, unless that is a members-only / private one
        whose re-check is due (``DATED_WHYS``) or one whose condition no longer holds (``COND_WHYS``)."""
        why = self.skips.get(vid, "")
        return why if (why and self._holds(why, self.extra.get(vid, ""))) else ""

    def _holds(self, why: str, rest: str) -> bool:
        parts = rest.split()
        today = date.fromtimestamp(self.now).toordinal()
        if why == "capped":
            return bool(rest) and rest == self.conds.get("capped")
        if why == "geo":
            day = _day_num(parts[1]) if len(parts) > 1 else None
            return parts[:1] == [self.conds.get("geo")] and day is not None and 0 <= today - day < GEO_DAYS
        if why in DATED_WHYS:
            day = _day_num(parts[0]) if parts else None
            if day is None:
                return False                # (recorded without a date: asked once more)
            n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            return 0 <= today - day < (RECHECK_FIRST if n == 0 else RECHECK_EVERY)
        return True

    def skip(self, vid: str, why: str) -> None:
        """Record ``vid`` as not fetchable for ``why`` (``SKIP_WHYS`` / ``COND_WHYS``): a members-only / private one
        with today's date (and how often it was asked again), a ``COND_WHYS`` one with this run's condition."""
        if self.folder is None or self.dry_run:
            return
        old_why, old = self.skips.get(vid), self.extra.get(vid, "").split()
        today = time.strftime("%Y%m%d", time.localtime(self.now))
        if why == "capped":
            rest = self.conds.get("capped", "")
        elif why == "geo":
            rest = f"{self.conds.get('geo') or '-'} {today}"
        elif why in DATED_WHYS:
            if old_why == why and old[:1] == [today]:
                return                      # (recorded today already)
            n = (int(old[1]) if len(old) > 1 and old[1].isdigit() else 0) + 1 if (old_why == why and old) else 0
            rest = today + (f" {n}" if n else "")
        elif why in SKIP_WHYS:
            rest = ""
        else:
            return
        if old_why == why and " ".join(old) == rest:
            return
        self.skips[vid], self.extra[vid] = why, rest
        self._append(SKIP_FILE, f"{vid} {why}" + (f" {rest}" if rest else ""))

    def _append(self, name: str, line: str) -> None:
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self.folder / name, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------------- cut judgement
LOOP_NOTE = "YouTube 列表翻页循环（{label} 第 {depth} 个，末条 {last}）"
_LOOP_RE = re.compile(r"翻页循环（(\S+) 第 (\d+) 个，末条 ([0-9A-Za-z~-]+)）")
INCOMPLETE_NOTE = "YouTube 列表数据不完整（{label} 约第 {depth} 个）"
CUT_NOTE = "YouTube 列表获取中断（{label} 约第 {depth} 个：{why}）"


_CUT_LABEL_RE = re.compile(r"（(\S+) 约?第 \d+ 个")


def loop_note(label: str, depth: int, last_id: str) -> str:
    return LOOP_NOTE.format(label=label, depth=int(depth), last=og_id(last_id))


def cut_labels(note: str) -> set:
    """The tabs (``TAB_LABELS``) a cut note of a marker's reason names (``CUT_NOTE`` / ``INCOMPLETE_NOTE`` /
    ``LOOP_NOTE``)."""
    return {m.group(1) for m in _CUT_LABEL_RE.finditer(str(note or "")) if m.group(1) in TAB_LABELS.values()}


def other_cuts(folder, labels) -> list[str]:
    """v0.14 review youtube-5: the notes of the folder's interrupted marker about tabs a run of ``labels`` does not walk
    (a run of one tab of a channel the marker of another tab's cut is about): that run neither clears the marker nor
    counts a round, and its own cut keeps them (one marker per folder)."""
    if folder is None:
        return []
    st = IncompleteMarker(folder).read()
    if not st or st.get("kind") != INTERRUPTED:
        return []
    have = set(labels)
    return [n.strip() for n in str(st.get("reason") or "").split("；")
            if cut_labels(n) and not cut_labels(n) <= have]


def cuts_only_elsewhere(folder, labels) -> bool:
    """A marker whose only gaps belong to tabs this run does not visit must not force this run to scan everything.
    Keep global interruptions, unknown reasons and failed files conservative: those may affect this tab too."""
    if folder is None:
        return False
    st = IncompleteMarker(folder).read()
    if st.get("kind") != INTERRUPTED or st.get("failed") or st.get("cap"):
        return False
    notes = [n.strip() for n in str(st.get("reason") or "").split("；") if n.strip()]
    have = set(labels)
    return bool(notes) and all(cut_labels(n) and cut_labels(n).isdisjoint(have) for n in notes)


def earlier_loops(folder) -> set:
    """The paging loops the folder's marker recorded (``(label, depth, last og_id)``): its last run's cuts."""
    if folder is None:
        return set()
    reason = str(IncompleteMarker(folder).read().get("reason") or "")
    return {(m.group(1), int(m.group(2)), m.group(3)) for m in _LOOP_RE.finditer(reason)}


def coarse_date(ts, options, now: float) -> int:
    """yt-dlp's approximate timestamp of a flat entry (「N units ago」 read back, at most one unit off) against
    ``options.date_from`` / ``date_to``: -1 surely older than the range, 1 surely newer, 0 cannot tell (also: no
    timestamp) - the video's own date decides then."""
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        return 0
    if ts <= 0:
        return 0
    age = max(0.0, now - ts)
    newest = ts + age / 2 + 2 * DAY           # (a text rounded to its unit: up to half of it newer)
    oldest = ts - age - 2 * DAY               # (「1 year ago」 can be almost 2)
    lo, hi = getattr(options, "date_from", None), getattr(options, "date_to", None)
    if lo and day_str(min(newest, now)) < str(lo):
        return -1
    if hi and day_str(max(oldest, 1.0)) > str(hi):
        return 1
    return 0

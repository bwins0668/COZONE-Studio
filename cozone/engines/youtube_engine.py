"""YouTube engine (v0.14), anonymous only, on top of the bundled yt-dlp (called at run time, never copied).

Links (``core.router``, read only): a video (watch / youtu.be / Shorts / live replay; ``&list=`` downloads that video
only), a channel (``Route.section`` '' = videos + live replays + Shorts, or just the videos / shorts / streams tab
the link names) or a playlist.  Refused pages never get here (the worker refuses them by ``Route.tab``); a YouTube
link of kind UNKNOWN without a tab does, and ends with one Chinese ``PermanentError`` (:data:`NOT_A_LINK`).

Before any request: the JS challenge solver (``js_runtime``: deno by its explicit path + the yt-dlp-ejs scripts) must
be there and run (``PermanentError`` :data:`js_runtime.SOLVER_MISSING` otherwise), deno's cache and yt-dlp's live in
``%APPDATA%\\COZONE\\cache`` (``yt_compat``; set for this worker only), remote components stay off.

One ``YtdlRunner`` per task (yt-dlp caches the player JS per extractor instance).  yt-dlp extracts and picks the
formats; the streams are fetched by ``MediaDownloader`` (video and audio in parallel, byte ranges, the task's speed
limit shared) and muxed by ffmpeg, as for B站.  ``fetch(refresh=)`` gets a callable that resolves the video once more
when a stream URL is refused (403 / 410 / expired).  Streams it cannot fetch directly go to yt-dlp's own download
(one fragment connection under a speed limit).  ``available_at`` (YouTube's pre-roll wait) is honoured.

Formats (``options.yt["codec"]``; ``options.yt`` None = compat / safe): ``compat`` = the highest resolution among H.264
and VP9 (H.264 first at the same height), AV1 only when neither exists, AAC audio first then Opus, muxed into .mp4;
``best`` = yt-dlp's own order.  The YouTube row's 画质上限 / 单个文件大小上限 apply (``YtdlRunner``).

Files: ``youtube\\<channel>\\<Beijing date>_<og_id>_<title>.mp4`` (``common.YT_OUTNAME``; the id spells '_' as '~'),
channel folders found by the UC id, playlist folders (in their owner's folder) by the list id.  「保存文案」 writes
title / description / tags / duration / link; 「仅图片」 saves the thumbnail.

Listings (``yt_listing``): lazy and flat, one page per request as they are walked; the three channel tabs count the
「连续已有」 streak and 「最多 N 条」 separately; a video counts as there by its id (a media file named with its id is
in the folder - a retitled video is not fetched again - or it was deleted from the library; ``.og_done.txt`` records
the real ids saved); a run that finds nothing new asks for the first page of each tab only.  A playlist is in its
owner's order (new videos at the end) and is walked to its end every run, as B站's 合集 / 列表.  Live / upcoming videos
are skipped until a later update; members-only /
age-restricted / private / Premium / DRM / deleted ones are recorded (``.og_ytskip.txt``) and never asked again.
A listing YouTube cuts short (a page without continuation data with ``youtube:raise_incomplete_data``, a request that
fails, a paging loop the first time it is seen) keeps its depth in the folder's marker; the next run fills the gap.
Videos of a listing run start after a random 10-20 s wait (``pace`` safe) or 3 s (fast): after the run's previous
video, and after the last video any YouTube task extracted (:class:`_PaceRecord`, shared by every YouTube worker:
consecutive subscription updates, two YouTube tasks at once, a pasted video beside a listing).  A pasted video starts
at once (and is recorded).

Errors never mean 「需要登录」.  A bot check / 「try again later」 / 429 / a blocked IP cools YouTube down for an hour:
a listing it cuts short keeps what it saved and its depth (``Emitter.rate_cut`` with 3600 s); a task it ends is
RATE_LIMITED and the scheduler's YouTube cooldown is an hour, its retry after it (``scheduler.RATE_MIN_COOLDOWN``;
nothing waits in the worker).  Members-only and the like: 「跳过：匿名无法下载（会员专享）」.  Geo blocks fail with
the proxy hint, deleted videos are not retried.

「坏了就停」: a video whose JS challenges were not solved (yt-dlp's solve-failure warning carries its id), whose format
list holds only the visionos client's formats, or whose parse failed the way a YouTube change fails («Requested
format is not available», «Failed to extract any player response» ...) is neither saved nor recorded.  If the next
requested video fails the same way, or no video is left to try, the task ends with the one TRANSIENT error
:data:`CHANGED` (a fixed first line, so three such tasks within 10 minutes start the automatic kernel update); when the
next video comes through, the odd one only fails itself.  The dry-run probe ends the same way.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from ..core.errors import (DiskFullError, LocalError, NetworkDownError, PermanentError, RateLimitedError,
                           TransientError, is_connection_error, local_kind)
from ..core.events import Emitter
from ..core.models import LinkKind, TaskSpec
from ..core.media_options import audio_output_template
from ..core.router import classify
from ..core.settings import YT_PACE_WAIT
from . import js_runtime, yt_compat
from . import yt_listing as YL
from .accounts import list_folder
from .base import (REFUSED_STATUS, Engine, MediaDownloader, TooLarge, date_check, ext_from_url, file_exists, is_dry_run,
                   make_session, user_dir, write_caption)
from .common import (YT_OUTNAME, ListDepth, finish_listing, full_scan_note, gap_tail, limit_text, merge_streams, og_id,
                     plan_scan, run_range)
from .netdisk import close_quietly
from .ytdl_runner import YtdlRunner

WATCH_URL = "https://www.youtube.com/watch?v={id}"
DEFAULT_YT = {"codec": "compat", "pace": "safe"}
# 兼容优先: H.264 / VP9 (highest resolution, H.264 first at the same height), else anything (AV1); AAC first, then Opus
FORMAT_COMPAT = ("bv[vcodec~='^(avc1|vp0?9)']+ba[acodec^=mp4a]/bv[vcodec~='^(avc1|vp0?9)']+ba"
                 "/bv+ba[acodec^=mp4a]/bv+ba/b")
SORT_COMPAT = ("res", "vcodec:h264", "fps")
RATE_WAIT = 3600.0                  # s: how long YouTube cools down after a rate limit
AVAILABLE_MAX = 300.0               # s: the longest pre-roll wait honoured
UC_RE = re.compile(r"UC[0-9A-Za-z_-]{22}")
OTHER_OWNER = "其他"                # a playlist without an owner (subscriptions.FALLBACK_AUTHORS)
_VID_RE = re.compile(r"\[youtube[^\]]*\] ([0-9A-Za-z_-]{11}): ")
_SOLVE_RE = re.compile(r"n challenge solving failed|Signature solving failed", re.I)
_BLOCK_RE = re.compile(r"HTTP Error (?:403|429)|Too Many Requests|not a bot", re.I)
PACE_FUTURE = 5.0                   # s: a pace record further ahead than this (the clock went back) is ignored
# file names (youtube-1): the folder goes to yt-dlp's ``paths['home']`` (its ``trim_file_name`` then cuts the file name
# only), and the title is cut so that a video's longest temp file (<stem> + TEMP_TAIL) fits PATH_MAX characters
PATH_MAX = 259                      # characters: the longest path this machine's Python opens (MAX_PATH less its NUL)
TEMP_TAIL = ".f999-drc.webm.ogstream.part.json"  # native streams have an unambiguous temp suffix, even when complete
FALLBACK_TEMP = ".ogtmp"            # yt-dlp's unmerged streams stay outside the finished-media directory
TITLE_BYTES = 60                    # the title's bytes in a file name (common.YT_OUTNAME)
TITLE_MIN = 8                       # fewer than this: the folder's path is too long for any title
_sleep = time.sleep                 # (tests replace it)
_now = time.time                    # (tests replace it: the pace record is wall-clock time, shared by processes)

# ---------------------------------------------------------------------- texts
NOT_A_LINK = ("这个 YouTube 链接不是视频、频道或播放列表（例如没有视频 id 的观看链接、Premium 页面、无效的播放列表），"
              "未下载任何内容")
CHANGED = "YouTube 解析失败，疑似改版"
CHANGED_TAIL = "这次没有保存降低画质的文件；yt-dlp 内核更新后会重试（同类失败多次时会自动更新内核）"
CHANGED_ONE = "解析失败，疑似 YouTube 改版：这次不保存，下次再试"
RATE_TEXT = "YouTube 限流（{why}）：1 小时内不再启动 YouTube 的新任务"
RATE_WHYS = {"bot": "要求验证不是机器人", "later": "请稍后再试", "429": "请求过多", "ip": "IP 可能被拦截",
             "403": "请求被拒绝", "stream": "视频流被拒绝"}
# youtube-2: a video whose streams googlevideo still refuses after its one re-extraction fails by itself; the second
# such video in a row stops the listing like a rate limit (it is not extracted again)
STREAM_REFUSED = "YouTube 拒绝了视频流（HTTP {status}），重新解析一次后仍被拒绝：下次再试"
STREAMS_STOP = ("YouTube 拒绝了视频流（HTTP {status}）：连续两个视频都这样，按限流处理，停止这次列表"
                "（1 小时内不再启动 YouTube 的新任务）")
SKIP_TEXT = "跳过：匿名无法下载（{why}）"
LATER_TEXTS = {"upcoming": "跳过：首映 / 直播还没开始，之后的更新再看",
               "live": "跳过：正在直播，直播结束后的更新再下载",
               "post_live": "跳过：直播刚结束、回放还在处理，之后的更新再下载"}
SINGLE_LATER = {"upcoming": "首映 / 直播还没开始，未下载任何内容（开始并结束后再粘贴链接下载）",
                "live": "正在直播，未下载任何内容（直播结束后再粘贴链接下载回放）",
                "post_live": "直播刚结束、回放还在处理，未下载任何内容（稍后再粘贴链接下载）"}
GEO_TEXT = "地区限制：这个视频在当前网络所在的地区不能播放（可以在 设置 里给 YouTube 单独设置代理后重试）"
GONE_TEXT = "视频不存在、已删除或不可用"
LIST_GONE = "这个 YouTube 频道 / 播放列表不存在、已删除或不公开，未下载任何内容"
NO_TAB = "这个 YouTube 频道没有「{label}」页，未下载任何内容"
FAILED_TEXT = "下载失败：{text}"
PACE_FIRST = "YouTube 防限流：距上一个 YouTube 视频的请求不到 {gap:.0f} 秒，等待 {wait:.0f} 秒后开始"
PACE_NEXT = "YouTube 防限流：等待 {wait:.0f} 秒后处理下一个视频"
PACE_MORE = "YouTube 防限流：另一个 YouTube 任务刚请求过视频，再等待 {wait:.0f} 秒"
HELD_CAPPED = ("{label}：{n} 个视频超过大小上限（之前已记下；改了单个文件大小上限、画质上限或编码偏好后再检查），"
               "没有再请求")
HELD_GEO = ("{label}：{n} 个视频在当前网络所在的地区不能播放（之前已记下；YouTube 的代理设置改变或 {days} 天后"
            "再检查），没有再请求")
LONG_PATH = ("保存位置的路径太长（{n} 个字符：{folder}），放不下 YouTube 视频的文件名：请在 设置 里换一个路径更短的"
             "下载目录，未下载任何内容")
NAME_CUT = "文件名不完整（{name}：没有日期和视频 id，或者不在这个文件夹里），这次不保存"

# ---------------------------------------------------------------------- outcomes and the error table
OK, EXISTS, CAPPED, OUT_OF_RANGE = "ok", "exists", "capped", "out_of_range"
RATE, CHANGE, ANON, LATER, GEO, GONE, NET, LOCAL, OTHER = (
    "rate", "changed", "anon", "later", "geo", "gone", "net", "local", "other")
REFUSED = "refused"                 # the streams still refused (HTTP 403 / 410) after the video's re-extraction
NO_AUDIO = "no_audio"
NO_AUDIO_TEXT = "当前内容没有可用的独立音轨；未保存视频，也不会回退下载混合音视频"
PASSED = (OK, EXISTS, CAPPED, OUT_OF_RANGE)      # outcomes that prove the parse worked
# flat entries' ``availability`` an anonymous run can never fetch -> the skip ledger's key
AVAIL_SKIPS = {"subscriber_only": "members", "premium_only": "premium", "needs_auth": "age", "private": "private"}

# yt-dlp's texts (YouTube's own reasons and yt-dlp's wording, _video.py 4070-4082 with the --cookies hint) -> kind,
# checked in order: the first match wins
RULES: tuple = (
    (ANON, "age", re.compile(r"confirm your age|age[- ]restricted|inappropriate for some users", re.I)),
    (RATE, "bot", re.compile(r"not a bot|captcha", re.I)),
    (RATE, "later", re.compile(r"try again later|rate-limited by YouTube", re.I)),
    (RATE, "429", re.compile(r"HTTP Error 429|Too Many Requests", re.I)),
    (RATE, "ip", re.compile(r"Your IP is likely being blocked", re.I)),
    (ANON, "members", re.compile(r"members-only|members only|Join this channel|channel'?s members|members on level",
                                 re.I)),
    (ANON, "premium", re.compile(r"\bPremium\b|requires payment", re.I)),
    (ANON, "private", re.compile(r"Private video|(?:video|playlist) is private|been made private", re.I)),
    (ANON, "drm", re.compile(r"DRM protected", re.I)),
    (LATER, "upcoming", re.compile(r"Premieres? in|Premiere will begin|live event will begin|will begin in|"
                                   r"is scheduled|starts in", re.I)),
    (LATER, "live", re.compile(r"is live now|currently live", re.I)),
    (GEO, "geo", re.compile(r"not made this video available in your country|not available (?:from|in) your "
                            r"(?:location|country)|blocked it in your country|geo[- ]?restrict", re.I)),
    # (a page or API request refused; a refused stream - "unable to download video data" - only fails its video)
    (RATE, "403", re.compile(r"(?:webpage|API page|JSON metadata): HTTP Error 403", re.I)),
    (GONE, "gone", re.compile(r"has been removed|no longer available|been terminated|Video unavailable|"
                              r"video is unavailable|recording is not available|does not exist|"
                              r"(?:webpage|API page|JSON metadata): HTTP Error (?:40[04]|410)", re.I)),
    (CHANGE, "parse", re.compile(r"Requested format is not available|Only images are available|Failed to extract any "
                                 r"player response|yt initial data|No video formats found|n challenge solving failed|"
                                 r"Signature solving failed", re.I)),
)


@dataclass
class Problem:
    kind: str
    why: str = ""
    text: str = ""

    @property
    def short(self) -> str:
        return " ".join(str(self.text or self.why).split())[:200]

    @property
    def msg(self) -> str:
        """The Chinese line for the task log / a failed video."""
        if self.kind == ANON:
            return SKIP_TEXT.format(why=YL.SKIP_WHYS.get(self.why, self.why))
        if self.kind == GONE:
            return "跳过：" + GONE_TEXT
        if self.kind == LATER:
            return LATER_TEXTS.get(self.why, LATER_TEXTS["upcoming"])
        if self.kind == GEO:
            return GEO_TEXT
        if self.kind == RATE:
            return RATE_TEXT.format(why=RATE_WHYS.get(self.why, "请求过多"))
        if self.kind == CHANGE:
            return CHANGED_ONE
        if self.kind == REFUSED:
            return STREAM_REFUSED.format(status=self.why or "403")
        return FAILED_TEXT.format(text=self.short)


def classify_text(text: str, warnings=()) -> Problem:
    """What yt-dlp's error ``text`` means (``warnings``: the video's own warnings - a player request refused for every
    client is a block, not a change)."""
    t = str(text or "")
    if local_kind(t):
        return Problem(LOCAL, local_kind(t), t)
    for kind, why, pat in RULES:
        if pat.search(t):
            if kind == CHANGE and any(_BLOCK_RE.search(str(w)) for w in warnings):
                return Problem(RATE, "429" if "429" in " ".join(map(str, warnings)) else "403", t)
            return Problem(kind, why, t)
    if is_connection_error(t):
        return Problem(NET, "", t)
    return Problem(OTHER, "", t)


@dataclass
class Outcome:
    kind: str
    problem: Optional[Problem] = None
    older: bool = False             # OUT_OF_RANGE: the video is older than the date range


def refused_status(err: BaseException) -> int:
    """The HTTP status of a stream request googlevideo refused (``base.REFUSED_STATUS``: 403 / 410), 0 for any other
    error."""
    code = getattr(getattr(err, "response", None), "status_code", None)
    return int(code) if code in REFUSED_STATUS else 0


def visionos_only(formats) -> bool:
    """Every stream URL of ``formats`` names the visionos client (``c=VISIONOS``): what is left when the JS challenges
    of the other clients were not solved - a lower ladder.  False when the URLs name no client."""
    seen = set()
    for f in formats or ():
        url = str((f or {}).get("url") or "")
        if not url.startswith("http"):
            continue
        c = (parse_qs(urlparse(url).query).get("c") or [""])[0].upper()
        if c:
            seen.add(c)
    return bool(seen) and all(c.startswith("VISION") for c in seen)


def _direct(f: dict) -> bool:
    return bool(f.get("url")) and not f.get("fragments") and (f.get("protocol") or "https") in ("http", "https")


def _copy(info: dict) -> dict:
    """A copy yt-dlp's format selection may change (the raw dict stays for another selection)."""
    out = dict(info)
    for key in ("formats", "thumbnails"):
        if isinstance(info.get(key), list):
            out[key] = [dict(x) if isinstance(x, dict) else x for x in info[key]]
    return out


def title_budget(folder) -> int:
    """How many bytes of the title a file name in ``folder`` gets: ``<date>_<og_id>_<title>`` plus :data:`TEMP_TAIL`
    stays within :data:`PATH_MAX` characters (a title byte is never less than a character), at most
    :data:`TITLE_BYTES`; below :data:`TITLE_MIN` the folder's path is too long (youtube-1)."""
    fixed = len(str(folder)) + 1 + len("20240101_") + 11 + 1 + len(TEMP_TAIL)
    return min(TITLE_BYTES, PATH_MAX - fixed)


def outname(n: int) -> str:
    """``common.YT_OUTNAME`` with the title cut to ``n`` bytes."""
    return YT_OUTNAME.replace(f".{TITLE_BYTES}B", f".{int(n)}B")


class _Watch:
    """「坏了就停」 (module docstring): the videos whose parse looked like a YouTube change wait here; while one does,
    the skip reports of known videos are held back, so a task in which nothing came through ends FAILED."""

    def __init__(self, em):
        self.em = em
        self.pending: list[tuple[str, str, bool]] = []      # (video id, why, announced)
        self.held: list = []

    def report(self, fn) -> None:
        if self.pending:
            self.held.append(fn)
        else:
            fn()

    def changed(self, vid: str, why: str, announced: bool) -> bool:
        """Record one; True when it is the second in a row (the task stops)."""
        stop = bool(self.pending)
        self.pending.append((vid, why, announced))
        return stop

    def passed(self) -> None:
        """A video came through: the pending ones were odd videos, each fails by itself."""
        for vid, why, announced in self.pending:
            if not announced:
                self.em.add_total(1)
            self.em.file("fail", og_id(vid), f"{CHANGED_ONE}（{why[:160]}）")
        self.pending.clear()
        held, self.held = self.held, []
        for fn in held:
            fn()

    def error(self) -> Optional[TransientError]:
        if not self.pending:
            return None
        detail = "；".join(f"{vid}：{why[:160]}" for vid, why, _ in self.pending[:3])
        return TransientError(f"{CHANGED}\n{CHANGED_TAIL}（{detail}）")


class _Refresher:
    """``MediaDownloader.fetch(refresh=)`` of one video: when a stream URL is refused, the video is resolved once
    more (one extraction for all its streams) and the same format's new URL is handed back; asked again for the
    same format, it hands back nothing (the download fails as before).  ``again`` False (youtube-2: the streams of
    the run's previous video were refused even so): no extraction, nothing handed back."""

    def __init__(self, eng: "YouTubeEngine", url: str, vid: str, again: bool = True):
        self.eng, self.url, self.vid = eng, url, vid
        self.again = bool(again)
        self.lock = threading.Lock()
        self.fresh: Optional[dict] = None
        self.asked: set = set()
        self.problem: Optional[Problem] = None

    @property
    def used(self) -> bool:
        return self.fresh is not None

    def hook(self, f: dict):
        fid = str(f.get("format_id") or "")
        return lambda *a, **k: self.urls(fid)

    def urls(self, fid: str) -> list:
        with self.lock:
            if fid in self.asked or not self.again:
                return []
            self.asked.add(fid)
            if self.fresh is None:
                self.eng.em.log(f"{self.vid}：下载地址失效，重新解析一次后接着下载")
                raw, problem = self.eng._extract(self.url, self.vid)
                self.problem = problem
                self.fresh = raw if (raw and problem is None) else {}
            f = next((x for x in self.fresh.get("formats") or () if str(x.get("format_id")) == fid and x.get("url")),
                     None)
        return [f["url"]] if f else []


class _PaceRecord:
    """When a YouTube video was last extracted, shared by every YouTube worker (``yt_compat.pace_file``, written
    atomically when each extraction starts and ends).  A record that cannot be read, or that lies more than
    :data:`PACE_FUTURE` ahead (the clock went back), counts as none."""

    def __init__(self):
        try:
            self.path: Optional[Path] = yt_compat.pace_file()
        except Exception:  # noqa: BLE001 - no app folder: no shared record, the run's own pace still holds
            self.path = None

    def last(self) -> float:
        if self.path is None:
            return 0.0
        try:
            t = float(json.loads(self.path.read_text("utf-8"))["at"])
        except Exception:  # noqa: BLE001 - whatever is in the file (a huge number, deep nesting ...): no record
            return 0.0
        return t if math.isfinite(t) and 0 < t <= _now() + PACE_FUTURE else 0.0

    def mark(self) -> None:
        if self.path is None:
            return
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps({"at": _now(), "pid": os.getpid()}), "utf-8")
            for attempt in range(3):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:     # (another worker reading or replacing it this very moment)
                    if attempt == 2:
                        raise
                    time.sleep(0.01)
        except OSError:                     # (given up: the other worker's time is as good)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


class _Run:
    """One listing run's state across its tabs."""

    def __init__(self):
        self.cuts: list[tuple[str, ListDepth]] = []
        self.partial = False
        self.stop = False
        self.rate: Optional[tuple] = None          # (problem, tab, depth)
        self.offset = 0                             # youtube-4: the depths of the tabs walked to their end so far
        self.other: list[str] = []                  # youtube-5: the marker's notes about tabs this run does not walk


class _YouTubeLedger(YL.Ledger):
    """Keep old unmarked media completion while separating newly requested audio."""

    def __init__(self, *args, audio_only=False, **kwargs):
        self.audio_only = audio_only
        super().__init__(*args, **kwargs)

    def _current_files(self, paths):
        return paths if self.audio_only else [p for p in paths if not p.stem.lower().endswith('.og-audio')]

    def files_for(self, vid):
        return self._current_files(super().files_for(vid))

    def deleted_for(self, vid):
        return self._current_files(super().deleted_for(vid))


def shifted(depth: ListDepth, offset: int) -> ListDepth:
    """youtube-4: the depth of a cut in a later tab of a whole channel, after ``offset`` (the depths of the tabs this
    run walked to their end before it) - one marker depth for the three tabs, so a cut in the Shorts tab that got
    deeper into it is progress although it is above the depth the videos tab reached.  A tab cut before any video that
    was there before (``value`` 0: its round does not count) stays as it is."""
    if offset <= 0 or depth.value <= 0:
        return depth
    out = ListDepth()
    out.listed, out.fresh, out._old = depth.listed + int(offset), depth.fresh, depth._old
    return out


class YouTubeEngine(Engine):
    name = "youtube"

    def _audio_only(self) -> bool:
        # The old images-only action stays a thumbnail request even with the new
        # default audio flag. Only an explicit audio-only choice extracts a track.
        return not self.o.videos and not self.o.images and getattr(self.o, 'audios', False) is True

    @staticmethod
    def _audio_selection(info: dict) -> bool:
        formats = info.get('requested_formats') or [info]
        return bool(formats) and all(isinstance(row, dict) and row.get('vcodec') == 'none'
            and row.get('acodec') not in (None, '', 'none') for row in formats)

    # ------------------------------------------------------------ entry
    def _setup(self, spec: TaskSpec, em: Emitter, listing: bool = False) -> None:
        """The task's state (``options.yt`` None or junk: compat / safe)."""
        self.spec, self.em, self.o = spec, em, spec.options
        yt = spec.options.yt if isinstance(spec.options.yt, dict) else {}
        self.yt = {**DEFAULT_YT, **{k: v for k, v in yt.items() if k in DEFAULT_YT and v}}
        self.dry = is_dry_run(spec)
        self.listing_run = listing
        self.yr: Optional[YtdlRunner] = None
        self._dl: Optional[MediaDownloader] = None
        self._warns: dict[str, list] = {}
        self._no_runtime = False
        self._requested = 0
        self._folders: set[Path] = set()
        self._refused = False               # youtube-2: the last requested video's streams were refused (REFUSED)
        self.watch = _Watch(em)
        self.pace = _PaceRecord()

    def run(self, spec: TaskSpec, em: Emitter) -> None:
        self._setup(spec, em)
        route = classify(spec.url)
        if route.tab:
            from ..core.worker import tab_error

            raise tab_error(route)
        if route.kind not in (LinkKind.SINGLE, LinkKind.PROFILE, LinkKind.COLLECTION) or not route.ident:
            raise PermanentError(NOT_A_LINK)
        if not self.o.videos and not self.o.images and not self._audio_only():
            raise PermanentError("YouTube 没有可下载的所选内容：请选择视频、封面图片或仅音频")
        choice = getattr(self.o, "youtube_subtitles", None)
        if choice:
            from ..core.youtube_subtitles import clean_intent

            choice = clean_intent(choice)
            if route.kind != LinkKind.SINGLE or choice["video_id"] != route.ident:
                raise PermanentError("字幕选择不属于当前单视频；频道/列表不会批量读取字幕")
        st = js_runtime.runtime_status()
        if not st["ok"]:
            head = js_runtime.SOLVER_UNPAIRED if st["note"] == js_runtime.UNPAIRED else js_runtime.SOLVER_MISSING
            raise PermanentError(f"{head}\n{st['note']}")
        env = yt_compat.deno_env()
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.listing_run = route.kind != LinkKind.SINGLE
        try:
            self.yr = self._runner(self.listing_run)
            self._solver_runs()
            em.log("YouTube 匿名模式（不登录）：会员专享 / 年龄限制 / 私享视频会跳过；画质："
                   + ("画质优先" if self.yt["codec"] == "best" else "兼容优先（H.264 / VP9）"))
            if route.kind == LinkKind.SINGLE:
                self._single(route)
            else:
                self._listing(route)
        finally:
            interrupted = sys.exc_info()[0] is not None
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            if self._dl is not None:
                try:
                    if not interrupted:
                        self._dl.pool.shutdown(wait=True)
                    else:
                        pool = getattr(self._dl, "pool", None)
                        if pool is not None:
                            try:
                                pool.shutdown(wait=False, cancel_futures=True)
                            except Exception:  # noqa: BLE001
                                pass
                finally:
                    close_quietly(self._dl)
                    close_quietly(getattr(self._dl, "session", None))
            if self.yr is not None:
                close_quietly(self.yr)
            for folder in self._folders:
                try:
                    os.rmdir(Path(folder) / FALLBACK_TEMP)
                except OSError:
                    pass                         # keep nonempty interrupted streams for resume

    # ------------------------------------------------------------ yt-dlp
    def _dated(self) -> bool:
        return bool(self.o.date_from or self.o.date_to)

    def _runner(self, listing: bool) -> YtdlRunner:
        o = self.o
        args = {"youtube": {"raise_incomplete_data": ["true"], "skip": ["hls", "dash"]}}
        if listing and self._dated():
            args["youtubetab"] = {"approximate_date": ["true"]}
        extra = {**js_runtime.ytdlp_params(), "noplaylist": True, "extractor_args": args,
                 "writeautomaticsub": bool(getattr(o, "youtube_subtitles", None)),
                 "subtitleslangs": ["-all"], "writesubtitles": False,
                 # yt-dlp only extracts (MediaDownloader fetches): one attempt per level, as for B站
                 "extractor_retries": 1, "retries": 1, "fragment_retries": 1}
        if listing:
            # (no second request per playlist for its unavailable entries: an anonymous run cannot fetch them)
            extra["compat_opts"] = ["no-youtube-unavailable-videos"]
        if self._audio_only():
            extra['format'] = 'bestaudio'
        elif self.yt["codec"] != "best":
            extra.update(format=FORMAT_COMPAT, format_sort=list(SORT_COMPAT))
        if int(getattr(o, "speed_limit_kb", 0) or 0) > 0:
            extra["concurrent_fragment_downloads"] = 1       # yt-dlp limits each fragment connection by itself
        # (the folder is yt-dlp's ``paths['home']``, never part of the template: ``_set_folder``)
        initial_folder = Path(self.spec.out_dir) / self.spec.platform
        extra["paths"] = {"home": str(initial_folder), "temp": str(initial_folder / FALLBACK_TEMP)}
        template = audio_output_template(o, YT_OUTNAME) if self._audio_only() else YT_OUTNAME
        runner = YtdlRunner(replace(self.spec, cookies=None), self.em, template, extra_opts=extra,
                            info_hook=self._info_hook, caption_hook=self._caption if o.captions else None,
                            date_filter=listing, warning_hook=self._on_warning)
        if self._audio_only():
            # The shared runner's optional debug format must not turn this
            # explicit request into a muxed/video download. yt-dlp caches the
            # selector at construction, so update that cache as well as params.
            runner.ydl.params['format'] = 'bestaudio'
            runner.ydl.format_selector = runner.ydl.build_format_selector('bestaudio')
            original_filter = runner.ydl.params['match_filter']

            def audio_filter(info, *, incomplete=False):
                result = original_filter(info, incomplete=incomplete)
                if result or incomplete:
                    return result
                return None if self._audio_selection(info) else NO_AUDIO_TEXT

            runner.ydl.params['match_filter'] = audio_filter
        return runner

    def _solver_runs(self) -> None:
        """yt-dlp's own look at deno (``deno --version``, no request): it must run and be new enough."""
        try:
            rt = self.yr.ydl._js_runtimes.get(js_runtime.RUNTIME)
            info = rt.info if rt is not None else None
        except Exception:  # noqa: BLE001
            info = None
        if info is None or not info.supported:
            where = js_runtime.deno_path() or "（没有找到）"
            raise PermanentError(f"{js_runtime.SOLVER_MISSING}\ndeno 无法运行：{where}")

    def _info_hook(self, info: dict) -> None:
        info["og_id"] = og_id(info.get("id") or "")
        if not info.get("og_date"):
            info["og_date"] = YtdlRunner.og_day(info)

    def _on_warning(self, msg: str) -> None:
        m = _VID_RE.search(msg)
        if m:
            self._warns.setdefault(m.group(1), []).append(msg)
        if "No supported JavaScript runtime" in msg:
            self._no_runtime = True

    def _set_folder(self, folder: Path) -> None:
        """The folder the videos are saved in: yt-dlp's ``paths['home']`` - with the folder inside the template its
        ``trim_file_name`` cut the whole path to 120 characters and took the date, id and title away (youtube-1) - and
        the title cut to what fits there (``title_budget``); a folder too long for any title ends the task."""
        n = title_budget(folder)
        if self._audio_only():
            n -= len('.og-audio')
        if n < TITLE_MIN:
            raise PermanentError(LONG_PATH.format(n=len(str(folder)), folder=folder))
        self.yr.ydl.params["paths"] = {"home": str(folder), "temp": str(folder / FALLBACK_TEMP)}
        self._folders.add(folder)
        template = outname(n)
        self.yr.ydl.params["outtmpl"]["default"] = (
            audio_output_template(self.o, template) if self._audio_only() else template)

    @staticmethod
    def _misnamed(path: Path, vid: str, folder: Path) -> Optional[Problem]:
        """A name yt-dlp made that is not ``<date>_<og_id>_<title>`` in ``folder`` (never saved, never counted as
        there: youtube-1); None for a right one."""
        if YL.Ledger.token_of(path.name) == og_id(vid) and Path(path).parent == Path(folder):
            return None
        return Problem(OTHER, "", NAME_CUT.format(name=path.name or str(path)))

    def _ledger(self, folder: Path) -> YL.Ledger:
        """The folder's id ledger with this run's conditions of the lasting skips (youtube-3, ``YL.COND_WHYS``): the
        size cap with the 画质上限 and 编码偏好 it was judged with, and the proxy (a hash: no address is written)."""
        o = self.o
        cap = f"{int(getattr(o, 'max_file_mb', 0) or 0)}/{int(getattr(o, 'max_height', 0) or 0)}/{self.yt['codec']}"
        if self._audio_only():
            cap += '/audio'
        proxy = str(self.spec.proxy or "")
        geo = hashlib.sha1(proxy.encode("utf-8")).hexdigest()[:8] if proxy else "-"
        return _YouTubeLedger(folder, self.dry, conds={"capped": cap, "geo": geo}, now=_now(),
                              audio_only=self._audio_only(), media_options=o if self._audio_only() else None)

    def _downloader(self) -> MediaDownloader:
        if self._dl is None:
            s = make_session(replace(self.spec, cookies=None))
            s.cookies.clear()                       # googlevideo needs no cookies (anonymous only)
            self._dl = MediaDownloader(self.spec, self.em, s)
        return self._dl

    def _pace(self) -> None:
        """The wait before a listing run's video (``options.yt["pace"]``, never shorter than the task's request
        interval, which the scheduler's adaptive throttle raises): the pace after this run's previous video, and
        after the last video any YouTube task extracted (``_PaceRecord``, read again after each wait: a video another
        task extracted meanwhile pushes it on).  A run's first video waits only while that pace has not passed; a run
        that extracts nothing never waits.  A plain sleep like every wait of the worker (取消 / 暂停 end it)."""
        lo, hi = YT_PACE_WAIT.get(self.yt["pace"], YT_PACE_WAIT["safe"])
        gap = max(random.uniform(lo, hi), float(self.o.sleep or 0))
        seen, now = self.pace.last(), _now()
        after = seen + gap - now if seen else 0.0
        # (known (b): every wait of half a second or more is an info line - the task row says what the task waits for)
        if self._requested > 0:
            wait = max(gap, after)
            if wait >= 0.5:
                self.em.log(PACE_NEXT.format(wait=wait))
        else:
            wait = after
            if wait >= 0.5:
                self.em.log(PACE_FIRST.format(gap=gap, wait=wait))
        while wait > 0:
            _sleep(wait)
            last = self.pace.last()
            if last <= seen:
                return
            seen = last
            wait = seen + gap - _now()
            if wait >= 0.5:
                self.em.log(PACE_MORE.format(wait=wait))

    # ------------------------------------------------------------ one video
    def _extract(self, url: str, vid: str) -> tuple[Optional[dict], Optional[Problem]]:
        """The video's info as YoutubeIE gives it (no format selection), or what went wrong."""
        yr = self.yr
        self._warns.pop(vid, None)
        n = len(yr.errors)
        self.pace.mark()                    # (the requests to YouTube start: the next video of any task waits after it)
        try:
            raw = yr.ydl.extract_info(url, download=False, process=False)
        except Exception as e:  # noqa: BLE001 - yt-dlp reports most errors itself
            yr.errors.append(f"{type(e).__name__}: {e}")
            raw = None
        self.pace.mark()
        if self._no_runtime:
            raise PermanentError(f"{js_runtime.SOLVER_MISSING}\nyt-dlp 没有找到可用的 JS 运行时")
        errs, warns = yr.errors[n:], self._warns.get(vid, [])
        if not raw:
            return None, classify_text((errs or ["解析视频信息失败"])[-1], warns)
        if (raw.get("_type") or "video") != "video":
            return None, Problem(OTHER, "", "这个链接不是单个视频")
        live = raw.get("live_status")
        if live in ("is_live", "is_upcoming", "post_live"):
            return raw, Problem(LATER, {"is_live": "live", "is_upcoming": "upcoming"}.get(live, "post_live"))
        # (「仅图片」 takes no format: its cover is the same whether the formats were solved or not)
        solve = [w for w in warns if _SOLVE_RE.search(str(w))]
        if solve and (self.o.videos or self._audio_only()):
            return raw, Problem(CHANGE, "solve", str(solve[0]))
        if visionos_only(raw.get("formats")):
            if any(_BLOCK_RE.search(str(w)) for w in warns):
                return raw, Problem(RATE, "403", next(str(w) for w in warns if _BLOCK_RE.search(str(w))))
            if self.o.videos or self._audio_only():
                return raw, Problem(CHANGE, "visionos", "只剩 visionos 客户端的格式（其他客户端的格式没有解出来）")
        if self._audio_only() and not any(self._audio_selection(row)
                for row in raw.get('formats') or () if isinstance(row, dict)):
            return raw, Problem(NO_AUDIO, '', NO_AUDIO_TEXT)
        return raw, None

    def _select(self, raw: dict) -> tuple[Optional[dict], Optional[Problem]]:
        yr = self.yr
        if self._audio_only() and not any(self._audio_selection(row)
                for row in raw.get('formats') or () if isinstance(row, dict)):
            return None, Problem(NO_AUDIO, '', NO_AUDIO_TEXT)
        n = len(yr.errors)
        try:
            info = yr.ydl.process_ie_result(_copy(raw), download=False)
        except Exception as e:  # noqa: BLE001 - e.g. 「Requested format is not available」
            return None, classify_text(f"{type(e).__name__}: {e}", self._warns.get(str(raw.get("id")), []))
        if not info or (info.get("_type") or "video") != "video":
            return None, classify_text((yr.errors[n:] or ["选择格式失败"])[-1])
        if self._audio_only() and not self._audio_selection(info):
            return None, Problem(NO_AUDIO, '', NO_AUDIO_TEXT)
        return info, None

    def _announced(self, vid: str) -> bool:
        return vid in getattr(self.yr, "_announced", {})

    def _fail(self, vid: str, msg: str) -> None:
        if not self._announced(vid):
            self.em.add_total(1)
        self.em.file("fail", og_id(vid), msg)

    def _report_known(self, files: list) -> None:
        for p in files:
            self.em.add_total(1)
            self.em.file("skip", str(p), "已下载过")

    def _get(self, raw: dict, url: str, folder: Path, ledger: YL.Ledger) -> Outcome:
        """Download one extracted video into ``folder`` (or its cover, 「仅图片」)."""
        yr, vid = self.yr, str(raw.get("id") or "")
        if not self.o.videos and not self._audio_only():
            return self._cover(raw, folder, ledger)
        have = ledger.known(vid)
        if have:
            self.watch.report(lambda: self._report_known(have))
            if vid not in ledger.done:
                ledger.add(vid, len(have))
            return Outcome(EXISTS)
        info, problem = self._select(raw)
        if problem is not None:
            return Outcome(problem.kind, problem)
        if self.listing_run and self._dated():
            day = YtdlRunner.og_day(info)
            dc = date_check(day, self.o) if day != "00000000" else 0
            if dc:
                self.em.log(f"日期过滤：跳过 {day} {info.get('title') or vid}", "debug")
                return Outcome(OUT_OF_RANGE, older=dc < 0)
        final = Path(yr.ydl.prepare_filename(info) or "")
        bad = self._misnamed(final, vid, folder)
        if bad is not None:
            return Outcome(OTHER, bad)
        if file_exists(final):
            self.watch.report(lambda: yr.report(info, final, downloaded=False))
            if not self.dry:
                ledger.add(vid)
            return Outcome(EXISTS)
        fmts = info.get("requested_formats") or [info]
        if not all(_direct(f) for f in fmts):
            return self._fallback(url, vid, ledger)
        yr.note_quality(info)                               # 「画质上限 …」 once per task
        capped = yr.capped_by_size(info)
        if capped:
            yr.report_capped(info, final, capped)
            return Outcome(CAPPED)
        if self.dry:
            if yr.max_bytes:                                # the same decision as a real run (unknown sizes probed)
                dl, total = self._downloader(), 0
                for f in fmts:
                    size = f.get("filesize") or dl.probe_size([f["url"]], f.get("http_headers") or {})
                    total = total + size if (size and total is not None) else None
                if dl.too_big(total):
                    yr.report_capped(info, final, f"超过大小上限 {yr.max_bytes // (1024 * 1024)} MB")
                    return Outcome(CAPPED)
            yr.report(info, final, downloaded=True)          # 「ok」 + dry-run: nothing fetched
            return Outcome(OK)
        # (youtube-2: after a video whose streams were refused even so, the next one is not resolved again)
        refresher = _Refresher(self, url, vid, again=not self._refused)
        try:
            self._wait_available(fmts)
            self._fetch(info, final, fmts, refresher)
        except TooLarge as e:                               # a stream's Content-Length over the cap
            yr.report_capped(info, final, str(e))
            return Outcome(CAPPED)
        except LocalError:
            raise
        except Exception as e:  # noqa: BLE001
            if local_kind(e) == "disk":
                raise DiskFullError(f"{type(e).__name__}: {e}") from e
            if refresher.problem is not None and refresher.problem.kind in (RATE, CHANGE):
                return Outcome(refresher.problem.kind, refresher.problem)
            status = refused_status(e)
            if status and refresher.problem is None and (refresher.used or not refresher.again):
                return Outcome(REFUSED, Problem(REFUSED, str(status), f"{type(e).__name__}: {e}"))
            if refresher.used:                              # (resolved again already: no third extraction)
                return Outcome(OTHER, Problem(OTHER, "", f"{type(e).__name__}: {e}"))
            if any(self._kept_part(final, f) for f in fmts):
                # Keep MediaDownloader's stream progress for its next attempt. It has chunk tables; yt-dlp's own
                # downloader only knows sequential .part files and cannot safely take those over.
                self.em.log(f"{vid}：直连下载失败（{type(e).__name__}: {e}），已保留下载进度，下次从断点继续", "warn")
                return Outcome(OTHER, Problem(OTHER, "", f"已保留下载进度，下次从断点继续（{type(e).__name__}: {e}）"))
            self.em.log(f"{vid}：直连下载失败（{type(e).__name__}: {e}），改用 yt-dlp 下载", "warn")
            return self._fallback(url, vid, ledger)
        yr.report(info, final, downloaded=True)
        ledger.add(vid)
        ledger.saw(final)
        return Outcome(OK)

    def _wait_available(self, fmts: list) -> None:
        """YouTube's pre-roll wait: the streams answer only from ``available_at`` on."""
        try:
            at = max(float(f.get("available_at") or 0) for f in fmts)
        except (TypeError, ValueError):
            return
        wait = at - time.time()
        if wait > 0.5:
            wait = min(wait, AVAILABLE_MAX)
            self.em.log(f"按 YouTube 的要求等待 {wait:.0f} 秒后开始下载（片头广告时间）")
            _sleep(wait)

    @staticmethod
    def _tmp(final: Path, f: dict) -> Path:
        """A native stream before the mux: ``<stem>.f<format id>.<ext>.ogstream``. The explicit suffix keeps complete
        streams out of the library and lets cleanup distinguish them from real titles ending in ``.fNNN``."""
        return final.with_name(f"{final.stem}.f{f.get('format_id') or 'x'}.{f.get('ext') or 'mp4'}.ogstream")

    @classmethod
    def _kept_part(cls, final: Path, f: dict) -> bool:
        """MediaDownloader kept this stream's progress (a .part with data; ``fetch(refresh=)`` keeps it on failure)."""
        part = cls._tmp(final, f)
        part = part.with_name(part.name + ".part")
        try:
            return part.is_file() and part.stat().st_size > 0
        except OSError:
            return False

    @staticmethod
    def _finished_stream(tmp: Path, f: dict) -> bool:
        """youtube-6: ``tmp`` is this stream as an earlier attempt finished it (its size is the format's exact
        ``filesize``; without one it is fetched again)."""
        try:
            size = int(f.get("filesize") or 0)
            return size > 0 and tmp.is_file() and tmp.stat().st_size == size
        except (OSError, TypeError, ValueError):
            return False

    def _fetch(self, info: dict, final: Path, fmts: list, refresher: _Refresher) -> None:
        """The selected streams in parallel through ``MediaDownloader``, then one ffmpeg mux (as for B站).
        youtube-6: a stream that came through stays when another one fails (and a later attempt takes it as it is:
        ``_finished_stream``); the streams go once the mux is done - or failed twice (a broken stream: yt-dlp's own
        download then starts afresh)."""
        ffmpeg = self.spec.ffmpeg if self.spec.ffmpeg and os.path.exists(self.spec.ffmpeg) else None
        if len(fmts) > 1 and not ffmpeg:
            raise RuntimeError("缺少 ffmpeg，无法合并音视频")
        final.parent.mkdir(parents=True, exist_ok=True)
        dl = self._downloader()
        tmps, futs = [], []
        for f in fmts:
            tmp = self._tmp(final, f)
            tmps.append(tmp)
            if self._finished_stream(tmp, f):
                self.em.log(f"{tmp.name}：上次已下载完整，直接使用", "debug")
                continue
            hdr = dict(f.get("http_headers") or info.get("http_headers") or {})
            futs.append(dl.pool.submit(dl.fetch, [f["url"]], tmp, hdr, f.get("filesize") or None,
                                       refresh=refresher.hook(f)))
        drop = False                             # the streams go (merged, or useless)
        try:
            errors = []
            for fut in futs:                     # wait for all before touching the temp files
                try:
                    fut.result()
                except Exception as e:  # noqa: BLE001
                    errors.append(e)
            if errors:
                drop = any(isinstance(e, TooLarge) for e in errors)         # (over the cap: never merged)
                raise next((e for e in errors if isinstance(e, (TooLarge, LocalError))), errors[0])
            if len(tmps) == 1 and f".{fmts[0].get('ext') or 'mp4'}".lower() == final.suffix.lower():
                from ..core import durable

                durable._replace(tmps[0], final, retries=durable.BACKGROUND_RETRIES, max_wait=durable.BACKGROUND_MAX_WAIT)
            else:
                try:
                    merge_streams(ffmpeg, tmps, final, self.em)
                except Exception as e:  # noqa: BLE001
                    if isinstance(e, LocalError) or local_kind(e):
                        raise                    # (a full disk: the streams stay, the next attempt merges them)
                    self.em.log(f"合并音视频失败（{str(e)[:160]}），再试一次", "debug")
                    try:
                        merge_streams(ffmpeg, tmps, final, self.em)
                    except Exception as e2:  # noqa: BLE001
                        drop = not (isinstance(e2, LocalError) or local_kind(e2))
                        raise
            drop = True
        finally:
            for t in tmps if drop else ():
                try:
                    t.unlink(missing_ok=True)
                except OSError:
                    pass

    def _fallback(self, url: str, vid: str, ledger: YL.Ledger) -> Outcome:
        """yt-dlp's own download of the video, resolved afresh (its stream URLs may have expired) and checked like the
        first parse before anything is written."""
        raw, problem = self._extract(url, vid)
        if problem is not None:
            return Outcome(problem.kind, problem)
        if self._audio_only() and not any(self._audio_selection(row)
                for row in raw.get('formats') or () if isinstance(row, dict)):
            return Outcome(NO_AUDIO, Problem(NO_AUDIO, '', NO_AUDIO_TEXT))
        yr = self.yr
        n, before = len(yr.errors), yr.ok + yr.skip + yr.capped
        ignore_errors = yr.ydl.params.get("ignoreerrors")
        try:
            # A failed fallback merge must not continue into after_move and report a nonexistent video as OK.
            # Keep the listing extractor's normal error reporting: open_listing classifies those messages itself.
            yr.ydl.params["ignoreerrors"] = False
            yr.ydl.process_ie_result(_copy(raw), download=True)
        except Exception as e:  # noqa: BLE001
            yr.errors.append(f"{type(e).__name__}: {e}")
        finally:
            yr.ydl.params["ignoreerrors"] = ignore_errors
        if yr.ok + yr.skip + yr.capped > before:
            ledger.add(vid)
            return Outcome(OK)
        p = classify_text((yr.errors[n:] or ["yt-dlp 下载失败"])[-1], self._warns.get(vid, []))
        if p.kind == LOCAL:
            raise (DiskFullError if p.why == "disk" else NetworkDownError)(p.text)
        return Outcome(p.kind, p)

    def _cover(self, raw: dict, folder: Path, ledger: YL.Ledger) -> Outcome:
        """「仅图片」: the video's thumbnail, named like its video (``YT_OUTNAME`` with the image's extension)."""
        vid = str(raw.get("id") or "")
        have = ledger.covers_for(vid)
        if have:
            self.watch.report(lambda: self._report_known(have))
            return Outcome(EXISTS)
        urls = self._thumbs(raw)
        if not urls:
            return Outcome(OTHER, Problem(OTHER, "", "这个视频没有封面"))
        day = YtdlRunner.og_day(raw)
        if self.listing_run and self._dated() and day != "00000000":
            dc = date_check(day, self.o)
            if dc:
                self.em.log(f"日期过滤：跳过 {day} {raw.get('title') or vid}", "debug")
                return Outcome(OUT_OF_RANGE, older=dc < 0)
        info = {**raw, "og_date": day, "og_id": og_id(vid), "ext": ext_from_url(urls[0]).lstrip(".")}
        path = Path(self.yr.ydl.prepare_filename(info) or "")
        bad = self._misnamed(path, vid, folder)
        if bad is not None:
            return Outcome(OTHER, bad)
        self._downloader().add(urls, path)
        if self.o.captions and not self.dry:
            self._caption({**info, "filepath": str(path)})
        return Outcome(OK)

    @staticmethod
    def _thumbs(raw: dict, most: int = 4) -> list:
        """The video's thumbnail links, best first, in yt-dlp's own order (``preference``, then width and height):
        an unprocessed result has no ``thumbnail`` yet and lists YouTube's guessed names (maxresdefault ... the
        small frame captures) worst last.  The alternatives are of the best one's type, for MediaDownloader to try
        when one is missing (an old video has no maxresdefault)."""
        thumbs = [t for t in raw.get("thumbnails") or () if isinstance(t, dict) and t.get("url")]

        def rank(t: dict) -> tuple:
            return tuple(t.get(k) if t.get(k) is not None else -1 for k in ("preference", "width", "height"))

        urls = ([str(raw["thumbnail"])] if raw.get("thumbnail") else []) + [
            str(t["url"]) for t in sorted(thumbs, key=rank, reverse=True)]
        if not urls:
            return []
        ext = ext_from_url(urls[0])
        return [u for u in dict.fromkeys(urls) if ext_from_url(u) == ext][:most]

    def _caption(self, info: dict) -> None:
        """YtdlRunner caption hook: <media stem>.txt with title / description / tags / duration / link."""
        path = info.get("filepath") or info.get("_filename")
        if not path:
            return
        p = Path(path)
        extra = {}
        tags = info.get("tags") or []
        if isinstance(tags, list) and tags:
            extra["标签"] = ", ".join(str(t) for t in tags[:30])
        try:
            d = int(info.get("duration") or 0)
        except (TypeError, ValueError):
            d = 0
        if d > 0:
            extra["时长"] = f"{d // 3600}:{d // 60 % 60:02d}:{d % 60:02d}" if d >= 3600 else f"{d // 60}:{d % 60:02d}"
        write_caption(p.parent, p.stem, platform="youtube", author=info.get("channel") or info.get("uploader") or "",
                      date=str(info.get("og_date") or info.get("upload_date") or ""),
                      url=info.get("webpage_url") or WATCH_URL.format(id=info.get("id", "")),
                      title=info.get("title") or "", text=info.get("description") or "", extra=extra)

    # ------------------------------------------------------------ folders
    def _channel_folder(self, info: dict) -> Path:
        cid = str(info.get("channel_id") or "")
        if not UC_RE.fullmatch(cid) and UC_RE.fullmatch(str(info.get("id") or "")):
            cid = str(info["id"])
        name = (info.get("channel") or info.get("uploader") or info.get("uploader_id") or cid or "YouTube")
        return user_dir(self.spec, str(name), account=cid if UC_RE.fullmatch(cid) else "")

    def _list_folder(self, ident: str, meta: dict) -> Path:
        cid = str(meta.get("channel_id") or "")
        owner = str(meta.get("channel") or meta.get("uploader") or "")
        parent = user_dir(self.spec, owner or OTHER_OWNER, account=cid if (owner and UC_RE.fullmatch(cid)) else "")
        return list_folder(self.spec, parent, str(meta.get("title") or ident), list_id=ident, limit=60)

    # ------------------------------------------------------------ a pasted video
    def _single(self, route) -> None:
        """A pasted video: no wait before it, and a parse that looks like a YouTube change has no next video to
        tell otherwise - the task ends with :data:`CHANGED` (the probe too)."""
        vid, url = route.ident, route.url
        raw, problem = self._extract(url, vid)
        if problem is None:
            folder = self._channel_folder(raw)
            self._set_folder(folder)
            ledger = self._ledger(folder)
            problem = self._get(raw, url, folder, ledger).problem
            if problem is None and getattr(self.o, "youtube_subtitles", None):
                try:
                    self._subtitles(raw, ledger, vid)
                except BaseException:
                    self.em.mark_incomplete("所选YouTube字幕尚未保存完整")
                    raise
        if problem is None:
            return
        if problem.kind == CHANGE:
            self.watch.changed(vid, problem.short, self._announced(vid))
            raise self.watch.error()
        raise self._single_error(problem)

    def _subtitles(self, raw, ledger, vid):
        from ..core.youtube_subtitles import clean_intent, selected_urls

        choice = clean_intent(self.o.youtube_subtitles)
        if choice["video_id"] != vid:
            raise PermanentError("字幕选择属于另一个视频；原URL已变化，请重新选择")
        if not choice["tracks"]:
            return
        try:
            requested = selected_urls(raw, choice)
        except ValueError as error:
            raise PermanentError(str(error)) from error
        # SDK fallback may have produced media after this run's ledger cached the directory.
        current = self._ledger(ledger.folder)
        media = (current.files_for(vid) if self.o.videos or self._audio_only()
                 else [p for p in current.covers_for(vid) if Path(p).is_file()])
        if not media:
            raise PermanentError("没有原视频文件可供字幕同目录保存；本次未保存字幕")
        parent = Path(media[0])
        for row, suffix, urls in requested:
            path = parent.with_name(parent.stem + suffix)
            self.em.add_total(1)
            if path.is_file():
                self.em.file("skip", str(path), "字幕已存在")
                continue
            if self.dry:
                self.em.file("ok", str(path), "字幕dry-run", dry_run=True)
                continue
            pending = path.with_name(path.name + ".subtitle-tmp")
            try:
                self._fetch_subtitle(urls[0], pending)
                control = getattr(self.em, "control", None)
                if control is not None:
                    control.check()
                with pending.open("rb") as stream:
                    prefix = stream.read(4096)
                if prefix.startswith(b"\xef\xbb\xbf"):
                    prefix = prefix[3:]
                header = prefix.split(b"\n", 1)[0].split(b"\r", 1)[0]
                if not (header == b"WEBVTT" or header.startswith((b"WEBVTT ", b"WEBVTT\t"))) or b"-->" in header:
                    raise ValueError("字幕响应缺少有效的 VTT 文件头")
                pending.rename(path)
                self.em.file("ok", str(path), "字幕 " + row.language)
            except Exception as error:
                pending.unlink(missing_ok=True)
                self.em.file("fail", str(path), "字幕下载未完成")
                # Stream refused_status intentionally recognizes only 403/410; subtitle HTTP errors also include 429.
                code = getattr(getattr(error, "response", None), "status_code", None)
                if code == 429:
                    raise RateLimitedError("YouTube字幕请求过于频繁，已停止后续语言下载") from error
                if isinstance(error, LocalError):
                    raise
                raise TransientError(f"字幕 {row.language} 下载失败（HTTP {code or '未知'}），未保存完整字幕；重试会重新解析链接") from error
            finally:
                pending.unlink(missing_ok=True)

    def _fetch_subtitle(self, url, pending):
        downloader = self._downloader()
        control = getattr(self.em, "control", None)

        def guarded_response(response, *_args, **_kwargs):
            original = response.iter_content

            def chunks(*args, **kwargs):
                for piece in original(*args, **kwargs):
                    if control is not None:
                        control.check()
                    yield piece

            response.iter_content = chunks
            return response

        if control is not None:
            control.check()
        hooks = downloader.session.hooks.setdefault("response", [])
        hooks.append(guarded_response)
        old_retries = downloader.retries
        downloader.retries = 1
        try:
            downloader.fetch(url, pending)
        finally:
            downloader.retries = old_retries
            if guarded_response in hooks:
                hooks.remove(guarded_response)

    def _single_error(self, p: Problem):
        if p.kind == NO_AUDIO:
            return PermanentError(NO_AUDIO_TEXT)
        if p.kind == RATE:
            # (nothing waits in the worker: the scheduler cools YouTube down an hour, scheduler.RATE_MIN_COOLDOWN)
            return RateLimitedError(f"{p.msg}\n{p.short}")
        if p.kind == ANON:
            why = YL.SKIP_WHYS.get(p.why, p.why)
            return PermanentError(f"匿名无法下载（{why}），YouTube 仅支持免登录下载\n{p.short}")
        if p.kind == LATER:
            return PermanentError(SINGLE_LATER.get(p.why, SINGLE_LATER["upcoming"]))
        if p.kind == GEO:
            return PermanentError(f"{GEO_TEXT}\n{p.short}")
        if p.kind == GONE:
            return PermanentError(f"{GONE_TEXT}\n{p.short}")
        if p.kind == LOCAL:
            return (DiskFullError if p.why == "disk" else NetworkDownError)(p.text)
        return TransientError(p.msg)

    # ------------------------------------------------------------ channels and playlists
    def _listing_error(self, text: str, route):
        p = classify_text(text)
        m = re.search(r"does not have an? (\w+) tab", text)
        if m:
            label = YL.TAB_LABELS.get(m.group(1).lower(), m.group(1))
            return PermanentError(NO_TAB.format(label=label))
        if p.kind == RATE:
            # (nothing was listed: the task fails rate limited and the scheduler cools YouTube down an hour)
            return RateLimitedError(f"{p.msg}\n{p.short}")
        if p.kind in (GONE, ANON):
            return PermanentError(f"{LIST_GONE}\n{p.short}")
        if p.kind == CHANGE:
            return TransientError(f"{CHANGED}\n{CHANGED_TAIL}（{p.short}）")
        if p.kind == LOCAL:
            return (DiskFullError if p.why == "disk" else NetworkDownError)(p.text)
        return TransientError(f"获取 YouTube 列表失败：{p.short}")

    def _listing(self, route) -> None:
        em, o = self.em, self.o
        try:
            listing = YL.open_listing(self.yr.ydl, route.url, self.yr.errors, route.section)
        except YL.ListingError as e:
            raise self._listing_error(e.text, route) from None
        meta = listing.meta
        collection = route.kind == LinkKind.COLLECTION
        folder = self._list_folder(route.ident, meta) if collection else self._channel_folder(meta)
        self._set_folder(folder)
        ledger = self._ledger(folder)
        spec = self.spec
        if collection:
            # a playlist is in its owner's order (YouTube adds new videos at the end): no newest-first incremental
            # stop, it is walked to its end every run like B站's 合集 / 列表 (a video that is there costs no request)
            spec = replace(spec, options=replace(o, stop_on_existing=0))
        tabs = listing.tabs()
        run = _Run()
        # youtube-5: the folder's marker is about the cut of a tab this run does not walk (a link of another tab of
        # the channel): this run neither clears it nor counts a round, and its own cut keeps that note
        labels = [t.label for t in tabs]
        run.other = YL.other_cuts(folder, labels)
        # Another tab's gap cannot be filled here.  Keep its marker, but do not force this subscription to scan
        # everything on every update (or record this tab's date/count range as covering the other tab's gap).
        plan = plan_scan(spec, em, folder, ignore_marker=YL.cuts_only_elsewhere(folder, labels))
        if plan.forced:
            em.warn(full_scan_note(folder, limit_text(o), run_range(o)))
        loops = YL.earlier_loops(folder)
        title = meta.get("title") or meta.get("channel") or route.ident
        what = "播放列表" if collection else "频道"
        em.log(f"YouTube {what}：{title}（{'、'.join(t.label for t in tabs)}）→ {folder}")
        for tab in tabs:
            self._walk(tab, folder, ledger, plan.limit, loops, run)
            if run.stop:
                break
        if run.rate is not None:
            self._rate_end(run, folder, plan.limit)
            return
        err = self.watch.error()
        if err is not None:
            raise err
        if not run.cuts and not (em.ok + em.skip + em.fail):
            em.warn("没有找到任何视频")
        depth = run.cuts[0][1] if (run.cuts and not run.other) else None
        if run.cuts:
            em.warn(f"列表未完整：{gap_tail(em, folder, depth)}")
        finish_listing(em, folder, complete=not run.cuts, reason="；".join([n for n, _ in run.cuts] + run.other),
                       partial=run.partial or self._dated() or bool(run.other), depth=depth,
                       rescope="；".join(run.other))

    def _walk(self, tab: YL.Tab, folder: Path, ledger: YL.Ledger, stop_after: int, loops: set, run: _Run) -> None:
        """One tab, newest first: the streak and 「最多 N 条」 of its own."""
        em, o = self.em, self.o
        depth = ListDepth()
        streak = taken = older = recorded = 0
        held: dict[str, int] = {}                  # youtube-3: lasting skips whose condition holds (YL.COND_WHYS)
        now = time.time()
        it = iter(tab)
        ended, cuts = False, len(run.cuts)
        while True:
            try:
                entry = next(it)
            except StopIteration:
                ended = True
                break
            except Exception as e:  # noqa: BLE001 - the next page could not be listed
                self._cut(tab, depth, e, run)
                return
            vid = str(entry["id"])
            if self._dated():
                d = YL.coarse_date(entry.get("timestamp"), o, now)
                if d:
                    depth.post(None)
                    older = older + 1 if d < 0 else 0
                    if older >= YL.OLDER_STREAK and tab.newest_first:
                        em.log(f"日期过滤：「{tab.label}」已到达起始日期之前，停止获取更早的")
                        break
                    continue
            if o.max_items and taken >= o.max_items:
                run.partial = True
                break
            taken += 1
            media = o.videos or self._audio_only()
            known = ledger.known(vid) if media else ledger.covers_for(vid)
            why = ledger.skipped(vid) if not known else ""
            depth.post(bool(known or why))
            if known or why:
                if known:
                    self.watch.report(lambda files=known: self._report_known(files))
                    if media and vid not in ledger.done:
                        ledger.add(vid, len(known))
                elif why in YL.COND_WHYS:
                    held[why] = held.get(why, 0) + 1
                else:
                    recorded += 1
                streak += 1
                if stop_after and streak >= stop_after:
                    em.log(f"增量更新：「{tab.label}」连续 {streak} 个都已下载过，停止获取更早的"
                           "（想完整检查可取消勾选「只补新内容」）")
                    break
                continue
            streak = 0
            live = entry.get("live_status")
            if live in ("is_live", "is_upcoming"):
                em.log(f"{LATER_TEXTS['live' if live == 'is_live' else 'upcoming']}：{entry.get('title') or vid}")
                continue
            skip = AVAIL_SKIPS.get(str(entry.get("availability") or ""))
            if skip:
                ledger.skip(vid, skip)
                em.log(f"{SKIP_TEXT.format(why=YL.SKIP_WHYS[skip])}：{entry.get('title') or vid}")
                continue
            self._pace()
            url = WATCH_URL.format(id=vid)
            raw, problem = self._extract(url, vid)
            self._requested += 1
            out = Outcome(problem.kind, problem) if problem is not None else self._get(raw, url, folder, ledger)
            if not self._judge(out, vid, entry, ledger, tab, depth, run):
                return
            if out.kind == OUT_OF_RANGE and tab.newest_first:
                older = older + 1 if out.older else 0
                if older >= YL.OLDER_STREAK:
                    em.log(f"日期过滤：「{tab.label}」已到达起始日期之前，停止获取更早的")
                    break
            else:
                older = 0
        if recorded:
            em.log(f"{tab.label}：{recorded} 个视频匿名无法下载（会员专享 / 年龄限制等，之前已记下），没有再请求")
        if held.get("capped"):
            em.log(HELD_CAPPED.format(label=tab.label, n=held["capped"]))
        if held.get("geo"):
            em.log(HELD_GEO.format(label=tab.label, n=held["geo"], days=YL.GEO_DAYS))
        if tab.looped:
            self._loop(tab, depth, loops, run)
        if ended and len(run.cuts) == cuts:
            run.offset += depth.value               # youtube-4: walked to its end - a later tab's cut lies below it

    def _judge(self, out: Outcome, vid: str, entry: dict, ledger: YL.Ledger, tab, depth, run: _Run) -> bool:
        """Account for one requested video; False when the run stops (a rate limit, a second change in a row)."""
        p, em = out.problem, self.em
        title = entry.get("title") or vid
        refused, self._refused = self._refused, out.kind == REFUSED
        if out.kind == REFUSED and refused:
            # youtube-2: the second video in a row whose streams are refused - googlevideo refuses this IP's streams,
            # every further video would cost two extractions for nothing: a rate limit (YouTube's hour, depth kept)
            em.warn(STREAMS_STOP.format(status=p.why if p is not None else "403"))
            run.rate, run.stop = (Problem(RATE, "stream", p.text if p is not None else ""), tab,
                                  shifted(depth, run.offset)), True
            return False
        if out.kind == RATE:
            run.rate, run.stop = (p, tab, shifted(depth, run.offset)), True
            return False
        if out.kind == CHANGE:
            if self.watch.changed(vid, p.short if p else "", self._announced(vid)):
                run.stop = True
                return False
            em.warn(f"{vid}：{CHANGED_ONE}（{p.short if p else ''}）；看下一个视频是否也这样")
            return True
        if out.kind in PASSED:
            self.watch.passed()
            if out.kind == CAPPED:
                ledger.skip(vid, "capped")          # youtube-3: not asked again while the cap and quality stay
            return True
        if out.kind == LOCAL and p is not None:
            raise (DiskFullError if p.why == "disk" else NetworkDownError)(p.text)
        if out.kind in (ANON, GONE) and p is not None:
            ledger.skip(vid, p.why if out.kind == ANON else "gone")
            em.log(f"{p.msg}：{title}")
        elif out.kind == LATER and p is not None:
            em.log(f"{p.msg}：{title}")
        else:
            if out.kind == GEO:
                ledger.skip(vid, "geo")             # youtube-3: asked again with another proxy, or after 30 days
            self._fail(vid, p.msg if p is not None else "下载失败")
        return True

    def _cut(self, tab: YL.Tab, depth: ListDepth, err: BaseException, run: _Run) -> None:
        """A page of ``tab`` could not be listed: a rate limit stops the run, anything else cuts this tab only."""
        text = f"{type(err).__name__}: {err}"
        p = classify_text(text)
        if p.kind == LOCAL:
            raise (DiskFullError if p.why == "disk" else NetworkDownError)(text) from err
        if p.kind == RATE:
            run.rate, run.stop = (p, tab, shifted(depth, run.offset)), True
            return
        if "Incomplete data" in text:
            note = YL.INCOMPLETE_NOTE.format(label=tab.label, depth=tab.listed)
        else:
            note = YL.CUT_NOTE.format(label=tab.label, depth=tab.listed, why=p.short[:120])
        run.cuts.append((note, shifted(depth, run.offset)))
        self.em.warn(f"{note}：这一页之后的{tab.label}这次没有列出，下次运行接着补")

    def _loop(self, tab: YL.Tab, depth: ListDepth, loops: set, run: _Run) -> None:
        """A paging loop: the real end when the last run stopped at the same place, else a cut."""
        note = YL.loop_note(tab.label, tab.listed, tab.last_id)          # (the place in the listing as listed)
        if (tab.label, tab.listed, og_id(tab.last_id)) in loops:
            self.em.log(f"{note}：和上次停在同一处，认作已到末尾")
            return
        run.cuts.append((note, shifted(depth, run.offset)))
        self.em.warn(f"{note}：YouTube 可能截断了列表，按未完整处理，下次运行再检查到这里")

    def _rate_end(self, run: _Run, folder: Path, stop_after: int) -> None:
        """The run met a rate limit: YouTube cools down an hour; what was saved stays, and so does the depth."""
        p, tab, depth = run.rate
        em = self.em
        em.rate_cut(p.msg, wait=RATE_WAIT)
        note = YL.CUT_NOTE.format(label=tab.label, depth=tab.listed, why=RATE_WHYS.get(p.why, "限流"))
        saved = int(getattr(em, "ok", 0) or 0)
        if saved > 0 or (stop_after == 0 and depth.value > 0):
            depth = None if run.other else depth            # youtube-5: no round against another tab's depth
            em.warn(f"{note}：已下载的 {saved} 个视频保留，{gap_tail(em, folder, depth)}")
            finish_listing(em, folder, complete=False, reason="；".join([f"rate_limited: {note}"] + run.other),
                           depth=depth)
        if saved > 0:
            return
        raise RateLimitedError(f"{p.msg}\n{p.short}")

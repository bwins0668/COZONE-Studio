"""Run gallery-dl in-process: it RESOLVES (iterates the extractor for media URLs + metadata), the
shared ``MediaDownloader`` DOWNLOADS (speed limit, .part resume, chunked ranges, mirror rotation,
dry-run), and gallery-dl's own downloader stays the fallback for what the native path cannot do.

Usage from an engine:
    from .gdl_runner import run_gallery_dl
    status = run_gallery_dl(spec, em, url, extractor_opts={"instagram": {...}})

Returns gallery-dl's status bitmask (0 = success; 4 is also set when a natively downloaded file
failed). Raises NeedLogin if gallery-dl reported an authentication/authorization problem and
nothing was downloaded.

Download path (``native_download=True``, the default): for every ``Message.Url`` whose target is
an ``http(s)`` URL with a known extension the job computes the final path exactly as gallery-dl
would (``pathfmt`` with the engine's ``directory`` / ``filename`` templates, so names and the
incremental streak are unchanged), reports ``skip`` when the file exists and otherwise hands
``[url] + kwdict["_fallback"]`` to ``MediaDownloader.fetch`` on the shared pool with the
Referer / User-Agent of gallery-dl's extractor session (+ ``kwdict["_http_headers"]``) and the
extractor's cookies. ``ytdl:`` URLs, files without an extension and files the native downloader
got a 401 / 403 / 404 for (some CDNs want gallery-dl's exact request) go through gallery-dl's own
downloader afterwards (``_fallback`` sizes included) - same as before v0.6.

Captions (``caption=``): a dict of gallery-dl format strings evaluated against the post's kwdict
once per post, when its first media file was queued or found to exist already::

    caption={"stem": "{date:%Y%m%d}_{tweet_id}", "text": "{content}",
             "author": "{author[nick]} (@{author[name]})", "date": "{date:%Y%m%d}",
             "url": "https://x.com/{author[name]}/status/{tweet_id}",
             "title": "", "extra": {"点赞": "{favorite_count}"}}

``stem`` must be the media filename without the per-file ``_{num}`` part; the
.txt lands next to the media and is never counted as a media file.

Date range (``date_field=``): name of the post kwdict's datetime field (usually
"date"). When ``options.date_from/date_to`` are set a ``post-filter`` expression
skips posts outside the range and, since listings are newest-first, calls
gallery-dl's ``abort()`` (StopExtraction) at the first post older than
``date_from`` so paging stops. ``pinned_expr`` is a filter expression that is
truthy for pinned posts (they sit on top regardless of age and must not abort).

Dates: gallery-dl's ``date`` values are naive UTC. COZONE names files and filters
by **Asia/Shanghai** days everywhere, so filename templates must use ``{date:O8/%Y%m%d}``
(``GDL_DAY``) and the post filter shifts the date by +8 h as well.

Incremental update (``options.stop_on_existing = N``): gallery-dl's own ``skip = abort:N``
counts *files*; here a ``PostStreak`` counts consecutive **posts** whose every file
already existed (same unit as the native engines' ``ExistingStreak``) and stops the
extractor after N of them. Posts are told apart by ``post_key_fields`` of the kwdict.
v0.9: a post is judged at the latest when the next post's *directory* message arrives (before any of
its files is looked at or downloaded), not at its first file.

TikTok subscription checks (v0.9, ``TiktokListing``): gallery-dl lists a profile through
creator/item_list - every entry already holds the post's full item struct - and then requests every
post's page (~2 s each: the ~20 s of a 30 s "nothing new" check).  A listed post whose every file
already exists is answered from its listing entry (gallery-dl's own ``items()`` builds the messages, the
job reports 已存在 as before; a post with a missing file is requested and downloaded exactly as before);
while the per-post streak is active, paging stops once the listed posts settle the streak.  v0.11: full
scans (「只补新内容」 off, or the rescan an ``.og_incomplete`` marker forces) still fetch every listing page
but no page of a complete post either - only new / incomplete / failed posts are requested (a forced scan
used to request every post page, hundreds of requests per subscription check while TikTok answers 403s).

Deleted works (v0.11, ``.og_deleted.txt``): the native path asks ``base.file_exists``; while the job runs,
gallery-dl's own existence check (``PathFormat.exists``) asks ``base.skip_deleted`` as well
(``skip_deleted_works``), so a deleted work never comes back through gallery-dl's own downloader either.

Visitor identity (v0.9, ``core/visitor.py``): an anonymous task (no cookies.txt / browser cookies) of a
platform with a visitor allow-list (TikTok) starts every extractor session with the stored visitor
cookies and saves the allow-listed ones it ends up with; an identity that gets nothing but a block /
failure is forgotten.  A task with the user's own cookies never loads or saves one.

Dry-run (``options.dry_run``): the extractor runs as usual (same listing, filters, streak and
error classification) but every planned file is reported as ``em.file("ok", path, "dry-run",
dry_run=True)``; no media file, no caption .txt and no directory is created.

Gaps (v0.11): an error gallery-dl only logs for one post ("Failed to extract post", "Error while extracting media
files", "Missing media in post", a TikTok post that needs login / is gone) counts as one failed file
(``em.file("fail", <post>)``, reported once the run downloaded or found anything); a listing cut short (429 after
some files, the extractor aborted by an error, TikTok "failed to retrieve … page N") marks the task incomplete;
the author folder's marker is decided by ``common.finish_listing`` (failed files keep it).  TikTok profiles that
listed to their natural end compare the entries of creator/item_list with ``userInfo.stats.videoCount``
(``TiktokStats``): clearly fewer -> 「TikTok 未登录只列出 N / M 个作品」, task incomplete, folder marker ``cap``
(anonymous; only a run with cookies scans everything because of it) or ``short`` (with cookies).
``cookies-update`` is off: gallery-dl never rewrites the user's cookies.txt.  The contract table
(``gdl_compat``) is checked before every run: a missing name -> gallery-dl's own download path.

This machine's problems (v0.12): a full disk or a network that is down -- in the native downloader (it stops the
task, see ``MediaDownloader``), in gallery-dl's own downloader (it re-raises ENOSPC; a dead network shows only in the
warnings it logs for that file) or in the extractor's requests (a name that does not resolve) -- ends the run with
``DiskFullError`` / ``NetworkDownError`` right away (the listing stops at the next file), never with the
「地区限制 / Cookie」 / 「风控」 guesses an engine makes from the status bits; the files it could not save are
``local`` failures, never failed files of the listing.

Caps (v0.8, ``options.max_height`` / ``max_file_mb``): gallery-dl itself always takes the best video
(X: highest-bitrate variant; TikTok: largest ``bitrateInfo`` gear first, the others as ``_fallback``).
While a capped task runs, ``quality_patches`` wraps those two extractor methods so the variant / gear
list they see holds only the choice under the cap (``base.pick_quality``: best not above N, else the
smallest; X variants by the ``/vid/WxH/`` segment, TikTok gears by ``PlayAddr`` Width x Height) and
logs 「画质上限 …」 once per task; TikTok's ``DataSize`` of the chosen gear is kept as the file's size
hint.  The size cap: a known size (hint, else Content-Length / a HEAD probe in dry-run) over the cap
-> ``em.file("skip", path, "超过大小上限 N MB")``, nothing written.  gallery-dl's own downloader (the
401/403 fallback) gets ``filesize-max``; its yt-dlp downloader (Instagram cookie-mode DASH) gets
``format_sort res:N``.

Instagram (v0.16, ``instagram=True``, the Instagram engine's logged-in runs):

* a redirect to the challenge page (``CHALLENGE_HINTS``: the account must be verified) raises ``NeedVerifyError`` -
  the scheduler holds the platform's logged-in tasks - and a redirect to the home page (``HOME_REDIRECT_HINT``: a soft
  block) tells the scheduler at once (``errors.tell_reason`` 'soft_block' with the section, e.g. 「Reels」) and raises
  ``SoftBlockError`` when nothing was saved (else the listing is cut there, files kept).  After any redirect (the login
  page too) the run stops: no further section is requested.
* a profile run (``IgSections``; only while the ``gdl_compat.IG_SECTIONS`` names exist, without a date range, 「最多 N
  条」 or a media filter): the Reels list answers the reels that are already in the author folder - files there before
  the run, a deletion record (``.og_deleted.txt``) or a post this run queued already - without their per-reel detail
  request; every section keeps its own streak, which counts only posts that had files before the run (a first download
  never stops early); stories and highlights have none, and an update looks at the newest ``IG_HIGHLIGHTS_UPDATE``
  highlight albums only.  Without those names: as before, and a log line says so.

Bytes (v0.17): a file gallery-dl's own downloader handles (its yt-dlp downloader: Instagram's DASH videos with cookies,
``ytdl:`` links; the 401 / 403 fallback) reports a bytes event when it starts, its progress every
``GDL_PROGRESS_S`` (the second stream of a video adds to the first: one count per file) and, when it is saved, what
the progress lines left out by the file's real size - the task's bytes and speed are right also for a video that
reported nothing.  While ffmpeg merges the streams the 信息 column says 「视频合并中…」 (``MERGING_TEXT``).

Child guard (v0.17, ``child_guard``, 「其他网站」 only): see ``run_gallery_dl``.

v0.18 (contract C4): ``report`` also says which of gallery-dl's own error classes stopped an extractor of the run
(``not_found`` / ``challenge`` / ``auth``, by class: the bundled gallery-dl gives ``NotFoundError`` the status bit 4 of
any extraction error), and ``guard`` implements a task-local runaway guard for the new platforms and 「其他网站」.
Its default is off; Instagram's separate account-safety response guard also detects hidden API refusals.
"""
from __future__ import annotations

import copy
import logging
import os
import re
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Iterator, Optional
from urllib.parse import urlparse

from ..core.errors import (LOCAL_LABELS, DiskFullError, LocalError, NeedVerifyError, NetworkDownError, SoftBlockError,
                           local_kind, section_where, tell_reason)
from ..core.events import Emitter
from ..core.media_options import (gallery_filter, kind_enabled, kind_for_extension, mark_audio_filename,
                                 ytdl_filter, ytdl_options)
from ..core.models import TaskSpec
from . import base as _base
from . import gdl_compat
from .base import (MB, MediaDownloader, TooLarge, cap_message, existing_reason, file_exists, height_cap, make_session, note_quality,
                   pick_quality, quality_of, report_existing_skip, report_planned, secondary_deleted, size_cap, skip_deleted, write_caption)
from .common import (ListedPostDepth, NeedLogin, PermanentError, RateLimitedError, TransientError, check_count,
                     finish_gdl_listing_cut, finish_listing,
                     full_scan_note, has_user_cookies, limit_text, plan_scan, run_range)

# a broken local install / network stack (missing CA bundle, DNS down, ...) must never be reported as
# "需要登录" or "风控": these fragments mark gallery-dl error lines that are local, not the platform's
LOCAL_ERROR_HINTS = re.compile(r"OSError|\[Errno \d+\]|certificate bundle|cacert\.pem|SSLError|CERTIFICATE_VERIFY|"
                               r"NameResolutionError|getaddrinfo|No such file or directory|ProxyError|"
                               r"NewConnectionError|Max retries exceeded", re.I)

# gallery-dl format-spec: "O8/" shifts the (UTC) datetime by +8 h before strftime -> Asia/Shanghai day
GDL_DAY = "{date:O8/%Y%m%d}"
GDL_TZ_OFFSET_H = 8

LOGIN_HINTS = re.compile(
    r"(AuthenticationError|AuthorizationError|AuthRequired|login required|"
    r"requires? (?:authentication|login|cookies)|401 Unauthorized|redirect to login|"
    r"Unable to retrieve Tweets from this timeline)",
    re.I,
)
RATE_HINTS = re.compile(r"(?<![\w/])429(?![\w/])|Too Many Requests|rate.?limit", re.I)
NOTFOUND_HINTS = re.compile(r"(NotFoundError|404 Not Found|does not exist|user not found|"
                            r"account (?:doesn.t|does not) exist|has been deleted)", re.I)
DEFAULT_POST_KEYS = ("tweet_id", "post_id", "post_shortcode", "media_id", "id")
# HTTP codes for which a file that the native downloader could not fetch is retried through
# gallery-dl's own downloader (exact headers / cookies of the extractor session, its _fallback URLs)
GDL_FALLBACK_CODES = (401, 403, 404, 410)


# gallery-dl's http downloader refusing a file over ``filesize-max``
SIZE_CAP_HINT = re.compile(r"File size larger than allowed maximum", re.I)
# v0.11: errors gallery-dl only logs for ONE post (the run goes on): TikTok post page failed / needs login / gone,
# X media extraction, Instagram item without media -> one failed file each
POST_FAIL_HINTS = re.compile(r"Failed to extract post|Error while extracting media files|Missing media in post|"
                             r"Login required to access this post|Requested post not available")
# TikTok: a listing page that still failed after gallery-dl's retries (the listing ends there)
LIST_FAIL_HINT = re.compile(r"failed to retrieve \S+ page \d+", re.I)
# v0.16: Instagram sent the logged-in run to its challenge page (verify the account) / to its home page (soft block)
CHALLENGE_HINTS = re.compile(r"redirect to challenge page", re.I)
HOME_REDIRECT_HINT = re.compile(r"redirect to home page", re.I)
# (the login page stays LOGIN_HINTS' as before; this one only stops the next sections of an Instagram run)
_LOGIN_REDIRECT = re.compile(r"redirect to login page", re.I)
# (v0.16, the report only) gallery-dl's warning for a private profile the logged-in account does not follow
_PRIVATE_POSTS = re.compile(r"posts are private", re.I)
IG_CHALLENGE_MSG = ("Instagram 要求验证这个账号（跳到了验证页面）：请在「登录管理」里打开 Instagram 完成验证后再试；"
                    "带登录的 Instagram 任务先暂停，不会自动重试")
IG_SOFT_BLOCK_MSG = "Instagram 把请求跳回了首页（{where}；通常是请求太频繁），没有下载到文件"
IG_SOFT_CUT = "Instagram 把请求跳回了首页（{where}；通常是请求太频繁）：已下载的文件保留，之后的部分本次不再请求"
IG_SECTION_LABELS = {"posts": "帖子", "post": "帖子", "reels": "Reels", "stories": "快拍", "highlights": "精选"}
IG_HIGHLIGHTS_UPDATE = 10       # an update looks at the newest highlight albums only
# v0.17: gallery-dl's own downloaders report progress this often (seconds); the 信息 column while yt-dlp merges the
# video and audio streams of a file; the log line of a link the child guard refused
GDL_PROGRESS_S = 0.5
MERGING_TEXT = "视频合并中…"
SKIPPED_CHILD = "已跳过指向其他平台的链接（{reason}）：{host}"
GUARD_REPEAT = 5
GUARD_EMPTY = 50
GUARD_REQUESTS = 5000
GUARD_TEXT = "已停止：这个网站的列表在原地打转（第 {n} 个请求没有新内容）"


class _ListingGuard:
    """Per-run requests and distinct offered items, including skips of files already present on disk."""

    def __init__(self):
        self.requests = self.empty = self.version = 0
        self.seen: set = set()
        self.repeats: dict[str, int] = {}
        self.last = None
        self.reason = ""

    def progress(self, kind, value):
        if value is None or value == "":
            return
        key = (kind, str(value))
        if key not in self.seen:
            self.seen.add(key)
            self.version += 1

    def before(self) -> bool:
        if self.last is not None:
            url, code, version = self.last
            self.last = None
            if 200 <= code < 300 and version == self.version:
                self.empty += 1
                self.repeats[url] = self.repeats.get(url, 0) + 1
            else:
                self.empty = 0
                self.repeats.clear()
            if self.repeats.get(url, 0) >= GUARD_REPEAT or self.empty >= GUARD_EMPTY:
                self.reason = GUARD_TEXT.format(n=self.requests)
        if self.requests >= GUARD_REQUESTS:
            self.reason = GUARD_TEXT.format(n=self.requests)
        return bool(self.reason)

    def after(self, url, kwargs, response):
        params = kwargs.get("params")
        key = str(url) + ("?" + repr(sorted(params.items())) if isinstance(params, dict) else str(params or ""))
        self.requests += 1
        self.last = key, int(getattr(response, "status_code", 0) or 0), self.version


def _merge_hook(em: Emitter, d) -> None:
    """yt-dlp's postprocessor hook (gallery-dl's yt-dlp downloader): 「视频合并中…」 while ffmpeg merges the streams."""
    try:
        if d.get("status") == "started" and d.get("postprocessor") == "Merger":
            em.bytes(MERGING_TEXT, 0, None)
    except Exception:  # noqa: BLE001  (a display hint only)
        pass


def _child_host(url) -> str:
    s = str(url or "")
    s = s[5:] if s[:5].lower() == "ytdl:" else s
    try:
        return urlparse(s if "://" in s else "https://" + s).hostname or s[:80]
    except ValueError:
        return s[:80]


def _post_ident(msg: str, m: re.Match) -> str:
    """The post a POST_FAIL_HINTS line is about: "<url or id>: <hint> …" or "<hint> <shortcode>"."""
    head = msg[:m.start()].strip().rstrip(":").strip()
    if head:
        return head.split()[-1]
    tail = msg[m.end():].split()
    return tail[0] if tail else "?"


class _EmitterLogHandler(logging.Handler):
    def __init__(self, em: Emitter, max_errors: int = 0):
        super().__init__(logging.DEBUG)
        self.em = em
        self.max_errors = max_errors
        self.login_problem = False
        self.rate_limited = False
        self.not_found = False
        self.size_capped = 0
        self.errors: list[str] = []
        self.post_failures: list[tuple[str, str]] = []     # (post, message), reported after the run
        self.list_failed = ""                               # a TikTok listing page that failed for good
        self.redirect = ""                                  # v0.16: Instagram's first redirect (redirect_page)
        self.private = False                                # v0.16: 「… posts are private」 (the report)
        self._taps: dict[int, list[str]] = {}               # thread id -> its warnings / errors (``tap``)

    def tap(self) -> list[str]:
        """v0.12: collect the warnings / errors this thread logs from now on, until ``untap()`` -- gallery-dl's own
        downloader tells why a file failed only in such lines (and returns False)."""
        lines: list[str] = []
        self._taps[threading.get_ident()] = lines
        return lines

    def untap(self) -> None:
        self._taps.pop(threading.get_ident(), None)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        if record.levelno >= logging.WARNING:
            lines = self._taps.get(record.thread)
            if lines is not None and len(lines) < 50:
                lines.append(msg)
        if record.levelno >= logging.WARNING and SIZE_CAP_HINT.search(msg):
            self.size_capped += 1
            self.em.log(f"[{record.name}] {msg}", "debug")
            return
        if record.levelno >= logging.WARNING:
            if LOGIN_HINTS.search(msg):
                self.login_problem = True
            if RATE_HINTS.search(msg):
                self.rate_limited = True
            if NOTFOUND_HINTS.search(msg):
                self.not_found = True
            m = POST_FAIL_HINTS.search(msg)
            if m:
                self.post_failures.append((_post_ident(msg, m), msg[:300]))
            if record.levelno >= logging.ERROR and LIST_FAIL_HINT.search(msg):
                self.list_failed = self.list_failed or msg[:300]
            if not self.redirect:
                self.redirect = redirect_page(msg)
            if _PRIVATE_POSTS.search(msg):
                self.private = True
        if record.levelno >= logging.ERROR:
            self.errors.append(msg)
            if self.max_errors:
                del self.errors[:-self.max_errors]
            self.em.log(f"[{record.name}] {msg}", "error")
        elif record.levelno >= logging.WARNING:
            self.em.log(f"[{record.name}] {msg}", "warn")
        elif record.levelno >= logging.INFO:
            self.em.log(f"[{record.name}] {msg}", "info")


def redirect_page(text) -> str:
    """v0.16: 'challenge' / 'home' / 'login' when ``text`` is gallery-dl's 「HTTP redirect to … page」 (Instagram), else
    ''."""
    text = str(text or "")
    if CHALLENGE_HINTS.search(text):
        return "challenge"
    if HOME_REDIRECT_HINT.search(text):
        return "home"
    return "login" if _LOGIN_REDIRECT.search(text) else ""


def date_filter_expr(options, date_field: str = "date", pinned_expr: str = "") -> Optional[str]:
    """gallery-dl ``post-filter`` for options.date_from / date_to (None when unset).

    Compares the post's **Asia/Shanghai** day (``date_field`` is naive UTC in gallery-dl,
    shifted by +8 h - the same day the ``GDL_DAY`` filename prefix shows) with the
    "YYYYMMDD" bounds. Posts without a date pass. Older than date_from -> ``abort()``
    unless ``pinned_expr`` is truthy.
    """
    d_from, d_to = options.date_from, options.date_to
    if not d_from and not d_to:
        return None
    day = f"({date_field} + timedelta(hours={GDL_TZ_OFFSET_H})).strftime('%Y%m%d')"
    conds = []
    if d_to:
        conds.append(f"{day} <= '{d_to}'")
    if d_from:
        pinned = f"({pinned_expr})" if pinned_expr else "False"
        conds.append(f"({day} >= '{d_from}' or (not {pinned} and abort()))")
    return f"(not {date_field}) or ({' and '.join(conds)})"


class PostStreak:
    """Counts consecutive posts whose every file was skipped as already existing.

    ``file(key, skipped, num=None, count=None)`` is called for every media file in listing
    order; ``key`` identifies the post. A post is judged when the next post starts (or at once
    when ``num == count`` says this was its last file). Returns True when ``limit`` posts in
    a row were fully existing -> the caller stops the extractor. ``finish()`` judges the
    last post (never aborts).
    """

    def __init__(self, limit: int):
        self.limit = int(limit or 0)
        self.streak = 0
        self.stopped = False
        self._key = None
        self._files = 0
        self._skipped = 0
        self.posts = 0

    def _judge(self) -> bool:
        if self._files <= 0:
            return False
        self.posts += 1
        self.streak = self.streak + 1 if self._skipped >= self._files else 0
        self._files = self._skipped = 0
        self._key = None
        if self.limit and self.streak >= self.limit:
            self.stopped = True
            return True
        return False

    def file(self, key, skipped: bool, num=None, count=None) -> bool:
        if not self.limit:
            return False
        if key is not None and self._key is not None and key != self._key:
            if self._judge():
                return True
        self._key = key
        self._files += 1
        self._skipped += int(bool(skipped))
        try:
            last = count is not None and num is not None and int(num) >= int(count) > 0
        except (TypeError, ValueError):
            last = False
        if last or key is None:
            return self._judge()
        return False

    def pending(self) -> bool:
        """True when the post being counted right now completes the streak once it is judged (every
        file so far existed): whatever comes next is not going to be downloaded."""
        return bool(self.limit and self._files and self._skipped >= self._files
                    and self.streak + 1 >= self.limit)

    def boundary(self, key) -> bool:
        """A post with ``key`` starts (its directory message, before any of its files): judge the
        pending post now if it is a different one.  True when that completed the streak - the caller
        stops before the new post is looked at.  Unknown keys (None) leave the judging to ``file``."""
        if not self.limit or key is None or self._key is None or str(key) == str(self._key):
            return False
        return self._judge()

    def finish(self) -> None:
        """Judge the last post of a finished listing (the extractor is done: no stop signal)."""
        if self.limit and self._files:
            was = self.stopped
            self._judge()
            self.stopped = was


def post_key(kwdict: dict, fields=DEFAULT_POST_KEYS):
    for f in fields:
        v = kwdict.get(f)
        if v not in (None, ""):
            return str(v)
    return None


def http_status(err: BaseException) -> Optional[int]:
    """HTTP status code of a ``requests.HTTPError`` (or an exception wrapping one), else None."""
    seen = 0
    e: Optional[BaseException] = err
    while e is not None and seen < 5:
        resp = getattr(e, "response", None)
        code = getattr(resp, "status_code", None)
        if isinstance(code, int):
            return code
        e = e.__cause__ or e.__context__
        seen += 1
    return None


class _CaptionWriter:
    """Evaluates a caption spec against a kwdict and writes one .txt per post."""

    def __init__(self, spec: TaskSpec, em: Emitter, caption: dict):
        from gallery_dl import formatter

        def fmt(s):
            return formatter.parse(str(s)).format_map if s else None

        self.platform = spec.platform
        self.em = em
        self.stem = fmt(caption.get("stem"))
        self.fields = {k: fmt(caption.get(k)) for k in ("text", "author", "date", "url", "title")}
        self.extra = {label: fmt(v) for label, v in (caption.get("extra") or {}).items()}
        self.done: set[str] = set()
        self.written = 0
        self.carried = None             # v0.13: run_gallery_dl's ``carried`` predicate

    @staticmethod
    def _ev(fn, kwdict) -> str:
        if fn is None:
            return ""
        try:
            v = fn(kwdict)
        except Exception:  # noqa: BLE001
            return ""
        return "" if v in (None, "None") else str(v)

    def write(self, pathfmt, kwdict) -> None:
        try:
            stem = self._ev(self.stem, kwdict)
            if not stem:
                return
            stem = pathfmt.clean_segment(stem)
            folder = Path(pathfmt.realdirectory or pathfmt.directory or ".")
            key = str(folder / stem)
            if key in self.done:
                return
            self.done.add(key)
            if self.carried is not None and self.carried(kwdict) and secondary_deleted(folder / f"{stem}.txt",
                                                                                       self.em):
                return
            f = {k: self._ev(fn, kwdict) for k, fn in self.fields.items()}
            extra = {k: self._ev(fn, kwdict) for k, fn in self.extra.items()}
            if write_caption(folder, stem, platform=self.platform, author=f["author"], date=f["date"],
                             url=f["url"], title=f["title"], text=f["text"], extra=extra):
                self.written += 1
                self.em.log(f"已保存文案 {stem}.txt", "debug")
        except Exception as e:  # noqa: BLE001
            self.em.log(f"caption: {type(e).__name__}: {e}", "debug")


def _file_headers(extractor, kwdict: dict) -> dict:
    """Request headers gallery-dl's downloader would send for this file: the extractor session's
    User-Agent and Referer (``root/``) plus the file-specific ``_http_headers``."""
    hdr: dict = {}
    sess = getattr(extractor, "session", None)
    sh = getattr(sess, "headers", None) or {}
    ua = sh.get("User-Agent")
    if ua:
        hdr["User-Agent"] = ua
    ref = sh.get("Referer") or (f"{extractor.root}/" if getattr(extractor, "root", "") else "")
    if ref:
        hdr["Referer"] = ref
    extra = kwdict.get("_http_headers")
    if isinstance(extra, dict):
        hdr.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return hdr


def _sync_cookies(dst_session, extractor) -> None:
    """Copy the extractor session's cookies (guest tokens, TikTok's tt_chain_token ...) into the
    downloader session so CDN requests carry what gallery-dl's own downloader would send."""
    try:
        src = getattr(getattr(extractor, "session", None), "cookies", None)
        if src is None or dst_session is None:
            return
        jar = dst_session.cookies
        for c in list(src):
            jar.set_cookie(c)
    except Exception:  # noqa: BLE001
        pass


def _tiktok_gear_choice(video: dict, max_height: int) -> Optional[dict]:
    """The ``bitrateInfo`` entry of a TikTok video under the cap -> {"info", "q", "best_q", "size"}."""
    infos = video.get("bitrateInfo")
    if infos is not None and not isinstance(infos, list):
        infos = [infos]
    cands = []
    for bi in infos or []:
        pa = (bi or {}).get("PlayAddr") or {}
        if not pa.get("UrlList"):
            continue
        try:
            w, h = int(pa.get("Width") or 0), int(pa.get("Height") or 0)
            size = int(pa.get("DataSize") or 0) or None
        except (TypeError, ValueError):
            w = h = 0
            size = None
        cands.append({"info": bi, "q": quality_of(w, h), "rank": (w * h, int(bi.get("Bitrate") or 0)),
                      "size": size})
    chosen, best = pick_quality(cands, max_height, rank=lambda c: c["rank"])
    if chosen is None:
        return None
    return {"info": chosen["info"], "q": chosen["q"], "best_q": best["q"], "size": chosen["size"]}


@contextmanager
def quality_patches(spec: TaskSpec, em: Emitter, size_hints: dict) -> Iterator[None]:
    """While a task with ``options.max_height`` runs: X / TikTok extractors only see the video
    variant / gear chosen under the cap (see the module docstring).  No-op without a cap."""
    cap = height_cap(spec)
    undo: list = []
    if cap:
        try:
            from gallery_dl.extractor import twitter as _tw

            from .x_engine import _variant_choice

            orig_media = _tw.TwitterExtractor._extract_media

            def _extract_media(self, tweet, entities, files):
                capped = []
                for media in entities or ():
                    vi = media.get("video_info") if isinstance(media, dict) else None
                    if isinstance(vi, dict) and vi.get("variants"):
                        ch = _variant_choice(vi["variants"], cap)
                        if ch is not None:
                            note_quality(em, cap, ch["q"], ch["best_q"])
                            keep = [v for v in vi["variants"] if (v.get("url") or "") == ch["url"]]
                            media = {**media, "video_info": {**vi, "variants": keep or vi["variants"]}}
                    capped.append(media)
                return orig_media(self, tweet, capped, files)

            _tw.TwitterExtractor._extract_media = _extract_media
            undo.append((_tw.TwitterExtractor, "_extract_media", orig_media))
        except Exception as e:  # noqa: BLE001  (an incompatible gallery-dl: no cap for X, never a crash)
            em.log(f"画质上限：无法应用到 X（{type(e).__name__}: {e}）", "debug")
        try:
            from gallery_dl.extractor import tiktok as _tt

            orig_urls = _tt.TiktokExtractor._extract_video_urls

            def _extract_video_urls(self, video):
                ch = _tiktok_gear_choice(video or {}, cap)
                if ch is None:
                    return orig_urls(self, video)
                note_quality(em, cap, ch["q"], ch["best_q"])
                urls = list((ch["info"].get("PlayAddr") or {}).get("UrlList") or [])
                if ch["size"]:
                    for u in urls:
                        size_hints[u] = ch["size"]
                # only the chosen gear's mirrors: no other gear (and not the root playAddr, whose
                # quality is unknown) may be used as a fallback
                return urls

            _tt.TiktokExtractor._extract_video_urls = _extract_video_urls
            undo.append((_tt.TiktokExtractor, "_extract_video_urls", orig_urls))
        except Exception as e:  # noqa: BLE001
            em.log(f"画质上限：无法应用到 TikTok（{type(e).__name__}: {e}）", "debug")
    try:
        yield
    finally:
        for cls, name, fn in reversed(undo):
            setattr(cls, name, fn)


# ---------------------------------------------------------------- TikTok: subscription checks (v0.9)
_TT_POST_ID = re.compile(r"/(?:video|photo)/(\d+)")


def _noop(*args, **kwargs):
    return None


class _ProbeLog:
    """Logger stand-in for a probe run of gallery-dl's TikTok ``items()``: silent (the task log and the
    error classification never see it), but remembers that gallery-dl reported an error."""

    def __init__(self):
        self.failed = False

    def error(self, *args, **kwargs):
        self.failed = True

    def __getattr__(self, name):
        return _noop


def _tt_detail(item: dict) -> dict:
    """A post page's rehydration data around a listing entry (a fresh copy: gallery-dl adds its file
    fields to the post dict in place)."""
    return {"webapp.video-detail": {"itemInfo": {"itemStruct": copy.deepcopy(item)}}}


class _OnePost:
    """Stand-in for a TikTok extractor while gallery-dl's own ``items()`` turns ONE listed post into its
    messages: ``posts()`` is just that post and its page data is the listing entry (no request); every
    other attribute (options, URL choice incl. the quality cap, naming) is the real extractor's."""

    def __init__(self, extr, url: str, item: dict):
        self._extr = extr
        self._url = url
        self._item = item
        self.log = _ProbeLog()

    def __getattr__(self, name):
        return getattr(self._extr, name)

    def posts(self):
        return (self._url,)

    def _extract_rehydration_data(self, url, *args, **kwargs):
        return _tt_detail(self._item)


class TiktokListing:
    """TikTok profile runs without a page request per complete post (see the module docstring).

    ``probe(extr, url, item)`` -> (files, existing) of a listed post as gallery-dl would name them (its
    own ``items()`` on the listing entry, the task's directory / filename templates and file filter),
    None when that cannot be decided.  ``serve(url)`` -> the listing entry as page data when the post
    needs no request: every file exists already (incremental check and full scan alike), or the streak
    is complete and the job stops at this post's directory message anyway.  ``page_done(req, extr, url)``
    (after every listing page) -> True once the posts listed so far settle the streak: N consecutive
    complete posts plus one more post (the stop is reported there, as before); never without a streak
    (full scan: every listing page is fetched).  Every other post is requested and handled exactly as
    before, so the listing is never cut before the point where the job stops by itself."""

    def __init__(self, streak: PostStreak, cut_listing: bool = True):
        self.streak = streak
        self.cut_listing = cut_listing
        self.items: dict[str, dict] = {}
        self.probes: dict[str, Optional[tuple[int, int]]] = {}
        self.served = 0
        self.pages_cut = False
        self.depth = ListedPostDepth()

    def _tools(self, extr):
        tools = getattr(extr, "_og_probe_tools", None)
        if tools is None:
            from gallery_dl import path as gpath
            from gallery_dl import util as gutil
            expr = extr.config("file-filter") or extr.config("image-filter")
            tools = (gpath.PathFormat(extr), gutil.predicate_filter(expr, "file") if expr else None)
            extr._og_probe_tools = tools
        return tools

    def probe(self, extr, url: str, item: dict) -> Optional[tuple[int, int]]:
        pid = str(item.get("id") or "")
        if pid and pid in self.probes:
            return self.probes[pid]
        try:
            res = self._probe(extr, url, item)
        except Exception:  # noqa: BLE001  (undecidable: the post is requested as before)
            res = None
        if pid:
            self.probes[pid] = res
        return res

    def _probe(self, extr, url: str, item: dict) -> Optional[tuple[int, int]]:
        from gallery_dl.extractor import tiktok as _tt
        from gallery_dl.extractor.common import Message

        items_fn = type(extr).items
        if items_fn is not _tt.TiktokExtractor.items:
            return None                     # an extractor with its own items(): not ours to predict
        pf, pred = self._tools(extr)
        proxy = _OnePost(extr, url, item)
        files = have = 0
        for msg, u, kw in items_fn(proxy):
            kw["category"], kw["subcategory"] = extr.category, extr.subcategory
            if msg == Message.Directory:
                pf.set_directory(kw)
            elif msg == Message.Url:
                if pred is not None and not pred(u, kw):
                    continue
                pf.set_filename(kw)
                if not pf.extension or not str(u).startswith(("http://", "https://")):
                    return None             # ytdl: / no extension: gallery-dl's own downloader decides
                pf.build_path()
                files += 1
                have += int(file_exists(Path(pf.realpath)))
            else:
                return None
        if proxy.log.failed:
            return None
        return files, have

    def complete(self, extr, url: str, item: dict) -> bool:
        res = self.probe(extr, url, item)
        return res is not None and res[0] > 0 and res[1] >= res[0]

    def item_for(self, url) -> Optional[dict]:
        m = _TT_POST_ID.search(str(url or ""))
        return self.items.get(m.group(1)) if m else None

    def serve(self, extr, url) -> Optional[dict]:
        item = self.item_for(url)
        if item is None:
            return None
        # pending() is never true without a streak (full scan): there only complete posts are served
        if self.streak.pending() or self.complete(extr, url, item):
            self.served += 1
            return _tt_detail(item)
        return None

    @staticmethod
    def _post_url(item: dict, profile_url: str) -> str:
        try:
            return f"https://www.tiktok.com/@{item['author']['uniqueId']}/video/{item['id']}"
        except (KeyError, TypeError):
            return f"{profile_url}/video/{item.get('id')}"

    def page_done(self, req, extr, url) -> bool:
        items = getattr(req, "items", None)
        if not isinstance(items, dict):
            return False
        for item in items.values():
            self.depth.post(item.get("id") if isinstance(item, dict) else None)
        self.items.update({str(k): v for k, v in items.items() if isinstance(v, dict)})
        limit = self.streak.limit
        if not self.cut_listing or not limit:
            return False
        run, settled = 0, False
        for idx, item in enumerate(items.values(), 1):
            try:
                wanted = req._matches_filters(item, idx, extr.video, extr.photo, extr.audio)
            except Exception:  # noqa: BLE001
                wanted = True
            if not wanted:
                continue                    # never reaches items(): not a post of this run
            if settled:
                self.pages_cut = True       # the post after the streak is listed: the job stops there
                return True
            if isinstance(item, dict) and self.complete(extr, self._post_url(item, url), item):
                run += 1
                settled = run >= limit
            else:
                run = 0                     # requested as before: assume the worst (a new post)
        return False


@contextmanager
def tiktok_listing(listing: Optional[TiktokListing], em: Emitter) -> Iterator[None]:
    """While the job runs: TikTok post pages of listed posts come from ``listing.serve`` when possible and
    every listing page asks ``listing.page_done`` whether paging can stop (incremental checks only).
    No-op for None."""
    undo: list = []
    if listing is not None:
        try:
            from gallery_dl.extractor import tiktok as _tt

            orig_page = _tt.TiktokExtractor._extract_rehydration_data
            orig_exit = _tt.TiktokItemListRequest.exit_early

            def _extract_rehydration_data(self, url, *args, **kwargs):
                if not args and not kwargs:
                    data = listing.serve(self, url)
                    if data is not None:
                        return data
                return orig_page(self, url, *args, **kwargs)

            def exit_early(self, extractor, url):
                if orig_exit(self, extractor, url):
                    listing.page_done(self, extractor, url)      # still record the entries
                    return True
                return listing.page_done(self, extractor, url)

            _tt.TiktokExtractor._extract_rehydration_data = _extract_rehydration_data
            undo.append((_tt.TiktokExtractor, "_extract_rehydration_data", orig_page))
            _tt.TiktokItemListRequest.exit_early = exit_early
            undo.append((_tt.TiktokItemListRequest, "exit_early", orig_exit))
        except Exception as e:  # noqa: BLE001  (an incompatible gallery-dl: the plain listing, never a crash)
            em.log(f"TikTok 按列表数据核对不可用（{type(e).__name__}: {e}）", "debug")
            for cls, name, fn in reversed(undo):
                setattr(cls, name, fn)
            undo = []
    try:
        yield
    finally:
        for cls, name, fn in reversed(undo):
            setattr(cls, name, fn)
        if listing is not None and (listing.served or listing.pages_cut):
            em.log(f"TikTok：{listing.served} 个作品直接按列表数据核对（未请求作品页）"
                   + ("，列表翻页提前结束" if listing.pages_cut else ""), "debug")


# ---------------------------------------------------------------- TikTok: 列出 N / 共 M (v0.11)
TT_CAP_MSG = ("TikTok 未登录只列出 {n} / {m} 个作品：其余作品需要登录才能获取"
              "（提供 TikTok Cookie 后，下次会自动完整扫描一次）")
TT_SHORT_MSG = "TikTok 只列出 {n} / {m} 个作品（列表少于主页显示的作品数）"


class TiktokStats:
    """A TikTok profile run: ``total`` = ``userInfo.stats.videoCount`` of the profile page gallery-dl reads anyway,
    ``listed`` = entries its creator/item_list listing returned, ``list_ok`` = no listing page failed for good."""

    def __init__(self):
        self.total: Optional[int] = None
        self.listed: Optional[int] = None
        self.list_ok = True


def _video_count(detail) -> Optional[int]:
    """``videoCount`` of a webapp.user-detail dict (``stats`` holds an int, ``statsV2`` a string)."""
    try:
        info = (detail or {}).get("userInfo") or {}
        stats = info.get("stats") or info.get("statsV2") or {}
        n = int(stats.get("videoCount"))
    except (TypeError, ValueError, AttributeError):
        return None
    return n if n >= 0 else None


@contextmanager
def tiktok_stats(stats: Optional[TiktokStats], em: Emitter) -> Iterator[None]:
    """While the job runs: record the profile's video count and the size of the item listing (wrappers that
    call gallery-dl's own methods and only read their results).  No-op for None."""
    undo: list = []
    if stats is not None:
        try:
            from gallery_dl.extractor import tiktok as _tt

            orig_user = _tt.TiktokExtractor._extract_rehydration_data_user
            orig_exec = _tt.TiktokPaginationRequest.execute

            def _extract_rehydration_data_user(self, profile_url, *args, **kwargs):
                data = orig_user(self, profile_url, *args, **kwargs)
                if stats.total is None:
                    stats.total = _video_count((getattr(self, "rehydration_data_cache", None) or {}).get(profile_url))
                return data

            def execute(self, *args, **kwargs):
                ok = orig_exec(self, *args, **kwargs)
                if isinstance(self, _tt.TiktokItemListRequest):
                    stats.listed = len(getattr(self, "items", None) or ())
                    stats.list_ok = stats.list_ok and ok is not False
                return ok

            _tt.TiktokExtractor._extract_rehydration_data_user = _extract_rehydration_data_user
            undo.append((_tt.TiktokExtractor, "_extract_rehydration_data_user", orig_user))
            _tt.TiktokPaginationRequest.execute = execute
            undo.append((_tt.TiktokPaginationRequest, "execute", orig_exec))
        except Exception as e:  # noqa: BLE001  (an incompatible gallery-dl: no count check, never a crash)
            em.log(f"TikTok 作品数核对不可用（{type(e).__name__}: {e}）", "debug")
            for cls, name, fn in reversed(undo):
                setattr(cls, name, fn)
            undo = []
    try:
        yield
    finally:
        for cls, name, fn in reversed(undo):
            setattr(cls, name, fn)


# ---------------------------------------------------------------- Instagram profiles (v0.16)
# an engine-named media file of a post: <YYYYMMDD>_<shortcode>_<n>.<ext> (GDL_POSTS); stories / highlights are named by
# their media id without the _<n> part and never match
_IG_MEDIA_NAME = re.compile(r"^\d{8}_(.+)_\d+\.[A-Za-z0-9]{2,5}$")


class IgSections:
    """An Instagram profile run of one author folder (see the module docstring): the shortcodes with files there before
    the run (or a deletion record), the ones this run queued, one streak per section."""

    def __init__(self, folder, limit: int):
        self.folder = Path(folder)
        self.limit = int(limit or 0)
        self.active = True
        self.before: dict[str, list[str]] = {}       # shortcode -> its media files there before the run
        self.deleted: dict[str, list[str]] = {}      # casefolded shortcode -> its recorded names (.og_deleted.txt)
        self.seen: set[str] = set()                  # shortcodes this run queued or found
        self.answered = 0                            # reels answered from the folder: no detail request
        self.capped = 0                              # highlight albums an update left out
        self._scan()

    def _scan(self) -> None:
        from ..core.cleanup import is_part_file

        try:
            names = [d.name for d in os.scandir(self.folder) if d.is_file()]
        except OSError:
            names = []
        for name in names:
            m = _IG_MEDIA_NAME.match(name)
            if m and not name.startswith(".") and not name.lower().endswith(".txt") and not is_part_file(name):
                self.before.setdefault(m.group(1), []).append(name)
        try:
            text = (self.folder / _base.DELETED_FILE).read_text("utf-8-sig", errors="replace")
        except OSError:
            text = ""
        for name, _when in _base.parse_deleted(text):
            m = _IG_MEDIA_NAME.match(name)
            if m:
                self.deleted.setdefault(m.group(1).casefold(), []).append(name)

    @property
    def update(self) -> bool:
        """An incremental run of a folder that had posts (not its first download, not a full scan)."""
        return self.limit > 0 and bool(self.before or self.deleted)

    def had(self, code) -> bool:
        """``code`` had files in the folder before this run, or its work was deleted from the library."""
        if not code:
            return False
        code = str(code)
        return code in self.before or (not _base.IGNORE_DELETED and code.casefold() in self.deleted)

    def known(self, code) -> bool:
        return self.had(code) or str(code) in self.seen

    def saw(self, code) -> None:
        if code:
            self.seen.add(str(code))

    def files_of(self, code) -> list[str]:
        """The names a reel answered from the folder is reported with (its files, or its deletion records)."""
        code = str(code)
        if code in self.before:
            return list(self.before[code])
        return [] if _base.IGNORE_DELETED else list(self.deleted.get(code.casefold(), ()))

    def streak(self, section: str) -> PostStreak:
        """A job's own streak: the posts / Reels lists (newest first) count theirs, stories and highlights none."""
        return PostStreak(self.limit if section in ("posts", "reels") else 0)


@contextmanager
def ig_sections(sections: Optional[IgSections], em: Emitter) -> Iterator[None]:
    """While an Instagram profile job runs (``IgSections``): the Reels list answers the reels the folder knows itself -
    their per-reel detail request is never made, their files count as there (they feed the Reels streak, a post that
    had files before the run as an existing one) - and an update reads the newest ``IG_HIGHLIGHTS_UPDATE`` highlight
    albums only.  Wrappers of gallery-dl's own methods (``gdl_compat.IG_SECTIONS``).  No-op for None."""
    undo: list = []
    if sections is not None:
        try:
            from gallery_dl import exception as _gexc
            from gallery_dl.extractor import instagram as _ig

            orig_posts = _ig.InstagramReelsExtractor.posts
            orig_tray = _ig.InstagramAPI.highlights_tray

            def posts(self):
                job = getattr(self, "_og_job", None)
                for reel in self.api.user_reels(self.item):
                    code = reel["media"]["code"]
                    if not sections.known(code):
                        yield from self.api.media(code)
                        continue
                    sections.answered += 1
                    had = sections.had(code)
                    if had:
                        for name in sections.files_of(code):
                            em.add_total(1)
                            path = sections.folder / name
                            report_existing_skip(em, path, existing_reason(path) or '按增量记录跳过（当前位置需主动检查）')
                    streak = getattr(job, "_streak", None)
                    if streak is not None and streak.limit and streak.file(code, had, 1, 1):
                        raise _gexc.StopExtraction()

            def highlights_tray(self, *args, **kwargs):
                trays = orig_tray(self, *args, **kwargs)
                if sections.update and isinstance(trays, list) and len(trays) > IG_HIGHLIGHTS_UPDATE:
                    sections.capped = len(trays) - IG_HIGHLIGHTS_UPDATE
                    trays = trays[:IG_HIGHLIGHTS_UPDATE]
                return trays

            _ig.InstagramReelsExtractor.posts = posts
            undo.append((_ig.InstagramReelsExtractor, "posts", orig_posts))
            _ig.InstagramAPI.highlights_tray = highlights_tray
            undo.append((_ig.InstagramAPI, "highlights_tray", orig_tray))
        except Exception as e:  # noqa: BLE001  (an incompatible gallery-dl: the run as before, never a crash)
            em.log(f"Instagram 分段检查不可用（{type(e).__name__}: {e}），本次按原来的方式检查", "info")
            for cls, name, fn in reversed(undo):
                setattr(cls, name, fn)
            undo = []
            sections.active = False
    try:
        yield
    finally:
        for cls, name, fn in reversed(undo):
            setattr(cls, name, fn)
        if sections is not None and sections.active and (sections.answered or sections.capped):
            em.log(f"Instagram：{sections.answered} 条 Reels 已在作者文件夹里（或删除过），没有请求详情"
                   + (f"；更新只看最近 {IG_HIGHLIGHTS_UPDATE} 个精选集（其余 {sections.capped} 个留到完整扫描）"
                      if sections.capped else ""))


# ---------------------------------------------------------------- deleted works (v0.11)
@contextmanager
def skip_deleted_works(em: Emitter) -> Iterator[None]:
    """While the job runs: gallery-dl's own existence check (``PathFormat.exists``) also says yes for a file of a work
    the user deleted from the library (``base.skip_deleted``).  It is what gallery-dl asks at every point where it
    looks for a file on disk - before a download in ``handle_url``, after the response named the extension, after
    yt-dlp chose the format of a ``ytdl:`` URL - so everything that goes through gallery-dl's own downloader
    (``_gdl_url``: the compat fallback, ``ytdl:`` / extension-less URLs, ``http-metadata``, the 401/403/404 second
    tries) skips such a work exactly like a file that is there: ``handle_skip`` -> ``_Out.skip`` 「已存在」 ->
    ``_after_file(skipped=True)``, the same per-post streak as the native path; nothing is downloaded."""
    undo: list = []
    try:
        from gallery_dl import path as gpath

        orig = gpath.PathFormat.exists

        def exists(self, *args, **kwargs):
            if orig(self, *args, **kwargs):
                return True
            try:
                return bool(self.extension and self.realpath) and skip_deleted(Path(self.realpath))
            except Exception:  # noqa: BLE001  (a broken record never breaks a download)
                return False

        gpath.PathFormat.exists = exists
        undo.append((gpath.PathFormat, "exists", orig))
    except Exception as e:  # noqa: BLE001  (an incompatible gallery-dl: its own check only, never a crash)
        em.log(f"已删除作品的记录无法用于 gallery-dl 自带的下载（{type(e).__name__}: {e}）", "debug")
    try:
        yield
    finally:
        for cls, name, fn in reversed(undo):
            setattr(cls, name, fn)


# ---------------------------------------------------------------- visitor identity (v0.9)
def _anonymous(spec: TaskSpec) -> bool:
    """No user cookies configured: the same rule as ``base.make_session`` (a cookies.txt that exists, or a
    browser) -- a login is never mixed with a stored visitor identity."""
    return not has_user_cookies(spec)


def _visitor_cookies(spec: TaskSpec) -> Optional[list]:
    """The stored visitor cookies for an anonymous task of a visitor platform (``[]``: none stored yet),
    None when the task must not use a visitor identity at all."""
    try:
        from ..core import visitor
        if not _anonymous(spec) or not visitor.enabled() or not visitor.supported(spec.platform):
            return None
        return list(visitor.to_cookiejar(spec.platform))
    except Exception:  # noqa: BLE001  (a broken store means "no identity", never a failed task)
        return None


def _settle_visitor(spec: TaskSpec, em: Emitter, extractors: list, used: bool, rejected: bool) -> None:
    """Save the visitor cookies the extractor sessions ended up with (later sessions win), or forget the
    stored identity when it got nothing but a block / failure."""
    try:
        from ..core import visitor
        cookies: list = []
        for ex in extractors:
            jar = getattr(ex, "cookies", None)
            if jar is not None:
                cookies.extend(list(jar))
        if rejected:
            if used:
                visitor.forget(spec.platform, cookies)
                em.log("访客身份未能获取到内容，已丢弃，下次使用新的访客身份", "debug")
            return
        n = visitor.remember_cookies(spec.platform, cookies)
        if n:
            em.log(f"已保存访客身份（{n} 个 Cookie）供下次任务使用", "debug")
    except Exception as e:  # noqa: BLE001
        em.log(f"访客身份保存失败：{type(e).__name__}: {e}", "debug")


def _stopped_by(seen: dict, e: BaseException, exception) -> None:
    """v0.18 (the report): note which of gallery-dl's own error classes stopped an extractor - by class, never by the
    status bit.  A class a later gallery-dl no longer has is never matched."""
    if isinstance(e, getattr(exception, "NotFoundError", ())):
        seen["not_found"] = True
    elif isinstance(e, getattr(exception, "ChallengeError", ())):
        seen["challenge"] = True
    elif isinstance(e, tuple(getattr(exception, n) for n in ("AuthenticationError", "AuthorizationError")
                             if isinstance(getattr(exception, n, None), type))):
        seen["auth"] = True


def task_stopped(em) -> Optional[LocalError]:
    """v0.12: the full disk / network down that stopped this task (``Emitter.local_error``), else None."""
    err = getattr(em, "local_error", None)
    return err if isinstance(err, LocalError) else None


def local_stop(em, lines) -> Optional[LocalError]:
    """v0.12: the stop of this task, else a full disk / a network that is down among gallery-dl's error ``lines``
    (that one then stops the task); None for anything else."""
    stop = task_stopped(em)
    if stop is not None:
        return stop
    for line in lines:
        what = local_kind(line)
        if what:
            cls = DiskFullError if what == "disk" else NetworkDownError
            err = cls(f"{LOCAL_LABELS[cls.local]}：{str(line)[:300]}")
            stopper = getattr(em, "stop_local", None)
            if callable(stopper):
                stopper(err)
            return err
    return None


def root_stop(em, spec: TaskSpec, why: str) -> Optional[LocalError]:
    """v0.12: a file gallery-dl's own downloader failed while the download drive itself is gone (USB disk unplugged,
    share dropped): this machine's problem ``root`` stops the task (it waits for the drive), as in the native
    downloader (``MediaDownloader._gone``); None while the drive is there."""
    if _base.root_available(spec.out_dir):
        return None
    err = LocalError(f"{LOCAL_LABELS['root']}：{str(why or '')[:300]}", local="root")
    stopper = getattr(em, "stop_local", None)
    if callable(stopper):
        stopper(err)
    return err


def run_gallery_dl(spec: TaskSpec, em: Emitter, url: Optional[str] = None,
                   extractor_opts: Optional[dict] = None,
                   directory: Optional[list[str]] = None,
                   filename: Optional[str] = None,
                   caption: Optional[dict] = None,
                   date_field: Optional[str] = None,
                   pinned_expr: str = "",
                   post_key_fields=DEFAULT_POST_KEYS,
                   incremental_folder=None,
                   native_download: bool = True,
                   carried=None,
                   instagram: bool = False,
                   report: Optional[dict] = None,
                   child_guard: Optional[Callable[[str], str]] = None,
                   ytdl_opts: Optional[dict] = None,
                   guard: bool = False) -> int:
    """``incremental_folder``: the author folder whose ``.og_incomplete`` marker (see
    ``common.IncompleteMarker`` / ``common.plan_scan``) disables the per-post streak for one full scan; v0.11: the
    run's outcome for that folder goes through ``common.finish_listing`` (interrupted / failed files / TikTok
    count; ``partial`` only when 「最多 N 条」 really cut the listing - a post beyond the limit was offered, or with an
    extractor-level range such as TikTok's the listing did not end short of N - or the date filter left a post out /
    stopped paging).
    ``native_download=False`` lets gallery-dl download everything itself (pre-v0.6 behaviour).
    v0.12: raises ``DiskFullError`` / ``NetworkDownError`` for this machine's problems (module docstring).
    v0.13: ``carried(kwdict) -> bool`` marks the posts the task only carries along (X: the quoted tweet of a single
    tweet): a file or caption of such a work the user deleted from the library is skipped before anything is queued or
    looked up (``base.secondary_deleted``), whatever ``IGNORE_DELETED`` says; a listing cut by a rate limit after some
    files also cools the platform (``Emitter.rate_cut``).
    v0.16: ``instagram`` - the Instagram run's redirects and sections (module docstring); ``report`` (a dict) gets
    ``status``, the last ``errors`` gallery-dl logged, ``redirect`` ('challenge' / 'home' / 'login' / '') and its
    ``section``, and ``private`` (gallery-dl warned that the profile's posts are private).
    v0.17: ``child_guard(url) -> reason`` (「其他网站」: ``sites.child_reason``) - every link a job would queue, every
    ``ytdl:`` link and every file link is shown to it first; a reason skips the link with the log line
    ``SKIPPED_CHILD``.  None (every built-in platform) changes nothing.  ``ytdl_opts``: more raw options of
    gallery-dl's yt-dlp downloader (「其他网站」: ``allowed_extractors`` / ``match_filter``).  Files gallery-dl
    downloads itself report their bytes (module docstring: Bytes).
    v0.18 (contract C4): ``report`` also gets three booleans - ``not_found`` (an extractor of the run, the link's or a
    child's, stopped with gallery-dl's ``NotFoundError``), ``challenge`` (``ChallengeError``: a bot-check page) and
    ``auth`` (``AuthenticationError`` / ``AuthorizationError`` / ``AuthRequired``) - decided by the exception class,
    never by the status bits.  ``guard`` (the new platforms and 「其他网站」; False for Instagram and the platforms of
    v0.17, whose runs stay byte for byte as before): the runaway guard.  It wraps the job's ``extractor.request`` per
    task (as ``quality_patches`` wraps its methods; an extractor without that method runs unguarded, with one log line,
    and the guard is never part of ``gdl_compat.TABLES``) and stops the extractor (``StopExtraction``, the task
    incomplete, 「已停止：这个网站的列表在原地打转（第 N 个请求没有新内容）」) when (1) the same URL with the same
    query is requested the 5th time, counting only 2xx answers that brought no item this run had not seen (a wait and
    a retry of the same URL after a 429 never counts), (2) 50 requests in a row brought nothing new - new = a post id
    or a file URL not seen earlier in this run, so a scan over files that are all on disk already still progresses -
    or (3) the task made 5,000 requests.  While it is on, ``handler.errors`` keeps the last 200 lines only."""
    from gallery_dl import config, exception, job, output

    stop = task_stopped(em)
    if stop is not None:                # an earlier part of the task stopped it already
        raise type(stop)(str(stop), local=stop.local)
    url = url or spec.url
    o = spec.options
    dry_run = bool(getattr(o, "dry_run", False))
    anonymous = _anonymous(spec)
    config.clear()
    config.set((), "base-directory", spec.out_dir)
    # <out>/<platform>/<user>/...  — gallery-dl's own "category" is the site name
    config.set(("extractor",), "directory", directory or [
        spec.platform, "{author[name]|user[name]|user[screen_name]|username|owner_id|user|category}"])
    if filename:
        config.set(("extractor",), "filename", filename)
    # existing files are skipped one by one; the incremental stop is decided per *post* below
    config.set(("extractor",), "skip", True)
    # never write the session's cookies back into the user's cookies.txt (gallery-dl's default does)
    config.set(("extractor",), "cookies-update", False)
    plan = plan_scan(spec, em, incremental_folder, logged_in=not anonymous)
    if plan.forced:
        em.warn(full_scan_note(incremental_folder, limit_text(o), run_range(o)))
    streak = PostStreak(plan.limit)
    config.set(("extractor",), "timeout", o.timeout)
    config.set(("extractor",), "retries", 4)
    if instagram:
        # Never replace Instagram's own 6–12 s jitter with the old fixed 3 s default. Adaptive throttling still
        # raises this floor when its task-level request interval is larger.
        lo, hi = max(float(o.sleep or 0), 6.0), max(2 * float(o.sleep or 0), 12.0)
        config.set(("extractor",), "sleep-request", f"{lo:g}-{hi:g}")
    elif o.sleep:
        config.set(("extractor",), "sleep-request", o.sleep)
    if o.max_items:
        config.set(("extractor",), "post-range", f"1-{o.max_items}")
    media_limited = bool(gallery_filter(o))
    if not kind_enabled(o, "video") and not kind_enabled(o, "audio"):
        config.set(("extractor",), "videos", False)
    # date range -> post filter (skip newer, abort paging at the first older post)
    date_expr = date_filter_expr(o, date_field, pinned_expr) if date_field else None
    if date_expr:
        config.set(("extractor",), "post-filter", date_expr)
        em.log(f"日期过滤: {o.date_from or '…'} ~ {o.date_to or '…'}"
               + ("（遇到更早的作品即停止翻页）" if o.date_from else ""))
    if int(getattr(o, "speed_limit_kb", 0) or 0) > 0:
        config.set(("downloader",), "rate", int(o.speed_limit_kb) * 1024)      # bytes/s
    max_bytes = size_cap(spec)
    if max_bytes:
        config.set(("downloader", "http"), "filesize-max", f"{max_bytes // MB}M")
    # v0.17: a progress line every half second, and the merge of a video's two streams shows in the 信息 column
    config.set(("downloader",), "progress", GDL_PROGRESS_S)
    raw: dict = {"postprocessor_hooks": [lambda d: _merge_hook(em, d)]}
    if height_cap(spec):
        raw["format_sort"] = [f"res:{height_cap(spec)}"]
    raw.update(ytdl_opts or {})
    if media_limited:
        previous_filter = raw.get("match_filter")
        selected_filter = ytdl_filter(o)

        def selected_media(info, *, incomplete=False):
            if previous_filter is not None:
                try:
                    reason = previous_filter(info, incomplete=incomplete)
                except TypeError:
                    # Match yt-dlp's compatibility path for one-argument filters.
                    reason = None if incomplete else previous_filter(info)
                if reason is not None:
                    return reason
            return selected_filter(info, incomplete=incomplete)

        raw["match_filter"] = selected_media
        raw.update(ytdl_options(o))
    config.set(("downloader", "ytdl"), "raw-options", raw)
    if spec.proxy:
        config.set(("extractor",), "proxy", spec.proxy)
        config.set(("downloader",), "proxy", spec.proxy)
    c = spec.cookies or {}
    if c.get("file"):
        config.set(("extractor",), "cookies", c["file"])
    elif c.get("browser"):
        config.set(("extractor",), "cookies", [c["browser"]])
    if spec.ffmpeg:
        config.set(("downloader", "ytdl"), "cmdline-args", ["--ffmpeg-location", spec.ffmpeg])
    for cat, opts in (extractor_opts or {}).items():
        for k, v in opts.items():
            config.set(("extractor", cat), k, v)

    captions = _CaptionWriter(spec, em, caption) if (caption and o.captions and not dry_run) else None
    if captions is not None:
        captions.carried = carried
    if dry_run:
        em.log("试运行（dry-run）：只解析列表，不下载文件、不写文案")
    # TikTok profile: 「列出 N / 共 M」 (the TikTok helpers are set up once the compat check below has run)
    stats = TiktokStats() if spec.platform == "tiktok" and incremental_folder is not None else None
    aborted: list[str] = []             # the extractor stopped with an error (not a deliberate stop)
    stopped_by = {"not_found": False, "challenge": False, "auth": False}    # v0.18: by which error class (report)
    # the listing was cut on purpose (finish_listing ``partial``): a post beyond 「最多 N 条」 was offered, or the date
    # filter left a post out / stopped paging at an older one (``stop``: paging did stop there).  A listing that simply
    # ended is not partial
    cut = {"limit": False, "date": False, "stop": False}
    own_range = bool(o.max_items) and any(str(k).endswith("-range") for opts in (extractor_opts or {}).values()
                                          for k in (opts or {}))
    # anonymous visitor identity (core/visitor.py): None = never for this task (user cookies / platform)
    visitor_jar = _visitor_cookies(spec)
    if visitor_jar:
        em.log(f"使用已保存的访客身份（{len(visitor_jar)} 个 Cookie）", "debug")
    extractors: list = []               # every extractor that ran (their sessions' cookies are saved at the end)

    # logging -> emitter
    output.initialize_logging(logging.WARNING)
    handler = _EmitterLogHandler(em, max_errors=200 if guard else 0)
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    # shared native downloader (created on first use: its session copies the extractor's cookies)
    ctx: dict = {"dl": None}
    ctx_lock = threading.Lock()
    deferred: list[tuple] = []          # (job, url, kwdict, dir_kwdict): retry via gallery-dl's downloader
    fail_before = em.fail
    size_hints: dict = {}               # url -> bytes the extractor told (TikTok DataSize, see quality_patches)
    # v0.16 (Instagram): the first redirect and the section it stopped ({"page", "section", "told"}); the profile's
    # sections (IgSections, set once the compat check below has run)
    redirect = {"page": "", "section": "", "told": False}
    ig_refusal = {"kind": ""}
    runaway = _ListingGuard() if guard else None
    guard_rate = {"message": ""}
    missing_guard = [False]
    sections: Optional[IgSections] = None

    def check_instagram_refusal() -> None:
        if ig_refusal["kind"] == "verify":
            raise NeedVerifyError(IG_CHALLENGE_MSG)
        if ig_refusal["kind"] == "rate":
            raise RateLimitedError("Instagram 暂时限制了访问（API 拒绝请求），已停止后续请求，请稍后再试")

    def close_session(session) -> None:
        try:
            session.close()
        except Exception as e:  # noqa: BLE001 - resource cleanup cannot replace an extraction's real outcome
            em.log(f"关闭下载会话失败：{type(e).__name__}", "debug")

    def downloader() -> MediaDownloader:
        with ctx_lock:
            if ctx["dl"] is None:
                ctx["dl"] = MediaDownloader(spec, em, make_session(spec))
            return ctx["dl"]

    def native_fetch(j, u, kwdict, dir_kw, urls, path: Path, shown: str, hdr: dict) -> None:
        """Pool job: MediaDownloader fetch with gallery-dl's headers; 401/403/404 -> deferred to
        gallery-dl's own downloader (run after the listing), anything else -> fail.
        ``path`` is gallery-dl's real (on Windows extended-length prefixed) path, ``shown`` the plain
        one that events / the library index see (what ``_Out.success`` reported before)."""
        try:
            reason = existing_reason(path)
            if reason:
                report_existing_skip(em, shown, reason)
                return
            hint = next((size_hints[x] for x in urls if x in size_hints), None)
            if hint and max_bytes:
                downloader().fetch(urls, path, hdr, size=hint)
            else:
                downloader().fetch(urls, path, hdr)
            em.file("ok", shown)
        except TooLarge as e:
            em.file("skip", shown, str(e))
        except Exception as e:  # noqa: BLE001
            code = http_status(e)
            if isinstance(e, LocalError) or local_kind(e) == "disk":
                # v0.12: this machine's problem stopped the task (MediaDownloader): no failed file of the listing
                em.file("fail", shown, f"{type(e).__name__}: {e}", local=True)
            elif code in GDL_FALLBACK_CODES:
                with ctx_lock:
                    deferred.append((j, u, kwdict, dir_kw))
                em.log(f"{path.name}: HTTP {code}，稍后改用 gallery-dl 自带下载器重试", "debug")
            else:
                em.file("fail", shown, f"{type(e).__name__}: {e}")

    class _Out(output.NullOutput):
        def __init__(self):
            self.current = None
            self.capped = 0
            # what gallery-dl reported for the file its own downloader is handling (``_gdl_url``): "ok" / "skip",
            # None = nothing (it failed).  Set on the job's thread only (the native pool reports to ``em`` itself)
            self.last = None
            # v0.17: the bytes of the file gallery-dl's own downloader is handling (one count per file: a new stream
            # - the audio after the video - adds to the one before)
            self._base = self._last = self._top = 0

        def _name(self, path=None) -> str:
            return os.path.basename(str(self.current or path or ""))

        def start(self, path):
            self.current = path
            self._base = self._last = self._top = 0
            em.bytes(self._name(), 0, None)              # (the start of the file: its speed is measured from here)

        def skip(self, path):
            self.last = "skip"
            if handler.size_capped > self.capped:          # filesize-max refused it (gallery-dl calls that a skip)
                self.capped = handler.size_capped
                em.file("skip", path, cap_message(spec))
                return
            report_existing_skip(em, path, existing_reason(Path(path)) or '下载器报告跳过（当前位置需主动检查）')

        def success(self, path):
            self.last = "ok"
            if self.current:
                # what the progress lines did not report (a short file, the end of a stream, a merged video) is
                # counted from the file's real size
                try:
                    size = os.path.getsize(str(path))
                except (OSError, TypeError, ValueError):
                    size = 0
                done = max(self._top, size)
                em.bytes(self._name(path), done, done or None)
            em.file("ok", path)

        def progress(self, total, done, bps):
            if self.current:
                done = int(done or 0)
                if done < self._last:                     # a new stream of the same file started
                    self._base += self._last
                self._last = done
                self._top = max(self._top, self._base + done)
                em.bytes(self._name(), self._base + done, (self._base + int(total)) if total else None)

    class _Job(job.DownloadJob):
        def __init__(self, u, parent=None):
            super().__init__(u, parent)
            self.out = _Out()
            self._dir_kw = None
            self._streak = streak               # v0.16: an Instagram profile's job has its own (IgSections)
            if spec.platform == "pinterest" and parent is not None:
                self._streak = PostStreak(plan.limit)   # an existing board must not stop a different board's pins
            self._seg = ""
            self._parent_job = parent
            self._request_original = None
            # API helpers often cache extractor.request while initialize() runs. Install before that cache exists.
            if runaway is not None:
                request = getattr(self.extractor, "request", None)
                if callable(request):
                    self._request_original = request, "request" in vars(self.extractor)
                    def request_guard(url, *args, **kwargs):
                        if runaway.before():
                            raise exception.StopExtraction()
                        response = request(url, *args, **kwargs)
                        runaway.after(url, kwargs, response)
                        return response
                    self.extractor.request = request_guard
                elif not missing_guard[0]:
                    missing_guard[0] = True
                    em.log("这个提取器没有请求接口，列表失控保护不可用")

        def _init(self):
            super()._init()
            if media_limited:
                previous_url_predicate = self.pred_url

                def selected_url(u, kwdict):
                    # Keep the extractor's own unique/range/filter policy intact.
                    if not previous_url_predicate(u, kwdict):
                        return False
                    if str(u).lower().startswith("ytdl:"):
                        # Metadata often still says mp4 here. The actual selected
                        # codecs, including audio-only intent, are decided by yt-dlp.
                        return kind_enabled(o, "video") or kind_enabled(o, "audio")
                    mime = str(kwdict.get("mimetype") or kwdict.get("mime_type")
                               or kwdict.get("content_type") or "").split(";", 1)[0].strip().lower()
                    kind = next((value for value in ("image", "video", "audio")
                                 if mime.startswith(value + "/")), "")
                    if not kind:
                        kind = kind_for_extension(kwdict.get("extension"))
                    return kind_enabled(o, "document" if kind == "unknown" else kind)

                self.pred_url = selected_url
            self._limit_hit = False
            extractors.append(self.extractor)
            if sections is not None and sections.active:
                self._seg = str(getattr(self.extractor, "subcategory", "") or "")
                self._streak = sections.streak(self._seg)
                try:
                    self.extractor._og_job = self               # (the Reels list feeds this job's streak)
                except Exception:  # noqa: BLE001
                    pass
            jar = getattr(self.extractor, "cookies", None)    # None for dispatchers (no session of their own)
            if guard and spec.platform == "tumblr":
                session = getattr(self.extractor, "session", None)
                if session is not None:
                    def inspect_tumblr(response, *args, **kwargs):
                        if response.status_code == 429:
                            headers = response.headers
                            raw = (headers.get("x-ratelimit-perday-reset")
                                   if headers.get("x-ratelimit-perday-remaining") == "0"
                                   else headers.get("x-ratelimit-perhour-reset"))
                            try:
                                seconds = max(1, int(float(raw or 3600)))
                            except (TypeError, ValueError, OverflowError):
                                seconds = 3600
                            guard_rate["message"] = f"Tumblr 接口额度用完，等待 {seconds} 秒后再试"
                            handler.rate_limited = True
                            em.log(f"Waiting for {seconds} seconds (429 Too Many Requests)")
                            raise exception.StopExtraction()
                        return response
                    session.hooks.setdefault("response", []).append(inspect_tumblr)
            if instagram:
                session = getattr(self.extractor, "session", None)
                if session is not None:
                    def inspect_instagram(response, *args, **kwargs):
                        from .ig_api import refusal_of_response

                        path = urlparse(str(getattr(response, "url", ""))).path
                        location = str(getattr(response, "headers", {}).get("Location", ""))
                        if path.startswith(("/api/", "/graphql")) or "/challenge/" in location:
                            refusal = refusal_of_response(response)
                            if refusal:
                                ig_refusal["kind"] = refusal
                                # Stop before gallery-dl's request retry loop or catch-all can conceal the reason.
                                raise exception.StopExtraction()
                        return response

                    session.hooks.setdefault("response", []).append(inspect_instagram)
            if visitor_jar and jar is not None:
                for ck in visitor_jar:
                    jar.set_cookie(copy.copy(ck))
            if o.max_items or date_expr:
                # 「最多 N 条」: stop once N posts were accepted (with a post-filter gallery-dl's post-range no longer
                # stops the extractor, skip=None) - a post offered beyond them means the limit cut the listing; the
                # date filter leaving a post out (or its abort() at an older one) cut it too (``cut``: partial)
                orig, n = self.pred_post, [0]

                def pred_post(u, kwdict):
                    if o.max_items and n[0] >= o.max_items:
                        self._limit_hit = cut["limit"] = True
                        raise exception.StopExtraction()
                    try:
                        ok = orig(u, kwdict)
                    except exception.StopExtraction:
                        if date_expr:
                            cut["date"] = cut["stop"] = True
                        raise
                    if ok:
                        n[0] += 1
                        return True
                    if date_expr:
                        cut["date"] = True
                    return False
                self.pred_post = pred_post

        def dispatch(self, messages):
            try:
                return super().dispatch(messages)
            except exception.StopExtraction:
                # make the "stop paging" paths visible (job.run() swallows them)
                if self._limit_hit:
                    em.log(f"已达到数量上限 {o.max_items}，停止翻页")
                elif self._streak.stopped:
                    where = f"（{IG_SECTION_LABELS.get(self._seg, self._seg)}）" if self._seg else ""
                    em.log(f"增量更新{where}：连续 {self._streak.streak} 个作品的文件都已存在，停止继续翻页"
                           "（想完整重新扫描可取消勾选「只补新内容」）")
                elif date_expr:
                    em.log(f"日期过滤：已到达早于 {o.date_from} 的作品，停止翻页")
                raise
            except Exception as e:
                # the extractor stopped on an error (job.run() logs it): the listing is cut short
                if not isinstance(e, (exception.TerminateExtraction, exception.RestartExtraction)):
                    aborted.append(f"{type(e).__name__}: {e}"[:300])
                    _stopped_by(stopped_by, e, exception)
                    if instagram:
                        self._redirected(e)
                raise

        def _redirected(self, e) -> None:
            """v0.16: Instagram redirected this job's request (``redirect_page``): remember the first one and its
            section; a soft block tells the scheduler at once."""
            page = redirect_page(e)
            if not page or redirect["page"]:
                return
            seg = self._seg or str(getattr(self.extractor, "subcategory", "") or "")
            redirect["page"], redirect["section"] = page, IG_SECTION_LABELS.get(seg, "主页")
            if page == "home":
                redirect["told"] = tell_reason(em, "soft_block", redirect["section"])

        def handle_queue(self, url, kwdict):
            if guard_rate["message"] or (runaway is not None and runaway.reason):
                raise exception.TerminateExtraction()
            if instagram and (redirect["page"] or handler.redirect or ig_refusal["kind"]):
                raise exception.TerminateExtraction()     # v0.16: Instagram redirected the run: no further section
            if child_guard is not None and self._child_refused(url):
                return None                               # v0.17: never followed (with or without ``_extractor``)
            return super().handle_queue(url, kwdict)

        def _child_refused(self, url) -> bool:
            """v0.17: the child guard refuses ``url``: one log line, the link is skipped."""
            try:
                why = child_guard(str(url or ""))
            except Exception as e:  # noqa: BLE001  (a guard that fails refuses)
                why = f"{type(e).__name__}: {e}"[:120]
            if not why:
                return False
            em.log(SKIPPED_CHILD.format(reason=why, host=_child_host(url)))
            return True

        def handle_directory(self, kwdict):
            if runaway is not None:
                runaway.progress("post", post_key(kwdict, post_key_fields))
            # a new post starts: the previous one is judged now, before any file of this one is touched
            if self._streak.limit and self._streak.boundary(post_key(kwdict, post_key_fields)):
                raise exception.StopExtraction()
            super().handle_directory(kwdict)
            self._dir_kw = kwdict

        # -- native path -------------------------------------------------------------
        def handle_url(self, u, kwdict):
            if runaway is not None:
                runaway.progress("file", u)
            if task_stopped(em) is not None:
                raise exception.TerminateExtraction()     # v0.12: stopped for this machine: no further file / page
            if child_guard is not None and self._child_refused(u):
                return None                               # v0.17: a ytdl: / file link of a built-in platform
            if carried is not None and self._carried_gone(kwdict):
                return self._after_file(kwdict, True, in_place=False)
            if sections is not None:
                sections.saw(post_key(kwdict, post_key_fields))      # (the Reels list knows it from now on)
            em.add_total(1)
            pf = self.pathfmt
            if not native_download or self.hooks or self.archive is not None or self.metadata_http:
                return self._gdl_url(u, kwdict)
            pf.set_filename(kwdict)
            if not pf.extension or not str(u).startswith(("http://", "https://")):
                return self._gdl_url(u, kwdict)          # ytdl: manifests / unknown extension
            pf.build_path()
            path, shown = Path(pf.realpath), str(pf.path)
            reason = existing_reason(path)
            existed = bool(reason)
            urls = [u] + [x for x in (kwdict.get("_fallback") or ())
                          if isinstance(x, str) and x.startswith(("http://", "https://"))]
            if existed:
                report_existing_skip(em, shown, reason)
            elif dry_run:
                if max_bytes and self._over_cap(urls, kwdict):
                    em.file("skip", shown, cap_message(spec))
                else:
                    report_planned(em, shown, False)
            else:
                dl = downloader()
                _sync_cookies(dl.session, self.extractor)
                dl.submit(native_fetch, self, u, kwdict, self._dir_kw, urls, path, shown,
                          _file_headers(self.extractor, kwdict), count=False)
            self._after_file(kwdict, existed, in_place=True)

        def _carried_gone(self, kwdict) -> bool:
            """v0.13: a file of a carried-along work (``carried``) that the user deleted from the library: it is
            neither queued nor revived, the record stays (``secondary_deleted``)."""
            try:
                if not carried(kwdict):
                    return False
                pf = self.pathfmt
                pf.set_filename(kwdict)
                if pf.extension:
                    pf.build_path()
                    path = pf.realpath
                else:
                    path = pf.realdirectory + pf.build_filename(kwdict)
            except Exception:  # noqa: BLE001  (undecidable: the file is handled as before)
                return False
            return secondary_deleted(Path(path), em)

        def _over_cap(self, urls: list, kwdict) -> bool:
            """Dry-run size-cap decision: the extractor's size hint, else a HEAD probe."""
            size = next((size_hints[x] for x in urls if x in size_hints), None)
            if size is None:
                dl = downloader()
                _sync_cookies(dl.session, self.extractor)
                size = dl.probe_size(urls, _file_headers(self.extractor, kwdict))
            return bool(size and size > max_bytes)

        def _after_file(self, kwdict, skipped: bool, in_place: bool, judge: bool = True) -> None:
            if listing is not None:
                listing.depth.file(post_key(kwdict, post_key_fields), skipped)
            if captions is not None and in_place:
                captions.write(self.pathfmt, kwdict)      # first file of the post -> its .txt
            if not judge or not self._streak.limit:
                return
            key = post_key(kwdict, post_key_fields)
            # (v0.16, an Instagram profile's sections: only a post with files before this run counts as existing)
            had = skipped and (sections is None or not sections.active or sections.had(key))
            if self._streak.file(key, had, kwdict.get("num"), kwdict.get("count")):
                raise exception.StopExtraction()

        # -- gallery-dl's own downloader (a deleted work is skipped there too: skip_deleted_works) ----
        def _gdl_url(self, u, kwdict, judge: bool = True):
            if dry_run:
                pf = self.pathfmt
                pf.set_filename(kwdict)
                if pf.extension:
                    pf.build_path()
                    existed = report_planned(em, pf.path, file_exists(Path(pf.realpath)))
                else:
                    existed = report_planned(em, os.path.join(pf.directory or "", pf.build_filename(kwdict)))
                return self._after_file(kwdict, existed, in_place=True, judge=judge)
            if task_stopped(em) is not None:
                raise exception.TerminateExtraction()     # v0.12 (see handle_url)
            # decided from what gallery-dl reported for *this* file (``_Out.last``), never from the shared counters:
            # native pool downloads of earlier posts finish meanwhile and would hide a failure here
            self.out.last = None
            capped_before = handler.size_capped
            lines = handler.tap()                         # (what this thread logs while gallery-dl tries the file)
            audio_pathfmt = None
            if str(u).lower().startswith("ytdl:") and kind_enabled(o, "audio") and not kind_enabled(o, "video"):
                audio_pathfmt = self.pathfmt
                had_filename_builder = "build_filename" in vars(audio_pathfmt)
                previous_filename_builder = audio_pathfmt.build_filename

                def audio_filename(kw):
                    # yt-dlp fills the actual container after extraction. Its part
                    # template temporarily removes that suffix: mark both paths.
                    extension = audio_pathfmt.extension
                    if kw.get("extension") == audio_pathfmt.prefix and kind_for_extension(extension) == "video":
                        full = previous_filename_builder({**kw, "extension": audio_pathfmt.prefix + extension})
                        return mark_audio_filename(full)[:-len(extension)]
                    return mark_audio_filename(previous_filename_builder(kw))

                audio_pathfmt.build_filename = audio_filename
            try:
                super().handle_url(u, kwdict)
            except OSError as e:
                if _base.root_available(spec.out_dir):    # (a full disk is re-raised as before, see local_stop)
                    raise
                lines.insert(0, f"{type(e).__name__}: {e}")     # (the drive is gone: decided below)
                self.out.last = None
            finally:
                if audio_pathfmt is not None:
                    if had_filename_builder:
                        audio_pathfmt.build_filename = previous_filename_builder
                    else:
                        del audio_pathfmt.build_filename
                handler.untap()
            last = self.out.last
            if last is None:
                if handler.size_capped > capped_before:      # gallery-dl's filesize-max refused it
                    em.file("skip", kwdict.get("filename") or u, cap_message(spec))
                    return self._after_file(kwdict, False, in_place=False, judge=judge)
                # v0.12: its downloader only logged a network that is down (a failed name lookup …) and gave up, or the
                # download drive is gone: this machine's problem stops the task, as in the native downloader -- a
                # local failure, never a failed file of the listing
                stop = (local_stop(em, lines) if any(local_kind(x) for x in lines)
                        else root_stop(em, spec, lines[0] if lines else "下载失败"))
                if stop is not None:
                    pf = self.pathfmt
                    shown = str(pf.path) if pf is not None and pf.filename else (kwdict.get("filename") or u)
                    em.file("fail", shown, f"{type(stop).__name__}: {stop}", local=True)
                    raise exception.TerminateExtraction()
                em.file("fail", kwdict.get("filename") or u, "下载失败")
            self._after_file(kwdict, last == "skip", in_place=last in ("ok", "skip"), judge=judge)

        def handle_finalize(self):
            self._streak.finish()
            try:
                return super().handle_finalize()
            finally:
                if self._request_original is not None:
                    request, own = self._request_original
                    if own:
                        self.extractor.request = request
                    else:
                        del self.extractor.request
                if self._parent_job is not None:
                    ex = self.extractor
                    if visitor_jar is not None:
                        jar = getattr(ex, "cookies", None)
                        if jar is not None:
                            extractors.append(SimpleNamespace(cookies=tuple(copy.copy(c) for c in jar)))
                    if ex in extractors:
                        extractors.remove(ex)
                    session = getattr(ex, "session", None)
                    parent_session = getattr(self._parent_job.extractor, "session", None)
                    if session is not None and session is not parent_session:
                        close_session(session)

    try:
        top = _Job(url)
        missing = gdl_compat.runtime_missing(top, spec.platform)
        if missing and native_download:
            # a gallery-dl whose internals moved: its own download path only (no native path, no TikTok helpers)
            native_download = False
            em.warn(f"当前 gallery-dl 版本不完全兼容（缺少 {gdl_compat.describe(missing)}），"
                    "本次改用 gallery-dl 自带的下载方式")
        # TikTok: listed posts that are complete need no post page, in incremental checks and full scans alike;
        # with a streak, paging stops once the listing settles it (not with a date range: older posts abort
        # paging there anyway)
        listing = (TiktokListing(streak, cut_listing=not date_expr)
                   if spec.platform == "tiktok" and native_download else None)
        if missing:
            stats = None
        # v0.16: an Instagram profile's sections (the module docstring), only while gallery-dl has what they rely on
        if (instagram and native_download and incremental_folder is not None and not (o.date_from or o.date_to)
                and not o.max_items and o.videos and o.images):
            gone = gdl_compat.ig_sections_missing()
            if gone:
                em.log(f"Instagram 分段检查不可用（gallery-dl 缺少 {gdl_compat.describe(gone)}），本次按原来的方式检查")
            else:
                sections = IgSections(incremental_folder, plan.limit)
        with skip_deleted_works(em):
            with quality_patches(spec, em, size_hints), tiktok_listing(listing, em), tiktok_stats(stats, em), \
                    ig_sections(sections, em):
                try:
                    status = top.run()
                except exception.TerminateExtraction:
                    status = top.status                   # v0.12: stopped for this machine (raised below)
            # Account protection must reach the worker even if a pending media write also failed. The finally
            # block still drains its pool and closes sessions, retaining this refusal as the primary outcome.
            check_instagram_refusal()
            if ctx["dl"] is not None:
                ctx["dl"].wait()                          # v0.12: raises the full disk / network down that stopped it
            stop = local_stop(em, handler.errors)
            if stop is not None:
                raise stop                                # (gallery-dl's own downloader / the extractor's requests)
            # files the native downloader was refused for: gallery-dl's exact request as a second try
            for j, u, kwdict, dir_kw in list(deferred):
                if task_stopped(em) is not None:
                    break
                try:
                    if dir_kw is not None:
                        j.pathfmt.set_directory(dir_kw)
                    j._gdl_url(u, kwdict, judge=False)
                except exception.StopExtraction:
                    pass
                except exception.TerminateExtraction:
                    break
                except Exception as e:  # noqa: BLE001  (a full disk: a local failure, see Emitter.file)
                    em.file("fail", kwdict.get("filename") or u, f"{type(e).__name__}: {e}")
                status |= j.status & 4
            stop = local_stop(em, handler.errors)
            if stop is not None:
                raise type(stop)(str(stop), local=stop.local)
    finally:
        interrupted = sys.exc_info()[0] is not None
        dl = ctx["dl"]
        try:
            if dl is not None:
                try:
                    if not interrupted:
                        dl.wait()
                finally:
                    from .netdisk import close_quietly

                    close_quietly(dl)
                    dl_session = getattr(dl, "session", None)
                    if dl_session is not None:
                        close_session(dl_session)
        finally:
            root.removeHandler(handler)
            for ex in extractors:
                session = getattr(ex, "session", None)
                if session is not None:
                    close_session(session)
    if em.fail > fail_before:
        status |= 4
    if guard_rate["message"]:
        status |= 4

    if captions is not None and captions.written:
        em.log(f"已保存 {captions.written} 个文案 .txt")
    nothing = (em.ok + em.skip) == 0
    rate_cut = not nothing and handler.rate_limited and bool(status)
    if not nothing and handler.post_failures:
        # errors gallery-dl only logged for single posts: one failed file each (with nothing at all the usual
        # error classification below applies instead)
        for ident, msg in handler.post_failures:
            em.add_total(1)
            em.file("fail", ident, f"作品提取失败：{msg}")
        status |= 4
    last = handler.errors[-1] if handler.errors else ""
    local = next((e for e in handler.errors if LOCAL_ERROR_HINTS.search(e)), "")
    # v0.16: Instagram's redirects (the module docstring)
    page = (redirect["page"] or handler.redirect) if instagram else ""
    section = redirect["section"] or "主页"
    if report is not None:
        report.update(status=status, errors=list(handler.errors[-5:]), redirect=page, section=section if page else "",
                      private=handler.private, **stopped_by)
    check_instagram_refusal()
    if runaway is not None and runaway.reason:
        em.warn(runaway.reason)
        finish_listing(em, incremental_folder, complete=False, reason=runaway.reason)
        return status
    if page == "challenge":
        raise NeedVerifyError(IG_CHALLENGE_MSG)
    if page == "home":
        if not redirect["told"]:
            redirect["told"] = tell_reason(em, "soft_block", section)
        if nothing:
            raise SoftBlockError(IG_SOFT_BLOCK_MSG.format(where=section_where(section)))
    if visitor_jar is not None:
        # nothing at all but errors (not a login wall, not a missing account, not this machine's network):
        # the identity may be what was refused -> drop it; anything else -> keep it for the next task
        refused = (nothing and (bool(status) or bool(handler.errors)) and not local and not handler.login_problem
                   and not handler.not_found and not status & 16 and not (status & 8 and not status & 4))
        _settle_visitor(spec, em, extractors, used=bool(visitor_jar), rejected=refused)
    if nothing and local and not (status & 16 and not LOCAL_ERROR_HINTS.search(last)):
        # soak 2 N1a: a missing certifi bundle made X look like "need login" and TikTok like "rate limited"
        raise TransientError(f"本机或网络错误，不是平台限制：{local[:300]}")
    if nothing and (handler.login_problem or status & 16):
        raise NeedLogin("该内容需要登录（gallery-dl 提示需要 Cookie）。" + last)
    cut_depth = listing.depth.snapshot(em, incremental_folder) if listing is not None else None
    if nothing and handler.rate_limited:
        finish_gdl_listing_cut(em, incremental_folder, "gallery-dl: 429 " + last, depth=cut_depth, empty=True)
        raise RateLimitedError("请求过于频繁，平台暂时限制了访问（gallery-dl: 429）。" + last)
    if nothing and handler.not_found and not status & 4 and (status & 8 or NOTFOUND_HINTS.search(last)):
        raise PermanentError("内容不存在或已删除。" + last)
    if nothing and em.fail <= fail_before and not cut["date"]:
        if aborted or handler.list_failed:
            recorded = finish_gdl_listing_cut(em, incremental_folder,
                "列表中断：" + (aborted[0] if aborted else handler.list_failed), depth=cut_depth, empty=True)
            if recorded:
                raise TransientError("TikTok 列表获取中断，已列出的作品没有可下载文件；本次未完成")
        return status
    # (files that all failed, a date range without a single post, still get the folder's marker decided: a later run
    # that stops above the failed files would forget them; a listing that ended before the range is a platform cap)
    listed_all = stats is not None and stats.list_ok and not handler.list_failed
    why = aborted[0] if aborted else (handler.list_failed or ("列表翻页失败" if stats is not None and not listed_all
                                                               else ""))
    if rate_cut:
        finish_gdl_listing_cut(em, incremental_folder, "gallery-dl: 429 " + last,
                               depth=cut_depth, rate_limited=True)
    elif why and (incremental_folder is not None or getattr(spec, "kind", "") in ("profile", "collection")):
        if listing is not None:
            recorded = finish_gdl_listing_cut(em, incremental_folder, f"列表中断：{why}", depth=cut_depth,
                empty=nothing, message=f"列表获取中断（{why[:160]}）：已下载的文件保留，")
            if nothing and recorded:
                raise TransientError("TikTok 列表获取中断，已列出的作品没有可下载文件；本次未完成")
        else:
            if page == "home":
                em.warn(IG_SOFT_CUT.format(where=section_where(section)))
            else:
                em.warn(f"列表获取中断（{why[:160]}）：已下载的文件保留"
                        + ("，下次运行将完整扫描以补齐缺口" if incremental_folder is not None else ""))
            finish_listing(em, incremental_folder, complete=False, reason=f"列表中断：{why}")
    elif incremental_folder is not None:
        cap = short = ""
        # 「最多 N 条」 (post-range) / a date range (post-filter) that really cut the listing: gallery-dl looked at part
        # of it only, so the folder's marker stays (a streak stop cannot happen while the marker forces a full scan);
        # a limit the profile never reached, a date range that left nothing out, is a listing that ran to its end
        partial = cut["limit"] or cut["date"]
        if own_range and not partial:
            # the extractor itself stops at 最多 N 条 (TikTok's ``tiktok-range``): no post beyond the limit is ever
            # offered, so only a listing that ended short of N says it ran to its end
            partial = not (listed_all and stats.listed is not None and stats.listed < int(o.max_items))
        # 「列出 N / 共 M」 only for a TikTok listing that ran to its end: not stopped by the streak, at 最多 N 条 or at
        # an older post (an anonymous listing that ended below N or inside the date range is the platform's cap)
        natural = (listed_all and stats.listed is not None and not streak.stopped and not cut["limit"]
                   and not cut["stop"] and not (own_range and partial)
                   and not (listing is not None and listing.pages_cut))
        decided = natural and bool(stats.total)
        if decided and check_count(em, stats.listed, stats.total, "个作品", "TikTok "):
            if anonymous:
                cap = TT_CAP_MSG.format(n=stats.listed, m=stats.total)
                em.warn(cap)
            else:
                short = TT_SHORT_MSG.format(n=stats.listed, m=stats.total)
                em.warn(short)
        finish_listing(em, incremental_folder, complete=True, cap=cap, short=short,
                       keep_cap=anonymous and not decided, partial=partial)
    return status

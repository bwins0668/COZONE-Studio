"""New-platform engines on yt-dlp (v0.18, contract C4): :class:`YtdlSiteEngine`, a base class that is configured, not
programmed.  A platform added by a descriptor (``core.platforms``, kernel 'yt-dlp') gets an engine like::

    class NiconicoEngine(YtdlSiteEngine):
        name = "niconico"                               # the descriptor's key
        needs_ffmpeg = True                             # domand: AES-128 HLS, decrypted by FFmpeg only
        gap = (10.0, 20.0)                              # between two videos of a listing
        errors = ((r"only available in Japan", PermanentError, "这个视频只能在日本观看"), ...)

Rules (C4):

* 新平台引擎只配置、不打补丁: an engine sets what ``YtdlRunner`` takes (``extra_opts``, the output template, the
  hooks, always ``refuse_live=True, guard=True``) and never patches yt-dlp.
* ID 里的下划线换成「-」: a video id in a file name spells '_' as '-' (:func:`file_id`; ``%(og_id)s``), '_' separates
  the date, the id and the title (``<YYYYMMDD>_<id>_<title>.<ext>``, the Asia/Shanghai day as everywhere).
* Anonymous only: the task's cookies are dropped, nothing logs in, nothing probes.

What :meth:`YtdlSiteEngine.run` does:

* a link of a kind it does not download (``kinds``; 'unknown' always) or a page with a tab ends PERMANENT before any
  request; so does a platform that needs FFmpeg (``needs_ffmpeg``) without it: :data:`FFMPEG_MISSING`.  With FFmpeg,
  yt-dlp's downloaders are told where it is for the run (:func:`_tell_ffmpeg`), so its HLS downloader hands an AES-128
  stream to FFmpeg instead of decrypting it in pure Python.
* a single video: ``YtdlRunner.download``; the video's folder is decided once yt-dlp has its info and before its file
  name is made (:meth:`~YtdlSiteEngine.folder_of`: named after the uploader, found by the account id - recorded in
  ``.og_account`` through ``engines.accounts`` on a platform whose folders are 'account'), as ``paths['home']``.
* a profile / collection: listed flat (``extract_info(process=False)``: one page per request, only as far as it is
  walked) into the uploader's folder (a collection: its own folder inside the owner's, ``accounts.list_folder``).
  :class:`SiteLedger` (``yt_listing.Ledger`` for this platform's ids) says which videos are there - a media file named
  with the id, a deletion from the library, ``.og_done.txt`` - and those cost no request; a profile stops after
  「只补新内容」's streak of them, a collection is walked to its end.  A random wait of ``gap`` seconds (never less than
  the task's request interval) comes between two requested videos.  An entry listed live / upcoming is skipped
  (:data:`LIVE_TEXT`); an id listed a third time stops the listing (:data:`LOOP_TEXT`); without 「最多 N 条」 the
  listing stops at :data:`LIST_CAP` entries (:data:`LIST_CAP_TEXT`, the task incomplete).
* errors: ``errors`` (``(regex, error class, text)``, the first hit wins), then a rate limit -> RATE_LIMITED, not found
  -> PERMANENT, a login wall -> PERMANENT, anything else -> TRANSIENT.  A rate limit inside a listing stops it: what was
  saved stays (the platform cools down, the folder keeps its marker).
* dry-run: yt-dlp only simulates (no file, no folder); the shared runner reports each planned file after filtering
  and format selection from its ``after_video`` postprocessor.
* 「保存文案」: one .txt per video (title, description, tags, uploader, date, link).

Overridable: :meth:`~YtdlSiteEngine.normalize`, :meth:`~YtdlSiteEngine.opts` (more YoutubeDL parameters),
:meth:`~YtdlSiteEngine.folder_of`, :meth:`~YtdlSiteEngine.list_folder`, :meth:`~YtdlSiteEngine.entry_url`,
:meth:`~YtdlSiteEngine.caption`, :meth:`~YtdlSiteEngine.error_for`.  The texts may name the platform as ``{label}``.
Tests only: ``_sleep`` (the waits between videos).
"""
from __future__ import annotations

import os
import random
import re
import time
from itertools import chain
from dataclasses import replace
from pathlib import Path
from typing import Optional

from ..core import platforms as _registry
from ..core.errors import (DiskFullError, EngineError, LocalError, NetworkDownError, PermanentError, RateLimitedError,
                           TransientError, local_kind)
from ..core.events import Emitter
from ..core.models import LinkKind, TaskSpec
from ..core.media_options import audio_output_template, is_temporary_media, kind_enabled, ytdl_filter, ytdl_options
from ..core.router import classify
from . import yt_listing as YL
from .accounts import list_folder as _list_folder
from .base import Engine, is_dry_run, safe_name, user_dir, write_caption
from .common import finish_listing, full_scan_note, limit_text, plan_scan, run_range
from .ytdl_runner import LOGIN_RE, YtdlRunner

OUTTMPL = "%(og_date,upload_date)s_%(og_id,id)s_%(title).60B.%(ext)s"
TEMP_DIR = ".ogtmp"                 # yt-dlp's unfinished files stay out of the media folder
LIST_CAP = 2000                     # entries of a listing without 「最多 N 条」
LOOP_AT = 3                         # the same id listed this often: the listing goes round in circles
MAX_HOPS = 4                        # url results followed while opening a listing
OTHER = "其他"                      # a folder for videos without an uploader (subscriptions.FALLBACK_AUTHORS)
FFMPEG_MISSING = "缺少 FFmpeg，无法下载 {label} 的加密视频"
LIVE_TEXT = "正在直播：直播结束、有回放后再下载"
LIST_CAP_TEXT = "列表超过 2,000 条，只下载了最新的 2,000 条"
LOOP_TEXT = "已停止：这个网站的列表在原地打转（{id} 第 {n} 次出现）"
TEXTS = {
    "not_found": "{label}：内容不存在或已删除",
    "login": "此 {label} 视频需要登录，仅支持匿名下载公开视频",
    "rate": "{label} 请求过于频繁，暂时限制了访问",
    "challenge": "{label} 要求人机验证，拦截了这次请求：按限流处理，稍后再试",
    "nothing": "{label}：没有找到可下载的视频",
    "unknown_page": "暂不支持下载 {label} 的这个页面，未下载任何内容（请粘贴单个视频、主页或合集的链接）",
    "failed": "{label} 下载失败：未获取到任何文件（{why}）",
}
RATE_RE = re.compile(r"(?<![\w/])429(?![\w/])|Too Many Requests|rate.?limit", re.I)
GONE_RE = re.compile(r"HTTP Error 40[14]\b|HTTP Error 410\b|not found|does not exist|has been (?:removed|deleted)|"
                     r"no longer available|Video unavailable|is unavailable", re.I)
_TOKEN = re.compile(r"[0-9A-Za-z-]{1,64}")
_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
_sleep = time.sleep                 # (tests replace it)


def file_id(video_id) -> str:
    """A video id as file names spell it ('_' -> '-')."""
    return str(video_id or "").replace("_", "-")


class SiteLedger(YL.Ledger):
    """``yt_listing.Ledger`` for a new platform: any id of up to 64 letters, digits, '-' and '_' (YouTube's has 11),
    found in the folder by :func:`file_id`.  Same files (``.og_done.txt`` / ``.og_ytskip.txt``), same rules."""

    @staticmethod
    def _kind(name: str) -> str:
        # Generic extractors may leave format-suffixed DASH halves in the root.
        # YouTube's separate ledger uses its reserved .ogstream/.ogtmp paths.
        return "" if is_temporary_media(name) else YL.Ledger._kind(name)

    def __init__(self, folder: Optional[Path], dry_run: bool = False, conds: Optional[dict] = None,
                 now: Optional[float] = None, *, media_options=None):
        super().__init__(None, dry_run, conds, now)
        self.folder = Path(folder) if folder is not None else None
        self.media_options = media_options
        if self.folder is None:
            return
        for path, into in ((self.folder / YL.DONE_FILE, self.done), (self.folder / YL.SKIP_FILE, self.skips)):
            try:
                text = path.read_text("utf-8-sig", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                k, _, v = line.strip().partition(" ")
                if not _ID.fullmatch(k):
                    continue
                if into is self.done:
                    into[k] = int(v) if v.strip().isdigit() else 1
                    continue
                why, _, rest = v.strip().partition(" ")
                if why in YL.COND_WHYS or why in YL.DATED_WHYS or (why in YL.SKIP_WHYS and not rest.strip()):
                    self.skips[k], self.extra[k] = why, " ".join(rest.split())
                else:
                    self.skips[k], self.extra[k] = "gone", ""

    @staticmethod
    def token_of(name: str) -> str:
        """The id token of an engine-made name ``<YYYYMMDD>_<file_id>_<title>.<ext>`` ('' for other names)."""
        parts = Path(name).stem.split("_", 2)
        if len(parts) >= 2 and len(parts[0]) == 8 and parts[0].isdigit() and _TOKEN.fullmatch(parts[1]):
            return parts[1]
        return ""

    def _of(self, idx: dict, vid: str, kind: str) -> list[Path]:
        if self.folder is None:
            return []
        return [self.folder / n for n in idx.get(file_id(vid), ()) if self._kind(n) == kind]


class _Walk:
    """How one listing walk ended."""

    def __init__(self):
        self.listed = 0
        self.partial = False            # 「最多 N 条」 cut it
        self.capped = False             # LIST_CAP cut it
        self.cut = ""                   # it stopped short: why
        self.rate: Optional[EngineError] = None


def _tell_ffmpeg(path) -> Optional[tuple]:
    """Let yt-dlp's downloaders see FFmpeg for this run: whether its HLS downloader hands an AES-128 stream to FFmpeg
    is decided by FFmpeg on PATH only (``FFmpegFD.available()`` ignores ``ffmpeg_location`` outside yt-dlp's command
    line, which says it through ``FFmpegPostProcessor._ffmpeg_location``); without it the stream is decrypted in pure
    Python (about 0.08 MiB/s).  Returns (variable, token) to reset, None when there is nothing to tell."""
    if not (path and os.path.exists(path)):
        return None
    try:
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

        var = FFmpegPostProcessor._ffmpeg_location
        return var, var.set(str(path))
    except Exception:  # noqa: BLE001 - a yt-dlp without it: its own decision stands
        return None


def _entries(info: dict, depth: int = 0):
    """The flat entries of a listing; a listing of listings (a channel's tabs) gives its tabs' entries.  A page that
    cannot be fetched raises here (the walk judges it)."""
    for e in info.get("entries") or ():
        if isinstance(e, dict) and e.get("_type") == "playlist" and depth < 2:
            yield from _entries(e, depth + 1)
        elif isinstance(e, dict):
            yield e


class YtdlSiteEngine(Engine):
    """The yt-dlp engine of a new platform (module docstring); a subclass sets the class attributes below."""

    name = ""                           # the platform key (descriptor, task platform, top folder)
    outtmpl = OUTTMPL                   # the file name inside the folder (the folder is yt-dlp's paths['home'])
    gap = (10.0, 20.0)                  # seconds between two requested videos of a listing (random in the range)
    needs_ffmpeg = False                # its videos are AES-128 HLS: nothing is requested without FFmpeg
    errors: tuple = ()                  # ((regex, error class, Chinese text), ...): the first hit wins
    kinds = (LinkKind.SINGLE.value, LinkKind.PROFILE.value, LinkKind.COLLECTION.value)
    streak_kinds = (LinkKind.PROFILE.value,)       # newest-first listings: 「只补新内容」's streak stops them
    name_fields = ("uploader", "channel", "uploader_id")      # the uploader's name (the folder)
    id_fields = ("uploader_id", "channel_id")                 # the uploader's account id (.og_account)
    texts = TEXTS

    # ------------------------------------------------------------ configuration hooks
    @property
    def label(self) -> str:
        return _registry.label(self.name)

    def text(self, key: str, **values) -> str:
        """``texts[key]`` (the base text when the engine has none) with ``{label}`` and ``values`` filled in."""
        s = str(self.texts.get(key) or TEXTS[key]).replace("{label}", self.label)
        for k, v in {"why": "原因不明", **values}.items():
            s = s.replace("{" + k + "}", str(v))
        return s

    def normalize(self, route) -> str:
        """The link yt-dlp is given (default: the route's)."""
        return route.url

    def opts(self, spec: TaskSpec) -> dict:
        """More YoutubeDL parameters for this task (``extractor_args`` …)."""
        return {}

    def folder_of(self, info: dict) -> Path:
        """The uploader's folder ``<out>/<key>/<name>`` (``base.user_dir``): named after the first of ``name_fields``,
        found by the first of ``id_fields`` that fits the descriptor's ``account_id`` (recorded in ``.og_account`` on
        a platform whose folders are 'account')."""
        name = next((str(info[k]) for k in self.name_fields if info.get(k)), "") or OTHER
        uid = next((str(info[k]) for k in self.id_fields if info.get(k) and self._account_ok(str(info[k]))), "")
        folder = user_dir(self.spec, name, account=uid)
        return folder if folder is not None else Path(self.spec.out_dir) / self.name / safe_name(name, 60)

    def list_folder(self, info: dict, route) -> Path:
        """A collection's folder: its own (by title, found by the list id) inside its owner's folder."""
        owner = self.folder_of(info)
        return _list_folder(self.spec, owner, str(info.get("title") or route.ident), list_id=route.ident, limit=60) \
            or owner

    def entry_url(self, entry: dict) -> str:
        """The link of one flat listing entry ('' = skipped)."""
        return str(entry.get("url") or entry.get("webpage_url") or "")

    def caption(self, info: dict) -> None:
        """The runner's caption hook: ``<media stem>.txt`` next to the video."""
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
        write_caption(p.parent, p.stem, platform=self.name,
                      author=next((str(info[k]) for k in self.name_fields if info.get(k)), ""),
                      date=str(info.get("og_date") or info.get("upload_date") or ""),
                      url=str(info.get("webpage_url") or ""), title=str(info.get("title") or ""),
                      text=str(info.get("description") or ""), extra=extra)

    def error_for(self, text: str) -> EngineError:
        """The error a yt-dlp error line means: ``errors`` first, then the generic rules (module docstring)."""
        s = str(text or "")
        for pat, cls, msg in self.errors:
            if re.search(pat, s, re.I) if isinstance(pat, str) else pat.search(s):
                return cls(msg)
        what = local_kind(s)
        if what:
            return (DiskFullError if what == "disk" else NetworkDownError)(s[:300])
        if RATE_RE.search(s):
            return RateLimitedError(self.text("rate"))
        if GONE_RE.search(s):
            return PermanentError(self.text("not_found"))
        if LOGIN_RE.search(s):
            return PermanentError(self.text("login"))
        return TransientError(self.text("failed", why=s[:200] or "下载失败"))

    # ------------------------------------------------------------ the run
    def run(self, spec: TaskSpec, em: Emitter) -> None:
        route = classify(spec.url)
        if route.tab:
            from ..core.worker import tab_error

            raise tab_error(route)
        if route.platform.value != self.name or route.kind.value not in self.kinds:
            raise PermanentError(self.text("unknown_page"))
        if self.needs_ffmpeg and not (spec.ffmpeg and os.path.exists(spec.ffmpeg)):
            raise PermanentError(FFMPEG_MISSING.replace("{label}", self.label))
        spec.cookies = {}                               # anonymous: no cookies, no login
        self.spec, self.em, self.o = spec, em, spec.options
        if not (kind_enabled(self.o, 'video') or kind_enabled(self.o, 'audio')):
            em.warn(f"未选择音频或视频，{self.label} 没有可下载的内容")
            return
        self.dry = is_dry_run(spec)
        self._fixed = False                             # a listing's folder is set once, a single video's per video
        self._ids: list[str] = []
        self._folders: list[Path] = []
        url = self.normalize(route)
        listing = route.kind.value != LinkKind.SINGLE.value
        self.yr = self._runner(listing)
        told = _tell_ffmpeg(spec.ffmpeg)
        try:
            if listing:
                self._listing(url, route)
            else:
                self._single(url)
        finally:
            if told is not None:
                told[0].reset(told[1])
            self.yr.close()
            for f in self._folders:                     # (an empty temp folder is ours: no clutter left behind)
                try:
                    os.rmdir(f / TEMP_DIR)
                except OSError:
                    pass

    def _runner(self, listing: bool) -> YtdlRunner:
        home = Path(self.spec.out_dir) / self.name
        extra = {"paths": {"home": str(home), "temp": str(home / TEMP_DIR)}, "noplaylist": True}
        extra.update(self.opts(self.spec) or {})
        extra.update(ytdl_options(self.o))
        if self.dry:
            extra["simulate"] = True    # (with skip_download alone yt-dlp still makes the file's folder)
        template = audio_output_template(self.o, self.outtmpl)
        yr = YtdlRunner(self.spec, self.em, template, extra_opts=extra, info_hook=self._info_hook,
                        caption_hook=self.caption if self.o.captions else None, date_filter=listing,
                        refuse_live=True, guard=True)
        prior = yr.ydl.params.get('match_filter')
        media = ytdl_filter(self.o)

        def match_filter(info, *, incomplete=False):
            why = prior(info, incomplete=incomplete) if prior is not None else None
            return why or media(info, incomplete=incomplete)

        yr.ydl.params['match_filter'] = match_filter
        return yr

    def _info_hook(self, info: dict) -> None:
        info["og_id"] = file_id(info.get("id") or "")
        if not info.get("og_date"):
            info["og_date"] = YtdlRunner.og_day(info)
        if info.get("id"):
            self._ids.append(str(info["id"]))
        if not self._fixed:
            self._set_folder(self.folder_of(info))      # (before yt-dlp makes the file name)

    def _set_folder(self, folder: Path) -> None:
        folder = Path(folder)
        if folder not in self._folders:
            self._folders.append(folder)
        self.yr.ydl.params["paths"] = {"home": str(folder), "temp": str(folder / TEMP_DIR)}

    def _account_ok(self, uid: str) -> bool:
        pat = getattr(_registry.info(self.name), "account_id", "") if _registry.is_known(self.name) else ""
        try:
            return bool(re.fullmatch(pat, uid)) if pat else True
        except re.error:
            return False

    def _counts(self) -> tuple[int, int]:
        """(files saved or there, videos skipped by the size cap) so far."""
        yr = self.yr
        return yr.ok + yr.skip, yr.capped

    def _ledger_options(self):
        # The normal format policy requests video first while it is enabled.
        # A prior audio-only result cannot complete that later request merely
        # because the permissive audio checkbox is also left enabled.
        return replace(self.o, audios=False) if kind_enabled(self.o, 'video') else self.o

    # ------------------------------------------------------------ one video
    def _single(self, url: str) -> None:
        yr, em = self.yr, self.em
        (got0, cap0), n_err = self._counts(), len(yr.errors)
        yr.download(url)
        got, capped = self._counts()
        if got > got0:
            if self._ids and self._folders:
                ledger = SiteLedger(self._folders[-1], self.dry, media_options=self._ledger_options())
                ledger.add(self._ids[-1], got - got0)
            return
        if capped > cap0:
            return                                      # (over the size cap: the runner reported the skip)
        errs = yr.errors[n_err:]
        last = yr.last_error or (errs[-1] if errs else "")
        if last:
            raise self.error_for(last)
        em.warn(self.text("nothing"))

    # ------------------------------------------------------------ profiles and collections
    def _open(self, url: str) -> Optional[dict]:
        """The listing (``process=False``), following url results; None when the link is one video after all."""
        yr = self.yr
        for _hop in range(MAX_HOPS):
            n = len(yr.errors)
            try:
                info = yr.ydl.extract_info(url, download=False, process=False)
            except Exception as e:  # noqa: BLE001 - yt-dlp reports most errors itself
                yr.errors.append(f"{type(e).__name__}: {e}")
                info = None
            if not info:
                raise self.error_for((yr.errors[n:] or ["获取列表失败"])[-1])
            typ = info.get("_type") or "video"
            if typ in ("url", "url_transparent") and info.get("url"):
                url = info["url"]
                continue
            if typ == "playlist":
                account_pattern = (getattr(_registry.info(self.name), "account_id", "")
                                   if _registry.is_known(self.name) else "")
                uid = str(info.get("id") or "")
                if account_pattern and re.fullmatch(account_pattern, uid) and not any(
                        info.get(k) for k in self.name_fields):
                    known = user_dir(self.spec, OTHER, account=uid, create=False)
                    if known is not None:
                        info[self.name_fields[0]], info[self.id_fields[0]] = known.name, uid
                if not any(info.get(k) for k in self.name_fields):
                    entries = iter(info.get("entries") or ())
                    first = next(entries, None)
                    info["entries"] = chain([first], entries) if first is not None else ()
                    if isinstance(first, dict):
                        link = self.entry_url(first)
                        if link:
                            owner = yr.ydl.extract_info(link, download=False, process=False)
                            if isinstance(owner, dict) and owner.get("_type", "video") == "video":
                                yr.prepared[link] = owner
                                for key in (*self.name_fields, *self.id_fields):
                                    if owner.get(key):
                                        info[key] = owner[key]
                return info
            return None
        raise TransientError(self.text("failed", why="列表跳转次数太多"))

    def _listing(self, url: str, route) -> None:
        em, o = self.em, self.o
        info = self._open(url)
        if info is None:
            self._single(url)                           # (the link named one video)
            return
        collection = route.kind.value == LinkKind.COLLECTION.value
        folder = self.list_folder(info, route) if collection else self.folder_of(info)
        self._fixed = True
        self._set_folder(folder)
        ledger = SiteLedger(folder, self.dry, media_options=self._ledger_options())
        spec = self.spec
        if route.kind.value not in self.streak_kinds or route.section == "clips":
            spec = replace(spec, options=replace(o, stop_on_existing=0))   # (walked to its end every run)
        plan = plan_scan(spec, em, folder)
        if plan.forced:
            em.warn(full_scan_note(folder, limit_text(o), run_range(o)))
        title = info.get("title") or route.ident
        em.log(f"{self.label} {'合集' if collection else '主页'}：{title} → {folder}")
        w = self._walk(info, ledger, plan.limit)
        dated = bool(o.date_from or o.date_to)
        if w.rate is not None:
            saved = int(getattr(em, "ok", 0) or 0)
            if not saved:
                raise w.rate                            # (the worker marks the listing cut)
            cool = getattr(em, "rate_cut", None)        # the platform cools down at once (test doubles: skipped)
            if callable(cool):
                cool(str(w.rate))
            em.warn(f"{w.rate}：已下载的 {saved} 个视频保留，下次运行接着补")
            finish_listing(em, folder, complete=False, reason=f"rate_limited: {w.rate}")
            return
        if w.cut:
            em.warn(w.cut)
            finish_listing(em, folder, complete=False, reason=w.cut)
            return
        if not (em.ok + em.skip + em.fail):
            em.warn(self.text("nothing"))
        if w.capped:
            em.warn(LIST_CAP_TEXT)
        finish_listing(em, folder, complete=True, cap=LIST_CAP_TEXT if w.capped else "", keep_cap=w.capped,
                       partial=w.partial or dated)

    def _walk(self, info: dict, ledger: SiteLedger, stop_after: int) -> _Walk:
        em, o, yr = self.em, self.o, self.yr
        w = _Walk()
        seen: dict[str, int] = {}
        streak = requested = 0
        it = _entries(info)
        while True:
            try:
                e = next(it)
            except StopIteration:
                break
            except Exception as exc:  # noqa: BLE001 - the next page could not be listed
                err = self.error_for(f"{type(exc).__name__}: {exc}")
                if isinstance(err, LocalError):
                    raise err from exc
                if isinstance(err, RateLimitedError):
                    w.rate = err
                else:
                    w.cut = f"列表获取中断（约第 {w.listed} 个：{str(exc)[:120]}）：已下载的保留，下次运行接着补"
                break
            link = self.entry_url(e)
            vid = str(e.get("id") or "")
            key = vid or link
            if not key:
                continue
            n = seen[key] = seen.get(key, 0) + 1
            if n >= LOOP_AT:
                w.cut = LOOP_TEXT.format(id=key, n=n)
                break
            if n > 1:
                continue
            if o.max_items and w.listed >= o.max_items:
                w.partial = True
                break
            if not o.max_items and w.listed >= LIST_CAP:
                w.capped = True
                break
            w.listed += 1
            known = ledger.known(vid) if vid else []
            why = ledger.skipped(vid) if (vid and not known) else ""
            if known or why:
                for p in known:
                    em.add_total(1)
                    em.file("skip", str(p), "已下载过")
                if known and vid not in ledger.done:
                    ledger.add(vid, len(known))
                streak += 1
                if stop_after and streak >= stop_after:
                    em.log(f"增量更新：连续 {streak} 个都已下载过，停止获取更早的"
                           "（想完整检查可取消勾选「只补新内容」）")
                    break
                continue
            streak = 0
            if e.get("live_status") in ("is_live", "is_upcoming") or e.get("is_live") is True:
                em.log(f"{LIVE_TEXT}：{e.get('title') or key}")
                yr._skip_live(e)
                continue
            if not link:
                continue
            if requested:
                self._pace()
            requested += 1
            (got0, cap0), n_err = self._counts(), len(yr.errors)
            yr.download(link)
            got, capped = self._counts()
            if got > got0:
                if vid:
                    ledger.add(vid, got - got0)
                continue
            if capped > cap0:
                continue
            errs = yr.errors[n_err:]
            if errs and isinstance(self.error_for(errs[-1]), RateLimitedError):
                w.rate = self.error_for(errs[-1])
                break                                   # (any other failure is the video's own: the runner said so)
        return w

    def _pace(self) -> None:
        """The wait before the next requested video of a listing (``gap``, never less than the request interval)."""
        lo, hi = self.gap
        wait = max(random.uniform(float(lo), float(hi)), float(self.o.sleep or 0))
        if wait >= 0.5:
            self.em.log(f"等待 {wait:.0f} 秒后获取下一个视频")
        if wait > 0:
            _sleep(wait)

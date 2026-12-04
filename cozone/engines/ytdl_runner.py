"""Run yt-dlp in-process and translate its activity into COZONE events.

    from .ytdl_runner import YtdlRunner
    with YtdlRunner(spec, em, outtmpl=str(folder / "%(upload_date)s_%(id)s_%(title).60B.%(ext)s")) as yr:
        yr.download(url)            # one video, a multi-part video or a whole playlist
        yr.ok, yr.fail, yr.login_problem, yr.last_error

Accounting (one event per *final* media file):
  * ``em.add_total(1)`` when yt-dlp starts processing a video (pre_process stage)
  * ``em.file("ok"|"skip", final_path)`` after merging/moving (after_move stage),
    "skip" when the final file already existed
  * ``em.file("fail", ...)`` for every announced video that never finished and for
    URLs that failed before any video was found
  * ``em.bytes`` from progress hooks
Each video id is reported at most once per runner, so retries don't double count.

Dry-run (``spec.options.dry_run``): yt-dlp runs with ``skip_download`` and ``simulate`` - extraction, format
selection and the date filter are unchanged, the after_video stage reports every planned
final path as ``em.file("ok", path, "dry-run", dry_run=True)`` and no caption hook runs.

Caps (v0.8): ``options.max_height`` turns the ``res`` entry of ``format_sort`` into ``res:N`` (yt-dlp:
the largest resolution <= N, else the smallest one; ``res`` = the short side, like COZONE's own
``base.quality_of``) and logs once per task when that changed the choice (``note_quality``).
``options.max_file_mb``: a video whose selected formats' exact ``filesize`` (an estimate from the
bitrate does not count) adds up to more than the cap is rejected by the match filter and reported as
``em.file("skip", path, "超过大小上限 N MB")`` (counted in ``capped``, not in ``ok`` / ``skip``); for
yt-dlp's own downloads ``max_filesize`` checks the Content-Length as well (an aborted file is reported
the same way, never as a failure).

Deleted works (v0.11, ``.og_deleted.txt``): yt-dlp itself only looks for the final file on disk.  The match
filter (always installed) asks ``base.skip_deleted`` for the final path once the formats are chosen, so a video
the user deleted from the library is reported as ``skip`` 「已存在」 like a file that is there and not downloaded.

This machine's problems (v0.12): an error of yt-dlp / ffmpeg that says the disk is full ("No space left on device",
``[Errno 28]``, ``[WinError 112]``) or the network is down (a name that does not resolve) is not retried: the
videos left are ``local`` failures and ``download`` raises ``DiskFullError`` / ``NetworkDownError`` (also at once when
the task was stopped that way before), never an engine's 「地区限制」 / 「风控」 guess.  So does a failed attempt
while the download drive is gone (``base.root_available``): a ``LocalError`` ``root``, the task waits for the drive.

v0.14 (YouTube only, opt-in): ``warning_hook(msg)`` sees every yt-dlp warning before it is filtered or logged (the
YouTube engine reads each video's JS-challenge solve failures from it).  Without it - every other engine - nothing
changes.
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from ..core.errors import LOCAL_LABELS, DiskFullError, LocalError, NetworkDownError, local_kind
from ..core.events import Emitter
from ..core.models import TaskSpec
from . import base as _base
from .base import (cap_message, date_check, existing_reason, file_exists, height_cap, note_quality, quality_of,
                   report_existing_skip, size_cap, skip_deleted)
from .common import day_str, finish_listing

LIVE_TEXT = "正在直播：直播结束、有回放后再下载"
LIST_CAP = 2000
LIST_CAP_TEXT = "列表超过 2,000 条，只下载了最新的 2,000 条"

LOGIN_RE = re.compile(
    r"(login|log in|logged|cookies|premium member|大会员|会员|需要登录|"
    r"members only|private|HTTP Error 401|sign in)", re.I)
# v0.44: the bare risk-control codes need word boundaries -- "412" inside a video id / timestamp
# ("BV1412x", "14120") or "-352" inside a longer number ("x-3520") is not a transient failure.
TRANSIENT_RE = re.compile(
    r"(\b412\b|(?<!\d)-352\b|\b352\)|(?<!\d)-401\b|Precondition Failed|blocked by server|风控|timed out|"
    r"Connection (?:reset|aborted)|Remote end closed|IncompleteRead|HTTP Error 5\d\d|"
    r"Read timed out|temporarily|try later)", re.I)
NOISE_RE = re.compile(r"(impersonat|Falling back on generic|--cookies-from-browser or --cookies)", re.I)


def literal_output_path(path: str | Path) -> str:
    """A literal Windows path for yt-dlp's later ``expand_path`` call.

    ``paths`` is expanded after metadata substitution, unlike an absolute output
    template. Escape the Windows expander's percent/dollar syntax so an author's
    name or the chosen root cannot become an environment-variable reference.
    """
    text = str(path)
    if os.name != "nt":
        return text
    # ntpath.expandvars copies single-quoted spans literally, including a final
    # unmatched quote. Only its unquoted spans need percent/dollar escaping.
    parts = text.split("'")
    for index in range(0, len(parts), 2):
        parts[index] = parts[index].replace("%", "%%").replace("$", "$$")
    return "'".join(parts)


class _Logger:
    def __init__(self, runner: "YtdlRunner"):
        self.r = runner

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            return
        if "larger than max-filesize" in msg:  # yt-dlp's HttpFD refused a file over options.max_file_mb
            self.r.size_aborts += 1
            self.r.em.log(msg.strip(), "debug")
            return
        if "premium member" in msg:     # Bilibili reports missing VIP formats via to_screen
            self.warning(msg)
            return
        # to_screen() output arrives here as well; keep only a few useful lines
        if msg.startswith(("[Merger]", "[info] Downloading")) and "format" not in msg:
            self.r.em.log(msg, "debug")

    info = debug

    def warning(self, msg: str) -> None:
        hook = self.r.warning_hook
        if hook is not None:
            try:
                hook(str(msg))
            except Exception:  # noqa: BLE001 - a hook must never break yt-dlp's logging
                pass
        if "premium member" in msg:
            # e.g. "Format(s) 4K 超高清, 1080P 60帧 are missing; you have to become a premium member"
            if not self.r.quality_note:
                m = re.search(r"Format\(s\) (.+?) are missing", msg)
                self.r.quality_note = msg
                self.r.em.log(f"清晰度 {m.group(1) if m else ''} 需要大会员账号，已下载当前可用的最高清晰度"
                              "（提供大会员 Cookie 可解锁）")
            return
        if NOISE_RE.search(msg):
            return
        self.r.em.warn(f"[yt-dlp] {msg}")

    def error(self, msg: str) -> None:
        msg = re.sub(r"^ERROR:\s*", "", str(msg)).strip()
        self.r.errors.append(msg)
        if LOGIN_RE.search(msg):
            self.r.login_problem = True
        self.r.em.log(f"[yt-dlp] {msg}", "error")


def _key(info: dict) -> str:
    return str(info.get("id") or info.get("display_id") or info.get("webpage_url") or "")


class YtdlRunner:
    def __init__(self, spec: TaskSpec, em: Emitter, outtmpl: str,
                 extra_opts: Optional[dict] = None, playlistend: Optional[int] = None,
                 info_hook: Optional[Callable[[dict], None]] = None,
                 caption_hook: Optional[Callable[[dict], None]] = None,
                 date_filter: bool = False, warning_hook: Optional[Callable[[str], None]] = None, *,
                 refuse_live: bool = False, guard: bool = False):
        """``info_hook(info)`` runs for every video before format selection and may
        modify ``info['formats']`` in place (e.g. to switch CDN hosts).

        ``caption_hook(info)`` runs once per finished video (after_move stage, for
        downloaded and already-existing files alike); ``info['filepath']`` is the
        final media path, so the hook can write ``<stem>.txt`` next to it.

        ``date_filter=True`` applies ``spec.options.date_from/date_to`` through a yt-dlp
        ``match_filter`` on the **Asia/Shanghai** day of ``timestamp`` (videos outside the
        range are neither downloaded nor counted) - meant for playlist-like URLs, not for a
        single video the user asked for explicitly.

        Every video gets ``info["og_date"]`` = Asia/Shanghai "YYYYMMDD" of its ``timestamp``
        (``upload_date`` is overwritten with the same value) before the output template is
        evaluated, so ``%(og_date)s`` / ``%(upload_date)s`` in ``outtmpl`` match the day the
        engines use for covers, captions and the date filter.

        ``warning_hook(msg)`` (v0.14, the YouTube engine): every yt-dlp warning, before it is filtered or logged.

        v0.18 (contract C4; the new platforms and 「其他网站」 - YouTube and B站 keep both off, and with them off the
        runner is as before):
        ``refuse_live``: an entry whose ``live_status`` is ``is_live`` / ``is_upcoming``, or whose ``is_live`` is true,
        is skipped - not failed, a listing goes on - with 「正在直播：直播结束、有回放后再下载」; ``wait_for_video`` is
        never set.  ``guard``: the same video id the 3rd time stops the run; without 「最多 N 条」 ``playlistend`` is
        2,000, and a listing that reaches it ends incomplete with 「列表超过 2,000 条，只下载了最新的 2,000 条」.
        Both guards are implemented per runner; callers that leave them off keep their normal download policy.
        """
        import yt_dlp
        from yt_dlp.postprocessor.common import PostProcessor

        self.spec, self.em = spec, em
        self.refuse_live, self.guard = bool(refuse_live), bool(guard)
        self.info_hook = info_hook
        self.caption_hook = caption_hook
        self.warning_hook = warning_hook
        self.date_filter = bool(date_filter and (spec.options.date_from or spec.options.date_to))
        self.date_skipped = 0
        self.errors: list[str] = []
        self.login_problem = False
        self.quality_note = ""
        self.last_error = ""
        self.ok = self.skip = self.fail = 0
        self.capped = 0                        # videos skipped by options.max_file_mb
        self.size_aborts = 0                   # yt-dlp downloads aborted by max_filesize
        self.max_height = height_cap(spec)
        self.max_bytes = size_cap(spec)
        self._announced: dict[str, str] = {}   # id -> title / url
        self._finished: set[str] = set()
        self._real: set[str] = set()
        self._guard_seen: dict[str, int] = {}
        self._guard_count = 0
        self.incomplete_reason = ""
        self._guard_stopped = False
        self.prepared: dict[str, dict] = {}    # metadata already read to identify an otherwise unnamed uploader
        self._default_cap = bool(guard and not (playlistend or spec.options.max_items
                                               or (extra_opts or {}).get("playlistend")))

        o = spec.options
        # dry-run (probe): yt-dlp extracts and selects formats as usual, while simulate keeps it from writing;
        # after_video still runs, so every planned
        # final path is reported as ``ok`` + "dry-run" (``skip`` when it exists), no caption hook
        self.dry_run = bool(getattr(o, "dry_run", False))
        opts = {
            "outtmpl": {"default": outtmpl},
            "quiet": True,
            "no_warnings": False,
            "noprogress": True,
            "logger": _Logger(self),
            "progress_hooks": [self._progress],
            "windowsfilenames": True,
            "trim_file_name": 120,
            "ignoreerrors": True,
            "overwrites": False,
            "continuedl": True,
            # one layer of retries per level: engines / the scheduler do the rest
            "retries": 2,
            "fragment_retries": 2,
            "extractor_retries": 1,
            "socket_timeout": o.timeout or 30,
            "concurrent_fragment_downloads": max(1, o.file_workers or 4),
            "merge_output_format": "mp4",
            "noplaylist": False,
            "writethumbnail": False,
            "color": {"stdout": "no_color", "stderr": "no_color"},
        }
        if playlistend:
            opts["playlistend"] = playlistend
        elif guard:
            opts["playlistend"] = int(o.max_items or LIST_CAP)
        if self.dry_run:
            opts["skip_download"] = True
            opts["simulate"] = True             # no output directory or temporary file during a probe
        opts["match_filter"] = self._match_filter        # date range, caps, deleted works
        if o.sleep:
            opts["sleep_interval_requests"] = o.sleep
        if int(getattr(o, "speed_limit_kb", 0) or 0) > 0:
            opts["ratelimit"] = float(int(o.speed_limit_kb) * 1024)              # bytes/s
        if spec.proxy:
            opts["proxy"] = spec.proxy
        if spec.ffmpeg:
            opts["ffmpeg_location"] = spec.ffmpeg
        c = spec.cookies or {}
        if c.get("file") and os.path.exists(c["file"]):
            opts["cookiefile"] = c["file"]
        elif c.get("browser"):
            opts["cookiesfrombrowser"] = (c["browser"],)
        if extra_opts:
            opts.update(extra_opts)
        if self.max_bytes:
            opts["max_filesize"] = self.max_bytes          # yt-dlp's own downloader: Content-Length check
        if self.max_height:
            # "res:N" = the largest resolution not above N, else the smallest available one
            sort = [x for x in (opts.get("format_sort") or ["res"]) if not str(x).split(":")[0].lstrip("+") == "res"]
            opts["format_sort"] = [f"res:{self.max_height}"] + sort
        # debug knob for testing with small files, e.g. OG_YTDL_FORMAT=worst.
        # v0.44: never in a frozen build -- an environment variable must not override the shipped app's format policy.
        if os.environ.get("OG_YTDL_FORMAT") and not getattr(sys, "frozen", False):
            opts["format"] = os.environ["OG_YTDL_FORMAT"]
            opts.pop("format_sort", None)

        runner = self

        class _Announce(PostProcessor):
            def run(self, info):
                runner._guard_entry(info)
                runner._announce(info)
                runner._prepare_output_path()
                if runner.info_hook:
                    try:
                        runner.info_hook(info)
                    except Exception as e:  # noqa: BLE001
                        runner.em.log(f"info_hook: {type(e).__name__}: {e}", "debug")
                runner._prepare_output_path()
                return [], info

        class _Finish(PostProcessor):
            def run(self, info):
                if runner._finish(info) and runner.caption_hook and not runner.dry_run:
                    try:
                        runner.caption_hook(info)
                    except Exception as e:  # noqa: BLE001
                        runner.em.log(f"caption_hook: {type(e).__name__}: {e}", "debug")
                return [], info

        self.ydl = yt_dlp.YoutubeDL(opts)
        self.ydl.add_post_processor(_Announce(), when="pre_process")
        self.ydl.add_post_processor(_Finish(), when="after_move")
        if self.dry_run:
            class _DryFinish(PostProcessor):
                def run(self, info):
                    # yt-dlp does not run after_move for skip_download/simulate. after_video is after filters and
                    # format selection, unlike the old new-platform-only pre_process workaround.
                    selected = (info.get("requested_downloads") or [{}])[-1]
                    runner._finish({**info, **selected})
                    return [], info
            self.ydl.add_post_processor(_DryFinish(), when="after_video")

    # ------------------------------------------------------------ context
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        try:
            self.ydl.close()
        except Exception:
            pass

    # ------------------------------------------------------------ hooks
    def _prepare_output_path(self) -> None:
        """Keep a fixed absolute folder outside yt-dlp's filename trimming.

        Do this when metadata is processed, before filename/filter evaluation.
        Dynamic parent templates belong to their engine's metadata hook; relative
        templates already paired with ``paths`` keep their existing policy.
        """
        templates = self.ydl.params.get("outtmpl") or {}
        template = templates.get("default") if isinstance(templates, dict) else None
        if not isinstance(template, str) or not Path(template).is_absolute():
            return
        directory, basename = os.path.split(template)
        if not basename or "%(" in directory:
            return
        # Absolute templates previously ignored every paths override, including
        # temp. Preserve that effective destination while moving it outside the
        # 120-character basename budget.
        target = literal_output_path(directory)
        self.ydl.params["paths"] = {"home": target, "temp": target}
        templates["default"] = basename

    @staticmethod
    def og_day(info: dict) -> str:
        """Asia/Shanghai 'YYYYMMDD' of a video (timestamp first, upload_date as last resort)."""
        if info.get("og_date"):
            return str(info["og_date"])
        ts = info.get("timestamp") or info.get("release_timestamp")
        day = day_str(ts) if ts else "00000000"
        if day == "00000000" and info.get("upload_date"):
            day = str(info["upload_date"])
        return day

    def _match_filter(self, info: dict, *, incomplete: bool = False):
        """yt-dlp ``match_filter``: reject videos outside options.date_from/date_to (when the date
        filter is on), videos the user deleted from the library and videos over ``max_file_mb``; logs the
        quality-cap choice once per task.
        Called with the selected formats (``process_info``) when ``incomplete`` is False."""
        if self.refuse_live and self._skip_live(info):
            return LIVE_TEXT
        if incomplete:
            return None
        if self.date_filter:
            day = self.og_day(info)
            if day != "00000000" and date_check(day, self.spec.options) != 0:
                return f"日期 {day} 不在范围内"
        msg = self._deleted(info)
        if msg:
            return msg
        self.note_quality(info)
        msg = self.capped_by_size(info)
        if msg:
            self.report_capped(info, self._planned_path(info) or _key(info), msg)
            return msg
        return None

    def _skip_live(self, info: dict) -> bool:
        if not (info.get("live_status") in ("is_live", "is_upcoming") or info.get("is_live") is True):
            return False
        key = _key(info)
        if key and key not in self._finished:
            self._finished.add(key)
            self._announced[key] = info.get("title") or key
            self.skip += 1
            self.em.add_total(1)
            self.em.file("skip", info.get("webpage_url") or info.get("url") or key, LIVE_TEXT)
        return True

    def _guard_entry(self, info: dict) -> None:
        if not self.guard:
            return
        from yt_dlp.utils import DownloadCancelled

        key = _key(info)
        if not key:
            return
        self._guard_count += 1
        count = self._guard_seen[key] = self._guard_seen.get(key, 0) + 1
        if count >= 3:
            self._guard_stopped = True
            self.incomplete_reason = f"已停止：这个网站的列表在原地打转（{key} 第 {count} 次出现）"
            self.em.warn(self.incomplete_reason)
            finish_listing(self.em, None, complete=False, reason=self.incomplete_reason)
            raise DownloadCancelled(self.incomplete_reason)
        if self._default_cap and self._guard_count >= LIST_CAP and not self.incomplete_reason:
            self.incomplete_reason = LIST_CAP_TEXT
            self.em.warn(LIST_CAP_TEXT)
            finish_listing(self.em, None, complete=False, reason=LIST_CAP_TEXT)

    def _deleted(self, info: dict) -> str:
        """A video whose final file is not on disk because the user deleted it to the recycle bin from the library
        (``base.skip_deleted``): reported as ``skip`` 「已存在」 like a file that is there (``report``), not
        downloaded.  Returns the reject message for yt-dlp ('' = go on as usual)."""
        path = self._planned_path(info)
        if not path or os.path.exists(path) or not skip_deleted(Path(path)):
            return ""
        self.report(info, path, downloaded=False)
        return "已删除到回收站的作品，不再下载"

    # ------------------------------------------------------------ caps
    @staticmethod
    def _video_q(f: dict) -> int:
        if (f.get("vcodec") or "") == "none":
            return 0
        return quality_of(f.get("width"), f.get("height"))

    def note_quality(self, info: dict) -> None:
        """Log 「画质上限 …」 once per task when ``max_height`` made yt-dlp pick a lower stream."""
        if not self.max_height:
            return
        fmts = [f for f in (info.get("formats") or []) if self._video_q(f)]
        chosen = [f for f in (info.get("requested_formats") or [info]) if self._video_q(f)]
        if fmts and chosen:
            note_quality(self.em, self.max_height, self._video_q(chosen[0]), max(self._video_q(f) for f in fmts))

    def capped_by_size(self, info: dict) -> str:
        """The skip message when the selected formats' known size is over ``max_file_mb``, else ""."""
        if not self.max_bytes:
            return ""
        total = 0
        for f in info.get("requested_formats") or [info]:
            n = f.get("filesize")
            if not n:
                return ""                      # unknown: decided by Content-Length while downloading
            total += int(n)
        return cap_message(self.spec) if total > self.max_bytes else ""

    def report_capped(self, info: dict, path, msg: str) -> None:
        """Account for a video skipped by the size cap: one ``skip`` event, no caption."""
        k = _key(info)
        if k in self._finished:
            return
        self._finished.add(k)
        if k not in self._announced:
            self._announced[k] = k
            self.em.add_total(1)
        self.capped += 1
        self.em.file("skip", str(path), msg)

    def _announce(self, info: dict) -> None:
        day = self.og_day(info)
        if day != "00000000":
            info["og_date"] = day
            info["upload_date"] = day
        k = _key(info)
        if k and k not in self._announced:
            if self.date_filter and date_check(day, self.spec.options):
                # the match_filter rejects this video right after pre_process;
                # don't count it, otherwise it would show up as "failed"
                self.date_skipped += 1
                self.em.log(f"日期过滤：跳过 {day} {info.get('title') or k}", "debug")
                return
            self._announced[k] = info.get("title") or k
            self.em.add_total(1)

    def _progress(self, d: dict) -> None:
        info = d.get("info_dict") or {}
        k = _key(info)
        if d.get("status") == "downloading":
            if k:
                self._real.add(k)
            name = os.path.basename(d.get("filename") or k)
            self.em.bytes(name, int(d.get("downloaded_bytes") or 0),
                          d.get("total_bytes") or d.get("total_bytes_estimate"))

    def _planned_path(self, info: dict) -> str:
        """The final path yt-dlp would write (outtmpl applied); "" when it cannot be built.
        Used when a finished info dict carries no ``filepath`` (``skip_download`` in dry-run)."""
        try:
            return str(self.ydl.prepare_filename(info) or "")
        except Exception:  # noqa: BLE001
            return ""

    def _finish(self, info: dict) -> bool:
        """Report the final file once; returns True the first time a video finishes."""
        k = _key(info)
        if k in self._finished:
            return False
        self._finished.add(k)
        if k not in self._announced:      # should not happen, keep totals consistent
            self._announced[k] = k
            self.em.add_total(1)
        path = info.get("filepath") or info.get("_filename") or self._planned_path(info) or k
        if self.dry_run:
            if file_exists(Path(str(path))):
                self.skip += 1
                self.em.file("skip", path, "已存在")
            else:
                self.ok += 1
                self.em.file("ok", path, "dry-run", dry_run=True)
        elif info.get("__real_download") or k in self._real:
            self.ok += 1
            self.em.file("ok", path)
        else:
            self.skip += 1
            report_existing_skip(self.em, path, existing_reason(Path(str(path))) or '下载器报告跳过（当前位置需主动检查）')
        return True

    # ------------------------------------------------------------ public
    def report(self, info: dict, path, downloaded: bool) -> None:
        """Account for a video whose file was produced by the engine itself (the chosen
        formats fetched outside yt-dlp): emits ok/skip once and runs the caption hook,
        exactly like the after_move stage does for yt-dlp's own downloads.
        In dry-run the planned ``path`` is reported as "dry-run" and no caption is written."""
        info["filepath"] = str(path)
        if downloaded:
            info["__real_download"] = True
        if self._finish(info) and self.caption_hook and not self.dry_run:
            try:
                self.caption_hook(info)
            except Exception as e:  # noqa: BLE001
                self.em.log(f"caption_hook: {type(e).__name__}: {e}", "debug")

    def download(self, url: str, retries: int = 1, backoff: float = 6.0) -> bool:
        """Download ``url``; retries transient (risk-control / network) failures once
        (the scheduler's automatic retry does the rest).

        Returns True when nothing is left unfinished. Unfinished items are
        reported as failed.
        v0.12: raises ``DiskFullError`` / ``NetworkDownError`` for this machine's problems (module docstring).
        """
        stop = getattr(self.em, "local_error", None)
        if isinstance(stop, LocalError):            # the task was stopped for this machine before
            raise type(stop)(str(stop), local=stop.local)
        attempt = 0
        fin_start = len(self._finished)
        while True:
            n_err = len(self.errors)
            aborts = self.size_aborts
            try:
                if url in self.prepared:
                    self.ydl.process_ie_result(self.prepared.pop(url), download=True)
                else:
                    self.ydl.extract_info(url, download=True)
            except Exception as e:  # noqa: BLE001
                if not self._guard_stopped:
                    self._log_exc(e)
            new_errors = self.errors[n_err:]
            pending = [k for k in self._announced if k not in self._finished]
            # videos yt-dlp aborted for max_filesize: a size-cap skip, not a failure (one per abort, in order)
            for k in pending[:max(0, self.size_aborts - aborts)]:
                self.report_capped({"id": k}, self._announced.get(k, k), cap_message(self.spec))
            pending = [k for k in pending if k not in self._finished]
            local = next((e for e in new_errors if local_kind(e)), "")
            if local:
                self._local_stop(local, pending)        # raises
            if (new_errors or pending) and not _base.root_available(self.spec.out_dir):
                # the download drive is gone (yt-dlp / ffmpeg could not write there): the task waits for it
                self._local_stop((new_errors or ["下载目录不可用"])[-1], pending, what="root")      # raises
            if not new_errors and not pending:
                return True
            if new_errors:
                self.last_error = new_errors[-1]
            if attempt < retries and any(TRANSIENT_RE.search(e) for e in new_errors):
                attempt += 1
                wait = backoff * attempt
                self.em.warn(f"请求被限制或网络错误，{wait:.0f} 秒后重试 ({attempt}/{retries})…")
                self._retry_wait(wait)
                continue
            # give up: report what is left
            msg = self.last_error or "下载失败"
            errs: list[str] = []
            for k in pending:
                self._finished.add(k)
                self.fail += 1
                self.em.file("fail", self._announced.get(k, k), msg)
            if new_errors and not pending:
                # errors before any video was announced (whole URL failed, or
                # some playlist entries could not be extracted)
                if len(self._finished) == fin_start:
                    errs = new_errors[-1:]
                else:   # only extractor-level errors ("[BiliBili] id: ...") are lost entries
                    errs = [e for e in new_errors if re.match(r"\[[\w:]+\] ", e)]
                n = len(errs)
                for e in errs:
                    self.fail += 1
                    self.em.add_total(1)
                    self.em.file("fail", url, e if n > 1 else msg)
            return not pending and not errs

    def _retry_wait(self, wait: float) -> None:
        """v0.44: the retry backoff (6 / 12 s) in 0.5 s slices instead of one long sleep: a stop control line or a
        local error (disk full / network down) is noticed within half a second.  Raises ``StopRequested`` / the
        local error like the rest of the runner; without a control (in-process callers) it just sleeps in slices."""
        control = getattr(self.em, "control", None)
        left = max(0.0, float(wait))
        while left > 0:
            if isinstance(getattr(self.em, "local_error", None), LocalError):
                break
            step = min(0.5, left)
            if control is not None:
                if control.wait(step):            # True as soon as a stop arrived
                    break
            else:
                time.sleep(step)
            left -= step
        if control is not None:
            control.check()                       # raises StopRequested when a stop arrived
        stop = getattr(self.em, "local_error", None)
        if isinstance(stop, LocalError):
            raise type(stop)(str(stop), local=stop.local)

    def _local_stop(self, text: str, pending: list, what: str = "") -> None:
        """v0.12: yt-dlp / ffmpeg said the disk is full or the network is down (``text``), or the download drive is gone
        (``what`` root): no retry, the videos left are local failures (never failed files of a listing), the task stops
        (``Emitter.stop_local``) -- raises."""
        what = what or ("disk" if local_kind(text) == "disk" else "net")
        cls = {"disk": DiskFullError, "net": NetworkDownError}.get(what, LocalError)
        err: LocalError = cls(f"{LOCAL_LABELS[what]}：{text[:300]}", local=what)
        stopper = getattr(self.em, "stop_local", None)
        if callable(stopper):
            stopper(err)
        self.last_error = text
        for k in pending:
            self._finished.add(k)
            self.fail += 1
            self.em.file("fail", self._announced.get(k, k), f"{type(err).__name__}: {text[:300]}", local=True)
        raise err

    def _log_exc(self, e: Exception) -> None:
        msg = f"{type(e).__name__}: {e}"
        self.errors.append(msg)
        if LOGIN_RE.search(msg):
            self.login_problem = True
        self.em.log(f"[yt-dlp] {msg}", "error")

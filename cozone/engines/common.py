"""Helpers shared by the platform engines (everything that is not the downloader itself).

* ``day_str(ts_or_dt)``   -> "YYYYMMDD" in **Asia/Shanghai** for every platform (one date semantic:
                              the file-name prefix and the ``--from/--to`` filter use the same day)
* ``DateGate``            -> newest-first date filter with the shared "pinned" heuristic
* ``IncompleteMarker``    -> remembers that a listing was interrupted (rate limit / API failure) so
                              the next incremental run does a full scan instead of stopping early
* ``make_streak``         -> ``ExistingStreak`` that is disabled while the marker is set (``plan_scan`` decides;
                              a run limited by 「最多 N 条」 / 「日期范围」 scans its range once, not on every run)
* ``finish_listing``      -> the outcome of a profile listing -> the marker (v0.11: also failed files, a listing
                              shorter than the platform's total, an anonymous platform cap; a listing stopped by
                              「最多 N 条」 / 「日期范围」 keeps the marker it found; see below)
* ``settle_listings``     -> the worker decides every marker again once the task's downloads are all done
* ``mark_cut_short``      -> the scheduler killed a run that saved new files (取消 / 暂停 / watchdog / exit): marker
* ``mark_allowed``        -> 「允许重新下载」 took deleted works off the record: the next run scans everything once
* ``check_count``         -> 「列出 N / 共 M」 for a listing that ran to its end (True when clearly short)
* ``guard``               -> per-item try/except for listing loops ("跳过异常作品 <id>: <err>", counted as failed)
* ``merge_streams`` / ``download_dash`` / ``dash_job`` -> DASH video+audio via ``MediaDownloader``
                              + one ffmpeg invocation (used by Instagram, Threads and Bilibili);
                              a pair over ``max_file_mb`` is skipped ("超过大小上限 N MB")
* ``NeedLogin``           -> the ``NeedLoginError`` engines raise (also an instance of the legacy
                              ``base.NeedLogin`` so old ``except NeedLogin`` sites keep working)
* ``NeedVerify``          -> ``NeedVerifyError`` (v0.11): a logged-in run hit a human verification (slider /
                              captcha / login rejected); raise it explicitly, it is no NeedLogin
* v0.12 本机问题          -> ``as_engine_error`` makes a full disk / a network that is down a ``DiskFullError`` /
                              ``NetworkDownError`` (``LocalError``); ``listing_interrupted`` re-raises those as they
                              are (no marker: they say nothing about the listing); ``LOCAL_CUT_REASON`` is the reason
                              of the marker the worker writes for them, ``is_outside_cut`` tells it and the scheduler's
                              ``CUT_SHORT_REASON`` from the platform's own interruptions.  ``local_error`` also turns an
                              engine's own TRANSIENT / RATE_LIMITED error with such a text into one; ``guard`` re-raises
                              them (a full disk is no failed post)
* v0.12 rounds            -> an interruption the engine reports with ``depth`` (``finish_listing(depth=…)`` /
                              ``listing_interrupted(depth=…)``: posts listed when the listing was cut, new posts on
                              top not counted, ``ListDepth``) in a full scan (forced, or 「只补新内容」 off) is one
                              round, at least ``ROUND_GAP`` after the last counted one; ``STUCK_ROUNDS`` rounds in a
                              row that got no deeper -> a forced full scan every ``RECHECK_DAYS`` days only,
                              「只补新内容」 in between (getting deeper starts over); ``clock`` is the injectable
                              clock.  Interruptions without a depth (``mark_cut_short``, the worker's
                              ``_listing_cut``) force the next run as before and keep what the marker recorded.  An
                              incremental run never clears a ``gaveup``
                              marker (unless what it names is back on disk) or a resting one: it did not look at their
                              part of the listing
* v0.14 ``og_id`` / ``real_id`` -> a YouTube video id in a file name (``YT_OUTNAME``) spells '_' as '~'
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from typing import Iterator, NamedTuple, Optional

from ..core.errors import (DiskFullError, EngineError, ErrorKind, IncompleteError, LocalError,  # noqa: F401
                           NeedLoginError, NeedVerifyError, NetworkDownError, PermanentError, RateLimitedError,
                           TransientError, UnsupportedError, local_kind)
from ..core.events import Emitter, plain_path
from . import base as _base
from .base import (ExistingStreak, MediaDownloader, TooLarge, cap_message, date_check, existing_reason, file_exists, is_dry_run,
                   report_existing_skip, report_planned)

# ---------------------------------------------------------------- NeedLogin compatibility
if issubclass(_base.NeedLogin, NeedLoginError):
    NeedLogin = _base.NeedLogin
else:
    class NeedLogin(NeedLoginError, _base.NeedLogin):  # type: ignore[misc]
        """Need-login error with ``kind = need_login`` that is also an instance of the legacy
        ``engines.base.NeedLogin`` (so ``except NeedLogin`` in older call sites still matches)."""

# a human verification while logged in: deliberately not a NeedLogin (``except NeedLogin`` must not catch it)
NeedVerify = NeedVerifyError


# ---------------------------------------------------------------- one date semantic
def _shanghai():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Shanghai")
    except Exception:  # noqa: BLE001  (no tzdata on Windows) -> China has no DST since 1991
        return timezone(timedelta(hours=8), "Asia/Shanghai")


TZ = _shanghai()
UNKNOWN_DAY = "00000000"

# v0.14 (contract C5): YouTube file names.  About one id in seven contains '_', where parse_stem, deleted_work_key,
# userdata and trash cut a name; '~' is no character of a YouTube id, so the name spells '_' as '~' and every video
# stays one work (for v0.13 after a rollback too).  The YouTube engine sets info["og_id"] = og_id(info["id"]) where
# YtdlRunner sets og_date (its info hook, the pre_process stage), before the template is evaluated.  The id ledger
# (.og_done.txt) keeps the real id; a failed video goes into a listing marker as its og_id (``_post_token`` takes the
# last path part of a URL, "watch" for a watch link).
YT_OUTNAME = "%(og_date)s_%(og_id)s_%(title).60B.%(ext)s"


def og_id(video_id: str) -> str:
    """A YouTube video id as file names spell it ('_' -> '~')."""
    return str(video_id or "").replace("_", "~")


def real_id(token: str) -> str:
    """The video id behind a file name's ``og_id`` ('~' -> '_')."""
    return str(token or "").replace("~", "_")


def day_str(value) -> str:
    """'YYYYMMDD' of a platform timestamp **in Asia/Shanghai**.

    Accepts a unix timestamp (int / float / digit string, seconds or milliseconds), an aware
    ``datetime`` (converted) or a naive ``datetime`` (treated as UTC, which is what gallery-dl,
    yt-dlp and every platform API deliver). Anything unusable -> "00000000" (= unknown, passes
    the date filter).
    """
    try:
        if value is None or value == "":
            return UNKNOWN_DAY
        if isinstance(value, datetime):
            dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
            return dt.astimezone(TZ).strftime("%Y%m%d")
        ts = float(value)
        if ts <= 0:
            return UNKNOWN_DAY
        if ts > 1e11:                      # milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, TZ).strftime("%Y%m%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return UNKNOWN_DAY


class DateGate:
    """Newest-first date filter for profile listings.

    ``check(day, pinned=False)`` -> 0 download, 1 skip but keep paging, -1 skip and **stop**.
    Semantics are ``base.date_check`` (inclusive YYYYMMDD bounds); an older post is only a stop
    signal when it is not pinned: the platform's own flag when the engine knows it, otherwise the
    first ``pinned_slots`` entries of the listing are assumed to be pinned.
    """

    def __init__(self, options, em: Optional[Emitter] = None, pinned_slots: int = 3):
        self.options = options
        self.em = em
        self.pinned_slots = int(pinned_slots)
        self.seen = 0           # listing position (every entry handed to check())
        self.skipped = 0        # entries outside the range (including pinned older ones)
        self.stopped = False

    @property
    def active(self) -> bool:
        return bool(self.options.date_from or self.options.date_to)

    def announce(self) -> None:
        if self.active and self.em is not None:
            self.em.log(f"日期筛选: {self.options.date_from or '不限'} ~ {self.options.date_to or '不限'}")

    def check(self, day: str, pinned: bool = False, ident: str = "") -> int:
        self.seen += 1
        if not self.active:
            return 0
        dc = date_check(day, self.options)
        if dc == 0:
            return 0
        self.skipped += 1
        if dc == 1:
            return 1
        if pinned or self.seen <= self.pinned_slots:
            return 1                      # pinned older post on top of the listing
        self.stopped = True
        if self.em is not None:
            who = f"作品 {ident} " if ident else ""
            self.em.log(f"{who}发布于 {day}，早于起始日期 {self.options.date_from}，停止继续翻页")
        return -1


# ---------------------------------------------------------------- incremental completeness
INCOMPLETE_FILE = ".og_incomplete"
# marker kinds (v0.11, line "kind: ..." of the marker; a marker without that line is INTERRUPTED)
INTERRUPTED = "interrupted"     # the listing was cut short -> next run scans everything
FAILED = "failed"               # files failed in a complete listing -> next run scans everything once
SHORT = "short"                 # complete listing clearly shorter than the platform's total -> one more full scan
CAP = "cap"                     # an anonymous listing ended at a platform cap -> only a run with cookies scans all
GAVEUP = "gaveup"               # the same failures / shortfall twice in a row -> no more forced full scans
ALLOWED = "allowed"             # 「允许重新下载」 took works off .og_deleted.txt -> the next run scans everything once
KINDS = (INTERRUPTED, FAILED, SHORT, CAP, GAVEUP, ALLOWED)
GIVE_UP_ROUNDS = 2
MAX_MARKER_NAMES = 100
MAX_MARKER_RANGES = 4
# v0.12 rounds of an interrupted listing (module docstring): lines ``depth`` / ``stuck`` / ``round_at`` / ``recheck``
ROUND_GAP = 6 * 3600            # s: a round counts only this long after the last counted one (retries of one update)
STUCK_ROUNDS = 2                # rounds in a row that got no deeper -> a forced full scan every RECHECK_DAYS days
RECHECK_DAYS = 7
ROUND_KEYS = ("depth", "listed", "stuck", "round_at", "recheck")
clock = time.time               # the clock of the round rules (tests replace ``common.clock``)
# v0.10 left 抖音's anonymous limit as a plain one-line marker (no ``kind:`` line): it is read as the cap it is
LEGACY_CAP_REASONS = ("未登录：抖音只提供了最新的部分作品",)


def has_user_cookies(spec) -> bool:
    """The task sends the user's own cookies (``base.make_session``'s rule: a cookies file that exists, or a
    browser to read them from); a stored visitor identity does not count."""
    c = getattr(spec, "cookies", None) or {}
    return bool((c.get("file") and os.path.exists(c["file"])) or c.get("browser"))


# ---------------------------------------------------------------- the part of a listing a run looks at
def run_range(options) -> Optional[tuple]:
    """The part of a newest-first listing a run is limited to: ``(最多 N 条 or 0, date_from or '', date_to or '')``;
    None for a run without 「最多 N 条」 / 「日期范围」."""
    try:
        n = max(0, int(getattr(options, "max_items", 0) or 0))
    except (TypeError, ValueError):
        n = 0
    f = str(getattr(options, "date_from", "") or "").strip()
    t = str(getattr(options, "date_to", "") or "").strip()
    return (n, f, t) if (n or f or t) else None


def range_covers(r, q) -> bool:
    """A complete scan of range ``r`` (``run_range``; None = the whole listing) looked at every post a run limited to
    ``q`` looks at.  Newest first, ``q``'s posts must be a prefix of ``r``'s: the same end date and no more posts
    than ``r`` counted (or every post of ``r``'s dates), and a start date no earlier than ``r``'s."""
    if r is None:
        return True
    if q is None:
        return False
    rn, rf, rt = r
    qn, qf, qt = q
    if rf and not (qf and qf >= rf):
        return False
    if not rn:
        return not rt or bool(qt and qt <= rt)
    return qt == rt and 0 < qn <= rn


def _range_text(r) -> str:
    n, f, t = r
    return f"{int(n)} {f or '-'} {t or '-'}"


def _parse_range(value: str) -> Optional[tuple]:
    parts = value.split()
    if len(parts) != 3 or not parts[0].isdigit():
        return None
    f, t = ("" if p == "-" else p for p in parts[1:])
    n = int(parts[0])
    return (n, f, t) if (n or f or t) else None


def _with_range(ranges, r) -> list:
    """``ranges`` plus ``r`` (ranges ``r`` covers go; at most ``MAX_MARKER_RANGES``, the newest kept)."""
    ranges = list(ranges or ())
    if r is None or any(range_covers(x, r) for x in ranges):
        return ranges
    return ([x for x in ranges if not range_covers(r, x)] + [r])[-MAX_MARKER_RANGES:]


def _wider(a, b) -> Optional[tuple]:
    """One range that covers both (None = the whole listing, also when neither covers the other)."""
    if a is None or b is None:
        return None
    if range_covers(a, b):
        return a
    if range_covers(b, a):
        return b
    return None


class IncompleteMarker:
    """``<folder>/.og_incomplete`` exists while the last listing of that author was interrupted
    (rate limit, API failure). While it exists an incremental run must scan everything (file by
    file) instead of stopping at the first N existing posts; a complete listing removes it.

    v0.11: the first line stays ``<date> <reason>``; optional ``kind: …`` / ``rounds: N`` / ``cap: …`` / ``scope: …``
    / ``limited: …`` / ``failed: <name>`` lines follow (see the kinds above).  ``forces_full_scan`` is what decides the
    next run.  A marker of a folder whose anonymous listing also hit a platform cap carries ``cap: <reason>`` (a
    ``failed`` / ``gaveup`` one, or one the scheduler / 「允许重新下载」 wrote): given-up failures force nothing,
    but the first run with the user's cookies still scans everything once.  ``scope`` (a run the scheduler cut
    short): the 「日期范围」 that run was limited to - its gap lies there.  ``limited``: ranges (``run_range``) that
    runs limited by 「最多 N 条」 / 「日期范围」 already scanned completely since the marker last changed - a run inside
    one of them is not forced again; the marker stays for a run without limits.  ``anon_limited``: the same for ranges
    an anonymous listing scanned only up to a platform cap - they count for anonymous runs only.

    v0.12 (``interrupted`` markers, see ``_next_rounds``): ``depth: N`` the deepest a full scan got when it was cut
    (new posts on top not counted), ``listed: N`` the most posts it listed, ``stuck: N`` counted rounds in a row that
    got no deeper, ``round_at: <unix time>`` the last counted round, ``recheck: <unix time>`` (with ``stuck`` >=
    ``STUCK_ROUNDS``) when the next forced full scan is due; until then runs are incremental (``_resting``).  No
    ``recheck`` line = the next run is forced."""

    def __init__(self, folder):
        self.path = Path(folder) / INCOMPLETE_FILE

    def exists(self) -> bool:
        try:
            return self.path.exists()
        except OSError:
            return False

    def text(self) -> Optional[str]:
        try:
            return self.path.read_text("utf-8", errors="replace")
        except OSError:
            return None

    def stamp(self) -> Optional[tuple]:
        """(text, mtime) of the marker, None without one: tells a rewrite by someone else apart (``_decide``)."""
        try:
            return self.path.read_text("utf-8", errors="replace"), self.path.stat().st_mtime_ns
        except OSError:
            return None

    def read(self) -> dict:
        """{} when there is no marker, else what ``parse`` returns."""
        return self.parse(self.text())

    @staticmethod
    def parse(text: Optional[str]) -> dict:
        """{} for no marker, else {"kind", "reason", "rounds", "failed": [names], "cap": reason or "", "scope": range or
        None, "limited": [ranges], "anon_limited": [ranges], "depth": N or None, "listed": N or None, "stuck": N,
        "round_at": t, "recheck": t} (v0.12 rounds, 0 = none)."""
        if text is None:
            return {}
        lines = text.lstrip("\ufeff").splitlines()
        first = lines[0] if lines else ""
        st = {"kind": INTERRUPTED, "reason": first[17:].strip() if first[:4].isdigit() else first.strip(),
              "rounds": 0, "failed": [], "cap": "", "scope": None, "limited": [], "anon_limited": [],
              "depth": None, "listed": None, "stuck": 0, "round_at": 0, "recheck": 0}
        explicit = False
        for line in lines[1:]:
            key, sep, value = line.partition(": ")
            if not sep:
                continue
            value = value.strip()
            if key == "kind" and value in KINDS:
                st["kind"], explicit = value, True
            elif key == "rounds" and value.isdigit():
                st["rounds"] = int(value)
            elif key in ROUND_KEYS and value.isdigit() and len(value) <= 12:
                st[key] = int(value)
            elif key == "failed" and value:
                st["failed"].append(value)
            elif key == "cap" and value:
                st["cap"] = value
            elif key == "scope":
                st["scope"] = _parse_range(value)
            elif key in ("limited", "anon_limited"):
                r = _parse_range(value)
                if r is not None:
                    st[key].append(r)
        if not explicit and st["reason"] in LEGACY_CAP_REASONS:
            st["kind"] = CAP                          # v0.10's one-line 抖音 marker: the cap, not a gap
        return st

    def forces_full_scan(self, logged_in: bool = False, rng=None) -> bool:
        """Whether the next run scans everything (``rng``: that run's ``run_range`` -- a range an earlier full scan
        already covered since the marker last changed is not forced again)."""
        return _forces(self.read(), logged_in, rng)

    def set(self, reason: str = "", kind: str = "", rounds: int = 0, failed=(), cap: str = "", scope=None,
            limited=(), anon_limited=(), depth=None, listed=None, stuck: int = 0, round_at=0, recheck=0) -> None:
        lines = [f"{datetime.fromtimestamp(clock(), TZ):%Y-%m-%d %H:%M} {' '.join(str(reason).split())}"]
        if kind:
            lines.append(f"kind: {kind}")
        if rounds:
            lines.append(f"rounds: {int(rounds)}")
        if depth is not None:
            lines.append(f"depth: {max(0, int(depth))}")
        if listed is not None:
            lines.append(f"listed: {max(0, int(listed))}")
        for key, value in (("stuck", stuck), ("round_at", round_at), ("recheck", recheck)):
            if value and int(value) > 0:
                lines.append(f"{key}: {int(value)}")
        if cap:
            lines.append(f"cap: {' '.join(str(cap).split())}")
        if scope:
            lines.append(f"scope: {_range_text(scope)}")
        lines += [f"limited: {_range_text(r)}" for r in list(limited or ())[-MAX_MARKER_RANGES:]]
        lines += [f"anon_limited: {_range_text(r)}" for r in list(anon_limited or ())[-MAX_MARKER_RANGES:]]
        lines += [f"failed: {' '.join(str(n).split())}" for n in list(failed)[:MAX_MARKER_NAMES]]
        self.write("\n".join(lines) + "\n")

    def write(self, text: str) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(text, "utf-8")
        except OSError:
            pass

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


_FULL_SCAN_NOTES = {
    INTERRUPTED: "上次扫描未完整（被限流或接口中断），本次忽略「只补新内容」做一次完整扫描",
    FAILED: "上次有文件下载失败，本次忽略「只补新内容」做一次完整扫描以补齐",
    SHORT: "上次列出的作品少于平台显示的总数，本次忽略「只补新内容」做一次完整扫描",
    CAP: "上次未登录时只列出了部分作品：本次已登录，忽略「只补新内容」做一次完整扫描",
    ALLOWED: "之前删除的作品已「允许重新下载」，本次忽略「只补新内容」做一次完整扫描",
}
# the same reasons for a run limited by 「最多 N 条」 / 「日期范围」: it cannot close the gap, the marker stays
_FULL_SCAN_WHY = {
    INTERRUPTED: "上次扫描未完整（被限流或接口中断）",
    FAILED: "上次有文件下载失败",
    SHORT: "上次列出的作品少于平台显示的总数",
    CAP: "上次未登录时只列出了部分作品",
    ALLOWED: "之前删除的作品已「允许重新下载」",
}
LIMITED_SCAN_NOTE = "{why}：本次设了{limits}，只完整检查这个范围，其余的留到下次不加限制的运行补齐"
# a limited run whose range an earlier full scan already covered (``plan_scan``): incremental, no warning
COVERED_NOTE = ("上次未完整的部分不在{limits}的范围内（这个范围之前已完整检查过）：本次按「只补新内容」检查，"
                "其余的留到下次不加限制的运行补齐")
# v0.12 rounds (``_next_rounds``): what the log says
ROUND_NOTE = ("列表在约第 {depth} 个作品处被截断，没有比上次更深（连续第 {stuck} 轮；连续 {need} 轮后改为每 {days} 天"
              "完整扫描一次）")
FIRST_ROUND_NOTE = ("列表在约第 {depth} 个作品处被截断：记下这个深度（连续 {need} 轮都没有更深时，改为每 {days} 天"
                    "完整扫描一次）")
DEEPER_NOTE = "列表比上次翻得更深（约第 {depth} 个作品）：之后仍每次完整扫描，直到补齐"
REST_NOTE = ("列表已连续 {stuck} 轮停在约第 {depth} 个作品、没有更深：不再每次都完整扫描，改为每 {days} 天完整扫描一次"
             "（下次完整扫描：{date}），其间的更新只补新内容")
REST_AGAIN_NOTE = "列表仍停在约第 {depth} 个作品：下次完整扫描：{date}，其间的更新只补新内容"
RESTING_NOTE = ("列表此前连续 {stuck} 轮停在约第 {depth} 个作品：每 {days} 天完整扫描一次（下次完整扫描：{date}），"
                "本次只补新内容")
STUCK_WHY = "列表此前连续 {stuck} 轮停在约第 {depth} 个作品（每 {days} 天完整扫描一次）"
RECHECK_NOTE = "列表此前连续 {stuck} 轮停在约第 {depth} 个作品：每 {days} 天完整扫描一次，本次是定期的完整扫描"
GAP_TAIL = "下次运行将完整扫描以补齐缺口"
REST_TAIL = "这个列表已连续 {stuck} 轮停在约第 {depth} 个作品，下次完整扫描：{date}，其间的更新只补新内容"


def _day(ts) -> str:
    """Local date of a unix time (the next forced full scan)."""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(ts)))
    except (OverflowError, OSError, ValueError, TypeError):
        return "?"


def _rest_args(st: dict) -> dict:
    return {"stuck": int(st.get("stuck") or 0), "depth": int(st.get("depth") or 0), "days": RECHECK_DAYS,
            "need": STUCK_ROUNDS, "date": _day(st.get("recheck") or 0)}


def _resting(st: dict, now: Optional[float] = None) -> bool:
    """Marker ``st`` (``IncompleteMarker.parse``) is an ``interrupted`` one whose listing got no deeper in
    ``STUCK_ROUNDS`` rounds and whose next forced full scan (``recheck``) lies ahead (at most ``RECHECK_DAYS`` days: a
    clock set back or a hand-edited date never stops the re-check): until then its gap forces no run."""
    if not st or st.get("kind") != INTERRUPTED or int(st.get("stuck") or 0) < STUCK_ROUNDS:
        return False
    now = clock() if now is None else now
    recheck = float(st.get("recheck") or 0)
    return now < recheck <= now + RECHECK_DAYS * 86400 + ROUND_GAP


def _rounds_of(st: dict, recheck: bool = True) -> dict:
    """The round fields of marker ``st`` to write again (``recheck`` False: the next run is forced)."""
    out = {k: st.get(k) for k in ROUND_KEYS} if st else {}
    if not recheck:
        out["recheck"] = 0
    return out


def _counts(depth, scan: dict) -> bool:
    """A cut reported with ``depth`` > 0 in a full scan of the run's range (``plan_scan``'s record: forced, or
    「只补新内容」 off).  An incremental run that was cut never counts (it did not try to get deeper)."""
    try:
        deep = depth is not None and int(depth) > 0
    except (TypeError, ValueError):
        deep = False
    return deep and bool((scan or {}).get("full"))


def _next_rounds(prev: dict, depth, scan: dict, now: float, listed=None) -> dict:
    """The round fields of the ``interrupted`` marker a run writes (``prev``: the marker it started from; ``depth`` /
    ``listed``: how deep the listing got without / with the new posts on its top).  A cut that counts (``_counts``)
    and got deeper than recorded (both numbers beat the records: neither new posts on top nor a post fetched now
    whose files were missing make progress) starts over (``stuck`` 0); otherwise it is one more round without progress
    (``stuck`` + 1) - unless the last counted round is less than ``ROUND_GAP`` ago (the same update retried) -, and
    from ``STUCK_ROUNDS`` on the next forced full scan is due in ``RECHECK_DAYS`` days (``recheck``).  Any other cut
    keeps what the marker recorded and forces the next run - unless it is an incremental run cut at least as deep as
    the recorded depth, or one that reached a post that was there before and listed as many posts as the full scans
    did (``listed``: the new posts on its top lie above the cut too): it looked at everything above the place full
    scans get to, so a resting marker stays so."""
    prev = prev or {}
    d0, l0 = prev.get("depth"), prev.get("listed")
    stuck, at = int(prev.get("stuck") or 0), int(prev.get("round_at") or 0)
    keep = {"depth": d0, "listed": l0, "stuck": stuck, "round_at": at}
    if not _counts(depth, scan):
        try:
            deep = depth is not None and d0 is not None and int(depth) > 0 and int(d0) > 0 and (
                int(depth) >= int(d0) or (l0 is not None and int(depth if listed is None else listed) >= int(l0)))
        except (TypeError, ValueError):
            deep = False
        return dict(keep, recheck=int(prev.get("recheck") or 0) if deep else 0)
    depth = int(depth)
    listed = depth if listed is None else max(depth, int(listed))
    if d0 is not None and depth > int(d0) and (l0 is None or listed > int(l0)):
        return {"depth": depth, "listed": listed, "stuck": 0, "round_at": int(now), "recheck": 0}
    if not at or now - at >= ROUND_GAP:
        stuck, at = stuck + 1, int(now)
    recheck = int(now + RECHECK_DAYS * 86400) if stuck >= STUCK_ROUNDS else 0
    return {"depth": max(int(d0 or 0), depth), "listed": max(int(l0 or 0), listed), "stuck": stuck, "round_at": at,
            "recheck": recheck}


def _forces(st: dict, logged_in: bool, rng=None) -> bool:
    """Whether marker ``st`` (``IncompleteMarker.parse``) makes a run scan everything: with or without the user's
    login, limited to ``rng`` (``run_range``; None = no limits, never covered by a ``limited`` range).  v0.12: a
    resting marker (``_resting``) forces nothing until its re-check is due."""
    if not st:
        return False
    if st.get("kind") == GAVEUP:
        forced = bool(logged_in and st.get("cap"))    # given-up failures force nothing; an anonymous cap still does
    elif st.get("kind") == CAP:
        forced = bool(logged_in)
    elif _resting(st):
        forced = bool(logged_in and st.get("cap"))
    else:
        forced = True
    if forced and rng is not None:
        ranges = list(st.get("limited") or ()) + ([] if logged_in else list(st.get("anon_limited") or ()))
        forced = not any(range_covers(r, rng) for r in ranges)
    return forced


def limit_text(options) -> str:
    """「最多 3 条」 / 「日期范围」 (both joined): what limits a run to part of a listing on purpose ('' = nothing)."""
    parts = []
    try:
        n = int(getattr(options, "max_items", 0) or 0)
    except (TypeError, ValueError):
        n = 0
    if n > 0:
        parts.append(f"「最多 {n} 条」")
    if getattr(options, "date_from", "") or getattr(options, "date_to", ""):
        parts.append("「日期范围」")
    return "和".join(parts)


def full_scan_note(folder, limits: str = "", rng=None) -> str:
    """The warning a run shows when the folder's marker makes it scan everything (``limits``: the run's
    ``limit_text`` -- it only scans that range and the marker stays for the next run without limits; unless the
    marker is a cut-short run's whose gap lies inside the run's range ``rng``: that scan closes it).  v0.12: a
    marker for this machine's problem (``LOCAL_CUT_REASON``) is told like the scheduler's (``is_outside_cut``); the
    re-check of a listing stuck at the same depth says so (``RECHECK_NOTE``)."""
    st = IncompleteMarker(folder).read() or {}
    kind = CAP if st.get("kind") == GAVEUP and st.get("cap") else st.get("kind")   # gaveup forces only for the cap
    if (kind == INTERRUPTED and st.get("recheck") and int(st.get("stuck") or 0) >= STUCK_ROUNDS
            and not _resting(st)):
        if limits:
            return LIMITED_SCAN_NOTE.format(why=STUCK_WHY.format(**_rest_args(st)), limits=limits)
        return RECHECK_NOTE.format(**_rest_args(st))
    why = _FULL_SCAN_WHY.get(kind, _FULL_SCAN_WHY[INTERRUPTED])
    if kind == INTERRUPTED and is_outside_cut(st.get("reason")):
        why = st["reason"]                        # the scheduler's / this machine's marker: not the platform's fault
        if st.get("scope") is not None and not st.get("failed") and range_covers(rng, st["scope"]):
            limits = ""
    if limits:
        return LIMITED_SCAN_NOTE.format(why=why, limits=limits)
    if is_outside_cut(why):
        return f"{why}，本次忽略「只补新内容」做一次完整扫描"
    return _FULL_SCAN_NOTES.get(kind, _FULL_SCAN_NOTES[INTERRUPTED])


class ScanPlan(NamedTuple):
    limit: int          # the incremental stop of this run (0 = look at every post of its range)
    forced: bool        # the folder's marker made it a full scan (the caller says so: ``full_scan_note``)
    covered: bool       # the marker would force one, but an earlier full scan of this range did it already


def _registry(em, attr: str) -> dict:
    """A dict kept on the emitter (one task) under ``attr`` (test doubles that refuse attributes get a fresh one)."""
    reg = getattr(em, attr, None)
    if reg is None:
        reg = {}
        try:
            setattr(em, attr, reg)
        except AttributeError:
            pass
    return reg


def plan_scan(spec, em: Emitter, folder, logged_in: Optional[bool] = None, *, ignore_marker: bool = False) -> ScanPlan:
    """How a listing of ``folder`` runs: ``spec.options.stop_on_existing`` (「只补新内容」), or 0 (every post of the
    run's range) while the folder's marker forces a full scan (``logged_in``: whether the run carries the user's
    login, default ``has_user_cookies``).  A run limited by 「最多 N 条」 / 「日期范围」 whose range an earlier full
    scan already covered since the marker last changed is not forced again (``covered``: no warning, the marker stays
    for a run without limits).  The decision and the marker as the listing starts are remembered on ``em`` for
    ``finish_listing``, which records the range this run scanned completely.  v0.12: a run that a resting marker
    (``_resting``) leaves incremental says so, with the date of the next forced full scan.  ``ignore_marker``:
    this run cannot fill the marker's gap (another YouTube tab); keep its startup stamp and scan record while
    leaving the user's incremental limit unchanged."""
    o = spec.options
    limit = int(getattr(o, "stop_on_existing", 0) or 0)
    if folder is None:
        return ScanPlan(limit, False, False)
    if logged_in is None:
        logged_in = has_user_cookies(spec)
    stamp = IncompleteMarker(folder).stamp()
    st = IncompleteMarker.parse(stamp[0] if stamp else None)
    rng = run_range(o)
    forced = covered = False
    if not ignore_marker and limit and _forces(st, logged_in):
        if _forces(st, logged_in, rng):
            forced, limit = True, 0
        else:
            covered = True
            em.log(COVERED_NOTE.format(limits=limit_text(o)), "debug")
    elif not ignore_marker and limit and _resting(st):
        em.log(RESTING_NOTE.format(**_rest_args(st)))
    _registry(em, "_og_scans")[_norm_dir(folder)] = {"range": rng, "full": limit == 0 and not ignore_marker, "covered": covered,
                                                      "stamp": stamp, "logged_in": bool(logged_in)}
    return ScanPlan(limit, forced, covered)


def make_streak(spec, em: Emitter, folder, logged_in: Optional[bool] = None) -> ExistingStreak:
    """``ExistingStreak`` for ``spec.options.stop_on_existing`` that is disabled (= full scan)
    while the folder carries an incomplete marker from an interrupted run (``plan_scan``)."""
    plan = plan_scan(spec, em, folder, logged_in)
    if plan.forced:
        em.warn(full_scan_note(folder, limit_text(spec.options), run_range(spec.options)))
    return ExistingStreak(plan.limit, em)


def _mark(em, reason: str) -> None:
    fn = getattr(em, "mark_incomplete", None)   # test doubles may not implement it
    if callable(fn):
        fn(reason)


def _norm_dir(folder) -> str:
    return os.path.normcase(os.path.abspath(plain_path(str(folder))))


def failed_names(em, folder) -> list[str]:
    """Names of the task's failed files in ``folder`` (base names), plus failures that name no file (a post
    id / URL from ``guard`` or gallery-dl), which belong to every listing of the task."""
    paths = getattr(em, "failed", None)
    if paths is None:                       # test doubles: (status, path, msg) tuples
        paths = [f[1] for f in getattr(em, "files", None) or () if isinstance(f, tuple) and len(f) > 1
                 and f[0] == "fail"]
    want, out = _norm_dir(folder), []
    for p in list(paths):
        s = plain_path(str(p)).strip()
        if os.path.isabs(s):
            if os.path.normcase(os.path.dirname(os.path.abspath(s))) != want:
                continue
            s = os.path.basename(s)
        s = " ".join(s.split())
        if s and s not in out:
            out.append(s)
    return out


def _listing(em, folder) -> dict:
    """This task's record of the listing in ``folder`` (kept on the emitter, see ``settle_listings``); the
    marker as it was when the listing started (``plan_scan``; else at the task's first ``finish_listing``) is what
    every decision starts from."""
    reg = _registry(em, "_og_listings")
    key = _norm_dir(folder)
    e = reg.get(key)
    if e is None:
        scan = _registry(em, "_og_scans").get(key) or {}
        stamp = scan["stamp"] if "stamp" in scan else IncompleteMarker(folder).stamp()
        text = stamp[0] if stamp else None
        e = reg[key] = {"folder": Path(folder), "prev": IncompleteMarker.parse(text), "prev_text": text,
                        "seen": stamp, "outside": None, "scan": scan, "complete": True, "reason": "", "cap": "",
                        "short": "", "keep_cap": False, "partial": False, "state": None}
    return e


def _present(folder, name: str) -> bool:
    try:
        return file_exists(Path(folder) / name)
    except (OSError, ValueError):
        return False


def _failures_resolved(folder, prev: dict) -> bool:
    """Every file a ``failed`` / ``gaveup`` marker names is there now (or was deleted from the library): a run
    limited by 「最多 N 条」 / 「日期范围」 that fetched them has resolved them.  A marker without names (a gap) or
    naming a post id / URL instead of a file is never resolved that way, nor one that records more than failures
    (a cut-short run, 「允许重新下载」: kind ``interrupted`` / ``allowed`` with the failed files carried over)."""
    names = prev.get("failed") or []
    if prev.get("kind") not in (FAILED, GAVEUP) or not names:
        return False
    return all(_present(folder, n) for n in names)


def _post_token(name: str) -> str:
    """The id a failure that names a whole post carries (a post id, or the last part of a post URL); '' for a file
    name.  v0.14: '~' too (a YouTube ``og_id``)."""
    s = str(name or "").strip()
    if "://" in s:
        s = s.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    elif "." in s or "/" in s or "\\" in s:
        return ""
    return s if re.fullmatch(r"[0-9A-Za-z_~-]{3,64}", s) else ""


def _names_back(folder, prev: dict) -> bool:
    """v0.12: everything a ``gaveup`` marker names came through (an incremental run that reached it fetched it): its
    file is there (or was deleted from the library), or - a whole post (id / URL) - a file of that post is there."""
    names = prev.get("failed") or []
    if prev.get("kind") != GAVEUP or not names:
        return False
    try:
        files = os.listdir(folder)
    except OSError:
        return False
    for n in names:
        if _present(folder, n):
            continue
        token = _post_token(n)
        if not token or not any(f"_{token}_" in f or f"_{token}." in f for f in files):
            return False
    return True


def _carry_failures(folder, prev: dict, failed: list, keep_old: bool) -> tuple[list, int]:
    """The failed files a marker records after a run with ``failed``, and their ``rounds`` (runs in a row with the
    same failures; ``GIVE_UP_ROUNDS`` = given up).  ``keep_old``: the run looked at part of the listing only, so the
    earlier failures it did not fetch stay on record."""
    old = list(prev.get("failed") or ())
    prev_rounds = int(prev.get("rounds") or 0)
    rest = [n for n in old if n not in failed and not _present(folder, n)] if keep_old else []
    if not failed:
        return rest, (prev_rounds if rest else 0)
    same = bool(old) and set(failed[:MAX_MARKER_NAMES]) <= set(old)
    rounds = prev_rounds + 1 if same else 1
    if same and (prev.get("kind") == GAVEUP or prev_rounds >= GIVE_UP_ROUNDS):
        rounds = max(rounds, GIVE_UP_ROUNDS)
    return (failed + rest)[:MAX_MARKER_NAMES], rounds


def _keep(marker: IncompleteMarker, e: dict, names: list, rounds: int, limited: list, anon: list) -> None:
    """Keep the marker the run found, with its failed files / rounds / ``limited`` ranges brought up to date and a
    platform cap this run found on it (the exact old text when nothing changed)."""
    prev = e["prev"]
    kind = prev.get("kind") or INTERRUPTED
    cap = prev.get("cap", "") or ("" if kind == CAP else e["cap"])
    # v0.14 review (``finish_listing(rescope=)``): a kept interrupted marker's new reason
    reason = e["rescope"] if (e.get("rescope") and kind == INTERRUPTED) else prev.get("reason", "")
    if (names == list(prev.get("failed") or ()) and rounds == int(prev.get("rounds") or 0)
            and limited == list(prev.get("limited") or ()) and anon == list(prev.get("anon_limited") or ())
            and cap == prev.get("cap", "") and reason == prev.get("reason", "")):
        if e["prev_text"] is not None and marker.text() != e["prev_text"]:
            marker.write(e["prev_text"])
        return
    marker.set(reason, "" if kind == INTERRUPTED else kind, rounds, names, cap=cap,
               scope=prev.get("scope"), limited=limited, anon_limited=anon, **_rounds_of(prev))


def _note_outside(marker: IncompleteMarker, e: dict) -> None:
    """Someone else rewrote the marker while this task ran: 「允许重新下载」 in the library, or the scheduler / a worker
    for a run of another task it cut short (``is_outside_cut``).  That intent must survive this task's decision
    (``_decide`` applies it again)."""
    if e.get("outside") is not None:
        return
    now = marker.stamp()
    if now is None or now == e.get("seen"):
        return
    st = IncompleteMarker.parse(now[0])
    if st.get("kind") == ALLOWED or is_outside_cut(st.get("reason")):
        e["outside"] = st


def _pending(em) -> bool:
    """Files the task queued that have not reported yet: every queued file counts in ``add_total`` and ends in one
    ``file`` event, and ``finish_listing`` usually runs while the pool still downloads (test doubles: never)."""
    try:
        return int(em._total) > int(em.ok) + int(em.skip) + int(em.fail)
    except (AttributeError, TypeError, ValueError):
        return False


def _set_depth(e: dict, depth) -> None:
    """Record the depth an engine reported for the listing record ``e`` (the first one counts): a ``ListDepth``, or a
    number of posts (then without the new posts on top told apart)."""
    if depth is None or e.get("depth") is not None:
        return
    try:
        if isinstance(depth, ListDepth):
            e["depth"], e["listed"] = depth.value, depth.listed
        else:
            e["depth"] = e["listed"] = max(0, int(depth))
    except (TypeError, ValueError):
        pass


def _round_info(e: dict) -> dict:
    """``_next_rounds`` for the listing record ``e`` (the time of its first decision: the same result every time)."""
    key = (e.get("depth"), e.get("listed"))
    if e.get("rounds_for") != key:
        e["rounds_for"] = key
        e["rounds"] = _next_rounds(e["prev"] or {}, e.get("depth"), e.get("scan") or {}, e.setdefault("now", clock()),
                                   e.get("listed"))
    return e["rounds"]


def _say_rounds(em, e: dict) -> None:
    """Log what a counted round changed (once per task; ``gap_tail`` may have said the rest already)."""
    if not _counts(e.get("depth"), e.get("scan") or {}):
        return
    info, prev = e.get("rounds") or {}, e["prev"] or {}
    args = _rest_args(info)
    if info.get("recheck"):
        if e.get("told_rest"):
            return
        if int(prev.get("stuck") or 0) < STUCK_ROUNDS:
            em.warn(REST_NOTE.format(**args))
        else:
            em.log(REST_AGAIN_NOTE.format(**args))
    elif not info.get("stuck"):
        em.log(DEEPER_NOTE.format(**args))
    elif prev.get("depth") is None:
        em.log(FIRST_ROUND_NOTE.format(**args))
    elif int(info.get("stuck") or 0) > int(prev.get("stuck") or 0):
        em.log(ROUND_NOTE.format(**args))


def _decide(em, e: dict, final: bool = True) -> None:
    """Write the folder's marker for the listing record ``e`` and the task's failures so far (``final``: no download
    of the task is running any more; before that only an interrupted listing is written, see ``finish_listing``)."""
    folder, prev = e["folder"], e["prev"] or {}
    marker = IncompleteMarker(folder)
    failed = failed_names(em, folder)
    names: list[str] = []
    rounds = 0
    kind_prev = prev.get("kind")
    scan = e.get("scan") or {}
    rng = scan.get("range")
    partial = bool(e.get("partial"))
    covered = bool(scan.get("covered"))
    # this run listed all of its range: not an anonymous listing that ended at the platform cap (``cap``: the works
    # past it are what the cap makes a logged-in run fetch) - its range counts for anonymous runs only
    whole = bool(scan.get("logged_in")) or not e["cap"]
    # a cut-short marker records the range of the run that was killed (``scope``): a complete scan of a range that
    # includes it closed that gap, although this run stopped at its own limit too
    closes = bool(partial and kind_prev == INTERRUPTED and prev.get("scope") is not None and not prev.get("failed")
                  and scan.get("full") and whole and range_covers(rng, prev["scope"]))
    # v0.12: a run 「只补新内容」 left incremental (no full scan) stopped above what a gaveup / resting marker is about
    above = bool(scan) and not scan.get("full") and kind_prev in (GAVEUP, INTERRUPTED)
    # this run looked at part of what the marker is about: it stopped on purpose (「最多 N 条」 / 「日期范围」), or it
    # was an incremental check inside a range an earlier full scan covered (``plan_scan``) or above the gap (``above``)
    held = (partial or covered or above) and not closes
    # the platform cap this folder's anonymous listing is known to hit: found by this run, or kept from the last
    # marker by an anonymous run that could not list that far (``keep_cap``) or by a run that stopped on purpose
    # before its end (``partial``); a run with cookies that listed everything decides it anew
    prev_cap = prev.get("cap") or (prev.get("reason", "") if kind_prev == CAP else "")
    cap = e["cap"] or (prev_cap if (e["keep_cap"] or partial or covered) else "")
    limited, anon = list(prev.get("limited") or ()), list(prev.get("anon_limited") or ())
    if not whole and int(getattr(em, "ok", 0) or 0) > 0:
        # new works came in above the cap: works past it may be new ones no logged-in run has scanned
        limited = []
    ranged = False                          # a failed / gaveup marker keeps the ``limited`` ranges
    told = ""                               # what to say about the failures a kept marker records now
    cut: dict = {}                          # v0.12: the round fields of an interrupted marker (``_next_rounds``)
    if not e["complete"]:
        state, kind, reason = "interrupted", "", e["reason"]
        # v0.12: failed files stay on record with their rounds (give-up counting goes on, as for a cut-short run)
        names, rounds = _carry_failures(folder, prev, failed, keep_old=True)
        cut = _round_info(e)
    elif held and (kind_prev in (INTERRUPTED, SHORT, ALLOWED) or (kind_prev == CAP and not failed)):
        # the gap the marker records lies beyond what this run looked at, so the marker stays (for a run without
        # limits); this run's own failures are recorded on it: the next limited run scans its range again for them
        # (no ``limited`` range) until they are given up.  A cap folder's failures go to the branch below instead:
        # an anonymous run is never forced by the cap alone, only a ``failed`` marker makes it look again
        state = "keep"
        names, rounds = _carry_failures(folder, prev, failed, keep_old=True)
        if failed:
            told = FAILED if rounds < GIVE_UP_ROUNDS else GAVEUP
    elif failed:
        names, rounds = _carry_failures(folder, prev, failed, keep_old=held)
        kind = GAVEUP if rounds >= GIVE_UP_ROUNDS else FAILED
        if kind == GAVEUP and held:
            # given up inside this run's range: a later run inside it is not forced for them again (``limited``);
            # failures it did not look at (beyond its range) still get the full scan of a run without limits,
            # unless a given-up marker had given them up already
            ranged = True
            if scan.get("full") and rng is not None:
                limited, anon = (_with_range(limited, rng), anon) if whole else (limited, _with_range(anon, rng))
            if set(names) - set(failed) and kind_prev != GAVEUP:
                kind, told = FAILED, GAVEUP     # (what it retried is given up all the same: said so, see ``_keep``)
        state, reason = kind, f"{len(failed)} 个文件下载失败"
        if cap:
            reason += f"（{cap}）"            # the cap stays on record (抖音: the first logged-in run still scans all)
    elif held and prev and not _failures_resolved(folder, prev) and not (above and _names_back(folder, prev)):
        state = "keep"                      # a limited run proves nothing about what lies beyond its limit
        names, rounds = _carry_failures(folder, prev, [], keep_old=True)
    elif e["cap"]:
        state, kind, reason, rounds = CAP, CAP, e["cap"], 0
    elif e["short"]:
        same = prev.get("kind") in (SHORT, GAVEUP) and not prev.get("failed")
        rounds = int(prev.get("rounds") or 0) + 1 if same else 1
        kind = GAVEUP if rounds >= GIVE_UP_ROUNDS else SHORT
        state, reason = kind, e["short"]
    elif kind_prev == CAP and e["keep_cap"]:
        state = "keep"
        names, rounds = list(prev.get("failed") or ()), int(prev.get("rounds") or 0)
    elif cap:                                   # the failures are gone, the cap is still known: a plain cap marker
        state, kind, reason, rounds = CAP, CAP, cap, 0
    else:
        state = "clear"
    if not final and state != "interrupted":
        return                              # downloads still running: settle_listings decides once they are done
    if not is_dry_run():                    # a probe never writes into the download folder
        _note_outside(marker, e)
        if state == "clear":
            marker.clear()
        elif state == "keep":
            if told == FAILED:
                limited, anon = [], []      # its failures lie inside this range: the next limited run looks again
            elif scan.get("full") and held and rng is not None:   # this range is done: a run inside it is not forced
                limited, anon = (_with_range(limited, rng), anon) if whole else (limited, _with_range(anon, rng))
            _keep(marker, e, names, rounds, limited, anon)
        else:
            # the same cap found again: what logged-in limited runs covered stays covered (unless new works came in)
            again = (state == CAP and kind_prev == CAP) or ranged
            marker.set(reason, kind, rounds, names, cap=cap if kind in (FAILED, GAVEUP) else "",
                       limited=limited if again else (), anon_limited=anon if again else (), **cut)
        out = e.get("outside")
        if out is not None:
            _force_full_scan(folder, out.get("reason", ""), ALLOWED if out.get("kind") == ALLOWED else "",
                             scope=out.get("scope"))
        e["seen"] = marker.stamp()
    key = (state, tuple(names))
    if key == e["state"]:
        return                              # decided the same way before (settle after the engine)
    e["state"] = key
    if state == "interrupted":
        _say_rounds(em, e)
    said = told or state
    # a kept marker gives up only what this run looked at again (its other files still get a run without limits)
    gone = [n for n in names if n in failed] if told == GAVEUP else names
    shown = "、".join(gone[:20]) + (f" 等 {len(gone)} 个" if len(gone) > 20 else "")
    if said == FAILED and state == "keep" and _resting(prev):
        em.log(f"有 {len(names)} 个文件下载失败（{shown}）：下次更新会再试它们")
    elif said == FAILED:
        em.log(f"有 {len(names)} 个文件下载失败（{shown}）：下次运行将完整扫描一次以补齐")
    elif said == GAVEUP and gone:
        if kind_prev == GAVEUP or int(prev.get("rounds") or 0) >= GIVE_UP_ROUNDS:
            em.log(f"这些文件之前已多次下载失败，不再为它们强制完整扫描：{shown}")
        else:
            em.warn(f"以下 {len(gone)} 个文件连续 {rounds} 次扫描都下载失败，不再为它们强制完整扫描：{shown}")
    elif said == GAVEUP:
        em.log(f"列表连续 {rounds} 次都少于平台显示的总数，不再因此强制完整扫描")


class ListDepth:
    """How deep a newest-first listing got (v0.12 rounds): ``post(had)`` once for every post it listed (``had``: the
    post was there before this run - every wanted file of it was there (or was deleted from the library), or files of
    it failed in an earlier run (``failed_before``) -; False: its files are new; None: not known - outside the date
    range, no wanted files).  ``value`` = posts listed minus the new ones on its top (``had`` False before the first
    post that was there): new posts are no progress into the gap."""

    def __init__(self):
        self.listed = 0
        self.fresh = 0
        self._old = False

    def post(self, had: Optional[bool] = None) -> None:
        self.listed += 1
        if had:
            self._old = True
        elif had is False and not self._old:
            self.fresh += 1

    @staticmethod
    def had(n_files: int, n_existing: int, failed: bool = False) -> Optional[bool]:
        """``had`` of a post whose queue gave ``n_files`` files, ``n_existing`` of them there already (``failed``: the
        folder's marker names files of it that failed in an earlier run, ``failed_before``)."""
        return (n_existing >= n_files or bool(failed)) if n_files > 0 else None

    @property
    def value(self) -> int:
        return max(0, self.listed - self.fresh)


class ListedPostDepth:
    """Unique real listing records plus actual file decisions, in listing order.

    Unknown IDs make the depth unavailable. A record with no wanted file (date
    filter, media selection or missing metadata) remains had=None, never fresh.
    """
    def __init__(self):
        self._posts = {}
        self._unknown = False

    def post(self, ident):
        if ident is None or ident == "":
            self._unknown = True
            return
        self._posts.setdefault(str(ident), [0, 0])

    def file(self, ident, had):
        self.post(ident)
        if ident is not None and ident != "":
            record = self._posts[str(ident)]
            record[0] += 1
            record[1] += int(bool(had))

    def snapshot(self, em, folder):
        if self._unknown:
            return None
        depth = ListDepth()
        for ident, (files, existing) in self._posts.items():
            failed = existing < files and failed_before(em, folder, ident)
            depth.post(ListDepth.had(files, existing, failed))
        return depth


def finish_gdl_listing_cut(em, folder, reason, *, depth=None, message="", rate_limited=False, empty=False):
    """Shared real-runner/model cut closure; never infer depth from file totals."""
    if empty:
        if not isinstance(depth, ListDepth) or depth.listed <= 0:
            return False
        message = f"列表获取中断：已列出 {depth.listed} 个作品，尚无符合条件的文件，"
    elif not message:
        message = "列表获取中断（请求过于频繁）：已下载的文件保留，"
    em.warn(message + gap_tail(em, folder, depth))
    if rate_limited and not empty:
        cool = getattr(em, "rate_cut", None)
        if callable(cool):
            what = f"@{Path(folder).name}" if folder is not None else "列表"
            cool(f"{what}被限流截断")
    finish_listing(em, folder, complete=False, reason=reason, depth=depth)
    return True


def failed_before(em, folder, ident) -> bool:
    """v0.12: the marker this task's listing of ``folder`` started from (``plan_scan``) names a file of post ``ident``
    (``<date>_<ident>_…``) or the post itself as failed: an earlier run listed it, so it is an old post whose files are
    missing, no new one on top (``ListDepth.had``; else a post on top that keeps failing makes every listing look
    shallower than it got).  False without that record."""
    token = str(ident or "").strip()
    scan = _registry(em, "_og_scans").get(_norm_dir(folder)) if folder is not None and token else None
    if not scan:
        return False
    if "failed_before" not in scan:
        stamp = scan.get("stamp")
        scan["failed_before"] = tuple(IncompleteMarker.parse(stamp[0] if stamp else None).get("failed") or ())
    return any(n == token or f"_{token}_" in n or f"_{token}." in n for n in scan["failed_before"])


def open_gap(folder, logged_in: bool = False) -> bool:
    """The folder's marker records a gap a full scan is for: an interrupted listing (resting or not), or anything
    that forces a full scan (B站 records the depth of such a scan that risk control blocked, see bilibili_engine)."""
    if folder is None:
        return False
    st = IncompleteMarker(folder).read()
    return bool(st) and (st.get("kind") == INTERRUPTED or _forces(st, logged_in))


def gap_tail(em, folder, depth=None) -> str:
    """How the next runs fill the gap of a listing cut now (``depth``: as for ``finish_listing``, which the caller
    calls next): 「下次运行将完整扫描以补齐缺口」, or the date of the next forced full scan of a listing stuck at the
    same depth (then ``finish_listing`` does not say it again)."""
    if folder is None:
        return GAP_TAIL
    e = _listing(em, folder)
    e["complete"] = False                   # (the listing is cut: also if ``finish_listing`` never comes)
    _set_depth(e, depth)
    info = _round_info(e)
    if info.get("recheck"):
        e["told_rest"] = True
        return REST_TAIL.format(**_rest_args(info))
    return GAP_TAIL


def finish_listing(em: Emitter, folder, complete: bool, reason: str = "", *, cap: str = "", short: str = "",
                   keep_cap: bool = False, quiet_cap: bool = False, partial: bool = False, depth=None,
                   rescope: str = "") -> None:
    """Record the outcome of a profile listing: a complete one clears the marker, an interrupted
    one sets it and flags the task's ``done`` event as incomplete.

    v0.11:
    * files of this task that failed in ``folder`` keep the marker although the listing was complete (the next
      run scans everything once); when the same files fail in ``GIVE_UP_ROUNDS`` runs in a row the marker turns
      into ``gaveup`` (no forced scan any more) and their names are logged.  The worker calls
      ``settle_listings`` after the engine, so downloads still running at this point are counted too.  While
      files of the task are still downloading, only an interrupted listing is written at once; every other decision
      waits for ``settle_listings``, so a run killed before its downloads ended keeps the marker it started with.
    * a run limited by 「最多 N 条」 / 「日期范围」 that gives up failures inside its range records that range
      (``limited``: not forced again for them); failed files it did not look at keep the marker ``failed`` (not
      those a ``gaveup`` marker gave up already).
    * ``cap`` (reason): an anonymous listing stopped at a platform cap -> task flagged incomplete, marker
      ``cap`` (only a run with the user's cookies scans everything because of it).  With failed files the marker
      is ``failed`` / ``gaveup`` and its reason names the cap as well.
    * ``short`` (reason): the complete listing is clearly shorter than the platform's own total -> task
      flagged incomplete, one more full scan (twice in a row -> ``gaveup``).
    * ``keep_cap``: a ``cap`` marker stays (an anonymous run that could not list further anyway).
    * ``quiet_cap``: the cap is no shortcoming of this task (抖音's anonymous limit): the marker is decided the
      same way, the task is not flagged incomplete.
    * ``partial``: the listing stopped on purpose before its end (「最多 N 条」 reached, a date range skipped or
      stopped at works): it never looked past that point, so it cannot clear an interrupted / short / cap marker
      (kept, with this run's failures on it) nor a ``failed`` one whose files are still missing.  When the run
      scanned its range completely (``plan_scan``: forced, or 「只补新内容」 off) the marker records that range
      (``limited``): a later run inside it is not forced again; a run without limits still is.  A cut-short
      marker whose ``scope`` such a scan covered is closed by it.
    * a marker someone else wrote while the task ran (「允许重新下载」, a run of another task the scheduler cut short)
      is applied again on top of this task's decision.

    v0.12: ``depth`` (with ``complete=False``): the platform cut the listing there - a ``ListDepth`` (new posts on
    top told apart) or a number of posts.  In a full scan (forced, or 「只补新内容」 off) it is one round
    (``_next_rounds``): a listing that got no deeper in ``STUCK_ROUNDS`` rounds is forced every ``RECHECK_DAYS`` days
    only.  Without a depth the marker keeps what it recorded about rounds and the next run is forced.  An incremental
    run (no full scan) keeps a ``gaveup`` marker (unless what it names is back on disk) and a resting one (it did not
    look at what they are about).  The failed files of an interrupted run stay on the marker with their rounds.

    v0.14 review ``rescope`` (YouTube, with ``partial``): the reason an ``interrupted`` marker this run keeps gets
    instead of its own - a run of one tab of a channel closed that tab's cut, the cut of another tab stays."""
    flag = reason if not complete else ((cap if not quiet_cap else "") or short)
    if folder is None:
        if not complete or flag:
            _mark(em, flag or reason)
        return
    e = _listing(em, folder)
    if not complete:
        e["complete"] = False
        e["reason"] = e["reason"] or reason
        _set_depth(e, depth)
    e["cap"] = cap or e["cap"]
    e["short"] = short or e["short"]
    e["keep_cap"] = e["keep_cap"] or keep_cap
    e["partial"] = e.get("partial", False) or bool(partial)
    if rescope:
        e["rescope"] = " ".join(str(rescope).split())
    if not complete or flag:
        _mark(em, flag or reason)
    _decide(em, e, final=not _pending(em))


CUT_SHORT_REASON = "上次运行被中断（取消 / 暂停 / 下载进程无响应 / 退出程序）"
# v0.12: a run this machine's problem stopped (``LocalError``); the worker writes it with ``mark_cut_short``
LOCAL_CUT_REASON = "上次运行因本机问题中断（磁盘空间不足 / 下载目录不可用 / 网络不可用）"
ALLOWED_REASON = "「允许重新下载」了之前删除的作品"


def is_outside_cut(reason) -> bool:
    """The marker reason of a run cut short from outside the listing: the scheduler's ``CUT_SHORT_REASON`` or this
    machine's ``LOCAL_CUT_REASON`` (never the platform's fault)."""
    return " ".join(str(reason or "").split()) in (CUT_SHORT_REASON, LOCAL_CUT_REASON)


def _force_full_scan(folder, reason: str, kind: str = "", scope=None) -> bool:
    """Make the next run of any task for ``folder`` scan everything once (``scope``: only the range of the run that
    left the gap, see ``mark_cut_short``).  What the marker records stays: failed files with their rounds (give-up
    counting goes on), a known platform cap (``cap:`` line; also v0.10's one-line 抖音 marker); ranges limited runs
    covered (``limited``) go - the new gap may lie inside them.  A marker that already forces the same scan for
    everyone is left alone, except by 「允许重新下载」 (always written, so a task running right now notices it, see
    ``_decide``).  True when the marker was written.  v0.12: the round fields stay (no round counted, none reset),
    only a resting marker's ``recheck`` goes: the next run scans everything."""
    if is_dry_run() or not Path(folder).is_dir():
        return False
    m = IncompleteMarker(folder)
    st = m.read()
    k = st.get("kind")
    names, rounds = list(st.get("failed") or ()), int(st.get("rounds") or 0)
    cap = st.get("cap") or (st.get("reason", "") if k == CAP else "")
    # YouTube's tab-specific gaps do not force unrelated tabs to scan.  A new external interruption is global:
    # replace that narrower reason, even when the existing marker otherwise already forces a scan.
    youtube_tab_cut = re.search(r"YouTube 列表(?:获取中断|数据不完整|翻页循环)（(?:视频|Shorts|直播回放|播放列表) 约?第 \d+ 个",
                                str(st.get("reason") or ""))
    if k == INTERRUPTED and youtube_tab_cut and is_outside_cut(reason):
        m.set(reason, rounds=rounds, failed=names, cap=cap, scope=_wider(st.get("scope"), scope),
              **_rounds_of(st, recheck=False))
        return True
    if k in (INTERRUPTED, SHORT, ALLOWED) and kind != ALLOWED:
        merged = _wider(st.get("scope"), scope) if k == INTERRUPTED else None
        if (merged == st.get("scope") and not st.get("limited") and not st.get("anon_limited")
                and not _resting(st)):
            return False                    # already makes every run scan everything it covers
        m.set(st.get("reason", ""), "" if k == INTERRUPTED else k, rounds, names, cap=cap, scope=merged,
              **_rounds_of(st, recheck=False))
        return True
    if kind == ALLOWED:
        scope = None                        # allowed works may lie anywhere in the listing
    m.set(reason, kind, rounds if names else 0, names, cap=cap, scope=scope, **_rounds_of(st, recheck=False))
    return True


def mark_cut_short(folder, reason: str = CUT_SHORT_REASON, options=None) -> bool:
    """The scheduler killed a run that had saved new files in ``folder`` (取消 / 暂停 / the watchdog / exit): the next
    incremental run would stop right at those files and never come back for the older posts, whatever task it is (a
    new subscription update too, not only 重试 / 继续 of the killed one).  An ``interrupted`` marker makes it scan
    everything once.  ``options``: the killed run's options - its 「日期范围」 bounds the gap (``scope``), so a later
    run that scans that range completely closes it; its 「最多 N 条」 does not (new works push the gap past the newest
    N before the next run).  Returns True when the marker was written."""
    rng = run_range(options) if options is not None else None
    return _force_full_scan(folder, reason, scope=(0, rng[1], rng[2]) if rng and (rng[1] or rng[2]) else None)


def mark_allowed(folder) -> bool:
    """「允许重新下载」 took works of ``folder`` off its deleted-works record: they may lie far below the point where
    「只补新内容」 stops, so the next run scans everything once (``allowed``; a complete listing clears it)."""
    return _force_full_scan(folder, ALLOWED_REASON, ALLOWED)


def settle_listings(em) -> None:
    """Decide every listing marker of the task again with the final failure list (worker, after the engine
    returned: files that were still downloading when the engine called ``finish_listing`` count now)."""
    for e in list((getattr(em, "_og_listings", None) or {}).values()):
        try:
            _decide(em, e)
        except Exception:  # noqa: BLE001  (a marker must never fail the task)
            pass


def listing_short(listed, total) -> bool:
    """A complete listing with clearly fewer entries than the platform's own total (a few hidden / deleted
    posts are normal: at least 3 missing and at least 2 %)."""
    try:
        listed, total = int(listed), int(total)
    except (TypeError, ValueError):
        return False
    if total <= 0 or listed < 0:
        return False
    gap = total - listed
    return gap >= 3 and gap * 50 >= total


def check_count(em, listed, total, what: str = "个作品", label: str = "") -> bool:
    """Log 「列出 N / 共 M」 for a listing that ran to its natural end; True when it is clearly short."""
    try:
        listed, total = int(listed), int(total)
    except (TypeError, ValueError):
        return False
    if total <= 0:
        return False
    em.log(f"{label}列出 {listed} / 共 {total} {what}")
    return listing_short(listed, total)


# What a listing request may raise besides EngineError (v0.11): network errors (``requests`` exceptions are
# OSErrors) and unexpected API data (KeyError / TypeError / ValueError, 「接口已变化」 RuntimeErrors).
LISTING_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError)


def listing_interrupted(em: Emitter, folder, err: Exception, n_posts: int, what: str = "列表", depth=None, *,
                        seen_posts: int = 0) -> None:
    """A listing stopped early because of ``err`` (rate limit / API failure).

    Nothing downloaded yet -> re-raise as the matching ``EngineError`` (the scheduler retries or
    cools the platform down). Otherwise finish the task but mark it incomplete so the next
    incremental run does a full scan.  ``err`` may be any exception (``as_engine_error`` classifies it).
    v0.12: this machine's problem (``local_error``: a full disk / a network that is down, also an engine's own
    TRANSIENT / RATE_LIMITED error with such a text) is re-raised as a ``LocalError`` whatever ``n_posts``, without a
    marker: it says nothing about the listing (微博 / Instagram catch EngineErrors in ``except LISTING_ERRORS`` too;
    the worker records the gap).  ``depth``: see ``finish_listing`` (the platform cut the listing there).
    v0.13: a rate limit (RATE_LIMITED) that cut a listing with works also tells the scheduler at once
    (``Emitter.rate_cut``; skipped for an emitter without it): the platform cools down as for a rate-limit wait, so the
    next task of it does not run into the same limit right away.
    """
    e = as_engine_error(err)
    local = local_error(e)
    if local is not None:
        raise local
    if n_posts <= 0:
        if seen_posts > 0 and isinstance(depth, ListDepth) and depth.listed > 0:
            em.warn(f"{what}获取中断（{err}）：已列出 {seen_posts} 个帖子，尚无符合条件的文件，"
                    + gap_tail(em, folder, depth))
            finish_listing(em, folder, complete=False, reason=f"{e.kind.value}: {err}", depth=depth)
        raise e
    msg = f"{what}获取中断（{err}）：已下载的 {n_posts} 个作品保留，{gap_tail(em, folder, depth)}"
    em.warn(msg)
    if e.kind == ErrorKind.RATE_LIMITED:
        cut = getattr(em, "rate_cut", None)     # (test doubles may not implement it)
        if callable(cut):
            cut(f"{what}被限流截断")
    finish_listing(em, folder, complete=False, reason=f"{e.kind.value}: {err}", depth=depth)


def local_error(err: BaseException) -> Optional[LocalError]:
    """``err`` as this machine's problem, else None: a ``LocalError`` as it is; a plain exception or an engine's own
    TRANSIENT / RATE_LIMITED error whose text (or cause) says the disk is full / the network is down
    (``core.errors.local_kind``) -> a ``DiskFullError`` / ``NetworkDownError`` with that text, ``err`` its cause."""
    if isinstance(err, LocalError):
        return err
    if not isinstance(err, Exception) or isinstance(err, _base.NeedLogin):
        return None
    if isinstance(err, EngineError) and err.kind not in (ErrorKind.TRANSIENT, ErrorKind.RATE_LIMITED):
        return None
    what = local_kind(err)
    if not what:
        return None
    text = str(err)
    if not isinstance(err, EngineError) and type(err) is not RuntimeError and not text.startswith(type(err).__name__):
        text = f"{type(err).__name__}: {err}"
    e = (DiskFullError if what == "disk" else NetworkDownError)(text)
    e.__cause__ = err
    return e


def request_error(err: BaseException, what: str = "") -> EngineError:
    """A request that failed on the way (no connection, a name that does not resolve, a time-out): ``what`` and the
    original text, as a ``NetworkDownError`` / ``DiskFullError`` when it is this machine's problem, else a
    ``TransientError`` (never a rate limit: the platform said nothing); ``err`` is the cause."""
    base = f"{type(err).__name__}: {err}"
    text = f"{what}（{base}）" if what else base
    k = local_kind(err)
    e: EngineError = DiskFullError(text) if k == "disk" else NetworkDownError(text) if k == "net" else \
        TransientError(text)
    e.__cause__ = err
    return e


def as_engine_error(err: Exception) -> EngineError:
    """Wrap a third-party / plain exception into an ``EngineError`` by its message.  v0.12: a full disk / a network
    that is down (``core.errors.local_kind``, also through ``__cause__`` / ``__context__``) becomes a
    ``DiskFullError`` / ``NetworkDownError`` with the original text; the original is the ``__cause__``."""
    if isinstance(err, EngineError):
        return err
    from ..core.errors import classify_message

    text = f"{type(err).__name__}: {err}" if not str(err).startswith(type(err).__name__) else str(err)
    what = local_kind(err)
    if what:
        e: EngineError = (DiskFullError if what == "disk" else NetworkDownError)(text)
    else:
        kind = classify_message(str(err))
        cls = {ErrorKind.PERMANENT: PermanentError, ErrorKind.RATE_LIMITED: RateLimitedError,
               ErrorKind.NEED_LOGIN: NeedLogin, ErrorKind.UNSUPPORTED: UnsupportedError}.get(kind, TransientError)
        e = cls(text)
    e.__cause__ = err
    return e


# ---------------------------------------------------------------- per-item fault tolerance
@contextmanager
def guard(em: Emitter, ident, reraise: tuple = ()) -> Iterator[None]:
    """Wrap the handling of one post: an unexpected error is logged as
    ``跳过异常作品 <id>: <err>`` and the listing continues. ``EngineError`` (rate limit, need
    login, ...), ``KeyboardInterrupt`` and the classes in ``reraise`` still propagate because
    they concern the whole profile, not the one item.  v0.11: the skipped post counts as one failed
    file (path = its id), so the task shows 「失败 N」 and the listing keeps its marker; it is announced
    (``add_total``) like every file, so ``finish_listing`` still tells the downloads that are running.  v0.12: a full
    disk / a network that is down (``local_error``) is no failure of the post: raised as a ``LocalError``."""
    try:
        yield
    except (EngineError, _base.NeedLogin, KeyboardInterrupt):
        raise
    except reraise:
        raise
    except Exception as e:  # noqa: BLE001
        local = local_error(e)
        if local is not None:
            raise local from e
        em.warn(f"跳过异常作品 {ident}: {type(e).__name__}: {e}")
        add = getattr(em, "add_total", None)    # (test doubles may not implement it)
        if callable(add):
            add(1)
        em.file("fail", str(ident), f"跳过异常作品：{type(e).__name__}: {e}")


# ---------------------------------------------------------------- DASH + ffmpeg
def merge_streams(ffmpeg: Optional[str], inputs: list, final, em: Optional[Emitter] = None,
                  timeout: float = 900) -> None:
    """Mux ``inputs`` (video, audio, ...) into ``final`` with ``-c copy`` (one ffmpeg call)."""
    if not ffmpeg:
        raise RuntimeError("缺少 ffmpeg，无法合并音视频")
    final = Path(final)
    out = final.with_name(final.name + ".temp")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    for p in inputs:
        cmd += ["-i", str(p)]
    for i in range(len(inputs)):
        cmd += ["-map", str(i)]
    cmd += ["-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(out)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=flags)
        if p.returncode != 0 or not file_exists(out):
            raise RuntimeError("ffmpeg 合并失败: " + p.stderr.decode("utf-8", "replace")[-300:].strip())
        from ..core import durable

        durable._replace(out, final, retries=durable.BACKGROUND_RETRIES, max_wait=durable.BACKGROUND_MAX_WAIT)
        if em is not None:
            em.log(f"[Merger] 已合并为 {final.name}", "debug")
    finally:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass


def download_dash(dl: MediaDownloader, ffmpeg: Optional[str], video_url, audio_url, path,
                  headers: Optional[dict] = None, sizes: Optional[tuple] = None) -> None:
    """Fetch a DASH video stream (+ optional audio stream) through ``MediaDownloader.fetch``
    (resume / chunks / mirrors / speed limit) and merge them into ``path``. Raises on failure;
    the caller does the ``em.file`` accounting.  ``sizes`` = (video bytes, audio bytes) when the
    manifest tells them: over ``max_file_mb`` together -> ``TooLarge`` before anything is fetched
    (each stream's Content-Length is checked by ``fetch`` as well)."""
    path = Path(path)
    if getattr(dl, "max_bytes", 0):
        # the merged file = video + audio: decide on the pair before either stream is fetched
        dl.check_size(dash_size(dl, video_url, audio_url, headers, sizes))
    path.parent.mkdir(parents=True, exist_ok=True)
    vtmp = path.with_name(path.stem + ".fv.m4v")
    atmp = path.with_name(path.stem + ".fa.m4a")
    tmps = [vtmp]
    try:
        if not audio_url:
            from ..core import durable

            dl.fetch(video_url, vtmp, headers)
            durable._replace(vtmp, path, retries=durable.BACKGROUND_RETRIES, max_wait=durable.BACKGROUND_MAX_WAIT)
            return
        if not ffmpeg or not os.path.exists(ffmpeg):
            raise RuntimeError("缺少 ffmpeg，无法合并音视频")
        tmps.append(atmp)
        # The video stream is fetched on a plain thread, NOT via dl.pool.submit: this function runs
        # inside a pool job, and once the engine has called dl.wait() (pool.shutdown) a nested submit
        # raises "cannot schedule new futures after shutdown" - which used to make every late DASH job
        # silently fall back to the low-quality progressive file (seen in the v0.7 soak run).
        err: list[BaseException] = []

        def _video():
            try:
                dl.fetch(video_url, vtmp, headers)
            except BaseException as e:  # noqa: BLE001 - re-raised in the caller
                err.append(e)

        t = threading.Thread(target=_video, name="og-dash-video", daemon=True)
        t.start()
        try:
            dl.fetch(audio_url, atmp, headers)
        finally:
            # join on EVERY path (audit E1): an audio failure (expired URL -> 403 is common) used to
            # return at once while the video thread kept writing .fv.m4v in the background - outside the
            # task's lifetime and past the ``finally`` below, which then could not remove the temp file
            t.join()
        if err:
            raise err[0]
        merge_streams(ffmpeg, [vtmp, atmp], path, dl.em)
    finally:
        for t in tmps:
            try:
                t.unlink(missing_ok=True)
            except OSError:
                pass


def dash_size(dl: MediaDownloader, video_url, audio_url, headers: Optional[dict] = None,
              sizes: Optional[tuple] = None) -> Optional[int]:
    """Known size of a DASH pair (manifest sizes, else probed - used by dry-run for the size cap)."""
    vsize, asize = (tuple(sizes or ()) + (None, None))[:2]
    if not vsize:
        vsize = dl.probe_size(video_url, headers)
    if audio_url and not asize:
        asize = dl.probe_size(audio_url, headers)
    if not vsize or (audio_url and not asize):
        return None
    return int(vsize) + int(asize or 0)


def dash_job(dl: MediaDownloader, ffmpeg: Optional[str], video_url, audio_url, fallback_url, path,
             headers: Optional[dict] = None, ok_msg: str = "", sizes: Optional[tuple] = None) -> None:
    """Pool job: DASH mux, else the progressive ``fallback_url``; reports one em.file event.
    Submit with ``dl.submit(dash_job, dl, ...)`` so totals are counted.  A pair over ``max_file_mb``
    is reported as ``skip`` "超过大小上限 N MB" (no fallback: the progressive file is the same video)."""
    em = dl.em
    path = Path(path)
    reason = existing_reason(path)
    if reason:
        report_existing_skip(em, path, reason)
        return
    if is_dry_run():
        if getattr(dl, "max_bytes", 0) and dl.too_big(dash_size(dl, video_url, audio_url, headers, sizes)):
            em.file("skip", str(path), cap_message(dl.spec))
            return
        report_planned(em, path, exists=False)   # plan the merged file; fetch nothing, create no dir
        return
    err: Optional[Exception] = None
    try:
        if sizes:
            download_dash(dl, ffmpeg, video_url, audio_url, path, headers, sizes=sizes)
        else:
            download_dash(dl, ffmpeg, video_url, audio_url, path, headers)
        em.file("ok", str(path), ok_msg)
        return
    except TooLarge as e:
        em.file("skip", str(path), str(e))
        return
    except Exception as e:  # noqa: BLE001
        err = e
    if fallback_url:
        em.warn(f"高清视频合并失败（{err}），改下载普通画质: {path.name}")
        try:
            dl.fetch(fallback_url, path, headers)
            em.file("ok", str(path))
            return
        except Exception as e:  # noqa: BLE001
            err = e
    em.file("fail", str(path), f"{type(err).__name__}: {err}")

"""How a task looks in the lists (v0.16 contract C6): its display status, the progress bar's mode / value / text and
what a queued row waits for.  Pure Python and read-only: it never changes ``st.status`` / ``st.message`` /
``progress()`` / ``display_progress()``, so tasks.json, the archive and the behaviour-diff gate see no difference.

Display statuses: the scheduler's statuses plus 获取中 (``FETCHING``: running, nothing found yet), 不完整
(``INCOMPLETE``: DONE but the listing was cut short) and 部分失败 (``PARTIAL``: DONE with failed files); a DONE task
whose login stopped working half-way shows 需要登录 / 需要验证.

The bar (``progress_mode``):

* ``ratio``  the share is known in advance: a single work, a BT task (bytes), a listing that settled
  (``TaskState.listing_settled``);
* ``count``  a listing before it settled: gallery-dl and the own engines add 1 to the total for each file they find,
  so while it runs the total is about 「done + downloading」 and a ratio would sit near 100 % for hours - the bar
  is a moving slider and the text the number of files (「1,830 个文件 · 列表读取中」);
* ``busy``   running, no total and no file yet (「获取中…」);
* ``idle``   queued;  ``final``   ended (also paused / cancelled / waiting for a login).
"""
from __future__ import annotations

import time
from urllib.parse import unquote, urlsplit
from typing import Optional

from . import platforms as _platforms
from .task_state import CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, QUEUED, RUNNING

FETCHING = "fetching"
INCOMPLETE = "incomplete"
PARTIAL = "partial"

LABELS = {QUEUED: "排队中", RUNNING: "下载中", FETCHING: "获取中", DONE: "完成", INCOMPLETE: "不完整",
          PARTIAL: "部分失败", FAILED: "失败", NEED_LOGIN: "需要登录", NEED_VERIFY: "需要验证", PAUSED: "已暂停",
          CANCELED: "已取消"}
# 需要处理: what the user has to look at
ACTION_STATUSES = frozenset({FAILED, NEED_LOGIN, NEED_VERIFY, INCOMPLETE, PARTIAL})
# link kinds whose total grows while they run (a share short link counts as what it resolved to)
LISTING_KINDS = frozenset({"profile", "collection", "playlist", "channel", "list", "search"})
MODES = ("ratio", "count", "busy", "idle", "final")


def site_domain(st) -> str:
    """A sites task's public domain; malformed links have no domain."""
    if getattr(getattr(st, "spec", None), "platform", "") != "sites":
        return ""
    from .sites import registrable_domain

    try:
        raw = st.spec.url
        return registrable_domain(urlsplit(raw if "://" in raw else "https://" + raw).hostname or "")
    except (ValueError, AttributeError):
        return ""


def platform_text(st) -> str:
    return site_domain(st) or _platforms.label(st.spec.platform)


def site_target(st) -> str:
    """The meaningful last path segment before a sites task discovers its author folder."""
    try:
        raw = st.spec.url
        path = urlsplit(raw if "://" in raw else "https://" + raw).path.rstrip("/")
        return "/" + unquote(path.rsplit("/", 1)[-1]) if path else "/"
    except (ValueError, AttributeError):
        return "其他网站"

FETCHING_TEXT = "获取中…"
COUNT_TEXT = "{n} 个文件 · 列表读取中"
FILES_TEXT = "{n} 个文件"
# what a queued row waits for (Scheduler.platform_block); times are clock times
WAIT_TEXTS = {
    "paused": "已暂停本平台",
    "held": "等待验证：在「登录管理」里完成 {label} 的验证后继续",
    "cooldown": "冷却至 {clock}",
    "rest": "休息至 {clock}",
    "window": "等待下载时段 {start}–{end}",
    "full": "等待中：{label} 同时只下 {limit} 个",
}
WAIT_FALLBACKS = {"cooldown": "冷却中", "rest": "休息中", "window": "等待下载时段",
                  "full": "等待中：{label} 正在下载的任务已满"}
RETRY_TEXT = "自动重试于 {clock}"


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _files(st) -> int:
    """Files found so far (the total grows with them)."""
    done = _int(getattr(st, "ok", 0)) + _int(getattr(st, "skip", 0)) + _int(getattr(st, "fail", 0))
    return max(_int(getattr(st, "total", 0)), done)


def _xfer_total(st) -> int:
    return _int(getattr(st, "xfer_total", 0))


def _is_long(st) -> bool:
    try:
        return _platforms.info(st.spec.platform).long
    except (AttributeError, KeyError):
        return False


def is_listing(st) -> bool:
    """A listing task (``LISTING_KINDS``; a short link by what it resolved to)."""
    try:
        kind = getattr(st, "resolved_kind", "") or st.spec.kind
    except AttributeError:
        return False
    return str(kind or "") in LISTING_KINDS


def _login_problem(st) -> str:
    lp = getattr(st, "login_problem", None)
    if isinstance(lp, str):
        return lp
    status = getattr(st, "status", "")
    if status in (NEED_LOGIN, NEED_VERIFY):
        return status
    kind = getattr(st, "error_kind", "")
    return kind if status == DONE and kind in (NEED_LOGIN, NEED_VERIFY) else ""


def _fetching(st) -> bool:
    """Running and nothing known yet: no total and no file (a BT task: no size yet)."""
    if getattr(st, "status", "") != RUNNING:
        return False
    if _is_long(st):
        return _xfer_total(st) <= 0 and _files(st) == 0
    return _files(st) == 0


def display_status(st) -> str:
    """The status the lists show (module docstring); the scheduler's status for everything else."""
    status = getattr(st, "status", "")
    if status == DONE:
        lp = _login_problem(st)
        if lp:
            return lp
        if getattr(st, "incomplete", False):
            return INCOMPLETE
        if _int(getattr(st, "fail", 0)) > 0:
            return PARTIAL
        return DONE
    if status == RUNNING and _fetching(st):
        return FETCHING
    return status


def label(st) -> str:
    """The display status as text (「不完整」 ...)."""
    s = display_status(st)
    return LABELS.get(s, s)


def needs_action(st) -> bool:
    """需要处理: failed, waiting for a login / a verification, incomplete or partly failed."""
    return display_status(st) in ACTION_STATUSES


def _ratio_known(st) -> bool:
    return _xfer_total(st) > 0 or not is_listing(st) or bool(getattr(st, "listing_settled", False))


def progress_mode(st) -> str:
    """'ratio' | 'count' | 'busy' | 'idle' | 'final' (module docstring)."""
    status = getattr(st, "status", "")
    if status == QUEUED:
        return "idle"
    if status != RUNNING:
        return "final"
    if _fetching(st):
        return "busy"
    return "ratio" if _ratio_known(st) else "count"


def _bar(st) -> float:
    fn = getattr(st, "display_progress", None)
    try:
        v = float(fn() if callable(fn) else st.progress())
    except (TypeError, ValueError, AttributeError):
        v = 0.0
    return min(1.0, max(0.0, v))


def _share_ok(st) -> float:
    ok = _int(getattr(st, "ok", 0)) + _int(getattr(st, "skip", 0))
    n = ok + _int(getattr(st, "fail", 0))
    return ok / n if n > 0 else 1.0


def progress_value(st) -> Optional[float]:
    """0.0 - 1.0 for the bar; None in count / busy mode (no share to draw).  Ended: DONE 1.0 (部分失败: the share of
    the files that did not fail); otherwise how far it got, 0.0 for a listing that never settled."""
    mode = progress_mode(st)
    if mode in ("count", "busy"):
        return None
    if mode == "idle":
        return 0.0
    if mode == "ratio":
        return _bar(st)
    if getattr(st, "status", "") == DONE:
        return _share_ok(st) if display_status(st) == PARTIAL else 1.0
    return _bar(st) if _ratio_known(st) else 0.0


def _pct(v: float, running: bool) -> str:
    n = int(v * 100 + 1e-9)
    return f"{min(n, 99) if running else n}%"


def progress_text(st) -> str:
    """「63%」 / 「1,830 个文件 · 列表读取中」 / 「获取中…」; '' while queued.  A running ratio stays below 100 %."""
    mode = progress_mode(st)
    if mode == "idle":
        return ""
    if mode == "busy":
        return FETCHING_TEXT
    if mode == "count":
        return COUNT_TEXT.format(n=f"{_files(st):,}")
    v = progress_value(st) or 0.0
    if mode == "ratio":
        return _pct(v, True)
    if getattr(st, "status", "") == DONE or _ratio_known(st):
        return _pct(v, False)
    n = _files(st)
    return FILES_TEXT.format(n=f"{n:,}") if n else ""


def clock_text(t: float, now: Optional[float] = None) -> str:
    """「14:32」 today, 「明天 02:10」, else 「11-14 09:00」 (local time)."""
    now = time.time() if now is None else now
    a, b = time.localtime(t), time.localtime(now)
    hm = time.strftime("%H:%M", a)
    if (a.tm_year, a.tm_yday) == (b.tm_year, b.tm_yday):
        return hm
    tomorrow = time.localtime(now + 86400)
    if (a.tm_year, a.tm_yday) == (tomorrow.tm_year, tomorrow.tm_yday):
        return f"明天 {hm}"
    return time.strftime("%m-%d %H:%M", a)


def wait_text(st, block: str, until: Optional[float], *, now: Optional[float] = None, limit: Optional[int] = None,
              window: Optional[tuple] = None) -> str:
    """What a queued row waits for, from ``Scheduler.platform_block`` / ``platform_until`` of its platform:
    「等待中：Instagram 同时只下 1 个」(``limit``: the platform's limit) / 「冷却至 14:32」 / 「休息至 14:32」 /
    「已暂停本平台」 / 「等待下载时段 02:00–07:00」 (``window``: (start, end)) / 「等待验证：…」; with no block, an
    automatic retry's wait (「自动重试于 14:32」).  '' for a task that is not queued or waits for nothing.  Display
    only: never written into ``st.message``."""
    if getattr(st, "status", "") != QUEUED:
        return ""
    now = time.time() if now is None else now
    name = _platforms.label(getattr(getattr(st, "spec", None), "platform", ""))
    if not block:
        nb = getattr(st, "not_before", 0.0) or 0.0
        try:
            nb = float(nb)
        except (TypeError, ValueError):
            nb = 0.0
        return RETRY_TEXT.format(clock=clock_text(nb, now)) if nb > now else ""
    if block in ("cooldown", "rest"):
        if until and until > now:
            return WAIT_TEXTS[block].format(clock=clock_text(until, now))
        return WAIT_FALLBACKS[block]
    if block == "window":
        if window and len(window) == 2:
            return WAIT_TEXTS["window"].format(start=window[0], end=window[1])
        return WAIT_FALLBACKS["window"]
    if block == "full":
        if limit:
            return WAIT_TEXTS["full"].format(label=name, limit=int(limit))
        return WAIT_FALLBACKS["full"].format(label=name)
    tmpl = WAIT_TEXTS.get(block)
    return tmpl.format(label=name) if tmpl else ""


# v0.17: what 「重试失败」 queues again by default.  Kept: network, rate limits, this machine, a lost worker, unknown
# causes; a 需要登录 whose platform carries a login now; a 需要验证 whose hold is lifted.  Skipped (with a reason key):
# permanent failures (private / deleted / unsupported), an unsolved verification, a soft block while its platform
# still cools down, a 需要登录 whose platform has no login.
RETRY_SKIP_LABELS = {"private": "私密", "deleted": "已删除", "unsupported": "不支持", "verify": "待验证",
                     "soft_block": "冷却中", "login": "需要登录", "manual": "需手动处理"}
RETRY_STATUS_SET = frozenset({FAILED, NEED_LOGIN, NEED_VERIFY})


def retry_skip(st, logged_in: bool, *, held: bool = False, cooling: bool = False) -> str:
    """Why 「重试失败」 leaves ``st`` alone by default: a key of ``RETRY_SKIP_LABELS``, '' = queue it again (also for
    a task that is not failed at all: :func:`retryable` checks the status).  ``logged_in``: its platform carries a
    login now; ``held``: its platform has a verification hold; ``cooling``: its platform cools down now."""
    status = getattr(st, "status", "")
    kind = str(getattr(st, "error_kind", "") or "")
    reason = str(getattr(st, "error_reason", "") or "")
    if status == NEED_VERIFY or kind == NEED_VERIFY or reason == "challenge":
        return "verify" if held else ""
    if status == NEED_LOGIN or kind == NEED_LOGIN:
        return "" if logged_in else "login"
    if kind == "unsupported":
        return "unsupported"
    if kind == "permanent":
        return reason if reason in ("private", "deleted") else "manual"
    if reason == "soft_block" and cooling:
        return "soft_block"
    return ""


def retryable(st, logged_in: bool, *, held: bool = False, cooling: bool = False) -> bool:
    """「重试失败」 queues ``st`` again by default (failed / 需要登录 / 需要验证 and nothing in :func:`retry_skip`)."""
    if getattr(st, "status", "") not in RETRY_STATUS_SET:
        return False
    return not retry_skip(st, logged_in, held=held, cooling=cooling)

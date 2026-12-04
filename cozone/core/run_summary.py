"""The summary of one run of downloads (v0.17): one notice and one balloon when what was started by hand is over.

A *run* starts when a task added by hand starts downloading and lasts while something of it can still go on by itself:
a task running, or a queued one that starts once a wait ends (its platform full, cooling down, resting, outside the
download window, its own retry wait).  It is over when nothing runs and the queued ones left wait for the user (queue
paused, platform paused, a verification hold, a full disk / missing drive) - for RUN_QUIET_S in a row.  Only tasks added
by hand count: an automatic subscription update and the bulk queue have their own notices.

:class:`RunTracker` is pure (no Qt, the time is passed in): the main window calls :meth:`RunTracker.observe` once a
second with the scheduler's tasks and ``platform_states()``.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from . import platforms as _platforms
from . import task_display as TD
from .task_state import CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, QUEUED, RUNNING, priority_tier

RUN_QUIET_S = 5.0                 # nothing can go on by itself this long: the run is over
SUMMARY_KEY = "run:summary"
SUMMARY_TIMEOUT_MS = 15_000       # a summary with nothing to look at goes after this long
TITLE = "本次下载完成"
HEAD = "本次下载完成：{n} 个任务，{counts}；新文件 {files} 个；{clock} 结束"
# (key, label) in the order the counts are told; 成功 always, the others when not 0
COUNT_LABELS = (("ok", "成功"), ("incomplete", "不完整"), ("partial", "部分失败"), ("failed", "失败"),
                ("login", "需要登录"), ("verify", "需要验证"), ("canceled", "已取消"), ("waiting", "未完成"))
EVENT_COOL = "{label} 冷却 {n} 次"
EVENT_SOFT = "跳回首页 {n} 次"
EVENT_PAUSE = "已自动暂停 {label}"
WAIT_QUEUE = "还有 {n} 个任务等「继续队列」"
WAIT_PLATFORM = "还有 {n} 个 {label} 任务等「继续本平台」"
WAIT_VERIFY = "还有 {n} 个 {label} 任务等「处理验证」"
WAIT_DISK = "还有 {n} 个任务等磁盘空间"
WAIT_ROOT = "还有 {n} 个任务等下载目录"
TIP = "上次 {clock} 结束：完成 {ok}"
TIP_NEEDS = " · 需要处理 {n}"
ACTION_ATTENTION = "查看需要处理（{n}）"
ACTION_OPEN_DIR = "打开下载目录"
EVENT_KINDS = ("cooldown", "soft_block", "auto_pause")


@dataclass(frozen=True)
class Summary:
    """What one run did (module docstring)."""
    text: str
    total: int
    counts: dict = field(default_factory=dict)
    needs: int = 0                 # 需要处理 among them (failed, login, verify, incomplete, partly failed)
    new_files: int = 0
    ended_at: float = 0.0
    events: str = ""
    waiting: str = ""

    def tip(self) -> str:
        """The idle tray tooltip line: 「上次 04:12 结束：完成 25 · 需要处理 3」."""
        text = TIP.format(clock=_clock(self.ended_at), ok=self.counts.get("ok", 0))
        return text + (TIP_NEEDS.format(n=self.needs) if self.needs else "")


@dataclass(frozen=True)
class RunTaskRef:
    task_id: str
    owner_token: str
    membership: int
    attempt_epoch: int


@dataclass(frozen=True)
class RunScope:
    """Runtime identities from this run, including rows removed before its summary."""
    task_ids: tuple[str, ...]
    attention_ids: tuple[str, ...]
    refs: tuple[RunTaskRef, ...]
    waiting: str = ""
    waiting_ids: tuple[str, ...] = ()

    @property
    def attention_refs(self) -> tuple[RunTaskRef, ...]:
        needed = set(self.attention_ids)
        return tuple(ref for ref in self.refs if ref.task_id in needed)

    @property
    def waiting_refs(self) -> tuple[RunTaskRef, ...]:
        waiting = set(self.waiting_ids)
        return tuple(ref for ref in self.refs if ref.task_id in waiting)


def scoped_text(summary: Summary, scope: RunScope) -> str:
    """Display only this run's waits without changing the legacy Summary value/API."""
    text = summary.text
    if summary.waiting and text.endswith("；" + summary.waiting):
        text = text[:-len(summary.waiting) - 1]
    if scope.waiting:
        text += "；" + scope.waiting
    if summary.counts.get("waiting", 0):
        text = text.replace(TITLE, "本次下载结果", 1)
    return text


def _clock(t: float) -> str:
    try:
        return time.strftime("%H:%M", time.localtime(float(t)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "--:--"


def _label(p: str) -> str:
    try:
        return _platforms.label(p)
    except Exception:  # noqa: BLE001 - a summary text never fails
        return str(p)


def _carries_login(st) -> bool:
    try:
        from .login_guard import carries_login

        return bool(carries_login(st.spec))
    except Exception:  # noqa: BLE001 - a hold stops it then
        return True


def manual(st) -> bool:
    """Added by hand (not an automatic subscription update, not a bulk row)."""
    return priority_tier(getattr(st, "priority", 0)) == "manual"


def stopped_by(st, states: dict, queue_paused: bool) -> str:
    """Why the queued task ``st`` does not start by itself: 'queue' | 'platform' | 'verify' | 'disk' | 'root', or ''
    (it starts once its wait ends - a full platform, a cooldown, a rest, the download window, a retry wait)."""
    if getattr(st, "status", "") != QUEUED:
        return ""
    if queue_paused:
        return "queue"
    wait = str(getattr(st, "local_wait", "") or "")
    if wait in ("disk", "root"):
        return wait
    block = (states.get(st.spec.platform) or ("", None))[0]
    if block == "paused":
        return "platform"
    if block == "held" and _carries_login(st):
        return "verify"
    return ""


def category(st) -> str:
    """The count a task of the run goes to (``COUNT_LABELS``)."""
    s = TD.display_status(st)
    return {DONE: "ok", TD.INCOMPLETE: "incomplete", TD.PARTIAL: "partial", FAILED: "failed", NEED_LOGIN: "login",
            NEED_VERIFY: "verify", CANCELED: "canceled"}.get(s, "waiting")


class RunTracker:
    """Follows the runs of manual downloads; :meth:`observe` returns the :class:`Summary` once when one is over."""

    def __init__(self, since: Optional[float] = None, quiet: Optional[float] = None):
        self.floor = time.time() if since is None else float(since)    # tasks started before this belong to no run
        self.quiet = RUN_QUIET_S if quiet is None else float(quiet)
        self.active = False
        self.started_at = 0.0
        self.ids: set[str] = set()
        self.idle_since: Optional[float] = None
        self.events: list[tuple[str, str]] = []
        self.last: Optional[Summary] = None
        self.last_seen: dict[str, tuple[str, int, bool]] = {}
        self._scope_seen: dict[str, RunTaskRef] = {}
        self._scope_summary: Summary | None = None
        self._last_scope: RunScope | None = None

    def scope_for(self, summary: Summary) -> RunScope | None:
        """Only a summary produced by this tracker has a verified runtime scope."""
        return self._last_scope if summary is self._scope_summary else None

    def remember(self, tasks: Iterable) -> None:
        """Keep the latest outcome before a row leaves the live task table."""
        from .task_control import task_scope_identity

        for task in tasks:
            if task.id in self.ids:
                self.last_seen[task.id] = (category(task), int(getattr(task, "ok_run", 0) or 0), TD.needs_action(task))
                owner, membership, epoch = task_scope_identity(task)
                if owner:
                    self._scope_seen[task.id] = RunTaskRef(task.id, owner, membership, epoch)

    def observe(self, now: float, tasks: Iterable, states: Optional[dict] = None, events: Iterable = (), *,
                queue_paused: bool = False, skip: Optional[Callable[[str], bool]] = None) -> Optional[Summary]:
        """Look at the tasks now; returns the summary of the run that just ended (else None).  ``states``:
        ``Scheduler.platform_states()``; ``events``: ``(kind, platform)`` since the last call (``EVENT_KINDS``);
        ``queue_paused``: 暂停队列 is on; ``skip(task id)``: tasks that are not this run's (automatic updates)."""
        states = states or {}
        mine = []
        for t in tasks:
            try:
                if manual(t) and not (skip is not None and skip(t.id)):
                    mine.append(t)
            except Exception:  # noqa: BLE001 - a broken row counts for nothing
                continue
        for t in mine:
            started = float(getattr(t, "started", 0.0) or 0.0)
            if t.status == RUNNING or (started > self.floor and t.id not in self.ids):
                if not self.active:
                    self.active, self.started_at, self.events, self.idle_since = True, now, [], None
                self.ids.add(t.id)
        if not self.active:
            return None
        self.remember(mine)
        for ev in events or ():
            try:
                kind, p = ev[0], ev[1]
            except (TypeError, IndexError):
                continue
            if kind in EVENT_KINDS:
                self.events.append((str(kind), str(p)))
        going = any(t.status == RUNNING or (t.status == QUEUED and not stopped_by(t, states, queue_paused))
                    for t in mine)
        if going:
            self.idle_since = None
            return None
        if self.idle_since is None:
            self.idle_since = now
        if now - self.idle_since < self.quiet:
            return None
        summary = self._summary(mine, states, queue_paused, self.idle_since)
        self.active, self.ids, self.events, self.floor = False, set(), [], now
        self.last_seen = {}
        self._scope_seen = {}
        self.idle_since = None
        self.last = summary
        return summary

    def _summary(self, mine: list, states: dict, queue_paused: bool, ended: float) -> Summary:
        ran = [self.last_seen[i] for i in self.ids if i in self.last_seen]
        counts = {k: 0 for k, _ in COUNT_LABELS}
        for outcome, _files, _needs in ran:
            counts[outcome] += 1
        needs = sum(1 for _outcome, _files, actionable in ran if actionable)
        files = sum(n for _outcome, n, _needs in ran)
        shown = " · ".join(f"{label} {counts[k]}" for k, label in COUNT_LABELS if k == "ok" or counts[k])
        text = HEAD.format(n=len(ran), counts=shown, files=f"{files:,}", clock=_clock(ended))
        events = self._events_text()
        waiting = self._waiting_text(mine, states, queue_paused)
        full = "；".join(x for x in (text, events, waiting) if x)
        summary = Summary(full, len(ran), counts, needs, files, ended, events, waiting)
        ids = tuple(sorted(i for i in self.ids if i in self.last_seen))
        id_set = set(ids)
        refs = tuple(self._scope_seen[i] for i in ids if i in self._scope_seen)
        # External callers and legacy tests can still construct unowned TaskStates/Summary values.
        # Empty owner tokens must never become a wildcard over unrelated live rows.
        self._last_scope = (RunScope(ids, tuple(i for i in ids if self.last_seen[i][2]), refs,
                                     self._waiting_text([t for t in mine if t.id in id_set], states, queue_paused),
                                     tuple(i for i in ids if self.last_seen[i][0] == "waiting"))
                            if refs else None)
        self._scope_summary = summary
        return summary

    def _events_text(self) -> str:
        cool: dict[str, int] = {}
        soft: dict[str, int] = {}
        paused: list[str] = []
        for kind, p in self.events:
            if kind == "cooldown":
                cool[p] = cool.get(p, 0) + 1
            elif kind == "soft_block":
                soft[p] = soft.get(p, 0) + 1
            elif kind == "auto_pause" and p not in paused:
                paused.append(p)
        parts = []
        for p in _ordered(set(cool) | set(soft)):
            bits = [EVENT_COOL.format(label=_label(p), n=cool[p])] if cool.get(p) else []
            if soft.get(p):
                bits.append(EVENT_SOFT.format(n=soft[p]) if bits else f"{_label(p)} " + EVENT_SOFT.format(n=soft[p]))
            parts.append(" · ".join(bits))
        parts += [EVENT_PAUSE.format(label=_label(p)) for p in _ordered(set(paused))]
        return "；".join(parts)

    @staticmethod
    def _waiting_text(mine: list, states: dict, queue_paused: bool) -> str:
        why: dict[tuple[str, str], int] = {}
        for t in mine:
            w = stopped_by(t, states, queue_paused)
            if w:
                key = (w, t.spec.platform if w in ("platform", "verify") else "")
                why[key] = why.get(key, 0) + 1
        parts = []
        if why.get(("queue", "")):
            parts.append(WAIT_QUEUE.format(n=why[("queue", "")]))
        for kind, tmpl in (("platform", WAIT_PLATFORM), ("verify", WAIT_VERIFY)):
            for p in _ordered({k[1] for k in why if k[0] == kind}):
                parts.append(tmpl.format(n=why[(kind, p)], label=_label(p)))
        for kind, tmpl in (("disk", WAIT_DISK), ("root", WAIT_ROOT)):
            if why.get((kind, "")):
                parts.append(tmpl.format(n=why[(kind, "")]))
        return "；".join(parts)


def _ordered(ps: set) -> list:
    try:
        return list(_platforms.ordered(ps)) or sorted(ps)
    except Exception:  # noqa: BLE001
        return sorted(ps)


__all__ = ["RUN_QUIET_S", "SUMMARY_KEY", "SUMMARY_TIMEOUT_MS", "TITLE", "Summary", "RunTracker", "manual",
           "stopped_by", "category", "ACTION_ATTENTION", "ACTION_OPEN_DIR", "EVENT_KINDS"]

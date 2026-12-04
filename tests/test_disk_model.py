"""Randomized model check of the scheduler's 本机问题 gates (v0.12 G3: disk / drive / network waits).

The REAL ``cozone.core.scheduler.Scheduler`` (its policy code: ``_tick`` / ``_local_gates`` / ``_drop_unused_gates`` /
``_finish`` / ``_park`` / ``_tell_disk`` / ``go_on_disk`` / ``shutdown`` + ``snapshot`` / ``TaskState.from_dict`` +
``restore``) runs without its loop thread and without worker processes: ``threading`` inside the scheduler module is a
shim whose ``Thread`` never starts (no ``_loop``, no ``_run``), probes answer synchronously from the model world
(``SyncProbes`` = a ``ProbeCache`` with ttl 0 and an instant probe), the clock is the model's.  The model plays the
worker: a started task lists its profile (the files present when it started, newest first), skips the files it already
has on that drive, and before each new file applies exactly ``engines/base.MediaDownloader._check_room`` (``free - size
< 保留空间`` -> the ``RESERVE_TAG`` refusal text, with the 保留空间 the GUI's ``_refresh_spec`` put into ``min_free_mb``
at the start, none while 「仍然继续」 lifted it: ``_run``'s ``_disk_go`` rule); a real ENOSPC when the file does not
fit at all (or an injected one on a drive that misreports); a dropped network / a vanished stick stop it at the next
request. The outcome goes to ``Scheduler._finish`` the way ``_run`` passes it (error event kind / local / completed).

World: 1-3 drives (D, E, and U = a removable stick that can vanish / come back, or be unreadable), 保留空间 0-3 GB,
2-10 subscriptions of several platforms (images MBs, videos 0.1-3 GB), new posts, subscription batches, free space the
tasks consume and the user / other programs change, the network, the user's actions (pause / resume / cancel / remove
/ retry, 「仍然继续」, 保留空间, 下载目录, 暂停队列, app exit + restart with tasks.json / scheduler_state.json), time.
Every case ends with a DRAIN (the world heals: network up, stick in, +200 GB everywhere, hourly passes) that must leave
no task waiting and no notice on the bar.  The GUI side: ``on_local`` puts a notice up (a balloon), ``on_local_text``
changes the text of one that is up, ``on_local_over`` / 「仍然继续」 take it down, a restart starts empty.

Invariants (``Violation.name``), checked after every action (after the scheduler passes it causes):
* GATE        no task starts while its drive has less than 保留空间 free (numbers readable) unless 「仍然继续」
              (``_disk_go``) lifted it for that drive.  GATE_ROOT: none starts on a drive that is not there.
* FAIL        a task ends FAILED only as the README says: kind local after DISK_STRIKES disk attempts in a row that
              saved nothing and were no band refusal (RESERVE_TAG with 保留空间 <= free < 保留空间 + 1 GB) and no
              refusal that restarts at once (a worker started before 「仍然继续」, a check with more 保留空间 than is
              set now) - the oracle counts them itself; with DISK_BIG_FAILED for a 保留空间 refusal, DISK_FAILED
              otherwise. No other final status (this model has no platform errors).  FAIL_MISS: the oracle reached 3
              but the task did not stop.
* RETRY / PLATFORM  a wait never uses an automatic retry, never records a platform failure, never cools / throttles a
              platform, never triggers the automatic update or the 「平台多次失败」 notice.
* WAIT_TEXT   a task waiting at disk / root / net shows that wait's text.
* NOTICE      a task never waits at disk / root / net while the GUI has no notice of that kind.
* OVER_EARLY  on_local_over(what) never comes while a task waits at ``what``; OVER_DUP: never without a notice.
* STALE / STALE_FLAG  a notice is never left on the bar with no gate of its kind closed and no task that waited in this
              episode queued or running (STALE_FLAG: one a task's stale ``disk_waited`` kept).
* STUCK       after the passes of an action (queue not paused), no task waits at a gate whose own condition holds: a
              disk wait whose text names 「空出到 Y 以上」 with Y free, an hourly wait whose retry time passed, a gate-
              form wait with 保留空间 + 1 GB free, a drive wait with the drive back, a network wait with the network up.
* EARLY       a task released from a disk wait starts only once its last wait text's condition holds (Y free, the
              retry time, 保留空间 + 1 GB) unless the user acted since (「仍然继续」, 保留空间, 下载目录, numbers,
              重试 / 继续, restart).  HOURLY: two hourly restarts of one task are an hour apart at least.
* TEXT_NUM / TEXT_R0  the numbers in a wait text (剩余 = the drive's free space - rounded down where rounding would read
              like the limit -, 保留 = the setting, 空出到 = 保留空间 + 1 GB, the lowered 保留空间, or room for a file
              the task was refused for) and in a disk notice when it is told or told again (剩余 / 只剩, 保留,
              剩余 N 以上); no 「（保留 X）」 while 保留空间 is off.
* NOTICE_PROMISE / NOTICE_BLIND  while a disk notice that names 「剩余 N 以上」 is on the bar (保留空间 unchanged), its
              drive having N free leaves none of that drive's tasks waiting for space.
* CHURN       at most 2 announcements (balloons) per drive per shortage (from its first announcement until it is no
              longer announced); a text told again in place is no balloon.
* GO_UNDONE   「仍然继续」 is ended only by a disk that is really full: a 保留空间 refusal (from a worker started
              before the click) that ends it on a drive it lifted is reported.
* FUTILE      a task released from a band wait (「下一个文件放不下，空出到 Y 以上后继续」) at Y can write the file that
              was refused (free - its size >= 保留空间); else the text named a threshold that cannot help it.
* BACK_LOW    「磁盘空间够了」 (on_local_over back) never comes for a drive below 保留空间 whose shortage it ended
              (``Scheduler._shortage_over`` in that call; one dropped idle in the same pass is no 'back' of its own).
              BACK_EARLY: never from a DONE while a task whose own attempt hit the disk in this shortage still runs its
              hourly retry.
* RESTART_LOOP  a refusal that restarts a task at once (GO_ON_RESTART / RESERVE_RESTART) never does so twice for one
              task without a user action in between.
* PERSIST     exit + restart: tasks.json / scheduler_state.json are valid JSON, no task is lost, RUNNING comes back
              QUEUED, the rest keeps its status.
* DRAIN / DRAIN_NOTICE  liveness at the end (see above).   EXC: an exception escaped the scheduler (or was logged).
* (soft, counted but not failing) BAND_HOURLY (a band-refused task restarted by an hourly retry: it joined the hourly
  wait of a file too big for 保留空间 on its drive), LOWER (a wait 保留空间 was lowered for whose file fits now: an
  hourly wait of a file too big for 保留空间 picks the new setting up at its hourly retry - regr4 modelgui-4, deferred,
  ``KNOWN``; a band wait within the 0.1 GB its refused size is rounded to), STALE_RK (a disk notice stays with no gate
  closed while the tasks that waited for space run / wait on another drive now: a ``disk_waited`` left over after an
  idle drop, 下载目录 changed away and back - final review regr4 modelgui-3, deferred; ``KNOWN``).

While 暂停队列 no pass refreshes the waits (by design): WAIT/NOTICE/STUCK/OVER_EARLY are not checked then, and 继续队列
counts as a user action for EARLY.  The GUI's 设置 OK refreshes every queued task (``_refresh_queued_specs``): the
model's 保留空间 / 下载目录 actions do the same.  An action is followed by scheduler passes until nothing changes any
more.

Not modelled: the watchdog, platform errors / rate limits / verification holds, proxies (net = DNS of the platform),
the probe TTL and PROBE_WAIT "unknown" answers (probes answer at once), parallel files inside one task (one file at a
time per task), the GUI's archive, the user closing a notice (✕), real worker processes and the real notice bar.

Exploration (v0.12 final review, third regression round; ``PYTHONHASHSEED=0``): the model found 10 mechanisms in the
tree before that round's fixes (``REGRESSIONS``, the first ten; about 100 000 sequences per tree: FUTILE 3 508,
GO_UNDONE 10 378, TEXT_R0 2 807, NOTICE_GO 715, OVER_ORDER 388, NOTICE_BLIND 102, STALE_FLAG 49, BACK_LOW 12, CHURN 6,
GATE_ROOT 4), and four more in the fixes themselves (a task moved to another 下载目录 kept the old drive's wait); after
them 40 000 sequences (seeds 1 000 001-1 020 000 and 5 000 001-5 020 000, 2.6 M actions) and the pytest default runs
are clean on every hard invariant.  Fourth round: BACK_LOW only judges a drive whose shortage the call ended,
RESTART_LOOP and STALE_RK are new, and ``OG_MODEL_PROFILE=mix2`` generates the rare paths (two drives short at once, a
stick that vanishes during a band wait, 仍然继续 / restart / 保留空间 changes during band waits).

``REGRESSIONS``: the shrunk violations (label = invariant); each must stay clean.  ``KNOWN``: shrunk violations of
findings deferred to README 已知限制 (strict xfail: fixed, they move to REGRESSIONS); v0.13: 20 000 ``mix2`` sequences
(seeds 1 000 001-1 020 000) found one STALE_FLAG (seed 1 019 337, the same on 69745f2), the modelgui-3 root cause:
shrunk into ``KNOWN``.  ``python -X utf8
tests/test_disk_model.py --runs 20000 --seed 1000001`` explores and shrinks (``--case LABEL`` or ``--seed S --trace``
prints a trace, ``--soft A,B`` counts invariants only).  Under pytest ``OG_MODEL_RUNS`` (default 400, a few seconds)
random sequences run from seed ``OG_MODEL_SEED`` (default 1).

v0.21: the original three STALE cases and hourly LOWER case moved unchanged to FIXED_V021/REGRESSIONS after
strict XPASS proof. Each regression hardens its named invariant, as the original KNOWN test did. STALE_RK is now
hard globally. LOWER rounding near the conservative 0.1 GB threshold remains soft during random exploration;
this distinct existing boundary was reproduced, and is not claimed fixed by the hourly-wait correction.
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import sys
import tempfile
import threading
import time
import traceback
import types
from collections import Counter
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Optional

if __name__ == "__main__":                      # exploration: a scratch %APPDATA%, never the real one
    _SCRATCH = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "Temp" / "og" / "disk_model"
    _SCRATCH.mkdir(parents=True, exist_ok=True)
    os.environ["APPDATA"] = str(_SCRATCH / "appdata")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import socket as _socket                    # no network ever (the model needs none; pytest has its own guard)

    def _no_net(*a, **k):
        raise RuntimeError("network blocked in the model")
    _socket.socket.connect = _no_net
    _socket.getaddrinfo = _no_net
    _socket.create_connection = _no_net

import pytest  # noqa: E402

from cozone.core import login_guard as LG  # noqa: E402
from cozone.core import scheduler as S  # noqa: E402
from cozone.core import task_state as TS  # noqa: E402
from cozone.core.errors import ErrorKind  # noqa: E402
from cozone.core.models import TaskOptions, TaskSpec  # noqa: E402

GB = TS.GB
MB = 1024 * 1024
T0 = 1_800_000_000.0
TOTAL = 1000 * GB
TOL = int(0.06 * GB)                  # gb_text rounds to 0.1 GB
QUEUED, RUNNING, DONE, FAILED, CANCELED, PAUSED = S.QUEUED, S.RUNNING, S.DONE, S.FAILED, S.CANCELED, S.PAUSED
PREFIX = S.DISK_WAIT_PREFIX
LETTERS = ("D", "E", "U")
URLS = {"bilibili": "https://space.bilibili.com/{n}", "weibo": "https://weibo.com/u/{n}",
        "douyin": "https://www.douyin.com/user/MS4wLjABAAAA{n}",
        "xiaohongshu": "https://www.xiaohongshu.com/user/profile/5f{n:022d}",
        "instagram": "https://www.instagram.com/user{n}/", "x": "https://x.com/user{n}",
        "tiktok": "https://www.tiktok.com/@user{n}", "threads": "https://www.threads.com/@user{n}"}
VIDEO = ("bilibili", "douyin", "tiktok")
SIGNED = ("douyin", "xiaohongshu")    # browser-signed listings: a dropped network says 「HTTP 0」 (TRANSIENT)
SOFT = {"BAND_HOURLY", "LOWER"}  # Rounded-size LOWER remains soft; each fixed original regression is hard below.
SIZE_RE = r"(\d+(?:\.\d+)? [GM]B)"
NEED_RE = re.compile(r"空出到 " + SIZE_RE + " 以上后继续")
FREE_RE = re.compile(r"剩余 " + SIZE_RE)
KEEP_RE = re.compile(r"（保留 " + SIZE_RE + "）")
ENOSPC_TEXT = "磁盘空间不足：OSError: [Errno 28] No space left on device"


def parse_size(t: str) -> int:
    v, unit = t.split()
    return int(float(v) * (GB if unit == "GB" else MB))


def gbt(n) -> str:
    return "?" if n is None else TS.gb_text(n)


def refusal_text(free: int, need: int, reserve: int) -> str:
    """engines/base.MediaDownloader._check_room's text (verified against the real one in ``selftest``)."""
    size = TS.gb_text(need) if need >= 1024 * MB else f"{max(1, round(need / MB))} MB"
    what = f"，这个文件需要 {size}，下载后会" if need else "，"
    return f"磁盘空间不足：剩余 {TS.gb_text(free)}{what}{TS.RESERVE_TAG} {TS.gb_text(reserve)}"


def size_up(need: int) -> int:
    """The refused size as the refusal text names it, rounded up (the room a band wait asks for above 保留空间)."""
    if need >= 1024 * MB:
        return int((round(need / GB, 1) + 0.05) * GB)
    return int((max(1, round(need / MB)) + 0.5) * MB)


def free_texts(free: int) -> set:
    """How a text may show ``free``: ``gb_text``, or rounded down to 0.1 GB (where rounding reads like the limit)."""
    out = {TS.gb_text(free)}
    if free >= GB // 10:
        out.add(f"{math.floor(free / GB * 10 + 1e-6) / 10:g} GB")
    return out


# ====================================================================== the case
@dataclass(frozen=True)
class DriveCfg:
    free_mb: int = 6000
    removable: bool = False


@dataclass(frozen=True)
class SubCfg:
    platform: str = "bilibili"
    files: tuple = (500,)               # sizes in MB, listing order (newest first)


@dataclass(frozen=True)
class Config:
    drives: tuple = (DriveCfg(),)
    reserve: float = 2.0
    subs: tuple = (SubCfg(),)
    speed: int = 20                     # MB/s (model time a file takes)


# actions: ("batch",) ("add", s) ("new", s, sizes) ("work", k, n) ("time", secs) ("free", d, delta_mb)
#          ("setfree", d, gb_over_reserve) ("pause"|"resume"|"cancel"|"remove"|"retry", k) ("go_on",)
#          ("reserve", gb) ("net", up) ("stick", present) ("dir", d) ("qpause", on) ("unreadable", d, on)
#          ("enospc", k) ("restart", unattended)


def _short(obj) -> str:
    if isinstance(obj, (Config, DriveCfg, SubCfg)):
        d = type(obj)()
        args = [f"{f.name}={_short(getattr(obj, f.name))}" for f in fields(obj)
                if getattr(obj, f.name) != getattr(d, f.name)]
        return f"{type(obj).__name__}({', '.join(args)})"
    if isinstance(obj, tuple):
        inner = ", ".join(_short(x) for x in obj)
        return f"({inner},)" if len(obj) == 1 else f"({inner})"
    if isinstance(obj, list):
        return "[" + ", ".join(_short(x) for x in obj) + "]"
    return repr(obj)


def show_case(cfg: Config, actions: list) -> str:
    return f"({_short(cfg)},\n [" + ",\n  ".join(_short(a) for a in actions) + "])"


class Violation(AssertionError):
    def __init__(self, name: str, detail: str):
        super().__init__(f"{name}: {detail}")
        self.name, self.detail = name, detail
        self.step = -1


# ====================================================================== the scheduler's surroundings
_CUR: list = [None]                   # the world the patched functions answer for


class _NoThread:
    """``threading.Thread`` inside the scheduler module: never starts (no _loop, no _run; the model is the worker)."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None):
        self.target, self.name = target, name

    def start(self):
        w = _CUR[0]
        if w is not None and getattr(self.target, "__name__", "") == "_auto_update_and_requeue":
            w.pending.append(Violation("PLATFORM", "the automatic extractor update was started"))


_SHIM = types.SimpleNamespace(Thread=_NoThread, RLock=threading.RLock, Lock=threading.Lock, Event=threading.Event,
                              current_thread=threading.current_thread)


class _DummyJob:
    def assign(self, proc):
        return False


class SyncProbes:
    """``ProbeCache`` with ttl 0 and a probe that answers at once (deterministic, no threads)."""
    ttl = 0.0

    def __init__(self):
        self._vals: dict = {}

    def get(self, key, fn, wait=None):
        try:
            v = fn()
        except Exception:  # noqa: BLE001
            v = None
        self._vals[key] = v
        return v

    def put(self, key, value):
        self._vals[key] = value

    def peek(self, key, default=None):
        return self._vals.get(key, default)

    def forget(self, key):
        self._vals.pop(key, None)


def _free_space(path):
    w = _CUR[0]
    return w.free_space(path) if w is not None else None


def _root_available(path):
    w = _CUR[0]
    return w.root_available(path) if w is not None else True


def _net_reachable(target):
    w = _CUR[0]
    return w.net_up if w is not None else True


def _sched_log(where, text):
    w = _CUR[0]
    if w is not None:
        w.pending.append(Violation("EXC", f"scheduler.log [{where}]: {str(text).strip().splitlines()[-1][:300]}"))


_ORIG_ANNOUNCE = S.Scheduler._announce
_ORIG_SHORTAGE_OVER = getattr(S.Scheduler, "_shortage_over", None)


_ORIG_TELL = getattr(S.Scheduler, "_tell_disk", None)


def _announce_wrap(self, key, what, text, reports):
    n = len(reports)
    _ORIG_ANNOUNCE(self, key, what, text, reports)
    m = getattr(self, "_model", None)
    if m is not None and len(reports) > n and not m.in_tell:
        m.on_announce(key, text)


def _tell_wrap(self, rk, h, free, reserve, reports):
    """Scheduler._tell_disk: a new announcement (a balloon) or the told one in another form (on_local_text)."""
    m = getattr(self, "_model", None)
    n = len(reports)
    if m is not None:
        m.in_tell = True
    try:
        _ORIG_TELL(self, rk, h, free, reserve, reports)
    finally:
        if m is not None:
            m.in_tell = False
    if m is not None:
        for r in reports[n:]:
            if len(r) == 2:
                m.on_announce(("disk", rk), r[1])
            else:
                m.on_retell(rk, r[1])


def _shortage_over_wrap(self, rk):
    _ORIG_SHORTAGE_OVER(self, rk)
    m = getattr(self, "_model", None)
    if m is not None:
        m.ended_back.add(rk)
        m.balloons.pop(rk, None)
        # (the shortage is over for every task of the drive, as Scheduler._shortage_over clears disk_hit for all)
        for t in list(self.tasks.values()):
            if TS.root_key(t.spec.out_dir) == rk:
                m.hit.discard(t.id)
                m.hourly_running.discard(t.id)


class Patched:
    """Module patches for the duration of a case (restored on exit; also used under pytest)."""

    def __init__(self):
        self.undo: list = []

    def set(self, obj, name, value):
        self.undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def __enter__(self):
        self.set(S, "threading", _SHIM)
        self.set(S, "_JobObject", _DummyJob)
        self.set(S, "_write_log", lambda st: None)
        self.set(S, "free_space", _free_space)
        self.set(S, "root_available", _root_available)
        self.set(S, "net_reachable", _net_reachable)
        self.set(S, "_scheduler_log", _sched_log)
        self.set(LG, "all_held", lambda: {})
        self.set(S.Scheduler, "_announce", _announce_wrap)
        if _ORIG_TELL is not None:
            self.set(S.Scheduler, "_tell_disk", _tell_wrap)
        if _ORIG_SHORTAGE_OVER is not None:
            self.set(S.Scheduler, "_shortage_over", _shortage_over_wrap)
        self.set(S._log, "disabled", True)
        return self

    def __exit__(self, *exc):
        for obj, name, old in reversed(self.undo):
            setattr(obj, name, old)
        self.undo.clear()
        return False


# ====================================================================== the world
@dataclass
class Attempt:
    st: object
    drive: int
    sub: int
    check: int                          # bytes of 保留空间 the worker checks (0 = none)
    order: tuple                        # the listing (file ids, newest first) when it started
    pos: int = 0
    enospc: bool = False                # the next write fails with ENOSPC whatever the numbers say


@dataclass
class Obs:
    """A task seen waiting for disk space (after the passes of an action, or right after it parked)."""
    text: str
    t: float
    R: int
    retry_at: float
    hfree: Optional[int]
    band: bool
    uact: int
    texempt: int
    since_R: int
    drive: int = -1
    hres: int = 0                       # the 保留空间 a drive-wide 保留空间 hold closed at (0: another hold)


class World:
    def __init__(self, cfg: Config, trace: bool = False):
        self.cfg = cfg
        self.trace = trace
        self.lines: list = []
        self.now = T0
        self.nd = len(cfg.drives)
        self.free = [min(TOTAL, d.free_mb * MB) for d in cfg.drives]
        self.present = [True] * self.nd
        self.unreadable = [False] * self.nd
        self.net_up = True
        self.reserve_gb = float(cfg.reserve)
        self.dir = 0
        self.sizes: dict = {}
        self.files: list = []
        self.fid = 0
        for sub in cfg.subs:
            ids = []
            for mb in sub.files:
                self.fid += 1
                self.sizes[self.fid] = max(1, int(mb)) * MB
                ids.append(self.fid)
            self.files.append(ids)
        self.have: dict = {}            # (drive, sub) -> file ids on that drive
        self.part: dict = {}            # (drive, sub, fid) -> bytes of a .part
        self.task_sub: dict = {}
        self.att: dict = {}             # task id -> Attempt (RUNNING tasks)
        self.tseq = 0
        self.gui = {"disk": None, "root": None, "net": None}
        self.notice_info = None         # (rk, text, reserve) of the current disk notice
        self.ep_waited = {"disk": set(), "root": set(), "net": set()}
        self.pending: list = []
        self.events: list = []
        self.uact = 0                   # user actions that may release a disk wait (global)
        self.texempt: dict = {}         # ... of one task (重试 / 继续)
        self.obs: dict = {}
        self.since_R: dict = {}         # task id -> 保留空间 when its current disk wait began
        self.ostrikes: dict = {}
        self.lastband: dict = {}
        self.refused_need: dict = {}
        self.hourly: dict = {}
        self.balloons: dict = {}
        self.updates = 0
        self.notices: list = []
        self.soft: Counter = Counter()
        self.stats: Counter = Counter()
        self.step = -1
        self.call = 0                   # scheduler calls (a pass, a _finish, a user call): events of one call
        self.told_call: dict = {}
        self.go_running: set = set()    # drives 「仍然继续」 met with a shortage announced, no hold and no queued task
        self.order_dropped: set = set()  # kinds whose notice an OVER_ORDER over dropped (until told again)
        self.hourly_running: set = set()   # tasks whose own attempt hit the disk, restarted by an hourly retry
        self.hit: set = set()              # tasks whose last attempt ended with a full disk / 保留空间 refusal
        self.in_finish = False
        self.in_tell = False
        self.retell_info = None            # (rk, text, reserve) of the last in-place retell (on_local_text)
        self.sizes_seen: dict = {}         # task id -> needs of its 保留空间 refusals since its band flag was cleared
        self.last_reserve_need: dict = {}  # task id -> need of its last refusal when that was a 保留空间 one
        self.ann_before: set = set()
        self.ended_back: set = set()       # drives whose shortage Scheduler._shortage_over ended in this call
        self.waited_rk: dict = {}          # task id -> the drive it was last seen waiting for space at
        self.autorestart: dict = {}        # task id -> (user actions, GO_ON / RESERVE restarts since)
        self.sched = self._new_sched()

    # ------------------------------------------------------------ plumbing
    def _new_sched(self):
        s = S.Scheduler(lambda: (16, {p: 16 for p in URLS}), lambda st: None, auto_retry=lambda: 2)
        s.clock = lambda: self.now
        s.get_reserve_gb = lambda: self.reserve_gb
        s.refresh_spec = self._refresh
        s.on_local = self._on_local
        s.on_local_over = self._on_over
        s.on_local_text = self._on_local_text
        s.on_notice = lambda title, text: self.notices.append((title, text))
        s.check_updates = lambda: True
        s.apply_updates = self._bad_update
        s.last_update_time = lambda: 0.0
        s._probes = SyncProbes()
        s._model = self
        return s

    def _bad_update(self):
        self.updates += 1
        return {}

    def log(self, text: str) -> None:
        if self.trace:
            self.lines.append(text)

    def dir_path(self, d: int) -> str:
        return f"{LETTERS[d]}:\\og"

    def drive_of(self, path) -> Optional[int]:
        letter = TS.root_key(str(path))[:1].upper()
        return LETTERS.index(letter) if letter in LETTERS[:self.nd] else None

    def free_now(self, d) -> Optional[int]:
        if d is None or not self.present[d] or self.unreadable[d]:
            return None
        return int(self.free[d])

    def free_space(self, path):
        f = self.free_now(self.drive_of(path))
        return None if f is None else (max(0, f), TOTAL)

    def root_available(self, path) -> bool:
        d = self.drive_of(path)
        return True if d is None else self.present[d]

    def reserve_bytes(self) -> int:
        gb = self.reserve_gb
        return int(gb * GB) if gb > 0 else 0

    def removable(self) -> Optional[int]:
        for i, d in enumerate(self.cfg.drives):
            if d.removable:
                return i
        return None

    def _refresh(self, spec) -> None:
        """gui/main_window._refresh_spec: the download dir and 保留空间 configured now."""
        spec.out_dir = self.dir_path(self.dir)
        spec.proxy = None
        if spec.options is not None:
            spec.options.min_free_mb = int(self.reserve_gb * 1024)

    def refresh_queued(self) -> None:
        """gui/mw_dialogs._refresh_queued_specs (设置 closed with OK): every QUEUED task takes the settings now."""
        for st in list(self.sched.tasks.values()):
            if st.status == QUEUED:
                self._refresh(st.spec)
        self.sched.poke()

    def tasks(self) -> list:
        return sorted(self.sched.tasks.values(), key=lambda t: (t.order or 0, t.id))

    # ------------------------------------------------------------ the GUI's side
    def _on_local(self, what, text):
        self.events.append(("told", what, text))
        self.stats[f"told_{what}"] += 1
        self.told_call[what] = self.call
        self.order_dropped.discard(what)
        if self.gui.get(what) is None:
            self.ep_waited[what] = set()
        self.gui[what] = text
        self.log(f"    on_local({what}): {text}")

    def _on_over(self, what, how):
        self.events.append(("over", what, how))
        self.stats[f"over_{what}_{how}"] += 1
        # (while 暂停队列 no pass refreshes the waits: a task keeps its old wait text until the queue goes on)
        waiting = [] if self.sched.paused else [st.id for st in self.sched.tasks.values()
                                                if st.status == QUEUED and st.local_wait == what]
        if waiting:
            # OVER_ORDER: the over was queued (a gate dropped, 'idle') before a new problem of that kind was told in the
            # same pass, and is delivered after it (Scheduler._tick: reports first, then _report_overs)
            name = "OVER_ORDER" if self.told_call.get(what) == self.call else "OVER_EARLY"
            if name == "OVER_ORDER":
                self.order_dropped.add(what)
            self.pending.append(Violation(name, f"on_local_over({what}, {how}) while {waiting} wait at {what}"))
        if self.gui.get(what) is None:
            name = "OVER_DUP_ORDER" if what in self.order_dropped else "OVER_DUP"
            self.pending.append(Violation(name, f"on_local_over({what}, {how}) with no {what} notice"))
        if what == "disk" and how == "back":
            R = self.reserve_bytes()
            ended = {k[1] for k in self.ann_before if k[0] == "disk"} - {k[1] for k in self.sched._announced
                                                                         if k[0] == "disk"}
            ended &= self.ended_back          # (one dropped idle in the same pass is no 'back' of its own)
            for rk in sorted(ended):
                f = self.free_now(self.drive_of(rk))
                if R and f is not None and f < R:
                    self.pending.append(Violation("BACK_LOW", f"「磁盘空间够了」 (on_local_over back) for {rk} with "
                                                              f"{gbt(f)} free < 保留空间 {gbt(R)}"))
            # (only a DONE's end of the shortage: a 'space' opening is true by itself)
            busy = sorted(t for t in self.hourly_running if self.in_finish and t in self.sched.tasks
                          and self.sched.tasks[t].status == RUNNING)
            if busy:
                self.pending.append(Violation("BACK_EARLY", f"「磁盘空间够了」 while {busy}, restarted by the hourly "
                                                            f"retry of this shortage, still runs"))
        self.gui[what] = None
        if what == "disk":
            self.notice_info = None
        self.log(f"    on_local_over({what}, {how})")

    def on_announce(self, key, text):
        """Under the scheduler lock (never raise): a disk announcement of drive key[1] is made."""
        if key[0] != "disk":
            return
        rk = key[1]
        self.balloons[rk] = self.balloons.get(rk, 0) + 1
        if self.balloons[rk] > 2:
            self.pending.append(Violation("CHURN", f"announcement #{self.balloons[rk]} within one shortage of {rk}: "
                                                   f"{text}"))
        self.check_notice_text(rk, text)
        self.notice_info = (rk, text, self.reserve_bytes())

    def on_retell(self, rk, text):
        """Under the scheduler lock: the told disk announcement of drive rk says ``text`` now (no balloon)."""
        self.stats["retold_disk"] += 1
        self.check_notice_text(rk, text)
        self.retell_info = (rk, text, self.reserve_bytes())

    def _on_local_text(self, what, text):
        """The GUI's notice of ``what`` takes ``text`` (mw_tasks._on_local_text: only while it is on the bar)."""
        self.events.append(("retold", what, text))
        if self.gui.get(what) is not None:
            self.gui[what] = text
            if what == "disk" and self.retell_info is not None and self.retell_info[1] == text:
                self.notice_info = self.retell_info
        self.log(f"    on_local_text({what}): {text}")

    def need_texts(self, rk: str, R: int, tids=None) -> set:
        """The amounts of free space a disk wait / notice of drive rk may name: 保留空间 + 1 GB (or the lowered
        保留空间), or room for a refused file of one of its tasks (at least 保留空间 + 1 GB unless lowered)."""
        out = {TS.gb_text(R + GB), TS.gb_text(R)}
        for t in self.sched.tasks.values():
            if (tids is not None and t.id not in tids) or TS.root_key(t.spec.out_dir) != rk:
                continue
            for need in self.sizes_seen.get(t.id, ()):
                up = int(math.ceil((R + size_up(need)) * 10 / GB - 1e-9) * GB / 10) - R    # (0.1 GB steps, up)
                out |= {TS.gb_text(max(R + GB, R + up)), TS.gb_text(R + up)}
        return out

    def check_notice_text(self, rk, text) -> None:
        d = self.drive_of(rk)
        free, R = self.free_now(d), self.reserve_bytes()
        m = re.search(r"(?:只剩|剩余) " + SIZE_RE, text)
        if m and free is not None and m.group(1) not in free_texts(free):
            self.pending.append(Violation("TEXT_NUM", f"notice says {m.group(1)} free, the drive has {gbt(free)}: "
                                                      f"{text}"))
        m = re.search(r"(?:保留空间 |（保留 )" + SIZE_RE, text)
        if m and m.group(1) != TS.gb_text(R):
            self.pending.append(Violation("TEXT_NUM", f"notice says 保留 {m.group(1)}, the setting is {gbt(R)}: "
                                                      f"{text}"))
        m = re.search(r"剩余 " + SIZE_RE + " 以上", text)
        if m and m.group(1) not in self.need_texts(rk, R):
            self.pending.append(Violation("TEXT_NUM", f"notice names {m.group(1)}, neither 保留空间 + 1 GB "
                                                      f"({gbt(R + GB)}) nor room for a refused file: {text}"))

    def sync_balloons(self) -> None:
        ann = self.sched._announced
        for rk in list(self.balloons):
            if ("disk", rk) not in ann:
                self.balloons.pop(rk, None)
        for rk in list(self.go_running):
            if ("disk", rk) not in ann:
                self.go_running.discard(rk)
        # an hourly restart belongs to the shortage it was part of: once that one is no longer announced, it is over
        for tid in list(self.hourly_running):
            t = self.sched.tasks.get(tid)
            if t is None or ("disk", TS.root_key(t.spec.out_dir)) not in ann:
                self.hourly_running.discard(tid)

    def raise_pending(self) -> None:
        pend, self.pending = self.pending, []
        hard = [v for v in pend if v.name not in SOFT]
        for v in pend:
            if v.name in SOFT:
                self.soft[v.name] += 1
                self.log(f"    (soft {v.name}: {v.detail})")
        if hard:
            raise hard[0]

    def flag(self, name: str, detail: str) -> None:
        """A violation: raised, or only counted for the SOFT ones."""
        if name in SOFT:
            self.soft[name] += 1
            self.log(f"    (soft {name}: {detail})")
            return
        raise Violation(name, detail)

    # ------------------------------------------------------------ tasks
    def add_task(self, i: int, prio: int) -> None:
        if not self.cfg.subs:
            return
        i %= len(self.cfg.subs)
        sub = self.cfg.subs[i]
        url = URLS[sub.platform].format(n=1000 + i)
        if self.sched.find_active(url) is not None:
            return
        self.tseq += 1
        spec = TaskSpec(url=url, platform=sub.platform, kind="profile", out_dir=self.dir_path(self.dir),
                        options=TaskOptions(min_free_mb=int(self.reserve_gb * 1024), stop_on_existing=3),
                        id=f"t{self.tseq:03d}")
        st = self.sched.add(spec, priority=prio)
        self.task_sub[st.id] = i
        self.log(f"    add {st.id} ({sub.platform} sub {i})")

    def running_atts(self) -> list:
        return [self.att[t.id] for t in self.tasks() if t.id in self.att and t.status == RUNNING]

    def on_start(self, st) -> None:
        s = self.sched
        d = self.drive_of(st.spec.out_dir)
        rk = TS.root_key(st.spec.out_dir)
        R = self.reserve_bytes()
        free = self.free_now(d)
        go = rk in s._disk_go
        self.stats["starts"] += 1
        self.log(f"    start {st.id} on {LETTERS[d]} (free {gbt(free)}, R {gbt(R)}{', 仍然继续' if go else ''})")
        if R and free is not None and free < R and not go:
            self.flag("GATE", f"{st.id} started on {LETTERS[d]} with {gbt(free)} free < 保留空间 {gbt(R)}")
        ob = self.obs.pop(st.id, None)
        if (ob is not None and ob.uact == self.uact and ob.texempt == self.texempt.get(st.id, 0)
                and ob.drive == d):          # (a task that moved to another 下载目录 left the old drive's wait)
            self.justify(st, ob, free)
        self.since_R.pop(st.id, None)
        if not self.present[d]:
            self.flag("GATE_ROOT", f"{st.id} started on {LETTERS[d]}, which is not there")
            # _run looks at the drive first: no worker, the task waits for the drive
            self.sched._finish(st, [f"下载目录不可用：{st.spec.out_dir}"], False, kind=ErrorKind.LOCAL, local="root",
                               root_ok=False)
            self.sync_balloons()
            self.after_finish(st, False, "")
            return
        mfm = int(getattr(st.spec.options, "min_free_mb", 0) or 0)
        check = mfm * MB if mfm and not go else 0
        sub = self.task_sub[st.id]
        self.att[st.id] = Attempt(st=st, drive=d, sub=sub, check=check, order=tuple(self.files[sub]))

    def justify(self, st, ob: Obs, free) -> None:
        msg = ob.text
        if "再试一次" in msg:
            by_space = free is not None and ob.hfree is not None and free >= ob.hfree + GB - TOL
            if not (by_space or free is None or (ob.retry_at and self.now >= ob.retry_at - 1)):
                raise Violation("EARLY", f"{st.id} restarted at {gbt(free)} free before its retry time: 「{msg}」")
            if not by_space:
                prev = self.hourly.get(st.id)
                if prev is not None and self.now - prev < S.DISK_RETRY - 60:
                    raise Violation("HOURLY", f"{st.id} restarted by the hourly retry {self.now - prev:.0f} s after "
                                              f"the previous one: 「{msg}」")
                self.hourly[st.id] = self.now
                if st.id in self.hit:
                    self.hourly_running.add(st.id)
                if ob.band:
                    self.flag("BAND_HOURLY", f"{st.id} refused in the band, restarted by the hourly retry: 「{msg}」")
            return
        m = NEED_RE.search(msg)
        if m:
            need = parse_size(m.group(1))
        elif ob.R:
            # the gate's wait ends at 保留空间 + 1 GB, at 保留空间 when it was lowered since (docstring)
            need = ob.R if max(ob.since_R, ob.hres) > ob.R else ob.R + GB
        else:
            return
        if free is not None and free < need - TOL:
            raise Violation("EARLY", f"{st.id} started at {gbt(free)} free, its wait said 「{msg}」")
        # FUTILE: the wait named 「空出到 Y」 for the file the 保留空间 check refused, Y came: the file must fit
        fneed = self.last_reserve_need.get(st.id)
        R = self.reserve_bytes()
        if (m and "下一个文件放不下" in msg and fneed is not None and free is not None and R
                and free - fneed < R):
            left = gbt(free - fneed) if free >= fneed else "<0"
            self.flag("FUTILE", f"{st.id} restarted at {gbt(free)} free as its wait said 「{msg}」, but the refused "
                                f"file needs {gbt(fneed)}: free - size = {left} < 保留空间 {gbt(R)} - refused again")

    def finish(self, att: Attempt, errors: list, kind=None, local: str = "") -> None:
        st = att.st
        tid = st.id
        s = self.sched
        self.att.pop(tid, None)
        disk = bool(errors) and local == "disk"
        R, free = self.reserve_bytes(), self.free_now(att.drive)
        err = errors[-1] if errors else ""
        rk = TS.root_key(st.spec.out_dir)
        go_before = rk in s._disk_go
        if disk:
            band = TS.RESERVE_TAG in err and free is not None and R <= free < R + GB
            # a 保留空间 refusal of a worker started before 「仍然继续」, or one that checked more 保留空间 than is set
            # now: it starts again at once (README), no strike
            restart = TS.RESERVE_TAG in err and (go_before or att.check > R)
            if restart:
                pass
            elif band:
                if st.ok:
                    self.ostrikes[tid] = 0
            else:
                self.ostrikes[tid] = self.ostrikes.get(tid, 0) + 1 if st.ok == 0 else 0
            self.lastband[tid] = band and not restart
        self.log(f"    finish {tid}: {err or 'done'} (ok {st.ok}, skip {st.skip}; {LETTERS[att.drive]} "
                 f"{gbt(free)}){' [band]' if disk and self.lastband.get(tid) else ''}")
        self.call += 1
        self.ann_before = set(s._announced)
        self.ended_back = set()
        self.in_finish = True
        try:
            s._finish(st, list(errors), False, "", kind=kind, incomplete=bool(errors) and st.ok > 0, completed=True,
                      local=local)
        finally:
            self.in_finish = False
        if st.status == QUEUED and st.message in (S.GO_ON_RESTART, S.RESERVE_RESTART):
            u, n = self.autorestart.get(tid, (self.uact, 0))
            n = n + 1 if u == self.uact else 1
            self.autorestart[tid] = (self.uact, n)
            self.stats["autorestart"] += 1
            if n >= 2:
                self.pending.append(Violation("RESTART_LOOP", f"{tid} restarted at once {n} times with no user action "
                                                              f"in between: 「{st.message}」 ({err})"))
        if disk and TS.RESERVE_TAG in err and go_before and rk not in s._disk_go:
            self.pending.append(Violation("GO_UNDONE", f"{tid} (its worker started before 「仍然继续」) was refused "
                                                       f"by its 保留空间 check on {rk}, and 「仍然继续」 ended: {err}"))
        self.sync_balloons()
        self.after_finish(st, disk, err)

    def after_finish(self, st, disk: bool, err: str) -> None:
        tid = st.id
        self.hourly_running.discard(tid)
        (self.hit.add if disk else self.hit.discard)(tid)
        if st.status == FAILED:
            if not disk:
                raise Violation("FAIL", f"{tid} ended FAILED without a disk reason: {st.message}")
            n = self.ostrikes.get(tid, 0)
            if n < S.DISK_STRIKES:
                raise Violation("FAIL", f"{tid} ended FAILED after {n} counted strikes "
                                        f"(band refusals do not count): {st.message}")
            want = (S.DISK_BIG_FAILED if TS.RESERVE_TAG in err else S.DISK_FAILED).format(n=S.DISK_STRIKES)
            if st.message != want:
                raise Violation("FAIL", f"{tid} FAILED with 「{st.message}」, expected 「{want}」")
            self.ostrikes[tid] = 0
        elif disk and self.ostrikes.get(tid, 0) >= S.DISK_STRIKES:
            raise Violation("FAIL_MISS", f"{tid}: {self.ostrikes[tid]} strikes, still {st.status}")
        if st.status in (DONE, FAILED):
            self.ostrikes[tid] = 0
        if st.status == QUEUED and st.local_wait:
            self.ep_waited[st.local_wait].add(tid)
            if st.local_wait == "disk":
                self.waited_rk[tid] = TS.root_key(st.spec.out_dir)
                self.record_obs(st)
        else:
            self.obs.pop(tid, None)
        if st.status != QUEUED:
            self.since_R.pop(tid, None)
        if st.status not in (QUEUED, RUNNING, PAUSED):
            self.sizes_seen.pop(tid, None)          # (the run is over: Scheduler clears band_need)

    def record_obs(self, st) -> None:
        s = self.sched
        rk = TS.root_key(st.spec.out_dir)
        h = s._disk_holds.get(rk) or {}
        blind = bool(h.get("blind"))
        self.since_R.setdefault(st.id, self.reserve_bytes())
        self.obs[st.id] = Obs(text=st.message, t=self.now, R=self.reserve_bytes(),
                              retry_at=float(h.get("retry_at") or 0.0) if blind else 0.0,
                              hfree=h.get("free") if blind else None, band=bool(self.lastband.get(st.id)),
                              uact=self.uact, texempt=self.texempt.get(st.id, 0), since_R=self.since_R[st.id],
                              drive=self.drive_of(st.spec.out_dir),
                              hres=int(h.get("reserve") or 0) if h and not h.get("full") else 0)

    def kill(self, st) -> None:
        """The worker of a RUNNING task was killed (暂停 / 取消 / 删除): _run's _finish with completed False."""
        if self.att.pop(st.id, None) is None:
            return
        self.call += 1
        self.ann_before = set(self.sched._announced)
        self.ended_back = set()
        self.sched._finish(st, [], False, "", completed=False)
        self.sync_balloons()
        self.after_finish(st, False, "")

    def work(self, att: Attempt, n: int) -> None:
        st = att.st
        if st.status != RUNNING or self.att.get(st.id) is not att:
            return
        d = att.drive
        path = self.dir_path(d)
        if not self.net_up:
            host = TS.NET_PROBE_HOSTS.get(st.spec.platform, "")
            if st.spec.platform in SIGNED:
                return self.finish(att, ["抖音接口请求失败：HTTP 0" if st.spec.platform == "douyin" else "请求超时"],
                                   kind=ErrorKind.TRANSIENT)
            return self.finish(att, [f"网络不可用：ConnectionError: HTTPSConnectionPool(host='{host}', port=443): "
                                     "Max retries exceeded (Caused by NameResolutionError: getaddrinfo failed)"],
                               kind=ErrorKind.LOCAL, local="net")
        done = 0
        while att.pos < len(att.order):
            if not self.present[d]:
                return self.finish(att, [f"下载目录不可用：FileNotFoundError: [WinError 3] 系统找不到指定的路径。: "
                                         f"'{path}\\{st.spec.platform}'"], kind=ErrorKind.LOCAL, local="root")
            fid = att.order[att.pos]
            key = (d, att.sub)
            if fid in self.have.get(key, ()):
                st.skip += 1
                att.pos += 1
                continue
            if n and done >= n:
                return
            size = self.sizes[fid]
            pk = (d, att.sub, fid)
            part = self.part.get(pk, 0)
            need = max(0, size - part)
            got = self.free_now(d)
            if att.check and got is not None and got - need < att.check:
                self.refused_need[st.id] = need
                self.last_reserve_need[st.id] = need
                if need:
                    self.sizes_seen.setdefault(st.id, set()).add(need)
                return self.finish(att, [refusal_text(got, need, att.check)], kind=ErrorKind.LOCAL, local="disk")
            if att.enospc or self.free[d] < need:
                if not att.enospc:                     # the .part takes what was left
                    wrote = max(0, int(self.free[d]) - 3 * MB)
                    self.part[pk] = part + wrote
                    self.free[d] -= wrote
                att.enospc = False
                self.refused_need[st.id] = need
                self.last_reserve_need.pop(st.id, None)
                return self.finish(att, [ENOSPC_TEXT], kind=ErrorKind.LOCAL, local="disk")
            self.free[d] -= need
            self.part.pop(pk, None)
            self.have.setdefault(key, set()).add(fid)
            st.ok += 1
            att.pos += 1
            done += 1
            self.now += need / (self.cfg.speed * MB)
            self.stats["files"] += 1
        self.finish(att, [], kind=None)

    # ------------------------------------------------------------ passes
    def one_pass(self) -> list:
        s = self.sched
        self.call += 1
        self.ann_before = set(s._announced)
        self.ended_back = set()
        before = {tid: st.status for tid, st in s.tasks.items()}
        if s.paused:
            s._drop_unused_gates()
            s._report_overs()
        else:
            s._tick()
        self.sync_balloons()
        started = [st for tid, st in list(s.tasks.items()) if before.get(tid) == QUEUED and st.status == RUNNING]
        for st in started:
            self.on_start(st)
        self.stats["passes"] += 1
        return started

    def signature(self) -> tuple:
        """What a further pass could still change (the real loop passes every 0.5 s between two model events)."""
        s = self.sched
        return (tuple(sorted(map(str, s._announced))), tuple(sorted(s._disk_holds)), tuple(sorted(s._root_holds)),
                tuple(sorted(map(str, s._net_holds))), tuple(sorted(self.gui.items())),
                tuple((t.id, t.status, t.local_wait, t.message, t.spec.out_dir) for t in self.tasks()))

    def settle(self) -> None:
        for _ in range(8):
            sig = self.signature()
            if not self.one_pass() and self.signature() == sig:
                break
        self.observe()

    def observe(self) -> None:
        s = self.sched
        for tid in list(self.obs):
            if tid not in s.tasks:
                self.obs.pop(tid, None)
        if s.paused:
            return
        for st in s.tasks.values():
            if st.status == QUEUED and st.local_wait == "disk":
                self.record_obs(st)
            else:
                self.obs.pop(st.id, None)
                self.since_R.pop(st.id, None)

    # ------------------------------------------------------------ invariants
    def check(self) -> None:
        self.raise_pending()
        s = self.sched
        if s._failures or s.throttle or self.updates or self.notices:
            raise Violation("PLATFORM", f"failures {dict(s._failures)} throttle {s.throttle} updates {self.updates} "
                                        f"notices {self.notices[:1]}")
        if any(v > self.now for v in s.cooldown_until.values()):
            raise Violation("PLATFORM", f"cooldown {s.cooldown_until}")
        waiting = {"disk": [], "root": [], "net": []}
        R = self.reserve_bytes()
        for st in self.tasks():
            if st.retries or st.not_before > self.now:
                raise Violation("RETRY", f"{st.id} used an automatic retry ({st.retries}): {st.message}")
            if st.status in (S.NEED_LOGIN, S.NEED_VERIFY):
                raise Violation("FAIL", f"{st.id} ended {st.status}: {st.message}")
            if st.status == FAILED and st.error_kind != "local":
                raise Violation("FAIL", f"{st.id} FAILED ({st.error_kind}): {st.message}")
            if st.status == QUEUED and st.local_wait:
                waiting[st.local_wait].append(st)
        for what, sts in waiting.items():
            for st in sts:
                self.ep_waited[what].add(st.id)
                if what == "disk":
                    self.waited_rk[st.id] = TS.root_key(st.spec.out_dir)
                if self.gui[what] is None and not s.paused:
                    name = ("NOTICE_GO" if what == "disk" and TS.root_key(st.spec.out_dir) in self.go_running
                            else "NOTICE_ORDER" if what in self.order_dropped else "NOTICE")
                    self.flag(name, f"{st.id} waits at {what} (「{st.message}」) with no {what} notice")
                if what == "disk" and not st.message.startswith(PREFIX):
                    raise Violation("WAIT_TEXT", f"{st.id} waits for disk space showing 「{st.message}」")
                if what == "root" and st.message != S.ROOT_WAIT:
                    raise Violation("WAIT_TEXT", f"{st.id} waits for the drive showing 「{st.message}」")
                if what == "net" and st.message != S.NET_WAIT:
                    raise Violation("WAIT_TEXT", f"{st.id} waits for the network showing 「{st.message}」")
        if not s.paused:
            for st in waiting["disk"]:
                self.check_disk_wait(st, R)
            for st in waiting["root"]:
                d = self.drive_of(st.spec.out_dir)
                if d is not None and self.present[d]:
                    raise Violation("STUCK", f"{st.id} waits for drive {LETTERS[d]}, which is there")
            for st in waiting["net"]:
                if self.net_up:
                    raise Violation("STUCK", f"{st.id} waits for the network, which is up")
            self.check_notice_promise(waiting["disk"], R)
        holds = {"disk": s._disk_holds, "root": s._root_holds, "net": s._net_holds}
        for what in ("disk", "root", "net"):
            if self.gui[what] is None:
                continue
            alive = any(tid in s.tasks and s.tasks[tid].status in (QUEUED, RUNNING) for tid in self.ep_waited[what])
            if what == "disk" and alive and not holds[what]:
                here = [tid for tid in self.ep_waited[what] if tid in s.tasks
                        and s.tasks[tid].status in (QUEUED, RUNNING)
                        and TS.root_key(s.tasks[tid].spec.out_dir) == self.waited_rk.get(tid)]
                if not here:
                    self.flag("STALE_RK", f"the disk notice 「{self.gui[what]}」 stays with no gate closed; the tasks "
                                          f"that waited for space run / wait on another drive now")
            if not holds[what] and not alive:
                # STALE_FLAG: a queued / running task still carries ``disk_waited`` from a wait that was dropped
                # (paused / moved to another 下载目录, then resumed): Scheduler._disk_waiters kept the announcement
                stale = [t.id for t in s.tasks.values()
                         if t.status in (QUEUED, RUNNING) and getattr(t, "disk_waited", 0)]
                self.flag("STALE_FLAG" if what == "disk" and stale else "STALE",
                          f"the {what} notice 「{self.gui[what]}」 stays with no gate closed and no task that waited "
                          f"for it queued or running{f' (stale disk_waited: {stale})' if stale else ''}")

    def check_disk_wait(self, st, R: int) -> None:
        s = self.sched
        msg = st.message
        d = self.drive_of(st.spec.out_dir)
        free = self.free_now(d)
        rk = TS.root_key(st.spec.out_dir)
        if free is not None:
            m = FREE_RE.search(msg)
            if m and m.group(1) not in free_texts(free):
                raise Violation("TEXT_NUM", f"{st.id}: 「{msg}」 but {LETTERS[d]} has {gbt(free)} free")
        m = KEEP_RE.search(msg)
        if R and "写入时磁盘已满" not in msg and (not m or m.group(1) != TS.gb_text(R)):
            raise Violation("TEXT_NUM", f"{st.id}: 「{msg}」 but 保留空间 is {gbt(R)}")
        if not R and m:
            self.flag("TEXT_R0", f"{st.id}: 「{msg}」 but 保留空间 is off (0)")
        need_m = NEED_RE.search(msg)
        if need_m and need_m.group(1) not in self.need_texts(rk, R, {st.id}):
            raise Violation("TEXT_NUM", f"{st.id}: 「{msg}」 names neither 保留空间 + 1 GB, 保留空间 ({gbt(R)}) "
                                        f"nor room for its refused file")
        if "再试一次" in msg:
            h = s._disk_holds.get(rk)
            if h is not None and h.get("retry_at") and self.now >= h["retry_at"] and (h.get("blind") or free is None):
                raise Violation("STUCK", f"{st.id} still waits after its retry time: 「{msg}」")
        elif need_m and free is not None and free >= parse_size(need_m.group(1)) + TOL:
            raise Violation("STUCK", f"{st.id} waits with {gbt(free)} free: 「{msg}」")
        elif not need_m and free is not None and R and free >= R + GB + TOL:
            raise Violation("STUCK", f"{st.id} waits with {gbt(free)} free (保留空间 + 1 GB = {gbt(R + GB)}): "
                                     f"「{msg}」")
        since = self.since_R.get(st.id)
        need = self.refused_need.get(st.id)
        if (since is not None and R < since and free is not None and free >= R and need is not None
                and free - need >= R and "下一个文件放不下" in msg):
            self.flag("LOWER", f"{st.id} waits although 保留空间 was lowered to {gbt(R)} and its file fits: 「{msg}」")

    def check_notice_promise(self, waiting: list, R: int) -> None:
        if self.gui["disk"] is None or self.notice_info is None:
            return
        rk, text, R0 = self.notice_info
        m = re.search(r"剩余 " + SIZE_RE + " 以上", text)
        if not m or R0 != R:
            return
        d = self.drive_of(rk)
        free = self.free_now(d)
        if free is None or free < parse_size(m.group(1)) + TOL:
            return
        left = [st.id for st in waiting if TS.root_key(st.spec.out_dir) == rk]
        h = self.sched._disk_holds.get(rk) or {}
        if left:
            self.flag("NOTICE_BLIND" if h.get("blind") else "NOTICE_PROMISE",
                      f"the notice 「{text}」 is on the bar, {LETTERS[d]} has {gbt(free)} free, {left} still wait for "
                      f"space: {[self.sched.tasks[t].message for t in left][:1]}")

    # ------------------------------------------------------------ actions
    def task_op(self, kind: str, k: int) -> None:
        s = self.sched
        ok = {"pause": (QUEUED, RUNNING), "resume": (PAUSED,), "cancel": (QUEUED, RUNNING, PAUSED),
              "remove": None, "retry": (FAILED, CANCELED, DONE, PAUSED)}[kind]
        cands = [t for t in self.tasks() if ok is None or t.status in ok]
        if not cands:
            return
        st = cands[k % len(cands)]
        was = st.status
        self.call += 1
        self.log(f"    {kind} {st.id} ({was})")
        if kind == "pause":
            if s.pause(st.id) and was == RUNNING:
                self.kill(st)
        elif kind == "resume":
            s.resume(st.id)
            self.sizes_seen.pop(st.id, None)          # (继续: a new episode, Scheduler.resume clears band_need)
            self.texempt[st.id] = self.texempt.get(st.id, 0) + 1
        elif kind == "cancel":
            s.cancel(st.id)
            if was == RUNNING:
                self.kill(st)
        elif kind == "remove":
            s.remove(st.id)
            if was == RUNNING:
                self.kill(st)
        elif kind == "retry":
            s.retry(st.id)
            self.ostrikes.pop(st.id, None)
            self.sizes_seen.pop(st.id, None)
            self.hit.discard(st.id)            # (重试 is a new run: _requeue(keep_logs=False) resets disk_hit)
            self.texempt[st.id] = self.texempt.get(st.id, 0) + 1
        self.sync_balloons()

    def restart(self, unattended: bool) -> None:
        s = self.sched
        before = {t.id: t.status for t in self.tasks()}
        s.shutdown()
        snap = s.snapshot()
        waits = s.export_waits()
        try:
            text = json.dumps(snap, ensure_ascii=False)
            wtext = json.dumps(waits, ensure_ascii=False)
            data, wdata = json.loads(text), json.loads(wtext)
        except Exception as e:  # noqa: BLE001
            raise Violation("PERSIST", f"tasks.json / scheduler_state.json: {type(e).__name__}: {e}") from e
        if not isinstance(data, list):
            raise Violation("PERSIST", "tasks.json is not a list")
        self.att.clear()
        self.sched = self._new_sched()
        self.sched.import_waits(wdata)
        states = [TS.TaskState.from_dict(dd) for dd in data]
        if any(st.status == QUEUED for st in states) and not unattended:
            self.sched.set_paused(True)        # a visible start: the user decides (継続队列)
        for st in states:
            if st.status in (QUEUED, PAUSED):
                self._refresh(st.spec)
            self.sched.restore(st)
        after = {st.id: st.status for st in states}
        if set(after) != set(before):
            raise Violation("PERSIST", f"lost {sorted(set(before) - set(after))}, "
                                       f"new {sorted(set(after) - set(before))}")
        for tid, was in before.items():
            want = QUEUED if was == RUNNING else was
            if after[tid] != want:
                raise Violation("PERSIST", f"{tid} was {was}, came back {after[tid]}")
        self.gui = {"disk": None, "root": None, "net": None}
        self.notice_info = None
        self.ep_waited = {"disk": set(), "root": set(), "net": set()}
        self.obs.clear()
        self.since_R.clear()
        self.ostrikes.clear()
        self.hourly.clear()
        self.balloons.clear()
        self.go_running.clear()
        self.order_dropped.clear()
        self.hourly_running.clear()
        self.hit.clear()
        self.uact += 1
        self.log(f"    restart ({'unattended' if unattended else 'visible: queue paused'})")

    def apply(self, a: tuple) -> None:
        kind = a[0]
        s = self.sched
        nd, ns = self.nd, max(1, len(self.cfg.subs))
        if kind == "batch":
            for i in range(len(self.cfg.subs)):
                self.add_task(i, S.PRIORITY_AUTO)
        elif kind == "add":
            self.add_task(a[1], S.PRIORITY_NORMAL)
        elif kind == "new":
            if self.cfg.subs:
                i = a[1] % ns
                for mb in a[2]:
                    self.fid += 1
                    self.sizes[self.fid] = max(1, int(mb)) * MB
                    self.files[i].insert(0, self.fid)
        elif kind == "work":
            atts = self.running_atts()
            if atts:
                self.work(atts[a[1] % len(atts)], a[2])
        elif kind == "time":
            self.now += a[1]
        elif kind == "free":
            d = a[1] % nd
            self.free[d] = max(0, min(TOTAL, int(self.free[d] + a[2] * MB)))
        elif kind == "setfree":
            d = a[1] % nd
            self.free[d] = max(0, min(TOTAL, int((self.reserve_gb + a[2]) * GB)))
        elif kind in ("pause", "resume", "cancel", "remove", "retry"):
            self.task_op(kind, a[1])
        elif kind == "go_on":
            queued_drives = {TS.root_key(t.spec.out_dir) for t in s.tasks.values() if t.status == QUEUED}
            self.go_running |= {k[1] for k in s._announced if k[0] == "disk" and k[1] not in s._disk_holds
                                and k[1] not in queued_drives}
            self.call += 1
            self.hourly_running.clear()        # (「仍然继续」 ends every shortage it lifts, the user's call)
            self.hit.clear()
            n = s.go_on_disk()                 # gui/mw_tasks._local_go_on
            self.sizes_seen.clear()
            self.gui["disk"] = None
            self.notice_info = None
            self.uact += 1
            self.sync_balloons()
            self.log(f"    仍然继续: {n} task(s)")
        elif kind == "reserve":
            self.reserve_gb = float(a[1])
            self.refresh_queued()
            self.uact += 1
        elif kind == "net":
            self.net_up = bool(a[1])
        elif kind == "stick":
            d = self.removable()
            if d is not None:
                self.present[d] = bool(a[1])
        elif kind == "dir":
            self.dir = a[1] % nd
            self.refresh_queued()
            self.uact += 1
        elif kind == "qpause":
            s.set_paused(bool(a[1]))
            self.uact += 1                     # (wait texts are not refreshed while paused: no EARLY against them)
        elif kind == "unreadable":
            self.unreadable[a[1] % nd] = bool(a[2])
            self.uact += 1
        elif kind == "enospc":
            atts = self.running_atts()
            if atts:
                atts[a[1] % len(atts)].enospc = True
        elif kind == "restart":
            self.restart(bool(a[1]))
        else:
            raise ValueError(a)
        self.settle()
        self.check()

    def drain(self) -> None:
        """The world heals; every task must end and every notice leave the bar."""
        self.net_up = True
        for d in range(self.nd):
            self.present[d] = True
            self.unreadable[d] = False
            self.free[d] = min(TOTAL, self.free[d] + 200 * GB)
        if self.sched.paused:
            self.sched.set_paused(False)
        self.log("  drain: network up, stick in, +200 GB, queue running")
        self.settle()
        self.check()
        for _ in range(12):
            for att in self.running_atts():
                self.work(att, 0)
            self.settle()
            self.check()
            if not any(t.status in (QUEUED, RUNNING) for t in self.tasks()):
                break
            self.now += S.DISK_RETRY + 60
            self.settle()
            self.check()
        left = [(t.id, t.status, t.message) for t in self.tasks() if t.status in (QUEUED, RUNNING)]
        if left:
            raise Violation("DRAIN", f"after the world healed: {left[:3]}")
        on = {w: t for w, t in self.gui.items() if t}
        if on:
            raise Violation("DRAIN_NOTICE", f"after every task ended: {on}")

    # ------------------------------------------------------------ trace
    def state_line(self) -> str:
        s = self.sched
        drives = " ".join(f"{LETTERS[d]}={gbt(self.free_now(d))}{'' if self.present[d] else '(gone)'}"
                          for d in range(self.nd))
        holds = []
        for rk, h in s._disk_holds.items():
            kind = ("band" if h.get("big") and not h.get("blind") else "big" if h.get("big") else
                    "blind" if h.get("blind") else "full" if h.get("full") else "low")
            extra = f" tasks={sorted(h.get('tasks', ()))}" if h.get("big") else ""
            holds.append(f"{rk}{kind}{extra}")
        tasks = " ".join(f"{t.id}:{t.status[:3]}{('/' + t.local_wait) if t.local_wait else ''}" for t in self.tasks())
        gui = ",".join(w for w, t in self.gui.items() if t)
        return (f"  [t+{(self.now - T0) / 60:.0f}m R={self.reserve_gb:g} net={'up' if self.net_up else 'DOWN'} "
                f"{drives} dir={LETTERS[self.dir]}{' QPAUSED' if s.paused else ''}] {tasks} | holds {holds} | "
                f"go {sorted(s._disk_go)} | notice {gui or '-'}")

    def wait_lines(self) -> list:
        return [f"      {t.id} {t.status}/{t.local_wait or '-'}: {t.message}" for t in self.tasks()
                if t.status == QUEUED and t.message or t.status == FAILED]


# ====================================================================== running a case
# tests/tools/behaviour_diff.py watches cases through this hook (None = off; it only reads): ON_STEP(world, action)
# after every action and after the drain (action ("drain",)), also after one that raised
ON_STEP = None


def execute(cfg: Config, actions: list, rnd: Optional[random.Random] = None, steps: int = 0,
            trace: bool = False, profile: str = "") -> tuple:
    """Run ``actions`` (or generate ``steps`` of them with ``rnd``) and the drain: (violation, actions, world)."""
    actions = list(actions)
    with Patched():
        w = World(cfg, trace=trace)
        w.profile = profile
        _CUR[0] = w
        i = 0
        try:
            while True:
                if rnd is not None and i == len(actions) and i < steps:
                    actions.append(gen_action(rnd, w))
                if i >= len(actions):
                    break
                w.step = i
                if trace:
                    w.lines.append(f"#{i} {_short(actions[i])}")
                try:
                    w.apply(actions[i])
                finally:
                    if trace:
                        w.lines.append(w.state_line())
                        w.lines.extend(w.wait_lines())
                    if ON_STEP is not None:
                        ON_STEP(w, actions[i])
                i += 1
            w.step = len(actions)
            if trace:
                w.lines.append(f"#{len(actions)} drain")
            try:
                w.drain()
            finally:
                if trace:
                    w.lines.append(w.state_line())
                    w.lines.extend(w.wait_lines())
                if ON_STEP is not None:
                    ON_STEP(w, ("drain",))
        except Violation as v:
            v.step = w.step
            return v, actions[:w.step + 1] if w.step < len(actions) else actions, w
        except Exception as e:  # noqa: BLE001 - the scheduler (or the model) raised
            v = Violation("EXC", f"{type(e).__name__}: {e} | {traceback.format_exc().strip().splitlines()[-3:]}")
            v.step = w.step
            return v, actions[:w.step + 1] if w.step < len(actions) else actions, w
        finally:
            try:
                w.sched.shutdown()
            except Exception:  # noqa: BLE001
                pass
            _CUR[0] = None
    return None, actions, w


# ====================================================================== random cases
PROFILE = os.environ.get("OG_MODEL_PROFILE", "mix")      # mix | many | fill | mix2 (see gen_config)


def _profile(rnd: random.Random) -> str:
    if PROFILE == "mix2":
        return rnd.choice(("two", "stick", "band"))
    return rnd.choice(("base", "base", "many", "fill")) if PROFILE == "mix" else PROFILE


def gen_config(rnd: random.Random, profile: str = "base") -> Config:
    """base: 1-3 drives, 2-6 subscriptions; many: 6-10 subscriptions (up to 10 tasks at once); fill: one drive near
    保留空间 + 1 GB that video subscriptions fill (the day-simulation regime); two / stick / band (mix2): rare paths on
    purpose - two drives short at once (下载目录 flipping while tasks run on the old one), a band wait on a removable
    stick that comes and goes, restarts / 仍然继续 / 保留空间 changes during band waits."""
    if profile in ("two", "stick", "band"):
        reserve = rnd.choice((1.0, 1.5, 2.0, 2.0, 3.0))

        def band() -> int:
            return int((reserve + rnd.choice((-0.3, 0.2, 0.5, 0.8, 0.95, 1.2, 2.0))) * 1024)
        if profile == "two":
            drives = (DriveCfg(free_mb=band()), DriveCfg(free_mb=band(), removable=rnd.random() < 0.3))
        elif profile == "stick":
            drives = (DriveCfg(free_mb=band(), removable=True),) if rnd.random() < 0.5 else (
                DriveCfg(free_mb=int((reserve + 8) * 1024)), DriveCfg(free_mb=band(), removable=True))
        else:
            drives = (DriveCfg(free_mb=band()),) + ((DriveCfg(free_mb=band()),) if rnd.random() < 0.3 else ())
        subs = tuple(SubCfg(platform=rnd.choice(VIDEO + ("weibo", "x")),
                            files=tuple(rnd.choice((rnd.randint(150, 900), rnd.randint(900, 2600), rnd.randint(1, 12)))
                                        for _ in range(rnd.randint(1, 4))))
                     for _ in range(rnd.randint(3, 8)))
        return Config(drives=drives, reserve=reserve, subs=subs, speed=rnd.choice((5, 20, 60)))
    if profile == "fill":
        reserve = rnd.choice((1.0, 2.0, 2.0, 3.0))
        drives = (DriveCfg(free_mb=int((reserve + rnd.choice((0.5, 1.0, 1.5, 2.0, 3.0))) * 1024)),)
        subs = tuple(SubCfg(platform=rnd.choice(VIDEO),
                            files=tuple(rnd.randint(150, 1300) for _ in range(rnd.randint(2, 5))))
                     for _ in range(rnd.randint(3, 7)))
        subs += tuple(SubCfg(platform=rnd.choice(("weibo", "instagram", "x", "xiaohongshu")),
                             files=tuple(rnd.randint(1, 15) for _ in range(rnd.randint(3, 10))))
                      for _ in range(rnd.randint(1, 3)))
        return Config(drives=drives, reserve=reserve, subs=subs, speed=rnd.choice((5, 20)))
    nd = rnd.choice((1, 1, 2, 2, 3))
    reserve = rnd.choice((1.0, 2.0, 2.0, 2.0, 3.0, 1.5))
    drives = []
    for i in range(nd):
        free = reserve + rnd.choice((-0.4, 0.2, 0.5, 0.8, 1.1, 1.5, 2.5, 5.0, 12.0))
        removable = (nd > 1 and i == nd - 1 and rnd.random() < 0.6) or (nd == 1 and rnd.random() < 0.15)
        drives.append(DriveCfg(free_mb=max(0, int(free * 1024)), removable=removable))
    subs = []
    for _ in range(rnd.randint(6, 10) if profile == "many" else rnd.randint(2, 6)):
        p = rnd.choice(tuple(URLS))
        video = p in VIDEO or rnd.random() < 0.3
        files = []
        for _ in range(rnd.randint(1, 5)):
            if video and rnd.random() < 0.85:
                files.append(rnd.choice((rnd.randint(100, 1200), rnd.randint(100, 1200), rnd.randint(800, 3000))))
            else:
                files.append(rnd.randint(1, 15))
        subs.append(SubCfg(platform=p, files=tuple(files)))
    return Config(drives=tuple(drives), reserve=reserve, subs=tuple(subs), speed=rnd.choice((5, 20, 20, 60)))


_WEIGHTS = (("work", 28), ("time", 12), ("free", 10), ("setfree", 4), ("batch", 5), ("add", 3), ("new", 4),
            ("pause", 3), ("resume", 3), ("cancel", 1.5), ("remove", 1), ("retry", 2), ("go_on", 3),
            ("reserve", 2.5), ("net", 3), ("stick", 2.5), ("dir", 1.5), ("qpause", 1.5), ("unreadable", 0.8),
            ("enospc", 1.5), ("restart", 1.5))
_KINDS = [k for k, _ in _WEIGHTS]
_W = [w for _, w in _WEIGHTS]


_FILL_W = [{"work": 30, "time": 16, "free": 12, "batch": 6, "new": 6, "go_on": 1.5, "reserve": 1, "dir": 0.3,
            "stick": 0.5, "restart": 1}.get(k, w) for k, w in _WEIGHTS]


_RARE_W = {
    "two": [{"dir": 7, "work": 26, "setfree": 7, "free": 8, "batch": 6, "go_on": 2.5, "restart": 2, "stick": 1.5,
             "reserve": 2, "qpause": 1}.get(k, w) for k, w in _WEIGHTS],
    "stick": [{"stick": 8, "work": 26, "setfree": 7, "free": 8, "batch": 6, "go_on": 2.5, "restart": 2, "dir": 2,
               "unreadable": 1.5}.get(k, w) for k, w in _WEIGHTS],
    "band": [{"work": 28, "setfree": 9, "free": 9, "batch": 7, "new": 6, "go_on": 4, "restart": 4, "reserve": 4,
              "resume": 4, "pause": 4, "retry": 3}.get(k, w) for k, w in _WEIGHTS],
}


def gen_action(rnd: random.Random, w: Optional[World] = None) -> tuple:
    if w is not None and w.step < 0:
        return ("batch",)
    prof = getattr(w, "profile", "") if w is not None else ""
    fill = prof == "fill"
    kind = rnd.choices(_KINDS, _RARE_W[prof] if prof in _RARE_W else _FILL_W if fill else _W)[0]
    if prof in _RARE_W and kind == "setfree":
        return ("setfree", rnd.randint(0, 2), rnd.choice((-0.3, 0.05, 0.3, 0.6, 0.9, 0.98, 1.05, 1.4, 2.2, 3.0)))
    if fill and kind == "free":
        return ("free", 0, rnd.choice((-300, -150, 150, 300, -600, 600, 1500)))
    if kind == "work":
        return ("work", rnd.randint(0, 5), rnd.choice((1, 1, 1, 2, 0)))
    if kind == "time":
        return ("time", rnd.choice((20, 60, 300, 900, 1800, 3660, 3660)))
    if kind == "free":
        return ("free", rnd.randint(0, 2), rnd.choice((-2000, -900, -400, -150, 150, 400, 900, 2000, 6000)))
    if kind == "setfree":
        return ("setfree", rnd.randint(0, 2), rnd.choice((-0.4, -0.05, 0.0, 0.1, 0.5, 0.95, 1.0, 1.1, 1.6, 3.0)))
    if kind == "batch":
        return ("batch",)
    if kind == "add":
        return ("add", rnd.randint(0, 5))
    if kind == "new":
        return ("new", rnd.randint(0, 5), tuple(rnd.choice((rnd.randint(1, 15), rnd.randint(100, 1500)))
                                                for _ in range(rnd.randint(1, 2))))
    if kind in ("pause", "resume", "cancel", "remove", "retry", "enospc"):
        return (kind, rnd.randint(0, 9))
    if kind == "go_on":
        return ("go_on",)
    if kind == "reserve":
        return ("reserve", rnd.choice((0.0, 1.0, 1.5, 2.0, 2.0, 3.0)))
    if kind in ("net", "stick", "qpause"):
        return (kind, rnd.randint(0, 1))
    if kind == "dir":
        return ("dir", rnd.randint(0, 2))
    if kind == "unreadable":
        return ("unreadable", rnd.randint(0, 2), rnd.randint(0, 1))
    if kind == "restart":
        return ("restart", rnd.choice((1, 1, 0)))
    raise ValueError(kind)


def random_case(seed: int) -> tuple:
    rnd = random.Random(seed)
    profile = _profile(rnd)
    cfg = gen_config(rnd, profile)
    steps = rnd.randint(40, 150) if profile in ("many", "fill", "two", "stick", "band") else rnd.randint(15, 60)
    v, actions, w = execute(cfg, [], rnd=rnd, steps=steps, profile=profile)
    return cfg, v, actions, w


# ====================================================================== shrinking
def _simpler(a: tuple):
    kind = a[0]
    if kind == "work":
        if a[1]:
            yield ("work", 0, a[2])
        if a[2] != 0:
            yield ("work", a[1], 0)
    elif kind == "time":
        if a[1] > 60:
            yield ("time", a[1] // 2)
    elif kind == "free":
        if a[1]:
            yield ("free", 0, a[2])
        if abs(a[2]) > 100:
            yield ("free", a[1], int(a[2] / 2))
    elif kind in ("setfree",):
        if a[1]:
            yield ("setfree", 0, a[2])
    elif kind == "new":
        if len(a[2]) > 1:
            yield ("new", a[1], a[2][:1])
        if a[1]:
            yield ("new", 0, a[2])
    elif kind in ("add", "pause", "resume", "cancel", "remove", "retry", "enospc", "dir"):
        if a[1]:
            yield (kind, 0)
    elif kind == "restart":
        if not a[1]:
            yield ("restart", 1)
    elif kind == "reserve":
        if a[1] != 2.0:
            yield ("reserve", 2.0)
    elif kind == "unreadable":
        if a[1]:
            yield ("unreadable", 0, a[2])


def _simpler_cfg(cfg: Config):
    subs = cfg.subs
    for i in range(len(subs)):
        if len(subs) > 1:
            yield replace(cfg, subs=subs[:i] + subs[i + 1:])
    for i, sub in enumerate(subs):
        for j in range(len(sub.files)):
            if len(sub.files) > 1:
                yield replace(cfg, subs=subs[:i] + (replace(sub, files=sub.files[:j] + sub.files[j + 1:]),)
                              + subs[i + 1:])
        rounded = tuple(max(1, round(f / 100) * 100) if f >= 100 else f for f in sub.files)
        if rounded != sub.files:
            yield replace(cfg, subs=subs[:i] + (replace(sub, files=rounded),) + subs[i + 1:])
        if sub.platform not in ("bilibili", "weibo"):
            yield replace(cfg, subs=subs[:i] + (replace(sub, platform="bilibili"),) + subs[i + 1:])
            yield replace(cfg, subs=subs[:i] + (replace(sub, platform="weibo"),) + subs[i + 1:])
    drives = cfg.drives
    if len(drives) > 1:
        for i in range(len(drives)):
            yield replace(cfg, drives=drives[:i] + drives[i + 1:])
    for i, d in enumerate(drives):
        if d.removable:
            yield replace(cfg, drives=drives[:i] + (replace(d, removable=False),) + drives[i + 1:])
        r = max(0, round(d.free_mb / 512) * 512)
        if r != d.free_mb:
            yield replace(cfg, drives=drives[:i] + (replace(d, free_mb=r),) + drives[i + 1:])
    if cfg.reserve != 2.0:
        yield replace(cfg, reserve=2.0)
    if cfg.speed != 20:
        yield replace(cfg, speed=20)


def shrink(cfg: Config, actions: list, name: str, budget: float = 60.0) -> tuple:
    t_end = time.monotonic() + budget

    def fails(c, acts) -> bool:
        v, _, _ = execute(c, acts)
        return v is not None and v.name == name

    changed = True
    while changed and time.monotonic() < t_end:
        changed = False
        size = max(1, len(actions) // 2)
        while size >= 1 and time.monotonic() < t_end:
            i = 0
            while i < len(actions):
                cand = actions[:i] + actions[i + size:]
                if fails(cfg, cand):
                    actions, changed = cand, True
                else:
                    i += size
            size //= 2
        for i in range(len(actions)):
            for b in _simpler(actions[i]):
                cand = actions[:i] + [b] + actions[i + 1:]
                if fails(cfg, cand):
                    actions, changed = cand, True
                    break
        for c in _simpler_cfg(cfg):
            if fails(c, actions):
                cfg, changed = c, True
                break
    return cfg, actions


def trace_case(cfg: Config, actions: list) -> str:
    v, acts, w = execute(cfg, actions, trace=True)
    out = [show_case(cfg, acts), *w.lines, f"=> {v if v is not None else 'no violation'}"]
    return "\n".join(out)


# ====================================================================== self test of the emulated worker check
def selftest(tmp: Path) -> None:
    """The model's refusal text is exactly what engines/base.MediaDownloader._check_room raises."""
    import io

    from cozone.core.errors import DiskFullError
    from cozone.core.events import Emitter
    from cozone.engines import base

    old = base.free_space
    try:
        for free_mb, need_mb, res_gb in ((2400, 500, 2), (3500, 1640, 2), (1200, 0, 1), (2100, 3, 2), (5000, 3100, 3),
                                         (1600, 1024, 1.5)):
            base.free_space = lambda p, f=free_mb: (f * MB, TOTAL)
            spec = TaskSpec(url="https://space.bilibili.com/1", platform="bilibili", kind="profile", out_dir=str(tmp),
                            options=TaskOptions(file_workers=1, chunks=1, timeout=5, sleep=0,
                                                min_free_mb=int(res_gb * 1024)))
            dl = base.MediaDownloader(spec, Emitter(io.StringIO()))
            try:
                try:
                    dl._check_room(need_mb * MB)
                    got = ""
                except DiskFullError as e:
                    got = str(e)
            finally:
                try:
                    dl.pool.shutdown(wait=False)
                except Exception:  # noqa: BLE001
                    pass
            want = refusal_text(free_mb * MB, need_mb * MB, int(res_gb * 1024) * MB)
            if free_mb * MB - need_mb * MB < int(res_gb * 1024) * MB:
                assert got == want, (got, want)
            else:
                assert got == "", got
    finally:
        base.free_space = old


# ====================================================================== regression examples (shrunk violations)
REGRESSIONS: list = [
    # a file larger than 1 GB refused with 保留空间 <= free < 保留空间 + 1 GB waited for 保留空间 + 1 GB: released
    # there it restarted (a whole listing) and was refused again (final review regr3 diskmodel-1)
    ("FUTILE-band-hold-for-a-file-over-1GB", Config(drives=(DriveCfg(free_mb=2560),), subs=(SubCfg(files=(2600,)),)),
     [("batch",), ("work", 0, 0), ("setfree", 0, 1.1)]),
    # 「仍然继续」 while a worker that started before it still checks 保留空间: its refusal ended 「仍然继续」 for the
    # drive, closed a new 保留空间 wait and popped a new balloon right after the click (diskmodel-3 / scheduler-5)
    ("GO_UNDONE-stale-worker-check", Config(drives=(DriveCfg(free_mb=4608),), subs=(SubCfg(files=(9,)),
                                                                                    SubCfg(files=(1100,)))),
     [("batch",), ("setfree", 0, -0.05), ("work", 0, 0), ("go_on",), ("work", 1, 0)]),
    # 「仍然继续」 pressed while the refused task runs its hourly retry (the notice is still on the bar): it covered no
    # drive, the task's next refusal parked with no announcement (diskmodel-2)
    ("NOTICE_GO-go-on-during-hourly-retry", Config(subs=(SubCfg(files=(1300, 1800)),),
                                                   drives=(DriveCfg(free_mb=4608),)),
     [("batch",), ("work", 0, 0), ("time", 3660), ("go_on",), ("work", 0, 0)]),
    # 下载目录 changed while a task waits for space and the new drive is short too: the old gate's 'idle' end, delivered
    # after the new drive's notice, took it off the bar (diskmodel-4)
    ("OVER_ORDER-dir-change-between-short-drives", Config(drives=(DriveCfg(free_mb=512), DriveCfg(free_mb=512)),
                                                          subs=(SubCfg(platform="weibo", files=(2,)),)),
     [("batch",), ("dir", 1)]),
    # 继续 of a task whose disk wait was dropped (暂停) kept disk_waited / disk_hit: while it ran, a later shortage
    # nobody waited for any more (its task paused) kept its announcement (diskmodel-5)
    ("STALE_FLAG-resume-keeps-disk-waited", Config(drives=(DriveCfg(free_mb=3584),), reserve=3.0,
                                                   subs=(SubCfg(platform="weibo", files=(700,)),
                                                         SubCfg(files=(2500,)))),
     [("batch",), ("work", 1, 0), ("pause", 1), ("resume", 0), ("work", 0, 0), ("pause", 0)]),
    # 保留空间 set to 0 while a task ran: its worker's refusal (2 GB) became an hourly 「下一个文件放不下（保留 0 MB）
    # 」 wait (diskmodel-7)
    ("TEXT_R0-reserve-off-while-running", Config(drives=(DriveCfg(free_mb=3584),), subs=(SubCfg(files=(1400, 1100)),)),
     [("batch",), ("reserve", 0.0), ("work", 0, 0)]),
    # a 保留空间 wait kept only because a task of the drive runs (nothing queued: never looked at again) was replaced
    # by a blind full-disk wait without a word: the bar promised 「剩余 3 GB 以上」, the task waited hourly
    # (diskmodel-9)
    ("NOTICE_BLIND-low-notice-blind-hold", Config(drives=(DriveCfg(free_mb=3072),),
                                                 subs=(SubCfg(files=(1200,)), SubCfg(platform="weibo", files=(6,)))),
     [("batch",), ("work", 0, 0), ("setfree", 0, -0.4), ("pause", 0), ("enospc", 0)]),
    # 暂停队列, 下载目录 changed while the task ran on D; its refusal parked it on D, 「仍然继续」 released it before
    # any pass refreshed its spec: the gates judged D, the start (_tick's _refresh) moved it to E, below 保留空间
    # (diskmodel-6)
    ("GATE-go-on-releases-an-unrefreshed-task", Config(drives=(DriveCfg(free_mb=7168), DriveCfg(free_mb=1536)),
                                                       subs=(SubCfg(files=(596, 1638, 2888)),)),
     [("batch",), ("qpause", 1), ("dir", 1), ("work", 0, 0), ("go_on",), ("qpause", 0)]),
    # 保留空间 lowered while a task ran, raised again during its hourly retry: its DONE (written with the old check)
    # ended the shortage - 「磁盘空间够了」 with 1.9 GB free < 保留空间 2 GB (diskmodel-8)
    ("BACK_LOW-reserve-changed-around-a-run", Config(drives=(DriveCfg(free_mb=3072),),
                                                     subs=(SubCfg(platform="weibo", files=(1100,)),)),
     [("batch",), ("reserve", 1.0), ("work", 0, 0), ("time", 3660), ("reserve", 2.0), ("work", 0, 0)]),
    # every write that failed although the drive reported plenty (blind) after a file-too-big wait was announced anew:
    # a third balloon within one shortage (diskmodel-10)
    ("CHURN-blind-after-big-each-time", Config(drives=(DriveCfg(free_mb=2560),), reserve=1.5,
                                               subs=(SubCfg(files=(15,)), SubCfg(files=(4,)), SubCfg(files=(1200,)))),
     [("batch",), ("enospc", 0), ("work", 2, 0), ("work", 0, 0), ("time", 3660), ("work", 2, 0), ("enospc", 1),
      ("work", 1, 0)]),
    # (found in the fixes) a task refused on D moved to the new 下载目录 E and ran there: it still counted as one that
    # had waited for E's space, so a band wait on E whose task was paused (or cancelled) stayed told
    ("STALE_FLAG-moved-task-keeps-another-drives-wait", Config(drives=(DriveCfg(free_mb=14336), DriveCfg(free_mb=2560)),
                                                               subs=(SubCfg(files=(1500,)), SubCfg(files=(200,)),
                                                                     SubCfg(files=(400,)))),
     [("batch",), ("dir", 1), ("setfree", 0, 0.1), ("work", 0, 0), ("work", 2, 0), ("work", 0, 0), ("pause", 0)]),
    ("STALE_FLAG-moved-task-before-its-first-wait", Config(drives=(DriveCfg(free_mb=1536), DriveCfg(free_mb=14336)),
                                                           subs=(SubCfg(files=(1100,)), SubCfg(files=(700,)))),
     [("batch",), ("dir", 1), ("setfree", 1, 0.1), ("work", 0, 0), ("pause", 0)]),
    # (found in the fixes) the tasks of a band wait on D moved to E (下载目录) stayed in it: D's notice named the room
    # for their files although nothing of D waited for it any more
    ("TEXT_NUM-band-wait-keeps-moved-tasks", Config(drives=(DriveCfg(free_mb=2048), DriveCfg(free_mb=1536)),
                                                    subs=(SubCfg(files=(13,)), SubCfg(files=(200,)), SubCfg(files=(2,)),
                                                          SubCfg(files=(6,)), SubCfg(files=(5,)),
                                                          SubCfg(files=(2400,)))),
     [("batch",), ("work", 0, 0), ("qpause", 1), ("dir", 1), ("work", 2, 0), ("pause", 1), ("work", 2, 0),
      ("reserve", 1.0), ("work", 0, 0), ("qpause", 0)]),
    ("TEXT_NUM-band-wait-keeps-moved-tasks-after-a-restart",
     Config(drives=(DriveCfg(free_mb=15360), DriveCfg(free_mb=4608)),
            subs=(SubCfg(files=(2200, 600)), SubCfg(files=(1100,)), SubCfg(files=(10,)), SubCfg(files=(300, 1200)))),
     [("batch",), ("work", 2, 0), ("setfree", 0, 3.0), ("work", 0, 0), ("reserve", 1.0), ("restart", 1), ("retry", 0),
      ("qpause", 1), ("dir", 1), ("work", 0, 0), ("work", 1, 0), ("reserve", 1.5), ("work", 0, 0)]),
    # (the oracle, fourth round) 下载目录 changed back to D, whose wait opens ('back'), while E - below 保留空间,
    # nothing waits there any more - is dropped idle in the same pass: no 「磁盘空间够了」 for E (BACK_LOW counted E)
    ("BACK_LOW-a-drive-dropped-idle-in-the-same-pass", Config(drives=(DriveCfg(free_mb=3584), DriveCfg(free_mb=1536)),
                                                              subs=(SubCfg(files=(1100,)), SubCfg(files=(400,)),
                                                                    SubCfg(files=(2300,)), SubCfg(files=(1100,)),
                                                                    SubCfg(files=(1200, 500)))),
     [("batch",), ("work", 4, 0), ("free", 0, -450), ("dir", 1), ("unreadable", 0, 1), ("dir", 0)]),
]

# shrunk violations of findings deferred to README 已知限制 (final review regr4; the invariant in the label is hard for
# the case): each still fails - strict xfail, so a fix shows up and the case moves to REGRESSIONS
FIXED_V021: list = [
    # (modelgui-3) a task that waited for space on D moved to another 下载目录 and back: its ``disk_waited`` of a wait
    # dropped idle meanwhile keeps a later, unrelated shortage of D told - the notice (with 「仍然继续」) stays while
    # nothing waits for space
    ("STALE_RK-disk-waited-kept-after-an-idle-drop", Config(drives=(DriveCfg(free_mb=2560),
                                                                    DriveCfg(free_mb=3072, removable=True)),
                                                            reserve=3.0, subs=(SubCfg(files=(1600,)),
                                                                               SubCfg(files=(300,)))),
     [("batch",), ("stick", 0), ("dir", 1), ("setfree", 0, 1.05), ("dir", 0), ("work", 0, 0), ("dir", 1)]),
    ("STALE_FLAG-disk-waited-kept-after-an-idle-drop", Config(drives=(DriveCfg(free_mb=2560),
                                                                      DriveCfg(free_mb=1536, removable=True)),
                                                              subs=(SubCfg(files=(800,)), SubCfg(files=(1800,)),
                                                                    SubCfg(files=(700,)), SubCfg(files=(11,)),
                                                                    SubCfg(files=(1800,)))),
     [("batch",), ("remove", 0), ("stick", 0), ("dir", 1), ("work", 3, 0), ("dir", 0), ("work", 0, 0),
      ("remove", 0)]),
    # (v0.13 G4's exploration, mix2 seed 1019337, shrunk; the same on 69745f2: the same root cause, the disk gates are
    # not changed this round) a retry and a pause on the other 下载目录, then back
    ("STALE_FLAG-disk-waited-kept-after-a-pause-and-back-mix2",
     Config(drives=(DriveCfg(free_mb=4096), DriveCfg(free_mb=2560, removable=True)),
            subs=(SubCfg(files=(2,)), SubCfg(platform="weibo", files=(1800, 900)), SubCfg(files=(900,)),
                  SubCfg(files=(6,)))),
     [("batch",), ("stick", 0), ("work", 0, 0), ("dir", 1), ("work", 0, 0), ("batch",), ("retry", 0), ("pause", 0),
      ("dir", 0), ("work", 5, 0), ("work", 1, 0), ("cancel", 6)]),
    # (modelgui-4) a file too big for 保留空间 waits hourly; 保留空间 turned off (or lowered below what the file needs):
    # it still waits for its hourly retry
    ("LOWER-reserve-off-during-an-hourly-wait", Config(drives=(DriveCfg(free_mb=5120),), subs=(SubCfg(files=(1100,)),)),
     [("batch",), ("setfree", 0, 1.0), ("work", 0, 0), ("reserve", 0.0)]),
]


REGRESSIONS.extend(FIXED_V021)
KNOWN: list = []


# ====================================================================== pytest
def test_selftest_refusal_text(og_tmp):
    selftest(og_tmp)


def test_random_sequences():
    """``OG_MODEL_RUNS`` random sequences (default 400) from seed ``OG_MODEL_SEED`` (default 1): every hard invariant
    holds (a violation fails, shrunk, with its trace)."""
    runs = int(os.environ.get("OG_MODEL_RUNS", "400"))
    first = int(os.environ.get("OG_MODEL_SEED", "1"))
    bad = []
    for seed in range(first, first + runs):
        cfg, v, actions, _ = random_case(seed)
        if v is not None and v.name not in SOFT:
            scfg, sacts = shrink(cfg, actions, v.name, budget=30.0)
            bad.append(f"seed {seed}: {v}\n{trace_case(scfg, sacts)}")
            if len(bad) >= 2:
                break
    assert not bad, "\n\n".join(bad)


def _regression_ids():
    return [r[0] for r in REGRESSIONS]


@pytest.mark.parametrize("case", REGRESSIONS, ids=_regression_ids())
def test_regression_examples(case):
    """Each shrunk violation stays fixed."""
    label, cfg, actions = case
    # As in the original strict KNOWN cases: the named invariant must stay hard for every regression.
    name = label.split('-', 1)[0]
    soft = name in SOFT
    SOFT.discard(name)
    try:
        v, _, _ = execute(cfg, actions)
    finally:
        if soft:
            SOFT.add(name)
    assert v is None, f"{label}: {v}\n{trace_case(cfg, actions)}"


@pytest.mark.xfail(strict=True, reason="a finding deferred to README 已知限制: fixed, the case moves to REGRESSIONS")
@pytest.mark.parametrize("case", KNOWN, ids=[k[0] for k in KNOWN])
def test_known_limits(case):
    """Each deferred finding still shows (its invariant hard for the case)."""
    label, cfg, actions = case
    name = label.split("-", 1)[0]
    soft = name in SOFT
    SOFT.discard(name)
    try:
        v, _, _ = execute(cfg, actions)
    finally:
        if soft:
            SOFT.add(name)
    assert v is None, f"{label}: {v}"


# Empty deferred findings have no test node, rather than manufacturing an empty-parameter skip.
# Keep this original strict test available unchanged when an actual future KNOWN finding is declared.
test_known_limits.__test__ = bool(KNOWN)


# ====================================================================== exploration
def main(argv: list) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=int, default=500)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--shrink", type=float, default=60.0, help="seconds per shrink")
    ap.add_argument("--max-reports", type=int, default=3, help="shrunk reports per invariant")
    ap.add_argument("--trace", action="store_true", help="print the trace of each shrunk case")
    ap.add_argument("--case", default="", help="trace one REGRESSIONS / KNOWN entry (label)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--soft", default="", help="comma-separated invariants to count only (classified already)")
    ap.add_argument("--list", default="", help="write one line per seed (violation, counters) to this file; no shrink")
    args = ap.parse_args(argv)
    SOFT.update(x for x in args.soft.split(",") if x)
    if args.list:
        with open(args.list, "w", encoding="utf-8") as fh:
            for seed in range(args.seed, args.seed + args.runs):
                cfg, v, actions, w = random_case(seed)
                st = w.stats
                cols = [seed, v.name if v else "OK", v.step if v else len(actions), st["starts"], st["told_disk"],
                        st["over_disk_back"], st["over_disk_idle"],
                        sum(1 for t in w.sched.tasks.values() if t.status == FAILED),
                        ",".join(f"{k}={n}" for k, n in sorted(w.soft.items())), v.detail[:200] if v else ""]
                fh.write("\t".join(str(c) for c in cols) + "\n")
        return 0
    import cozone
    print(f"tree: {Path(cozone.__file__).resolve().parents[1]}", flush=True)
    if args.selftest:
        selftest(Path(os.environ["APPDATA"]))
        print("selftest ok")
        return 0
    if args.case:
        for label, cfg, actions in REGRESSIONS + KNOWN:
            if label == args.case:
                print(trace_case(cfg, actions))
                return 0
        print(f"no case {args.case}")
        return 2
    t0 = time.monotonic()
    names: Counter = Counter()
    soft: Counter = Counter()
    stats: Counter = Counter()
    seen: dict = {}
    reported: Counter = Counter()
    nact = 0
    for seed in range(args.seed, args.seed + args.runs):
        cfg, v, actions, w = random_case(seed)
        nact += len(actions)
        soft.update(w.soft)
        stats.update(w.stats)
        if v is None:
            continue
        names[v.name] += 1
        if reported[v.name] >= args.max_reports:
            continue
        scfg, sacts = shrink(cfg, actions, v.name, budget=args.shrink)
        sv, _, _ = execute(scfg, sacts)
        key = (v.name, show_case(scfg, sacts))
        if key in seen:
            continue
        seen[key] = seed
        reported[v.name] += 1
        print(f"=== seed {seed}: {v} (step {v.step} of {len(actions)})\n--- shrunk ({len(sacts)} actions): {sv}\n"
              f"{show_case(scfg, sacts)}\n", flush=True)
        if args.trace:
            print(trace_case(scfg, sacts) + "\n", flush=True)
    print(f"{args.runs} sequences (seeds {args.seed}..{args.seed + args.runs - 1}), {nact} actions in "
          f"{time.monotonic() - t0:.1f}s; violations: {dict(names)}; soft: {dict(soft)}", flush=True)
    print(f"stats: {dict(stats)}", flush=True)
    return 1 if names else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
